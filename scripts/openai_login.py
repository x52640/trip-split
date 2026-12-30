#!/usr/bin/env python3
"""登入 ChatGPT（Sign in with ChatGPT），把憑證存成一個檔。在擁有者的電腦跑。

    第一次：  .venv/bin/python scripts/openai_login.py --host-id urn:uuid:<uuid4> --out openai.json
    重新登入：.venv/bin/python scripts/openai_login.py --host-id urn:uuid:<同一個> --out openai.json \\
                  --client-id <上次的 client_id> --subject <上次的 subject>
    其他：[--name Splitty] [--port 1455]

- --host-id 是「要用這份憑證的那台機器」的代號，在那台機器上產生，重新登入時要給同一個。
- 流程：本機先開好接收 → 開瀏覽器按同意 → 換權杖 → 驗 ID token 的簽章與內容 → 確認有 ChatGPT 方案的權限 → 存檔（0600）。
- --out 已經有檔就不做。憑證檔只能有一份：搬到另一台後，這裡的要刪掉（兩台都更新權杖會讓登入失效）。
- 存檔跟正式程式共用 app/extractor/openai_auth.py。
- 畫面與錯誤訊息都不會有授權碼或權杖。結束碼：0 存好了；1 沒成功；2 參數不對；130 自己中斷。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import sys
import threading
import uuid
import webbrowser
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from app.extractor.openai_auth import RESOURCE, TOKEN_URL, Fail, error_code, iso, safe_code, save_json  # noqa: E402

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = ISSUER + "/api/accounts/authorize"
JWKS_URL = ISSUER + "/.well-known/jwks.json"
FIRST_CLIENT = "dynamic_agent_client"          # 第一次登入的入口，不是發下來的 client_id
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPE = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
CALLBACK = "/auth/callback"
WAIT_SEC = 600
# PKCS#1 v1.5 裡 SHA-256 的固定開頭（RFC 8017 §9.2）
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


# ---- 接收瀏覽器帶回來的結果 ----

class Receiver:
    """只聽 127.0.0.1；第一個 state 正確的回呼放進 got，其他的回錯誤頁、繼續等。"""

    def __init__(self, port: int, state: str):
        got: queue.Queue[dict[str, str]] = queue.Queue()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urlsplit(self.path)
                query = dict(parse_qsl(url.query))
                if url.path != CALLBACK:
                    self.page(404, "沒有這一頁")
                elif not hmac.compare_digest(query.get("state", "").encode(), state.encode()):
                    self.page(400, "這不是這次登入的結果，請用終端機印的網址重開")
                else:
                    try:
                        self.page(200, "收到了，請回終端機看結果。這一頁可以關掉。")
                    finally:
                        got.put(query)

            def page(self, status: int, text: str) -> None:
                body = f"<!doctype html><meta charset=utf-8><p>{text}</p>".encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:          # 預設會把整個網址（含授權碼）印出來
                pass

        try:
            # 一條連線一個執行緒：瀏覽器會先開空的連線佔著
            self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError as exc:
            raise Fail(f"開不了 127.0.0.1:{port}（{exc.strerror}），換一個 --port") from None
        self.got = got
        self.uri = f"http://127.0.0.1:{self.server.server_address[1]}{CALLBACK}"

    def __enter__(self) -> "Receiver":
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()

    def wait(self, seconds: float) -> dict[str, str]:
        try:
            return self.got.get(timeout=seconds)
        except queue.Empty:
            raise Fail(f"等了 {seconds / 60:.0f} 分鐘沒有收到同意，請重跑") from None


def read_callback(query: dict[str, str], client_id: str | None) -> tuple[str, str]:
    """→（授權碼, 發下來的 client_id）。client_id：重新登入時原本的那個，第一次＝None。state 已經比過。"""
    if query.get("iss", ISSUER) != ISSUER:
        raise Fail("回來的 iss 不是 OpenAI，停止")
    if "error" in query:
        raise Fail(f"沒有同意或被拒絕（{safe_code(query['error'])}）")
    issued = query.get("client_id") or client_id
    if not issued or issued == FIRST_CLIENT or not re.fullmatch(r"[\w.\-]{1,200}", issued, re.ASCII):
        raise Fail("沒有拿到發下來的 client_id，登入不完整")
    if client_id and issued != client_id:
        raise Fail("回來的 client_id 跟 --client-id 不同，停止")
    if not query.get("code"):
        raise Fail("沒有拿到授權碼")
    return query["code"], issued


# ---- 驗 ID token ----

def b64url(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def check_signature(signed: bytes, sig: bytes, key: dict) -> bool:
    """RS256：解出來的整段要跟自己組的 PKCS#1 v1.5 填充逐位元組相同（不能只找裡面的雜湊）。"""
    n, e = (int.from_bytes(b64url(key[k]), "big") for k in ("n", "e"))
    size = (n.bit_length() + 7) // 8
    if n.bit_length() < 2048 or len(sig) != size:
        return False
    tail = SHA256_PREFIX + hashlib.sha256(signed).digest()
    want = b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail
    return hmac.compare_digest(pow(int.from_bytes(sig, "big"), e, n).to_bytes(size, "big"), want)


def verify_id_token(token: str, keys: list[dict], client_id: str, nonce: str, now: float,
                    subject: str | None = None) -> dict:
    """→ ID token 的內容；有一項不對就 Fail。subject：重新登入時要是同一個人。"""
    try:
        head, body, sig = token.split(".")
        header, claims, signature = json.loads(b64url(head)), json.loads(b64url(body)), b64url(sig)
        alg, kid = header["alg"], header["kid"]
        if alg != "RS256":
            raise Fail("ID token 的簽章方式不是 RS256")
        key = next((k for k in keys if k.get("kid") == kid and k.get("kty") == "RSA"), None)
        if key is None:
            raise Fail("找不到 ID token 用的公鑰")
        signed_ok = check_signature(f"{head}.{body}".encode(), signature, key)
        aud, azp, exp = claims.get("aud"), claims.get("azp"), claims.get("exp")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Fail("ID token 的格式不對") from None
    if not signed_ok:
        raise Fail("ID token 的簽章不對")
    if claims.get("iss") != ISSUER:
        raise Fail("ID token 的 iss 不對")
    auds = aud if isinstance(aud, list) else [aud]
    if client_id not in auds or azp not in (None, client_id) or (len(auds) > 1 and azp is None):
        raise Fail("ID token 不是發給這個 client_id 的")
    if not isinstance(exp, (int, float)) or exp <= now:
        raise Fail("ID token 過期了（電腦時間準嗎？）")
    if claims.get("nonce") != nonce:
        raise Fail("ID token 的 nonce 不對")
    if not claims.get("sub") or not isinstance(claims["sub"], str):
        raise Fail("ID token 沒有 sub")
    if subject is not None and claims["sub"] != subject:
        raise Fail("登入的不是同一個帳號（sub 跟 --subject 不同）")
    return claims


# ---- 主流程 ----

def get_keys(http: httpx.Client) -> list[dict]:
    try:
        resp = http.get(JWKS_URL)
        keys = resp.json()["keys"] if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        keys = None
    if not isinstance(keys, list):
        raise Fail("拿不到 OpenAI 的公鑰，等一下再試")
    return keys


def exchange(http: httpx.Client, form: dict[str, str]) -> dict:
    try:
        resp = http.post(TOKEN_URL, data=form)
    except httpx.HTTPError as exc:
        raise Fail(f"換權杖時連線失敗（{type(exc).__name__}）") from None
    if resp.status_code != 200:
        raise Fail(f"換權杖失敗（HTTP {resp.status_code}，{error_code(resp)}）")
    try:
        got = resp.json()
        if all(isinstance(got[k], str) and got[k] for k in ("access_token", "id_token")) and got["expires_in"] > 0:
            return got
    except (ValueError, KeyError, TypeError):
        pass
    raise Fail("換權杖的回應少了欄位")


def login(a: argparse.Namespace, http: httpx.Client, open_browser, wait: float) -> None:
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    keys = get_keys(http)                                  # 先拿：連不上就不用白按一次同意
    with Receiver(a.port, state) as receiver:
        ask = {"client_id": a.client_id or FIRST_CLIENT, "ext_agent_host_id": a.host_id, "response_type": "code",
               "redirect_uri": receiver.uri, "scope": SCOPE, "resource": RESOURCE, "state": state, "nonce": nonce,
               "code_challenge_method": "S256", "code_challenge":
                   base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()}
        if not a.client_id:
            ask["agent_name_hint"] = a.name
        url = f"{AUTHORIZE_URL}?{urlencode(ask)}"
        print(f"瀏覽器會打開 ChatGPT 的同意頁；沒打開就自己貼這個網址（{wait / 60:.0f} 分鐘內）：\n\n{url}\n", flush=True)
        open_browser(url)
        query = receiver.wait(wait)
        uri = receiver.uri
    code, client_id = read_callback(query, a.client_id)
    again = f"--client-id {client_id}"                     # 之後才失敗：下次用同一個 client_id，不要再註冊一個
    try:
        got = exchange(http, {"grant_type": "authorization_code", "client_id": client_id, "code": code,
                              "code_verifier": verifier, "redirect_uri": uri, "resource": RESOURCE})
        now = datetime.now(UTC)
        claims = verify_id_token(got["id_token"], keys, client_id, nonce, now.timestamp(), a.subject)
        again += f" --subject {claims['sub']}"
        scopes = sorted(str(got.get("scope") or "").split())
        if PLAN_SCOPE not in scopes:
            raise Fail(f"沒有給使用 ChatGPT 方案的權限（{PLAN_SCOPE}），沒有存檔")
        if not isinstance(got.get("refresh_token"), str) or not got["refresh_token"]:
            raise Fail("沒有拿到更新用的權杖，沒有存檔")
        if a.out.exists():
            raise Fail(f"{a.out} 已經有檔，沒有存檔")
        save_json(a.out, {
            "email": claims.get("email"), "issuer": ISSUER, "subject": claims["sub"], "client_id": client_id,
            "ext_agent_host_id": a.host_id, "id_token": got["id_token"], "access_token": got["access_token"],
            "refresh_token": got["refresh_token"], "token_type": got.get("token_type", "Bearer"),
            "expires_in": got["expires_in"], "scopes": scopes, "saved_at": iso(now),
            "expires_at": iso(now + timedelta(seconds=got["expires_in"])),
            "earliest_refresh_at": got.get("earliest_refresh_at")})
    except OSError as exc:
        raise Fail(f"存檔失敗（{exc.strerror}）\n下次重新登入請加：{again}") from None
    except Fail as exc:
        raise Fail(f"{exc}\n下次重新登入請加：{again}") from None
    print(f"登入成功，存在 {a.out}\n重新登入時要用：{again}")


def host_id(text: str) -> str:
    try:
        parsed = uuid.UUID(text.removeprefix("urn:uuid:"))
    except ValueError:
        parsed = None
    if parsed is None or parsed.version != 4 or text != f"urn:uuid:{parsed}":
        raise argparse.ArgumentTypeError("要是 urn:uuid:<uuid4>（小寫）")
    return text


def main(argv: list[str] | None = None, http: httpx.Client | None = None, open_browser=webbrowser.open,
         wait: float = WAIT_SEC) -> int:
    """http、open_browser、wait 給測試換掉用。"""
    ap = argparse.ArgumentParser(description="登入 ChatGPT，存憑證檔")
    ap.add_argument("--host-id", type=host_id, required=True, help="要用這份憑證的那台機器的代號（urn:uuid:<uuid4>）")
    ap.add_argument("--out", type=Path, required=True, help="憑證檔要存在哪；已經有檔就不做")
    ap.add_argument("--name", default="Splitty", help="第一次登入時同意頁上顯示的名字")
    ap.add_argument("--port", type=int, default=1455)
    ap.add_argument("--client-id", help="重新登入：上次發的 client_id")
    ap.add_argument("--subject", help="重新登入：上次的 subject")
    a = ap.parse_args(argv)
    if bool(a.client_id) != bool(a.subject):
        ap.error("--client-id 和 --subject 要一起給")
    a.out = a.out.expanduser().absolute()
    if a.out.exists() or a.out.is_symlink():
        ap.error(f"{a.out} 已經有檔，不覆蓋")
    if not os.access(a.out.parent, os.W_OK):
        ap.error(f"{a.out.parent} 不存在或不能寫")
    try:
        with http or httpx.Client(timeout=30) as client:
            login(a, client, open_browser, wait)
        return 0
    except Fail as exc:
        print(f"沒有成功：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中斷，沒有存檔", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
