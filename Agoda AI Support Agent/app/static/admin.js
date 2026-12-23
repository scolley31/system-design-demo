// 後台：Indexed Docs、demo 題目、三種檢索對照、最近的 retrieval details。所有值都經過 esc()。
{
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const KIND = { core: "核心問題", paraphrase: "改寫問法（FM1）", negative: "知識庫沒有答案，應該拒答（FM4）" };
  const COLS = [
    ["bm25", "Markdown KB", "heading 段落 + BM25"],
    ["vector", "Vector DB", "pgvector embedding"],
    ["hybrid", "Hybrid", "BM25 + vector → RRF"],
  ];
  const get = (u) => fetch(u).then((r) => r.json());

  async function loadDocs() {
    const d = await get("/api/admin/index");
    const n = d.documents.reduce((a, x) => a + x.sections.length, 0);
    $("docinfo").textContent = `${d.documents.length} files, ${n} sections indexed · ${d.wiki.length} 張 Wiki 卡片 · kb:version ${d.kb_version}`;
    $("docs").innerHTML = d.documents.map((doc) => `<div class="doc"><b>${esc(doc.name)}</b> <span class="muted">v${esc(doc.version ?? "?")}</span><ul>${
      doc.sections.map((s) => `<li title="${esc(s.id)}">${esc((s.path || []).join(" > ") || s.title)}${s.hotel_id ? ` <span class="pill na">${esc(s.hotel_id)}</span>` : ""}</li>`).join("")}</ul></div>`).join("");
  }

  const expTxt = (e) => e === "FALLBACK" ? "拒答" : Array.isArray(e) ? e.join(" 或 ") : String(e).startsWith("#") ? `任一間的 ${e}` : e;
  let REWRITE = [];

  async function loadQuestions() {
    const d = await get("/api/admin/questions");
    $("qs").innerHTML = d.cases.map((c, i) => `<button type="button" class="q" data-q="${esc(c.query)}">${i + 1}. ${esc(c.query)}<small>${esc(KIND[c.kind] || c.kind)} · 預期 ${esc(expTxt(c.expected))}</small></button>`).join("");
    $("groups").innerHTML = (d.groups || []).map((g) => `<div style="margin-top:10px"><div class="lab">${esc(g.name)}</div><p class="muted" style="font-size:12px;margin:2px 0 0">${esc(g.hint)}</p>${
      g.cases.map((c) => `<button type="button" class="q" data-q="${esc(c.query)}">${esc(c.query)}<small>預期 ${esc(expTxt(c.expected))}</small></button>`).join("")}</div>`).join("");
    REWRITE = d.rewrite || [];
    $("rwbtn").innerHTML = REWRITE.map((x, i) => `<button type="button" class="btn ghost" data-rw="${i}">${esc(x.name)}</button>`).join("");
  }

  async function runRewrite(i) {
    const x = REWRITE[i];
    if (!x) return;
    $("rw").innerHTML = `<tr><td class="muted">依序問 ${esc(x.turns.length)} 句…</td></tr>`;
    const d = await fetch("/api/admin/rewrite", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ turns: x.turns.map((t) => t.query) }) }).then((r) => r.json());
    if (!d.rows) { $("rw").innerHTML = `<tr><td>${esc((d.error && d.error.message) || "失敗")}</td></tr>`; return; }
    $("rw").innerHTML = "<tr><th>#</th><th>使用者說</th><th>改寫後送進檢索</th><th>第一名 / 信心</th><th>結果</th></tr>" + d.rows.map((r, n) =>
      `<tr><td>${n + 1}</td><td>${esc(r.input)}</td><td>${r.changed ? `<b>${esc(r.rewritten)}</b>` : `<span class="muted">（沒改寫）</span>`}</td><td><code>${esc(r.top || "—")}</code> / ${esc(r.confidence ?? "—")}</td><td>${
        r.hit === null ? "" : r.hit ? '<span class="pill ok">引用正確</span>' : `<span class="pill bad">應該是 ${esc(expTxt(r.expected))}</span>`}</td></tr>`).join("");
  }

  function col(mode, title, sub, r, expected) {
    const verdict = r.hit === null ? '<span class="pill na">自由提問，沒有預期答案</span>'
      : r.hit ? '<span class="pill ok">符合預期</span>' : '<span class="pill bad">不符合預期</span>';
    const result = r.passed ? `信心 <b>${esc(r.confidence)}</b> ≥ 門檻 ${esc(r.threshold)} → 會回答`
      : `信心 <b>${esc(r.confidence)}</b> &lt; 門檻 ${esc(r.threshold)} → 拒答，建議轉真人`;
    const rows = r.top.map((t, i) => `<div class="hitrow"><code>${i + 1}. ${esc(t.id)}</code> <span class="muted">${
      mode === "bm25" ? `BM25 ${esc(t.bm25)}` : mode === "vector" ? `cosine ${esc(t.cosine)}` : `RRF ${esc(t.score)}（BM25 #${esc(t.bm25_rank ?? "—")} · vector #${esc(t.vector_rank ?? "—")}）`
    }</span>${t.snippet ? `<p>${esc(t.snippet)}</p>` : ""}</div>`).join("") || '<p class="muted">沒有任何候選段落。</p>';
    return `<div class="col ${mode}"><h3>${esc(title)}<span>${esc(sub)}</span></h3><div class="in">
      <div><div class="lab">Citation</div>${r.citation ? `<code>${esc(r.citation)}</code>` : '<span class="muted">No citation returned.</span>'}</div>
      <div><div class="lab">Result</div>${result}<br>${verdict}</div>
      <div><div class="lab">Retrieval details</div><span class="muted">${esc(r.ms)} ms · 查詢詞：${esc((r.tokens || []).slice(0, 12).join(" "))}</span></div>
      ${rows}</div></div>`;
  }

  async function compare(q) {
    q = (q || "").trim();
    if (!q) return;
    $("cq").value = q;
    $("cinfo").textContent = "檢索中…";
    const d = await fetch("/api/admin/compare", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ query: q, alias: $("calias").checked }) }).then((r) => r.json());
    if (!d.results) { $("cinfo").textContent = (d.error && d.error.message) || "失敗"; return; }
    $("cinfo").textContent = (d.expected ? `預期：${d.expected === "FALLBACK" ? "拒答（知識庫沒有答案）" : expTxt(d.expected)}` : "自由提問：沒有預期答案，看三邊各自引用什麼。") + `　alias ${d.alias ? "開" : "關"}`;
    $("cols").innerHTML = COLS.map(([m, t, s]) => col(m, t, s, d.results[m], d.expected)).join("");
  }

  async function loadRecent() {
    const d = await get("/api/admin/recent");
    $("recent").innerHTML = "<tr><th>時間</th><th>帳號</th><th>問題</th><th>知識庫</th><th>意圖</th><th>Top 1 / 信心</th><th>結果</th></tr>" + (d.length ? d.map((x) => {
      const r = x.retrieval;
      const top = r && r.top && r.top[0] ? `<code>${esc(r.top[0].id)}</code> / ${esc(r.confidence)}` : x.wiki ? `Wiki 卡片 <code>${esc(x.wiki)}</code>` : "—";
      const mode = { bm25: "Markdown KB", vector: "Vector DB", hybrid: "Hybrid" }[x.mode] || x.mode;
      const res = x.fallback ? `<span class="pill bad">拒答</span>` : x.sources.length ? `引用 ${x.sources.map((s) => `<code>${esc(s)}</code>`).join(" ")}` : "—";
      return `<tr><td>${esc(x.at)}</td><td>${esc(x.user)}</td><td>${esc(x.input)}</td><td>${esc(mode)}</td><td>${esc(x.intent)}</td><td>${top}</td><td>${res}</td></tr>`;
    }).join("") : '<tr><td colspan="7" class="muted">還沒有對話。先到客服對話問幾題。</td></tr>');
  }

  const pick = (e) => { const b = e.target.closest(".q"); if (b) { compare(b.dataset.q); window.scrollTo({ top: 0, behavior: "smooth" }); } };
  $("qs").addEventListener("click", pick);
  $("groups").addEventListener("click", pick);
  $("rwbtn").addEventListener("click", (e) => { const b = e.target.closest("[data-rw]"); if (b) runRewrite(+b.dataset.rw); });
  $("calias").addEventListener("change", () => compare($("cq").value));
  $("cf").addEventListener("submit", (e) => { e.preventDefault(); compare($("cq").value); });
  $("rr").addEventListener("click", loadRecent);
  loadDocs(); loadQuestions(); loadRecent();
  setInterval(loadRecent, 5000);
  compare("When do I get my money back?");
}
