"""VM-09：還款資格、所有操作的即時權限與停用者的餘額。"""

import dataclasses

import pytest

from app import ledger
from app.commands.repayment import repay_forbidden
from app.context import Ctx
from .conftest import ADMIN, GROUP, intent
from .test_choices_flex import choice_buttons, tap
from .test_repay_card import card_text, repays


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def transfer_care(bot, mid, name):
    with bot.db() as conn:
        conn.execute("UPDATE members SET caretaker_id=? WHERE member_id=?", (bot.member_id(name), mid))


def test_caretaker_permissions(ready, settings):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    payee = ready.member_id("Remus")
    for payer, receiver in [("奶奶", "Remus"), ("Remus", "奶奶")]:
        cmd = f"還款 {payer} 給 {receiver} 10"
        assert "只有還錢的人" in ready.send(cmd, user="Ujie")
        for user in ("Uming", "Uuser1", ADMIN):
            assert "已登記" in ready.send(cmd, user=user)
    assert len(repays(ready)) == 6
    ready.send("成員停用 阿明", user=ADMIN)
    assert "請先登記" in ready.send("還款 奶奶 給 Remus 10", user="Uming")
    with ready.db() as conn:
        assert repay_forbidden(conn, settings, Ctx(GROUP, "check", "Uming", ""), mid, payee)
    assert len(repays(ready)) == 6


@pytest.mark.parametrize("payer,payee,expected", [
    ("小王", "Remus", "只有還錢的人、收錢的人或管理員可以登記這筆還款"),
    ("奶奶", "Remus", "只有還錢的人、收錢的人、奶奶的負責人或管理員可以登記這筆還款"),
    ("Remus", "奶奶", "只有還錢的人、收錢的人、奶奶的負責人或管理員可以登記這筆還款"),
    ("奶奶", "爺爺", "只有還錢的人、收錢的人、奶奶、爺爺的負責人或管理員可以登記這筆還款"),
])
def test_repayment_forbidden_message(ready, payer, payee, expected):
    ready.add_virtual("奶奶", caretaker="阿明")
    ready.add_virtual("爺爺", caretaker="小王")
    out = ready.send(f"還款 {payer} 給 {payee} 10", user="Ujie")
    assert out == expected
    assert "代加入" not in out and "有效" not in out
    assert repays(ready) == []


@pytest.mark.parametrize("party", ["line", "virtual"])
def test_inactive_fixed_command_and_edit(ready, party):
    mid = ready.member_id("阿明") if party == "line" else ready.add_virtual("阿明媽", caretaker="阿明")
    name = "阿明" if party == "line" else "阿明媽"
    ready.send(f"成員停用 {name}", user=ADMIN)
    assert "已登記" in ready.send(f"還款 {name} 給 Remus 10")
    assert "已登記" in ready.send(f"還款 Remus 給 {name} 20")
    assert "已登記" in ready.send("還款 Remus 給 小王 30")
    assert name in ready.send(f"改 #3 收款人 {name}")
    assert "已登記" in ready.send("還款 小王 給 Remus 40")
    assert name in ready.send(f"改 #4 付款人 {name}")
    assert repays(ready) == [(mid, 1, 1000, "MYR", "repayment"),
                             (1, mid, 2000, "MYR", "repayment"),
                             (1, mid, 3000, "MYR", "repayment"),
                             (mid, 1, 4000, "MYR", "repayment")]


@pytest.mark.parametrize("payer_first", [True, False])
def test_inactive_model_key(ready, fake_extractor, fake_line, payer_first):
    mid = ready.add_virtual("奶奶", caretaker="阿明", active=False)
    p, q = (mid, 1) if payer_first else (1, mid)
    fake_extractor.text_results = [intent("repay", amount="25", payer=f"m{p}", participants=[f"m{q}"])]
    ready.send("奶奶轉帳 25")
    assert "奶奶" in card_text(fake_line) and "？｜" not in card_text(fake_line)
    assert f"m{mid}" not in [m.key for m in fake_extractor.text_calls[-1]["members"]]
    assert "已登記" in tap(ready, choice_buttons(fake_line)["✅ 登記"])
    assert repays(ready) == [(p, q, 2500, "MYR", "repayment")]


@pytest.mark.parametrize("missing", ["payer", "payee"])
def test_card_inactive_with_balance_first(ready, fake_extractor, fake_line, missing):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    ready.add_virtual("爺爺", caretaker="阿明", active=False)
    assert "已登記" in ready.send("還款 奶奶 給 Remus 10")
    ready.send("成員停用 奶奶", user=ADMIN)
    fake_extractor.text_results = [intent("repay", amount="5", payer="m1" if missing == "payee" else None,
                                          participants=["m1"] if missing == "payer" else [])]
    ready.send("轉了 5")
    btn = choice_buttons(fake_line)
    assert list(btn)[0] == "奶奶"
    assert "爺爺" not in btn and "小王" in btn
    assert "已登記" in tap(ready, btn["奶奶"])
    assert repays(ready)[-1][:2] == ((mid, 1) if missing == "payer" else (1, mid))


def test_card_limit(ready, fake_extractor, fake_line):
    for n in "甲乙丙丁戊己庚辛壬癸":
        ready.add_virtual(n, caretaker="阿明", active=False)
        assert "已登記" in ready.send(f"還款 {n} 給 Remus 10")
    fake_extractor.text_results = [intent("repay", amount="5", payer="m1")]
    ready.send("我轉了 5")
    btn = choice_buttons(fake_line)
    assert list(btn)[:10] == list("甲乙丙丁戊己庚辛壬癸")
    assert len(btn) == 13 and "其他人請打字\n還款 A 給 B 金額" in card_text(fake_line)


def test_void_excluded_fixed_model_and_stale_card(ready, fake_extractor, fake_line):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    fake_extractor.text_results = [intent("repay", amount="5", payer="m1", participants=[f"m{mid}"])]
    ready.send("我轉了奶奶 5")
    btn = choice_buttons(fake_line)["✅ 登記"]
    ready.void_member(mid)
    assert "找不到" in tap(ready, btn)
    assert "找不到" in ready.send("還款 Remus 給 奶奶 5")
    # 即使旗標異常，kind=void 仍不得進選單或被模型 key 選中。
    with ready.db() as conn:
        conn.execute("UPDATE members SET registered=1, active=1 WHERE member_id=?", (mid,))
    fake_extractor.text_results = [intent("repay", amount="5", payer="m1", participants=[f"m{mid}"])]
    ready.send("我轉了奶奶 5")
    assert "奶奶" not in choice_buttons(fake_line)
    assert "還給誰" in card_text(fake_line)
    assert repays(ready) == []


@pytest.mark.parametrize("field", ["付款人", "分"])
def test_inactive_expense_still_rejected(ready, field):
    ready.send("晚餐 20 Remus 小王 分")
    ready.send("成員停用 阿明", user=ADMIN)
    out = ready.send(f"改 #1 {field} 阿明")
    assert "找不到已登記、啟用中的成員「阿明」" in out
    assert [tuple(r) for r in ready.rows("SELECT member_id, share_minor FROM expense_shares ORDER BY member_id")] == [(1, 1000), (3, 1000)]


@pytest.mark.parametrize("kind", ["expense", "repayment"])
@pytest.mark.parametrize("void", [False, True])
def test_ledger_member_eligibility(ready, kind, void):
    mid = ready.add_virtual("奶奶", active=False)
    if void:
        ready.void_member(mid)
        with ready.db() as conn:
            conn.execute("UPDATE members SET registered=1, active=1 WHERE member_id=?", (mid,))
    with ready.db() as conn:
        item = ledger.NewExpense(1, [mid], 1000, "MYR", "2026-12-20", "text", 0, kind=kind)
        allowed = kind == "repayment" and not void
        if allowed:
            assert ledger.create_expense(conn, GROUP, "C1", "Uuser1", item) == 1
        else:
            with pytest.raises(ledger.LedgerError):
                ledger.create_expense(conn, GROUP, "C1", "Uuser1", item)
        other = dataclasses.replace(item, participant_ids=[2])
        seq = ledger.create_expense(conn, GROUP, "C2", "Uuser1", other)
        exp = ledger.expense_by_seq(conn, GROUP, seq)
        if allowed:
            assert ledger.update_expense(conn, GROUP, "C3", "Uuser1", exp, {}, [mid])["shares"] == [(mid, 1000)]
        else:
            with pytest.raises(ledger.LedgerError):
                ledger.update_expense(conn, GROUP, "C3", "Uuser1", exp, {}, [mid])


@pytest.mark.parametrize("payer_first", [True, False])
def test_inactive_ambiguous_only_repay(ready, fake_extractor, fake_line, payer_first):
    mid = ready.add_virtual("奶奶", active=False)
    p, q = (mid, 1) if payer_first else (1, mid)
    fake_extractor.text_results = [intent("repay", amount="25", payer=f"m{p}", participants=[f"m{q}"])]
    ready.send("奶奶幫忙付了 25")
    btn = choice_buttons(fake_line)
    assert "奶奶已停用，只能登記還款；要記成代墊請管理員先啟用" in card_text(fake_line)
    assert len(btn) == 2 and not any("記帳" in k for k in btn)
    assert "已登記" in tap(ready, next(v for k, v in btn.items() if "還款" in k))
    assert repays(ready) == [(p, q, 2500, "MYR", "repayment")]


@pytest.mark.parametrize("action", ["改 #1 金額 20", "改 #1 幣別 TWD", "改 #1 日期 2027-01-12",
                                    "改 #1 付款人 我", "改 #1 收款人 我", "刪 #1"])
def test_former_caretaker_cannot_change_old_repayment(ready, action):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    assert "已登記" in ready.send("還款 奶奶 給 Remus 10", user="Uming")
    transfer_care(ready, mid, "小王")
    assert "這筆是你之前代奶奶登記的，你現在不是她的負責人了，請管理員修改" in ready.send(action, user="Uming")
    assert repays(ready) == [(mid, 1, 1000, "MYR", "repayment")]
    assert ready.rows("SELECT COUNT(*) FROM audit_log WHERE action IN ('update','delete')")[0][0] == 0
    assert "只有建立者或管理員" in ready.send("刪 #1", user="Uwang")
    assert "已刪除 #1" in ready.send("刪 #1", user=ADMIN)


def test_after_change_rechecks_parties(ready):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    ready.send("還款 奶奶 給 Remus 10", user="Uming")
    assert "只有還錢的人" in ready.send("改 #1 付款人 小王", user="Uming")
    assert repays(ready) == [(mid, 1, 1000, "MYR", "repayment")]
    assert "已刪除 #1" in ready.send("刪 #1", user="Uming")


@pytest.mark.parametrize("direction,word", [("奶奶 給 Remus", "應收"), ("Remus 給 奶奶", "應付")])
@pytest.mark.parametrize("in_default", [True, False])
def test_deactivate_balance_reminder(ready, direction, word, in_default):
    ready.add_virtual("奶奶", caretaker="阿明", in_default=in_default)
    ready.send(f"還款 {direction} 1000 JPY")
    out = ready.send("成員停用 奶奶", user=ADMIN)
    assert f"奶奶還有 JPY 1,000 {word}；停用後不分新帳，舊的錢照樣可以登記還款" in out


def test_stale_delete_and_model_edit_cards(ready, fake_line, fake_extractor):
    from .test_entry_ux import last_id, plain
    from .test_natural_commands import cmd

    mid = ready.add_virtual("奶奶", caretaker="阿明")
    ready.send("還款 奶奶 給 Remus 10", user="Uming")
    original = last_id(fake_line)
    assert "確定刪除" in tap(ready, f"cmd=delete&seq=1&tr={ready.tr}", user="Uming")
    fake_extractor.text_results = [cmd(("改", "金額 20"))]
    plain(ready, "這筆其實是二十塊", quoted=original, user="Uming")
    execute = choice_buttons(fake_line)["✅ 執行"]
    transfer_care(ready, mid, "小王")
    for data in (execute, f"cmd=delete&seq=1&tr={ready.tr}", f"cmd=delete_yes&seq=1&tr={ready.tr}"):
        assert "你現在不是她的負責人" in tap(ready, data, user="Uming")
    plain(ready, "金額 20", quoted=original, user="Uming")
    assert "你現在不是她的負責人" in fake_line.texts()[-1]
    assert repays(ready) == [(mid, 1, 1000, "MYR", "repayment")]


def test_former_caretaker_stale_repay_card(ready, fake_line, fake_extractor):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    fake_extractor.text_results = [intent("repay", amount="25", payer=f"m{mid}", participants=["m1"])]
    ready.send("奶奶還了 Remus 25", user="Uming")
    ok = choice_buttons(fake_line)["✅ 登記"]
    transfer_care(ready, mid, "小王")
    assert "只有還錢的人" in tap(ready, ok, user="Uming")
    assert repays(ready) == []


def test_ambiguous_card_issued_before_deactivation(ready, fake_line, fake_extractor):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    fake_extractor.text_results = [intent("repay", amount="25", payer="m1", participants=[f"m{mid}"])]
    ready.send("我幫奶奶付了25")
    btn = next(v for k, v in choice_buttons(fake_line).items() if "記帳" in k)
    ready.send("成員停用 奶奶", user=ADMIN)
    assert "啟用中" in tap(ready, btn)
    assert repays(ready) == []


def test_ambiguous_expense_card_rejects_deactivated_caretaker(ready, fake_line, fake_extractor):
    from app.entries import NOT_REGISTERED

    mid = ready.add_virtual("奶奶", caretaker="阿明")
    fake_extractor.text_results = [intent("repay", amount="25", payer=f"m{mid}", participants=["m1"])]
    ready.send("奶奶幫 Remus 付了25", user="Uming")
    buttons = choice_buttons(fake_line)
    assert any("還款" in label for label in buttons)
    expense_btn = next(v for k, v in buttons.items() if "記帳" in k)
    assert "已停用 阿明" in ready.send("成員停用 阿明", user=ADMIN)
    out = tap(ready, expense_btn, user="Uming")
    assert ready.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    assert out.splitlines()[0] == NOT_REGISTERED


def test_permission_rejects_invalid_parties_and_caretaker_kind(ready, settings):
    mid = ready.add_virtual("奶奶", caretaker="阿明")
    real = ready.member_id("小王")
    other = ready.raw_member(group=GROUP, kind="line", registered=0, active=1)
    dead = ready.add_virtual("爺爺")
    ready.void_member(dead)
    with ready.db() as conn:
        conn.execute("UPDATE members SET caretaker_id=? WHERE member_id=?", (ready.member_id("阿明"), real))
        conn.execute("UPDATE members SET registered=1 WHERE member_id=?", (dead,))
        ctx = Ctx(GROUP, "check", "Uming", "")
        assert repay_forbidden(conn, settings, ctx, real, 1).result["error"] == "forbidden"
        ctx.user_id = ADMIN
        for invalid in (999, other, dead):
            assert repay_forbidden(conn, settings, ctx, invalid, 1).result["error"] == "member"
        assert repay_forbidden(conn, settings, ctx, mid, mid).result["error"] == "repay_invalid"


def test_deactivate_settled_no_reminder(ready):
    ready.add_virtual("奶奶", caretaker="阿明")
    ready.send("還款 奶奶 給 Remus 10")
    ready.send("還款 Remus 給 奶奶 10")
    assert "舊的錢照樣可以登記還款" not in ready.send("成員停用 奶奶", user=ADMIN)
