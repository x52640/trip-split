"""Claude 不行或太慢時改問 ChatGPT（openai-fallback 規格 §5.1～5.8、§5.13、§5.18）。
claude 是假的（替換 _run 或假腳本）、ChatGPT 也是假的，不連網；時限用零點幾秒。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import sys
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import notify
from app.extractor import ExtractorError, claude_cli, prefer
from app.extractor.base import CommandConstraints
from app.extractor.claude_cli import BACKUP_MODELS, PRIMARY_MODELS, Backup, ClaudeCliExtractor
from app.extractor.openai_client import NotSent
from app.usage import AlertConfig, UsageRecorder

from . import test_quota_route as quota_tests
from . import test_usage as usage_tests
from .conftest import JPEG, image_at, intent, post_events, receipt, result
from .test_openai_auth import box, until  # noqa: F401 — box 是 fixture
from .test_openai_client import Chat, answered
from .test_quota_route import LOW, USER_TEXT, err_result, ok_result, stream

MODEL = "gpt-6.2-sol"
BOOM = ExtractorError("cli", "HTTP 500 server_error")
SLOW = ExtractorError("timeout", "超過 20.0 秒")
REJECTED = (1, stream(err_result("You've hit your limit")), b"")
CRASH = (1, stream(err_result("Internal server error")), b"")
DURING = (0, stream({"type": "result", "subtype": "error_during_execution", "is_error": False}), b"")
BAD_FORMAT = (0, stream({"type": "result", "subtype": "success", "is_error": False, "result": "嗨"}), b"")
MISSING_FIELD = (0, stream({**ok_result("x"), "structured_output": {"nope": 1}}), b"")
TOOL = (0, stream({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
                  ok_result("x")), b"")


class GPT:
    """假的 ChatGPT client：answers 依序用（dict、例外、async callable），用完就回「備援」。"""

    def __init__(self, *answers):
        self.answers, self.asked, self.left = list(answers), [], []

    async def ask(self, model, system_prompt, schema, make_stdin, timeout, kind):
        self.asked.append((model, kind))
        self.left.append(timeout)
        got = self.answers.pop(0) if self.answers else intent("chat", description="備援")
        if callable(got):
            got = await got()
        if isinstance(got, Exception):
            raise got
        return got


async def hang():
    await asyncio.sleep(30)


def with_backup(ex, *answers, model=MODEL) -> GPT:
    gpt = GPT(*answers)
    ex.backup = Backup(gpt, model, BACKUP_MODELS, PRIMARY_MODELS)
    return gpt


@pytest.fixture(autouse=True)
def claude_first():
    """這個檔測「先用 Claude」；先用 ChatGPT 在 test_prefer.py。"""
    mark = prefer.CURRENT.set(prefer.CLAUDE)
    yield
    prefer.CURRENT.reset(mark)


@pytest.fixture
def make(tmp_path, monkeypatch):
    """→ 新的 test_quota_route.Env；mode：routed（訂閱＋API）／subscription／api。"""
    made = []

    def build(mode="routed"):
        made.append(1)
        home = tmp_path / str(len(made))
        home.mkdir()
        env = quota_tests.Env(home, monkeypatch)
        if mode == "subscription":
            env.ex.route = None
        env.ex._api_only = mode == "api"
        return env
    return build


@pytest.fixture
def env(make):
    return make()


@pytest.fixture
def short(monkeypatch):
    """時限只有零點幾秒也照樣起子程序、照樣用 API 重做。"""
    monkeypatch.setitem(ClaudeCliExtractor._attempt.__kwdefaults__, "min_start", 0)
    monkeypatch.setattr(claude_cli, "REDO_MIN_SEC", 0)


class Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(claude_cli, "time", c)
    return c


# ---- Claude 每一種出口：有沒有問、丟的錯跟今天一樣 ----

def no_token(env):
    env.token_file.unlink()


def no_key(env):
    env.key_file.unlink()


def no_sandbox(env):
    env.ex.sandbox_root.write_text("這裡是檔案，建不了目錄")


def ask_help(env):
    env.ex._optional = None


EXITS = {   # 名字: (模式, 訂閱回什麼, API 回什麼, 其他準備, 時限, 要不要問備援, 丟的 code)
    "訂閱被拒，API 也失敗": ("routed", [REJECTED], [CRASH], None, 20, True, "cli"),
    "訂閱被拒，API 逾時": ("routed", [REJECTED], [SLOW], None, 20, True, "timeout"),
    "訂閱被拒，剩不到 10 秒不重做": ("routed", [REJECTED], [], None, 8, True, "cli"),
    "權杖檔讀不到，剩不到 10 秒": ("routed", [], [], no_token, 8, True, "token"),
    "沒設 API 金鑰時訂閱被拒": ("subscription", [REJECTED], [], None, 20, True, "cli"),
    "沒設 API 金鑰時權杖檔讀不到": ("subscription", [], [], no_token, 20, True, "token"),
    "金鑰檔讀不到": ("api", [], [], no_key, 20, True, "token"),
    "伺服器錯": ("routed", [CRASH], [], None, 20, True, "cli"),
    "沒有 result": ("routed", [(1, b"", b"boom")], [], None, 20, True, "schema"),
    "error_during_execution": ("routed", [DURING], [], None, 20, True, "schema"),
    "error_during_execution（只用訂閱）": ("subscription", [DURING], [], None, 20, True, "schema"),
    "error_during_execution（只用 API）": ("api", [], [DURING], None, 20, True, "schema"),
    "逾時": ("routed", [SLOW], [], None, 20, True, "timeout"),
    "--help 失敗": ("routed", [(1, b"", b"")], [], ask_help, 20, True, "cli"),
    "--help 缺旗標": ("routed", [(0, b"--print", b"")], [], ask_help, 20, True, "cli"),
    "用了不准的工具": ("routed", [TOOL], [], None, 20, True, "cli"),
    "沒讀輸入就死掉": ("routed", [BrokenPipeError("斷了")], [], None, 20, True, None),
    "建不了暫存目錄": ("routed", [], [], no_sandbox, 20, True, None),
    "有回，不是 JSON": ("routed", [BAD_FORMAT], [], None, 20, False, "schema"),
    "有回，缺欄位": ("routed", [MISSING_FIELD], [], None, 20, False, "schema"),
    "時間不夠沒啟動": ("routed", [], [], None, 0.8, False, "timeout"),
}


@pytest.mark.parametrize("name", EXITS)
def test_every_exit(make, name):
    mode, sub, api, prepare, timeout, asked, code = EXITS[name]

    def once(*answers, backup=True):
        env = make(mode)
        env.run.sub, env.run.api = list(sub), list(api)
        if prepare:
            prepare(env)
        gpt = with_backup(env.ex, *answers) if backup else GPT()
        try:
            return env.go(timeout), gpt, env
        except Exception as exc:   # noqa: BLE001
            return exc, gpt, env

    today, _, before = once(backup=False)
    both, gpt, after = once(BOOM)
    if name != "建不了暫存目錄":                            # 那個錯誤訊息有每次不同的路徑
        assert str(both) == str(today)
    assert type(both) is type(today) and getattr(today, "code", None) == code
    assert getattr(both, "code", None) == code and len(gpt.asked) == asked
    # 兩邊都失敗：舊的通知跟今天一樣多；真的問了備援才多一則
    assert after.notes.sent == before.notes.sent + [notify.msg_backup_failed(BOOM.detail)] * asked
    saved, gpt, _ = once()
    assert (saved == "備援") if asked else (saved.code == code and gpt.asked == [])


def test_unsupported_picture_is_not_asked(env, tmp_path):
    gpt, path = with_backup(env.ex), tmp_path / "x.gif"
    path.write_bytes(b"GIF89a")
    with pytest.raises(ExtractorError) as exc:
        asyncio.run(env.ex.extract([path], "", [], "m1", CommandConstraints(), 20))
    assert exc.value.code == "cli" and gpt.asked == []


def test_rejected_then_api_works_does_not_ask(env):
    gpt = with_backup(env.ex)
    env.run.sub.append(REJECTED)
    assert env.go() == "api" and gpt.asked == []


def test_backup_bad_format_too_keeps_the_claude_error(env):
    with_backup(env.ex, {"nope": "秘密"})
    env.run.sub.append(CRASH)
    with pytest.raises(ExtractorError) as exc:
        env.go()
    assert exc.value.code == "cli" and notify.msg_backup_failed("回的內容不能用") in env.notes.sent
    assert "秘密" not in "".join(env.notes.sent)


# ---- 哪些入口 ----

FX = {"is_exchange_receipt": False, "from_currency": None, "from_amount": None, "to_currency": None, "to_amount": None,
      "printed_rate": None, "printed_rate_direction": None, "fee": None, "date": None, "merchant": None,
      "confidence": "high"}
ITEMS = {"is_receipt": True, "total": "5", "subtotal": None, "discount": None, "service_charge": None, "tax": None,
         "tax_included": None, "rounding": None, "items": [{"name": "茶", "amount": "5"}]}


def entrances(ex, path):
    no = CommandConstraints()
    return {
        "text": (lambda: ex.extract_text(USER_TEXT, [], "m1", "2027-01-15", 20), intent("chat"), "text"),
        "image": (lambda: ex.extract([path], "", [], "m1", no, 20), result(receipt()), "image"),
        "followup": (lambda: ex.extract_receipt_followup([receipt()], "", [], "m1", no, [], 20),
                     {k: v for k, v in result().items() if k != "receipts"}, "image"),
        "items": (lambda: ex.extract_items(path, 20), ITEMS, "image"),
        "fx": (lambda: ex.extract_fx(path, 20), FX, "fx"),
    }


@pytest.mark.parametrize("use", ["text", "image", "followup", "items", "fx"])
def test_which_entrances_have_a_backup(make, tmp_path, use):
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    env = make()
    env.run.sub.append(CRASH)
    call, output, kind = entrances(env.ex, path)[use]
    gpt = with_backup(env.ex, output)
    if use == "fx":
        with pytest.raises(ExtractorError):
            asyncio.run(call())
        assert gpt.asked == []
    else:
        asyncio.run(call())
        assert gpt.asked == [(MODEL, kind)]


def test_untested_model_is_never_asked(env):
    gpt = with_backup(env.ex, model="gpt-other")
    env.run.sub.append(CRASH)
    with pytest.raises(ExtractorError):
        env.go()
    assert gpt.asked == [] and env.notes.sent == [notify.msg_model_failed("cli", 1)]


@pytest.mark.parametrize("model", [None, "gpt-other"])
def test_without_a_backup_no_extra_task(make, model):
    env = make("subscription")
    if model:
        with_backup(env.ex, model=model)

    async def main():
        me = asyncio.current_task()

        async def look():
            assert asyncio.current_task() is me and asyncio.all_tasks() == {me} and env.ex.tasks == set()
            return 0, stream(ok_result("今天")), b""
        env.run.sub.append(look)
        assert (await env.call()).description == "今天"
    asyncio.run(main())


# ---- 一半時限 ----

def test_slow_help_counts_and_the_backup_still_gets_half(make):
    env = make("subscription")
    env.ex._optional = None
    gpt = with_backup(env.ex)
    env.run.sub.append(hang)
    start = time.monotonic()
    assert env.go(0.6) == "備援"
    assert 0.25 < time.monotonic() - start < 0.55 and gpt.left[0] == pytest.approx(0.3, abs=0.1)
    assert len(env.run.calls) == 1                         # 還停在 --help


def test_help_cannot_outlive_the_deadline(make):
    """沒有備援也一樣：--help 用完時間就算逾時。"""
    env = make("subscription")
    env.ex._optional = None
    env.run.sub.append(hang)
    start = time.monotonic()
    with pytest.raises(ExtractorError) as exc:
        env.go(0.2)
    assert exc.value.code == "timeout" and time.monotonic() - start < 1


# ---- 寫額度狀態那一段不能被打斷 ----

def slow_apply(env, monkeypatch) -> tuple[threading.Event, threading.Event]:
    """寫狀態的那一步卡住：（已經開始, 放行）。"""
    began, go, real = threading.Event(), threading.Event(), env.ex.route.apply

    def apply(obs, now):
        began.set()
        assert go.wait(5)
        return real(obs, now)
    monkeypatch.setattr(env.ex.route, "apply", apply)
    return began, go


def switched_once_without_redo(env) -> None:
    assert env.state()["mode"] == "api" and env.run.modes() == ["sub"]
    assert len([n for n in env.notes.sent if "訂閱額度用完被拒絕" in n]) == 1


def test_beaten_while_saving_the_route(env, short, monkeypatch):
    began, go = slow_apply(env, monkeypatch)
    env.run.sub.append(REJECTED)
    with_backup(env.ex)

    async def main():
        assert (await env.call(0.6)).description == "備援" and began.is_set()
        assert env.ex.tasks                                # 還在寫，沒有等它
        asyncio.get_running_loop().call_later(0.05, go.set)
        await env.ex.settle()
        assert not env.ex.tasks
    asyncio.run(main())
    switched_once_without_redo(env)


@pytest.mark.parametrize("backup", [False, True])
def test_shutdown_while_saving_the_route(env, monkeypatch, backup):
    began, go = slow_apply(env, monkeypatch)
    env.run.sub.append(REJECTED)
    gpt = with_backup(env.ex) if backup else GPT()

    async def main():
        job = asyncio.create_task(env.call(20))
        await until(began.is_set)
        job.cancel()
        asyncio.get_running_loop().call_later(0.05, go.set)
        with pytest.raises(asyncio.CancelledError):
            await job
    asyncio.run(main())
    switched_once_without_redo(env)
    assert gpt.asked == []


def test_trial_beaten_waits_30_minutes(env, short):
    env.set_api(-10)
    env.run.sub.append(hang)
    gpt = with_backup(env.ex)
    assert env.go(0.4) == "備援" and env.run.modes() == ["sub"]
    assert env.state()["mode"] == "api" and quota_tests.close(env.retry_in(), 1800)
    assert env.go() == "api" and env.run.modes() == ["sub", "api"] and len(gpt.asked) == 1


# ---- 通知 ----

def fail_then_backup(env, how=CRASH) -> None:
    env.run.sub.append(how)
    assert env.go() == "備援"


def test_used_notice_hourly_with_count_and_link(env, clock, caplog):
    caplog.set_level(logging.INFO, logger="app.extractor.claude_cli")
    env.ex.usage = UsageRecorder(env.db, AlertConfig(admin_url="https://x/admin"), env.notes)
    with_backup(env.ex)
    fail_then_backup(env)
    assert env.notes.sent == [notify.msg_backup_used(False, 1, "https://x/admin")]
    assert "出錯" in env.notes.sent[0] and "https://x/admin" in env.notes.sent[0] and "共" not in env.notes.sent[0]
    clock.now += 3599
    fail_then_backup(env)
    fail_then_backup(env)
    assert len(env.notes.sent) == 1
    clock.now += 1
    fail_then_backup(env, SLOW)
    assert env.notes.sent[1:] == [notify.msg_backup_used(True, 3, "https://x/admin")]
    assert "太慢" in env.notes.sent[1] and "共 3 次" in env.notes.sent[1]
    clock.now += 3600
    fail_then_backup(env)
    assert env.notes.sent[2:] == [notify.msg_backup_used(False, 1, "https://x/admin")]
    used = [r.getMessage() for r in caplog.records if "用了備援" in r.getMessage()]
    assert len(used) == 5 and used[0] == "用了備援 ChatGPT 入口=text 原因=出錯" and used[3].endswith("太慢")
    assert USER_TEXT not in caplog.text + "".join(env.notes.sent)


def test_used_notice_counts_from_two():
    assert "共 2 次" in notify.msg_backup_used(False, 2, None) and "共" not in notify.msg_backup_used(False, 1, None)


def test_slow_reason_when_claude_never_answered(env, short):
    with_backup(env.ex)
    env.run.sub.append(hang)
    env.go(0.4)
    assert env.notes.sent == [notify.msg_backup_used(True, 1, None)]


def test_rescued_calls_are_not_counted_as_model_failures(env, clock):
    with_backup(env.ex, intent("chat", description="備援"), BOOM)
    fail_then_backup(env)
    env.run.sub.append(CRASH)
    with pytest.raises(ExtractorError):
        env.go()
    assert [n for n in env.notes.sent if "模型剛剛" in n] == [notify.msg_model_failed("cli", 1)]


def test_backup_failure_notice_hourly(env, clock):
    with_backup(env.ex, BOOM, SLOW, RuntimeError(USER_TEXT))
    for wait in (3599, 1, 0):
        env.run.sub.append(CRASH)
        with pytest.raises(ExtractorError):
            env.go()
        clock.now += wait
    failed = [n for n in env.notes.sent if "改問 ChatGPT" in n]
    assert failed == [notify.msg_backup_failed("HTTP 500 server_error"), notify.msg_backup_failed("出錯了")]
    assert USER_TEXT not in "".join(env.notes.sent)


def test_backup_failed_but_claude_answered_still_notifies(env, short):
    async def late():
        await asyncio.sleep(0.4)
        return 0, stream(LOW, ok_result("慢")), b""
    with_backup(env.ex, BOOM)
    env.run.sub.append(late)
    assert env.go(0.6) == "慢" and env.notes.sent == [notify.msg_backup_failed(BOOM.detail)]


def test_beaten_backup_is_not_a_failure(env, short):
    async def late():
        await asyncio.sleep(0.4)
        return 0, stream(LOW, ok_result("慢")), b""
    gpt = with_backup(env.ex, hang)
    env.run.sub.append(late)
    assert env.go(0.6) == "慢" and len(gpt.asked) == 1 and env.notes.sent == []


def test_401_and_pause_do_not_send_the_failure_notice(env, box):  # noqa: F811
    """真的 client：401 由登入那邊通知；額度用完那次通知，之後暫停中沒送出去就不再說。"""
    box.write()
    used_up = httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}})
    chat = Chat(box, httpx.Response(401, json={}), used_up)
    env.ex.backup = Backup(chat.client, MODEL, BACKUP_MODELS, PRIMARY_MODELS)

    def fail():
        env.run.sub.append(CRASH)
        with pytest.raises(ExtractorError):
            env.go()
        return [n for n in env.notes.sent if "改問 ChatGPT" in n]
    assert fail() == [] and len(box.notices) == 1 and "401" in box.notices[0]
    assert len(fail()) == 1 and "usage_limit_exceeded" in env.notes.sent[-1]
    env.ex._backup_noticed.clear()
    assert len(fail()) == 1 and len(chat.requests) == 2    # 暫停中：沒送出去


def test_not_sent_is_silent(env):
    with_backup(env.ex, NotSent("cli", "登入失效了"))
    env.run.sub.append(CRASH)
    with pytest.raises(ExtractorError):
        env.go()
    assert env.notes.sent == [notify.msg_model_failed("cli", 1)]


# ---- 停掉真的子程序 ----

def test_stubborn_loser_is_killed_without_delaying_the_reply(tmp_path):
    env = usage_tests.Env(tmp_path)
    env.cli.set("sub", {**usage_tests.ok(), "sleep": 30, "stubborn": True})
    env.ex._optional = []
    answered_at = []

    async def answer():
        await until(lambda: env.cli.pid("sub"))            # 等 claude 真的跑起來
        answered_at.append(time.monotonic())
        return intent("chat", description="備援")
    with_backup(env.ex, answer)

    async def main():
        assert (await env.text(timeout=5)).description == "備援"
        assert time.monotonic() - answered_at[0] < 0.5
        os.kill(env.cli.pid("sub"), 0)                     # 還在收尾，沒有等它
        await env.ex.settle()
        await env.rec.drain(10)
    asyncio.run(main())
    with pytest.raises(ProcessLookupError):
        os.kill(env.cli.pid("sub"), 0)
    assert list(env.ex.sandbox_root.iterdir()) == []
    assert [r["outcome"] for r in usage_tests.rows(env.db)] == ["cancelled"]


def test_cancelled_while_terminating_still_kills(tmp_path):
    """請它結束、還在等的時候又被取消：直接強制結束，不能留在背景跑。"""
    async def main():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import signal, time; signal.signal(15, signal.SIG_IGN); print(1, flush=True); time.sleep(30)",
            stdout=asyncio.subprocess.PIPE, start_new_session=True)
        await proc.stdout.readline()
        job = asyncio.create_task(claude_cli.kill_tree(proc))
        await asyncio.sleep(0.05)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert await asyncio.wait_for(proc.wait(), 1) == -9
    asyncio.run(main())


def test_settle_gives_up_after_the_limit(env, caplog):
    async def main():
        await env.ex.settle()                              # 沒有東西要等
        task = asyncio.create_task(hang())
        env.ex.tasks.add(task)
        await env.ex.settle(0.05)
        assert not task.cancelling()                       # 只等、不取消
        task.cancel()
    asyncio.run(main())
    assert "沒收尾完" in caplog.text


# ---- 整條路：webhook → 帳 ----

@pytest.fixture
def settings(settings, box):  # noqa: F811
    settings.data_dir.mkdir()
    prefer.save(settings.llm_prefer_file, prefer.CLAUDE)
    return dataclasses.replace(settings, openai_credentials_file=str(box.path))


@pytest.fixture
def fake_extractor(env):
    return env.ex


@pytest.fixture
def chat(box):  # noqa: F811
    box.write()
    return Chat(box)


@pytest.fixture
def client(make_app, box, chat):  # noqa: F811
    app = make_app()
    openai = app.state.openai
    openai._transport, openai.login._now = httpx.MockTransport(chat.handler), box.clock.now
    with TestClient(app) as c:
        c.app_state = app.state
        yield c


def test_app_hooks_up_the_backup(client, env):
    openai = client.app_state.openai
    assert env.ex.backup == Backup(openai, MODEL, BACKUP_MODELS, PRIMARY_MODELS)


def test_text_and_photo_recorded_once_from_the_backup(bot, env, chat):
    bot.setup_roster()
    asked = len(chat.requests)
    chat.answers = [answered(json.dumps(intent(amount="120", description="晚餐")))]
    env.run.sub.append(CRASH)
    assert bot.send("晚餐 120").startswith("✅ #1 晚餐")
    post_events(bot.client, [image_at("I1", "500")])
    bot.drain()
    chat.answers = [answered(json.dumps(result(receipt(total="50.00"))))]
    env.run.sub.append(CRASH)
    bot.send("全部分", quoted="500")
    assert len(chat.requests) == asked + 2
    assert [r["amount_minor"] for r in bot.rows("SELECT amount_minor FROM expenses ORDER BY seq_no")] == [12000, 5000]


# ---- 先用 ChatGPT，走整個 app（其他在 test_prefer.py） ----

@pytest.fixture
def first(bot, env, chat):
    """名單好了、換成先用 ChatGPT；結束時訂閱一次都沒用到。"""
    bot.setup_roster()
    prefer.save(bot.client.app_state.settings.llm_prefer_file, prefer.CHATGPT)
    route, asked = env.state(), len(chat.requests)
    env.run.calls.clear()
    bot.asked = lambda: len(chat.requests) - asked
    yield bot
    assert "sub" not in env.run.modes() and env.state() == route


def amounts(bot) -> list[int]:
    return [r["amount_minor"] for r in bot.rows("SELECT amount_minor FROM expenses ORDER BY seq_no")]


def api_says(output) -> tuple:
    return 0, stream({**ok_result("x"), "structured_output": output}), b""


def test_chatgpt_first_records_once(first, env, chat):
    chat.answers = [answered(json.dumps(intent(amount="120", description="晚餐")))]
    assert first.send("晚餐 120").startswith("✅ #1 晚餐")
    assert amounts(first) == [12000] and first.asked() == 1 and env.run.modes() == [] and env.notes.sent == []


def test_chatgpt_first_api_takes_over_once(first, env, chat):
    chat.answers = [httpx.Response(500, json={})]
    env.run.api = [api_says(intent(amount="120", description="晚餐"))]
    first.send("晚餐 120")
    assert amounts(first) == [12000] and first.asked() == 1 and env.run.modes() == ["api"]
    assert len(env.notes.sent) == 1 and "會花錢" in env.notes.sent[0]


def test_both_failed_text_falls_back_to_rules(first, env, chat):
    chat.answers = [httpx.Response(500, json={})]
    env.run.api = [CRASH]
    first.send("晚餐 120 全部分")
    assert amounts(first) == [12000] and first.asked() == 1 and env.run.modes() == ["api"]


def test_photo_bad_format_retries_once(first, env, chat):
    """兩家都回了不合格式的 → 整個重試一次。"""
    post_events(first.client, [image_at("I1", "500")])
    first.drain()
    chat.answers = [answered('{"nope":1}'), answered(json.dumps(result(receipt(total="50.00"))))]
    env.run.api = [MISSING_FIELD]
    first.send("全部分", quoted="500")
    assert amounts(first) == [5000] and first.asked() == 2 and env.run.modes() == ["api"]


def test_photo_other_failure_is_not_retried(first, env, chat):
    post_events(first.client, [image_at("I1", "500")])
    first.drain()
    chat.answers = [httpx.Response(500, json={})]
    env.run.api = [SLOW]
    first.send("全部分", quoted="500")
    assert amounts(first) == [] and first.asked() == 1 and env.run.modes() == ["api"]


def test_missing_file_is_told_only_when_a_model_is_asked(first, env, chat):
    first.client.app_state.settings.llm_prefer_file.unlink()
    first.send("結算")                                      # 固定指令、下載圖片：不叫模型
    post_events(first.client, [image_at("I1", "500")])
    first.drain()
    assert env.notes.sent == [] and env.run.modes() == []
    env.run.api = [api_says(intent(amount="120", description="晚餐"))]
    first.send("晚餐 120")
    assert amounts(first) == [12000] and env.run.modes() == ["api"] and first.asked() == 0
    assert env.notes.sent == [notify.msg_prefer_unreadable(None)]
    assert not first.client.app_state.settings.llm_prefer_file.exists()      # 程式不自己補


def test_without_credentials_the_file_is_never_read(settings, make_app, env, fake_line, monkeypatch):
    from .conftest import Bot
    read = []
    monkeypatch.setattr(prefer, "read", lambda path: read.append(path) or prefer.CHATGPT)
    object.__setattr__(settings, "openai_credentials_file", "")
    app = make_app()
    with TestClient(app) as c:
        c.app_state = app.state
        bot = Bot(c, fake_line)
        bot.setup_roster()
        env.run.sub.append(api_says(intent(amount="120", description="晚餐")))
        bot.send("晚餐 120")
        assert app.state.openai is None and env.ex.backup is None and amounts(bot) == [12000]
    assert read == [] and "api" not in env.run.modes()
