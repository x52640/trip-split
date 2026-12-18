"""路由狀態（llm_route，schema v18）：現在走訂閱還是 API、何時試回、權杖失效記號。

每次讀寫都是一個 BEGIN IMMEDIATE 短交易，交易內先讀現值再決定怎麼改（spec §5.2、§5.3 第 1、5 點）。
呼叫端一律經 asyncio.to_thread 呼叫，不包住任何子程序。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from ..db import Database, parse_iso, utc_iso
from .quota import FALLBACK_RETRY, Switch

log = logging.getLogger(__name__)

MISSING_REPORT_INTERVAL = timedelta(hours=24)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parse_iso(value)
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo is not None else None


@dataclass
class Choice:
    mode: str                         # subscription／api
    trial_version: int | None = None  # 試回：拿名額那次寫入後的 version


@dataclass
class Observation:
    """一次訂閱呼叫的判斷結果（要寫進狀態表的部分）。"""
    started: str                      # 起跑時間（utc_iso，read_token 之前記下）
    cli_ok: bool
    switch: Switch | None = None
    auth: bool = False
    any_usable: bool = False
    trial_version: int | None = None


@dataclass
class Applied:
    """狀態更新後要發的通知（每種最多一則）與新狀態。"""
    notify_switch: bool = False
    notify_auth: bool = False
    notify_back: bool = False
    notify_missing: bool = False
    mode: str = "subscription"
    retry_at: datetime | None = None
    reason: str | None = None
    detail: str | None = None
    trusted: bool = False
    changes: list[str] = field(default_factory=list)


class RouteStore:
    def __init__(self, db: Database):
        self.db = db

    def choose(self, now: datetime) -> Choice:
        """選路（第 1 步）：retry_at 到期的第一個呼叫拿試回名額（retry_at 延 30 分鐘、version+1）。"""
        with self.db.write() as conn:
            row = conn.execute("SELECT mode, retry_at, version FROM llm_route WHERE id=1").fetchone()
            if row is None or row["mode"] != "api":
                return Choice("subscription")
            retry_at = _parse(row["retry_at"])
            if retry_at is not None and retry_at > now:
                return Choice("api")
            version = row["version"] + 1
            new_retry = now + FALLBACK_RETRY
            conn.execute("UPDATE llm_route SET retry_at=?, version=?, updated_at=? WHERE id=1",
                         (utc_iso(new_retry), version, utc_iso(now)))
        log.info("額度路由：api→api（試回名額）retry_at=%s 試回=是", utc_iso(new_retry))
        return Choice("subscription", trial_version=version)

    def apply(self, obs: Observation, now: datetime) -> Applied:
        """狀態更新（第 5 步）。now＝這次呼叫的判定時間（auth_failed_at 用它）。回傳要發哪些通知。"""
        out = Applied()
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM llm_route WHERE id=1").fetchone()
            if row is None:
                return out
            mode, version = row["mode"], row["version"]
            retry_at, reason, detail = _parse(row["retry_at"]), row["reason"], row["detail"]
            auth_failed_at = row["auth_failed_at"]
            missing_at = row["missing_report_noticed_at"]
            old = (mode, row["retry_at"], reason, detail, auth_failed_at)
            sw = obs.switch
            trusted = False
            if sw is not None:
                if mode == "subscription":
                    mode, retry_at, reason, detail, trusted = "api", sw.retry_at, sw.reason, sw.detail, sw.trusted
                    out.notify_switch = True
                elif retry_at is None or sw.retry_at > retry_at:
                    retry_at, reason, detail, trusted = sw.retry_at, sw.reason, sw.detail, sw.trusted
                version += 1
                if obs.auth:
                    if auth_failed_at is None:
                        out.notify_auth = True
                        out.notify_switch = False      # 同時要發兩則 ⇒ 只發「權杖失效」
                    # 並行時較早判定的失效可能較晚提交：只往後改，不往回改
                    auth_failed_at = max(auth_failed_at or "", utc_iso(now))
            elif obs.cli_ok:
                if obs.trial_version is not None and mode == "api" and version == obs.trial_version:
                    mode, retry_at, reason, detail = "subscription", None, None, None
                    version += 1
                    out.notify_back = True
                if not obs.any_usable:
                    last = _parse(missing_at)
                    if last is None or now - last > MISSING_REPORT_INTERVAL:
                        missing_at = utc_iso(now)
                        out.notify_missing = True
            if obs.cli_ok and auth_failed_at is not None and obs.started > auth_failed_at:
                auth_failed_at = None
            new = (mode, utc_iso(retry_at) if retry_at else None, reason, detail, auth_failed_at)
            if new != old or version != row["version"] or missing_at != row["missing_report_noticed_at"]:
                conn.execute(
                    "UPDATE llm_route SET mode=?, retry_at=?, reason=?, detail=?, auth_failed_at=?, version=?, "
                    "missing_report_noticed_at=?, updated_at=? WHERE id=1",
                    (*new, version, missing_at, utc_iso(now)))
            out.mode, out.retry_at, out.reason, out.detail, out.trusted = mode, retry_at, reason, detail, trusted
            if new != old:
                out.changes = [f"{old[0]}→{mode}", f"reason={reason}", f"detail={detail}", f"retry_at={new[1]}",
                               f"試回={'是' if obs.trial_version is not None else '否'}",
                               f"auth_failed_at {'有變' if old[4] != auth_failed_at else '沒變'}"]
        if out.changes:
            log.info("額度路由：%s", " ".join(out.changes))
        return out


def now_utc() -> datetime:
    return datetime.now(UTC)
