/* LIFF 記帳表單。送出＝用使用者名義在群組發固定格式文字；機器人照格式記帳。
 * 網址多帶 e=編號（記帳卡〔✏️ 修改〕）＝修改模式：預填這筆帳，送出「✏️ 修改 #N：…」。
 * buildMessage／buildEdit 必須跟 app/liff.py 的 format_message／format_edit 產生完全相同的字串
 * （tests/test_liff.py 會用 node 比對）。
 * 分攤者一律送實際勾的名字：網頁不送「分：全部」（表單打開後名單可能變了；伺服器仍認得手打的「全部」）。
 * initialPicked／quickPicks／compose 不碰畫面，tests/test_vm_form_and_model_roster.py 用 node 測。 */
"use strict";

const PREFIX = "📝 記帳：";
const EDIT_PREFIX = "✏️ 修改 #";
const KEEP = "不變";
const BAD_TEXT = /[｜：、\r\n]/;

function body(e, keepSplit) {
  const names = [e.payer].concat(keepSplit ? [] : (e.splitters || []));
  if (names.some((n) => !n || BAD_TEXT.test(n))) throw new Error("成員名字含有 ｜ ： 、 或換行，不能用表單記帳");
  if (!keepSplit && !(e.splitters && e.splitters.length)) throw new Error("至少要有一位分攤者");
  const desc = (e.description || "").split(/\s+/).filter(Boolean).join(" ");
  if (BAD_TEXT.test(desc) || desc.length > 40) throw new Error("名目不能有 ｜ ： 、，最多 40 字");
  const split = keepSplit ? KEEP : e.splitters.join("、");
  return (desc ? desc + " " : "") + e.amount + " " + e.currency +
    "｜付：" + e.payer + "｜分：" + split + "｜日期：" + e.date;
}

function buildMessage(e) { return PREFIX + body(e, false); }

function buildEdit(e) {
  if (e.tr && !/^[0-9a-z]{1,16}$/.test(e.tr)) throw new Error("旅程碼不對，請重新按〔✏️ 修改〕");
  return EDIT_PREFIX + e.seq + "：" + body(e, !!e.keepSplit) + (e.tr ? "｜旅程碼 " + e.tr : "");
}

/* 一開始勾誰（成員編號）：新帳＝預設名單（「全部分」的人）；修改舊帳＝那筆原本的分攤者。 */
function initialPicked(data) {
  return (data.edit ? data.edit.splitters : data.defaultIds).map(String);
}

/* 快速選擇。預設名單跟全部啟用成員不一樣 →〔平常 N 人〕〔全選 M 人〕；預設名單 0 人不出〔平常 N 人〕；
 * 兩個集合一樣（沒有「只在指定時才算」的人）→ 只有原本那顆〔全選〕。usual＝null 表示不出〔平常 N 人〕。 */
function quickPicks(data) {
  const usual = data.defaultIds.map(String);
  const same = usual.length === data.members.length;        // defaultIds 一定是 members 的子集
  return {
    usual: same || !usual.length ? null : usual,
    usualLabel: `平常 ${usual.length} 人`,
    allLabel: same ? "全選" : `全選 ${data.members.length} 人`,
  };
}

/* 表單上的值 → 要送出的固定格式訊息。f＝{amount, description, currency, payer（成員編號）, picked（勾的成員編號）, date}。
 * 填得不對就丟 Error（訊息直接顯示）。 */
function compose(data, f) {
  const ed = data.edit;
  const amount = f.amount.trim();
  if (!/^\d+(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0) throw new Error("金額要大於 0，最多兩位小數（不要逗號）");
  const name = (id) => {
    if (ed && String(ed.payer.id) === id) return ed.payer.name;     // 原付款人（可能已停用、不在名單上）
    return data.members.find((m) => String(m.id) === id).name;
  };
  const locked = !!(ed && ed.splitLocked);
  const picked = locked ? [] : f.picked.map(name);
  if (!locked && !picked.length) throw new Error("至少勾一位分攤者");
  if (picked.length > data.maxSplit) throw new Error(`每筆最多 ${data.maxSplit} 人平分`);
  if (!f.date) throw new Error("請選日期");
  const entry = {
    description: f.description, amount, currency: f.currency,
    payer: name(f.payer), splitters: picked, date: f.date,
  };
  return ed ? buildEdit(Object.assign(entry, { seq: ed.seq, keepSplit: locked, tr: ed.tr || null }))
    : buildMessage(entry);
}

if (typeof module !== "undefined") module.exports = { buildMessage, buildEdit, initialPicked, quickPicks, compose };

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  let data = null;
  let quick = null;

  function status(text) {
    $("status").textContent = text;
    $("status").hidden = false;
    $("form").hidden = true;
    $("bar").hidden = true;
  }

  function param(name) {
    const q = new URLSearchParams(location.search);
    if (q.get(name)) return q.get(name);
    const state = q.get("liff.state");          // 還沒被 liff.init 轉回原網址時
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get(name) : null;
  }

  function boxes() { return Array.from(document.querySelectorAll("#members input")); }

  function refreshToggle() {
    const all = boxes().every((b) => b.checked);
    $("toggleAll").textContent = all ? "全不選" : quick.allLabel;
    const n = boxes().filter((b) => b.checked).length;
    $("splitHint").textContent = n ? `${n} 人平分` : "至少勾一位";
  }

  function option(value, text) {
    const o = document.createElement("option");
    o.value = value; o.textContent = text;
    return o;
  }

  function render() {
    const names = data.currencyNames || {};
    data.currencies.forEach((c) => $("currency").append(option(c, names[c] ? c + " " + names[c] : c)));
    $("currency").value = data.defaultCurrency;
    const ed = data.edit;
    const picked = new Set(initialPicked(data));
    quick = quickPicks(data);
    if (quick.usual) { $("pickUsual").textContent = quick.usualLabel; $("pickUsual").hidden = false; }
    data.members.forEach((m) => {
      // 代加入的人：名字旁多一行說明（「阿明負責」）；選單的值是成員編號，送出時換回原本的名字
      $("payer").append(option(String(m.id), m.note ? `${m.name}（${m.note}）` : m.name));
      const lab = document.createElement("label");
      lab.className = "chk";
      const box = document.createElement("input");
      box.type = "checkbox"; box.value = String(m.id); box.checked = picked.has(String(m.id));
      box.addEventListener("change", refreshToggle);
      const who = document.createElement("span");
      who.textContent = m.name;
      if (m.note) {
        const note = document.createElement("small");
        note.textContent = m.note;
        who.append(note);
      }
      lab.append(box, who);
      $("members").append(lab);
    });
    $("payer").value = String(data.me);
    $("date").value = data.today;
    $("desc").maxLength = data.maxDescription;
    if (ed) {                                   // 修改模式：照這筆帳預填
      document.title = `修改 #${ed.seq}`;
      $("title").textContent = `✏️ 修改 #${ed.seq}`;
      $("submit").textContent = "送出修改";
      $("fallbackHint").textContent = "貼到群組送出就會修改這筆（不用 @ 機器人）。";
      $("amount").value = ed.amount;
      $("currency").value = ed.currency;
      $("desc").value = ed.description;
      if (ed.merchant) { $("merchant").textContent = `店家：${ed.merchant}`; $("merchant").hidden = false; }
      if (!data.members.some((m) => m.id === ed.payer.id)) $("payer").append(option(String(ed.payer.id), ed.payer.name));
      $("payer").value = String(ed.payer.id);
      $("date").value = ed.date;
      if (ed.splitLocked) {
        $("splitCard").hidden = true;
        $("splitLockedNote").textContent = ed.splitNote;
        $("splitLocked").hidden = false;
      }
    }
    refreshToggle();
    $("status").hidden = true;
    $("form").hidden = false;
    $("bar").hidden = false;
  }

  function collect() {
    return compose(data, {
      amount: $("amount").value, description: $("desc").value, currency: $("currency").value,
      payer: $("payer").value, picked: boxes().filter((b) => b.checked).map((b) => b.value), date: $("date").value,
    });
  }

  function fallback(text, reason) {
    $("form").hidden = true;
    $("bar").hidden = true;
    $("fallbackReason").textContent = reason || "";
    $("fallbackText").value = text;
    $("fallback").hidden = false;
  }

  async function submit() {
    $("error").textContent = "";
    let text;
    try { text = collect(); } catch (e) { $("error").textContent = e.message; return; }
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

  $("toggleAll").addEventListener("click", () => {
    const all = boxes().every((b) => b.checked);
    boxes().forEach((b) => { b.checked = !all; });
    refreshToggle();
  });
  $("pickUsual").addEventListener("click", () => {
    boxes().forEach((b) => { b.checked = quick.usual.includes(b.value); });
    refreshToggle();
  });
  $("submit").addEventListener("click", submit);
  $("copy").addEventListener("click", async () => {
    const area = $("fallbackText");
    try { await navigator.clipboard.writeText(area.value); }
    catch (e) { area.select(); document.execCommand("copy"); }
    $("copy").textContent = "已複製 ✓";
  });

  // 同一個 LIFF app 的子路徑（加入網頁 /join、設定網頁 /setup，2026-12-16；家人朋友網頁 /family，VM-06）：
  // liff.line.me/{id}/join?t=… 會先開這頁並帶 liff.state=/join…，liff.init() 會自己轉到 /liff/add/join；SDK 沒轉就自己轉。
  // 只認這三個路徑。
  function subPage() {
    const st = new URLSearchParams(location.search).get("liff.state") || "";
    return /^\/(join|setup|family)(\?[A-Za-z0-9_\-=&%.]*)?$/.test(st) ? st : null;
  }

  async function main() {
    const sub = subPage();
    if (sub) {
      status("開啟中…");
      try { await liff.init({ liffId: document.body.dataset.liffId }); } catch (e) { /* 下面自己轉 */ }
      location.replace("/liff/add" + sub);
      return;
    }
    try {
      await liff.init({ liffId: document.body.dataset.liffId });
    } catch (e) {
      status("表單初始化失敗，請回群組重新開啟。"); return;
    }
    if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
    const t = param("t");
    const e = param("e");
    const tr = param("tr");
    if (!t) { status("連結不完整，請回群組 @機器人 記帳 重新開啟。"); return; }
    let res, body;
    try {
      res = await fetch("/liff/api/form", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.assign({ t, idToken: liff.getIDToken() }, e ? { e } : {}, e && tr ? { tr } : {})),
      });
      body = await res.json();
    } catch (e) { status("連不上記帳機器人，請稍後再試。"); return; }
    if (!res.ok) { status(body.error || "無法開啟表單"); return; }
    data = body;
    render();
  }
  main();
})();
