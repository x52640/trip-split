"""待選問題（按鈕回答）：多筆清單、幣別、打錯名字、需要確認。"""

from __future__ import annotations

import re

from .. import ledger
from ..config import Settings
from ..context import Ctx, Reply, ensure_open
from ..db import Database
from ..ledger import NewExpense
from .. import currency as cur_tbl
from .foreign import _foreign_money, foreign_card, unknown_choices
from .model import Ask, UnknownMember
from .roster import Roster, aliases_of


def _split_text(roster: Roster, payer: int, ids: list[int], item: NewExpense | None = None) -> list[str]:
    if item is not None and item.split and item.amount_minor:   # 指定金額分攤：列出每人多少
        shares = ledger.item_shares(item)
        return [f"付款人：{roster.label(payer)}",
                "分攤：" + "、".join(f"{roster.label(m)} {cur_tbl.format_amount(item.currency or None, v)}"
                                     for m, v in shares)]
    everyone = sorted(ids) == sorted(r["member_id"] for r in roster.active)
    who = f"全部 {len(ids)} 人" if everyone else "、".join(roster.label(i) for i in ids)
    return [f"付款人：{roster.label(payer)}", f"分攤：{who}"]


def ask_reply(conn, settings: Settings, ctx: Ctx, ask: Ask) -> Reply:
    """建立待選問題＋卡片（呼叫端持有交易）。已經知道的付款人／分法直接顯示，不再問。"""
    from .. import choices
    roster = Roster(conn, ctx.group_id)
    pl = ask.payload
    if ask.kind == "list":
        base, _ = choices.item_from(pl["base"])
        cur = pl["currency"]
        total = sum(x["amount_minor"] for x in pl["lines"])
        title = f"🧾 這張圖有 {len(pl['lines'])} 筆消費"
        read = choices.list_card_lines(pl, cur) + _split_text(roster, base.payer_member_id, base.participant_ids)
        question = "要合併成一筆，還是分開記？"
        merge = f"合併成一筆 {choices.money(cur, total)}"
        if len(merge) > 20:                                  # 按鈕字數上限 20：數字不能被截掉
            merge = f"合併 {choices.money(cur, total)}"
        options = [("merge", merge), ("split", f"分開記 {len(pl['lines'])} 筆"),
                   ("cancel", "取消")]
        hint = "也可以打：@我 合併／@我 分開／@我 取消"
    elif ask.kind == "currency" and pl.get("foreign"):
        items = [choices.item_from(d)[0] for d in pl["items"]]
        read = [f"{it.merchant or it.description or '這筆'}：{_foreign_money(pl['foreign'], it.amount_minor)}"
                for it in items]
        read += _split_text(roster, items[0].payer_member_id, items[0].participant_ids, items[0])
        title, question, options, hint = foreign_card(pl["foreign"], [it.amount_minor for it in items],
                                                      settings.default_currency)
    elif ask.kind == "currency":
        # 兩種：寫了單獨 $／¥、或模型回報的幣別核對不到原文 → 問 choices 這幾個（§5.5）；
        # 收據讀不到幣別 →「看不出幣別」：預設／結算／用過的幣別按鈕，打字回答接受任何支援幣別（any）
        items = [choices.item_from(d)[0] for d in pl["items"]]
        if not pl.get("choices"):
            pl = {**pl, "choices": unknown_choices(conn, settings, ctx.group_id), "any": True}
        title = "💱 看不出幣別" if pl.get("any") else "💱 是哪個幣別？"
        read = [f"{it.merchant or it.description or '這筆'}：{cur_tbl.format_amount(None, it.amount_minor)}" for it in items]
        read += _split_text(roster, items[0].payer_member_id, items[0].participant_ids, items[0])
        question = pl.get("question") or "這是哪個幣別？"
        options = [(c, cur_tbl.label(c)) for c in pl["choices"]] + [("cancel", "取消")]
        hint = ("也可以打幣別回答，例：@我 日圓／@我 取消" if pl.get("any")
                else f"也可以打：{'／'.join(f'@我 {c}' for c in pl['choices'])}／@我 取消")
    elif ask.kind == "member":
        title = f"👤 找不到成員「{pl['name']}」"
        read = [f"你剛剛說：{pl['shown']}"]
        question = "你是指誰？"
        options = [(f"m{c['id']}", c["name"]) for c in pl["candidates"]] + [("cancel", "取消")]
        hint = "也可以直接打名字，例：@我 " + pl["candidates"][0]["name"]
    else:   # clarify
        title = "❓ 需要確認"
        read = [pl["reason"].removeprefix("需要確認：")]
        question = "請照這個格式重打一次"
        options = [("cancel", "取消")]
        hint = "例：" + pl["example"]
    token = choices.create(conn, ctx, ask.kind, pl, options)
    text = "\n".join([title, *read, question, hint])
    reply = Reply([text], {"choice": ask.kind, "choice_id": token})
    from ..flex import choice_quick
    reply.quick = choice_quick(token, options)
    if settings.settle_flex:
        from .. import flex
        msg = flex.choice_message(title, read, question, options, token,
                                  note=hint if ask.kind in ("clarify", "member", "currency") else None)
        if msg is not None:
            reply.messages = [msg]
    return reply


def foreign_choice(db: Database, settings: Settings, ctx: Ctx, item: NewExpense, code: str,
                   notes: list[str] | None = None) -> Reply:
    """文字記帳寫了不支援的幣別（ZAR 之類）：不記帳，回按鈕「記成 預設幣別 18／記成 TWD 18／取消」（不換算）。"""
    from ..choices import item_dict
    notes = list(notes or []) + [f"原本寫的是 {_foreign_money(code, item.amount_minor)}，依你的選擇記帳（沒有換算）"]
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        return ask_reply(conn, settings, ctx, Ask("currency", {"items": [item_dict(item, notes)], "foreign": code}))


def currency_choice(db: Database, settings: Settings, ctx: Ctx, item: NewExpense, codes: tuple[str, ...],
                    question: str | None = None) -> Reply:
    """幣別有歧義（單獨 $／¥、模型回報的幣別核對不到原文；§5.5）：不記帳，按鈕問是哪個幣別（＋取消）。"""
    from ..choices import item_dict
    payload = {"items": [item_dict(item, [])], "choices": list(codes), **({"question": question} if question else {})}
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        return ask_reply(conn, settings, ctx, Ask("currency", payload))


def member_choice(db: Database, settings: Settings, ctx: Ctx, exc: UnknownMember) -> Reply:
    """名字打錯：有相近成員 → 按鈕選；沒有 → 照舊回錯誤文字。選了之後用正確名字重跑這句。"""
    if not exc.candidates or not ctx.user_id:
        return Reply([str(exc)], {"error": "entry"})
    shown = re.sub(r"⟦\d+⟧", "@某人", ctx.text)[:60]
    payload = {"name": exc.name, "text": ctx.text, "mentions": list(ctx.mentions), "quoted": ctx.quoted_id,
               "shown": shown, "candidates": [{"id": r["member_id"], "name": ledger.label(r), "aliases": aliases_of(r)}
                               for r in exc.candidates]}
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        return ask_reply(conn, settings, ctx, Ask("member", payload))


def clarify_reply(conn, settings: Settings, ctx: Ctx, reason: str, example: str) -> Reply:
    return ask_reply(conn, settings, ctx, Ask("clarify", {"reason": reason, "example": example}))
