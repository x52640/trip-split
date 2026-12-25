"""結算的 LINE Flex Message（表格）。數字只來自 settle.derive()，不另外計算。"""

from __future__ import annotations

import dataclasses

from ..settle import WHOLE_NOTE, Derivation, amount, offset_text, rate_lines, rate_note
from .measure import PHONE_GIGA_PX, cell_name, text_px
from .parts import (BLUE, GREEN, GREY, LEDGER_HINT, LEDGER_OPEN_LABEL, MAX_ALT, POSTBACKS, _bubble, _header, _net, _num,
                    _row, _fit, _sep, _short, _t, _wide, _button_rows, compact, message, pb_button, uri_button)

ROWS_PER_BUBBLE = 15
MAX_PEOPLE_COLUMNS = 4
WEB_NOTE = "帳目太多，完整逐筆表格請看網頁帳本（@我 帳本）"
LEDGER_LABEL = "📒 網頁帳本（完整表格）"
REPAY_LABEL = "匯款帳號・登記還款 ›"         # 只開匯款與還款網頁，不記帳（joint-settlement D6；remittance-info §5.2）
REMIT_HINT = "要收錢的人：按下面填收款帳號"     # 有收款方還沒有可顯示的帳號時，按鈕上方的小字（不點名）
REPORT_LABEL = "⬇️ 下載報告"                  # 同 purge.REPORT_LABEL


def _notes(d: Derivation, rate, pending: int) -> list[str]:
    notes = []
    if d.repayments:
        notes.append(f"含 {d.repayments} 筆還款")
    if rate:
        notes += rate_lines(rate)                  # 每個被換算的幣別一行（§5.4）
        if rate_note(rate):
            notes.append(rate_note(rate))
    if pending:
        notes.append(f"⚠ {pending} 筆待確認未計入")
    return notes


def _transfers(d: Derivation, names: dict[int, str], width: float = PHONE_GIGA_PX - 20,
               who: dict[int, str] | None = None) -> list[dict]:
    """「👉 A → B 金額」一行放得下最好：名字太長時兩邊各分一半剩下的寬度，放不下就換別名（仍會換行，不會切字）。
    who：轉帳行專用的名字（一起結算的寫「阿明＋小美」、代加入的人寫「奶奶（阿明負責）」；joint.labels）；None＝names。
    台幣湊整有改到數字 → 最後一行灰色小字說明（已結清、只剩幾角時也有）。"""
    names = who or names
    note = [_t(WHOLE_NOTE, "xxs", color=GREY, margin="sm", wrap=True)] if d.rounded else []
    if not d.transfers:
        return [_t(offset_text(d.currency) if d.offset else "已結清 🎉", "sm", color=GREEN, margin="sm", wrap=True), *note]
    out = []
    for a, b, v in d.transfers:
        money = amount(d.currency, v)
        room = (width - text_px(f"👉  →  {money}", "sm")) / 2
        na, nb = (cell_name(names.get(m, "?"), room, "sm") for m in (a, b))
        out.append(_t(f"👉 {na} → {nb} {money}", "sm", margin="sm", wrap=True))
    return out + note


# 每人一列的 應負擔｜實付｜淨額 表（摘要卡、5–12 人明細共用）：名字欄窄、數字欄寬（名字會換行，數字不會）
NAME_FLEX, MONEY_FLEX = 2, 4


def _people_table(d: Derivation, names: dict[int, str], labels: tuple[str, str, str], margin: str) -> list[dict]:
    rows = [{**_mrow([_t("", flex=NAME_FLEX)] + [_num(x, MONEY_FLEX, color=GREY) for x in labels]),
             "margin": margin}]
    inner = PHONE_GIGA_PX - 20 - 2 * 3                         # giga、內距 10px、3 個 xs 間距
    name_px = inner * NAME_FLEX / (NAME_FLEX + 3 * MONEY_FLEX)
    for m in sorted(d.people):
        p = d.people[m]
        rows.append(_mrow([_t(cell_name(names.get(m, f"成員{m}"), name_px), flex=NAME_FLEX, wrap=True),
                           _num(amount(d.currency, p.owed), MONEY_FLEX), _num(amount(d.currency, p.outlay), MONEY_FLEX),
                           _net(p.net, MONEY_FLEX, code=d.currency)]))
    return rows


def summary_bubble(d: Derivation, names: dict[int, str], rate, pending: int,
                   check: bool = False, extra_note: str | None = None, note: str | None = None,
                   target: str | None = None, who: dict[int, str] | None = None) -> dict:
    """應負擔｜實付｜淨額 表＋轉帳。target：一次性結算目標（〔明細〕帶著，§5.4）。"""
    notes = ([note] if note else []) + _notes(d, rate, pending) + ([extra_note] if extra_note else [])
    body = _people_table(d, names, ("應負擔", "實付", "淨額"), "none")
    if check:
        total = sum(p.net for p in d.people.values())
        body.append(_t(f"驗算：淨額加總 = {amount(d.currency, total)} " + ("✅" if total == 0 else "❌"), "xxs",
                       color=GREY, margin="sm"))
    body.append(_sep())
    body += _transfers(d, names, who=who)
    detail = pb_button(POSTBACKS["settle_detail"][0], f"cmd=settle_detail&cur={target}",
                       POSTBACKS["settle_detail"][1]) if target else "settle_detail"
    return _wide(_bubble(_header(f"💰 結算（{d.currency}，{d.count} 筆）", notes), body, "giga",
                         buttons=None if check else [detail, "today"]))


PAYER_COLOR = "#2F6FED"
# 逐筆表欄寬（flex 權重，加總＝整個 bubble 寬）：項目 3｜金額 2｜每人 2。數字都 shrink-to-fit，不用固定 px。
ITEM_FLEX, AMOUNT_FLEX, PERSON_FLEX = 3, 2, 2


def _matrix_rows(d: Derivation) -> list[tuple[int, str, int, int, dict[int, str]]]:
    """(seq, kind, 金額, 付款人, {member: 儲存格文字})，依 #編號排序；全部取自 derive() 的明細。
    付款人的格子不加符號（顯示時藍字）；沒分到的付款人顯示「付」；還款：付錢的「還」、收錢的「收」。"""
    rows: dict[int, dict] = {}
    for m, p in d.people.items():
        for kind, items in (("expense", p.paid), ("repay", p.repaid_out)):
            for seq, v in items:
                rows[seq] = {"cells": {}, "payer": m, "amount": v, "kind": kind}
    for m, p in d.people.items():
        for seq, v in p.shares:
            rows[seq]["cells"][m] = amount(d.currency, v)
        for seq, _ in p.repaid_in:
            rows[seq]["cells"][m] = "收"
    out = []
    for seq in sorted(rows):
        r = rows[seq]
        cells = dict(r["cells"])
        if r["kind"] == "repay":
            cells[r["payer"]] = "還"
        cells.setdefault(r["payer"], "付")
        out.append((seq, r["kind"], r["amount"], r["payer"], cells))
    return out


def _cell(text: str, payer: bool = False, **kw) -> dict:
    if payer:
        kw.update(color=PAYER_COLOR)
    return _num(text, PERSON_FLEX, size="xxs", **kw)


def _mrow(cells: list[dict]) -> dict:
    return {"type": "box", "layout": "horizontal", "spacing": "xs", "margin": "xs", "contents": cells}


def matrix_bubbles(d: Derivation, names: dict[int, str], desc: dict[int, str], rate,
                   pending: int, note: str | None = None, who: dict[int, str] | None = None) -> list[dict]:
    """逐筆矩陣：列＝帳目、欄＝每人份額；最後一張接 ①②③④⑤。每張最多 ROWS_PER_BUBBLE 列。
    手機寬度（約 300px）也要放得下 4 人：項目欄換行，數字欄縮字不截斷。"""
    people = sorted(d.people)
    rows = _matrix_rows(d)
    chunks = [rows[i:i + ROWS_PER_BUBBLE] for i in range(0, len(rows), ROWS_PER_BUBBLE)] or [[]]
    head = [_t("項目", "xxs", flex=ITEM_FLEX, color=GREY), _num("金額", AMOUNT_FLEX, size="xxs", color=GREY)]
    inner = PHONE_GIGA_PX - 20 - 2 * (len(people) + 1)
    col_px = inner * PERSON_FLEX / (ITEM_FLEX + AMOUNT_FLEX + PERSON_FLEX * len(people))
    head += [_num(cell_name(n := names.get(m, "?"), col_px, "xxs", _short(n)), PERSON_FLEX, size="xxs", color=GREY)
             for m in people]
    bubbles = []
    for i, chunk in enumerate(chunks):
        body = [{**_mrow(head), "margin": "none"}]
        for seq, kind, total, payer, cells in chunk:
            label = "💸還款" if kind == "repay" else (desc.get(seq) or "—")
            body.append(_mrow([_t(f"#{seq} {label}", "xxs", flex=ITEM_FLEX, wrap=True),
                               _num(amount(d.currency, total), AMOUNT_FLEX, size="xxs")]
                              + [_cell(cells.get(m, "—"), m == payer) for m in people]))
        if i == len(chunks) - 1:
            body.append(_sep())
            lead = ITEM_FLEX + AMOUNT_FLEX
            for label, values in (("① 應負擔", [d.people[m].owed for m in people]),
                                  ("② 實付", [d.people[m].outlay for m in people])):
                body.append(_mrow([_t(label, "xxs", flex=lead, weight="bold")]
                                  + [_cell(amount(d.currency, v)) for v in values]))
            body.append(_mrow([_t("③ 淨額", "xxs", flex=lead, weight="bold")]
                              + [_net(d.people[m].net, PERSON_FLEX, size="xxs", code=d.currency) for m in people]))
            total = sum(p.net for p in d.people.values())
            body.append(_t(f"④ 驗算：加總 = {amount(d.currency, total)} " + ("✅" if total == 0 else "❌"),
                           "xxs", color=GREY, margin="sm"))
            body.append(_t("⑤ 轉帳", "xs", weight="bold", margin="md"))
            body += _transfers(d, names, who=who)
        part = f"（{i + 1}/{len(chunks)}）" if len(chunks) > 1 else ""
        title = f"🧮 結算明細 {d.currency}{part}"
        notes = ([note] if note else []) + _notes(d, rate, pending) + ["藍字＝付款人"]
        bubbles.append(_wide(_bubble(_header(title, notes), body, "giga")))
    return bubbles


LIST_ROWS_PER_BUBBLE = 10


def list_bubbles(d: Derivation, names: dict[int, str], desc: dict[int, str], rate,
                 pending: int, note: str | None = None, who: dict[int, str] | None = None) -> list[dict]:
    """5–12 人的結算明細：每筆一列「#N 項目　金額」＋灰字「付：X｜分：A、B…（每人 v）」；
    最後一張接每人一列的 應負擔｜實付｜淨額（同摘要表）、驗算、轉帳。數字一樣只取自 derive()。"""
    rows = _matrix_rows(d)
    chunks = [rows[i:i + LIST_ROWS_PER_BUBBLE] for i in range(0, len(rows), LIST_ROWS_PER_BUBBLE)] or [[]]
    bubbles = []
    for i, chunk in enumerate(chunks):
        body: list[dict] = []
        for seq, kind, total, payer, cells in chunk:
            label = "💸還款" if kind == "repay" else (desc.get(seq) or "—")
            payer_name = names.get(payer, "?")
            if kind == "repay":
                to = next((m for m, v in cells.items() if v == "收"), None)
                sub = f"{payer_name} 還給 {names.get(to, '?')}"
            else:
                shares = {m: v for m, v in cells.items() if v not in ("付", "還", "收")}
                values = set(shares.values())
                sharers = "、".join(names.get(m, "?") for m in sorted(shares))
                sub = f"付：{payer_name}｜分：{sharers}" + (f"（每人 {values.pop()}）" if len(values) == 1 else "")
                if len(values) > 1:
                    sub += "｜" + "、".join(f"{names.get(m, '?')} {v}" for m, v in sorted(shares.items()))
            box = {"type": "box", "layout": "vertical", "margin": "sm" if body else "none", "contents": [
                _row([_t(f"#{seq} {label}", "xs", flex=1, wrap=True),
                      _fit(amount(d.currency, total), margin="sm", weight="bold")], None),
                _t(sub, "xxs", color=GREY, wrap=True)]}
            body.append(box)
        if i == len(chunks) - 1:
            body.append(_sep())
            body += _people_table(d, names, ("① 應負擔", "② 實付", "③ 淨額"), "md")
            net_total = sum(p.net for p in d.people.values())
            body.append(_t(f"④ 驗算：加總 = {amount(d.currency, net_total)} " + ("✅" if net_total == 0 else "❌"),
                           "xxs", color=GREY, margin="sm"))
            body.append(_t("⑤ 轉帳", "xs", weight="bold", margin="md"))
            body += _transfers(d, names, who=who)
        part = f"（{i + 1}/{len(chunks)}）" if len(chunks) > 1 else ""
        notes = ([note] if note else []) + _notes(d, rate, pending)
        bubbles.append(_wide(_bubble(_header(f"🧮 結算明細 {d.currency}{part}", notes), body, "giga")))
    return bubbles


def alt_text(derivs: list[Derivation], names: dict[int, str], rate=None, who: dict[int, str] | None = None) -> str:
    names = who or names
    parts = []
    for d in derivs:
        for a, b, v in d.transfers:
            parts.append(f"{names.get(a, '?')} → {names.get(b, '?')} {d.currency} {amount(d.currency, v)}")
    lines = rate_lines(rate)
    empty = offset_text(derivs[0].currency) if derivs and derivs[0].offset else "大家都結清了"
    text = "結算" + (f"（{'；'.join(lines)}）" if lines else "") + "：" + ("；".join(parts) if parts else empty)
    return text if len(text) <= MAX_ALT else text[: MAX_ALT - 1] + "…"


def _with_ledger(bubbles: list[dict], ledger_url: str | None, report_url: str | None = None) -> list[dict]:
    """最後一張卡的 footer 加「📒 網頁帳本」按鈕（M5；有設定網頁帳本才有）與〔⬇️ 下載報告〕（settlement-report §5.6）。"""
    if ledger_url and bubbles:
        bubbles[-1]["footer"]["contents"].append({**uri_button(LEDGER_LABEL, ledger_url), "margin": "sm"})
    return _with_report(bubbles, report_url)


def _with_fx(bubbles: list[dict], fx_buttons: list[dict] | None) -> list[dict]:
    """第一張卡的 footer 加〔固定 X 匯率 …〕（FX-02；匯率說明在第一張的灰字裡），一顆一列（按鈕字長）。"""
    if fx_buttons and bubbles:
        bubbles[0]["footer"]["contents"] += _button_rows(fx_buttons, 1)
    return bubbles


def _with_report(bubbles: list[dict], report_url: str | None) -> list[dict]:
    if report_url and bubbles:
        bubbles[-1]["footer"]["contents"].append({**uri_button(REPORT_LABEL, report_url, "secondary"),
                                                  "margin": "sm"})
    return bubbles


def _repay_button(url: str) -> dict:
    """〔匯款帳號・登記還款 ›〕：藍框白底，不用綠色實心（會被看成已經還了；擁有者 2026-12-22）。"""
    return {"type": "box", "layout": "vertical", "borderColor": BLUE, "borderWidth": "medium", "cornerRadius": "8px",
            "paddingAll": "8px", "margin": "sm", "action": {"type": "uri", "label": REPAY_LABEL, "uri": url},
            "contents": [_t(REPAY_LABEL, "sm", color=BLUE, weight="bold", align="center")]}


def _with_repay(bubbles: list[dict], derivs: list[Derivation], url: str | None,
                hint: bool = False) -> list[dict]:
    """整則一顆，放在第一張有轉帳的卡、footer 其他按鈕上面；都沒有轉帳 → 不放。hint：按鈕上方加一行 REMIT_HINT。"""
    if url:
        for d, b in zip(derivs, bubbles, strict=True):
            if d.transfers:
                b["footer"]["contents"][1:1] = [
                    *([_t(REMIT_HINT, "xxs", color=GREY, wrap=True, align="center", margin="md")] if hint else []),
                    _repay_button(url)]
                break
    return bubbles


def compact_summary_bubble(d: Derivation, names: dict[int, str], rate, pending: int, ledger_url: str,
                           note: str | None = None, who: dict[int, str] | None = None) -> dict:
    """人多的群組（≥ COMPACT_FROM）的結算卡：只留「誰給誰多少」；每人一列的表交給網頁帳本。"""
    notes = ([note] if note else []) + _notes(d, rate, pending)
    body = [_t("誰給誰", "xs", weight="bold"), *_transfers(d, names, who=who),
            _t(LEDGER_HINT, "xxs", color=GREY, wrap=True, margin="md")]
    return _wide(_bubble(_header(f"💰 結算（{d.currency}，{d.count} 筆）", notes), body, "giga",
                         buttons=[uri_button(LEDGER_OPEN_LABEL, ledger_url), "today"]))


def compact_detail_bubble(derivs: list[Derivation], names: dict[int, str], rate, pending: int, ledger_url: str,
                          note: str | None = None, who: dict[int, str] | None = None) -> dict:
    """人多的群組的結算明細：不送多頁 carousel，只送一張小卡（多幣別也是同一張，每個幣別一段）＝
    筆數、總花費、驗算、轉帳＋〔📒 開帳本網頁〕。"""
    repay = sum(d.repayments for d in derivs)
    notes = ([note] if note else []) + ([f"含 {repay} 筆還款"] if repay else []) + _notes(
        dataclasses.replace(derivs[0], repayments=0), rate, pending)
    body: list[dict] = []
    for i, d in enumerate(derivs):
        spent = sum(p.owed for p in d.people.values())
        net_total = sum(p.net for p in d.people.values())
        if i:
            body.append(_sep())
        lead = f"{d.currency}｜" if len(derivs) > 1 else ""
        body += [_row([_t(f"{lead}共 {d.count} 筆，總花費", flex=1, wrap=True),
                       _fit(amount(d.currency, spent), weight="bold")], None if i == 0 else "md"),
                 _t(f"驗算：淨額加總 = {amount(d.currency, net_total)} " + ("✅" if net_total == 0 else "❌"), "xxs",
                    color=GREY, margin="sm"),
                 _t("誰給誰", "xs", weight="bold", margin="md"), *_transfers(d, names, who=who)]
    body.append(_t(LEDGER_HINT, "xxs", color=GREY, wrap=True, margin="md"))
    title = "🧮 結算明細" + (f" {derivs[0].currency}" if len(derivs) == 1 else "")
    return _wide(_bubble(_header(title, notes), body, "giga", buttons=[uri_button(LEDGER_OPEN_LABEL, ledger_url)]))


def settle_message(derivs: list[Derivation], pending: int, names: dict[int, str],
                   rate=None, ledger_url: str | None = None, note: str | None = None,
                   target: str | None = None, group_size: int | None = None,
                   report_url: str | None = None, who: dict[int, str] | None = None,
                   fx_buttons: list[dict] | None = None, repay_url: str | None = None,
                   remit_hint: bool = False) -> dict | None:
    """note：例「台幣結算需要匯率…」（要台幣但沒有任何匯率，退回原幣分開時），放在每張卡的灰字說明最前面。
    group_size ≥ COMPACT_FROM 且有網頁帳本 → 精簡卡（只留轉帳＋開網頁）；沒有網頁帳本 → 照舊完整卡。
    who：轉帳行專用的名字（單位「阿明＋小美」、代加入的人「奶奶（阿明負責）」）；每人一列的表照舊用 names。
    fx_buttons：〔固定 X 匯率〕按鈕（FX-02，settle_fx.fix_buttons），放第一張卡的 footer。
    repay_url：〔匯款帳號・登記還款〕開的網頁；remit_hint：按鈕上方加「要收錢的人：按下面填收款帳號」。
    加了這兩樣剛好超過大小上限 → 一起拿掉，不讓整張卡退回純文字。"""
    if not derivs:
        return None
    if repay_url:
        msg = _settle_message(derivs, pending, names, rate, ledger_url, note, target, group_size, report_url, who,
                              fx_buttons, repay_url, remit_hint)
        if msg is not None:
            return msg
    return _settle_message(derivs, pending, names, rate, ledger_url, note, target, group_size, report_url, who,
                           fx_buttons, None)


def _settle_message(derivs, pending, names, rate, ledger_url, note, target, group_size, report_url, who, fx_buttons,
                    repay_url, remit_hint=False) -> dict | None:
    alt = (note + "｜" if note else "") + alt_text(derivs, names, rate, who)
    alt = alt if len(alt) <= MAX_ALT else alt[: MAX_ALT - 1] + "…"
    if compact(group_size) and ledger_url:
        bubbles = [compact_summary_bubble(d, names, rate, pending, ledger_url, note, who) for d in derivs]
        return message(_with_report(_with_fx(_with_repay(bubbles, derivs, repay_url, remit_hint), fx_buttons), report_url), alt)
    bubbles = [summary_bubble(d, names, rate, pending, note=note, target=target, who=who) for d in derivs]
    return message(_with_ledger(_with_fx(_with_repay(bubbles, derivs, repay_url, remit_hint), fx_buttons), ledger_url, report_url),
                   alt)


def detail_message(derivs: list[Derivation], pending: int, names: dict[int, str], desc: dict[int, str],
                   rate=None, note: str | None = None, ledger_url: str | None = None,
                   group_size: int | None = None, report_url: str | None = None,
                   fx_buttons: list[dict] | None = None, who: dict[int, str] | None = None) -> dict | None:
    """who：轉帳行專用的名字（一起結算的寫單位名稱）；None＝names。"""
    if not derivs:
        return None
    alt = (note or "") + "結算明細｜" + alt_text(derivs, names, rate, who)
    if compact(group_size) and ledger_url:        # 人多：一張小卡＋開網頁（同 settle_message 的規則）
        return message(_with_report(_with_fx([compact_detail_bubble(derivs, names, rate, pending, ledger_url, note, who)],
                                             fx_buttons), report_url), alt)
    # 4 人以內：矩陣（每人一欄）；5–12 人欄位太窄 → 清單版（每筆兩行＋每人一列的 ①②③ 表）
    bubbles = [b for d in derivs for b in (matrix_bubbles(d, names, desc, rate, pending, note, who)
                                           if len(d.people) <= MAX_PEOPLE_COLUMNS
                                           else list_bubbles(d, names, desc, rate, pending, note, who))]
    msg = message(_with_ledger(_with_fx(bubbles, fx_buttons), ledger_url, report_url), alt)
    if msg is not None:
        return msg
    # 太多帳目／人：只給摘要表（含驗算）＋提示
    extra = "｜".join(x for x in (note, WEB_NOTE) if x)
    return message(_with_ledger(_with_fx([summary_bubble(d, names, rate, pending, check=True, extra_note=extra, who=who)
                                          for d in derivs], fx_buttons), ledger_url, report_url), alt)
