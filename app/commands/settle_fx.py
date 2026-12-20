"""結算、匯率（M4；多幣別規格 §5.3、§5.4）。

結算目標（target）：None＝照群組設定；"original"＝原幣分開；幣別碼＝一次性合併成這個幣別（取代舊的 twd: bool|None）。
選匯率（§5.3.4）：每個需要換算的幣別各自查 (code, T)：管理員 → 換匯收據平均（excluded=0）→ 兆豐（這次查到的 →
最近一次存的；交叉兩端同一批）。任何一個選不到 → 整份退回原幣分開＋提示缺哪些（不給部分合併的假總額）。
"""

from __future__ import annotations

import dataclasses
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from .. import currency as cur
from .. import entries, fx_rates, ledger, liff, virtual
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
    """B：設定匯率時存成哪一對（§5.3.2）。結算幣別是幣別碼 → 它；原幣分開（或不支援的值）→ TWD。"""
    v = settings.settle_currency
    return v if cur.is_supported(v) else "TWD"


def target_code(settings: Settings, target=None) -> str | None:
    """這次結算的目標 T：幣別碼＝合併成它；None＝原幣分開。target=None → 照群組設定。
    相容：True＝台幣、False＝原幣（舊的 twd 參數）。"""
    if target is True:
        return "TWD"
    if target is False or target == "original":
        return None
    if target is None:
        v = settings.settle_currency
        if v == "original":
            return None
        return v if cur.is_supported(v) else "TWD"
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


def admin_source(code: str, base: str, pair: tuple[str, str]):
    """管理員設定（照他輸入的方向顯示）。"""
    from ..settle import RateSource, num_text
    num, den = Decimal(pair[0]), Decimal(pair[1])
    if den == 1:
        shown = f"1 {code} = {pair[0]} {base}"
    elif num == 1:
        shown = f"1 {base} = {pair[1]} {code}"
    else:
        shown = f"1 {code} = {num_text(Fraction(num) / Fraction(den))} {base}"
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


def choose_rate(conn, group_id: str, code: str = "MYR", base: str = "TWD", live: fx_rates.Board | None = None,
                stored: fx_rates.Board | None = None, group_base: str | None = None):
    """(code, base) 的匯率：管理員 → 換匯收據平均（excluded=0）→ 兆豐（這次查到的 live → 最近一次存的）。
    都沒有回 None。不寫入任何東西。group_base＝群組的 B；≠ base 時提示不給「匯率 X 數字」（會存成 (X, B)）。"""
    from .. import fx_receipt as fr
    fixable = group_base is None or group_base == base
    if (pair := ledger.get_rate_pair(conn, group_id, code, base)) is not None:
        return admin_source(code, base, pair)
    if (avg := fr.average(conn, group_id, code, base)) is not None:
        return receipts_source(avg, fixable)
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


def no_fx_note(base: str, missing: list[str], short: bool = False, group_base: str | None = None) -> str:
    """base＝這次要合併成的 T；group_base＝群組的 B（設匯率存的對）。T ≠ B → 不給「匯率 X 數字」。"""
    if group_base is not None and group_base != base:
        tpl = NO_FX_CARD_OTHER if short else NO_FX_NOTE_OTHER
    else:
        tpl = NO_FX_CARD if short else NO_FX_NOTE
    return tpl.format(name=cur.name(base), codes="、".join(missing), code=missing[0], base=base)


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
    return rates, base, (no_fx_note(want, missing, group_base=base_currency(settings)) if missing else None)


def compute(conn, settings: Settings, group_id: str, exps, target=None, live=None):
    """結算、個人收付、網頁帳本共用：→ (derivs, pending, rates, base, note, short_note, fx_missing)。
    要合併但缺匯率或換算後超過 2^53 → 退回原幣分開＋提示。"""
    from .. import settle as st
    want = target_code(settings, target)
    rates, base, missing = settle_rates(conn, settings, group_id, exps, target, live)
    lead = lead_of(settings)
    if base is not None:
        derivs, pending = st.derive(exps, rates, base, lead)
        if not st.unsafe(derivs):
            return derivs, pending, rates, base, None, None, []
        codes = "、".join(rates) or base
        note = TOO_BIG.format(codes=codes)
        derivs, pending = st.derive(exps, lead=lead)
        return derivs, pending, None, None, note, "⚠ " + note.split("；")[0], []
    derivs, pending = st.derive(exps, lead=lead)
    if missing:
        gb = base_currency(settings)
        return (derivs, pending, None, None, no_fx_note(want, missing, group_base=gb),
                no_fx_note(want, missing, True, gb), missing)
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


def settle(conn, settings: Settings, ctx: Ctx, target=None, detail: bool = False, live=None, twd=None) -> Reply:
    """target：None＝照群組設定、"original"＝原幣分開、幣別碼＝合併成它（twd 是舊參數）。
    要合併但有幣別選不到匯率 → 原幣分開結算＋提示怎麼設匯率（不給假總額，SPEC §10.2）。"""
    if target is None and twd is not None:
        target = twd
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    from .. import flex
    from .. import settle as st
    exps = ledger.settle_expenses(conn, ctx.group_id)
    derivs, pending, rates, base, note, short, missing = compute(conn, settings, ctx.group_id, exps, target, live)
    names = ledger.all_names(conn, ctx.group_id)
    who = virtual.labels(conn, ctx.group_id)          # 轉帳行：「奶奶（阿明負責）→ 阿傑 300」（virtual-members §5.7）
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
    report_url = liff.report_url(settings, ctx.group_id)                  # 〔⬇️ 下載報告〕（settlement-report §5.6）
    size = compact_size(conn, settings, ctx, base, rates, exps)          # ≥ flex.COMPACT_FROM＋有網頁帳本 → 精簡卡
    if detail:
        blocks = st.format_derivation(derivs, pending, names, rates)
        msg = flex.detail_message(derivs, pending, names, ledger.descriptions(conn, ctx.group_id), rates,
                                  note=short, ledger_url=url, group_size=size, report_url=report_url) \
            if settings.settle_flex else None
    else:
        reports = st.reports_of(derivs)
        blocks = st.report_blocks(reports, pending, names, rates, st.pending_amounts(exps), who=who)
        has_balance = any(any(d.balances.values()) for d in derivs)
        msg = flex.settle_message(derivs, pending, names, rates, ledger_url=url, note=short, target=explicit,
                                  group_size=size, report_url=report_url, who=who) \
            if settings.settle_flex and has_balance else None
    if note:
        blocks.insert(0, "⚠ " + note)
    result["flex"] = msg is not None          # None＝超過限制或關閉 → 純文字
    messages = [msg] if msg else None
    if msg and not detail and settings.settle_mentions:
        if mention := transfer_mentions(conn, ctx.group_id, derivs, names):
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


def transfer_mentions(conn, group_id: str, derivs, names: dict[int, str]) -> dict | None:
    """結算後的 textV2：「{m1} 要轉 MYR 1,557.00 給 {m2}」，每個 {mN} 是 mention（會通知對方）。
    只 @ 目前啟用、有 LINE userId 的成員；其他人用名字。代加入的人寫「奶奶（{m2} 負責）」——這個人的錢找負責人
    （virtual-members §5.7）；沒有人負責寫「奶奶（沒有人負責）」，不 @ 任何人。最多 MAX_MENTION_LINES 行，
    超過補「還有 N 筆轉帳，涉及…，請看上面的結算卡」（涉及的人只寫名字、不 @）。沒有轉帳 → None。"""
    lines = [(d.currency, a, b, v) for d in derivs for a, b, v in d.transfers]
    if not lines:
        return None
    rows = {r["member_id"]: r for r in conn.execute("SELECT * FROM members WHERE group_id=?", (group_id,))}
    subs: dict[str, dict] = {}

    def plain(mid: int) -> str:
        return names.get(mid, "?").replace("{", "{{").replace("}", "}}")

    def tag(mid: int) -> str | None:
        r = rows.get(mid)
        key = f"m{mid}"
        if r is None or not r["active"] or not virtual.is_line(r) or not _USER_ID.fullmatch(r["line_user_id"] or ""):
            return None
        if key not in subs and len(subs) >= 20:
            return None
        subs[key] = {"type": "mention", "mentionee": {"type": "user", "userId": r["line_user_id"]}}
        return "{" + key + "}"

    def who(mid: int) -> str:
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
        people = list(dict.fromkeys(m for _, a, b, _ in rest for m in (a, b)))
        out.append(f"還有 {len(rest)} 筆轉帳，涉及{'、'.join(plain(m) for m in people)}，請看上面的結算卡")
    text = "\n".join(out)
    if not subs:
        return {"type": "text", "text": text.replace("{{", "{").replace("}}", "}")}
    return {"type": "textV2", "text": text, "substitution": subs}


# ---- 匯率查詢 ----

def fx_items(conn, settings: Settings, group_id: str, live: fx_rates.Board | None = None):
    """「匯率」要列的幣別（§5.3.4）：帳裡用到、≠ B 的；沒有 → 預設幣別 ≠ B 時列它。→ ([(code, RateSource|None)], B)。"""
    base = base_currency(settings)
    codes = sorted({e.currency for e in ledger.settle_expenses(conn, group_id) if e.currency != base})
    if not codes and settings.default_currency != base:
        codes = [settings.default_currency]
    stored = fx_rates.stored_board(conn)
    return [(c, choose_rate(conn, group_id, c, base, live, stored)) for c in codes], base


def fx_quotes_cmd(conn, settings: Settings, ctx: Ctx, sub: str, num: str) -> Reply:
    """匯率 平均／匯率 清單／匯率 刪 N（換匯收據報價；不是帳、不改結算匯率）。"""
    from .. import fx_receipt as fr
    base = base_currency(settings)
    if sub == "平均" and not num:
        mine = [a for a in fr.averages(conn, ctx.group_id, base) if a.base == base]
        result = {"command": "fx_average"}
        if len(mine) == 1:
            result["fx_button"] = fr.rate_button(mine[0].code, base, mine[0].rate)
        return Reply([fr.average_text(conn, ctx.group_id, base)], result)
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
        return Reply([f"🗑 已刪除換匯收據 {num}\n" + fr.list_text(conn, ctx.group_id, base)], {"command": "fx_delete"})
    return Reply(["格式：匯率 平均／匯率 清單／匯率 刪 2"], {"error": "format"})


# ---- 設定匯率（§5.3.3）----

_NUM = r"\d{1,12}(?:\.\d{1,12})?"
_BARE = re.compile(rf"({_NUM})")
_EQ = re.compile(rf"1\s*([^\s=＝\d][^\s=＝]*?)\s*[=＝]\s*({_NUM})\s*([^\s\d]\S*)")
_CODE_NUM = re.compile(rf"([^\s\d][^\s\d]*?)\s*({_NUM})")
MAX_SIG = 8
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


def parse_rate(arg: str, base: str) -> tuple[str, Fraction, str] | tuple[None, Fraction, None]:
    """→ (code, 1 code = ? base, 顯示文字)；舊寫法「匯率 <數字>」→ (None, 數字, None)，由呼叫端推斷幣別。"""
    arg = (arg or "").strip()
    if m := _BARE.fullmatch(arg):
        return None, _number(m[1]), None
    if m := _EQ.fullmatch(arg):
        a, x, c = m[1], _number(m[2]), m[3]
        a, c = _code(a, base), _code(c, base)
        if a == c:
            raise _FxInput(f"兩邊都是 {a}，不用設匯率")
        if c == base:
            return a, x, f"1 {a} = {m[2]} {base}"
        if a == base:
            return c, 1 / x, f"1 {base} = {m[2]} {c}"
        raise _FxInput(f"目前結算幣別是 {base}，請寫成 1 {a} = ? {base}")
    if m := _CODE_NUM.fullmatch(arg):
        x = _number(m[2])
        code = _code(m[1], base)
        if code == base:
            raise _FxInput("結算幣別本身不用設匯率")
        return code, x, f"1 {code} = {m[2]} {base}"
    raise _FxInput(rate_format(base))


def _pick_reply(base: str, codes: list[str], value: Fraction, text: str) -> Reply:
    from .. import flex
    msg = f"帳裡有 {'、'.join(codes)} 好幾種外幣，{text} 是哪個幣別的匯率？（1 幣別 = {text} {base}）"
    buttons = [flex.pb_button(f"1 {c} = {text} {base}", _data(c, base, value),
                              f"（匯率 {c} {text}）") for c in codes[:6]]
    card = flex.text_card(f"💱 要設哪個幣別？\n{msg}", buttons)
    return Reply([msg + f"\n例：匯率 {codes[0]} {text}"], {"command": "fx", "error": "fx_pick"},
                 messages=[card] if card else None)


def _data(code: str, base: str, value: Fraction, force: bool = False) -> str:
    return f"cmd=fx_set&c={code}&b={base}&n={value.numerator}&d={value.denominator}" + ("&f=1" if force else "")


def set_fx(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    """打字「匯率 …」：照 §5.3.3 解析（幣別＋數字／1 A = x C／舊的只有數字）→ 合理性 → 存 (code, B)。"""
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以設定匯率"], {"error": "forbidden"})
    base = base_currency(settings)
    try:
        code, value, shown = parse_rate(arg, base)
    except _FxInput as exc:
        return Reply([str(exc)], {"error": "fx_format"})
    if code is None:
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
    """按鈕 cmd=fx_set：新格式帶 c／b／n／d（〔仍要設定〕再加 f=1）；舊格式 rate=… 一律當 (MYR, TWD)。"""
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以設定匯率"], {"error": "forbidden"})
    try:
        if "rate" in params:
            code, base, value = "MYR", "TWD", _number(params["rate"])
        else:
            code, base = params["c"], params["b"]
            if code == base or not (cur.is_supported(code) and cur.is_supported(base)):
                raise _FxInput("匯率按鈕的幣別不正確")
            value = Fraction(int(params["n"]), int(params["d"]))
            if value <= 0:
                raise _FxInput("匯率要大於 0")
    except (_FxInput, ValueError, ZeroDivisionError) as exc:
        return Reply([str(exc) if isinstance(exc, _FxInput) else "匯率按鈕的格式不正確"], {"error": "fx_format"})
    return store_rate(conn, settings, ctx, code, base, value, force=bool(params.get("f")))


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
    """合理性（在存的方向 (code, base)，只用已存的兆豐牌價，交易內不連網）→ 寫 fx_rates_set＋audit＋版本。"""
    from .. import flex
    text = _text_of(value)
    shown = shown or f"1 {code} = {text} {base}"
    board = fx_rates.stored_board(conn)
    if not force and (band := fx_rates.band(board, code, base)) is not None:
        lo, hi = Fraction(band[0]), Fraction(band[1])
        if not lo <= value <= hi:
            (_, sell_a), (_, sell_b) = fx_rates.sides(board, code, base)
            ref = Fraction(sell_a) / Fraction(sell_b)
            pct = abs(value - ref) / ref * 100
            msg = (f"⚠ {shown} 跟兆豐牌價（約 1 {code} = {_text_of(ref)} {base}）差 {round(float(pct))}%，"
                   f"可能打錯了，還沒設定。確定要用請按〔仍要設定〕")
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
            f"（目前結算幣別是 {current}，要改回 {base} 才會用這個匯率）")
    return Reply([f"✅ 匯率設為 {shown}{tail}"],
                 {"command": "fx", "fx_rate": text, "code": code, "base": base})
