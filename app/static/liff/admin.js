/* 擁有者後台（LIFF，網頁帳本 LIFF app 的子路徑 /liff/ledger/admin）。
 * - 每個 API 呼叫都帶 LIFF ID token；後端驗身分＋必須是擁有者（ADMIN_USER_IDS），否則 401／403。
 * - 只在打開與按「重新整理」或按鈕時打 API；不輪詢、不寫瀏覽器儲存。
 * - 資料一律用 textContent 放進畫面（不用 innerHTML）：名字、群組名稱都是別人取的。
 * - 會改變東西的按鈕：撤銷、拒絕、作廢要按兩次（第一次變紅、寫後果），核准按一次（重送也不會重複）。
 * - 群組數上限（1–10）：產生邀請時選、每位群組管理者可個別改；調低不停用既有群組。
 * 純函式（fmtTime、groupSummary、revokeWarning、limitLine、overLimitNote）匯出給 tests 用 node 測。 */
"use strict";

function pad(n) { return (n < 10 ? "0" : "") + n; }

function fmtTime(iso) {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  return (d.getMonth() + 1) + "/" + d.getDate() + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
}

function groupSummary(groups) {
  if (!groups || !groups.length) return "還沒啟用任何群組";
  const on = groups.filter((g) => g.enabled).map((g) => g.name);
  const off = groups.filter((g) => !g.enabled).map((g) => g.name);
  return [on.length ? "啟用中：" + on.join("、") : "", off.length ? "已停用：" + off.join("、") : ""]
    .filter(Boolean).join("；");
}

function revokeWarning(host) {
  const n = (host.groups || []).filter((g) => g.enabled).length;
  return "撤銷後：" + host.name + " 不能再啟用新群組" + (n ? "，他的 " + n + " 個群組會停用記帳（帳本保留）" : "") +
    "。之後可以重新核准，他再回群組按〔✅ 啟用記帳〕就恢復。";
}

function limitLine(host) {
  return "群組 " + (host.active || 0) + "／" + host.max_groups + "（啟用中／上限）";
}

function overLimitNote(host) {
  const n = host.active || 0;
  if (n < host.max_groups) return "";
  if (n === host.max_groups) return "已達上限：要再開新群組，得先停用一個或調高上限。";
  return "啟用中 " + n + " 個、比上限多：現有群組照常使用、不會停用，但要等啟用中的少於 " + host.max_groups +
    " 個才能再啟用新群組。";
}

if (typeof module !== "undefined") module.exports = { fmtTime, groupSummary, revokeWarning, limitLine, overLimitNote };

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  const DEV = document.body.dataset.dev === "1";
  let idToken = null;
  let busy = false;

  function el(tag, props, ...kids) {
    const n = document.createElement(tag);
    Object.entries(props || {}).forEach(([k, v]) => {
      if (v == null || v === false) return;
      if (k === "text") n.textContent = v;
      else if (k === "cls") n.className = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    });
    kids.flat().forEach((c) => { if (c != null && c !== false) n.append(c.nodeType ? c : String(c)); });
    return n;
  }

  function banner(text, err) {
    $("banner").textContent = text || "";
    $("banner").className = "banner" + (err ? " err" : "");
    $("banner").hidden = !text;
  }

  function status(text) {
    $("status").textContent = text;
    $("status").hidden = !text;
  }

  // 要按兩次的按鈕：第一次變紅＋顯示後果，3 秒內再按才送出
  function twoStep(label, armedLabel, warning, onGo) {
    const warn = el("div", { cls: "warn", hidden: true, text: warning });
    let timer = null;
    const b = el("button", { type: "button", cls: "danger", text: label });
    b.addEventListener("click", () => {
      if (b.classList.contains("armed")) { clearTimeout(timer); onGo(); return; }
      b.classList.add("armed"); b.textContent = armedLabel; warn.hidden = !warning;
      timer = setTimeout(() => { b.classList.remove("armed"); b.textContent = label; warn.hidden = true; }, 5000);
    });
    return [b, warn];
  }

  function randomReq() {
    const a = new Uint8Array(16);
    (window.crypto || window.msCrypto).getRandomValues(a);
    return Array.from(a, (x) => x.toString(16).padStart(2, "0")).join("");
  }

  async function copy(text, button) {
    try { await navigator.clipboard.writeText(text); button.textContent = "✅ 已複製"; }
    catch (e) { button.textContent = "請長按上面的連結複製"; }
    setTimeout(() => { button.textContent = "📋 複製"; }, 2500);
  }

  function shareUrl(url) {
    return "https://line.me/R/share?text=" + encodeURIComponent("記帳機器人的邀請連結（7 天內有效）：\n" + url);
  }

  function linkBox(url) {
    const c = el("button", { type: "button", text: "📋 複製" });
    c.addEventListener("click", () => copy(url, c));
    return [el("div", { cls: "url", text: url }),
            el("div", { cls: "actions" }, c, el("a", { cls: "btn", href: shareUrl(url), text: "用 LINE 傳給朋友" }))];
  }

  function limitSelect(lim, value) {
    const s = el("select", {});
    for (let n = lim.max_groups_min; n <= lim.max_groups_max; n++) {
      s.append(el("option", { value: String(n), text: String(n), selected: n === value ? "selected" : null }));
    }
    s.value = String(value);
    return s;
  }

  function render(d) {
    $("content").hidden = false;
    status("");
    const lim = d.limits;
    const mg = $("maxGroups");
    if (!mg.options.length) {             // 第一次載入：放 1–10、預設 3；之後保留擁有者選的值
      mg.append(...limitSelect(lim, lim.default_max_groups).children);
      mg.value = String(lim.default_max_groups);
    }
    // 邀請
    const inv = $("invites");
    inv.replaceChildren();
    if (d.invites.length) {
      inv.append(el("div", { cls: "sub", style: "margin-top:12px", text: "還沒用掉的邀請：" }));
      d.invites.forEach((i) => {
        const [b, w] = twoStep("作廢", "確定作廢？", "作廢後這條連結就打不開了", () => act("invite_cancel", { id: i.id }));
        inv.append(el("div", { cls: "row" },
          el("div", { cls: "name", text: i.note || "（沒有備註）" }),
          el("div", { cls: "sub", text: "最多 " + i.max_groups + " 個群組・產生 " + fmtTime(i.created) +
                                          "・到期 " + fmtTime(i.expires) }),
          i.url ? linkBox(i.url) : null,
          el("div", { cls: "actions" }, b), w));
      });
    }
    // 申請
    const rq = $("requests");
    rq.replaceChildren();
    if (!d.requests.length) rq.append(el("div", { cls: "empty", text: "沒有待核准的申請" }));
    d.requests.forEach((r) => {
      const ok = el("button", { type: "button", cls: "primary", text: "核准", onclick: () => act("approve", { id: r.id }) });
      const [no, w] = twoStep("拒絕", "確定拒絕？", "拒絕後他在這個群組不能再申請（要用可以改傳邀請連結給他）",
                              () => act("reject", { id: r.id }));
      rq.append(el("div", { cls: "row" },
        el("div", { cls: "name", text: r.name }),
        el("div", { cls: "sub", text: "群組：" + r.group + "・" + fmtTime(r.at) }),
        el("div", { cls: "actions" }, ok, no), w));
    });
    // 群組管理者
    const hs = $("hosts");
    hs.replaceChildren();
    if (!d.hosts.length) hs.append(el("div", { cls: "empty", text: "還沒有群組管理者" }));
    d.hosts.forEach((h) => {
      const title = el("div", { cls: "name", text: h.name },
        h.note ? el("span", { cls: "tag", text: h.note }) : null,
        h.status === "revoked" ? el("span", { cls: "tag off", text: "已撤銷" }) : null);
      let buttons;
      if (h.status === "revoked") {
        buttons = [el("div", { cls: "actions" }, el("button", { type: "button", text: "重新核准",
          onclick: () => act("restore", { id: h.id }) }))];
      } else {
        const [b, w] = twoStep("撤銷", "確定撤銷？", revokeWarning(h), () => act("revoke", { id: h.id }));
        buttons = [el("div", { cls: "actions" }, b), w];
      }
      const sel = limitSelect(lim, h.max_groups);
      const note = overLimitNote(h);
      const limitRow = el("div", { cls: "limit" }, el("span", { text: limitLine(h) }), el("span", { text: "上限改成" }), sel,
        el("button", { type: "button", text: "改上限",
                       onclick: () => act("set_limit", { id: h.id, max_groups: Number(sel.value) }) }));
      hs.append(el("div", { cls: "row" }, title, el("div", { cls: "sub", text: groupSummary(h.groups) }), limitRow,
        note ? el("div", { cls: "warn", text: note }) : null, buttons));
    });
  }

  async function call(action, extra) {
    if (busy) return null;
    busy = true;
    $("refresh").disabled = true;
    let res, body;
    try {
      res = await fetch("/liff/api/admin", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.assign({ idToken, action }, extra || {})),
      });
      body = await res.json();
    } catch (e) { res = null; }
    busy = false;
    $("refresh").disabled = false;
    if (res && res.ok) return body;
    const msg = res ? (body && body.error) || "讀不到後台資料" : "連不上記帳機器人（機器人主機可能離線），請稍後再試。";
    if (res && (res.status === 401 || res.status === 403)) {
      $("content").hidden = true;
      status(msg);
      banner("");
    } else banner(msg, true);
    return null;
  }

  async function act(action, extra) {
    const d = await call(action, extra);
    if (!d) return;
    banner(d.message || "", d.ok === false);
    render(d);
    return d;
  }

  async function newInvite() {
    const btn = $("newInvite");
    btn.disabled = true;
    const d = await act("invite", { note: $("note").value.trim().slice(0, 20), req: randomReq(),
                                    max_groups: Number($("maxGroups").value) });
    btn.disabled = false;
    const box = $("newLink");
    box.replaceChildren();
    if (d && d.invite && d.invite.url) {
      $("note").value = "";
      box.append(el("div", { cls: "sub", style: "margin-top:8px", text: "新的邀請連結（傳給朋友，他用 LINE 點開）：" }),
                 linkBox(d.invite.url));
    }
  }

  async function main() {
    if (DEV) idToken = "dev";
    else {
      try { await liff.init({ liffId: document.body.dataset.liffId }); }
      catch (e) { status("後台初始化失敗，請回群組重新開啟。"); return; }
      if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
      idToken = liff.getIDToken();
    }
    $("refresh").addEventListener("click", () => act("list"));
    $("newInvite").addEventListener("click", newInvite);
    await act("list");
  }
  main();
})();
