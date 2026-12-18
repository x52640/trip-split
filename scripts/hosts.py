#!/usr/bin/env python3
"""群組管理者的備援 CLI（後台網頁打不開時用；在問答機上跑，讀同一個 .env 與 data/ledger.db）。

    .venv/bin/python scripts/hosts.py list                    # 待核准申請、群組管理者、還沒用掉的邀請
    .venv/bin/python scripts/hosts.py approve <申請編號>
    .venv/bin/python scripts/hosts.py reject <申請編號>
    .venv/bin/python scripts/hosts.py revoke <管理者編號>      # 撤銷＋他名下的群組停用記帳（帳本保留）
    .venv/bin/python scripts/hosts.py restore <管理者編號>     # 重新核准（群組要他回群組按〔✅ 啟用記帳〕才恢復）
    .venv/bin/python scripts/hosts.py invite [--note 給媽媽] [--max-groups 3]
                                                    # 產生一次性邀請連結（7 天；需要 LIFF_LEDGER_ID；上限 1–10，預設 3）
    .venv/bin/python scripts/hosts.py limit <管理者編號> <1–10>  # 改群組數上限（調低不停用既有群組）
    .venv/bin/python scripts/hosts.py cancel-invite <邀請編號>

只用標準庫＋app；所有變更寫 host_audit（actor＝cli）。不印 LINE userId。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import hosts  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import Database, migrate  # noqa: E402

ACTOR = "cli"


def show(data: dict) -> None:
    print("待核准申請：")
    for r in data["requests"] or [{"id": "-", "name": "（沒有）", "group": "", "at": ""}]:
        print(f"  #{r['id']}  {r['name']}  群組：{r['group']}  {r['at']}")
    print("群組管理者：")
    for h in data["hosts"] or [{"id": "-", "name": "（沒有）", "note": "", "status": "", "groups": []}]:
        groups = "、".join(f"{g['name']}{'' if g['enabled'] else '（停用）'}" for g in h["groups"]) or "—"
        note = f"［{h['note']}］" if h.get("note") else ""
        limit = f"  群組 {h['active']}／{h['max_groups']}" if "max_groups" in h else ""
        print(f"  #{h['id']}  {h['name']}{note}  {h['status']}{limit}  群組：{groups}")
    print("還沒用掉的邀請：")
    for i in data["invites"] or [{"id": "-", "note": "（沒有）", "expires": "", "url": ""}]:
        limit = f"  最多 {i['max_groups']} 個群組" if "max_groups" in i else ""
        print(f"  #{i['id']}  {i['note'] or '（沒有備註）'}{limit}  到期 {i['expires']}  {i['url'] or ''}")


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    ap = argparse.ArgumentParser(description="群組管理者（後台備援）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("approve", "reject", "revoke", "restore", "cancel-invite"):
        sub.add_parser(name).add_argument("id", type=int)
    inv = sub.add_parser("invite")
    inv.add_argument("--note", default="")
    groups_range = range(hosts.MIN_MAX_GROUPS, hosts.MAX_MAX_GROUPS + 1)
    inv.add_argument("--max-groups", type=int, default=hosts.DEFAULT_MAX_GROUPS, choices=groups_range,
                     metavar="1-10", help="他最多同時啟用幾個群組（預設 3）")
    lim = sub.add_parser("limit")
    lim.add_argument("id", type=int)
    lim.add_argument("max_groups", type=int, choices=groups_range, metavar="1-10")
    a = ap.parse_args(argv)
    settings = settings or Settings.load()
    migrate(settings.db_path)
    db = Database(settings.db_path)
    with db.write() as conn:
        msg = None
        if a.cmd == "approve":
            msg = hosts.approve_request(conn, a.id, ACTOR)
        elif a.cmd == "reject":
            msg = hosts.reject_request(conn, a.id, ACTOR)
        elif a.cmd == "revoke":
            msg = hosts.revoke_host(conn, a.id, ACTOR)
        elif a.cmd == "restore":
            msg = hosts.restore_host(conn, a.id, ACTOR)
        elif a.cmd == "limit":
            _, msg = hosts.set_max_groups(conn, a.id, a.max_groups, ACTOR)
        elif a.cmd == "cancel-invite":
            msg = hosts.cancel_invite(conn, a.id, ACTOR)
        elif a.cmd == "invite":
            if not settings.liff_ledger_id:
                print("要先設定 LIFF_LEDGER_ID（邀請連結開在網頁帳本的 LIFF app）", file=sys.stderr)
                return 1
            invite, msg = hosts.create_invite(conn, settings, ACTOR, a.note, max_groups=a.max_groups)
            if invite:
                msg += f"\n{invite['url']}"
        data = hosts.admin_data(conn, settings)
    if msg:
        print(msg)
        print()
    show(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
