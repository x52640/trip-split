"""逐項分網頁送出的「🧾 逐項分 #N …」：格式、逐條重驗、寫入、錯誤卡、長按結果卡。"""

from __future__ import annotations

import json

import pytest

from app import group_conf, ledger, liff
from app.liff import FormatError, ItemsEntry, parse_items
from tests.conftest import GROUP, post_events, text_event
from tests.items_util import book, coded, draft, exp, items_read, page, shares, split_of, store
from tests.test_liff import form, make_app, settings, verifier  # noqa: F401

DATA = {"seq": 12, "ver": "0123456789", "tr": "ab12cd", "pool": [15, 16, 17],
        "members": [{"id": 15, "name": "阿明"}, {"id": 16, "name": "小美"}, {"id": 17, "name": "小王"}],
        "items": [{"i": i, "n": n, "a": 100} for i, n in enumerate(("雞飯", "叻沙", "炒粿條", "茶", "冰", "啤酒", "水", "湯"), 1)]}


@pytest.fixture
def ready(bot, fake_extractor):
    """#1：110.00，四人平分；品項 1 叻沙 36、2 炒粿條 14、3 白飯 20、4 啤酒 30、5 榴槤冰 10。"""
    bot.setup_roster()
    assert book(bot, fake_extractor) == 1
    store(bot)
    return bot


def picks_of(bot, **who) -> dict[int, list[int]]:
    """i4=["阿明"] → {4: [編號]}。"""
    return {int(k[1:]): [bot.member_id(n) for n in names] for k, names in who.items()}


def send(bot, client, settings, picks, eid="S1", user="Uuser1", edit=None) -> dict:
    """開網頁、存選擇、把伺服器給的文字送進群組 → 這次事件的結果。
    edit：改用舊網頁帶代碼的訊息，送出前先改過（竄改、壞掉的格式）。"""
    form(bot, edit(coded(client, settings, picks)) if edit else draft(client, settings, picks), eid, user)
    return outcome(bot, eid)


BOTH = pytest.mark.parametrize("message", [draft, coded])        # 新訊息（草稿）、舊網頁帶代碼的訊息：檢查與寫入都一樣


def outcome(bot, eid) -> dict:
    return json.loads(bot.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id=?", (eid,))[0][0])


# ---- 格式 ----

def test_code_and_parse():
    text = liff.items_code(DATA, {6: [15], 3: [17, 16], 2: [15], 1: []})
    assert text == "🧾 逐項分 #12\n｜項 2-15_3-16.17_6-15｜版本 0123456789｜旅程碼 ab12cd"
    assert parse_items(text) == ItemsEntry(12, {2: (15,), 3: (16, 17), 6: (15,)}, "0123456789", "ab12cd")
    assert liff.is_items_message(text) and not liff.is_edit_message(text) and not liff.is_form_message(text)
    text = liff.items_code({**DATA, "tr": None}, {})
    assert text == "🧾 逐項分 #12\n｜項 0｜版本 0123456789"
    assert parse_items(text) == ItemsEntry(12, {}, "0123456789", None)


def test_which_messages_carry_a_code():
    assert liff.has_items_code("🧾 逐項分 #1\n大家平分\n｜項 0｜版本 0123456789\n")
    assert liff.has_items_code("🧾 逐項分 #1\n｜項 壞掉的")                       # 照舊回「格式不對」
    assert not liff.has_items_code("🧾 逐項分 #1\n｜項 0｜版本 0123456789\n大家平分")
    assert not liff.has_items_code("🧾 逐項分 #1\n大家平分")


@pytest.mark.parametrize("tail", [
    "｜項 2-15_2-16｜版本 0123456789", "｜項 2-15.15｜版本 0123456789", "｜項 2｜版本 0123456789",
    "｜項 ｜版本 0123456789", "｜項 2-15", "｜項 2-15｜版本 012", "｜項 2-15｜版本 0123456789｜旅程碼 AB",
    "｜項 2-15｜版本 0123456789 謝謝", "｜項 0_2-15｜版本 0123456789", "｜項 ２-15｜版本 0123456789",
    "｜項 2-15｜版本 0123456789\n再見",
])
def test_parse_refuses(tail):
    with pytest.raises(FormatError):
        parse_items("🧾 逐項分 #12\n其他大家平分\n" + tail)


def test_parse_only_reads_last_line():
    """中間幾行是給人看的：寫什麼都不影響。"""
    got = parse_items("🧾 逐項分 #12\n｜項 9-9｜版本 ffffffffff\n｜項 2-15｜版本 0123456789")
    assert got.picks == {2: (15,)} and got.ver == "0123456789"
    with pytest.raises(FormatError):
        parse_items("🧾 逐項分 #12 謝謝\n｜項 2-15｜版本 0123456789")


# ---- 寫入 ----

@BOTH
def test_write_split_and_reply(ready, client, settings, fake_extractor, message):
    calls = len(fake_extractor.text_calls)
    form(ready, message(client, settings, picks_of(ready, i4=["阿明"], i5=["小王", "阿傑"])), "S1")
    res = outcome(ready, "S1")
    assert res["command"] == "liff_items" and res["seq_no"] == 1 and "error" not in res
    assert shares(ready) == {"Remus": 1750, "阿明": 4750, "小王": 2250, "阿傑": 2250}
    split = split_of(ready)
    assert split["items"][3] == {"n": "啤酒", "a": 3000, "m": [ready.member_id("阿明")]} and split["rest"] == []
    assert len(split["items"]) == 5 and split["pool"] == sorted(ready.member_id(n) for n in shares(ready))
    out = ready.line.texts()[-1]
    assert out.startswith("✏️ 已修改") and "阿明：啤酒；小王：榴槤冰（2 人分）；阿傑：榴槤冰（2 人分）；其他大家平分" in out
    assert len(fake_extractor.text_calls) == calls                  # 不進模型
    audit = ready.rows("SELECT action, by_user FROM audit_log ORDER BY id DESC LIMIT 1")[0]
    assert tuple(audit) == ("update", "Uuser1")
    assert page(client, settings)["picks"] == {"4": [ready.member_id("阿明")],
                                               "5": sorted([ready.member_id("小王"), ready.member_id("阿傑")])}
    assert page(client, settings)["custom"] is False


def test_nothing_picked_resets_to_equal(ready, client, settings):
    send(ready, client, settings, picks_of(ready, i4=["阿明"]))
    send(ready, client, settings, {}, "S2")
    assert split_of(ready) is None and set(shares(ready).values()) == {2750}


def test_same_as_now_is_unchanged(ready, client, settings):
    picks = picks_of(ready, i4=["阿明"])
    send(ready, client, settings, picks)
    updated, audits = exp(ready)["updated_at"], ready.rows("SELECT COUNT(*) FROM audit_log")[0][0]
    res = send(ready, client, settings, picks, "S2")
    assert res.get("unchanged") is True and "#1 沒有變更" in ready.line.texts()[-1]
    assert exp(ready)["updated_at"] == updated and ready.rows("SELECT COUNT(*) FROM audit_log")[0][0] == audits


def test_same_amounts_but_other_people_ate_is_a_change(bot, client, settings, fake_extractor):
    bot.setup_roster()
    book(bot, fake_extractor)
    store(bot, read=items_read(("麵", "55.00"), ("飯", "55.00")))
    send(bot, client, settings, picks_of(bot, i1=["阿明"], i2=["小王"]))
    before = shares(bot)
    res = send(bot, client, settings, picks_of(bot, i1=["小王"], i2=["阿明"]), "S2")
    assert "unchanged" not in res and shares(bot) == before
    assert split_of(bot)["items"][0]["m"] == [bot.member_id("小王")]


def test_exactly_everyone_becomes_all_but_more_does_not(ready, client, settings):
    ready.send("改 #1 分 Remus 阿明")                                 # 大家＝兩個人
    send(ready, client, settings, picks_of(ready, i1=["Remus", "阿明"], i4=["Remus", "阿明", "小王"]))
    m = [it["m"] for it in split_of(ready)["items"]]
    assert m[0] == [] and m[3] == sorted(ready.member_id(n) for n in ("Remus", "阿明", "小王"))
    assert shares(ready) == {"Remus": 5000, "阿明": 5000, "小王": 1000}


def test_new_person_over_limit_refused(ready, client, settings, monkeypatch):
    """新加進來的人照改帳原本的人數上限檢查。"""
    ready.send("改 #1 分 Remus 阿明")
    monkeypatch.setattr(group_conf, "max_split", lambda *_a: 3)
    send(ready, client, settings, picks_of(ready, i1=["小王"], i2=["阿傑"]))
    assert outcome(ready, "S1")["error"] == "split" and "每筆限 1–3 人" in ready.line.texts()[-1]
    assert set(shares(ready)) == {"Remus", "阿明"}


# ---- 不過就都不改 ----

def refused(ready, before, eid, code, link: bool) -> str:
    assert outcome(ready, eid)["error"] == code
    assert (shares(ready), split_of(ready)) == before
    out = ready.line.texts()[-1]
    assert ("重新開啟逐項分：https://liff.line.me/" in out and "/items?t=" in out) is link, out
    return out


@pytest.fixture
def before(ready):
    return shares(ready), split_of(ready)


@BOTH
def test_stale_version(ready, before, client, settings, message):
    text = message(client, settings, picks_of(ready, i4=["阿明"]))
    ready.send("改 #1 說明 聚餐")
    form(ready, text, "S1")
    assert "在你打開網頁之後被改過" in refused(ready, before, "S1", "stale_version", True)


@pytest.mark.parametrize("message,again", [(draft, "no_draft"), (coded, "stale_version")])
def test_resent_message_does_not_write_twice(ready, client, settings, message, again):
    text = message(client, settings, picks_of(ready, i4=["阿明"]))
    form(ready, text, "S1")
    after, audits = shares(ready), ready.rows("SELECT COUNT(*) FROM audit_log")[0][0]
    post_events(client, [text_event(eid="S1", text=text)])           # LINE 重送同一個事件
    ready.drain()
    form(ready, text, "S2")                                          # 使用者自己再貼一次
    assert outcome(ready, "S2")["error"] == again
    assert shares(ready) == after and ready.rows("SELECT COUNT(*) FROM audit_log")[0][0] == audits


@pytest.mark.parametrize("bad", ["｜項 6-{ming}｜", "｜項 4-999｜", "｜項 0-{ming}｜", "｜項 4-{ming}_5-{gone}｜"])
def test_tampered_numbers(ready, before, client, settings, bad):
    with ready.db() as conn:                                         # 停用、而且這筆原本就沒有他
        gone = conn.execute("INSERT INTO members (group_id, line_user_id, display_name, nickname, registered, active) "
                            "VALUES (?, 'Ugone', '老陳', '老陳', 1, 0)", (GROUP,)).lastrowid
        conn.commit()
    code = bad.format(ming=ready.member_id("阿明"), gone=gone)
    send(ready, client, settings, {}, edit=lambda t: t.replace("｜項 0｜", code))
    assert "這次沒有修改" in refused(ready, before, "S1", "bad_picks", True)


def test_deactivated_original_person_can_still_be_picked(ready, client, settings):
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname='阿明'")
        conn.commit()
    send(ready, client, settings, picks_of(ready, i4=["阿明"]))
    assert shares(ready)["阿明"] == 5000


def test_everyone_skips_people_deactivated_since(ready, client, settings):
    """逐項分過之後有人停用、又被改成 0 份：再逐項分時「大家」不含他。"""
    send(ready, client, settings, picks_of(ready, i1=["Remus"], i2=["Remus"], i3=["Remus"], i4=["Remus"], i5=["小王"]))
    assert set(shares(ready)) == {"Remus", "小王"} and len(split_of(ready)["pool"]) == 4
    with ready.db() as conn:
        conn.execute("UPDATE members SET active=0 WHERE nickname='阿明'")
        conn.commit()
    out = page(client, settings)
    assert ready.member_id("阿明") not in out["pool"] + [m["id"] for m in out["members"]]
    send(ready, client, settings, picks_of(ready, i4=["小王"]), "S2")
    assert set(shares(ready)) == {"Remus", "小王", "阿傑"} and sum(shares(ready).values()) == 11000


def test_wrong_trip_gives_no_link(ready, before, client, settings):
    """上一趟的網頁：給連結會打開新旅程同編號的另一筆。"""
    for k, edit in enumerate((lambda t: t.replace(f"｜旅程碼 {ready.tr}", "｜旅程碼 ffffff"),
                              lambda t: t.replace(f"｜旅程碼 {ready.tr}", ""))):
        send(ready, client, settings, picks_of(ready, i4=["阿明"]), f"S{k}", edit=edit)
        assert refused(ready, before, f"S{k}", "stale_trip", False) == group_conf.STALE_BUTTON


def test_bad_format_gives_no_link(ready, before, client, settings):
    send(ready, client, settings, {}, edit=lambda t: t + "！")
    assert "格式不對" in refused(ready, before, "S1", "liff_format", False)


def test_only_creator_or_admin(ready, before, client, settings):
    send(ready, client, settings, picks_of(ready, i4=["阿明"]), user="Uming", edit=lambda t: t)
    assert "只有建立者或管理員可以修改 #1" in refused(ready, before, "S1", "forbidden", False)


@BOTH
def test_deleted(ready, client, settings, message):
    text = message(client, settings, {})
    ready.send("刪 #1")
    form(ready, text, "S1")
    assert outcome(ready, "S1")["error"] == "deleted"
    out = ready.line.texts()[-1]
    assert "#1 已刪除" in out and "重新開啟" not in out


@BOTH
def test_mismatched_receipt_cannot_be_written(ready, before, client, settings, message):
    text = message(client, settings, picks_of(ready, i4=["阿明"]))
    store(ready, read=items_read(total="99.00"), ok=False)
    form(ready, text, "S1")
    assert "對不上" in refused(ready, before, "S1", "mismatch", True)


@BOTH
def test_no_items_read(ready, before, client, settings, message):
    text = message(client, settings, picks_of(ready, i4=["阿明"]))
    with ready.db() as conn:
        conn.execute("UPDATE expenses SET raw_extraction='{}'")
        conn.commit()
    form(ready, text, "S1")
    refused(ready, before, "S1", "no_items", True)


@BOTH
def test_source_gone_refused(ready, before, client, settings, message):
    """網頁開著時收據照片沒了（或變成分開記的帳）：寫入時再驗一次。"""
    text = message(client, settings, picks_of(ready, i4=["阿明"]))
    with ready.db() as conn:
        conn.execute("UPDATE images SET purged_at='x'")
        conn.commit()
    form(ready, text, "S1")
    assert "不能逐項分" in refused(ready, before, "S1", "no_source", False)


def test_mentioned_or_liff_off_not_handled_liff_off(bot, settings):
    bot.setup_roster()
    form(bot, "🧾 逐項分 #1\n大家平分\n｜項 0｜版本 0123456789", "S1")
    assert "liff_items" not in (bot.rows("SELECT result_json FROM event_jobs WHERE webhook_event_id='S1'")[0][0] or "")


# ---- 卡片 ----

def test_error_without_liff_has_no_link(ready, client, settings, monkeypatch):
    """拿不到連結時（例如網頁剛好關掉）只回文字，不印出「None」。"""
    text = coded(client, settings, {}).replace("｜項 0｜", "｜項 9-1｜")
    monkeypatch.setattr(liff, "items_url", lambda *_a: None)
    form(ready, text, "S1")
    out = ready.line.texts()[-1]
    assert "這次沒有修改" in out and "None" not in out and "重新開啟逐項分：" not in out


def test_error_card_button_flex_on(ready, client, settings):
    send(ready, client, settings, {}, edit=lambda t: t.replace("｜項 0｜", "｜項 9-1｜"))
    msg = ready.line.replies[-1]["messages"][0]
    assert msg["type"] == "flex"
    text = json.dumps(msg, ensure_ascii=False)
    assert "重新開啟逐項分" in text and "/items?t=" in text and f"&e=1&tr={ready.tr}" in text


@pytest.mark.parametrize("picks", [{"i4": ["阿明"]}, {}])
def test_long_press_result_card_can_edit(ready, client, settings, picks):
    """長按結果卡（含「沒有變更」）回覆固定格式也能改帳。"""
    from tests.conftest import cmd_event
    send(ready, client, settings, picks_of(ready, **picks))
    ev = cmd_event("Q1", "x", quoted=ready.line.sent_ids[-1][0])
    ev["message"].pop("mention")
    ev["message"]["text"] = "金額 220"
    post_events(client, [ev])
    ready.drain()
    assert exp(ready)["amount_minor"] == 22000
    assert shares(ready)["阿明"] == (9500 + 500 if picks else 5500)


def test_error_reply_is_not_an_entry_message(ready, client, settings):
    from app.worker import entry_seqs
    assert entry_seqs({"command": "liff_items", "seq_no": 1}) == [1]
    assert entry_seqs({"command": "liff_items", "seq_no": 1, "error": "mismatch"}) == []


def test_items_url_only_when_liff_and_group_on(ready, client, settings):
    from app.db import Database
    gs = group_conf.for_group(Database(settings.db_path), settings, GROUP)
    assert liff.items_url(gs, GROUP, 3).endswith(f"&e=3&tr={ready.tr}")
    assert liff.items_url(gs, "Cother", 3) is None
