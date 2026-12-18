"""切字檢查：估算每個不換行、不縮字的文字實際寬度，放不進格子就列出來。

LINE 不換行（wrap 預設 false）的文字太長時會被截成「…」或直接切掉（擁有者回報「最後一欄常被吃掉」）。
這裡用保守的估算（多算 10%）掃過 --stress 的每張卡片：
- 字寬：全形／中日韓／emoji＝1 em，其餘（數字、英文、符號）＝0.6 em；字級 px 見 flex.FONT_PX（估算函式跟 flex.cell_name 共用）。
- bubble 內寬：nano 120、micro 160、kilo 260、mega 300、giga 330（手機上 giga 被螢幕寬卡住，不是 500），扣掉 header/body/footer 的 paddingAll（預設 20）。
- 水平 box：flex 0 的子元件吃內容寬，其餘依 flex 比例分（預設 flex 1），先扣 spacing／margin。
shrink-to-fit 的文字不檢查（放不下會縮字）；wrap true 的會換行，不會被切。
"""

from __future__ import annotations

import json
import subprocess
import sys

from app import card_samples, flex

BUBBLE_PX = {"nano": 120, "micro": 160, "kilo": 260, "mega": flex.PHONE_MEGA_PX, "giga": flex.PHONE_GIGA_PX}
SPACE_PX = {"none": 0, "xs": 2, "sm": 4, "md": 8, "lg": 12, "xl": 16, "xxl": 20}
SAFETY = flex.SAFETY


def _px(v, default: float = 0, base: float | None = None) -> float:
    if v is None:
        return default
    if isinstance(v, str):
        if v.endswith("px"):
            return float(v[:-2])
        if v.endswith("%") and base is not None:
            return base * float(v[:-1]) / 100
        return SPACE_PX.get(v, default)
    return default


def text_px(node: dict) -> float:
    return flex.text_px(node["text"], node.get("size", "md"), node.get("weight") == "bold")


def natural(node: dict) -> float:
    """flex 0 元件的內容寬。"""
    t = node.get("type")
    if t == "text":
        return text_px(node)
    if t == "button":
        return len(node["action"].get("label", "")) * 14 + 32
    if t == "box":
        pad = _px(node.get("paddingAll")) * 2 + _px(node.get("paddingStart")) + _px(node.get("paddingEnd"))
        kids = node.get("contents", [])
        if node.get("layout") in ("horizontal", "baseline"):
            return pad + sum(natural(k) + _px(k.get("margin")) for k in kids)
        return pad + max((natural(k) for k in kids), default=0)
    return 0


def check_box(box: dict, width: float, path: str, out: list) -> None:
    pad_all = _px(box.get("paddingAll"))
    width -= _px(box.get("paddingStart"), pad_all) + _px(box.get("paddingEnd"), pad_all)
    if "width" in box:
        width = min(width, _px(box["width"], width, width))
    kids = box.get("contents", [])
    if box.get("layout") in ("horizontal", "baseline"):
        gap = _px(box.get("spacing"))
        used = 0.0
        flexes = []
        for i, k in enumerate(kids):
            if i:
                used += _px(k.get("margin"), gap) if "margin" in k else gap
            f = k.get("flex", 1)
            if f == 0:
                w = natural(k)
                used += w
            flexes.append(f)
        free = width - used
        total = sum(flexes)
        for k, f in zip(kids, flexes, strict=True):
            if f == 0:
                w = natural(k)
                if free < 0 and k.get("type") == "text" and k.get("adjustMode") != "shrink-to-fit":
                    out.append((path, k["text"], round(w), round(w + free)))   # 整列塞不下 → flex 0 也會被擠
                elif k.get("type") == "box":
                    check_box(k, w, path, out)
                continue
            check_node(k, max(free, 0) * f / total, path, out)
    else:
        for k in kids:
            check_node(k, width, path, out)


STRICT = False      # True：連 shrink-to-fit 也檢查（一般情況要原尺寸放得下，不該縮字）


def check_node(node: dict, width: float, path: str, out: list) -> None:
    t = node.get("type")
    if t == "box":
        check_box(node, width, path, out)
    elif t == "text":
        if node.get("wrap") or node.get("contents") or (node.get("adjustMode") == "shrink-to-fit" and not STRICT):
            return
        need = text_px(node) * SAFETY
        if need > width:
            out.append((path, node["text"], round(need), round(width)))


def check_bubble(bubble: dict, path: str) -> list:
    out: list = []
    inner = BUBBLE_PX[bubble.get("size", "mega")]
    for part in ("header", "hero", "body", "footer"):
        if block := bubble.get(part):
            if block.get("type") != "box":
                continue
            pad = _px(block.get("paddingAll"), 20)
            pad_s, pad_e = _px(block.get("paddingStart"), pad), _px(block.get("paddingEnd"), pad)
            check_box({**block, "paddingAll": None, "paddingStart": None, "paddingEnd": None},
                      inner - pad_s - pad_e, f"{path}.{part}", out)
    return out


def bubbles(msg: dict) -> list[dict]:
    c = msg["contents"]
    return c["contents"] if c["type"] == "carousel" else [c]


def clipped(cases: dict) -> list:
    problems = []
    for name, msg in cases.items():
        if msg is None:
            continue
        for i, b in enumerate(bubbles(msg)):
            for path, text, need, have in check_bubble(b, f"{name}[{i}]"):
                problems.append(f"{path}: 「{text}」需要約 {need}px，只有 {have}px")
    return problems


def test_estimator_sanity():
    assert text_px({"text": "−999.00", "size": "xs"}) == 7 * 0.6 * 13
    assert text_px({"text": "淨額", "size": "xs"}) == 2 * 13
    tiny = {"type": "bubble", "size": "kilo", "body": {"type": "box", "layout": "horizontal", "contents": [
        {"type": "text", "text": "名字", "flex": 3}, {"type": "text", "text": "−12,345.00", "flex": 1}]}}
    assert len(check_bubble(tiny, "t")) == 1                       # 最後一欄太窄 → 抓得到
    tiny["body"]["contents"][1]["adjustMode"] = "shrink-to-fit"
    assert check_bubble(tiny, "t") == []
    # 擁有者回報的原版摘要表（mega、四欄 flex 3、粗體淨額）：嚴格模式下「−999.00」會被抓到
    old = {"type": "bubble", "size": "mega", "body": {"type": "box", "layout": "horizontal", "spacing": "xs",
           "contents": [{"type": "text", "text": "阿明", "size": "xs", "flex": 3}]
           + [{"type": "text", "text": "999.00", "size": "xs", "flex": 3}] * 2
           + [{"type": "text", "text": "−999.00", "size": "xs", "flex": 3, "weight": "bold"}]}}
    assert [x[1] for x in check_bubble(old, "t")] == ["−999.00"]


def test_no_card_clips_text():
    cases = {**card_samples.stress_cases(), **{f"check:{k}": v for k, v in card_samples.check_cases().items()}}
    problems = clipped(cases)
    assert not problems, "\n".join(problems)


def test_typical_table_fits_without_shrinking(monkeypatch):
    """一般上限（6 字中文名、±12,345.00）：摘要表的數字原尺寸就放得下，縮字只是極端情況的保險。"""
    monkeypatch.setattr(sys.modules[__name__], "STRICT", True)
    cases = card_samples.table_cases()
    problems = clipped({"settle_typical_5digit": cases["settle_typical_5digit"]})
    assert not problems, "\n".join(problems)
    assert any("−12,345.00" == n.get("text") for n in _walk(cases["settle_typical_5digit"]))


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def test_stress_script_matches_samples():
    out = subprocess.run([sys.executable, "scripts/flex_preview.py", "--stress"], capture_output=True, text=True,
                         check=True)
    names = [c["name"] for c in json.loads(out.stdout)]
    assert names == [k for k, v in card_samples.stress_cases().items() if v is not None]


def test_every_carousel_has_one_bubble_size():
    """LINE 回 400「not allowed to mix different bubble size in a carousel」：每個 carousel 只能一種 size。"""
    msgs = [*card_samples.stress_cases().values(), *card_samples.check_cases().values(),
            *card_samples.check_messages()]
    carousels = [m["contents"] for m in msgs if m and m["contents"]["type"] == "carousel"]
    assert len(carousels) >= 10
    for c in carousels:
        assert len({b.get("size", "mega") for b in c["contents"]}) == 1, [b.get("size") for b in c["contents"]]
