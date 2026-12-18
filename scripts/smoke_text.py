#!/usr/bin/env python3
"""文字意圖冒煙測試：對真的 claude -p 跑一批句子，印出 intent／金額／付款人／分攤者與秒數。

    .venv/bin/python scripts/smoke_text.py --claude /path/to/claude \
        --token-file ~/line-bot/.secrets/claude-token [--model sonnet] [句子 ...]

加 --quote "早餐 TWD 18 付:m1 分:m1,m2" 改測「沒 @、回覆 #16 記帳卡」的改帳判斷（期望：改帳→command 改/刪/確認；
閒聊→chat），預設句子見 QUOTE_SAMPLES。
也可用環境變數 CLAUDE_BIN、CLAUDE_CODE_OAUTH_TOKEN_FILE、CLAUDE_TEXT_MODEL。
不加 --api 時只用訂閱（不讀 API 金鑰、不碰資料庫的 llm_route）。

一次性 API 冒煙（部署時手動跑一次）：
    .venv/bin/python scripts/smoke_text.py --api --claude /path/to/claude \
        --api-key-file ~/line-bot/.secrets/anthropic-api-key [句子]
只走 API（不讀訂閱權杖、不碰 llm_route）：先用同一份 API 環境跑 `claude auth status --json`，
要回 authMethod=api_key 且 apiKeySource=ANTHROPIC_API_KEY；再跑一句真模型。任何一步失敗 ⇒ 結束碼 1。
金鑰檔也可用環境變數 ANTHROPIC_API_KEY_FILE。
權杖／金鑰只從檔案讀、只傳給子程序，本腳本不印出它們。成員固定為 m1=Remus（發訊者）、m2=阿明、m3=小王、m4=阿傑。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.extractor import ExtractorError, MemberRef  # noqa: E402
from app.extractor.claude_cli import ClaudeCliExtractor, build_env, mask, read_api_key  # noqa: E402

SAMPLES = [
    "你好呀",
    "吉隆坡明天會下雨嗎",
    "馬六甲有什麼必吃",
    "今天行程是什麼",
    "雙子星塔現在門票多少",
    "那現在誰要給誰多少錢？",
    "所以是馬克要給我錢還是我要給馬克錢？有做分賬嗎？",
    "剛剛那筆晚餐打錯了，應該是 150",
    "我剛剛轉給馬克 1557 了",
    "結算是怎麼算出來的",
    "台銀查一下目前匯率",
    "我想知道台北天氣",
    "明天9點集合",
    "我吃了2碗飯",
    "哈哈 3 個人都醉了",
    "晚餐好好吃，我們分一分",
    "晚餐 120",
    "計程車 300 阿明付",
    "我跟阿明分 午餐 450",
    "剛剛那頓 860 我請，阿明出一半",
    "午餐 台幣 450",
    "門票 900 除了 小王",
    "今天花了哪些",
    "昨天 Grab 去機場 RM 65 小王付 全部分",
    # 一句話多筆（@ 對象在真實流程會換成成員名字，這裡直接寫 @阿傑）
    "午餐480 酒1200 飲料30 烤肉330 以上 酒錢算 @阿傑 飲料錢是我的 其他全部分",
    "早餐 120 咖啡 90 咖啡是阿明的 其他我跟小王分",
    # 口語指令（真實流程裡「我的別名 R are」會先被規則接走；這裡測 LLM 單獨判斷）
    "我的別名 R are",
    "幫我把匯率設成 8.5",
    "我叫阿明",
    "我叫Remus，也較R 或 林林",
    # 問句式查帳（期望：view／settle）
    "現在花了多少錢？",          # spending
    "要怎麼分攤？",              # settle
    "帳務現在是怎樣",            # settle
    "我欠誰錢嗎",                # personal m1
    "今天花了多少",              # spending today
    "我總共花了多少",            # personal m1
    "吃的花了多少",              # spending food
    "還有哪些帳沒確認",          # pending
    "昨天記了什麼",              # list yesterday
    "大家花費平均嗎",            # spending
    "我要收或付多少錢？",        # personal m1
    "阿明花了多少",              # personal m2
]
# 不支援的幣別（期望：expense 且 currency=USD／JPY…，程式會出「記成 TWD／MYR」按鈕）
SAMPLES += ["早餐美金18 全部分", "拉麵 1200 日圓 全部分", "早餐 18 鎂 全部分", "咖啡 5 新幣 我跟阿明分"]
QUOTE_SAMPLES = [
    "這筆其實是馬幣啦",           # 改 #16 幣別 MYR
    "應該是 350 才對",            # 改 #16 金額 350
    "錢是阿明付的",               # 改 #16 付款人 阿明
    "小王沒吃，只有我跟阿明",     # 改 #16 分 我 阿明
    "這筆不要了",                 # 刪 #16
    "幫我把這筆確認一下",         # 確認 #16
    "哈",                         # chat
    "好貴喔",                     # chat
    "這家早餐真的好吃",           # chat
    "下次換我請",                 # chat
    "這筆我晚點轉給你",           # chat（不是改帳）
]
MEMBERS = [MemberRef("m1", "Remus"), MemberRef("m2", "阿明"), MemberRef("m3", "小王"), MemberRef("m4", "阿傑")]


def parse_quote(spec: str) -> dict:
    """「早餐 TWD 18 付:m1 分:m1,m2」→ quoted_entry（seq 固定 16）。"""
    desc, cur, amount, *rest = spec.split()
    opts = dict(x.split(":", 1) for x in rest)
    return {"seq": 16, "kind": "expense", "description": desc, "amount": f"{float(amount):.2f}", "currency": cur.upper(),
            "payer": opts.get("付", "m1"), "participants": opts.get("分", "m1,m2,m3,m4").split(","),
            "date": date.today().isoformat()}


async def run(ex: ClaudeCliExtractor, sentences: list[str], timeout: float, quoted: dict | None = None) -> None:
    print(f"{'句子':<28} {'intent':<8} {'金額':<8} {'付款人':<6} {'分攤者':<16} {'秒':>5}  備註")
    for text in sentences:
        t0 = time.monotonic()
        try:
            ti = await ex.extract_text(text, MEMBERS, "m1", date.today().isoformat(), timeout, quoted_entry=quoted)
            parts = ",".join(ti.participant_keys) if ti.participant_keys is not None else "-"
            if ti.exclude_keys:
                parts += " 除" + ",".join(ti.exclude_keys)
            note = ti.clarification_reason or (f"query={ti.query}" if ti.query else ti.description or "")
            if ti.currency:
                note = f"currency={ti.currency} " + note
            if ti.items:
                note = "items：" + "；".join(
                    f"{i.description} {i.amount} 付{i.payer_key or '-'} 分{','.join(i.participant_keys or []) or '預設'}"
                    for i in ti.items)
            if ti.intent == "query":
                note = f"view={ti.view} scope={ti.date_scope or ti.query} cat={ti.category} person={ti.person_key}"
            if ti.commands:
                note = "commands：" + "；".join(f"{n} {a or ''}".strip() for n, a in ti.commands)
            if ti.intent == "settle":
                note = f"settle_currency={ti.settle_currency} detail={ti.detail}"
            row = (ti.intent, ti.amount or "-", ti.payer_key or "-", parts, note)
        except ExtractorError as exc:
            row = ("ERROR", "-", "-", "-", f"{exc.code}: {exc.detail}"[:80])
        secs = time.monotonic() - t0
        print(f"{text[:28]:<28} {row[0]:<8} {row[1]:<8} {row[2]:<6} {row[3]:<16} {secs:5.1f}  {row[4]}",
              flush=True)


API_SAMPLE = "晚餐 120 阿明付"


def check_api_auth(claude: str, api_key_file: str, sandbox: Path) -> bool:
    """`claude auth status --json`（只帶 ANTHROPIC_API_KEY 的環境）要回 authMethod=api_key、
    apiKeySource=ANTHROPIC_API_KEY。"""
    try:
        key = read_api_key(api_key_file)
    except ExtractorError as exc:
        print(f"FAIL 讀 API 金鑰：{exc.detail}")
        return False
    home, cfg = sandbox / "auth-home", sandbox / "auth-cfg"
    for d in (home, cfg):
        d.mkdir(mode=0o700, exist_ok=True)
    try:
        proc = subprocess.run([claude, "auth", "status", "--json"], env=build_env(claude, home, cfg, api_key=key),
                              cwd=str(sandbox), capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"FAIL claude auth status：{mask(str(exc), key)[:200]}")
        return False
    try:
        status = json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        status = None
    if not isinstance(status, dict):
        print(f"FAIL claude auth status 不是 JSON（exit {proc.returncode}）："
              f"{mask(proc.stderr.decode('utf-8', 'replace'), key)[:200]}")
        return False
    method, source = status.get("authMethod"), status.get("apiKeySource")
    ok = proc.returncode == 0 and method == "api_key" and source == "ANTHROPIC_API_KEY"
    print(f"{'OK  ' if ok else 'FAIL'} claude auth status：authMethod={method} apiKeySource={source} "
          f"exit={proc.returncode}")
    return ok


async def run_api_once(ex: ClaudeCliExtractor, text: str, timeout: float) -> bool:
    t0 = time.monotonic()
    try:
        ti = await ex.extract_text(text, MEMBERS, "m1", date.today().isoformat(), timeout)
    except ExtractorError as exc:
        print(f"FAIL API 真模型 {time.monotonic() - t0:5.1f}s  {exc.code}: {exc.detail}"[:200])
        return False
    print(f"OK   API 真模型 {time.monotonic() - t0:5.1f}s  {text} → intent={ti.intent} amount={ti.amount} "
          f"payer={ti.payer_key}")
    return True


def main_api(claude: str, api_key_file: str, model: str, sentences: list[str], timeout: float) -> int:
    if not api_key_file:
        print("--api 需要 --api-key-file（或 ANTHROPIC_API_KEY_FILE）", file=sys.stderr)
        return 1
    api_key_file = os.path.abspath(os.path.expanduser(api_key_file))
    with tempfile.TemporaryDirectory(prefix="smoke-api-") as sandbox:
        if not check_api_auth(claude, api_key_file, Path(sandbox)):
            return 1
        ex = ClaudeCliExtractor.api_only(claude, api_key_file, model, Path(sandbox) / "calls", text_model=model)
        print(f"model {model} | claude {claude} | 只走 API")
        ok = asyncio.run(run_api_once(ex, (sentences or [API_SAMPLE])[0], timeout))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Smoke-test the text-intent claude -p call")
    ap.add_argument("--claude", default=os.environ.get("CLAUDE_BIN", ""))
    ap.add_argument("--token-file", default=os.environ.get("CLAUDE_CODE_OAUTH_TOKEN_FILE", ""))
    ap.add_argument("--model", default=os.environ.get("CLAUDE_TEXT_MODEL") or "sonnet")
    ap.add_argument("--timeout", type=float, default=25,
                    help="每次呼叫的逾時秒數")
    ap.add_argument("--quote", help='引用記帳卡模式，例 "早餐 TWD 18 付:m1 分:m1,m2"（#16）')
    ap.add_argument("--api", action="store_true", help="一次性 API 冒煙：只走 API，任一步失敗結束碼 1")
    ap.add_argument("--api-key-file", default=os.environ.get("ANTHROPIC_API_KEY_FILE", ""))
    ap.add_argument("sentences", nargs="*")
    a = ap.parse_args()
    if a.api:
        if not a.claude:
            print("需要 --claude（或 CLAUDE_BIN）", file=sys.stderr)
            return 1
        return main_api(os.path.abspath(os.path.expanduser(a.claude)), a.api_key_file, a.model, a.sentences,
                        a.timeout)
    if not a.claude or not a.token_file:
        print("需要 --claude 與 --token-file（或 CLAUDE_BIN、CLAUDE_CODE_OAUTH_TOKEN_FILE）", file=sys.stderr)
        return 2
    claude = os.path.abspath(os.path.expanduser(a.claude))
    token_file = os.path.abspath(os.path.expanduser(a.token_file))
    with tempfile.TemporaryDirectory(prefix="smoke-") as sandbox:
        ex = ClaudeCliExtractor(claude, token_file, a.model, Path(sandbox), text_model=a.model)
        print(f"model {a.model} | claude {claude}")
        quoted = parse_quote(a.quote) if a.quote else None
        if quoted:
            print(f"quoted_entry {quoted}")
        asyncio.run(run(ex, a.sentences or (QUOTE_SAMPLES if quoted else SAMPLES), a.timeout, quoted))
    return 0


if __name__ == "__main__":
    sys.exit(main())
