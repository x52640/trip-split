"""LINE Messaging API：reply 與圖片內容下載（httpx 直接呼叫官方端點）。

不使用 push。token 與 reply token 不寫進 log。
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
