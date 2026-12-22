"""LIFF 記帳表單送出的「📝 記帳：…」（M4c）與記帳卡〔✏️ 修改〕表單送出的「✏️ 修改 #N：…」。"""

from __future__ import annotations

from datetime import date, timedelta

from .. import entries, ledger, liff
from ..config import Settings
from ..currency import is_supported
from ..context import Ctx, Reply, close_job, ensure_open, local_date, respond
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


def _read_split(segments: tuple[str, ...], lookup, is_name, currency: str, settings: Settings
                ) -> tuple[list[int], dict | None]:
    """「分：」的每人一段 →（分攤者, 分攤規格）（image-custom-split §5.1）。lookup(名字) → member_id；找不到丟 EntryError。
    指定金額照表單送出的幣別驗（不是這筆原本的幣別）。名字對到之後的規則由呼叫端用 ledger.check_split 驗（§5.0）。"""
    ids: list[int] = []
    fixed: dict[int, int] = {}
    weights: dict[int, int] = {}
    for seg in segments:
        part = liff.read_part(seg, is_name)     # 整段是名字（含同名、對不到唯一一人）→ 不往下拆，lookup 回同名錯誤
        mid = lookup(part.name)
        ids.append(mid)
        if part.amount is not None:
            try:
                fixed[mid] = ledger.parse_amount_minor(part.amount, currency, max_minor=settings.max_amount_minor)
            except ledger.AmountError as exc:
                raise entries.EntryError(f"{part.name} 的金額：{exc.message}，請重新填表") from None
        elif part.weight is not None:
            weights[mid] = part.weight
    if len(set(ids)) != len(ids):
        raise entries.EntryError("分攤者重複，請重新填表")
    return ids, ledger.person_split(ids, fixed, weights)


def _read_payers(segments: tuple[str, ...], lookup, is_name, currency: str, total: int, settings: Settings
                 ) -> list[tuple[int, int]]:
    """不只一人付（MP-04）：「付：」的每人一段 → [(付款人, 他付的金額)]，照訊息的順序。
    訊息內容不可信，全部重驗：每段都要有金額（大於 0、照幣別的小數）、不重複、加總＝總額。"""
    paid: list[tuple[int, int]] = []
    for seg in segments:
        part = liff.read_part(seg, is_name)     # 同「分：」：整段是名字（「John 2000」）→ 不往下拆＝沒寫金額
        mid = lookup(part.name)
        if part.amount is None:
            raise entries.EntryError(f"{part.name} 沒有寫付多少，請重新填表")
        try:
            paid.append((mid, ledger.parse_amount_minor(part.amount, currency, max_minor=settings.max_amount_minor)))
        except ledger.AmountError as exc:
            raise entries.EntryError(f"{part.name} 付的金額：{exc.message}，請重新填表") from None
    if len({m for m, _ in paid}) != len(paid):
        raise entries.EntryError("付款人重複，請重新填表")
    if (got := sum(v for _, v in paid)) != total:
        raise entries.EntryError(f"每個人付的加起來 {ledger.format_amount(currency, got)}，"
                                 f"跟總額 {ledger.format_amount(currency, total)} 不同，請重新填表")
    return paid


def _commit_payers(db: Database, settings: Settings, ctx: Ctx, items: list[ledger.NewExpense]) -> Reply:
    """一位付款人一筆，同一個交易：任何一筆不過 → 全部不記，回錯誤卡。重送：ensure_open 擋（同 commit_text）。"""
    try:
        with db.write() as conn:
            ensure_open(conn, ctx, settings)
            reply = entries.items_reply(settings, *entries.commit_items(conn, settings, ctx, [(i, []) for i in items]))
            close_job(conn, ctx, reply)
            return reply
    except entries._Abort as exc:
        return _liff_error(settings, ctx, f"{exc}，請重新填表", "liff_entry")


def liff_entry(db: Database, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """表單送出的「📝 記帳：…」（不用 @）：嚴格解析、成員照名字精確比對、不呼叫 LLM；
    寫入跟文字記帳同一條路（entries.commit_text：同驗證、同交易、audit、webhook 重送不重複）。
    不只一人付（MP-04）→ 一位付款人記一筆，其他欄位都相同（_commit_payers）。"""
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
        payer = member(e.payer) if not e.payers else None
        if not is_supported(e.currency):               # 支援清單（多幣別 §5.8）；指定金額要照幣別驗，先看
            raise entries.EntryError(f"不支援的幣別 {e.currency}，請重新填表")
        split = None
        if e.splitters is None:
            if not roster.ready:
                raise entries.EntryError(entries.ROSTER_NOT_READY)
            ids = [r["member_id"] for r in roster.default]      # 「分：全部」＝預設名單
        else:
            ids, split = _read_split(e.splitters, member, lambda n: n in by_label, e.currency, settings)
        max_split = roster.max_split(settings)
        if not 1 <= len(ids) <= max_split:
            raise entries.EntryError(f"每筆限 1–{max_split} 人平分")
        try:
            day = date.fromisoformat(e.date)
        except ValueError:
            raise entries.EntryError("日期格式不對，請重新填表") from None
        if not today - timedelta(days=entries.DATE_PAST_DAYS) <= day <= today + timedelta(days=1):
            raise entries.EntryError(f"日期 {e.date} 太早或在未來（只能記 {entries.DATE_PAST_DAYS} 天內）")
        amount = ledger.parse_amount_minor(e.amount, e.currency, max_minor=settings.max_amount_minor)
        if e.payers:
            if split and split["portions"]:
                raise entries.EntryError("不只一人付的時候只能平分或照份數分，請重新填表")
            paid = _read_payers(e.payers, member, lambda n: n in by_label, e.currency, amount, settings)
        else:
            paid = [(payer, amount)]
        for _, part in paid:
            ledger.check_split(part, ids, split, e.currency)      # 共用分法驗證（§5.0）：錯誤照表單錯誤卡回
    except entries.EntryError as exc:
        return respond(db, settings, ctx, _liff_error(settings, ctx, str(exc), "liff_entry"))
    except ledger.AmountError as exc:
        return respond(db, settings, ctx, _liff_error(settings, ctx, exc.message, "amount"))
    except ledger.LedgerError as exc:
        return respond(db, settings, ctx, _liff_error(settings, ctx, f"{exc}，請重新填表", "liff_split"))
    items = [ledger.NewExpense(
        payer_member_id=mid, participant_ids=ids, amount_minor=part, currency=e.currency,
        occurred_on=day.isoformat(), source="text", source_item_index=i,
        description=e.description or liff.DEFAULT_DESCRIPTION, split=split) for i, (mid, part) in enumerate(paid)]
    reply = (_commit_payers(db, settings, ctx, items) if e.payers
             else entries.commit_text(db, settings, ctx, roster, items[0]))
    return respond(db, settings, ctx, reply)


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
    names = liff.edit_names(conn, ctx.group_id, exp)
    # 版本記號（image-custom-split §5.1）：表單開著時這筆被改過、確認或刪除過、或名字對到的人變了 → 什麼都不改
    # （「分：不變」也比）。在寫入的同一個交易裡比對。舊表單沒帶 → 照舊（下面的自訂分攤保護）。
    if e.ver is not None and e.ver != liff.edit_version(exp, names):
        return _stale_edit(settings, ctx, seq)
    if exp["status"] != "active":
        return Reply([f"#{seq} 已刪除，不能修改"], {"command": "liff_edit", "error": "deleted"})
    if exp["kind"] == "repayment":
        return Reply([liff.REPAY_NO_FORM.format(seq=seq)], {"command": "liff_edit", "error": "repayment"})

    def bad(text: str) -> Reply:
        return _liff_error(settings, ctx, text, "liff_edit", seq)

    def member(name: str) -> int:
        mid = names.get(name, 0)
        if mid is None:
            raise entries.EntryError(f"有兩位成員都叫「{name}」，請重新按〔✏️ 修改〕")
        if not mid:
            raise entries.EntryError(f"找不到啟用中的成員「{name}」，請重新填表")
        return mid

    roster = entries.Roster(conn, ctx.group_id)
    max_split = roster.max_split(settings)
    current_ids = sorted(r["member_id"] for r in conn.execute(
        "SELECT member_id FROM expense_shares WHERE expense_id=?", (exp["expense_id"],)))
    current_split = ledger.load_split(exp["split_spec"])
    custom = ledger.is_special(current_split)
    changes: dict = {}
    participants = split = None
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
    try:
        payer = member(f.payer)                        # 付款人沒換：就算已停用也照留（§5.0 的表）
        if payer != exp["payer_member_id"]:
            changes["payer_member_id"] = payer
        if not e.keep_split:
            if custom and e.ver is None:               # 舊表單（沒帶版本記號）：表單打開後這筆被改成自訂分攤，不默默改回平分
                return bad(f"#{seq} 現在是自訂分攤，表單不能改分法；請重新按〔✏️ 修改〕"
                           f"，或打字：改 #{seq} 分 阿明 100 我 小王")
            if f.splitters is None:
                if not roster.ready:
                    return bad(entries.ROSTER_NOT_READY)
                ids, new_split = [r["member_id"] for r in roster.default], None     # 「分：全部」＝預設名單
            else:
                ids, new_split = _read_split(f.splitters, member, lambda n: n in names, f.currency, settings)
            # 分法有沒有變：比人、金額、份數、rest，不只比名單（§5.1）
            if ledger.split_key(ids, new_split) != ledger.split_key(current_ids, current_split):
                participants, split = ids, new_split
    except entries.EntryError as exc:
        return bad(str(exc))
    if not changes and participants is None:
        return entry_card(conn, settings, ctx, Reply([f"#{seq} 沒有變更"], {"command": "liff_edit", "seq_no": seq,
                                                                         "unchanged": True}),
                          seq, ("沒有變更", "#8C8C8C"))
    try:                                               # 總額、幣別、付款人、分法同一次驗、一起改（§5.1）
        ledger.update_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, exp, changes, participants,
                              max_split=max_split, split=split, max_amount_minor=settings.max_amount_minor)
    except ledger.LedgerError as exc:
        return bad(str(exc))
    fields = [k for k in ("amount_minor", "currency", "occurred_on", "description", "payer_member_id")
              if k in changes] + (["participants"] if participants is not None else [])
    return edited_reply(conn, settings, ctx, seq, {"command": "liff_edit", "seq_no": seq, "fields": fields})


def _stale_edit(settings: Settings, ctx: Ctx, seq: int) -> Reply:
    """版本記號不符：「#12 在你打開表單之後被改過，請重新打開修改」＋〔重新開啟修改〕（開回同一筆的修改表單）。"""
    from .. import flex
    text = liff.EDIT_STALE.format(seq=seq)
    url = liff.edit_url(settings, ctx.group_id, seq)
    msg = flex.liff_reopen_message(text, url) if settings.settle_flex else None
    texts = [text + (f"\n{flex.LIFF_REOPEN_LABEL}：{url}" if url and not msg else "")]
    return Reply(texts, {"command": "liff_edit", "seq_no": seq, "error": "stale_version"},
                 messages=[msg] if msg else None)
