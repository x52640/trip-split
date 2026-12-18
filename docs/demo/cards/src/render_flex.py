"""LINE Flex Message（bubble／carousel）→ HTML／CSS 的近似重繪（只用標準函式庫）。

給 README 示範圖用：把 bot 實際輸出的 Flex JSON 畫成「大概長這樣」的卡片。
不是 LINE 官方渲染器，字型、行高、按鈕尺寸都是近似值；不認得的屬性一律忽略。

    from render_flex import render_message, CSS
    html = render_message(flex_message_or_contents)
"""

from __future__ import annotations

import html

# LINE 文件的關鍵字尺寸（px，近似）
TEXT_SIZE = {"xxs": 11, "xs": 13, "sm": 14, "md": 16, "lg": 19, "xl": 22, "xxl": 29, "3xl": 35, "4xl": 48, "5xl": 74}
GAP = {"none": 0, "xs": 2, "sm": 4, "md": 8, "lg": 12, "xl": 16, "xxl": 20}
PAD = {"none": 0, "xs": 2, "sm": 4, "md": 8, "lg": 12, "xl": 16, "xxl": 20}
RADIUS = {"none": 0, "xs": 2, "sm": 4, "md": 8, "lg": 12, "xl": 16, "xxl": 20}
BUBBLE_W = {"nano": 120, "micro": 160, "deca": 220, "hecto": 241, "kilo": 260, "mega": 300, "giga": 500}
BLOCK_PAD = {"header": "20px 20px 4px", "hero": "0", "body": "14px 20px 18px", "footer": "4px 10px 10px"}

CSS = """
.fx-bubble{background:#fff;border-radius:12px;overflow:hidden;max-width:100%;box-sizing:border-box;
  display:flex;flex-direction:column;flex-shrink:0;color:#111;
  font-family:-apple-system,"PingFang TC","Hiragino Sans","Noto Sans CJK TC","Helvetica Neue",sans-serif;
  line-height:1.4;-webkit-font-smoothing:antialiased}
.fx-carousel{display:flex;gap:8px;align-items:flex-start}
.fx-box{display:flex;min-width:0;box-sizing:border-box}
.fx-v{flex-direction:column}
.fx-h{flex-direction:row}
.fx-b{flex-direction:row;align-items:baseline}
.fx-text{min-width:0;white-space:pre-wrap;word-break:break-word}
.fx-nowrap{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fx-sep{background:#e3e5e8;flex:none;align-self:stretch}
.fx-h>.fx-sep{width:1px}
.fx-v>.fx-sep{height:1px}
.fx-btn{display:flex;align-items:center;justify-content:center;border-radius:8px;min-width:0;
  font-size:14px;padding:0 8px;box-sizing:border-box;text-align:center;overflow:hidden;white-space:nowrap;
  text-overflow:ellipsis}
.fx-btn-primary{background:#2a9d5c;color:#fff}
.fx-btn-secondary{background:#e8eaee;color:#111}
.fx-btn-link{background:transparent;color:#3a6ea5}
.fx-img{background:#d8dbe0;display:flex;align-items:center;justify-content:center;color:#888;font-size:12px}
"""

# 縮字（adjustMode: shrink-to-fit）：畫完後用 JS 把放不下的字縮小
SHRINK_JS = """
<script>
document.querySelectorAll('[data-shrink]').forEach(function(el){
  var s = parseFloat(getComputedStyle(el).fontSize);
  while (el.scrollWidth > el.clientWidth + 0.5 && s > 7) { s -= 0.5; el.style.fontSize = s + 'px'; }
});
</script>
"""


def _px(v, table: dict, default: int | None = None) -> int | None:
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        if v in table:
            return table[v]
        if v.endswith("px"):
            try:
                return int(float(v[:-2]))
            except ValueError:
                return default
    return default


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def _style(d: dict) -> str:
    return ";".join(f"{k}:{v}" for k, v in d.items() if v is not None)


def _common(node: dict, st: dict, parent_layout: str) -> None:
    """flex、位置（offset）、寬高、對齊等元件共用屬性。"""
    default_flex = 1 if parent_layout in ("horizontal", "baseline") else 0
    f = node.get("flex", default_flex)
    if parent_layout in ("horizontal", "baseline"):
        st["flex"] = f"{f} 1 0px" if f else "0 0 auto"
    else:
        st["flex"] = f"{f} 1 auto" if f else "none"
    g = node.get("gravity")
    if g and parent_layout == "horizontal":
        st["align-self"] = {"top": "flex-start", "center": "center", "bottom": "flex-end"}.get(g)
    for k in ("width", "height", "maxWidth", "maxHeight"):
        v = node.get(k)
        if isinstance(v, str) and (v.endswith("px") or v.endswith("%")):
            st[{"maxWidth": "max-width", "maxHeight": "max-height"}.get(k, k)] = v
    if node.get("position") == "absolute":
        st["position"] = "absolute"
    for k, css in (("offsetTop", "top"), ("offsetBottom", "bottom"), ("offsetStart", "left"), ("offsetEnd", "right")):
        v = _px(node.get(k), PAD)
        if v is not None:
            st[css] = f"{v}px"
            st.setdefault("position", "relative")


def _gap_style(node: dict, idx: int, parent: dict) -> dict:
    """margin 覆蓋父層的 spacing；第一個子元件沒有前距。"""
    if idx == 0:
        return {}
    gap = _px(node.get("margin"), GAP)
    if gap is None:
        gap = _px(parent.get("spacing"), GAP, 0)
    if not gap:
        return {}
    side = "margin-top" if parent.get("layout") == "vertical" else "margin-left"
    return {side: f"{gap}px"}


def _render(node: dict, parent: dict, idx: int) -> str:
    t = node.get("type")
    layout = parent.get("layout", "vertical")
    st = _gap_style(node, idx, parent)
    if t == "box":
        return _box(node, layout, st)
    if t == "text":
        return _text(node, layout, st)
    if t == "separator":
        st["background"] = node.get("color")
        return f'<div class="fx-sep" style="{_style(st)}"></div>'
    if t == "spacer":
        size = _px(node.get("size"), GAP, 8)
        st["flex"] = "none"
        st["height" if layout == "vertical" else "width"] = f"{size}px"
        return f'<div style="{_style(st)}"></div>'
    if t == "filler":
        st["flex"] = f"{node.get('flex', 1)} 1 0px"
        return f'<div style="{_style(st)}"></div>'
    if t == "button":
        return _button(node, layout, st)
    if t == "image":
        _common(node, st, layout)
        st["height"] = "120px"
        st["border-radius"] = "6px"
        return f'<div class="fx-img" style="{_style(st)}">image</div>'
    if t == "icon":
        return f'<span style="{_style(st)}">•</span>'
    return ""            # 不認得的元件：略過


def _box(node: dict, parent_layout: str, st: dict) -> str:
    layout = node.get("layout", "vertical")
    cls = {"vertical": "fx-v", "horizontal": "fx-h", "baseline": "fx-b"}.get(layout, "fx-v")
    _common(node, st, parent_layout)
    if node.get("backgroundColor"):
        st["background"] = node["backgroundColor"]
    r = _px(node.get("cornerRadius"), RADIUS)
    if r:
        st["border-radius"] = f"{r}px"
        st["overflow"] = "hidden"
    bw = node.get("borderWidth")
    if bw:
        st["border"] = f"{_px(bw, {'light': 1, 'normal': 1, 'medium': 2, 'semi-bold': 3, 'bold': 4}, 1)}px solid " \
                       f"{node.get('borderColor', '#ddd')}"
    pa = _px(node.get("paddingAll"), PAD)
    if pa is not None:
        st["padding"] = f"{pa}px"
    for k, css in (("paddingTop", "padding-top"), ("paddingBottom", "padding-bottom"),
                   ("paddingStart", "padding-left"), ("paddingEnd", "padding-right")):
        v = _px(node.get(k), PAD)
        if v is not None:
            st[css] = f"{v}px"
    jc = {"flex-start": "flex-start", "center": "center", "flex-end": "flex-end",
          "space-between": "space-between", "space-around": "space-around", "space-evenly": "space-evenly"}
    if node.get("justifyContent") in jc:
        st["justify-content"] = jc[node["justifyContent"]]
    if node.get("alignItems") in jc:
        st["align-items"] = jc[node["alignItems"]]
    inner = "".join(_render(c, node, i) for i, c in enumerate(node.get("contents") or []))
    return f'<div class="fx-box {cls}" style="{_style(st)}">{inner}</div>'


def _text(node: dict, parent_layout: str, st: dict) -> str:
    _common(node, st, parent_layout)
    size = _px(node.get("size"), TEXT_SIZE, 14)
    st["font-size"] = f"{size}px"
    st["color"] = node.get("color", "#111111")
    if node.get("weight") == "bold":
        st["font-weight"] = "700"
    if node.get("style") == "italic":
        st["font-style"] = "italic"
    if node.get("decoration") in ("underline", "line-through"):
        st["text-decoration"] = node["decoration"]
    st["text-align"] = {"start": "left", "center": "center", "end": "right"}.get(node.get("align"), None)
    lines = node.get("maxLines")
    cls = "fx-text"
    attrs = ""
    if not node.get("wrap"):
        cls += " fx-nowrap"
        if node.get("adjustMode") == "shrink-to-fit":
            attrs = " data-shrink"
    elif lines:
        st.update({"display": "-webkit-box", "-webkit-line-clamp": str(lines), "-webkit-box-orient": "vertical",
                   "overflow": "hidden"})
    if node.get("contents"):                     # span
        spans = []
        for s in node["contents"]:
            if s.get("type") != "span":
                continue
            sst = {"color": s.get("color"), "font-weight": "700" if s.get("weight") == "bold" else None}
            if s.get("size"):
                sst["font-size"] = "%dpx" % _px(s.get("size"), TEXT_SIZE, size)
            spans.append('<span style="%s">%s</span>' % (_style(sst), _esc(s.get("text"))))
        body = "".join(spans)
    else:
        body = _esc(node.get("text"))
    return f'<div class="{cls}" style="{_style(st)}"{attrs}>{body}</div>'


def _button(node: dict, parent_layout: str, st: dict) -> str:
    _common(node, st, parent_layout)
    style = node.get("style", "link")
    h = 40 if node.get("height") == "sm" else 52
    st["height"] = f"{h}px"
    if node.get("color"):
        st["background" if style != "link" else "color"] = node["color"]
    label = (node.get("action") or {}).get("label", "")
    return f'<div class="fx-btn fx-btn-{_esc(style)}" style="{_style(st)}">{_esc(label)}</div>'


def render_bubble(b: dict, max_width: int | None = None) -> str:
    w = BUBBLE_W.get(b.get("size", "mega"), 300)
    if max_width:
        w = min(w, max_width)
    styles = b.get("styles") or {}
    parts = []
    for block in ("header", "hero", "body", "footer"):
        node = b.get(block)
        if not node:
            continue
        bst = {"padding": BLOCK_PAD[block]}
        bg = (styles.get(block) or {}).get("backgroundColor") or node.get("backgroundColor")
        if bg:
            bst["background"] = bg
        if node.get("type") == "box":
            # 區塊外框的 padding 交給 box 自己（paddingAll 有寫就覆蓋預設）
            if any(k in node for k in ("paddingAll", "paddingTop", "paddingBottom", "paddingStart", "paddingEnd")):
                bst = {"background": bg} if bg else {}
            inner = _box(node, "vertical", {})
        else:
            inner = _render(node, {"layout": "vertical"}, 0)
        if (styles.get(block) or {}).get("separator"):
            bst["border-top"] = "1px solid #e3e5e8"
        parts.append(f'<div class="fx-block fx-{block}" style="{_style(bst)}">{inner}</div>')
    return f'<div class="fx-bubble" style="width:{w}px">{"".join(parts)}</div>'


def render_contents(contents: dict, max_width: int | None = None) -> str:
    if contents.get("type") == "carousel":
        return '<div class="fx-carousel">' + "".join(
            render_bubble(b, max_width) for b in contents.get("contents") or []) + "</div>"
    return render_bubble(contents, max_width)


def render_message(msg: dict, max_width: int | None = None) -> str:
    """msg：整則 flex 訊息（type=flex）或直接是 contents（bubble／carousel）。"""
    contents = msg.get("contents") if msg.get("type") == "flex" else msg
    return render_contents(contents or {}, max_width)
