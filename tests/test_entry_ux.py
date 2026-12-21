"""記帳結果卡片（確認／兩步刪除按鈕）＋引用回覆機器人的記帳訊息改帳（bot_messages）。"""

from __future__ import annotations

import asyncio
import dataclasses

import httpx
import pytest

from app import flex, ledger
from app.db import connect, utc_iso
from app.line_client import LineClient

from .conftest import ADMIN, GROUP, image_at, post_events, receipt, result, text_event
from .test_flex import buttons, postback_event, texts, valid


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def last_id(fake_line) -> str:
    return fake_line.sent_ids[-1][0]


def plain(bot, text, quoted=None, user="Uuser1") -> int:
    """沒 @ 的一般文字（可引用）；回傳送出前的回覆數。"""
    bot.n += 1
    ev = text_event(f"T{bot.n}", text, user=user)
    if quoted:
        ev["message"]["quotedMessageId"] = quoted
    before = len(bot.line.replies)
    post_events(bot.client, [ev])
    bot.drain()
    return before


def postback(bot, data, user="Uuser1") -> str:
    bot.n += 1
    post_events(bot.client, [postback_event(f"P{bot.n}", data, user=user)])
    bot.drain()
    return bot.line.texts()[-1]


def review_entry(bot, fake_extractor, mid="500"):
    post_events(bot.client, [image_at("I" + mid, mid)])
    bot.drain()
    fake_extractor.results = [result(receipt(total="600.00", subtotal="593.10", tax="33.57", tax_included=True))]
    bot.send("全部分", quoted=mid)


def row(bot, seq=1):
    return bot.rows("SELECT status, needs_review, amount_minor, currency, occurred_on, description, payer_member_id "
                    "FROM expenses WHERE seq_no=?", (seq,))[0]


# ---- 卡片 ----

def test_text_entry_card_has_delete_only_and_is_mapped(ready, fake_line):
    out = ready.send("晚餐 120 全部分")
    assert out == "記帳：#1 MYR 120.00"
    (msg,) = fake_line.replies[-1]["messages"]
    valid(msg)
    assert msg["type"] == "flex" and "#1 晚餐" in texts(msg)
    bs = buttons(msg)
    assert [b["action"]["data"] for b in bs] == [f"cmd=delete&seq=1&tr={ready.tr}"]
    assert bs[0]["action"]["displayText"] == "（刪除 #1？）"
    assert [tuple(r) for r in ready.rows("SELECT group_id, message_id, seq_no FROM bot_messages")] == \
        [(GROUP, last_id(fake_line), 1)]


def test_review_entry_card_has_confirm_and_delete(ready, fake_line, fake_extractor):
    review_entry(ready, fake_extractor)
    (msg,) = fake_line.replies[-1]["messages"]
    valid(msg)
    assert "待確認" in fake_line.texts()[-1]
    assert [b["action"]["data"] for b in buttons(msg)] == [f"cmd=confirm&seq=1&tr={ready.tr}", f"cmd=delete&seq=1&tr={ready.tr}"]
    assert buttons(msg)[0]["action"]["displayText"] == "（確認 #1）"
    assert any("⚠" in t for t in texts(msg))          # 讀到的值／原因
    assert ready.rows("SELECT seq_no FROM bot_messages")[0][0] == 1


def test_multi_image_entries_one_bubble_each(ready, fake_line, fake_extractor):
    for i, mid in enumerate(("601", "602")):
        post_events(ready.client, [image_at("I" + mid, mid, ts=1_699_999_990_000 + i * 1000)])
        ready.drain()
    fake_extractor.results = [result(receipt(total="10.00"), receipt(total="20.00", idx=1))]
    ready.send("記最近 2 張 全部分")
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    assert msg["contents"]["type"] == "carousel" and len(msg["contents"]["contents"]) == 2
    assert [b["action"]["data"] for b in buttons(msg)] == [f"cmd=delete&seq=1&tr={ready.tr}", f"cmd=delete&seq=2&tr={ready.tr}"]
    assert sorted(r[0] for r in ready.rows("SELECT seq_no FROM bot_messages")) == [1, 2]
    # 引用多筆的那則 → 要求指定編號，不改帳
    plain(ready, "金額 5", quoted=last_id(fake_line))
    assert "請指定編號" in fake_line.texts()[-1]
    assert row(ready, 1)["amount_minor"] == 1000


def test_text_mode_still_mapped(ready, fake_line, monkeypatch, settings):
    worker = ready.client.app_state.worker
    monkeypatch.setattr(worker, "settings", dataclasses.replace(settings, settle_flex=False))
    ready.send("晚餐 120 全部分")
    assert fake_line.replies[-1]["messages"][0]["type"] == "text"
    plain(ready, "金額 100", quoted=last_id(fake_line))
    assert row(ready)["amount_minor"] == 10000


# ---- 按鈕：確認 ----

def test_confirm_button_permissions_and_idempotent(ready, fake_line, fake_extractor):
    review_entry(ready, fake_extractor)
    assert postback(ready, f"cmd=confirm&seq=1&tr={ready.tr}", user="Uming") == "只有建立者或管理員可以確認 #1"
    assert row(ready)["needs_review"] == 1
    assert postback(ready, f"cmd=confirm&seq=1&tr={ready.tr}") == "✅ 已確認 #1，已納入結算"
    assert row(ready)["needs_review"] == 0
    assert postback(ready, f"cmd=confirm&seq=1&tr={ready.tr}") == "#1 不需要確認（已經在結算裡了）"
    assert postback(ready, f"cmd=confirm&seq=9&tr={ready.tr}") == "找不到 #9"
    assert postback(ready, f"cmd=confirm&seq=1&tr={ready.tr}", user="Ustranger").startswith("想用按鈕，請先")


def test_confirm_by_admin_and_after_delete(ready, fake_extractor):
    review_entry(ready, fake_extractor)
    ready.send("刪 #1")
    assert postback(ready, f"cmd=confirm&seq=1&tr={ready.tr}", user=ADMIN) == "#1 已刪除，不用確認"


# ---- 按鈕：兩步刪除 ----

def test_delete_is_two_step(ready, fake_line):
    ready.send("晚餐 120 全部分")
    version = ready.rows("SELECT ledger_version FROM groups")[0][0]
    out = postback(ready, f"cmd=delete&seq=1&tr={ready.tr}")
    assert out.startswith("確定刪除 #1？")
    (msg,) = fake_line.replies[-1]["messages"]
    valid(msg)
    assert [b["action"]["data"] for b in buttons(msg)] == [f"cmd=delete_yes&seq=1&tr={ready.tr}"]
    assert buttons(msg)[0]["action"]["label"] == "確定刪除"
    assert row(ready)["status"] == "active"                                   # 第一下不寫帳
    assert ready.rows("SELECT ledger_version FROM groups")[0][0] == version
    assert ready.rows("SELECT count(*) FROM bot_messages")[0][0] == 1       # 確認卡不是帳目結果，不記
    assert postback(ready, f"cmd=delete_yes&seq=1&tr={ready.tr}") == "🗑 已刪除 #1（編號不再使用；結算已排除）"
    assert row(ready)["status"] == "deleted"
    assert postback(ready, f"cmd=delete_yes&seq=1&tr={ready.tr}") == "#1 已經刪除過了"
    assert postback(ready, f"cmd=delete&seq=1&tr={ready.tr}") == "#1 已經刪除過了"


def test_delete_button_permissions(ready):
    ready.send("晚餐 120 全部分")
    assert postback(ready, f"cmd=delete&seq=1&tr={ready.tr}", user="Uming") == "只有建立者或管理員可以刪除 #1"
    assert postback(ready, f"cmd=delete_yes&seq=1&tr={ready.tr}", user="Uming") == "只有建立者或管理員可以刪除 #1"
    assert row(ready)["status"] == "active"
    assert postback(ready, f"cmd=delete_yes&seq=1&tr={ready.tr}", user=ADMIN).startswith("🗑 已刪除 #1")


# ---- 引用回覆改帳 ----

@pytest.mark.parametrize("mention", [False, True])
def test_quote_edits_each_field(ready, fake_line, mention):
    ready.send("晚餐 120 全部分")
    target = last_id(fake_line)

    def q(text):
        if mention:
            ready.send(text, quoted=target)
        else:
            plain(ready, text, quoted=target)
        return fake_line.texts()[-1]

    assert "✏️ 已修改" in q("金額 350") and row(ready)["amount_minor"] == 35000
    q("金额 TWD 400")
    assert (row(ready)["amount_minor"], row(ready)["currency"]) == (40000, "TWD")
    q("分 阿明 小王")
    assert sorted(r[0] for r in ready.rows("SELECT m.nickname FROM expense_shares s JOIN members m "
                                           "USING (member_id) JOIN expenses e USING (expense_id)")) == ["小王", "阿明"]
    q("付款人 阿明")
    assert row(ready)["payer_member_id"] == ready.rows("SELECT member_id FROM members WHERE nickname='阿明'")[0][0]
    q("日期 2026-12-08")
    assert row(ready)["occurred_on"] == "2026-12-08"
    q("說明 宵夜")
    assert row(ready)["description"] == "宵夜"
    assert q("確認") == "#1 不需要確認（已經在結算裡了）"
    assert q("刪").startswith("🗑 已刪除 #1")
    assert row(ready)["status"] == "deleted"


def test_quote_confirm_review_entry(ready, fake_line, fake_extractor):
    review_entry(ready, fake_extractor)
    plain(ready, "確認", quoted=last_id(fake_line))
    assert fake_line.texts()[-1] == "✅ 已確認 #1，已納入結算"


def test_quote_edit_reply_is_also_quotable(ready, fake_line):
    ready.send("晚餐 120 全部分")
    plain(ready, "金額 200", quoted=last_id(fake_line))
    plain(ready, "金額 300", quoted=last_id(fake_line))             # 引用「已修改」那則
    assert row(ready)["amount_minor"] == 30000


def test_quote_edit_permission(ready, fake_line):
    ready.send("晚餐 120 全部分")
    plain(ready, "金額 1", quoted=last_id(fake_line), user="Uming")
    assert fake_line.texts()[-1] == "只有建立者或管理員可以修改 #1"
    assert row(ready)["amount_minor"] == 12000


def test_quote_chat_without_mention_is_ignored(ready, fake_line, fake_extractor):
    ready.send("晚餐 120 全部分")
    target = last_id(fake_line)
    calls = (len(fake_extractor.text_calls), len(fake_extractor.calls))
    for text in ("哈", "哈哈這筆好貴", "好貴喔", "謝謝"):
        before = plain(ready, text, quoted=target)
        assert len(fake_line.replies) == before, text
    assert (len(fake_extractor.text_calls), len(fake_extractor.calls)) == calls     # 明顯閒聊：不叫 LLM
    for text in ("分開算吧", "金額好像不對", "說明", "日期 明天"):              # 像改帳 → 問 LLM；LLM 失敗 → 照舊不回
        before = plain(ready, text, quoted=target)
        assert len(fake_line.replies) == before, text
    assert ready.rows("SELECT reply_status FROM event_jobs WHERE webhook_event_id LIKE 'T%'")[0][0] == "skipped"
    assert row(ready)["amount_minor"] == 12000


def test_quote_free_text_with_mention_goes_normal_path(ready, fake_line, fake_extractor):
    ready.send("晚餐 120 全部分")
    target = last_id(fake_line)
    n = len(fake_extractor.text_calls)
    ready.send("這筆其實是 350", quoted=target)
    assert len(fake_extractor.text_calls) == n + 1                    # 一般自由文字處理
    assert row(ready)["amount_minor"] == 12000


def test_quote_non_entry_bot_message_is_ignored(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("結算")
    settle_id = last_id(fake_line)
    before = plain(ready, "確認", quoted=settle_id)
    assert len(fake_line.replies) == before
    before = plain(ready, "刪", quoted="some-user-message")
    assert len(fake_line.replies) == before
    assert row(ready)["status"] == "active"


def test_quoted_image_already_linked_hint(ready, fake_line, fake_extractor):
    review_entry(ready, fake_extractor)
    out = ready.send("謝謝", quoted="500")            # IS-07：＝引用那筆記帳卡；沒說要改什麼 → 回這筆的記帳卡
    assert out.startswith("這張圖已記為 #1（待確認）\n要改：長按這則訊息回覆")
    assert fake_line.replies[-1]["messages"][0]["type"] == "flex"


# ---- 保存期限、LINE 回應解析 ----

def test_bot_messages_purged_after_30_days(ready, fake_line):
    with connect(ready.client.app_state.settings.db_path) as conn:
        conn.execute("INSERT INTO bot_messages VALUES (?,?,?,?)", (GROUP, "old", 1, "2020-01-01T00:00:00.000Z"))
        conn.execute("INSERT INTO bot_messages VALUES (?,?,?,?)", (GROUP, "recent", 1, utc_iso()))
        conn.commit()
    ready.send("晚餐 120 全部分")                                    # 新記一筆時順手清
    ids = {r[0] for r in ready.rows("SELECT message_id FROM bot_messages")}
    assert "old" not in ids and "recent" in ids and last_id(fake_line) in ids
    with connect(ready.client.app_state.settings.db_path) as conn:
        assert ledger.purge_bot_messages(conn, "2100-01-01T00:00:00.000Z") == 2


def test_line_client_reads_sent_messages():
    def handler(request):
        return httpx.Response(200, json={"sentMessages": [{"id": "461230966842064897", "quoteToken": "IStG5h1Tz"}]})

    async def go(transport):
        c = LineClient("t", transport=httpx.MockTransport(transport))
        try:
            return await c.reply_messages_with_ids("rt", ["hi"], timeout=1)
        finally:
            await c.aclose()

    assert asyncio.run(go(handler)) == ("sent", ["461230966842064897"])
    assert asyncio.run(go(lambda r: httpx.Response(200, text="not json"))) == ("sent", [])
    assert asyncio.run(go(lambda r: httpx.Response(200, json={}))) == ("sent", [])
    assert asyncio.run(go(lambda r: httpx.Response(400, json={}))) == ("failed", [])


def test_entry_card_size_and_fallback():
    cards = [{"seq_no": i, "description": "晚餐", "merchant": None, "currency": "MYR", "amount_minor": 100,
              "payer": "Remus", "shares": [("Remus", 50), ("阿明", 50)], "needs_review": False, "notes": []}
             for i in range(1, 14)]
    assert flex.entry_message(cards[:12], "x") is not None
    assert flex.entry_message(cards, "x") is None                      # 超過 12 張 → 純文字
