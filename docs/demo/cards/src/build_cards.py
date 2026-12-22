#!/usr/bin/env python3
"""README 示範圖：bot 實際輸出的 Flex JSON → 重繪成聊天畫面 → 截圖成 JPG。

    .venv/bin/python docs/demo/cards/src/build_cards.py

1. demo_trip.run()：事件送進 bot 真正的處理流程（假 LINE、假模型），收集回覆的 Flex 訊息
2. 存成 docs/demo/cards/json/*.json（就是 bot 送給 LINE reply API 的 messages 陣列）
3. render_flex.py 畫成 HTML；本機 Chrome headless 截圖；sips 轉 JPG

不是手機截圖：沒有 LINE 的介面、logo；圖裡有註記。需要 macOS（sips）與 Google Chrome。
"""

from __future__ import annotations

import html
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import demo_trip  # noqa: E402
from render_flex import CSS, SHRINK_JS, render_message  # noqa: E402

CARDS = HERE.parent
JSON_DIR = CARDS / "json"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
NOTE = "卡片由 bot 實際輸出的 Flex JSON 重繪，非手機截圖"
NAMES = dict(demo_trip.PEOPLE)
BOT = demo_trip.BOT_NAME
SCALE = 2

PAGE_CSS = """
html,body{margin:0;background:#e9edf2}
body{font-family:-apple-system,"PingFang TC","Hiragino Sans","Noto Sans CJK TC","Helvetica Neue",sans-serif;color:#111}
.wrap{display:flex;gap:18px;padding:16px 14px 10px;align-items:flex-start}
.chat{display:flex;flex-direction:column;gap:12px;box-sizing:border-box}
.cap{font-size:13px;font-weight:600;color:#55606e;padding:0 2px 2px}
.row{display:flex;gap:8px;align-items:flex-end}
.row.me{justify-content:flex-end}
.avatar{width:34px;height:34px;border-radius:50%;background:#3d5a80;color:#fff;font-size:12px;font-weight:700;
  display:flex;align-items:center;justify-content:center;flex:none;align-self:flex-start}
.botcol{display:flex;flex-direction:column;gap:4px;min-width:0}
.name{font-size:11px;color:#66707c}
.time{font-size:10px;color:#8a929c;flex:none}
.bubble{border-radius:16px;padding:8px 12px;font-size:14px;line-height:1.45;max-width:260px;white-space:pre-wrap;
  word-break:break-word}
.me .bubble{background:#cfe0ff}
.bot .bubble{background:#fff}
.mention{color:#2f6fed;font-weight:600}
.photo{width:150px;border-radius:12px;display:block;box-shadow:0 1px 2px rgba(0,0,0,.08)}
.quote{display:flex;gap:6px;align-items:center;font-size:11px;color:#55606e;border-left:2px solid #8aa6d6;
  padding-left:6px;margin-bottom:6px}
.quote img{width:26px;height:34px;object-fit:cover;border-radius:3px}
.chips{display:flex;gap:6px;justify-content:flex-start;padding-left:42px;flex-wrap:wrap}
.chip{border:1px solid #b9c3cf;background:#fff;border-radius:16px;padding:5px 11px;font-size:12px;color:#333}
.chiplabel{font-size:10px;color:#8a929c;padding-left:42px;margin-bottom:-8px}
.sep{text-align:center;font-size:11px;color:#8a929c}
.note{font-size:11px;color:#6b7480;text-align:center;padding:4px 14px 12px}
"""


def esc(s: str) -> str:
    return html.escape(s)


def me_text(text: str, time: str, quote_img: str | None = None) -> str:
    q = f'<div class="quote"><img src="{quote_img}"><span>回覆 照片</span></div>' if quote_img else ""
    return f'<div class="row me"><span class="time">{time}</span><div class="bubble">{q}{esc(text)}</div></div>'


def me_photo(src: str, time: str) -> str:
    return f'<div class="row me"><span class="time">{time}</span><img class="photo" src="{src}"></div>'


def bot_row(inner: str, time: str) -> str:
    return (f'<div class="row bot"><div class="avatar">{BOT[:2]}</div><div class="botcol">'
            f'<div class="name">{BOT}（bot）</div><div class="row">{inner}<span class="time">{time}</span></div>'
            f'</div></div>')


def bot_messages(msgs: list[dict], time: str, card_max: int) -> str:
    """bot 一次回覆的 messages：flex → 重繪卡片；text／textV2 → 文字泡泡（{m1} 換成 @名字）；quick reply → 按鈕列。"""
    out = []
    for m in msgs:
        if m["type"] == "flex":
            out.append(bot_row(render_message(m, card_max), time))
        elif m["type"] in ("text", "textV2"):
            text = esc(m["text"])
            for key, sub in (m.get("substitution") or {}).items():
                uid = (sub.get("mentionee") or {}).get("userId")
                text = text.replace("{" + key + "}", f'<span class="mention">@{esc(NAMES.get(uid, "?"))}</span>')
            out.append(bot_row(f'<div class="bubble">{text}</div>', time))
    quick = (msgs[-1].get("quickReply") or {}).get("items") if msgs else None
    if quick:
        out.append('<div class="chiplabel">快速回覆按鈕</div>')
        out.append('<div class="chips">' + "".join(
            f'<span class="chip">{esc(q["action"]["label"])}</span>' for q in quick) + "</div>")
    return "".join(out)


def page(columns: list[tuple[str | None, str]], col_w: int) -> str:
    cols = "".join(f'<div class="chat" style="width:{col_w}px">'
                   + (f'<div class="cap">{esc(cap)}</div>' if cap else "") + body + "</div>"
                   for cap, body in columns)
    width = col_w * len(columns) + 18 * (len(columns) - 1) + 28
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><style>{CSS}{PAGE_CSS}</style></head>'
            f'<body style="width:{width}px"><div class="wrap">{cols}</div><div class="note">{esc(NOTE)}</div>'
            f'{SHRINK_JS}<script>window.addEventListener("load",function(){{document.body.dataset.h='
            f'Math.ceil(document.body.getBoundingClientRect().height);}});</script></body></html>'), width


def shoot(html_text: str, width: int, out: Path, tmp: Path) -> None:
    src = tmp / (out.stem + ".html")
    src.write_text(html_text, encoding="utf-8")
    url = src.as_uri()
    common = [CHROME, "--headless=new", "--hide-scrollbars", "--disable-gpu", "--no-first-run",
              f"--force-device-scale-factor={SCALE}", "--virtual-time-budget=2000"]
    dom = subprocess.run([*common, f"--window-size={width},3000", "--dump-dom", url],
                         capture_output=True, text=True, check=True).stdout
    height = int(re.search(r'data-h="(\d+)"', dom)[1])
    png = tmp / (out.stem + ".png")
    subprocess.run([*common, f"--window-size={width},{height}", f"--screenshot={png}", url],
                   capture_output=True, check=True)
    jpg = tmp / out.name
    subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "85", str(png), "--out", str(jpg)],
                   capture_output=True, check=True)
    # 介面圖大多是平塗色塊，PNG 常比 JPG 小：留比較小的那個（另一個格式的舊檔刪掉）
    keep = jpg if jpg.stat().st_size < png.stat().st_size * 0.8 else png
    dest = out.with_suffix(keep.suffix)
    out.with_suffix(".png" if keep is jpg else ".jpg").unlink(missing_ok=True)
    dest.write_bytes(keep.read_bytes())
    print(f"  {dest.relative_to(CARDS.parents[2])}：{dest.stat().st_size // 1024} KB"
          f"（JPG {jpg.stat().st_size // 1024} KB／PNG {png.stat().st_size // 1024} KB）")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="demo-cards-") as t:
        tmp = Path(t)
        print("跑 bot 處理流程：")
        msgs = demo_trip.run(tmp / "data")
        msgs.pop("settings")
        JSON_DIR.mkdir(exist_ok=True)
        for name, m in msgs.items():
            (JSON_DIR / f"{name}.json").write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n",
                                                   encoding="utf-8")
        receipt = (CARDS.parent / "receipts" / "02_jp_izakaya.jpg").as_uri()
        print("截圖：")

        body = (me_photo(receipt, "21:40") + me_text(f"@{BOT} 全部分", "21:41", receipt)
                + bot_messages(msgs["entry_izakaya"], "21:41", 260))
        shoot(*page([(None, body)], 440), CARDS / "receipt_to_card.jpg", tmp)

        body = me_text(f"@{BOT} 結算", "10:05") + bot_messages(msgs["settle"], "10:05", 350)
        shoot(*page([(None, body)], 440), CARDS / "settlement.jpg", tmp)

        left = bot_messages(msgs["setup_country"], "09:00", 300)
        right = me_text(f"@{BOT} 設定", "11:00") + bot_messages(msgs["setup"], "11:00", 300)
        shoot(*page([("第一次設定：bot 用按鈕帶路（① 選國家）", left), ("之後隨時：@ bot「設定」（有設定網頁時）", right)], 380),
              CARDS / "setup.jpg", tmp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
