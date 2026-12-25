"""寫入：文字記帳、LLM 抽取結果驗證後交易式寫入、記帳卡片。"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, timedelta
from decimal import Decimal

from .. import format as fmt
from .. import ledger
from ..config import Settings
from ..currency import is_supported, unit
from ..context import Ctx, Reply, close_job, ensure_open, local_date, respond
from ..db import Database
from .. import group_conf
from ..group_conf import trip_ref_of
from ..extractor import ExtractionResult, Receipt, arithmetic_check
from ..ledger import AmountError, LedgerError, NewExpense
from .asks import clarify_reply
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


def _dup_ref(roster: Roster, r) -> str:
    desc = r["description"] or r["merchant"] or ""
    desc = desc if len(desc) <= DUP_DESC else desc[:DUP_DESC] + "…"
    return f"#{r['seq_no']}（{desc + '，' if desc else ''}{roster.label(r['payer_member_id'])} 付）"


def _sha256(path: str) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _size(path: str) -> int | None:
    try:
        return os.stat(path).st_size
    except (OSError, ValueError):
        return None


def _photo_dup_note(conn, roster: Roster, ctx: Ctx, item: NewExpense) -> str | None:
    """同一張照片又記一次（DP-01）：同群組、沒清掉、已記在有效帳上的別張圖，檔案內容完全相同。
    先比大小、大小一樣才算 sha256（即時算、不存）；檔案不在或讀不到就跳過。同一事件的也算（同一批傳了兩次）。"""
    if item.image_message_id is None:
        return None
    me = conn.execute("SELECT path FROM images WHERE message_id=? AND group_id=?",
                      (item.image_message_id, ctx.group_id)).fetchone()
    if me is None or (size := _size(me["path"])) is None:
        return None
    rows = conn.execute(
        "SELECT i.path, e.seq_no, e.description, e.merchant, e.payer_member_id FROM images i "
        "JOIN expenses e ON e.expense_id=i.expense_id "
        "WHERE i.group_id=? AND e.group_id=? AND i.message_id<>? AND i.purged_at IS NULL AND e.status='active' "
        "ORDER BY e.seq_no DESC",
        (ctx.group_id, ctx.group_id, item.image_message_id)).fetchall()
    mine: str | None = None
    hits = []
    for r in rows:
        if _size(r["path"]) != size:
            continue
        mine = mine or _sha256(me["path"])
        if mine is None:
            return None
        if _sha256(r["path"]) == mine and all(h["seq_no"] != r["seq_no"] for h in hits):
            hits.append(r)
            if len(hits) >= DUP_SHOW:
                break
    if not hits:
        return None
    return f"⚠ 這張照片跟 {'、'.join(_dup_ref(roster, r) for r in hits)}是同一張，是不是記了兩次？"


def _dup_note(conn, roster: Roster, ctx: Ctx, item: NewExpense) -> str | None:
    """可能重複記帳的提醒（只提醒、不擋、不影響結算；§8.6）。

    先看照片（_photo_dup_note）：這筆的收據照片跟已記帳的照片完全同一張 → 只回照片的提醒。
    否則看同日同金額，只比可驗證的事實：同群組、有效、都是一般記帳（不比還款）、同幣別、同金額、同交易日期，
    而且不是同一個事件寫的帳（一句多筆、一次多張圖彼此不提醒；新寫的這筆也因此被排除）。
    不要求付款人相同（各自記同一餐時，沒寫付款人就會各記成自己付）；付款人相同的排前面。"""
    if (photo := _photo_dup_note(conn, roster, ctx, item)) is not None:
        return photo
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
    return f"⚠ 跟 {'、'.join(_dup_ref(roster, r) for r in rows)}同一天同金額，是不是記了兩次？"


def _no_rate_note(conn, settings: Settings, ctx: Ctx, item: NewExpense) -> str | None:
    """沒有兆豐牌價的幣別（印度盧比等）在這個群組的第一筆有效帳、而且還沒有匯率 → 教怎麼設（只提醒這一次）。
    剛寫入的這筆也算在內，所以同一則訊息記好幾筆只有第一筆出。"""
    if item.kind != "expense":
        return None
    from ..commands.settle_fx import no_usd_note
    if (note := no_usd_note(conn, settings, ctx.group_id, item.currency)) is None:
        return None
    n = conn.execute("SELECT COUNT(*) FROM expenses WHERE group_id=? AND currency=? AND status='active' "
                     "AND kind='expense'", (ctx.group_id, item.currency)).fetchone()[0]
    return "⚠ " + note if n == 1 else None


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
            notes = [n] if (n := _no_rate_note(conn, settings, ctx, item)) else []
            reply = Reply([_created_text(roster, seq, item, notes, dup)], {"seq_nos": [seq]})
            active = ledger.active_ids(conn, ctx.group_id)          # 交易內讀（roster 是交易前載入的）
            _with_cards(settings, reply, [_card(roster, seq, item, notes, dup, _edit_url(settings, ctx, seq, item),
                                                active, trip_ref_of(settings),
                                                ledger.default_ids(conn, ctx.group_id))], [])
            close_job(conn, ctx, reply)
            return reply
    except LedgerError as exc:
        return Reply([str(exc)], {"error": "ledger"})


def _read_items(r: Receipt) -> str:
    parts = [("小計", r.subtotal), ("折扣", r.discount), ("服務費", r.service_charge),
             ("稅", r.tax), ("Rounding", r.rounding), ("總額", r.total)]
    return "、".join(f"{n} {v}" for n, v in parts if v is not None)


def _receipt_date(settings: Settings, ctx: Ctx, r: Receipt, default: str) -> tuple[str, str | None]:
    if not r.date:
        return default, None
    event_day = local_date(settings, ctx.said_at or ctx.event_at)   # 原句的時間（按鈕、長按回覆在之後才到）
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
    event_day = local_date(settings, ctx.said_at or ctx.event_at)   # 原句的時間（按鈕、長按回覆在之後才到）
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


class _Clarify(Exception):
    """收據的分法對不上、或要問發話者（image-custom-split §5.2）→ 不記帳，出收據分攤提問卡（§5.4；receipt_ask）。
    mismatch：指定金額加總跟總額對不上時的 (總額, 幣別)——提問卡照 Q2 給按鈕；其他原因 None。
    review：到這裡已知的待確認原因（收據本身的：幣別、驗算），存進提問卡 payload。
    per_image：是這張圖自己的問題（指定金額加總跟這張的總額對不上；§5.2 表的「分攤對不上」）→ 好幾張時排隊一張一張問；
    False＝整句的分法本身不明（誰付、誰分、模型要問）→ 好幾張時照舊只問一次（不排隊）。"""

    def __init__(self, reason: str, mismatch: tuple[int, str | None] | None = None, per_image: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.mismatch = mismatch
        self.per_image = per_image
        self.review: list[str] = []


def _short(minor: int, currency: str | None) -> str:
    from ..intent import _short as short
    return short(minor, currency)


def _written_sum(roster: Roster, result: ExtractionResult, currency: str | None) -> tuple[list[str], int] | None:
    """模型讀到的指定金額：(每組的寫法「Remus 100」「阿明、小王 各 30」, 加總最小單位)；沒有 portion 或算不出來 → None。"""
    terms, taken = [], 0
    try:
        for i, (a, keys) in enumerate(result.portions):
            value = ledger.parse_amount_minor(a, max_minor=10 ** 12)
            weights = result.portion_weights[i] if i < len(result.portion_weights) else {}
            who = "、".join(roster.label(int(k[1:])) for k in keys)
            if i < len(result.portion_per_member) and result.portion_per_member[i]:
                terms.append(f"{who} 各 {_short(value, currency)}")
                taken += value * sum(weights.get(k, 1) for k in keys)
            else:
                terms.append(f"{who} {_short(value, currency)}")
                taken += value
    except (AmountError, ValueError):
        return None
    return (terms, taken) if terms else None


def _sum_reason(roster: Roster, result: ExtractionResult, amount: int, currency: str | None,
                override: bool, summed: bool) -> str | None:
    """指定金額加總跟總額對不上時，講清楚對不上在哪（擁有者裁決 Q2 的第一行）：
    「收據總額 170，你寫的 Remus 100＋帥哥馬克 80＝180，多了 10」／「少了 10」／rest 有人而已經分完 →
    「…，已經分完，其他人分不到」；summed＝總額是品項加總 → 寫「品項加總 796」。
    加總其實對得上（例如是零小數幣別的問題）或算不出來 → None。"""
    got = _written_sum(roster, result, currency)
    if got is None:
        return None
    terms, taken = got
    wrote ="＋".join(terms) + (f"＝{_short(taken, currency)}" if len(terms) > 1 or "各" in terms[0] else "")
    head = f"{'你寫的實付金額' if override else '品項加總' if summed else '收據總額'} {_short(amount, currency)}，你寫的 {wrote}"
    if not result.rest_keys:
        if taken > amount:
            return f"{head}，多了 {_short(taken - amount, currency)}"
        if taken < amount:
            return f"{head}，少了 {_short(amount - taken, currency)}"
        return None
    return f"{head}，已經分完，其他人分不到" if taken >= amount else None


def _people(settings: Settings, ctx: Ctx, p: EntryPlan, result: ExtractionResult, roster: Roster, amount: int,
            currency: str | None, override: bool, summed: bool = False) -> tuple[int, list[int], dict | None]:
    """付款人、分攤者、分法：跟文字記帳同一套事實檢查（intent.resolve_people；§5.0、§5.2），總額用這張的。
    對不上或要問 → _Clarify；不能記（名單沒確認、超過人數、@ 的人沒登記）→ EntryError。"""
    from .. import intent
    try:
        return intent.resolve_people(settings, ctx, p, result, roster, amount, currency)
    except intent.NeedsAnswer as exc:
        mismatch = _sum_reason(roster, result, amount, currency, override, summed) if exc.field == "sum" else None
        raise _Clarify(mismatch or result.clarification_reason or exc.question,
                       (amount, currency) if mismatch else None, per_image=exc.field == "sum") from None


def _all_written(p: EntryPlan, result: ExtractionResult) -> Decimal | None:
    """每個人都寫了金額：至少一個 portion、rest 明寫 {members: []}（null 不算）、每個金額都寫在原文 → 加總；否則 None。"""
    from .. import intent
    return intent._written_portions_total(p, result) if result.rest_closed else None


def _sum_confirms(p: EntryPlan, result: ExtractionResult, r: Receipt) -> bool:
    """每個人都寫了金額（_all_written）、加總剛好等於收據讀到的總額：
    使用者的數字獨立印證了總額 → 不標「辨識信心低」（驗算不符照標；§5.2「待確認」）。"""
    written = _all_written(p, result)
    return written is not None and r.total is not None and written == Decimal(r.total)


def wants_items(p: EntryPlan, result: ExtractionResult, r: Receipt) -> bool:
    """這張沒讀到總額、使用者也沒給 → 要再讀品項加總（worker/image_flow.py `_sum_missing_totals`）。
    多筆消費的清單、寫了實付總額、每個人都寫了金額（用寫的加總）都不用。"""
    return (r.is_receipt and r.total is None and len(r.line_items) < 2 and result.total_override is None
            and _all_written(p, result) is None)


def receipt_currency(p: EntryPlan, r: Receipt) -> str | None:
    """已知的幣別：使用者明寫的 → 收據讀到的；不知道或不支援 → None。"""
    return p.override_currency or (r.currency if is_supported(r.currency) else None)


def _amount_example(settings: Settings, p: EntryPlan, currencies: set[str | None]) -> str:
    """補金額的例子「金額 TWD 86.40」：使用者寫的幣別（沒貼著金額的「都是台幣」也算，只用在例子）→ 收據讀到的
    （currencies；好幾張不一樣就不用）→ 群組預設。"""
    weak, read = p.parsed.weak, currencies - {None}
    code = (p.override_currency or (weak[0] if len(weak) == 1 else None)
            or (next(iter(read)) if len(read) == 1 else None) or settings.default_currency)
    return f"金額 {code} {'350' if unit(code) == 100 else '86.40'}"


def _summed_note(r: Receipt, currency: str | None) -> str:
    """總額是品項加總的待確認原因：「圖上讀不到總額，用 9 樣品項加起來扣折扣 91」。"""
    read = r.summed_items
    tax = read["tax"] if read["tax_included"] is False else None
    parts = []
    for name, value, sign in (("服務費", read["service_charge"], 1), ("稅", tax, 1),
                              ("尾數", read["rounding"], 1), ("折扣", read["discount"], -1)):
        if v := Decimal(value or 0) * sign:
            parts.append(f"{'加' if v > 0 else '扣'}{name} {_short(int(abs(v) * 100), currency)}")
    return f"圖上讀不到總額，用 {len(read['items'])} 樣品項加起來{'、'.join(parts)}"


def _override_amount(settings: Settings, p: EntryPlan, result: ExtractionResult) -> int:
    """使用者寫的實付總額：要是原文寫的數字（或原文寫法換算相符；同文字路徑 intent._written）。"""
    from .. import intent
    if not intent._written(p, result.total_override, result.total_override_text):
        raise _Clarify(result.clarification_reason
                       or f"讀到你寫的實付金額 {result.total_override}，但句子裡沒有這個數字")
    try:     # 只有原文明寫的幣別先驗（同補金額的舊規則）；照收據讀到的幣別 → 寫入驗證把關（訊息帶金額與例子）
        return ledger.parse_amount_minor(result.total_override, p.override_currency,
                                         max_minor=settings.max_amount_minor)
    except AmountError as exc:
        raise EntryError(exc.message) from None


def _image_item(settings, ctx, p: EntryPlan, r: Receipt, img: ImageRef, idx: int, roster: Roster,
                result: ExtractionResult, forced_total: int | None = None):
    """回傳 (NewExpense, notes)、Ask（要按按鈕決定）或跳過原因字串；分法對不上或要問 → _Clarify。
    分法（付款人、分攤者、指定金額、份數、實付總額）以讀圖模型的理解為準，程式驗事實（§5.2）。
    forced_total：收據分攤提問卡〔實付 390，…〕按鈕的總額（程式從使用者寫的每人金額加出來的，不是原文數字）；
    跟使用者寫了實付總額一樣當補金額（註明「金額為手動指定（OCR：…）」、略過總額類待確認原因；§5.2）。"""
    tag = f"第 {idx + 1} 張：" if p.count > 1 else ""
    if not r.is_receipt:
        return f"{tag}看起來不是收據，略過"
    notes: list[str] = []
    review: list[str] = []
    # 使用者寫了實付總額（「380」）＝現在的補金額；提問卡的〔實付 390〕按鈕也是
    override = result.total_override is not None or forced_total is not None
    # 一張圖的幣別（§5.5）：收據的 currency 與每列的 currency（null 不算）；兩種以上 → 不記帳、請分開記
    read = list(dict.fromkeys(c for c in [r.currency, *(x.get("currency") for x in r.line_items)] if c))
    if len(read) >= 2 and not override:                 # 只有實付總額能略過混幣阻擋；指定分攤不能（§5.2）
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
    description = result.description
    lines = _line_items(settings, ctx, r, currency) if not override else None
    if lines is not None:
        if r.confidence == "low":
            review.append("辨識信心低")
        # 分法先用「合併」的總額驗（指定金額只能合併成一筆；只有份數 → 合併／分開都照套）
        try:
            payer, ids, split = _people(settings, ctx, p, result, roster, sum(x["amount_minor"] for x in lines),
                                        currency, False)
        except _Clarify as exc:
            exc.review = list(review)
            raise
        raw = {"receipt": r.as_dict(), "review": review, "list": True}
        base = NewExpense(
            payer_member_id=payer, participant_ids=ids, amount_minor=0, currency=currency or "",
            occurred_on=p.occurred_on, source="image", source_item_index=idx, description=description,
            category=r.category, raw_extraction=json.dumps(raw, ensure_ascii=False), needs_review=bool(review),
            image_message_id=img.message_id, split=split)
        from ..choices import item_dict
        return Ask("list", {"base": item_dict(base, []), "lines": lines, "currency": currency,
                            "description": description, "date_explicit": p.date_explicit,
                            "notes": [f"原因：{x}" for x in review],
                            **({"merge_only": True} if split and split.get("portions") else {}),
                            **({"foreign": foreign} if foreign else {})})
    if override:
        amount = forced_total if forced_total is not None else _override_amount(settings, p, result)
        ocr = f"{r.currency or ''} {r.total}".strip() if r.total and not r.summed_items else "讀不到"
        notes.append(f"金額為手動指定（OCR：{ocr}）")
        arith = (None, None)
    elif r.total is not None:
        try:
            amount = ledger.parse_amount_minor(r.total, currency, max_minor=settings.max_amount_minor)
        except AmountError as exc:
            return f"{tag}{'品項加起來' if r.summed_items else '讀到的總額'} {r.total} 不合法（{exc.message}），請引用這張圖補金額"
        arith = arithmetic_check(r) if not r.summed_items else (None, None)
        if r.summed_items:
            review.append(_summed_note(r, currency))
        elif arith[0] == "mismatch":
            review.append(f"驗算不符，讀到：{_read_items(r)}")
    else:
        # 總額讀不到：只有「每個人都寫了金額」（不用總額−其他的容錯）才用加總當總額（§5.2「收據讀到的不完整」）；
        # 多筆品項的收據（清單驗證沒過才走到這）照舊請補金額
        written = _all_written(p, result) if len(r.line_items) < 2 else None
        if written is None:
            return f"{tag}讀不到總額，請引用這張圖並補「{_amount_example(settings, p, {receipt_currency(p, r)})}」"
        try:
            amount = ledger.parse_amount_minor(str(written), currency, max_minor=settings.max_amount_minor)
        except AmountError as exc:
            raise EntryError(exc.message) from None
        notes.append(f"收據總額讀不到，總額用你寫的加總 {_short(amount, currency)}")
        arith = (None, None)
    try:
        payer, ids, split = _people(settings, ctx, p, result, roster, amount, currency, override,
                                    bool(r.summed_items))
    except _Clarify as exc:
        exc.review = list(review)
        raise
    if r.confidence == "low" and not override and not r.summed_items and not _sum_confirms(p, result, r):
        review.append("辨識信心低")
    occurred, date_note = (p.occurred_on, None) if p.date_explicit else \
        _receipt_date(settings, ctx, r, p.occurred_on)
    if date_note:
        review.append(date_note)
    elif not p.date_explicit and not r.date:
        notes.append("日期用今天（收據上沒讀到日期）")
    raw = {"receipt": r.as_dict(), "arith": arith[0], "arith_alt": arith[1], "review": review,
           "override": {"amount_minor": amount if override else None, "currency": p.override_currency}
           if override or p.override_currency else None}
    if r.summed_items:      # receipt 只留圖上讀到的（沒有總額）；品項存成逐項分帳那份，按〔🧾 逐項分〕不用再讀
        raw["receipt"] = {**r.as_dict(), "total": None}
        raw["items_read"] = {**raw["receipt"].pop("summed_items"), "ok": True}
    item = NewExpense(
        payer_member_id=payer, participant_ids=ids, amount_minor=amount, currency=currency or "",
        occurred_on=occurred, source="image", source_item_index=idx,
        description=description, merchant=r.merchant, category=r.category,
        raw_extraction=json.dumps(raw, ensure_ascii=False), needs_review=bool(review),
        image_message_id=img.message_id, split=split)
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
        if hint := _no_rate_note(conn, settings, ctx, item):
            notes = [*notes, hint]
        created.append(_created_text(roster, seq, item, notes, dup))
        cards.append(_card(roster, seq, item, notes, dup, _edit_url(settings, ctx, seq, item),
                         tr=trip_ref_of(settings)))
    # 全部寫完才判斷〔🧾 逐項分〕：一張收據分開記時，第一筆寫好當下還看不到後面的兄弟帳，會誤出按鈕
    from ..commands.common import items_url
    for card, seq in zip(cards, seq_nos, strict=True):
        card["items_url"] = items_url(conn, settings, ctx.group_id, seq)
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


TEXT_EXAMPLE = "@我 晚餐 120 全部分"


def _clarify(db: Database, settings: Settings, ctx: Ctx, reason: str, p: EntryPlan, result: ExtractionResult,
             images: list[ImageRef]) -> Reply:
    example = TEXT_EXAMPLE
    if images:
        money = _amount_example(settings, p, {receipt_currency(p, r) for r in result.receipts})
        example = f"長按照片回覆：@我 {money} 全部分"
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        _pinned_still_usable(conn, ctx)
        reply = clarify_reply(conn, settings, ctx, "需要確認：" + reason, example)
        close_job(conn, ctx, reply)
        return reply


def commit_extraction(db: Database, settings: Settings, ctx: Ctx, p: EntryPlan,
                      images: list[ImageRef], result: ExtractionResult, follow: dict | None = None) -> Reply:
    """follow：長按回覆收據分攤提問卡之後的再理解（receipt_ask.followup_plan 給的）：寫帳或出下一題的
    同一個交易裡才關掉那一題（receipt_ask.settle；題目已關或圖不能用 → 不寫）。

    好幾張圖都要按按鈕（幣別、一張多筆、分攤對不上；§5.2 表）→ 能入帳的照記，要問的排隊（image_queue）一題一題問：
    同一次回覆是記帳卡＋第一題，答完自動出下一題。整句的分法本身不明（模型整句要問、給了選項、誰付誰分對不上）
    → 不是哪一張的問題，照舊只問一次「需要確認」（不排隊）。"""
    from . import image_queue, receipt_ask
    has_list = any(len(r.line_items) >= 2 for r in result.receipts)
    single = len(images) == 1 and p.count == 1
    follow_n = (follow or {}).get("n")

    def n_of(idx: int) -> int | None:      # 好幾張時「第幾張」；單張（含長按回覆排隊中的那張：用題目記的）
        return follow_n if single else idx + 1

    with db.read() as conn:
        roster = Roster(conn, ctx.group_id)
    if _recent_needs_pick(p, images, result):
        # 記最近 N 張＋這句只能套在一張上（每人金額、總額、含數字的選項或疑問；擁有者裁決 Q3 (a)）：
        # 先出卡列出這 N 張，按一張才照這句記那張（要問的在按下後出那張的收據分攤提問卡）
        from . import recent_pick
        return recent_pick.ask(db, settings, ctx, p, images, result)
    # 模型自己要問（needs_clarification 或給了選項）→ 不記帳，出收據分攤提問卡、選項做成按鈕（§5.2、§5.4）。
    # 只有「沒寫字＋多筆品項」照舊略過模型的疑問、出合併／分開卡（那時疑問不可能是分法）
    if (result.needs_clarification and (p.wrote or not has_list)) or result.options:
        reason = result.clarification_reason or "看不懂這則記帳"
        if single:
            sp = receipt_ask.spec(settings, ctx, p, images[0], 0, result.receipts[0], roster, result, reason, None,
                                  [], follow, follow_n)
            return _finish(db, settings, ctx, [], [], [image_queue.receipt_entry(sp)], follow)
        return _clarify(db, settings, ctx, reason, p, result, images)

    planned: list[tuple[NewExpense, list[str]]] = []
    pending: list[dict] = []           # 要按按鈕的：排隊（image_queue 的項目）
    blocks: list[str] = []
    try:
        for idx, (r, img) in enumerate(zip(result.receipts, images)):
            try:
                out = _image_item(settings, ctx, p, r, img, idx, roster, result)
            except _Clarify as exc:
                if not single and not exc.per_image:
                    raise
                pending.append(image_queue.receipt_entry(receipt_ask.spec(
                    settings, ctx, p, img, idx, r, roster, result, exc.reason, exc.mismatch, exc.review, follow,
                    n_of(idx))))
                continue
            if isinstance(out, Ask):
                pending.append(image_queue.ask_entry(n_of(idx), img, out))
            elif isinstance(out, tuple):
                planned.append(out)
            else:
                blocks.append(out)
    except _Clarify as exc:
        return _clarify(db, settings, ctx, exc.reason, p, result, images)
    except EntryError as exc:
        return Reply([str(exc)], {"error": "entry"})
    return _finish(db, settings, ctx, planned, blocks, pending, follow)


def _recent_needs_pick(p: EntryPlan, images: list[ImageRef], result: ExtractionResult) -> bool:
    """記最近 N 張（N ≥ 2）而這句只能套在一張上 → 先選套在哪一張（Q3 (a)）：寫了每人金額（portions）或總額
    （total_override）；或模型給了選項／要問、而句子寫了數字（「阿明出 100」：總額還是阿明的份，兩種讀法都要
    照某一張的總額算）。只有份數（weights）→ 每張各自套用（§5.2）；沒寫數字的整句疑問（誰付不清楚）→ 照舊問一次。"""
    if p.mode != "recent" or len(images) < 2:
        return False
    if result.total_override is not None or result.portions:
        return True
    # 模型的選項裡有金額（某人的份或總額；「阿明出 五十」規則解析抓不到數字，模型讀得到）→ 也只能套在一張上
    if result.options:     # 有選項就照模型的讀法判斷（只有份數的選項：每張各自套用，不選圖；Codex IS-08 r3）
        return any(o.get("portions") or o.get("total_override") for _, o in result.options)
    return result.needs_clarification and bool(p.parsed.numbers or p.parsed.chinese_amount)


def _finish(db: Database, settings: Settings, ctx: Ctx, planned: list[tuple[NewExpense, list[str]]],
            blocks: list[str], pending: list[dict], follow: dict | None) -> Reply:
    """寫入交易：能入帳的記下、要問的排隊出第一題（排在長按回覆那題後面的圖接在最後）；同一次回覆＝記帳卡＋第一題。"""
    from . import image_queue, receipt_ask
    carried = list((follow or {}).get(image_queue.QKEY) or [])     # 長按回覆的那題後面還在排隊的圖
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        _pinned_still_usable(conn, ctx)
        if follow is not None and (gone := receipt_ask.settle(conn, settings, ctx, follow)) is not None:
            if (gone.result or {}).get("error") != "expired":     # 圖不能用（題目已關）：接著下一張
                gone = image_queue.walk(conn, settings, ctx, gone, carried) or gone
            close_job(conn, ctx, gone)
            return gone
        queue = pending + carried
        head = None
        if planned:
            created, cards, seq_nos, more = commit_items(conn, settings, ctx, planned)
            head = items_reply(settings, created, cards, seq_nos, blocks + more)
        elif blocks and queue:
            head = Reply(list(blocks), {"skipped": len(blocks)})
        reply = (image_queue.walk(conn, settings, ctx, head, queue) if queue else None) \
            or head or items_reply(settings, [], [], [], blocks)
        close_job(conn, ctx, reply)
        return reply


def commit_extraction_safe(db, settings, ctx, p, images, result, follow: dict | None = None) -> Reply:
    """驗證＋寫入；任何錯誤回覆也會結束事件。成員在 LLM 期間被停用等 → 整批 rollback（長按回覆的題目也還開著）。"""
    try:
        reply = commit_extraction(db, settings, ctx, p, images, result, follow)
    except _Abort as exc:
        reply = Reply([str(exc)], {"error": "ledger"})
    return respond(db, settings, ctx, reply)
