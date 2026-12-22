"""回覆送出與送出後的紀錄（引用回覆要用的訊息 ↔ #N、學到的說法）。"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from .. import clarify, commands, inline_add, learn, ledger
from ..context import Reply
from ..db import utc_iso
from ..format import pack
from .events import card_messages, entry_seqs

log = logging.getLogger(__package__)       # 與拆檔前同名（app.worker）


# 送出前補旅程記號的按鈕（router.TRIP_POSTBACKS 裡 seq 系列以外的）
TRIP_PREFIXES = ("cmd=roster_fix&", "cmd=fx_set&", "cmd=fx_ok&", "cmd=vm_alias&", "cmd=vm_take&", "cmd=vm_drop&", "cmd=vm_default&",
                 "cmd=vm_back&", "cmd=vm_void&", "cmd=vm_readd_go&", "cmd=vm_readd_no&",
                 "cmd=joint_ask&", "cmd=joint_yes&", "cmd=joint_no&", "cmd=joint_leave", "cmd=joint_on&", "cmd=joint_off&")


def stamp_trip(messages: list, settings) -> list:
    """送出前把旅程記號補到「會改這一趟資料」的按鈕（router.TRIP_POSTBACKS 裡 seq 系列以外的：TRIP_PREFIXES）。按鈕由很多地方產生（卡片、quick reply、純文字退路），集中在這裡補，不用每個產生點各自帶。
    已帶 tr 的不動；legacy 群組（trip_ref_of → None）不補，維持舊格式。"""
    from .. import group_conf
    tr = group_conf.trip_ref_of(settings)
    if not tr:
        return messages

    def fix(node):
        if isinstance(node, dict):
            data = node.get("data")
            out = {k: fix(v) for k, v in node.items()}
            if node.get("type") == "postback" and isinstance(data, str) and "&tr=" not in data \
                    and data.startswith(TRIP_PREFIXES):
                out["data"] = f"{data}&tr={tr}"
            return out
        if isinstance(node, list):
            return [fix(v) for v in node]
        return node
    return [fix(m) for m in messages]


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
        if (rr := inline_add.RULE_RESUME.get()) is not None:      # 規則路徑第二段：照三種結果組回覆
            reply = await asyncio.to_thread(inline_add.settle, self.db, self.settings, reply, rr)
        token = payload.get("replyToken")
        remaining = self._remaining(job)
        if not token or remaining <= 0 or not (reply.texts or reply.messages):   # 沒內容：不回覆
            await asyncio.to_thread(self._set_reply_status, eid, "skipped")
            if (reply.result or {}).get("leave_group"):
                await self._leave(job["group_id"])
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
        outgoing = stamp_trip(outgoing, self.settings)
        status, sent_ids = await self.line.reply_messages_with_ids(
            token, outgoing,
            timeout=min(self.settings.reply_reserve_sec, remaining))
        await asyncio.to_thread(self._set_reply_status, eid, status)
        trip = self._job_trip()
        if status == "sent" and sent_ids and reply.parts is not None and reply.messages:
            # 一次回覆有好幾種用途（記帳卡＋下一題）：照實際送出的 id 逐則記（sent_ids 跟送出的訊息同順序；
            # parts 跟 reply.messages 逐則對齊，截到 5 則的、parts 沒標到的都不關聯）
            for mid, part in zip(sent_ids, reply.parts):
                if part.get("seqs"):
                    await asyncio.to_thread(self._remember_sent, job["group_id"], mid, list(part["seqs"]), trip)
            asked = [mid for mid, part in zip(sent_ids, reply.parts) if part.get("clarify")]
            if asked and reply.clarify:
                await asyncio.to_thread(self._remember_clarify, job["group_id"], asked, reply.clarify, trip)
        else:
            seqs = entry_seqs(reply.result)
            if status == "sent" and sent_ids and seqs:
                await asyncio.to_thread(self._remember_sent, job["group_id"], sent_ids[0], seqs, trip)
            if status == "sent" and sent_ids and reply.clarify:
                await asyncio.to_thread(self._remember_clarify, job["group_id"], sent_ids, reply.clarify, trip)
        if status == "sent" and sent_ids and (reply.result or {}).get("learned_id"):
            await asyncio.to_thread(self._remember_learned, job["group_id"], sent_ids, reply.result["learned_id"],
                                    trip)
        if (reply.result or {}).get("leave_group"):
            await self._leave(job["group_id"])                    # 管理員確認退出：先回覆再離開

    async def _leave(self, group_id: str) -> None:
        """退群；LINE 回成功才記 bot_left_at（settlement-report §5.5a：bot 已不在群組 → 不推預告、到期直接刪）。"""
        started = utc_iso()
        if await self.line.leave_group(group_id):
            try:
                await asyncio.to_thread(self._mark_left, group_id, started)
            except Exception:  # 記不住：之後收到 LINE 的 leave 事件也會記
                log.exception("記錄 bot 已退群失敗")

    def _mark_left(self, group_id: str, started: str) -> None:
        """同 main._bot_presence 的比較：退群呼叫開始之後這個群組又有事件（剛退又被邀回來）→ 不寫；
        已經有值（webhook 的 leave 事件先到）→ 不覆寫。"""
        with self.db.write() as conn:
            conn.execute("UPDATE group_settings SET bot_left_at=? WHERE group_id=? AND bot_left_at IS NULL "
                         "AND NOT EXISTS (SELECT 1 FROM event_jobs WHERE group_id=? AND event_at>?)",
                         (started, group_id, group_id, started))

    def _group_gone(self, conn, group_id: str, trip: str | None = None) -> bool:
        """群組已被整群刪除，或已經換了一趟（刪除／結束這趟後的遲到寫入：跳過，不丟例外；§5.5、§5.7a）。
        trip：事件開始處理時這個群組的旅程記號（_job_trip）。回覆還在送時〔確定結束這趟〕清了 bot_messages、
        換了 trip_ref → 不能把「舊訊息 id → 舊 #N」寫回去（引用舊卡會改到新旅程的同號帳）。"""
        row = conn.execute("SELECT trip_ref FROM groups WHERE group_id=?", (group_id,)).fetchone()
        return row is None or (trip is not None and row["trip_ref"] != trip)

    def _job_trip(self) -> str | None:
        """這個事件開始處理時讀到的旅程記號（_run_job 載入的群組設定；不在事件裡 → None＝不比對）。
        事件還在 processing 時〔確定結束這趟〕會被 busy 擋下，所以開始時的記號＝handler 提交時的記號。"""
        conf = getattr(self.settings, "group", None)
        return getattr(conf, "trip_ref", None)

    def _roster_gate(self, group_id: str, reply: Reply) -> None:
        try:
            with self.db.read() as conn:
                commands.roster_gate(conn, self.settings, group_id, reply)
        except Exception:  # 補不了按鈕：照原本的文字回
            log.exception("名單按鈕失敗")

    def _remember_learned(self, group_id: str, message_ids: list[str], learned_id: int,
                          trip: str | None = None) -> None:
        try:
            with self.db.write() as conn:
                if self._group_gone(conn, group_id, trip):
                    return
                for mid in message_ids:
                    learn.remember_message(conn, group_id, mid, learned_id)
        except Exception:
            log.exception("記錄學到說法的回覆失敗")

    def _remember_clarify(self, group_id: str, message_ids: list[str], payload: dict,
                          trip: str | None = None) -> None:
        """問發話者的問題 → 記住訊息 id，原發話者長按回覆就能回答（§7.5）。"""
        try:
            with self.db.write() as conn:
                if self._group_gone(conn, group_id, trip):
                    return
                clarify.remember(conn, group_id, message_ids, payload)
        except Exception:  # 記不住只影響引用回答（還能整句重打）
            log.exception("記錄提問訊息失敗")

    def _remember_sent(self, group_id: str, message_id: str, seqs: list[int], trip: str | None = None) -> None:
        """第一則送出的訊息＝記帳結果（卡片或文字）→ 記住它對應的 #N，30 天前的順手清掉。"""
        now = datetime.now(UTC)
        try:
            with self.db.write() as conn:
                if self._group_gone(conn, group_id, trip):
                    return
                ledger.remember_bot_message(conn, group_id, message_id, seqs, utc_iso(now))
                ledger.purge_bot_messages(conn, utc_iso(now - timedelta(days=ledger.BOT_MESSAGE_TTL_DAYS)))
        except Exception:  # 記不住只影響引用回覆，不影響帳
            log.exception("記錄機器人訊息失敗")
