"""RD-09：真的叫了模型卻逾時或出錯、沒得到結果 → Telegram 通知擁有者，每小時最多一則。時間用假的。"""

from __future__ import annotations

import asyncio

import pytest

from app.extractor import ExtractorError, claude_cli
from app.notify import msg_api_failed, msg_model_failed

from .test_quota_route import (LOW, TOKEN, USER_TEXT, env, err_result, fut, ok_result, rl,  # noqa: F401
                               stream)

TIMEOUT = ExtractorError("timeout", "超過 15 秒")
BROKEN = (1, stream(LOW, err_result("Internal server error")), b"")


class Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(claude_cli, "time", c)
    return c


def fail(env, how, timeout=20) -> str:
    env.run.sub.append(how)
    with pytest.raises(ExtractorError) as exc:
        env.go(timeout)
    return exc.value.code


def test_hourly_with_count(env, clock):
    assert fail(env, TIMEOUT) == "timeout"
    assert env.notes.sent == [msg_model_failed("timeout", 1)] and "逾時" in env.notes.sent[0] and "共" not in env.notes.sent[0]
    clock.now += 3599
    fail(env, TIMEOUT)
    fail(env, BROKEN)
    assert len(env.notes.sent) == 1
    clock.now += 1                                     # 滿一小時
    assert fail(env, BROKEN) == "cli"
    assert env.notes.sent[1:] == [msg_model_failed("cli", 3)] and "出錯" in env.notes.sent[1] and "共 3 次" in env.notes.sent[1]
    clock.now += 3600
    fail(env, TIMEOUT)
    assert env.notes.sent[2:] == [msg_model_failed("timeout", 1)]


@pytest.mark.parametrize("how, code", [(BROKEN, "cli"), ((1, b"", b"boom"), "schema")])
def test_subscription_failure(env, clock, how, code):
    assert fail(env, how) == code and env.notes.sent == [msg_model_failed(code, 1)]


def test_subscription_only_and_photo(env, clock):
    """沒設 API 金鑰的模式、讀圖都走同一個入口。"""
    env.ex.route = None
    env.run.sub.append(TIMEOUT)
    with pytest.raises(ExtractorError):
        asyncio.run(env.ex.extract([], USER_TEXT, [], "m1", claude_cli.CommandConstraints(), 20))
    assert env.notes.sent == [msg_model_failed("timeout", 1)]


def test_api_timeout(env, clock):
    env.set_api(3600)
    env.run.api.append(TIMEOUT)
    with pytest.raises(ExtractorError):
        env.go()
    assert env.notes.sent == [msg_model_failed("timeout", 1)]


def test_api_failure_not_doubled(env, clock):
    env.set_api(3600)
    env.run.api.extend([(1, stream(err_result("Your credit balance is too low")), b"")] * 2)
    for _ in range(2):                                 # 第二次在一小時內：API 那則不發，也不改發這則
        with pytest.raises(ExtractorError):
            env.go()
    assert env.notes.sent == [msg_api_failed("billing")]


def test_rejected_not_doubled(env, clock):
    how = (1, stream(rl(status="rejected", resetsAt=fut(7200)), err_result("x")), b"")
    fail(env, how, timeout=9)                          # 剩不到 10 秒，不用 API 重做
    assert len(env.notes.sent) == 1 and "被拒" in env.notes.sent[0]
    env.set_api(-10)                                   # 試回又被拒：切換通知不再發，也不改發這則
    fail(env, how, timeout=9)
    assert len(env.notes.sent) == 1


def test_not_counted(env, clock):
    assert env.go() == "sub"                           # 成功
    with pytest.raises(ExtractorError):
        env.go(timeout=0.5)                            # 剩餘時間不夠，沒啟動
    bad = (0, stream(LOW, {"type": "result", "subtype": "success", "is_error": False, "result": "不是 JSON"}), b"")
    assert fail(env, bad) == "schema"                  # 模型有回，只是格式不對

    async def cancelled():
        raise asyncio.CancelledError
    env.run.sub.append(cancelled)
    with pytest.raises(asyncio.CancelledError):        # 關機
        env.go()
    assert env.notes.sent == [] and env.ex._model_fails == 0


def test_unsupported_image_not_counted(env, clock, tmp_path):
    (tmp_path / "x.bin").write_bytes(b"not an image")
    with pytest.raises(ExtractorError) as exc:
        asyncio.run(env.ex.extract([tmp_path / "x.bin"], "", [], "m1", claude_cli.CommandConstraints(), 20))
    assert exc.value.code == "cli" and env.notes.sent == []


def test_send_failure_keeps_original_error(env, clock, monkeypatch):
    def boom(text):
        raise RuntimeError("telegram down")
    monkeypatch.setattr(env.notes, "send", boom)
    assert fail(env, TIMEOUT) == "timeout"
    assert env.go() == "sub"


def test_no_user_data(env, clock):
    fail(env, (1, stream(LOW, err_result(f"boom {USER_TEXT} {TOKEN}")), b""))
    (text,) = env.notes.sent
    assert text.startswith("🧾 記帳機器人｜") and USER_TEXT not in text and TOKEN not in text and "boom" not in text


def test_count_shown_from_two():
    assert "共" not in msg_model_failed("timeout", 1) and "共 2 次" in msg_model_failed("timeout", 2)
