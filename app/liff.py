"""M4c LIFF 記帳表單：連結簽章、固定格式訊息（格式化／解析）、表單資料、ID token 驗證。

流程：群組裡 @我 記帳 → 卡片按鈕開 https://liff.line.me/{LIFF_ID}?t=<token>
→ 表單 POST /liff/api/form 取得成員名單（唯讀）→ 送出時 liff.sendMessages 以使用者名義發
「📝 記帳：晚餐 1200 TWD｜付：Remus｜分：Remus、阿明｜日期：2026-12-08」
→ 機器人不需 @ 就認得這個格式，照一般文字記帳寫入（身分來自 webhook 簽章）。

不只一人付（MP-04，只有新增）：「付：」每人一段「小美 2000、阿明 1000」（寫法同「分：」，金額＝各付多少、加總＝總額）
→ 一位付款人記一筆。一人付的訊息不變；修改訊息只收一位付款人。

記帳卡〔✏️ 修改〕：同一個表單多帶 e=編號 → API 回 edit 預填 → 送出「✏️ 修改 #12：…｜分：…（或 不變）｜日期：…」
→ 機器人免 @ 辨識，走打字「改 #N」同一套權限與 ledger.update_expense（commands/liff_form.liff_edit）。

格式只有這裡一份（Python）；app/static/liff/add.js 的 buildMessage／buildEdit 必須產生完全相同的字串（有測試比對）。
網頁一律送實際勾的名字，不送「分：全部」（virtual-members §5.5：表單打開後名單可能變了）；「全部」只剩手打的人會用，
伺服器照舊認得（照預設名單展開）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

import httpx

from . import currency, item_split, ledger
from .config import Settings
from .extractor import items as receipt_items

PREFIX = "📝 記帳："
EDIT_PREFIX = "✏️ 修改 #"                         # 記帳卡〔✏️ 修改〕開的表單送出「✏️ 修改 #12：…」
KEEP = "不變"                                     # 修改訊息的「分：不變」＝保留原本的分攤（自訂分攤的帳）
OPEN_WORDS = {"記帳", "add", "記一筆", "填表", "填單", "表單"}     # @我 ＋這些字（沒有金額）→ 表單卡片
SPLIT_WORD = "分帳"                               # @我 分帳 → 填表記帳／看結算 二選一
LEDGER_WORDS = {"帳本", "網頁帳本"}                 # @我 ＋這些字 → 網頁帳本（M5）卡片
ALL = "全部"
TOKEN_TTL_SEC = 30 * 86400
URI_MAX = 1000                                    # LINE 按鈕連結的長度上限
DEFAULT_DESCRIPTION = "未填名目"
MAX_DESCRIPTION = 40                              # 同文字記帳的描述上限
BAD_TEXT = re.compile(r"[｜：、\r\n]")             # 名字／名目裡不能有的字（會破壞格式）
VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"

_BODY = (r"(?:(?P<desc>[^｜\r\n]+?) )?(?P<amount>\d+(?:\.\d+)?) (?P<cur>[A-Z]{3})"
         r"｜付：(?P<payer>[^｜\r\n]+)｜分：(?P<split>[^｜\r\n]+)｜日期：(?P<date>\d{4}-\d{2}-\d{2})$")
_MESSAGE = re.compile(r"^📝 記帳：" + _BODY)
TRIP_WORD = "｜旅程碼 "                            # 修改訊息尾端的旅程記號（§5.7a；舊表單沒帶）
_TRIP = r"(?:｜旅程碼 (?P<tr>[0-9a-z]{1,16}))?"
VERSION_WORD = "｜版本 "                          # 修改訊息的版本記號（image-custom-split §5.1；舊表單沒帶）
_VERSION = r"(?:｜版本 (?P<ver>[0-9a-f]{10}))?"
_EDIT_MESSAGE = re.compile(r"^✏️ 修改 #(?P<seq>\d{1,9})：" + _BODY.removesuffix("$") + _VERSION + _TRIP + "$")

# 「分：」每人一段（image-custom-split §5.1）：「阿明 100」＝指定金額、「阿傑 x2」＝份數、「小王」＝平分（剩下的）。
# 伺服器解析：每段先整段比對名字（LINE 顯示名稱可能有空白，甚至像「John x2」）；不是名字才看最後一個空白後面
# 是不是金額或「x＋數字」（read_part）。舊格式（純名字、全部、不變）就是每段只有名字。
_PART_AMOUNT = re.compile(r"\d+(?:\.\d+)?")
_PART_WEIGHT = re.compile(r"x(\d{1,3})")


class FormatError(ValueError):
    """訊息格式不對（訊息文字可直接回給使用者）。"""


@dataclass(frozen=True)
class FormEntry:
    amount: str                     # 照打的十進位字串（無千分位）
    currency: str
    payer: str
    splitters: tuple[str, ...] | None   # None＝全部
    date: str                       # YYYY-MM-DD
    description: str = ""
    payers: tuple[str, ...] = ()    # 不只一人付：每人一段「小美 2000」（split_part）；這時 payer 是空字串


@dataclass(frozen=True)
class EditEntry:
    """「✏️ 修改 #N：…」＝這筆帳改成表單上的樣子。keep_split＝「分：不變」（保留原本的分攤，例如自訂分攤）。"""
    seq: int
    entry: FormEntry                # entry.splitters 在 keep_split 時是 None（沒有意義）
    keep_split: bool = False
    tr: str | None = None           # 旅程碼（開表單時群組的 trip_ref）；None＝舊表單沒帶（只在 legacy 群組有效）
    ver: str | None = None          # 版本記號（開表單時 edit_data 給的 edit_version）；None＝舊表單沒帶


@dataclass(frozen=True)
class SplitPart:
    """「分：」裡的一段。amount＝指定金額（照打的十進位字串）；weight＝份數；都 None＝平分（剩下的）。"""
    name: str
    amount: str | None = None
    weight: int | None = None


def split_part(name: str, amount: str | None = None, weight: int | None = None) -> str:
    """一段的固定寫法（add.js 要一字不差）：名字、名字＋空白＋金額、名字＋空白＋x份數。"""
    if amount is not None and weight is not None:
        raise FormatError("同一個人不能同時寫金額和份數")
    if amount is not None:
        if not _PART_AMOUNT.fullmatch(amount):
            raise FormatError(f"{name} 的金額格式不對")
        return f"{name} {amount}"
    if weight is not None:
        if isinstance(weight, bool) or not isinstance(weight, int) or not 0 <= weight < 1000:
            raise FormatError(f"{name} 的份數格式不對")
        return f"{name} x{weight}"
    return name


def read_part(segment: str, is_name) -> SplitPart:
    """一段 → SplitPart。is_name(字串)：這個字串是不是表單上的名字。先整段比名字；不是才看最後一個空白後面。
    兩種都不是 → 整段當名字（呼叫端回「找不到成員」）。"""
    if is_name(segment):
        return SplitPart(segment)
    head, sep, tail = segment.rpartition(" ")
    head = head.strip()
    if sep and head:
        if _PART_AMOUNT.fullmatch(tail):
            return SplitPart(head, amount=tail)
        if m := _PART_WEIGHT.fullmatch(tail):
            return SplitPart(head, weight=int(m[1]))
    return SplitPart(segment)


def is_form_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(PREFIX)


def is_edit_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(EDIT_PREFIX)


def _body(e: FormEntry, keep_split: bool = False) -> str:
    if e.payers and len(e.payers) < 2:
        raise FormatError("付款人至少要兩位")
    payers = e.payers or (e.payer,)
    names = [*payers, *(() if keep_split else (e.splitters or ()))]
    if any(not n or BAD_TEXT.search(n) for n in names):
        raise FormatError("成員名字含有 ｜ ： 、 或換行，不能用表單記帳")
    if not keep_split and e.splitters is not None and not e.splitters:
        raise FormatError("至少要有一位分攤者")
    desc = " ".join(e.description.split())
    if BAD_TEXT.search(desc) or len(desc) > MAX_DESCRIPTION:
        raise FormatError(f"名目不能有 ｜ ： 、，最多 {MAX_DESCRIPTION} 字")
    split = KEEP if keep_split else ALL if e.splitters is None else "、".join(e.splitters)
    head = f"{desc} " if desc else ""
    return f"{head}{e.amount} {e.currency}｜付：{'、'.join(payers)}｜分：{split}｜日期：{e.date}"


EDIT_ONE_PAYER = "修改一次只能填一位付款人，請重新按〔✏️ 修改〕"


def format_message(e: FormEntry) -> str:
    return PREFIX + _body(e)


def format_edit(e: EditEntry) -> str:
    if e.entry.payers:
        raise FormatError(EDIT_ONE_PAYER)
    if e.tr is not None and not re.fullmatch(r"[0-9a-z]{1,16}", e.tr):
        raise FormatError("旅程碼不對，請重新按〔✏️ 修改〕")
    if e.ver is not None and not re.fullmatch(r"[0-9a-f]{10}", e.ver):
        raise FormatError("版本記號不對，請重新按〔✏️ 修改〕")
    return (f"{EDIT_PREFIX}{e.seq}：" + _body(e.entry, e.keep_split) + (VERSION_WORD + e.ver if e.ver else "")
            + (TRIP_WORD + e.tr if e.tr else ""))


def _entry(m: re.Match, keep_ok: bool = False) -> tuple[FormEntry, bool]:
    split = m["split"].strip()
    keep = keep_ok and split == KEEP
    splitters = None if split == ALL or keep else tuple(n.strip() for n in split.split("、"))
    if splitters is not None and any(not n for n in splitters):
        raise FormatError("分攤者名單格式不對，請重新填表")
    desc = (m["desc"] or "").strip()
    if len(desc) > MAX_DESCRIPTION:
        raise FormatError(f"名目最多 {MAX_DESCRIPTION} 字")
    payers = tuple(n.strip() for n in m["payer"].split("、"))      # 名字不能有「、」：有＝不只一人付
    if any(not n for n in payers):
        raise FormatError("付款人格式不對，請重新填表")
    if len(payers) == 1:
        return FormEntry(m["amount"], m["cur"], payers[0], splitters, m["date"], desc), keep
    return FormEntry(m["amount"], m["cur"], "", splitters, m["date"], desc, payers), keep


def parse_message(text: str) -> FormEntry:
    m = _MESSAGE.match(text.strip())
    if not m:
        raise FormatError("表單訊息格式不對（請不要手動修改送出的文字），請重新填表")
    return _entry(m)[0]


def edit_seq(text: str) -> int | None:
    """修改訊息裡的編號（格式壞了也盡量讀出來，讓錯誤卡的〔重新填表〕能開回同一筆）。"""
    m = re.match(r"^✏️ 修改 #(\d{1,9})", text.strip()) if isinstance(text, str) else None
    return int(m[1]) if m else None


def parse_edit(text: str) -> EditEntry:
    m = _EDIT_MESSAGE.match(text.strip())
    if not m:
        raise FormatError("修改訊息格式不對（請不要手動修改送出的文字），請重新按〔✏️ 修改〕")
    entry, keep = _entry(m, keep_ok=True)
    if entry.payers:
        raise FormatError(EDIT_ONE_PAYER)
    return EditEntry(int(m["seq"]), entry, keep, m["tr"], m["ver"])


# ---- 逐項分網頁：誰吃了哪些品項（app/commands/liff_items.py）----
# 群組裡看到的（format_items；伺服器產生，網頁只負責送）：
#   🧾 逐項分 #12
#   阿明：叻沙、榴槤冰（2 人分）
#   小美：榴槤冰（2 人分）
#   其他大家平分
# 選了什麼存在草稿（app/item_drafts.py），機器人用發訊者＋整段文字找回來。草稿裡存的是下面這種「帶代碼」的格式
# （items_code）；LI-04 以前的網頁直接把它送進群組，現在還收（網頁開著或快取住的時候部署新版）：
#   🧾 逐項分 #12
#   （中間幾行給人看，不讀）
#   ｜項 2-15_3-16.17_6-15｜版本 xxxxxxxxxx｜旅程碼 ab12cd
# 只認第一行的編號與最後一行：「品項編號-成員編號.成員編號」，品項從 1 起算、照編號排；一項都沒點寫「｜項 0」。
# legacy 群組不帶旅程碼。

ITEMS_PREFIX = "🧾 逐項分 #"
ITEMS_CODE = "｜項 "
MAX_TEXT = 5000                                     # LINE 一則文字訊息的上限（照 UTF-16 算：一個表情符號算 2）
_ITEMS_HEAD = re.compile(r"🧾 逐項分 #([0-9]{1,9})")
_ITEMS_TAIL = re.compile(r"｜項 (?P<picks>0|[0-9]{1,3}-[0-9]{1,9}(?:\.[0-9]{1,9})*(?:_[0-9]{1,3}-[0-9]{1,9}(?:\.[0-9]{1,9})*)*)"
                         r"｜版本 (?P<ver>[0-9a-f]{10})" + _TRIP)
ITEMS_BAD_FORMAT = "逐項分訊息格式不對（請不要手動修改送出的文字），請回到記帳卡重新開啟"
ITEMS_STALE = "#{seq} 在你打開網頁之後被改過，請重新開啟逐項分"
ITEMS_MISMATCH = "這張收據的品項加起來跟總額對不上，不能逐項分。"
ITEMS_NO_SOURCE = "#{seq} 不能逐項分（要是連著一張收據照片的帳，而且沒有分開記成好幾筆）"
ITEMS_NO_DRAFT = "請從記帳卡重新開啟逐項分"
ITEMS_UNREAD = "還沒有 #{seq} 的收據品項，請重新開啟逐項分"
ITEMS_ALONE = "啟用中的成員不到 2 位，不用逐項分"


@dataclass(frozen=True)
class ItemsEntry:
    seq: int
    picks: dict[int, tuple[int, ...]]   # {品項編號（1 起算）: 成員編號}；沒列的＝大家平分
    ver: str
    tr: str | None = None               # None＝沒帶（只在 legacy 群組有效）


def is_items_message(text: str) -> bool:
    return isinstance(text, str) and text.lstrip().startswith(ITEMS_PREFIX)


def format_items(data: dict, picks: dict[int, list[int]]) -> str:
    """data＝items_data 的 ready 資料；picks＝{品項編號: [成員編號]}（空的＝大家，不列）。"""
    items = [{"n": it["n"], "m": sorted(picks.get(it["i"]) or [])} for it in data["items"]]
    names = {m["id"]: m["name"] for m in data["members"]}
    text = ""
    for limit in range(item_split.NOTE_ITEMS, -1, -1):          # 人多、名字又長才會超過：每人少列幾樣
        text = "\n".join([f"{ITEMS_PREFIX}{data['seq']}", *item_split.note_lines(items, data["pool"], names.get, limit)])
        if len(text.encode("utf-16-le")) // 2 <= MAX_TEXT:
            break
    return text


def items_code(data: dict, picks: dict[int, list[int]]) -> str:
    """同一份選擇的「帶代碼」格式（存進草稿；parse_items 讀回來）。"""
    code = "_".join(f"{i}-{'.'.join(map(str, sorted(who)))}" for i, who in sorted(picks.items()) if who) or "0"
    return (f"{ITEMS_PREFIX}{data['seq']}\n{ITEMS_CODE}{code}{VERSION_WORD}{data['ver']}"
            + (TRIP_WORD + data["tr"] if data["tr"] else ""))


def has_items_code(text: str) -> bool:
    """帶代碼的舊訊息。新訊息的最後一行一定不是這樣：名字裡的「｜」已經換掉（item_split.plain）。"""
    return text.strip().split("\n")[-1].startswith(ITEMS_CODE)


def parse_items(text: str) -> ItemsEntry:
    lines = text.strip().split("\n")
    head, tail = _ITEMS_HEAD.fullmatch(lines[0].strip()), _ITEMS_TAIL.fullmatch(lines[-1].strip())
    if not head or not tail:
        raise FormatError(ITEMS_BAD_FORMAT)
    picks: dict[int, tuple[int, ...]] = {}
    for part in tail["picks"].split("_") if tail["picks"] != "0" else ():
        item, who = part.split("-")
        ids = tuple(int(m) for m in who.split("."))
        if int(item) in picks or len(set(ids)) != len(ids):
            raise FormatError(ITEMS_BAD_FORMAT)
        picks[int(item)] = ids
    return ItemsEntry(int(head[1]), picks, tail["ver"], tail["tr"])


# ---- 加入網頁（2026-12-16）：「🙋 加入：Remus｜別名：R、林林」（沒別名就不帶「｜別名：」段）----
# app/static/liff/join.js 的 buildJoin 必須產生完全相同的字串（tests/test_liff_join.py 用 node 比對）。

JOIN_PREFIX = "🙋 加入："
JOIN_ALIAS = "｜別名："
_JOIN_MESSAGE = re.compile(r"^🙋 加入：(?P<name>[^｜\r\n]+?)(?:｜別名：(?P<aliases>[^｜\r\n]+))?$")


@dataclass(frozen=True)
class JoinEntry:
    name: str
    aliases: tuple[str, ...] = ()


def is_join_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(JOIN_PREFIX)


def format_join(e: JoinEntry) -> str:
    name = e.name.strip()
    aliases = [a.strip() for a in e.aliases if a.strip()]
    if not name:
        raise FormatError("請填名字")
    if any(BAD_TEXT.search(n) for n in [name, *aliases]):
        raise FormatError("名字和別名不能有 ｜ ： 、 或換行")
    return JOIN_PREFIX + name + (JOIN_ALIAS + "、".join(aliases) if aliases else "")


def parse_join(text: str) -> JoinEntry:
    m = _JOIN_MESSAGE.match(text.strip())
    if not m or not m["name"].strip():
        raise FormatError("加入訊息格式不對（請不要手動修改送出的文字）")
    aliases = tuple(a.strip() for a in (m["aliases"] or "").split("、")) if m["aliases"] else ()
    if any(not a for a in aliases):
        raise FormatError("別名格式不對（請不要手動修改送出的文字）")
    return JoinEntry(m["name"].strip(), aliases)


# ---- 家人朋友網頁（virtual-members §5.3 入口二、§5.10；VM-06）----
# 新增：「👪 代加入：小宇、小安｜全部分：是｜一起結算：否｜旅程碼 ab12cd」
#   一起結算第一期網頁固定送「否」，伺服器一律當「否」（spec §0 第 3 點）。
# 修改（一則可以帶多人，一人一行；欄位只帶有改的，順序固定）：
#   👪 修改家人朋友｜旅程碼 ab12cd
#   奶奶（成員5）｜改名：阿嬤｜加別名：阿媽、玉蘭｜刪別名：奶奶｜全部分：否
#   小宇（成員6）｜全部分：是
#   每一行開頭是「開表單時的名字（成員編號）」：伺服器用編號找人，名字對不上（開表單後被別人改名）或人已不在名單上
#   （被撤銷）→ 整則不做、請他重開。名字不能有數字，所以「（成員5）」不會跟名字本身混在一起。
# 兩種都帶旅程碼（同 ✏️ 修改 的 TRIP_WORD）：不是這一趟開的表單 → 不做。
# app/static/liff/family.js 的 buildFamilyAdd／buildFamilyEdit 必須產生完全相同的字串（tests/test_vm_family_web.py 比對）。

FAMILY_PREFIX = "👪 代加入："
FAMILY_EDIT_PREFIX = "👪 修改家人朋友"
FAMILY_YES, FAMILY_NO = "是", "否"
FAMILY_MEMBER = "成員"                              # 修改行的「（成員5）」
_TR = r"[0-9a-z]{1,16}"
_FAMILY_MESSAGE = re.compile(r"^👪 代加入：(?P<names>[^｜\r\n]+)｜全部分：(?P<all>是|否)｜一起結算：(?P<joint>是|否)"
                             r"｜旅程碼 (?P<tr>" + _TR + r")$")
_FAMILY_HEAD = re.compile(r"^👪 修改家人朋友｜旅程碼 (?P<tr>" + _TR + r")$")
_FAMILY_LINE = re.compile(r"^(?P<name>[^｜\r\n]+?)（成員(?P<id>\d{1,9})）(?:｜改名：(?P<rename>[^｜\r\n]+))?"
                          r"(?:｜加別名：(?P<add>[^｜\r\n]+))?(?:｜刪別名：(?P<drop>[^｜\r\n]+))?"
                          r"(?:｜全部分：(?P<all>是|否))?$")
MAX_FAMILY_LINES = 12                              # 一則修改最多幾個人（名單最多 12 人）


@dataclass(frozen=True)
class FamilyAdd:
    names: tuple[str, ...]
    in_default: bool
    tr: str
    joint: bool = False             # 第一期一律當否（照收；不生效）


@dataclass(frozen=True)
class FamilyChange:
    """修改訊息裡的一個人。name＝開表單時的名字（用來偵測開表單後被別人改名）。"""
    member_id: int
    name: str
    rename: str | None = None
    add_aliases: tuple[str, ...] = ()
    drop_aliases: tuple[str, ...] = ()
    in_default: bool | None = None  # None＝沒改


@dataclass(frozen=True)
class FamilyEdit:
    changes: tuple[FamilyChange, ...]
    tr: str


def is_family_message(text: str) -> bool:
    return isinstance(text, str) and (text.startswith(FAMILY_PREFIX) or text.startswith(FAMILY_EDIT_PREFIX)
                                      or text.startswith(FAMILY_READD_PREFIX))


# 加回上次同行的人（virtual-members §5.12、§5.3 入口二；VM-10）：
#   「👪 加回上次同行的人：小宇（成員5）、小安（成員6）｜旅程碼 ab12cd」
#   名字＋成員編號：伺服器用編號找那一列，名字要對上（開頁後被改名、或編號不是這個群組上次同行的人 → 那一位跳過並說明）。
#   family.js 的 buildFamilyReadd 必須產生完全相同的字串。
FAMILY_READD_PREFIX = "👪 加回上次同行的人："
_FAMILY_READD = re.compile(r"^👪 加回上次同行的人：(?P<people>[^｜\r\n]+)｜旅程碼 (?P<tr>" + _TR + r")$")
_FAMILY_READD_ONE = re.compile(r"^(?P<name>[^（）｜：、\r\n]+)（成員(?P<id>[1-9]\d{0,8})）$")


@dataclass(frozen=True)
class FamilyReadd:
    people: tuple[tuple[int, str], ...]       # (成員編號, 開頁時的名字)
    tr: str


def is_family_readd(text: str) -> bool:
    return isinstance(text, str) and text.startswith(FAMILY_READD_PREFIX)


def format_family_readd(e: FamilyReadd) -> str:
    if not _tr_ok(e.tr):
        raise FormatError("旅程碼不對，請重新打開家人朋友頁")
    if not e.people:
        raise FormatError("請勾要加回的人")
    if len(e.people) > MAX_FAMILY_LINES:
        raise FormatError(f"一次最多加回 {MAX_FAMILY_LINES} 位")
    if len({m for m, _ in e.people}) != len(e.people):
        raise FormatError("同一個人寫了兩次")
    parts = []
    for mid, name in e.people:
        name = (name or "").strip()
        if (not name or BAD_TEXT.search(name) or "（" in name or "）" in name or not isinstance(mid, int)
                or not 0 < mid < 10**9):
            raise FormatError("名字或成員編號不對，請重新打開家人朋友頁")
        parts.append(f"{name}（{FAMILY_MEMBER}{mid}）")
    return f"{FAMILY_READD_PREFIX}{'、'.join(parts)}{TRIP_WORD}{e.tr}"


def parse_family_readd(text: str) -> FamilyReadd:
    bad = FormatError("家人朋友頁送出的訊息格式不對（請不要手動修改送出的文字）")
    m = _FAMILY_READD.match(text.strip()) if isinstance(text, str) else None
    if not m:
        raise bad
    people = []
    for part in m["people"].split("、"):
        one = _FAMILY_READD_ONE.match(part.strip())
        if not one or not one["name"].strip():
            raise bad
        people.append((int(one["id"]), one["name"].strip()))
    if len(people) > MAX_FAMILY_LINES or len({p for p, _ in people}) != len(people):
        raise bad
    return FamilyReadd(tuple(people), m["tr"])


def is_family_add(text: str) -> bool:
    return isinstance(text, str) and text.startswith(FAMILY_PREFIX)


def _tr_ok(tr) -> bool:
    return isinstance(tr, str) and re.fullmatch(_TR, tr) is not None


def _yes(flag: bool) -> str:
    return FAMILY_YES if flag else FAMILY_NO


def _clean_names(raw, what: str) -> list[str]:
    out = [n.strip() for n in raw if n and n.strip()]
    if any(BAD_TEXT.search(n) for n in out):
        raise FormatError(f"{what}不能有 ｜ ： 、 或換行")
    return out


def format_family_add(e: FamilyAdd) -> str:
    names = _clean_names(e.names, "名字")
    if not names:
        raise FormatError("請填名字")
    if not _tr_ok(e.tr):
        raise FormatError("旅程碼不對，請重新打開家人朋友頁")
    return (f"{FAMILY_PREFIX}{'、'.join(names)}｜全部分：{_yes(e.in_default)}｜一起結算：{_yes(e.joint)}"
            f"{TRIP_WORD}{e.tr}")


def parse_family_add(text: str) -> FamilyAdd:
    m = _FAMILY_MESSAGE.match(text.strip()) if isinstance(text, str) else None
    if not m:
        raise FormatError("家人朋友頁送出的訊息格式不對（請不要手動修改送出的文字）")
    names = tuple(n.strip() for n in m["names"].split("、"))
    if any(not n for n in names):
        raise FormatError("名字格式不對（請不要手動修改送出的文字）")
    return FamilyAdd(names, m["all"] == FAMILY_YES, m["tr"], m["joint"] == FAMILY_YES)


def format_family_edit(e: FamilyEdit) -> str:
    if not _tr_ok(e.tr):
        raise FormatError("旅程碼不對，請重新打開家人朋友頁")
    if not e.changes:
        raise FormatError("沒有要改的地方")
    if len(e.changes) > MAX_FAMILY_LINES:
        raise FormatError(f"一次最多改 {MAX_FAMILY_LINES} 個人")
    if len({c.member_id for c in e.changes}) != len(e.changes):
        raise FormatError("同一個人寫了兩次")
    lines = [f"{FAMILY_EDIT_PREFIX}{TRIP_WORD}{e.tr}"]
    for c in e.changes:
        name = c.name.strip()
        if not name or BAD_TEXT.search(name) or not isinstance(c.member_id, int) or not 0 < c.member_id < 10**9:
            raise FormatError("名字或成員編號不對，請重新打開家人朋友頁")
        parts = [f"{name}（{FAMILY_MEMBER}{c.member_id}）"]
        if c.rename is not None:
            new = _clean_names([c.rename], "名字")
            if not new:
                raise FormatError("新名字不能是空的")
            parts.append(f"改名：{new[0]}")
        if add := _clean_names(c.add_aliases, "別名"):
            parts.append(f"加別名：{'、'.join(add)}")
        if drop := _clean_names(c.drop_aliases, "別名"):
            parts.append(f"刪別名：{'、'.join(drop)}")
        if c.in_default is not None:
            parts.append(f"全部分：{_yes(c.in_default)}")
        if len(parts) == 1:
            raise FormatError(f"{name}沒有要改的地方")
        lines.append("｜".join(parts))
    return "\n".join(lines)


def _alias_list(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ()
    out = tuple(a.strip() for a in raw.split("、"))
    if any(not a for a in out):
        raise FormatError("別名格式不對（請不要手動修改送出的文字）")
    return out


def parse_family_edit(text: str) -> FamilyEdit:
    bad = FormatError("家人朋友頁送出的訊息格式不對（請不要手動修改送出的文字）")
    lines = [ln.strip() for ln in text.strip().splitlines()] if isinstance(text, str) else []
    head = _FAMILY_HEAD.match(lines[0]) if lines else None
    if not head or len(lines) < 2 or len(lines) - 1 > MAX_FAMILY_LINES:
        raise bad
    changes = []
    for ln in lines[1:]:
        m = _FAMILY_LINE.match(ln)
        if not m or (m["rename"] is None and m["add"] is None and m["drop"] is None and m["all"] is None):
            raise bad
        rename = m["rename"].strip() if m["rename"] is not None else None
        if rename == "":
            raise bad
        changes.append(FamilyChange(int(m["id"]), m["name"].strip(), rename, _alias_list(m["add"]),
                                    _alias_list(m["drop"]), None if m["all"] is None else m["all"] == FAMILY_YES))
    if len({c.member_id for c in changes}) != len(changes) or any(c.member_id == 0 for c in changes):
        raise bad
    return FamilyEdit(tuple(changes), head["tr"])


# ---- 登記還款網頁（joint-settlement §5.5；JS-01）----
# 「💸 登記還款：小安 → 阿傑 TWD 300｜登記碼 3-5-m-12-ab12cd-7QXA-K7Q2M9XA」
#   登記碼＝付方代表-收方代表-m（合併）或 o（原幣分開）-開頁時群組最大的 #編號（含已刪除）-旅程碼-單位碼-簽章。
#   單位碼＝開頁時兩邊各是哪些人（一起結算）的雜湊：開頁後有人一起結算或分開算，同一筆錢要記誰就不確定了 → 請他重新開頁。
#   幣別、金額只寫在前面那段（群組裡看到多少就登記多少）；名字只給人看，機器人只認登記碼裡的成員編號。
#   簽章蓋住群組＋整段文字：改任何一個字、貼到別的群組都會被拒絕。簽章只證明「這是伺服器產生的」，內容仍要照現況全部重驗
#   （commands/liff_repay.py）。文字只由伺服器產生，網頁原樣送出，所以 repay.js 沒有對應的組字函式。

REPAY_PREFIX = "💸 登記還款："
_REPAY_MESSAGE = re.compile(
    r"^(?P<signed>💸 登記還款：[^｜\r\n]+ → [^｜\r\n]+ (?P<cur>[A-Z]{3}) (?P<amount>[0-9][0-9,]*(?:\.[0-9]{2})?)"
    r"｜登記碼 (?P<payer>[1-9][0-9]{0,8})-(?P<payee>[1-9][0-9]{0,8})-(?P<way>[mo])-(?P<seq>[0-9]{1,9})"
    r"-(?P<tr>" + _TR + r")-(?P<unit>[A-Z2-7]{4}))-(?P<sig>[A-Z2-7]{8})$")


@dataclass(frozen=True)
class RepayEntry:
    payer: int                      # 付方代表的成員編號
    payee: int                      # 收方代表的成員編號
    currency: str
    amount_minor: int
    merged: bool                    # True＝合併成 currency 的結算；False＝原幣分開
    seq: int                        # 開頁時群組最大的 seq_no（含已刪除的）
    tr: str                         # 旅程碼（liff_family.page_trip）
    unit: str                       # 單位碼（unit_code）


def unit_code(payer: tuple[int, ...], payee: tuple[int, ...]) -> str:
    """付方、收方兩個結算單位各有哪些人 → 4 個字。"""
    text = "|".join(",".join(map(str, sorted(ids))) for ids in (payer, payee))
    return base64.b32encode(hashlib.sha256(text.encode()).digest()).decode()[:4]


def is_repay_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(REPAY_PREFIX)


def _repay_sig(settings: Settings, group_id: str, signed: str) -> str:
    sig = hmac.new(_key(settings, "repay_code"), f"{group_id}|{signed}".encode(), hashlib.sha256).digest()
    return base64.b32encode(sig).decode()[:8]


def format_repay(settings: Settings, group_id: str, e: RepayEntry, payer: str, payee: str) -> str:
    """payer／payee：顯示的名字（會破壞格式的字換成空白）。"""
    names = [" ".join(BAD_TEXT.sub(" ", n).split()) or "?" for n in (payer, payee)]
    signed = (f"{REPAY_PREFIX}{names[0]} → {names[1]} {currency.format_money(e.currency, e.amount_minor)}"
              f"｜登記碼 {e.payer}-{e.payee}-{'m' if e.merged else 'o'}-{e.seq}-{e.tr}-{e.unit}")
    return f"{signed}-{_repay_sig(settings, group_id, signed)}"


def parse_repay(settings: Settings, group_id: str, text: str) -> RepayEntry:
    bad = FormatError("登記還款的訊息格式不對（請不要手動修改送出的文字）")
    m = _REPAY_MESSAGE.match(text.strip()) if isinstance(text, str) else None
    if not m or not hmac.compare_digest(_repay_sig(settings, group_id, m["signed"]), m["sig"]):
        raise bad
    try:
        minor = ledger.parse_amount_minor(m["amount"].replace(",", ""), m["cur"], max_minor=2 ** 53)
    except ledger.AmountError as exc:
        raise FormatError(exc.message) from None
    return RepayEntry(int(m["payer"]), int(m["payee"]), m["cur"], minor, m["way"] == "m", int(m["seq"]), m["tr"],
                      m["unit"])


# ---- 設定網頁（2026-12-16）：「⚙️ 設定：國家 馬來西亞｜出發 2027-01-10｜回程 2027-01-18｜人數 4｜結算 TWD｜群組碼 K7Q2」----
# 結算＝結算幣別（多幣別 §5.4）：幣別代碼或「原幣分開」；舊網頁不帶這段（不動）。
# 修改時還可以帶（settings-cleanup §2，排在結算之後、群組碼之前；第一次設定不帶）：
# 「結算後@ 開｜加共同管理員 小美(3)、阿傑(5)｜移除共同管理員 小安(4)」——只寫這次加誰、移除誰，不帶整份名單；
# 括號裡是 member_id（認人靠它），名字用 setup_name 的寫法（給群組的人看，也用來發現開頁後改了名）。
# 日期沒定寫「未定」。第一次設定帶全部欄位；之後修改只帶跟開頁時不同的欄位（國家／日期〔出發＋回程一起〕／人數，
# 至少一段），沒帶的機器人不動（兩位管理員同時開表單，舊的那份不會蓋掉別人剛改的欄位）。
# 群組碼＝群組 id 的 HMAC 取 4 碼（group_code）：機器人比對 webhook 的群組，貼錯群組不會套用。
# app/static/liff/setup.js 的 buildSetup 必須產生完全相同的字串（tests/test_liff_setup.py 比對）。

SETUP_PREFIX = "⚙️ 設定："
UNDECIDED = "未定"
SETUP_CODE = "群組碼 "
_SETUP_MESSAGE = re.compile(r"^⚙️ 設定：(?:國家 (?P<country>[^｜\r\n]+)｜)?"
                            r"(?:出發 (?P<start>\d{4}-\d{2}-\d{2}|未定)｜回程 (?P<end>\d{4}-\d{2}-\d{2}|未定)｜)?"
                            r"(?:人數 (?P<members>\d{1,2})｜)?(?:結算 (?P<settle>原幣分開|[A-Z]{3})｜)?"
                            r"(?:結算後@ (?P<mentions>開|關)｜)?"
                            r"(?:加共同管理員 (?P<add>[^｜\r\n]+)｜)?(?:移除共同管理員 (?P<remove>[^｜\r\n]+)｜)?"
                            r"群組碼 (?P<code>[A-Z2-7]{4})$")
_SETUP_PERSON = re.compile(r"([^｜：、()（）\r\n]+)\(([1-9][0-9]{0,8})\)")
SETUP_SETTLE_ORIGINAL = "原幣分開"      # 設定訊息裡的 original


@dataclass(frozen=True)
class SetupEntry:
    code: str                       # 群組碼（group_code）
    country: str | None = None      # 國家名稱（group_conf.COUNTRIES 的名稱，例「馬來西亞」）；None＝沒帶（不動）
    start: str | None = None        # YYYY-MM-DD；dates=True 時 None＝未定
    end: str | None = None
    members: int | None = None      # None＝沒帶（不動）
    dates: bool = False             # 有沒有帶日期段（出發＋回程一起）
    settle: str | None = None       # 結算幣別：幣別代碼或 "original"；None＝沒帶（不動）
    mentions: bool | None = None    # 結算後 @ 要轉帳的人；None＝沒帶（不動）
    add_admins: tuple[tuple[int, str], ...] = ()        # 這次加的共同管理員（member_id, setup_name）
    remove_admins: tuple[tuple[int, str], ...] = ()     # 這次移除的

    @property
    def complete(self) -> bool:
        return self.country is not None and self.dates and self.members is not None

    @property
    def edit_only(self) -> bool:
        """有帶「之後修改」才有的段（第一次設定不收）。"""
        return self.mentions is not None or bool(self.add_admins or self.remove_admins)


def is_setup_message(text: str) -> bool:
    return isinstance(text, str) and text.startswith(SETUP_PREFIX)


def setup_name(name: str) -> str:
    """名字在設定訊息裡的寫法：會破壞格式的字（分隔符、括號、換行）和看不見的控制字元換成空白、空白收成一格；
    什麼都不剩 → 「?」。開頁 API 給前端、機器人收到後比對，都用這一個（emoji 的連接字 U+200D 留著）。"""
    kept = "".join(" " if c in "｜：、()（）" or (c != "\u200d" and unicodedata.category(c) in ("Cc", "Cf", "Cs")) else c
                   for c in name or "")
    return " ".join(kept.split()).strip("\u200d ") or "?"


def _setup_people(value: str) -> tuple[tuple[int, str], ...]:
    found = [_SETUP_PERSON.fullmatch(p) for p in value.split("、")]
    if not all(found):
        raise FormatError("設定訊息格式不對（請不要手動修改送出的文字）")
    return tuple((int(m[2]), m[1]) for m in found)


def _check_setup_people(e: SetupEntry) -> None:
    """同一個人只能出現一次（重複、或同時在加入與移除 → 不知道要哪個）。"""
    ids = [mid for mid, _ in (*e.add_admins, *e.remove_admins)]
    if len(ids) != len(set(ids)):
        raise FormatError("共同管理員裡同一個人出現兩次（請不要手動修改送出的文字）")


def _iso_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat() if len(value) == 10 else None
    except ValueError:
        return None


def format_setup(e: SetupEntry) -> str:
    parts = []
    if e.country is not None:
        country = e.country.strip()
        if not country or BAD_TEXT.search(country):
            raise FormatError("請選國家")
        parts.append(f"國家 {country}")
    if e.dates:
        for d in (e.start, e.end):
            if d is not None and _iso_or_none(d) != d:
                raise FormatError("日期格式不對")
        parts += [f"出發 {e.start or UNDECIDED}", f"回程 {e.end or UNDECIDED}"]
    if e.members is not None:
        if isinstance(e.members, bool) or not isinstance(e.members, int) or not 0 < e.members < 100:
            raise FormatError("人數不對")
        parts.append(f"人數 {e.members}")
    if e.settle is not None:
        if e.settle != "original" and not re.fullmatch(r"[A-Z]{3}", e.settle):
            raise FormatError("結算幣別不對")
        parts.append(f"結算 {SETUP_SETTLE_ORIGINAL if e.settle == 'original' else e.settle}")
    if e.mentions is not None:
        parts.append(f"結算後@ {'開' if e.mentions else '關'}")
    for word, people in (("加", e.add_admins), ("移除", e.remove_admins)):
        texts = [f"{name}({mid})" for mid, name in people]
        if not all(_SETUP_PERSON.fullmatch(t) for t in texts):
            raise FormatError("共同管理員不對")
        if texts:
            parts.append(f"{word}共同管理員 {'、'.join(texts)}")
    _check_setup_people(e)
    if not parts:
        raise FormatError("設定沒有變動")
    if not re.fullmatch(r"[A-Z2-7]{4}", e.code or ""):
        raise FormatError("群組碼不對，請回群組重新開啟")
    return SETUP_PREFIX + "｜".join([*parts, SETUP_CODE + e.code])


def parse_setup(text: str) -> SetupEntry:
    m = _SETUP_MESSAGE.match(text.strip()) if isinstance(text, str) else None
    if not m or all(v is None for k, v in m.groupdict().items() if k != "code") \
            or (m["country"] is not None and not m["country"].strip()):
        raise FormatError("設定訊息格式不對（請不要手動修改送出的文字）")
    start, end = (None if m[k] in (None, UNDECIDED) else m[k] for k in ("start", "end"))
    if any(d is not None and _iso_or_none(d) != d for d in (start, end)):
        raise FormatError("日期不對（請不要手動修改送出的文字）")
    settle = "original" if m["settle"] == SETUP_SETTLE_ORIGINAL else m["settle"]
    e = SetupEntry(m["code"], m["country"].strip() if m["country"] else None, start, end,
                   int(m["members"]) if m["members"] else None, m["start"] is not None, settle,
                   None if m["mentions"] is None else m["mentions"] == "開",
                   *(_setup_people(m[k]) if m[k] else () for k in ("add", "remove")))
    _check_setup_people(e)
    return e


def group_code(settings: Settings, group_id: str) -> str:
    """設定訊息尾端的群組碼：群組 id 的 HMAC（專用 key）→ base32 前 4 碼。只防貼錯群組，不是密碼。"""
    sig = hmac.new(_key(settings, "setup_code"), group_id.encode(), hashlib.sha256).digest()
    return base64.b32encode(sig).decode()[:4]


# ---- 連結 token：base64url(groupId | 到期 | HMAC) ----
# purpose：form＝記帳表單（M4c）、ledger＝網頁帳本（M5）、invite＝群組管理者邀請連結（subject 是邀請 nonce，
# 不是 groupId；hosts.py）、join＝加入網頁、setup＝設定網頁（2026-12-16）、family＝家人朋友網頁（VM-06）、report＝報告下載連結（settlement-report
# §5.6，subject＝groupId:trip_ref，見 make_trip_token）；金鑰不同，互相打不開。
# repay＝匯款與還款網頁（JS-01；收款帳號 RI-01 也用它）；repay_code 不是 token：登記還款訊息尾端的簽章（_repay_sig）。
# setup_code 不是 token：設定訊息的群組碼（group_code）。admin_group 也不是 token：後台的群組代號（hosts.group_ref）。
_PURPOSES = {"form": b"liff-link-v1", "ledger": b"liff-ledger-v1", "invite": b"liff-host-invite-v1",
             "join": b"liff-join-v1", "setup": b"liff-setup-v1", "report": b"liff-report-v1",
             "family": b"liff-family-v1", "repay": b"liff-repay-v1", "repay_code": b"liff-repay-message-v1",
             "setup_code": b"liff-setup-group-code-v1", "admin_group": b"admin-group-ref-v1"}


def _key(settings: Settings, purpose: str = "form") -> bytes:
    return hmac.new(settings.line_channel_secret.encode(), _PURPOSES[purpose], hashlib.sha256).digest()


def sign_token(settings: Settings, subject: str, exp: int, purpose: str = "form") -> str:
    """固定到期時間（unix 秒）的連結 token；同樣的 subject＋exp 每次算出一樣的字串（後台可重新顯示邀請連結）。"""
    payload = f"{subject}|{int(exp)}".encode()
    sig = hmac.new(_key(settings, purpose), payload, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(payload + b"|" + sig).decode().rstrip("=")


def make_token(settings: Settings, group_id: str, now: float | None = None, purpose: str = "form") -> str:
    exp = int((now if now is not None else time.time()) + TOKEN_TTL_SEC)
    return sign_token(settings, group_id, exp, purpose)


def check_token(settings: Settings, token: str, now: float | None = None, purpose: str = "form") -> str | None:
    """回傳 groupId；簽章錯、過期 → None。群組是否仍啟用由呼叫端查 group_settings（main.liff_form）。"""
    if not isinstance(token, str) or not 10 <= len(token) <= 300:
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        gid_b, exp_b, sig = raw.split(b"|", 2)
        gid, exp = gid_b.decode(), int(exp_b)
    except (ValueError, UnicodeDecodeError):
        return None
    good = hmac.new(_key(settings, purpose), gid_b + b"|" + exp_b, hashlib.sha256).digest()
    if not hmac.compare_digest(good, sig):
        return None
    if exp < (now if now is not None else time.time()):
        return None
    return gid


# ---- 帶旅程記號的簽章（settlement-report §5.7a）：subject＝groupId:trip_ref ----
# 結束這趟或整群刪除重建後群組換了記號，舊連結就拿不到新旅程的資料。驗簽之後呼叫端要在讀資料的交易裡用
# group_conf.trip_matches(conn, gid, tr) 比對群組「現在」的記號，不符一律 404。第 4 批的報告連結直接用。

def make_trip_token(settings: Settings, group_id: str, trip_ref: str, ttl_sec: int, purpose: str,
                    now: float | None = None) -> str:
    if not trip_ref or ":" in group_id or "|" in trip_ref or ":" in trip_ref:
        raise ValueError("bad trip token subject")
    exp = int((now if now is not None else time.time()) + ttl_sec)
    return sign_token(settings, f"{group_id}:{trip_ref}", exp, purpose)


def check_trip_token(settings: Settings, token: str, purpose: str, now: float | None = None
                     ) -> tuple[str, str] | None:
    """(groupId, trip_ref)；簽章錯、過期、格式不對 → None。記號跟群組現在的對不對得上由呼叫端查。"""
    subject = check_token(settings, token, now, purpose)
    if subject is None or subject.count(":") != 1:
        return None
    gid, tr = subject.split(":")
    return (gid, tr) if gid and tr else None


def group_ok(settings: Settings, group_id: str) -> bool:
    """settings 已套群組設定 → 看該群組是否啟用；沒套（直接用 .env）→ ALLOWED_GROUP_IDS。"""
    conf = settings.group
    if conf is not None:
        return conf.group_id == group_id and conf.enabled
    return group_id in settings.allowed_group_ids


def form_url(settings: Settings, group_id: str) -> str | None:
    if not settings.liff_enabled or not group_ok(settings, group_id):
        return None
    return f"https://liff.line.me/{settings.liff_id}?t={make_token(settings, group_id)}"


def prefill_url(settings: Settings, group_id: str, *, amount: str | None, currency: str | None,
                payers: list[tuple[int, str | None]], splitters: list[int] | None, occurred_on: str,
                description: str | None) -> str | None:
    """提問卡〔📝 用網頁填〕（MP-03）：同一個新增表單，多帶已經看懂的部分；網頁只拿來預填（add.js 的 prefill），
    送出後照一般表單重驗。a 總額、c 幣別、p 誰付多少「編號-金額_編號-金額」（金額可省）、s 誰分「編號-編號」
    （空名單＝0：一個都不勾，讓他自己選）、on 日期、d 名目。放不下 LINE 上限 → 從那一項起都不帶（重要的排前面；
    付款人沒帶就不能帶總額，不然網頁會變成開表單的人付全部）。"""
    url = form_url(settings, group_id)
    if not url:
        return None
    for k, v in (("p", "_".join(f"{mid}-{a}" if a else str(mid) for mid, a in payers)),
                 ("s", None if splitters is None else "-".join(map(str, splitters)) or "0"),
                 ("c", currency), ("a", amount), ("on", occurred_on), ("d", clean_description(description))):
        more = f"&{k}={quote(v, safe='')}" if v else ""
        if len(url) + len(more) > URI_MAX:
            break
        url += more
    return url


def edit_url(settings: Settings, group_id: str, seq: int) -> str | None:
    """記帳卡〔✏️ 修改〕：同一個表單 LIFF，多帶 e=編號 → 表單預填這筆帳、送出「✏️ 修改 #N：…」。
    連結 token 跟記帳表單一樣 30 天有效；過期後表單頁提示打「@我 改 #N」拿新的按鈕。"""
    url = form_url(settings, group_id)
    if not url:
        return None
    from .group_conf import trip_ref_of
    tr = trip_ref_of(settings)                         # 旅程記號（§5.7a）：開表單、送出時比對；legacy 群組不帶
    return f"{url}&e={int(seq)}" + (f"&tr={tr}" if tr else "")


def items_url(settings: Settings, group_id: str, seq: int) -> str | None:
    """逐項分網頁：記帳表單同一個 LIFF app 的子路徑 /items；token、旅程記號同〔✏️ 修改〕。這筆能不能逐項分由呼叫端判斷。"""
    if not settings.liff_enabled or not group_ok(settings, group_id):
        return None
    from .group_conf import trip_ref_of
    tr = trip_ref_of(settings)
    return (f"https://liff.line.me/{settings.liff_id}/items?t={make_token(settings, group_id)}&e={int(seq)}"
            + (f"&tr={tr}" if tr else ""))


def join_url(settings: Settings, group_id: str) -> str | None:
    """〔🙋 我要加入記帳〕的加入網頁（2026-12-16）：記帳表單同一個 LIFF app 的子路徑 /join → /liff/add/join。
    token purpose＝join（跟表單連結互相打不開）。沒設定 LIFF 或群組沒啟用 → None（照舊 postback 一鍵加入）。"""
    if not settings.liff_enabled or not group_ok(settings, group_id):
        return None
    return f"https://liff.line.me/{settings.liff_id}/join?t={make_token(settings, group_id, purpose='join')}"


def family_url(settings: Settings, group_id: str, member_id: int | None = None) -> str | None:
    """〔👪 幫家人或朋友加入〕／成員卡〔改名字／別名〕的家人朋友網頁（VM-06）：同一個 LIFF app 的子路徑 /family →
    /liff/add/family。token purpose＝family。member_id：直接打開那個人的設定（&m=）。沒設定 LIFF 或群組沒啟用 → None
    （呼叫端照舊回打字說明）。"""
    if not settings.liff_enabled or not group_ok(settings, group_id):
        return None
    url = f"https://liff.line.me/{settings.liff_id}/family?t={make_token(settings, group_id, purpose='family')}"
    return url + (f"&m={int(member_id)}" if member_id is not None else "")


def family_path(settings: Settings, group_id: str) -> str:
    """網頁裡互相連過去用的相對路徑（加入頁「你已經加入了」的〔👪 幫家人或朋友加入〕）。"""
    return f"/liff/add/family?t={make_token(settings, group_id, purpose='family')}"


def join_path(settings: Settings, group_id: str) -> str:
    """家人朋友頁「先加入自己」連到加入頁的相對路徑。"""
    return f"/liff/add/join?t={make_token(settings, group_id, purpose='join')}"


def repay_url(settings: Settings, group_id: str, mine: bool = False) -> str | None:
    """結算卡、網頁帳本〔匯款帳號・登記還款〕的網頁（joint-settlement §5.5）：同一個 LIFF app 的子路徑 /repay →
    /liff/add/repay。token purpose＝repay。沒設定 LIFF 或群組沒啟用 → None（不出按鈕，照舊打字「還款 A 給 B 金額」）。
    mine：只開「我的收款帳號」那一塊（指令「收款帳號」；remittance-info §5.2），網址多帶 &mine=1。"""
    if not settings.liff_enabled or not group_ok(settings, group_id):
        return None
    return f"https://liff.line.me/{settings.liff_id}/repay?t={make_token(settings, group_id, purpose='repay')}" \
        + ("&mine=1" if mine else "")


def setup_url(settings: Settings, group_id: str) -> str | None:
    """〔⚙️ 開始設定〕／〔⚙️ 修改設定〕的設定網頁（2026-12-16）：同一個 LIFF app 的子路徑 /setup → /liff/add/setup。
    token purpose＝setup。沒設定 LIFF → None（照舊精靈按鈕）。
    不看 group_ok：剛按〔✅ 啟用記帳〕的那個交易裡 settings 還是「未啟用」；呼叫端只在已啟用時給，開頁 API 再查一次。"""
    if not settings.liff_enabled or not group_id:
        return None
    return f"https://liff.line.me/{settings.liff_id}/setup?t={make_token(settings, group_id, purpose='setup')}"


def ledger_url(settings: Settings, group_id: str) -> str | None:
    """網頁帳本（M5）的 LIFF 連結；沒設定 LIFF_LEDGER_ID 或群組沒啟用 → None。"""
    if not settings.ledger_enabled or not group_ok(settings, group_id):
        return None
    return f"https://liff.line.me/{settings.liff_ledger_id}?t={make_token(settings, group_id, purpose='ledger')}"


def report_url(settings: Settings, group_id: str) -> str | None:
    """〔⬇️ 下載報告〕：開網頁帳本 LIFF 帶 a=report（settlement-report §5.6）。未啟用（停用／暫停／撤銷）但啟用過的
    群組也給（Q15：帳本頁只顯示下載按鈕）；沒設定網頁帳本、沒套群組設定、從沒啟用過 → None。"""
    conf = settings.group
    if not settings.ledger_enabled or conf is None or conf.group_id != group_id \
            or not (conf.enabled or conf.enabled_at):
        return None
    return (f"https://liff.line.me/{settings.liff_ledger_id}"
            f"?t={make_token(settings, group_id, purpose='ledger')}&a=report")


# ---- 表單資料（唯讀；不回傳 LINE userId）----

NO_CARETAKER = "沒有人負責"        # 代加入的人沒有有效負責人時，選單上的說明（virtual-members §5.0）

def form_data(db, settings: Settings, group_id: str, user_id: str) -> dict | None:
    """user_id 必須是該群組已登記、啟用的成員（只認真人，kind='line'）；否則 None。
    付款人／分攤者選單照 active_roster（含代加入的成員）；defaultIds＝預設名單（新帳預設勾這些人，
    virtual-members §5.5）。代加入的人多一個說明欄 note（「阿明負責」／「沒有人負責」）；name 仍是原本的名字，
    網頁送出的也是它。"""
    from . import group_conf, virtual
    from .context import tz
    with db.read() as conn:
        rows = ledger.active_roster(conn, group_id)
        ready = ledger.roster_ready(conn, group_id)
        used = ledger.used_currencies(conn, group_id)
        max_split = group_conf.max_split(conn, settings, group_id)     # 當下的值（含不在預設名單的人）
    me = next((r for r in rows if r["kind"] == "line" and r["line_user_id"] == user_id), None)
    if me is None:
        return None

    def member(r) -> dict:
        out = {"id": r["member_id"], "name": ledger.label(r)}
        if virtual.is_virtual(r):
            by = virtual.caretaker_row(r, rows)
            out["note"] = f"{ledger.label(by)}負責" if by is not None else NO_CARETAKER
        return out
    return {
        "members": [member(r) for r in rows],
        "defaultIds": [r["member_id"] for r in rows if r["in_default"]],
        "me": me["member_id"],
        "currencies": form_currencies(settings, used),
        "currencyNames": {c: currency.name(c) for c in currency.CODES},
        "defaultCurrency": settings.default_currency,
        "today": datetime.now(tz(settings)).date().isoformat(),
        "rosterReady": bool(ready),
        "maxSplit": max_split,
        "maxDescription": MAX_DESCRIPTION,
        "currencyRules": currency_rules(settings),
    }


def is_member(db, group_id: str, user_id: str) -> bool:
    """開網頁的人是不是這個群組已登記、啟用的成員（同 form_data 的條件）。"""
    with db.read() as conn:
        row = ledger.member_by_user(conn, group_id, user_id)
    return bool(row and row["registered"] and row["active"])


def currency_rules(settings: Settings) -> dict:
    """每個幣別的小數位與每筆上限（image-custom-split §5.1 即時核對；網頁不另寫一套）：
    {代碼: {"decimals": 0 或 2, "maxMinor": 上限（×100 的整數，跟 amount_minor 同單位）}}。"""
    return {c: {"decimals": currency.TABLE[c].decimals,
                "maxMinor": currency.max_minor(c, settings.max_amount_minor)} for c in currency.CODES}


def form_currencies(settings: Settings, used: list[str]) -> list[str]:
    """記帳表單的幣別下拉（§5.8）：群組預設幣別、結算幣別（原幣分開不算）、這個群組用過的幣別置頂，
    其餘依中文名排序。"""
    top = [settings.default_currency]
    if currency.is_supported(settings.settle_currency):
        top.append(settings.settle_currency)
    top = list(dict.fromkeys(c for c in [*top, *used] if currency.is_supported(c)))
    rest = sorted((c for c in currency.CODES if c not in top), key=lambda c: (currency.name(c), c))
    return top + rest


def clean_description(text: str | None) -> str:
    """名目放進表單／訊息前的樣子：去掉會破壞格式的字、空白收成一格、最多 MAX_DESCRIPTION 字。"""
    return " ".join(BAD_TEXT.sub(" ", text or "").split())[:MAX_DESCRIPTION]


REPAY_NO_FORM = "#{seq} 是還款，表單不能改。請長按那張卡片回覆，打 金額 350 或 收款人 Remus"
EDIT_STALE = "#{seq} 在你打開表單之後被改過，請重新打開修改"
EDIT_ROSTER_MOVED = "成員名單剛剛有變動，請關掉表單再按一次〔✏️ 修改〕"


def edit_names(conn, group_id: str, exp) -> dict[str, int | None]:
    """修改表單比對名字的範圍（image-custom-split §5.1）：啟用成員＋這筆原本就有的分攤者與付款人（含停用）。
    名字＝ledger.label；兩個人同一個名字（只有沒暱稱的舊資料會遇到）→ None（用到就請他重開）。"""
    ids = {r["member_id"] for r in ledger.active_roster(conn, group_id)} | {exp["payer_member_id"]} | {
        r[0] for r in conn.execute("SELECT member_id FROM expense_shares WHERE expense_id=?", (exp["expense_id"],))}
    out: dict[str, int | None] = {}
    for r in conn.execute("SELECT * FROM members WHERE group_id=? ORDER BY member_id", (group_id,)):
        if r["member_id"] in ids:
            name = ledger.label(r)
            out[name] = r["member_id"] if out.get(name, r["member_id"]) == r["member_id"] else None
    return out


def edit_version(exp, names: dict[str, int | None]) -> str:
    """修改表單的版本記號（image-custom-split §5.1）：這筆的 updated_at（改帳、確認、刪除都會更新）＋表單上
    每個名字對到的成員。開表單時給網頁、送出時帶回來；伺服器在寫入的交易裡重算比對，不同就什麼都不改。
    不是密碼（送出的人本來就有權限），只防「表單開著時別人改過」。10 個小寫十六進位字。"""
    raw = json.dumps([exp["seq_no"], exp["updated_at"], sorted(names.items())], ensure_ascii=False,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:10]


def split_form(split: dict | None, ids: list[int]) -> dict:
    """這筆的分法能不能照原樣放進表單的三種分法（image-custom-split §5.1「能照原樣還原的」；伺服器算好，網頁不另寫）：
    - equal：平分（people 每人 {id}）。
    - weights：沒有 portion、只有份數（people 每人 {id, weight}）。
    - amounts：rest 沒帶份數，而且每個人要嘛只在一個只有他一人的 portion（或 per_member 的 portion：金額 × 他的份數）
      且不在 rest，要嘛只在 rest（people 每人 {id, minor}；minor＝×100 的整數，None＝空著、平分剩下的）。
    - complex：逐項分的帳（split 有 items；網頁照 edit_data 的 itemWeights 算），或其他（同一人在 portion 又在 rest、
      多人共用一個 portion、有 portion 又有份數…）；people＝None。"""
    if not ledger.is_special(split):
        return {"mode": "equal", "people": [{"id": m} for m in ids]}
    portions, rest = split.get("portions") or [], list(split.get("rest") or [])
    rest_w = split.get("rest_weights") or {}
    if not portions:
        return {"mode": "weights", "people": [{"id": m, "weight": rest_w.get(m, 1)} for m in rest]}
    complex_ = {"mode": "complex", "people": None}
    if rest_w or item_split.has_items(split):      # 逐項分每人一個 portion，當成指定金額的話改總額就送不出去
        return complex_
    values: dict[int, int | None] = {}
    for p in portions:
        for m in p["members"]:
            if m in values:
                return complex_
            if p.get("per_member"):
                values[m] = p["amount"] * (p.get("weights") or {}).get(m, 1)
            elif len(p["members"]) == 1:
                values[m] = p["amount"]
            else:
                return complex_
    for m in rest:
        if m in values:
            return complex_
        values[m] = None
    return {"mode": "amounts", "people": [{"id": m, "minor": v} for m, v in values.items()]}


def _open_expense(conn, settings: Settings, group_id: str, user_id: str, seq: int, trip: str | None):
    """網頁要改的那筆帳（修改表單、逐項分共用的檢查）→ (群組現在的旅程記號, 帳目列)；不能改 → 錯誤訊息字串；
    連結的旅程記號不符 → None（§5.7a）。"""
    from . import group_conf
    current = group_conf.current_trip_ref(conn, group_id)
    if not group_conf.trip_ref_ok(current, trip):
        return None
    exp = ledger.expense_by_seq(conn, group_id, seq)
    if exp is None:
        return f"找不到 #{seq}"
    if exp["status"] != "active":
        return f"#{seq} 已刪除，不能修改"
    if exp["kind"] == "repayment":
        return REPAY_NO_FORM.format(seq=seq)
    if exp["created_by"] != user_id and not settings.is_admin(user_id):
        return f"只有建立者或管理員可以修改 #{seq}"
    return current, exp


def edit_data(db, settings: Settings, group_id: str, user_id: str, seq: int, trip: str | None = None
              ) -> dict | str | None:
    """〔✏️ 修改〕預填用：只回這一筆要的欄位（不含 userId）；不能改 → 錯誤訊息字串；
    連結的旅程記號（trip）跟群組現在的不符 → None（§5.7a）。回傳的 tr＝群組現在的記號，送出時帶回來再比對一次。
    權限先在這裡講清楚（建立者或管理員），送出時 webhook 那邊還會照舊再檢查一次。"""
    with db.snapshot() as conn:     # 旅程記號與帳在同一個讀取交易：中間結束這趟又記新帳，舊連結也讀不到新帳
        found = _open_expense(conn, settings, group_id, user_id, seq, trip)
        if not isinstance(found, tuple):
            return found
        current, exp = found
        v = ledger.expense_view(conn, group_id, seq)
        share_rows = conn.execute("SELECT member_id, share_minor FROM expense_shares WHERE expense_id=? "
                                  "ORDER BY member_id", (exp["expense_id"],)).fetchall()
        ids = [r["member_id"] for r in share_rows]
        active = {r["member_id"]: ledger.label(r) for r in ledger.active_roster(conn, group_id)}
        names = ledger.all_names(conn, group_id)
        name_ids = edit_names(conn, group_id, exp)
        version = edit_version(exp, name_ids)
        spec = ledger.load_split(exp["split_spec"])
        allowed = ledger.active_ids(conn, group_id) | set(ids)
    weights = None
    if item_split.has_items(spec):         # 跟 update_expense 重算同一組人、同一組權重
        weights = item_split.int_weights(item_split.clean_items(spec["items"], allowed),
                                         item_split.pool_of(spec, allowed, ids))
    gone = [names.get(m, f"成員{m}") for m in ids if m not in active]
    note = None
    if v["custom"]:
        note = f"這筆是自訂分攤（{v['split_note']}），表單只改金額、名目、付款人、日期，分法保留原樣"
    elif gone:
        note = f"分攤者有已停用的成員（{'、'.join(gone)}），表單不能改分攤，其他欄位照常改"
    return {
        "seq": seq,
        "description": clean_description(exp["description"]),
        "merchant": exp["merchant"] or "",
        "amount": ledger.format_minor(exp["amount_minor"]),
        "currency": exp["currency"],
        "payer": {"id": exp["payer_member_id"], "name": v["payer"]},
        "splitters": ids,
        "splitLocked": note is not None,
        "splitNote": note,
        "date": exp["occurred_on"],
        "needsReview": bool(exp["needs_review"]),
        "tr": current,
        # ---- image-custom-split §5.1（IS-02 的網頁用；splitLocked／splitNote 留給還沒更新的舊網頁）----
        "ver": version,                                  # 版本記號：送出時放在「｜版本 …」
        "nameIds": name_ids,                             # 版本記號算的名字→成員（None＝同名）；開表單時跟 members 比對
        "splitSpec": spec,                               # 這筆的分法（金額是 ×100 的整數；weights 的 key 是成員編號字串）
        "splitForm": split_form(spec, ids),              # 能不能照原樣還原成平分／份數／指定金額
        "splitText": v["split_note"],                    # 複雜分法「目前的分法：…」
        "shares": [{"id": r["member_id"], "minor": r["share_minor"]} for r in share_rows],   # 每人目前份額
        # 逐項分的帳才有：每人的權重，改總額、幣別、付款人時網頁照它算。給字串：人多時可能超過 JS 的安全整數
        **({"itemWeights": {str(m): str(w) for m, w in weights.items()}} if weights else {}),
        "inactive": [{"id": m, "name": names.get(m, f"成員{m}")}                  # 這筆原本就有、已停用的人
                     for m in dict.fromkeys([*ids, exp["payer_member_id"]]) if m not in active],
    }


def items_data(db, settings: Settings, group_id: str, user_id: str, seq: int, trip: str | None = None
               ) -> dict | str | None:
    """逐項分網頁的資料。錯誤字串、None（旅程記號不符）同 edit_data。state：
    - unread：還沒讀過品項（呼叫端去讀，讀完再呼叫一次）。
    - mismatch：品項跟總額對不上；editUrl＝這筆的修改表單。
    - ready：金額都是 ×100 的整數（receiptTotal＝收據印的總額，沒印是 None）；品項編號 i 從 1 起算；picks＝上次點的 {品項編號: [成員編號]}，沒列的＝大家；
      members 是可以點的人，「大家」（pool）排前面；custom＝目前是逐項分以外的自訂分法（完成後會被取代）。"""
    from .group_conf import LEGACY_TRIP_REF
    with db.snapshot() as conn:
        found = _open_expense(conn, settings, group_id, user_id, seq, trip)
        if not isinstance(found, tuple):
            return found
        current, exp = found
        if ledger.items_source(conn, group_id, exp) is None:
            return ITEMS_NO_SOURCE.format(seq=seq)
        active = ledger.active_ids(conn, group_id)
        if len(active) < 2:
            return ITEMS_ALONE
        ids = [r[0] for r in conn.execute("SELECT member_id FROM expense_shares WHERE expense_id=? ORDER BY member_id",
                                          (exp["expense_id"],))]
        names = ledger.all_names(conn, group_id)
        version = edit_version(exp, edit_names(conn, group_id, exp))
    loaded = receipt_items.load_items(exp)
    if loaded is None:
        return {"state": "unread"}
    read, ok = loaded
    if not ok:
        return {"state": "mismatch", "editUrl": edit_url(settings, group_id, seq)}
    split = ledger.load_split(exp["split_spec"])
    allowed = active | set(ids)
    pool = item_split.pool_of(split, allowed, ids)
    before = item_split.clean_items(split["items"], allowed) if item_split.has_items(split) else []
    picks = {str(i): who for i, it in enumerate(before, 1) if (who := item_split.normalize_picks(it["m"], pool))}
    return {
        "state": "ready",
        "seq": seq,
        "ver": version,
        "tr": None if current == LEGACY_TRIP_REF else current,
        "currency": exp["currency"],
        "decimals": currency.TABLE[exp["currency"]].decimals,
        "amount": exp["amount_minor"],
        "receiptTotal": receipt_items.fee_minor(read.total),
        "payer": exp["payer_member_id"],
        "pool": pool,
        "members": [{"id": m, "name": names[m]} for m in [*pool, *sorted(allowed - set(pool))]],
        "items": [{"i": i, "n": n, "a": a} for i, (n, a) in enumerate(receipt_items.item_rows(read), 1)],
        "picks": picks,
        "fees": {"service": receipt_items.fee_minor(read.service_charge), "tax": receipt_items.fee_minor(read.tax),
                 "taxIncluded": read.tax_included, "discount": receipt_items.fee_minor(read.discount),
                 "rounding": receipt_items.fee_minor(read.rounding)},
        "custom": ledger.is_special(split) and not item_split.has_items(split),
    }


class VerifyError(Exception):
    pass


class LineIdTokenVerifier:
    """POST https://api.line.me/oauth2/v2.1/verify（id_token, client_id）→ userId（sub）。
    identity() 另回顯示名稱（群組管理者邀請頁用；沒有 profile scope 就是空字串）。"""

    def __init__(self, channel_id: str, transport: httpx.AsyncBaseTransport | None = None):
        self.channel_id = channel_id
        self._client = httpx.AsyncClient(timeout=8, transport=transport)

    async def __call__(self, id_token: str) -> str:
        return (await self.identity(id_token))[0]

    async def identity(self, id_token: str) -> tuple[str, str]:
        """(userId, 顯示名稱)；名稱只有 LIFF app 有勾 profile scope 時 ID token 才有，沒有就空字串。"""
        try:
            r = await self._client.post(VERIFY_URL, data={"id_token": id_token, "client_id": self.channel_id})
        except httpx.HTTPError as exc:
            raise VerifyError("network") from exc
        if r.status_code != 200:
            raise VerifyError(f"status {r.status_code}")
        try:
            body = r.json()
        except ValueError as exc:
            raise VerifyError("json") from exc
        sub = body.get("sub") if isinstance(body, dict) else None
        if not isinstance(sub, str) or not sub or str(body.get("aud")) != self.channel_id:
            raise VerifyError("claims")
        name = body.get("name")
        return sub, " ".join(name.split())[:40] if isinstance(name, str) else ""

    async def aclose(self) -> None:
        await self._client.aclose()


async def identity(verifier, id_token: str) -> tuple[str, str]:
    """驗 ID token → (userId, 顯示名稱)。測試注入的驗證器只回 userId 也可以（名稱空字串）。"""
    ident = getattr(verifier, "identity", None)
    if ident is not None:
        return await ident(id_token)
    return await verifier(id_token), ""
