"""結算（SPEC §10；多幣別規格 §5.4）：純函式，全部用最小單位整數，不用浮點。

- 只算 status=active 且 needs_review=0 的帳；待確認另計筆數。
- 每筆：付款人 +amount_minor，分攤者 −share_minor。淨額總和必為 0。
- base=None（原幣分開）：依幣別分組。排序：呼叫端給的 lead（群組預設幣別、結算幣別）先，其他依代碼。
- 合併成 base：每筆 currency != base 的帳用自己幣別的匯率（RateSource，分數 num／den）換成 base：
  總額 = amount × num ÷ den，依 base 的 unit 一次 ROUND_HALF_UP（零小數幣別進到主單位）；份額按原份額比例
  以 base 的 unit 用最大餘數法分配（同額依 §8.4 排序：付款人先、其餘 member_id 遞增）。全程整數／分數，不捨入中間值。
- 轉帳：每次配對「欠最多」與「應收最多」者，取較小值；同額依 member_id 小者先。
- 還款（kind=repayment）：存成「付款人＝還錢的人、唯一份額＝收錢的人」，與一般帳共用同一套計算（含換算）。
- 一起結算（joint-settlement §5.2）：個人淨額照舊每人一份，只有轉帳改用「單位」淨額配對（units；空表＝每人自己一個單位）。
- 台幣轉帳湊整（RP-02）：幣別是 TWD 的那一組，單位淨額先湊成整數元（whole_twd）再配對；個人淨額照舊有小數。
  「這個人的單位還要收付多少」一律看湊整後的數字（unit_pay），「結清了沒」看 settled；其他幣別＝原本的單位淨額。
- derive() 是唯一的計算來源：結算、結算明細、個人收付、網頁帳本都由它而來。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, localcontext
from fractions import Fraction

from . import currency as cur
from .ledger import allocate

SAFE_MAX = 2 ** 53          # 網頁帳本的 JS 只能精確表示到這裡（§5.4 安全）


@dataclass(frozen=True)
class Exp:
    seq_no: int
    currency: str
    amount_minor: int
    payer_id: int
    shares: tuple[tuple[int, int], ...]   # (member_id, share_minor)
    needs_review: bool = False
    kind: str = "expense"                 # expense / repayment


@dataclass(frozen=True)
class Unit:
    """一起結算的一群人（至少兩位）：真人在前、照編號，後面是跟著負責人的家人朋友。"""
    real: tuple[int, ...]
    cared: tuple[int, ...] = ()

    @property
    def ids(self) -> tuple[int, ...]:
        return self.real + self.cared


# 單位對照表：member_id → Unit。只放兩人以上的單位（app/joint.py 讀出）；不在表裡＝自己一個單位
Units = dict[int, Unit]


def unit_ids(units: Units | None, member_id: int) -> tuple[int, ...]:
    """跟 member_id 同一個單位的人（含自己；真人在前）。"""
    u = (units or {}).get(member_id)
    return u.ids if u is not None else (member_id,)


def unit_net(balances: dict[int, int], units: Units | None, member_id: int) -> int:
    """member_id 那個單位的淨額（單位內個人淨額加總）。"""
    return sum(balances.get(m, 0) for m in unit_ids(units, member_id))


def _rep(ids: tuple[int, ...], real, balances: dict[int, int], net: int) -> int:
    """單位的代表（轉帳兩端用的編號，畫面上不顯示）：真人優先 → 淨額跟單位同方向、絕對值最大 → 編號小。"""
    return min(ids, key=lambda m: (m not in real, -max(balances.get(m, 0) * (1 if net > 0 else -1), 0), m))


def unit_balances(balances: dict[int, int], units: Units | None) -> dict[int, int]:
    """個人淨額 → 單位淨額（鍵＝代表；沒有單位的人照舊）。"""
    if not units:
        return balances
    out: dict[int, int] = {}
    done: set[int] = set()
    for m, v in balances.items():
        if m in done:
            continue
        u = units.get(m)
        if u is None:
            out[m] = v
            continue
        done.update(u.ids)
        net = unit_net(balances, units, m)
        out[_rep(u.ids, u.real, balances, net)] = net
    return out


# ---- 台幣轉帳湊整（RP-02）----

WHOLE_CURRENCY, WHOLE = "TWD", 100        # 轉帳湊到整數元（1 元＝100 分）。跟 currency.unit 無關：台幣記帳照舊有小數
WHOLE_NOTE = "台幣轉帳湊成整數元，差不到 1 元不用補"


def slack(code: str) -> int:
    """轉帳跟實際欠款最多可以差多少（最小單位）：台幣不到 1 元，其他幣別一分都不能差。"""
    return WHOLE - 1 if code == WHOLE_CURRENCY else 0


def whole_twd(net: dict[int, int]) -> dict[int, int]:
    """單位淨額（分，合計 0）→ 整數元：合計還是 0，每個單位跟原本差不到 1 元。
    先全部往下取整，缺的 k 元給 k 個有零頭的單位各 +1 元：欠不到 1 元的先（變成 0）→ 1 元以上的 → 要收不到 1 元的最後；
    同一種零頭大的先；零頭一樣先給要收錢的人（兩人平分 352.50 → 轉 353，不看誰的編號小），再照編號。所以大家都差不到 1 元時全部是 0。"""
    def order(m: int) -> tuple[int, int, bool, int]:
        small = abs(net[m]) < WHOLE
        return (0 if net[m] < 0 else 2) if small else 1, -(net[m] % WHOLE), net[m] < 0, m
    k = -sum(v // WHOLE for v in net.values())
    up = set(sorted((m for m, v in net.items() if v % WHOLE), key=order)[:k])
    out = {m: (v // WHOLE + (m in up)) * WHOLE for m, v in net.items()}
    assert sum(out.values()) == 0, "湊整後淨額總和不為零"
    assert all(abs(out[m] - v) < WHOLE for m, v in net.items()), "湊整差了 1 元以上"
    return out


def num_text(d: Decimal | Fraction, sig: int = 6) -> str:
    """匯率的顯示文字（只用於顯示）：Decimal 照原樣去掉多餘的 0；除不盡的分數取 sig 位有效數字。"""
    if isinstance(d, Fraction):
        q = Decimal(d.numerator) / Decimal(d.denominator)
        if q:                                   # 超過 sig 位有效數字 → 四捨五入（整數位不動）
            exp = min(q.adjusted() - sig + 1, 0)
            if q.normalize().as_tuple().exponent < exp:
                q = q.quantize(Decimal(1).scaleb(exp), rounding=ROUND_HALF_UP)
        d = q
    text = format(d.normalize(), "f")
    return text


def exact_text(value: Fraction) -> str | None:
    """精確的小數文字（存檔用）：有限小數 → 完整位數、不捨入；除不盡 → None（呼叫端改存分子分母）。"""
    d = value.denominator
    for p in (2, 5):
        while d % p == 0:
            d //= p
    if d != 1:
        return None
    with localcontext() as ctx:
        ctx.prec = 200
        text = format((Decimal(value.numerator) / Decimal(value.denominator)).normalize(), "f")
    assert Fraction(Decimal(text)) == value
    return text


def rate_cmd(code: str, value: Fraction) -> str:
    """建議管理員打的「匯率 X 數字」：數字一定能被「匯率」指令接受（≤ 6 位有效數字）；四捨五入過就註明。"""
    text = num_text(value)
    return f"匯率 {cur.typed(code)} {text}" + ("（已四捨五入）" if Fraction(Decimal(text)) != value else "")


@dataclass(frozen=True)
class RateSource:
    """一個幣別換成結算幣別的匯率：1 code = num／den base（§5.3.1）。換算時才一次捨入。"""
    num: Decimal
    den: Decimal
    label: str                    # 例「1 JPY = 0.2077 TWD（兆豐現鈔賣出，2026-12-08 11:07 牌價，12-08 11:10 查）」
    note: str | None = None       # 例「牌價每天變，要固定請管理員打：匯率 JPY 0.2077」
    kind: str = ""                # admin／receipts／live（兆豐牌價）
    code: str = "MYR"
    base: str = "TWD"

    @property
    def fraction(self) -> Fraction:
        return Fraction(self.num) / Fraction(self.den)

    @property
    def rate(self) -> Decimal:            # 只用於顯示／結果紀錄；換算一律用 fraction
        """顯示、相容用的值（den=1 時就是 num 本身）。計算一律用 fraction。"""
        if self.den == 1:
            return self.num
        return Decimal(num_text(self.fraction, 8))

    @property
    def rate_text(self) -> str:
        return num_text(self.fraction)


Rates = dict[str, RateSource]


def as_rates(rate) -> Rates | None:
    """相容：舊呼叫端傳 Decimal（1 MYR = r TWD）或單一 RateSource → {code: RateSource}。"""
    if rate is None or isinstance(rate, dict):
        return rate or None
    if isinstance(rate, RateSource):
        return {rate.code: rate}
    r = Decimal(rate)
    return {"MYR": RateSource(r, Decimal(1), f"匯率 1 MYR = {r} TWD", code="MYR", base="TWD")}


def _base_of(rates: Rates | None, base: str | None) -> str | None:
    if base is not None or not rates:
        return base
    return next(iter(rates.values())).base


def rate_lines(rate) -> list[str]:
    """每個被換算的幣別一行（§5.4 rate_text）。"""
    return [r.label for r in (as_rates(rate) or {}).values()]


def rate_text(rate) -> str:
    return "；".join(rate_lines(rate))


def rate_note(rate) -> str | None:
    notes = []
    for r in (as_rates(rate) or {}).values():
        if r.note and r.note not in notes:
            notes.append(r.note)
    return "\n".join(notes) or None


def rate_value(rate) -> Decimal | None:
    """相容：單一匯率的值。"""
    rates = as_rates(rate)
    if not rates:
        return None
    return next(iter(rates.values())).rate


@dataclass
class Report:
    currency: str
    count: int
    balances: dict[int, int]
    transfers: list[tuple[int, int, int]]   # (付款的人, 收款的人, 金額)
    repayments: int
    offset: bool                            # 合併後不用轉帳、但原幣分開還有餘額（§5.4）
    pay: dict[int, int]                     # 同 Derivation.pay
    rounded: bool                           # 同 Derivation.rounded


@dataclass
class Person:
    """推演：① owed＝分攤份額；② paid＝付出的帳＋還款付出−還款收到；③ net＝② − ①。"""
    shares: list[tuple[int, int]] = field(default_factory=list)       # (#seq, 份額)
    paid: list[tuple[int, int]] = field(default_factory=list)         # (#seq, 付的總額)
    repaid_out: list[tuple[int, int]] = field(default_factory=list)   # (#seq, 還出去)
    repaid_in: list[tuple[int, int]] = field(default_factory=list)    # (#seq, 收到還款)

    @property
    def owed(self) -> int:
        return sum(v for _, v in self.shares)

    @property
    def outlay(self) -> int:
        return (sum(v for _, v in self.paid) + sum(v for _, v in self.repaid_out)
                - sum(v for _, v in self.repaid_in))

    @property
    def net(self) -> int:
        return self.outlay - self.owed


@dataclass
class Derivation:
    currency: str
    count: int
    repayments: int
    people: dict[int, Person]
    transfers: list[tuple[int, int, int]]
    pay: dict[int, int]           # 單位要收付的淨額（鍵＝代表），transfers 由它配對：台幣湊整到元，其他幣別＝原本的單位淨額
    rounded: bool                 # 湊整有改到數字（轉帳跟淨額差幾角）→ 畫面加 WHOLE_NOTE
    offset: bool = False          # 合併後不用轉帳、但原幣分開還有餘額 →「換算成 X 後不用轉帳」

    @property
    def balances(self) -> dict[int, int]:
        return {m: p.net for m, p in self.people.items()}


def unit_pay(d: Derivation | Report, units: Units | None, member_id: int) -> int:
    """member_id 的單位還要收付多少（跟轉帳同一個數字；0＝不用再轉）。"""
    return sum(d.pay.get(m, 0) for m in unit_ids(units, member_id))


def person_due(d: Derivation, units: Units | None, member_id: int) -> int:
    """個人淨額，但已經不用收付的零頭當 0（給「還要付 X」用）：自己一個單位 → 單位不用再轉就是 0；
    一起結算的人照舊看個人淨額，台幣不到 1 元當 0。"""
    net = d.balances.get(member_id, 0)
    settled_up = abs(net) <= slack(d.currency) if member_id in (units or {}) else unit_pay(d, units, member_id) == 0
    return 0 if settled_up else net


def settled(d: Derivation | Report) -> bool:
    """這一組大家都結清了：沒有轉帳，每個人的淨額也是 0（台幣差不到 1 元算 0）。一起結算的人互欠 → 還沒。"""
    return not d.transfers and all(abs(v) <= slack(d.currency) for v in d.balances.values())


def _order(member_id: int, payer_id: int) -> tuple[bool, int]:
    return (member_id != payer_id, member_id)


def add(balances: dict[int, int], payer_id: int, total: int, shares) -> None:
    balances[payer_id] = balances.get(payer_id, 0) + total
    for m, s in shares:
        balances[m] = balances.get(m, 0) - s


def convert(exp: Exp, rate, base: str | None = None) -> tuple[int, list[tuple[int, int]]]:
    """一筆換成 base：總額 = amount × num／den（分數精確計算）依 base 的 unit ROUND_HALF_UP；
    份額按比例以 base 的 unit 用最大餘數法分配，合計恰等於總額。rate：RateSource 或 Decimal（相容，base TWD）。"""
    if isinstance(rate, RateSource):
        frac, base = rate.fraction, base or rate.base
    else:
        frac, base = Fraction(Decimal(rate)), base or "TWD"
    unit = cur.unit(base)
    q = Fraction(exp.amount_minor) * frac / unit
    total = int((q + Fraction(1, 2)) // 1) * unit                 # ROUND_HALF_UP（金額恆正）
    if exp.amount_minor == 0:
        return total, [(m, 0) for m, _ in exp.shares]
    ordered = sorted(exp.shares, key=lambda s: _order(s[0], exp.payer_id))
    parts = allocate(total, [s for _, s in ordered], unit)
    got = {m: v for (m, _), v in zip(ordered, parts)}
    out = [(m, got[m]) for m, _ in exp.shares]
    assert sum(v for _, v in out) == total
    return total, out


def transfers(balances: dict[int, int]) -> list[tuple[int, int, int]]:
    bal = {m: v for m, v in balances.items() if v}
    assert sum(bal.values()) == 0, "淨額總和不為零"
    out = []
    while bal:
        debtor = min(bal, key=lambda m: (bal[m], m))          # 最負（欠最多）
        creditor = min(bal, key=lambda m: (-bal[m], m))       # 最正（應收最多）
        amount = min(-bal[debtor], bal[creditor])
        out.append((debtor, creditor, amount))
        for m, delta in ((debtor, amount), (creditor, -amount)):
            bal[m] += delta
            if bal[m] == 0:
                del bal[m]
    return out


def currency_order(codes, lead: tuple[str, ...] = ()) -> list[str]:
    """原幣分開的順序（§5.4）：lead（群組預設幣別、結算幣別）先，其他依代碼。"""
    lead = tuple(dict.fromkeys(c for c in lead if c))
    return sorted(codes, key=lambda c: (lead.index(c) if c in lead else len(lead), c))


def derive(expenses: list[Exp], rates=None, base: str | None = None,
           lead: tuple[str, ...] = (), units: Units | None = None) -> tuple[list[Derivation], int]:
    """唯一的結算計算。units：一起結算的單位對照表（joint.units）；正式程式的呼叫端一定要帶（tests/test_joint_settle.py
    掃描），只影響轉帳與 offset，不影響個人淨額。base=None 且沒有 rates → 原幣分開；有 base → 全部合併成 base（≠ base 的幣別一定要在 rates 裡）。
    相容：rates 傳 Decimal（1 MYR = r TWD）→ base TWD。回傳（各幣推演, 待確認筆數）。"""
    rates = as_rates(rates)
    base = _base_of(rates, base)
    confirmed = [e for e in expenses if not e.needs_review]
    pending = len(expenses) - len(confirmed)
    groups: dict[str, list[Exp]] = {}
    for e in confirmed:
        groups.setdefault(base if base is not None else e.currency, []).append(e)
    out = []
    for c in currency_order(groups, lead):
        people: dict[int, Person] = {}
        bal: dict[int, int] = {}
        for e in groups[c]:
            if base is not None and e.currency != base:
                total, shares = convert(e, rates[e.currency], base)
            else:
                total, shares = e.amount_minor, list(e.shares)
            add(bal, e.payer_id, total, shares)
            payer = people.setdefault(e.payer_id, Person())
            if e.kind == "repayment":
                payer.repaid_out.append((e.seq_no, total))
                for m, v in shares:
                    people.setdefault(m, Person()).repaid_in.append((e.seq_no, v))
            else:
                payer.paid.append((e.seq_no, total))
                for m, v in shares:
                    people.setdefault(m, Person()).shares.append((e.seq_no, v))
        assert sum(bal.values()) == 0, "淨額總和不為零"
        assert all(p.net == bal.get(m, 0) for m, p in people.items())
        net = unit_balances(bal, units)
        pay = whole_twd(net) if c == WHOLE_CURRENCY else net
        out.append(Derivation(c, len(groups[c]), sum(e.kind == "repayment" for e in groups[c]),
                              people, transfers(pay), pay, pay != net))
    if base is not None and out and not out[0].transfers:
        originals, _ = derive(expenses, units=units)
        out[0].offset = any(d.transfers for d in originals)      # 看「還要不要轉」：單位內互欠不算
    return out, pending


def unsafe(derivs: list[Derivation]) -> bool:
    """換算後任何整數（每筆總額、每份、每人應負擔／實際付出／淨額、轉帳）的絕對值 ≥ 2^53 → True（§5.4 安全）。"""
    for d in derivs:
        for p in d.people.values():
            items = p.shares + p.paid + p.repaid_out + p.repaid_in
            if any(abs(v) >= SAFE_MAX for _, v in items) or \
                    any(abs(x) >= SAFE_MAX for x in (p.owed, p.outlay, p.net)):
                return True
        if any(v >= SAFE_MAX for _, _, v in d.transfers):
            return True
    return False


def settle(expenses: list[Exp], rates=None, base: str | None = None,
           lead: tuple[str, ...] = (), units: Units | None = None) -> tuple[list[Report], int]:
    """結算報表（由 derive() 推出，數字同一來源）。"""
    derivs, pending = derive(expenses, rates, base, lead, units)
    return reports_of(derivs), pending


def reports_of(derivs: list[Derivation]) -> list[Report]:
    return [Report(d.currency, d.count, dict(d.balances), d.transfers, d.repayments, d.offset, dict(d.pay), d.rounded)
            for d in derivs]


def amount(code: str, minor: int) -> str:
    """結算裡的金額（區塊已標幣別）：千分位、零小數幣別不顯示小數（currency.format_amount）。"""
    return cur.format_amount(code, minor)


def signed(minor: int, code: str = "") -> str:
    return ("+" if minor > 0 else "−" if minor < 0 else "") + amount(code, abs(minor))


def pending_amounts(expenses: list[Exp]) -> dict[str, int]:
    out: dict[str, int] = {}
    for e in expenses:
        if e.needs_review:
            out[e.currency] = out.get(e.currency, 0) + e.amount_minor
    return out


def _pending_note(pending: int, amounts: dict[str, int] | None) -> str:
    note = f"⚠ {pending} 筆待確認未計入"
    if amounts:
        note += "（" + "、".join(cur.format_money(c, v) for c, v in sorted(amounts.items())) + "）"
    return note


def offset_text(code: str) -> str:
    return f"換算成 {code} 後不用轉帳"


def _head(head: str, rate, tail: str = "") -> list[str]:
    """標題「（…，匯率…）」：一個匯率照舊放在括號裡；多個 → 括號後每個幣別一行。"""
    lines = rate_lines(rate)
    if len(lines) == 1:
        return [f"{head}，{lines[0]}{tail}）"]
    return [f"{head}{tail}）"] + lines


def format_reports(reports: list[Report], pending: int, names: dict[int, str],
                   rate=None, pending_by_currency: dict[str, int] | None = None) -> str:
    return "\n\n".join(report_blocks(reports, pending, names, rate, pending_by_currency))


def report_blocks(reports: list[Report], pending: int, names: dict[int, str],
                  rate=None, pending_by_currency: dict[str, int] | None = None,
                  who: dict[int, str] | None = None) -> list[str]:
    """文字結算：每個幣別一個 block（format.pack 再裝進訊息，單一 block 太長會按行切）。
    who：轉帳行專用的名字（單位寫「阿明＋小美」、代加入的人寫「奶奶（阿明負責）」；joint.labels）；None＝names。
    沒有轉帳就是結清；但一起結算的人之間互欠時，每人一列的淨額照樣列出來（settled）。"""
    who = who or names
    if all(settled(r) for r in reports):
        if reports and reports[0].offset:
            blocks = ["\n".join([f"💰 {offset_text(reports[0].currency)}"] + rate_lines(rate))]
            if rate_note(rate):                          # 例：IDR／VND 牌價精度低、要固定請設匯率
                blocks.append(rate_note(rate))
        else:
            blocks = ["目前大家都結清了 🎉"]
        if any(r.rounded for r in reports):
            blocks.append(WHOLE_NOTE)
        if pending:
            blocks.append(_pending_note(pending, pending_by_currency))
        return ["\n".join(blocks)]
    blocks = []
    for r in reports:
        if settled(r):
            blocks.append(f"💰 {r.currency}（{r.count} 筆）：已結清" + (f"\n{WHOLE_NOTE}" if r.rounded else ""))
            continue
        head = f"💰 結算（{r.currency}，{r.count} 筆"
        if r.repayments:
            head += f"，含 {r.repayments} 筆還款"
        lines = _head(head, rate) if rate_lines(rate) else [head + "）"]
        for m in sorted(r.balances, key=lambda m: (-r.balances[m], m)):
            if r.balances[m]:
                lines.append(f"{names.get(m, f'成員{m}')} {signed(r.balances[m], r.currency)}")
        if not r.transfers:
            lines.append(offset_text(r.currency) if r.offset else "已結清 🎉")
        for d, c, amt in r.transfers:
            lines.append(f"👉 {who.get(d, f'成員{d}')} → {who.get(c, f'成員{c}')} {amount(r.currency, amt)}")
        if r.rounded:
            lines.append(WHOLE_NOTE)
        blocks.append("\n".join(lines))
    if pending:
        blocks.append(_pending_note(pending, pending_by_currency))
    if rate_note(rate):
        blocks.append(rate_note(rate))
    blocks.append("（結算只是報表，不代表已付款）")
    return blocks


def balance_summary(reports: list[Derivation], names: dict[int, str]) -> str:
    """明細尾端的簡短餘額（還要收付多少，跟結算的轉帳同一個數字）：一起結算的人合成一項（names 要給單位名稱，
    joint.short_names）。"""
    parts = []
    for r in reports:
        items = [f"{names.get(m, f'成員{m}')} {signed(v, r.currency)}"
                 for m, v in sorted(r.pay.items(), key=lambda kv: (-kv[1], kv[0])) if v]
        parts.append(f"{r.currency}：" + ("、".join(items) if items else "已結清"))
    return "💰 目前餘額｜" + "；".join(parts) if parts else ""


TERMS_MAX = 12


def _terms(items: list[tuple[int, int]], total: int, code: str) -> str:
    if not items:
        return "0"
    if len(items) > TERMS_MAX:
        return f"共 {len(items)} 筆 = {amount(code, total)}"
    body = " + ".join(f"#{seq} {amount(code, v)}" for seq, v in items)
    return body + (f" = {amount(code, total)}" if len(items) > 1 else "")


def format_derivation(derivs: list[Derivation], pending: int, names: dict[int, str],
                      rate=None, who: dict[int, str] | None = None) -> list[str]:
    """結算明細：每個幣別一段（每段一則訊息內容；太長由 format.pack 按行切）。who：轉帳行專用的名字；None＝names。"""
    who = who or names

    def name(m: int) -> str:
        return names.get(m, f"成員{m}")

    codes = list(as_rates(rate) or {})
    blocks = []
    for d in derivs:
        order = sorted(d.people, key=lambda m: m)
        c = d.currency
        head = f"🧮 結算推演（{c}，{d.count} 筆"
        if d.repayments:
            head += f"，含 {d.repayments} 筆還款"
        lines = _head(head, rate, f"，{'、'.join(codes)} 逐筆換算") if codes else [head + "）"]
        lines.append("① 每人應負擔")
        for m in order:
            p = d.people[m]
            lines.append(f"{name(m)}：{_terms(p.shares, p.owed, c)}")
        lines.append("② 實際付出")
        for m in order:
            p = d.people[m]
            parts = []
            if p.paid:
                parts.append(_terms(p.paid, sum(v for _, v in p.paid), c))
            if p.repaid_out:
                parts.append("還款付出 " + _terms(p.repaid_out, sum(v for _, v in p.repaid_out), c))
            if p.repaid_in:
                parts.append("− 還款收到 " + _terms(p.repaid_in, sum(v for _, v in p.repaid_in), c))
            text = "；".join(parts) if parts else "0"
            if len(parts) > 1:
                text += f"｜合計 {amount(c, p.outlay)}"
            lines.append(f"{name(m)}：{text}")
        lines.append("③ 淨額 = ② − ①")
        for m in order:
            p = d.people[m]
            lines.append(f"{name(m)}：{amount(c, p.outlay)} − {amount(c, p.owed)} = "
                         f"{signed(p.net, c) or amount(c, 0)}")
        total = sum(p.net for p in d.people.values())
        lines.append(f"④ 驗算：加總 = {amount(c, total)} " + ("✅" if total == 0 else "❌"))
        lines.append("⑤ 轉帳")
        empty = f"（{offset_text(c)}）" if d.offset else "（已結清）"
        lines += [f"👉 {who.get(a, f'成員{a}')} → {who.get(b, f'成員{b}')} {amount(c, v)}" for a, b, v in d.transfers] or [empty]
        if d.rounded:
            lines.append(WHOLE_NOTE)
        blocks.append("\n".join(lines))
    if pending:
        blocks.append(f"⚠ {pending} 筆待確認未計入")
    if blocks and rate_note(rate):
        blocks.append(rate_note(rate))
    return blocks or ["目前沒有已確認的帳目可以推演"]
