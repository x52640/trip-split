/* 加入網頁（LIFF，記帳表單同一個 LIFF app 的子路徑 /liff/add/join?t=…；2026-12-16）。
 * 開頁 → POST /liff/api/join（LIFF ID token 驗身分）→ 已加入／被停用就只顯示狀態；
 * 還沒加入 → 填名字（預填建議暱稱）＋別名，前端即時提示（規則以伺服器回的為準，最後由機器人驗證）
 * → liff.sendMessages 以本人名義在群組送出「🙋 加入：名字｜別名：R、林林」→ 關頁。
 * buildJoin 必須跟 app/liff.py 的 format_join 產生完全相同的字串（tests/test_liff_join.py 用 node 比對）；
 * nameProblem 對應 app/commands/members.py 的 _bad_nickname／aliases._bad_alias（同樣有測試比對）。
 * 資料一律 textContent。 */
"use strict";

const JOIN_PREFIX = "🙋 加入：";
const JOIN_ALIAS = "｜別名：";
const BAD_TEXT = /[｜：、\r\n]/;
const NAME_BAD = /[\s#@⟦⟧,，、;；:：|｜?？]|\p{Nd}/u;
const ALIAS_SEP = /[\s、,，/;；]+/;

function buildJoin(e) {
  const name = (e.name || "").trim();
  const aliases = (e.aliases || []).map((a) => a.trim()).filter(Boolean);
  if (!name) throw new Error("請填名字");
  if ([name].concat(aliases).some((n) => BAD_TEXT.test(n))) throw new Error("名字和別名不能有 ｜ ： 、 或換行");
  return JOIN_PREFIX + name + (aliases.length ? JOIN_ALIAS + aliases.join("、") : "");
}

function clean(s) { return (s || "").normalize("NFKC").split(/\s+/).filter(Boolean).join(" "); }

/* 近似伺服器的 casefold（JS 沒有）：先轉大寫再轉小寫，ß→SS→ss 這類才會一致 */
function norm(s) { return (s || "").normalize("NFKC").trim().toUpperCase().toLowerCase(); }

/* 名字（或別名）哪裡不行；可以 → ""。rules：伺服器回的 {maxName, reserved, currency}。 */
function nameProblem(raw, rules, isAlias) {
  const name = clean(raw);
  const what = isAlias ? "別名" : "名字";
  if (!name) return isAlias ? "" : "請填名字";
  if ([...name].length > rules.maxName) return `${what}最多 ${rules.maxName} 字`;
  if (NAME_BAD.test(name)) return `${what}不能有空白、數字或 # @ , 、 : ; | 等符號`;
  if (rules.reserved.includes(name) || /[付分]$/.test(name) || name.startsWith("除了")) {
    return `「${name}」不能當${what}，請換一個`;
  }
  if (isAlias && rules.currency.includes(norm(name))) return `「${name}」是幣別，不能當別名`;
  return "";
}

/* 整張表檢查：回 {name, aliases, nameErr, aliasErr}。別名跟名字一樣或重複的直接略過（機器人那邊也是）。 */
function checkForm(nameRaw, aliasText, data) {
  const rules = data.rules;
  const taken = new Set((data.taken || []).map(norm));
  const name = clean(nameRaw);
  let nameErr = nameProblem(name, rules, false);
  if (!nameErr && taken.has(norm(name))) nameErr = `「${name}」已經有人用了，請換一個`;
  const aliases = [];
  let aliasErr = "";
  for (const a of clean(aliasText).split(ALIAS_SEP).filter(Boolean)) {
    if (norm(a) === norm(name) || aliases.some((x) => norm(x) === norm(a))) continue;
    const p = nameProblem(a, rules, true);
    if (p) { aliasErr = p; break; }
    if (taken.has(norm(a))) { aliasErr = `別名「${a}」已經有人用了，請換一個`; break; }
    aliases.push(a);
  }
  if (!aliasErr && aliases.length > rules.maxAliases) aliasErr = `別名最多 ${rules.maxAliases} 個`;
  return { name, aliases, nameErr, aliasErr };
}

if (typeof module !== "undefined") module.exports = { buildJoin, nameProblem, checkForm };

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  let data = null;

  function status(text) {
    $("status").textContent = text;
    $("status").hidden = false;
    $("form").hidden = true;
    $("bar").hidden = true;
  }

  function done(title, hint) {
    $("status").hidden = true;
    $("doneTitle").textContent = title;
    $("doneHint").textContent = hint || "";
    $("done").hidden = false;
  }

  function param(name) {
    const q = new URLSearchParams(location.search);
    if (q.get(name)) return q.get(name);
    const state = q.get("liff.state");
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get(name) : null;
  }

  function refresh() {
    const r = checkForm($("name").value, $("aliases").value, data);
    $("nameErr").textContent = r.nameErr;
    $("aliasErr").textContent = r.aliasErr;
    $("name").classList.toggle("bad", !!r.nameErr && !!$("name").value);
    $("aliases").classList.toggle("bad", !!r.aliasErr);
    let text = "";
    try { text = r.nameErr ? "" : buildJoin(r); } catch (e) { text = ""; }
    $("preview").textContent = text || "（填好名字後會顯示）";
    $("submit").disabled = !!(r.nameErr || r.aliasErr);
    return r.nameErr || r.aliasErr ? null : text;
  }

  function render() {
    $("maxAliases").textContent = String(data.rules.maxAliases);
    $("name").value = data.suggest || "";
    if (data.lineName && data.suggest && data.suggest !== data.lineName) {
      $("nameHint").textContent = `你的 LINE 名稱「${data.lineName}」不能直接用（不能有空白、數字或符號），先幫你改成「${data.suggest}」，可以自己改。`;
    } else if (data.lineName && !data.suggest) {
      $("nameHint").textContent = `你的 LINE 名稱「${data.lineName}」不能直接用，請自己取一個（最多 ${data.rules.maxName} 字，不能有空白、數字或符號）。`;
    } else {
      $("nameHint").textContent = `最多 ${data.rules.maxName} 字，不能有空白、數字或符號。`;
    }
    if (data.taken && data.taken.length) {
      $("taken").textContent = data.taken.join("、");
      $("takenCard").hidden = false;
    }
    ["name", "aliases"].forEach((id) => $(id).addEventListener("input", refresh));
    $("status").hidden = true;
    $("form").hidden = false;
    $("bar").hidden = false;
    refresh();
  }

  function fallback(text, reason) {
    $("form").hidden = true;
    $("bar").hidden = true;
    $("fallbackReason").textContent = reason || "";
    $("fallbackText").value = text;
    $("fallback").hidden = false;
  }

  async function submit() {
    const text = refresh();
    if (!text) return;
    const ctx = liff.getContext();
    if (!liff.isInClient() || !ctx || ctx.type !== "group") {
      fallback(text, "這裡不能直接幫你送（不是在 LINE 群組裡開的）。");
      return;
    }
    $("submit").disabled = true;
    $("submit").textContent = "送出中…";
    try {
      await liff.sendMessages([{ type: "text", text }]);
      liff.closeWindow();
    } catch (e) {
      fallback(text, "直接送出失敗" + (e && e.message ? `（${e.message}）` : "") + "。");
    }
  }

  $("submit").addEventListener("click", submit);
  $("form").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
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
      status("網頁初始化失敗，請回群組重新按〔🙋 我要加入記帳〕。"); return;
    }
    if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
    const t = param("t");
    if (!t) { status("連結不完整，請回群組 @機器人 加入 重新開啟。"); return; }
    let res, body;
    try {
      res = await fetch("/liff/api/join", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ t, idToken: liff.getIDToken() }),
      });
      body = await res.json();
    } catch (e) { status("連不上記帳機器人，請稍後再試。"); return; }
    if (!res.ok) { status(body.error || "無法開啟加入網頁"); return; }
    data = body;
    if (data.status === "joined") {
      const al = data.aliases && data.aliases.length ? `別名：${data.aliases.join("、")}。` : "";
      done(`你已經加入了（${data.name}）`, `${al}可以直接回群組記帳。`);
      if (data.family) {                    // 〔👪 幫家人或朋友加入〕（VM-06）：同一個 LIFF app 的家人朋友頁
        $("familyLink").href = data.family;
        $("familyLink").hidden = false;
      }
      return;
    }
    if (data.status === "inactive") {
      done(`你（${data.name}）被管理員停用了`, `要恢復請管理員在群組打：@機器人 成員啟用 ${data.name}`);
      return;
    }
    render();
  }
  main();
})();
