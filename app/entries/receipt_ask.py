"""收據分攤提問卡（image-custom-split §5.4、擁有者裁決 Q2）：引用收據的分法對不上、或模型要問 → 不記帳，出這張卡。

- 第一行講清楚對不上在哪（「❓ 收據總額 380，你寫的 R 230＋M 160＝390，多了 10」）；接著每個選項的每人金額；
  按鈕；〔取消〕；「也可以長按這則訊息回覆，打新的分法」。
- 每顆按鈕都是算好的完整帳（NewExpense 含 split；§5.0）：讀法照樣走 commit._image_item（同一套事實檢查、
  compute_shares、幣別上限），驗不過的讀法不做成按鈕。模型給的 options 用模型的 label。
- 待選題 pending_choices（kind＝KIND，不加表）；長按紀錄 clarify_messages 的 payload 存這題的 choice_id（KEY）。
- 按按鈕：短交易內重驗（題目還開著＝choices.close、圖沒被記、沒被清掉、成員狀態照 create_expense）→ 寫入、
  關聯圖片、回記帳卡。
- 長按回覆：只看這一題（被同一人的新題取代、按過、過期 → EXPIRED，不動其他題）；模型呼叫在交易外
  （worker），寫帳或出下一題的同一個短交易才關題（settle）；模型失敗、逾時、名額滿 → 題目留著。
  原句＋之前的問答＋這次回答＋存起來的收據欄位一起重新理解（不再讀圖；extractor.extract_receipt_followup）。
  還是對不上就再出卡；追問用完（同文字路徑 MAX_FOLLOWUPS）→ 不再問、回 STOP、關題。
- 出卡分兩步：spec()（交易外算好按鈕）→ show()（交易內建題）；寫入交易在 commit._finish。好幾張排隊（image_queue）
  時卡上標「第 n 張」、後面還有排隊 →〔取消〕換成〔跳過這張〕；答完（按鈕、長按後入帳）接著出下一題。
"""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from .. import choices, ledger
from ..config import Settings
from ..context import Ctx, Reply, local_date, respond
from ..db import Database, parse_iso, utc_iso
from ..extractor import ExtractionResult, ExtractorError, Receipt
from ..extractor.parse import split_fields
from ..ledger import LedgerError, NewExpense
from ..text_parser import normalize, parse_entry
from .foreign import pick_currency
from .images import _owner_text
from .model import NOT_REGISTERED, Ask, EntryError, EntryPlan, ImageRef
from .roster import Roster, member_refs

KIND = "receipt_split"
KEY = "receipt_choice"            # clarify_messages payload 裡這題的 choice_id
LONG_PRESS = "也可以長按這則訊息回覆，打新的分法"
NO_BUTTONS = "這筆先不記。請長按這則訊息回覆，打新的分法"
QUESTION = "要照哪個記？"
EXPIRED = "這題已經過期或被新的問題取代，請重新引用那張收據"
PURGED = "這張圖已過暫存時間被清除，請重新傳圖"
MISSING = "找不到原本那張圖片，請重新傳圖"
STOP = "還是對不上，這筆先不記。請重新引用那張收據，把分法整句重打一次，例：我 230 阿明 150"
MAX_BUTTONS = 4                   # 〔取消〕另外加
LABEL_MAX = 20


# ---- 按鈕：每顆都是驗過的完整帳 ----

def _fit(label: str, short: str) -> str:
    return label if len(label) <= LABEL_MAX else short[:LABEL_MAX]


def _q2_variants(roster: Roster, p: EntryPlan, result: ExtractionResult, amount: int,
                 currency: str | None) -> list[tuple[str, ExtractionResult, int | None]]:
    """擁有者裁決 Q2：[(按鈕字, 讀法, 強制總額)]。
    rest 空、多了 →〔實付 390，照你寫的分〕；rest 空、少了 → 再加〔剩下 10 由付款人出〕〔剩下 10 由 R、M 平分〕；
    rest 有人但已分完 →〔只有 R、M 分〕（加總超過時〔實付 390，只有 R、M 分〕）。不給「差額由付款人吸收」。"""
    from .commit import _short, _written_sum
    got = _written_sum(roster, result, currency)
    if got is None:
        return []
    taken = got[1]
    members = list(dict.fromkeys(k for _, keys in result.portions for k in keys))
    try:
        names = "、".join(roster.label(int(k[1:])) for k in members)
    except (KeyError, ValueError):
        return []
    n, t = len(members), _short(taken, currency)
    if not result.rest_keys:
        out = [(_fit(f"實付 {t}，照你寫的分", f"實付 {t}"), result, taken)] if taken != amount else []
        if taken < amount:
            d = _short(amount - taken, currency)
            payer = result.payer_key or f"m{p.sender_id}"
            out.append((_fit(f"剩下 {d} 由付款人出", f"剩下 {d} 付款人出"),
                        dataclasses.replace(result, rest_keys=[payer], rest_weights={}, rest_closed=False), None))
            out.append((_fit(f"剩下 {d} 由 {names} 平分", f"剩下 {d} 由這 {n} 人平分"),
                        dataclasses.replace(result, rest_keys=members, rest_weights={}, rest_closed=False), None))
        return out
    only = dataclasses.replace(result, rest_keys=[], rest_weights={}, rest_closed=True)
    if taken == amount:
        return [(_fit(f"只有 {names} 分", f"只有這 {n} 人分"), only, None)]
    if taken > amount:
        return [(_fit(f"實付 {t}，只有 {names} 分", f"實付 {t}，只有這 {n} 人分"), only, taken)]
    return []


def _build(settings: Settings, ctx: Ctx, p: EntryPlan, r: Receipt, img: ImageRef, roster: Roster,
           variant: ExtractionResult, forced: int | None, idx: int = 0
           ) -> tuple[dict, NewExpense, list[tuple[int, int]]] | None:
    """一種讀法 → (按鈕內容, 帳, 每人份額)；驗不過 → None。按鈕內容：{"item": 完整帳} 或
    {"ask": 幣別題的 payload}（幣別還沒決定：按了先問幣別，題目裡的帳帶著分法）。"""
    from .commit import _Clarify, _image_item
    try:
        out = _image_item(settings, ctx, p, r, img, idx, roster, variant, forced)
    except (_Clarify, EntryError):
        return None
    if isinstance(out, tuple):
        item, notes = out
        button = {"item": choices.item_dict(item, notes)}
    elif isinstance(out, Ask) and out.kind == "currency":
        item, _ = choices.item_from(out.payload["items"][0])
        button = {"ask": out.payload}
    elif isinstance(out, Ask) and out.kind == "list" and out.payload.get("merge_only") and out.payload["currency"]:
        # 一張圖多筆＋指定金額：只能合併（§5.2），卡上算的也是合併後的總額 → 按鈕直接是合併成一筆的帳（codex IS-05 r1）；
        # 只有份數的清單要留「合併／分開」給使用者選，不做成按鈕（r2）
        item, notes = choices.list_items(out.payload, "merge")[0]
        button = {"item": choices.item_dict(item, notes)}
    else:                       # 跳過原因（不是收據…）、幣別還沒定的多筆清單：不做成按鈕
        return None
    try:
        shares = ledger.item_shares(item)
        if item.currency:
            ledger.validate_amounts(item.currency, item.amount_minor, item.split, settings.max_amount_minor)
    except LedgerError:
        return None
    return button, item, shares


def buttons(settings: Settings, ctx: Ctx, p: EntryPlan, r: Receipt, img: ImageRef, roster: Roster,
            result: ExtractionResult, mismatch: tuple[int, str | None] | None,
            idx: int = 0) -> list[tuple[str, dict, list[str]]]:
    """[(按鈕字, 按鈕內容, 卡片上這個選項的每人金額)]：Q2 的幾顆＋模型的 options（用模型的 label）。
    驗不過的讀法、跟前面同一筆帳的讀法都不列。"""
    from .commit import _short
    variants: list[tuple[str, ExtractionResult, int | None]] = []
    if mismatch is not None:
        variants += _q2_variants(roster, p, result, *mismatch)
    for label, resolved in result.options:
        try:
            fields = split_fields(resolved)
        except ExtractorError:
            continue
        # 選項不帶 exclude（§5.2：participants 列出每個分攤的人，null＝整個預設名單）。原句「@小王 不用分」的排除
        # 只拿來過 @ 檢查（_check_mentions），不能改選項的分法（codex IS-05 r1～r3）：選項有寫名單、或走
        # portions／份數 → 選項沒寫到的人扣了也不變，留著；participants null 的「全部分」→ 不留（會把人扣掉）。
        named = {*(fields["participant_keys"] or []), *(k for _, keys in fields["portions"] for k in keys),
                 *fields["rest_keys"]}
        everyone = fields["participant_keys"] is None and not fields["portions"] and not fields["rest_weights"]
        fields["exclude_keys"] = [] if everyone else [k for k in result.exclude_keys if k not in named]
        variants.append((label, dataclasses.replace(result, **fields, needs_clarification=False,
                                                    clarification_reason=None, options=[]), None))
    out, seen = [], set()
    for label, variant, forced in variants:
        built = _build(settings, ctx, dataclasses.replace(p, answer=label), r, img, roster, variant, forced, idx)
        if built is None:
            continue
        button, item, shares = built
        key = (item.amount_minor, item.payer_member_id, ledger.split_key(item.participant_ids, item.split))
        if key in seen or label in {b[0] for b in out}:
            continue
        seen.add(key)
        detail = "、".join(f"{roster.label(m)} {_short(v, item.currency or None)}" for m, v in shares)
        out.append((label, button, detail))
    return out[:MAX_BUTTONS]


# ---- 出卡 ----

def spec(settings: Settings, ctx: Ctx, p: EntryPlan, img: ImageRef, idx: int, r: Receipt, roster: Roster,
         result: ExtractionResult, reason: str, mismatch: tuple[int, str | None] | None, review: list[str],
         follow: dict | None, n: int | None = None) -> dict:
    """出卡要用的一切（交易外算好，按鈕也是；不再呼叫模型）：當下出卡（show）或排在多張的後面（image_queue）都用它。
    n：好幾張排隊時這是第幾張（卡上標「第 n 張」）；單張 None。idx：這張在原本那批圖裡的位置（帳的 source_item_index）。
    follow：長按回覆之後還是要問——追問用完 → stop（不出題，回 STOP）。"""
    from ..intent import MAX_FOLLOWUPS
    history = follow["history"] if follow else []
    stop = follow is not None and len(history) >= MAX_FOLLOWUPS
    found = [] if stop else buttons(settings, ctx, p, r, img, roster, result, mismatch, idx)
    return {
        "stop": stop, "reason": reason, "question": reason.replace("\n", " ")[:200],
        "user_id": ctx.user_id or "",
        "text": ctx.text, "mentions": list(ctx.mentions),          # 原句（長按回答過的會接在後面）
        "llm_text": follow["llm_text"] if follow else p.user_text,  # 給模型的原句（mention 換成名字）
        "history": history,
        "said_at": follow["said_at"] if follow else (ctx.said_at or ctx.event_at),   # 事件日期照原句
        "image": {"message_id": img.message_id, "path": img.path, "event_at": img.event_at},
        "receipt": r.as_dict(),                                     # 收據讀到的欄位（含 OCR 總額）
        "currency": p.override_currency or r.currency, "review": list(review),
        "found": [[label, button, detail] for label, button, detail in found],
        **({"n": n} if n else {}),
    }


def stop_reply(sp: dict) -> Reply:
    """追問用完：不再問（題目已在 settle 關掉）。"""
    return Reply([f"❓ {sp['reason']}\n{STOP}"], {"choice": KIND, "clarify": "retype"})


def show(conn, settings: Settings, ctx: Ctx, sp: dict) -> Reply:
    """出收據分攤提問卡（呼叫端持有交易）。sp＝spec() 的內容；有 image_queue.QKEY（後面排隊的圖）→ 一起存進題目，
    〔取消〕換成〔跳過這張〕。持有人＝ctx.user_id（排隊時呼叫端給原發話者）。"""
    from .image_queue import QKEY, SKIP
    if sp["stop"]:
        return stop_reply(sp)
    found = sp["found"]
    history = sp["history"]
    queue = sp.get(QKEY) or []
    options = [(f"o{i + 1}", label) for i, (label, _, _) in enumerate(found)] + [SKIP if queue else ("cancel", "取消")]
    question = sp["question"]
    payload = {
        "text": sp["text"], "mentions": sp["mentions"], "llm_text": sp["llm_text"],
        "history": history, "question": question, "said_at": sp["said_at"],
        "image": sp["image"], "receipt": sp["receipt"],
        "payer": None, "currency": sp["currency"], "review": sp["review"],
        "buttons": {f"o{i + 1}": button for i, (_, button, _) in enumerate(found)},
        **({"n": sp["n"]} if sp.get("n") else {}),
        **({QKEY: queue} if queue else {}),
    }
    first = next((b for _, b, _ in found if "item" in b), None)
    if first is not None:
        payload["payer"] = first["item"]["item"]["payer_member_id"]
    token = choices.create(conn, ctx, KIND, payload, options)
    title = f"❓ 第 {sp['n']} 張：{question}" if sp.get("n") else f"❓ {question}"
    read = [f"{label}：{detail}" for label, _, detail in found]
    if found:
        lines = [title, *read, QUESTION, *[f"・{label}" for label, _, _ in found], LONG_PRESS]
    else:
        lines = [title, NO_BUTTONS]
    reply = Reply(["\n".join(lines)], {"choice": KIND, "choice_id": token, "clarify": "receipt",
                                       "round": len(history) + 1})
    from ..flex import choice_quick
    reply.quick = choice_quick(token, options)
    reply.clarify = {"user_id": sp["user_id"], "text": sp["text"], "mentions": sp["mentions"],
                     "llm_text": sp["llm_text"], "history": history, "question": question,
                     "rounds": len(history) + 1, KEY: token}
    if settings.settle_flex:
        from .. import flex
        msg = flex.choice_message(title, read, QUESTION if found else NO_BUTTONS, options, token,
                                  note=LONG_PRESS if found else None)
        if msg is not None:
            reply.messages = [msg]
    return reply


# ---- 圖還能不能用、按按鈕 ----

def image_gone(conn, settings: Settings, ctx: Ctx, message_id: str) -> Reply | None:
    """寫入的交易內再看一次圖：被別人記走 → 回那筆的記帳卡；被清掉 → 請重新傳圖；還能用 → None。"""
    row = conn.execute("SELECT expense_id, purged_at FROM images WHERE message_id=? AND group_id=?",
                       (message_id, ctx.group_id)).fetchone()
    if row is None:
        return Reply([MISSING], {"choice": KIND, "error": "image_missing"})
    if row["expense_id"] is not None:
        owner = ledger.image_owner(conn, ctx.group_id, message_id)
        text = _owner_text(owner)
        if owner["status"] != "active":
            return Reply([text], {"choice": KIND, "error": "image_taken"})
        from ..commands.common import entry_card
        from ..flex import BLUE
        reply = Reply([text], {"command": "edit_open", "seq_no": owner["seq_no"], "choice": KIND,
                               "image_taken": True})
        return entry_card(conn, settings, ctx, reply, owner["seq_no"], (f"📌 這張圖已記為 #{owner['seq_no']}", BLUE))
    if row["purged_at"] is not None:
        return Reply([PURGED], {"choice": KIND, "error": "image_purged"})
    return None


def press(conn, settings: Settings, ctx: Ctx, row, payload: dict, opt: str) -> Reply:
    """按了選項（題目已在這個交易裡關掉；choice_resolve）：圖還能用 → 照按鈕的完整帳寫入（記帳者＝原發話者，
    同管理員代按的 as_creator）；寫入驗不過（成員被停用…）→ _Abort，整個交易 rollback、題目留著。
    後面還有排隊的圖（多張；image_queue）→ 記好（或這張已不能用）之後接著出下一題，持有人仍是原發話者；
    幣別還沒決定 → 先問幣別，那題繼續帶著排隊的圖。"""
    from . import image_queue
    from .asks import ask_reply
    from .commit import commit_items, items_reply
    as_creator = dataclasses.replace(ctx, user_id=row["user_id"], mentions=[], quoted_id=None)
    if (gone := image_gone(conn, settings, ctx, payload["image"]["message_id"])) is not None:
        return image_queue.after(conn, settings, as_creator, payload, gone)
    button = payload["buttons"][opt]
    if "ask" in button:                     # 幣別還沒決定：先問幣別（題目裡的帳帶著分法，選了照幣別重驗）
        return ask_reply(conn, settings, as_creator, Ask("currency", image_queue.carry(button["ask"], payload)))
    from .model import _Abort
    try:
        created, cards, seq_nos, blocks = commit_items(conn, settings, as_creator, [choices.item_from(button["item"])])
    except ledger.ImageTaken:               # image_gone 之後不會發生（同一個交易）；保險
        raise _Abort(EXPIRED) from None
    return image_queue.after(conn, settings, as_creator, payload, items_reply(settings, created, cards, seq_nos, blocks))


def settle(conn, settings: Settings, ctx: Ctx, follow: dict) -> Reply | None:
    """長按回覆的結果要寫帳或出下一題：同一個交易裡先關掉這一題（並發時只有一個成功——按鈕、另一則長按）；
    已經關了或過期 → EXPIRED（不寫）；圖不能用 → image_gone 的回覆（題目一起關掉）；都好 → None。"""
    closed = conn.execute(
        "UPDATE pending_choices SET state='done', resolved_at=? WHERE choice_id=? AND group_id=? AND kind=? "
        "AND state='open' AND expires_at>?",
        (utc_iso(), follow["choice_id"], ctx.group_id, KIND, utc_iso())).rowcount
    if closed != 1:
        return Reply([EXPIRED], {"choice": KIND, "error": "expired"})
    return image_gone(conn, settings, ctx, follow["image"])


# ---- 長按回覆 ----

@dataclass
class Followup:
    plan: EntryPlan
    receipts: list[dict]          # 存起來的收據欄位（不再讀圖）
    history: list[dict]           # 之前的問答＋這次 [{"q", "a"}]
    llm_text: str                 # 給模型的原句
    follow: dict                  # 給 commit_extraction：choice_id、history、llm_text、said_at、image（、n、queue）


def open_choice(conn, group_id: str, token: str | None):
    """這一題還開著、沒過期 → 那一列；否則 None。"""
    row = choices.get(conn, group_id, token) if token else None
    if row is None or row["kind"] != KIND or row["state"] != "open" \
            or parse_iso(row["expires_at"]) <= datetime.now(UTC):
        return None
    return row


def followup_plan(db: Database, settings: Settings, ctx: Ctx, asked: dict) -> tuple[Ctx, Followup] | Reply:
    """原發話者長按回覆了收據分攤提問卡（asked＝clarify.quoted 的內容）。只看這一題：已關、被取代、過期 →
    EXPIRED（已結束事件；不動其他題）。回傳（原句＋回答合起來的 Ctx、給模型與入帳用的 Followup）。
    合起來的句子給事實檢查用（金額要寫在原句或回答裡、@ 的人）；「今天」照原句的時間。"""
    from .image_queue import QKEY
    from .plan import _llm_text, _symbol_fields
    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
        row = open_choice(conn, ctx.group_id, asked.get(KEY))
    sender = roster.by_user.get(ctx.user_id or "")
    if sender is None or not sender["registered"] or not sender["active"]:
        return respond(db, settings, ctx, Reply([NOT_REGISTERED], {"error": "not_registered"}))
    if row is None or row["user_id"] != (ctx.user_id or ""):
        return respond(db, settings, ctx, Reply([EXPIRED], {"choice": KIND, "error": "expired"}))
    pl = json.loads(row["payload"])
    n = len(pl["mentions"])
    answer = re.sub(r"⟦(\d+)⟧", lambda m: f"⟦{int(m[1]) + n}⟧", ctx.text)
    merged = dataclasses.replace(ctx, text=f"{pl['text']} {answer}".strip(),
                                 mentions=[*pl["mentions"], *ctx.mentions], quoted_id=None, said_at=pl["said_at"])
    today = local_date(settings, pl["said_at"])
    parsed = parse_entry(normalize(merged.text), roster.names(), today)
    if err := parsed.mixed or parsed.fact_error:      # 回答寫了不合法的日期、混幣…：照選圖時的事實檢查擋，題目留著
        return respond(db, settings, ctx, Reply([err], {"choice": KIND, "error": "parse"}))
    pick = pick_currency(parsed, settings.default_currency)
    im = pl["image"]
    image = ImageRef(im["message_id"], im["path"], im["event_at"])
    p = EntryPlan(mode="quote", sender_id=sender["member_id"], parsed=parsed,
                  occurred_on=(parsed.occurred_on or today).isoformat(), date_explicit=parsed.occurred_on is not None,
                  user_text=pl["llm_text"], members=member_refs(roster), quoted_id=image.message_id,
                  override_currency=parsed.currency if not parsed.foreign else None, foreign=parsed.foreign,
                  wrote=True, images=[image], **_symbol_fields(parsed, pick, "quote"))
    history = [*pl["history"], {"q": pl["question"], "a": _llm_text(ctx, roster)[:200]}]
    follow = {"choice_id": row["choice_id"], "history": history, "llm_text": pl["llm_text"],
              "said_at": pl["said_at"], "image": image.message_id,
              **{k: pl[k] for k in ("n", QKEY) if pl.get(k)}}      # 多張排隊：這是第幾張、後面排隊的圖
    return merged, Followup(p, [pl["receipt"]], history, pl["llm_text"], follow)


def commit_followup(db: Database, settings: Settings, ctx: Ctx, fp: Followup, result: ExtractionResult) -> Reply:
    """模型理解了回答（交易外）→ 跟引用收據同一條驗證與入帳（commit_extraction；follow 讓它在同一個交易裡關題）。"""
    from .commit import commit_extraction_safe
    for r, saved in zip(result.receipts, fp.receipts, strict=True):     # 總額是品項加總的記號不給模型，這裡接回來
        r.summed_items = saved.get("summed_items")
    return commit_extraction_safe(db, settings, ctx, fp.plan, fp.plan.images, result, fp.follow)
