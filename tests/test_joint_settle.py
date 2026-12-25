"""JS-02 一起結算（joint-settlement §5.1–§5.4、§8）：同一個錢包的人結算時合成一筆轉帳，隨時可分開，
每一筆帳與每個人的淨額都不變。

名單（ready）：Remus(Uuser1) 阿明(Uming) 小王(Uwang) 阿傑(Ujie)；群組結算幣別 TWD。奶奶＝阿明負責的家人。
"""

from __future__ import annotations

import ast
import json
import random
import subprocess
from pathlib import Path

import pytest

from app import card_samples, flex, group_conf, joint, ledger, ledger_web, purge, report, settle
from app.commands import joint_settle, settle_fx
from app.context import Ctx, Reply
from app.db import MIGRATIONS, connect, migrate
from app.settle import Exp, Unit, derive
from app.worker.events import postback_command

from .conftest import ADMIN, GROUP
from .test_compact_cards import _fits
from .test_flex import texts, valid
from .test_fx_usd_bridge import set_pair
from .test_liff_repay import (NODE, STATIC, TWELVE, USERS, _gs, add, last_messages, make_app, page,  # noqa: F401
                              ready, repays, say, set_group, settings, settle_card, verifier)
from .test_vm_caretaker import acts, data_of, labels, leave as leave_line, row
from .test_vm_foundation import _v21_db

ROOT = Path(__file__).resolve().parent.parent


# ---- 工具 ----

def exp(seq, cur, amount, payer, shares: dict, kind="expense") -> Exp:
    return Exp(seq, cur, amount, payer, tuple(sorted(shares.items())), False, kind)


def table(*units) -> dict:
    return {m: u for u in units for m in u.ids}


def press(bot, label: str, user: str) -> str:
    """按最後一次回覆裡字是 label 的按鈕。"""
    return bot.press(data_of(bot, label), user=user)


def together(bot, *names: str) -> None:
    """直接把幾位真人設成一起結算（不走按鈕）。"""
    with bot.db() as conn:
        for n in names[1:]:
            joint.merge(conn, GROUP, bot.member_id(names[0]), bot.member_id(n))
        conn.commit()


def with_nana(bot, joined=True) -> int:
    mid = bot.add_virtual("奶奶", "阿明")
    if joined:
        with bot.db() as conn:
            joint.set_cared(conn, row(bot, mid), True)
            conn.commit()
    return mid


def state(bot) -> dict:
    """名字 → (settle_group, settle_joint)。"""
    return {r["nickname"]: (r["settle_group"], r["settle_joint"]) for r in
            bot.rows("SELECT * FROM members WHERE group_id=? AND kind<>'void' AND nickname IS NOT NULL",
                     (GROUP,))}


def revs(bot) -> dict:
    return {r["nickname"]: r["settle_rev"] for r in bot.rows("SELECT * FROM members WHERE group_id=?", (GROUP,))}


def bumped(before: dict, after: dict) -> set:
    return {n for n in after if after[n] > before.get(n, 0)}


def version(bot) -> int:
    return bot.rows("SELECT ledger_version FROM groups WHERE group_id=?", (GROUP,))[0][0]


def audits(bot) -> list[tuple]:
    return [(json.loads(r["before_json"] or "null"), json.loads(r["after_json"] or "null")) for r in bot.rows(
        "SELECT * FROM audit_log WHERE group_id=? AND action='member' ORDER BY id", (GROUP,))]


def unit_names(bot) -> dict:
    with bot.db() as conn:
        t = joint.units(conn, GROUP)
        names = ledger.all_names(conn, GROUP)
        return {str(names[m]): joint.unit_name(u.ids, names) for m, u in t.items()}


def transfers(bot, settings) -> list[tuple]:
    with bot.db() as conn:
        derivs = settle_fx.compute(conn, _gs(conn, settings), GROUP, ledger.settle_expenses(conn, GROUP))[0]
        names = joint.short_names(conn, GROUP, joint.units(conn, GROUP))
        return [(d.currency, str(names[a]), str(names[b]), v) for d in derivs for a, b, v in d.transfers]


def spec_example(bot) -> None:
    """設計稿：阿明 −1,200、小王 +300、阿傑 +1,200、Remus −300。"""
    add(bot, "TWD", 120000, "阿傑", ["阿明"])
    add(bot, "TWD", 30000, "小王", ["Remus"])


# ---- 資料庫 v23 ----

def _schema(path) -> list:
    with connect(path) as c:
        cols = [tuple(r) for r in c.execute("PRAGMA table_info(members)")]
        return [cols, [tuple(r) for r in c.execute("PRAGMA foreign_key_list(members)")],
                c.execute("SELECT sql FROM sqlite_master WHERE name='members'").fetchone()[0]]


def _run_steps(path, upto: int, start: int = 0) -> None:
    conn = connect(path)
    for step in MIGRATIONS[start:upto]:
        if callable(step):
            step(conn)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
    conn.execute(f"PRAGMA user_version = {upto}")
    conn.close()


def test_v22_to_v23_same_as_fresh_and_keeps_rows(tmp_path):
    fresh, old = tmp_path / "fresh.db", _v21_db(tmp_path / "old.db")
    _run_steps(old, 22, 21)                                  # 正式機現在的樣子
    with connect(old) as c:
        before = [tuple(r) for r in c.execute("SELECT * FROM members ORDER BY member_id")]
    assert migrate(fresh) == migrate(old) == len(MIGRATIONS)
    assert _schema(fresh) == _schema(old)
    assert [c[1] for c in _schema(old)[0]][-4:-2] == ["settle_group", "settle_rev"]
    with connect(old) as c:
        assert [tuple(r) for r in c.execute("SELECT * FROM members ORDER BY member_id")] == \
            [r + (None, 0, None, None) for r in before]
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []


# ---- 計算 ----

def _random_exps(rnd, n=12, k=20) -> list[Exp]:
    out = []
    for i in range(1, k + 1):
        ids = rnd.sample(range(1, n + 1), rnd.randrange(1, n))
        amount = rnd.randrange(100, 500000)
        shares = dict(settle_split(amount, ids))
        out.append(exp(i, rnd.choice(["TWD", "MYR"]), amount, rnd.randrange(1, n + 1), shares))
    return out


def settle_split(amount, ids):
    return ledger.split_equal(amount, ids, ids[0])


def _random_units(rnd, n=12) -> dict:
    ids = list(range(1, n + 1))
    rnd.shuffle(ids)
    a, b = sorted(ids[:2]), sorted(ids[2:5])
    return table(Unit(tuple(a), (ids[5],)), Unit(tuple(b)))


@pytest.mark.parametrize("seed", range(20))
def test_no_units_same_as_before(seed):
    """沒有任何組：結果跟原本的演算法完全一樣（個人淨額直接貪婪配對；台幣先湊整數元）。"""
    exps = _random_exps(random.Random(seed))
    for kw in ({}, {"rates": settle.as_rates(settle.Decimal("7.5"))}):
        a, b = derive(exps, **kw), derive(exps, units={}, **kw)
        assert a == b
        for d in a[0]:
            net = {m: p.net for m, p in d.people.items()}
            assert d.transfers == settle.transfers(settle.whole_twd(net) if d.currency == "TWD" else net)


@pytest.mark.parametrize("seed", range(20))
def test_units_settle_and_keep_personal_net(seed):
    rnd = random.Random(seed)
    exps, units = _random_exps(rnd), _random_units(rnd)
    plain, joined = derive(exps)[0], derive(exps, units=units)[0]
    for p, d in zip(plain, joined, strict=True):
        assert d.people == p.people and d.balances == p.balances           # 每人一列完全不變
        left = {}
        for m, v in d.balances.items():
            left[settle.unit_ids(units, m)] = left.get(settle.unit_ids(units, m), 0) + v
        for a, b, v in d.transfers:
            assert v > 0 and settle.unit_ids(units, a) != settle.unit_ids(units, b)     # 組內互欠不出現
            left[settle.unit_ids(units, a)] += v
            left[settle.unit_ids(units, b)] -= v
            assert d.currency != "TWD" or v % 100 == 0
        assert all(abs(v) < (100 if d.currency == "TWD" else 1) for v in left.values())    # 台幣差不到 1 元，其他剛好 0
        paid = [exp(100 + i, d.currency, v, a, {b: v}, "repayment") for i, (a, b, v) in enumerate(d.transfers)]
        (again,) = [x for x in derive([*exps, *paid], units=units)[0] if x.currency == d.currency]
        assert again.transfers == []


def test_representative_order():
    real2 = Unit((1, 2), (5,))
    rep = lambda bal, u=real2: next(iter(settle.unit_balances(bal, table(u))))       # noqa: E731
    assert rep({1: -10, 2: -90, 5: -500}) == 2                # 真人優先，再看淨額絕對值
    assert rep({1: 300, 2: -100, 5: -900}) == 2               # 方向跟單位相同的先（單位要付，1 是要收）
    assert rep({1: -50, 2: -50, 5: 0}) == 1                   # 一樣 → 編號小
    assert rep({5: -500, 3: 500}) == 1                        # 真人沒有帳也是他代表（不會記成代加入的人還錢）
    assert settle.unit_balances({1: -10, 2: 30, 7: -20}, table(Unit((1, 2)))) == {2: 20, 7: -20}


def test_offset_looks_at_transfers_with_same_units():
    """offset＝原幣分開還要轉、合併後剛好抵掉。單位內互欠不算「還要轉」。"""
    exps = [exp(1, "MYR", 100, 1, {2: 100}), exp(2, "TWD", 750, 2, {1: 750})]
    rates = settle.as_rates(settle.Decimal("7.5"))
    assert derive(exps, rates)[0][0].offset                                    # 沒有組：照舊
    d = derive(exps, rates, units=table(Unit((1, 2))))[0][0]
    assert not d.offset and not d.transfers                                    # 一起結算：本來就不用轉 → 已結清
    three = [*exps, exp(3, "MYR", 100, 1, {3: 100}), exp(4, "TWD", 750, 3, {1: 750})]
    assert derive(three, rates, units=table(Unit((1, 2))))[0][0].offset


def _settle_calls(path: Path) -> list[tuple[int, bool]]:
    """這個檔每個 derive(...)／settle.settle(...) 呼叫：(行號, 有沒有帶 units)。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules, functions = set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            for a in n.names:
                if a.name == "settle" and not (n.module or "").endswith("settle_fx"):
                    modules.add(a.asname or a.name)
                if (n.module or "").split(".")[-1] == "settle" and a.name in ("derive", "settle"):
                    functions.add(a.asname or a.name)
    if path.name == "settle.py":
        functions |= {"derive"}
    modules -= {"settle"} if path.name == "router.py" else set()
    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        hit = (isinstance(f, ast.Name) and f.id in functions) or (
            isinstance(f, ast.Attribute) and f.attr in ("derive", "settle") and isinstance(f.value, ast.Name)
            and f.value.id in modules)
        if hit:
            out.append((n.lineno, any(k.arg == "units" for k in n.keywords) or len(n.args) >= 5))
    return out


def test_every_derive_caller_passes_units():
    """正式程式（app、scripts）每個 derive／settle 呼叫都要帶單位對照表；示範與樣張明寫空表。漏帶就紅。"""
    found, missing = {}, []
    for path in [*(ROOT / "app").rglob("*.py"), *(ROOT / "scripts").glob("*.py")]:
        for line, ok in _settle_calls(path):
            found.setdefault(path.name, 0)
            found[path.name] += 1
            if not ok:
                missing.append(f"{path.relative_to(ROOT)}:{line}")
    assert not missing, missing
    # 掃得到東西（改了 import 寫法就要改掃描）
    assert {"settle_fx.py", "ledger_web.py", "summary.py", "help_menu.py", "card_samples.py", "settle.py",
            "flex_preview.py"} <= set(found)
    # 判斷「還有沒有錢要收付」的五處用 settle_fx.compute（照群組設定），不自己算一份原幣的
    assert not {"purge.py", "views.py", "intent.py", "members.py", "member_card.py"} & set(found)
    assert found["settle_fx.py"] == 3 and found["ledger_web.py"] == 2


# ---- 單位與名稱 ----

def test_unit_name_rules(ready):
    names = {1: "阿明", 2: "小美", 3: "奶奶", 4: "爺爺"}
    assert joint.unit_name((1, 2), names) == "阿明＋小美"
    assert joint.unit_name((1, 2, 3), names) == "阿明＋小美＋奶奶"
    assert joint.unit_name((1, 2, 3, 4), names) == "阿明＋小美等 4 人"
    with_nana(ready)
    assert unit_names(ready) == {"阿明": "阿明＋奶奶", "奶奶": "阿明＋奶奶"}
    together(ready, "小王", "阿明")                      # 真人在前、照編號，家人在後
    assert set(unit_names(ready).values()) == {"阿明＋小王＋奶奶"}


def test_units_empty_without_groups(ready):
    with_nana(ready, joined=False)
    assert unit_names(ready) == {}


# ---- 邀請、同意 ----

def test_invite_accept_flow(ready):
    ming, wang = ready.member_id("阿明"), ready.member_id("小王")
    out = ready.send("一起結算", user="Uming")
    assert "👫 你要跟誰一起結算？" in out and "帳還是各記各的，只有最後轉帳合成一筆" in out
    assert labels(ready) == ["Remus", "小王", "阿傑"]                # 其他真人各一顆，沒有自己
    v = version(ready)
    press(ready, "小王", "Uming")
    msgs = last_messages(ready)
    assert msgs[0]["type"] == "textV2"                               # 邀請一定 @ 對方
    assert msgs[0]["substitution"] == {f"m{wang}": {"type": "mention", "mentionee": {"type": "user", "userId": "Uwang"}}}
    assert msgs[0]["text"] == f"{{m{wang}}} 阿明想跟你一起結算"
    card = msgs[1]["text"]
    assert "同意後，阿明、小王的帳會合成一筆算" in card and "隨時可以分開。只有小王能按" in card
    assert labels(ready) == ["同意", "不要"] and state(ready)["阿明"] == (None, 0) and version(ready) == v
    yes = data_of(ready, "同意")
    assert yes == f"cmd=joint_yes&a={ming}&b={wang}&ra=0&rb=0&tr={ready.tr}"
    for other in ("Uming", "Uuser1", ADMIN):                         # 只有小王本人，管理員也不能代按
        assert "只有小王本人能按" in ready.press(yes, user=other)
    assert state(ready)["小王"] == (None, 0)
    ready.press(yes, user="Uwang")
    msgs = last_messages(ready)
    assert msgs[0]["text"] == f"✅ {{m{ming}}}＋{{m{wang}}} 之後一起結算" and len(msgs[0]["substitution"]) == 2
    assert "不想一起算，按〔分開算〕" in msgs[1]["text"] and labels(ready) == ["看最新結算", "分開算"]
    assert state(ready)["阿明"] == state(ready)["小王"] == (min(ming, wang), 0)
    assert set(revs(ready).values()) == {0} and version(ready) == v + 1      # 有人加入：還在等的邀請照樣有效
    assert audits(ready)[-1] == ({"joint_groups": [[ming], [wang]]}, {"joint_groups": [[ming, wang]]})
    # 連按兩次：不壞、不再改
    after = (revs(ready), version(ready), len(audits(ready)))
    assert "已經一起結算了" in ready.press(yes, user="Uwang")
    assert (revs(ready), version(ready), len(audits(ready))) == after


def test_invite_cards_flex_on(ready):
    ready.send("一起結算", user="Uming")
    valid(last_messages(ready)[0])
    press(ready, "小王", "Uming")
    m, card = last_messages(ready)
    assert m["type"] == "textV2" and "👫 阿明想跟小王一起結算" in texts(card)
    valid(card)
    press(ready, "同意", "Uwang")
    m, card = last_messages(ready)
    assert m["type"] == "textV2" and "✅ 之後一起結算" in texts(card)
    press(ready, "分開算", "Uming")
    assert "✅ 你和小王改回分開算" in texts(last_messages(ready)[0]) and state(ready)["小王"] == (None, 0)


def test_invite_mentions_even_when_settle_mentions_off(ready):
    set_group(ready, settle_mentions=0)
    ready.send("一起結算", user="Uming")
    press(ready, "小王", "Uming")
    assert last_messages(ready)[0]["type"] == "textV2"


def invite(bot, a="Uming", b="小王") -> str:
    bot.send("一起結算", user=a)
    press(bot, b, a)
    return data_of(bot, "同意")


@pytest.mark.parametrize("change", ["left_a", "left_b", "declined", "nana_left", "stop_a", "stop_b"])
def test_old_invite_expires(ready, change):
    if change == "nana_left":
        with_nana(ready)
    elif change.startswith("left"):
        together(ready, "阿明" if change == "left_a" else "小王", "阿傑")
    yes = invite(ready)
    if change.startswith("left"):
        ready.send("分開算", user="Ujie")
    elif change == "declined":
        before = revs(ready)
        assert "照舊分開算" in press(ready, "不要", "Uwang")
        assert bumped(before, revs(ready)) == {"小王"}
    elif change == "nana_left":
        ready.press(f"cmd=joint_off&m={ready.member_id('奶奶')}&tr={ready.tr}", user="Uming")
    else:
        with ready.db() as conn:
            conn.execute("UPDATE members SET active=0 WHERE nickname=?", ("阿明" if change == "stop_a" else "小王",))
    before = state(ready)
    assert "這個邀請過期了，請重新按一起結算" in ready.press(yes, user="Uwang")
    assert state(ready) == before


def test_invite_several_people_at_once(ready):
    """同一張選人卡連著按三個人：誰先同意都不會讓別人的邀請過期；有人按〔不要〕只作廢他自己那張。"""
    with_nana(ready, joined=False)
    ready.send("一起結算", user="Uming")
    picks = {n: data_of(ready, n) for n in ("小王", "阿傑", "Remus")}
    assert "可以按好幾個人，各自同意才算" in last_messages(ready)[0]["text"]
    yes = {}
    for n, d in picks.items():
        ready.press(d, user="Uming")
        yes[n] = data_of(ready, "同意")
    ready.press(yes["小王"].replace("joint_yes", "joint_no"), user="Uwang")
    ready.press(yes["阿傑"], user="Ujie")
    ready.press(f"cmd=joint_on&m={ready.member_id('奶奶')}&tr={ready.tr}", user="Uming")      # 家人加入也一樣
    ready.press(yes["Remus"], user="Uuser1")
    msgs = last_messages(ready)
    assert len(msgs[0]["substitution"]) == 3 and "Remus、阿明、阿傑、奶奶" in msgs[1]["text"]
    assert "這個邀請過期了" in ready.press(yes["小王"], user="Uwang") and state(ready)["小王"] == (None, 0)
    ready.press(picks["小王"], user="Uming")                         # 舊的選人卡還能再邀一次
    press(ready, "同意", "Uwang")
    assert state(ready)["小王"][0] == state(ready)["Remus"][0] is not None


def test_decline_only_invitee(ready):
    yes = invite(ready)
    no = yes.replace("joint_yes", "joint_no")
    assert "只有小王本人能按" in ready.press(no, user="Uming") and set(revs(ready).values()) == {0}
    ready.press(yes, user="Uwang")
    assert "已經一起結算了" in ready.press(no, user="Uwang")          # 同意之後按〔不要〕不會拆組
    assert state(ready)["小王"][0] is not None


def test_joint_buttons_need_current_trip(ready):
    yes = invite(ready)
    for data in (yes.split("&tr=")[0] + "&tr=zzzzzz", "cmd=joint_leave&tr=zzzzzz",
                 f"cmd=joint_ask&m={ready.member_id('小王')}&tr=zzzzzz"):
        assert ready.press(data, user="Uwang") == group_conf.STALE_BUTTON
    assert state(ready)["小王"] == (None, 0)


def test_merge_whole_groups_with_family(ready):
    """兩邊原本各有組、各帶家人 → 整組合併；邀請卡列出合併後的所有人。"""
    with_nana(ready)
    dog = ready.add_virtual("小寶", "小王")
    with ready.db() as conn:
        joint.set_cared(conn, row(ready, dog), True)
    together(ready, "小王", "阿傑")
    ready.press(f"cmd=joint_ask&m={ready.member_id('阿傑')}&tr={ready.tr}", user="Uming")
    assert "同意後，阿明、小王、阿傑、奶奶、小寶的帳會合成一筆算" in last_messages(ready)[1]["text"]
    press(ready, "同意", "Ujie")
    assert set(unit_names(ready).values()) == {"阿明＋小王等 5 人"} and len(unit_names(ready)) == 5
    assert {n: g for n, (g, _) in state(ready).items()} == {
        "Remus": None, "奶奶": None, "小寶": None, **dict.fromkeys(("阿明", "小王", "阿傑"), ready.member_id("阿明"))}


def test_ask_rejects_non_members(ready):
    nana = with_nana(ready)
    ask = f"cmd=joint_ask&tr={ready.tr}&m="
    assert "已經不在名單上" in ready.press(ask + str(nana), user="Uwang")            # 代加入的人不能被邀
    assert "不用跟自己" in ready.press(ask + str(ready.member_id("小王")), user="Uwang")
    assert "先加入記帳" in ready.press(ask + str(ready.member_id("小王")), user=ADMIN)  # 不是成員的管理員
    together(ready, "阿明", "小王")
    assert "已經一起結算了" in ready.press(ask + str(ready.member_id("小王")), user="Uming")


# ---- 分開算 ----

def test_leave_takes_family_and_renumbers(ready):
    with_nana(ready)
    together(ready, "阿明", "小王", "阿傑")
    before, v = revs(ready), version(ready)
    out = ready.send("分開算", user="Uming")
    assert "✅ 你和小王、阿傑改回分開算" in out and "你和小王、阿傑之間的帳會重新出現在結算" in out
    assert "小王、阿傑還是一起結算" in out and "奶奶還是跟你一起結算" in out and labels(ready) == ["看最新結算"]
    wang = ready.member_id("小王")
    assert state(ready) == {"Remus": (None, 0), "阿明": (None, 0), "小王": (wang, 0), "阿傑": (wang, 0), "奶奶": (None, 1)}
    assert unit_names(ready)["奶奶"] == "阿明＋奶奶" and unit_names(ready)["小王"] == "小王＋阿傑"
    assert bumped(before, revs(ready)) == {"阿明", "小王", "阿傑"} and version(ready) == v + 1
    ready.send("分開算", user="Ujie")                      # 只剩一位真人 → 設回 NULL
    assert all(g is None for g, _ in state(ready).values())
    out = ready.send("分開算", user="Ujie")
    assert "沒有跟別人一起結算" in out and labels(ready) == ["一起結算"]
    ready.send("分開算", user="Uming")                     # 只跟家人一起 → 給家人的按鈕
    assert labels(ready) == ["奶奶分開算"]


# ---- 代加入的人 ----

def test_family_on_only_caretaker_off_caretaker_or_admin(ready):
    nana = with_nana(ready, joined=False)
    together(ready, "阿明", "小王")
    on, off = (f"cmd=joint_{x}&m={nana}&tr={ready.tr}" for x in ("on", "off"))
    for other in ("Uwang", ADMIN):
        assert "只有負責奶奶的人（阿明）可以按" in ready.press(on, user=other)
    v = version(ready)
    ready.press(on, user="Uming")
    m, card = last_messages(ready)
    assert m["type"] == "textV2" and list(m["substitution"]) == [f"m{ready.member_id('小王')}"]   # @ 同組其他真人
    assert "一起結算：阿明、小王、奶奶" in card["text"] and labels(ready) == ["看最新結算", "奶奶分開算"]
    assert set(revs(ready).values()) == {0} and version(ready) == v + 1
    assert audits(ready)[-1] == ({"member_id": nana, "settle_joint": 0}, {"member_id": nana, "settle_joint": 1})
    assert "已經跟你一起結算了" in ready.press(on, user="Uming")
    assert "只有負責奶奶的人（阿明）或管理員可以按" in ready.press(off, user="Uwang")
    before = revs(ready)
    assert "奶奶改回分開算" in ready.press(off, user=ADMIN)
    assert state(ready)["奶奶"] == (None, 0) and bumped(before, revs(ready)) == {"阿明", "小王"}


def test_open_card_lists_family_and_leave(ready):
    with_nana(ready, joined=False)
    together(ready, "阿明", "小王")
    out = ready.send("一起結算", user="Uming")
    assert "現在一起結算：阿明、小王" in out
    assert labels(ready) == ["Remus", "阿傑", "奶奶跟我一起結算", "分開算"]
    press(ready, "奶奶跟我一起結算", "Uming")
    ready.send("一起結算", user="Uming")
    assert labels(ready) == ["Remus", "阿傑", "奶奶分開算", "分開算"]


def test_open_card_when_nobody_else(ready):
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname<>'阿明'")
    assert "現在沒有其他人可以選" in ready.send("一起結算", user="Uming") and labels(ready) == []


def test_member_card_entries(ready):
    nana = with_nana(ready, joined=False)
    ready.send("成員 奶奶", user="Uming")
    assert labels(ready)[0] == "奶奶跟我一起結算"
    ready.send("成員 奶奶", user=ADMIN)
    assert "奶奶跟我一起結算" not in labels(ready)
    ready.press(f"cmd=joint_on&m={nana}&tr={ready.tr}", user="Uming")
    assert "一起結算：阿明、奶奶" in ready.send("成員 奶奶", user="Uming") and labels(ready)[0] == "奶奶分開算"
    ready.send("成員 奶奶", user=ADMIN)
    assert labels(ready)[0] == "奶奶分開算"
    ready.send("成員 阿明", user="Uming")
    assert labels(ready)[0] == "一起結算"
    ready.send("成員 小王", user="Uming")
    assert labels(ready)[0] == "跟小王一起結算"
    together(ready, "阿明", "小王")
    ready.send("成員 小王", user="Uming")
    assert labels(ready) == []
    ready.send("成員 阿明", user="Uming")
    assert labels(ready)[0] == "分開算"


# ---- 入口 ----

@pytest.mark.parametrize("text,word", [("一起結算", "你要跟誰一起結算"), ("一起結算。", "你要跟誰一起結算"),
                                       ("分開算", "沒有跟別人一起結算")])
def test_typed_words_without_model(ready, fake_extractor, text, word):
    assert word in ready.send(text, user="Uming")
    assert word in ready.send(text, user="Uming", quoted="999")          # 引用訊息時也收
    assert not getattr(fake_extractor, "text_calls", [])
    assert joint_settle.typed("晚餐 300 分開算") is None and joint_settle.typed("結算") is None


def test_quoted_receipt_split_is_not_leave(ready):
    """引用收據照片說「分開算」＝那張收據要分開，不能默默把一起結算拆掉。"""
    together(ready, "阿明", "小王")
    with ready.db() as conn:
        conn.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, event_at, received_at) "
                     "VALUES ('777', ?, 'Uming', 'x.jpg', 'image/jpeg', '2027-01-09T00:00:00Z', '2027-01-09T00:00:00Z')",
                     (GROUP,))
    assert "改回分開算" not in ready.send("分開算", user="Uming", quoted="777")
    assert state(ready)["阿明"][0] is not None


@pytest.mark.parametrize("text", ["分開算", "分開算。"])
def test_split_answer_to_open_question_is_not_leave(ready, text, monkeypatch):
    """機器人正在問「合併還是分開記」：「分開算」是回答，不能把一起結算拆掉；引用另一張收據時也不能答到這一題。"""
    from app import choices
    together(ready, "阿明", "小王")

    def ask_split():
        with ready.db() as conn:
            conn.execute("BEGIN")
            conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, state, "
                         "first_received_at, updated_at) VALUES ('IMG9', ?, 'message.image', '{\"message\":{\"id\":\"888\"}}', "
                         "'2027-01-09T00:00:00Z', 'completed', 'x', 'x') ON CONFLICT DO NOTHING", (GROUP,))
            choices.create(conn, Ctx(group_id=GROUP, event_id="Q1", user_id="Uming", text=""), "ask", {},
                           [("merge", "合併"), ("split", "分開記 2 筆")])
            conn.execute("COMMIT")

    ask_split()
    seen = []
    from app.commands import choice_resolve
    with monkeypatch.context() as m:
        m.setattr(choice_resolve, "resolve_choice",
                  lambda db, s, c, token, opt: seen.append(opt) or Reply(["答了"], {}))
        ready.send(text, user="Uming", quoted="888")            # 引用還在下載的收據：不拆組、也不答上一題
        assert seen == [] and state(ready)["阿明"][0] is not None
        ready.send(text, user="Uming")
    assert seen == ["split"] and state(ready)["阿明"][0] is not None
    ready.rows("UPDATE pending_choices SET state='cancelled'")
    assert "改回分開算" in ready.send(text, user="Uming")


def test_long_names_keep_action_in_button():
    """名字很長：縮短名字、留住動作，家人的〔…分開算〕不能變成跟自己的〔分開算〕一樣。"""
    long = "很長很長的名字" * 3
    got = [b(long, 5)[0] for b in (joint_settle.on_button, joint_settle.off_button, joint_settle.ask_button)]
    assert [len(x) for x in got] == [20] * 3
    assert got[0].endswith("…跟我一起結算") and got[1].endswith("…分開算") and got[1] != joint_settle.SPLIT_LABEL
    assert got[2].startswith("跟很長") and got[2].endswith("…一起結算")
    assert joint_settle.off_button("奶奶", 5)[0] == "奶奶分開算"


def test_postback_formats():
    ok = lambda d: postback_command({"postback": {"data": d}})             # noqa: E731
    assert ok("cmd=joint_yes&a=1&b=2&ra=0&rb=3&tr=ab") == ("joint_yes", None, {"a": 1, "b": 2, "ra": 0, "rb": 3, "tr": "ab"})
    assert ok("cmd=joint_leave&tr=ab") == ("joint_leave", None, {"tr": "ab"})
    for bad in ("cmd=joint_yes&a=1&b=2&ra=0", "cmd=joint_ask", "cmd=joint_on&m=x", "cmd=joint_no&a=0&b=2&ra=0&rb=0"):
        assert ok(bad) is None, bad


# ---- 會改變組的其他路徑 ----

def test_stop_and_leave_keep_real_group(ready):
    """真人被停用或離開 LINE 群組：組不解散、錢沒變。家人改成各自算（負責關係解除），組內真人 rev +1，有 audit。"""
    nana = with_nana(ready)
    together(ready, "阿明", "小王")
    group = state(ready)["阿明"]
    ready.send("成員停用 小王", user=ADMIN)
    assert state(ready)["小王"] == group
    ready.send("成員啟用 小王", user=ADMIN)
    before = revs(ready)
    leave_line(ready, "Uming")
    assert state(ready)["阿明"] == state(ready)["小王"] == group and state(ready)["奶奶"] == (None, 0)
    assert bumped(before, revs(ready)) == {"阿明", "小王"}
    ming = ready.member_id("阿明")
    assert audits(ready)[-1] == ({"member_id": nana, "caretaker_id": ming, "settle_joint": 1},
                                 {"member_id": nana, "caretaker_id": None, "settle_joint": 0})


@pytest.mark.parametrize("how", ["stop", "drop", "void"])
def test_family_leaving_bumps_group(ready, how):
    nana = with_nana(ready)
    together(ready, "阿明", "小王")
    before = revs(ready)
    if how == "stop":
        ready.send("成員停用 阿明", user=ADMIN)
    elif how == "drop":
        ready.press(f"cmd=vm_drop&m={nana}&c={ready.member_id('阿明')}&ok=1&tr={ready.tr}", user="Uming")
    else:
        ready.press(f"cmd=vm_void&m={nana}&ok=1&tr={ready.tr}", user="Uming")
    r = row(ready, nana)
    assert (r["caretaker_id"], r["settle_joint"]) == (None, 0)
    assert bumped(before, revs(ready)) == {"阿明", "小王"}
    assert set(unit_names(ready).values()) == {"阿明＋小王"}


def test_new_caretaker_starts_separate(ready):
    nana = with_nana(ready)
    ready.send("成員停用 阿明", user=ADMIN)
    ready.press(f"cmd=vm_take&m={nana}&tr={ready.tr}", user="Uwang")
    assert row(ready, nana)["caretaker_id"] == ready.member_id("小王") and unit_names(ready) == {}


def test_stopped_family_stays_in_unit(ready):
    with_nana(ready)
    ready.send("成員停用 奶奶", user=ADMIN)
    assert unit_names(ready)["奶奶"] == "阿明＋奶奶"


def test_end_trip_clears_groups_and_old_invites(ready):
    from app import deletion
    nana = with_nana(ready)
    together(ready, "阿明", "小王")
    before = revs(ready)
    with ready.db() as conn:
        deletion.end_trip(conn, ready.client.app_state.settings, GROUP, "2027-01-10T00:00:00Z", "2027-03-01")
        conn.commit()
    assert set(state(ready).values()) == {(None, 0)}
    assert all(revs(ready)[n] > before[n] for n in ("阿明", "小王"))        # 上一趟的邀請怎樣都不會剛好對上
    # 加回上次的家人：從各自算開始
    ready.send("我是 阿明", user="Uming")
    ready.press(f"cmd=vm_readd_go&ms={nana}&tr={ready.tr}", user="Uming")
    r = row(ready, nana)
    assert (r["registered"], r["caretaker_id"], r["settle_joint"]) == (1, ready.member_id("阿明"), 0)
    assert unit_names(ready) == {}


# ---- 帳與個人淨額不變 ----

def _books(bot, settings) -> tuple:
    with bot.db() as conn:
        derivs = settle_fx.compute(conn, _gs(conn, settings), GROUP, ledger.settle_expenses(conn, GROUP))[0]
        return ([tuple(r) for r in conn.execute("SELECT * FROM expenses ORDER BY expense_id")],
                [tuple(r) for r in conn.execute("SELECT * FROM expense_shares ORDER BY expense_id, member_id")],
                [(d.currency, d.people) for d in derivs])


def test_toggling_changes_no_entry_and_no_personal_net(ready, settings):
    with_nana(ready, joined=False)
    spec_example(ready)
    add(ready, "TWD", 9999, "Remus", ["Remus", "阿明", "小王", "奶奶"])
    before, moves = _books(ready, settings), transfers(ready, settings)
    yes = invite(ready)
    ready.press(yes, user="Uwang")
    ready.press(f"cmd=joint_on&m={ready.member_id('奶奶')}&tr={ready.tr}", user="Uming")
    assert _books(ready, settings) == before and transfers(ready, settings) != moves
    ready.press(f"cmd=joint_off&m={ready.member_id('奶奶')}&tr={ready.tr}", user="Uming")
    ready.send("分開算", user="Uwang")
    assert _books(ready, settings) == before and transfers(ready, settings) == moves


# ---- 顯示 ----

def test_settlement_shows_unit_flex_on(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    assert transfers(ready, settings) == [("TWD", "阿明＋小王", "阿傑", 90000), ("TWD", "Remus", "阿傑", 30000)]
    ready.send("結算")
    card, v2 = last_messages(ready)
    t = texts(card)
    assert "👉 阿明＋小王 → 阿傑 900.00" in t and "👉 Remus → 阿傑 300.00" in t
    assert {"−1,200.00", "+300.00", "+1,200.00", "−300.00"} <= set(t)       # 每人一列照舊
    m = {n: f"m{ready.member_id(n)}" for n in USERS}
    assert v2["text"].split("\n")[0] == f"{{{m['阿明']}}}＋{{{m['小王']}}} 要轉 TWD 900.00 給 {{{m['阿傑']}}}"
    assert {m["阿明"], m["小王"]} <= set(v2["substitution"])                  # 兩位都 @
    ready.send("結算 明細")
    assert any("阿明＋小王 → 阿傑" in x for m in last_messages(ready) for x in texts(m))


def test_settlement_text_and_details(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    out = ready.send("結算")
    assert "👉 阿明＋小王 → 阿傑 900.00" in out
    assert "阿明＋小王 → 阿傑" in ready.send("結算 明細")
    line = next(x for x in ready.send("明細").splitlines() if "@我 結算" in x)
    assert "阿明＋小王 −900.00" in line and "阿明 " not in line               # 餘額以單位為一項


def test_internal_debt_only_is_settled(ready, settings):
    """只有組內互欠：不出現在轉帳；照列每人淨額＋「已結清」；警告、停用提醒、登記還款都不說還有錢。"""
    add(ready, "TWD", 100000, "阿明", ["小王"])
    together(ready, "阿明", "小王")
    assert transfers(ready, settings) == []
    out = ready.send("結算")
    assert "已結清 🎉" in out and "−1,000.00" in out and "→" not in out
    with ready.db() as conn:
        lines = purge.end_view(conn, settings, group_conf.load(conn, GROUP, settings), 0)[1]
    assert not any("沒結清" in x for x in lines)
    assert page(ready, settings, "Uwang")["status"] == "none"
    assert "−1,000.00" not in ready.send("明細")                              # 餘額那行：單位合計 0 → 沒有東西可寫
    assert "應付" not in ready.send("成員停用 小王", user=ADMIN)


def test_internal_debt_card_flex_on(ready):
    add(ready, "TWD", 100000, "阿明", ["小王"])
    together(ready, "阿明", "小王")
    ready.send("結算")
    msgs = last_messages(ready)
    assert [m["type"] for m in msgs] == ["flex"]                               # 沒有要轉的 → 不 @
    assert "已結清 🎉" in texts(msgs[0]) and "−1,000.00" in texts(msgs[0])


def test_unsettled_warning_and_stop_reminder_use_unit(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    with ready.db() as conn:
        lines = purge.end_view(conn, settings, group_conf.load(conn, GROUP, settings), 0)[1]
    assert any("沒結清" in x for x in lines)
    out = ready.send("成員停用 小王", user=ADMIN)                             # 小王自己 +300，單位要付 900
    assert "阿明＋小王還有 TWD 900.00 應付" in out


def test_stop_caretaker_reminder_after_family_released(ready):
    """停用負責人：先解除家人再算，提醒寫的是停用之後他自己的錢。"""
    with_nana(ready)
    add(ready, "TWD", 50000, "小王", ["阿明"])
    add(ready, "TWD", 20000, "小王", ["奶奶"])
    out = ready.send("成員停用 阿明", user=ADMIN)
    assert "阿明還有 TWD 500.00 應付" in out and "奶奶現在沒有人負責" in out


def test_repay_card_candidates_use_unit(ready, settings):
    """「誰還的錢？」：還有錢要收付的單位，裡面每個人都排前面；只有組內互欠的不算。"""
    from app import intent
    add(ready, "TWD", 100000, "Remus", ["阿明"])
    add(ready, "TWD", 100000, "小王", ["Remus"])                              # Remus 0；阿明 −1000；小王 +1000
    ctx = Ctx(group_id=GROUP, event_id="C1", user_id="Uuser1", text="還了 100", event_at="2027-01-09T00:00:00Z")
    payload = {"payer": None, "payee": None, "amount_minor": 10000, "currency": "TWD", "cur_choices": [],
               "foreign": None, "date": None, "ambiguous": False, "description": None, "said": "x"}

    def order() -> list[str]:
        with ready.db() as conn:
            r = intent.repay_card(conn, settings, ctx, dict(payload))
            conn.rollback()
        return [a["label"] for a in r.quick][:-1]
    assert order() == ["阿明", "小王", "Remus", "阿傑"]
    together(ready, "阿明", "小王")
    assert order() == ["Remus", "阿明", "小王", "阿傑"]                       # 都結清了 → 照名單順序
    with ready.db() as conn:
        joint.leave(conn, GROUP, ready.member_id("小王"))
    together(ready, "阿明", "阿傑")
    assert order() == ["阿明", "小王", "阿傑", "Remus"]


def test_personal_view_uses_unit(ready, settings):
    from app.commands.views import query_view
    spec_example(ready)
    together(ready, "阿明", "小王")

    def view(user, target=None) -> str:
        with ready.db() as conn:
            ctx = Ctx(group_id=GROUP, event_id="x", user_id=user, text="", event_at="2027-01-10T00:00:00Z")
            return query_view(conn, _gs(conn, settings), ctx, "personal",
                              member_id=ready.member_id(target) if target else None).texts[0]
    lines = view("Uwang").splitlines()
    i = lines.index("你和阿明一起算：要付 TWD 900.00")
    assert lines[i + 1:i + 3] == ["各人：阿明 −1,200.00、你 +300.00", "👉 阿明＋小王 要轉 TWD 900.00 給 阿傑"]
    assert "阿明和小王一起算：要付 TWD 900.00" in view("Uuser1", "阿明")
    assert "要付 TWD 300.00" in view("Uuser1").splitlines()                    # 不在組裡：照舊
    assert "👉 阿明＋小王 要轉 TWD 900.00 給 你" in view("Ujie")


def test_mentions_every_active_member_of_unit(ready):
    nana = with_nana(ready)
    together(ready, "阿明", "小王", "阿傑")
    add(ready, "TWD", 90000, "Remus", ["阿明"])
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname='阿傑'")
        conn.commit()
        units, names = joint.units(conn, GROUP), ledger.all_names(conn, GROUP)
        derivs, _ = derive(ledger.settle_expenses(conn, GROUP), units=units)
        msg = settle_fx.transfer_mentions(conn, GROUP, derivs, names, units)
    ids = {n: ready.member_id(n) for n in USERS}
    # 啟用中的真人都 @；停用的、代加入的只算進人數
    assert msg["text"] == f"{{m{ids['阿明']}}}＋{{m{ids['小王']}}}等 4 人 要轉 TWD 900.00 給 {{m{ids['Remus']}}}"
    assert set(msg["substitution"]) == {f"m{ids[n]}" for n in ("阿明", "小王", "Remus")} and nana


def test_mentions_nobody_to_tag_is_plain_text(ready):
    """雙方都沒人能 @（都停用）：送一般文字，不能是沒有 substitution 的 textV2；大括號照原樣。"""
    add(ready, "TWD", 90000, "Remus", ["阿明"])
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0")
        derivs, _ = derive(ledger.settle_expenses(conn, GROUP), units={})
        names = {**ledger.all_names(conn, GROUP), ready.member_id("阿明"): "a{b}"}
        msg = settle_fx.transfer_mentions(conn, GROUP, derivs, names)
        conn.rollback()
    assert msg == {"type": "text", "text": "a{b} 要轉 TWD 900.00 給 Remus"}


def test_mentions_cap_twenty_and_names_with_braces(ready):
    names = {i: f"人{i}" for i in range(1, 30)}
    names[29] = "a{b}"
    with ready.db() as conn:
        conn.execute("DELETE FROM members")
        conn.executemany("INSERT INTO members (member_id, group_id, line_user_id, display_name, registered, active) "
                         "VALUES (?,?,?,'',1,1)", [(i, GROUP, "U" + f"{i:032d}") for i in names])
        m = settle_fx.Mentions(conn, GROUP, names)
        text = m.unit(tuple(names))
        conn.rollback()
    assert len(m.subs) == 20 and text.endswith("等 29 人") and "a{b}" not in text
    assert m.plain(29) == "a{{b}}"


# ---- 登記還款 ----

def test_repay_page_explains_unit(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    (it,) = page(ready, settings, "Uming")["items"]
    assert (it["from"], it["to"], it["amount"], it["say"], it["why"]) == (
        "阿明＋小王", "阿傑", "900.00", "我已經把錢轉給阿傑了", "你和小王一起結算：你 −1,200.00、小王 +300.00")
    assert it["text"].startswith("💸 登記還款：阿明＋小王 → 阿傑 TWD 900.00｜")
    (it2,) = page(ready, settings, "Uwang")["items"]
    assert it2["why"] == "你和阿明一起結算：阿明 −1,200.00、你 +300.00"
    got = {i["from"]: i for i in page(ready, settings, "Ujie")["items"]}
    assert got["阿明＋小王"]["to"] == "你" and got["阿明＋小王"]["why"] == ""        # 收錢的人不用看對方怎麼分


@pytest.mark.parametrize("user,payer", [("Uwang", "小王"), ("Uming", "阿明"), ("Ujie", "阿明"), (ADMIN, "阿明")])
def test_repay_records_sender_or_representative(ready, settings, user, payer):
    """付方單位裡的人登記 → 記他；收錢的人、管理員登記 → 記代表（阿明）。"""
    spec_example(ready)
    together(ready, "阿明", "小王")
    it = next(i for i in page(ready, settings, user)["items"] if i["from"] == "阿明＋小王")
    out = say(ready, it["text"], user)
    assert "✅ 已登記：阿明＋小王 還給 阿傑 TWD 900.00。還有 1 筆沒還" in out
    assert repays(ready) == [(payer, "阿傑", "TWD", 90000)]
    assert transfers(ready, settings) == [("TWD", "Remus", "阿傑", 30000)]


def test_repay_receiving_unit_records_sender(ready, settings):
    add(ready, "TWD", 100000, "阿明", ["Remus"])
    together(ready, "阿明", "小王")
    (it,) = page(ready, settings, "Uwang")["items"]
    assert (it["from"], it["to"], it["say"]) == ("Remus", "阿明＋小王", "我收到這筆錢了")
    say(ready, it["text"], "Uwang")
    assert repays(ready) == [("Remus", "小王", "TWD", 100000)] and transfers(ready, settings) == []


def test_repay_both_unit_members_register_once(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    a, b = (page(ready, settings, u)["items"][0]["text"] for u in ("Uming", "Uwang"))
    assert "✅ 已登記" in say(ready, a, "Uming")
    assert "已經登記過 #3" in say(ready, b, "Uwang") and len(repays(ready)) == 1


def test_repay_family_only_unit(ready, settings):
    """阿明＋奶奶：奶奶欠的錢由阿明登記，記阿明還的。"""
    with_nana(ready)
    add(ready, "TWD", 60000, "小王", ["奶奶"])
    (it,) = page(ready, settings, "Uming")["items"]
    assert it["why"] == "你和奶奶一起結算：你 不用收付、奶奶 −600.00"
    assert "🎉 全部結清了" in say(ready, it["text"], "Uming")
    assert repays(ready) == [("阿明", "小王", "TWD", 60000)]


@pytest.mark.parametrize("change", ["split", "join_payer", "join_payee", "same"])
def test_repay_unit_changed_after_open(ready, settings, change):
    """開頁後有人一起結算或分開算：不知道這筆該記誰 → 過期，重新開頁；一筆都不記。"""
    add(ready, "TWD", 100000, "阿傑", ["阿明"])
    add(ready, "TWD", 10000, "小王", ["Remus"])
    if change == "split":
        together(ready, "阿明", "小王")
    text = next(i["text"] for i in page(ready, settings, "Ujie")["items"] if "阿明" in i["from"])
    if change == "split":
        ready.send("分開算", user="Uwang")
    else:
        together(ready, *{"join_payer": ("阿明", "小王"), "join_payee": ("阿傑", "小王"), "same": ("阿明", "阿傑")}[change])
    for user in ("Ujie", ADMIN):
        assert "已經過期" in say(ready, text, user)
    assert repays(ready) == []


def test_repay_card_shows_unit_and_payer_flex_on(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    say(ready, page(ready, settings, "Uwang")["items"][0]["text"], "Uwang")
    t = texts(last_messages(ready)[0])
    assert "#3 💸 阿明＋小王 → 阿傑" in t and "小王 付" in t and "阿明＋小王 還給 阿傑" in t and "還有 1 筆沒還" in t


@pytest.mark.parametrize("way,seed", [("TWD", 11), ("TWD", 12), ("original", 13), ("original", 14)])
def test_any_order_with_units_settles_twelve(bot, settings, way, seed):
    """12 人、有組（含家人）、任意順序登記完：全部成功、剛好結清、同一個單位只登記一次。"""
    rnd = random.Random(seed)
    people = TWELVE[:10]
    bot.setup_roster(people, confirm=False)
    with bot.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=1")
    set_group(bot, settle_currency=way)
    bot.n = 200
    names = [n for _, n in people]
    kids = [bot.add_virtual("奶奶", names[0]), bot.add_virtual("小寶", names[5])]
    with bot.db() as conn:
        for k in kids:
            joint.set_cared(conn, row(bot, k), True)
        conn.commit()
    together(bot, names[0], names[1])
    together(bot, names[2], names[3], names[4])
    everyone = [*names, "奶奶", "小寶"]
    for _ in range(20):
        cur = rnd.choice(["TWD", "JPY"])
        add(bot, cur, rnd.randrange(10, 3000) * 100, rnd.choice(everyone), rnd.sample(everyone, rnd.randrange(1, 9)))
    set_pair(bot, "JPY", "TWD", "2077", "10000")
    want = transfers(bot, settings)
    todo = {}
    for u, n in people:
        for i in page(bot, settings, u).get("items", []):
            if i["say"].startswith("我已經把錢轉給"):
                todo.setdefault(i["text"], []).append(u)                      # 單位裡每個人都看得到同一筆
    assert len(todo) == len(want) >= 5
    jobs = [(t, rnd.choice(us)) for t, us in todo.items()]
    rnd.shuffle(jobs)
    outs = [say(bot, t, u) for t, u in jobs]
    assert all("✅ 已登記" in o for o in outs) and "🎉 全部結清了" in outs[-1]
    assert len(repays(bot)) == len(jobs) and transfers(bot, settings) == []


# ---- 網頁帳本、報告 ----

def _snap(bot, settings) -> dict:
    with bot.db() as conn:
        return json.loads(json.dumps(ledger_web.build(conn, _gs(conn, settings), GROUP, bot.member_id("Remus"))))


def test_web_and_report_transfers_use_unit(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    snap = _snap(ready, settings)
    assert snap["units"] == [{"ids": [ready.member_id("阿明"), ready.member_id("小王")], "names": ["阿明", "小王"],
                              "name": "阿明＋小王"}]
    (d,) = snap["settlements"]
    who = report.party(snap, lambda m: "?" if m is None else f"#{m}")
    assert [(who(t["from"]), t["amount"]) for t in d["transfers"]] == [("阿明＋小王", 90000),
                                                                       (f"#{ready.member_id('Remus')}", 30000)]
    assert sorted(p["net"] for p in d["people"]) == [-120000, -30000, 30000, 120000]


def test_report_files_show_unit_name(ready, settings):
    spec_example(ready)
    together(ready, "阿明", "小王")
    d = report.collect(ready.client.app_state.db, settings, GROUP, ready.tr)
    html = report.render_html(d).decode()
    assert "👉 阿明＋小王 → 阿傑" in html
    assert ["阿明＋小王", "TWD", 90000, "阿傑"] == [getattr(x, "minor", x) for x in next(
        r for r in report.xlsx_rows(d)[1] if r and r[0] == "阿明＋小王")]


@NODE
def test_web_and_report_list_unit_total(ready, settings):
    """設計稿：每人一列之後、轉帳之前一行合計；分開算就沒有這段。Excel 同一句。"""
    from .test_report import settle_part, web_text
    spec_example(ready)

    def texts():
        d = report.collect(ready.client.app_state.db, settings, GROUP, ready.tr)
        cells = [str(r[0]) for r in report.xlsx_rows(d)[1] if r]
        return web_text(_snap(ready, settings))[0], settle_part(d), cells
    assert not any("一起結算" in t for t in (*texts()[:2], *texts()[2]))
    together(ready, "阿明", "小王")
    web, ours, cells = texts()
    want = "一起結算阿明−1,200.00、小王+300.00→合計−900.00👉"
    assert web.count(want) == ours.count(want) == 1
    at = cells.index("一起結算：阿明 −1,200.00、小王 +300.00 → 合計 −900.00")
    assert cells[at + 1] == "轉帳：付款的人" and cells[at - 1] in ("Remus", "阿明", "小王", "阿傑")


def test_unit_keeps_name_of_inactive_member_without_expenses(ready, settings):
    """離開群組又沒有帳的人不在快照名單裡，但還在單位裡：照樣寫得出名字。"""
    add(ready, "TWD", 120000, "阿傑", ["阿明"])
    together(ready, "阿明", "小王")
    gone = ready.member_id("小王")
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE member_id=?", (gone,))
    snap = _snap(ready, settings)
    assert gone not in [m["id"] for m in snap["members"]]
    assert report.unit_lines(snap, snap["settlements"][0]) == ["阿明 −1,200.00、小王 不用收付 → 合計 −1,200.00"]


@NODE
def test_web_overview_writes_unit_name(ready, settings):
    from .test_report import web_text
    spec_example(ready)
    together(ready, "阿明", "小王")
    overview, _ = web_text(_snap(ready, settings))
    assert "👉阿明＋小王→阿傑TWD900.00" in overview and "👉Remus→阿傑TWD300.00" in overview


def test_two_ways_same_unit_different_representative():
    """每個幣別的代表可能是單位裡不同的人：還是同一對、同方向 → 說明框照樣寫金額（網頁與報告同一套）。"""
    d = lambda cur, a, v: {"currency": cur, "transfers": [{"from": a, "to": 3, "amount": v}]}       # noqa: E731
    snap = {"settle_currency": "original", "units": [{"ids": [1, 2], "name": "阿明＋小美"}],
            "settlements": [d("JPY", 1, 100), d("TWD", 2, 200)],
            "merged": {"settlements": [d("TWD", 1, 220)]}}
    assert report.two_ways(snap)["b"] != ""
    assert report.two_ways({**snap, "units": []}) == {"a": [], "b": ""}


@NODE
def test_ledger_js_party_matches_report():
    snap = {"units": [{"ids": [1, 2], "name": "阿明＋小美"}]}
    code = (f"const m=require({json.dumps(str(STATIC / 'ledger.js'))});"
            f"console.log(JSON.stringify([1,2,3].map((i)=>m.party({json.dumps(snap)},i,(x)=>'#'+x))"
            f".concat(m.party({{}},1,(x)=>'#'+x))))")
    got = json.loads(subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout)
    assert got == [*(report.party(snap, lambda x: f"#{x}")(i) for i in (1, 2, 3)), "#1"] == \
        ["阿明＋小美", "阿明＋小美", "#3", "#1"]


@NODE
def test_two_ways_js_same_unit():
    d = lambda cur, a, v: {"currency": cur, "transfers": [{"from": a, "to": 3, "amount": v}]}       # noqa: E731
    snap = {"settle_currency": "original", "units": [{"ids": [1, 2], "name": "x"}], "settlements": [d("TWD", 1, 100)],
            "merged": {"settlements": [d("TWD", 2, 100)]}}
    code = (f"const m=require({json.dumps(str(STATIC / 'ledger.js'))});"
            f"console.log(JSON.stringify(m.twoWays({json.dumps(snap)})))")
    got = json.loads(subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout)
    assert got == report.two_ways(snap) and got["b"]


@NODE
def test_repay_page_renders_why():
    """「你和小美一起結算：…」那行真的出現在那一筆轉帳單裡；沒有的不留空行。"""
    from .test_liff_repay import PAGE_DOM
    probe = PAGE_DOM.replace("console.log(JSON.stringify(out));",
                             "const w = []; const walk = (n) => { if (n.className === 'why') w.push(n.textContent); "
                             "(n.kids || []).forEach(walk); }; walk(get('slips')); console.log(JSON.stringify(w));")
    assert probe != PAGE_DOM
    base = {"from": "a", "to": "b", "currency": "TWD", "amount": "1", "say": "s", "text": "T"}
    data = {"status": "list", "hint": "h", "items": [{**base, "why": "你和小美一起結算"}, {**base, "why": ""}]}
    out = subprocess.run(["node", "-e", probe, str(STATIC / "repay.js"), json.dumps(data), "{}"],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == ["你和小美一起結算"]


# ---- 卡片樣張：12 人、長單位名稱不退回純文字 ----

@pytest.mark.parametrize("name", list(card_samples.joint_cases()))
def test_joint_samples_fit(name):
    msg = card_samples.joint_cases()[name]
    assert msg is not None, name
    _fits(msg)


def test_compact_detail_card_uses_unit_name():
    """人多的群組：結算明細小卡的轉帳也寫單位名稱，不只寫代表。"""
    derivs, pending = derive([card_samples.exp(1, 400000, 1, [1, 2, 3, 4])], units={2: Unit((2, 3)), 3: Unit((2, 3))})
    msg = flex.detail_message(derivs, pending, card_samples.NAMES, {}, ledger_url="https://x", group_size=12,
                              who={**card_samples.NAMES, 2: "甲＋乙", 3: "甲＋乙"})
    assert any("甲＋乙" in t for t in texts(msg))


def test_long_unit_names_keep_repay_button_and_names():
    msg = card_samples.joint_cases()["settle_joint"]
    t = "".join(texts(msg))
    assert "Christopher＋Christina Wong＋超級長的暱稱二十個字以內的人" in t and "Alexandra＋Maximilian等 5 人" in t
    assert "匯款帳號・登記還款" in t
