"""指令處理共用型別：事件脈絡、回覆、交易內的事件結束與預算檢查。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import clarify
from .config import Settings
from .db import Database, finish_job, parse_iso, utc_iso


class JobClosed(Exception):
    """事件已不在 processing（例如重複處理）；不得再寫帳或回覆。"""


class BudgetExceeded(Exception):
    """總預算（扣除回覆預留）已用完；不得再新增帳目。"""


class ResumeGone(Exception):
    """「接著記這筆」的題目已經不是開著的（別的按鈕事件已經記好或關掉）：這次不得寫帳（virtual-members §5.4-D）。"""


@dataclass
class Ctx:
    group_id: str
    event_id: str
    user_id: str | None
    text: str                          # 已去掉 @機器人；其他 mention 換成 ⟦k⟧
    mentions: list[str | None] = field(default_factory=list)   # ⟦k⟧ → userId
    quoted_id: str | None = None
    event_at: str = ""                 # 事件 timestamp（UTC ISO）
    deadline_at: str | None = None
    # 「接著記這筆」的題目編號（virtual-members §5.4-D 第二段）：每個寫入交易開頭驗它還開著（ensure_open），
    # 入帳或出下一題的同一個交易裡關掉（close_job）——重按、重送、兩人同時按只會記一筆
    resume: str | None = None
    # 原句那則訊息的時間（UTC ISO）：記帳當下加人的第二段與它出的下一題，「今天」照原句算（不照按鈕當下）。
    # choices.create 記進題目 payload（said_at），按下時 learn.Resolved／重跑原句帶回來；None＝照 event_at
    said_at: str | None = None
    # 規則路徑「名單上沒有這個人」的卡出卡前選定的圖片訊息編號（virtual-members §5.4-F）：按下任何一顆後重跑
    # 原句只用這幾張（entries.pinned_images），不再用時間窗找圖。None＝照一般規則選圖
    images: tuple[str, ...] | None = None
    # 「「奶奶」是一起分的人嗎？」按下後的重跑（RD-02）：卡片寫的「這筆由誰分」是規則算的 → 重跑也只用規則，
    # 不交給剛好恢復的模型（它可能又把這個詞當成新的人再問一次，或算出跟卡片不同的分法）
    rules_only: bool = False
    # @ 引用機器人記帳卡：那張卡的帳號（quoted_id 只給被引用的圖片用）。改帳的句子 → entries.QuotedEntry；
    # 判斷完不是要改這筆，worker 清掉它再走一次一般路由（QE-01）
    quoted_seqs: tuple[int, ...] = ()
    # 正在答的那則提問的訊息編號（長按回覆，§7.5）：佔住題目（clarify.hold）之後才設；結束事件的同一個交易刪掉那題
    # （close_job）——中途重啟，同一個事件重跑還能接著答、只記一筆（RD-07）
    answering: str | None = None


@dataclass
class Reply:
    texts: list[str]
    result: dict = field(default_factory=dict)
    state: str = "completed"
    error_code: str | None = None
    closed: bool = False               # 事件是否已在交易內結束
    messages: list[dict] | None = None  # 預先組好的 LINE 訊息物件（例 flex）；有就取代 texts 送出
    quick: list[dict] | None = None     # quick reply 的 postback action（掛在最後一則訊息上）
    clarify: dict | None = None         # 這則是問發話者的問題：送出後記住訊息 id（clarify.py；不寫進事件結果）
    # 每則訊息的用途（跟 messages 逐則對齊；image-custom-split §5.4 最後一條）：{"seqs": [#N…]} 這則對應哪些帳、
    # {"clarify": True} 這則是題目（長按回答）、{} 不關聯。None＝只有一種用途的回覆：帳號關聯第一則、題目關聯每一則
    parts: list[dict] | None = None


def tz(settings: Settings):
    try:
        return ZoneInfo(settings.tz_display)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=8))


def local_date(settings: Settings, iso: str) -> date:
    return parse_iso(iso).astimezone(tz(settings)).date()


def work_left(settings: Settings, deadline_at: str | None) -> float:
    """距離「必須停止工作、只剩回覆預留」還有幾秒。"""
    if not deadline_at:
        return float("inf")
    end = parse_iso(deadline_at) - timedelta(seconds=settings.reply_reserve_sec)
    return (end - datetime.now(UTC)).total_seconds()


def ensure_open(conn, ctx: Ctx, settings: Settings, check_budget: bool = True) -> None:
    row = conn.execute(
        "SELECT state FROM event_jobs WHERE webhook_event_id=?", (ctx.event_id,)
    ).fetchone()
    if row is None or row["state"] != "processing":
        raise JobClosed(ctx.event_id)
    if check_budget and work_left(settings, ctx.deadline_at) <= 0:
        raise BudgetExceeded(ctx.event_id)
    if ctx.resume is not None:
        choice = conn.execute("SELECT state, payload FROM pending_choices WHERE choice_id=?", (ctx.resume,)).fetchone()
        if choice is None or (choice["state"] != "open" and not closed_by_next(choice, ctx)):
            raise ResumeGone(ctx.resume)


RESUME_CLOSED_BY = "closed_by_event"     # 舊版：「接著記這筆」被本事件出的下一題關掉時記在它 payload 的事件編號
RESUME_NEXT_BY = "next_by_event"         # 「接著記這筆」底下本事件出了下一題（choices.create 記；close_job 看）
RESUME_NEXT_CHOICE = "next_choice"       # 那題的編號（重跑時 restart_resume 作廢它）
RESUME_ASKED = "asked"                   # 沒有加人的卡按下（RD-04、RD-05）：原本那張卡的 payload（inline_add.reopened）


def restart_resume(conn, resume: str, event_id: str) -> None:
    """第二段每次開始（同一個按鈕事件重啟後重跑也算一次）：清掉這個事件上一次嘗試留下的下一題記號，並作廢那題
    （那次沒結束事件，題目從沒送出去）。resume_settled 因此只認「這一次真的出了下一題」——重跑改成一般聊天回覆
    （沒入帳、沒出題）時「接著記這筆」照舊開著；重跑照樣出題 → 重新出一題、只留新的那張。
    只動本事件的記號：別的按鈕事件同時在跑時不會清掉它剛出的題。"""
    import json
    row = conn.execute("SELECT payload FROM pending_choices WHERE choice_id=? AND state='open'", (resume,)).fetchone()
    try:
        pl = json.loads(row["payload"]) if row is not None else {}
    except (TypeError, ValueError):
        return
    if pl.get(RESUME_NEXT_BY) != event_id:
        return
    if old := pl.get(RESUME_NEXT_CHOICE):
        conn.execute("UPDATE pending_choices SET state='cancelled', resolved_at=? WHERE choice_id=? AND state='open'",
                     (utc_iso(), old))
    conn.execute("UPDATE pending_choices SET payload=json_remove(payload, ?, ?) WHERE choice_id=?",
                 (f"$.{RESUME_NEXT_BY}", f"$.{RESUME_NEXT_CHOICE}", resume))


def closed_by_next(choice, ctx: Ctx) -> bool:
    """「接著記這筆」是被這個事件自己出的下一題關掉的（choices.create）→ 這個事件還能結束、回那張卡。"""
    import json
    try:
        return json.loads(choice["payload"]).get(RESUME_CLOSED_BY) == ctx.event_id
    except (TypeError, ValueError, AttributeError):
        return False


def close_job(conn, ctx: Ctx, reply: Reply) -> None:
    finish_job(conn, ctx.event_id, reply.state, None, reply.error_code, dict(reply.result) or None)
    reply.closed = True
    if ctx.answering is not None:
        clarify.close(conn, ctx.group_id, ctx.answering)
    if ctx.resume is not None and resume_settled(conn, ctx, reply.result):
        # 入帳了／有下一題：關掉「接著記這筆」；記不成（含沒有 error 但一筆都沒記，例：圖不是收據）→ 留著可再按
        conn.execute("UPDATE pending_choices SET state='done', resolved_at=? WHERE choice_id=? AND state='open'",
                     (utc_iso(), ctx.resume))


def resume_settled(conn, ctx: Ctx, result: dict | None) -> bool:
    """「接著記這筆」可以關了嗎——看事實，不只看有沒有 error：真的入帳（seq_nos／登記了還款），或這個事件出了
    下一題（按鈕題：choices.create 記的 next_by_event——第二段開始時 restart_resume 已清掉上一次嘗試的記號，
    所以只會是這一次出的；打字回答的提問：result.clarify）。
    沒有加人的（RESUME_ASKED）：回覆不帶〔接著記這筆〕→ 這個事件有了結果就關，不留一張還能按的題。"""
    import json
    result = result or {}
    row = conn.execute("SELECT payload FROM pending_choices WHERE choice_id=?", (ctx.resume,)).fetchone()
    try:
        go = json.loads(row["payload"]) if row is not None else {}
    except (TypeError, ValueError):
        go = {}
    if RESUME_ASKED in go:
        return True
    if "error" in result:
        return False
    if result.get("seq_nos") or (result.get("command") == "repay" and result.get("seq_no")) or result.get("clarify"):
        return True
    return go.get(RESUME_NEXT_BY) == ctx.event_id


def respond(db: Database, settings: Settings, ctx: Ctx, reply: Reply, check_budget: bool = False) -> Reply:
    """結束事件（不寫帳）；已結束的回覆原樣返回。"""
    if reply.closed:
        return reply
    with db.write() as conn:
        ensure_open(conn, ctx, settings, check_budget)
        close_job(conn, ctx, reply)
    return reply
