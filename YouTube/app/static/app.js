// Tube demo 前端：零建置、單檔。hash 路由：#/ 首頁、#/watch/{id}、#/upload、#/system
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const api = async (path, opt = {}) => {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opt });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(j.detail || r.status), { status: r.status, body: j });
  return j;
};
const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body ?? {}) });
const fmtDur = (s) => { s = Math.round(s || 0); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60; return (h ? `${h}:${String(m).padStart(2, "0")}` : m) + ":" + String(x).padStart(2, "0"); };
const fmtBytes = (b) => b >= 1e9 ? (b / 1e9).toFixed(2) + " GB" : b >= 1e6 ? (b / 1e6).toFixed(1) + " MB" : (b / 1e3).toFixed(0) + " KB";
const ago = (ms) => { const s = (Date.now() - ms) / 1000; return s < 60 ? "剛剛" : s < 3600 ? `${Math.floor(s / 60)} 分鐘前` : s < 86400 ? `${Math.floor(s / 3600)} 小時前` : `${Math.floor(s / 86400)} 天前`; };
const views = (n) => n >= 1e4 ? `${(n / 1e4).toFixed(1)} 萬次觀看` : `${n || 0} 次觀看`;
const STATUS = { UPLOADING: "上傳中", UPLOADED: "上傳完成，等待處理", QUEUED: "排入處理佇列", PROCESSING: "處理中", READY: "可播放", FAILED: "處理失敗", ABORTED: "已取消" };
const WCOLORS = ["#1a73e8", "#e37400", "#188038", "#a142f4", "#d01884", "#12b5cb"];
const wcolor = (w) => w ? WCOLORS[[...String(w)].reduce((a, c) => a + c.charCodeAt(0), 0) % WCOLORS.length] : "#999";
let META = {};
let cleanup = [];                      // 換頁時要停掉的 timer / player
const onLeave = (fn) => cleanup.push(fn);
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("on"), 3500); }

// ====================================================================== router
async function route() {
  cleanup.forEach((f) => { try { f(); } catch { /* ignore */ } }); cleanup = [];
  const [, page, arg] = location.hash.split("/");
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("on", a.dataset.nav === (page || "home")));
  const v = $("#view");
  if (page === "watch" && arg) return watch(v, arg);
  if (page === "upload") return studio(v);
  if (page === "system") return system(v);
  return home(v);
}

// ====================================================================== 首頁
function card(v, { small = false } = {}) {
  const ready = v.status === "READY";
  const thumb = ready
    ? `<img src="${v.thumb_url}" loading="lazy" alt="" /><span class="dur">${fmtDur(v.duration)}</span>`
    : `<div class="state"><div>${STATUS[v.status] || v.status}<div class="bar"><i style="width:${v._pct ?? 0}%"></i></div></div></div>`;
  return `<a class="card" href="${ready ? `#/watch/${v.video_id}` : `#/upload/${v.video_id}`}">
    <div class="thumb">${thumb}</div>
    <div class="meta">${small ? "" : `<div class="avatar">${esc((v.uploader || "?")[0].toUpperCase())}</div>`}
      <div><div class="t">${esc(v.title)}</div>
      <div class="s">${esc(v.uploader || "")}</div>
      <div class="s">${views(v.views)} · ${ago(v.created_at)}</div></div></div></a>`;
}

async function home(el) {
  el.innerHTML = `<div class="grid" id="grid" style="margin-top:12px"></div>`;
  const draw = async () => {
    const vids = (await api("/v1/videos?limit=48")).filter((v) => v.status !== "ABORTED");
    await Promise.all(vids.filter((v) => ["QUEUED", "PROCESSING"].includes(v.status)).map(async (v) => {
      const t = await api(`/v1/videos/${v.video_id}/tasks`).catch(() => null);
      if (t && t.tasks.length) v._pct = Math.round(100 * t.tasks.filter((x) => x.status === "DONE").length / t.tasks.length);
    }));
    $("#grid").innerHTML = vids.map((v) => card(v)).join("") ||
      `<div class="empty" style="grid-column:1/-1">還沒有影片 —— <a href="#/upload"><b>上傳第一支影片</b></a></div>`;
    return vids.some((v) => !["READY", "FAILED"].includes(v.status));
  };
  const busy = await draw();
  const t = setInterval(draw, busy ? 2000 : 10000);
  onLeave(() => clearInterval(t));
}

// ====================================================================== 觀看頁（HLS + ABR）
// 頻寬限制模擬：在「網路層」真的限速 —— 每個請求帶 X-Throttle-Bps，nginx 用 $limit_rate 限制回應速度。
// hls.js 看到的就是真實的慢速下載：下載中途發現來不及會放棄這段、改抓低畫質（abandon rules），頻寬估計也跟著下降。
let LIMIT_KBPS = 0;
const segLog = [];
// 本機 nginx：X-Cache-Status: HIT|MISS；CloudFront：X-Cache: "Hit from cloudfront" / "Miss from cloudfront"
function cdnStatus(xhr) {
  if (!xhr || !xhr.getResponseHeader) return null;
  const s = xhr.getResponseHeader("X-Cache-Status");
  if (s) return s;
  const cf = xhr.getResponseHeader("X-Cache") || "";
  return /^hit/i.test(cf) ? "HIT" : /^(miss|refreshhit)/i.test(cf) ? "MISS" : null;
}
function makeLoader() {
  const Base = Hls.DefaultConfig.loader;
  return class LoggingLoader extends Base {          // 只負責記錄每個 segment 的大小 / 耗時 / CDN HIT/MISS
    load(context, config, callbacks) {
      const onSuccess = callbacks.onSuccess, self = this;
      super.load(context, config, {
        ...callbacks,
        onSuccess(response, stats, ctx, details) {
          const xhr = self.loader;                    // XhrLoader 底層的 XMLHttpRequest（hls.js 的 getResponseHeader 只認數字值）
          const frag = ctx.frag;
          if (frag && frag.type !== "audio") {
            segLog.unshift({ level: frag.level, sn: frag.sn, bytes: response.data?.byteLength ?? 0,
              ms: Math.round(stats.loading.end - stats.loading.start),
              cache: cdnStatus(xhr) });
            segLog.length = Math.min(segLog.length, 12);
          }
          onSuccess(response, stats, ctx, details);
        },
      });
    }
  };
}

async function watch(el, id) {
  let v;
  try { v = await api(`/v1/videos/${id}`); } catch { el.innerHTML = `<div class="empty">找不到影片</div>`; return; }
  if (v.status !== "READY") { location.hash = `#/upload/${id}`; return; }
  el.innerHTML = `
  <div class="watch">
    <div>
      <div class="player"><video id="vid" controls playsinline></video><div class="nerd" id="nerd"></div></div>
      <div class="pctl">
        <label>畫質 <select id="q"><option value="-1">自動（ABR）</option></select></label>
        <label>模擬頻寬 <select id="bw"><option value="0">不限</option><option value="6000">6 Mbps</option><option value="3000">3 Mbps</option><option value="1500">1.5 Mbps</option><option value="800">800 kbps</option><option value="400">400 kbps</option></select></label>
        <button id="nerdBtn">📊 統計資料</button>
        <span class="muted" id="qnow"></span>
      </div>
      <h1 class="vt">${esc(v.title)}</h1>
      <div class="owner"><div class="avatar">${esc((v.uploader || "?")[0].toUpperCase())}</div><div><b>${esc(v.uploader)}</b><div class="muted" style="font-size:12px">metadata：${v.cache === "hit" ? "Redis 快取命中" : "DynamoDB（已回填快取）"} · 由 ${esc(v.served_by)} 回應</div></div></div>
      <div class="desc"><b>${views(v.views)} · ${new Date(v.created_at).toLocaleString()}</b>
${esc(v.description)}
<table class="tbl"><tr><th>畫質</th><th>解析度</th><th>平均位元率</th><th>segments</th><th>大小</th></tr>
${(v.renditions || []).map((r) => `<tr><td>${r.name}</td><td>${r.width}×${r.height}</td><td>${r.kbps} kbps</td><td>${r.segments}</td><td>${fmtBytes(r.bytes)}</td></tr>`).join("")}</table>
<span class="muted">長度 ${fmtDur(v.duration)} · 原檔 ${fmtBytes(v.size || 0)} · 後處理 ${((v.processing_ms || 0) / 1000).toFixed(1)}s · manifest <a class="mono" href="${v.manifest_url}" target="_blank">${v.manifest_url}</a></span></div>
    </div>
    <div class="side" id="side"></div>
  </div>`;
  post(`/v1/videos/${id}/view`).catch(() => {});
  api("/v1/videos?limit=20").then((vs) => { $("#side").innerHTML = vs.filter((x) => x.video_id !== id && x.status === "READY").map((x) => card(x, { small: true })).join(""); });

  const video = $("#vid");
  segLog.length = 0;
  if (!window.Hls || !Hls.isSupported()) {          // Safari：原生 HLS（沒有 hls.js 的統計 / 節流）
    video.src = v.manifest_url; return;
  }
  // 只往前緩衝 ~12s（預設會一路緩衝到 60MB，本機網速下整支影片一下就載完，ABR 就沒有機會切換）
  const hls = new Hls({ fLoader: makeLoader(), capLevelToPlayerSize: false, startLevel: -1,
                        xhrSetup: (xhr) => { if (LIMIT_KBPS) xhr.setRequestHeader("X-Throttle-Bps", String(LIMIT_KBPS * 125)); },
                        maxBufferLength: 12, maxMaxBufferLength: 20, maxBufferSize: 1_000_000 });
  hls.loadSource(v.manifest_url);
  hls.attachMedia(video);
  onLeave(() => { hls.destroy(); LIMIT_KBPS = 0; });
  hls.on(Hls.Events.MANIFEST_PARSED, (_, d) => {
    $("#q").innerHTML = `<option value="-1">自動（ABR）</option>` + d.levels.map((l, i) => `<option value="${i}">${l.height}p · ${Math.round(l.bitrate / 1000)} kbps</option>`).join("");
    // 瀏覽器擋有聲自動播放 → 先靜音播放（使用者可自己取消靜音）
    video.play().catch(() => { video.muted = true; video.play().catch(() => {}); toast("已靜音自動播放，點播放器可取消靜音"); });
  });
  window.__hls = hls;
  $("#q").onchange = (e) => { hls.currentLevel = +e.target.value; };
  $("#bw").onchange = (e) => { LIMIT_KBPS = +e.target.value; toast(LIMIT_KBPS ? `模擬頻寬 ${LIMIT_KBPS} kbps：hls.js 量到的頻寬下降後會自動降畫質` : "不限頻寬"); };
  $("#nerdBtn").onclick = () => $("#nerd").classList.toggle("on");
  const nerd = () => {
    const lv = hls.levels[hls.currentLevel];
    const buf = video.buffered.length ? video.buffered.end(video.buffered.length - 1) - video.currentTime : 0;
    const q = video.getVideoPlaybackQuality ? video.getVideoPlaybackQuality() : {};
    $("#qnow").textContent = lv ? `目前 ${lv.height}p${hls.autoLevelEnabled ? "（自動）" : "（手動）"}` : "";
    $("#nerd").innerHTML = `
      <div><b>Video ID</b>${id}</div>
      <div><b>目前畫質</b>${lv ? `${lv.width}×${lv.height} @ ${Math.round(lv.bitrate / 1000)} kbps` : "-"} ${hls.autoLevelEnabled ? "(ABR)" : "(manual)"}</div>
      <div><b>下一段畫質</b>${hls.nextLoadLevel >= 0 && hls.levels[hls.nextLoadLevel] ? hls.levels[hls.nextLoadLevel].height + "p" : "-"}</div>
      <div><b>頻寬估計</b>${Math.round((hls.bandwidthEstimate || 0) / 1000)} kbps${LIMIT_KBPS ? `（限制 ${LIMIT_KBPS}）` : ""}</div>
      <div><b>Buffer</b>${buf.toFixed(1)} s</div>
      <div><b>丟幀</b>${q.droppedVideoFrames ?? "-"} / ${q.totalVideoFrames ?? "-"}</div>
      <table><tr><td>seg</td><td>畫質</td><td>大小</td><td>耗時</td><td>CDN</td></tr>
      ${segLog.map((s) => `<tr><td>#${s.sn}</td><td>${hls.levels[s.level]?.height ?? "?"}p</td><td>${fmtBytes(s.bytes)}</td><td>${s.ms} ms</td><td class="${s.cache === "HIT" ? "hit" : "miss"}">${s.cache || "-"}</td></tr>`).join("")}</table>`;
  };
  const t = setInterval(nerd, 500);
  onLeave(() => clearInterval(t));
}

// ====================================================================== 上傳工作室（multipart 可續傳）
const PAR = 4;                                        // 同時上傳幾個 part
const fp = (f) => `tube:upload:${f.name}:${f.size}:${f.lastModified}`;   // 檔案指紋 → video_id（重整頁面後續傳）

class Uploader {
  constructor(file, onUpdate) {
    this.file = file; this.onUpdate = onUpdate; this.state = {}; this.xhrs = new Set(); this.paused = false;
    this.bytesDone = 0; this.t0 = 0; this.bytesAtStart = 0; this.urls = {};
  }
  async start({ title, description }) {
    const saved = localStorage.getItem(fp(this.file));
    if (saved) {                                       // 續傳：只靠 server 記錄的 chunk 狀態
      try {
        const st = await api(`/v1/videos/${saved}/upload`);
        if (st.status === "UPLOADING" && st.size === this.file.size) {
          Object.assign(this, { vid: saved, partSize: st.part_size, total: st.total_parts });
          st.done.forEach((n) => (this.state[n] = "ok"));
          this.bytesDone = st.done_bytes; this.resumed = st.done.length;
          return this.run();
        }
      } catch { /* 找不到就重新開始 */ }
    }
    const r = await post("/v1/videos", { title, description, filename: this.file.name, size: this.file.size, content_type: this.file.type || "video/mp4" });
    Object.assign(this, { vid: r.video_id, partSize: r.part_size, total: r.total_parts });
    localStorage.setItem(fp(this.file), this.vid);
    return this.run();
  }
  async presign(nums) {
    const need = nums.filter((n) => !this.urls[n]);
    for (let i = 0; i < need.length; i += 100) {
      const r = await post(`/v1/videos/${this.vid}/parts/presign`, { part_numbers: need.slice(i, i + 100) });
      Object.assign(this.urls, r.urls);
    }
  }
  putPart(n) {
    return new Promise((resolve, reject) => {
      const start = (n - 1) * this.partSize, blob = this.file.slice(start, Math.min(start + this.partSize, this.file.size));
      const xhr = new XMLHttpRequest(); this.xhrs.add(xhr);
      let sent = 0;
      xhr.upload.onprogress = (e) => { this.bytesDone += e.loaded - sent; sent = e.loaded; this.onUpdate(); };
      xhr.onload = () => { this.xhrs.delete(xhr);
        if (xhr.status >= 200 && xhr.status < 300) resolve({ etag: (xhr.getResponseHeader("ETag") || "").replaceAll('"', ""), size: blob.size });
        else { this.bytesDone -= sent; if (xhr.status === 403) delete this.urls[n]; reject(new Error(`PUT part ${n} → ${xhr.status}`)); } };
      xhr.onerror = xhr.onabort = () => { this.xhrs.delete(xhr); this.bytesDone -= sent; reject(new Error("aborted")); };
      xhr.open("PUT", this.urls[n]);                  // 直接打物件儲存（presigned），不經過我們的服務
      xhr.send(blob);
    });
  }
  async run() {
    this.paused = false; this.t0 = performance.now(); this.bytesAtStart = this.bytesDone;
    const todo = []; for (let n = 1; n <= this.total; n++) if (this.state[n] !== "ok") todo.push(n);
    await this.presign(todo);
    const worker = async () => {
      while (!this.paused) {
        const n = todo.shift(); if (!n) return;
        this.state[n] = "up"; this.onUpdate();
        try {
          const { etag, size } = await this.putPart(n);
          this.state[n] = "done"; this.onUpdate();
          const r = await post(`/v1/videos/${this.vid}/parts`, { parts: [{ part_number: n, etag, size }] });   // server：ListParts 比對 ETag
          this.state[n] = r.verified.includes(n) ? "ok" : "err";
        } catch (e) {
          if (this.paused) { this.state[n] = undefined; return; }
          this.state[n] = "err"; this.onUpdate();
          await new Promise((r) => setTimeout(r, 1000)); if (!this.urls[n]) await this.presign([n]);
          this.state[n] = undefined; todo.push(n);     // 失敗的 part 重排
        }
        this.onUpdate();
      }
    };
    await Promise.all(Array.from({ length: PAR }, worker));
    if (this.paused) return "paused";
    const r = await post(`/v1/videos/${this.vid}/complete`);
    localStorage.removeItem(fp(this.file));
    return r.status;
  }
  pause() { this.paused = true; this.xhrs.forEach((x) => x.abort()); }
  get speed() { const s = ((this.finished || performance.now()) - this.t0) / 1000; return s > 0.3 ? (this.bytesDone - this.bytesAtStart) / s : 0; }
}

async function studio(el) {
  const [, , existing] = location.hash.split("/");
  el.innerHTML = `
  <div class="studio">
    <h2 style="margin:4px 0 12px">上傳影片</h2>
    <div class="drop" id="drop"><div class="big">⬆️</div><div style="font-size:15px">將影片檔拖放到這裡，或</div>
      <div style="margin-top:12px"><label><input type="file" id="file" accept="video/*" hidden /><span class="primary" style="display:inline-block;background:#0f0f0f;color:#fff;border-radius:18px;padding:8px 16px;cursor:pointer">選取檔案</span></label></div>
      <div class="muted" style="margin-top:12px;font-size:12px">切成 ${META.part_size_mb} MB 的 part，用 presigned URL 直傳物件儲存（S3 multipart）；中斷後重新選同一個檔案會從斷點續傳。</div></div>
    <div class="form" id="form" hidden>
      <div class="full"><label class="muted">標題</label><input id="title" maxlength="100" /></div>
      <div class="full"><label class="muted">說明</label><textarea id="desc" rows="2" maxlength="5000"></textarea></div>
    </div>
    <div class="box" id="upbox" hidden>
      <h3><span id="upTitle">上傳</span><span class="row"><button id="pauseBtn">⏸ 暫停</button><button id="crashBtn" class="danger" title="中止所有上傳、丟掉頁面上的狀態（像是瀏覽器當掉）">💥 模擬中斷</button><button id="startBtn" class="primary">開始上傳</button></span></h3>
      <div class="prog"><i id="bar" style="width:0"></i></div>
      <div class="row muted" id="upInfo"></div>
      <div class="parts" id="parts"></div>
      <div class="legend"><span><i style="background:#e8e8e8"></i>等待</span><span><i style="background:#a8c7fa"></i>上傳中（直傳 S3）</span><span><i style="background:#7c6ff7"></i>已上傳</span><span><i style="background:#1e8e3e"></i>server 以 ListParts 驗過 ETag</span><span><i style="background:#d93025"></i>失敗（會重試）</span></div>
    </div>
    <div class="box" id="dagbox" hidden>
      <h3><span>後處理 DAG <span class="muted" id="dagStatus" style="font-weight:400"></span></span><span class="row"><a id="tlink" target="_blank" class="muted">在 Temporal UI 看 ↗</a><button id="killBtn" class="danger">💥 kill 一台忙碌的 worker</button><a id="watchLink" hidden><button class="primary">▶ 觀看</button></a></span></h3>
      <div class="dag" id="dag"></div>
      <div class="legend"><span><i class="st-PENDING"></i>等待</span><span><i class="st-RUNNING"></i>執行中</span><span><i class="st-DONE"></i>完成</span><span><i class="st-RETRYING"></i>失敗、Temporal 重試中</span><span>邊框顏色 = 哪台 worker</span></div>
    </div>
  </div>`;
  let up = null, file = null;
  const drawUpload = () => {
    if (!up || !up.total) return;
    const cells = []; let ok = 0;
    for (let n = 1; n <= up.total; n++) { const s = up.state[n]; if (s === "ok") ok++; cells.push(`<i class="${s || ""}" title="part ${n}"></i>`); }
    $("#parts").innerHTML = cells.join("");
    $("#bar").style.width = `${Math.min(100, (100 * up.bytesDone) / file.size)}%`;
    $("#upInfo").innerHTML = `<span class="mono">${up.vid}</span><span>${fmtBytes(Math.max(0, up.bytesDone))} / ${fmtBytes(file.size)}</span><span>${ok}/${up.total} parts</span><span>${fmtBytes(up.speed)}/s</span>${up.resumed ? `<span>↻ 續傳：server 記得已完成 ${up.resumed} 個 part</span>` : ""}`;
  };
  const pick = (f) => {
    if (!f) return;
    file = f; $("#form").hidden = false; $("#upbox").hidden = false;
    $("#title").value = f.name.replace(/\.[^.]+$/, "");
    $("#upTitle").textContent = `${f.name}（${fmtBytes(f.size)}）`;
    const saved = localStorage.getItem(fp(f));
    $("#startBtn").textContent = saved ? "↻ 續傳" : "開始上傳";
    $("#startBtn").disabled = false;
  };
  $("#file").onchange = (e) => pick(e.target.files[0]);
  const drop = $("#drop");
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); pick(e.dataTransfer.files[0]); };
  $("#startBtn").onclick = async () => {
    $("#startBtn").disabled = true; $("#drop").hidden = true; $("#form").hidden = true;
    if (up && up.paused) { const r = await up.run(); return after(r); }
    up = new Uploader(file, drawUpload);
    try { after(await up.start({ title: $("#title").value || file.name, description: $("#desc").value })); }
    catch (e) { toast(`上傳失敗：${e.message}`); $("#startBtn").disabled = false; }
  };
  $("#pauseBtn").onclick = () => { if (up) { up.pause(); $("#startBtn").disabled = false; $("#startBtn").textContent = "▶ 繼續"; drawUpload(); } };
  $("#crashBtn").onclick = () => {
    if (!up) return;
    up.pause(); up = null; $("#parts").innerHTML = ""; $("#bar").style.width = 0; $("#upInfo").textContent = "頁面上的上傳狀態都丟了。重新選同一個檔案 → 從 server 記錄的進度續傳。";
    $("#startBtn").textContent = "↻ 續傳"; $("#startBtn").disabled = false; $("#drop").hidden = false; $("#form").hidden = false;
    toast("模擬中斷：只剩 server（DynamoDB）記得哪些 part 已完成");
  };
  onLeave(() => up && up.pause());
  const after = (status) => {
    if (status === "paused") return;
    up.finished = performance.now();
    $("#startBtn").textContent = "完成"; $("#pauseBtn").hidden = true; $("#crashBtn").hidden = true; drawUpload();
    toast(`上傳完成（${status}）：等物件儲存的事件觸發後處理`);
    showDag(up.vid); $("#dagbox").scrollIntoView({ behavior: "smooth", block: "start" });
  };
  const showDag = (vid) => {
    $("#dagbox").hidden = false;
    const tick = async () => {
      const t = await api(`/v1/videos/${vid}/tasks`).catch(() => null); if (!t) return;
      $("#dagStatus").textContent = `${STATUS[t.status] || t.status}${t.processing_ms ? ` · ${(t.processing_ms / 1000).toFixed(1)}s` : ""}`;
      if (t.temporal_url) $("#tlink").href = t.temporal_url;
      $("#dag").innerHTML = renderDag(t.tasks);
      if (t.status === "READY") { $("#watchLink").hidden = false; $("#watchLink").href = `#/watch/${vid}`; $("#killBtn").hidden = true; clearInterval(h); }
      if (t.status === "FAILED") clearInterval(h);
    };
    const h = setInterval(tick, 700); tick(); onLeave(() => clearInterval(h));
  };
  $("#killBtn").onclick = async () => {
    const s = await api("/api/system");
    const w = s.workers.filter((x) => x.running && x.running.length).sort((a, b) => b.running.length - a.running.length)[0];
    if (!w) return toast("目前沒有 worker 在跑任務");
    await post(`/api/debug/kill-worker?node=${w.node_id}&mode=hard`).catch(() => {});
    toast(`💥 kill ${w.node_id}（${w.running.length} 個 activity 跑到一半）→ heartbeat 逾時後 Temporal 會重排到其他 worker`);
  };
  if (existing) {                                       // 從首頁點進處理中的影片
    $("#drop").hidden = true;
    const v = await api(`/v1/videos/${existing}`).catch(() => null);
    if (v) { $("#upbox").hidden = true; showDag(existing); $("#dagbox").querySelector("h3 span").insertAdjacentHTML("afterbegin", `${esc(v.title)} · `); }
  }
}

function renderDag(tasks) {
  const by = Object.fromEntries(tasks.map((t) => [t.task, t]));
  const nd = (name, label) => { const t = by[name] || { status: "PENDING" };
    return `<div class="node st-${t.status}" style="border-color:${t.worker ? wcolor(t.worker) : "#e5e5e5"}" title="${esc(name)}：${t.status}${t.worker ? ` · ${t.worker}` : ""}${t.attempt > 1 ? ` · 第 ${t.attempt} 次嘗試` : ""}${t.error ? `\n${esc(t.error)}` : ""}">${label}<small>${t.ms ? (t.ms / 1000).toFixed(1) + "s" : t.status === "RUNNING" ? "…" : ""}${t.worker ? `<span class="wtag" style="background:${wcolor(t.worker)}">${esc(t.worker)}</span>` : ""}${t.attempt > 1 ? ` ↻${t.attempt}` : ""}</small></div>`; };
  const rends = [...new Set(tasks.filter((t) => t.task.startsWith("transcode:")).map((t) => t.task.split(":")[1]))]
    .sort((a, b) => parseInt(a) - parseInt(b));
  const nseg = Math.max(0, ...tasks.filter((t) => t.task.startsWith("transcode:")).map((t) => +t.task.split(":")[2] + 1));
  const hasAudio = !!by["audio"];
  const segRow = (r) => `<div class="seggrid" style="grid-template-columns:repeat(${nseg}, minmax(8px, 18px))">${Array.from({ length: nseg }, (_, i) => {
    const t = by[`transcode:${r}:${String(i).padStart(4, "0")}`] || { status: "PENDING" };
    return `<div class="seg st-${t.status}" style="${t.worker ? `box-shadow: inset 0 -3px 0 ${wcolor(t.worker)}` : ""}" title="segment ${i} · ${r} · ${t.status}${t.worker ? " · " + t.worker : ""}${t.attempt > 1 ? " · 第 " + t.attempt + " 次" : ""}"></div>`; }).join("")}</div>`;
  if (!tasks.length) return `<div class="muted">等待「上傳完成」事件觸發 workflow…</div>`;
  return `
    <div class="stage"><h4>1 · probe</h4>${nd("probe", "ffprobe")}</div><div class="arrow">→</div>
    <div class="stage" style="flex:1"><h4>2 · 平行轉碼（${nseg} 段 × ${rends.length} 畫質${hasAudio ? " + 音訊" : ""}）</h4>
      ${rends.map((r) => `<div class="row" style="gap:6px;flex-wrap:nowrap"><span class="mono" style="width:48px;flex-shrink:0">${r}</span>${segRow(r)}</div>`).join("")}
      <div class="row" style="gap:6px">${hasAudio ? nd("audio", "🔊 音訊（整條）") : ""}${nd("thumbnail", "🖼 縮圖")}</div></div><div class="arrow">→</div>
    <div class="stage"><h4>3 · 打包 fMP4（fan-in）</h4>${rends.map((r) => nd(`package:${r}`, r)).join("")}${hasAudio ? nd("package:audio", "audio") : ""}</div><div class="arrow">→</div>
    <div class="stage"><h4>4 · manifest</h4>${nd("manifest", "master.m3u8")}</div><div class="arrow">→</div>
    <div class="stage"><h4>5 · 完成</h4>${nd("finalize", "READY")}</div>`;
}

// ====================================================================== 系統狀態
async function system(el) {
  el.innerHTML = `<h2 style="margin:4px 0 12px">系統狀態</h2><div class="cols" id="sys"></div>`;
  const draw = async () => {
    const s = await api("/api/system").catch((e) => ({ error: e.message }));
    const q = s.queue || {}, c = s.cache || {};
    $("#sys").innerHTML = `
      <div class="box"><h3>Temporal task queue <span class="mono muted">${esc(q.task_queue || "")}</span></h3>
        <div class="kv"><span>activity backlog</span><span><b>${q.activity?.backlog ?? "—"}</b>（auto-scaling 依據）</span>
        <span>activity pollers</span><span>${(q.activity?.pollers || []).map((p) => `<span class="pill ok">${esc(p)}</span>`).join("") || "—"}</span>
        <span>workflow pollers</span><span>${(q.workflow?.pollers || []).length}</span></div></div>
      <div class="box"><h3>Workers（ffmpeg）</h3>${!(s.workers || []).length ? `<div class="muted">沒有設定 WORKER_URLS（AWS：worker 沒有對外 port）→ 以 Temporal pollers 為準：</div>${(q.activity?.pollers || []).map((p) => `<span class="wtag" style="background:${wcolor(p)}">${esc(p)}</span>`).join(" ") || "—"}` : ""}${(s.workers || []).map((w) => w.down
        ? `<div class="row" style="margin:6px 0"><span class="pill bad">down</span><span class="mono">${esc(w.url)}</span></div>`
        : `<div style="margin:8px 0"><div class="row"><span class="wtag" style="background:${wcolor(w.node_id)}">${esc(w.node_id)}</span><span class="pill ${w.running.length ? "run" : "ok"}">${w.running.length}/${w.max_concurrent} 執行中</span><span class="muted">uptime ${w.uptime_s}s</span>
          <button class="danger" data-kill="${esc(w.node_id)}" style="padding:2px 10px;margin-left:auto">kill</button></div>
          <div class="mono muted" style="margin-top:4px">${w.running.map(esc).join("<br>") || "（閒置）"}</div></div>`).join("")}
        <div class="muted" style="font-size:12px">被 kill 的 worker 用 <span class="mono">docker compose start worker-N</span> 拉回來</div></div>
      <div class="box"><h3>Metadata cache（Redis）</h3><div class="kv"><span>命中率</span><span><b>${c.hit_ratio != null ? Math.round(c.hit_ratio * 100) + "%" : "—"}</b>（hit ${c.hit ?? 0} / miss ${c.miss ?? 0}）</span>
        <span>觀看數待寫回</span><span>${c.views_pending_videos ?? 0} 支影片（每 5s 批次寫回 DynamoDB）</span><span>已 flush</span><span>${c.flushes ?? 0} 次</span><span>回應的 api</span><span>${esc(s.api || "")}</span></div></div>
      <div class="box"><h3>Trigger（物件儲存事件 → workflow）</h3>${s.trigger ? `<div class="kv">${Object.entries(s.trigger.stats || {}).map(([k, v]) => `<span>${esc(k)}</span><span>${v}</span>`).join("")}</div>
        <div class="mono muted" style="margin-top:8px">${(s.trigger.recent || []).slice().reverse().map((r) => `${new Date(r.t).toLocaleTimeString()} ${r.video_id} ${r.result}`).join("<br>")}</div>` : "—"}</div>`;
    document.querySelectorAll("[data-kill]").forEach((b) => (b.onclick = async () => { await post(`/api/debug/kill-worker?node=${b.dataset.kill}&mode=hard`).catch(() => {}); toast(`💥 kill ${b.dataset.kill}`); setTimeout(draw, 800); }));
  };
  await draw(); const t = setInterval(draw, 2000); onLeave(() => clearInterval(t));
}

// ====================================================================== boot
(async () => {
  META = await api("/api/config/meta").catch(() => ({}));
  if (META.temporal_ui_url) $("#temporalLink").href = META.temporal_ui_url;
  window.addEventListener("hashchange", route);
  route();
})();
