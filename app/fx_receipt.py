"""換匯收據 → 實際匯率（M4c；多幣別規格 §5.7）。

- LLM 只抄收據上印的數字；匯率由程式計算（分數，不捨入）：實際匯率 = 一邊的 minor ÷ 另一邊的 minor（含手續費）。
- 任一支援幣別對另一支援幣別。兩邊金額都必須是該幣別合法的 minor（2 位小數幣別最多 2 位小數、零小數幣別整數），
  否則這張不能用（不捨入）；比率、合理性、存檔、平均全部用同一組 minor。
- 存法不分方向：幣別對 cur1 < cur2（依代碼排序）＋各自的 minor；rate＝1 cur1 = ? cur2（顯示用）；paid_code＝客人付出的幣別。
- 合理性（取代 3–15）：在 (cur1, cur2) 方向，兆豐牌價區間 [buy(cur1)／sell(cur2) × 0.7, sell(cur1)／buy(cur2) × 1.3]
  （TWD 固定 1；兩端都不是 TWD 須同一批）；美金對沒有兆豐牌價的幣別（印度盧比等）改用幣別表的 usd_range。區間內才列入平均；超出或沒有參考值 → 照存但 excluded=1、不影響結算。
- 加權平均以 (外幣, 結算目標) 對為單位：只用幣別對正好相符、excluded=0 的（D10）。**絕不自動設定結算匯率**。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from . import currency as cur
from . import fx_rates
from .db import utc_iso
from .extractor import FxReceipt
from .settle import exact_text, num_text, rate_cmd

WARN_DIFF = Fraction(2, 100)
LEGACY_PAIRS = {"TWD_per_MYR": ("MYR", "TWD"), "MYR_per_TWD": ("MYR", "TWD"), "MYR_per_100TWD": ("MYR", "TWD")}
MULTI_HINT = "多次換匯可以分別傳，我會幫你算加權平均（@我 匯率 平均）"
NONE_YET = "還沒有換匯收據；引用收據照片 @我 匯率 就會幫你算（成員傳的要管理員按〔確認這張〕才算）"
PENDING = "⏳ 還沒生效，要管理員按〔確認這張〕才會用來結算"


@dataclass(frozen=True)
class FxCalc:
    cur1: str                     # 幣別對（cur1 < cur2）
    cur2: str
    rate: Fraction                # 1 cur1 = rate cur2（精確，不捨入）
    cur1_minor: int | None        # 兩邊金額都有才有（才能加權平均）
    cur2_minor: int | None
    paid: str | None              # 客人付出的幣別
    printed: Fraction | None      # 印出匯率換算成 1 cur1 = ? cur2
    warning: str | None
    fee: Decimal | None
    merchant: str | None
    excluded: bool = False        # 合理性沒過或沒有參考值（judge 後才有）
    reason: str | None = None


def pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a < b else (b, a)


def _legal_minor(code: str, d: Decimal) -> int | None:
    """該幣別合法的金額 → minor（×100）；小數位不合法 → None（不捨入）。"""
    minor = d * 100
    if minor != minor.to_integral_value() or minor <= 0:
        return None
    minor = int(minor)
    return minor if minor % cur.unit(code) == 0 else None


def _printed(r: FxReceipt, c1: str, c2: str) -> Fraction | None:
    """印出匯率 → 1 c1 = ? c2。方向：1 from = ? to／1 to = ? from／每 100（舊的三個值照舊對應 MYR、TWD）。"""
    if r.printed_rate is None or r.printed_rate <= 0:
        return None
    rate, d = Fraction(r.printed_rate), r.printed_rate_direction
    frm, to = r.from_currency, r.to_currency
    legacy = {"TWD_per_MYR": ("MYR", "TWD", 1), "MYR_per_TWD": ("TWD", "MYR", 1), "MYR_per_100TWD": ("TWD", "MYR", 100)}
    table = {"to_per_from": (frm, to, 1), "from_per_to": (to, frm, 1),
             "to_per_100from": (frm, to, 100), "from_per_100to": (to, frm, 100), **legacy}
    if d not in table:
        return None
    one, other, per = table[d]            # per 個 one = rate 個 other
    value = rate / per
    if {one, other} != {c1, c2}:
        return None
    return value if one == c1 else 1 / value


def compute(r: FxReceipt) -> FxCalc | str:
    """成功回 FxCalc（還沒判斷合理性，見 judge），否則回給使用者的說明文字。"""
    if not r.is_exchange_receipt:
        return "這張看起來不是換匯收據；請引用換匯／兌換店的收據照片再 @我 匯率"
    codes = [c for c in (r.from_currency, r.to_currency) if c]
    bad = [c for c in codes if not cur.is_supported(c)]
    if bad:
        return f"目前不支援 {'、'.join(bad)}（這張是 {'→'.join(codes)}）"
    legacy = LEGACY_PAIRS.get(r.printed_rate_direction or "")
    if len(codes) < 2 and legacy and set(codes) <= set(legacy):
        # 舊方向值本身就說明了幣別對（MYR、TWD）：缺的那邊補上；兩邊都缺 → 只能用印出匯率（不知道哪個金額是哪邊）
        if codes:
            other = next(c for c in legacy if c != codes[0])
            r = replace(r, from_currency=r.from_currency or other, to_currency=r.to_currency or other)
        else:
            c1, c2 = pair(*legacy)
            if (printed := _printed(r, c1, c2)) is None:
                return "這張收據讀不到兩邊的幣別；請換一張清楚的照片再試"
            return FxCalc(c1, c2, printed, None, None, None, printed, None, r.fee, r.merchant)
        codes = [r.from_currency, r.to_currency]
    if len(codes) < 2:
        return "這張收據讀不到兩邊的幣別；請換一張清楚的照片再試"
    if r.from_currency == r.to_currency:
        return f"這張收據兩邊都是 {r.from_currency}，算不出匯率"
    c1, c2 = pair(r.from_currency, r.to_currency)
    printed = _printed(r, c1, c2)
    if r.from_amount and r.to_amount:
        minors = {}
        for code, amt in ((r.from_currency, r.from_amount), (r.to_currency, r.to_amount)):
            m = _legal_minor(code, amt)
            if m is None:
                rule = "沒有小數" if cur.unit(code) == 100 else "最多 2 位小數"
                return f"這張收據的 {code} {amt} 不是合法的金額（{cur.name(code)}{rule}），不能用；請確認照片或改用管理員「匯率」"
            minors[code] = m
        m1, m2 = minors[c1], minors[c2]
        rate = Fraction(m2, m1)
    elif printed is not None:
        rate, m1, m2 = printed, None, None
    else:
        return "這張收據讀不到兩邊金額或匯率；請換一張清楚的照片再試"
    warning = None
    if m1 is not None and printed is not None and abs(printed - rate) / rate > WARN_DIFF:
        warning = (f"⚠ 收據印的匯率換算是 1 {c1} = {num_text(printed)} {c2}，"
                   f"跟實付金額算出的差超過 2%（多半是手續費）；結算建議用實付算出的匯率")
    return FxCalc(c1, c2, rate, m1, m2, r.from_currency, printed, warning, r.fee, r.merchant)


def judge(c: FxCalc, board: fx_rates.Board | None) -> FxCalc:
    """合理性：兆豐牌價區間（同一對金額不管誰付、當時基準是什麼，結果都一樣）。沒有參考值或超出 → excluded。"""
    for local, usd, per_usd in ((c.cur1, c.cur2, 1 / c.rate), (c.cur2, c.cur1, c.rate)):   # 一律換成 1 USD = ? 當地幣
        if cur.usd_pair(local, usd):
            if cur.usd_ok(local, per_usd):
                return c
            return replace(c, excluded=True, reason=f"匯率看起來不對（通常約 {cur.usd_range_text(local)}），"
                                                    "這張先不列入平均、不影響結算；請確認照片")
    b = fx_rates.band(board, c.cur1, c.cur2)
    if b is None:
        return replace(c, excluded=True, reason="查不到兆豐牌價可以核對，這張先不列入平均、不影響結算")
    lo, hi = b
    if not Fraction(lo) <= c.rate <= Fraction(hi):
        return replace(c, excluded=True,
                       reason=f"跟兆豐牌價差很多（合理約 1 {c.cur1} = {num_text(Fraction(lo))}～{num_text(Fraction(hi))} "
                              f"{c.cur2}），這張先不列入平均、不影響結算；請確認照片")
    return c


def reference(live: fx_rates.Board | None, stored: fx_rates.Board | None, a: str, b: str) -> fx_rates.Board | None:
    """這一對的合理性參考：這次查到的牌價有這一對（兩端同一批，D12）就用它，否則退回已存的牌價。"""
    return live if fx_rates.sides(live, a, b) is not None else stored


def from_row(row) -> FxCalc:
    """資料庫裡已存的一筆（重複送同一張時，回覆照存的那筆）。"""
    rate = Fraction(row["cur2_minor"], row["cur1_minor"])
    reason = "這張當初沒通過合理性檢查（或查不到牌價核對），不列入平均、不影響結算" if row["excluded"] else None
    return FxCalc(row["cur1"], row["cur2"], rate, row["cur1_minor"], row["cur2_minor"], row["paid_code"],
                  None, None, None, row["merchant"], bool(row["excluded"]), reason)


def stored_calc(conn, group_id: str, message_id: str) -> FxCalc | None:
    row = conn.execute("SELECT * FROM fx_quotes WHERE group_id=? AND source_message_id=?",
                       (group_id, message_id)).fetchone()
    return from_row(row) if row is not None else None


def oriented(c1: str, c2: str, rate: Fraction, base: str | None) -> tuple[str, str, Fraction]:
    """顯示方向：含結算幣別 base → 1 另一端 = ? base；否則 1 cur1 = ? cur2。"""
    if base == c1:
        return c2, c1, 1 / rate
    return c1, c2, rate


def unverified_printed(c: FxCalc) -> bool:
    """只有印出匯率（沒有兩邊金額、不存檔）而且沒通過核對 → 不給一鍵按鈕（§5.3.3：不合理的值要管理員明確確認）。"""
    return c.cur1_minor is None and c.excluded


def button_of(c: FxCalc, base: str) -> dict | None:
    """〔設為結算匯率〕按鈕資料（§5.3.3 格式）：只在幣別對含目前 base 時給，方向固定 (另一端, base)。"""
    if base not in (c.cur1, c.cur2) or unverified_printed(c):
        return None
    code = c.cur2 if base == c.cur1 else c.cur1
    value = c.rate if base == c.cur2 else 1 / c.rate
    return rate_button(code, base, value)


def rate_button(code: str, base: str, value: Fraction) -> dict:
    return {"c": code, "b": base, "n": str(value.numerator), "d": str(value.denominator),
            "text": num_text(value)}


def _money(code: str, minor: int) -> str:
    return cur.format_money(code, minor)


def via_usd(a: str, b: str, base: str) -> str | None:
    """幣別對 (USD, X)、X ≠ base、base ≠ USD → X（結算時可經美金換算成 base，FX-01）；否則 None。"""
    if base in (a, b) or "USD" not in (a, b):
        return None
    return b if a == "USD" else a


def bridge_text(x: str, base: str, what: str = "這張") -> str:
    return f"沒有 {x}↔{base} 的收據、管理員也沒設 {x} 匯率時，結算會用{what}經美金換算成 {base}"


def format_calc(c: FxCalc, average: Avg | None, duplicate: bool = False, base: str = "TWD",
                usd_leg: bool = False, pending: bool = False) -> str:
    """usd_leg＝(USD, base) 目前選得到匯率（呼叫端用 choose_rate 判斷）；選不到就不說會經美金換算。
    pending＝成員傳的、等管理員確認（FX-03）：只寫收據內容＋「還沒生效」，不提平均、不提會用來結算。"""
    one, other, value = oriented(c.cur1, c.cur2, c.rate, base)
    if c.cur1_minor is not None:
        got = {c.cur1: c.cur1_minor, c.cur2: c.cur2_minor}
        if c.paid in got:
            recv = c.cur2 if c.paid == c.cur1 else c.cur1
            head = f"付 {_money(c.paid, got[c.paid])} → 收 {_money(recv, got[recv])}"
        else:                                           # 舊資料沒記誰付出：不分方向
            head = f"{_money(c.cur1, c.cur1_minor)} ⇄ {_money(c.cur2, c.cur2_minor)}"
        fee = f"（含手續費 {c.fee}）" if c.fee else "（以實付金額計，含手續費）"
        lines = [f"💱 換匯收據：{head}", f"實際匯率 1 {one} = {num_text(value)} {other}{fee}"]
    else:
        lines = ["💱 換匯收據：沒有讀到兩邊金額，改用收據印的匯率換算",
                 f"1 {one} = {num_text(value)} {other}（不列入加權平均）"]
    if c.merchant:
        lines[0] += f"｜{c.merchant}"
    if duplicate:
        lines.append("（這張之前已經算過，沒有重複列入）")
    if c.warning:
        lines.append(c.warning)
    if pending:
        return "\n".join([*lines, PENDING])
    if c.excluded and c.reason:
        lines.append("⚠ " + c.reason)
    if average and average.n >= 2:
        lines.append(f"目前 {average.n} 張收據加權平均：1 {average.code} = {num_text(average.rate)} {average.base}")
    if base in (c.cur1, c.cur2) and unverified_printed(c):
        lines.append(f"這個印出匯率沒通過核對，不提供按鈕；確定要用請管理員自己打：{rate_cmd(one, value)}"
                     "（會再跟牌價核對）")
    elif base in (c.cur1, c.cur2):
        lines.append(f"要用這個當結算匯率，管理員請按下面的按鈕或打：{rate_cmd(one, value)}")
    elif usd_leg and not c.excluded and c.cur1_minor is not None and (x := via_usd(c.cur1, c.cur2, base)) is not None:
        lines.append(bridge_text(x, base))
    else:
        lines.append(f"這張的幣別對不含結算幣別 {base}，目前結算用不到")
    lines.append(MULTI_HINT)
    return "\n".join(lines)


# ---- 儲存（呼叫端持有交易）----

def rate_column(rate: Fraction) -> str:
    """fx_quotes.rate 欄（參考用；平均與結算一律用兩邊 minor 金額）：有限小數存完整值，除不盡存「分子/分母」。"""
    return exact_text(rate) or f"{rate.numerator}/{rate.denominator}"


def save(conn, group_id: str, message_id: str, c: FxCalc, by_user: str, event_id: str) -> bool:
    """存一筆；同一張圖已存過回 False。沒有兩邊金額的不存。"""
    if c.cur1_minor is None:
        return True
    return conn.execute(
        "INSERT OR IGNORE INTO fx_quotes (group_id, source_message_id, cur1, cur1_minor, cur2, cur2_minor, paid_code, "
        "rate, excluded, merchant, created_by, source_event_id, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (group_id, message_id, c.cur1, c.cur1_minor, c.cur2, c.cur2_minor,
         c.paid if c.paid in (c.cur1, c.cur2) else None, rate_column(c.rate), int(c.excluded), c.merchant,
         by_user, event_id, utc_iso()),
    ).rowcount == 1


def to_pending(c: FxCalc, message_id: str, by_user: str) -> dict:
    """成員傳的收據等管理員確認（FX-03）：放進那個事件 result_json 的 fx_pending，確認時才寫 fx_quotes。"""
    return {"message_id": message_id, "cur1": c.cur1, "cur1_minor": c.cur1_minor, "cur2": c.cur2,
            "cur2_minor": c.cur2_minor, "paid": c.paid, "merchant": c.merchant, "by": by_user,
            "warning": c.warning, "fee": str(c.fee) if c.fee is not None else None}


def from_pending(p) -> tuple[FxCalc, str, str] | None:
    """to_pending 的內容 → (收據, 圖片訊息編號, 原本傳的人)；沒有或格式不對 → None。"""
    if not isinstance(p, dict):
        return None
    c1, c2, m1, m2 = p.get("cur1"), p.get("cur2"), p.get("cur1_minor"), p.get("cur2_minor")
    mid, by, merchant = p.get("message_id"), p.get("by"), p.get("merchant")
    if not (isinstance(c1, str) and isinstance(c2, str) and cur.is_supported(c1) and cur.is_supported(c2) and c1 < c2
            and type(m1) is int and type(m2) is int and m1 > 0 and m2 > 0
            and isinstance(mid, str) and mid and isinstance(by, str) and isinstance(merchant, str | None)
            and all(isinstance(p.get(k), str | None) for k in ("paid", "warning", "fee"))):
        return None
    try:
        fee = Decimal(p["fee"]) if p.get("fee") else None
    except InvalidOperation:
        return None
    return FxCalc(c1, c2, Fraction(m2, m1), m1, m2, p.get("paid"), None, p.get("warning"), fee, merchant), mid, by


def drop_pending(conn, group_id: str, message_id: str) -> None:
    """刪掉一張收據時，同一張照片還留著的〔確認這張〕一起失效（不然按舊按鈕會把刪掉的加回來）。"""
    conn.execute("UPDATE event_jobs SET result_json=json_remove(result_json, '$.fx_pending') WHERE group_id=? "
                 "AND CASE WHEN json_valid(result_json) THEN json_extract(result_json, '$.fx_pending.message_id') END=?",
                 (group_id, message_id))


def quotes(conn, group_id: str) -> list:
    return conn.execute("SELECT * FROM fx_quotes WHERE group_id=? ORDER BY quote_id", (group_id,)).fetchall()


@dataclass(frozen=True)
class Avg:
    code: str                     # 外幣
    base: str                     # 結算目標
    n: int                        # 張數
    code_minor: int               # Σ 外幣 minor
    base_minor: int               # Σ 結算幣別 minor

    @property
    def rate(self) -> Fraction:
        """1 code = ? base（Σ base ÷ Σ code，不捨入）。"""
        return Fraction(self.base_minor, self.code_minor)


def average(conn, group_id: str, code: str = "MYR", base: str = "TWD") -> Avg | None:
    """(code, base) 這一對的加權平均；只算 excluded = 0、幣別對正好相符的（D10）。"""
    if code == base:
        return None
    c1, c2 = pair(code, base)
    row = conn.execute("SELECT COUNT(*) n, SUM(cur1_minor) a, SUM(cur2_minor) b FROM fx_quotes "
                       "WHERE group_id=? AND cur1=? AND cur2=? AND excluded=0", (group_id, c1, c2)).fetchone()
    if not row["n"]:
        return None
    code_minor, base_minor = (row["a"], row["b"]) if code == c1 else (row["b"], row["a"])
    return Avg(code, base, row["n"], code_minor, base_minor)


def _pairs(conn, group_id: str) -> list[tuple[str, str]]:
    return [(r["cur1"], r["cur2"]) for r in conn.execute(
        "SELECT DISTINCT cur1, cur2 FROM fx_quotes WHERE group_id=? ORDER BY cur1, cur2", (group_id,))]


def averages(conn, group_id: str, base: str) -> list[Avg]:
    """每個幣別對一個平均（含 base 的對以 (另一端, base) 表示；其他照 (cur1, cur2)）。"""
    out = []
    for c1, c2 in _pairs(conn, group_id):
        code, b = (c2, c1) if base == c1 else (c1, c2)
        if avg := average(conn, group_id, code, b):
            out.append(avg)
    return out


def list_text(conn, group_id: str, base: str = "TWD") -> str:
    rows = quotes(conn, group_id)
    if not rows:
        return NONE_YET
    lines = ["💱 換匯收據清單"]
    for r in rows:
        one, other, value = oriented(r["cur1"], r["cur2"], Fraction(r["cur2_minor"], r["cur1_minor"]), base)
        amounts = {r["cur1"]: r["cur1_minor"], r["cur2"]: r["cur2_minor"]}
        lines.append(f"{r['quote_id']}. {_money(other, amounts[other])} ↔ {_money(one, amounts[one])}"
                     f"｜1 {one} = {num_text(value)} {other}" + (f"｜{r['merchant']}" if r["merchant"] else "")
                     + ("｜不列入平均" if r["excluded"] else ""))
    for avg in averages(conn, group_id, base):
        lines.append(f"加權平均（{avg.n} 張）：1 {avg.code} = {num_text(avg.rate)} {avg.base}")
    lines.append("刪掉某張：匯率 刪 2")
    return "\n".join(lines)


def average_text(conn, group_id: str, base: str = "TWD", usd_leg: bool = False) -> str:
    avgs = averages(conn, group_id, base)
    total = conn.execute("SELECT COUNT(*) FROM fx_quotes WHERE group_id=?", (group_id,)).fetchone()[0]
    if not avgs:
        if total:
            return f"💱 換匯收據有 {total} 張，但都沒通過合理性檢查（或查不到牌價核對），不用於結算（@我 匯率 清單 可查）"
        return NONE_YET
    lines = []
    for avg in avgs:
        lines += [f"💱 換匯收據加權平均（{avg.n} 張）",
                  f"合計 {_money(avg.base, avg.base_minor)} ↔ {_money(avg.code, avg.code_minor)}",
                  f"1 {avg.code} = {num_text(avg.rate)} {avg.base}"]
        if avg.base == base:
            lines.append(f"要用這個當結算匯率，管理員請打：{rate_cmd(avg.code, avg.rate)}")
        elif usd_leg and (x := via_usd(avg.code, avg.base, base)) is not None:
            lines.append(bridge_text(x, base, "這一對"))
        else:
            lines.append(f"這一對不含結算幣別 {base}，結算成 {base} 用不到")
    if excluded := total - sum(a.n for a in avgs):
        lines.append(f"（另有 {excluded} 張沒通過合理性檢查，不列入平均）")
    if any(a.base == base for a in avgs):
        lines.append(f"（沒設定結算匯率時，結算成 {base} 也會先用這個平均）")
    return "\n".join(lines)
