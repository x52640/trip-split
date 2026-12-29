"""問 ChatGPT、接到 app 上（openai-fallback 規格 §5.5、§5.8、§5.11、§5.12）。OpenAI 是假的，不連網；暫停時間用假的時鐘。"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import io
import json
import plistlib
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import usage
from app.config import Settings
from app.db import Database, migrate
from app.extractor import ExtractorError
from app.extractor import openai_client as oc
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import create_app
from app.notify import Notifier
from app.usage import AlertConfig, UsageRecorder

from .conftest import JPEG
from .test_openai_auth import COMMAND, SECRETS, Notices, Tokens, blocked, box, run, until  # noqa: F401 — box 是 fixture

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["a"], "properties": {"a": {"type": "string"}}}
SAID = "晚餐三百"                                          # 使用者說的話


def ev(kind: str, **kw) -> dict:
    return {"type": f"response.{kind}", **kw}


USED = {"input_tokens": 100, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 30}}


def answered(text: str = '{"a":"x"}', used=USED) -> list:
    return [ev("created"), ev("output_text.delta", delta=text, output_index=1),
            ev("completed", response={"usage": used, "output": [
                {"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": text}]}]})]


class Stream(httpx.AsyncByteStream):
    def __init__(self, events, then=None):
        self.events, self.then = events, then

    async def __aiter__(self):
        for e in self.events:
            yield f"event: x\ndata: {json.dumps(e, ensure_ascii=False)}\n\n".encode()
        if self.then:
            await self.then()


async def hang():
    await asyncio.sleep(30)


async def cut():
    raise httpx.ReadError("access-token-0")


class Rows(list):
    submit = list.append


class Chat:
    """假的 Responses 端點＋要測的 client。answers 依序用，用完就正常回答。"""

    def __init__(self, box, *answers, tokens=None):
        self.answers, self.requests, self.rows, self.box = list(answers), [], Rows(), box
        self.login = box.login(tokens or Tokens())
        self.client = oc.ChatGPTClient(self.login, self.rows, httpx.MockTransport(self.handler))

    async def handler(self, request):
        self.requests.append(request)
        got = self.answers.pop(0) if self.answers else answered()
        if callable(got):
            got = await got()
        if isinstance(got, Exception):
            raise got
        return got if isinstance(got, httpx.Response) else httpx.Response(
            200, stream=got if isinstance(got, Stream) else Stream(got))

    async def ask(self, timeout=5.0, content=({"type": "text", "text": SAID},), make=None):
        line = json.dumps({"message": {"content": list(content)}}).encode()
        try:
            return await self.client.ask("gpt-x", "指示", SCHEMA, make or (lambda: line), timeout, "text")
        except ExtractorError as exc:
            assert not [s for s in (*SECRETS, SAID) if s in str(exc)]
            return exc

    def __call__(self, **kw):
        return run(self.ask(**kw))


def sent(got) -> bool:
    return not isinstance(got, oc.NotSent)


# ---- 送什麼、收什麼 ----

def test_request_and_usage(box):
    box.write()
    chat = Chat(box)
    group = usage.CURRENT_GROUP.set("G1")
    try:
        assert chat() == {"a": "x"}
    finally:
        usage.CURRENT_GROUP.reset(group)
    (request,) = chat.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.openai.com/v1/responses")
    assert request.headers["authorization"] == "Bearer access-token-0"
    assert json.loads(request.content) == {
        "model": "gpt-x", "instructions": "指示", "store": False, "stream": True, "reasoning": {"effort": "medium"},
        "input": [{"role": "user", "content": [{"type": "input_text", "text": SAID}]}],
        "text": {"format": {"type": "json_schema", "name": "text", "strict": True, "schema": SCHEMA}}}
    (row,) = chat.rows
    assert (row.kind, row.route, row.model, row.group_id, row.outcome) == ("text", "api", "gpt-x", "G1", "ok")
    assert (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens, row.cost_usd) \
        == (70, 5, 30, 0, None)


def test_pictures(box):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("1", (32 * 200, 32 * 151)).save(buf, "PNG")
    box.write()
    chat = Chat(box)
    pictures = [("image/jpeg", JPEG), ("image/png", buf.getvalue())]
    chat(content=[{"type": "image", "source": {"media_type": m, "data": base64.b64encode(d).decode()}}
                  for m, d in pictures])
    (message,) = json.loads(chat.requests[0].content)["input"]
    assert message["content"] == [
        {"type": "input_image", "image_url": f"data:{m};base64,{base64.b64encode(d).decode()}", "detail": detail}
        for (m, d), detail in zip(pictures, ("auto", "high"))]


@pytest.mark.parametrize("used", [None, 5, {"input_tokens": 1}, {"input_tokens": "1", "output_tokens": 1},
                                  {"input_tokens": 1, "output_tokens": 1, "input_tokens_details": {"cached_tokens": 2}}])
def test_odd_usage_does_not_hurt(box, used):
    box.write()
    chat = Chat(box, answered(used=used))
    assert chat() == {"a": "x"} and chat.rows[0].outcome == "ok" and chat.rows[0].input_tokens is None


def test_usage_without_cache_details(box):
    box.write()
    chat = Chat(box, answered(used={"input_tokens": 9, "output_tokens": 1}))
    chat()
    assert (chat.rows[0].input_tokens, chat.rows[0].cache_read_tokens) == (9, 0)


def test_failing_or_missing_recorder_does_not_hurt(box):
    box.write()
    chat = Chat(box)
    chat.client.usage = type("Broken", (), {"submit": lambda self, row: 1 / 0})()
    assert chat() == {"a": "x"}
    chat.client.usage = None
    assert chat() == {"a": "x"}


DELTA = ev("output_text.delta", delta='{"a":"x"}')


@pytest.mark.parametrize("answer, code, outcome", [
    ([DELTA], "cli", "error"),                             # 沒有 completed 就結束
    (Stream([DELTA], then=cut), "cli", "error"), (httpx.ConnectError("access-token-0"), "cli", "error"),
    (Stream([DELTA], then=hang), "timeout", "timeout"),
    ([DELTA, ev("failed", response={"error": {"code": "x", "message": "access-token-0 " + "k" * 60}})], "cli", "error"),
    ([DELTA, ev("incomplete", response={"incomplete_details": {"reason": 5}})], "cli", "error"),
    ([{"type": "error", "code": "oops", "message": "m"}], "cli", "error"),
    ([{"type": "error", "code": SAID, "message": SAID}], "cli", "error"),
    (httpx.Response(400, json={"error": {"code": "invalid_value", "message": SAID}}), "cli", "error"),
    ([5], "cli", "error"), (httpx.Response(400, text="access-token-0"), "cli", "error"),
    (httpx.Response(500, json={"error": {"message": "access-token-0"}}), "cli", "error"),
    (answered("你好"), "schema", "ok"), (answered("[1]"), "schema", "ok")])
def test_failures_after_sending(box, answer, code, outcome):
    box.write()
    chat = Chat(box, answer)
    got = chat(timeout=0.2)
    assert got.code == code and sent(got) and [r.outcome for r in chat.rows] == [outcome]
    assert len(chat.requests) == 1 and box.notices == []   # 不自動重試
    assert chat() == {"a": "x"}                            # 這些都不會觸發暫停


@pytest.mark.parametrize("events, why", [
    ([ev("incomplete", response={"usage": USED, "incomplete_details": {"reason": "max_output_tokens"}})],
     "incomplete max_output_tokens"),
    ([ev("refusal.delta", delta="不行"), ev("completed", response={"usage": USED, "output": [
        {"type": "message", "content": [{"type": "refusal", "refusal": "不行"}]}]})], "refusal")])
def test_failed_answer_still_counts_its_tokens(box, events, why):
    box.write()
    chat = Chat(box, events)
    assert chat().detail == why
    assert (chat.rows[0].outcome, chat.rows[0].input_tokens) == ("error", 70)


def test_cancelled_call_is_recorded(box):
    box.write()
    chat = Chat(box, Stream([DELTA], then=hang))

    async def main():
        task = asyncio.create_task(chat.ask(timeout=30))
        await until(lambda: chat.requests)
        task.cancel()
        await asyncio.wait({task})
        assert task.cancelled()
    run(main())
    assert [r.outcome for r in chat.rows] == ["cancelled"]


def test_401_asks_the_owner_to_log_in_again(box):
    box.write()
    chat = Chat(box, *[httpx.Response(401, json={"detail": "nope"})] * 3)
    assert [chat().code, chat().code] == ["cli", "cli"] and len(chat.requests) == 2
    assert len(box.notices) == 1 and COMMAND in box.notices[0] and "不收" in box.notices[0]
    box.clock.t += 3600
    box.write()
    chat()
    assert len(box.notices) == 2 and chat.login._dead == set()


# ---- 暫停 ----

LIMIT = "subscription_sharing_usage_limit_exceeded"


def failed(code: str) -> list:
    return [DELTA, ev("failed", response={"error": {"code": code}})]


@pytest.mark.parametrize("answer, minutes", [
    (failed(LIMIT), 30), (failed("subscription_sharing_user_not_eligible"), 30),
    (httpx.Response(429, json={"error": {"code": LIMIT}}), 30),
    (httpx.Response(403, json={"error": {"code": "subscription_sharing_user_not_eligible"}}), 30),
    (httpx.Response(429), 1), (httpx.Response(503, text="x"), 1), (failed("route_rate_limit_exceeded"), 1),
    ([{"type": "error", "code": "rate_limit_exceeded"}], 1),
    (failed("subscription_sharing_usage_unavailable"), 1), (failed("subscription_sharing_user_unavailable"), 1),
    (httpx.Response(503, stream=Stream([], then=hang)), 1)])
def test_pause_then_recover(box, answer, minutes):
    box.write()
    chat = Chat(box, answer)
    assert sent(chat(timeout=0.2))
    box.clock.t += minutes * 60 - 1
    box.write()
    got = chat()
    assert not sent(got) and got.code == "cli" and len(chat.requests) == len(chat.rows) == 1
    box.clock.t += 1
    assert chat() == {"a": "x"}


def test_shorter_pause_does_not_shorten_the_longer_one(box):
    """兩個都送出了：先回額度用完，後回 503。"""
    box.write()

    async def used_up():
        await until(lambda: len(chat.requests) == 2)
        return failed(LIMIT)

    async def busy():
        await until(lambda: chat.client.paused)
        return httpx.Response(503)
    chat = Chat(box, used_up, busy)

    async def main():
        return await asyncio.gather(chat.ask(), chat.ask())
    assert all(sent(g) for g in run(main()))
    box.clock.t += 29 * 60
    box.write()
    assert not sent(chat())


def test_pause_that_starts_while_refreshing_stops_the_call(box):
    box.write(left=-5)
    tokens, started, go = blocked()
    chat = Chat(box, tokens=tokens)

    async def main():
        task = asyncio.create_task(chat.ask())
        await until(started.is_set)
        chat.client._pause(429, LIMIT)
        go.set()
        return await task
    assert not sent(run(main())) and chat.requests == [] and chat.rows == []
    assert box.read()["access_token"] == "access-token-1"


# ---- 沒送出去 ----

def test_timeout_while_refreshing_is_not_sent_but_the_token_is_saved(box):
    box.write(left=-5)
    tokens, started, go = blocked()
    chat = Chat(box, tokens=tokens)

    async def main():
        got = await chat.ask(timeout=0.1)
        assert started.is_set() and box.read()["access_token"] == "access-token-0"
        go.set()
        await chat.client.aclose()
        return got
    got = run(main())
    assert not sent(got) and got.code == "timeout" and chat.requests == []
    assert box.read()["access_token"] == "access-token-1"


def test_not_sent(box):
    chat = Chat(box, tokens=Tokens(httpx.Response(503)))
    results = [chat()]                                     # 憑證檔不在
    box.write(left=-5)
    results.append(chat())                                 # 更新失敗
    box.write()
    results += [chat(content=[{"type": "video"}]), chat(timeout=0)]

    def bad_picture():
        raise ExtractorError("cli", "圖檔不支援")
    results.append(chat(make=bad_picture))
    assert [(sent(g), g.code) for g in results] == [(False, c) for c in ("cli", "cli", "cli", "timeout", "cli")]
    run(chat.client.aclose())
    assert not sent(chat()) and chat.requests == [] and chat.rows == []


def test_shutdown_during_the_refresh_does_not_send_the_question(box):
    box.write(left=-5)
    tokens, started, go = blocked()
    chat = Chat(box, tokens=tokens)

    async def main():
        task = asyncio.create_task(chat.ask())
        await until(started.is_set)
        closing = asyncio.create_task(chat.client.aclose())
        await asyncio.sleep(0)
        go.set()
        await closing
        return await task
    assert not sent(run(main())) and chat.requests == [] and box.read()["access_token"] == "access-token-1"


# ---- 接到 app 上 ----

ENV = {"LINE_CHANNEL_SECRET": "s", "LINE_CHANNEL_ACCESS_TOKEN": "t"}


def load(tmp_path, monkeypatch, **env) -> Settings:
    for name in ("OPENAI_CREDENTIALS_FILE", "OPENAI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / ".env"
    path.write_text("\n".join(f"{k}={v}" for k, v in {**ENV, **env}.items()))
    return Settings.load(path)


def test_settings(tmp_path, monkeypatch):
    s = load(tmp_path, monkeypatch, OPENAI_CREDENTIALS_FILE="", OPENAI_MODEL="")
    assert (s.openai_credentials_file, s.openai_model) == ("", "gpt-6.2-sol")
    s = load(tmp_path, monkeypatch, OPENAI_CREDENTIALS_FILE="/x/openai.json", OPENAI_MODEL="gpt-y")
    assert (s.openai_credentials_file, s.openai_model) == ("/x/openai.json", "gpt-y")
    with pytest.raises(ValueError, match="OPENAI_CREDENTIALS_FILE"):
        load(tmp_path, monkeypatch, OPENAI_CREDENTIALS_FILE="openai.json")


@pytest.fixture
def app_with(settings, fake_line, fake_fx):
    """→ 用這個憑證檔與 extractor 建 app。"""
    def make(path="", extractor=None):
        return create_app(dataclasses.replace(settings, openai_credentials_file=str(path)),
                          LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)))
    return make


def test_no_setting_means_no_background_work(app_with, monkeypatch):
    made = []
    monkeypatch.setattr("app.main.ChatGPTLogin", lambda *a, **kw: made.append(a))
    app = app_with()
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
    assert app.state.openai is None and made == []


def test_missing_file_does_not_stop_the_app(app_with, tmp_path):
    app = app_with(tmp_path / "no.json")
    sends = app.state.openai.login.notifier = Notices()
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        client.portal.call(until, lambda: sends)
    assert len(sends) == 1 and "憑證檔" in sends[0] and app.state.openai.login._keeper.done()


def test_shares_recorder_and_notifier_with_the_extractor(settings, app_with, tmp_path):
    migrate(settings.db_path)
    rec = UsageRecorder(Database(settings.db_path), AlertConfig(), Notifier())
    extractor = type("E", (), {"usage": rec})()
    got = app_with(tmp_path / "x", extractor).state.openai
    assert got.usage is rec and got.login.notifier is rec.notifier
    alone = app_with(tmp_path / "x").state.openai          # 沒有 extractor：自己建一組，同一個通知
    assert isinstance(alone.usage, UsageRecorder) and alone.login.notifier is alone.usage.notifier


@pytest.mark.parametrize("worker_fails", [False, True])
def test_app_shutdown_waits_for_the_token_before_closing_usage(app_with, box, monkeypatch, worker_fails):
    """worker 收尾出錯也要等權杖存好；存好才關用量。"""
    box.write(left=-5)
    tokens, started, go = blocked()
    app = app_with(box.path)
    openai, order = app.state.openai, []
    openai.login._transport, openai.login._now = tokens.transport, box.clock.now

    async def shutdown():
        await until(lambda: openai.login.closing)          # 兩邊同時開始收
        order.append("worker")
        threading.Timer(0.05, go.set).start()              # 收到一半權杖才回來
        if worker_fails:
            raise RuntimeError("壞了")

    async def drain(timeout=0):
        order.append(("用量", box.read()["access_token"]))
    monkeypatch.setattr(app.state.worker, "shutdown", shutdown)
    monkeypatch.setattr(openai.usage, "drain", drain)
    with TestClient(app) as client:
        async def start():
            asyncio.get_running_loop().create_task(openai.login.credential()).add_done_callback(lambda t: t.exception())
            await until(started.is_set)
        client.portal.call(start)
    assert order == ["worker", ("用量", "access-token-1")]


def test_token_failure_at_shutdown_still_waits_for_the_worker(app_with, box, monkeypatch):
    box.write()
    app, order = app_with(box.path), []

    async def shutdown():
        await asyncio.sleep(0.03)
        order.append("worker")

    async def broken():
        raise RuntimeError("壞了")

    async def drain(timeout=0):
        order.append("用量")
    monkeypatch.setattr(app.state.worker, "shutdown", shutdown)
    monkeypatch.setattr(app.state.openai, "aclose", broken)
    monkeypatch.setattr(app.state.openai.usage, "drain", drain)
    with TestClient(app):
        pass
    assert order == ["worker", "用量"]


def test_usage_is_written_for_real(settings, box):
    """寫得進現有的資料表（kind、route 有 CHECK）。"""
    migrate(settings.db_path)
    db = Database(settings.db_path)
    box.write()
    chat = Chat(box)
    chat.client.usage = rec = UsageRecorder(db, AlertConfig(), Notifier())

    async def main():
        await chat.ask()
        await rec.drain()
    run(main())
    with db.write() as conn:
        rows = conn.execute("SELECT kind, route, model, outcome, input_tokens, cost_usd FROM llm_usage").fetchall()
    assert [tuple(r) for r in rows] == [("text", "api", "gpt-x", "ok", 70, None)]


def test_launchd_gives_enough_time():
    plist = Path(__file__).resolve().parent.parent / "deploy" / "local.line-bot.app.plist"
    assert plistlib.loads(plist.read_bytes())["ExitTimeOut"] == 30
