"""要使用者「按按鈕選」的待決問題（pending_choices）。

建立：已解析好的待記帳內容存成 payload（JSON），回一張卡片＋按鈕（cmd=choice&id=…&opt=…）。
回答：按鈕或打字（「合併 全部分」「取消」「TWD」「日圓」「阿明」；幣別讀幣別表的別名）；只有建立者或管理員可選；30 分鐘過期；
選過再按會說「已經處理過了」。記帳一律走一般的交易寫入（entries.commit_items）。
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

from . import clarify, currency, ledger
from . import format as fmt
from .config import Settings
from .context import RESUME_NEXT_BY, RESUME_NEXT_CHOICE, Ctx, Reply
from .db import parse_iso, utc_iso
from .ledger import NewExpense
from .text_parser import norm_name, normalize

EXPIRE_MIN = 30
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{6,16}")
OPT_RE = re.compile(r"[A-Za-z0-9_]{1,12}")
EXPIRED = "這題已過期，請重新傳一次"
GONE = "找不到這個問題（可能已過期），請重新傳一次"

# 打字回答：第一個詞是選項關鍵字（後面可接已經說過的分法，例「合併 全部分」），且不含數字
TYPED = {
    "merge": {"合併", "合并", "合成一筆", "一筆"},
    "split": {"分開", "分开", "分開記", "分别", "分別"},
    "cancel": {"取消", "不用了", "算了"},
    "skip": {"跳過", "跳過這張", "略過"},          # 好幾張排隊時（image_queue）：這張不記，接著下一題
    "confirm": {"全部記下", "全部记下", "記下", "確定記下"},
    "run": {"執行", "执行", "確定執行", "全部執行"},
    "ok": {"登記", "登记", "確定登記", "確定"},
}


def now_iso() -> str:
    return utc_iso()


def create(conn, ctx: Ctx, kind: str, payload: dict, options: list[tuple[str, str]]) -> str:
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(8)
    payload = {**payload, "options": options}
    if ctx.said_at and "said_at" not in payload:     # 原句時間（記帳當下加人的第二段出的題目）：按下時照它算「今天」
        payload["said_at"] = ctx.said_at
    conn.execute(
        "INSERT INTO pending_choices (choice_id, group_id, user_id, kind, payload, created_at, expires_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (token, ctx.group_id, ctx.user_id or "", kind, json.dumps(payload, ensure_ascii=False),
         utc_iso(now), utc_iso(now + timedelta(minutes=EXPIRE_MIN))))
    if ctx.resume is not None:
        # 記帳當下加人的第二段出了下一題：「接著記這筆」先不關，只記下是本事件出的題（RESUME_NEXT_BY）；
        # 結束事件的同一個交易（context.close_job）才關。兩個交易之間重啟 → 同一個按鈕事件重跑時題目還開著，
        # 會重新出一次下一題（舊的那張被下面作廢），不會回「已經處理過了」而把下一題弄丟。
        # 連題目編號一起記（RESUME_NEXT_CHOICE）：第二段每次開始先清掉上一次的記號（context.restart_resume），
        # 並作廢那次沒送出的題；close_job 因此只認這一次真的出了下一題
        conn.execute("UPDATE pending_choices SET payload=json_set(payload, ?, ?, ?, ?) "
                     "WHERE choice_id=? AND state='open'",
                     (f"$.{RESUME_NEXT_BY}", ctx.event_id, f"$.{RESUME_NEXT_CHOICE}", token, ctx.resume))
    if ctx.answering is not None:                    # 長按回覆提問之後又出的題（RD-07）
        clarify.note_next(conn, ctx.group_id, ctx.answering, token)
    # 同一人舊的未決問題作廢（只留最新一題，打字回答才不會對到舊題）；進行中的「接著記這筆」不算，
    # 別的事件正在記的（by_event 還在處理）也不算：不然等模型的時候另一句出了題，這筆就記不進去
    conn.execute("UPDATE pending_choices SET state='cancelled', resolved_at=? WHERE group_id=? AND user_id=? "
                 "AND state='open' AND choice_id<>? AND choice_id<>? "
                 "AND NOT EXISTS (SELECT 1 FROM event_jobs WHERE "
                 "webhook_event_id=json_extract(payload, '$.by_event') AND state IN ('queued','processing'))",
                 (utc_iso(now), ctx.group_id, ctx.user_id or "", token, ctx.resume or ""))
    conn.execute("DELETE FROM pending_choices WHERE expires_at<?", (utc_iso(now - timedelta(days=7)),))
    return token


def get(conn, group_id: str, token: str):
    return conn.execute("SELECT * FROM pending_choices WHERE group_id=? AND choice_id=?",
                        (group_id, token)).fetchone()


def latest_open(conn, group_id: str, user_id: str):
    return conn.execute(
        "SELECT * FROM pending_choices WHERE group_id=? AND user_id=? AND state='open' AND expires_at>? "
        "ORDER BY created_at DESC LIMIT 1", (group_id, user_id, utc_iso())).fetchone()


def typed_option(row, text: str) -> str | None:
    """打字回答對應到哪個選項；對不上 → None（照一般訊息處理）。"""
    t = normalize(text)
    if not t or re.search(r"\d", t) or len(t) > 30:
        return None
    first = t.split()[0]
    options = dict(json.loads(row["payload"])["options"])
    for opt, words in TYPED.items():
        if opt in options and (first in words or first.upper() in words):
            return opt
    if (code := currency.from_alias(first)) is not None:   # 幣別：別名表（「日圓」「RM」「台幣」…）
        for opt in (code, f"cur_{code}"):
            if opt in options:
                return opt
        if any_currency(row):                          # 「看不出幣別」：任何支援幣別都能打字回答（§5.5）
            return code
    if row["kind"] in ("options", "repay", "ask"):   # 打按鈕上的字也算（還款卡：成員名字）
        for opt, label in options.items():
            if opt != "cancel" and normalize(label) == t:
                return opt
    if row["kind"] == "member":
        for c in json.loads(row["payload"])["candidates"]:
            if norm_name(first) in {norm_name(n) for n in [c["name"], *c.get("aliases", [])]}:
                return f"m{c['id']}"
    return None


def check(row, settings: Settings, ctx: Ctx, opt: str) -> str | None:
    """不能選 → 回覆文字。"""
    if row is None:
        return GONE
    if row["state"] == "done":
        return "這題已經處理過了"
    if row["state"] == "cancelled":
        return "這題已經取消了"
    if parse_iso(row["expires_at"]) <= datetime.now(UTC):
        return EXPIRED
    if row["user_id"] != ctx.user_id and not settings.is_admin(ctx.user_id):
        return "只有發問的人或管理員可以選"
    if opt not in dict(json.loads(row["payload"])["options"]) \
            and not (any_currency(row) and currency.is_supported(opt)):
        return "這個選項不存在，請按卡片上的按鈕"
    return None


def any_currency(row) -> bool:
    """這題的幣別答案不限卡上的按鈕（收據看不出幣別：打字回答接受任何支援幣別；§5.5）。"""
    return row["kind"] == "currency" and bool(json.loads(row["payload"]).get("any"))


def close(conn, row, state: str) -> bool:
    """open → done／cancelled；並發時只有一個會成功。"""
    return conn.execute("UPDATE pending_choices SET state=?, resolved_at=? WHERE choice_id=? AND state='open'",
                        (state, utc_iso(), row["choice_id"])).rowcount == 1


# ---- payload 內容 ----

def item_dict(item: NewExpense, notes: list[str]) -> dict:
    return {"item": asdict(item), "notes": notes}


def item_from(d: dict) -> tuple[NewExpense, list[str]]:
    it = dict(d["item"])
    it["participant_ids"] = list(it["participant_ids"])
    if it.get("split"):          # JSON 的 key 是字串：份數 {member_id: n} 轉回整數 key（同 ledger.load_split）
        it["split"] = ledger.load_split(json.dumps(it["split"]))
    return NewExpense(**it), list(d["notes"])


def list_items(payload: dict, opt: str) -> list[tuple[NewExpense, list[str]]]:
    """多筆清單 → 合併成一筆或分開成 N 筆（同一付款人／分法）。含指定金額的分法只能合併（LedgerError）。"""
    base, _ = item_from(payload["base"])
    lines = payload["lines"]
    if opt == "merge":
        total = sum(x["amount_minor"] for x in lines)
        dates = sorted(x["date"] for x in lines if x["date"])
        notes = list(payload["notes"])
        if payload["date_explicit"]:
            day = base.occurred_on
        elif dates:
            day = dates[-1]
            if dates[0] != dates[-1]:
                notes.append(f"日期 {dates[0][5:]}～{dates[-1][5:]}，記在最後一天")
        else:
            day = base.occurred_on
            notes.append("日期用今天（清單上沒讀到日期）")
        desc = payload.get("description") or merged_description(lines)
        item = replace(base, amount_minor=total, occurred_on=day, description=desc, merchant=None)
        return [(item, notes)]
    if base.split and base.split.get("portions"):
        # 指定金額只對得上合併後的總額：不能複製到不同總額的每一筆（image-custom-split §5.2；份數可以）
        raise ledger.LedgerError("你寫了每人金額，只能合併成一筆記")
    out = []
    for i, x in enumerate(lines):
        notes = list(payload["notes"])
        day = base.occurred_on if payload["date_explicit"] else (x["date"] or base.occurred_on)
        if not payload["date_explicit"] and not x["date"]:
            notes.append("日期用今天（這筆沒讀到日期）")
        out.append((replace(base, amount_minor=x["amount_minor"], occurred_on=day, merchant=x["merchant"],
                            description=payload.get("description"), source_item_index=base.source_item_index + i,
                            image_message_id=base.image_message_id if i == 0 else None), notes))
    return out


def merged_description(lines: list[dict]) -> str:
    names = list(dict.fromkeys(x["merchant"] for x in lines if x["merchant"]))
    text = "、".join(names) or "多筆消費"
    if len(text) > 22:
        text = text[:21] + "…"
    dates = sorted(x["date"] for x in lines if x["date"])
    if dates and dates[0] != dates[-1]:
        text += f" {dates[0][5:].replace('-', '/')}–{dates[-1][5:].replace('-', '/')}"
    return text[:40]


def list_card_lines(payload: dict, currency: str | None) -> list[str]:
    out = []
    for x in payload["lines"]:
        day = x["date"][5:].replace("-", "/") if x["date"] else "?"
        out.append(f"{day} {x['merchant'] or '（無店名）'}：{money(currency, x['amount_minor'])}")
    return out


def money(currency: str | None, minor: int) -> str:
    return fmt.money(currency, minor) if currency else ledger.format_amount(None, minor)
