"""記最近 N 張＋每人金額或總額（image-custom-split §5.2「記最近 N 張」、擁有者裁決 Q3 (a)；IS-08）。

每人金額、實付總額只對得上一張收據 → 不記帳，出一張卡列出這 N 張（傳圖時間、讀到的店家與金額），每張一顆
〔第 n 張 店家 金額〕＋〔取消〕；卡上說明「按一張就照這句記那張，其他張這次不記，要記再叫我一次」。
只有份數（weights）不出卡：每張各自套用（commit_extraction 照常入帳）。

- 待選題 pending_choices（kind＝KIND，不加表）。payload：原句（去掉「記最近 N 張」）、mentions、給模型的原句、
  said_at、分法（讀圖模型的 split 結果：ExtractionResult 去掉 receipts）、每張候選 {opt, idx, image, receipt}。
- 按下（choice_resolve 已確認是卡上的選項、按的人可以選，並已在同一個交易關題）：再確認 opt 是卡上的候選、
  那張還沒被記、沒被清掉（image_queue.gone_text；失效 → _Abort：說原因、不記、題目留著可以改按別張）；
  然後當作「引用那一張＋原句」：用存起來的收據欄位與分法重建單張的讀圖結果（不再讀圖、不呼叫模型），
  走 commit._image_item 同一套驗算 → 對得上入帳、對不上出收據分攤提問卡（receipt_ask，可長按回覆接續）、
  幣別要選出幣別題（帶分法）。記帳者＝原發話者（管理員代按也一樣）。
"""

from __future__ import annotations

import dataclasses

from .. import format as fmt
from .. import ledger
from ..config import Settings
from ..context import Ctx, Reply, close_job, ensure_open, local_date, tz
from ..db import Database, parse_iso
from ..extractor import ExtractionResult, Receipt
from ..ledger import AmountError
from ..text_parser import normalize, parse_entry
from .model import Ask, EntryError, EntryPlan, ImageRef, _Abort

KIND = "recent_pick"
TITLE = "🧾 這句要記哪一張？"
EXPLAIN = "你寫了每人金額或總額，只能套用在一張收據上"
QUESTION = "要照這句記哪一張？"
NOTE = "按一張就照這句記那張，其他張這次不記，要記再叫我一次"
NONE_USABLE = "這幾張看起來都不是收據，這筆先不記"
NOT_CANDIDATE = "這張不在卡上，請按卡片上的按鈕"
LABEL_MAX = 20
# 收據另外存；分法連同模型的選項、疑問一起存（按下那張後要問 → 出那張的收據分攤提問卡）
_NOT_SPLIT = ("receipts", "raw")


def _sentence(text: str) -> str:
    """原句去掉「記最近 N 張」：按下後當作「引用那一張＋這句」。"""
    from .plan import RECENT_N
    m = RECENT_N.fullmatch(normalize(text))
    return m[2].strip() if m else text


def _amount(r: Receipt) -> tuple[str, str]:
    """(卡上的金額, 按鈕上的短金額)。"""
    if r.total is None:
        return "讀不到金額", "?"
    from .commit import _short
    from ..currency import is_supported
    code = r.currency if is_supported(r.currency) else None
    try:
        minor = ledger.parse_amount_minor(r.total, code, max_minor=10 ** 12)
    except AmountError:
        return r.total, r.total
    return (fmt.money(code, minor) if code else f"{r.currency or ''} {r.total}".strip()), _short(minor, code)


def _label(n: int, r: Receipt, short: str) -> str:
    head = f"第 {n} 張"
    room = LABEL_MAX - len(head) - len(short) - 2
    merchant = (r.merchant or "").strip()
    if room <= 0 or not merchant:
        return f"{head} {short}"[:LABEL_MAX]
    if len(merchant) > room:
        merchant = merchant[:max(room - 1, 1)] + "…"
    return f"{head} {merchant} {short}"


def split_payload(result: ExtractionResult) -> dict:
    return {k: v for k, v in dataclasses.asdict(result).items() if k not in _NOT_SPLIT}


def ask(db: Database, settings: Settings, ctx: Ctx, p: EntryPlan, images: list[ImageRef],
        result: ExtractionResult) -> Reply:
    """不記帳，出「要記哪一張」的卡（commit_extraction：記最近 N 張＋每人金額或總額）。"""
    from ..flex import choice_message, choice_quick
    from .commit import _pinned_still_usable
    from .. import choices
    candidates, read, options = [], [EXPLAIN, f"這句：{_sentence(p.user_text)[:60]}"], []
    for idx, (r, img) in enumerate(zip(result.receipts, images)):
        n = idx + 1
        at = parse_iso(img.event_at).astimezone(tz(settings)).strftime("%H:%M")
        if not r.is_receipt:
            read.append(f"第 {n} 張（{at}）：看起來不是收據")
            continue
        money, short = _amount(r)
        read.append(f"第 {n} 張（{at}）{r.merchant or '（無店名）'} {money}")
        opt = f"i{n}"
        options.append((opt, _label(n, r, short)))
        candidates.append({"opt": opt, "idx": idx, "n": n, "receipt": r.as_dict(),
                           "image": {"message_id": img.message_id, "path": img.path, "event_at": img.event_at}})
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        _pinned_still_usable(conn, ctx)
        if not candidates:
            reply = Reply([NONE_USABLE], {"choice": KIND, "error": "entry"})
            close_job(conn, ctx, reply)
            return reply
        options.append(("cancel", "取消"))
        payload = {"text": _sentence(ctx.text), "mentions": list(ctx.mentions),
                   "llm_text": _sentence(p.user_text), "said_at": ctx.said_at or ctx.event_at,
                   "split": split_payload(result), "candidates": candidates}
        token = choices.create(conn, ctx, KIND, payload, options)
        reply = Reply(["\n".join([TITLE, *read, QUESTION, *[f"・{label}" for _, label in options[:-1]], NOTE])],
                      {"choice": KIND, "choice_id": token}, quick=choice_quick(token, options))
        if settings.settle_flex:
            msg = choice_message(TITLE, read, QUESTION, options, token, note=NOTE)
            if msg is not None:
                reply.messages = [msg]
        close_job(conn, ctx, reply)
        return reply


def press(conn, settings: Settings, ctx: Ctx, row, payload: dict, opt: str) -> Reply:
    """按了〔第 n 張…〕（題目已在這個交易裡關掉）。不能記 → _Abort（整個交易 rollback、題目留著）。"""
    from . import image_queue, receipt_ask
    from .asks import ask_reply
    from .commit import _Clarify, _image_item, commit_items, items_reply
    from .foreign import pick_currency
    from .plan import _symbol_fields
    from .roster import Roster, member_refs
    cand = next((c for c in payload["candidates"] if c["opt"] == opt), None)
    if cand is None:                                    # 卡上沒有這張（偽造的按鈕）
        raise _Abort(NOT_CANDIDATE)
    im = cand["image"]
    if (gone := image_queue.gone_text(conn, ctx, {"n": cand["n"], "image": im["message_id"]})) is not None:
        raise _Abort(gone + "；可以改按別張")
    said = payload["said_at"]
    # 記帳者、提問卡的持有人＝原發話者；原句與 mentions 照出卡時的（@ 的人的事實檢查要用）
    asker = dataclasses.replace(ctx, user_id=row["user_id"], text=payload["text"], mentions=list(payload["mentions"]),
                                quoted_id=None, images=None, said_at=said)
    roster = Roster(conn, ctx.group_id)
    sender = roster.by_user.get(row["user_id"])
    if sender is None or not sender["registered"] or not sender["active"]:
        from .model import NOT_REGISTERED
        raise _Abort(NOT_REGISTERED)
    today = local_date(settings, said)
    parsed = parse_entry(normalize(payload["text"]), roster.names(), today)
    if err := parsed.mixed or parsed.fact_error:
        raise _Abort(err)
    pick = pick_currency(parsed, settings.default_currency)
    img = ImageRef(im["message_id"], im["path"], im["event_at"])
    p = EntryPlan(mode="quote", sender_id=sender["member_id"], parsed=parsed,
                  occurred_on=(parsed.occurred_on or today).isoformat(), date_explicit=parsed.occurred_on is not None,
                  user_text=payload["llm_text"], members=member_refs(roster), quoted_id=img.message_id,
                  override_currency=parsed.currency if not parsed.foreign else None, foreign=parsed.foreign,
                  wrote=True, images=[img], **_symbol_fields(parsed, pick, "quote"))
    r = Receipt(**{**cand["receipt"], "image_index": 0})
    result = ExtractionResult(receipts=[r], **payload["split"])
    result.options = [(label, resolved) for label, resolved in result.options]
    idx = cand["idx"]
    if result.options or result.needs_clarification:   # 模型給了選項或要問：照那張的總額出收據分攤提問卡（同引用單張）
        sp = receipt_ask.spec(settings, asker, p, img, idx, r, roster, result,
                              result.clarification_reason or "看不懂這則記帳", None, [], None)
        return receipt_ask.show(conn, settings, asker, sp)
    try:
        out = _image_item(settings, asker, p, r, img, idx, roster, result)
    except _Clarify as exc:                             # 對不上 → 收據分攤提問卡（單張；可長按回覆接續）
        sp = receipt_ask.spec(settings, asker, p, img, idx, r, roster, result, exc.reason, exc.mismatch,
                              exc.review, None)
        return receipt_ask.show(conn, settings, asker, sp)
    except EntryError as exc:
        raise _Abort(str(exc)) from None
    if isinstance(out, Ask):                            # 幣別要選、一張多筆：照單張的題目（帳帶著分法）
        return ask_reply(conn, settings, asker, out)
    if isinstance(out, str):                            # 讀不到總額、不是收據…：說原因，題目留著可以改按別張
        raise _Abort(out)
    created, cards, seq_nos, blocks = commit_items(conn, settings, asker, [out])
    return items_reply(settings, created, cards, seq_nos, blocks)
