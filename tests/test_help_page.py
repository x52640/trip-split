"""說明網頁（GET /help）與聊天裡的「怎麼用」卡（2026-12-16）。

- 頁面：200＋header、章節 anchor、沒有外連資源／innerHTML／擁有者專用功能；頁面寫的每個固定指令 router 都認得、
  每個「長按回覆」寫法 quote_form 都認得（說明跟程式不走鐘）；前端搜尋（node）。
- 聊天：有 PUBLIC_BASE_URL → 說明字／模型的「說明」／〔完整說明〕postback／看不懂的指令都回一張卡；
  沒設定 → 退回多張說明卡；自我介紹卡、開始使用卡、快捷選單的〔完整說明〕開網頁；設定沒做完照樣接「還差這一步」。
- 邀請頁有「管理者怎麼設定」連結到 /help#admin。
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from app import commands, flex, help_page, liff
from app.commands import expenses, router
from app.config import Settings
from app.context import Ctx
from app.extractor.base import blank_intent

from .conftest import ADMIN, post_events
from .test_flex import buttons, postback_event, texts, valid
from .test_liff import CHANNEL, LIFF_ID
from .test_quick_mentions import quick

BASE = "https://linebot.example.com"
HELP = f"{BASE}/help"
STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
PAGE = STATIC / "help" / "index.html"
JS = STATIC / "help" / "help.js"


@pytest.fixture
def settings(settings, request):
    name = request.node.name
    s = dataclasses.replace(settings, settle_flex="plain" not in name)
    if "web" in name:
        s = dataclasses.replace(s, public_base_url=BASE)
    if "liff_on" in name:
        s = dataclasses.replace(s, liff_id=LIFF_ID, line_login_channel_id=CHANNEL)
    return s


@pytest.fixture
def ready(bot):
    bot.setup_roster()
    bot.n = 100
    return bot


class Page(HTMLParser):
    """抓出 id、href、src、<kbd>（固定指令）、<kbd class="reply">（長按回覆）。"""

    def __init__(self):
        super().__init__()
        self.ids, self.hrefs, self.srcs, self.tags = set(), [], [], []
        self.cmds, self.replies = [], []
        self.sections: list[str] = []
        self._kbd: tuple[str, list[str]] | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append(tag)
        if "id" in a:
            self.ids.add(a["id"])
        if tag == "section":
            self.sections.append(a.get("id"))
        if "href" in a:
            self.hrefs.append(a["href"])
        if "src" in a:
            self.srcs.append(a["src"])
        if tag == "kbd":
            self._kbd = (a.get("class") or "", [])

    def handle_endtag(self, tag):
        if tag == "kbd" and self._kbd:
            kind, parts = self._kbd
            (self.replies if kind == "reply" else self.cmds).append("".join(parts).strip())
            self._kbd = None

    def handle_data(self, data):
        if self._kbd:
            self._kbd[1].append(data)


def parsed(html: str | None = None) -> Page:
    p = Page()
    p.feed(html if html is not None else PAGE.read_text(encoding="utf-8"))
    return p


# ---- 頁面：路由與 header ----

def test_help_page_served_with_headers(client):
    r = client.get("/help")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "public, max-age=300"
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "{{" not in r.text and "10 分鐘內" in r.text and "最多 3 張" in r.text     # .env 的數字代換好了
    js = client.get("/help.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert js.headers["x-content-type-options"] == "nosniff"


def test_help_page_is_public_and_needs_no_liff(client):
    """沒設定 LIFF、沒設定 PUBLIC_BASE_URL 也照樣提供；不讀資料庫、不用登入。"""
    s = client.app_state.settings
    assert not s.liff_enabled and not s.ledger_enabled and not s.public_base_url
    assert client.get("/help").status_code == 200


@pytest.mark.parametrize("method,path", [("POST", "/help"), ("PUT", "/help"), ("GET", "/help/admin"),
                                         ("GET", "/help.css"), ("POST", "/help.js")])
def test_other_paths_and_methods_404(client, method, path):
    assert client.request(method, path).status_code == 404


# ---- 頁面：內容檢查（防走鐘）----

def test_sections_and_anchors():
    p = parsed()
    assert p.sections == list(help_page.ANCHORS)                     # 章節順序與 id 固定
    toc = [h[1:] for h in p.hrefs if h.startswith("#")]
    assert set(help_page.ANCHORS) <= set(toc)
    assert [h for h in toc if h not in p.ids] == []                  # 頁內連結都指得到


def test_no_external_resources_or_inner_html():
    html = PAGE.read_text(encoding="utf-8")
    js = JS.read_text(encoding="utf-8")
    p = parsed(html)
    assert p.srcs == ["/help.js"]                                     # 只有自己的 script
    assert "link" not in p.tags and "iframe" not in p.tags and "img" not in p.tags
    assert [h for h in p.hrefs if not h.startswith("#")] == []        # 沒有外連
    assert not re.search(r"https?://|//[a-z]|@import|url\(", html)
    for src in (html, js):
        assert "innerHTML" not in src and "outerHTML" not in src and "insertAdjacentHTML" not in src
        assert "localStorage" not in src and "fetch(" not in src and "XMLHttpRequest" not in src


@pytest.mark.parametrize("word", ["後台", "卡片檢查", "給我測試數據", "邀請連結", "ADMIN_USER_IDS", "擁有者後台",
                                  "指派群組管理者", "核准群組管理者", "malay_travel", "linebot.example.com", "Remus", "馬克"])
def test_no_owner_only_or_private_content(word):
    assert word not in PAGE.read_text(encoding="utf-8")


@pytest.mark.parametrize("word", ["天氣卡", "景點", "美食", "行程", "下雨", "旅遊小幫手", "可以聊天"])
def test_no_removed_features(word):
    """天氣、旅遊問答、行程、閒聊已拿掉（2026-12-17）：頁面只在 FAQ 說「我只負責記帳」。"""
    assert word not in PAGE.read_text(encoding="utf-8")


def test_most_used_first_and_admin_folded():
    """最常用的（記一筆、收據、明細、結算）在第一章；管理者放最後、每段都收合。"""
    html = PAGE.read_text(encoding="utf-8")
    start = html[html.index('<section id="start">'):html.index('<section id="record">')]
    for s in ("晚餐 1200 全部分", "長按照片", "明細 今天", "<kbd>結算</kbd>"):
        assert s in start
    admin = html[html.index('<section id="admin">'):html.index("<footer>")]
    assert html.index('<section id="faq">') < html.index('<section id="admin">')
    assert admin.count('<article class="item">') == admin.count('<details class="fold">') >= 4
    assert "我只負責記帳" in html


@pytest.fixture
def routed(monkeypatch, settings):
    """router.run() 的副作用換成記號：只看「認不認得這個指令」（同 test_llm_coverage）。"""
    free = object()
    monkeypatch.setattr(router, "free_text", lambda *a, **k: free)
    monkeypatch.setattr(router, "write", lambda *a, **k: "handled")
    monkeypatch.setattr(router, "respond", lambda *a, **k: "handled")
    monkeypatch.setattr(router, "typed_choice", lambda *a, **k: None)
    monkeypatch.setattr(router, "defers", lambda *a, **k: False)
    monkeypatch.setattr(router, "reject_learned", lambda *a, **k: "handled")
    monkeypatch.setattr(liff, "form_url", lambda *a, **k: "https://liff.line.me/x?t=y")

    def run(text: str):
        return router.run(None, settings, Ctx(group_id="G", event_id="E", user_id="U1", text=text))
    return run, free


def test_every_command_on_page_is_recognized(routed):
    run, free = routed
    cmds = parsed().cmds
    assert len(set(cmds)) >= 30                                       # 有真的抓到
    missed = sorted({c for c in cmds if run(c) is free or run(c) is None})
    assert missed == []


def test_every_reply_form_on_page_is_recognized():
    forms = parsed().replies
    assert len(set(forms)) >= 8
    assert [f for f in forms if expenses.quote_form(f) is None] == []


@pytest.mark.skipif(shutil.which("node") is None, reason="沒有 node")
def test_search_matches_node():
    cases = [["刪除 #12 卡片", "刪除", True], ["刪除 #12 卡片", "卡片 刪除", True], ["刪除", "刪除 匯率", False],
             ["MYR 結算", "myr", True], ["ＭＹＲ", "myr", True], ["任何字", "   ", True]]
    script = ("const m=require(process.argv[1]);const c=JSON.parse(process.argv[2]);"
              "console.log(JSON.stringify(c.map(x=>m.matches(x[0],x[1]))))")
    out = subprocess.run(["node", "-e", script, str(JS), json.dumps(cases, ensure_ascii=False)],
                         capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [c[2] for c in cases]


# ---- 設定 ----

def test_public_base_url_config(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    base = "LINE_CHANNEL_SECRET=x\nLINE_CHANNEL_ACCESS_TOKEN=y\n"
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    env.write_text(base, encoding="utf-8")
    assert Settings.load(env).public_base_url == ""
    env.write_text(base + "PUBLIC_BASE_URL=https://bot.example.com/   # 說明網頁\n", encoding="utf-8")
    s = Settings.load(env)
    assert s.public_base_url == "https://bot.example.com"
    assert help_page.help_url(s) == "https://bot.example.com/help"
    assert help_page.help_url(s, "admin") == "https://bot.example.com/help#admin"
    with pytest.raises(ValueError):
        help_page.help_url(s, "nope")
    for bad in ("http://bot.example.com", "bot.example.com", "https://", "https://x.com/?a=1"):
        env.write_text(base + f"PUBLIC_BASE_URL={bad}\n", encoding="utf-8")
        with pytest.raises(ValueError):
            Settings.load(env)


# ---- 聊天：說明指令回一張卡 ----

def last(fake_line) -> list[dict]:
    return fake_line.replies[-1]["messages"]


def labels(msg) -> list[str]:
    return [b["action"]["label"] for b in buttons(msg)]


def help_button(msg) -> dict:
    return next(b["action"] for b in buttons(msg) if "完整說明" in b["action"]["label"])


@pytest.mark.parametrize("word", sorted(router.HELP_WORDS - {""}))
def test_help_words_one_card_web(ready, fake_line, fake_extractor, word):
    ready.send(word)
    msgs = last(fake_line)
    assert len(msgs) == 1 and not fake_extractor.text_calls
    msg = msgs[0]
    valid(msg)
    assert msg["altText"] == flex.HELP_CARD_ALT and msg["contents"]["type"] == "bubble"
    assert texts(msg["contents"]["header"])[0] == flex.HELP_CARD_TITLE
    body = texts(msg["contents"]["body"])
    assert [t for _, t, _ in flex.START_ROWS] == [t for t in body if t in {r[1] for r in flex.START_ROWS}]
    assert labels(msg) == ["⚡ 快捷選單", "📖 完整說明"]                     # 沒 LIFF：不給填表
    assert help_button(msg) == {"type": "uri", "label": "📖 完整說明", "uri": HELP}
    assert buttons(msg)[0]["action"]["data"] == "cmd=menu"
    assert flex._size(msg) <= flex.MAX_BUBBLE_BYTES


def test_help_card_liff_on_web(ready, fake_line):
    ready.send("說明")
    msg = last(fake_line)[0]
    assert labels(msg) == ["📝 填表記帳", "⚡ 快捷選單", "📖 完整說明"]
    assert buttons(msg)[0]["action"]["uri"].startswith(f"https://liff.line.me/{LIFF_ID}?t=")


def test_help_card_same_frame_as_start_card():
    """「怎麼用」卡＝開始使用卡同一個外框、同三個例子，只有標題與〔完整說明〕不同。"""
    a = flex.help_card_message("MYR", HELP, "https://liff.line.me/x?t=y")["contents"]
    b = flex.start_message("MYR", "https://liff.line.me/x?t=y", HELP)["contents"]
    assert a["body"] == b["body"] and a["footer"] == b["footer"]
    assert texts(a["header"])[0] == flex.HELP_CARD_TITLE and texts(b["header"])[0] == flex.START_TITLE


def test_help_plain_text_web(ready, fake_line):
    out = ready.send("說明")
    assert flex.HELP_CARD_TITLE in out and f"📖 完整說明：{HELP}" in out and "@我 晚餐 1200 全部分" in out
    assert "flex" not in [m["type"] for m in last(fake_line)]
    assert "記帳機器人用法" not in out                                 # 不再送整篇長說明


def test_llm_help_command_web(ready, fake_line, fake_extractor):
    fake_extractor.text_results = [{**blank_intent("command"), "commands": [{"name": "說明", "args": None}]}]
    ready.send("教學")
    assert len(fake_extractor.text_calls) == 1
    msgs = last(fake_line)
    assert len(msgs) == 1 and msgs[0]["altText"] == flex.HELP_CARD_ALT


def test_help_postback_web(ready, fake_line):
    ready.n += 1
    post_events(ready.client, [postback_event(f"P{ready.n}", "cmd=help")])
    ready.drain()
    assert last(fake_line)[0]["altText"] == flex.HELP_CARD_ALT


def test_unknown_command_note_web(settings):
    s = dataclasses.replace(settings, public_base_url=BASE, settle_flex=True)
    reply = commands.help_reply(s, "看不懂這則指令。\n\n", {"error": "unknown_command"})
    msg = reply.messages[0]
    valid(msg)
    assert texts(msg["contents"]["body"])[0] == "看不懂這則指令。" and msg["altText"].startswith("看不懂這則指令。")
    assert reply.texts[0].startswith("看不懂這則指令。\n") and reply.result == {"error": "unknown_command"}


def test_help_without_url_falls_back_to_carousel(ready, fake_line):
    ready.send("說明")
    msg = last(fake_line)[0]
    assert msg["altText"] == flex.HELP_ALT and msg["contents"]["type"] == "carousel"
    assert "uri" not in json.dumps([b["action"]["type"] for b in buttons(msg)])


def test_help_nudge_still_appended_web(bot):
    """設定沒做完（名單沒確認）：說明卡後面照樣接「還差一步」加入卡。"""
    bot.send("我是 Remus")
    bot.send("說明", user=ADMIN)
    msgs = last(bot.line)
    assert len(msgs) == 2 and msgs[0]["altText"] == flex.HELP_CARD_ALT and "還差一步" in msgs[1]["altText"]
    out = bot.send("", user="Uming")                                   # 只有 @我：只回「還差一步」
    assert "還差一步" in out and len(last(bot.line)) == 1


# ---- 其他卡的〔完整說明〕----

def test_intro_card_help_button_web(ready, fake_line):
    ready.send("自我介紹")
    assert help_button(last(fake_line)[0]) == {"type": "uri", "label": "📖 完整說明", "uri": HELP}


def test_intro_card_help_button_postback_without_url(ready, fake_line):
    ready.send("自我介紹")
    assert help_button(last(fake_line)[0])["data"] == "cmd=help"


def test_intro_plain_text_has_url_web(ready):
    assert f"📖 完整說明：{HELP}" in ready.send("自我介紹")


def test_start_card_help_button_web(bot, fake_line):
    for uid, name in (("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王"), ("Ujie", "阿傑")):
        bot.send(f"我是 {name}", user=uid)
    start = last(fake_line)[-1]
    assert start["altText"] == flex.START_ALT
    assert help_button(start) == {"type": "uri", "label": "📖 完整說明", "uri": HELP}


def test_menu_help_button_web(ready, fake_line):
    ready.send("選單")
    msg = last(fake_line)[0]
    btns = buttons(msg)
    assert btns[-1]["action"] == {"type": "uri", "label": "❓ 完整說明", "uri": HELP}
    assert btns[-1]["style"] == "secondary" and btns[0]["style"] == "secondary"     # 只有填表是主色
    assert flex._size(msg) <= flex.MAX_BUBBLE_BYTES


def test_menu_help_button_liff_on_web(ready, fake_line):
    ready.send("選單")
    btns = buttons(last(fake_line)[0])
    assert btns[0]["style"] == "primary" and btns[0]["action"]["label"] == "📝 填表記帳"
    assert btns[-1]["style"] == "secondary" and btns[-1]["action"]["type"] == "uri"


def test_menu_plain_quick_reply_web(ready, fake_line):
    out = ready.send("選單")
    assert f"📖 完整說明：{HELP}" in out
    assert quick(fake_line)[-1] == {"type": "uri", "label": "❓ 完整說明", "uri": HELP}


# ---- 邀請頁 ----

def test_invite_page_links_to_admin_help():
    html = (STATIC / "liff" / "invite.html").read_text(encoding="utf-8")
    assert 'href="/help#admin"' in html                              # 同網域相對路徑（邀請頁在 /liff/ledger/invite）
    assert "admin" in parsed().ids
