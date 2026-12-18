#!/usr/bin/env python3
"""網頁帳本（M5）本機預覽：用假資料 DB 起 FastAPI，瀏覽器直接看畫面（不用 LINE、不用 LIFF）。

    .venv/bin/python scripts/ledger_preview.py              # http://127.0.0.1:8791/liff/ledger?t=…
    .venv/bin/python scripts/ledger_preview.py --port 8800
    .venv/bin/python scripts/ledger_preview.py --viewer Ustranger   # 看「非成員」被擋的畫面
    .venv/bin/python scripts/ledger_preview.py --expired            # 保存期限已過（收據顯示已過期）
    .venv/bin/python scripts/ledger_preview.py --viewer Upreview-admin   # 擁有者後台／邀請頁（印出的第二、三個網址）

- 只綁 127.0.0.1；資料放在暫存資料夾，結束就刪，不碰 data/ledger.db、不讀 .env、不連 LINE。
- 跳過 LIFF：create_app(ledger_dev=True) 讓頁面不載入 LIFF SDK、送假 ID token「dev」；
  後端照樣驗證（這裡注入只認「dev」的假驗證器，對應到 --viewer 的 userId）。正式啟動不會有這個旗標。
- 瀏覽器開 Chrome 開發者工具的手機模式看手機版。
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import tempfile
import zlib
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import ledger, liff  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import Database, utc_iso  # noqa: E402
from app.ledger import NewExpense  # noqa: E402

GROUP = "Cpreview-group"
ADMIN = "Upreview-admin"
PEOPLE = [("Uremus", "Remus", ["R"]), ("Umark", "帥哥馬克", ["M", "馬克"]), ("Uming", "阿明", []),
          ("Uwang", "小王", [])]
FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "receipts" / "phone" / "107_mild_blur.jpg"


class DevVerifier:
    """只認假 ID token「dev」→ 指定的 userId。"""

    def __init__(self, user_id: str):
        self.user_id = user_id

    async def __call__(self, id_token: str) -> str:
        if id_token != "dev":
            raise liff.VerifyError("dev only")
        return self.user_id


def _png() -> bytes:
    """沒有測試收據圖時的替代：一張 240×320 灰色 PNG。"""
    w, h = 240, 320
    raw = b"".join(b"\x00" + bytes([200, 200, 200]) * w for _ in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def seed(db: Database, settings: Settings) -> None:
    """四人、MYR／TWD、平分／指定金額／待確認／還款／改過／收據（還在、已刪）。"""
    n = [0]

    def ev(conn) -> str:
        n[0] += 1
        eid = f"preview-{n[0]}"
        now = utc_iso()
        conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                     "first_received_at, state, updated_at) VALUES (?,?,?,?,?,?,'completed',?)",
                     (eid, GROUP, "message", "{}", now, now, now))
        return eid

    def image(conn, message_id: str, purged: bool = False) -> str:
        settings.images_dir.mkdir(parents=True, exist_ok=True)
        if FIXTURE.is_file():
            path, mime, body = settings.images_dir / f"{message_id}.jpg", "image/jpeg", FIXTURE.read_bytes()
        else:
            path, mime, body = settings.images_dir / f"{message_id}.png", "image/png", _png()
        if not purged:
            path.write_bytes(body)
        now = utc_iso()
        conn.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, event_at, "
                     "received_at) VALUES (?,?,?,?,?,?,?)", (message_id, GROUP, PEOPLE[0][0], str(path), mime, now, now))
        return message_id

    with db.write() as conn:
        ids = {}
        for uid, nick, aliases in PEOPLE:
            mid = conn.execute("INSERT INTO members (group_id, line_user_id, display_name, nickname, nickname_norm, "
                               "aliases, registered, active) VALUES (?,?,?,?,?,?,1,1)",
                               (GROUP, uid, nick, nick, nick.lower(), json.dumps(aliases))).lastrowid
            ids[nick] = mid
        conn.execute("UPDATE groups SET roster_ready=1 WHERE group_id=?", (GROUP,))
        R, M, A, W = ids["Remus"], ids["帥哥馬克"], ids["阿明"], ids["小王"]
        everyone = [R, M, A, W]

        def add(payer, amount, cur, day, desc, who=everyone, split=None, review=False, img=None, kind="expense",
                cat=None, by=PEOPLE[0][0]):
            item = NewExpense(payer_member_id=payer, participant_ids=who, amount_minor=amount, currency=cur,
                              occurred_on=day, source="image" if img else "text", source_item_index=0,
                              description=desc, needs_review=review, image_message_id=img, kind=kind, split=split,
                              category=cat)
            return ledger.create_expense(conn, GROUP, ev(conn), by, item, max_split=8)

        add(R, 8640, "MYR", "2027-01-09", "午餐 Nasi Kandar", img=image(conn, "m-receipt-1"), cat="food")
        add(M, 3550, "MYR", "2027-01-09", "Grab 去飯店", [R, M], cat="transport", by="Umark")
        add(A, 120000, "MYR", "2027-01-10", "飯店兩晚", cat="lodging", by="Uming")
        add(R, 800000, "TWD", "2027-01-10", "晚餐一共8000",
            split=ledger.make_split([(200000, [A, W])], everyone), cat="food")
        add(W, 4500, "MYR", "2027-01-11", "門票", [R, A, W], cat="ticket", img=image(conn, "m-receipt-2", purged=True),
            by="Uwang")
        conn.execute("UPDATE images SET purged_at=? WHERE message_id='m-receipt-2'", (utc_iso(),))
        add(M, 2890, "MYR", "2027-01-11", "伴手禮", cat="shopping", review=True, by="Umark")
        seq = add(R, 1500, "MYR", "2027-01-12", "咖啡", [R, M], by="Uremus")
        row = ledger.expense_by_seq(conn, GROUP, seq)
        ledger.update_expense(conn, GROUP, ev(conn), "Uremus", row, {"amount_minor": 1800, "description": "Kopi 咖啡"},
                              max_split=8)
        row = ledger.expense_by_seq(conn, GROUP, seq)
        ledger.update_expense(conn, GROUP, ev(conn), ADMIN, row, {}, participant_ids=[R, M, A], max_split=8)
        seq = add(A, 6000, "MYR", "2027-01-12", "<b>不是 HTML</b> 宵夜", by="Uming")
        row = ledger.expense_by_seq(conn, GROUP, seq)
        ledger.delete_expense(conn, GROUP, ev(conn), "Uming", row)         # 已刪：不會出現在網頁
        seq = add(W, 2000, "MYR", "2027-01-12", "榴槤", review=True, by="Uwang")
        ledger.confirm_expense(conn, GROUP, ev(conn), ADMIN, ledger.expense_by_seq(conn, GROUP, seq))
        add(W, 30000, "MYR", "2027-01-13", None, [R], kind="repayment", by="Uwang")
        ledger.set_fx(conn, GROUP, ev(conn), ADMIN, Decimal("7.05"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--viewer", default=PEOPLE[0][0], help="假登入的 LINE userId（預設 Remus；Ustranger＝非成員）")
    ap.add_argument("--expired", action="store_true", help="保存期限設成昨天（收據顯示已過期）")
    a = ap.parse_args()

    import uvicorn

    from app.main import create_app
    tmp = tempfile.TemporaryDirectory(prefix="ledger-preview-")
    retention = date(2000, 1, 1) if a.expired else date(2099, 1, 1)
    settings = Settings(line_channel_secret="preview-secret", line_channel_access_token="preview-token",
                        allowed_group_ids=frozenset({GROUP}), data_dir=Path(tmp.name) / "data",
                        admin_user_ids=frozenset({ADMIN}), liff_ledger_id="preview-ledger",
                        line_login_channel_id="preview", image_retention_until=retention,
                        expected_member_count=4, tz_display="Asia/Kuala_Lumpur")
    app = create_app(settings, start_worker=False, liff_verifier=DevVerifier(a.viewer), ledger_dev=True)
    seed(Database(settings.db_path), settings)
    token = liff.make_token(settings, GROUP, purpose="ledger")
    from app import hosts
    with Database(settings.db_path).write() as conn:       # 後台預覽用：一筆待核准申請、一條邀請
        conn.execute("INSERT INTO host_requests (line_user_id, display_name, group_id, group_name, created_at) "
                     "VALUES ('Upreview-friend', '小美', 'Cpreview-family', '家族旅遊群', ?)", (utc_iso(),))
        invite, _ = hosts.create_invite(conn, settings, ADMIN, "給小美")
    invite_q = invite["url"].split("?", 1)[1]
    print(f"\n  擁有者後台：http://127.0.0.1:{a.port}/liff/ledger/admin（--viewer {ADMIN} 才打得開）"
          f"\n  邀請頁：http://127.0.0.1:{a.port}/liff/ledger/invite?{invite_q}（用掉就要重開預覽）", flush=True)
    print(f"\n  網頁帳本預覽：http://127.0.0.1:{a.port}/liff/ledger?t={token}\n"
          f"  （{datetime.now(UTC):%H:%M} 起；Ctrl-C 結束，暫存資料會刪掉）\n", flush=True)
    try:
        uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")   # 只綁本機
    finally:
        tmp.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
