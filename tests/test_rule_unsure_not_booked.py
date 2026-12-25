"""RD-09（ISS-0040）：模型連不上時，句子裡還有規則讀不懂的「誰分、誰付、還款」就先不記，回「還沒記，請再打一次」。

名單：Remus（別名 R）、阿明（別名 M）、小王（別名 王）、阿傑（別名 T），已確認。FakeExtractor 沒給結果 → 模型失敗、走規則備援。
"""

from __future__ import annotations

import dataclasses

import pytest

from app.entries.unsure import UNSURE
from app.extractor import ExtractorError
from tests.conftest import GROUP, image_at, intent, post_events, text_event

from .test_vm_add import shares
from .test_vm_inline_add_rule import T0, entries, press, ready, token  # noqa: F401


@pytest.fixture
def settings(settings, request):
    if "liff_on" in request.node.name:                 # 測試名稱含 liff_on → 有網頁表單
        settings = dataclasses.replace(settings, liff_id="1234567890-abcdEFGH", line_login_channel_id="1234567890")
    return settings


@pytest.fixture
def named(ready):
    for uid, alias in (("Uuser1", "R"), ("Uming", "M"), ("Uwang", "王"), ("Ujie", "T")):
        ready.send(f"別名 {alias}", user=uid)
    assert [r[0] for r in ready.rows("SELECT aliases FROM members WHERE registered=1 ORDER BY member_id")] \
        == ['["R"]', '["M"]', '["王"]', '["T"]']
    return ready


def nothing_left(bot) -> bool:
    return not bot.rows("SELECT 1 FROM expenses") and not bot.rows("SELECT 1 FROM pending_choices WHERE state='open'") \
        and not bot.rows("SELECT 1 FROM clarify_messages")


@pytest.mark.parametrize("text", [
    "肉骨茶 RM98 阿明不吃 其他人分", "租車 500 M 付的 阿明出兩份 其他人一人一份", "我給了 R 100 馬幣",       # ISS-0040 三句
    "R 給了我 100 馬幣", "還給阿明 100 馬幣", "轉給 @Uming 100 馬幣", "@Uming 給我 100 馬幣", "欠我 100 馬幣",     # 還款、轉帳
    "我請大家喝飲料 100 馬幣",
    "晚餐 300 M 刷卡 全部分", "晚餐 300 M刷卡 全部分", "@Uming 買的 晚餐 300 馬幣", "晚餐 300 剩下我出 全部分",   # 誰付
    "@Uming 兩份 晚餐 500", "晚餐 500 我兩份 小孩一份 全部分", "晚餐 500 小孩不吃 全部分", "啤酒 60 馬幣 沒喝的不用",  # 份數、誰不分
    "飲料 60 馬幣 只有我喝", "晚餐 300 馬幣 三七分", "晚餐 300 馬幣 他們兩個分", "晚餐 400 他們兩個 分",           # 哪幾個人、比例
    "晚餐 每人 100 全部分", "門票 RM30 一人", "晚餐 RM400 各付各的", "晚餐 300 全部分 王 沒來",                 # 每人多少、一個字的別名
    "阿明生日蛋糕 300 全部分",                    # 人名在品名裡：跟「阿明刷卡」分不出來，寧可請他再打一次
    "晚餐 300 今天大家都吃得很開心也喝了很多飲料而且還點了超級多甜點跟水果盤所以比平常貴了一些些不過很值得 阿明不吃 全部分",       # 超過說明長度（40 字）也看得到
])
def test_unsure_not_recorded(named, text):
    assert named.send(text) == UNSURE
    assert nothing_left(named)


@pytest.mark.parametrize("text, who", [
    ("晚餐 120 全部分", 4), ("RM98 肉骨茶", 4), ("午餐 300 我跟阿明分", 2), ("午餐 300 我 阿明 分", 2),
    ("計程車 250 阿明付 全部分", 4), ("M 付的 租車 500 全部分", 4), ("M 幫忙付的 租車 500 全部分", 4),
    ("晚餐 300 除了阿明", 3), ("晚餐 300 除了阿明 其他人分", 3), ("晚餐 300 除了阿明以外 平分", 3),
    ("我跟阿明分 其他人不用 晚餐 300", 2), ("只有 我跟阿明分 晚餐 300", 2), ("4人分 晚餐 300", 4),
    ("晚餐 400 我跟其他人 分", 4), ("大家平分喔 晚餐 300 馬幣", 4), ("晚餐 300 @Uming @Uwang 分", 2),
    ("晚餐 300 @Uming 分", 1), ("@Uming 付 晚餐 300 全部分", 4), ("晚餐 300 我跟 @Uming 分", 2),
    ("晚餐 300 我 跟阿明分", 2), ("晚餐 300 我 跟阿明 分", 2), ("晚餐 300 阿明跟小王分", 2), ("晚餐 300 阿明 跟小王分", 2),
    ("昨天 晚餐 US$30 全部分", 4),
    # 一般品名
    ("伴手禮給媽媽 300 馬幣", 4), ("四人套票 400 全部分", 4), ("一人鍋 300 全部分", 4), ("不二家 90 馬幣", 4),
    ("不鏽鋼杯 90 全部分", 4), ("出租車 45 全部分", 4), ("請客 300 全部分", 4), ("薯條兩份 20 馬幣", 4),
    ("吉他 3000 全部分", 4), ("其他費用 50 全部分", 4), ("會員積分 300 馬幣", 4), ("來不及吃的便當 50 全部分", 4),
    ("付給司機 100 全部分", 4), ("給了司機小費 20 全部分", 4), ("匯給民宿 3000 全部分", 4), ("轉帳手續費 15 馬幣", 4),
    ("退還我們的押金 50 全部分", 4), ("我買了晚餐 120 全部分", 4),
    # 別名剛好是品名裡的一個字
    ("Grab RM15 全部分", 4), ("KTV 480 全部分", 4), ("T恤 200 全部分", 4), ("M號外套 200 全部分", 4), ("王品牛排 3000 全部分", 4),
])
def test_plain_sentence_still_recorded(named, text, who):
    named.send(text)
    assert len(entries(named)) == 1 and len(shares(named)) == who


@pytest.mark.parametrize("text", [
    # 開頭是「跟」、沒寫跟誰一起：可能漏了「我」
    "晚餐 300 跟阿明分", "晚餐 300 和阿明平分", "跟M分 晚餐 300", "晚餐 300 跟 @Uming 分", "阿明付 晚餐 300 跟小王分",
    "晚餐 300 跟阿明 分", "晚餐 300 跟 阿明 分", "晚餐 300 與阿明 小王 分", "晚餐 300 我 跟 阿明 分",
    # 零散的 @：分不出是「只有他」還是「不含他」
    "晚餐 300 不含 @Uming", "晚餐 300 @Uming 除外", "晚餐 300 排除 @Uming", "晚餐 300 少 @Uming", "晚餐 300 沒有 @Uming",
    "晚餐 300 除了 @Uming", "晚餐 300 除了@Uming", "晚餐 300 除了 @Uming 以外 平分",     # 規則讀不懂「除了＋@」（寫名字才行）
    "晚餐 300 @Uming 跟我", "晚餐 300 @Uming 吃素另外算", "晚餐 300 @Uming @Uwang", "幫 @Uming 買藥 50 馬幣",
    # 只寫人數、請客
    "午餐 3人 RM90", "午餐 3人 RM90 全部分", "午餐 3 個人 RM90 全部分", "午餐 兩位 RM90", "午餐 4人 RM90",
    "買水 RM10 請大家", "買水 RM10 請大家 全部分", "買水 RM10 請我們喝", "請客 RM10", "我請客 晚餐 300 全部分",
])
def test_half_read_split_not_recorded(named, text):
    """第 1 輪審查：規則讀到一半的分法（改動前會記成一個人全出，或全部分）。"""
    assert named.send(text) == UNSURE
    assert nothing_left(named)


@pytest.mark.parametrize("text, who", [
    ("早餐 RM12 全部分", 4), ("咖啡 3 杯 RM30 全部分", 4), ("雙人房 RM300 全部分", 4), ("三人行餐廳 300 全部分", 4),
    ("4人份火鍋 300 全部分", 4), ("晚餐 300 3人分 我付", None), ("加油 RM80 大家分", 4), ("停車費 RM5 我付 全部分", 4),
    ("民宿 2 晚 RM600 全員平分", 4), ("和牛 500 全部分", 4), ("跟團費 500 全部分", 4), ("和風沙拉 RM20 我跟阿明分", 2),
    ("水果 RM25 阿明付 阿傑 小王分", 2), ("過路費 RM10", 4), ("門票 4 張 RM120 全部分", 4), ("超市 RM56.8 小王付了 全部分", 4),
    ("昨天 宵夜 RM40 我和阿傑平分", 2), ("榴槤 RM100 除了小王 平分", 3), ("請大家平分 晚餐 300 馬幣", 4), ("申請簽證費 RM50", 4),
    ("按摩 RM200 Remus 阿明 阿傑 分", 3), ("洗衣 RM15 我分", 1), ("SIM卡 RM30 各位平分", 4), ("單位租金 RM500 全部分", 4),
])
def test_more_plain_sentences(named, text, who):
    out = named.send(text)
    assert out != UNSURE
    if who is not None:
        assert len(shares(named)) == who, out


def test_parser_result_for_model_unchanged():
    """模型路徑用的欄位照舊：只多一個旗標。"""
    from datetime import date

    from app.text_parser import parse_entry
    p = parse_entry("晚餐 300 跟阿明分", ["阿明"], date(2026, 12, 24))
    assert (p.split.kind, [w.value for w in p.split.people], p.description, p.error) == ("list", ["阿明"], "晚餐", None)
    assert p.starts_with_connector
    assert not parse_entry("晚餐 300 我跟阿明分", ["阿明"], date(2026, 12, 24)).starts_with_connector


def test_redelivery_and_no_extractor(named, fake_line):
    assert named.send("我給了 R 100 馬幣", eid="again") == UNSURE
    n = len(fake_line.replies)
    named.send("我給了 R 100 馬幣", eid="again")
    assert len(fake_line.replies) == n and nothing_left(named)
    named.client.app_state.worker.extractor = None                    # 沒設模型：同一條路
    assert named.send("我給了 R 100 馬幣") == UNSURE and nothing_left(named)


def test_model_answer_not_affected(named, fake_extractor):
    fake_extractor.text_results.append(intent(amount="98", description="肉骨茶", exclude=["m2"]))
    named.send("肉骨茶 RM98 阿明不吃 其他人分")
    assert set(shares(named)) == {"Remus", "小王", "阿傑"}


def test_new_name_card_not_shown_when_unsure(named):
    """還有讀不懂的分法 → 不先問「奶奶」要不要加入（加好了也記不對）。"""
    assert named.send("晚餐 400 奶奶付 阿明不吃") == UNSURE and token(named) is None and nothing_left(named)


def test_button_choice_still_recorded(ready):
    """按過卡片上的按鈕：重跑時不再擋。「奶奶生日」在加入之後變成名單上的人名，照樣記。"""
    ready.send("奶奶生日 晚餐 400 奶奶付")
    press(ready, "all")
    assert len(entries(ready)) == 1 and entries(ready)[0]["description"] == "奶奶生日 晚餐"


def test_not_name_button_still_recorded(ready):
    ready.send("晚餐 400 奶奶 分")
    press(ready, "not")
    assert len(shares(ready)) == 4 and entries(ready)[0]["description"] == "晚餐 奶奶"


def test_web_form_liff_on_not_affected(ready):
    post_events(ready.client, [text_event("F1", "📝 記帳：阿明不吃 其他人分 98 MYR｜付：Remus｜分：全部｜日期：2023-11-15")])
    ready.drain()
    assert len(shares(ready)) == 4


def test_receipt_photo_never_uses_rules(named, fake_extractor):
    """引用收據：模型失敗本來就不記帳，不會退回規則。"""
    post_events(named.client, [image_at("img1", T0)])
    named.drain()
    fake_extractor.results.append(ExtractorError("timeout", "x"))
    named.send("阿明不吃 其他人分", quoted="img1")
    assert not named.rows("SELECT 1 FROM expenses WHERE group_id=?", (GROUP,))


def test_quoted_entry_card_then_rules(named):
    """@ 引用記帳卡打新的一句、模型失敗 → 退回一般路由的規則備援，一樣不亂記。"""
    named.send("晚餐 120 全部分")
    sent = named.rows("SELECT message_id FROM bot_messages LIMIT 1")
    assert named.send("宵夜 98 馬幣 阿明不吃", quoted=sent[0][0]) == UNSURE
    assert len(entries(named)) == 1


@pytest.mark.parametrize("text", ["Roti canai RM12 全部分", "Milo RM8 全部分", "Teh tarik RM6 全部分"])
def test_alias_letter_at_start_of_word_recorded(named, text):
    """別名 R、M、T 不能中到馬來西亞品名開頭的字母。"""
    named.send(text)
    assert len(named.rows("SELECT 1 FROM expenses")) == 1


def test_connector_alone_at_start_not_recorded(named):
    assert named.send("跟 阿明分 晚餐 300") == UNSURE
    assert nothing_left(named)
