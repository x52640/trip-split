"""LLM 輸出的 JSON schema 與共用常數（SPEC §8.2）。"""

from __future__ import annotations

from typing import Any

from ..currency import CODES as _CURRENCY_CODES

# 結算目標（多幣別 §5.5）：original＝原幣分開、任何支援幣別碼＝合併成它、null＝照群組設定；
# 沒有兆豐牌價的幣別（INR…）也讓模型照實回報，settle 才能說明不能當結算幣別（UB-01）
SETTLE_CURRENCY_ENUM = ["original", *_CURRENCY_CODES, None]
# 收據幣別（多幣別 §5.5）：支援清單＋OTHER（真的不在清單裡的幣別）＋null（看不出來）；line_items 每列同一個 enum
RECEIPT_CURRENCY_ENUM = [*_CURRENCY_CODES, "OTHER", None]

AMOUNT_RE = r"^-?\d+(\.\d{1,2})?$"
POSITIVE_AMOUNT_RE = r"^\d+(\.\d{1,2})?$"
CATEGORIES = ("food", "transport", "lodging", "ticket", "shopping", "other")
CONFIDENCES = ("high", "medium", "low")
_TEXT_CAP = 120


def _nullable_amount() -> dict[str, Any]:
    return {"anyOf": [{"type": "string", "pattern": AMOUNT_RE}, {"type": "null"}]}


MAX_LINE_ITEMS = 20

RECEIPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["image_index", "is_receipt", "merchant", "date", "currency", "total", "subtotal",
                 "discount", "service_charge", "tax", "tax_included", "rounding", "category",
                 "confidence", "note", "line_items"],
    "properties": {
        "image_index": {"type": ["integer", "null"]},
        "is_receipt": {"type": "boolean"},
        "merchant": {"type": ["string", "null"]},
        "date": {"anyOf": [{"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}, {"type": "null"}]},
        "currency": {"enum": RECEIPT_CURRENCY_ENUM},
        "total": _nullable_amount(),
        "subtotal": _nullable_amount(),
        "discount": {"anyOf": [{"type": "string", "pattern": POSITIVE_AMOUNT_RE}, {"type": "null"}]},
        "service_charge": _nullable_amount(),
        "tax": _nullable_amount(),
        "tax_included": {"type": ["boolean", "null"]},
        "rounding": _nullable_amount(),
        "category": {"enum": list(CATEGORIES)},
        "confidence": {"enum": list(CONFIDENCES)},
        "note": {"type": ["string", "null"]},
        "line_items": {"type": "array", "maxItems": MAX_LINE_ITEMS, "items": {
            "type": "object", "additionalProperties": False, "required": ["date", "merchant", "amount", "currency"],
            "properties": {
                "date": {"anyOf": [{"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"}, {"type": "null"}]},
                "merchant": {"type": ["string", "null"]},
                "amount": {"type": "string", "pattern": POSITIVE_AMOUNT_RE},
                "currency": {"enum": RECEIPT_CURRENCY_ENUM},
            }}},
    },
}



# chat＝任何跟帳無關的訊息（閒聊、旅遊、天氣…）：程式只回固定一句，不產生回覆內容（2026-12-17）
INTENTS = ("expense", "chat", "fx_quote", "query", "settle", "edit", "repay", "command",
           "unclear")
# intent=command：使用者要做某個固定指令（但沒照格式打）；程式寫入前一定先給「要這樣設定嗎？」確認卡
COMMAND_NAMES = ("我是", "別名", "成員", "名單確認", "成員停用", "成員啟用", "明細", "結算", "確認", "改", "刪",
                 "還款", "匯率", "說明", "選單", "設定", "表單", "分帳", "學到的", "忘記", "介紹",
                 "帳本", "加人", "加入", "後台", "加成員", "成員改名", "收款帳號")
_DATE = r"^\d{4}-\d{2}-\d{2}$"

MAX_TEXT_ITEMS = 12
MAX_COMMANDS = 3
QUERY_VIEWS = ("list", "spending", "personal", "pending")
_DATE_SCOPE = r"^\d{4}-\d{2}-\d{2}(\.\.\d{4}-\d{2}-\d{2})?$"
OPTIONAL_TEXT_KEYS = ("items", "commands", "view", "date_scope", "category", "person", "options", "currency",
                      "portions", "rest", "understanding", "amount_text", "new_people")
AMOUNT_TEXT_CAP = 30
# 金額的原文寫法（2026-12-10）：原文用中文數字、k 或簡單算式寫的，amount 填換算後的數字、amount_text 抄原文寫法，
# 程式換算核對；原文就是阿拉伯數字 → null（或等於 amount）
AMOUNT_TEXT: dict[str, Any] = {"type": ["string", "null"]}
MAX_PORTIONS = 12                   # 每人一組指定金額＝最多群組人數（group_conf.MAX_MEMBERS）
UNDERSTANDING_CAP = 300
# 分攤（§8.4a，2026-12-10 通用格式）：portions＝「這筆錢由這些人平分」（金額只放原文寫的數字）；
# rest＝總額扣掉所有 portion 後，剩下的由這些人平分（members 空＝沒有剩下，portion 加總要等於總額）。
# 沒有特殊分法 → portions []、rest null，照 participants／exclude 平分。
# 份數（§8.4a，2026-12-10）：每組可帶 weights [{member, weight}]（沒寫的人＝1 份；「阿傑出兩份」＝阿傑 weight 2）；
# per_member true＝amount 是「每人」金額（「一人 100」「各 500」），這組實際的錢＝amount × 份數加總。
MAX_WEIGHT = 20
WEIGHTS_SCHEMA: dict[str, Any] = {"type": "array", "maxItems": MAX_PORTIONS, "items": {
    "type": "object", "additionalProperties": False, "required": ["member", "weight"],
    "properties": {"member": {"type": "string"}, "weight": {"type": "integer", "minimum": 1, "maximum": MAX_WEIGHT}}}}
PORTIONS_SCHEMA: dict[str, Any] = {"type": "array", "maxItems": MAX_PORTIONS, "items": {
    "type": "object", "additionalProperties": False,
    "required": ["amount", "amount_text", "members", "per_member", "weights"],
    "properties": {"amount": {"type": "string", "pattern": POSITIVE_AMOUNT_RE}, "amount_text": AMOUNT_TEXT,
                   "members": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                   "per_member": {"type": "boolean"}, "weights": WEIGHTS_SCHEMA}}}
REST_SCHEMA: dict[str, Any] = {"anyOf": [
    {"type": "object", "additionalProperties": False, "required": ["members", "weights"],
     "properties": {"members": {"type": "array", "items": {"type": "string"}}, "weights": WEIGHTS_SCHEMA}},
    {"type": "null"}]}
MAX_OPTIONS = 4
# 讀圖的分法（image-custom-split D7、§5.2）：跟文字意圖同形狀（portions／rest／weights／per_member／amount_text）。
# total_override＝使用者寫的實付總額（不是收據上讀到的）；沒寫＝null。
TOTAL_OVERRIDE_SCHEMA: dict[str, Any] = {"anyOf": [
    {"type": "object", "additionalProperties": False, "required": ["amount", "amount_text"],
     "properties": {"amount": {"type": "string", "pattern": POSITIVE_AMOUNT_RE}, "amount_text": AMOUNT_TEXT}},
    {"type": "null"}]}
_PARTICIPANTS: dict[str, Any] = {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]}
# 選項（要問時 2–4 個完整讀法）：寫法照文字路徑的選項——participants 列出每個分攤的人（null＝整個預設名單），不用 exclude
SPLIT_OPTION_KEYS = ("payer", "participants", "portions", "rest", "total_override")
OPTIONAL_RESULT_KEYS = ("options",)

RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["receipts", "split", "needs_clarification", "clarification_reason", "options"],
    "properties": {
        "receipts": {"type": "array", "items": RECEIPT_SCHEMA},
        "split": {
            "type": "object",
            "additionalProperties": False,
            "required": ["payer", "participants", "exclude", "portions", "rest", "total_override", "description"],
            "properties": {
                "payer": {"type": ["string", "null"]},
                "participants": _PARTICIPANTS,
                "exclude": {"type": "array", "items": {"type": "string"}},
                "portions": PORTIONS_SCHEMA,
                "rest": REST_SCHEMA,
                "total_override": TOTAL_OVERRIDE_SCHEMA,
                "description": {"type": ["string", "null"]},
            },
        },
        "needs_clarification": {"type": "boolean"},
        "clarification_reason": {"type": ["string", "null"]},
        "options": {"type": "array", "maxItems": MAX_OPTIONS, "items": {
            "type": "object", "additionalProperties": False, "required": ["label", "resolved"],
            "properties": {"label": {"type": "string", "maxLength": 20}, "resolved": {
                "type": "object", "additionalProperties": False, "required": list(SPLIT_OPTION_KEYS),
                "properties": {"payer": {"type": ["string", "null"]}, "participants": _PARTICIPANTS,
                               "portions": PORTIONS_SCHEMA, "rest": REST_SCHEMA,
                               "total_override": TOTAL_OVERRIDE_SCHEMA}}}}},
    },
}

# 收據接續（image-custom-split §5.4）：長按回覆收據分攤提問卡之後，原句＋問答＋存起來的收據欄位再理解一次分法
# （不再讀圖）。輸出跟讀圖同一套 split／needs_clarification／options（RESULT_SCHEMA 去掉 receipts；收據由程式帶回）。
RECEIPT_FOLLOWUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["split", "needs_clarification", "clarification_reason", "options"],
    "properties": {k: RESULT_SCHEMA["properties"][k]
                   for k in ("split", "needs_clarification", "clarification_reason", "options")},
}

# 「語義不明 → 給選項」：選項只能導向唯讀查詢、結算、牌價、改帳格式說明，或指令確認卡（不會直接寫入）；
# repay／expense 只用在「是還款還是記帳（代墊）」：程式另出一張自己組字的二選一卡（金額、成員照樣驗證）
RESOLVED_INTENTS = ("query", "settle", "fx_quote", "command", "edit", "repay", "expense")
RESOLVED_KEYS = ("intent", "view", "date_scope", "category", "person", "settle_currency", "detail", "commands",
                 "amount", "amount_text", "payer", "participants", "description", "portions", "rest")
RESOLVED_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": list(RESOLVED_KEYS),
    "properties": {
        "intent": {"enum": list(RESOLVED_INTENTS)},
        "view": {"enum": ["list", "spending", "personal", "pending", None]},
        "date_scope": {"type": ["string", "null"]},
        "category": {"enum": [*CATEGORIES, None]},
        "person": {"type": ["string", "null"]},
        "settle_currency": {"enum": SETTLE_CURRENCY_ENUM},
        "detail": {"type": "boolean"},
        "commands": {"type": "array", "maxItems": 3, "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "args"],
            "properties": {"name": {"type": "string"}, "args": {"type": ["string", "null"]}}}},
        "amount": {"anyOf": [{"type": "string", "pattern": POSITIVE_AMOUNT_RE}, {"type": "null"}]},
        "amount_text": AMOUNT_TEXT,
        "payer": {"type": ["string", "null"]},
        "participants": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "description": {"type": ["string", "null"]},
        "portions": PORTIONS_SCHEMA,
        "rest": REST_SCHEMA,
    },
}

# 記帳當下發現名單上沒有的人（virtual-members §5.4-A）：頂層定義一次暫時代號（n1、n2…），成員欄位與選項只引用代號。
# name＝原句裡的稱呼；label＝name 只是稱謂時，模型給的以發話者暱稱開頭的名字；maybe＝可能就是名單上這位的成員 key。
MAX_NEW_PEOPLE = 3
TEMP_KEY_RE = r"^n\d{1,2}$"
NEW_PEOPLE_SCHEMA: dict[str, Any] = {"type": "array", "maxItems": MAX_NEW_PEOPLE, "items": {
    "type": "object", "additionalProperties": False, "required": ["key", "name", "label", "maybe"],
    "properties": {"key": {"type": "string"}, "name": {"type": "string"}, "label": {"type": ["string", "null"]},
                   "maybe": {"type": "array", "items": {"type": "string"}}}}}

TEXT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    # understanding 放第一個：模型先用一兩句寫出理解，再填其他欄位（只記 log／回歸測試看，不給使用者）
    "required": ["understanding", "intent", "amount", "amount_text", "description", "payer", "participants", "exclude", "portions",
                 "rest", "date", "needs_clarification", "clarification_reason", "settle_currency", "detail", "items", "commands", "view", "date_scope",
                 "category", "person", "options", "currency", "new_people"],
    "properties": {
        "understanding": {"type": "string"},
        "intent": {"enum": list(INTENTS)},
        "currency": {"type": ["string", "null"]},
        "amount": {"anyOf": [{"type": "string", "pattern": POSITIVE_AMOUNT_RE}, {"type": "null"}]},
        "amount_text": AMOUNT_TEXT,
        "description": {"type": ["string", "null"]},
        "payer": {"type": ["string", "null"]},
        "participants": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "exclude": {"type": "array", "items": {"type": "string"}},
        "portions": PORTIONS_SCHEMA,
        "rest": REST_SCHEMA,
        "date": {"anyOf": [{"type": "string", "pattern": _DATE}, {"type": "null"}]},
        "needs_clarification": {"type": "boolean"},
        "clarification_reason": {"type": ["string", "null"]},
        "settle_currency": {"enum": SETTLE_CURRENCY_ENUM},
        "detail": {"type": "boolean"},
        "view": {"enum": [*QUERY_VIEWS, None]},
        "date_scope": {"anyOf": [{"enum": ["all", "today", "yesterday"]},
                                 {"type": "string", "pattern": _DATE_SCOPE}, {"type": "null"}]},
        "category": {"enum": [*CATEGORIES, None]},
        "person": {"type": ["string", "null"]},
        "options": {"type": "array", "maxItems": MAX_OPTIONS, "items": {
            "type": "object", "additionalProperties": False, "required": ["label", "resolved"],
            "properties": {"label": {"type": "string", "maxLength": 20}, "resolved": RESOLVED_SCHEMA}}},
        "new_people": NEW_PEOPLE_SCHEMA,
        "commands": {"type": "array", "maxItems": MAX_COMMANDS, "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "args"],
            "properties": {"name": {"enum": list(COMMAND_NAMES)}, "args": {"type": ["string", "null"]}}}},
        "items": {"type": "array", "maxItems": MAX_TEXT_ITEMS, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["description", "amount", "amount_text", "payer", "participants", "exclude"],
            "properties": {
                "description": {"type": ["string", "null"]},
                "amount": {"type": "string", "pattern": POSITIVE_AMOUNT_RE},
                "amount_text": AMOUNT_TEXT,
                "payer": {"type": ["string", "null"]},
                "participants": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
                "exclude": {"type": "array", "items": {"type": "string"}},
            }}},
    },
}

