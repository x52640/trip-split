"""模型用量記錄與暴增通知（擁有者後台規格 §5.1、§5.3、§8「用量」「暴增」）。

子程序用假的 claude 腳本（真的子程序）：逾時、取消、提早結束都是真的；不連網、不呼叫真模型。
解析用 tests/fixtures/usage_results.json（部署中的 CLI 實測樣本）。
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import usage
from app.config import Settings
from app.db import Database, connect, migrate
from app.extractor import ExtractorError, MemberRef
from app.extractor import claude_cli, prefer
from app.extractor.claude_cli import REQUIRED_FLAGS, ClaudeCliExtractor
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import build_extractor, create_app
from app.notify import Notifier
from app.usage import AlertConfig, UsageCall, UsageRecorder, UsageRow

from .conftest import GROUP, JPEG, image_at, intent, post_events

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "usage_results.json").read_text(encoding="utf-8"))
TOKEN = "sk-ant-oat01-testtoken"
KEY = "sk-ant-api03-testkey"


def fixture_result(name: str) -> dict:
    (sample,) = FIXTURES[name]
    return copy.deepcopy(next(e for e in sample["events"] if e.get("type") == "result"))


def fixture_stream(name: str, output: dict | None = None) -> tuple[str, int]:
    """fixture 的事件串流（result 補上 structured_output）→ (stdout, returncode)。"""
    (sample,) = FIXTURES[name]
    lines = []
    for ev in copy.deepcopy(sample["events"]):
        if ev.get("type") == "result" and output is not None:
            ev["structured_output"] = output
        lines.append(json.dumps(ev))
    return "\n".join(lines) + "\n", sample["returncode"]


# ---------------------------------------------------------------- 假 claude 腳本

FAKE = r'''#!{python}
import json, os, signal, sys, time
D = {dir!r}
if "--help" in sys.argv:
    print({help!r})
    sys.exit(0)
which = "sub" if "CLAUDE_CODE_OAUTH_TOKEN" in os.environ else "api"
with open(os.path.join(D, "calls.log"), "a") as f:
    f.write(which + "\n")
spec = json.load(open(os.path.join(D, which + ".json")))
if spec.get("exit_now"):
    sys.exit(3)
sys.stdin.read()
if spec.get("stubborn"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if spec.get("sleep"):
    with open(os.path.join(D, which + ".pid"), "w") as f:
        f.write(str(os.getpid()))
    time.sleep(spec["sleep"])
sys.stdout.write(spec.get("stdout", ""))
sys.stdout.flush()
sys.exit(spec.get("code", 0))
'''


class Cli:
    """假 claude：訂閱／API 各自的行為寫在 sub.json／api.json；calls.log 記每次模型呼叫（不含 --help）。"""

    def __init__(self, tmp_path: Path):
        self.dir = tmp_path / "cli"
        self.dir.mkdir()
        py = tmp_path / "py"          # shebang 不能含空白：用符號連結指到目前的 python
        if not py.exists():
            py.symlink_to(sys.executable)
        self.script = self.dir / "claude"
        self.script.write_text(FAKE.format(python=str(py), dir=str(self.dir), help=" ".join(REQUIRED_FLAGS)))
        self.script.chmod(0o755)
        self.set("sub", ok("sub_text"))
        self.set("api", ok("api_text"))

    def set(self, which: str, spec: dict) -> None:
        (self.dir / f"{which}.json").write_text(json.dumps(spec))

    def calls(self) -> list[str]:
        p = self.dir / "calls.log"
        return p.read_text().split() if p.exists() else []

    def pid(self, which: str) -> int | None:
        p = self.dir / f"{which}.pid"
        return int(p.read_text()) if p.exists() and p.read_text() else None


def ok(name: str = "sub_text", output: dict | None = None) -> dict:
    out, code = fixture_stream(name, output if output is not None else intent("chat"))
    return {"stdout": out, "code": code}


def raw(*events: dict, code: int = 0) -> dict:
    return {"stdout": "".join(json.dumps(e) + "\n" for e in events), "code": code}


class FakeNotifier(Notifier):
    def __init__(self, on_send=None):
        super().__init__(tz="UTC")
        self.sent: list[str] = []
        self.on_send = on_send

    def send(self, text: str) -> None:
        if self.on_send:
            self.on_send(text)
        self.sent.append(text)


def new_db(tmp_path: Path, name: str = "ledger.db") -> Database:
    path = tmp_path / name
    migrate(path)
    _seed_groups(path)
    return Database(path)


def _seed_groups(path: Path) -> None:
    """測試用的群組（UsageRecorder 只把用量記在還存在的群組上；不存在＝已刪除，寫 NULL）。"""
    with connect(path) as conn:
        conn.executemany("INSERT OR IGNORE INTO groups (group_id, created_at, trip_ref) VALUES (?, 't', 'legacy')",
                         [(g,) for g in ("Cg1", "Cg2", "Cg9")])


def rows(db: Database) -> list[dict]:
    with db.read() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM llm_usage ORDER BY usage_id")]


class Env:
    def __init__(self, tmp_path: Path, routed: bool = False, recorder: UsageRecorder | None = None):
        self.cli = Cli(tmp_path)
        self.db = new_db(tmp_path)
        self.notes = FakeNotifier()
        self.rec = recorder or UsageRecorder(self.db, AlertConfig(), self.notes)
        self.token_file = tmp_path / "token"
        self.token_file.write_text(TOKEN + "\n")
        self.key_file = tmp_path / "key"
        self.key_file.write_text(KEY + "\n")
        kw = dict(api_key_file=str(self.key_file), db=self.db, notifier=self.notes) if routed else {}
        self.ex = ClaudeCliExtractor(str(self.cli.script), str(self.token_file), "sonnet", tmp_path / "sb",
                                     usage=self.rec, **kw)

    def text(self, timeout: float = 10, group: str | None = "Cg1"):
        async def go():
            tok = usage.CURRENT_GROUP.set(group)
            try:
                return await self.ex.extract_text("晚餐 100", [], "m1", "2027-01-15", timeout)
            finally:
                usage.CURRENT_GROUP.reset(tok)
        return go()

    def run(self, coro):
        """跑一次呼叫並等用量寫完；回傳 (結果或例外, 用量列)。"""
        async def go():
            try:
                res = await coro
            except BaseException as exc:   # noqa: BLE001
                res = exc
            await self.rec.drain(10)
            return res
        res = asyncio.run(go())
        return res, rows(self.db)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def routed(tmp_path):
    return Env(tmp_path, routed=True)


# ---------------------------------------------------------------- 解析（fixture）

def test_parse_fixture_model_usage_preferred():
    p = usage.parse_result(fixture_result("sub_text"))
    assert p == {"model": "claude-sonnet-5-5", "input_tokens": 2, "output_tokens": 569,
                 "cache_read_tokens": 11276, "cache_write_tokens": 324,
                 "cost_usd": pytest.approx(0.0081176)}
    assert usage.parse_result(fixture_result("sub_image"))["model"] == "claude-opus-5-5"
    # usage 與 modelUsage 不一致時以 modelUsage 為準
    r = fixture_result("api_text")
    r["usage"]["output_tokens"] = 1
    assert usage.parse_result(r)["output_tokens"] == 569


def test_parse_usage_only_when_no_model_usage():
    r = fixture_result("sub_text")
    del r["modelUsage"]
    r["usage"]["output_tokens"] = 77
    p = usage.parse_result(r)
    assert (p["input_tokens"], p["output_tokens"], p["cache_read_tokens"], p["cache_write_tokens"]) == \
        (2, 77, 11276, 324)
    assert p["model"] is None                      # 沒有 modelUsage → 呼叫端用 --model 的值
    assert p["cost_usd"] == pytest.approx(0.0081176)


def test_parse_nothing_is_null():
    r = fixture_result("sub_text")
    for k in ("modelUsage", "usage", "total_cost_usd"):
        del r[k]
    assert usage.parse_result(r) == {"model": None, "input_tokens": None, "output_tokens": None,
                                     "cache_read_tokens": None, "cache_write_tokens": None, "cost_usd": None}
    assert usage.parse_result(None)["input_tokens"] is None


def test_parse_input_without_output_all_four_null():
    r = fixture_result("sub_text")
    del r["modelUsage"]["claude-sonnet-5-5"]["outputTokens"]
    p = usage.parse_result(r)
    assert [p[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")] == [None] * 4
    r = fixture_result("sub_text")
    del r["modelUsage"]
    r["usage"]["output_tokens"] = "569"            # 型別錯 = 拿不到
    assert usage.parse_result(r)["input_tokens"] is None


def test_parse_missing_cache_is_zero_and_cost_fallback():
    r = fixture_result("api_text")
    m = r["modelUsage"]["claude-sonnet-5-5"]
    del m["cacheReadInputTokens"], m["cacheCreationInputTokens"], r["total_cost_usd"]
    p = usage.parse_result(r)
    assert (p["cache_read_tokens"], p["cache_write_tokens"]) == (0, 0)
    assert p["cost_usd"] == pytest.approx(m["costUSD"])          # total_cost_usd 沒有 → costUSD 相加
    m["costUSD"] = "x"
    assert usage.parse_result(r)["cost_usd"] is None


def test_parse_wrong_types_never_raise():
    for bad in ({"modelUsage": "x"}, {"modelUsage": {"m": "x"}}, {"usage": [1]}, {"total_cost_usd": True},
                {"total_cost_usd": float("nan")}, {"modelUsage": {"m": {"inputTokens": -1, "outputTokens": 1}}},
                {"modelUsage": {"m": {"inputTokens": 1.5, "outputTokens": 1}}}, {"total_cost_usd": 10 ** 400}):
        p = usage.parse_result(bad)
        assert p["input_tokens"] is None and p["cost_usd"] is None


def test_bad_model_fixture_is_error_with_zero_tokens(env):
    """錯的模型名：exit 1、is_error、subtype success、modelUsage {} → usage 全 0、金額 0、outcome error。"""
    env.cli.set("sub", ok("sub_bad_model"))
    res, rs = env.run(env.text())
    assert isinstance(res, ExtractorError)
    (r,) = rs
    assert (r["outcome"], r["model"], r["input_tokens"], r["output_tokens"], r["cost_usd"]) == \
        ("error", "sonnet", 0, 0, 0)


@pytest.mark.parametrize("name", ["sub_text", "sub_image", "api_text", "api_image"])
def test_fixture_through_real_subprocess(tmp_path, name):
    env = Env(tmp_path)
    env.cli.set("sub", ok(name))
    res, (r,) = env.run(env.text())
    assert res.intent == "chat"
    expect = usage.parse_result(fixture_result(name))
    assert r["outcome"] == "ok" and r["model"] == expect["model"]
    assert (r["input_tokens"], r["output_tokens"], r["cost_usd"]) == \
        (expect["input_tokens"], expect["output_tokens"], pytest.approx(expect["cost_usd"]))
    assert (r["group_id"], r["kind"], r["route"]) == ("Cg1", "text", "subscription")


# ---------------------------------------------------------------- outcome

RESULT_OK = {"type": "result", "is_error": False, "structured_output": intent("chat")}


@pytest.mark.parametrize("spec,outcome", [
    (raw({**RESULT_OK, "is_error": True}), "error"),
    (raw({**RESULT_OK, "subtype": "error_max_turns"}), "error"),
    (raw(RESULT_OK, code=1), "error"),
    (raw({"type": "system"}), "error"),                       # 沒有 result 事件
    (raw(RESULT_OK), "ok"),                                   # 沒有 subtype 也算 ok（跟 quota.outcome 一致）
    (raw({**RESULT_OK, "subtype": "success"}), "ok"),
])
def test_outcome_follows_quota_outcome(tmp_path, spec, outcome):
    env = Env(tmp_path)
    env.cli.set("sub", spec)
    _, (r,) = env.run(env.text())
    assert r["outcome"] == outcome
    assert r["input_tokens"] is None and r["cost_usd"] is None          # 這些 result 沒有用量欄位


def test_timeout_row_has_null_numbers(env):
    env.cli.set("sub", {**ok(), "sleep": 30})
    t0 = time.monotonic()
    res, (r,) = env.run(env.text(timeout=1.5))
    assert isinstance(res, ExtractorError) and res.code == "timeout"
    assert time.monotonic() - t0 < 8
    assert r["outcome"] == "timeout"
    assert [r[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                           "cost_usd")] == [None] * 5
    with pytest.raises(ProcessLookupError):
        os.kill(env.cli.pid("sub"), 0)


def test_cancel_after_start_records_cancelled_and_reraises(env):
    env.cli.set("sub", {**ok(), "sleep": 30})

    async def go():
        task = asyncio.create_task(env.text())
        while env.cli.pid("sub") is None:
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await env.rec.drain(10)

    asyncio.run(go())
    (r,) = rows(env.db)
    assert r["outcome"] == "cancelled" and r["input_tokens"] is None
    with pytest.raises(ProcessLookupError):
        os.kill(env.cli.pid("sub"), 0)


def test_early_exit_broken_pipe_is_error_and_reraised(env):
    """子程序沒讀 stdin 就結束：寫 stdin 丟 BrokenPipeError／ConnectionResetError → error，例外照丟。"""
    env.cli.set("sub", {"exit_now": True})
    call = UsageCall("image", "subscription", "sonnet", "Cg1")

    async def go():
        cwd = env.cli.dir
        with pytest.raises((BrokenPipeError, ConnectionResetError)):
            await env.ex._run([str(env.cli.script)], {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN, "PATH": "/usr/bin:/bin"},
                              cwd, b"x" * (4 * 1024 * 1024), 10, TOKEN, call=call)
        await env.rec.drain(10)

    asyncio.run(go())
    (r,) = rows(env.db)
    assert (r["outcome"], r["kind"], r["input_tokens"]) == ("error", "image", None)


def test_early_exit_without_result_is_error(env):
    """子程序提早結束（沒讀完 stdin、沒輸出 result）→ 記 error；呼叫照原本的錯誤處理失敗。"""
    env.cli.set("sub", {"exit_now": True})
    res, (r,) = env.run(env.text())
    assert isinstance(res, (ExtractorError, BrokenPipeError, ConnectionResetError))
    assert r["outcome"] == "error"


def test_rejected_by_check_tools_or_schema_still_ok(env):
    tool = raw({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "WebSearch"}]}},
               {**RESULT_OK, "subtype": "success"})
    env.cli.set("sub", tool)
    res, rs = env.run(env.text())
    assert isinstance(res, ExtractorError) and "WebSearch" in str(res)
    assert [r["outcome"] for r in rs] == ["ok"]
    env.cli.set("sub", raw({**RESULT_OK, "structured_output": {"nope": 1}}))
    res, rs = env.run(env.text())
    assert isinstance(res, ExtractorError) and res.code == "schema"
    assert [r["outcome"] for r in rs] == ["ok", "ok"]


def test_help_not_recorded_and_kinds(tmp_path, env):
    img = tmp_path / "a.jpg"
    img.write_bytes(JPEG)
    env.cli.set("sub", ok(output={"receipts": [], "needs_clarification": False}))
    env.run(env.ex.extract([img], "x", [MemberRef("m1", "A")], "m1", claude_cli.CommandConstraints(), 10))
    env.run(env.ex.extract_fx(img, 10))
    _, rs = env.run(env.text())
    assert env.ex._optional is not None                    # --help 跑過了
    assert env.cli.calls() == ["sub"] * 3
    assert [r["kind"] for r in rs] == ["image", "fx", "text"]   # --help 不記，一次呼叫一列
    assert [r["group_id"] for r in rs] == [None, None, "Cg1"]   # 沒有群組情境＝NULL


def test_not_started_or_unreadable_credentials_not_recorded(tmp_path, routed):
    # 讀不到訂閱權杖（只訂閱模式）→ 沒起子程序
    (tmp_path / "s").mkdir()
    sub_only = Env(tmp_path / "s")
    sub_only.token_file.write_text("garbage")
    res, rs = sub_only.run(sub_only.text())
    assert isinstance(res, ExtractorError) and res.code == "token" and rs == []
    # 剩餘時間不夠 → _NotStarted，沒起子程序
    res, rs = routed.run(routed.text(timeout=0.5))
    assert isinstance(res, ExtractorError) and res.code == "timeout" and rs == []
    # 只用 API、讀不到金鑰
    api = ClaudeCliExtractor.api_only(str(routed.cli.script), str(tmp_path / "nokey"), "sonnet", tmp_path / "sb2",
                                      usage=routed.rec)
    res, rs = routed.run(api.extract_text("x", [], "m1", "2027-01-15", 10))
    assert isinstance(res, ExtractorError) and res.code == "token" and rs == []
    assert routed.cli.calls() == []


REJECT = raw({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1}},
             {"type": "result", "subtype": "success", "is_error": True, "result": "You've hit your limit"}, code=1)


def test_rejected_then_api_redo_two_rows(routed):
    routed.cli.set("sub", REJECT)
    res, rs = routed.run(routed.text(timeout=20))
    assert res.intent == "chat"
    assert [(r["route"], r["outcome"]) for r in rs] == [("subscription", "error"), ("api", "ok")]
    assert {r["group_id"] for r in rs} == {"Cg1"} and rs[1]["model"] == "claude-sonnet-5-5"


def test_rejected_then_not_started_one_row(routed, monkeypatch):
    routed.cli.set("sub", REJECT)
    monkeypatch.setattr(claude_cli, "REDO_MIN_SEC", 1000)
    res, rs = routed.run(routed.text(timeout=20))
    assert isinstance(res, ExtractorError)
    assert [r["route"] for r in rs] == ["subscription"] and routed.cli.calls() == ["sub"]


def test_unreadable_token_then_api_one_row(routed):
    routed.token_file.write_text("garbage")
    res, rs = routed.run(routed.text(timeout=20))
    assert res.intent == "chat"
    assert [r["route"] for r in rs] == ["api"]


def test_db_locked_submit_does_not_block_api_redo(tmp_path):
    """用量表那個 DB 被鎖住：submit 不等待，訂閱被拒後 API 重做照樣馬上啟動；鎖放開後兩列都寫進去。"""
    locked = new_db(tmp_path, "usage.db")
    rec = UsageRecorder(locked, AlertConfig(), FakeNotifier())
    env = Env(tmp_path, routed=True, recorder=rec)
    env.cli.set("sub", REJECT)
    holder = connect(locked.path)
    holder.execute("BEGIN IMMEDIATE")

    async def go():
        t0 = time.monotonic()
        res = await env.text(timeout=20)
        elapsed = time.monotonic() - t0
        assert env.cli.calls() == ["sub", "api"]
        holder.execute("ROLLBACK")
        await rec.drain(10)
        return res, elapsed

    try:
        res, elapsed = asyncio.run(go())
    finally:
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()
    assert res.intent == "chat" and elapsed < 4
    assert sorted(r["route"] for r in rows(locked)) == ["api", "subscription"]   # 兩筆都在等鎖，先後不定


def test_write_failure_does_not_affect_result(tmp_path, caplog):
    broken = Database(tmp_path / "nothing.db")          # 沒 migrate：沒有 llm_usage 表
    env = Env(tmp_path, recorder=UsageRecorder(broken, AlertConfig(), FakeNotifier()))
    with caplog.at_level(logging.WARNING, logger="app.usage"):
        res, _ = env.run(env.text())
    assert res.intent == "chat"
    assert "用量寫入失敗" in caplog.text


def test_submit_without_loop_only_logs(tmp_path, caplog):
    rec = UsageRecorder(new_db(tmp_path), AlertConfig(), FakeNotifier())
    with caplog.at_level(logging.WARNING, logger="app.usage"):
        rec.submit(usage.make_row(UsageCall("text", "api", "m", None), "ok"))
    assert "沒有執行中的 event loop" in caplog.text


def test_scripts_extractors_do_not_record(tmp_path, env):
    """腳本自己建的 extractor 不接 recorder → 不記；也不會自己去開正式 DB。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    try:
        import bench_extract as be
    finally:
        sys.path.pop(0)
    ex, _ = be.build_extractor(str(env.cli.script), str(env.token_file), "", "sonnet", tmp_path / "sb3")
    assert ex.usage is None
    plain = ClaudeCliExtractor(str(env.cli.script), str(env.token_file), "sonnet", tmp_path / "sb4")
    res, rs = env.run(plain.extract_text("x", [], "m1", "2027-01-15", 10))
    assert res.intent == "chat" and rs == [] and plain.usage is None
    root = Path(__file__).resolve().parents[1] / "scripts"
    for name in ("smoke_text.py", "regress_real.py", "bench_extract.py"):
        assert "usage=" not in (root / name).read_text(encoding="utf-8"), name


# ---------------------------------------------------------------- 建構（main.build_extractor）

def _settings(tmp_path: Path, script: Path, **kw) -> Settings:
    return Settings(line_channel_secret="s", line_channel_access_token="t", allowed_group_ids=frozenset(),
                    data_dir=tmp_path / "data", claude_bin=str(script), **kw)


@pytest.mark.parametrize("mode", ["subscription", "routed", "api"])
def test_build_extractor_all_modes_record_and_notify(tmp_path, mode):
    cli = Cli(tmp_path)
    tg = tmp_path / "tg"
    tg.write_text("123:abc")
    (tmp_path / "token").write_text(TOKEN)
    (tmp_path / "key").write_text(KEY)
    creds = {"subscription": dict(claude_token_file=str(tmp_path / "token")),
             "routed": dict(claude_token_file=str(tmp_path / "token"), anthropic_api_key_file=str(tmp_path / "key")),
             "api": dict(anthropic_api_key_file=str(tmp_path / "key"))}[mode]
    s = _settings(tmp_path, cli.script, telegram_bot_token_file=str(tg), telegram_chat_id="42",
                  usage_alert_group_daily_calls=7, usage_usd_twd=31.5, **creds)
    migrate(s.db_path)
    _seed_groups(s.db_path)
    ex = build_extractor(s, Database(s.db_path))
    assert isinstance(ex.usage, UsageRecorder)
    assert ex.usage.notifier.enabled and ex.notifier is ex.usage.notifier      # 只訂閱模式也接得到 Telegram
    assert (ex.usage.config.group_daily_calls, ex.usage.config.usd_twd) == (7, 31.5)

    async def go():
        tok = usage.CURRENT_GROUP.set("Cg9")
        try:
            out = await ex.extract_text("x", [], "m1", "2027-01-15", 10)
        finally:
            usage.CURRENT_GROUP.reset(tok)
        await ex.usage.drain(10)
        return out

    assert asyncio.run(go()).intent == "chat"
    (r,) = rows(Database(s.db_path))
    assert (r["group_id"], r["route"]) == ("Cg9", "api" if mode == "api" else "subscription")


def test_build_extractor_without_telegram_logs_only(tmp_path):
    cli = Cli(tmp_path)
    (tmp_path / "token").write_text(TOKEN)
    ex = build_extractor(_settings(tmp_path, cli.script, claude_token_file=str(tmp_path / "token")))
    assert ex.usage is not None and not ex.usage.notifier.enabled


def test_settings_usage_env(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("LINE_CHANNEL_SECRET=s\nLINE_CHANNEL_ACCESS_TOKEN=t\n")
    s = Settings.load(env)
    assert (s.usage_alert_group_daily_calls, s.usage_alert_total_daily_calls, s.usage_alert_skip_owner,
            s.usage_usd_twd) == (100, 300, False, 32.0)
    env.write_text("LINE_CHANNEL_SECRET=s\nLINE_CHANNEL_ACCESS_TOKEN=t\nUSAGE_ALERT_GROUP_DAILY_CALLS=5\n"
                   "USAGE_ALERT_TOTAL_DAILY_CALLS=9\nUSAGE_ALERT_SKIP_OWNER=1\nUSAGE_USD_TWD=30.5\n")
    s = Settings.load(env)
    assert (s.usage_alert_group_daily_calls, s.usage_alert_total_daily_calls, s.usage_alert_skip_owner,
            s.usage_usd_twd) == (5, 9, True, 30.5)
    for bad in ("USAGE_ALERT_GROUP_DAILY_CALLS=0", "USAGE_ALERT_TOTAL_DAILY_CALLS=x", "USAGE_USD_TWD=-1",
                "USAGE_USD_TWD=nan"):
        env.write_text(f"LINE_CHANNEL_SECRET=s\nLINE_CHANNEL_ACCESS_TOKEN=t\n{bad}\n")
        with pytest.raises(ValueError):
            Settings.load(env)


# ---------------------------------------------------------------- 群組 contextvar（worker）

def test_current_group_in_spawn_and_image_task(bot, fake_extractor, monkeypatch):
    seen = []
    worker = bot.client.app_state.worker
    orig_text, orig_extract, orig_image = fake_extractor.extract_text, fake_extractor.extract, worker._handle_image

    async def extract_text(*a, **k):
        seen.append(("text", usage.CURRENT_GROUP.get()))
        return await orig_text(*a, **k)

    async def extract(*a, **k):
        seen.append(("image", usage.CURRENT_GROUP.get()))
        return await orig_extract(*a, **k)

    async def handle_image(job, payload):
        seen.append(("image_task", usage.CURRENT_GROUP.get()))
        return await orig_image(job, payload)

    monkeypatch.setattr(fake_extractor, "extract_text", extract_text)
    monkeypatch.setattr(fake_extractor, "extract", extract)
    monkeypatch.setattr(worker, "_handle_image", handle_image)
    bot.setup_roster()
    post_events(bot.client, [image_at("I501", "501")])
    bot.drain()
    bot.send("全部分", quoted="501")
    fake_extractor.text_results = [intent("chat")]
    bot.send("你好呀")
    # 讀圖、文字的模型呼叫都在 _spawn 出去的 task 裡；圖片下載是自己的 task
    assert {k for k, _ in seen} == {"text", "image", "image_task"}
    assert all(g == GROUP for _, g in seen)
    assert usage.CURRENT_GROUP.get() is None


# ---------------------------------------------------------------- 關機順序

def test_shutdown_cancels_llm_call_and_writes_cancelled_row(tmp_path, settings, fake_line, fake_fx):
    """lifespan 收尾：取消主迴圈 → Worker.shutdown 取消進行中的模型呼叫（送出 cancelled）→ drain 寫進去。"""
    cli = Cli(tmp_path)
    cli.set("sub", {**ok(), "sleep": 30})
    (tmp_path / "token").write_text(TOKEN)
    migrate(settings.db_path)
    rec = UsageRecorder(Database(settings.db_path), AlertConfig(), FakeNotifier())
    ex = ClaudeCliExtractor(str(cli.script), str(tmp_path / "token"), "sonnet", tmp_path / "sb", usage=rec)
    line = LineClient("test-token", transport=httpx.MockTransport(fake_line.handler))
    fx = FxClient(transport=httpx.MockTransport(fake_fx.handler))
    app = create_app(settings, line, start_worker=True, extractor=ex, fx=fx)
    worker = app.state.worker
    holder = {}

    async def start():
        async def call():
            tok = usage.CURRENT_GROUP.set(GROUP)
            try:
                await ex.extract_text("x", [], "m1", "2027-01-15", 60)
            except asyncio.CancelledError:
                holder["cancelled"] = True
                raise
            finally:
                usage.CURRENT_GROUP.reset(tok)
        worker._spawn(call())

    with TestClient(app) as c:
        c.portal.call(start)
        deadline = time.monotonic() + 10
        while cli.pid("sub") is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert cli.pid("sub") is not None
    assert holder.get("cancelled") is True
    (r,) = rows(Database(settings.db_path))
    assert (r["outcome"], r["group_id"]) == ("cancelled", GROUP)
    with pytest.raises(ProcessLookupError):
        os.kill(cli.pid("sub"), 0)


def test_shutdown_waits_for_a_beaten_call_to_finish(tmp_path, settings, fake_line, fake_fx):
    """回覆已經用了 ChatGPT 的答案、claude 還在收尾時關機：等它被強制結束、用量寫進去（剛好一列 cancelled）。"""
    cli = Cli(tmp_path)
    cli.set("sub", {**ok(), "sleep": 30, "stubborn": True})
    (tmp_path / "token").write_text(TOKEN)
    migrate(settings.db_path)
    rec = UsageRecorder(Database(settings.db_path), AlertConfig(), FakeNotifier())
    ex = ClaudeCliExtractor(str(cli.script), str(tmp_path / "token"), "sonnet", tmp_path / "sb", usage=rec)
    ex._optional = []

    class ChatGPT:
        async def ask(self, *args):
            while cli.pid("sub") is None:
                await asyncio.sleep(0.01)
            return intent("chat", description="備援")
    ex.backup = claude_cli.Backup(ChatGPT(), "m", {"text": "m"}, {})
    left, drain = [], rec.drain

    async def drained(*args):
        left.append(len(ex.tasks))
        await drain(*args)
    rec.drain = drained
    app = create_app(settings, LineClient("t", transport=httpx.MockTransport(fake_line.handler)), start_worker=False,
                     extractor=ex, fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)))

    async def ask():
        prefer.CURRENT.set(prefer.CLAUDE)
        return await ex.extract_text("x", [], "m1", "2027-01-15", 5)
    with TestClient(app) as c:
        got = c.portal.call(ask)
        assert got.description == "備援"
        os.kill(cli.pid("sub"), 0)
    with pytest.raises(ProcessLookupError):
        os.kill(cli.pid("sub"), 0)
    assert left == [0]                           # 收尾完才關用量，不然那一列會漏
    assert [r["outcome"] for r in rows(Database(settings.db_path))] == ["cancelled"]
    assert list((tmp_path / "sb").iterdir()) == []


def test_worker_shutdown_waits_at_most_timeout(settings, fake_line):
    from app.worker import Worker
    migrate(settings.db_path)
    w = Worker(settings, Database(settings.db_path), LineClient("t", transport=httpx.MockTransport(fake_line.handler)))

    async def go():
        async def slow_exit():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(1.5)            # 收尾很慢
                raise
        quick = w._spawn(asyncio.sleep(30))
        slow = w._spawn(slow_exit())
        await asyncio.sleep(0.05)               # 讓兩個 task 先跑起來
        t0 = time.monotonic()
        await w.shutdown(timeout=0.3)
        assert time.monotonic() - t0 < 1         # 最多等 timeout 秒
        assert quick.cancelled() and not slow.done()
        await asyncio.gather(slow, return_exceptions=True)
        await w.shutdown()                       # 沒有工作也不會出事

    asyncio.run(go())


# ---------------------------------------------------------------- 暴增通知

TZ = "Asia/Taipei"


def at(s: str) -> str:
    return s if s.endswith("Z") else s + ".000Z"


class Alerts:
    def __init__(self, tmp_path: Path, now: str = "2026-12-18T04:00:00Z", **cfg):
        self.db = new_db(tmp_path)
        self.now = datetime.fromisoformat(now.replace("Z", "+00:00"))
        base = dict(tz=TZ, group_daily_calls=3, total_daily_calls=5, usd_twd=32.0,
                    admin_user_ids=frozenset({"Uowner"}), admin_url="https://liff.line.me/123-abc/admin")
        self.notes = FakeNotifier()
        self.rec = UsageRecorder(self.db, AlertConfig(**{**base, **cfg}), self.notes, clock=lambda: self.now)
        with self.db.write() as conn:
            for gid, name, owner in (("Cfriend", "東京行", "Ufriend"), ("Cmine", "家庭", None),
                                     ("Cother", "露營", "Uother")):
                conn.execute("INSERT INTO groups (group_id, created_at, name) VALUES (?, 't', ?)", (gid, name))
                conn.execute("INSERT INTO group_settings (group_id, enabled, updated_at, owner_user_id) "
                             "VALUES (?, 1, 't', ?)", (gid, owner))
            conn.execute("INSERT INTO hosts (line_user_id, display_name, note, status, created_at, updated_at) "
                         "VALUES ('Ufriend', '阿明', '大學', 'approved', 't', 't')")
            conn.execute("INSERT INTO hosts (line_user_id, display_name, note, status, created_at, updated_at) "
                         "VALUES ('Uother', '小王', '', 'revoked', 't', 't')")

    def row(self, group="Cfriend", when="2026-12-18T03:00:00", kind="image", cost=0.04):
        return UsageRow(at=at(when), group_id=group, kind=kind, route="subscription", model="m", outcome="ok",
                        input_tokens=1, output_tokens=1, cache_read_tokens=0, cache_write_tokens=0, cost_usd=cost)

    def write(self, *a, **k) -> list[str]:
        return self.rec.write(self.row(*a, **k))

    def alerts(self) -> list[tuple]:
        with self.db.read() as conn:
            return [tuple(r)[:3] for r in conn.execute("SELECT scope, day, kind FROM usage_alerts ORDER BY at, scope")]


def test_group_threshold_once_per_day_then_next_day(tmp_path):
    a = Alerts(tmp_path)
    assert a.write() == [] and a.write(kind="text") == []
    (msg,) = a.write()                                      # 第 3 次剛好跨過
    assert msg == ("🧾 記帳機器人｜用量偏高：〔阿明（大學）〕的「東京行」今天已 3 次模型呼叫（讀圖 2／文字 1，"
                   "約 $0.12／NT$4）。到後台看：https://liff.line.me/123-abc/admin")
    assert a.write() == []                                  # 同日第二次不發
    assert a.alerts() == [("group:Cfriend", "2026-12-18", "calls")]
    a.now = datetime(2026, 12, 19, 4, tzinfo=UTC)
    for _ in range(2):
        assert a.write(when="2026-12-19T03:00:00") == []
    (msg,) = a.write(when="2026-12-19T03:00:00")            # 隔天再發
    assert "今天已 3 次" in msg
    assert "Cfriend" not in msg and "Ufriend" not in msg   # 不放 groupId、userId


def test_total_scope_dedup_and_owner_label(tmp_path):
    a = Alerts(tmp_path, group_daily_calls=100)
    for g in ("Cfriend", "Cmine", "Cother", "Cmine"):
        assert a.write(group=g) == []
    assert a.rec.write(dataclasses.replace(a.row(), group_id=None)) == \
        ["🧾 記帳機器人｜今天全部群組已 5 次模型呼叫（約 $0.20／NT$6）。到後台看：https://liff.line.me/123-abc/admin"]
    assert a.write(group="Cother") == []                     # 全站同日只一則
    assert a.alerts() == [("all", "2026-12-18", "calls")]


def test_owner_group_label_and_skip_owner(tmp_path):
    a = Alerts(tmp_path)
    a.write(group="Cmine"), a.write(group="Cmine")
    (msg,) = a.write(group="Cmine")
    assert "〔我〕的「家庭」今天已 3 次" in msg
    (tmp_path / "b").mkdir()
    b = Alerts(tmp_path / "b", skip_owner=True)
    for _ in range(4):
        assert b.write(group="Cmine") == []                  # 擁有者自己的群組不發單群組通知
    msgs = b.write(group="Cmine")                            # 全站照算（第 5 次）
    assert len(msgs) == 1 and "全部群組" in msgs[0]
    for _ in range(2):
        b.write(group="Cother")
    (msg,) = b.write(group="Cother")                         # 朋友的群組照發（被撤銷的人也列名）
    assert "〔小王〕的「露營」" in msg


def test_late_write_after_midnight_counts_previous_day(tmp_path):
    """23:59:59 結束、00:00 後才寫入：算前一天，照樣通知、訊息寫明日期。"""
    a = Alerts(tmp_path, now="2026-12-17T16:00:01Z")         # 台北 12/18 00:00:01
    a.write(when="2026-12-17T10:00:00")
    a.write(when="2026-12-17T12:00:00")
    (msg,) = a.write(when="2026-12-17T15:59:59.500Z")        # 台北 12/17 23:59:59
    assert "「東京行」12/17 已 3 次" in msg
    assert a.alerts() == [("group:Cfriend", "2026-12-17", "calls")]
    assert a.write(when="2026-12-17T16:00:00.500Z") == []    # 台北 12/18 的第 1 次


def test_no_admin_url_still_sends(tmp_path):
    a = Alerts(tmp_path, admin_url=None)
    a.write(), a.write()
    (msg,) = a.write()
    assert msg.endswith("到後台看用量。")


def test_notify_after_commit_from_event_loop(tmp_path):
    a = Alerts(tmp_path)
    a.write(), a.write()
    checks = []

    def on_send(text):
        asyncio.get_running_loop()                           # 在 event loop 裡（不是 thread）
        checks.append(threading.current_thread() is threading.main_thread())
        with connect(a.db.path) as conn:                     # 交易已提交：別的連線看得到
            checks.append(conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 3)
            checks.append(conn.execute("SELECT COUNT(*) FROM usage_alerts").fetchone()[0] == 1)

    a.notes.on_send = on_send

    async def go():
        a.rec.submit(a.row())
        await a.rec.drain(10)

    asyncio.run(go())
    assert checks == [True, True, True] and len(a.notes.sent) == 1


def test_notify_failure_does_not_raise(tmp_path, caplog):
    a = Alerts(tmp_path)
    a.write(), a.write()

    def boom(text):
        raise RuntimeError("telegram down")

    a.notes.on_send = boom

    async def go():
        a.rec.submit(a.row())
        await a.rec.drain(10)

    with caplog.at_level(logging.WARNING, logger="app.usage"):
        asyncio.run(go())
    assert "用量通知排程失敗" in caplog.text
    with a.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 3
    # 真的 Notifier：Telegram 回 500 只寫 log
    tg = tmp_path / "tg"
    tg.write_text("1:x")
    real = Notifier(str(tg), "42", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    a.rec.notifier = real
    a.now = datetime(2026, 12, 19, 4, tzinfo=UTC)

    async def go2():
        for _ in range(3):
            a.rec.submit(a.row(when="2026-12-19T03:00:00"))
        await a.rec.drain(10)
        await real.drain()

    with caplog.at_level(logging.WARNING):
        asyncio.run(go2())
    assert "Telegram 通知失敗：HTTP 500" in caplog.text


def test_alert_check_failure_still_writes_row(tmp_path, caplog, monkeypatch):
    a = Alerts(tmp_path)
    monkeypatch.setattr(usage.usage_stats, "stats", lambda *x, **k: 1 / 0)
    with caplog.at_level(logging.WARNING, logger="app.usage"):
        assert a.write() == []
    assert "暴增判斷失敗" in caplog.text
    with a.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 1


def test_no_group_row_only_counts_total(tmp_path):
    a = Alerts(tmp_path, group_daily_calls=1, total_daily_calls=100)
    assert a.rec.write(dataclasses.replace(a.row(), group_id=None)) == []
    assert a.alerts() == []


def test_schema_v20_tables(tmp_path):
    db = new_db(tmp_path)
    with db.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 20
        idx = {r["name"] for r in conn.execute("PRAGMA index_list(llm_usage)")}
        assert {"llm_usage_by_group", "llm_usage_by_at"} <= idx
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(group_settings)")}
        assert {"suspended_at", "suspend_prev_enabled"} <= cols
        assert {r["name"] for r in conn.execute("PRAGMA table_info(app_heartbeat)")} == \
            {"id", "started_at", "pid", "version", "worker_at"}
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO llm_usage (at, kind, route, model, outcome) VALUES ('t','x','api','m','ok')")


def test_group_conf_reads_and_writes_suspend_fields(tmp_path):
    from app import group_conf
    db = new_db(tmp_path)
    s = Settings(line_channel_secret="s", line_channel_access_token="t", allowed_group_ids=frozenset(),
                 data_dir=tmp_path)
    with db.write() as conn:
        group_conf.update(conn, "Cg", enabled=0, suspended_at="2026-12-18T00:00:00.000Z", suspend_prev_enabled=1)
    with db.read() as conn:
        conf = group_conf.load(conn, "Cg", s)
    assert (conf.suspended_at, conf.suspend_prev_enabled, conf.enabled) == ("2026-12-18T00:00:00.000Z", 1, False)
    with db.read() as conn:
        assert group_conf.load(conn, "Cnone", s).suspended_at is None


# ---------------------------------------------------------------- codex review 修正

def test_cache_present_but_invalid_makes_all_four_null():
    for bad in (-1, "324", 1.5, True, None):
        r = fixture_result("sub_text")
        r["modelUsage"]["claude-sonnet-5-5"]["cacheCreationInputTokens"] = bad
        p = usage.parse_result(r)
        assert [p[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")] == \
            [None] * 4, bad
        r = fixture_result("sub_text")
        del r["modelUsage"]
        r["usage"]["cache_read_input_tokens"] = bad
        assert usage.parse_result(r)["input_tokens"] is None, bad
    r = fixture_result("sub_text")                           # 缺＝0
    del r["modelUsage"]
    del r["usage"]["cache_read_input_tokens"]
    assert usage.parse_result(r)["cache_read_tokens"] == 0


def test_sqlite_overflow_values_are_unknown_and_row_still_written(tmp_path):
    big = 2 ** 63
    cases = []
    r = fixture_result("sub_text")
    r["modelUsage"]["claude-sonnet-5-5"]["inputTokens"] = big            # 單一值超過上限
    cases.append(r)
    r = fixture_result("sub_text")
    r["modelUsage"]["x"] = dict(r["modelUsage"]["claude-sonnet-5-5"], inputTokens=big - 1)   # 相加超過
    cases.append(r)
    r = fixture_result("sub_text")
    r["modelUsage"]["claude-sonnet-5-5"]["outputTokens"] = big - 1        # 四欄加總超過
    cases.append(r)
    for r in cases:
        p = usage.parse_result(r)
        assert p["input_tokens"] is None and p["cache_write_tokens"] is None
    # 金額：costUSD 相加溢位成 inf → 不知道
    r = fixture_result("sub_text")
    del r["total_cost_usd"]
    r["modelUsage"]["claude-sonnet-5-5"]["costUSD"] = 1e308
    r["modelUsage"]["x"] = dict(r["modelUsage"]["claude-sonnet-5-5"])
    assert usage.parse_result(r)["cost_usd"] is None
    # 整條路：列照樣寫進去（不會因 OverflowError 弄丟）
    rec = UsageRecorder(new_db(tmp_path), AlertConfig(), FakeNotifier())
    for r in cases:
        rec.write(usage.make_row(UsageCall("text", "api", "m", "Cg"), "ok", r))
    assert [x["input_tokens"] for x in rows(rec.db)] == [None] * 3


def _shutdown_app(tmp_path, settings, fake_line, fake_fx, delay: float, wait_sec: float | None = None):
    (tmp_path / "token").write_text(TOKEN)
    migrate(settings.db_path)
    tg = tmp_path / "tg"
    tg.write_text("1:x")
    sent = []

    async def handler(request):
        await asyncio.sleep(delay)
        sent.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True})

    notifier = Notifier(str(tg), "42", transport=httpx.MockTransport(handler))
    rec = UsageRecorder(Database(settings.db_path), AlertConfig(group_daily_calls=1, total_daily_calls=100),
                        notifier)
    ex = ClaudeCliExtractor("/x/claude", str(tmp_path / "token"), "sonnet", tmp_path / "sb", usage=rec)
    app = create_app(settings, LineClient("t", transport=httpx.MockTransport(fake_line.handler)),
                     start_worker=False, extractor=ex, fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)))

    async def submit():
        rec.submit(usage.make_row(UsageCall("image", "subscription", "sonnet", GROUP), "ok"))

    return app, submit, sent


def test_shutdown_sends_pending_alert(tmp_path, settings, fake_line, fake_fx):
    """關機時剛跨門檻的用量通知：drain 寫完後等通知送出（usage_alerts 已記發過，不送就當天不會再通知）。"""
    app, submit, sent = _shutdown_app(tmp_path, settings, fake_line, fake_fx, delay=0.5)
    with TestClient(app) as c:
        c.portal.call(submit)
    assert len(sent) == 1 and "用量偏高" in sent[0]


def test_shutdown_alert_wait_is_bounded(tmp_path, settings, fake_line, fake_fx, monkeypatch, caplog):
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "NOTIFY_WAIT_SEC", 0.3)
    app, submit, sent = _shutdown_app(tmp_path, settings, fake_line, fake_fx, delay=30)
    t0 = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="app.notify"):
        with TestClient(app) as c:
            c.portal.call(submit)
    assert time.monotonic() - t0 < 5 and sent == []
    assert "則通知" in caplog.text


# ---------------------------------------------------------------- 第二次 codex review 修正

def test_unreasonable_values_null_so_stats_never_overflow(tmp_path):
    """單列合理上限：token 欄或四欄加總 > 10**9、金額 > 10000 → NULL；壞列＋正常列 stats() 照常。"""
    from app import usage_stats
    bad = fixture_result("sub_text")
    bad["modelUsage"]["claude-sonnet-5-5"]["inputTokens"] = 10 ** 9 + 1
    bad["total_cost_usd"] = 10_001
    assert usage.parse_result(bad)["input_tokens"] is None and usage.parse_result(bad)["cost_usd"] is None
    near = fixture_result("sub_text")
    near["modelUsage"]["claude-sonnet-5-5"]["outputTokens"] = 10 ** 9            # 單欄剛好上限，但加總超過
    assert usage.parse_result(near)["output_tokens"] is None
    rec = UsageRecorder(new_db(tmp_path), AlertConfig(), FakeNotifier())
    for r in (bad, near, fixture_result("sub_text"), fixture_result("api_text")):
        rec.write(usage.make_row(UsageCall("text", "api", "m", "Cg"), "ok", r))
    with rec.db.read() as conn:
        s = usage_stats.stats(conn)
    assert (s["calls"], s["tokens_missing"], s["cost_missing"]) == (4, 2, 1)
    good = [usage.parse_result(fixture_result(n)) for n in ("sub_text", "api_text")]
    assert s["tokens"] == sum(p["input_tokens"] + p["output_tokens"] + p["cache_write_tokens"] for p in good)


def test_alert_failure_rolls_back_claim_keeps_usage_row(tmp_path, monkeypatch):
    """群組通知已搶到名額、算全站時丟例外 → 整段暴增判斷退回（usage_alerts 沒有群組那列），用量列保留。"""
    a = Alerts(tmp_path, group_daily_calls=1)
    real = usage.usage_stats.stats

    def stats(conn, start=None, end=None, group_id=usage.usage_stats._ALL):
        if group_id is usage.usage_stats._ALL:
            raise RuntimeError("全站統計壞了")
        return real(conn, start, end, group_id)

    monkeypatch.setattr(usage.usage_stats, "stats", stats)
    assert a.write() == []
    assert a.alerts() == []
    with a.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 1
    monkeypatch.setattr(usage.usage_stats, "stats", real)
    (msg,) = a.write()                                       # 修好後同一天照樣能通知
    assert "用量偏高" in msg


@pytest.mark.parametrize("mode", ["ok", "timeout"])
def test_at_taken_when_subprocess_ends_before_parsing(env, monkeypatch, mode):
    """用量的 at＝子程序結束（或被殺）當下的時間，不是解析完才取。"""
    clock = {"n": 0}

    def fake_utc_iso(dt=None):
        clock["n"] += 1
        return f"T{clock['n']}"

    real_outcome = claude_cli.quota.outcome

    def slow_outcome(*a):
        clock["n"] += 100                                    # 解析時時間往前走
        return real_outcome(*a)

    monkeypatch.setattr(claude_cli, "utc_iso", fake_utc_iso)
    monkeypatch.setattr(claude_cli.quota, "outcome", slow_outcome)
    env.ex._optional = []                                    # 跳過 --help（它也會取時間）
    if mode == "timeout":
        env.cli.set("sub", {**ok(), "sleep": 30})
    _, (r,) = env.run(env.text(timeout=1.5 if mode == "timeout" else 10))
    assert r["at"] == "T1"
    assert r["outcome"] == mode
