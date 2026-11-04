"""Document Service（edit cluster）：一份文件同一時間只有一個 owner，所有 edit 都到這台（PDF：OT 需要 central server）。

每份已載入的文件（DocState）：
  text / seq            目前內容與 server_seq（全序）
  history               最近 HISTORY_KEEP 個已定序的 op：client 的 base_seq 落後時，要對 (base_seq, head] 做 transform
  applied               client_id → (最後的 client_seq, 對應的 server_seq)：重送去重（重連後同一個 op 再送一次）
  sessions / cursors    在線的協作者與游標（只在記憶體，PDF：過去的位置不需要保存）

收到一個 edit（PDF 流程 4）：
  1. 去重：(client_id, client_seq) 已套用 → 直接回 ack
  2. transform：對 base_seq 之後每個已定序的 op 做 OT（已定序者優先）
  3. 指派 server_seq = head + 1，**先寫進 operation store（Cassandra LWT）** 才 ack / 廣播
  4. ack 給作者、op 廣播給其他協作者、發到 Kafka 給 viewer cluster
  5. 每 SNAPSHOT_EVERY 個 op 寫一次 snapshot（PDF 深入探討 2）

ownership（PDF 深入探討 1）：owner = ring.owner(doc_id)。ring 變了 → 不再屬於我的文件做 handoff：
  寫 snapshot → 通知 client「moved」並關閉（4302）→ client 回 gateway 重連到新 owner → 新 owner 從 DB 載入。
  兩台短暫都以為自己是 owner 時，Cassandra LWT 讓同一個 seq 只寫得進一次 → 輸的那台丟掉狀態、把 client 趕走。
"""
import asyncio
import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass, field

from . import ot
from .config import CURSOR_THROTTLE_MS, HISTORY_KEEP, MAX_DOC_CHARS, MAX_EDITORS, SNAPSHOT_EVERY
from .errors import logger
from .store import Duplicate, SeqConflict, run_db, store

COLORS = ["#4f8cff", "#3fb950", "#d29922", "#bc8cff", "#ff7b72", "#39c5cf", "#f778ba", "#a5d6ff"]


def color_of(user_id: str) -> str:
    return COLORS[int(hashlib.md5(user_id.encode()).hexdigest(), 16) % len(COLORS)]


class Session:
    def __init__(self, ws, client_id, user_id, name, mode):
        self.ws, self.client_id, self.user_id, self.name, self.mode = ws, client_id, user_id, name, mode
        self.color = color_of(user_id)
        self.q: asyncio.Queue = asyncio.Queue(2000)
        self.alive = True
        self.last_cursor = 0.0
        self._writer = asyncio.create_task(self._drain())

    def send(self, frame: dict):
        if not self.alive:
            return
        try:
            self.q.put_nowait(frame)
        except asyncio.QueueFull:  # 慢 client：踢掉，重連時用 last_seq 補
            self.alive = False
            asyncio.create_task(self.close(1013))

    async def _drain(self):
        try:
            while True:
                f = await self.q.get()
                if f.get("type") == "__close__":
                    await self.ws.close(code=f["code"])
                    return
                await self.ws.send_text(json.dumps(f, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            self.alive = False

    async def close(self, code: int):
        """先把佇列裡的 frame 送完再關（moved 通知要先送到）。"""
        try:
            self.q.put_nowait({"type": "__close__", "code": code})
        except asyncio.QueueFull:
            self._writer.cancel()
            try:
                await self.ws.close(code=code)
            except Exception:  # noqa: BLE001
                pass

    def info(self) -> dict:
        return {"client_id": self.client_id, "user_id": self.user_id, "name": self.name, "color": self.color,
                "mode": self.mode}


@dataclass
class DocState:
    doc_id: str
    title: str = ""
    text: str = ""
    seq: int = 0
    snapshot_seq: int = 0
    history: list = field(default_factory=list)          # [{seq, op, client_id, client_seq, user_id}]（遞增）
    applied: dict = field(default_factory=dict)          # client_id → [client_seq, server_seq]
    sessions: dict = field(default_factory=dict)         # client_id → Session
    cursors: dict = field(default_factory=dict)          # client_id → {"pos", "seq"}
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ops_since_snapshot: int = 0
    replayed_on_load: int = 0
    moved: bool = False
    idle_task: asyncio.Task | None = None

    def history_start(self) -> int:
        """能處理的最舊 base_seq（history 之前的 op 已不在記憶體）。"""
        return self.history[0]["seq"] - 1 if self.history else self.seq


class DocServer:
    def __init__(self, node_id: str, cluster, bus, member=None):
        self.node_id, self.cluster, self.bus, self.member = node_id, cluster, bus, member
        self.docs: dict[str, DocState] = {}
        self._loading: dict[str, asyncio.Lock] = {}
        self.stats = Counter()
        self.fenced = False
        cluster.on_change(lambda: asyncio.get_event_loop().create_task(self._check_ownership()))

    # ------------------------------------------------------------ ownership / handoff
    def is_owner(self, doc_id: str) -> bool:
        return not self.fenced and self.cluster.owner(doc_id) == self.node_id

    async def _check_ownership(self):
        for doc_id in list(self.docs):
            if not self.is_owner(doc_id):
                await self.handoff(doc_id, reason="ring_changed")

    async def handoff(self, doc_id: str, reason: str, snapshot: bool = True):
        ds = self.docs.get(doc_id)
        if not ds:
            return
        async with ds.lock:
            if ds.moved:
                return
            ds.moved = True
            if snapshot and ds.ops_since_snapshot:
                await self._snapshot(ds)
            new_owner = self.cluster.owner(doc_id)
            for s in list(ds.sessions.values()):
                s.send({"type": "moved", "doc_id": doc_id, "reason": reason, "new_owner": new_owner, "seq": ds.seq})
                await s.close(4302)
            self.docs.pop(doc_id, None)
        self.stats["handoff_" + reason] += 1
        logger.info("doc_handoff doc=%s reason=%s seq=%s → %s", doc_id, reason, ds.seq, new_owner)

    async def shutdown(self):
        """graceful：先 revoke lease（gateway 立刻改導新 owner）→ 每份文件 snapshot + 把 client 送走。可重複呼叫。"""
        if self.fenced:
            return
        self.fenced = True
        if self.member:
            await self.member.revoke()
        await asyncio.sleep(0.3)  # 讓 gateway 的 watch 先看到 ring 變化
        for doc_id in list(self.docs):
            await self.handoff(doc_id, reason="shutdown")

    # ------------------------------------------------------------ load / snapshot
    async def get_doc(self, doc_id: str) -> DocState | None:
        ds = self.docs.get(doc_id)
        if ds and not ds.moved:
            return ds
        lk = self._loading.setdefault(doc_id, asyncio.Lock())
        async with lk:
            ds = self.docs.get(doc_id)
            if ds and not ds.moved:
                return ds
            ds = await self._load(doc_id)
            if ds:
                self.docs[doc_id] = ds
            return ds

    async def _load(self, doc_id: str) -> DocState | None:
        """PDF：從 operation store 載入 snapshot@S + ops(S+1…head)，不重播完整歷史。"""
        t0 = time.monotonic()
        meta = await run_db(store.get_doc, doc_id)
        if not meta:
            return None
        snap = await run_db(store.latest_snapshot, doc_id)
        s_seq = snap["seq"] if snap else 0
        text = snap["text"] if snap else ""
        applied = {k: list(v) for k, v in (snap["client_seqs"] if snap else {}).items()}
        # history 往前多拿一段（GC 保留的 RETAIN_OPS），讓 base 較舊的 client 仍能 transform
        ops = await run_db(store.ops_after, doc_id, max(0, s_seq - HISTORY_KEEP))
        ds = DocState(doc_id=doc_id, title=meta.get("title") or "", text=text, seq=s_seq, snapshot_seq=s_seq)
        for o in ops:
            if o["seq"] > s_seq:
                if o["seq"] != ds.seq + 1:
                    logger.error("doc %s: op gap %s → %s（store 不一致）", doc_id, ds.seq, o["seq"])
                    break
                ds.text = ot.apply(ds.text, o["op"])
                ds.seq = o["seq"]
                ds.replayed_on_load += 1
                applied[o["client_id"]] = [o["client_seq"], o["seq"]]
            ds.history.append(o)
        ds.history = ds.history[-HISTORY_KEEP:]
        ds.applied = applied
        ds.ops_since_snapshot = ds.replayed_on_load
        self.stats["loads"] += 1
        logger.info("doc_load doc=%s snapshot@%s + replay %d ops → seq %s (%.0fms)",
                    doc_id, s_seq, ds.replayed_on_load, ds.seq, (time.monotonic() - t0) * 1000)
        return ds

    async def _snapshot(self, ds: DocState):
        await run_db(store.save_snapshot, ds.doc_id, ds.seq, ds.text, ds.applied)
        ds.snapshot_seq, ds.ops_since_snapshot = ds.seq, 0
        self.stats["snapshots"] += 1

    # ------------------------------------------------------------ session
    async def serve(self, ws, doc_id: str, user_id: str, name: str, client_id: str, mode: str = "edit"):
        if not self.is_owner(doc_id):
            await ws.send_text(json.dumps({"type": "error", "code": "NOT_OWNER", "owner": self.cluster.owner(doc_id)}))
            await ws.close(code=4303)
            return
        try:
            ds = await self.get_doc(doc_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("load %s failed: %s", doc_id, e)
            await ws.close(code=1013)
            return
        if ds is None:
            await ws.send_text(json.dumps({"type": "error", "code": "DOC_NOT_FOUND"}))
            await ws.close(code=4404)
            return
        editors = sum(1 for s in ds.sessions.values() if s.mode == "edit")
        if mode == "edit" and editors >= MAX_EDITORS and client_id not in ds.sessions:
            await ws.send_text(json.dumps({"type": "error", "code": "TOO_MANY_EDITORS", "max": MAX_EDITORS}))
            await ws.close(code=4429)
            return
        old = ds.sessions.get(client_id)
        if old:  # 同一個分頁重連：舊連線作廢
            await old.close(4409)
        sess = Session(ws, client_id, user_id, name, mode)
        try:
            first = json.loads(await ws.receive_text())
            last_seq = int(first.get("last_seq", -1)) if first.get("type") == "join" else -1
            async with ds.lock:
                if ds.moved:
                    await ws.close(code=4302)
                    return
                if ds.idle_task:
                    ds.idle_task.cancel()
                    ds.idle_task = None
                ds.sessions[client_id] = sess
                users = [s.info() for s in ds.sessions.values()]
                cursors = [{"client_id": c, **v} for c, v in ds.cursors.items() if c in ds.sessions]
                if 0 <= last_seq <= ds.seq and last_seq >= ds.history_start():
                    # 重連：只補 last_seq 之後的 op（其中可能有自己的 op → client 當成 ack）
                    sess.send({"type": "resume", "doc_id": doc_id, "seq": ds.seq, "owner": self.node_id,
                               "ops": [h for h in ds.history if h["seq"] > last_seq], "users": users, "cursors": cursors,
                               "you": sess.info()})
                    self.stats["resumes"] += 1
                else:
                    sess.send({"type": "init", "doc_id": doc_id, "title": ds.title, "seq": ds.seq, "text": ds.text,
                               "snapshot_seq": ds.snapshot_seq, "replayed_on_load": ds.replayed_on_load,
                               "owner": self.node_id, "users": users, "cursors": cursors, "you": sess.info(),
                               "reset": last_seq >= 0})
                self._broadcast(ds, {"type": "presence", "event": "join", **sess.info()}, exclude=client_id)
            while True:
                f = json.loads(await ws.receive_text())
                t = f.get("type")
                if t == "op":
                    if mode != "edit":
                        sess.send({"type": "error", "code": "READ_ONLY"})
                        continue
                    await self._handle_op(ds, sess, f)
                elif t == "cursor":
                    self._handle_cursor(ds, sess, f)
                elif t == "ping":
                    sess.send({"type": "pong", "t": f.get("t")})
                if ds.moved:
                    break
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ not in ("WebSocketDisconnect", "ConnectionClosedOK", "ConnectionClosedError"):
                logger.info("session %s/%s ended: %s", doc_id, client_id, e)
        finally:
            sess.alive = False
            asyncio.get_running_loop().call_later(2, sess._writer.cancel)   # 留時間把 moved / close 送完再收掉 writer
            if ds.sessions.get(client_id) is sess:
                ds.sessions.pop(client_id, None)
                ds.cursors.pop(client_id, None)
                self._broadcast(ds, {"type": "presence", "event": "leave", **sess.info()})
            if not ds.sessions and not ds.moved:
                ds.idle_task = asyncio.create_task(self._unload_later(ds))

    async def _unload_later(self, ds: DocState, after_s: float = 30.0):
        """沒人在編輯 30 秒 → 寫 snapshot、從記憶體卸載（數十億份文件不可能都留在記憶體）。"""
        await asyncio.sleep(after_s)
        async with ds.lock:
            if ds.sessions or ds.moved:
                return
            if ds.ops_since_snapshot:
                await self._snapshot(ds)
            ds.moved = True
            self.docs.pop(ds.doc_id, None)
            self.stats["unloads"] += 1

    def _broadcast(self, ds: DocState, frame: dict, exclude: str | None = None):
        for cid, s in list(ds.sessions.items()):
            if cid != exclude:
                s.send(frame)

    # ------------------------------------------------------------ edits
    async def _handle_op(self, ds: DocState, sess: Session, f: dict):
        cid, cseq, base, op = sess.client_id, int(f["client_seq"]), int(f["base_seq"]), f["op"]
        async with ds.lock:
            if ds.moved or not self.is_owner(ds.doc_id):
                return
            last = ds.applied.get(cid)
            if last and cseq <= last[0]:            # 重送：已經套用過
                if cseq == last[0]:
                    sess.send({"type": "ack", "client_seq": cseq, "seq": last[1], "dup": True})
                self.stats["dup"] += 1
                return
            if base > ds.seq or base < ds.history_start():
                sess.send({"type": "error", "code": "BASE_TOO_OLD", "seq": ds.seq})
                await sess.close(4410)               # client 重新 join（拿 init）
                return
            try:
                op = ot.normalize(op)
                transformed = 0
                for h in ds.history:                 # 對 base 之後所有已定序的 op 做 transform（已定序者優先）
                    if h["seq"] > base:
                        _, op = ot.transform(h["op"], op)
                        transformed += 1
                new_text = ot.apply(ds.text, op)
            except (ot.OTError, TypeError, ValueError) as e:
                sess.send({"type": "error", "code": "BAD_OP", "detail": str(e)})
                return
            if len(new_text) > MAX_DOC_CHARS:
                sess.send({"type": "error", "code": "DOC_TOO_LARGE"})
                return
            seq = ds.seq + 1
            try:
                await run_db(store.append_op, ds.doc_id, seq, cid, cseq, sess.user_id, op)   # 先持久化
            except Duplicate:
                pass
            except SeqConflict:
                # 另一台 owner 已經寫了這個 seq → 我的狀態過期（ring 收斂空窗）。丟掉、把 client 送去重連。
                self.stats["seq_conflict"] += 1
                logger.warning("seq_conflict doc=%s seq=%s node=%s → drop & move clients", ds.doc_id, seq, self.node_id)
                ds.moved = True
                self.docs.pop(ds.doc_id, None)
                for s in list(ds.sessions.values()):
                    s.send({"type": "moved", "doc_id": ds.doc_id, "reason": "seq_conflict"})
                    await s.close(4302)
                return
            entry = {"seq": seq, "op": op, "client_id": cid, "client_seq": cseq, "user_id": sess.user_id,
                     "ts": int(time.time() * 1000)}
            ds.text, ds.seq = new_text, seq
            ds.history.append(entry)
            if len(ds.history) > HISTORY_KEEP:
                del ds.history[: len(ds.history) - HISTORY_KEEP]
            ds.applied[cid] = [cseq, seq]
            ds.ops_since_snapshot += 1
            for k, c in ds.cursors.items():          # server 端游標跟著前進（新加入者拿到的是 head 座標）
                c["pos"], c["seq"] = ot.transform_index(c["pos"], op, own=(k == cid)), seq
            sess.send({"type": "ack", "client_seq": cseq, "seq": seq, "transformed": transformed})
            self._broadcast(ds, {"type": "op", **entry}, exclude=cid)
            self.stats["ops"] += 1
            self.stats["transformed_ops"] += 1 if transformed else 0
            await self.bus.publish(ds.doc_id, {"doc_id": ds.doc_id, **entry})
            if ds.ops_since_snapshot >= SNAPSHOT_EVERY:
                await self._snapshot(ds)

    def _handle_cursor(self, ds: DocState, sess: Session, f: dict):
        """PDF：游標只放記憶體、只廣播，不持久化。pos 是 client 在 seq 那個版本上的位置 → 換算到 head。"""
        now = time.monotonic()
        if (now - sess.last_cursor) * 1000 < CURSOR_THROTTLE_MS * 0.5:
            return
        sess.last_cursor = now
        try:
            pos, seq = int(f["pos"]), int(f["seq"])
        except (KeyError, TypeError, ValueError):
            return
        if seq < ds.history_start() or seq > ds.seq:
            return
        for h in ds.history:
            if h["seq"] > seq:
                pos = ot.transform_index(pos, h["op"], own=(h["client_id"] == sess.client_id))
        pos = max(0, min(pos, len(ds.text)))
        ds.cursors[sess.client_id] = {"pos": pos, "seq": ds.seq}
        self._broadcast(ds, {"type": "cursor", "pos": pos, "seq": ds.seq, **sess.info()}, exclude=sess.client_id)

    # ------------------------------------------------------------ introspection
    async def content(self, doc_id: str) -> dict | None:
        ds = await self.get_doc(doc_id)
        return {"doc_id": doc_id, "seq": ds.seq, "text": ds.text} if ds else None

    def state(self) -> dict:
        return {
            "node_id": self.node_id, "fenced": self.fenced,
            "docs": [{"doc_id": d.doc_id, "title": d.title, "seq": d.seq, "snapshot_seq": d.snapshot_seq,
                      "editors": sum(1 for s in d.sessions.values() if s.mode == "edit"), "chars": len(d.text),
                      "history": len(d.history)} for d in self.docs.values()],
            "stats": dict(self.stats),
        }
