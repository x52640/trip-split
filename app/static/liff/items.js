/* LIFF 逐項分網頁（記帳卡〔🧾 逐項分〕）：點誰吃了什麼，沒點的品項＝大家（pool）平分。
 * 送出＝先把選了什麼存到伺服器（/liff/api/items/draft），再用使用者名義在群組發伺服器給的文字，機器人照文字找回來；
 * 文字一個字都不能改。金額由伺服器重算，這裡只是預覽。
 * itemShares 跟 app/item_split.py 的 item_split 必須完全相同（tests/test_items_page.py 用 node 比對）。金額都是 ×100 的整數。
 * picks＝{品項編號: [成員編號]}，沒列或空的＝大家。
 * 品名、名字是外來內容，一律 textContent。下面到 module.exports 為止都不碰畫面。 */
"use strict";

const GIVE_UP_MS = 45000;         // 讀品項等超過這麼久就先停
const SAVE_MS = 15000;            // 存選擇等超過這麼久就當失敗，可以再按

function picked(picks, i) { return picks[i] || []; }

function byNumber(a, b) { return a - b; }

/* 每人幾元 {成員編號: 金額}；0 元的人不列。權重＝品項金額 ÷ 人數，全部乘最小公倍數變整數，BigInt 不會不準；
 * 零頭用最大餘數法，平手付款人先、再照編號。 */
function itemShares(data, picks) {
  const ZERO = BigInt(0);
  const gcd = (a, b) => (b === ZERO ? a : gcd(b, a % b));
  const groups = data.items.map((it) => ({ a: BigInt(it.a), who: picked(picks, it.i).length ? picks[it.i] : data.pool }));
  const base = groups.reduce((l, g) => { const n = BigInt(g.who.length); return l / gcd(l, n) * n; }, BigInt(1));
  const weight = new Map();
  groups.forEach((g) => g.who.forEach((m) => {
    weight.set(m, (weight.get(m) || ZERO) + g.a * (base / BigInt(g.who.length)));
  }));
  const total = Array.from(weight.values()).reduce((a, b) => a + b);
  const unit = data.decimals === 0 ? 100 : 1;
  const units = BigInt(data.amount / unit);
  const rows = Array.from(weight.keys()).sort((a, b) => ((a !== data.payer) - (b !== data.payer)) || (a - b))
    .map((m) => ({ m, got: units * weight.get(m) / total, rem: units * weight.get(m) % total }));
  const left = Number(units - rows.reduce((s, r) => s + r.got, ZERO));
  rows.slice().sort((a, b) => (a.rem < b.rem) - (a.rem > b.rem)).slice(0, left)      // 穩定排序：平手照上面的順序
    .forEach((r) => { r.got += BigInt(1); });
  const out = {};
  rows.forEach((r) => { if (r.got) out[r.m] = Number(r.got) * unit; });
  return out;
}

/* 第 i 項點一下某人（id＝null：大家）→ 這一項新的人選。剛好等於「大家」那幾個人才收成大家：比的是人，不是人數
 * （可以點不在「大家」裡的人）。 */
function toggle(picks, i, id, pool) {
  if (id === null) return [];
  const now = picked(picks, i);
  const next = now.includes(id) ? now.filter((m) => m !== id) : now.concat([id]).sort(byNumber);
  return next.length === pool.length && next.every((m) => pool.includes(m)) ? [] : next;
}

/* ×100 的整數 → 顯示（零小數幣別不帶小數，收據上真的有零頭才寫）。 */
function money(minor, decimals) {
  const v = Math.abs(minor), cents = v % 100;
  return (minor < 0 ? "-" : "") + Math.floor(v / 100) +
    (decimals === 0 && !cents ? "" : "." + String(cents).padStart(2, "0"));
}

/* 這一項是誰的：「大家平分」「阿明」「小美、小王 平分」。 */
function whoText(data, who) {
  if (!who.length) return "大家平分";
  return data.members.filter((m) => who.includes(m.id)).map((m) => m.name).join("、") + (who.length > 1 ? " 平分" : "");
}

/* 「服務費 11.00、稅 6.60 會照每個人點的金額自動分。」；收據上沒有 → ""。稅已經含在品項裡就不列
 * （收據沒寫清楚時，不加稅就對得上總額＝含在裡面）。 */
function feesText(data) {
  const f = data.fees, or0 = (v) => v || 0;
  const bare = data.items.reduce((s, it) => s + it.a, 0) + or0(f.service) + or0(f.rounding) - or0(f.discount);
  const total = data.receiptTotal === null ? data.amount : data.receiptTotal;       // 收據沒印總額：跟這筆帳比
  const included = f.taxIncluded === null ? Math.abs(bare - total) <= 5 : f.taxIncluded;
  const parts = [["服務費", f.service], ["稅", included ? null : f.tax], ["折扣", f.discount], ["尾數調整", f.rounding]]
    .filter(([, v]) => v).map(([name, v]) => `${name} ${money(v, data.decimals)}`);
  return parts.length ? `${parts.join("、")} 會照每個人點的金額自動分。` : "";
}

/* 「大家」不是列出來的每個人時（這筆原本只有幾個人分），寫明是誰；是每個人 → ""。 */
function poolText(data) {
  if (data.members.every((m) => data.pool.includes(m.id))) return "";
  return `「大家」是${data.members.filter((m) => data.pool.includes(m.id)).map((m) => m.name).join("、")}。`;
}

/* 帳的總額跟收據不同時的說明；一樣、收據沒印總額 → ""。 */
function diffText(data) {
  if (data.receiptTotal === null || data.receiptTotal === data.amount) return "";
  return `收據 ${money(data.receiptTotal, data.decimals)}，這筆記 ${money(data.amount, data.decimals)}，差額照比例分。`;
}

if (typeof module !== "undefined") {
  module.exports = { itemShares, toggle, money, whoText, feesText, diffText, poolText };
}

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  const AGAIN = "請回群組，從記帳卡重新開啟逐項分。";
  let data = null;
  let editUrl = null;
  let s = null;               // {mode: "person"／"dish", cur: 先選人時選到誰, open: 先選品項時打開哪一項, picks}
  let sending = false;
  let run = 0;                // 第幾次讀取：放棄或重試之後，前一次晚到的結果不理
  let timer = null;

  function param(name) {
    const q = new URLSearchParams(location.search);
    if (q.get(name)) return q.get(name);
    const state = q.get("liff.state");          // 還沒被 liff.init 轉回原網址時
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get(name) : null;
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  /* 還沒有內容可以點的畫面。o：{spin 轉圈, hint 小字, retry 再試一次, edit 改用指定金額} */
  function status(text, o) {
    const show = o || {};
    $("statusText").textContent = text;
    $("statusHint").textContent = show.hint || "";
    $("statusHint").hidden = !show.hint;
    $("spin").hidden = !show.spin;
    $("retry").hidden = !show.retry;
    $("toEdit").hidden = !show.edit;
    $("status").hidden = false;
    $("page").hidden = true;
    $("bar").hidden = true;
  }

  // ---- 畫面 ----

  let focusKey = null, focusOn = null;       // 整個重畫後，把鍵盤焦點放回剛才點的那顆

  function button(key, cls, pressed, tap) {
    const b = el("button", cls);
    b.type = "button";
    if (pressed !== null) b.setAttribute("aria-pressed", String(pressed));
    b.addEventListener("click", () => { if (sending) return; tap(); focusKey = key; draw(); });
    if (key === focusKey) focusOn = b;
    return b;
  }

  function choose(i, id) { s.picks[i] = toggle(s.picks, i, id, data.pool); }

  function person(m, minor, dish) {
    const box = dish ? el("div") : button("p" + m.id, null, s.cur === m.id, () => { s.cur = m.id; });
    const text = money(minor, data.decimals);
    box.append(el("span", null, m.name), el("b", text.length > 8 ? "num long" : "num", text));
    return box;
  }

  function item(it, dish) {
    const who = picked(s.picks, it.i);
    const mine = !dish && who.includes(s.cur), open = dish && s.open === it.i;
    const box = el("div", ["item", who.length ? "set" : "", mine ? "mine" : "", open ? "open" : ""].filter(Boolean).join(" "));
    const row = button("i" + it.i, "row", dish ? null : mine,
      dish ? () => { s.open = open ? null : it.i; } : () => choose(it.i, s.cur));
    if (dish) row.setAttribute("aria-expanded", String(open));
    else {
      const tick = el("span", "tick", mine ? "✓" : "");
      tick.setAttribute("aria-hidden", "true");
      row.append(tick);
    }
    row.append(el("span", "name", it.n), el("span", "num", money(it.a, data.decimals)), el("span", "who", whoText(data, who)));
    box.append(row);
    if (open) {
      const chips = el("div", "chips");
      const chip = (id, name, on) => {
        const b = button("w" + id, null, on, () => choose(it.i, id));
        b.textContent = name;
        chips.append(b);
      };
      chip(null, "大家", !who.length);
      data.members.forEach((m) => chip(m.id, m.name, who.includes(m.id)));
      box.append(chips);
    }
    return box;
  }

  function fill(id, nodes) {
    $(id).textContent = "";
    $(id).append(...nodes);
  }

  function draw() {
    const dish = s.mode === "dish";
    const shares = itemShares(data, s.picks);
    focusOn = null;
    fill("seg", [["person", "先選人"], ["dish", "先選品項"]].map(([mode, text]) => {
      const b = button("m" + mode, null, s.mode === mode, () => { s.mode = mode; s.open = null; });
      b.textContent = text;
      return b;
    }));
    $("lead").textContent = (dish ? "先選品項，再選是誰的。沒點的就大家平分。" : "先選人，再點吃了哪些。沒點的就大家平分。") + poolText(data);
    fill("people", data.members.map((m) => person(m, shares[m.id] || 0, dish)));
    $("list").className = dish ? "list dish" : "list";
    fill("list", data.items.map((it) => item(it, dish)));
    $("error").hidden = true;                 // 送出失敗後又改了點選：舊的說明和文字都不對了
    $("fallback").hidden = true;
    if (focusOn) focusOn.focus({ preventScroll: true });
    if (focusKey && focusKey[0] === "i" && dish) {
      const open = document.querySelector("#list .open");
      if (open) open.scrollIntoView({ block: "nearest" });
    }
  }

  function render() {
    s = { mode: "person", cur: data.members[0].id, open: null, picks: Object.assign({}, data.picks) };
    document.title = `逐項分 #${data.seq}`;
    $("custom").hidden = !data.custom;
    [["fees", feesText(data)], ["diff", diffText(data)]].forEach(([id, text]) => {
      $(id).textContent = text;
      $(id).hidden = !text;
    });
    $("people").classList.toggle("many", data.members.length > 8);
    draw();
    $("status").hidden = true;
    $("page").hidden = false;
    $("bar").hidden = false;
  }

  // ---- 讀取 ----

  /* 還在讀就馬上再問（伺服器會等一下才回，不用自己隔時間），一次一個請求。 */
  async function load() {
    const mine = ++run;
    const stop = (text, o) => { clearTimeout(timer); run += 1; status(text, o); };
    status("正在讀收據上的品項…", { spin: true, hint: "約 5～20 秒，讀過一次下次就不用等。" });
    timer = setTimeout(() => stop("讀太久了，還沒讀到這張收據的品項。", { retry: true }), GIVE_UP_MS);
    for (;;) {
      let res, body;
      try {
        res = await fetch("/liff/api/items", {
          method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(Object.assign({ t: param("t"), idToken: liff.getIDToken(), e: param("e") },
            param("tr") ? { tr: param("tr") } : {})),
        });
        body = await res.json();
      } catch (e) {
        if (mine === run) stop("連不上記帳機器人，請稍後再試。", { retry: true });
        return;
      }
      if (mine !== run) return;
      if (!res.ok) { stop(body.error || "無法開啟網頁，" + AGAIN); return; }
      if (body.state === "reading") continue;
      if (body.state === "ready") {
        clearTimeout(timer);
        data = body;
        render();
      } else if (body.state === "mismatch") {
        editUrl = body.editUrl;
        stop("這張收據的品項加起來跟總額對不上，不能逐項分。", { edit: !!editUrl });
      } else if (body.state === "busy") {
        stop("機器人正在忙，請等一下再試。", { retry: true });
      } else {
        stop("沒讀到這張收據的品項。", { retry: true });
      }
      return;
    }
  }

  // ---- 送出 ----

  function fallback(text, reason) {
    $("fallbackReason").textContent = reason;
    $("fallbackText").value = text;
    $("copy").textContent = "複製";
    $("fallback").hidden = false;
  }

  function busy(on) {
    sending = on;
    $("send").disabled = on;
    $("send").textContent = on ? "送出中…" : "完成";
  }

  /* 存選了什麼 → 要送進群組的文字；存不成就丟出給人看的原因。 */
  async function save() {
    const down = new Error("連不上記帳機器人，請再按一次〔完成〕。");
    let late, res, body;
    try {
      [res, body] = await Promise.race([
        fetch("/liff/api/items/draft", {
          method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(Object.assign({ t: param("t"), idToken: liff.getIDToken(), e: param("e"),
            ver: data.ver, picks: s.picks }, param("tr") ? { tr: param("tr") } : {})),
        }).then(async (r) => [r, await r.json()]),
        new Promise((_, no) => { late = setTimeout(() => no(down), SAVE_MS); }),
      ]);
    } catch (e) {
      throw down;
    } finally {
      clearTimeout(late);
    }
    if (!res.ok || !body.text) throw new Error(body.error || "沒有存成功，請再按一次〔完成〕。");
    return body.text;
  }

  async function send() {
    if (sending) return;
    $("error").hidden = true;
    $("fallback").hidden = true;
    busy(true);                               // 先停用再存、再送：連按不會送兩次
    let text;
    try {
      text = await save();
    } catch (e) {
      busy(false);
      $("error").textContent = e.message;
      $("error").hidden = false;
      return;
    }
    const ctx = liff.getContext();
    if (!liff.isInClient() || !ctx || ctx.type !== "group") {
      $("page").hidden = true;
      $("bar").hidden = true;
      fallback(text, "這裡不能直接幫你送（不是在 LINE 群組裡開的）。請在 30 分鐘內自己貼到群組，不要改內容。");
      return;
    }
    try {
      await liff.sendMessages([{ type: "text", text }]);
      liff.closeWindow();
    } catch (e) {
      busy(false);
      const why = "直接送出失敗" + (e && e.message ? `（${e.message}）` : "") + "。";
      $("error").textContent = why + "請再按一次〔完成〕，或複製上面的文字貼到群組。";
      $("error").hidden = false;
      fallback(text, why);
      $("fallback").scrollIntoView({ block: "nearest" });
    }
  }

  $("send").addEventListener("click", send);
  $("retry").addEventListener("click", load);
  $("toEdit").addEventListener("click", () => { location.href = editUrl; });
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
      status("網頁初始化失敗，" + AGAIN); return;
    }
    if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
    if (!param("t") || !param("e")) { status("連結不完整，" + AGAIN); return; }
    load();
  }
  main();
})();
