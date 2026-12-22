/* 匯款與還款網頁（LIFF，記帳表單同一個 LIFF app 的子路徑 /liff/add/repay?t=…；joint-settlement §5.5，JS-01；remittance-info，RI-01）。
 * 開頁 → POST /liff/api/repay（LIFF ID token 驗身分）→ 列出開頁的人能登記的轉帳，預設都不勾、一次只能勾一筆，勾了底部按鈕才亮
 * → liff.sendMessages 以本人名義在群組送出那一筆的 text → 關頁。登記由機器人收到訊息後照現況驗過才做。
 * 要送的文字由伺服器產生（含簽章），這裡原樣送出，不自己組字。資料一律 textContent。
 * 「我的收款帳號」：同一頁的一塊，存檔走 POST /liff/api/remit。網址帶 mine=1（指令「收款帳號」）→ 只有這一塊。
 * 它跟勾選各畫各的：勾選、送出只動 #slips，不會重畫正在打字的表單。 */
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  let items = [];
  let picked = -1;            // 勾了第幾筆；-1＝沒勾
  let sending = false;
  let mine = null;            // 我的收款帳號 {bank, account, edit, top}；沒有這塊＝null
  let mineBox = null;         // 這塊放哪：#mineTop／#mineEnd，開頁時定好就不搬
  let mineOnly = false;       // 只有這一塊的頁
  let saving = false;

  function el(tag, cls, ...kids) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    kids.forEach((c) => { if (typeof c === "string") n.textContent = c; else n.append(c); });
    return n;
  }

  function only(...ids) {
    ["status", "mineTop", "slips", "msg", "mineEnd", "fallback", "bar", "closeBar"].forEach((id) => { $(id).hidden = !ids.includes(id); });
  }

  function status(text) {
    $("status").textContent = text;
    only("status");
  }

  function hint(text) {
    $("hint").textContent = text || "";
    $("hint").hidden = !text;
  }

  function param(name) {
    const q = new URLSearchParams(location.search);
    if (q.get(name)) return q.get(name);
    const state = q.get("liff.state");
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get(name) : null;
  }

  function refresh() {
    Array.from($("slips").children).forEach((s, i) => {
      s.classList.toggle("on", i === picked);
      s.querySelector("input").checked = i === picked;
      s.querySelector("input").disabled = sending;
    });
    $("submit").disabled = picked < 0 || sending;
    $("submit").textContent = sending ? "送出中…" : picked < 0 ? "先勾選上面那一筆" : "登記這筆還款";
  }

  function slip(item, i) {
    const box = el("input");
    box.type = "checkbox";
    box.addEventListener("change", () => { if (!sending) picked = box.checked ? i : -1; refresh(); });
    box.id = "pick" + i;
    const label = (cls, ...kids) => { const n = el("label", cls, ...kids); n.htmlFor = box.id; return n; };
    return el("div", "slip", box,
      label("info",
        el("div", "way", el("span", "", item.from), el("i"), el("span", "", item.to)),
        el("div", "amt", el("small", "", item.currency), el("b", "", item.amount)),
        ...(item.why ? [el("div", "why", item.why)] : [])),
      ...(item.pay ? [payTo(item.pay)] : []),
      label("say", el("span", "box"), el("b", "", item.say)));
  }

  /* ---- 收款方的帳號（只有要付錢的人才有 item.pay；伺服器決定） ---- */

  function button(cls, text, onClick) {
    const b = el("button", cls, text);
    b.type = "button";              // 不送出外面的 form
    if (onClick) b.addEventListener("click", onClick);
    return b;
  }

  /* 只有數字、空白、連字號 → 只留數字，可以直接貼進銀行 App；其他（LINE Pay ID…）照原樣 */
  function digits(account) {
    return /^[\d\s-]+$/.test(account) && /\d/.test(account) ? account.replace(/\D/g, "") : account;
  }

  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (e) { /* 舊的 WebView：用選取＋複製 */ }
    const area = el("textarea");
    area.value = text;
    area.readOnly = true;
    area.style.position = "fixed";
    area.style.top = "0";
    area.style.opacity = "0";
    document.body.append(area);
    let ok = false;
    try { area.select(); ok = document.execCommand("copy"); } catch (e) { ok = false; }
    area.remove();
    return ok;
  }

  let copied = null;                // 剛複製的那顆：再按別顆時改回原字，看得出複製的是哪一個
  function payTo(pay) {
    if (!pay.accounts.length) return el("div", "pay", el("div", "acct none", pay.note));
    return el("div", "pay", ...(pay.note ? [el("div", "why", pay.note)] : []), ...pay.accounts.map((a) => {
      const b = button("mini", "複製帳號", async () => {
        const ok = await copyText(digits(a.account));
        if (copied && copied !== b) copied.textContent = "複製帳號";
        copied = b;
        b.textContent = ok ? "已複製 ✓" : "請長按帳號複製";
      });
      return el("div", "acct", el("div", "row",
        el("div", "", el("div", "who", a.who + (a.bank ? "・" + a.bank : "")), el("div", "no", a.account)), b));
    }));
  }

  /* ---- 我的收款帳號 ---- */

  const HINT = "群組裡要轉錢給你的人看得到。帳本刪除時會一起刪掉。";

  function drawMine(...parts) {
    mineBox.replaceChildren(...parts);
  }

  function done(text) {
    const n = el("div", "ok", text);
    n.setAttribute("role", "status");
    return n;
  }

  /* 看：已填的內容＋〔修改〕，沒填＝〔填寫〕；只有這一塊的頁沒填就直接給表單 */
  function viewMine(note) {
    const top = note ? [done(note)] : [];
    if (!mine.edit) { drawMine(...top, ...stopped()); return; }
    if (!mine.account && (mineOnly || mine.top)) { formMine(note); return; }
    if (mineOnly) {
      drawMine(...top, el("div", "mine", ...(mine.bank ? [el("div", "bank", mine.bank)] : []), el("div", "big", mine.account),
        el("p", "hint", HINT), button("mini wide", "修改", () => formMine())));
      return;
    }
    drawMine(...top, el("div", "mine", el("div", "row",
      el("div", "", el("h2", "", "我的收款帳號"),
        ...(mine.account ? [el("div", "", (mine.bank ? mine.bank + "・" : "") + mine.account)] : [])),
      button("mini", mine.account ? "修改" : "填寫", () => formMine())), el("p", "hint", HINT)));
  }

  /* 停用的本人：只能清除 */
  function stopped() {
    if (!mine.account) return [el("div", "mine", el("p", "hint", "你目前已停用，不能填收款帳號。"))];
    const error = el("p", "err");
    error.hidden = true;
    const box = el("div", "mine", ...(mine.bank ? [el("div", "bank", mine.bank)] : []), el("div", "big", mine.account),
      el("p", "hint", "你目前已停用，不能修改，只能清除。"), error);
    box.append(clearButton("mini del wide", error, () => []));
    return [box];
  }

  function clearButton(cls, error, others) {
    let sure = false;                       // 清除要再按一次
    const b = button(cls, "清除帳號", () => {
      if (saving) return;
      if (!sure) { sure = true; b.textContent = "確定清除？再按一次"; return; }
      sure = false;
      b.textContent = "清除帳號";
      send("", "", [b, ...others()], error, "✓ 已清除");
    });
    b.reset = () => { sure = false; b.textContent = "清除帳號"; };
    return b;
  }

  function field(label, hint, value) {
    const input = el("input");
    input.type = "text";
    input.placeholder = hint;
    input.value = value;
    input.autocomplete = "off";
    const text = el("span", "", label);
    return [el("label", "", text, input), input];
  }

  function formMine(note) {
    const [bankRow, bank] = field("銀行或付款方式", "例：國泰世華 013", mine.bank);
    const [accountRow, account] = field("帳號", "例：1234-5678-9012", mine.account);
    const error = el("p", "err");
    error.hidden = true;
    error.setAttribute("role", "alert");
    const save = el("button", "save", "儲存");
    save.type = "submit";
    const cancel = button("mini", "取消", () => { if (!saving) viewMine(); });
    const clear = mine.account ? clearButton("mini del", error, () => [save, cancel, bank, account]) : null;
    const back = mine.account || !(mineOnly || mine.top);       // 沒填過、直接給的表單沒有地方可以取消回去
    const form = el("form", "mine", el("h2", "", mine.account ? "修改收款帳號" : mine.top || "填你的收款帳號"), el("p", "hint", HINT),
      bankRow, accountRow, error, save,
      ...(back ? [el("div", "two", cancel, ...(clear ? [clear] : []))] : []));
    if (clear) [bank, account].forEach((n) => n.addEventListener("input", clear.reset));
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      if (clear) clear.reset();
      send(bank.value, account.value, [save, cancel, bank, account, ...(clear ? [clear] : [])], error, "✓ 已儲存");
    });
    drawMine(...(note ? [done(note)] : []), form);
  }

  /* 存檔：成功才換畫面；失敗留著他打的字 */
  async function send(bank, account, controls, error, note) {
    if (saving) return;
    saving = true;
    error.hidden = true;
    controls.forEach((n) => { n.disabled = true; });
    let failed = "沒存成功，請再試一次";
    try {
      const res = await fetch("/liff/api/remit", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ t: param("t"), idToken: liff.getIDToken(), bank, account }),
      });
      const body = await res.json();
      if (res.ok) { failed = ""; mine = Object.assign({}, body.mine, { top: mine.top }); }
      else if (res.status === 401) failed = "請關掉網頁重新開啟";
      else if (res.status < 500 && body.error) failed = body.error;
    } catch (e) { /* 連不上、不是 JSON：上面那句 */ }
    saving = false;
    controls.forEach((n) => { n.disabled = false; });
    if (!failed) { viewMine(note); return; }
    error.textContent = failed;
    error.hidden = false;
  }

  function heading(text) {
    $("title").textContent = text;
    document.title = text;
  }

  function render(data) {
    hint(data.hint);
    mine = data.mine || null;
    mineOnly = data.status === "mine";
    const block = [];
    if (mine) {
      block.push(mine.top || mineOnly ? "mineTop" : "mineEnd");
      mineBox = $(block[0]);
      viewMine();
    }
    if (mineOnly) {
      heading("我的收款帳號");
      only(...block, ...(liff.isInClient() ? ["closeBar"] : []));
      return;
    }
    if (data.status !== "list") {
      $("msgTitle").textContent = data.title;
      $("msgText").textContent = data.text;
      $("msg").classList.toggle("wait", data.status === "wait");
      only("msg", ...block, ...(liff.isInClient() ? ["closeBar"] : []));
      return;
    }
    items = data.items;
    $("slips").replaceChildren(...items.map(slip));
    only("slips", "bar", ...block);
    refresh();
  }

  function fallback(text, reason) {
    hint("");
    $("fallbackReason").textContent = reason + "請複製下面這行，貼到群組送出（不用 @ 機器人），機器人回覆「已登記」才算完成。";
    $("fallbackText").value = text;
    only("fallback");
  }

  async function submit() {
    if (picked < 0 || sending) return;
    const text = items[picked].text;
    sending = true;                       // 先停用再送：連按不會送兩次
    refresh();
    const ctx = liff.getContext();
    if (!liff.isInClient() || !ctx || ctx.type !== "group") {      // 從網頁帳本（另一個 LIFF app）跳過來也可能走這裡
      fallback(text, "這裡不能直接幫你送到群組。");
      return;
    }
    try {
      await liff.sendMessages([{ type: "text", text }]);
      liff.closeWindow();
    } catch (e) {
      fallback(text, "沒辦法直接送出" + (e && e.message ? `（${e.message}）` : "") + "。");
    }
  }

  $("slips").addEventListener("submit", (e) => e.preventDefault());
  $("submit").addEventListener("click", submit);
  $("close").addEventListener("click", () => liff.closeWindow());
  $("copy").addEventListener("click", async () => {
    const area = $("fallbackText");
    try { await navigator.clipboard.writeText(area.value); }
    catch (e) { area.select(); document.execCommand("copy"); }
    $("copy").textContent = "已複製 ✓";
  });

  async function main() {
    const own = param("mine") === "1";
    if (own) heading("我的收款帳號");
    const again = own ? "請回群組 @機器人 收款帳號 重新開啟。" : "請回群組 @機器人 結算，再按〔匯款帳號・登記還款〕。";
    try {
      await liff.init({ liffId: document.body.dataset.liffId });
    } catch (e) {
      status("網頁初始化失敗，" + again); return;
    }
    if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
    const t = param("t");
    if (!t) { status("連結不完整，" + again); return; }
    let res, body;
    try {
      res = await fetch("/liff/api/repay", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.assign({ t, idToken: liff.getIDToken() }, own ? { mine: true } : {})),
      });
      body = await res.json();
    } catch (e) { status("連不上記帳機器人，請稍後再試。"); return; }
    if (!res.ok) { status(body.error || "無法開啟網頁"); return; }
    render(body);
  }
  main();
})();
