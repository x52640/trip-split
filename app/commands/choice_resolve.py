"""待選問題（按鈕或打字回答）。"""

from __future__ import annotations

from .. import inline_add, learn, ledger
from ..config import Settings
from ..context import Ctx, Reply, close_job, ensure_open, respond
from ..db import Database

from .common import _sender_ok
from .repayment import record_repay
from .command_lines import run_lines
from . import family


def typed_choice(db: Database, settings: Settings, ctx: Ctx, text: str):
    from .. import choices
    with db.read() as conn:
        # 第二段重跑的原句（ctx.resume）不是在回答，不接續
        going = inline_add.interrupted(conn, ctx) if ctx.resume is None else None
        row = inline_add.reopened(conn, choices.latest_open(conn, ctx.group_id, ctx.user_id or ""))
    if going is not None:
        return resolve_choice(db, settings, ctx, going, inline_add.OPT_GO)
    if row is None:
        return None
    opt = choices.typed_option(row, text)
    if opt is None:
        return None
    return resolve_choice(db, settings, ctx, row["choice_id"], opt)


def resolve_choice(db: Database, settings: Settings, ctx: Ctx, token: str, opt: str):
    """選了之後：取消／合併／分開／幣別 → 交易內記帳並結束事件；成員（規則路徑的新增卡）→
    inline_add.RuleRerun（重跑原句）；模型路徑 → learn.Resolved。"""
    import dataclasses
    import json
    from .. import choices
    from ..entries import (Ask, _Abort, ask_reply, commit_items, image_queue, items_reply, receipt_ask, recent_pick,
                          recent_receipt)
    try:
        with db.write() as conn:
            ensure_open(conn, ctx, settings)
            row = choices.get(conn, ctx.group_id, token)
            if (card := inline_add.reopened(conn, row)) is not row:     # 上次按下沒記到：照原本那張卡再按一次
                inline_add.drop_next(conn, json.loads(row["payload"]))
                row = card
            if row is not None and row["kind"] == inline_add.GO_KIND:
                # 「接著記這筆」（記帳當下加人的第二段；含第一段做完就重啟、同一個按鈕事件重新排到）
                out = inline_add.go_press(conn, settings, ctx, row, opt)
                if isinstance(out, Reply):
                    close_job(conn, ctx, out)
                return out
            if row is not None and row["kind"] == family.ASK_KIND and row["user_id"] != (ctx.user_id or ""):
                err = family.ONLY_SENDER          # 新增卡：按的人會成為負責人 → 只有發的人能按（管理員也不行）
            elif row is not None and row["kind"] in (inline_add.KIND, inline_add.RULE_KIND) \
                    and row["user_id"] != (ctx.user_id or ""):
                err = inline_add.ONLY_ASKER       # 記帳當下的新增卡（模型／規則路徑）：同上（不沿用管理員可代選）
            else:
                err = choices.check(row, settings, ctx, opt)
            if err:
                reply = Reply([err], {"choice": row["kind"] if row else None, "error": "choice"})
                close_job(conn, ctx, reply)
                return reply
            payload = json.loads(row["payload"])
            kind = row["kind"]
            if opt == "skip":                             # 好幾張排隊（image_queue）：這張不記，接著出下一題
                choices.close(conn, row, "cancelled")
                done = Reply([image_queue.skipped(payload.get("n"))], {"choice": kind, "opt": opt})
                reply = image_queue.after(conn, settings, _as_creator(ctx, row), payload, done)
                close_job(conn, ctx, reply)
                return reply
            if opt == "cancel":
                choices.close(conn, row, "cancelled")
                reply = Reply(["好，已取消" + ("" if kind in ("command", family.ASK_KIND) else "，沒有記帳")],
                              {"choice": kind, "opt": opt})
                close_job(conn, ctx, reply)
                return reply
            if kind == inline_add.KIND:                   # 記帳當下的新增卡：第一段／是名單上的某某／一個一個問
                out = inline_add.press(conn, settings, ctx, row, payload, opt)
                if isinstance(out, Reply):
                    out.result.update(choice=kind, opt=opt)
                    close_job(conn, ctx, out)
                return out
            if kind == inline_add.RULE_KIND:              # 規則路徑的新增卡：加入／是名單上的某某／照現在的名單記這筆
                out = inline_add.rule_press(conn, settings, ctx, row, payload, opt)
                if isinstance(out, Reply):
                    out.result.update(choice=kind, opt=opt)
                    close_job(conn, ctx, out)
                return out
            if kind in ("list", "currency") and (mid := _image_of(kind, payload)) \
                    and (gone := image_queue.gone_text(conn, ctx, {"n": payload.get("n"), "image": mid})):
                # 收據的清單／幣別題：寫入交易內先重查原圖（在合併上限之類的檢查之前）——出題後被別人記走或被清掉
                # → 不寫任何一筆（不只寫一部分）、關題、回說明；排隊中 → 接著出下一題（記帳者、持有人＝原發話者）
                choices.close(conn, row, "done")
                reply = Reply([gone], {"choice": kind, "opt": opt, "error": "image_gone"})
                reply = image_queue.after(conn, settings, _as_creator(ctx, row), payload, reply)
                close_job(conn, ctx, reply)
                return reply
            if kind == "list" and opt == "merge" and (block := _merge_blocked(conn, settings, ctx, payload)):
                reply = Reply([block], {"choice": kind, "error": "merge_too_large"})   # 不關題：還能選「分開記」
                close_job(conn, ctx, reply)
                return reply
            if not choices.close(conn, row, "done"):
                reply = Reply(["這題已經處理過了"], {"choice": kind, "error": "choice"})
                close_job(conn, ctx, reply)
                return reply
            if kind == recent_receipt.KIND:               # 傳完圖直接打字的卡（Q5）：引用那張圖重跑原句，或照文字意圖記
                return recent_receipt.press(ctx, row, payload, opt)
            if kind == "multi":
                return _resolve_multi(conn, settings, ctx, row, payload, opt)
            if kind == recent_pick.KIND:                  # 記最近 N 張＋每人金額／總額：照這句記選的那一張（Q3）
                reply = recent_pick.press(conn, settings, ctx, row, payload, opt)
                reply.result.setdefault("choice", kind)
                reply.result["opt"] = opt
                close_job(conn, ctx, reply)
                return reply
            if kind == receipt_ask.KIND:                  # 收據分攤提問卡：圖還能用才照按鈕的完整帳寫入
                reply = receipt_ask.press(conn, settings, ctx, row, payload, opt)
                reply.result.setdefault("choice", kind)      # 接著出了下一題 → 留下一題的
                reply.result["opt"] = opt
                close_job(conn, ctx, reply)
                return reply
            if kind == family.ASK_KIND:                   # 新增卡〔加入…〕：照現況重驗（權限、名字、上限）再加
                reply = family.press(conn, settings, ctx, payload, opt)
                reply.result.update(choice=kind, opt=opt)
                close_job(conn, ctx, reply)
                return reply
            if kind == "repay":
                reply = _resolve_repay(conn, settings, ctx, row, payload, opt)
                close_job(conn, ctx, reply)
                return reply
            if kind == "options":                         # 語義不明的選項：記住（發問者本人選的才記）→ 照一般意圖跑
                full = payload["resolved"][opt]
                label = dict(payload["options"])[opt]
                learned = None
                if ctx.user_id == row["user_id"]:
                    learned = learn.learn(conn, settings, ctx, payload["llm_text"], payload["sender"], full,
                                          payload["choices"])
                learn.log_event(settings, "chosen", text=payload["llm_text"], choice=label,
                                resolved=learn.describe(full), learned=learned is not None)
                return learn.Resolved(learn.resolved_ctx(ctx, payload["text"], row["user_id"], payload["mentions"]),
                                      full, said_at=payload.get("said_at"))
            if kind == "ask":                             # 記帳提問的答案按鈕（§7.5）：用原句跑一般記帳路徑（不學習）
                from .. import clarify
                clarify.forget_text(conn, ctx.group_id, row["user_id"], payload["text"])
                return learn.Resolved(learn.resolved_ctx(ctx, payload["text"], row["user_id"], payload["mentions"]),
                                      payload["resolved"][opt],
                                      amount_confirmed=opt in (payload.get("confirmed") or []),
                                      said_at=payload.get("said_at"),
                                      answer=dict(payload["options"])[opt])
            if kind == "command":                         # 執行：用發問者身分、同一套指令函式（權限、驗證照舊）
                as_creator = dataclasses.replace(ctx, user_id=row["user_id"], mentions=payload["mentions"],
                                                 quoted_id=None)
                reply = run_lines(conn, settings, as_creator, payload["lines"], model=bool(payload.get("model")))
                close_job(conn, ctx, reply)
                return reply
            # 收據的清單／幣別題：記帳者、下一題的持有人都是原發話者（管理員代按也一樣；付款人照題目存的帳）
            as_creator = _as_creator(ctx, row)
            if kind == "list":
                try:
                    planned = choices.list_items(payload, opt)
                except ledger.LedgerError as exc:       # 含指定金額的分法不能分開記：不記、題目留著
                    raise _Abort(str(exc)) from None
                if not payload["currency"]:             # 一題答完又要問（幣別）：新題繼續帶著後面排隊的圖
                    reply = ask_reply(conn, settings, as_creator, Ask("currency", image_queue.carry(
                        {"items": [choices.item_dict(i, n) for i, n in planned],
                         **({"foreign": payload["foreign"]} if payload.get("foreign") else {})}, payload)))
                    close_job(conn, ctx, reply)
                    return reply
            else:   # currency
                planned = [(dataclasses.replace(i, currency=opt), n)
                           for i, n in (choices.item_from(d) for d in payload["items"])]
                for item, _ in (x for x in planned if x[0].split):
                    # 帳帶著分法（指定金額、份數）：照選的幣別重驗（零小數幣別的指定金額不能有小數）；
                    # 不合 → 整個交易 rollback，題目留著（可以改選別的幣別；image-custom-split §5.2）
                    try:
                        ledger.validate_amounts(opt, item.amount_minor, item.split, settings.max_amount_minor)
                        ledger.check_split(item.amount_minor, item.participant_ids, item.split, opt)
                    except ledger.LedgerError as exc:
                        raise _Abort(f"記成 {opt} 不行：{exc}。可以改選別的幣別，或重新引用照片寫分法") from None
            created, cards, seq_nos, blocks = commit_items(conn, settings, as_creator, planned)
            reply = items_reply(settings, created, cards, seq_nos, blocks)
            reply.result.update(choice=kind, opt=opt)
            reply = image_queue.after(conn, settings, as_creator, payload, reply)   # 後面還有排隊 → 接著出下一題
            close_job(conn, ctx, reply)
            return reply
    except _Abort as exc:
        return respond(db, settings, ctx, Reply([str(exc)], {"error": "ledger"}))


def _image_of(kind: str, payload: dict) -> str | None:
    """收據的清單／幣別題是哪張圖（帳上的 image_message_id；分開記只有第一筆連圖）；文字記帳的幣別題 → None。"""
    items = [payload["base"]] if kind == "list" else payload.get("items") or []
    return next((d["item"].get("image_message_id") for d in items if d["item"].get("image_message_id")), None)


def _as_creator(ctx: Ctx, row) -> Ctx:
    """用發問者（原發話者）的身分：管理員代按時記帳者、下一題的持有人都不換成按的人。"""
    import dataclasses
    return dataclasses.replace(ctx, user_id=row["user_id"], mentions=[], quoted_id=None)


def _resolve_multi(conn, settings: Settings, ctx: Ctx, row, payload: dict, opt: str) -> Reply:
    """一句話多筆：all_k／me_k 補上第 k 筆的分攤者後重出預覽；confirm → 同一個交易寫入全部。"""
    import dataclasses
    from .. import choices, ledger
    from ..entries import Roster, commit_items, items_reply
    from ..intent import multi_preview
    if opt == "confirm":
        planned = []
        for d in payload["items"]:
            item, notes = choices.item_from(d)
            if item.participant_ids == [item.payer_member_id]:
                notes.append("自己負擔（不影響誰欠誰，只算進花費總額）")
            planned.append((item, notes))
        created, cards, seq_nos, blocks = commit_items(conn, settings, ctx, planned)
        reply = items_reply(settings, created, cards, seq_nos, blocks)
        reply.result.update(choice="multi", opt=opt)
        close_job(conn, ctx, reply)
        return reply
    if opt.startswith("cur_"):                       # 幣別題：全部記成選的幣別（不支援的幣別＝不換算），再出一次預覽
        code = payload.pop("foreign", None)
        payload.pop("ask", None)
        chosen = opt[4:]
        items = []
        for d in payload["items"]:
            item, notes = choices.item_from(d)
            try:                                     # 選了的幣別金額不合（例：日圓有小數）→ 整筆 rollback、題目留著
                ledger.validate_amounts(chosen, item.amount_minor, item.split, settings.max_amount_minor)
            except ledger.LedgerError as exc:
                from ..entries import _Abort
                raise _Abort(f"{item.description or '這筆'}：{exc}") from None
            if code:
                notes.append(f"原本寫的是 {code}，依你的選擇記成 {chosen}（沒有換算）")
            items.append(choices.item_dict(dataclasses.replace(item, currency=chosen), notes))
        payload["items"] = items
        payload.pop("options", None)
        reply = multi_preview(conn, settings, ctx, payload)
        close_job(conn, ctx, reply)
        return reply
    k = int(opt.split("_")[1])
    roster = Roster(conn, ctx.group_id)
    item, item_notes = choices.item_from(payload["items"][k])
    if opt.startswith("all_"):
        # 〔全部分〕＝預設名單；按下時重驗名單確認（出卡之後名單可能被撤銷確認）：沒確認 → 整個交易 rollback，
        # 題目留著（確認名單後可以再按，或改按〔只有我〕）
        if not roster.ready:
            from ..entries import ROSTER_NOT_READY, _Abort
            raise _Abort(ROSTER_NOT_READY)
        ids = [r["member_id"] for r in roster.default]
    else:
        ids = [payload["sender"]]
    payload["items"][k] = choices.item_dict(dataclasses.replace(item, participant_ids=ids), item_notes)
    payload["unresolved"] = [i for i in payload["unresolved"] if i != k]
    payload.pop("options", None)
    reply = multi_preview(conn, settings, ctx, payload)
    close_job(conn, ctx, reply)
    return reply


def _resolve_repay(conn, settings: Settings, ctx: Ctx, row, payload: dict, opt: str) -> Reply:
    """還款卡：ok／repay → 跟打字「還款 X 給 Y N」同一個寫入函式（用發問者身分）；expense → 一般記帳（代墊）；
    p<id>／q<id> → 補上還錢／收錢的人：都齊了就直接登記（還款或記帳不確定 → 再出二選一卡）。"""
    import dataclasses
    from ..entries import NOT_REGISTERED, commit_items, items_reply
    from ..intent import repay_card
    as_creator = dataclasses.replace(ctx, user_id=row["user_id"], mentions=[], quoted_id=None)
    if opt.startswith("cur_"):                      # 幣別（§5.5）：選了之後金額照該幣別驗；不合 → rollback、題目留著
        from ..entries import _Abort
        try:
            ledger.validate_amounts(opt[4:], payload["amount_minor"], None, settings.max_amount_minor)
        except ledger.LedgerError as exc:
            raise _Abort(str(exc)) from None
        payload = {k: v for k, v in payload.items() if k != "options"}
        payload["currency"] = opt[4:]
    elif opt[0] in "pq" and opt[1:].isdigit():
        payload = {k: v for k, v in payload.items() if k != "options"}
        payload["payer" if opt[0] == "p" else "payee"] = int(opt[1:])
    if opt.startswith("cur_") or (opt[0] in "pq" and opt[1:].isdigit()):   # 補齊了就直接登記；還缺 → 再出卡
        if payload["payer"] is None or payload["payee"] is None or payload["ambiguous"] \
                or not payload.get("currency"):
            return repay_card(conn, settings, as_creator, payload)
        opt = "ok"
    if opt == "expense":
        if not _sender_ok(conn, settings, as_creator):
            return Reply([NOT_REGISTERED], {"error": "not_registered"})
        item = ledger.NewExpense(payload["payer"], [payload["payee"]], payload["amount_minor"], payload["currency"],
                                 payload["date"], "text", 0, description=payload.get("description"))
        created, cards, seq_nos, blocks = commit_items(conn, settings, as_creator, [(item, [])])
        reply = items_reply(settings, created, cards, seq_nos, blocks)
        reply.result.update(choice="repay", opt=opt)
        return reply
    reply = record_repay(conn, settings, as_creator, payload["payer"], payload["payee"], payload["amount_minor"],
                         payload["currency"], payload.get("date"))
    reply.result.update(choice="repay", opt=opt)
    return reply


def _merge_blocked(conn, settings: Settings, ctx: Ctx, payload: dict) -> str | None:
    """收據清單選「合併」：合併後的那一筆，只要「接下來能被接受的任何一個幣別」過得了寫入驗證（上限＋零小數）
    就放行；全部不行才在關掉清單問題之前擋下，讓使用者還能選「分開記」（codex review A 第 3 次、C 第 1 次）。
    候選幣別：已定 → 只有它；不支援（OTHER）→ 記成預設幣別／TWD；讀不到 →「看不出幣別」可打字回答任何支援幣別。"""
    from .. import choices
    from .. import currency as cur
    from ..entries import foreign_targets
    total = sum(x["amount_minor"] for x in payload["lines"])
    split = choices.item_from(payload["base"])[0].split
    if payload.get("currency"):
        codes = [payload["currency"]]
    elif payload.get("foreign"):
        codes = foreign_targets(settings.default_currency)
    else:
        codes = list(cur.CODES)
    errors = []
    for c in codes:
        try:
            ledger.validate_amounts(c, total, split, settings.max_amount_minor)
            return None
        except ledger.LedgerError as exc:
            errors.append(str(exc))
    if len(codes) == 1:
        return f"合併成一筆不行：{errors[0]}；請選「分開記」"
    if payload.get("foreign"):
        caps = "、".join(cur.format_money(c, cur.max_minor(c, settings.max_amount_minor)) for c in codes)
        return f"合併後 {cur.format_amount(None, total)} 超過每筆上限（{caps}），請選「分開記」"
    return f"合併後 {cur.format_amount(None, total)} 超過每筆上限，請選「分開記」"
