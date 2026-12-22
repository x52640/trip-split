"""示範用的四人日本旅行：把事件送進 bot 真正的處理流程，收集 bot 回覆的 Flex 訊息。

跟測試用同一套假 LINE／假模型（tests/conftest.py 的 FakeLine、FakeExtractor）：
webhook → 事件佇列 → worker → 記帳／結算／設定指令 → reply API（被 FakeLine 攔下）。
只有「讀收據」那一步不呼叫模型，改由 FakeExtractor 回傳 docs/demo/receipts/expected.json 的正確答案；
之後的驗算、寫帳、記帳卡、結算、設定卡都是 app 本身的程式。不連網、不碰 data/。

名字、群組、userId 全是假的。
"""

from __future__ import annotations

import dataclasses
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
DEMO = ROOT / "docs" / "demo"
sys.path.insert(0, str(ROOT))

GROUP_TZ = timezone(timedelta(hours=9))
PEOPLE = (("Uremy", "Remy"), ("Umark", "Mark"), ("Uming", "阿明"), ("Uwang", "小王"))
ADMIN = "Uremy"
BOT_NAME = "Splitty"
TRIP = (date(2026, 11, 20), date(2026, 11, 24))
RATE = "0.21"                 # 1 JPY = 0.21 TWD（管理員手動設定）


def ts(day: int, hh: int, mm: int = 0) -> int:
    return int(datetime(2026, 11, day, hh, mm, tzinfo=GROUP_TZ).timestamp() * 1000)


def expected(file: str) -> dict:
    rows = json.loads((DEMO / "receipts" / "expected.json").read_text(encoding="utf-8"))
    return next(r for r in rows if r["file"] == file)


def settings_for(data_dir: Path):
    from app.config import Settings
    from tests.conftest import GROUP, SECRET
    return Settings(line_channel_secret=SECRET, line_channel_access_token="demo-token",
                    allowed_group_ids=frozenset({GROUP}), data_dir=data_dir, admin_user_ids=frozenset({ADMIN}),
                    settle_flex=True, default_currency="JPY", tz_display="Asia/Tokyo", expected_member_count=4,
                    max_image_bytes=5_000_000,
                    liff_ledger_id="demo-ledger", line_login_channel_id="demo")   # 結算卡有〔網頁帳本〕按鈕


def run(data_dir: Path, log=print) -> dict:
    """跑完整段旅程；回傳 {名稱: bot 回覆的 messages 陣列}，另附 settings。"""
    import httpx
    from fastapi.testclient import TestClient

    from app import group_conf, setup
    from app.db import Database
    from app.fx_rates import FxClient
    from app.line_client import LineClient
    from app.main import create_app
    from tests.conftest import GROUP, Bot, FakeExtractor, FakeFx, FakeLine, image_at, post_events, receipt, result

    settings = settings_for(data_dir)
    line, ext, fx = FakeLine(), FakeExtractor(), FakeFx()
    line.bot_display_name = BOT_NAME
    for uid, name in PEOPLE:
        line.profiles[uid] = name
    app = create_app(settings, LineClient("demo-token", transport=httpx.MockTransport(line.handler)),
                     start_worker=False, extractor=ext, fx=FxClient(transport=httpx.MockTransport(fx.handler)))
    out: dict = {"settings": settings}

    def receipt_of(file: str, **kw) -> dict:
        e = expected(file)
        return receipt(total=e["total"], currency=e["currency"], date=e["date"], subtotal=e["subtotal"],
                       discount=e["discount"], service_charge=e["service_charge"], tax=e["tax"],
                       tax_included=e["tax_included"], **kw)

    with TestClient(app) as c:
        c.app_state = app.state
        bot = Bot(c, line)

        def say(text: str, user: str, day: int, hh: int, mm: int = 0, **kw) -> list[dict]:
            reply = bot.send(text, user=user, ts=ts(day, hh, mm), **kw)
            log(f"  {dict(PEOPLE)[user]}：@{BOT_NAME} {text} → {reply.splitlines()[0] if reply else '（無回覆）'}")
            return line.replies[-1]["messages"]

        def photo(file: str, mid: str, user: str, day: int, hh: int, mm: int) -> None:
            line.image_body = (DEMO / "receipts" / file).read_bytes()
            post_events(c, [image_at("I" + mid, mid, user=user, ts=ts(day, hh, mm))])
            bot.drain()

        for uid, name in PEOPLE:
            say(f"我是 {name}", uid, 20, 9)
        with Database(settings.db_path).write() as conn:      # 旅程日期（等同設定精靈 ② 選的日期）
            group_conf.update(conn, GROUP, trip_start=TRIP[0].isoformat(), trip_end=TRIP[1].isoformat(),
                              retention_until=group_conf.retention_for(TRIP[1], TRIP[0]).isoformat())

        photo("02_jp_izakaya.jpg", "9001", "Uremy", 21, 21, 40)
        ext.results = [result(receipt_of("02_jp_izakaya.jpg", merchant="炉端酒場 いさりび"))]
        out["entry_izakaya"] = say("全部分", "Uremy", 21, 21, 41, quoted="9001")

        say("嵐山小火車 7200 全部分", "Umark", 22, 10)
        photo("03_jp_drugstore_taxfree.jpg", "9002", "Uming", 22, 15, 10)
        ext.results = [result(receipt_of("03_jp_drugstore_taxfree.jpg", merchant="くすりのミナトヤ",
                                         category="shopping"), participants=["m3", "m4"])]
        out["entry_drugstore"] = say("我跟小王分", "Uming", 22, 15, 11, quoted="9002")
        say("章魚燒 2400 全部分", "Uwang", 22, 18)
        say("環球影城門票 39600 全部分", "Umark", 23, 9)
        say("燒肉 26400 全部分", "Uremy", 23, 20)
        say(f"匯率 JPY {RATE}", ADMIN, 24, 10)
        out["settle"] = say("結算", ADMIN, 24, 10, 5)
        worker = app.state.worker                             # 有設定網頁（LIFF）時的設定卡：設定都在網頁裡改
        worker.settings = dataclasses.replace(worker._settings, liff_id="2001234567-AbCdEfGh")
        out["setup"] = say("設定", ADMIN, 24, 11)

    # 第一次設定精靈的 ① 選國家（群組剛啟用、還沒選國家時 bot 送的卡；同 flex_preview --setup country）
    title, lines, actions, opts = setup.country_view(True, None, False)
    out["setup_country"] = [setup.card(title, lines, actions, opts.get("accent", "#111111"),
                                       opts.get("per_row", 2), opts.get("primary", 0), opts.get("note"))]
    return out
