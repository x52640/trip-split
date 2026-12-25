"""圖上沒印總額的收據（載具截圖…）：再讀一次品項，加總當總額記帳，標待確認，也能逐項分。

名單（setup_roster）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認。
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

import app.worker as worker_mod
from app.extractor import ExtractorError, Receipt
from app.extractor.claude_cli import build_receipt_followup_message
from app.extractor.items import MAX_ITEMS, parse_items_result, sum_items
from app.extractor.models import CommandConstraints
from tests.conftest import receipt, result
from tests.items_util import exp, items_read, page, shares
from tests.test_image_queue import open_q, press, recent
from tests.test_items_button import cards, items_uri
from tests.test_liff import make_app, settings, verifier  # noqa: F401
from tests.test_liff_items import picks_of, send
from tests.test_quote_receipt_split import NONE_LEFT, portion, quote, rest
from tests.test_receipt_ask_card import follow, long_press

# 擁有者 2026-12-25 的載具截圖：9 樣 887、折讓 91
NINE = tuple((f"品項{k}", a) for k, a in enumerate(
    ("120", "85", "99", "45", "150", "68", "110", "135", "75"), 1))
SAID = "平分，都是台幣"
WHY = "圖上讀不到總額，用 9 樣品項加起來扣折扣 91"
ASK_TOTAL = "沒有新增帳目\n\n讀不到總額，請引用這張圖並補「金額 TWD 86.40」"


def nine(**kw) -> dict:
    return items_read(*NINE, **{"total": None, "discount": "91", **kw})


def no_total(currency="TWD", **kw) -> dict:
    return receipt(total=None, currency=currency, **kw)


@pytest.fixture
def ready(bot, fake_extractor):
    bot.setup_roster()
    fake_extractor.items_results = [nine()]
    return bot


def expenses(bot) -> list:
    return bot.rows("SELECT * FROM expenses ORDER BY seq_no")


def raw(bot, seq=1) -> dict:
    return json.loads(exp(bot, seq)["raw_extraction"])


# ---- 加總 ----

@pytest.mark.parametrize("kw,want", [
    ({}, "110.00"),
    ({"discount": "5.00", "service_charge": "11.00", "rounding": "-0.02"}, "115.98"),
    ({"tax": "6.60", "tax_included": False}, "116.60"),
    ({"tax": "6.60", "tax_included": True}, "110.00"),
    ({"tax": "6.60", "tax_included": None}, None),              # 印了稅，看不出含不含
    ({"tax": "0.00", "tax_included": None}, "110.00"),
    ({"subtotal": "110.05"}, "110.00"), ({"subtotal": "110.06"}, None), ({"subtotal": "109.94"}, None),
    ({"total": "110.05"}, "110.05"), ({"total": "110.06"}, None),    # 這次讀到總額：對得上就用印的
    ({"total": "110.05", "currency": "JPY"}, None), ({"subtotal": "110.05", "currency": "JPY"}, None),
    ({"discount": "110.00"}, None), ({"discount": "109.99"}, "0.01"), ({"discount": "120.00"}, None),
    ({"discount": "-5.00"}, None), ({"discount": "-0.01"}, None), ({"service_charge": "-5.00"}, None), ({"tax": "-5.00", "tax_included": False}, None),
    ({"service_charge": "0.005"}, None),
    ({"is_receipt": False}, None),
])
def test_sum_items(kw, want):
    currency = kw.pop("currency", "MYR") if "currency" in kw else "MYR"
    assert sum_items(parse_items_result(items_read(total=kw.pop("total", None), **kw)), currency) == want


def test_sum_items_refuses_unusable_rows():
    def total(*rows):
        return sum_items(parse_items_result({**items_read(total=None), "items": [{"name": n, "amount": a} for n, a in rows]}),
                         "MYR")
    assert total() is None
    assert total(("a", "5.00")) == "5.00" and total(("a", "0.01"), ("b", "1.00")) == "1.01"
    assert total(("a", "5.00"), ("b", "0")) is None and total(("a", "5.00"), ("b", "-1.00")) is None
    assert total(("a", "5.005"), ("b", "4.995")) is None
    assert total(*[("a", "1.00")] * (MAX_ITEMS - 1)) == "59.00"
    assert total(*[("a", "1.00")] * MAX_ITEMS) is None                   # 剛好滿：後面可能被截掉
    assert total(("a", "0.10"), ("b", "0.20")) == "0.30"                 # 不能用 float


# ---- 記帳、逐項分 ----

def test_owner_example_flex_on(ready, client, settings, fake_extractor, fake_line):
    quote(ready, fake_extractor, SAID, result(no_total(confidence="low", subtotal="800", discount="91")))
    (row,) = expenses(ready)
    assert (row["currency"], row["amount_minor"], row["needs_review"]) == ("TWD", 79600, 1)
    assert set(shares(ready).values()) == {19900}
    (card,) = cards(fake_line)
    look = json.dumps(card, ensure_ascii=False)
    assert WHY in look and "辨識信心低" not in look and "驗算不符" not in look and items_uri(card)
    stored = raw(ready)
    assert stored["receipt"]["total"] is None and "summed_items" not in stored["receipt"] and stored["arith"] is None
    assert stored["items_read"]["ok"] is True and len(stored["items_read"]["items"]) == 9
    out = page(client, settings)
    assert (out["amount"], out["receiptTotal"], out["fees"]["discount"], len(out["items"])) == (79600, None, 9100, 9)
    assert len(fake_extractor.items_calls) == 1 and fake_extractor.items_calls[0]["image"].name.startswith("501")
    # 送出逐項分：品項 1（120）只有阿明，其他大家分
    send(ready, client, settings, picks_of(ready, i1=["阿明"]))
    after = shares(ready)
    assert sum(after.values()) == 79600 and after["阿明"] > after["Remus"] == after["小王"]


def test_reason_lists_every_fee(ready, fake_extractor):
    fake_extractor.items_results = [items_read(total=None, service_charge="11.00", tax="6.60", tax_included=False,
                                               rounding="-0.02", discount="5.00")]
    out = quote(ready, fake_extractor, "全部分", result(no_total("MYR")))
    assert "用 5 樣品項加起來加服務費 11、加稅 6.60、扣尾數 0.02、扣折扣 5" in out
    assert expenses(ready)[0]["amount_minor"] == 12258
    fake_extractor.items_results = [items_read(total=None, tax="6.60", tax_included=True, rounding="0.02")]
    out = quote(ready, fake_extractor, "全部分", result(no_total("MYR")), mid="502")
    assert "用 5 樣品項加起來加尾數 0.02" in out and "稅" not in out


def test_currency_unknown_asks_never_default(ready, client, settings, fake_extractor):
    """收據看不出幣別、群組預設 MYR：「都是台幣」沒貼著金額不算明寫 → 按鈕問，不默默記成 MYR；選了照樣能逐項分。"""
    assert settings.default_currency == "MYR"
    quote(ready, fake_extractor, SAID, result(no_total(None)))
    assert expenses(ready) == []
    q = open_q(ready)
    assert q["kind"] == "currency" and "TWD" in [o for o, _ in q["options"]]
    assert WHY in press(ready, q, "TWD")
    (row,) = expenses(ready)
    assert (row["currency"], row["amount_minor"], row["needs_review"]) == ("TWD", 79600, 1)
    assert len(page(client, settings)["items"]) == 9 and len(fake_extractor.items_calls) == 1


def test_written_currency_decides_tolerance(ready, fake_extractor):
    """明寫的幣別優先於收據的：JPY 沒有小數，差 0.05 就不算對得上。"""
    fake_extractor.items_results = [nine(total="796.05"), nine(total="796.05")]
    split = dict(portions=[portion("100", "m1")], rest=rest("m2", "m3", "m4"))
    assert "讀不到總額，請引用" in quote(ready, fake_extractor, "我 JPY 100 其他平分", result(no_total("MYR"), **split))
    assert expenses(ready) == []
    quote(ready, fake_extractor, "我 100 其他平分", result(no_total("MYR"), **split), mid="502")
    assert expenses(ready)[0]["amount_minor"] == 79605


def test_weak_currency_does_not_override_receipt(ready, fake_extractor):
    """「都是台幣」沒貼著金額＝弱證據：收據讀到別的幣別時照收據的（既有規則，這裡只記住現況）。"""
    quote(ready, fake_extractor, SAID, result(no_total("SGD")))
    assert expenses(ready)[0]["currency"] == "SGD"


def test_sum_with_cents_in_no_decimal_currency_refused(ready, fake_extractor):
    fake_extractor.items_results = [nine(discount="91.50")]
    out = quote(ready, fake_extractor, "全部分", result(no_total("JPY")))
    assert "品項加起來 795.50 不合法" in out and expenses(ready) == []


# ---- 讀不到、沒時間 ----

@pytest.mark.parametrize("outcome", [ExtractorError("timeout"), ExtractorError("cli"), {"bad": 1}, nine(items=[]),
                                     nine(tax="5")])
def test_failure_keeps_old_message(ready, fake_extractor, outcome):
    fake_extractor.items_results = [outcome]
    assert quote(ready, fake_extractor, SAID, result(no_total()), eid="Q1") == ASK_TOTAL
    assert expenses(ready) == [] and len(fake_extractor.items_calls) == 1
    assert ready.rows("SELECT state FROM event_jobs WHERE webhook_event_id='Q1'")[0][0] == "completed"
    assert ready.rows("SELECT COUNT(*) FROM llm_slots")[0][0] == 0


@pytest.mark.parametrize("left,timeout", [(8.0, None), (8.5, 3.5), (100.0, 30)])
def test_time_left_for_booking(ready, fake_extractor, monkeypatch, left, timeout):
    """留 5 秒給寫帳；剩不到就不讀，照舊回覆。"""
    real, seen = worker_mod.work_left, iter([30.0, left])                  # 讀圖那次、讀品項那次
    monkeypatch.setattr(worker_mod, "work_left", lambda s, d: next(seen, None) or real(s, d))
    out = quote(ready, fake_extractor, SAID, result(no_total()))
    assert [c["timeout"] for c in fake_extractor.items_calls] == ([timeout] if timeout else [])
    assert (WHY in out) if timeout else out == ASK_TOTAL


def test_two_images_one_fails(ready, fake_extractor):
    fake_extractor.items_results = [ExtractorError("cli"), nine()]
    out = recent(ready, fake_extractor, no_total(), no_total())
    assert "第 1 張：讀不到總額" in out and WHY in out
    assert [r["amount_minor"] for r in expenses(ready)] == [79600]
    assert [c["image"].name[:3] for c in fake_extractor.items_calls] == ["501", "502"]
    assert ready.rows("SELECT message_id FROM images WHERE expense_id IS NOT NULL")[0][0] == "502"


def test_only_the_image_without_total_is_read(ready, fake_extractor):
    recent(ready, fake_extractor, receipt(total="50.00", currency="TWD"), no_total())
    assert [r["amount_minor"] for r in expenses(ready)] == [5000, 79600]
    assert [c["image"].name[:3] for c in fake_extractor.items_calls] == ["502"]


def test_two_images_time_runs_out_still_books_first(ready, fake_extractor, monkeypatch):
    real, seen = worker_mod.work_left, iter([30.0, 20.0, 7.0])
    monkeypatch.setattr(worker_mod, "work_left", lambda s, d: next(seen, None) or real(s, d))
    out = recent(ready, fake_extractor, no_total(), no_total())
    assert "第 2 張：讀不到總額" in out and [r["amount_minor"] for r in expenses(ready)] == [79600]
    assert len(fake_extractor.items_calls) == 1


# ---- 哪些圖不用讀品項 ----

LINES = [{"date": "2023-11-13", "merchant": "A", "amount": "10.00", "currency": None},
         {"date": "2023-11-14", "merchant": "B", "amount": "20.00", "currency": None}]


@pytest.mark.parametrize("text,res", [
    ("全部分", result(receipt(total="50.00"))),
    ("全部分", result(no_total(is_receipt=False))),
    ("全部分", result(no_total(line_items=LINES))),
    ("金額 TWD 380 全部分", result(no_total(), total_override={"amount": "380", "amount_text": None})),
    ("R 230 M 160", result(no_total(), portions=[portion("230", "m1"), portion("160", "m2")], rest=NONE_LEFT)),
])
def test_not_read_when_not_needed(ready, fake_extractor, text, res):
    quote(ready, fake_extractor, text, res)
    assert fake_extractor.items_calls == []


def test_single_line_item_is_read(ready, fake_extractor):
    assert WHY in quote(ready, fake_extractor, "全部分", result(no_total(line_items=LINES[:1])))


# ---- 提問卡：總額是加總的這件事要跟著題目走 ----

def mismatch(bot, fake_extractor) -> str:
    """500＋300＝800，加總 796。"""
    return quote(bot, fake_extractor, "R 500 M 300",
                 result(no_total(), portions=[portion("500", "m1"), portion("300", "m2")]))


def test_mismatch_card_and_paid_button(ready, client, settings, fake_extractor):
    out = mismatch(ready, fake_extractor)
    assert out.startswith("❓ 品項加總 796，你寫的 Remus 500＋阿明 300＝800，多了 4\n") and expenses(ready) == []
    out = press(ready, open_q(ready), "o1")
    assert "金額為手動指定（OCR：讀不到）" in out and "796" not in out
    assert expenses(ready)[0]["amount_minor"] == 80000
    assert (got := page(client, settings))["receiptTotal"] is None and got["amount"] == 80000


def test_long_press_keeps_source(ready, client, settings, fake_extractor):
    mismatch(ready, fake_extractor)
    fake_extractor.followup_results = [follow(portion("500", "m1"), rest_=rest("m2"))]
    assert WHY in long_press(ready, "剩下 M 出")
    row = expenses(ready)[0]
    assert (row["amount_minor"], row["needs_review"]) == (79600, 1) and shares(ready) == {"Remus": 50000, "阿明": 29600}
    assert raw(ready)["receipt"]["total"] is None and len(page(client, settings)["items"]) == 9
    assert len(fake_extractor.calls) == len(fake_extractor.items_calls) == 1


def test_followup_message_has_total_without_items():
    r = Receipt(**{**no_total(), "total": "796.00"}, summed_items=nine())
    body = build_receipt_followup_message([r.as_dict()], "x", [], "m1", CommandConstraints(), []).decode()
    assert "796.00" in body and "summed_items" not in body and "tax_included" in body


def test_recent_pick_keeps_source(ready, fake_extractor):
    """記最近 2 張＋每人金額 → 選哪一張：卡上有加總的金額，按了照樣標待確認。"""
    out = recent(ready, fake_extractor, no_total(), receipt(total="50.00"), text="我 500 其他平分",
                 portions=[portion("500", "m1")], rest=rest("m2", "m3", "m4"))
    assert "TWD 796.00" in out
    assert WHY in press(ready, open_q(ready), "i1")
    assert expenses(ready)[0]["needs_review"] == 1 and raw(ready)["items_read"]["ok"] is True


def test_receipt_without_mark_is_stored_as_before():
    r = Receipt(**no_total())
    assert r.as_dict() == {**no_total(), "line_items": []}
    assert Receipt(**r.as_dict()).summed_items is None                     # 舊的提問卡沒有這個欄位


def test_total_typed_by_user_can_split_items(ready, client, settings, fake_extractor):
    """讀不到總額、使用者補了金額：之後開逐項分，品項加總對得上就能分。"""
    quote(ready, fake_extractor, "金額 TWD 796 全部分",
          result(no_total(), total_override={"amount": "796", "amount_text": None}))
    assert expenses(ready)[0]["needs_review"] == 0 and fake_extractor.items_calls == []
    out = page(client, settings)
    assert out["receiptTotal"] is None and Decimal(out["amount"]) == 79600


# ---- 補金額的例子用這張的幣別 ----

@pytest.mark.parametrize("text,currency,want", [
    ("全部分", None, "金額 MYR 86.40"), ("全部分", "OTHER", None), ("全部分", "SGD", "金額 SGD 86.40"),
    ("SGD 全部分", "TWD", "金額 SGD 86.40"), (SAID, None, "金額 TWD 86.40"), ("全部分", "JPY", "金額 JPY 350"),
])
def test_example_currency(ready, fake_extractor, text, currency, want):
    fake_extractor.items_results = []
    out = quote(ready, fake_extractor, text, result(no_total(currency)))
    assert f"補「{want or '金額 MYR 86.40'}」" in out


def test_clarify_example_currency(ready, fake_extractor):
    def ask(*currencies):
        ready.line.replies.clear()
        rs = [receipt(currency=c, idx=i) for i, c in enumerate(currencies)]
        return recent(ready, fake_extractor, *rs, needs_clarification=True, reason="誰付的？")
    assert "@我 金額 TWD 86.40 全部分" in ask("TWD", "TWD")
    assert "@我 金額 TWD 86.40 全部分" in ask("TWD", None)
    assert "@我 金額 MYR 86.40 全部分" in ask("TWD", "SGD")                  # 兩張不同：用群組預設


def test_clarify_after_reading_keeps_example(ready, fake_extractor):
    """好幾張、分攤的人對不到名單：整句只問一次，例子一樣用這張的幣別。"""
    out = recent(ready, fake_extractor, receipt(currency="TWD"), receipt(currency="TWD"), participants=["m99"])
    assert "@我 金額 TWD 86.40 全部分" in out and expenses(ready) == []
