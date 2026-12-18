"""Worker 骨幹：喚醒與主迴圈、事件佇列交易、啟動恢復、逾時、LLM 名額、保存期限清理。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sqlite3
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .. import group_conf, hosts, system_status, usage
from ..config import Settings
from ..context import Ctx, JobClosed, Reply
from ..db import Database, finish_job, parse_iso, utc_iso
from ..extractor import Extractor
from ..fx_rates import FxClient
from ..line_client import LineClient
from .events import (_GROUP_SETTINGS, CLEANUP_INTERVAL_SEC, RETENTION_INTERVAL_SEC, TIMEOUT_TEXT,
                     strip_self_mentions)

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）
BOT_NAME_RETRY_SEC = 60                    # 查機器人名字失敗後，隔這麼久的下一個事件再試
SHUTDOWN_WAIT_SEC = 5                      # 關機時等被取消的背景工作最多幾秒
GROUP_NAME_REFRESH_SEC = 24 * 3600         # 群組名稱查成功後，隔這麼久的下一個事件再向 LINE 更新（改名）
GROUP_NAME_RETRY_SEC = 600                 # 查失敗（或群組沒啟用）後，隔這麼久才再試


class CoreMixin:
    def __init__(self, settings: Settings, db: Database, line: LineClient,
                 extractor: Extractor | None = None,
                 fx: FxClient | None = None):
        self._settings = settings
        self.db = db
        self.line = line
        self.extractor = extractor
        self.fx = fx
        self._wake = asyncio.Event()
        self._download_slots = asyncio.Semaphore(settings.image_download_concurrency)
        self._image_tasks: set[asyncio.Task] = set()
        self._tasks: set[asyncio.Task] = set()      # LLM 記帳、成員名稱等背景工作
        self._images_in_use: set[str] = set()       # 正在抽取的圖片，清理時跳過
        self._last_cleanup = 0.0
        self._last_retention: float | None = None
        self._bot_name_task: asyncio.Task | None = None
        self._bot_name_tried = float("-inf")
        self._heartbeat_at = float("-inf")         # 上次寫 worker 心跳（monotonic；30 秒節流）
        self._group_name_tried: dict[str, tuple[float, bool]] = {}   # group_id → (上次嘗試 monotonic, 成功?)
        self._group_name_busy: set[str] = set()                      # 正在背景查名稱的群組

    @property
    def settings(self) -> Settings:
        """處理事件時＝該群組的有效設定；其他時候（清理、恢復）＝.env 設定。"""
        return _GROUP_SETTINGS.get() or self._settings

    @settings.setter
    def settings(self, value: Settings) -> None:      # 測試換設定用（例：關掉 Flex）
        self._settings = value

    # ---- 喚醒與主迴圈 ----

    def notify(self) -> None:
        self._wake.set()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _kick_bot_name(self) -> None:
        """背景查機器人在 LINE 上的名字（自我介紹卡用）；查到就放進 settings.bot_name，之後不再查。
        失敗：BOT_NAME_RETRY_SEC 後的下一個事件再試。不擋事件處理（沒查到時卡片用預設名字）。"""
        if self._settings.bot_name or (self._bot_name_task and not self._bot_name_task.done()):
            return
        now = time.monotonic()
        if now - self._bot_name_tried < BOT_NAME_RETRY_SEC:
            return
        self._bot_name_tried = now

        async def fetch() -> None:
            name = await self.line.bot_name()
            if name:
                self._settings = dataclasses.replace(self._settings, bot_name=name)
        self._bot_name_task = self._spawn(fetch())

    def _kick_group_name(self, group_id: str | None) -> None:
        """背景向 LINE 查群組名稱、更新 groups.name（擁有者後台顯示用；功能上線前啟用的群組沒有名稱、群組會改名）。
        節流在記憶體：這個程序沒查過 → 查；上次成功 GROUP_NAME_REFRESH_SEC、失敗 GROUP_NAME_RETRY_SEC 內不再查。
        只查已啟用群組；不擋事件處理、例外只記 log、網路呼叫不在 DB 交易裡；查不到不覆蓋既有名稱。"""
        if not group_id or group_id in self._group_name_busy:
            return
        now = time.monotonic()
        last = self._group_name_tried.get(group_id)
        if last is not None and now - last[0] < (GROUP_NAME_REFRESH_SEC if last[1] else GROUP_NAME_RETRY_SEC):
            return
        self._group_name_busy.add(group_id)

        async def refresh() -> None:
            ok, asked = False, True
            try:
                if not await asyncio.to_thread(group_conf.enabled_in, self.db, group_id):
                    asked = False           # 沒打 LINE 不算一次嘗試：剛啟用的群組下一個事件就能查
                    return
                name = await self.line.group_name(group_id)
                if name:
                    await asyncio.to_thread(self._save_group_name, group_id, name)
                    ok = True
            except Exception:
                log.exception("更新群組名稱失敗")
            finally:
                if asked:
                    self._group_name_tried[group_id] = (now, ok)
                self._group_name_busy.discard(group_id)
        self._spawn(refresh())

    def _save_group_name(self, group_id: str, name: str) -> None:
        with self.db.write() as conn:
            hosts.refresh_group_name(conn, group_id, name)

    async def run_forever(self, poll_sec: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        self._kick_bot_name()
        while True:
            self._wake.clear()
            try:
                await self.process_available()
                if self._heartbeat_due():               # 一輪沒有例外地結束＝有進度（擁有者後台規格 §5.5）
                    await asyncio.to_thread(self._write_heartbeat)
                if loop.time() - self._last_cleanup >= CLEANUP_INTERVAL_SEC:
                    self._last_cleanup = loop.time()
                    await asyncio.to_thread(self.cleanup_unlinked_images)
                if self._last_retention is None or loop.time() - self._last_retention >= RETENTION_INTERVAL_SEC:
                    self._last_retention = loop.time()      # 啟動時跑一次，之後每 24 小時
                    await asyncio.to_thread(self.run_retention)
            except Exception:
                log.exception("worker 迴圈錯誤")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=poll_sec)
            except TimeoutError:
                pass

    async def drain(self) -> None:
        """處理目前所有待辦並等背景工作結束（測試用）。"""
        await self.process_available()
        while self._image_tasks or self._tasks:
            await asyncio.gather(*list(self._image_tasks | self._tasks), return_exceptions=True)
            await self.process_available()

    async def shutdown(self, timeout: float = SHUTDOWN_WAIT_SEC) -> None:
        """關機：取消 LLM 背景工作（_tasks）與圖片 task（_image_tasks）並等它們結束（最多 timeout 秒）。
        被取消的模型呼叫在這一步經 _run 的 finally 送出 cancelled 用量；事件由下次啟動的 recover() 處理。"""
        tasks = [t for t in self._tasks | self._image_tasks if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            _, left = await asyncio.wait(tasks, timeout=timeout)
            if left:
                log.warning("關機：%d 個背景工作 %s 秒內沒結束", len(left), timeout)

    async def process_available(self) -> None:
        while (job := await asyncio.to_thread(self._claim_next)) is not None:
            payload = json.loads(job["payload_json"])
            if job["event_type"] == "message.image":
                task = asyncio.create_task(self._run_job(job, payload, self._handle_image))
                self._image_tasks.add(task)
                task.add_done_callback(self._image_tasks.discard)
            else:
                await self._run_job(job, payload, self._handle_non_image)

    async def _run_job(self, job, payload, handler) -> None:
        token = group_token = None
        self._kick_bot_name()
        try:
            self._kick_group_name(job["group_id"])
        except Exception:
            log.exception("排群組名稱更新失敗")
        try:
            gs = await asyncio.to_thread(group_conf.for_group, self.db, self._settings, job["group_id"])
            token = _GROUP_SETTINGS.set(gs)
            group_token = usage.CURRENT_GROUP.set(job["group_id"])   # 模型用量記在這個群組
            await handler(job, payload)
        except Exception:
            log.exception("事件處理失敗 event=%s", job["webhook_event_id"])
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
        finally:
            if group_token is not None:
                usage.CURRENT_GROUP.reset(group_token)
            if token is not None:
                _GROUP_SETTINGS.reset(token)

    async def _fail_open(self, job, payload, code: str, text: str | None) -> None:
        """事件仍在 processing 才標 failed（不覆蓋已提交的結果），盡力回覆。"""
        eid = job["webhook_event_id"]

        def fail() -> bool:
            with self.db.write() as conn:
                row = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?", (eid,)).fetchone()
                if row is None or row["state"] != "processing":
                    return False
                finish_job(conn, eid, "failed", None, code)
                return True

        msg = payload.get("message", {})
        is_command = job["event_type"] == "message.text" and \
            strip_self_mentions(msg.get("text", ""), msg.get("mention"))[0]
        if await asyncio.to_thread(fail) and text and is_command:
            await self._deliver(job, payload, Reply([text]))

    # ---- worker 心跳（app_heartbeat.worker_at；擁有者後台規格 §5.5）----

    def _heartbeat_due(self) -> bool:
        return time.monotonic() - self._heartbeat_at >= system_status.HEARTBEAT_THROTTLE_SEC

    def _write_heartbeat(self) -> None:
        """失敗只寫 log（不影響主迴圈）。"""
        try:
            with self.db.write() as conn:
                system_status.touch_worker(conn)
            self._heartbeat_at = time.monotonic()
        except Exception:   # noqa: BLE001
            log.warning("寫入 worker 心跳失敗", exc_info=True)

    # ---- 啟動恢復 ----

    def recover(self) -> dict[str, int]:
        """重啟後：過期的 queued/processing 標 expired；回覆已送出但結果不明者不重送；其餘重新排隊。"""
        now = utc_iso()
        counts = {"expired": 0, "requeued": 0, "reply_unknown": 0}
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT webhook_event_id, deadline_at, reply_status, state FROM event_jobs "
                "WHERE state IN ('queued','processing')"
            ).fetchall()
            # 沒有程序持有 LLM 名額了
            conn.execute("DELETE FROM llm_slots")
            for row in rows:
                eid = row["webhook_event_id"]
                if row["reply_status"] == "unknown":
                    # 已嘗試回覆但結果不明：不得再用同一 reply token
                    self._finish_in(conn, eid, "completed", None, "restart_after_reply")
                    counts["reply_unknown"] += 1
                elif row["deadline_at"] and row["deadline_at"] <= now:
                    self._finish_in(conn, eid, "expired", "skipped", "expired_on_restart")
                    counts["expired"] += 1
                elif row["state"] == "processing":
                    conn.execute(
                        "UPDATE event_jobs SET state='queued', updated_at=? WHERE webhook_event_id=?",
                        (now, eid),
                    )
                    counts["requeued"] += 1
                else:
                    counts["requeued"] += 1
        if any(counts.values()):
            log.info("重啟恢復：%s", counts)
        return counts

    # ---- 資料庫小交易 ----

    def _claim_next(self) -> sqlite3.Row | None:
        while True:
            now = utc_iso()
            with self.db.write() as conn:
                row = conn.execute(
                    "SELECT * FROM event_jobs WHERE state='queued' "
                    "ORDER BY first_received_at LIMIT 1"
                ).fetchone()
                if row is None:
                    return None
                if row["deadline_at"] and row["deadline_at"] <= now:
                    self._finish_in(conn, row["webhook_event_id"], "expired", "skipped", "expired_in_queue")
                    continue
                conn.execute(
                    "UPDATE event_jobs SET state='processing', updated_at=? WHERE webhook_event_id=?",
                    (now, row["webhook_event_id"]),
                )
                beat = self._heartbeat_due()
                if beat:                                # claim 到事件＝有進度：同一個交易順便更新心跳
                    system_status.touch_worker(conn, now)
            if beat:
                self._heartbeat_at = time.monotonic()
            return row

    _finish_in = staticmethod(finish_job)

    def _finish(self, event_id, state, reply_status, error_code=None, result=None, ignored=False) -> None:
        with self.db.write() as conn:
            self._finish_in(conn, event_id, state, reply_status, error_code, result, ignored)

    def _set_reply_status(self, event_id: str, status: str) -> None:
        with self.db.write() as conn:
            conn.execute(
                "UPDATE event_jobs SET reply_status=?, updated_at=? WHERE webhook_event_id=?",
                (status, utc_iso(), event_id),
            )

    # ---- 事件處理 ----

    def _remaining(self, job) -> float:
        if not job["deadline_at"]:
            return float("inf")
        return (parse_iso(job["deadline_at"]) - datetime.now(UTC)).total_seconds()

    def _group_enabled(self) -> bool:
        conf = self.settings.group
        return conf is not None and conf.enabled

    async def _expire(self, job, payload: dict) -> None:
        def expire() -> bool:
            with self.db.write() as conn:
                row = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?",
                                   (job["webhook_event_id"],)).fetchone()
                if row is None or row["state"] != "processing":
                    return False
                finish_job(conn, job["webhook_event_id"], "expired", None, "budget_exceeded")
                return True

        if await asyncio.to_thread(expire):
            await self._deliver(job, payload, Reply([TIMEOUT_TEXT]))

    # ---- LLM 名額 ----

    def _reserve_slot(self, ctx: Ctx, reject: bool = True) -> bool:
        """同一短交易：名額未滿就保留一個；滿了且 reject → 事件標 rejected（SPEC §6.3）。"""
        now = utc_iso()
        expires = ctx.deadline_at or utc_iso(datetime.now(UTC) + timedelta(minutes=2))
        with self.db.write() as conn:
            row = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?",
                               (ctx.event_id,)).fetchone()
            if row is None or row["state"] != "processing":
                raise JobClosed(ctx.event_id)
            conn.execute("DELETE FROM llm_slots WHERE expires_at<=?", (now,))
            held = conn.execute("SELECT COUNT(*) FROM llm_slots").fetchone()[0]
            if held < self.settings.llm_slots:
                conn.execute("INSERT OR REPLACE INTO llm_slots (event_id, acquired_at, expires_at) "
                             "VALUES (?,?,?)", (ctx.event_id, now, expires))
                return True
            if reject:
                finish_job(conn, ctx.event_id, "rejected", None, "llm_busy", {"error": "llm_busy"})
            return False

    def _release_slot(self, event_id: str) -> None:
        with self.db.write() as conn:
            conn.execute("DELETE FROM llm_slots WHERE event_id=?", (event_id,))

    def _save_understanding(self, event_id: str, text: str | None) -> None:
        from ..db import save_understanding
        if text:
            with self.db.write() as conn:
                save_understanding(conn, event_id, text)

    # ---- 保存期限、未入帳圖片清理 ----

    def run_retention(self, today: date | None = None) -> dict:
        from .. import retention
        return retention.purge(self.settings.base, self.db, today, in_use=set(self._images_in_use))

    def cleanup_unlinked_images(self, now: datetime | None = None) -> int:
        """未入帳且超過 IMAGE_UNLINKED_TTL_MIN 的圖片刪檔並寫 purged_at；正在抽取的跳過。"""
        cutoff = utc_iso((now or datetime.now(UTC)) - timedelta(minutes=self.settings.image_unlinked_ttl_min))
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT message_id, path FROM images WHERE expense_id IS NULL AND purged_at IS NULL "
                "AND received_at<?", (cutoff,)).fetchall()
        purged = 0
        for row in rows:
            if row["message_id"] in self._images_in_use:
                continue
            with self.db.write() as conn:  # 先標記再刪檔：標記後就不可能再被連結
                marked = conn.execute(
                    "UPDATE images SET purged_at=? WHERE message_id=? AND expense_id IS NULL "
                    "AND purged_at IS NULL", (utc_iso(), row["message_id"])).rowcount
            if marked:
                Path(row["path"]).unlink(missing_ok=True)
                purged += 1
        if purged:
            log.info("清除未入帳圖片 %d 張", purged)
        return purged
