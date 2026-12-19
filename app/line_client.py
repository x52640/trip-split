"""LINE Messaging API：reply 與圖片內容下載（httpx 直接呼叫官方端點）。

push 只有一個用途：到期刪除前 7 天的預告（settlement-report §5.3，push_messages）；其他一律 reply。
token 與 reply token 不寫進 log。

push 的官方規格（2026-12-18 查證）：
- https://developers.line.biz/en/reference/messaging-api/#send-push-message
  400＝送不出去，原因含「群組裡沒有這個官方帳號」（也可能是訊息物件不合格），回 {"message": "Failed to send messages"}；
  409＝同一個 retry key 的請求已經被接受過（當成功；回應帶 x-line-accepted-request-id）；
  429＝超過速率限制，或「Exceeded the target limit for sending messages this month」（訊息 "You have reached your
  monthly limit."）；回錯誤時訊息不會送出。
- https://developers.line.biz/en/docs/messaging-api/retrying-api-request/
  X-Line-Retry-Key（UUID）在第一次請求後 24 小時內有效；500 與逾時可以用同一個 key 重試，2xx、409、其他 4xx 不要重試，
  429 看 message 決定。⇒ 結果不明只在同一天（群組當地 10–20 點，一定在 24 小時內）每小時用同一個 key 重試。
- 群組摘要 GET /v2/bot/group/{groupId}/summary：404＝不存在或官方帳號沒參加的群組（bot_in_group 用來確認 push 的 400
  是不是「bot 不在群組」，不把訊息格式錯誤當成退群）。
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

REPLY_URL = "https://api.line.me/v2/bot/message/reply"
CONTENT_URL = "https://api-data.line.me/v2/bot/message/{message_id}/content"
PROFILE_URL = "https://api.line.me/v2/bot/group/{group_id}/member/{user_id}"
LEAVE_URL = "https://api.line.me/v2/bot/group/{group_id}/leave"
SUMMARY_URL = "https://api.line.me/v2/bot/group/{group_id}/summary"
BOT_INFO_URL = "https://api.line.me/v2/bot/info"
PUSH_URL = "https://api.line.me/v2/bot/message/push"
MONTHLY_LIMIT_TEXT = "monthly limit"
MAX_TEXT_LEN = 5000
MAX_MESSAGES = 5
PROFILE_TTL_SEC = 6 * 3600
PROFILE_FAIL_TTL_SEC = 600

# 實際 MIME 以檔頭判斷，不信任 Content-Type
_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
)


def sniff_image(head: bytes) -> tuple[str, str] | None:
    for magic, mime, ext in _MAGIC:
        if head.startswith(magic):
            return mime, ext
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _sent_ids(resp: httpx.Response) -> list[str]:
    try:
        sent = resp.json().get("sentMessages") or []
        return [str(m["id"]) for m in sent if isinstance(m, dict) and m.get("id")]
    except (ValueError, AttributeError, TypeError):
        return []


class DownloadError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class LineClient:
    def __init__(self, access_token: str, transport: httpx.AsyncBaseTransport | None = None):
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {access_token}"},
            transport=transport,
            follow_redirects=False,
        )
        self._profiles: dict[tuple[str, str], tuple[str | None, float]] = {}
        self._bot_name: str | None = None
        self._bot_basic_id: str | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def reply_text(self, reply_token: str, text: str, timeout: float) -> str:
        return await self.reply_messages(reply_token, [text], timeout)

    async def reply_messages(self, reply_token: str, texts: list, timeout: float) -> str:
        return (await self.reply_messages_with_ids(reply_token, texts, timeout))[0]

    async def reply_messages_with_ids(self, reply_token: str, texts: list, timeout: float) -> tuple[str, list[str]]:
        """texts：字串（文字訊息）或已組好的訊息物件（flex 等），最多 5 則。
        回傳 (reply_status, 送出的訊息 id)：status＝sent / failed（LINE 明確拒絕）/ unknown（結果不明，不得重送）；
        id 取自回應的 sentMessages（拿不到就空清單）。"""
        body = {
            "replyToken": reply_token,
            "messages": [t if isinstance(t, dict) else {"type": "text", "text": t[:MAX_TEXT_LEN]}
                         for t in texts[:MAX_MESSAGES]],
        }
        try:
            resp = await self._client.post(REPLY_URL, json=body, timeout=timeout)
        except httpx.HTTPError as exc:
            log.warning("回覆結果不明：%s", type(exc).__name__)
            return "unknown", []
        if resp.status_code == 200:
            return "sent", _sent_ids(resp)
        if 400 <= resp.status_code < 500:
            log.warning("回覆被拒：HTTP %s", resp.status_code)
            return "failed", []
        log.warning("回覆結果不明：HTTP %s", resp.status_code)
        return "unknown", []

    async def push_messages(self, to: str, messages: list, retry_key: str, timeout: float = 10) -> tuple[str, str]:
        """推播（只有到期刪除預告用）。回傳 (結果, 說明)：
        ok＝送出或同一個 retry key 已被接受（409）；unknown＝逾時、網路錯誤、5xx、速率限制（同一個 key 再試）；
        quota＝本月額度用完；rejected＝400（呼叫端再查 bot 在不在群組）；failed＝其他 4xx。"""
        body = {"to": to, "messages": [m if isinstance(m, dict) else {"type": "text", "text": m[:MAX_TEXT_LEN]}
                                       for m in messages[:MAX_MESSAGES]]}
        try:
            resp = await self._client.post(PUSH_URL, json=body, timeout=timeout,
                                           headers={"X-Line-Retry-Key": retry_key})
        except httpx.HTTPError as exc:
            log.warning("推播結果不明：%s", type(exc).__name__)
            return "unknown", type(exc).__name__
        code = resp.status_code
        if code in (200, 409):
            return "ok", "accepted" if code == 409 else "sent"
        try:
            message = str((resp.json() or {}).get("message") or "")[:200]
        except (ValueError, AttributeError):
            message = ""
        log.warning("推播失敗：HTTP %s %s", code, message)
        if code == 429:
            return ("quota", message) if MONTHLY_LIMIT_TEXT in message.lower() else ("unknown", message or "429")
        if code >= 500:
            return "unknown", f"HTTP {code}"
        if code == 400:
            return "rejected", message
        return "failed", f"HTTP {code} {message}".strip()

    async def bot_in_group(self, group_id: str, timeout: float = 5) -> bool | None:
        """bot 在不在這個群組（群組摘要 API）：200 → True；404 → False；其他（逾時、5xx…）→ None（不確定）。"""
        try:
            resp = await self._client.get(SUMMARY_URL.format(group_id=quote(group_id, safe="")), timeout=timeout)
        except httpx.HTTPError:
            return None
        return True if resp.status_code == 200 else False if resp.status_code == 404 else None

    async def leave_group(self, group_id: str, timeout: float = 8) -> bool:
        """機器人退出群組（管理員在啟用卡確認「退出群組」後）。失敗只記 log。"""
        try:
            resp = await self._client.post(LEAVE_URL.format(group_id=quote(group_id, safe="")), timeout=timeout)
        except httpx.HTTPError as exc:
            log.warning("退出群組失敗：%s", type(exc).__name__)
            return False
        if resp.status_code != 200:
            log.warning("退出群組失敗：HTTP %s", resp.status_code)
            return False
        return True

    async def bot_name(self, timeout: float = 3) -> str | None:
        """機器人在 LINE 上的顯示名稱（GET /v2/bot/info）。成功就記住（整個程式生命週期只查一次）；
        失敗回 None、不記住（下次再試）。"""
        if self._bot_name:
            return self._bot_name
        try:
            resp = await self._client.get(BOT_INFO_URL, timeout=timeout)
            if resp.status_code != 200:
                log.info("取得機器人名稱失敗：HTTP %s", resp.status_code)
                return None
            body = resp.json()
            value, basic = body.get("displayName"), body.get("basicId")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.info("取得機器人名稱失敗：%s", type(exc).__name__)
            return None
        if isinstance(value, str) and value.strip():
            self._bot_name = value.strip()[:40]
        if isinstance(basic, str) and re.fullmatch(r"@?[0-9A-Za-z_.-]{1,40}", basic):
            self._bot_basic_id = basic if basic.startswith("@") else "@" + basic
        return self._bot_name

    async def bot_basic_id(self, timeout: float = 3) -> str | None:
        """機器人的 LINE ID（basicId，例 @123abcde；邀請頁「加我好友」連結用）。跟 bot_name 同一次查詢、成功就記住。"""
        if self._bot_basic_id is None:
            await self.bot_name(timeout)
        return self._bot_basic_id

    async def group_name(self, group_id: str, timeout: float = 3) -> str | None:
        """群組名稱（GET /v2/bot/group/{groupId}/summary）；群組管理者申請時給擁有者看。失敗回 None。"""
        try:
            resp = await self._client.get(SUMMARY_URL.format(group_id=quote(group_id, safe="")), timeout=timeout)
            if resp.status_code != 200:
                log.info("取得群組名稱失敗：HTTP %s", resp.status_code)
                return None
            value = resp.json().get("groupName")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.info("取得群組名稱失敗：%s", type(exc).__name__)
            return None
        return value.strip()[:60] if isinstance(value, str) and value.strip() else None

    def profile_cached(self, group_id: str, user_id: str) -> bool:
        hit = self._profiles.get((group_id, user_id))
        return hit is not None and hit[1] > time.monotonic()

    async def group_member_name(self, group_id: str, user_id: str, timeout: float = 5) -> str | None:
        """群組成員顯示名稱（快取）。失敗回 None，短暫記住失敗避免一直重打。"""
        key = (group_id, user_id)
        hit = self._profiles.get(key)
        if hit is not None and hit[1] > time.monotonic():
            return hit[0]
        name: str | None = None
        try:
            resp = await self._client.get(
                PROFILE_URL.format(group_id=quote(group_id, safe=""), user_id=quote(user_id, safe="")),
                timeout=timeout)
            if resp.status_code == 200:
                value = resp.json().get("displayName")
                name = value[:100] if isinstance(value, str) and value.strip() else None
            else:
                log.info("取得成員名稱失敗：HTTP %s", resp.status_code)
        except (httpx.HTTPError, ValueError) as exc:
            log.info("取得成員名稱失敗：%s", type(exc).__name__)
        ttl = PROFILE_TTL_SEC if name else PROFILE_FAIL_TTL_SEC
        self._profiles[key] = (name, time.monotonic() + ttl)
        return name

    async def download_image(
        self, message_id: str, dest_dir: Path, max_bytes: int, timeout: float
    ) -> tuple[Path, str]:
        """串流下載到暫存檔，驗證大小與檔頭後原子改名。回傳 (路徑, MIME)。"""
        dest_dir.mkdir(parents=True, exist_ok=True)
        tmp = dest_dir / f".{message_id}.part"
        try:
            async with self._client.stream(
                "GET", CONTENT_URL.format(message_id=message_id), timeout=timeout
            ) as resp:
                if resp.status_code != 200:
                    raise DownloadError(f"http_{resp.status_code}")
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise DownloadError("too_large")
                size = 0
                head = b""
                with open(tmp, "wb") as f:
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise DownloadError("too_large")
                        if len(head) < 16:
                            head += chunk[: 16 - len(head)]
                        f.write(chunk)
                    f.flush()
                    os.fsync(f.fileno())
            kind = sniff_image(head)
            if kind is None:
                raise DownloadError("bad_mime")
            mime, ext = kind
            final = dest_dir / f"{message_id}.{ext}"
            os.replace(tmp, final)
            return final, mime
        except httpx.TimeoutException as exc:
            raise DownloadError("timeout") from exc
        except httpx.HTTPError as exc:
            raise DownloadError("network") from exc
        finally:
            tmp.unlink(missing_ok=True)
