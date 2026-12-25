"""擁有者通知（Telegram）：額度切換、權杖失效、API 失敗（spec quota-api-fallback §5.4）、模型逾時或出錯（RD-09）、
用量偏高（app/usage.py；擁有者後台規格 §5.3）。

- 背景發送（create_task 並保留參考），不阻塞記帳回覆；每則最多嘗試一次，失敗只寫 log，不補送。
- bot token 每次從檔案讀，不寫 log；例外字串可能含網址（含 token），記 log 前遮罩。
- TELEGRAM_BOT_TOKEN_FILE 與 TELEGRAM_CHAT_ID 都設才發；沒設就只寫 log（INFO，內容同通知）。
- 額度、API、模型連不上的通知只有狀態與次數，不含使用者資料。用量通知含朋友名字、備註、群組名（擁有者後台看得到的名稱），
  不含 userId、groupId、訊息內容。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)
# httpx 的 INFO log 會印完整網址（含 bot token）：跟 app/main.py 一樣壓到 WARNING
logging.getLogger("httpx").setLevel(logging.WARNING)

TELEGRAM_API = "https://api.telegram.org"
SEND_TIMEOUT_SEC = 5
PREFIX = "🧾 記帳機器人｜"


class Notifier:
    def __init__(self, token_file: str = "", chat_id: str = "", tz: str = "UTC",
                 transport: httpx.AsyncBaseTransport | None = None):
        self.token_file = token_file.strip()
        self.chat_id = chat_id.strip()
        self.tz = ZoneInfo(tz or "UTC")
        self._transport = transport
        self._tasks: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.token_file and self.chat_id)

    def fmt_time(self, dt: datetime) -> str:
        return dt.astimezone(self.tz).strftime("%m/%d %H:%M")

    def send(self, text: str) -> None:
        """排一則通知（背景送）；沒設 Telegram 只寫 log。"""
        if not self.enabled:
            log.info("通知（Telegram 未設定，只寫 log）：%s", text)
            return
        log.info("通知：%s", text)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("通知沒有送出（沒有執行中的 event loop）")
            return
        task = loop.create_task(self._send(text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send_now(self, text: str) -> bool:
        """同步送一則（等結果）：送成功回 True；沒設 Telegram 或失敗 → False（只寫 log）。
        給「送成功才算發過」的通知用（到期刪除試跑清單）。"""
        if not self.enabled:
            log.info("通知（Telegram 未設定，只寫 log）：%s", text)
            return False
        log.info("通知：%s", text)
        return await self._send(text)

    def _read_token(self) -> str:
        token = Path(self.token_file).read_text(encoding="utf-8").strip()
        if not token or any(c.isspace() for c in token):
            raise ValueError("Telegram token 檔內容不合法")
        return token

    async def _send(self, text: str) -> bool:
        token = ""
        try:
            token = self._read_token()
            async with httpx.AsyncClient(timeout=SEND_TIMEOUT_SEC, transport=self._transport) as client:
                resp = await client.post(f"{TELEGRAM_API}/bot{token}/sendMessage",
                                         json={"chat_id": self.chat_id, "text": text})
            if resp.status_code != 200:
                log.warning("Telegram 通知失敗：HTTP %s", resp.status_code)
                return False
            return True
        except Exception as exc:   # noqa: BLE001 — 通知失敗只寫 log，不影響任何回覆
            msg = f"{type(exc).__name__}: {exc}"
            if token:
                msg = msg.replace(token, "[masked-token]")
            log.warning("Telegram 通知失敗：%s", msg[:300])
            return False

    async def drain(self) -> None:
        """等背景通知送完（測試、關機用）。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def wait_sent(self, timeout: float) -> None:
        """關機用：等背景通知最多 timeout 秒（不取消還沒送完的；逾時只寫 log）。"""
        pending = {t for t in self._tasks if not t.done()}
        if not pending:
            return
        _, left = await asyncio.wait(pending, timeout=timeout)
        if left:
            log.warning("關機：還有 %d 則通知 %s 秒內沒送完", len(left), timeout)


# ---------------------------------------------------------------- 訊息（不含使用者資料）

WINDOW_LABEL = {"five_hour": "五小時額度", "seven_day": "週額度"}
API_FAILURE_LABEL = {"key": "金鑰失效", "billing": "餘額或上限", "other": "其他"}


def _when(n: Notifier, retry_at: datetime | None, trusted: bool, verb: str) -> str:
    if retry_at is None or not trusted:
        return "30 分鐘後有人用到時，會再試一次訂閱。"
    return f"{n.fmt_time(retry_at)} 之後有人用到時，會自動試著{verb}。"


def msg_switch_usage(n: Notifier, window: str, util_pct: str, retry_at: datetime | None, trusted: bool) -> str:
    return f"{PREFIX}訂閱的{WINDOW_LABEL.get(window, window)}已經用到 {util_pct}，先改用 API 頂著。" \
           + _when(n, retry_at, trusted, "切回訂閱")


def msg_switch_rejected(n: Notifier, retry_at: datetime | None, trusted: bool) -> str:
    return f"{PREFIX}訂閱額度用完被拒絕了，先改用 API 頂著。" + _when(n, retry_at, trusted, "切回")


def msg_auth(n: Notifier, retry_at: datetime | None) -> str:
    when = f"{n.fmt_time(retry_at)} 之後會再試訂閱。" if retry_at else "30 分鐘後會再試訂閱。"
    return f"{PREFIX}訂閱的權杖失效了，先改用 API 頂著。麻煩重跑 `claude setup-token` 並更新權杖檔；{when}"


def msg_back() -> str:
    return f"{PREFIX}訂閱恢復了，已經切回訂閱，不再花 API 的錢。"


def msg_missing_report() -> str:
    return (f"{PREFIX}這次呼叫訂閱沒拿到用量資料（可能是 Claude Code 改版，或用量低時本來就不附）。"
            "不影響使用：額度用完或權杖失效時，一樣會自動改用 API。")


def msg_api_failed(kind: str) -> str:
    return f"{PREFIX}API 呼叫失敗了（{API_FAILURE_LABEL.get(kind, '其他')}），讀收據、看懂文字可能會失敗，麻煩看一下。"


def msg_model_failed(code: str, count: int) -> str:
    """模型逾時或出錯（RD-09）。count：從上一則這種通知之後共幾次（含這次；第一則＝1）。"""
    what = "逾時沒回應" if code == "timeout" else "出錯了"
    times = f"（從上一則之後共 {count} 次）" if count > 1 else ""
    return (f"{PREFIX}模型剛剛{what}{times}。這段時間簡單的句子會照規則記，看不懂的會請對方再打一次；"
            "讀收據可能會失敗。")
