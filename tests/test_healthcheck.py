"""scripts/healthcheck.py：獨立健康檢查（擁有者後台規格 §5.6）。全部用假 transport、假時鐘，不打真網路。"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app import system_status
from app import usage_stats as us
from app.config import Settings
from app.db import Database, migrate

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
TZ = "Asia/Taipei"
NOW = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)          # 台北 12/18 08:00（還沒到每日彙總時間）
TOKEN = "123456:SECRET-telegram-token"
Disk = namedtuple("Disk", "total used free")


def _load(name: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


hc = _load("healthcheck")


class Net:
    """假網路：本機 /healthz、對外 /healthz、Telegram。status None＝連不上。"""

    def __init__(self):
        self.local: tuple = (200, {"ok": True})
        self.public: tuple = (200, {"ok": True})
        self.tg_status = 200
        self.tg_raise = False
        self.sent: list[str] = []
        self.transport = httpx.MockTransport(self.handle)

    def _reply(self, spec, request):
        status, body = spec
        if status is None:
            raise httpx.ConnectError("connection refused", request=request)
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "127.0.0.1":
            assert request.url.port == 8790 and request.url.path == "/healthz"
            return self._reply(self.local, request)
        if host == "pub.example.com":
            assert request.url.path == "/healthz"
            return self._reply(self.public, request)
        if host == "api.telegram.org":
            if self.tg_raise:
                raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
            if self.tg_status == 200:
                self.sent.append(json.loads(request.content)["text"])
            return httpx.Response(self.tg_status, json={})
        raise AssertionError(f"不該連 {host}")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """資料目錄路徑含空白；.env 設好 DATA_DIR／LEDGER_DB／Telegram／對外網址。"""
    data = tmp_path / "my data dir"
    db = data / "ledger.db"
    migrate(db)
    token = tmp_path / "tg-token"
    token.write_text(TOKEN + "\n", encoding="utf-8")
    dotenv = tmp_path / "test.env"
    dotenv.write_text("\n".join([
        f"DATA_DIR={data}", f"LEDGER_DB={db}", f"TZ_DISPLAY={TZ}", f"TELEGRAM_BOT_TOKEN_FILE={token}",
        "TELEGRAM_CHAT_ID=42", "PUBLIC_BASE_URL=https://pub.example.com", "USAGE_USD_TWD=30",
        "ADMIN_USER_IDS=Uowner", "LINE_CHANNEL_SECRET=s", "LINE_CHANNEL_ACCESS_TOKEN=t", ""]), encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(dotenv))
    for name in ("DATA_DIR", "LEDGER_DB", "TZ_DISPLAY", "TELEGRAM_BOT_TOKEN_FILE", "TELEGRAM_CHAT_ID",
                 "PUBLIC_BASE_URL", "USAGE_USD_TWD", "ADMIN_USER_IDS", "HEALTHCHECK_DAILY_SUMMARY",
                 "CLAUDE_BIN", "CLAUDE_CODE_OAUTH_TOKEN_FILE", "ANTHROPIC_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "0")      # 每日彙總只在彙總的測試裡打開
    monkeypatch.setattr(hc, "FALLBACK_STATE", tmp_path / "logs" / "healthcheck.json")   # 不碰專案真的 logs/
    monkeypatch.setattr(hc.shutil, "disk_usage", lambda p: Disk(100 << 30, 50 << 30, 50 << 30))
    return {"data": data, "db": db, "dotenv": dotenv}


def cfg():
    return hc.load_config()


def iso(dt: datetime) -> str:
    return hc.utc_iso(dt)


def healthy(env, now=NOW, *, worker_age=timedelta(seconds=30), started_age=timedelta(hours=1),
            backup_age=timedelta(hours=2), exit_code=0, mirror="off"):
    conn = sqlite3.connect(env["db"], isolation_level=None)
    conn.execute("INSERT OR REPLACE INTO app_heartbeat (id, started_at, pid, version, worker_at) VALUES (1,?,1,'',?)",
                 (iso(now - started_age), iso(now - worker_age) if worker_age is not None else None))
    conn.close()
    write_backup(env, now, backup_age, exit_code, mirror)


def write_backup(env, now=NOW, age=timedelta(hours=2), exit_code=0, mirror="off"):
    (env["data"] / "backup-status.json").write_text(json.dumps({
        "attempt_at": iso(now - age), "exit": exit_code, "local_ok_at": iso(now - age),
        "local_file": "ledger-x.db", "local_size": 10, "mirror": mirror,
        "error": None if exit_code == 0 else "os_error",
        "source_id": hc.backup.source_id(env["db"])}), encoding="utf-8")


def run(net: Net, now=NOW, beat: bool = True):
    """跑一輪；beat＝先把 worker 心跳更新成 30 秒前（模擬 bot 正常在跑，時間往前推時 worker 不會變異常）。"""
    c = cfg()
    if beat and c.app_db.exists():
        conn = sqlite3.connect(c.app_db, isolation_level=None)
        conn.execute("UPDATE app_heartbeat SET worker_at=? WHERE id=1", (iso(now - timedelta(seconds=30)),))
        conn.close()
    return hc.run_once(c, now, net.transport)


def state(env) -> dict:
    return json.loads((env["data"] / "healthcheck.json").read_text(encoding="utf-8"))


# ---- 每一項 ----

def test_all_ok_writes_state_and_sends_nothing(env):
    healthy(env)
    net = Net()
    r = run(net)
    assert {n: v[0] for n, v in r.results.items()} == dict.fromkeys(hc.ITEMS, "ok")
    assert net.sent == []
    st = state(env)
    # 後台（app/system_status.py）讀頂層 checked_at 判斷健康檢查多久沒跑
    assert system_status._iso_or_none(st["checked_at"]) == iso(NOW)
    assert st["items"]["app"]["observed"] == "ok" and st["items"]["app"]["announced"] == "ok"
    assert not [p for p in env["data"].iterdir() if p.name.endswith(".tmp")]


@pytest.mark.parametrize("local, expect", [
    ((200, {"ok": True}), "ok"),
    ((None, None), "bad"),                      # 連不上
    ((502, {"ok": True}), "bad"),
    ((200, {"ok": False}), "bad"),
    ((200, "<html>ok</html>"), "bad"),          # 代理或錯誤頁回 200 不算正常
    ((200, {"ok": True, "x": 1}), "bad"),
    ((200, {"ok": 1}), "bad"),                  # ok 必須是 JSON true
    ((200, {"ok": "true"}), "bad"),
])
def test_http_checks(env, local, expect):
    healthy(env)
    net = Net()
    net.local = local
    net.public = local
    r = run(net)
    assert r.results["app"][0] == expect and r.results["public"][0] == expect


def test_public_skipped_without_base_url(env, monkeypatch):
    healthy(env)
    monkeypatch.setenv("PUBLIC_BASE_URL", "")      # 環境變數空字串也蓋掉 .env
    assert run(Net()).results["public"][0] == "skip"


def test_worker_check(env):
    c = cfg()
    f = hc.DbFacts(heartbeat=True, started_at=iso(NOW - timedelta(hours=1)), worker_at=iso(NOW - timedelta(seconds=90)))
    assert hc.check_worker(f, NOW)[0] == "ok"
    f.worker_at = iso(NOW - timedelta(minutes=3))
    assert hc.check_worker(f, NOW)[0] == "bad"
    # 剛啟動不到 2 分鐘、還沒有心跳：不算異常
    f = hc.DbFacts(heartbeat=True, started_at=iso(NOW - timedelta(seconds=60)), worker_at=None)
    assert hc.check_worker(f, NOW)[0] == "ok"
    f.started_at = iso(NOW - timedelta(minutes=5))
    assert hc.check_worker(f, NOW)[0] == "bad"
    assert hc.check_worker(hc.DbFacts(), NOW)[0] == "bad"          # 沒有心跳列
    assert hc.check_worker(None, NOW)[0] == "unknown"              # DB 讀不到
    assert c.app_db == env["db"].resolve()


def test_stuck_events(env):
    healthy(env)
    conn = sqlite3.connect(env["db"], isolation_level=None)
    conn.execute("INSERT INTO groups (group_id, name, created_at) VALUES ('Cg', 'g', ?)", (iso(NOW),))
    conn.execute("INSERT INTO event_jobs (webhook_event_id, group_id, event_type, payload_json, event_at, "
                 "first_received_at, state, updated_at) VALUES ('e1','Cg','message','{}',?,?,'processing',?)",
                 (iso(NOW), iso(NOW), iso(NOW - timedelta(minutes=5))))
    conn.close()
    assert run(Net()).results["stuck"][0] == "ok"              # 5 分鐘還不算卡住
    assert run(Net(), NOW + timedelta(minutes=6)).results["stuck"][0] == "bad"
    assert hc.check_stuck(None)[0] == "unknown"


def test_db_unreadable_is_unknown(env):
    healthy(env)
    env["db"].unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(env["db"]) + suffix).unlink(missing_ok=True)
    r = run(Net())
    assert r.results["worker"][0] == "unknown" and r.results["stuck"][0] == "unknown"
    assert r.results["app"][0] == "ok"


def test_db_locked_is_unknown(env, monkeypatch):
    healthy(env)
    monkeypatch.setattr(hc, "DB_TIMEOUT_SEC", 0.05)
    locker = sqlite3.connect(env["db"], isolation_level=None)
    locker.execute("PRAGMA journal_mode=DELETE")                  # 非 WAL 時排他鎖連讀都擋
    locker.execute("BEGIN EXCLUSIVE")
    try:
        r = run(Net(), beat=False)
    finally:
        locker.execute("ROLLBACK")
        locker.close()
    assert r.results["worker"][0] == "unknown"


def test_backup_check(env):
    healthy(env)
    assert run(Net()).results["backup"][0] == "ok"
    write_backup(env, mirror="failed", exit_code=2)
    assert run(Net()).results["backup"][0] == "ok"           # 鏡像失敗／警告不算異常
    write_backup(env, exit_code=1)
    assert run(Net()).results["backup"][0] == "bad"          # 最後一次本機失敗
    write_backup(env, age=timedelta(hours=27))
    assert run(Net()).results["backup"][0] == "bad"          # 超過 26 小時
    (env["data"] / "backup-status.json").write_text("{broken", encoding="utf-8")
    assert run(Net()).results["backup"] == ("bad", "讀不到備份狀態")
    (env["data"] / "backup-status.json").unlink()
    assert run(Net()).results["backup"] == ("bad", "讀不到備份狀態")   # 狀態檔不存在＝異常


def test_disk_check(env, monkeypatch):
    healthy(env)
    monkeypatch.setattr(hc.shutil, "disk_usage", lambda p: Disk(100 << 30, 99 << 30, 1 << 30))
    assert run(Net()).results["disk"][0] == "bad"

    def boom(p):
        raise OSError("no")

    monkeypatch.setattr(hc.shutil, "disk_usage", boom)
    assert run(Net()).results["disk"][0] == "unknown"


# ---- DB 路徑比對、唯讀連線 ----

def test_db_path_comparison(env, tmp_path, monkeypatch):
    healthy(env)
    assert hc.same_db(cfg())
    # 只改 DATA_DIR（LEDGER_DB 沒設＝預設 <專案>/data/ledger.db）→ 備份的不是 bot 用的
    monkeypatch.setenv("LEDGER_DB", "")
    assert not hc.same_db(cfg())
    assert run(Net()).results["backup"][0] == "bad"
    # 只改 LEDGER_DB
    monkeypatch.setenv("LEDGER_DB", str(tmp_path / "other.db"))
    assert not hc.same_db(cfg())
    # 兩者一致（不同寫法、resolve 後同一個檔）
    monkeypatch.setenv("LEDGER_DB", str(env["data"] / "." / "ledger.db"))
    assert hc.same_db(cfg())
    # 兩個都沒設：都落在 <專案>/data/ledger.db
    monkeypatch.setenv("DATA_DIR", "")
    monkeypatch.setenv("LEDGER_DB", "")
    c = cfg()
    assert c.data_dir == (ROOT / "data").resolve() and hc.same_db(c)


def test_readonly_uri_with_space(env):
    assert " " in str(env["db"])
    conn = hc.open_ro(env["db"])
    try:
        assert conn.execute("SELECT COUNT(*) FROM app_heartbeat").fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO app_heartbeat (id) VALUES (1)")
    finally:
        conn.close()


# ---- 通知 ----

def test_two_bad_then_alert_then_remind_after_6h(env):
    healthy(env)
    net = Net()
    net.local = (None, None)
    run(net)
    assert net.sent == []                                     # 第一次異常不發
    run(net, NOW + timedelta(minutes=5))
    assert len(net.sent) == 1 and "⚠️ 異常" in net.sent[0] and "App" in net.sent[0]
    assert "08:00" in net.sent[0]                             # 從第一次異常（台北時間）起
    st = state(env)["items"]["app"]
    assert st["announced"] == "bad" and st["bad_streak"] == 2
    run(net, NOW + timedelta(minutes=10))
    run(net, NOW + timedelta(hours=5))
    assert len(net.sent) == 1                                 # 6 小時內不重發
    run(net, NOW + timedelta(minutes=5, hours=6))
    assert len(net.sent) == 2 and "⏰ 仍然異常" in net.sent[1]


def test_recovery_message_and_retry_on_send_failure(env):
    healthy(env)
    net = Net()
    net.local = (None, None)
    run(net)
    run(net, NOW + timedelta(minutes=5))
    assert len(net.sent) == 1
    net.local = (200, {"ok": True})
    net.tg_status = 500                                       # 恢復通知送不出去
    run(net, NOW + timedelta(minutes=20))
    assert len(net.sent) == 1 and state(env)["items"]["app"]["announced"] == "bad"
    net.tg_status = 200
    run(net, NOW + timedelta(minutes=25))                     # 下一輪照樣比較、補送
    assert len(net.sent) == 2 and "✅ 已恢復" in net.sent[1] and "異常持續 20 分鐘" in net.sent[1]
    st = state(env)["items"]["app"]
    assert st["announced"] == "ok" and st["first_bad_at"] is None
    run(net, NOW + timedelta(minutes=30))
    assert len(net.sent) == 2


def test_alert_send_failure_retries(env):
    healthy(env)
    net = Net()
    net.local = (None, None)
    net.tg_raise = True
    run(net)
    run(net, NOW + timedelta(minutes=5))
    assert state(env)["items"]["app"]["announced"] == "ok"   # 沒送成功不更新
    net.tg_raise = False
    run(net, NOW + timedelta(minutes=10))
    assert len(net.sent) == 1 and "⚠️ 異常" in net.sent[0]


def test_single_blip_not_notified(env):
    healthy(env)
    net = Net()
    net.local = (None, None)
    run(net)
    net.local = (200, {"ok": True})
    run(net, NOW + timedelta(minutes=5))
    assert net.sent == []
    assert state(env)["items"]["app"]["first_bad_at"] is None


def test_three_unknowns_notify(env, monkeypatch):
    healthy(env)
    net = Net()
    monkeypatch.setattr(hc, "read_db", lambda *a, **k: None)
    run(net)
    run(net, NOW + timedelta(minutes=5))
    assert net.sent == []                                     # 未知 2 次還不發
    run(net, NOW + timedelta(minutes=10))
    assert len(net.sent) == 1 and "worker" in net.sent[0] and "讀不到資料庫" in net.sent[0]


def test_token_never_logged(env, capsys):
    healthy(env)
    net = Net()
    net.local = (None, None)
    net.tg_raise = True
    run(net)
    run(net, NOW + timedelta(minutes=5))
    out = capsys.readouterr()
    assert "Telegram 發送失敗" in out.err
    assert TOKEN not in out.out + out.err and "SECRET" not in out.out + out.err


# ---- 暫停 ----

def pause(env, content: str = "", mtime: datetime = NOW):
    path = env["data"] / "healthcheck.pause"
    path.write_text(content, encoding="utf-8")
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def test_pause_suppresses_then_catches_up(env):
    healthy(env)
    pause(env, iso(NOW + timedelta(minutes=30)))
    net = Net()
    net.local = (None, None)
    run(net)
    run(net, NOW + timedelta(minutes=5))
    run(net, NOW + timedelta(minutes=10))
    assert net.sent == []
    st = state(env)["items"]["app"]
    assert st["observed"] == "bad" and st["announced"] == "ok"   # observed 照常更新，announced 不動
    run(net, NOW + timedelta(minutes=35))                         # 暫停結束、仍異常 → 補發
    assert len(net.sent) == 1 and "⚠️ 異常" in net.sent[0]


def test_pause_bad_then_self_healed_sends_nothing(env):
    healthy(env)
    pause(env, iso(NOW + timedelta(minutes=30)))
    net = Net()
    net.local = (None, None)
    run(net)
    run(net, NOW + timedelta(minutes=5))
    net.local = (200, {"ok": True})
    run(net, NOW + timedelta(minutes=10))
    run(net, NOW + timedelta(minutes=40))
    assert net.sent == []


def test_pause_recovery_deferred_until_pause_ends(env):
    healthy(env)
    net = Net()
    net.local = (None, None)
    run(net)
    run(net, NOW + timedelta(minutes=5))
    assert len(net.sent) == 1
    pause(env, "", NOW + timedelta(minutes=6))                    # 空檔＝修改時間＋30 分鐘
    net.local = (200, {"ok": True})
    run(net, NOW + timedelta(minutes=10))
    assert len(net.sent) == 1
    run(net, NOW + timedelta(minutes=40))
    assert len(net.sent) == 2 and "✅ 已恢復" in net.sent[1]


def test_pause_file_rules(env, capsys):
    path = env["data"] / "healthcheck.pause"
    assert hc.pause_until(path, TZ) is None                       # 不存在
    pause(env, "2026-12-18T10:00:00+08:00")
    assert hc.pause_until(path, TZ) == datetime(2026, 12, 18, 2, 0, tzinfo=UTC)
    pause(env, "2026-12-18T10:00:00Z")
    assert hc.pause_until(path, TZ) == datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    pause(env, "2026-12-18T10:00")                                # 沒時區＝TZ_DISPLAY（台北）
    assert hc.pause_until(path, TZ) == datetime(2026, 12, 18, 2, 0, tzinfo=UTC)
    pause(env, "2027-06-01T00:00:00+00:00")                       # 遠期 → 修改時間＋24 小時
    assert hc.pause_until(path, TZ) == NOW + timedelta(hours=24)
    pause(env, "")                                                # touch 出來的空檔
    assert hc.pause_until(path, TZ) == NOW + timedelta(minutes=30)
    pause(env, "下班前別吵")                                       # 看不懂 → 修改時間＋30 分鐘，寫 log
    assert hc.pause_until(path, TZ) == NOW + timedelta(minutes=30)
    assert "暫停檔內容看不懂" in capsys.readouterr().err
    pause(env, "2026-12-18T10:00:00Z")
    os.chmod(path, 0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("以 root 執行，無法模擬讀檔失敗")
        assert hc.pause_until(path, TZ) == NOW + timedelta(minutes=30)   # 讀檔失敗也照規則、不中止
        assert "讀不到暫停檔" in capsys.readouterr().err
    finally:
        os.chmod(path, 0o600)
    # 過期就當沒有
    pause(env, "", NOW - timedelta(hours=1))
    assert not hc.paused(cfg(), NOW)
    pause(env, "", NOW)
    assert hc.paused(cfg(), NOW + timedelta(minutes=29))


# ---- 每日彙總 ----

SUMMARY_NOW = datetime(2026, 12, 18, 1, 30, tzinfo=UTC)    # 台北 09:30


def add_usage(env, rows):
    db = Database(env["db"])
    with db.write() as conn:
        conn.execute("INSERT INTO hosts (line_user_id, display_name, note, status, created_at, updated_at) "
                     "VALUES ('Ufriend', '小明', '同事', 'approved', 'x', 'x')")
        for gid, name, owner in (("Ca", "日本行", "Ufriend"), ("Cb", "聚餐", None), ("Cc", "露營", "Uowner"),
                                 ("Cd", "韓國", "Ufriend")):
            conn.execute("INSERT INTO groups (group_id, name, created_at) VALUES (?,?,?)", (gid, name, "x"))
            conn.execute("INSERT INTO group_settings (group_id, enabled, owner_user_id, updated_at) VALUES (?,1,?,'x')",
                         (gid, owner))
        for at, gid, kind, cost in rows:
            conn.execute("INSERT INTO llm_usage (at, group_id, kind, route, model, outcome, input_tokens, "
                         "output_tokens, cache_read_tokens, cache_write_tokens, cost_usd) "
                         "VALUES (?,?,?,'subscription','m','ok',1,1,0,0,?)", (at, gid, kind, cost))
    return db


def usage_rows():
    y = "2026-12-17T03:00:00.000Z"          # 台北 12/17（昨天）
    rows = [(y, "Ca", "image", 0.04)] * 5 + [(y, "Cb", "text", 0.01)] * 3 + [(y, "Cc", "fx", 0.02)] * 2
    rows += [(y, "Cd", "text", None)] + [(y, None, "text", 0.01)]
    rows += [("2026-12-12T03:00:00.000Z", "Ca", "image", 0.04)] * 14     # 前 7 天
    rows += [("2026-12-18T01:00:00.000Z", "Ca", "image", 0.04)] * 9      # 今天，不算
    return rows


def test_daily_summary_content_matches_admin_stats(env, monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "1")
    healthy(env, SUMMARY_NOW)
    db = add_usage(env, usage_rows())
    net = Net()
    run(net, SUMMARY_NOW)
    assert len(net.sent) == 1
    text = net.sent[0]
    with db.snapshot() as conn:
        y = us.summary(conn, SUMMARY_NOW, TZ)["yesterday"]     # 後台彙總區用的同一組函式
    assert y["calls"] == 12
    assert f"昨日彙總（12/17）" in text
    assert (f"用量：{y['calls']} 次模型呼叫（讀圖 {y['image']}／文字 {y['text']}／換匯 {y['fx']}），"
            f"約 ${y['cost_usd']:.2f}／NT${y['cost_usd'] * 30:,.0f}") in text
    assert "前 7 天平均 2.0 次／天" in text
    assert f"另有 {y['cost_missing']} 次沒有金額" in text
    assert "1. 「日本行」小明（同事） 5 次" in text
    assert "2. 「聚餐」我 3 次" in text and "3. 「露營」我 2 次" in text
    assert "韓國" not in text
    assert "各檢查項都正常" in text and "最後一次本機備份：12/18 07:30（沒設鏡像）" in text
    assert "模型路由：讀圖停用" in text and "過去 24 小時失敗事件：0" in text
    assert "Ufriend" not in text and "「Ca" not in text
    # 一天只發一次
    run(net, SUMMARY_NOW + timedelta(minutes=5))
    assert len(net.sent) == 1


def test_daily_summary_timing_and_retry(env, monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "1")
    healthy(env, SUMMARY_NOW)
    net = Net()
    run(net, NOW)                                          # 台北 08:00：還沒到
    assert net.sent == []
    net.tg_status = 500
    run(net, SUMMARY_NOW)                                  # 送失敗 → 下次再試
    assert state(env)["summary_day"] is None
    net.tg_status = 200
    run(net, SUMMARY_NOW + timedelta(minutes=5))
    assert len(net.sent) == 1 and state(env)["summary_day"] == "2026-12-18"
    run(net, SUMMARY_NOW + timedelta(days=1))              # 隔天 09:30 再發
    assert len(net.sent) == 2
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "0")
    run(net, SUMMARY_NOW + timedelta(days=2))
    assert len(net.sent) == 2


def test_daily_summary_when_app_down_and_db_unreadable(env, monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "1")
    healthy(env, SUMMARY_NOW)
    env["db"].unlink()
    net = Net()
    net.local = (None, None)
    run(net, SUMMARY_NOW)
    text = net.sent[0]
    assert "app 沒有回應" in text and "用量：讀不到資料庫" in text
    assert "過去 24 小時失敗事件：讀不到資料庫" in text and "worker：未知" in text


def test_daily_summary_without_usage_stats_module(env, monkeypatch):
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "1")
    healthy(env, SUMMARY_NOW)
    monkeypatch.setattr(hc, "usage_stats", None)            # import app.usage_stats 失敗
    net = Net()
    r = run(net, SUMMARY_NOW)
    assert r.results["worker"][0] == "ok"                   # 其他檢查照跑
    assert "用量：讀不到（統計模組載入失敗）" in net.sent[0]


def test_daily_summary_routed_mode(env, monkeypatch, tmp_path):
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "1")
    healthy(env, SUMMARY_NOW)
    monkeypatch.setenv("CLAUDE_BIN", "/bin/claude")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_FILE", "/x/token")
    monkeypatch.setenv("ANTHROPIC_API_KEY_FILE", "/x/key")
    conn = sqlite3.connect(env["db"], isolation_level=None)
    conn.execute("UPDATE llm_route SET mode='api' WHERE id=1")
    conn.close()
    net = Net()
    run(net, SUMMARY_NOW)
    assert "模型路由：訂閱＋API（目前：API）" in net.sent[0]


# ---- 設定 ----

def test_three_settings_agree_including_empty_env(env, monkeypatch, tmp_path):
    """同一份 .env＋同一組環境變數（含空字串）：app、backup、healthcheck 取到的值一致。"""
    other = tmp_path / "other data"
    monkeypatch.setenv("DATA_DIR", str(other))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")              # 空字串：蓋掉 .env 的 42
    monkeypatch.setenv("TZ_DISPLAY", "Asia/Tokyo")
    monkeypatch.setenv("PUBLIC_BASE_URL", "")
    monkeypatch.chdir(ROOT)
    app = Settings.load()
    c = cfg()
    assert c.data_dir == app.data_dir == other.resolve()
    assert c.telegram_chat_id == app.telegram_chat_id == hc.backup.setting("TELEGRAM_CHAT_ID") == ""
    assert c.tz == app.tz_display == hc.backup.setting("TZ_DISPLAY") == "Asia/Tokyo"
    assert c.public_base_url == app.public_base_url == ""
    assert c.telegram_token_file == app.telegram_bot_token_file
    assert c.usd_twd == app.usage_usd_twd == 30
    assert c.admin_user_ids == app.admin_user_ids
    assert hc.llm_mode(c) == system_status.llm_mode(app)


def test_script_entry_loads_only_usage_stats(tmp_path):
    """用實際的腳本入口（scripts/healthcheck.py 自己的 sys.path 設法）在乾淨直譯器載入：
    app.usage_stats 拿得到，其他 app.* 一個都不載入。"""
    code = ("import runpy, sys\n"
            f"g = runpy.run_path({str(SCRIPTS / 'healthcheck.py')!r}, run_name='probe')\n"
            "assert g['usage_stats'] is not None\n"
            "print(sorted(m for m in sys.modules if m == 'app' or m.startswith('app.')))\n")
    out = subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, capture_output=True, text=True,
                         env={"PATH": os.environ.get("PATH", ""), "ENV_FILE": str(tmp_path / "none.env")},
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['app', 'app.usage_stats']"


def test_help_runs_without_network(capsys):
    assert hc.main(["--help"]) == 0
    assert "健康檢查" in capsys.readouterr().out


def test_telegram_unconfigured_logs_once(env, monkeypatch, capsys):
    healthy(env, SUMMARY_NOW)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    monkeypatch.setenv("HEALTHCHECK_DAILY_SUMMARY", "1")
    net = Net()
    net.local = (None, None)
    for minutes in (0, 5, 10, 15):
        run(net, SUMMARY_NOW + timedelta(minutes=minutes))
    out = capsys.readouterr().out
    assert net.sent == []
    assert out.count("⚠️ 異常") == 1 and out.count("昨日彙總") == 1


# ---- codex review 修正 ----

def test_public_base_url_malformed_is_bad_not_abort(env, monkeypatch):
    """網址格式錯（httpx.InvalidURL 不是 HTTPError）→ 對外那項異常，其他檢查照跑。"""
    healthy(env)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.com:abc")
    r = run(Net())
    assert r.results["public"][0] == "bad"
    assert {n: v[0] for n, v in r.results.items() if n != "public"} == dict.fromkeys(
        [n for n in hc.ITEMS if n != "public"], "ok")


def test_local_unexpected_exception_is_bad(env):
    healthy(env)
    net = Net()

    def boom(request):
        if request.url.host == "127.0.0.1":
            raise RuntimeError("weird")
        return net.handle(request)

    r = hc.run_once(cfg(), NOW, httpx.MockTransport(boom))
    assert r.results["app"][0] == "bad" and r.results["worker"][0] == "ok"


def test_data_dir_missing_still_counts_streak(env, monkeypatch, tmp_path):
    """DATA_DIR 不存在：先建目錄再存狀態檔，連續兩輪異常照樣發通知。"""
    healthy(env)
    missing = tmp_path / "gone" / "data"
    monkeypatch.setenv("DATA_DIR", str(missing))
    net = Net()
    net.local = (None, None)
    hc.run_once(cfg(), NOW, net.transport)
    assert (missing / "healthcheck.json").exists()
    hc.run_once(cfg(), NOW + timedelta(minutes=5), net.transport)
    assert len(net.sent) == 1 and "⚠️ 異常" in net.sent[0]


def test_data_dir_unwritable_uses_fallback(env, monkeypatch, tmp_path):
    healthy(env)
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("以 root 執行，無法模擬不可寫")
        monkeypatch.setenv("DATA_DIR", str(ro / "data"))
        net = Net()
        net.local = (None, None)
        hc.run_once(cfg(), NOW, net.transport)
        assert hc.FALLBACK_STATE.exists() and not (ro / "data").exists()
        hc.run_once(cfg(), NOW + timedelta(minutes=5), net.transport)
        assert len(net.sent) == 1 and "⚠️ 異常" in net.sent[0]
        assert json.loads(hc.FALLBACK_STATE.read_text())["items"]["app"]["announced"] == "bad"
    finally:
        os.chmod(ro, 0o700)


def test_load_state_takes_newer_of_two(env, tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps({"checked_at": iso(NOW), "summary_day": "old", "items": {}}))
    b.write_text(json.dumps({"checked_at": iso(NOW + timedelta(minutes=5)), "summary_day": "new", "items": {}}))
    assert hc.load_state(a, b)["summary_day"] == "new"
    assert hc.load_state(b, a)["summary_day"] == "new"
    assert hc.load_state(a, tmp_path / "none.json")["summary_day"] == "old"


def test_backup_status_from_other_db_is_bad(env):
    """backup.py --db 指定別的 DB 也會寫同一個狀態檔：source_id 對不上或沒有 → 備份項異常。"""
    healthy(env)
    assert run(Net()).results["backup"][0] == "ok"
    path = env["data"] / "backup-status.json"
    raw = json.loads(path.read_text())
    raw["source_id"] = hc.backup.source_id(env["data"] / "other.db")
    path.write_text(json.dumps(raw))
    assert run(Net()).results["backup"] == ("bad", "備份狀態檔不是 bot 用的資料庫的備份")
    del raw["source_id"]                            # 舊版備份程式寫的檔
    path.write_text(json.dumps(raw))
    assert run(Net()).results["backup"][0] == "bad"


def test_backup_script_status_matches_healthcheck(env, capsys):
    """真的跑 backup.py：寫出的 source_id 跟健康檢查對 app DB 算的一樣；--db 指定別的 DB 就對不上。"""
    healthy(env)
    assert hc.backup.main(["--backup-dir", str(env["data"] / "backups")]) == 0
    assert run(Net()).results["backup"][0] == "ok"
    other = env["data"] / "copy" / "ledger.db"
    other.parent.mkdir()
    import shutil as _sh
    _sh.copy(env["db"], other)
    (other.parent / "backup-status.json").write_text((env["data"] / "backup-status.json").read_text())
    assert hc.backup.main(["--db", str(other), "--backup-dir", str(env["data"] / "b2")]) == 0
    assert json.loads((other.parent / "backup-status.json").read_text())["source_id"] != \
        hc.backup.source_id(env["db"])


def test_backup_status_read_beside_resolved_db(env, tmp_path, monkeypatch):
    """<DATA_DIR>/ledger.db 是指到別處的符號連結：backup.py 把狀態檔寫在真正的 DB 旁邊，健康檢查也從那裡讀。"""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    env["db"].rename(real_dir / "ledger.db")
    env["db"].symlink_to(real_dir / "ledger.db")
    write_backup(dict(env, data=real_dir))
    status = hc.read_backup_status(cfg())
    assert status is not None and status["source_id"] == hc.backup.source_id(env["db"])
