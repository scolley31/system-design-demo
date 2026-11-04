// Operational Transformation（純文字）— 與 app/ot.py 同一套演算法、同一種編碼。瀏覽器與 k6 共用（ES module）。
//
// 編碼：正整數 n = retain、字串 s = insert、負整數 -n = delete；一個 op 必須走完整份文件。
// 長度單位 = Unicode code point（Array.from），與 Python len() 一致（textarea 的 selectionStart 是 UTF-16，要先換算）。
// transform(a, b)：a 優先（同位置插入 → a 在前）。server 以「已定序的 op」當 a → 先定序的贏。

export class OTError extends Error {}

export const cps = (s) => Array.from(s);           // string → code point 陣列
export const cpLen = (s) => Array.from(s).length;

function retain(ops, n) {
  if (n === 0) return;
  const last = ops[ops.length - 1];
  if (typeof last === "number" && last > 0) ops[ops.length - 1] = last + n;
  else ops.push(n);
}
function insert(ops, s) {
  if (s === "") return;
  const last = ops[ops.length - 1];
  if (typeof last === "string") ops[ops.length - 1] = last + s;
  else if (typeof last === "number" && last < 0) {
    // 正規化：insert 一律在相鄰 delete 之前
    if (typeof ops[ops.length - 2] === "string") ops[ops.length - 2] += s;
    else ops.splice(ops.length - 1, 0, s);
  } else ops.push(s);
}
function del(ops, n) {
  if (n === 0) return;
  const last = ops[ops.length - 1];
  if (typeof last === "number" && last < 0) ops[ops.length - 1] = last - n;
  else ops.push(-n);
}

export function baseLen(op) { let n = 0; for (const c of op) if (typeof c === "number") n += Math.abs(c); return n; }
export function targetLen(op) {
  let n = 0;
  for (const c of op) { if (typeof c === "string") n += cpLen(c); else if (c > 0) n += c; }
  return n;
}
export function isNoop(op) { return op.every((c) => typeof c === "number" && c > 0); }

export function apply(text, op) {
  const t = cps(text);
  if (baseLen(op) !== t.length) throw new OTError(`base length ${baseLen(op)} != text length ${t.length}`);
  const out = []; let i = 0;
  for (const c of op) {
    if (typeof c === "string") out.push(c);
    else if (c > 0) { out.push(t.slice(i, i + c).join("")); i += c; }
    else i -= c;
  }
  return out.join("");
}

export function transform(a, b) {
  if (baseLen(a) !== baseLen(b)) throw new OTError(`transform: base length mismatch ${baseLen(a)} vs ${baseLen(b)}`);
  const a1 = [], b1 = [];
  let i1 = 0, i2 = 0, o1 = a[0], o2 = b[0];
  const n1 = () => a[++i1], n2 = () => b[++i2];
  while (o1 !== undefined || o2 !== undefined) {
    if (typeof o1 === "string") { insert(a1, o1); retain(b1, cpLen(o1)); o1 = n1(); continue; }
    if (typeof o2 === "string") { retain(a1, cpLen(o2)); insert(b1, o2); o2 = n2(); continue; }
    if (o1 === undefined || o2 === undefined) throw new OTError("transform: operations have different lengths");
    if (o1 > 0 && o2 > 0) {
      const m = Math.min(o1, o2); retain(a1, m); retain(b1, m);
      o1 = o1 > m ? o1 - m : n1(); o2 = o2 > m ? o2 - m : n2();
    } else if (o1 < 0 && o2 < 0) {
      const m = Math.min(-o1, -o2);
      o1 = -o1 > m ? o1 + m : n1(); o2 = -o2 > m ? o2 + m : n2();
    } else if (o1 < 0 && o2 > 0) {
      const m = Math.min(-o1, o2); del(a1, m);
      o1 = -o1 > m ? o1 + m : n1(); o2 = o2 > m ? o2 - m : n2();
    } else {
      const m = Math.min(o1, -o2); del(b1, m);
      o1 = o1 > m ? o1 - m : n1(); o2 = -o2 > m ? o2 + m : n2();
    }
  }
  return [a1, b1];
}

export function compose(a, b) {
  if (targetLen(a) !== baseLen(b)) throw new OTError(`compose: target ${targetLen(a)} != base ${baseLen(b)}`);
  const out = [];
  let i1 = 0, i2 = 0, o1 = a[0], o2 = b[0];
  const n1 = () => a[++i1], n2 = () => b[++i2];
  while (o1 !== undefined || o2 !== undefined) {
    if (typeof o1 === "number" && o1 < 0) { del(out, -o1); o1 = n1(); continue; }
    if (typeof o2 === "string") { insert(out, o2); o2 = n2(); continue; }
    if (o1 === undefined || o2 === undefined) throw new OTError("compose: operations have different lengths");
    if (typeof o1 === "number" && o1 > 0 && o2 > 0) {
      const m = Math.min(o1, o2); retain(out, m);
      o1 = o1 > m ? o1 - m : n1(); o2 = o2 > m ? o2 - m : n2();
    } else if (typeof o1 === "string" && o2 < 0) {
      const s = cps(o1), m = Math.min(s.length, -o2);
      o1 = s.length > m ? s.slice(m).join("") : n1(); o2 = -o2 > m ? o2 + m : n2();
    } else if (typeof o1 === "string" && o2 > 0) {
      const s = cps(o1), m = Math.min(s.length, o2); insert(out, s.slice(0, m).join(""));
      o1 = s.length > m ? s.slice(m).join("") : n1(); o2 = o2 > m ? o2 - m : n2();
    } else {
      const m = Math.min(o1, -o2); del(out, m);
      o1 = o1 > m ? o1 - m : n1(); o2 = -o2 > m ? o2 + m : n2();
    }
  }
  return out;
}

// 別人的 op 套用後，位置 pos 移到哪（剛好插在 pos 上 → 不動）
export function transformIndex(pos, op, own = false) {
  let i = 0, nw = pos;
  for (const c of op) {
    if (i > pos) break;
    if (typeof c === "string") { if (i < pos || (own && i === pos)) nw += cpLen(c); }
    else if (c > 0) i += c;
    else { const n = -c; if (i < pos) nw -= Math.min(n, pos - i); i += n; }
  }
  return Math.max(0, nw);
}

export function fromDiff(oldText, newText) {
  const o = cps(oldText), n = cps(newText);
  let p = 0; const m = Math.min(o.length, n.length);
  while (p < m && o[p] === n[p]) p++;
  let s = 0;
  while (s < m - p && o[o.length - 1 - s] === n[n.length - 1 - s]) s++;
  const op = [];
  retain(op, p); insert(op, n.slice(p, n.length - s).join("")); del(op, o.length - p - s); retain(op, s);
  return op;
}

// textarea（UTF-16 index）↔ code point index
export const u16ToCp = (text, i) => cpLen(text.slice(0, i));
export function cpToU16(text, i) { const t = cps(text); return t.slice(0, i).join("").length; }

// ------------------------------------------------------------ client 狀態機（ot.js 的 Synchronized / AwaitingConfirm / AwaitingWithBuffer）
// inflight：已送出、等 ack 的 op（最多一個）；buffer：之後的本地編輯，compose 成一個（= PDF 說的「小批次合併」）。
export class OTClient {
  constructor(seq, text, send) {
    this.seq = seq; this.text = text; this.send = send;
    this.inflight = null; this.buffer = null; this.clientSeq = 0; this.inflightSeq = null;
  }
  applyLocal(op) {                       // 使用者打字
    if (isNoop(op)) return;
    this.text = apply(this.text, op);
    if (this.inflight === null) this._flush(op);
    else this.buffer = this.buffer === null ? op : compose(this.buffer, op);
  }
  _flush(op) {
    this.inflight = op; this.inflightSeq = ++this.clientSeq;
    this.send({ type: "op", client_seq: this.inflightSeq, base_seq: this.seq, op });
  }
  onAck(seq) {                           // server 已定序並持久化我的 inflight
    this.seq = seq; this.inflight = null; this.inflightSeq = null;
    if (this.buffer !== null) { const b = this.buffer; this.buffer = null; this._flush(b); }
  }
  // 別人的 op（server 已定序 → 它比我的 inflight / buffer「先」，所以它當 a、優先）。回傳實際套到本地文字上的 op。
  onRemote(seq, op) {
    let s = op;
    if (this.inflight !== null) { const [s1, f1] = transform(s, this.inflight); s = s1; this.inflight = f1; }
    if (this.buffer !== null) { const [s2, b2] = transform(s, this.buffer); s = s2; this.buffer = b2; }
    this.text = apply(this.text, s); this.seq = seq;
    return s;
  }
  // 重連後重送 inflight（同一個 client_seq → server 去重）
  resend() { if (this.inflight !== null) this.send({ type: "op", client_seq: this.inflightSeq, base_seq: this.seq, op: this.inflight }); }
  get state() { return this.inflight === null ? "synced" : this.buffer === null ? "awaiting-ack" : "awaiting+buffer"; }
}
