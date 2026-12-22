/* 設定網頁（LIFF，記帳表單同一個 LIFF app 的子路徑 /liff/add/setup?t=…；2026-12-16）。
 * 開頁 → POST /liff/api/setup（LIFF ID token 驗身分）→ 沒權限：只說「只有管理員能設定」；
 * 有權限 → 國家、出發／回程日（可不填＝還沒確定）、人數（預填目前設定），前端即時檢查（規則以伺服器回的為準，
 * 最後由機器人用發訊者身分再檢查一次）→ liff.sendMessages 以本人名義在群組送出
 * 「⚙️ 設定：國家 馬來西亞｜出發 2027-01-10｜回程 2027-01-18｜人數 4｜結算 TWD｜群組碼 K7Q2」→ 關頁。
 * 國家、結算幣別用下拉（多幣別 §5.6）；每個國家有自己的「今天」（countries[].today），日期依選的國家檢查。
 * 修改時只帶有變的欄位（setupEntry）；沒有變動 → 不給送。群組碼由開頁 API 給（機器人比對群組，貼錯群組不套用）。
 * 修改時多兩項（settings-cleanup §2）：⑤ 結算後 @、⑥ 共同管理員（data.coAdmins 只有管理員本人才有；
 * 送出只寫這次加誰、移除誰）。第一次設定不出現。
 * buildSetup 必須跟 app/liff.py 的 format_setup 產生完全相同的字串；checkSetup 對應 app/commands/liff_setup.py
 * 的檢查（tests/test_liff_setup.py 用 node 比對）。資料一律 textContent。 */
"use strict";

const SETUP_PREFIX = "⚙️ 設定：";
const UNDECIDED = "未定";
const SETUP_CODE = "群組碼 ";
const ISO = /^\d{4}-\d{2}-\d{2}$/;
const BAD_TEXT = /[｜：、\r\n]/;
const SETTLE_ORIGINAL = "原幣分開";
const PERSON = /^[^｜：、()（）\r\n]+\([1-9][0-9]{0,8}\)$/;

function buildSetup(e) {
  const parts = [];
  if (e.country != null) {
    const country = e.country.trim();
    if (!country || BAD_TEXT.test(country)) throw new Error("請選國家");
    parts.push(`國家 ${country}`);
  }
  if (e.dates) {
    [e.start, e.end].forEach((d) => { if (d && !ISO.test(d)) throw new Error("日期格式不對"); });
    parts.push(`出發 ${e.start || UNDECIDED}`, `回程 ${e.end || UNDECIDED}`);
  }
  if (e.members != null) {
    if (!Number.isInteger(e.members) || e.members <= 0 || e.members >= 100) throw new Error("人數不對");
    parts.push(`人數 ${e.members}`);
  }
  if (e.settle != null) {
    if (e.settle !== "original" && !/^[A-Z]{3}$/.test(e.settle)) throw new Error("結算幣別不對");
    parts.push(`結算 ${e.settle === "original" ? SETTLE_ORIGINAL : e.settle}`);
  }
  if (e.mentions != null) parts.push(`結算後@ ${e.mentions ? "開" : "關"}`);
  const add = e.addAdmins || [], remove = e.removeAdmins || [];
  [["加", add], ["移除", remove]].forEach(([word, people]) => {
    const texts = people.map((p) => `${p.msgName}(${p.id})`);
    if (!texts.every((t) => PERSON.test(t))) throw new Error("共同管理員不對");
    if (texts.length) parts.push(`${word}共同管理員 ${texts.join("、")}`);
  });
  const ids = add.concat(remove).map((p) => p.id);
  if (new Set(ids).size !== ids.length) throw new Error("共同管理員裡同一個人出現兩次");
  if (!parts.length) throw new Error("設定沒有變動");
  if (!/^[A-Z2-7]{4}$/.test(e.code || "")) throw new Error("群組碼不對，請回群組重新開啟");
  return SETUP_PREFIX + parts.concat([SETUP_CODE + e.code]).join("｜");
}

/* 要送的內容：第一次設定帶全部；修改只帶跟開頁時（data.current）不同的欄位（日期出發＋回程一起）。
 * f＝{country（代碼）, start, end, members, settle, mentions, coAdmins（勾選的 member_id）}。
 * 回 buildSetup 的參數（沒有任何變動 → 只有 code）。mentions、coAdmins 第一次設定不帶。
 * settle 是 undefined（舊資料沒有這欄）→ 不帶。 */
function setupEntry(f, data) {
  const cur = data.current || {};
  const c = data.countries.find((x) => x.code === f.country);
  const e = { code: data.groupCode };
  const start = f.start || null, end = f.end || null;
  if (data.firstTime || f.country !== cur.country) e.country = c ? c.name : "";
  if (data.firstTime || start !== (cur.start || null) || end !== (cur.end || null)) {
    e.dates = true; e.start = start; e.end = end;
  }
  if (data.firstTime || f.members !== cur.members) e.members = f.members;
  if (f.settle != null && (data.firstTime || f.settle !== cur.settle)) e.settle = f.settle;
  if (!data.firstTime && f.mentions != null && f.mentions !== cur.mentions) e.mentions = f.mentions;
  if (!data.firstTime && f.coAdmins && data.coAdmins) {
    e.addAdmins = data.coAdmins.filter((p) => !p.on && f.coAdmins.includes(p.id));
    e.removeAdmins = data.coAdmins.filter((p) => p.on && !f.coAdmins.includes(p.id));
  }
  return e;
}

/* YYYY-MM-DD ± 天數（用 UTC 算，不受手機時區影響） */
function addDays(iso, days) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
}

/* 整張表檢查：f＝{country（代碼）, start, end, members}；回 {countryErr, dateErr, membersErr}（空字串＝可以）。
 * 規則同機器人：出發日有改才檢查「30 天前～一年內」；回程日不能早於出發日、旅程最長 90 天；
 * 回程日有改才檢查「最早 14 天前」；人數 2–12 且不少於「全部分」的人數。 */
function todayFor(country, data) {
  const c = data.countries.find((x) => x.code === country);
  return (c && c.today) || data.rules.today;
}

function checkSetup(f, data) {
  const r = Object.assign({}, data.rules, { today: todayFor(f.country, data) }), cur = data.current || {};
  const out = { countryErr: "", dateErr: "", membersErr: "" };
  if (!data.countries.some((c) => c.code === f.country)) out.countryErr = "請選國家";
  const start = f.start || null, end = f.end || null;
  if (end && !start) out.dateErr = "⚠ 有回程日就要先填出發日";
  else if (start && start !== cur.start
           && (start < addDays(r.today, -r.startPastDays) || start > addDays(r.today, r.startFutureDays))) {
    out.dateErr = `⚠ ${start} 不行：出發日要在 ${r.startPastDays} 天前到一年內`;
  } else if (end && end < start) {
    out.dateErr = `⚠ 回程日不能早於出發日 ${start}`;
  } else if (end && (end > addDays(start, r.maxTripDays) || (end !== cur.end && end < addDays(r.today, -r.endPastDays)))) {
    out.dateErr = `⚠ ${end} 不行：旅程最長 ${r.maxTripDays} 天，回程日最早 ${r.endPastDays} 天前`;
  }
  if (!Number.isInteger(f.members) || f.members < r.minMembers || f.members > r.maxMembers) {
    out.membersErr = `⚠ 人數要在 ${r.minMembers}–${r.maxMembers} 人`;
  } else if (f.members < r.registered) {
    // 同 app/setup.py members_error（registered＝預設名單人數，算進全部分的人）
    out.membersErr = `⚠ 「全部分」已經有 ${r.registered} 人，人數不能設成 ${f.members}；要先停用成員，或把人切出全部分（@我 成員 名字）`;
  }
  return out;
}

if (typeof module !== "undefined") module.exports = { buildSetup, checkSetup, setupEntry, addDays, todayFor };

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  let data = null;
  const form = { country: null, start: null, end: null, members: null, settle: undefined, mentions: undefined,
                 coAdmins: undefined };

  function status(text) {
    $("status").textContent = text;
    $("status").hidden = false;
    $("form").hidden = true;
    $("bar").hidden = true;
  }

  function param(name) {
    const q = new URLSearchParams(location.search);
    if (q.get(name)) return q.get(name);
    const state = q.get("liff.state");
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get(name) : null;
  }

  function choice(box, label, pressed, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.setAttribute("aria-pressed", pressed ? "true" : "false");
    b.addEventListener("click", onClick);
    box.appendChild(b);
    return b;
  }

  function option(sel, value, label) {
    const o = document.createElement("option");
    o.value = value;
    o.textContent = label;
    sel.appendChild(o);
    return o;
  }

  /* ⑥ 的一列：整列可點的勾選（名字可能很長，一律 textContent） */
  function person(box, p) {
    const row = document.createElement("label"), input = document.createElement("input");
    const name = document.createElement("span");
    row.className = "person";
    input.type = "checkbox";
    input.checked = p.on;
    name.textContent = p.name;
    input.addEventListener("change", () => {
      form.coAdmins = form.coAdmins.filter((id) => id !== p.id).concat(input.checked ? [p.id] : []);
      refresh();
    });
    row.append(input, name);
    box.appendChild(row);
  }

  function press(box, btn) {
    box.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", x === btn ? "true" : "false"));
  }

  function refresh() {
    const undecided = $("undecided").checked;
    $("start").disabled = $("end").disabled = undecided;
    form.start = undecided ? null : ($("start").value || null);
    form.end = undecided ? null : ($("end").value || null);
    const today = todayFor(form.country, data);
    $("start").min = addDays(today, -data.rules.startPastDays);
    $("start").max = addDays(today, data.rules.startFutureDays);
    if (form.start) $("end").min = form.start;
    const r = checkSetup(form, data);
    $("countryErr").textContent = r.countryErr && form.country ? r.countryErr : "";
    $("dateErr").textContent = r.dateErr;
    $("membersErr").textContent = r.membersErr;
    $("start").classList.toggle("bad", !!r.dateErr && !!form.start);
    $("end").classList.toggle("bad", !!r.dateErr && !!form.end);
    let text = "", why = "（填好後會顯示）";
    const ok = !(r.countryErr || r.dateErr || r.membersErr);
    if (ok) {
      try { text = buildSetup(setupEntry(form, data)); }
      catch (e) { text = ""; why = `（${e.message}）`; }
    }
    $("preview").textContent = text || why;
    $("submit").disabled = !text;
    return text || null;
  }

  function render() {
    if (data.datesHint && $("datesHint")) $("datesHint").textContent = data.datesHint;
    const r = data.rules, cur = data.current;
    $("title").textContent = data.firstTime ? "⚙️ 第一次設定" : "⚙️ 修改設定";
    form.country = cur.country;
    form.members = cur.members;
    const csel = $("country");
    const hint = () => {
      const c = data.countries.find((x) => x.code === form.country);
      $("countryHint").textContent = c
        ? `新記帳沒寫幣別就當 ${c.currencyName || c.currency}（${c.currency}）；「今天」照當地時間。其他幣別照樣可以記。`
        : "預設幣別、時區跟著國家走；其他幣別照樣可以記。";
    };
    if (!cur.country) option(csel, "", "請選國家");
    data.countries.forEach((c) => option(csel, c.code, `${c.flag} ${c.name}`));
    csel.value = cur.country || "";
    csel.addEventListener("change", () => { form.country = csel.value || null; hint(); refresh(); });
    hint();
    const ssel = $("settle");
    if (data.settleOptions && data.settleOptions.length) {
      data.settleOptions.forEach((o) => option(ssel, o.value, o.label));
      form.settle = cur.settle || data.settleOptions[0].value;
      if (!data.settleOptions.some((o) => o.value === form.settle)) option(ssel, form.settle, form.settle);
      ssel.value = form.settle;
      ssel.addEventListener("change", () => { form.settle = ssel.value; refresh(); });
    } else {
      $("settleCard").hidden = true;
    }
    if (!data.firstTime && typeof cur.mentions === "boolean") {
      form.mentions = $("mentions").checked = cur.mentions;
      $("mentions").addEventListener("change", () => { form.mentions = $("mentions").checked; refresh(); });
      $("mentionsCard").hidden = false;
    }
    if (!data.firstTime && data.coAdmins) {
      form.coAdmins = data.coAdmins.filter((p) => p.on).map((p) => p.id);
      data.coAdmins.forEach((p) => person($("coAdmins"), p));
      if (!data.coAdmins.length) $("coAdminsHint").textContent = "還沒有其他人加入";
      $("coAdminsCard").hidden = false;
    }
    $("start").value = cur.start || "";
    $("end").value = cur.end || "";
    $("undecided").checked = !data.firstTime && !cur.start && !cur.end;
    const mbox = $("members");
    for (let n = r.minMembers; n <= r.maxMembers; n++) {
      const b = choice(mbox, String(n), n === cur.members, () => { form.members = n; press(mbox, b); refresh(); });
      if (n < r.registered) b.disabled = true;
    }
    $("membersHint").textContent = r.registered
      ? `目前「全部分」有 ${r.registered} 人；人數不能少於這個數字。` : "人到齊（「全部分」的人數＝這個數字）會自動確認名單。";
    ["start", "end"].forEach((id) => { $(id).addEventListener("input", refresh); $(id).addEventListener("change", refresh); });
    $("undecided").addEventListener("change", refresh);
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
      status("網頁初始化失敗，請回群組重新按〔⚙️ 開始設定〕。"); return;
    }
    if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
    const t = param("t");
    if (!t) { status("連結不完整，請回群組 @機器人 設定 重新開啟。"); return; }
    let res, body;
    try {
      res = await fetch("/liff/api/setup", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ t, idToken: liff.getIDToken() }),
      });
      body = await res.json();
    } catch (e) { status("連不上記帳機器人，請稍後再試。"); return; }
    if (!res.ok) { status(body.error || "無法開啟設定網頁"); return; }
    data = body;
    if (!data.canEdit) {
      status("只有管理員或共同管理員能設定。\n管理員設定好，我會把結果貼在群組裡。");
      return;
    }
    render();
  }
  main();
})();
