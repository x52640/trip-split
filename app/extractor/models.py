"""Extractor 介面與輸出型別（SPEC §8.2）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .fx import FxReceipt
    from .items import ItemsReceipt


class ExtractorError(Exception):
    """code：timeout / schema / cli / token / disabled。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class MemberRef:
    key: str      # m<member_id>，只在本群組有效
    name: str
    # 代加入的成員（virtual-members §5.6）才有：負責人的 key；沒有有效的負責人、或是真人 → None（不送給模型）
    cared_by: str | None = None
    in_all: bool = True       # 算不算進「全部分」（預設名單）；只有 False 才送給模型


@dataclass(frozen=True)
class CommandConstraints:
    """規則解析已確定的部分；LLM 不得改寫。"""
    payer_key: str | None = None
    participant_keys: tuple[str, ...] | None = None
    amount: str | None = None
    currency: str | None = None
    description: str | None = None


@dataclass
class Receipt:
    image_index: int | None
    is_receipt: bool
    merchant: str | None
    date: str | None
    currency: str | None
    total: str | None
    subtotal: str | None
    discount: str | None
    service_charge: str | None
    tax: str | None
    tax_included: bool | None
    rounding: str | None
    category: str
    confidence: str
    note: str | None = None
    # 一張圖是「多筆不同消費的清單」（不同日期／店家、沒有一個總額）時才有；每筆 {date, merchant, amount}
    line_items: list[dict] = field(default_factory=list)
    # 圖上沒印總額、total 是程式把品項加起來的（items.sum_items）：讀到的品項（ItemsReceipt.as_dict()）。None＝total 是讀到的
    summed_items: dict | None = None

    def as_dict(self) -> dict[str, Any]:
        """summed_items 沒有就不列：其他收據存的內容跟以前一樣。"""
        return {k: v for k, v in self.__dict__.items() if k != "summed_items" or v is not None}


@dataclass
class ExtractionResult:
    receipts: list[Receipt]
    description: str | None = None
    payer_key: str | None = None
    participant_keys: list[str] | None = None
    exclude_keys: list[str] = field(default_factory=list)
    needs_clarification: bool = False
    clarification_reason: str | None = None
    # 分法（image-custom-split D7）：欄位名稱、寫法跟 TextIntent 同一套（parse._portion_fields 共用）；
    # 一般平分＝portions []、rest_keys []。入帳的事實檢查跟文字路徑共用（intent.resolve_people；IS-04）。
    portions: list[tuple[str, list[str]]] = field(default_factory=list)
    rest_keys: list[str] = field(default_factory=list)
    portion_texts: list[str | None] = field(default_factory=list)
    portion_per_member: list[bool] = field(default_factory=list)
    portion_weights: list[dict[str, int]] = field(default_factory=list)
    rest_weights: dict[str, int] = field(default_factory=dict)
    rest_closed: bool = False                # rest 明寫 {members: []}（null 不算）；IS-04 的兩個例外只認這個
    total_override: str | None = None        # 使用者寫的實付總額（不是收據讀到的）；沒寫＝None
    total_override_text: str | None = None   # 它的原文寫法（中文數字、k、算式時才有）
    # 要問時的完整讀法：[(按鈕文字, resolved {payer, participants, portions, rest, total_override})]，
    # 每個都已用 split_fields 驗過格式；不合格式的直接丟掉（同文字路徑的 options）
    options: list[tuple[str, dict]] = field(default_factory=list)
    raw: dict | None = field(default=None, repr=False, compare=False)   # 模型原始輸出（log／回歸測試用）
    # 讀圖沒有「這筆也算她」（spec r2 F2：模型把人一個個列出）；永遠空，只為了跟 TextIntent 共用 intent.resolve_people
    include_keys: list[str] = field(default_factory=list)


@dataclass
class TextItem:
    """一句話記多筆（每筆各自平分）。participant_keys／exclude_keys 都沒有＝用整句的預設分法。"""
    description: str | None
    amount: str
    payer_key: str | None = None
    participant_keys: list[str] | None = None
    exclude_keys: list[str] = field(default_factory=list)
    amount_text: str | None = None       # 原文裡這個金額的寫法（中文數字、k、算式時才有意義；程式換算核對）
    include_keys: list[str] = field(default_factory=list)   # 「這筆也算她」（只給程式用，見 TextIntent.include_keys）


@dataclass
class TextIntent:
    """自由文字的意圖。程式會再以規則護欄檢查（app/intent.py）。"""
    intent: str                          # expense / chat（跟帳無關）/ query / settle / … / unclear
    amount: str | None = None
    description: str | None = None
    payer_key: str | None = None
    participant_keys: list[str] | None = None
    exclude_keys: list[str] = field(default_factory=list)
    date: str | None = None
    query: str | None = None             # 明細的日期 all / today / yesterday / YYYY-MM-DD（由 date_scope 推得）
    needs_clarification: bool = False
    clarification_reason: str | None = None
    settle_currency: str | None = None   # settle：None＝照群組結算幣別（預設台幣），"TWD"＝合併台幣，"original"＝原幣分開
    detail: bool = False                 # settle：要看推演過程
    items: list[TextItem] = field(default_factory=list)   # expense：一句話多筆（≥2）；頂層分法＝其他筆的預設
    view: str | None = None              # query：list／spending／personal／pending
    date_scope: str | None = None        # query：all／today／yesterday／YYYY-MM-DD／YYYY-MM-DD..YYYY-MM-DD
    category: str | None = None          # query：CATEGORIES 之一
    person_key: str | None = None        # query：查誰（成員 key）
    options: list[tuple[str, dict]] = field(default_factory=list)  # unclear／expense 要提問：[(按鈕文字, 已驗證的完整意圖物件)]
    commands: list[tuple[str, str | None]] = field(default_factory=list)  # command：[(指令名, 參數)]，最多 3 個
    currency: str | None = None          # expense／repay：文字裡明寫的幣別 ISO 代碼（含不支援的 ZAR…）；沒寫＝None
    # expense 的分攤（§8.4a）：[(原文寫的金額, [成員 key])]＝這筆錢由這些人平分；rest_keys＝剩下的錢由誰平分
    portions: list[tuple[str, list[str]]] = field(default_factory=list)
    rest_keys: list[str] = field(default_factory=list)
    portion_texts: list[str | None] = field(default_factory=list)   # 跟 portions 一一對應：該金額的原文寫法
    portion_per_member: list[bool] = field(default_factory=list)   # 跟 portions 一一對應：金額是「每人」的
    portion_weights: list[dict[str, int]] = field(default_factory=list)   # 跟 portions 一一對應：{key: 份數}（沒寫＝1）
    rest_weights: dict[str, int] = field(default_factory=dict)      # rest 的份數 {key: 份數}
    amount_text: str | None = None       # amount 的原文寫法（「1千2」「兩百五」「1.2k」「90*3」）；程式換算後要等於 amount
    understanding: str | None = None     # 模型先寫的理解（只記 log／回歸測試看）
    # 名單上沒有的人（virtual-members §5.4-A）：[{key, name, label, maybe}]，只做了格式整理；程式另做語意檢查
    # （app/inline_add.py），不過就當沒給。只在 expense／repay／unclear 帶出來。
    new_people: list[dict] = field(default_factory=list)
    # 「這筆也算她」（§5.4-B 〔一起分〕遇到「誰分」是空的）：只給程式用（意圖物件的 "_also"，模型輸出的一律丟掉），
    # 跟 exclude_keys 相反：照一般全部分展開後，這些人不在裡面就加進去
    include_keys: list[str] = field(default_factory=list)
    raw: dict | None = field(default=None, repr=False, compare=False)
    # 使用者按了程式出的〔✅ 是，記 N〕（存在伺服器端的按鈕題目裡）才是 True；parse_text_intent 永遠不設，
    # 模型輸出寫什麼都改不了它（intent._amount 數量確認）
    amount_confirmed: bool = field(default=False, compare=False)   # 模型原始輸出（log／回歸測試用）


class Extractor(Protocol):
    async def extract(
        self,
        images: list[Path],
        user_text: str,
        members: list[MemberRef],
        sender_key: str,
        constraints: CommandConstraints,
        timeout: float,
    ) -> ExtractionResult: ...

    async def extract_text(
        self,
        user_text: str,
        members: list[MemberRef],
        sender_key: str,
        today: str,
        timeout: float,
        examples: list[dict] | None = None,
        quoted_entry: dict | None = None,
        followup: list[dict] | None = None,
    ) -> TextIntent: ...

    async def extract_receipt_followup(
        self,
        receipts: list[dict],
        user_text: str,
        members: list[MemberRef],
        sender_key: str,
        constraints: CommandConstraints,
        followup: list[dict],
        timeout: float,
    ) -> ExtractionResult: ...

    async def extract_fx(self, image: Path, timeout: float) -> FxReceipt: ...

    async def extract_items(self, image: Path, timeout: float) -> ItemsReceipt: ...
