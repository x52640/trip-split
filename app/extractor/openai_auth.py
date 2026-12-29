"""ChatGPT 的登入憑證：讀檔、更新權杖、保持登入（openai-fallback 規格 §5.11）。

- 憑證檔由 scripts/openai_login.py 產生；同一份檔可能有好幾個程序在用，更新時用「<憑證檔>.lock」排隊。
- 更新用的權杖只能用一次：請求一送出，就要做到新權杖存好檔為止，中途停掉整個登入就失效。
  所以更新整段在自己的執行緒裡做，呼叫的人被取消、逾時、關機都打斷不了它。
- log、通知、錯誤訊息都不放權杖。
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import re
import shlex
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable

import httpx

from .. import notify
from ..notify import Notifier

log = logging.getLogger(__name__)

TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
RESOURCE = "https://api.openai.com/v1"

REFRESH_BELOW = timedelta(seconds=60)    # 要用時剩不到這麼久就當場更新
KEEP_AFTER = timedelta(days=1)           # 上次更新滿一天就更新（更新用的權杖 30 天到期，每次更新重算）
CHECK_EVERY_SEC = 3600
REFRESH_TIMEOUT = 10                     # 更新請求從頭到尾
LOCK_WAIT_SEC = 15
LOCK_POLL_SEC = 0.05
SAVE_TRIES = 3
SAVE_RETRY_SEC = 0.5
CLOSE_WAIT_SEC = 15                      # 關機時等已經送出的更新存好檔
NOTICE_SEC = 3600                        # 同一種通知最多每小時一則
# 官方列的「更新權杖不能用了」：只能重新登入
DEAD_CODES = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
              "refresh_token_invalidated", "refresh_token_reused"}
LATER, DEAD, OTHER = "later", "dead", "other"


# ---- 憑證檔（scripts/openai_login.py 也用） ----

class Fail(Exception):
    """登入或更新沒成功；訊息可以直接印（不含授權碼與權杖）。"""


def safe_code(value) -> str:
    """對方回的錯誤代碼：長得像代碼才印，其他一律不印。"""
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,60}", value) else "沒有代碼"


def error_code(resp: httpx.Response) -> str:
    """權杖端點的錯誤代碼（{"error": "x"} 或 {"error": {"code": "x"}}）。"""
    try:
        err = resp.json().get("error")
    except (ValueError, AttributeError):
        return safe_code(None)
    return safe_code(err.get("code") if isinstance(err, dict) else err)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def when(value) -> datetime | None:
    """時間：Unix 秒數或 ISO 字串；沒給 → None。"""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)) or value.isdigit():
            return datetime.fromtimestamp(float(value), UTC)
        t = datetime.fromisoformat(value)
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        raise Fail("憑證檔的時間看不懂") from None


def save_json(path: Path, data: dict) -> None:
    """0600 的暫存檔寫完、fsync，再換上；中途失敗不動原本的檔。"""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")      # mkstemp 建出來就是 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _token_ok(value) -> bool:
    """夾了換行之類的字，HTTP 套件的錯誤訊息會把整個權杖印出來。"""
    return isinstance(value, str) and re.fullmatch(r"[\x21-\x7e]+", value) is not None


def load_cred(path: Path) -> dict:
    try:
        cred = json.loads(path.read_text(encoding="utf-8"))
        tokens = [cred[k] for k in ("access_token", "refresh_token", "client_id", "subject")]
    except OSError as exc:
        raise Fail(f"讀不到憑證檔（{exc.strerror}）") from None
    except (ValueError, KeyError, TypeError):
        raise Fail("憑證檔的內容不對") from None
    if not all(_token_ok(t) for t in tokens) or not cred.get("expires_at"):
        raise Fail("憑證檔的內容不對")
    return cred


def open_lock(path: Path):
    """更新用的鎖檔（還沒鎖）；path 要先 resolve，所有程序才會是同一把。"""
    return open(os.open(f"{path}.lock", os.O_CREAT | os.O_RDWR, 0o600), "r+")


# ---- 更新 ----

class NotRenewed(Fail):
    """沒更新成。kind：LATER＝下次再試就好；DEAD＝要重新登入；OTHER＝要通知。cred：更新時用的那份。"""

    def __init__(self, kind: str, why: str, cred: dict | None = None):
        super().__init__(why)
        self.kind, self.cred = kind, cred


def _time_or_none(value) -> datetime | None:
    try:
        return when(value)
    except Fail:
        return None


def renewed(cred: dict, got: dict, now: datetime) -> dict:
    """權杖端點的回應 → 換好新權杖的憑證。access_token 以外的欄位怪怪的也要存：舊的已經作廢了。"""
    seconds = got.get("expires_in")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds < 10 ** 9:
        seconds = 3600
    refresh = got.get("refresh_token")
    return {**cred, "access_token": got["access_token"],
            "refresh_token": refresh if _token_ok(refresh) else cred["refresh_token"],
            "expires_in": seconds,
            "scopes": sorted(got["scope"].split()) if isinstance(got.get("scope"), str) else cred.get("scopes"),
            "saved_at": iso(now), "expires_at": iso(now + timedelta(seconds=seconds)),
            "earliest_refresh_at": got.get("earliest_refresh_at")}


class ChatGPTLogin:
    """一份憑證檔。credential() 拿能用的憑證；start()／aclose() 開關每小時的檢查。

    transport、now、clock、sleep 給測試換掉用。"""

    def __init__(self, path: str | Path, notifier: Notifier | None = None, *,
                 transport: httpx.AsyncBaseTransport | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.path = Path(path)
        self.notifier = notifier or Notifier()
        self.clock = clock
        self._transport, self._now, self._sleep = transport, now, sleep
        self._dead: set[str] = set()                       # 不能再用的 refresh token
        self._noticed: dict[str, float] = {}               # 每種通知上次發的時間
        self.rejected: str | None = None                   # 最近一次問就被 HTTP 401 退回的 access token（有問成功就清掉）
        self._closing = False
        self._renewing: asyncio.Task | None = None         # 正在跑的更新（同時最多一個）
        self._keeper: asyncio.Task | None = None
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="chatgpt-login")

    @property
    def closing(self) -> bool:
        return self._closing

    # ---- 給外面用 ----

    async def credential(self) -> dict:
        """能用的憑證：每次都重讀檔，快到期就當場更新。沒有能用的 → Fail。"""
        if self._closing:
            raise Fail("關機中")
        cred = await self._read()
        if not self._expiring(cred):
            return cred
        try:
            return await self._renew(cred)
        except Fail:
            if when(cred["expires_at"]) > self._now():      # 沒更新成，但手上的還能用
                return cred
            raise

    def failed(self) -> bool:
        """現在要不要重新登入（後台顯示用；讀檔、不通知、不更新）。"""
        try:
            cred = load_cred(self._file())
            when(cred["expires_at"])
        except (Fail, OSError, RuntimeError):              # RuntimeError：路徑或內容怪到解不開
            return True
        return cred["refresh_token"] in self._dead or cred["access_token"] == self.rejected

    def notice(self, kind: str, text: str) -> None:
        """同一種通知每小時最多一則。"""
        now, last = self.clock(), self._noticed.get(kind)
        if last is not None and now - last < NOTICE_SEC:
            log.warning("ChatGPT 登入有問題（%s）；一小時內已通知過", kind)
            return
        self._noticed[kind] = now
        self._send(text)

    @staticmethod
    def login_command(cred: dict) -> str:
        """重新登入的指令（沒有權杖）。"""
        return shlex.join([".venv/bin/python", "scripts/openai_login.py", "--host-id",
                           str(cred.get("ext_agent_host_id")), "--client-id", cred["client_id"],
                           "--subject", cred["subject"], "--out", "openai.json"])

    def start(self) -> None:
        """開始每小時檢查（第一次馬上做）。"""
        self._keeper = asyncio.get_running_loop().create_task(self._keep())

    async def aclose(self) -> None:
        """關機：停掉檢查，還在等鎖的放棄，已經送出的等到存好檔。"""
        self._closing = True
        if self._keeper is not None:
            self._keeper.cancel()
            await asyncio.wait({self._keeper})
        if self._renewing is not None and not self._renewing.done():
            _, left = await asyncio.wait({self._renewing}, timeout=CLOSE_WAIT_SEC)
            if left:
                log.error("關機：ChatGPT 的權杖更新 %s 秒內沒做完", CLOSE_WAIT_SEC)
        self._pool.shutdown(wait=False)

    # ---- 什麼時候更新 ----

    def _expiring(self, cred: dict) -> bool:
        return when(cred["expires_at"]) - self._now() < REFRESH_BELOW

    def _old(self, cred: dict) -> bool:
        """滿一天沒更新，而且對方說可以更新了。"""
        now, saved, earliest = self._now(), _time_or_none(cred.get("saved_at")), \
            _time_or_none(cred.get("earliest_refresh_at"))
        return (saved is None or now - saved >= KEEP_AFTER) and (earliest is None or now >= earliest)

    async def _keep(self) -> None:
        while True:
            try:
                cred = await self._read()
                if self._old(cred):
                    await self._renew(cred)
            except Fail as exc:
                log.warning("ChatGPT 保持登入：%s", exc)
            except Exception as exc:   # noqa: BLE001 — 這次不行下個小時再看
                log.warning("ChatGPT 保持登入失敗（%s）", type(exc).__name__)
            await asyncio.sleep(CHECK_EVERY_SEC)

    async def _read(self) -> dict:
        def read() -> dict:
            cred = load_cred(self._file())
            when(cred["expires_at"])                       # 看不懂也算壞掉
            return cred
        try:
            return await asyncio.to_thread(read)
        except Fail as exc:
            self.notice("file", notify.msg_openai_file(str(exc)))
            raise

    def _file(self) -> Path:
        return self.path.expanduser().resolve()

    # ---- 怎麼更新 ----

    async def _renew(self, cred: dict) -> dict:
        """更新一次；已經有人在更新就等同一個結果。等的人被取消，更新照樣做完。"""
        if self._closing:
            raise Fail("關機中")
        if self._renewing is None or self._renewing.done():
            if cred["refresh_token"] in self._dead:
                raise Fail("登入失效了，要重新登入")
            self._renewing = asyncio.get_running_loop().create_task(self._renew_task())
        got = await asyncio.shield(self._renewing)
        if isinstance(got, Fail):
            raise got
        return got

    async def _renew_task(self) -> dict | Fail:
        """跑完整個更新並通知。失敗用回傳的：等的人都走了，丟例外就沒人收。"""
        try:
            return await asyncio.get_running_loop().run_in_executor(self._pool, self._renew_now)
        except NotRenewed as exc:
            failed = exc
        except Fail as exc:                                # 拿到鎖之後檔案變成壞的
            self.notice("file", notify.msg_openai_file(str(exc)))
            return exc
        except Exception as exc:   # noqa: BLE001 — 例外文字可能有權杖，只留種類
            failed = NotRenewed(OTHER, type(exc).__name__)
        log.warning("ChatGPT 權杖沒有更新：%s", failed)
        if failed.kind == DEAD and failed.cred["refresh_token"] not in self._dead:
            self._dead.add(failed.cred["refresh_token"])
            self._send(notify.msg_openai_login_dead(str(failed), self.login_command(failed.cred)))
        elif failed.kind == OTHER:
            self.notice("refresh", notify.msg_openai_refresh_failed(str(failed)))
        return failed

    def _renew_now(self) -> dict:
        """在執行緒裡：排隊 → 重讀檔 → 送出 → 存檔 → 放鎖。"""
        path = self._file()
        with self._locked(path):
            cred = load_cred(path)
            if not (self._expiring(cred) or self._old(cred)):
                return cred                                # 等鎖的時候別的程序更新過了
            if cred["refresh_token"] in self._dead:
                raise NotRenewed(LATER, "登入失效了，要重新登入")
            if self._closing:
                raise NotRenewed(LATER, "關機中")
            new = renewed(cred, self._post(cred), self._now())
            self._save(path, new, cred)
            return new

    @contextlib.contextmanager
    def _locked(self, path: Path):
        try:
            lock = open_lock(path)
        except OSError as exc:
            raise NotRenewed(OTHER, f"開不了鎖檔（{exc.strerror}）") from None
        with lock:
            start = self.clock()
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if self._closing:
                        raise NotRenewed(LATER, "關機中") from None
                    if self.clock() - start >= LOCK_WAIT_SEC:
                        raise NotRenewed(LATER, f"等了 {LOCK_WAIT_SEC} 秒還輪不到更新") from None
                    self._sleep(LOCK_POLL_SEC)
            yield

    def _post(self, cred: dict) -> dict:
        """送一次更新請求 → 有新 access_token 的回應。"""
        async def send() -> httpx.Response:
            async with asyncio.timeout(REFRESH_TIMEOUT), \
                    httpx.AsyncClient(transport=self._transport, timeout=None) as http:
                return await http.post(TOKEN_URL, data={
                    "grant_type": "refresh_token", "client_id": cred["client_id"],
                    "refresh_token": cred["refresh_token"], "resource": RESOURCE})

        loop = asyncio.new_event_loop()                    # httpx 自己的時限是每個階段各算，要用這個才管得到整個請求
        try:
            resp = loop.run_until_complete(send())
        except (httpx.HTTPError, TimeoutError) as exc:
            raise NotRenewed(LATER, f"連線失敗（{type(exc).__name__}）") from None
        finally:
            loop.close()                                   # 不用 asyncio.run：它會等查網址的執行緒，超過時限
        if resp.status_code >= 500:
            raise NotRenewed(LATER, f"HTTP {resp.status_code}")
        if resp.status_code != 200:
            code = error_code(resp)
            raise NotRenewed(DEAD if code in DEAD_CODES else OTHER, f"HTTP {resp.status_code}，{code}", cred)
        try:
            got = resp.json()
        except ValueError:
            got = None
        if not isinstance(got, dict) or not _token_ok(got.get("access_token")):
            raise NotRenewed(OTHER, "回應裡沒有新的權杖")
        return got

    def _save(self, path: Path, new: dict, old: dict) -> None:
        for left in range(SAVE_TRIES - 1, -1, -1):
            try:
                return save_json(path, new)
            except Exception as exc:   # noqa: BLE001 — 舊權杖已經作廢，什麼錯都要再試
                log.warning("ChatGPT 的新權杖存不進去（%s），還會試 %d 次", type(exc).__name__, left)
                if left:
                    self._sleep(SAVE_RETRY_SEC)
        raise NotRenewed(DEAD, "新權杖存不進檔案，舊的已經作廢", old)

    def _send(self, text: str) -> None:
        try:
            self.notifier.send(text)
        except Exception:   # noqa: BLE001 — 通知失敗不影響更新
            log.warning("通知排程失敗", exc_info=True)
