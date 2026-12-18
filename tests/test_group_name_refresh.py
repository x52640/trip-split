"""群組名稱背景更新（2026-12-18）：worker 處理已啟用群組的事件時，向 LINE 補上／更新 groups.name（後台顯示用）。"""

from __future__ import annotations

from app import hosts

from .conftest import GROUP, post_events, text_event

OTHER = "Cnot-enabled"


def name_of(bot, gid=GROUP):
    rows = bot.rows("SELECT name FROM groups WHERE group_id=?", (gid,))
    return rows[0]["name"] if rows else None


def set_name(bot, name, gid=GROUP):
    with bot.db() as conn:
        conn.execute("UPDATE groups SET name=? WHERE group_id=?", (name, gid))
        conn.commit()


def worker(bot):
    return bot.client.app_state.worker


def age(bot, sec, gid=GROUP):
    """把上次嘗試時間往前推 sec 秒（模擬時間經過）。"""
    at, ok = worker(bot)._group_name_tried[gid]
    worker(bot)._group_name_tried[gid] = (at - sec, ok)


def test_null_name_filled_then_not_requeried_within_24h(bot, fake_line):
    bot.send("嗨")
    set_name(bot, None)
    worker(bot)._group_name_tried.clear()
    fake_line.group_names[GROUP] = "  馬來西亞   旅遊團 "
    calls = fake_line.summary_calls
    bot.send("嗨")
    assert name_of(bot) == "馬來西亞 旅遊團"            # 清洗規則同啟用時
    assert fake_line.summary_calls == calls + 1
    age(bot, 23 * 3600)
    bot.send("嗨")
    assert fake_line.summary_calls == calls + 1          # 24 小時內不重查


def test_renamed_after_24h(bot, fake_line):
    fake_line.group_names[GROUP] = "舊名"
    bot.send("嗨")
    assert name_of(bot) == "舊名"
    fake_line.group_names[GROUP] = "新名"
    age(bot, 24 * 3600 + 1)
    bot.send("嗨")
    assert name_of(bot) == "新名"


def test_line_failure_keeps_name_and_reply_and_retries_after_10min(bot, fake_line):
    bot.send("嗨")
    set_name(bot, "原本的名字")
    worker(bot)._group_name_tried.clear()
    fake_line.group_names.pop(GROUP, None)               # summary 回 404
    calls, replies = fake_line.summary_calls, len(fake_line.replies)
    out = bot.send("嗨")
    assert len(fake_line.replies) == replies + 1 and out  # 照常回覆
    assert fake_line.summary_calls == calls + 1
    assert name_of(bot) == "原本的名字"                   # 不被 NULL 蓋掉
    age(bot, 9 * 60)
    bot.send("嗨")
    assert fake_line.summary_calls == calls + 1          # 失敗後 10 分鐘內不重試
    fake_line.group_names[GROUP] = "查到了"
    age(bot, 2 * 60)
    bot.send("嗨")
    assert fake_line.summary_calls == calls + 2 and name_of(bot) == "查到了"


def test_exception_in_refresh_does_not_break_reply(bot, fake_line, monkeypatch):
    async def boom(group_id, timeout=3):
        raise RuntimeError("x")
    monkeypatch.setattr(worker(bot).line, "group_name", boom)
    out = bot.send("嗨")
    assert out
    assert worker(bot)._group_name_tried[GROUP][1] is False


def test_not_enabled_group_not_queried(bot, fake_line):
    fake_line.group_names[OTHER] = "別的群"
    calls = fake_line.summary_calls
    post_events(bot.client, [text_event("X1", "嗨", mention_self=True, group=OTHER)])
    bot.drain()
    assert fake_line.summary_calls == calls
    assert name_of(bot, OTHER) is None
    assert OTHER not in worker(bot)._group_name_tried     # 沒打 LINE 不算嘗試：啟用後下一個事件就能查


def test_refresh_group_name_skips_empty_and_unchanged(bot):
    bot.send("嗨")
    with bot.db() as conn:
        conn.execute("UPDATE groups SET name='甲' WHERE group_id=?", (GROUP,))
        assert hosts.refresh_group_name(conn, GROUP, "  ") is False
        assert hosts.refresh_group_name(conn, GROUP, "甲") is False
        assert hosts.refresh_group_name(conn, GROUP, "x" * 100) is True
        assert conn.execute("SELECT name FROM groups WHERE group_id=?", (GROUP,)).fetchone()[0] == "x" * hosts.MAX_GROUP_NAME

