"""多幣別 A 批（地基）：幣別表、依幣別解析金額、零小數分攤、寫入前最後一道驗證、千分位、migration v19。
規格：多幣別規格 §5.1、§5.2、§5.10、§8（原文未收錄在公開版）。"""

from __future__ import annotations

import json
import re
import sqlite3
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from app import currency, db, fx_receipt, fx_rates, ledger
from app.db import MIGRATIONS, MigrationError, connect, migrate
from app.ledger import AmountError, LedgerError, NewExpense

from .conftest import ADMIN

# ---- 幣別表 ----


NO_MEGA = {"INR", "ZAR", "SEK", "NOK", "DKK", "AED", "TRY", "RUB"}       # 兆豐沒有牌價、結算經美金（UB-01）


def test_table_lists_twd_plus_18_mega_cash_currencies():
    assert set(currency.CODES) - NO_MEGA == {"TWD", "USD", "HKD", "GBP", "JPY", "AUD", "CAD", "SGD", "CHF", "THB", "NZD",
                                   "EUR", "KRW", "MYR", "IDR", "PHP", "MOP", "VND", "CNY"}
    assert currency.CODES[:2] == ("MYR", "TWD")
    assert {c for c in currency.CODES if currency.TABLE[c].decimals == 0} == {"JPY", "KRW", "IDR", "VND"}
    assert currency.TABLE["TWD"].decimals == 2 and currency.TABLE["TWD"].mega_code is None
    for c in currency.TABLE.values():
        assert (c.code in c.aliases or c.code == "TRY") and c.name
        if c.code in NO_MEGA:
            assert c.mega_code is None and c.mega_range is None and c.decimals == 2
        elif c.code != "TWD":
            lo, hi = c.mega_range
            assert c.mega_code == c.code and 0 < lo < hi
    assert ledger.CURRENCIES == currency.CODES


def test_aliases_unique_and_cover_existing_spellings():
    from app import text_parser
    seen: dict[str, str] = {}
    for code, aliases in [(c.code, c.aliases) for c in currency.TABLE.values()] + list(currency.UNSUPPORTED.items()):
        for a in aliases:
            assert seen.setdefault(a.upper(), code) == code, a
    # A 批之前各處寫死的寫法（text_parser._CUR／currency_of、_FOREIGN、choices.TYPED、repayment._CUR）都要在表裡；
    # C 批起這些地方直接讀幣別表，這裡把舊清單抄成字面值，確保放開後舊寫法一個都沒少。
    for word in ("RM", "MYR", "TWD", "NTD", "NT$", "NT", "馬幣", "令吉", "台幣", "臺幣", "马币", "新台幣", "新臺幣", "台币"):
        assert currency.from_alias(word) in ("MYR", "TWD"), word
        assert text_parser.currency_of(word) == currency.from_alias(word)
    old_foreign = {"USD": "美金|美元|美幣|USD|US$|U.S.$", "JPY": "日圓|日元|日幣|日币|JPY|円",
                   "SGD": "新幣|新币|新加坡幣|新元|SGD|S$", "THB": "泰銖|泰铢|泰幣|THB|฿", "EUR": "歐元|欧元|EUR|€",
                   "CNY": "人民幣|人民币|RMB|CNY", "HKD": "港幣|港币|港元|港紙|HKD|HK$",
                   "KRW": "韓元|韩元|韓幣|韓圜|KRW|₩", "GBP": "英鎊|英镑|GBP|£", "AUD": "澳幣|澳币|澳元|AUD|A$",
                   "IDR": "印尼盾|IDR", "VND": "越南盾|VND"}
    for code, words in old_foreign.items():
        for word in words.split("|"):
            assert currency.from_alias(word) == code, word
            assert text_parser.currency_of(word) == code, word
    for word in ("MYR", "RM", "馬幣", "令吉", "马币", "TWD", "NT", "NT$", "台幣", "臺幣", "台币"):   # 舊 choices.TYPED
        assert currency.from_alias(word) in ("MYR", "TWD"), word
    for word in re.sub(r"\\", "", "RM|MYR|TWD|NTD|NT$|台幣|臺幣|馬幣|令吉").split("|"):   # commands/repayment._CUR
        assert currency.from_alias(word) in ("MYR", "TWD"), word
    assert currency.from_alias("鎂") == "USD" and currency.from_alias("rm") == "MYR"
    assert currency.from_alias("$") is None and currency.from_alias("¥") is None and currency.from_alias("元") is None
    assert currency.UNSUPPORTED == {}                       # UB-01：原本「已知不支援」的 8 種都支援了，寫法照舊
    assert currency.from_alias("ZAR") == "ZAR" and currency.from_alias("瑞典克朗") == "SEK"
    assert currency.from_alias("TRY") is None and currency.from_alias("MXN") is None


def test_dollar_currencies():
    assert {c for c in currency.CODES if currency.TABLE[c].dollar} == \
        {"USD", "SGD", "HKD", "AUD", "CAD", "NZD", "TWD", "MOP"}


# ---- 解析 ----


@pytest.mark.parametrize("text, code, minor", [
    ("1200", "JPY", 120000), ("1200.00", "JPY", 120000), ("1200.0", "JPY", 120000), ("86.40", "MYR", 8640),
    ("0.01", "TWD", 1), ("100000000", "JPY", 10_000_000_000), ("1000000000", "IDR", 100_000_000_000),
])
def test_parse_by_currency(text, code, minor):
    assert ledger.parse_amount_minor(text, code) == minor


@pytest.mark.parametrize("text, code, err", [
    ("1200.50", "JPY", "no_decimals"), ("0.5", "KRW", "no_decimals"), ("100000001", "JPY", "too_large"),
    ("1000000.01", "TWD", "too_large"), ("1.005", "JPY", "too_many_decimals"),
])
def test_parse_rejects_by_currency(text, code, err):
    with pytest.raises(AmountError) as exc:
        ledger.parse_amount_minor(text, code)
    assert exc.value.code == err


def test_parse_messages_and_signature():
    with pytest.raises(AmountError) as exc:
        ledger.parse_amount_minor("1200.50", "JPY")
    assert exc.value.message == "日圓沒有小數"
    with pytest.raises(TypeError):
        ledger.parse_amount_minor("1", 100_000_000)          # 舊寫法（第二個參數是上限）不能默默當幣別


def test_parse_unknown_currency_is_lenient_within_input_codes():
    """幣別之後才決定：最多兩位小數、上限取所有支援幣別裡最寬的（C 批放開 INPUT_CODES 後＝IDR／KRW／VND 的
    1,000,000,000），寫入時再依選的幣別驗（§5.2；大額 IDR 在幣別確定前不被舊上限擋）。"""
    assert not hasattr(currency, "INPUT_CODES")
    assert currency.max_minor(None, 100_000_000) == max(currency.max_minor(c, 100_000_000)
                                                        for c in currency.CODES) == 100_000_000_000
    assert ledger.parse_amount_minor("1000000", max_minor=100_000_000) == 100_000_000
    assert ledger.parse_amount_minor("2500000", max_minor=100_000_000) == 250_000_000   # 幣別未知：不被 1,000,000.00 擋
    with pytest.raises(AmountError):
        ledger.parse_amount_minor("1000000001", max_minor=100_000_000)
    assert ledger.parse_amount_minor("100.50") == 10050
    assert ledger.parse_amount_minor("1200.50") == 120050             # 幣別未知：小數照收（JPY 寫入時才擋）
    with pytest.raises(AmountError):
        ledger.parse_amount_minor("1.005")
    with pytest.raises(AmountError) as exc:
        ledger.parse_amount_minor("1000000000.01", max_minor=100_000_000)
    assert exc.value.code == "too_large"
    with pytest.raises(AmountError) as exc:                          # 幣別已知 → 該幣別的上限
        ledger.parse_amount_minor("1000000.01", "TWD", max_minor=100_000_000)
    assert exc.value.code == "too_large"


@pytest.mark.parametrize("text, out", [("1,234.50", "1234.50"), ("12,345", "12345"), ("1,000,000", "1000000"),
                                       ("1234", "1234"), ("86.4", "86.4")])
def test_strip_thousands_ok(text, out):
    assert ledger.strip_thousands(text) == out


@pytest.mark.parametrize("text", ["12,50", "1,23", "1234,567", ",123", "1,,000", "1,000,00"])
def test_strip_thousands_rejects(text):
    with pytest.raises(AmountError) as exc:
        ledger.strip_thousands(text)
    assert exc.value.code == "format"


# ---- 顯示 ----


@pytest.mark.parametrize("code, minor, text", [
    ("JPY", 120000, "JPY 1,200"), ("JPY", 50000, "JPY 500"), ("TWD", 123450, "TWD 1,234.50"),
    ("TWD", 99900, "TWD 999.00"), ("MYR", 8640, "MYR 86.40"), ("IDR", 125_000_000_00, "IDR 125,000,000"),
    ("KRW", -3_300_000, "KRW -33,000"), ("TWD", -123456789, "TWD -1,234,567.89"), ("JPY", 12345, "JPY 123.45"),
])
def test_format_money(code, minor, text):
    assert ledger.format_money(code, minor) == text
    assert currency.format_amount(code, minor) == text.split(" ", 1)[1]


# ---- 分攤 ----


def test_zero_decimal_split_equal():
    assert ledger.split_equal(100000, [1, 2, 3], 1, "JPY") == [(1, 33400), (2, 33300), (3, 33300)]
    assert ledger.split_equal(100000, [1, 2, 3], 1) == [(1, 33334), (2, 33333), (3, 33333)]      # TWD/MYR 照舊
    assert ledger.split_equal(10000, [3, 1, 2], 2, "TWD") == [(2, 3334), (1, 3333), (3, 3333)]


def test_zero_decimal_split_weighted_and_compute_shares():
    shares = ledger.split_weighted(100000, [1, 2, 3], 1, {2: 2}, "JPY")       # 1000 日圓：1:2:1
    assert dict(shares) == {1: 25000, 2: 50000, 3: 25000}
    shares = ledger.split_weighted(100000, [1, 2, 3, 4], 1, {2: 2}, "KRW")
    assert sum(v for _, v in shares) == 100000 and all(v % 100 == 0 for _, v in shares)
    split = ledger.make_split([(30000, [2])], [1, 3, 4], {3: 2})
    out = ledger.compute_shares(100100, [1, 2, 3, 4], 1, split, "JPY")       # 1001 日圓，阿明 300，剩 701 按 1:2:1
    assert sum(v for _, v in out) == 100100 and all(v % 100 == 0 for _, v in out) and dict(out)[2] == 30000
    per = ledger.make_split([(50000, [2, 3], True, {3: 2})], [1])
    assert dict(ledger.compute_shares(200000, [1, 2, 3], 1, per, "JPY")) == {1: 50000, 2: 50000, 3: 100000}


def test_zero_decimal_split_rejects_fractions():
    with pytest.raises(LedgerError):
        ledger.split_equal(10050, [1, 2], 1, "JPY")
    with pytest.raises(LedgerError):
        ledger.compute_shares(100000, [1, 2], 1, ledger.make_split([(3050, [2])], [1]), "JPY")


def test_allocate_and_round_to_unit_helpers():
    assert ledger.allocate(100000, [1, 1, 1], 100) == [33400, 33300, 33300]
    assert ledger.allocate(10000, [1, 1, 1]) == [3334, 3333, 3333]
    assert ledger.round_to_unit(Decimal("12350"), "JPY") == 12400
    assert ledger.round_to_unit(Decimal("12349.9"), "JPY") == 12300
    assert ledger.round_to_unit(Decimal("12349.5"), "TWD") == 12350


# ---- 寫入前最後一道驗證（直接用 ledger，跟入口無關）----


@pytest.fixture
def conn(tmp_path: Path):
    path = tmp_path / "ledger.db"
    migrate(path)
    c = connect(path)
    c.execute("INSERT INTO groups (group_id, created_at) VALUES ('G', 'x')")
    for i, n in enumerate(("Remus", "阿明", "小王"), 1):
        c.execute("INSERT INTO members (member_id, group_id, line_user_id, display_name, registered, active) "
                  "VALUES (?, 'G', ?, ?, 1, 1)", (i, f"U{i}", n))
    for e in ("E1", "E2", "E3", "E4"):
        c.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                  "first_received_at, state, updated_at) VALUES (?, 'G', 't', '{}', 'x', 'x', 'completed', 'x')",
                  (e,))
    yield c
    c.close()


def _item(amount, cur, split=None, ids=(1, 2, 3), idx=0, **kw):
    return NewExpense(1, list(ids), amount, cur, "2027-01-10", "text", idx, split=split, **kw)


def _row(c, seq):
    return ledger.expense_by_seq(c, "G", seq)


def test_create_jpy_records_unit_shares(conn):
    seq = ledger.create_expense(conn, "G", "E1", "U1", _item(100000, "JPY"))
    shares = dict(conn.execute("SELECT member_id, share_minor FROM expense_shares").fetchall())
    assert shares == {1: 33400, 2: 33300, 3: 33300} and _row(conn, seq)["currency"] == "JPY"


def test_create_rejects_unsupported_and_fraction(conn):
    with pytest.raises(LedgerError, match="不支援的幣別 MXN"):
        ledger.create_expense(conn, "G", "E1", "U1", _item(10000, "MXN"))
    with pytest.raises(LedgerError, match="日圓沒有小數"):             # 按鈕選 JPY 時金額有小數
        ledger.create_expense(conn, "G", "E1", "U1", _item(10050, "JPY"))


def test_create_rejects_per_member_fraction_jpy(conn):
    split = ledger.make_split([(50, [2, 3], True)], [1])                  # 每人 0.50
    with pytest.raises(LedgerError, match="每人金額 0.50 有小數"):
        ledger.create_expense(conn, "G", "E1", "U1", _item(10000, "JPY", split))


def test_create_rejects_over_currency_cap(conn):
    """清單合併／LIFF／任何入口的總額都被同一道擋：2 位小數幣別用 Settings 的上限。"""
    with pytest.raises(LedgerError, match="金額超過上限"):
        ledger.create_expense(conn, "G", "E1", "U1", _item(100_000_001, "TWD"))
    with pytest.raises(LedgerError, match="金額超過上限"):
        ledger.create_expense(conn, "G", "E1", "U1", _item(5_000_00, "TWD"), max_amount_minor=4_000_00)
    seq = ledger.create_expense(conn, "G", "E1", "U1", _item(500_000_000_00, "IDR"))     # 5 億印尼盾 OK
    assert _row(conn, seq)["amount_minor"] == 500_000_000_00
    with pytest.raises(LedgerError, match="IDR 每筆最多 IDR 1,000,000,000"):
        ledger.create_expense(conn, "G", "E2", "U1", _item(1_000_000_001_00, "IDR"))


def test_update_currency_to_jpy_with_decimals_teaches_fix(conn):
    seq = ledger.create_expense(conn, "G", "E1", "U1", _item(10050, "TWD"))
    with pytest.raises(LedgerError) as exc:
        ledger.update_expense(conn, "G", "E2", "U1", _row(conn, seq), {"currency": "JPY"})
    assert str(exc.value) == f"#{seq} 是 100.50，日圓沒有小數；改成 JPY 要一起改金額：改 #{seq} 金額 JPY 101"
    after = ledger.update_expense(conn, "G", "E2", "U1", _row(conn, seq), {"currency": "JPY", "amount_minor": 10100})
    assert after["currency"] == "JPY" and sum(v for _, v in after["shares"]) == 10100
    assert all(v % 100 == 0 for _, v in after["shares"])


def test_update_custom_split_fraction_to_jpy_blocked(conn):
    split = ledger.make_split([(3050, [2])], [1, 3])                       # 阿明指定 30.50
    seq = ledger.create_expense(conn, "G", "E1", "U1", _item(10000, "TWD", split))
    with pytest.raises(LedgerError, match=f"#{seq} 指定的金額 30.50 有小數，日圓沒有小數"):
        ledger.update_expense(conn, "G", "E2", "U1", _row(conn, seq), {"currency": "JPY"})
    assert _row(conn, seq)["currency"] == "TWD"


def test_update_amount_over_cap_blocked(conn):
    seq = ledger.create_expense(conn, "G", "E1", "U1", _item(10000, "JPY"))
    with pytest.raises(LedgerError, match="金額超過上限"):
        ledger.update_expense(conn, "G", "E2", "U1", _row(conn, seq), {"amount_minor": 100_000_001_00})


def test_create_unchanged_for_twd_myr(conn):
    seq = ledger.create_expense(conn, "G", "E1", "U1", _item(10000, "MYR"))
    assert sorted(r[0] for r in conn.execute("SELECT share_minor FROM expense_shares")) == [3333, 3333, 3334]
    assert seq == 1


# ---- 入口：還款、改金額的千分位格式 ----


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def test_repay_bad_thousands_is_amount_error(ready):
    out = ready.send("還款 我 給 阿明 12,50")
    assert out.startswith("金額格式不正確")
    assert ready.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert "已登記" in ready.send("還款 我 給 阿明 1,250")
    assert ready.rows("SELECT amount_minor FROM expenses")[0][0] == 125000


def test_edit_amount_bad_thousands_is_amount_error(ready):
    ready.send("晚餐 100 我跟阿明分")
    out = ready.send("改 #1 金額 12,50")
    assert "金額格式不正確" in out
    assert ready.rows("SELECT amount_minor FROM expenses")[0][0] == 10000
    ready.send("改 #1 金額 1,250.50")
    assert ready.rows("SELECT amount_minor FROM expenses")[0][0] == 125050


# ---- 匯率表：get_fx／set_fx 改讀寫 fx_rates_set (MYR, TWD) ----


def test_set_fx_writes_rates_set_not_groups(ready):
    assert "1 MYR = 7.05 TWD" in ready.send("匯率 7.05", user=ADMIN)
    assert ready.rows("SELECT code, base, num, den FROM fx_rates_set")[0][:] == ("MYR", "TWD", "7.05", "1")
    assert ready.rows("SELECT fx_rate FROM groups")[0][0] is None
    with ready.db() as c:
        assert ledger.get_fx(c, ready.rows("SELECT group_id FROM groups")[0][0]) == Decimal("7.05")


# ---- migration v19 ----


def _v18_db(tmp_path: Path) -> Path:
    """v18 資料庫：份額、圖片、audit、還款、指定金額與份數分攤、換匯收據、群組設定（owner／共同管理員／原幣分開）、
    groups.fx_rate、兆豐牌價。"""
    path = tmp_path / "v18.db"
    c = connect(path)
    for step in MIGRATIONS[:18]:
        if callable(step):
            step(c)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    c.execute(stmt)
    c.execute("PRAGMA user_version = 18")
    c.execute("INSERT INTO groups (group_id, name, fx_rate, roster_ready, ledger_version, created_at) "
              "VALUES ('G', '旅行', '8.4746', 1, 7, 'x')")
    c.execute("INSERT INTO groups (group_id, created_at) VALUES ('H', 'y')")
    c.execute("INSERT INTO groups (group_id, fx_rate, created_at) VALUES ('K', '', 'z')")
    for i, n in enumerate(("Remus", "阿明", "小王"), 1):
        c.execute("INSERT INTO members (member_id, group_id, line_user_id, display_name, nickname, registered, "
                  "active) VALUES (?, 'G', ?, ?, ?, 1, 1)", (i, f"U{i}", n, n))
    c.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
              "first_received_at, state, updated_at) VALUES ('E', 'G', 't', '{}', 'x', 'x', 'completed', 'x')")

    def exp(eid, seq, amount, cur, payer, shares, kind="expense", split=None, status="active"):
        c.execute("INSERT INTO expenses (expense_id, group_id, seq_no, payer_member_id, amount_minor, currency, "
                  "merchant, description, category, occurred_on, source, source_event_id, source_item_index, "
                  "raw_extraction, needs_review, status, created_by, created_at, updated_at, kind, split_spec) "
                  "VALUES (?, 'G', ?, ?, ?, ?, 'M', 'd', 'food', '2027-01-09', 'text', 'E', ?, '{}', 0, ?, 'U1', "
                  "'c', 'u', ?, ?)", (eid, seq, payer, amount, cur, seq, status, kind,
                                      json.dumps(split) if split else None))
        c.executemany("INSERT INTO expense_shares (expense_id, member_id, share_minor) VALUES (?, ?, ?)",
                      [(eid, m, v) for m, v in shares])
    exp(11, 1, 10000, "MYR", 1, [(1, 3334), (2, 3333), (3, 3333)])
    exp(12, 2, 30000, "TWD", 2, [(1, 10000), (2, 10000), (3, 10000)],
        split={"portions": [{"amount": 10000, "members": [1]}], "rest": [2, 3]})
    exp(13, 3, 40000, "MYR", 1, [(1, 10000), (2, 20000), (3, 10000)],
        split={"portions": [], "rest": [1, 2, 3], "rest_weights": {"2": 2}})
    exp(14, 4, 5000, "TWD", 2, [(1, 5000)], kind="repayment")
    exp(15, 5, 1234, "MYR", 3, [(3, 1234)], status="deleted")
    c.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, event_at, received_at, "
              "expense_id) VALUES ('m1', 'G', 'U1', 'p', 'image/jpeg', 'x', 'x', 11)")
    c.execute("INSERT INTO audit_log (group_id, expense_id, source_event_id, action, by_user, before_json, "
              "after_json, at) VALUES ('G', 11, 'E', 'create', 'U1', NULL, '{}', 'x')")
    c.execute("INSERT INTO fx_quotes (quote_id, group_id, source_message_id, twd_minor, myr_minor, rate, merchant, "
              "created_by, source_event_id, at) VALUES (5, 'G', 'fx1', 1000000, 118000, '8.4746', '換匯店', 'U2', "
              "'E', 't')")
    c.execute("INSERT INTO group_settings (group_id, enabled, country, currency, tz, trip_start, trip_end, "
              "expected_members, retention_until, settle_mentions, co_admin_user_ids, setup_step, enabled_at, "
              "updated_at, settle_currency, owner_user_id) VALUES ('G', 1, 'MY', 'MYR', 'Asia/Kuala_Lumpur', "
              "'2027-01-01', '2027-01-12', 3, '2027-02-02', 1, '[\"Uco\"]', 'done', 'e', 'u', 'original', 'Uhost')")
    c.execute("INSERT INTO group_settings (group_id, updated_at) VALUES ('H', 'u')")
    c.execute("INSERT INTO fx_live_quotes (code, cash_buy, cash_sell, quoted_at, fetched_at) "
              "VALUES ('MYR', '6.715', '8.486', '2026-12-17 09:00', '2026-12-17T01:00:00.000Z')")
    c.close()
    return path


_SAME_TABLES = ("groups", "members", "event_jobs", "expense_shares", "images", "audit_log", "bot_messages",
                "pending_choices", "learned_phrases", "learned_messages", "clarify_messages", "hosts",
                "host_requests", "host_invites", "host_audit", "llm_route", "llm_slots")


def _dump(c, table):
    return [tuple(r) for r in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def _cols(c, table):
    return [(r["name"], r["type"], r["notnull"], r["dflt_value"], r["pk"]) for r in c.execute(f"PRAGMA table_info({table})")]


def _fks(c, table):
    return sorted(tuple(r)[2:5] for r in c.execute(f"PRAGMA foreign_key_list({table})"))


def _indexes(c, table):
    out = []
    for r in c.execute(f"PRAGMA index_list({table})"):
        cols = [x["name"] for x in c.execute(f"PRAGMA index_info('{r['name']}')")]
        out.append((r["unique"], r["origin"], tuple(cols)) + ((r["name"],) if r["origin"] == "c" else ()))
    return sorted(out)


def test_migration_v19_keeps_every_row_and_schema(tmp_path: Path):
    path = _v18_db(tmp_path)
    with connect(path) as c:
        before = {t: _dump(c, t) for t in _SAME_TABLES + ("expenses", "group_settings", "fx_live_quotes")}
        schema = {t: (_cols(c, t), _fks(c, t), _indexes(c, t)) for t in ("expenses", "group_settings")}
        fx_before = _dump(c, "fx_quotes")
    assert migrate(path) == len(MIGRATIONS)
    with connect(path) as c:
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1               # 平常連線照舊 ON
        # v20 在 group_settings 尾端加了 suspended_at、suspend_prev_enabled（舊列都是 NULL）；
        # v21 再加 trip_started_at（＝enabled_at）、delete_extended（0）與 5 個 NULL 欄，groups 加 trip_ref（'legacy'）。
        # v22 在 members 尾端加 kind（'line'）、in_default（1）、caretaker_id（NULL）、settle_joint（0）、claim_info（NULL）；
        # v23 再加 settle_group（NULL）、settle_rev（0）；v24 再加 remit_bank、remit_account（NULL）。
        # 比對時去掉尾端（值另外驗）
        v20 = {"group_settings": 9, "groups": 1, "members": 9}
        for t in _SAME_TABLES + ("expenses", "group_settings"):
            rows = _dump(c, t)
            if t == "group_settings":
                assert c.execute("SELECT COUNT(*) FROM group_settings "
                                 "WHERE trip_started_at IS NOT enabled_at").fetchone()[0] == 0
                assert all(r[-9:-7] == (None, None) and r[-6:] == (0, None, None, None, None, None) for r in rows)
            elif t == "groups":
                assert all(r[-1] == "legacy" for r in rows)
            elif t == "members":
                assert rows and all(r[-9:] == ("line", 1, None, 0, None, None, 0, None, None) for r in rows)
            if t in v20:
                rows = [r[:-v20[t]] for r in rows]
            assert rows == before[t], t                                          # 逐列相同（含原 id）
        for t in ("expenses", "group_settings"):
            cols = _cols(c, t)[:-v20[t]] if t in v20 else _cols(c, t)
            assert (cols, _fks(c, t), _indexes(c, t)) == schema[t], t            # 欄位、DEFAULT、外鍵、UNIQUE、索引
        sql = {r["name"]: r["sql"] for r in c.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")}
        assert "'MYR','TWD'" not in sql["expenses"] and "('MY','TW')" not in sql["group_settings"]
        assert "CHECK (kind IN ('expense','repayment'))" in sql["expenses"]
        assert not any("_v19" in s for s in sql.values()) and not any("_v19" in n for n in sql)
        # fx_live_quotes：舊列原樣＋batch＝fetched_at
        live = _dump(c, "fx_live_quotes")
        assert [r[:5] for r in live] == before["fx_live_quotes"] and live[0][5] == "2026-12-17T01:00:00.000Z"
        # fx_quotes：(MYR, myr_minor, TWD, twd_minor, paid NULL, rate 照舊, excluded 0)，其他欄位照舊
        (old,) = fx_before
        q = c.execute("SELECT * FROM fx_quotes").fetchone()
        assert (q["quote_id"], q["group_id"], q["source_message_id"], q["cur1"], q["cur1_minor"], q["cur2"],
                q["cur2_minor"], q["paid_code"], q["rate"], q["excluded"], q["merchant"], q["created_by"],
                q["source_event_id"], q["at"]) == \
            (5, "G", "fx1", "MYR", 118000, "TWD", 1000000, None, "8.4746", 0, "換匯店", "U2", "E", "t")
        assert old[3:5] == (1000000, 118000)
        # groups.fx_rate → fx_rates_set (MYR, TWD)；空字串、NULL 不搬
        assert [tuple(r)[:6] for r in c.execute("SELECT * FROM fx_rates_set")] == \
            [("G", "MYR", "TWD", "8.4746", "1", "migration")]
        assert ledger.get_fx(c, "G") == Decimal("8.4746") and ledger.get_fx(c, "H") is None
        avg = fx_receipt.average(c, "G", "MYR", "TWD")                  # B 批：平均改用原始總額（不先捨入）
        assert (avg.n, avg.rate) == (1, Fraction(1000000, 118000))
    assert migrate(path) == len(MIGRATIONS)                                      # 重跑不動


def test_after_v19_can_record_jpy_set_japan_and_settle_jpy(tmp_path: Path):
    path = _v18_db(tmp_path)
    migrate(path)
    with connect(path) as c:
        c.execute("BEGIN IMMEDIATE")
        item = NewExpense(1, [1, 2, 3], 100000, "JPY", "2027-01-10", "text", 0)
        seq = ledger.create_expense(c, "G", "E", "U1", NewExpense(**{**item.__dict__, "source_item_index": 99}))
        c.execute("UPDATE group_settings SET country='JP', currency='JPY', tz='Asia/Tokyo', settle_currency='JPY' "
                  "WHERE group_id='G'")
        c.execute("COMMIT")
        assert ledger.expense_by_seq(c, "G", seq)["currency"] == "JPY"
        assert tuple(c.execute("SELECT country, currency, settle_currency FROM group_settings WHERE group_id='G'")
                     .fetchone()) == ("JP", "JPY", "JPY")
        for sql in ("UPDATE expenses SET currency='jpy' WHERE seq_no=1",
                    "UPDATE group_settings SET currency='JP¥' WHERE group_id='G'",
                    "UPDATE group_settings SET settle_currency='Original' WHERE group_id='G'",
                    "INSERT INTO fx_quotes (group_id, source_message_id, cur1, cur1_minor, cur2, cur2_minor, rate, "
                    "created_by, source_event_id, at) VALUES ('G', 'z', 'TWD', 1, 'MYR', 1, '1', 'U', 'E', 't')",
                    "INSERT INTO fx_rates_set VALUES ('G', 'TWD', 'TWD', '1', '1', 'U', 't')"):
            with pytest.raises(sqlite3.IntegrityError):
                c.execute(sql)


def test_fx_receipt_and_live_quotes_use_new_columns(tmp_path: Path):
    path = tmp_path / "x.db"
    migrate(path)
    with connect(path) as c:
        c.execute("INSERT INTO groups (group_id, created_at) VALUES ('G', 'x')")
        c.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                  "first_received_at, state, updated_at) VALUES ('E', 'G', 't', '{}', 'x', 'x', 'completed', 'x')")
        calc = fx_receipt.FxCalc("MYR", "TWD", Fraction(1000000, 118000), 118000, 1000000, "TWD", None, None, None, "店")
        assert fx_receipt.save(c, "G", "m1", calc, "U1", "E") is True
        assert fx_receipt.save(c, "G", "m1", calc, "U1", "E") is False             # 同一張圖不重複
        row = c.execute("SELECT cur1, cur1_minor, cur2, cur2_minor, paid_code, excluded FROM fx_quotes").fetchone()
        assert tuple(row) == ("MYR", 118000, "TWD", 1000000, "TWD", 0)
        c.execute("INSERT INTO fx_quotes (group_id, source_message_id, cur1, cur1_minor, cur2, cur2_minor, rate, "
                  "excluded, created_by, source_event_id, at) VALUES ('G', 'm2', 'MYR', 100, 'TWD', 99999, '999', "
                  "1, 'U', 'E', 't')")
        assert fx_receipt.average(c, "G", "MYR", "TWD") == fx_receipt.Avg("MYR", "TWD", 1, 118000, 1000000)   # excluded 不列入
        q = fx_rates.Quote("MYR", Decimal("6.715"), Decimal("8.486"), "2026-12-17 09:00")
        fx_rates.save_quotes(c, {"MYR": q}, "2026-12-17T01:00:00.000Z")
        fx_rates.save_quotes(c, {"JPY": fx_rates.Quote("JPY", Decimal("0.19"), Decimal("0.21"), "t")}, "f2", "b2")
        assert [tuple(r) for r in c.execute("SELECT code, batch FROM fx_live_quotes ORDER BY code")] == \
            [("JPY", "b2"), ("MYR", "2026-12-17T01:00:00.000Z")]


def test_migration_rolls_back_when_foreign_key_check_fails(tmp_path: Path):
    path = _v18_db(tmp_path)
    c = connect(path)
    c.execute("PRAGMA foreign_keys = OFF")
    c.execute("INSERT INTO expense_shares (expense_id, member_id, share_minor) VALUES (999, 1, 1)")   # 孤兒份額
    c.close()
    with pytest.raises(MigrationError):
        migrate(path)
    with connect(path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 18
        assert "'MYR','TWD'" in c.execute("SELECT sql FROM sqlite_master WHERE name='expenses'").fetchone()[0]
        assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='fx_rates_set'").fetchone()[0] == 0
    assert db.MIGRATIONS[18] is db.schema_v19


def test_admin_rate_group_settles_identically_after_v19(tmp_path: Path):
    """正式群組型態（MYR 帳＋groups.fx_rate＋結算 TWD）：升級前後推演逐分相同（§5.9）。"""
    from app import settle as st
    path = _v18_db(tmp_path)
    with connect(path) as c:
        rate = Decimal(c.execute("SELECT fx_rate FROM groups WHERE group_id='G'").fetchone()[0])
        before = st.derive(ledger.settle_expenses(c, "G"), rate)
    migrate(path)
    with connect(path) as c:
        after = st.derive(ledger.settle_expenses(c, "G"), ledger.get_fx(c, "G"))
    assert repr(after) == repr(before)


# ---- Codex review 第 1 次的修正 ----


def test_config_default_currency_limited_to_input_codes_until_settle_batch():
    """C 批起 DEFAULT_CURRENCY 收整張幣別表（B 批已能換算任何幣別）；不支援或格式不對照樣擋。"""
    from app.config import _currency
    assert _currency("twd") == "TWD" and _currency("JPY") == "JPY"
    for bad in ("MXN", "XXX", ""):
        with pytest.raises(ValueError, match="支援的幣別"):
            _currency(bad)


def test_line_items_use_decided_currency_cap():
    """收據幣別已決定：每列照該幣別上限解析；有一列超過 → None（退回收據總額，不給一定失敗的合併／分開）。"""
    from types import SimpleNamespace

    from app.config import Settings
    from app.entries.commit import _line_items
    from app.extractor import parse_result

    from .conftest import receipt, result
    items = [{"date": "2023-11-14", "merchant": "A", "amount": "2000000"},
             {"date": "2023-11-13", "merchant": "B", "amount": "50"}]
    r = parse_result(result(receipt(total=None, currency="TWD", line_items=items)), 1).receipts[0]
    s = Settings("sec", "tok", frozenset(), Path("/nonexistent"))
    ctx = SimpleNamespace(event_at="2023-11-14T12:00:00.000Z", said_at=None)
    assert _line_items(s, ctx, r, "TWD") is None
    # 幣別未決定：上限取所有幣別裡最寬的（C 批起是 IDR 等的 1,000,000,000）→ 照收，等選了幣別、寫入時再驗
    assert [x["amount_minor"] for x in _line_items(s, ctx, r)] == [200000000, 5000]
    huge = parse_result(result(receipt(total=None, currency="TWD", line_items=[
        {**items[0], "amount": "1000000001"}, items[1]])), 1).receipts[0]
    assert _line_items(s, ctx, huge) is None
    ok = parse_result(result(receipt(total=None, currency="TWD", line_items=[
        {**items[0], "amount": "200"}, items[1]])), 1).receipts[0]
    assert [x["amount_minor"] for x in _line_items(s, ctx, ok, "TWD")] == [20000, 5000]


def test_natural_repay_over_cap_is_amount_error_without_card(ready, fake_extractor, fake_line):
    from .conftest import intent
    fake_extractor.text_results = [intent("repay", amount="2000000", payer="m2", participants=["m1"])]
    out = ready.send("阿明給了我 2000000")
    assert out == "金額超過上限"
    assert ready.rows("SELECT COUNT(*) FROM pending_choices WHERE state='open'")[0][0] == 0
    assert ready.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0


def test_quoted_image_with_written_currency_over_cap_is_amount_error(ready, fake_extractor):
    from .conftest import image_at, post_events
    post_events(ready.client, [image_at("I900", "900")])
    ready.drain()
    from .conftest import receipt, result
    fake_extractor.results = [result(receipt(), total_override={"amount": "2000000", "amount_text": None})]
    out = ready.send("金額 TWD 2000000 全部分", quoted="900")
    assert out == "金額超過上限"                                       # 讀圖模型讀成實付總額，照原文的 TWD 驗
    assert ready.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0


def test_text_expense_over_cap_is_amount_error_before_asking(ready, fake_extractor):
    from .conftest import intent
    fake_extractor.text_results = [intent("expense", amount="2000000", description="晚餐")]
    out = ready.send("晚餐 2000000 TWD")
    assert out == "金額超過上限"
    assert ready.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert ready.rows("SELECT COUNT(*) FROM pending_choices WHERE state='open'")[0][0] == 0
