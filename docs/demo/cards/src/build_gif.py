#!/usr/bin/env python3
"""README 示範動畫：群組聊天一則一則出現（收據 → 記帳卡 → 隔天結算），輸出 GIF。

    python3 docs/demo/cards/src/build_gif.py

1. 讀 build_cards.py 已存好的 docs/demo/cards/json/*.json（bot 實際輸出的 Flex 訊息），不重跑 bot
2. 用 build_cards.py 同一套聊天畫面（me_photo／me_text／bot_messages）排成手機比例的畫面，
   每一格多一則訊息；新訊息從下方出現、舊的往上推
3. 本機 Chrome headless 逐格截圖；ffmpeg palettegen／paletteuse 合成 docs/demo/cards/demo.gif

只用標準函式庫；需要 Google Chrome 與 ffmpeg（找不到 ffmpeg 時用 /opt/homebrew/bin/ffmpeg）。
不是手機截圖：卡片是 Flex JSON 重繪，畫面下方有註記。JSON 有更新就先跑 build_cards.py。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from build_cards import (BOT, CARDS, CHROME, JSON_DIR, NOTE, PAGE_CSS, bot_row, esc,  # noqa: E402
                         me_photo, me_text, bot_messages)
from render_flex import CSS, SHRINK_JS  # noqa: E402

OUT = CARDS / "demo.gif"
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
W, H = 400, 760            # 手機畫面（CSS px）
SCALE = 2                  # 截圖解析度；GIF 再縮到 OUT_W，字比較銳利
OUT_W = 440
GROUP_TITLE = "日本旅行（4）"

PHONE_CSS = f"""
html,body{{margin:0;width:{W}px;height:{H}px;overflow:hidden;background:#e9edf2}}
.phone{{display:flex;flex-direction:column;height:{H}px}}
.top{{flex:none;height:44px;display:flex;align-items:center;justify-content:center;background:#3d5a80;
  color:#fff;font-size:15px;font-weight:600}}
.screen{{flex:1;min-height:0;overflow:hidden;display:flex;flex-direction:column;justify-content:flex-end}}
.screen .chat{{padding:12px 14px 10px}}
.typing{{letter-spacing:3px;color:#8a929c;font-weight:700}}
.note{{flex:none;padding:6px 14px 8px;background:#e9edf2}}
"""


def frame_html(body: str) -> str:
    return (f'<!DOCTYPE html><html><head><meta charset="utf-8"><style>{CSS}{PAGE_CSS}{PHONE_CSS}</style></head>'
            f'<body><div class="phone"><div class="top">{esc(GROUP_TITLE)}</div>'
            f'<div class="screen"><div class="chat">{body}</div></div>'
            f'<div class="note">{esc(NOTE)}</div></div>{SHRINK_JS}</body></html>')


def typing(time: str) -> str:
    return bot_row('<div class="bubble typing">•••</div>', time)


def frames() -> list[tuple[str, float]]:
    """(聊天內容 HTML, 停留秒數)，每格是上一格再多一則。"""
    msgs = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in JSON_DIR.glob("*.json")}
    receipt = (CARDS.parent / "receipts" / "02_jp_izakaya.jpg").as_uri()
    entry, settle = msgs["entry_izakaya"], msgs["settle"]
    settle_card = [m for m in settle if m["type"] == "flex"]
    settle_rest = [m for m in settle if m["type"] != "flex"]

    day1 = '<div class="sep">11/21（六）</div>'
    photo = me_photo(receipt, "21:40")
    ask = me_text(f"@{BOT} 全部分", "21:41", receipt)
    card = bot_messages(entry, "21:41", 260)
    # 結算卡是整趟 6 筆算出來的：標出中間省略的 5 筆，免得看起來跟上面那 1 筆對不上
    day2 = '<div class="sep">⋯ 這趟又記了 5 筆（藥妝店等）⋯</div><div class="sep">11/22（日）</div>'
    settle_ask = me_text(f"@{BOT} 結算", "10:05")
    settle1 = bot_messages(settle_card, "10:05", 290)
    settle2 = bot_messages(settle_rest, "10:05", 290)

    return [
        (day1, 0.8),
        (day1 + photo, 1.5),
        (day1 + photo + ask, 1.6),
        (day1 + photo + ask + typing("21:41"), 0.7),
        (day1 + photo + ask + card, 4.0),
        (day1 + photo + ask + card + day2 + settle_ask, 1.6),
        (day1 + photo + ask + card + day2 + settle_ask + typing("10:05"), 0.7),
        (day1 + photo + ask + card + day2 + settle_ask + settle1, 4.0),
        (day1 + photo + ask + card + day2 + settle_ask + settle1 + settle2, 5.5),
    ]


def shoot(html_text: str, png: Path) -> None:
    src = png.with_suffix(".html")
    src.write_text(html_text, encoding="utf-8")
    subprocess.run([CHROME, "--headless=new", "--hide-scrollbars", "--disable-gpu", "--no-first-run",
                    f"--force-device-scale-factor={SCALE}", "--virtual-time-budget=2000",
                    f"--window-size={W},{H}", f"--screenshot={png}", src.as_uri()],
                   capture_output=True, check=True)


def main() -> int:
    seq = frames()
    with tempfile.TemporaryDirectory(prefix="demo-gif-") as t:
        tmp = Path(t)
        lines = []
        for i, (body, sec) in enumerate(seq):
            png = tmp / f"f{i:02d}.png"
            shoot(frame_html(body), png)
            lines += [f"file '{png}'", f"duration {sec}"]
        lines.append(f"file '{png}'")          # concat 規定：最後一格再列一次，duration 才會生效
        listing = tmp / "frames.txt"
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
        vf = (f"scale={OUT_W}:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128:stats_mode=full[p];"
              f"[b][p]paletteuse=dither=bayer:bayer_scale=4")
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                        "-vf", vf, "-fps_mode", "vfr", "-loop", "0", str(OUT)], check=True)
    total = sum(s for _, s in seq)
    print(f"  {OUT.relative_to(CARDS.parents[2])}：{OUT.stat().st_size // 1024} KB，"
          f"{len(seq)} 格，{total:.1f} 秒一輪")
    return 0


if __name__ == "__main__":
    sys.exit(main())
