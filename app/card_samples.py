"""卡片最壞情況樣本（記憶體假資料，不碰帳本）。

scripts/flex_preview.py 用來印 JSON／--stress；「卡片檢查」隱藏指令用來在真手機上看有沒有被切字。
"""

from __future__ import annotations

from . import demo, flex  # noqa: F401
from .currency import format_money
from .ledger import split_equal
from .settle import Exp, Unit, derive

NAMES = {1: "Remus", 2: "阿明", 3: "小王", 4: "帥哥馬克"}
DESC = {1: "晚餐", 2: "計程車", 3: "宵夜", 4: "水果", 5: "還款"}


def exp(seq, amount, payer, ids):
    return Exp(seq, "MYR", amount, payer, tuple(sorted(split_equal(amount, ids, payer))))


def card(seq, amount, payer, ids, desc, merchant=None, review=False, notes=(), names=None):
    names = names or NAMES
    return {"seq_no": seq, "description": desc, "merchant": merchant, "currency": "MYR", "amount_minor": amount,
            "payer": names[payer], "shares": [(names[m], v) for m, v in split_equal(amount, ids, payer)],
            "needs_review": review, "notes": list(notes)}


def custom_card(seq, amount, payer, ids, split, desc, names=None, **kw):
    """指定金額分攤（§8.4a）的記帳卡：split＝{"portions": [{amount, members}], "rest": [...]}。"""
    from .ledger import compute_shares, split_note
    names = names or NAMES
    return dict(card(seq, amount, payer, ids, desc, names=names, **kw), custom=True,
                shares=[(names[m], v) for m, v in compute_shares(amount, ids, payer, split)],
                split_note=split_note(split, amount, lambda m: names[m], "MYR"))


def items_card(names=None, big: bool = False) -> dict:
    """收據逐項分改好後的記帳卡（§8.4d）：每人金額下面寫他的品項；還能再按〔🧾 逐項分〕。big＝有人超過 5 樣、名字最長、待確認。"""
    from .item_split import item_split
    from .ledger import compute_shares, item_notes
    names = names or NAMES
    ids = list(names)
    rows = [("海南雞飯", 1200, []), ("叻沙", 1500, []), ("炒粿條", 1300, [ids[1]]), ("肉骨茶", 1800, []),
            ("冰咖啡", 500, [ids[3]]), ("啤酒", 1500, ids[1:3]), ("薏米水", 400, [ids[3]])]
    if big:
        rows = [(f"超級豪華海鮮大餐含龍蝦帝王蟹{i} x4", 1000 * i, ids[i % len(ids):][:3]) for i in range(1, 25)] + rows
    amount = 99999999 if big else 12760
    got, split = item_split(amount, ids[0], [{"n": n, "a": a, "m": m} for n, a, m in rows], ids, 1)
    seq = 9999 if big else 18
    who = [m for m, _ in compute_shares(amount, got, ids[0], split)]
    return dict(custom_card(seq, amount, ids[0], got, split, "晚餐", names=names, review=big),
                **item_notes(split, who, lambda m: names[m]),
                edit_url=LIFF_URL + f"&e={seq}", items_url=ITEMS_URL + f"&e={seq}",
                group_size=len(names), everyone=True, **({} if big else {"status": ("✏️ 已修改", flex.BLUE)}))


def web_ask_preview(big: bool = False):
    """多人一起付、加不起來（MP-03）：一句問題＋〔📝 用網頁填〕；big＝還有兩個以上合理選項時多一顆。"""
    from .intent import ASK_CARD_HINT, ASK_PAID_SUM, WEB_LABEL
    opts, note = [], None
    said, question = "住宿 12000 阿明付 8000 小王付 3000", ASK_PAID_SUM.format(paid="11,000", total="12,000")
    if big:
        said, question = LONG_SAID, "8000 和 3000 是各自付的，還是只記其中一筆就好，另外那筆已經有人記過了？"
        opts = [("o1", "只記 Christopher 8000"), ("o2", "只記帥哥馬克付的 3000"), ("cancel", "取消")]
        note = ASK_CARD_HINT
    return flex.choice_message("❓ 想確認一下", [f"你說：{said[:60]}"], question, opts, "Tok3n_preview", note=note,
                               web=(WEB_LABEL, LIFF_URL))


def split_ask_preview(big: bool = False):
    """分法的提問卡（§8.4a）：模型給的每種解讀＝按鈕；內文列每個解讀算出來的每人金額；可長按回覆。"""
    from .intent import SPLIT_HINT
    if big:
        said = "超級豪華海鮮大餐含龍蝦帝王蟹 999999.99 Christopher 付的，帥哥馬克 333333.33"
        read = ["帥哥馬克點的：Christopher Alexander 333333.33、帥哥馬克 666666.66",
                "帥哥馬克總共出：Christopher Alexander 666666.66、帥哥馬克 333333.33"]
        opts = [("o1", "帥哥馬克點的"), ("o2", "帥哥馬克總共出"), ("cancel", "取消")]
        question = "333333.33 是帥哥馬克自己點的（再一起分剩下的），還是帥哥馬克總共只出這麼多？"
    else:
        said = "晚餐 1500 我付，阿明 600"
        read = ["600 是阿明點的：Remus 450、阿明 1050", "阿明總共出 600：Remus 900、阿明 600"]
        opts = [("o1", "600 是阿明點的"), ("o2", "阿明總共出 600"), ("cancel", "取消")]
        question = "600 是阿明自己點的（再一起分剩下的），還是阿明總共只出 600？"
    return flex.choice_message("❓ 想確認一下", [f"你說：{said[:60]}", *read], question, opts, "Tok3n_preview",
                               note=SPLIT_HINT)


def entry_preview(kind: str):
    if kind == "delete":
        return flex.delete_confirm_message(12, f"午餐 {format_money('MYR', 8640)} Remus 付")
    if kind == "custom":                     # 臭豆腐：總額 280、Remus 指定 100、帥哥馬克 平分剩下的 180
        tofu = custom_card(15, 28000, 4, [1, 4], {"portions": [{"amount": 10000, "members": [1]}], "rest": [4]},
                           "臭豆腐")
        wine = custom_card(16, 800000, 1, [1, 2, 3, 4],        # 酒 2000 阿明、小王分，剩下大家平分
                           {"portions": [{"amount": 200000, "members": [2, 3]}], "rest": [1, 2, 3, 4]}, "晚餐")
        return flex.entry_message([tofu, wine], f"記帳：#15 {format_money('MYR', 28000)}、#16 {format_money('MYR', 150000)}")
    normal = dict(card(12, 8640, 1, [1, 2, 3, 4], "午餐", "Nasi Kandar"), edit_url=LIFF_URL + "&e=12",
                  items_url=ITEMS_URL + "&e=12")
    review = dict(card(13, 15800, 2, [1, 2, 3], None, "Village Park", True,
                       ["⚠ 需要確認：讀到小計 150.00、總額 158.00，請核對"]), edit_url=LIFF_URL + "&e=13",
                  items_url=ITEMS_URL + "&e=13")
    if kind == "normal":
        return flex.entry_message([normal], f"記帳：#12 {format_money('MYR', 8640)}")
    if kind == "review":
        return flex.entry_message([review], f"記帳：#13 {format_money('MYR', 15800)}（待確認）")
    multi = [normal, review, card(14, 1001, 3, [3, 4], "飲料", "Tealive")]
    return flex.entry_message(multi, "記帳：#12、#13、#14")


def fx_sample(twd_minor: int, myr_minor: int, merchant: str | None, n: int = 1) -> tuple[str, dict | None]:
    """換匯收據回覆（B 批的實際格式：fx_receipt.format_calc／button_of；付 TWD 收 MYR、結算 TWD）。
    n ≥ 2 → 加上「目前 n 張收據加權平均」（假設每張都一樣）。"""
    from fractions import Fraction

    from . import fx_receipt
    c = fx_receipt.FxCalc("MYR", "TWD", Fraction(twd_minor, myr_minor), myr_minor, twd_minor, "TWD", None, None,
                          None, merchant)
    avg = fx_receipt.Avg("MYR", "TWD", n, myr_minor * n, twd_minor * n) if n >= 2 else None
    return fx_receipt.format_calc(c, avg, base="TWD"), fx_receipt.button_of(c, "TWD")


def fx_pending_sample(twd_minor: int, myr_minor: int, merchant: str | None, warning: str | None = None):
    """成員傳的換匯收據等管理員確認（FX-03；settle_fx.pending_card 的實際卡片）。"""
    from fractions import Fraction

    from . import fx_receipt
    from .commands.settle_fx import pending_card
    c = fx_receipt.FxCalc("MYR", "TWD", Fraction(twd_minor, myr_minor), myr_minor, twd_minor, "TWD", None, warning,
                          None, merchant)
    return pending_card(fx_receipt.format_calc(c, None, base="TWD", pending=True), "01HZZZZZZZZZZZZZZZZZZZZZZZ")


def fx_list_sample(twd_minor: int, myr_minor: int, merchant: str | None, n: int = 1) -> str:
    """換匯收據清單（同 fx_receipt.list_text 的格式；n 張一樣的收據）。"""
    from fractions import Fraction

    from .fx_receipt import num_text
    rate = num_text(Fraction(twd_minor, myr_minor))
    row = f"{format_money('TWD', twd_minor)} ↔ {format_money('MYR', myr_minor)}｜1 MYR = {rate} TWD" \
        + (f"｜{merchant}" if merchant else "")
    return "\n".join(["💱 換匯收據清單", *(f"{i}. {row}" for i in range(1, n + 1)),
                      f"加權平均（{n} 張）：1 MYR = {rate} TWD", "刪掉某張：匯率 刪 2"])


CARDS = {
    "fx_image": fx_sample(1500000, 178000, "Max Money"),
    "fx_list": (fx_list_sample(1500000, 178000, "Max Money"), None),
}


def members_preview(big: bool = False):
    """成員卡：一般（4 人、有別名、有停用）／--stress（長名字、每人 5 個別名）。"""
    title = "👥 成員（全部分 3 人／設定 4 人，名單已確認）"
    if big:
        names = ["Christopher Alexander Wellington", "帥哥馬克超級無敵長的名字二十", "Remus", "阿明"]
        members = [{"name": n, "aliases": [f"{n[:8]}{j}" for j in "ABCDE"], "active": i != 1}
                   for i, n in enumerate(names)]
        footer = ["未登記：Christopher Alexander、（未知）、Someone With A Very Long LINE Display Name（請按〔🙋 我要加入記帳〕；@我 加入 叫出按鈕）"]
    else:
        members = [{"name": "Remus", "aliases": ["R", "Re"], "active": True},
                   {"name": "阿明", "aliases": [], "active": True},
                   {"name": "小王", "aliases": ["王王"], "active": True},
                   {"name": "帥哥馬克", "aliases": ["馬克", "Mark"], "active": False}]
        footer = ["未登記：Jenny（請按〔🙋 我要加入記帳〕；@我 加入 叫出按鈕）"]
    return flex.members_message(title, members, footer, title)


def choice_preview(kind: str):
    lines = [{"date": "2026-12-07", "merchant": "全家", "amount_minor": 10200},
             {"date": "2026-12-07", "merchant": "7-ELEVEN", "amount_minor": 3500},
             {"date": "2026-12-06", "merchant": "樂家康", "amount_minor": 9600},
             {"date": "2026-12-06", "merchant": "娜塔亞", "amount_minor": 6500}]
    if kind == "list":
        from app import choices
        read = choices.list_card_lines({"lines": lines}, "TWD") + ["付款人：Mark", "分攤：全部 4 人"]
        return flex.choice_message("🧾 這張圖有 4 筆消費", read, "要合併成一筆，還是分開記？",
                                   [("merge", f"合併成一筆 {format_money('TWD', 29800)}"), ("split", "分開記 4 筆"), ("cancel", "取消")],
                                   "Tok3n_preview", "也可以打：@我 合併／@我 分開／@我 取消")
    if kind == "multi":
        read = [f"1. 午餐：{format_money('MYR', 48000)}", "・Mark 付｜Remus、阿明、小王、Mark 分，每人 120.00",
                f"2. 酒：{format_money('MYR', 120000)}", "・Mark 付｜Remus 分，每人 1,200.00",
                f"3. 飲料：{format_money('MYR', 3000)}", "・Mark 自己負擔",
                f"4. 烤肉：{format_money('MYR', 33000)}", "・Mark 付｜Remus、阿明、小王、Mark 分，每人 82.50"]
        return flex.choice_message(f"🧾 一次記 4 筆（共 {format_money('MYR', 204000)}）", read, "確認無誤就全部記下",
                                   [("confirm", "全部記下（4 筆）"), ("cancel", "取消")], "Tok3n_preview",
                                   "也可以打：@我 全部記下／@我 取消")
    if kind == "currency":
        return flex.choice_message("💱 看不出幣別", ["Nasi Kandar：86.40", "付款人：Remus", "分攤：全部 4 人"],
                                   "這是哪個幣別？", [("MYR", "MYR 馬幣"), ("TWD", "TWD 台幣"), ("cancel", "取消")],
                                   "Tok3n_preview")
    if kind in ("foreign", "foreign_receipt"):
        return foreign_preview("MXN" if kind == "foreign" else "OTHER", "早餐", [1800])
    if kind == "quote_edit":
        return flex.choice_message("✏️ 要這樣改 #16 嗎？", ["指令：改 #16 幣別 MYR"], "按「✅ 執行」才會生效",
                                   [("run", "✅ 執行"), ("cancel", "取消")], "Tok3n_preview",
                                   "也可以直接打：@我 改 #16 幣別 MYR")
    if kind == "member":
        return flex.choice_message("👤 找不到成員「阿名」", ["你剛剛說：晚餐 120 阿名付 全部分"], "你是指誰？",
                                   [("m2", "阿明"), ("m4", "阿傑"), ("cancel", "取消")], "Tok3n_preview",
                                   "也可以直接打名字，例：@我 阿明")
    if kind == "maybe_name":
        return maybe_name_preview()
    if kind == "options":
        return options_preview("錢的事怎樣了", ["看我要付/收多少", "看大家花了多少", "看結算"])
    if kind == "repay_confirm":
        return repay_preview("M給了R 601元", 4, 1, 60100)
    if kind == "repay_options":
        return repay_preview("M幫R付了601", 4, 1, 60100, ambiguous=True)
    if kind == "repay_payee":
        return repay_preview("M還了 601", 4, None, 60100)
    if kind == "split_ask":
        return split_ask_preview()
    if kind == "web_ask":
        return web_ask_preview()
    return flex.choice_message("❓ 需要確認", ["需要確認：目前只支援平分"], "請照這個格式重打一次",
                               [("cancel", "取消")], "Tok3n_preview", "例：@我 晚餐 120 全部分")


def maybe_name_preview(big: bool = False):
    """「晚餐 400 奶奶 分」奶奶不在名單上（RD-02；跟 inline_add.rule_card 同一份內容）；big＝長名字、三個相近的人。"""
    from .inline_add import maybe_view
    if big:
        view = maybe_view("Chri", LONG_SAID[:60], 12, [(1, "Christopher Alexander"), (2, "Christina Wong"),
                                                       (3, "超級長的暱稱二十個字以內的人")], [])
    else:
        view = maybe_view("奶奶", "晚餐 400 奶奶 分", 4, [], [])
    title, read, question, options, note = view
    return flex.choice_message(title, read, question, options, "Tok3n_preview", note=note, stack=True)


def foreign_preview(code: str, desc: str, amounts: list[int], payer: str = "Mark", split: str = "全部 4 人",
                    default: str = "MYR"):
    """跟 entries.ask_reply（currency＋foreign）同一套文字與按鈕（預設幣別不是 TWD → 三顆按鈕）。"""
    from app import entries
    title, question, options, hint = entries.foreign_card(code, amounts, default)
    read = [f"{desc}：{entries._foreign_money(code, a)}" for a in amounts] + [f"付款人：{payer}", f"分攤：{split}"]
    return flex.choice_message(title, read, question, options, "Tok3n_preview", hint)


def options_preview(said: str, labels: list[str], again: bool = False):
    """跟 commands.options_card 同一條路：標題、「你說：…」、每個選項 o1..＋取消。"""
    opts = [(f"o{i + 1}", label) for i, label in enumerate(labels)] + [("cancel", "取消")]
    title = "🤔 我不太確定你想看哪個？" if not again else "🤔 好，那你是想看哪個？"
    return flex.choice_message(title, [f"你說：{said[:60]}"], "請選一個（我會記住，下次同樣問法直接回答）",
                               opts, "Tok3n_preview")


def repay_preview(said: str, payer, payee, amount: int, ambiguous: bool = False, names=NAMES,
                  currency: str = "TWD"):
    """跟 intent.repay_card 同一套內容（intent.repay_layout）。"""
    from app import intent
    payload = {"payer": payer, "payee": payee, "amount_minor": amount, "currency": currency,
               "ambiguous": ambiguous, "said": said[:60]}
    title, read, question, options = intent.repay_layout(payload, names.get, sorted(names))
    return flex.choice_message(title, read, question, options, "Tok3n_preview")


def learned_items(n: int, big: bool = False) -> list[dict]:
    """「學到的」假資料（形狀同 commands.learned_list 傳給 flex.learned_message 的 item）。"""
    said = ["錢的事怎樣了", "吃的到底花多少", "帳怎樣", "阿明還欠多少", "今天的帳"]
    resolved = ["個人收付（自己）", "花了多少（food）", "結算", "個人收付（提到的人）", "花了多少（today）"]
    long_said = "那個我們上次在雲頂高原那間超級豪華海鮮餐廳吃的龍蝦帝王蟹到底大家各自要付多少錢啊"
    return [{"id": i, "text": long_said if big else said[(i - 1) % 5],
             "resolved": "個人收付（2027-01-09・food・提到的人）" if big else resolved[(i - 1) % 5],
             "hits": 99999 if big else 7 - i % 7, "disabled": int(i % 6 == 0), "executable": int(i % 4 != 0)}
            for i in range(1, n + 1)]


def details_preview(n: int):
    from app import format as fmt
    rows = []
    for i in range(1, n + 1):
        payer = NAMES[(i % 4) + 1]
        if i % 9 == 0:
            rows.append({"seq_no": i, "kind": "repayment", "description": "還款", "merchant": None, "currency": "MYR",
                         "amount_minor": 5000, "payer": payer, "shares": [("Remus", 5000)], "needs_review": 0,
                         "occurred_on": f"2027-01-{9 + i // 6:02d}"})
            continue
        rows.append({"seq_no": i, "kind": "expense", "description": DESC.get(i % 5 or 1, "晚餐"),
                     "merchant": "Nasi Kandar" if i % 3 == 0 else None, "currency": "TWD" if i % 7 == 0 else "MYR",
                     "amount_minor": 1234 * i, "payer": payer, "shares": [], "needs_review": int(i % 8 == 0),
                     "occurred_on": f"2027-01-{9 + i // 6:02d}"})
    size = flex.DETAIL_PAGE_ROWS
    pages = (len(rows) + size - 1) // size
    return flex.details_message(rows[:size], "全部明細", 1, fmt.detail_totals(rows),
                                "目前餘額：Remus +120.00、阿明 -40.00…", "cmd=details&arg=all&page=2" if pages > 1 else None,
                                pages)


def wide_matrix():
    """4 人、每格 5–6 位數、長名字、付款人沒分到（顯示「付」）、還款列。"""
    names = {1: "Christopher", 2: "帥哥馬克啊", 3: "Alexandra", 4: "阿明阿明阿明"}
    desc = {i: "超級豪華海鮮大餐含龍蝦帝王蟹" for i in range(1, 15)}
    exps = [exp(i, 9999999 - i, 1 + i % 4, [1, 2, 3, 4]) for i in range(1, 12)]
    exps += [exp(12, 493824, 1, [2, 3, 4]), exp(13, 123456, 2, [1, 3])]
    exps.append(Exp(14, "MYR", 9999999, 3, ((1, 9999999),), False, "repayment"))
    derivs, pending = derive(exps, units={})
    return flex.detail_message(derivs, pending, names, desc)


def summary_rows(big: bool = False, realistic: bool = False) -> list[dict]:
    """問句式查帳用的帳（跟 summary.rows 同形狀）；big＝極端值。"""
    from app import summary
    cats = ["food", "transport", "lodging", "ticket", "shopping", "other"]
    descs = ["晚餐", "Grab", "飯店", "雙子星塔門票", "伴手禮", "SIM 卡"]
    out = []
    n = 30 if big else 8
    for i in range(1, n + 1):
        payer = 1 + i % 4
        ids = [1, 2, 3, 4] if i % 3 else [payer, 1 + (payer % 4)]
        amount = (99999999 - i) if big else (i * 791939 % 8900000 + 100000) if realistic else 1000 * (i * 37 % 90 + 10)
        cur = "TWD" if big and i % 5 == 0 else "MYR"
        r = {"seq_no": i, "currency": cur, "amount_minor": amount, "payer": payer, "needs_review": int(i % 7 == 0),
             "kind": "repayment" if i == 6 else "expense", "occurred_on": f"2027-01-{1 + i % (14 if big else 3):02d}",
             "category": None, "merchant": "Restoran Nasi Kandar Pelita Jalan Ampang" if big else None,
             "description": ("超級豪華海鮮大餐含龍蝦帝王蟹與香檳塔" if big and i % 2 else descs[i % 6]),
             "shares": sorted(split_equal(amount, ids, payer))}
        r["cat"] = cats[i % 6] if big else summary.category_of(r)
        out.append(r)
    return out


def summary_preview(view: str, big: bool = False, names=None, realistic: bool = False):
    from app import summary
    names = names or ({1: "帥哥馬克", 2: "Christopher", 3: "阿明", 4: "小王"} if big else NAMES)
    rows = summary_rows(big, realistic)
    scope = summary.Scope(None, None, "全部")
    if view == "spending":
        return summary.spending_message(summary.spending(rows, scope), names)
    if view == "personal":
        exps = [Exp(r["seq_no"], r["currency"], r["amount_minor"], r["payer"], tuple(r["shares"]),
                    bool(r["needs_review"]), r["kind"]) for r in rows]
        return summary.personal_message(summary.personal(rows, exps, 1, True, scope, None), names)
    return summary.pending_message([dict(r, needs_review=1) for r in rows], names)


LIFF_URL = "https://liff.line.me/2001234567-AbCdEfGh?t=" + "Q2dyb3VwLWlkfDE3OTk5OTk5OTl8" * 4


JOIN_URL = "https://liff.line.me/2001234567-AbCdEfGh/join?t=" + "Q2dyb3VwLWlkfDE3OTk5OTk5OTl8" * 4   # 加入網頁
LEDGER_URL = "https://liff.line.me/2001234567-Ledger01?t=" + "Q2dyb3VwLWlkfDE3OTk5OTk5OTl8" * 4
ITEMS_URL = LIFF_URL.replace("?t=", "/items?t=")   # 〔🧾 逐項分〕（§8.4d）
REPAY_URL = LIFF_URL.replace("?t=", "/repay?t=")   # 〔匯款帳號・登記還款〕（joint-settlement §5.5）
REPORT_URL = LEDGER_URL + "&a=report"          # 〔⬇️ 下載報告〕（settlement-report §5.6）
# 結算卡〔固定 X 匯率〕最多 3 顆（FX-02）：最長的數字（IDR 這類小數多的）＋經美金換算的長分數
FX_FIX_SAMPLE = [flex.fx_fix_button(c, "TWD", t, f"cmd=fx_set&c={c}&b=TWD&n={'9' * 30}&d={'7' * 30}")
                 for c, t in (("IDR", "0.00198765"), ("PHP", "0.555872"), ("VND", "0.00123457"))]
ADMIN_URL = "https://liff.line.me/2001234567-Ledger01/admin"
HELP_URL = "https://linebot.example.com/help"     # 說明網頁（PUBLIC_BASE_URL＋/help）


def ledger_preview(kind: str, url: str = LEDGER_URL):
    """M5 網頁帳本的入口：open＝「@我 帳本」卡；settle＝結算卡（最後加網頁帳本按鈕）；help＝說明 ④ 加按鈕。"""
    if kind == "open":
        return flex.ledger_open_message(url)
    if kind == "settle":
        derivs, pending = derive([exp(1, 400000, 1, [1, 2, 3, 4]), exp(2, 120000, 2, [2, 3])], units={})
        return flex.settle_message(derivs, pending, NAMES, ledger_url=url, report_url=url + "&a=report",
                                   repay_url=REPAY_URL)
    return flex.help_message("MYR", 10, form_url=LIFF_URL, ledger_url=url)


def liff_preview(kind: str, url: str = LIFF_URL, error: str = "找不到啟用中的成員「阿明」，請重新填表"):
    if kind == "open":
        return flex.liff_open_message(url)
    if kind == "split":
        return flex.liff_split_message(url)
    return flex.liff_error_message(error, url)


EIGHT = {1: "Christopher", 2: "帥哥馬克超級長", 3: "Alexandra", 4: "阿明阿明阿明", 5: "Remus", 6: "小王",
         7: "Jennifer Lopez", 8: "阿傑"}
# 12 人（群組人數上限，2026-12-17）：前 8 位同 EIGHT，再加 4 位長名字
TWELVE = {**EIGHT, 9: "Maximilian", 10: "林志玲志玲玲", 11: "Christina Wong", 12: "超級長的暱稱二十個字以內的人"}


def crowd_detail(names: dict, n: int = 12, big: bool = False, ledger_url: str | None = None):
    """多人（8／12 人）：各種分法（全員、5 人、2 人、單人、雙數號、單數號＋最後一位、不平分的 1 分錢差）＋還款。
    ledger_url 有給 → 人多的精簡卡（一張小卡＋開網頁）；沒給 → 沒設定網頁帳本時的完整清單版（備援）。"""
    k = len(names)
    everyone = list(range(1, k + 1))
    groups = [everyone, [1, 2, 3, 4, 5], [6, 7], [k], everyone[1::2], everyone[0::2] + ([k] if k % 2 == 0 else [])]
    exps = [exp(i, (9999999 - i) if big else 1000 * (i * 37 % 90 + 10) + 1, 1 + i % k, groups[i % len(groups)])
            for i in range(1, n + 1)]
    exps.append(Exp(n + 1, "MYR", 99999 if not big else 9999999, 3, ((7, 99999 if not big else 9999999),),
                    False, "repayment"))
    desc = {i: ("超級豪華海鮮大餐含龍蝦帝王蟹" if big else DESC.get(i % 5 or 1, "晚餐")) for i in range(1, n + 2)}
    derivs, pending = derive(exps, units={})
    return flex.detail_message(derivs, pending, names, desc, ledger_url=ledger_url, group_size=k,
                               report_url=ledger_url and ledger_url + "&a=report")


def eight_detail(n: int = 12, big: bool = False):
    """8 人：各種分法（全員、5 人、2 人、單人、不平分的 1 分錢差）＋還款。"""
    return crowd_detail(EIGHT, n, big)


def crowd_cases(names: dict, tag: str) -> dict:
    """多人（8／12 人）的每張跟人數有關的卡片（--stress 一起跑）：結算摘要＋明細、記帳卡（平分／不平分）、
    花費／個人收付、成員卡；12 人再加待確認、還款選人（誰還／還給誰）、歡迎卡、加入卡。
    人數 ≥ flex.COMPACT_FROM → 結算、明細、記帳是精簡卡（假的網頁帳本網址）；花費維持完整卡（網頁沒有同等內容）；
    settle_detail_*_big 故意不給網址＝沒設定網頁帳本時退回的完整清單版。"""
    from app import summary
    k = len(names)
    everyone = list(range(1, k + 1))
    big = [exp(1, 99999999, 1, everyone), exp(2, 12345677, 2, everyone[:-1]), exp(3, 88888888, 3, [2, 5])]
    derivs, pending = derive(big, units={})
    total = 99999999 // k * k
    shares = [(names[m], v) for m, v in split_equal(total, everyone, 1)]
    entry = {"seq_no": 9999, "description": "超級豪華海鮮大餐含龍蝦帝王蟹與香檳塔", "merchant": None,
             "currency": "MYR", "amount_minor": total, "payer": names[1], "shares": shares,
             "needs_review": True, "notes": ["⚠ 驗算不符"], "group_size": k, "everyone": True}
    uneven = [(n, 33333333 if i == 0 else 22222222 if i == 1 else v) for i, (n, v) in enumerate(shares)]
    some = everyone[: k - 5]
    subset = [(names[m], v) for m, v in split_equal(100000, some, 1)]          # 1000.00 給 k−5 人：除不盡差 1 分
    rows = []
    for i in range(1, 31):
        ids = everyone if i % 2 else [1 + i % k, 1 + (i + 3) % k]
        amount = 99999999 - i
        rows.append({"seq_no": i, "currency": "MYR", "amount_minor": amount, "payer": 1 + i % k,
                     "needs_review": int(i % 7 == 0), "kind": "expense", "occurred_on": f"2027-01-{1 + i % 9:02d}",
                     "category": None, "merchant": None, "description": "晚餐", "cat": "food",
                     "shares": sorted(split_equal(amount, ids, 1 + i % k))})
    scope = summary.Scope(None, None, "全部")
    exps = [Exp(r["seq_no"], r["currency"], r["amount_minor"], r["payer"], tuple(r["shares"]),
                bool(r["needs_review"]), r["kind"]) for r in rows]
    out = {
        f"settle_{tag}": flex.settle_message(derivs, pending, names, ledger_url=LEDGER_URL, group_size=k,
                                             report_url=REPORT_URL, repay_url=REPAY_URL),
        f"settle_{tag}_fx": flex.settle_message(derivs, pending, names, ledger_url=LEDGER_URL, group_size=k,
                                                report_url=REPORT_URL, fx_buttons=FX_FIX_SAMPLE,
                                                repay_url=REPAY_URL),
        f"settle_detail_{tag}_fx": flex.detail_message(derivs, pending, names, {}, ledger_url=LEDGER_URL,
                                                       group_size=k, report_url=REPORT_URL, fx_buttons=FX_FIX_SAMPLE),
        f"settle_detail_{tag}": crowd_detail(names, ledger_url=LEDGER_URL),
        # 極端值的明細（不給網址＝沒設定網頁帳本的備援）：8 人 60 筆、12 人 48 筆都還是清單版（12 人約 50 筆以上改送摘要＋網頁提示）
        f"settle_detail_{tag}_big": crowd_detail(names, 60 if k <= 8 else 48, big=True),
        f"entry_{tag}_equal": flex.entry_message([entry], "記帳：#9999"),
        f"entry_{tag}_uneven": flex.entry_message([dict(entry, shares=uneven)], "記帳：#9999"),
        f"entry_{tag}_subset": flex.entry_message([dict(entry, amount_minor=100000, shares=subset, everyone=False)],
                                                  "記帳：#9999"),
        f"entry_{tag}_all_differ": flex.entry_message([dict(entry, shares=[(n, 99999999 - i) for i, (n, _) in
                                                                           enumerate(shares)])], "記帳：#9999"),
        f"spending_{tag}": summary.spending_message(summary.spending(rows, scope), names),
        f"personal_{tag}": summary.personal_message(summary.personal(rows, exps, 1, True, scope, None), names),
        f"members_{tag}": flex.members_message(f"👥 成員（全部分 {k} 人／設定 {k} 人，名單已確認）", [
            {"name": n, "aliases": [f"{n[:6]}{j}" for j in "ABC"], "active": True} for n in names.values()],
            [], "👥 成員"),
    }
    if k > 8:          # 8 人版沿用原本的張數；12 人另外驗待確認、還款選人、入群／加入卡（群組設定卡的 12 人版＝setup_*）
        from app import commands
        out[f"pending_{tag}"] = summary.pending_message([dict(r, needs_review=1) for r in rows], names)
        out[f"choice_repay_payer_{tag}"] = repay_preview(LONG_SAID, None, 1, 99999999, names=names)
        out[f"choice_repay_payee_{tag}"] = repay_preview(LONG_SAID, 2, None, 99999999, names=names)
        people = [{"uid": f"U{i}", "name": n, "state": "ok", "reason": None} for i, n in names.items()]
        title, lines, acts, note = commands.welcome_view(flex.BOT_NAME, people)
        out[f"member_welcome_many_{tag}"] = flex.action_card(title, lines, acts, note, accent=flex.GREEN,
                                                             primary=len(acts))
        for kind, (count, expected, ready) in {"join_more": (k, k - 1, False), "join_ready": (k, k, True)}.items():
            title, lines, pairs, note = commands.join_view(list(names.values())[:count], expected, ready, True)
            acts = [flex.postback_action(label, data, f"（{label}）") for label, data in pairs]
            out[f"member_{kind}_{tag}"] = flex.action_card(title, lines, acts, note, accent=flex.GREEN, primary=1)
    return out


def eight_cases() -> dict:
    """8 人的每張跟人數有關的卡片（--stress 一起跑）。"""
    return crowd_cases(EIGHT, "8")


def twelve_cases() -> dict:
    """12 人（群組人數上限）的每張跟人數有關的卡片（--stress 一起跑）。"""
    return crowd_cases(TWELVE, "12")


def joint_cases() -> dict:
    """一起結算（joint-settlement §5.3、§5.4）：12 人、單位名稱最長的結算卡與明細（精簡、完整清單、4 人矩陣）、個人收付、
    登記還款卡、選人卡、邀請卡、生效卡。"""
    from app import joint, summary
    from app.commands import joint_settle as js
    big = [exp(1, 99999999, 1, list(TWELVE)), exp(2, 12345677, 2, list(TWELVE)[:-1]), exp(3, 88888888, 12, [2, 5])]
    pairs = [Unit((1, 11, 12)), Unit((3, 9), (7, 8, 10))]          # 三個長名字；超過 3 人「等 5 人」
    units = {m: u for u in pairs for m in u.ids}
    derivs, pending = derive(big, units=units)
    who, names4 = joint.with_units(TWELVE, units, TWELVE), {1: TWELVE[12], 2: TWELVE[11], 3: "小王", 4: "阿傑"}
    two = {m: Unit((1, 2)) for m in (1, 2)}
    d4, p4 = derive([exp(1, 99999999, 3, [1, 2, 3, 4]), exp(2, 12345678, 4, [1, 2])], units=two)
    who4 = joint.with_units(names4, two, names4)
    scope = summary.Scope(None, None, "全部")
    repaid = {"seq_no": 9999, "description": "還款", "merchant": None, "currency": "MYR", "amount_minor": 99999999,
              "payer": TWELVE[12], "shares": [("帥哥馬克", 99999999)], "needs_review": False, "notes": [],
              "repayment": True, "status": ("💸 已登記還款", flex.BLUE), "left": "還有 11 筆沒還",
              "between": (who[1], "帥哥馬克")}
    everyone = list(TWELVE.values())
    return {
        "settle_joint": flex.settle_message(derivs, pending, TWELVE, who=who, ledger_url=LEDGER_URL, group_size=12,
                                            report_url=REPORT_URL, repay_url=REPAY_URL, remit_hint=True),
        "settle_joint_full": flex.settle_message(derivs, pending, TWELVE, who=who, repay_url=REPAY_URL,
                                                 remit_hint=True),
        "settle_joint_detail": flex.detail_message(derivs, pending, TWELVE, {}, who=who, ledger_url=LEDGER_URL,
                                                   group_size=12),
        "settle_joint_detail_full": flex.detail_message(derivs, pending, TWELVE, {}, who=who),
        "settle_joint_matrix": flex.detail_message(d4, p4, names4, {}, who=who4),
        "personal_joint": summary.personal_message(
            summary.personal([], big, 1, True, scope, None, units=units), TWELVE),
        "entry_repay_joint": flex.entry_message([repaid], "還款"),
        "joint_open": js.view_card(*js.open_view(list(TWELVE.items())[2:11], [TWELVE[1], TWELVE[2], TWELVE[12]],
                                                 [js.off_button(TWELVE[12], 12)], True)),
        "joint_ask": js.view_card(*js.ask_view(TWELVE[12], TWELVE[11], everyone, "&a=12&b=11&ra=999&rb=999"),
                                  primary=1, per_row=2),
        "joint_joined": js.view_card(*js.joined_view(everyone), "green", per_row=2),
    }


def table_derivs():
    signed8 = [exp(i, 99999900 + i, i, [i + 4]) for i in range(1, 5)]          # 淨額 ±999,999.0x
    return derive(signed8, units={})[0]


def table_cases() -> dict:
    """每人一列的 應負擔｜實付｜淨額 表最壞情況：①一般上限（6 字中文名、±12,345.00）原尺寸要放得下；
    ②8 人長名字＋帶正負號的 6 位數淨額（可以縮字，不可以被切掉）。"""
    six = {1: "帥哥馬克大大", 2: "阿明阿明阿明", 3: "小王小王小王", 4: "林志玲志玲玲"}
    typical = [exp(1, 4938000, 1, [1, 2, 3, 4]), exp(2, 1234500, 2, [3])]          # 淨額 +37,035.00／−12,345.00…
    d1, p1 = derive(typical, units={})
    signed8 = [exp(i, 99999900 + i, i, [i + 4]) for i in range(1, 5)]          # 淨額 ±999,999.0x
    d2, p2 = derive(signed8, units={})
    return {
        "settle_typical_5digit": flex.settle_message(d1, p1, six),
        "settle_8_signed_6digit": flex.settle_message(d2, p2, EIGHT),
        "settle_detail_8_signed_6digit": flex.detail_message(d2, p2, EIGHT, {i: "超級豪華海鮮大餐" for i in range(1, 9)}),
    }


SETUP_VIEW = {"country": "🇲🇾 馬來西亞", "currency": "MYR", "tz": "Asia/Kuala_Lumpur", "start": "2027-01-09",
              "end": "2027-01-16", "retention": "2027-02-06", "members": 4, "max_split": 4, "mentions": True,
              "settle_currency": "TWD", "co_admins": ["阿明"]}


SETUP_URL = "https://liff.line.me/2001234567-AbCdEfGh/setup?t=" + "Q2dyb3VwLWlkfDE3OTk5OTk5OTl8" * 4   # 設定網頁
# 有設定網頁（2026-12-16；只有兩張摘要卡在 --stress 裡，其餘 test_liff_setup 驗）：啟用後那張／中途接回／第一次設定完（給大家看）／
# 「@我 設定」摘要（管理員本人／共同管理員）／改完的摘要／送出錯誤
SETUP_WEB_KINDS = ["enable_web", "resume_web", "setup_done_web", "summary_web", "summary_web_coadmin", "updated_web",
                   "setup_error"]


def _setup_web_preview(kind: str, big: bool, view: dict):
    from app import commands, setup
    start = {"type": "uri", "label": setup.WEB_START_LABEL, "uri": SETUP_URL}
    edit = {"type": "uri", "label": setup.WEB_EDIT_LABEL, "uri": SETUP_URL}
    if kind in ("enable_web", "resume_web"):
        return setup.view_card(setup.web_start_view(start, *(["⏳ 設定還沒做完"] if kind == "resume_web" else [])))
    if kind == "setup_done_web":
        names = list(BIG8.values())[:7] if big else ["Remus"]
        title, lines, pairs, note = commands.join_view(names, 8 if big else 4, False, False, web=True)
        head = ["國家：🇲🇾 馬來西亞（幣別 MYR）", f"旅程：{'還沒確定' if big else '2027-01-09 ～ 2027-01-16'}",
                f"人數：{8 if big else 4} 人", f"結算幣別：{'新加坡幣合併（SGD）' if big else '台幣合併（TWD）'}",
                "・要改設定：管理員 @我 設定"]
        web = {"type": "uri", "label": commands.JOIN_LABEL, "uri": JOIN_URL}
        acts = [web if data == "cmd=join" else flex.postback_action(label, data, f"（{label}）") for label, data in pairs]
        return flex.action_card("⚙️ 設定好了！大家來加入記帳", head + lines, acts, note, accent=flex.GREEN, primary=1)
    if kind in ("summary_web", "summary_web_coadmin", "updated_web"):
        owner = kind != "summary_web_coadmin"
        title, lines, actions, opts = setup.summary_view(view, True, owner, None, edit, summary_tail(owner))
        if kind == "updated_web":
            lines = ["✅ 國家：🇹🇼 台灣（幣別 TWD）\n✅ 旅程：2027-01-09 ～ 2027-01-16（保存到 2027-02-06）\n"
                     "✅ 人數：12 人（每筆最多 12 人分）；名單需重新確認", *lines]
        return setup.view_card((title, lines, actions, opts))
    text = (f"⚠ {'2027-04-30' if big else '2027-01-01'} 不行：旅程最長 90 天，回程日最早 14 天前"
            f"\n按下面〔{setup.WEB_START_LABEL}〕重新設定")
    return flex.text_card(text, [{"type": "button", "style": "primary", "height": "sm", "flex": 1, "action": start}],
                          flex.RED)


def setup_preview(kind: str, big: bool = False):
    from datetime import date
    from app import setup
    today = date(2026, 12, 8)
    view = dict(SETUP_VIEW)
    if big:
        view.update(members=12, max_split=12, co_admins=list(TWELVE.values())[1:], start=None, end=None)
    if kind in SETUP_WEB_KINDS:
        return _setup_web_preview(kind, big, view)
    members = [(i, n, i % 2 == 0) for i, n in (TWELVE if big else NAMES).items() if not big or i != 1]   # 擁有者不列
    views = {
        "enable": setup.enable_view(),
        "leave": setup.leave_view(),
        "country": setup.country_view(True, "MY", big),         # 精靈模式（多一行「共 3 步」）
        # 〔🌏 更多國家〕：第 1 頁（12 國＋翻頁）；big＝最後一頁（翻回常用國家）
        "country_more": setup.country_view(True, "CA-W" if big else None, big, setup._country_pages() if big else 1),
        # 〔💱 結算幣別〕：big＝目前是其他幣別（多一顆）＋預設幣別不是台幣
        "settle": setup.settle_view("SGD" if big else "TWD", "IDR" if big else "MYR"),
        "settle_other": setup.settle_other_view(),
        "dates": setup.start_view(True, today, None),
        "end": setup.end_view(True, date(2027, 1, 9), today, None),
        "members": setup.members_view(True, 12 if big else 4, 3),
        "summary": setup.summary_view(view, True, True, setup.WIZARD_DONE if big else None, None, summary_tail(True)),
        "summary_coadmin": setup.summary_view(view, True, False, None, None, summary_tail(False)),
        "summary_readonly": setup.summary_view(view, False, False),
        "coadmin": setup.coadmin_view(members),
        "disable": setup.disable_view(),
    }
    title, lines, actions, opts = views[kind]
    if big:
        lines = ["✅ 人數：12 人（每筆最多 12 人分）；名單需重新確認", *lines]
    return setup.view_card((title, lines, actions, opts))


REAL = {1: "帥哥馬克", 2: "Remy Hsiung", 3: "阿明同學", 4: "小王子"}     # 一般上限：11 個英文字／4 字中文
REAL_DESC = {1: "河岸晚餐", 2: "雲頂高原來回計程車", 3: "宵夜", 4: "雙子星塔門票", 5: "還款", 6: "飯店兩晚"}


def check_cases() -> dict:
    """「卡片檢查」用的真實情況：4 人、名字中長、金額最多 5 位數（−12,345.67）。8 人與極端值只在 pytest 跑。"""
    from app import format as fmt
    exps = [exp(1, 4938000, 1, [1, 2, 3, 4]), exp(2, 1234567, 2, [2, 3]), exp(3, 88800, 3, [1, 2, 3, 4]),
            exp(4, 4560000, 4, [1, 2, 3, 4]), Exp(5, "MYR", 500000, 3, ((1, 500000),), False, "repayment"),
            exp(6, 9876543, 2, [1, 2, 3, 4])]
    derivs, pending = derive(exps, units={})
    rows = []
    for i in range(1, 15):
        payer = REAL[1 + i % 4]
        rows.append({"seq_no": i, "kind": "repayment" if i % 9 == 0 else "expense",
                     "description": REAL_DESC[1 + i % 6], "merchant": "Nasi Kandar" if i % 3 == 0 else None,
                     "currency": "TWD" if i % 5 == 0 else "MYR", "amount_minor": i * 791939 % 9000000 + 10000,
                     "payer": payer, "shares": [(REAL[2], 10000)], "needs_review": int(i % 8 == 0),
                     "occurred_on": f"2027-01-{9 + i // 6:02d}"})
    normal = card(12, 4938000, 1, [1, 2, 3, 4], "河岸晚餐", "Nasi Kandar", names=REAL)
    review = card(13, 1234567, 2, [1, 2, 3], None, "Village Park", True, ["⚠ 需要確認：讀到小計 12,000.00、總額 12,345.67"],
                  names=REAL)
    uneven = dict(card(14, 9876543, 3, [1, 2, 3, 4], "飯店兩晚", names=REAL),
                  shares=[(REAL[1], 4000000), (REAL[2], 3000000), (REAL[3], 2000000), (REAL[4], 876543)])
    members = [{"name": n, "aliases": a, "active": i != 3}
               for i, (n, a) in enumerate(zip(REAL.values(), [["馬克"], ["Remus", "RH"], ["阿明"], []], strict=True))]
    cases = {
        "settle": flex.settle_message(derivs, pending, REAL),
        "settle_detail": flex.detail_message(derivs, pending, REAL, REAL_DESC),
        "settle_check": flex.message([flex.summary_bubble(d, REAL, None, pending, check=True) for d in derivs], "結算"),
        "details": flex.details_message(rows, "全部明細", 1, fmt.detail_totals(rows),
                                        "目前餘額：帥哥馬克 +37,035.00、Remy Hsiung −12,345.67…", None, 1),
        "entry": flex.entry_message([normal, review, uneven], "記帳"),
        "entry_custom": flex.entry_message([custom_card(15, 1234567, 1, [1, 2, 3, 4], {"portions": [
                                                            {"amount": 1000000, "members": [2]},
                                                            {"amount": 34567, "members": [3]}], "rest": [1, 4]},
                                                        "雲頂高原來回計程車", names=REAL),
                                            custom_card(16, 4938000, 2, [1, 2, 3, 4], {"portions": [
                                                            {"amount": 1234567, "members": [3, 4]}],
                                                            "rest": [1, 2, 3, 4]}, "河岸晚餐", names=REAL)],
                                           "記帳"),
        "entry_items": flex.entry_message([items_card()], "已修改"),
        "choice_split_ask": split_ask_preview(),
        "choice_web_ask": web_ask_preview(),
        "delete_confirm": flex.delete_confirm_message(12, f"河岸晚餐 {format_money('MYR', 4938000)} 帥哥馬克 付"),
        "members": flex.members_message("👥 成員（全部分 3 人／設定 4 人，名單已確認）", members, ["未登記：Jenny"], "成員"),
        "spending": summary_preview("spending", names=REAL, realistic=True),
        "personal": summary_preview("personal", names=REAL, realistic=True),
        "pending": summary_preview("pending", names=REAL, realistic=True),
        **{f"choice_{k}": choice_preview(k) for k in ("list", "multi", "member", "maybe_name", "options",
                                                       "foreign_receipt", "quote_edit")},
        "choice_repay_confirm": repay_preview("Remy Hsiung 給了阿明同學 12345", 2, 3, 1234500, names=REAL),
        "choice_repay_options": repay_preview("Remy Hsiung 幫阿明同學付了 12345", 2, 3, 1234500, True, names=REAL),
        "learned": flex.learned_message(learned_items(3), "🧠 學到的說法"),
        "fx_image": flex.text_card(CARDS["fx_image"][0], [flex.fx_set_button(CARDS["fx_image"][1])]),
        "fx_pending": fx_pending_sample(1500000, 178000, "Max Money"),
        "fx_list": flex.text_card(CARDS["fx_list"][0]),
        "help": flex.help_message("MYR", 10),
        "help_web": flex.help_card_message("MYR", HELP_URL),
        "menu": flex.menu_message(None),
        "remit": flex.remit_message(REPAY_URL + "&mine=1"),
        "intro": flex.intro_message("MYR", register_hint=True),
        **{f"setup_{k}": setup_preview(k) for k in SETUP_KINDS},
        **{f"purge_{k}": purge_preview(k) for k in PURGE_KINDS},
        **{f"liff_{k}": liff_preview(k) for k in ("open", "split", "error")},
        **{f"ledger_{k}": ledger_preview(k) for k in ("open", "settle", "help")},
        "admin_open": flex.admin_open_message(ADMIN_URL),
    }
    return cases


def stress_cases() -> dict:
    """極端值：6 位數金額、長名字、長描述、100%。{名稱: 訊息（None＝超過限制）}"""
    from app import choices
    from app import format as fmt
    big = {1: "帥哥馬克", 2: "Christopher", 3: "阿明", 4: "小王"}
    fx_stress = fx_sample(99999999, 11800000, "Restoran Money Changer Jalan Ampang Sdn Bhd", 12)
    exps = [exp(1, 99999999, 1, [1, 2, 3, 4]), exp(2, 12345678, 2, [2, 3]), exp(3, 88888888, 3, [1, 2, 3, 4]),
            Exp(4, "MYR", 55555555, 4, ((2, 55555555),), False, "repayment")]
    derivs, pending = derive(exps, units={})
    long_desc = {1: "超級豪華海鮮大餐含龍蝦帝王蟹", 2: "雲頂高原來回計程車", 3: "宵夜", 4: "還款"}
    rows = []
    for i in range(1, 13):
        rows.append({"seq_no": 990 + i, "kind": "repayment" if i == 6 else "expense",
                     "description": "超級豪華海鮮大餐含龍蝦帝王蟹與香檳塔還有甜點" if i % 2 else "宵夜",
                     "merchant": "Restoran Nasi Kandar Pelita Jalan Ampang" if i % 3 == 0 else None,
                     "currency": "TWD" if i % 2 else "MYR", "amount_minor": 99999999, "payer": "Christopher",
                     "shares": [("帥哥馬克", 99999999)], "needs_review": int(i % 4 == 0),
                     "occurred_on": f"2027-01-{9 + i // 4:02d}"})
    from .commands.settle_fx import no_usd_text
    entry = {"seq_no": 9999, "description": "超級豪華海鮮大餐含龍蝦帝王蟹與香檳塔", "merchant":
             "Restoran Nasi Kandar Pelita Jalan Ampang", "currency": "MYR", "amount_minor": 99999999,
             "payer": "Christopher", "shares": [("帥哥馬克", 33333333), ("Christopher", 33333333),
                                                ("阿明", 33333333)], "needs_review": True,
             "notes": ["原因：驗算不符，讀到：小計 999999.99、服務費 99999.99、稅 59999.99、總額 999999.99",
                       "日期用今天（收據上沒讀到日期）",
                       "⚠ " + no_usd_text("TRY", "TWD")],
             "dup": "⚠ 跟 #9998（超級豪華海鮮大餐…，Christopher Alexander 付）、#9997（Restoran…，"
                    "帥哥馬克 付）同一天同金額，是不是記了兩次？"}
    lines = [{"date": f"2027-01-{9 + i % 9:02d}", "merchant": "Restoran Nasi Kandar Pelita Jalan Ampang",
              "amount_minor": 99999999} for i in range(20)]
    total = sum(x["amount_minor"] for x in lines)
    merge = f"合併成一筆 {format_money('TWD', total)}"
    merge = merge if len(merge) <= 20 else f"合併 {format_money('TWD', total)}"
    members = members_preview(big=True)
    cases = {
        "settle": flex.settle_message(derivs, pending, big),
        "settle_detail": flex.detail_message(derivs, pending, big, long_desc),
        "settle_fx": flex.settle_message(derivs, pending, big, ledger_url=LEDGER_URL, report_url=REPORT_URL,
                                         fx_buttons=FX_FIX_SAMPLE, repay_url=REPAY_URL, remit_hint=True),
        "settle_detail_fx": flex.detail_message(derivs, pending, big, long_desc, ledger_url=LEDGER_URL,
                                                report_url=REPORT_URL, fx_buttons=FX_FIX_SAMPLE),
        "settle_detail_wide": wide_matrix(),
        "details": flex.details_message(rows, "2027-01-09 明細", 3, fmt.detail_totals(rows),
                                        "目前餘額：帥哥馬克 +999999.99、Christopher -999999.99",
                                        "cmd=details&arg=2027-01-09&page=4", 12),
        "entry": flex.entry_message([dict(entry, edit_url=LIFF_URL + "&e=9999")], f"記帳：#9999 {format_money('MYR', 99999999)}（待確認）"),
        "entry_no_liff": flex.entry_message([entry], f"記帳：#9999 {format_money('MYR', 99999999)}（待確認）"),
        "entry_repay": flex.entry_message([dict(entry, needs_review=False, notes=[], repayment=True,
                                                status=("💸 已登記還款", flex.BLUE),
                                                shares=[("帥哥馬克", 99999999)])], "還款"),
        "delete_confirm": flex.delete_confirm_message(9999, f"超級豪華海鮮大餐含龍蝦帝王蟹 {format_money('MYR', 99999999)} Christopher 付"),
        "choice_list": flex.choice_message(
            "🧾 這張圖有 20 筆消費", choices.list_card_lines({"lines": lines}, "TWD") + ["付款人：Christopher",
                                                                                     "分攤：全部 12 人"],
            "要合併成一筆，還是分開記？", [("merge", merge), ("split", "分開記 20 筆"), ("cancel", "取消")], "Tok3n_stress"),
        "choice_member": flex.choice_message("👤 找不到成員「Christophe」", ["你剛剛說：晚餐 120 Christophe付 全部分"],
                                             "你是指誰？", [("m1", "Christopher Alexander"), ("m2", "Christina"),
                                                         ("m3", "Chris"), ("m4", "Christoph"), ("cancel", "取消")],
                                             "Tok3n_stress"),
        "choice_maybe_name": maybe_name_preview(big=True),
        "choice_foreign": foreign_preview("MXN", "超級豪華海鮮大餐含龍蝦帝王蟹與香檳塔", [99999999],
                                          "Christopher", "帥哥馬克、Christopher、阿明"),
        "choice_foreign_receipt": foreign_preview("OTHER", "Restoran Nasi Kandar Pelita Jalan Ampang", [99999999]),
        "choice_foreign_multi": foreign_preview("MXN", "超級豪華海鮮大餐含龍蝦帝王蟹", [99999999] * 12),
        "choice_quote_edit": flex.choice_message(
            "✏️ 要這樣改 #9999 嗎？", ["指令：改 #9999 金額 999999.99", "指令：改 #9999 付款人 Christopher",
                                      "指令：改 #9999 分 帥哥馬克 Christopher 阿明 小王 阿傑"], "按「✅ 全部執行」才會生效",
            [("run", "✅ 全部執行"), ("cancel", "取消")], "Tok3n_stress",
            "也可以直接打：@我 改 #9999 金額 999999.99／@我 改 #9999 付款人 Christopher"),
        "members": members,
        "members_long": flex.members_message("👥 成員（全部分 12 人／設定 12 人，名單已確認）", [
            {"name": "Christopher Alexander"[: 10 + i % 10], "aliases": [f"別名{j}號" for j in range(5)],
             "active": i % 5 != 0} for i in range(1, 13)], ["未登記：" + "、".join(["Christopher Alexander"] * 6)],
            "👥 成員"),
        "fx_image": flex.text_card(fx_stress[0], [flex.fx_set_button(fx_stress[1])]),
        "fx_pending": fx_pending_sample(
            99999999, 11800000, "Restoran Money Changer Jalan Ampang Sdn Bhd",
            "⚠ 收據印的匯率換算是 1 MYR = 8.47458 TWD，跟實付金額算出的差超過 2%（多半是手續費）；結算建議用實付算出的匯率"),
        "fx_list": flex.text_card(fx_list_sample(99999999, 11800000, "Restoran Money Changer", 12)),
        "help": flex.help_message("MYR", 10, "每句都要先 @我。" + "先登記暱稱，人到齊後管理員確認名單。" * 4),
        "choice_options": options_preview("那個我們上次在雲頂高原那間超級豪華海鮮餐廳吃的龍蝦帝王蟹到底大家各自要付多少錢啊" * 2,
                                          ["看我要付/收多少錢（個人）", "看大家總共花了多少", "看結算（誰給誰）",
                                           "看還有哪些帳沒確認"], again=True),
        "learned": flex.learned_message(learned_items(30, big=True), "🧠 學到的說法"),
        "choice_repay_confirm": repay_preview(LONG_SAID, 2, 1, 99999999, names=BIG8),
        "choice_repay_options": repay_preview(LONG_SAID, 2, 1, 99999999, ambiguous=True, names=BIG8),
        "choice_repay_payee": repay_preview(LONG_SAID, 2, None, 99999999, names=BIG8),
        "choice_repay_payer": repay_preview(LONG_SAID, None, 1, 99999999, names=BIG8),
        "spending": summary_preview("spending", big=True),
        "personal": summary_preview("personal", big=True),
        "pending": summary_preview("pending", big=True),
        "liff_open": liff_preview("open", LIFF_URL * 3),
        "liff_split": liff_preview("split", LIFF_URL * 3),
        "liff_error": liff_preview("error", LIFF_URL * 3,
                                   "日期 2027-01-09 太早或在未來（只能記 60 天內）" + "，請重新填表" * 10),
        "help_liff": flex.help_message("MYR", 10, form_url=LIFF_URL * 3),
        "ledger_open": ledger_preview("open", LEDGER_URL * 3),
        "help_ledger": flex.help_message("MYR", 10, form_url=LIFF_URL * 3, ledger_url=LEDGER_URL * 3),
        "help_web": flex.help_card_message("MYR", HELP_URL + "?" + "x" * 300, LIFF_URL * 3,
                                           "看不懂這則指令。" * 5),
        "menu": flex.menu_message(None),
        "menu_liff": flex.menu_message(LIFF_URL * 3),
        "remit": flex.remit_message(REPAY_URL * 3 + "&mine=1", flex.REMIT_PASTED),
        "intro": flex.intro_message("MYR", register_hint=True),
        "intro_liff": flex.intro_message("MYR", LIFF_URL * 3, bot_name="超級長的機器人名字二十個字以內的那種記帳小幫手",
                                         register_hint=True),
        **eight_cases(),
        **twelve_cases(),
        **joint_cases(),
        **table_cases(),
        "settle_check_fallback": flex.message([flex.summary_bubble(d, EIGHT, None, 3, check=True,
                                                                   extra_note=flex.WEB_NOTE) for d in table_derivs()],
                                              "結算"),
        "entry_multi": entry_preview("multi"),
        "entry_custom": flex.entry_message([dict(custom_card(
            9999, 99999999, 2, list(range(1, 9)), {"portions": [
                {"amount": 33333333, "members": [1]}, {"amount": 1, "members": [6]},
                {"amount": 12345678, "members": [8, 2, 3]}, {"amount": 9999999, "members": [2]}],
                "rest": [2, 3, 4, 5, 7, 8]}, "超級豪華海鮮大餐含龍蝦帝王蟹與香檳塔",
            names=BIG8, review=True, notes=["⚠ 驗算不符"]), edit_url=LIFF_URL + "&e=9999")],
            f"記帳：#9999 {format_money('MYR', 99999999)}"),
        "entry_items": flex.entry_message([items_card(), items_card(BIG8, big=True)], "已修改"),
        "choice_split_ask": split_ask_preview(big=True),
        "choice_web_ask": web_ask_preview(big=True),
        **{f"setup_{k}": setup_preview(k, big=True) for k in (*SETUP_KINDS, "summary_web", "summary_web_coadmin")},
        **{f"purge_{k}": purge_preview(k, big=True) for k in PURGE_KINDS},
        **{f"member_{k}": member_preview(k, big=True) for k in MEMBER_KINDS},
        "admin_open": flex.admin_open_message(ADMIN_URL + "?x=" + "A" * 200),
    }
    return cases


LONG_SAID = "Christopher Alexander 幫帥哥馬克付了那天在雲頂高原超級豪華海鮮餐廳的龍蝦帝王蟹 999999.99" * 2
BIG8 = {i: n for i, n in enumerate(["帥哥馬克", "Christopher Alexander", "阿明", "小王", "Christina Wong",
                                     "阿傑傑傑傑傑傑傑傑傑", "Maximilian", "超級長的暱稱二十個字以內的人"], 1)}


MEMBER_KINDS = ["welcome", "welcome_many", "welcome_fail", "add", "add_button", "register", "roster_more",
                "roster_less", "gate", "join", "join_some", "join_shrink", "join_more", "join_ready", "join_wizard",
                "start", "start_liff", "family_ask", "family_done", "member_card", "unowned", "members_family"]
MEMBER_WEB_KINDS = ["join_web", "welcome_web", "add_web", "join_error"]   # 有加入網頁（不在 --stress 裡；test_liff_join 驗）


def member_preview(kind: str, big: bool = False):
    """新朋友入群（2026-12-10）：歡迎卡（一人／多人／取不到名字）、加人步驟卡、登記後／名單確認／全部分被擋的名單按鈕。"""
    from app import commands
    from app.config import Settings
    from app.context import Reply
    from app.entries import ROSTER_NOT_READY
    name = "Christopher Alexander" if big else "Amy"
    web = {"type": "uri", "label": commands.JOIN_LABEL, "uri": JOIN_URL}     # 有 LIFF：加入按鈕開網頁（2026-12-16）
    if kind == "join_web":
        title, lines, pairs, note = commands.join_view(["Remus", "阿明"], 4, False, False, web=True)
        acts = [web if data == "cmd=join" else flex.postback_action(label, data, f"（{label}）") for label, data in pairs]
        return flex.action_card(title, ["✅ 阿明 加入了！（別名：M、明明）", *lines], acts, note, accent=flex.GREEN, primary=1)
    if kind == "welcome_web":
        people = [{"uid": f"U{i}", "name": n, "state": "ok", "reason": None}
                  for i, n in enumerate(list(BIG8.values()) if big else ["Amy Chen", "小美"])]
        title, lines, acts, note = commands.welcome_view(flex.BOT_NAME, people, web)
        return flex.action_card(title, lines, acts, note, accent=flex.GREEN, primary=len(acts))
    if kind == "add_web":
        return flex.action_card(*commands.add_guide_view(4, 4, False, web), primary=1)
    if kind == "join_error":
        text = f"別名「M」已經是 {name} 的名字或別名，請換一個\n按下面〔{commands.JOIN_LABEL}〕重新填"
        return flex.text_card(text, [{"type": "button", "style": "primary", "height": "sm", "flex": 1, "action": web}],
                              flex.RED)
    if kind.startswith("join"):        # 加入卡（2026-12-16）：剛設定完／有人加入了／不等了／多於設定／已確認／精靈沒做完
        names = list(BIG8.values()) if big else ["Remus", "阿明", "小王", "阿傑", "Amy"]
        count, expected, ready, shrink = {"join": (0, 4, False, True), "join_some": (2, 4, False, False),
                                          "join_shrink": (3, 4, False, True), "join_more": (5, 4, False, True),
                                          "join_ready": (4, 4, True, True), "join_wizard": (1, None, False, True)}[kind]
        if big:
            count, expected = {"join": (0, 8), "join_more": (8, 7), "join_ready": (8, 8)}.get(
                kind, (min(count + 4, 7), None if expected is None else 8))
        title, lines, pairs, note = commands.join_view(names[:count], expected, ready, shrink)
        prefix = {"join_some": f"✅ {names[1]} 加入了！", "join": "⏳ 還差一步：大家加入記帳，人到齊就能開始"}.get(kind)
        acts = [flex.postback_action(label, data, f"（{label}）") for label, data in pairs]
        return flex.action_card(title, ([prefix] if prefix else []) + lines, acts, note, accent=flex.GREEN, primary=1)
    if kind == "family_ask":           # 幫家人或朋友加入的新增卡（virtual-members §5.3 入口一）
        from app.commands import family
        names = ["超級長的名字二十個字以內的人一二三四", "Christopher", "奶奶", "小宇"] if big else ["奶奶"]
        title, read, question, note = family.ask_view(names)
        return flex.choice_message(title, read, question, family.ASK_OPTIONS, "Tok3n_preview", note=note)
    if kind == "family_done":          # 加入後的回覆：〔帶回別名〕〔👪 再加一個人〕
        from app.commands import family
        lines = ["✅ 奶奶已加入，由你負責（幫奶奶處理帳款，不代表替奶奶付錢）",
                 "現在只有阿明一個人算進全部分。奶奶仍然可以付錢、分指定的帳。"]
        acts = [flex.postback_action(family.ONE_MORE_LABEL, family.FAMILY_DATA, f"（{family.ONE_MORE_LABEL}）"),
                flex.postback_action("就是上次那位，帶回別名：阿嬤、玉…", f"cmd={family.RECLAIM_CMD}&m=12&o=3",
                                     "（就是上次那位，帶回別名）")]
        return flex.action_card(lines[0], lines[1:], acts, accent=flex.GREEN)
    if kind == "member_card":          # 成員卡（virtual-members §5.10 第一期；VM-05）
        from app.commands import member_card as mc
        name = "超級長的名字二十個字以內的人一二三四" if big else "奶奶"
        who = "Christopher Alexander" if big else "阿明"
        lines = ["12 筆帳，應收 MYR 99,999,999.99、應付 TWD 9,999,999" if big else "3 筆帳，應收 MYR 1,600.00",
                 f"全部分：算{name}", "別名：" + "、".join([f"{name[:6]}{j}" for j in "ABCDE"] if big else ["阿嬤"])]
        pairs = [("改名字／別名", f"cmd={mc.RENAME}&m=12"),
                 (mc._fit(f"全部分不算{name}（之後改由 11 人分）", "之後改由 11 人分"), f"cmd={mc.DEFAULT}&m=12&v=0"),
                 (mc._fit(f"不再負責{name}", "不再負責"), f"cmd={mc.DROP}&m=12"), ("這個人建錯了", f"cmd={mc.VOID}&m=12")]
        acts = [flex.postback_action(label, data, f"（{label}）") for label, data in pairs]
        return flex.action_card(f"{name}（{who}負責）", lines, acts)
    if kind == "unowned":              # 「沒有人負責」小卡（§5.7；第一期只有〔我來負責〕）
        from app.commands import member_card as mc
        names = list(BIG8.values())[:6] if big else ["奶奶"]
        them = names[0] if len(names) == 1 else "他們"
        acts = [flex.postback_action(label := mc._fit(f"我來負責{n}的帳", f"我來負責{n}"), f"cmd={mc.TAKE}&m={i}",
                                     f"（{label}）") for i, n in enumerate(names, 1)]
        return flex.action_card(f"{'、'.join(names)}目前沒有人負責。",
                                [f"按下面的按鈕就由你負責（幫{them}處理帳款，不代表替{them}付錢）"], acts)
    if kind == "members_family":       # 名單卡：負責人標示、每一列可以點、只在指定時才算的另一段（VM-05）
        from app.commands import members as mm
        k = 12 if big else 3
        people = [{"name": (f"{n}（Christopher Alexander負責）" if i % 3 == 0 else n) if big
                   else ("奶奶（阿明負責）" if i == 3 else n), "aliases": [f"{n[:6]}{j}" for j in "ABCDE"] if big else [],
                   "active": i % 5 != 4, "data": f"cmd=vm_card&m={i}"}
                  for i, n in enumerate((list(BIG8.values()) * 2)[:k] if big else ["Remus", "阿明", "奶奶"], 1)]
        named = [{"name": "小宇（沒有人負責）", "aliases": [], "active": True, "data": "cmd=vm_card&m=20"}]
        return flex.members_message(f"👥 成員（全部分 {k} 人／設定 {k} 人，名單已確認）", people, [mm.CARD_HINT_FLEX], "成員",
                                    [flex.postback_action(mm.FAMILY_LABEL, mm.FAMILY_DATA, "（幫家人或朋友加入）")],
                                    named=named, named_title=mm.NAMED_ONLY)
    if kind.startswith("start"):       # 開始使用卡（名單確認完成的那一刻）
        return flex.start_message("MYR", LIFF_URL if kind == "start_liff" or big else None)

    def person(uid, n, state="ok", reason=None):
        return {"uid": uid, "name": n, "state": state, "reason": reason}
    if kind.startswith("welcome"):
        people = {"welcome": [person("Unew", name)],
                  "welcome_many": [person(f"U{i}", n) for i, n in enumerate(
                      list(BIG8.values()) if big else ["Amy", "Bob", "小美"])],
                  "welcome_fail": [person("Ua", None, "unknown"), person("Ub", "Amy Chen", "bad", "暱稱不可含空白、數字或 # @ , 、 : ; | 等符號"),
                                   person("Uc", "阿明", "taken")]}[kind]
        title, lines, acts, note = commands.welcome_view(flex.BOT_NAME, people)
        return flex.action_card(title, lines, acts, note, accent=flex.GREEN, primary=len(acts))
    if kind.startswith("add"):
        return flex.action_card(*commands.add_guide_view(5 if kind == "add_button" else 4, 4, kind == "add"),
                                primary=1)
    from pathlib import Path
    s = Settings(line_channel_secret="x", line_channel_access_token="x", allowed_group_ids=frozenset(),
                 data_dir=Path("."), settle_flex=True)
    if kind == "register":
        reply = Reply([f"✅ 已登記：{name}（目前 5／4 人）\n人數設定是 4 人；管理員按下面的按鈕改成 5 人並確認名單"])
        return commands.with_action(s, reply, commands.roster_action(5, 4), "green").messages[0]
    if kind in ("roster_more", "roster_less"):
        return commands.members._count_mismatch(s, 5 if kind == "roster_more" else 3, 4).messages[0]
    reply = Reply([ROSTER_NOT_READY + "\n管理員按下面的按鈕確認名單後，再重記這筆"])
    return commands.with_action(s, reply, commands.roster_action(4, 4), "orange").messages[0]


PURGE_KINDS = ["notice", "notice_disabled", "now", "end", "end_no_report", "stop", "stop_no_extend"]


def purge_sample_conf(big: bool = False, enabled: bool = True, report: bool = True, on: bool = True):
    """到期刪除樣張用的（套過群組設定的 Settings, GroupConf）。report：有沒有網頁帳本（報告連結）。"""
    from datetime import date
    from app import group_conf
    from pathlib import Path
    from app.config import Settings
    s = Settings(line_channel_secret="x", line_channel_access_token="x", allowed_group_ids=frozenset(),
                 data_dir=Path("."), settle_flex=True, liff_id="2001234567-AbCdEfGh",
                 liff_ledger_id="2001234567-LeDgErXx" if report else "", line_login_channel_id="2001234567",
                 group_deletion="on" if on else "off",
                 backup_purge_days=90 if big else 14)
    conf = group_conf.GroupConf(
        "C" + "0" * 32, True, enabled, "MY", "MYR", "Asia/Kuala_Lumpur", None, None, 12 if big else 4,
        date(2027, 1, 30), True, frozenset(), "done", "2026-12-01T00:00:00.000Z", trip_ref="a1b2c3")
    return group_conf.apply(s, conf), conf


def summary_tail(owner: bool) -> list[dict]:
    """設定摘要卡最後幾顆（同 setup.summary）：管理員本人／共同管理員。"""
    from app import purge
    return purge.purge_buttons(*purge_sample_conf(), True, owner)


def purge_preview(kind: str, big: bool = False):
    """到期刪除（settlement-report §5.3、§5.4、§5.7；settings-cleanup §4、§5）：預告卡（啟用中＋沒填回程日／停用中）、
    現在就刪、結束這趟的確認卡（有／沒有報告連結）、〔停用或刪除〕卡（可以延後／不能延後）。
    big＝未結清、家人朋友、鏡像備份天數、兩位數的月日。"""
    from datetime import UTC, date, datetime
    from app import purge, setup
    gs, conf = purge_sample_conf(big, kind != "notice_disabled", kind != "end_no_report", kind != "stop_no_extend")
    if kind in ("notice", "notice_disabled"):
        view = purge.notice_view(gs, conf, date(2027, 12, 31) if big else date(2027, 1, 30))
    elif kind == "now":
        view = purge.now_view(gs, conf, 1_800_000_000)
    elif kind.startswith("stop"):
        view = purge.stop_view(gs, conf, datetime(2027, 12, 10, tzinfo=UTC) if big else datetime(2027, 1, 16, tzinfo=UTC))
    else:
        view = purge.end_card(gs, conf, 1_800_000_000, 9999 if big else 42, 999 if big else 17, big, family=big)
    return setup.view_card(view)


SETUP_KINDS = ["enable", "leave", "country", "country_more", "settle", "settle_other", "dates", "end", "members",
               "summary", "summary_coadmin", "summary_readonly", "coadmin", "disable"]


# ---- 「@我 卡片檢查」（管理員隱藏指令）：最壞情況卡片一次回覆，到手機上看有沒有被切字 ----

import copy as _copy  # noqa: E402

CHECK_MAX_BUBBLES = 60
CHECK_MAX_MESSAGES = 5          # 一次 reply 最多 5 則
CHECK_ALT = "卡片檢查（最壞情況樣本，不是真的帳）"


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def table_score(bubble: dict) -> int:
    """表格成分：水平列數＋靠右對齊的文字數（越多越容易切到最後一欄）。"""
    return sum(1 for n in _walk(bubble.get("body", {}))
               if n.get("layout") == "horizontal" or n.get("align") == "end")


def _tagged(bubble: dict, label: str) -> dict:
    b = _copy.deepcopy(bubble)
    tag = flex._t(f"🔎 {label}", "xxs", color=flex.GREY)
    if b.get("header"):
        b["header"]["contents"] = [tag, *b["header"]["contents"]]
    else:
        b["header"] = {"type": "box", "layout": "vertical", "contents": [tag]}
    return b


def _pack(bubbles: list[dict], sizes: list[int]) -> list[list[int]]:
    """依序裝進 carousel：每個最多 12 張、估計大小 ≤ 整則上限（留 1 KB 給 altText 與外框）。"""
    groups: list[list[int]] = []
    cur: list[int] = []
    total = 0
    for i, s in enumerate(sizes):
        if cur and (len(cur) >= flex.MAX_BUBBLES or total + s + 1 > flex.MAX_MESSAGE_BYTES - 1000):
            groups.append(cur)
            cur, total = [], 0
        cur.append(i)
        total += s + 1
    if cur:
        groups.append(cur)
    return groups


SAMPLE_DATA = "sample=1"      # 樣本卡按鈕的 postback：不是 cmd=… 格式 → worker 直接忽略（不會改設定、不會登記、不會記帳）


def inert(bubble: dict) -> dict:
    """樣本卡的按鈕改成按了沒反應：postback／datetimepicker 的 data 換成 SAMPLE_DATA、拿掉 displayText
    （不會在群組冒出一句「（按鈕字）」）；開網頁（uri）的按鈕留著（樣本網址都是假的）。原地修改並回傳。"""
    for n in _walk(bubble):
        a = n.get("action")
        if isinstance(a, dict) and a.get("type") in ("postback", "datetimepicker"):
            a["data"] = SAMPLE_DATA
            a.pop("displayText", None)
            a.pop("text", None)
        elif isinstance(a, dict) and a.get("type") == "message":
            n["action"] = {"type": "postback", "label": a.get("label", "")[:20], "data": SAMPLE_DATA}
    return bubble


def _bubbles(cases: dict) -> list[tuple[str, int, int, dict]]:
    """{名稱: 訊息} → [(名稱, 第幾張, 共幾張, 加了「🔎 標籤」且按鈕無效的 bubble)]（超過單張上限的略過）。"""
    out = []
    for name, msg in cases.items():
        if msg is None:
            continue
        c = msg["contents"]
        bs = c["contents"] if c["type"] == "carousel" else [c]
        for i, b in enumerate(bs):
            label = name if len(bs) == 1 else f"{name} {i + 1}/{len(bs)}"
            tb = inert(_tagged(b, label))
            if flex._size(tb) <= flex.MAX_BUBBLE_BYTES:
                out.append((name, i + 1, len(bs), tb))
    return out


def _groups(chosen: list[dict]) -> list[list[dict]]:
    """LINE 不准同一個 carousel 混不同 bubble size → 依 size 分組（照第一次出現的順序），組內順序不變再切。"""
    sizes = list(dict.fromkeys(b.get("size", "mega") for b in chosen))
    groups = []
    for size in sizes:
        same = [b for b in chosen if b.get("size", "mega") == size]
        groups += [[same[i] for i in g] for g in _pack(same, [flex._size(b) for b in same])]
    return groups


def pack_messages(bubbles: list[dict], priority: list[int], alt: str = CHECK_ALT,
                  max_messages: int | None = None) -> tuple[list[dict], list[int]]:
    """把 bubbles（原順序）裝成 ≤ max_messages 則 flex；裝不下就照 priority（重要的在前）從最後面開始丟。
    回傳 (訊息, 被丟掉的 bubble 索引)。"""
    max_messages = CHECK_MAX_MESSAGES if max_messages is None else max_messages
    keep = list(priority)
    while True:
        groups = _groups([bubbles[i] for i in sorted(keep)])
        if len(groups) <= max_messages or not keep:
            break
        keep = keep[:-1]
    dropped = sorted(set(range(len(bubbles))) - set(keep))
    out = []
    for gi, g in enumerate(groups, 1):
        msg = flex.message(g, f"{alt} {gi}/{len(groups)}")
        if msg is not None:
            out.append(msg)
    return out, dropped


def check_messages() -> list[dict]:
    """真實情況樣本（check_cases），每張 bubble 加上「🔎 卡片名稱」小標；超過 60 張或 5 則裝不下時，留表格成分最多的。"""
    items = _bubbles(check_cases())
    order = sorted(range(len(items)), key=lambda i: (-table_score(items[i][3]), i))[:CHECK_MAX_BUBBLES]
    return pack_messages([x[3] for x in items], order)[0]


# ---- 「@我 卡片檢查 12人」：12 人（群組人數上限）版本的每張卡 ----

CHECK12_ALT = "卡片檢查 12 人（樣本，不是真的帳）"
CHECK12_SETUP = ("members", "coadmin", "summary")     # 跟人數有關的設定卡（人數 12、共同管理員 11 人）


def check12_cases() -> dict:
    return {**twelve_cases(), **{f"setup_{k}_12": setup_preview(k, big=True) for k in CHECK12_SETUP}}


def check12_messages() -> tuple[list[dict], list[str]]:
    """12 人樣本全部（每張有「🔎 卡片名稱」）。5 則裝不下時先丟最大的重複變化（settle_detail_12_big 第 2 頁以後，
    從最後一頁丟起），還不夠才丟整種卡（從最後一種丟起）；有丟就留 1 則給文字說明。回傳 (flex 訊息, 被略過的標籤)。"""
    items = _bubbles(check12_cases())
    extra = [i for i, x in enumerate(items) if x[0] == "settle_detail_12_big" and x[1] > 1]
    order = [i for i in range(len(items)) if i not in extra] + extra
    bubbles = [x[3] for x in items]
    msgs, dropped = pack_messages(bubbles, order, CHECK12_ALT)
    if dropped:                                # 要放文字說明 → flex 只能 4 則
        msgs, dropped = pack_messages(bubbles, order, CHECK12_ALT, CHECK_MAX_MESSAGES - 1)
    labels = [f"{x[0]} {x[1]}/{x[2]}" if x[2] > 1 else x[0] for x in (items[i] for i in dropped)]
    return msgs, labels
