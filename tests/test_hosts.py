"""群組管理者（2026-12-16）：權限以群組為準、邀請連結、群組裡申請→核准→啟用、拒絕、撤銷、後台 API、
未啟用群組不存訊息內容、擁有者行程只給擁有者的群組、migration v16、CLI。"""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app import group_conf, hosts, liff
from app.config import Settings
from app.db import MIGRATIONS, Database, connect, migrate
from app.fx_rates import FxClient
from app.line_client import LineClient
from app.main import create_app

from .conftest import ADMIN, GROUP, intent, post_events, text_event
from .test_m4d import TS, Tapper, pb_event, quick

LEDGER_ID = "2001234567-Ledger01"
CHANNEL = "1234567890"
FRIEND, AMY, STRANGER, FRIEND2 = "Ufriend", "Uamy", "Ustranger", "Ufriend2"
FG = "Cfriend-group"          # 朋友的群組
NG = "Cnew-group2"
STATIC = Path(__file__).resolve().parent.parent / "app" / "static" / "liff"


class FakeVerifier:
    """LIFF ID token → (userId, 名字)；不認得 → 例外（＝LINE 驗證沒過）。"""
    users = {"tok-admin": (ADMIN, "Remus"), "tok-friend": (FRIEND, "小明"), "tok-amy": (AMY, ""),
             "tok-stranger": (STRANGER, "陌生人"), "tok-friend2": (FRIEND2, "")}

    async def identity(self, id_token: str):
        if id_token not in self.users:
            raise liff.VerifyError("bad")
        return self.users[id_token]

    async def __call__(self, id_token: str) -> str:
        return (await self.identity(id_token))[0]


@pytest.fixture
def settings(settings, request):
    if "ledger_off" in request.node.name:
        return settings
    return dataclasses.replace(settings, liff_ledger_id=LEDGER_ID, line_login_channel_id=CHANNEL)


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx):
    def _make():
        return create_app(settings, LineClient("test-token", transport=httpx.MockTransport(fake_line.handler)),
                          start_worker=False, extractor=fake_extractor,
                          fx=FxClient(transport=httpx.MockTransport(fake_fx.handler)), liff_verifier=FakeVerifier())
    return _make


@pytest.fixture
def tap(bot):
    return Tapper(bot)


def admin(bot, action="list", token="tok-admin", **kw):
    return bot.client.post("/liff/api/admin", json={"idToken": token, "action": action, **kw})


def approve_directly(bot, uid=FRIEND, name="小明"):
    with bot.db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        hosts._upsert_host(conn, uid, name)
        conn.execute("COMMIT")


def gconf(bot, group):
    rows = bot.rows("SELECT * FROM group_settings WHERE group_id=?", (group,))
    return rows[0] if rows else None


def friend_group(bot, tap, uid=FRIEND, group=FG, members=(("Ufriend", "小明"), ("Uamy", "Amy"), ("Ubob", "Bob"))):
    """已核准的朋友在自己的群組按啟用、走完精靈、大家登記。"""
    approve_directly(bot, uid)
    assert "要在這個群組啟用記帳嗎？" in bot.send("哈囉", user=uid, group=group)
    out = tap("cmd=setup&step=enable", user=uid, group=group)
    assert "已啟用記帳" in out
    tap("cmd=setup&step=country&v=TW&w=1", user=uid, group=group)
    tap("cmd=setup&step=dates_skip&w=1", user=uid, group=group)
    tap(f"cmd=setup&step=members&v={len(members)}&w=1", user=uid, group=group)
    for u, n in members:
        bot.send(f"我是 {n}", user=u, group=group)


# ---- migration ----

def test_migration_v15_to_v16_keeps_groups(tmp_path):
    path = tmp_path / "ledger.db"
    conn = connect(path)
    for step in MIGRATIONS[:15]:
        if callable(step):
            step(conn)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
    conn.execute("PRAGMA user_version = 15")
    conn.execute("INSERT INTO groups (group_id, created_at) VALUES ('Cold', 'x')")
    conn.execute("INSERT INTO group_settings (group_id, enabled, co_admin_user_ids, updated_at) "
                 "VALUES ('Cold', 1, '[\"Uco\"]', 'x')")
    conn.close()
    assert migrate(path) == len(MIGRATIONS)
    with connect(path) as c:
        row = c.execute("SELECT enabled, owner_user_id, co_admin_user_ids FROM group_settings").fetchone()
        assert tuple(row) == (1, None, '["Uco"]')
        for t in ("hosts", "host_requests", "host_invites", "host_audit"):
            assert c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0
        s = Settings("sec", "tok", frozenset(), tmp_path, admin_user_ids=frozenset({ADMIN}))
        conf = group_conf.load(c, "Cold", s)
        assert conf.owner_user_id is None and not conf.owner_active
        gs = group_conf.apply(s, conf)
        assert gs.group_owner_user_id == ""                                   # 舊群組＝擁有者的
    assert migrate(path) == len(MIGRATIONS)


# ---- 權限矩陣 ----

def test_permission_matrix(bot, tap):
    """擁有者／群組管理者（自己的群組、別人的群組）／一般成員／共同管理員。"""
    bot.setup_roster()                                    # 擁有者的舊群組 GROUP
    friend_group(bot, tap)
    row = gconf(bot, FG)
    assert row["enabled"] == 1 and row["owner_user_id"] == FRIEND and row["currency"] == "TWD"
    # 群組管理者在自己的群組：名單確認、匯率、成員停用、設定修改、共同管理員、學到的
    # 人到齊時名單已自動確認（新手引導），所以這裡是「早已確認」；重點是群組管理者有權限下這個指令
    assert "確認" in bot.send("名單確認", user=FRIEND, group=FG) and "只有" not in bot.line.texts()[-1]
    assert "1 MYR = 7.05 TWD" in bot.send("匯率 MYR 7.05", user=FRIEND, group=FG)   # 台幣群組沒有外幣帳：要寫幣別（§5.3.3）
    bot.send("設定", user=FRIEND, group=FG)
    data = [a["data"] for a in quick(bot.line)]
    assert "cmd=setup&step=coadmin" in data and "cmd=setup&step=stop" in data and "cmd=setup&step=disable" not in data
    amy = bot.rows("SELECT member_id FROM members WHERE group_id=? AND line_user_id=?", (FG, AMY))[0][0]
    assert "設為共同管理員" in tap(f"cmd=setup&step=coadmin_toggle&m={amy}", user=FRIEND, group=FG)
    assert "學到的說法" in bot.send("學到的", user=FRIEND, group=FG) or "還沒有" in bot.line.texts()[-1]
    # 共同管理員：能改設定、不能指派／停用
    assert "人數：3 人" in tap("cmd=setup&step=members&v=3", user=AMY, group=FG)
    assert "只有管理員本人" in tap("cmd=setup&step=disable", user=AMY, group=FG)
    # 一般成員
    assert "只有管理員" in bot.send("匯率 8", user="Ubob", group=FG)
    assert "只有管理員或共同管理員" in tap("cmd=setup&step=members&v=4", user="Ubob", group=FG)
    # 群組管理者在別人的群組（擁有者的舊群組）：什麼都不是
    bot.send("我是 小明", user=FRIEND)
    assert "只有管理員" in bot.send("匯率 9", user=FRIEND)
    assert "只有管理員本人" in tap("cmd=setup&step=coadmin", user=FRIEND, group=GROUP)
    assert "只有管理員或共同管理員" in tap("cmd=setup&step=members&v=4", user=FRIEND, group=GROUP)
    # 擁有者在朋友的群組仍是管理員
    assert "1 MYR = 7.5 TWD" in bot.send("匯率 MYR 7.5", user=ADMIN, group=FG)
    assert "確定停用" in tap("cmd=setup&step=disable", user=ADMIN, group=FG)
    # 共同管理員清單不列群組管理者本人
    tap("cmd=setup&step=coadmin", user=FRIEND, group=FG)
    labels = [a["label"] for a in quick(bot.line) if "coadmin_toggle" in a.get("data", "")]
    assert labels and not any("小明" in x for x in labels)


def test_group_admin_can_edit_others_entries_only_in_own_group(bot, tap):
    friend_group(bot, tap)
    bot.send("名單確認", user=FRIEND, group=FG)
    bot.send("午餐 300 全部分", user=AMY, group=FG)
    assert "500" in bot.send("改 #1 金額 500", user=FRIEND, group=FG)
    assert "只有" in bot.send("改 #1 金額 600", user="Ubob", group=FG)


def test_owner_only_commands(bot, tap):
    """後台、卡片檢查、給我測試數據：只有擁有者；群組管理者、共同管理員都不行。"""
    friend_group(bot, tap)
    assert bot.send("後台", user=FRIEND, group=FG) == hosts.OWNER_ONLY
    out = bot.send("後台", user=ADMIN, group=FG)
    assert f"https://liff.line.me/{LEDGER_ID}/admin" in out
    def last_result():
        return bot.rows("SELECT result_json FROM event_jobs ORDER BY rowid DESC LIMIT 1")[0][0] or ""
    bot.send("卡片檢查", user=FRIEND, group=FG)
    assert "card_check" not in last_result()
    bot.send("給我測試數據", user=FRIEND, group=FG)
    assert "假資料" not in bot.line.texts()[-1]
    bot.send("卡片檢查", user=ADMIN, group=FG)
    assert "card_check" in last_result()


def test_admin_card_flex_has_only_button(bot, tap, monkeypatch, settings):
    monkeypatch.setattr(bot.client.app_state.worker, "settings", dataclasses.replace(settings, settle_flex=True))
    bot.setup_roster()
    bot.send("後台", user=ADMIN)
    msg = bot.line.replies[-1]["messages"][0]
    assert msg["type"] == "flex"
    btn = msg["contents"]["footer"]["contents"][0]["action"]
    assert btn == {"type": "uri", "label": "🛠 開啟後台", "uri": f"https://liff.line.me/{LEDGER_ID}/admin"}


def test_admin_entry_ledger_off(bot):
    bot.setup_roster()
    assert "LIFF_LEDGER_ID" in bot.send("後台", user=ADMIN)


def test_approved_host_cannot_take_other_groups(bot, tap):
    friend_group(bot, tap)
    approve_directly(bot, FRIEND2, "阿華")
    tap("cmd=setup&step=disable_yes", user=FRIEND, group=FG)
    assert gconf(bot, FG)["enabled"] == 0
    assert hosts.OTHER_OWNER in tap("cmd=setup&step=enable", user=FRIEND2, group=FG)    # 別人的群組
    # 擁有者的舊群組停用後，群組管理者也不能接手
    bot.setup_roster()
    tap("cmd=setup&step=disable_yes", user=ADMIN, group=GROUP)
    assert hosts.OTHER_OWNER in tap("cmd=setup&step=enable", user=FRIEND2, group=GROUP)
    assert gconf(bot, GROUP)["owner_user_id"] is None
    # 自己的群組可以重新啟用；擁有者也可以（管理者不變）
    assert "已啟用記帳" in tap("cmd=setup&step=enable", user=FRIEND, group=FG)
    tap("cmd=setup&step=disable_yes", user=FRIEND, group=FG)
    assert "已啟用記帳" in tap("cmd=setup&step=enable", user=ADMIN, group=FG)
    assert gconf(bot, FG)["owner_user_id"] == FRIEND


# ---- 未啟用群組：join 卡、申請、不存內容 ----

def test_join_event_replies_card_and_stores_no_content(bot, fake_line):
    post_events(bot.client, [
        {"type": "join", "timestamp": TS, "webhookEventId": "J1", "replyToken": "rt-J1",
         "source": {"type": "group", "groupId": NG}},
        text_event("J2", "我的身分證字號是 A123", mention_self=True, group=NG, user=STRANGER),
        text_event("J3", "沒 @ 的秘密", group=NG, user=STRANGER),
    ])
    bot.drain()
    out = bot.line.texts()
    assert len(out) == 2 and all("要在這個群組啟用記帳嗎？" in t and "擁有者核准" in t for t in out)
    actions = [a["data"] for a in quick(bot.line)]
    assert actions == ["cmd=setup&step=enable", "cmd=setup&step=leave"]
    raw = json.dumps([dict(r) for r in bot.rows("SELECT * FROM event_jobs WHERE group_id=?", (NG,))],
                     ensure_ascii=False)
    assert "A123" not in raw and "秘密" not in raw
    assert gconf(bot, NG) is None                    # 陌生人 @我 不建 group_settings
    assert bot.rows("SELECT COUNT(*) FROM members WHERE group_id=?", (NG,))[0][0] == 0


def test_apply_then_approve_then_enable(bot, tap, fake_line):
    fake_line.profiles[STRANGER] = "小美"
    fake_line.group_names[NG] = "家族旅遊群"
    bot.send("嗨", user=STRANGER, group=NG)
    out = tap("cmd=setup&step=enable", user=STRANGER, group=NG)
    assert "已送出申請（小美）" in out and gconf(bot, NG) is None
    req = bot.rows("SELECT * FROM host_requests")[0]
    assert (req["display_name"], req["group_name"], req["state"]) == ("小美", "家族旅遊群", "pending")
    calls = (fake_line.profile_calls, fake_line.summary_calls)
    assert "已經送出申請" in tap("cmd=setup&step=enable", user=STRANGER, group=NG)
    assert (fake_line.profile_calls, fake_line.summary_calls) == calls          # 重按不再打 LINE API
    assert len(bot.rows("SELECT * FROM host_requests")) == 1
    # 後台看得到、核准
    d = admin(bot).json()
    assert d["requests"] == [{"id": req["request_id"], "name": "小美", "group": "家族旅遊群", "at": req["created_at"]}]
    d = admin(bot, "approve", id=req["request_id"]).json()
    assert "已核准 小美" in d["message"] and d["requests"] == []
    assert d["hosts"][0]["name"] == "小美" and d["hosts"][0]["status"] == "approved"
    assert "已經處理過" in admin(bot, "approve", id=req["request_id"]).json()["message"]    # 重放：不重複
    # 再按一次啟用 → 直接啟用、成為群組管理者
    out = tap("cmd=setup&step=enable", user=STRANGER, group=NG)
    assert "已啟用記帳" in out and gconf(bot, NG)["owner_user_id"] == STRANGER
    assert bot.rows("SELECT name FROM groups WHERE group_id=?", (NG,))[0][0] == "家族旅遊群"
    d = admin(bot).json()
    assert d["hosts"][0]["groups"] == [{"name": "家族旅遊群", "enabled": True, "suspended": False}]
    actions = [r["action"] for r in bot.rows("SELECT action FROM host_audit ORDER BY id")]
    assert actions == ["request", "approve", "enable"]


def test_reject_and_dedupe_and_cap(bot, tap, monkeypatch):
    tap("cmd=setup&step=enable", user=STRANGER, group=NG)
    rid = bot.rows("SELECT request_id FROM host_requests")[0][0]
    assert "這個群組已經有人" in tap("cmd=setup&step=enable", user=AMY, group=NG)          # 同一群組
    assert "另一個群組" in tap("cmd=setup&step=enable", user=STRANGER, group="Cg3")       # 同一人
    assert "已拒絕" in admin(bot, "reject", id=rid).json()["message"]
    assert "沒有核准" in tap("cmd=setup&step=enable", user=STRANGER, group=NG)
    assert bot.rows("SELECT state FROM host_requests")[0][0] == "rejected"
    monkeypatch.setattr(hosts, "MAX_PENDING", 2)
    assert "已送出申請" in tap("cmd=setup&step=enable", user="Ua1", group="Cg4")
    assert "已送出申請" in tap("cmd=setup&step=enable", user="Ua2", group="Cg5")
    assert "太多" in tap("cmd=setup&step=enable", user="Ua3", group="Cg6")
    assert len(bot.rows("SELECT * FROM host_requests WHERE state='pending'")) == 2
    assert not bot.rows("SELECT * FROM group_settings WHERE enabled=1 AND group_id<>?", (GROUP,))


def test_stranger_can_leave_unenabled_group_with_confirm(bot, tap, fake_line):
    assert "確定要我退出" in tap("cmd=setup&step=leave", user=STRANGER, group=NG)
    assert fake_line.leaves == []
    assert "我先離開了" in tap("cmd=setup&step=leave_yes", user=STRANGER, group=NG)
    assert fake_line.leaves == [NG]
    # 已啟用群組：一般成員不能叫我退出
    bot.setup_roster()
    assert "只有管理員本人" in tap("cmd=setup&step=leave_yes", user="Uming", group=GROUP)


def test_non_enable_steps_ignored_for_strangers(bot, tap):
    assert tap("cmd=setup&step=members&v=4", user=STRANGER, group=NG) == ""
    assert tap("cmd=setup&step=coadmin", user=STRANGER, group=NG) == ""


# ---- 撤銷 ----

def test_revoke_disables_groups_and_blocks_new(bot, tap):
    friend_group(bot, tap)
    bot.send("名單確認", user=FRIEND, group=FG)
    bot.send("午餐 300 全部分", user=AMY, group=FG)
    hid = admin(bot).json()["hosts"][0]["id"]
    d = admin(bot, "revoke", id=hid).json()
    assert "停用了 1 個群組" in d["message"] and d["hosts"][0]["status"] == "revoked"
    assert gconf(bot, FG)["enabled"] == 0
    assert bot.rows("SELECT COUNT(*) FROM expenses WHERE group_id=?", (FG,))[0][0] == 1      # 帳本保留
    n = len(bot.line.replies)
    post_events(bot.client, [text_event("R1", "結算", mention_self=True, group=FG, user=AMY)])
    bot.drain()
    assert len(bot.line.replies) == n + 1 and "結算" not in bot.line.texts()[-1].split("\n")[0]
    # 不能再啟用（變成申請）；不能用管理權限
    assert "已送出申請" in tap("cmd=setup&step=enable", user=FRIEND, group=FG)
    assert gconf(bot, FG)["enabled"] == 0
    assert "已經撤銷" in admin(bot, "revoke", id=hid).json()["message"]
    # 重新核准 → 他回群組按啟用就恢復
    assert "已重新核准" in admin(bot, "restore", id=hid).json()["message"]
    assert "已啟用記帳" in tap("cmd=setup&step=enable", user=FRIEND, group=FG)
    assert gconf(bot, FG)["enabled"] == 1


def test_revoked_owner_loses_group_admin_even_if_enabled(bot, tap):
    """撤銷後即使群組被擁有者重新啟用，原群組管理者也不再有管理權限（owner_active 看 hosts）。"""
    friend_group(bot, tap)
    hid = admin(bot).json()["hosts"][0]["id"]
    admin(bot, "revoke", id=hid)
    tap("cmd=setup&step=enable", user=ADMIN, group=FG)
    assert gconf(bot, FG)["enabled"] == 1 and gconf(bot, FG)["owner_user_id"] == FRIEND
    assert "只有管理員" in bot.send("匯率 8", user=FRIEND, group=FG)


# ---- 邀請連結 ----

def invite_token(url: str) -> str:
    u = urlparse(url)
    assert u.netloc == "liff.line.me" and u.path == f"/{LEDGER_ID}/invite"
    return parse_qs(u.query)["i"][0]


def redeem(bot, token, id_token="tok-friend"):
    return bot.client.post("/liff/api/invite", json={"i": token, "idToken": id_token})


def test_invite_flow(bot, tap, fake_line):
    fake_line.bot_display_name, fake_line.bot_basic_id = "記帳小幫手", "@123abcd"
    d = admin(bot, "invite", note="給小明", req="req-00000001").json()
    url = d["invite"]["url"]
    assert d["ok"] and d["invites"][0]["note"] == "給小明" and d["invites"][0]["url"] == url
    again = admin(bot, "invite", note="給小明", req="req-00000001").json()            # 重送同一個 req
    assert again["invite"]["id"] == d["invite"]["id"] and len(again["invites"]) == 1
    tok = invite_token(url)
    # 擁有者自己打開：不用掉
    r = redeem(bot, tok, "tok-admin")
    assert r.status_code == 200 and r.json()["status"] == "owner"
    # 驗證沒過 → 401；竄改 → 403
    assert redeem(bot, tok, "tok-fake").status_code == 401
    assert redeem(bot, tok[:-2] + ("AA" if tok[-2:] != "AA" else "BB")).status_code == 403
    assert redeem(bot, liff.make_token(bot.client.app_state.settings, "x" * 22, purpose="ledger")).status_code == 403
    # 朋友打開 → 核准
    r = redeem(bot, tok)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["status"] == "approved" and body["botName"] == "記帳小幫手"
    assert body["addFriendUrl"] == "https://line.me/R/ti/p/%40123abcd"
    assert FRIEND not in r.text
    host = bot.rows("SELECT * FROM hosts")[0]
    assert (host["line_user_id"], host["display_name"], host["note"], host["status"]) == (FRIEND, "小明", "給小明",
                                                                                        "approved")
    # 同一人再開：already；別人用同一條：409
    assert redeem(bot, tok).json()["status"] == "already"
    r = redeem(bot, tok, "tok-amy")
    assert r.status_code == 409 and "用過" in r.json()["error"]
    assert admin(bot).json()["invites"] == []
    # 朋友在自己的群組直接啟用
    assert "已啟用記帳" in tap("cmd=setup&step=enable", user=FRIEND, group=FG)
    actions = [r["action"] for r in bot.rows("SELECT action FROM host_audit ORDER BY id")]
    assert actions == ["invite", "invite_accept", "enable"]


def test_invite_expired_and_cancelled(bot, monkeypatch):
    d = admin(bot, "invite", req="req-00000002").json()
    tok = invite_token(d["invite"]["url"])
    real = hosts.now_ts()
    monkeypatch.setattr(hosts, "now_ts", lambda: real + hosts.INVITE_TTL_SEC + 10)
    import time as _time
    monkeypatch.setattr(_time, "time", lambda: real + hosts.INVITE_TTL_SEC + 10)
    assert redeem(bot, tok).status_code == 403                                         # 過期
    monkeypatch.undo()
    d = admin(bot, "invite", req="req-00000003").json()
    tok2 = invite_token(d["invite"]["url"])
    assert "已作廢" in admin(bot, "invite_cancel", id=d["invite"]["id"]).json()["message"]
    assert redeem(bot, tok2).status_code == 403
    assert not bot.rows("SELECT * FROM hosts")


def test_invite_cap(bot, monkeypatch):
    monkeypatch.setattr(hosts, "MAX_ACTIVE_INVITES", 2)
    for i in range(2):
        assert admin(bot, "invite", req=f"req-cap-000{i}").json()["ok"]
    d = admin(bot, "invite", req="req-cap-0009").json()
    assert d["ok"] is False and "作廢" in d["message"] and len(d["invites"]) == 2


def test_invite_reapproves_revoked_host(bot, tap):
    approve_directly(bot)
    hid = bot.rows("SELECT host_id FROM hosts")[0][0]
    admin(bot, "revoke", id=hid)
    tok = invite_token(admin(bot, "invite", req="req-00000004").json()["invite"]["url"])
    assert redeem(bot, tok).json()["status"] == "approved"
    assert bot.rows("SELECT status FROM hosts")[0][0] == "approved"


# ---- 後台 API ----

def test_admin_api_requires_owner(bot):
    assert admin(bot, token="tok-friend").status_code == 403
    assert admin(bot, token="tok-nope").status_code == 401
    assert bot.client.post("/liff/api/admin", json={"action": "list"}).status_code == 400
    assert admin(bot, action="drop_tables").status_code == 400
    assert admin(bot, "approve", id="1; DROP").status_code == 400
    r = admin(bot)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert set(r.json()) >= {"requests", "hosts", "invites"}
    assert bot.client.post("/liff/api/admin", content=b"x" * 5000,
                           headers={"content-type": "application/json"}).status_code == 413


def test_admin_api_hides_user_ids(bot, tap):
    friend_group(bot, tap)
    tap("cmd=setup&step=enable", user=STRANGER, group=NG)
    admin(bot, "invite", req="req-00000005")
    text = admin(bot).text
    for uid in (FRIEND, STRANGER, ADMIN, FG, NG):
        assert uid not in text


def test_pages_served(bot):
    for path in ("/liff/ledger/admin", "/liff/ledger/invite"):
        r = bot.client.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and LEDGER_ID in r.text
    for path in ("/liff/admin.js", "/liff/invite.js"):
        r = bot.client.get(path)
        assert r.status_code == 200 and ".innerHTML" not in r.text and "localStorage" not in r.text


def test_pages_ledger_off_404(client):
    for path in ("/liff/ledger/admin", "/liff/ledger/invite", "/liff/admin.js", "/liff/invite.js"):
        assert client.get(path).status_code == 404
    assert client.post("/liff/api/admin", json={"idToken": "x", "action": "list"}).status_code == 404
    assert client.post("/liff/api/invite", json={"idToken": "x", "i": "y"}).status_code == 404


# ---- CLI ----

def test_cli_approve_and_invite(bot, tap, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("hosts_cli", Path(__file__).resolve().parent.parent / "scripts" /
                                                  "hosts.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    tap("cmd=setup&step=enable", user=STRANGER, group=NG)
    s = bot.client.app_state.settings
    rid = bot.rows("SELECT request_id FROM host_requests")[0][0]
    assert cli.main(["approve", str(rid)], settings=s) == 0
    out = capsys.readouterr().out
    assert "已核准" in out and STRANGER not in out
    assert cli.main(["invite", "--note", "給阿姨"], settings=s) == 0
    out = capsys.readouterr().out
    assert f"https://liff.line.me/{LEDGER_ID}/invite?i=" in out and "給阿姨" in out
    hid = bot.rows("SELECT host_id FROM hosts")[0][0]
    assert cli.main(["revoke", str(hid)], settings=s) == 0
    assert bot.rows("SELECT actor FROM host_audit WHERE action='revoke'")[0][0] == "cli"


# ---- 群組數上限（v17）----

def migrate_to(path, n):
    conn = connect(path)
    for step in MIGRATIONS[:n]:
        if callable(step):
            step(conn)
        else:
            for stmt in step.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
    conn.execute(f"PRAGMA user_version = {n}")
    return conn


def test_migration_v16_to_v17_defaults_limit_3(tmp_path):
    path = tmp_path / "ledger.db"
    conn = migrate_to(path, 16)
    conn.execute("INSERT INTO hosts (line_user_id, status, created_at, updated_at) VALUES ('Ua','approved','x','x')")
    conn.execute("INSERT INTO hosts (line_user_id, status, created_at, updated_at) VALUES ('Ub','revoked','x','x')")
    conn.execute("INSERT INTO host_invites (nonce, created_at, expires_at) VALUES ('n1','x',9999999999)")
    conn.close()
    assert migrate(path) == len(MIGRATIONS)
    with connect(path) as c:
        assert [r[0] for r in c.execute("SELECT max_groups FROM hosts")] == [3, 3]
        assert c.execute("SELECT max_groups FROM host_invites").fetchone()[0] == 3
        for bad in (0, 11):
            with pytest.raises(Exception):
                c.execute("UPDATE hosts SET max_groups=? WHERE line_user_id='Ua'", (bad,))
    assert migrate(path) == len(MIGRATIONS)


def enable(tap, group, user=FRIEND):
    return tap("cmd=setup&step=enable", user=user, group=group)


def host_json(bot, name="小明"):
    return next(h for h in admin(bot).json()["hosts"] if h["name"] == name)


def test_invite_carries_limit(bot, tap):
    d = admin(bot, "invite", note="給小明", req="req-lim-0001", max_groups=2).json()
    assert d["ok"] and "最多 2 個群組" in d["message"] and d["invites"][0]["max_groups"] == 2
    assert admin(bot, "invite", req="req-lim-0002").json()["invites"][0]["max_groups"] == 3     # 沒帶＝預設 3
    assert d["limits"]["default_max_groups"] == 3 and (d["limits"]["max_groups_min"], d["limits"]["max_groups_max"]) == (1, 10)
    r = redeem(bot, invite_token(d["invite"]["url"])).json()
    assert r["status"] == "approved" and "最多同時 2 個群組" in r["message"]
    assert bot.rows("SELECT max_groups FROM hosts")[0][0] == 2
    h = host_json(bot)
    assert (h["active"], h["max_groups"]) == (0, 2)
    assert "已啟用記帳" in enable(tap, "Cl1") and "已啟用記帳" in enable(tap, "Cl2")
    out = enable(tap, "Cl3")
    assert out == hosts.LIMIT_REACHED.format(n=2, limit=2) and gconf(bot, "Cl3") is None
    assert "達到上限（2 個）" in out and "聯絡擁有者" in out and "停用記帳" in out
    assert (host_json(bot)["active"], host_json(bot)["max_groups"]) == (2, 2)
    detail = json.loads(bot.rows("SELECT detail_json FROM host_audit WHERE action='invite_accept'")[0][0])
    assert detail["max_groups"] == 2


def test_approve_uses_default_limit(bot, tap):
    enable(tap, NG, user=STRANGER)
    rid = bot.rows("SELECT request_id FROM host_requests")[0][0]
    d = admin(bot, "approve", id=rid).json()
    assert "最多 3 個群組" in d["message"] and d["hosts"][0]["max_groups"] == 3
    for g in (NG, "Ca1", "Ca2"):
        assert "已啟用記帳" in enable(tap, g, user=STRANGER)
    assert "達到上限（3 個）" in enable(tap, "Ca3", user=STRANGER)


def test_disable_one_frees_slot_and_reenable_counts(bot, tap):
    approve_directly(bot)
    hid = bot.rows("SELECT host_id FROM hosts")[0][0]
    assert admin(bot, "set_limit", id=hid, max_groups=2).json()["ok"]
    enable(tap, "Cd1")
    enable(tap, "Cd2")
    assert "達到上限" in enable(tap, "Cd3")
    tap("cmd=setup&step=disable_yes", user=FRIEND, group="Cd1")
    assert gconf(bot, "Cd1")["enabled"] == 0
    assert "已啟用記帳" in enable(tap, "Cd3")                       # 停用一個 → 空出名額
    assert "達到上限" in enable(tap, "Cd1")                         # 重新啟用自己的舊群組也算
    assert gconf(bot, "Cd1")["enabled"] == 0
    # 達上限時在未啟用群組按其他按鈕：仍顯示啟用卡（再按啟用才說明上限），不靜默
    assert "還沒啟用記帳" in tap("cmd=setup&step=members&v=4", user=FRIEND, group="Cd1")


def test_lower_limit_keeps_existing_groups(bot, tap):
    approve_directly(bot)
    hid = bot.rows("SELECT host_id FROM hosts")[0][0]
    for g in ("Cw1", "Cw2", "Cw3"):
        enable(tap, g)
    d = admin(bot, "set_limit", id=hid, max_groups=1).json()
    assert d["ok"] and "已把 小明 的上限改成 1 個群組" in d["message"]
    assert "有 3 個群組啟用中" in d["message"] and "不會被停用" in d["message"]
    assert all(gconf(bot, g)["enabled"] == 1 for g in ("Cw1", "Cw2", "Cw3"))
    assert (d["hosts"][0]["active"], d["hosts"][0]["max_groups"]) == (3, 1)
    assert "有 3 個群組在記帳，達到上限（1 個）" in enable(tap, "Cw4")
    assert "這個群組已經啟用了" in enable(tap, "Cw2")                          # 既有群組照常是啟用中、他仍是管理者
    # 同一個值重送：不變、不多寫紀錄
    n = len(bot.rows("SELECT * FROM host_audit WHERE action='set_limit'"))
    again = admin(bot, "set_limit", id=hid, max_groups=1).json()
    assert "本來就是 1 個群組" in again["message"]
    assert len(bot.rows("SELECT * FROM host_audit WHERE action='set_limit'")) == n == 1
    detail = json.loads(bot.rows("SELECT detail_json, actor FROM host_audit WHERE action='set_limit'")[0][0])
    assert detail == {"before": 3, "after": 1}
    # 調高 → 可以再啟用
    admin(bot, "set_limit", id=hid, max_groups=4)
    assert "已啟用記帳" in enable(tap, "Cw4")
    assert admin(bot, "set_limit", id=999, max_groups=2).json()["ok"] is False


def test_owner_not_limited(bot, tap):
    approve_directly(bot, ADMIN, "Remus")                  # 就算擁有者剛好也在 hosts 裡、上限 1
    with bot.db() as conn:
        conn.execute("UPDATE hosts SET max_groups=1")
    for i in range(5):
        assert "已啟用記帳" in enable(tap, f"Co{i}", user=ADMIN)


def test_limit_api_validation(bot):
    approve_directly(bot)
    hid = bot.rows("SELECT host_id FROM hosts")[0][0]
    for bad in ("3", 0, 11, -1, True, 2.5, None, [3]):
        r = admin(bot, "invite", req="req-bad-0001", max_groups=bad)
        assert r.status_code == 400 and "1–10" in r.json()["error"], bad
        r = admin(bot, "set_limit", id=hid, max_groups=bad)
        assert r.status_code == 400 and r.headers["cache-control"] == "no-store", bad
    assert admin(bot, "set_limit", max_groups=2).status_code == 400                     # 沒有 id
    assert admin(bot, "set_limit", id="x", max_groups=2).status_code == 400
    assert admin(bot, "set_limit", token="tok-friend", id=hid, max_groups=9).status_code == 403
    assert admin(bot, "set_limit", token="tok-nope", id=hid, max_groups=9).status_code == 401
    assert not bot.rows("SELECT * FROM host_invites")
    assert bot.rows("SELECT max_groups FROM hosts")[0][0] == 3
    r = admin(bot, "set_limit", id=hid, max_groups=10)
    assert r.status_code == 200 and r.json()["hosts"][0]["max_groups"] == 10 and FRIEND not in r.text


def test_cli_limits(bot, tap, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("hosts_cli", Path(__file__).resolve().parent.parent / "scripts" /
                                                  "hosts.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    s = bot.client.app_state.settings
    assert cli.main(["invite", "--note", "給阿姨", "--max-groups", "5"], settings=s) == 0
    out = capsys.readouterr().out
    assert "最多 5 個群組" in out and bot.rows("SELECT max_groups FROM host_invites")[0][0] == 5
    with pytest.raises(SystemExit):
        cli.main(["invite", "--max-groups", "11"], settings=s)
    capsys.readouterr()
    approve_directly(bot)
    enable(tap, "Cc1")
    hid = bot.rows("SELECT host_id FROM hosts")[0][0]
    assert cli.main(["limit", str(hid), "7"], settings=s) == 0
    out = capsys.readouterr().out
    assert "上限改成 7 個群組" in out and "群組 1／7" in out and FRIEND not in out
    assert bot.rows("SELECT actor FROM host_audit WHERE action='set_limit'")[0][0] == "cli"
    with pytest.raises(SystemExit):
        cli.main(["limit", str(hid), "0"], settings=s)


# ---- 前端純函式（node）----

@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_admin_js_pure_functions():
    script = """
      const a = require(process.argv[1]); const i = require(process.argv[2]);
      console.log(JSON.stringify({
        g0: a.groupSummary([]), g: a.groupSummary([{name: "A", enabled: true}, {name: "B", enabled: false}]),
        w: a.revokeWarning({name: "小明", groups: [{name: "A", enabled: true}]}),
        l: a.limitLine({active: 2, max_groups: 3}), n0: a.overLimitNote({active: 1, max_groups: 3}),
        n1: a.overLimitNote({active: 3, max_groups: 3}), n2: a.overLimitNote({active: 4, max_groups: 2}),
        t1: i.inviteToken("?i=abc"), t2: i.inviteToken("?liff.state=%2Finvite%3Fi%3Dxyz"), t3: i.inviteToken("")}));
    """
    out = json.loads(subprocess.run(["node", "-e", script, str(STATIC / "admin.js"), str(STATIC / "invite.js")],
                                    capture_output=True, text=True, check=True).stdout)
    assert out["g0"] == "還沒啟用任何群組" and out["g"] == "啟用中：A；已停用：B"
    assert "1 個群組會停用記帳" in out["w"]
    assert out["l"] == "群組 2／3（啟用中／上限）" and out["n0"] == "" and "已達上限" in out["n1"]
    assert "不會停用" in out["n2"] and "少於 2 個" in out["n2"]
    assert (out["t1"], out["t2"], out["t3"]) == ("abc", "xyz", None)


def _admin_js(expr: str, data=None):
    """在 node 裡載入 admin.js（匯出的純函式放在 a、測試資料放在 D），回傳 expr 的 JSON 結果。"""
    script = ("const a = require(process.argv[1]); const D = JSON.parse(process.argv[2]); "
              "console.log(JSON.stringify(" + expr + "));")
    out = subprocess.run(["node", "-e", script, str(STATIC / "admin.js"), json.dumps(data)], capture_output=True,
                         text=True, check=True)
    return json.loads(out.stdout)


def _n(calls=0, image=0, text=0, fx=0, tokens=0, cache_read=0, tokens_missing=0, cost_usd=0.0, cost_missing=0):
    return dict(calls=calls, image=image, text=text, fx=fx, tokens=tokens, cache_read=cache_read,
                tokens_missing=tokens_missing, cost_usd=cost_usd, cost_missing=cost_missing)


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_admin_js_usage_formatting():
    week = _n(calls=1234, image=1000, text=200, fx=34, tokens=56789, cache_read=1000, cost_usd=1.005,
              cost_missing=2, tokens_missing=1)
    g = {"name": "家族群", "today": _n(calls=3, cost_usd=0.1), "week": week,
         "total": _n(calls=5000, cost_usd=12.345), "opener": {"name": "小美", "note": "給媽媽", "status": "approved"}}
    out = _admin_js("""{
      usd: [a.fmtUsd(0), a.fmtUsd(1.005), a.fmtUsd(0.004), a.fmtUsd(null)],
      twd: [a.fmtTwd(12.345, 32), a.fmtTwd(0.01, 32), a.fmtTwd(100, 32)], money: a.money(2.5, 32),
      line: a.usageLine(D, 32), head: a.periodHead("今天", D.week, 32), sub: a.periodSub(D.week),
      miss: a.missingNote(D.week), miss0: a.missingNote(D.today), miss1: a.missingNote({cost_missing: 0, tokens_missing: 3}),
      op: a.openerText(D.opener), op0: a.openerText({name: "我", note: "", status: "owner"}),
      pg: a.personGroups({gids: ["b", "x"]}, [{gid: "a"}, {gid: "b"}, {gid: "c"}]).map((x) => x.gid),
      pk: [a.personKey({host_id: 3, status: "approved"}), a.personKey({host_id: null, status: "owner"})],
      un: [a.showUnassigned(null), a.showUnassigned({total: {calls: 0}}), a.showUnassigned({total: {calls: 1}})],
      sw: a.suspendWarning(D), swo: a.suspendWarning({name: "我的群", opener: {status: "owner"}}),
      swr: a.suspendWarning({name: "阿凱群", opener: {status: "revoked"}}),
    }""", g)
    assert out["usd"][0] == out["usd"][2] == out["usd"][3] == "$0.00" and out["usd"][1] in ("$1.00", "$1.01")
    assert out["twd"] == ["NT$395", "NT$0", "NT$3,200"] and out["money"] == "$2.50／NT$80"
    assert out["line"] == "今天 3 次・7 天 1,234 次・累計 5,000 次（約 $12.35／NT$395）"
    assert out["head"].startswith("今天 1,234 次・約 $1.0") and out["head"].endswith("／NT$32")
    assert out["sub"] == "讀圖 1,000・文字 200・換匯 34・token 56,789・cache 讀取 1,000"
    assert out["miss"] == "另有 2 次沒有金額；另有 1 次沒有 token 數" and out["miss0"] == ""
    assert out["miss1"] == "另有 3 次沒有 token 數"
    assert out["op"] == "小美（給媽媽）" and out["op0"] == "我"
    assert out["pg"] == ["b"] and out["pk"] == ["h3", "owner"] and out["un"] == [False, False, True]
    sw, swo, swr = out["sw"], out["swo"], out["swr"]
    assert "「家族群」" in sw and "帳本、成員都保留" in sw
    assert "上限內另開新群組" in sw and "要整個人停用請用撤銷" in sw          # 核准中的朋友：可另開、提醒撤銷
    assert "另開" not in swr and "另開" not in swo                                 # 被撤銷的人不能另開；自己的群組不提
    for w in (sw, swo, swr):                                                       # 不承諾恢復＝原狀：寫條件與例外
        assert "直接開回來" in w and "只解除暫停" in w and "機器人還在群組" in w and "回到暫停前" not in w
    assert "管理者沒被撤銷" in sw and "重新核准" in swr and "撤銷" not in swo


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_admin_js_system_status():
    base = {"started_at": "2026-12-18T01:00:00.000Z", "uptime_sec": 93784, "version": "abc123",
            "worker_heartbeat_at": "2026-12-18T02:00:00.000Z",
            "last_backup": {"readable": True, "attempt_at": "2026-12-18T01:00:00.000Z",
                            "local_ok_at": "2026-12-18T01:00:00.000Z", "result": "mirror_warn", "mirror": "warn",
                            "error": "mirror_timeout"},
            "stuck_events": {"count": 2, "oldest_at": "2026-12-18T01:00:00.000Z", "oldest_type": "message"},
            "failed_24h": {"count": 3, "by_code": [{"code": "llm_timeout", "count": 2}, {"code": "unknown", "count": 1}]},
            "llm_mode": {"mode": "routed", "route": {"mode": "api", "retry_at": "2026-12-18T05:00:00.000Z"}},
            "db_size": 5 * 1024 * 1024, "disk_free": 73 * 1024 ** 3, "health_check_at": None,
            "level": "red", "issues": ["stuck_events", "health_check_stale", "failed_events"]}
    out = _admin_js("""{
      up: [a.fmtUptime(93784), a.fmtUptime(3720), a.fmtUptime(300), a.fmtUptime(10), a.fmtUptime(null)],
      bytes: [a.fmtBytes(500), a.fmtBytes(1536), a.fmtBytes(5 * 1024 * 1024), a.fmtBytes(73 * 1024 ** 3), a.fmtBytes(null)],
      line: a.statusLine(D), none: a.statusLine(null), green: a.statusLine(Object.assign({}, D, {level: "green", issues: []})),
      issues: ["worker_stale", "backup_unreadable", "backup_stale", "backup_mirror", "backup_failed", "weird"].map((c) => a.issueText(c, D)),
      hc: a.issueText("health_check_stale", Object.assign({}, D, {health_check_at: "2026-12-18T01:00:00.000Z"})),
      rows: a.systemRows(D),
      backup0: a.backupText({readable: false}),
      llm: [a.llmText({mode: "off"}), a.llmText({mode: "subscription"}), a.llmText({mode: "api"}),
            a.llmText({mode: "routed", route: {mode: "subscription", retry_at: null}}), a.llmText({mode: "routed", route: null}),
            a.llmText({mode: "routed", route: {mode: "api", retry_at: null}})],
      view: [a.wantsSystemView("?view=system"), a.wantsSystemView(""), a.wantsSystemView("?view=other"),
             a.wantsSystemView("?liff.state=%2Fadmin%3Fview%3Dsystem"), a.wantsSystemView("?liff.state=%2Fadmin")],
    }""", base)
    assert out["up"] == ["1 天 2 小時", "1 小時 2 分", "5 分鐘", "不到 1 分鐘", "不明"]
    assert out["bytes"] == ["500 B", "1.5 KB", "5.0 MB", "73 GB", "不明"]
    assert out["line"] == "有 2 件訊息卡住超過 10 分鐘；健康檢查程式還沒跑過；近 24 小時有 3 件訊息處理失敗"
    assert out["none"] == "讀不到系統狀態" and out["green"] == "系統正常"
    assert out["issues"] == ["背景處理（worker）超過 2 分鐘沒動靜", "讀不到備份狀態", "超過 26 小時沒有成功備份",
                             "上次備份的鏡像（第二份）失敗或有警告", "上次備份失敗", "weird"]
    assert out["hc"] == "健康檢查程式超過 15 分鐘沒跑"
    rows = dict(out["rows"])
    assert list(rows) == ["啟動", "版本", "worker 最後心跳", "最後備份", "卡住的訊息", "近 24 小時失敗", "模型路由",
                          "資料庫大小", "磁碟剩餘", "健康檢查最後執行"]
    assert "已運作 1 天 2 小時" in rows["啟動"] and rows["版本"] == "abc123"
    assert "本機成功" in rows["最後備份"] and "鏡像有警告" in rows["最後備份"] and "mirror_timeout" in rows["最後備份"]
    assert rows["卡住的訊息"].startswith("2 件（最舊 ") and "message" in rows["卡住的訊息"]
    assert rows["近 24 小時失敗"] == "3 件：llm_timeout ×2、unknown ×1"
    assert rows["模型路由"].startswith("自動切換中：目前改用 API，") and rows["模型路由"].endswith("試著換回訂閱")
    assert rows["資料庫大小"] == "5.0 MB" and rows["磁碟剩餘"] == "73 GB" and rows["健康檢查最後執行"] == "還沒跑過"
    assert out["backup0"] == "讀不到備份狀態"
    assert out["llm"] == ["讀圖停用", "只用訂閱", "只用 API", "訂閱＋API 自動切換（目前用訂閱）",
                          "訂閱＋API 自動切換（目前用訂閱）", "自動切換中：目前改用 API"]
    assert out["view"] == [True, False, False, True, False]


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_admin_js_group_summary_marks_suspended():
    out = _admin_js('a.groupSummary([{name: "A", enabled: true}, {name: "B", enabled: false, suspended: true}])')
    assert out == "啟用中：A；已停用：B（⏸ 擁有者暫停）"
