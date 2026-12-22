"""可能重複記帳的提醒（SPEC §8.6）：只提醒、不擋、不改待確認、不影響結算。"""

from __future__ import annotations

import dataclasses

import pytest

from .conftest import image_at, post_events, receipt, result, text_event
from .test_liff import CHANNEL, LIFF_ID
from .test_flex import buttons, texts, valid
from .test_multi_items import item, preview
from .test_choices_flex import choice_buttons, tap

HINT = "是不是記了兩次"
TODAY = "2023-11-15"          # 測試事件 timestamp 在 Asia/Kuala_Lumpur 的日期


@pytest.fixture
def settings(settings, request):
    if "liff" in request.node.name:                     # 表單記帳要有 LIFF 設定
        settings = dataclasses.replace(settings, liff_id=LIFF_ID, line_login_channel_id=CHANNEL)
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def card_text(fake_line) -> str:
    return " ".join(texts(fake_line.replies[-1]["messages"][0]))


def statuses(bot):
    return [tuple(r) for r in bot.rows("SELECT seq_no, status, needs_review FROM expenses ORDER BY seq_no")]


def test_same_meal_twice_hints_but_still_records(ready, fake_line):
    ready.send("晚餐 120 阿明付 全部分")
    assert HINT not in card_text(fake_line)
    out = ready.send("晚餐 120 阿明付 全部分", user="Uwang")       # 另一個人又記一次
    assert "可能重複" in out                                        # 通知預覽（alt）
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    assert "⚠ 跟 #1（晚餐，阿明 付）同一天同金額，是不是記了兩次？" in texts(msg)
    assert [b["action"]["data"] for b in buttons(msg)] == [f"cmd=delete&seq=2&tr={ready.tr}"]   # 照常入帳、刪除按鈕不變
    assert statuses(ready) == [(1, "active", 0), (2, "active", 0)]


def test_text_fallback_has_hint_and_delete_hint(ready, fake_line, monkeypatch, settings):
    worker = ready.client.app_state.worker
    monkeypatch.setattr(worker, "settings", dataclasses.replace(settings, settle_flex=False))
    ready.send("晚餐 120 全部分")
    out = ready.send("宵夜 120 全部分", user="Uming")              # 付款人不同也提醒（各記成自己付）
    assert "⚠ 跟 #1（晚餐，Remus 付）同一天同金額，是不是記了兩次？" in out
    assert "真的重複就刪掉這筆：@我 刪 #2" in out


def test_lists_at_most_two_same_payer_first(ready, fake_line):
    ready.send("A 50 全部分")                                       # #1 Remus 付
    ready.send("B 50 全部分", user="Uming")                         # #2 阿明 付（會被提醒，無妨）
    ready.send("C 50 全部分", user="Uwang")                         # #3 小王 付
    ready.send("D 50 全部分", user="Uming")                         # #4 阿明 付
    line = next(t for t in texts(fake_line.replies[-1]["messages"][0]) if HINT in t)
    assert line.startswith("⚠ 跟 #2（B，阿明 付）、#3（C，小王 付）同一天")
    assert "#1" not in line


def test_long_description_clipped(ready, fake_line):
    ready.send("超級豪華海鮮大餐含龍蝦帝王蟹 120 全部分")
    ready.send("晚餐 120 全部分", user="Uming")
    assert "#1（超級豪華海鮮大餐…，Remus 付）" in card_text(fake_line)


@pytest.mark.parametrize("second", ["晚餐 121 全部分", "晚餐 TWD 120 全部分"])
def test_different_amount_or_currency_no_hint(ready, fake_line, second):
    ready.send("晚餐 120 全部分")
    ready.send(second, user="Uming")
    assert HINT not in card_text(fake_line)


def test_different_day_no_hint(ready, fake_line):
    ready.send("晚餐 120 全部分")
    with ready.db() as conn:
        conn.execute("UPDATE expenses SET occurred_on='2023-11-14' WHERE seq_no=1")
    ready.send("晚餐 120 全部分", user="Uming")
    assert HINT not in card_text(fake_line)


def test_deleted_no_hint(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("刪 #1")
    assert ready.rows("SELECT status FROM expenses WHERE seq_no=1")[0][0] == "deleted"
    ready.send("晚餐 120 全部分", user="Uming")
    assert HINT not in card_text(fake_line)


def test_repayment_not_compared(ready, fake_line):
    ready.send("還款 小王 給 Remus 120")
    assert ready.rows("SELECT kind FROM expenses WHERE seq_no=1")[0][0] == "repayment"
    ready.send("晚餐 120 全部分")
    assert HINT not in card_text(fake_line)
    ready.send("還款 小王 給 Remus 120")                           # 還款本身也不提醒
    assert HINT not in " ".join(fake_line.texts()[-1:])


def test_multi_items_same_event_do_not_hint_each_other(ready, fake_line, fake_extractor):
    preview(ready, fake_extractor, item("午餐", "100"), item("晚餐", "100"), text="午餐100 晚餐100 全部分")
    bs = choice_buttons(fake_line)
    tap(ready, bs["全部記下（2 筆）"], user="Uming")
    assert len(statuses(ready)) == 2
    assert HINT not in card_text(fake_line)
    # 之後另一則再記同金額 → 提醒（列出兩筆）
    ready.send("宵夜 100 全部分", user="Uming")
    assert "⚠ 跟 #2（晚餐，阿明 付）、#1（午餐，阿明 付）" in card_text(fake_line)


def test_multi_items_hint_against_earlier_entry(ready, fake_line, fake_extractor):
    ready.send("午餐 100 阿明付 全部分")
    preview(ready, fake_extractor, item("午餐", "100"), item("酒", "30"), text="午餐100 酒30 全部分")
    tap(ready, choice_buttons(fake_line)["全部記下（2 筆）"], user="Uming")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    bubbles = msg["contents"]["contents"]
    assert HINT in " ".join(texts({"contents": bubbles[0]})) and HINT not in " ".join(texts({"contents": bubbles[1]}))


def test_image_entry_hints(ready, fake_line, fake_extractor):
    ready.send("晚餐 86.40 全部分")
    post_events(ready.client, [image_at("I500", "500")])
    ready.drain()
    fake_extractor.results = [result(receipt(total="86.40"))]
    ready.send("全部分", quoted="500", user="Uming")
    assert ready.rows("SELECT source FROM expenses WHERE seq_no=2")[0][0] == "image"
    assert "⚠ 跟 #1（晚餐，Remus 付）同一天同金額，是不是記了兩次？" in card_text(fake_line)


def test_images_in_one_batch_do_not_hint_each_other(ready, fake_line, fake_extractor):
    for i, mid in enumerate(("601", "602")):
        fake_line.image_body = b"\xff\xd8\xff\xe0" + bytes([i]) * 100     # 不同照片（同一張照片同批兩次會提醒，DP-01）
        post_events(ready.client, [image_at("I" + mid, mid, ts=1_699_999_990_000 + i * 1000)])
        ready.drain()
    fake_extractor.results = [result(receipt(total="10.00"), receipt(total="10.00", idx=1))]
    ready.send("記最近 2 張 全部分")
    assert len(statuses(ready)) == 2
    assert HINT not in card_text(fake_line)


def test_liff_form_entry_hints(ready, fake_line):
    ready.send("晚餐 1200 TWD 全部分")
    post_events(ready.client, [text_event(
        eid="F1", text=f"📝 記帳：晚餐 1200 TWD｜付：Remus｜分：全部｜日期：{TODAY}", user="Uming")])
    ready.drain()
    assert len(statuses(ready)) == 2
    assert "⚠ 跟 #1（晚餐，Remus 付）同一天同金額，是不是記了兩次？" in card_text(fake_line)
