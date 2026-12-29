"""後台「用哪個 AI」卡（OF-07；openai-fallback 規格 §5.14）：每家最近一次怎麼記、API、官方公告、燈號文字、畫面。
claude、ChatGPT、狀態頁都是假的，不連網；畫面用 node 跑 admin.js，配一個很小的假 DOM。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin_ai
from app.db import Database, utc_iso
from app.extractor import ExtractorError, claude_cli, openai_auth, prefer
from app.extractor.claude_cli import CHATGPT, CLAUDE, Seen
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import create_app

from .conftest import JPEG
from .test_hosts import CHANNEL, LEDGER_ID, STATIC, FakeVerifier, _admin_js
from .test_openai_auth import Tokens, box  # noqa: F401 — box 是 fixture
from .test_openai_client import Chat
from .test_openai_fallback import (  # noqa: F401 — env、make、short 是 fixture
    BOOM, CRASH, DURING, MISSING_FIELD, SLOW, env, hang, make, short, with_backup,
)
from .test_prefer import NOPE, PAUSED, REFUSED, go, under
from .test_quota_route import KEY, LOW, TOKEN, USER_TEXT, ok_result, stream

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")


# ---- 每家最近一次怎麼記 ----

@pytest.fixture
def quick(short, monkeypatch):  # noqa: F811
    """時限只有零點幾秒也照樣起子程序，先用 ChatGPT 時的付費 API 也是。"""
    monkeypatch.setattr(claude_cli.ClaudeCliExtractor._api_call, "__defaults__", (0,))


def states(ex) -> tuple:
    return tuple(ex.seen[n].state if n in ex.seen else None for n in (CLAUDE, CHATGPT))


@pytest.mark.parametrize("first, claude, gpt, want", [
    # 先用 Claude（claude＝訂閱）
    ("claude", [], [], ("ok", None)),
    ("claude", [MISSING_FIELD], [], ("ok", None)),               # 有回，只是不合格式
    ("claude", [CRASH], [], ("down", "ok")),
    ("claude", [DURING], [], ("down", "ok")),                    # 錯誤碼一樣是 schema，但 claude 自己沒跑成
    ("claude", [hang], [], ("slow", "ok")),                      # 還沒失敗就被搶先
    ("claude", [SLOW], [BOOM], ("slow", "down")),
    ("claude", [CRASH], [SLOW], ("down", "slow")),
    ("claude", [CRASH], [NOPE], ("down", "ok")),
    ("claude", [CRASH], [PAUSED], ("down", None)),               # 沒送出去
    # 先用 ChatGPT（claude＝付費 API）
    ("chatgpt", [], [], (None, "ok")),
    ("chatgpt", [], [hang], ("ok", "slow")),
    ("chatgpt", [], [BOOM], ("ok", "down")),
    ("chatgpt", [], [REFUSED], ("ok", "down")),
    ("chatgpt", [CRASH], [NOPE], ("down", "ok")),
    ("chatgpt", [SLOW], [PAUSED], ("slow", None)),
    # 讀不到選哪個：只問付費 API
    ("unreadable", [], [], ("ok", None)),
    ("unreadable", [CRASH], [], ("down", None)),
    ("unreadable", [SLOW], [], ("slow", None)),
    ("unreadable", [MISSING_FIELD], [], ("ok", None)),
])
def test_what_is_remembered(env, quick, first, claude, gpt, want):  # noqa: F811
    with_backup(env.ex, *gpt)
    env.run.sub, env.run.api = (list(claude), []) if first == "claude" else ([], list(claude))
    go(env, first, timeout=0.4)
    assert states(env.ex) == want
    assert len({s.at for s in env.ex.seen.values()}) == 1        # 同一次的兩家同時記：代答才判斷得出先後


def test_beaten_backup_is_not_remembered(env, quick):  # noqa: F811
    """備援還沒回就輸了：不記，之前記的留著。"""
    async def slow_ok():
        await asyncio.sleep(0.3)
        return 0, stream(LOW, ok_result("x")), b""
    gpt = with_backup(env.ex, hang)
    old = env.ex.seen = {CHATGPT: Seen("down", datetime(2026, 1, 1, tzinfo=UTC))}
    env.run.sub = [slow_ok]
    assert go(env, "claude", timeout=0.4) == "x" and len(gpt.asked) == 1
    assert states(env.ex) == ("ok", "down") and env.ex.seen[CHATGPT] is old[CHATGPT]


def test_not_started_is_not_remembered(env):  # noqa: F811
    with_backup(env.ex, PAUSED, PAUSED)
    assert go(env, "claude", timeout=0.5).code == "timeout"
    assert go(env, "unreadable", timeout=0.5).code == "timeout"
    assert env.run.calls == [] and env.ex.seen == {}


def test_missing_key_counts_as_down(env):  # noqa: F811
    with_backup(env.ex)
    env.key_file.unlink()
    assert go(env, "unreadable").code == "token" and states(env.ex) == ("down", None)


@pytest.mark.parametrize("answer, want", [([], "ok"), ([CRASH], "down")])
def test_entrance_without_a_backup_is_remembered(env, tmp_path, answer, want):  # noqa: F811
    """換匯只問 Claude，照樣記。"""
    path = tmp_path / "a.jpg"
    path.write_bytes(JPEG)
    with_backup(env.ex)
    env.run.sub = answer
    try:
        under("claude", lambda: env.ex.extract_fx(path, 20))
    except ExtractorError:
        pass
    assert states(env.ex) == (want, None)


@pytest.mark.parametrize("first", ["claude", "chatgpt", "unreadable"])
def test_cancelled_is_not_remembered(env, first):  # noqa: F811
    with_backup(env.ex, hang)
    env.run.sub = env.run.api = [hang]

    async def main():
        prefer.CURRENT.set(first)
        task = asyncio.create_task(env.call(20))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(main())
    assert env.ex.seen == {}


def test_call_json_is_remembered(env):  # noqa: F811
    async def main():
        await env.ex.call_json("m", "p", {}, lambda: b"", 20, "text")
    asyncio.run(main())
    assert env.run.modes() == ["sub"] and states(env.ex) == ("ok", None)


# ---- 登入失效 ----

def test_login_failed(box):  # noqa: F811
    login = box.login(Tokens(httpx.Response(400, json={"error": "invalid_grant"})))
    assert login.failed() and box.notices == []                  # 沒有檔；只是看，不通知
    box.path.write_text("{")
    assert login.failed()
    box.write(expires_at="亂寫")
    assert login.failed()
    box.write(left=-5)
    assert not login.failed()                                    # 過期了但還能更新：不算
    with pytest.raises(openai_auth.Fail):
        asyncio.run(login.credential())
    assert login.failed()                                        # 更新權杖不能用了
    box.write(refresh_token="refresh-token-9")
    assert not login.failed()                                    # 重新登入就好了


def test_401_means_login_failed_until_it_works_again(box):  # noqa: F811
    box.write()
    chat = Chat(box, httpx.Response(401, json={}), httpx.Response(500, json={}))
    chat()
    assert chat.login.failed()
    chat()
    assert chat.login.failed()                                   # 500 說不準登入好了沒
    assert chat() == {"a": "x"} and not chat.login.failed()
    chat.answers = [httpx.Response(401, json={})]
    chat()
    box.write(access_token="access-token-9")
    assert not chat.login.failed()                               # 換了檔


# ---- 後台 API ----

@pytest.fixture
def settings(settings, box):  # noqa: F811
    settings.data_dir.mkdir()
    prefer.save(settings.llm_prefer_file, "claude")
    return dataclasses.replace(settings, liff_ledger_id=LEDGER_ID, line_login_channel_id=CHANNEL,
                               openai_credentials_file=str(box.path))


@pytest.fixture
def make_client(settings, fake_line, fake_fx, env, box):  # noqa: F811
    box.write()
    opened = []

    def build(settings=settings):
        app = create_app(settings, LineClient("t", transport=httpx.MockTransport(fake_line.handler)), start_worker=False,
                         extractor=env.ex, fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)),
                         liff_verifier=FakeVerifier())
        app.state.claude_status.transport = httpx.MockTransport(lambda r: pytest.fail("不該去抓公告"))
        if app.state.openai:
            app.state.openai.login._now = box.clock.now
        client = TestClient(app)
        client.__enter__()
        client.app_state = app.state
        opened.append(client)
        return client
    yield build
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture
def web(make_client):
    return make_client()


def ask(web, action="list", token="tok-admin", **kw):
    return web.post("/liff/api/admin", json={"idToken": token, "action": action, **kw})


def add_usage(settings, *rows) -> None:
    """rows：(幾小時前, model, outcome)。"""
    with Database(settings.db_path).write() as conn:
        conn.executemany("INSERT INTO llm_usage (at, kind, route, model, outcome) VALUES (?, 'text', 'api', ?, ?)",
                         [(utc_iso(datetime.now(UTC) - timedelta(hours=h)), m, o) for h, m, o in rows])


def test_view(web, settings, env):  # noqa: F811
    ai = ask(web).json()["ai"]
    assert ai.pop("as_of")
    nothing = {"today": 0, "state": None, "at": None}
    assert ai == {"prefer": "claude", "has_key": True, "paid": ["讀品項", "換匯"], "alone": ["換匯"], "usage_url": "",
                  "claude": nothing, "chatgpt": {**nothing, "login_failed": False, "paused": False}}


def test_no_credentials_no_card(make_client, settings):
    web = make_client(dataclasses.replace(settings, openai_credentials_file=""))
    before = settings.llm_prefer_file.read_bytes()
    assert ask(web).json()["ai"] is None
    assert ask(web, "prefer", value="chatgpt").status_code == 400 and settings.llm_prefer_file.read_bytes() == before
    assert ask(web, "claude_status").json() == {"text": ""}      # 沒有卡就不去抓


def test_counts_and_last_result_from_the_table(web, settings, env):  # noqa: F811
    """今天次數任何結果都算；重啟後看表裡最後一列不是 cancelled 的；記憶體有就用記憶體的。"""
    add_usage(settings, (0, "claude-x", "ok"), (0, "claude-x", "timeout"), (0, "claude-x", "cancelled"),
              (0, "gpt-6.2-sol", "ok"), (0, "gpt-6.2-sol", "error"), (0, "gpt-6.2-sol", "cancelled"),
              (0, "gpt-6.2-sol", "cancelled"), (72, "claude-x", "cancelled"), (72, "gpt-x", "cancelled"))
    ai = ask(web).json()["ai"]
    assert (ai["claude"]["today"], ai["claude"]["state"]) == (3, "slow")
    assert (ai["chatgpt"]["today"], ai["chatgpt"]["state"]) == (4, "down")
    assert datetime.now(UTC) - datetime.fromisoformat(ai["chatgpt"]["at"]) < timedelta(minutes=5)
    at = datetime(2026, 12, 29, tzinfo=UTC)
    env.ex.seen = {CLAUDE: Seen("ok", at)}
    ai = ask(web).json()["ai"]
    assert ai["claude"] == {"today": 3, "state": "ok", "at": utc_iso(at)} and ai["chatgpt"]["state"] == "down"


def test_login_and_pause_are_shown(web, box):  # noqa: F811
    openai = web.app_state.openai
    openai._pause(429, None)
    assert ask(web).json()["ai"]["chatgpt"]["paused"] is True
    box.path.write_text("壞掉")
    ai = ask(web).json()["ai"]
    assert ai["chatgpt"]["login_failed"] is True and ai["prefer"] == "claude"
    assert ask(web, "prefer", value="chatgpt").json()["ai"]["prefer"] == "chatgpt"      # 照樣能切


def test_switch_without_touching_the_database(web, settings, monkeypatch):
    monkeypatch.setattr(Database, "write", lambda self: pytest.fail("不該開寫入交易"))
    for value, name in (("chatgpt", "ChatGPT"), ("claude", "Claude")):
        got = ask(web, "prefer", value=value).json()
        assert (got["ok"], got["message"]) == (True, f"已換成先用 {name}，下一則訊息就會用。")
        assert got["ai"]["prefer"] == value == prefer.read(settings.llm_prefer_file) and "hosts" in got


def test_only_the_owner(web, settings):
    for action in ("prefer", "claude_status"):
        assert ask(web, action, token="tok-friend", value="chatgpt").status_code == 403
        assert ask(web, action, token="nope", value="chatgpt").status_code == 401
    assert prefer.read(settings.llm_prefer_file) == "claude"


@pytest.mark.parametrize("value", [None, "", "Claude", "unreadable", 1, True, ["claude"], {"a": 1}])
def test_bad_value(web, settings, value):
    assert ask(web, "prefer", value=value).status_code == 400
    assert prefer.read(settings.llm_prefer_file) == "claude"


def test_no_key_cannot_choose_chatgpt(web, settings, env):  # noqa: F811
    env.key_file.unlink()
    got = ask(web, "prefer", value="chatgpt").json()
    assert got["ok"] is False and "沒有換成" in got["message"] and "金鑰" in got["message"]
    assert got["ai"]["prefer"] == "claude" and got["ai"]["has_key"] is False
    prefer.save(settings.llm_prefer_file, "chatgpt")             # 選了之後金鑰才不見：選擇不變，切得回去
    assert ask(web).json()["ai"]["prefer"] == "chatgpt"
    assert ask(web, "prefer", value="claude").json()["ok"] is True


def test_failed_write_says_so_with_the_real_choice(web, settings, monkeypatch):
    def full(*a):
        raise OSError("磁碟滿了 /secret/path")
    prefer.save(settings.llm_prefer_file, "chatgpt")             # 另一個分頁先換過了
    monkeypatch.setattr(openai_auth.os, "replace", full)
    got = ask(web, "prefer", value="claude").json()
    assert (got["ok"], got["message"]) == (False, "沒有換成，請再試一次。") and got["ai"]["prefer"] == "chatgpt"


def test_field_that_cannot_be_written_back(web, settings):
    settings.llm_prefer_file.write_text('{"prefer": "claude", "x": "\\ud800"}')
    got = ask(web, "prefer", value="chatgpt").json()
    assert got["ok"] is False and got["ai"]["prefer"] == "claude"


def test_unreadable_file_can_be_chosen_again(web, settings):
    settings.llm_prefer_file.unlink()
    assert ask(web).json()["ai"]["prefer"] is None and not settings.llm_prefer_file.exists()
    assert ask(web, "prefer", value="claude").json()["ai"]["prefer"] == "claude"


def test_broken_statistics_still_switch(web, env, monkeypatch):  # noqa: F811
    env.ex.seen = {CLAUDE: Seen("down", datetime.now(UTC))}
    monkeypatch.setattr(admin_ai.usage_stats, "periods", lambda *a: 1 / 0)
    got = ask(web, "prefer", value="chatgpt").json()
    assert got["usage"] is None and got["ok"] is True and got["ai"]["prefer"] == "chatgpt"
    assert got["ai"]["claude"]["today"] is None and got["ai"]["claude"]["state"] == "down"


def test_untested_model_is_written_on_the_card(make_client, settings):
    web = make_client(dataclasses.replace(settings, openai_model="gpt-other"))
    ai = ask(web).json()["ai"]
    assert ai["paid"] == ai["alone"] == ["文字", "讀圖", "收據接續", "讀品項", "換匯"]


def test_usage_page_address(web, monkeypatch):
    monkeypatch.setattr(admin_ai, "CHATGPT_USAGE_URL", "https://example.com/usage")
    assert ask(web).json()["ai"]["usage_url"] == "https://example.com/usage"


def test_nothing_private_in_the_answer(web, settings, env, box):  # noqa: F811
    env.ex.backup.client.login.rejected = "access-token-0"
    env.ex.seen = {CLAUDE: Seen("down", datetime.now(UTC))}
    for text in (ask(web).text, ask(web, "prefer", value="chatgpt").text):
        ai = json.dumps(json.loads(text)["ai"], ensure_ascii=False)
        for secret in ("access-token", "refresh-token", "id-token", "urn:uuid", "app_1", "user-1", KEY, TOKEN, USER_TEXT,
                       str(settings.data_dir), str(box.path), str(env.key_file), "llm-prefer"):
            assert secret not in ai


def test_files_are_read_off_the_event_loop(web, monkeypatch):
    """讀開關檔、憑證檔、金鑰檔都不在 event loop 的執行緒裡。"""
    seen = []

    def spy(owner, name):
        real = getattr(owner, name)

        def wrapped(*a):
            try:
                asyncio.get_running_loop()
                seen.append((name, "loop"))
            except RuntimeError:
                seen.append((name, "thread"))
            return real(*a)
        monkeypatch.setattr(owner, name, wrapped)
    spy(prefer, "read")
    spy(openai_auth, "load_cred")
    spy(admin_ai, "read_api_key")
    ask(web, "prefer", value="chatgpt")
    assert {n for n, _ in seen} == {"read", "load_cred", "read_api_key"} and {w for _, w in seen} == {"thread"}


# ---- 官方公告 ----

def status_page(*answers):
    """→（ClaudeStatus, 送出的請求）。answers 依序用；callable 就叫它。"""
    sent, left = [], list(answers)

    async def handler(request):
        sent.append(str(request.url))
        got = left.pop(0)
        if callable(got):
            got = await got()
        return got
    page = admin_ai.ClaudeStatus()
    page.transport = httpx.MockTransport(handler)
    return page, sent


def news(indicator="major", description="Partial System Outage") -> httpx.Response:
    return httpx.Response(200, json={"status": {"indicator": indicator, "description": description}})


@pytest.mark.parametrize("answer, want", [
    (news(), "Partial System Outage"),
    (news("none", "All Systems Operational"), ""),
    (news(description="長" * 500), "長" * 200),
    (news(description=None), ""),
    (httpx.Response(200, json={"status": {"description": "沒有 indicator"}}), ""),
    (httpx.Response(200, json=[]), ""),
    (httpx.Response(200, text="<html>"), ""),
    (httpx.Response(500, json={"status": {"indicator": "major", "description": "壞"}}), ""),
    (httpx.Response(302, headers={"Location": "https://evil.example/"}), ""),
])
def test_status_page(answer, want):
    page, sent = status_page(answer)
    assert asyncio.run(page.text()) == want
    assert sent == ["https://status.claude.com/api/v2/status.json"]


def test_status_is_kept_for_a_minute():
    page, sent = status_page(news(), httpx.Response(500), news(description="第三次"))
    now = [1000.0]
    page.clock = lambda: now[0]
    got = []
    for wait in (0, 59.9, 0.1, 59.9, 0.1):                       # 讀不到也留一分鐘
        now[0] += wait
        got.append(asyncio.run(page.text()))
    assert got == ["Partial System Outage"] * 2 + ["", "", "第三次"] and len(sent) == 3


def test_slow_status_page_never_touches_the_list(web, monkeypatch):
    page, sent = status_page(hang, hang)
    web.app_state.claude_status.transport = page.transport
    monkeypatch.setattr(admin_ai, "STATUS_TIMEOUT", 0.05)
    assert ask(web).status_code == 200 and sent == []            # 開後台不去抓
    start = time.monotonic()
    got = ask(web, "claude_status")
    assert time.monotonic() - start < 0.8
    assert got.status_code == 200 and got.json() == {"text": ""} and len(sent) == 1


def test_status_action(web):
    web.app_state.claude_status.transport = httpx.MockTransport(lambda r: news())
    assert ask(web, "claude_status").json() == {"text": "Partial System Outage"}


# ---- 燈號與文字（node） ----

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def side(state=None, ago=0, today=0, **kw) -> dict:
    return {"today": today, "state": state, "at": utc_iso(NOW - timedelta(seconds=ago)) if state else None, **kw}


def card(claude=None, chatgpt=None, **kw) -> dict:
    return {"as_of": utc_iso(NOW), "prefer": "claude", "has_key": True, "paid": ["讀品項", "換匯"], "alone": ["換匯"], "usage_url": "",
            "claude": claude or side(), "chatgpt": {"login_failed": False, "paused": False, **(chatgpt or side())}, **kw}


@needs_node
def test_claude_light():
    cases = {
        "剛剛": (side("ok", -5), "green", "正常，剛剛"), "59 秒": (side("ok", 59), "green", "正常，剛剛"),
        "1 分": (side("ok", 60), "green", "正常，1 分鐘前"), "59 分": (side("down", 3599), "red", "連不上，59 分鐘前"),
        "1 小時": (side("slow", 3600), "red", "沒回應，1 小時前"), "24 小時": (side("ok", 86400), "green", "正常，24 小時前"),
        "太久": (side("down", 86401), "grey", "待命"), "沒紀錄": (side(), "grey", "待命")}
    got = _admin_js("D.map(a.claudeLine)", [card(s) for s, _, _ in cases.values()])
    assert got == [{"dot": dot, "text": text} for _, dot, text in cases.values()]


@needs_node
def test_chatgpt_light():
    """順序：登入失效 → 暫停中 → 正在代答 → 24 小時內的結果 → 待命。"""
    down, ok = side("down", 60), side("ok", 60)
    cover = {"dot": "green", "text": "正在代答"}
    normal = {"dot": "green", "text": "正常，1 分鐘前"}
    idle = {"dot": "grey", "text": "待命"}
    cases = [
        (card(down, {**ok, "login_failed": True, "paused": True}), {"dot": "red", "text": "登入失效，要重新登入"}),
        (card(down, {**ok, "paused": True}), {"dot": "yellow", "text": "暫停中"}),
        (card(down, ok), cover),                                 # 同一次記的，時間一樣
        (card(side("slow", 61), ok), cover),
        (card(side("down", 59), ok), normal),                    # Claude 壞在它之後，它還沒接到
        (card(side("ok", 60), ok), normal),
        (card(down, ok, prefer="chatgpt"), normal),
        (card(down, ok, prefer=None), normal),
        (card(down, side("down", 60)), {"dot": "red", "text": "連不上，1 分鐘前"}),
        (card(down, side("slow", 60)), {"dot": "red", "text": "沒回應，1 分鐘前"}),
        (card(side("down", 86401), side("ok", 86401)), idle),
        (card(down), idle)]
    assert _admin_js("D.map(a.chatgptLine)", [c for c, _ in cases]) == [want for _, want in cases]


@needs_node
def test_choices_and_problems():
    cards = [card(), card(prefer="chatgpt"), card(prefer=None), card(has_key=False),
             card(has_key=False, prefer="chatgpt"), card(has_key=False, prefer=None), card(paid=[], alone=[])]
    out = _admin_js("D.map((c) => [a.aiChoices(c), a.aiProblem(c)])", cards)
    assert [[(c["on"], c["disabled"]) for c in choices] for choices, _ in out] == [
        [(True, False), (False, False)], [(False, False), (True, False)], [(False, False), (False, False)],
        [(True, False), (False, True)], [(False, False), (True, False)], [(False, False), (False, True)],
        [(True, False), (False, False)]]
    (claude, gpt), problem = out[0]
    assert (claude["value"], claude["title"], claude["subs"]) == ("claude", "先用 Claude", ["有問題自動換 ChatGPT", "換匯沒有備援"])
    assert (gpt["value"], gpt["title"]) == ("chatgpt", "先用 ChatGPT") and problem == ""
    assert gpt["subs"] == ["有問題換 Claude 的付費 API，不用訂閱", "讀品項、換匯一律走付費 API"]
    assert "金鑰" in out[3][0][1]["subs"][-1] and out[3][1] == "" and out[1][1] == ""
    assert "讀不到你選了哪一個" in out[2][1] and "金鑰" in out[4][1] and "讀品項、換匯也不能用" in out[4][1]
    assert out[6][0][1]["subs"] == gpt["subs"][:1] and out[6][0][0]["subs"] == claude["subs"][:1]
    assert _admin_js("D.map(a.aiTimes)", [side(today=1234), side(), {"today": None}]) == ["1,234 次", "0 次", "讀不到次數"]


@needs_node
def test_model_route_says_it_is_about_claude():
    s = {"stuck_events": {"count": 0}, "failed_24h": {"count": 0}, "llm_mode": {"mode": "routed", "route": None}}
    out = _admin_js('[a.systemRows(D, {}), a.systemRows(D, null)].map((r) => Object.fromEntries(r)["模型路由"])', s)
    assert out == ["Claude：訂閱＋API 自動切換（目前用訂閱）", "訂閱＋API 自動切換（目前用訂閱）"]


# ---- 畫面（假 DOM） ----

DOM = r"""
class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.attrs = {}; this.on = {}; this.own = ""; this.hidden = false;
                     this.dataset = {}; this.nodeType = 1; this.value = "";
                     this.classList = { contains: () => false, add() {}, remove() {} }; }
  get textContent() { return this.own + this.kids.map((k) => typeof k === "string" ? k : k.textContent).join(""); }
  set textContent(v) { this.kids = []; this.own = String(v); }
  get children() { return this.kids; }
  get options() { return this.kids; }
  append(...k) { this.kids.push(...k); }
  replaceChildren(...k) { this.own = ""; this.kids = k; }
  setAttribute(k, v) { if (k === "hidden") this.hidden = true; else this.attrs[k] = v; }
  addEventListener(k, f) { this.on[k] = f; }
  scrollIntoView() {}
  all() { return [this, ...this.kids.filter((k) => k.all).flatMap((k) => k.all())]; }
}
const ids = {};
global.document = { getElementById: (id) => ids[id] || (ids[id] = new El(id)), createElement: (t) => new El(t),
                    body: { dataset: { dev: "1" } } };
global.location = { search: "", href: "" };
const D = JSON.parse(process.argv[2]), sent = [];
const page = (ai, extra) => Object.assign({ ai, system: null, usage: null, invites: [], requests: [], hosts: [],
  limits: { max_groups_min: 1, max_groups_max: 2, default_max_groups: 1 }, ok: true, message: null }, extra);
let next = page(D.card), news = "", gate = null;
global.fetch = async (url, o) => {
  const body = JSON.parse(o.body);
  sent.push(body.action + (body.value ? ":" + body.value : ""));
  if (body.action === "claude_status") { const text = news; if (gate) await gate; return { ok: true, json: async () => ({ text }) }; }
  if (next === null) throw new Error("斷線");
  return { ok: true, status: 200, json: async () => next };
};
const wait = () => new Promise((r) => setTimeout(r, 5));
const $ = (id) => document.getElementById(id);
const buttons = () => $("ai").all().filter((n) => n.attrs.role === "radio");
const look = () => ({ hidden: $("aiCard").hidden, checked: buttons().map((b) => b.attrs["aria-checked"]),
  off: buttons().map((b) => "disabled" in b.attrs), banner: $("banner").hidden ? "" : $("banner").textContent,
  msg: $("ai").all().filter((n) => (n.className || "").startsWith("rowmsg")).map((n) => [n.className, n.textContent]),
  news: $("ai").all().filter((n) => n.className === "warn" && !n.hidden).map((n) => n.textContent),
  links: $("ai").all().filter((n) => n.tag === "a").map((n) => [n.attrs.href, n.textContent]), text: $("ai").textContent });
"""


def on_page(steps: str, first: dict | None):
    """開後台（第一次載入 first），做 steps，回它 return 的東西。"""
    script = DOM + 'require(process.argv[1]); (async () => { await wait(); console.log(JSON.stringify(await (async () => {' \
        + steps + "})())); })();"
    out = subprocess.run(["node", "-e", script, str(STATIC / "admin.js"), json.dumps({"card": first})],
                         capture_output=True, text=True, check=True, timeout=20)
    return json.loads(out.stdout)


@needs_node
def test_page_without_the_card():
    got = on_page("return [look(), sent];", None)
    assert got[0]["hidden"] is True and got[0]["text"] == "" and got[1] == ["list"]


@needs_node
def test_page_usage_link():
    plain, linked = (on_page("return look();", card(usage_url=url)) for url in ("", "https://example.com/u"))
    assert plain["links"] == [] and linked["links"] == [["https://example.com/u", "ChatGPT 設定頁"]]
    for got in (plain, linked):
        assert got["hidden"] is False and "ChatGPT 還剩多少額度，要到 ChatGPT 設定頁看。" in got["text"]


@needs_node
def test_page_switch():
    steps = """
      next = page(Object.assign({}, D.card, { prefer: "chatgpt" }), { message: "已換成" });
      buttons()[1].on.click(); buttons()[0].on.click();        // 第二下在第一下回來之前：不送
      await wait(); const done = look();
      next = page(Object.assign({}, D.card, { prefer: "chatgpt" }), { ok: false, message: "沒有換成" });
      buttons()[0].on.click(); await wait(); const failed = look();
      next = null; buttons()[0].on.click(); await wait();
      return [done, failed, look(), sent];"""
    done, failed, offline, sent = on_page(steps, card())
    assert done["checked"] == ["false", "true"] and done["msg"] == [["rowmsg", "已換成"]] and done["banner"] == ""
    assert failed["checked"] == ["false", "true"] and failed["msg"] == [["rowmsg err", "沒有換成"]]
    assert offline["checked"] == ["false", "true"] and offline["msg"] == [] and "連不上" in offline["banner"]
    assert sent == ["list", "prefer:chatgpt", "prefer:claude", "prefer:claude"]


@needs_node
def test_page_problem_and_locked_choice():
    lost, no_key = (on_page("return look();", c) for c in (card(prefer=None), card(has_key=False)))
    assert lost["checked"] == ["false", "false"] and lost["msg"][0][0] == "rowmsg err" and lost["off"] == [False, False]
    assert no_key["off"] == [False, True] and no_key["msg"] == []


@needs_node
def test_page_news_only_when_claude_is_red():
    steps = """
      const red = Object.assign({}, D.card, { claude: Object.assign({}, D.card.claude, { state: "down" }) });
      const first = [look().news, sent.length];
      news = "<b>Outage</b>"; next = page(red); $("refresh").on.click(); await wait(); const shown = look().news;
      let open; gate = new Promise((r) => { open = r; });
      $("refresh").on.click(); await wait();                   // 這次的公告還沒回來
      next = page(D.card); $("refresh").on.click(); await wait(); open(); await wait();
      return [first, shown, look().news, sent.filter((s) => s === "claude_status").length];"""
    first, shown, stale, asked = on_page(steps, card(side("ok", 60)))
    assert first == [[], 1] and shown == ["Claude 官方公告：<b>Outage</b>"] and stale == [] and asked == 2
