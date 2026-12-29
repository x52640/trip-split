"""Worker 骨幹：喚醒與主迴圈、事件佇列交易、啟動恢復、逾時、LLM 名額、到期刪除排程、未入帳圖片清理。"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sqlite3
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .. import group_conf, hosts, system_status, usage
from ..config import Settings
from ..context import Ctx, JobClosed, Reply
from ..db import Database, finish_job, parse_iso, utc_iso
from ..extractor import Extractor, prefer
from ..fx_rates import FxClient
from ..line_client import LineClient
from ..notify import Notifier
from .events import _GROUP_SETTINGS, CLEANUP_INTERVAL_SEC, TIMEOUT_TEXT, strip_self_mentions

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）
BOT_NAME_RETRY_SEC = 60                    # 查機器人名字失敗後，隔這麼久的下一個事件再試
SHUTDOWN_WAIT_SEC = 5                      # 關機時等被取消的背景工作最多幾秒
GROUP_NAME_REFRESH_SEC = 24 * 3600         # 群組名稱查成功後，隔這麼久的下一個事件再向 LINE 更新（改名）
GROUP_NAME_RETRY_SEC = 600                 # 查失敗（或群組沒啟用）後，隔這麼久才再試
# 到期預告推播的 X-Line-Retry-Key：uuid5(這個命名空間, "群組|旅程記號") → 同一趟固定一個 key。
# 同一趟只會有一則預告（delete_notice_at 寫了就不再推；結束這趟會換 trip_ref）。不用公告日：過期群組的公告日
# （今天＋7）每天往後一天，結果不明拖到隔天就換 key、會重複推。
NOTICE_PUSH_TIMEOUT_SEC = 5               # 預告推播：主迴圈逐群組 await，LINE 逾時不能卡太久
NOTICE_CHECK_TIMEOUT_SEC = 3              # push 400 後查 bot 在不在群組
NOTICE_MAX_PER_TICK = 5                   # 每個整點最多處理幾個群組的預告（其餘下一小時；時段 10–20 點共 11 次）
NOTICE_KEY_NS = uuid.UUID("6f2b8d0e-5c1a-4e7b-9a43-0d1e2f3a4b5c")


class CoreMixin:
    def __init__(self, settings: Settings, db: Database, line: LineClient,
                 extractor: Extractor | None = None,
                 fx: FxClient | None = None):
        self._settings = settings
        self.db = db
        self.line = line
        self.extractor = extractor
        self.fx = fx
        self.prefer_file: Path | None = None        # 先用哪個 AI 的開關檔；main.create_app 掛上，None＝不讀（只用 Claude）
        self._wake = asyncio.Event()
        self._download_slots = asyncio.Semaphore(settings.image_download_concurrency)
        self._image_tasks: set[asyncio.Task] = set()
        self._tasks: set[asyncio.Task] = set()      # LLM 記帳、成員名稱等背景工作
        self._images_in_use: set[str] = set()       # 正在抽取的圖片，清理時跳過
        self._items_reading: dict[str, asyncio.Task] = {}   # 正在讀收據品項的帳（items_flow；同一筆同時只讀一次）
        self._last_cleanup = 0.0
        self._retention_hour: str | None = None     # 到期刪除排程上次跑的 UTC 小時（每小時一次；啟動當下不跑）
        self._checkpoint_pending = False            # 刪除後的 wal_checkpoint 沒完成 → 下一小時再試
        self.notifier = Notifier(settings.telegram_bot_token_file, settings.telegram_chat_id, settings.tz_display)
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
                # 到期刪除：手動刪除（delete_requested_at）每一輪都看；其他每到新的整點跑一次（啟動當下不跑，
                # 狀態都在 DB，重啟不會多做；settlement-report §5.0）
                hour = datetime.now(UTC).strftime("%Y%m%d%H")
                if self._retention_hour is None:
                    self._retention_hour = hour
                hourly = hour != self._retention_hour
                if hourly:
                    self._retention_hour = hour
                await self.deletion_tick(hourly=hourly)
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
        token = group_token = prefer_token = None
        self._kick_bot_name()
        try:
            self._kick_group_name(job["group_id"])
        except Exception:
            log.exception("排群組名稱更新失敗")
        try:
            gs = await asyncio.to_thread(group_conf.for_group, self.db, self._settings, job["group_id"])
            token = _GROUP_SETTINGS.set(gs)
            group_token = usage.CURRENT_GROUP.set(job["group_id"])   # 模型用量記在這個群組
            prefer_token = prefer.CURRENT.set(await self._read_prefer())   # 先用哪個 AI：這一則從頭到尾用同一個
            await handler(job, payload)
        except Exception:
            log.exception("事件處理失敗 event=%s", job["webhook_event_id"])
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
        finally:
            if prefer_token is not None:
                prefer.CURRENT.reset(prefer_token)
            if group_token is not None:
                usage.CURRENT_GROUP.reset(group_token)
            if token is not None:
                _GROUP_SETTINGS.reset(token)

    async def _read_prefer(self) -> str:
        if self.prefer_file is None:
            return prefer.UNSET
        return await asyncio.to_thread(prefer.read, self.prefer_file)

    async def _fail_open(self, job, payload, code: str, text: str | None) -> None:
        """事件仍在 processing 才標 failed（不覆蓋已提交的結果），盡力回覆。"""
        from .. import inline_add
        if (rr := inline_add.RULE_RESUME.get()) is not None:
            # 規則路徑第二段（含背景的讀圖／模型工作）出錯：人已加入 → 按鈕事件也要回「X已加入；這筆還沒記：處理失敗」
            # ＋〔接著記這筆〕〔取消這筆〕（題目已失效就不給按鈕）；跟模型路徑共用 _resume_failed
            await self._rule_failed(job, payload, rr, "failed", code, "處理失敗")
            return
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

    def _restart_resume(self, resume: str, event_id: str) -> None:
        """記帳當下加人的第二段開始：清掉同一事件上一次嘗試（重啟前）留下的下一題記號（context.restart_resume）。"""
        from ..context import restart_resume
        with self.db.write() as conn:
            restart_resume(conn, resume, event_id)

    async def _rule_failed(self, job, payload, rr, state: str, code: str, reason: str) -> None:
        """_resume_failed 自己組好回覆（inline_add.finish）→ 送出時不再經 RULE_RESUME 的 settle。"""
        from .. import inline_add
        token = inline_add.RULE_RESUME.set(None)
        try:
            await self._resume_failed(job, payload, rr, state, code, reason)
        finally:
            inline_add.RULE_RESUME.reset(token)

    async def _expire(self, job, payload: dict, hint: str = "") -> None:
        def expire() -> bool:
            with self.db.write() as conn:
                row = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?",
                                   (job["webhook_event_id"],)).fetchone()
                if row is None or row["state"] != "processing":
                    return False
                finish_job(conn, job["webhook_event_id"], "expired", None, "budget_exceeded")
                return True

        if await asyncio.to_thread(expire):
            await self._deliver(job, payload, Reply([TIMEOUT_TEXT + hint]))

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

    # ---- 到期刪除（settlement-report §5.0、§5.5；判斷在 retention.py、刪除在 deletion.py）----

    async def deletion_tick(self, now: datetime | None = None, hourly: bool = True) -> dict:
        """跑一次排程（DB 部分在 thread）；刪完才退群（交易外、失敗不重試；bot 已不在的不退），試跑通知在這裡送。"""
        out = await asyncio.to_thread(self.run_retention, now, hourly)
        for d in out["deleted"]:
            if d["leave"]:
                await self.line.leave_group(d["group_id"])
        if hourly and self._settings.base.group_deletion == "on":
            out["notices"] = await self._push_notices(now or datetime.now(UTC))
        if out["notice"]:
            # 送成功才算今天發過（沒設 Telegram：只寫 log、不佔名額）
            if await self.notifier.send_now(out["notice"]):
                await asyncio.to_thread(self._claim_dry_run, now or datetime.now(UTC))
            else:
                out["notice_sent"] = False
        return out

    # ---- 刪除前 7 天預告推播（settlement-report §5.3；只在 GROUP_DELETION=on、群組當地 10–20 點）----

    def _notice_jobs(self, now: datetime) -> list[dict]:
        """今天該推預告、這小時在時段內、今天還沒試過（delete_last_try_on）的群組＋要送的訊息，最多
        NOTICE_MAX_PER_TICK 個。組卡失敗的群組只影響自己：回 {"broken": True}（呼叫端記今天試過＋通知擁有者）。"""
        from .. import purge, retention
        env = self._settings.base
        jobs = []
        with self.db.read() as conn:
            for t in retention.notice_targets(conn, env, now):
                if len(jobs) >= NOTICE_MAX_PER_TICK:
                    break
                today = None
                try:
                    conf = group_conf.load(conn, t.group_id, env)
                    today = retention.local_now(conf, now).date()
                    if not retention.in_window(conf, now) or conf.delete_last_try_on == today:
                        continue
                    gs = group_conf.apply(env, conf)
                    jobs.append({"group_id": t.group_id, "name": t.name, "day": t.day, "today": today,
                                 "messages": purge.notice_message(gs, conf, t.day),
                                 "key": str(uuid.uuid5(NOTICE_KEY_NS, f"{t.group_id}|{conf.trip_ref or '-'}"))})
                except Exception:   # noqa: BLE001 — 一個群組組卡失敗不擋其他群組
                    log.exception("預告卡組不出來")
                    jobs.append({"group_id": t.group_id, "name": t.name, "day": t.day,
                                 "today": today or now.date(), "broken": True})
        return jobs

    async def _push_notices(self, now: datetime) -> list[dict]:
        """推播在交易外；結果才寫回 DB：
        ok（含 409 已接受）→ delete_notice_at、delete_announced_on；額度用完、其他明確失敗 → log＋Telegram、
        隔天再試（delete_last_try_on）；400 且群組摘要回 404（bot 不在群組，例：上線前就退群）→ 寫 bot_left_at
        （到期直接刪、不再推），不通知；結果不明（逾時、5xx、速率限制）→ 什麼都不寫，下一小時用同一個 key 再試
        （retry key 24 小時內有效；超過 24 小時 LINE 會當新請求，只有第一次其實送到了才會重複）。
        409（同一個 key 先前已被接受）：寫入「這次算出的公告日」。先前那則卡上的日期一定 ≤ 這次的（公告日只升不降、
        shown_delete_on 不會比前一天小），所以寫進去的只會比實際送出那則卡上的日期晚 —— 不會比使用者看到的日期早刪。"""
        from ..notify import PREFIX
        results = []
        try:
            jobs = await asyncio.to_thread(self._notice_jobs, now)
        except Exception:   # noqa: BLE001
            log.exception("讀預告推播清單失敗")
            return results
        for j in jobs:
            gid = j["group_id"]
            if j.get("broken"):                        # 記今天試過（同一群組一天只通知一次）、通知擁有者
                try:
                    await asyncio.to_thread(self._save_notice, gid, "failed", j["day"], j["today"], now)
                except Exception:   # noqa: BLE001
                    log.exception("記錄預告失敗")
                await self.notifier.send_now(f"{PREFIX}到期刪除預告卡組不出來：「{j['name']}」；明天再試，請看 log。")
                results.append({"group_id": gid, "status": "broken", "day": j["day"].isoformat()})
                continue
            try:
                status, detail = await self.line.push_messages(gid, j["messages"], j["key"],
                                                               timeout=NOTICE_PUSH_TIMEOUT_SEC)
                asked = None
                if status == "rejected":
                    asked = utc_iso()                  # 查詢開始的時間：之後又有事件（被邀回來）就不寫退群
                    inside = await self.line.bot_in_group(gid, timeout=NOTICE_CHECK_TIMEOUT_SEC)
                    status = "left" if inside is False else "failed" if inside else "unknown"
                status = await asyncio.to_thread(self._save_notice, gid, status, j["day"], j["today"], now, asked)
            except Exception:   # noqa: BLE001 — 一個群組失敗不擋其他群組
                log.exception("預告推播失敗")
                status, detail = "error", "exception"
            if status in ("quota", "failed"):
                why = "本月推播額度用完" if status == "quota" else f"LINE 拒絕（{detail}）"
                await self.notifier.send_now(f"{PREFIX}到期刪除預告沒推出去：「{j['name']}」，{why}；明天再試。")
            results.append({"group_id": gid, "status": status, "day": j["day"].isoformat()})
        return results

    def _save_notice(self, group_id: str, status: str, day: date, today: date, now: datetime,
                     asked: str | None = None) -> str:
        """寫回推播結果；回傳最後的狀態（left 被守衛擋下 → unknown）。"""
        if status == "unknown":
            return status
        with self.db.write() as conn:
            if status == "ok":
                conn.execute(
                    "UPDATE group_settings SET delete_notice_at=COALESCE(delete_notice_at, ?), "
                    "delete_announced_on=CASE WHEN delete_announced_on IS NULL OR delete_announced_on<? THEN ? "
                    "ELSE delete_announced_on END, delete_last_try_on=?, updated_at=? WHERE group_id=?",
                    (utc_iso(now), day.isoformat(), day.isoformat(), today.isoformat(), utc_iso(), group_id))
            elif status == "left":
                # 同 delivery._mark_left：查詢開始之後這個群組又有事件（剛被邀回來）→ 不寫，下一小時再推一次
                hit = conn.execute(
                    "UPDATE group_settings SET bot_left_at=COALESCE(bot_left_at, ?), delete_last_try_on=?, updated_at=? "
                    "WHERE group_id=? AND NOT EXISTS (SELECT 1 FROM event_jobs WHERE group_id=? AND event_at>?)",
                    (asked, today.isoformat(), utc_iso(), group_id, group_id, asked)).rowcount
                if not hit:
                    return "unknown"
            else:
                conn.execute("UPDATE group_settings SET delete_last_try_on=?, updated_at=? WHERE group_id=?",
                             (today.isoformat(), utc_iso(), group_id))
        return status

    def _checkpoint_later(self) -> None:
        """刪資料後的 wal_checkpoint 沒完成（有讀取者）→ 每小時的 deletion_tick 再試（同整群刪除）。"""
        self._checkpoint_pending = True

    def _claim_dry_run(self, now: datetime) -> None:
        from .. import retention
        with self.db.write() as conn:
            retention.claim_dry_run(conn, self._settings.base, now)

    def run_retention(self, now: datetime | None = None, hourly: bool = True) -> dict:
        """手動刪除每次都看（不受 GROUP_DELETION 影響）；hourly 才做：待刪檔重試、checkpoint 重試、
        dry_run 清單通知（一天一則）／on 的到期刪除與沒啟用過群組清理。off 不自動刪任何群組。"""
        from .. import deletion, retention
        env = self._settings.base
        now = now or datetime.now(UTC)
        out = {"mode": env.group_deletion, "deleted": [], "skipped": 0, "never_enabled": 0, "files_retried": 0,
               "notice": None}
        with self.db.read() as conn:
            manual = retention.manual_targets(conn)
        for gid in manual:                          # 有進行中事件 → 這輪跳過、下一輪再看
            self._delete_group(gid, "manual", out, lambda c, g=gid: retention.still_manual(c, g))
        if not hourly:
            return out
        out["files_retried"] = deletion.retry_files(self.db)
        if self._checkpoint_pending:
            self._checkpoint_pending = not deletion.checkpoint(self.db)
        if env.group_deletion == "dry_run" and retention.owner_daytime(env, now):
            with self.db.read() as conn:
                if not retention.dry_run_sent(conn, env, now):
                    out["notice"] = retention.dry_run_text(retention.auto_targets(conn, env, now, window=False),
                                                           retention.notice_targets(conn, env, now),
                                                           retention.never_enabled_targets(conn, now))
        elif env.group_deletion == "on":
            with self.db.read() as conn:
                due = retention.auto_targets(conn, env, now)
                never = retention.never_enabled_targets(conn, now)
            for t in due:                           # 有進行中事件、或交易裡重驗不符 → 這小時跳過
                self._delete_group(t.group_id, "expired", out,
                                   lambda c, g=t.group_id: retention.still_due(c, env, g, now))
            for t in never:
                try:
                    d = deletion.delete_group(env, self.db, t.group_id, "never_enabled", tombstone=False,
                                              check=lambda c, g=t.group_id: retention.still_never_enabled(c, g, now))
                except Exception:   # noqa: BLE001
                    log.exception("清掉沒啟用過的群組失敗")
                    continue
                if d is not None:
                    out["never_enabled"] += 1
                    if not d["checkpoint_ok"]:
                        self._checkpoint_pending = True
        return out

    def _delete_group(self, group_id: str, reason: str, out: dict, check) -> None:
        from .. import deletion
        try:
            d = deletion.delete_group(self._settings.base, self.db, group_id, reason, check=check)
        except Exception:   # noqa: BLE001 — 一個群組失敗不擋其他群組；下一輪／下一小時再試
            log.exception("整群刪除失敗（%s）", reason)
            d = None
        if d is None:
            out["skipped"] += 1
            return
        if not d["checkpoint_ok"]:
            self._checkpoint_pending = True
        out["deleted"].append({**d, "group_id": group_id, "leave": not d["bot_left"]})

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
