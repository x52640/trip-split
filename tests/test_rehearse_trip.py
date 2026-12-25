"""scripts/rehearse_trip.py 的離線測試：模型輸出一律手寫，不連網。
正確的輸出 → 每一步都要過；故意寫錯（少一個人、金額錯、付款人錯、模型出錯）→ 要抓得到，而且分類要對。"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from app.extractor import ExtractorError, parse_text_intent
from app.extractor.parse import parse_receipt_followup, parse_result
from tests.conftest import intent, receipt, result

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


rr = _load("regress_real")
rt = _load("rehearse_trip")
SEG = {s.id: s for s in rt.SEGMENTS}
needs_receipts = pytest.mark.skipif(not (rt.RECEIPTS / rt.SINDU).is_file(), reason="公開版不附收據圖")

# 登記順序固定：m1＝Remus、m2＝帥哥馬克、m3＝阿明、m4＝小王
R, M, A, W = "m1", "m2", "m3", "m4"


def por(amount, *members, weights=(), per_member=False):
    return {"amount": amount, "amount_text": None, "members": list(members), "per_member": per_member,
            "weights": [{"member": m, "weight": n} for m, n in weights]}


def rest(*members, weights=()):
    return {"members": list(members), "weights": [{"member": m, "weight": n} for m, n in weights]}


def exp(amount, desc, **kw):
    extra = {k: kw.pop(k) for k in ("portions", "rest", "items", "currency", "options") if k in kw}
    return {**intent("expense", amount=amount, description=desc, **kw), **extra}


def item(desc, amount, payer=None, participants=None):
    return {"description": desc, "amount": amount, "amount_text": None, "payer": payer, "participants": participants,
            "exclude": []}


def cmd(name, args):
    return {**intent("command"), "commands": [{"name": name, "args": args}]}


def scan(total, **split):
    return result(receipt(total, date="2018-03-09", line_items=[]), **split)


def option(label, amount, payer, portions, rest_):
    return {"label": label, "resolved": {"intent": "expense", "amount": amount, "payer": payer, "participants": None,
                                         "description": "臭豆腐", "portions": portions, "rest": rest_}}


TOFU_ASK = exp("280", "臭豆腐", payer=M, clarify="剩下的 180 誰出？", options=[
    option("馬克自己出", "280", M, [por("100", R)], rest(M)),
    option("其他人分", "280", M, [por("100", R)], rest(M, A, W))])

# 每一步的正確模型輸出（一步叫幾次模型就寫幾個）
GOOD = {
    "airport": [exp("120", "機場接送", currency="MYR")],
    "chicken": [exp("46", "海南雞飯", currency="MYR")],
    "tea": [exp("25.50", "拉茶")],
    "taxi": [exp("33", "計程車", payer=W, currency="MYR")],
    "souvenir": [exp("1000", "伴手禮", payer=R, currency="TWD")],
    "massage": [exp("240", "按摩", participants=[A, W])],
    "bakkutteh": [exp("98", "肉骨茶", exclude=[A], currency="MYR")],
    "beer": [exp("320", "晚餐", payer=R, portions=[por("80", M)], rest=rest(R, M, A, W))],
    "durian": [exp("80", "榴槤", portions=[por("40", W), por("25", A), por("15", R)], rest=rest())],
    "car": [exp("500", "租車", payer=M, rest=rest(R, M, A, W, weights=[(A, 2)]))],
    "homestay": [exp(None, None, items=[item("民宿", "500", A), item("民宿", "400", W)])],
    "morning": [exp(None, None, items=[item("早餐", "36"), item("咖啡", "24"), item("停車", "10")])],
    "mango": [exp(None, None, items=[item("奶茶", "64"), item("芒果", "30", participants=[A])])],
    "ferry": [exp("600", "船票", clarify="加起來是 550，總額是 600，哪個對？")],
    "dinner": [exp("200", "晚餐", currency="MYR")],
    "payer": [cmd("改", "#1 付款人 阿明")],
    "noeat": [cmd("改", "#1 分 我 帥哥馬克 阿明")],
    "water": [exp("8", "礦泉水")],
    "remove": [cmd("刪", "#2")],
    "snack": [intent("chat"), exp("45", "宵夜")],          # 先問是不是要改那筆（不是），再照一般記帳
    "tofu": [TOFU_ASK],
    "keepsake": [exp(None, "紀念品", clarify="這筆的金額是多少？")],
    "keepsake-88": [exp("88", "紀念品")],
    "alias": [cmd("別名", "W")],
    "juice": [exp("20", "果汁", payer=W)],
    "hotel": [exp("800", "飯店", currency="MYR")],
    "ticket": [exp("1200", "門票", currency="TWD")],
    "repay-rm": [{**intent("repay", amount="100", payer=A, participants=[R]), "currency": "MYR"}],
    "spent": [{**intent("query"), "view": "spending", "date_scope": "all"}],
    "my-debt": [{**intent("query"), "view": "personal", "date_scope": "all", "person": W}],
    "who-pays": [intent("settle")],
    "original": [intent("settle", settle_currency="original")],
    "repay-twd": [{**intent("repay", amount="1800", payer=W, participants=[R]), "currency": "TWD"}],
    "nandos": [scan("129.30")],
    "sindu": [scan("170.00", portions=[por("100", R), por("70", M)], rest=rest())],
    "short": [scan("170.00", portions=[por("100", R), por("80", M)], rest=rest())],
    "fixed": [result(portions=[por("100", R), por("70", M)], rest=rest())],
}


class Scripted:
    """照步驟順序吐出手寫的模型輸出（例外就丟出去）。"""

    def __init__(self, seg, changes=None):
        script = {**GOOD, **(changes or {})}
        self.left = [copy.deepcopy(out) for s in seg.steps for out in script.get(s.id, [])]

    def next(self):
        out = self.left.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    async def extract_text(self, *args, **kwargs):
        return parse_text_intent(self.next())

    async def extract(self, images, *args, **kwargs):
        return parse_result(self.next(), len(images))

    async def extract_receipt_followup(self, receipts, *args, **kwargs):
        return parse_receipt_followup(self.next(), receipts)


def play(seg_id, changes=None, drop=()):
    """跑一段；changes 換掉幾步的模型輸出，drop＝因為前面沒過而不會跑到的步驟（它們的輸出拿掉）。"""
    seg = SEG[seg_id]
    ex = Scripted(seg, {**(changes or {}), **{d: [] for d in drop}})
    rows = asyncio.run(rt.run_segment(seg, rr.Config(), ex))
    assert ex.left == [], "還有模型輸出沒用到"
    return {r["id"]: r for r in rows}


def statuses(rows):
    return {i: r["status"] for i, r in rows.items()}


# ---- 題目本身 ----

def test_ids_unique_and_needs_point_backwards():
    assert len(SEG) == len(rt.SEGMENTS)
    for seg in rt.SEGMENTS:
        seen = []
        for s in seg.steps:
            assert s.id not in seen
            refs = [*(s.change or {}), *s.delete, *([s.quote[5:]] if (s.quote or "").startswith("card:") else [])]
            assert set(s.needs) <= set(seen), s.id
            assert not refs or s.needs, f"{s.id} 用到前面的帳，要寫 needs"
            seen.append(s.id)


@pytest.mark.parametrize("seg", rt.SEGMENTS, ids=lambda s: s.id)
def test_hand_written_answers_add_up(seg):
    """兩份手寫的答案互相對：每筆份額加總＝總額，整段淨額＝另外手算的淨額。"""
    for s in seg.steps:
        for e in (*s.add, *(s.change or {}).values()):
            assert sum(Decimal(v) for v in e.shares.values()) == Decimal(e.amount), s.id
    assert rt.nets_of(rt.expected_book(seg)) == rt.want_nets(seg)
    assert all(sum(m.values()) == 0 for m in rt.want_nets(seg).values())


# ---- 模型輸出正確：全過 ----

@pytest.mark.parametrize("seg_id", [pytest.param(s.id, marks=needs_receipts) if s.id.startswith("receipt") else s.id
                                    for s in rt.SEGMENTS])
def test_correct_model_output_passes(seg_id):
    rows = play(seg_id)
    assert set(statuses(rows).values()) == {rt.PASS}, [r for r in rows.values() if r["status"] != rt.PASS]


# ---- 模型輸出錯：要抓得到，分類要對 ----

@pytest.mark.parametrize("step, wrong, word", [
    ("massage", exp("240", "按摩", participants=[A]), "阿明 240"),                        # 少一個人
    ("massage", exp("240", "按摩"), "Remus 60"),                                          # 多了人
    ("bakkutteh", exp("98", "肉骨茶", exclude=[W], currency="MYR"), "阿明 32.6"),          # 排除錯人（總額對）
    ("car", exp("500", "租車", payer=A, rest=rest(R, M, A, W, weights=[(A, 2)])), "阿明付"),       # 付款人錯
    ("beer", exp("320", "晚餐", payer=R, portions=[por("80", M)], rest=rest(R, A, W)), "帥哥馬克 80"),
    ("beer", exp("320", "晚餐", payer=R, clarify="剩下的怎麼分？"), "不該反問"),
    ("massage", exp("240", "按摩", participants=[A, W], currency="TWD"), None),             # 幣別錯
])
def test_wrong_model_output_fails(step, wrong, word):
    rows = play("split", {step: [wrong]})
    assert rows[step]["status"] == rt.FAIL, rows[step]
    assert word is None or word in "".join(rows[step]["problems"]), rows[step]["problems"]
    assert rows["段末總帳"]["status"] == rt.AFFECTED
    others = {i: v for i, v in statuses(rows).items() if i not in (step, "段末總帳")}
    assert set(others.values()) == {rt.PASS}                                               # 互不相干的步驟照樣判
    for k in ("text", "expected", "actual", "replies", "model_raw"):                       # 失敗時要看得到的東西
        assert rows[step][k]


def test_wrong_amount_fails():
    rows = play("basic", {"airport": [exp("12", "機場接送", currency="MYR")]})   # 原文沒有 12：bot 會反問
    assert rows["airport"]["status"] == rt.FAIL
    rows = play("basic", {"tea": [exp("25.50", "拉茶", currency="TWD")]})
    assert rows["tea"]["status"] == rt.FAIL


def test_failed_step_marks_dependents_affected():
    rows = play("edit", {"payer": [cmd("改", "#1 付款人 小王")]}, drop=("noeat",))
    assert statuses(rows) == {"dinner": rt.PASS, "amount": rt.PASS, "payer": rt.FAIL, "noeat": rt.AFFECTED,
                              "water": rt.PASS, "remove": rt.PASS, "snack": rt.PASS, "段末總帳": rt.AFFECTED}
    assert "小王付" in "".join(rows["payer"]["problems"])


def test_quote_of_new_expense_must_not_edit_old_one():
    rows = play("edit", {"snack": [cmd("改", "#1 金額 45")]})
    assert rows["snack"]["status"] == rt.FAIL


def test_delete_not_done_fails():
    rows = play("edit", {"remove": [intent("chat")]})
    assert rows["remove"]["status"] == rt.FAIL and "應該刪掉" in "".join(rows["remove"]["problems"])


def test_model_error_is_not_a_pass():
    """模型逾時 → bot 用規則備援剛好記對，也要算模型失敗，不能算通過。"""
    rows = play("basic", {"airport": [ExtractorError("timeout", "太久")]})
    assert rows["airport"]["status"] == rt.MODEL
    assert "timeout" in rows["airport"]["problems"][0]
    assert "MYR 120" in rows["airport"]["actual"] and rows["段末總帳"]["status"] == rt.AFFECTED


def test_flow_error_is_separate():
    seg = rt.Segment("x", "x", (rt.Step("a", rt.R, "金額 1", "", quote="ask", model=None),), {})
    row = asyncio.run(rt.run_segment(seg, rr.Config(), None))[0]
    assert row["status"] == rt.ERROR and "找不到可以長按" in row["problems"][0]


def test_model_not_called_is_not_a_pass(monkeypatch):
    seg = rt.Segment("x", "x", (rt.Step("a", rt.R, "成員", "", kinds=("command",)),), {})
    row = asyncio.run(rt.run_segment(seg, rr.Config(), Scripted(seg)))[0]
    assert row["status"] == rt.MODEL and "沒有被呼叫" in row["problems"][0]


def test_tofu_accepts_direct_record_and_typed_answer():
    direct = exp("280", "臭豆腐", payer=M, portions=[por("100", R)], rest=rest(M))
    assert play("past", {"tofu": [direct]})["tofu"]["status"] == rt.PASS
    ask = exp("280", "臭豆腐", payer=M, clarify="剩下的 180 誰出？")                       # 沒有按鈕 → 打字回答
    assert play("past", {"tofu": [ask, direct]})["tofu"]["status"] == rt.PASS
    row = play("past", {"tofu": [ask, ask]})["tofu"]                                        # 回答了還在問
    assert row["status"] == rt.FAIL and "還沒完成" in "".join(row["problems"])


@pytest.mark.parametrize("bad", [option("R 出 180", "280", M, [por("100", M)], rest(R)),
                                 option("Remus 付", "280", R, [por("100", R)], rest(M))])
def test_tofu_wrong_option_fails(bad):
    ask = copy.deepcopy(TOFU_ASK)
    ask["options"][1] = bad
    row = play("past", {"tofu": [ask]})["tofu"]
    assert row["status"] == rt.FAIL and "按了會記錯" in "".join(row["problems"])


def test_repay_direction_and_settle_currency_checked():
    back = {**intent("repay", amount="100", payer=R, participants=[A]), "currency": "MYR"}
    rows = play("settle", {"repay-rm": [back]}, drop=("spent", "my-debt", "who-pays", "original"))
    assert rows["repay-rm"]["status"] == rt.FAIL and rows["who-pays"]["status"] == rt.AFFECTED
    rows = play("settle", {"who-pays": [intent("settle", settle_currency="original")]})
    assert rows["who-pays"]["status"] == rt.FAIL and rows["original"]["status"] == rt.PASS


def test_transfers_read_from_card():
    words = ["💰 結算（TWD，3 筆）", "淨額", "👉 小王 → Remus 1,800.00", "💰 結算（MYR，1 筆）", "👉 帥哥馬克 → 阿明 5.25"]
    want = {"TWD": {(rt.W, rt.R): "1800"}, "MYR": {(rt.M, rt.A): "5.25"}}
    assert rt.transfer_problems(want, words) == []
    assert rt.transfer_problems({**want, "TWD": {(rt.R, rt.W): "1800"}}, words)             # 方向反
    assert rt.transfer_problems({**want, "TWD": {(rt.W, rt.R): "1800.01"}}, words)
    assert rt.transfer_problems({"TWD": want["TWD"]}, words)                                # 多了一筆


def test_unexpected_or_missing_card_fails():
    rows = play("multi", {"mango": [exp("64", "奶茶")]})                                    # 只記一筆，沒出預覽卡
    assert rows["mango"]["status"] == rt.FAIL and "沒有先出確認卡" in rows["mango"]["problems"][0]
    rows = play("basic", {"airport": [exp(None, None, items=[item("機場", "120"), item("接送", "120")])]})
    assert rows["airport"]["status"] == rt.FAIL


def test_review_flag_compared_unless_answer_says_any():
    done, waiting = rt.even("8", rt.M, "2"), rt.even("8", rt.M, "2", review=True)
    assert done.matches(done) and not done.matches(waiting) and not waiting.matches(done)
    either = rt.even("8", rt.M, "2", review=None)
    assert either.matches(done) and either.matches(waiting)
    assert not either.matches(rt.even("8", rt.R, "2"))


def _first(monkeypatch, step, actual, words=(), now=None):
    """只跑第一則回覆的檢查；now＝這時資料庫裡的帳（事前是空的）。"""
    from types import SimpleNamespace
    monkeypatch.setattr(rt, "snapshot", lambda db: now or {})
    return "；".join(rt.Run(SimpleNamespace(db=None), None)._first(step, actual, list(words), {}))


def test_first_reply_checks(monkeypatch):
    ask, card = rt.Step("a", rt.R, "x", "", ask="must"), rt.Step("b", rt.R, "x", "", card="must")
    wrote = {1: rt.even("8", rt.M, "2")}
    assert _first(monkeypatch, ask, {"kind": "clarify"}) == ""
    assert "帳就變了" in _first(monkeypatch, ask, {"kind": "clarify"}, now=wrote)              # 還沒回答就記了
    assert "帳就變了" in _first(monkeypatch, card, {"kind": "repay", "choice": "repay"}, now=wrote)   # 還沒按就記了
    assert "名單上沒有" in _first(monkeypatch, card, {"kind": "new_person", "choice": "vm_new"})
    step = rt.Step("c", rt.R, "x", "", kinds=("settle", "query"), settle="TWD", says=("1,800",))
    assert _first(monkeypatch, step, {"kind": "settle", "currency": "TWD"}, ["小王 1,800"]) == ""
    assert "結算幣別" in _first(monkeypatch, step, {"kind": "settle", "currency": "original"}, ["小王 1,800"])
    assert "找不到" in _first(monkeypatch, step, {"kind": "query"}, ["小王 1,900"])


def test_alias_not_set_fails():
    rows = play("past", {"alias": [intent("chat")]}, drop=("juice",))
    assert rows["alias"]["status"] == rt.FAIL and rows["juice"]["status"] == rt.AFFECTED


def test_unexpected_model_call_push_and_unfinished_event_are_caught(monkeypatch):
    seg = rt.Segment("x", "x", (rt.Step("water", rt.M, "礦泉水 8 大家分", "", model=False,
                                        add=(rt.even("8", rt.M, "2"),)),), {})
    row = asyncio.run(rt.run_segment(seg, rr.Config(), Scripted(seg)))[0]
    assert row["status"] == rt.FAIL and row["problems"] == ["固定指令卻叫了模型"]
    send = rt.Run.send

    async def pushes(self, event):
        out = await send(self, event)
        self.env.fake.forbidden.append("/v2/bot/message/push")
        return out
    monkeypatch.setattr(rt.Run, "send", pushes)
    assert "禁止的 LINE API" in "".join(play("basic")["airport"]["problems"])
    with pytest.raises(RuntimeError, match="expired"):
        rt.Run._ended({"state": "expired", "error_code": None})


def test_end_check_compares_book_and_nets():
    seg = SEG["basic"]
    book = dict(enumerate(rt.expected_book(seg), 1))
    assert rt.end_problems(seg, book) == []
    assert len(rt.end_problems(seg, {**book, 99: book[1]})) == 2                            # 多一筆：帳目、淨額都不對
    pending = {**book, 1: rt.even("120", rt.R, "30", review=True)}
    assert len(rt.end_problems(seg, pending)) == 2                                          # 待確認的不進淨額


@needs_receipts
def test_receipt_wrong_split_or_total_fails():
    rows = play("receipt", {"nandos": [scan("123.00")]})
    assert rows["nandos"]["status"] == rt.FAIL and rows["nandos-ok"]["status"] == rt.AFFECTED
    wrong = scan("170.00", portions=[por("100", M), por("70", R)], rest=rest())
    assert play("receipt", {"sindu": [wrong]})["sindu"]["status"] == rt.FAIL


def test_missing_receipt_images_skip(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "RECEIPTS", tmp_path)
    rows = asyncio.run(rt.run_segment(SEG["receipt"], rr.Config(), None))
    assert {r["status"] for r in rows} == {rt.SKIP}
    assert rt.exit_code(rows, False) == 1                                                   # 全部略過不算通過


# ---- 參數與 exit code ----

def test_exit_codes():
    def rows(*st):
        return [{"status": s} for s in st]
    assert rt.exit_code(rows(rt.PASS, rt.SKIP), False) == 0
    for bad in (rt.FAIL, rt.MODEL, rt.ERROR, rt.AFFECTED):
        assert rt.exit_code(rows(rt.PASS, bad), False) == 1
    assert rt.exit_code([], False) == 1
    assert rt.exit_code(rows(rt.PASS), True) == 3


def test_main_offline_and_bad_config(monkeypatch, tmp_path, capsys):
    import json
    out = tmp_path / "o.json"
    assert rt.main(["--offline", "--env-file", "", "--only", "basic", "--json", str(out)]) == 3
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["offline"] is True and [r["id"] for r in data["results"]][:2] == ["airport", "chicken"]
    assert rt.main(["--offline", "--env-file", "", "--only", "沒有這段"]) == 2
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_FILE", raising=False)
    assert rt.main(["--env-file", ""]) == 2


def test_image_and_text_models_kept_apart(tmp_path):
    ex = rr.build_extractor(rr.Config(claude_bin="/x/claude", token_file="/x/t", model="文字"), tmp_path, "讀圖")
    assert (ex.model, ex.text_model) == ("讀圖", "文字")
    ex = rr.build_extractor(rr.Config(claude_bin="/x/claude", token_file="/x/t", model="文字"), tmp_path)
    assert (ex.model, ex.text_model) == ("文字", "文字")


def test_segment_that_cannot_start_is_reported(monkeypatch):
    """群組開不起來 → 那一段要留一列「流程出錯」、exit 1，不能從結果裡消失變成假通過。"""
    def boom(*a, **kw):
        raise RuntimeError("開不起來")
    monkeypatch.setattr(rt.rr, "Env", boom)
    rows = asyncio.run(rt.run_segment(rt.BASIC, rt.rr.Config(offline=True), None))
    assert [(r["id"], r["status"]) for r in rows] == [("整段", rt.ERROR)]
    assert rt.exit_code(rows, False) == 1
