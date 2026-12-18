"""LLM 判成還款：確認卡（✅ 登記／❌ 取消）、缺人 → 成員按鈕、還款或記帳不確定 → 二選一卡；金額不在文字裡 → 不出卡。
按 ✅ 走跟打字「還款 X 給 Y N」同一個寫入函式（權限、驗證、冪等）。"""

from __future__ import annotations

import dataclasses
import json
from datetime import date, timedelta

import pytest

from app.extractor.base import blank_intent, parse_text_intent

from .conftest import ADMIN, intent, post_events
from .test_choices_flex import choice_buttons, tap
from .test_flex import postback_event, texts


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    # m1 Remus（別名 R，Uuser1） m2 帥哥馬克（別名 M，Uming） m3 小王 m4 阿傑
    bot.setup_roster(names=(("Uuser1", "Remus"), ("Uming", "帥哥馬克"), ("Uwang", "小王"), ("Ujie", "阿傑")))
    bot.send("別名 R")
    bot.send("別名 M", user="Uming")
    bot.n = 100
    return bot


def repays(bot):
    return [tuple(r) for r in bot.rows(
        "SELECT e.payer_member_id, s.member_id, e.amount_minor, e.currency, e.kind FROM expenses e "
        "JOIN expense_shares s USING (expense_id) WHERE e.status='active' ORDER BY e.seq_no")]


def card_text(fake_line) -> str:
    return "\n".join(texts(fake_line.replies[-1]["messages"][0]))


def unclear(*options) -> dict:
    return {**blank_intent("unclear"), "options": [{"label": lab, "resolved": res} for lab, res in options]}


def test_screenshot_case_confirm_card(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="601", payer="m2", participants=["m1"])]
    out = ready.send("M給了R 601元")
    assert "請打" not in out and "要登記還款的話" not in out
    body = card_text(fake_line)
    assert "💸 登記還款？" in body and "帥哥馬克 → Remus｜MYR 601.00" in body
    btn = choice_buttons(fake_line)
    assert set(btn) == {"✅ 登記", "❌ 取消"}
    assert repays(ready) == []                                       # 還沒按：不記
    names = " ".join(m.name for m in fake_extractor.text_calls[0]["members"])
    assert "R" in names and "M" in names                            # LLM 看得到別名
    out = tap(ready, btn["✅ 登記"])
    assert out.startswith("✅ 已登記 💸 還款 #1") and "MYR 601.00｜帥哥馬克 → Remus" in out
    assert repays(ready) == [(2, 1, 60100, "MYR", "repayment")]
    assert "已經處理過了" in tap(ready, btn["✅ 登記"])                 # 再按一次：不重複
    assert len(repays(ready)) == 1


@pytest.mark.parametrize("text,payer,payee,want", [
    ("M給了我601元", "m2", "m1", "帥哥馬克 → Remus"),
    ("我給了M 601", "m1", "m2", "Remus → 帥哥馬克"),
])
def test_me_on_either_side(ready, fake_extractor, fake_line, text, payer, payee, want):
    fake_extractor.text_results = [intent("repay", amount="601", payer=payer, participants=[payee])]
    ready.send(text)
    assert f"{want}｜MYR 601.00" in card_text(fake_line)
    assert "✅ 已登記" in tap(ready, choice_buttons(fake_line)["✅ 登記"])
    assert repays(ready) == [(int(payer[1:]), int(payee[1:]), 60100, "MYR", "repayment")]


def test_redelivered_postback_records_once(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="601", payer="m2", participants=["m1"])]
    ready.send("M給了R 601元")
    data = choice_buttons(fake_line)["✅ 登記"]
    ev = postback_event("PX1", data)
    post_events(ready.client, [ev])
    ready.drain()
    ev2 = postback_event("PX1", data)
    ev2["deliveryContext"]["isRedelivery"] = True
    post_events(ready.client, [ev2])
    ready.drain()
    assert len(repays(ready)) == 1


def test_cancel_and_other_presser(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="601", payer="m2", participants=["m1"])]
    ready.send("M給了R 601元")
    btn = choice_buttons(fake_line)
    assert "只有發問的人或管理員可以選" in tap(ready, btn["✅ 登記"], user="Uwang")
    assert "已取消" in tap(ready, btn["❌ 取消"])
    assert "已經取消了" in tap(ready, btn["✅ 登記"])
    assert repays(ready) == []


def test_third_party_cannot_register_between_others(ready, fake_extractor, fake_line):
    # 跟打字指令一樣：不是還錢、收錢的人也不是管理員 → 不行
    assert "只有還錢的人、收錢的人或管理員" in ready.send("還款 帥哥馬克 給 Remus 10", user="Ujie")
    fake_extractor.text_results = [intent("repay", amount="601", payer="m2", participants=["m1"])]
    out = ready.send("M給了R 601元", user="Ujie")
    assert "只有還錢的人、收錢的人或管理員" in out and repays(ready) == []
    # 缺人時先給按鈕，但選完寫入時照樣檢查權限
    fake_extractor.text_results = [intent("repay", amount="601", payer="m2")]
    ready.send("M還了 601", user="Ujie")
    out = tap(ready, choice_buttons(fake_line)["Remus"], user="Ujie")
    assert "只有還錢的人、收錢的人或管理員" in out and repays(ready) == []


def test_admin_can_confirm(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="601", payer="m2", participants=["m1"])]
    ready.send("M給了R 601元")
    assert "✅ 已登記" in tap(ready, choice_buttons(fake_line)["✅ 登記"], user=ADMIN)
    assert len(repays(ready)) == 1


def test_payee_missing_member_buttons(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="300", payer="m1")]
    ready.send("我還了 300")
    assert "Remus 還給誰？" in card_text(fake_line)
    btn = choice_buttons(fake_line)
    assert set(btn) == {"帥哥馬克", "小王", "阿傑", "❌ 取消"}       # 不含付款人自己
    assert "MYR 300.00｜Remus → 小王" in tap(ready, btn["小王"])
    assert repays(ready) == [(1, 3, 30000, "MYR", "repayment")]


def test_payer_missing_member_buttons_and_typed_name(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="300", participants=["m1"])]
    ready.send("有人還我 300 了")
    assert "誰還的錢？" in card_text(fake_line)
    assert set(choice_buttons(fake_line)) == {"帥哥馬克", "小王", "阿傑", "❌ 取消"}
    assert "小王 → Remus" in ready.send("小王")                     # 打名字也算
    assert repays(ready) == [(3, 1, 30000, "MYR", "repayment")]


def test_unknown_or_same_person_becomes_buttons(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="300", payer="m2", participants=["m99"]),
                                   intent("repay", amount="300", payer="m2", participants=["m2"])]
    ready.send("M還了小李 300")
    assert "帥哥馬克 還給誰？" in card_text(fake_line)
    ready.send("M還了M 300")
    assert "帥哥馬克 還給誰？" in card_text(fake_line)


@pytest.mark.parametrize("amount", [None, "999"])
def test_amount_missing_or_not_in_text_no_card(ready, fake_extractor, fake_line, amount):
    fake_extractor.text_results = [intent("repay", amount=amount, payer="m2", participants=["m1"])]
    out = ready.send("M還R錢了")
    assert out == "金額沒寫到，例：帥哥馬克給Remus 601"
    assert "999" not in out and repays(ready) == []
    assert ready.rows("SELECT count(*) FROM pending_choices WHERE kind='repay'")[0][0] == 0


def test_currency_from_text(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="50", payer="m2", participants=["m1"])]
    ready.send("M給了R 台幣 50")
    assert "帥哥馬克 → Remus｜TWD 50.00" in card_text(fake_line)
    tap(ready, choice_buttons(fake_line)["✅ 登記"])
    assert repays(ready) == [(2, 1, 5000, "TWD", "repayment")]


def test_ambiguous_wording_gives_repay_or_expense(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="601", payer="m2", participants=["m1"])]
    ready.send("M幫R付了601")
    body = card_text(fake_line)
    assert "這是還款還是記帳" in body
    btn = choice_buttons(fake_line)
    assert set(btn) == {"💸 還款 帥哥馬克→Remus 601", "🧾 是記帳（代墊）", "❌ 都不是"}
    assert "✅ 已登記 💸 還款" in tap(ready, btn["💸 還款 帥哥馬克→Remus 601"])
    assert repays(ready) == [(2, 1, 60100, "MYR", "repayment")]


def test_llm_unclear_repay_or_expense_options(ready, fake_extractor, fake_line):
    res = unclear(("還款", {"intent": "repay", "payer": "m2", "participants": ["m1"], "amount": "601"}),
                  ("記帳", {"intent": "expense", "payer": "m2", "participants": ["m1"], "amount": "601",
                           "description": "門票"}))
    assert [o["intent"] for _, o in parse_text_intent(res).options] == ["repay", "expense"]
    fake_extractor.text_results = [res]
    ready.send("M出了R的門票 601")
    btn = choice_buttons(fake_line)
    exp = next(k for k in btn if k.startswith("🧾"))
    assert exp == "🧾 是記帳（代墊）"                              # 完整說明太長 → 短字（卡片上有完整內容）
    out = tap(ready, btn[exp])
    assert "#1" in out
    row = ready.rows("SELECT payer_member_id, amount_minor, kind, description FROM expenses")[0]
    assert tuple(row) == (2, 60100, "expense", "門票")
    assert [r[1] for r in repays(ready)] == [1]                      # 算 Remus 的（Remus 欠帥哥馬克）
    assert "已經處理過了" in tap(ready, btn["💸 還款 帥哥馬克→Remus 601"])


def test_repay_or_expense_keeps_top_date_currency_amount_text(ready, fake_extractor, fake_line):
    """codex 第 7 點：二選一的選項沒有日期、幣別欄位 → 用頂層的；選項沒抄 amount_text → 用頂層／記帳選項的。
    「昨晚M幫R付了六百美刀」：卡片要是 USD（模型讀的，核對不到原文 → 問 USD／預設）、日期是昨天、六百驗得過。"""
    fake_extractor.text_results = [intent(amount="1")]
    ready.send("咖啡 1")
    today = ready.rows("SELECT occurred_on FROM expenses")[0][0]
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    res = unclear(("還款", {"intent": "repay", "payer": "m2", "participants": ["m1"], "amount": "600"}),
                  ("記帳", {"intent": "expense", "payer": "m2", "participants": ["m1"], "amount": "600"}))
    res.update(amount="600", amount_text="六百", currency="USD", date=yesterday)
    fake_extractor.text_results = [res]
    ready.send("昨晚M幫R付了六百美刀")
    assert "金額沒寫到" not in fake_line.texts()[-1]
    payload = json.loads(ready.rows(
        "SELECT payload FROM pending_choices WHERE kind='repay'")[0][0])
    assert payload["amount_minor"] == 60000 and payload["date"] == yesterday
    assert payload["currency"] is None and payload["cur_choices"][:2] == ["USD", "MYR"]


def _yesterday(bot, fake_extractor) -> str:
    fake_extractor.text_results = [intent(amount="1")]
    bot.send("咖啡 1")                                                # 測試的「今天」由假時間決定
    today = bot.rows("SELECT occurred_on FROM expenses")[0][0]
    return (date.fromisoformat(today) - timedelta(days=1)).isoformat()


@pytest.mark.parametrize("button,kind", [("💸 還款 帥哥馬克→Remus 600", "repayment"), ("🧾 是記帳（代墊）", "expense")])
def test_repay_or_expense_buttons_keep_date(ready, fake_extractor, fake_line, button, kind):
    """「昨晚M幫R付了600」頂層 date＝昨天：按還款或記帳，寫入的日期都是昨天（不是今天）。"""
    yesterday = _yesterday(ready, fake_extractor)
    res = unclear(("還款", {"intent": "repay", "payer": "m2", "participants": ["m1"], "amount": "600"}),
                  ("記帳", {"intent": "expense", "payer": "m2", "participants": ["m1"], "amount": "600"}))
    res.update(amount="600", date=yesterday)
    fake_extractor.text_results = [res]
    ready.send("昨晚M幫R付了600")
    assert "#2" in tap(ready, choice_buttons(fake_line)[button])
    row = ready.rows("SELECT kind, amount_minor, occurred_on FROM expenses WHERE seq_no=2")[0]
    assert tuple(row) == (kind, 60000, yesterday)


def test_repay_options_without_amount_use_top_amount(ready, fake_extractor, fake_line):
    """選項沒寫金額、只有頂層 amount（沒有 amount_text）→ 照樣出二選一卡、金額 601（不回「金額沒寫到」）。"""
    res = unclear(("還款", {"intent": "repay", "payer": "m2", "participants": ["m1"]}),
                  ("記帳", {"intent": "expense", "payer": "m2", "participants": ["m1"]}))
    res.update(amount="601")
    fake_extractor.text_results = [res]
    ready.send("M幫R付了601")
    assert "金額沒寫到" not in fake_line.texts()[-1]
    btn = choice_buttons(fake_line)
    assert "💸 還款 帥哥馬克→Remus 601" in btn
    assert "✅ 已登記 💸 還款" in tap(ready, btn["💸 還款 帥哥馬克→Remus 601"])
    assert repays(ready) == [(2, 1, 60100, "MYR", "repayment")]


def test_with_top_fills_amount_without_amount_text():
    from app.intent import _with_top
    assert _with_top({"intent": "repay"}, {"amount": "601"})["amount"] == "601"
    got = _with_top({"intent": "repay"}, {"amount": "600", "amount_text": "六百"})
    assert (got["amount"], got["amount_text"]) == ("600", "六百")
    got = _with_top({"intent": "repay", "amount": "500"}, {"amount": "600", "amount_text": "六百"})
    assert (got["amount"], got.get("amount_text")) == ("500", None)    # 金額不同：不抄頂層的寫法

def test_unclear_options_cancel(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [unclear(
        ("還款", {"intent": "repay", "payer": "m2", "participants": ["m1"], "amount": "601"}),
        ("記帳", {"intent": "expense", "payer": "m2", "participants": ["m1"], "amount": "601"}))]
    ready.send("M幫R出了 601")
    assert "已取消" in tap(ready, choice_buttons(fake_line)["❌ 都不是"])
    assert repays(ready) == []


def test_expense_option_without_repay_dropped():
    res = unclear(("記帳", {"intent": "expense", "amount": "601"}), ("看結算", {"intent": "settle"}))
    assert [o["intent"] for _, o in parse_text_intent(res).options] == ["settle"]


def test_typed_repay_command_unchanged(ready):
    out = ready.send("還款 M 給 R 601")
    assert out.startswith("✅ 已登記 💸 還款 #1") and repays(ready) == [(2, 1, 60100, "MYR", "repayment")]

