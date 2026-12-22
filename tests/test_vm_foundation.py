"""VM-01 代加入成員（虛擬成員）資料地基：schema v22、kind、合成 userId、作廢列、只認真人（virtual-members §5.2）。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from app import deletion, group_conf, learn, ledger, ledger_web, liff, setup, virtual
from app.commands.settle_fx import _USER_ID, transfer_mentions
from app.db import MIGRATIONS, Database, connect, migrate
from app.entries import Roster
from app.text_parser import norm_name
from tests.conftest import ADMIN, GROUP, intent, post_events

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import regress_real as rr  # noqa: E402

FOUR = ["Remus", "阿明", "小王", "阿傑"]


def uid_of(bot, member_id: int) -> str:
    return bot.rows("SELECT line_user_id FROM members WHERE member_id=?", (member_id,))[0][0]


def member(bot, member_id: int):
    return bot.rows("SELECT * FROM members WHERE member_id=?", (member_id,))[0]


def gs(bot, settings):
    with bot.db() as conn:
        return group_conf.apply(settings, group_conf.load(conn, GROUP, settings))


# ---- migration v22 ----

def _v21_db(path: Path) -> Path:
    """v21 的資料庫：兩個群組；Ga 有已登記、停用、未登記的真人各一位。"""
    conn = connect(path)
    for step in MIGRATIONS[:21]:
        if callable(step):
            step(conn)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
    conn.execute("PRAGMA user_version = 21")
    conn.execute("INSERT INTO groups (group_id, created_at, trip_ref) VALUES ('Ga','t','aaaaaa'), ('Gb','t','bbbbbb')")
    conn.execute(
        "INSERT INTO members (member_id, group_id, line_user_id, display_name, nickname, nickname_norm, aliases, "
        "registered, active) VALUES "
        "(1, 'Ga', 'Ua1', 'A1', '阿明', '阿明', '[\"明\"]', 1, 1), "
        "(2, 'Ga', 'Ua2', 'A2', '小王', '小王', '[]', 1, 0), "
        "(3, 'Ga', 'Ua3', 'A3', NULL, NULL, '[]', 0, 0), "
        "(4, 'Gb', 'Ub1', 'B1', '阿傑', '阿傑', '[]', 1, 1)")
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
    return path


def test_v21_to_v22_existing_members_are_real_people(tmp_path):
    path = _v21_db(tmp_path / "ledger.db")
    with connect(path) as c:
        before = [tuple(r) for r in c.execute("SELECT * FROM members ORDER BY member_id")]
    assert migrate(path) == 23 == len(MIGRATIONS)
    with connect(path) as c:
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        rows = c.execute("SELECT * FROM members ORDER BY member_id").fetchall()
        assert [tuple(r)[:len(before[0])] for r in rows] == before          # 原本的欄位逐列不動
        assert len(rows) == 4
        for r in rows:                                                      # 已登記、停用、未登記的真人都一樣
            assert (r["kind"], r["in_default"], r["caretaker_id"], r["settle_joint"], r["claim_info"]) == \
                ("line", 1, None, 0, None)
            assert (r["settle_group"], r["settle_rev"]) == (None, 0)        # v23：沒有人一起結算
    assert migrate(path) == 23                                              # 重跑不動


def test_v22_column_definitions(tmp_path):
    path = tmp_path / "fresh.db"
    assert migrate(path) == 23
    with connect(path) as c:
        cols = {r["name"]: (r["type"], r["notnull"], r["dflt_value"]) for r in c.execute("PRAGMA table_info(members)")}
        assert cols["kind"] == ("TEXT", 1, "'line'")
        assert cols["in_default"] == ("INTEGER", 1, "1")
        assert cols["caretaker_id"] == ("INTEGER", 0, None)
        assert cols["settle_joint"] == ("INTEGER", 1, "0")
        assert cols["claim_info"] == ("TEXT", 0, None)
        assert cols["settle_group"] == ("INTEGER", 0, None)                 # v23
        assert cols["settle_rev"] == ("INTEGER", 1, "0")
        fks = {(r["from"], r["table"], r["to"]) for r in c.execute("PRAGMA foreign_key_list(members)")}
        assert ("caretaker_id", "members", "member_id") in fks


def test_v22_check_constraints(tmp_path):
    path = _v21_db(tmp_path / "ledger.db")
    migrate(path)
    with connect(path) as c:
        for col, bad in (("kind", "'robot'"), ("kind", "NULL"), ("in_default", "2"), ("in_default", "NULL"),
                         ("settle_joint", "2"), ("settle_joint", "-1"), ("settle_joint", "NULL")):
            with pytest.raises(sqlite3.IntegrityError):
                c.execute(f"UPDATE members SET {col}={bad} WHERE member_id=1")
        with pytest.raises(sqlite3.IntegrityError):                         # 外鍵：負責人的編號要存在
            c.execute("UPDATE members SET caretaker_id=999 WHERE member_id=1")
        for kind in ("line", "virtual", "void"):
            c.execute("UPDATE members SET kind=? WHERE member_id=3", (kind,))


def _family(conn, group_id: str, caretaker_id: int, names: list[str]) -> list[int]:
    return [virtual.insert(conn, group_id, n, caretaker_id=caretaker_id) for n in names]


def test_delete_one_group_with_self_references(tmp_path, settings):
    """兩個群組各有自我參照（caretaker_id → 同一張表）：整群刪除刪得掉、另一群不受影響、外鍵乾淨。"""
    path = _v21_db(settings.db_path.parent.mkdir(parents=True, exist_ok=True) or settings.db_path)
    migrate(path)
    d = Database(path)
    with d.write() as c:
        ga = _family(c, "Ga", 1, ["奶奶", "小宇", "小安"])                  # 同群組多位指向同一位負責人
        gb = _family(c, "Gb", 4, ["外婆"])
        assert c.execute("SELECT COUNT(*) FROM members WHERE caretaker_id=1").fetchone()[0] == 3
        c.execute("UPDATE members SET caretaker_id=? WHERE member_id=?", (ga[1], ga[2]))   # 異常：鏈狀參照也要刪得掉
    with d.read() as c:
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(sqlite3.IntegrityError):                         # 外鍵真的有在擋：只刪負責人那一列不行
            c.execute("DELETE FROM members WHERE member_id=1")
    out = deletion.delete_group(settings, d, "Ga", "test")
    assert out is not None
    with d.read() as c:
        assert c.execute("SELECT COUNT(*) FROM members WHERE group_id='Ga'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM groups WHERE group_id='Ga'").fetchone()[0] == 0
        rows = c.execute("SELECT member_id, kind, caretaker_id FROM members ORDER BY member_id").fetchall()
        assert [tuple(r) for r in rows] == [(4, "line", None), (gb[0], "virtual", 4)]
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []


# ---- 合成 userId ----

def test_synthetic_ids_never_look_like_line_user_ids(bot):
    bot.setup_roster()
    with bot.db() as conn:
        ids = [virtual.new_user_id(conn, GROUP, k) for k in (virtual.VIRTUAL, virtual.VOID) for _ in range(50)]
    assert all(re.fullmatch(r"(virtual|void):[0-9a-f]{16}", i) for i in ids) and len(set(ids)) == 100
    assert not any(_USER_ID.fullmatch(i) for i in ids)
    assert _USER_ID.fullmatch("U" + "0123456789abcdef" * 2)                 # 真的 userId 才符合


def test_synthetic_id_regenerated_on_collision(bot, monkeypatch):
    bot.setup_roster()
    tokens = iter(["same", "same", "same", "other"])
    monkeypatch.setattr(virtual, "_token", lambda: next(tokens))
    a = bot.add_virtual("奶奶")
    b = bot.add_virtual("外婆")                                             # 第一、二次產的值都撞號 → 重產
    assert (uid_of(bot, a), uid_of(bot, b)) == ("virtual:same", "virtual:other")
    assert next(tokens, None) is None
    # 別的群組用同一個值不算撞號（UNIQUE 是 group_id＋line_user_id）
    monkeypatch.setattr(virtual, "_token", lambda: "same")
    with bot.db() as conn:
        assert virtual.new_user_id(conn, "Cother", virtual.VIRTUAL) == "virtual:same"


# ---- 建立一列 ----

def test_insert_row_shape(bot):
    bot.setup_roster()
    mid = bot.add_virtual("Ａmy", caretaker="阿明", in_default=False)
    r = member(bot, mid)
    assert (r["kind"], r["display_name"], r["nickname"], r["registered"], r["active"]) == ("virtual", "", "Ａmy", 1, 1)
    assert r["nickname_norm"] == norm_name("Ａmy") == "amy"                 # 跟「我是」同一套比對規則
    assert (r["in_default"], r["caretaker_id"], r["settle_joint"], r["claim_info"]) == \
        (0, bot.member_id("阿明"), 0, None)
    assert r["line_user_id"].startswith("virtual:") and r["aliases"] == "[]"
    assert "已被使用" in bot.send("我是 amy", user="Unew")                  # 名字佔著：真人撞名照現有處理
    r2 = member(bot, bot.add_virtual("外婆", active=False))
    assert (r2["in_default"], r2["caretaker_id"], r2["active"], r2["registered"]) == (1, None, 0, 1)
    with pytest.raises(sqlite3.IntegrityError):                             # 低階函式不驗撞名：撞 UNIQUE
        bot.add_virtual("AMY")


def test_kind_helpers(bot):
    bot.setup_roster()
    v = bot.add_virtual("奶奶")
    x = bot.add_virtual("外婆")
    bot.void_member(x)
    real = member(bot, bot.member_id("阿明"))
    assert (virtual.is_line(real), virtual.is_virtual(real), virtual.is_void(real)) == (True, False, False)
    assert (virtual.is_line(member(bot, v)), virtual.is_virtual(member(bot, v))) == (False, True)
    assert (virtual.is_line(member(bot, x)), virtual.is_void(member(bot, x))) == (False, True)
    # 只看 kind，不看 userId 長相
    odd = bot.raw_member(line_user_id="Uabcdef", kind="virtual", nickname="怪", nickname_norm="怪", registered=1,
                         active=1)
    assert not virtual.is_line(member(bot, odd))


# ---- 作廢 ----

def test_void_row(bot):
    bot.setup_roster()
    mid = bot.add_virtual("奶奶", caretaker="阿明")
    with bot.db() as conn:
        conn.execute("UPDATE members SET aliases=?, settle_joint=1, claim_info='{\"x\": 1}' WHERE member_id=?",
                     (json.dumps(["阿嬤"], ensure_ascii=False), mid))
        conn.commit()
    old_uid = uid_of(bot, mid)
    bot.void_member(mid)
    r = member(bot, mid)
    assert (r["kind"], r["registered"], r["active"], r["nickname_norm"]) == ("void", 0, 0, None)
    assert (r["caretaker_id"], r["settle_joint"], r["claim_info"]) == (None, 0, None)
    assert r["line_user_id"].startswith("void:") and r["line_user_id"] != old_uid
    assert (r["nickname"], json.loads(r["aliases"])) == ("奶奶", ["阿嬤"])   # 文字留著
    # 名字讓出：別人可以再用；作廢列還在，所以編號不會被重用
    again = bot.add_virtual("奶奶")
    assert again > mid
    assert "已登記：阿嬤" in bot.send("我是 阿嬤", user="Unew")
    with bot.db() as conn:
        names = ledger.all_names(conn, GROUP)
        assert names[mid] == "奶奶" and names[again] == "奶奶"              # 用編號還查得到舊名字
        roster = Roster(conn, GROUP)
    assert roster.by_id[mid]["kind"] == "void" and roster.label(mid) == "奶奶"
    assert mid not in [r["member_id"] for r in roster.registered + roster.active]
    assert roster.by_name["奶奶"]["member_id"] == again
    assert roster.by_name["阿嬤"]["line_user_id"] == "Unew"                 # 作廢列的別名不參與比對
    assert r["line_user_id"] not in roster.by_user


def test_void_two_rows_of_same_name(bot):
    """同名的作廢列可以有很多筆（nickname_norm 都是 NULL、userId 各自重產）。"""
    bot.setup_roster()
    ids = []
    for _ in range(3):
        ids.append(bot.add_virtual("奶奶"))
        bot.void_member(ids[-1])
    assert len({uid_of(bot, i) for i in ids}) == 3 and ids == sorted(ids)


def test_void_rows_not_listed_anywhere(bot, fake_extractor):
    bot.setup_roster()
    gone = bot.add_virtual("外婆")
    bot.void_member(gone)
    out = bot.send("成員")
    assert "外婆" not in out
    with bot.db() as conn:
        assert gone not in ledger.active_ids(conn, GROUP)
        assert gone not in [r["member_id"] for r in ledger.active_roster(conn, GROUP)]
    fake_extractor.text_results = [intent("chat")]
    bot.send("隨便聊聊今天的天氣如何")
    sent = repr(fake_extractor.text_calls[-1]["members"])                   # 給模型的名單
    assert "阿明" in sent and "外婆" not in sent
    assert "名單上沒有「外婆」" in bot.send("晚餐 100 外婆付")              # 名字比對不到（VM-08：新增卡）


def test_unregistered_footer_only_lists_real_people(bot):
    bot.setup_roster()
    assert "未登記：（未知）（請按" in bot.send("成員")                      # 管理員 Uadmin 說過話但沒加入
    bot.raw_member(kind="virtual", nickname="外婆", registered=0, active=0)   # 上一趟的人，這趟還沒加回
    bot.void_member(bot.add_virtual("小宇"))
    out = bot.send("成員")
    assert "未登記：（未知）（請按" in out                                   # 還是只有那位真人；其他兩列不會自己按加入


# ---- 有效的負責人（鐵則 3）----

def test_valid_caretaker(bot):
    bot.setup_roster()
    ming, wang = bot.member_id("阿明"), bot.member_id("小王")
    v = bot.add_virtual("奶奶", caretaker="阿明")
    gone = bot.add_virtual("外婆")
    bot.void_member(gone)
    bot.send("成員停用 小王", user=ADMIN)
    unreg = bot.raw_member(line_user_id="Ulurker", active=1)                # 沒登記的真人（active 單獨不算數）
    with bot.db() as conn:
        group_conf.ensure_group(conn, "Cother", "t")
        conn.commit()
    other = bot.raw_member(group="Cother", line_user_id="Uother", nickname="外人", nickname_norm="外人",
                           registered=1, active=1)
    with bot.db() as conn:
        ok = lambda m, g=GROUP: virtual.valid_caretaker(conn, g, m)         # noqa: E731
        assert ok(ming)
        assert not ok(wang)                                                 # 停用
        assert not ok(unreg)                                                # 未登記
        assert not ok(v)                                                    # 代加入的人
        assert not ok(gone)                                                 # 作廢列
        assert not ok(other) and ok(other, "Cother")                        # 別的群組
        assert not ok(None) and not ok(99999)
    # 異常資料（外鍵只保證編號存在）：負責人指到別的群組、代加入的人、作廢列 —— 判斷函式都說無效
    for bad in (other, v, gone):
        odd = bot.raw_member(kind="virtual", caretaker_id=bad, registered=1, active=1)
        with bot.db() as conn:
            assert not virtual.valid_caretaker(conn, GROUP, member(bot, odd)["caretaker_id"])


# ---- 只認真人（鐵則 5）----

def test_by_user_lookups_ignore_virtual_and_void(bot):
    bot.setup_roster()
    v = bot.add_virtual("奶奶", caretaker="阿明")
    x = bot.add_virtual("外婆")
    bot.void_member(x)
    with bot.db() as conn:
        roster = Roster(conn, GROUP)
        assert sorted(roster.by_user) == sorted(["Uuser1", "Uming", "Uwang", "Ujie", ADMIN])
        assert v in roster.by_id and x in roster.by_id
        for uid in (uid_of(bot, v), uid_of(bot, x)):
            assert ledger.member_by_user(conn, GROUP, uid) is None
            assert ledger_web.viewer(conn, GROUP, uid) is None
        assert ledger.member_by_user(conn, GROUP, "Uming")["nickname"] == "阿明"
        assert [r["nickname"] for r in roster.active] == [*FOUR, "奶奶"]    # 名單照舊含代加入的人
        assert roster.by_name["奶奶"]["member_id"] == v


def test_by_user_ignores_real_looking_id_on_virtual_row(bot):
    """kind 才是判斷來源：就算代加入的列 userId 長得像真的，也不能用它認人。"""
    bot.setup_roster()
    odd = bot.raw_member(line_user_id="Ufake", kind="virtual", nickname="怪", nickname_norm="怪", registered=1,
                         active=1)
    with bot.db() as conn:
        assert "Ufake" not in Roster(conn, GROUP).by_user
        assert ledger.member_by_user(conn, GROUP, "Ufake") is None
        assert ledger.mark_members_left(conn, GROUP, ["Ufake"]) == 0
    assert liff.form_data(bot.client.app_state.db, gs(bot, bot.client.app_state.settings), GROUP, "Ufake") is None
    assert member(bot, odd)["active"] == 1


def test_coadmin_only_real_people(bot, settings):
    bot.setup_roster()
    v = bot.add_virtual("奶奶", caretaker="阿明")
    with bot.db() as conn:
        conf = group_conf.load(conn, GROUP, settings)
        listed = setup._coadmin_members(conn, gs(bot, settings), conf)
    assert [name for _, name, _ in listed] == FOUR                          # 可指派的名單沒有代加入的人

    def tap(data: str) -> str:
        bot.n += 1
        post_events(bot.client, [{"type": "postback", "mode": "active", "timestamp": 1_700_000_000_000,
                                  "webhookEventId": f"P{bot.n}", "replyToken": f"rt-P{bot.n}",
                                  "source": {"type": "group", "groupId": GROUP, "userId": ADMIN},
                                  "postback": {"data": data}}])
        bot.drain()
        return bot.line.texts()[-1]
    assert "找不到這位成員" in tap(f"cmd=setup&step=coadmin_toggle&m={v}")
    co = lambda: json.loads(bot.rows("SELECT co_admin_user_ids FROM group_settings WHERE group_id=?",   # noqa: E731
                                     (GROUP,))[0][0])
    assert co() == []
    assert "阿明 設為共同管理員" in tap(f"cmd=setup&step=coadmin_toggle&m={bot.member_id('阿明')}")
    assert co() == ["Uming"]


def test_setup_summary_never_names_virtual_as_coadmin(bot, settings):
    bot.setup_roster()
    v = bot.add_virtual("奶奶")
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET co_admin_user_ids=? WHERE group_id=?",
                     (json.dumps(["Uming", uid_of(bot, v)]), GROUP))        # 異常資料：合成值混進共同管理員
        conn.commit()
        view = setup.view_of(conn, group_conf.load(conn, GROUP, settings))
    assert view["co_admins"] == sorted(["阿明", "（已離開）"])


def test_form_identity_only_real_people(bot, settings):
    bot.setup_roster()
    v = bot.add_virtual("奶奶", caretaker="阿明")
    d, s = bot.client.app_state.db, gs(bot, settings)
    assert liff.form_data(d, s, GROUP, uid_of(bot, v)) is None              # 「我是誰」對不到代加入的人
    data = liff.form_data(d, s, GROUP, "Uming")
    assert data["me"] == bot.member_id("阿明")
    assert [m["name"] for m in data["members"]] == [*FOUR, "奶奶"]          # 付款人／分攤者選單照舊列出
    assert "virtual:" not in json.dumps(data)


def test_ledger_web_actor_only_real_people(bot, settings):
    bot.setup_roster()
    v = bot.add_virtual("奶奶", caretaker="阿明")
    bot.send("晚餐 100 阿明付 Remus、阿明分", user="Uming")
    with bot.db() as conn:
        assert conn.execute("UPDATE audit_log SET by_user=? WHERE expense_id IS NOT NULL",
                            (uid_of(bot, v),)).rowcount >= 1                # 異常資料：操作者寫成合成值
        conn.commit()
        snap = ledger_web.build(conn, gs(bot, settings), GROUP, bot.member_id("Remus"))
    texts = [h["text"] for e in snap["expenses"] for h in e["history"]]
    assert texts and all("奶奶" not in t for t in texts) and any("某人" in t for t in texts)
    assert "virtual:" not in json.dumps(snap, ensure_ascii=False)
    assert "奶奶" in [m["name"] for m in snap["members"]]                   # 成員清單照舊有她


def test_member_left_only_real_people(bot):
    bot.setup_roster()
    v = bot.add_virtual("奶奶")
    with bot.db() as conn:
        before = conn.execute("SELECT roster_ready, ledger_version FROM groups WHERE group_id=?", (GROUP,)).fetchone()
        assert ledger.mark_members_left(conn, GROUP, [uid_of(bot, v)]) == 0
        after = conn.execute("SELECT roster_ready, ledger_version FROM groups WHERE group_id=?", (GROUP,)).fetchone()
        assert tuple(before) == tuple(after) and before["roster_ready"] == 1
        assert ledger.mark_members_left(conn, GROUP, ["Uming"]) == 1
        conn.commit()
    assert member(bot, v)["active"] == 1 and member(bot, bot.member_id("阿明"))["active"] == 0


def test_transfer_mentions_never_mentions_virtual(bot):
    bot.setup_roster()
    v = bot.add_virtual("奶奶", caretaker="阿明")
    ming = bot.member_id("阿明")

    class D:
        currency = "MYR"
        transfers = [(v, ming, 100), (ming, v, 200)]
    with bot.db() as conn:
        m = transfer_mentions(conn, GROUP, [D()], dict(ledger.all_names(conn, GROUP)))
    # VM-05：代加入的人寫「奶奶（@負責人 負責）」——這個人的錢找負責人
    assert m["text"].splitlines()[:2] == [f"奶奶（{{m{ming}}} 負責） 要轉 MYR 1.00 給 {{m{ming}}}",
                                          f"{{m{ming}}} 要轉 MYR 2.00 給 奶奶（{{m{ming}}} 負責）"]
    assert list(m["substitution"]) == [f"m{ming}"]
    assert "virtual:" not in json.dumps(m, ensure_ascii=False)


# ---- 學到的說法（鐵則 6）----

def test_learn_member_names(bot):
    bot.setup_roster()
    v = bot.add_virtual("奶奶")
    gone = bot.add_virtual("外婆")
    bot.void_member(gone)
    away = bot.raw_member(kind="virtual", nickname="小宇", aliases='["宇"]', registered=0, active=0)   # 還沒加回這一趟
    lurker = bot.raw_member(line_user_id="Ulurker", nickname="舊人", registered=0, active=0)           # 未加入的真人：照舊
    with bot.db() as conn:
        names = learn.member_names(conn, GROUP)
    ids = {m for m, _ in names}
    assert v in ids and lurker in ids and gone not in ids and away not in ids
    assert (v, "奶奶") in names and not {"外婆", "小宇", "宇"} & {n for _, n in names}


# ---- 真模型回歸：seed 能造出「由真人代加入」的成員 ----

def test_regress_seed_cared_member():
    async def go():
        with tempfile.TemporaryDirectory() as tmp:
            env = rr.Env(Path(tmp), rr.Config(offline=True), None)
            try:
                await env.seed({"cared": [{"name": "奶奶", "by": "帥哥馬克"}, {"name": "小宇", "by": "Remus",
                                                                              "in_all": False}]})
                with env.db.read() as conn:
                    rows = conn.execute("SELECT nickname, kind, registered, active, in_default, caretaker_id "
                                        "FROM members ORDER BY member_id").fetchall()
                    ready = conn.execute("SELECT roster_ready FROM groups WHERE group_id=?", (rr.GROUP,)).fetchone()[0]
                assert [tuple(r) for r in rows] == [("Remus", "line", 1, 1, 1, None), ("帥哥馬克", "line", 1, 1, 1, None),
                                                    ("奶奶", "virtual", 1, 1, 1, 2), ("小宇", "virtual", 1, 1, 0, 1)]
                assert ready == 1
            finally:
                await env.aclose()
    asyncio.run(go())


def test_regress_validate_cared():
    def case(cared, **seed):
        payer = cared[0]["name"] if isinstance(cared, list) and isinstance(cared[0].get("name"), str) else "Remus"
        return {"id": "vm-x", "text": "某人付 2000", "sender": "Remus", "seed": {"cared": cared, **seed},
                "expect": {"kind": "expense", "payer": payer}}
    one = lambda name, by="Remus", **kw: [{"name": name, "by": by, **kw}]       # noqa: E731
    ok = case(one("奶奶"))
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "seed": {}})                                 # 沒造出來 → 付款人不認得
    assert rr.validate_case({**ok, "sender": "奶奶"})                           # 發話者只能是真人
    assert rr.validate_case(case(one("阿明"))) == []                            # 這一題沒登記阿明 → 名字可以用
    assert rr.validate_case(case(one("R"), no_alias=["Remus"])) == []           # Remus 這題沒設別名 R
    assert rr.validate_case(case(one("奶奶", in_all=False))) == []
    for cared in (one("奶奶", by="阿明"),                                       # 負責人不在這題的 roster
                  one("奶奶", by=["Remus"]), one("奶奶", by=None),              # 負責人型別不對
                  one("Remus"), one("R"), one("remus"),                         # 撞真人的名字／別名（大小寫不同也算）
                  one(["奶奶"]), one(""),                                       # 型別不對、空的
                  one("我"), one("奶 奶"), one("＠奶奶"), one("奶奶付"),        # 正式功能建不出來的名字
                  one("奶奶") + one("奶奶", in_all=False),                      # 同一批重複
                  one("奶奶", in_all="no"), [{"name": "奶奶", "by": "Remus", "x": 1}], "奶奶"):
        assert rr.validate_case(case(cared)), cared
    assert rr.validate_case(case(one("奶奶"), unregistered=["Remus"]))          # 負責人這題沒登記


# ---- Codex 第 1 輪：低階函式自己擋無效的負責人；旗標異常的作廢列也不進名單 ----

def test_insert_rejects_invalid_caretaker(bot):
    bot.setup_roster()
    v = bot.add_virtual("奶奶", caretaker="阿明")
    gone = bot.add_virtual("外婆")
    bot.void_member(gone)
    bot.send("成員停用 小王", user=ADMIN)
    with bot.db() as conn:
        group_conf.ensure_group(conn, "Cother", "t")
        conn.commit()
    other = bot.raw_member(group="Cother", line_user_id="Uother", nickname="外人", nickname_norm="外人",
                           registered=1, active=1)
    with bot.db() as conn:
        for bad in (other, v, gone, bot.member_id("小王"), 99999):          # 別群組、代加入、作廢、停用、不存在
            with pytest.raises(ValueError):
                virtual.insert(conn, GROUP, f"新人{bad}", caretaker_id=bad)
        assert conn.execute("SELECT COUNT(*) FROM members WHERE nickname LIKE '新人%'").fetchone()[0] == 0


def test_void_row_with_bad_flags_stays_out_of_rosters(bot):
    """異常資料：作廢列的 registered／active 還是 1 —— 名單一樣不能有它（不靠旗標，看 kind）。"""
    bot.setup_roster()
    odd = bot.raw_member(kind="void", nickname="鬼", registered=1, active=1)
    with bot.db() as conn:
        roster = Roster(conn, GROUP)
        assert odd not in [r["member_id"] for r in roster.registered + roster.active]
        assert odd not in ledger.active_ids(conn, GROUP)
        assert odd not in [r["member_id"] for r in ledger.active_roster(conn, GROUP)]
        assert odd in roster.by_id and odd in ledger.all_names(conn, GROUP)


def test_ledger_web_members_skip_void_row_with_bad_flags(bot, settings):
    bot.setup_roster()
    odd = bot.raw_member(kind="void", nickname="鬼", registered=1, active=1)
    old = bot.add_virtual("外婆")
    bot.send("晚餐 100 外婆付 Remus、外婆分")
    bot.void_member(old)                                                    # 有舊帳的作廢列：留在清單、標成非啟用
    with bot.db() as conn:
        snap = ledger_web.build(conn, gs(bot, settings), GROUP, bot.member_id("Remus"))
    by_id = {m["id"]: m for m in snap["members"]}
    assert odd not in by_id
    assert by_id[old]["name"] == "外婆" and by_id[old]["active"] is False
