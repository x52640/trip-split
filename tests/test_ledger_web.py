"""M5 網頁帳本：權限、快照內容（跟 LINE 結算同一套數字）、推演表驗算、修改紀錄句子、收據短效網址、
不外洩欄位、no-store、唯讀、入口指令與卡片按鈕、前端篩選（node）。"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from datetime import date
from pathlib import Path

import httpx
import pytest

from app import commands, currency, flex, ledger, ledger_web, liff
from app import settle as st
from app.db import utc_iso
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import create_app
from tests.conftest import ADMIN, GROUP, JPEG, intent

LEDGER_ID = "2001234567-Ledger01"
CHANNEL = "1234567890"
JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "ledger.js"
USER_IDS = ("Uuser1", "Uming", "Uwang", "Ujie", ADMIN)


class FakeVerifier:
    def __init__(self):
        self.users = {"tok-remus": "Uuser1", "tok-ming": "Uming", "tok-stranger": "Ustranger"}

    async def __call__(self, id_token: str) -> str:
        if id_token not in self.users:
            raise liff.VerifyError("bad")
        return self.users[id_token]


@pytest.fixture
def settings(settings, request):
    if "ledger_off" in request.node.name:
        return settings
    return dataclasses.replace(settings, liff_ledger_id=LEDGER_ID, line_login_channel_id=CHANNEL)


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=FakeVerifier())
    return _make


def token(settings, group=GROUP, **kw):
    return liff.make_token(settings, group, purpose="ledger", **kw)


def api(client, settings, id_token="tok-remus", t=None):
    return client.post("/liff/api/ledger", json={"t": t or token(settings), "idToken": id_token})


def add_image_expense(bot, settings, message_id="img-1", purged=False, seq_desc="收據午餐"):
    """直接在 DB 建一筆讀圖的帳（含 images 列與檔案）。"""
    settings.images_dir.mkdir(parents=True, exist_ok=True)
    path = settings.images_dir / f"{message_id}.jpg"
    path.write_bytes(JPEG)
    with bot.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = utc_iso()
        eid = f"ev-{message_id}"
        conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                     "first_received_at, state, updated_at) VALUES (?,?,?,?,?,?,'completed',?)",
                     (eid, GROUP, "message", "{}", now, now, now))
        conn.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, event_at, "
                     "received_at) VALUES (?,?,?,?,?,?,?)", (message_id, GROUP, "Uuser1", str(path), "image/jpeg",
                                                            now, now))
        ids = [r["member_id"] for r in ledger.active_roster(conn, GROUP)]
        seq = ledger.create_expense(conn, GROUP, eid, "Uuser1", ledger.NewExpense(
            payer_member_id=ids[0], participant_ids=ids, amount_minor=8640, currency="MYR",
            occurred_on="2023-11-15", source="image", source_item_index=0, description=seq_desc,
            raw_extraction='{"secret_raw": 1}', image_message_id=message_id))
        if purged:
            conn.execute("UPDATE images SET purged_at=? WHERE message_id=?", (now, message_id))
            path.unlink()
        conn.execute("COMMIT")
    return seq


@pytest.fixture
def booked(bot, settings, fake_extractor):
    """四人、平分／部分分／待確認／改過／還款／收據。"""
    bot.setup_roster()
    bot.send("晚餐 1200 全部分")                              # #1
    bot.send("計程車 300 阿明付 我跟阿明分")                    # #2
    bot.send("改 #1 金額 1500")
    bot.send("還款 小王 給 Remus 100")                        # #3
    add_image_expense(bot, settings)                           # #4 收據還在
    add_image_expense(bot, settings, "img-2")                  # #5 待確認
    add_image_expense(bot, settings, "img-3", purged=True)     # #6 收據已刪
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET needs_review=1 WHERE seq_no=5")
    return bot


# ---- 權限 ----

def test_member_gets_snapshot_with_no_store(booked, client, settings):
    r = api(client, settings)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
    body = r.json()
    assert body["schema_version"] == 1 and [m["name"] for m in body["members"]] == ["Remus", "阿明", "小王", "阿傑"]
    assert body["me"] == body["members"][0]["id"]


def test_non_member_rejected(booked, client, settings):
    r = api(client, settings, "tok-stranger")
    assert r.status_code == 403 and "我是" in r.json()["error"] and "expenses" not in r.text


def test_inactive_member_rejected(booked, client, settings):
    assert api(client, settings, "tok-ming").status_code == 200
    booked.send("成員停用 阿明", user=ADMIN)
    assert api(client, settings, "tok-ming").status_code == 403


def test_bad_or_expired_id_token_401(booked, client, settings):
    assert api(client, settings, "tok-forged").status_code == 401


def test_link_token_tampering_rejected(booked, client, settings):
    good = token(settings)
    # 改群組參數：把 payload 的群組換掉、簽章沿用
    import base64
    raw = base64.urlsafe_b64decode(good + "=" * (-len(good) % 4))
    _, exp, sig = raw.split(b"|", 2)
    other = base64.urlsafe_b64encode(b"Cother-group|" + exp + b"|" + sig).decode().rstrip("=")
    assert api(client, settings, t=other).status_code == 403
    assert api(client, settings, t=good[:-2] + ("AA" if good[-2:] != "AA" else "BB")).status_code == 403
    assert api(client, settings, t=token(settings, now=0)).status_code == 403                  # 過期
    assert api(client, settings, t=liff.make_token(settings, GROUP)).status_code == 403        # 表單連結不能開帳本
    assert api(client, settings, t=token(settings, "Cnot-enabled")).status_code == 403         # 簽章對但群組沒啟用
    with booked.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=0")
    r = api(client, settings)                          # 停用中：只給〔⬇️ 下載報告〕（settlement-report Q15），不回帳
    assert r.status_code == 200 and r.json()["reportOnly"] is True
    assert "expenses" not in r.json() and "members" not in r.json() and "Nasi" not in r.text
    assert api(client, settings, id_token="tok-stranger").status_code == 403         # 非成員照樣擋
    with booked.db() as conn:
        conn.execute("UPDATE group_settings SET delete_requested_at='2026-12-18T00:00:00.000Z'")
    assert api(client, settings).status_code == 403   # 刪除中


def test_bad_bodies(client, settings):
    assert client.post("/liff/api/ledger", content=b"nope").status_code == 400
    assert client.post("/liff/api/ledger", json={"t": 1, "idToken": "x"}).status_code == 400
    assert client.post("/liff/api/ledger", content=b"x" * 5000,
                       headers={"Content-Type": "application/json"}).status_code == 413
    assert client.get("/liff/api/ledger").status_code == 404


def test_ledger_off_everything_404(client):
    for path in ("/liff/ledger", "/liff/ledger.js", "/liff/receipt/abc.def"):
        assert client.get(path).status_code == 404
    assert client.post("/liff/api/ledger", json={"t": "x", "idToken": "y"}).status_code == 404


def test_page_served(client):
    r = client.get("/liff/ledger")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert f'data-liff-id="{LEDGER_ID}"' in r.text and "sdk.js" in r.text and 'data-dev=""' in r.text
    js = client.get("/liff/ledger.js")
    assert js.status_code == 200 and "filterExpenses" in js.text
    assert "localStorage." not in js.text and "indexedDB." not in js.text and "setInterval" not in js.text
    assert "innerHTML" not in js.text.replace("不用 innerHTML", "")


# ---- 快照內容 ----

def test_snapshot_matches_line_settle(booked, client, settings):
    body = api(client, settings).json()
    with booked.db() as conn:
        derivs, pending = st.derive(ledger.settle_expenses(conn, GROUP))
    assert body["settlements"] == json.loads(json.dumps([ledger_web._derivation_json(d, {}) for d in derivs]))
    assert body["pending"]["count"] == pending == 1
    names = {m["id"]: m["name"] for m in body["members"]}
    text = booked.send("結算")                                # 同一份 DB 的 LINE 結算
    for d in body["settlements"]:
        for t in d["transfers"]:
            assert f"👉 {names[t['from']]} → {names[t['to']]} {currency.format_amount('TWD', t['amount'])}" in text


def test_matrix_check_is_zero_and_rows_match(booked, client, settings):
    body = api(client, settings).json()
    by_seq = {e["seq"]: e for e in body["expenses"]}
    for d in body["settlements"]:
        assert d["check"] == 0 == sum(p["net"] for p in d["people"])
        assert sum(p["owed"] for p in d["people"]) == sum(r["amount"] for r in d["rows"] if r["kind"] == "expense")
        for r in d["rows"]:
            assert sum(v for _, v in r["shares"]) == r["amount"]
            assert not by_seq[r["seq"]]["pending"]                 # 待確認不進推演
    assert 5 not in {r["seq"] for d in body["settlements"] for r in d["rows"]}


def test_expenses_fields_and_receipts(booked, client, settings):
    body = api(client, settings).json()
    e = {x["seq"]: x for x in body["expenses"]}
    assert e[1]["amount"] == 150000 and e[1]["receipt"] == "none" and e[1]["receipt_urls"] == []
    assert e[3]["kind"] == "repayment" and e[3]["category"] == "repayment"
    assert e[4]["receipt"] == "available" and len(e[4]["receipt_urls"]) == 1
    assert e[5]["pending"] is True
    assert e[6]["receipt"] == "purged" and e[6]["receipt_urls"] == []
    sp = {s["currency"]: s for s in body["spending"]}
    # 總支出：已確認、不含還款、不含待確認
    assert sp["MYR"]["total"] == 150000 + 30000 + 8640 + 8640
    assert sum(v for _, v in sp["MYR"]["daily"]) == sp["MYR"]["total"]


def test_snapshot_leaks_nothing(booked, client, settings):
    text = api(client, settings).text
    for bad in (*USER_IDS, "raw_extraction", "secret_raw", "img-1", "img-2", str(settings.images_dir), ".jpg",
                "line_user_id", "replyToken", "rt-", "ev-img", "payload", "path"):
        assert bad not in text, bad


def test_api_is_read_only(booked, client, settings):
    q = ("SELECT (SELECT ledger_version FROM groups), (SELECT COUNT(*) FROM audit_log), "
         "(SELECT COUNT(*) FROM event_jobs), (SELECT MAX(updated_at) FROM expenses)")
    before = tuple(booked.rows(q)[0])
    for _ in range(2):
        api(client, settings)
    url = api(client, settings).json()["expenses"][3]["receipt_urls"][0]
    client.get(url)
    assert tuple(booked.rows(q)[0]) == before


def test_history_sentences_in_snapshot(booked, client, settings):
    e = {x["seq"]: x for x in api(client, settings).json()["expenses"]}
    texts = [h["text"] for h in e[1]["history"]]
    assert texts[0] == "Remus 記了這筆帳（MYR 1,200.00，Remus 付）"
    assert texts[1] == "Remus 把金額從 MYR 1,200.00 改成 MYR 1,500.00"
    assert len(e[1]["history"][0]["at"]) == 16                   # 當地時間 YYYY-MM-DD HH:MM
    assert e[3]["history"][0]["text"] == "Remus 記了還款：小王 還 Remus MYR 100.00"


def test_audit_sentence_variants():
    names = {1: "Remus", 2: "阿明", 3: "小王"}.get
    before = {"amount_minor": 1000, "currency": "MYR", "payer_member_id": 1, "description": "晚餐",
              "occurred_on": "2027-01-09", "shares": [[1, 500], [2, 500]], "needs_review": 1}
    after = {**before, "payer_member_id": 2, "description": "宵夜", "occurred_on": "2027-01-10",
             "shares": [[1, 334], [2, 333], [3, 333]]}
    s = ledger_web.audit_sentence("update", before, after, "管理員", names)
    assert s == ("管理員 把付款人從 Remus 改成 阿明、說明從「晚餐」改成「宵夜」、日期從 2027-01-09 改成 2027-01-10、"
                 "分攤的人從 Remus、阿明 改成 Remus、阿明、小王")
    split = {**before, "shares": [[1, 300], [2, 700]], "split": {"portions": [{"amount": 700, "members": [2]}],
                                                                 "rest": [1]}}
    assert "分法改成指定金額（Remus 3.00、阿明 7.00）" in ledger_web.audit_sentence("update", before, split, "R", names)
    assert "分法改回平分" in ledger_web.audit_sentence("update", split, before, "R", names)
    assert ledger_web.audit_sentence("confirm", None, None, "阿明", names) == "阿明 確認了這筆帳"
    assert ledger_web.audit_sentence("delete", before, before, "阿明", names) == "阿明 刪除了這筆帳"
    assert ledger_web.audit_sentence("update", before, before, "阿明", names) == "阿明 修改了這筆帳"


def test_merged_section_only_with_rate(booked, client, settings):
    """多幣別 §5.8：twd 欄位改成 merged（base＋每幣別的匯率來源＋推演）。"""
    assert api(client, settings).json()["merged"] is None           # 沒匯率（也不查兆豐）
    booked.send("匯率 7.05", user=ADMIN)
    merged = api(client, settings).json()["merged"]
    assert merged["base"] == "TWD" and merged["settlements"][0]["check"] == 0
    assert [(r["code"], r["num"], r["den"], r["rate"]) for r in merged["rates"]] == [("MYR", "7.05", "1", "7.05")]


# ---- 收據 ----

def receipt_headers_ok(r):
    return r.headers["cache-control"] == "private, no-store" and r.headers["x-content-type-options"] == "nosniff"


def test_receipt_url_serves_image(booked, client, settings):
    url = {x["seq"]: x for x in api(client, settings).json()["expenses"]}[4]["receipt_urls"][0]
    r = client.get(url)
    assert r.status_code == 200 and r.content == JPEG and r.headers["content-type"] == "image/jpeg"
    assert receipt_headers_ok(r) and r.headers["content-disposition"] == "inline"


def test_receipt_rejections_all_404(booked, client, settings):
    url = {x["seq"]: x for x in api(client, settings).json()["expenses"]}[4]["receipt_urls"][0]
    tok = url.rsplit("/", 1)[1]
    p64, s64 = tok.split(".")
    tr = booked.tr
    bad = [
        tok[:-2] + ("AA" if tok[-2:] != "AA" else "BB"),                             # 偽造簽章
        ledger_web._b64(f"{GROUP}|1|0|9999999999".encode()) + "." + s64,           # 改 payload（別的 #）
        ledger_web.make_receipt_token(settings, GROUP, 4, 0, tr, now=0),               # 過期
        ledger_web.make_receipt_token(settings, GROUP, 1, 0, tr),                      # 文字記帳
        ledger_web.make_receipt_token(settings, GROUP, 6, 0, tr),                      # 已刪檔
        ledger_web.make_receipt_token(settings, GROUP, 4, 1, tr),                      # 沒有第 2 張
        ledger_web.make_receipt_token(settings, "Cother", 4, 0, tr),                   # 別的群組
        ledger_web.make_receipt_token(dataclasses.replace(settings, ledger_signing_key="other"), GROUP, 4, 0, tr),
        ledger_web.make_receipt_token(settings, GROUP, 4, 0, "abc123"),            # 別趟的旅程記號（§5.7a）
        ledger_web._b64(f"{GROUP}|4|0|9999999999".encode()) + "." + s64,           # 舊格式（沒有記號）
        "garbage", p64,
    ]
    for t in bad:
        r = client.get(f"/liff/receipt/{t}")
        assert r.status_code == 404 and receipt_headers_ok(r) and r.content == b"", t
    booked.send("刪 #4")                                                            # 已刪的帳
    assert client.get(url).status_code == 404


def test_receipt_not_tied_to_retention_date(booked, client, settings):
    """settlement-report §5.1：收據可不可看只看「images 列在、purged_at NULL、檔案在」，不看日期。"""
    url = {x["seq"]: x for x in api(client, settings).json()["expenses"]}[4]["receipt_urls"][0]
    with booked.db() as conn:
        conn.execute("UPDATE group_settings SET retention_until='2000-01-01'")
    assert client.get(url).status_code == 200                                  # 日期已過、檔案還在 → 照樣看得到
    body = api(client, settings).json()
    e = {x["seq"]: x for x in body["expenses"]}
    assert e[4]["receipt"] == "available" and e[1]["receipt"] == "none"
    assert "receipts_expired" not in body and "retention_until" not in body
    (settings.images_dir / "img-1.jpg").unlink()                               # 檔案不在 → purged、404
    assert client.get(url).status_code == 404
    assert {x["seq"]: x for x in api(client, settings).json()["expenses"]}[4]["receipt"] == "purged"


TR = "a1b2c3"


def test_receipt_signing_key_separate(settings):
    t = ledger_web.make_receipt_token(settings, GROUP, 1, 0, TR, now=1000)
    assert ledger_web.check_receipt_token(settings, t, now=1000) == (GROUP, 1, 0, TR)
    assert ledger_web.check_receipt_token(settings, t, now=1000 + ledger_web.RECEIPT_TTL_SEC + 1) is None
    keyed = dataclasses.replace(settings, ledger_signing_key="k" * 32)
    assert ledger_web.check_receipt_token(keyed, t, now=1000) is None


# ---- 入口 ----

def test_ledger_command_card(bot, fake_line, settings):
    bot.setup_roster()
    for word in ("帳本", "網頁帳本"):
        reply = bot.send(word)
        assert f"https://liff.line.me/{LEDGER_ID}?t=" in reply
    url = reply.split("：", 1)[1].split("\n")[0]
    assert liff.check_token(settings, url.split("?t=")[1], purpose="ledger") == GROUP
    assert liff.check_token(settings, url.split("?t=")[1]) is None                  # 不是表單連結


def test_ledger_command_ledger_off(bot):
    bot.setup_roster()
    assert "網頁帳本還沒開放" in bot.send("帳本")


def test_llm_ledger_command(bot, fake_extractor):
    bot.setup_roster()
    fake_extractor.text_results = [{**intent("command"), "commands": [{"name": "帳本", "args": None}]}]
    assert f"https://liff.line.me/{LEDGER_ID}?t=" in bot.send("我想在網頁上看帳")


def test_flex_buttons(settings):
    s = dataclasses.replace(settings, settle_flex=True)
    url = liff.ledger_url(s, GROUP)
    card = commands.ledger_reply(s, GROUP).messages[0]
    assert card["contents"]["footer"]["contents"][0]["action"] == {"type": "uri", "label": flex.LEDGER_BUTTON,
                                                                   "uri": url}
    help_ = json.dumps(commands.help_reply(s, group_id=GROUP).messages, ensure_ascii=False)
    assert url in help_
    derivs, pending = st.derive([st.Exp(1, "MYR", 1000, 1, ((1, 500), (2, 500)))])
    for msg in (flex.settle_message(derivs, pending, {1: "A", 2: "B"}, ledger_url=url),
                flex.detail_message(derivs, pending, {1: "A", 2: "B"}, {1: "x"}, ledger_url=url)):
        assert url in json.dumps(msg["contents"]["footer"], ensure_ascii=False)
    assert url not in json.dumps(flex.settle_message(derivs, pending, {1: "A", 2: "B"}), ensure_ascii=False)


def test_settle_reply_has_ledger_button(bot, settings):
    bot.setup_roster()
    bot.send("晚餐 1200 全部分")
    with bot.db() as conn:                         # 指令層直接呼叫（Flex 開著）：結算卡帶網頁帳本按鈕
        from app.context import Ctx
        reply = commands.settle(conn, dataclasses.replace(settings, settle_flex=True),
                                Ctx(group_id=GROUP, event_id="x", user_id="Uuser1", text="結算"))
    assert f"liff.line.me/{LEDGER_ID}" in json.dumps(reply.messages, ensure_ascii=False)


# ---- 前端純函式（node）----

@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_js_filters():
    exps = [
        {"seq": 1, "date": "2027-01-09", "description": "晚餐", "merchant": None, "category": "food", "payer": 1,
         "shares": [[1, 500], [2, 500]], "split_note": None, "kind": "expense", "amount": 1000},
        {"seq": 2, "date": "2027-01-10", "description": "Grab", "merchant": "Grab", "category": "transport",
         "payer": 3, "shares": [[3, 300]], "split_note": None, "kind": "expense", "amount": 300},
        {"seq": 12, "date": "2027-01-10", "description": "還款", "merchant": None, "category": "repayment",
         "payer": 2, "shares": [[1, 700]], "split_note": None, "kind": "repayment", "amount": 700},
    ]
    names = {"1": "Remus", "2": "阿明", "3": "小王"}
    cases = [{}, {"q": "晚"}, {"q": "阿明"}, {"q": "#1"}, {"q": "grab"}, {"date": "2027-01-10"},
             {"category": "food"}, {"member": "3"}, {"member": "1", "date": "2027-01-10"}, {"q": "remus 晚餐"}]
    script = ("const L = require(process.argv[1]); const a = JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify({f: a.cases.map(c => L.filterExpenses(a.exps, c, a.names).map(e => e.seq)),"
              "fmt: [0, 5, -123456, 100000000].map(L.fmt),"
              "cells: [[a.exps[0], 1], [a.exps[0], 3], [a.exps[1], 3], [a.exps[2], 2], [a.exps[2], 1], [a.exps[2], 3],"
              "  [{kind: 'expense', payer: 4, amount: 9, shares: [[1, 9]]}, 4]].map(([r, m]) => L.matrixCell(r, m)),"
              "opts: L.filterOptions({expenses: a.exps, categories: {food: '吃'}, members: [{id: 1, name: 'R'}]})}))")
    out = json.loads(subprocess.run(["node", "-e", script, str(JS), json.dumps(
        {"exps": exps, "names": names, "cases": cases}, ensure_ascii=False)],
        capture_output=True, text=True, check=True).stdout)
    assert out["f"] == [[1, 2, 12], [1], [1, 12], [1], [2], [2, 12], [1], [2], [12], [1]]
    assert out["fmt"] == ["0.00", "0.05", "−1,234.56", "1,000,000.00"]
    assert out["cells"] == ["5.00", "—", "3.00", "還 7.00", "收 7.00", "—", "—"]      # 付款人沒分到也是「—」
    assert out["opts"]["dates"] == ["2027-01-10", "2027-01-09"]
    assert out["opts"]["categories"][0] == ["food", "吃"] and out["opts"]["members"] == [["1", "R"]]


# ---- 結算幣別（2026-12-10）：合併台幣放前面、匯率來源同 LINE、兆豐只用 bot 最近查到的牌價 ----

def test_snapshot_settle_currency_and_fx_missing(booked, client, settings, fake_fx):
    body = api(client, settings).json()
    assert body["settle_currency"] == "TWD" and body["merged"] is None and body["fx_missing"] is True
    assert body["fx_missing_codes"] == ["MYR"]
    assert fake_fx.requests == []                                    # 網頁 API 不連網
    with booked.db() as conn:
        conn.execute("UPDATE group_settings SET settle_currency='original' WHERE group_id=?", (GROUP,))
    assert api(client, settings).json()["settle_currency"] == "original"


def test_snapshot_uses_cached_mega_quote(booked, client, settings, fake_fx):
    from decimal import Decimal

    from app import fx_rates
    with booked.db() as conn:
        conn.execute("BEGIN")
        fx_rates.save_quotes(conn, {"MYR": fx_rates.Quote("MYR", Decimal("6.74"), Decimal("8.515"),
                                                          "2026-12-08 11:07")}, "2026-12-10T06:05:00.000Z")
        conn.execute("COMMIT")
    body = api(client, settings).json()
    twd = body["merged"]
    (rate,) = twd["rates"]
    assert rate["rate"] == "8.515" and rate["source"] == "live" and body["fx_missing"] is False
    assert rate["label"] == "兆豐現鈔賣出 1 MYR = 8.515 TWD（2026-12-08 11:07 牌價，12-10 14:05 查）"
    assert "匯率 MYR 8.515" in rate["note"] and twd["settlements"][0]["check"] == 0
    assert fake_fx.requests == []
    booked.send("匯率 7.05", user=ADMIN)                              # 管理員匯率優先
    twd = api(client, settings).json()["merged"]
    (rate,) = twd["rates"]
    assert (rate["rate"], rate["source"], rate["note"]) == ("7.05", "admin", None)
    # 跟 LINE 的「結算」（預設台幣）同一套數字
    names = {m["id"]: m["name"] for m in api(client, settings).json()["members"]}
    text = booked.send("結算")
    for t in twd["settlements"][0]["transfers"]:
        assert f"👉 {names[t['from']]} → {names[t['to']]} {currency.format_amount('TWD', t['amount'])}" in text


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_js_sections_order():
    script = ("const L = require(process.argv[1]);"
              "const T = ['T'], O = ['O'];"
              "console.log(JSON.stringify(["
              " L.sectionsInOrder({settle_currency: 'TWD'}, T, O, '原幣'),"
              " L.sectionsInOrder({settle_currency: 'TWD', fx_missing: true}, [], O, '原幣'),"
              " L.sectionsInOrder({settle_currency: 'original'}, T, O, '原幣'),"
              " L.sectionsInOrder({settle_currency: 'original', fx_missing: true}, [], O, '原幣'),"
              " [L.rateLine, L.rateNote].map((f) => f({rates: [{label: '匯率 X', note: 'N'}]})),"
              " [L.rateLine, L.rateNote].map((f) => f({rates: [{label: 'X', note: null}, {label: 'Y', note: 'N'}]})),"
              " L.sectionsInOrder({settle_currency: 'JPY', fx_missing: true, fx_missing_codes: ['KRW'],"
              "  fx_hint: '甲\\n乙'}, [], O, '原幣'),"
              " L.transferEmpty({currency: 'TWD', offset: true}), L.transferEmpty({currency: 'TWD', offset: false}),"
              " [L.fmt(120000, 'JPY'), L.fmt(120050, 'JPY'), L.fmt(120000, 'TWD'), L.fmt(-125000000000, 'IDR')],"
              " L.noFxText({settle_currency: 'JPY', fx_missing: true, fx_missing_codes: ['KRW']}),"
              " L.noFxText({settle_currency: 'JPY', fx_unsafe: '過大', fx_hint: '甲'})]))")
    out = json.loads(subprocess.run(["node", "-e", script, str(JS)], capture_output=True, text=True,
                                    check=True).stdout)
    assert out[0] == ["T", "原幣", "O"]
    assert out[1][0].startswith("結算成 TWD 需要匯率") and out[1][1:] == ["O"]
    assert out[2] == ["O", "T"] and out[3] == ["O"]
    assert out[4] == ["用的匯率：X", "N"] and out[5] == ["用的匯率：X；Y", "N"]
    assert out[6] == ["甲\n乙", "O"]                                                     # 伺服器組好的字照著顯示
    assert out[10] == "結算成 JPY 需要匯率（缺 KRW），下面先用原幣分開結算。"                 # 快照沒有 fx_hint 也不壞
    assert out[11] == "過大。"
    assert out[7] == "換算成 TWD 後不用轉帳" and out[8] == "已結清 🎉"                    # §5.4（LINE 與網頁同措辭）
    assert out[9] == ["1,200", "1,200.50", "1,200.00", "−1,250,000,000"]                  # 零小數幣別不顯示小數
