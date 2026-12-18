"""scripts/owner_richmenu.py：擁有者私人的後台選單（擁有者後台規格 §5.7）。假 LINE（httpx.MockTransport），不打真網路。"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import struct
import sys
from pathlib import Path

import httpx
import pytest

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
A, B = "U" + "a" * 28 + "1111", "U" + "b" * 28 + "2222"
LIFF = "1234567890-AbCdEfGh"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rm = _load("owner_richmenu")


class Crash(Exception):
    """模擬程式在某一步之後被中斷（不是 HTTP 錯誤）。"""


class FakeLine:
    def __init__(self):
        self.menus: dict[str, dict] = {}       # id → {name, body, image}
        self.links: dict[str, str] = {}        # userId → rich menu id
        self.n = 0
        self.calls: list[tuple[str, str]] = []
        self.fail: dict[tuple[str, str], int] = {}     # (method, 路徑關鍵字) → HTTP 狀態
        self.crash_after: tuple[str, str] | None = None
        self.transport = httpx.MockTransport(self.handle)

    def add_menu(self, name: str, image: bytes | None = b"img") -> str:
        self.n += 1
        mid = f"richmenu-{self.n}"
        self.menus[mid] = {"name": name, "body": {"name": name}, "image": image}
        return mid

    def writes(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "GET"]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer tok"
        method, path = req.method, req.url.path
        self.calls.append((method, path))
        for (m, key), status in self.fail.items():
            if m == method and key in path:
                return httpx.Response(status, json={})
        resp = self._route(req, method, path)
        if self.crash_after and self.crash_after[0] == method and self.crash_after[1] in path:
            raise Crash(path)
        return resp

    def _route(self, req, method, path) -> httpx.Response:
        parts = path.strip("/").split("/")       # v2 bot ...
        host = req.url.host
        if parts[2] == "richmenu":
            if method == "GET" and parts[3:] == ["list"]:
                return httpx.Response(200, json={"richmenus": [
                    {"richMenuId": k, "name": v["name"]} for k, v in self.menus.items()]})
            if method == "POST" and len(parts) == 3:
                body = json.loads(req.content)
                mid = self.add_menu(body["name"], None)
                self.menus[mid]["body"] = body
                return httpx.Response(200, json={"richMenuId": mid})
            mid = parts[3]
            if mid not in self.menus:
                return httpx.Response(404, json={})
            if parts[4:] == ["content"]:
                assert host == "api-data.line.me"
                if method == "POST":
                    assert req.headers["content-type"] == "image/png"
                    self.menus[mid]["image"] = req.content
                    return httpx.Response(200, json={})
                return httpx.Response(200 if self.menus[mid]["image"] else 404, content=b"")
            if method == "DELETE":
                del self.menus[mid]
                self.links = {u: m for u, m in self.links.items() if m != mid}
                return httpx.Response(200, json={})
        if parts[2] == "user":
            uid = parts[3]
            assert uid != "all", "不設 default rich menu"
            if method == "POST":
                mid = parts[5]
                if mid not in self.menus or not self.menus[mid]["image"]:
                    return httpx.Response(400, json={})
                self.links[uid] = mid
                return httpx.Response(200, json={})
            if method == "DELETE":
                self.links.pop(uid, None)
                return httpx.Response(200, json={})
            if uid in self.links:
                return httpx.Response(200, json={"richMenuId": self.links[uid]})
            return httpx.Response(404, json={})
        raise AssertionError(path)


@pytest.fixture
def ctx(tmp_path):
    image = tmp_path / "menu.png"
    image.write_bytes(b"\x89PNG-v1")
    settings = Settings(line_channel_secret="s", line_channel_access_token="tok", allowed_group_ids=frozenset(),
                        data_dir=tmp_path / "data", admin_user_ids=frozenset({A, B}), liff_ledger_id=LIFF)
    return {"line": FakeLine(), "settings": settings, "image": image, "state": tmp_path / "data" / rm.STATE_FILE}


def run(ctx, cmd="setup", **changes) -> int:
    settings = dataclasses.replace(ctx["settings"], **changes) if changes else ctx["settings"]
    return rm.main([cmd], settings=settings, transport=ctx["line"].transport, image_path=ctx["image"])


def state(ctx) -> dict:
    return json.loads(ctx["state"].read_text(encoding="utf-8"))


def test_setup_creates_and_links(ctx):
    line = ctx["line"]
    assert run(ctx) == 0
    assert len(line.menus) == 1
    mid, menu = next(iter(line.menus.items()))
    body = menu["body"]
    assert body["name"] == "owner-admin-v1" and body["size"] == {"width": 1200, "height": 270}
    uris = [a["action"]["uri"] for a in body["areas"]]
    assert uris == [f"https://liff.line.me/{LIFF}/admin"]
    assert body["areas"][0]["bounds"] == {"x": 0, "y": 0, "width": rm.WIDTH, "height": rm.HEIGHT}
    assert all(a["action"]["type"] == "uri" for a in body["areas"])
    assert menu["image"] == ctx["image"].read_bytes()
    assert line.links == {A: mid, B: mid}
    st = state(ctx)
    assert st == {"rich_menu_id": mid, "image_sha256": hashlib.sha256(b"\x89PNG-v1").hexdigest(),
                  "liff_id": LIFF, "linked": sorted([A, B])}


def test_setup_idempotent(ctx):
    line = ctx["line"]
    assert run(ctx) == 0
    before = dict(line.menus)
    line.calls.clear()
    assert run(ctx) == 0
    assert line.menus.keys() == before.keys()
    assert not [c for c in line.writes() if "/richmenu/" in c[1] and c[0] == "DELETE" or c[1] == "/v2/bot/richmenu"]


def test_image_or_liff_change_rebuilds(ctx):
    line = ctx["line"]
    assert run(ctx) == 0
    old = state(ctx)["rich_menu_id"]
    ctx["image"].write_bytes(b"\x89PNG-v2")
    assert run(ctx) == 0
    new = state(ctx)["rich_menu_id"]
    assert new != old and list(line.menus) == [new]
    assert line.menus[new]["image"] == b"\x89PNG-v2" and line.links == {A: new, B: new}
    assert run(ctx, liff_ledger_id="999-NEW") == 0
    newer = state(ctx)["rich_menu_id"]
    assert newer != new and list(line.menus) == [newer]
    assert line.menus[newer]["body"]["areas"][0]["action"]["uri"] == "https://liff.line.me/999-NEW/admin"
    assert state(ctx)["liff_id"] == "999-NEW"


def test_menu_without_image_rebuilt(ctx):
    line = ctx["line"]
    assert run(ctx) == 0
    old = state(ctx)["rich_menu_id"]
    line.menus[old]["image"] = None             # 記的那個選單下載圖回 404
    assert run(ctx) == 0
    new = state(ctx)["rich_menu_id"]
    assert new != old and list(line.menus) == [new] and line.links[A] == new


def test_leftover_same_name_menus_deleted(ctx):
    line = ctx["line"]
    leftover = line.add_menu("owner-admin-v1")
    other = line.add_menu("friends-menu")
    assert run(ctx) == 0
    mine = state(ctx)["rich_menu_id"]
    assert leftover not in line.menus and other in line.menus and mine in line.menus


def test_unlinks_people_no_longer_admin(ctx):
    line = ctx["line"]
    assert run(ctx) == 0
    assert run(ctx, admin_user_ids=frozenset({A})) == 0
    assert B not in line.links and A in line.links
    assert state(ctx)["linked"] == [A]


def test_crash_after_linking_b_then_b_removed(ctx):
    """綁上 B 後、存檔前中斷，B 隨後被移出 ADMIN_USER_IDS → 重跑會解除 B（先記再做）。"""
    line = ctx["line"]
    line.crash_after = ("POST", f"/user/{B}/richmenu/")
    with pytest.raises(Crash):
        run(ctx)
    assert B in line.links and B in state(ctx)["linked"]
    line.crash_after = None
    assert run(ctx, admin_user_ids=frozenset({A})) == 0
    assert B not in line.links and state(ctx)["linked"] == [A]


def test_crash_after_create_before_save_cleans_leftover(ctx):
    line = ctx["line"]
    line.crash_after = ("POST", "/v2/bot/richmenu")       # 建好選單、還沒存 id 就中斷
    with pytest.raises(Crash):
        run(ctx)
    assert len(line.menus) == 1 and not ctx["state"].exists()
    line.crash_after = None
    assert run(ctx) == 0
    assert list(line.menus) == [state(ctx)["rich_menu_id"]]


def test_failure_stops_and_rerun_aligns(ctx, capsys):
    line = ctx["line"]
    line.fail[("POST", "/content")] = 500
    assert run(ctx) == 1
    err = capsys.readouterr().err
    assert "上傳選單圖片" in err and "HTTP 500" in err and "tok" not in err
    assert line.links == {}                                # 沒有圖就不綁
    half = state(ctx)["rich_menu_id"]
    assert half in line.menus and state(ctx)["image_sha256"] is None
    line.fail.clear()
    line.fail[("POST", f"/user/{B}/")] = 500              # 綁到一半失敗
    assert run(ctx) == 1
    assert "綁定 …2222" in capsys.readouterr().err
    line.fail.clear()
    assert run(ctx) == 0
    mid = state(ctx)["rich_menu_id"]
    assert list(line.menus) == [mid] and line.menus[mid]["image"]
    assert line.links == {A: mid, B: mid}


def test_status_masks_user_ids(ctx, capsys):
    assert run(ctx) == 0
    capsys.readouterr()
    assert run(ctx, "status") == 0
    out = capsys.readouterr().out
    assert "…1111" in out and "…2222" in out and A not in out and B not in out
    assert "就是後台選單" in out


def test_remove(ctx):
    line = ctx["line"]
    other = line.add_menu("friends-menu")
    assert run(ctx) == 0
    assert run(ctx, "remove") == 0
    assert line.links == {} and list(line.menus) == [other]
    st = state(ctx)
    assert st["rich_menu_id"] is None and st["linked"] == []


def test_corrupt_state_stops_without_writes(ctx, capsys):
    ctx["state"].parent.mkdir(parents=True)
    ctx["state"].write_text("{oops", encoding="utf-8")
    assert run(ctx) == 1
    assert "狀態檔" in capsys.readouterr().err
    assert ctx["line"].writes() == []


def test_setup_needs_liff_id(ctx, capsys):
    assert run(ctx, liff_ledger_id="") == 1
    assert "LIFF_LEDGER_ID" in capsys.readouterr().err
    assert ctx["line"].calls == []


def test_repo_image_is_valid():
    data = (ROOT / "deploy" / "richmenu-owner.png").read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) < 1024 * 1024
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (rm.WIDTH, rm.HEIGHT) == (1200, 270)


def test_rejects_non_user_ids():
    """ADMIN_USER_IDS 裡誤放 all 之類的值 → 停下、不呼叫 LINE（否則會變成所有人的預設選單端點）。"""
    for bad in ("all", "Uowner-A-1111", "U" + "g" * 32):
        with pytest.raises(SystemExit):
            rm.link(None, bad, "richmenu-x")
        with pytest.raises(SystemExit):
            rm.unlink(None, bad)
