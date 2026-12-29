"""兩家搶先（openai-fallback 規格 §5.1、§5.3、§5.13）。兩家都是假的，時限用零點幾秒。"""

from __future__ import annotations

import asyncio
import gc

import pytest

from app.extractor.race import Outcome, Side, race

LIMIT = 0.4                                                # 一半＝0.2


class Fake:
    """假的一家：等 after 秒 → 給答案或丟錯。cleanup＝被取消後還要收尾幾秒。"""

    def __init__(self, name: str, after: float, got, cleanup: float = 0):
        self.name, self.after, self.got, self.cleanup = name, after, got, cleanup
        self.left: float | None = None                     # 開始時拿到的剩餘秒數；None＝沒問它
        self.at = 0.0
        self.cancels, self.cleaned = 0, False

    async def ask(self, left: float):
        self.left, self.at = left, asyncio.get_running_loop().time()
        try:
            await asyncio.sleep(self.after)
        except asyncio.CancelledError:
            self.cancels += 1
            await asyncio.sleep(self.cleanup)              # 收尾途中再被取消，下一行就跑不到
            self.cleaned = True
            raise
        if isinstance(self.got, Exception):
            raise self.got
        return self.got

    @property
    def side(self) -> Side:
        return Side(self.name, self.ask)


def parse(output):
    if output == "不合格":
        raise ValueError("不合格")
    return output.upper()


async def go(a: Fake, b: Fake, ask_now=True, tasks=None, limit=LIMIT) -> Outcome:
    return await race(a.side, b.side, parse, limit, ask_now=lambda exc: ask_now, tasks=set() if tasks is None else tasks)


def test_first_in_time_does_not_ask_the_backup():
    a, b = Fake("a", 0.05, "x"), Fake("b", 0, "y")
    assert asyncio.run(go(a, b)) == Outcome("X", "a") and b.left is None
    assert a.left == pytest.approx(LIMIT, abs=0.05)


def test_slow_first_backup_starts_at_half_and_wins():
    a, b = Fake("a", 30, "x"), Fake("b", 0.05, "y")

    async def main():
        start = asyncio.get_running_loop().time()
        tasks = set()
        got = await go(a, b, tasks=tasks)
        assert b.at - start == pytest.approx(LIMIT / 2, abs=0.1) and b.left == pytest.approx(LIMIT / 2, abs=0.1)
        await asyncio.wait(tasks)
        return got
    assert asyncio.run(main()) == Outcome("Y", "b")
    assert a.cancels == 1


def test_first_can_still_win_after_the_backup_started():
    a, b = Fake("a", 0.3, "x"), Fake("b", 30, "y")
    assert asyncio.run(go(a, b)) == Outcome("X", "a") and b.left is not None


def test_both_ready_at_the_same_moment_uses_the_first():
    both = asyncio.Event()

    async def when(value):
        await both.wait()
        return value

    async def main():
        async def second(left):
            both.set()                                     # 兩邊在同一輪醒來
            return await when("y")
        return await race(Side("a", lambda left: when("x")), Side("b", second), parse, 0.05,
                          ask_now=lambda exc: True, tasks=set())
    assert asyncio.run(main()) == Outcome("X", "a")


@pytest.mark.parametrize("a, b, winner", [
    (Fake("a", 0.3, "x"), Fake("b", 0, "不合格"), "a"),      # 備援先回，但不合格
    (Fake("a", 0.3, "x"), Fake("b", 0, OSError("壞")), "a"),
    (Fake("a", 0.3, "不合格"), Fake("b", 0.15, "y"), "b"),   # 備援已經開始：先問的不合格也要等它
    (Fake("a", 0.3, OSError("壞")), Fake("b", 0.15, "y"), "b"),
])
def test_unusable_answer_waits_for_the_other(a, b, winner):
    got = asyncio.run(go(a, b, ask_now=False))
    assert got.winner == winner and got.value == {"a": "X", "b": "Y"}[winner]
    assert (got.first_error is None, got.backup_error is None) == (winner == "a", winner == "b")


@pytest.mark.parametrize("bad", ["不合格", BrokenPipeError("斷了")])
def test_first_fails_early(bad):
    a, b = Fake("a", 0, bad), Fake("b", 0, "y")
    got = asyncio.run(go(a, b))
    assert (got.value, got.winner) == ("Y", "b") and isinstance(got.first_error, (ValueError, BrokenPipeError))
    assert b.left == pytest.approx(LIMIT, abs=0.05)        # 馬上問，不等一半
    a, b = Fake("a", 0, bad), Fake("b", 0, "y")
    got = asyncio.run(go(a, b, ask_now=False))
    assert got.winner is None and got.first_error is not None and got.backup_error is None and b.left is None


def test_both_fail_gives_both_errors(caplog):
    one, two = OSError("一"), OSError("二")
    got = asyncio.run(go(Fake("a", 0, one), Fake("b", 0, two)))
    assert got == Outcome(None, None, one, two)
    gc.collect()
    assert "never retrieved" not in caplog.text


def test_winner_does_not_wait_and_the_loser_stays_tracked():
    a, b = Fake("a", 30, "x", cleanup=0.3), Fake("b", 0, "y")

    async def main():
        tasks, loop = set(), asyncio.get_running_loop()
        start = loop.time()
        assert (await go(a, b, tasks=tasks)).winner == "b"
        assert loop.time() - start < LIMIT / 2 + 0.15 and not a.cleaned and len(tasks) == 1
        await asyncio.wait(set(tasks))
        await asyncio.sleep(0)
        assert a.cleaned and not tasks
    asyncio.run(main())


@pytest.mark.parametrize("again", [False, True])
def test_cancelled_from_outside_stops_both_once(again):
    """關機：兩邊都停、收尾完才走；收尾途中再取消一次也不會打斷收尾。"""
    a, b = Fake("a", 30, "x", cleanup=0.15), Fake("b", 30, "y", cleanup=0.15)

    async def main():
        tasks = set()
        job = asyncio.create_task(go(a, b, tasks=tasks))
        while b.left is None:
            await asyncio.sleep(0.01)
        job.cancel()
        await asyncio.sleep(0.03)
        if again:
            job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        if again:
            await asyncio.wait(set(tasks))
        assert a.cleaned and b.cleaned and (a.cancels, b.cancels) == (1, 1)
    asyncio.run(main())


def test_loser_already_past_the_deadline_is_left_to_finish():
    """先問的逾時、正在收尾，這時備援才回：不能再取消它。"""
    ended = []

    async def first(left):
        await asyncio.sleep(left)
        try:
            await asyncio.sleep(0.15)                      # 收尾：請它結束 → 等 → 強制結束
            ended.append("收完")
        finally:
            ended.append("走了")
        raise TimeoutError

    async def main():
        tasks = set()
        got = await race(Side("a", first), Side("b", Fake("b", LIMIT / 2 + 0.05, "y").ask), parse, LIMIT,
                         ask_now=lambda exc: True, tasks=tasks)
        assert got.winner == "b" and ended == []
        await asyncio.wait(set(tasks))
    asyncio.run(main())
    assert ended == ["收完", "走了"]
