"""選圖（SPEC §8.1）：引用的圖、最近 N 張、回看自己最近一張。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from .. import ledger
from ..config import Settings
from ..context import Ctx
from ..db import parse_iso, utc_iso
from .model import PENDING, EntryPlan, ImageRef


def _pending_image_jobs(conn, ctx: Ctx, since: str | None = None, message_id: str | None = None) -> list:
    sql = ("SELECT state, json_extract(payload_json, '$.message.id') AS mid FROM event_jobs "
           "WHERE group_id=? AND event_type='message.image' ")
    args: list = [ctx.group_id]
    if message_id is not None:
        sql += "AND json_extract(payload_json, '$.message.id')=?"
        args.append(message_id)
    else:
        sql += ("AND state IN ('queued','processing') AND json_extract(payload_json, '$.source.userId')=? "
                "AND event_at>=? AND event_at<=?")
        args += [ctx.user_id, since, ctx.event_at]
    return conn.execute(sql, args).fetchall()


def _owner_text(owner) -> str:
    status = "已刪除" if owner["status"] == "deleted" else ("待確認" if owner["needs_review"] else "已入帳")
    extra = "；如要重記請重新傳圖" if owner["status"] == "deleted" else ""
    if owner["status"] == "deleted":
        return f"這張圖已記為 #{owner['seq_no']}（{status}）{extra}"
    return (f"這張圖已記為 #{owner['seq_no']}（{status}）\n"
            "要改金額：回覆我那則記帳訊息打 @我 金額 350；不要這筆：按那則訊息的刪除")


def select_images(conn, settings: Settings, ctx: Ctx, p: EntryPlan) -> list[ImageRef] | str:
    """回傳圖片清單、錯誤文字，或 PENDING（相關圖片仍在下載）。"""
    if p.mode == "quote":
        row = conn.execute(
            "SELECT * FROM images WHERE message_id=? AND group_id=?", (p.quoted_id, ctx.group_id)
        ).fetchone()
        if row is not None:
            if row["expense_id"] is not None:
                return _owner_text(ledger.image_owner(conn, ctx.group_id, p.quoted_id))
            if row["purged_at"] is not None:
                return "這張圖已過暫存時間被清除，請重新傳圖"
            return [ImageRef(row["message_id"], row["path"], row["event_at"])]
        jobs = _pending_image_jobs(conn, ctx, message_id=p.quoted_id)
        if any(j["state"] in ("queued", "processing") for j in jobs):
            return PENDING
        if jobs:
            return "這張圖下載失敗，請重新傳圖"
        return "找不到被引用的圖片（需引用本群組的圖片），請重新傳圖後再引用"

    since = utc_iso(parse_iso(ctx.event_at) - timedelta(minutes=settings.image_lookback_min))
    rows = conn.execute(
        "SELECT * FROM images WHERE group_id=? AND line_user_id=? AND expense_id IS NULL "
        "AND purged_at IS NULL AND event_at>=? AND event_at<=? ORDER BY event_at DESC, received_at DESC",
        (ctx.group_id, ctx.user_id, since, ctx.event_at),
    ).fetchall()
    if _pending_image_jobs(conn, ctx, since=since):
        return PENDING
    window = int(settings.image_lookback_min)
    if p.mode == "lookback":
        if not rows:
            return f"找不到你 {window} 分鐘內未記帳的圖片；請先傳圖，或引用圖片再 @我"
        return [ImageRef(rows[0]["message_id"], rows[0]["path"], rows[0]["event_at"])]
    if len(rows) != p.count:
        return f"你 {window} 分鐘內有 {len(rows)} 張未記帳圖片，跟「{p.count} 張」對不上；請改用引用圖片"
    return [ImageRef(r["message_id"], r["path"], r["event_at"]) for r in reversed(rows)]


def image_paths(images: list[ImageRef]) -> list[Path]:
    return [Path(i.path) for i in images]
