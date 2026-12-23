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
    everyone = sorted(ids) == sorted(r["member_id"] for r in roster.default)   # 「全部」＝預設名單
    who = f"全部 {len(ids)} 人" if everyone else "、".join(roster.label(i) for i in ids)
    return [f"付款人：{roster.label(payer)}", f"分攤：{who}"]


LIST_PREVIEW = 3        # 一張圖多筆、照份數分：「分開記」最多列前幾筆的每人金額，其他寫「…另外 N 筆」


def _list_split_text(roster: Roster, pl: dict) -> list[str]:
    """一張圖多筆的卡片：付款人＋分法。指定金額（只能合併）→ 列出合併後每人多少；
    只有份數 → 合併、分開兩種都列出每人實際金額（用入帳同一套 choices.list_items＋ledger.compute_shares，零頭一樣）。"""
    from .. import choices
    base, _ = choices.item_from(pl["base"])
    cur = pl["currency"]
    if not base.split:
        return _split_text(roster, base.payer_member_id, base.participant_ids)
    merged = choices.list_items(pl, "merge")[0][0]
    if pl.get("merge_only"):
        return _split_text(roster, base.payer_member_id, base.participant_ids, merged)

    def shares(it: NewExpense) -> str:
        return "、".join(f"{roster.label(m)} {cur_tbl.format_amount(cur, v)}" for m, v in ledger.item_shares(it))
    weights = {**{m: n for p in base.split.get("portions") or [] for m, n in (p.get("weights") or {}).items()},
               **(base.split.get("rest_weights") or {})}
    told = "、".join(f"{roster.label(m)} {n} 份" for m, n in weights.items() if n != 1)
    out = _split_text(roster, base.payer_member_id, base.participant_ids)
    out += [f"照份數分（{told}）"] if told else []
    out.append(f"合併：{shares(merged)}")
    items = choices.list_items(pl, "split")
    out.append("分開：")
    for it, _ in items[:LIST_PREVIEW]:
        out.append(f"・{it.merchant or '（無店名）'} {choices.money(cur, it.amount_minor)}：{shares(it)}")
    if len(items) > LIST_PREVIEW:
        out.append(f"・…另外 {len(items) - LIST_PREVIEW} 筆也照份數分")
    return out


def ask_reply(conn, settings: Settings, ctx: Ctx, ask: Ask) -> Reply:
    """建立待選問題＋卡片（呼叫端持有交易）。已經知道的付款人／分法直接顯示，不再問。"""
    from .. import choices
    roster = Roster(conn, ctx.group_id)
    pl = ask.payload
    if ask.kind == "list":
        cur = pl["currency"]
        total = sum(x["amount_minor"] for x in pl["lines"])
        title = f"🧾 這張圖有 {len(pl['lines'])} 筆消費"
        read = choices.list_card_lines(pl, cur) + _list_split_text(roster, pl)
        merge = f"合併成一筆 {choices.money(cur, total)}"
        if len(merge) > 20:                                  # 按鈕字數上限 20：數字不能被截掉
            merge = f"合併 {choices.money(cur, total)}"
        if pl.get("merge_only"):     # 指定金額只對得上合併後的總額：不能複製到不同總額的每一筆（§5.2）
            question = "你寫了每人金額，只能合併成一筆記"
            options = [("merge", merge), ("cancel", "取消")]
            hint = "也可以打：@我 合併／@我 取消"
        else:
            question = "要合併成一筆，還是分開記？"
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
                else f"也可以打：{'／'.join(f'@我 {cur_tbl.typed(c)}' for c in pl['choices'])}／@我 取消")
    elif ask.kind == "member":
        # 名單上沒有這個人（規則路徑；virtual-members §5.4-F）：跟模型路徑同一張新增卡（加入／是名單上的某某），
        # 零候選也出卡；N 人分對不上又沒有候選、或不能加又沒有候選 → 不出題目，回文字（inline_add.rule_card）
        from .. import inline_add
        return inline_add.rule_card(conn, settings, ctx, pl)
    else:   # clarify
        title = "❓ 需要確認"
        read = [pl["reason"].removeprefix("需要確認：")]
        question = "請照這個格式重打一次"
        options = [("cancel", "取消")]
        hint = "例：" + pl["example"]
    if ask.kind in ("list", "currency"):
        from .image_queue import QKEY, SKIP, SKIP_HINT
        if pl.get("n"):                          # 好幾張排隊（image_queue）：標出這是第幾張
            title = f"{title}（第 {pl['n']} 張）"
        if pl.get(QKEY):                         # 後面還有排隊：〔取消〕換成〔跳過這張〕（這張不記，接著下一題）
            options = [SKIP if opt == "cancel" else (opt, label) for opt, label in options]
            hint = hint.replace("@我 取消", SKIP_HINT)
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


def member_choice(db: Database, settings: Settings, ctx: Ctx, exc: UnknownMember, info: dict | None = None,
                  images: list[str] | None = None) -> Reply:
    """名單上沒有這個名字（規則路徑；virtual-members §5.4-F）：出新增卡（加入／是名單上的某某／取消）。
    info：分法對到 §5.4-B 的哪一列（plan.split_info），或「可能是人名」的題目（plan._ask_maybe）；
    images：出卡前選定的圖片訊息編號（重跑只用這幾張）。
    按了之後用原句（或換成選的名字）照一般路由重跑；「今天」照原句那則訊息的時間。"""
    from ..inline_add import MAX_CANDIDATES
    if not ctx.user_id:
        return Reply([str(exc)], {"error": "entry"})
    shown = re.sub(r"⟦\d+⟧", "@某人", ctx.text)[:60]
    payload = {"name": exc.name, "text": ctx.text, "mentions": list(ctx.mentions), "quoted": ctx.quoted_id,
               "shown": shown, "candidates": [{"id": r["member_id"], "name": ledger.label(r), "aliases": aliases_of(r)}
                                              for r in exc.candidates[:MAX_CANDIDATES]],
               "split": info or {"row": 4}, "images": images, "said_at": ctx.said_at or ctx.event_at}
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        return ask_reply(conn, settings, ctx, Ask("member", payload))


def clarify_reply(conn, settings: Settings, ctx: Ctx, reason: str, example: str) -> Reply:
    return ask_reply(conn, settings, ctx, Ask("clarify", {"reason": reason, "example": example}))
