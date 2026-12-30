"""scripts/openai_login.py：登入流程、ID token 檢查、存檔。HTTP 與瀏覽器都是假的，只有本機 127.0.0.1 的接收是真的。"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import openai_login as ol  # noqa: E402

# 只給測試簽名用的 RSA 金鑰，沒有用在任何地方
N = int(
    "cd5577077eaea8b97c33fafb55e9b1108077c93490bc58f2119d557d1548f7f7606851b1a823147e70f8545baeb7287496f8"
    "1ea7b81fe18ad6185f8f07aa2dbe2eefb8ca7ef1398bf6f5d1f4325788b0538a71a381f80a5d92af3bb13c187096559461d8"
    "954700b829cc285ccb077cce80aa6cdbe824cf1be00791845601cfd5174b9fd3fee35091bcde63afbf176b05f273efb1c491"
    "3de5b5a8289c2e423b3420203c1510b7fc69d351eda0ef00ff1d794551c7fc89424a5d8646a7406773b4a92245d078e59943"
    "27982bffcaa8dbeb63e044c120fa728af3e84f6fd7a278940ca249e8e836482685b07c293d0593db55c25fc9adb3f1dd929c"
    "ae0c84ece5ab", 16)
D = int(
    "2b21a8bf23e39933f6dca7957d96792e5e3464e29f6af0f74eaf1df2d53291e3d196182c9951c51c4a4512d9af6009f2a6dd"
    "515ff686ef13347290a01acf448c8e8f72e1afef08babddf251b202b362b3a2dfaa42462893145184a11aa545e5202b4d558"
    "d635c0c421d053f6f6c888a88b380e32a34a7e83961200ebf83ea92f8c459e34880d340c1fa8e1aa16f7d5cbdaf868ca9cd8"
    "0627446145ada03e19b470c96fec1b0d67810af4007d58f1903825c9ddf3db06c90f6ab762333337c6c1564264f644c07fc5"
    "8fc506d9fe9431aacb3b3998c77d7f84d9ba86a9ccb6c74cd25d1a78a8f6ee80bad28e096b66172e9c1f196db711b45348d6"
    "3deeb4a1891", 16)
E = 65537
HOST = "urn:uuid:3f2b8c1e-7d4a-4c55-9b1e-0a6d5e2f7c10"
SECRETS = ("the-auth-code", "the-access-token", "the-refresh-token")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def num(v: int) -> str:
    return b64(v.to_bytes((v.bit_length() + 7) // 8, "big"))


KEY = {"kid": "k1", "kty": "RSA", "n": num(N), "e": num(E)}


def pad(tail: bytes, size: int = 256) -> bytes:
    return b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail


def token(claims: dict, header: dict | None = None, block=None) -> str:
    """block：給雜湊、回要簽的整段（預設是正確的填充）。"""
    signed = ".".join(b64(json.dumps(p).encode()) for p in (header or {"alg": "RS256", "kid": "k1"}, claims))
    em = (block or (lambda h: pad(ol.SHA256_PREFIX + h)))(hashlib.sha256(signed.encode()).digest())
    return signed + "." + b64(pow(int.from_bytes(em, "big"), D, N).to_bytes(256, "big"))


def claims(**kw) -> dict:
    return {"iss": ol.ISSUER, "aud": "app_1", "exp": time.time() + 600, "nonce": "n1", "sub": "user-1",
            "email": "me@example.com", **kw}


class OpenAI:
    """假的 OpenAI：公鑰、換權杖；browse＝假的瀏覽器，按同意後帶著結果回本機。"""

    def __init__(self):
        self.asked: dict[str, str] = {}
        self.exchanges: list[dict[str, str]] = []
        self.answer: dict = {}             # 蓋掉換權杖回應的欄位；值是 None＝拿掉
        self.claims: dict = {}
        self.back: dict = {}               # 蓋掉回呼的參數；值是 None＝拿掉
        self.status = 200
        self.pages: list[tuple[int, str]] = []
        self.before = lambda uri: None     # 正確的回呼之前先做的事
        self.id_token = ""
        self.raises: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://auth.openai.com/.well-known/jwks.json":
            return httpx.Response(200, json={"keys": [{"kid": "old", "kty": "RSA"}, KEY]})
        assert str(request.url) == "https://auth.openai.com/api/accounts/oauth/token" and request.method == "POST"
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        self.exchanges.append(dict(parse_qsl(request.content.decode())))
        if self.raises:
            raise self.raises
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "invalid_grant", "error_description": "the-auth-code"})
        self.id_token = token(claims(nonce=self.asked["nonce"], **self.claims))
        body = {"access_token": "the-access-token", "refresh_token": "the-refresh-token", "id_token": self.id_token,
                "token_type": "Bearer", "expires_in": 3600, "earliest_refresh_at": 1790033000,
                "scope": "openid email chatgpt.tokens.use.direct", **self.answer}
        return httpx.Response(200, json={k: v for k, v in body.items() if v is not None})

    def get(self, url: str) -> None:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                self.pages.append((r.status, r.read().decode()))
        except urllib.error.HTTPError as exc:
            self.pages.append((exc.code, exc.read().decode()))

    def browse(self, url: str) -> None:
        self.url = url
        self.asked = {k: v for k, (v,) in parse_qs(urlsplit(url).query).items()}
        uri = self.asked["redirect_uri"]
        self.before(uri)
        back = {"code": "the-auth-code", "state": self.asked["state"], "client_id": "app_1", **self.back}
        self.get(uri + "?" + urlencode({k: v for k, v in back.items() if v is not None}))


@pytest.fixture
def api():
    return OpenAI()


@pytest.fixture
def run(api, tmp_path, capsys):
    out = tmp_path / "openai.json"

    def go(*extra, wait=5.0):
        code = ol.main(["--host-id", HOST, "--out", str(out), "--port", "0", *extra],
                       http=httpx.Client(transport=httpx.MockTransport(api.handler)), open_browser=api.browse, wait=wait)
        io = capsys.readouterr()
        text = io.out + io.err + "".join(p for _, p in api.pages)
        assert not [s for s in (*SECRETS, api.id_token or "the-id-token") if s in text]      # 每個情況都不准印出權杖
        assert list(tmp_path.glob(".openai.json*")) == []                         # 沒有留下暫存檔
        return code, io.out + io.err, json.loads(out.read_text()) if out.exists() else None
    go.out = out
    return go


AGAIN = ("--client-id", "app_1", "--subject", "user-1")


def test_first_login_saves_the_credential(api, run):
    before = time.time()
    code, text, saved = run()
    assert code == 0 and str(run.out) in text and "app_1" in text and api.url in text
    assert api.url.startswith("https://auth.openai.com/api/accounts/authorize?")
    asked = dict(api.asked)
    port = urlsplit(asked["redirect_uri"]).port
    challenge, state, nonce = (asked.pop(k) for k in ("code_challenge", "state", "nonce"))
    assert asked == {
        "client_id": "dynamic_agent_client", "agent_name_hint": "Splitty", "ext_agent_host_id": HOST,
        "response_type": "code", "redirect_uri": f"http://127.0.0.1:{port}/auth/callback",
        "scope": "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct",
        "resource": "https://api.openai.com/v1", "code_challenge_method": "S256"}
    (sent,) = api.exchanges
    verifier = sent.pop("code_verifier")
    assert sent == {"grant_type": "authorization_code", "client_id": "app_1", "code": "the-auth-code",
                    "redirect_uri": asked["redirect_uri"], "resource": "https://api.openai.com/v1"}
    assert b64(hashlib.sha256(verifier.encode()).digest()) == challenge
    assert len({verifier, state, nonce}) == 3 and 43 <= len(verifier) <= 128
    at, end = (datetime.fromisoformat(saved.pop(k)) for k in ("saved_at", "expires_at"))
    assert before - 1 <= at.timestamp() <= time.time() and (end - at).total_seconds() == 3600
    assert saved == {
        "email": "me@example.com", "issuer": "https://auth.openai.com", "subject": "user-1", "client_id": "app_1",
        "ext_agent_host_id": HOST, "id_token": api.id_token, "access_token": "the-access-token",
        "refresh_token": "the-refresh-token", "token_type": "Bearer", "expires_in": 3600,
        "scopes": ["chatgpt.tokens.use.direct", "email", "openid"], "earliest_refresh_at": 1790033000}
    assert stat.S_IMODE(run.out.stat().st_mode) == 0o600
    assert api.pages[-1][0] == 200


def test_every_attempt_uses_new_randoms(api, run):
    seen = []
    for _ in range(2):
        run()
        run.out.unlink()
        seen.append({api.asked[k] for k in ("state", "nonce", "code_challenge")})
    assert not seen[0] & seen[1]


def test_login_again_keeps_the_client(api, run):
    api.back = {"client_id": None}                          # 官方：重新登入時回呼可能不帶 client_id
    code, _, saved = run(*AGAIN)
    assert code == 0 and saved["client_id"] == "app_1"
    assert api.asked["client_id"] == "app_1" and "agent_name_hint" not in api.asked
    assert api.asked["ext_agent_host_id"] == HOST


def test_name_can_be_changed(api, run):
    run("--name", "別的名字")
    assert api.asked["agent_name_hint"] == "別的名字"


@pytest.mark.parametrize("back, again, why", [
    ({"error": "access_denied", "code": None}, (), "access_denied"),
    ({"error": "Bad the-auth-code"}, (), "沒有代碼"),
    ({"client_id": None}, (), "client_id"),
    ({"client_id": "dynamic_agent_client"}, (), "client_id"),
    ({"client_id": "app_1 x"}, (), "client_id"),
    ({"client_id": "app_2"}, AGAIN, "不同"),
    ({"iss": "https://evil.example"}, (), "iss"),
    ({"code": None}, (), "授權碼")])
def test_bad_callback_never_exchanges(api, run, back, again, why):
    api.back = back
    code, text, saved = run(*again)
    assert code == 1 and why in text and saved is None and api.exchanges == []


def test_callback_with_the_right_iss(api, run):
    api.back = {"iss": "https://auth.openai.com"}
    assert run()[0] == 0


def test_other_requests_are_ignored_while_waiting(api, run):
    def noise(uri):
        idle = socket.create_connection(("127.0.0.1", urlsplit(uri).port))      # 瀏覽器先開著不送東西的連線
        api.idle = idle
        api.get(uri + "?code=evil&client_id=app_9&state=wrong")
        api.get(uri + "?error=access_denied")
        api.get(uri.replace("/auth/callback", "/callback") + "?code=evil&state=" + api.asked["state"])
    api.before = noise
    code, _, saved = run()
    api.idle.close()
    assert code == 0 and saved["client_id"] == "app_1" and [s for s, _ in api.pages] == [400, 400, 404, 200]
    assert [x["code"] for x in api.exchanges] == ["the-auth-code"]


def test_gives_up_waiting(api, run):
    api.back = {"state": "wrong"}
    code, text, saved = run(wait=0.2)
    assert code == 1 and "沒有收到同意" in text and saved is None


def test_only_listens_on_loopback_and_stops_after(api, run):
    where = []
    api.before = lambda uri: where.append(urlsplit(uri))
    run()
    assert where[0].hostname == "127.0.0.1"
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", where[0].port), timeout=1)


def test_port_in_use(api, run):
    with socket.create_server(("127.0.0.1", 0)) as busy:
        code, text, _ = run("--port", str(busy.getsockname()[1]))
    assert code == 1 and "--port" in text and api.asked == {}


@pytest.mark.parametrize("answer, why", [
    ({"scope": "openid email offline_access"}, "chatgpt.tokens.use.direct"), ({"scope": None}, "chatgpt.tokens.use.direct"),
    ({"refresh_token": None}, "更新用的權杖")])
def test_missing_permission_is_not_saved_but_keeps_the_client(api, run, answer, why):
    api.answer = answer
    code, text, saved = run()
    assert code == 1 and why in text and saved is None and "--client-id app_1 --subject user-1" in text


@pytest.mark.parametrize("answer", [{"access_token": None}, {"id_token": None}, {"expires_in": None}, {"expires_in": 0},
                                    {"access_token": 5}])
def test_incomplete_token_response(api, run, answer):
    api.answer = answer
    code, text, saved = run()
    assert code == 1 and "少了欄位" in text and saved is None and "--client-id app_1" in text


def test_exchange_refused(api, run):
    api.status = 400
    code, text, saved = run()
    assert code == 1 and "HTTP 400，invalid_grant" in text and saved is None and len(api.exchanges) == 1
    assert "--client-id app_1" in text


def test_exchange_loses_the_network(api, run):
    api.raises = httpx.ConnectError("the-auth-code")
    code, text, _ = run()
    assert code == 1 and "ConnectError" in text and len(api.exchanges) == 1


def test_bad_id_token_is_not_saved(api, run):
    api.claims = {"sub": "somebody-else"}
    code, text, saved = run(*AGAIN)
    assert code == 1 and "同一個帳號" in text and saved is None


@pytest.mark.parametrize("answer", [httpx.Response(500), httpx.Response(200, json=[]), httpx.Response(200, text="x"),
                                    httpx.Response(200, json={"keys": 5}), httpx.ConnectError("x")])
def test_no_public_keys_stops_before_asking_the_owner(api, tmp_path, capsys, answer):
    def handler(request):
        if isinstance(answer, Exception):
            raise answer
        return answer
    assert ol.main(["--host-id", HOST, "--out", str(tmp_path / "o"), "--port", "0"], open_browser=api.browse,
                   http=httpx.Client(transport=httpx.MockTransport(handler))) == 1
    assert api.asked == {} and "公鑰" in capsys.readouterr().err


def test_ctrl_c(api, run):
    def stop(url):
        raise KeyboardInterrupt
    api.browse = stop
    code, text, saved = run()
    assert code == 130 and saved is None and "已中斷" in text


def test_defaults(api, run, monkeypatch):
    monkeypatch.setattr(ol, "login", lambda a, http, browser, wait: api.asked.update(port=a.port, wait=wait))
    assert ol.main(["--host-id", HOST, "--out", str(run.out)]) == 0
    assert api.asked == {"port": 1455, "wait": 600}


# ---- 參數 ----

@pytest.mark.parametrize("change", [
    ["--host-id", "3f2b8c1e-7d4a-4c55-9b1e-0a6d5e2f7c10"], ["--host-id", "urn:uuid:x"],
    ["--host-id", "urn:uuid:3f2b8c1e-7d4a-1c55-9b1e-0a6d5e2f7c10"], ["--host-id", HOST.upper()],
    ["--client-id", "app_1"], ["--subject", "user-1"], ["--out", "/no/such/folder/x.json"]])
def test_bad_arguments(api, run, change):
    with pytest.raises(SystemExit) as stop:
        run(*change)
    assert stop.value.code == 2 and api.asked == {}


@pytest.mark.parametrize("missing", ["--host-id", "--out"])
def test_required_arguments(tmp_path, missing):
    args = {"--host-id": HOST, "--out": str(tmp_path / "o")}
    del args[missing]
    with pytest.raises(SystemExit) as stop:
        ol.main([x for pair in args.items() for x in pair], open_browser=None)
    assert stop.value.code == 2


def test_never_overwrites(api, run):
    run.out.write_text('{"old": 1}')
    with pytest.raises(SystemExit) as stop:
        run()
    assert stop.value.code == 2 and api.asked == {} and run.out.read_text() == '{"old": 1}'


def test_file_that_appears_while_waiting_is_kept(api, run):
    api.before = lambda uri: run.out.write_text('{"old": 1}')
    code, text, saved = run()
    assert code == 1 and "已經有檔" in text and saved == {"old": 1}


def test_failed_save_leaves_nothing(api, run, monkeypatch):
    def broken(a, b):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(ol.os, "replace", broken)
    code, text, saved = run()
    assert code == 1 and "No space" in text and saved is None and "--client-id app_1 --subject user-1" in text


def test_save_is_flushed_before_it_is_swapped_in(tmp_path, monkeypatch):
    steps, real = [], (ol.os.fsync, ol.os.replace)
    monkeypatch.setattr(ol.os, "fsync", lambda fd: (steps.append(ol.os.fstat(fd).st_size > 0), real[0](fd)))
    monkeypatch.setattr(ol.os, "replace", lambda a, b: (steps.append("換上"), real[1](a, b)))
    ol.save_json(tmp_path / "x", {"a": "中"})
    assert steps == [True, "換上"] and json.loads((tmp_path / "x").read_text()) == {"a": "中"}


# ---- ID token ----

def verify(tok, **kw):
    return ol.verify_id_token(tok, **{"keys": [KEY], "client_id": "app_1", "nonce": "n1", "now": time.time(), **kw})


@pytest.mark.parametrize("change", [{}, {"aud": ["app_1"]}, {"aud": ["app_1", "x"], "azp": "app_1"}, {"azp": "app_1"}])
def test_good_id_token(change):
    assert verify(token(claims(**change)), subject="user-1")["sub"] == "user-1"


@pytest.mark.parametrize("change, why", [
    ({"iss": "https://evil.example"}, "iss"), ({"iss": None}, "iss"),
    ({"aud": "app_2"}, "client_id"), ({"aud": "app_12"}, "client_id"), ({"aud": ["app_2"]}, "client_id"),
    ({"aud": None}, "client_id"), ({"aud": ["app_1", "x"]}, "client_id"),
    ({"aud": ["app_1", "x"], "azp": "x"}, "client_id"), ({"azp": "x"}, "client_id"),
    ({"exp": 1790000000}, "過期"), ({"exp": None}, "過期"), ({"exp": "9999999999"}, "過期"),
    ({"nonce": "n2"}, "nonce"), ({"nonce": None}, "nonce"),
    ({"sub": ""}, "sub"), ({"sub": None}, "sub"), ({"sub": 5}, "sub"), ({"sub": "user-2"}, "同一個帳號")])
def test_bad_claims(change, why):
    with pytest.raises(ol.Fail, match=why):
        verify(token(claims(**change)), subject="user-1")


@pytest.mark.parametrize("sub", ["", None, 5])
def test_first_login_also_needs_a_subject(sub):
    with pytest.raises(ol.Fail, match="沒有 sub"):
        verify(token(claims(sub=sub)))


def test_expiry_is_exact():
    tok = token(claims(exp=1000))
    assert verify(tok, now=999)
    with pytest.raises(ol.Fail, match="過期"):
        verify(tok, now=1000)


@pytest.mark.parametrize("block", [
    lambda h: pad(ol.SHA256_PREFIX + h[::-1]),                                            # 雜湊不對
    lambda h: pad(h),                                                                     # 沒寫是哪種雜湊
    lambda h: b"\x00\x01\xff\x00" + ol.SHA256_PREFIX + h + b"\x07" * 201,                # 雜湊對、後面塞垃圾
    lambda h: b"\x00\x01" + b"\x07" * 202 + b"\x00" + ol.SHA256_PREFIX + h,               # 雜湊對、填充不是 ff
    lambda h: b"\x00\x02" + pad(ol.SHA256_PREFIX + h)[2:]])                               # 雜湊對、類型不對
def test_signature_needs_the_exact_padding(block):
    with pytest.raises(ol.Fail, match="簽章不對"):
        verify(token(claims(), block=block))


def test_changed_content_fails():
    head, _, sig = token(claims()).split(".")
    with pytest.raises(ol.Fail, match="簽章不對"):
        verify(".".join((head, b64(json.dumps(claims(sub="user-2")).encode()), sig)))


def test_short_signature_and_short_key():
    tok = token(claims())
    with pytest.raises(ol.Fail, match="簽章不對"):
        verify(tok.rsplit(".", 1)[0] + "." + b64(b"\x01" * 255))
    # 1024 位元的公鑰（e＝1：任何人都簽得出來）
    small = {**KEY, "n": num((1 << 1024) - 1), "e": num(1)}
    signed = tok.rsplit(".", 1)[0]
    forged = pad(ol.SHA256_PREFIX + hashlib.sha256(signed.encode()).digest(), 128)
    with pytest.raises(ol.Fail, match="簽章不對"):
        verify(f"{signed}.{b64(forged)}", keys=[small])


@pytest.mark.parametrize("header, why", [
    ({"alg": "none", "kid": "k1"}, "RS256"), ({"alg": "HS256", "kid": "k1"}, "RS256"), ({"kid": "k1"}, "格式"),
    ({"alg": "RS256"}, "格式"), ({"alg": "RS256", "kid": "k2"}, "公鑰")])
def test_bad_header(header, why):
    with pytest.raises(ol.Fail, match=why):
        verify(token(claims(), header))


def test_alg_none_without_a_signature():
    head, body, _ = token(claims(), {"alg": "none", "kid": "k1"}).split(".")
    with pytest.raises(ol.Fail, match="RS256"):
        verify(f"{head}.{body}.")


@pytest.mark.parametrize("tok", ["", "a.b", "!!.!!.!!", "e30.e30.e30", b64(b"[]") + ".e30.e30"])
def test_garbage_token(tok):
    with pytest.raises(ol.Fail, match="格式"):
        verify(tok)


def test_key_of_another_type():
    with pytest.raises(ol.Fail, match="公鑰"):
        verify(token(claims()), keys=[{**KEY, "kty": "EC"}])


@pytest.mark.parametrize("body, want", [
    ({"error": "invalid_grant"}, "invalid_grant"), ({"error": {"code": "token_expired"}}, "token_expired"),
    ({"error": "The Token abc"}, "沒有代碼"), ({"error": "x" * 61}, "沒有代碼"), ({}, "沒有代碼"), ([], "沒有代碼"), (None, "沒有代碼")])
def test_error_code_only_prints_codes(body, want):
    assert ol.error_code(httpx.Response(400, json=body)) == want
    assert ol.error_code(httpx.Response(400, text="<html>")) == "沒有代碼"
