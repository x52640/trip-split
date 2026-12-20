"""寫入：文字記帳、LLM 抽取結果驗證後交易式寫入、記帳卡片。"""

from __future__ import annotations

import json
from datetime import date, timedelta

from .. import format as fmt
from .. import ledger
from ..config import Settings
from ..currency import is_supported
from ..context import Ctx, Reply, close_job, ensure_open, local_date, respond
from ..db import Database
from .. import group_conf
from ..group_conf import trip_ref_of
from ..extractor import ExtractionResult, Receipt, arithmetic_check
from ..ledger import AmountError, LedgerError, NewExpense
from .asks import ask_reply, clarify_reply
from .foreign import foreign_label
from .images import _owner_text, pinned_images
from .model import DATE_PAST_DAYS, Ask, EntryError, EntryPlan, ImageRef, _Abort
from .roster import Roster

# ---- 寫入 ----

def _created_text(roster: Roster, seq: int, item: NewExpense, notes: list[str], dup: str | None = None) -> str:
    shares = ledger.item_shares(item)
    if dup:
        notes = notes + [dup, f"真的重複就刪掉這筆：@我 刪 #{seq}"]
    return fmt.expense_created(
        seq, item.description, item.merchant, item.currency, item.amount_minor,
        roster.label(item.payer_member_id), [(roster.label(m), s) for m, s in shares],
        item.needs_review, notes, _split_note(roster, item))


DUP_SHOW = 2        # 可能重複的帳最多列幾筆
DUP_DESC = 8        # 提示裡的帳目說明最多幾個字


def _dup_note(conn, roster: Roster, ctx: Ctx, item: NewExpense) -> str | None:
    """可能重複記帳的提醒（只提醒、不擋、不影響結算；§8.6）。

    只比可驗證的事實：同群組、有效、都是一般記帳（不比還款）、同幣別、同金額、同交易日期，
    而且不是同一個事件寫的帳（一句多筆、一次多張圖彼此不提醒；新寫的這筆也因此被排除）。
    不要求付款人相同（各自記同一餐時，沒寫付款人就會各記成自己付）；付款人相同的排前面。"""
    if item.kind != "expense":
        return None
    rows = conn.execute(
        "SELECT seq_no, description, merchant, payer_member_id FROM expenses "
        "WHERE group_id=? AND occurred_on=? AND status='active' AND kind='expense' "
        "AND currency=? AND amount_minor=? AND source_event_id<>? "
        "ORDER BY payer_member_id=? DESC, seq_no DESC LIMIT ?",
        (ctx.group_id, item.occurred_on, item.currency, item.amount_minor, ctx.event_id,
         item.payer_member_id, DUP_SHOW)).fetchall()
    if not rows:
        return None
    refs = []
    for r in rows:
        desc = r["description"] or r["merchant"] or ""
        desc = desc if len(desc) <= DUP_DESC else desc[:DUP_DESC] + "…"
        payer = roster.label(r["payer_member_id"]) + " 付"
        refs.append(f"#{r['seq_no']}（{desc + '，' if desc else ''}{payer}）")
    return f"⚠ 跟 {'、'.join(refs)}同一天同金額，是不是記了兩次？"


def _split_note(roster: Roster, item: NewExpense) -> str | None:
    return ledger.split_note(item.split, item.amount_minor, roster.label, item.currency) if item.split else None


def _card(roster: Roster, seq: int, item: NewExpense, notes: list[str], dup: str | None = None,
          edit_url: str | None = None, active: set[int] | None = None, tr: str | None = None,
          default: set[int] | None = None) -> dict:
    """active／default：寫入交易內讀的啟用成員、預設名單 id；沒給 → 用 roster。
    記帳卡精簡版的群組人數看啟用成員；「是不是全部的人」比的是預設名單（virtual-members §5.5）。"""
    shares = ledger.item_shares(item)
    active = active if active is not None else {r["member_id"] for r in roster.active}
    default = default if default is not None else {r["member_id"] for r in roster.default}
    return {"dup": dup, "seq_no": seq, "description": item.description, "merchant": item.merchant, "currency": item.currency,
            "amount_minor": item.amount_minor, "payer": roster.label(item.payer_member_id),
            "shares": [(roster.label(m), s) for m, s in shares], "needs_review": item.needs_review,
            "notes": notes, "custom": bool(item.split), "split_note": _split_note(roster, item), "edit_url": edit_url,
            "tr": tr, "group_size": len(active), "everyone": {m for m, _ in shares} == default}


def _edit_url(settings: Settings, ctx: Ctx, seq: int, item: NewExpense) -> str | None:
    """記帳卡〔✏️ 修改〕（有設定 LIFF 才有；還款沒有）。"""
    if item.kind == "repayment" or not settings.liff_enabled:
        return None
    from .. import liff
    return liff.edit_url(settings, ctx.group_id, seq)


def _with_cards(settings: Settings, reply: Reply, cards: list[dict], extra: list[str]) -> Reply:
    """記帳結果改用卡片（含確認／刪除按鈕）；超過限制或關閉 Flex → 保持純文字。"""
    if not settings.settle_flex or not cards:
        return reply
    from .. import flex
    alt = "；".join(f"#{c['seq_no']} {fmt.money(c['currency'], c['amount_minor'])}"
                    + ("（待確認）" if c["needs_review"] else "") + ("（可能重複）" if c.get("dup") else "")
                    for c in cards)
    msg = flex.entry_message(cards, "記帳：" + alt)
    if msg is not None:
        reply.messages = [msg] + ([fmt.pack(extra)[0]] if extra else [])
    return reply


def commit_text(db: Database, settings: Settings, ctx: Ctx, roster: Roster, item: NewExpense) -> Reply:
    try:
        with db.write() as conn:
            ensure_open(conn, ctx, settings)
            seq = ledger.create_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, item,
                                        group_conf.max_split(conn, settings, ctx.group_id),
                                        max_amount_minor=settings.max_amount_minor)
            dup = _dup_note(conn, roster, ctx, item)
            reply = Reply([_created_text(roster, seq, item, [], dup)], {"seq_nos": [seq]})
            active = ledger.active_ids(conn, ctx.group_id)          # 交易內讀（roster 是交易前載入的）
            _with_cards(settings, reply, [_card(roster, seq, item, [], dup, _edit_url(settings, ctx, seq, item),
                                                active, trip_ref_of(settings),
                                                ledger.default_ids(conn, ctx.group_id))], [])
            close_job(conn, ctx, reply)
            return reply
    except LedgerError as exc:
        return Reply([str(exc)], {"error": "ledger"})


def _llm_split(p: EntryPlan, result: ExtractionResult, max_split: int = ledger.MAX_SPLIT) -> tuple[int, list[int]]:
    """規則沒指定時才採用 LLM 的付款人／分攤者；key 必須是本群組可用成員。"""
    valid = {f"m{i}": i for i in p.roster_ids}        # key 合法性：啟用成員

    def key(k: str) -> int:
        if k not in valid:
            raise EntryError("讀不懂付款人或分攤者，請用文字指定（例：阿明付 我跟阿明分）")
        return valid[k]

    payer = p.payer_id if p.payer_explicit or result.payer_key is None else key(result.payer_key)
    ids = p.participant_ids
    if not p.split_explicit:
        if result.participant_keys:
            ids = [key(k) for k in result.participant_keys]
        elif result.exclude_keys:
            excluded = {key(k) for k in result.exclude_keys}
            ids = [i for i in p.default_ids if i not in excluded]     # 「除了某人」：從預設名單扣
    if not ids or len(set(ids)) != len(ids) or len(ids) > max_split:
        raise EntryError("分攤者不正確，請用文字指定（例：我跟阿明分）")
    return payer, ids


def _read_items(r: Receipt) -> str:
    parts = [("小計", r.subtotal), ("折扣", r.discount), ("服務費", r.service_charge),
             ("稅", r.tax), ("Rounding", r.rounding), ("總額", r.total)]
    return "、".join(f"{n} {v}" for n, v in parts if v is not None)


def _receipt_date(settings: Settings, ctx: Ctx, r: Receipt, default: str) -> tuple[str, str | None]:
    if not r.date:
        return default, None
    event_day = local_date(settings, ctx.event_at)
    try:
        d = date.fromisoformat(r.date)
    except ValueError:
        d = None
    if d is None or not (event_day - timedelta(days=DATE_PAST_DAYS) <= d <= event_day + timedelta(days=1)):
        return default, f"收據日期 {r.date} 看起來不對，帳目日期先用 {default}"
    return d.isoformat(), None


def _line_items(settings, ctx, r: Receipt, currency: str | None = None) -> list[dict] | None:
    """一張圖是多筆不同消費（不同日期或店家）→ [{date, merchant, amount_minor}]；不是 → None。
    currency＝已決定的幣別 → 每列用該幣別規則解析（上限、零小數）；有一列不合 → None（退回收據總額）。
    幣別還沒決定（讀不到／OTHER）→ 寬鬆規則，等按鈕選了幣別、寫入時再驗。"""
    if len(r.line_items) < 2:
        return None
    if len({x["date"] for x in r.line_items}) < 2 and len({x["merchant"] for x in r.line_items}) < 2:
        return None
    event_day = local_date(settings, ctx.event_at)
    out = []
    for x in r.line_items:
        try:
            amount = ledger.parse_amount_minor(x["amount"], currency, max_minor=settings.max_amount_minor)
        except AmountError:
            return None
        day = None
        if x["date"]:
            try:
                d = date.fromisoformat(x["date"])
                if event_day - timedelta(days=DATE_PAST_DAYS) <= d <= event_day + timedelta(days=1):
                    day = d.isoformat()
            except ValueError:
                pass
        out.append({"date": day, "merchant": x["merchant"], "amount_minor": amount})
    return out


def _image_item(settings, ctx, p: EntryPlan, r: Receipt, img: ImageRef, idx: int,
                payer: int, ids: list[int], description: str | None):
    """回傳 (NewExpense, notes)、Ask（要按按鈕決定）或跳過原因字串。"""
    tag = f"第 {idx + 1} 張：" if p.count > 1 else ""
    if not r.is_receipt:
        return f"{tag}看起來不是收據，略過"
    notes: list[str] = []
    review: list[str] = []
    # 一張圖的幣別（§5.5）：收據的 currency 與每列的 currency（null 不算）；兩種以上 → 不記帳、請分開記
    read = list(dict.fromkeys(c for c in [r.currency, *(x.get("currency") for x in r.line_items)] if c))
    if len(read) >= 2 and p.override_minor is None:
        return f"{tag}這張圖有不同幣別的消費（{'、'.join(foreign_label(c) for c in read)}），請分開記"
    seen = read[0] if len(read) == 1 else None     # 手動指定金額時混幣不擋，但也不從中挑一個（沒寫幣別 → 按鈕問）
    currency = p.override_currency or (seen if is_supported(seen) else None)
    symbol_ask: tuple[str, ...] = ()
    if p.symbol_codes and not p.override_currency:   # 文字寫了單獨 $／¥：收據幣別要對得上，否則照文字規則
        if seen not in p.symbol_codes:
            currency, symbol_ask = p.symbol_code, p.symbol_ask
    # 不支援的幣別（文字寫了 ZAR…、或收據讀到 OTHER）：不能默默記成預設幣別 → 按鈕選，並標待確認
    foreign = p.foreign or ("OTHER" if seen == "OTHER" and not p.override_currency and not p.symbol_codes
                            else None)
    if foreign:
        currency = None
        review.append(f"幣別是 {foreign_label(foreign)}（不在支援清單），金額沒有換算")
    lines = _line_items(settings, ctx, r, currency) if p.override_minor is None else None
    if lines is not None:
        if r.confidence == "low":
            review.append("辨識信心低")
        raw = {"receipt": r.as_dict(), "review": review, "list": True}
        base = NewExpense(
            payer_member_id=payer, participant_ids=ids, amount_minor=0, currency=currency or "",
            occurred_on=p.occurred_on, source="image", source_item_index=idx, description=description,
            category=r.category, raw_extraction=json.dumps(raw, ensure_ascii=False), needs_review=bool(review),
            image_message_id=img.message_id)
        from ..choices import item_dict
        return Ask("list", {"base": item_dict(base, []), "lines": lines, "currency": currency,
                            "description": description, "date_explicit": p.date_explicit,
                            "notes": [f"原因：{x}" for x in review],
                            **({"foreign": foreign} if foreign else {})})
    if p.override_minor is not None:
        amount = p.override_minor
        ocr = f"{r.currency or ''} {r.total}".strip() if r.total else "讀不到"
        notes.append(f"金額為手動指定（OCR：{ocr}）")
        arith = (None, None)
    else:
        if r.total is None:
            return f"{tag}讀不到總額，請引用這張圖並補「金額 MYR 86.40」"
        try:
            amount = ledger.parse_amount_minor(r.total, currency, max_minor=settings.max_amount_minor)
        except AmountError as exc:
            return f"{tag}讀到的總額 {r.total} 不合法（{exc.message}），請引用這張圖補金額"
        arith = arithmetic_check(r)
        if arith[0] == "mismatch":
            review.append(f"驗算不符，讀到：{_read_items(r)}")
    if r.confidence == "low" and p.override_minor is None:
        review.append("辨識信心低")
    occurred, date_note = (p.occurred_on, None) if p.date_explicit else \
        _receipt_date(settings, ctx, r, p.occurred_on)
    if date_note:
        review.append(date_note)
    elif not p.date_explicit and not r.date:
        notes.append("日期用今天（收據上沒讀到日期）")
    raw = {"receipt": r.as_dict(), "arith": arith[0], "arith_alt": arith[1], "review": review,
           "override": {"amount_minor": p.override_minor, "currency": p.override_currency}
           if p.override_minor is not None or p.override_currency else None}
    item = NewExpense(
        payer_member_id=payer, participant_ids=ids, amount_minor=amount, currency=currency or "",
        occurred_on=occurred, source="image", source_item_index=idx,
        description=description, merchant=r.merchant, category=r.category,
        raw_extraction=json.dumps(raw, ensure_ascii=False), needs_review=bool(review),
        image_message_id=img.message_id)
    notes = notes + [f"原因：{x}" for x in review]
    if currency is None:
        from ..choices import item_dict
        return Ask("currency", {"items": [item_dict(item, notes)], **({"foreign": foreign} if foreign else {}),
                                **({"choices": list(symbol_ask)} if symbol_ask else {})})
    return item, notes


def commit_items(conn, settings: Settings, ctx: Ctx, planned: list[tuple[NewExpense, list[str]]]
                 ) -> tuple[list[str], list[dict], list[int], list[str]]:
    """交易內寫入（呼叫端持有交易）。回傳 (文字, 卡片, 編號, 被擋下的說明)。"""
    roster = Roster(conn, ctx.group_id)
    max_split = group_conf.max_split(conn, settings, ctx.group_id)     # 當下資料庫的上限（不用事件開始時的舊值）
    created, cards, seq_nos, blocks = [], [], [], []
    for item, notes in planned:
        if item.image_message_id is not None:
            owner = ledger.image_owner(conn, ctx.group_id, item.image_message_id)
            if owner is not None:  # 另一個命令已先記這張（交易內再次檢查）
                if ctx.images is not None:     # 規則路徑選定的那幾張：任何一張用不了整筆不記（§5.4-F）
                    raise _Abort(_owner_text(owner))
                blocks.append(_owner_text(owner))
                continue
        try:
            seq = ledger.create_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, item, max_split,
                                        max_amount_minor=settings.max_amount_minor)
        except LedgerError as exc:
            raise _Abort(str(exc)) from None
        seq_nos.append(seq)
        dup = _dup_note(conn, roster, ctx, item)
        created.append(_created_text(roster, seq, item, notes, dup))
        cards.append(_card(roster, seq, item, notes, dup, _edit_url(settings, ctx, seq, item),
                         tr=trip_ref_of(settings)))
    return created, cards, seq_nos, blocks


def items_reply(settings: Settings, created, cards, seq_nos, blocks) -> Reply:
    texts = created + blocks if created else ["沒有新增帳目"] + blocks
    reply = Reply(texts, {"seq_nos": seq_nos, "skipped": len(blocks)})
    return _with_cards(settings, reply, cards, blocks)


def _pinned_still_usable(conn, ctx: Ctx) -> None:
    """規則路徑選定的那幾張（ctx.images）：寫入或出題的交易內再驗一次每一張都還能用（沒被記走、沒清掉）；
    任何一張不行 → 整批不記、也不出題（virtual-members §5.4-F；不只看進了 planned 的那幾張）。"""
    if ctx.images is not None and isinstance(bad := pinned_images(conn, ctx, ctx.images), str):
        raise _Abort(bad)


IMAGE_EXAMPLE = "長按照片回覆：@我 金額 MYR 86.40 全部分"
TEXT_EXAMPLE = "@我 晚餐 120 全部分"


def commit_extraction(db: Database, settings: Settings, ctx: Ctx, p: EntryPlan,
                      images: list[ImageRef], result: ExtractionResult) -> Reply:
    has_list = any(len(r.line_items) >= 2 for r in result.receipts)
    if result.needs_clarification and not has_list:
        reason = "需要確認：" + (result.clarification_reason or "看不懂這則記帳")
        with db.write() as conn:
            ensure_open(conn, ctx, settings)
            _pinned_still_usable(conn, ctx)
            reply = clarify_reply(conn, settings, ctx, reason, IMAGE_EXAMPLE if images else TEXT_EXAMPLE)
            close_job(conn, ctx, reply)
            return reply
    with db.read() as conn:
        max_split = group_conf.max_split(conn, settings, ctx.group_id)
    try:
        payer, ids = _llm_split(p, result, max_split)
    except EntryError as exc:
        return Reply([str(exc)], {"error": "entry"})
    description = p.description or result.description

    planned: list[tuple[NewExpense, list[str]]] = []
    asks: list[Ask] = []
    blocks: list[str] = []
    for idx, (r, img) in enumerate(zip(result.receipts, images)):
        out = _image_item(settings, ctx, p, r, img, idx, payer, ids, description)
        if isinstance(out, Ask):
            asks.append(out)
        elif isinstance(out, tuple):
            planned.append(out)
        else:
            blocks.append(out)

    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        _pinned_still_usable(conn, ctx)
        if asks and not planned:
            reply = ask_reply(conn, settings, ctx, asks[0])
            if len(asks) > 1:
                reply.texts.append(f"另外 {len(asks) - 1} 張也需要確認，選完這題後請再引用那幾張")
            if blocks:
                reply.texts += blocks
                if reply.messages:
                    reply.messages.append(fmt.pack(blocks)[0])
            close_job(conn, ctx, reply)
            return reply
        created, cards, seq_nos, more = commit_items(conn, settings, ctx, planned)
        blocks += more
        if asks:
            blocks.append(f"另外 {len(asks)} 張需要你選擇（例如幣別或要不要合併），請單獨引用那張再叫我一次")
        reply = items_reply(settings, created, cards, seq_nos, blocks)
        close_job(conn, ctx, reply)
        return reply


def commit_extraction_safe(db, settings, ctx, p, images, result) -> Reply:
    """驗證＋寫入；任何錯誤回覆也會結束事件。成員在 LLM 期間被停用等 → 整批 rollback。"""
    try:
        reply = commit_extraction(db, settings, ctx, p, images, result)
    except _Abort as exc:
        reply = Reply([str(exc)], {"error": "ledger"})
    return respond(db, settings, ctx, reply)
