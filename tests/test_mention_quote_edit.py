"""@ 引用記帳卡（或已記帳的收據）打「改 …」＝改引用的那筆，跟沒 @ 一樣（QE-01、ISS-0014）；
不是要改這筆、或模型不能用 → 退回一般路由，新的帳照樣記、只記一次。"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from app import worker as worker_mod
from app.db import utc_iso
from app.extractor import ExtractorError

from .conftest import intent, receipt, result
from .test_choices_flex import choice_buttons, send_image, tap
from .test_clarify import LIFF_ID
from .test_entry_ux import last_id, plain

FORMAT = "修改格式："
FORM = "一次改金額和分法請用表單"
NEW = "宵夜 200 全部分"


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex=True, liff_id=LIFF_ID, line_login_channel_id="1234567890")
    return dataclasses.replace(s, llm_slots=1) if "one_slot" in request.node.name else s


@pytest.fixture
def ready(bot, fake_line):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.send("晚餐 120 全部分")
    bot.card_id = last_id(fake_line)
    return bot


@pytest.fixture
def recorded(bot, fake_extractor):
    bot.setup_roster()
    bot.n = 100
    assert "#1" in send_image(bot, fake_extractor, result(receipt()), mid="500", text="全部分")
    return bot


def command(*cmds) -> dict:
    return {**intent("command"), "commands": [{"name": n, "args": a} for n, a in cmds]}


def new_entry() -> dict:
    return intent("expense", amount="200", description="宵夜")


def amounts(bot) -> list[int]:
    return [r[0] for r in bot.rows("SELECT amount_minor FROM expenses ORDER BY seq_no")]


def quoted_flags(fake_extractor, since: int) -> list[bool]:
    """每次文字理解有沒有帶「引用的那筆帳」。"""
    return [c["quoted_entry"] is not None for c in fake_extractor.text_calls[since:]]


def fill_slots(bot):
    with bot.db() as conn:
        conn.execute("INSERT INTO llm_slots VALUES ('busy', ?, ?)",
                     (utc_iso(), utc_iso(datetime.now(UTC) + timedelta(minutes=5))))


# ---- 要改這筆 → 跟沒 @ 同一張確認卡 ----

@pytest.mark.parametrize("mention", [False, True])
@pytest.mark.parametrize("text", ["改 金額 390", "修改 金額 390", "改 390", "應該是 390"])
def test_quoted_card_edit_confirm_card(ready, fake_line, fake_extractor, text, mention):
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [command(("改", "金額 390"))]
    if mention:
        ready.send(text, quoted=ready.card_id)
    else:
        plain(ready, text, quoted=ready.card_id)
    out = fake_line.texts()[-1]
    assert "要這樣改 #1 嗎" in out and "改 #1 金額 390" in out
    assert quoted_flags(fake_extractor, n) == [True]
    assert fake_extractor.text_calls[-1]["quoted_entry"]["seq"] == 1
    assert amounts(ready) == [12000]                                  # 還沒改
    tap(ready, choice_buttons(fake_line)["✅ 執行"])
    assert amounts(ready) == [39000]


@pytest.mark.parametrize("text", ["改 金額 390，分 Remus 230 阿明 160", "金額 390，分 Remus 230 阿明 160"])
def test_quoted_card_amount_and_split_goes_to_form(ready, fake_extractor, text):
    fake_extractor.text_results = [command(("改", "金額 390"), ("改", "分 Remus 230 阿明 160"))]
    assert ready.send(text, quoted=ready.card_id).startswith(FORM)
    assert amounts(ready) == [12000]


def test_quoted_card_colloquial_delete_confirm_card(ready, fake_extractor):
    fake_extractor.text_results = [command(("刪", ""))]
    out = ready.send("刪 這筆", quoted=ready.card_id)
    assert "要這樣改 #1 嗎" in out and "刪 #1" in out
    assert ready.rows("SELECT status FROM expenses")[0][0] == "active"


def test_quoted_card_edit_permission(ready, fake_extractor):
    fake_extractor.text_results = [command(("改", "金額 390"))]
    assert ready.send("改 金額 390", quoted=ready.card_id, user="Uming") == "只有建立者或管理員可以修改 #1"


def test_quoted_receipt_edit_prefix(recorded, fake_extractor):
    fake_extractor.text_results = [command(("改", "分 Remus 50 阿明"))]
    out = recorded.send("改 分 Remus 50 阿明", quoted="500")
    assert "要這樣改 #1 嗎" in out and "改 #1 分 Remus 50 阿明" in out
    assert fake_extractor.text_calls[-1]["quoted_entry"]["seq"] == 1


def test_quoted_receipt_edit_prefix_model_unavailable_returns_entry_card(recorded, fake_extractor):
    n = len(fake_extractor.text_calls)
    assert recorded.send("改 金額 390", quoted="500").startswith("這張圖已記為 #1")
    assert quoted_flags(fake_extractor, n) == [True] and amounts(recorded) == [8640]


def test_quoted_receipt_edit_prefix_unregistered(recorded, fake_extractor):
    assert "請先登記" in recorded.send("改 金額 390", quoted="500", user="Ustranger")


def test_quoted_receipt_bare_number_opens_that_entry(recorded, fake_extractor):
    n = len(fake_extractor.text_calls)
    assert recorded.send("改 1", quoted="500") == recorded.send("改 1")      # 收據就是 #1：跟沒引用一樣
    assert len(fake_extractor.text_calls) == n


# ---- 自己寫了 #N → 改 #N，不管引用的是哪筆 ----

@pytest.mark.parametrize("text", ["改 #2 金額 390", "修改 #2 金額 390", "改 2 金額 390"])
def test_explicit_number_wins_over_quoted_card(ready, fake_extractor, text):
    ready.send("午餐 60 全部分")
    n = len(fake_extractor.text_calls)
    assert "✏️ 已修改" in ready.send(text, quoted=ready.card_id)
    assert amounts(ready) == [12000, 39000] and len(fake_extractor.text_calls) == n


def test_explicit_number_in_receipt_quote(recorded, fake_extractor):
    recorded.send("午餐 60 全部分")
    assert "✏️ 已修改" in recorded.send("改 #2 金額 390", quoted="500")
    assert amounts(recorded) == [8640, 39000]


@pytest.mark.parametrize("text", ["刪 #2", "刪 2"])
def test_explicit_number_delete(ready, fake_extractor, text):
    ready.send("午餐 60 全部分")
    n = len(fake_extractor.text_calls)
    assert ready.send(text, quoted=ready.card_id).startswith("🗑 已刪除 #2")
    assert len(fake_extractor.text_calls) == n


def test_explicit_number_in_free_text_not_asked_as_quoted(ready, fake_extractor):
    ready.send("午餐 60 全部分")
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [command(("改", "#2 金額 390"))]
    assert "改 #2 金額 390" in ready.send("#2 的金額應該是 390", quoted=ready.card_id)
    assert quoted_flags(fake_extractor, n) == [False]


# ---- 引用的卡有好幾筆 ----

@pytest.fixture
def many(ready):
    """一則訊息記了 #1、#2（多筆的記帳回覆）。"""
    ready.send("午餐 60 全部分")
    with ready.db() as conn:
        conn.execute("INSERT INTO bot_messages SELECT group_id, message_id, 2, at FROM bot_messages "
                     "WHERE message_id=? AND seq_no=1", (ready.card_id,))
    return ready


def test_many_entries_card_edit_asks_for_number(many, fake_extractor):
    n = len(fake_extractor.text_calls)
    out = many.send("改 金額 390", quoted=many.card_id)
    assert out == "這則訊息有多筆（#1、#2），請指定編號，例：@我 改 #1 金額 350"
    assert many.send("金額 390", quoted=many.card_id) == out               # 固定格式照舊
    assert len(fake_extractor.text_calls) == n and amounts(many) == [12000, 6000]


def test_many_entries_card_bare_number_on_card_opens_that_entry(many, fake_extractor):
    n = len(fake_extractor.text_calls)
    assert many.send("改 2", quoted=many.card_id) == many.send("改 2")       # 跟沒引用一樣，開 #2
    assert "#2" in many.send("改 2", quoted=many.card_id)
    assert "請指定編號" in many.send("改 390", quoted=many.card_id)           # 卡上沒有 #390
    assert len(fake_extractor.text_calls) == n


def test_many_entries_card_new_entry_still_recorded(many, fake_extractor):
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [new_entry()]
    many.send(NEW, quoted=many.card_id)
    assert amounts(many) == [12000, 6000, 20000] and quoted_flags(fake_extractor, n) == [False]


# ---- 現況不變：固定指令不問模型（固定格式、刪、確認見 test_entry_ux.test_quote_edits_each_field）----

@pytest.mark.parametrize("text,expect", [("結算", "結算"), ("明細", "明細"), ("", "記帳")])
def test_fixed_commands_with_quoted_card(ready, fake_extractor, text, expect):
    n = len(fake_extractor.text_calls)
    out = ready.send(text, quoted=ready.card_id)
    assert expect in out and "要這樣改" not in out
    assert out == ready.send(text)                                        # 跟沒引用一樣
    assert len(fake_extractor.text_calls) == n and amounts(ready) == [12000]


def test_equal_split_with_quoted_card(ready, fake_extractor):
    n = len(fake_extractor.text_calls)
    ready.send("分 Remus 100 阿明", quoted=ready.card_id)
    assert "✏️ 已修改" in ready.send("平分", quoted=ready.card_id)
    assert [r[0] for r in ready.rows("SELECT share_minor FROM expense_shares")] == [6000, 6000]
    assert len(fake_extractor.text_calls) == n


def test_recent_images_command_not_asked_as_quoted(ready, fake_extractor):
    n = len(fake_extractor.text_calls)
    assert "圖" in ready.send("記最近 1 張 全部分", quoted=ready.card_id)
    assert len(fake_extractor.text_calls) == n


def test_typed_answer_with_quoted_card_not_asked_as_quoted(ready, fake_extractor):
    """打字回答上一題（名字打錯）時剛好引用了記帳卡：重跑的是上一題那句新帳，不拿去問是不是改引用的那筆。"""
    ready.send("宵夜 200 我跟小玉分")                                      # 模型不能用 → 規則問「小玉」是誰
    n = len(fake_extractor.text_calls)
    ready.send("小王", quoted=ready.card_id)
    assert amounts(ready) == [12000, 20000]
    assert not any(quoted_flags(fake_extractor, n))


# ---- 不是要改這筆／模型不能用 → 一般路由；新帳只記一次 ----

def test_new_entry_recorded_once(ready, fake_extractor):
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [new_entry(), new_entry()]
    assert ready.send(NEW, quoted=ready.card_id).startswith("記帳：#2 MYR 200.00")
    assert amounts(ready) == [12000, 20000]
    assert quoted_flags(fake_extractor, n) == [True, False]               # 先問是不是改這筆，再照一般記帳
    assert ready.rows("SELECT COUNT(*) FROM llm_slots")[0][0] == 0


def test_new_entry_one_slot_is_enough(ready, fake_extractor):
    """名額只有一個：第一次用完要先還，第二次才拿得到。"""
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [new_entry(), new_entry()]
    ready.send(NEW, quoted=ready.card_id)
    assert quoted_flags(fake_extractor, n) == [True, False] and amounts(ready) == [12000, 20000]


@pytest.mark.parametrize("code", ["timeout", "cli", "schema", "token"])
def test_new_entry_model_failed_uses_rules(ready, fake_extractor, code):
    """逾時、出錯、額度用完：不再問第二次（時間會用完），規則記下來。"""
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [ExtractorError(code, "x"), new_entry()]
    assert ready.send(NEW, quoted=ready.card_id).startswith("記帳：#2 MYR 200.00")
    assert amounts(ready) == [12000, 20000] and quoted_flags(fake_extractor, n) == [True]


def test_new_entry_one_slot_busy_uses_rules(ready, fake_extractor):
    fill_slots(ready)
    n = len(fake_extractor.text_calls)
    assert ready.send(NEW, quoted=ready.card_id).startswith("記帳：#2 MYR 200.00")
    assert amounts(ready) == [12000, 20000] and len(fake_extractor.text_calls) == n


def test_new_entry_model_off_uses_rules(ready, monkeypatch):
    monkeypatch.setattr(ready.client.app_state.worker, "extractor", None)
    assert ready.send(NEW, quoted=ready.card_id).startswith("記帳：#2 MYR 200.00")
    assert amounts(ready) == [12000, 20000]


def test_edit_prefix_model_failed_returns_format(ready):
    assert ready.send("改 金額 390", quoted=ready.card_id).startswith(FORMAT)
    assert amounts(ready) == [12000]


def test_chat_gets_reply(ready, fake_extractor):
    fake_extractor.text_results = [intent("chat"), intent("chat")]
    before = len(ready.line.replies)
    ready.send("這筆算很便宜了吧", quoted=ready.card_id)
    assert len(ready.line.replies) == before + 1
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [intent("chat")]
    ready.send("謝謝", quoted=ready.card_id)                              # 沒有改帳跡象：照一般路由，只問一次
    assert len(ready.line.replies) == before + 2 and quoted_flags(fake_extractor, n) == [False]


def test_two_calls_stay_in_budget(ready, fake_extractor, monkeypatch):
    """每次呼叫的時限都不超過剩下的時間，而且留得下規則備援的時間（第二次逾時還記得到）。"""
    left = iter([20.0, 12.0])
    real = worker_mod.work_left
    monkeypatch.setattr(worker_mod, "work_left", lambda s, d: next(left, None) or real(s, d))
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [new_entry(), ExtractorError("timeout", "x")]
    assert ready.send(NEW, quoted=ready.card_id).startswith("記帳：#2 MYR 200.00")
    assert [c["timeout"] for c in fake_extractor.text_calls[n:]] == [18.0, 10.0]
    assert amounts(ready) == [12000, 20000]


def test_no_time_for_second_call_uses_rules(ready, fake_extractor, monkeypatch):
    left = iter([20.0, 4.0])
    real = worker_mod.work_left
    monkeypatch.setattr(worker_mod, "work_left", lambda s, d: next(left, None) or real(s, d))
    n = len(fake_extractor.text_calls)
    fake_extractor.text_results = [new_entry()]
    assert ready.send(NEW, quoted=ready.card_id).startswith("記帳：#2 MYR 200.00")
    assert quoted_flags(fake_extractor, n) == [True]


def test_budget_gone_after_check_replies_timeout(ready, fake_extractor, monkeypatch):
    """判斷完時間已經用完：回逾時，不是默默不回。"""
    w = ready.client.app_state.worker
    real, asked = w._remaining, len(fake_extractor.text_calls)
    monkeypatch.setattr(w, "_remaining", lambda job: real(job) if len(fake_extractor.text_calls) == asked else 4)
    fake_extractor.text_results = [new_entry()]
    assert ready.send(NEW, quoted=ready.card_id) == worker_mod.TIMEOUT_TEXT
    assert amounts(ready) == [12000]


def test_route_crash_replies_failed(ready, fake_extractor, monkeypatch):
    from app import commands
    real, seen = commands.run, []

    def run(*a, **kw):
        seen.append(1)
        if len(seen) == 2:
            raise RuntimeError("boom")
        return real(*a, **kw)
    monkeypatch.setattr(commands, "run", run)
    fake_extractor.text_results = [new_entry()]
    assert ready.send(NEW, quoted=ready.card_id) == "處理失敗，請稍後再試"
    assert ready.rows("SELECT COUNT(*) FROM event_jobs WHERE state='processing'")[0][0] == 0
