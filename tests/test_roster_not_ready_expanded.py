"""ISS-0004 名單還沒確認時，模型把「其他大家」「全部加小宇」逐一列成目前已加入的人：
還沒加入的人會默默少算 → 擋下請管理員確認名單。自己把名字寫出來的照記。"""

from __future__ import annotations

import pytest

from app.intent import EVERYONE

from .conftest import intent, receipt, result
from .test_choices_flex import expenses
from .test_receipt_ask_card import card, labels, token

NOT_READY = "名單尚未確認"


@pytest.fixture
def unready(bot):
    """四人群只加入三位，名單沒確認。"""
    bot.setup_roster(names=(("Uuser1", "Remus"), ("Uming", "阿明"), ("Umark", "帥哥馬克")), confirm=False)
    return bot


def portion(amount, *members):
    return {"amount": amount, "members": list(members)}


def say(bot, fake_extractor, text, **kw):
    extra = {k: kw.pop(k) for k in ("portions", "rest") if k in kw}
    fake_extractor.text_results = [{**intent(**{"amount": "3000", "description": "晚餐", **kw}), **extra}]
    return bot.send(text)


WINE = {"portions": [portion("600", "m2")]}


@pytest.mark.parametrize("text, kw", [
    ("晚餐 3000，酒 600 阿明出，其他大家分", {**WINE, "rest": {"members": ["m1", "m2", "m3"]}}),
    ("晚餐 3000，酒 600 阿明出，剩下的平分", {**WINE, "rest": {"members": ["m1", "m2", "m3"]}}),
    ("晚餐 3000 阿明兩份", {"rest": {"members": ["m1", "m2", "m3"], "weights": [{"member": "m2", "weight": 2}]}}),
    ("晚餐 3000 一起分", {"participants": ["m1", "m2", "m3"]}),
    ("晚餐 3000，酒 600 阿明出，其他人分", {**WINE, "rest": {"members": ["m1", "m3"]}}),
    ("晚餐 3000，酒 600 阿明出，馬克 300，其他大家分",                   # 加入的人剛好都有寫到
     {"portions": [portion("600", "m2"), portion("300", "m3")], "rest": {"members": ["m1", "m2", "m3"]}}),
    ("晚餐 3000 我跟阿明馬克，全部分", {"participants": ["m1", "m2", "m3"]}),
    ("晚餐 3000，酒 600 阿明出，馬克 300，其他大家一起出",
     {"portions": [portion("600", "m2"), portion("300", "m3")], "rest": {"members": ["m1", "m2", "m3"]}}),
])
def test_everyone_listed_one_by_one_is_blocked(unready, fake_extractor, text, kw):
    assert NOT_READY in say(unready, fake_extractor, text, **kw)
    assert expenses(unready) == []


@pytest.mark.parametrize("text, kw", [
    ("晚餐 3000，酒 600 阿明出，剩下我跟馬克分", {**WINE, "rest": {"members": ["m1", "m3"]}}),      # 只寫一半的暱稱
    ("晚餐 3000 我跟阿明帥哥馬克分", {"participants": ["m1", "m2", "m3"]}),                         # 加入的人全寫出來
    ("晚餐 3000 全部我付，我跟阿明馬克分", {"payer": "m1", "participants": ["m1", "m2", "m3"]}),
    ("晚餐 3000 @Uming @Umark 分", {"participants": ["m2", "m3"]}),
    ("晚餐 3000 R 2000 M 1000", {"portions": [portion("2000", "m1"), portion("1000", "m3")],
                                 "rest": {"members": []}}),                                       # 每個人各寫了金額
])
def test_people_written_out_are_recorded(unready, fake_extractor, text, kw):
    assert say(unready, fake_extractor, text, **kw).startswith("✅ #1")
    assert len(expenses(unready)) == 1


@pytest.mark.parametrize("text, blocked", [
    ("晚餐 3000 我跟帥哥分", False),              # 暱稱前半
    ("晚餐 3000 我跟老陳分", False),              # 別名「老陳頭」的一部分
    ("河馬餐廳 3000 一起分", True),
    ("巧克力 3000 一起分", True),                 # 只碰巧有一個字相同，不算寫到他
])
def test_part_of_a_chinese_name(unready, fake_extractor, text, blocked):
    unready.send("別名 老陳頭", user="Umark")
    out = say(unready, fake_extractor, text, participants=["m1", "m3"])
    assert (NOT_READY in out) == blocked and len(expenses(unready)) == (not blocked)


def test_part_of_an_english_name_is_not_enough(bot, fake_extractor):
    """「Mar」不拆成兩個字母比：Remus 以外的 Mary 沒寫到 → 照擋。"""
    bot.setup_roster(names=(("Uuser1", "Remus"), ("Umary", "Mary")), confirm=False)
    assert NOT_READY in say(bot, fake_extractor, "Market 3000 一起分", participants=["m1", "m2"])


def test_same_sentence_is_fine_once_confirmed(unready, fake_extractor):
    with unready.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=1")
        conn.commit()
    out = say(unready, fake_extractor, "晚餐 3000，酒 600 阿明出，其他大家分", **WINE, rest={"members": ["m1", "m2", "m3"]})
    assert out.startswith("✅ #1")


def test_answer_to_the_question_can_name_people(unready, fake_line, fake_extractor):
    """先問誰分，回答裡才寫名字 → 看原句＋回答。"""
    fake_extractor.text_results = [intent(amount="3000", description="晚餐", clarify="誰要分？")]
    unready.send("晚餐 3000 三個人分")
    asked = unready.rows("SELECT message_id FROM clarify_messages")[0][0]
    fake_extractor.text_results = [intent(amount="3000", description="晚餐", participants=["m1", "m2", "m3"])]
    out = unready.send("我、阿明、馬克", quoted=asked)
    assert "✅ #1" in out, out


@pytest.mark.parametrize("text, everyone", [
    ("其他大家分", True), ("其他平分", True), ("其餘平分", True), ("剩下的平分", True), ("大家一起分", True),
    ("大家 AA", True), ("全部人平均分攤", True), ("全部加小宇", True), ("分給大家", True), ("每個人都分", True),
    ("我跟阿明馬克分，每人 1000", False), ("其餘我跟馬克分", False), ("剩下我跟馬克分", False),
    ("全部 3000 我跟阿明馬克分", False), ("大家晚安 我跟阿明馬克分", False), ("全部我付", False),
    ("其他大家一起出", True), ("其他人付", True), ("其他每人平分", True), ("剩下的錢平分", True), ("剩下 2,100 平分", True),
    ("大家分我付", True), ("大家出去玩 我跟阿明馬克分", False), ("給大家的伴手禮 我跟阿明馬克分", False),
    ("大家分享的蛋糕 我跟阿明馬克分", False), ("全部加一加 3000", False), ("剩下的分我跟馬克", False),
    ("全部分給我跟馬克", False), ("全部平均分攤給我跟馬克", False), ("全部加起來 3000", False),
])
def test_words_for_everyone(text, everyone):
    """要講「整群來分」才算；名字都寫出來、只是剛好有「每人、全部、大家」的照記。"""
    assert bool(EVERYONE.search(text)) == everyone


@pytest.mark.parametrize("text, kw", [
    ("晚餐 3000 我跟阿明馬克分，每人 1000", {"participants": ["m1", "m2", "m3"]}),
    ("晚餐 3000，酒 600 阿明出，其餘我跟馬克分", {**WINE, "rest": {"members": ["m1", "m3"]}}),
    ("晚餐全部 3000 我跟阿明馬克分", {"participants": ["m1", "m2", "m3"]}),
])
def test_names_written_with_a_word_like_everyone(unready, fake_extractor, text, kw):
    assert say(unready, fake_extractor, text, **kw).startswith("✅ #1")


OPTIONS = [("我跟阿明", ["m1", "m2"]), ("我跟帥哥馬克", ["m1", "m3"]), ("全部分", ["m1", "m2", "m3"])]


@pytest.mark.parametrize("opt, blocked", [("o1", False), ("o2", False), ("o3", True)])
def test_pressed_button_counts_as_written(unready, fake_extractor, opt, blocked):
    """名字只在按鈕上：按了就是使用者指定的；按〔全部分〕照樣擋。"""
    opts = [{"label": label, "resolved": intent(amount="3000", description="晚餐", participants=who)}
            for label, who in OPTIONS]
    fake_extractor.text_results = [{**intent(amount="3000", description="晚餐", clarify="哪兩個人分？"), "options": opts}]
    unready.send("晚餐 3000 兩個人分")
    [(tok,)] = unready.rows("SELECT choice_id FROM pending_choices WHERE state='open'")
    out = unready.press(f"cmd=choice&id={tok}&opt={opt}")
    assert (NOT_READY in out) == blocked and len(expenses(unready)) == (not blocked), out


def test_receipt_question_keeps_named_buttons(unready, fake_extractor):
    """引用收據的提問卡：名字寫在按鈕上的留著，〔全部分〕不出。"""
    opts = [{"label": label, "resolved": {"payer": None, "participants": who, "portions": [], "rest": None,
                                          "total_override": None}} for label, who in OPTIONS]
    card(unready, fake_extractor, "兩個人分",
         result(receipt(total="400.00"), needs_clarification=True, reason="哪兩個人？", options=opts))
    assert labels(unready, token(unready)) == ["我跟阿明", "我跟帥哥馬克", "取消"]
