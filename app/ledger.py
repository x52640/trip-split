"""帳目核心：金額解析、平分、交易內寫入、確認、查詢、audit。

寫入函式都假設呼叫端已在 BEGIN IMMEDIATE 交易內（db.write()），自己不 commit。
SQL 一律用參數，不拼接使用者文字。
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_UP, Decimal

from . import currency as cur
from . import item_split
from .currency import format_amount, format_money  # noqa: F401（顯示統一用這兩個，§5.2）
from .db import utc_iso

CURRENCIES = cur.CODES          # 支援的幣別（幣別表 app/currency.py，§5.1）
MAX_SPLIT = 4  # 預設每筆 1–4 人平分（SPEC §7.4）；群組設定人數 5–12 時上限＝人數（settings.max_split）
MAX_SPLIT_HARD = 12  # 任何群組的絕對上限（＝group_conf.MAX_MEMBERS）
_AMOUNT_TEXT = re.compile(r"^(\d+)(?:\.(\d+))?$")
_THOUSANDS = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")    # 同 text_parser._NUM 的千分位寫法


class AmountError(ValueError):
    """金額不合法；code：format / not_positive / too_many_decimals / no_decimals / too_large。"""

    MESSAGES = {
        "format": "金額格式不正確",
        "not_positive": "金額必須大於 0",
        "too_many_decimals": "金額最多兩位小數",
        "too_large": "金額超過上限",
    }

    def __init__(self, code: str, currency: str | None = None):
        super().__init__(code)
        self.code = code
        self.currency = currency

    @property
    def message(self) -> str:
        if self.code == "no_decimals":
            return f"{cur.name(self.currency or '')}沒有小數"
        return self.MESSAGES.get(self.code, "金額不正確")


class LedgerError(Exception):
    """寫入前檢查失敗（成員、分攤者），訊息可直接回給使用者。"""


class SplitConflict(LedgerError):
    """改帳只改金額／幣別／付款人，卻撞到原本的指定金額（「請一起改分攤」）。打字改帳一次只能改一個欄位，
    呼叫端附〔✏️ 修改〕按鈕請他用表單一次改（image-custom-split §5.1）。"""


def parse_amount_minor(text: str, currency: str | None = None, *, max_minor: int = cur.DEFAULT_MAX_MINOR) -> int:
    """Decimal 字串 → ×100 的整數。不截斷、不接受 NaN/Infinity/負數/超過兩位小數（§5.2）。
    currency 已知 → 該幣別規則：零小數幣別有非零小數 → no_decimals（「.00」接受）；上限用該幣別的。
    currency=None（幣別之後才決定）→ 最多兩位小數、上限取所有幣別裡最寬的；寫入時 create_expense／update_expense
    再依最終幣別驗（validate_amounts）。max_minor＝2 位小數幣別的上限（Settings.max_amount_minor）。"""
    if not (currency is None or isinstance(currency, str)):
        raise TypeError("parse_amount_minor 第二個參數是幣別代碼；上限請用 max_minor=")
    m = _AMOUNT_TEXT.match(text.strip()) if isinstance(text, str) else None
    if not m:
        if isinstance(text, str) and re.match(r"^-\d", text.strip()):
            raise AmountError("not_positive")
        raise AmountError("format")
    if m.group(2) is not None and len(m.group(2)) > 2:
        raise AmountError("too_many_decimals")
    value = Decimal(text.strip()) * 100
    if value != value.to_integral_value():  # 理論上不會發生，保險
        raise AmountError("too_many_decimals")
    minor = int(value)
    if minor <= 0:
        raise AmountError("not_positive")
    if currency is not None and minor % cur.unit(currency):
        raise AmountError("no_decimals", currency)
    if minor > cur.max_minor(currency, max_minor):
        raise AmountError("too_large", currency)
    return minor


def strip_thousands(text: str) -> str:
    """還款、改金額用：有逗號就必須是正確的千分位（1–3 位數後每組 3 位），去掉逗號；「12,50」→ AmountError（§5.2），
    不能刪成 1250。沒有逗號原樣回傳。"""
    t = text.strip()
    if "," not in t:
        return t
    if not _THOUSANDS.match(t):
        raise AmountError("format")
    return t.replace(",", "")


def format_minor(minor: int) -> str:
    sign = "-" if minor < 0 else ""
    minor = abs(minor)
    return f"{sign}{minor // 100}.{minor % 100:02d}"


def _unit_of(amount_minor: int, currency: str | None) -> int:
    """分攤單位（零小數幣別 100、其他 1）；金額不是單位的倍數 → LedgerError。"""
    unit = cur.unit(currency)
    if amount_minor % unit:
        raise LedgerError(f"{cur.name(currency or '')}沒有小數（{format_amount(currency, amount_minor)}）")
    return unit


def split_equal(amount_minor: int, member_ids: list[int], payer_id: int,
                currency: str | None = None) -> list[tuple[int, int]]:
    """平分。排序：付款人若在分攤者內先排，其餘 member_id 遞增；零頭依序各加 1 個單位
    （單位＝幣別的 unit：零小數幣別 100＝1 日圓，其他 1＝0.01；§5.2）。"""
    if not member_ids:
        raise LedgerError("分攤者不可為空")
    if len(set(member_ids)) != len(member_ids):
        raise LedgerError("分攤者重複")
    if amount_minor <= 0:
        raise LedgerError("金額必須大於 0")
    unit = _unit_of(amount_minor, currency)
    ordered = sorted(member_ids, key=lambda m: (m != payer_id, m))
    base, remainder = divmod(amount_minor // unit, len(ordered))
    shares = [(m, (base + (1 if i < remainder else 0)) * unit) for i, m in enumerate(ordered)]
    assert sum(s for _, s in shares) == amount_minor and all(s >= 0 and s % unit == 0 for _, s in shares)
    return shares


MAX_WEIGHT = 20   # 份數上限（§8.4a 權重）


def split_weighted(amount_minor: int, member_ids: list[int], payer_id: int,
                   weights: dict[int, int] | None = None, currency: str | None = None) -> list[tuple[int, int]]:
    """按份數分（§8.4a）：每人拿 amount × 份數 ÷ 總份數，以幣別的 unit 取整，零頭用最大餘數法（以 unit 分配）；
    餘數平手照 §8.4 排序（付款人先、member_id 遞增）。沒寫份數＝1；全部 1 → 跟 split_equal 完全一樣。"""
    weights = {m: w for m, w in (weights or {}).items() if w != 1}
    if not weights:
        return split_equal(amount_minor, member_ids, payer_id, currency)
    if not member_ids:
        raise LedgerError("分攤者不可為空")
    if len(set(member_ids)) != len(member_ids):
        raise LedgerError("分攤者重複")
    if amount_minor <= 0:
        raise LedgerError("金額必須大於 0")
    unit = _unit_of(amount_minor, currency)
    units = amount_minor // unit
    ordered = sorted(member_ids, key=lambda m: (m != payer_id, m))
    w = [weights.get(m, 1) for m in ordered]
    total_w = sum(w)
    base = [units * x // total_w for x in w]
    rem = [units * x % total_w for x in w]
    left = units - sum(base)
    # 餘數大的先拿；平手照 ordered 的順序（sorted 是穩定排序）
    for i in sorted(range(len(ordered)), key=lambda i: -rem[i])[:left]:
        base[i] += 1
    shares = [(m, v * unit) for m, v in zip(ordered, base)]
    assert sum(v for _, v in shares) == amount_minor and all(v >= 0 and v % unit == 0 for _, v in shares)
    return shares


def allocate(amount_minor: int, weights: list[int], unit: int = 1) -> list[int]:
    """最大餘數法：把 amount_minor 依 weights（非負整數）分成同樣個數的份，每份都是 unit 的倍數、加總＝amount_minor；
    餘數平手照清單順序。給 settle.convert 改用幣別 unit 分配零頭用（B 批；§5.2、§5.4）。"""
    if amount_minor % unit:
        raise ValueError("amount_minor 不是 unit 的倍數")
    total_w = sum(weights)
    if total_w <= 0:
        raise ValueError("weights 加總必須 > 0")
    units = amount_minor // unit
    base = [units * x // total_w for x in weights]
    rem = [units * x % total_w for x in weights]
    for i in sorted(range(len(weights)), key=lambda i: -rem[i])[:units - sum(base)]:
        base[i] += 1
    return [b * unit for b in base]


def round_to_unit(value: Decimal, currency: str | None) -> int:
    """Decimal 的 minor 值 → 依幣別 unit 四捨五入（ROUND_HALF_UP）的整數 minor（換算總額用；B 批 settle.convert）。"""
    unit = cur.unit(currency)
    return int((value / unit).quantize(Decimal(1), rounding=ROUND_HALF_UP)) * unit


def portion_total(p: dict) -> int:
    """一個 portion 實際的錢：per_member（每人 X）＝X × 每人份數加總；否則就是 amount。"""
    if p.get("per_member"):
        weights = p.get("weights") or {}
        return p["amount"] * sum(weights.get(m, 1) for m in p["members"])
    return p["amount"]


def _check_weights(weights: dict | None, members: list[int]) -> None:
    for m, w in (weights or {}).items():
        if m not in members:
            raise LedgerError("份數要寫給這一組裡的人")
        if not isinstance(w, int) or isinstance(w, bool) or not 1 <= w <= MAX_WEIGHT:
            raise LedgerError(f"份數要是 1–{MAX_WEIGHT} 的整數")


def check_split(amount_minor: int, member_ids: list[int], split: dict | None = None,
                currency: str | None = None) -> None:
    """名字對到成員之後的共用分法驗證（image-custom-split §5.0）：文字記帳（intent._split）、網頁表單
    （commands/liff_form）、改帳（update_expense 經 compute_shares）都走這裡。不合 → LedgerError（可直接回給使用者）。
    - 分攤者不空、不重複；總額 > 0 且是幣別最小單位的倍數。
    - 每個 portion 至少一人、組內不重複；指定金額 > 0 且是幣別最小單位的倍數；份數 1–20 的整數、人在該組裡。
    - rest 組內不重複；分攤者＝所有 portion 與 rest 的人（split_members）。
    - rest 有人 → portion 加總 < 總額；rest 空 → 加總＝總額。
    「全部」要展開預設名單時名單要已確認——那是呼叫端展開名單時的事，不在這裡。"""
    if not member_ids:
        raise LedgerError("分攤者不可為空")
    if len(set(member_ids)) != len(member_ids):
        raise LedgerError("分攤者重複")
    if amount_minor <= 0:
        raise LedgerError("金額必須大於 0")
    unit = _unit_of(amount_minor, currency)
    if not is_special(split):
        return
    portions, rest = split.get("portions") or [], list(split.get("rest") or [])
    for p in portions:
        if not p["members"] or len(set(p["members"])) != len(p["members"]):
            raise LedgerError("指定金額要寫給誰（不能空白或重複）")
        if p["amount"] <= 0:
            raise LedgerError("指定的金額必須大於 0")
        if p["amount"] % unit:
            raise LedgerError(f"指定的金額 {format_amount(currency, p['amount'])} 有小數，{cur.name(currency or '')}沒有小數")
        _check_weights(p.get("weights"), p["members"])
    if len(set(rest)) != len(rest):
        raise LedgerError("分攤者重複")
    _check_weights(split.get("rest_weights"), rest)
    if set(split_members(split)) != set(member_ids):
        raise LedgerError("指定金額的人必須是分攤者")
    taken = sum(portion_total(p) for p in portions)
    if rest and taken >= amount_minor:
        raise LedgerError(f"指定的金額加起來 {format_amount(currency, taken)}，已經不少於總額 {format_amount(currency, amount_minor)}，"
                          f"其他人分不到")
    if not rest and taken != amount_minor:
        raise LedgerError(f"指定的金額加起來 {format_amount(currency, taken)}，跟總額 {format_amount(currency, amount_minor)} 不同")


def compute_shares(amount_minor: int, member_ids: list[int], payer_id: int,
                   split: dict | None = None, currency: str | None = None) -> list[tuple[int, int]]:
    """分攤計算（SPEC §8.4、§8.4a）。split＝None → split_equal。
    split＝{"portions": [{"amount": 最小單位, "members": [member_id…], "per_member"?: true,
    "weights"?: {member_id: 份數}}…], "rest": [member_id…], "rest_weights"?: {member_id: 份數}}：
    每個 portion 是「這筆錢由這些人按份數分」（per_member＝amount 是每人金額，每人出 amount × 份數），
    rest 是「總額扣掉所有 portion 後，剩下的由這些人按份數分」（空＝沒有剩下）。沒寫份數＝1（平分）。
    每組各自用 split_weighted（零頭最大餘數法、平手照 §8.4 排序），再逐人加總。
    規則見 check_split（先驗、驗不過 → LedgerError）。currency：零頭以該幣別的 unit 分配（零小數幣別 100；§5.2）。"""
    check_split(amount_minor, member_ids, split, currency)
    if not is_special(split):
        return split_equal(amount_minor, member_ids, payer_id, currency)
    unit = cur.unit(currency)
    portions, rest = split.get("portions") or [], list(split.get("rest") or [])
    taken = sum(portion_total(p) for p in portions)
    shares = dict.fromkeys(member_ids, 0)
    for p in portions:
        if p.get("per_member"):
            weights = p.get("weights") or {}
            for m in p["members"]:
                shares[m] += p["amount"] * weights.get(m, 1)
        else:
            for m, v in split_weighted(p["amount"], p["members"], payer_id, p.get("weights"), currency):
                shares[m] += v
    if rest:
        for m, v in split_weighted(amount_minor - taken, rest, payer_id, split.get("rest_weights"), currency):
            shares[m] += v
    ordered = sorted(member_ids, key=lambda m: (m != payer_id, m))
    out = [(m, shares[m]) for m in ordered]
    assert sum(v for _, v in out) == amount_minor and all(v >= 0 and v % unit == 0 for _, v in out)
    return out


def is_special(split: dict | None) -> bool:
    """有特殊分法（指定金額或份數）；否則就是平分。"""
    return bool(split and (split.get("portions") or split.get("rest_weights")))


def split_members(split: dict | None) -> list[int]:
    """分攤規格裡的所有人（出現順序、不重複）。"""
    if not split:
        return []
    out = [m for p in split.get("portions") or [] for m in p["members"]] + list(split.get("rest") or [])
    return list(dict.fromkeys(out))


def _weights(w: dict | None) -> dict[int, int]:
    return {int(m): n for m, n in (w or {}).items() if n != 1}


def make_split(portions: list[tuple], rest: list[int], rest_weights: dict[int, int] | None = None) -> dict | None:
    """portion 清單＋剩下的人 → 存檔用的分攤規格；沒有 portion 也沒有份數 → None（平分）。
    portion：(金額, 成員) 或 (金額, 成員, per_member, {成員: 份數})；份數 1 不存、per_member false 不存
    （跟舊資料格式一樣）。"""
    out_p = []
    for p in portions:
        a, ms = p[0], list(p[1])
        d: dict = {"amount": a, "members": ms}
        if len(p) > 2 and p[2]:
            d["per_member"] = True
        if len(p) > 3 and (w := _weights(p[3])):
            d["weights"] = w
        out_p.append(d)
    split: dict = {"portions": out_p, "rest": list(rest)}
    if rw := _weights(rest_weights):
        split["rest_weights"] = rw
    return split if is_special(split) else None


def person_split(ids: list[int], fixed: dict[int, int], weights: dict[int, int]) -> dict | None:
    """每人一段的分法（打字改帳「分 阿明 100 阿傑x2 小王」、網頁表單「分：阿明 100、阿傑 x2、小王」共用）→ 分攤規格：
    寫了金額的人＝只有他一人的 portion（不在 rest）；其他人＝rest（份數照寫的，沒寫＝1）。全部都寫了金額 → rest 空
    （加總要等於總額）；沒有金額也沒有份數 → None（平分）。驗證交給 check_split。"""
    return make_split([(v, [m]) for m, v in fixed.items()], [m for m in ids if m not in fixed], weights)


def split_key(ids, split: dict | None) -> tuple:
    """比較「分法有沒有變」用（image-custom-split §5.1）：人、每組金額、份數、per_member、rest 都比，不只比名單；
    portion 的順序、組內成員順序不算。"""
    split = split if is_special(split) else None
    if split is None:
        return tuple(sorted(ids)), None
    portions = sorted((p["amount"], tuple(sorted(p["members"])), bool(p.get("per_member")),
                       tuple(sorted(_weights(p.get("weights")).items()))) for p in split.get("portions") or [])
    return (tuple(sorted(ids)), tuple(portions), tuple(sorted(split.get("rest") or [])),
            tuple(sorted(_weights(split.get("rest_weights")).items())))


def split_changed(ids, new: dict | None, current_ids, current: dict | None) -> bool:
    """改帳的「有沒有變更」：split_key 之外，逐項分的品項（誰吃什麼）與「大家」也要比——每人金額剛好一樣、
    只有誰吃什麼變了，或從逐項分改成一樣金額的指定金額，都算有改。"""
    def picked(split: dict | None):
        if not item_split.has_items(split):
            return None
        return [(it["n"], it["a"], sorted(it["m"])) for it in split["items"]], sorted(split["pool"])
    return split_key(ids, new) != split_key(current_ids, current) or picked(new) != picked(current)


def item_shares(item: "NewExpense") -> list[tuple[int, int]]:
    return compute_shares(item.amount_minor, item.participant_ids, item.payer_member_id, item.split,
                          item.currency or None)


def validate_amounts(currency: str, amount_minor: int, split: dict | None, max_amount_minor: int,
                     seq: int | None = None, old: tuple[str, int] | None = None) -> None:
    """寫入前最後一道驗證（§5.2）：幣別要支援；金額不超過該幣別上限；零小數幣別的金額與每個指定金額
    （含 per_member 的每人金額）都是 100 的倍數。不符 → LedgerError，訊息教怎麼改。
    seq／old＝改帳時的 #編號與修改前的（幣別, 金額），用來寫「改成 JPY 要一起改金額」的例子。"""
    c = cur.get(currency)
    if c is None:
        raise LedgerError(f"不支援的幣別 {currency or '（空白）'}")
    cap = cur.max_minor(currency, max_amount_minor)
    if amount_minor > cap:
        raise LedgerError(f"金額超過上限（{currency} 每筆最多 {format_money(currency, cap)}）")
    if c.unit == 1:
        return
    tag = f"#{seq} " if seq is not None else ""
    if amount_minor % c.unit:
        rounded = round_to_unit(Decimal(amount_minor), currency) // 100
        if seq is not None and old and old[0] != currency:
            raise LedgerError(f"#{seq} 是 {format_amount(currency, amount_minor)}，{c.name}沒有小數；改成 {currency} 要一起改金額："
                              f"改 #{seq} 金額 {currency} {rounded}")
        example = f"，例：改 #{seq} 金額 {currency} {rounded}" if seq is not None else f"，例：{currency} {rounded}"
        raise LedgerError(f"{tag}金額 {format_amount(currency, amount_minor)} 有小數，{c.name}沒有小數{example}")
    for p in (split or {}).get("portions") or []:
        if p["amount"] % c.unit:
            what = "每人金額" if p.get("per_member") else "指定的金額"
            fix = f"；請一起改分攤，例：改 #{seq} 分 平分" if seq is not None else "，請改成整數"
            raise (SplitConflict if seq is not None else LedgerError)(f"{tag}{what} {format_amount(currency, p['amount'])} 有小數，{c.name}沒有小數{fix}")


@dataclass
class NewExpense:
    payer_member_id: int
    participant_ids: list[int]
    amount_minor: int
    currency: str
    occurred_on: str              # YYYY-MM-DD，交易當地日期
    source: str                   # image / text
    source_item_index: int
    description: str | None = None
    merchant: str | None = None
    category: str | None = None
    raw_extraction: str | None = None
    needs_review: bool = False
    image_message_id: str | None = None
    kind: str = "expense"         # expense / repayment（還款：participant_ids＝[收款人]）
    split: dict | None = None     # 分攤規格（§8.4a）：{"portions": [{amount, members, per_member?, weights?}], "rest": [...], "rest_weights"?}；None＝平分


class ImageTaken(Exception):
    def __init__(self, message_id: str):
        super().__init__(message_id)
        self.message_id = message_id


# ---- 成員 ----

def label(row) -> str:
    return row["nickname"] or row["display_name"] or f"成員{row['member_id']}"


class Name(str):
    """顯示名稱（就是 str，比較／存檔都照舊）；另帶 aliases，只給卡片上的窄欄位挑一個放得下的別名。"""
    aliases: tuple[str, ...] = ()


def named(row) -> Name:
    n = Name(label(row))
    n.aliases = tuple(json.loads(row["aliases"] or "[]"))
    return n


# 兩個集合（virtual-members §5.5）：
# - 啟用成員（active_*）：已登記、啟用中（不含作廢列）。可以當付款人、分攤的人；選單、給模型的名單、精簡卡人數門檻。
# - 預設名單（default_*）：啟用成員裡 in_default=1 的人。「全部分／沒寫誰分／N 人分／除了某某」、人數設定、
#   名單確認、加入卡進度、卡片上「是不是全部」。
# 其他地方一律從這裡（或 entries.Roster 的 .active／.default）拿，不各自寫 SQL。

def active_roster(conn: sqlite3.Connection, group_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM members WHERE group_id=? AND registered=1 AND active=1 AND kind<>'void' ORDER BY member_id",
        (group_id,),
    ).fetchall()


def default_roster(conn: sqlite3.Connection, group_id: str) -> list[sqlite3.Row]:
    """預設名單：「全部分」展開成的這些人。"""
    return [r for r in active_roster(conn, group_id) if r["in_default"]]


def default_ids(conn: sqlite3.Connection, group_id: str) -> set[int]:
    return {r["member_id"] for r in default_roster(conn, group_id)}


def mark_members_left(conn: sqlite3.Connection, group_id: str, user_ids: list[str],
                      event_id: str | None = None) -> int:
    """成員離開群組（memberLeft）：標 active=0；有變動就撤銷名單確認（SPEC §6.2、§7.1）、ledger_version+1。
    呼叫端持有交易。worker（啟用中）與 webhook（停用期間；擁有者後台規格 §5.4）共用。回傳變動人數。
    只認真人（kind='line'；virtual-members §5.2 鐵則 5）。離開的人負責的代加入者，同一個交易裡解除負責關係
    （鐵則 4；他回來不會自己恢復）。一起結算的組不解散（joint-settlement §5.1）；他帶的家人原本跟他一起結算的，
    改成各自算，寫 audit（event_id＝離開的那個事件）。"""
    from . import virtual
    left: list[int] = []
    for uid in user_ids:
        row = conn.execute("SELECT member_id FROM members WHERE group_id=? AND line_user_id=? AND active=1 "
                           "AND kind='line'", (group_id, uid)).fetchone()
        if row is None:
            continue
        conn.execute("UPDATE members SET active=0 WHERE member_id=?", (row["member_id"],))
        left.append(row["member_id"])
    changed = len(left)
    for r in virtual.release_cared(conn, group_id, left):
        if r["settle_joint"] and event_id is not None:
            audit(conn, group_id, event_id, "member", "", None,
                  {"member_id": r["member_id"], "caretaker_id": r["caretaker_id"], "settle_joint": 1},
                  {"member_id": r["member_id"], "caretaker_id": None, "settle_joint": 0})
    if changed:
        conn.execute("UPDATE groups SET roster_ready=0, ledger_version=ledger_version+1 WHERE group_id=?",
                     (group_id,))
    return changed


def active_ids(conn: sqlite3.Connection, group_id: str) -> set[int]:
    """已登記且啟用的成員 id。len()＝群組人數（卡片要不要精簡用，flex.COMPACT_FROM）；不用設定的預期人數
    （名單還沒到齊時預期人數可能比實際多，卡片長度看的是實際有幾個人）。"""
    return {r[0] for r in conn.execute("SELECT member_id FROM members WHERE group_id=? AND registered=1 AND active=1 "
                                       "AND kind<>'void'", (group_id,))}


def active_count(conn: sqlite3.Connection, group_id: str) -> int:
    return len(active_ids(conn, group_id))


def member_by_user(conn: sqlite3.Connection, group_id: str, user_id: str) -> sqlite3.Row | None:
    """用 LINE userId 找成員：只認真人（kind='line'；virtual-members §5.2 鐵則 5）。"""
    return conn.execute(
        "SELECT * FROM members WHERE group_id=? AND line_user_id=? AND kind='line'", (group_id, user_id)
    ).fetchone()


def roster_ready(conn: sqlite3.Connection, group_id: str) -> bool:
    row = conn.execute("SELECT roster_ready FROM groups WHERE group_id=?", (group_id,)).fetchone()
    return bool(row and row["roster_ready"])


def bump_version(conn: sqlite3.Connection, group_id: str) -> None:
    conn.execute("UPDATE groups SET ledger_version=ledger_version+1 WHERE group_id=?", (group_id,))


def audit(conn, group_id: str, event_id: str, action: str, by_user: str,
          expense_id: int | None = None, before: dict | None = None, after: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO audit_log (group_id, expense_id, source_event_id, action, by_user, "
        "before_json, after_json, at) VALUES (?,?,?,?,?,?,?,?)",
        (group_id, expense_id, event_id, action, by_user,
         json.dumps(before, ensure_ascii=False) if before is not None else None,
         json.dumps(after, ensure_ascii=False) if after is not None else None, utc_iso()),
    )


# ---- 帳目 ----

def image_owner(conn, group_id: str, message_id: str) -> sqlite3.Row | None:
    """已連結圖片的帳目（含已軟刪除）。"""
    return conn.execute(
        "SELECT e.seq_no, e.status, e.needs_review FROM images i JOIN expenses e "
        "ON e.expense_id=i.expense_id WHERE i.message_id=? AND i.group_id=?",
        (message_id, group_id),
    ).fetchone()


def image_seqs(conn, group_id: str, message_id: str) -> list[int]:
    """這張圖記出來、還沒刪除的帳（#N，由小到大）；沒記過 → []。
    images.expense_id 只連到第一筆：一張收據「分開記」成多筆（choices.list_items）時，其他幾筆沒連圖，
    用「同一事件寫的、編號在第一筆之後（list_items 是第一筆的 index + i）、raw_extraction 一模一樣、沒連到別張圖」
    找回來（分開記的每筆複製同一份 raw；同一事件別張圖的帳讀到的收據不同、或連著自己的圖）。
    找多了（同一事件兩張圖讀到一模一樣的收據又都分開記）只會變成「請指定編號」，不會改錯筆。"""
    first = conn.execute(
        "SELECT e.expense_id, e.source_event_id, e.source_item_index, e.raw_extraction FROM images i JOIN expenses e "
        "ON e.expense_id=i.expense_id WHERE i.message_id=? AND i.group_id=?", (message_id, group_id)).fetchone()
    if first is None:
        return []
    rows = conn.execute(
        "SELECT e.seq_no FROM expenses e WHERE e.group_id=? AND e.status='active' AND (e.expense_id=? OR "
        "(e.source_event_id=? AND e.source='image' AND e.source_item_index>? "
        "AND e.raw_extraction IS ? AND e.raw_extraction IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM images o WHERE o.expense_id=e.expense_id AND o.message_id<>?))) "
        "ORDER BY e.seq_no",
        (group_id, first["expense_id"], first["source_event_id"], first["source_item_index"], first["raw_extraction"],
         message_id)).fetchall()
    return [r["seq_no"] for r in rows]


def is_split_receipt(conn, expense) -> bool:
    """這筆是不是「一張收據分開記成多筆」的第一筆（連著圖的那筆）：條件同 image_seqs，但不看有沒有刪除——
    兄弟帳刪了，收據上的品項仍然不全是這一筆的。寫 raw_extraction 會讓 image_seqs 找不到兄弟帳，所以這種帳絕不能寫。"""
    return conn.execute(
        "SELECT 1 FROM expenses e WHERE e.group_id=? AND e.source_event_id=? AND e.source='image' "
        "AND e.source_item_index>? AND e.raw_extraction IS ? "
        "AND NOT EXISTS (SELECT 1 FROM images o WHERE o.expense_id=e.expense_id) LIMIT 1",
        (expense["group_id"], expense["source_event_id"], expense["source_item_index"],
         expense["raw_extraction"])).fetchone() is not None


def items_source(conn, group_id: str, expense) -> sqlite3.Row | None:
    """這筆能不能逐項分（帳與收據的條件）→ 要讀的那張圖（images 列）；不能 → None。
    收據帳、不是還款、沒刪除、剛好連一張沒清掉的圖、不是分開記出來的。按鈕、網頁、讀完存檔、訊息寫入都用這個。"""
    if (expense["group_id"] != group_id or expense["source"] != "image" or expense["kind"] != "expense"
            or expense["status"] != "active"):
        return None
    images = conn.execute("SELECT * FROM images WHERE group_id=? AND expense_id=?",
                          (group_id, expense["expense_id"])).fetchall()
    if len(images) != 1 or images[0]["purged_at"] is not None or is_split_receipt(conn, expense):
        return None
    return images[0]


def _check_expense_members(conn, group_id: str, ids: set[int], kind: str) -> None:
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    active = "" if kind == "repayment" else "AND active=1 "
    found = conn.execute(
        f"SELECT COUNT(*) FROM members WHERE group_id=? AND registered=1 AND kind<>'void' "
        f"{active}AND member_id IN ({marks})", (group_id, *ids)).fetchone()[0]
    if found != len(ids):
        if kind == "repayment":
            raise LedgerError("還款的付款人或收款人不是本群組已登記的旅伴")
        raise LedgerError("付款人或分攤者不是本群組已登記、啟用中的旅伴")


def create_expense(conn, group_id: str, event_id: str, created_by: str, item: NewExpense,
                   max_split: int = MAX_SPLIT, max_amount_minor: int = cur.DEFAULT_MAX_MINOR) -> int:
    """寫一筆帳目＋份額＋圖片關聯＋audit＋版本。回傳 seq_no。失敗丟例外，由呼叫端 rollback。
    max_amount_minor＝2 位小數幣別每筆上限（Settings.max_amount_minor）；其他幣別照幣別表（§5.2）。"""
    validate_amounts(item.currency, item.amount_minor, item.split, max_amount_minor)
    max_split = min(max_split, MAX_SPLIT_HARD)
    if not 1 <= len(item.participant_ids) <= max_split:
        raise LedgerError(f"每筆限 1–{max_split} 人平分")
    if item.kind == "repayment" and (len(item.participant_ids) != 1
                                     or item.participant_ids[0] == item.payer_member_id):
        raise LedgerError("還款要寫兩個不同的人：還款 小王 給 Remus 700")
    ids = set(item.participant_ids) | {item.payer_member_id}
    _check_expense_members(conn, group_id, ids, item.kind)
    if item.split and item.kind != "expense":
        raise LedgerError("還款不能指定分攤金額")
    shares = item_shares(item)
    assert all(v % cur.unit(item.currency) == 0 for _, v in shares)

    seq = conn.execute(
        "SELECT COALESCE(MAX(seq_no), 0) + 1 FROM expenses WHERE group_id=?", (group_id,)
    ).fetchone()[0]
    now = utc_iso()
    expense_id = conn.execute(
        "INSERT INTO expenses (group_id, seq_no, payer_member_id, amount_minor, currency, merchant, "
        "description, category, occurred_on, source, source_event_id, source_item_index, "
        "raw_extraction, needs_review, created_by, created_at, updated_at, kind, split_spec) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (group_id, seq, item.payer_member_id, item.amount_minor, item.currency, item.merchant,
         item.description, item.category, item.occurred_on, item.source, event_id,
         item.source_item_index, item.raw_extraction, int(item.needs_review), created_by, now, now,
         item.kind, dump_split(item.split)),
    ).lastrowid
    conn.executemany(
        "INSERT INTO expense_shares (expense_id, member_id, share_minor) VALUES (?,?,?)",
        [(expense_id, m, s) for m, s in shares],
    )
    if item.image_message_id is not None:
        linked = conn.execute(
            "UPDATE images SET expense_id=? WHERE message_id=? AND group_id=? "
            "AND expense_id IS NULL AND purged_at IS NULL",
            (expense_id, item.image_message_id, group_id),
        ).rowcount
        if linked != 1:
            raise ImageTaken(item.image_message_id)
    after = {k: v for k, v in asdict(item).items() if k != "raw_extraction"}
    after.update(seq_no=seq, shares=shares)
    audit(conn, group_id, event_id, "create", created_by, expense_id, None, after)
    bump_version(conn, group_id)
    return seq


def expense_by_seq(conn, group_id: str, seq_no: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM expenses WHERE group_id=? AND seq_no=?", (group_id, seq_no)
    ).fetchone()


def confirm_expense(conn, group_id: str, event_id: str, by_user: str, expense) -> None:
    conn.execute(
        "UPDATE expenses SET needs_review=0, updated_at=? WHERE expense_id=? AND group_id=?",
        (utc_iso(), expense["expense_id"], group_id),
    )
    audit(conn, group_id, event_id, "confirm", by_user, expense["expense_id"],
          {"needs_review": 1}, {"needs_review": 0})
    bump_version(conn, group_id)


def list_expenses(conn, group_id: str, day: str | None = None) -> list[dict]:
    """未刪除帳目（含待確認），附付款人與份額標籤。"""
    where, args = "WHERE e.group_id=? AND e.status='active'", [group_id]
    if day:
        where += " AND e.occurred_on=?"
        args.append(day)
    return _expense_rows(conn, where, args)


def _expense_rows(conn, where: str, args: list) -> list[dict]:
    rows = conn.execute(
        "SELECT e.*, m.nickname, m.display_name, m.member_id FROM expenses e "
        "JOIN members m ON m.member_id=e.payer_member_id " + where + " ORDER BY e.seq_no", args).fetchall()
    out = []
    everyone: dict[int, str] | None = None
    for r in rows:
        shares = conn.execute(
            "SELECT s.share_minor, m.member_id, m.nickname, m.display_name FROM expense_shares s "
            "JOIN members m ON m.member_id=s.member_id WHERE s.expense_id=?",
            (r["expense_id"],),
        ).fetchall()
        ordered = sorted(shares, key=lambda s: (s["member_id"] != r["payer_member_id"], s["member_id"]))
        spec = load_split(r["split_spec"])
        names = {s["member_id"]: label(s) for s in shares}
        if item_split.has_items(spec):          # 點了便宜的品項、分到 0 元的人不在 shares 裡，說明仍要寫得出名字
            everyone = everyone if everyone is not None else all_names(conn, r["group_id"])
            names = everyone
        out.append({
            "seq_no": r["seq_no"], "amount_minor": r["amount_minor"], "currency": r["currency"],
            "description": r["description"], "merchant": r["merchant"],
            "occurred_on": r["occurred_on"], "needs_review": bool(r["needs_review"]),
            "payer": label(r), "shares": [(label(s), s["share_minor"]) for s in ordered],
            "share_ids": [s["member_id"] for s in ordered],
            "status": r["status"], "kind": r["kind"],
            "custom": spec is not None,                                       # 指定金額分攤（§8.4a）
            "split_note": split_note(spec, r["amount_minor"], lambda m: names.get(m, f"成員{m}"), r["currency"]) if spec else None,
            **item_notes(spec, [s["member_id"] for s in ordered], lambda m: names.get(m, f"成員{m}")),
        })
    return out


# ---- 結算、修改、刪除、匯率（M4）----

def all_names(conn, group_id: str) -> dict[int, str]:
    """含停用、未登記成員與作廢列（歷史餘額照算、舊帳查得到名字）。"""
    rows = conn.execute("SELECT * FROM members WHERE group_id=?", (group_id,)).fetchall()
    return {r["member_id"]: named(r) for r in rows}


def settle_expenses(conn, group_id: str) -> list:
    """所有未刪除帳目（含待確認，由結算函式排除並計數）。"""
    from .settle import Exp
    rows = conn.execute(
        "SELECT expense_id, seq_no, currency, amount_minor, payer_member_id, needs_review, kind FROM expenses "
        "WHERE group_id=? AND status='active' ORDER BY seq_no", (group_id,)).fetchall()
    shares: dict[int, list[tuple[int, int]]] = {}
    for s in conn.execute(
            "SELECT s.expense_id, s.member_id, s.share_minor FROM expense_shares s JOIN expenses e "
            "ON e.expense_id=s.expense_id WHERE e.group_id=? AND e.status='active'", (group_id,)):
        shares.setdefault(s["expense_id"], []).append((s["member_id"], s["share_minor"]))
    return [Exp(r["seq_no"], r["currency"], r["amount_minor"], r["payer_member_id"],
                tuple(sorted(shares.get(r["expense_id"], []))), bool(r["needs_review"]), r["kind"])
            for r in rows]


def descriptions(conn, group_id: str) -> dict[int, str]:
    rows = conn.execute("SELECT seq_no, description, merchant FROM expenses WHERE group_id=? AND status='active'",
                        (group_id,)).fetchall()
    return {r["seq_no"]: r["description"] or r["merchant"] or "" for r in rows}


# 管理員匯率表 fx_rates_set（v19，§5.3.2）：(group_id, code, base) → 1 code = num／den base。
# groups.fx_rate 已在 v19 搬進來（(MYR, TWD)），之後不再讀寫（D11）。

def get_rate_pair(conn, group_id: str, code: str, base: str) -> tuple[str, str] | None:
    """管理員設定的 (num, den) 字串；沒有 → None。"""
    row = conn.execute("SELECT num, den FROM fx_rates_set WHERE group_id=? AND code=? AND base=?",
                       (group_id, code, base)).fetchone()
    return (row["num"], row["den"]) if row else None


def set_rate_pair(conn, group_id: str, code: str, base: str, num: str, den: str,
                  by_user: str) -> tuple[str, str] | None:
    """寫入（覆蓋）管理員匯率；回傳修改前的 (num, den)。呼叫端持有交易、負責 audit 與版本。"""
    before = get_rate_pair(conn, group_id, code, base)
    conn.execute(
        "INSERT INTO fx_rates_set (group_id, code, base, num, den, by_user, at) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(group_id, code, base) DO UPDATE SET num=excluded.num, den=excluded.den, "
        "by_user=excluded.by_user, at=excluded.at",
        (group_id, code, base, num, den, by_user, utc_iso()))
    return before


def _pair_value(pair: tuple[str, str]) -> Decimal:
    num, den = pair
    return Decimal(num) if den == "1" else Decimal(num) / Decimal(den)


def get_fx(conn, group_id: str) -> Decimal | None:
    """舊介面：管理員設定的 1 MYR = ? TWD（fx_rates_set 的 (MYR, TWD)）。"""
    pair = get_rate_pair(conn, group_id, "MYR", "TWD")
    return _pair_value(pair) if pair else None


def set_fx(conn, group_id: str, event_id: str, by_user: str, rate: Decimal) -> str | None:
    """舊介面：設定 1 MYR = rate TWD（寫 fx_rates_set 的 (MYR, TWD)）；audit 格式照舊 {"fx_rate": …}。"""
    pair = set_rate_pair(conn, group_id, "MYR", "TWD", str(rate), "1", by_user)
    before = str(_pair_value(pair)) if pair else None
    audit(conn, group_id, event_id, "fx", by_user, None, {"fx_rate": before}, {"fx_rate": str(rate)})
    bump_version(conn, group_id)
    return before


def dump_split(split: dict | None) -> str | None:
    return json.dumps(split, separators=(",", ":")) if split else None


def used_currencies(conn, group_id: str) -> list[str]:
    """這個群組有效帳目用過的幣別（多的先；平手依代碼）。給「看不出幣別」卡與 LIFF 記帳表單置頂用（§5.5、§5.8）。"""
    rows = conn.execute("SELECT currency, COUNT(*) AS n FROM expenses WHERE group_id=? AND status='active' "
                        "GROUP BY currency ORDER BY n DESC, currency", (group_id,)).fetchall()
    return [r["currency"] for r in rows if cur.is_supported(r["currency"])]


def load_split(text: str | None) -> dict | None:
    """JSON 的 key 是字串：份數 {member_id: n} 轉回整數 key。"""
    if not text:
        return None
    split = json.loads(text)
    for p in split.get("portions") or []:
        if "weights" in p:
            p["weights"] = _weights(p["weights"])
    if "rest_weights" in split:
        split["rest_weights"] = _weights(split["rest_weights"])
    return split


def split_note(split: dict, amount_minor: int, name, currency: str | None = None) -> str:
    """分攤規格的說明（卡片小字、文字回覆）：「阿明、小王 分 2000.00；其餘 6000.00 由 4 人平分」；
    份數：「其餘 2700.00 由 8 人分（阿傑 2 份）」；每人金額：「阿明、小明 各 500.00」。
    逐項分照人寫：「阿明：啤酒；小美：榴槤冰（2 人分）；小王：榴槤冰（2 人分）；其他大家平分」（item_split.note_lines）。"""
    if item_split.has_items(split):
        return "；".join(item_split.note_lines(split["items"], split["pool"], name))

    def shares_of(w: dict | None) -> str:
        w = {m: n for m, n in (w or {}).items() if n != 1}
        return "（" + "、".join(f"{name(m)} {n} 份" for m, n in w.items()) + "）" if w else ""

    parts = []
    for p in split.get("portions") or []:
        who = "、".join(name(m) for m in p["members"])
        w = shares_of(p.get("weights"))
        if p.get("per_member"):
            parts.append(f"{who} 各 {format_amount(currency, p['amount'])}{w}")
        elif len(p["members"]) == 1:
            parts.append(f"{who} {format_amount(currency, p['amount'])}")
        else:
            parts.append(f"{who} 分 {format_amount(currency, p['amount'])}{w}")
    rest = split.get("rest") or []
    if rest:
        left = amount_minor - sum(portion_total(p) for p in split.get("portions") or [])
        who = f"{len(rest)} 人" if len(rest) > 3 else "、".join(name(m) for m in rest) + " "
        w = shares_of(split.get("rest_weights"))
        head = "其餘 " if split.get("portions") else ""
        parts.append(f"{head}{format_amount(currency, left)} 由 {who}{'分' + w if w else '平分'}")
    return "；".join(parts)


def item_notes(split: dict | None, share_ids: list[int], name) -> dict:
    """逐項分的帳，記帳卡每人一列要的：share_items＝每個分攤者（照 share_ids）點了什麼（沒點＝None）；
    share_tail＝最後幾行：點了東西但分到 0 元的人（沒有金額那一列）、「其他大家平分」。不是逐項分 → {}。"""
    if not item_split.has_items(split):
        return {}
    mine = item_split.by_person(split["items"], split["pool"])
    tail = [f"{item_split.plain(name(m), f'成員{m}')}：{what}" for m, what in mine.items() if m not in share_ids]
    rest = item_split.shared_line(split["items"])
    return {"share_items": [mine.get(m) for m in share_ids], "share_tail": tail + ([rest] if rest else [])}


def expense_snapshot(conn, expense) -> dict:
    shares = conn.execute("SELECT member_id, share_minor FROM expense_shares WHERE expense_id=? "
                          "ORDER BY member_id", (expense["expense_id"],)).fetchall()
    snap = {k: expense[k] for k in ("seq_no", "kind", "payer_member_id", "amount_minor", "currency",
                                    "description", "occurred_on", "needs_review", "status")} | {
        "shares": [(s["member_id"], s["share_minor"]) for s in shares]}
    if spec := load_split(expense["split_spec"]):     # 指定金額分攤才有（平分的帳快照跟以前一樣）
        snap["split"] = spec
    return snap


def update_expense(conn, group_id: str, event_id: str, by_user: str, expense, changes: dict,
                   participant_ids: list[int] | None = None, max_split: int = MAX_SPLIT,
                   split: dict | None = None, max_amount_minor: int = cur.DEFAULT_MAX_MINOR) -> dict:
    """改欄位並以 §8.4 規則重算分攤；needs_review 不動；圖片關聯不動。回傳修改後快照。

    指定金額分攤（§8.4a）：
    - 給了 participant_ids（改分攤者）→ 用 split（沒給＝這些人平分，也就是「平分」重設）；
      participant_ids 要等於 split 裡的所有人。
    - 沒給 participant_ids（改金額、付款人…）→ 保留原本的分攤規格，剩下的錢（rest）重新平分；
      分不了（指定加總 ≥ 新金額、或沒有剩下的人而加總 ≠ 新金額）→ LedgerError，請使用者一起改分攤。
      逐項分的帳（split 有 items）改金額、幣別、付款人 → 照誰吃什麼用新的重算每人金額；分攤者以重算為準
      （可能有人變 0 元，或從 0 元變回來），重算出來的人不當成新加的人。"""
    before = expense_snapshot(conn, expense)
    if participant_ids is None:
        split = load_split(expense["split_spec"])
    split = split if is_special(split) else None
    payer = changes.get("payer_member_id", expense["payer_member_id"])
    amount = changes.get("amount_minor", expense["amount_minor"])
    original = {m for m, _ in before["shares"]}
    ids = participant_ids if participant_ids is not None else [m for m, _ in before["shares"]]
    currency = changes.get("currency", expense["currency"])
    if (participant_ids is None and item_split.has_items(split)
            and changes.keys() & {"amount_minor", "currency", "payer_member_id"}
            and cur.is_supported(currency) and amount > 0 and amount % cur.unit(currency) == 0):
        # 金額或幣別不合 → 不重算，讓下面的 validate_amounts 照舊報錯
        allowed_ids = active_ids(conn, group_id) | original
        ids, split = item_split.item_split(amount, payer, item_split.clean_items(split["items"], allowed_ids),
                                           item_split.pool_of(split, allowed_ids, original), cur.unit(currency))
        original |= set(ids)
    # 成員狀態（image-custom-split §5.0 的表）：這筆原本就有的分攤者、沒換的付款人，就算已停用也照留；
    # 新加進來的分攤者、換上的付款人才要是啟用成員（_check_expense_members 本身不放寬，create_expense 也用它）
    added = set(ids) - original
    check = added | ({payer} if payer != expense["payer_member_id"] else set())
    if expense["kind"] == "repayment":
        check = set(ids) | {payer}
    _check_expense_members(conn, group_id, check, expense["kind"])
    max_split = min(max_split, MAX_SPLIT_HARD)
    # 每筆上限只在「改分攤名單而且新加了人」時套用目前的上限：上限會跟著人數設定與名單變（virtual-members §5.5），
    # 名單是原本的子集（只留或減少）、或沒動分攤者的修改，要保留舊帳原本的分攤方式（仍不超過 MAX_SPLIT_HARD）
    if not 1 <= len(ids) <= (max_split if added else MAX_SPLIT_HARD):
        raise LedgerError(f"每筆限 1–{max_split} 人平分")
    if expense["kind"] == "repayment" and (len(ids) != 1 or ids[0] == payer):
        raise LedgerError("還款的付款人與收款人必須是兩個不同的人")
    validate_amounts(currency, amount, split, max_amount_minor, expense["seq_no"],
                     (expense["currency"], expense["amount_minor"]))
    if split and expense["kind"] != "expense":
        raise LedgerError("還款不能指定分攤金額")
    try:
        shares = compute_shares(amount, ids, payer, split, currency)
    except LedgerError as exc:
        if participant_ids is None and split:     # 改金額碰到原本指定的金額：教他一起改分攤
            seq = expense["seq_no"]
            raise SplitConflict(f"#{seq} 有指定個人金額（{exc}）。請一起改分攤，例：改 #{seq} 分 阿明 100 我 小王"
                              f"（沒寫金額的人平分剩下的），或 改 #{seq} 分 平分") from None
        raise
    assert all(v % cur.unit(currency) == 0 for _, v in shares)
    allowed = {"payer_member_id", "amount_minor", "currency", "occurred_on", "description"}
    assert set(changes) <= allowed
    sets = ", ".join(f"{k}=?" for k in changes)   # 欄位名來自固定白名單
    conn.execute(f"UPDATE expenses SET {sets}{', ' if sets else ''}split_spec=?, updated_at=? "
                 f"WHERE expense_id=? AND group_id=?",
                 (*changes.values(), dump_split(split), utc_iso(), expense["expense_id"], group_id))
    conn.execute("DELETE FROM expense_shares WHERE expense_id=?", (expense["expense_id"],))
    conn.executemany("INSERT INTO expense_shares (expense_id, member_id, share_minor) VALUES (?,?,?)",
                     [(expense["expense_id"], m, s) for m, s in shares])
    after = expense_snapshot(conn, conn.execute("SELECT * FROM expenses WHERE expense_id=?",
                                                (expense["expense_id"],)).fetchone())
    audit(conn, group_id, event_id, "update", by_user, expense["expense_id"], before, after)
    bump_version(conn, group_id)
    return after


def delete_expense(conn, group_id: str, event_id: str, by_user: str, expense) -> None:
    before = expense_snapshot(conn, expense)
    conn.execute("UPDATE expenses SET status='deleted', updated_at=? WHERE expense_id=? AND group_id=?",
                 (utc_iso(), expense["expense_id"], group_id))
    audit(conn, group_id, event_id, "delete", by_user, expense["expense_id"], before,
          before | {"status": "deleted"})
    bump_version(conn, group_id)


def expense_view(conn, group_id: str, seq_no: int) -> dict | None:
    """單筆（含已刪除）顯示用資料，格式同 list_expenses。"""
    rows = _expense_rows(conn, "WHERE e.group_id=? AND e.seq_no=?", [group_id, seq_no])
    return rows[0] if rows else None


# ---- 機器人記帳結果訊息（引用回覆用）----

BOT_MESSAGE_TTL_DAYS = 30


def remember_bot_message(conn, group_id: str, message_id: str, seq_nos: list[int], at: str) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO bot_messages (group_id, message_id, seq_no, at) VALUES (?,?,?,?)",
        [(group_id, message_id, s, at) for s in seq_nos])


def quoted_seqs(conn, group_id: str, message_id: str) -> list[int]:
    rows = conn.execute("SELECT seq_no FROM bot_messages WHERE group_id=? AND message_id=? ORDER BY seq_no",
                        (group_id, message_id)).fetchall()
    return [r["seq_no"] for r in rows]


def purge_bot_messages(conn, before: str) -> int:
    return conn.execute("DELETE FROM bot_messages WHERE at<?", (before,)).rowcount
