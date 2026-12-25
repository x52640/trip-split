"""匯款與還款網頁（joint-settlement §5.5，JS-01；收款帳號 remittance-info，RI-01）：結算卡、網頁帳本〔匯款帳號・登記還款〕→ 勾選 → 以本人名義送一則訊息 → 登記。

- 開頁：POST /liff/api/repay（main.py）→ page_data（唯讀、同一個讀取交易）：照群組設定重算最新結算，只列開頁的人能登記的
  轉帳，每筆附上要送的訊息（格式與簽章在 app/liff.py）。不連網：匯率只用存下來的，跟網頁帳本一樣。
  要付錢的人另外看得到收款方的帳號（_pay_to）；最下面是自己的收款帳號（_mine），改它走 POST /liff/api/remit（app/remit.py）。
- 送出：「💸 登記還款：…｜登記碼 …」→ 機器人免 @ 辨識 → liff_repay，身分是 webhook 的發訊者。四步檢查與登記都在呼叫端的
  同一個寫入交易裡，網頁帶來的內容全部重驗；合併結算要登記得過，匯率一定都是管理員設的，所以也不用連網。

「結算單位」（unit）：一起結算的人是同一個單位（app/joint.py），沒有的話自己一個。誰能登記（role）、記誰的名字（party）、
已登記過（recorded）、欠款夠不夠（covers）都從 unit 來。轉帳上的編號是單位的代表，畫面一律寫單位名稱。
"""

from __future__ import annotations

import dataclasses

from .. import currency as cur
from .. import group_conf, joint, ledger, liff, remit, settle, virtual
from ..config import Settings
from ..context import Ctx, Reply

from .liff_family import _trip_ok, page_trip
from .repayment import record_repay, repay_forbidden
from .settle_fx import compute, target_code, unfixed

COMMAND = "liff_repay"
PAYER, PAYEE, OTHER = "payer", "payee", "other"          # 開頁的人是付錢的、收錢的、代別人登記的（負責人、管理員）
NOTHING = "這次沒有登記"
REOPEN = "請按〔看最新結算〕，再按〔匯款帳號・登記還款〕重新登記"


# ---- 結算單位 ----

def unit(conn, group_id: str, member_id: int) -> tuple[int, ...]:
    """跟 member_id 一起結算的人（含自己）；沒有 → 只有他自己。"""
    return joint.unit_ids(joint.units(conn, group_id), member_id)


def _sender_id(conn, ctx: Ctx) -> int | None:
    row = ledger.member_by_user(conn, ctx.group_id, ctx.user_id or "")
    return row["member_id"] if row is not None and row["registered"] and row["active"] else None


def role(conn, settings: Settings, ctx: Ctx, payer: int, payee: int) -> str | None:
    """ctx.user_id 能不能登記這筆轉帳、是哪一種人；不能 → None。資格只看 repay_forbidden（登記時用同一條），
    看的是實際會記的兩個人（party）：單位裡的人都能登記，不是只有代表。"""
    if repay_forbidden(conn, settings, ctx, party(conn, ctx, payer), party(conn, ctx, payee)) is not None:
        return None
    me = _sender_id(conn, ctx)
    if me in unit(conn, ctx.group_id, payer):
        return PAYER
    return PAYEE if me in unit(conn, ctx.group_id, payee) else OTHER


def party(conn, ctx: Ctx, rep: int) -> int:
    """帳上記誰：發訊者在這個單位裡就記他，否則記代表。"""
    me = _sender_id(conn, ctx)
    return me if me in unit(conn, ctx.group_id, rep) else rep


def recorded(conn, group_id: str, payer: int, payee: int, after: int, currency: str | None) -> int | None:
    """開頁之後（#編號 > after）已有付方單位 → 收方單位、沒刪除的還款 → 它的 #編號。不看金額；
    currency＝None（合併）不管幣別，否則只看同幣別。"""
    a, b = unit(conn, group_id, payer), unit(conn, group_id, payee)
    row = conn.execute(
        f"SELECT e.seq_no FROM expenses e JOIN expense_shares s ON s.expense_id=e.expense_id "
        f"WHERE e.group_id=? AND e.kind='repayment' AND e.status='active' AND e.seq_no>? "
        f"AND e.payer_member_id IN ({','.join('?' * len(a))}) AND s.member_id IN ({','.join('?' * len(b))}) "
        f"AND (? IS NULL OR e.currency=?) ORDER BY e.seq_no LIMIT 1",
        (group_id, after, *a, *b, currency, currency)).fetchone()
    return row["seq_no"] if row is not None else None


def covers(conn, group_id: str, derivs, currency: str, payer: int, payee: int, amount: int) -> bool:
    """付方單位現在還欠 ≥ amount，而且收方單位現在應收 ≥ amount；台幣的單子湊過整數元，容許差不到 1 元
    （settle.slack；看的是沒湊整的淨額：別人先還之後，湊整後的數字可能差 1 元）。不看這筆還在不在最新的轉帳配對裡
    （別人先登記後配對可能換對象，照舊卡轉了帳的人仍要能登記）。"""
    d = next((d for d in derivs if d.currency == currency), None)
    if d is None:
        return False
    net = d.balances
    owes = -sum(net.get(m, 0) for m in unit(conn, group_id, payer))
    due = sum(net.get(m, 0) for m in unit(conn, group_id, payee))
    extra = settle.slack(currency)
    return min(owes, due) > 0 and min(owes, due) + extra >= amount


def _on_roster(conn, group_id: str, member_id: int) -> bool:
    row = conn.execute("SELECT * FROM members WHERE group_id=? AND member_id=?", (group_id, member_id)).fetchone()
    return row is not None and bool(row["registered"]) and not virtual.is_void(row)


# ---- 匯率還沒固定 ----

def _fix_buttons_text(codes: list[str]) -> str:
    return "、".join(f"〔固定 {c} 匯率〕" for c in codes)


# ---- 開頁資料 ----

def _say(who: str, payer: str, payee: str) -> str:
    if who == PAYER:
        return f"我已經把錢轉給{payee}了"
    return "我收到這筆錢了" if who == PAYEE else f"{payer}已經把錢轉給{payee}了"


def _pay_to(rows: dict, names: dict, me: int | None, payer_ids, payee_ids) -> dict | None:
    """要付錢的人看到的收款帳號：{"accounts": [{who, bank, account}], "note": 一句說明}；沒資格看 → None（呼叫端不放這個欄位）。"""
    if not remit.can_see(rows, me, payer_ids, payee_ids):
        return None
    people = remit.holders(rows, payee_ids)
    cared = "、".join(str(names[h.cared["member_id"]]) for h in people if h.cared is not None)
    if not people:                                   # 代加入的人、現在沒有有效的負責人
        who = "、".join(str(names[i]) for i in payee_ids)
        return {"accounts": [], "note": f"{who}現在沒有人負責，沒有收款帳號，請先在群組問清楚要轉給誰"}
    if all(h.row["member_id"] == me for h in people):    # 自己負責的人之間（例：你 → 你負責的奶奶）
        return {"accounts": [], "note": f"{cared}由你負責，收款帳號就是你自己的"}
    accounts = []
    for h in remit.shown(rows, payee_ids):
        n = names[h.row["member_id"]]
        accounts.append({"who": f"{n}的帳號（{names[h.cared['member_id']]}由{n}負責）" if h.cared is not None else str(n),
                         "bank": h.row["remit_bank"] or "", "account": h.row["remit_account"]})
    if accounts:
        return {"accounts": accounts, "note": "轉給其中一位就好" if len(accounts) > 1 else ""}
    who = "、".join(str(names[h.row["member_id"]]) for h in people)
    can_fill = [h for h in people if h.row["registered"] and h.row["active"]]
    if not can_fill:                                 # 停用、離開的人填不了：不叫人去等他
        return {"accounts": [], "note": f"{who}沒有填收款帳號，請直接問{'他' if len(people) == 1 else '他們'}"}
    fill = "他" if len(people) == 1 else "他們其中一位"
    return {"accounts": [], "note": f"{who}{'' if len(people) == 1 else '都'}還沒填收款帳號，請{fill}打開這一頁填寫"
                                    + (f"（{cared}由{who}負責）" if cared else "")}


def _mine(row) -> dict:
    """「我的收款帳號」這塊（只給本人）。edit＝False：停用的本人，只能清除。"""
    return {"bank": row["remit_bank"] or "", "account": row["remit_account"] or "", "edit": bool(row["active"])}


def page_data(db, settings: Settings, group_id: str, user_id: str, mine: bool = False) -> dict | str | None:
    """開頁的資料（唯讀；不含任何 userId）。群組沒啟用 → "disabled"；開頁的人不是已登記、啟用的成員也不是管理員 → None。
    status：list（items 可勾）／wait（先固定匯率）／none（沒有他能登記的）／mine（只有我的收款帳號：mine＝True，或停用的本人）。
    mine 這塊只給已登記的本人（還沒登記的管理員沒有）；mine["top"]＝有錢要收又沒填，放最上面的標題。"""
    with db.snapshot() as conn:             # 成員、帳、最大 #編號、旅程碼要是同一個版本
        if not group_conf.is_enabled(conn, group_id):
            return "disabled"
        s = group_conf.apply(settings, group_conf.load(conn, group_id, settings))
        ctx = Ctx(group_id=group_id, event_id="", user_id=user_id, text="")
        me = _sender_id(conn, ctx)
        own = ledger.member_by_user(conn, group_id, user_id)
        own = _mine(own) if own is not None and own["registered"] and (own["active"] or own["remit_account"]) else None
        if mine or (me is None and not s.is_admin(user_id)):
            return {"status": "mine", "mine": own} if own is not None else None
        extra = {} if own is None else {"mine": own}
        derivs, _, rates, base, *_ = compute(conn, s, group_id, ledger.settle_expenses(conn, group_id))
        found = [(d.currency, a, b, v, who) for d in derivs for a, b, v in d.transfers
                 if (who := role(conn, s, ctx, a, b)) is not None]
        if not found:
            return {"status": "none", "hint": "", "title": "你沒有要登記的還款",
                    "text": "你目前不用收付。其他人的轉帳，由付錢或收錢的人自己登記。", **extra}
        units, names = joint.units(conn, group_id), ledger.all_names(conn, group_id)
        plain, rows = joint.with_units(names, units, names), remit.rows_of(conn, group_id)
        payers = [plain[a] for _, a, b, *_ in found if me not in joint.unit_ids(units, a)
                  and any(h.row["member_id"] == me for h in remit.holders(rows, joint.unit_ids(units, b)))]
        waiting = unfixed(rates)
        if payers and own is not None and own["edit"] and not own["account"]:
            # 匯率還沒固定時誰付給誰可能會變：不寫名字
            who = "要轉錢給你的人" if waiting else "、".join(dict.fromkeys(payers))
            own["top"] = f"填你的收款帳號，{who}才知道轉到哪"
        if codes := waiting:
            money = "、".join(cur.name(c) for c in codes)
            return {"status": "wait", "hint": "目前還不能登記", "title": "先等管理員固定匯率",
                    "text": f"{money}匯率每天會變，現在還錢，明天可能又差幾塊。"
                            f"請管理員在群組打「結算」，按{_fix_buttons_text(codes)}，再回來登記。", **extra}
        shown = joint.labels(conn, group_id, units)
        nets = {d.currency: d.balances for d in derivs}
        last = conn.execute("SELECT COALESCE(MAX(seq_no), 0) FROM expenses WHERE group_id=?", (group_id,)).fetchone()[0]
        tr = page_trip(conn, group_id)
    items = []
    for code, a, b, v, who in found:
        ids = {x: joint.unit_ids(units, x) for x in (a, b)}
        entry = liff.RepayEntry(a, b, code, v, base is not None, last, tr, liff.unit_code(ids[a], ids[b]))
        side = a if who == PAYER else b if who == PAYEE else None
        # 一起結算的人看到的是單位的金額：寫單位名稱，再加一行怎麼來的（設計稿 A）；自己一個單位照舊寫「你」
        alone = side is not None and len(ids[side]) == 1
        why = (f"你和{'、'.join(str(names[m]) for m in ids[side] if m != me)}一起結算："
               + joint.net_parts(ids[side], nets[code], code, names, me)) if side is not None and not alone else ""
        items.append({"from": "你" if alone and side == a else shown[a], "to": "你" if alone and side == b else shown[b],
                      "currency": code, "amount": cur.format_amount(code, v), "say": _say(who, plain[a], plain[b]),
                      "why": why, **({"pay": pay} if (pay := _pay_to(rows, names, me, ids[a], ids[b])) else {}),
                      "text": liff.format_repay(settings, group_id, entry, plain[a], plain[b])})
    receiving = all(who == PAYEE for *_, who in found)
    return {"status": "list", "hint": "真的收到錢，再回來勾選" if receiving else "真的轉完錢，再回來勾選", "items": items,
            **extra}


# ---- 收到「💸 登記還款：…」----

def _blocked(settings: Settings, text: str, code: str) -> Reply:
    """沒有登記：原因＋〔看最新結算〕（卡片關著 → 文字＋quick reply）。"""
    from .. import flex
    button = flex.settle_latest_button("primary")
    card = flex.text_card(text, [button], flex.ORANGE) if settings.settle_flex else None
    return Reply([text], {"command": COMMAND, "error": code}, messages=[card] if card else None,
                 quick=None if card else [button["action"]])


def liff_repay(conn, settings: Settings, ctx: Ctx, raw: str) -> Reply:
    """群組裡收到「💸 登記還款：…」（不用 @；只在有 LIFF 時辨識）。檢查順序照規格 §5.5，全部在呼叫端的寫入交易裡。"""
    try:
        e = liff.parse_repay(settings, ctx.group_id, raw)
    except liff.FormatError as exc:
        return _blocked(settings, f"{NOTHING}\n{exc}。{REOPEN}", "liff_format")
    gid = ctx.group_id
    # 結算幣別、管理員名單用交易裡現在的（事件開始後可能剛被改掉）
    settings = group_conf.apply(settings, group_conf.load(conn, gid, settings))
    # 1. 過期、沒有權限
    if (not _trip_ok(conn, gid, e.tr) or not all(_on_roster(conn, gid, m) for m in (e.payer, e.payee))
            or e.payee in unit(conn, gid, e.payer)
            or e.unit != liff.unit_code(unit(conn, gid, e.payer), unit(conn, gid, e.payee))):
        return _blocked(settings, f"{NOTHING}\n這是之前開的登記頁，已經過期。{REOPEN}", "stale")
    payer, payee = party(conn, ctx, e.payer), party(conn, ctx, e.payee)       # 帳上記的人：發訊者在單位裡就記他
    if err := repay_forbidden(conn, settings, ctx, payer, payee):
        return _blocked(settings, f"{NOTHING}\n{err.texts[0]}", err.result["error"])
    # 2. 付錢和收錢的人各登記一次 → 只算一次
    if seq := recorded(conn, gid, e.payer, e.payee, e.seq, None if e.merged else e.currency):
        v = ledger.expense_view(conn, gid, seq)
        return _blocked(settings, f"已經登記過 #{seq}\n{v['payer']} 還給 {v['shares'][0][0]} "
                                  f"{cur.format_money(v['currency'], v['amount_minor'])}，不用再登記一次", "recorded")
    if e.merged and target_code(settings) != e.currency:
        return _blocked(settings, f"{NOTHING}\n群組的結算幣別改過了，金額不一樣了。{REOPEN}", "changed")
    # 3. 匯率要先固定
    way = None if e.merged else "original"
    derivs, _, rates, base, _, _, missing = compute(conn, settings, gid, ledger.settle_expenses(conn, gid), way)
    if e.merged and (codes := unfixed(rates) + missing):
        return _blocked(settings, f"先固定匯率，才能登記還款\n{NOTHING}。請管理員按〔看最新結算〕，再按"
                                  f"{_fix_buttons_text(codes)}，然後重新登記", "fx_unfixed")
    # 4. 現在還欠這麼多、還要收這麼多
    if (e.merged and base is None) or not covers(conn, gid, derivs, e.currency, e.payer, e.payee, e.amount_minor):
        return _blocked(settings, f"{NOTHING}\n帳有變動，金額不一樣了。{REOPEN}", "changed")
    # 單筆上限是防打錯字；這裡的金額已經用帳驗算過，好幾筆累積起來可以超過
    roomy = dataclasses.replace(settings, max_amount_minor=max(settings.max_amount_minor, e.amount_minor))
    reply = record_repay(conn, roomy, ctx, payer, payee, e.amount_minor, e.currency)
    if "error" in reply.result:
        return _blocked(settings, f"{NOTHING}\n{reply.texts[0]}", reply.result["error"])
    return _done(conn, settings, ctx, reply, way, payer, payee)


def _done(conn, settings: Settings, ctx: Ctx, reply: Reply, way: str | None, payer: int, payee: int) -> Reply:
    """「✅ 已登記：阿明＋小美 還給 阿傑 TWD 300。還有 1 筆沒還」＋這筆還款的卡（〔看最新結算〕〔刪除〕、長按可改）。"""
    from .. import flex
    from .common import entry_card
    seq = reply.result["seq_no"]
    derivs, *_ = compute(conn, settings, ctx.group_id, ledger.settle_expenses(conn, ctx.group_id), way)
    n = sum(len(d.transfers) for d in derivs)
    left = f"還有 {n} 筆沒還" if n else "🎉 全部結清了"
    v = ledger.expense_view(conn, ctx.group_id, seq)
    names = joint.short_names(conn, ctx.group_id, joint.units(conn, ctx.group_id))      # 一起結算的寫單位名稱
    between = str(names[payer]), str(names[payee])
    head = f"✅ 已登記：{between[0]} 還給 {between[1]} {cur.format_money(v['currency'], v['amount_minor'])}"
    out = Reply([f"{head}{'。' if n else chr(10)}{left}\n（#{seq}；打錯可 改 #{seq} 或 刪 #{seq}）"],
                {**reply.result, "via": "web", "left": n})
    out = entry_card(conn, settings, ctx, out, seq, ("💸 已登記還款", flex.BLUE), left=left, between=between)
    if not out.messages:
        out.quick = [flex.settle_latest_button()["action"]]
    return out
