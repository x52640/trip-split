"""語義不明 → 選項；學到的說法。"""

from __future__ import annotations

from .. import learn, ledger
from ..config import Settings
from ..context import Ctx, Reply, close_job, ensure_open
from ..db import Database

from .common import _is_admin


def options_card(conn, settings: Settings, ctx: Ctx, llm_text: str, sender_key: str | None,
                 options: list[tuple[str, dict]], again: bool = False) -> Reply:
    """「我不太確定你想看哪個？」：每個選項一顆按鈕（＋取消），按了照一般意圖路徑跑（寫入仍要確認卡）。"""
    from .. import choices
    from ..flex import choice_message, choice_quick
    opts = [(f"o{i + 1}", label) for i, (label, _) in enumerate(options)] + [("cancel", "取消")]
    payload = {"resolved": {f"o{i + 1}": obj for i, (_, obj) in enumerate(options)},
               "choices": [[label, obj] for label, obj in options], "text": ctx.text, "llm_text": llm_text,
               "sender": sender_key, "mentions": list(ctx.mentions)}
    token = choices.create(conn, ctx, "options", payload, opts)
    title = "🤔 我不太確定你想看哪個？" if not again else "🤔 好，那你是想看哪個？"
    read = [f"你說：{llm_text[:60]}"]
    question = "請選一個（我會記住，下次同樣問法直接回答）"
    reply = Reply(["\n".join([title, *read, *[f"・{label}" for _, label in opts[:-1]], question])],
                  {"choice": "options", "choice_id": token, "options": len(options)},
                  quick=choice_quick(token, opts))
    if settings.settle_flex:
        msg = choice_message(title, read, question, opts, token)
        if msg is not None:
            reply.messages = [msg]
    learn.log_event(settings, "options_shown", text=llm_text, again=again,
                    options=[{"label": label, "resolved": learn.describe(obj)} for label, obj in options])
    return reply


def reject_learned(db: Database, settings: Settings, ctx: Ctx) -> Reply | None:
    """「不是這個」→ 停用那個學到的說法，重新給當初的選項；找不到最近用過的 → None（照一般訊息處理）。"""
    import json
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        row = learn.reject(conn, settings, ctx)
        if row is None:
            return None
        learn.log_event(settings, "rejected", phrase=row["phrase_norm"],
                        resolved=learn.describe(json.loads(row["resolved_json"])))
        me = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
        options = [(label, obj) for label, obj in json.loads(row["options_json"])]
        text = row["example_text"] or row["phrase_norm"]
        if len(options) >= 2:
            import dataclasses
            reply = options_card(conn, settings, dataclasses.replace(ctx, text=text, mentions=[]), text,
                                 f"m{me['member_id']}" if me else None, options, again=True)
        else:
            reply = Reply(["好，我把這個理解忘掉了，請換個說法再問一次"], {"learned": "rejected"})
        close_job(conn, ctx, reply)
    return reply


def learned_list(conn, settings: Settings, ctx: Ctx) -> Reply:
    """管理員：列出學到的說法，每列一顆「忘記」。"""
    import json
    from .. import flex
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以看學到的說法"], {"error": "forbidden"})
    rows = learn.rows(conn, ctx.group_id)
    if not rows:
        return Reply(["還沒有學到的說法（語義不明時我會給選項，選了就會記住）"], {"command": "learned", "count": 0})
    lines = ["🧠 學到的說法"]
    for r in rows[: learn.MAX_LIST]:
        state = "（停用）" if r["disabled"] else "" if r["executable"] else "（只當參考）"
        lines.append(f"{r['id']}. {r['example_text'] or r['phrase_norm']} → "
                     f"{learn.describe(json.loads(r['resolved_json']))}｜{r['hits']} 次{state}")
    if len(rows) > learn.MAX_LIST:
        lines.append(f"還有 {len(rows) - learn.MAX_LIST} 個")
    lines.append("（忘記：@我 忘記 3）")
    reply = Reply(["\n".join(lines)], {"command": "learned", "count": len(rows)})
    if settings.settle_flex:
        items = [{"id": r["id"], "text": r["example_text"] or r["phrase_norm"],
                  "resolved": learn.describe(json.loads(r["resolved_json"])), "hits": r["hits"],
                  "disabled": r["disabled"], "executable": r["executable"]} for r in rows[: learn.MAX_LIST]]
        msg = flex.learned_message(items, reply.texts[0], learn.MAX_LIST)
        if msg is not None:
            reply.messages = [msg]
    return reply


def forget_learned(conn, settings: Settings, ctx: Ctx, learned_id: int) -> Reply:
    if not _is_admin(settings, ctx):
        return Reply(["只有管理員可以讓我忘記說法"], {"error": "forbidden"})
    if not learn.forget(conn, ctx.group_id, learned_id):
        return Reply([f"沒有第 {learned_id} 個學到的說法"], {"error": "not_found"})
    learn.log_event(settings, "forgotten", learned_id=learned_id)
    return Reply([f"✅ 已忘記第 {learned_id} 個說法"], {"command": "forget", "learned_id": learned_id})
