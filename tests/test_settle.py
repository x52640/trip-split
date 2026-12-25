"""結算純函式（SPEC §10、§15.1）。"""

from __future__ import annotations

import random
from decimal import Decimal
from fractions import Fraction

import pytest

from app.ledger import split_equal
from app.commands.settle_fx import _FxInput, parse_rate
from app.settle import Exp, convert, format_reports, settle, transfers

NAMES = {1: "Remus", 2: "阿明", 3: "小王", 4: "阿傑", 5: "老陳"}


def exp(seq, cur, amount, payer, ids, review=False):
    return Exp(seq, cur, amount, payer, tuple(sorted(split_equal(amount, ids, payer))), review)


def apply(balances, plan):
    bal = dict(balances)
    for d, c, amt in plan:
        bal[d] += amt
        bal[c] -= amt
    return bal


def check_pays_off(exps, rates, rep):
    """照單轉完：台幣每筆都是整數元、每人差不到 1 元；其他幣別剛好 0。把轉帳記成還款再算一次 → 沒有轉帳。"""
    left = apply(rep.balances, rep.transfers).values()
    if rep.currency == "TWD":
        assert all(amt % 100 == 0 for _, _, amt in rep.transfers) and all(abs(v) < 100 for v in left)
    else:
        assert not any(left)
    paid = [repay(1000 + i, rep.currency, amt, a, b) for i, (a, b, amt) in enumerate(rep.transfers)]
    (after,) = [r for r in settle([*exps, *paid], rates)[0] if r.currency == rep.currency]
    assert after.transfers == [] and list(after.balances.values()) == list(apply(rep.balances, rep.transfers).values())


def test_myr_and_twd_settled_separately():
    reports, pending = settle([exp(1, "MYR", 12000, 1, [1, 2, 3, 4]), exp(2, "TWD", 90000, 2, [1, 2, 3])])
    assert pending == 0
    myr, twd = reports
    assert (myr.currency, myr.count, myr.balances) == ("MYR", 1, {1: 9000, 2: -3000, 3: -3000, 4: -3000})
    assert (twd.currency, twd.balances) == ("TWD", {2: 60000, 1: -30000, 3: -30000})
    assert myr.transfers == [(2, 1, 3000), (3, 1, 3000), (4, 1, 3000)]   # 同額依 member_id
    assert twd.transfers == [(1, 2, 30000), (3, 2, 30000)]


def test_per_expense_fx_rounding():
    e = exp(1, "MYR", 1001, 1, [1, 2, 3])          # 份額 334/334/333（付款人先拿零頭）
    total, shares = convert(e, Decimal("7.05"))
    assert total == 7057                             # 1001 × 7.05 = 7057.05 → ROUND_HALF_UP
    assert dict(shares) == {1: 2355, 2: 2355, 3: 2347}
    assert convert(exp(2, "MYR", 1, 1, [1]), Decimal("7.5"))[0] == 8   # 7.5 → 8（半數進位）


def test_remainder_tie_follows_payer_first_order():
    e = exp(1, "MYR", 3, 3, [1, 2, 3])               # 每人 1；總額 3 × 1.5 = 4.5 → 5
    total, shares = convert(e, Decimal("1.5"))
    assert total == 5 and dict(shares) == {3: 2, 1: 2, 2: 1}   # 餘數同額：付款人 3 先、再 1


def test_twd_combined_and_changing_fx():
    exps = [exp(1, "MYR", 10000, 1, [1, 2]), exp(2, "TWD", 2000, 2, [1, 2])]
    (r,), _ = settle(exps, Decimal("7"))
    assert r.currency == "TWD" and r.count == 2 and r.balances == {1: 34000, 2: -34000}
    (r2,), _ = settle(exps, Decimal("7.5"))
    assert r2.balances == {1: 36500, 2: -36500}
    assert exps[0].amount_minor == 10000             # 原幣帳不變


def test_needs_review_excluded_then_included():
    exps = [exp(1, "MYR", 10000, 1, [1, 2]), exp(2, "MYR", 4000, 2, [1, 2], review=True)]
    (r,), pending = settle(exps)
    assert pending == 1 and r.count == 1 and r.balances == {1: 5000, 2: -5000}
    exps[1] = exp(2, "MYR", 4000, 2, [1, 2])
    (r,), pending = settle(exps)
    assert pending == 0 and r.balances == {1: 3000, 2: -3000}
    text = format_reports(*settle([exp(1, "MYR", 100, 1, [1, 2]), exp(2, "MYR", 50, 1, [1], True)]), NAMES)
    assert "⚠ 1 筆待確認未計入" in text


def test_inactive_member_history_and_payer_outside_split():
    (r,), _ = settle([exp(1, "MYR", 9000, 5, [1, 2, 3])])   # 5＝已停用、付款人不在分攤者內
    assert r.balances == {5: 9000, 1: -3000, 2: -3000, 3: -3000}
    text = format_reports([r], 0, NAMES)
    assert "老陳 +90.00" in text and "👉 Remus → 老陳 30.00" in text and "阿明 −30.00" in text


def test_all_settled_and_format():
    reports, _ = settle([exp(1, "MYR", 100, 1, [1]), exp(2, "TWD", 500, 2, [2])])
    assert format_reports(reports, 0, NAMES) == "目前大家都結清了 🎉"
    assert format_reports([], 0, NAMES) == "目前大家都結清了 🎉"
    text = format_reports(*settle([exp(1, "TWD", 311400, 4, [1, 4])], Decimal("7.05")), NAMES,
                          Decimal("7.05"))
    assert text.splitlines()[:4] == ["💰 結算（TWD，1 筆，匯率 1 MYR = 7.05 TWD）",
                                     "阿傑 +1,557.00", "Remus −1,557.00", "👉 Remus → 阿傑 1,557.00"]


def test_transfers_reject_nonzero_sum():
    with pytest.raises(AssertionError):
        transfers({1: 5, 2: -4})


@pytest.mark.parametrize("seed", range(40))
def test_randomized_zero_sum_and_transfers(seed):
    rng = random.Random(seed)
    members = list(range(1, rng.randint(2, 6) + 1))
    exps = []
    for seq in range(1, rng.randint(1, 120)):
        ids = rng.sample(members, rng.randint(1, min(4, len(members))))
        exps.append(exp(seq, rng.choice(["MYR", "TWD"]), rng.randint(1, 500_000), rng.choice(members),
                        ids, review=rng.random() < 0.1))
    rate = Decimal(str(round(rng.uniform(1, 20), rng.randint(0, 4))))
    for r_ in (None, rate):
        reports, pending = settle(exps, r_)
        assert pending == sum(e.needs_review for e in exps)
        for rep in reports:
            assert sum(rep.balances.values()) == 0
            assert all(amt > 0 for _, _, amt in rep.transfers)
            check_pays_off(exps, r_, rep)
            nonzero = sum(1 for v in rep.balances.values() if v)
            assert len(rep.transfers) <= max(nonzero - 1, 0)
            for d, c, _ in rep.transfers:                       # 只有欠錢的人付、應收的人收
                assert rep.balances[d] < 0 < rep.balances[c]
        assert settle(exps, r_) == (reports, pending)            # 可重現
    for e in exps:                                               # 逐筆換算總額守恆
        if e.currency == "MYR":
            total, shares = convert(e, rate)
            assert sum(s for _, s in shares) == total and all(s >= 0 for _, s in shares)


@pytest.mark.parametrize("text,ok", [("7.05", True), ("7", True), ("7.0512", True), ("1", True), ("20", True),
                                     ("7.05123", True), ("0.5", True), ("21", True), ("0.02352941", True),
                                     ("0", False), ("0.000", False), ("123456789", False),
                                     ("-7", False), ("abc", False), ("7,05", False), ("NaN", False),
                                     ("", False), ("1e1", False)])
def test_parse_fx(text, ok):
    """多幣別 §5.3.3：舊的 1–20、4 位小數限制改成「> 0、最多 8 位有效數字」（合理性另由兆豐牌價判斷）。"""
    if ok:
        assert parse_rate(text, "TWD") == (None, Fraction(Decimal(text)), None)
    else:
        with pytest.raises(_FxInput):
            parse_rate(text, "TWD")


# ---- 還款與推演（M4b）----

from app.settle import derive, format_derivation  # noqa: E402


def repay(seq, cur, amount, payer, payee, review=False):
    return Exp(seq, cur, amount, payer, ((payee, amount),), review, "repayment")


def test_repayment_moves_balances_and_flips_when_over():
    exps = [exp(1, "MYR", 10000, 1, [1, 2]), repay(2, "MYR", 5000, 2, 1)]
    (r,), _ = settle(exps)
    assert r.balances == {1: 0, 2: 0} and r.transfers == [] and r.repayments == 1
    (r,), _ = settle(exps + [repay(3, "MYR", 1000, 2, 1)])      # 多還 → 反過來欠
    assert r.balances == {1: -1000, 2: 1000} and r.transfers == [(1, 2, 1000)]


def test_repayment_twd_mode_converted_same_rule():
    exps = [exp(1, "MYR", 10000, 1, [1, 2]), repay(2, "MYR", 1001, 2, 1), repay(3, "TWD", 500, 2, 1)]
    (r,), _ = settle(exps, Decimal("7.05"))
    # 5000×7.05=35250；1001×7.05=7057.05→7057；TWD 500 原樣
    assert r.balances == {1: 35250 - 7057 - 500, 2: -(35250 - 7057 - 500)}


def test_derivation_structure():
    exps = [exp(1, "MYR", 4000, 1, [1, 2]), repay(2, "MYR", 500, 2, 1)]
    (d,), _ = derive(exps)
    a, b = d.people[1], d.people[2]
    assert (a.shares, a.paid, a.repaid_in, a.owed, a.outlay, a.net) == ([(1, 2000)], [(1, 4000)], [(2, 500)],
                                                                       2000, 3500, 1500)
    assert (b.shares, b.repaid_out, b.outlay, b.net) == ([(1, 2000)], [(2, 500)], 500, -1500)
    text = "\n".join(format_derivation([d], 0, NAMES))
    assert "Remus：#1 40.00；− 還款收到 #2 5.00｜合計 35.00" in text
    assert "阿明：還款付出 #2 5.00" in text
    assert "Remus：35.00 − 20.00 = +15.00" in text and "④ 驗算：加總 = 0.00 ✅" in text


def test_derivation_summarises_long_lists():
    exps = [exp(i, "MYR", 100, 1, [1, 2]) for i in range(1, 15)]
    text = "\n".join(format_derivation(derive(exps)[0], 0, NAMES))
    assert "阿明：共 14 筆 = 7.00" in text and "#13" not in text


@pytest.mark.parametrize("seed", range(40))
def test_randomized_with_repayments_derivation_matches_settle(seed):
    rng = random.Random(1000 + seed)
    members = list(range(1, rng.randint(2, 6) + 1))
    exps = []
    for seq in range(1, rng.randint(2, 100)):
        cur = rng.choice(["MYR", "TWD"])
        if rng.random() < 0.3:
            a, b = rng.sample(members, 2)
            exps.append(repay(seq, cur, rng.randint(1, 300_000), a, b, review=rng.random() < 0.05))
        else:
            ids = rng.sample(members, rng.randint(1, min(4, len(members))))
            exps.append(exp(seq, cur, rng.randint(1, 500_000), rng.choice(members), ids,
                            review=rng.random() < 0.1))
    rate = Decimal(str(round(rng.uniform(1, 20), rng.randint(0, 4))))
    for r_ in (None, rate):
        reports, pending = settle(exps, r_)
        derivs, pending2 = derive(exps, r_)
        assert pending == pending2
        for rep, d in zip(reports, derivs, strict=True):
            assert sum(rep.balances.values()) == 0
            assert rep.balances == {m: p.owed * -1 + p.outlay for m, p in d.people.items()}
            assert rep.transfers == d.transfers
            check_pays_off(exps, r_, rep)
            assert rep.repayments == sum(1 for e in exps if e.kind == "repayment" and not e.needs_review
                                         and (r_ is not None or e.currency == rep.currency))
        text = "\n".join(format_derivation(derivs, pending, NAMES, r_))
        assert text.count("④ 驗算：加總 = 0.00 ✅") == len(derivs) and "❌" not in text
