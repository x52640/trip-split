"""逐項分的選擇先存在伺服器：存草稿的 API、照發訊者＋文字找回來、用過／過期／別人貼上、重啟重跑、不影響正在答的題。"""

from __future__ import annotations

import json

import pytest

from app import choices, deletion, item_drafts, item_split, ledger, liff
from app.commands import common
from app.context import JobClosed
from tests.conftest import GROUP, post_events, text_event
from tests.items_util import book, draft, draft_api, exp, items_read, page, shares, split_of, store
from tests.test_liff import form, make_app, settings, verifier  # noqa: F401
from tests.test_liff_items import outcome, picks_of, ready  # noqa: F401

AGAIN = "請從記帳卡重新開啟逐項分"
SIX = (("叻沙", "10.00"), ("炒粿條", "10.00"), ("白飯", "10.00"), ("啤酒", "20.00"), ("茶", "20.00"), ("冰", "10.00"),
       ("湯", "30.00"))


def drafts(bot) -> list:
    return bot.rows("SELECT * FROM pending_choices WHERE kind=? ORDER BY created_at", (item_drafts.KIND,))


def sql(bot, text: str, args=()):
    with bot.db() as conn:
        conn.execute(text, args)
        conn.commit()


# ---- 文字 ----

def words(bot, client, settings, **who) -> str:
    return draft(client, settings, picks_of(bot, **who))


def test_text_has_no_code(ready, client, settings):
    assert words(ready, client, settings, i5=["小王", "阿傑"], i4=["阿明"], i1=["阿明"]) == (
        "🧾 逐項分 #1\n阿明：叻沙、啤酒\n小王：榴槤冰（2 人分）\n阿傑：榴槤冰（2 人分）\n其他大家平分")
    assert words(ready, client, settings) == "🧾 逐項分 #1\n大家平分"
    all_picked = words(ready, client, settings, **{f"i{i}": ["阿明"] for i in range(1, 6)})
    assert all_picked == "🧾 逐項分 #1\n阿明：叻沙、炒粿條、白飯 x4、啤酒、榴槤冰"       # 剛好 5 樣全列；沒有剩下的
    everyone = words(ready, client, settings, i1=["Remus", "阿明", "小王", "阿傑"], i2=["阿明"])
    assert everyone == "🧾 逐項分 #1\n阿明：炒粿條\n其他大家平分"                     # 每個人都選＝大家
    assert not any(liff.has_items_code(r["payload"]) for r in drafts(ready))


def test_more_than_five(ready, client, settings):
    store(ready, read=items_read(*SIX))
    text = words(ready, client, settings, **{f"i{i}": ["阿明"] for i in range(1, 7)})
    assert text == "🧾 逐項分 #1\n阿明：叻沙、炒粿條、白飯、啤酒、茶 等 6 樣\n其他大家平分"


def big(people: int, name: str, item: str) -> tuple[dict, dict]:
    ids = list(range(1, people + 1))
    return ({"seq": 999999999, "ver": "0123456789", "tr": "ab12cd", "pool": ids,
             "members": [{"id": m, "name": name} for m in ids],
             "items": [{"i": i, "n": item, "a": 1} for i in range(1, 61)]},
            {i: ids[i % 2:] for i in range(1, 61)})


def utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def test_longest_text_fits_line_limit():
    """12 人、60 樣、名字品名都 20 個表情符號（LINE 一個算 2）：5 樣全列也放得下。"""
    data, picks = big(12, "😀" * 20, "🍜" * 20)
    text = liff.format_items(data, picks)
    assert utf16(text) <= 5000 and len(text.split("\n")) == 13
    assert text.split("\n")[2].count("🍜" * 20) == 5 and text.split("\n")[2].endswith(" 等 60 樣")


def test_too_many_people_list_fewer_items_each():
    """停用的人也還在帳上：超過上限就每人少列幾樣，人不能少、不能切到一半。"""
    data, picks = big(30, "😀" * 20, "🍜" * 20)
    text = liff.format_items(data, picks)
    lines = text.split("\n")
    shown = lines[1].count("🍜" * 20)
    assert utf16(text) <= 5000 and len(lines) == 31 and 0 < shown < 5
    assert all(line.count("🍜" * 20) == shown and "等 " in line for line in lines[1:])
    more = "\n".join([lines[0], *item_split.note_lines([{"n": it["n"], "m": picks[it["i"]]} for it in data["items"]],
                                                       data["pool"], lambda _m: "😀" * 20, shown + 1)])
    assert utf16(more) > 5000                                         # 再多列一樣就放不下
    text = liff.format_items(*big(90, "😀" * 20, "🍜" * 20))
    assert utf16(text) <= 5000 and text.split("\n")[1] == "😀" * 20 + "：等 30 樣"
    assert liff.MAX_TEXT == 5000


def test_exact_limit():
    data = {"seq": 1, "pool": [1], "members": [{"id": 1, "name": "甲"}], "items": [{"i": 1, "n": "麵", "a": 1}]}
    text = liff.format_items(data, {1: [1]})
    for limit, want in ((utf16(text), text), (utf16(text) - 1, "🧾 逐項分 #1\n甲：等 1 樣")):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(liff, "MAX_TEXT", limit)
            assert liff.format_items(data, {1: [1]}) == want


# ---- 存草稿的 API ----

def test_saving_changes_nothing(ready, client, settings):
    before = (dict(exp(ready)), shares(ready), split_of(ready))
    words(ready, client, settings, i4=["阿明"])
    assert (dict(exp(ready)), shares(ready), split_of(ready)) == before
    (row,) = drafts(ready)
    assert (row["state"], row["resolved_at"], row["user_id"], row["group_id"]) == ("done", None, "Uuser1", GROUP)
    minutes = choices.parse_iso(row["expires_at"]) - choices.parse_iso(row["created_at"])
    assert minutes.total_seconds() == 30 * 60


@pytest.mark.parametrize("over,status", [
    ({"id_token": "bad"}, 401), ({"id_token": "tok-stranger"}, 403), ({"tr": "ffffff"}, 403), ({"tr": None}, 403),
    ({"t": "bad"}, 403), ({"e": "9"}, 409), ({"e": None}, 400), ({"id_token": "tok-ming"}, 409),
    ({"ver": "ffffffffff"}, 409),
])
def test_same_checks_as_opening_the_page(ready, client, settings, verifier, over, status):
    verifier.users["tok-ming"] = "Uming"                             # 成員，但不是建立者或管理員
    r = draft_api(client, settings, {}, **over)
    assert r.status_code == status and r.json()["error"] and r.headers["cache-control"] == "no-store"
    assert drafts(ready) == []


def test_not_member_or_disabled_group(ready, client, settings):
    ver = page(client, settings)["ver"]
    sql(ready, "UPDATE members SET active=0 WHERE nickname='Remus'")
    assert draft_api(client, settings, {}, ver=ver).status_code == 403
    sql(ready, "UPDATE members SET active=1")
    sql(ready, "UPDATE group_settings SET enabled=0")
    assert draft_api(client, settings, {}, ver=ver).status_code == 403
    assert drafts(ready) == []


def test_route_404_when_liff_off(client):
    assert client.post("/liff/api/items/draft", json={}).status_code == 404


@pytest.mark.parametrize("picks", [
    None, [], "x", {"0": []}, {"6": []}, {"01": []}, {"1.0": []}, {"x": []}, {"1²": []}, {"²": []}, {"1": None}, {"1": "2"},
    {"1": [99999]}, {"1": [True]}, {"1": ["{ming}"]}, {"1": [1.0]}, {"1": ["dup"]},
])
def test_bad_picks(ready, client, settings, picks):
    ming = ready.member_id("阿明")
    if picks == {"1": ["{ming}"]}:
        picks = {"1": [str(ming)]}
    elif picks == {"1": ["dup"]}:
        picks = {"1": [ming, ming]}
    r = draft_api(client, settings, picks)
    assert r.status_code == 400 and "格式不對" in r.json()["error"] and drafts(ready) == []


def test_size_limit(ready, client, settings):
    """60 樣各選十幾個人放得下（別的表單上限 4096 不夠）；再大不收。"""
    ver = page(client, settings)["ver"]
    assert draft_api(client, settings, {}, ver=ver, pad="x" * 12000).status_code == 200
    assert draft_api(client, settings, {}, ver=ver, pad="x" * 16384).status_code == 413


def test_not_ready_receipt(ready, client, settings):
    ver = page(client, settings)["ver"]
    store(ready, read=items_read(total="99.00"), ok=False)
    r = draft_api(client, settings, {}, ver=ver)
    assert (r.status_code, r.json()["error"]) == (409, liff.ITEMS_MISMATCH)
    sql(ready, "UPDATE expenses SET raw_extraction='{}'")
    r = draft_api(client, settings, {}, ver=ver)
    assert r.status_code == 409 and "還沒有 #1 的收據品項" in r.json()["error"] and drafts(ready) == []


@pytest.mark.parametrize("change", ["UPDATE groups SET trip_ref='zz99zz'", "UPDATE group_settings SET enabled=0"])
def test_trip_ended_while_saving(ready, client, settings, change):
    """檢查完、存之前剛好結束這趟或停用：不留東西在新的一趟。"""
    data = page(client, settings)
    sql(ready, change)
    assert item_drafts.save(client.app_state.worker.db, GROUP, "Uuser1", data, {}) is None and drafts(ready) == []


def test_api_when_trip_ended_while_saving(ready, client, settings, monkeypatch):
    ver = page(client, settings)["ver"]
    monkeypatch.setattr(item_drafts, "save", lambda *_a: None)
    r = draft_api(client, settings, {}, ver=ver)
    assert r.status_code == 403 and "過期" in r.json()["error"]


# ---- 存 → 送 → 改帳 ----

def test_save_send_write(ready, client, settings):
    text = words(ready, client, settings, i4=["阿明"], i5=["小王", "阿傑"])
    form(ready, f"  {text}\n", "S1")                                 # 前後空白不算
    assert outcome(ready, "S1")["seq_no"] == 1 and "error" not in outcome(ready, "S1")
    assert shares(ready) == {"Remus": 1750, "阿明": 4750, "小王": 2250, "阿傑": 2250}
    assert drafts(ready)[0]["resolved_at"]


def test_pasted_with_other_line_breaks(ready, client, settings):
    text = words(ready, client, settings, i4=["阿明"]).replace("\n", "\r\n")
    form(ready, text, "S1")
    assert "error" not in outcome(ready, "S1") and shares(ready)["阿明"] == 5000
    form(ready, text, "S2")                                          # 用過的也認得出來：給連結
    refused(ready, (shares(ready), split_of(ready)), "S2")


def refused(bot, before, eid="S1", link=True) -> None:
    assert outcome(bot, eid)["error"] == "no_draft" and (shares(bot), split_of(bot)) == before
    out = bot.line.texts()[-1]
    assert out.startswith(AGAIN) and ("/items?t=" in out) is link, out


@pytest.fixture
def before(ready):  # noqa: F811
    return shares(ready), split_of(ready)


@pytest.mark.parametrize("user", ["Uming", "Uboss"])
def test_someone_else_pastes_the_text(ready, before, client, settings, user):
    """身分只認發訊者：別人（連管理員也一樣）貼同一段文字不會改，也不會把本人的用掉。"""
    text = words(ready, client, settings, i4=["阿明"])
    form(ready, text, "S1", user)
    refused(ready, before)
    form(ready, text, "S2")
    assert "error" not in outcome(ready, "S2") and shares(ready)["阿明"] == 5000


def test_draft_from_another_group_is_not_used(ready, before, client, settings):
    """同一個人在別的群組存的、文字剛好一樣：不算這個群組的，也認不出是哪一趟。"""
    text = words(ready, client, settings, i4=["阿明"])
    sql(ready, "INSERT INTO groups (group_id, created_at, trip_ref) VALUES ('Cother', 'x', ?)", (ready.tr,))
    sql(ready, "UPDATE pending_choices SET group_id='Cother'")
    form(ready, text, "S1")
    refused(ready, before, link=False)
    assert drafts(ready)[0]["resolved_at"] is None


def test_typed_by_hand(ready, before, client, settings):
    """沒有草稿：不知道是哪一趟的，不給連結。"""
    form(ready, "🧾 逐項分 #1\n阿明：啤酒", "S1")
    refused(ready, before, link=False)
    text = words(ready, client, settings, i4=["阿明"])
    form(ready, text + "、叻沙", "S2")                                # 改過一個字也不行
    refused(ready, before, "S2", link=False)


def test_expired(ready, before, client, settings):
    text = words(ready, client, settings, i4=["阿明"])
    sql(ready, "UPDATE pending_choices SET expires_at='2020-01-01T00:00:00.000Z'")
    form(ready, text, "S1")
    refused(ready, before)
    words(ready, client, settings, i5=["阿明"])                      # 下次存的時候清掉過期的
    assert [json.loads(r["payload"])["text"] for r in drafts(ready)] == ["🧾 逐項分 #1\n阿明：榴槤冰\n其他大家平分"]


def test_old_trip_gives_no_link(ready, before, client, settings):
    text = words(ready, client, settings, i4=["阿明"])
    sql(ready, "UPDATE pending_choices SET payload=json_set(payload, '$.tr', 'ffffff'), resolved_at='x'")
    form(ready, text, "S1")
    refused(ready, before, link=False)


def test_draft_content_is_checked_again(ready, before, client, settings):
    """草稿內容不可信：旅程、版本、編號照樣重驗。"""
    code = f"🧾 逐項分 #1\n｜項 4-{ready.member_id('阿明')}｜版本 {{ver}}｜旅程碼 {{tr}}"
    ver = page(client, settings)["ver"]
    for eid, bad, error in (("S1", code.format(ver=ver, tr="ffffff"), "stale_trip"),
                            ("S2", code.format(ver="f" * 10, tr=ready.tr), "stale_version"),
                            ("S3", code.format(ver=ver, tr=ready.tr).replace("項 4-", "項 9-"), "bad_picks"),
                            ("S4", "壞掉", "liff_format")):
        text = words(ready, client, settings)
        sql(ready, "UPDATE pending_choices SET payload=json_set(payload, '$.code', ?)", (bad,))
        form(ready, text, eid)
        assert outcome(ready, eid)["error"] == error and (shares(ready), split_of(ready)) == before


def test_message_sent_twice_changes_once(ready, client, settings):
    text = words(ready, client, settings, i4=["阿明"])
    form(ready, text, "S1")
    after, audits = shares(ready), ready.rows("SELECT COUNT(*) FROM audit_log")[0][0]
    replies = len(ready.line.replies)
    post_events(client, [text_event(eid="S1", text=text)])            # LINE 重送同一個事件：不處理、不再回話
    ready.drain()
    assert len(ready.line.replies) == replies and "error" not in outcome(ready, "S1")
    form(ready, text, "S2")                                           # 自己再貼一次
    refused(ready, (after, split_of(ready)), "S2")
    assert ready.rows("SELECT COUNT(*) FROM audit_log")[0][0] == audits


def test_restart_in_the_middle_is_not_used_up(ready, before, client, settings, monkeypatch):
    """改帳的交易沒完成就重啟：草稿跟著退回，同一個事件重跑照樣改成，只改一次。"""
    text = words(ready, client, settings, i4=["阿明"])

    def crash(*_a):
        raise JobClosed("S1")
    with monkeypatch.context() as mp:
        mp.setattr(common, "close_job", crash)
        form(ready, text, "S1")
    assert (shares(ready), split_of(ready)) == before and drafts(ready)[0]["resolved_at"] is None
    assert client.app_state.worker.recover()["requeued"] == 1
    ready.drain()
    assert "error" not in outcome(ready, "S1") and shares(ready)["阿明"] == 5000
    assert ready.rows("SELECT COUNT(*) FROM audit_log WHERE action='update'")[0][0] == 1


def test_two_drafts_each_text_finds_its_own(ready, client, settings):
    first = words(ready, client, settings, i4=["阿明"])
    second = words(ready, client, settings, i4=["小王"])
    form(ready, first, "S1")
    assert shares(ready)["阿明"] == 5000
    form(ready, second, "S2")                                         # 第二份是改之前開的網頁
    assert outcome(ready, "S2")["error"] == "stale_version" and shares(ready)["阿明"] == 5000


def test_same_text_uses_the_last_one(ready, client, settings):
    """只差在沒列出來的第 6 樣（文字一模一樣）：用最後存的，而且舊的不能之後又被用到。"""
    store(ready, read=items_read(*SIX))
    five = {f"i{i}": ["阿明"] for i in range(1, 6)}
    old = words(ready, client, settings, **five, i6=["阿明"])
    new = words(ready, client, settings, **five, i7=["阿明"])
    assert old == new and len(drafts(ready)) == 1
    form(ready, new, "S1")
    assert [bool(it["m"]) for it in split_of(ready)["items"]] == [True] * 5 + [False, True]
    form(ready, old, "S2")
    refused(ready, (shares(ready), split_of(ready)), "S2")


def test_unchanged_also_uses_it_up(ready, client, settings):
    text = words(ready, client, settings)
    form(ready, text, "S1")
    assert outcome(ready, "S1")["unchanged"] is True and drafts(ready)[0]["resolved_at"]


def test_other_persons_same_text_is_kept(ready, client, settings, verifier):
    """同樣文字、不同人的草稿互不影響。"""
    verifier.users["tok-boss"] = "Uboss"
    sql(ready, "UPDATE members SET registered=1, active=1 WHERE line_user_id='Uboss'")
    words(ready, client, settings, i4=["阿明"])
    db, data = client.app_state.worker.db, page(client, settings)
    item_drafts.save(db, GROUP, "Uboss", data, picks_of(ready, i4=["阿明"]))
    assert sorted(r["user_id"] for r in drafts(ready)) == ["Uboss", "Uuser1"]


# ---- 不是問題：不影響正在答的題 ----

def test_open_question_survives(ready, client, settings):
    """有一題還沒答（哪個幣別）：存草稿、送出之後題目還在，打字照樣答得到。"""
    ready.send("宵夜 $300 全部分")
    (q,) = ready.rows("SELECT * FROM pending_choices WHERE state='open'")
    words(ready, client, settings, i5=["小王"])
    text = words(ready, client, settings, i4=["阿明"])
    form(ready, text, "S1")
    with ready.db() as conn:
        assert choices.latest_open(conn, GROUP, "Uuser1")["choice_id"] == q["choice_id"]
    assert len(drafts(ready)) == 2
    assert "#2" in ready.send("MYR")
    assert ready.rows("SELECT state FROM pending_choices WHERE choice_id=?", (q["choice_id"],))[0][0] == "done"


def test_new_question_leaves_the_draft_alone(ready, client, settings):
    text = words(ready, client, settings, i4=["阿明"])
    ready.send("宵夜 $300 全部分")                                    # 出新題會作廢舊題：草稿不算
    form(ready, text, "S1")
    assert "error" not in outcome(ready, "S1") and shares(ready)["阿明"] == 5000


# ---- 跟著刪 ----

def test_deleted_with_trip_and_group(ready, client, settings):
    assert ("pending_choices", "group_id=?") in deletion.TRIP_TABLES and ("pending_choices", "group_id=?") in deletion._DELETE_ORDER
    words(ready, client, settings)
    deletion.delete_group(client.app_state.settings, client.app_state.worker.db, GROUP, "manual")
    assert drafts(ready) == []


def test_deleted_when_trip_ends(ready, client, settings):
    from tests.test_trip_purge import at_of, tap
    text = words(ready, client, settings, i4=["阿明"])
    ready.n = 100
    tap(ready, f"cmd=purge&step=end&tr={ready.tr}")
    assert "上一趟已結束" in tap(ready, f"cmd=purge&step=end_yes&tr={ready.tr}&at={at_of(ready, 'end_yes')}")
    assert drafts(ready) == []
    form(ready, text, "S1")
    assert outcome(ready, "S1")["error"] == "no_draft" and "/items?t=" not in ready.line.texts()[-1]


# ---- 記帳卡 ----

def texts_of(node) -> list[tuple[str, str]]:
    """卡片裡的字（文字, 大小），由上到下。"""
    if isinstance(node, list):
        return [t for x in node for t in texts_of(x)]
    if not isinstance(node, dict):
        return []
    own = [(node["text"], node["size"])] if node.get("type") == "text" else []
    return own + texts_of([v for v in node.values() if isinstance(v, (dict, list))])


def test_card_lists_items_under_each_person_flex_on(ready, client, settings):
    form(ready, words(ready, client, settings, i4=["阿明"], i5=["小王", "阿傑"]), "S1")
    body = texts_of(ready.line.replies[-1]["messages"][0]["contents"]["body"])
    at = body.index(("分攤（自訂）", "xxs"))
    assert body[at + 1:] == [("Remus", "xs"), ("17.50", "xs"), ("阿明", "xs"), ("47.50", "xs"), ("啤酒", "xxs"),
                             ("小王", "xs"), ("22.50", "xs"), ("榴槤冰（2 人分）", "xxs"),
                             ("阿傑", "xs"), ("22.50", "xs"), ("榴槤冰（2 人分）", "xxs"), ("其他大家平分", "xxs")]
    small = [c for c in ready.line.replies[-1]["messages"][0]["contents"]["body"]["contents"]
             if c.get("text") in ("啤酒", "榴槤冰（2 人分）", "其他大家平分")]
    assert len(small) == 4 and all(c["wrap"] is True for c in small)          # 品項多時要換行，不能被切掉


@pytest.mark.parametrize("group", [5, 12])
def test_biggest_card_fits(group):
    """12 人、名字 20 字、60 樣（最長的品名、每樣好幾個人分）：完整卡與精簡卡都放得下。"""
    from app import flex
    from app.card_samples import custom_card
    names = {m: f"超級無敵霹靂長的暱稱第{m}號朋友九十個字" [:20] for m in range(1, 13)}
    ids = list(names)
    items = [{"n": "超級豪華海鮮大餐含龍蝦帝王蟹拼盤 x99"[:20], "a": 1000 + i, "m": ids[i % 3:]} for i in range(59)]
    items.append({"n": "湯", "a": 100, "m": []})
    got, split = item_split.item_split(99999999, 1, items, ids, 1)
    card = dict(custom_card(9999, 99999999, 1, got, split, "晚" * 40, names=names, review=True),
                **ledger.item_notes(split, got, names.get), group_size=group, everyone=True, status=None)
    msg = flex.entry_message([card], "記帳")
    assert msg is not None
    text = json.dumps(msg, ensure_ascii=False)
    assert "等 59 樣" in text and "其他大家平分" in text and text.count("（10 人分）") >= 10


def test_share_line_in_web_ledger_and_report(ready, client, settings):
    from app import group_conf, ledger_web, report
    form(ready, words(ready, client, settings, i4=["阿明"]), "S1")
    note = "阿明：啤酒；其他大家平分"
    assert f"（{note}）" in ready.line.texts()[-1] and f"（{note}）" in ready.send("明細")
    gs = group_conf.for_group(client.app_state.worker.db, settings, GROUP)
    with ready.db() as conn:
        (row,) = ledger_web.build(conn, gs, GROUP, None)["expenses"]
    assert row["split_note"] == note
    assert f"分攤說明：{note}" in report._expense(row, {"categories": {}}, lambda m: str(m), {})
