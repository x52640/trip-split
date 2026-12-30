"""兩家搶先：先問一家，太慢或失敗就同時問另一家，先給出能用的答案那家算數（openai-fallback 規格 §5.1、§5.3、§5.13）。

這裡不認識 Claude 或 ChatGPT；兩邊都失敗時丟誰的錯，由呼叫的人決定。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass


@dataclass(frozen=True)
class Side:
    name: str
    ask: Callable[[float], Awaitable[dict]]      # 收「還剩幾秒」，回模型填好的 JSON


@dataclass(frozen=True)
class Outcome:
    """winner＝None：兩邊都失敗（或不該問備援），沒有 value。error 是那邊已經失敗才有。"""
    value: object = None
    winner: str | None = None
    first_error: Exception | None = None
    backup_error: Exception | None = None


def track(coro: Coroutine, tasks: set[asyncio.Task]) -> asyncio.Task:
    """建 task 並留住參考（event loop 自己只留弱參考），結束自己移除；關機時等 tasks 就等得到它。"""
    task = asyncio.get_running_loop().create_task(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


async def race(first: Side, backup: Side, parse: Callable[[dict], object], timeout: float, *,
               ask_now: Callable[[Exception], bool], tasks: set[asyncio.Task]) -> Outcome:
    """用掉一半時間還沒回、或先問的失敗而且 ask_now 說要，就開始問備援。parse 通過才算贏；同一刻都好用先問的。
    贏了就停掉另一個、不等它；自己被取消時兩邊都停，等它們結束才走。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    started: list[asyncio.Task] = []

    async def attempt(side: Side) -> tuple[object, Exception | None]:
        try:
            return parse(await side.ask(deadline - loop.time())), None
        except Exception as exc:   # noqa: BLE001 — 任何失敗都讓另一家試；用回傳的，沒人收也不會變成「沒讀的例外」
            return None, exc

    def start(side: Side) -> asyncio.Task:
        started.append(track(attempt(side), tasks))
        return started[-1]

    def stop() -> None:
        """每個 task 只能取消一次：收尾（先請子程序結束、等 2 秒、再強制結束）途中再被取消，子程序就會留下來。
        過了時限的不取消：它自己已經因為逾時在收尾。"""
        for t in started:
            if not t.done() and not t.cancelling() and loop.time() < deadline:
                t.cancel()

    try:
        one = start(first)
        await asyncio.wait({one}, timeout=timeout / 2)
        if one.done():
            value, error = one.result()
            if error is None:
                return Outcome(value, first.name)
            if not ask_now(error):
                return Outcome(first_error=error)
        two = start(backup)
        while True:
            pending = {t for t in (one, two) if not t.done()}
            a, b = ((None, None) if t in pending else t.result() for t in (one, two))
            for side, t, (value, error) in ((first, one, a), (backup, two, b)):      # 先問的排前面
                if t not in pending and error is None:
                    return Outcome(value, side.name, a[1], b[1])
            if not pending:
                return Outcome(None, None, a[1], b[1])
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        stop()
        if left := [t for t in started if not t.done()]:
            await asyncio.wait(left)             # wait 不會把取消傳進去
        raise
    finally:
        stop()
