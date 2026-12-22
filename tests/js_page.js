/* 在 node 裡跑整頁 add.html＋add.js 的最小假畫面（tests/test_liff_multi_payer.py 用）：只做這頁用到的 DOM。
 * 用法：node js_page.js <liff 資料夾> <表單資料 JSON> <動作 JSON> [網址的 ?…] → 每個動作後的畫面摘要。
 * 動作：["set", 選擇器, 值, 事件]、["click", 選擇器]。選擇器只認 #id、.class、標籤、空白（後代）、結尾 @n（第 n 個）。 */
"use strict";
const fs = require("fs");
const [dir, dataJson, stepsJson, search] = process.argv.slice(2);

class El {
  constructor(tag) { this.tag = tag; this.children = []; this.parent = null; this.dataset = {}; this.attrs = {}; this.on = {};
    this.className = ""; this.id = ""; this.hidden = false; this.disabled = false; this.style = {}; this._v = ""; this._t = ""; }
  get classList() {
    const get = () => this.className.split(/\s+/).filter(Boolean), put = (xs) => { this.className = xs.join(" "); };
    return { add: (c) => put(get().filter((x) => x !== c).concat(c)), contains: (c) => get().includes(c),
      toggle: (c, on) => put(get().filter((x) => x !== c).concat(on ? c : [])) };
  }
  append(...xs) { xs.forEach((x) => { x.parent = this; this.children.push(x); }); }
  get lastChild() { return this.children[this.children.length - 1]; }
  get textContent() { return this._t + this.children.map((c) => c.textContent).join(""); }
  set textContent(t) { this.children = []; this._t = String(t); }
  get value() {      // select：只能是選單裡有的值（跟瀏覽器一樣，沒有就是空字串）
    if (this.tag !== "select") return this._v;
    const o = this.children.find((c) => c.value === this._v);
    return o ? this._v : "";
  }
  set value(v) { this._v = String(v); }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(k, f) { (this.on[k] = this.on[k] || []).push(f); }
  fire(k) { (this.on[k] || []).forEach((f) => f({})); }
  focus() { document.activeElement = this; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  is(s) { return s[0] === "#" ? this.id === s.slice(1) : s[0] === "." ? this.classList.contains(s.slice(1)) : this.tag === s; }
  querySelectorAll(sel) {
    return sel.split(" ").reduce((from, s) => [...new Set(from.flatMap((e) => e.all().filter((c) => c.is(s))))], [this]);
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const root = new El("html");
const html = fs.readFileSync(`${dir}/add.html`, "utf8").replace(/[\s\S]*<body/, "<body");
let cur = root;
for (const m of html.matchAll(/<(\/?)([a-z0-9]+)([^>]*)>|([^<]+)/g)) {
  if (m[4]) { if (m[4].trim()) { const t = new El("#text"); t._t = m[4].trim(); cur.append(t); } continue; }
  if (m[1]) { cur = cur.parent; continue; }
  const e = new El(m[2]);
  for (const a of m[3].matchAll(/([a-z-]+)(?:="([^"]*)")?/g)) {
    if (a[1] === "class") e.className = a[2]; else if (a[1] === "id") e.id = a[2];
    else if (a[1] === "hidden") e.hidden = true; else if (a[1].startsWith("data-")) e.dataset[a[1].slice(5)] = a[2];
  }
  cur.append(e);
  if (!["input", "meta", "br"].includes(m[2])) cur = e;
}

const sent = [];
global.document = { body: root.querySelector("body"), createElement: (t) => new El(t),
  createTextNode: (t) => { const e = new El("#text"); e._t = t; return e; },
  getElementById: (id) => root.querySelector("#" + id),
  querySelector: (s) => root.querySelector(s), querySelectorAll: (s) => root.querySelectorAll(s) };
global.location = { search: search || "?t=x", href: "x" };
global.liff = { init: async () => {}, isLoggedIn: () => true, getIDToken: () => "x", getContext: () => ({ type: "group" }),
  isInClient: () => true, sendMessages: async (ms) => { sent.push(ms[0].text); }, closeWindow: () => {} };
global.fetch = async () => ({ ok: true, json: async () => JSON.parse(dataJson) });

const $ = (id) => document.getElementById(id);
const find = (sel) => { const [s, n] = sel.split("@"); return root.querySelectorAll(s)[Number(n || 0)]; };
const rest = () => new Promise((r) => setTimeout(r, 0));
const look = () => ({
  pays: $("pays").children.map((r) => ({ who: r.querySelector("select").value,
    options: r.querySelector("select").children.map((o) => o.value),
    labels: r.querySelector("select").children.map((o) => o.textContent),
    amount: (r.querySelector("input") || r.querySelector(".auto") || { value: null })[r.querySelector("input") ? "value" : "textContent"] ?? null,
    bad: !!(r.querySelector(".auto") && r.querySelector(".auto").classList.contains("bad")) })),
  add: !$("addPay").hidden, modes: root.querySelectorAll("#modeSeg button").filter((b) => !b.hidden).map((b) => b.dataset.mode),
  two: $("modeSeg").classList.contains("two"),
  mode: (root.querySelectorAll("#modeSeg button").find((b) => b.classList.contains("on")) || { dataset: {} }).dataset.mode,
  shares: root.querySelectorAll("#members .sh").map((s) => s.textContent),
  why: $("why").hidden ? "" : $("why").textContent, button: $("submit").textContent, off: $("submit").disabled, warn: $("curWarn").hidden ? "" : $("curWarn").textContent,
  amount: $("amount").value, currency: $("currency").value, desc: $("desc").value, date: $("date").value,
  picked: root.querySelectorAll("#members input").filter((c) => c.checked).map((c) => c.id.slice(1)),
  focus: document.activeElement ? document.activeElement.attrs["aria-label"] : null, sent: sent.slice() });

(async () => {
  require(`${dir}/add.js`);
  await rest(); await rest();
  const out = [look()];
  for (const [kind, sel, value, event] of JSON.parse(stepsJson)) {
    const e = find(sel);
    if (!e) throw new Error("找不到 " + sel);
    if (kind === "set") { e.value = value; e.fire(event || "input"); }
    else if (!e.disabled && !e.hidden) e.fire("click");
    await rest();
    out.push(look());
  }
  console.log(JSON.stringify(out));
})();
