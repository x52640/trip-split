"""RP-02 總結算的台幣轉帳湊整數元：每筆帳、每人淨額照舊有小數，只有「誰轉給誰多少」是整數元；照單轉完就是已結清。

名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)；群組結算幣別 TWD。
"""

from __future__ import annotations

import dataclasses
import json
import random

import pytest

from app import commands, flex, group_conf, intent, joint, ledger, ledger_web, purge, report, settle
from app.commands import settle_fx
from app.commands.views import query_view
from app.context import Ctx
from app.settle import WHOLE_NOTE, Exp, Unit, derive, whole_twd

from .conftest import ADMIN, GROUP
from .test_compact_cards import URL, _fits
from .test_flex import texts
from .test_fx_usd_bridge import set_pair
from .test_joint_settle import together
from .test_liff_repay import (NODE, TWELVE, USERS, _gs, add, last_messages, make_app, page, ready,  # noqa: F401
                              repays, say, set_group, settings, settle_card, signed, verifier)
from .test_multi_currency_b import _walk, tap
from .test_report import settle_part, web_text

DONE = f"目前大家都結清了 🎉\n{WHOLE_NOTE}"


def derivs_of(bot, settings) -> list:
    with bot.db() as conn:
        return settle_fx.compute(conn, _gs(conn, settings), GROUP, ledger.settle_expenses(conn, GROUP))[0]


def pay_all(bot, settings, people=tuple(USERS.values()), rnd=None) -> list[str]:
    """每個要付錢的人開登記還款網頁，把自己那幾筆送出（單子都是同一個時間開的）→ 每次的回覆。"""
    slips = {}
    for u in people:
        for i in page(bot, settings, u).get("items", []):
            if i["say"].startswith("我已經把錢轉給"):
                assert i["currency"] != "TWD" or i["amount"].endswith(".00")
                slips.setdefault(i["text"], u)                       # 一起結算的人看到同一筆，只送一次
    slips = list(slips.items())
    if rnd:
        rnd.shuffle(slips)
    return [say(bot, t, u) for t, u in slips]


def ctx_of(user="Uuser1", text="") -> Ctx:
    return Ctx(group_id=GROUP, event_id="C1", user_id=user, text=text, event_at="2027-01-10T00:00:00Z")


def personal(bot, settings, user) -> str:
    with bot.db() as conn:
        return query_view(conn, _gs(conn, settings), ctx_of(user), "personal").texts[0]


def candidates(bot, settings) -> list[str]:
    """還款卡「誰還的錢？」的人名順序。"""
    payload = {"payer": None, "payee": None, "amount_minor": 10000, "currency": "TWD", "cur_choices": [],
               "foreign": None, "date": None, "ambiguous": False, "description": None, "said": "x"}
    with bot.db() as conn:
        r = intent.repay_card(conn, _gs(conn, settings), ctx_of(), payload)
        conn.rollback()
    return [a["label"] for a in r.quick][:-1]


def end_card(bot) -> str:
    return tap(bot, purge.pb("x", "end", bot.tr)["data"], user=ADMIN)


# ---- 湊整 ----

@pytest.mark.parametrize("net,want", [
    ({1: 66666, 2: -33333, 3: -33333}, {1: 66600, 2: -33300, 3: -33300}),        # 1000 元三人分：零頭大的（67）先往上
    ({1: 66733, 2: -33367, 3: -33366}, {1: 66700, 2: -33400, 3: -33300}),        # 1001 元三人分
    ({1: 66600, 2: -33300, 3: -33300}, {1: 66600, 2: -33300, 3: -33300}),        # 本來就是整數元：不動
    ({1: 66, 2: -33, 3: -33}, {1: 0, 2: 0, 3: 0}),                               # 大家都差不到 1 元 → 都是 0
    ({1: -99, 2: 99}, {1: 0, 2: 0}),
    ({1: -100, 2: 100}, {1: -100, 2: 100}),                                      # 剛好 1 元不算零頭
    ({1: 35250, 2: -35250}, {1: 35300, 2: -35300}),                              # 同零頭：要收錢的先往上，352.50 → 353
    ({1: -35250, 2: 35250}, {1: -35300, 2: 35300}),                              # 跟誰的編號小無關
    ({1: -35250, 2: -35250, 3: 70500}, {1: -35200, 2: -35300, 3: 70500}),        # 兩個人欠一樣多：合計要對，只好差 1 元
    ({1: 35250, 2: -35210, 3: -40}, {1: 35200, 2: -35200, 3: 0}),                # 欠不到 1 元的先變成 0
    ({1: -35250, 2: 35160, 3: 90}, {1: -35200, 2: 35200, 3: 0}),                 # 應收不到 1 元的最後才往上
    ({1: -90, 2: -90, 3: -90, 4: 270}, {1: 0, 2: -100, 3: -100, 4: 200}),        # 都很小時有人要轉 1 元（已知的代價）
    ({1: -1, 2: -9950, 3: 9951}, {1: 0, 2: -10000, 3: 10000}),                   # 只欠 0.01 元也是先變成 0
    ({}, {}),
])
def test_whole_twd_by_hand(net, want):
    assert whole_twd(net) == want


def test_whole_twd_random():
    """合計 0、整數元、差不到 1 元、不會變號。"""
    rnd = random.Random(1)
    for _ in range(3000):
        top = rnd.choice([120, 5000, 1_000_000])
        net = {m: rnd.randint(-top, top) for m in rnd.sample(range(1, 40), rnd.randint(1, 11))}
        net[99] = -sum(net.values())
        out = whole_twd(net)
        assert out.keys() == net.keys() and sum(out.values()) == 0
        assert all(v % 100 == 0 and abs(v - net[m]) < 100 and v * net[m] >= 0 for m, v in out.items())


def test_whole_twd_refuses_unbalanced():
    with pytest.raises(AssertionError):
        whole_twd({1: 5050, 2: -4000})


def test_only_twd_group_changes():
    """湊整只動台幣那一組的轉帳；應負擔、實付、淨額、驗算照舊，其他幣別（含沒有小數的日圓）一分都不變。"""
    exps = [Exp(1, "TWD", 100000, 1, ((1, 33334), (2, 33333), (3, 33333))),
            Exp(2, "MYR", 10000, 1, ((1, 3334), (2, 3333), (3, 3333))),
            Exp(3, "JPY", 100000, 1, ((1, 33400), (2, 33300), (3, 33300)))]
    jpy, myr, twd = derive(exps)[0]
    assert twd.balances == {1: 66666, 2: -33333, 3: -33333} and twd.people[2].owed == 33333
    assert twd.transfers == [(2, 1, 33300), (3, 1, 33300)] and twd.rounded
    assert myr.transfers == [(2, 1, 3333), (3, 1, 3333)] and myr.pay == myr.balances and not myr.rounded
    assert jpy.transfers == [(2, 1, 33300), (3, 1, 33300)] and not jpy.rounded


def test_rounding_is_per_unit_not_per_person():
    """兩人各欠 333.33、一起結算 → 單位 666.66 → 667；先各自湊整再加會變 666。"""
    unit = Unit((2, 3))
    (d,), _ = derive([Exp(1, "TWD", 100000, 1, ((1, 33334), (2, 33333), (3, 33333)))], units={2: unit, 3: unit})
    assert [v for *_, v in d.transfers] == [66700] and d.balances[2] == d.balances[3] == -33333
    assert settle.unit_pay(d, {2: unit, 3: unit}, 3) == settle.unit_pay(d, {2: unit, 3: unit}, 2) == -66700


def test_person_due_member_without_entries():
    """一起結算、但這個幣別沒有帳的人：不用收付（不是差一分）。"""
    unit = Unit((2, 3))
    (d,), _ = derive([Exp(1, "MYR", 1000, 1, ((2, 1000),))], units={2: unit, 3: unit})
    assert [settle.person_due(d, {2: unit, 3: unit}, m) for m in (1, 2, 3)] == [1000, -1000, 0]


def test_balance_line_ties_by_member():
    """目前餘額：同金額照編號，不照記帳順序。"""
    ds, _ = derive([Exp(1, "TWD", 60000, 1, ((3, 30000), (2, 30000)))])
    assert settle.balance_summary(ds, {1: "甲", 2: "乙", 3: "丙"}) == "💰 目前餘額｜TWD：甲 +600.00、乙 −300.00、丙 −300.00"


# ---- 照單轉完 ----

@pytest.mark.parametrize("total,slips", [(100100, ["334.00", "333.00"]), (100000, ["333.00", "333.00"])])
def test_three_people_pay_off(ready, settings, total, slips):
    """1001、1000 元三人分：照單登記都收得下，最後「全部結清了」；再問結算＝「大家都結清了」。"""
    add(ready, "TWD", total, "阿明", ["阿明", "Remus", "小王"])
    out = ready.send("結算")
    assert sorted((x.rsplit(" ", 1)[1] for x in out.splitlines() if x.startswith("👉")), reverse=True) == slips
    assert out.splitlines()[-3] == WHOLE_NOTE
    outs = pay_all(ready, settings)
    assert len(outs) == 2 and all("✅ 已登記" in o for o in outs)
    assert "還有 1 筆沒還" in outs[0] and "🎉 全部結清了" in outs[1]
    assert any(v for d in derivs_of(ready, settings) for v in d.balances.values())      # 帳上真的還差幾角
    assert ready.send("結算") == DONE
    assert "還有人沒結清" not in end_card(ready)
    assert ready.send("明細").splitlines()[-1].startswith("💰 目前餘額｜TWD：已結清")
    for name, user in USERS.items():
        assert "TWD 不用收付" in personal(ready, settings, user)
        if name != "阿傑":
            assert "3 筆帳，不用收付" in ready.send(f"成員 {name}") or "2 筆帳，不用收付" in ready.send(f"成員 {name}")
    assert candidates(ready, settings) == ["Remus", "阿明", "小王", "阿傑"]              # 沒有人排前面＝名單順序
    assert "應付" not in ready.send("成員停用 小王", user=ADMIN)
    assert "小王" not in candidates(ready, settings)                                      # 停用又結清的人不列


def test_before_paying_everything_says_whole_amount(ready, settings):
    """還沒還：個人收付、停用提醒、成員卡、明細餘額跟轉帳同一個整數元。"""
    add(ready, "TWD", 100100, "阿明", ["阿明", "Remus", "小王"])
    pay = {n: settle.unit_pay(derivs_of(ready, settings)[0], {}, ready.member_id(n)) for n in USERS}
    assert sorted(pay.values()) == [-33400, -33300, 0, 66700]
    owes = f"{-pay['小王'] // 100}.00"
    assert f"要付 TWD {owes}" in personal(ready, settings, "Uwang")
    assert "要收 TWD 667.00" in personal(ready, settings, "Uming")
    assert f"1 筆帳，應付 TWD {owes}" in ready.send("成員 小王")
    assert "應收 TWD 667.00" in ready.send("成員 阿明")
    assert f"小王 −{owes}" in ready.send("明細").splitlines()[-1]
    assert "還有人沒結清" in end_card(ready)
    assert f"小王還有 TWD {owes} 應付" in ready.send("成員停用 小王", user=ADMIN)
    assert set(candidates(ready, settings)[:3]) == {"Remus", "阿明", "小王"}               # 停用但沒結清 → 照列


@pytest.mark.parametrize("way", ["TWD", "original"])
def test_foreign_entries_paid_in_twd(ready, settings, way):
    """馬幣帳＋合併台幣＋固定匯率：照單用台幣還完，結束這趟、停用、成員卡、明細、還款卡都不說沒結清。
    群組設原幣分開時照舊各幣別分開看：台幣還款不會抵掉馬幣欠款。"""
    add(ready, "MYR", 10000, "阿明", ["阿明", "Remus", "小王"])
    set_pair(ready, "MYR", "TWD", "7.7")
    outs = pay_all(ready, settings)
    assert len(outs) == 2 and "🎉 全部結清了" in outs[-1]
    assert {r[2] for r in repays(ready)} == {"TWD"}
    set_group(ready, settle_currency=way)
    merged = way == "TWD"
    assert ("還有人沒結清" in end_card(ready)) is not merged
    last = ready.send("明細").splitlines()[-1]
    assert last.startswith("💰 目前餘額｜TWD：已結清") is merged and ("MYR：" in last) is not merged
    card = ready.send("成員 小王")
    assert ("不用收付" in card) is merged and ("應付 MYR 33.33" in card) is not merged
    order = candidates(ready, settings)
    assert order == ["Remus", "阿明", "小王", "阿傑"]
    out = ready.send("成員停用 小王", user=ADMIN)
    assert ("還有" in out) is not merged and ("MYR 33.33 應付" in out) is not merged
    assert ("小王" in candidates(ready, settings)) is not merged


def test_merged_amounts_before_paying(ready, settings):
    """合併台幣、還沒還：五處寫的是台幣，跟「結算」同一個數字，不是原幣。"""
    add(ready, "MYR", 10000, "阿明", ["阿明", "小王"])
    set_pair(ready, "MYR", "TWD", "7.7")
    assert "小王 → 阿明 385.00" in ready.send("結算")
    assert "應付 TWD 385.00" in ready.send("成員 小王")
    assert "TWD：阿明 +385.00、小王 −385.00" in ready.send("明細")
    assert "小王還有 TWD 385.00 應付" in ready.send("成員停用 小王", user=ADMIN)


def test_missing_rate_falls_back_to_original(ready, settings):
    """要合併但缺匯率：五處跟結算一樣退回原幣分開，不出錯。"""
    add(ready, "JPY", 100000, "阿明", ["阿明", "小王"])
    assert "應付 JPY 500" in ready.send("成員 小王")
    assert "JPY：阿明 +500、小王 −500" in ready.send("明細")
    assert "還有人沒結清" in end_card(ready)
    assert candidates(ready, settings)[:2] == ["阿明", "小王"]
    assert "小王還有 JPY 500 應付" in ready.send("成員停用 小王", user=ADMIN)


def test_end_card_uses_group_settings_from_db(ready, settings):
    """結束這趟：結算幣別用交易裡讀到的群組設定，不看呼叫端傳進來的 settings。"""
    add(ready, "MYR", 10000, "阿明", ["阿明", "Remus", "小王"])
    set_pair(ready, "MYR", "TWD", "7.7")
    pay_all(ready, settings)
    stale = dataclasses.replace(settings, settle_currency="original")
    with ready.db() as conn:
        lines = purge.end_view(conn, stale, group_conf.load(conn, GROUP, stale), 0)[1]
    assert not any("沒結清" in x for x in lines)


def test_unit_pays_off(ready, settings):
    """阿明＋小王一起結算：一筆 667 → 登記完結清；卡片、個人收付、明細都不列剩下的幾角。"""
    add(ready, "TWD", 100000, "Remus", ["Remus", "阿明", "小王"])
    together(ready, "阿明", "小王")
    assert "👉 阿明＋小王 → Remus 667.00" in ready.send("結算")
    assert "你和阿明一起算：要付 TWD 667.00" in personal(ready, settings, "Uwang")
    assert "阿明＋小王 −667.00" in ready.send("明細")
    (it,) = page(ready, settings, "Uwang")["items"]
    assert it["amount"] == "667.00" and "你 −333.33" in it["why"]
    (out,) = pay_all(ready, settings)
    assert "🎉 全部結清了" in out
    (d,) = derivs_of(ready, settings)
    assert not d.transfers and max(abs(v) for v in d.balances.values()) > 100             # 組內兩人還互欠 333
    assert "已結清 🎉" in ready.send("結算") and "小王 −333.33" in ready.send("結算")      # 互欠 1 元以上照舊列
    assert "應付 TWD 333.33" in ready.send("成員 小王") or "應收 TWD 333.67" in ready.send("成員 小王")
    assert "TWD：已結清" in ready.send("明細")
    assert "應付" not in ready.send("成員停用 小王", user=ADMIN)


def test_unit_member_cents_not_listed(ready, settings):
    """一起結算的人自己的淨額不到 1 元：成員卡、個人收付的「各人」、結算都當作不用收付；剛好 1 元照列。"""
    together(ready, "阿明", "小王")
    add(ready, "TWD", 99, "阿明", ["小王"])
    assert "1 筆帳，不用收付" in ready.send("成員 小王")
    assert "各人：阿明 不用收付、你 不用收付" in personal(ready, settings, "Uwang")
    assert ready.send("結算") == "目前大家都結清了 🎉"                                      # 單位合計本來就是 0：不用說明
    add(ready, "TWD", 1, "阿明", ["小王"])
    assert "2 筆帳，應付 TWD 1.00" in ready.send("成員 小王")
    assert "各人：阿明 +1.00、你 −1.00" in personal(ready, settings, "Uwang")
    assert "小王 −1.00" in ready.send("結算") and "已結清 🎉" in ready.send("結算")


@pytest.mark.parametrize("seed", range(4))
def test_random_rounds_never_blocked_twelve(bot, settings, seed):
    """12 人（一半的輪次有人一起結算）、記帳 → 隨機順序照單登記 → 再記帳 → 再登記：0 筆被擋，每輪都結清。"""
    rnd = random.Random(seed)
    bot.setup_roster(TWELVE, confirm=False)
    with bot.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=1")
    set_group(bot, settle_currency="TWD" if seed % 2 else "original")
    bot.n = 200
    names = [n for _, n in TWELVE]
    if seed >= 2:
        together(bot, *names[:3])
        together(bot, *names[4:6])
    set_pair(bot, "MYR", "TWD", "7.713")
    for _ in range(3):
        for _ in range(8):
            add(bot, rnd.choice(["TWD", "TWD", "MYR"]), rnd.randrange(100, 300_000), rnd.choice(names),
                rnd.sample(names, rnd.randrange(1, 9)))
        outs = pay_all(bot, settings, [u for u, _ in TWELVE], rnd)
        assert len(outs) >= 5 and all("✅ 已登記" in o for o in outs), [o for o in outs if "✅" not in o]
        assert "🎉 全部結清了" in outs[-1] and all("沒還" in o for o in outs[:-1])
        assert not any(d.transfers for d in derivs_of(bot, settings))


# ---- 登記還款：台幣容許差不到 1 元 ----

def test_covers_allows_under_one_dollar_twd_only(ready, settings):
    changed = "帳有變動，金額不一樣了"
    add(ready, "TWD", 30000, "阿明", ["Remus"])
    send = lambda minor, **k: say(ready, signed(ready, settings, "Remus", "阿明", minor, **k), "Uuser1")   # noqa: E731
    assert changed in send(30100) and repays(ready) == []                    # 差 1 元：擋
    assert "✅ 已登記" in send(30099)                                          # 差 0.99：收（現在 Remus 多還 0.99）
    ready.send("刪 #2")
    set_group(ready, settle_currency="original")
    add(ready, "MYR", 3000, "阿明", ["Remus"])
    assert changed in send(3001, cur="MYR", merged=False)                    # 其他幣別一分都不能多
    assert "✅ 已登記" in send(3000, cur="MYR", merged=False)


def test_covers_accepts_one_dollar_for_one_cent(ready, settings):
    """湊整後可能有人只欠 0.01 卻要轉 1 元：這張單也收得下。"""
    add(ready, "TWD", 1, "阿明", ["Remus"])
    assert "✅ 已登記" in say(ready, signed(ready, settings, "Remus", "阿明", 100), "Uuser1")


def test_covers_needs_both_sides_to_owe(ready, settings):
    """容許的幾角不能讓不欠、不用收的人登記：付方還欠、收方應收都要大於 0，收方也只容許差不到 1 元。"""
    changed = "帳有變動，金額不一樣了"
    add(ready, "TWD", 30000, "阿明", ["Remus"])
    assert changed in say(ready, signed(ready, settings, "阿傑", "阿明", 50), "Ujie")
    assert changed in say(ready, signed(ready, settings, "Remus", "阿傑", 50), "Uuser1")
    add(ready, "TWD", 10000, "小王", ["阿明"])                                # 阿明只剩應收 200、Remus 欠 300
    assert changed in say(ready, signed(ready, settings, "Remus", "阿明", 20100), "Uuser1")
    assert "✅ 已登記" in say(ready, signed(ready, settings, "Remus", "阿明", 20099), "Uuser1")


# ---- 說明那一句 ----

def _case(k: int, cur="TWD", total=100000):
    ids = list(range(1, k + 1))
    return derive([Exp(1, cur, total, 1, tuple(sorted(ledger.split_equal(total, ids, 1))))])


@pytest.mark.parametrize("k,size", [(3, 3), (7, 5), (7, 7)])
def test_note_on_every_settle_card(k, size):
    """結算卡、逐筆表／條列明細、精簡卡、精簡明細：淨額跟轉帳差幾角 → 轉帳下面一行灰色小字；沒差就不出。"""
    names = {i: f"人{i}" for i in range(1, 8)}
    for derivs, want in ((_case(k)[0], 1), (_case(k, total=k * 10000)[0], 0), (_case(k, "MYR")[0], 0)):
        for msg in (flex.settle_message(derivs, 0, names, ledger_url=URL, group_size=size),
                    flex.detail_message(derivs, 0, names, {1: "晚餐"}, ledger_url=URL, group_size=size)):
            _fits(msg)
            assert texts(msg).count(WHOLE_NOTE) == want
            assert all((n["size"], n["color"], n["wrap"]) == ("xxs", flex.GREY, True)
                       for n in _walk(msg) if n.get("text") == WHOLE_NOTE)
            if want:
                t = texts(msg)
                assert t[t.index(WHOLE_NOTE) - 1].startswith("👉 ")
        blocks = settle.report_blocks(settle.reports_of(derivs), 0, names)
        assert "\n".join(blocks).count(WHOLE_NOTE) == want
        assert "\n".join(settle.format_derivation(derivs, 0, names)).count(WHOLE_NOTE) == want


def test_note_when_settled_with_cents():
    """已結清、只剩幾角：文字、明細卡都有說明；多幣別時台幣那段「已結清」下面也有。"""
    exps = [Exp(1, "TWD", 66, 1, ((2, 33), (3, 33))), Exp(2, "MYR", 1000, 1, ((2, 1000),))]
    names = {1: "甲", 2: "乙", 3: "丙"}
    one = derive(exps[:1])[0]
    assert settle.format_reports(settle.reports_of(one), 0, names) == DONE
    assert settle.format_derivation(one, 0, names)[0].endswith(f"⑤ 轉帳\n（已結清）\n{WHOLE_NOTE}")
    t = texts(flex.detail_message(one, 0, names, {1: "x"}))
    assert t[t.index("已結清 🎉") + 1] == WHOLE_NOTE
    both = settle.format_reports(settle.reports_of(derive(exps)[0]), 0, names)
    assert f"💰 TWD（1 筆）：已結清\n{WHOLE_NOTE}" in both and "👉 乙 → 甲 10.00" in both


def test_no_card_when_only_cents_left_flex_on(ready, settings):
    """只剩幾角：不出結算卡，回一句「大家都結清了」；還要轉時照舊出卡。"""
    add(ready, "TWD", 100000, "阿明", ["阿明", "Remus", "小王"])
    ready.send("結算")
    assert last_messages(ready)[0]["type"] == "flex" and WHOLE_NOTE in texts(last_messages(ready)[0])
    pay_all(ready, settings)
    ready.send("結算")
    (msg,) = last_messages(ready)
    assert texts(msg) == DONE.split("\n")                                    # 一般訊息的小卡，沒有每人表、沒有登記還款


# ---- 網頁帳本、報告 ----

def _snap(bot, settings) -> dict:
    with bot.db() as conn:
        return json.loads(json.dumps(ledger_web.build(conn, _gs(conn, settings), GROUP, bot.member_id("Remus"))))


def _report(bot, settings):
    return report.collect(bot.client.app_state.db, settings, GROUP, bot.tr)


def _xlsx_nets(data) -> list[int]:
    return [r[6].minor for r in report.xlsx_rows(data)[1] if len(r) == 7 and isinstance(r[6], report.Num)]


@NODE
def test_web_and_report_settled_say_nothing_to_pay(ready, settings):
    """還完只剩幾角：網頁、報告、Excel 都是「不用收付」配「已結清」，不寫「還要付 0.33」；精確淨額還在快照裡。"""
    add(ready, "TWD", 100000, "阿明", ["阿明", "Remus", "小王"])
    before = _report(ready, settings)
    for text in (web_text(_snap(ready, settings))[0], settle_part(before)):
        assert "還要付333.33" in text and "還要收666.66" in text and text.count("TWD333.00") == 2
    assert sorted(_xlsx_nets(before)) == [-33333, -33333, 66666]
    pay_all(ready, settings)
    data, snap = _report(ready, settings), _snap(ready, settings)
    web, matrix = web_text(snap)
    ours = settle_part(data)
    for text in (web, ours):
        assert text.count("不用收付") == 3 and "已結清🎉" in text and "還要付" not in text and "還要收0" not in text
    assert "還要收／付000" in matrix and "還要收／付000" in ours
    assert _xlsx_nets(data) == [0, 0, 0]
    assert sorted(p["net"] for p in snap["settlements"][0]["people"]) != [0, 0, 0]


@NODE
def test_web_and_report_unit_settled(ready, settings):
    """一起結算的單位還完：合計「不用收付」，組內互欠 1 元以上照列；還沒還時合計照舊寫精確淨額。"""
    add(ready, "TWD", 100000, "Remus", ["Remus", "阿明", "小王"])
    together(ready, "阿明", "小王")
    before = "一起結算阿明−333.33、小王−333.33→合計−666.66"
    assert before in web_text(_snap(ready, settings))[0] and before in settle_part(_report(ready, settings))
    pay_all(ready, settings)
    snap, data = _snap(ready, settings), _report(ready, settings)
    (line,) = report.unit_lines(snap, snap["settlements"][0])
    assert line.endswith("→ 合計 不用收付") and "333." in line
    plain = "一起結算" + line.replace(" ", "")
    assert plain in web_text(snap)[0] and plain in settle_part(data)


@NODE
def test_web_and_report_unit_cents(ready, settings):
    """單位裡的人只差幾角：也寫「不用收付」。"""
    together(ready, "阿明", "小王")
    add(ready, "TWD", 99, "阿明", ["小王"])
    want = "一起結算阿明不用收付、小王不用收付→合計不用收付"
    assert want in web_text(_snap(ready, settings))[0] and want in settle_part(_report(ready, settings))
