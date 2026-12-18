"""FastAPI 入口：POST /webhook；設定 LIFF 時另開 GET /liff/add(.js)、POST /liff/api/form（唯讀），
以及同一個 LIFF app 子路徑的加入網頁 GET /liff/add/join、/liff/join.js、POST /liff/api/join，
設定網頁 GET /liff/add/setup、/liff/setup.js、POST /liff/api/setup（都唯讀；2026-12-16）；
設定網頁帳本（LIFF_LEDGER_ID）時另開 GET /liff/ledger(.js)、POST /liff/api/ledger、GET /liff/receipt/<簽章>（唯讀），
以及同一個 LIFF app 子路徑的擁有者後台與群組管理者邀請頁：GET /liff/ledger/admin、/liff/ledger/invite、
/liff/admin.js、/liff/invite.js，POST /liff/api/admin、/liff/api/invite（hosts.py；2026-12-16）。
說明網頁一律開：GET /help、/help.js（公開靜態手冊，不含帳務或個人資料；help_page.py；2026-12-16）。
健康檢查 GET /healthz：固定回 {"ok":true}（no-store，不查 DB；擁有者後台規格 §5.6）。
其他路徑與方法一律 404。

啟動：uvicorn --factory app.main:create_app --host 127.0.0.1 --port 8790
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import admin_usage, group_conf, hosts, ledger, ledger_web, liff, system_status
from .config import Settings
from .db import Database, finish_job, migrate, utc_iso
from .extractor import Extractor
from .extractor.claude_cli import ClaudeCliExtractor
from .line_client import LineClient
from .notify import Notifier
from .usage import AlertConfig, UsageRecorder
from .fx_rates import FxClient
from .worker import Worker, deadline_for, event_type_of

log = logging.getLogger(__name__)
NOTIFY_WAIT_SEC = 3          # 關機時等 Telegram 通知最多幾秒


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)


def setup_event(settings: Settings, ev: dict) -> bool:
    """未啟用群組也要收的事件（SPEC §16-8；2026-12-16 起不分人）：bot 被邀進群組（join）、任何人 @我 的文字、
    任何人按的 cmd=setup… 按鈕。誰能啟用由 worker 判斷（擁有者／已核准的群組管理者直接啟用，其他人＝申請）。"""
    if ev.get("type") == "join":
        return True
    if not (ev.get("source") or {}).get("userId"):
        return False
    if ev.get("type") == "postback":
        data = (ev.get("postback") or {}).get("data")
        return isinstance(data, str) and data.startswith("cmd=setup")
    msg = ev.get("message") or {}
    if ev.get("type") != "message" or msg.get("type") != "text":
        return False
    return any(isinstance(m, dict) and m.get("isSelf") is True
               for m in (msg.get("mention") or {}).get("mentionees") or [])


_KEEP_KEYS = ("type", "mode", "timestamp", "webhookEventId", "replyToken", "source", "deliveryContext")


def setup_payload(ev: dict) -> dict:
    """未啟用群組收下的事件只留回卡片需要的欄位：文字訊息內容一律不存（只記「有 @我」），postback 只留 data／日期。"""
    out = {k: ev[k] for k in _KEEP_KEYS if k in ev}
    if ev.get("type") == "message":
        msg = ev.get("message") or {}
        out["message"] = {"type": "text", "id": str(msg.get("id", ""))[:64], "text": "",
                          "mention": {"mentionees": [{"isSelf": True}]}}
    elif ev.get("type") == "postback":
        pb = ev.get("postback") or {}
        out["postback"] = {"data": pb.get("data")}
        date = (pb.get("params") or {}).get("date")
        if isinstance(date, str):
            out["postback"]["params"] = {"date": date[:10]}
    return out


def persist_events(db: Database, settings: Settings, events: list[dict]) -> int:
    """已啟用群組的事件以 webhookEventId 寫入 event_jobs（一個短交易）。回傳新增（排隊）筆數。
    未啟用群組只收 setup_event()，而且只存 setup_payload()（不存訊息內容）；啟用過的群組的 memberLeft
    在這個交易裡直接生效（_left_while_disabled）；其他丟棄，只記 groupId、不記內容。"""
    received = datetime.now(UTC)
    now = utc_iso(received)
    deadline = deadline_for(received, settings.command_budget_sec)
    rows = []
    for ev in events:
        source = ev.get("source") or {}
        if source.get("type") != "group":
            log.info("忽略非群組來源 type=%s", source.get("type"))
            continue
        gid = source.get("groupId")
        if not isinstance(gid, str) or not gid:
            continue
        eid = ev.get("webhookEventId")
        if not eid:
            log.warning("事件缺少 webhookEventId，忽略")
            continue
        ts = ev.get("timestamp")
        event_at = utc_iso(datetime.fromtimestamp(ts / 1000, UTC)) if isinstance(ts, int) else now
        setup = setup_event(settings, ev)
        rows.append((eid, gid, event_type_of(ev), json.dumps(ev, ensure_ascii=False), event_at,
                     json.dumps(setup_payload(ev), ensure_ascii=False) if setup else None, ev))
    if not rows:
        return 0
    inserted = 0
    with db.write() as conn:
        enabled: dict[str, bool] = {}
        for eid, gid, etype, payload, event_at, setup, ev in rows:
            if gid not in enabled:
                enabled[gid] = group_conf.is_enabled(conn, gid)
            if not enabled[gid]:
                if etype == "memberLeft" and _left_while_disabled(conn, ev, eid, gid, event_at, now):
                    continue
                if setup is None:
                    # 只記 groupId 供管理員設定，不記訊息內容
                    log.warning("未啟用群組 groupId=%s", gid)
                    continue
                payload = setup                     # 只存回啟用卡需要的欄位
            conn.execute(
                "INSERT OR IGNORE INTO groups (group_id, created_at) VALUES (?, ?)", (gid, now)
            )
            # 重送：OR IGNORE，不重設 first_received_at、不延長時限
            inserted += conn.execute(
                "INSERT OR IGNORE INTO event_jobs (webhook_event_id, group_id, event_type, "
                "payload_json, event_at, first_received_at, deadline_at, state, updated_at) "
                "VALUES (?,?,?,?,?,?,?,'queued',?)",
                (eid, gid, etype, payload, event_at, now, deadline, now),
            ).rowcount
    return inserted


def left_payload(ev: dict) -> dict:
    """停用期間的 memberLeft 只存：類型、事件 id、時間、群組、離開者 userId（不存其他內容）。"""
    source = ev.get("source") or {}
    ids = [m["userId"] for m in (ev.get("left") or {}).get("members") or []
           if isinstance(m, dict) and isinstance(m.get("userId"), str) and m["userId"]]
    return {"type": "memberLeft", "webhookEventId": ev.get("webhookEventId"), "timestamp": ev.get("timestamp"),
            "source": {"type": "group", "groupId": source.get("groupId")},
            "left": {"members": [{"type": "user", "userId": u} for u in ids]}}


def _left_while_disabled(conn, ev: dict, eid: str, gid: str, event_at: str, now: str) -> bool:
    """未啟用但啟用過（enabled_at 不是 NULL）的群組收到 memberLeft（擁有者後台規格 §5.4）：
    直接寫一列已結束的 event_jobs（completed／skipped、沒有時限，不用等 worker、不會過期），
    只有這列真的插進去（webhookEventId 去重）才在同一個交易裡把離開的人標 inactive——LINE 重送同一個事件
    （例如恢復後管理員已把人重新啟用）不會再停用一次。回傳 True＝已處理；從沒啟用過的群組 → False（照舊丟掉）。"""
    row = conn.execute("SELECT enabled_at FROM group_settings WHERE group_id=?", (gid,)).fetchone()
    if row is None or row["enabled_at"] is None:
        return False
    payload = left_payload(ev)
    conn.execute("INSERT OR IGNORE INTO groups (group_id, created_at) VALUES (?, ?)", (gid, now))
    took = conn.execute(
        "INSERT OR IGNORE INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
        "first_received_at, deadline_at, state, reply_status, updated_at) "
        "VALUES (?,?,'memberLeft',?,?,?,NULL,'completed','skipped',?)",
        (eid, gid, json.dumps(payload, ensure_ascii=False), event_at, now, now)).rowcount
    if took == 1:
        left = [m["userId"] for m in payload["left"]["members"]]
        ledger.mark_members_left(conn, gid, left)
        # 停用前排進佇列、還沒處理的同一人事件（例如登記）作廢：恢復後才被處理會把已離開的人又標回 active
        # 處理中的照跑完（擁有者裁決 Q6），只作廢還在排隊的；走 finish_job 清掉 reply token、不留訊息原文
        for uid in left:
            for (queued,) in conn.execute(
                    "SELECT webhook_event_id FROM event_jobs WHERE group_id=? AND state='queued' "
                    "AND json_extract(payload_json, '$.source.userId')=?", (gid, uid)).fetchall():
                finish_job(conn, queued, "expired", "skipped", "member_left", ignored=True)
    return True


def build_extractor(settings: Settings, db: Database | None = None) -> Extractor | None:
    """CLAUDE_BIN 加上權杖檔或 API 金鑰檔才啟用讀圖；否則圖片／智慧解析指令回覆「尚未設定」。
    - 權杖檔有設：走訂閱；ANTHROPIC_API_KEY_FILE 也有設 ⇒ 額度快用完時改用 API
      （狀態存 db 的 llm_route，切換時 Telegram 通知）。
    - 只有 API 金鑰檔（沒權杖檔）：只用 API 模式，每次都走 API、不選路、不碰 llm_route。
    三種模式都接同一個用量記錄（llm_usage＋暴增通知）；Telegram 有設就建 Notifier（不再只在設 API 金鑰檔時）。"""
    if not settings.claude_bin or not (settings.claude_token_file or settings.anthropic_api_key_file):
        log.warning("未設定 CLAUDE_BIN，或 CLAUDE_CODE_OAUTH_TOKEN_FILE 與 ANTHROPIC_API_KEY_FILE 都沒設：讀圖功能停用")
        return None
    db = db or Database(settings.db_path)
    notifier = Notifier(settings.telegram_bot_token_file, settings.telegram_chat_id, settings.tz_display)
    if not notifier.enabled:
        log.warning("未設定 TELEGRAM_BOT_TOKEN_FILE／TELEGRAM_CHAT_ID：額度切換、API 失敗、用量偏高通知只寫 log")
    recorder = UsageRecorder(db, AlertConfig.from_settings(settings), notifier)
    if not settings.claude_token_file:
        log.info("沒設 CLAUDE_CODE_OAUTH_TOKEN_FILE：只用 API 模式（ANTHROPIC_API_KEY_FILE）")
        return ClaudeCliExtractor.api_only(settings.claude_bin, settings.anthropic_api_key_file,
                                           settings.claude_model, settings.sandbox_root,
                                           text_model=settings.claude_text_model or settings.claude_model,
                                           notifier=notifier, usage=recorder)
    fallback = {}
    if settings.anthropic_api_key_file:
        fallback = dict(
            api_key_file=settings.anthropic_api_key_file, db=db,
            thresholds={"five_hour": settings.quota_switch_five_hour, "seven_day": settings.quota_switch_seven_day})
    return ClaudeCliExtractor(settings.claude_bin, settings.claude_token_file,
                              settings.claude_model, settings.sandbox_root,
                              text_model=settings.claude_text_model or settings.claude_model,
                              notifier=notifier, usage=recorder, **fallback)


def create_app(
    settings: Settings | None = None,
    line_client: LineClient | None = None,
    start_worker: bool = True,
    extractor: Extractor | None = None,
    fx: FxClient | None = None,
    liff_verifier=None,
    ledger_dev: bool = False,
) -> FastAPI:
    """liff_verifier：async (id_token) -> userId，失敗丟例外；測試注入假的，預設打 LINE verify API。
    ledger_dev：只給 scripts/ledger_preview.py（本機預覽）用——帳本頁不載入 LIFF SDK、直接用假 ID token；
    驗證照樣走 liff_verifier（預覽腳本注入只認假 token 的驗證器）。正式啟動（uvicorn --factory）不會設。"""
    settings = settings or Settings.load()
    db = Database(settings.db_path)
    migrate(settings.db_path)
    group_conf.bootstrap(db, settings)        # ALLOWED_GROUP_IDS → 已啟用（不覆蓋既有設定）
    line = line_client or LineClient(settings.line_channel_access_token)
    fx = fx or FxClient()
    worker = Worker(settings, db, line, extractor if extractor is not None else build_extractor(settings, db),
                    fx)
    if liff_verifier is None and (settings.liff_enabled or settings.ledger_enabled):
        liff_verifier = liff.LineIdTokenVerifier(settings.line_login_channel_id)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        system_status.record_start(db, settings)     # 啟動時間、版本；清掉上一個程序的 worker 心跳
        worker.recover()
        task = asyncio.create_task(worker.run_forever()) if start_worker else None
        try:
            yield
        finally:
            # 關機順序（擁有者後台規格 §5.1）：取消主迴圈 → 取消並等進行中的背景工作（被取消的模型呼叫
            # 這時送出 cancelled 用量）→ 等用量寫入最多 3 秒
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await worker.shutdown()
            recorder = getattr(worker.extractor, "usage", None)
            if isinstance(recorder, UsageRecorder):
                await recorder.drain()
                # 用量偏高通知已記成「發過」（usage_alerts），關機前給它送出的時間，否則當天就不會再通知
                await recorder.notifier.wait_sent(NOTIFY_WAIT_SEC)
            await line.aclose()
            await fx.aclose()
            if hasattr(liff_verifier, "aclose"):
                await liff_verifier.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.db = db
    app.state.worker = worker

    @app.exception_handler(StarletteHTTPException)
    async def not_found(request: Request, exc: StarletteHTTPException):
        # 錯誤方法（405）也回 404，不透露有哪些路徑
        status = 404 if exc.status_code in (404, 405) else exc.status_code
        return JSONResponse({"detail": "Not Found" if status == 404 else exc.detail}, status_code=status)

    @app.post("/webhook")
    async def webhook(request: Request) -> Response:
        body = await request.body()
        if not verify_signature(settings.line_channel_secret, body, request.headers.get("x-line-signature")):
            return Response(status_code=400)
        try:
            events = json.loads(body).get("events") or []
            if not isinstance(events, list):
                raise ValueError
        except (ValueError, AttributeError):
            return Response(status_code=400)
        try:
            inserted = await asyncio.to_thread(persist_events, db, settings, events)
        except Exception:
            log.exception("事件寫入失敗")
            return Response(status_code=500)
        if inserted:
            worker.notify()
        return Response(status_code=200)

    @app.get("/healthz")
    async def healthz() -> Response:
        # 健康檢查程式用（擁有者後台規格 §5.6）：外網也打得到，只回「服務活著」；不查 DB、不帶任何內部資料
        return JSONResponse({"ok": True}, headers=NO_STORE)

    _liff_routes(app, settings, db, liff_verifier, line)
    _ledger_routes(app, settings, db, liff_verifier, ledger_dev)
    _host_routes(app, settings, db, liff_verifier, ledger_dev, line)
    _help_routes(app, settings)
    return app


def _help_routes(app: FastAPI, settings: Settings) -> None:
    """說明網頁（SPEC §7.3a）：公開、靜態、不用登入；不讀資料庫、不含帳務或個人資料。"""
    from . import help_page

    @app.get("/help")
    async def help_html() -> Response:
        return Response(help_page.render(settings), media_type="text/html; charset=utf-8", headers=help_page.HEADERS)

    @app.get("/help.js")
    async def help_js() -> Response:
        return Response(help_page.script(), media_type="text/javascript; charset=utf-8", headers=help_page.HEADERS)


LIFF_STATIC = Path(__file__).resolve().parent / "static" / "liff"
LIFF_MAX_BODY = 4096
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
RECEIPT_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Referrer-Policy": "no-referrer"}


async def _token_body(request: Request) -> tuple[str, str] | tuple[int, str]:
    """LIFF API 的 body {t, idToken} → (t, idToken)；不合 → (HTTP 狀態, 錯誤訊息)。"""
    try:
        if int(request.headers.get("content-length") or 0) > LIFF_MAX_BODY:
            return 413, "資料太大"
    except ValueError:
        return 400, "格式不對"
    body = await request.body()
    if len(body) > LIFF_MAX_BODY:
        return 413, "資料太大"
    try:
        data = json.loads(body)
        token, id_token = data["t"], data["idToken"]
        if not (isinstance(token, str) and isinstance(id_token, str) and 0 < len(id_token) <= 3000):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return 400, "格式不對，請回群組重新開啟"
    return token, id_token


def _liff_routes(app: FastAPI, settings: Settings, db: Database, verifier, line=None) -> None:
    """LIFF 記帳表單。沒設定 LIFF 時這些路徑也是 404。表單 API 只讀：寫入一律走群組訊息＋webhook。"""

    def enabled() -> None:
        if not settings.liff_enabled:
            raise StarletteHTTPException(404)

    def err(status: int, text: str) -> JSONResponse:
        return JSONResponse({"error": text}, status_code=status, headers=NO_STORE)

    @app.get("/liff/add")
    async def liff_page() -> Response:
        enabled()
        html = (LIFF_STATIC / "add.html").read_text(encoding="utf-8").replace("{{LIFF_ID}}", settings.liff_id)
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/add.js")
    async def liff_js() -> Response:
        enabled()
        return Response((LIFF_STATIC / "add.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    @app.post("/liff/api/form")
    async def liff_form(request: Request) -> Response:
        enabled()
        try:
            if int(request.headers.get("content-length") or 0) > LIFF_MAX_BODY:
                return err(413, "資料太大")
        except ValueError:
            return err(400, "格式不對")
        body = await request.body()
        if len(body) > LIFF_MAX_BODY:
            return err(413, "資料太大")
        try:
            data = json.loads(body)
            token, id_token = data["t"], data["idToken"]
            if not (isinstance(token, str) and isinstance(id_token, str) and 0 < len(id_token) <= 3000):
                raise ValueError
            seq = data.get("e")                            # 〔✏️ 修改〕開的表單才有：要改的帳號碼
            if seq is not None:
                if isinstance(seq, bool) or not isinstance(seq, (int, str)) or not str(seq).isdigit() \
                        or not 0 < int(seq) < 10**9:
                    raise ValueError
                seq = int(seq)
        except (ValueError, KeyError, TypeError):
            return err(400, "格式不對，請回群組重新開啟表單")
        gid = liff.check_token(settings, token)
        if gid is not None and not await asyncio.to_thread(group_conf.enabled_in, db, gid):
            gid = None                                     # 群組已停用
        if gid is None:
            if seq is not None:
                return err(403, f"這個修改按鈕已過期或無效（按鈕 30 天有效）。\n"
                                f"回群組打「@我 改 #{seq}」，我會給你一顆新的〔✏️ 修改〕按鈕。")
            return err(403, "連結無效或已過期，請回群組 @我 記帳 重新開啟表單")
        try:
            user_id = await verifier(id_token)
        except Exception:
            log.info("LIFF ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉表單重新開啟")
        gs = await asyncio.to_thread(group_conf.for_group, db, settings, gid)
        out = await asyncio.to_thread(liff.form_data, db, gs, gid, user_id)
        if out is None:
            return err(403, "你還不是這個群組已登記的旅伴：先在群組 @我 我是 你的暱稱")
        if seq is not None:
            edit = await asyncio.to_thread(liff.edit_data, db, gs, gid, user_id, seq)
            if isinstance(edit, str):
                return err(409, edit)
            out["edit"] = edit
        return JSONResponse(out, headers=NO_STORE)

    # ---- 加入網頁（2026-12-16）：https://liff.line.me/{LIFF_ID}/join?t=… → /liff/add/join（add.js 轉過來）----

    @app.get("/liff/add/join")
    async def join_page() -> Response:
        enabled()
        html = (LIFF_STATIC / "join.html").read_text(encoding="utf-8").replace("{{LIFF_ID}}", settings.liff_id)
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/join.js")
    async def join_js() -> Response:
        enabled()
        return Response((LIFF_STATIC / "join.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    @app.post("/liff/api/join")
    async def liff_join_api(request: Request) -> Response:
        """唯讀：這個人加入了沒、建議暱稱、群組裡已被用的名字、規則。寫入一律走群組訊息「🙋 加入：…」＋webhook。"""
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        gid = liff.check_token(settings, token, purpose="join")
        if gid is not None and not await asyncio.to_thread(group_conf.enabled_in, db, gid):
            gid = None
        if gid is None:
            return err(403, "連結無效或已過期，請回群組 @我 加入 重新開啟")
        try:
            user_id, _ = await liff.identity(verifier, id_token)
        except Exception:
            log.info("加入網頁 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉網頁重新開啟")
        line_name = None
        if line is not None:                       # 顯示名稱向 LINE 取（同 worker；也順便確認他在這個群組）
            try:
                line_name = await line.group_member_name(gid, user_id, timeout=3)
            except Exception:
                line_name = None
        from .commands.liff_join import join_data
        out = await asyncio.to_thread(join_data, db, gid, user_id, line_name)
        if out is None:
            return err(403, "找不到你在這個群組裡：請在群組裡按〔🙋 我要加入記帳〕開啟")
        return JSONResponse(out, headers=NO_STORE)

    # ---- 設定網頁（2026-12-16）：https://liff.line.me/{LIFF_ID}/setup?t=… → /liff/add/setup（add.js 轉過來）----

    @app.get("/liff/add/setup")
    async def setup_page() -> Response:
        enabled()
        html = (LIFF_STATIC / "setup.html").read_text(encoding="utf-8").replace("{{LIFF_ID}}", settings.liff_id)
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/setup.js")
    async def setup_js() -> Response:
        enabled()
        return Response((LIFF_STATIC / "setup.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    @app.post("/liff/api/setup")
    async def liff_setup_api(request: Request) -> Response:
        """唯讀：能不能改設定、目前設定（預填）、國家清單、日期／人數規則。寫入一律走群組訊息「⚙️ 設定：…」＋webhook。"""
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        gid = liff.check_token(settings, token, purpose="setup")
        if gid is not None and not await asyncio.to_thread(group_conf.enabled_in, db, gid):
            gid = None
        if gid is None:
            return err(403, "連結無效或已過期，請回群組 @我 設定 重新開啟")
        try:
            user_id, _ = await liff.identity(verifier, id_token)
        except Exception:
            log.info("設定網頁 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉網頁重新開啟")
        from .commands.liff_setup import setup_data
        gs = await asyncio.to_thread(group_conf.for_group, db, settings, gid)
        out = await asyncio.to_thread(setup_data, db, gs, gid, user_id)
        return JSONResponse(out, headers=NO_STORE)


def _ledger_routes(app: FastAPI, settings: Settings, db: Database, verifier, dev: bool) -> None:
    """M5 網頁帳本（SPEC §13）。沒設定 LIFF_LEDGER_ID 時這些路徑也是 404。全部唯讀：不寫 audit、不呼叫 LLM。"""

    def enabled() -> None:
        if not settings.ledger_enabled:
            raise StarletteHTTPException(404)

    def err(status: int, text: str) -> JSONResponse:
        return JSONResponse({"error": text}, status_code=status, headers=NO_STORE)

    @app.get("/liff/ledger")
    async def ledger_page() -> Response:
        enabled()
        html = (LIFF_STATIC / "ledger.html").read_text(encoding="utf-8")
        sdk = "" if dev else '<script src="https://static.line-scdn.net/liff/edge/2/sdk.js"></script>'
        html = (html.replace("{{LIFF_ID}}", settings.liff_ledger_id).replace("{{DEV}}", "1" if dev else "")
                .replace("{{SDK}}", sdk))
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/ledger.js")
    async def ledger_js() -> Response:
        enabled()
        return Response((LIFF_STATIC / "ledger.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    def snapshot(gid: str, user_id: str) -> dict | None | str:
        with db.snapshot() as conn:                     # 同一個唯讀交易：群組、成員、帳、份額、audit 同一版本
            if not group_conf.is_enabled(conn, gid):
                return "disabled"
            me = ledger_web.viewer(conn, gid, user_id)
            if me is None:
                return None
            gs = group_conf.apply(settings, group_conf.load(conn, gid, settings))
            return ledger_web.build(conn, gs, gid, me["member_id"])

    @app.post("/liff/api/ledger")
    async def ledger_api(request: Request) -> Response:
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        gid = liff.check_token(settings, token, purpose="ledger")
        if gid is not None and not await asyncio.to_thread(group_conf.enabled_in, db, gid):
            gid = None
        if gid is None:
            return err(403, "連結無效或已過期，請回群組 @我 帳本 重新開啟")
        try:
            user_id = await verifier(id_token)
        except Exception:
            log.info("帳本 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗或已過期，請關掉帳本重新開啟")
        out = await asyncio.to_thread(snapshot, gid, user_id)
        if out == "disabled":
            return err(403, "連結無效或已過期，請回群組 @我 帳本 重新開啟")
        if out is None:
            return err(403, "只有這個群組已登記的旅伴能看帳本：先在群組 @我 我是 你的暱稱")
        return JSONResponse(out, headers=NO_STORE)

    def receipt(gid: str, seq: int, idx: int):
        with db.snapshot() as conn:
            return ledger_web.receipt_file(conn, settings, gid, seq, idx)

    @app.get("/liff/receipt/{token}")
    async def receipt_image(token: str) -> Response:
        enabled()
        missing = Response(status_code=404, headers=RECEIPT_HEADERS)
        parsed = ledger_web.check_receipt_token(settings, token)
        if parsed is None:
            return missing                              # 簽章錯、過期、格式不對：都一樣 404
        found = await asyncio.to_thread(receipt, *parsed)
        if found is None:
            return missing
        path, mime = found
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError:
            return missing
        return Response(data, media_type=mime, headers={**RECEIPT_HEADERS, "Content-Disposition": "inline"})


ADMIN_ACTIONS = {"list", "approve", "reject", "revoke", "restore", "invite", "invite_cancel", "set_limit",
                 "group_suspend", "group_resume"}
_REQ_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")


async def _json_body(request: Request) -> dict | tuple[int, str]:
    try:
        if int(request.headers.get("content-length") or 0) > LIFF_MAX_BODY:
            return 413, "資料太大"
    except ValueError:
        return 400, "格式不對"
    body = await request.body()
    if len(body) > LIFF_MAX_BODY:
        return 413, "資料太大"
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError
        id_token = data.get("idToken")
        if not (isinstance(id_token, str) and 0 < len(id_token) <= 3000):
            raise ValueError
    except ValueError:
        return 400, "格式不對，請重新開啟"
    return data


def _pos_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
        return None
    n = int(value)
    return n if 0 < n < 10**9 else None


def _safe(what: str, fn):
    try:
        return fn()
    except Exception:   # noqa: BLE001 — 後台的用量／狀態區壞掉不影響管理者區
        log.warning("後台%s讀取失敗", what, exc_info=True)
        return None


def _host_routes(app: FastAPI, settings: Settings, db: Database, verifier, dev: bool, line) -> None:
    """擁有者後台（/liff/ledger/admin）與群組管理者邀請頁（/liff/ledger/invite）：放在網頁帳本 LIFF app 的子路徑，
    不用另建 LIFF app。沒設定 LIFF_LEDGER_ID → 一律 404。API 都驗 LIFF ID token；後台另外要是 ADMIN_USER_IDS。"""

    def enabled() -> None:
        if not settings.ledger_enabled:
            raise StarletteHTTPException(404)

    def err(status: int, text: str) -> JSONResponse:
        return JSONResponse({"error": text}, status_code=status, headers=NO_STORE)

    def page(name: str) -> Response:
        html = (LIFF_STATIC / name).read_text(encoding="utf-8")
        sdk = "" if dev else '<script src="https://static.line-scdn.net/liff/edge/2/sdk.js"></script>'
        html = (html.replace("{{LIFF_ID}}", settings.liff_ledger_id).replace("{{DEV}}", "1" if dev else "")
                .replace("{{SDK}}", sdk))
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    def script(name: str) -> Response:
        return Response((LIFF_STATIC / name).read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/ledger/admin")
    async def admin_page() -> Response:
        enabled()
        return page("admin.html")

    @app.get("/liff/ledger/invite")
    async def invite_page() -> Response:
        enabled()
        return page("invite.html")

    @app.get("/liff/admin.js")
    async def admin_js() -> Response:
        enabled()
        return script("admin.js")

    @app.get("/liff/invite.js")
    async def invite_js() -> Response:
        enabled()
        return script("invite.js")

    def run_admin(action: str, data: dict, uid: str) -> dict:
        """變更在 db.write()（list 不開寫入交易）；提交後用唯讀 snapshot 讀整份資料（擁有者後台規格 §5.5）。"""
        msg, ok, invite = None, True, None
        if action != "list":
            with db.write() as conn:
                out = _admin_change(conn, action, data, uid)
            if "_status" in out:
                return out
            msg, ok, invite = out["message"], out["ok"], out["invite"]
        return {**admin_view(), "ok": ok, "message": msg, "invite": invite}

    def _admin_change(conn, action: str, data: dict, uid: str) -> dict:
        msg, ok, invite = None, True, None
        if action in ("approve", "reject", "revoke", "restore", "invite_cancel"):
            target = _pos_int(data.get("id"))
            if target is None:
                return {"_status": 400, "error": "格式不對"}
            fn = {"approve": hosts.approve_request, "reject": hosts.reject_request, "revoke": hosts.revoke_host,
                  "restore": hosts.restore_host, "invite_cancel": hosts.cancel_invite}[action]
            msg = fn(conn, target, uid)
        elif action == "invite":
            note, req = data.get("note") or "", data.get("req")
            if not isinstance(note, str) or len(note) > 100 or not (isinstance(req, str) and _REQ_RE.fullmatch(req)):
                return {"_status": 400, "error": "格式不對"}
            limit = hosts.valid_max_groups(data.get("max_groups", hosts.DEFAULT_MAX_GROUPS))
            if limit is None:
                return {"_status": 400, "error": "群組數上限要是 1–10 的整數"}
            invite, msg = hosts.create_invite(conn, settings, uid, note, req, max_groups=limit)
            ok = invite is not None
        elif action == "set_limit":
            target, limit = _pos_int(data.get("id")), hosts.valid_max_groups(data.get("max_groups"))
            if target is None or limit is None:
                return {"_status": 400, "error": "群組數上限要是 1–10 的整數"}
            ok, msg = hosts.set_max_groups(conn, target, limit, uid)
        elif action in ("group_suspend", "group_resume"):
            ref = data.get("gid")
            if not (isinstance(ref, str) and hosts.GROUP_REF_RE.fullmatch(ref)):
                return {"_status": 400, "error": "格式不對"}
            fn = hosts.suspend_group if action == "group_suspend" else hosts.resume_group
            ok, msg = fn(conn, settings, ref, uid)
        return {"ok": ok, "message": msg, "invite": invite}

    def admin_view() -> dict:
        """整份後台資料：hosts.admin_data、用量、系統狀態（DB 部分）在同一個唯讀交易；檔案類在交易外讀。
        用量、系統狀態算不出來 → 該欄 null（只寫 log，管理者區照常）。"""
        now = datetime.now(UTC)
        with db.snapshot() as conn:
            out = hosts.admin_data(conn, settings)
            out["usage"] = _safe("用量", lambda: admin_usage.build(conn, settings, now))
            system = _safe("系統狀態", lambda: system_status.db_part(conn, settings, now))
        out["system"] = _safe("系統狀態", lambda: system_status.finish(system, settings, now)) if system else None
        return out

    @app.post("/liff/api/admin")
    async def admin_api(request: Request) -> Response:
        enabled()
        data = await _json_body(request)
        if isinstance(data, tuple):
            return err(*data)
        action = data.get("action")
        if action not in ADMIN_ACTIONS:
            return err(400, "格式不對")
        try:
            uid, _ = await liff.identity(verifier, data["idToken"])
        except Exception:
            log.info("後台 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗或已過期，請關掉後台重新開啟")
        if not settings.is_global_owner(uid):
            log.warning("非擁有者嘗試開後台")
            return err(403, hosts.OWNER_ONLY)
        out = await asyncio.to_thread(run_admin, action, data, uid)
        if "_status" in out:
            return err(out["_status"], out["error"])
        return JSONResponse(out, headers=NO_STORE)

    @app.post("/liff/api/invite")
    async def invite_api(request: Request) -> Response:
        enabled()
        data = await _json_body(request)
        if isinstance(data, tuple):
            return err(*data)
        token = data.get("i")
        if not isinstance(token, str) or liff.check_token(settings, token, purpose="invite") is None:
            return err(403, hosts.INVITE_BAD)
        try:
            uid, name = await liff.identity(verifier, data["idToken"])
        except Exception:
            log.info("邀請頁 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉頁面重新開啟")

        def run() -> tuple[str, str]:
            with db.write() as conn:
                return hosts.redeem_invite(conn, settings, token, uid, name)
        status, text = await asyncio.to_thread(run)
        if status == "invalid":
            return err(403, text)
        if status == "used":
            return err(409, text)
        out = {"status": status, "message": text, "botName": settings.bot_name or "", "addFriendUrl": None}
        basic = None
        if line is not None and not dev:           # 本機預覽（ledger_dev）不連 LINE
            try:
                basic = await line.bot_basic_id()
                out["botName"] = out["botName"] or await line.bot_name() or ""
            except Exception:
                basic = None
        if basic:
            out["addFriendUrl"] = "https://line.me/R/ti/p/" + quote(basic, safe="")
        return JSONResponse(out, headers=NO_STORE)


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
