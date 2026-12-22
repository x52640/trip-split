"""帳目查詢（唯讀）：明細、問句式查帳。"""

from __future__ import annotations

import re
from datetime import date, timedelta

from .. import entries, group_conf, joint, ledger
from .. import format as fmt
from ..config import Settings
from ..context import Ctx, Reply, local_date

from .common import _sender_ok, flex_nav
from .settle_fx import compute, lead_of


def details(conn, settings: Settings, ctx: Ctx, arg: str, page: int = 1) -> Reply:
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    if m := re.search(r"第\s*(\d+)\s*頁$", arg):
        page, arg = int(m[1]), arg[: m.start()].strip()
    today = local_date(settings, ctx.event_at)
    if arg in ("", "全部"):
        day, heading, command, token = None, "全部明細", "明細", "all"
    elif arg in ("今天", "昨天"):
        d = today - timedelta(days=0 if arg == "今天" else 1)
        day, heading, command = d.isoformat(), f"{d.isoformat()} 明細", f"明細 {arg}"
        token = "today" if arg == "今天" else "yesterday"
    else:
        try:
            day = date.fromisoformat(arg).isoformat()
        except ValueError:
            return Reply(["格式：明細／明細 今天／明細 2027-01-09"], {"error": "format"})
        heading, command, token = f"{day} 明細", f"明細 {day}", day
    rows = ledger.list_expenses(conn, ctx.group_id, day)
    from .. import settle as st
    units = joint.units(conn, ctx.group_id)
    reports, _ = st.settle(ledger.settle_expenses(conn, ctx.group_id), units=units)
    summary = st.balance_summary(reports, joint.short_names(conn, ctx.group_id, units), units)
    text = fmt.details(rows, heading, page, command)
    if summary:
        text += "\n" + summary + "（@我 結算 看誰給誰）"
    reply = Reply([text], {"command": "details", "count": len(rows)})
    if settings.settle_flex and rows:
        from .. import flex
        size = flex.DETAIL_PAGE_ROWS
        pages = (len(rows) + size - 1) // size
        page = min(max(page, 1), pages)
        ordered = sorted(rows, key=lambda r: (r["occurred_on"], r["seq_no"]))
        nxt = f"cmd=details&arg={token}&page={page + 1}" if page < pages else None
        msg = flex.details_message(ordered[(page - 1) * size: page * size], heading, page,
                                   fmt.detail_totals(rows), summary, nxt, pages)
        if msg is not None:
            reply.messages = [msg]
    return reply


# ---- 問句式查帳（唯讀卡片）----

def query_view(conn, settings: Settings, ctx: Ctx, view: str, scope_value: str | None = None,
               category: str | None = None, member_id: int | None = None) -> Reply:
    """spending／personal／pending：只讀；誰給誰一律來自 settle.derive()。"""
    from .. import summary
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    scope = summary.scope_of(scope_value, local_date(settings, ctx.event_at))
    if scope is None:
        return Reply(["日期看不懂，例：今天花了多少、12/5 花了多少"], {"error": "format", "view": view})
    category = category if category in summary.CATEGORY_NAMES else None
    names = ledger.all_names(conn, ctx.group_id)
    rows = summary.rows(conn, ctx.group_id)
    result = {"command": "query_view", "view": view, "scope": scope.label, "category": category}
    if view == "pending":
        items = summary.pending_rows(rows, scope)
        text, msg = summary.pending_text(items, names), summary.pending_message(items, names, group_conf.trip_ref_of(settings))
        result["count"] = len(items)
    elif view == "personal":
        me = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
        mid = member_id if member_id is not None else (me["member_id"] if me else None)
        if mid is None or mid not in names:
            return Reply(["要查誰？例：我要收或付多少錢、阿明花了多少"], {"error": "format", "view": view})
        exps = ledger.settle_expenses(conn, ctx.group_id)
        derivs, _, rates, base, note, _, _ = compute(conn, settings, ctx.group_id, exps)   # target＝群組設定（§5.4）
        p = summary.personal(rows, exps, mid, bool(me) and me["member_id"] == mid, scope, category, rates, note,
                             base, lead_of(settings), derivs, joint.units(conn, ctx.group_id))
        text, msg = summary.personal_text(p, names), summary.personal_message(p, names)
        result["member_id"] = mid
        result["currency"] = base or "original"
    else:
        sp = summary.spending(rows, scope, category, lead_of(settings))
        text, msg = summary.spending_text(sp, names), summary.spending_message(sp, names)
        result["totals"] = {s.currency: s.total for s in sp.per_currency}
    reply = Reply([text], result, quick=flex_nav())
    if settings.settle_flex and msg is not None:
        reply.messages = [msg]
    return reply
