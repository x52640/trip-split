"""口語指令：規則認得常見說法；LLM 判斷出的指令 → 確認卡 → 執行（照一般指令路徑）；一句多個指令。"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from app.extractor.base import ExtractorError, parse_text_intent

from .conftest import ADMIN, intent
from .test_choices_flex import choice_buttons, tap


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def cmd(*pairs) -> dict:
    return {**intent("command"), "commands": [{"name": n, "args": a} for n, a in pairs]}


def aliases(bot, nick):
    return json.loads(bot.rows("SELECT aliases FROM members WHERE nickname=?", (nick,))[0][0] or "[]")


def fx(bot):
    return bot.rows("SELECT MAX(num) FROM fx_rates_set WHERE code='MYR' AND base='TWD'")[0][0]


# 口語說法平常一律交給 LLM；以下規則只在 LLM 失敗／逾時／名額滿時當備援（fake_extractor 沒預設結果＝LLM 失敗）
@pytest.mark.parametrize("text,want", [("我的別名 R are", ["R", "are"]), ("我的別名 R", ["R"]),
                                       ("別名是 R", ["R"]), ("設別名 R、Re", ["R", "Re"]),
                                       ("幫我加別名 R", ["R"]), ("我也叫 R 跟 Re", ["R", "Re"]),
                                       ("我的別名還有：R，Re", ["R", "Re"]), ("我的別名是：R、Re", ["R", "Re"]),
                                       ("我也叫 R", ["R"]), ("幫我加別名：R,Re", ["R", "Re"]),
                                       ("我的別名也有 R；Re", ["R", "Re"])])
def test_alias_variants_rule_fallback(ready, fake_extractor, text, want):
    assert "Remus 的別名" in ready.send(text)
    assert aliases(ready, "Remus") == want and len(fake_extractor.text_calls) == 1   # 先問過 LLM（失敗）


@pytest.mark.parametrize("text", ["我的別名還有：R，Re", "我的別名 R are", "我也叫 R"])
def test_colloquial_alias_goes_to_llm_first(ready, fake_extractor, text):
    fake_extractor.text_results = [cmd(("別名", "R Re"))]
    assert "Remus 的別名：R、Re" in ready.send(text)                  # 只幫自己加：不用確認卡，直接設
    assert fake_extractor.text_calls[0]["text"] == text and aliases(ready, "Remus") == ["R", "Re"]


@pytest.mark.parametrize("text", ["我的別名有哪些？", "我的別名是什麼", "我的別名還有哪些", "我的別名有R嗎",
                                  "我也叫什麼？", "我的別名是 R:Re｜X"])
def test_alias_questions_never_set_by_rule(text):
    from app.commands import canonical
    from app.text_parser import normalize
    out = canonical(normalize(text))
    assert out is None or out[0] == "別名"                           # 不會變成「設定別名」


def test_alias_question_fallback_lists(ready, fake_extractor):
    ready.send("別名 R")
    assert "Remus 的別名：R" in ready.send("我的別名有哪些？") and aliases(ready, "Remus") == ["R"]


def test_llm_alias_with_punctuation_cleaned(ready, fake_extractor):
    fake_extractor.text_results = [cmd(("別名", "R，Re、阿R；"))]
    ready.send("隨便一句")
    assert aliases(ready, "Remus") == ["R", "Re", "阿R"]


def test_llm_alias_for_other_or_delete_still_confirms(ready, fake_extractor):
    ready.send("別名 R")
    fake_extractor.text_results = [cmd(("別名", "刪 R"))]
    assert "要這樣設定嗎" in ready.send("R 不要了") and aliases(ready, "Remus") == ["R"]
    fake_extractor.text_results = [cmd(("別名", "阿明 明仔"))]
    assert "要這樣設定嗎" in ready.send("阿明也叫明仔", user=ADMIN)


@pytest.mark.parametrize("text", ["我的暱稱是 阿明哥", "暱稱 阿明哥", "我的暱稱改成阿明哥"])
def test_nickname_variants_rule_fallback(ready, fake_extractor, text):
    ready.send(text, user="Uming")
    assert ready.rows("SELECT 1 FROM members WHERE nickname='阿明哥'") and len(fake_extractor.text_calls) == 1


def test_llm_nickname_runs_directly(ready, fake_extractor):
    fake_extractor.text_results = [cmd(("我是", "阿明哥"))]
    assert "暱稱已改為：阿明哥" in ready.send("叫我阿明哥就好", user="Uming")


def test_wo_jiao_asks_first(ready, fake_line):
    reply = ready.send("我叫阿明哥", user="Uming")
    assert "要這樣設定嗎" in reply and "我是 阿明哥" in reply
    assert not ready.rows("SELECT 1 FROM members WHERE nickname='阿明哥'")
    assert "✅ 執行" in choice_buttons(fake_line)
    assert "✅" in ready.send("執行", user="Uming")                      # 打字回答也可以
    assert ready.rows("SELECT 1 FROM members WHERE nickname='阿明哥'")


@pytest.mark.parametrize("text", ["匯率設 8.5", "匯率改成 8.5", "幫我把匯率設成 8.5", "匯率設為8.5"])
def test_fx_variants_by_rule(ready, text):
    assert "匯率設為 1 MYR = 8.5 TWD" in ready.send(text, user=ADMIN)
    assert fx(ready) is not None


def test_roster_and_members_variants(ready):
    assert "Remus" in ready.send("成員名單") and "阿明" in ready.send("有誰")


def test_llm_command_confirm_then_execute(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd(("還款", "我 給 阿明 700"))]
    reply = ready.send("錢已經轉給阿明了 700")
    assert "要這樣設定嗎" in reply and "還款 我 給 阿明 700" in reply
    data = choice_buttons(fake_line)["✅ 執行"]
    quick = fake_line.replies[-1]["messages"][-1]["quickReply"]["items"]
    assert [q["action"]["label"] for q in quick] == ["✅ 執行", "取消"]
    assert "✅ 還款 我 給 阿明 700" in tap(ready, data)
    assert "已經處理過" in tap(ready, data)


def test_llm_command_cancel_and_other_user(ready, fake_extractor, fake_line):
    ready.send("別名 R")
    fake_extractor.text_results = [cmd(("別名", "刪 R"))]
    ready.send("R 這個名字不要了")
    btn = choice_buttons(fake_line)
    assert "只有發問的人" in tap(ready, btn["✅ 執行"], user="Uwang")
    assert tap(ready, btn["取消"]) == "好，已取消" and aliases(ready, "Remus") == ["R"]


def test_read_only_runs_immediately(ready, fake_extractor):
    fake_extractor.text_results = [cmd(("成員", None))]
    reply = ready.send("目前有哪些人")
    assert "阿明" in reply and "要這樣設定嗎" not in reply
    assert not ready.rows("SELECT 1 FROM pending_choices")


def test_non_admin_other_alias_dropped_from_card(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd(("別名", "阿明 明仔"), ("別名", "小王王"))]
    card = ready.send("幫阿明取別名明仔，我也叫小王王", user="Uwang")
    assert "別名 阿明 明仔：只有管理員可以幫別人設別名（略過）" in card and "指令：別名 小王王" in card
    out = tap(ready, choice_buttons(fake_line)["✅ 執行"], user="Uwang")
    assert "✅ 別名 小王王" in out and "阿明" not in out
    assert aliases(ready, "阿明") == [] and aliases(ready, "小王") == ["小王王"]


# ---- 管理員用口語幫別人設／刪別名：一律確認卡（寫明改誰的），非管理員先擋 ----

@pytest.mark.parametrize("text", ["幫阿明加別名 明仔、阿明哥", "阿明的別名是 明仔、阿明哥", "把明仔、阿明哥設成阿明的別名"])
def test_admin_llm_alias_for_other_confirms_then_applies(ready, fake_extractor, fake_line, text):
    fake_extractor.text_results = [cmd(("別名", "阿明 明仔 阿明哥"))]
    card = ready.send(text, user=ADMIN)
    assert "要這樣設定嗎" in card and "別名 阿明 明仔 阿明哥（改 阿明 的別名）" in card
    assert aliases(ready, "阿明") == []                                   # 還沒按：不生效
    out = tap(ready, choice_buttons(fake_line)["✅ 執行"], user=ADMIN)
    assert "❌" not in out and aliases(ready, "阿明") == ["明仔", "阿明哥"]


def test_registered_admin_llm_alias_for_other_confirms(ready, fake_extractor, fake_line):
    ready.send("我是 老大", user=ADMIN)
    fake_extractor.text_results = [cmd(("別名", "阿明 明仔"))]
    assert "要這樣設定嗎" in ready.send("幫阿明加別名明仔", user=ADMIN)    # 有登記的管理員也不直接跑
    assert aliases(ready, "阿明") == []
    tap(ready, choice_buttons(fake_line)["✅ 執行"], user=ADMIN)
    assert aliases(ready, "阿明") == ["明仔"]
    fake_extractor.text_results = [cmd(("別名", "老大哥"))]
    assert "老大 的別名：老大哥" in ready.send("我也叫老大哥", user=ADMIN)   # 幫自己加：照舊直接跑


def test_admin_llm_alias_delete_and_replace_for_other(ready, fake_extractor, fake_line):
    set_aliases(ready, "阿明", ["明仔", "阿明哥"])
    fake_extractor.text_results = [cmd(("別名", "阿明 刪 明仔"))]
    assert "（改 阿明 的別名）" in ready.send("阿明的別名明仔刪掉", user=ADMIN)
    tap(ready, choice_buttons(fake_line)["✅ 執行"], user=ADMIN)
    assert aliases(ready, "阿明") == ["阿明哥"]
    fake_extractor.text_results = [cmd(("別名", "阿明 刪 阿明哥"), ("別名", "阿明 小明"))]
    ready.send("阿明的別名阿明哥改成小明", user=ADMIN)
    out = tap(ready, choice_buttons(fake_line)["✅ 全部執行"], user=ADMIN)
    assert "❌" not in out and aliases(ready, "阿明") == ["小明"]


def test_non_admin_llm_alias_for_other_refused_without_card(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd(("別名", "阿明 明仔"))]
    out = ready.send("幫阿明加別名明仔", user="Uwang")
    assert out.startswith("只有管理員可以幫別人設別名") and "要這樣設定嗎" not in out
    assert aliases(ready, "阿明") == []


def test_admin_llm_alias_mention_target(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd(("別名", "@阿明 明仔"))]          # LLM 看到的是「@阿明」
    card = ready.send("@Uming 的別名是明仔", user=ADMIN)
    assert "（改 阿明 的別名）" in card
    tap(ready, choice_buttons(fake_line)["✅ 執行"], user=ADMIN)
    assert aliases(ready, "阿明") == ["明仔"]


def test_prompt_teaches_alias_for_other():
    p = Path("app/extractor/prompt_text.md").read_text()
    assert '"帥哥馬克 M 小馬"' in p and '"帥哥馬克 刪 M"' in p


def test_fx_by_llm_needs_admin(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd(("匯率", "8.5"))]
    ready.send("匯率幫我弄成八點五那個 8.5")
    out = tap(ready, choice_buttons(fake_line)["✅ 執行"])
    assert "❌" in out and "只有管理員" in out and fx(ready) is None


def test_owner_sentence_multi_commands(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd(("我是", "Remus"), ("別名", "R 或 林林"))]
    reply = ready.send("我叫Remus，也較R 或 林林")
    assert fake_extractor.text_calls, "應交給 LLM（規則不該吃下整句）"
    assert "別名 R 林林" in reply and "暱稱維持 Remus" in reply and "我是 Remus" not in reply
    data = choice_buttons(fake_line)["✅ 全部執行"]
    out = tap(ready, data)
    assert "✅ 別名 R 林林" in out and aliases(ready, "Remus") == ["R", "林林"]


def test_missing_args_teaches_format(ready, fake_extractor):
    fake_extractor.text_results = [cmd(("別名", None))]
    assert "@我 別名 R Re" in ready.send("我想要別名")


def test_unregistered_cannot_command(ready, fake_extractor):
    fake_extractor.text_results = [cmd(("別名", "X"))]
    assert "要這樣設定嗎" not in ready.send("給我取別名 X", user="Ustranger")


def test_schema_limits():
    base = {**intent("command"), "commands": []}
    with pytest.raises(ExtractorError):
        parse_text_intent(base)
    with pytest.raises(ExtractorError):
        parse_text_intent({**base, "commands": [{"name": "別名", "args": "R"}] * 4})
    with pytest.raises(ExtractorError):
        parse_text_intent({**base, "commands": [{"name": "rm -rf", "args": None}]})
    ti = parse_text_intent(cmd(("我是", "Remus"), ("別名", "R 林林")))
    assert ti.commands == [("我是", "Remus"), ("別名", "R 林林")]


def test_prompt_lists_features_and_never_chat_for_commands():
    """功能都列在 prompt 裡；想用指令 → command，不能當成閒聊（閒聊只回固定一句）。"""
    p = Path("app/extractor/prompt_text.md").read_text()
    assert 'If the user wants one, use "command", never "chat"' in p
    assert "匯率 8.5" not in p and '"JPY 0.21"' in p                    # 多幣別後設匯率要寫幣別
    for word in ("R Re", "我是 X", "匯率 CODE 數字", "還款 我 給 阿明 700", "我叫Remus，也較R 或 林林"):
        assert word in p


def test_conjunction_inside_name_not_split(ready):
    ready.send("我的別名 阿和")
    assert aliases(ready, "Remus") == ["阿和"]


def test_members_card_one_row_per_member(ready, fake_line):
    from app import flex

    from .test_flex import texts, valid
    ready.send("別名 R Re")
    reply = ready.send("成員")
    assert "1. Remus（別名：R、Re）" in reply                        # 純文字備援不變
    msg = fake_line.replies[-1]["messages"][0]
    assert msg["type"] == "flex"
    valid(msg)
    t = texts(msg)
    assert "1. Remus" in t and "別名：R、Re" in t and not any("（別名" in x for x in t)
    assert flex._size(msg) < flex.MAX_BUBBLE_BYTES


# ---- 換別名（刪舊的、加新的）：LLM 漏掉刪除時程式也要擋，不能默默只加 ----

def set_aliases(bot, nick, names):
    with bot.db() as conn:
        conn.execute("UPDATE members SET aliases=? WHERE nickname=?", (json.dumps(names, ensure_ascii=False), nick))


REPLACE_TEXT = "我的別名刪掉「還有:R」，改成「R」"


@pytest.mark.parametrize("text", [REPLACE_TEXT, "把別名 Re 改成 R", "Re 換成 R", "Re 不要了，用 R", "移除 Re 加 R"])
def test_replace_wording_confirms_even_if_llm_only_adds(ready, fake_extractor, text):
    set_aliases(ready, "Remus", ["還有:R", "Re"])
    fake_extractor.text_results = [cmd(("別名", "R"))]                   # LLM 漏了刪除
    assert "要這樣設定嗎" in ready.send(text)
    assert aliases(ready, "Remus") == ["還有:R", "Re"]                    # 沒有默默加上 R


def test_llm_alias_replace_two_commands_via_card(ready, fake_extractor, fake_line):
    set_aliases(ready, "Remus", ["還有:R", "Re"])
    fake_extractor.text_results = [cmd(("別名", "刪 「還有:R」"), ("別名", "「R」"))]
    reply = ready.send(REPLACE_TEXT)
    assert "別名 刪 還有:R" in reply and "別名 R" in reply
    out = tap(ready, choice_buttons(fake_line)["✅ 全部執行"])
    assert "❌" not in out and aliases(ready, "Remus") == ["Re", "R"]


def test_alias_replace_when_new_already_present_is_noop(ready, fake_extractor, fake_line):
    set_aliases(ready, "Remus", ["還有:R", "R"])
    fake_extractor.text_results = [cmd(("別名", "刪 還有:R"), ("別名", "R"))]
    ready.send(REPLACE_TEXT)
    out = tap(ready, choice_buttons(fake_line)["✅ 全部執行"])
    assert "❌" not in out and aliases(ready, "Remus") == ["R"]


def test_legacy_colon_alias_deletable_via_llm(ready, fake_extractor, fake_line):
    set_aliases(ready, "Remus", ["還有:R"])
    fake_extractor.text_results = [cmd(("別名", "刪 「還有:R」"))]
    assert "別名 刪 還有:R" in ready.send("把還有:R 這個別名刪掉")
    tap(ready, choice_buttons(fake_line)["✅ 執行"])
    assert aliases(ready, "Remus") == []


def test_alias_args_quotes_and_delete():
    from app.commands import _alias_args
    assert _alias_args("刪 「還有:R」 \"Re\"") == "刪 還有:R Re"
    assert _alias_args("「R」，『阿R』") == "R 阿R"


def test_alias_delete_command_strips_quotes(ready):
    set_aliases(ready, "Remus", ["還有:R"])
    ready.send("別名 刪 「還有:R」")
    assert aliases(ready, "Remus") == []


def test_prompt_teaches_alias_replace():
    p = Path("app/extractor/prompt_text.md").read_text()
    assert "我的別名刪掉「還有:R」，改成「R」" in p and '"args":"刪 還有:R"' in p and "never drop the delete" in p


# ---- 固定指令開頭、參數是口語 → 交給 LLM；LLM 不可用時照舊回格式錯誤 ----

PROD_TEXTS = ["我是 Remus, 別名 R", "我是 Remus,別名 R"]


@pytest.mark.parametrize("text", PROD_TEXTS)
def test_register_plus_alias_sentence_goes_to_llm(ready, fake_extractor, fake_line, text):
    fake_extractor.text_results = [cmd(("我是", "Remus"), ("別名", "R"))]
    reply = ready.send(text)
    assert fake_extractor.text_calls and fake_extractor.text_calls[0]["text"] == text
    assert "暱稱不可含" not in reply and "暱稱維持 Remus" in reply and "別名 R" in reply
    out = tap(ready, choice_buttons(fake_line)["✅ 全部執行"])
    assert "✅ 別名 R" in out and "❌" not in out and aliases(ready, "Remus") == ["R"]
    assert ready.rows("SELECT nickname FROM members WHERE line_user_id='Uuser1'")[0][0] == "Remus"


@pytest.mark.parametrize("text", PROD_TEXTS)
def test_register_plus_alias_sentence_llm_down_keeps_format_error(ready, fake_extractor, text):
    reply = ready.send(text)                                  # 沒預設結果＝LLM 失敗 → 規則備援
    assert fake_extractor.text_calls and "暱稱不可含空白" in reply and aliases(ready, "Remus") == []


def test_unregistered_register_plus_alias_gets_card(ready, fake_extractor, fake_line):
    fake_extractor.text_results = [cmd(("我是", "小美"), ("別名", "美美"))]
    ready.send("我是 小美, 別名 美美", user="Unew")
    out = tap(ready, choice_buttons(fake_line)["✅ 全部執行"], user="Unew")
    assert "❌" not in out and aliases(ready, "小美") == ["美美"]


@pytest.mark.parametrize("text", ["我是 Remus", "別名 R Re", "別名 刪 還有:R"])
def test_clean_fixed_commands_stay_rule_handled(ready, fake_extractor, text):
    if "還有:R" in text:
        set_aliases(ready, "Remus", ["還有:R"])
    ready.send(text)
    assert not fake_extractor.text_calls
    assert aliases(ready, "Remus") == ([] if "刪" in text else ["R", "Re"] if "別名" in text else [])


# 每個指令的決定：True＝口語或參數對不上格式、交給 LLM；False＝規則處理（格式對，或只是打錯一點照舊回格式提示）
@pytest.mark.parametrize("text,defer", [
    ("我是 Remus, 別名 R", True), ("我是 Remus,別名 R", True), ("我是Remus別名R", True),
    ("我是 小 王", True), ("我是不是欠阿明錢", True), ("我是 Remus", False), ("我是 R2D2", False),
    ("我是", False), ("我是 #1", False),
    ("別名 R Re", False), ("別名 刪 還有:R", False), ("別名 帥哥馬克 刪 馬克", False), ("別名 R2", False),
    ("別名 R, 我是 Remus", True), ("別名 改成 R", True), ("別名 有哪些", True), ("別名 我 也是 R", True),
    ("明細", False), ("明細 今天", False), ("明細 今天 第2頁", False), ("明細 2027-1-9", False),
    ("明細 這週", True), ("明細給我看", True),
    ("確認 #12", False), ("確認 12a", False), ("確認名單", True), ("確認 #12 了", False),
    ("還款 小王 給 Remus 700", False), ("還款 小王給Remus七百元 7", False), ("還款 我給 ⟦0⟧ 150元", False), ("還款 我給 阿明 150 元了", True), ("還款 怎麼記", True),
    ("還款", False),
    ("匯率 8.5", False), ("匯率 平均", False), ("匯率 刪 2", False), ("匯率 8.5元", True), ("匯率 50", False),
    ("匯率 現在多少", True),
    ("改 #2 金額 abc", False), ("刪 #12", False), ("刪 別名 R", True), ("改 晚餐的金額", True),
    ("成員停用 阿明", False), ("成員停用 阿明 跟 小王", True), ("成員停用 阿明、小王", True),
    ("結算 台幣", False),
])
def test_defers_to_llm_decisions(text, defer):
    from app.commands import defers_to_llm
    assert defers_to_llm(text) is defer


@pytest.mark.parametrize("text,old", [("明細 這週", "格式：明細"), ("確認名單", "格式：確認 #12"),
                                      ("刪 別名 R", "修改格式"), ("成員停用 阿明 跟 小王", "只有管理員")])
def test_deferred_commands_llm_down_keep_old_reply(ready, fake_extractor, text, old):
    assert old in ready.send(text) and fake_extractor.text_calls


def test_deferred_detail_goes_to_llm(ready, fake_extractor):
    fake_extractor.text_results = [cmd(("成員", None))]
    assert "阿明" in ready.send("明細 這週有誰") and fake_extractor.text_calls


def test_llm_single_command_that_defers_does_not_loop(ready, fake_extractor):
    fake_extractor.text_results = [cmd(("明細", "這週"))]          # 唯讀直接跑，但參數還是口語 → 規則回格式
    assert "格式：明細" in ready.send("給我看這週明細") and len(fake_extractor.text_calls) == 1


def test_near_miss_keeps_format_hint_without_llm(ready, fake_extractor):
    assert "修改格式" in ready.send("改 #2 金") and not fake_extractor.text_calls
    assert "暱稱不可含" in ready.send("我是 R2D2") and not fake_extractor.text_calls


def test_prompt_has_register_plus_alias_example():
    p = Path("app/extractor/prompt_text.md").read_text()
    assert '"我是 Remus, 別名 R"' in p


# 「我是X」沒空格：X 剛好是現有暱稱／別名才走規則；其他交給 LLM（LLM 不可用時照舊登記）
@pytest.fixture
def solo(bot):
    bot.setup_roster(names=(("Uuser1", "Remus"),), confirm=False)
    bot.n = 100
    return bot


def test_wo_shi_shuo_goes_to_llm(solo, fake_extractor):
    fake_extractor.text_results = [{**intent("chat"), "reply": "好的"}]
    solo.send("我是說晚餐要分")
    assert fake_extractor.text_calls
    assert solo.rows("SELECT nickname FROM members WHERE line_user_id='Uuser1'")[0][0] == "Remus"


def test_wo_shi_no_space_new_user_goes_to_llm(solo, fake_extractor):
    fake_extractor.text_results = [cmd(("我是", "阿明"))]
    assert "已登記：阿明" in solo.send("我是阿明", user="Unew")
    assert fake_extractor.text_calls and fake_extractor.text_calls[0]["text"] == "我是阿明"


def test_wo_shi_no_space_llm_down_old_behavior(solo, fake_extractor):
    assert "已登記：阿明" in solo.send("我是阿明", user="Unew") and fake_extractor.text_calls


def test_wo_shi_no_space_existing_name_rule(solo, fake_extractor):
    assert "暱稱已改為：Remus" in solo.send("我是Remus") and not fake_extractor.text_calls
    assert "已被使用" in solo.send("我是Remus", user="Unew") and not fake_extractor.text_calls
