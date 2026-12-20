"""還款登記。"""

from __future__ import annotations

import re

from .. import entries, group_conf, ledger, virtual
from .. import format as fmt
from ..config import Settings
from .. import currency as cur
from ..context import Ctx, Reply, local_date

from .common import _is_admin, _sender_ok, entry_card
from .members import _members

REPAY_FORMAT = "還款格式：還款 小王 給 Remus 700（可加幣別：還款 我 給 阿明 300 TWD）"
_CUR = cur.ALIAS_RX          # 幣別寫法讀幣別表的別名（含已知不支援的，給清楚的錯誤；§5.5）
# 尾巴可加「元／塊／塊錢」（「還款 我給 @阿明 150元」）；「我給阿明」黏寫本來就認得
REPAY_ARGS = re.compile(rf"^(\S+)\s*給\s*(\S+?)\s+(?:({_CUR})\s*)?([\d,]+(?:\.\d+)?)\s*({_CUR})?\s*(?:元|塊錢?)?$", re.I)


def repay(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    """還款登記：付款人或收款人本人、或管理員可登記。存成 kind=repayment 的帳（同一個 #編號序列）。"""
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    m = REPAY_ARGS.fullmatch(arg)
    if not m:
        return Reply([REPAY_FORMAT], {"error": "format"})
    if m[3] and m[5]:
        return Reply(["幣別寫了兩次；" + REPAY_FORMAT], {"error": "format"})
    ids = [_members(conn, ctx, [w], repayment=True) for w in (m[1], m[2])]
    for r in ids:
        if isinstance(r, str):
            return Reply([r + "\n" + REPAY_FORMAT], {"error": "member"})
    if any(len(r) != 1 for r in ids):
        return Reply([REPAY_FORMAT], {"error": "member"})
    (payer,), (payee,) = ids
    if err := repay_forbidden(conn, settings, ctx, payer, payee):
        return err
    word = m[3] or m[5]
    if word and cur.from_alias(word) is None:
        return Reply([f"還款不支援 {cur.unsupported_alias(word) or word}（不在支援的幣別裡）"], {"error": "currency"})
    currency = cur.from_alias(word) or settings.default_currency
    try:
        amount = ledger.parse_amount_minor(ledger.strip_thousands(m[4]), currency,
                                           max_minor=settings.max_amount_minor)
    except ledger.AmountError as exc:
        return Reply([exc.message + "\n" + REPAY_FORMAT], {"error": "amount"})
    return record_repay(conn, settings, ctx, payer, payee, amount, currency)


def repay_forbidden(conn, settings: Settings, ctx: Ctx, payer: int, payee: int) -> Reply | None:
    """還款的人要不同；只有付款人、收款人本人、有效負責人或管理員可以登記。可以 → None。"""
    if payer == payee:
        return Reply(["還款要寫兩個不同的人：還款 小王 給 Remus 700"], {"error": "repay_invalid"})
    parties = [conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=?",
                            (ctx.group_id, mid)).fetchone() for mid in (payer, payee)]
    if any(row is None or not row["registered"] or virtual.is_void(row) for row in parties):
        return Reply(["找不到已登記的成員"], {"error": "member"})
    if _is_admin(settings, ctx):
        return None
    sender = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
    if sender is not None:
        mid = sender["member_id"]
        if mid in (payer, payee) and sender["registered"] and sender["active"]:
            return None
        if any(virtual.is_virtual(row) and row["caretaker_id"] == mid
               and virtual.valid_caretaker(conn, ctx.group_id, mid) for row in parties):
            return None
    virtual_ids = [row["member_id"] for row in parties if virtual.is_virtual(row)]
    message = "只有還錢的人、收錢的人或管理員可以登記這筆還款"
    if virtual_ids:
        roster = entries.Roster(conn, ctx.group_id)
        names = "、".join(roster.label(mid) for mid in virtual_ids)
        message = f"只有還錢的人、收錢的人、{names}的負責人或管理員可以登記這筆還款"
    return Reply([message], {"error": "forbidden"})


def record_repay(conn, settings: Settings, ctx: Ctx, payer: int, payee: int, amount: int, currency: str,
                 occurred_on: str | None = None) -> Reply:
    """寫入一筆還款（打字「還款 X 給 Y N」與還款確認卡共用；權限、驗證、稽核、冪等都在這裡）。
    occurred_on：YYYY-MM-DD（卡片帶著原句的日期，如「昨晚」）；None → 今天。"""
    if not _sender_ok(conn, settings, ctx):
        return Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    if err := repay_forbidden(conn, settings, ctx, payer, payee):
        return err
    if not cur.is_supported(currency):
        return Reply([f"還款不支援 {currency}（不在支援的幣別裡）"], {"error": "currency"})
    item = ledger.NewExpense(payer, [payee], amount, currency,
                             occurred_on or local_date(settings, ctx.event_at).isoformat(),
                             "text", 0, description="還款", kind="repayment")
    try:
        seq = ledger.create_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, item,
                                    group_conf.max_split(conn, settings, ctx.group_id),
                                    max_amount_minor=settings.max_amount_minor)
    except ledger.LedgerError as exc:
        return Reply([str(exc)], {"error": "repay_invalid"})
    v = ledger.expense_view(conn, ctx.group_id, seq)
    reply = Reply([f"✅ 已登記 {fmt.repayment_line(v)}\n（結算會把這筆算進去；打錯可 改 #{seq} 或 刪 #{seq}）"],
                  {"command": "repay", "seq_no": seq})
    return entry_card(conn, settings, ctx, reply, seq, ("💸 已登記還款", "#2F6FED"))
