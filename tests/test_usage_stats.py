"""app/usage_stats.py：用量統計口徑與日界線（擁有者後台規格 §5.2、§5.6）。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app import usage_stats as us
from app.db import Database, connect, migrate

ROOT = Path(__file__).resolve().parents[1]
TZ = "Asia/Taipei"
NOW = datetime(2026, 12, 18, 4, 0, tzinfo=UTC)          # 台北 12/18 12:00


def add(conn, at: str, group: str | None = "Ca", kind: str = "image", tokens=(10, 5, 100, 20), cost=0.01,
        outcome: str = "ok") -> None:
    i, o, cr, cw = tokens if tokens is not None else (None,) * 4
    conn.execute("INSERT INTO llm_usage (at, group_id, kind, route, model, outcome, input_tokens, output_tokens, "
                 "cache_read_tokens, cache_write_tokens, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (at, group, kind, "subscription", "m", outcome, i, o, cr, cw, cost))


@pytest.fixture
def db(tmp_path) -> Database:
    migrate(tmp_path / "ledger.db")
    return Database(tmp_path / "ledger.db")


def test_day_range_and_periods_use_given_tz():
    assert us.day_range(date(2026, 12, 18), TZ) == ("2026-12-17T16:00:00.000Z", "2026-12-18T16:00:00.000Z")
    p = us.periods(NOW, TZ)
    assert p["today"] == ("2026-12-17T16:00:00.000Z", "2026-12-18T16:00:00.000Z")
    assert p["yesterday"] == ("2026-12-16T16:00:00.000Z", "2026-12-17T16:00:00.000Z")
    assert p["week"] == ("2026-12-11T16:00:00.000Z", "2026-12-18T16:00:00.000Z")   # 含今天的 7 天
    assert p["total"] == (None, None)
    # 同一個時間點，另一個時區的「今天」不同（日界線只看傳入的時區）
    assert us.periods(datetime(2026, 12, 17, 20, tzinfo=UTC), "UTC")["today"][0] == "2026-12-17T00:00:00.000Z"
    assert us.periods(datetime(2026, 12, 17, 20, tzinfo=UTC), TZ)["today"][0] == "2026-12-17T16:00:00.000Z"
    assert us.local_day("2026-12-17T15:59:59.999Z", TZ) == date(2026, 12, 17)
    assert us.local_day("2026-12-17T16:00:00.000Z", TZ) == date(2026, 12, 18)


def test_day_range_dst():
    """夏令時間切換那天不是 24 小時：照當地午夜算。"""
    start, end = us.day_range(date(2026, 3, 8), "America/New_York")
    assert (start, end) == ("2026-03-08T05:00:00.000Z", "2026-03-09T04:00:00.000Z")


def test_summary_boundaries(db):
    with db.write() as conn:
        add(conn, "2026-12-17T15:59:59.999Z")                 # 台北 12/17 23:59:59（昨天）
        add(conn, "2026-12-17T16:00:00.000Z", kind="text")    # 台北 12/18 00:00（今天）
        add(conn, "2026-12-18T03:59:00.000Z", kind="fx")
        add(conn, "2026-12-11T16:00:00.000Z", group="Cb")     # 台北 12/12 00:00：近 7 天第一天
        add(conn, "2026-12-11T15:59:59.000Z", group="Cb")     # 台北 12/11：不在近 7 天
        add(conn, "2026-12-18T01:00:00.000Z", group=None)     # 沒有群組情境
        conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('Ca','t'), ('Cb','t'), ('Cc','t')")
        conn.execute("INSERT INTO group_settings (group_id, enabled, updated_at) VALUES "
                     "('Ca',1,'t'), ('Cb',0,'t'), ('Cc',1,'t')")
    with db.snapshot() as conn:
        s = us.summary(conn, NOW, TZ)
    assert (s["today"]["calls"], s["today"]["image"], s["today"]["text"], s["today"]["fx"]) == (3, 1, 1, 1)
    assert s["yesterday"]["calls"] == 1
    assert s["week"]["calls"] == 5 and s["total"]["calls"] == 6
    assert (s["active_groups"], s["used_groups_week"]) == (2, 2)          # 沒有群組的列不算群組
    assert set(s) == {"today", "yesterday", "week", "total", "active_groups", "used_groups_week"}


def test_missing_counts_and_tokens(db):
    with db.write() as conn:
        add(conn, "2026-12-18T01:00:00.000Z", tokens=(10, 5, 1000, 20), cost=0.5)
        add(conn, "2026-12-18T01:00:01.000Z", tokens=None, cost=None, outcome="timeout")
        add(conn, "2026-12-18T01:00:02.000Z", tokens=(0, 0, 0, 0), cost=0, outcome="error")
        add(conn, "2026-12-18T01:00:03.000Z", tokens=(1, 2, 3, 4), cost=None)
    with db.read() as conn:
        s = us.stats(conn)
    assert s == {"calls": 4, "image": 4, "text": 0, "fx": 0, "tokens": 10 + 5 + 20 + 1 + 2 + 4,
                 "cache_read": 1003, "tokens_missing": 1, "cost_usd": 0.5, "cost_missing": 2}


def test_empty_table(db):
    with db.read() as conn:
        assert us.stats(conn) == us.empty()
        assert us.by_group(conn) == {} and us.per_group(conn, NOW, TZ) == {} and us.top_groups(conn, None, None) == []
        s = us.summary(conn, NOW, TZ)
    assert s["total"] == us.empty() and s["active_groups"] == 0


def test_per_group_and_top(db):
    with db.write() as conn:
        for _ in range(3):
            add(conn, "2026-12-18T01:00:00.000Z", group="Ca")
        add(conn, "2026-12-10T01:00:00.000Z", group="Ca", cost=None)
        for _ in range(3):
            add(conn, "2026-12-17T01:00:00.000Z", group="Cb")
        add(conn, "2026-12-18T02:00:00.000Z", group="Cc")
        add(conn, "2026-12-18T02:00:00.000Z", group=None)
    with db.read() as conn:
        g = us.per_group(conn, NOW, TZ)
        top = us.top_groups(conn, *us.periods(NOW, TZ)["week"])
        none_only = us.stats(conn, group_id=None)
        ca = us.stats(conn, group_id="Ca")
    assert (g["Ca"]["today"]["calls"], g["Ca"]["week"]["calls"], g["Ca"]["total"]["calls"]) == (3, 3, 4)
    assert g["Ca"]["total"]["cost_missing"] == 1 and g["Ca"]["last_used_at"] == "2026-12-18T01:00:00.000Z"
    assert g["Cb"]["today"] == us.empty() and g["Cb"]["week"]["calls"] == 3
    assert None in g                                         # 沒有群組情境的列另外一組（後台的「未歸屬」）
    assert [gid for gid, _ in top] == ["Ca", "Cb", "Cc"]     # 同次數依 group_id 排
    assert none_only["calls"] == 1 and ca["calls"] == 4


def test_tuple_rows_without_row_factory(db):
    """健康檢查用的唯讀連線不一定設 row_factory：tuple 也要算得對。"""
    with db.write() as conn:
        add(conn, "2026-12-18T01:00:00.000Z")
        add(conn, "2026-12-18T01:00:00.000Z", group="Cb", kind="text", cost=None)
    uri = db.path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        assert us.stats(conn) == {**us.empty(), "calls": 2, "image": 1, "text": 1, "tokens": 70, "cache_read": 200,
                                  "cost_usd": 0.01, "cost_missing": 1}
        g = us.by_group(conn)
        assert g["Cb"]["calls"] == 1 and g["Ca"]["last_used_at"] == "2026-12-18T01:00:00.000Z"
        assert us.summary(conn, NOW, TZ)["today"]["calls"] == 2
        c2 = connect(db.path)                    # app 的連線（sqlite3.Row）算出一樣的數字
        try:
            assert us.stats(c2) == us.stats(conn) and us.by_group(c2) == us.by_group(conn)
        finally:
            c2.close()
    finally:
        conn.close()


def test_import_loads_no_other_app_modules():
    """乾淨的直譯器（-I：不讀 PYTHONPATH、使用者 site）照腳本的做法把專案根目錄放進 sys.path 後 import：
    除了 app 本身與 app.usage_stats，不能載入任何其他 app.* 模組。"""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import app.usage_stats; "
            "import json; print(json.dumps(sorted(m for m in sys.modules if m == 'app' or m.startswith('app.'))))")
    out = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT)], capture_output=True, text=True, timeout=30,
                         cwd="/")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ["app", "app.usage_stats"]
    assert (ROOT / "app" / "__init__.py").read_text(encoding="utf-8").strip() == ""
