// k6：上傳 + 後處理吞吐壓測。run.sh 包裝；直接跑：SAMPLE=/tmp/tubelt/up_30_720.mp4 VUS=6 k6 run upload.js
//
// 每個 VU 上傳 1 支影片（同一個檔案、各自一支新 video），流程同 scripts/smoke.py（但不中斷）：
//   POST /v1/videos（CreateMultipartUpload）→ POST parts/presign → PUT 每個 part 直傳 MinIO（presigned URL，
//   不經過我們的服務；同時 PARALLEL 個 part）→ POST parts（回報 ETag，server ListParts 比對）→ POST complete
//   → 物件儲存事件 → trigger → Temporal DAG → 每秒 GET /v1/videos/{id} 直到 READY / FAILED
//
// env：BASE_URL（http://localhost:8070）、SAMPLE（必填，k6 init 時 open 進記憶體）、VUS（6）、PARALLEL（3）、
//      READY_TIMEOUT（900 秒）、STAGGER（每個 VU 晚幾秒開始；預設 0 = 同時爆發）
import http from "k6/http";
import { check, sleep } from "k6";
import { Counter, Rate, Trend } from "k6/metrics";

const BASE = (__ENV.BASE_URL || "http://localhost:8070").replace(/\/$/, "");
const SAMPLE = __ENV.SAMPLE;
if (!SAMPLE) throw new Error("SAMPLE=<path to mp4> 必填");
const VUS = parseInt(__ENV.VUS || "6", 10);
const PARALLEL = parseInt(__ENV.PARALLEL || "3", 10);
const READY_TIMEOUT = parseInt(__ENV.READY_TIMEOUT || "900", 10);
const STAGGER = parseFloat(__ENV.STAGGER || "0");
const DATA = open(SAMPLE, "b");                      // ArrayBuffer（每個 VU 各一份）
const SIZE = DATA.byteLength;

const createMs = new Trend("create_ms", true);
const presignMs = new Trend("presign_ms", true);
const partMs = new Trend("part_put_ms", true);
const reportMs = new Trend("report_ms", true);
const completeMs = new Trend("complete_ms", true);
const uploadS = new Trend("upload_s");                // 第一個 part PUT → 最後一個 part 完成
const uploadMBps = new Trend("upload_MBps");          // 每支影片的上傳吞吐（MB/s）
const readyS = new Trend("ready_s");                  // complete → READY（client 看到的「處理中」時間）
const processingS = new Trend("processing_s");        // server 記錄的 workflow 時間（processing_ms）
const readyAtS = new Trend("ready_at_s");             // 從壓測開始到這支 READY 的秒數 → max = 整批完成時間
const ready = new Counter("videos_ready");
const failed = new Counter("videos_failed");
const okRate = new Rate("upload_ok");
const errors = new Counter("errors");
const partRetries = new Counter("part_retries");      // PUT 失敗（status 0 / 5xx）重送；presigned URL 還有效，直接重送同一個 part

export const options = {
  scenarios: {
    upload: { executor: "per-vu-iterations", vus: VUS, iterations: 1, maxDuration: `${READY_TIMEOUT + 300}s` },
  },
  summaryTrendStats: ["avg", "min", "med", "p(95)", "max"],
  thresholds: { errors: ["count==0"], videos_failed: ["count==0"], upload_ok: ["rate==1"] },
};

export function setup() {
  const meta = http.get(`${BASE}/api/config/meta`).json();
  console.log(`upload: sample=${SAMPLE} (${(SIZE / 1e6).toFixed(1)} MB) vus=${VUS} parallel=${PARALLEL} part=${meta.part_size_mb}MB segment=${meta.segment_seconds}s`);
  return { t0: Date.now() };
}

function post(url, body, name) {
  return http.post(url, body === null ? null : JSON.stringify(body),
    { headers: { "Content-Type": "application/json" }, tags: { name }, timeout: "60s" });
}

function fail(what, r) {
  errors.add(1, { what });
  console.error(`VU${__VU} ${what}: ${r.status} ${String(r.body).slice(0, 200)}`);
  okRate.add(false);
}

export default function (data) {
  if (STAGGER > 0) sleep(STAGGER * (__VU - 1));
  const c = post(`${BASE}/v1/videos`, { title: `lt-upload VU${__VU}`, description: "k6 upload", filename: "lt.mp4",
    size: SIZE, content_type: "video/mp4" }, "create");
  createMs.add(c.timings.duration);
  if (c.status !== 200) return fail("create", c);
  const { video_id: vid, part_size: partSize, total_parts: total } = c.json();
  console.log(`LT_CREATED ${vid}`);              // run.sh 收集這行，跑完用 app.tools.prune --delete-ids 清掉

  const numbers = Array.from({ length: total }, (_, i) => i + 1);
  const urls = {};
  for (let i = 0; i < numbers.length; i += 100) {
    const p = post(`${BASE}/v1/videos/${vid}/parts/presign`, { part_numbers: numbers.slice(i, i + 100) }, "presign");
    presignMs.add(p.timings.duration);
    if (p.status !== 200) return fail("presign", p);
    Object.assign(urls, p.json().urls);
  }

  // PUT parts 直傳 MinIO，一次 PARALLEL 個（瀏覽器 uploader 常見做法）
  const done = [];
  const tUp = Date.now();
  for (let i = 0; i < total; i += PARALLEL) {
    const chunk = numbers.slice(i, i + PARALLEL);
    const req = (n) => ["PUT", urls[n], DATA.slice((n - 1) * partSize, Math.min(n * partSize, SIZE)),
      { tags: { name: "part" }, timeout: "180s" }];
    const res = http.batch(chunk.map(req));
    for (let j = 0; j < chunk.length; j++) {
      let r = res[j];
      const n = chunk[j];
      for (let a = 1; a <= 3 && (r.status === 0 || r.status >= 500); a++) {   // 真的 uploader 也會重試單一 part
        partRetries.add(1, { status: String(r.status) });
        sleep(0.2 * a);
        const q = req(n);
        r = http.request(q[0], q[1], q[2], q[3]);
      }
      partMs.add(r.timings.duration);
      if (r.status !== 200) return fail(`put part ${n}`, r);
      const etag = (r.headers["Etag"] || r.headers["ETag"] || "").replace(/"/g, "");
      done.push({ part_number: n, etag, size: Math.min(n * partSize, SIZE) - (n - 1) * partSize });
    }
  }
  const upSec = (Date.now() - tUp) / 1000;
  uploadS.add(upSec);
  uploadMBps.add(SIZE / 1e6 / upSec);

  for (let i = 0; i < done.length; i += 100) {
    const r = post(`${BASE}/v1/videos/${vid}/parts`, { parts: done.slice(i, i + 100) }, "report");
    reportMs.add(r.timings.duration);
    if (r.status !== 200) return fail("report", r);
    const j = r.json();
    if (j.rejected.length) return fail(`report rejected ${JSON.stringify(j.rejected)}`, r);
  }
  const cp = post(`${BASE}/v1/videos/${vid}/complete`, null, "complete");
  completeMs.add(cp.timings.duration);
  if (cp.status !== 200) return fail("complete", cp);
  okRate.add(true);
  const tDone = Date.now();

  // 等後處理（client 端輪詢 metadata，跟上傳頁一樣）
  let st = "";
  while ((Date.now() - tDone) / 1000 < READY_TIMEOUT) {
    sleep(1);
    const g = http.get(`${BASE}/v1/videos/${vid}`, { tags: { name: "poll" } });
    if (g.status !== 200) continue;
    const v = g.json();
    st = v.status;
    if (st === "READY") {
      readyS.add((Date.now() - tDone) / 1000);
      if (v.processing_ms) processingS.add(v.processing_ms / 1000);
      readyAtS.add((Date.now() - data.t0) / 1000);
      ready.add(1);
      console.log(`VU${__VU} ${vid} READY: upload ${upSec.toFixed(1)}s, complete→READY ${((Date.now() - tDone) / 1000).toFixed(1)}s, workflow ${v.processing_ms}ms, renditions ${v.renditions.map((x) => x.name).join(",")}`);
      check(v, { "has manifest": (x) => !!x.manifest_url });
      return;
    }
    if (st === "FAILED") break;
  }
  failed.add(1);
  console.error(`VU${__VU} ${vid} not READY: status=${st}`);
}
