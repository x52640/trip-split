"""固定指令開頭、但參數明顯是口語 → 交給 LLM（只有參數乾淨時才由規則處理）；規則備援的口語說法 → 固定指令。"""

from __future__ import annotations

import re

from .. import currency as cur
from ..context import Ctx
from ..db import Database
from ..entries import Roster
from ..text_parser import PLACEHOLDER, norm_name, normalize

from .common import EDIT_RE, FX_CMD_RE, FX_SUB_RE, REPAY_RE
from .members import RESERVED_NAMES, _bad_nickname
from .repayment import REPAY_ARGS
from .aliases import MAX_ALIASES, _ALIAS_CHANGE_WORDS, _alias_args, _bad_alias

# 參數裡又出現另一個指令字（「我是 Remus, 別名 R」）＝一句話講好幾件事
_OTHER_CMD = re.compile(r"別名|暱稱|我是|明細|結算|匯率|還款|名單確認|成員停用|成員啟用|加成員|成員改名")
_CJK = re.compile(r"[\u3400-\u9fff]")
_ALIAS_NL = re.compile(r"哪些|什麼|甚麼|啥|嗎|呢|幾個|[?？]")
# 名字的「口語型」錯誤：空白／分隔標點／問號、太長、保留字（「我」「大家」）；數字、# @ 算打錯格式（照舊教格式）
_NL_NAME_CHARS = re.compile(r"[\s,，、;；:：|｜?？]")


def _natural_name(name: str) -> bool:
    """這個「名字」不合格，而且看起來是一句話（有中文且錯在分隔符／長度／保留字），不是打錯格式。"""
    if not name or not _CJK.search(name) or not _bad_nickname(name) or PLACEHOLDER.search(name):
        return False
    return bool(_NL_NAME_CHARS.search(name)) or len(name) > 20 or name in RESERVED_NAMES \
        or name.endswith(("付", "分")) or name.startswith("除了")


def defers(db: Database, ctx: Ctx, text: str) -> bool:
    """defers_to_llm 再加一條要查名單的：「我是X」沒空格時，只有 X 剛好是現有暱稱／別名才由規則處理
    （無害：改回自己的名字或回「已被使用」）；其他（「我是說晚餐要分」「我是新來的」）交給 LLM。"""
    text = normalize(text)
    if defers_to_llm(text):
        return True
    if text.startswith("我是") and len(text) > 2 and text[2] != " ":
        with db.read() as conn:
            names = Roster(conn, ctx.group_id).by_name
        return norm_name(text[2:]) not in names
    if (m := re.fullmatch(r"成員\s+(\S.*)", text)) and not PLACEHOLDER.fullmatch(m[1].strip()):
        # 「成員 奶奶」：奶奶是名單上的名字或別名才由規則開成員卡；其他（「成員 有誰」）交給 LLM
        with db.read() as conn:
            names = Roster(conn, ctx.group_id).by_name
        return norm_name(m[1].strip()) not in names
    return False


def defers_to_llm(text: str) -> bool:
    """固定指令開頭（我是、別名、明細…），但參數不是這個指令的格式、看起來是口語 → True（交給 LLM）。
    只是格式打錯一點（「改 #2 金額 abc」「我是 R2D2」「明細 2027-1-9」）→ False，照舊回格式提示。
    LLM 不可用時呼叫端用 run(llm=False)，同樣回格式提示。"""
    text = normalize(text)
    if text.startswith("我是"):
        arg = text[2:].strip()
        if text.startswith("我是不是"):                     # 「我是不是欠阿明錢」是問句，不是登記
            return True
        return bool(arg) and (bool(_OTHER_CMD.search(arg)) or _natural_name(arg))
    if text.startswith("別名 "):
        words = text[3:].split()
        if "刪" in words:                                  # 刪除照舊走規則（舊的怪別名如「還有:R」刪得掉）
            return False
        arg = " ".join(words)
        if _OTHER_CMD.search(arg) or _ALIAS_CHANGE_WORDS.search(arg) or _ALIAS_NL.search(arg):
            return True
        return any(_natural_name(w) for w in _alias_args(arg).split() if not PLACEHOLDER.fullmatch(w))
    if m := re.fullmatch(r"加成員\s*(.+)", text):
        # 「加成員 奶奶，她沒有LINE」「加成員 奶奶 跟 小宇?」：名字裡有標點、太長、保留字 → 一句話（交給 LLM 抓名字）
        arg = m[1]
        words = [w for w in re.split(r"[\s、]+", arg) if w]
        return bool(_OTHER_CMD.search(arg)) or any(_natural_name(w) or w in ("跟", "和", "還有", "以及") for w in words)
    if m := re.fullmatch(r"成員改名\s*(.+)", text):
        # 「成員改名 奶奶改成阿嬤」「成員改名 奶奶 叫 阿嬤 好了」：不是「舊 新」兩個名字 → 一句話（交給 LLM）
        words = m[1].split()
        return bool(_OTHER_CMD.search(m[1])) or len(words) > 2 or any(_natural_name(w) for w in words) \
            or bool(re.search(r"改成|改為|換成|改叫", m[1]))
    if m := re.fullmatch(r"成員(?:停用|啟用)\s*(.*)", text):
        return bool(_CJK.search(m[1])) and bool(_NL_NAME_CHARS.search(m[1]))   # 「阿明 跟 小王」：好幾個人／一句話
    if text.startswith("明細"):
        arg = re.sub(r"第\s*\d+\s*頁$", "", text[2:]).strip()
        return arg not in ("", "全部", "今天", "昨天") and bool(_CJK.search(arg))
    if text.startswith("確認"):
        return bool(_CJK.search(text[2:])) and not re.search(r"\d", text[2:])   # 「確認名單」；「確認 #12 了」照舊教格式
    if REPAY_RE.match(text):
        # 參數對不上「X 給 Y 金額」→ 交給 LLM（還款確認卡）；LLM 不可用才回格式（§7.5：格式錯不直接報錯）
        arg = text[2:].strip()
        return bool(arg) and not REPAY_ARGS.fullmatch(arg)
    if FX_CMD_RE.match(text):
        # 「匯率 現在多少」「匯率 8.5元」→ LLM（查牌價／設定確認卡）；數字格式對但不合理（匯率 50）照舊回規則的錯誤
        arg = text[2:].strip()
        from .settle_fx import is_rate_syntax
        return bool(arg) and not FX_SUB_RE.fullmatch(arg) and not is_rate_syntax(arg)
    if m := EDIT_RE.match(text):
        arg = text[len(m[1]):].strip()
        return bool(_CJK.search(arg)) and not re.search(r"\d", arg)   # 沒有 #編號（「刪 別名 R」「改 晚餐的金額」）
    return False


# ---- 口語說法 → 固定指令（規則備援）----

_NAME_TOKEN = r"[^\s\d#@⟦⟧,、，。！？!?]{1,20}"
_RATE = r"(\d{1,2}(?:\.\d{1,8})?)"
_CUR = cur.ALIAS_RX          # 還款備援的幣別寫法讀幣別表（跟 repayment.py 一致；§5.5）


_ALIAS_LEAD = (r"(?:我的別名(?:是|有|叫)?|別名是|設別名|設定別名|(?:幫|替)我(?:加|設|設定|新增)別名|"
               r"我也叫|我還叫|我的綽號(?:是)?)")
_ALIAS_FILLER = r"(?:還有|也有|也叫|還叫|再加|加上|新增|多一個)"
_ALIAS_ASK = re.compile(r"還有|哪些|什麼|甚麼|啥|嗎|呢|幾個|多少|[?？]")
ALIAS_LIST_ASK = {"我的別名", "我的別名有哪些", "我的別名是什麼", "我的別名是啥", "我有哪些別名", "我有什麼別名",
                  "我的別名呢"}


def _canonical_alias(text: str) -> str | None:
    """口語設別名 → 「別名 R Re」；只在毫無疑問時（每個詞都是合格別名、不像問句）。其他 → None（交給 LLM）。"""
    if text.rstrip("?？") in ALIAS_LIST_ASK:
        return "別名"                                   # 問自己的別名 → 列出（唯讀）
    m = re.fullmatch(rf"{_ALIAS_LEAD}\s*(?:{_ALIAS_FILLER})?\s*[:：]?\s*(.+)", text)
    if not m or _ALIAS_ASK.search(m[1]):
        return None
    args = _alias_args(m[1])
    words = args.split()
    if not words or len(words) > MAX_ALIASES or any(_bad_alias(w) for w in words):
        return None
    return f"別名 {args}"


def canonical(text: str) -> tuple[str, bool] | None:
    """規則備援（LLM 失敗、逾時、名額滿）時才用：口語說法 → (固定指令, 是否要先確認)；不是這些說法 → None。
    平常口語一律交給 LLM（commands.run 不呼叫這裡）。"""
    if alias := _canonical_alias(text):
        return alias, False
    if m := re.fullmatch(rf"(?:我的暱稱(?:是|改成|改為)?|暱稱(?:是|改成|改為)?)\s*({_NAME_TOKEN})", text):
        return f"我是 {m[1]}", False
    if m := re.fullmatch(rf"我叫\s*({_NAME_TOKEN})", text):
        return f"我是 {m[1]}", True                      # 「我叫車了」之類：先確認
    if text in ("確認名單", "名單確定", "名單沒問題", "確定名單"):
        return "名單確認", False
    if text in ("成員名單", "名單", "成員列表", "有誰", "看成員", "成員有誰"):
        return "成員", False
    if m := re.fullmatch(rf"(?:幫我)?(?:把)?匯率\s*(?:設|設成|設為|設定為|改|改成|改為|=|是)\s*{_RATE}", text):
        return f"匯率 {m[1]}", False
    if m := re.fullmatch(rf"我(?:已經)?還(?:給)?\s*({_NAME_TOKEN}?)\s*((?:(?:{_CUR})\s*)?\d[\d,.]*(?:\s*(?:{_CUR}))?)\s*(?:了)?",
                         text, flags=re.I):
        if m[1]:
            return f"還款 我 給 {m[1]} {m[2]}", True        # 「我還沒吃 100」之類：先確認
    return None
