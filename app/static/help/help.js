/* 說明網頁（/help）的搜尋：在已載入的頁面上篩選段落（.item），不連網、不存任何東西、不把字串當 HTML 插入
 * （只切換 hidden；找到的段落裡有收合的 <details> 就展開，清空搜尋時還原）。
 * 空白分隔＝每個字都要出現；不分大小寫、全形半形（NFKC）。 */
"use strict";

function norm(s) {
  return String(s || "").normalize("NFKC").toLowerCase();
}

function matches(text, query) {
  const words = norm(query).split(/\s+/).filter(Boolean);
  const hay = norm(text);
  return words.every((w) => hay.includes(w));
}

if (typeof module !== "undefined") module.exports = { matches, norm };

if (typeof document !== "undefined") (function () {
  const input = document.getElementById("q");
  const items = Array.from(document.querySelectorAll("section .item"));
  const sections = Array.from(document.querySelectorAll("main section"));
  const empty = document.getElementById("empty");
  const toc = document.querySelector("nav.toc");
  const folds = Array.from(document.querySelectorAll("main details"));
  let saved = null;                    // 開始搜尋前每個收合段落的開合狀態；清空搜尋時還原

  function apply() {
    const q = input.value.trim();
    if (q && !saved) saved = folds.map((d) => d.open);
    if (!q && saved) { folds.forEach((d, i) => { d.open = saved[i]; }); saved = null; }
    let shown = 0;
    for (const it of items) {
      const sec = it.closest("section");
      const ok = !q || matches(sec.querySelector("h2").textContent + " " + it.textContent, q);
      it.hidden = !ok;
      if (ok) shown += 1;
      if (q && ok) it.querySelectorAll("details").forEach((d) => { d.open = true; });   // 找到的字可能在收合裡
    }
    for (const sec of sections) sec.hidden = !!q && !sec.querySelector(".item:not([hidden])");
    empty.hidden = !q || shown > 0;
    toc.hidden = !!q;
  }
  input.addEventListener("input", apply);
})();
