#!/usr/bin/env python3
# 注意：本腳本輸出 PNG；repo 內的圖已用 `sips -s format jpeg -s formatOptions 82` 轉成 JPG 以縮小體積。
"""Generate synthetic (fictional) demo receipts as HTML + expected.json, then render PNGs."""
import json, random, subprocess, sys
from decimal import Decimal as D, ROUND_HALF_UP, ROUND_FLOOR
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent
SRC = OUT / "src"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
random.seed(20261218)

def yen(n):
    return f"¥{n:,}"

def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def barcode(n_bars=70, height=56, unit=2):
    bars = []
    for i in range(n_bars):
        w = random.choice([1, 1, 1, 2, 2, 3]) * unit
        color = "#111" if i % 2 == 0 else "transparent"
        bars.append(f'<i style="width:{w}px;background:{color}"></i>')
    return f'<div class="barcode" style="height:{height}px">{"".join(bars)}</div>'

def qr(size=25, cell=4):
    grid = [[random.random() < 0.5 for _ in range(size)] for _ in range(size)]
    def finder(r0, c0):
        for r in range(7):
            for c in range(7):
                edge = r in (0, 6) or c in (0, 6)
                core = 2 <= r <= 4 and 2 <= c <= 4
                grid[r0 + r][c0 + c] = edge or core
        for k in range(-1, 8):
            for (r, c) in ((r0 - 1, c0 + k), (r0 + 7, c0 + k), (r0 + k, c0 - 1), (r0 + k, c0 + 7)):
                if 0 <= r < size and 0 <= c < size:
                    grid[r][c] = False
    finder(0, 0); finder(0, size - 7); finder(size - 7, 0)
    cells = "".join(f'<i style="background:{"#111" if v else "transparent"}"></i>' for row in grid for v in row)
    return (f'<div class="qr" style="grid-template-columns:repeat({size},{cell}px);'
            f'grid-auto-rows:{cell}px">{cells}</div>')

BASE_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:100%;height:100%}
body{display:flex;justify-content:center;align-items:flex-start;padding:40px 0;
  font-family:"Menlo","Hiragino Kaku Gothic ProN","Hiragino Sans","PingFang TC",monospace;color:#1d1d1d}
.paper{position:relative;padding:34px 34px 46px;font-size:19px;line-height:1.5;
  background:
    repeating-linear-gradient(0deg,rgba(0,0,0,.018) 0 1px,transparent 1px 3px),
    radial-gradient(ellipse at 30% 20%,rgba(255,255,255,.9),rgba(246,244,238,1) 70%),
    #f6f4ee;
  box-shadow:0 18px 30px rgba(0,0,0,.35),0 2px 4px rgba(0,0,0,.25)}
.paper:after{content:"";position:absolute;left:0;right:0;bottom:-10px;height:10px;
  background:linear-gradient(-45deg,transparent 7px,#f6f4ee 0) 0 0/14px 10px,
             linear-gradient(45deg,transparent 7px,#f6f4ee 0) 0 0/14px 10px}
.c{text-align:center}.r{text-align:right}
.row{display:flex;justify-content:space-between;gap:12px}
.row .l{flex:1;white-space:nowrap;overflow:hidden}
.ind{padding-left:1.6em;color:#333}
.hr{border-top:2px dashed #555;margin:10px 0}
.hr2{border-top:3px double #444;margin:10px 0}
.big{font-size:30px;font-weight:700;letter-spacing:2px}
.huge{font-size:34px;font-weight:700}
.b{font-weight:700}.sm{font-size:15px;color:#333}
.logo{font-weight:900;letter-spacing:4px}
.barcode{display:flex;justify-content:center;align-items:stretch;margin:14px auto 4px}
.barcode i{display:block}
.qr{display:grid;margin:6px}
.inv{display:inline-block;border:2px solid #111;padding:2px 8px;font-weight:700}
"""

def page(title, body, extra_css="", bg="#8a6a4d", body_style=""):
    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><title>{esc(title)}</title>
<!-- Synthetic demo receipt. Store, address, phone and numbers are fictional. -->
<style>{BASE_CSS}
body{{background:{bg};{body_style}}}
{extra_css}</style></head><body>
{body}
</body></html>"""

def item_row(name, amount, mark=""):
    return f'<div class="row"><span class="l">{esc(mark + name)}</span><span>{amount}</span></div>'

# ---------------------------------------------------------------- 1 konbini
def konbini():
    items = [  # (name, unit, qty, reduced?)
        ("おにぎり 紅しゃけ", 160, 1, True),
        ("おにぎり ツナマヨネーズ", 150, 1, True),
        ("ふんわりたまごサンド", 298, 1, True),
        ("緑茶 525ml", 140, 2, True),
        ("なめらかカスタードプリン", 198, 1, True),
        ("からあげ棒 しお", 220, 1, True),
        ("ホットコーヒー L", 180, 1, True),
        ("ポテトチップス うすしお", 178, 1, True),
        ("油性ボールペン 0.5 黒", 165, 1, False),
        ("USB充電ケーブル 1m", 1320, 1, False),
        ("綿100% ハンドタオル", 550, 1, False),
        ("ウェットティッシュ 60枚", 198, 1, False),
    ]
    discount = 30  # on からあげ棒 (8%)
    t8 = sum(u * q for _, u, q, r in items if r) - discount
    t10 = sum(u * q for _, u, q, r in items if not r)
    tax8 = (D(t8) * 8 / 108).to_integral_value(ROUND_FLOOR)
    tax10 = (D(t10) * 10 / 110).to_integral_value(ROUND_FLOOR)
    total = t8 + t10
    gross = total + discount
    paid = 5000
    count = sum(q for _, _, q, _ in items)
    rows = []
    for name, u, q, r in items:
        mark = "※" if r else "　"
        if q > 1:
            rows.append(item_row(name, "", mark))
            rows.append(f'<div class="row ind"><span>{yen(u)} × {q}点</span><span>{yen(u*q)}</span></div>')
        else:
            rows.append(item_row(name, yen(u), mark))
        if name.startswith("からあげ棒"):
            rows.append(f'<div class="row ind"><span>値引 (ホットスナック30円引)</span><span>-{yen(discount)}</span></div>')
    body = f"""
<div class="paper" style="width:660px;transform:rotate(-0.6deg)">
  <div class="c logo big">HARUKAZE MART</div>
  <div class="c b" style="font-size:22px">ハルカゼマート 港南ひばり台店</div>
  <div class="c sm">〒000-0000 架空県みなと市ひばり台3-14-1</div>
  <div class="c sm">電話：000-0000-0000</div>
  <div class="c sm">登録番号 T0000000000000</div>
  <div class="hr"></div>
  <div class="c b" style="font-size:24px;letter-spacing:6px">領 収 書</div>
  <div class="row"><span>2026年11月21日(土) 09:42</span><span>レジ#2</span></div>
  <div class="row"><span>取引No.0418-2271</span><span>責No.0573</span></div>
  <div class="hr"></div>
  {''.join(rows)}
  <div class="hr"></div>
  <div class="row"><span>小計 ({count}点)</span><span>{yen(total)}</span></div>
  <div class="row huge"><span>合　計</span><span>{yen(total)}</span></div>
  <div class="row ind"><span>(10%対象</span><span>{yen(t10)})</span></div>
  <div class="row ind"><span>(　内消費税等</span><span>{yen(int(tax10))})</span></div>
  <div class="row ind"><span>(8%対象</span><span>{yen(t8)})</span></div>
  <div class="row ind"><span>(　内消費税等</span><span>{yen(int(tax8))})</span></div>
  <div class="hr"></div>
  <div class="row"><span>お預り</span><span>{yen(paid)}</span></div>
  <div class="row b" style="font-size:22px"><span>お釣り</span><span>{yen(paid-total)}</span></div>
  <div class="hr"></div>
  <div class="sm">※印は軽減税率(8%)適用商品です</div>
  <div class="sm">ハルカゼポイントカード No.****-****-7731</div>
  <div class="row sm"><span>今回獲得ポイント</span><span>{total//200}P</span></div>
  <div class="row sm"><span>累計ポイント</span><span>1,284P</span></div>
  <div class="row sm"><span>うち期間限定(2027/01/31まで)</span><span>120P</span></div>
  <div class="hr"></div>
  <div class="c sm">いつもご利用ありがとうございます</div>
  <div class="c sm">店内でのご飲食は店員にお申し出ください</div>
  {barcode(64, 54)}
  <div class="c sm" style="letter-spacing:3px">20261121 0418 2271 02</div>
</div>"""
    exp = dict(file="01_jp_konbini.png", currency="JPY", subtotal=str(gross), discount=str(discount),
               service_charge="0", tax=str(int(tax8 + tax10)), tax_included=True, total=str(total),
               date="2026-11-21", store="ハルカゼマート 港南ひばり台店 (fictional)")
    return "01_jp_konbini", page("konbini", body, bg="linear-gradient(135deg,#9b7b5a,#7a5b3f)"), exp, (800, 1480)

# ---------------------------------------------------------------- 2 izakaya
def izakaya():
    pax = 4
    items = [
        ("お通し", 400, pax), ("生ビール(中)", 590, 5), ("レモンサワー", 490, 3),
        ("地酒 本醸造 一合", 880, 2), ("ウーロン茶", 350, 1), ("刺身五点盛り合わせ", 1980, 1),
        ("焼鳥五種盛(塩/タレ)", 1280, 1), ("だし巻き玉子", 680, 1), ("真ほっけ開き", 890, 1),
        ("塩茹で枝豆", 380, 1), ("若鶏の唐揚げ", 720, 2), ("自家製ポテトサラダ", 470, 1),
        ("揚げ出し豆腐", 560, 1), ("〆の焼きおにぎり", 320, 4),
    ]
    sub = sum(u * q for _, u, q in items)
    svc = (D(sub) * D("0.10")).to_integral_value(ROUND_FLOOR)
    tax = ((D(sub) + svc) * D("0.10")).to_integral_value(ROUND_FLOOR)
    total = sub + int(svc) + int(tax)
    rows = []
    for name, u, q in items:
        rows.append(f'<div class="row"><span class="l">{esc(name)}</span><span style="width:5.5em" class="r">{yen(u)}</span>'
                    f'<span style="width:2.5em" class="r">{q}</span><span style="width:6em" class="r">{yen(u*q)}</span></div>')
    body = f"""
<div class="paper" style="width:720px;transform:rotate(0.4deg)">
  <div class="c" style="font-size:16px;letter-spacing:8px">炉端と地酒</div>
  <div class="c logo" style="font-size:40px;font-family:'Hiragino Mincho ProN',serif">炉端酒場 いさりび</div>
  <div class="c b">星見町駅前店</div>
  <div class="c sm">架空府ほしみ市星見町1-2-3 ほしみビル2F</div>
  <div class="c sm">TEL 000-000-0000　営業 17:00〜24:00</div>
  <div class="c sm">登録番号 T0000000000001</div>
  <div class="hr2"></div>
  <div class="c b" style="font-size:24px;letter-spacing:8px">御会計伝票</div>
  <div class="row"><span>2026/11/21(土) 20:15</span><span>卓番 12</span></div>
  <div class="row"><span>伝票No. 000873</span><span>人数 {pax}名</span></div>
  <div class="row"><span>担当: 0021 ヤマセ</span><span>POS 01</span></div>
  <div class="hr"></div>
  <div class="row sm b"><span class="l">品名</span><span style="width:5.5em" class="r">単価</span><span style="width:2.5em" class="r">数</span><span style="width:6em" class="r">金額</span></div>
  <div class="hr"></div>
  {''.join(rows)}
  <div class="hr"></div>
  <div class="row"><span>小計</span><span>{yen(sub)}</span></div>
  <div class="row"><span>サービス料 (10%)</span><span>{yen(int(svc))}</span></div>
  <div class="row"><span>消費税 (10% 外税)</span><span>{yen(int(tax))}</span></div>
  <div class="row ind sm"><span>(10%対象 {yen(sub+int(svc))})</span><span></span></div>
  <div class="hr2"></div>
  <div class="row huge"><span>合計</span><span>{yen(total)}</span></div>
  <div class="hr"></div>
  <div class="row"><span>クレジット (VISA)</span><span>{yen(total)}</span></div>
  <div class="row sm"><span>カード番号 ************4402</span><span>一括</span></div>
  <div class="hr"></div>
  <div class="sm">※サービス料・消費税は1円未満切り捨て</div>
  <div class="sm">※お通しはお一人様{yen(400)}を頂戴しております</div>
  <div class="c" style="margin-top:12px">またのお越しをお待ちしております</div>
  {barcode(54, 44)}
</div>"""
    exp = dict(file="02_jp_izakaya.png", currency="JPY", subtotal=str(sub), discount="0",
               service_charge=str(int(svc)), tax=str(int(tax)), tax_included=False, total=str(total),
               date="2026-11-21", store="炉端酒場 いさりび 星見町駅前店 (fictional)")
    return "02_jp_izakaya", page("izakaya", body, bg="linear-gradient(160deg,#3d2b1f,#5b4130)"), exp, (860, 1440)

# ---------------------------------------------------------------- 3 drugstore
def drugstore():
    taxable = [("不織布マスク 30枚入", 748, 1, False), ("救急絆創膏 Mサイズ", 418, 1, False),
               ("はちみつのど飴 袋", 216, 1, True)]
    free = [("薬用化粧水 しっとり 500ml", 1280, 2), ("UVカット ジェル SPF50+", 1580, 3),
            ("クール目薬 15ml", 980, 4), ("保湿フェイスマスク 30枚", 1690, 2),
            ("胃腸薬 錠剤 120錠", 1480, 1), ("蒸気ホットアイマスク 12枚", 1180, 2)]
    coupon = 1000
    tx10 = sum(u * q for _, u, q, r in taxable if not r)
    tx8 = sum(u * q for _, u, q, r in taxable if r)
    tax10 = int((D(tx10) * 10 / 110).to_integral_value(ROUND_FLOOR))
    tax8 = int((D(tx8) * 8 / 108).to_integral_value(ROUND_FLOOR))
    free_gross = sum(u * q for _, u, q in free)
    free_net = free_gross - coupon
    taxable_total = tx10 + tx8
    total = free_net + taxable_total
    rows_t = []
    for name, u, q, r in taxable:
        rows_t.append(item_row(name, yen(u * q), "※" if r else "　"))
    rows_f = []
    for name, u, q in free:
        rows_f.append(item_row(name, ""))
        rows_f.append(f'<div class="row ind"><span>@{yen(u)} × {q}</span><span>{yen(u*q)}</span></div>')
    stamp = """<div style="position:absolute;left:44px;bottom:40px;transform:rotate(-14deg);
      border:4px solid rgba(200,30,40,.78);color:rgba(200,30,40,.78);border-radius:50%;
      width:150px;height:150px;display:flex;flex-direction:column;align-items:center;justify-content:center;
      font-weight:900;font-family:'Hiragino Mincho ProN',serif;box-shadow:inset 0 0 0 4px rgba(246,244,238,1),inset 0 0 0 7px rgba(200,30,40,.7)">
      <div style="font-size:44px;letter-spacing:4px">免税</div><div style="font-size:15px">TAX FREE</div></div>"""
    body = f"""
<div style="padding:30px;transform:rotate(-1.1deg)">
<div class="paper" style="width:700px">
  <div class="c logo" style="font-size:36px">✚ くすりのミナトヤ</div>
  <div class="c b">MINATOYA DRUG 天満橋北店</div>
  <div class="c sm">架空府みなと区天満橋北2-7-9</div>
  <div class="c sm">TEL 000-111-2222　登録番号 T0000000000002</div>
  <div class="c sm">Tax-Free Shop / 免税店 許可番号 0000-00</div>
  <div class="hr"></div>
  <div class="row"><span>2026年11月22日(日) 15:03</span><span>レジ 05</span></div>
  <div class="row"><span>レシートNo. 3391</span><span>担当 112</span></div>
  <div class="hr2"></div>
  <div class="b">【課税対象商品 / Taxable】</div>
  {''.join(rows_t)}
  <div class="row"><span>課税小計</span><span>{yen(taxable_total)}</span></div>
  <div class="row ind sm"><span>(10%対象 {yen(tx10)} 内消費税 {yen(tax10)})</span><span></span></div>
  <div class="row ind sm"><span>(8%対象 {yen(tx8)} 内消費税 {yen(tax8)})</span><span></span></div>
  <div class="hr"></div>
  <div class="b">【免税対象商品 / Tax-free (消耗品)】</div>
  {''.join(rows_f)}
  <div class="row"><span>免税小計 (税抜)</span><span>{yen(free_gross)}</span></div>
  <div class="row"><span>割引 アプリクーポン</span><span>-{yen(coupon)}</span></div>
  <div class="row ind sm"><span>(¥10,000以上 ¥1,000OFF No.CP-8821)</span><span></span></div>
  <div class="row"><span>免税対象額</span><span>{yen(free_net)}</span></div>
  <div class="row ind sm"><span>免税額(消費税相当 10%)</span><span>{yen(free_net//10)}</span></div>
  <div class="hr2"></div>
  <div class="row huge"><span>合計</span><span>{yen(total)}</span></div>
  <div class="row"><span>クレジット</span><span>{yen(total)}</span></div>
  <div class="hr"></div>
  <div class="sm">※印は軽減税率(8%)対象</div>
  <div class="sm">免税品は出国まで開封しないでください。</div>
  <div class="sm">Please do not open tax-free items until departure.</div>
  <div class="sm">パスポート No. TW*****21 / 確認済</div>
  {barcode(60, 50)}
  <div class="c sm">1122-05-3391</div>
  {stamp}
</div></div>"""
    exp = dict(file="03_jp_drugstore_taxfree.png", currency="JPY", subtotal=str(free_gross + taxable_total),
               discount=str(coupon), service_charge="0", tax=str(tax10 + tax8), tax_included=True,
               total=str(total), date="2026-11-22", store="くすりのミナトヤ 天満橋北店 (fictional)")
    css = ".paper{box-shadow:22px 26px 34px rgba(0,0,0,.45),0 2px 4px rgba(0,0,0,.3)}"
    return "03_jp_drugstore_taxfree", page("drugstore", body, css,
        bg="radial-gradient(circle at 40% 30%,#d9d4cc,#a9a39a)"), exp, (860, 1580)

# ---------------------------------------------------------------- 4 taiwan
def taiwan():
    items = [("三杯雞", 380, 1), ("蒼蠅頭", 220, 1), ("炒水蓮", 180, 1), ("菜脯蛋", 160, 1),
             ("紅燒獅子頭", 320, 1), ("鳳梨蝦球", 360, 1), ("白飯", 15, 4), ("罐裝啤酒", 90, 3),
             ("古早味冬瓜茶", 45, 2)]
    sub = sum(u * q for _, u, q in items)
    svc = int((D(sub) * D("0.10")).to_integral_value(ROUND_HALF_UP))
    total = sub + svc
    rows = "".join(f'<div class="row"><span class="l">{esc(n)}</span><span style="width:7em" class="r">{u} x{q}</span>'
                   f'<span style="width:5em" class="r">{u*q}TX</span></div>' for n, u, q in items)
    body = f"""
<div class="paper" style="width:600px;transform:rotate(0.8deg);font-family:'Menlo','PingFang TC','Heiti TC',monospace">
  <div class="c logo" style="font-size:30px">山嵐小館</div>
  <div class="c b" style="font-size:30px;letter-spacing:3px">電子發票證明聯</div>
  <div class="c b" style="font-size:28px">115年11-12月</div>
  <div class="c b" style="font-size:30px;letter-spacing:2px">QZ-48213907</div>
  <div style="margin-top:6px">2026-12-14 19:28:51</div>
  <div class="row"><span>隨機碼 7316</span><span>總計 {total}</span></div>
  <div class="row"><span>賣方 12345678</span><span></span></div>
  {barcode(58, 46)}
  <div style="display:flex;justify-content:center;gap:28px">{qr(25,5)}{qr(25,5)}</div>
  <div class="c sm">退貨時請攜帶電子發票證明聯</div>
  <div style="border-top:2px dashed #555;margin:20px -34px 18px"></div>
  <div class="c b" style="font-size:24px">交易明細</div>
  <div class="c sm">山嵐小館股份有限公司(虛構)　統一編號 12345678</div>
  <div class="c sm">虛構市青田區山嵐路 88 號　電話 (00) 0000-0000</div>
  <div class="row sm"><span>桌號 A7　人數 4</span><span>收銀機 01</span></div>
  <div class="row sm"><span>單號 20261214-0093</span><span>服務員 05</span></div>
  <div class="hr"></div>
  {rows}
  <div class="hr"></div>
  <div class="row"><span>小計</span><span>{sub}</span></div>
  <div class="row"><span>服務費 10%</span><span>{svc}</span></div>
  <div class="row huge"><span>總計</span><span>NT${total:,}</span></div>
  <div class="row"><span>信用卡</span><span>{total}</span></div>
  <div class="sm" style="margin-top:6px">TX：應稅（營業稅內含）</div>
  <div class="c sm" style="margin-top:8px">謝謝光臨 歡迎再來</div>
</div>"""
    exp = dict(file="04_tw_einvoice_restaurant.png", currency="TWD", subtotal=str(sub), discount="0",
               service_charge=str(svc), tax=None, tax_included=True, total=str(total),
               date="2026-12-14", store="山嵐小館 (fictional)")
    return "04_tw_einvoice_restaurant", page("tw", body, bg="linear-gradient(120deg,#c9c3b8,#e4dfd6)"), exp, (720, 1360)

# ---------------------------------------------------------------- 5 malaysia
def malaysia():
    items = [("Nasi Lemak Ayam Goreng", "15.90", 2), ("Char Kuey Teow Basah", "13.50", 1),
             ("Roti Canai", "2.20", 3), ("Satay Ayam (10 cucuk)", "18.00", 1),
             ("Mee Goreng Mamak", "11.90", 1), ("Teh Tarik", "3.50", 3), ("Kopi O Ais", "3.20", 1),
             ("Ais Kacang", "8.80", 1), ("Air Sirap Bandung", "4.80", 2)]
    c = D("0.01")
    sub = sum(D(u) * q for _, u, q in items)
    sc = (sub * D("0.10")).quantize(c, ROUND_HALF_UP)
    sst = ((sub + sc) * D("0.06")).quantize(c, ROUND_HALF_UP)
    gross = sub + sc + sst
    total = (gross / D("0.05")).quantize(D("1"), ROUND_HALF_UP) * D("0.05")
    adj = total - gross
    rows = "".join(f'<div class="row"><span style="width:2em">{q}</span><span class="l">{esc(n)}</span>'
                   f'<span style="width:4.5em" class="r">{D(u)*q:.2f}</span></div>' for n, u, q in items)
    body = f"""
<div style="filter:blur(0.7px) contrast(1.05) brightness(0.97);transform:rotate(1.5deg);padding:30px">
<div class="paper" style="width:640px;font-size:20px">
  <div class="c logo" style="font-size:32px">RESTORAN TERATAI SENJA</div>
  <div class="c sm">(Fictional Sdn. Bhd. 000000-X)</div>
  <div class="c sm">No. 12, Jalan Teratai 3/7, Taman Senja,</div>
  <div class="c sm">00000 Bandar Khayalan, Selangor</div>
  <div class="c sm">Tel: 00-0000 0000</div>
  <div class="c sm">SST Reg No: X00-0000-00000000</div>
  <div class="hr"></div>
  <div class="c b" style="font-size:24px">TAX INVOICE</div>
  <div class="row"><span>Inv No: TS-261005-0147</span><span>Table: 08</span></div>
  <div class="row"><span>Date: 05/10/2026 13:07</span><span>Pax: 3</span></div>
  <div class="row"><span>Cashier: AINA</span><span>POS: T1</span></div>
  <div class="hr"></div>
  <div class="row sm b"><span style="width:2em">Qty</span><span class="l">Description</span><span style="width:4.5em" class="r">RM</span></div>
  {rows}
  <div class="hr"></div>
  <div class="row"><span>Subtotal</span><span>{sub:.2f}</span></div>
  <div class="row"><span>Service Charge 10%</span><span>{sc:.2f}</span></div>
  <div class="row"><span>SST 6%</span><span>{sst:.2f}</span></div>
  <div class="row"><span>Rounding Adj</span><span>{adj:.2f}</span></div>
  <div class="hr2"></div>
  <div class="row huge"><span>TOTAL</span><span>RM {total:.2f}</span></div>
  <div class="row"><span>DuitNow QR</span><span>{total:.2f}</span></div>
  <div class="hr"></div>
  <div class="c sm">SST 6% charged on subtotal + service charge</div>
  <div class="c sm">Terima kasih! Sila datang lagi.</div>
  <div class="c sm">Thank you, please come again</div>
  {barcode(50, 40)}
</div></div>"""
    exp = dict(file="05_my_restaurant_sst.png", currency="MYR", subtotal=f"{sub:.2f}", discount="0.00",
               service_charge=f"{sc:.2f}", tax=f"{sst:.2f}", tax_included=False, total=f"{total:.2f}",
               date="2026-10-05", store="Restoran Teratai Senja (fictional)")
    return "05_my_restaurant_sst", page("my", body, bg="linear-gradient(200deg,#4a5a52,#2c3631)"), exp, (800, 1260)

def main():
    expected = []
    only = sys.argv[1:]
    for fn in (konbini, izakaya, drugstore, taiwan, malaysia):
        name, html, exp, (w, h) = fn()
        expected.append(exp)
        if only and name[:2] not in only:
            continue
        src = SRC / f"{name}.html"
        src.write_text(html, encoding="utf-8")
        out = OUT / f"{name}.png"
        subprocess.run([CHROME, "--headless=new", f"--screenshot={out}", f"--window-size={w},{h}",
                        "--hide-scrollbars", "--force-device-scale-factor=1", src.as_uri()],
                       check=True, capture_output=True)
        print("rendered", out.name)
    (OUT / "expected.json").write_text(json.dumps(expected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(expected, ensure_ascii=False, indent=1))

main()
