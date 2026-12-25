"""逐項分過的帳之後再改：總額、幣別、付款人照誰吃什麼重算；說明文字、「有沒有變更」、分開記的判斷。"""

from __future__ import annotations

import json

import pytest

from app import currency, item_split, ledger
from tests.conftest import GROUP
from tests.items_util import LINES, book, exp, shares, split_of
from tests.test_liff import form, make_app, settings, verifier  # noqa: F401


def split_by_items(bot, picks: dict[int, list[str]], seq=1, lines=LINES, pool=None) -> None:
    """直接用帳本寫成逐項分。picks＝{品項編號: [暱稱]}。"""
    e = exp(bot, seq)
    with bot.db() as conn:
        ids = pool or [r[0] for r in conn.execute("SELECT member_id FROM expense_shares WHERE expense_id=? "
                                                  "ORDER BY member_id", (e["expense_id"],))]
        items = [{"n": n, "a": round(float(a) * 100), "m": [bot.member_id(x) for x in picks.get(i, [])]}
                 for i, (n, a) in enumerate(lines, 1)]
        got, split = item_split.item_split(e["amount_minor"], e["payer_member_id"], items, ids,
                                           currency.unit(e["currency"]))
        ledger.update_expense(conn, GROUP, e["source_event_id"], "Uuser1", e, {}, got, split=split)
        conn.commit()


@pytest.fixture
def dinner(bot, fake_extractor):
    """110.00，四人；啤酒＝阿明、榴槤冰＝小王和阿傑。大家分 70.00＝每人 17.50。"""
    bot.setup_roster()
    assert book(bot, fake_extractor) == 1
    split_by_items(bot, {4: ["阿明"], 5: ["小王", "阿傑"]})
    assert shares(bot) == {"Remus": 1750, "阿明": 4750, "小王": 2250, "阿傑": 2250}
    return bot


def test_change_amount_recomputes(dinner):
    out = dinner.send("改 #1 金額 220")
    assert "已修改" in out and "阿明：啤酒；小王：榴槤冰（2 人分）；阿傑：榴槤冰（2 人分）；其他大家平分" in out
    assert shares(dinner) == {"Remus": 3500, "阿明": 9500, "小王": 4500, "阿傑": 4500}
    assert split_of(dinner)["items"][3] == {"n": "啤酒", "a": 3000, "m": [dinner.member_id("阿明")]}


def test_form_keep_split_recomputes_amount_and_payer(dinner, client, settings):
    from tests.test_liff import edit_api
    ver = edit_api(client, settings, 1).json()["edit"]["ver"]
    form(dinner, f"✏️ 修改 #1：110.01 MYR｜付：阿明｜分：不變｜日期：2023-11-15｜版本 {ver}｜旅程碼 {dinner.tr}", "F1")
    e = exp(dinner)
    assert (e["amount_minor"], e["payer_member_id"]) == (11001, dinner.member_id("阿明"))
    # 多的 0.01 給餘數最大的阿明（4750.43）
    assert shares(dinner) == {"Remus": 1750, "阿明": 4751, "小王": 2250, "阿傑": 2250}


def test_change_payer_moves_tie_break(bot, fake_extractor):
    bot.setup_roster()
    book(bot, fake_extractor, total="1.00")
    lines = (("a", "5"), ("b", "5"), ("c", "5"))
    split_by_items(bot, {1: ["Remus"], 2: ["阿明"], 3: ["小王"]}, lines=lines)
    assert shares(bot) == {"Remus": 34, "阿明": 33, "小王": 33}
    bot.send("改 #1 付款人 小王")
    assert shares(bot) == {"Remus": 33, "阿明": 33, "小王": 34}


def test_change_currency_recomputes_by_unit(dinner):
    dinner.send("改 #1 金額 JPY 1001")
    assert exp(dinner)["currency"] == "JPY"
    got = shares(dinner)                                   # 159.25／432.25／204.75／204.75 圓
    assert got == {"Remus": 15900, "阿明": 43200, "小王": 20500, "阿傑": 20500} and sum(got.values()) == 100100


def test_change_to_yen_with_cents_still_refused(bot, fake_extractor):
    bot.setup_roster()
    book(bot, fake_extractor, total="110.50")
    split_by_items(bot, {4: ["阿明"]})
    before = shares(bot), split_of(bot)
    assert "日圓沒有小數；改成 JPY 要一起改金額" in bot.send("改 #1 幣別 JPY")
    assert (shares(bot), split_of(bot), exp(bot)["currency"]) == (*before, "MYR")


def test_zero_person_comes_back_when_amount_grows(bot, fake_extractor):
    """1.00 時阿明只吃 1 分錢的糖，分到 0 元、不在分攤者裡；改成 1,000 就變回有錢，不當成新加的人。"""
    bot.setup_roster()
    book(bot, fake_extractor, total="1.00")
    split_by_items(bot, {1: ["Remus"], 2: ["阿明"]}, lines=(("大餐", "999.00"), ("糖", "1.00")))
    assert shares(bot) == {"Remus": 100}
    note = ledger_view(bot)["split_note"]
    assert note == "Remus：大餐；阿明：糖"                   # 0 元的人說明裡仍有名字，不是「成員7」
    bot.send("改 #1 金額 1000")
    assert shares(bot) == {"Remus": 99900, "阿明": 100}


def test_recompute_skips_person_limit(bot, fake_extractor):
    """人數上限後來變小：重算出來的人不算新加的，不擋。"""
    bot.setup_roster()
    book(bot, fake_extractor, total="1.00")
    split_by_items(bot, {1: ["Remus"], 2: ["阿明", "小王", "阿傑"]}, lines=(("大餐", "997.00"), ("糖", "3.00")))
    assert shares(bot) == {"Remus": 100}
    with bot.db() as conn:
        ledger.update_expense(conn, GROUP, "B1", "Uuser1", exp(bot), {"amount_minor": 100000}, max_split=2)
        conn.commit()
    assert shares(bot) == {"Remus": 99700, "阿明": 100, "小王": 100, "阿傑": 100}


def test_recompute_drops_deactivated_zero_person(bot, fake_extractor):
    """0 元的人後來被停用：改總額不會把他加回來，他點的品項改成大家分。"""
    bot.setup_roster()
    book(bot, fake_extractor, total="1.00")
    split_by_items(bot, {1: ["Remus"], 2: ["阿明"]}, lines=(("大餐", "999.00"), ("糖", "1.00")))
    with bot.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname='阿明'")
        conn.commit()
    bot.send("改 #1 金額 1000")
    got = shares(bot)
    assert "阿明" not in got and sum(got.values()) == 100000 and got["小王"] == got["阿傑"] == 33
    assert bot.member_id("阿明") not in split_of(bot)["pool"]


def test_deactivated_person_with_share_stays(dinner):
    with dinner.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname='阿明'")
        conn.commit()
    dinner.send("改 #1 金額 220")
    assert shares(dinner) == {"Remus": 3500, "阿明": 9500, "小王": 4500, "阿傑": 4500}


def test_only_description_keeps_shares(dinner):
    before = shares(dinner), split_of(dinner)
    dinner.send("改 #1 說明 聚餐")
    assert exp(dinner)["description"] == "聚餐" and (shares(dinner), split_of(dinner)) == before


def test_other_split_replaces_items(dinner):
    dinner.send("改 #1 分 平分")
    assert split_of(dinner) is None and set(shares(dinner).values()) == {2750}


def ledger_view(bot, seq=1) -> dict:
    with bot.db() as conn:
        return ledger.expense_view(conn, GROUP, seq)


def test_split_note_by_person():
    items = [{"n": f"菜{k}", "a": 100, "m": [2]} for k in range(5)] + [{"n": "湯", "a": 100, "m": [1, 3]}]
    split = {"portions": [{"amount": 900, "members": [1]}], "rest": [], "items": items, "pool": [2, 1]}
    name = {1: "甲", 2: "乙", 3: "丙"}.get
    # 「大家」的順序在前，不在「大家」裡的人（丙）排後面；剛好 5 樣全列；每一樣都有人點＝沒有最後一段
    assert ledger.split_note(split, 900, name) == "乙：菜0、菜1、菜2、菜3、菜4；甲：湯（2 人分）；丙：湯（2 人分）"
    items[5]["m"] = [2]
    assert ledger.split_note(split, 900, name) == "乙：菜0、菜1、菜2、菜3、菜4 等 6 樣"
    items[5]["m"] = []
    assert ledger.split_note(split, 900, name) == "乙：菜0、菜1、菜2、菜3、菜4；其他大家平分"


def test_odd_names_cannot_fake_another_person():
    items = [{"n": "茶\n小王：龍蝦；其他｜項\u2028大家", "a": 100, "m": [1]}, {"n": "\u202e\ud800", "a": 100, "m": [1]},
             {"n": "很長的品名" * 9, "a": 100, "m": [1]}, {"n": "👨\u200d👩\u200d👧 餐", "a": 100, "m": [1]}]
    split = {"items": items, "pool": [1, 2]}
    assert ledger.split_note(split, 900, {1: "阿\r\n明：；"}.get) == (
        "阿 明：茶 小王 龍蝦 其他 項 大家、品項2、" + ("很長的品名" * 4) + "、👨\u200d👩\u200d👧 餐")
    assert item_split.note_lines(items, [1], {1: "\u200b"}.get)[0].startswith("成員1：茶")
    assert item_split.plain("字" * 18 + "👨\u200d👩", "") == "字" * 18 + "👨"      # 不切在組合表情符號中間
    assert item_split.plain("海\u200b南\u202e雞飯", "") == "海南雞飯"        # 只拿掉看不見的字，後面的留著


def test_item_notes_for_the_card():
    """每個分攤者一格（沒點＝None）；點了東西但分到 0 元的人沒有金額那一列，寫在最後。"""
    name = {1: "甲", 2: "乙", 3: "丙"}.get
    split = {"items": [{"n": "麵", "a": 1, "m": [2]}, {"n": "糖", "a": 1, "m": [3]}, {"n": "飯", "a": 1, "m": []}], "pool": [1, 2]}
    assert ledger.item_notes(split, [1, 2], name) == {"share_items": [None, "麵"], "share_tail": ["丙：糖", "其他大家平分"]}
    split["items"].pop()
    assert ledger.item_notes(split, [1, 2, 3], name) == {"share_items": [None, "麵", "糖"], "share_tail": []}
    assert ledger.item_notes(None, [1], name) == ledger.item_notes({"portions": [], "rest": [1]}, [1], name) == {}


def test_split_changed():
    a = {"portions": [{"amount": 50, "members": [1]}, {"amount": 50, "members": [2]}], "rest": [], "pool": [1, 2],
         "items": [{"n": "x", "a": 5, "m": [1]}, {"n": "y", "a": 5, "m": [2]}]}
    swapped = {**a, "items": [{"n": "x", "a": 5, "m": [2]}, {"n": "y", "a": 5, "m": [1]}]}
    plain = {k: a[k] for k in ("portions", "rest")}
    assert not ledger.split_changed([2, 1], json.loads(json.dumps(a)), [1, 2], a)
    assert ledger.split_key([1, 2], swapped) == ledger.split_key([1, 2], a)       # 每人金額一樣
    assert ledger.split_changed([1, 2], swapped, [1, 2], a)
    assert ledger.split_changed([1, 2], {**a, "pool": [1, 2, 3]}, [1, 2], a)
    assert ledger.split_changed([1, 2], plain, [1, 2], a) and ledger.split_changed([1, 2], a, [1, 2], plain)
    assert ledger.split_changed([1], None, [1, 2], None) and not ledger.split_changed([1, 2], None, [2, 1], None)


def test_form_to_same_fixed_amounts_drops_items(dinner, client, settings):
    """修改表單轉成指定金額，每人金額剛好一樣：也算有改，之後就不再是逐項分。"""
    from tests.test_liff import edit_api
    ver = edit_api(client, settings, 1).json()["edit"]["ver"]
    form(dinner, "✏️ 修改 #1：110.00 MYR｜付：Remus｜分：Remus 17.50、阿明 47.50、小王 22.50、阿傑 22.50｜日期：2023-11-15"
                 f"｜版本 {ver}｜旅程碼 {dinner.tr}", "F1")
    assert "items" not in split_of(dinner) and shares(dinner)["阿明"] == 4750


def test_ledger_web_history_says_items(dinner):
    from app.ledger_web import audit_sentence
    texts = []

    def last() -> str:
        a = dinner.rows("SELECT * FROM audit_log WHERE expense_id IS NOT NULL ORDER BY id DESC LIMIT 1")[0]
        return audit_sentence(a["action"], json.loads(a["before_json"]), json.loads(a["after_json"]), "Remus", str)
    texts.append(last())
    dinner.send("改 #1 金額 220")
    texts.append(last())
    assert texts[0] == "Remus 把分法改成逐項分"
    assert "金額從" in texts[1] and "分法" not in texts[1]           # 只改總額：每人金額跟著重算，不是改分法


# ---- 哪些帳能逐項分 ----

def source(bot, seq=1):
    with bot.db() as conn:
        return ledger.items_source(conn, GROUP, exp(bot, seq))


def test_items_source_conditions(bot, fake_extractor):
    bot.setup_roster()
    book(bot, fake_extractor)
    assert source(bot)["message_id"] == "901"
    bot.send("晚餐 100 全部分")
    assert source(bot, 2) is None                                   # 文字帳
    with bot.db() as conn:
        assert ledger.items_source(conn, "Cother", exp(bot)) is None

        def patched(sql: str):
            conn.execute("BEGIN")                       # 連線是自動提交：不開交易就還原不了，下一項會被這項擋掉
            conn.execute(sql)
            got = ledger.items_source(conn, GROUP, conn.execute("SELECT * FROM expenses WHERE seq_no=1").fetchone())
            conn.rollback()
            return got
        assert patched("SELECT 1") is not None
        assert patched("UPDATE images SET purged_at='x'") is None
        assert patched("UPDATE images SET expense_id=NULL") is None
        assert patched("UPDATE expenses SET status='deleted' WHERE seq_no=1") is None
        assert patched("UPDATE expenses SET source='text' WHERE seq_no=1") is None
        assert patched("UPDATE expenses SET kind='repayment' WHERE seq_no=1") is None
        assert patched("INSERT INTO images SELECT 'x2', group_id, line_user_id, path, content_type, event_at, "
                       "received_at, expense_id, purged_at FROM images") is None        # 連著兩張圖
        assert patched("SELECT 1") is not None                      # 上面每一項都有還原


def test_same_event_other_images_are_not_split(bot, fake_extractor):
    """記最近 2 張：同事件、讀到的收據一模一樣，但各連各的圖 → 不是分開記，兩筆都能逐項分。"""
    from tests.conftest import image_at, post_events, receipt, result
    bot.setup_roster()
    post_events(bot.client, [image_at("I1", "901"), image_at("I2", "902", ts=1_700_000_001_000)])
    bot.drain()
    fake_extractor.results.append(lambda imgs: result(*(receipt(total="110.00", idx=i) for i in range(len(imgs)))))
    bot.send("記最近 2 張", ts=1_700_000_002_000)
    assert len(bot.rows("SELECT 1 FROM expenses")) == 2
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET raw_extraction='{}'")
        conn.commit()
    assert source(bot, 1)["message_id"] != source(bot, 2)["message_id"]


