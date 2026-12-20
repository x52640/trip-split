"""讀圖／智慧解析記帳（LLM）與圖片下載。"""

from __future__ import annotations

import asyncio
import logging

from .. import entries
from ..context import BudgetExceeded, Ctx, JobClosed, Reply, respond
from ..db import utc_iso
from ..entries import PENDING, EntryPlan, IntentPlan
from ..extractor import ExtractorError
from ..line_client import DownloadError
from .events import (_MESSAGE_ID_RE, BUSY_TEXT, DOWNLOAD_WAIT_RESERVE, EXTRACT_FAILED_TEXT, MIN_RETRY_SEC,
                     TIMEOUT_TEXT)

# work_left、MIN_EXTRACT_SEC 執行時才從套件（app.worker）取：測試 monkeypatch 套件上的名稱，這裡才看得到
from .. import worker as _pkg

STILL_DOWNLOADING = "圖片還在下載，請稍後再試"

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）


def _no_resume(ctx: Ctx) -> Ctx:
    import dataclasses
    return dataclasses.replace(ctx, resume=None)


def _done() -> Reply:
    from .. import inline_add
    return Reply([inline_add.DONE], {"choice": inline_add.GO_KIND, "error": "choice"})


class ImageFlowMixin:
    async def _start_llm(self, job, payload: dict, ctx: Ctx, plan: EntryPlan) -> None:
        if self.extractor is None:
            reply = Reply(["讀圖／智慧解析功能尚未設定，請改打文字記帳（例：晚餐 120 全部分）"],
                          {"error": "extractor_disabled"})
            try:
                await asyncio.to_thread(respond, self.db, self.settings, ctx, reply)
            except JobClosed:
                return
            await self._deliver(job, payload, reply)
            return
        try:
            reserved = await asyncio.to_thread(self._reserve_slot, ctx)
        except JobClosed:
            return
        if not reserved:
            await self._deliver(job, payload, Reply([BUSY_TEXT]))
            return
        # 背景執行，讓不需 LLM 的指令與圖片下載繼續被處理
        self._spawn(self._run_llm(job, payload, ctx, plan))

    async def _unknown_wait(self, job, payload: dict, ctx: Ctx, wait) -> None:
        """名單上沒有這個人、要用的圖還在下載（virtual-members §5.4-F）：在剩餘預算內等下載（同 _wait_images），
        選到圖才出新增卡；選不出來 → 不出卡（有文字備援交給模型路徑，沒有回選圖訊息）。"""
        try:
            while True:
                def select():
                    with self.db.read() as conn:
                        return entries.select_images(conn, self.settings, ctx, wait)
                selected = await asyncio.to_thread(select)
                if selected != PENDING:
                    break
                if _pkg.work_left(self.settings, ctx.deadline_at) <= DOWNLOAD_WAIT_RESERVE:
                    selected = STILL_DOWNLOADING
                    break
                await asyncio.sleep(0.2)
            if isinstance(selected, str) and selected != STILL_DOWNLOADING and wait.text_fallback is not None:
                await self._start_intent(job, payload, ctx, wait.text_fallback)
                return
            if isinstance(selected, str):
                reply = Reply([selected], {"error": "image_selection"})
            else:
                reply = await asyncio.to_thread(entries.member_choice, self.db, self.settings, ctx, wait.exc, wait.info,
                                                [i.message_id for i in selected])
            reply = await asyncio.to_thread(respond, self.db, self.settings, ctx, reply)
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        except Exception:
            log.exception("等圖片出新增卡失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        await self._deliver(job, payload, reply)

    async def _run_llm(self, job, payload: dict, ctx: Ctx, plan: EntryPlan) -> None:
        from ..context import ResumeGone
        reply: Reply | None = None
        try:
            try:
                reply = await self._llm_entry(ctx, plan)
            except ResumeGone:              # 規則路徑第二段：別的按鈕事件已經記好或關掉
                reply = await asyncio.to_thread(respond, self.db, self.settings, _no_resume(ctx), _done())
            except BudgetExceeded:
                pass
            except ExtractorError as exc:
                log.warning("抽取失敗 event=%s code=%s", ctx.event_id, exc.code)
                text = TIMEOUT_TEXT if exc.code == "timeout" else EXTRACT_FAILED_TEXT
                reply = Reply([text], {"error": f"extract_{exc.code}"}, state="failed",
                              error_code=f"extract_{exc.code}")
                reply = await asyncio.to_thread(respond, self.db, self.settings, ctx, reply)
        except JobClosed:
            return
        except Exception:
            log.exception("LLM 記帳失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        finally:
            self._images_in_use.difference_update(i.message_id for i in plan.images)
            await asyncio.to_thread(self._release_slot, ctx.event_id)
        if isinstance(reply, IntentPlan):           # 等下載後才確定找不到圖：改當文字記帳（名額已還，重新排）
            await self._start_intent(job, payload, ctx, reply)
        elif reply is None:
            await self._expire(job, payload)
        else:
            await self._deliver(job, payload, reply)

    async def _llm_entry(self, ctx: Ctx, plan: EntryPlan) -> Reply | IntentPlan:
        if plan.mode != "text_llm":
            selected = await self._wait_images(ctx, plan)
            if isinstance(selected, str) and selected != STILL_DOWNLOADING and plan.text_fallback is not None:
                return plan.text_fallback
            if isinstance(selected, str):
                return await asyncio.to_thread(
                    respond, self.db, self.settings, ctx, Reply([selected], {"error": "image_selection"}))
            plan.images = selected
            self._images_in_use.update(i.message_id for i in selected)
        result = await self._extract(ctx, plan)
        return await asyncio.to_thread(
            entries.commit_extraction_safe, self.db, self.settings, ctx, plan, plan.images, result)

    async def _wait_images(self, ctx: Ctx, plan: EntryPlan):
        """引用／回找的圖片仍在下載時，在剩餘預算內短暫等待（SPEC §8.1）。"""
        if not plan.pending:
            return plan.images
        while True:
            def select():
                with self.db.read() as conn:
                    return entries.select_images(conn, self.settings, ctx, plan)
            selected = await asyncio.to_thread(select)
            if selected != PENDING:
                return selected
            if _pkg.work_left(self.settings, ctx.deadline_at) <= DOWNLOAD_WAIT_RESERVE:
                return STILL_DOWNLOADING
            await asyncio.sleep(0.2)

    async def _extract(self, ctx: Ctx, plan: EntryPlan):
        sender_key = f"m{plan.sender_id}"
        paths = entries.image_paths(plan.images)
        for attempt in (1, 2):
            left = _pkg.work_left(self.settings, ctx.deadline_at)
            if left <= _pkg.MIN_EXTRACT_SEC:
                raise BudgetExceeded(ctx.event_id)
            try:
                return await self.extractor.extract(
                    paths, plan.user_text, plan.members, sender_key, plan.constraints(),
                    timeout=min(self.settings.extract_timeout_sec, left))
            except ExtractorError as exc:
                retry = exc.code == "schema" and attempt == 1 and \
                    _pkg.work_left(self.settings, ctx.deadline_at) >= MIN_RETRY_SEC
                if not retry:
                    raise
                log.info("抽取結果不合 schema，重試一次 event=%s", ctx.event_id)
        raise AssertionError("unreachable")

    async def _handle_image(self, job, payload: dict) -> None:
        eid, gid = job["webhook_event_id"], job["group_id"]
        msg = payload.get("message", {})
        message_id = str(msg.get("id", ""))
        if not self._group_enabled():                  # 停用前排進來的圖片：不下載
            await asyncio.to_thread(self._finish, eid, "completed", "skipped", "group_disabled")
            return
        if not _MESSAGE_ID_RE.match(message_id):
            await asyncio.to_thread(self._finish, eid, "failed", "skipped", "bad_message_id")
            return
        if msg.get("contentProvider", {}).get("type", "line") != "line":
            await asyncio.to_thread(self._finish, eid, "failed", "skipped", "external_content")
            return

        with self.db.read() as conn:
            exists = conn.execute("SELECT 1 FROM images WHERE message_id=?", (message_id,)).fetchone()
        if exists:
            await asyncio.to_thread(self._finish, eid, "completed", "skipped", "already_downloaded")
            return

        timeout = self.settings.image_download_timeout_sec
        try:
            async with self._download_slots:
                path, mime = await asyncio.wait_for(
                    self.line.download_image(
                        message_id, self.settings.images_dir, self.settings.max_image_bytes, timeout
                    ),
                    timeout=timeout,
                )
        except DownloadError as exc:
            log.warning("圖片下載失敗 event=%s code=%s", eid, exc.code)
            await asyncio.to_thread(self._finish, eid, "failed", "skipped", f"download_{exc.code}")
            return
        except TimeoutError:
            await asyncio.to_thread(self._finish, eid, "failed", "skipped", "download_timeout")
            return

        user_id = payload.get("source", {}).get("userId") or ""  # 缺 userId 時無法被回找
        event_at = job["event_at"]

        def commit() -> None:
            with self.db.write() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO images (message_id, group_id, line_user_id, path, "
                    "content_type, event_at, received_at) VALUES (?,?,?,?,?,?,?)",
                    (message_id, gid, user_id, str(path), mime, event_at, utc_iso()),
                )
                self._finish_in(conn, eid, "completed", "skipped", None,
                                {"message_id": message_id, "content_type": mime})

        try:
            await asyncio.to_thread(commit)
        except Exception:
            path.unlink(missing_ok=True)
            raise
