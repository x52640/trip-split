"""回覆文字（SPEC §8.6）：最多 5 則訊息、每則 ≤5000 字。"""

from __future__ import annotations

from .currency import format_amount, format_money

MAX_MESSAGES = 5
MAX_CHARS = 5000
PAGE_SIZE = 20
REVIEW_PREFIX = "⚠ 待確認，未納入結算"

HELP = """📒 記帳機器人用法（都要先 @我）
・加入記帳：加入（叫出〔🙋 我要加入記帳〕按鈕，用 LINE 名稱加入；人到齊自動確認名單）
・登記／改暱稱：我是 阿明 ／ 別名：別名 R Re（記帳打 R 也認得）／ 查名單：成員
・文字記帳：晚餐 120 阿明付 全部分（口語也行；有疑問我會給按鈕讓你選，例如幣別、哪位成員；直接打選項也可以）
  分攤：全部分、4人分、我跟阿明分、阿明 小王 分、除了阿傑（沒寫分法＝全員）
  指定金額：臭豆腐 280 阿明付 R 只要出 100（其他人平分剩下的）；我 180、阿明 100
  幣別：寫代碼或中文名，例 JPY 1200、日圓 1200、美金 20（沒寫用 {currency}）
・圖片記帳：引用圖片＋「全部分」；或傳圖後「我跟阿明分」（{lookback} 分鐘內最近一張）
  多張：記最近 3 張 全部分；補金額：引用圖片＋「金額 TWD 350 全部分」
  一張圖有多筆消費（例如發票清單）→ 我會列出來，按「合併成一筆」或「分開記」
・明細／明細 今天／明細 2027-01-09（帳多會有「下一頁」按鈕；「今天明細」按鈕永遠是按下那天）
・確認 #12：確認待確認帳目（建立者或管理員）
・管理員：名單確認（人數對不上時用）、成員停用 阿明、成員啟用 阿明
・新朋友加入：@我 加人 看步驟（新人按〔🙋 我要加入記帳〕，管理員按「人數改成 N 並確認名單」；舊帳不變）
・結算：誰要給誰多少（預設合併成台幣；@我 設定 可改成其他幣別或原幣分開）；原幣結算：每個幣別分開算
・修改：改 #12 金額 84.60／幣別 TWD／日期 2027-01-12／付款人 阿明／分 阿明 小王／說明 晚餐
  指定金額：改 #12 分 阿明 100 我 小王（沒寫金額的人平分剩下的）；改回平分：改 #12 分 平分
・刪除：刪 #12（建立者或管理員）
・回覆我的記帳訊息就能改（不用 #、不用 @）：金額 350／金額 TWD 350／分 阿明 小王／付款人 阿明／日期 2026-12-08／說明 宵夜／確認／刪
  回覆時聊別的我不會理；記帳卡片上也有 ✅ 確認、🗑 刪除 按鈕（刪除會再問一次）
・還款：還款 小王 給 Remus 700（還錢的人、收錢的人或管理員）；結算 明細：看怎麼算的
・匯率：查兆豐現鈔牌價；換完錢回覆換匯單據照片 @我 匯率 → 算實際匯率（成員傳的要管理員按〔確認這張〕才用來結算）；匯率 平均／匯率 清單
  管理員：匯率 JPY 0.21 設結算匯率（1 JPY＝多少結算幣別）；合併的匯率順序：管理員設定 → 換匯單據平均 → 兆豐現鈔賣出"""


def money(currency: str, minor: int) -> str:
    """給人看的金額（§5.2）：「JPY 1,200」「TWD 1,234.50」。"""
    return format_money(currency, minor)


def shares_text(shares: list[tuple[str, int]], currency: str | None = None) -> str:
    amounts = {m for _, m in shares}
    if len(amounts) == 1:
        return f"{'、'.join(n for n, _ in shares)}（每人 {format_amount(currency, shares[0][1])}）"
    return "、".join(f"{n} {format_amount(currency, m)}" for n, m in shares)


def title(seq_no: int, description: str | None, merchant: str | None) -> str:
    parts = [p for p in (description, merchant) if p]
    if len(parts) == 2 and parts[0] == parts[1]:
        parts = parts[:1]
    return f"#{seq_no} " + ("｜".join(parts) if parts else "（無描述）")




def expense_created(seq_no: int, description: str | None, merchant: str | None, currency: str,
                    amount_minor: int, payer: str, shares: list[tuple[str, int]],
                    needs_review: bool, notes: list[str], split_note: str | None = None) -> str:
    """split_note：指定金額分攤的說明（ledger.split_note，§8.4a）。"""
    lines = []
    if needs_review:
        lines.append(REVIEW_PREFIX)
    lines.append(("" if needs_review else "✅ ") + title(seq_no, description, merchant))
    lines.append(f"{money(currency, amount_minor)}｜{payer} 付")
    lines.append(f"分攤：{shares_text(shares, currency)}" + (f"（{split_note}）" if split_note else ""))
    lines += notes
    if needs_review:
        lines.append(f"核對無誤請 @我 確認 #{seq_no}")
    return "\n".join(lines)


def details(rows: list[dict], heading: str, page: int, command: str | None) -> str:
    """command：重查這份明細的指令（例「明細 今天」），用來提示下一頁；None → 不提示（沒有能翻頁的指令）。"""
    if not rows:
        return f"📋 {heading}：沒有帳目"
    pages = (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE
    page = min(max(page, 1), pages)
    chunk = rows[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    out = [f"📋 {heading}（{len(rows)} 筆" + (f"，第 {page}/{pages} 頁）" if pages > 1 else "）")]
    for r in chunk:
        if r.get("kind") == "repayment":
            out.append(repayment_line(r))
            continue
        mark = "⚠" if r["needs_review"] else ""
        out.append(f"{mark}{title(r['seq_no'], r['description'], r['merchant'])}｜{r['occurred_on'][5:]}"
                   f"｜{money(r['currency'], r['amount_minor'])}｜{r['payer']} 付")
        out.append(f"　分：{shares_text(r['shares'], r['currency'])}" + (f"（{r['split_note']}）" if r.get("split_note") else "")
                   + ("（待確認）" if r["needs_review"] else ""))
    out.append(detail_totals(rows))
    if page < pages and command:
        out.append(f"下一頁：{command} 第{page + 1}頁")
    return "\n".join(out)


def detail_totals(rows: list[dict]) -> str:
    totals: dict[str, int] = {}
    pending = 0
    for r in rows:
        if r.get("kind") == "repayment":
            continue                     # 還款不是花費，不算進合計
        if r["needs_review"]:
            pending += 1
        else:
            totals[r["currency"]] = totals.get(r["currency"], 0) + r["amount_minor"]
    summary = "、".join(money(c, totals[c]) for c in sorted(totals)) or "0"
    return f"合計：{summary}" + (f"（另有 {pending} 筆待確認未計入）" if pending else "")


def repayment_line(r: dict) -> str:
    payee = r["shares"][0][0] if r["shares"] else "?"
    desc = f"｜{r['description']}" if r.get("description") and r["description"] != "還款" else ""
    return (f"💸 還款 #{r['seq_no']}｜{r['occurred_on'][5:]}｜{money(r['currency'], r['amount_minor'])}"
            f"｜{r['payer']} → {payee}{desc}")


def _split_long(block: str) -> list[str]:
    """單一 block 超過 5000 字 → 按行切成多段（不再無聲截掉後面的驗算與轉帳；多幣別 §5.4）；單行太長才硬切。"""
    if len(block) <= MAX_CHARS:
        return [block]
    out: list[str] = []
    current = ""
    for line in block.split("\n"):
        while len(line) > MAX_CHARS:
            if current:
                out.append(current)
                current = ""
            out.append(line[:MAX_CHARS])
            line = line[MAX_CHARS:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= MAX_CHARS:
            current = candidate
        else:
            out.append(current)
            current = line
    if current:
        out.append(current)
    return out


def pack(blocks: list[str]) -> list[str]:
    """把多段文字裝進 ≤5 則、每則 ≤5000 字的訊息；單一段太長按行切；超過 5 則才截斷並註明。"""
    messages: list[str] = []
    current = ""
    for block in (piece for b in blocks for piece in _split_long(b)):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= MAX_CHARS:
            current = candidate
            continue
        messages.append(current)
        current = block
    if current:
        messages.append(current)
    if len(messages) > MAX_MESSAGES:
        messages = messages[:MAX_MESSAGES]
        note = "\n…內容過長已截斷，請縮小查詢範圍"
        messages[-1] = messages[-1][: MAX_CHARS - len(note)] + note
    return messages or ["（沒有內容）"]
