#!/usr/bin/env python3
"""馬來西亞行的模擬演練（TR-01）：用真模型在暫存群組（四人、預設馬幣、結算台幣）走一遍旅途會說的話，
每一步都拿資料庫裡的帳（金額、幣別、付款人、每人分攤、筆數）跟事先手算、寫死在這裡的答案比。

    .venv/bin/python scripts/rehearse_trip.py --env-file .env
    .venv/bin/python scripts/rehearse_trip.py --env-file .env --only settle --only edit --json /tmp/trip.json
    .venv/bin/python scripts/rehearse_trip.py --offline          # 不呼叫模型，只看腳本會不會壞；一律 exit 3

跟 regress_real.py 的差別：那支一句一個新群組，這支一段情境一個群組、照順序接著講（改帳、還款、結算都建立在前面的帳上）。
段與段互不相干，--jobs 個同時跑。LINE 是假的、匯率牌價一律回 503，不碰正式帳本；只有模型是真的。
模型設定同 regress_real.py，另外收據照片用 CLAUDE_MODEL（文字用 CLAUDE_TEXT_MODEL，跟正式機一樣分開）。

結果分類（分開數，不混在一起）：
    通過      這一步的帳跟答案完全一樣
    失敗      帳、卡片或回覆跟答案不同
    模型失敗  模型呼叫出錯，或根本沒叫到模型（走了規則備援）→ 就算帳剛好對也不算通過
    流程出錯  腳本或 bot 自己丟例外、事件沒有正常結束
    受影響    前面它依賴的那一步沒過，這一步沒有跑（或段末總帳沒有比）
    略過      沒有收據圖（公開版不附收據）
exit code：0 全過、1 有任何一步沒過、2 設定不全、3 離線。

零頭規則（SPEC §8.4）：先整除，剩下的 0.01 依序各加一份，付款人（有分攤的話）排第一，其餘照登記順序
Remus → 帥哥馬克 → 阿明 → 小王。換算台幣（SPEC §10.2）：每筆馬幣總額 × 匯率，再照原份額比例分。
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import regress_real as rr  # noqa: E402

RECEIPTS = ROOT / "tests" / "fixtures" / "receipts"
R, M, A, W = "Remus", "帥哥馬克", "阿明", "小王"        # 別名 R、M；阿明、小王一開始沒有別名
ROSTER = [R, M, A, W]
RATE = "7.5"                                            # 固定假匯率：1 MYR = 7.5 TWD（管理員打指令設定，不連外）
PASS, FAIL, MODEL, ERROR, AFFECTED, SKIP = "通過", "失敗", "模型失敗", "流程出錯", "受影響", "略過"
PRESS = {"multi": ("confirm",), "command": ("run",), "repay": ("ok", "repay")}    # 確認卡 → 要按的那顆


@dataclass(frozen=True)
class Entry:
    amount: str
    payer: str
    shares: dict                     # {名字: 金額}；還款＝{收錢的人: 金額}
    currency: str = "MYR"
    kind: str = "expense"
    review: bool | None = False      # 待確認（不進結算）；None＝答案不管這一項

    def key(self) -> tuple:
        return (self.kind, Decimal(self.amount), self.currency, self.payer,
                tuple(sorted((n, Decimal(v)) for n, v in self.shares.items())), self.review)

    def matches(self, got: Entry) -> bool:
        """self 是答案、got 是實際的帳。"""
        return self.key()[:-1] == got.key()[:-1] and self.review in (None, got.review)

    def text(self) -> str:
        what = "還款" if self.kind == "repayment" else "記帳"
        each = "、".join(f"{n} {v}" for n, v in self.shares.items())
        return f"{what} {self.currency} {self.amount} {self.payer}付｜{each}" + ("｜待確認" if self.review else "")


@dataclass(frozen=True)
class Step:
    id: str
    sender: str
    text: str
    why: str                         # 答案怎麼算的
    mentions: tuple = ()             # text 裡的 ⟦k⟧ 是誰
    at: bool = True                  # 有沒有 @機器人
    quote: str | None = None         # "card:<步驟>"＝長按那一步的記帳卡、"ask"＝長按最近的提問、"receipt:<檔>"＝引用收據照片
    model: bool | None = True        # True＝一定要叫到模型；False＝固定指令，不該叫；None＝都可以
    add: tuple = ()                  # 這一步之後多出來的帳（不多不少）
    change: dict | None = None       # {哪一步記的: 改成的樣子}
    delete: tuple = ()               # 哪幾步記的帳被刪掉
    card: str = "no"                 # must＝要先出確認卡（按之前不能動到帳）；maybe＝直接做或先出卡都可以；no＝不該有
    ask: str = "no"                  # must＝一定要反問、不能記；maybe＝反問或直接記都可以
    ask_kinds: tuple = ("clarify",)  # 什麼算反問（unclear＝只回「看不太懂」，沒有題目可以回答）
    every_option: dict | None = None     # 反問時每個選項都要是這些份額（{名字: 金額}）
    answer: str | None = None        # 反問後沒有剛好符合答案的按鈕 → 長按提問回這句
    kinds: tuple = ()                # 查帳／結算：regress_real.classify 的 kind（任一）
    settle: str | None = None        # 結算的幣別（TWD／original）；kind 是 settle 時才比
    says: tuple = ()                 # 回覆（含卡片全部文字）要有的內容，正規式，每一個都要對到
    transfers: dict | None = None    # 結算的轉帳建議 {幣別: {(付, 收): 金額}}，不多不少
    alias: tuple = ()                # (名字, 別名)：這一步之後要有
    needs: tuple = ()                # 依賴哪幾步；任何一步沒過 → 受影響


@dataclass(frozen=True)
class Segment:
    id: str
    title: str
    steps: tuple
    nets: dict                       # 段末每人淨額 {幣別: {名字: 淨額}}（正＝別人要給他；待確認的不算）


def even(amount: str, payer: str, each: str, who=ROSTER, **kw) -> Entry:
    """整除的平分（each 是手算的每人金額；除不盡的不用這個，逐人寫）。"""
    return Entry(amount, payer, {n: each for n in who}, **kw)


# ---------------------------------------------------------------- 題目（答案全部手算）

BASIC = Segment("basic", "一般記帳", (
    Step("airport", R, "機場接送 RM120 全部分", "120÷4＝30", add=(even("120", R, "30"),)),
    Step("chicken", M, "海南雞飯 46 馬幣 大家分", "46÷4＝11.50", add=(even("46", M, "11.50"),)),
    Step("tea", A, "拉茶 25.50 大家分", "沒寫幣別＝馬幣；25.50÷4＝6.37 餘 0.02 → 付款人阿明、Remus 各多 0.01",
         add=(Entry("25.50", A, {A: "6.38", R: "6.38", M: "6.37", W: "6.37"}),)),
    Step("taxi", R, "計程車 RM33 是 ⟦0⟧ 付的 全部分", "33÷4＝8.25", mentions=(W,), add=(even("33", W, "8.25"),)),
    Step("souvenir", R, "伴手禮 台幣 1000 我先刷卡 大家分", "寫了台幣就記台幣；1000÷4＝250",
         add=(even("1000", R, "250", currency="TWD"),)),
), {    # 馬幣份額：R 30+11.50+6.38+8.25＝56.13、M 56.12、明 56.13、王 56.12；淨額＝付的－份額
    "MYR": {R: "63.87", M: "-10.12", A: "-30.63", W: "-23.12"},     # 120-56.13、46-56.12、25.50-56.13、33-56.12
    "TWD": {R: "750", M: "-250", A: "-250", W: "-250"}})

SPLIT = Segment("split", "只有部分人分、有人不吃、各付多少", (
    Step("massage", A, "按摩 240 我跟小王分", "240÷2＝120", add=(even("240", A, "120", (A, W)),)),
    Step("bakkutteh", M, "肉骨茶 RM98 阿明不吃 其他人分", "98÷3＝32.66 餘 0.02 → 付款人馬克、Remus 各多 0.01",
         add=(Entry("98", M, {M: "32.67", R: "32.67", W: "32.66"}),)),
    Step("beer", R, "晚餐 320 我付，裡面啤酒 80 是 M 喝的，剩下大家平分", "(320-80)÷4＝60；馬克 60+80＝140",
         add=(Entry("320", R, {R: "60", M: "140", A: "60", W: "60"}),)),
    Step("durian", W, "榴槤 我 40 阿明 25 R 15", "沒寫總額＝加總 40+25+15＝80，發話者小王付",
         add=(Entry("80", W, {W: "40", A: "25", R: "15"}),)),
    Step("car", R, "租車 500 M 付的 阿明出兩份 其他人一人一份", "共 5 份，500÷5＝100；阿明 200",
         add=(Entry("500", M, {R: "100", M: "100", A: "200", W: "100"}),)),
), {    # 份額：R 32.67+60+15+100＝207.67、M 32.67+140+100＝272.67、明 120+60+25+200＝405、王 120+32.66+60+40+100＝352.66
    "MYR": {R: "112.33", M: "325.33", A: "-165", W: "-272.66"}})    # 320-…、98+500-…、240-…、80-…

MULTI = Segment("multi", "多人一起付、一句多筆", (
    Step("homestay", R, "民宿 900 阿明付 500 小王付 400", "兩人付＝拆兩筆：500÷4＝125、400÷4＝100", card="must",
         add=(even("500", A, "125"), even("400", W, "100"))),
    Step("morning", M, "早餐 36 咖啡 24 停車 10 全部分", "三筆都是馬克付：36÷4＝9、24÷4＝6、10÷4＝2.50", card="must",
         add=(even("36", M, "9"), even("24", M, "6"), even("10", M, "2.50"))),
    Step("mango", R, "奶茶 64 芒果 30 芒果是阿明的 其他全部分", "64÷4＝16；芒果 30 全算阿明", card="must",
         add=(even("64", R, "16"), Entry("30", R, {A: "30"}))),
    Step("ferry", R, "船票 600 我付 350 M 付 200", "350+200＝550≠600：不能記，要反問", ask="must",
         ask_kinds=("clarify", "unclear")),
), {    # 份額：R、M、王 125+100+9+6+2.50+16＝258.50，明多 30＝288.50；付的：R 94、M 70、明 500、王 400
    "MYR": {R: "-164.50", M: "-188.50", A: "211.50", W: "141.50"}})

EDIT = Segment("edit", "長按記帳卡改帳、刪帳", (
    Step("dinner", R, "晚餐 RM200 全部分", "200÷4＝50", add=(even("200", R, "50"),)),
    Step("amount", R, "金額 220", "固定寫法直接改；220÷4＝55", at=False, quote="card:dinner", model=False,
         change={"dinner": even("220", R, "55")}, needs=("dinner",)),
    Step("payer", R, "付錢的是阿明才對，幫我改一下", "只換付款人，每人還是 55", at=False, quote="card:dinner", card="must",
         change={"dinner": even("220", A, "55")}, needs=("amount",)),
    Step("noeat", R, "小王沒有吃，他不用分", "220÷3＝73.33 餘 0.01 → 付款人阿明多 0.01", quote="card:dinner", card="must",
         change={"dinner": Entry("220", A, {A: "73.34", R: "73.33", M: "73.33"})}, needs=("payer",)),
    Step("water", M, "礦泉水 8 大家分", "8÷4＝2", add=(even("8", M, "2"),)),
    Step("remove", M, "這筆記錯了，幫我刪掉", "刪掉後不進淨額", at=False, quote="card:water", card="must",
         delete=("water",), needs=("water",)),
    Step("snack", R, "宵夜 45 全部分", "@ 引用舊卡片但講的是新的一筆：記新帳，舊的不動；45÷4＝11.25", quote="card:dinner",
         add=(even("45", R, "11.25"),), needs=("dinner",)),
), {    # 晚餐（明付 220）＋宵夜（R 付 45）
    "MYR": {A: "135.41", R: "-39.58", M: "-84.58", W: "-11.25"}})   # 220-73.34-11.25、45-73.33-11.25、-73.33-11.25、-11.25

PAST = Segment("past", "以前失敗過的說法", (
    # 四個人時「剩下的 180 誰出」原句沒寫清楚：反問、或照字面「R 給我 100、其餘馬克自己出」直接記，兩種都接受
    Step("tofu", M, "臭豆腐280元 M付的, R 只需要給我100就可", "元＝群組幣別馬幣；R 100，剩下 280-100＝180 馬克自己出",
         ask="maybe", every_option={R: "100"}, answer="剩下的都算我的",
         add=(Entry("280", M, {R: "100", M: "180"}),)),
    Step("keepsake", W, "紀念品大家分", "沒寫金額：只能反問", ask="must"),
    Step("keepsake-88", W, "88", "接著回答金額；88÷4＝22", at=False, quote="ask", add=(even("88", W, "22"),),
         needs=("keepsake",)),
    Step("alias", W, "小王 別名W", "名字跟別名連著寫：幫自己加別名 W", model=None, card="maybe", alias=(W, "W")),
    Step("juice", R, "果汁 20 W付的 全部分", "新別名馬上能用；20÷4＝5", add=(even("20", W, "5"),), needs=("alias",)),
), {"MYR": {R: "-127", M: "73", A: "-27", W: "81"}})  # -100-22-5、280-180-22-5、-22-5、88+20-22-5

SETTLE = Segment("settle", "還款、查帳、結算成台幣", (
    Step("rate", R, f"匯率 MYR {RATE}", "固定假匯率，管理員設定", model=False, kinds=("command",)),
    Step("hotel", R, "飯店 RM800 全部分", "800÷4＝200（台幣 6000，每人 1500）", add=(even("800", R, "200"),)),
    Step("ticket", M, "門票 台幣 1200 全部分", "1200÷4＝300", add=(even("1200", M, "300", currency="TWD"),)),
    Step("repay-rm", A, "我給了 R 100 馬幣", "還款 100 馬幣（台幣 750）", card="must",
         add=(Entry("100", A, {R: "100"}, kind="repayment"),)),
    Step("spent", W, "目前大家總共花了多少", "馬幣 800、台幣 1200（還款不算花費），不寫帳", kinds=("query",),
         says=(r"MYR 800\.00", r"TWD 1,200\.00"),
         needs=("hotel", "ticket", "repay-rm")),
    Step("my-debt", W, "我現在總共要付多少錢", "小王：1500+300＝1800 台幣", kinds=("query", "settle"), settle="TWD",
         says=(r"要付 TWD 1,800\.00|小王 → Remus (?:TWD )?1,800\.00",), needs=("rate", "hotel", "ticket", "repay-rm")),
    # 台幣淨額：R 6000-1500-300-750＝3450、M 1200-1500-300＝-600、明 750-1500-300＝-1050、王 -1800
    Step("who-pays", R, "現在誰要給誰多少錢", "只有 Remus 要收錢：小王 1800、阿明 1050、馬克 600", kinds=("settle",),
         settle="TWD", transfers={"TWD": {(W, R): "1800", (A, R): "1050", (M, R): "600"}},
         needs=("rate", "hotel", "ticket", "repay-rm")),
    # 馬幣：R 800-200-100＝500、M -200、明 -200+100＝-100、王 -200；台幣：M 1200-300＝900、其他人各 -300
    Step("original", R, "馬幣跟台幣分開算的話，誰要給誰", "馬幣給 Remus：200、100、200；台幣給馬克：各 300", kinds=("settle",),
         settle="original", transfers={"MYR": {(M, R): "200", (A, R): "100", (W, R): "200"},
                                       "TWD": {(R, M): "300", (A, M): "300", (W, M): "300"}},
         needs=("hotel", "ticket", "repay-rm")),
    Step("repay-twd", W, "我轉了 1800 台幣給 R", "還款 1800 台幣", card="must",
         add=(Entry("1800", W, {R: "1800"}, currency="TWD", kind="repayment"),)),
    Step("settle-again", R, "結算", "小王還清了：剩阿明 1050、馬克 600", model=False, kinds=("settle",), settle="TWD",
         transfers={"TWD": {(A, R): "1050", (M, R): "600"}},
         needs=("rate", "hotel", "ticket", "repay-rm", "repay-twd")),
), {"MYR": {R: "500", M: "-200", A: "-100", W: "-200"},
    "TWD": {R: "-2100", M: "900", A: "-300", W: "1500"}})        # R -300-1800、王 -300+1800

# 收據是 2018 年的真收據：讀到日期的話離今天太久，bot 會標「待確認」（SPEC §8.3），要回「確認」才進結算；
# 沒讀到日期就用今天、不標。這裡比的是金額和人，兩種都收（review=None），之後都回一次「確認」。
NANDOS, SINDU = "sroie/061.jpg", "sroie/047.jpg"                  # 標準答案 129.30、170.00（同資料夾的 .json）
RECEIPT = Segment("receipt", "收據照片：平分、各付多少", (
    Step("nandos", A, "大家平分", "129.30÷4＝32.32 餘 0.02 → 付款人阿明、Remus 各多 0.01", quote=f"receipt:{NANDOS}",
         add=(Entry("129.30", A, {A: "32.33", R: "32.33", M: "32.32", W: "32.32"}, review=None),)),
    Step("nandos-ok", A, "確認", "確認後才算", at=False, quote="card:nandos", model=False, needs=("nandos",),
         change={"nandos": Entry("129.30", A, {A: "32.33", R: "32.33", M: "32.32", W: "32.32"})}),
    Step("sindu", R, "R 100, M 70", "100+70＝170＝收據總額，傳的人 Remus 付", quote=f"receipt:{SINDU}",
         add=(Entry("170", R, {R: "100", M: "70"}, review=None),)),
    Step("sindu-ok", R, "確認", "確認後才算", at=False, quote="card:sindu", model=False, needs=("sindu",),
         change={"sindu": Entry("170", R, {R: "100", M: "70"})}),
), {"MYR": {A: "96.97", R: "37.67", M: "-102.32", W: "-32.32"}})  # 129.30-32.33、170-100-32.33、-70-32.32、-32.32

MISMATCH = Segment("receipt-ask", "收據照片：各付多少加起來不對", (
    Step("short", M, "R 100, M 80", "100+80＝180≠170：不能記，要問", quote=f"receipt:{SINDU}", ask="must"),
    Step("fixed", M, "M 是 70 才對", "回答後 100+70＝170", at=False, quote="ask", needs=("short",),
         add=(Entry("170", M, {R: "100", M: "70"}, review=None),)),
    Step("fixed-ok", M, "確認", "確認後才算", at=False, quote="card:fixed", model=False, needs=("fixed",),
         change={"fixed": Entry("170", M, {R: "100", M: "70"})}),
), {"MYR": {M: "100", R: "-100"}})

# 句子多的排前面：同時跑的時候總時間比較短
SEGMENTS = (SETTLE, EDIT, PAST, RECEIPT, BASIC, SPLIT, MULTI, MISMATCH)


# ---------------------------------------------------------------- 模型呼叫記錄

class Tap:
    """包住 extractor：記下每次呼叫的原始輸出或錯誤，其他照轉。"""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[dict] = []

    async def _call(self, name, args, kwargs):
        try:
            out = await getattr(self.inner, name)(*args, **kwargs)
        except BaseException as exc:          # 含逾時被取消：都要留下紀錄，再照原樣丟出去
            self.calls.append({"call": name, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
            raise
        self.calls.append({"call": name, "raw": getattr(out, "raw", None)})
        return out

    async def extract_text(self, *args, **kwargs):
        return await self._call("extract_text", args, kwargs)

    async def extract(self, *args, **kwargs):
        return await self._call("extract", args, kwargs)

    async def extract_receipt_followup(self, *args, **kwargs):
        return await self._call("extract_receipt_followup", args, kwargs)

    def __getattr__(self, name):
        return getattr(self.inner, name)


# ---------------------------------------------------------------- 看資料庫

def snapshot(db) -> dict[int, Entry]:
    """現在有效的帳：{編號: Entry}。"""
    with db.read() as conn:
        names = {r["member_id"]: r["nickname"] for r in conn.execute("SELECT member_id, nickname FROM members")}
        out = {}
        for r in conn.execute("SELECT * FROM expenses WHERE status='active' ORDER BY seq_no").fetchall():
            shares = conn.execute("SELECT member_id, share_minor FROM expense_shares WHERE expense_id=? "
                                  "ORDER BY member_id", (r["expense_id"],)).fetchall()
            out[r["seq_no"]] = Entry(rr._money(r["amount_minor"]), names.get(r["payer_member_id"]),
                                     {names.get(s["member_id"]): rr._money(s["share_minor"]) for s in shares},
                                     r["currency"], r["kind"], bool(r["needs_review"]))
    return out


def nets_of(entries) -> dict:
    """每人淨額（不用 bot 的結算程式，自己加）：付款人 +總額、分攤的人 -份額；待確認的不算、零的不列。"""
    out: dict = {}
    for e in entries:
        if e.review:
            continue
        cur = out.setdefault(e.currency, {})
        cur[e.payer] = cur.get(e.payer, Decimal(0)) + Decimal(e.amount)
        for n, v in e.shares.items():
            cur[n] = cur.get(n, Decimal(0)) - Decimal(v)
    return {c: left for c, m in out.items() if (left := {n: v for n, v in m.items() if v})}


def want_nets(seg: Segment) -> dict:
    return {c: {n: Decimal(v) for n, v in m.items()} for c, m in seg.nets.items()}


def expected_book(seg: Segment) -> list[Entry]:
    """照題目寫的每一步，段末應該留下的帳。"""
    book: dict[str, list[Entry]] = {}
    for s in seg.steps:
        if s.add:
            book[s.id] = list(s.add)
        for sid, e in (s.change or {}).items():
            book[sid] = [e]
        for sid in s.delete:
            book.pop(sid)
    return [e for es in book.values() for e in es]


def reply_words(bodies: list[dict]) -> list[str]:
    """回覆裡看得到的每一段文字（純文字、卡片各格、替代文字），照出現順序。"""
    out: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("text", "altText") and isinstance(v, str):
                    out.append(" ".join(v.split()))
                elif k != "action":               # 按鈕按下去代打的字不算看得到的內容
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    for b in bodies:
        walk(b.get("messages", []))
    return out


# ---------------------------------------------------------------- 跑一步

class Run:
    """一段情境：一個暫存群組，照順序跑每一步。"""

    def __init__(self, env, tap: Tap | None):
        self.env, self.tap = env, tap
        self.seqs: dict[str, list[int]] = {}      # 哪一步記出哪幾筆
        self.n = 0

    async def send(self, event: dict) -> tuple[dict, dict, list[dict]]:
        before = len(self.env.fake.replies)
        await self.env.send(event)
        bodies = self.env.fake.replies[before:]
        obs = rr.observe(self.env.db, event["webhookEventId"], bodies)
        actual = rr.classify(obs)
        actual["sender"] = next(n for n, m in rr.MEMBERS.items() if m.user_id == event["source"]["userId"])
        return obs, actual, bodies

    def message(self, step: Step, text: str | None = None, quote: str | None = None) -> dict:
        self.n += 1
        case = {"text": step.text if text is None else text, "mentions": list(step.mentions) if text is None else [],
                "to_bot": step.at if text is None else False}
        raw, mention = rr.message_text(case)
        user = rr.MEMBERS[step.sender].user_id
        now = int(time.time() * 1000)
        ev = rr.text_event(f"TRIP-{step.id}-{self.n}", user, raw, mention, now)
        if quote := (quote or step.quote):
            ev["message"]["quotedMessageId"] = self.quoted(quote, user, now)
        return ev

    def quoted(self, quote: str, user: str, now_ms: int) -> str:
        what, _, arg = quote.partition(":")
        if what == "receipt":
            return self.put_receipt(arg, user, now_ms)
        with self.env.db.read() as conn:
            if what == "ask":
                row = conn.execute("SELECT message_id FROM clarify_messages WHERE user_id=? "
                                   "ORDER BY at DESC, rowid DESC", (user,)).fetchone()
            else:
                (seq,) = self.seqs[arg]
                row = conn.execute("SELECT message_id FROM bot_messages WHERE seq_no=? ORDER BY at DESC, rowid DESC",
                                   (seq,)).fetchone()
        if row is None:
            raise RuntimeError(f"找不到可以長按的訊息：{quote}")
        return row["message_id"]

    def put_receipt(self, file: str, user: str, now_ms: int) -> str:
        """收據圖複製進暫存資料夾，當成發話者一秒前傳的照片。"""
        from app.db import utc_iso
        self.n += 1
        mid = f"trip-img-{self.n}"
        src = RECEIPTS / file
        self.env.settings.images_dir.mkdir(parents=True, exist_ok=True)
        dst = self.env.settings.images_dir / f"{mid}{src.suffix}"
        dst.write_bytes(src.read_bytes())
        at = utc_iso(dt.datetime.fromtimestamp((now_ms - 1000) / 1000, dt.UTC))
        with self.env.db.write() as conn:
            conn.execute("INSERT INTO images (message_id, group_id, line_user_id, path, content_type, event_at, "
                         "received_at) VALUES (?,?,?,?,?,?,?)", (mid, rr.GROUP, user, str(dst), "image/jpeg", at, at))
        return mid

    async def press(self, step: Step, choice_id: str, opt: str) -> tuple[dict, dict, list[dict]]:
        self.n += 1
        return await self.send({
            "type": "postback", "mode": "active", "timestamp": int(time.time() * 1000),
            "webhookEventId": f"TRIP-{step.id}-{self.n}", "deliveryContext": {"isRedelivery": False},
            "replyToken": f"rt-{step.id}-{self.n}",
            "source": {"type": "group", "groupId": rr.GROUP, "userId": rr.MEMBERS[step.sender].user_id},
            "postback": {"data": f"cmd=choice&id={choice_id}&opt={opt}"}})

    async def step(self, step: Step) -> dict:
        calls0 = len(self.tap.calls) if self.tap else 0
        blocked0 = len(self.env.fake.forbidden)
        t0 = time.monotonic()
        said: list[str] = []
        actual: dict = {}
        crash = None
        bad: list[str] = []
        book = before = snapshot(self.env.db)
        try:
            obs, actual, bodies = await self.send(self.message(step))
            self._ended(obs)
            said.append(rr.reply_text(bodies[-1]) if bodies else "（沒有回覆）")
            words = reply_words(bodies)
            bad += self._first(step, actual, words, before)
            more = None if bad else await self._go_on(step, obs, actual, bad)
            if more is not None:
                obs2, act2, bodies2 = more
                self._ended(obs2)
                said.append(rr.reply_text(bodies2[-1]) if bodies2 else "（沒有回覆）")
                if act2["kind"] in ("clarify", "new_person", "error"):
                    bad.append(f"按下按鈕或回答之後還沒完成（{act2['kind']}）")
            book = snapshot(self.env.db)
            diff = self._diff(step, before, book)
            bad += diff
            if step.alias and not self._has_alias(*step.alias):
                bad.append(f"{step.alias[0]} 沒有別名 {step.alias[1]}")
        except Exception as exc:      # noqa: BLE001 — 腳本或流程本身出錯，跟「答案不對」分開報
            crash = f"{type(exc).__name__}: {exc}"
        if blocked := self.env.fake.forbidden[blocked0:]:
            bad.append(f"呼叫了禁止的 LINE API：{blocked}")
        calls = self.tap.calls[calls0:] if self.tap else []
        errors = [f"{c['call']} {c['error']}" for c in calls if "error" in c]
        if self.tap is not None and step.model and not calls:
            errors.append("模型沒有被呼叫（走了規則備援）")
        if step.model is False and calls:
            bad.append("固定指令卻叫了模型")
        status, problems = PASS, []
        if errors:
            status, problems = MODEL, errors + bad
        elif crash:
            status, problems = ERROR, [crash] + bad
        elif bad:
            status, problems = FAIL, bad
        return {"id": step.id, "status": status, "problems": problems, "sender": step.sender, "text": step.text,
                "expected": expected_text(step), "why": step.why,
                "actual": self._actual_text(actual, before, book), "replies": said,
                "model_calls": len(calls), "model_raw": [c.get("raw") or c.get("error") for c in calls],
                "seconds": round(time.monotonic() - t0, 1)}

    @staticmethod
    def _ended(obs: dict) -> None:
        if obs["state"] != "completed":
            raise RuntimeError(f"事件沒有正常結束：{obs['state']} {obs['error_code'] or ''}")

    def _first(self, step: Step, actual: dict, words: list[str], before: dict) -> list[str]:
        """第一則回覆：該反問的有反問、該出卡的有出卡、查帳的內容對。"""
        kind, bad = actual["kind"], []
        asking = kind in step.ask_kinds
        if step.ask == "must" and not asking:
            bad.append(f"應該反問，實際是 {kind}")
        if step.ask == "no" and asking:
            bad.append("不該反問（句子寫得夠清楚）")
        if kind == "new_person":
            bad.append("把成員當成名單上沒有的人")
        carded = actual.get("choice") in PRESS
        if step.card == "must" and not carded:
            bad.append("沒有先出確認卡")
        if step.card == "no" and carded:
            bad.append("不該出確認卡")
        if carded or asking:
            if snapshot(self.env.db) != before:
                bad.append("還沒按按鈕或回答，帳就變了")
        if step.kinds and kind not in step.kinds:
            bad.append(f"回覆種類是 {kind}，應該是 {'／'.join(step.kinds)}")
        if step.settle and kind == "settle" and actual.get("currency") != step.settle:
            bad.append(f"結算幣別是 {actual.get('currency')}，應該是 {step.settle}")
        text = "\n".join(words)
        bad += [f"回覆裡找不到 {p}" for p in step.says if not re.search(p, text)]
        if step.transfers is not None and not bad:
            bad += transfer_problems(step.transfers, words)
        return bad

    async def _go_on(self, step: Step, obs: dict, actual: dict, bad: list[str]):
        """確認卡 → 按確認；反問（可接受時）→ 按跟答案一樣的那個選項，沒有就長按提問回答。不用再做事 → None。"""
        token = obs["result"].get("choice_id")
        if actual.get("choice") in PRESS:
            have = [o for o, _ in obs["choice"]["payload"]["options"]]
            opt = next((o for o in PRESS[actual["choice"]] if o in have), None)
            if opt is None:
                bad.append(f"確認卡上沒有確認鈕（{have}）")
                return None
            return await self.press(step, token, opt)
        if step.ask != "maybe" or actual["kind"] not in step.ask_kinds:
            return None
        (want,) = step.add
        found = None
        for opt, label in (obs["choice"] or {"payload": {}})["payload"].get("options") or []:
            resolved = (obs["choice"]["payload"].get("resolved") or {}).get(opt)
            if opt == "cancel" or resolved is None:
                continue
            try:
                shares = rr._option_shares(resolved, actual)
            except ValueError as exc:
                bad.append(f"選項「{label}」分不出來：{exc}")
                continue
            payer = rr._option_payer(resolved, actual)
            if payer != want.payer or sum(shares.values()) != Decimal(want.amount) \
                    or any(shares.get(n) != Decimal(v) for n, v in (step.every_option or {}).items()):
                bad.append(f"選項「{label}」按了會記錯：{payer} 付｜{rr._shares_text(shares)}")
            elif {n: v for n, v in shares.items() if v} == {n: Decimal(v) for n, v in want.shares.items()}:
                found = found or opt
        if bad:
            return None
        if found:
            return await self.press(step, token, found)
        return await self.send(self.message(step, step.answer, "ask"))

    def _diff(self, step: Step, before: dict, after: dict) -> list[str]:
        """帳的變化要剛好是答案寫的：新增、修改、刪除，其他的一筆都不能動。"""
        bad = []
        change = {self.seqs[sid][0]: e for sid, e in (step.change or {}).items()}
        delete = {n for sid in step.delete for n in self.seqs[sid]}
        for seq, old in before.items():
            now = after.get(seq)
            if seq in delete:
                if now is not None:
                    bad.append(f"#{seq} 應該刪掉，還在")
            elif now is None:
                bad.append(f"#{seq} 不該被刪掉（{old.text()}）")
            elif not (want := change.get(seq, old)).matches(now):
                bad.append(f"#{seq} 應該是「{want.text()}」，實際「{now.text()}」")
        added = {seq: e for seq, e in after.items() if seq not in before}
        left, seqs = dict(added), []
        for want in step.add:
            hit = next((s for s, e in left.items() if want.matches(e)), None)
            if hit is None:
                bad.append(f"沒有記出「{want.text()}」")
            else:
                left.pop(hit)
                seqs.append(hit)
        bad += [f"多記或記錯「{e.text()}」" for e in left.values()]
        if step.add:
            self.seqs[step.id] = seqs
        return bad

    def _has_alias(self, name: str, alias: str) -> bool:
        with self.env.db.read() as conn:
            row = conn.execute("SELECT aliases FROM members WHERE nickname=?", (name,)).fetchone()
        return row is not None and alias in json.loads(row["aliases"] or "[]")

    @staticmethod
    def _actual_text(actual: dict, before: dict, after: dict) -> str:
        lines = [f"#{s} {e.text()}" for s, e in after.items() if s not in before or before[s].key() != e.key()]
        lines += [f"刪掉 #{s}" for s in before if s not in after]
        return f"{rr.describe_actual(actual) if actual else '（沒跑完）'}；帳的變化：" + ("；".join(lines) or "沒有")


def transfer_problems(want: dict, words: list[str]) -> list[str]:
    """卡片上「A → B」與它後面的金額，跟答案比（方向、人、金額、筆數）。"""
    got = transfers_in(words)
    exp = {c: {k: Decimal(v) for k, v in m.items()} for c, m in want.items()}
    if got == exp:
        return []

    def show(t):
        return "；".join(f"{c} {a}→{b} {v}" for c, m in t.items() for (a, b), v in m.items()) or "沒有"
    return [f"轉帳建議應該是「{show(exp)}」，實際「{show(got)}」"]


def transfers_in(words: list[str]) -> dict:
    """結算卡上看得到的轉帳：「💰 結算（TWD，…）」這一頁底下的每行「👉 小王 → Remus 1,800.00」。"""
    out: dict = {}
    cur = None
    for w in words:
        if m := re.match(r"💰 結算（([A-Z]{3})", w):
            cur = m[1]
        elif m := re.fullmatch(r"👉 (.+?) → (.+?) ([\d,]+(?:\.\d+)?)", w):
            page = out.setdefault(cur, {})
            page[m[1], m[2]] = page.get((m[1], m[2]), Decimal(0)) + Decimal(m[3].replace(",", ""))
    return out


def expected_text(step: Step) -> str:
    out = []
    if step.ask == "must":
        out.append("反問，不記帳")
    if step.card == "must":
        out.append("先出確認卡，按了才動帳")
    if step.ask == "maybe":
        out.append("反問或直接記都可以，最後要有下面的帳")
    out += [f"多「{e.text()}」" for e in step.add]
    out += [f"把 {sid} 改成「{e.text()}」" for sid, e in (step.change or {}).items()]
    out += [f"刪掉 {sid}" for sid in step.delete]
    if step.alias:
        out.append(f"{step.alias[0]} 有別名 {step.alias[1]}")
    if step.transfers is not None:
        out += [f"{c} {a}→{b} {v}" for c, m in step.transfers.items() for (a, b), v in m.items()]
    if not (step.add or step.change or step.delete):
        out.append("帳不變")
    return "；".join(out) + f"（{step.why}）"


# ---------------------------------------------------------------- 跑一段、全部

def _row(seg: Segment, step_id: str, status: str, problems: list[str], **kw) -> dict:
    return {"segment": seg.id, "id": step_id, "status": status, "problems": problems, "model_calls": 0, "seconds": 0.0, **kw}


async def run_segment(seg: Segment, cfg, extractor) -> list[dict]:
    files = {s.quote.partition(":")[2] for s in seg.steps if (s.quote or "").startswith("receipt:")}
    if missing := sorted(f for f in files if not (RECEIPTS / f).is_file()):
        return [_row(seg, s.id, SKIP, [f"沒有收據圖 {'、'.join(missing)}"], text=s.text, sender=s.sender)
                for s in seg.steps]
    out: list[dict] = []
    done: dict[str, str] = {}
    tap = Tap(extractor) if extractor is not None else None
    with tempfile.TemporaryDirectory(prefix="trip-") as tmp:
        env = None
        try:
            env = rr.Env(Path(tmp), cfg, tap, ROSTER, currency="MYR")
            await env.seed({})
            run = Run(env, tap)
            for s in seg.steps:
                if broken := [n for n in s.needs if done[n] != PASS]:
                    row = _row(seg, s.id, AFFECTED, [f"前面的 {'、'.join(broken)} 沒過，這一步沒有跑"],
                               text=s.text, sender=s.sender)
                else:
                    row = {"segment": seg.id, **await run.step(s)}
                done[s.id] = row["status"]
                out.append(row)
            if any(v != PASS for v in done.values()):
                out.append(_row(seg, "段末總帳", AFFECTED, ["這一段有步驟沒過，總帳不比"]))
            else:
                bad = end_problems(seg, snapshot(env.db))
                out.append(_row(seg, "段末總帳", FAIL if bad else PASS, bad))
        except Exception as exc:      # noqa: BLE001 — 開群組就失敗：整段標流程出錯，其他段照跑
            out.append(_row(seg, "整段", ERROR, [f"{type(exc).__name__}: {exc}"]))
        finally:
            if env is not None:
                await env.aclose()
    return out


def end_problems(seg: Segment, book: dict[int, Entry]) -> list[str]:
    bad = []
    want, got = sorted(e.key() for e in expected_book(seg)), sorted(e.key() for e in book.values())
    if want != got:
        bad.append(f"有效帳目應該是 {len(want)} 筆：{'；'.join(e.text() for e in expected_book(seg))}，"
                   f"實際 {len(got)} 筆：{'；'.join(e.text() for e in book.values())}")
    nets = nets_of(book.values())
    if nets != want_nets(seg):
        bad.append(f"每人淨額應該是 {_nets_text(want_nets(seg))}，實際 {_nets_text(nets)}")
    return bad


def _nets_text(nets: dict) -> str:
    return "；".join(f"{c} " + "、".join(f"{n} {m[n]:+}" for n in ROSTER if n in m) for c, m in sorted(nets.items())) or "沒有"


async def run_all(segments, cfg, jobs: int, image_model: str | None = None, extractor=None) -> list[dict]:
    """extractor：測試注入假的；沒給就照設定建真的（離線＝沒有模型）。"""
    sem = asyncio.Semaphore(max(1, jobs))
    with tempfile.TemporaryDirectory(prefix="trip-sandbox-") as sandbox:
        ex = extractor or rr.build_extractor(cfg, Path(sandbox), image_model)

        async def one(seg):
            async with sem:
                rows = await run_segment(seg, cfg, ex)
            print_segment(seg, rows)
            return rows
        return [r for rows in await asyncio.gather(*(one(s) for s in segments)) for r in rows]


def print_segment(seg: Segment, rows: list[dict]) -> None:
    print(f"\n【{seg.id}】{seg.title}")
    for r in rows:
        print(f"  {r['status']}  {r['id']}  {r['seconds']:.1f}s" + (f"  {r['sender']}：{r['text']}" if r.get("text") else ""))
        if r["status"] == PASS:
            continue
        for p in r["problems"]:
            print(f"      問題：{p}")
        if "expected" in r:
            print(f"      預期：{r['expected']}\n      實際：{r['actual']}")
            print(f"      回覆：{' ⇒ '.join(r['replies']) or '（沒有）'}")
            for raw in r["model_raw"]:
                print(f"      模型：{raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)}")
    sys.stdout.flush()


def exit_code(rows: list[dict], offline: bool) -> int:
    if offline:
        return 3
    return 0 if rows and all(r["status"] in (PASS, SKIP) for r in rows) and any(r["status"] == PASS for r in rows) else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="馬來西亞行模擬演練（真模型、暫存群組）")
    ap.add_argument("--only", action="append", default=[], metavar="段", help=f"只跑這幾段（可重複）：{'、'.join(s.id for s in SEGMENTS)}")
    ap.add_argument("--jobs", type=int, default=3, help="同時跑幾段（預設 3）")
    ap.add_argument("--json", metavar="OUT", help="結果另存 JSON")
    ap.add_argument("--env-file", default=str(ROOT / ".env") if (ROOT / ".env").is_file() else "",
                    help="讀 CLAUDE_* 設定的 .env（預設專案根目錄的 .env，有的話）")
    ap.add_argument("--claude", default="")
    ap.add_argument("--token-file", default="")
    ap.add_argument("--model", default="", help="文字模型（預設 CLAUDE_TEXT_MODEL）")
    ap.add_argument("--image-model", default="", help="讀收據的模型（預設 CLAUDE_MODEL）")
    ap.add_argument("--offline", action="store_true", help="不呼叫模型（只檢查腳本；一律 exit 3）")
    a = ap.parse_args(argv)
    cfg = rr.load_config(a)
    if not cfg.offline and not (cfg.claude_bin and cfg.token_file):
        print("需要 CLAUDE_BIN 與 CLAUDE_CODE_OAUTH_TOKEN_FILE（環境變數、--env-file 或 --claude/--token-file）",
              file=sys.stderr)
        return 2
    if unknown := set(a.only) - {s.id for s in SEGMENTS}:
        print(f"沒有這些段：{sorted(unknown)}", file=sys.stderr)
        return 2
    from app.config import _parse_env_file
    env = {**(_parse_env_file(Path(a.env_file)) if a.env_file else {}), **os.environ}
    image_model = a.image_model or env.get("CLAUDE_MODEL", "").strip() or cfg.model
    segments = [s for s in SEGMENTS if not a.only or s.id in a.only]
    import logging
    logging.disable(logging.WARNING)       # 流程本身的 log 不印
    mode = "離線（規則備援，結果不算數）" if cfg.offline else f"文字 {cfg.model}｜收據 {image_model}"
    print(f"{len(segments)} 段 {sum(len(s.steps) for s in segments)} 步｜{mode}｜同時 {a.jobs} 段", flush=True)
    t0 = time.monotonic()
    rows = asyncio.run(run_all(segments, cfg, a.jobs, image_model))
    count = {k: sum(r["status"] == k for r in rows) for k in (PASS, FAIL, MODEL, ERROR, AFFECTED, SKIP)}
    print("\n" + "／".join(f"{k} {v}" for k, v in count.items())
          + f"｜模型呼叫 {sum(r['model_calls'] for r in rows)} 次｜共 {time.monotonic() - t0:.0f}s")
    if a.json:
        Path(a.json).write_text(json.dumps(
            {"offline": cfg.offline, "model": None if cfg.offline else cfg.model,
             "image_model": None if cfg.offline else image_model, "summary": count, "results": rows},
            ensure_ascii=False, indent=2), encoding="utf-8")
    return exit_code(rows, cfg.offline)


if __name__ == "__main__":
    sys.exit(main())
