"""讀收據品項：網頁 API（/liff/api/items）、背景讀取、LLM 名額、存檔前的重驗。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import group_conf, ledger, liff
from app.extractor import ExtractorError
from app.worker import items_flow
from tests.conftest import ADMIN, GROUP, image_at, post_events, receipt, result
from tests.test_image_queue import open_q, press
from tests.items_util import book, exp, items_api, items_read, page, shares, store, tr_of
from tests.test_liff import make_app, settings, verifier  # noqa: F401


@pytest.fixture
def ready(bot, fake_extractor):
    bot.setup_roster()
    assert book(bot, fake_extractor) == 1
    return bot


@pytest.fixture
def gate(fake_extractor):
    """模型停在「讀取中」，gate.set() 才回。"""
    fake_extractor.items_gate = threading.Event()
    yield fake_extractor.items_gate
    fake_extractor.items_gate.set()


def saved(bot, seq=1) -> dict | None:
    return json.loads(exp(bot, seq)["raw_extraction"]).get("items_read")


def slots(bot) -> list[str]:
    return [r[0] for r in bot.rows("SELECT event_id FROM llm_slots")]


def hold(bot, n: int) -> None:
    """別的工作占住 n 個名額。"""
    with bot.db() as conn:
        conn.executemany("INSERT INTO llm_slots VALUES (?, 'x', '2999-01-01T00:00:00.000Z')", [(f"E{k}",) for k in range(n)])
        conn.commit()


def no_wait(monkeypatch) -> None:
    monkeypatch.setattr(items_flow, "ITEMS_WAIT_SEC", 0.05)


# ---- 讀到、對不上 ----

def test_reads_once_then_from_db(ready, client, settings, fake_extractor):
    fake_extractor.items_results = [items_read(service_charge="11.00", tax="6.60", tax_included=False, total="127.60")]
    with ready.db() as conn:                                     # 使用者把總額改成對的
        conn.execute("UPDATE expenses SET amount_minor=12760")
        conn.commit()
    before = exp(ready)
    version = ready.rows("SELECT ledger_version FROM groups")[0][0]
    audits = ready.rows("SELECT COUNT(*) FROM audit_log")[0][0]
    out = page(client, settings)
    ids = {n: ready.member_id(n) for n in ("Remus", "阿明", "小王", "阿傑")}
    assert out["items"][0] == {"i": 1, "n": "叻沙", "a": 3600} and [x["i"] for x in out["items"]] == [1, 2, 3, 4, 5]
    assert (out["seq"], out["tr"], out["currency"], out["decimals"]) == (1, ready.tr, "MYR", 2)
    assert (out["amount"], out["receiptTotal"], out["payer"]) == (12760, 12760, ids["Remus"])
    assert out["pool"] == sorted(ids.values()) and out["picks"] == {} and out["custom"] is False
    assert out["members"] == [{"id": i, "name": n} for n, i in ids.items()]
    assert out["fees"] == {"service": 1100, "tax": 660, "taxIncluded": False, "discount": None, "rounding": None}
    (call,) = fake_extractor.items_calls
    assert call["group"] == GROUP and call["timeout"] == settings.extract_timeout_sec and call["image"].name.startswith("901")
    after = exp(ready)
    assert saved(ready)["ok"] is True and json.loads(after["raw_extraction"])["receipt"]["total"] == "110.00"
    # 沒改到帳：版本記號、帳本版本、修改紀錄都不動
    assert after["updated_at"] == before["updated_at"]
    assert ready.rows("SELECT ledger_version FROM groups")[0][0] == version
    assert ready.rows("SELECT COUNT(*) FROM audit_log")[0][0] == audits
    assert page(client, settings) == out and len(fake_extractor.items_calls) == 1
    assert slots(ready) == []


def test_mismatch_is_saved_with_edit_link(ready, client, settings, fake_extractor):
    fake_extractor.items_results = [items_read(("叻沙", "36.00"), ("啤酒", "30.00"))]
    out = items_api(client, settings).json()
    assert out["state"] == "mismatch" and "&e=1&tr=" in out["editUrl"] and set(out) == {"state", "editUrl"}
    assert saved(ready)["ok"] is False and len(saved(ready)["items"]) == 2
    again = items_api(client, settings).json()                   # 連結裡有到期時間（秒），不比整串
    assert again["state"] == "mismatch" and "&e=1&tr=" in again["editUrl"]
    assert len(fake_extractor.items_calls) == 1                  # 存過就不再讀


def test_mismatch_becomes_ready_after_total_fixed(ready, client, settings, fake_extractor):
    fake_extractor.items_results = [items_read(total="120.00", service_charge="10.00")]
    assert items_api(client, settings).json()["state"] == "mismatch"
    ready.send("改 #1 金額 120")
    assert page(client, settings)["amount"] == 12000


def test_total_changed_later_still_ready(ready, client, settings, fake_extractor):
    fake_extractor.items_results = [items_read()]
    page(client, settings)
    ready.send("改 #1 金額 130")
    out = page(client, settings)
    assert (out["amount"], out["receiptTotal"]) == (13000, 11000)


def test_two_members_are_enough(ready, client, settings):
    store(ready)
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname NOT IN ('Remus', '阿明')")
        conn.commit()
    assert page(client, settings)["amount"] == 11000


def test_page_marks_custom_and_filters_pool(ready, client, settings):
    store(ready)
    ready.send("改 #1 分 阿明 60 Remus")
    out = page(client, settings)
    ming, remus = ready.member_id("阿明"), ready.member_id("Remus")
    assert out["custom"] is True and out["pool"] == sorted([ming, remus])
    assert [m["name"] for m in out["members"]] == ["Remus", "阿明", "小王", "阿傑"]     # 大家在前，其他人也能點


# ---- 權限 ----

def test_permissions(ready, client, settings, verifier, fake_extractor):
    fake_extractor.items_results = [items_read()]
    assert items_api(client, settings, token="x" * 40).status_code == 403
    expired = items_api(client, settings, token=liff.make_token(settings, GROUP, now=time.time() - 31 * 86400))
    assert expired.status_code == 403 and "逐項分按鈕已過期" in expired.json()["error"] and "改 #1" in expired.json()["error"]
    assert items_api(client, settings, token=liff.make_token(settings, "Cother")).status_code == 403
    assert items_api(client, settings, token=liff.make_token(settings, GROUP, purpose="join")).status_code == 403
    assert items_api(client, settings, id_token="bad").status_code == 401
    assert items_api(client, settings, id_token="tok-stranger").status_code == 403       # 不是成員
    verifier.users["tok-ming"] = "Uming"
    r = items_api(client, settings, id_token="tok-ming")
    assert r.status_code == 409 and "只有建立者或管理員可以修改 #1" in r.json()["error"]
    assert items_api(client, settings, seq=9).status_code == 409
    for tr in ("ffffff", None):                                                          # 別趟、沒帶
        r = items_api(client, settings, tr=tr)
        assert r.status_code == 403 and "上一趟" in r.json()["error"]
    body = {"t": liff.make_token(settings, GROUP), "idToken": "tok-remus"}
    assert client.post("/liff/api/items", json=body).status_code == 400                  # 沒帶編號
    assert client.post("/liff/api/items", json={**body, "e": "1²"}).status_code == 400
    assert client.post("/liff/api/items", json={**body, "e": "1", "tr": 5}).status_code == 400
    assert fake_extractor.items_calls == []
    with ready.db() as conn:
        group_conf.update(conn, GROUP, enabled=0)
        conn.commit()
    assert items_api(client, settings).status_code == 403                                # 群組停用
    assert fake_extractor.items_calls == []


def test_group_disabled_or_member_left_while_reading(ready, client, settings, fake_extractor, monkeypatch):
    """讀品項的那幾秒裡群組被停用、或這個人被移出成員 → 讀完也不給資料。"""
    real = client.app_state.worker.read_items
    fake_extractor.items_results = [items_read()]

    def then(change):
        async def read(group_id, seq):
            state = await real(group_id, seq)
            with ready.db() as conn:
                change(conn)
                conn.commit()
            return state
        monkeypatch.setattr(client.app_state.worker, "read_items", read)
    then(lambda conn: group_conf.update(conn, GROUP, enabled=0))
    r = items_api(client, settings)
    assert r.status_code == 403 and "過期" in r.json()["error"] and saved(ready)["ok"] is True
    with ready.db() as conn:
        group_conf.update(conn, GROUP, enabled=1)
        conn.execute("UPDATE expenses SET raw_extraction='{}'")
        conn.commit()
    fake_extractor.items_results = [items_read()]
    then(lambda conn: conn.execute("UPDATE members SET registered=0 WHERE nickname='Remus'"))
    r = items_api(client, settings)
    assert r.status_code == 403 and "還不是" in r.json()["error"]


def test_liff_off_is_404(client, settings):
    assert client.post("/liff/api/items", json={}).status_code == 404


def test_not_splittable_expenses(ready, client, settings, fake_extractor):
    ready.send("晚餐 100 全部分")
    r = items_api(client, settings, seq=2)
    assert r.status_code == 409 and "不能逐項分" in r.json()["error"]
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname<>'Remus'")
        conn.commit()
    r = items_api(client, settings)
    assert r.status_code == 409 and "不到 2 位" in r.json()["error"]
    ready.send("刪 #1")
    assert "已刪除" in items_api(client, settings).json()["error"]
    assert fake_extractor.items_calls == []


# ---- 名額 ----

def test_keeps_one_slot_for_booking(ready, client, settings, fake_extractor):
    fake_extractor.items_results = [items_read()]
    assert settings.llm_slots == 3
    hold(ready, 2)                                              # 只剩 1 個空名額
    assert items_api(client, settings).json() == {"state": "busy"}
    assert fake_extractor.items_calls == [] and saved(ready) is None and len(slots(ready)) == 2
    with ready.db() as conn:
        conn.execute("UPDATE llm_slots SET expires_at='2000-01-01T00:00:00.000Z' WHERE event_id='E1'")   # 過期的不算
        conn.commit()
    assert page(client, settings)["state"] == "ready"           # 剩 2 個空的就能讀


def test_slot_held_while_reading_and_joining_ignores_full(ready, client, settings, fake_extractor, gate, monkeypatch):
    no_wait(monkeypatch)
    fake_extractor.items_results = [items_read()]
    assert items_api(client, settings).json() == {"state": "reading"}
    (key,) = slots(ready)
    assert key == f"items:{exp(ready)['expense_id']}:901"
    until, now = ready.rows("SELECT expires_at, acquired_at FROM llm_slots")[0]
    from app.db import parse_iso
    assert (parse_iso(until) - parse_iso(now)).total_seconds() == 2 * settings.extract_timeout_sec + 30
    hold(ready, 2)                                              # 名額滿了：接上正在讀的那次，不是忙碌
    assert items_api(client, settings).json() == {"state": "reading"}
    gate.set()
    ready.drain()
    assert saved(ready)["ok"] is True and len(slots(ready)) == 2 and len(fake_extractor.items_calls) == 1


@pytest.mark.parametrize("outcome", [ExtractorError("timeout"), ExtractorError("cli"), FileNotFoundError("圖被刪了"),
                                     [ExtractorError("schema"), ExtractorError("schema")]])
def test_failure_not_saved_slot_returned_can_retry(ready, client, settings, fake_extractor, outcome):
    fails = outcome if isinstance(outcome, list) else [outcome]
    fake_extractor.items_results = [*fails, items_read()]
    assert items_api(client, settings).json() == {"state": "failed"}
    assert saved(ready) is None and slots(ready) == [] and len(fake_extractor.items_calls) == len(fails)
    assert page(client, settings)["state"] == "ready"


def test_schema_error_retried_once(ready, client, settings, fake_extractor):
    fake_extractor.items_results = [{"bad": 1}, items_read()]
    assert page(client, settings)["state"] == "ready" and len(fake_extractor.items_calls) == 2


def test_save_error_still_returns_slot(ready, client, settings, fake_extractor, monkeypatch):
    fake_extractor.items_results = [items_read()]

    def boom(*_a):
        raise RuntimeError("db")
    monkeypatch.setattr(client.app_state.worker, "_save_items", boom)
    assert items_api(client, settings).json() == {"state": "failed"} and slots(ready) == []


# ---- 同時開、關掉網頁 ----

def test_already_saved_is_not_read_again(ready, client, fake_extractor):
    store(ready)
    assert client.portal.call(client.app_state.worker.read_items, GROUP, 1) == "done" and fake_extractor.items_calls == []


def test_two_at_once_read_once(ready, client, settings, fake_extractor, gate):
    fake_extractor.items_results = [items_read()]
    with ThreadPoolExecutor(2) as pool:
        both = [pool.submit(items_api, client, settings) for _ in range(2)]
        assert fake_extractor.items_started.acquire(timeout=5)
        time.sleep(0.2)
        gate.set()
        assert [f.result().json()["state"] for f in both] == ["ready", "ready"]
    assert len(fake_extractor.items_calls) == 1


def test_reading_continues_after_page_gone(ready, client, settings, fake_extractor, gate, monkeypatch):
    """等不到先回 reading；之後沒人再問，也讀完存起來。"""
    no_wait(monkeypatch)
    fake_extractor.items_results = [items_read()]
    assert items_api(client, settings).json() == {"state": "reading"} and saved(ready) is None
    gate.set()
    ready.drain()
    assert saved(ready)["ok"] is True and slots(ready) == []
    assert client.app_state.worker._items_reading == {}


def test_shutdown_cancels_and_returns_slot(make_app, settings, fake_line, fake_extractor, monkeypatch):
    from tests.conftest import Bot
    no_wait(monkeypatch)
    app = make_app()
    with TestClient(app) as c:
        c.app_state = app.state
        bot = Bot(c, fake_line)
        bot.setup_roster()
        book(bot, fake_extractor)

        async def forever(image, timeout):
            fake_extractor.items_started.release()
            await asyncio.sleep(60)
        monkeypatch.setattr(fake_extractor, "extract_items", forever)
        assert items_api(c, settings).json() == {"state": "reading"} and len(slots(bot)) == 1
        t0 = time.monotonic()
    assert time.monotonic() - t0 < 5
    assert slots(bot) == [] and saved(bot) is None


# ---- 讀的時候帳變了：存檔交易內重驗 ----

def start_reading(client, settings, monkeypatch, fake_extractor) -> None:
    no_wait(monkeypatch)
    fake_extractor.items_results = [items_read()]
    assert items_api(client, settings).json() == {"state": "reading"}


def test_deleted_while_reading_not_saved(ready, client, settings, fake_extractor, gate, monkeypatch):
    start_reading(client, settings, monkeypatch, fake_extractor)
    ready.send("刪 #1")
    gate.set()
    ready.drain()
    assert saved(ready) is None and slots(ready) == []


def test_new_expense_with_same_id_after_trip_end_not_written(ready, client, settings, fake_extractor, gate, monkeypatch):
    """讀到一半〔結束這趟〕：帳刪掉、expense_id 與 #1 都給了新旅程的帳 → 舊收據的品項不能寫進去。"""
    from app import deletion
    from app.db import utc_iso
    start_reading(client, settings, monkeypatch, fake_extractor)
    old, old_tr = exp(ready), tr_of(client)
    with ready.db() as conn:
        deletion.end_trip(conn, settings, GROUP, utc_iso(), "2099-01-01")
        conn.execute("UPDATE members SET registered=1, active=1")
        conn.commit()
    # 同一張圖（同 message_id）也不行：只靠事件編號分得出來
    with ready.db() as conn:
        conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                     "first_received_at, state, reply_status, updated_at) "
                     "VALUES ('NEW', ?, 'x', '{}', 'x', 'x', 'completed', 'skipped', 'x')", (GROUP,))
        conn.execute("INSERT INTO images VALUES ('901', ?, 'Uuser1', '/x', 'image/jpeg', 'x', 'x', NULL, NULL)", (GROUP,))
        mid = conn.execute("SELECT member_id FROM members WHERE nickname='Remus'").fetchone()[0]
        ledger.create_expense(conn, GROUP, "NEW", "Uuser1", ledger.NewExpense(
            mid, [mid], 11000, "MYR", "2023-11-15", "image", 0, raw_extraction='{"receipt": {"total": "110.00"}}',
            image_message_id="901"))
        conn.commit()
    new = exp(ready)
    assert (new["expense_id"], new["seq_no"]) == (old["expense_id"], 1) and tr_of(client) != old_tr
    gate.set()
    ready.drain()
    assert saved(ready) is None and slots(ready) == []
    assert items_api(client, settings, tr=old_tr).status_code == 403


def test_other_image_on_same_expense_not_written(ready, client, settings, fake_extractor, gate, monkeypatch):
    start_reading(client, settings, monkeypatch, fake_extractor)
    with ready.db() as conn:
        conn.execute("UPDATE images SET message_id='902'")
        conn.commit()
    gate.set()
    ready.drain()
    assert saved(ready) is None


def test_never_overwrites_saved_items(ready, client, settings, fake_extractor, gate, monkeypatch):
    start_reading(client, settings, monkeypatch, fake_extractor)
    store(ready, read=items_read(("別的", "100.00"), ("東西", "10.00")))
    gate.set()
    ready.drain()
    assert saved(ready)["items"][0]["name"] == "別的"
    from app.extractor.items import parse_items_result
    e = exp(ready)
    target = items_flow.ItemsTarget(GROUP, 1, e["expense_id"], e["source_event_id"], "901", "/x")
    assert client.app_state.worker._save_items(target, parse_items_result(items_read())) == "done"      # 有得用，不算失敗
    assert saved(ready)["items"][0]["name"] == "別的"


# ---- 一張收據分開記成多筆：絕不能寫 items_read ----

LIST = [{"date": None, "merchant": "A店", "amount": "60.00"}, {"date": None, "merchant": "B店", "amount": "50.00"}]


@pytest.fixture
def split_receipt(bot, fake_extractor):
    bot.setup_roster()
    post_events(bot.client, [image_at("I1", "901")])
    bot.drain()
    fake_extractor.results.append(result(receipt(total=None, line_items=LIST)))
    bot.send("", quoted="901")
    press(bot, open_q(bot), "split")
    assert len(bot.rows("SELECT 1 FROM expenses")) == 2
    return bot


def image_seqs(bot) -> list[int]:
    with bot.db() as conn:
        return ledger.image_seqs(conn, GROUP, "901")


@pytest.mark.parametrize("sibling_deleted", [False, True])
def test_split_receipt_refused(split_receipt, client, settings, fake_extractor, sibling_deleted):
    bot = split_receipt
    fake_extractor.items_results = [items_read()]
    if sibling_deleted:
        bot.send("刪 #2")
    before, raws = image_seqs(bot), bot.rows("SELECT raw_extraction FROM expenses")
    assert before == ([1] if sibling_deleted else [1, 2])
    for seq in (1, 2):
        r = items_api(client, settings, seq=seq)
        assert r.status_code == 409
    worker = client.app_state.worker
    assert client.portal.call(worker.read_items, GROUP, 1) == "failed"
    assert fake_extractor.items_calls == [] and image_seqs(bot) == before
    assert bot.rows("SELECT raw_extraction FROM expenses") == raws


def test_split_receipt_blocked_inside_save_transaction(split_receipt, client):
    """就算讀取已經開始，存檔交易裡也要再擋一次：寫了就找不到兄弟帳。"""
    from app.extractor.items import parse_items_result
    bot, worker = split_receipt, client.app_state.worker
    e = exp(bot)
    target = items_flow.ItemsTarget(GROUP, 1, e["expense_id"], e["source_event_id"], "901", "/x")
    assert worker._save_items(target, parse_items_result(items_read())) == "failed"
    assert saved(bot) is None and image_seqs(bot) == [1, 2]


# ---- 用量真的寫得進資料庫 ----

def test_usage_row_written_with_real_extractor(tmp_path):
    """用量種類受 llm_usage 的 CHECK 限制，種類不對會整列寫不進去：用真的子程序與 UsageRecorder 跑一次。"""
    from tests.conftest import JPEG
    from tests.test_usage import Env, ok
    env = Env(tmp_path)
    env.cli.set("sub", ok("sub_image", items_read()))
    img = tmp_path / "a.jpg"
    img.write_bytes(JPEG)

    async def go():
        from app import usage
        usage.CURRENT_GROUP.set("Cg1")
        return await env.ex.extract_items(img, 10)
    read, (row,) = env.run(go())
    assert read.items[0] == ("叻沙", "36.00")
    assert (row["kind"], row["group_id"], row["outcome"]) == ("image", "Cg1", "ok")


def test_admin_can_open_others(ready, client, settings, verifier, fake_extractor):
    store(ready)
    ready.send("我是 管理", user=ADMIN)
    verifier.users["tok-admin"] = ADMIN
    assert items_api(client, settings, id_token="tok-admin").json()["state"] == "ready"
    assert sum(shares(ready).values()) == 11000
