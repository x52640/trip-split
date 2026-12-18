"""指令處理共用型別：事件脈絡、回覆、交易內的事件結束與預算檢查。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Settings
from .db import Database, finish_job, parse_iso


class JobClosed(Exception):
    """事件已不在 processing（例如重複處理）；不得再寫帳或回覆。"""


class BudgetExceeded(Exception):
    """總預算（扣除回覆預留）已用完；不得再新增帳目。"""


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


def close_job(conn, ctx: Ctx, reply: Reply) -> None:
    finish_job(conn, ctx.event_id, reply.state, None, reply.error_code, dict(reply.result) or None)
    reply.closed = True


def respond(db: Database, settings: Settings, ctx: Ctx, reply: Reply, check_budget: bool = False) -> Reply:
    """結束事件（不寫帳）；已結束的回覆原樣返回。"""
    if reply.closed:
        return reply
    with db.write() as conn:
        ensure_open(conn, ctx, settings, check_budget)
        close_job(conn, ctx, reply)
    return reply
