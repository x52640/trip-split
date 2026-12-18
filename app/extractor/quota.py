"""訂閱額度訊號：從 claude -p 的 stream-json／stderr 判斷「被拒」「權杖失效」「超標窗」（純函式，好測試）。

rate_limit_event 的 utilization、unifiedWindows 不是公開格式（Claude Code 2.1.348 實測），解析一律容錯：
缺欄、型別錯都當「那一窗沒有報告」。只在訂閱模式呼叫這裡；API 模式的 rate_limit_event 一律不看。
規則見 SPEC.md §11.1（原完整規格未收錄在公開版）。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

WINDOWS = ("five_hour", "seven_day")
WINDOW_LABEL = {"five_hour": "五小時額度", "seven_day": "週額度"}
FALLBACK_RETRY = timedelta(minutes=30)     # 拿不到可信重置時間、權杖失效、試回名額
RESET_MARGIN = timedelta(seconds=60)       # 可信重置時間＋60 秒才試回
MAX_TRUSTED_AHEAD = timedelta(days=8)

REJECT_PREFIXES = (
    "You've hit your ", "You're out of extra usage", "You're out of usage credits",
    "Your org is out of usage", "Claude AI usage limit reached",
)
# 沿用另一個參考專案已驗證的 AUTH_PATTERN（不分大小寫，比對原文）
AUTH_PATTERN = re.compile(
    r"authentication_error|failed to authenticate|\bAPI Error:? 401\b|\b(?:HTTP|status)[ :=]*401\b"
    r"|\b401 unauthori[sz]ed\b|invalid (?:api[ _-]?key|bearer|x-api-key)"
    r"|oauth token (?:has )?(?:been )?(?:expired|revoked)|please run \/login",
    re.IGNORECASE)
BILLING_PATTERN = re.compile(r"credit balance|usage limit", re.IGNORECASE)


@dataclass
class Outcome:
    """一次子程序的輸出（只取路由要的部分）。"""
    cli_failed: bool
    result: dict | None
    error_texts: list[str]          # 只在 CLI 失敗時有
    rate_infos: list[dict]          # 每個 rate_limit_event 的 rate_limit_info（依出現順序）


def _events(stdout: bytes) -> list[dict]:
    out = []
    for raw in stdout.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def outcome(returncode: int | None, stdout: bytes, stderr: bytes) -> Outcome:
    events = _events(stdout)
    result = None
    infos: list[dict] = []
    for ev in events:
        if ev.get("type") == "result":
            result = ev
        elif ev.get("type") == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
            infos.append(ev["rate_limit_info"])
    subtype = result.get("subtype") if result is not None else None
    result_says_failed = result is not None and (
        bool(result.get("is_error")) or (isinstance(subtype, str) and subtype != "success"))
    failed = result is None or result_says_failed or returncode != 0
    texts: list[str] = []
    if failed:
        texts += [ln for ln in stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
        if result is not None:
            errors = result.get("errors")
            if isinstance(errors, list):
                texts += [e for e in errors if isinstance(e, str)]
            # 只有 exit≠0 時 result 字串是模型輸出，不看
            if result_says_failed and isinstance(result.get("result"), str):
                texts.append(result["result"])
    return Outcome(failed, result, texts, infos)


def _usable(value) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:                       # 超大 JSON 整數：math.isfinite／float() 會 OverflowError ⇒ 當不可用
        return math.isfinite(float(value)) and value >= 0
    except OverflowError:
        return False


def window_report(info: dict, window: str) -> tuple[float, object] | None:
    """單一事件對某一窗的報告 (utilization, resetsAt)；沒有可用報告 ⇒ None。"""
    uw = info.get("unifiedWindows")
    if isinstance(uw, dict):
        w = uw.get(window)
        if isinstance(w, dict) and _usable(w.get("utilization")):
            return float(w["utilization"]), w.get("resetsAt")
    if info.get("rateLimitType") == window and _usable(info.get("utilization")):
        return float(info["utilization"]), info.get("resetsAt")
    return None


def windows(infos: list[dict]) -> dict[str, tuple[float, object]]:
    """各窗取「最後一個對該窗有可用報告的事件」。"""
    found: dict[str, tuple[float, object]] = {}
    for info in infos:
        for win in WINDOWS:
            rep = window_report(info, win)
            if rep is not None:
                found[win] = rep
    return found


def trusted_reset(value, now: datetime) -> datetime | None:
    """可信重置時間：有限數字（epoch 秒）、> 現在、≤ 現在＋8 天。"""
    if not _usable(value):
        return None
    try:
        dt = datetime.fromtimestamp(float(value), UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return dt if now < dt <= now + MAX_TRUSTED_AHEAD else None


def _is_reject_text(text: str) -> bool:
    t = text.lstrip()
    if t.startswith("API Error: "):
        t = t[len("API Error: "):]
    t = t.replace("’", "'")
    return t.startswith(REJECT_PREFIXES)


def is_auth_failure(o: Outcome) -> bool:
    if not o.cli_failed:
        return False
    status = o.result.get("api_error_status") if o.result else None
    if status == 401 or status == "401":
        return True
    return any(AUTH_PATTERN.search(t) for t in o.error_texts)


@dataclass
class Signals:
    rejected: bool = False
    rejected_resets: list = field(default_factory=list)     # 被拒事件的 resetsAt（原值）
    auth: bool = False
    over: dict = field(default_factory=dict)                 # 超標窗 → (utilization, resetsAt)
    usable: dict = field(default_factory=dict)               # 所有可用窗 → (utilization, resetsAt)

    @property
    def any(self) -> bool:
        return self.rejected or self.auth or bool(self.over)


def collect(o: Outcome, thresholds: dict[str, float]) -> Signals:
    s = Signals()
    for info in o.rate_infos:
        if info.get("status") == "rejected":
            s.rejected = True
            s.rejected_resets.append(info.get("resetsAt"))
    if o.cli_failed and any(_is_reject_text(t) for t in o.error_texts):
        s.rejected = True
    s.auth = is_auth_failure(o)
    s.usable = windows(o.rate_infos)
    s.over = {w: rep for w, rep in s.usable.items() if rep[0] >= thresholds[w]}
    return s


@dataclass
class Switch:
    retry_at: datetime
    reason: str            # rejected／auth／five_hour／seven_day
    detail: str
    trusted: bool          # retry_at 來自可信重置時間（不是只有「30 分鐘後」）


def pct(util: float) -> str:
    return f"{round(min(util, 100.0) * 100)}%"     # 上限防 1e308 之類的值讓 round 溢位


def decide(s: Signals, now: datetime) -> Switch | None:
    """有被拒、權杖失效、超標窗任一 ⇒ 切到 API 的內容；都沒有 ⇒ None。"""
    if not s.any:
        return None
    times: list[datetime] = []
    for raw in s.rejected_resets:
        if (t := trusted_reset(raw, now)) is not None:
            times.append(t + RESET_MARGIN)
    for _, reset in s.over.values():
        if (t := trusted_reset(reset, now)) is not None:
            times.append(t + RESET_MARGIN)
    trusted = bool(times)
    if s.auth or not times:
        times.append(now + FALLBACK_RETRY)
    retry_at = max(times)
    over_detail = ", ".join(f"{w} {pct(u)}" for w, (u, _) in sorted(s.over.items()))
    if s.rejected:
        reason, detail = "rejected", "rejected" + (f"; {over_detail}" if over_detail else "")
    elif s.auth:
        reason, detail = "auth", "auth" + (f"; {over_detail}" if over_detail else "")
    else:
        def later(w: str) -> float:
            t = trusted_reset(s.over[w][1], now)
            return t.timestamp() if t else -math.inf
        reason = max(sorted(s.over), key=later)
        detail = f"{reason} {pct(s.over[reason][0])}"
        others = [f"{w} {pct(u)}" for w, (u, _) in sorted(s.over.items()) if w != reason]
        if others:
            detail += "; " + ", ".join(others)
    return Switch(retry_at, reason, detail, trusted)


def api_failure_kind(o: Outcome | None) -> str:
    """API 呼叫失敗的分類：key（金鑰失效）／billing（餘額或上限）／other。o=None ⇒ 讀金鑰檔失敗。"""
    if o is None or is_auth_failure(o):
        return "key"
    if any(BILLING_PATTERN.search(t) for t in o.error_texts):
        return "billing"
    return "other"
