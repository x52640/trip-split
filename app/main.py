"""FastAPI 入口：POST /webhook；設定 LIFF 時另開 GET /liff/add(.js)、POST /liff/api/form（唯讀），
以及同一個 LIFF app 子路徑的加入網頁 GET /liff/add/join、/liff/join.js、POST /liff/api/join，
家人朋友網頁 GET /liff/add/family、/liff/family.js、POST /liff/api/family（VM-06），
匯款與還款網頁 GET /liff/add/repay、/liff/repay.js、POST /liff/api/repay（JS-01），
逐項分網頁 GET /liff/add/items、/liff/items.js、POST /liff/api/items（會讀收據品項存起來）、/liff/api/items/draft（存選擇；都不改帳）；
存自己的收款帳號 POST /liff/api/remit（RI-01；LIFF 裡唯一會寫成員資料的路徑），
設定網頁 GET /liff/add/setup、/liff/setup.js、POST /liff/api/setup（除了 /liff/api/remit 都唯讀；2026-12-16）；
設定網頁帳本（LIFF_LEDGER_ID）時另開 GET /liff/ledger(.js)、POST /liff/api/ledger、GET /liff/receipt/<簽章>（唯讀），
最終報告 POST /liff/api/report-link、GET /liff/report/<簽章>（下載頁）與 /liff/report/<簽章>/html|xlsx（唯讀；report.py），
以及同一個 LIFF app 子路徑的擁有者後台與群組管理者邀請頁：GET /liff/ledger/admin、/liff/ledger/invite、
/liff/admin.js、/liff/invite.js，POST /liff/api/admin、/liff/api/invite（hosts.py；2026-12-16）。
說明網頁一律開：GET /help、/help.js（公開靜態手冊，不含帳務或個人資料；help_page.py；2026-12-16）。
健康檢查 GET /healthz：固定回 {"ok":true}（no-store，不查 DB；擁有者後台規格 §5.6）。
其他路徑與方法一律 404。

啟動：uvicorn --factory app.main:create_app --host 127.0.0.1 --port 8790
"""

from __future__ import annotations

import asyncio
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

from . import admin_ai, admin_usage, group_conf, hosts, item_drafts, ledger, ledger_web, liff, report, system_status
from .config import Settings
from .db import Database, finish_job, migrate, utc_iso
from .extractor import Extractor
from .extractor.claude_cli import BACKUP_MODELS, PRIMARY_MODELS, Backup, ClaudeCliExtractor
from .extractor.openai_auth import ChatGPTLogin
from .extractor.openai_client import ChatGPTClient
from .line_client import LineClient
from .notify import Notifier
from .usage import AlertConfig, UsageRecorder
from .webhook_http import WEBHOOK_MAX_BODY, verify_signature  # noqa: F401 — 轉出，舊的 import 照用
from .webhook_http import webhook_body as _webhook_body
from .fx_rates import FxClient
from .worker import Worker, deadline_for, event_type_of

log = logging.getLogger(__name__)
NOTIFY_WAIT_SEC = 3          # 關機時等 Telegram 通知最多幾秒


def setup_event(settings: Settings, ev: dict) -> bool:
    """未啟用群組也要收的事件（SPEC §16-8；2026-12-16 起不分人）：bot 被邀進群組（join）、任何人 @我 的文字、
    任何人按的 cmd=setup… 按鈕、到期刪除的 cmd=purge… 按鈕（settlement-report §5.4：停用、暫停、撤銷中也要能
    延後／現在就刪）。誰能做什麼由 worker 判斷。"""
    if ev.get("type") == "join":
        return True
    if not (ev.get("source") or {}).get("userId"):
        return False
    if ev.get("type") == "postback":
        data = (ev.get("postback") or {}).get("data")
        return isinstance(data, str) and data.startswith(("cmd=setup", "cmd=purge"))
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
    每個事件先更新 bot 在不在群組（_bot_presence）；刪除中的群組（delete_requested_at）一律不收。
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
        deleting: dict[str, bool] = {}
        for eid, gid, etype, payload, event_at, setup, ev in rows:
            if gid not in enabled:
                gs = conn.execute("SELECT enabled, delete_requested_at FROM group_settings WHERE group_id=?",
                                  (gid,)).fetchone()
                enabled[gid] = bool(gs and gs["enabled"])
                deleting[gid] = bool(gs and gs["delete_requested_at"])
            _bot_presence(conn, gid, eid, etype, event_at)
            if deleting[gid]:
                # 刪除中的群組（管理員已按〔確定刪除〕）：新事件一律不收（不排隊、不存內容；§5.5）
                log.info("刪除中的群組，略過事件 type=%s", etype)
                continue
            if not enabled[gid]:
                if etype == "memberLeft" and _left_while_disabled(conn, ev, eid, gid, event_at, now):
                    continue
                if setup is None:
                    # 只記 groupId 供管理員設定，不記訊息內容
                    log.warning("未啟用群組 groupId=%s", gid)
                    continue
                payload = setup                     # 只存回啟用卡需要的欄位
            group_conf.ensure_group(conn, gid, now)
            # 重送：OR IGNORE，不重設 first_received_at、不延長時限
            inserted += conn.execute(
                "INSERT OR IGNORE INTO event_jobs (webhook_event_id, group_id, event_type, "
                "payload_json, event_at, first_received_at, deadline_at, state, updated_at) "
                "VALUES (?,?,?,?,?,?,?,'queued',?)",
                (eid, gid, etype, payload, event_at, now, deadline, now),
            ).rowcount
    return inserted


def _bot_presence(conn, gid: str, eid: str, etype: str, event_at: str) -> None:
    """bot 在不在群組（settlement-report §5.5a）：bot 被踢的 leave 事件 → bot_left_at＝事件時間；
    這個群組其他的事件（代表 bot 還在）→ 清掉。只改已有的 group_settings 列（啟用、未啟用都算），不建新列。
    LINE 重送的舊事件不能把狀態改回去：已經收過的事件（event_jobs 有這個 id）不看；leave 只在比這個群組收過的
    所有事件都晚時才寫（重邀後的 join 早就排進 event_jobs）；清除只認比 bot_left_at 晚的事件。"""
    if conn.execute("SELECT 1 FROM event_jobs WHERE webhook_event_id=?", (eid,)).fetchone():
        return
    if etype == "leave":
        conn.execute(
            "UPDATE group_settings SET bot_left_at=? WHERE group_id=? AND bot_left_at IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM event_jobs WHERE group_id=? AND event_at>?)",
            (event_at, gid, gid, event_at))
    else:
        conn.execute("UPDATE group_settings SET bot_left_at=NULL WHERE group_id=? AND bot_left_at<?",
                     (gid, event_at))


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
    group_conf.ensure_group(conn, gid, now)
    took = conn.execute(
        "INSERT OR IGNORE INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
        "first_received_at, deadline_at, state, reply_status, updated_at) "
        "VALUES (?,?,'memberLeft',?,?,?,NULL,'completed','skipped',?)",
        (eid, gid, json.dumps(payload, ensure_ascii=False), event_at, now, now)).rowcount
    if took == 1:
        left = [m["userId"] for m in payload["left"]["members"]]
        ledger.mark_members_left(conn, gid, left, eid)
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


def build_openai(settings: Settings, db: Database, extractor: Extractor | None) -> ChatGPTClient | None:
    """有設 OPENAI_CREDENTIALS_FILE 才有；用量與通知跟 extractor 用同一組（它沒有就自己建）。"""
    if not settings.openai_credentials_file:
        return None
    recorder = getattr(extractor, "usage", None)
    if not isinstance(recorder, UsageRecorder):
        recorder = UsageRecorder(db, AlertConfig.from_settings(settings), Notifier(
            settings.telegram_bot_token_file, settings.telegram_chat_id, settings.tz_display))
    return ChatGPTClient(ChatGPTLogin(settings.openai_credentials_file, recorder.notifier), recorder)


_TOKEN_PATH = re.compile(r"(/liff/(?:report|receipt)/)[^/?#\s\"]+")


class TokenPathFilter(logging.Filter):
    """uvicorn access log 遮掉路徑裡的簽章（/liff/report/<token>…、/liff/receipt/<token>：30／15 分鐘內拿著就能下載
    的 bearer 連結），換成 ***；路徑其餘部分、方法、狀態碼照留。不關掉 access log。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN_PATH.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        elif isinstance(record.msg, str):
            record.msg = _TOKEN_PATH.sub(r"\1***", record.msg)
        return True


def install_access_log_filter() -> None:
    """掛在 uvicorn.access logger 上（冪等）。uvicorn --factory 先設定 logging 再呼叫 create_app，所以在
    create_app 裡掛不會被 uvicorn 的 dictConfig 蓋掉（dictConfig 只會加 filter，不會清掉既有的）。"""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, TokenPathFilter) for f in logger.filters):
        logger.addFilter(TokenPathFilter())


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
    install_access_log_filter()
    settings = settings or Settings.load()
    db = Database(settings.db_path)
    migrate(settings.db_path)
    group_conf.bootstrap(db, settings)        # ALLOWED_GROUP_IDS → 已啟用（不覆蓋既有設定）
    line = line_client or LineClient(settings.line_channel_access_token)
    fx = fx or FxClient()
    worker = Worker(settings, db, line, extractor if extractor is not None else build_extractor(settings, db),
                    fx)
    openai = build_openai(settings, db, worker.extractor)
    if openai is not None and isinstance(worker.extractor, ClaudeCliExtractor):
        worker.extractor.backup = Backup(openai, settings.openai_model, BACKUP_MODELS, PRIMARY_MODELS)
        worker.prefer_file = settings.llm_prefer_file
    if liff_verifier is None and (settings.liff_enabled or settings.ledger_enabled):
        liff_verifier = liff.LineIdTokenVerifier(settings.line_login_channel_id)

    async def stop_models() -> None:
        try:
            await worker.shutdown()
        finally:
            if hasattr(worker.extractor, "settle"):
                await worker.extractor.settle()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        system_status.record_start(db, settings)     # 啟動時間、版本；清掉上一個程序的 worker 心跳
        worker.recover()
        task = asyncio.create_task(worker.run_forever()) if start_worker else None
        if openai is not None:
            openai.start()
        try:
            yield
        finally:
            # 關機順序（擁有者後台規格 §5.1）：取消主迴圈 → 取消並等進行中的背景工作（被取消的模型呼叫
            # 這時送出 cancelled 用量），再等被搶先的模型呼叫收尾；同時等 ChatGPT 的新權杖存好檔 → 等用量寫入最多 3 秒
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            closing = [stop_models(), *([openai.aclose()] if openai is not None else [])]
            for exc in await asyncio.gather(*closing, return_exceptions=True):      # 一個出錯也要等另一個做完
                if isinstance(exc, BaseException):
                    log.error("關機：收尾出錯", exc_info=exc)
            recorder = getattr(worker.extractor, "usage", None)
            if not isinstance(recorder, UsageRecorder) and openai is not None:
                recorder = openai.usage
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
    app.state.openai = openai

    @app.exception_handler(StarletteHTTPException)
    async def not_found(request: Request, exc: StarletteHTTPException):
        # 錯誤方法（405）也回 404，不透露有哪些路徑
        status = 404 if exc.status_code in (404, 405) else exc.status_code
        return JSONResponse({"detail": "Not Found" if status == 404 else exc.detail}, status_code=status)

    @app.post("/webhook")
    async def webhook(request: Request) -> Response:
        body = await _webhook_body(request)
        if isinstance(body, int):
            return Response(status_code=body)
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

    _liff_routes(app, settings, db, liff_verifier, line, worker)
    _ledger_routes(app, settings, db, liff_verifier, ledger_dev)
    _host_routes(app, settings, db, liff_verifier, ledger_dev, line, worker.extractor)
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
ITEMS_MAX_BODY = 16384            # 逐項分草稿：60 樣各選十幾個人，比別的表單大
NOT_MEMBER = "你還不是這個群組已登記的旅伴：先在群組 @我 加入"
REMIT_EXPIRED = "連結無效或已過期，請回群組 @我 收款帳號 重新開啟"
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
RECEIPT_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Referrer-Policy": "no-referrer"}


async def _token_body(request: Request, limit: int = LIFF_MAX_BODY) -> tuple[str, str] | tuple[int, str]:
    """LIFF API 的 body {t, idToken} → (t, idToken)；不合 → (HTTP 狀態, 錯誤訊息)。"""
    try:
        if int(request.headers.get("content-length") or 0) > limit:
            return 413, "資料太大"
    except ValueError:
        return 400, "格式不對"
    body = await request.body()
    if len(body) > limit:
        return 413, "資料太大"
    try:
        data = json.loads(body)
        token, id_token = data["t"], data["idToken"]
        if not (isinstance(token, str) and isinstance(id_token, str) and 0 < len(id_token) <= 3000):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return 400, "格式不對，請回群組重新開啟"
    return token, id_token


async def _expense_body(request: Request, limit: int = LIFF_MAX_BODY
                        ) -> tuple[str, str, int | None, str | None] | tuple[int, str]:
    """記帳／修改表單、逐項分的 body {t, idToken, e?, tr?} → (t, idToken, 帳號碼, 旅程記號)；不合 → (HTTP 狀態, 錯誤訊息)。"""
    parsed = await _token_body(request, limit)
    if isinstance(parsed[0], int):
        return parsed
    bad = (400, "格式不對，請回群組重新開啟")
    data = json.loads(await request.body())
    seq = data.get("e")                                # 〔✏️ 修改〕〔🧾 逐項分〕開的才有：要改的帳號碼
    if seq is not None:
        if isinstance(seq, bool) or not isinstance(seq, (int, str)) or not str(seq).isdecimal() \
                or not 0 < int(seq) < 10**9:
            return bad
        seq = int(seq)
    trip = data.get("tr")                              # 連結的旅程記號（§5.7a；舊連結沒帶）
    if trip is not None and not (isinstance(trip, str) and len(trip) <= 32):
        return bad
    return *parsed, seq, trip


def _liff_routes(app: FastAPI, settings: Settings, db: Database, verifier, line=None, worker=None) -> None:
    """LIFF 記帳表單。沒設定 LIFF 時這些路徑也是 404。API 只讀：寫入一律走群組訊息＋webhook；
    只有 /liff/api/remit（自己的收款帳號，不能進聊天室）直接寫，/liff/api/items 會讓 worker 讀收據品項存起來、
    /liff/api/items/draft 存選了什麼等群組訊息來拿（都不改帳）。"""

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
        parsed = await _expense_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token, seq, trip = parsed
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
            edit = await asyncio.to_thread(liff.edit_data, db, gs, gid, user_id, seq, trip)
            if edit is None:                               # 上一趟（或刪除重邀前）的按鈕：不給改新旅程的同號帳
                return err(403, f"這個修改按鈕已過期或無效（可能是上一趟的帳）。\n"
                                f"回群組打「@我 改 #{seq}」，我會給你一顆新的〔✏️ 修改〕按鈕。")
            if isinstance(edit, str):
                return err(409, edit)
            # form_data 與 edit_data 是兩次讀取：中間有人加入、改名 → 表單上的名字跟版本記號對不上，請他重開
            # （同名＝None 不在這裡擋：送出時才回「有兩位成員都叫…」）
            # 兩個方向都比：表單上的人要對到同一人；版本記號裡的人（啟用＋這筆原本的人）也要在表單上
            shown = {m["id"] for m in out["members"]} | {m["id"] for m in edit["inactive"]} | {edit["payer"]["id"]}
            if (any(edit["nameIds"].get(m["name"], -1) not in (None, m["id"]) for m in out["members"])
                    or any(v is not None and v not in shown for v in edit["nameIds"].values())):
                return err(409, liff.EDIT_ROSTER_MOVED)
            gone = {m["id"] for m in edit["inactive"]}          # 兩次讀取之間被停用的人：只當「已停用」顯示
            out["members"] = [m for m in out["members"] if m["id"] not in gone]
            out["defaultIds"] = [i for i in out["defaultIds"] if i not in gone]
            out["edit"] = edit
        return JSONResponse(out, headers=NO_STORE)

    # ---- 逐項分網頁：https://liff.line.me/{LIFF_ID}/items?t=…&e=編號&tr=… → /liff/add/items（add.js 轉過來）----

    @app.get("/liff/add/items")
    async def items_page() -> Response:
        enabled()
        html = (LIFF_STATIC / "items.html").read_text(encoding="utf-8").replace("{{LIFF_ID}}", settings.liff_id)
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/items.js")
    async def items_js() -> Response:
        enabled()
        return Response((LIFF_STATIC / "items.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    async def items_request(request: Request, limit: int = LIFF_MAX_BODY):
        """逐項分兩支 API 共用的檢查 → (群組, 使用者, 帳號碼, load)；不過 → 錯誤回應。
        load()＝這筆現在的資料（liff.items_data）或錯誤回應。"""
        enabled()
        parsed = await _expense_body(request, limit)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token, seq, trip = parsed
        if seq is None:
            return err(400, "格式不對，請回群組重新開啟")
        expired = (f"這個逐項分按鈕已過期或無效（按鈕 30 天有效，也可能是上一趟的帳）。\n"
                   f"回群組打「@我 改 #{seq}」，我會給你一張新的記帳卡。")
        gid = liff.check_token(settings, token)
        if gid is None or not await asyncio.to_thread(group_conf.enabled_in, db, gid):
            return err(403, expired)                   # 先看群組再驗身分，跟 /liff/api/form 同順序
        try:
            user_id = await verifier(id_token)
        except Exception:
            log.info("逐項分網頁 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉網頁重新開啟")

        async def load() -> dict | JSONResponse:
            """每次都重查：讀品項的那幾秒裡，群組、成員、旅程、帳都可能變了。"""
            gs = await asyncio.to_thread(group_conf.for_group, db, settings, gid)
            if not liff.group_ok(gs, gid):
                return err(403, expired)
            if not await asyncio.to_thread(liff.is_member, db, gid, user_id):
                return err(403, "你還不是這個群組已登記的旅伴：先在群組 @我 我是 你的暱稱")
            out = await asyncio.to_thread(liff.items_data, db, gs, gid, user_id, seq, trip)
            return err(403, expired) if out is None else err(409, out) if isinstance(out, str) else out
        return gid, user_id, seq, load

    @app.post("/liff/api/items")
    async def liff_items_api(request: Request) -> Response:
        """逐項分網頁的資料：讀過就直接回；沒讀過 → worker 在背景讀收據品項，這次請求等一下，還沒好就回 reading
        （網頁再問一次會接上同一次讀取）。誰吃什麼的寫入走群組訊息「🧾 逐項分 …」＋webhook。"""
        checked = await items_request(request)
        if isinstance(checked, Response):
            return checked
        gid, _, seq, load = checked
        out = await load()
        if isinstance(out, dict) and out["state"] == "unread":
            state = await worker.read_items(gid, seq)
            out = await load() if state == "done" else {"state": state}
            if isinstance(out, dict) and out["state"] == "unread":       # 不該發生：說存好了卻沒有
                out = {"state": "failed"}
        return out if isinstance(out, JSONResponse) else JSONResponse(out, headers=NO_STORE)

    @app.post("/liff/api/items/draft")
    async def liff_items_draft_api(request: Request) -> Response:
        """按〔完成〕：body 多帶 picks {"品項編號": [成員編號]}（沒列＝大家）與開頁時的 ver → 存成草稿，回要送進群組的
        文字。不改帳：機器人收到本人在群組發的這段文字，才照草稿改（commands/liff_items.py，全部再驗一次）。"""
        checked = await items_request(request, ITEMS_MAX_BODY)
        if isinstance(checked, Response):
            return checked
        gid, user_id, seq, load = checked
        out = await load()
        if isinstance(out, Response):
            return out
        if out["state"] != "ready":
            return err(409, liff.ITEMS_MISMATCH if out["state"] == "mismatch" else liff.ITEMS_UNREAD.format(seq=seq))
        body = json.loads(await request.body())
        if body.get("ver") != out["ver"]:
            return err(409, liff.ITEMS_STALE.format(seq=seq))
        picks = item_drafts.read_picks(body.get("picks"), out)
        if picks is None:
            return err(400, "格式不對，請回群組重新開啟")
        text = await asyncio.to_thread(item_drafts.save, db, gid, user_id, out, picks)
        if text is None:                               # 剛好停用、結束這趟
            return err(403, "這個逐項分按鈕已過期或無效，請回群組重新開啟")
        return JSONResponse({"text": text}, headers=NO_STORE)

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
        if out["status"] == "joined":                # 「你已經加入了」的畫面多一顆〔👪 幫家人或朋友加入〕（VM-06）
            out["family"] = liff.family_path(settings, gid)
        return JSONResponse(out, headers=NO_STORE)

    # ---- 家人朋友網頁（VM-06）：https://liff.line.me/{LIFF_ID}/family?t=…[&m=成員編號] → /liff/add/family ----

    @app.get("/liff/add/family")
    async def family_page() -> Response:
        enabled()
        html = (LIFF_STATIC / "family.html").read_text(encoding="utf-8").replace("{{LIFF_ID}}", settings.liff_id)
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/family.js")
    async def family_js() -> Response:
        enabled()
        return Response((LIFF_STATIC / "family.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    @app.post("/liff/api/family")
    async def liff_family_api(request: Request) -> Response:
        """唯讀：開頁的人加入了沒、新增要用的規則與已被用的名字、他能改的家人朋友（不含 userId）。
        寫入一律走群組訊息「👪 代加入：…」「👪 修改家人朋友…」＋webhook。body 可多帶 m（直接打開那個人的設定）。"""
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        focus = None
        try:
            m = json.loads(await request.body()).get("m")
            if m is not None:
                if isinstance(m, bool) or not isinstance(m, (int, str)) or not str(m).isdigit() \
                        or not 0 < int(m) < 10**9:
                    raise ValueError
                focus = int(m)
        except (ValueError, AttributeError):
            return err(400, "格式不對，請回群組重新開啟")
        gid = liff.check_token(settings, token, purpose="family")
        if gid is not None and not await asyncio.to_thread(group_conf.enabled_in, db, gid):
            gid = None
        if gid is None:
            return err(403, "連結無效或已過期，請回群組按〔👪 幫家人或朋友加入〕重新開啟")
        try:
            user_id, _ = await liff.identity(verifier, id_token)
        except Exception:
            log.info("家人朋友網頁 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉網頁重新開啟")
        from .commands.liff_family import family_data
        gs = await asyncio.to_thread(group_conf.for_group, db, settings, gid)
        out = await asyncio.to_thread(family_data, db, gs, gid, user_id, focus)
        return JSONResponse(out, headers=NO_STORE)

    # ---- 匯款與還款網頁（joint-settlement §5.5，JS-01；remittance-info，RI-01）：https://liff.line.me/{LIFF_ID}/repay?t=… → /liff/add/repay ----

    @app.get("/liff/add/repay")
    async def repay_page() -> Response:
        enabled()
        html = (LIFF_STATIC / "repay.html").read_text(encoding="utf-8").replace("{{LIFF_ID}}", settings.liff_id)
        return Response(html, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/liff/repay.js")
    async def repay_js() -> Response:
        enabled()
        return Response((LIFF_STATIC / "repay.js").read_text(encoding="utf-8"),
                        media_type="text/javascript; charset=utf-8", headers=NO_STORE)

    @app.post("/liff/api/repay")
    async def liff_repay_api(request: Request) -> Response:
        """唯讀：現在的結算裡，開頁的人能登記的轉帳＋每筆要送的訊息、（要付錢的人）收款帳號、自己的收款帳號。
        登記一律走群組訊息「💸 登記還款：…」＋webhook。body 可多帶 mine:true＝只要自己的收款帳號那塊。"""
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        mine = json.loads(await request.body()).get("mine") is True
        expired = REMIT_EXPIRED if mine else "連結無效或已過期，請回群組 @我 結算，再按〔匯款帳號・登記還款〕"
        gid = liff.check_token(settings, token, purpose="repay")
        if gid is None:
            return err(403, expired)
        try:
            user_id, _ = await liff.identity(verifier, id_token)
        except Exception:
            log.info("登記還款網頁 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉網頁重新開啟")
        from .commands.liff_repay import page_data
        out = await asyncio.to_thread(page_data, db, settings, gid, user_id, mine)
        if out == "disabled":
            return err(403, expired)
        if out is None:
            return err(403, NOT_MEMBER)
        return JSONResponse(out, headers=NO_STORE)

    @app.post("/liff/api/remit")
    async def liff_remit_api(request: Request) -> Response:
        """存（兩欄都空＝清除）開頁的人自己的收款帳號：成員只由 ID token 決定，body 其他欄位一律不看。
        log 不記內容與 userId。"""
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        data = json.loads(await request.body())
        gid = liff.check_token(settings, token, purpose="repay")
        if gid is None:
            return err(403, REMIT_EXPIRED)
        try:
            user_id, _ = await liff.identity(verifier, id_token)
        except Exception:
            log.info("收款帳號 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗，請關掉網頁重新開啟")
        from . import remit
        try:
            out = await asyncio.to_thread(remit.save, db, gid, user_id, data.get("bank"), data.get("account"))
        except remit.RemitError as e:
            return err(400, str(e))
        if out == "disabled":
            return err(403, REMIT_EXPIRED)
        if out is None:
            return err(403, NOT_MEMBER)
        from .commands.liff_repay import page_data
        now = await asyncio.to_thread(page_data, db, settings, gid, user_id, True)
        # 停用的人清掉之後就沒有這塊了（page_data 回 None）
        mine = now["mine"] if isinstance(now, dict) else {"bank": "", "account": "", "edit": False}
        return JSONResponse({"ok": True, "mine": mine}, headers=NO_STORE)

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
            conf = group_conf.load(conn, gid, settings)
            if not conf.exists or conf.delete_requested_at or not (conf.enabled or conf.enabled_at):
                return "disabled"                       # 沒有設定、刪除中、從沒啟用過
            me = ledger_web.viewer(conn, gid, user_id)
            if me is None:
                return None
            gs = group_conf.apply(settings, conf)
            if not conf.enabled:                        # 停用／暫停／撤銷：只給〔⬇️ 下載報告〕（Q15），不回帳
                return ledger_web.report_only(conn, gs, gid)
            # repay_url 不放進快照（build 也給報告用）：網頁帳本〔匯款帳號・登記還款〕開的另一個 LIFF app（joint-settlement §5.5）
            return {**ledger_web.build(conn, gs, gid, me["member_id"]), "repay_url": liff.repay_url(gs, gid)}

    @app.post("/liff/api/ledger")
    async def ledger_api(request: Request) -> Response:
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        gid = liff.check_token(settings, token, purpose="ledger")     # 群組狀態在 snapshot 的交易裡看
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

    def receipt(gid: str, seq: int, idx: int, trip: str):
        with db.snapshot() as conn:
            return ledger_web.receipt_file(conn, settings, gid, seq, idx, trip)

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

    # ---- 最終報告（settlement-report §5.6）----

    def report_link(gid: str, user_id: str) -> dict | None | str:
        with db.snapshot() as conn:
            conf = group_conf.load(conn, gid, settings)
            if not report.available(conf):               # 沒有設定、刪除中、從沒啟用過
                return "disabled"
            if ledger_web.viewer(conn, gid, user_id) is None:
                return None
            tr = group_conf.current_trip_ref(conn, gid)
        return report.links(settings, gid, tr) if tr else "disabled"

    @app.post("/liff/api/report-link")
    async def report_link_api(request: Request) -> Response:
        enabled()
        parsed = await _token_body(request)
        if isinstance(parsed[0], int):
            return err(*parsed)
        token, id_token = parsed
        gid = liff.check_token(settings, token, purpose="ledger")
        if gid is None:
            return err(403, "連結無效或已過期，請回群組 @我 帳本 重新開啟")
        try:
            user_id = await verifier(id_token)
        except Exception:
            log.info("報告連結 ID token 驗證失敗")
            return err(401, "LINE 登入驗證失敗或已過期，請關掉帳本重新開啟")
        out = await asyncio.to_thread(report_link, gid, user_id)
        if out == "disabled":
            return err(403, "這個群組的帳本已經不能下載（可能已在刪除），請回群組 @我 看看")
        if out is None:
            return err(403, "只有這個群組已登記的旅伴能下載報告：先在群組 @我 我是 你的暱稱")
        return JSONResponse(out, headers=NO_STORE)

    def report_html(text: str, status: int) -> Response:
        return Response(text, status_code=status, media_type="text/html; charset=utf-8",
                        headers={**NO_STORE, "Content-Security-Policy": report.CSP})

    @app.get("/liff/report/{token}")
    async def report_page(token: str) -> Response:
        enabled()
        group = await asyncio.to_thread(report.group_name_for, db, settings, token)
        if group is None:
            return Response(status_code=404, headers=NO_STORE)      # 簽章、期限、旅程記號、群組狀態：一律 404
        return report_html(report.download_page(token, group), 200)

    @app.get("/liff/report/{token}/{kind}")
    async def report_file(token: str, kind: str) -> Response:
        enabled()
        try:
            out = await asyncio.to_thread(report.generate, db, settings, token, kind)
        except Exception:
            log.exception("報告產生失敗")
            return report_html(report.message_page("報告產生失敗，請稍後再按一次；一直失敗請告訴管理員。",
                                                   "報告產生失敗"), 500)
        if out is None:
            return Response(status_code=404, headers=NO_STORE)
        if out == report.BUSY:
            return report_html(report.message_page(report.BUSY), 429)
        ext = report.KINDS[kind][1]
        return Response(out.body, media_type=out.media_type,
                        headers={**NO_STORE, "Content-Disposition": report.content_disposition(out.filename, ext)})


ADMIN_ACTIONS = {"list", "approve", "reject", "revoke", "restore", "invite", "invite_cancel", "set_limit",
                 "group_suspend", "group_resume", "prefer", "claude_status"}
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


def _host_routes(app: FastAPI, settings: Settings, db: Database, verifier, dev: bool, line,
                 extractor: Extractor | None = None) -> None:
    """擁有者後台（/liff/ledger/admin）與群組管理者邀請頁（/liff/ledger/invite）：放在網頁帳本 LIFF app 的子路徑，
    不用另建 LIFF app。沒設定 LIFF_LEDGER_ID → 一律 404。API 都驗 LIFF ID token；後台另外要是 ADMIN_USER_IDS。"""

    claude_status = app.state.claude_status = admin_ai.ClaudeStatus()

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
        """變更在 db.write()（list、prefer 不開寫入交易）；提交後用唯讀 snapshot 讀整份資料（擁有者後台規格 §5.5）。"""
        msg, ok, invite = None, True, None
        if action == "prefer":                     # 只寫開關檔，不碰資料庫
            out = admin_ai.choose(extractor, settings.llm_prefer_file, data.get("value"))
            if "_status" in out:
                return out
            msg, ok = out["message"], out["ok"]
        elif action != "list":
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
            msg = fn(conn, target, uid, settings.group_deletion == "on") if action == "revoke" \
                else fn(conn, target, uid)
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
            used = _safe("AI 次數", lambda: admin_ai.db_part(conn, settings.tz_display, now)) \
                if admin_ai.enabled(extractor) else None
        out["system"] = _safe("系統狀態", lambda: system_status.finish(system, settings, now)) if system else None
        out["ai"] = _safe("AI 卡", lambda: admin_ai.build(extractor, settings.llm_prefer_file, used, now))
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
        if action == "claude_status":              # 網頁畫完才另外來問，不拖慢 list
            text = await claude_status.text() if admin_ai.enabled(extractor) else ""
            return JSONResponse({"text": text}, headers=NO_STORE)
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
