"""後台「用哪個 AI」卡（openai-fallback 規格 §5.14）：選先用哪家、兩家現在怎樣、今天各幾次、Claude 官方公告。

- 沒掛 ChatGPT（沒設 OPENAI_CREDENTIALS_FILE）⇒ build 回 None，整張卡不顯示。
- 選擇、燈號、次數分開算：次數讀不到（used 是 None）、憑證檔壞掉，卡照樣在、照樣能切。
- 燈號看 extractor 記在記憶體的最近一次；重啟後還沒用過才看 llm_usage。怎麼顯示由 admin.js 決定。
- 回應不放路徑、權杖、錯誤原文。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import httpx

from . import usage_stats
from .db import utc_iso
from .extractor import ExtractorError, prefer
from .extractor.claude_cli import CHATGPT, CLAUDE, DOWN, OK, SLOW, read_api_key

log = logging.getLogger(__name__)

CHATGPT_USAGE_URL = ""                   # ChatGPT 看用量的網頁；空白＝只寫字、不能點
STATUS_URL = "https://status.claude.com/api/v2/status.json"
STATUS_TIMEOUT, STATUS_KEEP_SEC, STATUS_MAX = 3, 60, 200
NAMES = {prefer.CLAUDE: "Claude", prefer.CHATGPT: "ChatGPT"}
USES = {"text": "文字", "image": "讀圖", "followup": "收據接續", "items": "讀品項", "fx": "換匯"}
_OUTCOMES = {"ok": OK, "timeout": SLOW, "error": DOWN}
# ChatGPT 的列 model 一定是我們送的名字；其他都算 Claude（訂閱＋API）
_FAMILY = {CLAUDE: "model NOT LIKE 'gpt-%'", CHATGPT: "model LIKE 'gpt-%'"}


def enabled(extractor) -> bool:
    return getattr(extractor, "backup", None) is not None


def db_part(conn: sqlite3.Connection, tz: str, now: datetime) -> dict:
    """每家今天幾次（任何結果都算，跟用量區一樣）、最後一次有結果的（被取消的分不出是太慢還是沒搶贏，不看）。"""
    out = {}
    start, end = usage_stats.periods(now, tz)["today"]
    for name, family in _FAMILY.items():
        today = conn.execute(f"SELECT COUNT(*) FROM llm_usage WHERE at >= ? AND at < ? AND {family}",
                             (start, end)).fetchone()[0]
        last = conn.execute(f"SELECT outcome, at FROM llm_usage WHERE outcome != 'cancelled' AND {family} "
                            "ORDER BY usage_id DESC LIMIT 1").fetchone()
        out[name] = {"today": today, "state": _OUTCOMES[last[0]] if last else None, "at": last[1] if last else None}
    return out


def _has_key(extractor) -> bool:
    try:
        read_api_key(extractor.api_key_file)
    except ExtractorError:
        return False
    return True


def build(extractor, path: Path, used: dict | None, now: datetime) -> dict | None:
    """卡片要的資料；會讀檔，要在執行緒裡叫。used＝db_part 的結果，None＝讀不到。"""
    if not enabled(extractor):
        return None
    backup, seen = extractor.backup, extractor.seen

    def side(name: str) -> dict:
        got = {"today": None, "state": None, "at": None, **((used or {}).get(name) or {})}
        if last := seen.get(name):
            got |= {"state": last.state, "at": utc_iso(last.at)}
        return got

    choice = prefer.read(path)
    return {"as_of": utc_iso(now), "prefer": choice if choice in NAMES else None, "has_key": _has_key(extractor),
            "paid": [label for use, label in USES.items() if not backup.leads(use)],        # 先用 ChatGPT 時直接走付費 API
            "alone": [label for use, label in USES.items() if not backup.covers(use)],      # 先用 Claude 時沒有備援
            "usage_url": CHATGPT_USAGE_URL, "claude": side(CLAUDE),
            "chatgpt": {**side(CHATGPT), "login_failed": backup.client.login.failed(), "paused": backup.client.paused}}


def choose(extractor, path: Path, value) -> dict:
    """換選擇：寫檔成功才算。→ {ok, message}，或 {_status, error}。"""
    if not isinstance(value, str) or value not in NAMES or not enabled(extractor):
        return {"_status": 400, "error": "格式不對"}
    if value == prefer.CHATGPT and not _has_key(extractor):
        return {"ok": False, "message": "沒有換成：讀不到 Claude 付費 API 的金鑰，不能先用 ChatGPT。"}
    try:
        prefer.save(path, value)
    except (OSError, ValueError) as exc:                   # ValueError：檔裡其他欄位有寫不出去的字
        log.warning("開關檔寫不進去（%s）", type(exc).__name__)
        return {"ok": False, "message": "沒有換成，請再試一次。"}
    log.info("擁有者換成先用 %s", NAMES[value])
    return {"ok": True, "message": f"已換成先用 {NAMES[value]}，下一則訊息就會用。"}


class ClaudeStatus:
    """Claude 官方狀態頁的公告，只給人看。讀不到、沒事 ⇒ 空字串；結果留 60 秒。transport、clock 給測試換掉用。"""

    def __init__(self):
        self.transport: httpx.AsyncBaseTransport | None = None
        self.clock = time.monotonic
        self._text, self._until = "", float("-inf")

    async def text(self) -> str:
        if self.clock() >= self._until:
            self._text = await self._fetch()
            self._until = self.clock() + STATUS_KEEP_SEC
        return self._text

    async def _fetch(self) -> str:
        try:
            async with asyncio.timeout(STATUS_TIMEOUT), \
                    httpx.AsyncClient(transport=self.transport, timeout=None, follow_redirects=False) as http:
                resp = await http.get(STATUS_URL)
            status = resp.json()["status"] if resp.status_code == 200 else {}
            indicator, text = status.get("indicator"), status.get("description")
            return text[:STATUS_MAX] if indicator and indicator != "none" and isinstance(text, str) else ""
        except Exception as exc:   # noqa: BLE001 — 只是給人看的，什麼錯都當沒有公告
            log.info("讀不到 Claude 官方公告（%s）", type(exc).__name__)
            return ""
