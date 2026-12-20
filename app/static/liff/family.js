/* 家人朋友網頁（LIFF，記帳表單同一個 LIFF app 的子路徑 /liff/add/family?t=…[&m=成員編號]；virtual-members §5.3 入口二、
 * §5.10；VM-06）。開頁 → POST /liff/api/family（LIFF ID token 驗身分；唯讀、不含 userId）。
 * - 還沒加入記帳 → 「先加入自己」＋連到加入頁。
 * - 新增：1–4 個名字（即時檢查規則、彼此不重複、跟已登記的名字與別名撞名）、之後全部分也算／只在指定時才算
 *   → liff.sendMessages 送「👪 代加入：小宇、小安｜全部分：是｜一起結算：否｜旅程碼 …」。
 * - 上次同行的人（上一趟、還沒加回；VM-10）：「上次有小宇、小安同行」＋勾選（預設全勾）→
 *   送「👪 加回上次同行的人：小宇（成員5）、小安（成員6）｜旅程碼 …」（伺服器跟〔加回…〕按鈕同一個函式重驗）。
 * - 我負責的人（管理員另外看得到沒有人負責的與其他人負責的）：點一個改名字、加／刪別名、切換全部分；可以一次改好幾個人，
 *   存一次 → 送「👪 修改家人朋友｜旅程碼 …」＋一人一行。
 * buildFamilyAdd／buildFamilyEdit／buildFamilyReadd 必須跟 app/liff.py 的 format_family_add／format_family_edit／
 * format_family_readd 產生完全相同的字串
 * （tests/test_vm_family_web.py 用 node 比對）；nameProblem 同 join.js（對應 members._bad_nickname／aliases._bad_alias）。
 * 規則以伺服器回的為準，最後由機器人照現況重驗。資料一律 textContent。 */
"use strict";

const FAMILY_PREFIX = "👪 代加入：";
const FAMILY_EDIT_PREFIX = "👪 修改家人朋友";
const FAMILY_READD_PREFIX = "👪 加回上次同行的人：";
const TRIP_WORD = "｜旅程碼 ";
const BAD_TEXT = /[｜：、\r\n]/;
const NAME_BAD = /[\s#@⟦⟧,，、;；:：|｜?？]|\p{Nd}/u;
const ALIAS_SEP = /[\s、,，/;；]+/;
const TR_RE = /^[0-9a-z]{1,16}$/;

function yes(flag) { return flag ? "是" : "否"; }

function cleanList(list, what) {
  const out = (list || []).map((n) => (n || "").trim()).filter(Boolean);
  if (out.some((n) => BAD_TEXT.test(n))) throw new Error(`${what}不能有 ｜ ： 、 或換行`);
  return out;
}

/* 一起結算第一期固定送「否」（伺服器也一律當否）。 */
function buildFamilyAdd(e) {
  const names = cleanList(e.names, "名字");
  if (!names.length) throw new Error("請填名字");
  if (!TR_RE.test(e.tr || "")) throw new Error("旅程碼不對，請重新打開家人朋友頁");
  return `${FAMILY_PREFIX}${names.join("、")}｜全部分：${yes(e.inDefault)}｜一起結算：否${TRIP_WORD}${e.tr}`;
}

/* e＝{tr, changes:[{id, name（開表單時的名字）, rename?, addAliases?, dropAliases?, inDefault?（null＝沒改）}]} */
function buildFamilyEdit(e) {
  if (!TR_RE.test(e.tr || "")) throw new Error("旅程碼不對，請重新打開家人朋友頁");
  const changes = e.changes || [];
  if (!changes.length) throw new Error("沒有要改的地方");
  if (changes.length > 12) throw new Error("一次最多改 12 個人");
  if (new Set(changes.map((c) => c.id)).size !== changes.length) throw new Error("同一個人寫了兩次");
  const lines = [FAMILY_EDIT_PREFIX + TRIP_WORD + e.tr];
  for (const c of changes) {
    const name = (c.name || "").trim();
    if (!name || BAD_TEXT.test(name) || !Number.isInteger(c.id) || c.id <= 0 || c.id >= 1e9) {
      throw new Error("名字或成員編號不對，請重新打開家人朋友頁");
    }
    const parts = [`${name}（成員${c.id}）`];
    if (c.rename !== undefined && c.rename !== null) {
      const n = cleanList([c.rename], "名字");
      if (!n.length) throw new Error("新名字不能是空的");
      parts.push(`改名：${n[0]}`);
    }
    const add = cleanList(c.addAliases, "別名");
    if (add.length) parts.push(`加別名：${add.join("、")}`);
    const drop = cleanList(c.dropAliases, "別名");
    if (drop.length) parts.push(`刪別名：${drop.join("、")}`);
    if (c.inDefault !== undefined && c.inDefault !== null) parts.push(`全部分：${yes(c.inDefault)}`);
    if (parts.length === 1) throw new Error(`${name}沒有要改的地方`);
    lines.push(parts.join("｜"));
  }
  return lines.join("\n");
}

/* e＝{tr, people:[{id, name（開頁時的名字）}]} */
function buildFamilyReadd(e) {
  if (!TR_RE.test(e.tr || "")) throw new Error("旅程碼不對，請重新打開家人朋友頁");
  const people = e.people || [];
  if (!people.length) throw new Error("請勾要加回的人");
  if (people.length > 12) throw new Error("一次最多加回 12 位");
  if (new Set(people.map((p) => p.id)).size !== people.length) throw new Error("同一個人寫了兩次");
  const parts = people.map((p) => {
    const name = (p.name || "").trim();
    if (!name || BAD_TEXT.test(name) || /[（）]/.test(name) || !Number.isInteger(p.id) || p.id <= 0 || p.id >= 1e9) {
      throw new Error("名字或成員編號不對，請重新打開家人朋友頁");
    }
    return `${name}（成員${p.id}）`;
  });
  return FAMILY_READD_PREFIX + parts.join("、") + TRIP_WORD + e.tr;
}

/* 加回按鈕的字：全勾（2 位以上）→「兩位都加回」「3 位都加回」；勾 1 位 →「加回小宇」；勾一部分 →「加回勾的 2 位」 */
function readdLabel(picked, total) {
  if (!picked.length) return "請勾要加回的人";
  if (picked.length === 1) return `加回${picked[0]}`;
  if (picked.length === total) return picked.length === 2 ? "兩位都加回" : `${picked.length} 位都加回`;
  return `加回勾的 ${picked.length} 位`;
}

function clean(s) { return (s || "").normalize("NFKC").split(/\s+/).filter(Boolean).join(" "); }

/* 近似伺服器的 casefold（JS 沒有）：先轉大寫再轉小寫 */
function norm(s) { return (s || "").normalize("NFKC").trim().toUpperCase().toLowerCase(); }

/* 名字（或別名）哪裡不行；可以 → ""。rules：伺服器回的 {maxName, reserved, currency}。同 join.js。 */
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

/* 誰已經用了這個名字或別名（不算 selfId 自己的）→ 名字；沒有 → "" */
function takenBy(name, data, selfId) {
  const n = norm(name);
  const hit = (data.taken || []).find(([t, id]) => id !== selfId && norm(t) === n);
  if (!hit) return "";
  const owner = (data.taken || []).find(([, id]) => id === hit[1]);
  return owner ? owner[0] : hit[0];
}

/* 新增：rawNames＝每一格的字。回 {names, errors（每格一個字串）, error（整體）}。空格略過。 */
function checkAdd(rawNames, data) {
  const rules = data.rules;
  const names = [];
  const errors = rawNames.map(() => "");
  const seen = new Map();
  rawNames.forEach((raw, i) => {
    const name = clean(raw);
    if (!name) return;
    let p = nameProblem(name, rules, false);
    if (!p && seen.has(norm(name))) p = `「${name}」寫了兩次`;
    if (!p) {
      const who = takenBy(name, data, null);
      if (who) p = norm(who) === norm(name) ? `名單上已經有「${who}」了，請換一個（例：阿明的${name}）`
        : `「${name}」已經是 ${who} 的別名，請換一個`;
    }
    seen.set(norm(name), i);
    errors[i] = p;
    names.push(name);
  });
  let error = "";
  if (!names.length) error = "請填名字";
  else if (names.length > rules.maxBatch) error = `一次最多加 ${rules.maxBatch} 個人`;
  else if (data.activeCount + names.length > rules.maxMembers) {
    error = data.activeCount >= rules.maxMembers ? `已有 ${data.activeCount} 人，不能再加`
      : `已有 ${data.activeCount} 人，再加 ${names.length} 位會超過 ${rules.maxMembers} 人`;
  }
  return { names, errors, error };
}

/* 一個人改了什麼 → buildFamilyEdit 的 change；沒改 → null。edit＝{name, aliases（改完的整份）, inDefault}。
 * 名字欄跟原本不同就算有改（含清空：rename＝""，讓整體驗證擋住送出，不會被默默跳過）。 */
function diffPerson(p, edit) {
  const name = clean(edit.name);
  const now = (edit.aliases || []).map(clean).filter(Boolean);
  const had = new Set(p.aliases.map(norm));
  const keep = new Set(now.map(norm));
  const c = { id: p.id, name: p.name, rename: null, addAliases: [], dropAliases: [], inDefault: null };
  if (name !== p.name) c.rename = name;
  c.addAliases = now.filter((a, i) => !had.has(norm(a)) && now.findIndex((x) => norm(x) === norm(a)) === i);
  c.dropAliases = p.aliases.filter((a) => !keep.has(norm(a)));
  if (!!edit.inDefault !== !!p.inDefault) c.inDefault = !!edit.inDefault;
  return c.rename !== null || c.addAliases.length || c.dropAliases.length || c.inDefault !== null ? c : null;
}

/* 一個人的設定有沒有問題（即時提示；機器人送出時再照現況驗一次）→ 錯誤字串；可以 → "" */
function checkPerson(p, edit, data) {
  const rules = data.rules;
  const name = clean(edit.name);
  const np = nameProblem(name, rules, false);
  if (np) return np;
  if (name !== p.name) {
    const who = takenBy(name, data, p.id);
    if (who) return norm(who) === norm(name) ? `名單上已經有「${who}」了，請換一個名字` : `「${name}」已經是 ${who} 的別名`;
  }
  const seen = new Set([norm(name)]);
  let count = 0;
  for (const a of (edit.aliases || []).map(clean).filter(Boolean)) {
    if (seen.has(norm(a))) continue;
    const ap = nameProblem(a, rules, true);
    if (ap) return ap;
    const who = takenBy(a, data, p.id);
    if (who) return `別名「${a}」已經是 ${who} 的名字或別名`;
    seen.add(norm(a));
    count += 1;
  }
  if (count > rules.maxAliases) return `別名最多 ${rules.maxAliases} 個`;
  return "";
}

/* 一次改好幾個人：「全部分」會不會超過上限（只算啟用中的人） */
function defaultAfter(changes, data) {
  let n = data.defaultCount;
  for (const c of changes) {
    const p = data.people.find((x) => x.id === c.id);
    if (p && p.active && c.inDefault !== null) n += c.inDefault ? 1 : -1;
  }
  return n;
}

/* 切換正在改的人：「加別名」輸入框還沒按〔加別名〕的字，每個人分開保存（不會加到下一個人身上）。
 * edits＝Map(成員編號 → edit)；fromId＝原本那位（沒有 → null）；typed＝輸入框現在的字。回傳輸入框要顯示的字（toId 的草稿）。 */
function switchAliasDraft(edits, fromId, toId, typed) {
  if (fromId !== null && fromId !== undefined && edits.has(fromId)) edits.get(fromId).aliasDraft = typed || "";
  const to = edits.get(toId);
  return (to && to.aliasDraft) || "";
}

if (typeof module !== "undefined") {
  module.exports = { buildFamilyAdd, buildFamilyEdit, buildFamilyReadd, readdLabel, nameProblem, checkAdd, diffPerson,
    checkPerson, defaultAfter, switchAliasDraft };
}

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  let data = null;
  const edits = new Map();          // 成員編號 → {name, aliases, inDefault}（有打開過的人）
  let current = null;               // 正在改的人

  function status(text) {
    $("status").textContent = text;
    $("status").hidden = false;
    $("main").hidden = true;
  }

  function param(name) {
    const q = new URLSearchParams(location.search);
    if (q.get(name)) return q.get(name);
    const state = q.get("liff.state");
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get(name) : null;
  }

  // ---- 新增 ----

  function nameInputs() { return Array.from(document.querySelectorAll("#nameRows input")); }

  function addRow(value) {
    if (nameInputs().length >= data.rules.maxBatch) return;
    const row = el("div", "namerow");
    const input = el("input");
    input.type = "text";
    input.autocomplete = "off";
    input.placeholder = nameInputs().length ? "再一位（選填）" : "例：小宇";
    input.value = value || "";
    input.addEventListener("input", refreshAdd);
    const err = el("p", "error");
    row.append(input, err);
    $("nameRows").append(row);
    $("moreName").hidden = nameInputs().length >= data.rules.maxBatch;
  }

  function refreshAdd() {
    const inputs = nameInputs();
    const r = checkAdd(inputs.map((i) => i.value), data);
    inputs.forEach((input, i) => {
      input.classList.toggle("bad", !!r.errors[i]);
      input.nextSibling.textContent = r.errors[i];
    });
    const touched = inputs.some((i) => clean(i.value));
    $("addErr").textContent = touched ? r.error : "";
    const ok = !r.error && !r.errors.some(Boolean);
    let text = "";
    if (ok) {
      try { text = buildFamilyAdd({ names: r.names, inDefault: $("inAll").checked, tr: data.tr }); } catch (e) { text = ""; }
    }
    $("addPreview").textContent = text || "（填好名字後會顯示）";
    $("addSubmit").disabled = !text;
    $("addSubmit").textContent = r.names.length > 1 && ok ? `送出，加入這 ${r.names.length} 位` : "送出，加入";
    return text;
  }

  // ---- 上次同行的人（VM-10）----

  function renderLast() {
    const last = data.lastTrip || [];
    $("lastCard").hidden = !last.length;
    if (!last.length) return;
    const box = $("lastList");
    box.textContent = "";
    for (const p of last) {
      const row = el("label", "radio");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.dataset.id = String(p.id);
      const taken = takenBy(p.name, data, null);
      cb.checked = !taken;                       // 名字已經被別人用了：預設不勾（送出也會被跳過）
      cb.addEventListener("change", refreshLast);
      const note = taken ? "名單上已經有同名的人，不能加回" : (p.inDefault ? "之後全部分也算" : "只在指定時才算");
      row.append(cb, el("span", "pname", p.name), el("span", "pnote", note));
      box.append(row);
    }
    const names = last.map((p) => p.name).join("、");
    $("lastHint").textContent = `上次有${names}同行。加回的人由你負責（幫${last.length > 1 ? "他們" : last[0].name}處理帳款，不代表替${last.length > 1 ? "他們" : last[0].name}付錢），名字、別名、「全部分」設定跟上次一樣。` + (last.length > 1 ? "也可以只勾幾位。" : "");
    $("lastSubmit").addEventListener("click", () => send(refreshLast(), $("lastSubmit")));
    refreshLast();
  }

  function refreshLast() {
    const last = data.lastTrip || [];
    const ids = Array.from(document.querySelectorAll("#lastList input")).filter((c) => c.checked).map((c) => Number(c.dataset.id));
    const picked = last.filter((p) => ids.includes(p.id));
    let error = "";
    // 名字被用掉的、同一批裡重複的名字，伺服器都會跳過（readd.readd）→ 不算人數
    const seen = new Set();
    const usable = picked.filter((p) => !takenBy(p.name, data, null) && !seen.has(norm(p.name)) && seen.add(norm(p.name)));
    if (usable.length && data.activeCount + usable.length > data.rules.maxMembers) {
      error = `已有 ${data.activeCount} 人，再加回 ${usable.length} 位會超過 ${data.rules.maxMembers} 人`;
    }
    let text = "";
    if (!error && picked.length) {
      try { text = buildFamilyReadd({ tr: data.tr, people: picked.map((p) => ({ id: p.id, name: p.name })) }); }
      catch (e) { error = e.message; }
    }
    $("lastErr").textContent = error;
    $("lastPreview").textContent = text || "（勾好之後會顯示）";
    $("lastSubmit").disabled = !text;
    $("lastSubmit").textContent = readdLabel(picked.map((p) => p.name), last.length);
    return text;
  }

  // ---- 我負責的人 ----

  function editOf(p) { return edits.get(p.id) || { name: p.name, aliases: p.aliases.slice(), inDefault: p.inDefault }; }

  function changes() {
    const out = [];
    for (const p of data.people) {
      const e = edits.get(p.id);
      const c = e ? diffPerson(p, e) : null;
      if (c) out.push(c);
    }
    return out;
  }

  function renderList() {
    const groups = data.admin
      ? [["我負責的人", (p) => p.mine], ["沒有人負責", (p) => !p.caretaker], ["其他人負責的", (p) => p.caretaker && !p.mine]]
      : [["我負責的人", () => true]];
    const box = $("people");
    box.textContent = "";
    for (const [title, pick] of groups) {
      const list = data.people.filter(pick);
      if (!list.length) continue;
      box.append(el("h3", "", title));
      for (const p of list) {
        const e = editOf(p);
        const row = el("button", "person" + (current && current.id === p.id ? " open" : ""));
        row.type = "button";
        const changed = !!(edits.get(p.id) && diffPerson(p, edits.get(p.id)));
        const problem = changed ? checkPerson(p, e, data) : "";
        row.append(el("span", "pname", clean(e.name) || p.name));
        const bits = [e.inDefault ? "全部分：算" : "全部分：不算"];
        if (!p.mine && p.caretaker) bits.push(`${p.caretaker}負責`);
        if (!p.active) bits.push("停用");
        if (changed) bits.push(problem ? `⚠ ${problem}` : "已修改，還沒存");
        row.append(el("span", "pnote" + (changed ? " changed" : ""), bits.join("｜")));
        row.addEventListener("click", () => openPerson(p));
        box.append(row);
      }
    }
    if (!data.people.length) box.append(el("p", "hint", "你目前沒有負責任何人。用上面的「幫家人或朋友加入」加了之後，就會出現在這裡。"));
  }

  function openPerson(p) {
    if (!edits.has(p.id)) edits.set(p.id, editOf(p));
    $("edAlias").value = switchAliasDraft(edits, current ? current.id : null, p.id, $("edAlias").value);
    current = p;
    const e = edits.get(p.id);
    $("editor").hidden = false;
    $("edName").value = e.name;
    $("edInAll").checked = !!e.inDefault;
    $("edTitle").textContent = `改${p.name}的設定`;
    $("edAllLabel").textContent = `之後「全部分」也算${p.name}`;
    renderAliases();
    renderList();
    refreshEdit();
    $("editor").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function renderAliases() {
    const e = edits.get(current.id);
    const box = $("edAliases");
    box.textContent = "";
    e.aliases.forEach((a, i) => {
      const chip = el("span", "chip", a);
      const x = el("button", "x", "✕");
      x.type = "button";
      x.setAttribute("aria-label", `刪掉別名 ${a}`);
      x.addEventListener("click", () => { e.aliases.splice(i, 1); renderAliases(); refreshEdit(); });
      chip.append(x);
      box.append(chip);
    });
    if (!e.aliases.length) box.append(el("span", "hint", "還沒有別名"));
  }

  function addAlias() {
    const e = edits.get(current.id);
    for (const a of clean($("edAlias").value).split(ALIAS_SEP).filter(Boolean)) {
      if (!e.aliases.some((x) => norm(x) === norm(a)) && norm(a) !== norm(e.name)) e.aliases.push(a);
    }
    $("edAlias").value = "";
    e.aliasDraft = "";
    renderAliases();
    refreshEdit();
  }

  function refreshEdit() {
    if (current) {
      const e = edits.get(current.id);
      e.name = $("edName").value;
      e.inDefault = $("edInAll").checked;
      const err = checkPerson(current, e, data);
      $("edErr").textContent = err;
      $("edName").classList.toggle("bad", !!err && !!nameProblem(e.name, data.rules, false));
    }
    const list = changes();
    let error = "";
    for (const p of data.people) {
      const e = edits.get(p.id);
      if (e && diffPerson(p, e) && checkPerson(p, e, data)) { error = `${p.name}：${checkPerson(p, e, data)}`; break; }
    }
    const names = list.map((c) => clean(c.rename || "") || data.people.find((p) => p.id === c.id).name);
    if (!error && new Set(names.map(norm)).size !== names.length) error = "兩個人不能改成同一個名字";
    const after = defaultAfter(list, data);
    if (!error && after > data.rules.maxMembers && after > data.defaultCount) {
      error = `「全部分」最多 ${data.rules.maxMembers} 人（這樣會變成 ${after} 人）`;
    }
    $("editErr").textContent = error;
    let text = "";
    if (!error && list.length) {
      try { text = buildFamilyEdit({ tr: data.tr, changes: list }); } catch (e) { error = e.message; }
    }
    if (error) $("editErr").textContent = error;
    $("editPreview").textContent = text || "（改好之後會顯示）";
    $("editSubmit").disabled = !text;
    $("editSubmit").textContent = list.length > 1 ? `儲存修改（${list.length} 個人）` : "儲存修改";
    renderListSoon();
    return text;
  }

  let listTimer = null;
  function renderListSoon() { clearTimeout(listTimer); listTimer = setTimeout(renderList, 150); }

  // ---- 送出 ----

  function fallback(text, reason) {
    $("main").hidden = true;
    $("fallbackReason").textContent = reason || "";
    $("fallbackText").value = text;
    $("fallback").hidden = false;
  }

  async function send(text, button) {
    if (!text) return;
    const ctx = liff.getContext();
    if (!liff.isInClient() || !ctx || ctx.type !== "group") {
      fallback(text, "這裡不能直接幫你送（不是在 LINE 群組裡開的）。");
      return;
    }
    button.disabled = true;
    button.textContent = "送出中…";
    try {
      await liff.sendMessages([{ type: "text", text }]);
      liff.closeWindow();
    } catch (e) {
      fallback(text, "直接送出失敗" + (e && e.message ? `（${e.message}）` : "") + "。");
    }
  }

  function render() {
    $("status").hidden = true;
    $("main").hidden = false;
    addRow("");
    $("moreName").addEventListener("click", () => { addRow(""); refreshAdd(); });
    $("inAll").addEventListener("change", refreshAdd);
    $("inNamed").addEventListener("change", refreshAdd);
    $("addSubmit").addEventListener("click", () => send(refreshAdd(), $("addSubmit")));
    ["edName"].forEach((id) => $(id).addEventListener("input", refreshEdit));
    $("edInAll").addEventListener("change", refreshEdit);
    $("edAliasAdd").addEventListener("click", addAlias);
    $("edAlias").addEventListener("input", () => { if (current) edits.get(current.id).aliasDraft = $("edAlias").value; });
    $("edAlias").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); addAlias(); } });
    $("edClose").addEventListener("click", () => { current = null; $("editor").hidden = true; renderList(); });
    $("editSubmit").addEventListener("click", () => send(refreshEdit(), $("editSubmit")));
    $("editTitle").textContent = data.admin ? "改家人朋友的設定" : "我負責的人";
    $("editHint").textContent = data.admin
      ? "你是管理員：自己負責的、沒有人負責的、別人負責的都可以改。點一個人改名字、別名、算不算進「全部分」，可以改好幾個人再一起存。"
      : "點一個人改名字、別名、算不算進「全部分」，可以改好幾個人再一起存。";
    renderLast();
    renderList();
    refreshAdd();
    refreshEdit();
    if (data.focus) {
      const p = data.people.find((x) => x.id === data.focus);
      if (p) openPerson(p);
    } else if (data.focusDenied) {
      $("editErr").textContent = "這個人的設定只有負責的人或管理員可以改。";
    }
  }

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
      status("網頁初始化失敗，請回群組重新按〔👪 幫家人或朋友加入〕。"); return;
    }
    if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
    const t = param("t");
    if (!t) { status("連結不完整，請回群組重新按〔👪 幫家人或朋友加入〕。"); return; }
    const m = param("m");
    let res, body;
    try {
      res = await fetch("/liff/api/family", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.assign({ t, idToken: liff.getIDToken() }, m && /^\d{1,9}$/.test(m) ? { m: Number(m) } : {})),
      });
      body = await res.json();
    } catch (e) { status("連不上記帳機器人，請稍後再試。"); return; }
    if (!res.ok) { status(body.error || "無法開啟家人朋友頁"); return; }
    data = body;
    if (data.status === "new") {
      $("status").hidden = true;
      $("joinFirst").hidden = false;
      $("joinLink").href = data.join;
      return;
    }
    if (data.status === "inactive") {
      status(`你（${data.name}）被管理員停用了，不能幫別人加入或改設定。\n要恢復請管理員在群組打：@機器人 成員啟用 ${data.name}`);
      return;
    }
    render();
  }
  main();
})();
