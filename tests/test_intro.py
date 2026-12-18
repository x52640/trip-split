"""自我介紹卡（「@我 你可以幹嘛」「自我介紹」「你是誰」）：固定字不進 LLM、LLM 的「介紹」指令、沒登記也能看、
有／沒有 LIFF 兩種、卡片關閉時的純文字。"""

from __future__ import annotations

import dataclasses
import json

import pytest

import asyncio

import httpx

from app import commands, flex
from app.line_client import LineClient
from app.worker import core as worker_core
from app.commands import llm_coverage as cov
from app.extractor.base import blank_intent

from .test_flex import buttons, texts, valid
from .test_liff import CHANNEL, LIFF_ID
from .test_quick_mentions import quick


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex="plain" not in request.node.name)
    if "liff_on" in request.node.name:
        s = dataclasses.replace(s, liff_id=LIFF_ID, line_login_channel_id=CHANNEL)
    return s


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def cmd(name, args=None) -> dict:
    return {**blank_intent("command"), "commands": [{"name": name, "args": args}]}


def intro_card(fake_line) -> dict:
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    assert msg["altText"] == flex.intro_alt()
    return msg


def labels(msg) -> list[str]:
    return [b["action"]["label"] for b in buttons(msg)]


# ---- 卡片本身 ----

def test_card_structure_without_liff():
    msg = flex.intro_message("MYR")
    valid(msg)
    bubble = msg["contents"]
    assert bubble["type"] == "bubble"
    assert texts(bubble["header"])[0] == f"👋 我是 {flex.BOT_NAME}"
    body = texts(bubble["body"])
    for _, title, _ in flex.INTRO_ROWS:
        assert title in body
    assert any("沒寫幣別當 MYR" in t for t in body)
    examples = [t for t in body if t.startswith("「")]
    assert examples and all("@我" in t for t in examples)          # 例子都寫 @我
    assert flex.INTRO_REGISTER not in body
    assert labels(msg) == ["⚡ 快捷選單", "📖 完整說明"]
    assert [b["action"]["data"] for b in buttons(msg)] == ["cmd=menu", "cmd=help"]   # 沿用既有 postback


def test_card_with_liff_and_register_hint():
    msg = flex.intro_message("TWD", "https://liff.line.me/x?t=y", register_hint=True)
    valid(msg)
    assert labels(msg) == ["🙋 我要加入記帳", "📝 填表記帳", "⚡ 快捷選單", "📖 完整說明"]   # 沒登記：加入按鈕最上面
    assert buttons(msg)[0]["action"]["data"] == "cmd=join" and buttons(msg)[0]["style"] == "primary"
    assert buttons(msg)[1]["action"] == {"type": "uri", "label": "📝 填表記帳", "uri": "https://liff.line.me/x?t=y"}
    assert flex.INTRO_REGISTER in texts(msg)
    assert any("沒寫幣別當 TWD" in t for t in texts(msg))


def test_alt_text():
    alt = flex.intro_message("MYR")["altText"]
    assert 0 < len(alt) <= flex.MAX_ALT
    assert all(w in alt for w in ("記帳", "查帳", "結算", "匯率", "說明"))


def test_postback_data_is_routed():
    from app.commands import router
    assert {"menu", "help"} <= set(router.POSTBACK_COMMANDS)


# ---- 固定字（不進 LLM）----

@pytest.mark.parametrize("word", sorted(commands.INTRO_WORDS))
def test_fixed_words_open_card(ready, fake_extractor, fake_line, word):
    ready.send(word)
    msg = intro_card(fake_line)
    assert flex.INTRO_REGISTER not in texts(msg)                     # 已登記：不提登記
    assert fake_extractor.text_calls == []
    assert [a["data"] for a in quick(fake_line)] == ["cmd=settle", "cmd=settle_detail", "cmd=today", "cmd=menu"]


def test_fixed_word_liff_on_has_form_button(ready, fake_line):
    ready.send("自我介紹")
    msg = intro_card(fake_line)
    assert labels(msg)[0] == "📝 填表記帳" and f"liff.line.me/{LIFF_ID}" in json.dumps(msg)


def test_unregistered_sees_card_with_register_hint(bot, fake_extractor, fake_line):
    bot.setup_roster()
    bot.send("你是誰", user="Ustranger")
    msg = intro_card(fake_line)
    assert flex.INTRO_REGISTER in texts(msg)
    assert fake_extractor.text_calls == []


# ---- LLM 判斷出「介紹」----

def test_llm_intro_command(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd("介紹")]
    ready.send("你可以感麻？")
    intro_card(fake_line)
    assert len(fake_extractor.text_calls) == 1


def test_llm_intro_command_unregistered(bot, fake_extractor, fake_line):
    bot.setup_roster()
    fake_extractor.text_results = [cmd("介紹")]
    bot.send("你可以幹嘛", user="Ustranger")
    msg = intro_card(fake_line)
    assert flex.INTRO_REGISTER in texts(msg)


def test_llm_intro_liff_on(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd("介紹")]
    ready.send("有哪些功能")
    assert labels(intro_card(fake_line))[0] == "📝 填表記帳"


def test_llm_intro_result_json(ready, fake_extractor):
    """回歸腳本靠 event_jobs.result_json 的 command 判斷（scripts/regress_real.py）。"""
    fake_extractor.text_results = [cmd("介紹")]
    ready.send("你會什麼", eid="INTRO1")
    result = json.loads(ready.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='INTRO1'")[0][0])
    assert result["command"] == "intro"


# ---- 卡片關閉：純文字＋quick reply ----

def test_plain_text_fallback(ready, fake_line):
    out = ready.send("自我介紹")
    msgs = fake_line.replies[-1]["messages"]
    assert [m["type"] for m in msgs] == ["text"]
    assert out.startswith(f"👋 我是 {flex.BOT_NAME}")
    assert all(title in out for _, title, _ in flex.INTRO_ROWS) and "@我 說明" in out
    assert quick(fake_line)


def test_plain_text_fallback_liff_on(ready):
    assert f"📝 填表記帳：https://liff.line.me/{LIFF_ID}" in ready.send("介紹")


def test_coverage_registered():
    assert "command:介紹" in {t for _, t in cov.WORD_SETS}


# ---- 機器人名字（GET /v2/bot/info；假 transport，不連網）----

def _client(handler) -> LineClient:
    return LineClient("t", transport=httpx.MockTransport(handler))


def test_line_client_bot_name_cached_on_success():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"displayName": "Splitty", "userId": "Ubot"})

    async def go():
        c = _client(handler)
        try:
            return await c.bot_name(), await c.bot_name()
        finally:
            await c.aclose()
    assert asyncio.run(go()) == ("Splitty", "Splitty")
    assert calls == ["/v2/bot/info"]                                   # 成功只查一次


@pytest.mark.parametrize("resp", [httpx.Response(500), httpx.Response(200, json={"displayName": " "}),
                                  httpx.Response(200, content=b"not json"), "timeout"])
def test_line_client_bot_name_failure_not_cached(resp):
    calls = []

    def handler(request):
        calls.append(1)
        if resp == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return resp

    async def go():
        c = _client(handler)
        try:
            return await c.bot_name(), await c.bot_name()
        finally:
            await c.aclose()
    assert asyncio.run(go()) == (None, None)
    assert len(calls) == 2                                             # 失敗不記住，下次再試


def test_card_uses_line_display_name(ready, fake_line, monkeypatch):
    monkeypatch.setattr(worker_core, "BOT_NAME_RETRY_SEC", 0)
    fake_line.bot_display_name = "Splitty"
    ready.send("成員")                                                 # 任何事件都會在背景查一次
    ready.send("自我介紹")
    msg = fake_line.replies[-1]["messages"][0]
    assert texts(msg["contents"]["header"])[0] == "👋 我是 Splitty"
    assert msg["altText"].startswith("👋 我是 Splitty：")
    calls = fake_line.info_calls
    ready.send("你是誰")
    assert fake_line.info_calls == calls                               # 查到之後不再查


def test_card_falls_back_and_retries(ready, fake_line, monkeypatch):
    monkeypatch.setattr(worker_core, "BOT_NAME_RETRY_SEC", 0)
    ready.send("自我介紹")                                             # LINE 回 500 → 預設名字
    assert texts(fake_line.replies[-1]["messages"][0]["contents"]["header"])[0] == f"👋 我是 {flex.BOT_NAME}"
    fake_line.bot_display_name = "Splitty"
    ready.send("成員")                                                 # 失敗不記住：之後的事件再試
    ready.send("自我介紹")
    assert texts(fake_line.replies[-1]["messages"][0]["contents"]["header"])[0] == "👋 我是 Splitty"


def test_plain_text_uses_line_display_name(ready, fake_line, monkeypatch):
    monkeypatch.setattr(worker_core, "BOT_NAME_RETRY_SEC", 0)
    fake_line.bot_display_name = "Splitty"
    ready.send("成員")
    assert ready.send("介紹").startswith("👋 我是 Splitty，")
