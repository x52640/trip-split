"""VM-08 記帳當下加人——規則路徑（virtual-members §5.4-F、B 表、D 第三種結果、§5.12、§8.2「記帳當下」規則路徑）。

名單（ready）：m1 Remus(Uuser1) m2 阿明(Uming) m3 小王(Uwang) m4 阿傑(Ujie)；名單已確認、人數設定 4。
FakeExtractor 沒給文字結果 → 模型失敗、走規則備援；讀圖沒給結果 → 每張一張 MYR 86.40 的收據。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime

import pytest

from app import inline_add
from app.text_parser import parse_entry
from tests.conftest import ADMIN, GROUP, cmd_event, image_at, intent, post_events

from .test_flex import postback_event
from .test_vm_add import acts, member, shares, sql

T0 = 1_700_000_000_000
MIN = 60_000


@pytest.fixture
def settings(settings, request):
    if "flex_on" in request.node.name:                 # 測試名稱含 flex_on → 回覆用卡片
        settings = dataclasses.replace(settings, settle_flex=True)
    return settings


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


def token(bot, user="Uuser1", kind=inline_add.RULE_KIND) -> str | None:
    return bot.choice_token(user, kind=kind)


def press(bot, opt: str, user="Uuser1", tok: str | None = None) -> str:
    tok = tok or token(bot)
    assert tok is not None
    return bot.press(f"cmd=choice&id={tok}&opt={opt}", user=user)


def labels(bot) -> list[str]:
    return [label for label, _ in acts(bot)]


def entries(bot) -> list:
    return bot.rows("SELECT * FROM expenses WHERE group_id=? AND status='active' ORDER BY seq_no", (GROUP,))


def virtuals(bot) -> list:
    return bot.rows("SELECT * FROM members WHERE group_id=? AND kind='virtual' ORDER BY member_id", (GROUP,))


def payload(bot, tok: str) -> dict:
    return json.loads(bot.rows("SELECT payload FROM pending_choices WHERE choice_id=?", (tok,))[0][0])


def upload(bot, mid: str, user="Uuser1", ts=T0):
    post_events(bot.client, [image_at(f"I{mid}", mid, user=user, ts=ts)])
    bot.drain()


def linked(bot) -> dict:
    return {r[0]: r[1] for r in bot.rows(
        "SELECT i.message_id, e.seq_no FROM images i LEFT JOIN expenses e USING (expense_id)")}


def _ms(y, mo, d, h, mi) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp() * 1000)


# ---- 零候選出卡；B 表的列 ----

def test_zero_candidates_card_and_join_together(ready):
    out = ready.send("晚餐 2000 奶奶付")
    assert out.splitlines()[:3] == ["名單上沒有「奶奶」", "你說：晚餐 2000 奶奶付", "這筆寫的是全部分。奶奶也一起分嗎？"]
    assert labels(ready) == ["一起分（之後全部分也算奶奶）", "只付錢（之後指定奶奶才算）", "取消"]
    for word in ("虛擬", "代加入", "她", "他"):
        assert word not in out
    assert virtuals(ready) == [] and entries(ready) == []
    out = press(ready, "all")
    g = member(ready, "奶奶")
    assert g["kind"] == "virtual" and g["in_default"] == 1 and g["caretaker_id"] == ready.member_id("Remus")
    [e] = entries(ready)
    assert e["payer_member_id"] == g["member_id"]
    assert shares(ready) == {"奶奶": 40000, "Remus": 40000, "阿明": 40000, "小王": 40000, "阿傑": 40000}
    assert "👪 奶奶已加入，由你負責；之後全部分是 5 人" in out


def test_row4_pay_only(ready):
    ready.send("晚餐 2000 奶奶付")
    press(ready, "named")
    assert member(ready, "奶奶")["in_default"] == 0
    assert shares(ready) == {"Remus": 50000, "阿明": 50000, "小王": 50000, "阿傑": 50000}


def test_row2_named_list_has_her(ready):
    out = ready.send("晚餐 1000 我跟奶奶分")
    assert "這筆奶奶有分（照你寫的）。" in out
    assert labels(ready) == ["加入奶奶（之後全部分也算）", "加入奶奶（只在指定時才算）", "取消"]
    press(ready, "named")
    assert shares(ready) == {"Remus": 50000, "奶奶": 50000}


def test_row3_excluded_is_her(ready):
    out = ready.send("晚餐 1600 除了奶奶 分")
    assert "這筆奶奶不分（照你寫的）。" in out
    assert labels(ready)[:2] == ["加入奶奶（之後全部分也算）", "加入奶奶（只在指定時才算）"]
    press(ready, "all")
    assert member(ready, "奶奶")["in_default"] == 1
    assert shares(ready) == {"Remus": 40000, "阿明": 40000, "小王": 40000, "阿傑": 40000}


def test_row4_excluded_is_someone_else(ready):
    out = ready.send("晚餐 1500 奶奶付 除了阿明")
    assert "這筆寫的是全部分。奶奶也一起分嗎？" in out
    press(ready, "all")
    assert shares(ready) == {"奶奶": 37500, "Remus": 37500, "小王": 37500, "阿傑": 37500}


def test_row5_named_list_without_her(ready):
    out = ready.send("晚餐 1000 奶奶付 我跟阿明分")
    assert "這筆奶奶不分，分的人照你寫的：你、阿明。" in out
    press(ready, "all")
    assert shares(ready) == {"Remus": 50000, "阿明": 50000}
    assert entries(ready)[0]["payer_member_id"] == member(ready, "奶奶")["member_id"]


def test_count_off_without_candidates_is_text(ready):
    out = ready.send("晚餐 1200 奶奶付 6人分")
    assert out == "名單目前 4 人，「6人分」對不上，請直接寫名字"
    assert token(ready) is None and virtuals(ready) == []


def test_count_off_with_candidate_only_asks_who(ready):
    out = ready.send("晚餐 1200 阿名付 6人分")
    assert "你是指誰？" in out
    assert "阿明" in labels(ready) and labels(ready)[-1] == "取消"
    assert not any("加入" in label or "分" in label for label in labels(ready))   # 不出加入按鈕


def test_count_same_text_path(ready):
    out = ready.send("晚餐 2000 奶奶付 4人分")
    assert "這筆是現在這 4 人分，奶奶不分" in out
    assert labels(ready) == ["加入奶奶（只在指定時才算）", "取消"]


# ---- 引用收據＋「奶奶付 4 人分」 ----

def test_quote_count_same_only_named(ready, fake_extractor):
    upload(ready, "501")
    out = ready.send("奶奶付 4人分", quoted="501")
    assert "這筆是現在這 4 人分，奶奶不分" in out
    assert labels(ready) == ["加入奶奶（只在指定時才算）", "取消"]
    assert fake_extractor.calls == []                                # 出卡前不讀圖
    press(ready, "named")
    g = member(ready, "奶奶")
    assert g["in_default"] == 0
    [e] = entries(ready)
    assert e["payer_member_id"] == g["member_id"]
    assert set(shares(ready)) == {"Remus", "阿明", "小王", "阿傑"}
    assert linked(ready) == {"501": 1}


def test_quote_count_plus_one_only_together(bot, fake_extractor):
    bot.setup_roster(names=(("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王")), confirm=False)
    sql(bot, "UPDATE groups SET roster_ready=1")
    bot.n = 100
    upload(bot, "501")
    out = bot.send("奶奶付 4人分", quoted="501")
    assert "這筆 4 人分，含奶奶" in out
    assert labels(bot) == ["加入奶奶（之後全部分也算）", "取消"]
    press(bot, "all")
    assert member(bot, "奶奶")["in_default"] == 1
    assert set(shares(bot)) == {"奶奶", "Remus", "阿明", "小王"}


# ---- 選圖在出卡前 ----

def test_no_image_no_card(ready, fake_extractor):
    upload(ready, "501")
    out = ready.send("記最近 2 張 奶奶付 全部分")
    assert "跟「2 張」對不上" in out
    assert token(ready) is None and virtuals(ready) == [] and fake_extractor.calls == []


def test_quoted_taken_before_card_no_card(ready):
    upload(ready, "501")
    ready.send("全部分", quoted="501")
    out = ready.send("奶奶付 全部分", quoted="501")
    assert out.startswith("這張圖已記為 #1")
    assert token(ready) is None


def test_lookback_no_image_hands_to_model(ready, fake_extractor):
    """回找圖片找不到、句子不只分攤子句 → 有文字備援 → 交給模型路徑，不出規則路徑的卡。"""
    fake_extractor.text_results = [intent("chat")]
    ready.send("晚餐 奶奶付 全部分")
    assert len(fake_extractor.text_calls) == 1
    assert token(ready) is None and virtuals(ready) == []


def test_lookback_latest_taken_after_card_not_switched(ready, fake_extractor):
    """時間窗裡先後兩張收據，出卡後最新那張被別人引用記走 → 按加入回「這張圖已記為 #N」、不改記較早那張。"""
    upload(ready, "501", ts=T0)
    upload(ready, "502", ts=T0 + MIN)
    ready.send("奶奶付 全部分", ts=T0 + 2 * MIN)
    assert payload(ready, token(ready))["images"] == ["502"]
    ready.send("全部分", user="Uming", quoted="502", ts=T0 + 3 * MIN)
    assert linked(ready) == {"501": None, "502": 1}
    out = press(ready, "all")
    assert "這張圖已記為 #1" in out and out.startswith("奶奶已加入；這筆還沒記")
    assert linked(ready) == {"501": None, "502": 1} and len(entries(ready)) == 1
    assert "接著記這筆" in labels(ready)


def test_pinned_image_purged_after_card_not_recorded(ready, fake_extractor):
    """出卡後存下的那張圖過了暫存時間被清掉 → 按加入不讀圖、不記，請他重新傳圖（不改記別張）。"""
    upload(ready, "501", ts=T0)
    ready.send("奶奶付 全部分", ts=T0 + MIN)
    assert payload(ready, token(ready))["images"] == ["501"]
    db = ready.client.app_state.worker.db
    with db.write() as conn:
        conn.execute("UPDATE images SET purged_at='2026-01-01T00:00:00Z' WHERE message_id='501'")
    out = press(ready, "all")
    assert "這張圖已過暫存時間被清除" in out and out.startswith("奶奶已加入；這筆還沒記")
    assert entries(ready) == []


def test_image_sent_after_card_not_used(ready, fake_extractor):
    upload(ready, "501", ts=T0)
    ready.send("奶奶付 全部分", ts=T0 + MIN)
    upload(ready, "502", ts=T0 + 2 * MIN)
    press(ready, "all")
    assert [p.name for p in fake_extractor.calls[-1]["images"]] == ["501.jpg"]
    assert linked(ready) == {"501": 1, "502": None}


def test_recent_two_one_taken_whole_entry_not_recorded(ready, fake_extractor):
    upload(ready, "501", ts=T0)
    upload(ready, "502", ts=T0 + MIN)
    ready.send("記最近 2 張 奶奶付 全部分", ts=T0 + 2 * MIN)
    assert payload(ready, token(ready))["images"] == ["501", "502"]
    ready.send("全部分", user="Uming", quoted="501", ts=T0 + 3 * MIN)
    out = press(ready, "all")
    assert "這張圖已記為 #1" in out
    assert linked(ready) == {"501": 1, "502": None} and len(entries(ready)) == 1


def test_recent_two_taken_during_extraction_whole_entry_not_recorded(ready, fake_extractor):
    """重跑讀圖期間其中一張被記走 → 寫入時整批不記（不少記一張）。"""
    from app.ledger import NewExpense, create_expense
    upload(ready, "501", ts=T0)
    upload(ready, "502", ts=T0 + MIN)
    ready.send("記最近 2 張 奶奶付 全部分", ts=T0 + 2 * MIN)
    db = ready.client.app_state.worker.db

    def steal(images):
        with db.write() as conn:
            mid = ready.member_id("阿明")
            eid = conn.execute("SELECT webhook_event_id FROM event_jobs LIMIT 1").fetchone()[0]
            create_expense(conn, GROUP, eid, "Uming",
                           NewExpense(mid, [mid], 100, "MYR", "2026-01-01", "image", 0, image_message_id="501"), 12)
        from tests.conftest import receipt, result
        return result(*(receipt(idx=i) for i in range(len(images))))
    fake_extractor.results = [steal]
    out = press(ready, "all")
    assert "這張圖已記為 #1" in out
    assert linked(ready) == {"501": 1, "502": None} and len(entries(ready)) == 1


# ---- 名字被別人先加、被真人拿走；只有發問的人能按；重按只一筆 ----

def test_name_added_by_other_first_no_rerun(ready):
    ready.send("晚餐 2000 奶奶付")
    tok = token(ready)
    ready.add_family("奶奶", user="Uming")
    out = press(ready, "named", tok=tok)
    assert out.startswith("奶奶剛剛已經由阿明加入（之後全部分算奶奶）。")
    assert labels(ready) == ["照現在的名單記這筆", "取消"]
    assert entries(ready) == [] and member(ready, "奶奶")["in_default"] == 1   # 設定不被改
    press(ready, "now")
    [e] = entries(ready)
    assert e["payer_member_id"] == member(ready, "奶奶")["member_id"]
    assert set(shares(ready)) == {"奶奶", "Remus", "阿明", "小王", "阿傑"}
    assert len(virtuals(ready)) == 1


def test_name_taken_by_real_person(ready):
    ready.send("晚餐 2000 奶奶付")
    tok = token(ready)
    ready.send("我是 奶奶", user="Ugma")
    out = press(ready, "all", tok=tok)
    assert "這個名字剛剛有人用了" in out
    assert virtuals(ready) == [] and entries(ready) == []


def test_only_asker_can_press(ready):
    ready.send("晚餐 2000 奶奶付")
    tok = token(ready)
    assert press(ready, "all", user="Uming", tok=tok) == inline_add.ONLY_ASKER
    assert press(ready, "all", user=ADMIN, tok=tok) == inline_add.ONLY_ASKER
    assert virtuals(ready) == [] and entries(ready) == []


def test_repress_and_double_events_one_entry(ready):
    ready.send("晚餐 2000 奶奶付")
    tok = token(ready)
    data = f"cmd=choice&id={tok}&opt=all"
    post_events(ready.client, [postback_event("dbl-1", data), postback_event("dbl-2", data)])
    ready.drain()
    assert ready.press(data) == inline_add.DONE
    assert len(virtuals(ready)) == 1 and len(entries(ready)) == 1


def test_not_recorded_then_continue_once(bot):
    bot.setup_roster(confirm=False)
    bot.n = 100
    bot.send("晚餐 2000 奶奶付")
    out = press(bot, "all")
    assert out.startswith("奶奶已加入；這筆還沒記：名單尚未確認")
    assert labels(bot) == ["接著記這筆", "取消這筆"] and entries(bot) == []
    go = token(bot, kind=inline_add.GO_KIND)
    assert payload(bot, go)["rule"] is True
    assert press(bot, "go", user="Uming", tok=go) == inline_add.ONLY_ASKER
    sql(bot, "UPDATE groups SET roster_ready=1")
    sql(bot, "UPDATE group_settings SET expected_members=5")
    press(bot, "go", tok=go)
    assert set(shares(bot)) == {"奶奶", "Remus", "阿明", "小王", "阿傑"}
    assert press(bot, "go", tok=go) == inline_add.DONE
    assert len(entries(bot)) == 1


def test_restart_after_stage_one_resumes_same_event(ready):
    ready.send("晚餐 2000 奶奶付")
    tok = token(ready)
    worker = ready.client.app_state.worker

    async def crash(*a, **k):                                        # 第一段提交後、第二段之前停掉
        return None
    worker._run_rule_rerun = crash
    post_events(ready.client, [postback_event("rs-1", f"cmd=choice&id={tok}&opt=all")])
    ready.drain()
    assert member(ready, "奶奶") is not None and entries(ready) == []
    del worker._run_rule_rerun
    assert worker.recover()["requeued"] == 1
    ready.drain()
    assert len(entries(ready)) == 1 and len(virtuals(ready)) == 1
    assert "已經處理過了" not in ready.line.texts()[-1]


# ---- 一句多個不認識的名字、候選、日期 ----

def test_two_unknown_names_one_at_a_time(ready):
    out = ready.send("晚餐 1000 奶奶付 我跟小美分")
    assert out.startswith("名單上沒有「奶奶」") and "這筆奶奶不分，分的人照你寫的：你、小美。" in out
    out = press(ready, "named")
    assert "名單上沒有「小美」" in out and "👪 奶奶已加入" in out and entries(ready) == []
    press(ready, "named")
    [e] = entries(ready)
    assert e["payer_member_id"] == member(ready, "奶奶")["member_id"]
    assert shares(ready) == {"Remus": 50000, "小美": 50000}


def test_two_unknown_names_keep_first_images(ready, fake_extractor):
    upload(ready, "501", ts=T0)
    ready.send("奶奶付 我跟小美分", quoted="501", ts=T0 + MIN)
    upload(ready, "502", ts=T0 + 2 * MIN)
    press(ready, "named")
    assert payload(ready, token(ready))["images"] == ["501"]
    press(ready, "named")
    assert linked(ready) == {"501": 1, "502": None}


def test_candidate_button_reruns_with_name(ready):
    out = ready.send("晚餐 120 阿名付 全部分")
    assert "是名單上的「阿明」" in labels(ready)
    assert out.startswith("名單上沒有「阿名」")
    opt = next(o for o, label in payload(ready, token(ready))["options"] if label == "是名單上的「阿明」")
    press(ready, opt)
    assert entries(ready)[0]["payer_member_id"] == ready.member_id("阿明")
    assert virtuals(ready) == []


def test_past_midnight_uses_said_time(ready):
    post_events(ready.client, [cmd_event("late", "昨天晚餐 2000 奶奶付", ts=_ms(2026, 12, 19, 15, 50))])
    ready.drain()
    ev = postback_event("late-press", f"cmd=choice&id={token(ready)}&opt=all")
    ev["timestamp"] = _ms(2026, 12, 19, 16, 10)
    post_events(ready.client, [ev])
    ready.drain()
    [e] = entries(ready)
    assert e["occurred_on"] == "2026-12-18"


# ---- ISS-0002：一串名字裡有不認識的名字 ----

def test_iss0002_parser_keeps_unknown_in_list():
    names = ["remus", "阿明", "小王", "阿傑"]
    p = parse_entry("午餐 600 Remus 阿明 小王 阿傑 路人 分", names, date(2026, 12, 20))
    assert p.split.kind == "list" and [w.value for w in p.split.people][-1] == "路人"
    assert p.description == "午餐"
    p = parse_entry("午餐 600 Remus 阿明 分", names, date(2026, 12, 20))
    assert [w.value for w in p.split.people] == ["Remus", "阿明"] and p.description == "午餐"
    assert parse_entry("除了他以外都醉了 400 分", names, date(2026, 12, 20)).split.kind == "default"


def test_iss0002_rule_fallback_asks_instead_of_all(ready):
    out = ready.send("午餐 600 Remus 阿明 小王 路人 分")
    assert out.startswith("名單上沒有「路人」") and "這筆路人有分（照你寫的）。" in out
    assert entries(ready) == []


def test_quoted_image_still_downloading_waits_then_card(ready, fake_extractor):
    """要用的圖還在下載：照舊在時限內等，下載好才出卡、存圖片編號。"""
    import threading
    import time
    from datetime import timedelta

    from app.db import utc_iso
    from tests.conftest import JPEG
    path = ready.client.app_state.settings.images_dir / "777.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    now = utc_iso()
    with ready.db() as conn:
        conn.execute(
            "INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
            "first_received_at, deadline_at, state, updated_at) VALUES "
            "('IMG', ?, 'message.image', ?, ?, ?, ?, 'processing', ?)",
            (GROUP, '{"message": {"id": "777"}, "source": {"userId": "Uuser1"}}', now, now,
             utc_iso(datetime.now(UTC) + timedelta(seconds=40)), now))

    def finish_download():
        time.sleep(0.4)
        path.write_bytes(JPEG)
        with ready.db() as conn:
            conn.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, "
                         "event_at, received_at) VALUES ('777', ?, 'Uuser1', ?, 'image/jpeg', ?, ?)",
                         (GROUP, str(path), now, now))
            conn.execute("UPDATE event_jobs SET state='completed' WHERE webhook_event_id='IMG'")

    t = threading.Thread(target=finish_download)
    t.start()
    out = ready.send("奶奶付 全部分", quoted="777")
    t.join()
    assert out.startswith("名單上沒有「奶奶」")
    assert payload(ready, token(ready))["images"] == ["777"]
    press(ready, "all")
    assert linked(ready)["777"] == 1


def test_join_and_not_recorded_cards_flex_on(bot):
    from .test_flex import valid
    bot.setup_roster(confirm=False)
    bot.n = 100
    bot.send("晚餐 2000 奶奶付")
    for m in bot.line.replies[-1]["messages"]:
        valid(m)
    out = press(bot, "all")
    assert "這筆還沒記" in out and set(labels(bot)) == {"接著記這筆", "取消這筆"}
    sql(bot, "UPDATE groups SET roster_ready=1")
    sql(bot, "UPDATE group_settings SET expected_members=5")
    press(bot, "go", tok=token(bot, kind=inline_add.GO_KIND))
    assert len(entries(bot)) == 1
    for m in bot.line.replies[-1]["messages"]:
        valid(m)


def test_join_records_with_notice_flex_on(ready):
    from .test_flex import valid
    ready.send("晚餐 2000 奶奶付")
    out = press(ready, "all")
    msgs = ready.line.replies[-1]["messages"]
    for m in msgs:
        valid(m)
    assert "👪 奶奶已加入，由你負責" in json.dumps(msgs[0], ensure_ascii=False)
    assert ("奶奶的設定", f"cmd=vm_card&m={member(ready, '奶奶')['member_id']}") in acts(ready)
    assert out


# ---- Codex 第 1 輪 ----

def test_recent_two_taken_during_extraction_other_needs_currency_not_partial(ready, fake_extractor):
    """[P1] 讀圖期間其中一張被記走、那張又要問幣別（沒進 planned）→ 另一張也不能入帳（整批不記、不出題）。"""
    from app.ledger import NewExpense, create_expense
    from tests.conftest import receipt, result
    upload(ready, "501", ts=T0)
    upload(ready, "502", ts=T0 + MIN)
    ready.send("記最近 2 張 奶奶付 全部分", ts=T0 + 2 * MIN)
    db = ready.client.app_state.worker.db

    def steal(images):
        with db.write() as conn:
            eid = conn.execute("SELECT webhook_event_id FROM event_jobs LIMIT 1").fetchone()[0]
            mid = ready.member_id("阿明")
            create_expense(conn, GROUP, eid, "Uming",
                           NewExpense(mid, [mid], 100, "MYR", "2026-01-01", "image", 0, image_message_id="501"), 12)
        return result(receipt(idx=0, currency=None), receipt(idx=1))
    fake_extractor.results = [steal]
    out = press(ready, "all")
    assert "這張圖已記為 #1" in out and out.startswith("奶奶已加入；這筆還沒記")
    assert linked(ready) == {"501": 1, "502": None} and len(entries(ready)) == 1
    assert token(ready, kind="currency") is None


def test_not_a_receipt_after_join_keeps_continue(ready, fake_extractor):
    """[P2] 加入後讀圖判定不是收據（一筆都沒記、回覆沒有 error）→ 仍要〔接著記這筆〕，題目留著。"""
    from tests.conftest import receipt, result
    upload(ready, "501")
    ready.send("奶奶付 全部分", quoted="501")
    fake_extractor.results = [result(receipt(is_receipt=False, total=None))]
    out = press(ready, "all")
    assert out.startswith("奶奶已加入；這筆還沒記") and entries(ready) == []
    assert "接著記這筆" in labels(ready)
    go = token(ready, kind=inline_add.GO_KIND)
    assert go is not None
    press(ready, "go", tok=go)                                        # 再讀一次（預設是收據）→ 記好
    assert len(entries(ready)) == 1


def test_restart_between_next_card_and_reply_resends_card(ready, monkeypatch):
    """[P3] 一句兩個新名字：第二段建了下一張卡、還沒結束事件就重啟 → 同一個按鈕事件重跑時重新送那張卡，
    不回「已經處理過了」。"""
    from app.context import JobClosed
    import sys
    plan_mod = sys.modules["app.entries.plan"]
    ready.send("晚餐 1000 奶奶付 我跟小美分")
    tok = token(ready)
    real = plan_mod.member_choice
    calls = []

    def crash_after(*a, **k):
        reply = real(*a, **k)
        if not calls:
            calls.append(1)
            raise JobClosed("x")                                      # 建了題目、事件沒結束（像重啟）
        return reply
    monkeypatch.setattr(plan_mod, "member_choice", crash_after)
    post_events(ready.client, [postback_event("rs-2", f"cmd=choice&id={tok}&opt=named")])
    ready.drain()
    assert member(ready, "奶奶") is not None
    assert ready.client.app_state.worker.recover()["requeued"] == 1
    ready.drain()
    out = ready.line.texts()[-1]
    assert "名單上沒有「小美」" in out and "已經處理過了" not in out
    assert len(ready.rows("SELECT 1 FROM pending_choices WHERE kind='member' AND state='open'")) == 1
    press(ready, "named")
    assert shares(ready) == {"Remus": 50000, "小美": 50000}


def test_restart_between_currency_card_and_reply_model_path(ready, fake_extractor, monkeypatch):
    """[P3] 模型路徑同一個機制：第二段出幣別題後、結束事件前重啟 → 重跑時重新出幣別題。"""
    from app import entries as entries_mod
    from app.context import JobClosed
    from tests.test_vm_inline_add import GRANDMA
    fake_extractor.text_results.append(GRANDMA)
    ready.send("晚餐 $2000 奶奶付")
    tok = token(ready, kind=inline_add.KIND)
    real = entries_mod.currency_choice
    calls = []

    def crash_after(*a, **k):
        reply = real(*a, **k)
        if not calls:
            calls.append(1)
            raise JobClosed("x")
        return reply
    monkeypatch.setattr(entries_mod, "currency_choice", crash_after)
    post_events(ready.client, [postback_event("rs-3", f"cmd=choice&id={tok}&opt=all")])
    ready.drain()
    assert ready.client.app_state.worker.recover()["requeued"] == 1
    ready.drain()
    out = ready.line.texts()[-1]
    assert "幣別" in out and "已經處理過了" not in out
    assert token(ready, kind="currency") is not None


def test_background_read_error_after_join_replies_with_continue(ready, fake_extractor):
    """[P4] 第二段背景讀圖丟出意外例外 → 按鈕事件也要回「奶奶已加入；這筆還沒記：處理失敗…」＋〔接著記這筆〕。"""
    upload(ready, "501")
    ready.send("奶奶付 全部分", quoted="501")
    fake_extractor.results = [RuntimeError("boom")]
    n = len(ready.line.replies)
    out = press(ready, "all")
    assert len(ready.line.replies) == n + 1
    assert out.startswith("奶奶已加入；這筆還沒記：處理失敗")
    assert "接著記這筆" in labels(ready) and entries(ready) == []
    press(ready, "go", tok=token(ready, kind=inline_add.GO_KIND))
    assert len(entries(ready)) == 1


# ---- Codex 第 2 輪 ----

def test_chinese_amount_not_taken_as_short_name():
    """[P1] 「兩百」這類像金額的詞不算名單上沒有的短名字：留在金額那段（amount_hint），交給模型、不回找圖片。"""
    names = ["remus", "阿明", "小王", "阿傑"]
    today = date(2026, 12, 20)
    p = parse_entry("午餐 阿明 小王 兩百 分", names, today)
    assert p.amount_hint is True and p.split.kind == "default"
    assert "兩百" not in [w.value for w in p.split.people]
    p = parse_entry("晚餐 300 除了一千二", names, today)                # 「除了」分支一樣不吃像金額的詞
    assert p.split is None
    p = parse_entry("Remus 阿明 路人 分", names, today)                # ISS-0002 照舊：短名字當人
    assert [w.value for w in p.split.people] == ["Remus", "阿明", "路人"]


def test_restart_then_rerun_chat_keeps_continue_open(ready, fake_extractor, monkeypatch):
    """[P2] 第二段出了下一題、結束事件前重啟；同一事件重跑時改成一般聊天（沒出題、沒入帳）→〔接著記這筆〕照舊開著，
    上一次那張沒送出的題作廢。"""
    import sys

    from app.context import JobClosed
    plan_mod = sys.modules["app.entries.plan"]
    ready.send("晚餐 1000 奶奶付 我跟小美分")
    tok = token(ready)
    real = plan_mod.member_choice

    def crash_once(*a, **k):
        reply = real(*a, **k)
        monkeypatch.setattr(plan_mod, "member_choice", real)
        raise JobClosed("x")                                          # 建了題目、事件沒結束（像重啟）
    monkeypatch.setattr(plan_mod, "member_choice", crash_once)
    post_events(ready.client, [postback_event("rs-chat", f"cmd=choice&id={tok}&opt=named")])
    ready.drain()
    [go] = ready.rows("SELECT choice_id, state FROM pending_choices WHERE kind=?", (inline_add.GO_KIND,))
    assert go["state"] == "open"
    fake_extractor.text_results.append(intent("chat"))   # 重跑時模型改成一般聊天
    assert ready.client.app_state.worker.recover()["requeued"] == 1
    ready.drain()
    assert entries(ready) == []
    assert ready.rows("SELECT state FROM pending_choices WHERE choice_id=?", (go["choice_id"],))[0][0] == "open"
    assert ready.rows("SELECT 1 FROM pending_choices WHERE kind='member' AND state='open'") == []


def test_restart_then_rerun_asks_again_closes_continue_once(ready, monkeypatch):
    """[P2] 同上，重跑照樣出題 →〔接著記這筆〕關掉，只留一張有效的下一題。"""
    import sys

    from app.context import JobClosed
    plan_mod = sys.modules["app.entries.plan"]
    ready.send("晚餐 1000 奶奶付 我跟小美分")
    tok = token(ready)
    real = plan_mod.member_choice

    def crash_once(*a, **k):
        reply = real(*a, **k)
        monkeypatch.setattr(plan_mod, "member_choice", real)
        raise JobClosed("x")
    monkeypatch.setattr(plan_mod, "member_choice", crash_once)
    post_events(ready.client, [postback_event("rs-ask", f"cmd=choice&id={tok}&opt=named")])
    ready.drain()
    assert ready.client.app_state.worker.recover()["requeued"] == 1
    ready.drain()
    assert [r[0] for r in ready.rows("SELECT state FROM pending_choices WHERE kind=?", (inline_add.GO_KIND,))] == ["done"]
    assert len(ready.rows("SELECT 1 FROM pending_choices WHERE kind='member' AND state='open'")) == 1


def test_stage_two_out_of_time_still_replies_joined(ready, monkeypatch):
    """[P3] 第一段已提交（人已加入）、第二段開始時剩餘時間不夠 → 照逾時回「已加入；這筆還沒記」＋〔接著記這筆〕，
    不是一聲不吭。"""
    worker = ready.client.app_state.worker
    ready.send("晚餐 2000 奶奶付")
    reserve = worker.settings.reply_reserve_sec
    monkeypatch.setattr(worker, "_remaining",
                        lambda job: reserve if inline_add.RULE_RESUME.get() is not None else float("inf"))
    n = len(ready.line.replies)
    out = press(ready, "all")
    assert len(ready.line.replies) == n + 1
    assert out.startswith("奶奶已加入；這筆還沒記：處理逾時") and entries(ready) == []
    assert "接著記這筆" in labels(ready)


def test_restart_then_rerun_without_question_model_path(ready, fake_extractor, monkeypatch):
    """[P2] 模型路徑共用同一段：第二段出幣別題後重啟，重跑這次沒出題也沒入帳 →〔接著記這筆〕照舊開著。"""
    from app import entries as entries_mod
    from app.context import JobClosed, Reply
    from tests.test_vm_inline_add import GRANDMA
    fake_extractor.text_results.append(GRANDMA)
    ready.send("晚餐 $2000 奶奶付")
    tok = token(ready, kind=inline_add.KIND)
    real = entries_mod.currency_choice

    def crash_once(*a, **k):
        real(*a, **k)
        monkeypatch.setattr(entries_mod, "currency_choice", lambda *a, **k: Reply(["還沒記"], {}))
        raise JobClosed("x")
    monkeypatch.setattr(entries_mod, "currency_choice", crash_once)
    post_events(ready.client, [postback_event("rs-4", f"cmd=choice&id={tok}&opt=all")])
    ready.drain()
    assert ready.client.app_state.worker.recover()["requeued"] == 1
    ready.drain()
    assert entries(ready) == []
    assert [r[0] for r in ready.rows("SELECT state FROM pending_choices WHERE kind=?", (inline_add.GO_KIND,))] \
        == ["open"]
    assert token(ready, kind="currency") is None


def test_restart_resume_leaves_other_events_question(ready):
    """[P2] restart_resume 只清本事件的記號：另一個按鈕事件同時在跑、剛出的題不能被這邊作廢。"""
    from app.context import RESUME_NEXT_BY, RESUME_NEXT_CHOICE, restart_resume
    with ready.db() as conn:
        for cid, pl in (("go1", {RESUME_NEXT_BY: "evA", RESUME_NEXT_CHOICE: "q1"}), ("q1", {})):
            conn.execute("INSERT INTO pending_choices (choice_id, group_id, user_id, kind, payload, created_at, "
                         "expires_at) VALUES (?, ?, 'Uuser1', 'x', ?, '2026-01-01T00:00:00Z', '2999-01-01T00:00:00Z')",
                         (cid, GROUP, json.dumps(pl)))
        restart_resume(conn, "go1", "evB")
    assert payload(ready, "go1")[RESUME_NEXT_BY] == "evA"
    assert ready.rows("SELECT state FROM pending_choices WHERE choice_id='q1'")[0][0] == "open"


# ---- Codex 第 3 輪 ----

def _crash_after_next_question(ready, monkeypatch, exc):
    """第二段出了下一題（已提交）之後出錯：回「已加入；這筆還沒記」＋〔接著記這筆〕。回傳那張沒送出的題目編號。"""
    import sys
    plan_mod = sys.modules["app.entries.plan"]
    ready.send("晚餐 1000 奶奶付 我跟小美分")
    tok = token(ready)
    real = plan_mod.member_choice

    def crash_once(*a, **k):
        real(*a, **k)
        monkeypatch.setattr(plan_mod, "member_choice", real)
        raise exc
    monkeypatch.setattr(plan_mod, "member_choice", crash_once)
    post_events(ready.client, [postback_event("r3-fail", f"cmd=choice&id={tok}&opt=named")])
    ready.drain()


def test_stage_two_error_cancels_unsent_next_question(ready, monkeypatch):
    """[P2] 第二段出了下一題、送出前出錯 → 那張沒送出的題作廢（不然之後打字回答還會對到它、再記一筆），
    〔接著記這筆〕照舊開著。"""
    _crash_after_next_question(ready, monkeypatch, RuntimeError("boom"))
    assert [r[0] for r in ready.rows("SELECT state FROM pending_choices WHERE kind=?", (inline_add.GO_KIND,))] == ["open"]
    assert ready.rows("SELECT 1 FROM pending_choices WHERE kind='member' AND state='open'") == []


def test_cancel_this_entry_cancels_unsent_next_question(ready, monkeypatch):
    """[P2] 〔取消這筆〕也作廢第二段出了但沒送出的下一題（重啟後還沒重跑就按取消）。"""
    from app.context import JobClosed
    _crash_after_next_question(ready, monkeypatch, JobClosed("x"))     # 題目留著、事件沒結束（像重啟）
    assert len(ready.rows("SELECT 1 FROM pending_choices WHERE kind='member' AND state='open'")) == 1
    press(ready, "cancel", tok=token(ready, kind=inline_add.GO_KIND))
    assert ready.rows("SELECT 1 FROM pending_choices WHERE kind='member' AND state='open'") == []
    assert entries(ready) == []
