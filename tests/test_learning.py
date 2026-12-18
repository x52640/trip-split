"""語義不明 → 選項 → 記住 → 同樣說法直接回答；類似說法當 few-shot；「不是這個」停用；管理員清單／忘記；到期清除。"""

from __future__ import annotations

import dataclasses
import json
import re
from datetime import date

import pytest

from app import learn
from app.extractor.base import blank_intent, parse_text_intent

from .conftest import ADMIN, intent
from .test_choices_flex import choice_buttons, tap
from .test_entry_ux import plain
from .test_flex import buttons

PHRASE = "錢的事怎樣了"


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    bot.send("晚餐 1200 全部分")
    return bot


def opt(label, **resolved) -> dict:
    return {"label": label, "resolved": resolved}


def unclear(*options) -> dict:
    return {**blank_intent("unclear"), "options": list(options)}


MONEY = unclear(opt("看我要付/收多少", intent="query", view="personal", person="m1"),
                opt("看大家誰給誰", intent="settle"),
                opt("看總共花了多少", intent="query", view="spending"))


def ask_options(bot, fake_extractor, text=PHRASE, result=MONEY, user="Uuser1") -> str:
    fake_extractor.text_results = [result]
    return bot.send(text, user=user)


def learned(bot):
    return bot.rows("SELECT phrase_norm, example_text, resolved_json, executable, hits, disabled "
                    "FROM learned_phrases")


def log_lines(bot) -> list[dict]:
    path = bot.client.app_state.settings.learning_log
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_options_then_learn_then_direct(ready, fake_extractor, fake_line):
    out = ask_options(ready, fake_extractor)
    assert out.startswith("🤔 我不太確定你想看哪個？")
    btn = choice_buttons(fake_line)
    assert list(btn) == ["看我要付/收多少", "看大家誰給誰", "看總共花了多少", "取消"]
    quick = [q["action"]["label"] for q in fake_line.replies[-1]["messages"][-1]["quickReply"]["items"]]
    assert quick[:3] == ["看我要付/收多少", "看大家誰給誰", "看總共花了多少"]
    assert tap(ready, btn["看我要付/收多少"]).startswith("🧾 Remus 的收付")
    rows = learned(ready)
    assert len(rows) == 1 and rows[0]["phrase_norm"] == PHRASE and rows[0]["executable"] == 1
    assert json.loads(rows[0]["resolved_json"])["person"] == "$sender"

    calls = len(fake_extractor.text_calls)
    out = ready.send("錢的事 怎樣了？！")                               # 標點、空白不同也算同一句
    assert len(fake_extractor.text_calls) == calls                    # 沒問 LLM
    assert out.startswith("🧾 Remus 的收付") and out.endswith(learn.DIRECT_NOTE)
    footer = fake_line.replies[-1]["messages"][0]["contents"]["footer"]["contents"]
    assert footer[-1]["text"] == learn.DIRECT_NOTE and footer[-1]["color"] == "#8C8C8C"
    assert ready.send(PHRASE, user="Uming").startswith("🧾 阿明 的收付")   # $sender＝這次發問的人
    assert learned(ready)[0]["hits"] == 3


def test_member_names_generalized(ready, fake_extractor, fake_line):
    res = unclear(opt("看阿明的收付", intent="query", view="personal", person="m2"), opt("看結算", intent="settle"))
    ask_options(ready, fake_extractor, "阿明那邊怎樣", res)
    tap(ready, choice_buttons(fake_line)["看阿明的收付"])
    assert learned(ready)[0]["phrase_norm"] == "<member>那邊怎樣"
    calls = len(fake_extractor.text_calls)
    assert ready.send("小王那邊怎樣").startswith("🧾 小王 的收付")        # 換人也對
    assert len(fake_extractor.text_calls) == calls


def test_similar_phrase_gets_examples(ready, fake_extractor, fake_line):
    ask_options(ready, fake_extractor)
    tap(ready, choice_buttons(fake_line)["看總共花了多少"])
    fake_extractor.text_results = [intent("chat")]
    ready.send("錢的事現在怎樣了")
    ex = fake_extractor.text_calls[-1]["examples"]
    assert ex == [{"text": PHRASE, "understood_as": json.loads(learned(ready)[0]["resolved_json"])}]
    fake_extractor.text_results = [intent("chat")]
    ready.send("明天幾點集合")
    assert fake_extractor.text_calls[-1]["examples"] is None


def test_reject_disables_and_reasks(ready, fake_extractor, fake_line):
    ask_options(ready, fake_extractor)
    tap(ready, choice_buttons(fake_line)["看我要付/收多少"])
    ready.send(PHRASE)
    out = ready.send("不是這個")
    assert out.startswith("🤔 好，那你是想看哪個？") and learned(ready)[0]["disabled"] == 1
    assert tap(ready, choice_buttons(fake_line)["看大家誰給誰"]).startswith("結算") or \
        "結算" in fake_line.texts()[-1]
    row = learned(ready)[0]
    assert row["disabled"] == 0 and json.loads(row["resolved_json"])["intent"] == "settle"


def test_reject_by_quote_without_mention(ready, fake_extractor, fake_line):
    ask_options(ready, fake_extractor)
    tap(ready, choice_buttons(fake_line)["看我要付/收多少"])
    ready.send(PHRASE)
    sent = fake_line.sent_ids[-1][0]
    plain(ready, "不對", quoted=sent, user="Ujie")             # 引用那則，不用 @（管理員以外的人也可以說）
    assert learned(ready)[0]["disabled"] == 1 and "那你是想看哪個" in fake_line.texts()[-1]
    calls = len(fake_extractor.text_calls)
    ask_options(ready, fake_extractor)
    assert len(fake_extractor.text_calls) == calls + 1         # 停用後又會問 LLM


def test_reject_without_recent_use_is_normal_text(ready, fake_extractor):
    fake_extractor.text_results = [intent("chat")]
    assert ready.send("不對") == "我只負責記帳，打「說明」看怎麼用"


def test_writes_never_learned(ready, fake_extractor, fake_line):
    res = unclear(opt("設別名 R", intent="command", commands=[{"name": "別名", "args": "R"}]),
                  opt("看結算", intent="settle"))
    ask_options(ready, fake_extractor, "R 是我", res)
    out = tap(ready, choice_buttons(fake_line)["設別名 R"])
    assert "已設定" in out                                       # 只幫自己加別名：直接設（低風險）
    row = learned(ready)[0]
    assert row["executable"] == 0 and json.loads(row["resolved_json"]) == {"intent": "command"}
    calls = len(fake_extractor.text_calls)
    ask_options(ready, fake_extractor, "R 是我", res)
    assert len(fake_extractor.text_calls) == calls + 1


def test_literal_date_not_executable(ready, fake_extractor, fake_line):
    res = unclear(opt("看 12/5 花費", intent="query", view="spending", date_scope="2023-11-05"),
                  opt("看結算", intent="settle"))
    ask_options(ready, fake_extractor, "那天的錢", res)
    tap(ready, choice_buttons(fake_line)["看 12/5 花費"])
    assert learned(ready)[0]["executable"] == 0


def test_only_asker_learns_and_others_refused(ready, fake_extractor, fake_line):
    ask_options(ready, fake_extractor)
    btn = choice_buttons(fake_line)
    assert "只有發問的人" in tap(ready, btn["看大家誰給誰"], user="Uwang")
    tap(ready, btn["看大家誰給誰"], user=ADMIN)                  # 管理員可以代按，但不記
    assert learned(ready) == []


def test_typed_label_answers(ready, fake_extractor):
    ask_options(ready, fake_extractor)
    assert "💸" in ready.send("看總共花了多少") and len(learned(ready)) == 1


def test_too_few_valid_options_falls_back(ready, fake_extractor):
    bad = unclear(opt("記一筆", intent="expense"), opt("看結算", intent="settle"),
                  opt("壞的", intent="query", view="nope"))
    fake_extractor.text_results = [bad]
    assert "看不太懂" in ready.send(PHRASE)
    assert len(parse_text_intent(bad).options) == 1


def test_admin_list_and_forget(ready, fake_extractor, fake_line):
    ask_options(ready, fake_extractor)
    tap(ready, choice_buttons(fake_line)["看我要付/收多少"])
    assert "只有管理員" in ready.send("學到的")
    out = ready.send("學到的", user=ADMIN)
    assert "錢的事怎樣了 → 個人收付（自己）｜1 次" in out
    data = [b["action"]["data"] for b in buttons(fake_line.replies[-1]["messages"][0])]
    assert data == ["cmd=forget&id=1"]
    assert "只有管理員" in tap(ready, data[0])
    assert "已忘記第 1 個" in tap(ready, data[0], user=ADMIN) and learned(ready) == []
    assert "沒有第 9 個" in ready.send("忘記 9", user=ADMIN)


def test_normalization():
    names = [(1, "remus"), (1, "r"), (2, "阿明"), (3, "小王")]
    assert learn.normalize("@阿明 花了 1,200.50 元嗎？", names) == ("<member>花了<n>元嗎", [2])
    assert learn.normalize("Remus 跟 R 跟 RM 100", names) == ("<member>跟<member>跟rm <n>", [1, 1])
    assert learn.normalize("ＲＥＭＵＳ花多少", names)[0] == "<member>花多少"     # 全形、大小寫
    assert learn.normalize("小王和阿明", names) == ("<member>和<member>", [3, 2])
    gen = learn.generalize({"intent": "query", "view": "personal", "person": "m2"}, "m1", [2])
    assert gen["person"] == "$member0"
    assert learn.specialize(gen, "m1", [3], {"m1", "m2", "m3"})["person"] == "m3"
    assert learn.specialize(gen, "m1", [], {"m1"}) is None
    assert learn.generalize({"intent": "query", "person": "m4"}, "m1", [2]) is None     # 沒在句子裡的人
    assert learn.generalize({"intent": "command"}, "m1", []) is None
    assert learn.jaccard("錢的事怎樣了", "錢的事現在怎樣了") >= 0.5 > learn.jaccard("錢的事怎樣了", "明天幾點集合")


def test_log_has_no_user_ids_and_rotates(ready, fake_extractor, fake_line):
    ask_options(ready, fake_extractor)
    tap(ready, choice_buttons(fake_line)["看我要付/收多少"])
    ready.send(PHRASE)
    ready.send("不是這個")
    events = [x["event"] for x in log_lines(ready)]
    assert events == ["options_shown", "chosen", "learned_hit", "rejected", "options_shown"]
    raw = ready.client.app_state.settings.learning_log.read_text()
    assert not re.search(r"U[0-9a-z]{4,}", raw) and "Uuser1" not in raw and ADMIN not in raw
    settings = ready.client.app_state.settings
    settings.learning_log.write_bytes(b"x" * (learn.LOG_MAX_BYTES + 1))
    learn.log_event(settings, "test")
    assert settings.learning_log.with_name("learning.jsonl.1").exists()
    assert settings.learning_log.stat().st_size < 200


def test_retention_blanks_examples_and_logs(ready, fake_extractor, fake_line):
    ask_options(ready, fake_extractor)
    tap(ready, choice_buttons(fake_line)["看我要付/收多少"])
    worker, settings = ready.client.app_state.worker, ready.client.app_state.settings
    assert worker.run_retention(date(2027, 1, 30))["due"] is False
    assert learned(ready)[0]["example_text"] == PHRASE and settings.learning_log.exists()
    out = worker.run_retention(date(2027, 1, 31))
    assert out["learned_examples"] == 1 and out["learning_logs"] == 1
    row = learned(ready)[0]
    assert row["example_text"] == "" and row["phrase_norm"] == PHRASE and row["hits"] == 1
    assert not settings.learning_log.exists()
    calls = len(fake_extractor.text_calls)
    assert ready.send(PHRASE).startswith("🧾 Remus 的收付") and len(fake_extractor.text_calls) == calls
