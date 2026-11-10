// k6：觀看端壓測（單檔兩場景）。run.sh 包裝；直接跑：SCENARIO=watch k6 run watch.js
//
//   watch：每個 VU = 一個 HLS 播放器。一次 iteration = 看一支影片：
//          GET /v1/videos/{id}（metadata，Redis cache-aside）→ GET master.m3u8 → 選一種畫質
//          → GET {rendition}/index.m3u8 + audio/index.m3u8 → init.mp4 → 依序抓 seg_xxxxx.m4s（影像 + 音軌同時抓，
//          像 hls.js 的 demuxed audio）→ 第一個 segment 到手後 POST /view
//          TARGET=cdn（預設）走 nginx /v/*（proxy_cache）；TARGET=origin 直接打 MinIO（繞過 CDN，對照組）
//   hot：  VUS 個 VU 對「同一支」影片狂打 POST /view + GET metadata → 驗證觀看數（run.sh 跑完等 flush 後比對 DynamoDB）
//
// env：BASE_URL（http://localhost:8070）、ORIGIN_URL（http://localhost:9100）、TARGET、VUS、DURATION、
//      RENDITION（固定畫質，例 720p；預設依權重隨機）、MAX_SEGS（每次最多看幾個 segment；預設全部）、
//      PACE（每個 segment 之間 sleep 秒數；預設 0 = 盡快抓完 = 壓最大吞吐；PACE=4 ≈ 即時播放）、BUFFER（3）、JITTER（20，PACE > 0 時起播隨機延後秒數）、MIXED_AE=1（每個 VU 隨機一種瀏覽器的
//      Accept-Encoding，示範 Vary 造成的快取碎片）、VIDEO_ID（hot 用；預設取最新的 READY 影片）、VIDEO_IDS（watch：只看這幾支，逗號分隔）、SMOKE=1
import http from "k6/http";
import { check, sleep } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";

const SCENARIO = __ENV.SCENARIO || "watch";
const BASE = (__ENV.BASE_URL || "http://localhost:8070").replace(/\/$/, "");
const ORIGIN = (__ENV.ORIGIN_URL || "http://localhost:9100").replace(/\/$/, "");
const TARGET = __ENV.TARGET || "cdn";
const SMOKE = __ENV.SMOKE === "1";
const VUS = parseInt(__ENV.VUS || (SMOKE ? "5" : SCENARIO === "hot" ? "100" : "50"), 10);
const DURATION = __ENV.DURATION || (SMOKE ? "15s" : "60s");
const MAX_SEGS = parseInt(__ENV.MAX_SEGS || "0", 10);
const PACE = parseFloat(__ENV.PACE || "0");
const MIXED_AE = __ENV.MIXED_AE === "1";
const BUFFER = parseInt(__ENV.BUFFER || "3", 10);  // PACE > 0 時：前 BUFFER 個 segment 不等（起播先塞 buffer），之後每個等 PACE 秒

// 畫質權重（行動 / 桌機混合的粗略分布）
const WEIGHTS = { "240p": 5, "360p": 15, "480p": 25, "720p": 35, "1080p": 20 };
// 不同瀏覽器實際送的 Accept-Encoding（MIXED_AE=1 時每個 VU 隨機一種）
const AE_VARIANTS = ["gzip, deflate, br, zstd", "gzip, deflate, br", "gzip, deflate", "identity"];

// ---- metrics
const segTtfb = new Trend("seg_ttfb", true);           // 全部 segment（影像 + 音軌 + init）
const segMs = new Trend("seg_ms", true);
const segTtfbHit = new Trend("seg_ttfb_hit", true);
const segTtfbMiss = new Trend("seg_ttfb_miss", true);
const segMsHit = new Trend("seg_ms_hit", true);
const segMsMiss = new Trend("seg_ms_miss", true);
const cdnHit = new Rate("cdn_hit");                    // X-Cache-Status == HIT（只算 segment / init）
const manifestMs = new Trend("manifest_ms", true);
const metaMs = new Trend("meta_ms", true);
const metaHit = new Rate("meta_cache_hit");            // 回應 cache == "hit"
const viewMs = new Trend("view_ms", true);
const startupMs = new Trend("startup_ms", true);       // metadata → 第一個 segment（影像 + 音軌）到手 ≈ 首幀時間
const segBytes = new Counter("seg_bytes");
const segments = new Counter("segments");
const plays = new Counter("plays");
const viewsOk = new Counter("views_ok");
const errors = new Counter("errors");
const viewsRegress = new Counter("views_regressions");  // hot：同一個 VU 看到 views 變小
const viewsDropMax = new Trend("views_drop");           // hot：變小的幅度
const stalls = new Counter("stalls");                   // PACE > 0：一個 segment（影像 + 音軌）下載時間 > PACE → 播放器會卡

export const options = {
  scenarios: {
    [SCENARIO]: { executor: "constant-vus", vus: VUS, duration: DURATION, gracefulStop: "30s" },
  },
  summaryTrendStats: ["avg", "min", "med", "p(90)", "p(95)", "p(99)", "max"],
  thresholds: SCENARIO === "hot"
    ? { errors: ["count==0"], "view_ms": ["p(95)<200"], "meta_ms": ["p(95)<200"] }
    : { errors: ["count==0"], "seg_ttfb": ["p(95)<500"], "meta_ms": ["p(95)<300"] },
  // 播放器不需要 k6 保留 segment 內容；manifest 另外指定 responseType: "text"
  discardResponseBodies: true,
};

export function setup() {
  if (SCENARIO === "hot") {
    let vid = __ENV.VIDEO_ID;
    if (!vid) {
      const feed = http.get(`${BASE}/v1/videos?limit=100`, { responseType: "text" }).json();
      vid = feed.filter((v) => v.status === "READY")[0].video_id;
    }
    const v = http.get(`${BASE}/v1/videos/${vid}`, { responseType: "text" }).json();
    console.log(`hot: video=${vid} views(before)=${v.views}`);
    return { vid, before: v.views };
  }
  const feed = http.get(`${BASE}/v1/videos?limit=100`, { responseType: "text" }).json();
  let vids = feed.filter((v) => v.status === "READY").map((v) => v.video_id);
  if (__ENV.VIDEO_IDS) {                       // 只看指定的影片（逗號分隔）
    const want = __ENV.VIDEO_IDS.split(",").map((x) => x.trim()).filter(Boolean);
    vids = want.filter((id) => vids.includes(id));
    if (vids.length !== want.length) console.warn(`VIDEO_IDS 中有不是 READY 的：${want.filter((id) => !vids.includes(id))}`);
  }
  if (!vids.length) throw new Error("沒有 READY 的影片：先跑 ./run.sh upload 或 scripts/smoke.py");
  console.log(`watch: target=${TARGET} videos=${vids.length} vus=${VUS} duration=${DURATION} rendition=${__ENV.RENDITION || "weighted"} max_segs=${MAX_SEGS || "all"} pace=${PACE}s buffer=${BUFFER} mixed_ae=${MIXED_AE}`);
  return { vids };
}

function pickRendition(names) {
  if (__ENV.RENDITION && names.includes(__ENV.RENDITION)) return __ENV.RENDITION;
  const total = names.reduce((s, n) => s + (WEIGHTS[n] || 1), 0);
  let r = Math.random() * total;
  for (const n of names) { r -= WEIGHTS[n] || 1; if (r <= 0) return n; }
  return names[names.length - 1];
}

function mediaUris(text) {
  const out = { init: null, segs: [] };
  for (const ln of text.split("\n")) {
    const m = ln.match(/^#EXT-X-MAP:URI="([^"]+)"/);
    if (m) out.init = m[1];
    else if (ln && !ln.startsWith("#")) out.segs.push(ln.trim());
  }
  return out;
}

const AE = MIXED_AE ? AE_VARIANTS[__VU % AE_VARIANTS.length] : AE_VARIANTS[0];
const HDR = { "Accept-Encoding": AE };

let logged = 0;
function logErr(what, res) {   // 每個 VU 只印前 3 筆，方便看是 4xx/5xx 還是連線錯誤
  if (logged++ < 3) console.warn(`VU${__VU} ${what} ${res.status} ${res.error_code || ""} ${res.error || ""} ${res.request.url}`);
}

function recordSeg(res) {
  if (res.status !== 200) { errors.add(1, { what: "segment", status: String(res.status) }); logErr("segment", res); return false; }
  segTtfb.add(res.timings.waiting);
  segMs.add(res.timings.duration);
  segments.add(1);
  segBytes.add(parseInt(res.headers["Content-Length"] || "0", 10));
  if (TARGET === "cdn") {
    const hit = (res.headers["X-Cache-Status"] || "") === "HIT";
    cdnHit.add(hit);
    (hit ? segTtfbHit : segTtfbMiss).add(res.timings.waiting);
    (hit ? segMsHit : segMsMiss).add(res.timings.duration);
  }
  return true;
}

function getMeta(vid) {
  const r = http.get(`${BASE}/v1/videos/${vid}`, { responseType: "text", tags: { name: "meta" } });
  metaMs.add(r.timings.duration);
  if (r.status !== 200) {
    errors.add(1, { what: "meta", status: String(r.status) });
    logErr("meta", r);
    sleep(1);                                  // 播放器拿不到 metadata 會退避，不要變成 tight loop
    return null;
  }
  const j = r.json();
  metaHit.add(j.cache === "hit");
  return j;
}

function postView(vid) {
  const r = http.post(`${BASE}/v1/videos/${vid}/view`, null, { tags: { name: "view" } });
  viewMs.add(r.timings.duration);
  if (r.status === 200) viewsOk.add(1);
  else errors.add(1, { what: "view", status: String(r.status) });
}

function watch(data) {
  // 即時播放模式：觀眾不會在同一毫秒一起按播放 → 第一次 iteration 隨機延後 0–JITTER 秒，避免 1000 VU 同步成一波一波
  if (PACE > 0 && __ITER === 0) sleep(Math.random() * parseFloat(__ENV.JITTER || "20"));
  const vid = data.vids[Math.floor(Math.random() * data.vids.length)];
  const t0 = Date.now();
  const meta = getMeta(vid);
  if (!meta || !meta.manifest_url) return;
  const base = TARGET === "origin" ? `${ORIGIN}/tube-media/v/${vid}` : `${BASE}/v/${vid}`;
  const txt = { responseType: "text", headers: HDR };

  const master = http.get(`${base}/master.m3u8`, { ...txt, tags: { name: "master" } });
  manifestMs.add(master.timings.duration);
  if (!check(master, { "master 200": (r) => r.status === 200 })) { errors.add(1, { what: "master" }); return; }
  const names = master.body.split("\n").filter((l) => l.endsWith("/index.m3u8") && !l.startsWith("#")).map((l) => l.split("/")[0]);
  const hasAudio = master.body.includes("TYPE=AUDIO");
  const rend = pickRendition(names);

  const reqs = [["GET", `${base}/${rend}/index.m3u8`, null, { ...txt, tags: { name: "playlist" } }]];
  if (hasAudio) reqs.push(["GET", `${base}/audio/index.m3u8`, null, { ...txt, tags: { name: "playlist" } }]);
  const pls = http.batch(reqs);
  for (const p of pls) {
    manifestMs.add(p.timings.duration);
    if (p.status !== 200) { errors.add(1, { what: "playlist", status: String(p.status) }); return; }
  }
  const v = mediaUris(pls[0].body);
  const a = hasAudio ? mediaUris(pls[1].body) : { init: null, segs: [] };
  const opt = { headers: HDR, tags: { name: "segment", rendition: rend } };
  const aopt = { headers: HDR, tags: { name: "segment", rendition: "audio" } };

  // init.mp4（影像 + 音軌）
  const inits = [["GET", `${base}/${rend}/${v.init}`, null, opt]];
  if (a.init) inits.push(["GET", `${base}/audio/${a.init}`, null, aopt]);
  for (const r of http.batch(inits)) recordSeg(r);

  const n = MAX_SEGS > 0 ? Math.min(MAX_SEGS, v.segs.length) : v.segs.length;
  for (let i = 0; i < n; i++) {
    const tSeg = Date.now();
    const batch = [["GET", `${base}/${rend}/${v.segs[i]}`, null, opt]];
    if (a.segs[i]) batch.push(["GET", `${base}/audio/${a.segs[i]}`, null, aopt]);
    let ok = true;
    for (const r of http.batch(batch)) ok = recordSeg(r) && ok;
    if (i === 0) {
      if (ok) startupMs.add(Date.now() - t0);
      postView(vid);                       // 開始播放才算一次觀看
    }
    if (PACE > 0 && i >= BUFFER - 1) {
      const took = (Date.now() - tSeg) / 1000;
      if (i >= BUFFER && took > PACE) stalls.add(1);
      sleep(Math.max(0, PACE - took));
    }
  }
  plays.add(1);
}

let lastViews = -1;
function hot(data) {
  postView(data.vid);
  const m = getMeta(data.vid);
  if (m) {
    if (lastViews >= 0 && m.views < lastViews) { viewsRegress.add(1); viewsDropMax.add(lastViews - m.views); }
    lastViews = Math.max(lastViews, m.views);
  }
}

export default function (data) {
  if (SCENARIO === "hot") hot(data);
  else watch(data);
}

export function teardown(data) {
  if (SCENARIO === "hot") {
    const v = http.get(`${BASE}/v1/videos/${data.vid}`, { responseType: "text" }).json();
    console.log(`hot: video=${data.vid} views(GET right after)=${v.views} before=${data.before} → GET 增加 ${v.views - data.before}`);
  }
}
