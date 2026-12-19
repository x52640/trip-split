"""SPEC §7.5：句子結構交給 LLM，程式只驗事實；不確定 → 模型提問（按鈕或長按回覆回答）；
以及 LLM 認得每個使用者指令（表單、分帳、學到的、忘記）。"""

from __future__ import annotations

import dataclasses
import json
from datetime import date, timedelta

import pytest

from app import intent as intent_mod
from app.commands import command_lines
from app.extractor import ExtractorError
from app.extractor.base import blank_intent

from .conftest import ADMIN, intent
from .test_choices_flex import choice_buttons, tap
from .test_entry_ux import plain

LIFF_ID = "2001234567-AbCdEfGh"


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex=True)
    if "liff_on" in request.node.name:                  # 測試名稱含 liff_on → 設定 LIFF 表單
        s = dataclasses.replace(s, liff_id=LIFF_ID, line_login_channel_id="1234567890")
    return s


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def expenses(bot):
    return bot.rows("SELECT * FROM expenses ORDER BY seq_no")


def names(bot, seq=1):
    return {r[0] for r in bot.rows(
        "SELECT m.nickname FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


def asked(question: str) -> str:
    return f"❓ {question}\n{intent_mod.ASK_HINT}"


def last_id(bot) -> str:
    return bot.line.sent_ids[-1][0]


def answer(bot, text, user="Uuser1") -> str | None:
    """長按回覆上一則機器人訊息（不 @）；沒回覆 → None。"""
    before = plain(bot, text, quoted=last_id(bot), user=user)
    return bot.line.texts()[-1] if len(bot.line.replies) > before else None


def clarify_rows(bot):
    return bot.rows("SELECT * FROM clarify_messages")


def opt(label, **resolved) -> dict:
    return {"label": label, "resolved": {"intent": "expense", **resolved}}


# ---- §7.5 第 6 點：驗收 ----

def test_mark_sentence_commits_directly(ready, fake_extractor):
    """「水果299 是 @Remus 付款, 全部分」：LLM 判對就直接入帳，規則解析不再擋。"""
    fake_extractor.text_results = [intent(amount="299", payer="m1", description="水果")]
    out = ready.send("水果299 是 @Uuser1 付款, 全部分", user="Uming")
    assert "#1" in out
    e = expenses(ready)[0]
    assert (e["amount_minor"], e["payer_member_id"]) == (29900, 1)
    assert names(ready) == {"Remus", "阿明", "小王", "阿傑"}


def test_spaced_payer_no_error(ready, fake_extractor):
    """「晚餐 300 阿明 付款」：空格不再讓規則出錯，照 LLM 記。"""
    fake_extractor.text_results = [intent(amount="300", payer="m2", description="晚餐")]
    assert "#1" in ready.send("晚餐 300 阿明 付款")
    assert expenses(ready)[0]["payer_member_id"] == 2


def test_two_amounts_model_question_with_buttons(ready, fake_extractor, fake_line):
    """兩個金額 → 模型寫的問題＋兩個選項按鈕（＋取消）；按了就記。"""
    r = intent(description="水果", clarify="金額是 299 還是 29.9？")
    r["options"] = [opt("299", amount="299", description="水果"), opt("29.9", amount="29.9", description="水果")]
    fake_extractor.text_results = [r]
    out = ready.send("水果 299 29.9 全部分")
    assert "金額是 299 還是 29.9？" in out
    btns = choice_buttons(fake_line)
    assert set(btns) == {"299", "29.9", "取消"}
    assert expenses(ready) == []
    assert "#1" in tap(ready, btns["29.9"])
    assert expenses(ready)[0]["amount_minor"] == 2990
    assert names(ready) == {"Remus", "阿明", "小王", "阿傑"}
    assert len(fake_extractor.text_calls) == 1                  # 按鈕不再問 LLM
    assert ready.rows("SELECT COUNT(*) FROM learned_phrases")[0][0] == 0   # 記帳答案不學


def test_two_amounts_without_llm_options_code_buttons(ready, fake_extractor, fake_line):
    """LLM 沒給金額也沒給選項 → 程式用文字裡的數字出按鈕（其他欄位照 LLM 的理解）。"""
    fake_extractor.text_results = [intent(participants=["m1", "m2"], description="水果")]
    out = ready.send("水果 299 29.9 我跟阿明分")
    assert intent_mod.ASK_AMOUNT in out
    btns = choice_buttons(fake_line)
    assert set(btns) == {"金額 299", "金額 29.9", "取消"}
    assert "#1" in tap(ready, btns["金額 299"])
    assert expenses(ready)[0]["amount_minor"] == 29900 and names(ready) == {"Remus", "阿明"}


def test_llm_amount_option_not_in_text_rejected_on_press(ready, fake_extractor, fake_line):
    """按鈕的答案一樣過護欄：LLM 選項的金額不在原句 → 不記，改問。"""
    r = intent(clarify="金額是多少？")
    r["options"] = [opt("500", amount="500"), opt("120", amount="120")]
    fake_extractor.text_results = [r]
    ready.send("晚餐 120 全部分")
    assert tap(ready, choice_buttons(fake_line)["500"]) == asked(intent_mod.ASK_AMOUNT)
    assert expenses(ready) == []


def test_quote_reply_answer_commits(ready, fake_extractor):
    """缺金額 → 問題文字；發話者長按回覆（不 @）→ 原句＋問題＋回答一起再理解 → 入帳。"""
    fake_extractor.text_results = [intent(description="晚餐"),
                                   intent(amount="120", description="晚餐")]
    assert ready.send("晚餐") == asked(intent_mod.ASK_AMOUNT)
    assert clarify_rows(ready)[0]["rounds"] == 1
    assert "#1" in answer(ready, "120")
    call = fake_extractor.text_calls[-1]
    assert call["text"] == "晚餐"
    assert call["followup"] == [{"q": intent_mod.ASK_AMOUNT, "a": "120"}]
    assert expenses(ready)[0]["amount_minor"] == 12000
    assert clarify_rows(ready) == []                           # 答過就刪


def test_quote_reply_answer_with_mention(ready, fake_extractor):
    """回答裡 @ 的人：mention 接在原句之後，護欄看得到。"""
    fake_extractor.text_results = [intent(amount="300", clarify="誰付的？"),
                                   intent(amount="300", payer="m2")]
    ready.send("計程車 300")
    assert "#1" in ready.send("@Uming 付的", quoted=last_id(ready))     # 回覆時有 @ 也可以
    assert fake_extractor.text_calls[-1]["followup"][0]["a"] == "@阿明 付的"
    assert expenses(ready)[0]["payer_member_id"] == 2


def test_non_sender_quote_reply_not_hijacked(ready, fake_extractor):
    fake_extractor.text_results = [intent(description="晚餐")]
    ready.send("晚餐")
    calls = len(fake_extractor.text_calls)
    assert answer(ready, "120", user="Uming") is None           # 別人回覆：照舊不理
    assert len(fake_extractor.text_calls) == calls
    assert len(clarify_rows(ready)) == 1                        # 題目還在，原發話者還能答


def test_third_round_asks_to_retype(ready, fake_extractor):
    fake_extractor.text_results = [intent(clarify="是哪一餐？"), intent(clarify="金額是多少？"),
                                   intent(clarify="還是不清楚？")]
    assert ready.send("那個") == asked("是哪一餐？")
    assert answer(ready, "晚餐") == asked("金額是多少？")
    assert clarify_rows(ready)[0]["rounds"] == 2
    assert fake_extractor.text_calls[-1]["followup"] == [{"q": "是哪一餐？", "a": "晚餐"}]
    assert answer(ready, "不知道") == intent_mod.RETYPE
    assert fake_extractor.text_calls[-1]["followup"] == [{"q": "是哪一餐？", "a": "晚餐"},
                                                         {"q": "金額是多少？", "a": "不知道"}]
    assert clarify_rows(ready) == [] and expenses(ready) == []


def test_followup_llm_failure_keeps_question(ready, fake_extractor):
    fake_extractor.text_results = [intent(description="晚餐"), ExtractorError("timeout"),
                                   intent(amount="120")]
    ready.send("晚餐")
    qid = last_id(ready)
    plain(ready, "120", quoted=qid)
    assert ready.line.texts()[-1] == intent_mod.BUSY_FOLLOWUP
    assert len(clarify_rows(ready)) == 1
    plain(ready, "120", quoted=qid)                             # 晚點再回覆同一題
    assert "#1" in ready.line.texts()[-1]


def test_question_cleaned_and_capped(ready, fake_extractor):
    fake_extractor.text_results = [intent(clarify="@阿明 ⟦0⟧ 付的嗎？" + "好" * 400)]
    out = ready.send("晚餐 120 全部分")
    q = out.split("\n")[0]
    assert "@" not in q and "⟦" not in q and len(q) <= intent_mod.QUESTION_MAX + 2


def test_unregistered_cannot_answer_by_quote(ready, fake_extractor):
    fake_extractor.text_results = [intent(description="晚餐")]
    ready.send("晚餐")
    assert answer(ready, "120", user="Ustranger") is None


@pytest.mark.parametrize("text", ["晚餐 120 全部分 我跟阿明分", "晚餐 120 阿明付 小王付"])
def test_llm_unavailable_rules_unchanged(ready, fake_extractor, text):
    """LLM 不可用 → 規則備援照舊（結構矛盾照舊回錯誤，不提問）。"""
    fake_extractor.text_results = [ExtractorError("timeout")]
    out = ready.send(text)
    assert "不只" in out and "❓" not in out
    assert expenses(ready) == [] and clarify_rows(ready) == []


def test_llm_unavailable_commits_by_rule(ready, fake_extractor):
    fake_extractor.text_results = [ExtractorError("cli")]
    assert "#1" in ready.send("晚餐 120 阿明付 全部分")
    assert expenses(ready)[0]["payer_member_id"] == 2


def test_unknown_payer_asks_with_member_buttons(ready, fake_extractor, fake_line):
    """付款人不在名單（可列舉）→ 問題＋成員按鈕；按了就記。"""
    fake_extractor.text_results = [intent(amount="120", payer="m9", description="晚餐")]
    assert intent_mod.ASK_PAYER in ready.send("晚餐 120 小李付")
    btns = choice_buttons(fake_line)
    assert {"Remus 付", "阿明 付", "取消"} <= set(btns)
    assert "#1" in tap(ready, btns["阿明 付"])
    assert expenses(ready)[0]["payer_member_id"] == 2


def choice_payload(bot) -> dict:
    return json.loads(bot.rows("SELECT payload FROM pending_choices ORDER BY rowid DESC LIMIT 1")[0][0])


def test_option_keeps_top_date(ready, fake_extractor, fake_line):
    """codex 第 7 點：選項沒有日期欄位 → 按了不能把「昨晚」變成今天（頂層的 date 帶進選項）。"""
    fake_extractor.text_results = [intent(amount="1")]
    ready.send("咖啡 1")
    today = date.fromisoformat(expenses(ready)[0]["occurred_on"])      # 測試的「今天」由假時間決定
    yesterday = (today - timedelta(days=1)).isoformat()
    r = intent(description="水果", clarify="金額是 299 還是 29.9？", date=yesterday)
    r["options"] = [opt("299", amount="299", description="水果"), opt("29.9", amount="29.9", description="水果")]
    fake_extractor.text_results = [r]
    ready.send("昨晚水果 299 還是 29.9")
    assert "#2" in tap(ready, choice_buttons(fake_line)["29.9"])
    e = expenses(ready)[1]
    assert (e["amount_minor"], e["occurred_on"]) == (2990, yesterday)


def test_option_keeps_amount_text_and_currency(ready, fake_extractor, fake_line):
    """選項金額跟頂層相同、沒抄 amount_text → 用頂層的（中文數字才驗得過）；模型讀到的幣別也帶進選項。"""
    r = {**intent(amount="2000", description="晚餐", clarify="這筆是誰付的？"), "amount_text": "兩千",
         "currency": "USD"}
    r["options"] = [opt("阿明付", amount="2000", payer="m2", description="晚餐"),
                    opt("我付", amount="2000", payer="m1", description="晚餐")]
    fake_extractor.text_results = [r]
    ready.send("晚餐兩千美刀 阿明還是我付的忘了")
    resolved = choice_payload(ready)["resolved"]
    assert {o["amount_text"] for o in resolved.values()} == {"兩千"}
    assert {o["currency"] for o in resolved.values()} == {"USD"}
    assert "這是哪個幣別" in tap(ready, choice_buttons(fake_line)["阿明付"])   # 「美刀」規則認不得 → 按鈕問幣別
    assert expenses(ready) == []
    tap(ready, choice_buttons(fake_line)["USD 美金"])
    e = expenses(ready)[0]
    assert (e["amount_minor"], e["currency"], e["payer_member_id"]) == (200000, "USD", 2)


def test_only_asker_can_press(ready, fake_extractor, fake_line):
    r = intent(clarify="哪個金額？")
    r["options"] = [opt("299", amount="299"), opt("29.9", amount="29.9")]
    fake_extractor.text_results = [r]
    ready.send("水果 299 29.9 全部分")
    assert "只有發問的人" in tap(ready, choice_buttons(fake_line)["299"], user="Uming")
    assert expenses(ready) == []


def test_group_deletion_purges_questions(ready, fake_extractor):
    """到期改成整群刪除（settlement-report §5.5）：問題（含原句）跟群組一起刪。"""
    from .test_group_deletion import make_due, set_mode, tick
    fake_extractor.text_results = [intent(description="晚餐")]
    ready.send("晚餐")
    set_mode(ready, "on")
    make_due(ready, notice=False)
    assert tick(ready)["deleted"] == [] and len(clarify_rows(ready)) == 1        # 還沒預告：不刪
    make_due(ready)
    assert len(tick(ready)["deleted"]) == 1 and clarify_rows(ready) == []


def test_question_not_stored_in_event_result(ready, fake_extractor):
    """原句只放 clarify_messages（會跟保存期限一起刪），不寫進 event_jobs 的結果。"""
    fake_extractor.text_results = [intent(description="祕密晚餐")]
    ready.send("祕密晚餐", eid="Q1")
    result = ready.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='Q1'")[0][0]
    assert "祕密" not in (result or "")
    assert json.loads(clarify_rows(ready)[0]["payload"])["text"] == "祕密晚餐"


# ---- 模型認得每個指令（表單、分帳、學到的、忘記） ----

def cmd(name, args=None) -> dict:
    return {**blank_intent("command"), "commands": [{"name": name, "args": args}]}


def test_form_command_liff_on(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd("表單")]
    ready.send("填寫表單記帳")
    msg = fake_line.replies[-1]["messages"][0]
    assert f"liff.line.me/{LIFF_ID}" in json.dumps(msg)


def test_typed_form_words_liff_on(ready, fake_extractor, fake_line):
    for word in ("填單", "表單"):
        ready.send(word)
        assert f"liff.line.me/{LIFF_ID}" in json.dumps(fake_line.replies[-1])
    assert fake_extractor.text_calls == []


def test_form_command_without_liff(ready, fake_extractor):
    fake_extractor.text_results = [cmd("表單")]
    assert ready.send("填單") == command_lines.FORM_OFF


def test_split_command_liff_on(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd("分帳")]
    ready.send("來分帳吧")
    assert f"liff.line.me/{LIFF_ID}" in json.dumps(fake_line.replies[-1])


def test_split_command_without_liff_settles(ready, fake_extractor):
    fake_extractor.text_results = [cmd("分帳")]
    assert "結清" in ready.send("來分帳吧")
    assert len(fake_extractor.text_calls) == 1


def test_learned_and_forget_commands(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd("學到的"), cmd("學到的"), cmd("忘記", "第 3 個"), cmd("忘記"),
                                   cmd("忘記", "3")]
    assert "只有管理員" in ready.send("你學到了哪些說法")
    assert "還沒有學到的說法" in ready.send("你學到了哪些說法", user=ADMIN)
    out = ready.send("把第 3 個學到的忘掉", user=ADMIN)            # 會改資料 → 確認卡
    assert "忘記 3" in out and "✅ 執行" in choice_buttons(fake_line)
    assert "沒有第 3 個" in tap(ready, choice_buttons(fake_line)["✅ 執行"], user=ADMIN)
    assert "還沒有學到的說法" in ready.send("忘掉一個說法", user=ADMIN)   # 沒說哪一個 → 先列出來
    assert "只有管理員" in ready.send("忘記 3 號說法")


# ---- 固定指令開頭但參數對不上格式 → LLM 可用就交給 LLM，不可用才回格式 ----

def test_repay_command_mention_and_yuan_tail(ready, fake_extractor):
    """「還款 我給 @某人 150元」：規則認得（我給黏寫、元尾巴），直接登記，不問 LLM。"""
    out = ready.send("還款 我給 @Uming 150元")
    assert "Remus → 阿明" in out and fake_extractor.text_calls == []
    assert ready.rows("SELECT kind, amount_minor FROM expenses")[0][:] == ("repayment", 15000)


def test_repay_command_bad_format_goes_to_llm(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [intent("repay", amount="150", payer="m1", participants=["m2"])]
    ready.send("還款 我給阿明150元了")
    assert len(fake_extractor.text_calls) == 1 and "✅ 登記" in choice_buttons(fake_line)
    fake_extractor.text_results = [ExtractorError("timeout")]
    assert "還款格式" in ready.send("還款 我給阿明150元了")          # LLM 不可用：照舊回格式


def test_fx_command_bad_format_goes_to_llm(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd("匯率", "8.5")]
    out = ready.send("匯率 8.5元", user=ADMIN)
    assert "匯率 8.5" in out and "✅ 執行" in choice_buttons(fake_line)
    fake_extractor.text_results = [ExtractorError("timeout")]
    assert "匯率格式" in ready.send("匯率 8.5元", user=ADMIN)
