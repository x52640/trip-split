"""人多的群組（≥ flex.COMPACT_FROM＝6 人，2026-12-17）：聊天室卡片只放要處理的事／重點，細節交給網頁帳本。
每種卡：5 人＝完整卡（不變）、6／12 人＝精簡卡、沒有網頁帳本網址＝退回完整卡；都在 LINE 大小限制內。"""

from __future__ import annotations

import dataclasses
import json

import pytest

from app import card_samples, commands, flex, summary
from app.context import Ctx
from app.ledger import split_equal
from app.settle import Exp, derive
from tests.conftest import GROUP

from .test_flex import texts, valid

URL = card_samples.LEDGER_URL
NAMES = {i: f"人{i}" for i in range(1, 13)}


def _exps(k: int):
    everyone = list(range(1, k + 1))
    return [Exp(1, "MYR", 120000, 1, tuple(sorted(split_equal(120000, everyone, 1)))),
            Exp(2, "MYR", 30000, 2, tuple(sorted(split_equal(30000, everyone[:3], 2))))]


def _all(msg) -> str:
    return json.dumps(msg, ensure_ascii=False)


def _fits(msg):
    valid(msg)
    c = msg["contents"]
    bs = c["contents"] if c["type"] == "carousel" else [c]
    assert flex._size(msg) <= flex.MAX_MESSAGE_BYTES and len(bs) <= flex.MAX_BUBBLES
    assert all(flex._size(b) <= flex.MAX_BUBBLE_BYTES for b in bs)


def test_threshold():
    assert flex.COMPACT_FROM == 6
    assert not flex.compact(None) and not flex.compact(5) and flex.compact(6) and flex.compact(12)


# ---- 結算摘要 ----

@pytest.mark.parametrize("k", [5, 6, 12])
def test_settle_summary(k):
    derivs, pending = derive(_exps(k))
    msg = flex.settle_message(derivs, pending, NAMES, ledger_url=URL, group_size=k)
    _fits(msg)
    t = texts(msg)
    if k < flex.COMPACT_FROM:
        assert "應負擔" in t and flex.LEDGER_OPEN_LABEL not in _all(msg)        # 原本的完整卡（＋舊的網頁帳本鈕）
    else:
        assert "應負擔" not in t and "淨額" not in t and "誰給誰" in t
        assert any(x.startswith("👉 ") for x in t)
        assert URL in _all(msg) and flex.LEDGER_OPEN_LABEL in _all(msg)
    assert msg == flex.settle_message(derivs, pending, NAMES, ledger_url=URL, group_size=k)


def test_settle_summary_without_ledger_is_full():
    derivs, pending = derive(_exps(12))
    msg = flex.settle_message(derivs, pending, NAMES, ledger_url=None, group_size=12)
    assert msg == flex.settle_message(derivs, pending, NAMES)
    assert "應負擔" in texts(msg)


# ---- 結算明細 ----

@pytest.mark.parametrize("k", [5, 6, 12])
def test_settle_detail(k):
    derivs, pending = derive(_exps(k))
    msg = flex.detail_message(derivs, pending, NAMES, {1: "晚餐", 2: "Grab"}, ledger_url=URL, group_size=k)
    _fits(msg)
    if k < flex.COMPACT_FROM:
        assert "① 應負擔" in texts(msg)
    else:
        assert msg["contents"]["type"] == "bubble"                     # 一張小卡，不是多頁 carousel
        t = texts(msg)
        assert "① 應負擔" not in t and "#1 晚餐" not in t
        assert "共 2 筆，總花費" in t and "1,500.00" in t and any("✅" in x for x in t)
        assert URL in _all(msg)


def test_settle_detail_without_ledger_is_full():
    derivs, pending = derive(_exps(12))
    msg = flex.detail_message(derivs, pending, NAMES, {}, group_size=12)
    assert msg == flex.detail_message(derivs, pending, NAMES, {})
    assert "① 應負擔" in texts(msg)


# ---- 記帳卡 ----

def _card(k: int, shares, **kw) -> dict:
    return {"seq_no": 5, "description": "晚餐", "merchant": None, "currency": "MYR",
            "amount_minor": sum(v for _, v in shares), "payer": "人1", "shares": shares, "needs_review": False,
            "notes": [], "group_size": k, **kw}


def _equal(n: int, total: int = 120000):
    return [(NAMES[m], v) for m, v in split_equal(total, list(range(1, n + 1)), 1)]


@pytest.mark.parametrize("k", [5, 6, 12])
def test_entry_equal(k):
    msg = flex.entry_message([_card(k, _equal(k), everyone=True)], "記帳")
    _fits(msg)
    t = texts(msg)
    if k < flex.COMPACT_FROM:
        assert any(x.startswith("分攤：人1、人2") for x in t)                   # 原本：名字一行（每人 X）
    else:
        assert f"{k} 人平分，每人 MYR {120000 // k / 100:,.2f}" in t
        assert not any(x.startswith("分攤：") for x in t) and not any(x.startswith("分：") for x in t)


def test_entry_equal_rounding_and_subset():
    shares = _equal(7, 100000)                                     # 1000 / 7：142.86 ×5、142.85 ×2（或反過來）
    msg = flex.entry_message([_card(12, shares)], "記帳")
    t = texts(msg)
    line = next(x for x in t if "7 人平分" in x)
    assert "每人 MYR 142.8" in line and "（" in line
    assert any(x.startswith("分：人1、人2") for x in t)                       # 部分人分 → 名字（夠短）


def test_entry_same_count_different_people_lists_names():
    """有人離開、有人加入後，舊的 6 人帳不是「目前全部的人」：人數一樣也要列名字（比的是人，不是人數）。"""
    t = texts(flex.entry_message([_card(6, _equal(6), everyone=False)], "記帳"))
    assert "6 人平分，每人 MYR 200.00" in t and any(x.startswith("分：人1、") for x in t)


def test_entry_zero_decimal_currency_rounding():
    """JPY 等零小數幣別：零頭單位是 1 円（100 minor），差 1 円仍算平分。"""
    shares = [(NAMES[m], v) for m, v in split_equal(100000, list(range(1, 7)), 1, "JPY")]
    assert len({v for _, v in shares}) == 2                            # 1000 円 / 6：167 ×4、166 ×2
    t = texts(flex.entry_message([_card(12, shares, currency="JPY", everyone=False)], "記帳"))
    line = next(x for x in t if "6 人平分" in x)
    assert "每人 JPY" in line and "（" in line


def test_entry_subset_long_names_count_only():
    long = {i: f"超級長的暱稱第{i}號朋友" for i in range(1, 13)}
    shares = [(long[m], v) for m, v in split_equal(80000, list(range(1, 9)), 1)]
    t = texts(flex.entry_message([_card(12, shares)], "記帳"))
    assert "8 人平分，每人 MYR 100.00" in t and not any(x.startswith("分：") for x in t)


@pytest.mark.parametrize("k", [5, 6, 12])
def test_entry_uneven(k):
    shares = [(NAMES[m], 50000 if m == 1 else 10000) for m in range(1, k + 1)]
    msg = flex.entry_message([_card(k, shares)], "記帳")
    _fits(msg)
    t = texts(msg)
    if k < flex.COMPACT_FROM:
        assert all(NAMES[m] in t for m in range(1, k + 1))                 # 每人一列
    else:
        assert "人1" in t and "500.00" in t and f"其他 {k - 1} 人" in t and "各 100.00" in t
        assert "人2" not in t


def test_entry_custom_compact_keeps_note():
    shares = [(NAMES[m], 30000 if m in (1, 2) else 10000) for m in range(1, 9)]
    t = texts(flex.entry_message([_card(8, shares, custom=True, split_note="人1、人2 各點 200")], "記帳"))
    assert "分攤（自訂）" in t and "其他 6 人" in t and "人1、人2 各點 200" in t


def test_entry_repayment_unchanged():
    card = _card(12, [("人2", 5000)], repayment=True)
    assert flex.entry_message([card], "x") == flex.entry_message([dict(card, group_size=None)], "x")


# ---- 花了多少 ----

def _rows(k: int):
    out = []
    for i in range(1, 9):
        ids = list(range(1, k + 1))
        out.append({"seq_no": i, "currency": "MYR", "amount_minor": 1000 * i, "payer": 1 + i % k,
                    "needs_review": int(i == 8), "kind": "expense", "occurred_on": f"2027-01-0{1 + i % 3}",
                    "category": None, "merchant": None, "description": "晚餐", "cat": "food",
                    "shares": sorted(split_equal(1000 * i, ids, 1 + i % k))})
    return out


@pytest.mark.parametrize("k", [5, 12])
def test_spending_always_full(k):
    """花了多少維持完整卡：網頁帳本只有「全部期間」的每天花費與應負擔，沒有墊付（實付含還款，不等價），
    也沒有日期／分類篩選後的每人表 → 網頁看不到同樣的內容，不精簡。"""
    sp = summary.spending(_rows(k), summary.Scope(None, None, "全部"))
    msg = summary.spending_message(sp, NAMES)
    _fits(msg)
    assert "消費（應負擔）" in texts(msg)


# ---- 樣本卡：8／12 人是精簡版；≤ 5 人的完整版樣本還在 ----

def test_samples_compact():
    for tag, k in (("8", 8), ("12", 12)):
        cases = card_samples.crowd_cases(card_samples.EIGHT if k == 8 else card_samples.TWELVE, tag)
        for name in (f"settle_{tag}", f"settle_detail_{tag}"):
            assert flex.LEDGER_OPEN_LABEL in _all(cases[name]), name
        assert "消費（應負擔）" in texts(cases[f"spending_{tag}"])
        assert "應負擔" not in texts(cases[f"settle_{tag}"])
        assert f"{k} 人平分" in "".join(texts(cases[f"entry_{tag}_equal"]))
        assert "① 應負擔" in texts(cases[f"settle_detail_{tag}_big"])     # 沒網址的備援＝完整清單版
    stress = card_samples.stress_cases()
    assert "應負擔" in texts(stress["settle"]) and "① 應負擔" in texts(stress["settle_detail"])
    assert "消費（應負擔）" in texts(stress["spending"])


# ---- 呼叫端：群組人數＝啟用成員數，有網頁帳本才精簡 ----

SIX = (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王"), ("Ujie", "阿傑"), ("Ua5", "阿五"), ("Ua6", "阿六"))


@pytest.fixture
def settings(settings, request):
    s = dataclasses.replace(settings, settle_flex=True, max_split=12, expected_member_count=12)
    if "ledger_off" in request.node.name:
        return s
    return dataclasses.replace(s, liff_ledger_id="2001234567-Ledger01", line_login_channel_id="1234567890")


def _group(bot, roster):
    bot.setup_roster(roster, confirm=False)
    with bot.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=1")
        conn.commit()


def _flex_of(bot) -> dict:
    return next(m for m in bot.line.replies[-1]["messages"] if m["type"] == "flex")


@pytest.mark.parametrize("roster,compact", [(SIX[:5], False), (SIX, True)])
def test_callers_pass_group_size(bot, settings, roster, compact):
    _group(bot, roster)
    bot.send("晚餐 1200 全部分")
    entry = texts(_flex_of(bot))
    assert (f"{len(roster)} 人平分，每人 MYR {1200 / len(roster):,.2f}" in entry) == compact
    assert not any(x.startswith("分：") for x in entry)                  # 全部的人分 → 不列名字
    bot.send("改 #1 金額 600")                                          # 修改後的記帳卡（commands.common.entry_card）
    edited = texts(_flex_of(bot))
    assert (f"{len(roster)} 人平分，每人 MYR {600 / len(roster):,.2f}" in edited) == compact
    ctx = Ctx(group_id=GROUP, event_id="x", user_id="Uuser1", text="結算", event_at="2027-01-09T00:00:00Z")
    with bot.db() as conn:
        settle = commands.settle(conn, settings, ctx).messages[0]
        detail = commands.settle(conn, settings, ctx, detail=True).messages[0]
        spend = commands.query_view(conn, settings, ctx, "spending").messages[0]
    assert ("應負擔" in texts(settle)) != compact
    assert ("① 應負擔" in texts(detail)) != compact
    assert "消費（應負擔）" in texts(spend)                               # 花費一律完整卡


def test_callers_ledger_off_full(bot, settings):
    _group(bot, SIX)
    bot.send("晚餐 1200 全部分")
    assert "6 人平分" in "".join(texts(_flex_of(bot)))                 # 記帳卡不需要網頁帳本
    ctx = Ctx(group_id=GROUP, event_id="x", user_id="Uuser1", text="結算", event_at="2027-01-09T00:00:00Z")
    with bot.db() as conn:
        assert "應負擔" in texts(commands.settle(conn, settings, ctx).messages[0])
        assert "① 應負擔" in texts(commands.settle(conn, settings, ctx, detail=True).messages[0])
        assert "消費（應負擔）" in texts(commands.query_view(conn, settings, ctx, "spending").messages[0])


def test_inactive_member_not_counted(bot, settings):
    _group(bot, SIX)
    with bot.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE line_user_id='Ua6'")
        conn.commit()
    bot.send("晚餐 1000 全部分")
    assert "5 人平分" not in "".join(texts(_flex_of(bot)))             # 5 人 → 完整卡


# ---- 網頁帳本看不到同樣內容 → 完整卡 ----

def _six_with_dinner(bot):
    _group(bot, SIX)
    bot.send("晚餐 1200 全部分")


def _ctx(user="Uuser1"):
    return Ctx(group_id=GROUP, event_id="x", user_id=user, text="結算", event_at="2027-01-09T00:00:00Z")


def test_one_off_currency_not_on_web_is_full(bot, settings):
    """群組結算設定原幣或 TWD 時打「結算 JPY」：網頁只有原幣與設定幣別的合併 → 完整卡。"""
    _six_with_dinner(bot)
    with bot.db() as conn:
        s = dataclasses.replace(settings, settle_currency="original")
        assert commands.settle_fx.compact_size(conn, s, _ctx(), None) == 6        # 原幣：網頁有
        assert commands.settle_fx.compact_size(conn, s, _ctx(), "TWD") is None    # 合併台幣但沒存匯率：網頁算不出
        assert commands.settle_fx.compact_size(conn, s, _ctx(), "JPY") is None    # 一次性 JPY：網頁沒有
        t = dataclasses.replace(settings, settle_currency="TWD")
        assert commands.settle_fx.compact_size(conn, t, _ctx(), "TWD") is None    # 同上（有匯率的情況見下一個測試）
        assert commands.settle_fx.compact_size(conn, t, _ctx(), "JPY") is None


def test_non_member_admin_gets_full(bot, settings):
    """不是成員的管理員可以查結算，但開不了網頁帳本（§13.3）→ 完整卡。"""
    from tests.conftest import ADMIN
    _six_with_dinner(bot)
    with bot.db() as conn:
        assert commands.settle_fx.compact_size(conn, settings, _ctx(ADMIN), None) is None
        msg = commands.settle(conn, settings, _ctx(ADMIN)).messages[0]
        assert "應負擔" in texts(msg)
        assert "應負擔" not in texts(commands.settle(conn, settings, _ctx()).messages[0])


def test_entry_after_member_swap_lists_names(bot, settings):
    """6 人記一筆全部分 → 阿六離開、阿七加入（還是 6 人）→ 改這筆金額的卡不能說成「全部的人」。"""
    _six_with_dinner(bot)
    with bot.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE line_user_id='Ua6'")
        conn.commit()
    bot.send("我是 阿七", user="Ua7")
    with bot.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=1")
        conn.commit()
    bot.send("改 #1 金額 600")
    t = texts(_flex_of(bot))
    assert "6 人平分，每人 MYR 100.00" in t and any(x.startswith("分：") and "阿六" in x for x in t)


def test_multi_currency_detail_is_one_card():
    exps = _exps(12) + [Exp(3, "TWD", 60000, 3, tuple(sorted(split_equal(60000, list(range(1, 13)), 3))))]
    derivs, pending = derive(exps)
    assert len(derivs) == 2
    msg = flex.detail_message(derivs, pending, NAMES, {}, ledger_url=URL, group_size=12)
    _fits(msg)
    assert msg["contents"]["type"] == "bubble"
    t = texts(msg)
    assert "MYR｜共 2 筆，總花費" in t and "TWD｜共 1 筆，總花費" in t and "🧮 結算明細" in t
    assert _all(msg).count(URL) == 1


def test_merged_needs_rates_the_web_can_use(bot, settings):
    """聊天室用了剛查到、但沒存成功的牌價合併成 TWD；網頁不連網、只用存下來的匯率 → 算不出同一份 → 完整卡。
    存了管理員匯率（網頁也用得到）且跟聊天室同一份 → 精簡。"""
    from decimal import Decimal

    from app import ledger
    from app.commands import settle_fx
    from app.settle import RateSource
    _six_with_dinner(bot)
    s = dataclasses.replace(settings, settle_currency="TWD")
    live = {"MYR": RateSource(Decimal("7.1"), Decimal(1), "1 MYR = 7.1 TWD（兆豐牌價）", kind="live")}
    with bot.db() as conn:
        assert settle_fx.compact_size(conn, s, _ctx(), "TWD", live) is None          # 網頁沒有匯率
        conn.execute("BEGIN IMMEDIATE")
        ledger.set_rate_pair(conn, GROUP, "MYR", "TWD", "7", "1", "Uuser1")
        conn.commit()
        exps = ledger.settle_expenses(conn, GROUP)
        stored, base, _ = settle_fx.settle_rates(conn, s, GROUP, exps, "TWD")
        assert base == "TWD" and stored
        assert settle_fx.compact_size(conn, s, _ctx(), "TWD", stored) == 6           # 同一份匯率 → 精簡
        assert settle_fx.compact_size(conn, s, _ctx(), "TWD", live) is None          # 聊天室用的不一樣 → 完整
        msg = commands.settle(conn, s, _ctx()).messages[0]                           # 指令層：用存的匯率 → 精簡
        assert "應負擔" not in texts(msg)


def test_settle_currency_changed_during_fetch_is_full(bot, settings, monkeypatch):
    """合併結算在背景查牌價時管理員把結算幣別改成 JPY：事件開始時的設定（TWD）跟網頁現在的合併幣別不同
    → compact_size 要在寫入交易裡重讀設定 → 完整卡。沒改設定時同一條路是精簡卡（對照組）。"""
    from app import ledger
    _six_with_dinner(bot)
    with bot.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ledger.set_rate_pair(conn, GROUP, "MYR", "TWD", "7", "1", "Uuser1")
        conn.execute("UPDATE group_settings SET settle_currency='TWD' WHERE group_id=?", (GROUP,))
        conn.commit()
    worker = bot.client.app_state.worker
    monkeypatch.setattr(commands, "needs_live", lambda *a, **kw: True)      # 強制走「先查牌價」
    changed = []

    async def fetch(ctx):
        if changed:
            with worker.db.write() as conn:
                conn.execute("UPDATE group_settings SET settle_currency='JPY' WHERE group_id=?", (GROUP,))
        return None
    monkeypatch.setattr(worker, "_live_quotes", fetch)

    bot.send("結算")
    assert "應負擔" not in texts(_flex_of(bot))                                # 設定沒變 → 精簡
    changed.append(1)
    bot.send("結算")
    assert last_result_currency(bot) == "TWD"                                  # 聊天室照事件開始時的 TWD 合併
    assert "應負擔" in texts(_flex_of(bot))                                    # 網頁現在合併 JPY → 完整卡


def last_result_currency(bot) -> str:
    return json.loads(bot.rows("SELECT result_json FROM event_jobs WHERE result_json IS NOT NULL "
                               "ORDER BY rowid DESC LIMIT 1")[0][0])["currency"]


def test_commit_reads_active_members_inside_transaction(bot, settings, monkeypatch):
    """commit_text 的「全部的人」用寫入交易內讀到的啟用成員，不用交易前載入的 roster。"""
    from app.entries import commit
    _group(bot, SIX)
    seen = []
    real = commit._card

    def spy(*a, **kw):
        card = real(*a, **kw)
        seen.append(a[6] if len(a) > 6 else kw.get("active"))
        return card
    monkeypatch.setattr(commit, "_card", spy)
    bot.send("晚餐 1200 全部分")
    assert seen and seen[-1] is not None and len(seen[-1]) == 6
