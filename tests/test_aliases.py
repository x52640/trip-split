"""成員別名：新增／列出／刪除、自己 vs 管理員、全群唯一、整個詞才算、各處解析都認得。"""

from __future__ import annotations

from datetime import date

import pytest

from app import flex

from app.text_parser import parse_entry

from .conftest import ADMIN, intent


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def aliases(bot, nick):
    return bot.rows("SELECT aliases FROM members WHERE nickname=?", (nick,))[0][0]


def payer_and_shares(bot, seq=None):
    row = bot.rows("SELECT expense_id, payer_member_id FROM expenses ORDER BY seq_no DESC LIMIT 1")[0]
    ids = [r[0] for r in bot.rows("SELECT member_id FROM expense_shares WHERE expense_id=? ORDER BY member_id",
                                   (row[0],))]
    return row[1], ids


def test_add_list_delete_self(ready):
    assert "Remus 的別名：R、Re" in ready.send("別名 R Re")
    assert aliases(ready, "Remus") == '["R", "Re"]'
    assert "Remus 的別名：R、Re" in ready.send("別名")
    assert "別名：R" in ready.send("別名 刪 Re") and aliases(ready, "Remus") == '["R"]'
    assert "沒有這個別名" in ready.send("別名 刪 XX")
    assert "Remus（別名：R）" in ready.send("成員")


def test_admin_sets_others_self_cannot(ready):
    assert ready.send("別名 阿明 明仔", user="Uwang").startswith("只有管理員")
    assert "阿明 的別名：明仔" in ready.send("別名 阿明 明仔", user=ADMIN)
    assert "阿明 的別名：明仔、阿明哥" in ready.send("別名 明仔 阿明哥", user=ADMIN)    # 用別名指人
    assert "別名：阿明哥" in ready.send("別名 阿明 刪 明仔", user=ADMIN)
    assert "Remus 的別名：R" in ready.send("別名 Remus R")                         # 自己指自己也可以


@pytest.mark.parametrize("bad,msg", [("阿明", "只有管理員"), ("RM", "幣別"), ("twd", "幣別"), ("R2", "不可含"),
                                     ("小王付", "不能當"), ("我", "不能當"), ("a#b", "不可含")])
def test_alias_validation_and_uniqueness(ready, bad, msg):
    assert msg in ready.send(f"別名 {bad}")


def test_alias_unique_across_group(ready):
    ready.send("別名 R")
    assert "只有管理員" in ready.send("別名 r", user="Uming")                           # r＝Remus（casefold）
    assert "已經是 Remus 的暱稱或別名" in ready.send("別名 阿明 r", user=ADMIN)
    assert "已是 Remus 的別名" in ready.send("我是 R", user="Ujie")                      # 暱稱也不能撞別名


@pytest.mark.parametrize("text", ["RM 100 晚餐 全部分", "Grab 100 全部分", "R2 晚餐 100 全部分"])
def test_single_letter_alias_only_whole_token(text):
    p = parse_entry(text, ["remus", "r", "阿明"], date(2026, 12, 8))
    assert p.payer is None and p.error is None and p.amount == "100"


def test_alias_matches_in_rules():
    names = ["remus", "r", "阿明", "小王"]
    assert parse_entry("晚餐 100 R付 全部分", names, date(2026, 12, 8)).payer.value == "R"
    assert [w.value for w in parse_entry("晚餐 100 我跟R分", names, date(2026, 12, 8)).split.people][1] == "R"
    assert parse_entry("晚餐 100 除了 R", names, date(2026, 12, 8)).split.people[0].value == "R"


def test_alias_resolves_in_entries_repay_and_edit(ready):
    ready.send("別名 R")
    ready.send("晚餐 120 R付 我跟阿明分", user="Uwang")
    assert payer_and_shares(ready) == (1, [2, 3])
    ready.send("晚餐 90 我跟R分", user="Uwang")
    assert payer_and_shares(ready) == (3, [1, 3])
    ready.send("還款 我 給 R 100", user="Uwang")
    assert payer_and_shares(ready) == (3, [1])
    ready.send("改 #2 付款人 R", user="Uwang")
    assert ready.rows("SELECT payer_member_id FROM expenses WHERE seq_no=2")[0][0] == 1


def test_llm_member_list_includes_aliases(ready, fake_extractor):
    ready.send("別名 R Re")
    fake_extractor.text_results = [intent("chat")]
    ready.send("你好")
    members = {m.key: m.name for m in fake_extractor.text_calls[-1]["members"]}
    assert members["m1"] == "Remus（別名：R、Re）" and members["m2"] == "阿明"


def test_typo_suggestion_uses_aliases(ready, fake_line):
    ready.send("別名 阿明 明仔", user=ADMIN)
    out = ready.send("晚餐 120 明子付 全部分")
    assert out.startswith("名單上沒有「明子」") and "是名單上的「阿明」" in out     # VM-08：同一張新增卡附候選


def test_dinner_word_after_amount_is_not_a_unit():
    p = parse_entry("RM 100 晚餐 全部分", ["remus"], date(2026, 12, 8))
    assert (p.amount, p.currency, p.description) == ("100", "MYR", "晚餐")
    assert parse_entry("住宿 2 晚", ["remus"], date(2026, 12, 8)).amount is None


def test_typed_alias_answers_member_choice(ready):
    ready.send("別名 阿明 明仔", user=ADMIN)
    ready.send("晚餐 120 明子付 全部分")
    ready.send("明仔")
    assert ready.rows("SELECT payer_member_id FROM expenses")[0][0] == 2


@pytest.mark.parametrize("bad", ["還有:R", "a：b", "a|b", "a｜b"])
def test_alias_rejects_format_breaking_chars(ready, bad):
    assert "不可含" in ready.send(f"別名 {bad}") and aliases(ready, "Remus") in (None, "[]")


@pytest.mark.parametrize("bad", ["還有:R", "a：b", "a|b", "a｜b", "a;b", "a；b", "a,b", "a，b", "a、b", "a\nb", "R?"])
def test_bad_alias_chars(bad):
    from app.commands import _bad_alias, _bad_nickname
    assert _bad_alias(bad) and _bad_nickname(bad)


@pytest.mark.parametrize("bad", ["阿:明", "阿｜明", "阿；明", "阿，明"])
def test_nickname_rejects_format_breaking_chars(ready, bad):
    assert "不可含" in ready.send(f"我是 {bad}", user="Uming")


def test_direct_alias_splits_punctuation(ready):
    assert "Remus 的別名：R、Re、阿R" in ready.send("別名 R，Re、阿R")


def test_legacy_bad_alias_still_deletable(ready):
    ready.rows("UPDATE members SET aliases=? WHERE nickname='Remus'", ('["還有:R", "Re"]',))
    assert "已刪除" in ready.send("別名 刪 還有:R") and aliases(ready, "Remus") == '["Re"]'
    ready.rows("UPDATE members SET aliases=? WHERE nickname='Remus'", ('["還有:R"]',))
    assert "已刪除" in ready.send("別名 刪 還有：R")                       # 全形冒號也刪得到


# ---- 成員卡：每人一列，括號裡的「別名：」不會被拆成兩欄 ----

def test_members_message_structure_and_limits():
    from .test_flex import texts, valid
    members = [{"name": "Christopher Alexander Wellington", "aliases": [f"別名{j}號" for j in range(5)],
                "active": i != 2} for i in range(4)]
    msg = flex.members_message("👥 成員（啟用 3／預期 4，名單已確認）", members, ["未登記：Jenny（請 @我 我是 暱稱）"], "alt")
    valid(msg)
    rows = msg["contents"]["body"]["contents"]
    assert len([r for r in rows if r.get("layout") == "vertical"]) == 4
    t = texts(msg)
    assert t.count("停用") == 1 and "別名：別名0號、別名1號、別名2號、別名3號、別名4號" in t
    assert t[-1].startswith("未登記")
    big = [dict(m, name=m["name"] * 2) for m in members * 3]
    assert flex.members_message("👥", big, [], "alt") is not None


def test_text_card_does_not_split_inside_parentheses():
    from .test_flex import texts
    msg = flex.text_card("👥 成員\n1. Remus（別名：R、Re）\n付款人：阿明")
    t = texts(msg)
    assert "1. Remus（別名：R、Re）" in t                      # 整行照原樣
    assert "付款人" in t and "阿明" in t                         # 一般「標籤：值」仍拆兩欄


def test_admin_typed_add_delete_for_other_and_mention(ready):
    assert "阿傑 的別名：傑哥、JJ" in ready.send("別名 阿傑 傑哥 JJ", user=ADMIN)
    assert "已刪除；阿傑 的別名：JJ" in ready.send("別名 阿傑 刪 傑哥", user=ADMIN)
    assert "阿明 的別名：明仔" in ready.send("別名 @Uming 明仔", user=ADMIN)       # @mention 指人
    assert "已刪除；阿明 的別名：（沒有了）" in ready.send("別名 @Uming 刪 明仔", user=ADMIN)
    assert ready.send("別名 @Uming 明仔", user="Uwang").startswith("只有管理員")
    assert ready.send("別名 阿傑 刪 JJ", user="Uwang").startswith("只有管理員") and aliases(ready, "阿傑") == '["JJ"]'

