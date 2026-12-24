"""自由文字：LLM 意圖優先、學到的說法、規則護欄與備援。"""

from __future__ import annotations

import asyncio
import dataclasses
import logging

from .. import clarify, commands, entries, inline_add, intent, learn
from ..context import BudgetExceeded, Ctx, JobClosed, Reply, ResumeGone, respond
from ..entries import IntentPlan
from ..extractor import ExtractorError
from .events import RULES_RESERVE_SEC, card_messages

# work_left、MIN_EXTRACT_SEC 執行時才從套件（app.worker）取：測試 monkeypatch 套件上的名稱，這裡才看得到
from .. import worker as _pkg

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）


class IntentFlowMixin:
    # ---- 自由文字：LLM 意圖優先、規則護欄與備援 ----

    async def _start_intent(self, job, payload: dict, ctx: Ctx, plan: IntentPlan, model: bool = True) -> None:
        """model=False：這則訊息的模型呼叫剛失敗過（引用改帳判斷）→ 不再問一次，直接走規則備援。"""
        try:
            hit = await asyncio.to_thread(self._learned_hit, ctx, plan)
        except JobClosed:
            return
        if hit is not None:
            await self._run_resolved(job, payload, hit, plan)
            return
        try:
            reserved = model and self.extractor is not None and \
                await asyncio.to_thread(self._reserve_slot, ctx, False)
            if not reserved:  # 名額滿、未設定 LLM 或剛失敗過：不拒絕，立即走規則路徑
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
            left = _pkg.work_left(self.settings, ctx.deadline_at) - RULES_RESERVE_SEC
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
        except ResumeGone:                        # 規則路徑第二段：別的按鈕事件已經記好或關掉
            reply = await asyncio.to_thread(respond, self.db, self.settings, dataclasses.replace(ctx, resume=None),
                                            Reply([inline_add.DONE], {"choice": inline_add.GO_KIND, "error": "choice"}))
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
        if res.resume is not None:
            await self._run_resume(job, payload, res)
            return
        ctx = res.ctx
        if res.said_at:        # 記帳當下加人第二段出的題目被按：「今天」照原句時間（再出題也繼續記著）
            ctx = dataclasses.replace(ctx, said_at=res.said_at)
        try:
            if plan is None:   # 已知意圖一律當文字記帳（不回找圖片：期間新傳的圖不改變答案的意思）
                said = dataclasses.replace(ctx, event_at=res.said_at) if res.said_at else ctx
                plan = await asyncio.to_thread(entries.plan, self.db, self.settings, said, lookback=False)
            if not isinstance(plan, IntentPlan):
                reply = Reply([intent.UNCLEAR], {"error": "resolved_plan"})
                await asyncio.to_thread(respond, self.db, self.settings, ctx, reply)
            else:
                plan = dataclasses.replace(plan, answer=res.answer)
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

    async def _run_resume(self, job, payload: dict, res: learn.Resolved) -> None:
        """記帳當下加人的第二段（virtual-members §5.4-D 2、3）：用換好代號的完整輸出走已知意圖那條路。
        - 群組設定重新載入（第一段改了名單與人數，max_split 要是新的）；
        - 「今天」用原句那則訊息的時間（回覆、期限、操作時間照按鈕事件）；換上去的成員視同句子有寫到；
        - Ctx.resume：每個寫入交易先驗「接著記這筆」還開著，入帳／出下一題的同一個交易關掉（只記一筆）。"""
        from .. import group_conf
        from ..context import ResumeGone
        from ..extractor.base import parse_text_intent
        from .events import _GROUP_SETTINGS
        ctx = dataclasses.replace(res.ctx, resume=res.resume, said_at=res.said_at or None)
        token = None
        try:
            await asyncio.to_thread(self._restart_resume, res.resume, ctx.event_id)
            gs = await asyncio.to_thread(group_conf.for_group, self.db, self._settings, ctx.group_id)
            token = _GROUP_SETTINGS.set(gs)
            try:
                said = dataclasses.replace(ctx, event_at=res.said_at or ctx.event_at)
                plan = await asyncio.to_thread(entries.plan, self.db, self.settings, said, lookback=False)
                if isinstance(plan, IntentPlan):
                    plan = dataclasses.replace(plan, named=frozenset(res.named))
                    reply = await self._dispatch_ti(ctx, plan, parse_text_intent(res.obj))
                else:
                    reply = plan if isinstance(plan, Reply) and "error" in (plan.result or {}) \
                        else Reply([intent.UNCLEAR], {"error": "resolved_plan"})
                    reply = await asyncio.to_thread(respond, self.db, self.settings, ctx, reply)
            except ResumeGone:             # 別的按鈕事件已經記好或關掉
                reply = await asyncio.to_thread(respond, self.db, self.settings, dataclasses.replace(ctx, resume=None),
                                                Reply([inline_add.DONE], {"choice": inline_add.GO_KIND,
                                                                          "error": "choice"}))
                await self._deliver(job, payload, reply)
                return
            if isinstance(reply, Ctx):
                await self._handle_command(job, payload, reply)
                return
            reply = await asyncio.to_thread(inline_add.settle, self.db, self.settings, reply, res)
        except JobClosed:
            return
        except BudgetExceeded:
            await self._resume_failed(job, payload, res, "expired", "budget_exceeded", "處理逾時")
            return
        except Exception:
            log.exception("接著記這筆處理失敗 event=%s", ctx.event_id)
            await self._resume_failed(job, payload, res, "failed", "internal_error", "處理失敗")
            return
        finally:
            if token is not None:
                _GROUP_SETTINGS.reset(token)
        await self._deliver(job, payload, reply)

    async def _resume_failed(self, job, payload: dict, res: learn.Resolved, state: str, code: str,
                             reason: str) -> None:
        """第二段逾時或出錯：人已經加入、「接著記這筆」還開著 → 跟記不成一樣回「奶奶已加入；這筆還沒記：…」
        ＋〔接著記這筆〕〔取消這筆〕（inline_add.finish）。事件仍在 processing 才結束（不覆蓋已提交的結果）。"""
        from ..context import restart_resume
        from ..db import finish_job, utc_iso
        eid = job["webhook_event_id"]
        result = {"choice": inline_add.GO_KIND, "error": code}

        def close() -> bool | None:
            """None＝事件已結束（不回）；True＝題目還能接續；False＝題目已失效（被作廢或過期）→ 不給按鈕。"""
            with self.db.write() as conn:
                row = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?", (eid,)).fetchone()
                if row is None or row["state"] != "processing":
                    return None
                finish_job(conn, eid, state, None, code, result)
                # 這個事件出了但沒送出的下一題一起作廢：不然〔取消這筆〕或〔接著記這筆〕記好之後，
                # 打字回答（例：MYR）還會對到那題、再記一筆
                restart_resume(conn, res.resume, eid)
                go = conn.execute("SELECT state, expires_at FROM pending_choices WHERE choice_id=?",
                                  (res.resume,)).fetchone()
                return go is not None and go["state"] == "open" and go["expires_at"] > utc_iso()

        alive = await asyncio.to_thread(close)
        if alive is None:
            return
        if alive:
            reply = inline_add.finish(self.settings, Reply([f"{reason}，請按〔接著記這筆〕再試一次"], result), res)
        else:
            head = (res.added or {}).get("head")
            reply = Reply([(f"{head}；" if head else "") + f"這筆還沒記：{reason}，請重新記一次"], result, closed=True)
        await self._deliver(job, payload, reply)

    # ---- 回答提問（§7.5）：原發話者長按回覆機器人的問題 ----

    async def _start_followup(self, job, payload: dict, ctx: Ctx, asked: dict) -> None:
        try:
            # 重啟後重跑：上一次出了但沒送出的下一題先作廢（在主迴圈裡做，後面的訊息才不會答到它）
            if not await asyncio.to_thread(self._drop_next_question, ctx, asked["message_id"]):
                await asyncio.to_thread(self._skip_open, ctx.event_id)     # 那題已經被答掉，這筆記過了
                return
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
            elif not await asyncio.to_thread(self._hold_clarify, ctx, asked["message_id"]):
                await asyncio.to_thread(self._skip_open, ctx.event_id)     # 同一題已經被回答過了
                return
            else:
                ctx = dataclasses.replace(ctx, answering=asked["message_id"])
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

    def _hold_clarify(self, ctx: Ctx, message_id: str) -> bool:
        with self.db.write() as conn:
            return clarify.hold(conn, ctx.group_id, message_id, ctx.event_id)

    def _drop_next_question(self, ctx: Ctx, message_id: str) -> bool:
        with self.db.write() as conn:
            return clarify.drop_next(conn, ctx.group_id, message_id, ctx.event_id)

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
