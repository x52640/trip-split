"""記帳的共用型別與常數：可回給使用者的錯誤、待選問題、LLM 工作計畫。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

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
class QuotedEntry:
    """@ 引用記帳卡（QE-01），或已記帳、沒刪除的收據（image-custom-split §5.2）：worker 走引用記帳卡改帳那條路
    （模型判斷改這筆 → 確認卡；不是、或模型不能用 → 記帳卡走一般路由，收據回這筆的記帳卡）。
    seqs：那張卡的帳（Ctx.quoted_seqs），或這張圖記出來、還沒刪除的帳（ledger.image_seqs）；好幾筆 → 請他指定編號。"""
    seqs: list[int]


@dataclass
class EntryPlan:
    """需要 LLM 的記帳工作（交給 worker 在 LLM 名額內執行）。
    選到圖之後句子一律交給讀圖模型理解（image-custom-split §5.2、D7）：付款人、分攤者、分法、使用者寫的總額、描述
    都以模型為準；規則解析（parsed）只留原文數字候選（事實檢查用）、明寫的幣別與日期、混幣錯誤。"""
    mode: str
    sender_id: int
    parsed: Parsed                 # 規則解析結果：只給事實檢查用（intent.resolve_people／_written）
    occurred_on: str
    date_explicit: bool
    user_text: str
    members: list[MemberRef]
    count: int = 1
    quoted_id: str | None = None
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
    # 使用者除了選圖（引用、「記最近 N 張」）之外有沒有寫字（@提及也算）：有寫 → 模型的疑問可能是分法，一律先問（IS-04）
    wrote: bool = False
    answer: str = ""                  # 按下的按鈕字（見 IntentPlan.answer）

    def constraints(self) -> CommandConstraints:
        """給讀圖模型的 fixed：只剩原文明寫的幣別（付款人、分攤者、金額、描述都交給模型；§5.2）。"""
        return CommandConstraints(currency=self.override_currency)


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
    answer: str = ""                  # 按下的按鈕字：等於使用者自己打的回答，名單沒確認時一起比對名字（RD-01）
    # 傳完圖直接打字（image-custom-split §5.2 Q5）：可以先問「剛才傳的收據要用這組分法嗎？」。
    # plan(lookback=False)（按了題目的答案、學到的說法第二段、〔另記一筆〕）→ False，不再問
    recent_image: bool = True
