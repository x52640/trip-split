/* 擁有者後台（LIFF，網頁帳本 LIFF app 的子路徑 /liff/ledger/admin）。
 * - 每個 API 呼叫都帶 LIFF ID token；後端驗身分＋必須是擁有者（ADMIN_USER_IDS），否則 401／403。
 * - 只在打開與按「重新整理」或按鈕時打 API；不輪詢、不寫瀏覽器儲存。
 * - 資料一律用 textContent 放進畫面（不用 innerHTML）：名字、群組名稱都是別人取的。
 * - 會改變東西的按鈕：撤銷、拒絕、作廢、暫停群組要按兩次（第一次變紅、寫後果），核准、恢復按一次（重送也不會重複）。
 * - 群組數上限（1–10）：產生邀請時選、每位群組管理者可個別改；調低不停用既有群組。
 * - 最上面〔🤖 用哪個 AI〕：點一下就換先用 Claude／先用 ChatGPT、兩家燈號與今天次數、Claude 官方公告；
 *   沒設 ChatGPT（d.ai 是 null）就不顯示。openai-fallback 規格 §5.14。
 * - 系統狀態列（綠／黃／紅＋一句話，點開看明細）、〔📊 用量〕區（彙總、依群組／依人、暫停／恢復群組）；
 *   網址帶 ?view=system（擁有者私人選單〔📊 狀態〕）→ 第一次載入後捲到系統狀態並展開。
 *   擁有者後台規格 §5.2、§5.4、§5.5、§5.7。
 * 純函式（fmtTime、groupSummary、revokeWarning、limitLine、overLimitNote、用量／系統狀態的格式化）匯出給 tests 用 node 測。 */
"use strict";

function pad(n) { return (n < 10 ? "0" : "") + n; }

function fmtTime(iso) {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  return (d.getMonth() + 1) + "/" + d.getDate() + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
}

function groupSummary(groups) {
  if (!groups || !groups.length) return "還沒啟用任何群組";
  const label = (g) => g.name + (g.suspended ? "（⏸ 擁有者暫停）" : "");
  const on = groups.filter((g) => g.enabled).map(label);
  const off = groups.filter((g) => !g.enabled).map(label);
  return [on.length ? "啟用中：" + on.join("、") : "", off.length ? "已停用：" + off.join("、") : ""]
    .filter(Boolean).join("；");
}

function revokeWarning(host) {
  const n = (host.groups || []).filter((g) => g.enabled).length;
  return "撤銷後：" + host.name + " 不能再啟用新群組" + (n ? "，他的 " + n + " 個群組會停用記帳（帳本保留；到期刪除開著時照原本的刪除日刪）" : "") +
    "。之後可以重新核准，他再回群組按〔✅ 啟用記帳〕就恢復。";
}

function limitLine(host) {
  return "群組 " + (host.active || 0) + "／" + host.max_groups + "（啟用中／上限）";
}

function overLimitNote(host) {
  const n = host.active || 0;
  if (n < host.max_groups) return "";
  if (n === host.max_groups) return "已達上限：要再開新群組，得先停用一個或調高上限。";
  return "啟用中 " + n + " 個、比上限多：現有群組照常使用、不會停用，但要等啟用中的少於 " + host.max_groups +
    " 個才能再啟用新群組。";
}

// ---- 用量（§5.2）----

function num(n) { return Number(n || 0).toLocaleString("en-US"); }

// 金額：美金兩位小數、台幣整數（台幣＝美金 × usd_twd）；都是估算
function fmtUsd(usd) { return "$" + Number(usd || 0).toFixed(2); }
function fmtTwd(usd, rate) { return "NT$" + Math.round(Number(usd || 0) * Number(rate || 0)).toLocaleString("en-US"); }
function money(usd, rate) { return fmtUsd(usd) + "／" + fmtTwd(usd, rate); }

function breakdown(n) {
  return "讀圖 " + num(n.image) + "・文字 " + num(n.text) + "・換匯 " + num(n.fx);
}

// 某期間有沒算到金額／token 的呼叫 → 「另有 N 次沒有金額；另有 M 次沒有 token 數」
function missingNote(n) {
  if (!n) return "";
  return [n.cost_missing > 0 ? "另有 " + num(n.cost_missing) + " 次沒有金額" : "",
          n.tokens_missing > 0 ? "另有 " + num(n.tokens_missing) + " 次沒有 token 數" : ""].filter(Boolean).join("；");
}

// 群組列／依人列的一行數字：今天 N 次・7 天 N 次・累計 N 次（約 $x／NT$y）
function usageLine(u, rate) {
  return "今天 " + num(u.today.calls) + " 次・7 天 " + num(u.week.calls) + " 次・累計 " + num(u.total.calls) +
    " 次（約 " + money(u.total.cost_usd, rate) + "）";
}

// 點開後每個期間兩行：「今天 12 次・約 $0.12／NT$4」＋「讀圖…・token…・cache 讀取…」
function periodHead(label, n, rate) { return label + " " + num(n.calls) + " 次・約 " + money(n.cost_usd, rate); }
function periodSub(n) { return breakdown(n) + "・token " + num(n.tokens) + "・cache 讀取 " + num(n.cache_read); }

function openerText(o) {
  if (!o) return "";
  return o.name + (o.note ? "（" + o.note + "）" : "");
}

// 依人：用 gids 對回群組列（保留 groups 的排序）
function personGroups(person, groups) {
  const want = new Set(person.gids || []);
  return (groups || []).filter((g) => want.has(g.gid));
}

function personKey(p) { return p.host_id != null ? "h" + p.host_id : p.status; }

function showUnassigned(u) { return !!(u && u.total && u.total.calls > 0); }

// 暫停的後果（照 hosts.suspend_group／resume_group 的實際規則）
function suspendWarning(g) {
  const st = g.opener ? g.opener.status : "unknown";
  const owner = st === "owner";
  return "暫停後「" + g.name + "」的記帳全部停（網頁帳本只剩下載報告），帳本、成員都保留（到期刪除開著時照原本的刪除日刪）。" +
    (st === "approved" ? "暫停期間他還能在上限內另開新群組；要整個人停用請用撤銷。" : "") +
    "之後按〔▶️ 恢復〕：暫停前有在記帳" + (owner ? "" : "、管理者沒被撤銷") + "、機器人還在群組 → 直接開回來；" +
    "否則只解除暫停、不開" + (owner ? "（機器人被踢要重新邀請）" : "（被撤銷的要先重新核准他，機器人被踢要朋友重新邀請）") + "。";
}

// ---- 用哪個 AI ----

function agoText(sec) {
  if (sec < 60) return "剛剛";
  if (sec < 3600) return Math.floor(sec / 60) + " 分鐘前";
  return Math.floor(sec / 3600) + " 小時前";
}

// 最近 24 小時內那次的結果 → {dot, text}；太久或沒有紀錄 → 待命。時間都用伺服器的，不看手機的鐘
function aiRecent(side, asOf) {
  const sec = side.at ? (new Date(asOf) - new Date(side.at)) / 1000 : NaN;
  if (!side.state || !(sec <= 86400)) return { dot: "grey", text: "待命" };
  const word = { ok: "正常", slow: "沒回應", down: "連不上" }[side.state];
  return { dot: side.state === "ok" ? "green" : "red", text: word + "，" + agoText(sec) };
}

function claudeLine(ai) { return aiRecent(ai.claude, ai.as_of); }

function chatgptLine(ai) {
  const g = ai.chatgpt;
  if (g.login_failed) return { dot: "red", text: "登入失效，要重新登入" };
  if (g.paused) return { dot: "yellow", text: "暫停中" };
  const mine = aiRecent(g, ai.as_of);
  if (ai.prefer === "claude" && claudeLine(ai).dot === "red" && mine.dot === "green" &&
      new Date(g.at) >= new Date(ai.claude.at)) return { dot: "green", text: "正在代答" };
  return mine;
}

function aiTimes(side) { return side.today == null ? "讀不到次數" : num(side.today) + " 次"; }

// 兩個選項：{value, title, subs, on, disabled}
function aiChoices(ai) {
  const claude = ["有問題自動換 ChatGPT"], gpt = ["有問題換 Claude 的付費 API，不用訂閱"];
  if (ai.alone.length) claude.push(ai.alone.join("、") + "沒有備援");
  if (ai.paid.length) gpt.push(ai.paid.join("、") + "一律走付費 API");
  const locked = !ai.has_key && ai.prefer !== "chatgpt";
  if (locked) gpt.push("不能選：讀不到付費 API 的金鑰");
  return [
    { value: "claude", title: "先用 Claude", subs: claude, on: ai.prefer === "claude", disabled: false },
    { value: "chatgpt", title: "先用 ChatGPT", subs: gpt, on: ai.prefer === "chatgpt", disabled: locked }];
}

// 要他處理的事（紅字）；沒有 → ""
function aiProblem(ai) {
  if (!ai.prefer) return "讀不到你選了哪一個，現在都走付費 API。請重選一次。";
  if (ai.prefer === "chatgpt" && !ai.has_key) return "讀不到付費 API 的金鑰：ChatGPT 有問題時沒有人能接手" +
    (ai.paid.length ? "，" + ai.paid.join("、") + "也不能用。" : "。");
  return "";
}

// ---- 系統狀態（§5.5）----

function fmtUptime(sec) {
  if (sec == null || !(sec >= 0)) return "不明";
  const m = Math.floor(sec / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
  if (d) return d + " 天 " + (h % 24) + " 小時";
  if (h) return h + " 小時 " + (m % 60) + " 分";
  return m ? m + " 分鐘" : "不到 1 分鐘";
}

function fmtBytes(n) {
  if (n == null || !(n >= 0)) return "不明";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let x = n, i = 0;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i++; }
  return (i ? x.toFixed(x < 10 ? 1 : 0) : String(x)) + " " + units[i];
}

function issueText(code, s) {
  switch (code) {
    case "stuck_events": return "有 " + s.stuck_events.count + " 件訊息卡住超過 10 分鐘";
    case "worker_stale": return "背景處理（worker）超過 2 分鐘沒動靜";
    case "health_check_stale": return s.health_check_at ? "健康檢查程式超過 15 分鐘沒跑" : "健康檢查程式還沒跑過";
    case "backup_unreadable": return "讀不到備份狀態";
    case "backup_stale": return "超過 26 小時沒有成功備份";
    case "backup_mirror": return "上次備份的鏡像（第二份）失敗或有警告";
    case "backup_failed": return "上次備份失敗";
    case "failed_events": return "近 24 小時有 " + s.failed_24h.count + " 件訊息處理失敗";
    default: return code;
  }
}

function statusLine(s) {
  if (!s) return "讀不到系統狀態";
  if (s.level === "green" || !(s.issues || []).length) return "系統正常";
  return s.issues.map((c) => issueText(c, s)).join("；");
}

const BACKUP_RESULT = { ok: "成功", local_failed: "本機備份失敗", mirror_warn: "本機成功" };
const MIRROR = { off: "沒設定", ok: "正常", failed: "失敗", warn: "有警告" };

function backupText(b) {
  if (!b || !b.readable) return "讀不到備份狀態";
  const parts = ["最後本機成功 " + (b.local_ok_at ? fmtTime(b.local_ok_at) : "（沒有紀錄）"),
                 "最後一次 " + fmtTime(b.attempt_at) + "：" + (BACKUP_RESULT[b.result] || "不明")];
  if (b.mirror) parts.push("鏡像" + (MIRROR[b.mirror] || b.mirror));
  if (b.error) parts.push("原因 " + b.error);
  return parts.join("；");
}

function llmText(m) {
  if (!m) return "不明";
  if (m.mode === "off") return "讀圖停用";
  if (m.mode === "subscription") return "只用訂閱";
  if (m.mode === "api") return "只用 API";
  const r = m.route;
  if (!r || r.mode !== "api") return "訂閱＋API 自動切換（目前用訂閱）";
  return "自動切換中：目前改用 API" + (r.retry_at ? "，" + fmtTime(r.retry_at) + " 試著換回訂閱" : "");
}

// ai：有掛 ChatGPT 時，模型路由寫明講的是 Claude
function systemRows(s, ai) {
  const st = s.stuck_events, f = s.failed_24h;
  return [
    ["啟動", s.started_at ? fmtTime(s.started_at) + "（已運作 " + fmtUptime(s.uptime_sec) + "）" : "不明"],
    ["版本", s.version || "（沒設定）"],
    ["worker 最後心跳", s.worker_heartbeat_at ? fmtTime(s.worker_heartbeat_at) : "還沒有"],
    ["最後備份", backupText(s.last_backup)],
    ["卡住的訊息", st.count ? st.count + " 件（最舊 " + fmtTime(st.oldest_at) + "，" + (st.oldest_type || "不明") + "）" : "沒有"],
    ["近 24 小時失敗", f.count ? f.count + " 件：" + f.by_code.map((c) => c.code + " ×" + c.count).join("、") : "沒有"],
    ["模型路由", (ai ? "Claude：" : "") + llmText(s.llm_mode)],
    ["資料庫大小", fmtBytes(s.db_size)],
    ["磁碟剩餘", fmtBytes(s.disk_free)],
    ["健康檢查最後執行", s.health_check_at ? fmtTime(s.health_check_at) : "還沒跑過"],
  ];
}

// 網址帶 view=system：直接在 query，或 LIFF 轉頁前的 liff.state=/admin?view=system
function wantsSystemView(search) {
  const q = new URLSearchParams(search || "");
  if (q.get("view") === "system") return true;
  const st = q.get("liff.state") || "";
  const i = st.indexOf("?");
  return i >= 0 && new URLSearchParams(st.slice(i + 1)).get("view") === "system";
}

if (typeof module !== "undefined") module.exports = {
  fmtTime, groupSummary, revokeWarning, limitLine, overLimitNote,
  fmtUsd, fmtTwd, money, breakdown, missingNote, usageLine, periodHead, periodSub, openerText, personGroups,
  personKey, showUnassigned, suspendWarning, fmtUptime, fmtBytes, issueText, statusLine, backupText, llmText,
  systemRows, wantsSystemView, agoText, claudeLine, chatgptLine, aiTimes, aiChoices, aiProblem };

if (typeof document !== "undefined") (function () {
  const $ = (id) => document.getElementById(id);
  const DEV = document.body.dataset.dev === "1";
  let idToken = null;
  let busy = false;
  let usageMode = "group";          // 〔依群組｜依人〕
  let lastUsage = null;
  const openKeys = new Set();       // 點開中的明細（重新整理、按鈕操作後保持展開；只在記憶體）
  let lastAi = null;
  let aiMsg = null;                 // 換 AI 的結果 {text, err}：顯示在卡片裡
  let rowMsg = null;                // 群組列上一次暫停／恢復的結果 {gid, text, err}：顯示在那一列（手機看不到最上面的 banner）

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

  function banner(text, err) {
    $("banner").textContent = text || "";
    $("banner").className = "banner" + (err ? " err" : "");
    $("banner").hidden = !text;
  }

  function status(text) {
    $("status").textContent = text;
    $("status").hidden = !text;
  }

  // 要按兩次的按鈕：第一次變紅＋顯示後果，3 秒內再按才送出
  function twoStep(label, armedLabel, warning, onGo) {
    const warn = el("div", { cls: "warn", hidden: true, text: warning });
    let timer = null;
    const b = el("button", { type: "button", cls: "danger", text: label });
    b.addEventListener("click", () => {
      if (b.classList.contains("armed")) { clearTimeout(timer); onGo(); return; }
      b.classList.add("armed"); b.textContent = armedLabel; warn.hidden = !warning;
      timer = setTimeout(() => { b.classList.remove("armed"); b.textContent = label; warn.hidden = true; }, 5000);
    });
    return [b, warn];
  }

  function randomReq() {
    const a = new Uint8Array(16);
    (window.crypto || window.msCrypto).getRandomValues(a);
    return Array.from(a, (x) => x.toString(16).padStart(2, "0")).join("");
  }

  async function copy(text, button) {
    try { await navigator.clipboard.writeText(text); button.textContent = "✅ 已複製"; }
    catch (e) { button.textContent = "請長按上面的連結複製"; }
    setTimeout(() => { button.textContent = "📋 複製"; }, 2500);
  }

  function shareUrl(url) {
    return "https://line.me/R/share?text=" + encodeURIComponent("記帳機器人的邀請連結（7 天內有效）：\n" + url);
  }

  function linkBox(url) {
    const c = el("button", { type: "button", text: "📋 複製" });
    c.addEventListener("click", () => copy(url, c));
    return [el("div", { cls: "url", text: url }),
            el("div", { cls: "actions" }, c, el("a", { cls: "btn", href: shareUrl(url), text: "用 LINE 傳給朋友" }))];
  }

  function limitSelect(lim, value) {
    const s = el("select", {});
    for (let n = lim.max_groups_min; n <= lim.max_groups_max; n++) {
      s.append(el("option", { value: String(n), text: String(n), selected: n === value ? "selected" : null }));
    }
    s.value = String(value);
    return s;
  }

  // 可點開的列：<details>；記住開關狀態，重畫後照舊
  function fold(key, head, body, cls) {
    const d = el("details", { cls: cls || null }, el("summary", {}, head), body);
    if (openKeys.has(key)) d.open = true;
    d.addEventListener("toggle", () => { if (d.open) openKeys.add(key); else openKeys.delete(key); });
    return d;
  }

  // ---- 用哪個 AI ----
  function renderAi(ai) {
    lastAi = ai;
    $("aiCard").hidden = !ai;
    const box = $("ai");
    box.replaceChildren();
    if (!ai) return;
    const problem = aiProblem(ai), claude = claudeLine(ai);
    const line = (who, st, side) => el("div", { cls: "ailine" }, el("span", { cls: "dot " + st.dot }),
      el("span", { cls: "who", text: who }), el("span", { cls: "what", text: st.text }),
      el("span", { cls: "times", text: aiTimes(side) }));
    const news = el("div", { cls: "warn", hidden: true });
    if (aiMsg) box.append(el("div", { cls: "rowmsg" + (aiMsg.err ? " err" : ""), role: "status", text: aiMsg.text }));
    if (problem) box.append(el("div", { cls: "rowmsg err", text: problem }));
    box.append(
      el("div", { cls: "choices", role: "radiogroup", "aria-label": "用哪個 AI" }, aiChoices(ai).map((c) =>
        el("button", { type: "button", role: "radio", "aria-checked": String(c.on), cls: "choice" + (c.on ? " on" : ""),
                       disabled: c.disabled, onclick: () => act("prefer", { value: c.value }) },
          el("span", { cls: "ring" }),
          el("span", {}, el("div", { cls: "name", text: c.title }), c.subs.map((t) => el("div", { cls: "sub", text: t })))))),
      line("Claude", claude, ai.claude), news, line("ChatGPT", chatgptLine(ai), ai.chatgpt),
      el("div", { cls: "sub" }, "次數是今天的。ChatGPT 還剩多少額度，要到 ", usageLink(ai.usage_url), "看。"));
    if (claude.dot === "red") loadNews(news);
  }

  function usageLink(url) {
    if (!url) return "ChatGPT 設定頁";
    const a = el("a", { href: url, target: "_blank", rel: "noopener", text: "ChatGPT 設定頁" });
    a.addEventListener("click", (e) => {
      if (DEV || typeof liff === "undefined" || !liff.isInClient()) return;
      e.preventDefault();
      liff.openWindow({ url, external: true });
    });
    return a;
  }

  // Claude 紅燈才問官方公告；不經過 call（它一次只能一個，會擋到按鈕），讀不到就不顯示
  async function loadNews(box) {
    try {
      const res = await fetch("/liff/api/admin", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ idToken, action: "claude_status" }),
      });
      const text = res.ok ? (await res.json()).text : "";
      if (!text) return;             // 這時卡片已經重畫過也沒關係：box 不在畫面上了
      box.textContent = "Claude 官方公告：" + text;
      box.hidden = false;
    } catch (e) { /* 只是給人看的 */ }
  }

  // ---- 系統狀態列 ----
  function renderSystem(s, ai) {
    const box = $("system");
    box.replaceChildren();
    const head = el("div", { cls: "sysline" }, el("span", { cls: "dot " + (s ? s.level : "unknown") }),
                    el("span", { text: statusLine(s) }));
    if (!s) { box.append(head); return; }
    const rows = systemRows(s, ai).map(([k, v]) => [el("dt", { text: k }), el("dd", { text: v })]).flat();
    box.append(fold("sys", head, el("dl", { cls: "kv" }, rows)));
  }

  // ---- 用量 ----
  function periodBlock(label, n, rate) {
    const miss = missingNote(n);
    return el("div", { cls: "period" }, el("div", { text: periodHead(label, n, rate) }),
              el("div", { cls: "sub", text: periodSub(n) }), miss ? el("div", { cls: "warn", text: miss }) : null);
  }

  function periods(u, rate) {
    return [periodBlock("今天", u.today, rate), periodBlock("近 7 天", u.week, rate), periodBlock("累計", u.total, rate),
            el("div", { cls: "sub", text: "最後使用：" + (u.last_used_at ? fmtTime(u.last_used_at) : "還沒用過") })];
  }

  function openerTag(o) {
    return o && o.status === "revoked" ? el("span", { cls: "tag off", text: "已撤銷" }) : null;
  }

  function groupRow(g, rate) {
    const head = [
      el("div", { cls: "name" }, g.name,
        g.deleted ? null : g.suspended ? el("span", { cls: "tag off", text: "⏸ 擁有者暫停" }) :
          !g.enabled ? el("span", { cls: "tag", text: "未啟用" }) : null),
      el("div", { cls: "sub" }, "開的人：" + openerText(g.opener), openerTag(g.opener)),
      el("div", { cls: "nums", text: usageLine(g, rate) })];
    let actions;
    if (g.deleted) {
      actions = [];                       // 已刪除的群組：只看用量，沒有可按的
    } else if (g.suspended) {
      actions = [el("div", { cls: "actions" }, el("button", { type: "button", text: "▶️ 恢復",
        onclick: () => act("group_resume", { gid: g.gid }, g.gid) }))];
    } else {
      const [b, w] = twoStep("⏸ 暫停", "確定暫停？", suspendWarning(g), () => act("group_suspend", { gid: g.gid }, g.gid));
      actions = [el("div", { cls: "actions" }, b), w];
    }
    if (rowMsg && rowMsg.gid === g.gid && rowMsg.text) {
      actions.push(el("div", { cls: "rowmsg" + (rowMsg.err ? " err" : ""), text: rowMsg.text }));
    }
    return fold("g:" + g.gid, head, el("div", { cls: "more" }, periods(g, rate), actions), "row");
  }

  function personRow(p, groups, rate) {
    const head = [
      el("div", { cls: "name" }, openerText(p), openerTag(p)),
      el("div", { cls: "sub", text: p.group_count + " 個群組" }),
      el("div", { cls: "nums", text: usageLine(p, rate) })];
    const mine = personGroups(p, groups);
    return fold("p:" + personKey(p), head,
                el("div", { cls: "more nested" }, mine.length ? mine.map((g) => groupRow(g, rate)) :
                  el("div", { cls: "empty", text: "沒有群組" })), "row");
  }

  function unassignedRow(u, rate) {
    return fold("unassigned", [el("div", { cls: "name", text: "其他（腳本等）" }),
                               el("div", { cls: "nums", text: usageLine(u, rate) })],
                el("div", { cls: "more" }, periods(u, rate)), "row");
  }

  function renderUsage(u) {
    lastUsage = u;
    const box = $("usage");
    box.replaceChildren();
    if (!u) { box.append(el("div", { cls: "empty", text: "讀不到用量" })); return; }
    const rate = u.usd_twd, S = u.summary;
    const tiles = [["今天", S.today], ["昨天", S.yesterday], ["近 7 天", S.week], ["累計", S.total]].map(([label, n]) => {
      const miss = missingNote(n);
      return el("div", { cls: "tile" }, el("div", { cls: "sub", text: label }),
        el("div", { cls: "big", text: num(n.calls) + " 次" }), el("div", { cls: "sub", text: breakdown(n) }),
        el("div", { cls: "money", text: "約 " + money(n.cost_usd, rate) }), miss ? el("div", { cls: "warn", text: miss }) : null);
    });
    const seg = el("div", { cls: "seg" }, [["group", "依群組"], ["person", "依人"]].map(([m, label]) =>
      el("button", { type: "button", cls: usageMode === m ? "on" : null, text: label,
                     onclick: () => { usageMode = m; renderUsage(lastUsage); } })));
    const list = el("div", {});
    if (usageMode === "group") {
      if (!u.groups.length) list.append(el("div", { cls: "empty", text: "還沒有任何群組" }));
      u.groups.forEach((g) => list.append(groupRow(g, rate)));
    } else {
      if (!u.by_person.length) list.append(el("div", { cls: "empty", text: "還沒有任何群組" }));
      u.by_person.forEach((p) => list.append(personRow(p, u.groups, rate)));
    }
    if (showUnassigned(u.unassigned)) list.append(unassignedRow(u.unassigned, rate));
    box.append(el("div", { cls: "tiles" }, tiles),
      el("div", { cls: "sub", style: "margin-top:8px",
                  text: "啟用中群組 " + S.active_groups + " 個・近 7 天有用量的群組 " + S.used_groups_week + " 個" }),
      el("div", { cls: "sub", text: "金額是估算；台幣用 1 USD = " + rate + " TWD 換算・資料時間 " + fmtTime(u.as_of) }),
      seg, list);
  }

  function render(d) {
    $("content").hidden = false;
    status("");
    renderAi(d.ai);
    renderSystem(d.system, d.ai);
    renderUsage(d.usage);
    const lim = d.limits;
    const mg = $("maxGroups");
    if (!mg.options.length) {             // 第一次載入：放 1–10、預設 3；之後保留擁有者選的值
      mg.append(...limitSelect(lim, lim.default_max_groups).children);
      mg.value = String(lim.default_max_groups);
    }
    // 邀請
    const inv = $("invites");
    inv.replaceChildren();
    if (d.invites.length) {
      inv.append(el("div", { cls: "sub", style: "margin-top:12px", text: "還沒用掉的邀請：" }));
      d.invites.forEach((i) => {
        const [b, w] = twoStep("作廢", "確定作廢？", "作廢後這條連結就打不開了", () => act("invite_cancel", { id: i.id }));
        inv.append(el("div", { cls: "row" },
          el("div", { cls: "name", text: i.note || "（沒有備註）" }),
          el("div", { cls: "sub", text: "最多 " + i.max_groups + " 個群組・產生 " + fmtTime(i.created) +
                                          "・到期 " + fmtTime(i.expires) }),
          i.url ? linkBox(i.url) : null,
          el("div", { cls: "actions" }, b), w));
      });
    }
    // 申請
    const rq = $("requests");
    rq.replaceChildren();
    if (!d.requests.length) rq.append(el("div", { cls: "empty", text: "沒有待核准的申請" }));
    d.requests.forEach((r) => {
      const ok = el("button", { type: "button", cls: "primary", text: "核准", onclick: () => act("approve", { id: r.id }) });
      const [no, w] = twoStep("拒絕", "確定拒絕？", "拒絕後他在這個群組不能再申請（要用可以改傳邀請連結給他）",
                              () => act("reject", { id: r.id }));
      rq.append(el("div", { cls: "row" },
        el("div", { cls: "name", text: r.name }),
        el("div", { cls: "sub", text: "群組：" + r.group + "・" + fmtTime(r.at) }),
        el("div", { cls: "actions" }, ok, no), w));
    });
    // 群組管理者
    const hs = $("hosts");
    hs.replaceChildren();
    if (!d.hosts.length) hs.append(el("div", { cls: "empty", text: "還沒有群組管理者" }));
    d.hosts.forEach((h) => {
      const title = el("div", { cls: "name", text: h.name },
        h.note ? el("span", { cls: "tag", text: h.note }) : null,
        h.status === "revoked" ? el("span", { cls: "tag off", text: "已撤銷" }) : null);
      let buttons;
      if (h.status === "revoked") {
        buttons = [el("div", { cls: "actions" }, el("button", { type: "button", text: "重新核准",
          onclick: () => act("restore", { id: h.id }) }))];
      } else {
        const [b, w] = twoStep("撤銷", "確定撤銷？", revokeWarning(h), () => act("revoke", { id: h.id }));
        buttons = [el("div", { cls: "actions" }, b), w];
      }
      const sel = limitSelect(lim, h.max_groups);
      const note = overLimitNote(h);
      const limitRow = el("div", { cls: "limit" }, el("span", { text: limitLine(h) }), el("span", { text: "上限改成" }), sel,
        el("button", { type: "button", text: "改上限",
                       onclick: () => act("set_limit", { id: h.id, max_groups: Number(sel.value) }) }));
      hs.append(el("div", { cls: "row" }, title, el("div", { cls: "sub", text: groupSummary(h.groups) }), limitRow,
        note ? el("div", { cls: "warn", text: note }) : null, buttons));
    });
  }

  async function call(action, extra) {
    if (busy) return null;
    busy = true;
    $("refresh").disabled = true;
    let res, body;
    try {
      res = await fetch("/liff/api/admin", {
        method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.assign({ idToken, action }, extra || {})),
      });
      body = await res.json();
    } catch (e) { res = null; }
    busy = false;
    $("refresh").disabled = false;
    if (res && res.ok) return body;
    const msg = res ? (body && body.error) || "讀不到後台資料" : "連不上記帳機器人（機器人主機可能離線），請稍後再試。";
    if (res && (res.status === 401 || res.status === 403)) {
      $("content").hidden = true;
      status(msg);
      banner("");
    } else banner(msg, true);
    return null;
  }

  // 換 AI 的結果顯示在卡片裡，不放最上面的 banner
  // gid：從群組列按的（暫停／恢復）→ 結果也顯示在那一列；失敗（連不上等）就捲到最上面的訊息
  async function act(action, extra, gid) {
    rowMsg = aiMsg = null;
    const d = await call(action, extra);
    if (!d) { renderAi(lastAi); if (gid) $("banner").scrollIntoView({ block: "center" }); return; }
    if (action === "prefer") aiMsg = { text: d.message || "", err: d.ok === false };
    banner(aiMsg ? "" : d.message || "", d.ok === false);
    if (gid) rowMsg = { gid, text: d.message || "", err: d.ok === false };
    render(d);
    return d;
  }

  async function newInvite() {
    const btn = $("newInvite");
    btn.disabled = true;
    const d = await act("invite", { note: $("note").value.trim().slice(0, 20), req: randomReq(),
                                    max_groups: Number($("maxGroups").value) });
    btn.disabled = false;
    const box = $("newLink");
    box.replaceChildren();
    if (d && d.invite && d.invite.url) {
      $("note").value = "";
      box.append(el("div", { cls: "sub", style: "margin-top:8px", text: "新的邀請連結（傳給朋友，他用 LINE 點開）：" }),
                 linkBox(d.invite.url));
    }
  }

  async function main() {
    if (DEV) idToken = "dev";
    else {
      try { await liff.init({ liffId: document.body.dataset.liffId }); }
      catch (e) { status("後台初始化失敗，請回群組重新開啟。"); return; }
      if (!liff.isLoggedIn()) { liff.login({ redirectUri: location.href }); return; }
      idToken = liff.getIDToken();
    }
    $("refresh").addEventListener("click", () => act("list"));
    $("newInvite").addEventListener("click", newInvite);
    const sys = wantsSystemView(location.search);      // 私人選單〔📊 狀態〕：載入後捲到系統狀態並展開
    if (sys) openKeys.add("sys");
    if (await act("list") && sys) $("systemCard").scrollIntoView({ block: "start" });
  }
  main();
})();
