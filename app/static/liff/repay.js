/* 登記還款網頁（LIFF，記帳表單同一個 LIFF app 的子路徑 /liff/add/repay?t=…；joint-settlement §5.5，JS-01）。
 * 開頁 → POST /liff/api/repay（LIFF ID token 驗身分）→ 列出開頁的人能登記的轉帳，預設都不勾、一次只能勾一筆，勾了底部按鈕才亮
 * → liff.sendMessages 以本人名義在群組送出那一筆的 text → 關頁。登記由機器人收到訊息後照現況驗過才做。
 * 要送的文字由伺服器產生（含簽章），這裡原樣送出，不自己組字。資料一律 textContent。 */
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  let items = [];
  let picked = -1;            // 勾了第幾筆；-1＝沒勾
  let sending = false;

  function el(tag, cls, ...kids) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    kids.forEach((c) => { if (typeof c === "string") n.textContent = c; else n.append(c); });
    return n;
  }

  function only(...ids) {
    ["status", "slips", "msg", "fallback", "bar", "closeBar"].forEach((id) => { $(id).hidden = !ids.includes(id); });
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
    return el("label", "slip", box,
      el("div", "info",
        el("div", "way", el("span", "", item.from), el("i"), el("span", "", item.to)),
        el("div", "amt", el("small", "", item.currency), el("b", "", item.amount)),
        ...(item.why ? [el("div", "why", item.why)] : [])),
      el("div", "say", el("span", "box"), el("b", "", item.say)));
  }

  function render(data) {
    hint(data.hint);
    if (data.status !== "list") {
      $("msgTitle").textContent = data.title;
      $("msgText").textContent = data.text;
      $("msg").classList.toggle("wait", data.status === "wait");
      only("msg", ...(liff.isInClient() ? ["closeBar"] : []));
      return;
    }
    items = data.items;
    $("slips").replaceChildren(...items.map(slip));
    only("slips", "bar");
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
    try {
      await liff.init({ liffId: document.body.dataset.liffId });
    } catch (e) {
      status("網頁初始化失敗，請回群組的結算卡重新按〔轉完錢了？登記還款〕。"); return;
    }
    if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
    const t = param("t");
    if (!t) { status("連結不完整，請回群組 @機器人 結算，再按〔轉完錢了？登記還款〕。"); return; }
    let res, body;
    try {
      res = await fetch("/liff/api/repay", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ t, idToken: liff.getIDToken() }),
      });
      body = await res.json();
    } catch (e) { status("連不上記帳機器人，請稍後再試。"); return; }
    if (!res.ok) { status(body.error || "無法開啟登記還款網頁"); return; }
    render(body);
  }
  main();
})();
