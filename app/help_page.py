"""說明網頁（GET /help，SPEC §7.3a）：給所有群組的成員與群組管理者查的完整手冊。

- 內容唯一來源：app/static/help/index.html（手寫 HTML）＋ help.js（純前端搜尋）。聊天裡只留一張「怎麼用」卡，
  卡上〔📖 完整說明〕開這頁；章節 anchor 固定（ANCHORS），別的卡要直接跳到某章就用 help_url(settings, "admin")。
- 公開、靜態、不用登入：不含任何帳務或個人資料、不載入第三方資源（CSP 只准同網域 script）。
- 對外網址要 PUBLIC_BASE_URL（LIFF 連結是 liff.line.me，不能拿來開一般網頁）；沒設定 → help_url() 回 None，
  聊天裡的說明退回多張說明卡（flex.help_message）。
- 頁面裡的固定指令用 <kbd>（router 一定認得），回覆記帳訊息用的寫法用 <kbd class="reply">（quote_form 認得），
  口語例子用 <q>；tests/test_help_page.py 逐一核對，避免說明跟程式走鐘。
"""

from __future__ import annotations

from pathlib import Path

from .config import Settings

HELP_DIR = Path(__file__).resolve().parent / "static" / "help"
ANCHORS = ("start", "record", "edit", "settle", "members", "faq", "admin")

# 內容不含個人資料、只在部署時改：短時間快取（5 分鐘）就好，部署後最慢 5 分鐘看到新版
HEADERS = {
    "Cache-Control": "public, max-age=300",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


def help_url(settings: Settings, anchor: str | None = None) -> str | None:
    """說明網頁的完整網址；沒設定 PUBLIC_BASE_URL → None（呼叫端退回多張說明卡）。"""
    base = (settings.public_base_url or "").rstrip("/")
    if not base:
        return None
    if anchor is not None and anchor not in ANCHORS:
        raise ValueError(f"說明網頁沒有這一章：{anchor}")
    return f"{base}/help" + (f"#{anchor}" if anchor else "")


def render(settings: Settings) -> str:
    """頁面 HTML：只代換跟 .env 有關的數字（回找圖片幾分鐘、一次最多幾張），其他都是固定內容。"""
    html = (HELP_DIR / "index.html").read_text(encoding="utf-8")
    return (html.replace("{{LOOKBACK}}", str(int(settings.image_lookback_min)))
            .replace("{{MAX_IMAGES}}", str(int(settings.max_images_per_request))))


def script() -> str:
    return (HELP_DIR / "help.js").read_text(encoding="utf-8")
