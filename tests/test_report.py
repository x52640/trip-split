"""最終報告（settlement-report §5.6、§5.7a、§8）：report-link 權限、下載連結（過期／偽造／別的 purpose／舊旅程記號
→ 404）、HTML 不含 script 與外部資源、escape、數字跟 settle.derive() 一致、xlsx 結構、忙碌鎖、未啟用可拿／刪除中不可、
收據缺檔與轉檔失敗的退路、結算卡的〔⬇️ 下載報告〕。"""

from __future__ import annotations

import base64
import dataclasses
import html
import io
import json
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import httpx
import pytest

from app import commands, flex, group_conf, ledger, liff, report
from app import settle as st
from app.context import Ctx
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import create_app
from tests.conftest import ADMIN, GROUP
from tests.test_ledger_web import CHANNEL, LEDGER_ID, FakeVerifier, add_image_expense

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
LEDGER_JS = Path(__file__).resolve().parent.parent / "app" / "static" / "liff" / "ledger.js"
LEDGER_HTML = LEDGER_JS.with_name("ledger.html")


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, liff_ledger_id=LEDGER_ID, line_login_channel_id=CHANNEL)


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=FakeVerifier())
    return _make


EVIL = "<script>alert(1)</script>&\"'"


@pytest.fixture
def booked(bot, settings):
    bot.setup_roster()
    bot.send("晚餐 1200 全部分")                              # #1
    bot.send("計程車 300 阿明付 我跟阿明分")                    # #2
    bot.send("改 #1 金額 1500")
    bot.send("還款 小王 給 Remus 100")                        # #3
    add_image_expense(bot, settings)                           # #4 收據（假 JPEG：轉檔失敗 → 嵌原圖）
    add_image_expense(bot, settings, "img-2")                  # #5 待確認
    add_image_expense(bot, settings, "img-3", purged=True)     # #6 收據已刪
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET needs_review=1 WHERE seq_no=5")
        conn.execute("UPDATE expenses SET merchant=?, description=? WHERE seq_no=4", (EVIL, EVIL + " 🍜"))
        conn.execute("UPDATE groups SET name=?", ("馬來西亞 <b>團</b>/../\"x\"\n",))
    return bot


def link_api(client, settings, id_token="tok-remus", t=None):
    return client.post("/liff/api/report-link",
                       json={"t": t or liff.make_token(settings, GROUP, purpose="ledger"), "idToken": id_token})


def links(client, settings) -> dict:
    r = link_api(client, settings)
    assert r.status_code == 200, r.text
    return r.json()


def trip(bot) -> str:
    return bot.tr


def tok(settings, tr, **kw) -> str:
    return report.make_link_token(settings, GROUP, tr, **kw)


# ---- report-link ----

def test_member_gets_links(booked, client, settings):
    r = link_api(client, settings)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["ttlMin"] == 30
    t = body["page"].rsplit("/", 1)[1]
    assert body["html"] == f"/liff/report/{t}/html" and body["xlsx"] == f"/liff/report/{t}/xlsx"
    assert liff.check_trip_token(settings, t, "report") == (GROUP, trip(booked))
    assert liff.check_trip_token(settings, t, "ledger") is None


def test_link_rejections(booked, client, settings):
    assert link_api(client, settings, "tok-stranger").status_code == 403           # 不是成員
    assert link_api(client, settings, "tok-forged").status_code == 401
    assert link_api(client, settings, t=liff.make_token(settings, GROUP)).status_code == 403     # 表單連結
    assert link_api(client, settings, t=liff.make_token(settings, GROUP, now=0, purpose="ledger")).status_code == 403
    assert client.post("/liff/api/report-link", content=b"x").status_code == 400
    assert client.get("/liff/api/report-link").status_code == 404


def test_disabled_group_can_get_deleting_cannot(booked, client, settings):
    with booked.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=0")               # 停用（啟用過）
    assert link_api(client, settings).status_code == 200
    assert link_api(client, settings, "tok-stranger").status_code == 403
    t = tok(settings, trip(booked))
    assert client.get(f"/liff/report/{t}/html").status_code == 200
    with booked.db() as conn:
        conn.execute("UPDATE group_settings SET enabled_at=NULL")          # 從沒啟用過
    assert link_api(client, settings).status_code == 403
    assert client.get(f"/liff/report/{t}/html").status_code == 404
    with booked.db() as conn:
        conn.execute("UPDATE group_settings SET enabled=1, enabled_at='2026-12-01T00:00:00.000Z', "
                     "delete_requested_at='2026-12-18T00:00:00.000Z'")     # 刪除中
    assert link_api(client, settings).status_code == 403
    for path in ("", "/html", "/xlsx"):
        assert client.get(f"/liff/report/{t}{path}").status_code == 404


def test_ledger_off_404(booked, client, settings):
    off = dataclasses.replace(settings, liff_ledger_id="")
    app = create_app(off, LineClient("x", transport=httpx.MockTransport(lambda r: httpx.Response(200))),
                     start_worker=False, liff_verifier=FakeVerifier())
    from fastapi.testclient import TestClient
    with TestClient(app) as c:
        t = tok(settings, trip(booked))
        assert c.get(f"/liff/report/{t}").status_code == 404
        assert c.get(f"/liff/report/{t}/html").status_code == 404
        assert c.post("/liff/api/report-link", json={"t": "x" * 20, "idToken": "a"}).status_code == 404


# ---- 下載連結：一律 404 的情況 ----

def test_download_token_rejections(booked, client, settings):
    tr = trip(booked)
    good = tok(settings, tr)
    assert client.get(f"/liff/report/{good}/html").status_code == 200
    bad = [tok(settings, tr, now=0),                                                     # 過期
           good[:-2] + ("AA" if good[-2:] != "AA" else "BB"),                            # 偽造
           liff.make_trip_token(settings, GROUP, tr, 1800, "ledger"),                    # 別的 purpose
           liff.make_token(settings, GROUP, purpose="report"),                           # 沒帶旅程記號
           tok(settings, "abc123"),                                                      # 舊旅程記號
           "nope"]
    for t in bad:
        for path in ("", "/html", "/xlsx"):
            r = client.get(f"/liff/report/{t}{path}")
            assert r.status_code == 404, (t, path)
            assert "Nasi" not in r.text and "晚餐" not in r.text
    assert client.get(f"/liff/report/{good}/pdf").status_code == 404
    with booked.db() as conn:                                     # 結束這趟／重建後換記號：舊連結立刻失效
        conn.execute("UPDATE groups SET trip_ref='fff000'")
    assert client.get(f"/liff/report/{good}/html").status_code == 404
    with booked.db() as conn:
        conn.execute("UPDATE groups SET trip_ref=NULL")
    assert client.get(f"/liff/report/{tok(settings, 'fff000')}/html").status_code == 404


def test_download_page(booked, client, settings):
    t = links(client, settings)["page"]
    r = client.get(t)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer" and "default-src 'none'" in r.headers["content-security-policy"]
    assert "<script" not in r.text.lower()
    assert f'href="{t}/html"' in r.text and f'href="{t}/xlsx"' in r.text
    assert "30 分鐘內有效" in r.text and "不要轉傳" in r.text
    assert "<b>團</b>" not in r.text and "&lt;b&gt;團" in r.text


# ---- HTML ----

def get_html(client, settings, bot) -> httpx.Response:
    r = client.get(f"/liff/report/{tok(settings, trip(bot))}/html")
    assert r.status_code == 200
    return r


def test_html_headers_and_filename(booked, client, settings):
    r = get_html(client, settings, booked)
    assert r.headers["cache-control"] == "no-store" and r.headers["content-type"].startswith("text/html")
    cd = r.headers["content-disposition"]
    assert cd.startswith("attachment;") and "filename*=UTF-8''" in cd and "\n" not in cd
    name = unquote(cd.split("filename*=UTF-8''")[1])
    assert re.fullmatch(r"馬來西亞 b 團 b \.\. x_報告_\d{4}-\d{2}-\d{2}\.html", name), name


def test_html_static_no_external_escaped(booked, client, settings):
    text = get_html(client, settings, booked).text
    low = text.lower()
    assert "<script" not in low and "javascript:" not in low and "<iframe" not in low and "<link" not in low
    for attr, value in re.findall(r'\b(src|href|action)\s*=\s*"([^"]*)"', text):
        assert value.startswith("#") or value.startswith("data:image/"), (attr, value[:60])
    assert not re.search(r"https?://", text)
    assert "url(" not in text and "@import" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text and "🍜" in text
    assert "<b>團</b>" not in text
    assert "<details" in text and 'id="e4"' in text


def test_html_content(booked, client, settings):
    text = get_html(client, settings, booked).text
    for want in ("總覽", "結算", "每日", "明細", "待確認（1 筆", "這是 ", "產生的快照", "待確認 1 筆", "修改紀錄",
                 "金額從", "Remus", "阿明", "每筆怎麼算（MYR）", "沒有收據檔", "旅程"):
        assert want in text, want
    # 待確認帳另列：#5 在待確認區、不在明細區
    listed, pend = text.split('id=pending', 1)
    assert 'id="e5"' in pend and 'id="e5"' not in listed and 'id="e1"' in listed


def test_numbers_match_derive(booked, client, settings):
    with booked.db() as conn:
        exps = ledger.settle_expenses(conn, GROUP)
        names = ledger.all_names(conn, GROUP)
    derivs, pending = st.derive(exps)
    data = report.collect(client.app_state.db, settings, GROUP, trip(booked))
    assert data is not None and data.snap["me"] is None and data.snap["pending"]["count"] == pending == 1
    text = report.render_html(data).decode()
    _, settle_rows, _ = report.xlsx_rows(data)
    for d in derivs:
        for m, p in d.people.items():
            row = next(r for r in settle_rows if r and r[0] == str(names[m]) and r[1] == d.currency)
            assert [x.minor for x in row[2:7]] == [
                sum(v for _, v in p.paid), sum(v for _, v in p.repaid_out), sum(v for _, v in p.repaid_in),
                p.owed, p.net]
            assert row[2].minor + row[3].minor - row[4].minor == p.outlay
        for a, b, v in d.transfers:
            assert f"{d.currency} {report._amt(d.currency, v)}" in text
            assert any(r[:4] == [str(names[a]), d.currency, report.Num(v, d.currency), str(names[b])]
                       for r in settle_rows if len(r) >= 4)


def test_receipt_fallbacks(booked, client, settings):
    text = get_html(client, settings, booked).text
    # #4 假 JPEG：轉檔失敗 → 嵌原圖
    assert "data:image/jpeg;base64," + base64.b64encode((settings.images_dir / "img-1.jpg").read_bytes()).decode() \
        in text
    # #6 已刪 → 沒有收據檔
    six = text.split('id="e6"', 1)[1].split("</details>", 1)[0]
    assert "沒有收據檔" in six and "<img" not in six
    # 檔案不見 → 沒有收據檔；整份照常
    (settings.images_dir / "img-1.jpg").unlink()
    text = get_html(client, settings, booked).text
    four = text.split('id="e4"', 1)[1].split("</details>", 1)[0]
    assert "沒有收據檔" in four and "<img" not in four


def test_receipt_webp(booked, client, settings):
    from PIL import Image
    big = Image.new("RGB", (3200, 1200), (200, 30, 30))
    buf = io.BytesIO()
    big.save(buf, "JPEG")
    (settings.images_dir / "img-1.jpg").write_bytes(buf.getvalue())
    text = get_html(client, settings, booked).text
    m = re.search(r'src="data:image/webp;base64,([A-Za-z0-9+/=]+)"', text)
    assert m
    with Image.open(io.BytesIO(base64.b64decode(m[1]))) as im:
        assert im.format == "WEBP" and max(im.size) == report.RECEIPT_LONG_EDGE and im.size == (1600, 600)


def test_embed_one_edge_cases(tmp_path):
    assert report.embed_one(tmp_path / "missing.jpg", "image/jpeg") is None
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"not an image")
    assert report.embed_one(junk, "image/jpeg").startswith("data:image/jpeg;base64,")
    assert report.embed_one(junk, "application/x-evil") is None          # MIME 不明：不嵌


# ---- Excel ----

def get_xlsx(client, settings, bot) -> bytes:
    r = client.get(f"/liff/report/{tok(settings, trip(bot))}/xlsx")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert unquote(r.headers["content-disposition"].split("''")[1]).endswith(".xlsx")
    return r.content


def sheet_cells(z: zipfile.ZipFile, i: int) -> list[list[tuple[str, str | None, str]]]:
    root = ET.fromstring(z.read(f"xl/worksheets/sheet{i}.xml"))
    rows = []
    for row in root.find("m:sheetData", NS):
        cells = []
        for c in row:
            if c.get("t") == "inlineStr":
                cells.append((c.get("r"), c.get("s"), "".join(t.text or "" for t in c.iter(f"{{{NS['m']}}}t"))))
            else:
                cells.append((c.get("r"), c.get("s"), c.find("m:v", NS).text))
        rows.append(cells)
    return rows


def test_xlsx_structure(booked, client, settings):
    z = zipfile.ZipFile(io.BytesIO(get_xlsx(client, settings, booked)))
    assert z.testzip() is None
    names = z.namelist()
    assert names[0] == "[Content_Types].xml"
    for need in ("_rels/.rels", "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "xl/styles.xml",
                 "xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml", "xl/worksheets/sheet3.xml"):
        assert need in names
    for n in names:                                    # 每個 XML 都解析得了
        ET.fromstring(z.read(n))
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    assert [s.get("name") for s in wb.iter(f"{{{NS['m']}}}sheet")] == ["明細", "結算", "成員"]
    ct = z.read("[Content_Types].xml").decode()
    assert ct.count("worksheet+xml") == 3 and "styles+xml" in ct
    detail = sheet_cells(z, 1)
    head = [v for _, _, v in detail[0]]
    assert head[:11] == ["編號", "日期", "狀態", "分類", "說明", "商家", "幣別", "金額", "付款人", "還款給", "分攤說明"]
    assert "Remus 份額" in head
    row4 = next(r for r in detail if r[0][2] == "4")
    texts = [v for _, _, v in row4]
    assert EVIL + " 🍜" in texts and EVIL in texts                     # & < > 與 emoji：XML 照樣合法、原字還原
    amount = next(c for c in row4 if c[0].startswith("H"))
    assert amount[2] == "86.40" and amount[1] == str(report.S_DEC)     # MYR 兩位小數
    row1 = next(r for r in detail if r[0][2] == "1")
    assert next(c for c in row1 if c[0].startswith("H"))[2] == "1500.00"
    roster = sheet_cells(z, 3)
    assert [r[0][2] for r in roster] == ["成員", "Remus", "阿明", "小王", "阿傑"]


def test_xlsx_number_formats_and_bad_chars():
    assert report._cell("A1", report.Num(120000, "JPY")) == '<c r="A1" s="1"><v>1200.00</v></c>'
    assert report._cell("A1", report.Num(-5, "TWD")) == '<c r="A1" s="2"><v>-0.05</v></c>'
    xml = report._sheet([["a\x00b\x1f&<>\"' 😀 中文", 3, None, report.Num(0, "MYR")]])
    root = ET.fromstring(xml)
    t = root.find(".//m:t", NS).text
    assert t == "ab&<>\"' 😀 中文"
    assert report._col(0) == "A" and report._col(25) == "Z" and report._col(26) == "AA" and report._col(701) == "ZZ"


def test_xlsx_empty_ledger(bot, client, settings):
    bot.setup_roster()
    data = report.collect(client.app_state.db, settings, GROUP, trip(bot))
    z = zipfile.ZipFile(io.BytesIO(report.render_xlsx(data)))
    for n in z.namelist():
        ET.fromstring(z.read(n))
    assert "這趟沒有記任何帳" in report.render_html(data).decode()


# ---- 同時只產生一份 ----

def test_busy_lock(booked, client, settings):
    t = tok(settings, trip(booked))
    assert report._LOCK.acquire(blocking=False)
    try:
        r = client.get(f"/liff/report/{t}/html")
        assert r.status_code == 429 and report.BUSY in r.text and "<script" not in r.text
        assert client.get(f"/liff/report/{t}/xlsx").status_code == 429
        assert client.get(f"/liff/report/{t}").status_code == 200      # 下載頁不用鎖
    finally:
        report._LOCK.release()
    assert client.get(f"/liff/report/{t}/html").status_code == 200
    assert not report._LOCK.locked()


def test_generate_failure_releases_lock(booked, client, settings, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(report, "render_xlsx", boom)
    r = client.get(f"/liff/report/{tok(settings, trip(booked))}/xlsx")
    assert r.status_code == 500 and "報告產生失敗" in r.text
    assert not report._LOCK.locked()


# ---- 檔名 ----

def test_safe_name_and_disposition():
    assert report.safe_name('a/b\\c"d\ne\r;f%g') == "a b c d e f g"
    assert report.safe_name("\u202egnp.exe") == "gnp.exe"
    assert report.safe_name("...") == "" and report.safe_name("  ") == ""
    assert len(report.safe_name("字" * 100)) == 40
    cd = report.content_disposition("旅程 報告.html", "html")
    assert cd == "attachment; filename=\"report.html\"; filename*=UTF-8''%E6%97%85%E7%A8%8B%20%E5%A0%B1%E5%91%8A.html"


# ---- 入口：結算卡、網頁帳本 ----

def test_settle_card_has_report_button(booked, settings, monkeypatch):
    now = liff.time.time()      # 連結帶到期秒數：固定時鐘，免得前後兩次產生剛好跨秒而不同
    monkeypatch.setattr(liff.time, "time", lambda: now)
    with booked.db() as conn:
        gs = group_conf.apply(dataclasses.replace(settings, settle_flex=True), group_conf.load(conn, GROUP, settings))
        reply = commands.settle(conn, gs, Ctx(group_id=GROUP, event_id="x", user_id="Uuser1", text="結算"))
        detail = commands.settle(conn, gs, Ctx(group_id=GROUP, event_id="y", user_id="Uuser1", text="結算 明細"),
                                 detail=True)
    url = liff.report_url(gs, GROUP)
    assert url and url.endswith("&a=report")
    for r in (reply, detail):
        footer = json.dumps(r.messages[0]["contents"]["contents"][-1]["footer"]
                            if r.messages[0]["contents"]["type"] == "carousel"
                            else r.messages[0]["contents"]["footer"], ensure_ascii=False)
        assert "⬇️ 下載報告" in footer and url in footer


def test_compact_cards_have_report_button(settings):
    names = {i: f"人{i}" for i in range(1, 13)}
    derivs, pending = st.derive([st.Exp(1, "MYR", 1200, 1, tuple((i, 100) for i in range(1, 13)))])
    for msg in (flex.settle_message(derivs, pending, names, ledger_url="https://x/l", group_size=12,
                                    report_url="https://x/r"),
                flex.detail_message(derivs, pending, names, {1: "x"}, ledger_url="https://x/l", group_size=12,
                                    report_url="https://x/r")):
        assert msg is not None and "https://x/r" in json.dumps(msg, ensure_ascii=False)
    plain = flex.settle_message(derivs, pending, names)
    assert "下載報告" not in json.dumps(plain, ensure_ascii=False)


def test_ledger_page_wired():
    js = LEDGER_JS.read_text(encoding="utf-8")
    assert "準備中" not in js and "/liff/api/report-link" in js and "external: true" in js
    assert 'action() === "report"' in js
    assert 'id="report"' in LEDGER_HTML.read_text(encoding="utf-8")


# ---- Codex review 第 1 輪 ----

def test_download_page_links_have_no_download_attr(booked, client, settings):
    text = client.get(links(client, settings)["page"]).text
    assert not re.search(r"<a[^>]*\bdownload\b", text)          # 429／500 說明頁不能被當檔案存


def test_busy_does_not_leak_stale_links(booked, client, settings):
    stale = tok(settings, "abc123")
    good = tok(settings, trip(booked))
    assert report._LOCK.acquire(blocking=False)
    try:
        assert client.get(f"/liff/report/{stale}/html").status_code == 404          # 舊旅程：忙碌時也 404
        assert client.get(f"/liff/report/{good}/xlsx").status_code == 429
        with booked.db() as conn:
            conn.execute("UPDATE group_settings SET delete_requested_at='2026-12-18T00:00:00.000Z'")
        assert client.get(f"/liff/report/{good}/xlsx").status_code == 404           # 刪除中：忙碌時也 404
    finally:
        report._LOCK.release()


def test_trip_changes_after_precheck_still_404(booked, client, settings, monkeypatch):
    """先驗通過、取鎖後才結束這趟 → 交易內再驗一次，回 404。"""
    good = tok(settings, trip(booked))
    real = report.group_name_for

    def then_end_trip(*a, **k):
        out = real(*a, **k)
        with booked.db() as conn:
            conn.execute("UPDATE groups SET trip_ref='fff000'")
        return out
    monkeypatch.setattr(report, "group_name_for", then_end_trip)
    assert client.get(f"/liff/report/{good}/html").status_code == 404
    assert not report._LOCK.locked()


def test_xlsx_escapes_literal_ooxml_escapes():
    assert report._x("_x0041_") == "_x005F_x0041_"
    assert report._x("a_x00e9_b_X0041_ _x12_") == "a_x005F_x00e9_b_X0041_ _x12_"
    root = ET.fromstring(report._sheet([["價格_x0041_ & <b>"]]))
    assert root.find(".//m:t", NS).text == "價格_x005F_x0041_ & <b>"


def test_ledger_js_shows_report_button_after_success():
    js = LEDGER_JS.read_text(encoding="utf-8")
    ok = js.split("if (res && res.ok) {", 1)[1].split("}", 1)[0]
    assert '$("report").hidden = false' in ok


# ---- Codex review 第 2 輪 ----

def test_access_log_masks_bearer_tokens():
    import logging

    from app.main import TokenPathFilter, install_access_log_filter
    f = TokenPathFilter()
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                            ("127.0.0.1:5", "GET", "/liff/report/AbC_-123xyz/html?x=1", "1.1", 200), None)
    assert f.filter(rec) and rec.getMessage() == '127.0.0.1:5 - "GET /liff/report/***/html?x=1 HTTP/1.1" 200'
    for path, want in (("/liff/report/AbC123", "/liff/report/***"), ("/liff/receipt/p.s", "/liff/receipt/***"),
                       ("/liff/report/AbC/xlsx", "/liff/report/***/xlsx"), ("/liff/ledger", "/liff/ledger"),
                       ("/webhook", "/webhook")):
        r = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "%s", (path,), None)
        f.filter(r)
        assert r.getMessage() == want
    plain = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "GET /liff/receipt/tok.sig 404", None, None)
    f.filter(plain)
    assert plain.getMessage() == "GET /liff/receipt/*** 404"
    # 正式機：uvicorn --factory 先在 Config() 設定 logging、之後才呼叫 create_app；再設定一次也不會清掉 filter
    import uvicorn
    cfg = uvicorn.Config(app="app.main:create_app", factory=True, log_config=uvicorn.config.LOGGING_CONFIG)
    install_access_log_filter()
    install_access_log_filter()
    cfg.configure_logging()
    assert sum(isinstance(x, TokenPathFilter) for x in logging.getLogger("uvicorn.access").filters) == 1


def test_create_app_installs_access_filter(client):
    import logging

    from app.main import TokenPathFilter
    assert any(isinstance(x, TokenPathFilter) for x in logging.getLogger("uvicorn.access").filters)


def test_xlsx_detail_has_history(booked, client, settings):
    z = zipfile.ZipFile(io.BytesIO(get_xlsx(client, settings, booked)))
    detail = sheet_cells(z, 1)
    head = detail[0]
    assert head[-1][2] == "修改紀錄"
    col = re.match(r"[A-Z]+", head[-1][0])[0]
    row1 = next(r for r in detail if r[0][2] == "1")
    hist = next(c for c in row1 if re.match(r"[A-Z]+", c[0])[0] == col)
    lines = hist[2].split("\n")
    assert len(lines) == 2 and "記了這筆帳" in lines[0] and "金額從 MYR 1,200.00 改成 MYR 1,500.00" in lines[1]
    assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} ", lines[0])
    assert hist[1] == str(report.S_WRAP)
    styles = ET.fromstring(z.read("xl/styles.xml"))
    xfs = styles.find("m:cellXfs", NS)
    assert int(xfs.get("count")) == len(xfs) and xfs[report.S_WRAP].find("m:alignment", NS).get("wrapText") == "1"


# ---- RP-01：分帳計算讓人看得懂（手算例子＝設計稿）----

@pytest.fixture
def trip2(bot, client, settings):
    """住宿 3000（Remus 付）、晚餐 800（阿明付）、阿明還 Remus 500、拉麵 JPY 5,200（Remus 付）；都是兩人平分。
    TWD：阿明 → Remus 600；JPY：阿明 → Remus 2,600；1 JPY = 0.2089 TWD → 拉麵 1,086.28，合併 1,143.14（轉帳 1,143）。"""
    bot.setup_roster()
    bot.send("住宿 TWD 3000 我跟阿明分")
    bot.send("晚餐 TWD 800 阿明付 我跟阿明分")
    bot.send("還款 阿明 給 Remus TWD 500")
    bot.send("拉麵 JPY 5200 我跟阿明分")
    bot.send("匯率 JPY 0.2089", user=ADMIN)

    def collect() -> report.ReportData:
        return report.collect(client.app_state.db, settings, GROUP, trip(bot))
    return bot, collect


def plain(html_text: str) -> str:
    return re.sub(r"\s", "", html.unescape(re.sub(r"<[^>]*>", "", html_text)))


def settle_part(data) -> str:
    """報告「結算」段落的純文字（去掉所有空白）。"""
    text = report.render_html(data).decode()
    return plain(text.split("<h2 id=settle>結算</h2>", 1)[1].split("<h2 id=daily>", 1)[0])


# 夠 ledger.js 畫出總覽與推演表的最小 DOM：節點記標籤、屬性、文字，樣式、事件都不管；markup＝拼回 HTML（文字先逸出）
FAKE_DOM = """
const [file, snap] = [process.argv[1], JSON.parse(process.argv[2])];
class Node {
  constructor(tag) { this.nodeType = 1; this.tag = tag; this.className = ""; this.attrs = ""; this.kids = []; this.dataset = { dev: "1" }; this.value = ""; }
  append(...k) { this.kids.push(...k); }
  replaceChildren(...k) { this.kids = k; }
  setAttribute(k, v) { this.attrs += " " + k + '="' + v + '"'; } addEventListener() {}
  set textContent(t) { this.kids = [t]; }
  get textContent() { return this.kids.map((k) => (k.nodeType ? k.textContent : String(k))).join(""); }
  get markup() {
    const esc = (t) => String(t).replace(/&/g, "&amp;").replace(/</g, "&lt;");
    const cls = this.className ? ' class="' + this.className + '"' : "";
    return "<" + this.tag + cls + this.attrs + ">" + this.kids.map((k) => (k.nodeType ? k.markup : esc(k))).join("") + "</" + this.tag + ">";
  }
}
const ids = {};
global.document = { body: new Node(), createElement: (tag) => new Node(tag), querySelectorAll: () => [],
  getElementById: (id) => (ids[id] = ids[id] || new Node("section")) };
global.window = { scrollTo() {} };
global.location = { search: "?t=x", href: "http://x/" };
global.fetch = async () => ({ ok: true, json: async () => snap });
require(file);
setTimeout(() => console.log(JSON.stringify([ids.overview.textContent, ids.matrix.textContent,
  ids.overview.markup])), 20);
"""


def web_page(snap: dict) -> tuple[str, str, str]:
    """同一份快照餵 ledger.js → 總覽文字、推演表文字、總覽的 HTML。"""
    out = subprocess.run(["node", "-e", FAKE_DOM, str(LEDGER_JS), json.dumps(snap, ensure_ascii=False)],
                         capture_output=True, text=True, check=True).stdout
    return tuple(json.loads(out))


def web_text(snap: dict) -> tuple[str, str]:
    """(總覽, 推演表) 的純文字（去掉所有空白）。"""
    overview, matrix = (re.sub(r"\s", "", t) for t in web_page(snap)[:2])
    return overview, matrix


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
PICK = "兩種付法，選一種就好不要兩種都轉，會重複付錢"
FOLD = "想用原本的幣別付？看各幣別分開付跟上面換成台幣的付法選一種就好，兩種都轉會重複付錢"


def test_readable_settlement_by_hand(trip2):
    """群組設原幣分開：兩種付法都攤開，A／B 二選一。"""
    data = trip2[1]()
    _original_setting(data.snap)
    text = settle_part(data)
    cards = [
        PICK + "A各幣別分開付TWD600.00＋JPY2,600B全部換成台幣，一次付TWD1,143.00",
        "A各幣別分開付｜TWDRemus還要收600.00付了3,000.00−已收到還款500.00−該負擔1,900.00"
        "阿明還要付600.00付了800.00＋已還款500.00−該負擔1,900.00👉阿明→RemusTWD600.00",
        "A各幣別分開付｜JPYRemus還要收2,600付了5,200−該負擔2,600阿明還要付2,600付了0−該負擔2,600"
        "👉阿明→RemusJPY2,600",
        "B全部換成台幣，一次付用的匯率：1JPY=0.2089TWD（管理員設定）"
        "Remus還要收1,143.14付了4,086.28−已收到還款500.00−該負擔2,443.14"
        "阿明還要付1,143.14付了800.00＋已還款500.00−該負擔2,443.14👉阿明→RemusTWD1,143.00",
        "A🧮每筆怎麼算（TWD）", "A🧮每筆怎麼算（JPY）",
        "B🧮每筆怎麼算（全部換成台幣）每人那欄＝這筆他該負擔多少。人多時往右滑看其他人→項目金額Remus阿明"
        "#1住宿Remus付3,000.001,500.001,500.00#2晚餐阿明付800.00400.00400.00"
        "#3💸還款阿明還給Remus500.00收500.00還500.00#4拉麵Remus付JPY5,200×0.20891,086.28543.14543.14"
        "該負擔2,443.142,443.14付了＋還出去−收到還款3,586.281,300.00還要收／付收1,143.14付1,143.14"]
    at = [text.index(c) for c in cards]                     # 每張都在，而且照這個順序
    assert at == sorted(at) and at[0] == 0
    assert text.index(cards[2]) == at[1] + len(cards[1])     # 中間沒有「原幣分開結算（參考）」小標
    assert "參考" not in text and "驗算" not in text and "淨額" not in text and FOLD not in text


def test_folded_settlement_by_hand(trip2):
    """群組設合併（預設台幣）：只看到換成台幣，各幣別分開付收在後面，沒有二選一的框與 A／B。"""
    text = settle_part(trip2[1]())
    assert text.startswith(
        "全部換成台幣用的匯率：1JPY=0.2089TWD（管理員設定）"
        "Remus還要收1,143.14付了4,086.28−已收到還款500.00−該負擔2,443.14"
        "阿明還要付1,143.14付了800.00＋已還款500.00−該負擔2,443.14👉阿明→RemusTWD1,143.00" + FOLD +
        "各幣別分開付｜TWDRemus還要收600.00付了3,000.00−已收到還款500.00−該負擔1,900.00"
        "阿明還要付600.00付了800.00＋已還款500.00−該負擔1,900.00👉阿明→RemusTWD600.00"
        "各幣別分開付｜JPYRemus還要收2,600付了5,200−該負擔2,600阿明還要付2,600付了0−該負擔2,600"
        "👉阿明→RemusJPY2,600🧮每筆怎麼算（全部換成台幣）")
    at = [text.index(t) for t in ("原幣分開的推演（參考）", "每筆怎麼算（TWD）", "每筆怎麼算（JPY）")]
    assert at == sorted(at) and PICK not in text and "一次付" not in text


def _one_currency(snap):
    snap["merged"], snap["settlements"] = None, snap["settlements"][:1]


def _missing_rate(snap):
    snap.update(merged=None, fx_missing=True, fx_missing_codes=["JPY"])


def _merged_even(snap):
    d = snap["merged"]["settlements"][0]
    d.update(transfers=[], offset=True)


def _reverse_pair(snap):
    t = snap["settlements"][1]["transfers"][0]
    t["from"], t["to"] = t["to"], t["from"]


def _other_payee(snap):
    """同一個人付、收款的人不同：金額也不能並列。"""
    snap["settlements"][1]["transfers"][0]["to"] = snap["members"][2]["id"]


def _original_setting(snap):
    snap["settle_currency"] = "original"


def _received_more(snap):
    """只收過還款的人：付了＋還出去−收到是負的，兩邊負號要一樣。"""
    for d in snap["settlements"] + snap["merged"]["settlements"]:
        for p in d["people"]:
            p["paid"] = -12345


def _all_square(snap):
    for d in snap["settlements"] + snap["merged"]["settlements"]:
        for p in d["people"]:
            p["net"] = p["due"] = 0


def _to_usd(snap):
    """群組結算幣別不是台幣（只換字，金額照舊）。"""
    snap["settle_currency"] = snap["merged"]["base"] = "USD"
    snap["merged"]["settlements"][0]["currency"] = "USD"
    snap["merged"]["rates"].append({"code": "TWD", "num": "1", "den": "1", "rate": "1", "label": "匯率 1 TWD = 1 USD",
                                    "source": "admin", "note": None})


def _joint(snap):
    """一起結算的兩組：阿明＋小王（小王在這裡沒有帳，名字是惡意字串）、阿傑＋沒帳的人（整組都沒有帳，不列）。"""
    ids = {m["name"]: m["id"] for m in snap["members"]}
    snap["units"] = [{"ids": [ids["阿明"], ids["小王"]], "names": ["阿明", EVIL], "name": "阿明＋" + EVIL},
                     {"ids": [ids["阿傑"], 999], "names": ["阿傑", "奶奶"], "name": "阿傑＋奶奶"}]


def _joint_even(snap):
    """單位合計 0。"""
    ids = {m["name"]: m["id"] for m in snap["members"]}
    snap["units"] = [{"ids": [ids["Remus"], ids["阿明"]], "names": ["Remus", "阿明"], "name": "Remus＋阿明"}]


def _joint_original(snap):
    _joint(snap)
    _original_setting(snap)


def _rounded_rate(snap):
    snap["merged"]["rates"][0].update(rate="0.2089", num="4712", den="22556", note="要固定用這個匯率，請管理員打：X")


CASES = [lambda snap: None, _one_currency, _missing_rate, _merged_even, _reverse_pair, _other_payee,
         _original_setting, _received_more, _all_square, _rounded_rate, _to_usd, _joint, _joint_even,
         _joint_original]


@pytest.mark.parametrize("change, titles, box", [
    (CASES[0], ["全部換成台幣用的匯率", FOLD, "各幣別分開付｜TWD", "各幣別分開付｜JPY"], False),
    (_original_setting, ["A各幣別分開付｜TWD", "A各幣別分開付｜JPY", "B全部換成台幣，一次付用的匯率"], True),
    (_one_currency, ["結算｜TWD"], False),
    (_missing_rate, ["結算成TWD需要匯率（缺JPY）", "結算｜TWD", "結算｜JPY"], False),
    (_merged_even, ["全部換成台幣用的匯率", "換算成TWD後不用轉帳", FOLD, "各幣別分開付｜TWD", "各幣別分開付｜JPY",
                    "每筆怎麼算（全部換成台幣）", "原幣分開的推演（參考）", "每筆怎麼算（TWD）"], False),
])
def test_two_ways_only_when_both_need_transfers(trip2, change, titles, box):
    data = trip2[1]()
    change(data.snap)
    text = settle_part(data)
    at = [text.index(t) for t in titles]
    assert at == sorted(at)
    assert text.startswith(PICK) is box and (PICK in text) is box
    assert ("一次付" in text) is box and (FOLD in text) is (change in (CASES[0], _merged_even))
    assert (report.XLSX_PICK in [r[0] for r in report.xlsx_rows(data)[1] if r]) is box


@pytest.mark.parametrize("change", [_reverse_pair, _other_payee])
def test_pick_box_amounts_only_same_direction(trip2, change):
    data = trip2[1]()
    assert report.two_ways(data.snap) is None                       # 群組設合併：原幣收起來，不用二選一
    _original_setting(data.snap)
    assert report.two_ways(data.snap) == {"a": ["TWD 600.00", "JPY 2,600"], "b": "TWD 1,143.00"}
    change(data.snap)
    assert report.two_ways(data.snap) == {"a": [], "b": ""}
    assert settle_part(data).startswith(PICK + "A各幣別分開付B全部換成台幣，一次付A各幣別分開付｜TWD")


@pytest.mark.parametrize("change, folds", [
    (CASES[0], True), (_merged_even, True), (_to_usd, True), (_original_setting, False), (_missing_rate, False),
    (_one_currency, False)])
@needs_node
def test_original_currencies_fold(trip2, change, folds):
    """有合併結算：各幣別的卡整段在 <details> 裡、預設收著，點開先看到提醒，〔登記還款〕留在外面；
    群組設原幣分開、缺匯率、只有一種幣別不收。報告沒有登記按鈕，也沒有 script。"""
    data = trip2[1]()
    change(data.snap)
    page = report.render_html(data).decode()
    web = web_page({**data.snap, "repay_url": "https://x/repay"})[2]
    ours = page.split("<h2 id=settle>結算</h2>", 1)[1].split("🧮", 1)[0].replace("<details class=fold>", '<details class="fold">')
    for text in (web, ours):
        assert text.count('<details class="fold">') == int(folds) and text.count("</details>") == int(folds)
        if folds:
            before, rest = text.split('<details class="fold">')
            inside, after = rest.split("</details>")
            note = re.sub(r"\s", "", report.fold_note(data.snap))
            assert plain(inside).startswith("想用原本的幣別付？看各幣別分開付" + note + "各幣別分開付｜TWD")
            assert "各幣別分開付｜JPY" in inside and "｜" not in plain(before + after) and "全部換成" in before
            assert inside.startswith("<summary><span>想用原本的幣別付？看各幣別分開付</span></summary>")
            assert "repay" not in inside
    assert ('class="repay" href="https://x/repay"' in web) is (change is not _merged_even)      # 不用轉帳就沒有按鈕
    assert "登記還款" not in page and "repay" not in page and "<script" not in page.lower()


@needs_node
def test_fold_note_currency(trip2):
    snap = trip2[1]().snap
    assert report.fold_note(snap) == "跟上面換成台幣的付法選一種就好，兩種都轉會重複付錢"
    _to_usd(snap)
    assert report.fold_note(snap) == "跟上面換成 USD 的付法選一種就好，兩種都轉會重複付錢"
    assert report.fold_note(snap) in web_page(snap)[0]                # 空格也一樣（別的比對會去掉空白）


def test_print_says_folded_part_is_missing():
    """收著的那段印不出來：列印時標題下面要寫出來，點開後再印就不寫。"""
    print_css = report.CSS.split("@media print", 1)[1]
    rule = re.search(r"details\.fold:not\(\[open\]\)>summary::after\{content:\"([^\"]*)\"", print_css)
    assert rule and "先點開這一段再列印" in rule[1]


@needs_node
def test_joint_lines(trip2):
    """每張卡都有「一起結算」；沒有帳的單位不列；合計 0 寫不用收付；惡意暱稱不變成 HTML。"""
    data = trip2[1]()
    assert report.unit_lines(data.snap, data.snap["settlements"][0]) == [] and "一起結算" not in settle_part(data)
    _joint(data.snap)
    evil = re.sub(r"\s", "", EVIL)
    page = report.render_html(data).decode()
    web = web_page(data.snap)[2]
    for text in (settle_part(data), plain(web)):
        at = [text.index(f"一起結算阿明−{v}、{evil}不用收付→合計−{v}👉阿明＋{evil}→Remus") for v in
              ("1,143.14", "600.00", "2,600")]
        assert at == sorted(at) and text.count("一起結算") == 3 and "奶奶" not in text
    assert "<script" not in page.lower() and "&lt;script&gt;alert(1)&lt;/script&gt;&amp;&quot;&#x27; 不用收付" in page
    assert "<script" not in web and "innerHTML =" not in LEDGER_JS.read_text(encoding="utf-8")
    _joint_even(data.snap)
    d = data.snap["merged"]["settlements"][0]
    assert report.unit_lines(data.snap, d) == ["Remus +1,143.14、阿明 −1,143.14 → 合計 不用收付"]


def test_xlsx_joint_and_other_way(trip2):
    data = trip2[1]()
    _joint(data.snap)
    rows = [r[0] for r in report.xlsx_rows(data)[1] if r]
    other = "另一種付法：各幣別分開付（跟上面換成台幣的付法選一種就好，兩種都轉會重複付錢）"
    at = [rows.index(t) for t in ("全部換成台幣", f"一起結算：阿明 −1,143.14、{EVIL} 不用收付 → 合計 −1,143.14", other,
                                  "各幣別分開付｜TWD", "各幣別分開付｜JPY")]
    assert at == sorted(at) and rows.count(other) == 1 and report.XLSX_PICK not in rows
    assert sum(r.startswith("一起結算") for r in rows) == 3
    assert all(rows[i + 1] == "轉帳：付款的人" for i, r in enumerate(rows) if r.startswith("一起結算"))
    ET.fromstring(zipfile.ZipFile(io.BytesIO(report.render_xlsx(data))).read("xl/worksheets/sheet2.xml"))
    for change in (_original_setting, _missing_rate):
        change(data.snap)
        assert not any(str(r[0]).startswith("另一種付法") for r in report.xlsx_rows(data)[1] if r)


def test_matrix_first_column_sticks():
    """手機往右滑時項目欄留在左邊（報告、網頁都要）。"""
    for css in (report.CSS, LEDGER_HTML.read_text(encoding="utf-8")):
        rule = re.search(r"table\.matrix th:first-child,\s*table\.matrix td:first-child\s*\{([^}]*)\}", css)[1]
        assert "position:sticky;left:0;" in re.sub(r"\s", "", rule)


def test_zero_net_text(trip2):
    data = trip2[1]()
    _all_square(data.snap)
    text = settle_part(data)
    assert text.count("Remus不用收付付了") == 3 and text.count("還要收／付00") == 3 and "還要收0" not in text


def test_paid_parts_add_up(booked, client, settings):
    snap = report.collect(client.app_state.db, settings, GROUP, trip(booked)).snap
    d = snap["settlements"][0]
    assert len(d["people"]) == 4 and d["repayments"] == 1
    for p in d["people"]:
        paid, out, got = report.paid_parts(d, p["id"])
        assert paid + out - got == p["paid"]


@pytest.mark.parametrize("num, den, rate, want", [
    ("0.2089", "1", "0.2089", "× 0.2089"), ("1", "4", "0.25", "× 0.25"), ("1E+2", "8", "12.5", "× 12.5"),
    ("1", "3", "0.333333", "× 約 0.333333"), ("0.20890001", "1", "0.2089", "× 約 0.2089"),
])
def test_rate_times(num, den, rate, want):
    r = {"num": num, "den": den, "rate": rate}
    assert report.rate_times(r) == want
    if shutil.which("node"):
        js = "console.log(require(process.argv[1]).rateTimes(JSON.parse(process.argv[2])))"
        assert subprocess.run(["node", "-e", js, str(LEDGER_JS), json.dumps(r)], capture_output=True, text=True,
                              check=True).stdout.strip() == want


@needs_node
@pytest.mark.parametrize("change", CASES)
def test_report_and_web_say_the_same(trip2, change):
    """同一份快照：報告的結算段落＝網頁總覽的結算＋推演表，一字不差（網頁多管理員提示；缺匯率的說明兩邊本來就不同）。"""
    data = trip2[1]()
    change(data.snap)
    overview, matrix = web_text(data.snap)
    web = overview[overview.index("筆", overview.rindex("總支出")) + 1:].split("結算只是報表")[0]
    ours = settle_part(data).split("結算只是報表")[0]
    note = "要固定用這個匯率，請管理員打：X" if change is _rounded_rate else ""
    assert note in web and "請管理員打" not in ours
    web = web.replace(note, "")
    if change is _missing_rate:
        web, matrix = (t[t.index("先用原幣分開結算。") + len("先用原幣分開結算。"):] for t in (web, matrix))
        ours = ours.split("用原幣分開結算。", 1)[1]
    assert ours == web + matrix


@needs_node
def test_admin_hint_only_on_web(trip2):
    """換匯收據、兆豐牌價的匯率帶「請管理員打…」：網頁有，報告（HTML、Excel）都沒有。"""
    from decimal import Decimal

    from app import fx_rates
    bot, collect = trip2
    with bot.db() as conn:
        conn.execute("DELETE FROM fx_rates_set")
        fx_rates.save_quotes(conn, {"JPY": fx_rates.Quote("JPY", Decimal("0.2"), Decimal("0.2089"),
                                                          "2026-12-08 11:07")}, "2026-12-10T06:05:00.000Z")
        conn.commit()
    data = collect()
    overview, _ = web_text(data.snap)
    assert "請管理員打：匯率JPY0.2089" in overview and "用的匯率：兆豐現鈔賣出1JPY=0.2089TWD" in overview
    html_text = report.render_html(data).decode()
    assert "用的匯率：兆豐現鈔賣出 1 JPY = 0.2089 TWD（2026-12-08 11:07 牌價" in html_text
    assert "請管理員打" not in html_text and "牌價每天變" not in html_text and "<script" not in html_text.lower()
    cells = [str(c) for rows in report.xlsx_rows(data) for r in rows for c in r]
    assert any("用的匯率：" in c for c in cells) and not any("管理員打" in c for c in cells)


def test_xlsx_can_be_checked_by_hand(trip2):
    bot, collect = trip2
    bot.send("宵夜 JPY 1000 我跟阿明分")
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET needs_review=1 WHERE seq_no=5")
    z = zipfile.ZipFile(io.BytesIO(report.render_xlsx(collect())))
    detail, settle = ([{re.match("[A-Z]+", ref)[0]: v for ref, _, v in row} for row in sheet_cells(z, i)] for i in (1, 2))
    head = {v: k for k, v in detail[0].items()}
    assert list(head) == ["編號", "日期", "狀態", "分類", "說明", "商家", "幣別", "金額", "付款人", "還款給", "分攤說明",
                          "Remus 份額", "阿明 份額", "小王 份額", "阿傑 份額",
                          "換算 TWD", "Remus TWD", "阿明 TWD", "小王 TWD", "阿傑 TWD", "修改紀錄"]
    pick = ["金額", "付款人", "還款給", "Remus 份額", "阿明 份額", "小王 份額", "換算 TWD", "Remus TWD", "阿明 TWD"]
    assert [[row.get(head[c]) for c in pick] for row in detail[1:]] == [
        ["3000.00", "Remus", None, "1500.00", "1500.00", None, "3000.00", "1500.00", "1500.00"],
        ["800.00", "阿明", None, "400.00", "400.00", None, "800.00", "400.00", "400.00"],
        ["500.00", "阿明", "Remus", None, None, None, "500.00", None, None],
        ["5200.00", "Remus", None, "2600.00", "2600.00", None, "1086.28", "543.14", "543.14"],
        ["1000.00", "Remus", None, "500.00", "500.00", None, None, None, None]]                  # 待確認：換算留空
    styles = {ref: s for row in sheet_cells(z, 1) for ref, s, _ in row}
    assert [styles[head[c] + "5"] for c in ("金額", "Remus 份額", "換算 TWD", "Remus TWD")] == \
        [str(s) for s in (report.S_INT, report.S_INT, report.S_DEC, report.S_DEC)]                # 拉麵：原幣 JPY、換算 TWD
    rows = [list(r.values()) for r in settle]
    at = rows.index(["全部換成台幣"])
    assert rows[at + 1:at + 7] == [
        ["用的匯率：1 JPY = 0.2089 TWD（管理員設定）"],
        ["成員", "幣別", "付的帳", "還出去", "收到還款", "該負擔", "還要收(+)／付(−)"],
        ["Remus", "TWD", "4086.28", "0.00", "500.00", "2443.14", "1143.14"],
        ["阿明", "TWD", "800.00", "500.00", "0.00", "2443.14", "-1143.14"],
        ["轉帳：付款的人", "幣別", "金額", "收款的人"], ["阿明", "TWD", "1143.00", "Remus"]]
    assert at < rows.index(["各幣別分開付｜TWD"]) < rows.index(["各幣別分開付｜JPY"])
    net = [row[-1] for row in sheet_cells(z, 2)[at + 3:at + 5]]
    assert [s for _, s, _ in net] == [str(report.S_DEC_SIGNED)] * 2                                # 正數也寫 +
    # 標題列篩選：autoFilter 緊接在 sheetData 後面，涵蓋整張明細；只有明細有
    tags = [c.tag.split("}")[1] for c in ET.fromstring(z.read("xl/worksheets/sheet1.xml"))]
    assert tags[-2:] == ["sheetData", "autoFilter"]
    assert ET.fromstring(z.read("xl/worksheets/sheet1.xml")).find("m:autoFilter", NS).get("ref") == "A1:U6"
    assert b"autoFilter" not in z.read("xl/worksheets/sheet2.xml")


def test_xlsx_signed_format():
    assert report._cell("A1", report.Num(114314, "TWD", signed=True)) == '<c r="A1" s="6"><v>1143.14</v></c>'
    assert report._cell("A1", report.Num(-260000, "JPY", signed=True)) == '<c r="A1" s="5"><v>-2600.00</v></c>'
    root = ET.fromstring(report._STYLES)
    fmts = {f.get("numFmtId"): f.get("formatCode") for f in root.iter(f"{{{NS['m']}}}numFmt")}
    xfs = root.find("m:cellXfs", NS)
    assert int(xfs.get("count")) == len(xfs) == 7 and int(root.find("m:numFmts", NS).get("count")) == len(fmts)
    assert [fmts[xfs[i].get("numFmtId")] for i in (report.S_INT_SIGNED, report.S_DEC_SIGNED)] == \
        ["+#,##0;-#,##0;0", "+#,##0.00;-#,##0.00;0.00"]


def test_xlsx_no_conversion_columns_without_merged(booked, client, settings):
    data = report.collect(client.app_state.db, settings, GROUP, trip(booked))
    assert data.snap["merged"] is None and not any("換算" in h for h in report.xlsx_rows(data)[0][0])
