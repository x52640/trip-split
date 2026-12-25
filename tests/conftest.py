from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import threading
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import usage
from app.config import Settings
from app.db import connect
from app.extractor import ExtractorError, parse_fx_result, parse_result, parse_text_intent
from app.extractor.items import parse_items_result
from app.line_client import LineClient
from app.fx_rates import FxClient
from app.main import create_app

SECRET = "test-channel-secret"
GROUP = "Cgroup-allowed"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 100


class FakeLine:
    """攔截所有 LINE HTTP 呼叫。"""

    def __init__(self):
        self.replies: list[dict] = []
        self.reply_status = 200
        self.image_body: bytes = JPEG
        self.image_headers: dict[str, str] = {}
        self.stream_chunks = False
        self.profiles: dict[str, str] = {}
        self.profile_calls = 0
        self.reply_error: Exception | None = None
        self.sent_ids: list[list[str]] = []   # 每次回覆 LINE 給的 sentMessages id
        self.forbidden: list[str] = []     # push／multicast／broadcast 等：本專案一律不准用
        self.leaves: list[str] = []        # 退出群組 API 呼叫（groupId）
        self.bot_display_name: str | None = None   # GET /v2/bot/info 的 displayName；None → 回 500
        self.bot_basic_id: str | None = None       # GET /v2/bot/info 的 basicId
        self.info_calls = 0
        self.group_names: dict[str, str] = {}      # GET /v2/bot/group/{id}/summary 的 groupName（沒有 → 404）
        self.summary_calls = 0
        # 推播只有到期刪除預告能用（settlement-report §5.3）：push_response 設了才收（status, body），否則照舊 403＋forbidden
        self.push_response: tuple[int, dict] | None = None
        self.pushes: list[tuple[dict, dict]] = []   # (body, headers)

    def texts(self) -> list[str]:
        """每次回覆的訊息文字合併成一個字串。"""
        return ["\n".join(m["text"] if m["type"] in ("text", "textV2") else m["altText"] for m in r["messages"])
                for r in self.replies]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/bot/message/push" and self.push_response is not None:
            self.pushes.append((json.loads(request.content), dict(request.headers)))
            status, body = self.push_response
            return httpx.Response(status, json=body)
        if re.search(r"/message/(push|multicast|broadcast|narrowcast)", request.url.path):
            self.forbidden.append(request.url.path)
            return httpx.Response(403)
        if request.url.path == "/v2/bot/message/reply":
            body = json.loads(request.content)
            self.replies.append(body)
            if self.reply_error:
                raise self.reply_error
            n = len(self.replies)
            ids = [f"botmsg{n}-{i}" for i in range(len(body["messages"]))]
            self.sent_ids.append(ids)
            if self.reply_status != 200:
                return httpx.Response(self.reply_status, json={})
            return httpx.Response(200, json={"sentMessages": [{"id": i, "quoteToken": "qt-" + i} for i in ids]})
        if request.url.path == "/v2/bot/info":                  # 機器人顯示名稱（沒設定 → 500，走預設名字）
            self.info_calls += 1
            name = self.bot_display_name
            body = {"displayName": name, **({"basicId": self.bot_basic_id} if self.bot_basic_id else {})}
            return httpx.Response(200, json=body) if name else httpx.Response(500)
        if m := re.fullmatch(r"/v2/bot/group/([^/]+)/summary", request.url.path):
            self.summary_calls += 1
            name = self.group_names.get(m[1])
            return httpx.Response(200, json={"groupId": m[1], "groupName": name}) if name else httpx.Response(404)
        if m := re.fullmatch(r"/v2/bot/group/([^/]+)/leave", request.url.path):
            self.leaves.append(m[1])
            return httpx.Response(200, json={})
        if m := re.fullmatch(r"/v2/bot/group/[^/]+/member/([^/]+)", request.url.path):
            self.profile_calls += 1
            name = self.profiles.get(m[1])
            return httpx.Response(200, json={"displayName": name}) if name else httpx.Response(404)
        if request.url.path.endswith("/content"):
            if self.stream_chunks:  # 無 Content-Length 的串流
                body = self.image_body

                async def gen():
                    for i in range(0, len(body), 100):
                        yield body[i : i + 100]
                return httpx.Response(200, content=gen(), headers=self.image_headers)
            return httpx.Response(200, content=self.image_body, headers=self.image_headers)
        return httpx.Response(404)


def sign(body: bytes) -> str:
    return base64.b64encode(hmac.new(SECRET.encode(), body, hashlib.sha256).digest()).decode()


@pytest.fixture
def fake_line():
    line = FakeLine()
    yield line
    assert line.forbidden == [], "不得呼叫 push 類 API"


ADMIN = "Uadmin"


def receipt(total="86.40", currency="MYR", idx=0, **kw) -> dict:
    base = {"image_index": idx, "is_receipt": True, "merchant": "Nasi Kandar", "date": None,
            "currency": currency, "total": total, "subtotal": None, "discount": None,
            "service_charge": None, "tax": None, "tax_included": None, "rounding": None,
            "category": "food", "confidence": "high", "note": None}
    base.update(kw)
    return base


def result(*receipts, needs_clarification=False, reason=None, options=None, **split) -> dict:
    """讀圖模型的輸出；預設一般平分（portions []、rest null、沒寫總額）。"""
    sp = {"payer": None, "participants": None, "exclude": [], "portions": [], "rest": None, "total_override": None,
          "description": None}
    sp.update(split)
    return {"receipts": list(receipts), "split": sp, "needs_clarification": needs_clarification,
            "clarification_reason": reason, "options": options or []}


def intent(kind="expense", amount=None, payer=None, participants=None, exclude=None, date=None,
           query=None, description=None, clarify=None, settle_currency=None, detail=False) -> dict:
    return {"intent": kind, "amount": amount, "description": description, "payer": payer,
            "participants": participants, "exclude": exclude or [], "date": date, "query": query,
            "needs_clarification": clarify is not None, "clarification_reason": clarify,
            "settle_currency": settle_currency,
            "detail": detail}


class FakeExtractor:
    """不呼叫 claude。讀圖：依序回傳 results（dict／例外／callable(images)→dict）。
    文字意圖：依序回傳 text_results（dict／例外）；沒有預設結果時丟 ExtractorError → 走規則備援。"""

    def __init__(self):
        self.calls: list[dict] = []
        self.results: list = []
        self.gate: threading.Event | None = None
        self.started = threading.Event()
        self.text_calls: list[dict] = []
        self.text_results: list = []
        self.text_gate: threading.Event | None = None
        self.text_started = threading.Semaphore(0)
        self.fx_calls: list[dict] = []
        self.fx_results: list = []
        self.followup_calls: list[dict] = []
        self.followup_results: list = []
        self.items_calls: list[dict] = []
        self.items_results: list = []              # dict（模型輸出）／例外／callable(image)→dict；沒有 → 模型失敗
        self.items_gate: threading.Event | None = None
        self.items_started = threading.Semaphore(0)

    async def extract_items(self, image, timeout):
        self.items_calls.append({"image": image, "timeout": timeout, "group": usage.CURRENT_GROUP.get()})
        self.items_started.release()
        if self.items_gate is not None:
            await asyncio.to_thread(self.items_gate.wait, 5)
        r = self.items_results.pop(0) if self.items_results else ExtractorError("cli", "fake: 無預設")
        if isinstance(r, Exception):
            raise r
        return parse_items_result(r(image) if callable(r) else r)

    async def extract_fx(self, image, timeout):
        self.fx_calls.append({"image": image, "timeout": timeout})
        r = self.fx_results.pop(0) if self.fx_results else ExtractorError("cli", "fake: 無預設")
        if isinstance(r, Exception):
            raise r
        return parse_fx_result(r)


    async def extract_text(self, user_text, members, sender_key, today, timeout, examples=None, quoted_entry=None,
                           followup=None):
        self.text_calls.append({"text": user_text, "members": members, "sender": sender_key,
                                "today": today, "timeout": timeout, "examples": examples,
                                "quoted_entry": quoted_entry, "followup": followup})
        self.text_started.release()
        if self.text_gate is not None:
            await asyncio.to_thread(self.text_gate.wait, 5)
        r = self.text_results.pop(0) if self.text_results else ExtractorError("cli", "fake: 無預設")
        if isinstance(r, Exception):
            raise r
        return parse_text_intent(r)

    async def extract_receipt_followup(self, receipts, user_text, members, sender_key, constraints, followup,
                                       timeout):
        """收據接續（長按回覆收據分攤提問卡）：依序回傳 followup_results（dict＝split 部分的輸出；例外；
        callable()→dict，可在「模型思考中」做別的事）；沒有預設 → ExtractorError（模型失敗）。"""
        from app.extractor.parse import parse_receipt_followup
        self.followup_calls.append({"receipts": receipts, "text": user_text, "members": members,
                                    "sender": sender_key, "constraints": constraints, "followup": followup,
                                    "timeout": timeout})
        r = self.followup_results.pop(0) if self.followup_results else ExtractorError("cli", "fake: 無預設")
        if callable(r):
            r = r()
        if isinstance(r, Exception):
            raise r
        return parse_receipt_followup(r, receipts)

    async def extract(self, images, user_text, members, sender_key, constraints, timeout):
        self.calls.append({"images": list(images), "text": user_text, "members": members,
                           "sender": sender_key, "constraints": constraints, "timeout": timeout})
        self.started.set()
        if self.gate is not None:
            await asyncio.to_thread(self.gate.wait, 5)
        r = self.results.pop(0) if self.results else None
        if isinstance(r, Exception):
            raise r
        if callable(r):
            r = r(images)
        if r is None:
            r = result(*(receipt(idx=i) for i in range(len(images)))) if images else \
                result(receipt(idx=None))
        return parse_result(r, len(images))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        line_channel_secret=SECRET,
        line_channel_access_token="test-token",
        allowed_group_ids=frozenset({GROUP}),
        data_dir=tmp_path / "data",
        max_image_bytes=1000,
        admin_user_ids=frozenset({ADMIN}),
        settle_flex=False,          # 既有結算測試看純文字；Flex 另在 test_flex.py 測
    )


@pytest.fixture
def fake_extractor() -> FakeExtractor:
    return FakeExtractor()


class FakeFx:
    """兆豐牌價假伺服器：body 為 None 時回 503（測試不連網）。"""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.body: dict | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.body is None:
            return httpx.Response(503)
        return httpx.Response(200, json=self.body)


@pytest.fixture
def fake_fx() -> FakeFx:
    return FakeFx()


@pytest.fixture
def make_app(settings, fake_line, fake_extractor, fake_fx):
    def _make():
        line = LineClient("test-token", transport=httpx.MockTransport(fake_line.handler))
        fx = FxClient(transport=httpx.MockTransport(fake_fx.handler))
        return create_app(settings, line, start_worker=False, extractor=fake_extractor, fx=fx)
    return _make


@pytest.fixture
def client(make_app):
    app = make_app()
    with TestClient(app) as c:
        c.app_state = app.state
        yield c


def post_events(client: TestClient, events: list[dict], signature: str | None = None):
    body = json.dumps({"destination": "U0", "events": events}).encode()
    headers = {"Content-Type": "application/json", "X-Line-Signature": signature or sign(body)}
    return client.post("/webhook", content=body, headers=headers)


def text_event(eid="E1", text="hello", mention_self=False, group=GROUP, user="Uuser1"):
    msg = {"type": "text", "id": "m-" + eid, "text": text}
    if mention_self:
        msg["text"] = "@記帳 " + text
        msg["mention"] = {"mentionees": [{"index": 0, "length": 3, "type": "user", "isSelf": True}]}
    return {
        "type": "message", "mode": "active", "timestamp": 1_700_000_000_000,
        "webhookEventId": eid, "deliveryContext": {"isRedelivery": False},
        "replyToken": "rt-" + eid,
        "source": {"type": "group", "groupId": group, "userId": user},
        "message": msg,
    }


def image_event(eid="I1", message_id="100001", user="Uuser1"):
    return {
        "type": "message", "mode": "active", "timestamp": 1_700_000_000_000,
        "webhookEventId": eid, "replyToken": "rt-" + eid,
        "source": {"type": "group", "groupId": GROUP, "userId": user},
        "message": {"type": "image", "id": message_id, "contentProvider": {"type": "line"}},
    }


def cmd_event(eid: str, text: str, user="Uuser1", quoted: str | None = None, ts=1_700_000_000_000,
              group=GROUP) -> dict:
    """@機器人 指令。text 中的「@<userId>」（如 @Uming）會變成對該人的 mention。"""
    full = "@記帳 " + text
    mentionees = [{"index": 0, "length": 3, "type": "user", "isSelf": True}]
    for m in re.finditer(r"@(U\w+)", full):
        mentionees.append({"index": m.start(), "length": m.end() - m.start(), "type": "user",
                           "userId": m[1]})
    msg = {"type": "text", "id": "m-" + eid, "text": full, "mention": {"mentionees": mentionees}}
    if quoted:
        msg["quotedMessageId"] = quoted
    return {
        "type": "message", "mode": "active", "timestamp": ts,
        "webhookEventId": eid, "deliveryContext": {"isRedelivery": False},
        "replyToken": "rt-" + eid,
        "source": {"type": "group", "groupId": group, "userId": user},
        "message": msg,
    }


def image_at(eid: str, message_id: str, user="Uuser1", ts=1_700_000_000_000) -> dict:
    ev = image_event(eid=eid, message_id=message_id, user=user)
    ev["timestamp"] = ts
    return ev


class Bot:
    """測試用操作：送事件、跑 worker、查資料庫。"""

    def __init__(self, client, fake_line):
        self.client = client
        self.line = fake_line
        self.n = 0

    def send(self, text: str, user="Uuser1", **kw) -> str:
        self.n += 1
        eid = kw.pop("eid", None) or f"C{self.n}"
        post_events(self.client, [cmd_event(eid, text, user=user, **kw)])
        self.drain()
        return self.line.texts()[-1] if self.line.replies else ""

    def drain(self):
        self.client.portal.call(self.client.app_state.worker.drain)

    def db(self):
        return connect(self.client.app_state.settings.db_path)

    def rows(self, sql: str, args=()):
        with self.db() as conn:
            return conn.execute(sql, args).fetchall()

    @property
    def tr(self) -> str:
        """測試群組的旅程記號（settlement-report §5.7a；記帳卡按鈕的 &tr=）。"""
        return self.rows("SELECT trip_ref FROM groups WHERE group_id=?", (GROUP,))[0][0]

    def setup_roster(self, names=(("Uuser1", "Remus"), ("Uming", "阿明"), ("Uwang", "小王"),
                                  ("Ujie", "阿傑")), confirm=True):
        for uid, name in names:
            self.send(f"我是 {name}", user=uid)
        # 人數＝設定時最後一位登記就自動確認名單（2026-12-16）；confirm=False 的測試要的是「還沒確認」的狀態
        # （真的會發生：例如有人離群後人數剛好對上），所以直接撤銷
        with self.db() as conn:
            conn.execute("UPDATE groups SET roster_ready=0")
            conn.commit()
        if confirm:
            assert "名單已確認" in self.send("名單確認", user=ADMIN)

    # ---- 代加入的成員（virtual-members）：直接寫資料列，不走任何使用者流程 ----

    def member_id(self, name: str, group=GROUP) -> int:
        return self.rows("SELECT member_id FROM members WHERE group_id=? AND nickname=? AND kind<>'void'",
                         (group, name))[0][0]

    def add_virtual(self, name: str, caretaker: str | None = None, in_default=True, active=True,
                    group=GROUP) -> int:
        """直接建一位代加入的成員（app.virtual.insert），回傳 member_id。caretaker：負責人的暱稱（要已登記）。
        不撤銷／確認名單、不改人數設定——要驗「新增後名單與人數怎麼變」的測試不能用這個（等真正的代加入入口）。"""
        from app import virtual
        with self.db() as conn:
            mid = virtual.insert(conn, group, name, caretaker_id=self.member_id(caretaker, group) if caretaker else None,
                                 in_default=in_default, active=active)
            conn.commit()
        return mid

    def add_family(self, *names: str, user="Uuser1", in_all=True, eid: str | None = None) -> str:
        """走真正的代加入入口（virtual-members §5.3 入口一）：打「@我 加成員 名字…」→ 按新增卡上的
        〔加入（之後全部分也算）〕或〔加入（只在指定時才算）〕（in_all=False）。回傳按下去之後的回覆文字。
        卡沒出來（權限、名字、上限不過）→ AssertionError，訊息是那句回覆。"""
        out = self.send("加成員 " + " ".join(names), user=user, **({"eid": eid} if eid else {}))
        token = self.choice_token(user)
        assert token is not None, out
        return self.press(f"cmd=choice&id={token}&opt={'all' if in_all else 'named'}", user=user)

    def choice_token(self, user="Uuser1", kind="vm_add") -> str | None:
        """這個人最新一題還開著的題目編號（pending_choices.choice_id）。"""
        rows = self.rows("SELECT choice_id FROM pending_choices WHERE group_id=? AND user_id=? AND kind=? "
                         "AND state='open' ORDER BY created_at DESC, rowid DESC LIMIT 1", (GROUP, user, kind))
        return rows[0][0] if rows else None

    def press(self, data: str, user="Uuser1") -> str:
        """按一顆 postback 按鈕，回傳回覆文字。"""
        from tests.test_flex import postback_event
        self.n += 1
        post_events(self.client, [postback_event(f"P{self.n}", data, user=user)])
        self.drain()
        return self.line.texts()[-1] if self.line.replies else ""

    def raw_member(self, group=GROUP, **cols) -> int:
        """造異常資料用：照給的欄位直接 INSERT 一列 members，不經任何檢查（例：caretaker_id 指到別的群組、
        指到代加入的人或作廢列；kind 與 userId 格式對不上）。沒給的必填欄位補最小值。"""
        self.n += 1
        row = {"group_id": group, "line_user_id": f"raw:{self.n}", "display_name": "", **cols}
        with self.db() as conn:
            mid = conn.execute(f"INSERT INTO members ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                               tuple(row.values())).lastrowid
            conn.commit()
        return mid

    def void_member(self, member_id: int) -> None:
        """把一列改成作廢（app.virtual.void）。"""
        from app import virtual
        with self.db() as conn:
            virtual.void(conn, member_id)
            conn.commit()


@pytest.fixture
def bot(client, fake_line):
    return Bot(client, fake_line)
