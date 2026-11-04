// 由 tests/test_ot.py 呼叫：stdin 讀 Python 算好的案例，用 ot.js 重算，逐一比對。
// 另外跑 JS 版 server + OTClient 的隨機併發收斂測試（確保瀏覽器端的狀態機正確）。
import { apply, compose, transform, transformIndex, OTClient, baseLen } from "../app/static/ot.js";

const eq = (x, y) => JSON.stringify(x) === JSON.stringify(y);
let input = "";
for await (const chunk of process.stdin) input += chunk;
const cases = JSON.parse(input);
for (const [i, k] of cases.entries()) {
  const t = transform(k.a, k.b), comp = compose(k.a, k.c), ti = [transformIndex(k.pos, k.a), transformIndex(k.pos, k.a, true)], ap = apply(k.s, k.a);
  if (!eq(t, k.t) || !eq(comp, k.comp) || !eq(ti, k.ti) || ap !== k.applied) {
    console.error("mismatch at case", i, JSON.stringify({ k, js: { t, comp, ti, ap } }));
    process.exit(1);
  }
}

// ---- JS 收斂模擬（OTClient 就是瀏覽器在用的那個類別）
let seed = 7;
const rnd = () => ((seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648);
const ALPHA = "abc 中🙂";
function randOp(n) {
  const op = []; let i = 0;
  const push = (c) => { op.push(c); };
  while (i < n) {
    const r = rnd(), k = Math.max(1, Math.min(3, n - i, 1 + Math.floor(rnd() * 3)));
    if (r < 0.5) { push(k); i += k; } else if (r < 0.75) { push(-k); i += k; } else push(ALPHA[Math.floor(rnd() * 4)]);
  }
  if (rnd() < 0.3) push("x");
  return compose(op, identity(op)); // 正規化（合併相鄰同類）
}
function identity(op) { // 與 op 等長的 retain（compose(op, retain(target)) = 正規化後的 op）
  let n = 0; for (const c of op) { if (typeof c === "string") n += Array.from(c).length; else if (c > 0) n += c; }
  return n ? [n] : [];
}
for (let run = 0; run < 200; run++) {
  const server = { text: "hello", history: [], applied: {} };
  const net = [], inbox = {};
  const clients = [0, 1, 2].map((i) => {
    const id = "c" + i; inbox[id] = [];
    return { id, cl: new OTClient(0, "hello", (f) => net.push({ id, ...f })) };
  });
  const recv = (m) => {
    if ((server.applied[m.id] || 0) >= m.client_seq) return;
    let op = m.op;
    for (const h of server.history.slice(m.base_seq)) op = transform(h, op)[1];
    server.text = apply(server.text, op); server.history.push(op); server.applied[m.id] = m.client_seq;
    const seq = server.history.length;
    for (const c of clients) inbox[c.id].push(c.id === m.id ? { ack: seq } : { seq, op });
  };
  for (let step = 0; step < 300; step++) {
    const r = rnd(), c = clients[Math.floor(rnd() * clients.length)];
    if (r < 0.45) c.cl.applyLocal(randOp(Array.from(c.cl.text).length));
    else if (r < 0.75 && net.length) recv(net.splice(Math.floor(rnd() * net.length), 1)[0]);
    else if (inbox[c.id].length) { const m = inbox[c.id].shift(); m.ack ? c.cl.onAck(m.ack) : c.cl.onRemote(m.seq, m.op); }
  }
  while (net.length || clients.some((c) => inbox[c.id].length)) {
    while (net.length) recv(net.shift());
    for (const c of clients) while (inbox[c.id].length) { const m = inbox[c.id].shift(); m.ack ? c.cl.onAck(m.ack) : c.cl.onRemote(m.seq, m.op); }
  }
  for (const c of clients) if (c.cl.text !== server.text) { console.error("JS diverged run", run, c.id, JSON.stringify(c.cl.text), JSON.stringify(server.text)); process.exit(1); }
}
console.log(`OK ${cases.length}`);
