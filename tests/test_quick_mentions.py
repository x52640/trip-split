"""Quick reply（掛最後一則、跟卡片按鈕同一組 postback）與結算後的 @ 提醒（textV2）。"""

from __future__ import annotations

import dataclasses
import re

import pytest

from .conftest import ADMIN
from .test_choices_flex import ITEMS, expenses, list_receipt, send_image, tap
from .test_flex import buttons
from .conftest import result


@pytest.fixture
def settings(settings):
    return dataclasses.replace(settings, settle_flex=True)


@pytest.fixture
def ready(bot):
    bot.setup_roster()        # m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)
    bot.n = 100
    return bot


def quick(fake_line, i=-1):
    msgs = fake_line.replies[i]["messages"]
    assert all("quickReply" not in m for m in msgs[:-1])               # 只掛在最後一則
    items = msgs[-1].get("quickReply", {}).get("items", [])
    assert len(items) <= 13 and all(it["type"] == "action" and len(it["action"]["label"]) <= 20 for it in items)
    return [it["action"] for it in items]


def test_choice_quick_reply_matches_card_buttons(ready, fake_line, fake_extractor):
    send_image(ready, fake_extractor, result(list_receipt()))
    card = [b["action"] for b in buttons(fake_line.replies[-1]["messages"][0])]
    q = quick(fake_line)
    assert q == card and [a["label"] for a in q] == ["合併成一筆 TWD 298.00", "分開記 4 筆", "取消"]
    tap(ready, q[0]["data"])                                               # 按 quick reply＝按卡片按鈕
    assert len(expenses(ready)) == 1


def test_delete_confirm_and_nav_quick_replies(ready, fake_line):
    ready.send("晚餐 120 全部分")
    tap(ready, f"cmd=delete&seq=1&tr={ready.tr}")
    assert quick(fake_line) == [{"type": "postback", "label": "確定刪除", "data": f"cmd=delete_yes&seq=1&tr={ready.tr}",
                                 "displayText": "（確定刪除 #1）"}]
    nav = ["cmd=settle", "cmd=settle_detail", "cmd=today"]
    ready.send("說明")
    assert [a["data"] for a in quick(fake_line)] == nav + ["cmd=menu"]      # 說明另外多一顆「⚡ 選單」
    ready.send("結算")                                                    # 結算不再放「結算」：改 settle_quick
    assert [a.get("data") for a in quick(fake_line)] == ["cmd=settle_twd", "cmd=today", "cmd=joint_open"]
    ready.send("結算 明細")
    assert [a["data"] for a in quick(fake_line)] == nav                  # 結算明細維持原本那排
    ready.send("明細")
    assert quick(fake_line) == []


def test_settle_mentions_textv2(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("結算")
    msgs = fake_line.replies[-1]["messages"]
    assert [m["type"] for m in msgs] == ["flex", "textV2"] and len(msgs) <= 5
    v2 = msgs[-1]
    assert sorted(v2["text"].split("\n")) == ["{m2} 要轉 MYR 30.00 給 {m1}", "{m3} 要轉 MYR 30.00 給 {m1}",
                                              "{m4} 要轉 MYR 30.00 給 {m1}"]
    keys = set(re.findall(r"\{(\w+)\}", v2["text"]))
    assert keys == set(v2["substitution"]) and all(re.fullmatch(r"[0-9A-Za-z_]{1,20}", k) for k in keys)
    assert {k: s["mentionee"]["userId"] for k, s in v2["substitution"].items()} == {
        "m1": "Uuser1", "m2": "Uming", "m3": "Uwang", "m4": "Ujie"}
    assert all(s["type"] == "mention" and s["mentionee"]["type"] == "user" for s in v2["substitution"].values())
    assert "quickReply" in v2                                             # quick reply 跟著最後一則
    ready.send("結算 明細")
    assert [m["type"] for m in fake_line.replies[-1]["messages"]] == ["flex"]   # 明細不 @


def test_inactive_member_named_not_mentioned(ready, fake_line):
    ready.send("晚餐 120 全部分")
    ready.send("成員停用 阿傑", user=ADMIN)
    ready.send("結算")
    v2 = fake_line.replies[-1]["messages"][-1]
    assert "阿傑 要轉 MYR 30.00 給 {m1}" in v2["text"] and "m4" not in v2["substitution"]


def test_no_mentions_when_settled_or_disabled(ready, fake_line, monkeypatch, settings):
    ready.send("結算")
    assert [m["type"] for m in fake_line.replies[-1]["messages"]] == ["flex"]     # 大家都結清：沒有 @
    ready.send("晚餐 120 全部分")
    with ready.db() as conn:                       # M4d：結算後 @ 是群組設定（啟動時從 .env 補上）
        conn.execute("UPDATE group_settings SET settle_mentions=0")
    ready.send("結算")
    assert [m["type"] for m in fake_line.replies[-1]["messages"]] == ["flex"]


def test_mention_text_escapes_braces_and_caps_lines():
    from app.commands import MAX_MENTION_LINES, transfer_mentions
    from app.db import connect  # noqa: F401
    import sqlite3

    class D:
        currency = "MYR"
        transfers = [(9, 1, 100)] * (MAX_MENTION_LINES + 2)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE members (member_id, group_id, line_user_id, active, kind, registered, caretaker_id)")
    conn.execute("INSERT INTO members VALUES (1, 'g', 'Uabc', 1, 'line', 1, NULL), (9, 'g', 'x', 1, 'line', 1, NULL)")
    m = transfer_mentions(conn, "g", [D()], {1: "Remus", 9: "{怪}名"})
    assert m["type"] == "textV2" and m["text"].startswith("{{怪}}名 要轉 MYR 1.00 給 {m1}")
    assert m["text"].count("\n") == MAX_MENTION_LINES and "還有 2 筆" in m["text"]
