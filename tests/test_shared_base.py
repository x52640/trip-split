"""共用底層（資料庫、事件佇列、模型呼叫、通知）給別的資料庫、別的機器人用時也要能動；分帳用的預設值不變。"""

from __future__ import annotations

import asyncio
import json
import sqlite3

import httpx
import pytest

from app import db as dbmod
from app import main, webhook_http
from app.db import Database, close_event, finish_job, migrate
from app.extractor import ExtractorError, prefer
from app.notify import Notifier, msg_back, msg_model_failed

from .test_openai_fallback import CRASH, with_backup
from .test_quota_route import LOW, env, ok_result, stream  # noqa: F401

# 別的機器人的資料庫：只有事件表，沒有群組、待選問題
V1 = """CREATE TABLE event_jobs (webhook_event_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, payload_json TEXT NOT NULL,
state TEXT NOT NULL, result_json TEXT, reply_status TEXT NOT NULL DEFAULT 'pending', error_code TEXT, updated_at TEXT NOT NULL)"""
V2 = "CREATE TABLE notes (id INTEGER PRIMARY KEY); INSERT INTO notes DEFAULT VALUES"
PAYLOAD = {"type": "message", "replyToken": "r1", "timestamp": 1, "message": {"id": "9", "type": "text", "text": "午餐 120"}}


@pytest.fixture
def small(tmp_path):
    path = tmp_path / "small.db"
    assert migrate(path, [V1], vacuum_at=0) == 1
    db = Database(path)
    with db.write() as conn:
        conn.execute("INSERT INTO event_jobs (webhook_event_id, user_id, payload_json, state, updated_at) "
                     "VALUES ('E1','u1',?,'processing','t')", (json.dumps(PAYLOAD),))
    return db


def job(db: Database) -> dict:
    with db.read() as conn:
        return dict(conn.execute("SELECT * FROM event_jobs WHERE webhook_event_id='E1'").fetchone())


# ---- 結束事件 ----

@pytest.mark.parametrize("state, code", [("expired", "budget_exceeded"), ("failed", "internal"), ("completed", None)])
def test_close_event_needs_only_event_jobs(small, state, code):
    with small.write() as conn:
        close_event(conn, "E1", state, None, code, {"說": "好"})
    row = job(small)
    assert (row["state"], row["error_code"], row["reply_status"]) == (state, code, "pending")
    assert row["result_json"] == '{"說": "好"}' and row["updated_at"] != "t"
    left = json.loads(row["payload_json"])
    assert "replyToken" not in left and left["message"]["text"] == "午餐 120"


def test_close_event_ignored_drops_text(small):
    with small.write() as conn:
        close_event(conn, "E1", "completed", "skipped", ignored=True)
    row = job(small)
    assert row["reply_status"] == "skipped" and row["result_json"] is None and "午餐" not in row["payload_json"]


def test_finish_job_is_all_or_nothing(small):
    """分帳那段失敗（這裡沒有 pending_choices）→ 前面結束事件的寫入也一起退回。"""
    with pytest.raises(sqlite3.OperationalError, match="pending_choices"), small.write() as conn:
        finish_job(conn, "E1", "failed", None, "internal")
    assert job(small)["state"] == "processing" and "replyToken" in job(small)["payload_json"]


# ---- 唯讀快照 ----

def test_snapshot_is_fixed_on_entry(small):
    """進入那一刻就固定版本：裡面還沒查任何東西之前，別的連線寫入的也看不到。"""
    with small.snapshot() as conn:
        with small.write() as other:
            other.execute("UPDATE event_jobs SET state='completed'")
        assert conn.execute("SELECT state FROM event_jobs").fetchone()[0] == "processing"
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM event_jobs")
    assert job(small)["state"] == "completed"


# ---- 自己的升級清單 ----

def test_migrate_own_list(small, monkeypatch):
    monkeypatch.setattr(dbmod, "_vacuum", lambda conn: pytest.fail("vacuum_at=0 不該 VACUUM"))
    marker = dbmod.vacuum_marker(small.path)
    assert migrate(small.path, [V1, V2], vacuum_at=0) == 2 and not marker.exists()
    assert migrate(small.path, [V1, V2], vacuum_at=0) == 2                      # 重跑不動
    marker.touch()                                                             # 就算有記號檔也不做
    assert migrate(small.path, [V1, V2], vacuum_at=0) == 2 and marker.exists()
    with small.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM event_jobs").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='groups'").fetchall()


def test_migrate_own_vacuum_version(small, monkeypatch):
    runs = []
    monkeypatch.setattr(dbmod, "_vacuum", lambda conn: runs.append(1))
    assert migrate(small.path, [V1, V2], vacuum_at=2) == 2 and runs == [1]
    assert migrate(small.path, [V1, V2], vacuum_at=2) == 2 and runs == [1]


def test_migrate_empty_list_is_not_the_default(tmp_path):
    assert migrate(tmp_path / "x.db", [], vacuum_at=0) == 0


# ---- 模型呼叫 ----

def test_call_json(env):  # noqa: F811
    seen = []
    run = env.run

    async def spy(args, *rest, call=None):
        seen.append((args, rest[2], call))
        return await run(args, *rest, call=call)
    env.ex._run = spy
    schema = {"type": "object", "properties": {"x": {"type": "string"}}}
    out = asyncio.run(env.ex.call_json("haiku", "自己的提示詞", schema, lambda: b"input", 20, "text"))
    args, stdin, call = seen[0]
    assert out == ok_result("sub")["structured_output"] and stdin == b"input"
    assert "haiku" in args and "自己的提示詞" in args and any('"x"' in a for a in args)
    assert (call.kind, call.model, call.route) == ("text", "haiku", "subscription")
    assert 0 < env.run.calls[0][1] <= 20 and env.notes.sent == []

    env.run.sub.append(ExtractorError("timeout", "超過 20 秒"))
    with pytest.raises(ExtractorError) as exc:
        asyncio.run(env.ex.call_json("haiku", "p", schema, lambda: b"", 20, "text"))
    assert exc.value.code == "timeout" and env.notes.sent == [msg_model_failed("timeout", 1)]


def through(env, first, *gpt, parse=None, kind="text"):  # noqa: F811
    """別的機器人掛了 ChatGPT 之後叫 call_json → （結果或錯誤, 假的 ChatGPT）。"""
    chat = with_backup(env.ex, *gpt)

    async def go():
        prefer.CURRENT.set(first)
        try:
            return await env.ex.call_json("m", "p", {}, lambda: b"", 20, kind, *([parse] if parse else []))
        except ExtractorError as exc:
            return exc
    return asyncio.run(go()), chat


@pytest.mark.parametrize("kind", ["text", "image"])
@pytest.mark.parametrize("first, asked, modes", [("claude", 0, ["sub"]), ("chatgpt", 1, []), ("unreadable", 0, ["api"]),
                                                 ("unset", 0, ["api"])])
def test_call_json_follows_the_choice(env, first, asked, modes, kind):  # noqa: F811
    """沒給 parse 也一樣：不能留一條照舊用訂閱的路。"""
    got, chat = through(env, first, {"x": "gpt"}, kind=kind)
    assert got == ({"x": "gpt"} if asked else ok_result(modes[0])["structured_output"])
    assert chat.asked == [("gpt-6.2-sol", kind)] * asked and env.run.modes() == modes


@pytest.mark.parametrize("first, sub, gpt, want", [
    ("claude", [], [], "sub"), ("claude", [CRASH], [{"description": "gpt"}], "gpt"),
    ("chatgpt", [], [{"description": "gpt"}], "gpt"), ("chatgpt", [], [{"別的": 1}], "api")])
def test_call_json_answer_must_pass_parse(env, first, sub, gpt, want):  # noqa: F811
    """parse 的結果就是答案；它說不能用才改問另一家。"""
    def parse(output):
        if "description" not in output:
            raise ExtractorError("schema", "欄位不對")
        return [output["description"]]
    env.run.sub = list(sub)
    assert through(env, first, *gpt, parse=parse)[0] == [want]


# ---- 通知開頭 ----

@pytest.mark.parametrize("kw, start", [({}, "🧾 記帳機器人｜"), ({"prefix": "小幫手"}, "🧾 小幫手｜")])
def test_notifier_prefix(tmp_path, kw, start):
    token = tmp_path / "tg"
    token.write_text("tok")
    got = []

    def handler(req: httpx.Request) -> httpx.Response:
        got.append(json.loads(req.content)["text"])
        return httpx.Response(200)
    n = Notifier(str(token), "42", transport=httpx.MockTransport(handler), **kw)

    async def go():
        n.send(msg_back())
        await n.drain()
        assert await n.send_now(msg_back())
        assert await n.send_now(n.prefix + "自己組的")
        assert await n.send_now("沒有開頭的照原樣")
    asyncio.run(go())
    body = msg_back().removeprefix("🧾 記帳機器人｜")
    assert got == [start + body, start + body, start + "自己組的", "沒有開頭的照原樣"]


# ---- webhook 收件 ----

def test_main_reexports_webhook_http():
    assert main.verify_signature is webhook_http.verify_signature
    assert main._webhook_body is webhook_http.webhook_body
    assert main.WEBHOOK_MAX_BODY == webhook_http.WEBHOOK_MAX_BODY == 1_000_000


class FakeRequest:
    def __init__(self, sizes: list[int], length: str | None):
        self.sizes, self.headers = sizes, {} if length is None else {"content-length": length}

    async def stream(self):
        for n in self.sizes:
            yield b"x" * n


@pytest.mark.parametrize("sizes, length, want", [
    ([999_999, 1], "1000000", 1_000_000),       # 剛好上限：收
    ([999_999, 1], None, 1_000_000),
    ([], None, 0),
    ([1], "1000001", 413),                      # 只看標頭就擋
    ([999_999, 2], None, 413),                  # 沒帶長度：邊讀邊數
    ([999_999, 2], "5", 413),                   # 謊報長度
    ([1], "abc", 400),
])
def test_webhook_body_limits(sizes, length, want):
    got = asyncio.run(webhook_http.webhook_body(FakeRequest(sizes, length)))
    assert (len(got) if isinstance(got, bytes) else got) == want
    assert isinstance(got, bytes) == (want not in (413, 400))
