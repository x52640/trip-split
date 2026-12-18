/* 群組管理者邀請頁（LIFF，網頁帳本 LIFF app 的子路徑 /liff/ledger/invite?i=…）。
 * 打開 → LIFF ID token 送後端驗身分 → 後端把這個人記成已核准的群組管理者（一次性連結）→ 顯示下一步。
 * 資料一律 textContent。 */
"use strict";

function inviteToken(search) {
  const q = new URLSearchParams(search);
  if (q.get("i")) return q.get("i");
  const state = q.get("liff.state");
  return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get("i") : null;
}

if (typeof module !== "undefined") module.exports = { inviteToken };

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  const DEV = document.body.dataset.dev === "1";

  function show(title, lead, ok) {
    $("status").hidden = true;
    $("result").hidden = false;
    $("result").className = "card" + (ok ? "" : " err");
    $("title").textContent = title;
    $("lead").textContent = lead || "";
  }

  async function main() {
    const i = inviteToken(location.search);
    if (!i) { show("連結不完整", "請跟擁有者要一條新的邀請連結。", false); return; }
    let idToken = "dev";
    if (!DEV) {
      try { await liff.init({ liffId: document.body.dataset.liffId }); }
      catch (e) { show("開啟失敗", "請在 LINE 裡重新點一次邀請連結。", false); return; }
      if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
      idToken = liff.getIDToken();
    }
    let res, body;
    try {
      res = await fetch("/liff/api/invite", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ i, idToken }),
      });
      body = await res.json();
    } catch (e) { res = null; }
    if (!res) { show("連不上記帳機器人", "請稍後再點一次邀請連結。", false); return; }
    if (!res.ok) { show(res.status === 409 ? "這個連結已經用過了" : "沒辦法使用這個連結", (body && body.error) || "", false); return; }
    if (body.status === "owner") { show("你是擁有者", body.message, true); return; }
    show(body.status === "already" ? "你已經是群組管理者了" : "✅ 完成！", body.message, true);
    $("steps").hidden = false;
    if (body.botName) $("botName").textContent = body.botName;
    if (body.addFriendUrl) {
      $("friend").replaceChildren(Object.assign(document.createElement("a"),
        { className: "btn", href: body.addFriendUrl, textContent: "➕ 加我為好友" }));
    }
  }
  main();
})();
