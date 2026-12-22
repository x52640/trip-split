"""帳目確認、修改、刪除；引用回覆機器人記帳訊息的固定格式。"""

from __future__ import annotations

import re
from datetime import date, timedelta

from .. import currency as cur
from .. import entries, group_conf, ledger, virtual
from .. import format as fmt
from ..config import Settings
from ..context import Ctx, Reply
from ..db import Database
from ..group_conf import trip_ref_of
from ..text_parser import normalize

from .common import _is_admin, _sender_ok, edit_url, entry_card, write
from .members import _members
from .repayment import repay_forbidden

EDIT_FORMAT = ("修改格式：改 #12 金額 84.60／改 #12 幣別 TWD／改 #12 日期 2027-01-12／"
               "改 #12 付款人 阿明／改 #12 分 阿明 小王／改 #12 說明 晚餐（還款改：收款人 Remus）\n"
               "指定金額：改 #12 分 阿明 100 我 小王（沒寫金額的人平分剩下的）；份數：改 #12 分 阿傑x2 我 小王；"
               "改回平分：改 #12 分 平分\n刪除：刪 #12\n"
               "或長按我那則記帳訊息「回覆」，直接打：金額 350／分 阿明 小王／分 阿明 100 我／平分／付款人 阿明／確認／刪")
SPLIT_AMOUNT = re.compile(r"(\d+(?:\.\d+)?)(?:元|塊)?")
SPLIT_WEIGHT = re.compile(r"(.*?)[xX×*＊]\s*(\d+)(?:份)?")      # 「阿傑x2」「阿傑 x2」＝阿傑出兩份（§8.4a）
EQUAL_WORDS = ("平分", "均分")


# ---- 確認、修改、刪除 ----

def confirm_expense(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    m = re.fullmatch(r"#?\s*(\d+)", arg)
    if not m:
        return Reply(["格式：確認 #12"], {"error": "format"})
    return confirm_seq(conn, settings, ctx, int(m[1]))


def confirm_seq(conn, settings: Settings, ctx: Ctx, seq: int) -> Reply:
    """打字「確認 #N」、按鈕、引用回覆「確認」共用；重複確認／已刪除各有自己的訊息。"""
    exp, err = _editable(conn, settings, ctx, seq, "確認")
    if err:
        return err
    if exp["status"] != "active":
        return Reply([f"#{seq} 已刪除，不用確認"], {"command": "confirm", "seq_no": seq, "error": "deleted"})
    if not exp["needs_review"]:
        return Reply([f"#{seq} 不需要確認（已經在結算裡了）"], {"command": "confirm", "seq_no": seq, "already": True})
    ledger.confirm_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, exp)
    return entry_card(conn, settings, ctx, Reply([f"✅ 已確認 #{seq}，已納入結算"], {"command": "confirm", "seq_no": seq}),
                      seq, ("✅ 已確認，已納入結算", "#1DB446"))


def _editable(conn, settings: Settings, ctx: Ctx, seq: int, verb: str):
    """回傳 (帳目列, None) 或 (None, 錯誤 Reply)。"""
    if not _sender_ok(conn, settings, ctx):
        return None, Reply([entries.NOT_REGISTERED], {"error": "not_registered"})
    exp = ledger.expense_by_seq(conn, ctx.group_id, seq)
    if exp is None:
        return None, Reply([f"找不到 #{seq}"], {"error": "not_found"})
    if exp["created_by"] != ctx.user_id and not _is_admin(settings, ctx):
        return None, Reply([f"只有建立者或管理員可以{verb} #{seq}"], {"error": "forbidden"})
    if exp["kind"] == "repayment" and verb in ("修改", "刪除"):
        payer, payee = _repayment_parties(conn, exp)
        if err := repay_forbidden(conn, settings, ctx, payer, payee):
            if err.result.get("error") == "forbidden":
                roster = entries.Roster(conn, ctx.group_id)
                names = [roster.label(mid) for mid in (payer, payee)
                         if virtual.is_virtual(roster.by_id[mid])]
                if names:
                    name = "、".join(names)
                    err.texts = [f"這筆是你之前代{name}登記的，你現在不是她的負責人了，請管理員修改"]
            return None, err
    return exp, None


def _repayment_parties(conn, exp) -> tuple[int, int]:
    payee = conn.execute("SELECT member_id FROM expense_shares WHERE expense_id=?",
                         (exp["expense_id"],)).fetchone()[0]
    return exp["payer_member_id"], payee


def delete_expense(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    m = re.fullmatch(r"#?\s*(\d+)", arg)
    if not m:
        return Reply([EDIT_FORMAT], {"error": "format"})
    return delete_seq(conn, settings, ctx, int(m[1]))


def delete_seq(conn, settings: Settings, ctx: Ctx, seq: int) -> Reply:
    exp, err = _editable(conn, settings, ctx, seq, "刪除")
    if err:
        return err
    if exp["status"] == "deleted":
        return Reply([f"#{seq} 已經刪除過了"], {"command": "delete", "seq_no": seq, "already": True})
    ledger.delete_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, exp)
    return Reply([f"🗑 已刪除 #{seq}（編號不再使用；結算已排除）"], {"command": "delete", "seq_no": seq})


def delete_ask(conn, settings: Settings, ctx: Ctx, seq: int) -> Reply:
    """刪除按鈕第一下：只問「確定刪除 #N？」，不寫帳。"""
    exp, err = _editable(conn, settings, ctx, seq, "刪除")
    if err:
        return err
    if exp["status"] == "deleted":
        return Reply([f"#{seq} 已經刪除過了"], {"command": "delete", "seq_no": seq, "already": True})
    v = ledger.expense_view(conn, ctx.group_id, seq)
    summary = " ".join(x for x in (v["description"] or v["merchant"] or "", fmt.money(v["currency"], v["amount_minor"]),
                                   f"{v['payer']} 付") if x)
    text = f"確定刪除 #{seq}（{summary}）？請按「確定刪除」，或打 @我 刪 #{seq}"
    msg = None
    if settings.settle_flex:
        from .. import flex
        msg = flex.delete_confirm_message(seq, summary, trip_ref_of(settings))
    from ..flex import postback_action, seq_data
    return Reply([text], {"command": "delete_ask", "seq_no": seq}, messages=[msg] if msg else None,
                 quick=[postback_action("確定刪除", seq_data("delete_yes", seq, trip_ref_of(settings)),
                                        f"（確定刪除 #{seq}）")])


def edit_expense(conn, settings: Settings, ctx: Ctx, arg: str) -> Reply:
    if (bare := re.fullmatch(r"#?\s*(\d+)", arg.strip())) and settings.liff_enabled:
        return edit_button_card(conn, settings, ctx, int(bare[1]))
    m = re.fullmatch(r"#?\s*(\d+)\s+(金額|幣別|日期|付款人|收款人|分|說明)\s*(.*)", arg)
    if not m or (not m[3].strip() and m[2] != "說明"):
        return Reply([EDIT_FORMAT], {"error": "format"})
    seq, field, value = int(m[1]), m[2], m[3].strip()
    exp, err = _editable(conn, settings, ctx, seq, "修改")
    if err:
        return err
    if exp["status"] != "active":
        return Reply([f"#{seq} 已刪除，不能修改"], {"error": "deleted"})
    is_repay = exp["kind"] == "repayment"
    if is_repay and field == "分":
        return Reply([f"#{seq} 是還款，請改收款人：改 #{seq} 收款人 Remus"], {"error": "edit_invalid"})
    if not is_repay and field == "收款人":
        return Reply([f"#{seq} 不是還款，要改分攤者請用：改 #{seq} 分 阿明 小王"], {"error": "edit_invalid"})
    changes: dict = {}
    participants = None
    split = None
    bad = None
    max_split = group_conf.max_split(conn, settings, ctx.group_id)     # 當下資料庫的上限（同一批指令剛改過也算）
    if field == "金額":
        word, v = None, value                         # 「金額 TWD 350」「金額 1200 日圓」＝連幣別一起改（別名表）
        if cm := re.match(rf"({cur.ALIAS_RX})\s*", value, flags=re.I):
            word, v = cm[1], value[cm.end():]
        elif cm := re.search(rf"\s*({cur.ALIAS_RX})$", value, flags=re.I):
            word, v = cm[1], value[:cm.start()]
        if word and cur.from_alias(word) is None:
            bad = f"不支援的幣別「{word}」，例：改 #12 金額 TWD 350"
        else:
            if word:
                changes["currency"] = cur.from_alias(word)
            try:
                changes["amount_minor"] = ledger.parse_amount_minor(
                    ledger.strip_thousands(v), changes.get("currency") or exp["currency"],
                    max_minor=settings.max_amount_minor)
            except ledger.AmountError as exc:
                bad = exc.message + "，例：改 #12 金額 84.60"
    elif field == "幣別":
        code = cur.from_alias(value) or (value if cur.is_supported(value) else None)   # 模型與 quote_form 給代碼（TRY 不是別名）
        if code is None:
            bad = f"不支援的幣別「{value}」（要寫支援的幣別，例：改 #12 幣別 TWD、改 #12 幣別 日圓）"
        else:
            changes["currency"] = code
    elif field == "日期":
        try:
            changes["occurred_on"] = date.fromisoformat(value).isoformat()
        except ValueError:
            bad = "日期格式：改 #12 日期 2027-01-12"
    elif field == "付款人":
        ids = _members(conn, ctx, value.split(), repayment=is_repay)
        if isinstance(ids, str) or len(ids) != 1:
            bad = ids if isinstance(ids, str) else "付款人只能一位，例：改 #12 付款人 阿明"
        else:
            changes["payer_member_id"] = ids[0]
    elif field == "收款人":
        ids = _members(conn, ctx, value.split(), repayment=True)
        if isinstance(ids, str) or len(ids) != 1:
            bad = ids if isinstance(ids, str) else "收款人只能一位"
        else:
            participants = ids
    elif field == "分":
        parsed = _split_args(conn, settings, ctx, exp, value)
        if isinstance(parsed, str):
            bad = parsed
        else:                                     # 人數上限交給 update_expense（名單是原本的子集 → 不套目前上限，§5.0）
            participants, fixed, weights = parsed  # 名字＋金額＝這人負擔這筆錢；沒寫金額的人按份數分剩下的（§8.4a）
            split = ledger.person_split(participants, fixed, weights)
    else:
        changes["description"] = value[:40] or None
    if bad:
        return Reply([bad], {"error": "edit_invalid"})
    if is_repay:
        payer, payee = _repayment_parties(conn, exp)
        if err := repay_forbidden(conn, settings, ctx, changes.get("payer_member_id", payer),
                                  participants[0] if participants is not None else payee):
            return err
    try:
        ledger.update_expense(conn, ctx.group_id, ctx.event_id, ctx.user_id, exp, changes, participants,
                              max_split=max_split, split=split,
                              max_amount_minor=settings.max_amount_minor)
    except ledger.SplitConflict as exc:                 # 改金額撞到指定金額：附〔✏️ 修改〕用表單一次改（§5.1）
        return split_conflict_reply(settings, ctx, seq, str(exc))
    except ledger.LedgerError as exc:
        return Reply([str(exc)], {"error": "edit_invalid"})
    return edited_reply(conn, settings, ctx, seq, {"command": "edit", "seq_no": seq, "field": field})


def split_conflict_reply(settings: Settings, ctx: Ctx, seq: int, text: str) -> Reply:
    """打字改帳一次只改一個欄位，撞到原本的指定金額（ledger.SplitConflict）→ 錯誤訊息＋〔✏️ 修改〕（同記帳卡那顆，
    開這筆的修改表單，總額與分攤一起改）。沒設定 LIFF → 只有文字（照舊）；沒開卡片 → 文字後面附連結。"""
    from .common import edit_url
    url = edit_url(settings, ctx.group_id, seq)
    result = {"error": "edit_invalid", "split_conflict": True, "edit_url": url}
    if not url:
        return Reply([text], result)
    if settings.settle_flex:
        from .. import flex
        from ..flex.entry_cards import EDIT_LABEL
        msg = flex.text_card(text, [flex.uri_button(EDIT_LABEL, url)], flex.RED)
        return Reply([text], result, messages=[msg] if msg else None)
    return Reply([f"{text}\n或用表單一次改：{url}"], result)


def edited_reply(conn, settings: Settings, ctx: Ctx, seq: int, result: dict) -> Reply:
    """改完的回覆（文字＋記帳卡）；打字「改 #N …」、引用回覆、LIFF〔✏️ 修改〕表單共用。"""
    v = ledger.expense_view(conn, ctx.group_id, seq)
    if v["kind"] == "repayment":
        reply = Reply(["✏️ 已修改 " + fmt.repayment_line(v)], result)
        return entry_card(conn, settings, ctx, reply, seq, ("✏️ 已修改還款", "#2F6FED"))
    text = fmt.expense_created(seq, v["description"], v["merchant"], v["currency"], v["amount_minor"],
                              v["payer"], v["shares"], v["needs_review"], [], v.get("split_note"))
    text = "✏️ 已修改" + ("（仍待確認，修改不等於確認）" if v["needs_review"] else "") + "\n" + text
    status = ("✏️ 已修改（仍待確認）", "#E8890C") if v["needs_review"] else ("✏️ 已修改", "#1DB446")
    return entry_card(conn, settings, ctx, Reply([text], result), seq, status)


def edit_button_card(conn, settings: Settings, ctx: Ctx, seq: int) -> Reply:
    """「@我 改 #12」（沒寫欄位）且有設定 LIFF：回這筆的記帳卡（含新的〔✏️ 修改〕按鈕）。
    舊卡上的按鈕過期（30 天）或卡片找不到時，隨時能用這個拿新的。"""
    exp, err = _editable(conn, settings, ctx, seq, "修改")
    if err:
        return err
    if exp["status"] != "active":
        return Reply([f"#{seq} 已刪除，不能修改"], {"error": "deleted"})
    from .. import liff
    where = "按卡片上的〔✏️ 修改〕開表單" if settings.settle_flex else f"開表單 {liff.edit_url(settings, ctx.group_id, seq)}"
    text = f"要改 #{seq}：{where}\n" + EDIT_FORMAT
    if exp["kind"] == "repayment":
        text = f"#{seq} 是還款，請打字改：改 #{seq} 金額 350／改 #{seq} 收款人 Remus"
    status = ("✏️ 要改什麼？按〔修改〕", "#2F6FED") if exp["kind"] != "repayment" else ("💸 還款（打字修改）", "#2F6FED")
    return entry_card(conn, settings, ctx, Reply([text], {"command": "edit_open", "seq_no": seq}), seq, status)


def quoted_receipt_card(conn, settings: Settings, ctx: Ctx, seq: int) -> Reply:
    """@ 引用已記帳的收據，但沒說要改什麼（空句子、閒聊、模型不能用或名額滿）→ 回這筆的記帳卡（含〔✏️ 修改〕；
    image-custom-split §5.2）。看卡不需要權限；按〔✏️ 修改〕、長按改帳照現有的改帳權限。
    回覆記成 edit_open → 送出後記住「訊息 id → #N」，長按這張卡跟長按原本的記帳卡一樣能改。"""
    exp = ledger.expense_by_seq(conn, ctx.group_id, seq)
    if exp is None or exp["status"] != "active":            # 讀到這裡之前被刪了：照已刪除的文字
        return Reply([f"這張圖已記為 #{seq}（已刪除）；如要重記請重新傳圖"], {"error": "image_selection"})
    state = "待確認" if exp["needs_review"] else "已入帳"
    how = "長按這則訊息回覆，打「金額 350」「分 阿明 100 我 小王」"
    if (url := edit_url(settings, ctx.group_id, seq)) is not None:
        how += "，或按〔✏️ 修改〕" if settings.settle_flex else f"，或開表單 {url}"   # 純文字沒有按鈕：給連結
    from ..flex import BLUE
    return entry_card(conn, settings, ctx, Reply([f"這張圖已記為 #{seq}（{state}）\n要改：{how}"],
                                                 {"command": "edit_open", "seq_no": seq, "quote": "receipt"}),
                      seq, _review_status(exp, f"📌 這張圖已記為 #{seq}", BLUE))


REVIEW_WARN = "⚠ 待確認，未納入結算"     # 同 flex.entry_bubble 沒給標題時的待確認標題（SPEC §8.6）


def _review_status(exp, title: str, color: str) -> tuple[str, str]:
    """自訂標題的記帳卡：待確認的帳標題前面保留「⚠ 待確認，未納入結算」、改橘色（不讓自訂標題蓋掉警告；
    同 edited_reply 的「已修改（仍待確認）」）。"""
    return (f"{REVIEW_WARN}｜{title}", "#E8890C") if exp["needs_review"] else (title, color)


FORM_FIELD_LABELS = {"分": "分法"}


def form_only_card(conn, settings: Settings, ctx: Ctx, seq: int, fields: list[str]) -> Reply:
    """引用改帳的確認卡要改同一筆兩個以上欄位而其中有分法 → 不出確認卡（run_lines 逐條執行，可能只改一半），
    請他用〔✏️ 修改〕表單一次改（image-custom-split §5.2）。沒有表單（沒設 LIFF）→ 請他一項一項改。"""
    names = [FORM_FIELD_LABELS.get(f, f) for f in sorted(fields, key=lambda f: f == "分")]   # 分法放最後
    what = names[0] if len(names) == 1 else "、".join(names[:-1]) + "和" + names[-1]
    url = edit_url(settings, ctx.group_id, seq)
    if url is None:
        return Reply([f"一次改{what}可能只改到一半，請一項一項改：長按記帳訊息回覆，先打「金額 350」，"
                       "再打「分 阿明 100 我 小王」"], {"error": "multi_field", "seq_no": seq})
    where = "按〔✏️ 修改〕" if settings.settle_flex else f"開表單 {url}"
    exp = ledger.expense_by_seq(conn, ctx.group_id, seq)
    if exp is None or exp["status"] != "active":            # 模型理解期間被刪了：不給修改按鈕
        return Reply([f"#{seq} 已刪除，不能修改"], {"error": "deleted", "seq_no": seq})
    title = f"一次改{what}請用表單"
    status = _review_status(exp, title, "#2F6FED") if exp is not None else (title, "#2F6FED")
    return entry_card(conn, settings, ctx, Reply([f"{title}：{where}"],
                                                 {"command": "edit_open", "seq_no": seq, "quote": "form"}),
                      seq, status)


def _split_args(conn, settings: Settings, ctx: Ctx, exp,
                value: str) -> tuple[list[int], dict[int, int], dict[int, int]] | str:
    """「分」的值 →（分攤者, 指定金額 {member_id: 份額}, 份數 {member_id: n}）；錯誤回字串（§8.4a）。
    - 「阿明 小王」：這些人平分（跟以前一樣）。
    - 「阿明 100 我 小王」「阿明100 小王200」：名字後面接金額＝指定這個人出多少；沒寫金額的人平分剩下的。
    - 「阿傑x2 我 小王」「阿傑 x2」：名字後面接 x／×＋數字＝這人出幾份（沒寫＝1 份），只用在沒指定金額的人。
    - 「平分」：原本的分攤者改回平分；「全部 平分」＝名單上全部人平分（最後的「平分」可省略）。"""
    words = [w for w in re.split(r"[\s、,，]+", value) if w]
    if words and words[-1] in EQUAL_WORDS:
        words = words[:-1]
        if not words:                                    # 只寫「平分」：原本這些人改回平分
            ids = [r["member_id"] for r in conn.execute(
                "SELECT member_id FROM expense_shares WHERE expense_id=? ORDER BY member_id", (exp["expense_id"],))]
            return ids, {}, {}
    ids: list[int] = []
    fixed: dict[int, int] = {}
    weights: dict[int, int] = {}
    last: list[int] = []                                 # 上一個名字對到的成員（金額、份數接在它後面）
    for w in words:
        if (m := SPLIT_WEIGHT.fullmatch(w)) and (not m[1] or not isinstance(_members(conn, ctx, [w]), list)):
            found = last if not m[1] else _members(conn, ctx, [m[1]])
            if not m[1] and not last:
                return f"份數 {w} 前面要寫是誰的，例：分 阿傑x2 我 小王"
            if isinstance(found, str):
                return found
            if m[1]:
                ids += found
                last = found
            if len(found) != 1:
                return "「全部」不能寫份數，請寫出每個人的名字"
            n = int(m[2])
            if not 1 <= n <= ledger.MAX_WEIGHT:
                return f"份數要是 1–{ledger.MAX_WEIGHT}，例：分 阿傑x2 我 小王"
            weights[found[0]] = n
            continue
        if m := SPLIT_AMOUNT.fullmatch(w):
            if len(last) != 1 or last[0] in fixed:
                return f"金額 {w} 前面要寫是誰的，例：分 阿明 100 我 小王"
            amount = m[1]
            who = last[0]
        else:
            found = _members(conn, ctx, [w])
            amount = None
            if isinstance(found, str) and (m := re.fullmatch(r"(.+?)(\d+(?:\.\d+)?)(?:元|塊)?", w)):
                found = _members(conn, ctx, [m[1]])          # 「阿明100」：名字黏著金額
                amount = m[2]
            if isinstance(found, str):
                return found
            ids += found
            last = found
            if amount is None:
                continue
            if len(found) != 1:
                return "「全部」不能指定金額，請寫出每個人的名字"
            who = found[0]
        try:
            fixed[who] = ledger.parse_amount_minor(amount, exp["currency"], max_minor=settings.max_amount_minor)
        except ledger.AmountError as exc:
            return exc.message + "，例：分 阿明 100 我 小王"
    if len(set(ids)) != len(ids):
        return "成員重複了"
    if not ids:
        return EDIT_FORMAT
    if set(weights) & set(fixed):
        return "已經寫了金額的人不用再寫份數，例：分 阿明 100 阿傑x2 我"
    return ids, fixed, weights


# ---- 引用回覆機器人的記帳結果訊息（不用 #N；沒 @ 時只認這幾個固定格式）----

_QV = r"(?:改成|改為|改为|改|換成|换成|變成|变成|=|:)?"          # 「幣別改成 X」「金額 = 350」的動詞（可省略）
_QSET = r"(?:改成|改為|改为|換成|换成|變成|变成)"                   # 沒寫欄位時要有明確的「改成」
_QCUR = cur.ALIAS_RX                                              # 幣別寫法：幣別表的別名
_QAMT = rf"(?:{cur.ALIAS_RX})?\s*[\d,]+(?:\.\d+)?(?:\s*(?:{cur.ALIAS_RX}))?"
QUOTE_FORMS = [
    (re.compile(r"(?:確認|确认)"), "確認"),
    (re.compile(r"(?:刪|删|刪除|删除)"), "刪"),
    (re.compile(rf"(?:金額|金额)\s*{_QV}\s*({_QAMT})", re.I), "金額"),
    (re.compile(rf"(?:幣別|币别|幣種|币种)\s*{_QV}\s*(\S+)", re.I), "幣別"),
    (re.compile(r"(?:(?:改成|改為|改为|改回|換成|换成|變成|变成)\s*)?(?:平分|均分)"), "平分"),
    (re.compile(r"(?:(?:改成|改為|改为|改回|換成|换成|變成|变成)\s*)?(?:大家|全部|全員)\s*(?:平分|均分|分)"), "全部平分"),
    (re.compile(r"分(?:\s+|(?=⟦))(.+)"), "分"),
    (re.compile(rf"(?:分攤者?|分摊者?|分攤的人)\s*{_QV}\s*(.+?)(?:\s*(?:平分|分))?"), "分"),
    (re.compile(rf"付款人\s*{_QV}\s*(\S+)"), "付款人"),
    (re.compile(rf"日期\s*{_QV}\s*(\d{{4}}-\d{{1,2}}-\d{{1,2}})"), "日期"),
    (re.compile(rf"(?:說明|说明|描述)\s*{_QSET}\s*(.+)"), "說明"),
    (re.compile(r"(?:說明|说明)\s+(.+)"), "說明"),
    # 沒寫欄位：「改成馬幣」「改成 350」「改成 阿明 小王 分」「改成阿明付」
    (re.compile(rf"(?:{_QSET}|改)\s*({_QCUR})", re.I), "幣別"),
    (re.compile(rf"{_QSET}\s*({_QAMT})", re.I), "金額"),
    (re.compile(rf"{_QSET}\s*(.+?)\s*(?:平分|分)"), "分"),
    (re.compile(rf"{_QSET}\s*(\S+?)\s*付"), "付款人"),
]


def quote_form(text: str) -> tuple[str, str] | None:
    """(欄位, 值)；不是固定格式 → None（沒 @ 的話交給 LLM 判斷是不是要改這筆，見 worker）。"""
    t = normalize(text)
    for rx, field in QUOTE_FORMS:
        if m := rx.fullmatch(t):
            value = m[1].strip() if m.groups() else ""
            if field in ("平分", "全部平分"):            # 改回平分（§8.4a）：原本的人／名單上全部人
                field, value = "分", "平分" if field == "平分" else "全部 平分"
            if field == "幣別":
                value = cur.from_alias(value) or value   # 馬幣／令吉／RM → MYR；日圓 → JPY；不支援的照原字（會回錯誤）
            return field, value
    return None


def ambiguous_reply(seqs: list[int]) -> Reply:
    """引用的訊息（記帳卡、分開記成多筆的收據）對到好幾筆：不猜，請他指定編號。"""
    nums = "、".join(f"#{s}" for s in seqs)
    return Reply([f"這則訊息有多筆（{nums}），請指定編號，例：@我 改 #{seqs[0]} 金額 350"],
                 {"command": "quote", "error": "ambiguous"})


def run_quote(db: Database, settings: Settings, ctx: Ctx, seqs: list[int], form: tuple[str, str]) -> Reply:
    """跟「改 #N …／確認 #N／刪 #N」走同一條路、同樣權限。"""
    field, value = form

    def go(conn) -> Reply:
        if len(seqs) != 1:
            return ambiguous_reply(seqs)
        seq = seqs[0]
        if field == "確認":
            reply = confirm_seq(conn, settings, ctx, seq)
        elif field == "刪":
            reply = delete_seq(conn, settings, ctx, seq)
        else:
            reply = edit_expense(conn, settings, ctx, f"#{seq} {field} {value}")
        reply.result.setdefault("quote", field)
        return reply
    return write(db, settings, ctx, go)
