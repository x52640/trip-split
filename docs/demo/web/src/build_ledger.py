#!/usr/bin/env python3
"""README 示範圖：網頁帳本（LIFF 帳本頁）本機預覽截圖，資料跟結算卡同一段四人日本旅行。

    .venv/bin/python docs/demo/web/src/build_ledger.py

1. docs/demo/cards/src/demo_trip.py 把事件送進 bot 真正的處理流程，帳本寫進暫存資料夾的 SQLite
2. 用 scripts/ledger_preview.py 同一套方式起本機伺服器：create_app(ledger_dev=True) 不載入 LIFF SDK、
   假 ID token「dev」只認示範的 Remy；只綁 127.0.0.1，結束就刪暫存資料
3. Chrome headless 開帳本頁截圖。截圖用的頁面在 HTML 結尾多插一段小程式（只在這支腳本的伺服器裡）：
   等資料載入 → 切到指定分頁 → 加上「本機預覽（範例資料）」註記 → 量高度
"""

from __future__ import annotations

import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
WEB = HERE.parent
sys.path.insert(0, str(WEB.parent / "cards" / "src"))

import demo_trip  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
NOTE = "網頁帳本本機預覽（範例資料）"
SCALE = 2
# 截圖寬度（CSS px）：總覽用手機寬度；推演表（每人一欄、TWD 有小數）在 400px 時第一欄會被擠成一字一行，
# 用平板寬度截。桌面 Chrome 視窗有最小寬度，所以帳本頁放在指定寬度的 iframe 裡截。

FRAME = """<!DOCTYPE html><html><head><meta charset="utf-8"></head><body style="margin:0;width:%dpx">
<iframe id="f" src="/liff/ledger?t=%s&demo_tab=%s" style="border:0;width:%dpx;height:900px;display:block"></iframe>
<script>
(function poll() {
  var f = document.getElementById("f"), d = f.contentDocument, h = d && d.body && d.body.dataset.h;
  if (!h) { setTimeout(poll, 50); return; }
  f.style.height = h + "px"; document.body.dataset.h = h;
})();
</script></body></html>"""
SHOTS = {"ledger": ("overview", 400), "ledger_settle": ("matrix", 600)}

INJECT = """
<script>
(function () {
  var tab = %r;
  function ready() { var s = document.getElementById("status"); return s && s.hidden; }
  function go() {
    if (!ready()) { setTimeout(go, 50); return; }
    var b = document.querySelector('#tabs button[data-tab="' + tab + '"]'); if (b) b.click();
    var n = document.createElement("div");
    n.textContent = %r;
    n.style.cssText = "text-align:center;font-size:12px;color:#8c8c8c;padding:0 0 16px";
    document.body.append(n);
    var m = document.querySelector("main"); if (m) m.style.paddingBottom = "8px";
    setTimeout(function () { document.body.dataset.h = Math.ceil(document.body.getBoundingClientRect().height); }, 100);
  }
  go();
})();
</script>
"""


class DevVerifier:
    """同 scripts/ledger_preview.py：只認假 ID token「dev」。"""

    def __init__(self, user_id: str):
        self.user_id = user_id

    async def __call__(self, id_token: str) -> str:
        from app import liff
        if id_token != "dev":
            raise liff.VerifyError("dev only")
        return self.user_id


def with_demo_tab(app):
    """GET /liff/ledger?…&demo_tab=X：在頁尾插入 INJECT（切分頁、註記、量高度）。其他請求原樣轉交。"""
    async def wrapped(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/demo/frame":       # 截圖外框（iframe 固定手機寬度）
            q = parse_qs(scope.get("query_string", b"").decode())
            w = int(q["w"][0])
            body = (FRAME % (w, q["t"][0], q["tab"][0], w)).encode()
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"text/html; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        if scope["type"] != "http" or scope["path"] != "/liff/ledger":
            return await app(scope, receive, send)
        tab = parse_qs(scope.get("query_string", b"").decode()).get("demo_tab", [None])[0]
        if tab is None:
            return await app(scope, receive, send)
        start, chunks = {}, []

        async def capture(msg):
            if msg["type"] == "http.response.start":
                start.update(msg)
            else:
                chunks.append(msg.get("body", b""))
                if not msg.get("more_body"):
                    body = b"".join(chunks).replace(b"</body>", (INJECT % (tab, NOTE)).encode() + b"</body>")
                    headers = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"]
                    headers.append((b"content-length", str(len(body)).encode()))
                    await send({**start, "headers": headers})
                    await send({"type": "http.response.body", "body": body})
        await app(scope, receive, capture)
    return wrapped


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def shoot(url: str, width: int, out: Path, tmp: Path) -> None:
    common = [CHROME, "--headless=new", "--hide-scrollbars", "--disable-gpu", "--no-first-run",
              f"--force-device-scale-factor={SCALE}", "--virtual-time-budget=4000"]
    height = 0
    for _ in range(3):
        dom = subprocess.run([*common, f"--window-size={width},1200", "--dump-dom", url],
                             capture_output=True, text=True, check=True).stdout
        if m := re.search(r'data-h="(\d+)"', dom):
            height = int(m[1])
            break
    if not height:
        raise SystemExit(f"{out.name}：頁面沒載入完成（看不到 data-h）")
    png = tmp / (out.stem + ".png")
    subprocess.run([*common, f"--window-size={width},{height}", f"--screenshot={png}", url],
                   capture_output=True, check=True)
    jpg = tmp / (out.stem + ".jpg")
    subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "85", str(png), "--out", str(jpg)],
                   capture_output=True, check=True)
    keep = jpg if jpg.stat().st_size < png.stat().st_size * 0.8 else png      # 留比較小的格式
    dest = out.with_suffix(keep.suffix)
    out.with_suffix(".png" if keep is jpg else ".jpg").unlink(missing_ok=True)
    dest.write_bytes(keep.read_bytes())
    print(f"  {dest.relative_to(WEB.parents[2])}：{dest.stat().st_size // 1024} KB"
          f"（JPG {jpg.stat().st_size // 1024} KB／PNG {png.stat().st_size // 1024} KB）")


def main() -> int:
    import uvicorn

    from app import liff
    from app.main import create_app
    from tests.conftest import GROUP

    with tempfile.TemporaryDirectory(prefix="demo-ledger-") as t:
        tmp = Path(t)
        print("跑 bot 處理流程：")
        settings = demo_trip.run(tmp / "data")["settings"]
        app = create_app(settings, start_worker=False, liff_verifier=DevVerifier(demo_trip.ADMIN), ledger_dev=True)
        port = free_port()
        server = uvicorn.Server(uvicorn.Config(with_demo_tab(app), host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        while not server.started:
            time.sleep(0.05)
        token = liff.make_token(settings, GROUP, purpose="ledger")
        print("截圖：")
        try:
            for name, (tab, width) in SHOTS.items():
                shoot(f"http://127.0.0.1:{port}/demo/frame?t={token}&tab={tab}&w={width}", width, WEB / f"{name}.jpg",
                      tmp)
        finally:
            server.should_exit = True
            th.join(5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
