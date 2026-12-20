"""LIFF 記帳表單送出的「📝 記帳：…」（M4c）與記帳卡〔✏️ 修改〕表單送出的「✏️ 修改 #N：…」。"""

from __future__ import annotations

from datetime import date, timedelta

from .. import entries, ledger, liff
from ..config import Settings
from ..currency import is_supported
from ..context import Ctx, Reply, local_date, respond
from ..db import Database
from .common import entry_card, write
from .expenses import _editable, edited_reply


def _liff_error(settings: Settings, ctx: Ctx, text: str, code: str, seq: int | None = None) -> Reply:
    """seq：修改表單的錯誤 →〔重新填表〕開回同一筆的修改表單。"""
    from .. import flex
    url = liff.form_url(settings, ctx.group_id) if seq is None else liff.edit_url(settings, ctx.group_id, seq)
    msg = flex.liff_error_message(text, url) if settings.settle_flex else None
    texts = [text + (f"\n重新填表：{url}" if url and not msg else "")]
    command = "liff_entry" if seq is None else "liff_edit"
    return Reply(texts, {"command": command, "error": code}, messages=[msg] if msg else None)


def liff_entry(db: Database, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """表單送出的「📝 記帳：…」（不用 @）：嚴格解析、成員照名字精確比對、不呼叫 LLM；
    寫入跟文字記帳同一條路（entries.commit_text：同驗證、同交易、audit、webhook 重送不重複）。"""
    try:
        e = liff.parse_message(raw)
    except liff.FormatError as exc:
        return respond(db, settings, ctx, _liff_error(settings, ctx, str(exc), "liff_format"))
    with db.read() as conn:
        roster = entries.Roster(conn, ctx.group_id)
    sender = roster.by_user.get(ctx.user_id or "")
    if sender is None or not sender["registered"] or not sender["active"]:
        return respond(db, settings, ctx, _liff_error(settings, ctx, entries.NOT_REGISTERED, "not_registered"))
    by_label = {ledger.label(r): r for r in roster.active}
    today = local_date(settings, ctx.event_at)
    try:
        def member(name: str) -> int:
            row = by_label.get(name)
            if row is None:
                raise entries.EntryError(f"找不到啟用中的成員「{name}」，請重新填表")
            return row["member_id"]
        payer = member(e.payer)
        if e.splitters is None:
            if not roster.ready:
                raise entries.EntryError(entries.ROSTER_NOT_READY)
            ids = [r["member_id"] for r in roster.default]      # 「分：全部」＝預設名單
        else:
            ids = [member(n) for n in e.splitters]
            if len(set(ids)) != len(ids):
                raise entries.EntryError("分攤者重複，請重新填表")
        max_split = roster.max_split(settings)
        if not 1 <= len(ids) <= max_split:
            raise entries.EntryError(f"每筆限 1–{max_split} 人平分")
        if not is_supported(e.currency):               # 支援清單（多幣別 §5.8）
            raise entries.EntryError(f"不支援的幣別 {e.currency}，請重新填表")
        try:
            day = date.fromisoformat(e.date)
        except ValueError:
            raise entries.EntryError("日期格式不對，請重新填表") from None
        if not today - timedelta(days=entries.DATE_PAST_DAYS) <= day <= today + timedelta(days=1):
            raise entries.EntryError(f"日期 {e.date} 太早或在未來（只能記 {entries.DATE_PAST_DAYS} 天內）")
        amount = ledger.parse_amount_minor(e.amount, e.currency, max_minor=settings.max_amount_minor)
    except entries.EntryError as exc:
        return respond(db, settings, ctx, _liff_error(settings, ctx, str(exc), "liff_entry"))
    except ledger.AmountError as exc:
        return respond(db, settings, ctx, _liff_error(settings, ctx, exc.message, "amount"))
    item = ledger.NewExpense(
        payer_member_id=payer, participant_ids=ids, amount_minor=amount, currency=e.currency,
        occurred_on=day.isoformat(), source="text", source_item_index=0,
        description=e.description or liff.DEFAULT_DESCRIPTION)
    return respond(db, settings, ctx, entries.commit_text(db, settings, ctx, roster, item))


def liff_edit(db: Database, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """〔✏️ 修改〕表單送出的「✏️ 修改 #N：…」（不用 @）：嚴格解析、不呼叫 LLM。
    權限、驗證、audit、重算分攤都跟打字「改 #N …」同一條路（_editable＋ledger.update_expense），
    身分是 webhook 的發訊者，不看訊息內容；只把跟現在不一樣的欄位送去改。"""
    seq = liff.edit_seq(raw)
    try:
        e = liff.parse_edit(raw)
    except liff.FormatError as exc:
        return respond(db, settings, ctx, _liff_error(settings, ctx, str(exc), "liff_format", seq))
    return write(db, settings, ctx, lambda conn: _apply_edit(conn, settings, ctx, e))


def _apply_edit(conn, settings: Settings, ctx: Ctx, e: liff.EditEntry) -> Reply:
    seq, f = e.seq, e.entry
    from .. import group_conf
    if not group_conf.trip_matches(conn, ctx.group_id, e.tr):     # 上一趟開的表單（§5.7a）：什麼都不改
        return Reply([group_conf.STALE_BUTTON], {"command": "liff_edit", "error": "stale_trip"})
    exp, err = _editable(conn, settings, ctx, seq, "修改")
    if err:
        err.result["command"] = "liff_edit"
        return err
    if exp["status"] != "active":
        return Reply([f"#{seq} 已刪除，不能修改"], {"command": "liff_edit", "error": "deleted"})
    if exp["kind"] == "repayment":
        return Reply([liff.REPAY_NO_FORM.format(seq=seq)], {"command": "liff_edit", "error": "repayment"})

    def bad(text: str) -> Reply:
        return _liff_error(settings, ctx, text, "liff_edit", seq)

    roster = entries.Roster(conn, ctx.group_id)
    max_split = roster.max_split(settings)
    by_label = {ledger.label(r): r for r in roster.active}
    current_payer = ledger.all_names(conn, ctx.group_id).get(exp["payer_member_id"])
    current_ids = sorted(r["member_id"] for r in conn.execute(
        "SELECT member_id FROM expense_shares WHERE expense_id=?", (exp["expense_id"],)))
    custom = ledger.is_special(ledger.load_split(exp["split_spec"]))
    changes: dict = {}
    participants = None
    if not is_supported(f.currency):                   # 支援清單（多幣別 §5.8）
        return bad(f"不支援的幣別 {f.currency}，請重新填表")
    try:
        amount = ledger.parse_amount_minor(f.amount, f.currency, max_minor=settings.max_amount_minor)
    except ledger.AmountError as exc:
        return bad(exc.message)
    try:
        day = date.fromisoformat(f.date).isoformat()
    except ValueError:
        return bad("日期格式不對，請重新填表")
    if amount != exp["amount_minor"]:
        changes["amount_minor"] = amount
    if f.currency != exp["currency"]:
        changes["currency"] = f.currency
    if day != exp["occurred_on"]:
        changes["occurred_on"] = day
    if f.description != liff.clean_description(exp["description"]):
        changes["description"] = f.description or None
    if f.payer != current_payer:                       # 付款人沒改：就算已停用也照留
        row = by_label.get(f.payer)
        if row is None:
            return bad(f"找不到啟用中的成員「{f.payer}」，請重新填表")
        changes["payer_member_id"] = row["member_id"]
    if not e.keep_split:
        if custom:                                     # 表單打開後這筆被改成自訂分攤：不默默改回平分
            return bad(f"#{seq} 現在是自訂分攤，表單不能改分法；請重新按〔✏️ 修改〕"
                       f"，或打字：改 #{seq} 分 阿明 100 我 小王")
        if f.splitters is None:
            if not roster.ready:
                return bad(entries.ROSTER_NOT_READY)
            ids = [r["member_id"] for r in roster.default]      # 「分：全部」＝預設名單
        else:
            ids = []
            for name in f.splitters:
                row = by_label.get(name)
                if row is None:
                    return bad(f"找不到啟用中的成員「{name}」，請重新填表")
                ids.append(row["member_id"])
            if len(set(ids)) != len(ids):
                return bad("分攤者重複，請重新填表")
        if sorted(ids) != current_ids:
            if not 1 <= len(ids) <= max_split:
                return bad(f"每筆限 1–{max_split} 人平分")
            participants = ids
    if not changes and participants is None:
        return entry_card(conn, settings, ctx, Reply([f"#{seq} 沒有變更"], {"command": "liff_edit", "seq_no": seq,
                                                                         "unchanged": True}),
                          seq, ("沒有變更", "#8C8C8C"))
    try:
        ledger.update_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, exp, changes, participants,
                              max_split=max_split, max_amount_minor=settings.max_amount_minor)
    except ledger.LedgerError as exc:
        return bad(str(exc))
    fields = [k for k in ("amount_minor", "currency", "occurred_on", "description", "payer_member_id")
              if k in changes] + (["participants"] if participants is not None else [])
    return edited_reply(conn, settings, ctx, seq, {"command": "liff_edit", "seq_no": seq, "fields": fields})
