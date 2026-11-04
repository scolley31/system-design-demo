// Google Docs 協作編輯 WebSocket 壓測（k6）。場景由 env SCENARIO 切換。
//
//   BASE_URL  http(s):// 對外網址（本機 = http://localhost:8050（nginx）；ws 網址由它換成 ws(s)://）
//   SCENARIO  hot | many | failover
//             - hot：VUS 個編輯者擠在「同一份」文件 → 量單一 owner 的 per-doc 定序器（lock + Cassandra LWT + 廣播）
//             - many：VUS 個編輯者分散到 DOCS 份文件 → 看 consistent hashing 把負載攤到 doc-1 / doc-2
//             - failover：同 hot 的流量、threshold 放寬；跑的同時 kill / stop 這份文件的 owner（run.sh 會自動做，見 README）
//   VUS       編輯者數（hot / failover 預設 30，many 預設 200）；每份文件 ≤ MAX_EDITORS（100）
//   DOCS      文件數（hot / failover 固定 1，many 預設 50）
//   RATE      每個 VU 每秒打幾次字（= 本地 edit 數；預設 hot 5、many 2）。inflight 未 ack 時後續編輯 compose 進 buffer，
//             所以「送出的 op 數」≤ 本地 edit 數（ack 越慢、合併越多）
//   DURATION  打字多久（預設 60s；所有 VU 在同一個絕對時間點停手）
//   DOC_ID    指定文件（只用在 hot / failover；run.sh failover 會先建好文件、知道 owner 才能排程 kill）
//   SMOKE     設 1 → VUS 5、DOCS 2（many）、DURATION 15s
//
// OT：直接 import ../app/static/ot.js（瀏覽器用的同一份，ES module；k6 的 goja 吃得下）→ transform / compose / apply 只有一個來源。
// client 狀態機 = ot.js 的 OTClient（子類別只把 apply 換成 BMP 快速路徑，見 fastApply；inflight 最多 1 個 + buffer compose），外面再包重連規則（同 scripts/smoke_ws.py）：
//   - ack 的 client_seq != inflightSeq → 忽略（重送造成的 dup ack）
//   - resume 的 ops 裡出現自己的 op（client_id 相同）且 client_seq == inflightSeq → 當成 ack
//   - resume 處理完 → 用「同一個 client_seq」重送 inflight（server 依 applied[client_id] 去重）
//   - init 帶 reset（last_seq 太舊）→ 丟掉本地 inflight / buffer（記 resets、lost_local_edits）
//
// 正確性檢查：
//   1. seq 連續：同一條連線上收到的 op / ack 的 seq 必須剛好是 client.seq + 1（server 對每個 session 的 queue 依定序順序寫）
//      → 不是就記 seq_anomalies（resume 的 ops 也檢查）
//   2. 收斂（最重要）：停手後每個 VU 等到 synced（沒有 inflight / buffer），反覆 GET /v1/docs/{id}/content，
//      server.seq == client.seq 時比對全文 → converged / diverged；30s 內等不到 → sync_timeout
//      已 ack 的 op 如果在 failover 時遺失，送出者本地有、server 沒有 → 會被 diverged 抓到
//
// k6 版本：k6 ≥ v1.0 是 k6/websockets，v0.x 是 k6/experimental/websockets（API 相同）→ 用 require 依序嘗試。
import http from "k6/http";
import { check } from "k6";
import { setTimeout, clearTimeout, setInterval, clearInterval } from "k6/timers";
import { Trend, Counter, Rate } from "k6/metrics";
import { OTClient, OTError, apply, compose, transform, isNoop, cpLen } from "../app/static/ot.js";

let wsmod;
try {
  wsmod = require("k6/websockets");
} catch (e) {
  wsmod = require("k6/experimental/websockets");
}
const WebSocket = wsmod.WebSocket;

const BASE = (__ENV.BASE_URL || "http://localhost:8050").replace(/\/+$/, "");
const WS_BASE = BASE.replace(/^http/, "ws");
const SCENARIO = __ENV.SCENARIO || "hot";
const SMOKE = !!__ENV.SMOKE;
const MANY = SCENARIO === "many";
const VUS = parseInt(__ENV.VUS || (SMOKE ? "5" : MANY ? "200" : "30"));
const DOCS = MANY ? parseInt(__ENV.DOCS || (SMOKE ? "2" : "50")) : 1;
const RATE = parseFloat(__ENV.RATE || (MANY ? "2" : "5"));
const DURATION = __ENV.DURATION || (SMOKE ? "15s" : "60s");
const DOC_ID_ENV = __ENV.DOC_ID || "";
const MAX_EDITORS = 100;
const START_SLACK_MS = 3000;  // setup 結束 → 所有 VU 連上的緩衝；停手時間 = setup 結束 + slack + DURATION
const SYNC_TIMEOUT_MS = 30000;

if (!["hot", "many", "failover"].includes(SCENARIO)) throw new Error(`SCENARIO 必須是 hot | many | failover（收到 ${SCENARIO}）`);
if (Math.ceil(VUS / DOCS) > MAX_EDITORS) throw new Error(`每份文件 ${Math.ceil(VUS / DOCS)} 人 > MAX_EDITORS ${MAX_EDITORS}，請加大 DOCS`);

function parseDuration(s) {
  let ms = 0;
  const re = /(\d+(?:\.\d+)?)(ms|s|m|h)/g;
  let m;
  while ((m = re.exec(s)) !== null) ms += parseFloat(m[1]) * { ms: 1, s: 1000, m: 60000, h: 3600000 }[m[2]];
  if (!ms) throw new Error(`DURATION 格式錯誤：${s}`);
  return ms;
}
const DURATION_MS = parseDuration(DURATION);

const ackMs = new Trend("ack_ms", true);              // 送出 op（第一次）→ 收到自己的 ack（含 owner lock 排隊 + transform + Cassandra LWT 寫入）
const remoteMs = new Trend("remote_op_ms", true);      // 別人的 op：server 定序時間戳 ts → 本 VU 收到（同一台機器的時鐘，Docker VM 可能有幾 ms 偏差）
const reconnectMs = new Trend("reconnect_ms", true);   // 連線被關 → 重新拿到 init / resume
const opsSent = new Counter("ops_sent");               // 送出的 op（不含重送）
const opsAcked = new Counter("ops_acked");
const opsResent = new Counter("ops_resent");
const localEdits = new Counter("local_edits");         // 打字次數（> ops_sent 的部分被 compose 進 buffer）
const remoteOps = new Counter("remote_ops");
const transformedRate = new Rate("transformed");       // ack.transformed > 0 的比例（base_seq 落後 → server 要 transform）
const seqAnomalies = new Counter("seq_anomalies");
const converged = new Counter("converged");
const diverged = new Counter("diverged");
const syncTimeout = new Counter("sync_timeout");
const wsCloses = new Counter("ws_closes");             // tag reason=…（k6 v0.54 的 close event 不帶 code → 用關線前最後收到的 moved / error frame 推斷，見 closeReason）
const serverErrors = new Counter("server_errors");     // tag code=…（BAD_OP / BASE_TOO_OLD / TOO_MANY_EDITORS …）
const connectFailures = new Counter("connect_failures");
const resets = new Counter("resets");
const lostLocalEdits = new Counter("lost_local_edits"); // reset 時丟掉的、還沒 ack 的本地編輯（不是已 ack 的 → 不算資料遺失）

const thresholds =
  SCENARIO === "failover"
    ? {
        // owner 換手（hard kill 要等 lease TTL 5s）期間 ack 會卡住 → 只看 p95；正確性不放寬
        ack_ms: ["p(95)<3000"],
        diverged: ["count==0"],
        sync_timeout: ["count==0"],
        seq_anomalies: ["count==0"],
        converged: [`count==${VUS}`],
      }
    : {
        ack_ms: ["p(95)<500"],
        diverged: ["count==0"],
        sync_timeout: ["count==0"],
        seq_anomalies: ["count==0"],
        converged: [`count==${VUS}`],
        connect_failures: ["count==0"],
      };

// 只為了讓 summary 印出各 close code / error code 的分項（count>=0 永遠通過）
for (const r of ["moved:shutdown", "moved:ring_changed", "moved:seq_conflict", "error:BASE_TOO_OLD", "error:NOT_OWNER", "no_frame"])
  thresholds[`ws_closes{reason:${r}}`] = ["count>=0"];
for (const c of ["BASE_TOO_OLD", "BAD_OP", "TOO_MANY_EDITORS", "NOT_OWNER"]) thresholds[`server_errors{code:${c}}`] = ["count>=0"];

export const options = {
  scenarios: {
    [SCENARIO]: {
      executor: "per-vu-iterations", // 每個 VU 只跑 1 次 iteration = 一個編輯者（可能因 failover 重連多條連線）
      vus: VUS,
      iterations: 1,
      maxDuration: `${Math.ceil((START_SLACK_MS + DURATION_MS + SYNC_TIMEOUT_MS) / 1000) + 30}s`,
      gracefulStop: "10s",
      tags: { scenario: SCENARIO },
    },
  },
  thresholds,
  setupTimeout: "120s",
  summaryTrendStats: ["avg", "min", "med", "p(90)", "p(95)", "p(99)", "max"],
};

function createDoc(title, user) {
  const r = http.post(`${BASE}/v1/docs`, JSON.stringify({ title, user_id: user }), {
    headers: { "Content-Type": "application/json" },
    tags: { name: "create_doc" },
  });
  if (r.status !== 200) throw new Error(`POST /v1/docs → ${r.status} ${r.body}`);
  return r.json();
}

export function setup() {
  const run = Math.random().toString(36).slice(2, 8);
  let docs;
  if (!MANY && DOC_ID_ENV) {
    const r = http.get(`${BASE}/v1/docs/${DOC_ID_ENV}`);
    if (r.status !== 200) throw new Error(`DOC_ID ${DOC_ID_ENV} → ${r.status}`);
    docs = [{ doc_id: DOC_ID_ENV, owner: r.json().owner }];
  } else {
    docs = [];
    for (let j = 0; j < DOCS; j++) {
      const d = createDoc(`lt-${run}-doc${j}`, `lt-${run}-owner`);
      docs.push({ doc_id: d.doc_id, owner: d.owner });
    }
  }
  const byOwner = {};
  for (const d of docs) byOwner[d.owner] = (byOwner[d.owner] || 0) + 1;
  console.log(
    `setup: run=${run} scenario=${SCENARIO} vus=${VUS} docs=${docs.length} (~${Math.ceil(VUS / docs.length)} 人/份) ` +
      `rate=${RATE}/s/VU duration=${DURATION} owners=${JSON.stringify(byOwner)}` + (docs.length === 1 ? ` doc=${docs[0].doc_id}` : "")
  );
  return { run, docs, stopAt: Date.now() + START_SLACK_MS + DURATION_MS };
}

// 隨機編輯（同 smoke_ws.py 的 rand_edit；偏向插入讓文件慢慢長大，含中文 / emoji 驗 code point 長度）
// 不放 emoji（surrogate pair）：讓 fastApply 走原生字串切片（見下方）；emoji / code point 長度的正確性由 scripts/smoke_ws.py 驗
const CHUNKS = ["a", "b", "c", " ", "中", "文", "，", "xy", "lorem "];
function randEdit(text) {
  const n = SURROGATE.test(text) ? cpLen(text) : text.length;
  if (n && Math.random() < 0.3) {
    const i = Math.floor(Math.random() * n);
    const k = Math.min(n - i, 1 + Math.floor(Math.random() * 3));
    return [i, -k, n - i - k].filter((x) => x !== 0);
  }
  const i = Math.floor(Math.random() * (n + 1));
  const s = CHUNKS[Math.floor(Math.random() * CHUNKS.length)];
  return [i, s, n - i].filter((x) => x !== 0);
}

// ---- k6 端的 apply 加速
// ot.js 的 apply 每次都 Array.from(整份文件) 再 join：在 goja 裡 3,000 字的文件一次 ~1.6ms，
// 50 人同一份文件時每個 VU 每秒要套 ~50 個別人的 op → k6 自己先吃滿 CPU（實測 590%），量到的是壓測機不是 server。
// 文件裡沒有 surrogate pair（全是 BMP）時 code point index == UTF-16 index → 直接用原生 slice（~100 倍快）；
// 有 surrogate 就退回 ot.js 的 apply。transform / compose 仍用 ot.js（單一來源）。
const SURROGATE = /[\uD800-\uDFFF]/;
function fastApply(text, op) {
  if (SURROGATE.test(text) || op.some((c) => typeof c === "string" && SURROGATE.test(c))) return apply(text, op);
  let out = "", i = 0;
  for (const c of op) {
    if (typeof c === "string") out += c;
    else if (c > 0) { out += text.slice(i, i + c); i += c; }
    else i -= c;
    if (i > text.length) break;
  }
  if (i !== text.length) throw new OTError(`base length ${i} != text length ${text.length}`);
  return out;
}
// 與 OTClient.applyLocal / onRemote 相同，只把 apply 換成 fastApply
class LoadClient extends OTClient {
  applyLocal(op) {
    if (isNoop(op)) return;
    this.text = fastApply(this.text, op);
    if (this.inflight === null) this._flush(op);
    else this.buffer = this.buffer === null ? op : compose(this.buffer, op);
  }
  onRemote(seq, op) {
    let s = op;
    if (this.inflight !== null) { const [s1, f1] = transform(s, this.inflight); s = s1; this.inflight = f1; }
    if (this.buffer !== null) { const [s2, b2] = transform(s, this.buffer); s = s2; this.buffer = b2; }
    this.text = fastApply(this.text, s); this.seq = seq;
    return s;
  }
}

export default function (data) {
  const idx = __VU - 1;
  const doc = data.docs[idx % data.docs.length];
  const docId = doc.doc_id;
  const user = `lt-${data.run}-u${idx}`;
  const clientId = `k6-${data.run}-${idx}`;
  const wsUrl = `${WS_BASE}/ws?doc_id=${docId}&user_id=${user}&name=${user}&client_id=${clientId}`;

  let sock = null;
  let ready = false;        // 拿到 init / resume 之後才能打字送 op
  let everReady = false;
  let stopped = false;      // 停手（不再打字）
  let finished = false;     // 驗證完、要關線了
  let closedAt = 0;         // 連線被關的時間（算 reconnect_ms）
  let closeReason = "";     // 這條連線最後收到的 moved / error（4302 / 4303 / 4410 前 server 會先送）；都沒有 = 1012 owner 掛掉 / 1013 暫無 owner
  let editTimer = null;
  const sentAt = {};        // client_seq → 第一次送出時間

  const rawSend = (f) => {
    if (sock && sock.readyState === 1) sock.send(JSON.stringify(f));
  };
  // OTClient._flush / resend 都經過這裡：第一次送出才記時間與計數
  const client = new LoadClient(-1, "", (f) => {
    if (!(f.client_seq in sentAt)) {
      sentAt[f.client_seq] = Date.now();
      opsSent.add(1);
    } else opsResent.add(1);
    rawSend(f);
  });

  function onAck(seq, clientSeq) {
    if (seq !== client.seq + 1) {
      seqAnomalies.add(1, { kind: "ack" });
      console.warn(`${user} ack seq ${seq} != ${client.seq}+1`);
    }
    if (clientSeq in sentAt) {
      ackMs.add(Date.now() - sentAt[clientSeq]);
      delete sentAt[clientSeq];
    }
    opsAcked.add(1);
    client.onAck(seq);
  }

  function onServerOp(o, live) {
    if (o.client_id === clientId) {
      // 自己的 op 出現在 resume 裡 = 斷線前其實已被定序 → 當成 ack
      if (client.inflight !== null && o.client_seq === client.inflightSeq) onAck(o.seq, o.client_seq);
      return;
    }
    if (o.seq !== client.seq + 1) {
      seqAnomalies.add(1, { kind: live ? "op" : "resume" });
      console.warn(`${user} op seq ${o.seq} != ${client.seq}+1`);
    }
    client.onRemote(o.seq, o.op);
    remoteOps.add(1);
    if (live && o.ts) remoteMs.add(Date.now() - o.ts);
  }

  function typeOnce() {
    if (stopped || !ready) return; // 斷線期間不打字（瀏覽器會繼續打進 buffer；這裡簡化，讓 reconnect 的量測乾淨）
    client.applyLocal(randEdit(client.text));
    localEdits.add(1);
  }

  function connect() {
    ready = false;
    closeReason = "";
    const s = new WebSocket(wsUrl);
    sock = s;
    s.onopen = () => s.send(JSON.stringify({ type: "join", last_seq: client.seq }));
    s.onerror = () => {};
    s.onmessage = (ev) => {
      if (s !== sock) return;
      const f = JSON.parse(ev.data);
      switch (f.type) {
        case "init": {
          if (f.reset || client.inflight !== null || client.buffer !== null) {
            if (everReady) resets.add(1);
            if (client.inflight !== null) lostLocalEdits.add(1);
            if (client.buffer !== null) lostLocalEdits.add(1);
          }
          for (const k of Object.keys(sentAt)) delete sentAt[k];
          client.text = f.text;
          client.seq = f.seq;
          client.inflight = client.buffer = null;
          client.inflightSeq = null;
          markReady();
          break;
        }
        case "resume":
          for (const o of f.ops) onServerOp(o, false);
          markReady();
          client.resend(); // 同一個 client_seq；server 若已套用會回 dup ack（client_seq 不符 inflight → 忽略）
          break;
        case "ack":
          if (client.inflight !== null && f.client_seq === client.inflightSeq) {
            transformedRate.add(f.transformed > 0);
            onAck(f.seq, f.client_seq);
          }
          break;
        case "op":
          onServerOp(f, true);
          break;
        case "moved":
          closeReason = `moved:${f.reason}`;
          break;
        case "error":
          closeReason = `error:${f.code}`;
          serverErrors.add(1, { code: String(f.code) });
          if (f.code !== "NOT_OWNER") console.warn(`${user} server error ${f.code} ${f.detail || ""}`);
          break;
        default:
          break; // presence / cursor / pong
      }
    };
    s.onclose = (e) => {
      if (s !== sock) return;
      ready = false;
      const code = e && e.code !== undefined ? e.code : 0; // k6 ≥ 新版才有 code
      if (finished) return;
      const reason = closeReason || (code ? `code:${code}` : "no_frame");
      wsCloses.add(1, { reason });
      if (!everReady && closeReason === "error:TOO_MANY_EDITORS") {
        connectFailures.add(1, { reason: "too_many_editors" });
        return;
      }
      if (!closedAt) closedAt = Date.now();
      // 1012 owner 掛掉 / 1013 暫無 owner / 4302 moved / 4410 base 太舊 / 其他 → 退避重連（帶 last_seq）
      setTimeout(connect, closeReason.startsWith("moved") ? 50 : 300 + Math.random() * 200);
    };
  }

  function markReady() {
    ready = true;
    if (closedAt) {
      reconnectMs.add(Date.now() - closedAt);
      closedAt = 0;
    }
    if (!everReady) {
      everReady = true;
      // 錯開第一次打字
      setTimeout(() => {
        if (!editTimer) editTimer = setInterval(typeOnce, 1000 / RATE);
      }, Math.random() * (1000 / RATE));
    }
  }

  // 收尾：等 synced → GET /content，server.seq == client.seq 時比對全文
  function verify(deadline) {
    if (Date.now() > deadline) {
      syncTimeout.add(1);
      console.warn(`${user} sync timeout: ready=${ready} state=${client.state} seq=${client.seq}`);
      return done();
    }
    if (ready && client.inflight === null && client.buffer === null) {
      const r = http.get(`${BASE}/v1/docs/${docId}/content`, { tags: { name: "content" } });
      if (r.status === 200) {
        const c = r.json();
        if (c.seq === client.seq) {
          if (c.text === client.text) converged.add(1);
          else {
            diverged.add(1);
            console.error(`${user} DIVERGED doc=${docId} seq=${c.seq} server=${cpLen(c.text)} 字 client=${cpLen(client.text)} 字`);
          }
          return done();
        }
        if (c.seq < client.seq) console.warn(`${user} server seq ${c.seq} < client seq ${client.seq}（server 回退？）`);
      }
    }
    setTimeout(() => verify(deadline), 200);
  }

  function done() {
    finished = true;
    if (sock && sock.readyState <= 1) sock.close();
  }

  connect();
  // 連不上（例如 owner 一直沒起來）也要能結束
  const connectGuard = setTimeout(() => {
    if (!everReady) {
      connectFailures.add(1, { reason: "no_init" });
      finished = true;
      if (sock) sock.close();
    }
  }, Math.max(10000, data.stopAt - Date.now()));

  setTimeout(() => {
    stopped = true;
    if (editTimer) clearInterval(editTimer);
    if (!everReady) return;
    clearTimeout(connectGuard);
    // 給其他 VU 的最後幾個 op 一點時間廣播過來
    setTimeout(() => verify(Date.now() + SYNC_TIMEOUT_MS), 1000);
  }, Math.max(0, data.stopAt - Date.now()));
}
