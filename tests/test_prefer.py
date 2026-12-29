"""擁有者選「先用 Claude／先用 ChatGPT」（OF-04；openai-fallback 規格 §5.14）：開關檔、走哪條路、不碰 Claude 訂閱、
通知、整則訊息用同一個選擇。claude 與 ChatGPT 都是假的，不連網。走整個 app 的記帳在 test_openai_fallback.py。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading

import httpx
import pytest

from app import notify
from app.extractor import ExtractorError, claude_cli, prefer
from app.extractor import openai_auth
from app.extractor.base import CommandConstraints
from app.extractor.claude_cli import BACKUP_MODELS, PRIMARY_MODELS, Backup
from app.extractor.openai_client import NotSent
from app.extractor.prefer import CHATGPT, CLAUDE, UNREADABLE, UNSET
from app.usage import AlertConfig, UsageRecorder

from .conftest import GROUP, JPEG, cmd_event, image_at, intent, post_events, receipt, result
from .items_util import book, items_read
from .test_clarify import last_id
from .test_fx_receipt import fxr
from .test_items_sum import nine, no_total
from .test_long_press_answer_restart import DINNER, question, reply
from .test_openai_auth import Tokens, box  # noqa: F401 — box 是 fixture
from .test_openai_client import Chat
from .test_openai_fallback import (  # noqa: F401 — clock、env、make 是 fixture
    BAD_FORMAT, BOOM, CRASH, MISSING_FIELD, MODEL, SLOW, clock, entrances, env, hang, make, with_backup,
)
from .test_quota_route import LOW, USER_TEXT, ok_result, stream
from .test_quote_receipt_split import NONE_LEFT, portion
from .test_receipt_ask_card import follow, long_press, mismatch
from .test_rule_card_press_restart import restart

PAUSED = NotSent("cli", "ChatGPT 暫停使用中")
DEAD = NotSent("cli", "登入失效了，要重新登入")
REFUSED = ExtractorError("cli", "HTTP 401 沒有代碼")
NOPE = {"nope": "秘密"}


def under(first, make_call):
    """跟 worker 一樣：在這個 task 裡設好選擇再叫模型。first＝None：漏設。"""
    async def main():
        if first is not None:
            prefer.CURRENT.set(first)
        return await make_call()
    return asyncio.run(main())


def go(env, first=CHATGPT, timeout=20):  # noqa: F811
    """→ 說明，或丟出來的錯。"""
    try:
        return under(first, lambda: env.call(timeout)).description
    except ExtractorError as exc:
        return exc


@pytest.fixture
def short(monkeypatch):
    """時限只有零點幾秒也照樣起 API 子程序。"""
    monkeypatch.setattr(claude_cli.ClaudeCliExtractor._api_call, "__defaults__", (0,))


async def stuck():
    """跟真的 client 一樣，時限到了自己放棄。"""
    await asyncio.sleep(0.2)
    raise SLOW


# ---- 開關檔 ----

@pytest.mark.parametrize("content", [
    None, b"", b"{", b"\xff\xfe", b"[]", b'"claude"', b"{}", b'{"prefer": "Claude"}', b'{"prefer": null}',
    b'{"prefer": ["claude"]}', b"[" * 200_000])
def test_unreadable_file(tmp_path, content, caplog):
    caplog.set_level(logging.WARNING)                      # 同一輪先跑到的題庫腳本可能把 log 整個關掉
    path = tmp_path / "llm-prefer.json"
    if content is not None:
        path.write_bytes(content)
    assert prefer.read(path) == UNREADABLE and len(caplog.records) == 1
    prefer.save(path, CHATGPT)                             # 壞掉的可以重選
    assert prefer.read(path) == CHATGPT


@pytest.mark.skipif(os.geteuid() == 0, reason="root 什麼都讀得到")
def test_no_permission(tmp_path):
    path = tmp_path / "llm-prefer.json"
    prefer.save(path, CLAUDE)
    path.chmod(0)
    assert prefer.read(path) == UNREADABLE


def test_save_keeps_other_fields(tmp_path):
    path = tmp_path / "llm-prefer.json"
    path.write_text('{"prefer": "claude", "models": {"text": "x"}}')
    assert prefer.read(path) == CLAUDE
    prefer.save(path, CHATGPT)
    assert json.loads(path.read_text()) == {"prefer": "chatgpt", "models": {"text": "x"}}
    with pytest.raises(ValueError):
        prefer.save(path, UNREADABLE)
    assert prefer.read(path) == CHATGPT


def test_failed_save_leaves_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "llm-prefer.json"
    prefer.save(path, CLAUDE)

    def full(*a):
        raise OSError("磁碟滿了")
    monkeypatch.setattr(openai_auth.os, "replace", full)
    with pytest.raises(OSError):
        prefer.save(path, CHATGPT)
    assert prefer.read(path) == CLAUDE and list(tmp_path.iterdir()) == [path]


def test_saves_take_turns(tmp_path, monkeypatch):
    """讀舊內容到寫完是一口氣：第一個還沒寫完，第二個不能先讀。"""
    path = tmp_path / "llm-prefer.json"
    prefer.save(path, CLAUDE)
    writing, let_go, loads = threading.Event(), threading.Event(), []
    real_save, real_load = prefer.save_json, prefer._load

    def slow(p, data):
        writing.set()
        assert let_go.wait(5)
        real_save(p, data)
    monkeypatch.setattr(prefer, "save_json", slow)
    monkeypatch.setattr(prefer, "_load", lambda p: loads.append(1) or real_load(p))
    threads = [threading.Thread(target=prefer.save, args=(path, c)) for c in (CLAUDE, CHATGPT)]
    threads[0].start()
    assert writing.wait(5)
    threads[1].start()
    threads[1].join(0.1)
    assert len(loads) == 1
    let_go.set()
    for t in threads:
        t.join(5)
    assert prefer.read(path) == CHATGPT


# ---- 走哪條路：選擇 × 入口 ----

USES = ["text", "image", "followup", "items", "fx"]


@pytest.mark.parametrize("use", USES)
@pytest.mark.parametrize("first", [CLAUDE, CHATGPT, UNREADABLE, None])
def test_who_is_asked(make, tmp_path, first, use):  # noqa: F811
    """第一家都答得出來：誰被問、問幾次。"""
    env = make()  # noqa: F811
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    call, output, kind = entrances(env.ex, path)[use]
    good = (0, stream(LOW, {**ok_result("x"), "structured_output": output}), b"")
    env.run.sub, env.run.api = [good], [good]
    gpt = with_backup(env.ex, output)
    under(first, call)
    if first == CHATGPT and use in ("text", "image", "followup"):
        assert gpt.asked == [(MODEL, kind)] and env.run.modes() == []
    else:
        assert gpt.asked == [] and env.run.modes() == ["sub" if first == CLAUDE else "api"]
    # 沒開給 ChatGPT 的入口不另外通知；讀不到、漏設才通知
    assert env.notes.sent == ([] if first in (CLAUDE, CHATGPT) else [notify.msg_prefer_unreadable(None)])


@pytest.mark.parametrize("use", USES)
def test_chatgpt_fails_then_api(make, tmp_path, use):  # noqa: F811
    env = make()  # noqa: F811
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    call, output, _ = entrances(env.ex, path)[use]
    env.run.api = [(0, stream({**ok_result("x"), "structured_output": output}), b"")]
    gpt = with_backup(env.ex, BOOM)
    under(CHATGPT, call)
    assert env.run.modes() == ["api"] and len(gpt.asked) == (use in PRIMARY_MODELS)


def test_untested_model_goes_straight_to_api(env):  # noqa: F811
    gpt = with_backup(env.ex, model="gpt-other")
    assert go(env) == "api" and gpt.asked == [] and env.run.modes() == ["api"] and env.notes.sent == []


@pytest.mark.parametrize("first", [CLAUDE, CHATGPT, UNREADABLE, None])
def test_choice_is_ignored_without_credentials(env, first):  # noqa: F811
    assert go(env, first) == "sub" and env.run.modes() == ["sub"] and env.notes.sent == []


def test_unset_is_logged_as_a_bug(env, caplog):  # noqa: F811
    with_backup(env.ex)
    assert go(env, UNREADABLE) == "api"
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]
    assert go(env, None) == "api"
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def test_slow_chatgpt_asks_api_at_half_time(env, short):  # noqa: F811
    gpt = with_backup(env.ex, hang)
    assert go(env, timeout=0.4) == "api"
    assert gpt.left[0] == pytest.approx(0.4, abs=0.05) and env.run.calls[0][1] == pytest.approx(0.2, abs=0.05)
    assert env.notes.sent == [notify.msg_paid_api("太慢", 1, None)]


def test_chatgpt_wins_after_api_started(env, short):  # noqa: F811
    async def late():
        await asyncio.sleep(0.3)
        return intent("chat", description="慢")
    with_backup(env.ex, late)
    env.run.api = [hang]
    assert go(env, timeout=0.4) == "慢" and env.run.modes() == ["api"] and env.notes.sent == []


# ---- 不碰 Claude 訂閱：不讀權杖檔、llm_route 不讀不寫 ----

@pytest.fixture
def guarded(env, monkeypatch):  # noqa: F811
    """訂閱權杖、額度路由一碰就記下來（有些地方會吞例外，只丟錯看不出來）。"""
    touched = []

    def trap(name):
        def hit(*a, **k):
            touched.append(name)
            raise AssertionError(f"碰了 {name}")
        return hit
    monkeypatch.setattr(claude_cli, "read_token", trap("read_token"))
    monkeypatch.setattr(env.ex.route, "choose", trap("choose"))
    monkeypatch.setattr(env.ex.route, "apply", trap("apply"))
    before = env.state()
    yield env
    assert touched == [] and env.state() == before and "sub" not in env.run.modes()


GPT_FAILS = {"逾時": SLOW, "太慢": stuck, "出錯": BOOM, "不合格式": NOPE, "暫停": PAUSED, "401": REFUSED, "登入失效": DEAD}
API_WAYS = {"成功": ([], None), "出錯": ([CRASH], "cli"), "逾時": ([SLOW], "timeout"), "不合格式": ([MISSING_FIELD], "schema"),
            "不是 JSON": ([BAD_FORMAT], "schema"), "金鑰不見": ([], "token"), "沒設金鑰": ([], "token")}


@pytest.mark.parametrize("api", API_WAYS)
@pytest.mark.parametrize("gpt", [*GPT_FAILS, "讀不到", "漏設"])
def test_never_touches_the_subscription(guarded, short, gpt, api):  # noqa: F811
    env, (answers, code) = guarded, API_WAYS[api]  # noqa: F811
    env.run.api = list(answers)
    if api == "金鑰不見":
        env.key_file.unlink()
    if api == "沒設金鑰":
        env.ex.api_key_file = ""
    with_backup(env.ex, GPT_FAILS.get(gpt, BOOM))
    got = go(env, {"讀不到": UNREADABLE, "漏設": None}.get(gpt, CHATGPT), timeout=0.2 if gpt == "太慢" else 20)
    if code is None:
        assert got == "api"
    else:                                                  # 都失敗：丟 API 的錯，worker 照它決定重試或走規則
        assert got.code == code and not isinstance(got, NotSent) and "server_error" not in got.detail
    assert env.run.modes() == ["api"] * (code != "token")
    assert "秘密" not in "".join(env.notes.sent)


def test_real_client_pause_and_401(guarded, box):  # noqa: F811
    """真的 client：401 由登入那邊通知，「會花錢」另一則；額度用完後暫停中不再送，照樣走 API。"""
    env = guarded  # noqa: F811
    box.write()
    used_up = httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}})
    chat = Chat(box, httpx.Response(401, json={}), used_up)
    env.ex.backup = Backup(chat.client, MODEL, BACKUP_MODELS, PRIMARY_MODELS)
    assert go(env) == "api" and len(box.notices) == 1 and "401" in box.notices[0]
    assert len(env.notes.sent) == 1 and "會花錢" in env.notes.sent[0]
    for _ in range(3):
        assert go(env) == "api"
    assert len(chat.requests) == 2 and len(env.notes.sent) == 1


# ---- 通知 ----

def test_paid_notice_hourly_with_reason_count_link(env, clock):  # noqa: F811
    url = "https://x/admin"
    env.ex.usage = UsageRecorder(env.db, AlertConfig(admin_url=url), env.notes)
    with_backup(env.ex, *[PAUSED] * 11, SLOW)
    for _ in range(10):
        assert go(env) == "api"
    assert env.notes.sent == [notify.msg_paid_api("ChatGPT 暫停使用中", 1, url)]
    assert all(s in env.notes.sent[0] for s in ("暫停使用中", "Anthropic API", "會花錢", url)) and "共" not in env.notes.sent[0]
    clock.now += 3599
    go(env)
    assert len(env.notes.sent) == 1
    clock.now += 1
    go(env)
    assert env.notes.sent[1:] == [notify.msg_paid_api("逾時沒回應", 11, url)] and "共 11 次" in env.notes.sent[1]
    assert USER_TEXT not in "".join(env.notes.sent)
    assert "共 2 次" in notify.msg_paid_api("太慢", 2, None)


def test_unusable_api_answer_was_paid_too(env, clock):  # noqa: F811
    with_backup(env.ex, NOPE)
    env.run.api = [MISSING_FIELD]
    assert go(env).code == "schema" and env.notes.sent == [notify.msg_paid_api("回的內容不能用", 1, None)]


def test_both_failed_is_told_once(env, clock):  # noqa: F811
    with_backup(env.ex, BOOM, BOOM)
    env.run.api = [CRASH, SLOW]
    go(env)
    assert env.notes.sent == [notify.msg_api_failed("other")]          # API 自己說過了
    go(env)
    assert env.notes.sent[1:] == [notify.msg_model_failed("timeout", 1)]


def test_missing_key_is_told_once(env, clock):  # noqa: F811
    env.key_file.unlink()
    with_backup(env.ex, BOOM)
    go(env)
    assert env.notes.sent == [notify.msg_api_failed("key")]


def test_unreadable_notice_hourly(env, clock):  # noqa: F811
    with_backup(env.ex)
    for wait in (3599, 1, 0):
        assert go(env, UNREADABLE) == "api"
        clock.now += wait
    assert env.notes.sent == [notify.msg_prefer_unreadable(None)] * 2
    assert "會花錢" in env.notes.sent[0] and "https://x" in notify.msg_prefer_unreadable("https://x")


def test_without_an_admin_page_the_notice_does_not_point_to_it():
    """沒有後台網址的程式：不叫人去看用量；開關檔讀不到時說在哪裡換、可能是哪個設定錯。"""
    assert notify.msg_backup_used(True, 1, None).endswith("照常可以記帳。")
    assert notify.msg_paid_api("太慢", 1, None).endswith("會花錢。")
    assert notify.msg_prefer_unreadable(None).endswith(
        "麻煩到分帳後台重選一次；重選後還是收到，就是 LLM_PREFER_FILE 的路徑不對。")
    assert notify.msg_prefer_unreadable("https://x").endswith("麻煩到後台重選一次：https://x")


def test_unreadable_and_api_fails(env, clock):  # noqa: F811
    with_backup(env.ex)
    env.run.api = [SLOW]
    assert go(env, UNREADABLE).code == "timeout"
    assert env.notes.sent == [notify.msg_prefer_unreadable(None), notify.msg_model_failed("timeout", 1)]


@pytest.mark.parametrize("backup", [False, True])
def test_unsupported_picture_costs_nothing_and_says_nothing(make, tmp_path, backup):  # noqa: F811
    """ISS-0043：沒有叫 API，不能說 API 呼叫失敗。"""
    env, path = make("api"), tmp_path / "x.gif"  # noqa: F811
    path.write_bytes(b"GIF89a")
    if backup:
        with_backup(env.ex, NotSent("cli", "不支援的圖片格式"))
    with pytest.raises(ExtractorError) as exc:
        under(CHATGPT, lambda: env.ex.extract([path], "", [], "m1", CommandConstraints(), 20))
    assert exc.value.code == "cli" and not isinstance(exc.value, NotSent)
    assert env.run.modes() == [] and env.notes.sent == []


# ---- 整則用到底：每次叫模型的當下就把開關換掉，同一則後面幾次還是舊的 ----

@pytest.fixture
def ready(bot):
    bot.setup_roster()
    return bot


class Seen(list):
    """每次叫模型時的選擇；叫完就把開關檔換成另一個。"""

    def __init__(self, bot, fake):
        self.path = bot.client.app_state.settings.llm_prefer_file
        bot.client.app_state.worker.prefer_file = self.path
        prefer.save(self.path, CLAUDE)
        for name in ("extract", "extract_text", "extract_items", "extract_fx", "extract_receipt_followup"):
            setattr(fake, name, self.watched(getattr(fake, name)))

    def watched(self, real):
        async def call(*a, **k):
            now = prefer.CURRENT.get()
            self.append(now)
            prefer.save(self.path, CHATGPT if now == CLAUDE else CLAUDE)
            return await real(*a, **k)
        return call


def upload(bot, mid):
    post_events(bot.client, [image_at(f"I{mid}", mid)])
    bot.drain()


def test_photo_retry_and_items_use_the_same_choice(ready, fake_extractor):
    upload(ready, "501")
    seen = Seen(ready, fake_extractor)
    fake_extractor.results = [ExtractorError("schema", "x"), result(no_total())]
    fake_extractor.items_results = [nine()]
    assert "#1" in ready.send("平分，都是台幣", quoted="501")
    assert seen == [CLAUDE] * 3
    fake_extractor.text_results = [DINNER]
    ready.send("晚餐 300 全部分")
    assert seen[3:] == [CHATGPT]                           # 下一則用新的


def test_second_understanding_uses_the_same_choice(ready, fake_extractor):
    ready.send("晚餐 120 全部分")
    seen = Seen(ready, fake_extractor)
    fake_extractor.text_results = [intent(amount="200", description="宵夜")] * 2
    assert "#2" in ready.send("宵夜 200 全部分", quoted=last_id(ready))
    assert seen == [CLAUDE] * 2


def test_receipt_answer_reads_again_for_its_own_message(ready, fake_extractor):
    seen = Seen(ready, fake_extractor)
    mismatch(ready, fake_extractor)
    fake_extractor.followup_results = [follow(portion("230", "m1"), portion("150", "m2"), rest_=NONE_LEFT)]
    assert long_press(ready, "M 改 150").startswith("✅ #1")
    assert seen == [CLAUDE, CHATGPT]


def test_text_answer_and_fx(ready, fake_extractor):
    seen = Seen(ready, fake_extractor)
    qid = question(ready, fake_extractor)
    fake_extractor.text_results = [DINNER]
    reply(ready, "A1", "300", qid)
    upload(ready, "700")
    fake_extractor.fx_results = [fxr()]
    ready.send("匯率", quoted="700")
    assert seen == [CLAUDE, CHATGPT, CLAUDE]


def test_web_items_use_the_same_choice(ready, fake_extractor):
    assert book(ready, fake_extractor) == 1
    seen = Seen(ready, fake_extractor)
    fake_extractor.items_results = [ExtractorError("schema", "x"), items_read()]
    assert ready.client.portal.call(ready.client.app_state.worker.read_items, GROUP, 1) == "done"
    assert seen == [CLAUDE] * 2


def test_restarted_message_uses_the_new_choice(ready, fake_extractor):
    seen, worker = Seen(ready, fake_extractor), ready.client.app_state.worker

    async def crash(*a, **k):
        assert prefer.CURRENT.get() == CLAUDE
    worker._run_intent = crash
    ready.send("晚餐 300 全部分")
    del worker._run_intent
    assert seen == []
    prefer.save(seen.path, CHATGPT)
    fake_extractor.text_results = [DINNER]
    restart(ready)
    assert seen == [CHATGPT] and len(ready.rows("SELECT * FROM expenses")) == 1


def test_choice_does_not_leak_out_of_the_message(ready, fake_extractor):
    Seen(ready, fake_extractor)
    worker, left = ready.client.app_state.worker, []

    async def run():
        await worker.drain()
        left.append(prefer.CURRENT.get())
    fake_extractor.text_results = [DINNER]
    post_events(ready.client, [cmd_event("T9", "晚餐 300 全部分")])
    ready.client.portal.call(run)
    assert left == [UNSET]
