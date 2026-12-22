"""同一張照片又記一次的提醒（DP-01，SPEC §8.6）：檔案內容完全相同 → 記帳卡提醒，照常入帳、不擋。"""

from __future__ import annotations

import os

import pytest

from .conftest import GROUP, JPEG, image_at, post_events, receipt, result

T0 = 1_700_000_000_000
MIN = 60_000
PHOTO = "這張照片跟"
SAME_AMOUNT = "同一天同金額"
OTHER = b"\xff\xd8\xff\xe1" + b"\x00" * 100        # 跟 JPEG 一樣大、內容不同


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def upload(bot, mid, body=JPEG, ts=T0):
    bot.line.image_body = body
    post_events(bot.client, [image_at(f"I{mid}", mid, ts=ts)])
    bot.drain()


def record(bot, fake_extractor, mid, total="86.40", ts=T0 + 5 * MIN, user="Uuser1") -> str:
    fake_extractor.results = [result(receipt(total=total), description="晚餐")]
    return bot.send("全部分", quoted=mid, ts=ts, user=user)


def statuses(bot):
    return [tuple(r) for r in bot.rows("SELECT seq_no, status FROM expenses ORDER BY seq_no")]


def test_same_photo_twice_hints_and_still_records(ready, fake_extractor):
    upload(ready, "a")
    assert PHOTO not in record(ready, fake_extractor, "a", total="10.00")
    upload(ready, "b", ts=T0 + MIN)                                        # 同一張圖又傳一次（不同訊息）
    out = record(ready, fake_extractor, "b", total="20.00", user="Uming")
    assert "⚠ 這張照片跟 #1（晚餐，Remus 付）是同一張，是不是記了兩次？" in out
    assert "真的重複就刪掉這筆：@我 刪 #2" in out
    assert statuses(ready) == [(1, "active"), (2, "active")]


def test_same_size_different_bytes_no_hint(ready, fake_extractor):
    upload(ready, "a")
    record(ready, fake_extractor, "a", total="10.00")
    upload(ready, "b", body=OTHER, ts=T0 + MIN)
    assert len(OTHER) == len(JPEG)
    assert PHOTO not in record(ready, fake_extractor, "b", total="20.00")


def test_deleted_expense_no_hint(ready, fake_extractor):
    upload(ready, "a")
    record(ready, fake_extractor, "a", total="10.00")
    ready.send("刪 #1")
    assert statuses(ready) == [(1, "deleted")]
    upload(ready, "b", ts=T0 + MIN)
    assert PHOTO not in record(ready, fake_extractor, "b", total="20.00")


@pytest.mark.parametrize("how", ["purged", "missing"])
def test_purged_or_missing_file_no_hint(ready, fake_extractor, how):
    upload(ready, "a")
    record(ready, fake_extractor, "a", total="10.00")
    with ready.db() as conn:
        if how == "purged":
            conn.execute("UPDATE images SET purged_at='2023-11-15T00:00:00Z' WHERE message_id='a'")
        else:
            os.remove(conn.execute("SELECT path FROM images WHERE message_id='a'").fetchone()[0])
    upload(ready, "b", ts=T0 + MIN)
    out = record(ready, fake_extractor, "b", total="20.00")
    assert "#2" in out and PHOTO not in out


def test_other_group_same_bytes_no_hint(ready, fake_extractor):
    upload(ready, "a")
    record(ready, fake_extractor, "a", total="10.00")
    with ready.db() as conn:                       # 把 #1 連同照片搬到另一個群組
        cols = [r[1] for r in conn.execute("PRAGMA table_info(groups)")]
        sel = ", ".join("'Cother'" if c == "group_id" else c for c in cols)
        conn.execute(f"INSERT INTO groups ({', '.join(cols)}) SELECT {sel} FROM groups WHERE group_id=?", (GROUP,))
        conn.execute("UPDATE expenses SET group_id='Cother' WHERE seq_no=1")
        conn.execute("UPDATE images SET group_id='Cother' WHERE message_id='a'")
    upload(ready, "b", ts=T0 + MIN)
    assert PHOTO not in record(ready, fake_extractor, "b", total="20.00")


def test_photo_hint_wins_over_same_amount(ready, fake_extractor):
    upload(ready, "a")
    record(ready, fake_extractor, "a")
    upload(ready, "b", ts=T0 + MIN)
    out = record(ready, fake_extractor, "b")                              # 同圖、同日同金額
    assert "⚠ 這張照片跟 #1（晚餐，Remus 付）是同一張" in out
    assert SAME_AMOUNT not in out


def test_text_entry_unchanged(ready, fake_extractor):
    upload(ready, "a")
    record(ready, fake_extractor, "a", total="120.00")
    out = ready.send("晚餐 120 全部分", ts=T0 + 6 * MIN)
    assert PHOTO not in out
    assert "⚠ 跟 #1（晚餐，Remus 付）同一天同金額" in out


def test_same_photo_twice_in_one_batch_hints(ready, fake_extractor):
    upload(ready, "a", ts=T0 - 2 * MIN)
    upload(ready, "b", ts=T0 - MIN)                                        # 同一張圖連傳兩次、一起記
    fake_extractor.results = [result(receipt(total="10.00"), receipt(total="20.00", idx=1))]
    out = ready.send("記最近 2 張 全部分", ts=T0)
    assert len(statuses(ready)) == 2
    assert "⚠ 這張照片跟 #1（" in out
