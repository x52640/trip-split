"""回覆送出與送出後的紀錄（引用回覆要用的訊息 ↔ #N、學到的說法）。"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from .. import clarify, commands, learn, ledger
from ..context import Reply
from ..db import utc_iso
from ..format import pack
from .events import card_messages, entry_seqs

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）


class DeliveryMixin:
    def _skip_open(self, event_id: str, ignored: bool = False) -> None:
        """不回覆地結束事件（只在事件還在處理中時）。ignored：機器人沒理的訊息 → 不留訊息文字（db.ignored_stub）。"""
        with self.db.write() as conn:
            row = conn.execute("SELECT state FROM event_jobs WHERE webhook_event_id=?", (event_id,)).fetchone()
            if row is not None and row["state"] == "processing":
                self._finish_in(conn, event_id, "completed", "skipped", ignored=ignored)

    async def _deliver(self, job, payload: dict, reply: Reply) -> None:
        """事件已在交易內結束後才回覆；reply_status 另記。"""
        eid = job["webhook_event_id"]
        token = payload.get("replyToken")
        remaining = self._remaining(job)
        if not token or remaining <= 0 or not (reply.texts or reply.messages):   # 沒內容：不回覆
            await asyncio.to_thread(self._set_reply_status, eid, "skipped")
            if (reply.result or {}).get("leave_group"):
                await self.line.leave_group(job["group_id"])
            return
        if not reply.messages and reply.texts and reply.texts[0].startswith(commands.ROSTER_GATE):
            await asyncio.to_thread(self._roster_gate, job["group_id"], reply)   # 名單未確認：附名單按鈕
        commands.join_gate(reply, self.settings, job["group_id"])   # 還沒登記被擋／閒聊提示：補〔🙋 我要加入記帳〕
        if self.settings.settle_flex and not reply.messages:
            reply.messages = card_messages(reply)
        # 先標 unknown 再送：若送出途中當機，重啟後不會重用 token
        await asyncio.to_thread(self._set_reply_status, eid, "unknown")
        from ..flex import with_quick_reply
        outgoing = with_quick_reply(reply.messages[:5] if reply.messages else pack(reply.texts)[:5], reply.quick)
        status, sent_ids = await self.line.reply_messages_with_ids(
            token, outgoing,
            timeout=min(self.settings.reply_reserve_sec, remaining))
        await asyncio.to_thread(self._set_reply_status, eid, status)
        seqs = entry_seqs(reply.result)
        if status == "sent" and sent_ids and seqs:
            await asyncio.to_thread(self._remember_sent, job["group_id"], sent_ids[0], seqs)
        if status == "sent" and sent_ids and (reply.result or {}).get("learned_id"):
            await asyncio.to_thread(self._remember_learned, job["group_id"], sent_ids, reply.result["learned_id"])
        if status == "sent" and sent_ids and reply.clarify:
            await asyncio.to_thread(self._remember_clarify, job["group_id"], sent_ids, reply.clarify)
        if (reply.result or {}).get("leave_group"):
            await self.line.leave_group(job["group_id"])          # 管理員確認退出：先回覆再離開

    def _roster_gate(self, group_id: str, reply: Reply) -> None:
        try:
            with self.db.read() as conn:
                commands.roster_gate(conn, self.settings, group_id, reply)
        except Exception:  # 補不了按鈕：照原本的文字回
            log.exception("名單按鈕失敗")

    def _remember_learned(self, group_id: str, message_ids: list[str], learned_id: int) -> None:
        try:
            with self.db.write() as conn:
                for mid in message_ids:
                    learn.remember_message(conn, group_id, mid, learned_id)
        except Exception:
            log.exception("記錄學到說法的回覆失敗")

    def _remember_clarify(self, group_id: str, message_ids: list[str], payload: dict) -> None:
        """問發話者的問題 → 記住訊息 id，原發話者長按回覆就能回答（§7.5）。"""
        try:
            with self.db.write() as conn:
                clarify.remember(conn, group_id, message_ids, payload)
        except Exception:  # 記不住只影響引用回答（還能整句重打）
            log.exception("記錄提問訊息失敗")

    def _remember_sent(self, group_id: str, message_id: str, seqs: list[int]) -> None:
        """第一則送出的訊息＝記帳結果（卡片或文字）→ 記住它對應的 #N，30 天前的順手清掉。"""
        now = datetime.now(UTC)
        try:
            with self.db.write() as conn:
                ledger.remember_bot_message(conn, group_id, message_id, seqs, utc_iso(now))
                ledger.purge_bot_messages(conn, utc_iso(now - timedelta(days=ledger.BOT_MESSAGE_TTL_DAYS)))
        except Exception:  # 記不住只影響引用回覆，不影響帳
            log.exception("記錄機器人訊息失敗")
