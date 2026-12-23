"""RD-02（ISS-0009）：模型連不上時，「晚餐 400 奶奶 分」先問奶奶是不是一起分的人，不默默當說明、記成全部分。

名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)，已確認。FakeExtractor 沒給文字結果 → 模型失敗、走規則備援。
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from app import card_samples, inline_add
from app.commands.members import RESERVED_NAMES
from app.text_parser import DEFAULT_SPLIT_WORDS, parse_entry
from tests.conftest import ADMIN, cmd_event, intent, post_events

from .test_flex import postback_event, valid
from .test_vm_add import member, shares, sql
from .test_vm_inline_add_rule import entries, labels, payload, press, ready, settings, token, virtuals  # noqa: F401

NAMES = ["remus", "阿明", "小王", "阿傑"]
TODAY = date(2026, 12, 23)
ASK = "晚餐 400 奶奶 分"
JOIN = ["是，加入奶奶（之後全部分也算）", "是，加入奶奶（只在指定時才算）"]
ALL4 = {"Remus": 10000, "阿明": 10000, "小王": 10000, "阿傑": 10000}


def maybe(text: str) -> str | None:
    return parse_entry(text, NAMES, TODAY).maybe_name


# ---- 解析：只多一個欄位 ----

@pytest.mark.parametrize("word", sorted(DEFAULT_SPLIT_WORDS))
def test_parser_marks_name_and_keeps_the_rest(word):
    p = parse_entry(f"晚餐 400 奶奶 {word}", NAMES, TODAY)
    assert (p.maybe_name, p.maybe_at) == ("奶奶", 2)
    assert p.split.kind == "default" and p.split.people == [] and p.description == "晚餐 奶奶" and p.amount == "400"
    assert p.error is None


@pytest.mark.parametrize("text,name", [
    ("晚餐 400 跟奶奶 分", "奶奶"), ("晚餐 奶奶 分 400", "奶奶"), ("阿明付 晚餐 400 奶奶 分", "奶奶"),
    ("昨天 晚餐 400 老婆 平分", "老婆"), ("晚餐 400 Amy 分", "Amy"), ("晚餐 400 小周 分", "小周"),
    ("晚餐 400 宵夜 分", "宵夜"),                                      # 分不出來就多問一次（擁有者接受）
    ("奶奶 晚餐 400 奶奶 分", "奶奶"), ("奶奶 分 晚餐 400", "奶奶"),
])
def test_asks(text, name):
    assert maybe(text) == name


@pytest.mark.parametrize("word", [
    "今天", "昨天", "昨晚", "今晚", "中午", "昨天晚上", "週五", "禮拜六", "週末", "十月", "三號", "八點半", "剛剛", "上次",
    "大家", "我們", "他們", "咱們", "他們兩個", "全家", "其他人", "所有人", "每個人", "每人", "四個人", "兩位", "自己", "他", "誰",
    "一起", "各自", "AA", "aa", "AA制", "全部", "平均", "對半", "一半", "均攤", "一人一半",
    "RM", "rm", "台幣", "馬幣", "TWD", "ZAR", "元", "塊", "$", "總共", "左右",
    "兩百", "一千二", "五十塊", "2k", "點", "份", "都", "付款", "+", "🍜",
    "阿明", "我", *sorted(RESERVED_NAMES - {"管理員", "機器人"}),
])
def test_words_that_are_not_names(word):
    assert maybe(f"晚餐 400 {word} 分") is None


@pytest.mark.parametrize("text", [
    "400 奶奶 分", "宵夜 400 分", "今天 400 奶奶 分", "阿明付 400 奶奶 分",      # 沒有別的說明：那個詞就是說明
    "晚餐 400 奶奶分", "晚餐 400 奶奶 全部分", "晚餐 400 奶奶 4人分", "晚餐 400 奶奶、小美 分",
    "晚餐 400 海底撈火鍋店 分", "奶奶付 分 晚餐 400", "分 晚餐 400 奶奶", "晚餐 400 跟大家 分",
    "晚餐 400 奶奶 全部分 分",
])
def test_sentences_not_asked(text):
    assert maybe(text) is None


# ---- 出卡 ----

def test_card(ready):
    out = ready.send(ASK)
    assert out.splitlines()[:5] == ["「奶奶」是一起分的人嗎？", "你說：晚餐 400 奶奶 分", "選「是」＝這筆只有奶奶分",
                                    "選「不是」＝這筆全部分（現在 4 人），「奶奶」當說明", "這筆要怎麼分？"]
    assert labels(ready) == [*JOIN, "不是，全部分", "取消"]
    assert entries(ready) == [] and virtuals(ready) == []


def test_card_flex_on(ready):
    ready.send(ASK)
    msg = ready.line.replies[-1]["messages"][0]
    valid(msg)
    rows = msg["contents"]["footer"]["contents"]
    assert [len(r["contents"]) for r in rows] == [1, 1, 1, 1]      # 一列一顆：兩顆「是」前半一樣，擠一列會被切到分不出來
    assert [r["contents"][0]["action"]["label"] for r in rows] == [*JOIN, "不是，全部分", "取消"]


def test_sample_is_the_real_card(ready):
    from app import flex
    title, read, question, options, note = inline_add.maybe_view("奶奶", ASK, 4, [], [])
    assert ready.send(ASK).startswith("\n".join([title, *read, question]))
    assert "加入後由你負責" in note and "由你負責" not in inline_add.maybe_view("奶奶", ASK, 4, [], ["滿了"])[4]
    assert card_samples.check_cases()["choice_maybe_name"] == flex.choice_message(
        title, read, question, options, "Tok3n_preview", note=note, stack=True)


def test_other_choice_cards_keep_two_columns():
    from app import flex
    for n, rows in ((3, [1, 1, 1]), (4, [2, 2])):
        msg = flex.choice_message("t", ["r"], "q", [(f"o{i}", f"字{i}") for i in range(n)], "tok")
        assert [len(r["contents"]) for r in msg["contents"]["footer"]["contents"]] == rows


def test_samples():
    for big in (False, True):
        msg = card_samples.maybe_name_preview(big)
        valid(msg)
        got = [r["contents"][0]["action"]["label"] for r in msg["contents"]["footer"]["contents"]]
        assert all(len(x) <= 20 for x in got) and got[-2:] == ["不是，全部分", "取消"] and len(set(got)) == len(got)


# ---- 每顆按鈕 ----

@pytest.mark.parametrize("opt,default", [("all", 1), ("named", 0)])
def test_yes_only_her(ready, opt, default):
    ready.send(ASK)
    out = press(ready, opt)
    [e] = entries(ready)
    assert shares(ready) == {"奶奶": 40000}
    assert e["payer_member_id"] == ready.member_id("Remus") and e["description"] == "晚餐"
    assert member(ready, "奶奶")["in_default"] == default
    assert "👪 奶奶已加入，由你負責" in out


def test_no_splits_all_and_keeps_description(ready):
    ready.send(ASK)
    tok = token(ready)
    press(ready, "not")
    [e] = entries(ready)
    assert shares(ready) == ALL4 and e["description"] == "晚餐 奶奶" and virtuals(ready) == []
    assert token(ready) is None                                     # 沒有再問一次
    assert press(ready, "not", tok=tok) == "這題已經處理過了"
    assert press(ready, "all", tok=tok) == "這題已經處理過了"
    assert len(entries(ready)) == 1 and virtuals(ready) == []


def test_cancel(ready):
    ready.send(ASK)
    assert press(ready, "cancel") == "好，已取消，沒有記帳"
    assert entries(ready) == [] and virtuals(ready) == []


def pick(bot, name: str) -> str:
    return next(o for o, label in payload(bot, token(bot))["options"] if label == f"是名單上的「{name}」")


def test_candidate(ready):
    out = ready.send("晚餐 400 阿名 分")
    assert "選「是名單上的…」＝這筆只有那位分" in out
    assert labels(ready)[-2:] == ["不是，全部分", "取消"]
    press(ready, pick(ready, "阿明"))
    assert shares(ready) == {"阿明": 40000} and virtuals(ready) == []
    assert entries(ready)[0]["description"] == "晚餐"


def test_candidate_typed_answer(ready):
    ready.send("晚餐 400 阿名 分")
    ready.send("阿明")
    assert shares(ready) == {"阿明": 40000}


# ---- 同一個詞出現兩次：只換緊貼「分」的那一處（含全形、多個空白、@ 標記）----

def test_word_twice_no(ready):
    ready.send("奶奶　晚餐   ４００ 奶奶  分")
    press(ready, "not")
    assert shares(ready) == ALL4 and entries(ready)[0]["description"] == "奶奶 晚餐 奶奶" and token(ready) is None


def test_word_twice_yes(ready):
    ready.send("奶奶 晚餐 400 奶奶 分")
    press(ready, "named")
    assert shares(ready) == {"奶奶": 40000} and entries(ready)[0]["description"] == "奶奶 晚餐"


def test_word_twice_candidate(ready):
    ready.send("阿名　晚餐  400 跟阿名 分")
    press(ready, pick(ready, "阿明"))
    assert shares(ready) == {"阿明": 40000} and entries(ready)[0]["description"] == "阿名 晚餐"


@pytest.mark.parametrize("opt,want", [("not", ALL4), ("named", {"奶奶": 40000})])
def test_mention_payer(ready, opt, want):
    ready.send("@Uming 付 晚餐 400 奶奶 分")
    press(ready, opt)
    assert shares(ready) == want and entries(ready)[0]["payer_member_id"] == ready.member_id("阿明")


# ---- 付款人、日期、幣別 ----

@pytest.mark.parametrize("opt,want", [("not", ALL4), ("all", {"奶奶": 40000})])
def test_payer_and_date_kept(ready, opt, want):
    at = int(datetime(2026, 12, 19, 15, 50, tzinfo=UTC).timestamp() * 1000)     # 台北 23:50，過午夜才按
    post_events(ready.client, [cmd_event("late", "昨天 阿明付 晚餐 400 奶奶 分", ts=at)])
    ready.drain()
    ev = postback_event("late-press", f"cmd=choice&id={token(ready)}&opt={opt}")
    ev["timestamp"] = at + 20 * 60_000
    post_events(ready.client, [ev])
    ready.drain()
    [e] = entries(ready)
    assert shares(ready) == want
    assert e["payer_member_id"] == ready.member_id("阿明") and e["occurred_on"] == "2026-12-18"


@pytest.mark.parametrize("opt,want", [("not", ALL4), ("named", {"奶奶": 40000})])
def test_currency_asked_after(ready, opt, want):
    ready.send("晚餐 $400 奶奶 分")
    out = press(ready, opt)
    assert "幣別" in out and entries(ready) == []
    code = payload(ready, token(ready, kind="currency"))["options"][0][0]
    press(ready, code, tok=token(ready, kind="currency"))
    assert shares(ready) == want and entries(ready)[0]["currency"] == code


def test_payer_is_the_same_new_name(ready):
    """付款人就是那個名字：問付款人的卡照「加入之後重跑」的結果寫，不再說全部分。"""
    out = ready.send("奶奶付 晚餐 400 奶奶 分")
    assert out.startswith("名單上沒有「奶奶」") and "這筆奶奶有分（照你寫的）。" in out
    press(ready, "named")
    assert shares(ready) == {"奶奶": 40000}


# ---- 錯誤優先 ----

@pytest.mark.parametrize("text,part", [
    ("晚餐 0 奶奶 分", "金額"), ("晚餐 400 2/30 奶奶 分", "日期不正確"),
    ("除了阿明 晚餐 400 奶奶 分", "分攤方式寫了不只一種"), ("奶奶分 晚餐 400 奶奶 分", "分攤方式寫了不只一種"),
    ("晚餐 400 奶奶 奶奶 分", "寫了兩次"),
])
def test_error_first(ready, text, part):
    assert part in ready.send(text)
    assert token(ready) is None and entries(ready) == []


def test_roster_not_confirmed(bot):
    bot.setup_roster(confirm=False)
    assert "名單尚未確認" in bot.send(ASK)
    assert token(bot) is None and entries(bot) == []


@pytest.mark.parametrize("opt,want", [("not", None), ("named", {"奶奶": 40000})])
def test_roster_unconfirmed_after_card(ready, opt, want):
    """出卡之後名單才撤銷：全部分照舊擋；只有奶奶分不用等名單。"""
    ready.send(ASK)
    tok = token(ready)
    sql(ready, "UPDATE groups SET roster_ready=0")
    out = press(ready, opt, tok=tok)
    if want is None:
        assert "名單尚未確認" in out and entries(ready) == []
    else:
        assert shares(ready) == want


# ---- 模型路徑不變；重跑只用規則 ----

def test_model_path_unchanged(ready, fake_extractor):
    fake_extractor.text_results = [intent("expense", amount="400", description="晚餐",
                                          participants=[f"m{ready.member_id('阿明')}"])]
    ready.send(ASK)
    assert token(ready) is None and shares(ready) == {"阿明": 40000}


@pytest.mark.parametrize("opt,want", [("not", ALL4), ("named", {"奶奶": 40000})])
def test_rerun_does_not_ask_the_model(ready, fake_extractor, opt, want):
    ready.send(ASK)
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [intent("chat")]                  # 模型恢復了：照樣記卡片上寫的分法
    press(ready, opt)
    assert shares(ready) == want and len(fake_extractor.text_calls) == n


# ---- 不能加入：〔不是，全部分〕還在 ----

def test_bad_name_still_can_say_no(ready):
    out = ready.send("晚餐 400 管理員 分")
    assert "「管理員」不能當名字" in out and "選「是」" not in out
    assert "不是，全部分" in labels(ready) and not any(x.startswith("是，加入") for x in labels(ready))
    press(ready, "not")
    assert shares(ready) == ALL4 and entries(ready)[0]["description"] == "晚餐 管理員"


def test_full_roster_still_can_say_no(ready):
    ready.add_family("甲", "乙", "丙", "丁", in_all=False)
    ready.add_family("戊", "己", "庚", "辛", in_all=False)
    out = ready.send(ASK)
    assert "已有 12 人，不能再加" in out
    assert "不是，全部分" in labels(ready) and not any(x.startswith("是，加入") for x in labels(ready))
    press(ready, "not")
    assert shares(ready) == ALL4


# ---- 別人按、過期、名字被先加、重複按、重啟 ----

@pytest.mark.parametrize("opt", ["all", "not"])
def test_only_asker(ready, opt):
    ready.send(ASK)
    tok = token(ready)
    for user in ("Uming", ADMIN):
        assert press(ready, opt, user=user, tok=tok) == inline_add.ONLY_ASKER
    assert entries(ready) == [] and virtuals(ready) == []


@pytest.mark.parametrize("opt", ["all", "not"])
def test_expired(ready, opt):
    ready.send(ASK)
    tok = token(ready)
    sql(ready, "UPDATE pending_choices SET expires_at='2020-01-01T00:00:00Z' WHERE choice_id=?", (tok,))
    press(ready, opt, tok=tok)
    assert entries(ready) == [] and virtuals(ready) == []


def test_taken_by_other(ready):
    ready.send(ASK)
    tok = token(ready)
    ready.add_family("奶奶", user="Uming")
    out = press(ready, "named", tok=tok)
    assert out.startswith("奶奶剛剛已經由阿明加入") and "照現在的名單記＝這筆只有奶奶分" in out
    press(ready, "now")
    assert shares(ready) == {"奶奶": 40000} and len(virtuals(ready)) == 1


@pytest.mark.parametrize("opt,want", [("all", {"奶奶": 40000}), ("not", ALL4)])
def test_double_press_one_entry(ready, opt, want):
    ready.send(ASK)
    data = f"cmd=choice&id={token(ready)}&opt={opt}"
    post_events(ready.client, [postback_event("d1", data), postback_event("d2", data)])
    ready.drain()
    assert len(entries(ready)) == 1 and shares(ready) == want


def test_restart_same_event_uses_rules(ready, fake_extractor):
    ready.send(ASK)
    tok = token(ready)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):                                       # 人加好了、還沒重跑就停掉
        return None
    worker._run_rule_rerun = crash
    post_events(ready.client, [postback_event("rs", f"cmd=choice&id={tok}&opt=all")])
    ready.drain()
    assert member(ready, "奶奶") is not None and entries(ready) == []
    del worker._run_rule_rerun
    fake_extractor.text_results = [intent("chat")]
    assert worker.recover()["requeued"] == 1
    ready.drain()
    assert shares(ready) == {"奶奶": 40000} and len(entries(ready)) == 1 and len(virtuals(ready)) == 1


def test_card_payload_is_json(ready):
    ready.send(ASK)
    assert json.loads(json.dumps(payload(ready, token(ready))))["split"]["no_text"] == "晚餐 400 奶奶 全部分"
