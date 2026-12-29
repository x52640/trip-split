"""擁有者通知（Telegram）：額度切換、權杖失效、API 失敗（spec quota-api-fallback §5.4）、模型逾時或出錯（RD-09）、
用量偏高（app/usage.py；擁有者後台規格 §5.3）、ChatGPT 登入失效、用了備援與備援失敗、先用 ChatGPT 時改走付費 API。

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
BOT_NAME = "記帳機器人"
PREFIX = f"🧾 {BOT_NAME}｜"


class Notifier:
    def __init__(self, token_file: str = "", chat_id: str = "", tz: str = "UTC",
                 transport: httpx.AsyncBaseTransport | None = None, prefix: str = BOT_NAME):
        """prefix：通知開頭的機器人名字。共用模組（模型呼叫、用量）組出來的字開頭固定是 PREFIX，送出前才換成這個名字。"""
        self.token_file = token_file.strip()
        self.chat_id = chat_id.strip()
        self.tz = ZoneInfo(tz or "UTC")
        self._transport = transport
        self.prefix = f"🧾 {prefix}｜"
        self._tasks: set[asyncio.Task] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.token_file and self.chat_id)

    def fmt_time(self, dt: datetime) -> str:
        return dt.astimezone(self.tz).strftime("%m/%d %H:%M")

    def _named(self, text: str) -> str:
        return self.prefix + text.removeprefix(PREFIX) if text.startswith(PREFIX) else text

    def send(self, text: str) -> None:
        """排一則通知（背景送）；沒設 Telegram 只寫 log。"""
        text = self._named(text)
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
        text = self._named(text)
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


# ---- 備援 ChatGPT（app/extractor/claude_cli.py） ----

def _see_admin(admin_url: str | None) -> str:
    return f"到後台看：{admin_url}" if admin_url else ""


def msg_backup_used(slow: bool, count: int, admin_url: str | None) -> str:
    """count：從上一則這種通知之後共幾次（含這次；第一則＝1）。"""
    times = f"（從上一則之後共 {count} 次）" if count > 1 else ""
    link = _see_admin(admin_url)
    return f"{PREFIX}Claude 剛剛{'太慢' if slow else '出錯了'}，改用 ChatGPT 的答案{times}，照常可以記帳。{link}"


def msg_backup_failed(why: str) -> str:
    return f"{PREFIX}剛剛改問 ChatGPT，但沒拿到能用的答案（{why}）。Claude 也不行的時候就沒有備援，麻煩看一下。"


def msg_paid_api(why: str, count: int, admin_url: str | None) -> str:
    """選了先用 ChatGPT、卻用到 Anthropic API。count：從上一則這種通知之後共幾次（含這次；第一則＝1）。"""
    times = f"（從上一則之後共 {count} 次）" if count > 1 else ""
    return (f"{PREFIX}ChatGPT 剛剛沒給出能用的答案（{why}），改走 Anthropic API，會花錢{times}。"
            f"{_see_admin(admin_url)}")


def msg_prefer_unreadable(admin_url: str | None) -> str:
    """沒有後台網址＝開關檔是別的程式寫的（LLM_PREFER_FILE），路徑可能填錯。"""
    again = f"麻煩到後台重選一次：{admin_url}" if admin_url else \
        "麻煩到分帳後台重選一次；重選後還是收到，就是 LLM_PREFER_FILE 的路徑不對。"
    return f"{PREFIX}讀不到你選的「先用哪個 AI」，先走 Anthropic 的付費 API，會花錢。{again}"


# ---- ChatGPT 的登入（app/extractor/openai_auth.py） ----

def _login_again(command: str) -> str:
    return f"要重新登入：在你的電腦跑下面這行，再把產生的檔換到主機上。\n{command}"


def msg_openai_login_dead(why: str, command: str) -> str:
    return f"{PREFIX}ChatGPT 的登入失效了（{why}）。{_login_again(command)}"


def msg_openai_rejected(command: str) -> str:
    return f"{PREFIX}ChatGPT 不收這份登入（HTTP 401）。{_login_again(command)}"


def msg_openai_refresh_failed(why: str) -> str:
    return f"{PREFIX}ChatGPT 的登入更新失敗（{why}）。憑證還留著，下次會再試；一直收到這則就麻煩看一下。"


def msg_openai_file(why: str) -> str:
    return f"{PREFIX}ChatGPT 的憑證檔不能用（{why}），現在問不了 ChatGPT。麻煩看一下 OPENAI_CREDENTIALS_FILE 指到的檔。"
