#!/usr/bin/env python3
"""擁有者私人的後台選單（LINE per-user rich menu；擁有者後台規格 §5.7、SPEC §14.1）。

    .venv/bin/python scripts/owner_richmenu.py setup     # 建立／對齊選單，綁給 ADMIN_USER_IDS 每一位
    .venv/bin/python scripts/owner_richmenu.py status    # 每位 ADMIN_USER_IDS 目前綁的選單（userId 只印末 4 碼）
    .venv/bin/python scripts/owner_richmenu.py remove    # 解除狀態檔裡所有人的綁定、刪掉選單

選單只出現在和 bot 的一對一聊天；不設 default rich menu，所以朋友私訊 bot 看不到任何選單。
一顆 URI 按鈕（不經 webhook）：〔🛠 後台〕https://liff.line.me/<LIFF_LEDGER_ID>/admin（系統狀態燈號就在
後台最上方，2026-12-18 擁有者決定不另設〔📊 狀態〕）。圖片是 repo 裡做好的 deploy/richmenu-owner.png（1200×270）。

本機狀態檔 <DATA_DIR>/owner-richmenu.json（原子寫入）：rich_menu_id、image_sha256、liff_id、
linked（可能已綁定的 userId）。**先記再做**：建好選單立刻存 id、綁某人之前先把他加進 linked、
解除綁定成功之後才從 linked 拿掉——任何一步中斷，狀態檔都涵蓋「可能已經綁上的人」，重跑 setup 會從頭對齊。
任何一步失敗就停下、印出哪一步（結束碼 1）。設定讀 app/config.py（同 scripts/hosts.py）；只用 httpx。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings  # noqa: E402

API = "https://api.line.me/v2/bot"
DATA_API = "https://api-data.line.me/v2/bot"
MENU_NAME = "owner-admin-v1"
IMAGE = PROJECT_ROOT / "deploy" / "richmenu-owner.png"
STATE_FILE = "owner-richmenu.json"
WIDTH, HEIGHT = 1200, 270
TIMEOUT_SEC = 15


class StepError(Exception):
    """某一步對 LINE 的呼叫失敗：訊息只有步驟名稱與 HTTP 狀態（不含 token、userId）。"""


@dataclass
class Ctx:
    client: httpx.Client
    admins: list[str]
    liff_id: str
    image: bytes
    state_path: Path


def menu_body(liff_id: str) -> dict:
    base = f"https://liff.line.me/{liff_id}/admin"
    return {
        "size": {"width": WIDTH, "height": HEIGHT}, "selected": True, "name": MENU_NAME, "chatBarText": "後台",
        "areas": [
            {"bounds": {"x": 0, "y": 0, "width": WIDTH, "height": HEIGHT},
             "action": {"type": "uri", "label": "後台", "uri": base}},
        ],
    }


# ---- 狀態檔 ----

def empty_state() -> dict:
    return {"rich_menu_id": None, "image_sha256": None, "liff_id": None, "linked": []}


def load_state(path: Path) -> dict:
    """不存在 → 空的；壞掉 → 停下（linked 是唯一知道綁了誰的紀錄，不能當空的蓋掉）。"""
    if not path.exists():
        return empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StepError(f"讀狀態檔 {path.name}（{type(exc).__name__}；請手動檢查，不要直接刪）") from None
    if not isinstance(data, dict) or not isinstance(data.get("linked", []), list):
        raise StepError(f"讀狀態檔 {path.name}（格式不對；請手動檢查，不要直接刪）")
    state = empty_state()
    state.update({k: data[k] for k in state if k in data})
    state["linked"] = [u for u in state["linked"] if isinstance(u, str)]
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# ---- LINE API ----

def _call(client: httpx.Client, step: str, method: str, url: str, ok=(200,), **kw) -> httpx.Response:
    try:
        resp = client.request(method, url, **kw)
    except httpx.HTTPError as exc:
        raise StepError(f"{step}（連線失敗：{type(exc).__name__}）") from None
    if resp.status_code not in ok:
        raise StepError(f"{step}（HTTP {resp.status_code}）")
    return resp


def list_menus(client: httpx.Client) -> list[dict]:
    data = _call(client, "列出 rich menu", "GET", f"{API}/richmenu/list").json()
    return [m for m in data.get("richmenus", []) if isinstance(m, dict)]


def delete_menu(client: httpx.Client, menu_id: str) -> None:
    # 404＝已經不在了（冪等）；刪掉選單時 LINE 會一併解除綁在它上面的人
    _call(client, "刪除 rich menu", "DELETE", f"{API}/richmenu/{quote(menu_id)}", ok=(200, 404))


def has_image(client: httpx.Client, menu_id: str) -> bool:
    resp = _call(client, "檢查選單圖片", "GET", f"{DATA_API}/richmenu/{quote(menu_id)}/content", ok=(200, 404))
    return resp.status_code == 200


USER_ID_RE = re.compile(r"U[0-9a-f]{32}")


def _check_user(user_id: str) -> None:
    """只接受 LINE 的 userId 格式（U＋32 個十六進位）；擋掉 all 之類會變成「所有人預設選單」的值。"""
    if not USER_ID_RE.fullmatch(user_id):
        raise SystemExit(f"ADMIN_USER_IDS 有不是 LINE userId 的值（…{user_id[-4:]}），停下來沒有綁定")


def link(client: httpx.Client, user_id: str, menu_id: str) -> None:
    _check_user(user_id)
    _call(client, f"綁定 …{user_id[-4:]}", "POST",
          f"{API}/user/{quote(user_id)}/richmenu/{quote(menu_id)}")


def unlink(client: httpx.Client, user_id: str) -> None:
    _check_user(user_id)
    _call(client, f"解除綁定 …{user_id[-4:]}", "DELETE", f"{API}/user/{quote(user_id)}/richmenu", ok=(200, 404))


def user_menu(client: httpx.Client, user_id: str) -> str | None:
    resp = _call(client, f"查詢 …{user_id[-4:]}", "GET", f"{API}/user/{quote(user_id)}/richmenu", ok=(200, 404))
    return resp.json().get("richMenuId") if resp.status_code == 200 else None


# ---- 指令 ----

def setup(ctx: Ctx) -> None:
    state = load_state(ctx.state_path)
    sha = hashlib.sha256(ctx.image).hexdigest()
    menus = list_menus(ctx.client)
    current = state["rich_menu_id"]
    # 中斷留下的同名選單（不是狀態檔記的那個）→ 刪掉
    for m in menus:
        if m.get("name") == MENU_NAME and m.get("richMenuId") != current:
            delete_menu(ctx.client, m["richMenuId"])
            print(f"已刪除殘留的選單 {m['richMenuId']}")
    if current and not _reusable(ctx, state, menus, sha):
        delete_menu(ctx.client, current)
        print(f"已刪除舊選單 {current}（圖、LIFF ID 變了或沒有圖）")
        state.update(rich_menu_id=None, image_sha256=None, liff_id=None)
        save_state(ctx.state_path, state)
        current = None
    if not current:
        current = _create(ctx, state, sha)
    for uid in ctx.admins:
        if uid not in state["linked"]:
            state["linked"].append(uid)          # 先記再綁
            save_state(ctx.state_path, state)
        link(ctx.client, uid, current)
        print(f"已綁定 …{uid[-4:]}")
    for uid in [u for u in state["linked"] if u not in ctx.admins]:
        unlink(ctx.client, uid)                  # 解除成功才拿掉
        state["linked"].remove(uid)
        save_state(ctx.state_path, state)
        print(f"已解除 …{uid[-4:]}（不在 ADMIN_USER_IDS）")
    if not ctx.admins:
        print("注意：ADMIN_USER_IDS 是空的，選單沒有綁給任何人")
    print(f"完成：選單 {current}")


def _reusable(ctx: Ctx, state: dict, menus: list[dict], sha: str) -> bool:
    """狀態檔記的選單還在 LINE、圖與 LIFF ID 沒變、也真的有圖 → 沿用。"""
    if not any(m.get("richMenuId") == state["rich_menu_id"] for m in menus):
        return False
    if state["image_sha256"] != sha or state["liff_id"] != ctx.liff_id:
        return False
    return has_image(ctx.client, state["rich_menu_id"])


def _create(ctx: Ctx, state: dict, sha: str) -> str:
    """建 → 立刻存 id → 傳圖 → 存圖的 sha 與 LIFF ID（傳圖前中斷：下次看到沒有圖或 sha 不同就重建）。"""
    resp = _call(ctx.client, "建立 rich menu", "POST", f"{API}/richmenu", json=menu_body(ctx.liff_id))
    menu_id = resp.json().get("richMenuId")
    if not isinstance(menu_id, str) or not menu_id:
        raise StepError("建立 rich menu（回應沒有 richMenuId）")
    state.update(rich_menu_id=menu_id, image_sha256=None, liff_id=None)
    save_state(ctx.state_path, state)
    _call(ctx.client, "上傳選單圖片", "POST", f"{DATA_API}/richmenu/{quote(menu_id)}/content",
          content=ctx.image, headers={"Content-Type": "image/png"})
    state.update(image_sha256=sha, liff_id=ctx.liff_id)
    save_state(ctx.state_path, state)
    print(f"已建立選單 {menu_id}")
    return menu_id


def status(ctx: Ctx) -> None:
    state = load_state(ctx.state_path)
    print(f"狀態檔記的選單：{state['rich_menu_id'] or '（沒有）'}")
    for uid in ctx.admins:
        menu = user_menu(ctx.client, uid)
        mark = "（就是後台選單）" if menu and menu == state["rich_menu_id"] else ""
        print(f"  …{uid[-4:]}：{menu or '沒有綁選單'}{mark}")
    others = [u for u in state["linked"] if u not in ctx.admins]
    if others:
        print(f"  另有 {len(others)} 位不在 ADMIN_USER_IDS、可能還綁著（跑 setup 會解除）")


def remove(ctx: Ctx) -> None:
    state = load_state(ctx.state_path)
    for uid in list(state["linked"]):
        unlink(ctx.client, uid)
        state["linked"].remove(uid)
        save_state(ctx.state_path, state)
        print(f"已解除 …{uid[-4:]}")
    ids = {state["rich_menu_id"]} - {None}
    ids |= {m["richMenuId"] for m in list_menus(ctx.client) if m.get("name") == MENU_NAME}
    for menu_id in sorted(ids):
        delete_menu(ctx.client, menu_id)
        print(f"已刪除選單 {menu_id}")
    state.update(rich_menu_id=None, image_sha256=None, liff_id=None)
    save_state(ctx.state_path, state)
    print("完成")


COMMANDS = {"setup": setup, "status": status, "remove": remove}


def main(argv: list[str] | None = None, settings: Settings | None = None,
         transport: httpx.BaseTransport | None = None, image_path: Path = IMAGE) -> int:
    ap = argparse.ArgumentParser(description="擁有者私人的後台選單（LINE per-user rich menu）")
    ap.add_argument("cmd", choices=sorted(COMMANDS))
    args = ap.parse_args(argv)
    settings = settings or Settings.load()
    env = settings.base
    if args.cmd == "setup" and not env.liff_ledger_id:
        print("失敗：沒設 LIFF_LEDGER_ID（後台開在網頁帳本的 LIFF app 底下）", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {env.line_channel_access_token}"}
    with httpx.Client(timeout=TIMEOUT_SEC, transport=transport, headers=headers) as client:
        ctx = Ctx(client=client, admins=sorted(env.admin_user_ids), liff_id=env.liff_ledger_id,
                  image=image_path.read_bytes() if args.cmd == "setup" else b"",
                  state_path=env.data_dir / STATE_FILE)
        try:
            COMMANDS[args.cmd](ctx)
        except StepError as exc:
            print(f"失敗：{exc}；修好後重跑 {args.cmd}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
