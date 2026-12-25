"""逐項分帳測試共用：模型讀到的品項、記一筆有收據的帳、把品項存進帳裡。"""

from __future__ import annotations

import json

from app import liff
from tests.conftest import GROUP, image_at, post_events, receipt, result

# 5 列共 110.00；LINES 的順序＝品項編號 1～5
LINES = (("叻沙", "36.00"), ("炒粿條", "14.00"), ("白飯 x4", "20.00"), ("啤酒", "30.00"), ("榴槤冰", "10.00"))


def items_read(*lines, **kw) -> dict:
    out = {"is_receipt": True, "total": "110.00", "subtotal": None, "discount": None, "service_charge": None,
           "tax": None, "tax_included": None, "rounding": None,
           "items": [{"name": n, "amount": a} for n, a in (lines or LINES)]}
    out.update(kw)
    return out


def book(bot, extractor, total="110.00", currency="MYR", mid="901", eid="B1", user="Uuser1", text="") -> int:
    """傳一張收據、引用它記帳 → 帳號碼。"""
    post_events(bot.client, [image_at(f"IMG{mid}", mid, user=user)])
    bot.drain()
    extractor.results.append(result(receipt(total=total, currency=currency)))
    bot.send(text, user=user, quoted=mid, eid=eid)
    return bot.rows("SELECT MAX(seq_no) FROM expenses")[0][0]


def exp(bot, seq=1):
    return bot.rows("SELECT * FROM expenses WHERE group_id=? AND seq_no=?", (GROUP, seq))[0]


def store(bot, seq=1, read: dict | None = None, ok=True) -> None:
    """不經模型，直接把讀到的品項放進這筆帳。"""
    raw = json.loads(exp(bot, seq)["raw_extraction"])
    raw["items_read"] = {**(read or items_read()), "ok": ok}
    with bot.db() as conn:
        conn.execute("UPDATE expenses SET raw_extraction=? WHERE seq_no=?", (json.dumps(raw, ensure_ascii=False), seq))
        conn.commit()


def shares(bot, seq=1) -> dict[str, int]:
    return dict(bot.rows("SELECT m.nickname, s.share_minor FROM expense_shares s JOIN members m USING (member_id) "
                         "WHERE s.expense_id=? ORDER BY m.member_id", (exp(bot, seq)["expense_id"],)))


def split_of(bot, seq=1) -> dict | None:
    spec = exp(bot, seq)["split_spec"]
    return json.loads(spec) if spec else None


def tr_of(client) -> str | None:
    from app.db import connect
    with connect(client.app_state.settings.db_path) as conn:
        return conn.execute("SELECT trip_ref FROM groups WHERE group_id=?", (GROUP,)).fetchone()[0]


def items_api(client, settings, seq=1, id_token="tok-remus", token=None, tr="current"):
    body = {"t": token or liff.make_token(settings, GROUP), "idToken": id_token, "e": str(seq)}
    if tr is not None:
        body["tr"] = tr_of(client) if tr == "current" else tr
    return client.post("/liff/api/items", json=body)


def draft_api(client, settings, picks, seq=1, id_token="tok-remus", tr="current", ver=None, **over):
    """網頁按〔完成〕：存選擇。ver 沒給＝這筆現在的版本。"""
    body = {"t": liff.make_token(settings, GROUP), "idToken": id_token, "e": str(seq),
            "ver": ver or page(client, settings, seq)["ver"], "picks": {str(i): who for i, who in picks.items()} if isinstance(picks, dict) else picks}
    if tr is not None:
        body["tr"] = tr_of(client) if tr == "current" else tr
    return client.post("/liff/api/items/draft", json={**body, **over})


def draft(client, settings, picks, seq=1, **kw) -> str:
    """存好的草稿 → 要送進群組的文字。"""
    r = draft_api(client, settings, picks, seq, **kw)
    assert r.status_code == 200, r.text
    return r.json()["text"]


def coded(client, settings, picks, seq=1) -> str:
    """LI-04 以前的網頁送的訊息：給人看的幾行＋最後一行代碼。"""
    head, code = liff.items_code(page(client, settings, seq), picks).split("\n")
    return f"{head}\n阿明：叻沙\n其他大家平分\n{code}"


def page(client, settings, seq=1) -> dict:
    out = items_api(client, settings, seq).json()
    assert out["state"] == "ready", out
    return out
