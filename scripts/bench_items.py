#!/usr/bin/env python3
"""收據品項（逐項分帳）的真模型測試：每張圖走正式的 extract_items＋verify_items，記狀態、秒數、完整輸出。

    .venv/bin/python scripts/bench_items.py --claude /opt/homebrew/bin/claude --token-file ~/.config/x/token \\
        --model MODEL --out results/items.jsonl [--fixtures DIR] [--manifest FILE] [--slice 0:20] [--jobs 2] [--rounds 3]

- 憑證、模型的選法跟 scripts/bench_extract.py 一樣（憑證只從檔案讀，不印、不寫）。
- manifest：[{"file", "expect_total", "expect_currency"}]，預設 <fixtures>/manifest.json；expect_total 當成第一次讀圖的總額。
- 狀態：ok（驗算通過）／mismatch（對不上，不給逐項分）／timeout／error。
- --out 是 JSON Lines，一行一張，跑完一張寫一行（先清空舊檔）。品項有沒有讀錯要另外拿人工答案比，這裡不判斷。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from bench_extract import DEFAULT_MODEL, MAX_KEEP, Abort, build_extractor, expected_currencies, pct  # noqa: E402

from app.extractor import ExtractorError  # noqa: E402
from app.extractor.items import verify_items  # noqa: E402


async def run_one(ex, entry: dict, fixtures: Path, timeout: float, round_no: int) -> dict:
    first = entry.get("expect_total")
    rec = {"file": entry["file"], "round": round_no, "expect_total": first}
    t0 = time.monotonic()
    try:
        read = await ex.extract_items(fixtures / entry["file"], timeout)
    except ExtractorError as e:
        rec.update(status="timeout" if e.code == "timeout" else "error", error=str(e)[:MAX_KEEP], output=None)
    else:
        currency = (expected_currencies(entry) or [None])[0]
        rec.update(status="ok" if verify_items(read, first, None, currency) else "mismatch", output=read.as_dict())
    rec["seconds"] = round(time.monotonic() - t0, 2)
    return rec


async def bench(ex, manifest: list[dict], fixtures: Path, a, out) -> list[dict]:
    slots = asyncio.Semaphore(a.jobs)

    async def one(entry: dict, round_no: int) -> dict:
        async with slots:
            rec = await run_one(ex, entry, fixtures, a.timeout, round_no)
        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        print("%-32s %-9s %3d 列 %6.2f 秒" % (rec["file"], rec["status"], len((rec["output"] or {}).get("items", [])),
                                          rec["seconds"]), flush=True)
        return rec
    return await asyncio.gather(*(one(e, r) for r in range(1, a.rounds + 1) for e in manifest))


def main(argv: list[str] | None = None, extractor=None) -> int:
    """extractor：測試注入假的（有 extract_items 就行）。"""
    env = os.environ
    ap = argparse.ArgumentParser(description="收據品項讀取的真模型測試")
    ap.add_argument("--claude", default=env.get("CLAUDE_BIN", ""))
    ap.add_argument("--token-file", default=env.get("CLAUDE_CODE_OAUTH_TOKEN_FILE", ""))
    ap.add_argument("--api-key-file", default=env.get("ANTHROPIC_API_KEY_FILE", ""))
    ap.add_argument("--model", default=(env.get("CLAUDE_MODEL") or DEFAULT_MODEL).strip())
    ap.add_argument("--fixtures", default=str(REPO_ROOT / "tests" / "fixtures" / "receipts"))
    ap.add_argument("--manifest", help="預設 <fixtures>/manifest.json")
    ap.add_argument("--slice", default="", help="只跑其中幾張，例 0:20")
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--rounds", type=int, default=1, help="每張跑幾次")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    fixtures = Path(a.fixtures)
    manifest = json.loads(Path(a.manifest or fixtures / "manifest.json").read_text(encoding="utf-8"))
    if a.slice:
        lo, _, hi = a.slice.partition(":")
        manifest = manifest[int(lo or 0):int(hi) if hi else None]
    if not manifest:
        raise Abort("沒有選到任何圖片")
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bench-sandbox-") as sandbox, open(a.out, "w", encoding="utf-8") as out:
        if extractor is None:
            extractor, _ = build_extractor(a.claude, a.token_file, a.api_key_file, a.model, Path(sandbox))
        recs = asyncio.run(bench(extractor, manifest, fixtures, a, out))
    count = {s: sum(r["status"] == s for r in recs) for s in ("ok", "mismatch", "timeout", "error")}
    secs = [r["seconds"] for r in recs]
    print("\n%d 次：%s" % (len(recs), "、".join(f"{k} {v}" for k, v in count.items())))
    print("秒數 P50 %s｜P90 %s｜最久 %s\n結果：%s" % (pct(secs, 50), pct(secs, 90), max(secs), a.out))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Abort as e:
        print("error: %s" % e, file=sys.stderr)
        sys.exit(2)
