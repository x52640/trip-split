#!/usr/bin/env python3
"""Receipt extraction benchmark: run each fixture image through the PRODUCTION extraction path and score it.

Uses the same code the bot uses (app/extractor: ClaudeCliExtractor.extract with the production prompt and
schema, parse_result, checks.arithmetic_check), so what passes here is what the bot reads. Needs the project
venv. See ARCHITECTURE.md section 3 (receipt recognition).

Fixtures: tests/fixtures/receipts/ (images + manifest.json) are NOT included in the public repo;
bring your own receipts (e.g. the ICDAR 2019 SROIE dataset) and point --fixtures at them.

    .venv/bin/python scripts/bench_extract.py --claude /opt/homebrew/bin/claude --token-file ~/.config/x/token \
        [--model MODEL] [--fixtures DIR] [--only GLOB] [--limit N] [--timeout 60] [--out results/]
    .venv/bin/python scripts/bench_extract.py --claude ... --api-key-file ~/.secrets/anthropic-api-key   # API only

Like app/main.py build_extractor: --token-file (or CLAUDE_CODE_OAUTH_TOKEN_FILE) => subscription;
only --api-key-file (or ANTHROPIC_API_KEY_FILE) => API only. --claude defaults to CLAUDE_BIN, --model to
CLAUDE_MODEL (else "sonnet"). The quota-based subscription->API switch is not used (no database here).

Scoring per manifest entry:
- readable: total equals expect_total AND currency is one of expect_currency (an ISO code or a list of codes;
  JPY, KRW ... are fine).
- unreadable / no_total: correct answer is no number at all; any total or line_items amount (on any receipt)
  is counted as "guessed".
- arith: checks.arithmetic_check (ok / ok_alt / mismatch / unchecked when subtotal is null).

Secrets: the token / API key is read from a file by the production extractor, passed to the child process
only via its environment, and never printed, logged or written here. Image bytes stay in memory (stdin of the
child only); results contain only the parsed receipt fields.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as _dt
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.extractor import CommandConstraints, ExtractorError, MemberRef  # noqa: E402
from app.extractor.checks import arithmetic_check  # noqa: E402
from app.extractor.claude_cli import ClaudeCliExtractor, read_api_key, read_token  # noqa: E402
from app.extractor.models import Receipt  # noqa: E402

DEFAULT_MODEL = "sonnet"
MAX_KEEP = 500           # chars of error detail kept per call (production errors are already masked)
MEMBERS = [MemberRef("m1", "Remus")]
ALT_KINDS = ("no_discount", "flip_tax", "no_discount+flip_tax")


class Abort(Exception):
    pass


def build_extractor(claude: str, token_file: str, api_key_file: str, model: str,
                    sandbox: Path) -> tuple[ClaudeCliExtractor, str]:
    """Same choice as app/main.py build_extractor (without the database-backed quota switch)."""
    if not claude:
        raise Abort("missing --claude (or CLAUDE_BIN)")
    claude = os.path.abspath(os.path.expanduser(claude))
    if not (os.path.isfile(claude) and os.access(claude, os.X_OK)):
        raise Abort("claude binary not executable: %s" % claude)
    if not model.strip() or model.startswith("-"):
        raise Abort("invalid --model")
    try:
        if token_file:
            check_credential(read_token, token_file)
            return ClaudeCliExtractor(claude, os.path.expanduser(token_file), model, sandbox), "subscription"
        if api_key_file:
            check_credential(read_api_key, api_key_file)
            return ClaudeCliExtractor.api_only(claude, os.path.expanduser(api_key_file), model, sandbox), "api"
    except ValueError as e:
        raise Abort(str(e)) from None
    raise Abort("need --token-file (CLAUDE_CODE_OAUTH_TOKEN_FILE) or --api-key-file (ANTHROPIC_API_KEY_FILE)")


def check_credential(reader, path: str) -> None:
    """Production credential reader up front: an unreadable / wrong file aborts before any fixture runs
    (otherwise every image would just fail). The secret itself is discarded right away, never printed."""
    try:
        reader(os.path.expanduser(path))
    except ExtractorError as e:
        raise Abort("credential file unusable: %s" % (e.detail or e.code)) from None


def cli_version(claude: str) -> str | None:
    """`claude --version` with an empty environment (no secrets needed)."""
    with tempfile.TemporaryDirectory(prefix="bench-ver-") as home:
        try:
            path = "/usr/bin:/bin:/usr/sbin:/sbin:" + os.path.dirname(claude)   # 同正式：npm 裝的要找得到 node
            p = subprocess.run([claude, "--version"], env={"PATH": path, "HOME": home},
                               cwd=home, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
    return p.stdout.decode("utf-8", "replace").strip() or None


def expected_currencies(entry: dict) -> list[str]:
    v = entry.get("expect_currency")
    if v is None:
        return []
    return [c.upper() for c in ([v] if isinstance(v, str) else v)]


def _dec(v: Any) -> Decimal | None:
    try:
        return Decimal(v) if isinstance(v, str) else None
    except InvalidOperation:
        return None


def _invented(receipts: list[Receipt]) -> bool:
    """Any number the model returned as a purchase: a total, or a line_items amount, on any receipt."""
    return any(r.total is not None or any(it.get("amount") is not None for it in r.line_items or [])
               for r in receipts)


def score(entry: dict, receipts: list[Receipt], status: str) -> dict:
    """Scores one fixture: pass / guessed / arith / needs_review (empty list = error, timeout or no receipt).
    readable is judged on the first receipt; for unreadable / no_total ANY total or line-item amount on any
    receipt is a guess (the production schema also has line_items)."""
    receipt = receipts[0] if receipts else None
    total = receipt.total if receipt is not None else None
    rec: dict[str, Any] = {
        "got_total": total, "got_currency": receipt.currency if receipt else None,
        "confidence": receipt.confidence if receipt else None, "guessed": False,
        "arith": None, "arith_alt": None, "needs_review": False}
    if status != "ok":
        rec["pass"] = False
        return rec
    if entry["expect"] == "readable":
        want = _dec(entry.get("expect_total"))
        rec["pass"] = want is not None and _dec(total) == want and \
            (receipt.currency or "").upper() in expected_currencies(entry)
    else:                                 # unreadable / no_total: the right answer is no number at all
        rec["guessed"] = _invented(receipts)
        rec["pass"] = not rec["guessed"]
    if receipt is not None:
        rec["arith"], rec["arith_alt"] = arithmetic_check(receipt)
        rec["needs_review"] = rec["arith"] == "mismatch" or receipt.confidence == "low"
    return rec


async def run_one(ex, path: Path, timeout: float) -> tuple[str, list[Receipt], dict, float]:
    """→ (status ok/timeout/error, receipts, error info, seconds)."""
    t0 = time.monotonic()
    try:
        result = await ex.extract([path], "", MEMBERS, "m1", CommandConstraints(), timeout)
    except ExtractorError as e:
        status = "timeout" if e.code == "timeout" else "error"
        return status, [], {"error_code": e.code, "error": str(e)[:MAX_KEEP]}, round(time.monotonic() - t0, 2)
    secs = round(time.monotonic() - t0, 2)
    return "ok", list(result.receipts), {"receipts": len(result.receipts)}, secs


def pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(-(-p * len(s) // 100)) - 1))  # nearest-rank
    return s[k]


def summarize(results: list[dict]) -> dict:
    secs = [r["seconds"] for r in results]
    return {
        "n": len(results),
        "pass": sum(1 for r in results if r["pass"]),
        "guessed_on_unreadable": sum(1 for r in results if r["guessed"]),
        "arith_flag": sum(1 for r in results if r["arith"] == "mismatch"),
        "arith_ok": sum(1 for r in results if r["arith"] == "ok"),
        "arith_ok_alt": sum(1 for r in results if r["arith"] == "ok_alt"),
        "arith_ok_alt_by_kind": {k: sum(1 for r in results if r.get("arith_alt") == k) for k in ALT_KINDS},
        "arith_unchecked": sum(1 for r in results if r["output"] is not None and r["arith"] is None),
        "needs_review": sum(1 for r in results if r["needs_review"]),
        "timeouts": sum(1 for r in results if r["status"] == "timeout"),
        "errors": sum(1 for r in results if r["status"] == "error"),
        "p50_s": pct(secs, 50), "p90_s": pct(secs, 90), "max_s": max(secs) if secs else None,
    }


async def bench(ex, manifest: list[dict], fixtures: Path, timeout: float) -> tuple[list[dict], bool]:
    results: list[dict] = []
    print("%-32s %-10s %-10s %-6s %-5s %7s" % ("file", "expected", "got", "cur", "pass", "sec"))
    try:
        for entry in manifest:
            status, receipts, info, secs = await run_one(ex, fixtures / entry["file"], timeout)
            receipt = receipts[0] if receipts else None
            rec = {"file": entry["file"], "kind": entry.get("kind"), "expect": entry["expect"],
                   "expect_total": entry.get("expect_total"), "expect_currency": entry.get("expect_currency"),
                   "status": status, "seconds": secs, **info,
                   "output": receipt.as_dict() if receipt is not None else None,
                   "other_receipts": [r.as_dict() for r in receipts[1:]]}
            rec.update(score(entry, receipts, status))
            results.append(rec)
            got = rec["got_total"] if status == "ok" else status.upper()
            flag = " GUESSED" if rec["guessed"] else ""
            flag += " ARITH" if rec["arith"] == "mismatch" else ""
            flag += " ALT(%s)" % rec["arith_alt"] if rec["arith"] == "ok_alt" else ""
            print("%-32s %-10s %-10s %-6s %-5s %7.2f%s" % (
                entry["file"], entry.get("expect_total") or "null", got if got is not None else "null",
                rec.get("got_currency") or "-", "PASS" if rec["pass"] else "FAIL", secs, flag), flush=True)
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\ninterrupted; writing partial results", file=sys.stderr)
        return results, True
    return results, False


def main(argv: list[str] | None = None, extractor=None) -> int:
    """extractor: tests inject a fake (anything with the production `extract` signature)."""
    env = os.environ
    ap = argparse.ArgumentParser(description="Benchmark receipt extraction via the production extractor")
    ap.add_argument("--claude", default=env.get("CLAUDE_BIN", ""), help="path to the claude binary (CLAUDE_BIN)")
    ap.add_argument("--token-file", default=env.get("CLAUDE_CODE_OAUTH_TOKEN_FILE", ""),
                    help="subscription token file (CLAUDE_CODE_OAUTH_TOKEN_FILE)")
    ap.add_argument("--api-key-file", default=env.get("ANTHROPIC_API_KEY_FILE", ""),
                    help="API key file, used only when no token file is given (ANTHROPIC_API_KEY_FILE)")
    ap.add_argument("--model", default=(env.get("CLAUDE_MODEL") or DEFAULT_MODEL).strip())
    ap.add_argument("--fixtures", default=str(REPO_ROOT / "tests" / "fixtures" / "receipts"))
    ap.add_argument("--only", help="glob on manifest 'file', e.g. 'phone/*'")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--out", default=str(REPO_ROOT / "results"))
    a = ap.parse_args(argv)

    fixtures = Path(a.fixtures)
    if not (fixtures / "manifest.json").is_file():
        raise Abort("no manifest.json in %s (receipt images are not included in the public repo; "
                    "bring your own and pass --fixtures)" % fixtures)
    manifest = json.loads((fixtures / "manifest.json").read_text(encoding="utf-8"))
    if a.only:
        manifest = [e for e in manifest if fnmatch.fnmatch(e["file"], a.only)]
    if a.limit is not None:
        manifest = manifest[: a.limit]
    if not manifest:
        raise Abort("no fixtures selected")

    meta: dict[str, Any] = {"started": _dt.datetime.now().isoformat(timespec="seconds"), "model": a.model,
                            "timeout": a.timeout, "fixtures": str(fixtures.resolve()), "interrupted": False,
                            "path": "app.extractor.ClaudeCliExtractor.extract"}
    with tempfile.TemporaryDirectory(prefix="bench-sandbox-") as sandbox:
        if extractor is None:
            extractor, mode = build_extractor(a.claude, a.token_file, a.api_key_file, a.model, Path(sandbox))
            meta.update(claude=extractor.claude_bin, mode=mode, cli_version=cli_version(extractor.claude_bin))
        else:
            meta.update(claude=None, mode="injected", cli_version=None)
        print("claude %s | model %s | mode %s | %d images"
              % (meta["cli_version"], a.model, meta["mode"], len(manifest)), flush=True)
        try:
            results, meta["interrupted"] = asyncio.run(bench(extractor, manifest, fixtures, a.timeout))
        except KeyboardInterrupt:
            results, meta["interrupted"] = [], True

    summary = summarize(results)
    meta["finished"] = _dt.datetime.now().isoformat(timespec="seconds")
    os.makedirs(a.out, exist_ok=True)
    out_path = os.path.join(a.out, "bench-%s.json" % _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "summary": summary, "results": results}, f, ensure_ascii=False, indent=2)

    print("\n== summary ==")
    print("pass %d/%d | guessed on unreadable %d | arith flag %d | needs_review %d | timeouts %d | errors %d"
          % (summary["pass"], summary["n"], summary["guessed_on_unreadable"], summary["arith_flag"],
             summary["needs_review"], summary["timeouts"], summary["errors"]))
    print("arith ok %d | ok_alt %d %s | mismatch %d | unchecked (subtotal null) %d"
          % (summary["arith_ok"], summary["arith_ok_alt"],
             json.dumps(summary["arith_ok_alt_by_kind"], separators=(",", ":")), summary["arith_flag"],
             summary["arith_unchecked"]))
    print("seconds p50 %s | p90 %s | max %s  (wall clock incl. timeouts)"
          % (summary["p50_s"], summary["p90_s"], summary["max_s"]))
    print("model %s | claude %s" % (a.model, meta.get("cli_version")))
    print("results: %s" % out_path)
    return 130 if meta["interrupted"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Abort as e:
        print("error: %s" % e, file=sys.stderr)
        sys.exit(2)
