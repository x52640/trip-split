"""自由文字：LLM 意圖優先、學到的說法、規則護欄與備援。"""

from __future__ import annotations

import asyncio
import dataclasses
import logging

from .. import clarify, commands, entries, intent, learn
from ..context import BudgetExceeded, Ctx, JobClosed, Reply, respond
from ..entries import IntentPlan
from ..extractor import ExtractorError
from .events import card_messages

# work_left、MIN_EXTRACT_SEC 執行時才從套件（app.worker）取：測試 monkeypatch 套件上的名稱，這裡才看得到
from .. import worker as _pkg

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）


class IntentFlowMixin:
    # ---- 自由文字：LLM 意圖優先、規則護欄與備援 ----

    async def _start_intent(self, job, payload: dict, ctx: Ctx, plan: IntentPlan) -> None:
        try:
            hit = await asyncio.to_thread(self._learned_hit, ctx, plan)
        except JobClosed:
            return
        if hit is not None:
            await self._run_resolved(job, payload, hit, plan)
            return
        try:
            reserved = self.extractor is not None and \
                await asyncio.to_thread(self._reserve_slot, ctx, False)
            if not reserved:  # 名額滿或未設定 LLM：不拒絕，立即走規則路徑
                reply = await asyncio.to_thread(intent.fallback, self.db, self.settings, ctx)
                await self._deliver(job, payload, reply)
                return
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        self._spawn(self._run_intent(job, payload, ctx, plan))

    async def _run_intent(self, job, payload: dict, ctx: Ctx, plan: IntentPlan) -> None:
        reply: Reply | None = None
        try:
            ti = None
            left = _pkg.work_left(self.settings, ctx.deadline_at)
            if left > _pkg.MIN_EXTRACT_SEC:
                try:
                    sender_key = f"m{plan.sender_id}" if plan.sender_id is not None else "unregistered"
                    examples = await asyncio.to_thread(self._similar, ctx.group_id, plan.user_text)
                    ti = await self.extractor.extract_text(
                        plan.user_text, plan.members, sender_key, plan.today.isoformat(),
                        timeout=min(self.settings.extract_text_timeout_sec, left), examples=examples or None)
                    _log_understanding(ctx, ti)
                    await asyncio.to_thread(self._save_understanding, ctx.event_id, ti.understanding)
                except ExtractorError as exc:
                    log.warning("文字意圖失敗，改用規則 event=%s code=%s", ctx.event_id, exc.code)
            if ti is None:
                reply = await asyncio.to_thread(intent.fallback, self.db, self.settings, ctx)
            else:
                reply = await self._dispatch_ti(ctx, plan, ti)
            if isinstance(reply, Ctx):            # LLM 判斷出唯讀指令 → 照一般指令路徑跑
                await self._handle_command(job, payload, reply)
                return
        except JobClosed:
            return
        except BudgetExceeded:
            reply = None
        except Exception:
            log.exception("文字意圖處理失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        finally:
            await asyncio.to_thread(self._release_slot, ctx.event_id)
        if reply is None:
            await self._expire(job, payload)
        else:
            await self._deliver(job, payload, reply)

    def _similar(self, group_id: str, text: str) -> list[dict]:
        if len(text) > 200:                       # 長文不比對
            return []
        with self.db.read() as conn:
            if intent.ledger_amount_like(text):     # 記帳句不找（金額、成員組合每次都不同）
                return []
            return learn.similar(conn, group_id, text)

    def _learned_hit(self, ctx: Ctx, plan: IntentPlan) -> learn.Resolved | None:
        """完全相同的說法之前選過（唯讀）→ 直接用，不問 LLM。"""
        if plan.sender_id is None:
            return None
        with self.db.write() as conn:
            hit = learn.match(conn, ctx, plan.user_text, f"m{plan.sender_id}", {m.key for m in plan.members})
            if hit is None:
                return None
            row, full = hit
            learn.used(conn, row, ctx.user_id)
        learn.log_event(self.settings, "learned_hit", text=plan.user_text, phrase=row["phrase_norm"],
                        resolved=learn.describe(full))
        return learn.Resolved(ctx, full, learn.DIRECT_NOTE, row["id"])

    async def _run_resolved(self, job, payload: dict, res: learn.Resolved, plan: IntentPlan | None = None) -> None:
        """已知意圖（選了選項、或學到的說法）→ 跟 LLM 回來之後同一條路徑。"""
        from ..extractor.base import parse_text_intent
        ctx = res.ctx
        try:
            if plan is None:   # 已知意圖一律當文字記帳（不回找圖片：期間新傳的圖不改變答案的意思）
                plan = await asyncio.to_thread(entries.plan, self.db, self.settings, ctx, lookback=False)
            if not isinstance(plan, IntentPlan):
                reply = Reply([intent.UNCLEAR], {"error": "resolved_plan"})
                await asyncio.to_thread(respond, self.db, self.settings, ctx, reply)
            else:
                ti = parse_text_intent(res.obj)
                if res.amount_confirmed:     # 伺服器端記的「使用者按了〔✅ 是〕」，不是從意圖物件讀
                    ti = dataclasses.replace(ti, amount_confirmed=True)
                reply = await self._dispatch_ti(ctx, plan, ti)
            if isinstance(reply, Ctx):
                await self._handle_command(job, payload, reply)
                return
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        except Exception:
            log.exception("已知意圖處理失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        if res.note and "error" not in (reply.result or {}):
            if self.settings.settle_flex and not reply.messages:
                reply.messages = card_messages(reply)
            learn.with_note(reply, res.note)
        if res.learned_id is not None:
            reply.result = {**(reply.result or {}), "learned_id": res.learned_id}
        await self._deliver(job, payload, reply)

    # ---- 回答提問（§7.5）：原發話者長按回覆機器人的問題 ----

    async def _start_followup(self, job, payload: dict, ctx: Ctx, asked: dict) -> None:
        try:
            planned = await asyncio.to_thread(intent.followup_plan, self.db, self.settings, ctx, asked)
            if isinstance(planned, Reply):
                await self._deliver(job, payload, planned)
                return
            reserved = self.extractor is not None and \
                await asyncio.to_thread(self._reserve_slot, ctx, False)
            if not reserved:      # 名額滿或沒有 LLM：這題留著，請他晚點再回覆一次
                reply = await asyncio.to_thread(respond, self.db, self.settings, ctx,
                                                Reply([intent.BUSY_FOLLOWUP], {"clarify": "busy"}))
                await self._deliver(job, payload, reply)
                return
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        self._spawn(self._run_followup(job, payload, asked, *planned))

    async def _run_followup(self, job, payload: dict, asked: dict, ctx: Ctx, plan: IntentPlan, fu) -> None:
        reply: Reply | None = None
        try:
            ti = None
            left = _pkg.work_left(self.settings, ctx.deadline_at)
            if left > _pkg.MIN_EXTRACT_SEC:
                try:
                    ti = await self.extractor.extract_text(
                        fu.llm_text, plan.members, f"m{plan.sender_id}", plan.today.isoformat(),
                        timeout=min(self.settings.extract_text_timeout_sec, left), followup=fu.history)
                    _log_understanding(ctx, ti)
                    await asyncio.to_thread(self._save_understanding, ctx.event_id, ti.understanding)
                except ExtractorError as exc:
                    log.warning("回答提問的理解失敗 event=%s code=%s", ctx.event_id, exc.code)
            if ti is None:
                reply = await asyncio.to_thread(respond, self.db, self.settings, ctx,
                                                Reply([intent.BUSY_FOLLOWUP], {"clarify": "busy"}))
            elif not await asyncio.to_thread(self._take_clarify, ctx.group_id, asked["message_id"]):
                await asyncio.to_thread(self._skip_open, ctx.event_id)     # 同一題已經被回答過了
                return
            else:
                reply = await self._dispatch_ti(ctx, plan, ti, fu)
            if isinstance(reply, Ctx):
                await self._handle_command(job, payload, reply)
                return
        except JobClosed:
            return
        except BudgetExceeded:
            reply = None
        except Exception:
            log.exception("回答提問處理失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
            return
        finally:
            await asyncio.to_thread(self._release_slot, ctx.event_id)
        if reply is None:
            await self._expire(job, payload)
        else:
            await self._deliver(job, payload, reply)

    def _take_clarify(self, group_id: str, message_id: str) -> bool:
        with self.db.write() as conn:
            return clarify.take(conn, group_id, message_id)

    async def _dispatch_ti(self, ctx: Ctx, plan: IntentPlan, ti, followup=None) -> Reply | Ctx:
        if ti.intent == "fx_quote":
            return await self._fx_reply(ctx)
        if plan.sender_id is not None and (req := intent.settle_request(ctx, ti)) is not None \
                and commands.target_code(self.settings, req[0]) is not None:
            return await self._settle_merge(ctx, req[1], req[0])   # 合併結算：可能要查兆豐牌價
        return await asyncio.to_thread(intent.commit, self.db, self.settings, ctx, plan, ti, followup)


def _log_understanding(ctx: Ctx, ti) -> None:
    """log 只記有沒有理解（不含內容）；內容存在事件原文旁邊（db.save_understanding），到期跟原文一起清。"""
    log.info("文字理解 event=%s intent=%s understanding=%s", ctx.event_id, ti.intent,
             "有" if ti.understanding else "無")
