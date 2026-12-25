"""scripts/regress_real.py 的離線測試：fixture 格式、事件組裝、結果判斷、比對；LLM 一律用假的，不連網。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from app.extractor import parse_text_intent
from app.worker.events import replace_mentions
from tests.conftest import intent

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("regress_real", ROOT / "scripts" / "regress_real.py")
rr = importlib.util.module_from_spec(_spec)
sys.modules["regress_real"] = rr          # dataclass 需要在 sys.modules 找得到模組
_spec.loader.exec_module(rr)


@pytest.fixture(scope="module")
def cases():
    return rr.load_cases()


def by_id(cases, cid):
    return next(c for c in cases if c["id"] == cid)


# ---- fixture ----

def test_fixture_valid_and_unique(cases):
    assert len(cases) >= 20
    assert len({c["id"] for c in cases}) == len(cases)
    assert all(not rr.validate_case(c) for c in cases)


def test_fixture_has_no_line_user_ids():
    raw = rr.FIXTURE.read_text(encoding="utf-8")
    assert "Uregress" not in raw
    assert not re.search(r"U[0-9a-f]{32}", raw)


def test_fixture_covers_reported_bugs(cases):
    fruit = by_id(cases, "fruit-299-paid-by-mention")["expect"]
    assert (fruit["kind"], fruit["payer"], fruit["participants"]) == ("expense", "Remus", "all")
    assert by_id(cases, "fruit-300-m-helped-pay")["expect"]["payer"] == "帥哥馬克"


def test_validate_catches_mistakes():
    ok = {"id": "x", "text": "午餐 1", "sender": "Remus", "quoted": None, "expect": {"kind": "expense"}}
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "sender": "阿明"})
    assert rr.validate_case({**ok, "expect": {"kind": "boom"}})
    assert rr.validate_case({**ok, "text": "付 ⟦0⟧"})                          # 沒有 mentions
    assert rr.validate_case({**ok, "text": "付 ⟦1⟧", "mentions": ["Remus"]})   # 編號對不上
    assert rr.validate_case({**ok, "expect": {"kind": "expense", "payer": "R"}})
    assert rr.validate_case({**ok, "expect": {"kind": "expense", "participants": "大家"}})
    assert rr.validate_case({**ok, "quoted": "123"})
    assert rr.validate_case({**ok, "note": "U" + "0" * 32})
    assert rr.validate_case({**ok, "skip": ""})
    assert rr.validate_case({**ok, "currency": "MYR"}) == []
    assert rr.validate_case({**ok, "currency": "馬幣"}) and rr.validate_case({**ok, "currency": 1})


# ---- 事件組裝：跟 worker 解析 mention 的結果要一致 ----

@pytest.mark.parametrize("cid", ["fruit-299-paid-by-mention", "repay-cmd-mention", "lunch-120", "dinner-braised-85"])
def test_event_round_trips_through_replace_mentions(cases, cid):
    case = by_id(cases, cid)
    ev = rr.case_event(case)
    msg = ev["message"]
    mentioned, text, uids = replace_mentions(msg["text"], msg.get("mention"))
    assert mentioned is True
    assert text == " ".join(case["text"].split())
    assert uids == [rr.MEMBERS[n].user_id for n in case.get("mentions", [])]
    assert ev["source"]["userId"] == rr.MEMBERS[case["sender"]].user_id


def test_event_without_bot_mention(cases):
    case = by_id(cases, "fruit-no-bot-mention")
    msg = rr.case_event(case)["message"]
    assert msg["text"] == "@Remy Hsiung 水果 299 是 @Remy Hsiung 付款"
    mentioned, text, uids = replace_mentions(msg["text"], msg["mention"])
    assert not mentioned and text == "⟦0⟧ 水果 299 是 ⟦1⟧ 付款" and len(uids) == 2


# ---- 判斷與比對 ----

def obs(**kw):
    base = {"state": "completed", "error_code": None, "result": {}, "entries": [], "choice": None,
            "active": ["Remus", "帥哥馬克"], "names": {1: "Remus", 2: "帥哥馬克"}, "replies": ["ok"]}
    base.update(kw)
    return base


def test_classify_variants():
    exp = {"kind": "expense", "amount": "299.00", "currency": "TWD", "payer": "Remus",
           "participants": ["Remus", "帥哥馬克"], "description": "水果"}
    assert rr.classify(obs(result={"seq_nos": [1]}, entries=[exp]))["kind"] == "expense"
    rep = rr.classify(obs(result={"intent": "repay", "choice": "repay", "choice_id": "t"},
                          choice={"kind": "repay", "payload": {"payer": 2, "payee": 1, "amount_minor": 60100}}))
    assert (rep["kind"], rep["payer"], rep["payee"], rep["amount"], rep["committed"]) == \
        ("repay", "帥哥馬克", "Remus", "601", False)
    card = rr.classify(obs(result={"choice": "command", "choice_id": "t"},
                           choice={"kind": "command", "payload": {"lines": ["我是 Remus", "別名 R"]}}))
    assert card["kind"] == "command_card" and card["command"] == ["register", "alias"]
    assert rr.classify(obs(result={"choice": "clarify", "choice_id": "t"}))["kind"] == "clarify"
    assert rr.classify(obs(result={"intent": "expense", "error": "guardrail"}))["error"] == "guardrail"
    assert rr.classify(obs(result={"command": "settle"}))["kind"] == "settle"
    assert rr.classify(obs(result={"command": "query_view", "view": "personal"}))["view"] == "personal"
    assert rr.classify(obs(result={"command": "members"}))["command"] == "members"
    assert rr.classify(obs(result={"intent": "chat"}))["kind"] == "chat"
    assert rr.classify(obs(result={}, replies=[]))["kind"] == "ignored"
    assert rr.classify(obs(state="failed", error_code="internal_error"))["kind"] == "error"


def test_compare():
    act = {"kind": "expense", "items": [{"amount": "299.00", "currency": "TWD", "payer": "Remus",
                                         "participants": ["Remus", "帥哥馬克"], "description": "水果"}]}
    want = {"kind": "expense", "amount": "299", "currency": "TWD", "payer": "Remus", "participants": "all",
            "description_contains": "水果"}
    assert rr.compare(want, act, ["Remus", "帥哥馬克"]) == []
    assert rr.compare({**want, "payer": "帥哥馬克"}, act)
    assert rr.compare({**want, "amount": "300"}, act)
    assert rr.compare({**want, "participants": ["Remus"]}, act)
    assert rr.compare({**want, "description_contains": "宵夜"}, act)
    assert rr.compare({**want, "count": 2}, act)
    assert rr.compare({"kind": ["chat", "settle"]}, act)
    assert rr.compare({"kind": "command", "command": ["liff_open", "menu"]}, {"kind": "command", "command": "menu"}) == []
    assert rr.compare({"kind": "command_card", "command": "alias"},
                      {"kind": "command_card", "command": ["register", "alias"]}) == []
    rep = {"kind": "repay", "payer": "帥哥馬克", "payee": "Remus", "amount": "150", "committed": False}
    assert rr.compare({"kind": "repay", "amount": "150.00", "payer": "帥哥馬克"}, rep) == []
    assert rr.compare({"kind": "repay", "committed": True}, rep)


def test_shares_expectation():
    """指定金額分攤（§8.4a）：expect.shares 比每人份額（金額寫法不同也算一樣）。"""
    ok = {"id": "x", "text": "午餐 1", "sender": "Remus", "quoted": None,
          "expect": {"kind": "expense", "shares": {"Remus": "100", "帥哥馬克": 180}}}
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "expect": {"kind": "expense", "shares": {"阿明": "100"}}})
    assert rr.validate_case({**ok, "expect": {"kind": "expense", "shares": {"Remus": "abc"}}})
    assert rr.validate_case({**ok, "expect": {"kind": "expense", "shares": []}})
    act = {"kind": "expense", "items": [{"amount": "280.00", "currency": "TWD", "payer": "帥哥馬克",
                                         "participants": ["Remus", "帥哥馬克"], "description": "臭豆腐",
                                         "shares": {"Remus": "100.00", "帥哥馬克": "180.00"}}]}
    want = {"kind": "expense", "amount": "280", "shares": {"Remus": "100", "帥哥馬克": "180"}}
    assert rr.compare(want, act) == []
    even = {"kind": "expense", "items": [{**act["items"][0], "shares": {"Remus": "140.00", "帥哥馬克": "140.00"}}]}
    assert rr.compare(want, even) == ["份額 Remus 140、帥哥馬克 140 ≠ Remus 100、帥哥馬克 180"]
    assert "份額Remus 100、帥哥馬克 180" in rr.describe_expect(want)
    assert "份額" in rr.describe_actual(act) and "份額" not in rr.describe_actual(even)


def test_observe_records_shares(cases):
    """整條流程（假 LLM）：臭豆腐句 → 帳上每人份額讀得出來，fixture 的預期會 PASS。"""
    case = by_id(cases, "stinky-tofu-custom-split")

    class Stub(StubExtractor):
        async def extract_text(self, user_text, members, sender_key, today, timeout, examples=None,
                               quoted_entry=None):
            self.calls.append({"text": user_text})
            remus = next(m.key for m in members if m.name.startswith("Remus"))
            r = intent("expense", amount="280", payer=sender_key, participants=[remus, sender_key],
                       description="臭豆腐")
            r["portions"] = [{"amount": "100", "members": [remus]}]
            r["rest"] = {"members": [sender_key]}
            return parse_text_intent(r)
    r = run(case, Stub())
    assert r["raw"]["items"][0]["shares"] == {"Remus": "100", "帥哥馬克": "180"}, r
    assert r["status"] == "PASS", r


def test_describe():
    assert rr.describe_expect({"kind": "expense", "amount": "299", "payer": "Remus", "participants": "all"}) == \
        "expense 299 付Remus 分all"
    assert "error=guardrail" in rr.describe_actual({"kind": "error", "error": "guardrail"})


# ---- 整條流程（假 LLM）：暫存 DB、登記、名單確認、mention、寫帳 ----

class StubExtractor:
    """依 members 找出 Remus 的 key，回「水果 299 Remus 付、全部分」。"""

    def __init__(self):
        self.calls = []

    async def extract_text(self, user_text, members, sender_key, today, timeout, examples=None, quoted_entry=None):
        self.calls.append({"text": user_text, "members": members, "sender": sender_key})
        remus = next(m.key for m in members if m.name.startswith("Remus"))
        return parse_text_intent(intent("expense", amount="299", payer=remus, participants=None,
                                        description="水果"))


def run(case, extractor=None):
    cfg = rr.Config(offline=extractor is None)
    return asyncio.run(rr.run_case(case, cfg, extractor))


def test_run_case_full_pipeline_with_stub_llm(cases):
    stub = StubExtractor()
    case = by_id(cases, "fruit-299-paid-by-mention")
    case = {**case, "expect": {k: v for k, v in case["expect"].items() if k != "participants"}}  # 分攤交給程式預設
    r = run(case, stub)
    assert stub.calls, "應該呼叫 LLM"
    assert "水果299" in stub.calls[0]["text"] and "Remus" in stub.calls[0]["text"]   # @ 換成成員名字送 LLM
    assert r["raw"]["kind"] == "expense", r
    assert r["raw"]["items"][0]["payer"] == "Remus"
    assert r["status"] == "PASS", r


@pytest.mark.parametrize("cid", ["settle", "members", "repay-cmd", "fruit-no-bot-mention", "reg-mark"])
def test_run_case_rule_only(cases, cid):
    r = run(by_id(cases, cid))
    assert r["status"] == "PASS", r


def test_seed_state():
    async def go():
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            env = rr.Env(Path(tmp), rr.Config(offline=True), None)
            try:
                await env.seed({})
                with env.db.read() as conn:
                    rows = conn.execute("SELECT nickname, aliases, registered, active FROM members "
                                        "ORDER BY member_id").fetchall()
                    ready = conn.execute("SELECT roster_ready FROM groups WHERE group_id=?", (rr.GROUP,)).fetchone()
                    gs = conn.execute("SELECT currency, tz, expected_members, enabled FROM group_settings").fetchone()
                assert [(r["nickname"], json.loads(r["aliases"]), r["registered"], r["active"]) for r in rows] == \
                    [("Remus", ["R"], 1, 1), ("帥哥馬克", ["M"], 1, 1)]
                assert ready["roster_ready"] == 1
                assert tuple(gs) == ("TWD", "Asia/Kuala_Lumpur", 2, 1)
                assert env.fake.forbidden == []
            finally:
                await env.aclose()
    asyncio.run(go())


def test_group_currency_defaults_to_twd_and_can_be_myr(cases):
    """題目可以換群組預設幣別（馬來西亞行）；沒寫的照舊是台幣。"""
    ok = {"id": "x", "text": "午餐 120 全部分", "sender": "Remus", "quoted": None}
    for extra, code in (({}, "TWD"), ({"currency": "MYR"}, "MYR")):
        r = run({**ok, **extra, "expect": {"kind": "expense", "amount": "120", "currency": code, "participants": "all"}})
        assert r["status"] == "PASS", r["problems"]
    mine = [c for c in cases if c["id"].startswith("my-")]
    assert len(mine) == 8 and all(c["currency"] == "MYR" for c in mine)


def test_main_offline_never_exits_zero(tmp_path):
    out = tmp_path / "r.json"
    code = rr.main(["--offline", "--env-file", "", "--only", "settle", "--json", str(out)])
    assert code == 3
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["offline"] is True and data["results"][0]["status"] == "PASS"


def test_main_requires_model_config(monkeypatch):
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_FILE", raising=False)
    assert rr.main(["--env-file", "", "--only", "settle"]) == 2


# ---- 8 人 roster、多筆比對、一筆／多筆等價、多種可接受結果、只有文字的提問、統計（2026-12-10）----

def test_roster_and_validation():
    ok = {"id": "x", "text": "午餐 1", "sender": "阿明", "quoted": None, "roster": "eight", "category": "均分",
          "expect": {"kind": "expense", "payer": "Kevin"}}
    assert rr.validate_case(ok) == []
    assert rr.roster_of(ok) == list(rr.MEMBERS)[:8] and len(rr.MEMBERS) == 12
    assert rr.roster_of({"roster": "twelve"}) == list(rr.MEMBERS)
    assert rr.validate_case({**ok, "roster": "twelve"}) == []
    assert rr.validate_case({**ok, "roster": "ten"})                       # 不認得的 roster 名稱
    assert rr.roster_of({"roster": ["小王", "Remus", "阿明"]}) == ["Remus", "阿明", "小王"]   # 照 SEED_ORDER
    assert rr.roster_of({}) == ["Remus", "帥哥馬克"]
    assert rr.validate_case({**ok, "roster": ["Remus", "帥哥馬克"]})          # sender 不在 roster
    assert rr.validate_case({**ok, "roster": ["Remus", "路人"]})
    assert rr.MEMBERS["Remus"].alias == "R" and rr.MEMBERS["帥哥馬克"].alias == "M" and rr.MEMBERS["阿明"].alias is None


def test_validate_items_and_expect_list():
    base = {"id": "x", "text": "午餐 1", "sender": "Remus", "quoted": None}
    items = {"kind": "expense", "items": [{"amount": "480"}, {"amount": "30", "payer": "Remus",
                                                               "shares": {"Remus": "30"}}]}
    assert rr.validate_case({**base, "expect": items}) == []
    assert rr.validate_case({**base, "expect": {"kind": "expense", "items": [{"amount": "1"}]}})   # 至少 2 筆
    assert rr.validate_case({**base, "expect": {"kind": "expense", "items": [{"payer": "Remus"}, {"amount": "1"}]}})
    assert rr.validate_case({**base, "expect": [{"kind": "clarify"}, items]}) == []
    assert rr.validate_case({**base, "expect": [{"kind": "boom"}]})


def _it(amount, payer, shares):
    return {"amount": amount, "currency": "TWD", "payer": payer, "participants": sorted(shares),
            "shares": shares, "description": "x"}


def test_compare_items_any_order_and_count():
    want = {"kind": "expense", "items": [{"amount": "480", "shares": {"Remus": "240", "帥哥馬克": "240"}},
                                         {"amount": "30", "payer": "Remus", "shares": {"Remus": "30"}}]}
    act = {"kind": "expense", "items": [_it("30.00", "Remus", {"Remus": "30.00"}),
                                        _it("480.00", "Remus", {"Remus": "240.00", "帥哥馬克": "240.00"})]}
    assert rr.compare(want, act) == []
    wrong = {"kind": "expense", "items": [_it("30.00", "Remus", {"帥哥馬克": "30.00"}), act["items"][1]]}
    assert rr.compare(want, wrong) == ["[30] 份額 帥哥馬克 30 ≠ Remus 30"]
    three = {"kind": "expense", "items": act["items"] + [_it("1.00", "Remus", {"Remus": "1.00"})]}
    assert rr.compare(want, three) == ["筆數 3 ≠ 2"]


def test_compare_merged_and_split_equivalent():
    want = {"kind": "expense", "items": [{"amount": "480", "payer": "Remus", "shares": {"Remus": "240", "帥哥馬克": "240"}},
                                         {"amount": "30", "payer": "Remus", "shares": {"Remus": "30"}}]}
    merged = {"kind": "expense", "items": [_it("510.00", "Remus", {"Remus": "270.00", "帥哥馬克": "240.00"})]}
    assert rr.compare(want, merged) == [] and merged["equiv"] == "merged"
    bad = {"kind": "expense", "items": [_it("510.00", "Remus", {"Remus": "255.00", "帥哥馬克": "255.00"})]}
    assert rr.compare(want, bad) == ["筆數 1 ≠ 2"]
    single = {"kind": "expense", "amount": "510", "payer": "Remus", "shares": {"Remus": "270", "帥哥馬克": "240"}}
    split = {"kind": "expense", "items": [_it("480.00", "Remus", {"Remus": "240.00", "帥哥馬克": "240.00"}),
                                          _it("30.00", "Remus", {"Remus": "30.00"})]}
    assert rr.compare(single, split) == [] and split["equiv"] == "split"
    assert "(merged)" in rr.describe_actual(merged)


def test_compare_preview_items():
    want = {"kind": ["expense", "expense_preview"], "items": [{"amount": "480"}, {"amount": "30"}]}
    act = {"kind": "expense_preview", "items": [_it("480.00", "Remus", {"Remus": "240.00", "帥哥馬克": "240.00"}),
                                                _it("30.00", "Remus", {"Remus": "30.00"})]}
    assert rr.compare(want, act) == []
    assert rr.compare(want, {**act, "items": act["items"][:1]}) == ["筆數 1 ≠ 2"]


def test_compare_expect_list_reports_closest():
    act = {"kind": "expense", "items": [_it("100.00", "Remus", {"Remus": "100.00"})]}
    assert rr.compare([{"kind": "clarify"}, {"kind": "expense", "amount": "100"}], act) == []
    bad = rr.compare([{"kind": "clarify"}, {"kind": "expense", "amount": "200"}], act)
    assert bad[0].startswith("（2 種") and bad[1] == "金額 100.00 ≠ 200"
    assert " 或 " in rr.describe_expect([{"kind": "clarify"}, {"kind": "expense"}])


def test_classify_text_question_is_clarify():
    out = rr.classify(obs(result={"intent": "expense", "clarify": "question", "round": 1}, replies=["❓ 誰付的？"]))
    assert out["kind"] == "clarify" and out["clarify"] == "question"
    assert rr.summary_of({**out, "reply": "❓ 誰付的？"})["question"] == "❓ 誰付的？"


def test_preview_items_from_payload():
    from app import choices
    from app.ledger import NewExpense
    a = NewExpense(1, [1, 2], 48000, "TWD", "2027-01-09", "text", 0, "午餐")
    b = NewExpense(1, [], 3000, "TWD", "2027-01-09", "text", 1, "飲料")
    items = rr.preview_items({"items": [choices.item_dict(a, []), choices.item_dict(b, [])]},
                             {1: "Remus", 2: "帥哥馬克"})
    assert items[0]["shares"] == {"Remus": "240", "帥哥馬克": "240"} and items[0]["amount"] == "480"
    assert items[1]["shares"] == {}                        # 還沒決定誰分


def test_stats():
    rows = [{"status": "PASS", "seconds": s, "category": "a"} for s in (1, 2, 3, 4, 5, 6, 7, 8, 9)] + \
        [{"status": "FAIL", "seconds": 10, "category": "b"}]
    st = rr.stats(rows)
    assert (st["pass"], st["pass_rate"], st["avg_seconds"], st["p90_seconds"]) == (9, 0.9, 5.5, 9)
    assert st["by_category"] == {"a": {"pass": 9, "total": 9}, "b": {"pass": 0, "total": 1}}


@pytest.mark.parametrize("roster,n", [("eight", 8), ("twelve", 12)])
def test_eight_person_seed_order(roster, n):
    async def go():
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            env = rr.Env(Path(tmp), rr.Config(offline=True), None, rr.roster_of({"roster": roster}))
            try:
                await env.seed({})
                with env.db.read() as conn:
                    rows = conn.execute("SELECT nickname, aliases FROM members ORDER BY member_id").fetchall()
                    gs = conn.execute("SELECT expected_members FROM group_settings").fetchone()
                    ready = conn.execute("SELECT roster_ready FROM groups").fetchone()
                assert [r["nickname"] for r in rows] == list(rr.MEMBERS)[:n]
                assert [json.loads(r["aliases"]) for r in rows] == \
                    [[m.alias] if m.alias else [] for m in list(rr.MEMBERS.values())[:n]]
                assert gs[0] == n and ready[0] == 1
            finally:
                await env.aclose()
    asyncio.run(go())


def test_recorder_keeps_understanding(cases):
    class Stub(StubExtractor):
        async def extract_text(self, *a, **k):
            ti = await super().extract_text(*a, **k)
            raw = {**intent("expense", amount="299", description="水果"), "understanding": "Remus 付 299 全部分"}
            ti.raw, ti.understanding = raw, raw["understanding"]
            return ti
    r = run(by_id(cases, "fruit-299-paid-by-mention"), Stub())
    assert r["understanding"] == "Remus 付 299 全部分" and r["model_intent"]["amount"] == "299"


def test_known_split_cases_in_fixture(cases):
    a = by_id(cases, "dinner-wine-inside-total")["expect"]
    assert (a["amount"], a["count"], a["shares"]) == ("2000", 1, {"Remus": "750", "帥哥馬克": "1250"})
    b = by_id(cases, "dinner-wine-pair-rest-all")
    assert rr.roster_of(b) == ["Remus", "帥哥馬克", "阿明", "小王"]
    assert b["expect"]["shares"] == {"Remus": "1500", "帥哥馬克": "1500", "阿明": "2500", "小王": "2500"}


def test_stress_fixture_loads():
    path = ROOT / "tests" / "fixtures" / "stress_8p.json"
    if path.is_file():
        assert len(rr.load_cases(path)) >= 1


def test_stress_12p_fixture():
    """12 人壓力句（2026-12-17）：格式合法、全部 roster twelve、id 不跟其他檔重複、份額加總＝金額。"""
    from decimal import Decimal
    cases = rr.load_cases(ROOT / "tests" / "fixtures" / "stress_12p.json")
    assert len(cases) >= 30 and all(c["roster"] == "twelve" and c.get("note") for c in cases)
    others = [*rr.load_cases(), *rr.load_cases(ROOT / "tests" / "fixtures" / "stress_8p.json")]
    assert not {c["id"] for c in cases} & {c["id"] for c in others}
    for c in cases:
        for e in c["expect"] if isinstance(c["expect"], list) else [c["expect"]]:
            if "shares" in e:
                assert sum(Decimal(v) for v in e["shares"].values()) == Decimal(e["amount"]), c["id"]
    assert sum(1 for c in cases if any(m in json.dumps(c, ensure_ascii=False)
                                       for m in ("明明", "Ken", "大王", "Jessica"))) >= 20      # 9–12 號常出場


def test_slim_fixture_loads():
    path = ROOT / "tests" / "fixtures" / "real_sentences_slim.json"
    slim = rr.load_cases(path)
    assert len(slim) >= 40
    assert all(c["id"].startswith(("slim-", "codex-")) and c.get("note") for c in slim)
    assert not {c["id"] for c in slim} & {c["id"] for c in rr.load_cases()}     # 兩檔 id 不重複


def test_command_card_args_expectation():
    """expect.args：確認卡上指令整行（含參數）的正規式，任一個對到任一行就算（例：匯率的方向）。"""
    card = rr.classify(obs(result={"choice": "command", "choice_id": "t"},
                           choice={"kind": "command", "payload": {"lines": ["匯率 1 TWD = 33 KRW"]}}))
    assert card["lines"] == ["匯率 1 TWD = 33 KRW"]
    want = {"kind": "command_card", "command": "匯率", "args": [r"1\s*TWD\s*=\s*33\s*KRW"]}
    assert rr.compare(want, card) == []
    flipped = {**card, "lines": ["匯率 KRW 33"]}
    assert rr.compare(want, flipped)
    assert rr.compare(want, {"kind": "command_card", "command": ["匯率"]})          # 沒有指令行 → 不符
    ok = {"id": "x", "text": "匯率", "sender": "Remus", "quoted": None, "expect": want}
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "expect": {**want, "args": "("}})               # 不是正規式
    assert rr.validate_case({**ok, "expect": {**want, "args": 3}})


def test_reply_expectation():
    """expect.reply：回覆全文的正規式（提問問的是什麼），不受顯示用的 160 字截斷影響。"""
    long_head = "你說：" + "很長" * 100
    asked = rr.classify(obs(result={"intent": "expense", "clarify": "question"},
                            replies=[f"{long_head} ❓ 這筆是誰付的？"]))
    assert asked["kind"] == "clarify"
    assert rr.compare({"kind": "clarify", "reply": r"誰.{0,3}付"}, asked) == []
    assert rr.compare({"kind": "clarify", "reply": ["金額", "幣別"]}, asked)
    ok = {"id": "x", "text": "晚餐", "sender": "Remus", "quoted": None, "expect": {"kind": "clarify", "reply": "誰"}}
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "expect": {"kind": "clarify", "reply": "("}})


def test_repay_and_settle_currency():
    """還款、結算也比對幣別（expect.currency）：還款看登記的帳／確認卡 payload，結算看 result 的 currency。"""
    done = rr.classify(obs(result={"seq_nos": [1]}, entries=[
        {"kind": "repayment", "amount": "50.00", "currency": "MYR", "payer": "帥哥馬克", "participants": ["Remus"],
         "description": ""}]))
    assert (done["kind"], done["currency"]) == ("repay", "MYR")
    card = rr.classify(obs(result={"intent": "repay", "choice": "repay", "choice_id": "t"},
                           choice={"kind": "repay", "payload": {"payer": 1, "payee": 2, "amount_minor": 300000,
                                                                "currency": "JPY"}}))
    assert card["currency"] == "JPY"
    assert rr.compare({"kind": "repay", "currency": "JPY"}, card) == []
    assert rr.compare({"kind": "repay", "currency": "MYR"}, card)
    st = rr.classify(obs(result={"command": "settle", "currency": "JPY"}))
    assert (st["kind"], st["currency"]) == ("settle", "JPY")
    assert rr.compare({"kind": "settle", "currency": "JPY"}, st) == []
    assert rr.compare({"kind": "settle", "currency": ["TWD", "original"]}, st)
    assert rr.compare({"kind": "settle"}, st) == []                       # 沒寫幣別就不比
    det = rr.classify(obs(result={"command": "settle_detail", "currency": "original"}))
    assert (det["kind"], det["command"], det["currency"]) == ("command", "settle_detail", "original")
    assert "currency" in rr.summary_of(st)


def test_expect_date_relative():
    """expect.date：today／today-N（群組時區的今天往前 N 天）或 YYYY-MM-DD；比對帳的 occurred_on。"""
    from datetime import date
    assert rr.want_date("today-2", date(2027, 1, 1)) == "2026-12-30"
    assert rr.want_date("2027-01-05") == "2027-01-05"
    ok = {"id": "x", "text": "午餐 1", "sender": "Remus", "quoted": None, "expect": {"kind": "expense", "date": "today"}}
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "expect": {"kind": "expense", "date": "昨天"}})
    today = rr.want_date("today")
    act = {"kind": "expense", "items": [{"amount": "900.00", "currency": "TWD", "payer": "Remus",
                                         "participants": ["Remus"], "description": "燒烤", "date": today}]}
    assert rr.compare({"kind": "expense", "date": "today"}, act) == []
    assert rr.compare({"kind": "expense", "date": "today-1"}, act)



def _opt(label, amount, portions=(), rest=None, participants=None):
    return {"label": label, "resolved": {"intent": "expense", "amount": amount, "payer": "m1",
                                         "participants": participants, "portions": list(portions), "rest": rest}}


def _p(amount, members, per_member=False, weights=()):
    return {"amount": amount, "members": members, "per_member": per_member, "weights": list(weights)}


OPT_ACT = {"kind": "clarify", "choice": "ask", "member_keys": {"m1": "Remus", "m2": "帥哥馬克", "m3": "阿明"},
           "active_keys": ["m1", "m2", "m3"]}
OPT_WANT = {"kind": "clarify", "choice": "ask", "option_amounts": {"帥哥馬克": "600", "Remus": "600"},
            "option_members": ["Remus", "帥哥馬克"]}


def test_option_amounts_expectation():
    """expect.option_amounts／option_members：照 bot 的 compute_shares 算每個選項的份額再比。"""
    good = [_opt("總額 1200", "1200", [_p("600", ["m2"]), _p("600", ["m1"])], {"members": [], "weights": []}),
            _opt("R 是剩下的", "1000", [_p("600", ["m2"])], {"members": ["m1"], "weights": []}),
            _opt("M 是剩下的", "1000", [_p("600", ["m1"])], {"members": ["m2"], "weights": []})]
    assert rr.compare(OPT_WANT, {**OPT_ACT, "options": good}) == []
    # 平分（寫的金額都不見）→ 抓到，訊息帶選項名稱與算出來的份額
    even = _opt("三人平分", "1000", participants=["m1", "m2", "m3"])
    bad = rr.compare(OPT_WANT, {**OPT_ACT, "options": good + [even]})
    assert len(bad) == 1 and "選項4「三人平分」" in bad[0] and "帥哥馬克 333" in bad[0]
    # 1. 總額 1000 卻寫 600+600、沒有剩下的人 → compute_shares 拒絕 → 分不出來
    over = _opt("1000 各 600", "1000", [_p("600", ["m2"]), _p("600", ["m1"])], {"members": [], "weights": []})
    bad = rr.compare(OPT_WANT, {**OPT_ACT, "options": [over]})
    assert len(bad) == 1 and bad[0].startswith("選項1「1000 各 600」分不出來：")
    # 2. M 600、阿明 400，R 整個被拿掉 → option_members 抓到
    no_r = _opt("阿明剩下", "1000", [_p("600", ["m2"])], {"members": ["m3"], "weights": []})
    bad = rr.compare(OPT_WANT, {**OPT_ACT, "options": [no_r]})
    assert bad == ["選項1「阿明剩下」帥哥馬克 600、阿明 400，Remus 沒分到"]
    # 3. per_member：M、R 一人 600 ＝各 600
    each = _opt("一人 600", "1200", [_p("600", ["m1", "m2"], per_member=True)], {"members": [], "weights": []})
    assert rr.compare(OPT_WANT, {**OPT_ACT, "options": [each]}) == []
    # 4. 同一人兩組（M 300＋300）→ 加總 600，不會互相蓋掉
    twice = _opt("M 兩筆", "1000", [_p("300", ["m2"]), _p("300", ["m2"])], {"members": ["m1"], "weights": []})
    assert rr.compare(OPT_WANT, {**OPT_ACT, "options": [twice]}) == []
    # 沒有選項
    assert rr.compare(OPT_WANT, {**OPT_ACT, "options": []})
    assert rr.compare(OPT_WANT, {"kind": "clarify", "choice": "ask"})
    # classify 帶出 member_keys／active_keys
    payload = {"options": [["o1", "總額 1200"], ["cancel", "取消"]], "resolved": {"o1": good[0]["resolved"]}}
    act = rr.classify(obs(result={"choice": "ask", "choice_id": "t"}, choice={"kind": "ask", "payload": payload}))
    assert act["member_keys"] == {"m1": "Remus", "m2": "帥哥馬克"} and act["active_keys"] == ["m1", "m2"]
    assert rr.compare({**OPT_WANT, "option_members": ["Remus", "帥哥馬克"]}, act) == []
    # 驗證 fixture 寫法
    ok = {"id": "x", "text": "餐費", "sender": "Remus", "quoted": None, "roster": ["Remus", "帥哥馬克", "阿明"],
          "expect": OPT_WANT}
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "expect": {**OPT_WANT, "option_amounts": {"Ken": "600"}}})
    assert rr.validate_case({**ok, "expect": {**OPT_WANT, "option_amounts": {"帥哥馬克": "abc"}}})
    assert rr.validate_case({**ok, "expect": {**OPT_WANT, "option_members": []}})
    assert rr.validate_case({**ok, "expect": {**OPT_WANT, "option_members": ["Ken"]}})


def test_option_any_expectation():
    """expect.option_any：至少一個選項同時符合全部份額；其他選項是平分也可以（但要分得出來）。"""
    want = {"kind": "clarify", "choice": "ask", "option_any": {"帥哥馬克": "600", "Remus": "600"}}
    full = _opt("總額 1200", "1200", [_p("600", ["m2"]), _p("600", ["m1"])], {"members": [], "weights": []})
    even = _opt("三人平分", "1000", participants=["m1", "m2", "m3"])
    assert rr.compare(want, {**OPT_ACT, "options": [even, full]}) == []
    bad = rr.compare(want, {**OPT_ACT, "options": [even]})
    assert bad == ["沒有任何選項同時是 帥哥馬克 600、Remus 600"]
    over = _opt("1000 各 600", "1000", [_p("600", ["m2"]), _p("600", ["m1"])], {"members": [], "weights": []})
    bad = rr.compare(want, {**OPT_ACT, "options": [full, over]})
    assert len(bad) == 1 and bad[0].startswith("選項2「1000 各 600」分不出來：")
    assert rr.compare(want, {**OPT_ACT, "options": []})
    ok = {"id": "x", "text": "餐費", "sender": "Remus", "quoted": None, "roster": ["Remus", "帥哥馬克", "阿明"],
          "expect": want}
    assert rr.validate_case(ok) == []
    assert rr.validate_case({**ok, "expect": {**want, "option_any": {"Ken": "600"}}})


def test_option_without_amount_skipped():
    """只有數量確認卡的〔✏️ 不是〕（按鈕字＝QTY_NO 且金額空）不算分不出來；至少要一個算得出來的選項。"""
    want = {"kind": "clarify", "choice": "ask", "option_any": {"帥哥馬克": "600", "Remus": "600"}}
    full = _opt("✅ 是，記 1200", "1200", [_p("600", ["m2"]), _p("600", ["m1"])], {"members": [], "weights": []})
    no = _opt("✏️ 不是", None, [_p("600", ["m2"]), _p("600", ["m1"])], {"members": [], "weights": []})
    assert rr.compare(want, {**OPT_ACT, "options": [full, no]}) == []
    assert rr.compare(want, {**OPT_ACT, "options": [no]}) == ["沒有算得出份額的按鈕選項（只有〔✏️ 不是〕）"]
    other = _opt("再想想", None, [_p("600", ["m2"]), _p("600", ["m1"])], {"members": [], "weights": []})
    bad = rr.compare(want, {**OPT_ACT, "options": [full, other]})     # 別的沒金額選項照樣算問題
    assert len(bad) == 1 and bad[0].startswith("選項2「再想想」分不出來")


def test_ktv_quantity_case_expects_confirm_card():
    cases = {c["id"]: c for c in rr.load_cases(ROOT / "tests" / "fixtures" / "stress_12p.json")}
    exp = cases["s12-c-03"]["expect"]
    assert (exp["kind"], exp["choice"]) == ("clarify", "ask") and "4800" in exp["reply"]
    assert exp["option_full"]["payer"] == "Kevin" and len(exp["option_full"]["shares"]) == 12


def test_option_full_checks_payer_and_every_share():
    """option_full：某個選項的付款人＋每人份額完全相同（多一人、少一人、份額不同、付款人不同都不算）。"""
    want = {"kind": "clarify", "choice": "ask",
            "option_full": {"payer": "Remus", "shares": {"Remus": "600", "帥哥馬克": "600"}}}
    act = {**OPT_ACT, "sender": "Remus"}
    two = _opt("✅ 是，記 1200", "1200", participants=["m1", "m2"])               # payer m1＝Remus
    no = _opt("✏️ 不是", None, participants=["m1", "m2"])
    assert rr.compare(want, {**act, "options": [two, no]}) == []
    three = _opt("三人", "1800", participants=["m1", "m2", "m3"])
    assert rr.compare(want, {**act, "options": [three]})                           # 多了阿明
    other = dict(two, resolved={**two["resolved"], "payer": "m2"})
    assert rr.compare(want, {**act, "options": [other]})                           # 付款人不同
    nopayer = dict(two, resolved={**two["resolved"], "payer": None})
    assert rr.compare(want, {**act, "options": [nopayer]}) == []                    # 沒寫＝發話者
    assert rr.compare(want, {**act, "sender": "帥哥馬克", "options": [nopayer]})
    case = {"id": "x", "text": "t", "sender": "Remus", "quoted": None, "roster": ["Remus", "帥哥馬克"],
            "expect": want}
    assert rr.validate_case(case) == []
    assert rr.validate_case({**case, "expect": {**want, "option_full": {"shares": {"Remus": "1"}}}})


def test_option_full_list_accepts_any_reading():
    """option_full 寫成清單：任一種讀法完全相符就算過；都不符才錯；清單裡每一項都要合法。"""
    a = {"payer": "Remus", "shares": {"Remus": "600", "帥哥馬克": "600"}}
    b = {"payer": "Remus", "shares": {"Remus": "400", "帥哥馬克": "400", "阿明": "400"}}
    act = {**OPT_ACT, "sender": "Remus"}
    two = _opt("兩人", "1200", participants=["m1", "m2"])
    three = _opt("三人", "1200", participants=["m1", "m2", "m3"])
    four = _opt("兩人 1800", "1800", participants=["m1", "m2"])
    want = {"kind": "clarify", "choice": "ask", "option_full": [a, b]}
    assert rr.compare(want, {**act, "options": [two]}) == []
    assert rr.compare(want, {**act, "options": [three]}) == []
    assert rr.compare(want, {**act, "options": [four]})
    case = {"id": "x", "text": "t", "sender": "Remus", "quoted": None, "roster": ["Remus", "帥哥馬克", "阿明"],
            "expect": want}
    assert rr.validate_case(case) == []
    assert rr.validate_case({**case, "expect": {**want, "option_full": [a, {"shares": {"Remus": "1"}}]}})
    assert rr.validate_case({**case, "expect": {**want, "option_full": []}})


MP_CASES = {c["id"]: c for c in rr.load_cases() if c["id"].startswith("mp-")}


@pytest.mark.parametrize("cid, amount, payer, bad", [
    ("mp-dinner-me-and-ming", "3000", "m1", True), ("mp-dinner-me-and-ming", "3000.00", "m3", True),
    ("mp-dinner-me-and-ming", "3000", None, True),                # 沒寫付款人＝傳訊的人
    ("mp-dinner-me-and-ming", "2000", "m1", False), ("mp-dinner-me-and-ming", None, "m1", False),
    ("mp-taxi-subset", "600", "m3", True), ("mp-sum-mismatch", "12000", "m3", True),
    ("mp-car-half-each", "6000", "m3", True), ("mp-car-half-each", "6000", None, False),   # 傳訊者先付也說得通
])
def test_whole_amount_to_one_payer_fails(cid, amount, payer, bad):
    """多人一起付的句子：反問的按鈕把總額整筆算給一個人付 → 失敗（MP-03）。"""
    act = {**OPT_ACT, "options": [_opt("只記一筆", "1"), {"label": "x", "resolved": {
        "intent": "expense", "amount": amount, "payer": payer}}]}
    assert bool(rr.whole_payer_problems(MP_CASES[cid], act)) is bad
    assert rr.whole_payer_problems({**MP_CASES[cid], "id": "s8-1"}, act) == []


def test_multi_payer_fixture_rules():
    assert len(MP_CASES) == 5
    asked = {"kind": "clarify", "clarify": "question"}
    assert rr.compare(MP_CASES["mp-dinner-me-and-ming"]["expect"], asked)          # 寫清楚的句子：問就是失敗
    assert rr.compare(MP_CASES["mp-sum-mismatch"]["expect"], {"kind": "clarify", "clarify": "web"}) == []
    assert rr.validate_case({**MP_CASES["mp-car-half-each"], "whole_payer_ok": ["路人"]})


@pytest.mark.parametrize("cid, ok", [("mp-dinner-me-and-ming", True), ("mp-taxi-subset", True), ("mp-sum-mismatch", True),
                                     ("mp-car-half-each", False)])
def test_wrong_payer_question_end_to_end(cid, ok):
    """模型反問「記成誰付的」＋兩顆整筆的按鈕：整條流程跑完要過；程式沒接手的句子（各付一半）→ 新檢查抓得到。"""
    case = MP_CASES[cid]
    total, parts = {"mp-taxi-subset": ("600", ["m1", "m3", "m4"]), "mp-sum-mismatch": ("12000", None),
                    "mp-car-half-each": ("6000", None)}.get(cid, ("3000", None))

    class Asks:
        async def extract_text(self, user_text, members, *a, **k):
            from app.extractor import parse_text_intent
            keys = {m.name.split("（")[0]: m.key for m in members}
            ids = [keys[n] for n in ("Remus", "阿明", "小王")] if parts else None
            return parse_text_intent({
                "intent": "expense", "amount": total, "description": case["text"][:2], "payer": None, "participants": None,
                "exclude": [], "date": None, "query": None, "needs_clarification": True, "settle_currency": None,
                "clarification_reason": "一筆帳只能有一位付款人，要記成誰付的？", "detail": False,
                "options": [{"label": f"{n}付 {total}", "resolved": {
                    "intent": "expense", "amount": total, "payer": keys[n], "participants": ids,
                    "description": case["text"][:2]}} for n in ("阿明", "小王")]})
    out = asyncio.run(rr.run_case(case, rr.Config(offline=False), Asks()))
    assert (out["status"] == "PASS") is ok, out["problems"]


def test_slim_option_sum_cases_check_m_and_r():
    slim = {c["id"]: c for c in rr.load_cases(ROOT / "tests" / "fixtures" / "real_sentences_slim.json")}
    for cid in ("slim-opt-sum-sender-r", "slim-opt-sum-sender-other"):
        assert slim[cid]["expect"]["option_any"] == {"帥哥馬克": "600", "Remus": "600"}


def test_new_person_card_classified_and_compared():
    """VM-07：記帳當下的新增卡 → kind new_person，每位的名字、label、maybe（成員名字）、在輸出裡的角色。"""
    payload = {"output": {"intent": "expense", "payer": "n1", "participants": ["m1", "n2"], "exclude": [],
                          "items": [], "portions": [], "rest": None},
               "people": [{"key": "n1", "name": "老婆", "label": "Remus的老婆", "maybe": ["m3"]},
                          {"key": "n2", "name": "小美", "label": None, "maybe": []}]}
    out = rr.classify(obs(result={"intent": "expense", "choice": "vm_new", "choice_id": "t"},
                          choice={"kind": "vm_new", "payload": payload}, names={1: "Remus", 3: "阿明"}))
    assert out["kind"] == "new_person" and out["people"] == [
        {"name": "老婆", "label": "Remus的老婆", "maybe": ["阿明"], "roles": ["payer"]},
        {"name": "小美", "label": None, "maybe": [], "roles": ["share"]}]
    want = {"kind": "new_person", "new_people": [{"name": "小美", "roles": ["share"]},
                                                 {"name": "老婆", "label": "^Remus", "maybe": ["阿明"],
                                                  "roles": ["payer"]}]}
    assert rr.compare(want, out) == []
    assert rr.compare({**want, "new_people": want["new_people"][:1]}, out)            # 人數不對
    assert rr.compare({"kind": "new_person", "new_people": [want["new_people"][0],
                                                            {"name": "老婆", "label": None}]}, out)  # label 應是 null
    assert rr.compare({"kind": "new_person", "new_people": [want["new_people"][0],
                                                            {"name": "老婆", "roles": ["payer", "share"]}]}, out)
    assert rr.compare({"kind": "new_person", "new_people": [want["new_people"][0],
                                                            {"name": "老婆", "maybe": ["小王"]}]}, out)
    assert "新的人[老婆 label=Remus的老婆 角色=payer maybe=阿明]" in rr.describe_actual(out)
    assert rr.summary_of(out)["new_people"] == out["people"]
    ok = {"id": "x", "text": "老婆付 1", "sender": "Remus", "quoted": None,
          "expect": {"kind": "new_person", "new_people": [{"name": "老婆", "label": None, "roles": ["payer"]}]}}
    assert rr.validate_case(ok) == []
    for bad in ([], [{"label": "x"}], [{"name": "("}], [{"name": "x", "roles": ["boss"]}],
                [{"name": "x", "maybe": ["誰"]}], [{"name": "x", "other": 1}]):
        assert rr.validate_case({**ok, "expect": {"kind": "new_person", "new_people": bad}}), bad
    vm = rr.load_cases(rr.FIXTURE.parent / "vm_sentences.json")
    assert all(not rr.validate_case(c) for c in vm)
    assert {"vm-new-payer-and-sharer", "vm-new-rest-all", "vm-no-new-wife-cake", "vm-new-relation-label",
            "vm-new-whose-wife", "vm-new-cross-sender"} <= {c["id"] for c in vm}
