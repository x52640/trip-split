/* 在 node 裡跑整頁 repay.html＋repay.js（tests/test_remittance.py 用）：只做這頁用到的 DOM，但點擊會冒泡，label 會照瀏覽器的
 * 規則去按它的勾選框，submit 按鈕會送出外層的 form。
 * 用法：node remit_page.js <liff 資料夾> <設定 JSON>
 * 設定：{data 開頁資料, search 網址的 ?…, clipboard "ok"|"none"|"dead", remit [每次存檔的回應 {status, body}|"down"], steps [動作]}
 * 動作：["click", 文字]（畫面上看得到、字剛好一樣的按鈕；第三格＝第幾顆）、["type", 第幾格, 值]、["pick", 第幾筆, "info"|"say"]、
 *       ["hold"]／["release"]（存檔的回應先不回／放行）。每個動作後記一份畫面。 */
"use strict";
const fs = require("fs");
const [dir, optJson] = process.argv.slice(2);
const opt = JSON.parse(optJson);

class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.parent = null; this.dataset = {}; this.attrs = {}; this.on = {}; this.style = {};
    this.className = ""; this.id = ""; this.hidden = false; this.disabled = false; this.checked = false; this.value = ""; this.text = "";
    this.type = tag === "button" ? "submit" : ""; }
  get classList() { return { toggle: (c, v) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); if (v) s.add(c); else s.delete(c);
    this.className = [...s].join(" "); } }; }
  get children() { return this.kids.filter((k) => k.tag !== "#text"); }
  append(...xs) { xs.forEach((x) => { x.remove(); x.parent = this; this.kids.push(x); }); }
  remove() { if (this.parent) { this.parent.kids = this.parent.kids.filter((k) => k !== this); this.parent = null; } }
  replaceChildren(...xs) { this.kids.forEach((k) => { k.parent = null; }); this.kids = []; this.append(...xs); }
  get textContent() { return this.text + this.kids.map((k) => k.textContent).join(""); }
  set textContent(t) { this.replaceChildren(); this.text = String(t); }
  set innerHTML(t) { throw new Error("innerHTML"); }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(n, f) { (this.on[n] = this.on[n] || []).push(f); }
  fire(n, bubbles) {
    const e = { target: this, stopped: false, prevented: false, preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; } };
    for (let x = this; x && !e.stopped; x = bubbles ? x.parent : null) (x.on[n] || []).forEach((f) => f(e));
    return !e.prevented;
  }
  all() { return this.kids.flatMap((k) => [k, ...k.all()]); }
  up(tag) { for (let x = this; x; x = x.parent) if (x.tag === tag) return x; return null; }
  querySelector(t) { return this.all().find((k) => k.tag === t) || null; }
  select() { document.selected = this; }
  get shown() { for (let x = this; x; x = x.parent) if (x.hidden) return false; return true; }
  click() {
    if (this.disabled || !this.fire("click", true)) return;
    if (this.tag === "input" && this.type === "checkbox") { this.checked = !this.checked; this.fire("change", true); return; }
    const button = this.up("button");
    if (button) { if (button.type === "submit" && button.up("form")) button.up("form").fire("submit", true); return; }
    const label = this.up("label");
    if (label) (label.htmlFor ? body.all().find((k) => k.id === label.htmlFor) : label.querySelector("input")).click();
  }
}

const body = new El("body");
let cur = body;
const html = fs.readFileSync(`${dir}/repay.html`, "utf8").replace(/[\s\S]*<body[^>]*>/, "").replace(/<\/body>[\s\S]*/, "");
for (const m of html.matchAll(/<(\/?)([a-z0-9]+)([^>]*)>|([^<]+)/g)) {
  if (m[4]) { if (m[4].trim()) { const t = new El("#text"); t.text = m[4].trim(); cur.append(t); } continue; }
  if (m[1]) { cur = cur.parent; continue; }
  const e = new El(m[2]);
  for (const a of m[3].matchAll(/([a-z-]+)(?:="([^"]*)")?/g)) {
    if (a[1] === "class") e.className = a[2]; else if (a[1] === "id") e.id = a[2]; else if (a[1] === "type") e.type = a[2];
    else if (a[1] === "hidden") e.hidden = true; else if (a[1] === "disabled") e.disabled = true;
  }
  cur.append(e);
  if (m[2] !== "input") cur = e;
}

const clip = [], sent = [], saves = [];
let hold = null;
global.document = { body, title: "", createElement: (t) => new El(t), getElementById: (id) => body.all().find((k) => k.id === id),
  execCommand: () => { if (opt.clipboard === "dead") return false; clip.push(document.selected.value); return true; } };
body.dataset.liffId = "x";
Object.defineProperty(global, "navigator", { configurable: true, value: (opt.clipboard || "ok") === "ok"
  ? { clipboard: { writeText: async (t) => { clip.push(t); } } } : {} });
global.location = { search: opt.search || "?t=tok", href: "h" };
global.liff = { init: async () => {}, isLoggedIn: () => true, getIDToken: () => "id", isInClient: () => true,
  getContext: () => ({ type: "group" }), closeWindow: () => {}, sendMessages: async (m) => { sent.push(m[0].text); } };
let opened = null;
global.fetch = async (url, req) => {
  const got = JSON.parse(req.body);
  if (url === "/liff/api/repay") { opened = got; return { ok: true, status: 200, json: async () => opt.data }; }
  saves.push(got);
  if (hold) await hold.wait;
  const r = opt.remit[saves.length - 1];
  if (r === "down") throw new Error("net");
  return { ok: r.status === 200, status: r.status, json: async () => { if (r.body === undefined) throw new Error("json"); return r.body; } };
};

const $ = (id) => document.getElementById(id);
const rest = () => new Promise((r) => setTimeout(r, 0));
const texts = (id) => ($(id).shown ? $(id).all().filter((k) => k.text && k.shown).map((k) => k.text) : null);
const slots = () => [...$("mineTop").all(), ...$("mineEnd").all()].filter((k) => k.shown);
const look = () => ({ title: $("title").textContent, top: texts("mineTop"), end: texts("mineEnd"), slips: texts("slips"), msg: texts("msg"),
  inputs: slots().filter((k) => k.tag === "input").map((k) => k.value), off: slots().filter((k) => k.disabled).map((k) => k.text || k.tag),
  picked: $("slips").children.map((s) => s.querySelector("input").checked), submit: $("submit").textContent,
  copyInLabel: body.all().some((k) => k.tag === "button" && k.up("label")), bar: $("bar").shown, close: $("closeBar").shown });

(async () => {
  require(`${dir}/repay.js`);
  await rest(); await rest(); await rest();
  const out = [look()];
  for (const [kind, a, b] of opt.steps || []) {
    if (kind === "click") {
      const hit = body.all().filter((k) => k.tag === "button" && k.shown && k.textContent === a);
      if (!hit[b || 0]) throw new Error(`找不到按鈕「${a}」`);
      hit[b || 0].click();
    } else if (kind === "type") {
      const n = slots().filter((k) => k.tag === "input")[a];
      n.value = b; n.fire("input", true);
    } else if (kind === "pick") {
      $("slips").children[a].children.find((k) => k.className === b).children[0].click();
    } else if (kind === "hold") { hold = {}; hold.wait = new Promise((r) => { hold.go = r; }); }
    else if (kind === "release") { hold.go(); hold = null; }
    await rest(); await rest(); await rest();
    out.push(look());
  }
  console.log(JSON.stringify({ steps: out, clip, sent, saves, opened }));
})();
