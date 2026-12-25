"""額度快用完改用 API（SPEC.md §11.1；原完整規格未收錄在公開版）。

子程序一律用假的（monkeypatch _run 或假 claude 腳本），不連網、不呼叫真模型；狀態表用真的 SQLite 暫存檔。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.db import MIGRATIONS, Database, connect, migrate, parse_iso, utc_iso
from app.extractor import ExtractorError
from app.extractor import claude_cli, quota
from app.extractor.claude_cli import ClaudeCliExtractor, build_env, read_api_key, read_token
from app.extractor.route import Observation, RouteStore
from app.notify import Notifier, msg_api_failed, msg_auth, msg_back, msg_missing_report, msg_model_failed, msg_switch_usage

from .conftest import intent

TOKEN = "sk-ant-oat01-testtoken"
TOKEN2 = "sk-ant-oat01-newtoken"
KEY = "sk-ant-api03-testkey"
USER_TEXT = "阿明付的晚餐 秘密內容 123"
DAY = 86400


# ---------------------------------------------------------------- 串流片段

def rl(**info) -> dict:
    return {"type": "rate_limit_event", "rate_limit_info": info}


def uw(**wins) -> dict:
    """unifiedWindows：uw(seven_day=(0.97, resets)) …"""
    return {"unifiedWindows": {w: {"utilization": u, "resetsAt": r, "status": "allowed"} for w, (u, r) in wins.items()}}


def ok_result(reply: str) -> dict:
    return {"type": "result", "subtype": "success", "is_error": False, "result": "",
            "structured_output": intent("chat", description=reply)}


def err_result(text: str = "", **kw) -> dict:
    return {"type": "result", "subtype": "success", "is_error": True, "result": text, **kw}


def stream(*events: dict) -> bytes:
    return ("\n".join(json.dumps(e) for e in events) + "\n").encode()


def fut(sec: float) -> int:
    return int(time.time() + sec)


LOW = rl(status="allowed", **uw(five_hour=(0.10, fut(3600)), seven_day=(0.20, fut(3 * DAY))))


# ---------------------------------------------------------------- 環境

class FakeNotifier(Notifier):
    def __init__(self):
        super().__init__(tz="UTC")
        self.sent: list[str] = []

    def send(self, text: str) -> None:
        self.sent.append(text)


class Runner:
    """假的 _run：依環境裡的憑證分辨訂閱／API；回應依序取用（tuple、例外、或 async callable）。"""

    def __init__(self):
        self.sub: list = []
        self.api: list = []
        self.calls: list[tuple[str, float, dict]] = []

    async def __call__(self, args, env, cwd, stdin, timeout, token, *, call=None):
        mode = "api" if "ANTHROPIC_API_KEY" in env else "sub"
        self.calls.append((mode, timeout, dict(env)))
        queue = self.sub if mode == "sub" else self.api
        r = queue.pop(0) if queue else (0, stream(LOW if mode == "sub" else {"type": "system"},
                                                 ok_result(mode)), b"")
        if callable(r):
            r = await r()
        if isinstance(r, BaseException):
            raise r
        return r

    def modes(self) -> list[str]:
        return [c[0] for c in self.calls]


class Env:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.db_path = tmp_path / "ledger.db"
        migrate(self.db_path)
        self.db = Database(self.db_path)
        self.token_file = tmp_path / "token"
        self.token_file.write_text(TOKEN + "\n")
        self.key_file = tmp_path / "apikey"
        self.key_file.write_text(KEY + "\n")
        self.notes = FakeNotifier()
        self.ex = ClaudeCliExtractor(str(tmp_path / "claude"), str(self.token_file), "sonnet", tmp_path / "sb",
                                     api_key_file=str(self.key_file), db=self.db, notifier=self.notes)
        self.ex._optional = []
        self.run = Runner()
        monkeypatch.setattr(self.ex, "_run", self.run)

    def call(self, timeout: float = 20):
        return self.ex.extract_text(USER_TEXT, [], "m1", "2027-01-15", timeout)

    def go(self, timeout: float = 20) -> str:
        return asyncio.run(self.call(timeout)).description

    def state(self) -> dict:
        with self.db.read() as conn:
            return dict(conn.execute("SELECT * FROM llm_route WHERE id=1").fetchone())

    def set(self, **kw) -> None:
        with self.db.write() as conn:
            conn.execute("UPDATE llm_route SET " + ", ".join(f"{k}=?" for k in kw) + " WHERE id=1",
                         tuple(kw.values()))

    def set_api(self, retry_in: float, reason="seven_day", version=None) -> None:
        kw = dict(mode="api", retry_at=utc_iso(datetime.now(UTC) + timedelta(seconds=retry_in)), reason=reason)
        if version is not None:
            kw["version"] = version
        self.set(**kw)

    def retry_in(self) -> float:
        return (parse_iso(self.state()["retry_at"]) - datetime.now(UTC)).total_seconds()


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def close(a: float, b: float, tol: float = 5) -> bool:
    return abs(a - b) <= tol


# ---------------------------------------------------------------- 解析（純函式）

def test_parse_unified_windows():
    o = quota.outcome(0, stream(rl(status="allowed_warning", rateLimitType="seven_day", utilization=0.86,
                                    resetsAt=fut(DAY), **uw(five_hour=(0.78, fut(3600)), seven_day=(0.86, fut(DAY)))),
                                ok_result("x")), b"")
    w = quota.windows(o.rate_infos)
    assert w["five_hour"][0] == 0.78 and w["seven_day"][0] == 0.86


def test_parse_top_level_only():
    o = quota.outcome(0, stream(rl(status="allowed", rateLimitType="seven_day", utilization=0.96, resetsAt=fut(DAY)),
                                ok_result("x")), b"")
    assert set(quota.windows(o.rate_infos)) == {"seven_day"}
    s = quota.collect(o, {"five_hour": 0.95, "seven_day": 0.95})
    assert set(s.over) == {"seven_day"}


def test_parse_empty_unified_falls_back_to_top():
    for bad in ({}, [], "x", None):
        info = {"status": "allowed", "rateLimitType": "five_hour", "utilization": 0.5, "resetsAt": 1,
                "unifiedWindows": bad}
        assert quota.windows([info]) == {"five_hour": (0.5, 1)}


def test_parse_only_one_window_usable():
    info = {"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": "0.9"},
                                                    "seven_day": {"utilization": 0.4, "resetsAt": 5}}}
    assert quota.windows([info]) == {"seven_day": (0.4, 5)}


def test_parse_missing_fields_and_wrong_types():
    bads = [{}, {"rateLimitType": "seven_day"}, {"rateLimitType": "seven_day", "utilization": True},
            {"rateLimitType": "seven_day", "utilization": float("nan")},
            {"rateLimitType": "seven_day", "utilization": -0.1}, {"rateLimitType": "seven_day", "utilization": None},
            {"unifiedWindows": {"seven_day": "0.9"}}, {"unifiedWindows": {"seven_day": {"utilization": math.inf}}}]
    for info in bads:
        assert quota.windows([info]) == {}
    # 事件本身型別錯：rate_limit_info 不是物件、整行不是 JSON → 沒有報告，不會失敗
    o = quota.outcome(0, b'{"type":"rate_limit_event","rate_limit_info":"x"}\nnot json\n'
                      + stream(ok_result("x")), b"")
    assert o.rate_infos == [] and not o.cli_failed


def test_parse_multi_events_last_report_per_window():
    """先報週窗 97%，最後一個只報五小時被拒 ⇒ 週窗仍算超標，retry_at 取週窗的時間。"""
    week = fut(3 * DAY)
    o = quota.outcome(0, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, week))),
                                rl(status="rejected", rateLimitType="five_hour", resetsAt=fut(300)),
                                ok_result("x")), b"")
    s = quota.collect(o, {"five_hour": 0.95, "seven_day": 0.95})
    assert s.rejected and set(s.over) == {"seven_day"}
    now = datetime.now(UTC)
    sw = quota.decide(s, now)
    assert close(sw.retry_at.timestamp(), week + 60) and sw.reason == "rejected"


def test_api_mode_ignores_rate_limit_events(env):
    env.set_api(3600)
    before = env.state()
    env.run.api.append((0, stream(rl(status="rejected", **uw(seven_day=(0.99, fut(DAY)))), ok_result("api")), b""))
    assert env.go() == "api"
    assert env.state() == before and env.run.modes() == ["api"] and env.notes.sent == []


# ---------------------------------------------------------------- 失敗判斷

T = {"five_hour": 0.95, "seven_day": 0.95}


def test_rejected_only_in_errors_list(env):
    o = quota.outcome(1, stream(err_result("boom", errors=["API Error: You’ve hit your weekly limit"])), b"")
    assert quota.collect(o, T).rejected
    env.run.sub.append((1, stream(err_result("x", errors=["You've hit your session limit"])), b""))
    assert env.go() == "api"
    assert env.run.modes() == ["sub", "api"] and env.state()["mode"] == "api" and env.state()["reason"] == "rejected"


def test_failed_call_rejected_then_allowed_events():
    o = quota.outcome(1, stream(rl(status="rejected", resetsAt=fut(600)), rl(status="allowed"), err_result("x")), b"")
    assert quota.collect(o, T).rejected


def test_error_during_execution_subtype_is_failure_and_redoes(env):
    out = stream(rl(status="rejected", resetsAt=fut(600)),
                 {"type": "result", "subtype": "error_during_execution", "is_error": False, "result": ""})
    assert quota.outcome(0, out, b"").cli_failed
    env.run.sub.append((0, out, b""))
    assert env.go() == "api"
    assert env.run.modes() == ["sub", "api"]


def test_401_only_in_api_error_status():
    o = quota.outcome(1, stream(err_result("something", api_error_status=401)), b"")
    assert quota.collect(o, T).auth


def test_plain_text_api_error_401_is_auth():
    o = quota.outcome(1, stream(err_result('API Error: 401 {"type":"error"}')), b"")
    assert quota.collect(o, T).auth
    o = quota.outcome(1, b"", b'API Error: 401 {"type":"error"}\n')        # 只在 stderr
    assert quota.collect(o, T).auth


def test_success_output_text_not_scanned(env):
    for text in ("You've hit your weekly limit", "Please run /login", "API Error: 401"):
        o = quota.outcome(0, stream({"type": "result", "subtype": "success", "is_error": False, "result": text,
                                     "structured_output": intent("chat", description=text)}), b"You've hit your x\n")
        s = quota.collect(o, T)
        assert not s.rejected and not s.auth
    env.run.sub.append((0, stream(LOW, {"type": "result", "subtype": "success", "is_error": False,
                                        "result": "Please run /login",
                                        "structured_output": intent("chat", description="You've hit your limit")}), b""))
    assert env.go() == "You've hit your limit"
    assert env.state()["mode"] == "subscription" and env.notes.sent == []


def test_exit_nonzero_only_does_not_scan_result_text(env):
    out = stream(ok_result("x") | {"result": "You've hit your weekly limit. Please run /login"})
    o = quota.outcome(1, out, b"")
    assert o.cli_failed and o.error_texts == []
    s = quota.collect(o, T)
    assert not s.rejected and not s.auth
    env.run.sub.append((1, out, b""))
    with pytest.raises(ExtractorError) as exc:
        env.go()
    assert exc.value.code == "cli" and env.run.modes() == ["sub"] and env.state()["mode"] == "subscription"


def test_success_with_rejected_event_uses_result_switches_no_redo(env):
    env.run.sub.append((0, stream(rl(status="rejected", resetsAt=fut(3600)), ok_result("sub")), b""))
    assert env.go() == "sub"
    st = env.state()
    assert env.run.modes() == ["sub"] and st["mode"] == "api" and st["reason"] == "rejected"
    assert close(env.retry_in(), 3660)
    assert len(env.notes.sent) == 1 and "被拒" in env.notes.sent[0]
    assert env.go() == "api"                                    # 之後的呼叫走 API


@pytest.mark.parametrize("content", [b"not-a-token\n", b"\xff\xfe\xfa bad utf8"])
def test_read_token_failure_goes_api(env, content):
    env.token_file.write_bytes(content)
    assert env.go() == "api"
    st = env.state()
    assert env.run.modes() == ["api"] and st["mode"] == "api" and st["reason"] == "auth"
    assert st["auth_failed_at"] is not None
    assert close(env.retry_in(), 1800)
    assert len(env.notes.sent) == 1 and "權杖失效" in env.notes.sent[0]


def test_read_token_invalid_utf8_is_token_error(tmp_path):
    p = tmp_path / "t"
    p.write_bytes(b"\xff\xfe")
    for fn in (read_token, read_api_key):
        with pytest.raises(ExtractorError) as exc:
            fn(str(p))
        assert exc.value.code == "token"
    p.write_text(TOKEN)
    with pytest.raises(ExtractorError):
        read_api_key(str(p))
    p.write_text(KEY)
    assert read_api_key(str(p)) == KEY


# ---------------------------------------------------------------- 判斷

def test_success_with_five_hour_rejected_and_week_over_takes_latest(env):
    week = fut(3 * DAY)
    env.run.sub.append((0, stream(rl(status="rejected", rateLimitType="five_hour", resetsAt=fut(300),
                                     **uw(five_hour=(1.0, fut(300)), seven_day=(0.97, week))), ok_result("sub")), b""))
    assert env.go() == "sub"
    assert close(parse_iso(env.state()["retry_at"]).timestamp(), week + 60)


def test_both_windows_over_takes_latest(env):
    week = fut(2 * DAY)
    env.run.sub.append((0, stream(rl(status="allowed_warning", **uw(five_hour=(0.99, fut(3600)),
                                                                     seven_day=(0.96, week))), ok_result("sub")), b""))
    env.go()
    st = env.state()
    assert st["reason"] == "seven_day" and "seven_day 96%" in st["detail"]
    assert close(parse_iso(st["retry_at"]).timestamp(), week + 60)
    assert "週額度已經用到 96%" in env.notes.sent[0]


@pytest.mark.parametrize("resets", [fut(-3600), fut(9 * DAY), "1797483600", None, float("nan")])
def test_untrusted_resets_at_falls_back_30_min(env, resets):
    env.run.sub.append((0, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, resets))), ok_result("sub")), b""))
    env.go()
    assert env.state()["mode"] == "api" and close(env.retry_in(), 1800)
    assert "30 分鐘後有人用到時，會再試一次訂閱" in env.notes.sent[0]


def test_trial_with_one_usable_window_below_threshold_switches_back(env):
    env.set_api(-10)
    env.run.sub.append((0, stream(rl(status="allowed", rateLimitType="five_hour", utilization=0.3), ok_result("sub")),
                        b""))
    assert env.go() == "sub"
    st = env.state()
    assert st["mode"] == "subscription" and st["retry_at"] is None
    assert env.notes.sent == [msg_back()]


def test_failed_call_with_only_over_window_switches_without_redo(env):
    env.run.sub.append((1, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, fut(DAY)))),
                                  err_result("Internal server error")), b""))
    with pytest.raises(ExtractorError) as exc:
        env.go()
    assert exc.value.code == "cli" and env.run.modes() == ["sub"]
    assert env.state()["mode"] == "api"


def test_no_signal_cli_failure_leaves_state(env):
    before = env.state()
    env.run.sub.append((1, stream(err_result("Internal server error")), b""))
    with pytest.raises(ExtractorError):
        env.go()
    env.run.sub.append(ExtractorError("timeout", "x"))
    with pytest.raises(ExtractorError):
        env.go()
    env.run.sub.append((0, b"garbage\n", b""))                  # 沒有 result 事件
    with pytest.raises(ExtractorError):
        env.go()
    assert env.state() == before and env.notes.sent == [msg_model_failed("cli", 1)]    # 狀態不動，只通知模型出錯（RD-09）


def test_schema_mismatch_after_success_still_updates_state(env):
    bad = {"type": "result", "subtype": "success", "is_error": False, "structured_output": {"intent": 3}}
    env.run.sub.append((0, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, fut(DAY)))), bad), b""))
    with pytest.raises(ExtractorError) as exc:
        env.go()
    assert exc.value.code == "schema" and env.state()["mode"] == "api"


# ---------------------------------------------------------------- 試回

def test_three_concurrent_calls_on_expired_retry_only_one_tries_subscription(env):
    env.set_api(-10)

    async def slow_ok():
        await asyncio.sleep(0.2)
        return 0, stream(LOW, ok_result("sub")), b""

    async def slow_api():
        await asyncio.sleep(0.2)
        return 0, stream(ok_result("api")), b""
    env.run.sub.extend([slow_ok] * 3)
    env.run.api.extend([slow_api] * 3)

    async def main():
        return await asyncio.gather(env.call(), env.call(), env.call())
    replies = sorted(r.description for r in asyncio.run(main()))
    assert replies == ["api", "api", "sub"]
    assert sorted(env.run.modes()) == ["api", "api", "sub"]
    assert env.state()["mode"] == "subscription" and env.notes.sent == [msg_back()]


def test_trial_timeout_no_retry_for_30_min(env):
    env.set_api(-10)
    env.run.sub.append(ExtractorError("timeout", "x"))
    with pytest.raises(ExtractorError):
        env.go()
    assert env.state()["mode"] == "api" and close(env.retry_in(), 1800)
    assert env.go() == "api" and env.run.modes() == ["sub", "api"]


def test_trial_failure_does_not_resend_switch_notice(env):
    env.set_api(-10)
    env.run.sub.append((1, stream(rl(status="rejected", resetsAt=fut(7200)), err_result("x")), b""))
    assert env.go() == "api"
    assert env.notes.sent == [] and close(env.retry_in(), 7260)


def test_trial_success_sends_back_notice(env):
    env.set_api(-10)
    assert env.go() == "sub"
    assert env.notes.sent == ["🧾 記帳機器人｜訂閱恢復了，已經切回訂閱，不再花 API 的錢。"]


def test_trial_not_switched_back_when_version_changed(env):
    """試回期間晚回呼叫寫入切到 API 的訊號（算出的時間比名額早、retry_at 沒變）⇒ 試回成功也不切回。"""
    env.set_api(-10)
    store = RouteStore(env.db)

    async def late_signal_then_ok():
        st = env.state()
        now = datetime.now(UTC)
        sw = quota.Switch(now + timedelta(minutes=5), "five_hour", "five_hour 97%", True)
        await asyncio.to_thread(store.apply, Observation(utc_iso(now - timedelta(seconds=30)), True, sw), now)
        after = env.state()
        assert after["retry_at"] == st["retry_at"] and after["version"] == st["version"] + 1
        return 0, stream(LOW, ok_result("sub")), b""
    env.run.sub.append(late_signal_then_ok)
    assert env.go() == "sub"
    assert env.state()["mode"] == "api" and env.notes.sent == []


# ---------------------------------------------------------------- 權杖

def _401():
    return 1, stream(err_result("Failed to authenticate. API Error: 401", api_error_status=401)), b""


def test_auth_while_api_for_week_keeps_retry_and_notifies_once(env):
    week = fut(3 * DAY)

    async def week_switch_then_401():
        # 這個呼叫起跑時還是訂閱；回來前另一個呼叫已因週額度切到 API（retry_at 三天後）
        now = datetime.now(UTC)
        sw = quota.Switch(datetime.fromtimestamp(week + 60, UTC), "seven_day", "seven_day 97%", True)
        await asyncio.to_thread(RouteStore(env.db).apply, Observation(utc_iso(now), True, sw), now)
        return _401()
    env.run.sub.append(week_switch_then_401)
    assert env.go() == "api"
    st = env.state()
    assert st["mode"] == "api" and st["reason"] == "seven_day" and st["auth_failed_at"] is not None
    assert close(parse_iso(st["retry_at"]).timestamp(), week + 60)
    assert len(env.notes.sent) == 1 and "權杖失效" in env.notes.sent[0]
    # 之後再回 401（試回）⇒ 不重發
    env.set(retry_at=utc_iso(datetime.now(UTC) - timedelta(seconds=1)))
    env.run.sub.append(_401())
    assert env.go() == "api"
    assert len(env.notes.sent) == 1


def test_auth_cleared_only_by_call_started_after(env):
    async def scenario():
        started_b = asyncio.Event()
        release_b = asyncio.Event()

        async def b_run():
            started_b.set()
            await release_b.wait()
            return 0, stream(LOW, ok_result("sub")), b""
        env.run.sub.append(b_run)
        b = asyncio.create_task(env.call())
        await started_b.wait()
        await asyncio.sleep(0.01)
        env.run.sub.append(_401())                           # X：撤銷後的呼叫回 401 ⇒ 切 API、通知
        assert (await env.call()).description == "api"
        release_b.set()                                      # B：撤銷前就起跑，晚一步成功
        assert (await b).description == "sub"
    asyncio.run(scenario())
    st = env.state()
    assert st["auth_failed_at"] is not None and len(env.notes.sent) == 1
    # 之後的 401（試回）不重發
    env.set(retry_at=utc_iso(datetime.now(UTC) - timedelta(seconds=1)))
    env.run.sub.append(_401())
    env.go()
    assert len(env.notes.sent) == 1 and env.state()["auth_failed_at"] is not None
    # 比 auth_failed_at 晚起跑的訂閱呼叫成功 ⇒ 清掉（並切回）
    env.set(retry_at=utc_iso(datetime.now(UTC) - timedelta(seconds=1)))
    assert env.go() == "sub"
    st = env.state()
    assert st["auth_failed_at"] is None and st["mode"] == "subscription"


def test_401_from_old_token_after_owner_replaced_is_ignored(env):
    async def replace_then_401():
        env.token_file.write_text(TOKEN2)
        return _401()
    before = env.state()
    env.run.sub.append(replace_then_401)
    with pytest.raises(ExtractorError) as exc:
        env.go()
    assert exc.value.code == "cli" and env.run.modes() == ["sub"]
    assert env.state() == before and env.notes.sent == []


# ---------------------------------------------------------------- 並行

def test_concurrent_switch_sends_one_notice(env):
    async def over():
        await asyncio.sleep(0.1)
        return 0, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, fut(DAY)))), ok_result("sub")), b""
    env.run.sub.extend([over] * 3)

    async def main():
        return await asyncio.gather(env.call(), env.call(), env.call())
    assert [r.description for r in asyncio.run(main())] == ["sub"] * 3
    assert env.state()["mode"] == "api" and len(env.notes.sent) == 1


def test_late_call_only_extends_retry(env):
    week = fut(3 * DAY)

    async def five():
        await asyncio.sleep(0.05)
        return 0, stream(rl(status="allowed_warning", **uw(five_hour=(0.97, fut(3600)))), ok_result("sub")), b""

    async def seven():
        await asyncio.sleep(0.3)
        return 0, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, week))), ok_result("sub")), b""
    env.run.sub.extend([five, seven])

    async def main():
        await asyncio.gather(env.call(), env.call())
    asyncio.run(main())
    st = env.state()
    assert st["reason"] == "seven_day" and close(parse_iso(st["retry_at"]).timestamp(), week + 60)
    assert len(env.notes.sent) == 1 and "五小時額度" in env.notes.sent[0]
    # 反方向：較早的時間不會把 retry_at 往前拉
    store = RouteStore(env.db)
    now = datetime.now(UTC)
    store.apply(Observation(utc_iso(now), True, quota.Switch(now + timedelta(hours=1), "five_hour", "x", True)), now)
    assert close(parse_iso(env.state()["retry_at"]).timestamp(), week + 60)


def test_non_trial_call_never_switches_back(env):
    async def switch_then_low():
        # 起跑時是訂閱；回來前另一個呼叫已切到 API
        env.set_api(3600)
        return 0, stream(LOW, ok_result("sub")), b""
    env.run.sub.append(switch_then_low)
    assert env.go() == "sub"
    assert env.state()["mode"] == "api" and env.notes.sent == []


# ---------------------------------------------------------------- 工具

def test_disallowed_tool_with_rejection_no_redo(env):
    tool = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "WebFetch", "input": {}}]}}
    env.run.sub.append((1, stream(tool, rl(status="rejected", resetsAt=fut(3600)), err_result("x")), b""))
    with pytest.raises(ExtractorError, match="WebFetch"):
        env.go()
    assert env.run.modes() == ["sub"] and env.state()["mode"] == "api"


# ---------------------------------------------------------------- 時間

def test_redo_uses_remaining_of_same_deadline(env):
    async def slow_reject():
        await asyncio.sleep(0.5)
        return 1, stream(rl(status="rejected", resetsAt=fut(3600)), err_result("x")), b""
    env.run.sub.append(slow_reject)
    assert env.go(timeout=20) == "api"
    (_, t_sub, _), (_, t_api, _) = env.run.calls
    assert t_sub <= 20 and 18 < t_api < 19.6


def test_redo_skipped_when_under_10_sec(env):
    env.run.sub.append((1, stream(rl(status="rejected", resetsAt=fut(3600)), err_result("x")), b""))
    with pytest.raises(ExtractorError) as exc:
        env.go(timeout=9)
    assert exc.value.code == "cli" and env.run.modes() == ["sub"] and env.state()["mode"] == "api"
    assert claude_cli.REDO_MIN_SEC == 10


def test_under_1_sec_after_route_is_timeout_without_subprocess(env):
    with pytest.raises(ExtractorError) as exc:
        env.go(timeout=0.5)
    assert exc.value.code == "timeout" and env.run.calls == []
    env.set_api(3600)                                          # 直接走 API 的路徑也一樣
    with pytest.raises(ExtractorError) as exc:
        env.go(timeout=0.5)
    assert exc.value.code == "timeout" and env.run.calls == []


# ---------------------------------------------------------------- 狀態表讀寫失敗

def test_state_table_failure_does_not_fail_call(env, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    env.set_api(3600)
    monkeypatch.setattr(env.ex.route, "choose", boom)
    monkeypatch.setattr(env.ex.route, "apply", boom)
    assert env.go() == "sub"                                   # 讀不到 ⇒ 當 subscription
    env.run.sub.append((1, stream(rl(status="rejected", resetsAt=fut(3600)), err_result("x")), b""))
    assert env.go() == "api"                                   # 寫不進去仍照常重做


# ---------------------------------------------------------------- 環境變數

BASE_KEYS = {"PATH", "HOME", "CLAUDE_CONFIG_DIR", "LANG"}


def test_build_env_exact_keys(tmp_path):
    sub = build_env("/x/claude", tmp_path, tmp_path, TOKEN)
    api = build_env("/x/claude", tmp_path, tmp_path, api_key=KEY)
    assert set(sub) == BASE_KEYS | {"CLAUDE_CODE_OAUTH_TOKEN"}
    assert set(api) == BASE_KEYS | {"ANTHROPIC_API_KEY"}
    with pytest.raises(ValueError):
        build_env("/x/claude", tmp_path, tmp_path, TOKEN, api_key=KEY)
    with pytest.raises(ValueError):
        build_env("/x/claude", tmp_path, tmp_path)


def test_subprocess_env_per_mode(env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-parent")
    env.run.sub.append((1, stream(rl(status="rejected", resetsAt=fut(3600)), err_result("x")), b""))
    env.go()
    (m1, _, e1), (m2, _, e2) = env.run.calls
    assert (m1, m2) == ("sub", "api")
    assert set(e1) == BASE_KEYS | {"CLAUDE_CODE_OAUTH_TOKEN"} and e1["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert set(e2) == BASE_KEYS | {"ANTHROPIC_API_KEY"} and e2["ANTHROPIC_API_KEY"] == KEY


def test_api_mode_real_subprocess_env(tmp_path):
    """假 claude 腳本實際跑一次 API 模式：子程序環境只有 ANTHROPIC_API_KEY。"""
    from .test_claude_cli import make_cli
    script, rec = make_cli(tmp_path, output=intent("chat", description="hi"))
    key = tmp_path / "key"
    key.write_text(KEY)
    ex = ClaudeCliExtractor.api_only(str(script), str(key), "sonnet", tmp_path / "sb")
    assert asyncio.run(ex.extract_text("hi", [], "m1", "2027-01-15", 10)).description == "hi"
    r = json.loads(rec.read_text())
    assert set(r["env"]) - {"__CF_USER_TEXT_ENCODING", "PWD", "SHLVL", "_"} == BASE_KEYS | {"ANTHROPIC_API_KEY"}


# ---------------------------------------------------------------- 未設 API 金鑰檔

def test_without_api_key_file_no_routing(tmp_path, monkeypatch):
    from app.main import build_extractor
    db_path = tmp_path / "data" / "ledger.db"
    base = dict(line_channel_secret="s", line_channel_access_token="t", allowed_group_ids=frozenset(),
                data_dir=tmp_path / "data", claude_bin="/x/claude", claude_token_file=str(tmp_path / "tok"))
    ex = build_extractor(Settings(**base))
    assert ex.route is None and not ex._api_only
    migrate(db_path)
    ex2 = build_extractor(Settings(**base, anthropic_api_key_file=str(tmp_path / "k"), quota_switch_five_hour=0.8),
                          Database(db_path))
    assert ex2.route is not None and ex2.thresholds == {"five_hour": 0.8, "seven_day": 0.95}
    # 沒有路由時：被拒也不會改用 API、不碰 llm_route
    (tmp_path / "tok").write_text(TOKEN)
    ex = ClaudeCliExtractor("/x/claude", str(tmp_path / "tok"), "sonnet", tmp_path / "sb")
    ex._optional = []
    run = Runner()
    run.sub.append((1, stream(rl(status="rejected", resetsAt=fut(3600)), err_result("You've hit your limit")), b""))
    monkeypatch.setattr(ex, "_run", run)
    with pytest.raises(ExtractorError):
        asyncio.run(ex.extract_text("x", [], "m1", "2027-01-15", 20))
    assert run.modes() == ["sub"]


def test_api_key_only_mode(tmp_path):
    """CLAUDE_BIN＋API 金鑰檔、沒權杖檔 ⇒ 只用 API；兩者都沒有 ⇒ 停用；有權杖檔 ⇒ 照舊選路。"""
    from app.main import build_extractor
    base = dict(line_channel_secret="s", line_channel_access_token="t", allowed_group_ids=frozenset(),
                data_dir=tmp_path / "data", claude_bin="/x/claude", claude_model="opus",
                claude_text_model="sonnet")
    ex = build_extractor(Settings(**base, anthropic_api_key_file=str(tmp_path / "k")))
    assert ex._api_only and ex.route is None and ex.token_file == ""
    assert (ex.api_key_file, ex.model, ex.text_model) == (str(tmp_path / "k"), "opus", "sonnet")
    assert build_extractor(Settings(**base)) is None
    assert build_extractor(Settings(**{**base, "claude_bin": ""},
                                    anthropic_api_key_file=str(tmp_path / "k"))) is None
    db_path = tmp_path / "data" / "ledger.db"
    migrate(db_path)
    ex2 = build_extractor(Settings(**base, claude_token_file=str(tmp_path / "tok"),
                                   anthropic_api_key_file=str(tmp_path / "k")), Database(db_path))
    assert not ex2._api_only and ex2.route is not None


def test_api_key_only_mode_notifies_api_failure(tmp_path, monkeypatch):
    """只用 API 模式：有設 Telegram ⇒ API 失敗（金鑰檔讀不到）通知擁有者；沒設 ⇒ 只寫 log、照樣丟錯。"""
    from app.main import build_extractor
    base = dict(line_channel_secret="s", line_channel_access_token="t", allowed_group_ids=frozenset(),
                data_dir=tmp_path / "data", claude_bin="/x/claude",
                anthropic_api_key_file=str(tmp_path / "missing-key"))
    sent = []
    monkeypatch.setattr(Notifier, "send", lambda self, text: sent.append((self.token_file, self.chat_id, text)))
    ex = build_extractor(Settings(**base, telegram_bot_token_file=str(tmp_path / "tg"), telegram_chat_id="42"))
    assert ex._api_only and (ex.notifier.token_file, ex.notifier.chat_id) == (str(tmp_path / "tg"), "42")
    with pytest.raises(ExtractorError):
        asyncio.run(ex.extract_text("x", [], "m1", "2027-01-15", 20))
    assert sent == [(str(tmp_path / "tg"), "42", msg_api_failed("key"))]
    monkeypatch.undo()
    ex = build_extractor(Settings(**base))                          # 沒設 Telegram：真的 Notifier，只寫 log
    assert ex._api_only and not ex.notifier.token_file
    with pytest.raises(ExtractorError):
        asyncio.run(ex.extract_text("x", [], "m1", "2027-01-15", 20))


def test_settings_thresholds(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    base = "LINE_CHANNEL_SECRET=s\nLINE_CHANNEL_ACCESS_TOKEN=t\n"
    envf.write_text(base)
    s = Settings.load(envf)
    assert (s.quota_switch_five_hour, s.quota_switch_seven_day, s.anthropic_api_key_file) == (0.95, 0.95, "")
    envf.write_text(base + "QUOTA_SWITCH_FIVE_HOUR=0.9\nQUOTA_SWITCH_SEVEN_DAY=1\nANTHROPIC_API_KEY_FILE=/a/k\n"
                    "TELEGRAM_BOT_TOKEN_FILE=/a/t\nTELEGRAM_CHAT_ID=123\n")
    s = Settings.load(envf)
    assert (s.quota_switch_five_hour, s.quota_switch_seven_day) == (0.9, 1.0)
    assert (s.anthropic_api_key_file, s.telegram_bot_token_file, s.telegram_chat_id) == ("/a/k", "/a/t", "123")
    for bad in ("0", "1.01", "-0.5", "abc", "nan"):
        envf.write_text(base + f"QUOTA_SWITCH_SEVEN_DAY={bad}\n")
        with pytest.raises(ValueError):
            Settings.load(envf)
    envf.write_text(base + "ANTHROPIC_API_KEY_FILE=relative/key\n")
    with pytest.raises(ValueError):
        Settings.load(envf)


# ---------------------------------------------------------------- 通知

def test_notifier_unconfigured_only_logs(caplog):
    caplog.set_level(logging.INFO, logger="app.notify")
    n = Notifier("", "", "Asia/Kuala_Lumpur")

    async def main():
        n.send(msg_back())
        assert not n._tasks
    asyncio.run(main())
    assert msg_back() in caplog.text


def test_notifier_sends_and_failure_is_logged_without_token(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    tok = "123456:SECRET-bot-token"
    tf = tmp_path / "tg"
    tf.write_text(tok + "\n")
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, json={"ok": True})
    n = Notifier(str(tf), "42", "UTC", transport=httpx.MockTransport(handler))

    async def ok():
        n.send("hello")
        await n.drain()
    asyncio.run(ok())
    assert seen == [(f"https://api.telegram.org/bot{tok}/sendMessage", {"chat_id": "42", "text": "hello"})]

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {req.url}")
    n2 = Notifier(str(tf), "42", "UTC", transport=httpx.MockTransport(boom))

    async def fail():
        n2.send("hello")             # 不阻塞、不丟例外
        await n2.drain()
    asyncio.run(fail())
    assert "Telegram 通知失敗" in caplog.text and tok not in caplog.text and "[masked-token]" in caplog.text


def test_notify_failure_does_not_affect_reply(env, monkeypatch):
    def boom(text):
        raise RuntimeError("telegram down")
    monkeypatch.setattr(env.notes, "send", boom)
    env.run.sub.append((0, stream(rl(status="rejected", resetsAt=fut(3600)), ok_result("sub")), b""))
    assert env.go() == "sub" and env.state()["mode"] == "api"


def test_messages_have_no_user_data(env):
    env.run.sub.append((0, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, fut(DAY)))), ok_result("sub")),
                        b""))
    env.go()
    env.set(retry_at=utc_iso(datetime.now(UTC) - timedelta(seconds=1)))
    env.run.sub.append((0, stream({"type": "system"}, ok_result("sub")), b""))     # 試回成功、沒用量資料
    env.go()
    n = Notifier(tz="Asia/Kuala_Lumpur")
    texts = env.notes.sent + [msg_auth(n, datetime(2026, 12, 16, 10, 30, tzinfo=UTC)), msg_api_failed("billing"),
                              msg_switch_usage(n, "seven_day", "96%", datetime(2026, 12, 21, 7, tzinfo=UTC), True)]
    assert len(env.notes.sent) == 3 and msg_missing_report() in env.notes.sent
    assert "12/16 18:30" in texts[3] and "12/21 15:00 之後有人用到時，會自動試著切回訂閱" in texts[5]
    for t in texts:
        assert t.startswith("🧾 記帳機器人｜") and USER_TEXT not in t and "阿明" not in t and TOKEN not in t


def test_missing_report_notice_rate_limited(env):
    for _ in range(3):
        env.run.sub.append((0, stream({"type": "system"}, ok_result("sub")), b""))
        env.go()
    assert env.notes.sent == [msg_missing_report()] and env.state()["mode"] == "subscription"
    env.set(missing_report_noticed_at=utc_iso(datetime.now(UTC) - timedelta(hours=25)))
    env.run.sub.append((0, stream({"type": "system"}, ok_result("sub")), b""))
    env.go()
    assert len(env.notes.sent) == 2


def test_api_failure_notice_at_most_hourly(env):
    env.set_api(3600)
    env.run.api.extend([(1, stream(err_result("Your credit balance is too low")), b"")] * 2)
    for _ in range(2):
        with pytest.raises(ExtractorError):
            env.go()
    assert env.notes.sent == [msg_api_failed("billing")]
    env.ex._api_fail_noticed -= 3601
    env.key_file.write_text("garbage")
    with pytest.raises(ExtractorError) as exc:
        env.go()
    assert exc.value.code == "token" and env.notes.sent[-1] == msg_api_failed("key")
    assert env.run.modes() == ["api", "api"]
    # 逾時不算 API 失敗：發的是「模型逾時」（RD-09）
    env.ex._api_fail_noticed -= 3601
    env.key_file.write_text(KEY)
    env.run.api.append(ExtractorError("timeout", "x"))
    with pytest.raises(ExtractorError):
        env.go()
    assert len(env.notes.sent) == 3 and env.notes.sent[-1] == msg_model_failed("timeout", 1)


def test_api_failure_kinds():
    assert quota.api_failure_kind(None) == "key"
    assert quota.api_failure_kind(quota.outcome(1, stream(err_result("x", api_error_status=401)), b"")) == "key"
    assert quota.api_failure_kind(quota.outcome(1, stream(err_result("You have reached your USAGE LIMIT")),
                                                b"")) == "billing"
    assert quota.api_failure_kind(quota.outcome(1, stream(err_result("overloaded")), b"")) == "other"


def test_state_change_logged(env, caplog):
    caplog.set_level(logging.DEBUG)
    env.run.sub.append((0, stream(rl(status="allowed_warning", **uw(seven_day=(0.97, fut(DAY)))), ok_result("sub")),
                        b""))
    env.go()
    assert "subscription→api" in caplog.text and "seven_day 97%" in caplog.text
    assert "seven_day=0.97" in caplog.text
    assert TOKEN not in caplog.text and KEY not in caplog.text


# ---------------------------------------------------------------- migration

def test_migration_v17_to_v18(tmp_path):
    path = tmp_path / "ledger.db"
    conn = connect(path)
    for step in MIGRATIONS[:17]:
        if callable(step):
            step(conn)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
    conn.execute("PRAGMA user_version = 17")
    conn.close()
    assert migrate(path) == len(MIGRATIONS)
    with Database(path).read() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM llm_route")]
        assert len(rows) == 1
        row = rows[0]
        assert (row["id"], row["mode"], row["retry_at"], row["version"], row["auth_failed_at"]) == \
            (1, "subscription", None, 0, None)
        parse_iso(row["updated_at"])
        assert len(row["updated_at"]) == len(utc_iso())
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO llm_route (id, mode, updated_at) VALUES (2, 'api', 'x')")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE llm_route SET mode='other' WHERE id=1")
    assert migrate(path) == len(MIGRATIONS)                                   # 重跑不動


# ---------------------------------------------------------------- smoke_text.py --api

SMOKE_FAKE = r'''#!{python}
import json, os, sys
mode = {mode!r}
if "--help" in sys.argv:
    print({help!r}); sys.exit(0)
if sys.argv[1:3] == ["auth", "status"]:
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
    src = "ANTHROPIC_API_KEY" if os.environ.get("ANTHROPIC_API_KEY") else "none"
    print(json.dumps({{"loggedIn": True, "authMethod": "oauth_token" if mode == "badauth" else "api_key",
                      "apiKeySource": src}}))
    sys.exit(0)
sys.stdin.read()
if mode == "modelfail":
    print(json.dumps({{"type": "result", "is_error": True, "result": "Invalid API key"}})); sys.exit(1)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "structured_output": {out}}}))
'''


def _smoke(tmp_path, monkeypatch, mode, key=KEY):
    import importlib.util
    from app.extractor.claude_cli import REQUIRED_FLAGS
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("smoke_text_mod", root / "scripts" / "smoke_text.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    d = tmp_path / mode
    d.mkdir()
    py = d / "py"
    py.symlink_to(sys.executable)
    script = d / "claude"
    script.write_text(SMOKE_FAKE.format(python=str(py), mode=mode, help=" ".join(REQUIRED_FLAGS),
                                        out=repr(intent("expense", amount="120", payer="m2"))))
    script.chmod(0o755)
    keyf = d / "key"
    if key is not None:
        keyf.write_text(key)
    monkeypatch.setattr(sys, "argv", ["smoke_text.py", "--api", "--claude", str(script), "--api-key-file", str(keyf)])
    return mod.main()


@pytest.mark.parametrize("mode,key,code", [("ok", KEY, 0), ("badauth", KEY, 1), ("modelfail", KEY, 1),
                                           ("ok", None, 1), ("ok", TOKEN, 1)])
def test_smoke_text_api_exit_codes(tmp_path, monkeypatch, capsys, mode, key, code):
    assert _smoke(tmp_path, monkeypatch, mode, key) == code
    out = capsys.readouterr().out
    assert KEY not in out


# ---------------------------------------------------------------- codex review 修正

def test_rejected_only_in_stderr_no_redo_raises_cli_not_schema(env):
    """不重做時不丟 schema（worker 對 schema 錯會重試 ⇒ 繞過 10 秒門檻起付費呼叫）。"""
    env.run.sub.append((1, b"", f"You've hit your limit {TOKEN}\n".encode()))
    with pytest.raises(ExtractorError) as exc:
        env.go(timeout=9)
    assert exc.value.code == "cli" and TOKEN not in str(exc.value) and "被拒" in exc.value.detail
    assert env.run.modes() == ["sub"] and env.state()["mode"] == "api"


@pytest.mark.parametrize("token_bad", [False, True])
def test_redo_rechecks_10_sec_right_before_api_subprocess(env, monkeypatch, token_bad):
    """冷啟動 --help 吃掉時間使剩餘掉到 10 秒以下 ⇒ 不起 API 子程序、丟原本訂閱那次的錯。"""
    env.ex._optional = None

    async def slow_flags(self, e, cwd, cred):
        if "ANTHROPIC_API_KEY" in e:
            await asyncio.sleep(1.5)
        self._optional = []
        return []
    monkeypatch.setattr(claude_cli.ClaudeCliExtractor, "_flags", slow_flags)
    if token_bad:
        env.token_file.write_text("garbage")
    else:
        env.run.sub.append((1, b"", b"You've hit your limit\n"))
    with pytest.raises(ExtractorError) as exc:
        env.go(timeout=11)
    assert exc.value.code == ("token" if token_bad else "cli")
    assert "api" not in env.run.modes() and msg_api_failed("other") not in env.notes.sent


def test_huge_numbers_do_not_fail_call(env):
    huge = int("1" + "0" * 400)
    raw = ('{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","rateLimitType":"five_hour",'
           f'"utilization":{huge},"resetsAt":{huge},'
           f'"unifiedWindows":{{"seven_day":{{"utilization":1e308,"resetsAt":{huge}}}}}}}}}\n').encode()
    assert not quota._usable(huge) and quota.trusted_reset(huge, datetime.now(UTC)) is None
    assert quota.pct(1e308) == "10000%"
    env.run.sub.append((0, raw + stream(ok_result("sub")), b""))
    assert env.go() == "sub"
    st = env.state()
    assert st["mode"] == "api" and st["reason"] == "seven_day" and close(env.retry_in(), 1800)
    assert "週額度已經用到 10000%" in env.notes.sent[0]


def test_auth_failed_at_never_moves_back(env):
    store = RouteStore(env.db)
    later = datetime.now(UTC)
    earlier = later - timedelta(seconds=20)
    sw = quota.Switch(later + timedelta(minutes=30), "auth", "auth", False)
    store.apply(Observation(utc_iso(later), False, sw, auth=True), later)
    store.apply(Observation(utc_iso(earlier), False, sw, auth=True), earlier)   # 較早判定、較晚提交
    assert env.state()["auth_failed_at"] == utc_iso(later)
    # 起跑在兩次失效之間的成功呼叫不清掉記號
    between = utc_iso(later - timedelta(seconds=10))
    store.apply(Observation(between, True), datetime.now(UTC))
    assert env.state()["auth_failed_at"] == utc_iso(later)


@pytest.mark.parametrize("content,ok", [
    ("sk-ant-api03-abc", True), ("sk-ant-usr01-abc", True),
    ("sk-ant-oat01-abc", False), ("sk-ant-admin01-abc", False), ("sk-other", False), ("sk-ant-usr 01", False),
])
def test_read_api_key_prefixes(tmp_path, content, ok):
    from app.extractor.claude_cli import read_api_key
    f = tmp_path / "k"
    f.write_text(content + "\n")
    if ok:
        assert read_api_key(str(f)) == content
    else:
        with pytest.raises(ExtractorError) as ei:
            read_api_key(str(f))
        assert ei.value.code == "token"
