"""M5 網頁帳本（LIFF 唯讀頁）：帳本快照、修改紀錄轉句子、收據短效簽章網址。

流程：群組裡 @我 帳本 → 卡片按鈕開 https://liff.line.me/{LIFF_LEDGER_ID}?t=<群組簽章>
→ 頁面 POST /liff/api/ledger {t, idToken}（伺服器向 LINE 驗 ID token 取 userId，必須是該群組已登記、啟用的成員）
→ 回一份 JSON 快照（同一個唯讀交易內讀完，不會半新半舊）；頁面只在打開與按「重新整理」時讀。

快照規則（SPEC §13）：
- 金額一律最小單位整數、匯率 Decimal 字串；成員用內部 member_id，不回 LINE userId、token、raw_extraction、
  檔案路徑、訊息原文。
- 結算、推演、每人已付／應負擔／淨額一律來自 settle.derive()（跟 LINE 的「結算」同一套數字）。
- 待確認帳另列，不算進總支出、每日、結算。
- 收據：來源是圖片、images 列在、purged_at 是 NULL、檔案在 → 短效簽章網址（/liff/receipt/<payload>.<sig>）；
  否則 purged（頁面顯示「收據已刪除」）；文字記帳 none。不看日期：資料在就看得到，到期整群刪除時一起消失
  （settlement-report §5.1）。
- 不寫 audit、不呼叫 LLM、不連網。合併結算（`merged`：base、每幣別的匯率來源、推演）的匯率同 LINE（choose_rates）：
  管理員匯率 → 換匯收據平均 → bot 最近一次查到的兆豐牌價（fx_live_quotes，標查詢時間）；有幣別選不到 → 只有原幣，
  `fx_missing`／`fx_missing_codes`，`fx_hint`＝頁面照著顯示的提示（教怎麼設；報告不用這欄）；
  換算後超過 2^53 → 只有原幣＋`fx_unsafe`。
- 群組結算幣別是幣別碼時 `settle_currency`＝那個代碼，頁面把合併結算放最前面；原幣分開設定時有匯率才附一份合併台幣。
- 零小數幣別（`zero_decimal`）頁面不顯示小數。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from . import currency, group_conf, joint, ledger
from . import settle as st
from . import summary
from .config import Settings
from .context import tz
from .db import parse_iso, utc_iso
from .flex.measure import cell_name

SCHEMA_VERSION = 1
RECEIPT_TTL_SEC = 15 * 60          # 收據網址有效時間；過期 → 頁面提示按重新整理
RECEIPT_MIMES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
SHORT_NAME_PX = 56                 # 推演表欄位（手機）放得下的名字寬度；放不下改用別名（同 flex.measure.cell_name）


# ---- 收據短效簽章網址：base64url(groupId|seq|index|到期|旅程記號).base64url(HMAC) ----
# 旅程記號（settlement-report §5.7a）：結束這趟或整群刪除重建後，舊網址拿不到新旅程同號帳的收據（receipt_file 比對）。

def _receipt_key(settings: Settings) -> bytes:
    secret = settings.ledger_signing_key or settings.line_channel_secret
    return hmac.new(secret.encode(), b"ledger-receipt-v1", hashlib.sha256).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_receipt_token(settings: Settings, group_id: str, seq: int, index: int, trip_ref: str,
                       now: float | None = None) -> str:
    if not trip_ref or "|" in trip_ref:
        raise ValueError("bad trip_ref")
    exp = int((now if now is not None else time.time()) + RECEIPT_TTL_SEC)
    payload = f"{group_id}|{seq}|{index}|{exp}|{trip_ref}".encode()
    sig = hmac.new(_receipt_key(settings), payload, hashlib.sha256).digest()
    return f"{_b64(payload)}.{_b64(sig)}"


def check_receipt_token(settings: Settings, token: str, now: float | None = None
                        ) -> tuple[str, int, int, str] | None:
    """(groupId, seq, index, 旅程記號)；格式、簽章、期限任何不符 → None（呼叫端一律回 404）。
    記號跟群組現在的對不對得上由 receipt_file 在讀資料的交易裡比對。"""
    if not isinstance(token, str) or not 10 <= len(token) <= 400 or token.count(".") != 1:
        return None
    try:
        p64, s64 = token.split(".")
        payload, sig = _unb64(p64), _unb64(s64)
        good = hmac.new(_receipt_key(settings), payload, hashlib.sha256).digest()
        if not hmac.compare_digest(good, sig):
            return None
        gid, seq, idx, exp, trip = payload.decode().split("|")
        seq_i, idx_i, exp_i = int(seq), int(idx), int(exp)
    except (ValueError, UnicodeDecodeError):
        return None
    if exp_i < (now if now is not None else time.time()) or seq_i <= 0 or idx_i < 0 or not trip:
        return None
    return gid, seq_i, idx_i, trip


def _receipt_path(settings: Settings, path: str | None) -> Path | None:
    """收據檔案在、而且在 images/ 底下 → 驗過的實際路徑（呼叫端直接用它，不再 resolve 一次）；否則 None。"""
    if not path:
        return None
    try:
        root = settings.images_dir.resolve()
        p = Path(path).resolve()
        return p if root in p.parents and p.is_file() else None
    except (OSError, ValueError, RuntimeError):       # 權限、路徑壞掉、symlink 迴圈（3.12 的 resolve） → 當作收據不在，不讓整本帳本失敗
        return None


def _receipt_ok(settings: Settings, path: str | None) -> bool:
    return _receipt_path(settings, path) is not None


def receipt_file(conn, settings: Settings, group_id: str, seq: int, index: int, trip_ref: str
                 ) -> tuple[Path, str] | None:
    """簽章已驗過的 (群組, #, 第幾張, 旅程記號) → (檔案, MIME)。群組停用、旅程記號不符（上一趟的網址）、帳已刪、
    已刪檔、檔案不在、路徑不在 images/ → None。不看保存期限（settlement-report §5.1）。"""
    if not group_conf.is_enabled(conn, group_id) or not group_conf.trip_matches(conn, group_id, trip_ref):
        return None
    rows = conn.execute(
        "SELECT i.path, i.content_type, i.purged_at FROM images i JOIN expenses e ON e.expense_id=i.expense_id "
        "WHERE e.group_id=? AND e.seq_no=? AND e.status='active' AND e.source='image' AND i.group_id=? "
        "ORDER BY i.event_at, i.message_id", (group_id, seq, group_id)).fetchall()
    if index >= len(rows) or rows[index]["purged_at"] is not None:
        return None
    row = rows[index]
    if row["content_type"] not in RECEIPT_MIMES:
        return None
    if (path := _receipt_path(settings, row["path"])) is None:
        return None
    return path, row["content_type"]


# ---- 未啟用群組：只給下載報告（settlement-report Q15）----

def report_only(conn, gs: Settings, group_id: str) -> dict:
    """停用／暫停／撤銷中的群組：帳本頁只顯示說明＋〔⬇️ 下載報告〕；不回任何帳、成員、收據。
    呼叫端已確認看的人是這個群組已登記、啟用的成員。"""
    from . import purge
    row = conn.execute("SELECT name FROM groups WHERE group_id=?", (group_id,)).fetchone()
    keep = purge.keep_phrase(gs, gs.group)
    return {"schema_version": SCHEMA_VERSION, "reportOnly": True, "group": (row["name"] if row else None) or "",
            "note": f"這個群組的記帳目前停用中（{keep}）。帳本頁只剩下載報告：按下面按鈕，"
                    "把整趟的帳和收據存成檔案。"}


# ---- 誰能看 ----

def viewer(conn, group_id: str, user_id: str):
    """該群組已登記、啟用中的成員（member row）；不是 → None。"""
    row = ledger.member_by_user(conn, group_id, user_id)
    return row if row is not None and row["registered"] and row["active"] else None


# ---- 修改紀錄 → 句子 ----

def _local(iso: str, tzinfo) -> str:
    return parse_iso(iso).astimezone(tzinfo).strftime("%Y-%m-%d %H:%M")


def _money(cur: str | None, minor: int) -> str:
    return currency.format_money(cur, minor) if cur else currency.format_amount(None, minor)


def _who_list(ids, name) -> str:
    return "、".join(name(m) for m in ids) or "（沒有人）"


def audit_sentence(action: str, before: dict | None, after: dict | None, who: str, name) -> str:
    """一筆 audit_log → 人看得懂的句子。name：member_id → 顯示名字。"""
    before, after = before or {}, after or {}
    if action == "create":
        cur, amount = after.get("currency"), after.get("amount_minor")
        payer = after.get("payer_member_id")
        if after.get("kind") == "repayment":
            to = next((m for m in after.get("participant_ids") or []), None)
            return f"{who} 記了還款：{name(payer)} 還 {name(to)} {_money(cur, amount or 0)}"
        tail = f"（{_money(cur, amount)}，{name(payer)} 付）" if amount is not None and payer is not None else ""
        return f"{who} 記了這筆帳{tail}"
    if action == "confirm":
        return f"{who} 確認了這筆帳"
    if action == "delete":
        return f"{who} 刪除了這筆帳"
    if action != "update":
        return f"{who} 修改了這筆帳"
    changes = []
    cur = after.get("currency") or before.get("currency")
    if before.get("amount_minor") != after.get("amount_minor") and after.get("amount_minor") is not None:
        changes.append(f"金額從 {_money(before.get('currency') or cur, before.get('amount_minor') or 0)} "
                       f"改成 {_money(cur, after['amount_minor'])}")
    elif before.get("currency") != after.get("currency") and after.get("currency"):
        changes.append(f"幣別從 {before.get('currency')} 改成 {after['currency']}")
    if before.get("payer_member_id") != after.get("payer_member_id") and after.get("payer_member_id") is not None:
        changes.append(f"付款人從 {name(before.get('payer_member_id'))} 改成 {name(after['payer_member_id'])}")
    if before.get("description") != after.get("description") and "description" in after:
        changes.append(f"說明從「{before.get('description') or ''}」改成「{after.get('description') or ''}」")
    if before.get("occurred_on") != after.get("occurred_on") and after.get("occurred_on"):
        changes.append(f"日期從 {before.get('occurred_on')} 改成 {after['occurred_on']}")
    b_sh = [tuple(x) for x in before.get("shares") or []]
    a_sh = [tuple(x) for x in after.get("shares") or []]
    b_ids, a_ids = [m for m, _ in b_sh], [m for m, _ in a_sh]
    if sorted(b_ids) != sorted(a_ids):
        changes.append(f"分攤的人從 {_who_list(sorted(b_ids), name)} 改成 {_who_list(sorted(a_ids), name)}")
    elif before.get("split") != after.get("split"):
        if after.get("split") is None:
            changes.append("分法改回平分")
        elif after["split"].get("items"):       # 逐項分：只改總額時每人金額跟著重算，不算改分法
            if any((before.get("split") or {}).get(k) != after["split"].get(k) for k in ("items", "pool")):
                changes.append("分法改成逐項分")
        else:
            changes.append("分法改成指定金額（" + "、".join(f"{name(m)} {currency.format_amount(cur, v)}"
                                                     for m, v in sorted(a_sh)) + "）")
    if before.get("needs_review") and not after.get("needs_review") and after.get("needs_review") is not None:
        changes.append("待確認改成已確認")
    if not changes:
        return f"{who} 修改了這筆帳"
    return f"{who} 把" + "、".join(changes)


# ---- 快照 ----

def _derivation_json(d: st.Derivation, units: st.Units) -> dict:
    """推演表：列＝每筆（依 #），欄＝每人份額；表尾 ①②③④⑤ 都從同一個 Derivation 來。
    people 的 net＝精確淨額；due＝「還要收／付」要寫的數字（台幣已結清、只剩幾角 → 0；settle.person_due）。"""
    rows: dict[int, dict] = {}
    for m, p in d.people.items():
        for seq, v in p.paid:
            rows[seq] = {"seq": seq, "kind": "expense", "amount": v, "payer": m, "shares": {}}
        for seq, v in p.repaid_out:
            rows[seq] = {"seq": seq, "kind": "repayment", "amount": v, "payer": m, "shares": {}}
    for m, p in d.people.items():
        for seq, v in p.shares:
            rows[seq]["shares"][m] = v
        for seq, v in p.repaid_in:
            rows[seq]["shares"][m] = v
    out_rows = [{**r, "shares": sorted(r["shares"].items())} for _, r in sorted(rows.items())]
    people = [{"id": m, "owed": d.people[m].owed, "paid": d.people[m].outlay, "net": d.people[m].net,
               "due": st.person_due(d, units, m)}
              for m in sorted(d.people)]
    return {"currency": d.currency, "count": d.count, "repayments": d.repayments, "people": people,
            "rows": out_rows, "check": sum(p["net"] for p in people),
            "transfers": [{"from": a, "to": b, "amount": v} for a, b, v in d.transfers], "offset": d.offset}


def build(conn, gs: Settings, group_id: str, me_id: int | None, now: datetime | None = None,
          receipt_files: bool = False) -> dict:
    """整份快照。呼叫端要在同一個唯讀交易內呼叫（Database.snapshot()）。gs：套過群組設定的 Settings。
    me_id：看的人（網頁帳本）；None＝不以任何人為視角（最終報告，settlement-report §5.6）。
    receipt_files＝True（只給報告用，不能送進 JSON 回應）：收據不簽網址，改在每筆帳多帶 `receipt_files`
    ＝[(驗過的檔案路徑, MIME)]，由報告在交易外轉檔內嵌；呼叫端已比對過旅程記號。"""
    from .commands.settle_fx import (   # 網頁不連網：兆豐只用 bot 最近查到的
        TOO_BIG, lead_of, settle_rates, target_code, web_fx_hint)
    now = now or datetime.now(UTC)
    tzinfo = tz(gs)
    names = ledger.all_names(conn, group_id)
    member_rows = {r["member_id"]: r for r in conn.execute(
        "SELECT member_id, line_user_id, registered, active, kind FROM members WHERE group_id=?", (group_id,))}
    # 操作者對照只認真人（virtual-members §5.2 鐵則 5）
    by_user = {r["line_user_id"]: m for m, r in member_rows.items() if r["line_user_id"] and r["kind"] == "line"}

    def name(mid) -> str:
        return str(names.get(mid, f"成員{mid}")) if mid is not None else "?"

    def who(user_id: str) -> str:
        if user_id in by_user:
            return name(by_user[user_id])
        return "管理員" if gs.is_admin(user_id) else "某人"

    exps = ledger.settle_expenses(conn, group_id)
    lead = lead_of(gs)
    units = joint.units(conn, group_id)               # 一起結算（joint-settlement §5.2）：轉帳照單位算，每人一列照舊
    derivs, pending = st.derive(exps, lead=lead, units=units)
    # 合併結算（§5.8，取代 twd 欄位）：目標＝群組設定；原幣分開設定時照舊算一份合併台幣當參考（缺匯率就不給）。
    # 沒有要換算的幣別（全部都是結算幣別）→ 合併＝原幣，只給原幣。
    setting = target_code(gs)
    rates, base, missing = settle_rates(conn, gs, group_id, exps, setting or "TWD")
    merged = unsafe_note = None
    if base is not None and rates:
        m_derivs, _ = st.derive(exps, rates, base, lead, units)
        if st.unsafe(m_derivs):                          # 不把不安全的整數送進 JS（§5.4）
            unsafe_note = TOO_BIG.format(codes="、".join(rates))
        else:
            merged = {"base": base, "offset": bool(m_derivs and m_derivs[0].offset),
                      "rates": [{"code": c, "num": str(r.num), "den": str(r.den), "rate": r.rate_text,
                                 "label": r.label, "source": r.kind, "note": r.note} for c, r in rates.items()],
                      "settlements": [_derivation_json(d, units) for d in m_derivs]}
    fx_missing = missing if setting is not None else []

    rows = summary.rows(conn, group_id)
    spend = summary.spending(rows, summary.Scope(None, None, "全部"), lead=lead)   # 跟 LINE 同順序
    cat_of = {r["seq_no"]: r["cat"] for r in rows}

    raw = conn.execute(
        "SELECT expense_id, seq_no, payer_member_id, amount_minor, currency, merchant, description, occurred_on, "
        "source, needs_review, kind, split_spec FROM expenses WHERE group_id=? AND status='active' ORDER BY seq_no",
        (group_id,)).fetchall()
    shares: dict[int, list[tuple[int, int]]] = {}
    for s in conn.execute("SELECT s.expense_id, s.member_id, s.share_minor FROM expense_shares s JOIN expenses e "
                          "ON e.expense_id=s.expense_id WHERE e.group_id=? AND e.status='active'", (group_id,)):
        shares.setdefault(s["expense_id"], []).append((s["member_id"], s["share_minor"]))
    images: dict[int, list] = {}
    for i in conn.execute("SELECT expense_id, path, content_type, purged_at FROM images WHERE group_id=? "
                          "AND expense_id IS NOT NULL "
                          "ORDER BY event_at, message_id", (group_id,)):
        images.setdefault(i["expense_id"], []).append(i)
    history: dict[int, list[dict]] = {}
    for a in conn.execute("SELECT expense_id, action, by_user, before_json, after_json, at FROM audit_log "
                          "WHERE group_id=? AND expense_id IS NOT NULL ORDER BY id", (group_id,)):
        before = json.loads(a["before_json"]) if a["before_json"] else None
        after = json.loads(a["after_json"]) if a["after_json"] else None
        history.setdefault(a["expense_id"], []).append(
            {"at": _local(a["at"], tzinfo), "text": audit_sentence(a["action"], before, after, who(a["by_user"]), name)})

    epoch = now.timestamp()
    trip = group_conf.current_trip_ref(conn, group_id)      # 收據網址簽進旅程記號（§5.7a）；沒有記號 → 不給網址
    expenses = []
    for r in raw:
        mine = sorted(shares.get(r["expense_id"], []), key=lambda s: (s[0] != r["payer_member_id"], s[0]))
        spec = ledger.load_split(r["split_spec"])
        receipt, urls, files = "none", [], []
        if r["source"] == "image":
            imgs = images.get(r["expense_id"], [])
            live = [k for k, i in enumerate(imgs) if i["purged_at"] is None and _receipt_ok(gs, i["path"])] \
                if trip or receipt_files else []
            if live:
                receipt = "available"
                if receipt_files:
                    files = [(path, imgs[k]["content_type"]) for k in live
                             if (path := _receipt_path(gs, imgs[k]["path"])) is not None]
                else:
                    urls = [f"/liff/receipt/{make_receipt_token(gs, group_id, r['seq_no'], k, trip, epoch)}"
                            for k in live]
            else:
                receipt = "purged"
        desc = r["description"] or r["merchant"] or ("還款" if r["kind"] == "repayment" else "")
        expenses.append({
            "seq": r["seq_no"], "date": r["occurred_on"], "description": desc,
            "merchant": r["merchant"] if r["merchant"] and r["merchant"] != desc else None,
            "category": "repayment" if r["kind"] == "repayment" else cat_of.get(r["seq_no"], "other"),
            "kind": r["kind"], "currency": r["currency"], "amount": r["amount_minor"],
            "payer": r["payer_member_id"], "shares": [[m, v] for m, v in mine],
            "pending": bool(r["needs_review"]),
            "split_note": ledger.split_note(spec, r["amount_minor"], name, r["currency"]) if spec else None,
            "receipt": receipt, "receipt_urls": urls,
            "history": history.get(r["expense_id"], []),
            **({"receipt_files": files} if receipt_files else {}),
        })

    used = {e["payer"] for e in expenses} | {m for e in expenses for m, _ in e["shares"]}
    members = []
    for m, r in sorted(member_rows.items()):
        live = bool(r["registered"] and r["active"] and r["kind"] != "void")    # 作廢列不算啟用（看 kind，不靠旗標）
        if not (live or m in used):
            continue
        n = names[m]
        members.append({"id": m, "name": str(n), "short": cell_name(n, SHORT_NAME_PX, "xs"), "active": live})

    categories = {**{k: v for k, v in summary.CATEGORY_NAMES.items()}, "repayment": "💸 還款"}
    return {
        "schema_version": SCHEMA_VERSION,
        "ledger_version": conn.execute("SELECT ledger_version FROM groups WHERE group_id=?",
                                       (group_id,)).fetchone()["ledger_version"],
        "snapshot_at": utc_iso(now),
        "snapshot_local": now.astimezone(tzinfo).strftime("%Y-%m-%d %H:%M"),
        "timezone": gs.tz_display,
        "today": now.astimezone(tzinfo).date().isoformat(),
        "me": me_id,
        "members": members,
        # 一起結算的人（joint-settlement §5.2）：轉帳兩端是代表的編號，畫面要寫 name；names 跟 ids 同順序
        # （停用又沒有帳的人不在 members 裡，名字從這裡拿）
        "units": [{"ids": list(u.ids), "names": [name(m) for m in u.ids], "name": joint.unit_name(u.ids, names)}
                  for u in dict.fromkeys(units.values())],
        "categories": categories,
        "spending": [{"currency": s.currency, "total": s.total, "count": s.count,
                      "by_category": sorted(s.by_cat.items(), key=lambda kv: -kv[1]),
                      "daily": sorted(s.by_day.items()),
                      "per_person": sorted(s.owed.items())} for s in spend.per_currency],
        "pending": {"count": pending, "amounts": sorted(st.pending_amounts(exps).items())},
        "settlements": [_derivation_json(d, units) for d in derivs],
        "merged": merged,
        "settle_currency": setting or "original",
        "fx_missing": bool(fx_missing),
        "fx_missing_codes": fx_missing,
        "fx_hint": web_fx_hint(conn, group_id, setting, fx_missing) if fx_missing else None,
        "fx_unsafe": unsafe_note,
        "zero_decimal": [c.code for c in currency.TABLE.values() if c.unit == 100],
        "expenses": expenses,
    }
