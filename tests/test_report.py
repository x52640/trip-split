"""最終報告（settlement-report §5.6、§5.7a、§8）：report-link 權限、下載連結（過期／偽造／別的 purpose／舊旅程記號
→ 404）、HTML 不含 script 與外部資源、escape、數字跟 settle.derive() 一致、xlsx 結構、忙碌鎖、未啟用可拿／刪除中不可、
收據缺檔與轉檔失敗的退路、結算卡的〔⬇️ 下載報告〕。"""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import re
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
from tests.conftest import GROUP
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
                 "金額從", "Remus", "阿明", "最少轉帳", "沒有收據檔", "旅程"):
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
            assert [x.minor for x in row[2:5]] == [p.outlay, p.owed, p.net]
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
    assert head[:10] == ["編號", "日期", "狀態", "分類", "說明", "商家", "幣別", "金額", "付款人", "分攤說明"]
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

def test_settle_card_has_report_button(booked, settings):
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
