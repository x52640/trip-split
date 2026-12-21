"""好幾張圖都要按按鈕時一題一題問（image-custom-split §5.2「好幾張都要按按鈕」的表、§5.4 最後一條；IS-06）。

- 排隊項目（存在題目 payload 的 QKEY 底下，不加表）：
  {"n": 第幾張（1 起；單張沒有）, "image": 圖片 message_id, "kind": "list"｜"currency"｜receipt_ask.KIND,
   "payload": 那一題的完整內容}——list／currency＝Ask 的 payload（帳已帶著這句的分法）；收據分攤提問卡＝
  receipt_ask.spec() 的內容（按鈕已算好）。出題時不再呼叫模型。
- 每一題的 payload 帶著「後面還在排隊的項目」；答完（按按鈕、跳過、長按回覆後入帳）→ after() 接著出下一題；
  一題答完又要問（例：選了〔實付 390〕但幣別還沒定）→ carry() 讓新題繼續帶著後面的排隊。
- 每輪到一張都在寫入交易內重查圖：被別人記走 →「第 2 張已記為 #15（已入帳）」、被清掉 → 說原因，接著下一張；
  全部不能用 → 只說明、不出題。
- 後面還有排隊 → 〔取消〕換成〔跳過這張〕（這張不記，接著下一題）；最後一張照舊〔取消〕；30 分鐘過期照舊。
- 持有人：出下一題的 ctx 由呼叫端給原發話者（管理員代按時 choice_resolve／receipt_ask.press 的 as_creator）。
- 同一次回覆有記帳卡（或說明）＋下一題 → combine() 標出每則訊息的用途（Reply.parts），送出後逐則關聯。
"""

from __future__ import annotations

from .. import format as fmt
from .. import ledger
from ..config import Settings
from ..context import Ctx, Reply
from .model import Ask, ImageRef

QKEY = "queue"
SKIP = ("skip", "跳過這張")
SKIP_HINT = "@我 跳過"
MAX_MESSAGES = 5
CUT_NOTE = "\n…後面幾筆也已記好，訊息太長沒有全部列出"


def ask_entry(n: int | None, img: ImageRef, ask: Ask) -> dict:
    return {"n": n, "image": img.message_id, "kind": ask.kind,
            "payload": {**ask.payload, **({"n": n} if n else {})}}


def receipt_entry(sp: dict) -> dict:
    from .receipt_ask import KIND
    return {"n": sp.get("n"), "image": sp["image"]["message_id"], "kind": KIND, "payload": sp}


def carry(new: dict, old: dict) -> dict:
    """一題答完又要問（同一張圖的新題）：新題繼續帶著這張是第幾張、後面所有排隊的圖。"""
    return {**new, **{k: old[k] for k in ("n", QKEY) if old.get(k)}}


def _tag(n: int | None) -> str:
    return f"第 {n} 張" if n else "這張圖"


def gone_text(conn, ctx: Ctx, entry: dict) -> str | None:
    """寫入交易內重查這張圖：還能用 → None；被記走、被清掉、找不到 → 說明（單張照原本的說法）。"""
    from .images import _owner_text
    from .receipt_ask import MISSING, PURGED
    n = entry.get("n")
    row = conn.execute("SELECT expense_id, purged_at FROM images WHERE message_id=? AND group_id=?",
                       (entry["image"], ctx.group_id)).fetchone()
    if row is None:
        return f"{_tag(n)}：{MISSING}" if n else MISSING
    if row["expense_id"] is not None:
        owner = ledger.image_owner(conn, ctx.group_id, entry["image"])
        if not n:
            return _owner_text(owner)
        status = "已刪除" if owner["status"] == "deleted" else ("待確認" if owner["needs_review"] else "已入帳")
        return f"第 {n} 張已記為 #{owner['seq_no']}（{status}）"
    if row["purged_at"] is not None:
        return f"{_tag(n)}：{PURGED}" if n else PURGED
    return None


def _show(conn, settings: Settings, ctx: Ctx, entry: dict, rest: list[dict]) -> Reply:
    from . import receipt_ask
    from .asks import ask_reply
    pl = {k: v for k, v in entry["payload"].items() if k != QKEY}
    if rest:
        pl[QKEY] = rest
    if entry["kind"] == receipt_ask.KIND:
        return receipt_ask.show(conn, settings, ctx, pl)
    return ask_reply(conn, settings, ctx, Ask(entry["kind"], pl))


def walk(conn, settings: Settings, ctx: Ctx, head: Reply | None, queue: list[dict]) -> Reply | None:
    """從排隊的第一張開始：重查圖，第一張還能用的出題（題目帶著後面的排隊）；跟 head（記帳卡、上一題的結果）
    合成一次回覆。沒有排隊而且沒有 head → None。ctx 的 user_id＝題目持有人（原發話者）。"""
    from .receipt_ask import KIND, stop_reply
    notes: list[str] = []
    queue = list(queue)
    while queue:
        entry, queue = queue[0], queue[1:]
        if (gone := gone_text(conn, ctx, entry)) is not None:
            notes.append(gone)
            continue
        if entry["kind"] == KIND and entry["payload"].get("stop"):        # 長按追問用完：這張不記，接著下一張
            stop = stop_reply(entry["payload"])
            if head is None and not notes and not queue:
                return stop
            notes += stop.texts
            continue
        return combine(head, notes, _show(conn, settings, ctx, entry, queue))
    if head is None and not notes:
        return None
    return combine(head, notes, None)


def after(conn, settings: Settings, ctx: Ctx, payload: dict, done: Reply) -> Reply:
    """這一題答完（done＝這題的結果：記帳卡、這張已被記走…）：題目有排隊 → 接著出下一題；沒有 → done 原樣。"""
    queue = payload.get(QKEY) or []
    if not queue:
        return done
    return walk(conn, settings, ctx, done, queue) or done


def skipped(n: int | None) -> str:
    return f"好，{_tag(n)}先不記"


# ---- 一次回覆裡每則訊息各自關聯（§5.4 最後一條）----

def _texts(texts: list[str]) -> list[dict]:
    return [{"type": "text", "text": t} for t in fmt.pack(texts)] if texts else []


def _shown(texts: list[str], seqs: list[int]) -> list[dict]:
    """純文字 pack 成好幾則時，每則關聯它實際裝進去的帳（照 fmt.pack 同一套裝法追蹤每段來源，不從顯示文字猜 #N：
    店名裡的「#1」不能誤關聯）。items_reply 的 texts 前 len(seqs) 段就是逐筆的記帳文字（commit_items 同順序）；
    對不上（例：不是 items_reply 組的）→ 第一則關聯全部帳號（原本的做法），其他則不關聯（說明那則不能被長按改到帳）。"""
    msgs = fmt.pack(texts)
    if not seqs:
        return [{} for _ in msgs]
    if len(texts) < len(seqs):
        return [{"seqs": list(seqs)} if i == 0 else {} for i in range(len(msgs))]
    tags: list[list[int]] = [[]]
    current = ""
    for i, b in enumerate(texts):
        for piece in fmt._split_long(b):
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) > fmt.MAX_CHARS:
                tags.append([])
                candidate = piece
            current = candidate
            if i < len(seqs) and seqs[i] not in tags[-1]:
                tags[-1].append(seqs[i])
    tags = (tags + [[]] * len(msgs))[:len(msgs)]
    return [{"seqs": t} if t else {} for t in tags]


def combine(head: Reply | None, notes: list[str], q: Reply | None) -> Reply:
    """head（記帳卡／上一題的結果）＋notes（第 2 張已記為…）＋q（下一題）→ 一次回覆。
    head 跟 q 都有、或 notes 擠在中間時：messages 逐則組好、parts 逐則標用途——head 的第一則對應它的帳號
    （跟原本一樣只有第一則）、題目那則記成題目（長按回答）、說明不關聯。只有一種用途（只有題目、只有記帳卡）
    → 照原本的 Reply（parts None：關聯行為不變）。"""
    from ..worker.events import entry_seqs
    if q is None:
        assert head is not None or notes
        if head is None:
            return Reply(list(notes), {"skipped": len(notes)})
        if notes:
            head.texts = [*head.texts, *notes]
            if head.messages:
                head.messages = [*head.messages, *_texts(notes)][:MAX_MESSAGES]
        return head
    if head is None and not notes:
        return q
    tail = q.messages or _texts(q.texts)
    note_msgs = _texts(notes)[:1] if notes else []
    room = MAX_MESSAGES - len(tail) - len(note_msgs)
    front, front_parts = [], []
    if head is not None:
        seqs = entry_seqs(head.result)
        if head.messages:              # 記帳卡（一則 carousel 含全部帳）：卡片那則關聯全部帳號
            front = head.messages[:max(room, 0)]
            front_parts = [{"seqs": seqs} if i == 0 and seqs else {} for i in range(len(front))]
        else:                          # 純文字被 pack 成好幾則：每則關聯它實際顯示的帳號
            full = _texts(head.texts)
            front = full[:max(room, 0)]
            front_parts = _shown(head.texts, seqs)[:len(front)]
            if front and len(full) > len(front):   # 為下一題讓位截掉的：不能默默不見（那幾筆已入帳）
                t = front[-1]["text"]
                front[-1] = {"type": "text", "text": t[:fmt.MAX_CHARS - len(CUT_NOTE)] + CUT_NOTE}
    messages = [*front, *note_msgs, *tail]
    parts = [*front_parts, *({} for _ in note_msgs), *({"clarify": True} if q.clarify else {} for _ in tail)]
    texts = [*(head.texts if head is not None else []), *notes, *q.texts]
    result = {**(head.result if head is not None else {}), **q.result}
    result.pop("error", None)            # 出了下一題：這次回覆不算失敗（上一張的原因已寫在說明裡）
    return Reply(texts, result, messages=messages, quick=q.quick, clarify=q.clarify, parts=parts)
