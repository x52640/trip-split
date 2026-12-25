"""指令共用：交易包裝、權限、指令字樣式、卡片版結果。"""

from __future__ import annotations

import re

from .. import format as fmt
from .. import group_conf, ledger
from ..config import Settings
from ..context import Ctx, Reply, close_job, ensure_open
from ..db import Database

EDIT_RE = re.compile(r"^(改|修改|刪|刪除)(?:\s|#|$|\d)")
SETTLE_RE = re.compile(r"^結算\s*(.*)$")
REPAY_RE = re.compile(r"^還款(?:\s|$)")
FX_CMD_RE = re.compile(r"^匯率(?:\s|$|\d)")
FX_IMAGE_RE = re.compile(r"匯率|換匯|換錢")
# 「收款帳號」（remittance-info §5.2）：後面還有字＝可能把帳號貼上來了，一樣由規則回同一張卡，不進模型
REMIT_RE = re.compile(r"^(?:收款帳號|匯款帳號|匯款資訊)\s*(.*)$", re.S)
FX_SUB_RE = re.compile(r"(平均|清單|刪)\s*(\d*)")


def help_text(settings: Settings) -> str:
    return fmt.HELP.format(currency=settings.default_currency, lookback=int(settings.image_lookback_min))


def write(db: Database, settings: Settings, ctx: Ctx, fn) -> Reply:
    """在一個短交易內執行指令並結束事件。"""
    with db.write() as conn:
        ensure_open(conn, ctx, settings)
        reply = fn(conn)
        close_job(conn, ctx, reply)
    return reply


def _is_admin(settings: Settings, ctx: Ctx) -> bool:
    """管理員：擁有者（任何群組）、這個群組的群組管理者或共同管理員（settings 已套群組設定時）。"""
    return settings.is_admin(ctx.user_id)


def _is_global_owner(settings: Settings, ctx: Ctx) -> bool:
    """擁有者本人（ADMIN_USER_IDS）：後台、除錯／示範指令。群組管理者、共同管理員都不算。"""
    return settings.is_global_owner(ctx.user_id)


def _sender_ok(conn, settings: Settings, ctx: Ctx) -> bool:
    row = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
    return bool(row and row["registered"] and row["active"]) or _is_admin(settings, ctx)


def dataclasses_replace(ctx: Ctx, **kw) -> Ctx:
    import dataclasses
    return dataclasses.replace(ctx, **kw)


def flex_nav():
    from ..flex import nav_quick
    return nav_quick()


def combine(settings: Settings, first: Reply, *more: Reply | None) -> Reply:
    """幾個回覆接成一則回覆（例：登記結果＋開始使用卡）。結果（result）用第一個的；quick reply 用最後一個有的。
    都沒有預先組好的訊息 → 文字接起來（送出時照舊裝箱）；有任何一個是卡片 → 每段各自成一則訊息
    （純文字段：卡片開著時照帳務結果的樣子轉成文字卡，否則文字訊息）。LINE 一次最多 5 則，呼叫端自己控制段數。"""
    parts = [first, *(r for r in more if r is not None)]
    texts = [t for r in parts for t in r.texts]
    quick = next((r.quick for r in reversed(parts) if r.quick), None)
    if not any(r.messages for r in parts):
        return Reply(texts, first.result, messages=None, quick=quick)
    from .. import flex
    msgs: list[dict] = []
    for r in parts:
        if r.messages:
            msgs += r.messages
            continue
        text = "\n".join(r.texts)
        card = flex.text_card(text, None, flex.GREEN if text.startswith("✅") else flex.DARK) \
            if settings.settle_flex and text and "error" not in r.result else None
        msgs += [card] if card else [{"type": "text", "text": t} for t in fmt.pack(r.texts)]
    return Reply(texts, first.result, messages=msgs[:fmt.MAX_MESSAGES], quick=quick)


# ---- 卡片版結果 ----

MAX_ALT_TEXT = 400


def edit_url(settings: Settings, group_id: str, seq: int, repayment: bool = False) -> str | None:
    """記帳卡〔✏️ 修改〕的 LIFF 連結；沒設定 LIFF、或是還款（表單裝不下「收款人」）→ None＝不出按鈕。"""
    if repayment or not settings.liff_enabled:
        return None
    from .. import liff
    return liff.edit_url(settings, group_id, seq)


def items_url(conn, settings: Settings, group_id: str, seq: int) -> str | None:
    """記帳卡〔🧾 逐項分〕的 LIFF 連結；這筆不能逐項分 → None＝不出按鈕。
    要：卡片開著、有 LIFF、LLM 名額 ≥ 2（只有 1 個時永遠讀不了品項，要留給記帳）、啟用成員 ≥ 2、
    帳與收據的條件（ledger.items_source）。分開記的帳要等兄弟帳都寫好才判斷得出來，呼叫端不能在中途問。"""
    if (not settings.settle_flex or not settings.liff_enabled or settings.llm_slots < 2
            or ledger.active_count(conn, group_id) < 2):
        return None
    exp = ledger.expense_by_seq(conn, group_id, seq)
    if exp is None or ledger.items_source(conn, group_id, exp) is None:
        return None
    from .. import liff
    return liff.items_url(settings, group_id, seq)


def compact_info(conn, group_id: str, share_ids) -> dict:
    """記帳卡精簡版要的：群組人數（啟用成員）、分攤的人是不是剛好＝預設名單（「全部分」的那些人；比的是人，
    不是人數。virtual-members §5.5）。"""
    return {"group_size": ledger.active_count(conn, group_id),
            "everyone": set(share_ids) == ledger.default_ids(conn, group_id)}


def entry_card(conn, settings: Settings, ctx: Ctx, reply: Reply, seq: int, status: tuple[str, str],
               left: str | None = None, between: tuple[str, str] | None = None) -> Reply:
    """確認／修改／還款的結果也用記帳卡片（含按鈕）；純文字保留當備援。left：登記還款網頁的「還有 N 筆沒還」。
    between：還款卡要寫的（付方, 收方）名稱（一起結算＝單位名稱）；None＝帳上那兩個人。"""
    if not settings.settle_flex:
        return reply
    from .. import flex
    v = ledger.expense_view(conn, ctx.group_id, seq)
    if v is None:
        return reply
    card = {"seq_no": seq, "description": v["description"], "merchant": v["merchant"], "currency": v["currency"],
            "amount_minor": v["amount_minor"], "payer": v["payer"], "shares": v["shares"],
            "needs_review": bool(v["needs_review"]), "notes": [], "status": status,
            "repayment": v.get("kind") == "repayment", "custom": v.get("custom", False),
            "split_note": v.get("split_note"), "share_items": v.get("share_items"), "share_tail": v.get("share_tail"),
            "edit_url": edit_url(settings, ctx.group_id, seq, v.get("kind") == "repayment"),
            "items_url": items_url(conn, settings, ctx.group_id, seq),
            "tr": group_conf.trip_ref_of(settings), "left": left, "between": between,
            **compact_info(conn, ctx.group_id, v["share_ids"])}
    msg = flex.entry_message([card], reply.texts[0][:MAX_ALT_TEXT])
    if msg is not None:
        reply.messages = [msg]
    return reply
