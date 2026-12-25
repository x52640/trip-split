"""逐項分網頁送出的「🧾 逐項分 #N …」：誰吃了哪些品項 → 改這筆的分法。

選了什麼：照發訊者＋整段文字找他剛存的草稿（item_drafts）；LI-04 以前的網頁把代碼寫在訊息最後一行，照舊收。
兩種之後走同一段。身分是 webhook 的發訊者；訊息與草稿內容都不可信，全部照資料庫現況重驗，任何一步不過都不改。寫入走 ledger.update_expense
（跟打字改帳、修改表單同一條路）。
"""

from __future__ import annotations

from .. import currency, group_conf, item_drafts, item_split, ledger, liff
from ..config import Settings
from ..context import Ctx, Reply
from ..extractor import items as receipt_items
from .common import entry_card
from .expenses import _editable, edited_reply


def _refuse(settings: Settings, ctx: Ctx, seq: int, text: str, code: str) -> Reply:
    """錯誤文字＋〔重新開啟逐項分〕。旅程記號要先對過才能用：新連結會打開新旅程同編號的另一筆。"""
    from .. import flex
    url = liff.items_url(settings, ctx.group_id, seq)
    msg = flex.liff_reopen_message(text, url, flex.LIFF_ITEMS_LABEL) if settings.settle_flex else None
    texts = [text + (f"\n{flex.LIFF_ITEMS_LABEL}：{url}" if url and not msg else "")]
    return Reply(texts, {"command": "liff_items", "seq_no": seq, "error": code}, messages=[msg] if msg else None)


def liff_items(conn, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """呼叫端持有寫入交易（commands.write）。"""
    if not liff.has_items_code(raw):
        code = item_drafts.take(conn, ctx.group_id, ctx.user_id, raw)
        if code is None:                               # 別人複製貼上、手打、過期、用過
            seq = item_drafts.reopen_seq(conn, ctx.group_id, raw)
            if seq is not None:
                return _refuse(settings, ctx, seq, liff.ITEMS_NO_DRAFT, "no_draft")
            return Reply([liff.ITEMS_NO_DRAFT], {"command": "liff_items", "error": "no_draft"})
        raw = code
    try:
        e = liff.parse_items(raw)
    except liff.FormatError as exc:                    # 格式壞了就不知道是哪一趟的：不給連結
        return Reply([str(exc)], {"command": "liff_items", "error": "liff_format"})
    seq = e.seq
    if not group_conf.trip_matches(conn, ctx.group_id, e.tr):
        return Reply([group_conf.STALE_BUTTON], {"command": "liff_items", "error": "stale_trip"})
    exp, err = _editable(conn, settings, ctx, seq, "修改")
    if err:
        err.result["command"] = "liff_items"
        return err

    def bad(text: str, code: str) -> Reply:
        return _refuse(settings, ctx, seq, text, code)

    if exp["status"] != "active":                   # 先看這個：刪除也會換版本記號，重開網頁沒有用
        return Reply([f"#{seq} 已刪除，不能修改"], {"command": "liff_items", "error": "deleted"})
    if e.ver != liff.edit_version(exp, liff.edit_names(conn, ctx.group_id, exp)):
        return bad(liff.ITEMS_STALE.format(seq=seq), "stale_version")
    if ledger.items_source(conn, ctx.group_id, exp) is None:       # 重開網頁也一樣不能分：不給連結
        return Reply([liff.ITEMS_NO_SOURCE.format(seq=seq)], {"command": "liff_items", "error": "no_source"})
    loaded = receipt_items.load_items(exp)
    if loaded is None:
        return bad(f"還沒有 #{seq} 的收據品項，請重新開啟逐項分", "no_items")
    read, ok = loaded
    if not ok:
        return bad(liff.ITEMS_MISMATCH, "mismatch")

    rows = receipt_items.item_rows(read)
    current_ids = sorted(r["member_id"] for r in conn.execute(
        "SELECT member_id FROM expense_shares WHERE expense_id=?", (exp["expense_id"],)))
    current_split = ledger.load_split(exp["split_spec"])
    allowed = ledger.active_ids(conn, ctx.group_id) | set(current_ids)
    if any(not 1 <= i <= len(rows) for i in e.picks) or any(m not in allowed for who in e.picks.values() for m in who):
        return bad("品項或成員對不上（可能有人剛被停用），這次沒有修改，請重新開啟逐項分", "bad_picks")
    pool = item_split.pool_of(current_split, allowed, current_ids)
    items = [{"n": n, "a": a, "m": item_split.normalize_picks(e.picks.get(i, ()), pool)}
             for i, (n, a) in enumerate(rows, 1)]
    ids, split = item_split.item_split(exp["amount_minor"], exp["payer_member_id"], items, pool,
                                       currency.unit(exp["currency"]))
    if not ledger.split_changed(ids, split, current_ids, current_split):
        return entry_card(conn, settings, ctx, Reply([f"#{seq} 沒有變更"], {"command": "liff_items", "seq_no": seq,
                                                                         "unchanged": True}),
                          seq, ("沒有變更", "#8C8C8C"))
    try:                                               # 新加進來的人、人數上限照改帳原本的檢查
        ledger.update_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, exp, {}, ids,
                              max_split=group_conf.max_split(conn, settings, ctx.group_id), split=split,
                              max_amount_minor=settings.max_amount_minor)
    except ledger.LedgerError as exc:
        return bad(str(exc), "split")
    return edited_reply(conn, settings, ctx, seq, {"command": "liff_items", "seq_no": seq, "fields": ["participants"]})
