"""每個使用者打得出來的指令 → LLM 能產生的對應（防止「模型不知道有這個功能」，例：使用者說「填單」卻被教打字）。

router.run() 認得的每個固定字／開頭、liff 的表單字、說明／選單／設定字、學到的說法指令、對應打字指令的按鈕，
都要在這裡登記 LLM 的對應：
- "command:X"：X 是 extractor.schemas.COMMAND_NAMES 的指令名（LLM 回 intent=command）
- "intent:X"：X 是 extractor.schemas.INTENTS 的意圖（例：結算 台幣 → intent:settle）
刻意不給 LLM 的放 HIDDEN，並寫理由。

tests/test_llm_coverage.py 拿這張表對照 router（語法樹＋實際分派）與 schema：
router 新增指令卻沒在這裡登記 → 測試失敗。
"""

from __future__ import annotations

from .. import hosts, liff
from .help_menu import INTRO_WORDS, MENU_WORDS
from .members import ADD_MEMBER_WORDS
from .onboarding import JOIN_WORDS
from .router import HELP_WORDS, LEARNED_WORDS, SETUP_WORDS

# 打字範例（router.run() 一定認得）→ LLM 的對應
TYPED: dict[str, str] = {
    "學到的": "command:學到的",
    "忘記 3": "command:忘記",
    "說明": "command:說明",
    "選單": "command:選單",
    "記帳": "command:表單",                # 有設定 LIFF 時；沒設定時 LLM 的「表單」回一句客氣話
    liff.SPLIT_WORD: "command:分帳",
    "設定": "command:設定",
    "結算幣別 日圓": "command:設定",       # 改結算幣別：模型帶到設定卡（〔⚙️ 修改設定〕網頁；沒有網頁＝〔💱 結算幣別〕按鈕）
    "別名 R": "command:別名",
    "我是 阿明": "command:我是",
    "加成員 奶奶": "command:加成員",        # 有名字＝幫家人或朋友加入（只有「加成員」＝加人步驟卡，在 WORD_SETS）
    "成員": "command:成員",
    "成員 奶奶": "command:成員",            # 帶名字＝那個人的成員卡（名字不在名單上 → 交給 LLM）
    "成員改名 奶奶 阿嬤": "command:成員改名",  # 代加入的人改名字（負責人或管理員）
    "名單確認": "command:名單確認",
    "成員停用 阿明": "command:成員停用",
    "成員啟用 阿明": "command:成員啟用",
    "明細": "command:明細",
    "明細 今天": "command:明細",
    "確認 #1": "command:確認",
    "結算": "command:結算",
    "結算 明細": "intent:settle",          # detail=true
    "結算 台幣": "intent:settle",          # settle_currency=TWD
    "台幣結算": "intent:settle",           # settle_currency=TWD
    "結算 原幣": "intent:settle",          # settle_currency=original
    "原幣結算": "intent:settle",           # settle_currency=original
    "還款 我 給 阿明 700": "command:還款",
    "匯率": "intent:fx_quote",
    "匯率 8.5": "command:匯率",
    "匯率 平均": "command:匯率",
    "改 #1 金額 350": "command:改",
    "修改 #1 金額 350": "command:改",
    "刪 #1": "command:刪",
    "刪除 #1": "command:刪",
    "收款帳號": "command:收款帳號",
    "匯款帳號": "command:收款帳號",
    "匯款資訊": "command:收款帳號",
    "收款帳號 國泰世華 1234-5678": "command:收款帳號",   # 後面還有字也由規則回同一張卡（不進模型）
}

# 整組字（router 用 `text in X` 比對）→ LLM 的對應；組裡每個字都當打字範例檢查
WORD_SETS: list[tuple[frozenset[str] | set[str], str]] = [
    (HELP_WORDS, "command:說明"),
    (MENU_WORDS, "command:選單"),
    (SETUP_WORDS, "command:設定"),
    (liff.OPEN_WORDS, "command:表單"),
    (LEARNED_WORDS, "command:學到的"),
    (INTRO_WORDS, "command:介紹"),
    (liff.LEDGER_WORDS, "command:帳本"),
    (ADD_MEMBER_WORDS, "command:加人"),
    (JOIN_WORDS, "command:加入"),
    (set(hosts.ADMIN_WORDS), "command:後台"),     # 口語「開啟後台」也要認得；是不是擁有者由程式檢查
]

# 刻意不給 LLM（router 認得，但模型不該自己產生）
HIDDEN: dict[str, str] = {
    "給我測試數據": "擁有者隱藏指令：假資料結算明細，只供測試",
    "卡片檢查": "擁有者隱藏指令：最壞情況卡片樣本，只供手機檢查",
    **{w: "擁有者隱藏指令：12 人版卡片樣本，只供手機檢查" for w in ("卡片檢查 12人", "卡片檢查 12", "卡片檢查12人", "卡片檢查12")},
    "不是這個": "只在回覆「依之前的選擇」那則訊息時有意義（停用學到的說法），不是獨立指令",
    **{w: "一起結算只收整句「一起結算」「分開算」；其他入口是結算卡與成員卡的按鈕，模型不代按" for w in ("一起結算", "分開算")},
}

# 卡片按鈕（router.POSTBACK_COMMANDS）→ LLM 的對應；None＝只是回答卡片／翻頁，沒有對應的打字指令
POSTBACKS: dict[str, str | None] = {
    "settle": "command:結算",
    "settle_detail": "intent:settle",
    "today": "command:明細",
    "help": "command:說明",
    "confirm": "command:確認",
    "delete": "command:刪",
    "delete_yes": "command:刪",
    "choice": None,                        # 回答待選問題
    "details": "command:明細",
    "fx_set": "command:匯率",
    "fx_ok": None,                         # 〔確認這張〕：管理員確認成員傳的換匯收據，只有按鈕
    "forget": "command:忘記",
    "spending": "intent:query",            # view=spending
    "pending": "intent:query",             # view=pending
    "settle_twd": "intent:settle",
    "settle_orig": "intent:settle",        # settle_currency=original
    "fx": "intent:fx_quote",
    "members": "command:成員",
    "menu": "command:選單",
    "text_hint": "intent:expense",         # 只是顯示「怎麼打字記帳」；對應的是直接說一筆帳
    "roster_fix": "command:名單確認",       # 人數改成 N 並確認名單（人數靠按鈕改；打字只有名單確認）
    "welcome": "command:我是",             # 歡迎卡：用 LINE 名稱登記
    "join": "command:加入",                # 加入卡〔🙋 我要加入記帳〕：用 LINE 名稱登記（「加入」叫出這張卡）
    "remit": "command:收款帳號",            # 快捷選單〔🏦 收款帳號〕：同一張小卡
    "family_add": "command:加成員",        # 〔👪 幫家人或朋友加入〕：回「請打：@我 加成員 名字」
    "vm_alias": "command:別名",            # 〔就是上次那位，帶回別名：…〕：替剛加入的人設別名
    "vm_card": "command:成員",             # 名單卡那一列／〔奶奶的設定〕：成員卡（＝成員 奶奶）
    "vm_take": None,                       # 〔我來負責奶奶的帳〕：只有按鈕
    "vm_drop": None,                       # 〔不再負責奶奶〕（含確認）：只有按鈕
    "vm_default": None,                    # 成員卡〔全部分不算奶奶（之後改由 4 人分）〕：只有按鈕
    "vm_back": None,                       # 〔把奶奶算回去〕：只有按鈕
    "vm_void": None,                       # 〔這個人建錯了〕（含確認）：只有按鈕
    "vm_rename": "command:成員改名",        # 〔改名字／別名〕：回打字格式
    "vm_entries": "command:明細",          # 〔查看這幾筆〕：用到這個人的帳
    "vm_readd": None,                      # 〔加回上次的 N 位家人朋友〕：列名字的卡，只有按鈕（加回不加模型指令）
    "vm_readd_go": None,                   # 〔加回 小宇〕〔兩位都同行〕：只有按鈕
    "joint_open": None,                    # 〔👫 一起結算〕：列出可以找誰（joint-settlement §5.4）；這幾顆都只有按鈕
    "joint_ask": None,                     # 〔小美〕〔跟小美一起結算〕：發邀請
    "joint_yes": None,                     # 邀請〔同意〕：只有被邀的本人
    "joint_no": None,                      # 邀請〔不要〕
    "joint_leave": None,                   # 〔分開算〕
    "joint_on": None,                      # 〔奶奶跟我一起結算〕：負責人
    "joint_off": None,                     # 〔奶奶分開算〕：負責人或管理員
    "vm_readd_no": None,                   # 〔這次都不同行（之後不再問）〕：只有按鈕
}
