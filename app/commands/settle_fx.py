"""結算、匯率（M4；多幣別規格 §5.3、§5.4）。

結算目標（target）：None＝照群組設定；"original"＝原幣分開；幣別碼＝一次性合併成這個幣別（取代舊的 twd: bool|None）。
選匯率（§5.3.4）：每個需要換算的幣別各自查 (code, T)：管理員 → 換匯收據平均（excluded=0）→ 經美金換算（換匯收據
(code, USD) × (USD, T)，FX-01；沒有兆豐牌價的幣別
先看管理員設定的「1 USD = 83 INR」）→ 兆豐（這次查到的 → 最近一次存的；交叉兩端同一批）。任何一個選不到 → 整份退回原幣分開＋提示缺哪些（不給部分合併的假總額）。
"""

from __future__ import annotations

import dataclasses
import json
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from .. import currency as cur
from .. import entries, fx_rates, joint, ledger, liff, remit, virtual
from ..config import Settings
from ..group_conf import SETTLE_CURRENCIES, SETTLE_DEFAULT
from ..context import Ctx, Reply

from .common import _is_admin, _sender_ok

SETTLE_TWD = {"台幣", "臺幣", "TWD", "twd"}
SETTLE_ORIG = {"原幣", "原幣別", "分開"}
SETTLE_DETAIL = {"明細", "推演", "過程", "怎麼算"}
FX_TZ = "Asia/Taipei"           # 兆豐牌價、查詢時間用台北時間
LOW_PRECISION = ("IDR", "VND")   # D8：兆豐牌價只有 4 位小數，誤差大
TOO_BIG = "匯率（{codes}）換算後金額過大，請確認匯率；下面先用原幣分開結算"
NO_FX_NOTE = ("{name}結算需要匯率（缺 {codes}）：管理員 @我 匯率 {code} 數字（1 {code} = ? {base}），"
              "或引用換匯收據照片 @我 匯率；下面先用原幣分開結算")
NO_FX_CARD = "⚠ {name}結算缺 {codes} 匯率（管理員 @我 匯率 {code} 數字），先用原幣分開"   # 卡片灰字／altText 短版
# 這次指定的結算幣別 T ≠ 群組的 B：「匯率 X 數字」會存成 (X, B)，這次用不到 → 不給這個指令（§5.3.2）
NO_FX_NOTE_OTHER = ("{name}結算需要匯率（缺 {codes}）：要固定匯率請先把群組結算幣別改成 {base} 再請管理員設定，"
                    "或引用換匯收據照片 @我 匯率；下面先用原幣分開結算")
NO_FX_CARD_OTHER = "⚠ {name}結算缺 {codes} 匯率（先把結算幣別改成 {base} 再設），先用原幣分開"
# 沒有兆豐牌價的幣別（印度盧比等）缺「美金↔當地幣」那一段：任何成員都能提，管理員確認後生效
NO_USD_NOTE = ("{code} 還沒有匯率，結算會換不成 {base}。請{where}引用美金換{name}的換匯收據 @我 匯率，"
               "或打：@我 匯率 1 USD = {example} {typed}（管理員確認後生效）")
# 網頁帳本的提示（人不在聊天室，寫明「在群組」）；前面可能還有 NO_USD_NOTE 的句子，結尾 NO_FX_WEB_END 自己一行
NO_FX_WEB = ("結算成 {base} 需要匯率（缺 {codes}）：管理員在群組 @我 匯率 {code} 數字（1 {code} = ? {base}），"
             "或引用換匯收據照片 @我 匯率。")
NO_FX_WEB_END = "下面先用原幣分開結算。"
FIX_OTHER = "要固定請先把群組結算幣別改成 {base}，再請管理員設定匯率"


# ---- 結算目標 ----

def settle_words(words) -> tuple[str | None, bool] | None:
    """「結算」後面的字 → (target, detail)；有不認得的字、或寫了兩種目標 → None（不是結算指令）。
    幣別寫法讀幣別表（「台幣」「日圓」「JPY」…）；「原幣／分開」→ original。"""
    target, detail = None, False
    for w in words:
        if w in SETTLE_DETAIL:
            detail = True
            continue
        t = "original" if w in SETTLE_ORIG else cur.from_alias(w)
        if t is None or (target is not None and t != target):
            return None
        target = t
    return target, detail


def settle_prefix(text: str) -> str:
    """「原幣結算」「台幣結算」「日圓結算」「JPY結算」→「結算 原幣」…；其他照原樣。"""
    m = re.fullmatch(r"(\S+?)\s*結算(\s+.*)?", text)
    if m and (m[1] in SETTLE_ORIG or cur.from_alias(m[1])):
        return f"結算 {m[1]}{m[2] or ''}"
    return text


def base_currency(settings: Settings) -> str:
    """B：設定匯率時存成哪一對（§5.3.2）。結算幣別是幣別碼 → 它；原幣分開（或不能當結算幣別的值）→ TWD。"""
    v = settings.settle_currency
    return v if cur.can_settle(v) else "TWD"


def target_code(settings: Settings, target=None) -> str | None:
    """這次結算的目標 T：幣別碼＝合併成它；None＝原幣分開。target=None、或指定了不能當結算幣別的（「結算 盧比」）→ 照群組設定。
    相容：True＝台幣、False＝原幣（舊的 twd 參數）。"""
    if target is True:
        return "TWD"
    if target is False or target == "original":
        return None
    if target is None or cur.no_mega(target):
        v = settings.settle_currency
        if v == "original":
            return None
        return v if cur.can_settle(v) else "TWD"
    return target if cur.is_supported(target) else None


def foreign_codes(exps, base: str) -> list[str]:
    """已確認的帳裡 ≠ base 的幣別（要換算的）。"""
    return sorted({e.currency for e in exps if not e.needs_review and e.currency != base})


def lead_of(settings: Settings) -> tuple[str, ...]:
    """原幣分開的排序（§5.4）：群組預設幣別先、其次群組設定的結算幣別（original 時沒有第二順位），其他依代碼。"""
    v = settings.settle_currency
    return (settings.default_currency, v) if cur.is_supported(v) else (settings.default_currency,)


# ---- 匯率來源 ----

def _fetched_local(fetched_at: str | None) -> str:
    from zoneinfo import ZoneInfo

    from ..db import parse_iso
    try:
        return parse_iso(fetched_at).astimezone(ZoneInfo(FX_TZ)).strftime("%m-%d %H:%M") if fetched_at else ""
    except ValueError:
        return ""


def _dec(d: Decimal) -> str:
    return format(d.normalize(), "f")


def _rate_text(code: str, base: str, value: Fraction, text) -> str:
    """「1 code = ? base」；沒有兆豐牌價的幣別對美金習慣寫成「1 USD = 83 INR」。"""
    if cur.usd_pair(code, base):
        return f"1 {base} = {text(1 / value)} {code}"
    return f"1 {code} = {text(value)} {base}"


def admin_source(code: str, base: str, pair: tuple[str, str]):
    """管理員設定（照他輸入的方向顯示）。"""
    from ..settle import RateSource, num_text
    num, den = Decimal(pair[0]), Decimal(pair[1])
    if den == 1:
        shown = f"1 {code} = {pair[0]} {base}"
    elif num == 1:
        shown = f"1 {base} = {pair[1]} {code}"
    else:
        shown = _rate_text(code, base, Fraction(num) / Fraction(den), num_text)
    return RateSource(num, den, f"匯率 {shown}（管理員設定）", kind="admin", code=code, base=base)


def receipts_source(avg, fixable: bool = True):
    """fixable=False：這次的結算幣別不是群組的 B，「匯率 X 數字」會存錯對 → 改提示先改結算幣別。"""
    from ..settle import RateSource, num_text, rate_cmd
    text = num_text(avg.rate)
    note = f"要固定用這個匯率，請管理員打：{rate_cmd(avg.code, avg.rate)}" if fixable else \
        FIX_OTHER.format(base=avg.base)
    return RateSource(Decimal(avg.base_minor), Decimal(avg.code_minor),
                      f"換匯收據加權平均（{avg.n} 張）1 {avg.code} = {text} {avg.base}",
                      note, kind="receipts", code=avg.code, base=avg.base)


def live_source(board: fx_rates.Board | None, code: str, base: str, fixable: bool = True):
    """兆豐現鈔賣出：對 TWD＝賣出價原樣；其他基準＝sell(code)／sell(base) 交叉（兩端同一批，D12）。"""
    from ..settle import RateSource, num_text, rate_cmd
    s = fx_rates.sides(board, code, base)
    if s is None:
        return None
    (_, sell_a), (_, sell_b) = s
    q = board[code] if code != "TWD" else board[base]
    when = _fetched_local(q.fetched_at)
    stamp = f"{q.quote.quoted_at} 牌價，{when} 查"
    value = Fraction(sell_a) / Fraction(sell_b)
    if base == "TWD":
        label = f"兆豐現鈔賣出 1 {code} = {_dec(sell_a)} TWD（{stamp}）"
    else:
        ends = " ÷ ".join(f"{c} {_dec(v)}" if c != "TWD" else "1" for c, v in ((code, sell_a), (base, sell_b)))
        label = f"兆豐現鈔賣出交叉 1 {code} = {num_text(value)} {base}（{ends}，{stamp}）"
    note = f"牌價每天變，要固定請管理員打：{rate_cmd(code, value)}" if fixable else \
        "牌價每天變；" + FIX_OTHER.format(base=base)
    low = [c for c in (code, base) if c in LOW_PRECISION]
    if low:
        note += f"\n⚠ {'、'.join(low)} 牌價精度低，建議管理員設定匯率或用換匯收據"
    return RateSource(sell_a, sell_b, label, note, kind="live", code=code, base=base)


def live_rate_source(quote, fetched_at: str | None = None):
    """相容：單一兆豐牌價（對 TWD）。"""
    from ..db import utc_iso
    board = {quote.code: fx_rates.StoredQuote(quote, fetched_at or utc_iso(), "live")}
    return live_source(board, quote.code, "TWD")


def local_leg(conn, group_id: str, code: str):
    """經美金換算的第一段 (code, USD) → RateSource 或 None：沒有兆豐牌價的幣別先看管理員設定的 (code, USD)，再看換匯收據平均；
    有牌價的幣別只看收據（D4）。label 是寫進 usd_source 括號裡的那段。"""
    from .. import fx_receipt as fr
    from ..settle import RateSource, num_text
    if cur.no_mega(code) and (pair := ledger.get_rate_pair(conn, group_id, code, "USD")) is not None:
        src = admin_source(code, "USD", pair)
        return dataclasses.replace(src, label=src.label.removeprefix("匯率 "))
    if (avg := fr.average(conn, group_id, code, "USD")) is None:
        return None
    return RateSource(Decimal(avg.base_minor), Decimal(avg.code_minor),
                      f"換匯收據 {avg.n} 張 1 {code} = {num_text(avg.rate)} USD", kind="receipts", code=code, base="USD")


def usd_source(leg1, leg2, fixable: bool = True):
    """經美金換算（FX-01）：leg1＝(code, USD) 的 RateSource（local_leg）；leg2＝(USD, base) 照現有選法選到的 RateSource。
    兩段用分數精確相乘，num／den 存乘積的分子分母（Decimal(int) 不捨入），換算時才一次捨入。"""
    from ..settle import RateSource, num_text, rate_cmd
    code, base = leg1.code, leg2.base
    value = leg1.fraction * leg2.fraction
    # 美金段一律寫成「1 USD = ? base」（乘號後面的方向要跟實際相乘的一致）；管理員可能是反向輸入的，改寫方向、留來源
    usd = (f"1 USD = {num_text(leg2.fraction)} {base}（管理員設定）" if leg2.kind == "admin" else leg2.label)
    label = (f"經美金換算 1 {code} = {num_text(value)} {base}"
             f"（{leg1.label} × {usd}）")
    note = f"要固定用這個匯率，請管理員打：{rate_cmd(code, value)}" if fixable else FIX_OTHER.format(base=base)
    if leg2.kind == "live" and base in LOW_PRECISION:
        note += f"\n⚠ {base} 牌價精度低，建議管理員設定匯率或用換匯收據"
    return RateSource(Decimal(value.numerator), Decimal(value.denominator), label, note,
                      kind="usd", code=code, base=base)


def choose_rate(conn, group_id: str, code: str = "MYR", base: str = "TWD", live: fx_rates.Board | None = None,
                stored: fx_rates.Board | None = None, group_base: str | None = None):
    """(code, base) 的匯率：管理員 → 換匯收據平均（excluded=0）→ 經美金換算 → 兆豐（這次查到的 live → 最近一次存的）。
    經美金換算（FX-01）：code、base 都不是 USD，有第一段 (code, USD)（local_leg），而且 (USD, base) 照這裡的順序選得到
    （管理員 → 收據 → 兆豐，不再經美金）→ 兩段相乘；選不到美金那段 → 往下走兆豐 (code, base)。
    都沒有回 None。不寫入任何東西。group_base＝群組的 B；≠ base 時提示不給「匯率 X 數字」（會存成 (X, B)）。"""
    from .. import fx_receipt as fr
    fixable = group_base is None or group_base == base
    if (pair := ledger.get_rate_pair(conn, group_id, code, base)) is not None:
        return admin_source(code, base, pair)
    if (avg := fr.average(conn, group_id, code, base)) is not None:
        return receipts_source(avg, fixable)
    if code != "USD" and base != "USD" and (leg1 := local_leg(conn, group_id, code)) is not None:
        if stored is None:
            stored = fx_rates.stored_board(conn)
        if (leg2 := choose_rate(conn, group_id, "USD", base, live, stored, group_base)) is not None:
            return usd_source(leg1, leg2, fixable)
    if live and (src := live_source(live, code, base, fixable)) is not None:
        return src
    return live_source(fx_rates.stored_board(conn) if stored is None else stored, code, base, fixable)


def choose_rates(conn, group_id: str, codes, base: str, live: fx_rates.Board | None = None,
                 group_base: str | None = None):
    """{code: RateSource}, [選不到的幣別]。"""
    stored = fx_rates.stored_board(conn)
    found, missing = {}, []
    for code in codes:
        src = choose_rate(conn, group_id, code, base, live, stored, group_base)
        if src is None:
            missing.append(code)
        else:
            found[code] = src
    return found, missing


def needs_live(conn, settings: Settings, group_id: str, target=None) -> bool:
    """要不要連網查兆豐（§5.3.4）：有要換算的幣別，而且其中至少一個沒有管理員 (code, T)、也沒有可用的收據 (code, T)。"""
    from .. import fx_receipt as fr
    base = target_code(settings, target)
    if base is None:
        return False
    for code in foreign_codes(ledger.settle_expenses(conn, group_id), base):
        if ledger.get_rate_pair(conn, group_id, code, base) is None and fr.average(conn, group_id, code, base) is None:
            return True
    return False


def no_usd_text(code: str, base: str, where: str = "") -> str:
    c = cur.get(code)
    return NO_USD_NOTE.format(code=code, base=base, name=c.name, example=c.usd_example, typed=cur.typed(code),
                              where=where)


def no_usd_note(conn, settings: Settings, group_id: str, code: str) -> str | None:
    """記帳卡的提醒：code 沒有兆豐牌價，而且還沒有「美金↔當地幣」、也沒有管理員直接設的 (code, T) → 教怎麼設；
    群組設定原幣分開 → None。只缺美金的牌價不算（結算時會現查）。"""
    base = target_code(settings)
    if base is None or not cur.no_mega(code) or ledger.get_rate_pair(conn, group_id, code, base) is not None \
            or local_leg(conn, group_id, code) is not None:
        return None
    return no_usd_text(code, base)


def split_missing(conn, group_id: str, missing: list[str]) -> tuple[list[str], list[str]]:
    """選不到匯率的幣別 → (其他缺的, 缺「美金↔當地幣」的)。沒有兆豐牌價的幣別已經有第一段 → 實際缺的是 USD。"""
    no_usd = [c for c in missing if cur.no_mega(c) and local_leg(conn, group_id, c) is None]
    rest = ["USD" if cur.no_mega(c) else c for c in missing if c not in no_usd]
    return list(dict.fromkeys(rest)), no_usd


def no_fx_note(base: str, missing: list[str], short: bool = False, group_base: str | None = None,
               no_usd: list[str] | tuple = ()) -> str:
    """base＝這次要合併成的 T；group_base＝群組的 B（設匯率存的對）。T ≠ B → 不給「匯率 X 數字」。
    no_usd＝缺「美金↔當地幣」的幣別（split_missing），各自一句。"""
    if no_usd:
        lines = [("⚠ " if short else "") + no_usd_text(c, base) for c in no_usd]
        if missing:
            return "\n".join([*lines, no_fx_note(base, missing, short, group_base)])
        return "\n".join(lines) + ("；先用原幣分開" if short else "；下面先用原幣分開結算")
    if group_base is not None and group_base != base:
        tpl = NO_FX_CARD_OTHER if short else NO_FX_NOTE_OTHER
    else:
        tpl = NO_FX_CARD if short else NO_FX_NOTE
    return tpl.format(name=cur.name(base), codes="、".join(missing), code=missing[0], base=base)


def web_fx_hint(conn, group_id: str, base: str, missing: list[str]) -> str:
    """網頁帳本缺匯率的提示：缺「美金↔當地幣」的幣別各一句、其他缺的合成一句、最後一句結尾，每句一行。"""
    rest, no_usd = split_missing(conn, group_id, missing)
    lines = [no_usd_text(c, base, where="在群組") + "。" for c in no_usd]
    if rest:
        lines.append(NO_FX_WEB.format(base=base, codes="、".join(rest), code=rest[0]))
    return "\n".join([*lines, NO_FX_WEB_END])


def settle_rates(conn, settings: Settings, group_id: str, exps, target=None, live=None):
    """(rates, base, missing)：base=None → 原幣分開。要合併但有幣別選不到匯率 → (None, None, [缺的幣別])。"""
    base = target_code(settings, target)
    if base is None:
        return None, None, []
    rates, missing = choose_rates(conn, group_id, foreign_codes(exps, base), base, live, base_currency(settings))
    if missing:
        return None, None, missing
    return rates, base, []


def settle_rate(conn, settings: Settings, group_id: str, exps, target=None, live=None):
    """個人收付用（§5.4：target＝群組設定）→ (rates, base, note)。"""
    rates, base, missing = settle_rates(conn, settings, group_id, exps, target, live)
    want = target_code(settings, target)
    if not missing:
        return rates, base, None
    rest, no_usd = split_missing(conn, group_id, missing)
    return rates, base, no_fx_note(want, rest, group_base=base_currency(settings), no_usd=no_usd)


def compute(conn, settings: Settings, group_id: str, exps, target=None, live=None):
    """結算、個人收付、登記還款，以及判斷「還有沒有錢要收付」的地方（結束這趟、停用提醒、成員卡、明細餘額行、
    還款卡選人）共用：→ (derivs, pending, rates, base, note, short_note, fx_missing)。
    要合併但缺匯率或換算後超過 2^53 → 退回原幣分開＋提示。
    settings 要套過這個群組的設定（結算幣別）。只讀 DB、不連網：live＝呼叫端在交易外先查好的牌價，沒給就用存下來的。"""
    from .. import settle as st
    want = target_code(settings, target)
    units = joint.units(conn, group_id)               # 一起結算（joint-settlement §5.2）：只影響轉帳，不影響個人淨額
    rates, base, missing = settle_rates(conn, settings, group_id, exps, target, live)
    lead = lead_of(settings)
    if base is not None:
        derivs, pending = st.derive(exps, rates, base, lead, units)
        if not st.unsafe(derivs):
            return derivs, pending, rates, base, None, None, []
        codes = "、".join(rates) or base
        note = TOO_BIG.format(codes=codes)
        derivs, pending = st.derive(exps, lead=lead, units=units)
        return derivs, pending, None, None, note, "⚠ " + note.split("；")[0], []
    derivs, pending = st.derive(exps, lead=lead, units=units)
    if missing:
        gb = base_currency(settings)
        rest, no_usd = split_missing(conn, group_id, missing)
        return (derivs, pending, None, None, no_fx_note(want, rest, group_base=gb, no_usd=no_usd),
                no_fx_note(want, rest, True, gb, no_usd), missing)
    return derivs, pending, None, None, None, None, []


# ---- 結算指令 ----

def current_settings(conn, settings: Settings, group_id: str) -> Settings:
    """settings 換上 DB 裡現在的群組結算幣別（同 group_conf.load 的驗證；沒有列＝預設）。"""
    row = conn.execute("SELECT settle_currency FROM group_settings WHERE group_id=?", (group_id,)).fetchone()
    v = row["settle_currency"] if row is not None else SETTLE_DEFAULT
    v = v if v in SETTLE_CURRENCIES else SETTLE_DEFAULT
    return settings if v == settings.settle_currency else dataclasses.replace(settings, settle_currency=v)


def compact_size(conn, settings: Settings, ctx: Ctx, base: str | None, rates=None, exps=None) -> int | None:
    """人多的群組精簡卡（flex.COMPACT_FROM）只在網頁帳本真的看得到同樣內容時才用 → 群組人數；否則 None（完整卡）：
    ① 問的人要能開網頁帳本（已登記、啟用的成員；不是成員的管理員開不了，SPEC §13.3）；
    ② 這次結算的幣別網頁上有：原幣分開（網頁一定有），或合併成網頁那份合併結算的幣別（群組設定，原幣設定時＝TWD）。
       一次性的「結算 JPY」而群組設定是 TWD → 網頁沒有 JPY 合併 → 完整卡；
    ③ 合併時網頁要算得出同一份：網頁不連網，只用存下來的匯率（settle_rates，live=None，跟 ledger_web.build 同一條）；
       選到的匯率跟這次聊天室用的不同（例如剛查到的牌價沒存成功）或缺匯率 → 完整卡。
    ②③ 的群組結算幣別在這個交易裡重讀（current_settings）：合併結算在背景查牌價期間管理員可能改了設定，
    事件開始時的 settings 已經不是網頁會用的那份。"""
    from .. import ledger_web
    if not ctx.user_id or ledger_web.viewer(conn, ctx.group_id, ctx.user_id) is None:
        return None
    if base is not None:
        settings = current_settings(conn, settings, ctx.group_id)
        if base != (target_code(settings) or "TWD"):
            return None
        if exps is None:
            exps = ledger.settle_expenses(conn, ctx.group_id)
        web_rates, web_base, _ = settle_rates(conn, settings, ctx.group_id, exps, base)
        if web_base != base or (web_rates or {}) != (rates or {}):
            return None
    return ledger.active_count(conn, ctx.group_id)


def unfixed(rates) -> list[str]:
    """合併結算用到、但不是管理員設的匯率（幣別）：結算卡給〔固定 X 匯率〕、登記還款前要先固定（joint-settlement §5.5）
    都看這裡。rates＝compute 回的；原幣分開、沒有要換算的幣別 → []。"""
    return [r.code for r in (rates or {}).values() if r.kind != "admin"]


def fix_buttons(rates, base: str | None, group_base: str) -> list[dict]:
    """結算卡的〔固定 X 匯率 …〕（FX-02）：合併結算、這次的 T＝群組的 B（「匯率 X 數字」存的就是 (X, B)），
    每個不是管理員設的匯率一顆，值＝這次結算實際用的 fraction（精確，不捨入）；最多 flex.FX_FIX_MAX 顆，照 rates 順序。
    按下去走 set_fx_button → store_rate（權限、合理性核對都照舊）。"""
    from .. import flex
    from ..settle import num_text
    if not rates or base is None or base != group_base:
        return []
    return [flex.fx_fix_button(r.code, r.base, num_text(r.fraction), _data(r.code, r.base, r.fraction))
            for r in (rates[c] for c in unfixed(rates)) if _postable(r.fraction)][:flex.FX_FIX_MAX]


def _postable(value: Fraction) -> bool:
    """按鈕收得回來：worker.events.parse_postback 的 fx_set 只收 n、d 各 1～30 位數（經美金換算的分數可能很長）。"""
    return len(str(value.numerator)) <= 30 and len(str(value.denominator)) <= 30


def settle(conn, settings: Settings, ctx: Ctx, target=None, detail: bool = False, live=None, twd=None) -> Reply:
    """target：None＝照群組設定、"original"＝原幣分開、幣別碼＝合併成它（twd 是舊參數）。
    要合併但有幣別選不到匯率 → 原幣分開結算＋提示怎麼設匯率（不給假總額，SPEC §10.2）。"""
    if target is None and twd is not None:
        target = twd
    refused = None
    if cur.no_mega(target):
        refused, target = cur.NO_SETTLE.format(code=target) + "，這次照群組設定結算", None
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    from .. import flex
    from .. import settle as st
    exps = ledger.settle_expenses(conn, ctx.group_id)
    derivs, pending, rates, base, note, short, missing = compute(conn, settings, ctx.group_id, exps, target, live)
    if refused:
        short = "⚠ " + refused + (f"\n{short}" if short else "")
    names = ledger.all_names(conn, ctx.group_id)
    units = joint.units(conn, ctx.group_id)
    who = joint.labels(conn, ctx.group_id, units)     # 轉帳行：「阿明＋小美 → 阿傑 900」「奶奶（阿明負責）→ 阿傑 300」
    result = {"command": "settle_detail" if detail else "settle",
              "currency": base or "original", "pending": pending}
    if rates:
        result["rates"] = {c: r.label for c, r in rates.items()}
        if len(rates) == 1:
            (r,) = rates.values()
            result["rate"], result["rate_source"] = str(r.rate), r.label
    if missing:
        result["fx_missing"] = missing
    elif note:
        result["fx_unsafe"] = True
    explicit = target if isinstance(target, str) else None
    url = liff.ledger_url(settings, ctx.group_id)
    # 〔匯款帳號・登記還款〕：網頁一律照群組設定算，這次指定了別種算法（例「原幣結算」）金額會對不上 → 不給
    # （群組設定在交易裡重讀：背景查牌價期間管理員可能剛改掉）
    same = target_code(settings, target) == target_code(current_settings(conn, settings, ctx.group_id))
    repay_url = liff.repay_url(settings, ctx.group_id) if same else None
    # 有收款方連一個可顯示的收款帳號都沒有 → 按鈕上方加一行小字（remittance-info §5.2；跟還款網頁同一個判斷）
    remit_hint = repay_url is not None and remit.any_missing(
        conn, ctx.group_id, {joint.unit_ids(units, b) for d in derivs for _, b, _ in d.transfers})
    report_url = liff.report_url(settings, ctx.group_id)                  # 〔⬇️ 下載報告〕（settlement-report §5.6）
    size = compact_size(conn, settings, ctx, base, rates, exps)          # ≥ flex.COMPACT_FROM＋有網頁帳本 → 精簡卡
    fx_buttons = fix_buttons(rates, base, base_currency(settings))       # 〔固定 X 匯率〕（FX-02）
    if detail:
        short_who = joint.with_units(names, units, names)              # 明細的轉帳行不寫負責人，只換單位名稱
        blocks = st.format_derivation(derivs, pending, names, rates, who=short_who)
        msg = flex.detail_message(derivs, pending, names, ledger.descriptions(conn, ctx.group_id), rates,
                                  note=short, ledger_url=url, group_size=size, report_url=report_url,
                                  fx_buttons=fx_buttons, who=short_who) \
            if settings.settle_flex else None
    else:
        reports = st.reports_of(derivs)
        blocks = st.report_blocks(reports, pending, names, rates, st.pending_amounts(exps), who=who)
        # 跟 report_blocks 同一個判斷：一起結算的人互欠、對外不用轉帳時照樣出卡（每人淨額＋「已結清」）；
        # 台幣只剩幾角 → 不出卡，回「大家都結清了」
        has_balance = any(not st.settled(d) for d in derivs)
        msg = flex.settle_message(derivs, pending, names, rates, ledger_url=url, note=short, target=explicit,
                                  group_size=size, report_url=report_url, who=who, fx_buttons=fx_buttons,
                                  repay_url=repay_url, remit_hint=remit_hint) \
            if settings.settle_flex and has_balance else None
    if note:
        blocks.insert(0, "⚠ " + note)
    if refused:
        blocks.insert(0, "⚠ " + refused)
    result["flex"] = msg is not None          # None＝超過限制或關閉 → 純文字
    messages = [msg] if msg else None
    if msg and not detail and settings.settle_mentions:
        if mention := transfer_mentions(conn, ctx.group_id, derivs, names, units):
            messages.append(mention)
            result["mentions"] = True
    quick = flex.nav_quick() if detail else \
        flex.settle_quick(liff.form_url(settings, ctx.group_id), base is not None, base_currency(settings))
    from .. import purge
    from .member_card import with_unowned            # 有沒人負責的家人朋友 → 多一張「我來負責」小卡（§5.7）
    return with_unowned(conn, settings, ctx, purge.with_reminder(
        conn, settings, ctx.group_id, Reply(blocks, result, messages=messages, quick=quick)))


MAX_MENTION_LINES = 6
_USER_ID = re.compile(r"U[0-9A-Za-z_]{1,64}")


class Mentions:
    """組 textV2：文字裡的 {mN} 是 mention（會通知對方）。只 @ 目前啟用、有 LINE userId 的真人；其他人、超過上限
    （一則 20 個）的人寫名字。plain／tag 的結果可以直接放進文字，其他自己寫的文字不能有大括號。"""

    def __init__(self, conn, group_id: str, names: dict[int, str]):
        self.names = names
        self.rows = {r["member_id"]: r for r in conn.execute("SELECT * FROM members WHERE group_id=?", (group_id,))}
        self.subs: dict[str, dict] = {}

    def plain(self, mid: int) -> str:
        return self.names.get(mid, "?").replace("{", "{{").replace("}", "}}")

    def tag(self, mid: int) -> str | None:
        r = self.rows.get(mid)
        key = f"m{mid}"
        if r is None or not r["active"] or not virtual.is_line(r) or not _USER_ID.fullmatch(r["line_user_id"] or ""):
            return None
        if key not in self.subs and len(self.subs) >= 20:
            return None
        self.subs[key] = {"type": "mention", "mentionee": {"type": "user", "userId": r["line_user_id"]}}
        return "{" + key + "}"

    def unit(self, ids) -> str:
        """一起結算的一群人：每位啟用中的真人都 @，其他人（停用的、代加入的）照單位名稱的規則寫名字；
        超過 joint.NAMES_MAX 人 →「@阿明＋@小美等 4 人」。"""
        tags = [t for m in ids if (t := self.tag(m)) is not None]
        rest = [self.plain(m) for m in ids if f"m{m}" not in self.subs]
        if len(ids) <= joint.NAMES_MAX or not rest:
            return "＋".join([*tags, *rest])
        shown = [*tags, *rest][:max(2, len(tags))]
        return "＋".join(shown) + f"等 {len(ids)} 人"

    def message(self, text: str) -> dict:
        if not self.subs:
            return {"type": "text", "text": text.replace("{{", "{").replace("}}", "}")}
        return {"type": "textV2", "text": text, "substitution": self.subs}


def transfer_mentions(conn, group_id: str, derivs, names: dict[int, str], units=None) -> dict | None:
    """結算後的 textV2：「{m1} 要轉 MYR 1,557.00 給 {m2}」，每個 {mN} 是 mention（會通知對方；Mentions）。
    units：一起結算的單位（joint.units）→「{m1}＋{m2} 要轉 …」，@ 單位內所有啟用中的真人（joint-settlement §5.3）。
    代加入的人寫「奶奶（{m2} 負責）」——這個人的錢找負責人（virtual-members §5.7）；沒有人負責寫「奶奶（沒有人負責）」，
    不 @ 任何人。最多 MAX_MENTION_LINES 行，超過補「還有 N 筆轉帳，涉及…，請看上面的結算卡」（涉及的人只寫名字、不 @）。
    沒有轉帳 → None。"""
    lines = [(d.currency, a, b, v) for d in derivs for a, b, v in d.transfers]
    if not lines:
        return None
    units = units or {}
    m = Mentions(conn, group_id, names)
    rows, plain, tag = m.rows, m.plain, m.tag

    def who(mid: int) -> str:
        if (u := units.get(mid)) is not None:
            return m.unit(u.ids)
        r = rows.get(mid)
        if r is not None and virtual.is_virtual(r) and r["registered"]:
            c = rows.get(r["caretaker_id"]) if r["caretaker_id"] is not None else None
            if c is not None and virtual.is_line(c) and c["registered"] and c["active"]:
                return f"{plain(mid)}（{tag(c['member_id']) or plain(c['member_id'])} 負責）"
            return f"{plain(mid)}（沒有人負責）"
        return tag(mid) or plain(mid)
    out = [f"{who(a)} 要轉 {cur.format_money(c, v)} 給 {who(b)}" for c, a, b, v in lines[:MAX_MENTION_LINES]]
    if len(lines) > MAX_MENTION_LINES:
        rest = lines[MAX_MENTION_LINES:]
        people = list(dict.fromkeys(units[x].ids[0] if x in units else x for _, a, b, _ in rest for x in (a, b)))
        short = joint.with_units({x: plain(x) for x in people}, {x: units[x] for x in people if x in units},
                                 {x: plain(x) for x in m.rows})
        out.append(f"還有 {len(rest)} 筆轉帳，涉及{'、'.join(short[x] for x in people)}，請看上面的結算卡")
    return m.message("\n".join(out))


# ---- 匯率查詢 ----

def fx_items(conn, settings: Settings, group_id: str, live: fx_rates.Board | None = None):
    """「匯率」要列的幣別（§5.3.4）：帳裡用到、≠ B 的；沒有 → 預設幣別 ≠ B 時列它。
    → ([(code, RateSource｜None｜說明文字)], B)；沒有兆豐牌價的幣別選不到匯率時，照實際缺的那一段給說明文字。"""
    base = base_currency(settings)
    codes = sorted({e.currency for e in ledger.settle_expenses(conn, group_id) if e.currency != base})
    if not codes and settings.default_currency != base:
        codes = [settings.default_currency]
    stored = fx_rates.stored_board(conn)

    def item(code: str):
        src = choose_rate(conn, group_id, code, base, live, stored)
        if src is not None or not cur.no_mega(code):
            return src
        if local_leg(conn, group_id, code) is None:
            return no_usd_text(code, base)
        return f"{code} 未設定（管理員：匯率 USD 數字，1 USD = ? {base}）"
    return [(c, item(c)) for c in codes], base


def fx_quotes_cmd(conn, settings: Settings, ctx: Ctx, sub: str, num: str) -> Reply:
    """匯率 平均／匯率 清單／匯率 刪 N（換匯收據報價；不是帳、不改結算匯率）。"""
    from .. import fx_receipt as fr
    base = base_currency(settings)
    if sub == "平均" and not num:
        mine = [a for a in fr.averages(conn, ctx.group_id, base) if a.base == base]
        result = {"command": "fx_average"}
        if len(mine) == 1:
            result["fx_button"] = fr.rate_button(mine[0].code, base, mine[0].rate)
        usd_leg = base != "USD" and choose_rate(conn, ctx.group_id, "USD", base) is not None
        return Reply([fr.average_text(conn, ctx.group_id, base, usd_leg)], result)
    if sub == "清單" and not num:
        return Reply([fr.list_text(conn, ctx.group_id, base)], {"command": "fx_list"})
    if sub == "刪" and num:
        row = conn.execute("SELECT * FROM fx_quotes WHERE group_id=? AND quote_id=?",
                           (ctx.group_id, int(num))).fetchone()
        if row is None:
            return Reply([f"找不到換匯收據 {num}（@我 匯率 清單 可查）"], {"error": "not_found"})
        if row["created_by"] != ctx.user_id and not _is_admin(settings, ctx):
            return Reply(["只有送出這張收據的人或管理員可以刪"], {"error": "forbidden"})
        conn.execute("DELETE FROM fx_quotes WHERE quote_id=?", (row["quote_id"],))
        fr.drop_pending(conn, ctx.group_id, row["source_message_id"])
        return Reply([f"🗑 已刪除換匯收據 {num}\n" + fr.list_text(conn, ctx.group_id, base)], {"command": "fx_delete"})
    return Reply(["格式：匯率 平均／匯率 清單／匯率 刪 2"], {"error": "format"})


# ---- 設定匯率（§5.3.3）----

_NUM = r"\d{1,12}(?:\.\d{1,12})?"
_BARE = re.compile(rf"({_NUM})")
_EQ = re.compile(rf"1\s*([^\s=＝\d][^\s=＝]*?)\s*[=＝]\s*({_NUM})\s*([^\s\d]\S*)")
_CODE_NUM = re.compile(rf"([^\s\d][^\s\d]*?)\s*({_NUM})")
MAX_SIG = 8


def receipt_reply(conn, settings: Settings, group_id: str, calc, stored: bool, duplicate: bool = False,
                  live: fx_rates.Board | None = None, lead: str = "") -> Reply:
    """一張換匯收據的回覆（平均、經美金換算、〔設為結算匯率〕）：剛讀完圖（worker.fx_flow）與管理員確認（confirm_receipt）共用。"""
    from .. import fx_receipt as fr
    base = base_currency(settings)
    one, other, _ = fr.oriented(calc.cur1, calc.cur2, calc.rate, base)
    result = {"command": "fx_image", "rate": fr.num_text(calc.rate, 8), "pair": [calc.cur1, calc.cur2],
              "excluded": calc.excluded, "stored": stored}
    if button := fr.button_of(calc, base):
        result["fx_button"] = button
    usd_leg = base != "USD" and choose_rate(conn, group_id, "USD", base, live) is not None
    return Reply([lead + fr.format_calc(calc, fr.average(conn, group_id, one, other), duplicate=duplicate, base=base,
                                        usd_leg=usd_leg)], result)


def pending_card(text: str, event_id: str) -> dict | None:
    from .. import flex
    return flex.text_card(text, [flex.pb_button("確認這張", f"cmd=fx_ok&e={event_id}", "（確認這張換匯收據）", "primary")])


def pending_receipt(settings: Settings, ctx: Ctx, calc, message_id: str) -> Reply:
    """成員傳的換匯收據（FX-03）：不寫 fx_quotes（結算、平均、網頁都看不到），內容留在這個事件的結果，
    等管理員按〔確認這張〕（confirm_receipt）。卡片直接附上：按鈕是唯一的路，純文字模式也要有。"""
    from .. import fx_receipt as fr
    text = fr.format_calc(calc, None, base=base_currency(settings), pending=True)
    card = pending_card(text, ctx.event_id)
    return Reply([text], {"command": "fx_image", "rate": fr.num_text(calc.rate, 8), "pair": [calc.cur1, calc.cur2],
                          "excluded": False, "stored": False,
                          "fx_pending": fr.to_pending(calc, message_id, ctx.user_id or "")},
                 messages=[card] if card else None)


def confirm_receipt(conn, settings: Settings, ctx: Ctx, event_id: str) -> Reply:
    """〔確認這張〕（cmd=fx_ok&e=原事件編號）：只有管理員；從原事件的 fx_pending 寫進 fx_quotes，記原本傳的人。
    重複按、兩人同時按、管理員已自己引用過同一張：靠 fx_quotes 的 UNIQUE (群組, 圖片) 只算一次。"""
    from .. import fx_receipt as fr
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以確認換匯收據"], {"error": "forbidden"})
    row = conn.execute("SELECT result_json FROM event_jobs WHERE webhook_event_id=? AND group_id=?",
                       (event_id, ctx.group_id)).fetchone()
    try:
        data = (json.loads(row["result_json"]) or {}).get("fx_pending") if row and row["result_json"] else None
    except (ValueError, AttributeError):
        data = None
    if (found := fr.from_pending(data)) is None:
        return Reply(["找不到這張換匯收據，請重新引用照片 @我 匯率"], {"error": "not_found"})
    calc, message_id, by_user = found
    if not fr.save(conn, ctx.group_id, message_id, calc, by_user, event_id):
        old = fr.stored_calc(conn, ctx.group_id, message_id)
        if old is not None and old.excluded:         # 同一張後來又傳、那次沒通過核對：不能說「已經確認過」
            return Reply(["這張後來重傳時沒通過合理性檢查，不會用來結算。要用的話：@我 匯率 清單 找到編號、"
                          "@我 匯率 刪 編號，再重新引用照片 @我 匯率"], {"error": "excluded"})
        return Reply(["這張已經確認過了"], {"error": "already"})
    ledger.audit(conn, ctx.group_id, ctx.event_id, "fx_receipt", ctx.user_id or "", None, None,
                 {**data, "event_id": event_id})
    ledger.bump_version(conn, ctx.group_id)
    return receipt_reply(conn, settings, ctx.group_id, calc, stored=True, lead="✅ 已確認｜")


def rate_format(base: str) -> str:
    """匯率指令格式說明；範例幣別一定 ≠ base。"""
    if base == "TWD":
        return "匯率格式：匯率 JPY 0.21（1 JPY = 0.21 TWD）、匯率 1 TWD = 33 KRW"
    ex = "JPY" if base != "JPY" else "USD"
    return f"匯率格式：匯率 {ex} 數字（1 {ex} = ? {base}）、匯率 1 {base} = 數字 {ex}"


class _FxInput(ValueError):
    pass


def _number(text: str) -> Fraction:
    """> 0、最多 8 位有效數字；先擋，才算倒數與合理性。"""
    try:
        d = Decimal(text)
    except InvalidOperation:
        raise _FxInput("匯率格式不正確") from None
    if d <= 0:
        raise _FxInput("匯率要大於 0")
    if len(text.replace(".", "").lstrip("0")) > MAX_SIG:
        raise _FxInput(f"匯率最多 {MAX_SIG} 位有效數字")
    return Fraction(d)


def _code(word: str, base: str = "TWD") -> str:
    code = cur.from_alias(word)
    if code is None:
        raise _FxInput(f"不支援的幣別 {word}；" + rate_format(base))
    return code


def _text_of(f: Fraction) -> str:
    from ..settle import num_text
    return num_text(f, MAX_SIG)


def is_rate_syntax(arg: str) -> bool:
    """「匯率 …」的參數是固定寫法（數字／幣別 數字／1 A = x C，幣別都認得）→ True；口語 → False（交給 LLM）。
    數字格式對但不合理（匯率 0、匯率 JPY 0）照舊由規則回錯誤。"""
    arg = (arg or "").strip()
    if _BARE.fullmatch(arg):
        return True
    if m := _EQ.fullmatch(arg):
        return all(_code_like(w) for w in (m[1], m[3]))
    m = _CODE_NUM.fullmatch(arg)
    return bool(m and _code_like(m[1]))


def _code_like(word: str) -> bool:
    """認得的幣別寫法，或明寫成三個英文字母的代碼（不支援的也算：交給 parse_rate 回「不支援的幣別」）。"""
    return bool(cur.from_alias(word) or re.fullmatch(r"[A-Za-z]{3}", word))


def parse_rate(arg: str, base: str) -> tuple[tuple[str, str], Fraction, str] | tuple[None, Fraction, None]:
    """→ (存的對 (code, base2), 1 code = ? base2, 顯示文字)。base2＝群組的 base；只有「1 A = x C」一邊是 USD、
    另一邊沒有兆豐牌價時一律存成 (當地幣, USD)，不管 base 是什麼。舊寫法「匯率 <數字>」→ (None, 數字, None)，由呼叫端推斷幣別。"""
    arg = (arg or "").strip()
    if m := _BARE.fullmatch(arg):
        return None, _number(m[1]), None
    if m := _EQ.fullmatch(arg):
        a, x, c = m[1], _number(m[2]), m[3]
        a, c = _code(a, base), _code(c, base)
        if a == c:
            raise _FxInput(f"兩邊都是 {a}，不用設匯率")
        if cur.usd_pair(a, c) or cur.usd_pair(c, a):
            base = "USD"
        if c == base:
            return (a, base), x, f"1 {a} = {m[2]} {base}"
        if a == base:
            return (c, base), 1 / x, f"1 {base} = {m[2]} {c}"
        raise _FxInput(f"目前結算幣別是 {base}，請寫成 1 {a} = ? {base}")
    if m := _CODE_NUM.fullmatch(arg):
        x = _number(m[2])
        code = _code(m[1], base)
        if code == base:
            raise _FxInput("結算幣別本身不用設匯率")
        return (code, base), x, f"1 {code} = {m[2]} {base}"
    raise _FxInput(rate_format(base))


def _pick_reply(base: str, codes: list[str], value: Fraction, text: str) -> Reply:
    from .. import flex
    msg = f"帳裡有 {'、'.join(codes)} 好幾種外幣，{text} 是哪個幣別的匯率？（1 幣別 = {text} {base}）"
    buttons = [flex.pb_button(f"1 {c} = {text} {base}", _data(c, base, value),
                              f"（匯率 {c} {text}）") for c in codes[:6]]
    card = flex.text_card(f"💱 要設哪個幣別？\n{msg}", buttons)
    return Reply([msg + f"\n例：匯率 {cur.typed(codes[0])} {text}"], {"command": "fx", "error": "fx_pick"},
                 messages=[card] if card else None)


def _data(code: str, base: str, value: Fraction, force: bool = False) -> str:
    return f"cmd=fx_set&c={code}&b={base}&n={value.numerator}&d={value.denominator}" + ("&f=1" if force else "")


def _propose(conn, settings: Settings, ctx: Ctx, pair: tuple[str, str] | None, value, shown) -> Reply:
    """不是管理員打「匯率 …」：美金↔沒有兆豐牌價的幣別 → 不存，出〔確認匯率〕給管理員按（set_fx_button 只收管理員）；其他照舊拒絕。"""
    if pair is None or not cur.usd_pair(*pair):
        return Reply(["只有管理員可以設定匯率"], {"error": "forbidden"})
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    from .. import flex
    msg = f"{shown} 還沒生效，要管理員按〔確認匯率〕才會用來結算"
    card = flex.text_card(f"💱 等管理員確認匯率\n{msg}",
                          [flex.pb_button("確認匯率", _data(*pair, value), f"（確認匯率 {shown}）", "primary")])
    return Reply([msg], {"command": "fx", "error": "fx_propose"}, messages=[card] if card else None)


def set_fx(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    """打字「匯率 …」：照 §5.3.3 解析（幣別＋數字／1 A = x C／舊的只有數字）→ 權限（_propose）→ 合理性 → 存 parse_rate 給的那一對。"""
    base = base_currency(settings)
    try:
        pair, value, shown = parse_rate(arg, base)
    except _FxInput as exc:
        if not _is_admin(settings, ctx):
            return Reply(["只有管理員可以設定匯率"], {"error": "forbidden"})
        return Reply([str(exc)], {"error": "fx_format"})
    if not _is_admin(settings, ctx):
        return _propose(conn, settings, ctx, pair, value, shown)
    if pair is not None:
        code, base = pair
    else:
        text = _text_of(value)
        codes = foreign_codes(ledger.settle_expenses(conn, ctx.group_id), base)
        if len(codes) > 1:
            return _pick_reply(base, codes, value, text)
        if codes:
            code = codes[0]
        elif settings.default_currency != base:
            code = settings.default_currency
        else:
            return Reply([f"要設哪個幣別？例：{fx_rates.rate_example(base)}"], {"error": "fx_format"})
        shown = f"1 {code} = {arg.strip()} {base}"
    return store_rate(conn, settings, ctx, code, base, value, shown=shown)


def set_fx_button(conn, settings: Settings, ctx: Ctx, params: dict) -> Reply:
    """按鈕 cmd=fx_set：新格式帶 c／b／n／d（〔仍要設定〕再加 f=1）；舊格式 rate=… 一律當 (MYR, TWD)。只有管理員能按。"""
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以設定匯率"], {"error": "forbidden"})
    try:
        if "rate" in params:
            code, base, value = "MYR", "TWD", _number(params["rate"])
        else:
            code, base = params["c"], params["b"]
            if code == base or not (cur.is_supported(code) and cur.can_settle(base)):
                raise _FxInput("匯率按鈕的幣別不正確")
            value = Fraction(int(params["n"]), int(params["d"]))
            if value <= 0:
                raise _FxInput("匯率要大於 0")
    except (_FxInput, ValueError, ZeroDivisionError) as exc:
        return Reply([str(exc) if isinstance(exc, _FxInput) else "匯率按鈕的格式不正確"], {"error": "fx_format"})
    reply = store_rate(conn, settings, ctx, code, base, value, force=bool(params.get("f")))
    if "error" not in reply.result:              # 固定匯率後接著要看結算、登記還款（joint-settlement §5.5）
        from .. import flex
        reply.quick = [flex.settle_latest_button()["action"]]
    return reply


def _num_den(value: Fraction, shown: str | None, code: str, base: str) -> tuple[str, str]:
    """存成文字（精確，不捨入；num_text 只用於顯示）：打字「1 B = x C」→ num 1、den x（照輸入方向）；
    其他 → 有限小數存完整小數、否則存分子分母。"""
    from ..settle import exact_text
    if shown and shown.startswith(f"1 {base} = "):
        den = shown.split(" = ", 1)[1].rsplit(" ", 1)[0]
        if Fraction(1) / Fraction(Decimal(den)) == value:
            return "1", den
    if (text := exact_text(value)) is not None:
        return text, "1"
    return str(value.numerator), str(value.denominator)


def store_rate(conn, settings: Settings, ctx: Ctx, code: str, base: str, value: Fraction,
               shown: str | None = None, force: bool = False) -> Reply:
    """合理性（在存的方向 (code, base)，只用已存的兆豐牌價，交易內不連網；沒有兆豐牌價的幣別對美金用 usd_range）
    → 寫 fx_rates_set＋audit＋版本。"""
    from .. import flex
    text = _text_of(value)
    shown = shown or _rate_text(code, base, value, _text_of)
    board = fx_rates.stored_board(conn)
    odd = None
    if cur.usd_pair(code, base):
        if not cur.usd_ok(code, 1 / value):
            odd = f"看起來不對（通常約 {cur.usd_range_text(code)}）"
    elif cur.no_mega(code):                       # 對 TWD 等：用美金匯率換算回「1 USD = ? 當地幣」核對（方向打反會差幾百倍）
        usd = choose_rate(conn, ctx.group_id, "USD", base, stored=board)
        if usd is not None and not cur.usd_ok(code, per_usd := usd.fraction / value):
            odd = f"換算是 1 USD = {_text_of(per_usd)} {code}，看起來不對（通常約 {cur.usd_range_text(code)}）"
    elif (band := fx_rates.band(board, code, base)) is not None:
        lo, hi = Fraction(band[0]), Fraction(band[1])
        if not lo <= value <= hi:
            (_, sell_a), (_, sell_b) = fx_rates.sides(board, code, base)
            ref = Fraction(sell_a) / Fraction(sell_b)
            pct = abs(value - ref) / ref * 100
            odd = f"跟兆豐牌價（約 1 {code} = {_text_of(ref)} {base}）差 {round(float(pct))}%"
    if odd and not force:
        msg = f"⚠ {shown} {odd}，可能打錯了，還沒設定。確定要用請按〔仍要設定〕"
        card = flex.text_card(f"💱 匯率差很多\n{msg}",
                              [flex.pb_button("仍要設定", _data(code, base, value, force=True),
                                              f"（仍要設定匯率 {shown}）", "primary")])
        return Reply([msg], {"command": "fx", "error": "fx_confirm"}, messages=[card] if card else None)
    num, den = _num_den(value, shown, code, base)
    before = ledger.set_rate_pair(conn, ctx.group_id, code, base, num, den, ctx.user_id or "")
    ledger.audit(conn, ctx.group_id, ctx.event_id, "fx", ctx.user_id or "", None,
                 {"code": code, "base": base, "num": before[0], "den": before[1]} if before else None,
                 {"code": code, "base": base, "num": num, "den": den})
    ledger.bump_version(conn, ctx.group_id)
    current = base_currency(settings)
    tail = (f"（結算成 {base} 時會用這個匯率換算全部 {code} 帳）" if current == base else
            f"（目前 {code} 仍用管理員直接設的 {code} 對 {current} 匯率結算，這個不會用到）"
            if cur.usd_pair(code, base) and ledger.get_rate_pair(conn, ctx.group_id, code, current) is not None else
            f"（{code} 的帳結算成 {current} 時，會先換成美金再換成 {current}）" if cur.usd_pair(code, base) else
            f"（目前結算幣別是 {current}，要改回 {base} 才會用這個匯率）")
    return Reply([f"✅ 匯率設為 {shown}{tail}"],
                 {"command": "fx", "fx_rate": text, "code": code, "base": base})
