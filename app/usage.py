"""模型用量記錄與暴增通知（擁有者後台規格 §5.1、§5.3）。

- CURRENT_GROUP：處理事件時的群組（worker `_run_job` 設；extractor 讀，extractor 不 import worker）。
  LLM 工作用 `_spawn`／圖片 task 啟動，contextvar 會跟著。
- parse_result：從 claude -p 的 result 事件讀 token 與金額（modelUsage 優先；欄位缺、型別錯 → NULL，不丟例外）。
- UsageRecorder.submit：同步、不等待。建背景 task（保留參考）去跑 asyncio.to_thread(寫入＋暴增判斷)，
  交易提交後回到 event loop 才用 Notifier.send 發 Telegram。submit 本身不碰 DB、不丟例外；
  沒有 running loop → 只寫 log。寫入失敗只寫 log、不重試，記帳照常。
- 暴增：INSERT 用量 → 算「該群組那一天」與「全站那一天」的呼叫次數（那一天＝這一列 at 在 TZ_DISPLAY 的日期）
  → 跨過門檻就 INSERT OR IGNORE usage_alerts，真的插進去才發 → 同一個 BEGIN IMMEDIATE 短交易。
- 不存訊息內容；通知只放擁有者後台看得到的名稱（朋友名字、備註、群組名），不放 userId、groupId。
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Callable

from . import usage_stats
from .db import Database, utc_iso
from .notify import PREFIX, Notifier

log = logging.getLogger(__name__)

CURRENT_GROUP: ContextVar[str | None] = ContextVar("usage_current_group", default=None)

KINDS = ("image", "text", "fx")
ROUTES = ("subscription", "api")
OUTCOMES = ("ok", "error", "timeout", "cancelled")
MAX_MODEL_LEN = 100
DRAIN_SEC = 3            # 關機時等背景寫入最多幾秒（只限制「等」）
OWNER_LABEL = "我"
NO_NAME = "（還不知道名字）"
NO_GROUP_NAME = "（群組名稱不明）"


@dataclass(frozen=True)
class UsageCall:
    """一次模型呼叫的身分（_attempt／_subscription_only_call 帶給 _run）。"""
    kind: str               # image／text／fx
    route: str              # subscription／api
    model: str              # 傳給 --model 的值（modelUsage 沒有時用）
    group_id: str | None


@dataclass(frozen=True)
class UsageRow:
    at: str
    group_id: str | None
    kind: str
    route: str
    model: str
    outcome: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cost_usd: float | None = None


# ---- 解析 result 事件 ----

# 單列的合理上限：超過就當壞值（四欄 NULL／金額 NULL）。一次呼叫實際只有幾萬 token、幾美分；
# 上限壓低，5 萬列的 SQL SUM 也不可能超過 SQLite 整數上限（2**63−1）而讓統計、暴增判斷整個壞掉。
MAX_TOKENS = 10 ** 9       # 單一 token 欄、四欄加總都不能超過
MAX_COST_USD = 10_000.0


def _count(value) -> int | None:
    """token 數：0～MAX_TOKENS 的整數才算，其他（缺、bool、字串、負數、小數、超大）→ None。"""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_TOKENS:
        return None
    return value


_MISSING = object()


def _cache(container: dict, key: str) -> int | None:
    """cache 欄：缺＝0；有值但不合法＝None（四欄都當不知道）。"""
    value = container.get(key, _MISSING)
    return 0 if value is _MISSING else _count(value)


def _money(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        v = float(value)
    except OverflowError:
        return None
    return v if math.isfinite(v) and 0 <= v <= MAX_COST_USD else None


def _sum(values: list) -> int | float | None:
    return None if any(v is None for v in values) else sum(values)


def _model_usage(result: dict) -> dict | None:
    """modelUsage：非空的 dict 才算「有」（錯的模型名時是 {} → 退回 usage）。"""
    mu = result.get("modelUsage")
    return mu if isinstance(mu, dict) and mu else None


def _tokens(result: dict) -> tuple[int | None, int | None, int | None, int | None]:
    """(input, output, cache_read, cache_write)：input 與 output 都拿得到才寫（缺的 cache 當 0）；否則四個都 None。"""
    mu = _model_usage(result)
    if mu is not None:
        entries = [v if isinstance(v, dict) else {} for v in mu.values()]
        inp = _sum([_count(e.get("inputTokens")) for e in entries])
        out = _sum([_count(e.get("outputTokens")) for e in entries])
        cr = _sum([_cache(e, "cacheReadInputTokens") for e in entries])
        cw = _sum([_cache(e, "cacheCreationInputTokens") for e in entries])
    else:
        u = result.get("usage")
        if not isinstance(u, dict):
            return None, None, None, None
        inp, out = _count(u.get("input_tokens")), _count(u.get("output_tokens"))
        cr = _cache(u, "cache_read_input_tokens")
        cw = _cache(u, "cache_creation_input_tokens")
    values = (inp, out, cr, cw)
    # 任何一欄不知道、或加總（含各模型相加）超過合理上限 → 四欄都不知道
    if any(v is None for v in values) or sum(values) > MAX_TOKENS:
        return None, None, None, None
    return values


def _cost(result: dict) -> float | None:
    """total_cost_usd；沒有這個欄位 → modelUsage 各模型 costUSD 相加；都沒有 → None。"""
    if "total_cost_usd" in result:          # 有值但不合法（型別錯、超過合理上限）→ 不知道，不退回 costUSD
        return _money(result["total_cost_usd"])
    mu = _model_usage(result)
    if mu is None:
        return None
    total = _sum([_money(v.get("costUSD")) if isinstance(v, dict) else None for v in mu.values()])
    return total if total is not None and total <= MAX_COST_USD else None    # 相加超過合理上限 → 不知道


def _main_model(result: dict) -> str | None:
    """modelUsage 裡 output token 最多的模型 ID（同數取先出現的）。"""
    mu = _model_usage(result)
    if mu is None:
        return None
    best, best_out = None, -1
    for name, v in mu.items():
        out = _count(v.get("outputTokens")) if isinstance(v, dict) else None
        if isinstance(name, str) and name and (out or 0) > best_out:
            best, best_out = name, out or 0
    return best


def parse_result(result: dict | None) -> dict:
    """result 事件 → {model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd}；
    沒有 result 或格式錯 → 全部 None。絕不丟例外。"""
    keys = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    if not isinstance(result, dict):
        return {"model": None, **dict.fromkeys(keys), "cost_usd": None}
    try:
        return {"model": _main_model(result), **dict(zip(keys, _tokens(result))), "cost_usd": _cost(result)}
    except Exception:   # noqa: BLE001 — 解析容錯：任何意外都當不知道
        log.warning("用量解析失敗", exc_info=True)
        return {"model": None, **dict.fromkeys(keys), "cost_usd": None}


def make_row(call: UsageCall, outcome: str, result: dict | None = None, at: str | None = None) -> UsageRow:
    """一列用量。只有正常結束（ok／error）才讀 result；timeout／cancelled／例外的 token 與金額一律 NULL。"""
    parsed = parse_result(result if outcome in ("ok", "error") else None)
    model = (parsed.pop("model") or call.model or "?")[:MAX_MODEL_LEN]
    return UsageRow(at=at or utc_iso(), group_id=call.group_id, kind=call.kind, route=call.route, model=model,
                    outcome=outcome, **parsed)


# ---- 寫入與暴增判斷 ----

@dataclass(frozen=True)
class AlertConfig:
    tz: str = "UTC"
    group_daily_calls: int = 100
    total_daily_calls: int = 300
    skip_owner: bool = False
    usd_twd: float = 32.0
    admin_user_ids: frozenset[str] = frozenset()
    admin_url: str | None = None

    @classmethod
    def from_settings(cls, settings) -> "AlertConfig":
        from . import hosts
        env = settings.base
        return cls(tz=env.tz_display, group_daily_calls=env.usage_alert_group_daily_calls,
                   total_daily_calls=env.usage_alert_total_daily_calls, skip_owner=env.usage_alert_skip_owner,
                   usd_twd=env.usage_usd_twd, admin_user_ids=env.admin_user_ids, admin_url=hosts.admin_url(env))


class UsageRecorder:
    def __init__(self, db: Database, config: AlertConfig | None = None, notifier: Notifier | None = None,
                 clock: Callable[[], datetime] | None = None):
        self.db = db
        self.config = config or AlertConfig()
        self.notifier = notifier or Notifier()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._tasks: set[asyncio.Task] = set()

    def submit(self, row: UsageRow) -> None:
        """同步、不等待；不碰 DB、不丟例外。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("用量沒有記錄（沒有執行中的 event loop）")
            return
        try:
            task = loop.create_task(self._process(row))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        except Exception:   # noqa: BLE001 — 記錄失敗不影響記帳
            log.warning("用量記錄排程失敗", exc_info=True)

    async def _process(self, row: UsageRow) -> None:
        try:
            messages = await asyncio.to_thread(self.write, row)
        except Exception:   # noqa: BLE001 — 寫入失敗只寫 log，不重試
            log.warning("用量寫入失敗", exc_info=True)
            return
        for text in messages:          # 交易已提交、回到 event loop 才發
            try:
                self.notifier.send(text)
            except Exception:   # noqa: BLE001 — 通知失敗只寫 log
                log.warning("用量通知排程失敗", exc_info=True)

    def write(self, row: UsageRow) -> list[str]:
        """同一個短交易：寫一列 → 暴增判斷 → 搶通知名額。回傳要發的訊息（呼叫端在交易提交後發）。"""
        with self.db.write() as conn:
            if row.group_id is not None and conn.execute("SELECT 1 FROM groups WHERE group_id=?",
                                                         (row.group_id,)).fetchone() is None:
                # 群組已被整群刪除（遲到的用量）：寫 NULL＝未歸屬，不留 groupId（settlement-report §5.5c）
                row = dataclasses.replace(row, group_id=None)
            conn.execute(
                "INSERT INTO llm_usage (at, group_id, kind, route, model, outcome, input_tokens, output_tokens, "
                "cache_read_tokens, cache_write_tokens, cost_usd) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row.at, row.group_id, row.kind, row.route, row.model, row.outcome, row.input_tokens,
                 row.output_tokens, row.cache_read_tokens, row.cache_write_tokens, row.cost_usd))
            # 暴增判斷包在 savepoint：中途失敗就整段退回（已搶的通知名額也退回，免得記成發過卻沒發），用量列保留
            conn.execute("SAVEPOINT usage_alerts")
            try:
                messages = self._alerts(conn, row)
            except Exception:   # noqa: BLE001 — 暴增判斷失敗只寫 log，用量照樣寫進去
                log.warning("用量暴增判斷失敗", exc_info=True)
                conn.execute("ROLLBACK TO usage_alerts")
                messages = []
            conn.execute("RELEASE usage_alerts")
            return messages

    def _alerts(self, conn, row: UsageRow) -> list[str]:
        cfg = self.config
        day = usage_stats.local_day(row.at, cfg.tz)
        start, end = usage_stats.day_range(day, cfg.tz)
        now = usage_stats.iso(self._clock())
        messages = []
        if row.group_id is not None:
            owner, name, note, group_name = self._who(conn, row.group_id)
            if not (cfg.skip_owner and owner):
                s = usage_stats.stats(conn, start, end, row.group_id)
                if s["calls"] >= cfg.group_daily_calls and self._claim(conn, f"group:{row.group_id}", day, now):
                    opener = OWNER_LABEL if owner else (f"{name}（{note}）" if note else name)
                    messages.append(
                        f"{PREFIX}用量偏高：〔{opener}〕的「{group_name}」{self._when(day)}已 {s['calls']} 次模型呼叫"
                        f"（讀圖 {s['image']}／文字 {s['text']}，{self._money(s)}）。{self._link()}")
        s = usage_stats.stats(conn, start, end)
        if s["calls"] >= cfg.total_daily_calls and self._claim(conn, "all", day, now):
            messages.append(f"{PREFIX}{self._when(day)}全部群組已 {s['calls']} 次模型呼叫（{self._money(s)}）。"
                            f"{self._link()}")
        return messages

    @staticmethod
    def _claim(conn, scope: str, day, now: str) -> bool:
        return conn.execute("INSERT OR IGNORE INTO usage_alerts (scope, day, kind, at) VALUES (?,?,'calls',?)",
                            (scope, day.isoformat(), now)).rowcount == 1

    def _who(self, conn, group_id: str) -> tuple[bool, str, str, str]:
        """(是不是擁有者的群組, 開的人名字, 備註, 群組名)。owner_user_id 是 NULL 或屬於 ADMIN_USER_IDS＝擁有者。"""
        g = conn.execute("SELECT g.name, gs.owner_user_id FROM groups g LEFT JOIN group_settings gs "
                         "ON gs.group_id=g.group_id WHERE g.group_id=?", (group_id,)).fetchone()
        group_name = (g["name"] if g is not None else None) or NO_GROUP_NAME
        owner_uid = g["owner_user_id"] if g is not None else None
        if not owner_uid or owner_uid in self.config.admin_user_ids:
            return True, OWNER_LABEL, "", group_name
        h = conn.execute("SELECT display_name, note FROM hosts WHERE line_user_id=?", (owner_uid,)).fetchone()
        if h is None:
            return False, NO_NAME, "", group_name
        return False, h["display_name"] or NO_NAME, h["note"] or "", group_name

    def _when(self, day) -> str:
        today = usage_stats.local_day(self._clock(), self.config.tz)
        return "今天" if day == today else f"{day.month}/{day.day} "

    def _money(self, s: dict) -> str:
        usd = s["cost_usd"]
        return f"約 ${usd:.2f}／NT${usd * self.config.usd_twd:,.0f}"

    def _link(self) -> str:
        return f"到後台看：{self.config.admin_url}" if self.config.admin_url else "到後台看用量。"

    async def drain(self, timeout: float = DRAIN_SEC) -> None:
        """關機用：等背景寫入最多 timeout 秒，之後沒寫到的放掉（只影響統計）。
        只限制「等」；已經在 thread 裡跑的 SQLite 寫入會自己做完或在 busy timeout 後失敗。"""
        pending = set(self._tasks)
        if not pending:
            return
        _, left = await asyncio.wait(pending, timeout=timeout)
        if left:
            log.warning("關機：還有 %d 筆用量沒寫完，放掉", len(left))
