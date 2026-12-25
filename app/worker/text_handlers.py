"""文字／postback 事件分派：固定指令、引用回覆、未啟用群組的設定精靈、成員進出與名稱。"""

from __future__ import annotations

import asyncio
import dataclasses
import logging

from .. import clarify, commands, hosts, inline_add, intent, learn, ledger, liff, purge, setup
from ..entries import receipt_ask, recent_receipt
from ..context import BudgetExceeded, Ctx, JobClosed, Reply
from ..entries import EntryPlan, IntentPlan, QuotedEntry
from ..extractor import ExtractorError
from ..text_parser import normalize
from .events import RULES_RESERVE_SEC, STALE_BUTTON, postback_command, replace_mentions, stale_postback, strip_self_mentions

# work_left、MIN_EXTRACT_SEC 執行時才從套件（app.worker）取：測試 monkeypatch 套件上的名稱，這裡才看得到
from .. import worker as _pkg

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）


class TextHandlersMixin:
    def _observe_members(self, group_id: str, user_ids: list[str]) -> None:
        with self.db.write() as conn:
            for uid in user_ids:
                conn.execute(
                    "INSERT INTO members (group_id, line_user_id, display_name) VALUES (?,?,'') "
                    "ON CONFLICT (group_id, line_user_id) DO NOTHING",
                    (group_id, uid),
                )

    def _members_left(self, group_id: str, user_ids: list[str], event_id: str) -> None:
        with self.db.write() as conn:
            ledger.mark_members_left(conn, group_id, user_ids, event_id)

    async def _handle_setup_only(self, job, payload: dict) -> None:
        """未啟用群組（webhook 只收 join、@我 的文字、cmd=setup 按鈕，且不存訊息內容）：
        bot 被邀進群組 → 啟用卡；任何人 @我 → 同一張卡；按鈕 → 啟用（沒核准＝申請）／退出／設定精靈。"""
        eid, gid = job["webhook_event_id"], job["group_id"]
        user_id = payload.get("source", {}).get("userId")
        if job["event_type"] == "memberLeft":
            # 啟用時排進佇列、處理前群組被停用（暫停、撤銷、自己停用）：離開照樣生效（擁有者後台規格 §5.4）
            ids = [m["userId"] for m in payload.get("left", {}).get("members", []) if m.get("userId")]
            await asyncio.to_thread(self._members_left, gid, ids, eid)
        ctx = Ctx(group_id=gid, event_id=eid, user_id=user_id, text="設定", event_at=job["event_at"],
                  deadline_at=job["deadline_at"])
        if job["event_type"] == "join" and payload.get("replyToken"):
            await self._handle_quick(job, payload, lambda: commands.write(
                self.db, self.settings, ctx, lambda conn: setup.join_reply(conn, self.settings, ctx)))
            return
        if user_id and job["event_type"] == "postback" and (pp := purge.parse(payload)) is not None:
            await self._handle_quick(job, payload, lambda: purge.run(self.db, self.settings, ctx, *pp,
                                                                         on_checkpoint_fail=self._checkpoint_later))
            return
        if user_id and job["event_type"] == "postback":
            parsed = setup.parse(payload)
            if parsed is not None:
                step, params = parsed
                if step == "enable":
                    params = {**params, **await self._applicant_names(gid, user_id)}
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: setup.handle(conn, self.settings, ctx, step, params)))
                return
        elif user_id and job["event_type"] == "message.text":
            msg = payload.get("message", {})
            if strip_self_mentions(msg.get("text", ""), msg.get("mention"))[0]:
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: setup.enable_prompt(conn, self.settings, ctx)))
                return
        await asyncio.to_thread(self._finish, eid, "completed", "skipped", ignored=True)

    async def _applicant_names(self, group_id: str, user_id: str) -> dict:
        """按〔✅ 啟用記帳〕的人要送申請（或是群組管理者）→ 先向 LINE 取他的名字與群組名稱（給後台看）。
        擁有者、已有待核准／被拒絕申請的人不查。失敗 → 空字串（申請照送）。"""
        def need() -> bool:
            with self.db.read() as conn:
                return hosts.needs_names(conn, self.settings, group_id, user_id)
        if not await asyncio.to_thread(need):
            return {}
        name, gname = await asyncio.gather(self.line.group_member_name(group_id, user_id, timeout=3),
                                           self.line.group_name(group_id, timeout=3), return_exceptions=True)
        return {"display_name": name if isinstance(name, str) else "",
                "group_name": gname if isinstance(gname, str) else ""}

    async def _handle_non_image(self, job, payload: dict) -> None:
        eid, gid = job["webhook_event_id"], job["group_id"]
        etype = job["event_type"]
        user_id = payload.get("source", {}).get("userId")
        if not self._group_enabled():
            await self._handle_setup_only(job, payload)
            return

        if etype == "memberJoined":
            ids = [m["userId"] for m in payload.get("joined", {}).get("members", []) if m.get("userId")]
            await asyncio.to_thread(self._observe_members, gid, ids)
            if ids and payload.get("replyToken"):
                await self._welcome(job, payload, ids)       # 歡迎卡＋登記按鈕（§7.1，2026-12-10）
                return
        elif etype == "memberLeft":
            ids = [m["userId"] for m in payload.get("left", {}).get("members", []) if m.get("userId")]
            await asyncio.to_thread(self._members_left, gid, ids, eid)
        elif etype == "message.text":
            if user_id:
                await asyncio.to_thread(self._observe_members, gid, [user_id])
                self._refresh_name(gid, user_id)
            msg = payload.get("message", {})
            mentioned, command_text, mentions = replace_mentions(msg.get("text", ""), msg.get("mention"))
            quoted = str(msg["quotedMessageId"]) if msg.get("quotedMessageId") else None
            ctx = Ctx(group_id=gid, event_id=eid, user_id=user_id, text=command_text, mentions=mentions,
                      quoted_id=quoted, event_at=job["event_at"], deadline_at=job["deadline_at"])
            # LIFF 表單送出的「📝 記帳：…」：不用 @，照固定格式記帳（不進 LLM）
            if not mentioned and self.settings.liff_enabled and liff.is_form_message(msg.get("text", "")):
                await self._handle_quick(job, payload, lambda: commands.liff_entry(
                    self.db, self.settings, ctx, msg.get("text", "")))
                return
            # 記帳卡〔✏️ 修改〕表單送出的「✏️ 修改 #N：…」：不用 @，走改帳同一條路（不進 LLM）
            if not mentioned and self.settings.liff_enabled and liff.is_edit_message(msg.get("text", "")):
                await self._handle_quick(job, payload, lambda: commands.liff_edit(
                    self.db, self.settings, ctx, msg.get("text", "")))
                return
            # 逐項分網頁送出的「🧾 逐項分 #N…」：不用 @，走改帳同一條路（不進 LLM）
            if not mentioned and self.settings.liff_enabled and liff.is_items_message(msg.get("text", "")):
                raw = msg.get("text", "")
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: commands.liff_items(conn, self.settings, ctx, raw)))
                return
            # 加入網頁送出的「🙋 加入：名字｜別名：…」：不用 @，登記＋別名（不進 LLM；身分是發訊者）
            if not mentioned and self.settings.liff_enabled and liff.is_join_message(msg.get("text", "")):
                raw = msg.get("text", "")
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: commands.liff_join(conn, self.settings, ctx, raw)))
                return
            # 家人朋友網頁送出的「👪 代加入：…」「👪 修改家人朋友…」「👪 加回上次同行的人：…」：不用 @，身分是發訊者、照現況重驗（不進 LLM；VM-06）
            if not mentioned and self.settings.liff_enabled and liff.is_family_message(msg.get("text", "")):
                raw = msg.get("text", "")
                handler = (commands.liff_family_add if liff.is_family_add(raw)
                           else commands.liff_family_readd if liff.is_family_readd(raw) else commands.liff_family_edit)
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: handler(conn, self.settings, ctx, raw)))
                return
            # 登記還款網頁送出的「💸 登記還款：…」：不用 @，身分是發訊者、內容全部重驗（不進 LLM；joint-settlement §5.5）
            if not mentioned and self.settings.liff_enabled and liff.is_repay_message(msg.get("text", "")):
                raw = msg.get("text", "")
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: commands.liff_repay(conn, self.settings, ctx, raw)))
                return
            # 設定網頁送出的「⚙️ 設定：國家 …｜出發 …｜回程 …｜人數 N」：不用 @，權限用發訊者重查（不進 LLM）
            if not mentioned and self.settings.liff_enabled and liff.is_setup_message(msg.get("text", "")):
                raw = msg.get("text", "")
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: commands.liff_setup(conn, self.settings, ctx, raw)))
                return
            # 「收款帳號 …」：後面可能貼了帳號。@ 機器人、或回覆機器人的提問／記帳卡（不用 @ 也會進模型的那些）→ 先攔下來
            # 由規則回小卡，不讓下面引用的路徑拿去問模型（remittance-info §5.2）
            if commands.REMIT_RE.match(normalize(command_text)) and (
                    mentioned or (quoted and await asyncio.to_thread(self._quoted_ours, gid, quoted, user_id))):
                await self._handle_quick(job, payload, lambda: commands.run(self.db, self.settings, ctx))
                return
            # 引用機器人的記帳結果訊息＋固定格式（金額 350、確認、刪…）：不用 #N、也不用 @
            seqs = await asyncio.to_thread(self._quoted_seqs, gid, quoted) if quoted else []
            form = commands.quote_form(command_text) if seqs else None
            if form is not None:
                await self._handle_quick(job, payload, lambda: commands.run_quote(
                    self.db, self.settings, ctx, seqs, form))
                return
            if quoted and not mentioned and learn.REJECT_RE.match(command_text.strip()) \
                    and await asyncio.to_thread(self._quoted_learned, gid, quoted):
                await self._handle_command(job, payload, ctx)      # 引用「依之前的選擇」那則說「不是這個」（不用 @）
                return
            # 原發話者長按回覆機器人的提問（§7.5）：不用 @，原句＋問題＋回答一起再理解一次；別人回覆 → 照舊
            asked = await asyncio.to_thread(self._quoted_clarify, gid, quoted, user_id) \
                if quoted and not seqs else None
            if asked is not None and asked.get(receipt_ask.KEY):
                # 收據分攤提問卡（image-custom-split §5.4）：只看這一題、用存起來的收據欄位再理解（不再讀圖）
                await self._start_receipt_followup(job, payload, dataclasses.replace(ctx, quoted_id=None), asked)
                return
            if asked is not None:
                await self._start_followup(job, payload, dataclasses.replace(ctx, quoted_id=None), asked)
                return
            if seqs:
                # 引用的是機器人訊息、不是圖片：不要去找被引用的圖片；@ 的一般路由要知道引用的是哪幾筆（QE-01）
                ctx = dataclasses.replace(ctx, quoted_id=None, quoted_seqs=tuple(seqs))
            if mentioned and quoted and not seqs:
                # @ 引用已記帳（沒刪除）的收據＝引用那筆記帳卡（image-custom-split §5.2）：固定格式照 quote_form（同記帳卡，
                # 在一般指令路由之前）；其他文字走一般路由，到了記帳規劃才轉引用記帳卡改帳（entries.QuotedEntry）
                rseqs = await asyncio.to_thread(self._quoted_receipt_seqs, gid, quoted)
                form = commands.quote_form(command_text) if rseqs else None
                if form is not None:
                    edit_ctx = dataclasses.replace(ctx, quoted_id=None)
                    await self._handle_quick(job, payload, lambda: commands.run_quote(
                        self.db, self.settings, edit_ctx, rseqs, form))   # 多筆 → 請指定編號
                    return
            if mentioned:
                await self._handle_command(job, payload, ctx)
                return
            if len(seqs) == 1:
                # 沒 @、回覆某筆記帳卡、又不是固定格式（「幣別改成馬幣」以外的說法）：問 LLM 是不是要改這筆
                await self._start_quote_edit(job, payload, ctx, seqs[0])
                return
        elif etype == "postback":
            if (pp := purge.parse(payload)) is not None:        # 到期刪除的按鈕（延後／現在就刪／結束這趟）
                ctx = Ctx(group_id=gid, event_id=eid, user_id=user_id, text="刪除", event_at=job["event_at"],
                          deadline_at=job["deadline_at"])
                await self._handle_quick(job, payload, lambda: purge.run(self.db, self.settings, ctx, *pp,
                                                                         on_checkpoint_fail=self._checkpoint_later))
                return
            if (sp := setup.parse(payload)) is not None:
                ctx = Ctx(group_id=gid, event_id=eid, user_id=user_id, text="設定", event_at=job["event_at"],
                          deadline_at=job["deadline_at"])
                await self._handle_quick(job, payload, lambda: commands.write(
                    self.db, self.settings, ctx, lambda conn: setup.handle(conn, self.settings, ctx, *sp)))
                return
            parsed = postback_command(payload)
            if parsed is not None:
                cmd, seq, params = parsed
                if cmd == "join" and user_id:           # 加入卡：先向 LINE 取按的人的顯示名稱（用它登記）
                    await self._learn_name(gid, user_id)
                ctx = Ctx(group_id=gid, event_id=eid, user_id=user_id, text=commands.POSTBACK_COMMANDS[cmd],
                          mentions=[], quoted_id=None, event_at=job["event_at"], deadline_at=job["deadline_at"])
                await self._handle_quick(job, payload, lambda: commands.run_postback(
                    self.db, self.settings, ctx, cmd, seq, params))
                return
            if payload.get("replyToken") and stale_postback(payload):     # 舊卡片上已拿掉的功能：友善提示，不崩
                await self._handle_quick(job, payload, lambda: Reply([STALE_BUTTON], {"error": "stale_button"}))
                return
        # join、未 @ 的文字、不認得的 postback、其他事件：不回覆
        await asyncio.to_thread(self._finish, eid, "completed", "skipped", ignored=True)

    async def _start_quote_edit(self, job, payload: dict, ctx: Ctx, seq: int, other: str = "skip") -> None:
        """引用回覆記帳卡的自然語言：LLM 判斷「改這筆」→ 確認卡。
        other：不是要改這筆、LLM 不可用、名額滿時怎麼辦（_not_quote_edit）。"""
        try:
            qp = None
            if self.extractor is not None and self._remaining(job) > self.settings.reply_reserve_sec:
                qp = await asyncio.to_thread(intent.quote_plan, self.db, self.settings, ctx, seq)
            reserved = qp is not None and await asyncio.to_thread(self._reserve_slot, ctx, False)
        except JobClosed:
            return
        if not reserved:
            await self._not_quote_edit(job, payload, ctx, seq, other)
            return
        self._spawn(self._run_quote_edit(job, payload, ctx, qp, other))

    async def _not_quote_edit(self, job, payload: dict, ctx: Ctx, seq: int, other: str, model: bool = True) -> None:
        """引用回覆不是要改這筆，或模型不能用。other：
        - skip（沒 @）：不回、不留原文。
        - card（@ 引用已記帳的收據；image-custom-split §5.2）：有 @ 就是在叫機器人 → 回這筆的記帳卡。
        - route（@ 引用記帳卡；QE-01）：可能是新的一筆帳或別的指令 → 當作沒引用，走一般路由。
        model=False：模型剛失敗 → 一般路由不再問一次，直接用規則備援（不然時間用完，連規則都來不及記）。"""
        if other == "card":
            await self._quoted_receipt_card(job, payload, ctx, seq)
        elif other == "route":
            if self._remaining(job) <= self.settings.reply_reserve_sec:
                await self._expire(job, payload)
                return
            await self._handle_command(job, payload, dataclasses.replace(ctx, quoted_seqs=()), model)
        else:
            await asyncio.to_thread(self._skip_open, ctx.event_id, True)

    async def _quoted_receipt_card(self, job, payload: dict, ctx: Ctx, seq: int) -> None:
        """@ 引用已記帳的收據、沒說要改什麼 → 這筆的記帳卡（含〔✏️ 修改〕；送出後長按也能改這筆）。"""
        try:
            reply = await asyncio.to_thread(commands.write, self.db, self.settings, ctx,
                                            lambda conn: commands.quoted_receipt_card(conn, self.settings, ctx, seq))
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        await self._deliver(job, payload, reply)

    def _quoted_receipt_seqs(self, group_id: str, message_id: str) -> list[int]:
        """被引用的訊息是已記帳的收據 → 它記出來、還沒刪除的 #N（分開記成多筆 → 好幾個）；其他 → []。"""
        with self.db.read() as conn:
            return ledger.image_seqs(conn, group_id, message_id)

    async def _run_quote_edit(self, job, payload: dict, ctx: Ctx, qp, other: str = "skip") -> None:
        reply: Reply | None = None
        ti = None
        try:
            left = _pkg.work_left(self.settings, ctx.deadline_at) - RULES_RESERVE_SEC
            if left > _pkg.MIN_EXTRACT_SEC:
                try:
                    ti = await self.extractor.extract_text(
                        qp.plan.user_text, qp.plan.members, f"m{qp.plan.sender_id}", qp.plan.today.isoformat(),
                        timeout=min(self.settings.extract_text_timeout_sec, left), quoted_entry=qp.entry)
                except ExtractorError as exc:
                    log.warning("引用改帳判斷失敗（other=%s） event=%s code=%s", other, ctx.event_id, exc.code)
                if ti is not None:
                    reply = await asyncio.to_thread(intent.quote_commit, self.db, self.settings, ctx, qp, ti)
        except JobClosed:
            return
        except BudgetExceeded:
            reply = None
        except Exception:
            log.exception("引用改帳處理失敗 event=%s", ctx.event_id)
            reply = None
        finally:
            await asyncio.to_thread(self._release_slot, ctx.event_id)
        if reply is not None:
            await self._deliver(job, payload, reply)
            return
        try:
            await self._not_quote_edit(job, payload, ctx, qp.seq, other, model=ti is not None)
        except Exception:                 # 背景工作：沒有主迴圈接著處理
            log.exception("引用改帳退回處理失敗 event=%s", ctx.event_id)
            await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")

    def _quoted_clarify(self, group_id: str, message_id: str, user_id: str | None) -> dict | None:
        with self.db.read() as conn:
            return clarify.quoted(conn, group_id, message_id, user_id)

    def _quoted_ours(self, group_id: str, message_id: str, user_id: str | None) -> bool:
        """被引用的是機器人的記帳卡，或正在問這個人的提問。"""
        return bool(self._quoted_seqs(group_id, message_id)) \
            or self._quoted_clarify(group_id, message_id, user_id) is not None

    def _quoted_learned(self, group_id: str, message_id: str) -> bool:
        with self.db.read() as conn:
            return learn.quoted_learned(conn, group_id, message_id) is not None

    def _quoted_seqs(self, group_id: str, message_id: str) -> list[int]:
        with self.db.read() as conn:
            return ledger.quoted_seqs(conn, group_id, message_id)

    async def _handle_quick(self, job, payload: dict, fn) -> None:
        """按鈕／引用回覆的固定指令：不進 LLM，一個短交易內處理並結束事件，用這個事件自己的 reply token 回覆。"""
        if self._remaining(job) <= self.settings.reply_reserve_sec:
            await asyncio.to_thread(self._finish, job["webhook_event_id"], "expired", "skipped", "budget_exceeded")
            return
        try:
            reply = await asyncio.to_thread(fn)
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        if isinstance(reply, Ctx):      # 用新內容當一般指令重跑
            await self._handle_command(job, payload, reply)
            return
        if isinstance(reply, inline_add.RuleRerun):   # 規則路徑的新增卡按了 → 重跑原句（第二段）
            await self._run_rule_rerun(job, payload, reply)
            return
        if isinstance(reply, learn.Resolved):   # 選了「語義不明」的某個選項 → 照一般意圖路徑
            await self._run_resolved(job, payload, reply)
            return
        if isinstance(reply, recent_receipt.UseReceipt):   # 傳完圖直接打字的卡〔用剛才的收據〕→ 引用收據記帳
            await self._run_use_receipt(job, payload, reply.ctx)
            return
        await self._deliver(job, payload, reply)

    async def _run_use_receipt(self, job, payload: dict, ctx: Ctx) -> None:
        """原句＋引用那張圖：直接走 entries.plan 的引用模式（不經 commands.run 的固定指令路由；image-custom-split
        §5.2 Q5）。回 EntryPlan → 讀圖；回 Reply（圖已被記走、被清掉、沒登記…）→ 結束事件並回覆。"""
        from .. import entries
        from ..context import respond
        try:
            outcome = await asyncio.to_thread(entries.plan, self.db, self.settings, ctx)
            if isinstance(outcome, EntryPlan):
                await self._start_llm(job, payload, ctx, outcome)
                return
            if not isinstance(outcome, Reply):        # 引用模式不會回 IntentPlan；保險起見不記帳
                outcome = Reply([intent.UNCLEAR], {"error": "resolved_plan"})
            reply = await asyncio.to_thread(respond, self.db, self.settings, ctx, outcome)
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        await self._deliver(job, payload, reply)

    async def _handle_command(self, job, payload: dict, ctx: Ctx, model: bool = True) -> None:
        if self._remaining(job) <= self.settings.reply_reserve_sec:
            if (rr := inline_add.RULE_RESUME.get()) is not None:
                # 規則路徑第二段：人已經加入（第一段已提交）→ 照逾時回「X已加入；這筆還沒記：處理逾時」＋〔接著記這筆〕
                await self._rule_failed(job, payload, rr, "expired", "budget_exceeded", "處理逾時")
                return
            await asyncio.to_thread(self._finish, ctx.event_id, "expired", "skipped", "budget_exceeded")
            return
        try:
            outcome = await asyncio.to_thread(commands.run, self.db, self.settings, ctx)
        except JobClosed:
            return
        except BudgetExceeded:
            await self._expire(job, payload)
            return
        if isinstance(outcome, inline_add.RuleRerun):     # 打字回答了「成員是誰」→ 用換好名字的內容重跑
            await self._run_rule_rerun(job, payload, outcome)
            return
        if isinstance(outcome, learn.Resolved):
            await self._run_resolved(job, payload, outcome)
            return
        if isinstance(outcome, IntentPlan):
            await self._start_intent(job, payload, ctx, outcome, model)
            return
        if isinstance(outcome, EntryPlan):
            await self._start_llm(job, payload, ctx, outcome)
            return
        if isinstance(outcome, QuotedEntry):     # @ 引用記帳卡（QE-01）；已記帳的收據＝引用那筆記帳卡（image-custom-split §5.2）
            plain = dataclasses.replace(ctx, quoted_id=None)
            if len(outcome.seqs) == 1:
                await self._start_quote_edit(job, payload, plain, outcome.seqs[0],
                                             other="route" if ctx.quoted_seqs else "card")
            else:                                # 好幾筆：不猜哪一筆，請他指定編號（同引用多筆記帳卡的固定格式）
                from ..context import respond
                await self._handle_quick(job, payload, lambda: respond(
                    self.db, self.settings, plain, commands.ambiguous_reply(outcome.seqs)))
            return
        if isinstance(outcome, commands.SettlePlan):
            self._spawn(self._run_settle_merge(job, payload, ctx, outcome.detail, outcome.target))
            return
        if isinstance(outcome, commands.FxImagePlan):
            await self._start_fx_image(job, payload, ctx, outcome)
            return
        if isinstance(outcome, commands.FxQuotePlan):
            self._spawn(self._run_fx(job, payload, ctx))   # 連網，不擋其他指令
            return
        await self._deliver(job, payload, outcome)

    async def _run_rule_rerun(self, job, payload: dict, rr) -> None:
        """規則路徑的第二段（virtual-members §5.4-F）：原句照一般路由重跑（模型可用就用）。
        - 群組設定重新載入（第一段改了名單與人數）；「今天」與圖片照題目存的（rr.ctx 已換好）；
        - Ctx.resume：寫帳與關掉「接著記這筆」在同一個交易（重按、重送只記一筆）；
        - RULE_RESUME：這個事件（含背景的模型／讀圖工作）送出回覆前照三種結果組回覆（_deliver）；
          沒有加人的按鈕不設，成功、逾時、出錯都照一般記帳回（RD-04）。"""
        from .. import group_conf
        from ..context import ResumeGone, respond
        from .events import _GROUP_SETTINGS
        token = rule = None
        try:
            if rr.resume is not None:
                await asyncio.to_thread(self._restart_resume, rr.resume, rr.ctx.event_id)
                gs = await asyncio.to_thread(group_conf.for_group, self.db, self._settings, rr.ctx.group_id)
                token = _GROUP_SETTINGS.set(gs)
            rule = inline_add.RULE_RESUME.set(rr if rr.added else None)
            try:
                await self._handle_command(job, payload, rr.ctx)
            except ResumeGone:            # 別的按鈕事件已經記好或關掉
                reply = await asyncio.to_thread(respond, self.db, self.settings, dataclasses.replace(rr.ctx, resume=None),
                                                Reply([inline_add.DONE], {"choice": inline_add.GO_KIND, "error": "choice"}))
                await self._deliver(job, payload, reply)
            except (JobClosed, BudgetExceeded):
                raise
            except Exception:
                if rr.resume is None:
                    raise
                log.exception("規則路徑重跑原句失敗 event=%s", rr.ctx.event_id)
                await self._fail_open(job, payload, "internal_error", "處理失敗，請稍後再試")
        finally:
            if rule is not None:
                inline_add.RULE_RESUME.reset(rule)
            if token is not None:
                _GROUP_SETTINGS.reset(token)

    # ---- 成員名稱 ----

    async def _welcome(self, job, payload: dict, ids: list[str]) -> None:
        """新朋友入群：向 LINE 取顯示名稱（取不到 → None，卡片只給打字提示）、存成 display_name，回歡迎卡。"""
        gid = job["group_id"]
        ids = ids[:commands.members.WELCOME_MAX]
        got = await asyncio.gather(*(self.line.group_member_name(gid, u, timeout=3) for u in ids),
                                   return_exceptions=True)
        joined = [(u, n if isinstance(n, str) else None) for u, n in zip(ids, got)]

        def save() -> None:
            with self.db.write() as conn:
                for uid, name in joined:
                    if name:
                        conn.execute("UPDATE members SET display_name=? WHERE group_id=? AND line_user_id=? "
                                     "AND display_name<>?", (name, gid, uid, name))
        await asyncio.to_thread(save)
        ctx = Ctx(group_id=gid, event_id=job["webhook_event_id"], user_id=None, text="（新朋友加入）",
                  event_at=job["event_at"], deadline_at=job["deadline_at"])
        await self._handle_quick(job, payload, lambda: commands.write(
            self.db, self.settings, ctx, lambda conn: commands.welcome(conn, self.settings, ctx, joined)))

    async def _learn_name(self, group_id: str, user_id: str) -> None:
        """按〔🙋 我要加入記帳〕的人：建 members 列、向 LINE 取顯示名稱（3 秒；取不到就留空，卡片請他打字）。"""
        await asyncio.to_thread(self._observe_members, group_id, [user_id])
        name = await self.line.group_member_name(group_id, user_id, timeout=3)
        if not name:
            return

        def save() -> None:
            with self.db.write() as conn:
                conn.execute("UPDATE members SET display_name=? WHERE group_id=? AND line_user_id=? "
                             "AND display_name<>?", (name, group_id, user_id, name))
        await asyncio.to_thread(save)

    def _refresh_name(self, group_id: str, user_id: str) -> None:
        if self.line.profile_cached(group_id, user_id):
            return

        async def refresh() -> None:
            name = await self.line.group_member_name(group_id, user_id)
            if not name:
                return

            def save() -> None:
                with self.db.write() as conn:
                    conn.execute("UPDATE members SET display_name=? WHERE group_id=? AND line_user_id=? "
                                 "AND display_name<>?", (name, group_id, user_id, name))
            await asyncio.to_thread(save)

        self._spawn(refresh())
