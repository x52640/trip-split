"""問句式查帳：花了多少（spending）、某人收付（personal）、待確認（pending）；全部唯讀、Flex。"""

from __future__ import annotations

import dataclasses
from datetime import date
from pathlib import Path

import pytest

from app import settle as st
from app import summary
from app.extractor.base import ExtractorError, parse_text_intent

from .conftest import GROUP, intent
from .test_flex import buttons, valid
from .test_choices_flex import tap


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def trip(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    bot.send("晚餐 1200 全部分")                         # Remus 付，food
    bot.send("Grab 400 全部分", user="Uming")            # 阿明 付，transport
    bot.send("飯店 2000 全部分", user="Uwang")           # 小王 付，lodging
    return bot


def q(view, **kw) -> dict:
    return {**intent("query"), "view": view, "date_scope": kw.get("scope"), "category": kw.get("category"),
            "person": kw.get("person")}


def ask(bot, fake_extractor, view, text="帳現在怎樣呢", user="Uuser1", **kw) -> str:
    fake_extractor.text_results = [q(view, **kw)]
    return bot.send(text, user=user)


def card(fake_line):
    msg = fake_line.replies[-1]["messages"][0]
    valid(msg)
    return msg


def test_spending_totals_categories_people(trip, fake_extractor, fake_line):
    out = ask(trip, fake_extractor, "spending", "現在花了多少錢？")
    assert "MYR 3,600.00" in out
    for line in ("🍜 吃喝 1,200.00", "🚕 交通 400.00", "🏨 住宿 2,000.00",
                 "Remus：消費 900.00｜墊付 1,200.00", "阿傑：消費 900.00｜墊付 0.00"):
        assert line in out
    bars = [n for n in _walk(card(fake_line)) if n.get("width", "").endswith("%")]
    assert len(bars) == 3 and "56%" in {b["width"] for b in bars}          # 住宿 2000/3600


def test_spending_category_and_scope_filters(trip, fake_extractor):
    out = ask(trip, fake_extractor, "spending", "吃的花了多少", category="food")
    assert "MYR 1,200.00" in out and "吃喝" in out.split("\n")[0]
    assert "沒有已確認的消費" in ask(trip, fake_extractor, "spending", "昨天花了多少", scope="yesterday")
    assert "MYR 3,600.00" in ask(trip, fake_extractor, "spending", "今天花了多少", scope="today")


def test_spending_excludes_pending_and_repayments(trip, fake_extractor):
    trip.rows("UPDATE expenses SET needs_review=1 WHERE seq_no=3")
    trip.send("還款 我 給 小王 100")
    out = ask(trip, fake_extractor, "spending")
    assert "MYR 1,600.00" in out and "另有 1 筆待確認（MYR 2,000.00）未計入" in out


def test_personal_matches_settle(trip, fake_extractor, fake_line):
    out = ask(trip, fake_extractor, "personal", "我要收或付多少錢？", person="m1")
    from app import ledger
    with trip.db() as conn:
        conn.row_factory = __import__("sqlite3").Row
        derivs, _ = st.derive(ledger.settle_expenses(conn, GROUP))
    assert derivs[0].balances[1] == 30000 and "要收 MYR 300.00" in out
    mine = [f"{a}→{b} {v}" for a, b, v in derivs[0].transfers if 1 in (a, b)]
    assert out.count("給 你") == len(mine) >= 1
    assert "消費 900.00｜墊付 1,200.00" in out
    msg = card(fake_line)
    assert any(b["action"]["data"] == "cmd=settle" for b in buttons(msg))
    big = [n for n in _walk(msg) if n.get("size") == "xl"]
    assert big[0]["text"] == "要收 MYR 300.00" and big[0]["color"] == "#1DB446"


def test_personal_other_member_and_payer_side(trip, fake_extractor):
    out = ask(trip, fake_extractor, "personal", "阿明花了多少", person="m2")
    assert out.startswith("🧾 阿明 的收付") and "要付 MYR 500.00" in out and "你" not in out
    out = ask(trip, fake_extractor, "personal", "我欠誰錢嗎", user="Ujie", person="m4")
    assert "要付 MYR 900.00" in out and "你 要轉" in out


def test_personal_unknown_person_is_unclear(trip, fake_extractor):
    assert "要這樣" not in ask(trip, fake_extractor, "personal", person="m99")


def test_pending_list_and_confirm_button(trip, fake_extractor, fake_line):
    trip.rows("UPDATE expenses SET needs_review=1 WHERE seq_no IN (1,2)")
    out = ask(trip, fake_extractor, "pending", "還有哪些帳沒確認")
    assert out.startswith("⚠ 待確認 2 筆") and "#1" in out and "#2" in out
    data = [b["action"]["data"] for b in buttons(card(fake_line))]
    assert data == [f"cmd=confirm&seq=1&tr={trip.tr}", f"cmd=confirm&seq=2&tr={trip.tr}"]
    tap(trip, data[0])
    assert trip.rows("SELECT needs_review FROM expenses WHERE seq_no=1")[0][0] == 0
    assert "沒有待確認" in ask(trip, fake_extractor, "pending") or "待確認 1 筆" in trip.line.texts()[-1]


def test_pending_cap(trip, fake_extractor, fake_line):
    for i in range(12):
        trip.send(f"水果 {10 + i} 全部分")
    trip.rows("UPDATE expenses SET needs_review=1")
    out = ask(trip, fake_extractor, "pending")
    assert "待確認 15 筆" in out and "還有 5 筆" in out
    assert len(buttons(card(fake_line))) == 10


def test_list_view_still_details(trip, fake_extractor):
    fake_extractor.text_results = [{**q("list", scope="today"), "query": "today"}]
    assert "明細" in trip.send("今天記了什麼")


def test_unregistered_refused(trip, fake_extractor):
    assert "我是" in ask(trip, fake_extractor, "spending", user="Ustranger")


def test_schema_validation():
    ok = parse_text_intent(q("personal", scope="2026-12-01..2026-12-05", category="food", person="m2"))
    assert (ok.view, ok.date_scope, ok.category, ok.person_key) == ("personal", "2026-12-01..2026-12-05", "food", "m2")
    assert parse_text_intent(intent("query", query="all")).view == "list"     # 舊輸出相容
    for bad in ({"view": "secret"}, {"category": "drugs"}, {"person": "Uxx"}, {"date_scope": "last week"}):
        with pytest.raises(ExtractorError):
            parse_text_intent({**q("spending"), **bad})


def test_scope_and_category_helpers():
    today = date(2026, 12, 8)
    assert summary.scope_of("yesterday", today).start == "2026-12-07"
    s = summary.scope_of("2026-12-05..2026-12-01", today)
    assert (s.start, s.end) == ("2026-12-01", "2026-12-05") and s.has("2026-12-03") and not s.has("2026-12-06")
    assert summary.scope_of("2026-13-01", today) is None
    cat = {d: summary.category_of({"category": None, "description": d, "merchant": None})
           for d in ("晚餐", "Grab 去機場", "機票", "雙子星塔門票", "飯店", "伴手禮", "SIM 卡")}
    assert cat == {"晚餐": "food", "Grab 去機場": "transport", "機票": "transport", "雙子星塔門票": "ticket",
                   "飯店": "lodging", "伴手禮": "shopping", "SIM 卡": "other"}
    assert summary.category_of({"category": "ticket", "description": "晚餐", "merchant": None}) == "ticket"


def test_prompt_routes_owner_questions():
    p = Path("app/extractor/prompt_text.md").read_text()
    for s in ("花了多少", "要怎麼分攤", "目前帳務", "我欠誰錢嗎", "今天花了多少", "我總共花了多少",
              "吃的花了多少", "還有哪些帳沒確認", "記了什麼", "大家花費平均嗎", "我要收或付多少錢", "阿明花了多少"):
        assert s in p, s


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)
