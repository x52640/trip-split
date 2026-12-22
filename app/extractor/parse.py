"""驗證 LLM 輸出：把 JSON 驗成固定型別，任何不合法 → ExtractorError("schema")，不入帳。"""

from __future__ import annotations

import re
from typing import Any

from .models import ExtractionResult, ExtractorError, Receipt, TextIntent, TextItem
from .schemas import RECEIPT_CURRENCY_ENUM, SETTLE_CURRENCY_ENUM
from .schemas import (_DATE, _DATE_SCOPE, _TEXT_CAP, AMOUNT_RE, CATEGORIES, COMMAND_NAMES, CONFIDENCES, INTENTS,
                      MAX_COMMANDS, MAX_LINE_ITEMS, MAX_NEW_PEOPLE, MAX_OPTIONS, MAX_PORTIONS, MAX_TEXT_ITEMS, OPTIONAL_TEXT_KEYS,
                      OPTIONAL_RESULT_KEYS, SPLIT_OPTION_KEYS,
                      POSITIVE_AMOUNT_RE, QUERY_VIEWS, RECEIPT_SCHEMA, RESOLVED_INTENTS, RESOLVED_KEYS,
                      RESULT_SCHEMA, TEXT_SCHEMA, UNDERSTANDING_CAP, AMOUNT_TEXT_CAP)


def _bad(detail: str) -> ExtractorError:
    return ExtractorError("schema", detail)


def _opt_text(v: Any, name: str) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str):
        raise _bad(f"{name} 不是字串")
    v = " ".join(v.split())[:_TEXT_CAP]
    return v or None  # 空字串視同 null


def _opt_amount(v: Any, name: str, pattern: str = AMOUNT_RE) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str) or not re.match(pattern, v):
        raise _bad(f"{name} 格式不正確")
    return v


def _receipt(o: Any) -> Receipt:
    if not isinstance(o, dict):
        raise _bad("receipt 不是物件")
    missing = [k for k in RECEIPT_SCHEMA["required"] if k not in o and k not in ("note", "line_items")]
    if missing:
        raise _bad("缺少 " + ",".join(missing))
    idx = o.get("image_index")
    if idx is not None and (not isinstance(idx, int) or isinstance(idx, bool)):
        raise _bad("image_index 不是整數")
    if not isinstance(o["is_receipt"], bool):
        raise _bad("is_receipt 不是布林")
    if o["currency"] not in RECEIPT_CURRENCY_ENUM:
        raise _bad("currency 不合法")
    if o["tax_included"] not in (True, False, None):
        raise _bad("tax_included 不合法")
    if o["category"] not in CATEGORIES:
        raise _bad("category 不合法")
    if o["confidence"] not in CONFIDENCES:
        raise _bad("confidence 不合法")
    date = o["date"]
    if date is not None and not (isinstance(date, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", date)):
        raise _bad("date 格式不正確")
    return Receipt(
        image_index=idx, is_receipt=o["is_receipt"],
        merchant=_opt_text(o["merchant"], "merchant"), date=date, currency=o["currency"],
        total=_opt_amount(o["total"], "total"), subtotal=_opt_amount(o["subtotal"], "subtotal"),
        discount=_opt_amount(o["discount"], "discount", POSITIVE_AMOUNT_RE),
        service_charge=_opt_amount(o["service_charge"], "service_charge"),
        tax=_opt_amount(o["tax"], "tax"), tax_included=o["tax_included"],
        rounding=_opt_amount(o["rounding"], "rounding"),
        category=o["category"], confidence=o["confidence"], note=_opt_text(o.get("note"), "note"),
        line_items=_line_items(o.get("line_items")),
    )


def _line_items(v: Any) -> list[dict]:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_LINE_ITEMS:
        raise _bad("line_items 不合法")
    out = []
    for it in v:
        if not isinstance(it, dict):
            raise _bad("line_items 不是物件")
        d = it.get("date")
        if d is not None and not (isinstance(d, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", d)):
            raise _bad("line_items.date 格式不正確")
        if it.get("currency") not in RECEIPT_CURRENCY_ENUM:
            raise _bad("line_items.currency 不合法")
        out.append({"date": d, "merchant": _opt_text(it.get("merchant"), "merchant"),
                    "amount": _opt_amount(it.get("amount"), "line_items.amount", POSITIVE_AMOUNT_RE),
                    "currency": it.get("currency")})
    if any(x["amount"] is None for x in out):
        raise _bad("line_items.amount 不可為空")
    return out


def _keys(v: Any, name: str) -> list[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise _bad(f"{name} 不是字串陣列")
    return v


def parse_result(obj: Any, n_images: int) -> ExtractionResult:
    """驗證 LLM 輸出。n_images=0 表示純文字：恰一筆、image_index=null。"""
    if not isinstance(obj, dict):
        raise _bad("輸出不是物件")
    for k in RESULT_SCHEMA["required"]:
        if k not in obj and k not in OPTIONAL_RESULT_KEYS:
            raise _bad("缺少 " + k)
    raw = obj["receipts"]
    if not isinstance(raw, list):
        raise _bad("receipts 不是陣列")
    receipts = [_receipt(r) for r in raw]
    if n_images == 0:
        if len(receipts) != 1 or receipts[0].image_index is not None:
            raise _bad("純文字須恰一筆且 image_index=null")
    else:
        indexes = sorted(r.image_index for r in receipts if r.image_index is not None)
        if len(receipts) != n_images or indexes != list(range(n_images)):
            raise _bad("image_index 與輸入圖片不對應")
        receipts.sort(key=lambda r: r.image_index)
    split = obj["split"]
    if not isinstance(split, dict):
        raise _bad("split 不是物件")
    if not isinstance(obj["needs_clarification"], bool):
        raise _bad("needs_clarification 不是布林")
    return ExtractionResult(
        receipts=receipts,
        description=_opt_text(split.get("description"), "description"),
        **split_fields(split),
        needs_clarification=obj["needs_clarification"],
        clarification_reason=_opt_text(obj["clarification_reason"], "clarification_reason"),
        options=_split_options(obj.get("options")),
        raw=obj,
    )


def parse_receipt_followup(obj: Any, receipts: list[dict]) -> ExtractionResult:
    """收據接續的輸出（RECEIPT_FOLLOWUP_SCHEMA）＋存起來的收據欄位 → 跟讀圖同一種 ExtractionResult；
    驗證照 parse_result（收據欄位也再驗一次）。模型寫了 receipts 也不用（收據只用存起來的）。"""
    if not isinstance(obj, dict):
        raise _bad("輸出不是物件")
    return parse_result({**obj, "receipts": receipts}, len(receipts))


def split_fields(split: Any) -> dict:
    """讀圖的分法（split，或選項的 resolved）→ ExtractionResult 的分法欄位；格式錯 → schema 錯。
    portions／rest／weights／per_member／amount_text 跟文字意圖同一套解析（_portion_fields）。
    舊輸出沒有 portions／rest／total_override → 當作一般平分、沒寫總額。"""
    if not isinstance(split, dict):
        raise _bad("split 不是物件")
    if split.get("custom") is not None:          # 舊格式的 custom 分攤：不默默當平分
        raise _bad("custom 分攤不支援")
    payer = split.get("payer")
    if payer is not None and not isinstance(payer, str):
        raise _bad("payer 不合法")
    participants = split.get("participants")
    total, total_text = _total_override(split.get("total_override"))
    return {"payer_key": payer,
            "participant_keys": None if participants is None else _keys(participants, "participants"),
            "exclude_keys": _keys(split.get("exclude") or [], "exclude"),
            **_portion_fields(split),
            # rest 明寫 {members: []}（「剩下沒人分」）跟沒給 rest（null）解析出來都是 rest_keys []；
            # 收據總額讀不到／信心低的例外只認明寫的（IS-04）
            "rest_closed": isinstance(split.get("rest"), dict) and not split["rest"].get("members"),
            "total_override": total, "total_override_text": total_text}


def _total_override(v: Any) -> tuple[str | None, str | None]:
    """使用者寫的實付總額 {amount, amount_text}；null＝沒寫。"""
    if v is None:
        return None, None
    if not isinstance(v, dict):
        raise _bad("total_override 不合法")
    amount = _opt_amount(v.get("amount"), "total_override.amount", POSITIVE_AMOUNT_RE)
    if amount is None:
        raise _bad("total_override.amount 不可為空")
    return amount, _amount_text(v.get("amount_text"))


def _split_options(v: Any) -> list[tuple[str, dict]]:
    """讀圖的選項：每個是一種完整的分法讀法（不用 exclude）。不合格式的直接丟掉、按鈕字重複的只留第一個
    （同文字路徑 _options）；少於 2 個怎麼處理由呼叫端決定。"""
    if not isinstance(v, list):
        return []
    out: list[tuple[str, dict]] = []
    for o in v[:MAX_OPTIONS]:
        if not isinstance(o, dict) or not isinstance(o.get("label"), str) or not isinstance(o.get("resolved"), dict):
            continue
        label = " ".join(o["label"].split())[:20]
        if set(o["resolved"]) != set(SPLIT_OPTION_KEYS):    # 每個選項都要是完整讀法；多了 exclude 等欄位也丟（不改它的意思）
            continue
        resolved = {k: o["resolved"][k] for k in SPLIT_OPTION_KEYS}
        try:
            split_fields(resolved)
        except ExtractorError:
            continue
        if label and label not in {x[0] for x in out}:
            out.append((label, resolved))
    return out


def parse_text_intent(obj: Any) -> TextIntent:
    """驗證文字意圖輸出；不合法 → ExtractorError("schema")。"""
    if not isinstance(obj, dict):
        raise _bad("輸出不是物件")
    for k in TEXT_SCHEMA["required"]:
        if k not in obj and k not in OPTIONAL_TEXT_KEYS:
            raise _bad("缺少 " + k)
    if obj["intent"] not in INTENTS:
        raise _bad("intent 不合法")
    if not isinstance(obj["needs_clarification"], bool):
        raise _bad("needs_clarification 不是布林")
    if not isinstance(obj["detail"], bool):
        raise _bad("detail 不是布林")
    if obj["settle_currency"] not in SETTLE_CURRENCY_ENUM:
        raise _bad("settle_currency 不合法")
    for k in ("date",):
        if obj[k] is not None and not (isinstance(obj[k], str) and re.match(_DATE, obj[k])):
            raise _bad(f"{k} 格式不正確")
    # 明細的日期（舊欄位 query；2026-12-17 起模型只寫 date_scope，單日／all 時當成 query）
    query = obj.get("query")
    if query is None and obj["intent"] == "query" and (scope := obj.get("date_scope")) is not None \
            and (scope in ("all", "today", "yesterday") or (isinstance(scope, str) and re.fullmatch(_DATE, scope))):
        query = scope
    if query is not None and not (query in ("all", "today", "yesterday")
                                  or (isinstance(query, str) and re.match(_DATE, query))):
        raise _bad("query 不合法")
    payer = obj["payer"]
    if payer is not None and not isinstance(payer, str):
        raise _bad("payer 不合法")
    participants = obj["participants"]
    return TextIntent(
        intent=obj["intent"],
        amount=_opt_amount(obj["amount"], "amount", POSITIVE_AMOUNT_RE),
        description=_opt_text(obj["description"], "description"),
        payer_key=payer,
        participant_keys=None if participants is None else _keys(participants, "participants"),
        exclude_keys=_keys(obj["exclude"] or [], "exclude"),
        date=obj["date"], query=query,
        needs_clarification=obj["needs_clarification"],
        clarification_reason=_opt_text(obj["clarification_reason"], "clarification_reason"),
        settle_currency=obj["settle_currency"] if obj["intent"] == "settle" else None,
        detail=obj["detail"] and obj["intent"] == "settle",
        items=_text_items(obj.get("items")) if obj["intent"] == "expense" else [],
        commands=_commands(obj.get("commands")) if obj["intent"] == "command" else [],
        **(_query_fields(obj) if obj["intent"] == "query" else {}),
        options=_options(obj.get("options")) if obj["intent"] == "unclear" else
        _options(obj.get("options"), expense=True) if obj["intent"] == "expense" and obj["needs_clarification"] else [],
        currency=_currency_code(obj.get("currency")) if obj["intent"] in ("expense", "repay") else None,
        **(_portion_fields(obj) if obj["intent"] == "expense" else {}),
        amount_text=_amount_text(obj.get("amount_text")) if obj["intent"] in ("expense", "repay") else None,
        understanding=_understanding(obj.get("understanding")),
        new_people=_new_people(obj.get("new_people")) if obj["intent"] in ("expense", "repay", "unclear") else [],
        include_keys=_also(obj.get("_also")) if obj["intent"] == "expense" else [],
        raw=obj,
    )


ALSO = "_also"          # 意圖物件裡「這筆也算她」的欄位名（只給程式用；模型輸出的由 drop_internal 丟掉）


def drop_internal(obj: Any) -> Any:
    """模型輸出：拿掉只給程式用的欄位（頂層與每一筆的 "_also"），模型寫了也不算。"""
    if not isinstance(obj, dict):
        return obj
    out = {k: v for k, v in obj.items() if k != ALSO}
    if isinstance(out.get("items"), list):
        out["items"] = [{k: v for k, v in it.items() if k != ALSO} if isinstance(it, dict) else it
                        for it in out["items"]]
    return out


def _also(v: Any) -> list[str]:
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def _new_people(v: Any) -> list[dict]:
    """名單上沒有的人（§5.4-A）：格式整理（不合格式的那一位直接丟掉；語意檢查在 app/inline_add.py）。"""
    if not isinstance(v, list):
        return []
    out = []
    for p in v[:MAX_NEW_PEOPLE + 1]:          # 多一個：超過上限時語意檢查看得到、整份當沒給
        if not isinstance(p, dict) or not isinstance(p.get("key"), str) or not isinstance(p.get("name"), str):
            out.append({"key": None, "name": "", "label": None, "maybe": []})   # 壞掉的一位：讓語意檢查整份不收
            continue
        label = p.get("label")
        out.append({"key": p["key"].strip(), "name": " ".join(p["name"].split())[:_TEXT_CAP],
                    "label": " ".join(label.split())[:_TEXT_CAP] or None if isinstance(label, str) else None,
                    "maybe": [k for k in p.get("maybe") or [] if isinstance(k, str)]
                    if isinstance(p.get("maybe"), list) else []})
    return out


def _amount_text(v: Any) -> str | None:
    """金額的原文寫法：不是字串或空 → 當作沒寫（舊輸出沒有這欄也一樣）；程式只拿來換算核對。"""
    if not isinstance(v, str):
        return None
    return " ".join(v.split())[:AMOUNT_TEXT_CAP] or None


def _understanding(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    return " ".join(v.split())[:UNDERSTANDING_CAP] or None


def _weights(v: Any, name: str) -> dict[str, int]:
    """份數 [{member, weight}] → {key: 份數}（份數 1 不留）。缺欄位（舊輸出）＝都是 1 份。
    不是整數、同一人寫兩次 → schema 錯；份數超出 1–20、人不在這一組 → 照樣帶出去，由護欄改問發話者（§8.4a）。"""
    if v is None:
        return {}
    if not isinstance(v, list):
        raise _bad(f"{name}.weights 不合法")
    out: dict[str, int] = {}
    for w in v:
        if not isinstance(w, dict):
            raise _bad(f"{name}.weights 不是物件")
        m, n = w.get("member"), w.get("weight")
        if not isinstance(n, int) or isinstance(n, bool):
            raise _bad(f"{name}.weights.weight 不是整數")
        if not isinstance(m, str) or m in out:
            raise _bad(f"{name}.weights.member 不合法")
        out[m] = n
    return {m: n for m, n in out.items() if n != 1}


def _portions(v: Any) -> list[tuple[str, list[str], str | None, bool, dict[str, int]]]:
    """分攤（§8.4a）：[{amount, amount_text, members, per_member, weights}] →
    [(金額字串, [key], 原文寫法, 每人金額?, {key: 份數})]。格式不對 → schema 錯；
    成員是否啟用、金額是否寫在原文、加總對不對由護欄查。"""
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_PORTIONS:
        raise _bad("portions 不合法")
    out = []
    for p in v:
        if not isinstance(p, dict):
            raise _bad("portions 不是物件")
        amount = _opt_amount(p.get("amount"), "portions.amount", POSITIVE_AMOUNT_RE)
        if amount is None:
            raise _bad("portions.amount 不可為空")
        members = _keys(p.get("members"), "portions.members")
        if not members:
            raise _bad("portions.members 不可為空")
        per_member = p.get("per_member") or False
        if not isinstance(per_member, bool):
            raise _bad("portions.per_member 不是布林")
        out.append((amount, members, _amount_text(p.get("amount_text")), per_member,
                    _weights(p.get("weights"), "portions")))
    return out


def _portion_fields(obj: dict) -> dict:
    """文字意圖與讀圖共用：portions／rest → TextIntent、ExtractionResult 同名的分法欄位。"""
    portions = _portions(obj.get("portions"))
    return {"portions": [(p[0], p[1]) for p in portions],
            "portion_texts": [p[2] for p in portions],
            "portion_per_member": [p[3] for p in portions],
            "portion_weights": [p[4] for p in portions],
            "rest_keys": _rest(obj.get("rest")),
            "rest_weights": _rest_weights(obj.get("rest"))}


def _rest(v: Any) -> list[str]:
    """剩下的錢由誰平分：{members: [...]}；null／空＝沒有剩下。"""
    if v is None:
        return []
    if not isinstance(v, dict):
        raise _bad("rest 不合法")
    return _keys(v.get("members") or [], "rest.members")


def _rest_weights(v: Any) -> dict[str, int]:
    if not isinstance(v, dict):
        return {}
    return _weights(v.get("weights"), "rest")


def _currency_code(v: Any) -> str | None:
    """LLM 回報的幣別：只收 3 個英文字母（大寫化）；其他寫法當作沒寫（程式另有規則檢查原文）。"""
    if isinstance(v, str) and re.fullmatch(r"[A-Za-z]{3}", v.strip()):
        return v.strip().upper()
    return None


def blank_intent(intent: str) -> dict:
    """所有欄位填預設值的意圖物件（給選項、學到的說法組回完整物件用）。"""
    return {"intent": intent, "amount": None, "amount_text": None, "description": None, "payer": None, "participants": None,
            "exclude": [], "date": None, "needs_clarification": False, "clarification_reason": None, "settle_currency": None,
            "detail": False, "items": [], "commands": [], "view": None, "date_scope": None, "category": None,
            "person": None, "options": [], "currency": None, "portions": [], "rest": None, "understanding": None}


def resolved_intent(resolved: Any) -> dict | None:
    """選項的 resolved → 完整意圖物件（照一般規則驗證）；不合法 → None。"""
    if not isinstance(resolved, dict) or resolved.get("intent") not in RESOLVED_INTENTS:
        return None
    full = blank_intent(resolved["intent"])
    for k in RESOLVED_KEYS[1:]:
        if resolved.get(k) is not None:
            full[k] = resolved[k]
    scope = full["date_scope"]
    if full["intent"] == "query" and (scope in ("all", "today", "yesterday")
                                      or (isinstance(scope, str) and re.fullmatch(_DATE, scope))):
        full["query"] = scope
    try:
        parse_text_intent(full)
    except ExtractorError:
        return None
    return full


def _options(v: Any, expense: bool = False) -> list[tuple[str, dict]]:
    """不合法的選項直接丟掉（少於 2 個由呼叫端改回一般的「看不懂」）。
    expense=True：記帳要提問（§7.5）的答案按鈕，只收完整的記帳意圖（按了照一般記帳護欄驗證後入帳）。"""
    if not isinstance(v, list):
        return []
    out = []
    for o in v[:MAX_OPTIONS]:
        if not isinstance(o, dict) or not isinstance(o.get("label"), str):
            continue
        label = " ".join(o["label"].split())[:20]
        full = resolved_intent(o.get("resolved"))
        if label and full is not None and label not in {x[0] for x in out}:
            out.append((label, full))
    if expense:
        return [(label, o) for label, o in out if o["intent"] == "expense"]
    if not any(o["intent"] == "repay" for _, o in out):     # 記帳選項只用在「還款還是記帳」二選一
        out = [(label, o) for label, o in out if o["intent"] != "expense"]
    return out


def _query_fields(obj: dict) -> dict:
    view, scope, cat, person = (obj.get(k) for k in ("view", "date_scope", "category", "person"))
    if view is not None and view not in QUERY_VIEWS:
        raise _bad("view 不合法")
    if scope is not None and not (scope in ("all", "today", "yesterday")
                                  or (isinstance(scope, str) and re.fullmatch(_DATE_SCOPE, scope))):
        raise _bad("date_scope 不合法")
    if cat is not None and cat not in CATEGORIES:
        raise _bad("category 不合法")
    if person is not None and not (isinstance(person, str) and re.fullmatch(r"m\d{1,9}", person)):
        raise _bad("person 不合法")
    return {"view": view or "list", "date_scope": scope, "category": cat, "person_key": person}


def _commands(v: Any) -> list[tuple[str, str | None]]:
    if not isinstance(v, list) or not 1 <= len(v) <= MAX_COMMANDS:
        raise _bad("commands 不合法")
    out = []
    for c in v:
        if not isinstance(c, dict) or c.get("name") not in COMMAND_NAMES:
            raise _bad("commands.name 不合法")
        args = _opt_text(c.get("args"), "commands.args")
        out.append((c["name"], None if c["name"] == "收款帳號" else args))    # 帳號不往下帶（remittance-info §5.2）
    return out


def _text_items(v: Any) -> list[TextItem]:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_TEXT_ITEMS:
        raise _bad("items 不合法")
    out = []
    for it in v:
        if not isinstance(it, dict):
            raise _bad("items 不是物件")
        payer = it.get("payer")
        if payer is not None and not isinstance(payer, str):
            raise _bad("items.payer 不合法")
        amount = _opt_amount(it.get("amount"), "items.amount", POSITIVE_AMOUNT_RE)
        if amount is None:
            raise _bad("items.amount 不可為空")
        parts = it.get("participants")
        out.append(TextItem(description=_opt_text(it.get("description"), "items.description"), amount=amount,
                            payer_key=payer, participant_keys=None if parts is None else _keys(parts, "participants"),
                            exclude_keys=_keys(it.get("exclude") or [], "exclude"),
                            amount_text=_amount_text(it.get("amount_text")),
                            include_keys=_also(it.get(ALSO))))
    return out
