"""匯率：換匯收據讀圖、合併結算（必要時現查兆豐）、匯率查詢。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .. import commands, entries, fx_rates, group_conf
from ..db import utc_iso
from ..context import BudgetExceeded, Ctx, JobClosed, Reply, close_job, ensure_open, respond
from ..extractor import ExtractorError
from ..fx_rates import TIMEOUT_SEC as FX_TIMEOUT_SEC
from ..fx_rates import format_quote
from .events import BUSY_TEXT, DOWNLOAD_WAIT_RESERVE, EXTRACT_FAILED_TEXT, TIMEOUT_TEXT

# work_left、MIN_EXTRACT_SEC 執行時才從套件（app.worker）取：測試 monkeypatch 套件上的名稱，這裡才看得到
from .. import worker as _pkg

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）


class FxFlowMixin:
    async def _start_fx_image(self, job, payload: dict, ctx: Ctx, plan) -> None:
        if self.extractor is None:
            reply = Reply(["讀圖功能尚未設定"], {"error": "extractor_disabled"})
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
        self._spawn(self._run_fx_image(job, payload, ctx, plan))

    async def _fx_image_path(self, ctx: Ctx, message_id: str) -> Path | str:
        """被引用的圖（任何人傳的都可以）；下載中就在預算內等。"""
        while True:
            def look():
                with self.db.read() as conn:
                    row = conn.execute("SELECT path, purged_at FROM images WHERE message_id=? AND group_id=?",
                                       (message_id, ctx.group_id)).fetchone()
                    jobs = entries._pending_image_jobs(conn, ctx, message_id=message_id) if row is None else []
                    return row, jobs
            row, jobs = await asyncio.to_thread(look)
            if row is not None:
                return "這張圖已過暫存時間被清除，請重新傳圖" if row["purged_at"] else Path(row["path"])
            if not any(j["state"] in ("queued", "processing") for j in jobs):
                return "這張圖下載失敗，請重新傳圖" if jobs else "找不到被引用的圖片（要引用本群組的收據照片）"
            if _pkg.work_left(self.settings, ctx.deadline_at) <= DOWNLOAD_WAIT_RESERVE:
                return "圖片還在下載，請稍後再試"
            await asyncio.sleep(0.2)

    async def _run_fx_image(self, job, payload: dict, ctx: Ctx, plan) -> None:
        from .. import fx_receipt as fr
        reply: Reply | None = None
        try:
            path = await self._fx_image_path(ctx, plan.message_id)
            if isinstance(path, str):
                reply = Reply([path], {"command": "fx_image", "error": "image"})
            else:
                left = _pkg.work_left(self.settings, ctx.deadline_at)
                if left <= _pkg.MIN_EXTRACT_SEC:
                    raise BudgetExceeded(ctx.event_id)
                self._images_in_use.add(plan.message_id)
                try:
                    receipt = await self.extractor.extract_fx(
                        path, timeout=min(self.settings.extract_timeout_sec, left))
                    calc = fr.compute(receipt)
                except ExtractorError as exc:
                    log.warning("換匯收據讀取失敗 event=%s code=%s", ctx.event_id, exc.code)
                    calc = TIMEOUT_TEXT if exc.code == "timeout" else EXTRACT_FAILED_TEXT
                finally:
                    self._images_in_use.discard(plan.message_id)
                if isinstance(calc, str):
                    reply = Reply([calc], {"command": "fx_image", "error": "not_usable"})
                else:
                    live = await self._live_quotes(ctx)       # 合理性參考（網路在寫入交易外；查不到用已存的）

                    def save() -> Reply:
                        with self.db.write() as conn:
                            ensure_open(conn, ctx, self.settings, check_budget=False)
                            ref = fr.reference(live, fx_rates.stored_board(conn), calc.cur1, calc.cur2)
                            judged = fr.judge(calc, ref)
                            # 讀圖要好幾秒，期間可能剛被拿掉（或加上）共同管理員 → 用現在的名單判斷
                            now_gs = group_conf.apply(self.settings, group_conf.load(conn, ctx.group_id, self.settings))
                            if (judged.cur1_minor is not None and not judged.excluded
                                    and not now_gs.is_admin(ctx.user_id)
                                    and fr.stored_calc(conn, ctx.group_id, plan.message_id) is None):
                                r = commands.pending_receipt(self.settings, ctx, judged, plan.message_id)
                                close_job(conn, ctx, r)       # 成員傳的：管理員按〔確認這張〕才存（FX-03）
                                return r
                            new = fr.save(conn, ctx.group_id, plan.message_id, judged, ctx.user_id or "", ctx.event_id)
                            if not new:                       # 同一張已存過：回覆照存的那筆（金額、是否列入）
                                judged = fr.stored_calc(conn, ctx.group_id, plan.message_id) or judged
                            r = commands.receipt_reply(conn, self.settings, ctx.group_id, judged,
                                                       stored=new and judged.cur1_minor is not None,
                                                       duplicate=not new, live=live)
                            close_job(conn, ctx, r)
                            return r
                    reply = await asyncio.to_thread(save)
            reply = await asyncio.to_thread(respond, self.db, self.settings, ctx, reply)
        except JobClosed:
            return
        except BudgetExceeded:
            reply = None
        except Exception:
            log.exception("換匯收據處理失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        finally:
            await asyncio.to_thread(self._release_slot, ctx.event_id)
        if reply is None:
            await self._expire(job, payload)
        else:
            await self._deliver(job, payload, reply)

    async def _live_quotes(self, ctx: Ctx) -> fx_rates.Board | None:
        """查兆豐牌價（時限在剩餘預算內）；查到就存進 fx_live_quotes（網頁帳本、之後查不到時用），連同批次 id。
        失敗 → None。回傳 {code: StoredQuote}（同一批）。"""
        left = _pkg.work_left(self.settings, ctx.deadline_at)
        if self.fx is None or left <= 1:
            return None
        got = await self.fx.fetch(timeout=min(FX_TIMEOUT_SEC, left))
        if not got:
            return None
        quotes, batch = got
        now = utc_iso()

        def save() -> None:
            with self.db.write() as conn:
                fx_rates.save_quotes(conn, quotes, now, batch)
        try:
            await asyncio.to_thread(save)
        except Exception:                      # 快取存不進去不影響這次回覆
            log.exception("兆豐牌價存檔失敗")
        return fx_rates.board_of(quotes, now, batch)

    async def _settle_merge(self, ctx: Ctx, detail: bool, target: str | None = None) -> Reply:
        """合併結算（target=None＝照群組設定）：有要換算的幣別、其中有沒有管理員匯率也沒有換匯收據的才查兆豐；
        查不到 → 用 bot 最近一次查到的牌價；還缺 → 原幣分開＋提示設匯率。"""
        def need() -> bool:
            with self.db.read() as conn:
                return commands.needs_live(conn, self.settings, ctx.group_id, target)
        live = None
        if commands.target_code(self.settings, target) is not None and await asyncio.to_thread(need):
            live = await self._live_quotes(ctx)
        return await asyncio.to_thread(commands.write, self.db, self.settings, ctx, lambda conn: commands.settle(
            conn, self.settings, ctx, target=target, detail=detail, live=live))

    _settle_twd = _settle_merge           # 舊名

    async def _run_settle_merge(self, job, payload: dict, ctx: Ctx, detail: bool, target: str | None = None) -> None:
        try:
            reply = await self._settle_merge(ctx, detail, target)
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        except Exception:
            log.exception("合併結算失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        await self._deliver(job, payload, reply)

    _run_settle_twd = _run_settle_merge   # 舊名

    async def _run_fx(self, job, payload: dict, ctx: Ctx) -> None:
        try:
            reply = await self._fx_reply(ctx)
        except JobClosed:
            return
        except Exception:
            log.exception("匯率查詢失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        await self._deliver(job, payload, reply)

    async def _fx_reply(self, ctx: Ctx) -> Reply:
        """兆豐牌價（時限在剩餘預算內）＋帳裡外幣目前會選到的結算匯率（§5.3.4）。只讀，不改結算匯率。"""
        live = await self._live_quotes(ctx)

        def current():
            with self.db.read() as conn:
                return commands.fx_items(conn, self.settings, ctx.group_id, live)
        items, base = await asyncio.to_thread(current)
        text = format_quote(live, items, base)
        return await asyncio.to_thread(
            respond, self.db, self.settings, ctx, Reply([text], {"command": "fx_quote", "live": live is not None}))
