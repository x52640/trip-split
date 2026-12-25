"""問句式查帳（唯讀）：花了多少（spending）、某人的收付（personal）、待確認清單（pending）。

只做加總與挑選；誰給誰、淨額一律來自 settle.derive()（同一套結算數字）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import flex, joint
from . import settle as st
from .flex import BLUE, DARK, GREEN, GREY, RED, _num, _row, _sep, _t, message, pb_button, seq_data
from .currency import format_amount, format_money
from .currency import name as currency_name

VIEWS = ("list", "spending", "personal", "pending")
CATEGORY_NAMES = {"food": "🍜 吃喝", "transport": "🚕 交通", "lodging": "🏨 住宿", "ticket": "🎫 門票",
                  "shopping": "🛍 購物", "other": "📦 其他"}
# 文字記帳沒有分類：用描述猜（猜不到算「其他」）
_CAT_WORDS = [
    ("lodging", r"住宿|飯店|酒店|旅館|民宿|hotel|airbnb|房費|房間"),
    ("ticket", r"門票|(?<!機)票|入場|纜車|博物館|樂園|tour|導覽"),
    ("transport", r"計程車|taxi|grab|車|捷運|地鐵|火車|高鐵|巴士|公車|機票|航班|油|停車|過路|lrt|mrt|ktm|渡輪"),
    ("food", r"餐|飯|吃|喝|麵|咖啡|茶|酒|飲料|早午|宵夜|點心|甜點|水果|零食|小吃|榴槤|kopi|nasi|cafe|restaurant|"
             r"全家|7-?eleven|超商|便利"),
    ("shopping", r"買|購物|超市|紀念品|伴手禮|衣|藥|mall|shop"),
]
MAX_PENDING_ROWS = 10
MAX_DAYS = 10
BAR_BG = "#EDEFF2"


def category_of(row: dict) -> str:
    if row.get("category") in CATEGORY_NAMES and row["category"] != "other":
        return row["category"]
    text = f"{row.get('description') or ''} {row.get('merchant') or ''}".lower()
    for cat, words in _CAT_WORDS:
        if re.search(words, text):
            return cat
    return "other"


@dataclass(frozen=True)
class Scope:
    start: str | None          # None＝全部
    end: str | None
    label: str

    def has(self, day: str) -> bool:
        return (self.start is None or day >= self.start) and (self.end is None or day <= self.end)


def scope_of(value: str | None, today: date) -> Scope | None:
    """all / today / yesterday / YYYY-MM-DD / YYYY-MM-DD..YYYY-MM-DD；不合法 → None。"""
    v = (value or "all").strip()
    if v == "all":
        return Scope(None, None, "全部")
    if v in ("today", "yesterday"):
        d = (today - timedelta(days=0 if v == "today" else 1)).isoformat()
        return Scope(d, d, ("今天" if v == "today" else "昨天") + f" {d}")
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\.\.(\d{4}-\d{2}-\d{2}))?", v)
    if not m:
        return None
    try:
        a = date.fromisoformat(m[1]).isoformat()
        b = date.fromisoformat(m[2]).isoformat() if m[2] else a
    except ValueError:
        return None
    a, b = min(a, b), max(a, b)
    return Scope(a, b, a if a == b else f"{a}～{b}")


def rows(conn, group_id: str) -> list[dict]:
    """未刪除的帳（含待確認、還款），附分攤。"""
    out = [dict(r) for r in conn.execute(
        "SELECT expense_id, seq_no, currency, amount_minor, payer_member_id AS payer, needs_review, kind, "
        "occurred_on, category, description, merchant FROM expenses WHERE group_id=? AND status='active' "
        "ORDER BY seq_no", (group_id,))]
    shares: dict[int, list[tuple[int, int]]] = {}
    for s in conn.execute(
            "SELECT s.expense_id, s.member_id, s.share_minor FROM expense_shares s JOIN expenses e "
            "ON e.expense_id=s.expense_id WHERE e.group_id=? AND e.status='active'", (group_id,)):
        shares.setdefault(s["expense_id"], []).append((s["member_id"], s["share_minor"]))
    for r in out:
        r["shares"] = sorted(shares.get(r["expense_id"], []))
        r["cat"] = category_of(r)
    return out


@dataclass
class Spend:
    currency: str
    total: int = 0
    count: int = 0
    by_cat: dict[str, int] = field(default_factory=dict)
    by_day: dict[str, int] = field(default_factory=dict)
    owed: dict[int, int] = field(default_factory=dict)     # 消費（應負擔）
    paid: dict[int, int] = field(default_factory=dict)     # 墊付（實付）


@dataclass
class Spending:
    scope: Scope
    category: str | None
    per_currency: list[Spend]
    pending: int
    pending_amounts: dict[str, int]


def spending(all_rows: list[dict], scope: Scope, category: str | None = None,
             lead: tuple[str, ...] = ()) -> Spending:
    """已確認的消費（不含還款）加總；待確認只計數。幣別順序同原幣分開結算（lead：群組預設幣別、結算幣別先）。"""
    picked = [r for r in all_rows if r["kind"] == "expense" and scope.has(r["occurred_on"])
              and (category is None or r["cat"] == category)]
    cur: dict[str, Spend] = {}
    pending, pend_amt = 0, {}
    for r in picked:
        if r["needs_review"]:
            pending += 1
            pend_amt[r["currency"]] = pend_amt.get(r["currency"], 0) + r["amount_minor"]
            continue
        s = cur.setdefault(r["currency"], Spend(r["currency"]))
        s.total += r["amount_minor"]
        s.count += 1
        s.by_cat[r["cat"]] = s.by_cat.get(r["cat"], 0) + r["amount_minor"]
        s.by_day[r["occurred_on"]] = s.by_day.get(r["occurred_on"], 0) + r["amount_minor"]
        s.paid[r["payer"]] = s.paid.get(r["payer"], 0) + r["amount_minor"]
        for m, v in r["shares"]:
            s.owed[m] = s.owed.get(m, 0) + v
    order = [cur[c] for c in st.currency_order(cur, lead)]
    return Spending(scope, category, order, pending, pend_amt)


def _title(sp: Spending, who: str | None = None) -> str:
    parts = [who or "大家", "花了多少"]
    tail = [sp.scope.label] + ([CATEGORY_NAMES[sp.category]] if sp.category else [])
    return f"💸 {''.join(parts)}（{'・'.join(tail)}）"


def _pending_line(sp: Spending) -> str | None:
    if not sp.pending:
        return None
    amt = "、".join(format_money(c, v) for c, v in sorted(sp.pending_amounts.items()))
    return f"⚠ 另有 {sp.pending} 筆待確認（{amt}）未計入"


# ---- 花了多少 ----

def _bar(part: int, total: int, color: str = BLUE) -> dict:
    pct = max(2, round(100 * part / total)) if total else 0
    return {"type": "box", "layout": "vertical", "flex": 3, "height": "8px", "backgroundColor": BAR_BG,
            "cornerRadius": "4px", "contents": [{"type": "box", "layout": "vertical", "width": f"{min(pct, 100)}%",
                                                  "height": "8px", "backgroundColor": color, "cornerRadius": "4px",
                                                  "contents": []}], "offsetTop": "4px"}


def _spend_bubble(sp: Spending, s: Spend, names: dict[int, str]) -> dict:
    body = [_t(format_money(s.currency, s.total), "xxl", weight="bold", color=DARK, wrap=True),
            _t(f"已確認 {s.count} 筆，不含還款", "xxs", color=GREY)]
    if not sp.category and len(s.by_cat) > 0:
        body += [_sep(), _t("分類", "xs", color=GREY, margin="md")]
        for cat, v in sorted(s.by_cat.items(), key=lambda kv: -kv[1]):
            body.append(_row([_t(CATEGORY_NAMES[cat], flex=3), _bar(v, s.total),
                              _num(format_amount(s.currency, v), 4)], "sm"))
    if len(s.by_day) > 1 or sp.scope.start != sp.scope.end:
        days = sorted(s.by_day.items())
        body += [_sep(), _t("每天", "xs", color=GREY, margin="md")]
        for d, v in days[-MAX_DAYS:]:
            body.append(_row([_t(d[5:], flex=3), _bar(v, max(s.by_day.values()), GREEN),
                              _num(format_amount(s.currency, v), 4)], "sm"))
        if len(days) > MAX_DAYS:
            body.append(_t(f"（只列最近 {MAX_DAYS} 天）", "xxs", color=GREY))
    people = sorted(set(s.owed) | set(s.paid))
    body += [_sep(), _row([_t("", flex=3), _t("消費（應負擔）", flex=4, align="end", color=GREY, wrap=True),
                           _t("墊付（實付）", flex=4, align="end", color=GREY, wrap=True)], "md")]
    for m in people:
        body.append(_row([_t(flex.cell_name(names.get(m, "?"), (flex.PHONE_MEGA_PX - 40) * 3 / 11), flex=3, wrap=True),
                          _num(format_amount(s.currency, s.owed.get(m, 0)), 4), _num(format_amount(s.currency, s.paid.get(m, 0)), 4)]))
    if line := _pending_line(sp):
        body.append(_t(line, "xxs", color=RED, wrap=True, margin="md"))
    return {"type": "bubble", "size": "mega",
            "header": {"type": "box", "layout": "vertical",
                       "contents": [_t(_title(sp), "md", weight="bold", color=DARK, wrap=True)]},
            "body": {"type": "box", "layout": "vertical", "contents": body},
            "footer": {"type": "box", "layout": "vertical", "contents": [flex.button_row(["settle", "today"])]}}


def spending_text(sp: Spending, names: dict[int, str]) -> str:
    out = [_title(sp)]
    if not sp.per_currency:
        out.append("這段期間沒有已確認的消費")
    for s in sp.per_currency:
        out.append(f"{format_money(s.currency, s.total)}（{s.count} 筆）")
        if not sp.category:
            out += [f"・{CATEGORY_NAMES[c]} {format_amount(s.currency, v)}" for c, v in sorted(s.by_cat.items(), key=lambda kv: -kv[1])]
        for m in sorted(set(s.owed) | set(s.paid)):
            out.append(f"{names.get(m, '?')}：消費 {format_amount(s.currency, s.owed.get(m, 0))}｜墊付 {format_amount(s.currency, s.paid.get(m, 0))}")
    if line := _pending_line(sp):
        out.append(line)
    return "\n".join(out)


def spending_message(sp: Spending, names: dict[int, str]) -> dict | None:
    if not sp.per_currency:
        return None
    return message([_spend_bubble(sp, s, names) for s in sp.per_currency], spending_text(sp, names))


# ---- 某人的收付 ----

@dataclass
class Personal:
    member_id: int
    you: bool                           # 問的人就是本人 →「你」
    sp: Spending                        # 消費／墊付（依期間、分類）
    derivs: list[st.Derivation]         # 整體結算（同 結算；有 base 就是合併成 base）
    pending: int
    rate: object | None = None          # {幣別: settle.RateSource}（合併時）
    note: str | None = None             # 例：要合併但缺匯率 → 提示設定
    base: str | None = None             # 合併成哪個幣別；None＝原幣分開
    units: st.Units = field(default_factory=dict)      # 一起結算的單位（joint.units；空表＝沒有）

    @property
    def unit(self) -> tuple[int, ...]:
        """跟這個人一起結算的人（含他自己）。"""
        return st.unit_ids(self.units, self.member_id)


def personal(all_rows: list[dict], settle_exps: list, member_id: int, you: bool, scope: Scope,
             category: str | None, rate=None, note: str | None = None, base: str | None = None,
             lead: tuple[str, ...] = (), derivs=None, units: st.Units | None = None) -> Personal:
    """units：一起結算的單位（joint.units），derivs 有給時要是用同一份算的。rate／base 有給 → 整體結算合併成 base（跟「結算」同一套 choose_rates）；消費／墊付照舊原幣。
    derivs 已算好（settle_fx.compute）就直接用。"""
    if derivs is None:
        derivs, pending = st.derive(settle_exps, rate, base, lead, units)
    else:
        pending = sum(e.needs_review for e in settle_exps)
    base = base or (st._base_of(st.as_rates(rate), None))
    return Personal(member_id, you, spending(all_rows, scope, category, lead), derivs, pending, rate, note, base,
                    units or {})


def _who(p: Personal, mid: int, names: dict[int, str]) -> str:
    if mid in p.units:                  # 一起結算：寫單位名稱（「阿明＋小美」），不寫代表一個人
        return joint.unit_name(p.units[mid].ids, names)
    return "你" if p.you and mid == p.member_id else names.get(mid, "?")


def _together(p: Personal, d: st.Derivation, names: dict[int, str]) -> tuple[str, str]:
    """在組裡的人：（「你和小美一起算：」, 「你 −1,200、小美 +300」）；自己一個單位 → 兩個空字串。"""
    if len(p.unit) < 2:
        return "", ""
    me = p.member_id if p.you else None
    who = "你" if p.you else names.get(p.member_id, "?")
    rest = "、".join(names.get(m, "?") for m in p.unit if m != p.member_id)
    return f"{who}和{rest}一起算：", joint.net_parts(
        p.unit, {m: st.person_due(d, p.units, m) for m in p.unit}, d.currency, names, me)


def transfer_lines(p: Personal, d: st.Derivation, names: dict[int, str]) -> list[str]:
    """跟這個人（或他的單位）有關的轉帳。"""
    return [f"{_who(p, a, names)} 要轉 {format_money(d.currency, v)} 給 {_who(p, b, names)}"
            for a, b, v in d.transfers if a in p.unit or b in p.unit]


def _net_words(net: int, cur: str, offset: bool = False) -> tuple[str, str]:
    """offset：合併後互相抵掉（原幣其實還有欠款）→ 跟結算同一句「換算成 X 後不用轉帳」，不說不用收付。
    沒 offset 的個人淨額 0 ＝「不用收付」；「已結清」留給整個群組或整個幣別沒有轉帳（joint-settlement D8）。"""
    if net > 0:
        return f"要收 {format_money(cur, net)}", GREEN
    if net < 0:
        return f"要付 {format_money(cur, -net)}", RED
    return (st.offset_text(cur) if offset else f"{cur} 不用收付"), GREY


def personal_text(p: Personal, names: dict[int, str]) -> str:
    name = names.get(p.member_id, "?")
    out = [f"🧾 {name} 的收付"]
    for s in p.sp.per_currency:
        out.append(f"{s.currency}（{p.sp.scope.label}{'・' + CATEGORY_NAMES[p.sp.category] if p.sp.category else ''}）"
                   f"消費 {format_amount(s.currency, s.owed.get(p.member_id, 0))}｜墊付 {format_amount(s.currency, s.paid.get(p.member_id, 0))}")
    for d in p.derivs:
        lead, parts = _together(p, d, names)
        out.append(lead + _net_words(st.unit_pay(d, p.units, p.member_id), d.currency, d.offset)[0])
        if parts:
            out.append(f"各人：{parts}")
        out += ["👉 " + x for x in transfer_lines(p, d, names)]
    if p.base and p.rate and p.derivs:
        out.append(f"（合併{currency_name(p.base)}：{st.rate_text(p.rate)}）")
    if p.note:
        out.append("⚠ " + p.note)
    if not p.derivs and not p.sp.per_currency:
        out.append("目前沒有已確認的帳")
    if p.pending:
        out.append(f"⚠ {p.pending} 筆待確認未計入")
    return "\n".join(out)


def personal_message(p: Personal, names: dict[int, str]) -> dict | None:
    name = names.get(p.member_id, "?")
    lead = tuple(d.currency for d in p.derivs) + tuple(s.currency for s in p.sp.per_currency)   # 整體結算的那張先
    currencies = list(dict.fromkeys(lead))
    if not currencies:
        return None
    spend = {s.currency: s for s in p.sp.per_currency}
    derivs = {d.currency: d for d in p.derivs}
    bubbles = []
    for cur in currencies:
        body = []
        if d := derivs.get(cur):
            together, parts = _together(p, d, names)
            words, color = _net_words(st.unit_pay(d, p.units, p.member_id), cur, d.offset)
            head = "整體結算" + (f"（合併{currency_name(p.base)}）" if p.base and p.rate else "")
            body += [_t(head, "xxs", color=GREY), *([_t(together, "sm", wrap=True, margin="sm")] if together else []),
                     _t(words, "xl", weight="bold", color=color, wrap=True)]
            if parts:
                body.append(_t(f"各人：{parts}", "xs", color=GREY, wrap=True, margin="sm"))
            body += [_t(x, "xxs", color=GREY, wrap=True) for x in st.rate_lines(p.rate)]
            lines = transfer_lines(p, d, names)
            body += [_t("👉 " + x, "sm", wrap=True, margin="sm") for x in lines] or \
                    [_t("沒有要轉給誰的錢", "sm", color=GREY, margin="sm")]
        if s := spend.get(cur):
            label = p.sp.scope.label + ("・" + CATEGORY_NAMES[p.sp.category] if p.sp.category else "")
            body += [_sep(), _t(label, "xxs", color=GREY, margin="md"),
                     _row([_t("消費（應負擔）", flex=5, color=GREY),
                           _num(format_amount(cur, s.owed.get(p.member_id, 0)), 4, color=DARK)], "sm"),
                     _row([_t("墊付（實付）", flex=5, color=GREY),
                           _num(format_amount(cur, s.paid.get(p.member_id, 0)), 4, color=DARK)], "sm")]
        if p.note and cur == currencies[0]:
            body.append(_t("⚠ " + p.note, "xxs", color=RED, margin="md", wrap=True))
        if p.pending:
            body.append(_t(f"⚠ {p.pending} 筆待確認未計入", "xxs", color=RED, margin="md"))
        bubbles.append({
            "type": "bubble", "size": "kilo",
            "header": {"type": "box", "layout": "vertical",
                       "contents": [_t(f"🧾 {name} 的收付（{cur}）", "md", weight="bold", color=DARK, wrap=True)]},
            "body": {"type": "box", "layout": "vertical", "contents": body},
            "footer": {"type": "box", "layout": "vertical", "contents": [
                pb_button("看完整結算", "cmd=settle", "（查看結算）", "primary")]}})
    return message(bubbles, personal_text(p, names))


# ---- 待確認 ----

def pending_rows(all_rows: list[dict], scope: Scope) -> list[dict]:
    return [r for r in all_rows if r["needs_review"] and scope.has(r["occurred_on"])]


def pending_text(items: list[dict], names: dict[int, str]) -> str:
    if not items:
        return "✅ 沒有待確認的帳"
    out = [f"⚠ 待確認 {len(items)} 筆"]
    for r in items[:MAX_PENDING_ROWS]:
        out.append(f"#{r['seq_no']} {r['occurred_on'][5:]} {r['description'] or r['merchant'] or ''} "
                   f"{format_money(r['currency'], r['amount_minor'])}（{names.get(r['payer'], '?')} 付）")
    if len(items) > MAX_PENDING_ROWS:
        out.append(f"還有 {len(items) - MAX_PENDING_ROWS} 筆")
    out.append("（確認：@我 確認 #12）")
    return "\n".join(out)


def pending_message(items: list[dict], names: dict[int, str], tr: str | None = None) -> dict | None:
    if not items:
        return None
    body = []
    for r in items[:MAX_PENDING_ROWS]:
        desc = r["description"] or r["merchant"] or "—"
        body.append({"type": "box", "layout": "horizontal", "margin": "md", "spacing": "sm", "contents": [
            {"type": "box", "layout": "vertical", "flex": 6, "contents": [
                _t(f"#{r['seq_no']} {desc}", "sm", weight="bold", wrap=True),
                _t(f"{r['occurred_on'][5:]}｜{format_money(r['currency'], r['amount_minor'])}｜"
                   f"{names.get(r['payer'], '?')} 付", "xxs", color=GREY, wrap=True)]},
            {**pb_button("✅ 確認", seq_data("confirm", r["seq_no"], tr), f"（確認 #{r['seq_no']}）", "primary"),
             "flex": 3, "gravity": "center"}]})
    if len(items) > MAX_PENDING_ROWS:
        body.append(_t(f"還有 {len(items) - MAX_PENDING_ROWS} 筆（@我 明細 看全部）", "xxs", color=GREY, margin="md"))
    bubble = {"type": "bubble", "size": "mega",
              "header": {"type": "box", "layout": "vertical", "contents": [
                  _t(f"⚠ 待確認 {len(items)} 筆", "md", weight="bold", color=DARK),
                  _t("確認後才會算進結算", "xxs", color=GREY)]},
              "body": {"type": "box", "layout": "vertical", "contents": body}}
    return message([bubble], pending_text(items, names))
