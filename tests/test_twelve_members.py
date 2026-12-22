"""群組人數上限 12 人（2026-12-17，原本 8）：常數一致、12 人分攤寫得進去、13 人被擋、
列成員的 quick reply（LINE 最多 13 顆）在 12 人群組不超過、不漏人、Flex 12 人版不超過大小限制。"""

from __future__ import annotations

import pytest

from app import card_samples, flex, group_conf, intent, ledger, setup
from app.commands import members
from app.extractor.schemas import WEIGHTS_SCHEMA
from app.flex import choice_quick, with_quick_reply

from .conftest import ADMIN
from .conftest import intent as llm_intent
from .test_m4d import NEW, Tapper, enable, quick

LINE_QUICK_MAX = 13
NAMES = ["甲", "乙", "丙", "丁", "戊", "己", "庚", "辛", "壬", "癸", "子", "丑", "寅"]   # 第 13 位＝超過上限
UIDS = [ADMIN] + [f"U{i}x" for i in range(1, len(NAMES))]


def test_limits_consistent():
    assert group_conf.MAX_MEMBERS == ledger.MAX_SPLIT_HARD == members.WELCOME_MAX == intent.MAX_MEMBER_BUTTONS == 12
    assert WEIGHTS_SCHEMA["maxItems"] == 12                     # 每人都能帶份數
    assert group_conf.split_limit(12) == 12 and group_conf.split_limit(20) == 12


@pytest.fixture
def tap(bot):
    return Tapper(bot)


def twelve(bot, tap, n: int = 12):
    """新群組：啟用、人數設 12、登記前 n 位（甲＝擁有者）。"""
    enable(bot, tap)
    tap("cmd=setup&step=members&v=12")
    for uid, name in zip(UIDS[:n], NAMES[:n], strict=True):
        bot.send(f"我是 {name}", user=uid, group=NEW)


def items(actions: list[dict]) -> list[dict]:
    """實際送出去的 quick reply（with_quick_reply 超過 13 顆會默默截掉）。"""
    return [i["action"] for i in with_quick_reply(["x"], actions)[0]["quickReply"]["items"]]


def test_split_twelve_ok_thirteen_rejected(bot, tap):
    twelve(bot, tap, 13)
    out = bot.send("晚餐 1300 " + " ".join(NAMES) + " 分", user=UIDS[1], group=NEW)
    assert "最多 12 人" in out and bot.rows("SELECT COUNT(*) FROM expenses")[0][0] == 0
    bot.send("晚餐 1000 " + " ".join(NAMES[:12]) + " 分", user=UIDS[1], group=NEW)
    shares = [r[0] for r in bot.rows("SELECT share_minor FROM expense_shares ORDER BY member_id")]
    assert len(shares) == 12 and sum(shares) == 100000 and set(shares) == {8333, 8334}


def test_ledger_split_hard_limit():
    ok = ledger.split_equal(100000, list(range(1, 13)), 1)
    assert len(ok) == 12 and sum(v for _, v in ok) == 100000


def test_twelve_group_auto_confirms(bot, tap):
    twelve(bot, tap)
    assert bot.rows("SELECT roster_ready FROM groups WHERE group_id=?", (NEW,))[0][0] == 1


# ---- quick reply：12 人群組列成員的地方都 ≤ 13 顆、不漏人 ----

def test_quick_setup_members_view(bot, tap):
    enable(bot, tap)
    tap("cmd=setup&step=country&v=MY&w=1")
    assert "總共幾個人" in tap("cmd=setup&step=dates_skip&w=1")
    acts = quick(bot.line)
    counts = [a["data"].split("v=")[1].split("&")[0] for a in acts if "step=members" in a["data"]]
    assert counts == [str(n) for n in range(2, 13)] and len(acts) <= LINE_QUICK_MAX


def test_quick_coadmin_lists_everyone(bot, tap):
    twelve(bot, tap)
    tap("cmd=setup&step=coadmin")
    acts = quick(bot.line)
    labels = [a["label"] for a in acts]
    assert len(acts) <= LINE_QUICK_MAX and labels[-1] == "完成"
    assert [x.removeprefix("＋ ") for x in labels[:-1]] == NAMES[1:12]            # 擁有者不列；其他 11 人都在


def test_quick_coadmin_over_cap_still_fits(bot, tap):
    twelve(bot, tap, 13)            # 超過上限（有人多登記、還沒停用）：最多列 12 人＋完成
    tap("cmd=setup&step=coadmin")
    acts = quick(bot.line)
    assert len(acts) == LINE_QUICK_MAX and acts[-1]["label"] == "完成"


@pytest.mark.parametrize("missing", ["payer", "payee"])
def test_quick_repay_pick_lists_everyone(bot, tap, fake_extractor, missing):
    twelve(bot, tap)
    who = {"payer": None, "participants": ["m12"]} if missing == "payer" else {"payer": "m12", "participants": []}
    fake_extractor.text_results = [llm_intent("repay", amount="100", **who)]
    bot.send("還錢 100", user=UIDS[1], group=NEW)
    acts = quick(bot.line)
    labels = [a["label"] for a in acts]
    assert len(acts) <= LINE_QUICK_MAX and labels[-1] == "❌ 取消"
    assert labels[:-1] == NAMES[:11]                                             # 除了已知的那位（寅以外 11 人）


def test_quick_repay_layout_over_cap():
    names = {i: f"人{i}" for i in range(1, 16)}
    payload = {"payer": None, "payee": 1, "amount_minor": 100, "currency": "TWD", "ambiguous": False, "said": "x"}
    *_, options = intent.repay_layout(payload, names.get, sorted(names))
    acts = choice_quick("T", options)
    assert len(acts) == LINE_QUICK_MAX and items(acts) == acts


def test_quick_welcome_twelve(bot, tap, fake_line):
    from .test_members_join import joined_event
    from .conftest import post_events
    enable(bot, tap)
    tap("cmd=setup&step=members&v=12")
    uids = [f"Uw{i}" for i in range(14)]
    fake_line.profiles.update({u: f"新人{chr(0x4e00 + i)}" for i, u in enumerate(uids)})
    ev = joined_event("J1", *uids)
    ev["source"]["groupId"] = NEW
    post_events(bot.client, [ev])
    bot.drain()
    acts = quick(bot.line)
    assert len(acts) == 12 == len(items(acts))                                   # 一次最多 12 顆，不會被 13 截掉


def test_pure_views_fit_quick_reply():
    people = [{"uid": f"U{i}", "name": f"人{i}", "state": "ok", "reason": None} for i in range(12)]
    _, _, acts, _ = members.welcome_view("Bot", people)
    assert len(acts) == 12 and items(acts) == acts
    _, _, acts, _ = setup.members_view(True, 12, 12)
    assert len(acts) == 11 and items(acts) == acts
    many = [(i, f"人{i}", False) for i in range(2, 20)]
    _, _, acts, _ = setup.coadmin_view(many)
    assert len(acts) == LINE_QUICK_MAX and acts[-1]["label"] == "完成"


# ---- Flex：12 人版都在大小限制內 ----

def test_twelve_person_cards_within_limits():
    cases = card_samples.twelve_cases()
    assert {"settle_12", "settle_detail_12", "settle_detail_12_big", "entry_12_equal", "entry_12_uneven",
            "entry_12_subset", "entry_12_all_differ", "spending_12", "personal_12", "pending_12", "members_12", "choice_repay_payer_12",
            "choice_repay_payee_12", "member_welcome_many_12", "member_join_more_12", "member_join_ready_12",
            "settle_12_fx", "settle_detail_12_fx"} == set(cases)
    for name, msg in cases.items():
        assert msg is not None, name
        bs = msg["contents"]["contents"] if msg["contents"]["type"] == "carousel" else [msg["contents"]]
        assert flex._size(msg) <= flex.MAX_MESSAGE_BYTES and len(bs) <= flex.MAX_BUBBLES, name
        assert all(flex._size(b) <= flex.MAX_BUBBLE_BYTES for b in bs), name
    detail = cases["settle_detail_12_big"]["contents"]
    assert detail["type"] == "carousel" and len(detail["contents"]) > 1          # 48 筆仍是清單版（沒退回摘要）
    for kind in ("members", "coadmin", "summary"):                                # 群組設定卡的大版本＝12 人
        assert card_samples.setup_preview(kind, big=True) is not None


@pytest.mark.parametrize("word", ["12個人分", "十二個人分", "十二人平分"])
def test_rule_fallback_count_twelve(bot, tap, word):
    """規則備援：「十二個人分」以前只認得一個中文字（十一、十二會對不到）。"""
    twelve(bot, tap)
    bot.send(f"晚餐 1200 {word}", user=UIDS[1], group=NEW)
    shares = [r[0] for r in bot.rows("SELECT share_minor FROM expense_shares")]
    assert shares == [10000] * 12


def test_schema_limits_follow_member_cap():
    from app import group_conf
    from app.extractor import schemas
    assert schemas.MAX_PORTIONS == group_conf.MAX_MEMBERS
    assert schemas.WEIGHTS_SCHEMA["maxItems"] == group_conf.MAX_MEMBERS
