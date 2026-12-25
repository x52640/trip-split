/* LIFF 記帳表單。送出＝用使用者名義在群組發固定格式文字；機器人照格式記帳。
 * 網址多帶 e=編號（記帳卡〔✏️ 修改〕）＝修改模式：預填這筆帳，送出「✏️ 修改 #N：…｜版本 …」。
 * buildMessage／buildEdit／splitPart 必須跟 app/liff.py 的 format_message／format_edit／split_part 產生完全相同的字串
 * （tests/test_liff.py 會用 node 比對）。
 * 分攤者一律送實際勾的名字：網頁不送「分：全部」（表單打開後名單可能變了；伺服器仍認得手打的「全部」）。
 * 分法（image-custom-split §5.1）：平分／份數／指定金額（空著＝平分剩下的）；修改時照 edit.splitForm 預填，
 * 複雜分法預設保留（送「分：不變」）。每人負擔照 ledger.compute_shares 同一套算法（整數最小單位、最大餘數法、
 * 平手付款人先、再照 member_id），tests/test_split_preview.py 用同一份案例比對 JS 與 Python。
 * 不只一人付（MP-04，只有新增）：「付：」每人一段「小美 2000、阿明 1000」，機器人一位付款人記一筆；
 * 第一位的金額＝總額扣掉別人付的（整數最小單位相減）。每人負擔＝每一筆各自分完再加總，跟入帳一分不差。
 * 提問卡〔📝 用網頁填〕的連結多帶 p、s、c、a、on、d → 預填（prefill，MP-03）。
 * 下面到 module.exports 為止都不碰畫面，tests 用 node 直接呼叫。 */
"use strict";

const PREFIX = "📝 記帳：";
const EDIT_PREFIX = "✏️ 修改 #";
const KEEP = "不變";
const VERSION_WORD = "｜版本 ";
const TRIP_WORD = "｜旅程碼 ";
const BAD_TEXT = /[｜：、\r\n]/;
const MAX_WEIGHT = 20;
const ZERO_HINT = "目前負擔 0：要分就填金額，不分就取消勾選";

function body(e, keepSplit) {
  if (e.payers && e.payers.length < 2) throw new Error("付款人至少要兩位");
  const payers = e.payers || [e.payer];
  const names = payers.concat(keepSplit ? [] : (e.splitters || []));
  if (names.some((n) => !n || BAD_TEXT.test(n))) throw new Error("成員名字含有 ｜ ： 、 或換行，不能用表單記帳");
  if (!keepSplit && !(e.splitters && e.splitters.length)) throw new Error("至少要有一位分攤者");
  const desc = (e.description || "").split(/\s+/).filter(Boolean).join(" ");
  if (BAD_TEXT.test(desc) || desc.length > 40) throw new Error("名目不能有 ｜ ： 、，最多 40 字");
  const split = keepSplit ? KEEP : e.splitters.join("、");
  return (desc ? desc + " " : "") + e.amount + " " + e.currency +
    "｜付：" + payers.join("、") + "｜分：" + split + "｜日期：" + e.date;
}

function buildMessage(e) { return PREFIX + body(e, false); }

function buildEdit(e) {
  if (e.payers) throw new Error("修改一次只能填一位付款人，請重新按〔✏️ 修改〕");
  if (e.tr && !/^[0-9a-z]{1,16}$/.test(e.tr)) throw new Error("旅程碼不對，請重新按〔✏️ 修改〕");
  if (e.ver && !/^[0-9a-f]{10}$/.test(e.ver)) throw new Error("版本記號不對，請重新按〔✏️ 修改〕");
  return EDIT_PREFIX + e.seq + "：" + body(e, !!e.keepSplit) + (e.ver ? VERSION_WORD + e.ver : "") +
    (e.tr ? TRIP_WORD + e.tr : "");
}

/* 「分：」裡的一段（liff.split_part）：名字、名字＋空白＋金額、名字＋空白＋x份數。 */
function splitPart(name, amount, weight) {
  if (amount != null && weight != null) throw new Error("同一個人不能同時寫金額和份數");
  if (amount != null) {
    if (!/^\d+(\.\d+)?$/.test(amount)) throw new Error(`${name} 的金額格式不對`);
    return `${name} ${amount}`;
  }
  if (weight != null) {
    if (!Number.isInteger(weight) || weight < 0 || weight >= 1000) throw new Error(`${name} 的份數格式不對`);
    return `${name} x${weight}`;
  }
  return name;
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

// ---- 幣別與金額（整數最小單位：×100，所有幣別一樣；零小數幣別的單位是 100）----

function rule(data, code) {
  return (data.currencyRules || {})[code] || { decimals: 2, maxMinor: null };
}

function unitOf(data, code) { return rule(data, code).decimals === 0 ? 100 : 1; }

/* ×100 的整數 → 顯示（零小數幣別不帶小數）。 */
function fmt(minor, decimals) {
  const sign = minor < 0 ? "-" : "";
  const v = Math.abs(minor);
  const major = Math.floor(v / 100);
  return sign + (decimals === 0 ? String(major) : major + "." + String(v % 100).padStart(2, "0"));
}

/* 金額字串 →{minor} 或 {error}：empty／format（不是數字或超過兩位小數）／zero／decimals（這個幣別沒有小數）／large。
 * 跟 ledger.parse_amount_minor 同規則（「.00」在零小數幣別可以）。 */
function readMinor(data, text, code) {
  const t = String(text == null ? "" : text).trim();
  if (!t) return { error: "empty" };
  const m = /^(\d+)(?:\.(\d{1,2}))?$/.exec(t);
  if (!m) return { error: "format" };
  if (m[1].replace(/^0+/, "").length > 12) return { error: "large" };
  const minor = Number(m[1]) * 100 + Number((m[2] || "").padEnd(2, "0"));
  if (minor === 0) return { error: "zero" };
  if (minor % unitOf(data, code)) return { error: "decimals" };
  const max = rule(data, code).maxMinor;
  if (max && minor > max) return { error: "large" };
  return { minor };
}

// ---- 分攤算法（ledger.split_weighted／check_split／compute_shares 的 JS 版，結果必須一分不差）----

function payerFirst(ids, payer) {
  return ids.slice().sort((a, b) => ((a !== payer) - (b !== payer)) || (a - b));
}

function sum(xs) { return xs.reduce((a, b) => a + b, 0); }

/* 按份數分：每人 amount × 份數 ÷ 總份數，以 unit 取整，零頭用最大餘數法；餘數平手照付款人先、member_id 遞增。
 * weights：{成員編號: 份數}，沒寫＝1。全部 1 → 跟平分一樣。回傳 [[成員編號, 金額]…]（付款人先、再照編號）。 */
function splitWeighted(amount, ids, payer, weights, unit) {
  if (!ids.length) throw new Error("分攤者不可為空");
  if (new Set(ids).size !== ids.length) throw new Error("分攤者重複");
  if (amount <= 0) throw new Error("金額必須大於 0");
  if (amount % unit) throw new Error("金額不是這個幣別的最小單位");
  const units = amount / unit;
  const ordered = payerFirst(ids, payer);
  const w = ordered.map((m) => (weights && weights[m] != null ? weights[m] : 1));
  const totalW = sum(w);
  const rem = w.map((x) => (units * x) % totalW);
  const base = w.map((x, i) => (units * x - rem[i]) / totalW);
  const left = units - sum(base);
  // 餘數大的先拿；平手照 ordered 的順序（Array.prototype.sort 是穩定排序）
  ordered.map((_, i) => i).sort((i, j) => rem[j] - rem[i]).slice(0, left).forEach((i) => { base[i] += 1; });
  return ordered.map((m, i) => [m, base[i] * unit]);
}

/* 逐項分的帳（item_split.item_split 的 JS 版）：總額照整數權重分，最大餘數、平手付款人先再照編號。
 * weights＝{編號: 整數（可以是字串）}；權重可能很大，用 BigInt 才不會算錯。回傳 [[成員編號, 金額]…]。 */
function splitBig(total, weights, payer, unit) {
  const ids = payerFirst(Object.keys(weights).map(Number), payer);
  const add = (a, b) => a + b;
  const w = ids.map((m) => BigInt(weights[m]));
  const W = w.reduce(add), units = BigInt(total / unit);
  const got = w.map((x) => units * x / W), rem = w.map((x) => units * x % W);
  const left = Number(units - got.reduce(add));
  ids.map((_, i) => i).sort((i, j) => (rem[i] < rem[j]) - (rem[i] > rem[j])).slice(0, left)
    .forEach((i) => { got[i] += BigInt(1); });
  return ids.map((m, i) => [m, Number(got[i]) * unit]);
}

function isSpecial(split) {
  return !!(split && ((split.portions && split.portions.length) ||
    (split.rest_weights && Object.keys(split.rest_weights).length)));
}

function portionTotal(p) {
  if (p.per_member) return p.amount * sum(p.members.map((m) => (p.weights && p.weights[m]) || 1));
  return p.amount;
}

function splitMembers(split) {
  const out = [];
  (split.portions || []).forEach((p) => p.members.forEach((m) => out.push(m)));
  (split.rest || []).forEach((m) => out.push(m));
  return Array.from(new Set(out));
}

function checkWeights(weights, members) {
  Object.keys(weights || {}).forEach((k) => {
    const w = weights[k];
    if (!members.includes(Number(k))) throw new Error("份數要寫給這一組裡的人");
    if (!Number.isInteger(w) || w < 1 || w > MAX_WEIGHT) throw new Error(`份數要是 1–${MAX_WEIGHT} 的整數`);
  });
}

/* ledger.check_split：不合 → Error（訊息給使用者看）。money＝金額顯示函式。 */
function checkSplit(amount, ids, split, unit, money) {
  if (!ids.length) throw new Error("分攤者不可為空");
  if (new Set(ids).size !== ids.length) throw new Error("分攤者重複");
  if (amount <= 0) throw new Error("金額必須大於 0");
  if (amount % unit) throw new Error("這個幣別沒有小數");
  if (!isSpecial(split)) return;
  const portions = split.portions || [], rest = split.rest || [];
  portions.forEach((p) => {
    if (!p.members.length || new Set(p.members).size !== p.members.length) throw new Error("指定金額要寫給誰（不能空白或重複）");
    if (p.amount <= 0) throw new Error("指定的金額必須大於 0");
    if (p.amount % unit) throw new Error(`指定的金額 ${money(p.amount)} 有小數，這個幣別沒有小數`);
    checkWeights(p.weights, p.members);
  });
  if (new Set(rest).size !== rest.length) throw new Error("分攤者重複");
  checkWeights(split.rest_weights, rest);
  const members = splitMembers(split);
  if (members.length !== ids.length || members.some((m) => !ids.includes(m))) throw new Error("指定金額的人必須是分攤者");
  const taken = sum(portions.map(portionTotal));
  if (rest.length && taken >= amount) {
    throw new Error(`指定的金額加起來 ${money(taken)}，已經不少於總額 ${money(amount)}，其他人分不到`);
  }
  if (!rest.length && taken !== amount) {
    throw new Error(`指定的金額加起來 ${money(taken)}，跟總額 ${money(amount)} 不同`);
  }
}

/* compute_shares ＋每人的組成（複雜分法顯示「120.00＋平分 65.00」用）。
 * split 的成員編號是數字；weights 的 key 可以是字串（JSON）。 */
function computeDetail(amount, ids, payer, split, unit, money) {
  money = money || ((v) => fmt(v, unit === 100 ? 0 : 2));
  checkSplit(amount, ids, split, unit, money);
  const parts = {};
  ids.forEach((m) => { parts[m] = []; });
  if (!isSpecial(split)) {
    const shares = splitWeighted(amount, ids, payer, null, unit);
    shares.forEach(([m, v]) => parts[m].push({ kind: "rest", minor: v }));
    return { shares, parts };
  }
  const portions = split.portions || [], rest = split.rest || [];
  const total = {};
  ids.forEach((m) => { total[m] = 0; });
  const add = (m, v, kind) => { total[m] += v; parts[m].push({ kind, minor: v }); };
  portions.forEach((p) => {
    if (p.per_member) p.members.forEach((m) => add(m, p.amount * ((p.weights && p.weights[m]) || 1), "portion"));
    else splitWeighted(p.amount, p.members, payer, p.weights, unit).forEach(([m, v]) => add(m, v, "portion"));
  });
  if (rest.length) {
    const taken = sum(portions.map(portionTotal));
    splitWeighted(amount - taken, rest, payer, split.rest_weights, unit).forEach(([m, v]) => add(m, v, "rest"));
  }
  return { shares: payerFirst(ids, payer).map((m) => [m, total[m]]), parts };
}

function computeShares(amount, ids, payer, split, unit) {
  return computeDetail(amount, ids, payer, split, unit).shares;
}

/* per_member 的 portion 攤成每人一份（金額 × 他的份數）：表單預填會把它展開成指定金額，比「有沒有變」前先攤平。 */
function flatSplit(split) {
  if (!isSpecial(split)) return split;
  const portions = [];
  (split.portions || []).forEach((p) => {
    if (p.per_member) p.members.forEach((m) => portions.push({ amount: p.amount * ((p.weights && p.weights[m]) || 1), members: [m] }));
    else if (p.members.length === 1) portions.push({ amount: p.amount, members: p.members });   // 一人一組的份數沒有作用
    else portions.push(p);
  });
  return Object.assign({}, split, { portions });
}

/* ledger.split_key：比「分法有沒有變」（人、每組金額、份數、per_member、rest；順序不算）。 */
function splitKey(ids, split) {
  const num = (a, b) => a - b;
  const w = (x) => Object.keys(x || {}).filter((k) => x[k] !== 1).map((k) => [Number(k), x[k]]).sort((a, b) => a[0] - b[0]);
  if (!isSpecial(split)) return JSON.stringify([ids.map(Number).sort(num)]);
  const portions = (split.portions || []).map((p) => JSON.stringify(
    [p.amount, p.members.slice().sort(num), !!p.per_member, w(p.weights)])).sort();
  return JSON.stringify([ids.map(Number).sort(num), portions, (split.rest || []).slice().sort(num), w(split.rest_weights)]);
}

// ---- 表單狀態 ----

/* 成員編號 → 名字（啟用成員、修改時這筆的停用分攤者與原付款人）。 */
function nameOf(data, id) {
  const ed = data.edit;
  const s = String(id);
  const m = data.members.find((x) => String(x.id) === s) ||
    (ed && (ed.inactive || []).find((x) => String(x.id) === s)) ||
    (ed && String(ed.payer.id) === s ? ed.payer : null);
  if (!m) throw new Error("名單有變動，請關掉表單重新開啟");
  return m.name;
}

/* 打開表單時分法的狀態：新帳＝平分、預設名單；修改＝照 edit.splitForm（伺服器算好能不能還原）。
 * mode：equal／weights／amounts／complex；weights {編號: 份數}；amounts {編號: 金額字串（空＝平分剩下）}。 */
function initialForm(data) {
  const ed = data.edit;
  const out = { mode: "equal", picked: initialPicked(data), weights: {}, amounts: {}, zero: [] };
  if (!ed || !ed.splitForm) return out;
  out.mode = ed.splitForm.mode;
  const dec = rule(data, ed.currency).decimals;
  (ed.splitForm.people || []).forEach((p) => {
    if (p.weight != null) out.weights[p.id] = p.weight;
    if (p.minor !== undefined) out.amounts[p.id] = p.minor == null ? "" : fmt(p.minor, dec);
  });
  return out;
}

/* 複雜分法要列出來的人：這筆的分攤者；逐項分的帳＝有權重的人（現在 0 元、改總額後才有錢的人也要在）。 */
function complexIds(ed) {
  return (ed.itemWeights ? Object.keys(ed.itemWeights) : ed.splitters).map(Number);
}

/* 複雜分法按〔改用指定金額〕〔改用份數〕〔改成平分〕：照這筆原本的分攤者換成新的表單狀態。
 * 指定金額填每人目前負擔（表單上的總額能重算就用重算的，否則用開表單時的份額）；負擔 0 的人列在 zero。 */
function convertComplex(data, f, target) {
  const ed = data.edit;
  const ids = complexIds(ed);
  const out = { mode: target, picked: ids.map(String), weights: {}, amounts: {}, zero: [] };
  ids.forEach((m) => { out.weights[m] = 1; });
  if (target !== "amounts") return out;
  const dec = rule(data, f.currency).decimals;
  const p = preview(data, Object.assign({}, f, { mode: "complex" }));
  const shares = new Map(p.ok ? p.shares : ed.shares.map((s) => [s.id, s.minor]));
  ids.forEach((m) => {
    const v = shares.get(m) || 0;                      // 逐項分現在 0 元的人不在 ed.shares 裡
    out.amounts[m] = fmt(v, v % 100 ? 2 : dec);       // 換成零小數幣別而舊份額有小數：照樣顯示，讓檢查擋下請他改
    if (v === 0) out.zero.push(String(m));
  });
  return out;
}

// ---- 誰付的（MP-04）。pays＝[{id, amount}…]，第一位的金額用算的、不看 amount ----

/* 第 i 位付款人的選單：所有成員（修改時加上這筆原本的付款人），扣掉別行已經選的人。 */
function payerOptions(data, pays, i) {
  const all = data.members.map((m) => String(m.id));
  if (data.edit && !all.includes(String(data.edit.payer.id))) all.push(String(data.edit.payer.id));
  return all.filter((id) => !pays.some((p, k) => k !== i && String(p.id) === id));
}

/* 〔＋ 還有別人付〕：多一位還沒選到的人。修改一次只改一筆、或人都選完了 → null（不出按鈕）。 */
function addPayer(data, pays) {
  const free = data.edit ? [] : payerOptions(data, pays, -1);
  return free.length ? pays.concat([{ id: free[0], amount: "" }]) : null;
}

/* 付多少的寫法：整數不帶小數（2000），有零頭才寫（2000.50）。 */
function plain(minor) { return fmt(minor, minor % 100 ? 2 : 0); }

/* 不只一人付時各付多少。total＝總額（最小單位；還沒填或填錯＝0）。回傳：
 * left（第一位付的；算不出來＝null）／reason、quiet（同 preview）／list [[編號, 金額]…]、segments（「付：」每人一段）。 */
function readPays(data, f, total) {
  const out = { left: null, reason: null, quiet: false, list: null, segments: null };
  const read = f.others.map((o) => ({ id: Number(o.id), text: String(o.amount == null ? "" : o.amount).trim() }))
    .map((o) => Object.assign(o, readMinor(data, o.text, f.currency)));
  const first = Number(f.payer);
  if (new Set([first].concat(read.map((o) => o.id))).size !== read.length + 1) { out.reason = "付款人重複"; return out; }
  const bad = read.find((o) => o.error && o.error !== "empty");
  if (bad) {
    const name = nameOf(data, bad.id);
    out.reason = {
      format: `${name} 付的金額格式不對（最多兩位小數，不要逗號）`,
      zero: `${name} 付的金額要大於 0`,
      decimals: `${name} 付的金額有小數，${(data.currencyNames || {})[f.currency] || f.currency}沒有小數`,
      large: `${name} 付的金額超過上限`,
    }[bad.error];
    return out;
  }
  if (!total) return out;
  out.left = total - sum(read.map((o) => o.minor || 0));
  if (read.some((o) => o.error)) { out.reason = "先填每個人付多少"; out.quiet = true; return out; }
  if (out.left < 0) { out.reason = `付的錢超過總額 ${plain(total)}`; return out; }
  if (out.left === 0) { out.reason = `${nameOf(data, first)} 沒有付錢，請換人或改金額`; return out; }
  out.list = [[first, out.left]].concat(read.map((o) => [o.id, o.minor]));
  out.segments = [splitPart(nameOf(data, first), plain(out.left), null)]
    .concat(read.map((o) => splitPart(nameOf(data, o.id), o.text, null)));
  return out;
}

/* 表單上的值 → 即時核對。f＝{amount, currency, payer, mode, picked（勾的編號，照畫面順序）, weights, amounts}；
 * 沒給 mode／weights／amounts 就照 initialForm。others＝第一位以外的付款人 [{id, amount}…]（沒有＝一人付）。回傳：
 *   ok／reason（不能送出的原因）／quiet（金額還空著：原因不出紅字）／summary、summaryErr（上方那一行）／rows {編號: {minor, rest, parts}}／
 *   shares [[編號, 金額]…]／ids、split（要送的分法）／segments（「分：」每人一段）／keep（複雜分法保留）／
 *   pay（不只一人付時的 readPays；一人付＝null）。 */
function preview(data, f) {
  const ed = data.edit;
  const init = initialForm(data);
  const mode = f.mode || init.mode;
  const weights = f.weights || init.weights;
  const amounts = f.amounts || init.amounts;
  const code = f.currency;
  const dec = rule(data, code).decimals;
  const unit = unitOf(data, code);
  const money = (v) => fmt(v, dec);
  const curName = (data.currencyNames || {})[code] || code;
  const out = { ok: false, reason: null, summary: "", summaryErr: false, rows: {}, shares: null, pay: null,
    ids: [], split: null, segments: null, keep: mode === "complex" };
  const fail = (reason, summary, err) => {
    out.reason = reason;
    if (summary != null) { out.summary = summary; out.summaryErr = err !== false; }
    return out;
  };
  const payer = Number(f.payer);
  const total = readMinor(data, f.amount, code);
  if (f.others && f.others.length) out.pay = readPays(data, f, total.minor || 0);
  const totalWhy = {
    empty: "先填金額", format: "金額要大於 0，最多兩位小數（不要逗號）", zero: "金額要大於 0",
    decimals: `${curName}沒有小數，金額請填整數`, large: `金額超過上限（${code} 每筆最多 ${money(rule(data, code).maxMinor || 0)}）`,
  };

  if (mode === "complex") {
    out.ids = complexIds(ed);
    out.split = ed.splitSpec;
    if (total.error) { out.quiet = total.error === "empty"; return fail(totalWhy[total.error], total.error === "empty" ? "填了金額就會算出每人負擔" : null, false); }
    if (ed.itemWeights) {
      // 總額、幣別、付款人都沒動 → 伺服器不重算，顯示現在的份額（有人停用後重算可能差零頭）
      const same = total.minor === readMinor(data, ed.amount, ed.currency).minor && code === ed.currency &&
        payer === Number(ed.payer.id);
      const got = new Map(same ? ed.shares.map((s) => [s.id, s.minor]) : splitBig(total.minor, ed.itemWeights, payer, unit));
      out.shares = payerFirst(out.ids, payer).map((m) => [m, got.get(m) || 0]);
      out.shares.forEach(([m, v]) => { out.rows[m] = { minor: v, rest: false, parts: null }; });
      out.ok = true;
      return out;
    }
    let d;
    try { d = computeDetail(total.minor, out.ids, payer, ed.splitSpec, unit, money); }
    catch (e) { return fail(`${e.message}：請用下面的按鈕換一種分法`, `${e.message}`); }
    out.shares = d.shares;
    d.shares.forEach(([m, v]) => {
      const ps = d.parts[m];
      const label = ps.length > 1 ? ps.map((p) => (p.kind === "rest" ? "平分 " : "") + money(p.minor)).join("＋") : null;
      out.rows[m] = { minor: v, rest: false, parts: label };
    });
    out.ok = true;
    return out;
  }

  const ids = (f.picked || []).map(Number);
  out.ids = ids;
  if (!ids.length) return fail("至少勾一位分攤者", "至少勾一位");
  const original = ed ? ed.splitters.map(Number) : [];
  const gone = ed ? (ed.inactive || []).map((x) => Number(x.id)) : [];
  if (ids.some((m) => gone.includes(m) && !original.includes(m))) return fail("已停用的成員不能新加進來", null);
  const subset = ed && ids.every((m) => original.includes(m));    // 修改：名單是原本的子集 → 不套目前上限（§5.0）
  if (!subset && ids.length > data.maxSplit) return fail(`每筆最多 ${data.maxSplit} 人分`, null);

  // 每人一段 → 分法（ledger.person_split）
  const fixed = {};
  const restW = {};
  const segs = [];
  for (const m of ids) {
    const name = nameOf(data, m);
    if (mode === "weights") {
      const w = weights[m] == null ? 1 : weights[m];
      if (!Number.isInteger(w) || w < 1 || w > MAX_WEIGHT) return fail(`${name} 的份數要是 1–${MAX_WEIGHT}`, null);
      if (w !== 1) restW[m] = w;
      segs.push(w !== 1 ? splitPart(name, null, w) : name);
    } else if (mode === "amounts") {
      const text = String(amounts[m] == null ? "" : amounts[m]).trim();
      const r = readMinor(data, text, code);
      if (r.error && r.error !== "empty") {
        const why = {
          format: `${name} 的金額格式不對（最多兩位小數，不要逗號）`,
          zero: `${name} 填了 0：要分就填金額，不分就取消勾選`,
          decimals: `${name} 的金額有小數，${curName}沒有小數`,
          large: `${name} 的金額超過上限`,
        }[r.error];
        return fail(why, null);
      }
      if (r.minor) fixed[m] = r.minor;
      segs.push(r.minor ? splitPart(name, text, null) : name);
    } else {
      segs.push(name);
    }
  }
  out.segments = segs;
  Object.keys(fixed).forEach((m) => { out.rows[m] = { minor: fixed[m], rest: false, parts: null }; });   // 對不上時也顯示填的數字
  const portions = ids.filter((m) => fixed[m]).map((m) => ({ amount: fixed[m], members: [m] }));
  const rest = ids.filter((m) => !fixed[m]);
  const split = { portions, rest };
  if (Object.keys(restW).length) split.rest_weights = restW;
  out.split = isSpecial(split) ? split : null;

  // 撞名（ISS-0011）：組出的一段剛好是另一位成員的完整名字 → 伺服器會整段當成那個人
  const scope = ed && ed.nameIds ? Object.keys(ed.nameIds) : data.members.map((x) => x.name);   // 伺服器用原名精確比對
  const paySegs = (out.pay && out.pay.segments) || [];
  const said = ids.map((m, i) => [m, segs[i]]).concat(paySegs.map((s, i) => [out.pay.list[i][0], s]));
  for (const [m, seg] of said) {
    if (seg !== nameOf(data, m) && scope.includes(seg.trim())) {     // 伺服器去掉前後空白再比
      out.collision = `${seg} 跟另一位成員的名字一樣，請先幫那位設暱稱`;
      break;
    }
  }

  if (total.error) { out.quiet = total.error === "empty"; return fail(totalWhy[total.error], total.error === "empty" ? "填了金額就會算出每人負擔" : null, false); }
  const T = total.minor;
  if (out.pay && mode === "amounts") return fail("不只一人付的時候只能平分或照份數分", null);

  if (mode === "amounts") {
    const S = sum(Object.values(fixed));
    const empties = rest.length;
    if (!empties && S !== T) {
      const diff = S > T ? `多了 ${money(S - T)}` : `少了 ${money(T - S)}`;
      return fail(`每個人都填了金額，加總要剛好等於總額 ${money(T)}`, `${diff}：你填的加總 ${money(S)}，總額 ${money(T)}`);
    }
    if (empties && S > T) {
      return fail(`指定的金額加起來 ${money(S)}，超過總額 ${money(T)}`, `多了 ${money(S - T)}：你填的加總 ${money(S)}，總額 ${money(T)}`);
    }
    if (empties && S === T) {
      return fail(`已經分完了，空著的 ${empties} 人分不到：請幫他們填金額，或取消勾選`,
        `已指定 ${money(S)}／總額 ${money(T)}，空著的 ${empties} 人分不到`);
    }
  }

  // 不只一人付：一位付款人記一筆，各自分完再加總（零頭跟著各自的付款人走）。金額還沒填好 → 先照總額分給他看
  const bills = (out.pay && out.pay.list) || [[payer, T]];
  let d;
  try {
    const each = bills.map(([who, v]) => new Map(computeDetail(v, ids, who, out.split, unit, money).shares));
    d = { shares: payerFirst(ids, payer).map((m) => [m, sum(each.map((s) => s.get(m)))]) };
  } catch (e) { return fail(e.message, null); }
  out.shares = d.shares;
  d.shares.forEach(([m, v]) => { out.rows[m] = { minor: v, rest: mode === "amounts" && !fixed[m], parts: null }; });
  const vals = d.shares.map(([, v]) => v);
  if (mode === "equal") {
    const lo = Math.min(...vals), hi = Math.max(...vals);
    out.summary = `${ids.length} 人平分，每人 ${money(lo)}` + (hi !== lo ? `～${money(hi)}` : "");
  } else if (mode === "weights") {
    const W = sum(ids.map((m) => restW[m] || 1));
    const even = bills.every(([, v]) => (v / unit) % W === 0);
    out.summary = `共 ${W} 份，每份` + (even ? " " : "約 ") + money(Math.floor(T / unit / W) * unit);
  } else {
    const S = sum(Object.values(fixed));
    out.summary = rest.length ? `已指定 ${money(S)}／總額 ${money(T)}，剩下 ${money(T - S)} 由 ${rest.length} 人平分`
      : `已指定 ${money(S)}／總額 ${money(T)}，剛好分完`;
  }
  if (out.pay && out.pay.reason) { out.quiet = out.pay.quiet; return fail(out.pay.reason, null); }
  out.ok = true;
  return out;
}

/* 複雜分法「目前的分法：…」：伺服器的說明含當時的金額；表單上的總額或幣別改了 → 註明那是原本總額時的說明。
 * 逐項分的說明只寫誰吃什麼、沒有金額，不用註明。 */
function complexText(data, f) {
  const ed = data.edit;
  const text = ed.splitText || "";
  const same = readMinor(data, f.amount, f.currency).minor === readMinor(data, ed.amount, ed.currency).minor &&
    f.currency === ed.currency;
  return same || ed.itemWeights ? text : `${text}（這是原本總額 ${ed.amount} ${ed.currency} 時的說明，每人負擔照下面重算）`;
}

/* 表單上的值 → 要送出的固定格式訊息。f＝{amount, description, currency, payer（成員編號）, picked（勾的成員編號）,
 * date, mode?, weights?, amounts?, others?}。填得不對就丟 Error（訊息直接顯示）。
 * 修改：分法跟這筆現在的一樣（人、金額、份數、rest 都比；複雜分法沒轉換）→ 送「分：不變」；一律帶版本記號。
 * 逐項分的帳轉成別的分法就不再是逐項分：每人金額剛好一樣也要送出新分法，不然換付款人時會照品項重算、跟畫面差零頭。 */
function compose(data, f) {
  const ed = data.edit;
  const amount = f.amount.trim();
  if (!/^\d+(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0) throw new Error("金額要大於 0，最多兩位小數（不要逗號）");
  const p = preview(data, f);
  if (!p.ok) throw new Error(p.reason);
  if (!f.date) throw new Error("請選日期");
  let keep = !!ed && (p.keep || (!ed.itemWeights && splitKey(p.ids, p.split) === splitKey(ed.splitters, flatSplit(ed.splitSpec))));
  if (keep && !p.keep && isSpecial(ed.splitSpec)) {
    // 表單上的分法跟原本的一樣：原分法照表單上的幣別再驗一次；驗不過（例：原本每份 0.50，改成日圓）就改送表單上的新分法
    const unit = unitOf(data, f.currency);
    try {
      computeDetail(readMinor(data, amount, f.currency).minor, ed.splitters.map(Number), Number(f.payer), ed.splitSpec, unit,
        (v) => fmt(v, rule(data, f.currency).decimals));
    } catch (e) { keep = false; }
  }
  if (!keep && p.collision) throw new Error(p.collision);     // 撞名只看真的要送出的新分法（ISS-0011）
  const entry = {
    description: f.description, amount, currency: f.currency,
    payer: nameOf(data, f.payer), payers: p.pay ? p.pay.segments : null, splitters: keep ? null : p.segments, date: f.date,
  };
  return ed ? buildEdit(Object.assign(entry, { seq: ed.seq, keepSplit: keep, tr: ed.tr || null, ver: ed.ver || null }))
    : buildMessage(entry);
}

/* 提問卡〔📝 用網頁填〕帶來的內容（MP-03；liff.prefill_url）→ 表單一開始的樣子。只有新增能用，只是預填、不會送出。
 * q＝{p, s, c, a, on, d}（網址參數，沒有＝null）。任何一項不合法就不帶，而且留下「一定要自己填」的空格，不能變成別的意思：
 *   付款人不合法（例：名單變了）→ 總額也不帶；各人付的加起來不等於總額 → 只帶人，每個人付多少空著（不然第一位會被
 *   算成總額減別人，看起來很正常卻是錯的）；誰分不合法 → 一個都不勾。 */
function prefill(data, q) {
  const out = { pays: null, picked: null, currency: null, amount: null, date: null, description: null };
  const ids = data.members.map((m) => String(m.id));
  const fits = (xs) => xs.every((id) => ids.includes(id)) && new Set(xs).size === xs.length;
  if (data.edit) return out;
  if (q.s) { const s = q.s.split("-"); out.picked = fits(s) ? s : []; }
  if (q.c && data.currencies.includes(q.c)) out.currency = q.c;
  if (/^\d{4}-\d{2}-\d{2}$/.test(q.on || "") && !Number.isNaN(Date.parse(q.on))) out.date = q.on;
  const desc = (q.d || "").split(/\s+/).filter(Boolean).join(" ");
  if (desc && desc.length <= data.maxDescription && !BAD_TEXT.test(desc)) out.description = desc;
  const people = (q.p || "").split("_").map((x) => { const [id, amount] = x.split("-"); return { id, amount: amount || "" }; });
  if (people.length < 2 || !fits(people.map((p) => p.id))) return out;
  const paid = people.map((p) => readMinor(data, p.amount, out.currency).minor);
  const total = out.currency ? readMinor(data, q.a, out.currency).minor : null;
  if (total) out.amount = q.a;
  const same = total && sum(paid) === total;             // 有一位沒寫或不合法 → 加起來是 NaN，也算不等於
  out.pays = people.map((p, i) => ({ id: p.id, amount: same && i ? p.amount : "" }));
  return out;
}

if (typeof module !== "undefined") {
  module.exports = { prefill, buildMessage, buildEdit, splitPart, initialPicked, quickPicks, compose, preview, initialForm,
    convertComplex, computeShares, splitWeighted, splitBig, splitKey, flatSplit, complexText, readMinor, fmt, payerOptions, addPayer };
}

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  let data = null;
  let quick = null;
  let st = null;              // 分法狀態：{mode, picked:Set, weights, amounts, zero:Set}
  let pays = [];              // 誰付的：[{id, amount}…]，平常只有一位
  let order = [];             // 名單順序（編號字串）：打開時勾的人在前，之後不再變
  let sending = false;        // 送出中：refresh 不重新啟用送出鈕（避免送兩次）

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

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function option(value, text) {
    const o = document.createElement("option");
    o.value = value; o.textContent = text;
    return o;
  }

  function fields() {
    return {
      amount: $("amount").value, description: $("desc").value, currency: $("currency").value,
      payer: pays[0].id, others: pays.slice(1), date: $("date").value, mode: st.mode,
      picked: order.filter((id) => st.picked.has(id)), weights: st.weights, amounts: st.amounts,
    };
  }

  const isGone = (id) => !!data.edit && (data.edit.inactive || []).some((x) => String(x.id) === id) &&
    !data.members.some((m) => String(m.id) === id);

  function setState(s) {
    st = { mode: s.mode, picked: new Set(s.picked.map(String)), weights: Object.assign({}, s.weights),
      amounts: Object.assign({}, s.amounts), zero: new Set(s.zero || []) };
  }

  /* 誰付的：一位＝一個選單；不只一位＝每人一行，第一位的金額是算出來的、其他人填金額＋×。 */
  function buildPays() {
    const box = $("pays");
    box.textContent = "";
    const multi = pays.length > 1;
    pays.forEach((p, i) => {
      const row = el("div", multi ? "pay" : "pay one");
      const sel = document.createElement("select");
      sel.id = i ? "payer" + i : "payer";
      if (i) sel.setAttribute("aria-label", "還有誰付");
      payerOptions(data, pays, i).forEach((id) => {
        // 代加入的人：名字旁多一行說明（「阿明負責」）；選單的值是成員編號，送出時換回原本的名字
        const m = data.members.find((x) => String(x.id) === id);
        sel.append(option(id, m && m.note ? `${m.name}（${m.note}）` : nameOf(data, id)));
      });
      sel.value = p.id;
      sel.addEventListener("change", () => { p.id = sel.value; if (multi) buildPays(); refresh(); });   // 一人付不重畫：選單可能還開著
      row.append(sel);
      if (i) {
        const inp = document.createElement("input");
        inp.type = "text"; inp.inputMode = "decimal"; inp.autocomplete = "off"; inp.placeholder = "付多少";
        inp.setAttribute("aria-label", `${nameOf(data, p.id)} 付多少`);
        inp.value = p.amount;
        inp.addEventListener("input", () => { p.amount = inp.value; refresh(); });
        const x = el("button", "x", "×");
        x.type = "button";
        x.setAttribute("aria-label", `移除 ${nameOf(data, p.id)}`);
        x.addEventListener("click", () => { pays.splice(i, 1); buildPays(); buildRows(); });
        row.append(inp, x);
      } else if (multi) {
        row.append(el("span", "auto"), el("span"));
      }
      box.append(row);
    });
    $("addPay").hidden = !addPayer(data, pays);
  }

  /* 名單整個重畫（換分法、勾選、轉換時）；打字時只更新數字（refresh），不重畫，免得輸入框失去焦點。 */
  function buildRows() {
    const box = $("members");
    box.textContent = "";
    const complex = st.mode === "complex";
    $("splitHead").hidden = complex;
    $("modeSeg").hidden = complex;
    $("complexBox").hidden = !complex;
    $("convert").hidden = !complex;
    const multi = pays.length > 1;                // 不只一人付：只有平分、份數
    $("modeSeg").classList.toggle("two", multi);
    document.querySelectorAll("#modeSeg button").forEach((b) => {
      b.classList.toggle("on", b.dataset.mode === st.mode);
      b.hidden = multi && b.dataset.mode === "amounts";
    });
    const ids = complex ? complexIds(data.edit).map(String) : order;
    ids.forEach((id, i) => {
      const row = el("div", "prow");
      row.dataset.id = id;
      if (i === ids.length - 1) row.classList.add("last");
      const on = complex || st.picked.has(id);
      const who = el("span", on ? "who" : "who off");
      const label = el(complex ? "span" : "label");
      label.textContent = nameOf(data, id);
      const m = data.members.find((x) => String(x.id) === id);
      if (m && m.note) label.append(el("small", "rs", m.note));
      if (isGone(id)) label.append(el("span", "tag", "已停用"));
      who.append(label);
      if (complex) {
        row.classList.add("plain");
        who.append(el("span", "rs parts"));
        row.append(who, el("span", "sh"));
        box.append(row);
        return;
      }
      const chk = document.createElement("input");
      chk.type = "checkbox"; chk.id = "m" + id; chk.checked = on;
      label.htmlFor = chk.id;
      chk.addEventListener("change", () => {
        if (chk.checked) st.picked.add(id); else st.picked.delete(id);
        buildRows();
      });
      const ctl = el("span", "ctl");
      if (on && st.mode === "weights") {
        const w = st.weights[id] || 1;
        const minus = el("button", null, "−"), plus = el("button", null, "+"), n = el("b", null, String(w));
        minus.type = plus.type = "button";
        minus.setAttribute("aria-label", `${label.textContent} 少一份`);
        plus.setAttribute("aria-label", `${label.textContent} 多一份`);
        minus.disabled = w <= 1; plus.disabled = w >= MAX_WEIGHT;
        const step = (d) => {
          const v = Math.min(MAX_WEIGHT, Math.max(1, (st.weights[id] || 1) + d));
          st.weights[id] = v; n.textContent = String(v);
          minus.disabled = v <= 1; plus.disabled = v >= MAX_WEIGHT;
          refresh();
        };
        minus.addEventListener("click", () => step(-1));
        plus.addEventListener("click", () => step(1));
        ctl.className = "ctl st";
        ctl.append(minus, n, plus);
      } else if (on && st.mode === "amounts") {
        const inp = document.createElement("input");
        inp.className = "am"; inp.type = "text"; inp.inputMode = "decimal"; inp.autocomplete = "off";
        inp.placeholder = "平分剩下";
        inp.setAttribute("aria-label", `${label.textContent} 的金額`);
        inp.value = st.amounts[id] || "";
        inp.addEventListener("input", () => { st.amounts[id] = inp.value; refresh(); });
        ctl.append(inp);
      }
      row.append(chk, who, ctl, el("span", on ? "sh" : "sh off", on ? "" : "—"));
      box.append(row);
      const warn = el("p", "warn rowwarn");
      warn.dataset.for = id;
      warn.hidden = true;
      box.append(warn);
    });
    const notes = [];
    if (complex) notes.push("送出時保留這個分法；總額改了會照新總額重算每人負擔。");
    else {
      if (st.mode === "amounts") notes.push("金額空著的人，平分剩下的錢。");
      if (ids.some(isGone)) notes.push("已停用的人可以保留或取消勾選，不能新加進來。");
    }
    $("splitNote").textContent = notes.join("\n");
    $("splitNote").hidden = !notes.length;
    refresh();
  }

  function refreshToggle() {
    if (!quick) return;
    const active = order.filter((id) => !isGone(id));
    const all = active.every((id) => st.picked.has(id));
    $("toggleAll").textContent = all ? "全不選" : quick.allLabel;
  }

  /* 數字、核對那一行、送出鈕：每次輸入都重算。 */
  function refresh() {
    const f = fields();
    let p;
    try { p = preview(data, f); }
    catch (e) { p = { ok: false, reason: e.message, summary: "", rows: {} }; }
    const dec = rule(data, f.currency).decimals;
    if (st.mode === "complex") $("complexText").textContent = complexText(data, f);
    $("splitSum").textContent = p.summary;
    $("splitSum").classList.toggle("err", !!p.summaryErr);
    $("splitSum").hidden = !p.summary;
    document.querySelectorAll("#members .prow").forEach((row) => {
      const id = row.dataset.id;
      const sh = row.querySelector(".sh");
      const on = st.mode === "complex" || st.picked.has(id);
      if (!on) return;
      const r = p.rows[Number(id)];
      sh.textContent = "";
      if (r && r.rest) sh.append(el("span", "rs", "剩下平分"));
      sh.append(document.createTextNode(r ? fmt(r.minor, dec) : "—"));
      const parts = row.querySelector(".parts");
      if (parts) { parts.textContent = r && r.parts ? r.parts : ""; parts.hidden = !(r && r.parts); }
    });
    document.querySelectorAll("#members .rowwarn").forEach((w) => {
      const id = w.dataset.for;
      const zero = st.mode === "amounts" && st.picked.has(id) && st.zero.has(id) &&
        readMinor(data, st.amounts[id], f.currency).error === "zero";
      w.textContent = zero ? ZERO_HINT : "";
      w.hidden = !zero;
    });
    const auto = document.querySelector("#pays .auto");
    if (auto) {
      const left = p.pay ? p.pay.left : null;
      auto.textContent = left > 0 ? plain(left) : "—";
      auto.classList.toggle("bad", left !== null && left <= 0);
    }
    if (!data.edit && !sending) $("submit").textContent = pays.length > 1 ? `送出（記成 ${pays.length} 筆）` : "送出";
    let why = p.ok ? "" : p.reason;
    if (p.ok) { try { compose(data, f); } catch (e) { why = e.message; } }
    $("why").textContent = why;
    $("why").hidden = !why || !!p.quiet;     // 金額還空著：不出紅字（核對那一行已有灰字提示），按鈕照樣停用
    $("submit").disabled = !!why || sending;
    refreshToggle();
  }

  function render() {
    const names = data.currencyNames || {};
    data.currencies.forEach((c) => $("currency").append(option(c, names[c] ? c + " " + names[c] : c)));
    $("currency").value = data.defaultCurrency;
    const ed = data.edit;
    quick = quickPicks(data);
    if (quick.usual) { $("pickUsual").textContent = quick.usualLabel; $("pickUsual").hidden = false; }
    pays = [{ id: String(ed ? ed.payer.id : data.me), amount: "" }];
    $("date").value = data.today;
    $("desc").maxLength = data.maxDescription;
    if (ed) {                                   // 修改模式：照這筆帳預填
      document.title = `修改 #${ed.seq}`;
      $("title").textContent = `✏️ 修改 #${ed.seq}`;
      $("submit").textContent = "送出修改";
      $("fallbackHint").textContent = "貼到群組送出就會修改這筆（不用 @ 機器人）。";
      $("amount").value = ed.amount;
      if (!data.currencies.includes(ed.currency)) $("currency").append(option(ed.currency, ed.currency));
      $("currency").value = ed.currency;
      $("desc").value = ed.description;
      if (ed.merchant) { $("merchant").textContent = `店家：${ed.merchant}`; $("merchant").hidden = false; }
      $("date").value = ed.date;
      $("complexText").textContent = ed.splitText || "";
    }
    const init = initialForm(data);
    const pre = prefill(data, { p: param("p"), s: param("s"), c: param("c"), a: param("a"), on: param("on"), d: param("d") });
    if (pre.pays) pays = pre.pays;
    if (pre.picked) init.picked = pre.picked;
    [["currency", pre.currency], ["amount", pre.amount], ["date", pre.date], ["desc", pre.description]]
      .forEach(([id, v]) => { if (v) $(id).value = v; });
    setState(init);
    // 名單順序：打開時勾的人在前（照成員順序，修改時停用的原分攤者接在後面），其他人在後
    const all = data.members.map((m) => String(m.id)).concat(
      ed ? (ed.inactive || []).map((x) => String(x.id)).filter((id) => ed.splitters.map(String).includes(id)) : []);
    const uniq = Array.from(new Set(all));
    order = uniq.filter((id) => st.picked.has(id)).concat(uniq.filter((id) => !st.picked.has(id)));
    buildPays();
    buildRows();
    $("status").hidden = true;
    $("form").hidden = false;
    $("bar").hidden = false;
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
    try { text = compose(data, fields()); } catch (e) { $("error").textContent = e.message; return; }
    const ctx = liff.getContext();
    if (!liff.isInClient() || !ctx || ctx.type !== "group") {
      fallback(text, "這裡不能直接幫你送（不是在 LINE 群組裡開的）。");
      return;
    }
    sending = true;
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
    const active = order.filter((id) => !isGone(id));
    if (active.every((id) => st.picked.has(id))) st.picked.clear();
    else active.forEach((id) => st.picked.add(id));
    buildRows();
  });
  $("pickUsual").addEventListener("click", () => {
    st.picked = new Set(quick.usual);
    buildRows();
  });
  $("addPay").addEventListener("click", () => {
    pays = addPayer(data, pays) || pays;
    if (st.mode === "amounts") st.mode = "equal";
    buildPays();
    buildRows();
    $("pays").lastChild.querySelector("input").focus();
  });
  document.querySelectorAll("#modeSeg button").forEach((b) => b.addEventListener("click", () => {
    st.mode = b.dataset.mode;
    buildRows();
  }));
  document.querySelectorAll("#convert button").forEach((b) => b.addEventListener("click", () => {
    const next = convertComplex(data, fields(), b.dataset.to);
    setState(next);
    buildRows();
  }));
  ["amount", "date", "desc"].forEach((id) => $(id).addEventListener("input", refresh));
  $("currency").addEventListener("change", () => {
    // 改幣別：數字原樣保留、不換算；有填數字才提醒
    const cur = $("currency").value;
    const typed = $("amount").value.trim() || Object.values(st.amounts).concat(pays.map((p) => p.amount))
      .some((v) => String(v || "").trim());
    $("curWarn").textContent = typed ? `已改用 ${cur}，金額沒有換算` : "";     // 有填數字：每次切換都提醒（切回原幣別也是）
    $("curWarn").hidden = !$("curWarn").textContent;
    refresh();
  });
  $("submit").addEventListener("click", submit);
  $("copy").addEventListener("click", async () => {
    const area = $("fallbackText");
    try { await navigator.clipboard.writeText(area.value); }
    catch (e) { area.select(); document.execCommand("copy"); }
    $("copy").textContent = "已複製 ✓";
  });

  // 同一個 LIFF app 的子路徑（加入網頁 /join、設定網頁 /setup，2026-12-16；家人朋友網頁 /family，VM-06；登記還款 /repay，JS-01；逐項分 /items）：
  // liff.line.me/{id}/join?t=… 會先開這頁並帶 liff.state=/join…，liff.init() 會自己轉到 /liff/add/join；SDK 沒轉就自己轉。
  // 只認這幾個路徑。
  function subPage() {
    const s = new URLSearchParams(location.search).get("liff.state") || "";
    return /^\/(join|setup|repay|items|family)(\?[A-Za-z0-9_\-=&%.]*)?$/.test(s) ? s : null;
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
