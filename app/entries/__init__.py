"""記帳指令：決定模式、解析付款人／分攤者、選圖、驗證抽取結果、交易式寫入（SPEC §7.4、§8）。

模式（SPEC §7.4 的優先順序）：
- quote：有引用 → 只處理被引用的圖；句子交給讀圖模型理解（分法、實付總額；image-custom-split §5.2），文字明寫的幣別是手動覆蓋。
- recent：「記最近 N 張」→ 恰好 N 張。
- text：文字有唯一金額 → 規則記帳，不經 LLM。
- intent：其他自由文字 → 先交 LLM 理解意圖（intent.py 當護欄）；LLM 失敗或名額滿才走下面的規則。
- 規則備援：有唯一金額＋記帳訊號 → 文字記帳；多個金額 → 請使用者澄清。
- lookback：沒有金額但有分攤／付款語意 → 自己最近一張未使用圖片。

子模組（依賴由上往下，無循環）：
- model：錯誤、Ask、EntryPlan／IntentPlan、ImageRef、共用常數
- roster：名單與成員解析（who、resolve_split）
- images：選圖
- foreign：幣別怎麼決定（pick_currency）、不支援幣別的顯示文字與選項
- asks：待選問題（ask_reply、member_choice、foreign_choice、clarify_reply）
- commit：寫入（commit_text、commit_items、commit_extraction*）
- plan：plan() 入口
- recent_receipt：傳完圖直接打字（沒引用）先問要不要用剛才的收據（image-custom-split §5.2 Q5）
- recent_pick：記最近 N 張＋每人金額或總額 → 選一張套用（image-custom-split Q3）
- receipt_ask：收據分攤提問卡（引用收據的分法對不上或模型要問；按鈕、長按回覆；image-custom-split §5.4）
外部一律 `from app import entries` 或 `from app.entries import X`；這裡轉出所有原本的名字。
"""

from __future__ import annotations

from .model import (DATE_PAST_DAYS, NO_SIGNAL, NOT_REGISTERED, PENDING, ROSTER_NOT_READY, Ask, EntryError,
                    EntryPlan, ImageRef, IntentPlan, QuotedEntry, UnknownMember, _Abort)
from .roster import Roster, aliases_of, llm_name, member_refs, resolve_split, similar_members, who
from .images import _owner_text, _pending_image_jobs, image_paths, latest_unrecorded, pinned_images, select_images
from .foreign import (SUPPORTED, Pick, _foreign_money, _short, foreign_card, foreign_label, foreign_targets,
                      pick_currency, unknown_choices)
from .asks import _split_text, ask_reply, clarify_reply, currency_choice, foreign_choice, member_choice
from .commit import (TEXT_EXAMPLE, _card, _created_text, _image_item, _line_items,
                     _read_items, _receipt_date, _with_cards, commit_extraction, commit_extraction_safe,
                     commit_items, commit_text, items_reply, receipt_currency, wants_items)
from .plan import _CN, RECENT_N, _llm_text, plan
from . import receipt_ask  # noqa: E402
from . import recent_receipt  # noqa: E402
from . import recent_pick  # noqa: E402
