"""LINE webhook 的收件底層：驗簽、讀 body（有大小上限）。不碰設定與資料庫，別的機器人也能直接用。"""

from __future__ import annotations

import base64
import hashlib
import hmac

from fastapi import Request

WEBHOOK_MAX_BODY = 1_000_000     # LINE 的 webhook body 遠小於此（ISS-0013、WH-01）


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)


async def webhook_body(request: Request) -> bytes | int:
    """webhook 的 body；太大 → 413、content-length 不合法 → 400（都不讀完、不算 HMAC）。
    邊讀邊數：沒帶或謊報 content-length 的分塊傳送也在超過上限時停下。"""
    try:
        if int(request.headers.get("content-length") or 0) > WEBHOOK_MAX_BODY:
            return 413
    except ValueError:
        return 400
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > WEBHOOK_MAX_BODY:
            return 413
        chunks.append(chunk)
    return b"".join(chunks)
