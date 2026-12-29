# LINE 群組分帳機器人

[![tests](https://github.com/x52640/trip-split/actions/workflows/test.yml/badge.svg)](https://github.com/x52640/trip-split/actions/workflows/test.yml)　[English summary](#english-summary)

**大家一起出去玩，誰先墊、誰要分，在群組裡講一聲或丟張收據就記好，最後直接告訴你誰該轉多少給誰。**

<table>
<tr>
<td width="44%" valign="top"><img src="docs/demo/cards/demo.gif" alt="示範動畫：傳收據、@機器人 全部分、記帳卡、隔天結算" width="340"></td>
<td valign="top">

**🧾 AI 讀收據，程式驗算**<br>
小計、服務費、稅重新加一次，對不上就標「待確認」，不算進結算。32 張真實收據掃描，總額 32/32 正確。

**💬 用平常講話的方式記帳**<br>
「晚餐 1500 我付的，酒 600 是 M 喝的，其他平分」一句記完；看不懂就出按鈕問，不亂猜。

**🔒 不收集群組聊天**<br>
@ 它或回覆它才處理；沒理會的訊息不存原文，沒用到的照片 30 分鐘後刪除。

**🤝 跟 AI 協作，每一步都有把關**<br>
Claude Code 實作、Codex 審查、我做決定；約 6,800 個自動測試。

**🌏 出國用得上**<br>
27 種貨幣，外幣記帳、台幣結算；夫妻、一家人可以合成一筆轉。

</td>
</tr>
</table>

<sub>示範動畫約 20 秒：卡片由 bot 實際輸出的 Flex JSON 重繪，非手機截圖；人名與帳目皆為虛構。</sub>

> 個人作品，不保證維護，目前沒有開放公開使用；想試可以[自己架一個](#本機執行)。

## AI 讀收據，程式驗算

旅行最麻煩的是收據：日本便利商店 8%／10% 兩種稅率混在一張、居酒屋的お通し和服務費、藥妝店的免稅區和折價券。丟一張照片到群組，模型讀出結構化欄位（小計、折扣、服務費、稅、尾數調整、總額、幣別、日期），**程式再用算式驗算**；對不上的標成「待確認」，要有人核對並按確認，才算進結算。

<table>
<tr>
<td width="50%"><img src="docs/demo/receipts/02_jp_izakaya.jpg" alt="居酒屋收據"></td>
<td width="50%"><img src="docs/demo/receipts/03_jp_drugstore_taxfree.jpg" alt="藥妝店免稅收據"></td>
</tr>
</table>

**真實收據測試**（ICDAR 2019 SROIE 馬來西亞收據，圖片因授權未收錄）：

| 測試 | 結果 |
|---|---|
| 32 張真實收據掃描，總額 | 32/32 正確 |
| 6 張模擬手機拍攝（傾斜、陰影、模糊、低解析、偏暗） | 6/6 正確 |
| 2 張讀不到的（嚴重模糊、總額被裁掉） | 2/2 回報「讀不到」，**0 次亂猜** |
| 驗算 | 28 張直接吻合、4 張換算法吻合、1 張不符 → 標為待確認 |
| 速度 | 每張約 5 秒 |

<details>
<summary><b>5 張示範收據各讀出什麼</b>（日本、台灣、馬來西亞）</summary>
<br>

| 示範收據 | 讀出的總額 | 驗算 | 看點 |
|---|---|---|---|
| 🇯🇵 便利商店：8%／10% 混合、內含稅、值引 | ¥3,867 | ✅ 換算法後吻合 | 折扣是否已扣在小計裡，程式自動試其他組合 |
| 🇯🇵 居酒屋：4 人お通し、服務費 10%、外稅 10% | ¥20,678 | ✅ | 小計 17,090 ＋ 服務費 1,709 ＋ 稅 1,879 |
| 🇯🇵 藥妝店：免稅區＋課稅區、¥1,000 折價券、拍歪 | ¥18,822 | — | 收據上印的「免稅額 ¥1,744」是沒付的稅，模型沒把它當成要付的錢 |
| 🇹🇼 電子發票：10% 服務費 | NT$2,244 | ✅ | |
| 🇲🇾 餐廳：服務費＋SST 6%＋尾數 −0.01、模糊又傾斜 | RM 132.80 | ✅ | 連 −0.01 的現金尾數都讀到 |

> 示範收據是為這個 repo 合成的（店名、地址、電話皆虛構），原始 HTML 在 [`docs/demo/receipts/src/`](docs/demo/receipts/src/)，正確答案在 [`expected.json`](docs/demo/receipts/expected.json)。

</details>

細節見 [ARCHITECTURE.md §3 收據辨識](ARCHITECTURE.md)。

## 用平常講話的方式記帳

不用背格式。模型負責理解誰付、誰分、哪個數字是金額；程式負責驗證：金額要出現在原文、人要是名單上的成員。

| 這樣說 | 記成 |
|---|---|
| 晚餐 1500 我付的，酒 600 是 M 喝的，其他平分 | M 負擔酒 600，剩下 900 大家平分 |
| 晚餐 3000 我付 2000 阿明付 1000 | 兩個人一起先付，一句記完 |
| 租車 500 M 付的，阿明出兩份，其他人一人一份 | 按份數分，阿明負擔兩份 |
| （引用收據）R 230, M 150 | 各付各的；跟收據總額對不上就先問 |

名單上沒有的人，會當場問要不要加入，按一下就接著把這筆記完。

## 不收集群組聊天

機器人待在大家的旅行群組裡，但**只處理需要它處理的訊息**：

- **@機器人 才會動**：一般聊天不回覆、不送給模型；處理完只留事件編號與狀態，**訊息原文不存**。
- **長按回覆機器人自己的訊息**（回答它的提問、對記帳卡說「改成 500」）也算找它，不用再 @。
- **照片例外，而且有期限**：為了能「先傳照片、再 @機器人 記帳」，群組裡的照片會先暫存，**不送模型讀**；30 分鐘內沒被拿去記帳就刪檔。
- **還沒啟用記帳的群組**：只收 @機器人 的設定訊息，連文字內容都不存。
- **旅程結束就刪**：可設定回程後到期，整群帳目、收據、紀錄一起刪除（刪前可下載報告）。

細節見 [ARCHITECTURE.md §7](ARCHITECTURE.md)。

## 跟 AI 協作，每一步都有人和程式把關

這個專案大部分程式是跟 AI 一起寫的：Claude Code 實作、Codex 質疑規格與審查程式，我負責產品判斷和最後的決定。管錢的系統不能只靠「AI 寫得快」，所以流程是：

- **規格先吵完**：大功能先讓另一個模型挑規格的毛病，每條質疑都要有「接受／不採用＋理由」，談不攏的給我裁決。
- **一件事一張卡**：未決問題沒清空，閘門就不讓卡片開工。
- **測試要有牙**：新測試寫完，故意把程式改壞一行確認它會紅；約 6,800 個測試每次推送由 GitHub Actions 自動跑。
- **審查要查證**：Codex 的每條指控都開檔確認才接受；不修的寫理由、登記到問題清單。

真實例子（審查抓到「引用收據改帳會改到錯的那一筆」「按鈕重跑會把暱稱改掉」）見 [開發方式](docs/HOW_IT_WAS_BUILT.md)。

## 更多畫面

一趟 4 人日本行程的範例：

<table>
<tr>
<td width="50%" valign="top"><b>收據 → 記帳卡</b><br><img src="docs/demo/cards/receipt_to_card.jpg" alt="收據記帳卡"></td>
<td width="50%" valign="top"><b>結算（日圓合併成台幣）</b><br><img src="docs/demo/cards/settlement.png" alt="結算卡"></td>
</tr>
<tr>
<td colspan="2"><b>群組設定（按鈕帶路）</b><br><img src="docs/demo/cards/setup.png" alt="設定卡"></td>
</tr>
<tr>
<td width="50%" valign="top"><b>網頁帳本：總覽</b><br><img src="docs/demo/web/ledger.png" alt="網頁帳本總覽"></td>
<td width="50%" valign="top"><b>網頁帳本：結算推演表</b><br><img src="docs/demo/web/ledger_settle.png" alt="結算推演表"></td>
</tr>
</table>

> 聊天卡片由 bot 實際輸出的 Flex JSON 重繪（[`docs/demo/cards/`](docs/demo/cards/)，含 JSON 與產生腳本），非手機截圖；網頁帳本是本機預覽、範例資料。人名皆為虛構。

## 完整功能

<details>
<summary>展開 16 項功能</summary>
<br>

- **口語記帳**：句子交給 Claude 理解（誰付、誰分、哪個數字是金額），程式只驗證事實（金額要出現在原文、人要是名單上的成員；名單上沒有的人當場出卡問要不要加入，按一下就接著把這筆記完）；看不懂就用按鈕反問，不亂猜。「晚餐 3000 我付 2000 阿明付 1000」這種不只一人先付的，也能一句記完。
- **收據讀圖**：拍收據照片，模型讀出各項金額、幣別、日期，程式驗算；讀不清楚就回「讀不到」，不猜數字（見上方亮點）。
- **彈性分攤**：平分、指定某幾人、某人負擔固定金額、按份數（「阿明帶小孩算兩份」）；引用收據打一句「R 230, M 150」也行，跟收據總額對不上就先出卡問，不直接記；傳完收據沒引用就直接打分法，會先問要不要用剛才那張，免得記兩次。
- **收據逐項分帳**：收據記好後按〔🧾 逐項分〕，在網頁上點誰吃了什麼，沒人點的由大家平分，服務費、稅、折扣照比例攤。品項由模型讀，程式驗算加起來等於收據總額才給分；對不上就請你改用指定金額，不硬算。
- **圖上沒印總額也能記**：載具截圖這類只有品項的圖，由程式把品項加起來當總額，標成待確認；切到一半或看不清楚就請你補金額。
- **多幣別與結算**：支援 27 種貨幣（其中印度盧比等 8 種沒有兆豐牌價，經美金換算）、30 多個旅遊目的地（收據辨識實測過日本、台灣、馬來西亞）；外幣記帳、台幣結算（兆豐銀行牌價或手動匯率）、換匯收據（成員傳的要管理員確認才用來結算）；結算列出誰該轉多少給誰（欠最多的先配應收最多的，筆數少）；台幣轉帳是整數元，照單轉完就算結清。
- **一起結算**：夫妻、帶小孩或長輩可以合成一個結算單位，最後只轉一筆；對方同意才生效，隨時可分開，每筆帳都不變。
- **登記還款**：真的轉完或收到錢，在網頁上勾選登記；付錢和收錢的人都登記也只記一筆。
- **收款帳號**：每個人在網頁填自己的帳號，要付錢給他的人在還款頁直接看到、按一下就複製；帳號不進聊天室、模型和報告。
- **換一家 AI 當備援（選配）**：Claude 出錯或太慢時自動改問 ChatGPT，先答出合格結果的算數，一筆帳只會記一次；擁有者也能在後台切換先用哪一家，下一則訊息就生效。換匯收據目前沒有這層備援。
- **Flex 卡片＋按鈕**：記帳卡、結算卡、明細、確認與修改都用按鈕操作。
- **LIFF 網頁**：在 LINE 裡開的記帳表單、加入頁、群組設定精靈、匯款與還款頁、網頁帳本（含收據、修改紀錄、結算推演）。
- **幫家人或朋友加入**：沒有 LINE 的人（小孩、長輩）也能當成員，由加他的人負責；可設「只在指定時才算」（不算進「全部分」）。結束這趟後不會自動帶進新旅程，新旅程按〔加回上次的 N 位家人朋友〕一鍵加回。
- **群組自助設定**：國家／幣別、日期、人數（最多 12 人）、結算幣別、結算後提醒、共同管理員，都在同一個小網頁改；可借給朋友的群組使用。
- **最終報告下載**：網頁帳本可下載離線報告——單一 HTML 檔（收據圖片內嵌、沒有任何 script）與 Excel；連結 30 分鐘有效。
- **保存期限與到期刪除**：每個群組有保存期限（回程日後 21 天）。`GROUP_DELETION=on` 時，到期前 7 天在群組預告，到期刪掉整個群組的資料並退群；管理員可延後一次、提早刪除，或結束這趟、沿用名單開新旅程。預設關閉（資料保留）。機器人沒理的訊息一開始就不存原文；每日備份腳本。

</details>

## 架構

FastAPI 收 LINE webhook → 事件寫進 SQLite 佇列 → 背景 worker 處理 → 用 reply API 回覆。模型呼叫透過 Claude Code CLI（`claude -p`）在隔離的暫存目錄、白名單環境變數、無工具模式下執行。完整架構（收據辨識與驗算、按鈕提問、多幣別結算、測試策略）見 [ARCHITECTURE.md](ARCHITECTURE.md)。

程式註解中的「SPEC §x」編號指向內部規格文件，未收錄於此 repo。

| 資料夾 | 內容 |
|---|---|
| `app/main.py` | FastAPI 入口：`/webhook`、LIFF 頁面與 API、`/help` |
| `app/worker/` | 事件佇列處理：文字、圖片、換匯收據流程、回覆遞送 |
| `app/commands/` | 各指令（記帳、結算、成員、別名、設定、LIFF 表單…）與路由 |
| `app/entries/` | 記帳的計畫、確認、寫入 |
| `app/extractor/` | 模型呼叫（`claude_cli.py`、備援 `openai_client.py`）、提示詞（`prompt*.md`）、輸出 schema 與解析 |
| `app/flex/` | LINE Flex 卡片產生 |
| `app/static/` | LIFF 網頁與說明網頁（純 HTML／JS） |
| `app/settle.py`、`app/ledger.py` | 結算與帳本計算 |
| `app/db.py` | SQLite schema 與 migration |
| `scripts/` | 備份／還原演練、真模型回歸測試、卡片與帳本本機預覽、讀圖 benchmark |
| `deploy/` | macOS launchd 範本 |
| `tests/` | pytest（不連網、不呼叫真模型） |
| `ARCHITECTURE.md` | 架構說明 |

## 本機執行

需要：Python 3.12 以上、[Claude Code CLI](https://code.claude.com)、一個 LINE Messaging API 頻道、Anthropic API 金鑰。

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env && chmod 600 .env
```

在 `.env` 填：

- `LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`（LINE Developers 後台）
- `ADMIN_USER_IDS`：你自己的 LINE userId
- `CLAUDE_BIN`：`claude` 的絕對路徑
- `ANTHROPIC_API_KEY_FILE`：只含 API 金鑰的檔案（`chmod 600`），`CLAUDE_CODE_OAUTH_TOKEN_FILE` 留空＝只走 API
- `OPENAI_CREDENTIALS_FILE`（選配）：ChatGPT 備援的登入檔，由 `scripts/openai_login.py` 產生；留空＝關閉

> ⚠️ 訂閱權杖（CLAUDE_CODE_OAUTH_TOKEN）只適合個人、小範圍自用測試；使用前請自行確認 Anthropic 的使用條款是否允許。多人、公開或商業營運務必改用 Anthropic API 金鑰，否則可能違反使用條款並有法律風險。
>
> ⚠️ 用 ChatGPT 方案登入也一樣：只適合個人、小範圍自用，使用前請自行確認 OpenAI 的使用條款是否允許。

啟動：

```bash
.venv/bin/uvicorn --factory app.main:create_app --host 127.0.0.1 --port 8790
```

LINE 需要 https 的 webhook，可用 Cloudflare Tunnel、ngrok 等把 `https://你的網域/webhook` 轉到本機 8790，再到 LINE Developers 設定 webhook URL、開啟「Allow bot to join group chats」。把機器人拉進群組後 `@機器人` 就會帶你設定。LIFF 網頁、網頁帳本、說明網頁是選配，設定方式見 `.env.example`。

## 測試

```bash
.venv/bin/python -m pytest -q
```

測試全部用假的 LINE 與假的 `claude` 腳本，不連網、不花模型費用。不需要 `.env`；每次推送與 PR 由 GitHub Actions 自動跑（Python 3.12＋node，見 `.github/workflows/test.yml`）。`scripts/regress_real.py` 才會呼叫真模型。

**收據測試圖片未收錄**：`tests/fixtures/receipts/` 不在這個 repo；要跑 `scripts/bench_extract.py`（用專案 venv：`.venv/bin/python scripts/bench_extract.py --fixtures 你的資料夾 ...`，走跟機器人相同的讀圖程式）請自備收據圖片與 `manifest.json`（例如 ICDAR 2019 SROIE 資料集）。

## English summary

A LINE group bot for splitting travel expenses among friends. People log expenses in plain Chinese ("dinner 1500, I paid, the drinks 600 were M's, split the rest") or by snapping a receipt; the bot records each entry and works out who should pay whom at the end, across 27 currencies. Couples and families can settle as one unit.

- **The model understands, the code verifies.** Claude turns sentences and receipt photos into structured JSON; the program re-checks every number (receipt arithmetic, amounts must appear in the original text or on the receipt, members must exist) before anything touches the ledger. When unsure, the bot asks with buttons instead of guessing. Receipt reading: 32/32 correct totals on real SROIE receipts, 0 guesses on unreadable ones.
- **Privacy by default.** The bot only acts when @-mentioned, never stores ignored chat text, keeps unclaimed photos for 30 minutes, and can delete a whole group's data when the trip ends.
- **Built with AI, with guardrails.** Implemented largely with Claude Code and reviewed by Codex, under a written process: specs debated before coding, one task card per change, a gate of ~6,800 offline tests, mutation checks on new tests, and a log of every "won't fix". See [How it was built](docs/HOW_IT_WAS_BUILT.md) (in Chinese) and [ARCHITECTURE.md](ARCHITECTURE.md).

Stack: Python 3.12, FastAPI, SQLite, LINE Messaging API + LIFF, Claude via the Claude Code CLI, with optional ChatGPT fallback. Docs are in Traditional Chinese.

## 授權

MIT，見 [LICENSE](LICENSE)。
