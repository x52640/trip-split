"""MP-03 多人一起付、模型卻反問「一筆帳只能有一位付款人，要記成誰付的？」：
加得起來 → 直接出預覽卡；不然照問，但不給「整筆算某一人付」的按鈕，改給〔📝 用網頁填〕（帶入看得懂的部分）。
模型輸出照 2026-12-22 真模型存下的樣子（docs/tasks/MP-03）。"""

from __future__ import annotations

import dataclasses
import json
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest

from app import card_samples, intent as intent_mod, liff
from app.text_parser import read_payments

from .conftest import ADMIN, GROUP, intent
from .test_choices_flex import choice_buttons, expenses, tap
from .test_flex import buttons, texts
from .test_liff_multi_payer import PAGE
from .test_split_preview import JS, base, edit, js, needs_node

LIFF_ID = "2001234567-AbCdEfGh"
DINNER = "晚餐3000 我付2000 阿明付1000"
TAXI = "計程車600 阿明付400 我付200 我跟阿明小王分"
MISMATCH = "住宿 12000 阿明付 8000 小王付 3000"
WHO = "一筆帳只能有一位付款人，這筆晚餐 3000 要記成誰付的？"
WEB = "📝 用網頁填"


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex="plain" not in request.node.name)
    return s if "liff_off" in request.node.name else dataclasses.replace(
        s, liff_id=LIFF_ID, line_login_channel_id="1234567890")


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def opt(label, amount, payer=None, participants=None, description="晚餐", **kw):
    return {"label": label, "resolved": {"intent": "expense", "amount": amount, "payer": payer,
                                         "participants": participants, "description": description, **kw}}


def ask(bot, fake_extractor, text, *options, question=WHO, user="Uuser1", items=None, extra=None, **kw):
    r = {**intent(clarify=question, **{"description": "晚餐", **kw}), "options": list(options), **(extra or {})}
    if items:
        r["items"] = items
    fake_extractor.text_results = [r]
    return bot.send(text, user=user)


def whole(total, *payers, names=("我", "阿明", "小王"), **kw):
    return [opt(f"{names[p - 1]}付 {total}", total, f"m{p}", **kw) for p in payers]


def bills(bot) -> list[tuple]:
    return [(r[0], r[1] // 100, r[2], r[3]) for r in bot.rows(
        "SELECT e.description, e.amount_minor, e.payer_member_id, (SELECT group_concat(member_id) FROM "
        "(SELECT member_id FROM expense_shares s WHERE s.expense_id=e.expense_id ORDER BY member_id)) "
        "FROM expenses e ORDER BY e.seq_no")]


def confirm(bot, fake_line) -> list[tuple]:
    """預覽卡：還沒寫帳；按〔全部記下〕才寫。"""
    assert expenses(bot) == []
    btns = choice_buttons(fake_line)
    label = next(b for b in btns if b.startswith("全部記下"))
    assert list(btns) == [label, "取消"]
    tap(bot, btns[label])
    return bills(bot)


def web(fake_line) -> dict:
    """最後一張卡：按鈕文字，與〔📝 用網頁填〕帶的參數。"""
    acts = [b["action"] for b in buttons(fake_line.replies[-1]["messages"][0])]
    uri = next((a["uri"] for a in acts if a["type"] == "uri"), None)
    q = {k: v[0] for k, v in parse_qs(urlsplit(uri).query).items() if k != "t"} if uri else {}
    q.pop("on", None)
    return {"labels": [a["label"] for a in acts], "q": q, "uri": uri}


# ---- 加得起來：直接出預覽卡 ----

EVERYONE = "1,2,3,4"
DINNER_BILLS = [("晚餐", 2000, 1, EVERYONE), ("晚餐", 1000, 2, EVERYONE)]


@pytest.mark.parametrize("options", [
    whole("3000", 1, 2),                                          # 兩顆都會記錯的按鈕
    [],                                                           # 只有開放式問題
    whole("3000", 1, 2, participants=["m1", "m2", "m3", "m4"]),   # 明寫全部人＝沒寫誰分
], ids=["wrong_buttons", "open_question", "everyone"])
@pytest.mark.parametrize("top", [{"amount": "3000"}, {}, {"amount": "3000", "payer": "m1"}])
def test_dinner_goes_straight_to_preview(ready, fake_line, fake_extractor, options, top):
    out = ask(ready, fake_extractor, DINNER, *options, **top)
    assert out.startswith("🧾 一次記 2 筆（共 MYR 3,000.00）") and "誰付的" not in out
    assert confirm(ready, fake_line) == DINNER_BILLS


def test_taxi_uses_the_split_the_model_read(ready, fake_line, fake_extractor):
    options = whole("600", 2, 1, participants=["m1", "m2", "m3"], description="計程車")
    ask(ready, fake_extractor, TAXI, *options, amount="600", description="計程車")
    assert confirm(ready, fake_line) == [("計程車", 400, 2, "1,2,3"), ("計程車", 200, 1, "1,2,3")]


def test_split_only_at_top_level(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, TAXI, participants=["m1", "m2", "m3"], description="計程車")
    assert confirm(ready, fake_line)[0] == ("計程車", 400, 2, "1,2,3")


def test_link_carries_the_date(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, "昨天" + MISMATCH, description="住宿")
    assert parse_qs(urlsplit(web(fake_line)["uri"]).query)["on"] == ["2023-11-14"]


@pytest.mark.parametrize("kw", [{"exclude": ["m3"]}, {"participants": ["m1", "m2", "m4"]}])
def test_left_out_person(ready, fake_line, fake_extractor, kw):
    """「除了小王」：模型寫排除或寫剩下的人都一樣（剩下的阿傑原文沒寫到，不能因此變成「誰分？」）。"""
    ask(ready, fake_extractor, DINNER + " 除了小王", **kw)
    assert confirm(ready, fake_line) == [("晚餐", 2000, 1, "1,2,4"), ("晚餐", 1000, 2, "1,2,4")]


@pytest.mark.parametrize("text, kw", [
    ("晚餐3000我付2000阿明付1000", {}),
    ("晚餐3000元，我先付了2000元、阿明付1,000元", {}),
    ("我付2000跟阿明付1000 晚餐共3000", {}),
    ("晚餐 3000 我 付 2000 @Uming 付款 1000 全部分", {}),
    ("日本料理晚餐3000 我付2000 明仔付1000", {}),
    ("晚餐三千 我付兩千 阿明付一千", {"amount": "3000", "extra": {"amount_text": "三千"}}),
    ("晚餐3k 我付2k 阿明付1k", {"amount": "3000", "extra": {"amount_text": "3k"}}),
    ("晚餐 三千 我付兩千 阿明付一千", {"amount": "3000", "extra": {"amount_text": "三千"}}),
    (DINNER, {"description": "晚餐(兩人付)"}),
    *((f"晚餐3000 我付2000 {x}1000", {}) for x in (
        "然後阿明付", "剩下阿明付", "剩下的阿明付", "另外阿明付", "而阿明付", "後來阿明付", "還有阿明付",
        "阿明也付", "阿明再付", "阿明另外付", "阿明付現", "阿明刷卡付", "阿明用現金付")),
    ("晚餐3000 我刷卡付2000 阿明付現金1000", {}),
    ("今天晚餐共3000元 我付2000元 阿明付1000元 大家平分喔", {}),
    (DINNER + " 謝謝", {}),
])
def test_written_in_other_ways(ready, fake_line, fake_extractor, text, kw):
    ready.send("別名 明仔", user="Uming")
    ask(ready, fake_extractor, text, **kw)
    assert confirm(ready, fake_line) == DINNER_BILLS


def test_name_note_date_currency_and_three_payers(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, "昨天晚餐3000日圓 我付1000 阿明付1000 小王付1000",
        *whole("3000", 1, 2, 3, description=None), description="晚餐(我付1000)")
    assert confirm(ready, fake_line) == [("晚餐", 1000, p, EVERYONE) for p in (1, 2, 3)]
    assert {(r["currency"], r["occurred_on"]) for r in expenses(ready)} == {("JPY", "2023-11-14")}


@pytest.mark.parametrize("item, desc", [
    ("公司晚餐 晚餐很棒", "晚餐"),                       # 品名前後多了形容的字
    ("海底撈", "火鍋"),                                 # 模型換了說法，剩下的只有一個詞
    ("分享餐", "分享餐"),                               # 品名本身有「分」
    ("豪華分享餐", "分享餐"),
    ("晚餐" + "好吃" * 18 + "喔", "晚餐"),              # 39 個字：沒有被截掉，看得完
])
def test_item_name_is_not_a_split_hint(ready, fake_line, fake_extractor, item, desc):
    ask(ready, fake_extractor, item + "3000 我付2000 阿明付1000", description=desc)
    assert confirm(ready, fake_line) == [(desc, 2000, 1, EVERYONE), (desc, 1000, 2, EVERYONE)]


@pytest.mark.parametrize("names", [("晚餐", "晚餐"), ("晚餐(我付)", "晚餐(阿明付)")])
def test_model_split_one_meal_into_items(ready, fake_line, fake_extractor, names):
    """模型已經照付款人拆成兩筆、又反問：同一個品名（含付款人加註）＝同一筆消費，直接出預覽卡。"""
    ask(ready, fake_extractor, DINNER, items=[
        {"description": d, "amount": a, "payer": p, "participants": None, "exclude": []}
        for d, a, p in zip(names, ("2000", "1000"), ("m1", "m2"))])
    assert confirm(ready, fake_line) == DINNER_BILLS


def test_payers_do_not_share(ready, fake_line, fake_extractor):
    """付錢的兩個人都不分：剩下的小王、阿傑原文沒寫到，但拿掉的人都有寫 → 看得懂。"""
    ask(ready, fake_extractor, DINNER + " 除了我跟阿明", exclude=["m1", "m2"])
    assert confirm(ready, fake_line) == [("晚餐", 2000, 1, "3,4"), ("晚餐", 1000, 2, "3,4")]


def test_payers_outside_default_list_are_added_back(ready, fake_line, fake_extractor):
    """付錢的兩個人平常不在「全部分」裡，這次模型讀到大家都有：加回來的人原文都有寫 → 看得懂。"""
    with ready.db() as conn:
        conn.execute("UPDATE members SET in_default=0 WHERE member_id IN (1, 2)")
        conn.commit()
    ask(ready, fake_extractor, DINNER + " 大家都有吃", participants=["m1", "m2", "m3", "m4"])
    assert confirm(ready, fake_line) == DINNER_BILLS


def test_ambiguous_currency_still_asked_first(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, "晚餐$3000 我付2000 阿明付1000", *whole("3000", 1, 2))
    btns = choice_buttons(fake_line)
    assert len(btns) == 3 and all(b.startswith("全部是") or b == "取消" for b in btns) and expenses(ready) == []


def test_name_from_sentence_when_model_gives_none(ready, fake_line, fake_extractor):
    for i, desc in enumerate((None, DINNER)):                    # 沒給、整句抄進來
        ask(ready, fake_extractor, DINNER, description=desc)
        btns = choice_buttons(fake_line)
        tap(ready, btns["全部記下（2 筆）"])
        assert bills(ready) == DINNER_BILLS * (i + 1)


# ---- 不確定：只給網頁 ----

def only_web(bot, fake_line, question: str, **q):
    got = web(fake_line)
    assert got["labels"] == [WEB] and got["q"] == q, got
    assert question in texts(fake_line.replies[-1]) and expenses(bot) == []
    assert bot.rows("SELECT count(*) FROM pending_choices")[0][0] == 0


def shared(*parts, label="各自分擔", **kw):
    """指定每人負擔的選項；parts＝(金額, 成員代號…)。"""
    return opt(label, "3000", "m1", portions=[{"amount": a, "members": list(ms)} for a, *ms in parts],
               **{"rest": {"members": []}, **kw})


@pytest.mark.parametrize("participants", [None, ["m1", "m2"]])
def test_paid_read_as_share_is_ignored(ready, fake_line, fake_extractor, participants):
    """「2000 和 1000 是各自負擔的嗎？」：每人負擔＝他付的，是把「付」讀成負擔 → 不看它，直接出預覽卡。"""
    ask(ready, fake_extractor, DINNER, shared(("2000", "m1"), ("1000", "m2"), participants=participants),
        *whole("3000", 1, 2), question="2000 和 1000 是各自負擔的金額嗎？", amount="3000")
    assert confirm(ready, fake_line) == DINNER_BILLS


@pytest.mark.parametrize("option", [
    shared(("1000", "m1"), ("2000", "m2")),                       # 金額跟他付的不同
    shared(("2000", "m1"), rest={"members": ["m2"]}),             # 只有一個人寫了金額
    shared(("2000", "m1", "m3"), ("1000", "m2")),                 # 一份金額好幾個人分
    shared(("500", "m1"), ("2000", "m1"), ("1000", "m2")),        # 同一個人寫了兩份
    shared(("2000", "m1"), ("1000", "m2"), rest={"members": ["m1", "m2"], "weights": [{"member": "m1", "weight": 2}]}),
])
def test_other_special_split_still_asks(ready, fake_line, fake_extractor, option):
    """真的是另一種分法 → 不直接記；付款人仍是一個人付整筆，所以選項全拿掉、只給網頁。"""
    ask(ready, fake_extractor, DINNER, *whole("3000", 1, 2), option, amount="3000")
    only_web(ready, fake_line, "這筆 3,000 要怎麼分？", p="1-2000_2-1000", c="MYR", a="3000", d="晚餐")


@pytest.mark.parametrize("options", [
    whole("12000", 2, 3, description="住宿"), [],
    [opt("總額是 11000", "11000", None, description="住宿"), opt("總額 12000", "12000", None, description="住宿")],
], ids=["wrong_buttons", "open_question", "sender_pays_all"])
def test_mismatch_says_what_is_wrong(ready, fake_line, fake_extractor, options):
    ask(ready, fake_extractor, MISMATCH, *options, description="住宿", amount="12000")
    only_web(ready, fake_line, "付的加起來 11,000，跟總額 12,000 對不上，要改哪個？",
             p="2-8000_3-3000", c="MYR", a="12000", d="住宿")


SPLIT_Q = "這筆 3,000 要怎麼分？"


@pytest.mark.parametrize("text, options, kw, question, s", [
    (TAXI, whole("600", 1, 2, description="計程車"), {"description": "計程車"}, "這筆 600 要怎麼分？", "0"),   # 模型沒讀到誰分
    (TAXI, [*whole("600", 1, participants=["m1", "m2", "m3"], description="計程車"),
            *whole("600", 2, participants=["m1", "m2"], description="計程車")],
     {"description": "計程車"}, "這筆 600 要怎麼分？", "0"),                                                  # 選項不一致
    (TAXI, whole("600", 1, 2, participants=["m1", "m2"], description="計程車"), {"description": "計程車"},
     "這筆 600 要怎麼分？", "0"),                                                                           # 跟原文不同
    (DINNER, whole("3000", 1, 2, participants=["m1", "m2"]), {}, SPLIT_Q, "0"),                             # 模型自己猜兩人分
    (DINNER + " 小王沒吃", [], {}, SPLIT_Q, "0"),                                                           # 看不懂的字
    (DINNER + " 全部分 小王沒吃", [], {}, SPLIT_Q, "0"),
    (DINNER + " 小華也有吃", [], {}, SPLIT_Q, "0"),
    (DINNER + " 小王不用付", [], {}, SPLIT_Q, "0"),
    (DINNER + " 是小王付", [], {}, SPLIT_Q, "0"),
    ("晚餐還沒算完3000 我付2000 阿明付1000", [], {}, SPLIT_Q, "0"),                                          # 黏著品名的字
    ("晚餐小王3000 我付2000 阿明付1000", [], {}, SPLIT_Q, "0"),
    ("晚餐" + "好吃" * 20 + "3000 我付2000 阿明付1000 小王沒吃", [], {}, SPLIT_Q, "0"),
    (DINNER + " 備註" + "很好吃" * 15 + "小王沒吃", [], {}, SPLIT_Q, "0"),                                   # 太長看不完
    (DINNER + " @Ujie", [], {}, SPLIT_Q, "0"),                                                              # @ 到的人
    (DINNER + " @Ujie", [], {"participants": ["m1", "m2"]}, SPLIT_Q, "0"),
    (DINNER + " 有人沒吃", [], {"participants": ["m1", "m2", "m3"]}, SPLIT_Q, "0"),                         # 拿掉的阿傑原文沒寫到
    (DINNER + " @Ustranger 沒吃", [], {"exclude": ["m3"]}, SPLIT_Q, "0"),                                   # @ 了沒登記的人，模型當成小王
    (DINNER + " 除了我阿明小王阿傑", [], {"exclude": ["m1", "m2", "m3", "m4"]}, SPLIT_Q, "0"),              # 一個人都不剩
    (DINNER, [], {"extra": {"rest": {"members": ["m1", "m2"], "weights": [{"member": "m1", "weight": 2}]}}}, SPLIT_Q, None),
    (DINNER, [], {"items": [{"description": d, "amount": a, "payer": p, "participants": None, "exclude": []}
                            for d, a, p in (("晚餐", "2000", "m1"), ("酒", "1000", "m2"))]}, SPLIT_Q, None),
    ("晚餐 我付2000 阿明付1000", whole("3000", 1, 2), {}, SPLIT_Q, None),                                    # 沒寫總額
])
def test_unsure_split_goes_to_web(ready, fake_line, fake_extractor, text, options, kw, question, s):
    ask(ready, fake_extractor, text, *options, **kw)
    got = web(fake_line)
    assert got["labels"] == [WEB] and got["q"].get("s") == s and question in texts(fake_line.replies[-1])
    assert expenses(ready) == []


@pytest.mark.parametrize("text, p, a", [
    ("晚餐3000 我付2000 我付500 阿明付500", "1_2", "3000"),                   # 同一人兩次：只帶人
    ("晚餐3000 我付2000 阿明付1000 路人付500", "1_2", None),                 # 有人對不到
    ("晚餐3000 服務費300 我付2300 阿明付1000", "1-2300_2-1000", None),        # 總額看不準
    ("晚餐三千 服務費300 我付2000 阿明付1000", "1-2000_2-1000", None),
    ("晚餐3000 M300 我付2000 阿明付1000", "1-2000_2-1000", None),
])
def test_unclear_amounts(ready, fake_line, fake_extractor, text, p, a):
    ask(ready, fake_extractor, text, *whole("3000", 1, 2), amount="3000", extra={"amount_text": "三千"})
    got = web(fake_line)
    assert got["labels"] == [WEB] and (got["q"]["p"], got["q"].get("a")) == (p, a)
    assert "總額多少、每個人各付了多少？" in texts(fake_line.replies[-1])


def test_total_in_chinese_the_model_did_not_copy(ready, fake_line, fake_extractor):
    """有寫總額「三千」、模型沒抄原文寫法：不能把各人付的加總 2900 當成總額帶進網頁。"""
    ask(ready, fake_extractor, "晚餐三千 我付2000 阿明付900", *whole("3000", 1, 2), amount="3000")
    only_web(ready, fake_line, "總額多少、每個人各付了多少？", p="1-2000_2-900", c="MYR", d="晚餐")


@pytest.mark.parametrize("text", ["3000 我付2000 阿明付1000 小王沒吃", "晚餐 好吃 3000 我付2000 阿明付1000"])
def test_leftover_words_are_not_the_name(ready, fake_line, fake_extractor, text):
    """模型沒給品名：剩下的字不只是一個品名 → 不當品名，更不能因此當成全部分。"""
    ask(ready, fake_extractor, text, description=None)
    only_web(ready, fake_line, SPLIT_Q, p="1-2000_2-1000", s="0", c="MYR", a="3000")


@pytest.mark.parametrize("text, desc", [
    (DINNER + " 小王沒吃", "晚餐 小王沒吃"),
    (DINNER + " 小王沒吃", "晚餐(小王沒吃)"),
    (DINNER + " 小王没吃", "晚餐 小王没吃"),
    ("晚餐小王沒吃3000 我付2000 阿明付1000", "晚餐小王沒吃"),
    ("小王沒吃晚餐好吃3000 我付2000 阿明付1000", "小王沒吃晚餐"),        # 品名外還有別的字
    ("3000 我付2000 阿明付1000 小王沒吃", "小王沒吃"),
    (DINNER + " 有人不吃", "晚餐 有人不吃"),                             # 沒寫是誰
    (DINNER + " 壽星除外", "晚餐 壽星除外"),
    (DINNER + " 不二沒吃", "晚餐 不二沒吃"),
    (DINNER + " 小王請客", "晚餐 小王請客"),                             # 名字＋分攤的字
    (DINNER + " XiaoWang請客", "晚餐 XiaoWang請客"),                     # 英文名字不分大小寫
    (DINNER + " 小王 出一半", "晚餐 小王 出一半"),                       # 分成兩個詞
])
def test_who_shares_written_into_the_name_still_asks(ready, fake_line, fake_extractor, text, desc):
    """模型把「小王沒吃」寫進品名、又沒標出要排除誰 → 問怎麼分，不能默默把小王算進去（MP-05）。"""
    ready.send("別名 不二", user="Uwang")
    ready.send("別名 XiaoWang", user="Uwang")
    ask(ready, fake_extractor, text, *whole("3000", 1, 2, description=desc), description=desc)
    got = web(fake_line)
    assert got["labels"] == [WEB] and got["q"]["s"] == "0" and SPLIT_Q in texts(fake_line.replies[-1])
    assert expenses(ready) == []


def test_who_shares_in_the_name_and_read_by_the_model(ready, fake_line, fake_extractor):
    """品名裡有「小王沒吃」，模型也讀出是哪三個人分 → 照模型的分法出預覽卡，不多問。"""
    desc = "晚餐 小王沒吃"
    ask(ready, fake_extractor, DINNER + " 小王沒吃",
        *whole("3000", 1, 2, description=desc, participants=["m1", "m2", "m4"]), description=desc)
    assert confirm(ready, fake_line) == [(desc, 2000, 1, "1,2,4"), (desc, 1000, 2, "1,2,4")]


@pytest.mark.parametrize("desc", ["阿明生日晚餐", "不二生日晚餐"])
def test_member_name_in_the_item_name_is_fine(ready, fake_line, fake_extractor, desc):
    """名字本身的「不」不算（長的名字先比，不會只認到「二」）。"""
    for alias in ("二", "不二"):
        ready.send("別名 " + alias, user="Uwang")
    ask(ready, fake_extractor, desc + "3000 我付2000 阿明付1000", description=desc)
    assert confirm(ready, fake_line) == [(desc, 2000, 1, EVERYONE), (desc, 1000, 2, EVERYONE)]


def test_undecided_currency_leaves_amounts_blank(ready, fake_line, fake_extractor):
    """「$」不知道是哪個幣別：網頁會預設群組幣別，所以金額不帶。"""
    ask(ready, fake_extractor, "住宿 $12000 阿明付 8000 小王付 3000", description="住宿")
    assert web(fake_line)["q"] == {"p": "2_3", "d": "住宿"}
    ask(ready, fake_extractor, "晚餐 MXN 3000 我付2000 阿明付1000", *whole("3000", 1, 2), extra={"currency": "MXN"})
    assert {k: v for k, v in web(fake_line)["q"].items() if k != "s"} == {"p": "1_2", "d": "晚餐"}   # 不支援的幣別也是


def test_known_split_is_carried_when_amounts_mismatch(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, "計程車600 阿明付400 我付100 我跟阿明小王分", participants=["m1", "m2", "m3"],
        description="計程車")
    assert web(fake_line)["q"]["s"] == "1-2-3"
    ask(ready, fake_extractor, "晚餐3000 我付2000 阿明付900 除了小王", exclude=["m3"])
    assert web(fake_line)["q"]["s"] == "1-2-4"


def test_two_good_options_stay_with_web_button(ready, fake_line, fake_extractor):
    """不是整筆算一個人付的選項照留、照模型的問題問；〔📝 用網頁填〕排在取消前面。"""
    q = "阿明付的 8000 和小王付的 3000 只記哪一筆？"
    ask(ready, fake_extractor, MISMATCH, *whole("12000", 2, description="住宿"),
        opt("阿明的 8000", "8000", "m2", description="住宿"), opt("小王的 3000", "3000", "m3", description="住宿"),
        question=q, description="住宿")
    assert web(fake_line)["labels"] == ["阿明的 8000", "小王的 3000", WEB, "取消"]
    assert q in texts(fake_line.replies[-1])
    acts = {b["action"]["label"]: b["action"].get("data") for b in buttons(fake_line.replies[-1]["messages"][0])}
    tap(ready, acts["阿明的 8000"])
    assert bills(ready) == [("住宿", 8000, 2, EVERYONE)]


def test_one_good_option_left_only_web(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, MISMATCH, *whole("12000", 2, 3, description="住宿"),
        opt("阿明的 8000", "8000", "m2", description="住宿"), description="住宿")
    assert web(fake_line)["labels"] == [WEB] and WHO not in texts(fake_line.replies[-1])


def test_whole_amount_to_someone_not_paying(ready, fake_line, fake_extractor):
    """原文沒寫阿傑付：總額、加總整筆算他付的都拿掉；別的金額不判斷。"""
    ask(ready, fake_extractor, MISMATCH, *(opt(f"阿傑 {a}", a, "m4") for a in ("12000", "11000", "500")),
        opt("阿明的 8000", "8000", "m2"), description="住宿")
    assert web(fake_line)["labels"] == ["阿傑 500", "阿明的 8000", WEB, "取消"]


def test_option_without_payer_is_sender(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, "晚餐3000 我付2000 阿明付900", opt("我 2500", "2500"), opt("我的 2000", "2000"),
        opt("阿明的 900", "900", "m2"))
    assert web(fake_line)["labels"] == ["我的 2000", "阿明的 900", WEB, "取消"]


@pytest.mark.parametrize("amount, payers", [(None, ("m2", "m3")), ("12000", ("阿明", "小王"))],
                         ids=["no_amount", "bad_payer"])
def test_incomplete_options_are_kept_but_never_booked(ready, fake_line, fake_extractor, amount, payers):
    """選項沒寫金額、付款人代號不合法：看不出會記錯誰 → 照留；按了再問，不會直接記。"""
    ask(ready, fake_extractor, MISMATCH, opt("記阿明的", amount, payers[0]), opt("記小王的", amount, payers[1]),
        description="住宿")
    assert web(fake_line)["labels"] == ["記阿明的", "記小王的", WEB, "取消"]
    acts = {b["action"]["label"]: b["action"].get("data") for b in buttons(fake_line.replies[-1]["messages"][0])}
    n = len(fake_line.replies)
    tap(ready, acts["記阿明的"])
    assert len(fake_line.replies) == n + 1 and "❓" in fake_line.texts()[-1] and expenses(ready) == []


def test_mentioned_people(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, DINNER + " @Ujie", participants=["m1", "m2", "m4"])          # 模型讀到 @ 的人
    assert confirm(ready, fake_line)[0] == ("晚餐", 2000, 1, "1,2,4")
    with ready.db() as conn:
        conn.execute("UPDATE members SET in_default=0 WHERE member_id=4")
        conn.commit()
    ask(ready, fake_extractor, DINNER + " 全部分 @Ujie")                                    # 全部分不含他，卻 @ 了他
    assert web(fake_line)["q"]["s"] == "0"


@pytest.mark.parametrize("text", ["晚餐3000 我付2000 小王付1000 阿明付500",
                                  "晚餐3000 我付1500 阿明付500 小王付1000"])      # 停用的人夾在中間：後面的小王不能漏
def test_inactive_among_payers(ready, fake_line, fake_extractor, text):
    ready.send("成員停用 阿明", user=ADMIN)
    ask(ready, fake_extractor, text, *whole("3000", 1, 3))
    assert web(fake_line)["q"]["p"] == "1_3" and expenses(ready) == []


def test_two_dates(ready, fake_line, fake_extractor):
    out = ask(ready, fake_extractor, TAXI + " 昨天 前天", participants=["m1", "m2", "m3"], description="計程車")
    assert "全部記下" not in out and expenses(ready) == [], out


def test_plain_text_mode_has_link(ready, fake_line, fake_extractor):
    out = ask(ready, fake_extractor, MISMATCH, description="住宿")
    line = out.splitlines()[-1]
    assert line.startswith(f"{WEB}：https://liff.line.me/") and "&p=2-8000_3-3000&" in line
    quick = fake_line.replies[-1]["messages"][-1]["quickReply"]["items"]
    assert [i["action"]["type"] for i in quick] == ["uri"] and quick[0]["action"]["uri"] in line


def test_plain_text_mode_with_options(ready, fake_line, fake_extractor):
    out = ask(ready, fake_extractor, MISMATCH, opt("阿明的 8000", "8000", "m2"), opt("小王的 3000", "3000", "m3"))
    assert f"{WEB}：https://liff.line.me/" in out and "・阿明的 8000" in out
    assert out.splitlines()[-1] == intent_mod.ASK_CARD_HINT
    quick = [i["action"]["type"] for i in fake_line.replies[-1]["messages"][-1]["quickReply"]["items"]]
    assert quick == ["postback", "postback", "postback", "uri"]


def test_liff_off_shows_example(ready, fake_line, fake_extractor):
    out = ask(ready, fake_extractor, MISMATCH, *whole("12000", 2, 3), description="住宿")
    assert out.startswith("❓ 付的加起來 11,000，跟總額 12,000 對不上，要改哪個？請一位付款人記一筆，例：住宿 8000 阿明付")
    assert "http" not in out and fake_line.replies[-1]["messages"][0]["type"] == "text"
    ask(ready, fake_extractor, DINNER, *whole("3000", 1, 2))                  # 加得起來的不需要網頁
    assert confirm(ready, fake_line) == DINNER_BILLS


def test_can_still_answer_by_reply(ready, fake_line, fake_extractor):
    """長按這張卡回覆打字也能回答；原句＋回答合起來再看一次。"""
    ask(ready, fake_extractor, MISMATCH, description="住宿")
    rows = ready.rows("SELECT payload FROM clarify_messages")
    assert len(rows) == 1 and json.loads(rows[0][0])["text"] == MISMATCH


# ---- 照原本的反問（不啟動） ----

@pytest.mark.parametrize("text", [
    "晚餐3000 我付 還是阿明付",                         # 一般反問：一位付款人
    "晚餐3000 我付2000 阿明出1000",                     # 出＝負擔
    "晚餐3000 我付2000 阿明 1000",                      # 沒寫付
    "晚餐3000 我付2000 路人付1000",                     # 名單上沒有
    "晚餐3000 我付2000 我付1000",                       # 同一個人
    "晚餐3000 我先付 我付2000 阿明付1000",              # 整筆我先付，後面是各自負擔
    "晚餐3000 我付，阿明付1000 小王付2000",
    "晚餐3000 幫我付2000 阿明付1000",
    "晚餐3000 阿明刷卡 我付2000 小王付1000",            # 整筆先墊、但不是用「付」寫
    "晚餐3000 我買單 我付2000 阿明付1000",
    "晚餐3000 小王先墊 我付2000 阿明付1000",
    "晚餐3000 我先出 我付2000 阿明付1000",
    "晚餐3000 刷我的卡 我付2000 阿明付1000",
    "晚餐3000 我付70% 阿明付30%",
    "晚餐 我付3000 阿明付1000給我",
    "晚餐3000 我跟阿明付2000 小王付1000",
    "租車 6000 阿明跟小王各付一半",
])
def test_other_questions_unchanged(ready, fake_line, fake_extractor, text):
    ask(ready, fake_extractor, text, *whole("3000", 1, 2), amount="3000")
    assert list(choice_buttons(fake_line)) == ["我付 3000", "阿明付 3000", "取消"]
    assert WHO in texts(fake_line.replies[-1])
    tap(ready, choice_buttons(fake_line)["阿明付 3000"])
    assert [b[:3] for b in bills(ready)] in ([("晚餐", 3000, 2)], [])


@pytest.mark.parametrize("text, payer, kept", [
    ("住宿 阿明刷卡12000 我付4000 小王付4000", "m2", True),
    ("住宿12000 阿明訂的 我付4000 小王付4000", "m2", True),
    ("住宿12000 我訂的 阿明付4000 小王付4000", None, True),       # 沒寫付款人＝傳訊的人
    ("住宿12000 阿明付4000 小王付4000", None, False),             # 句子裡沒有「我」
    ("住宿12000 阿明付4000 小王付4000", "m4", False),             # 句子裡沒有阿傑
    ("住宿12000 阿明付8000 小王付3000", "m2", False),             # 寫了他付多少
])
def test_someone_else_advanced_the_whole(ready, fake_line, fake_extractor, text, payer, kept):
    """整筆是另一個人先墊、動詞不是「付」：每個選項都是他付 → 模型讀對了，選項照留。"""
    ask(ready, fake_extractor, text, opt("各自負擔", "12000", payer, ["m1", "m3"]), opt("全部分", "12000", payer),
        amount="12000", description="住宿")
    assert web(fake_line)["labels"] == (["各自負擔", "全部分", "取消"] if kept else [WEB])


def test_options_with_different_payers_are_still_wrong(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, "住宿12000 阿明阿傑訂的 我付8000 小王付3000", opt("阿明付", "12000", "m2"),
        opt("阿傑付", "12000", "m4"), description="住宿")
    assert web(fake_line)["labels"] == [WEB]


def test_inactive_payer_not_counted(ready, fake_line, fake_extractor):
    ready.send("成員停用 阿明", user=ADMIN)
    ask(ready, fake_extractor, DINNER, *whole("3000", 1, 3))
    assert list(choice_buttons(fake_line)) == ["我付 3000", "小王付 3000", "取消"]


def test_only_when_model_asks(ready, fake_extractor):
    """模型沒反問 → 照模型的意思記，不看原文有沒有兩個人付。"""
    fake_extractor.text_results = [intent(amount="3000", payer="m1", description="晚餐")]
    assert "#1" in ready.send(DINNER) and bills(ready) == [("晚餐", 3000, 1, EVERYONE)]


def test_mixed_currency_and_unregistered(ready, fake_extractor):
    assert "兩種幣別" in ask(ready, fake_extractor, "晚餐3000日圓 我付2000台幣 阿明付1000", *whole("3000", 1, 2))
    out = ask(ready, fake_extractor, DINNER, *whole("3000", 1, 2), user="Ustranger")
    assert "liff" not in out and "一次記" not in out and expenses(ready) == []


@pytest.mark.parametrize("text, found, clear, whole_", [
    ("小阿明付400 我付200", [("me", "200")], False, False),
    ("晚餐我付2000", [("me", "2000")], True, False),
    ("午餐我付2000", [], False, False),                           # 品名對不上：不猜
    ("我付一半 阿明付1500", [("name", "1500")], True, True),
    ("我付2個人", [], True, True),
    ("我還有阿明付2000", [], False, False),
    ("我刷卡 2000 阿明付1000", [("name", "1000")], True, False),   # 刷卡後面有數字：不是整筆先墊
    ("阿明結帳了，我付500", [("me", "500")], True, True),
    ("刷卡 我付500", [("me", "500")], True, False),                # 沒寫誰刷
    ("是我付2000", [], False, False),
    ("晚餐3000元R付RM20", [("name", "20")], True, False),
    ("我 阿明付2000", [], False, False),
    ("我付2,000.50", [("me", "2000.50")], True, False),
    ("我付2kg", [], True, True),
    ("晚餐3000R付2000", [], False, False),                        # 英數名字要整個詞
    ("晚餐3000 幫 我付2000", [], False, False),
    ("晚餐 小明仔付2000", [("name", "2000")], True, False),       # 名字長的先比
    ("我付2000付1000", [("me", "2000")], False, False),           # 第二個「付」緊接著、沒寫是誰
    ("跟我付2000", [], False, False),                             # 句首的「跟」：不是我自己付
    ("阿明付30% 我付2000 明仔付1000", [("me", "2000"), ("name", "1000")], False, False),   # 看不懂的在最前面：後面照讀
])
def test_read_payments(text, found, clear, whole_):
    p = read_payments(text, ["明仔", "阿明", "小明仔", "r"], "晚餐")
    assert ([(x.who.kind, str(x.amount)) for x in p.found], p.clear, p.whole) == (found, clear, whole_)


# ---- 連結 ----

def link(settings, **kw):
    a = {"amount": "3000", "currency": "TWD", "payers": [(1, "2000"), (2, "1000")], "splitters": None,
         "occurred_on": "2026-12-22", "description": "晚餐", **kw}
    return liff.prefill_url(settings, GROUP, **a)


def test_link_fits_line_limit(settings):
    q = parse_qs(urlsplit(link(settings, description="晚｜餐：" + "滿" * 60)).query)
    assert q["d"] == ["晚 餐 " + "滿" * 36]
    many = [(10 ** 8 + i, "99999999.99") for i in range(12)]
    url = link(dataclasses.replace(settings, liff_id=LIFF_ID * 10), payers=many, splitters=[m for m, _ in many], description="滿" * 40)
    assert len(url) <= liff.URI_MAX
    q = parse_qs(urlsplit(url).query)
    assert len(q["p"][0].split("_")) == 12 and "a" in q and "d" not in q
    huge = link(settings, payers=[(10 ** 8 + i, "99999999.99") for i in range(60)])
    assert "&p=" not in huge and "&a=" not in huge                    # 付款人放不下 → 總額也不帶


def test_link_uses_all_of_line_limit(settings):
    """LINE 按鈕連結最多 1000 個字：剛好 1000 要帶得完整，1001 就少帶最後一項。"""
    pad = 1000 - len(link(settings, payers=[(1, "1")]))
    exact, over = (link(settings, payers=[(1, "1" * (1 + pad + n))]) for n in (0, 1))
    assert len(exact) == 1000 and parse_qs(urlsplit(exact).query)["d"] == ["晚餐"]
    assert len(over) < 1000 and "&on=" in over and "&d=" not in over


def test_link_off(settings):
    assert link(dataclasses.replace(settings, liff_id="")) is None


# ---- 網頁預填 ----

GOOD = {"p": "2-2000_1-1000", "s": None, "c": "TWD", "a": "3000", "on": "2026-12-19", "d": "晚餐"}
NONE = {"pays": None, "picked": None, "currency": None, "amount": None, "date": None, "description": None}


def pre(data=None, **kw):
    return js("prefill", data or base(), {**GOOD, **kw})["ok"]


@needs_node
def test_prefill_values():
    assert pre() == {"pays": [{"id": "2", "amount": ""}, {"id": "1", "amount": "1000"}], "picked": None,
                     "currency": "TWD", "amount": "3000", "date": "2026-12-19", "description": "晚餐"}
    assert pre(data=base(edit=edit())) == NONE
    assert js("prefill", base(), dict.fromkeys(GOOD))["ok"] == NONE
    assert pre(s="1-3")["picked"] == ["1", "3"]
    for bad in ("0", "1-1", "1-99", "x"):
        assert pre(s=bad)["picked"] == [], bad


@needs_node
@pytest.mark.parametrize("kw", [{"p": "2-2000_1-900"}, {"p": "2_1"}, {"p": "2-2000_1"}, {"p": "2-2000_1-1e3"},
                                {"p": "2-3000_1-0"}])
def test_prefill_mismatch_blanks_everyone(kw):
    got = pre(**kw)
    assert [p["amount"] for p in got["pays"]] == ["", ""] and got["amount"] == "3000"


@needs_node
@pytest.mark.parametrize("kw", [{"p": "2-3000"}, {"p": "2-2000_99-1000"}, {"p": "2-2000_2-1000"}, {"p": None},
                                {"p": "<b>-1_2-2"}])
def test_prefill_bad_payers_drop_total(kw):
    got = pre(**kw)
    assert got["pays"] is None and got["amount"] is None


@needs_node
def test_prefill_bad_rest():
    for kw in ({"a": "abc"}, {"a": None}, {"c": "XXX"}, {"c": None}, {"c": "JPY", "a": "3000.5"}):
        got = pre(**kw)
        assert got["amount"] is None and [p["amount"] for p in got["pays"]] == ["", ""], kw
    assert pre(c="XXX")["currency"] is None
    assert pre(on="2026-13-45")["date"] is None and pre(on="明天")["date"] is None
    assert pre(d="晚｜餐")["description"] is None and pre(d="滿" * 41)["description"] is None


def opened(query: str, *steps, **kw) -> list[dict]:
    out = subprocess.run(["node", str(PAGE), str(JS.parent), json.dumps(base(**kw), ensure_ascii=False),
                          json.dumps(steps), query], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def bot_link(fake_line) -> str:
    return "?" + urlsplit(web(fake_line)["uri"]).query


@needs_node
@pytest.mark.parametrize("via_state", [False, True])
def test_page_opens_ready_to_send(ready, fake_line, fake_extractor, via_state):
    """機器人給的連結真的打開：帶好、不自動送出；按了才送。經 liff.state 轉址也一樣。"""
    from urllib.parse import quote
    ask(ready, fake_extractor, DINNER, shared(("1000", "m1"), ("2000", "m2")))
    query = bot_link(fake_line)
    if via_state:
        query = "?liff.state=" + quote(query, safe="")
    first, last = opened(query, ["click", "#submit"])
    assert (first["amount"], first["currency"], first["desc"], first["date"]) == ("3000", "MYR", "晚餐", "2023-11-15")
    assert [(p["who"], p["amount"]) for p in first["pays"]] == [("1", "2000"), ("2", "1000")]
    assert first["picked"] == ["1", "2", "3", "4"] and not first["off"] and first["sent"] == []
    assert "｜付：阿明 2000、小王 1000｜" in last["sent"][0]            # base() 的 1 號叫阿明


@needs_node
def test_page_mismatch_needs_an_answer(ready, fake_line, fake_extractor):
    """加不起來：每個人付多少空著，不填不能送（第一位不會默默變成 9000）。"""
    ask(ready, fake_extractor, MISMATCH, description="住宿")
    first, typed = opened(bot_link(fake_line), ["set", "#pays input", "4000"])
    assert first["amount"] == "12000" and first["off"] and [p["who"] for p in first["pays"]] == ["2", "3"]
    assert first["pays"][1]["amount"] == ""
    assert not typed["off"] and typed["pays"][0]["amount"] == "8000"


@needs_node
def test_page_unknown_split_needs_a_choice(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, TAXI, *whole("600", 1, 2), description="計程車")
    first, after = opened(bot_link(fake_line), ["click", "#toggleAll"])
    assert first["picked"] == [] and first["off"] and first["why"] == "至少勾一位分攤者"
    assert len(after["picked"]) == 5 and not after["off"]


@needs_node
def test_page_without_prefill_unchanged():
    first = opened("?t=x")[0]
    assert (first["amount"], first["currency"], first["desc"], first["date"]) == ("", "MYR", "", "2026-12-20")
    assert [p["who"] for p in first["pays"]] == ["1"] and first["picked"] == ["1", "2", "3", "4"]


def test_sample_card_same_as_real(ready, fake_line, fake_extractor):
    ask(ready, fake_extractor, MISMATCH, description="住宿")
    assert texts(fake_line.replies[-1]["messages"][0]) == texts(card_samples.web_ask_preview())
    assert intent_mod.WEB_LABEL == WEB
