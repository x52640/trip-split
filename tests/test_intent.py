"""自由文字：LLM 意圖優先＋程式護欄＋規則備援；LLM 名額池（LLM_SLOTS）。"""

from __future__ import annotations

import threading

import pytest

from app import intent as intent_mod
from app import worker as worker_mod
from app.entries import NO_SIGNAL
from app.extractor import ExtractorError
from app.worker.events import RETRY_IMAGE_HINT

from .conftest import ADMIN, cmd_event, image_at, intent, post_events, receipt, result


@pytest.fixture
def ready(bot):
    bot.setup_roster()   # m1=Remus(Uuser1) m2=阿明 m3=小王 m4=阿傑
    return bot


def expenses(bot):
    return bot.rows("SELECT * FROM expenses ORDER BY seq_no")


def names(bot, seq=1):
    return {r[0] for r in bot.rows(
        "SELECT m.nickname FROM expense_shares s JOIN expenses e USING (expense_id) "
        "JOIN members m ON m.member_id=s.member_id WHERE e.seq_no=?", (seq,))}


# ---- 各種意圖 ----

def test_chat_gets_fixed_reply(ready, fake_extractor):
    """跟帳無關（閒聊、旅遊、天氣…）：固定一句，模型不寫回覆內容，含數字也不記帳。"""
    fake_extractor.text_results = [intent("chat"), {**intent("chat"), "reply": "嗨 晚餐 120 全部分"}]
    assert ready.send("明天9點集合", eid="CH") == intent_mod.CHAT_REPLY
    row = ready.rows("SELECT state, reply_status FROM event_jobs WHERE webhook_event_id='CH'")[0]
    assert tuple(row) == ("completed", "sent")
    assert fake_extractor.text_calls[-1]["text"] == "明天9點集合"
    assert ready.send("馬六甲有什麼必吃") == intent_mod.CHAT_REPLY     # 舊格式多帶 reply 也不採用
    assert expenses(ready) == []


@pytest.mark.parametrize("old", ["travel", "weather"])
def test_old_travel_weather_intents_rejected(ready, fake_extractor, old):
    """intent 已沒有 travel／weather：模型回舊值 → schema 錯，走規則備援（不崩、不記帳）。"""
    fake_extractor.text_results = [intent(old)]
    out = ready.send("明天會下雨嗎")
    assert out and expenses(ready) == []


def test_unregistered_chat_gets_hint_but_cannot_book(bot, fake_extractor):
    bot.setup_roster()
    fake_extractor.text_results = [intent("chat"),
                                   intent(amount="120", participants=["m1"])]
    out = bot.send("你好呀", user="Ustranger")
    assert out.startswith(intent_mod.CHAT_REPLY) and "〔🙋 我要加入記帳〕" in out
    assert [i["action"]["data"] for i in bot.line.replies[-1]["messages"][-1]["quickReply"]["items"]] == ["cmd=join"]
    assert fake_extractor.text_calls[0]["sender"] == "unregistered"
    assert "請先登記" in bot.send("晚餐 120 全部分", user="Ustranger")
    assert expenses(bot) == []


def test_llm_failure_on_chat_polite_fallback(ready, fake_extractor):
    fake_extractor.text_results = [ExtractorError("timeout")]
    assert ready.send("你好呀") == intent_mod.BUSY_POLITE


def test_unclear_and_query(ready, fake_extractor):
    fake_extractor.text_results = [intent("unclear"), intent("query", query="today"), intent("query")]
    assert ready.send("嗯嗯那個") == intent_mod.UNCLEAR
    assert "明細" in ready.send("今天花了哪些") and "沒有帳目" in ready.line.texts()[-1]
    assert ready.send("查一下") == intent_mod.UNCLEAR


def test_expense_default_roster_and_default_currency(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="120", description="晚餐")]
    assert ready.send("晚餐 120").startswith("✅ #1 晚餐")
    e = expenses(ready)[0]
    assert (e["amount_minor"], e["currency"]) == (12000, "MYR")
    assert names(ready) == {"Remus", "阿明", "小王", "阿傑"}
    assert fake_extractor.text_calls[0]["sender"] == "m1"
    assert [m.name for m in fake_extractor.text_calls[0]["members"]] == ["Remus", "阿明", "小王", "阿傑"]


def test_expense_llm_fills_payer_and_participants(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="450", payer="m2", participants=["m1", "m2"],
                                          description="午餐")]
    out = ready.send("剛剛阿明買單 午餐 450 跟他一起吃")
    assert "阿明 付" in out and names(ready) == {"Remus", "阿明"}


def test_expense_currency_only_from_text(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="450"), intent(amount="300", payer="m2")]
    assert "TWD 450.00" in ready.send("午餐 台幣 450")
    assert "MYR 300.00" in ready.send("計程車 300 阿明付")


def test_expense_date_guard(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="10", date="2023-11-14"), intent(amount="20", date="2018-01-01")]
    ready.send("昨天 咖啡 10")
    ready.send("咖啡 20")
    assert [r["occurred_on"] for r in expenses(ready)] == ["2023-11-14", "2023-11-15"]


def ask(question: str) -> str:
    """提問（§7.5）：問題文字＋「長按回覆」提示。"""
    return f"❓ {question}\n{intent_mod.ASK_HINT}"


def test_needs_clarification(ready, fake_extractor):
    """LLM 自己不確定 → 回它寫的問題（不再是「請照格式重打」卡）。"""
    fake_extractor.text_results = [intent(amount="860", payer="m1", clarify="目前只支援平分")]
    out = ready.send("剛剛那頓 860 我請，阿明出一半")
    assert out == ask("目前只支援平分")        # 模型沒給選項：問題＋長按回覆（程式不自己補分法按鈕，§8.4a）
    assert expenses(ready) == []
    fake_extractor.text_results = [intent(amount="860", payer="m1", clarify="這筆是在哪裡吃的？")]
    assert ready.send("剛剛那頓 860 我請") == ask("這筆是在哪裡吃的？")      # 不是問分法：照舊只有問題


# ---- 護欄：只驗事實，驗不過改問（§7.5） ----

@pytest.mark.parametrize("text, result, question", [
    ("晚餐 一百二", intent(amount="120"), intent_mod.ASK_AMOUNT),            # 金額不在文字中
    ("晚餐 120", intent(amount="125"), intent_mod.ASK_AMOUNT),
    ("晚餐", intent(amount=None), intent_mod.ASK_AMOUNT),
    ("晚餐 120 跟小李吃", intent(amount="120", participants=["m1", "m9"]), intent_mod.ASK_SPLIT),
    ("晚餐 90 @Uwang @Ujie", intent(amount="90", participants=["m2", "m3"]),   # @ 的阿傑不見了
     intent_mod.ASK_MENTION.format(names="阿傑")),
])
def test_fact_check_asks(ready, fake_extractor, text, result, question):
    fake_extractor.text_results = [result]
    assert ready.send(text) == ask(question)
    assert expenses(ready) == []


def test_fact_check_quantity_confirms(ready, fake_extractor):
    """數量不是金額：模型說 2（「2碗」）→ 不入帳，先問「金額是 2 嗎？」（按鈕確認，見 test_custom_split）。"""
    fake_extractor.text_results = [intent(amount="2")]
    out = ready.send("我吃了2碗飯")
    assert intent_mod.ASK_AMOUNT_QTY.format(amount="2") in out and "✏️ 不是" in out
    assert expenses(ready) == []


def test_fact_check_llm_question_preferred(ready, fake_extractor):
    """事實檢查沒過時，LLM 有寫問題就用它的。"""
    r = intent(amount="125")
    r["clarification_reason"] = "是 120 嗎？"
    fake_extractor.text_results = [r]
    assert ready.send("晚餐 120") == ask("是 120 嗎？")


def test_currency_conflict_still_rejected(ready, fake_extractor):
    """文字裡兩種幣別：回答也改不掉原句的矛盾 → 照舊直接回錯誤。"""
    fake_extractor.text_results = [intent(amount="300")]
    assert ready.send("住宿 TWD 300 馬幣") == "一句話裡有 TWD、MYR 兩種幣別，請分開記"
    assert expenses(ready) == []


@pytest.mark.parametrize("text, result, payer, people", [
    # 以前規則跟 LLM 不同就反問（CONFLICT）；§7.5 起句子結構以 LLM 為準
    ("晚餐 120 阿明付", intent(amount="120", payer="m3"), "小王", {"Remus", "阿明", "小王", "阿傑"}),
    ("晚餐 120 全部分", intent(amount="120", participants=["m1", "m2"]), "Remus", {"Remus", "阿明"}),
    ("晚餐 120 除了阿傑", intent(amount="120", exclude=["m3"]), "Remus", {"Remus", "阿明", "阿傑"}),
    ("晚餐 120 4人分", intent(amount="120", participants=["m1"]), "Remus", {"Remus"}),
    # 名單＋排除（codex 第 2 點）：模型把原本的名單和後來排除的人都寫出來 → 扣掉排除的人
    ("酒錢 1000 我 阿明 小王 阿傑 分，小王說他沒喝",
     intent(amount="1000", participants=["m1", "m2", "m3", "m4"], exclude=["m3"]), "Remus", {"Remus", "阿明", "阿傑"}),
    ("酒錢 1000 我 阿明 阿傑 分，小王沒喝",                       # 已經扣好的名單：扣了也不變
     intent(amount="1000", participants=["m1", "m2", "m4"], exclude=["m3"]), "Remus", {"Remus", "阿明", "阿傑"}),
    # 規則解析的結構錯誤（兩種分法、付款人兩次）不再否決
    ("晚餐 120 全部分 我跟阿明分", intent(amount="120", participants=["m1", "m2"]), "Remus", {"Remus", "阿明"}),
    ("晚餐 120 阿明付 小王付", intent(amount="120", payer="m2"), "阿明", {"Remus", "阿明", "小王", "阿傑"}),
])
def test_llm_structure_wins(ready, fake_extractor, text, result, payer, people):
    fake_extractor.text_results = [result]
    assert ready.send(text).startswith("✅ #1")
    e = expenses(ready)[0]
    assert ready.rows("SELECT nickname FROM members WHERE member_id=?", (e["payer_member_id"],))[0][0] == payer
    assert names(ready) == people


def test_rule_and_llm_agree(ready, fake_extractor):
    fake_extractor.text_results = [
        intent(amount="300", payer="m2"),
        intent(amount="90", participants=["m3", "m4"]),
        intent(amount="120", participants=["m1", "m2", "m3"]),
    ]
    assert "阿明 付" in ready.send("計程車 300 阿明付")
    assert ready.send("晚餐 90 @Uwang @Ujie").startswith("✅ #2") and names(ready, 2) == {"小王", "阿傑"}
    assert ready.send("晚餐 120 除了阿傑").startswith("✅ #3") and names(ready, 3) == {"Remus", "阿明", "小王"}


def test_roster_not_confirmed_still_guarded(bot, fake_extractor):
    bot.setup_roster(confirm=False)
    fake_extractor.text_results = [intent(amount="120"), intent(amount="120", participants=["m1", "m2"])]
    assert "名單尚未確認" in bot.send("晚餐 120")
    assert bot.send("晚餐 120 跟阿明").startswith("✅ #1")


# ---- 備援與路由 ----

@pytest.mark.parametrize("err", [ExtractorError("timeout"), ExtractorError("schema"), ExtractorError("cli")])
def test_fallback_to_rules_on_llm_failure(ready, fake_extractor, err):
    fake_extractor.text_results = [err, err]
    assert ready.send("晚餐 120 全部分").startswith("✅ #1")
    assert ready.send("晚餐 120") == NO_SIGNAL          # 規則路徑仍要求記帳訊號
    assert len(fake_extractor.text_calls) == 2
    assert ready.rows("SELECT COUNT(*) FROM llm_slots")[0][0] == 0


def test_text_timeout_capped(ready, fake_extractor):
    fake_extractor.text_results = [intent("chat")]
    post_events(ready.client, [cmd_event("TT", "hi")])
    ready.drain()
    assert 0 < fake_extractor.text_calls[0]["timeout"] <= 25


def test_fixed_commands_never_call_llm(ready, fake_extractor):
    for text, user in (("說明", "Uuser1"), ("我是 Remus", "Uuser1"), ("成員", "Uuser1"),
                       ("名單確認", ADMIN), ("成員停用 阿傑", ADMIN), ("成員啟用 阿傑", ADMIN),
                       ("明細", "Uuser1"), ("明細 今天", "Uuser1"), ("確認 #1", "Uuser1"),
                       ("改 #1 金額 5", "Uuser1"), ("刪 #1", "Uuser1"), ("匯率 7", "Uuser1"),
                       ("結算", "Uuser1"), ("記最近 2 張 全部分", "Uuser1")):
        ready.send(text, user=user)
    assert fake_extractor.text_calls == []


def test_lookback_and_quote_skip_text_intent(ready, fake_extractor):
    post_events(ready.client, [image_at("I1", "500", ts=1_700_000_000_000 - 2000),
                               image_at("I2", "501", ts=1_700_000_000_000 - 1000)])   # 時間不同才有「最新」
    ready.drain()
    # 選到圖之後分法交給讀圖模型（IS-04）：規則不再把「我跟阿明分」放進 fixed，照模型的 participants 記
    fake_extractor.results = [result(receipt(), participants=["m1", "m2"]), result(receipt(), description="午餐")]
    assert ready.send("我跟阿明分").startswith("✅ #1")
    assert ready.send("午餐 全部分", quoted="500").startswith("✅ #2 午餐")   # 回找已用掉最新的 501
    assert fake_extractor.text_calls == [] and len(fake_extractor.calls) == 2
    assert [c["constraints"].participant_keys for c in fake_extractor.calls] == [None, None]
    assert [sorted(map(int, r[0].split(","))) for r in ready.rows(
        "SELECT GROUP_CONCAT(member_id) FROM expense_shares GROUP BY expense_id ORDER BY expense_id")][0] == [1, 2]


def test_unregistered_image_commands_no_llm(ready, fake_extractor):
    assert "請先登記" in ready.send("全部分", user="Ustranger", quoted="500")
    assert "請先登記" in ready.send("記最近 1 張", user="Ustranger")
    assert fake_extractor.text_calls == [] and fake_extractor.calls == []


# ---- 名額池 ----

def test_slot_pool_of_three(ready, fake_extractor):
    worker = ready.client.app_state.worker
    post_events(ready.client, [image_at("I1", "500")])
    ready.drain()
    fake_extractor.text_gate = threading.Event()
    fake_extractor.text_results = [intent("chat")] * 3
    for i in range(3):
        post_events(ready.client, [cmd_event(f"P{i}", f"聊天 {i}")])
    ready.client.portal.call(worker.process_available)
    for _ in range(3):
        assert fake_extractor.text_started.acquire(timeout=2)
    assert ready.rows("SELECT COUNT(*) FROM llm_slots")[0][0] == 3
    before = len(ready.line.replies)
    post_events(ready.client, [cmd_event("P3", "晚餐 120 全部分")])
    ready.client.portal.call(worker.process_available)
    assert ready.line.texts()[-1].startswith("✅ #1")       # 池滿：文字立即走規則，不拒絕
    assert len(fake_extractor.text_calls) == 3
    post_events(ready.client, [cmd_event("P4", "全部分", quoted="500")])
    ready.client.portal.call(worker.process_available)
    assert ready.line.texts()[-1] == worker_mod.BUSY_TEXT + RETRY_IMAGE_HINT   # 池滿：讀圖回忙碌
    assert len(ready.line.replies) == before + 2
    fake_extractor.text_gate.set()
    ready.drain()
    assert len(ready.line.replies) == before + 5            # 三則閒聊各回一句
    assert ready.rows("SELECT COUNT(*) FROM llm_slots")[0][0] == 0
    states = ready.rows("SELECT webhook_event_id, state FROM event_jobs WHERE webhook_event_id LIKE 'P%'")
    assert dict(states) == {"P0": "completed", "P1": "completed", "P2": "completed",
                            "P3": "completed", "P4": "rejected"}


def test_bare_mention_question_goes_to_intent(ready, fake_extractor):
    post_events(ready.client, [image_at("I1", "500", ts=1_700_000_000_000 - 1000)])
    ready.drain()
    fake_extractor.text_results = [intent("chat")]
    assert ready.send("@Uming 雙子星塔門票多少") == intent_mod.CHAT_REPLY
    assert len(fake_extractor.text_calls) == 1 and fake_extractor.calls == []


@pytest.mark.parametrize("text", ["@Uming 分", "我跟阿明分", "@Uming @Uwang 分"])
def test_explicit_split_clause_goes_to_lookback(ready, fake_extractor, text):
    post_events(ready.client, [image_at("I1", "500", ts=1_700_000_000_000 - 1000)])
    ready.drain()
    assert ready.send(text).startswith("✅ #1")
    assert fake_extractor.text_calls == [] and len(fake_extractor.calls) == 1


# ---- 規則抓到對不到成員的名字：LLM 路徑不當真，規則備援照舊報錯 ----

def test_rule_unknown_payer_name_defers_to_llm(ready, fake_extractor):
    """規則把付款人抓成對不到的名字（例「M 幫忙付的」曾抓成「幫忙」）→ 聽 LLM 的付款人，不報找不到成員。"""
    fake_extractor.text_results = [intent(amount="300", payer="m2", description="水果")]
    out = ready.send("水果300 老大付 全部分")
    assert out.startswith("✅ #1") and "阿明 付" in out
    assert expenses(ready)[0]["payer_member_id"] == 2


def test_rule_unknown_split_name_defers_to_llm(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="120", participants=["m1", "m2"])]
    assert ready.send("晚餐 120 我跟老大分").startswith("✅ #1")
    assert names(ready) == {"Remus", "阿明"}


def test_rule_unknown_name_llm_silent_asks(ready, fake_extractor, fake_line):
    """原文有「X付」但模型沒給付款人 → 不默默記成傳訊者，問誰付＋成員按鈕。"""
    fake_extractor.text_results = [intent(amount="300")]
    assert intent_mod.ASK_PAYER in ready.send("水果300 老大付 全部分")
    labels = {a["action"]["label"] for a in ready.line.replies[-1]["messages"][-1]["quickReply"]["items"]}
    assert {"Remus 付", "阿明 付"} <= labels
    assert expenses(ready) == []


def test_rule_unknown_split_name_llm_silent_asks(ready, fake_extractor):
    """分攤子句有對不到的名字、模型也沒給分攤者 → 問哪些人分，不默默用全員。"""
    fake_extractor.text_results = [intent(amount="120")]
    assert ready.send("晚餐 120 我跟老大分") == f"❓ {intent_mod.ASK_SPLIT}\n{intent_mod.ASK_HINT}"
    assert expenses(ready) == []


def test_me_payer_llm_silent_commits(ready, fake_extractor):
    """「我付」模型沒給付款人：本來就是傳訊者，不用問。"""
    fake_extractor.text_results = [intent(amount="120")]
    assert ready.send("晚餐 120 我付 全部分").startswith("✅ #1")


def test_rule_payer_differs_llm_wins(ready, fake_extractor):
    fake_extractor.text_results = [intent(amount="300", payer="m3")]
    assert ready.send("水果300 阿明 幫忙付的 全部分").startswith("✅ #1")
    assert expenses(ready)[0]["payer_member_id"] == 3


def test_fallback_unknown_payer_still_reported(ready, fake_extractor):
    fake_extractor.text_results = [ExtractorError("timeout")]
    assert "名單上沒有「老大」" in ready.send("水果300 老大付 全部分")         # VM-08：新增卡
    assert expenses(ready) == []


def test_leftover_trip_weather_env_ignored(tmp_path):
    """拿掉行程摘要、天氣、旅遊搜尋後（2026-12-17），.env 裡殘留的舊變數不影響啟動。"""
    from app.config import Settings
    env = tmp_path / ".env"
    env.write_text("LINE_CHANNEL_SECRET=x\nLINE_CHANNEL_ACCESS_TOKEN=y\nTRIP_ITINERARY=1\nSEARCH_TIMEOUT_SEC=25\n"
                   "WEATHER_TIMEOUT_SEC=8\nWEATHER_DEFAULT_PLACE=台北\n", encoding="utf-8")
    s = Settings.load(env)
    assert s.line_channel_secret == "x" and not hasattr(s, "search_timeout_sec")


def test_lookback_without_images_falls_back_to_model(ready, fake_extractor):
    """「買了3瓶水 大家分」：3 是數量、沒有金額 → 規則猜成回找圖片；沒有圖可找、句子又不只分攤子句
    → 交給模型當文字記帳（問金額），不回「找不到圖片」。"""
    fake_extractor.text_results = [intent(participants=["m1", "m2", "m3", "m4"], description="水")]
    out = ready.send("買了3瓶水 大家分")
    assert intent_mod.ASK_AMOUNT in out and "未記帳的圖片" not in out
    assert len(fake_extractor.text_calls) == 1 and fake_extractor.calls == []


def test_lookback_with_description_still_uses_recent_image(ready, fake_extractor):
    post_events(ready.client, [image_at("I1", "500", ts=1_700_000_000_000 - 1000)])
    ready.drain()
    assert ready.send("買了3瓶水 大家分").startswith("✅ #1")
    assert fake_extractor.text_calls == [] and len(fake_extractor.calls) == 1
