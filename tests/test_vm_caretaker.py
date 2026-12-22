"""VM-05 負責人與成員卡（virtual-members §5.7、§5.10、§5.12 離群、§5.13 成員改名／成員 奶奶、§5.14）。

名單（ready）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認、人數設定 4。
奶奶（阿明加的，阿明負責）走真正的入口（Bot.add_family）→ 全部分 5 人、維持已確認。
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import pytest

from app import ledger, virtual
from app.commands import member_card, router
from app.commands.settle_fx import MAX_MENTION_LINES, transfer_mentions
from app.extractor.base import blank_intent
from app.worker.delivery import stamp_trip
from app.worker.events import postback_command
from tests.conftest import ADMIN, GROUP, post_events

from .test_flex import postback_event, texts, valid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import regress_real as rr  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def settings(settings, request):
    if "flex_on" in request.node.name:                 # 測試名稱含 flex_on → 回覆用卡片（結算後才會 @）
        settings = dataclasses.replace(settings, settle_flex=True)
    return settings


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


@pytest.fixture
def nana(ready):
    """阿明加了奶奶（之後全部分也算）→ 阿明負責。回傳奶奶的成員編號。"""
    assert ready.add_family("奶奶", user="Uming").startswith("✅ 奶奶已加入")
    return member(ready, "奶奶")["member_id"]


def member(bot, name: str):
    rows = bot.rows("SELECT * FROM members WHERE group_id=? AND nickname=? AND kind<>'void'", (GROUP, name))
    return rows[0] if rows else None


def row(bot, mid: int):
    return bot.rows("SELECT * FROM members WHERE member_id=?", (mid,))[0]


def acts(bot) -> list[tuple[str, str]]:
    """最後一次回覆裡所有 postback 按鈕（卡片按鈕、整列可點的 action、quick reply），(字, data)。"""
    out = []

    def walk(node):
        if isinstance(node, dict):
            a = node.get("action")
            if isinstance(a, dict) and a.get("type") == "postback":
                out.append((a["label"], a["data"]))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(bot.line.replies[-1]["messages"])
    return out


def labels(bot) -> list[str]:
    return [label for label, _ in acts(bot)]


def data_of(bot, label: str) -> str:
    return next(d for lab, d in acts(bot) if lab == label)


def all_text(bot) -> str:
    """最後一次回覆的全部文字（純文字訊息＋卡片裡的字）。"""
    out = []
    for m in bot.line.replies[-1]["messages"]:
        out += [m["text"]] if m.get("type") in ("text", "textV2") else texts(m)
    return "\n".join(out)


def flag(bot) -> int:
    return bot.rows("SELECT roster_ready FROM groups WHERE group_id=?", (GROUP,))[0][0]


def expected(bot) -> int:
    return bot.rows("SELECT expected_members FROM group_settings WHERE group_id=?", (GROUP,))[0][0]


def tr(bot, data: str) -> str:
    return f"{data}&tr={bot.tr}"


def leave(bot, uid: str) -> None:
    bot.n += 1
    post_events(bot.client, [{"type": "memberLeft", "mode": "active", "timestamp": 1_700_000_000_000,
                              "webhookEventId": f"ML{bot.n}", "source": {"type": "group", "groupId": GROUP},
                              "left": {"members": [{"type": "user", "userId": uid}]}}])
    bot.drain()


def assert_caretakers_sound(bot) -> None:
    """鐵則 3：caretaker_id 只會指到同群組、真人、已登記、啟用中的成員；只有代加入的人才有值。"""
    for r in bot.rows("SELECT * FROM members WHERE caretaker_id IS NOT NULL AND registered=1"):
        assert r["kind"] == "virtual"
        c = row(bot, r["caretaker_id"])
        assert (c["group_id"], c["kind"], c["registered"], c["active"]) == (r["group_id"], "line", 1, 1)


# ---- 負責人標示 ----

def test_member_list_shows_caretaker(nana, ready):
    out = ready.send("成員")
    assert "5. 奶奶（阿明負責）" in out
    ready.send("成員停用 阿明", user=ADMIN)
    assert "奶奶（沒有人負責）" in ready.send("成員")


def test_join_card_shows_caretaker_and_named_only(ready):
    ready.add_family("奶奶", user="Uming")
    ready.add_family("小宇", in_all=False)
    out = ready.send("加入", user="Uwang")
    assert "奶奶（阿明負責）" in out and "只在指定時才算：小宇（Remus負責）" in out
    assert "已加入 5／5 人" in out                                      # 進度只算全部分的人


def test_settle_text_transfer_line_has_caretaker(nana, ready):
    ready.send("晚餐 500 Remus付 全部分")
    out = ready.send("結算")
    assert "👉 奶奶（阿明負責） → Remus 100.00" in out
    assert "\n奶奶 " in out                                              # 每人一列的餘額照舊只寫名字


def test_settle_flex_on_card_and_mentions(nana, ready):
    ready.send("晚餐 500 Remus付 全部分")
    ready.send("結算")
    msgs = ready.line.replies[-1]["messages"]
    valid(msgs[0])
    assert any(t.startswith("👉 奶奶（阿明負責） → Remus") for t in texts(msgs[0]))
    assert "奶奶（阿明負責） → Remus" in msgs[0]["altText"]
    v2 = msgs[1]
    ming = ready.member_id("阿明")
    assert f"奶奶（{{m{ming}}} 負責） 要轉 MYR 100.00 給 {{m1}}" in v2["text"]
    assert v2["substitution"][f"m{ming}"]["mentionee"]["userId"] == "Uming"
    assert "virtual:" not in json.dumps(msgs, ensure_ascii=False)


def test_settle_unowned_not_mentioned_flex_on(nana, ready):
    ready.send("晚餐 500 Remus付 全部分")
    ready.send("成員停用 阿明", user=ADMIN)
    ready.send("結算")
    msgs = ready.line.replies[-1]["messages"]
    v2 = next(m for m in msgs if m.get("type") == "textV2")
    assert "奶奶（沒有人負責） 要轉 MYR 100.00 給 {m1}" in v2["text"]
    assert all(s["mentionee"]["userId"] != "Uming" for s in v2["substitution"].values())


def test_mentions_cap_six_lines_and_tail(ready):
    class D:
        currency = "MYR"
        transfers = [(2, 1, 100), (3, 1, 100), (4, 1, 100), (2, 3, 100), (3, 4, 100), (4, 2, 100),
                     (2, 4, 100), (3, 2, 100)]
    with ready.db() as conn:
        m = transfer_mentions(conn, GROUP, [D()], dict(ledger.all_names(conn, GROUP)))
    lines = m["text"].split("\n")
    assert len(lines) == MAX_MENTION_LINES + 1
    assert lines[-1] == "還有 2 筆轉帳，涉及阿明、阿傑、小王，請看上面的結算卡"


def test_mentions_exactly_six_has_no_tail(ready):
    class D:
        currency = "MYR"
        transfers = [(2, 1, 100)] * MAX_MENTION_LINES
    with ready.db() as conn:
        m = transfer_mentions(conn, GROUP, [D()], dict(ledger.all_names(conn, GROUP)))
    assert len(m["text"].split("\n")) == MAX_MENTION_LINES and "還有" not in m["text"]


def test_mentions_seven_has_tail_for_one(ready):
    class D:
        currency = "MYR"
        transfers = [(2, 1, 100)] * MAX_MENTION_LINES + [(3, 4, 100)]
    with ready.db() as conn:
        m = transfer_mentions(conn, GROUP, [D()], dict(ledger.all_names(conn, GROUP)))
    lines = m["text"].split("\n")
    assert len(lines) == MAX_MENTION_LINES + 1
    assert lines[-1] == "還有 1 筆轉帳，涉及小王、阿傑，請看上面的結算卡"


# ---- 失效當下解除（鐵則 4）----

def test_leaving_group_releases_and_coming_back_does_not_restore(nana, ready):
    leave(ready, "Uming")
    assert row(ready, nana)["caretaker_id"] is None and row(ready, nana)["settle_joint"] == 0
    ready.send("成員啟用 阿明", user=ADMIN)
    assert row(ready, nana)["caretaker_id"] is None                     # 回來不會自己恢復
    assert_caretakers_sound(ready)


def test_leaving_other_member_keeps_caretaker(nana, ready):
    leave(ready, "Uwang")
    assert row(ready, nana)["caretaker_id"] == ready.member_id("阿明")


def test_mark_members_left_releases_in_same_call(nana, ready):
    with ready.db() as conn:                                              # 離群本身就解除（呼叫端持有交易）
        assert ledger.mark_members_left(conn, GROUP, ["Uming"]) == 1
        assert conn.execute("SELECT caretaker_id FROM members WHERE member_id=?", (nana,)).fetchone()[0] is None
        assert ledger.mark_members_left(conn, GROUP, ["Uming"]) == 0      # 已經離開：不再變動


def test_deactivating_caretaker_releases_and_lists(nana, ready):
    ready.add_family("小宇", user="Uming")
    out = ready.send("成員停用 阿明", user=ADMIN)
    assert "阿明負責的奶奶、小宇現在沒有人負責" in out
    assert row(ready, nana)["caretaker_id"] is None and member(ready, "小宇")["caretaker_id"] is None
    after = [json.loads(a["after_json"]) for a in ready.rows("SELECT after_json FROM audit_log WHERE action='member'")]
    assert {"member_id": nana, "caretaker_id": None, "settle_joint": 0} in after
    ready.send("成員啟用 阿明", user=ADMIN)
    assert row(ready, nana)["caretaker_id"] is None


def test_deactivating_non_caretaker_says_nothing(nana, ready):
    out = ready.send("成員停用 小王", user=ADMIN)
    assert "沒有人負責" not in out and row(ready, nana)["caretaker_id"] == ready.member_id("阿明")


# ---- 「沒有人負責」小卡 ----

def test_unowned_card_on_settle_list_and_member_card(nana, ready):
    assert "沒有人負責" not in ready.send("成員")
    ready.send("成員停用 阿明", user=ADMIN)
    for text in ("結算", "成員", "成員 奶奶"):
        ready.send(text)
        assert "奶奶目前沒有人負責。" in all_text(ready), text
        assert ("我來負責奶奶的帳", f"cmd=vm_take&m={nana}&tr={ready.tr}") in acts(ready), text


def test_unowned_card_flex_on_is_extra_message(nana, ready):
    ready.send("成員停用 阿明", user=ADMIN)
    ready.send("成員")
    msgs = ready.line.replies[-1]["messages"]
    assert len(msgs) == 2 and all(m["type"] == "flex" for m in msgs)
    valid(msgs[1])
    assert msgs[1]["altText"].startswith("奶奶目前沒有人負責。")


def test_unowned_card_not_pushed_by_itself(nana, ready):
    n = len(ready.line.replies)
    ready.send("成員停用 阿明", user=ADMIN)
    assert len(ready.line.replies) == n + 1                             # 只有停用的回覆，不另外推小卡


# ---- 〔我來負責〕 ----

def test_take_first_presser_wins(nana, ready):
    ready.send("成員停用 阿明", user=ADMIN)
    data = tr(ready, f"cmd=vm_take&m={nana}")
    out = ready.press(data, user="Uwang")
    assert out.startswith("✅ 奶奶之後由你（小王）負責") and "不代表替奶奶付錢" in out
    assert row(ready, nana)["caretaker_id"] == ready.member_id("小王")
    assert ready.press(data, user="Ujie") == "奶奶已經由 小王 負責了"
    assert row(ready, nana)["caretaker_id"] == ready.member_id("小王")
    assert ready.press(data, user="Uwang") == "你已經在負責奶奶的帳了"
    assert_caretakers_sound(ready)


def test_take_requires_registered_active_real_person(nana, ready):
    ready.send("成員停用 阿明", user=ADMIN)
    data = tr(ready, f"cmd=vm_take&m={nana}")
    assert ready.press(data, user="Ustranger").startswith("先加入記帳才能負責奶奶的帳")
    assert ready.press(data, user=ADMIN).startswith("先加入記帳")          # 管理員沒加入也不行
    ready.send("成員停用 阿傑", user=ADMIN)
    assert "被管理員停用了" in ready.press(data, user="Ujie")
    assert row(ready, nana)["caretaker_id"] is None


def test_take_rechecks_target(nana, ready):
    ready.send("成員停用 阿明", user=ADMIN)
    ready.void_member(nana)
    assert ready.press(tr(ready, f"cmd=vm_take&m={nana}"), user="Uwang").startswith("這顆按鈕已經失效了")
    assert ready.press(tr(ready, "cmd=vm_take&m=1"), user="Uwang").startswith("這顆按鈕已經失效了")   # 真人不能被負責
    assert row(ready, 1)["caretaker_id"] is None


def test_take_wrong_trip_is_stale(nana, ready):
    ready.send("成員停用 阿明", user=ADMIN)
    from app.group_conf import STALE_BUTTON
    assert ready.press(f"cmd=vm_take&m={nana}&tr=zzzz", user="Uwang") == STALE_BUTTON
    assert row(ready, nana)["caretaker_id"] is None


def test_take_survives_new_question_and_time(nana, ready):
    """不是題目：不放 pending_choices，同一個人的新題目不會作廢它，也沒有 30 分鐘期限。"""
    ready.send("成員停用 阿明", user=ADMIN)
    before = ready.rows("SELECT COUNT(*) FROM pending_choices")[0][0]
    ready.send("成員")
    assert ready.rows("SELECT COUNT(*) FROM pending_choices")[0][0] == before
    ready.send("加成員 小宇", user="Uwang")                              # 小王開了一題新的
    with ready.db() as conn:
        conn.execute("UPDATE pending_choices SET created_at='2000-01-01T00:00:00Z'")
        conn.commit()
    assert ready.press(tr(ready, f"cmd=vm_take&m={nana}"), user="Uwang").startswith("✅ 奶奶之後由你（小王）負責")


def test_virtual_member_can_never_be_caretaker(nana, ready):
    with ready.db() as conn:
        with pytest.raises(ValueError):
            virtual.insert(conn, GROUP, "小宇", caretaker_id=nana)
        assert not virtual.valid_caretaker(conn, GROUP, nana)


def test_caretaker_never_points_to_other_group_virtual_or_void(nana, ready):
    other = ready.raw_member(group=GROUP, kind="line", registered=1, active=1)
    with ready.db() as conn:
        conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('Gother', '2026-12-01T00:00:00Z')")
        conn.commit()
    foreign = ready.raw_member(group="Gother", kind="line", registered=1, active=1)
    void = ready.raw_member(kind="void")
    with ready.db() as conn:
        for bad in (foreign, void, nana):
            assert not virtual.valid_caretaker(conn, GROUP, bad)
        assert virtual.valid_caretaker(conn, GROUP, other)
    for bad in (foreign, void):                                          # 壞資料：一律當「沒有人負責」
        with ready.db() as conn:
            conn.execute("UPDATE members SET caretaker_id=? WHERE member_id=?", (bad, nana))
            conn.commit()
        assert "奶奶（沒有人負責）" in ready.send("成員")
        assert ready.press(tr(ready, f"cmd=vm_take&m={nana}"), user="Uwang").startswith("✅")
        assert_caretakers_sound(ready)


# ---- 〔不再負責〕 ----

def test_drop_by_caretaker_confirm_then_release(nana, ready):
    out = ready.press(tr(ready, f"cmd=vm_drop&m={nana}"), user="Uming")
    assert "放手後奶奶暫時沒有人負責" in out
    assert row(ready, nana)["caretaker_id"] is not None                  # 只出確認
    ming = ready.member_id("阿明")
    assert labels(ready) == ["確定不再負責奶奶"]
    assert data_of(ready, "確定不再負責奶奶") == f"cmd=vm_drop&m={nana}&c={ming}&ok=1&tr={ready.tr}"
    out = ready.press(data_of(ready, "確定不再負責奶奶"), user="Uming")
    assert out.startswith("✅ 阿明不再負責奶奶；奶奶暫時沒有人負責") or "✅ 阿明不再負責奶奶" in all_text(ready)
    assert row(ready, nana)["caretaker_id"] is None
    assert "奶奶目前沒有人負責。" in all_text(ready) and "我來負責奶奶的帳" in labels(ready)
    assert ready.press(tr(ready, f"cmd=vm_take&m={nana}"), user="Uming").startswith("✅")   # 反悔：自己再按


def test_drop_permissions(nana, ready):
    data = tr(ready, f"cmd=vm_drop&m={nana}")
    assert ready.press(data, user="Uwang") == "只有負責奶奶的人（阿明）或管理員可以按"
    assert "放手後奶奶暫時沒有人負責" in ready.press(data, user=ADMIN)      # 管理員可以替現任按
    ok = data_of(ready, "確定不再負責奶奶")
    assert ready.press(ok, user="Uwang") == "只有負責奶奶的人（阿明）或管理員可以按"
    ready.press(ok, user=ADMIN)
    assert row(ready, nana)["caretaker_id"] is None


def test_drop_confirm_stale_when_caretaker_changed(nana, ready):
    ready.press(tr(ready, f"cmd=vm_drop&m={nana}"), user=ADMIN)
    old_ok = data_of(ready, "確定不再負責奶奶")
    ready.press(old_ok, user="Uming")
    ready.press(tr(ready, f"cmd=vm_take&m={nana}"), user="Uwang")        # 換小王負責
    assert "這顆按鈕失效了" in ready.press(old_ok, user=ADMIN)
    assert row(ready, nana)["caretaker_id"] == ready.member_id("小王")


# ---- 成員卡 ----

def test_member_card_for_caretaker(nana, ready):
    ready.send("晚餐 500 奶奶付 全部分", user="Uming")
    ready.send("別名 奶奶 阿嬤", user="Uming")
    out = ready.send("成員 阿嬤", user="Uming")                           # 別名也找得到
    lines = out.splitlines()
    assert lines[:4] == ["奶奶（阿明負責）", "1 筆帳，應收 MYR 400.00", "全部分：算奶奶", "別名：阿嬤"]
    assert labels(ready) == ["奶奶跟我一起結算", "改名字／別名", "全部分不算奶奶（之後改由 4 人分）", "不再負責奶奶",
                             "這個人建錯了"]
    for word in ("虛擬", "代加入", "她"):
        assert word not in out


def test_member_card_admin_and_others(nana, ready):
    ready.send("成員 奶奶", user=ADMIN)
    assert labels(ready) == ["改名字／別名", "全部分不算奶奶（之後改由 4 人分）", "不再負責奶奶", "這個人建錯了"]
    out = ready.send("成員 奶奶", user="Uwang")
    assert labels(ready) == [] and "只有阿明或管理員可以改奶奶的設定" in out
    assert ready.send("成員 奶奶", user="Ustranger").startswith("請先")          # 沒登記看不到帳
    ready.send("成員停用 阿明", user=ADMIN)
    ready.send("成員 奶奶", user=ADMIN)
    assert "不再負責奶奶" not in labels(ready) and "這個人建錯了" in labels(ready)   # 沒人負責：沒有放手可按


def test_member_card_real_person(nana, ready):
    out = ready.send("成員 小王", user="Uwang")
    assert out.splitlines()[:3] == ["小王", "還沒有帳", "全部分：算小王"]
    assert labels(ready) == ["一起結算", "全部分不算小王（之後改由 4 人分）"]
    ready.send("成員 小王", user=ADMIN)                                     # 管理員不能替別人設定一起結算
    assert labels(ready) == ["全部分不算小王（之後改由 4 人分）"]
    out = ready.send("成員 小王", user="Uming")
    assert labels(ready) == ["跟小王一起結算"] and "只有小王本人或管理員可以切換" in out


def test_member_card_not_found_rule_path(nana, ready):
    with ready.db() as conn:
        r = member_card.card_by_name(conn, ready.client.app_state.settings,
                                     router.Ctx(group_id=GROUP, event_id="x", user_id="Uming", text=""), "外婆")
    assert r.texts == ["找不到成員「外婆」；@我 成員 看名單"]


def test_member_list_rows_open_member_card_flex_on(nana, ready):
    ready.send("成員")
    msg = ready.line.replies[-1]["messages"][0]
    valid(msg)
    assert ("奶奶（阿明負責）", f"cmd=vm_card&m={nana}") in acts(ready)
    assert ("Remus", "cmd=vm_card&m=1") in acts(ready)
    out = ready.press(f"cmd=vm_card&m={nana}", user="Uming")
    assert out.startswith("奶奶（阿明負責）") or "奶奶（阿明負責）" in all_text(ready)


def test_added_reply_has_settings_button(ready):
    ready.add_family("奶奶", user="Uming")
    mid = member(ready, "奶奶")["member_id"]
    assert ("奶奶的設定", f"cmd=vm_card&m={mid}") in acts(ready)


def test_member_card_flex_on_valid(nana, ready):
    ready.send("成員 奶奶", user="Uming")
    valid(ready.line.replies[-1]["messages"][0])


# ---- 改名字／別名 ----

def test_rename_hint_button(nana, ready):
    out = ready.press(f"cmd=vm_rename&m={nana}", user="Uming")
    assert "@我 成員改名 奶奶 新名字" in out and "@我 別名 奶奶 阿嬤" in out
    for s in ("改名字：舊帳也會顯示新名字", "加別名：兩種叫法都找得到奶奶", "某一筆記錯人：改那一筆的付款人／分攤者"):
        assert s in out


def test_rename_by_caretaker_shows_old_and_new(nana, ready):
    ready.send("晚餐 500 奶奶付 全部分", user="Uming")
    assert ready.send("成員改名 奶奶 阿嬤", user="Uming") == "✅ 已改名：奶奶 → 阿嬤（舊帳也會顯示新名字）"
    assert row(ready, nana)["nickname"] == "阿嬤" and row(ready, nana)["nickname_norm"] == "阿嬤"
    assert "阿嬤 付" in ready.send("明細")
    assert ready.send("午餐 100 阿嬤付 阿嬤 Remus 分", user="Uming").startswith("✅ #2")
    assert "奶奶" not in ready.send("成員")                              # 舊名字不再是名字


def test_rename_permissions_and_rules(nana, ready):
    assert ready.send("成員改名 奶奶 阿嬤", user="Uwang") == "只有負責奶奶的人或管理員可以改奶奶的名字"
    assert ready.send("成員改名 小王 王王", user=ADMIN).startswith("小王是自己加入記帳的")
    assert ready.send("成員改名 奶奶 阿明", user="Uming").startswith("名單上已經有「阿明」了")
    ready.send("別名 R")
    assert ready.send("成員改名 奶奶 R", user="Uming").startswith("「R」已經是 Remus 的別名")
    assert "不能用" in ready.send("成員改名 奶奶 全部", user="Uming")
    assert ready.send("成員改名 外婆 阿嬤", user="Uming").startswith("找不到成員「外婆」")
    assert ready.send("成員改名 奶奶", user="Uming").startswith("格式：")
    assert row(ready, nana)["nickname"] == "奶奶"
    assert ready.send("成員改名 奶奶 阿嬤", user=ADMIN).startswith("✅ 已改名")   # 管理員可以


def test_rename_to_own_alias_moves_it(nana, ready):
    ready.send("別名 奶奶 阿嬤 玉蘭", user="Uming")
    assert ready.send("成員改名 奶奶 阿嬤", user="Uming").startswith("✅")
    assert json.loads(row(ready, nana)["aliases"]) == ["玉蘭"]


def test_rename_after_caretaker_released_only_admin(nana, ready):
    ready.send("成員停用 阿明", user=ADMIN)
    ready.send("成員啟用 阿明", user=ADMIN)
    assert ready.send("成員改名 奶奶 阿嬤", user="Uming").startswith("只有負責奶奶的人")   # 前任負責人不行


def test_alias_by_caretaker_allowed_others_not(nana, ready):
    assert ready.send("別名 奶奶 阿嬤", user="Uming").startswith("🏷 已設定；奶奶 的別名：阿嬤")
    assert ready.send("別名 奶奶 刪 阿嬤", user="Uming").startswith("🏷 已刪除")
    assert ready.send("別名 奶奶 玉蘭", user="Uwang") == "只有負責奶奶的人或管理員可以幫奶奶設別名；幫自己加請打：別名 R Re"
    assert ready.send("別名 阿明 明明", user="Uwang").startswith("只有管理員可以幫別人設別名")   # 真人照舊


def test_alias_stale_caretaker_id_not_valid(nana, ready):
    """caretaker_id 沒被清掉的舊資料（負責人已不是有效的：停用）→ 不能替奶奶改別名。"""
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE group_id=? AND line_user_id='Uming'", (GROUP,))
    assert row(ready, nana)["caretaker_id"] is not None
    assert ready.send("別名 奶奶 阿嬤", user="Uming") != "🏷 已設定；奶奶 的別名：阿嬤"
    assert "阿嬤" not in (row(ready, nana)["aliases"] or "")


def test_alias_llm_path_caretaker_not_skipped(nana, ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "別名", "args": "奶奶 阿嬤"}]}]
    out = ready.send("幫奶奶加個別名叫阿嬤", user="Uming")
    assert "指令：別名 奶奶 阿嬤" in out
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "別名", "args": "奶奶 阿嬤"}]}]
    out = ready.send("幫奶奶加個別名叫阿嬤", user="Uwang")
    assert out == "只有負責奶奶的人或管理員可以幫奶奶設別名；幫自己加請打：別名 R Re"


# ---- 切換全部分 ----

def test_toggle_out_confirmed_roster_shrinks_and_lists(nana, ready):
    ready.send("成員 奶奶", user="Uming")
    out = ready.press(data_of(ready, "全部分不算奶奶（之後改由 4 人分）"), user="Uming")
    assert out.splitlines()[:2] == ["✅ 奶奶之後不算進全部分（只在指定時才算）",
                                    "之後「全部分」是這 4 人：Remus、阿明、小王、阿傑"]
    assert row(ready, nana)["in_default"] == 0 and flag(ready) == 1 and expected(ready) == 4
    ready.send("成員 奶奶", user="Uming")
    out = ready.press(data_of(ready, "全部分算奶奶（之後改由 5 人分）"), user="Uming")
    assert "之後「全部分」是這 5 人：Remus、阿明、小王、阿傑、奶奶" in out and expected(ready) == 5


def test_toggle_rechecks_permission_and_state(nana, ready):
    data = tr(ready, f"cmd=vm_default&m={nana}&v=0")
    assert ready.press(data, user="Uwang") == "只有負責奶奶的人或管理員可以切換"
    assert row(ready, nana)["in_default"] == 1
    ready.press(data, user="Uming")
    assert ready.press(data, user="Uming") == "奶奶本來就不算進全部分"
    assert ready.press(tr(ready, "cmd=vm_default&m=3&v=0"), user="Uming") == "只有小王本人或管理員可以切換"
    assert ready.press(f"cmd=vm_default&m={nana}&v=1&tr=zzzz", user="Uming") != ""
    assert row(ready, nana)["in_default"] == 0                           # 旅程記號不符：不動


def test_toggle_down_to_zero_and_back(bot):
    """兩個真人＋奶奶：真人先把自己切出去，再切掉另一位與奶奶 → 0 人、未確認、全部分被擋；〔算回去〕兩位都回來。"""
    bot.setup_roster(names=(("Uuser1", "Remus"), ("Uming", "阿明")), confirm=False)
    with bot.db() as conn:
        conn.execute("UPDATE group_settings SET expected_members=2")
        conn.commit()
    bot.send("名單確認", user=ADMIN)
    bot.add_family("奶奶", user="Uming")
    assert flag(bot) == 1 and expected(bot) == 3
    nana = member(bot, "奶奶")["member_id"]
    out = bot.press(tr(bot, "cmd=vm_default&m=1&v=0"), user="Uuser1")        # Remus 自己切出去 → 剩 2 人
    assert "之後「全部分」是這 2 人：阿明、奶奶" in out and flag(bot) == 1 and expected(bot) == 2
    out = bot.press(tr(bot, f"cmd=vm_default&m={nana}&v=0"), user="Uming")    # → 剩 1 人
    assert "現在只有阿明一個人算進全部分。奶奶仍然可以付錢、分指定的帳。" in out
    assert flag(bot) == 0 and expected(bot) == 2
    assert ("👪 再加一個人", "cmd=family_add") in acts(bot)
    assert ("把奶奶算回去", f"cmd=vm_back&ms={nana}&tr={bot.tr}") in acts(bot)
    out = bot.press(tr(bot, "cmd=vm_default&m=2&v=0"), user="Uming")          # 阿明也切出去 → 0 人
    assert "現在沒有人算進全部分。大家照樣可以付錢、分指定的帳。" in out
    assert "名單尚未確認" in bot.send("晚餐 300 全部分")
    assert bot.send("晚餐 300 阿明 奶奶 分", user="Uming").startswith("✅ #1")   # 指定誰分照常
    out = bot.press(tr(bot, f"cmd=vm_back&ms=2,{nana}"), user="Uming")
    assert "阿明、奶奶之後算進全部分" in out and "人到齊，名單已自動確認：阿明、奶奶" in out
    assert flag(bot) == 1


def test_back_needs_permission_for_everyone(nana, ready):
    ready.press(tr(ready, f"cmd=vm_default&m={nana}&v=0"), user="Uming")
    ready.press(tr(ready, "cmd=vm_default&m=3&v=0"), user="Uwang")
    data = tr(ready, f"cmd=vm_back&ms=3,{nana}")
    out = ready.press(data, user="Uming")                                 # 阿明不能切小王 → 整顆不做
    assert "這次都沒有改" in out
    assert row(ready, nana)["in_default"] == 0 and row(ready, 3)["in_default"] == 0
    out = ready.press(data, user=ADMIN)
    assert row(ready, nana)["in_default"] == 1 and row(ready, 3)["in_default"] == 1
    assert ready.press(data, user=ADMIN).endswith("已經算進全部分了")


def test_toggle_in_twelve_limit(ready):
    """切換進全部分會讓預設名單超過 12 人 → 不做；12 人以內照做。"""
    for i in range(7):
        ready.add_family(f"家人{'甲乙丙丁戊己庚'[i]}", user="Uming")
    ready.add_family("小宇", user="Uming", in_all=False)              # 啟用 12 人、全部分 11 人
    xy = member(ready, "小宇")["member_id"]
    ready.press(tr(ready, "cmd=vm_default&m=1&v=0"), user="Uuser1")      # Remus 切出去 → 全部分 10 人
    assert ready.press(tr(ready, f"cmd=vm_default&m={xy}&v=1"), user="Uming").startswith("✅")   # 10 → 11
    ready.press(tr(ready, f"cmd=vm_default&m={xy}&v=0"), user="Uming")   # 回到 10
    with ready.db() as conn:                                              # 壞資料：全部分已經 12 人（不經入口）
        conn.execute("UPDATE members SET in_default=1 WHERE member_id=1")
        conn.commit()
    ready.raw_member(kind="line", registered=1, active=1, nickname="多一位", nickname_norm="多一位")
    with ready.db() as conn:
        assert len(ledger.default_ids(conn, GROUP)) == 12
    out = ready.press(tr(ready, f"cmd=vm_default&m={xy}&v=1"), user="Uming")
    assert out == "「全部分」已經有 12 人，最多 12 人，不能再把小宇算進去"
    assert row(ready, xy)["in_default"] == 0


# ---- 這個人建錯了 ----

def test_void_blocked_when_entries_use_person(nana, ready):
    ready.send("晚餐 500 Remus付 Remus 奶奶 分", user="Uming")
    ready.send("還款 奶奶 給 Remus 100", user="Uming")
    out = ready.press(tr(ready, f"cmd=vm_void&m={nana}"), user="Uming")
    assert out.startswith("奶奶還有 2 筆帳用到，不能撤銷：#1 晚餐、#2 還款")
    assert "改成對的人" in out and ("查看這幾筆", f"cmd=vm_entries&m={nana}") in acts(ready)
    assert row(ready, nana)["kind"] == "virtual"
    assert "📋 用到奶奶的帳（2 筆）" in ready.press(f"cmd=vm_entries&m={nana}", user="Uming")
    assert ready.press(tr(ready, f"cmd=vm_void&m={nana}&ok=1"), user="Uming").startswith("奶奶還有 2 筆帳")   # 確認鈕也重驗
    ready.send("刪 #1", user="Uming")
    ready.send("刪 #2", user="Uming")
    assert "撤銷後奶奶會從名單消失" in ready.press(tr(ready, f"cmd=vm_void&m={nana}"), user="Uming")


def test_void_confirm_then_gone_and_id_not_reused(nana, ready):
    assert ready.press(tr(ready, f"cmd=vm_void&m={nana}"), user="Uwang") == "只有負責奶奶的人或管理員可以撤銷奶奶"
    ready.press(tr(ready, f"cmd=vm_void&m={nana}"), user="Uming")
    assert labels(ready) == ["確定撤銷"] and row(ready, nana)["kind"] == "virtual"
    out = ready.press(data_of(ready, "確定撤銷"), user="Uming")
    assert out.startswith("✅ 已撤銷奶奶，名字可以再用")
    assert "之後「全部分」是這 4 人：Remus、阿明、小王、阿傑" in out and expected(ready) == 4 and flag(ready) == 1
    r = row(ready, nana)
    assert (r["kind"], r["registered"], r["active"], r["nickname_norm"]) == ("void", 0, 0, None)
    assert "奶奶" not in ready.send("成員")
    ready.add_family("奶奶", user="Uming")
    assert member(ready, "奶奶")["member_id"] > nana
    assert ready.press(tr(ready, f"cmd=vm_void&m={nana}&ok=1"), user="Uming") == "奶奶已經撤銷了"


# ---- 指令：模型、打字、按鈕解析 ----

def test_typed_member_card_unknown_name_goes_to_llm(nana, ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "成員", "args": None}]}]
    out = ready.send("成員 有誰")
    assert out.startswith("👥 成員") and fake_extractor.text_calls


def test_llm_member_with_name_opens_card(nana, ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "成員", "args": "奶奶"}]}]
    assert ready.send("我想看奶奶的設定", user="Uming").startswith("奶奶（阿明負責）")
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "成員", "args": "外婆"}]}]
    assert ready.send("外婆的設定", user="Uming").startswith("👥 成員")          # 名字對不到 → 名單


def test_llm_rename_goes_to_command_card(nana, ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "成員改名", "args": "奶奶 阿嬤"}]}]
    out = ready.send("把奶奶改名叫阿嬤", user="Uming")
    assert "指令：成員改名 奶奶 阿嬤" in out and row(ready, nana)["nickname"] == "奶奶"
    token = ready.choice_token("Uming", kind="command")
    out = ready.press(f"cmd=choice&id={token}&opt=run", user="Uming")
    assert "✅ 成員改名 奶奶 阿嬤" in out and row(ready, nana)["nickname"] == "阿嬤"


def test_typed_rename_sentence_defers_to_llm(nana, ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "成員改名", "args": "奶奶 阿嬤"}]}]
    out = ready.send("成員改名 奶奶改成阿嬤", user="Uming")
    assert fake_extractor.text_calls and "指令：成員改名 奶奶 阿嬤" in out


def test_command_registered_everywhere():
    from app.commands import command_lines, llm_coverage as cov
    from app.extractor.schemas import COMMAND_NAMES
    prompt = (ROOT / "app/extractor/prompt_text.md").read_text()
    assert "成員改名" in COMMAND_NAMES and "成員改名" in prompt and "成員 X" in prompt
    assert command_lines.COMMAND_FORMATS["成員改名"] == "成員改名 奶奶 阿嬤"
    assert cov.TYPED["成員改名 奶奶 阿嬤"] == "command:成員改名" and cov.TYPED["成員 奶奶"] == "command:成員"
    assert set(member_card.TRIP_CMDS) <= router.TRIP_POSTBACKS


def test_low_risk_never_runs_rename(nana, ready):
    from app.commands.command_lines import _low_risk
    ctx = router.Ctx(group_id=GROUP, event_id="x", user_id="Uming", text="")
    assert not _low_risk(ready.client.app_state.db, ctx, "成員改名 奶奶 阿嬤")


def test_batch_runs_rename_and_member_card(nana, ready, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [
        {"name": "成員改名", "args": "奶奶 阿嬤"}, {"name": "別名", "args": "阿嬤 玉蘭"}]}]
    ready.send("奶奶改叫阿嬤，別名玉蘭", user="Uming")
    token = ready.choice_token("Uming", kind="command")
    out = ready.press(f"cmd=choice&id={token}&opt=run", user="Uming")
    assert "❌" not in out and row(ready, nana)["nickname"] == "阿嬤"
    assert json.loads(row(ready, nana)["aliases"]) == ["玉蘭"]


def test_postback_parsing():
    def p(data):
        return postback_command(postback_event("x", data))
    assert p("cmd=vm_take&m=7&tr=ab") == ("vm_take", None, {"m": 7, "tr": "ab"})
    assert p("cmd=vm_card&m=7") == ("vm_card", None, {"m": 7})
    assert p("cmd=vm_default&m=7&v=0") == ("vm_default", None, {"m": 7, "v": 0})
    assert p("cmd=vm_default&m=7&v=2") is None and p("cmd=vm_default&m=7") is None
    assert p("cmd=vm_drop&m=7&c=2&ok=1") == ("vm_drop", None, {"m": 7, "ok": True, "c": 2})
    assert p("cmd=vm_drop&m=7&ok=1") is None
    assert p("cmd=vm_void&m=7&ok=1") == ("vm_void", None, {"m": 7, "ok": True})
    assert p("cmd=vm_back&ms=3,7,3") == ("vm_back", None, {"ms": [3, 7]})
    assert p("cmd=vm_back&ms=") is None and p("cmd=vm_back&ms=a") is None
    assert p("cmd=vm_take&m=0") is None and p("cmd=vm_take") is None


def test_stamp_trip_covers_mutating_buttons_only():
    msgs = [{"type": "flex", "contents": [{"type": "postback", "data": f"cmd={c}&m=1"} for c in
                                          ("vm_take", "vm_drop", "vm_default", "vm_back", "vm_void", "vm_card",
                                           "vm_rename", "vm_entries")]}]
    import app.group_conf as gc
    orig = gc.trip_ref_of
    gc.trip_ref_of = lambda s: "T1"
    try:
        out = stamp_trip(msgs, None)
    finally:
        gc.trip_ref_of = orig
    stamped = [n["data"].endswith("&tr=T1") for n in out[0]["contents"]]
    assert stamped == [True] * 5 + [False] * 3


def test_vm_sentences_cover_new_commands():
    cases = json.loads((ROOT / "tests/fixtures/vm_sentences.json").read_text())
    rename = [c for c in cases if c["expect"].get("command") == "成員改名"]
    card = [c for c in cases if c["expect"].get("command") == "member_card"]
    assert rename and card
    for c in rename + card:
        assert rr.validate_case(c) == [], c["id"]


def test_regress_classifies_new_commands():
    obs = {"state": "completed", "result": {"command": "member_card", "member_id": 6}, "entries": [], "replies": ["x"],
           "choice": None}
    assert rr.compare({"kind": "command", "command": "member_card"}, rr.classify(obs)) == []
    obs = {"state": "completed", "result": {"choice": "command", "choice_id": "t"}, "entries": [], "replies": ["x"],
           "choice": {"kind": "command", "payload": {"lines": ["成員改名 奶奶 阿嬤"]}}}
    assert rr.compare({"kind": "command_card", "command": "成員改名", "lines": ["成員改名 奶奶 阿嬤"]},
                      rr.classify(obs)) == []


def test_stale_caretaker_data_counts_as_nobody_flex_on(nana, ready):
    """沒被清掉的舊資料（例：VM-05 上線前就被停用的負責人）：caretaker_id 還在，但他已不是有效負責人 →
    名單、結算、@ 一律當「沒有人負責」，他也不能再用負責人的權限。"""
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname='阿明'")     # 不經 set_active：關係沒被解除
        conn.commit()
    assert row(ready, nana)["caretaker_id"] == ready.member_id("阿明")
    ready.send("晚餐 500 Remus付 全部分")
    ready.send("結算")
    v2 = next(m for m in ready.line.replies[-1]["messages"] if m.get("type") == "textV2")
    assert "奶奶（沒有人負責） 要轉" in v2["text"]
    assert any("奶奶（沒有人負責）" in t for m in ready.line.replies[-1]["messages"] if m["type"] == "flex"
               for t in texts(m))
    out = ready.press(tr(ready, f"cmd=vm_default&m={nana}&v=0"), user="Uming")     # 停用的前任：不能切換
    assert out == "只有負責奶奶的人或管理員可以切換" and row(ready, nana)["in_default"] == 1


def test_previous_trip_family_member_buttons_are_stale(nana, ready):
    with ready.db() as conn:
        conn.execute("UPDATE members SET registered=0, caretaker_id=NULL WHERE member_id=?", (nana,))   # 結束這趟後
        conn.commit()
    for data in (f"cmd=vm_take&m={nana}", f"cmd=vm_drop&m={nana}", f"cmd=vm_void&m={nana}"):
        assert ready.press(tr(ready, data), user="Uwang").startswith("這顆按鈕已經失效了"), data
    assert row(ready, nana)["caretaker_id"] is None


# ---- Codex 審查補修（VM-05）----

def test_member_card_pending_entries_not_called_settled(nana, ready):
    """只有待確認的帳：正式結算還沒算它們，不能說「不用收付」；另外寫幾筆待確認。"""
    ready.send("晚餐 500 奶奶付 全部分", user="Uming")
    ready.rows("UPDATE expenses SET needs_review=1 WHERE seq_no=1")
    lines = ready.send("成員 奶奶", user="Uming").splitlines()
    assert lines[1] == "1 筆帳（1 筆待確認，還沒算進結算）"
    ready.send("午餐 100 奶奶付 全部分", user="Uming")
    lines = ready.send("成員 奶奶", user="Uming").splitlines()
    assert lines[1] == "2 筆帳，應收 MYR 80.00（1 筆待確認，還沒算進結算）"


def test_entries_view_lists_unshown_seqs_without_group_paging(nana, ready):
    """〔查看這幾筆〕列不完：不給查整個群組的「下一頁」，最後一行寫出沒列到的編號。"""
    for i in range(22):
        ready.send(f"點心{chr(97 + i)} 10 奶奶付 全部分", user="Uming")
    out = ready.press(f"cmd=vm_entries&m={nana}", user="Uming")
    assert "📋 用到奶奶的帳（22 筆，第 1/2 頁）" in out
    assert "下一頁" not in out
    assert out.splitlines()[-1] == "還有 2 筆：#21、#22"


def test_entries_view_more_line_truncates():
    rest = [{"seq_no": i} for i in range(1, 18)]
    line = member_card._more_line(rest)
    assert line.startswith("還有 17 筆：#1、#2、") and line.endswith("#15…") and "#16" not in line
    assert member_card._more_line([]) is None


def test_entries_view_flex_on_lists_unshown_seqs(nana, ready, monkeypatch):
    from app import flex
    monkeypatch.setattr(flex, "DETAIL_PAGE_ROWS", 2)
    for i in range(3):
        ready.send(f"點心{chr(97 + i)} 10 奶奶付 全部分", user="Uming")
    ready.press(f"cmd=vm_entries&m={nana}", user="Uming")
    msg = ready.line.replies[-1]["messages"][0]
    valid(msg)
    assert "還有 1 筆：#3" in texts(msg) and not any("下一頁" in t for t in texts(msg))


def test_member_card_take_button_for_seventh_unowned(ready):
    """沒人負責的人超過按鈕上限：打開第 7 位的成員卡，〔我來負責〕要排第一，不被截掉。"""
    names = [f"家人{c}" for c in "甲乙丙丁戊己庚"]
    for n in names:
        ready.add_family(n, user="Uming")
    ready.send("成員停用 阿明", user=ADMIN)
    last = member(ready, "家人庚")["member_id"]
    ready.send("成員 家人庚")
    take = [(lab, d) for lab, d in acts(ready) if d.startswith("cmd=vm_take")]
    assert len(take) == member_card.MAX_TAKE_BUTTONS
    assert take[0] == ("我來負責家人庚的帳", f"cmd=vm_take&m={last}&tr={ready.tr}")
    ready.send("結算")                                                    # 其他入口照原順序
    take = [lab for lab, d in acts(ready) if d.startswith("cmd=vm_take")]
    assert take[0] == "我來負責家人甲的帳" and "我來負責家人庚的帳" not in take


def test_rename_to_unrejoined_admins_old_name_no_unique_crash(nana, ready):
    """新旅程還沒重新加入的管理員替奶奶改名，新名字剛好是管理員上一趟的暱稱：管理員那列要讓出名字，不能撞 UNIQUE。"""
    with ready.db() as conn:                       # 管理員上一趟叫「老闆」，這一趟還沒重新加入
        if conn.execute("SELECT 1 FROM members WHERE group_id=? AND line_user_id=?", (GROUP, ADMIN)).fetchone():
            conn.execute("UPDATE members SET registered=0, nickname='老闆', nickname_norm='老闆' "
                         "WHERE group_id=? AND line_user_id=?", (GROUP, ADMIN))
            conn.commit()
        else:
            ready.raw_member(line_user_id=ADMIN, kind="line", registered=0, active=1, nickname="老闆",
                             nickname_norm="老闆")
    assert ready.send("成員改名 奶奶 老闆", user=ADMIN) == "✅ 已改名：奶奶 → 老闆（舊帳也會顯示新名字）"
    assert row(ready, nana)["nickname_norm"] == "老闆"
    assert ready.rows("SELECT nickname, nickname_norm FROM members WHERE line_user_id=?", (ADMIN,))[0][:] == \
        ("老闆", None)


def test_toggle_over_limit_gives_no_roster_fix_button(nana, ready):
    """啟用成員超過 12 人：切換後人數多於設定，不給〔人數改成 N 並確認名單〕（按了必被拒），改說要先停用人。"""
    with ready.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (GROUP,))
        conn.commit()
    extra = [ready.raw_member(kind="line", registered=1, active=1, in_default=0, nickname=f"路人{i}",
                              nickname_norm=f"路人{i}") for i in range(8)]       # 啟用 13 人、全部分 5 人
    out = ready.press(tr(ready, f"cmd=vm_default&m={extra[0]}&v=1"), user=ADMIN)
    assert out.startswith("✅ 路人0之後算進全部分")
    assert "人數設定是 5 人；最多 12 人，請管理員先停用不一起分帳的成員（成員停用 暱稱）" in out
    assert not any(d.startswith("cmd=roster_fix") for _, d in acts(ready))


def test_toggle_within_limit_still_gives_roster_fix_button(nana, ready):
    with ready.db() as conn:
        conn.execute("UPDATE groups SET roster_ready=0 WHERE group_id=?", (GROUP,))
        conn.commit()
    xy = ready.raw_member(kind="line", registered=1, active=1, in_default=0, nickname="路人", nickname_norm="路人")
    out = ready.press(tr(ready, f"cmd=vm_default&m={xy}&v=1"), user=ADMIN)
    assert "管理員按下面的按鈕改成 6 人並確認名單" in out
    assert ("人數改成 6 並確認名單", tr(ready, "cmd=roster_fix&n=6")) in acts(ready)
