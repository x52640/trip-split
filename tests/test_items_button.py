"""記帳卡〔🧾 逐項分〕按鈕：哪些卡有、哪些沒有（測試名含 flex_on＝卡片開著）。"""

from __future__ import annotations

import dataclasses
from urllib.parse import parse_qs, urlsplit

import pytest

from app import liff
from app.commands import common
from tests.conftest import GROUP, image_at, post_events, receipt, result
from tests.items_util import book, page, store
from tests.test_liff import LIFF_ID, form, make_app, verifier  # noqa: F401
from tests.test_liff import settings as liff_settings  # noqa: F401
from tests.test_liff_items import picks_of

LABEL = "🧾 逐項分"


@pytest.fixture
def settings(liff_settings, request):  # noqa: F811
    return dataclasses.replace(liff_settings, llm_slots=1) if "one_slot" in request.node.name else liff_settings


def cards(line) -> list[dict]:
    """最近一次回覆裡的每張卡。"""
    out = []
    for m in line.replies[-1]["messages"]:
        if m["type"] == "flex":
            c = m["contents"]
            out += c["contents"] if c["type"] == "carousel" else [c]
    return out


def rows(card: dict) -> list[list[str]]:
    return [[b["action"]["label"] for b in r["contents"]] for r in card["footer"]["contents"] if r["type"] == "box"]


def items_uri(card: dict) -> str | None:
    found = [b["action"]["uri"] for r in card["footer"]["contents"] if r["type"] == "box" for b in r["contents"]
             if b["action"]["label"] == LABEL]
    assert len(found) <= 1
    return found[0] if found else None


@pytest.fixture
def ready(bot, fake_extractor):
    bot.setup_roster()
    book(bot, fake_extractor)
    return bot


def test_flex_on_new_card_has_own_row_and_link(ready, fake_line, settings):
    (card,) = cards(fake_line)
    assert rows(card) == [["✏️ 修改", "🗑 刪除"], [LABEL]]
    url = urlsplit(items_uri(card))
    q = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"https://liff.line.me/{LIFF_ID}/items"
    assert q["e"] == ["1"] and q["tr"] == [ready.tr] and liff.check_token(settings, q["t"][0]) == GROUP


def test_flex_on_edited_quoted_and_unchanged_cards(ready, client, settings, fake_line):
    for text, kw in (("改 #1 金額 120", {}), ("改 #1", {}), ("", {"quoted": "901"})):
        ready.send(text, **kw)
        assert items_uri(cards(fake_line)[0]) is not None, text
    store(ready)
    ready.send("改 #1 金額 110")
    data = page(client, settings)
    form(ready, liff.format_items(data, picks_of(ready, i4=["阿明"])), "S1")       # 逐項分結果卡：可以再改
    (done,) = cards(fake_line)
    assert "已修改" in done["header"]["contents"][0]["text"] and items_uri(done)
    form(ready, liff.format_items(page(client, settings), picks_of(ready, i4=["阿明"])), "S2")
    (same,) = cards(fake_line)
    assert same["header"]["contents"][0]["text"] == "沒有變更" and items_uri(same)


def test_flex_on_pending_review_card(bot, fake_extractor, fake_line):
    bot.setup_roster()
    book(bot, fake_extractor)
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET needs_review=1")
        conn.commit()
    bot.send("改 #1 金額 120")
    assert rows(cards(fake_line)[0]) == [["✅ 確認"], ["✏️ 修改", "🗑 刪除"], [LABEL]]
    bot.send("確認 #1")
    assert rows(cards(fake_line)[0]) == [["✏️ 修改", "🗑 刪除"], [LABEL]]


def test_flex_on_text_and_repayment_have_none(ready, fake_line):
    ready.send("晚餐 100 全部分")
    assert rows(cards(fake_line)[0]) == [["✏️ 修改", "🗑 刪除"]]
    ready.send("改 #2 金額 120")
    assert items_uri(cards(fake_line)[0]) is None
    ready.send("還款 阿明 給 Remus 10")
    assert "💸" in fake_line.texts()[-1] + str(cards(fake_line)) and items_uri(cards(fake_line)[0]) is None


def split_receipt(bot, fake_extractor, fake_line) -> None:
    """一張收據分開記成 2 筆。"""
    from tests.test_items_read import LIST
    from tests.test_image_queue import open_q, press
    bot.setup_roster()
    post_events(bot.client, [image_at("I1", "901")])
    bot.drain()
    fake_extractor.results.append(result(receipt(total=None, line_items=LIST)))
    bot.send("", quoted="901")
    press(bot, open_q(bot), "split")
    assert len(bot.rows("SELECT 1 FROM expenses")) == 2


def test_flex_on_split_receipt_never_has_button(bot, fake_extractor, fake_line):
    """第一筆的卡在兄弟帳寫入前就組好：當下看不到兄弟，也不能出按鈕。"""
    split_receipt(bot, fake_extractor, fake_line)
    got = cards(fake_line)
    assert len(got) == 2 and [items_uri(c) for c in got] == [None, None]
    for seq in (1, 2):
        bot.send(f"改 #{seq} 金額 70")
        assert "已修改" in fake_line.texts()[-1] and items_uri(cards(fake_line)[0]) is None
    bot.send("刪 #2")
    bot.send("改 #1 金額 80")
    assert "已修改" in fake_line.texts()[-1] and items_uri(cards(fake_line)[0]) is None


def test_flex_on_two_separate_receipts_both_have(bot, fake_extractor, fake_line):
    bot.setup_roster()
    post_events(bot.client, [image_at("I1", "901"), image_at("I2", "902", ts=1_700_000_001_000)])
    bot.drain()
    fake_extractor.results.append(lambda imgs: result(*(receipt(total=f"11{i}.00", idx=i) for i in range(len(imgs)))))
    bot.send("記最近 2 張", ts=1_700_000_002_000)
    urls = [items_uri(c) for c in cards(fake_line)]
    assert [parse_qs(urlsplit(u).query)["e"] for u in urls] == [["1"], ["2"]]


@pytest.mark.parametrize("sql", [
    "UPDATE images SET purged_at='x'",                                              # 圖已清掉
    "INSERT INTO images SELECT 'x2', group_id, line_user_id, path, content_type, event_at, received_at, expense_id, "
    "purged_at FROM images",                                                        # 多張圖合成一筆
    "UPDATE members SET active=0 WHERE nickname<>'Remus'",                          # 只剩 1 位啟用成員
])
def test_flex_on_button_gone_when_condition_fails(ready, fake_line, sql):
    with ready.db() as conn:
        conn.execute(sql)
        conn.commit()
    ready.send("改 #1 金額 120")
    assert "已修改" in fake_line.texts()[-1] and rows(cards(fake_line)[0]) == [["✏️ 修改", "🗑 刪除"]]


def test_flex_on_two_active_members_is_enough(ready, fake_line):
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname NOT IN ('Remus', '阿明')")
        conn.commit()
    ready.send("改 #1 金額 120")
    assert items_uri(cards(fake_line)[0])


def test_flex_on_one_slot_has_none(ready, fake_line):
    assert rows(cards(fake_line)[0]) == [["✏️ 修改", "🗑 刪除"]]


def test_flex_on_two_slots_is_enough(ready, settings):
    with ready.db() as conn:
        assert common.items_url(conn, dataclasses.replace(settings, llm_slots=2), GROUP, 1)
        assert common.items_url(conn, settings, GROUP, 99) is None


def test_flex_on_liff_off_has_none(ready, fake_line):
    assert rows(cards(fake_line)[0]) == [["🗑 刪除"]]


def test_plain_text_mode_has_no_link(ready, settings, fake_line):
    """沒開卡片：不出按鈕，也不加文字連結。"""
    assert not settings.settle_flex and LABEL not in fake_line.texts()[-1] and "/items" not in fake_line.texts()[-1]
    with ready.db() as conn:
        assert common.items_url(conn, settings, GROUP, 1) is None
        assert common.items_url(conn, dataclasses.replace(settings, settle_flex=True), GROUP, 1)


def test_samples_cover_the_button():
    """樣本卡（版面、按鈕檢查掃的就是它們）要有：有按鈕的一般卡、待確認卡、逐項分結果卡（含 ≥ 6 人精簡版）。"""
    from app import card_samples
    stress, usual = card_samples.stress_cases(), card_samples.check_cases()

    def labels(msg) -> list[list[list[str]]]:
        c = msg["contents"]
        return [rows(b) for b in (c["contents"] if c["type"] == "carousel" else [c])]
    multi = labels(stress["entry_multi"])
    assert multi[0][-1] == multi[1][-1] == [LABEL] and multi[2][-1] != [LABEL]
    small, big = labels(stress["entry_items"])
    assert small[-1] == [LABEL] and big == [["✅ 確認"], ["✏️ 修改", "🗑 刪除"], [LABEL]]
    assert "其他大家平分" in str(usual["entry_items"])
    small, big = (str(b) for b in stress["entry_items"]["contents"]["contents"])
    assert "已修改" in small and "等 " not in small and "等 13 項" in big and "待確認" in big
    assert "分攤（自訂）" in big and len(card_samples.BIG8) >= 6
