"""逐項分帳：網頁打開時在背景讀收據品項，讀完存進那筆帳的 raw_extraction（items_read）。

跟讀圖記帳不同，這裡沒有 LINE 事件：自己占 LLM 名額（記帳優先，只剩 1 個空名額時不讀），網頁關掉也讀完存起來。
同一筆同時只讀一次；第二個人打開網頁就接上正在讀的那一次。
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .. import ledger, usage
from ..db import utc_iso
from ..extractor import ExtractorError, prefer
from ..extractor import items as receipt_items

log = logging.getLogger(__package__)       # 與其他 worker 檔同名（app.worker）

# 一次網頁請求最多等幾秒：關機時 uvicorn 先等進行中的請求，launchd 約 20 秒就強制結束，等太久會來不及收尾
ITEMS_WAIT_SEC = 15
# 名額到期＝讀兩次（schema 不合重試一次）的上限再加這個：claude --help 檢查最多 20 秒、砍程序 4 秒
ITEMS_SLOT_EXTRA_SEC = 30

DONE, READING, BUSY, FAILED = "done", "reading", "busy", "failed"


@dataclass(frozen=True)
class ItemsTarget:
    group_id: str
    seq: int
    expense_id: int
    event_id: str
    message_id: str
    path: str

    @property
    def key(self) -> str:
        """expense_id 在〔結束這趟〕刪帳後會被新帳重用，要連圖片編號一起認。"""
        return f"items:{self.expense_id}:{self.message_id}"


class ItemsFlowMixin:
    async def read_items(self, group_id: str, seq: int) -> str:
        """讀這筆收據的品項，最多等 ITEMS_WAIT_SEC 秒。DONE＝已存好（或早就讀過；對不對得上看存的資料）；
        READING＝還在讀，再問一次會接上；BUSY＝名額不夠；FAILED＝讀不到或這筆不能逐項分。權限由呼叫端先查。"""
        target = await asyncio.to_thread(self._items_target, group_id, seq)
        if isinstance(target, str):
            return target
        # 先看是不是正在讀，才去搶名額（在 task 裡搶）：不能被自己占的名額擋成忙碌
        task = self._items_reading.get(target.key)
        if task is None:
            task = self._items_reading[target.key] = self._spawn(self._run_items(target))
            task.add_done_callback(lambda _: self._items_reading.pop(target.key, None))
        done, _ = await asyncio.wait({task}, timeout=ITEMS_WAIT_SEC)     # 不能用 wait_for：逾時會取消讀取
        if not done:
            return READING
        return FAILED if task.cancelled() else task.result()

    def _items_target(self, group_id: str, seq: int) -> ItemsTarget | str:
        with self.db.snapshot() as conn:
            exp = ledger.expense_by_seq(conn, group_id, seq)
            image = ledger.items_source(conn, group_id, exp) if exp is not None else None
        if image is None or self.extractor is None:
            return FAILED
        if receipt_items.raw_dict(exp["raw_extraction"]).get("items_read"):
            return DONE
        return ItemsTarget(group_id, seq, exp["expense_id"], exp["source_event_id"], image["message_id"],
                           image["path"])

    async def _run_items(self, target: ItemsTarget) -> str:
        usage.CURRENT_GROUP.set(target.group_id)       # 這個 task 自己的 context，不用還原
        try:
            prefer.CURRENT.set(await self._read_prefer())      # 不經過 _run_job，自己讀；重試也用同一個
            if not await asyncio.to_thread(self._reserve_items_slot, target.key):
                return BUSY
            read = await self._extract_items(target)
            return await asyncio.to_thread(self._save_items, target, read)
        except ExtractorError as exc:
            log.warning("收據品項讀取失敗 #%s code=%s", target.seq, exc.code)
            return FAILED
        except Exception:                              # 例：讀之前圖剛好被〔結束這趟〕刪掉
            log.exception("收據品項讀取失敗 #%s", target.seq)
            return FAILED
        finally:
            await asyncio.to_thread(self._release_slot, target.key)

    async def _extract_items(self, target: ItemsTarget) -> receipt_items.ItemsReceipt:
        async def once() -> receipt_items.ItemsReceipt:
            return await self.extractor.extract_items(Path(target.path), timeout=self.settings.extract_timeout_sec)
        try:
            return await once()
        except ExtractorError as exc:
            if exc.code != "schema":
                raise
            log.info("收據品項格式不合，重試一次 #%s", target.seq)
            return await once()

    def _reserve_items_slot(self, key: str) -> bool:
        """同一短交易：空名額至少 2 個才占一個（留一個給記帳）。沒有 event_jobs 的列，不能用 _reserve_slot。"""
        now = datetime.now(UTC)
        expires = now + timedelta(seconds=2 * self.settings.extract_timeout_sec + ITEMS_SLOT_EXTRA_SEC)
        with self.db.write() as conn:
            conn.execute("DELETE FROM llm_slots WHERE expires_at<=?", (utc_iso(now),))
            held = conn.execute("SELECT COUNT(*) FROM llm_slots").fetchone()[0]
            if self.settings.llm_slots - held < 2:
                return False
            conn.execute("INSERT OR REPLACE INTO llm_slots (event_id, acquired_at, expires_at) VALUES (?,?,?)",
                         (key, utc_iso(now), utc_iso(expires)))
            return True

    def _save_items(self, target: ItemsTarget, read: receipt_items.ItemsReceipt) -> str:
        """讀完存檔。讀的這幾秒帳可能被刪、結束這趟後同編號換成新帳 → 同一個交易裡重驗還是同一筆、收據條件仍成立。
        對不上（ok=false）也存；存過就不再覆寫，品項編號才固定。沒改到帳：不動 updated_at、版本、audit。"""
        with self.db.write() as conn:
            exp = ledger.expense_by_seq(conn, target.group_id, target.seq)
            if exp is None or (exp["expense_id"], exp["source_event_id"]) != (target.expense_id, target.event_id):
                return FAILED
            image = ledger.items_source(conn, target.group_id, exp)
            if image is None or image["message_id"] != target.message_id:
                return FAILED
            raw = receipt_items.raw_dict(exp["raw_extraction"])
            if raw.get("items_read"):
                return DONE
            ok = receipt_items.check_read(raw, read, exp["amount_minor"], exp["currency"])
            raw["items_read"] = {**read.as_dict(), "ok": ok}
            conn.execute("UPDATE expenses SET raw_extraction=? WHERE expense_id=? AND group_id=?",
                         (json.dumps(raw, ensure_ascii=False), target.expense_id, target.group_id))
        log.info("收據品項已存 #%s 列數=%d 對得上=%s", target.seq, len(read.items), ok)
        return DONE
