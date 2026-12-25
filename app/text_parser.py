"""純文字解析（SPEC §7.4、§12）：規則式、不呼叫 LLM。

輸入文字中「其他人的 mention」已被換成 ⟦k⟧（k＝mention 序號，見 worker.replace_mentions）。
解析順序：付款人 → 分攤子句 → 剩餘 mention → 日期／帳號／時間 → 金額 → 描述。
這裡只做語法；成員是否存在、名單是否確認由 entries/ 判斷。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from . import currency as cur

PLACEHOLDER = re.compile(r"⟦(\d+)⟧")
_CONNECTORS = ("跟", "和", "與", "及")
_SEPARATORS = " ,、;；"
_CN_DIGITS = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

ALL_WORDS = {"全部分", "全員分", "大家分", "全部平分", "大家平分", "全員平分", "全部人分",
             "所有人分", "大家一起分", "全部均分", "大家均分"}
DEFAULT_SPLIT_WORDS = {"分", "平分", "均分", "都分", "都平分"}
_PAYER = re.compile(r"(.+?)先?付(?:錢|款|的)?了?")
_PAY_VERB = re.compile(r"先?付(?:錢|款|的)?了?")     # 「阿明 付款」：人跟動詞中間有空格
# 「M 幫忙付的」「阿明幫大家付了」「阿明 代付」：人跟「付」中間的幫忙字不是名字的一部分
_HELPER = r"先?(?:幫(?:忙|我們|我|大家)?|代)先?"
_HELPER_ONLY = re.compile(_HELPER)
_HELPER_TAIL = re.compile(rf"(.+?){_HELPER}")
_PAYER_FILLER = ("是", "由")                      # 「是 阿明 付款」「由 ⟦0⟧ 付」：只在緊接付款人時吃掉
_TRAIL_PUNCT = ",.;!?。、:"                      # 「付款,」：NFKC 後的全形標點也在這裡
# 「已 付款」「還沒 付錢」：長動詞前是副詞／虛詞就不是付款人（不然會報找不到成員「已」）
_NOT_PAYER = {"已", "已經", "剛", "剛剛", "剛才", "都", "也", "有", "沒", "沒有", "還沒", "還",
              "先", "再", "要", "會", "就", "才", "誰", *_PAYER_FILLER}
_COUNT = re.compile(r"(\d+|十[一二]?|[一二兩三四五六七八九])個?人(?:平|均)?分")   # 十一、十二：群組最多 12 人
_SPLIT_SUFFIX = re.compile(r"(?:都|一起)?(?:平|均)?分$")
_EXCLUDE_TAIL = re.compile(r"(?:以外|之外)?(?:都|全部|大家)?(?:平|均)?分?$")

# 先移除的非金額數字：帳號、日期、時間
_SEQ_REF = re.compile(r"#\d+")
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_MD_DATE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])")
_CN_DATE = re.compile(r"(\d{1,2})月(\d{1,2})[日號]?")
_REL_DATE = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "前天": 2}
_TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)|(?<![\d.])\d{1,2}\s*[點点](?:半|\s*\d{1,2}\s*分)?")
# 數字後接數量／時間單位就不是金額（「2碗」「3 個人」「10分鐘」）
_UNITS = r"點|点|分鐘|分钟|小時|小时|天|晚(?![餐飯饭])|夜(?![市])|個|个|位|人|碗|杯|張|张|次|歲|岁|號|号|樓|楼|公里|km|公斤|kg|瓶|份|件|盒|包|間|间|台|輛|站|週|周|月|年|號房"

# 幣別寫法（多幣別 §5.5）：一律讀幣別表（currency.py）的別名，含「已知不支援」的寫法（ZAR、SEK…，走 OTHER 流程）。
# 單獨的「$」「¥」「元」「塊」不是別名（有歧義），另外判斷。
_CUR = cur.ALIAS_RX
_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
AMOUNT_RE = re.compile(
    rf"(?<![A-Za-z0-9.,/#\-])(?:(?P<pre>{_CUR}|\$|¥)\s*)?(?P<num>{_NUM})"
    rf"(?:\s*(?P<suf>{_CUR}|元|塊))?(?![A-Za-z0-9/:\-]|[.,]\d)(?!\s*(?:{_UNITS}))",
    re.IGNORECASE,
)
# 原文數字候選（寬鬆，LLM 路徑的事實檢查用）：黏在英文字或標點旁的數字也算（「M120R100」「,2000」「3000:」），
# 多出幾個候選只是驗證稍鬆；日期、時間、#帳號已先移除，後接數量／時間單位的照舊不算。
# 規則備援解析（AMOUNT_RE）維持嚴格：千分位錯誤、幣別判斷都只看嚴格版本。
LOOSE_NUM_RE = re.compile(
    rf"(?<![\d.])(?<!\d,)(?P<num>{_NUM})(?![\d]|[.,]\d)(?:\s*(?:{_CUR}|元|塊))?(?!\s*(?:{_UNITS}))", re.I)
# 被當成數量（後接數量／時間單位）排除的數字：「KTV 4800 包廂費」的 4800（包＝量詞）。不改單位表，
# 只拿來在模型說它是金額時改問「金額是 4800 嗎？」（按鈕確認；intent._amount）。
QTY_NUM_RE = re.compile(
    rf"(?<![\d.])(?<!\d,)(?P<num>{_NUM})(?![\d]|[.,]\d)(?:\s*(?:{_CUR}|元|塊))?(?=\s*(?:{_UNITS}))", re.I)


def quantity_numbers(pool: str) -> list[str]:
    """amount_pool 裡因為後接數量／時間單位而不算金額候選的數字（去千分位）。"""
    return [m["num"].replace(",", "") for m in QTY_NUM_RE.finditer(pool)]
# 幣別寫法的證據強弱（§5.5；審查 C 第 2 次）：
# - 強（R）：貼著金額，中間只有空白，數字前或後都行（「美元 100」「100美元」「JPY1200」「18 鎂」「RM50」）。
#   英文寫法跟數字隔了空白、又是全小寫（「買 mop 200」「php 500」）像英文單字 → 只算弱。
# - 弱：沒貼著金額的中文寫法（「小美元旦」「加元氣飲」），或自成一個詞的英文寫法（「PHP 書 500」）；
#   夾在英文字裡的（「Remus」裡的 RM）不算。弱證據不決定幣別、不觸發混幣，由 foreign.pick_currency 決定要不要問。
_LATIN_CUR = cur._alias_rx(a for a in cur.ALL_ALIASES if cur.is_latin(a))
_DIGIT = r"[\d一二兩三四五六七八九十百千萬]"
_STRONG_CUR = re.compile(
    rf"(?<![A-Za-z])(?P<pre>{_CUR})(?P<pre_gap>\s*)(?=[$¥]?\s*{_DIGIT})"
    rf"|(?:(?<={_DIGIT})|(?<=\d[kK]))(?P<suf>{_CUR})(?![A-Za-z])"
    rf"|(?:(?<={_DIGIT}\s)|(?<=\d[kK]\s))(?P<suf_gap>{_CUR})(?![A-Za-z])", re.I)
_WEAK_CUR = re.compile(
    rf"(?<![^\s,;:!?(（、])(?:{_LATIN_CUR})(?![^\s,.;:!?)）、])"
    rf"|{cur._alias_rx(a for a in cur.ALL_ALIASES if not cur.is_latin(a))}", re.I)


def _lower_word(m: re.Match) -> bool:
    """跟數字隔了空白的全小寫英文寫法（「mop 200」）→ 當弱證據。"""
    word = m["pre"] if m["pre"] is not None else m["suf_gap"]
    gap = m["pre_gap"] if m["pre"] is not None else (" " if m["suf_gap"] is not None else "")
    return bool(word and gap and cur.is_latin(word) and word == word.lower())


_BAD_GROUPING = re.compile(r"\d,\d")
_CN_NUM_HINT = re.compile(r"[一二兩三四五六七八九十][十百千萬]")
_CN_AMOUNT = re.compile(r"[一二兩三四五六七八九十百千萬]+\s*(?:元|塊|令吉|馬幣|台幣)|[一二兩三四五六七八九十][百千萬]")


def currency_of(word: str | None) -> str | None:
    """寫法 → 支援的幣別代碼（別名表）；不認得或不支援 → None。"""
    return cur.from_alias(word)


@dataclass(frozen=True)
class Marks:
    """原文的幣別記號（§5.5）：supported＝別名表認得的支援幣別（R）；unsupported＝已知不支援的（ZAR…）；
    bare＝沒被別名吃掉的單獨「$」「¥」。"""
    supported: tuple[str, ...]
    unsupported: tuple[str, ...]
    bare: tuple[str, ...]
    weak: tuple[str, ...] = ()         # 弱證據（沒貼著金額）的支援幣別；已知不支援的弱寫法不算


def currency_marks(text: str) -> Marks:
    sup: list[str] = []
    uns: list[str] = []
    weak: list[str] = []

    def strong(m: re.Match) -> str:
        if _lower_word(m):
            return m[0]                                  # 留給弱證據那一輪
        word = m["pre"] or m["suf"] or m["suf_gap"]
        if c := cur.from_alias(word):
            sup.append(c)
        elif u := cur.unsupported_alias(word):
            uns.append(u)
        return " "

    def weak_word(m: re.Match) -> str:
        if c := cur.from_alias(m[0]):
            weak.append(c)
        return " "
    rest = _STRONG_CUR.sub(strong, unicodedata.normalize("NFKC", text or ""))
    rest = _WEAK_CUR.sub(weak_word, rest)
    return Marks(tuple(dict.fromkeys(sup)), tuple(dict.fromkeys(uns)), tuple(s for s in ("$", "¥") if s in rest),
                 tuple(c for c in dict.fromkeys(weak) if c not in sup))


def currencies_in(text: str) -> set[str]:
    """文字中明寫的支援幣別（別名表）。"""
    return set(currency_marks(text).supported)


def foreign_currency(text: str) -> str | None:
    """文字裡明寫的「已知不支援」幣別（ISO 代碼，例 ZAR）；沒有 → None。"""
    marks = currency_marks(text).unsupported
    return marks[0] if marks else None


def mixed_currency(marks: Marks) -> str | None:
    """一句話裡有兩種以上幣別（§5.5 第 2 點）→ 錯誤訊息；沒有 → None。
    單獨「$」跟用 $ 的幣別（USD、TWD…）、單獨「¥」跟 JPY／CNY 算同一個。"""
    codes = [*marks.supported, *marks.unsupported]
    if len(codes) >= 2:
        return f"一句話裡有 {'、'.join(codes)} {'兩' if len(codes) == 2 else f'{len(codes)} '}種幣別，請分開記"
    extra = []
    for sym in marks.bare:
        c = cur.get(codes[0]) if codes else None
        if codes and not ((sym == "$" and c is not None and c.dollar)
                          or (sym == "¥" and codes[0] in ("JPY", "CNY"))):
            extra.append(sym)
    if codes and extra:
        return f"一句話裡有 {codes[0]} 跟單獨的「{extra[0]}」，可能是兩種幣別，請分開記"
    if not codes and len(marks.bare) >= 2:
        return "一句話裡有單獨的「$」跟「¥」，可能是兩種幣別，請分開記"
    return None


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def norm_name(name: str) -> str:
    """暱稱比較用：NFKC、去首尾空白、casefold（SPEC §7.1）。"""
    return unicodedata.normalize("NFKC", name).strip().casefold()


@dataclass(frozen=True)
class Who:
    kind: str   # me / name / mention
    value: str  # name：原文；mention：序號字串


@dataclass
class Split:
    kind: str   # default / all / count / list / exclude
    count: int = 0
    people: list[Who] = field(default_factory=list)
    loose: bool = False   # 只是零散的 @mention（不是「…分」「除了…」等明確子句）


@dataclass
class Parsed:
    amount: str | None = None          # 已去千分位的 Decimal 字串
    currency: str | None = None
    candidates: list[str] = field(default_factory=list)
    payer: Who | None = None
    split: Split | None = None
    description: str | None = None
    occurred_on: date | None = None
    error: str | None = None
    chinese_amount: bool = False
    currency_marked: bool = False      # 文字裡明寫了幣別（RM、台幣、NT$、$…）
    foreign: str | None = None         # 明寫了「已知不支援」的幣別（ZAR、SEK…）→ 不記帳，走 OTHER 流程（§5.5）
    currencies: list[str] = field(default_factory=list)   # 別名表認得的支援幣別（R；兩種以上 → error）
    bare: list[str] = field(default_factory=list)          # 單獨的「$」「¥」（沒被別名吃掉的）
    weak: list[str] = field(default_factory=list)          # 沒貼著金額的幣別寫法（弱證據；§5.5）
    mixed: str | None = None           # 一句話裡有兩種以上幣別 → 錯誤訊息（就算 error 已是別的，也一定擋）
    fact_error: str | None = None      # error 裡屬於事實的（日期、金額格式）；error 只留第一個，這個不被付款人／分法的錯蓋掉
    numbers: list[str] = field(default_factory=list)   # 原文數字候選（寬鬆版，LLM 路徑事實檢查用；去千分位）
    amount_pool: str = ""              # 找金額的那段文字（已去掉日期、時間、#帳號、付款人／分攤子句）
    amount_hint: bool = False          # 有像金額的東西（數字、中文數字、k、算式）→ 不走「找之前的圖片」
    # 「晚餐 400 奶奶 分」：緊貼「分」的那個詞可能是名單上沒有的人（RD-02）。只是附加資訊：split、description 照舊
    # 當說明、全部分；規則備援的文字記帳看到才先問。maybe_at＝那個詞是 normalize(text) 用空白切開後的第幾個
    maybe_name: str | None = None
    maybe_at: int | None = None
    # 規則挑剩的字（RD-09）：規則備援看這裡還有沒有在講誰分、誰付（entries/unsure.py）；其他路徑不看
    unread: str = ""                   # 沒截短的 description
    starts_with_connector: bool = False   # 「跟阿明分」：分攤子句開頭是跟／和、前面沒有人（people 只有阿明，可能漏了「我」）

    @property
    def needs_llm(self) -> bool:
        """規則無法確定金額（多個候選或中文數字）→ 交給 Extractor。"""
        return self.error is None and self.amount is None and (
            len(self.candidates) > 1 or self.chinese_amount)

    @property
    def has_split_semantics(self) -> bool:
        """明確的分攤子句（全部分、N人分、我跟X分、X Y 分、@X 分、除了X）；零散 mention 不算。"""
        return self.split is not None and not self.split.loose

    @property
    def has_entry_signal(self) -> bool:
        """純文字要入帳，必須有分攤子句、付款人或明寫的幣別，避免閒聊數字被記帳。"""
        return self.split is not None or self.payer is not None or self.currency_marked


def _people(text: str, names: list[str]) -> list[Who]:
    """把「我跟阿明」「⟦0⟧、小王」拆成人。對不上已知名字的片段當作 name（之後會回報找不到）。"""
    out: list[Who] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in _SEPARATORS or ch in _CONNECTORS:
            i += 1
            continue
        m = PLACEHOLDER.match(text, i)
        if m:
            out.append(Who("mention", m.group(1)))
            i = m.end()
            continue
        hit = next((n for n in names if text[i:i + len(n)].casefold() == n and _whole(text, i, len(n))), None)
        if hit:
            out.append(Who("name", text[i:i + len(hit)]))
            i += len(hit)
            continue
        if ch == "我":
            out.append(Who("me", ""))
            i += 1
            continue
        j = i
        while j < len(text) and text[j] not in _SEPARATORS and text[j] not in _CONNECTORS \
                and not PLACEHOLDER.match(text, j):
            j += 1
        out.append(Who("name", text[i:j]))
        i = j
    return out


def _latin(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _whole(text: str, i: int, n: int) -> bool:
    """英數名字／別名要整個詞才算（「R」不會吃到「RM」「Grab」「R2」裡的 R）；中文照舊。"""
    if i > 0 and _latin(text[i - 1]) and _latin(text[i]):
        return False
    end = i + n
    return not (end < len(text) and _latin(text[end - 1]) and _latin(text[end]))


def _known(people: list[Who], names: list[str]) -> bool:
    return bool(people) and all(p.kind != "name" or norm_name(p.value) in names for p in people)


def _is_clause(prefix: str, people: list[Who], names: list[str]) -> bool:
    """「X分」的 X 全是已知成員／我／mention；或用「跟／和」連接的短名字（才回報找不到成員）。"""
    if _known(people, names):
        return True
    if not any(c in prefix for c in _CONNECTORS):
        return False
    unknown = [w.value for w in people if w.kind == "name" and norm_name(w.value) not in names]
    return all(len(u) <= 4 for u in unknown)


def _short_names(people: list[Who], names: list[str]) -> bool:
    """對不上的片段都是不含數字、不像金額的短名字（≤4 字）→ 當成人名（之後報「名單上沒有」，不默默當說明）。
    像金額的詞（「兩百」「一千二」「五十塊」）不算名字：留在金額那段，amount_hint 照舊成立（交給模型、不回找圖片）。"""
    unknown = [w.value for w in people if w.kind == "name" and norm_name(w.value) not in names]
    return bool(people) and all(len(u) <= 4 and not re.search(r"\d", u) and not _amount_like(u) for u in unknown)


def _amount_like(word: str) -> bool:
    """跟 amount_hint 同一套判斷：中文數字金額寫法，或換算得出金額（amount_value：中文數字、k、算式）。"""
    return bool(_CN_AMOUNT.search(word) or _CN_NUM_HINT.search(word) or amount_value(word) is not None)


# 「…分」前面這些詞不是人名（RD-02 不問「是一起分的人嗎？」）。寧可漏列（多問一次），不要列進可能是名字的詞。
NOT_NAMES = {
    # 時間（組合寫法在 _NOT_NAME_RX）
    "現在", "剛剛", "剛才", "上次", "這次", "週末", "周末", "平日", "假日",
    # 代稱與整群
    "你", "妳", "您", "他", "她", "它", "誰", "人", "自己", "本人", "別人", "各位", "眾人", "全家", "全家人", "一家", "一家人", "們",
    # 方式
    "aa", "aa制", "對半", "一半", "各半", "分別", "五五", "均攤", "平攤", "分攤", "平均", "公平", "一樣",
    # 金額寫法（幣別代碼與別名查 currency 的表）
    "元", "塊", "塊錢", "圓", "錢", "金額", "總共", "一共", "總計", "合計", "總額", "大約", "大概", "左右",
    *(w.casefold() for w in _NOT_PAYER),
}
_NOT_NAME_RX = re.compile(
    r"(?:(?:大前|今|昨|前|明|後|當|那)[天日晚早夜])?的?(?:早上|上午|中午|下午|傍晚|晚上|半夜|凌晨|深夜|清晨)?"   # 昨晚、昨天中午
    r"|[上這下]?個?(?:週|周|禮拜|星期)[一二三四五六日天末]"                                        # 週五、上禮拜六
    r"|[一二三四五六七八九十]+(?:月份?|[日號]|[點点]半?)"                                          # 十月、三號、八點半
    r"|(?:我們|你們|妳們|您們|他們|她們|咱們|大家|大夥|大伙|全部|全員|全體|全團|所有|其他|其餘|剩下|每個?人|每位"
    r"|各自|各付|一起|平均|一人).*"                                                              # 他們兩個、大家都
    r"|(?:另外?)?[一二兩三四五六七八九十幾]+(?:個人?|[位人])"                                                 # 四個人、兩位
    rf"|{_UNITS}")                                                                            # 「7 點」「3 份」拆開的單位


def _not_name(word: str) -> bool:
    w = word.casefold()
    return (w in NOT_NAMES or bool(_NOT_NAME_RX.fullmatch(w)) or bool(_PAY_VERB.fullmatch(w))
            or bool(cur.from_alias(w) or cur.unsupported_alias(w)) or not any(c.isalpha() for c in w))


def _maybe_name(word: str, names: list[str]) -> str | None:
    """「…分」前面那個詞剛好是一個名單上沒有的短名字（「奶奶」「跟奶奶」）→ 那個名字；不像人名 → None。"""
    people = _people(word, names)
    if len(people) != 1 or people[0].kind != "name" or _known(people, names) or not _short_names(people, names):
        return None
    return None if _not_name(word) or _not_name(people[0].value) else people[0].value


def _names_before(tokens: list[str], used: list[bool], i: int, names: list[str]) -> list[tuple[int, list[Who]]]:
    """「X Y Z 分」：分攤子句前面連續的名字詞（由近到遠）。ISS-0002：一串名字裡夾了名單上沒有的短名字
    （「Remus 阿明 路人 分」）→ 從最遠的一個已知名字到子句之間都算人（對不上的之後報「名單上沒有」），
    不再整串當成說明、記成全部分；最遠的已知名字之前的詞（「午餐」）照舊是說明。"""
    run: list[tuple[int, list[Who], bool]] = []
    j = i - 1
    while j >= 0 and not used[j] and not re.search(r"\d", PLACEHOLDER.sub("", tokens[j])):
        more = _people(tokens[j], names)
        # 「我跟奶奶 分」：用跟／和連著已知的人 → 整個詞都是人（同黏在一起的「我跟奶奶分」；RD-03）
        # （「我跟大家 分」「我跟你們 分」「我們跟阿明 分」照舊是全部分）
        known = _known(more, names) or (any(_known([w], names) for w in more) and _short_names(more, names)
                                        and _is_clause(tokens[j], more, names)
                                        and not any(_not_name(w.value) for w in more if not _known([w], names)))
        if not known and not _short_names(more, names):
            break
        run.append((j, more, known))
        j -= 1
    last = max((k for k, (_, _, known) in enumerate(run) if known), default=-1)
    return [(j, more) for j, more, _ in run[:last + 1]]


def _count(word: str) -> int:
    if word.isdigit():
        return int(word)
    return 10 + _CN_DIGITS[word[1]] if len(word) == 2 else _CN_DIGITS[word]   # 「十一」「十二」


def _fact(p: Parsed, msg: str) -> None:
    """事實錯誤（日期、金額格式）：同時記進 error（第一個為準）與 fact_error（選圖時只擋這種；IS-04）。"""
    p.error = p.error or msg
    p.fact_error = p.fact_error or msg


def _take_dates(rest: str, today: date, p: Parsed) -> str:
    found: list[date] = []

    def add(y: int, m: int, d: int) -> str:
        try:
            found.append(date(y, m, d))
        except ValueError:
            _fact(p, "日期不正確")
        return " "

    rest = _ISO_DATE.sub(lambda m: add(int(m[1]), int(m[2]), int(m[3])), rest)
    rest = _CN_DATE.sub(lambda m: add(today.year, int(m[1]), int(m[2])), rest)
    rest = _MD_DATE.sub(lambda m: add(today.year, int(m[1]), int(m[2])), rest)
    for word, back in _REL_DATE.items():
        if word in rest:
            found.append(today - timedelta(days=back))
            rest = rest.replace(word, " ")
    if len(set(found)) > 1:
        _fact(p, "日期出現不只一個，請只寫一個")
    elif found:
        p.occurred_on = found[0]
    return rest


def _take_amount(rest: str, p: Parsed) -> str:
    """金額（幣別已在 parse_entry 由別名表決定）；描述不留幣別字。"""
    matches = list(AMOUNT_RE.finditer(rest))
    p.candidates = [m["num"].replace(",", "") for m in matches]
    leftover_bad = _BAD_GROUPING.search(AMOUNT_RE.sub(" ", rest))
    if leftover_bad:
        _fact(p, "金額格式不清楚（千分位請寫 1,200）")
        return rest
    # 描述不留：金額、貼著金額的幣別字（強證據）；弱證據的字（「小美元旦」「買 mop 200」的 mop）照樣留
    spans = [x.span() for x in _STRONG_CUR.finditer(rest) if not _lower_word(x)]
    if len(matches) == 1:
        m = matches[0]
        p.amount = p.candidates[0]
        start = m.start("num") if _lower_affix(m["pre"]) else m.start()
        end = m.end("num") if _lower_affix(m["suf"]) else m.end()
        spans.append((start, end))
    elif not matches and _CN_AMOUNT.search(rest):
        p.chinese_amount = True
    chars = list(rest)
    for a, b in spans:
        chars[a:b] = " " * (b - a)
    return "".join(chars)


def _lower_affix(word: str | None) -> bool:
    return bool(word and cur.is_latin(word) and word == word.lower() and word not in ("元", "塊"))


def parse_entry(text: str, names: list[str], today: date) -> Parsed:
    """names：已登記成員的正規化暱稱／別名。"""
    p = Parsed()
    names = sorted({n for n in names if n}, key=len, reverse=True)
    tokens = normalize(text).split(" ") if text.strip() else []
    words = list(tokens)               # 原本的詞（tokens 之後會挖掉 mention）
    used = [False] * len(tokens)
    splits: list[Split] = []
    maybe: tuple[str, int] | None = None

    # 1. 付款人
    for i, tok in enumerate(tokens):
        if used[i]:
            continue
        core = tok.rstrip(_TRAIL_PUNCT)
        prev = tokens[i - 1] if i > 0 and not used[i - 1] else None
        if prev is not None and (core == "付" or (
                _PAY_VERB.fullmatch(core) and prev not in _NOT_PAYER
                and not re.search(r"\d", PLACEHOLDER.sub("", prev)))):
            who_text, idxs = prev, [i - 1, i]
        elif (m := _PAYER.fullmatch(core)) and _HELPER_ONLY.fullmatch(m[1]):
            # 「M 幫忙付的」：付款人是前一個詞；前面沒有可用的人 → 不是付款人片語
            if prev is None or prev in _NOT_PAYER or re.search(r"\d", PLACEHOLDER.sub("", prev)):
                continue
            who_text, idxs = prev, [i - 1, i]
        elif (m := _PAYER.fullmatch(core)) and m[1] not in _NOT_PAYER \
                and not re.search(r"\d", PLACEHOLDER.sub("", m[1])):
            who_text, idxs = m[1], [i]
            if (h := _HELPER_TAIL.fullmatch(who_text)) and not _known(_people(who_text, names), names):
                who_text = h[1]                        # 「阿明幫忙付」→ 阿明
            head, tail = who_text[:1], who_text[1:]   # 「是阿明付」「由我付」
            if head in _PAYER_FILLER and tail and not _known(_people(who_text, names), names) \
                    and _known(_people(tail, names), names):
                who_text = tail
        else:
            continue
        j = idxs[0] - 1
        if j >= 0 and not used[j] and tokens[j] in _PAYER_FILLER:
            idxs.append(j)
        people = _people(who_text, names)
        if len(people) != 1:
            p.error = p.error or "付款人只能指定一位"
        elif p.payer is not None:
            p.error = p.error or "付款人指定了不只一次"
        else:
            p.payer = people[0]
        for k in idxs:
            used[k] = True

    # 2. 分攤子句
    for i, tok in enumerate(tokens):
        if used[i]:
            continue
        if tok in ALL_WORDS:
            used[i] = True
            splits.append(Split("all"))
        elif m := _COUNT.fullmatch(tok):
            used[i] = True
            splits.append(Split("count", count=_count(m[1])))
        elif tok.startswith("除了"):
            head = _EXCLUDE_TAIL.sub("", tok[2:])
            people = _people(head, names) if head else []
            if head and not _known(people, names) and not _short_names(people, names):
                continue                      # 「除了他以外都醉了」之類閒聊：不是子句（「除了奶奶」：短名字照樣是子句）
            take = [i]
            j = i + 1
            while j < len(tokens) and not used[j]:
                nxt = tokens[j]
                if nxt in DEFAULT_SPLIT_WORDS or nxt in ("以外", "之外"):
                    take.append(j)
                elif not re.search(r"\d", nxt) and _known(more := _people(_EXCLUDE_TAIL.sub("", nxt), names), names):
                    people += more
                    take.append(j)
                else:
                    break
                j += 1
            if not people:
                continue
            for k in take:
                used[k] = True
            splits.append(Split("exclude", people=people))
        elif tok.endswith("分") and not re.search(r"\d", tok):
            prefix = _SPLIT_SUFFIX.sub("", tok)
            people = _people(prefix, names) if prefix else []
            if prefix and not _is_clause(prefix, people, names):
                continue                      # 「我們分一分」：不是分攤子句
            used[i] = True
            first = i
            for j, more in _names_before(tokens, used, i, names):
                people = more + people
                used[j] = True
                first = j
            if people and (tokens[first].startswith(_CONNECTORS)
                           or (first > 0 and not used[first - 1] and tokens[first - 1] in _CONNECTORS)):
                p.starts_with_connector = True
            splits.append(Split("list", people=people) if people else Split("default"))
            if not people and tok in DEFAULT_SPLIT_WORDS and i > 0 and not used[i - 1] \
                    and (name := _maybe_name(tokens[i - 1], names)):
                maybe = (name, i - 1)

    # 3. 未被付款人／分攤子句用掉的 mention → 分攤者
    loose: list[Who] = []
    for i, tok in enumerate(tokens):
        if not used[i] and PLACEHOLDER.search(tok):
            loose += [Who("mention", k) for k in PLACEHOLDER.findall(tok)]
            tokens[i] = PLACEHOLDER.sub(" ", tok)
    if loose:
        splits.append(Split("list", people=loose, loose=True))
    if len(splits) > 1:
        p.error = p.error or "分攤方式寫了不只一種，請只寫一種"
    elif splits:
        p.split = splits[0]

    # 4. 日期、帳號、時間不是金額
    rest = " ".join(t for i, t in enumerate(tokens) if not used[i])
    rest = _SEQ_REF.sub(" ", rest)
    rest = _TIME.sub(" ", rest)
    rest = _take_dates(rest, today, p)

    # 5. 金額
    rest = rest.replace("金額", " ")
    marks = currency_marks(rest)                  # 幣別（§5.5）：別名表認得的、已知不支援的、單獨 $／¥
    p.currencies, p.bare, p.weak = list(marks.supported), list(marks.bare), list(marks.weak)
    p.foreign = marks.unsupported[0] if marks.unsupported else None
    p.currency_marked = bool(marks.supported or marks.unsupported or marks.bare)
    if mixed := mixed_currency(marks):
        p.mixed = mixed
        p.error = p.error or mixed
    elif len(marks.supported) == 1 and not p.foreign:
        p.currency = marks.supported[0]
    p.amount_pool = rest
    p.numbers = [m["num"].replace(",", "") for m in LOOSE_NUM_RE.finditer(rest)]
    p.amount_hint = bool(p.numbers or _CN_AMOUNT.search(rest) or _CN_NUM_HINT.search(rest))
    rest = _take_amount(rest, p)

    # 6. 描述
    p.unread = " ".join(rest.split()).strip(" :：,-")
    p.description = p.unread[:40] or None
    if maybe and p.split is not None:
        # 拿掉這個詞還有別的說明才算（「400 奶奶 分」的奶奶只能是說明）；兩個詞一起拿掉，不會再判斷到前一個詞
        others = " ".join(w for k, w in enumerate(words) if k not in (maybe[1], maybe[1] + 1))
        if parse_entry(others, names, today).description:
            p.maybe_name, p.maybe_at = maybe
    return p


# ---- 原文金額寫法換算（§7.5）：模型把「1千2」「兩百五」「1.2k」「90*3」換成數字時，程式自己算一次核對 ----

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
             "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "萬": 10000, "万": 10000}
_MONEY_AFFIX = re.compile(rf"^(?:{_CUR}|\$|¥)|(?:{_CUR}|元|塊錢?|圓)$", re.I)
_ARABIC = re.compile(rf"(?:{_NUM})")
_TERM = re.compile(r"[*x×+\-]", re.I)
SPECIAL_AMOUNT = re.compile(r"[零〇一二兩两三四五六七八九十百千萬万kK*x×X+\-]")


def _cn_number(t: str) -> Decimal | None:
    """中文數字（可混阿拉伯數字）：「兩百五」250、「一萬二」12000、「1千2」1200、「1.5萬」15000、「一千零五」1005。"""
    tokens: list[tuple[str, Decimal]] = []
    i = 0
    while i < len(t):
        if m := _ARABIC.match(t, i):
            tokens.append(("d", Decimal(m[0].replace(",", ""))))
            i = m.end()
        elif t[i] in _CN_DIGIT:
            tokens.append(("z" if _CN_DIGIT[t[i]] == 0 else "d", Decimal(_CN_DIGIT[t[i]])))
            i += 1
        elif t[i] in _CN_UNIT:
            tokens.append(("u", Decimal(_CN_UNIT[t[i]])))
            i += 1
        else:
            return None
    total = section = Decimal(0)
    num: Decimal | None = None
    last_unit: Decimal | None = None
    zero = False
    prev = None
    for kind, v in tokens:
        if kind == "z":
            zero = True
        elif kind == "d":
            if prev == "d":
                return None                       # 「一二」「12三」：不是一個數
            num = v
        else:
            if v == 10000:
                section += num or 0
                if section == 0:
                    return None
                total += section * v
                section = Decimal(0)
            else:
                if num is None and v != 10:
                    return None                   # 「百五」：缺前面的數字
                section += (Decimal(1) if num is None else num) * v
            last_unit, num, zero = v, None, False
        prev = kind
    if num is not None:
        if last_unit is not None and not zero and prev == "d" and num < 10 and num == num.to_integral():
            num = num * last_unit / 10            # 省略的單位：「兩百五」＝250、「一萬二」＝12000
        elif last_unit is not None and num >= last_unit:
            return None
        section += num
    value = total + section
    return value if value > 0 else None


def _one_number(t: str) -> Decimal | None:
    if not t:
        return None
    mult = Decimal(1)
    if t[-1] in "kK":
        t, mult = t[:-1], Decimal(1000)
        if not _ARABIC.fullmatch(t):
            return None
    if _ARABIC.fullmatch(t):
        return Decimal(t.replace(",", "")) * mult
    return _cn_number(t)


def amount_value(text: str | None) -> Decimal | None:
    """原文的金額寫法 → 數字；換不出來 → None。支援阿拉伯數字（含千分位）、中文數字、k 後綴、
    只有數字和 * x × + - 的簡單算式（算式裡的數只收阿拉伯數字／k）。"""
    t = "".join(unicodedata.normalize("NFKC", text or "").split())
    t = _MONEY_AFFIX.sub("", t)
    t = _MONEY_AFFIX.sub("", t)
    if not t:
        return None
    if not _TERM.search(t):
        value = _one_number(t)
        return value if value is not None and value > 0 else None
    parts = re.split(r"([+\-])", t)
    if parts[0] == "" or len(parts) % 2 == 0:
        return None
    total = Decimal(0)
    sign = Decimal(1)
    for k, part in enumerate(parts):
        if k % 2:
            sign = Decimal(1) if part == "+" else Decimal(-1)
            continue
        factors = re.split(r"[*x×X]", part)
        value = Decimal(1)
        for f in factors:
            if not f or not re.fullmatch(rf"(?:{_NUM})[kK]?", f):
                return None
            value *= _one_number(f)
        total += sign * value
    return total if total > 0 else None


def find_written(pool: str, text: str | None) -> re.Match | None:
    """text（模型抄的原文寫法）在 pool 裡的位置；比對前兩邊都 NFKC，字中間可以有空白。"""
    t = "".join(unicodedata.normalize("NFKC", text or "").split())
    if not t:
        return None
    return re.search(r"\s*".join(map(re.escape, t)), pool, re.I)


def written_value(pool: str, text: str | None) -> Decimal | None:
    """模型給的 amount_text：在原文裡、而且是中文數字／k／算式這類要換算的寫法 → 換算值；否則 None
    （純阿拉伯數字照一般「原文數字候選」比對，日期、時間已排除的規則才不會被繞過）。"""
    t = "".join(unicodedata.normalize("NFKC", text or "").split())
    if not t or not SPECIAL_AMOUNT.search(_MONEY_AFFIX.sub("", t)) or find_written(pool, t) is None:
        return None
    return amount_value(t)


# ---- 各付多少（MP-03）：「我付2000 阿明付1000」----

@dataclass(frozen=True)
class Payment:
    who: Who
    amount: Decimal
    text: str | None = None            # 要換算的寫法（「兩千」「2k」）；純數字＝None


@dataclass
class Payments:
    found: list[Payment]               # 看得懂的「人＋付＋數字」
    rest: str                          # 去掉上面那些之後剩下的句子
    clear: bool                        # 每個「付＋數字」都看得懂是誰付的
    whole: bool                        # 有「某人付／刷卡／先墊」後面沒接數字：可能整筆都是他先付的


_PAID = re.compile(r"(?:另外|[也再則又先])*(?:用?(?:現金|刷卡))?先?付(?:現金?|錢|款|的)?了?\s*")
_NOT_PAID = re.compile(r"\s*(?:元|塊錢?)?\s*(?:給|[%％])")            # 「付1000給我」是還錢、「付70%」不是金額
_ADVANCED = re.compile(r"(?:先?(?:刷卡|買單|結帳|代墊|墊)|先(?:刷|出))(?:錢|的)?了?\s*")      # 「阿明刷卡」「我先墊」
_CARD_OF = re.compile(r"刷([^\s\d]{1,12}?)的卡")                     # 「刷我的卡」
_THEN = re.compile(r"(?:然後|後來|接著|剩下|其餘|另外|還有|而)的?\s*$")   # 人前面可以多這種承接的字
_PAID_MONEY = rf"(?:{_CUR}|\$|¥)?\s*"
_PAID_CN = re.compile(rf"{_PAID_MONEY}(?P<num>[\d,.零〇一二兩两三四五六七八九十百千萬万]*[十百千萬万kK][\d零〇一二兩两三四五六七八九十百千萬万]*)"
                      rf"(?![A-Za-z])(?:\s*(?:{_CUR}|元|塊錢?))?", re.I)
_BEFORE_PAYER = re.compile(rf"(?:^|[\s,;:。!?()（）、]|\d|\d\s*(?:元|塊錢?|{_CUR}))$", re.I)   # 付款人前面可以緊貼的東西
_NOT_ALONE = tuple("不是沒還幫替給讓叫請要被除") + _CONNECTORS       # 「幫我付」「跟阿明付」：不是這個人自己付


def _person_at_end(text: str, names: list[str]) -> tuple[int, Who] | None:
    """text 結尾的人（@提到的人、暱稱、別名、我）→（開始位置, 人）；names：長的在前。"""
    if m := re.search(r"⟦(\d+)⟧$", text):
        return m.start(), Who("mention", m[1])
    for n in names:
        i = len(text) - len(n)
        if i >= 0 and text[i:].casefold() == n and _whole(text, i, len(n)):
            return i, Who("name", text[i:])
    return (len(text) - 1, Who("me", "")) if text.endswith("我") else None


def read_payments(text: str, names: list[str], item: str = "") -> Payments:
    """原文的「人（先）付（了）數字」（人緊貼在「付」前面；「出」「要付」是負擔，不算）。
    names：已登記成員的正規化暱稱／別名；item：品名（「晚餐我付2000」的「晚餐」可以緊貼在人前面）。
    看不準的（「幫我付」「我跟阿明付」「小阿明付」）不猜：留在 rest、clear＝False。"""
    text = normalize(text)
    names = sorted({n for n in names if n}, key=len, reverse=True)
    found: list[Payment] = []
    rest: list[str] = []
    clear, whole, end = True, False, 0
    for m in _PAID.finditer(text):
        if m.start() < end:
            continue
        cn = _PAID_CN.match(text, m.end())
        value = amount_value(cn["num"]) if cn else None
        num = cn if value is not None else AMOUNT_RE.match(text, m.end())
        said = text[:m.start()].rstrip()
        person = _person_at_end(said, names)
        alone = person is not None and person[0] >= end and _alone(text[end:person[0]], end > 0, names, normalize(item))
        if num is not None and _NOT_PAID.match(text, num.end()):
            clear = False
            continue
        if num is None:
            whole = whole or alone
            continue
        if not alone:
            clear = False
            continue
        rest += [_THEN.sub("", text[end:person[0]]), " "]
        found.append(Payment(person[1], value if value is not None else Decimal(num["num"].replace(",", "")),
                             cn["num"] if value is not None else None))
        end = num.end()
    return Payments(found, " ".join("".join([*rest, text[end:]]).split()), clear, whole or _advanced(text, names))


def _advanced(text: str, names: list[str]) -> bool:
    """有人先墊整筆、但不是用「付」寫的（「阿明刷卡」「刷我的卡」）；後面接「付」或數字（「我刷卡付2000」）不算。"""
    return any(_person_at_end(m[1], names) for m in _CARD_OF.finditer(text)) or any(
        _person_at_end(text[:m.start()].rstrip(), names) and not re.match(rf"付|{_PAID_MONEY}[\d一二兩三四五六七八九十百千萬]", text[m.end():])
        for m in _ADVANCED.finditer(text))


def _alone(before: str, after_payment: bool, names: list[str], item: str) -> bool:
    """before：這個人前面的字（從上一段付款之後算起）→ 是不是他自己一個人付。"""
    before = _THEN.sub("", before)
    core = before.strip(_SEPARATORS + "。")
    if after_payment and core in ("", *_CONNECTORS):
        return True                               # 「我付2000、阿明付1000」「我付2000跟阿明付1000」
    if core.endswith(_NOT_ALONE) or _person_at_end(core, names):
        return False
    if item and before.endswith(item):
        before = before[:-len(item)]
    return not before or bool(_BEFORE_PAYER.search(before))
