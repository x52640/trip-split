"""ChatGPT 的登入憑證：什麼時候更新、更新到一半不能停、失敗怎麼分（openai-fallback 規格 §5.11）。
權杖端點是假的，不連網；時間、等待都用假的時鐘。"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import stat
import subprocess
import sys
import textwrap
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from app.extractor import openai_auth as oa

ROOT = Path(__file__).resolve().parent.parent
SECRETS = ("access-token-", "refresh-token-", "id-token-")
START = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
WAIT = 10            # 測試自己的保險時限，正常不會等到


class Clock:
    def __init__(self):
        self.t, self.slept = 0.0, []

    def now(self) -> datetime:
        return START + timedelta(seconds=self.t)

    def __call__(self) -> float:
        return self.t + 5000                             # 開機很久了：不是從 0 起算

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


class Notices(list):
    """假的 Notifier。"""
    send = list.append

    def __bool__(self) -> bool:
        return True


class Tokens:
    """假的權杖端點。每次給新的一組（access-token-1、refresh-token-1、…-2）；answers 有東西就先用。"""

    def __init__(self, *answers, during=lambda: None):
        self.sent: list[dict] = []
        self.answers, self.during = list(answers), during
        self.transport = httpx.MockTransport(self.handler)

    def handler(self, request):
        assert str(request.url) == "https://auth.openai.com/api/accounts/oauth/token" and request.method == "POST"
        self.sent.append(dict(parse_qsl(request.content.decode())))
        n = len(self.sent)
        self.during()
        got = self.answers.pop(0) if self.answers else httpx.Response(200, json={
            "access_token": f"access-token-{n}", "refresh_token": f"refresh-token-{n}", "expires_in": 3600,
            "scope": "b a", "earliest_refresh_at": 1790033000})
        if isinstance(got, Exception):
            raise got
        return got


class Box:
    """一份憑證檔＋假時鐘＋假通知。"""

    def __init__(self, tmp_path: Path):
        self.path, self.clock, self.notices = tmp_path / "openai.json", Clock(), Notices()

    def write(self, left: float = 3600, saved: float = 0, **kw) -> dict:
        """left：幾秒後到期；saved：幾秒前更新的。"""
        now = self.clock.now()
        cred = {"subject": "user-1", "client_id": "app_1", "ext_agent_host_id": "urn:uuid:h", "id_token": "id-token-0",
                "access_token": "access-token-0", "refresh_token": "refresh-token-0", "expires_in": 3600,
                "scopes": ["x"], "saved_at": oa.iso(now - timedelta(seconds=saved)),
                "expires_at": oa.iso(now + timedelta(seconds=left)), "earliest_refresh_at": None, **kw}
        oa.save_json(self.path, cred)
        return cred

    def read(self) -> dict:
        return json.loads(self.path.read_text())

    def login(self, tokens: Tokens) -> oa.ChatGPTLogin:
        return oa.ChatGPTLogin(self.path, self.notices, transport=tokens.transport, now=self.clock.now,
                               clock=self.clock, sleep=self.clock.sleep)


@pytest.fixture
def box(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    box = Box(tmp_path)
    yield box
    seen = "\n".join(box.notices) + caplog.text
    assert not [s for s in SECRETS if s in seen]           # 每一題都查：通知、log 沒有權杖


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, WAIT))


def ask(login) -> str:
    """→ 拿到的 access token，或錯誤訊息。"""
    async def go():
        try:
            return (await login.credential())["access_token"]
        except oa.Fail as exc:
            assert not [s for s in SECRETS if s in str(exc)]
            return str(exc)
    return run(go())


async def until(check) -> None:
    async with asyncio.timeout(WAIT):
        while not check():
            await asyncio.sleep(0.005)


# ---- 什麼時候更新 ----

def test_expired_token_is_refreshed_on_the_spot(box):
    old, tokens = box.write(left=-5), Tokens()
    assert ask(box.login(tokens)) == "access-token-1"
    assert tokens.sent == [{"grant_type": "refresh_token", "client_id": "app_1", "refresh_token": "refresh-token-0",
                            "resource": "https://api.openai.com/v1"}]
    assert box.read() == {**old, "access_token": "access-token-1", "refresh_token": "refresh-token-1", "scopes": ["a", "b"],
                          "saved_at": "2026-12-29T12:00:00Z", "expires_at": "2026-12-29T13:00:00Z",
                          "earliest_refresh_at": 1790033000}
    assert stat.S_IMODE(box.path.stat().st_mode) == 0o600 and box.notices == []


@pytest.mark.parametrize("left, sends", [(61, 0), (60, 0), (59, 1), (-1, 1)])
def test_only_the_last_minute_counts(box, left, sends):
    box.write(left=left, saved=10 ** 6)                    # 很久沒更新，但要用的時候只看到期
    tokens = Tokens()
    assert ask(box.login(tokens)) == f"access-token-{sends}" and len(tokens.sent) == sends


def test_file_is_read_again_every_time(box):
    box.write()
    login = box.login(Tokens())
    assert ask(login) == "access-token-0"
    box.write(access_token="access-token-換了".encode().hex())
    assert ask(login) == "access-token-換了".encode().hex()


@pytest.mark.parametrize("saved, earliest, sends", [
    (86399, None, 0), (86400, None, 1), (86400, 60, 0), (86400, 0, 1), (86400, "看不懂", 1), (None, None, 1)])
def test_keeping_the_login_alive(box, saved, earliest, sends):
    """saved：上次更新是幾秒前（None＝沒寫）；earliest：幾秒後才可以更新。"""
    if isinstance(earliest, int):
        earliest = int(START.timestamp()) + earliest
    box.write(saved=saved or 0, earliest_refresh_at=earliest, **({"saved_at": None} if saved is None else {}))
    tokens = Tokens()
    reads = keep(box, tokens, rounds=1)
    assert len(tokens.sent) == sends and reads == 1


def keep(box, tokens, rounds: int, after=lambda n: None) -> int:
    """開機後跑 rounds 次檢查再關機（每次檢查後時鐘多一小時）→ 看了幾次。"""
    seen = []

    async def go():
        login = box.login(tokens)
        real_sleep, more = asyncio.sleep, asyncio.Event()

        async def sleep(seconds):
            assert seconds == 3600
            seen.append(1)
            box.clock.t += seconds
            after(len(seen))
            if len(seen) >= rounds:
                more.set()
                await asyncio.Event().wait()
            await real_sleep(0)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(oa.asyncio, "sleep", sleep)
            login.start()
            await more.wait()
            await login.aclose()
        assert login._keeper.cancelled()
    run(go())
    return len(seen)


def test_failed_check_is_tried_again_next_hour(box):
    box.write(left=10 ** 6, saved=86400)
    tokens = Tokens(httpx.ConnectError("x"), httpx.Response(503))
    assert keep(box, tokens, rounds=5) == 5
    assert len(tokens.sent) == 3 and box.read()["access_token"] == "access-token-3" and box.notices == []


def test_check_survives_anything(box, monkeypatch):
    box.write()
    monkeypatch.setattr(oa, "load_cred", lambda p: 1 / 0)
    assert keep(box, Tokens(), rounds=3) == 3


# ---- 送出後要做完 ----

def blocked():
    """→（假端點：送出後停住, 已送出, 放行）。"""
    sent, go = threading.Event(), threading.Event()
    return Tokens(during=lambda: (sent.set(), go.wait(WAIT))), sent, go


@pytest.mark.parametrize("how", ["cancel", "timeout"])
def test_caller_leaving_does_not_stop_the_refresh(box, how):
    box.write(left=-5)
    tokens, sent, go = blocked()

    async def main():
        login = box.login(tokens)
        caller = asyncio.create_task(login.credential() if how == "cancel" else
                                     asyncio.wait_for(login.credential(), 0.1))
        await until(sent.is_set)
        if how == "cancel":
            caller.cancel()
        await asyncio.wait({caller})
        assert caller.cancelled() if how == "cancel" else isinstance(caller.exception(), TimeoutError)
        assert box.read()["access_token"] == "access-token-0"
        go.set()
        await until(login._renewing.done)
        return (await login.credential())["access_token"]
    assert run(main()) == "access-token-1" and len(tokens.sent) == 1
    assert box.read()["refresh_token"] == "refresh-token-1"


def test_shutdown_waits_until_saved(box):
    box.write(left=-5)
    tokens, sent, go = blocked()

    async def main():
        login = box.login(tokens)
        caller = asyncio.create_task(login.credential())
        await until(sent.is_set)
        closing = asyncio.create_task(login.aclose())
        await asyncio.sleep(0.05)
        assert not closing.done() and box.read()["access_token"] == "access-token-0"
        go.set()
        await closing
        assert box.read()["refresh_token"] == "refresh-token-1"          # 關完的當下就已經存好
        await caller
        with pytest.raises(oa.Fail, match="關機中"):
            await login.credential()
    run(main())
    assert len(tokens.sent) == 1


def test_shutdown_does_not_wait_forever(box, monkeypatch, caplog):
    box.write(left=-5)
    tokens, sent, go = blocked()
    assert oa.CLOSE_WAIT_SEC == 15
    monkeypatch.setattr(oa, "CLOSE_WAIT_SEC", 0.05)

    async def main():
        login = box.login(tokens)
        caller = asyncio.create_task(login.credential())
        await until(sent.is_set)
        await login.aclose()
        assert "沒做完" in caplog.text
        go.set()
        await caller
    run(main())


@pytest.fixture
def locked(box):
    """別的程序佔著鎖。"""
    box.write(left=-5)
    with oa.open_lock(box.path.resolve()) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock


def test_shutdown_gives_up_waiting_for_the_lock(box, locked):
    tokens = Tokens()

    async def main():
        login = box.login(tokens)
        caller = asyncio.create_task(login.credential())
        await until(lambda: box.clock.slept)
        login.clock = lambda: 0                            # 時間不會到：只有關機能讓它停
        await login.aclose()
        with pytest.raises(oa.Fail, match="關機中"):
            await caller
    # 等鎖真的要讓出 CPU，不然假時鐘一下就到 15 秒
    box.clock.sleep = lambda s: (box.clock.slept.append(s), threading.Event().wait(0.002))
    run(main())
    assert tokens.sent == [] and box.read()["access_token"] == "access-token-0"


def test_getting_the_lock_during_shutdown_does_not_send(box, locked):
    tokens = Tokens()

    async def main():
        login = box.login(tokens)

        def closing_and_unlocked(seconds):
            login._closing = True
            fcntl.flock(locked, fcntl.LOCK_UN)
        login._sleep = closing_and_unlocked
        with pytest.raises(oa.Fail, match="關機中"):
            await login.credential()
    run(main())
    assert tokens.sent == []


def test_waits_for_the_lock_at_most_15_seconds(box, locked):
    tokens = Tokens()
    assert "15 秒" in ask(box.login(tokens))
    assert tokens.sent == [] and box.notices == [] and set(box.clock.slept) == {0.05} and 15 <= box.clock.t < 15.1


def test_uses_what_another_process_saved_while_waiting(box, locked):
    tokens = Tokens()

    def other_process(seconds):
        box.write(access_token="access-token-9")
        fcntl.flock(locked, fcntl.LOCK_UN)
    box.clock.sleep = other_process
    assert ask(box.login(tokens)) == "access-token-9" and tokens.sent == []


def test_lock_is_held_until_saved(box, monkeypatch):
    box.write(left=-5)
    seen, real = [], oa.save_json

    def free() -> bool:
        with oa.open_lock(box.path.resolve()) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
    monkeypatch.setattr(oa, "save_json", lambda *a: (seen.append(free()), real(*a), seen.append(free())))
    ask(box.login(Tokens(during=lambda: seen.append(free()))))
    assert seen == [False] * 3 and free()


@pytest.mark.parametrize("works", [True, False])
def test_five_callers_send_once(box, works):
    """沒成功也一樣：五個人等同一個結果，不是輪流各送一次。"""
    box.write(left=-5)
    tokens, sent, go = blocked()
    tokens.answers = [] if works else [httpx.Response(503)]

    async def main():
        login = box.login(tokens)
        callers = [asyncio.create_task(login.credential()) for _ in range(4)]
        await until(sent.is_set)
        callers.append(asyncio.create_task(login.credential()))
        await asyncio.sleep(0.02)
        go.set()
        return await asyncio.gather(*callers, return_exceptions=True)
    got = run(main())
    assert len(tokens.sent) == 1
    assert {c["access_token"] for c in got} == {"access-token-1"} if works else {str(c) for c in got} == {"HTTP 503"}


def test_two_processes_send_once(box, tmp_path):
    box.write(left=-5)
    code = textwrap.dedent("""
        import asyncio, sys, time
        from datetime import datetime, timezone
        import httpx
        from app.extractor.openai_auth import ChatGPTLogin
        def handler(request):
            with open(sys.argv[2], "a") as f:
                f.write("x")
            time.sleep(0.5)
            return httpx.Response(200, json={"access_token": "new-a", "refresh_token": "new-r", "expires_in": 3600})
        login = ChatGPTLogin(sys.argv[1], transport=httpx.MockTransport(handler),
                             now=lambda: datetime.fromisoformat(sys.argv[3]))
        print("ready", flush=True)
        sys.stdin.readline()
        print(asyncio.run(login.credential())["access_token"])
    """)
    both = [subprocess.Popen([sys.executable, "-c", code, str(box.path), str(tmp_path / "count"), START.isoformat()],
                             text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=ROOT) for _ in range(2)]
    for p in both:
        assert p.stdout.readline() == "ready\n"
    for p in both:
        p.stdin.write("\n")
        p.stdin.flush()
    assert [p.communicate(timeout=30)[0] for p in both] == ["new-a\n"] * 2 and (tmp_path / "count").read_text() == "x"


def test_symlink_shares_the_lock_and_stays(box, tmp_path):
    box.write(left=-5)
    link = tmp_path / "link.json"
    link.symlink_to(box.path)
    real, box.path = box.path, link
    ask(box.login(Tokens()))
    assert link.is_symlink() and box.read()["access_token"] == "access-token-1"
    assert Path(f"{real}.lock").exists() and not Path(f"{link}.lock").exists()


# ---- 失敗 ----

COMMAND = (".venv/bin/python scripts/openai_login.py --host-id urn:uuid:h --client-id app_1 --subject user-1 "
           "--out openai.json")


@pytest.mark.parametrize("code", ["invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
                                  "refresh_token_invalidated", "refresh_token_reused"])
def test_dead_login_stops_asking_until_the_file_changes(box, code):
    box.write(left=30)
    before = box.path.read_bytes()
    tokens = Tokens(*[httpx.Response(400, json={"error": {"code": code, "message": "refresh-token-0"}})] * 2)
    login = box.login(tokens)
    assert ask(login) == ask(login) == "access-token-0"    # 還沒過期就繼續用
    box.clock.t += 40
    assert "重新登入" in ask(login) and box.path.read_bytes() == before
    assert len(tokens.sent) == 1 and len(box.notices) == 1 and COMMAND in box.notices[0] and code in box.notices[0]
    box.write(left=-5, refresh_token="refresh-token-5")    # 重新登入；又失效要再通知，不受一小時一則限制
    assert "重新登入" not in ask(login) and len(box.notices) == 2
    box.write(left=-5, refresh_token="refresh-token-0")    # 換回舊的檔：還是不能用
    assert "重新登入" in ask(login) and len(tokens.sent) == 2
    box.write(left=-5, refresh_token="refresh-token-6")
    assert ask(login) == "access-token-3" and len(box.notices) == 2


@pytest.mark.parametrize("answer, notices", [
    (httpx.ConnectError("refresh-token-0"), 0), (httpx.ReadError("x"), 0), (httpx.Response(500), 0),
    (httpx.Response(503, json={"error": "invalid_grant"}), 0),
    (httpx.Response(401, json={"error": "invalid_client"}), 1), (httpx.Response(429, text="x"), 1),
    (httpx.Response(200, json={"refresh_token": "refresh-token-7"}), 1), (httpx.Response(200, text="access-token-7"), 1),
    (httpx.Response(200, json={"access_token": "access-token-7\n"}), 1), (httpx.Response(200, json=[]), 1),
    (RuntimeError("refresh-token-0"), 1)])
def test_other_failures_keep_the_file_and_try_again(box, answer, notices):
    box.write(left=-5)
    before = box.path.read_bytes()
    tokens = Tokens(answer, answer, answer)
    login = box.login(tokens)
    ask(login), ask(login)
    assert box.path.read_bytes() == before and len(tokens.sent) == 2 and len(box.notices) == notices
    box.clock.t += 3600                                    # 每小時最多一則
    ask(login)
    assert len(box.notices) == notices * 2 and ask(login) == "access-token-4"


def test_usable_token_survives_a_failed_refresh(box):
    box.write(left=30)
    assert ask(box.login(Tokens(httpx.Response(503)))) == "access-token-0"


def test_whole_request_has_one_time_limit(box, monkeypatch):
    """每一段都很快，加起來太久：也要停。"""
    assert oa.REFRESH_TIMEOUT == 10
    monkeypatch.setattr(oa, "REFRESH_TIMEOUT", 0.1)
    box.write(left=-5)

    class Drip(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                await asyncio.sleep(0.01)
                yield b" "
    assert "TimeoutError" in ask(box.login(Tokens(httpx.Response(200, stream=Drip()))))
    assert box.read()["access_token"] == "access-token-0" and box.notices == []


@pytest.mark.parametrize("odd, want", [
    ({}, {"refresh_token": "refresh-token-0", "expires_in": 3600, "scopes": ["x"]}),
    ({"refresh_token": "a\nb", "expires_in": "60", "scope": 5}, {"refresh_token": "refresh-token-0", "expires_in": 3600}),
    ({"expires_in": -1}, {"expires_in": 3600}), ({"expires_in": True}, {"expires_in": 3600}),
    ({"expires_in": 1e300}, {"expires_in": 3600}), ({"expires_in": 120}, {"expires_in": 120})])
def test_incomplete_answer_is_still_saved(box, odd, want):
    box.write(left=-5)
    assert ask(box.login(Tokens(httpx.Response(200, json={"access_token": "access-token-7", **odd})))) == "access-token-7"
    saved = box.read()
    assert {k: saved[k] for k in want} == want
    assert oa.when(saved["expires_at"]) == START + timedelta(seconds=want["expires_in"])


@pytest.mark.parametrize("fails", [2, 3])
def test_saving_is_tried_three_times(box, monkeypatch, fails):
    box.write(left=-5)
    left, real = [OSError(28, "No space left")] * (fails - 1) + [ValueError("access-token-1")], oa.save_json

    def save(*a):
        if left:
            raise left.pop()
        real(*a)
    monkeypatch.setattr(oa, "save_json", save)
    tokens = Tokens()
    login = box.login(tokens)
    got = ask(login)
    assert box.clock.slept == [0.5, 0.5]
    if fails == 2:
        assert got == "access-token-1" == box.read()["access_token"] and box.notices == []
    else:                                                  # 舊的已經作廢：不能再拿去更新
        assert "存不進" in got and "重新登入" in ask(login)
        assert len(tokens.sent) == 1 and len(box.notices) == 1 and COMMAND in box.notices[0]


def test_missing_or_broken_file(box):
    tokens = Tokens()
    login = box.login(tokens)
    assert "讀不到" in ask(login)
    box.path.write_text("{")
    assert "內容不對" in ask(login) and len(box.notices) == 1                    # 每小時最多一則
    box.clock.t += 3600
    box.write(expires_at="看不懂")
    assert "時間" in ask(login) and len(box.notices) == 2
    box.write()
    assert ask(login) == "access-token-0" and tokens.sent == []


def test_file_breaking_while_waiting_for_the_lock(box, locked):
    def broken(seconds):
        box.path.write_text("{")
        fcntl.flock(locked, fcntl.LOCK_UN)
    box.clock.sleep = broken
    tokens = Tokens()
    assert "內容不對" in ask(box.login(tokens)) and tokens.sent == [] and len(box.notices) == 1


def test_lock_file_that_cannot_be_opened(box):
    box.write(left=-5)
    Path(f"{box.path.resolve()}.lock").mkdir()
    tokens = Tokens()
    assert "鎖檔" in ask(box.login(tokens)) and tokens.sent == [] and len(box.notices) == 1


def test_command_is_safe_to_paste():
    assert "'a b; rm'" in oa.ChatGPTLogin.login_command({"client_id": "a b; rm", "subject": "s"})
