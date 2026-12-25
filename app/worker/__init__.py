"""持久化事件處理：event_jobs 是待辦與去重依據，記憶體只用來喚醒。

- 文字：只有 @機器人（isSelf）才回覆；指令分派見 commands/。
  例外（不用 @）：引用機器人記帳訊息的固定格式、LIFF 表單送出的「📝 記帳：…」（有設定 LIFF 時）。
  固定格式指令直接處理；其他自由文字先在短交易內保留 LLM 名額（LLM_SLOTS 個，讀圖共用），
  背景呼叫文字意圖，程式護欄見 intent.py；LLM 失敗或名額滿 → 立即走規則路徑。
  讀圖記帳名額滿 → 回「忙碌」並標 rejected（SPEC §6.3）。
- 圖片：獨立背景下載任務，不被指令處理或 LLM 阻塞；不回覆。
- join / memberLeft：記錄最少資料，不回覆。memberJoined：記錄＋回歡迎卡（登記按鈕；SPEC §7.1）。

檔案分工：
- events.py：純函式（mention、postback 解析、卡片）與共用常數
- core.py：主迴圈、佇列交易、啟動恢復、逾時、LLM 名額、清理
- delivery.py：回覆送出與送出後紀錄
- text_handlers.py：文字／postback 分派、引用回覆、設定精靈、成員
- intent_flow.py：自由文字 LLM 意圖、學到的說法、回答提問
- fx_flow.py：換匯收據、結算台幣、匯率查詢
- image_flow.py：讀圖記帳與圖片下載
- items_flow.py：逐項分帳的讀品項（網頁觸發、背景讀、存進那筆帳）

work_left、MIN_EXTRACT_SEC 放在這裡、子模組執行時透過套件查（測試會 monkeypatch app.worker 上的這兩個名稱）。
"""

from __future__ import annotations

from ..context import work_left
from .events import (
    _GROUP_SETTINGS,
    _MESSAGE_ID_RE,
    BUSY_TEXT,
    CARD_COMMANDS,
    CLEANUP_INTERVAL_SEC,
    DOWNLOAD_WAIT_RESERVE,
    EXTRACT_FAILED_TEXT,
    MIN_EXTRACT_SEC,
    MIN_RETRY_SEC,
    TIMEOUT_TEXT,
    card_messages,
    deadline_for,
    entry_seqs,
    event_type_of,
    postback_command,
    replace_mentions,
    strip_self_mentions,
)
from .core import CoreMixin
from .delivery import DeliveryMixin
from .fx_flow import FxFlowMixin
from .image_flow import ImageFlowMixin
from .intent_flow import IntentFlowMixin
from .items_flow import ItemsFlowMixin
from .text_handlers import TextHandlersMixin


class Worker(CoreMixin, DeliveryMixin, TextHandlersMixin, IntentFlowMixin, FxFlowMixin, ImageFlowMixin,
             ItemsFlowMixin):
    """事件處理器；各關注點的方法分在同套件的 mixin 檔。"""


__all__ = [
    "BUSY_TEXT", "CARD_COMMANDS", "CLEANUP_INTERVAL_SEC", "DOWNLOAD_WAIT_RESERVE", "EXTRACT_FAILED_TEXT",
    "MIN_EXTRACT_SEC", "MIN_RETRY_SEC", "TIMEOUT_TEXT",
    "Worker", "card_messages", "deadline_for", "entry_seqs", "event_type_of",
    "postback_command", "replace_mentions", "strip_self_mentions", "work_left",
    "_GROUP_SETTINGS", "_MESSAGE_ID_RE",
]
