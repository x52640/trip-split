"""「給我測試數據」：管理員預覽大量帳目時的結算明細 Flex。只在記憶體產生假資料，不碰真帳。

固定亂數種子 → 每次一樣。4 位假成員（id 1–4，不是群組真實成員）、50 筆（不含日期，矩陣用不到）：
47 筆花費（8 筆 TWD、2 筆待確認）＋ 3 筆還款；分攤約 50% 四人、25% 三人、20% 兩人、少數單人
（付款人替別人付）；付款人分布不均；金額含分位、不一定能整除。
"""

from __future__ import annotations

import random

from .ledger import split_equal
from .settle import Exp

SEED = 20270109
NAMES = {1: "阿明", 2: "小王", 3: "阿傑", 4: "Remus"}
NOTE = "（測試數據，不是真的帳）"
MYR_ITEMS = [
    ("Grab 機場", 45, 75), ("雞飯粒", 30, 60), ("酒店押金", 200, 400), ("光大門票", 240, 300),
    ("汕頭街夜市", 60, 140), ("白咖啡", 18, 40), ("超市補給", 50, 160), ("洗衣", 15, 30),
    ("機場快線", 220, 260), ("Grab", 8, 35), ("炒粿條", 20, 45), ("煎蕊", 12, 28), ("娘惹糕", 15, 35),
    ("升旗山纜車", 160, 200), ("雙子星塔門票", 380, 420), ("河岸晚餐", 180, 320), ("啤酒", 40, 90),
    ("榴槤", 60, 150), ("肉骨茶", 50, 110), ("三排座客運", 90, 130), ("沙爹", 25, 60), ("咖椰吐司", 12, 26),
]
TWD_ITEMS = [("機票訂金", 8000, 15000), ("訂房（台灣刷卡）", 6000, 12000), ("網卡", 400, 900),
             ("桃園機場餐", 600, 1500), ("旅平險", 500, 1200), ("行李托運加購", 1200, 2400),
             ("高鐵到桃園", 900, 1800), ("換匯手續費", 100, 300)]
PAYER_WEIGHTS = [1, 2, 3, 4], [5, 2, 1, 3]       # 付款人不平均


def dataset() -> tuple[list[Exp], dict[int, str], dict[int, str]]:
    """回傳（帳目, 成員名稱, 每筆說明）。"""
    rng = random.Random(SEED)
    exps: list[Exp] = []
    desc: dict[int, str] = {}
    kinds = ["MYR"] * 39 + ["TWD"] * 8
    rng.shuffle(kinds)
    review = set(rng.sample(range(len(kinds)), 2))
    sizes = [4] * 24 + [3] * 12 + [2] * 9 + [1] * 2
    rng.shuffle(sizes)
    repay_at = {15, 31, 44}                     # 第幾筆插一筆還款
    seq = 0
    for i, cur in enumerate(kinds):
        seq += 1
        if seq in repay_at:
            payer, payee = rng.sample([1, 2, 3, 4], 2)
            amount = rng.randint(5000, 40000) + rng.choice([0, 50, 99])
            exps.append(Exp(seq, "MYR", amount, payer, ((payee, amount),), False, "repayment"))
            desc[seq] = "還款"
            seq += 1
        name, lo, hi = rng.choice(TWD_ITEMS if cur == "TWD" else MYR_ITEMS)
        amount = rng.randint(lo * 100, hi * 100)
        if cur == "TWD":
            amount -= amount % 100                # 台幣多半整數
        elif rng.random() < 0.3:
            amount = amount - amount % 3 + 1      # 例 100.01 三人分 → 有零頭
        payer = rng.choices(*PAYER_WEIGHTS)[0]
        n = sizes[i]
        if n == 1:                                # 替別人付：付款人不在分攤者內
            ids = [rng.choice([m for m in (1, 2, 3, 4) if m != payer])]
        else:
            others = rng.sample([m for m in (1, 2, 3, 4) if m != payer], n - 1)
            ids = [payer, *others]
        shares = tuple(sorted(split_equal(amount, ids, payer)))
        exps.append(Exp(seq, cur, amount, payer, shares, i in review))
        desc[seq] = name
    return exps, NAMES, desc
