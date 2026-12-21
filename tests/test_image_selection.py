"""圖片選取與防重複（SPEC §7.4、§8.1、§8.3、§15.2）。"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

from app.db import utc_iso
from app.ledger import NewExpense, create_expense

from .conftest import GROUP, JPEG, image_at, post_events, receipt, result

T0 = 1_700_000_000_000
MIN = 60_000


def upload(bot, mid, user="Uuser1", ts=T0):
    post_events(bot.client, [image_at(f"I{mid}", mid, user=user, ts=ts)])
    bot.drain()


def linked(bot):
    return {r[0]: r[1] for r in bot.rows(
        "SELECT i.message_id, e.seq_no FROM images i LEFT JOIN expenses e USING (expense_id)")}


def test_quoted_image_only(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501", ts=T0)
    upload(bot, "502", ts=T0 + MIN)
    fake_extractor.results = [result(receipt(), description="午餐")]    # 描述由讀圖模型寫（IS-04 起規則不再固定）
    out = bot.send("午餐 全部分", quoted="501", ts=T0 + 2 * MIN)
    assert out.startswith("✅ #1 午餐｜Nasi Kandar")
    assert [p.name for p in fake_extractor.calls[0]["images"]] == ["501.jpg"]
    assert linked(bot) == {"501": 1, "502": None}
    e = bot.rows("SELECT * FROM expenses")[0]
    assert (e["source"], e["amount_minor"], e["needs_review"]) == ("image", 8640, 0)


def test_quoted_already_linked_returns_original(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501")
    bot.send("全部分", quoted="501")
    out = bot.send("我跟阿明分", quoted="501")          # IS-07：＝引用那筆記帳卡；模型不能用 → 回這筆（沒 LIFF：沒有修改按鈕）
    assert out == "這張圖已記為 #1（已入帳）\n要改：長按這則訊息回覆，打「金額 350」「分 阿明 100 我 小王」"
    assert len(fake_extractor.calls) == 1
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET status='deleted'")
    assert "已刪除" in bot.send("全部分", quoted="501") and "重新傳圖" in bot.line.texts()[-1]
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 1


def test_quoted_missing_or_text_no_fallback(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501")
    assert "找不到被引用的圖片" in bot.send("全部分", quoted="m-C1")   # 引用文字
    assert "找不到被引用的圖片" in bot.send("全部分", quoted="999")
    assert fake_extractor.calls == [] and linked(bot) == {"501": None}


def test_quoted_other_users_image_sender_pays(bot):
    bot.setup_roster()
    upload(bot, "501", user="Uming")
    assert "Remus 付" in bot.send("全部分", quoted="501")


def test_quote_with_amount_override(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501")
    # 補金額由讀圖模型理解成使用者寫的實付總額（IS-04；規則不再先決定、不再放進 fixed）
    fake_extractor.results = [result(receipt(total=None, currency=None), total_override={"amount": "50", "amount_text": None})]
    out = bot.send("金額 MYR 50 全部分", quoted="501")
    assert "MYR 50.00" in out and "手動指定" in out
    assert fake_extractor.calls[0]["constraints"].amount is None
    assert fake_extractor.calls[0]["constraints"].currency == "MYR"
    e = bot.rows("SELECT amount_minor, currency, raw_extraction FROM expenses")[0]
    assert (e[0], e[1]) == (5000, "MYR") and '"override"' in e[2]


def test_image_not_receipt_missing_total_or_currency(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501")
    fake_extractor.results = [result(receipt(is_receipt=False, total=None))]
    assert "不是收據" in bot.send("全部分", quoted="501")
    fake_extractor.results = [result(receipt(total=None))]
    assert "讀不到總額" in bot.send("全部分", quoted="501")
    fake_extractor.results = [result(receipt(currency=None))]   # 圖片幣別不明：不猜 MYR
    assert "看不出幣別" in bot.send("全部分", quoted="501")
    fake_extractor.results = [result(receipt(currency="OTHER"))]   # 支援清單以外的幣別：說清楚不在支援清單
    out = bot.send("全部分", quoted="501")
    assert "不支援的幣別" in out and "不在支援清單" in out
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert linked(bot) == {"501": None}
    # 引用補幣別後可入帳
    fake_extractor.results = [result(receipt(currency=None))]
    assert "MYR 86.40" in bot.send("金額 MYR 86.40 全部分", quoted="501")


def test_low_confidence_and_arith_ok(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501")
    upload(bot, "502")
    fake_extractor.results = [result(receipt(confidence="low"))]
    assert bot.send("全部分", quoted="501").startswith("⚠ 待確認")
    fake_extractor.results = [result(receipt(total="86.40", subtotal="73.85", service_charge="7.39",
                                             tax="5.17", rounding="-0.01", tax_included=True))]
    out = bot.send("全部分", quoted="502")   # 主算法不符但 flip_tax 相符 → 不標待確認
    assert out.startswith("✅ #2")
    assert '"arith_alt": "flip_tax"' in bot.rows("SELECT raw_extraction FROM expenses WHERE seq_no=2")[0][0]


def test_receipt_date_used_and_anomaly_flagged(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501")
    upload(bot, "502")
    fake_extractor.results = [result(receipt(date="2023-11-13"))]
    bot.send("全部分", quoted="501")
    fake_extractor.results = [result(receipt(date="2018-03-23"))]
    out = bot.send("全部分", quoted="502")
    assert out.startswith("⚠ 待確認") and "看起來不對" in out
    days = [r[0] for r in bot.rows("SELECT occurred_on FROM expenses ORDER BY seq_no")]
    assert days == ["2023-11-13", "2023-11-15"]


def test_lookback_picks_latest_in_window(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "old", ts=T0 - 11 * MIN)          # 超出 10 分鐘
    upload(bot, "a", ts=T0 - 5 * MIN)
    upload(bot, "b", ts=T0 - 1 * MIN)
    upload(bot, "other", user="Uming", ts=T0)     # 別人的
    upload(bot, "later", ts=T0 + MIN)             # 指令之後才傳
    assert bot.send("我跟阿明分", ts=T0).startswith("✅ #1")
    assert linked(bot)["b"] == 1
    assert bot.send("我跟阿明分", ts=T0).startswith("✅ #2")
    assert linked(bot)["a"] == 2
    assert "找不到你 10 分鐘內未記帳的圖片" in bot.send("我跟阿明分", ts=T0)
    assert linked(bot)["old"] is None and linked(bot)["other"] is None


def test_no_text_does_not_grab_image(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "a")
    assert "記帳機器人用法" in bot.send("")
    assert fake_extractor.calls == []


def test_record_recent_n_exact(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "a", ts=T0 - 3 * MIN)
    upload(bot, "b", ts=T0 - 2 * MIN)
    upload(bot, "c", ts=T0 - 1 * MIN)
    assert "有 3 張未記帳圖片" in bot.send("記最近 2 張 全部分", ts=T0)
    # 記最近 N 張＋總額：不在讀圖前擋，交給模型；模型讀成實付總額 → 選一張的卡、不記帳（IS-08）
    fake_extractor.results = [result(receipt(idx=0), receipt(idx=1), receipt(idx=2),
                                     total_override={"amount": "50", "amount_text": None})]
    assert "這句要記哪一張" in bot.send("記最近 3 張 金額 50 全部分", ts=T0)
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert "一次最多記 3 張" in bot.send("記最近 4 張 全部分", ts=T0)
    fake_extractor.results = [result(receipt(idx=0, total="10.00"), receipt(idx=1, total=None),
                                     receipt(idx=2, total="30.00"))]
    out = bot.send("記最近 3 張 全部分", ts=T0)
    assert "#1" in out and "#2" in out and "第 2 張：讀不到總額" in out
    assert [p.name for p in fake_extractor.calls[-1]["images"]] == ["a.jpg", "b.jpg", "c.jpg"]
    rows = bot.rows("SELECT seq_no, amount_minor, source_item_index FROM expenses ORDER BY seq_no")
    assert [tuple(r) for r in rows] == [(1, 1000, 0), (2, 3000, 2)]
    assert linked(bot) == {"a": 1, "b": None, "c": 2}


def test_concurrent_same_image_one_wins(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "501")
    db = bot.client.app_state.db

    def race(images):
        # 抽取期間，另一個命令先把同一張圖記帳提交
        with db.write() as conn:
            create_expense(conn, GROUP, "C1", "Uming", NewExpense(
                payer_member_id=2, participant_ids=[1, 2], amount_minor=100, currency="MYR",
                occurred_on="2023-11-15", source="image", source_item_index=5,
                image_message_id="501"))
        return result(receipt())

    fake_extractor.results = [race]
    out = bot.send("全部分", quoted="501")
    assert out == "沒有新增帳目\n\n這張圖已記為 #1（已入帳）\n要改金額：回覆我那則記帳訊息打 @我 金額 350；不要這筆：按那則訊息的刪除"
    assert bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 1


def test_quoted_image_still_downloading_waits(bot, fake_extractor):
    bot.setup_roster()
    path = bot.client.app_state.settings.images_dir / "777.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    now = utc_iso()
    with bot.db() as conn:  # 模擬下載中的圖片事件
        conn.execute(
            "INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
            "first_received_at, deadline_at, state, updated_at) VALUES "
            "('IMG', ?, 'message.image', ?, ?, ?, ?, 'processing', ?)",
            (GROUP, '{"message": {"id": "777"}, "source": {"userId": "Uuser1"}}', now, now,
             utc_iso(datetime.now(UTC) + timedelta(seconds=40)), now))

    def finish_download():
        time.sleep(0.4)
        path.write_bytes(JPEG)
        with bot.db() as conn:
            conn.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, "
                         "event_at, received_at) VALUES ('777', ?, 'Uuser1', ?, 'image/jpeg', ?, ?)",
                         (GROUP, str(path), now, now))
            conn.execute("UPDATE event_jobs SET state='completed' WHERE webhook_event_id='IMG'")

    t = threading.Thread(target=finish_download)
    t.start()
    out = bot.send("全部分", quoted="777")
    t.join()
    assert out.startswith("✅ #1") and linked(bot)["777"] == 1


def test_unlinked_cleanup(bot, fake_extractor):
    bot.setup_roster()
    upload(bot, "keep")
    upload(bot, "used")
    upload(bot, "busy")
    bot.send("全部分", quoted="used")
    worker = bot.client.app_state.worker
    worker._images_in_use.add("busy")
    images_dir = bot.client.app_state.settings.images_dir
    assert worker.cleanup_unlinked_images() == 0          # 未過期不刪
    later = datetime.now(UTC) + timedelta(minutes=31)
    assert worker.cleanup_unlinked_images(now=later) == 1
    assert not (images_dir / "keep.jpg").exists()
    assert (images_dir / "used.jpg").exists() and (images_dir / "busy.jpg").exists()
    purged = {r[0] for r in bot.rows("SELECT message_id FROM images WHERE purged_at IS NOT NULL")}
    assert purged == {"keep"}
    assert "已過暫存時間" in bot.send("全部分", quoted="keep")


def test_quoted_receipt_month_not_override(bot, fake_extractor):
    """引用收據＋「12月租金 大家分」：12 是月份不是金額 → 不覆蓋收據讀到的總額。"""
    bot.setup_roster()
    upload(bot, "501")
    assert bot.send("12月租金 大家分", quoted="501").startswith("✅ #1")
    assert fake_extractor.calls[0]["constraints"].amount is None
    assert bot.rows("SELECT amount_minor FROM expenses")[0][0] == 8640


def test_lookback_download_failed_falls_back_to_model(bot, fake_extractor):
    """「買了3瓶水 大家分」時剛好有圖在下載、之後下載失敗 → 跟沒有圖一樣交給模型當文字記帳（問金額），
    不因下載時機不同而回「找不到圖片」。"""
    from app import intent as intent_mod
    from .conftest import intent
    bot.setup_roster()
    at = utc_iso(datetime.fromtimestamp((T0 - MIN) / 1000, UTC))
    now = utc_iso()
    with bot.db() as conn:  # 模擬下載中的圖片事件
        conn.execute(
            "INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
            "first_received_at, deadline_at, state, updated_at) VALUES "
            "('IMG', ?, 'message.image', ?, ?, ?, ?, 'processing', ?)",
            (GROUP, '{"message": {"id": "777"}, "source": {"userId": "Uuser1"}}', at, now,
             utc_iso(datetime.now(UTC) + timedelta(seconds=40)), now))

    def fail_download():
        time.sleep(0.4)
        with bot.db() as conn:
            conn.execute("UPDATE event_jobs SET state='failed' WHERE webhook_event_id='IMG'")

    fake_extractor.text_results = [intent(participants=["m1", "m2", "m3", "m4"], description="水")]
    t = threading.Thread(target=fail_download)
    t.start()
    out = bot.send("買了3瓶水 大家分", ts=T0)
    t.join()
    assert intent_mod.ASK_AMOUNT in out and "未記帳的圖片" not in out
    assert len(fake_extractor.text_calls) == 1 and fake_extractor.calls == []
