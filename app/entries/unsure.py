"""規則備援（模型連不上）：句子裡還有規則讀不懂的「誰分、誰付、還款」→ 先不記帳（RD-09、ISS-0040）。

規則讀不懂的字原本一律當品名、照全部分記，「阿明不吃 其他人分」就會記成四人平分。這裡只看 parse_entry 挑剩的字。
不記＝請他多打一次，記錯＝算錯錢，所以分不出來時選不記。一般品名（「四人套票」「不二家」「伴手禮給媽媽」）照記。
模型有回應、按鈕確認過、固定格式與網頁表單都不經過這裡（只有 plan(intent=False) 會呼叫）。
"""

from __future__ import annotations

import re

from .. import currency as cur
from ..text_parser import Parsed

UNSURE = "我剛剛沒連上，這句誰分、誰付我看不懂，還沒記 🙏 請晚點整句再打一次；急的話照這樣寫：晚餐 120 全部分"

_N = r"[\d半一二兩三四五六七八九十]+"
_GROUP = r"(?:其他人|別人|其餘的?人?|剩下的?人?|大家|大夥|你們|妳們|您們|他們|她們|咱們|各位|每個?人|所有人?|全[部員體團家]|一家)"
_CJK = r"[\u3400-\u9fff]"
_MONEY = rf"(?:{cur.ALIAS_RX}|[$¥])"

# 不管有沒有寫「全部分」都算：在講某個人不分、份數、其他人怎麼分、各付各的、錢是給我的
_ALWAYS = re.compile(
    r"[不沒没]有?(?:吃|喝|來|去|分|算|出|跟|參加|加入)(?![到完起])|[沒没]到|不用(?=\s|$|[付出分算])"
    rf"|(?:[我你妳他她]|[出算佔])\s*{_N}\s*份"
    r"|其[他它]人|其他(?:平|均)?分|其餘|剩下|別人|除了|以外|只(?:有|算)"
    r"|各(?:付|出|自|半)|對半|一人一半|我(?:只|要|多|先)?出(?=\s|$|[一兩半])"
    r"|(?:還|還給|欠|給)我(?!們)"
    rf"|我請客|請\s*(?:我們|{_GROUP})(?!\S*[分攤付])")
# 沒寫誰分時才算：寫了「全部分」的「付給司機」「匯給民宿」是一般花費
_NO_CLAUSE = re.compile(r"給了|[轉匯還交拿付]給|[還轉匯]了|還[錢款]|欠|我(?:要)?給|我請|請客")
# 沒寫誰分、或只寫「分」：前面這串在講是哪幾個人
_WHO = re.compile(rf"我\s*[跟和與及、]|[我你妳他她咱]們\s*(?:另外)?{_N}(?:個人?|位|人)")
_WHO_ALL = re.compile(rf"我\s*[跟和與及、]\s*{_GROUP}")
# 沒讀成子句的「…分」（「三七分」「他們兩個分」）；整群平分、「積分」這種名詞不算
_SPLIT_WORD = re.compile(r"(?:分攤?|均攤|平攤)[了的喔哦噢囉啦耶吧]*$")
_SPLIT_ALL = re.compile(rf"(?:我們|{_GROUP}|一起|都|來|要|請)*(?:平|均)?(?:分一)?分?攤?[了的喔哦噢囉啦耶吧]*")
_SPLIT_NOUN = re.compile(r".*[部積學成養水滿]分")
# 已經寫清楚哪幾個人分（「除了阿明 其他人分」「我跟阿明分 其他人不用」）：這種「其他人」跟讀到的一樣，不算
_REST_AGREES = re.compile(r"(?:其他人|其餘的?人?|剩下的?人?)(?:都|平|均|一起)*(?:分|不用|[不沒没]有?(?:分|算|吃|喝|來|去))?(?=\s|$)|只有?(?=\s|$)")
# 一個人多少（「每人 100」「100 一人」）：總額不是這個數字
_EACH = re.compile(rf"(?:每個?人|每位|一個?人|各)\s*(?:付|出|要|是)?\s*{_MONEY}?\s*\d"
                   rf"|\d\s*(?:{_MONEY}|元|塊)?\s*(?:/|每|一)\s*個?[人位](?=\s|$)", re.I)
# 只寫人數（「午餐 3人 RM90」）：不知道是哪幾個。自成一詞才算，「四人套票」「雙人房」是品名
_HEADCOUNT = re.compile(rf"(?<!\S){_N}\s*(?:個\s*)?[人位](?!\S)")


def _named(text: str, names: list[str]) -> bool:
    """剩下的字裡有名單上的人。人名在品名裡（「阿明生日蛋糕」）也算：跟「阿明刷卡」「阿明半份」分不出來。
    - 英數名字要整個詞（「R」不會中「RM」「Grab」「A5」）；一個字母緊接「恤、號、級、型」是品名（「T恤」「M號」）。
    - 一個中文字的別名要自己成一個詞（「明」不會中「明太子」）。"""
    low = text.casefold()
    for n in names:
        before = r"(?<![a-z0-9])" if n[0].isascii() else ""
        after = r"(?![a-z0-9])" if n[-1].isascii() else ""
        if len(n) == 1:
            before, after = (before, after + "(?![恤號級型])") if n.isascii() else (f"(?<!{_CJK})", f"(?!{_CJK})")
        if re.search(before + re.escape(n) + after, low):
            return True
    return False


def unsure(parsed: Parsed, names: list[str]) -> bool:
    """規則挑剩的字還在講誰分、誰付或還款 → True（這句不能照規則記）。names：Roster.names()。"""
    text, split = parsed.unread, parsed.split
    kind = split.kind if split is not None else None
    # 零散的 @（「不含 @阿明」「@阿明 跟我」）分不出是只有他還是不含他；「跟阿明分」可能漏了「我」
    if (split is not None and split.loose) or parsed.starts_with_connector:
        return True
    if _named(text, names) or _EACH.search(parsed.amount_pool) or _HEADCOUNT.search(text):
        return True
    if kind in ("list", "exclude"):
        text = _REST_AGREES.sub(" ", text)
    if kind in (None, "default"):
        text = _WHO_ALL.sub(" ", text)
        if _WHO.search(text):
            return True
    if _ALWAYS.search(text):
        return True
    return kind is None and (_NO_CLAUSE.search(text) is not None or any(
        _SPLIT_WORD.search(w) and not _SPLIT_ALL.fullmatch(w) and not _SPLIT_NOUN.fullmatch(w)
        for w in text.split()))
