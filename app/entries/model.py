"""記帳的共用型別與常數：可回給使用者的錯誤、待選問題、LLM 工作計畫。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from .. import ledger
from ..extractor import CommandConstraints, MemberRef
from ..text_parser import Parsed

ROSTER_NOT_READY = "名單尚未確認，請直接指定分攤者（例：我跟阿明分），或請管理員「名單確認」"
NOT_REGISTERED = "請先登記：@我 我是 你的暱稱"
NO_SIGNAL = "要記帳嗎？請加上分法，例如「晚餐 120 全部分」"
PENDING = "pending"
DATE_PAST_DAYS = 60


class EntryError(Exception):
    """可直接回給使用者的錯誤。"""


class UnknownMember(EntryError):
    """名字對不到成員；candidates＝相近的已登記成員（可做成按鈕讓使用者選）。"""

    def __init__(self, message: str, name: str, candidates: list):
        super().__init__(message)
        self.name = name
        self.candidates = candidates


@dataclass
class UnknownWait:
    """規則路徑遇到名單上沒有的名字、要用的圖還在下載（virtual-members §5.4-F：選圖在出卡前）→ worker 在時限內
    等下載（同 EntryPlan.pending），選到圖再出卡（asks.member_choice）。mode／quoted_id／count 給 select_images 用。"""
    mode: str
    quoted_id: str | None
    count: int
    exc: UnknownMember
    info: dict
    text_fallback: "IntentPlan | None" = None


@dataclass
class Ask:
    """需要使用者按按鈕決定的事（多筆清單、幣別…）。"""
    kind: str
    payload: dict


class _Abort(Exception):
    """交易內發現無法寫入（例如成員在 LLM 期間被停用）→ 整批 rollback。"""


@dataclass
class ImageRef:
    message_id: str
    path: str
    event_at: str


@dataclass
class EntryPlan:
    """需要 LLM 的記帳工作（交給 worker 在 LLM 名額內執行）。"""
    mode: str
    sender_id: int
    payer_id: int
    payer_explicit: bool
    participant_ids: list[int]
    split_explicit: bool
    roster_ids: list[int]          # 啟用成員：模型回的 key 合不合法看這份（只付錢、只在指定時才算的人也是合法的）
    default_ids: list[int]         # 預設名單：模型回「除了某人」時從這份扣（virtual-members §5.5）
    occurred_on: str
    date_explicit: bool
    user_text: str
    members: list[MemberRef]
    count: int = 1
    quoted_id: str | None = None
    description: str | None = None
    override_minor: int | None = None
    override_currency: str | None = None
    images: list[ImageRef] = field(default_factory=list)
    pending: bool = False
    foreign: str | None = None        # 文字明寫了不支援的幣別（ZAR…）→ 不記帳，先問要記成預設幣別還是 TWD
    # 引用收據時文字只寫了單獨 $／¥（§5.5）：收據幣別在 symbol_codes 裡 → 用收據的；
    # 否則照文字路徑的規則：symbol_code（決定了）或按鈕問 symbol_ask
    symbol_codes: tuple[str, ...] = ()
    symbol_code: str | None = None
    symbol_ask: tuple[str, ...] = ()
    # 回找圖片只是猜測：找不到圖（含等下載後才確定）時改當文字記帳交給模型讀；None＝照舊回找不到圖片
    text_fallback: IntentPlan | None = None

    def constraints(self) -> CommandConstraints:
        return CommandConstraints(
            payer_key=f"m{self.payer_id}" if self.payer_explicit else None,
            participant_keys=tuple(f"m{i}" for i in self.participant_ids) if self.split_explicit else None,
            amount=ledger.format_minor(self.override_minor) if self.override_minor else None,
            currency=self.override_currency,
            description=self.description,
        )


@dataclass
class IntentPlan:
    """自由文字：先問 LLM 意圖（intent.py）。parsed 是規則解析結果，當護欄用。"""
    parsed: Parsed
    sender_id: int | None          # None＝未登記（只能用介紹、加入等指令；跟帳無關的訊息回固定一句）
    user_text: str
    members: list[MemberRef]
    today: date
    # 記帳當下剛加入（或按「是名單上的某某」換上去）的成員：視同句子裡有寫到（virtual-members §5.4-D 2；
    # 用 label 加入的人名字不在原句，否則過不了多筆的「有被提到」護欄）
    named: frozenset[int] = frozenset()
