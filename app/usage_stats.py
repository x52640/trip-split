"""模型用量統計（llm_usage 表；擁有者後台規格 §5.2、§5.6）。

後台用量區、用量暴增通知、健康檢查的每日彙總都用這裡同一組函式，所以數字一致。
**只用標準函式庫、不 import 任何其他 app.* 模組**：健康檢查程式（不載入 app.config）也要能 import。
所有函式只讀（呼叫端給連線、決定交易邊界）；日界線一律用呼叫端傳入的時區（TZ_DISPLAY，不用群組時區）。

統計口徑：
- calls＝列數（任何 outcome 都算：每一列都是真的起了子程序）；image／text／fx＝依 kind 的列數。
- cost_usd＝cost_usd 不是 NULL 的列加總；cost_missing＝cost_usd 是 NULL 的列數。
- tokens＝token 欄不是 NULL 的列的 input＋output＋cache_write 加總（四欄一起有或一起 NULL）；
  cache_read 另列、不加進 tokens；tokens_missing＝token 欄是 NULL 的列數。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DELETED_PREFIX = "deleted:"      # 整群刪除後 llm_usage.group_id 的匿名代號前綴（app/deletion.py；settlement-report §5.5c）
DELETED_LABEL = "已刪除的群組"
WEEK_DAYS = 7          # 「近 7 天」＝今天往回 7 天（含今天，滾動）
PERIODS = ("today", "yesterday", "week", "total")

_AGG = ("COUNT(*) AS calls, "
        "COALESCE(SUM(kind='image'), 0) AS image, "
        "COALESCE(SUM(kind='text'), 0) AS text, "
        "COALESCE(SUM(kind='fx'), 0) AS fx, "
        "COALESCE(SUM(input_tokens + output_tokens + cache_write_tokens), 0) AS tokens, "
        "COALESCE(SUM(cache_read_tokens), 0) AS cache_read, "
        "COALESCE(SUM(input_tokens IS NULL), 0) AS tokens_missing, "
        "COALESCE(SUM(cost_usd), 0) AS cost_usd, "
        "COALESCE(SUM(cost_usd IS NULL), 0) AS cost_missing, "
        "MAX(at) AS last_used_at")
FIELDS = ("calls", "image", "text", "fx", "tokens", "cache_read", "tokens_missing", "cost_usd", "cost_missing")


# ---- 時間 ----

def iso(dt: datetime) -> str:
    """跟 app.db.utc_iso 同一個格式（UTC、毫秒、Z），可直接跟 llm_usage.at 做字串比較。"""
    dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def local_day(at: str | datetime, tz: str) -> date:
    """某個時間在 tz 的日期（暴增通知的「那一天」＝該列 at 的日期）。"""
    dt = parse(at) if isinstance(at, str) else at
    return dt.astimezone(ZoneInfo(tz)).date()


def day_range(day: date, tz: str, days: int = 1) -> tuple[str, str]:
    """[day 00:00, day+days 00:00)（tz 當地）→ UTC 字串區間；夏令時間也對（各自換算當地午夜）。"""
    zone = ZoneInfo(tz)
    start = datetime.combine(day, time(), zone)
    end = datetime.combine(day + timedelta(days=days), time(), zone)
    return iso(start), iso(end)


def periods(now: datetime, tz: str) -> dict[str, tuple[str | None, str | None]]:
    """今天、昨天、近 7 天（含今天）、累計的 UTC 區間；None＝不限。"""
    today = local_day(now, tz)
    return {
        "today": day_range(today, tz),
        "yesterday": day_range(today - timedelta(days=1), tz),
        "week": day_range(today - timedelta(days=WEEK_DAYS - 1), tz, WEEK_DAYS),
        "total": (None, None),
    }


# ---- 聚合 ----

def _where(start: str | None, end: str | None, extra: str = "") -> tuple[str, list]:
    conds, args = [], []
    if start is not None:
        conds.append("at >= ?")
        args.append(start)
    if end is not None:
        conds.append("at < ?")
        args.append(end)
    if extra:
        conds.append(extra)
    return (" WHERE " + " AND ".join(conds)) if conds else "", args


def _numbers(row) -> dict:
    out = {k: int(row[k] or 0) for k in FIELDS if k != "cost_usd"}
    out["cost_usd"] = round(float(row["cost_usd"] or 0), 6)
    return out


def empty() -> dict:
    return {k: (0.0 if k == "cost_usd" else 0) for k in FIELDS}


_ALL = object()


def stats(conn: sqlite3.Connection, start: str | None = None, end: str | None = None,
          group_id=_ALL) -> dict:
    """區間內的用量；group_id 不給＝全站，給 None＝沒有群組情境的列，給字串＝那個群組。"""
    extra, gargs = "", []
    if group_id is None:
        extra = "group_id IS NULL"
    elif group_id is not _ALL:
        extra, gargs = "group_id = ?", [group_id]
    where, args = _where(start, end, extra)
    row = conn.execute(f"SELECT {_AGG} FROM llm_usage{where}", (*args, *gargs)).fetchone()
    return _numbers(_dict(conn, row))


def by_group(conn: sqlite3.Connection, start: str | None = None, end: str | None = None) -> dict:
    """區間內每個群組的用量：{group_id（可能是 None）: 數字＋last_used_at}；沒有用量的群組不會出現。"""
    where, args = _where(start, end)
    out = {}
    for row in conn.execute(f"SELECT group_id, {_AGG} FROM llm_usage{where} GROUP BY group_id", args):
        d = _dict(conn, row)
        out[d["group_id"]] = {**_numbers(d), "last_used_at": d["last_used_at"]}
    return out


def _dict(conn: sqlite3.Connection, row) -> dict:
    """sqlite3.Row 或 tuple 都可以（健康檢查的連線不一定設 row_factory）。"""
    if isinstance(row, sqlite3.Row):
        return dict(row)
    names = ["group_id"] if len(row) == len(FIELDS) + 2 else []
    names += [*FIELDS, "last_used_at"]
    return dict(zip(names, row))


def per_group(conn: sqlite3.Connection, now: datetime, tz: str) -> dict:
    """每個有用量的群組：{group_id: {today, week, total, last_used_at}}（後台主清單用）。"""
    p = periods(now, tz)
    sets = {name: by_group(conn, *p[name]) for name in ("today", "week", "total")}
    out = {}
    for gid, total in sets["total"].items():
        out[gid] = {"today": _strip(sets["today"].get(gid)), "week": _strip(sets["week"].get(gid)),
                    "total": _strip(total), "last_used_at": total["last_used_at"]}
    return out


def _strip(d: dict | None) -> dict:
    return {k: d[k] for k in FIELDS} if d else empty()


def active_groups(conn: sqlite3.Connection) -> int:
    """啟用中的群組數。"""
    return int(conn.execute("SELECT COUNT(*) FROM group_settings WHERE enabled=1").fetchone()[0])


def used_groups(conn: sqlite3.Connection, start: str | None, end: str | None) -> int:
    """區間內有用量的群組數（不算沒有群組情境的列）。"""
    where, args = _where(start, end, "group_id IS NOT NULL")
    return int(conn.execute(f"SELECT COUNT(DISTINCT group_id) FROM llm_usage{where}", args).fetchone()[0])


def summary(conn: sqlite3.Connection, now: datetime, tz: str) -> dict:
    """彙總數字區：今天／昨天／近 7 天／累計的全站用量、啟用中群組數、近 7 天有用量的群組數。"""
    p = periods(now, tz)
    out = {name: stats(conn, *p[name]) for name in PERIODS}
    out["active_groups"] = active_groups(conn)
    out["used_groups_week"] = used_groups(conn, *p["week"])
    return out


def top_groups(conn: sqlite3.Connection, start: str | None, end: str | None, n: int = 3) -> list[tuple[str, dict]]:
    """區間內呼叫次數最多的 n 個群組（不含沒有群組情境的列）；同次數依 group_id 排，結果穩定。"""
    rows = [(gid, d) for gid, d in by_group(conn, start, end).items() if gid is not None]
    rows.sort(key=lambda x: (-x[1]["calls"], x[0]))
    return rows[:n]


# ---- 已刪除的群組（llm_usage.group_id＝deleted:<12 碼>，墓碑在 deleted_groups）----

def is_deleted_ref(group_id) -> bool:
    return isinstance(group_id, str) and group_id.startswith(DELETED_PREFIX)


def deleted_groups(conn: sqlite3.Connection) -> dict[str, tuple[str | None, str]]:
    """{ref: (owner_user_id, deleted_at)}；舊 DB 沒有這張表 → {}。"""
    try:
        return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT ref, owner_user_id, deleted_at FROM deleted_groups")}
    except sqlite3.OperationalError:
        return {}


def deleted_label(deleted_at: str | None, tz: str) -> str:
    """「已刪除的群組（M/D）」；日期壞掉或沒有 → 「已刪除的群組」。"""
    try:
        d = local_day(deleted_at, tz)
    except (TypeError, ValueError):
        return DELETED_LABEL
    return f"{DELETED_LABEL}（{d.month}/{d.day}）"
