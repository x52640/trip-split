/* 網頁帳本（M5，LIFF 唯讀頁）。
 * - 打開時讀一次快照；之後只有按「重新整理」才再讀。不輪詢、不在背景更新、不寫 localStorage／IndexedDB／快取。
 * - 所有金額與結算都來自後端快照（跟 LINE 的「結算」同一套數字）；前端只做格式化與篩選。
 * - 資料一律用 textContent 放進畫面（不用 innerHTML），避免描述裡的字被當成 HTML。
 * 純函式匯出給 tests/test_ledger_web.py、tests/test_report.py 用 node 測；註明「同 report.py」的，下載報告用同樣的字。 */
"use strict";

/* 零小數幣別（快照 zero_decimal 會覆蓋；同 app/currency.py）：不顯示小數。 */
let ZERO_DEC = new Set(["JPY", "KRW", "IDR", "VND"]);

function fmt(minor, cur) {
  const sign = minor < 0 ? "−" : "";
  const a = Math.abs(minor);
  const whole = String(Math.floor(a / 100)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  if (cur && ZERO_DEC.has(cur) && a % 100 === 0) return sign + whole;
  return sign + whole + "." + String(a % 100).padStart(2, "0");
}

const money = (cur, v) => cur + " " + fmt(v, cur);

function memberNames(snap) {
  const out = {};
  snap.members.forEach((m) => { out[m.id] = m.name; });
  return out;
}

/* 明細篩選：q（描述、商家、付款人、分攤的人、#編號）、date（YYYY-MM-DD）、category、member（付款人或分攤者）。 */
function filterExpenses(expenses, f, names) {
  const q = (f.q || "").trim().toLowerCase();
  const who = f.member === "" || f.member == null ? null : Number(f.member);
  return expenses.filter((e) => {
    if (f.date && e.date !== f.date) return false;
    if (f.category && e.category !== f.category) return false;
    const ids = [e.payer].concat(e.shares.map((s) => s[0]));
    if (who !== null && !ids.includes(who)) return false;
    if (!q) return true;
    if (/^#\d+$/.test(q)) return "#" + e.seq === q;
    const hay = [e.description, e.merchant || "", e.split_note || "", "#" + e.seq]
      .concat(ids.map((m) => names[m] || "")).join(" ").toLowerCase();
    return q.split(/\s+/).every((w) => hay.includes(w));
  });
}

/* 篩選下拉的選項（從已載入的資料產生）：日期新到舊、分類照出現、人照名單。 */
function filterOptions(snap) {
  const dates = Array.from(new Set(snap.expenses.map((e) => e.date))).sort().reverse();
  const cats = Array.from(new Set(snap.expenses.map((e) => e.category)));
  return {
    dates,
    categories: cats.map((c) => [c, snap.categories[c] || c]),
    members: snap.members.map((m) => [String(m.id), m.name]),
  };
}

/* 推演表一格（同 report.py matrix_cell）：份額數字；沒分攤「—」；還款：付的人「還 X」、收的人「收 X」。 */
function matrixCell(row, memberId, cur) {
  const share = row.shares.find((s) => s[0] === memberId);
  if (row.kind === "repayment" && row.payer === memberId) return "還 " + fmt(row.amount, cur);
  if (!share) return "—";
  return (row.kind === "repayment" ? "收 " : "") + fmt(share[1], cur);
}

/* 推演表項目下面的小字（同 report.py row_notes）：誰付的；換算過的帳再加原幣 × 匯率。exp：snap.expenses 的同一筆。 */
function rowNotes(row, exp, cur, merged, name) {
  const out = [row.kind === "repayment" ? name(row.payer) + " 還給 " + row.shares.map((s) => name(s[0])).join("、")
    : name(row.payer) + " 付"];
  if (exp.currency !== cur) {
    const rate = merged.rates.find((r) => r.code === exp.currency);
    out.push(money(exp.currency, exp.amount) + " " + rateTimes(rate));
  }
  return out;
}

if (typeof module !== "undefined") {
  module.exports = { fmt, filterExpenses, filterOptions, matrixCell, rowNotes, rateLine, rateNote, rateTimes, twoWays, party,
    unitLines, folded, foldNote, settleTitle, matrixTitle, paidParts, personFormula, netText, netCell, sectionsInOrder, transferEmpty, noFxText,
    repayCard };
}

/* 合併結算用的匯率（同 report.py rate_line）：來源是管理員設定／換匯收據平均／bot 最近查到的兆豐牌價＋查詢時間。 */
function rateLine(merged) {
  return "用的匯率：" + merged.rates.map((r) => r.label.replace(/^匯率 /, "")).join("；");
}

/* 給管理員的提示（怎麼固定匯率、牌價精度）：只有網頁有，報告不放。 */
function rateNote(merged) {
  return Array.from(new Set(merged.rates.map((r) => r.note).filter(Boolean))).join("\n");
}

/* 「× 0.2089」；顯示的匯率四捨五入過（≠ num／den）就寫「× 約 …」（同 report.py rate_times）。用整數比，不用浮點。 */
function rateTimes(rate) {
  const parts = (text) => {                    // 值＝digits × 10^-scale
    const m = /^(\d+)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/.exec(text);
    return { digits: m[1] + (m[2] || ""), scale: (m[2] || "").length - Number(m[3] || 0) };
  };
  const [r, num, den] = [parts(rate.rate), parts(rate.num), parts(rate.den)];
  const gap = num.scale - r.scale - den.scale;
  const left = BigInt(r.digits) * BigInt(den.digits + "0".repeat(Math.max(0, gap)));
  const right = BigInt(num.digits + "0".repeat(Math.max(0, -gap)));
  return (left === right ? "× " : "× 約 ") + rate.rate;
}

/* 轉帳兩端要寫的名字：一起結算的人寫單位名稱「阿明＋小美」（snap.units），其他人寫自己的名字（同 report.py party）。 */
function party(snap, id, name) {
  const unit = (snap.units || []).find((u) => u.ids.includes(id));
  return unit ? unit.name : name(id);
}

/* 「一起結算」那段，每個單位一行「阿明 −1,200、小美 +300 → 合計 −900」（同 report.py unit_lines）。
 * 在這個幣別都沒有帳的單位不列；0 寫「不用收付」，同聊天室（joint.net_parts）；合計在轉帳裡沒有這個單位時也是 0（台幣只剩幾角）。 */
function unitLines(snap, d) {
  const nets = {}, due = {};
  d.people.forEach((p) => { nets[p.id] = p.net; due[p.id] = p.due; });
  const moves = (u) => d.transfers.some((t) => u.ids.includes(t.from) || u.ids.includes(t.to));
  const words = (v) => (v ? (v > 0 ? "+" : "") + fmt(v, d.currency) : "不用收付");
  return (snap.units || []).filter((u) => u.ids.some((id) => id in nets)).map((u) =>
    u.ids.map((id, i) => u.names[i] + " " + words(due[id] || 0)).join("、") +
    " → 合計 " + words(moves(u) ? u.ids.reduce((sum, id) => sum + (nets[id] || 0), 0) : 0));
}

/* 群組設合併結算、而且算得出來 → 各幣別分開付收起來，平常只看到一種付法（同 report.py folded；JS-03）。
 * 群組設原幣分開、或缺匯率沒有合併結算時不收。 */
function folded(snap) {
  return snap.settle_currency !== "original" && !!snap.merged && snap.merged.settlements.length > 0;
}

const FOLD_TITLE = "想用原本的幣別付？看各幣別分開付";

/* 點開各幣別分開付，第一眼看到的提醒（同 report.py fold_note）。 */
function foldNote(snap) {
  const base = snap.merged.base;
  return "跟上面換成" + (base === "TWD" ? "台幣" : " " + base + " ") + "的付法選一種就好，兩種都轉會重複付錢";
}

/* 群組設原幣分開、又有合併可以參考，兩邊都要轉帳 → {a: [金額…], b: 金額}，否則 null（同 report.py two_ways）。
 * 群組設合併時原幣是收起來的（folded），不用人二選一。
 * 全部轉帳都是同一對人同方向才給金額（方向不同時加在一起會誤導），其他情況金額是空的。 */
function twoWays(snap) {
  if (snap.settle_currency !== "original") return null;
  const need = (list) => (list || []).filter((d) => d.transfers.length);
  const orig = need(snap.settlements);
  const merged = need(snap.merged && snap.merged.settlements);
  if (!orig.length || !merged.length) return null;
  const side = (id) => party(snap, id, String);        // 每個幣別的代表可能是單位裡不同的人
  const pairs = new Set(orig.concat(merged).flatMap((d) => d.transfers.map((t) => side(t.from) + ">" + side(t.to))));
  if (pairs.size > 1) return { a: [], b: "" };
  const [a, b] = [orig, merged].map((ds) => ds.map((d) => money(d.currency, d.transfers[0].amount)));
  return { a, b: b[0] };
}

/* 同 report.py all_in。 */
function allIn(cur) {
  return "全部換成" + (cur === "TWD" ? "台幣" : " " + cur);
}

/* [A／B 標籤, 標題]；沒有二選一時沒有標籤，收起來的原幣（fold）也寫「各幣別分開付」（同 report.py settle_title）。 */
function settleTitle(d, merged, dual, fold) {
  if (merged) return dual ? ["B", allIn(d.currency) + "，一次付"] : ["", allIn(d.currency)];
  return [dual ? "A" : "", (dual || fold ? "各幣別分開付｜" : "結算｜") + d.currency];
}

/* 同 report.py matrix_title。 */
function matrixTitle(d, merged, dual) {
  return [dual ? (merged ? "B" : "A") : "", "🧮 每筆怎麼算（" + (merged ? allIn(d.currency) : d.currency) + "）"];
}

/* [付的帳, 還出去, 收到還款]，從推演的列加總；付的帳＋還出去−收到＝people.paid（同 report.py paid_parts）。 */
function paidParts(d, id) {
  const out = [0, 0, 0];
  d.rows.forEach((r) => {
    const repay = r.kind === "repayment";
    if (r.payer === id) out[repay ? 1 : 0] += r.amount;
    if (repay) r.shares.forEach((s) => { if (s[0] === id) out[2] += s[1]; });
  });
  return out;
}

/* 同 report.py person_formula。 */
function personFormula(d, p) {
  const [paid, out, got] = paidParts(d, p.id);
  return "付了 " + fmt(paid, d.currency) + (out ? " ＋ 已還款 " + fmt(out, d.currency) : "") +
    (got ? " − 已收到還款 " + fmt(got, d.currency) : "") + " − 該負擔 " + fmt(p.owed, d.currency);
}

/* 同 report.py net_text。 */
function netText(net, cur) {
  return net ? "還要" + (net > 0 ? "收 " : "付 ") + fmt(Math.abs(net), cur) : "不用收付";
}

/* 同 report.py net_cell。 */
function netCell(net, cur) {
  return net ? (net > 0 ? "收 " : "付 ") + fmt(Math.abs(net), cur) : "0";
}

/* 沒有轉帳時的字：合併後剛好不用轉、但原幣分開還有餘額 →「換算成 X 後不用轉帳」（同 LINE、report.py transfer_empty；§5.4）。 */
function transferEmpty(d) {
  return d.offset ? "換算成 " + d.currency + " 後不用轉帳" : "已結清 🎉";
}

/* 結算區塊的順序：結算幣別是幣別碼時合併結算放最前面、原幣分開放後面（origTitle 有字就加小標）；
 * 原幣設定則原幣在前（兩種付法選一種時＝A 原幣、B 合併）。同 report.py sections。
 * 要合併但缺匯率（或換算後金額過大）→ 最前面一個提示，接原幣。沒有 document（node 測試）時提示、小標是字串。 */
function sectionsInOrder(snap, merged, orig, origTitle) {
  const hint = snap.fx_missing || snap.fx_unsafe ? [noFxHint(snap)] : [];
  if (snap.settle_currency !== "original" && merged.length) {
    return merged.concat(orig.length && origTitle ? [subTitle(origTitle)] : [], orig);
  }
  if (snap.settle_currency !== "original") return hint.concat(orig);
  return orig.concat(merged);                 // 原幣分開設定：原幣在前，有匯率才加合併台幣
}

/* 〔匯款帳號・登記還款〕放在哪一張結算上（joint-settlement §5.5）：登記頁照群組設定的付法列轉帳，所以放在那種付法裡
 * 第一張有轉帳的；沒有網址（沒設定 LIFF）、沒有轉帳 → null。 */
function repayCard(snap) {
  if (!snap.repay_url) return null;
  const own = snap.settle_currency !== "original" && snap.merged ? snap.merged.settlements : snap.settlements;
  return own.find((d) => d.transfers.length) || null;
}

/* 缺匯率的提示：文字由伺服器組好（settle_fx.web_fx_hint，幣別規則只在那裡）；快照沒有 fx_hint → 只說缺什麼、不教指令。 */
function noFxText(snap) {
  if (snap.fx_unsafe) return snap.fx_unsafe + "。";
  if (snap.fx_hint) return snap.fx_hint;
  const codes = snap.fx_missing_codes && snap.fx_missing_codes.length ? snap.fx_missing_codes : ["外幣"];
  return "結算成 " + snap.settle_currency + " 需要匯率（缺 " + codes.join("、") + "），下面先用原幣分開結算。";
}

function noFxHint(snap) {
  const text = noFxText(snap);
  return typeof document === "undefined" ? text : (() => { const d = document.createElement("div"); d.className = "banner"; d.textContent = text; return d; })();
}

function subTitle(text) {
  return typeof document === "undefined" ? text : (() => { const d = document.createElement("h2"); d.className = "section"; d.textContent = text; return d; })();
}

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  const DEV = document.body.dataset.dev === "1";
  let snap = null;            // 目前顯示的快照（只放記憶體）
  let names = {};
  let idToken = null;
  let tab = "overview";
  let loading = false;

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

  const name = (id) => names[id] || "?";
  const short = (id) => (snap.members.find((m) => m.id === id) || {}).short || name(id);
  const signClass = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
  const titled = ([tag, text]) => el("h2", {}, tag ? el("span", { cls: "ab", text: tag }) : null, text);

  function banner(text, err) {
    $("banner").textContent = text || "";
    $("banner").className = "banner" + (err ? " err" : "");
    $("banner").hidden = !text;
  }

  function status(text, reload) {
    $("status").replaceChildren(text);
    if (reload) $("status").append(el("div", {}, el("br"), el("button", { type: "button", onclick: () => location.reload(), text: "重新載入" })));
    $("status").hidden = false;
  }

  function token() {
    const q = new URLSearchParams(location.search);
    if (q.get("t")) return q.get("t");
    const state = q.get("liff.state");
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get("t") : null;
  }

  // ---- 總覽 ----
  function pickBox() {
    const ways = twoWays(snap);
    if (!ways) return [];
    const row = (tag, text, amounts) => el("div", { cls: "r" }, el("span", {}, el("span", { cls: "ab", text: tag }), text), el("b", {}, amounts));
    return [el("div", { cls: "pick" }, el("b", { text: "兩種付法，選一種就好" }), el("div", { cls: "sub", text: "不要兩種都轉，會重複付錢" }),
      row("A", "各幣別分開付", ways.a.map((t, i) => (i ? [el("br"), "＋ " + t] : [t])).flat()),
      row("B", allIn(snap.merged.base) + "，一次付", ways.b))];
  }

  function people(d) {
    return d.people.map((p) => el("div", { cls: "person" },
      el("div", { cls: "n" }, el("span", { text: name(p.id) }), el("span", { cls: signClass(p.due), text: netText(p.due, d.currency) })),
      el("div", { cls: "f", text: personFormula(d, p) })));
  }

  function transfers(d) {
    if (!d.transfers.length) return [el("div", { cls: "transfer pos", text: transferEmpty(d) })];
    return d.transfers.map((t) => el("div", { cls: "transfer" }, "👉 " + party(snap, t.from, name) + " → " + party(snap, t.to, name) + " ",
      el("b", { text: money(d.currency, t.amount) })));
  }

  function together(d) {
    const lines = unitLines(snap, d);
    return lines.length ? el("div", { cls: "joint" }, el("b", { text: "一起結算" }), lines.map((t) => el("div", { cls: "f", text: t }))) : null;
  }

  function renderOverview() {
    const box = $("overview");
    const kids = [];
    if (!snap.expenses.length) kids.push(el("div", { cls: "card empty", text: "還沒有帳。在群組 @我 記帳 後，回來按重新整理。" }));
    snap.spending.forEach((s) => {
      kids.push(el("div", { cls: "card" }, el("div", { cls: "sub", text: "總支出（已確認，不含還款）" }),
        el("div", { cls: "big", text: money(s.currency, s.total) }), el("div", { cls: "sub", text: s.count + " 筆" })));
    });
    if (snap.pending.count) {
      kids.push(el("div", { cls: "banner", text: "⚠ 另有 " + snap.pending.count + " 筆待確認（" +
        snap.pending.amounts.map(([c, v]) => money(c, v)).join("、") + "）沒算進總支出與結算。要確認請在群組 @我 確認 #編號" }));
    }
    kids.push(...pickBox());
    const repay = repayCard(snap);
    const [dual, fold] = [!!twoWays(snap), folded(snap)];
    const card = (d, merged) => el("div", { cls: "card" }, titled(settleTitle(d, merged, dual, fold)),
      merged ? el("div", { cls: "sub rate", text: [rateLine(snap.merged), rateNote(snap.merged)].filter(Boolean).join("\n") }) : null,
      people(d), together(d), transfers(d), d === repay ? el("a", { cls: "repay", href: snap.repay_url, text: "匯款帳號・登記還款 ›" }) : null);
    const orig = snap.settlements.map((d) => card(d, false));
    const merged = snap.merged ? snap.merged.settlements.map((d) => card(d, true)) : [];
    const shown = fold && orig.length ? [el("details", { cls: "fold" }, el("summary", {}, el("span", { text: FOLD_TITLE })),
      el("div", { cls: "banner", text: foldNote(snap) }), orig)] : orig;
    sectionsInOrder(snap, merged, shown, "").forEach((k) => kids.push(k));
    if (snap.settlements.length) kids.push(el("div", { cls: "note", text: "結算只是報表，不代表已付款；還款請在群組 @我 還款 我 給 阿明 700。" }));
    box.replaceChildren(...kids);
  }

  // ---- 明細 ----
  function fillSelect(sel, first, options, keep) {
    sel.replaceChildren(el("option", { value: "", text: first }), ...options.map(([v, t]) => el("option", { value: v, text: t })));
    sel.value = options.some(([v]) => v === keep) ? keep : "";
  }

  function shareLine(e) {
    if (e.kind === "repayment") return name(e.payer) + " 還給 " + e.shares.map((s) => name(s[0])).join("、");
    const vals = new Set(e.shares.map((s) => s[1]));
    if (vals.size === 1) return "分：" + e.shares.map((s) => name(s[0])).join("、") + "（每人 " + fmt(e.shares[0][1], e.currency) + "）";
    return "分：" + e.shares.map((s) => name(s[0]) + " " + fmt(s[1], e.currency)).join("、");
  }

  function renderList() {
    const f = { q: $("q").value, date: $("fDate").value, category: $("fCat").value, member: $("fWho").value };
    const rows = filterExpenses(snap.expenses, f, names).slice().reverse();
    $("listCount").textContent = "共 " + rows.length + " 筆" + (rows.length !== snap.expenses.length ? "（全部 " + snap.expenses.length + " 筆）" : "");
    $("items").replaceChildren(...(rows.length ? rows.map((e) => el("button", { type: "button", cls: "item", onclick: () => openItem(e.seq) },
      el("div", { cls: "l1" }, el("span", { cls: "d" }, "#" + e.seq + " " + (e.description || "—"),
        e.pending ? el("span", { cls: "tag pending", text: "待確認" }) : null,
        e.receipt === "available" ? el("span", { cls: "tag", text: "🧾" }) : null),
      el("span", { cls: "num", text: money(e.currency, e.amount) })),
      el("div", { cls: "l2", text: e.date + "｜" + (snap.categories[e.category] || "") + "｜付：" + name(e.payer) }),
      el("div", { cls: "l3", text: shareLine(e) }))) : [el("div", { cls: "empty", text: "沒有符合的帳" })]));
  }

  function openItem(seq) {
    const e = snap.expenses.find((x) => x.seq === seq);
    if (!e) return;
    const kv = (k, v) => el("div", { cls: "kv" }, el("span", { cls: "k", text: k }), el("span", {}, v));
    const kids = [el("button", { type: "button", cls: "close", text: "關閉", onclick: closeItem }),
      el("h2", { text: "#" + e.seq + " " + (e.description || "—") }),
      e.pending ? el("div", { cls: "banner", text: "⚠ 待確認，沒算進結算。在群組 @我 確認 #" + e.seq }) : null,
      kv("金額", money(e.currency, e.amount)), kv("日期", e.date), kv("分類", snap.categories[e.category] || ""),
      e.merchant ? kv("商家", e.merchant) : null, kv("付款人", name(e.payer)),
      el("h2", { text: "每人份額", style: "margin-top:12px" }),
      el("table", {}, e.shares.map((s) => el("tr", {}, el("td", { text: name(s[0]) }), el("td", { cls: "num", text: fmt(s[1], e.currency) })))),
      e.split_note ? el("div", { cls: "note", text: "分攤說明：" + e.split_note }) : null];
    if (e.receipt === "available") {
      kids.push(el("h2", { text: "收據", style: "margin-top:12px" }));
      e.receipt_urls.forEach((u) => {
        const img = el("img", { src: u, alt: "收據 #" + e.seq, loading: "lazy" });
        img.addEventListener("error", () => img.replaceWith(el("div", { cls: "note", text: "圖片讀不到（連結有時效），請按上方重新整理再開。" })));
        kids.push(el("div", { cls: "receipt" }, img));
      });
    } else if (e.receipt === "purged") {
      kids.push(el("div", { cls: "note", text: "🧾 收據已刪除" }));
    }
    kids.push(el("h2", { text: "修改紀錄", style: "margin-top:12px" }));
    kids.push(...(e.history.length ? e.history.map((h) => el("div", { cls: "hist" }, el("div", { cls: "t", text: h.at }), h.text))
      : [el("div", { cls: "note", text: "沒有紀錄" })]));
    $("panel").replaceChildren(...kids.filter(Boolean));
    $("sheet").hidden = false;
    $("panel").scrollTop = 0;
  }

  function closeItem() { $("sheet").hidden = true; $("panel").replaceChildren(); }

  // ---- 每日 ----
  function renderDaily() {
    const kids = snap.spending.map((s) => {
      const max = Math.max(1, ...s.daily.map((d) => d[1]));
      return el("div", { cls: "card" }, el("h2", { text: "📅 每日花費 " + s.currency }),
        el("table", {}, s.daily.slice().reverse().map(([day, v]) => el("tr", {},
          el("td", { text: day.slice(5), style: "width:56px" }),
          el("td", {}, el("div", { cls: "bar" }, el("div", { style: "width:" + Math.max(2, Math.round(100 * v / max)) + "%" }))),
          el("td", { cls: "num", text: fmt(v, s.currency), style: "width:96px" })))),
        el("div", { cls: "note", text: "已確認的消費，不含還款與待確認。" }));
    });
    $("daily").replaceChildren(...(kids.length ? kids : [el("div", { cls: "card empty", text: "還沒有已確認的消費" })]));
  }

  // ---- 推演表 ----
  function matrixTable(d, exps) {
    const head = el("tr", {}, el("th", { text: "項目" }), el("th", { cls: "num", text: "金額" }), d.people.map((p) => el("th", { cls: "num", text: short(p.id) })));
    const body = d.rows.map((r) => el("tr", {},
      el("td", {}, "#" + r.seq + " " + (r.kind === "repayment" ? "💸還款" : (exps[r.seq].description || "—")),
        rowNotes(r, exps[r.seq], d.currency, snap.merged, name).map((t) => el("div", { cls: "g", text: t }))),
      el("td", { cls: "num", text: fmt(r.amount, d.currency) }),
      d.people.map((p) => el("td", { cls: "num", text: matrixCell(r, p.id, d.currency) }))));
    const foot = (label, cell) => el("tr", { cls: "foot" }, el("td", { text: label }), el("td", {}), d.people.map(cell));
    return el("table", { cls: "matrix" }, head, body,
      foot("該負擔", (p) => el("td", { cls: "num", text: fmt(p.owed, d.currency) })),
      foot("付了＋還出去−收到還款", (p) => el("td", { cls: "num", text: fmt(p.paid, d.currency) })),
      foot("還要收／付", (p) => el("td", { cls: "num " + signClass(p.due), text: netCell(p.due, d.currency) })));
  }

  function renderMatrix() {
    const exps = {};
    snap.expenses.forEach((e) => { exps[e.seq] = e; });
    const dual = !!twoWays(snap);
    const card = (d, merged) => el("div", { cls: "card" }, titled(matrixTitle(d, merged, dual)),
      el("div", { cls: "sub", text: "每人那欄＝這筆他該負擔多少。人多時往右滑看其他人 →" }),
      el("div", { cls: "scroll" }, matrixTable(d, exps)));
    const orig = snap.settlements.map((d) => card(d, false));
    const merged = snap.merged ? snap.merged.settlements.map((d) => card(d, true)) : [];
    const kids = sectionsInOrder(snap, merged, orig, "🧮 原幣分開的推演（參考）");
    if (snap.pending.count) kids.push(el("div", { cls: "note", text: "⚠ " + snap.pending.count + " 筆待確認沒算進來。" }));
    $("matrix").replaceChildren(...(kids.length ? kids : [el("div", { cls: "card empty", text: "還沒有已確認的帳可以推演" })]));
  }

  // ---- 外框 ----
  function show(name_) {
    tab = name_;
    document.querySelectorAll("#tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
    ["overview", "list", "daily", "matrix"].forEach((s) => { $(s).hidden = s !== tab; });
    window.scrollTo(0, 0);
  }

  function render() {
    names = memberNames(snap);
    if (snap.zero_decimal) ZERO_DEC = new Set(snap.zero_decimal);
    const opts = filterOptions(snap);
    fillSelect($("fDate"), "全部日期", opts.dates.map((d) => [d, d]), $("fDate").value);
    fillSelect($("fCat"), "全部分類", opts.categories, $("fCat").value);
    fillSelect($("fWho"), "全部的人", opts.members, $("fWho").value);
    renderOverview(); renderList(); renderDaily(); renderMatrix();
    $("meta").textContent = "資料時間 " + snap.snapshot_local + "（" + snap.timezone + "）｜帳本版本 " + snap.ledger_version;
    $("status").hidden = true;
    $("tabs").hidden = false;
    show(tab);
  }

  async function load() {
    if (loading) return;
    loading = true;
    $("refresh").disabled = true;
    $("refresh").textContent = "讀取中…";
    let res, body;
    try {
      res = await fetch("/liff/api/ledger", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ t: token(), idToken }),
      });
      body = await res.json();
    } catch (e) {
      res = null;
    }
    loading = false;
    $("refresh").disabled = false;
    $("refresh").textContent = "↻ 重新整理";
    if (res && res.ok && body && body.reportOnly) { reportOnly(body); return; }
    if (res && res.ok) {
      snap = body; banner(""); closeItem(); render();
      $("report").hidden = false;           // 之前 403（還沒登記）藏起來的，登記後重新整理要回來
      return;
    }
    const msg = res ? (body && body.error) || "讀不到帳本" : "連不上記帳機器人（機器人主機可能離線），請稍後再按重新整理。";
    if (res && (res.status === 401 || res.status === 403)) {
      snap = null;                      // 沒權限：清掉畫面上的帳
      ["overview", "list", "daily", "matrix"].forEach((s) => { $(s).hidden = true; });
      $("tabs").hidden = true; closeItem(); banner("");
      $("meta").textContent = "";
      $("report").hidden = true;
      status(msg, res.status === 401);
      return;
    }
    if (snap) banner("更新失敗，目前顯示舊資料（" + snap.snapshot_local + "）。\n" + msg, true);
    else status(msg, true);
  }

  // 未啟用（停用／暫停／撤銷）的群組：帳本只留〔⬇️ 下載報告〕一條路（settlement-report Q15）
  let reportOnlyShown = false;
  function reportOnly(body) {
    snap = null;
    reportOnlyShown = true;
    $("report").hidden = true;            // 下載按鈕放在說明下面，上面不重複
    ["overview", "list", "daily", "matrix"].forEach((s) => { $(s).hidden = true; });
    $("tabs").hidden = true; closeItem(); banner("");
    $("refresh").hidden = true;
    $("meta").textContent = body.group || "";
    status(el("div", {},
      el("p", { text: body.note }),
      el("button", { type: "button", cls: "primary", text: "⬇️ 下載報告", onclick: downloadReport })));
  }

  // 〔⬇️ 下載報告〕（settlement-report §5.6）：POST /liff/api/report-link 拿 30 分鐘的下載頁連結 →
  // 用外部瀏覽器開（LINE 內建瀏覽器存不了檔）；下載頁上有「網頁版」「Excel」兩顆按鈕。
  let reporting = false;
  async function downloadReport() {
    if (reporting) return;
    reporting = true;
    $("report").disabled = true;
    banner("正在準備下載連結…");
    let res, body;
    try {
      res = await fetch("/liff/api/report-link", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ t: token(), idToken }),
      });
      body = await res.json();
    } catch (e) {
      res = null;
    }
    reporting = false;
    $("report").disabled = false;
    if (!res || !res.ok || !body || !body.page) {
      const msg = res ? (body && body.error) || "拿不到下載連結" : "連不上記帳機器人（機器人主機可能離線），請稍後再按。";
      banner(msg, true);
      return;
    }
    const url = new URL(body.page, location.href).href;
    banner("已在外部瀏覽器開啟下載頁（" + (body.ttlMin || 30) + " 分鐘內有效，請不要轉傳）。沒有跳出來就再按一次〔⬇️ 下載報告〕。");
    // 已在一般瀏覽器（不在 LINE 裡）：同一分頁開，避免非點擊觸發的新分頁被彈出視窗攔截（a=report 自動流程）
    if (DEV || typeof liff === "undefined" || !liff.isInClient()) location.href = url;
    else liff.openWindow({ url, external: true });
  }

  // 卡片上的〔⬇️ 下載報告〕開帳本時帶 a=report：載入後直接進下載流程
  function action() {
    const q = new URLSearchParams(location.search);
    if (q.get("a")) return q.get("a");
    const state = q.get("liff.state");
    return state ? new URLSearchParams(state.replace(/^[^?]*\?/, "")).get("a") : null;
  }

  // 同一個 LIFF app 的子路徑（擁有者後台 /admin、群組管理者邀請 /invite）：liff.line.me/{id}/admin 會先開這頁並帶
  // liff.state=/admin…，liff.init() 會自己轉過去；SDK 沒轉（或本機預覽）就自己轉。只認這兩個路徑。
  function subPage() {
    const st = new URLSearchParams(location.search).get("liff.state") || "";
    return /^\/(admin|invite)(\?[A-Za-z0-9_\-=&%.]*)?$/.test(st) ? st : null;
  }

  async function main() {
    const sub = subPage();
    if (sub) {
      status("開啟中…");
      if (!DEV) { try { await liff.init({ liffId: document.body.dataset.liffId }); } catch (e) { /* 下面自己轉 */ } }
      location.replace("/liff/ledger" + sub);
      return;
    }
    const t = token();
    if (!t) { status("連結不完整，請回群組 @機器人 帳本 重新開啟。"); $("meta").textContent = ""; return; }
    if (DEV) {
      idToken = "dev";
    } else {
      try { await liff.init({ liffId: document.body.dataset.liffId }); }
      catch (e) { status("帳本初始化失敗，請回群組重新開啟。"); return; }
      if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
      idToken = liff.getIDToken();
    }
    document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => show(b.dataset.tab)));
    ["q", "fDate", "fCat", "fWho"].forEach((id) => $(id).addEventListener("input", () => snap && renderList()));
    $("refresh").addEventListener("click", load);
    $("report").addEventListener("click", downloadReport);
    $("report").hidden = false;
    $("sheet").addEventListener("click", (e) => { if (e.target === $("sheet")) closeItem(); });
    await load();
    if (action() === "report" && (snap || reportOnlyShown)) await downloadReport();
  }
  main();
})();
