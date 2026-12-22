#!/usr/bin/env python3
"""印出四人範例的結算 Flex JSON，可貼到 LINE Flex Message Simulator 預覽。

    .venv/bin/python scripts/flex_preview.py            # 結算（摘要表）
    .venv/bin/python scripts/flex_preview.py --detail   # 結算 明細（逐筆矩陣）
    .venv/bin/python scripts/flex_preview.py --repay    # 加一筆「還款 小王 給 Remus 1100」
    .venv/bin/python scripts/flex_preview.py --help-card  # 使用說明卡片（含 postback 按鈕）
    .venv/bin/python scripts/flex_preview.py --help-card --liff-on  # 使用說明（有設定 LIFF：表單開頭＋填表按鈕）
    .venv/bin/python scripts/flex_preview.py --help-card --web [--liff-on]  # 有說明網頁（PUBLIC_BASE_URL）：一張「怎麼用」卡
        → 沒有 --web 是沒設定網址時的備援（多張說明卡）
    .venv/bin/python scripts/flex_preview.py --menu [--liff-on]  # 「@我 選單」快捷按鈕卡（LIFF 開：填表按鈕；關：打字提示）
    .venv/bin/python scripts/flex_preview.py --intro [--liff-on] [--unregistered]  # 自我介紹卡（「@我 你可以幹嘛」）
    .venv/bin/python scripts/flex_preview.py --demo       # 「給我測試數據」的 50 筆假資料結算明細
    .venv/bin/python scripts/flex_preview.py --entry normal|review|multi   # 記帳結果卡片（含確認／刪除按鈕）
    .venv/bin/python scripts/flex_preview.py --entry custom   # 指定金額分攤的記帳卡（臭豆腐 280：Remus 100、帥哥馬克 180）
    .venv/bin/python scripts/flex_preview.py --entry delete               # 刪除第二步「確定刪除 #N？」
    .venv/bin/python scripts/flex_preview.py --choice list|currency|member|clarify|multi  # 按鈕選擇題
    .venv/bin/python scripts/flex_preview.py --choice options   # 語意不明給選項（同 commands.options_card）
    .venv/bin/python scripts/flex_preview.py --choice foreign|foreign_receipt   # 不支援的幣別（USD／外幣收據）
    .venv/bin/python scripts/flex_preview.py --choice quote_edit  # 引用記帳卡口語改帳 → 確認卡
    .venv/bin/python scripts/flex_preview.py --choice split_ask   # 分法的提問卡（指定金額／平分按鈕＋長按回覆）
    .venv/bin/python scripts/flex_preview.py --choice repay_confirm|repay_options|repay_payee  # 口語還款：確認／還款或記帳／選收錢的人
    .venv/bin/python scripts/flex_preview.py --learned [--rows 3]   # 管理員「學到的」清單（每列「忘記」按鈕）
    .venv/bin/python scripts/flex_preview.py --details [--rows 55]        # 明細（逐日、分頁）
    .venv/bin/python scripts/flex_preview.py --card members|fx_image|fx_list  # 通用結果卡
    .venv/bin/python scripts/flex_preview.py --spending|--personal|--pending   # 問句式查帳卡
    .venv/bin/python scripts/flex_preview.py --liff open|split|error   # LIFF 記帳表單：開表單／分帳二選一／表單訊息錯誤
    .venv/bin/python scripts/flex_preview.py --ledger open|settle|help   # 網頁帳本（M5）：「@我 帳本」卡／結算卡加按鈕／說明 ④ 加按鈕
    .venv/bin/python scripts/flex_preview.py --twd admin|receipts|live|none [--detail|--settle-mentions]
        → 合併台幣結算卡（2026-12-10 預設）：匯率來源＝管理員設定／換匯收據平均／兆豐牌價（含查詢時間）；
          none＝沒有任何匯率 → 原幣分開＋「台幣結算需要匯率」提示
    .venv/bin/python scripts/flex_preview.py --settle-mentions   # 結算整則回覆（flex＋textV2 @＋quick reply）
        → stdout 印 messages 陣列，可直接丟 LINE validate API（userId 是假的，validate 只檢查格式）
    .venv/bin/python scripts/flex_preview.py --setup enable|leave|country|dates|end|members|summary|summary_coadmin|summary_readonly|coadmin|disable
        → M4d 群組設定：啟用卡／退出確認／國家／出發日（datetimepicker）／回程日／人數／設定摘要（管理員、共同管理員、唯讀）／共同管理員／停用確認
    .venv/bin/python scripts/flex_preview.py --setup enable_web|resume_web|setup_done_web|summary_web|summary_web_coadmin|updated_web|setup_error
        → 有設定網頁（LIFF，2026-12-16）：啟用後〔⚙️ 開始設定〕／中途接回／第一次設定完（摘要＋加入進度）／
          摘要卡（管理員、共同管理員）／改完的摘要／送出錯誤
    .venv/bin/python scripts/flex_preview.py --members welcome|welcome_many|welcome_fail|add|add_button|register|roster_more|roster_less|gate
        → 新朋友入群（2026-12-10）：歡迎卡（一人／多人／取不到或不能用的名字）、「@我 加人」步驟卡（加入按鈕／附名單按鈕）、
          登記後「人數改成 N 並確認名單」、名單確認人數多／少、「全部分」被擋附按鈕
    .venv/bin/python scripts/flex_preview.py --admin    # 擁有者「@我 後台」卡（只有〔🛠 開啟後台〕按鈕；2026-12-16）
        → 未啟用群組的啟用卡（bot 入群、任何人 @我；沒核准的人按＝申請）看 --setup enable
    .venv/bin/python scripts/flex_preview.py --members join|join_some|join_shrink|join_more|join_ready|join_wizard|start|start_liff
        → 第一次設定帶路（2026-12-16）：加入卡「🙋 誰要一起記帳？」（剛設定完 0 人／有人剛加入〔不給縮小〕／不等了／
          多於設定／已確認／精靈還沒設人數）、開始使用卡（沒 LIFF／有 LIFF 填表按鈕）
    .venv/bin/python scripts/flex_preview.py --members join_web|welcome_web|add_web|join_error
        → 有加入網頁（LIFF，2026-12-16）：加入卡／歡迎卡（一顆共用按鈕）／加人步驟卡的〔🙋 我要加入記帳〕開網頁、加入失敗卡
    .venv/bin/python scripts/flex_preview.py --eight    # 8 人版：結算明細（清單版）
    .venv/bin/python scripts/flex_preview.py --stress   # 每種卡片的極端值（長名字、6 位數金額、100%、8／12 人…）
        → stdout 印 [{"name", "message"}] 陣列（可逐則丟 LINE validate API），stderr 印大小

Simulator 只吃 contents（bubble／carousel）；加 --message 印整個訊息物件（含 altText）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import demo, flex  # noqa: E402
from app.card_samples import *  # noqa: E402,F403
from app.card_samples import (CARDS, DESC, HELP_URL, MEMBER_KINDS, MEMBER_WEB_KINDS, NAMES, SETUP_KINDS,  # noqa: E402
                               SETUP_WEB_KINDS)
from app.settle import Exp, derive  # noqa: E402

def twd_rate(kind: str):
    """--twd：(RateSource 或 None, 卡片提示)。數字是範例，不連網。"""
    from decimal import Decimal

    from app.commands.settle_fx import live_rate_source, no_fx_note
    from app.fx_rates import Quote
    from app.settle import RateSource
    if kind == "admin":
        return RateSource(Decimal("7.05"), Decimal(1), "匯率 1 MYR = 7.05 TWD（管理員設定）", kind="admin"), None
    if kind == "receipts":
        return RateSource(Decimal(1500000), Decimal(178000), "換匯收據加權平均（2 張）1 MYR = 8.42697 TWD",
                          "要固定用這個匯率，請管理員打：匯率 MYR 8.42697", kind="receipts"), None
    if kind == "live":
        return live_rate_source(Quote("MYR", Decimal("6.74"), Decimal("8.515"), "2026-12-10 09:30"),
                                "2026-12-10T06:05:00.000Z"), None
    return None, no_fx_note("TWD", ["MYR"], short=True)


def settle_mentions(exps, rate=None, note=None) -> int:
    """跟 bot 實際送出的一樣：[結算 flex, textV2 @]，quick reply 掛在最後一則。帥哥馬克沒有 userId → 用名字。"""
    import sqlite3
    from app.commands import transfer_mentions
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE members (member_id, group_id, line_user_id, active)")
    conn.executemany("INSERT INTO members VALUES (?, 'g', ?, ?)", [
        (1, "U" + "1" * 32, 1), (2, "U" + "2" * 32, 1), (3, "U" + "3" * 32, 1), (4, "", 1)])
    derivs, pending = derive(exps, rate, units={})
    msgs = [flex.settle_message(derivs, pending, NAMES, rate, note=note), transfer_mentions(conn, "g", derivs, NAMES)]
    msgs = flex.with_quick_reply([m for m in msgs if m], flex.settle_quick(None, rate is not None))
    print(json.dumps(msgs, ensure_ascii=False, indent=2))
    print(f"（{len(msgs)} 則；{sum(flex._size(m) for m in msgs)} bytes）", file=sys.stderr)
    return 0


def stress() -> int:
    cases = stress_cases()  # noqa: F405
    out, ok = [], True
    for name, msg in cases.items():
        if msg is None:
            ok = False
            print(f"{name}: 超過限制 → 會改送純文字", file=sys.stderr)
            continue
        print(f"{name}: {flex._size(msg)} bytes", file=sys.stderr)
        out.append({"name": name, "message": msg})
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--detail", action="store_true")
    ap.add_argument("--repay", action="store_true")
    ap.add_argument("--message", action="store_true")
    ap.add_argument("--help-card", action="store_true")
    ap.add_argument("--liff-on", action="store_true", help="搭配 --help-card／--menu／--intro：模擬有設定 LIFF")
    ap.add_argument("--web", action="store_true", help="搭配 --help-card／--menu／--intro：模擬有說明網頁（PUBLIC_BASE_URL）")
    ap.add_argument("--menu", action="store_true")
    ap.add_argument("--intro", action="store_true")
    ap.add_argument("--remit", action="store_true", help="「@我 收款帳號」的小卡")
    ap.add_argument("--unregistered", action="store_true", help="搭配 --intro：發話者還沒登記（多一行怎麼登記）")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--entry", choices=["normal", "review", "multi", "delete", "custom"])
    ap.add_argument("--choice", choices=["list", "currency", "member", "clarify", "multi", "options", "foreign",
                                         "foreign_receipt", "quote_edit", "repay_confirm", "repay_options",
                                         "repay_payee", "split_ask", "web_ask"])
    ap.add_argument("--learned", action="store_true")
    ap.add_argument("--details", action="store_true")
    ap.add_argument("--rows", type=int)
    ap.add_argument("--card", choices=sorted([*CARDS, "members"]))
    ap.add_argument("--stress", action="store_true")
    ap.add_argument("--settle-mentions", action="store_true")
    ap.add_argument("--twd", choices=["admin", "receipts", "live", "none"])
    ap.add_argument("--liff", choices=["open", "split", "error"])
    ap.add_argument("--ledger", choices=["open", "settle", "help"])
    ap.add_argument("--setup", choices=SETUP_KINDS + SETUP_WEB_KINDS)
    ap.add_argument("--members", choices=MEMBER_KINDS + MEMBER_WEB_KINDS)
    ap.add_argument("--eight", action="store_true")
    ap.add_argument("--admin", action="store_true")
    for v in ("spending", "personal", "pending"):
        ap.add_argument(f"--{v}", action="store_true")
    a = ap.parse_args()
    exps = [exp(1, 400000, 1, [1, 2, 3, 4]), exp(2, 120000, 2, [2, 3]),
            exp(3, 80000, 3, [1, 2, 3, 4]), exp(4, 40000, 4, [1, 2, 3, 4])]
    if a.repay:
        exps.append(Exp(5, "MYR", 110000, 3, ((1, 110000),), False, "repayment"))
    rate, note = twd_rate(a.twd) if a.twd else (None, None)
    exps.append(Exp(6, "TWD", 90000, 2, ((1, 30000), (2, 30000), (4, 30000))))   # 台幣帳：合併時一起算
    if not a.twd:
        exps.pop()                                                                # 不加 --twd：維持舊範例
    derivs, pending = derive(exps, rate, units={})
    if a.stress:
        return stress()
    if a.settle_mentions:
        return settle_mentions(exps, rate, note)
    if view := next((v for v in ("spending", "personal", "pending") if getattr(a, v)), None):
        msg = summary_preview(view)
    elif a.setup:
        msg = setup_preview(a.setup)
    elif a.members:
        msg = member_preview(a.members)  # noqa: F405
    elif a.eight:
        msg = eight_detail()
    elif a.admin:
        msg = flex.admin_open_message(ADMIN_URL)  # noqa: F405
    elif a.entry:
        msg = entry_preview(a.entry)
    elif a.liff:
        msg = liff_preview(a.liff)
    elif a.ledger:
        msg = ledger_preview(a.ledger)  # noqa: F405
    elif a.choice:
        msg = choice_preview(a.choice)
    elif a.learned:
        msg = flex.learned_message(learned_items(a.rows or 3), "🧠 學到的說法")
    elif a.details:
        msg = details_preview(a.rows or 14)
    elif a.card == "members":
        msg = members_preview()
    elif a.card:
        text, fx = CARDS[a.card]
        buttons = [flex.fx_set_button(fx)] if fx else None
        msg = flex.text_card(text, buttons)
    elif a.intro:
        msg = flex.intro_message("MYR", LIFF_URL if a.liff_on else None, register_hint=a.unregistered,
                                 help_url=HELP_URL if a.web else None)
    elif a.menu:
        msg = flex.menu_message(LIFF_URL if a.liff_on else None, HELP_URL if a.web else None)
    elif a.remit:
        msg = flex.remit_message(REPAY_URL + "&mine=1")  # noqa: F405
    elif a.help_card and a.web:
        msg = flex.help_card_message("MYR", HELP_URL, LIFF_URL if a.liff_on else None)
    elif a.help_card:
        msg = flex.help_message("MYR", 10, form_url=LIFF_URL if a.liff_on else None)
    elif a.demo:
        d_exps, d_names, d_desc = demo.dataset()
        d_derivs, d_pending = derive(d_exps, units={})
        msg = flex.detail_message(d_derivs, d_pending, d_names, d_desc, note=demo.NOTE)
    elif a.detail:
        msg = flex.detail_message(derivs, pending, NAMES, {**DESC, 6: "台幣晚餐"}, rate, note=note)
    else:
        msg = flex.settle_message(derivs, pending, NAMES, rate, note=note)
    if msg is None:
        print("超過 Flex 限制，實際會改送純文字", file=sys.stderr)
        return 1
    print(json.dumps(msg if a.message else msg["contents"], ensure_ascii=False, indent=2))
    print(f"（{flex._size(msg)} bytes；bubble 數 {len(msg['contents'].get('contents', [0]))}）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
