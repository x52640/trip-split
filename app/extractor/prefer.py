"""擁有者選「先用 Claude／先用 ChatGPT」的開關檔（openai-fallback 規格 §5.14）。

- 內容 {"prefer": "claude"}；不認得的欄位讀的時候略過、寫的時候照留。
- 每則訊息開始處理時讀一次放進 CURRENT，整則用到底；換了下一則才生效。
- 沒有檔、讀不到、內容不對都是 UNREADABLE：不猜他選哪個，模型那邊改走付費 API。程式不會自己補檔。
"""

from __future__ import annotations

import json
import logging
import threading
from contextvars import ContextVar
from pathlib import Path

from .openai_auth import save_json

log = logging.getLogger(__name__)

CLAUDE, CHATGPT = "claude", "chatgpt"
UNREADABLE = "unreadable"
UNSET = "unset"                          # 有路徑漏了設 CURRENT：跟讀不到一樣處理，不能當成先用 Claude（會偷用訂閱）
CURRENT: ContextVar[str] = ContextVar("llm_prefer", default=UNSET)
_SAVING = threading.Lock()               # 讀舊內容＋寫入要一口氣做完（後台請求在不同執行緒）


def _load(path: Path) -> dict | None:
    """整份內容；沒有檔、讀不到、不是 JSON 物件 → None。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("讀不到開關檔（%s）", type(exc).__name__)
        return None
    if not isinstance(data, dict):
        log.warning("開關檔的內容不是一個 JSON 物件")
        return None
    return data


def read(path: Path) -> str:
    """CLAUDE／CHATGPT／UNREADABLE；不丟例外。"""
    data = _load(path)
    if data is None:
        return UNREADABLE
    value = data.get("prefer")
    if value in (CLAUDE, CHATGPT):
        return value
    log.warning("開關檔沒有能用的選擇")
    return UNREADABLE


def save(path: Path, prefer: str) -> None:
    """換選擇，留住其他欄位（原本壞掉就重寫）。寫不進去丟 OSError，原本的檔不變。"""
    if prefer not in (CLAUDE, CHATGPT):
        raise ValueError("只能選 claude 或 chatgpt")
    with _SAVING:
        save_json(path, {**(_load(path) or {}), "prefer": prefer})
