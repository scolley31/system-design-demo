"""Document Service（viewer cluster）（PDF 深入探討 3：Viewer Mode）。

唯讀使用者不送 edit → 不需要和編輯者在同一台、也不需要 OT。這台只做：
  1. 消費 Kafka（edit owner 持久化後發的 op，順序 = server_seq）
  2. 對「有人在看」的文件維護 text / seq，依序套用 op
  3. 用 SSE（單向、比 WebSocket 輕）推給 viewer；概念上就像「只有一位作者在對你廣播」
  4. viewer 重連帶 resume_seq：在保留範圍內 → 只補 op；太舊 → 直接給 snapshot@head（PDF）

自我修復：Kafka 訊息的 seq 跳號（viewer 晚啟動、consumer rebalance、publish 失敗）→ 從 operation store 重載。
"""
import asyncio
import json
import time
from collections import Counter
from dataclasses import dataclass, field

from . import ot
from .errors import logger
from .store import run_db, store

KEEP = 500


@dataclass
class ViewDoc:
    doc_id: str
    text: str = ""
    seq: int = 0
    title: str = ""
    recent: list = field(default_factory=list)       # 最近 KEEP 個 op（給 resume）
    subs: set = field(default_factory=set)           # asyncio.Queue
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ViewerNode:
    def __init__(self, node_id: str, bus):
        self.node_id, self.bus = node_id, bus
        self.docs: dict[str, ViewDoc] = {}
        self.stats = Counter()
        self._task = None

    def start(self):
        self._task = asyncio.create_task(self._consume())

    async def _load(self, vd: ViewDoc):
        """snapshot@S + ops(S+1…head)，與 doc server 同一套載入方式。"""
        meta = await run_db(store.get_doc, vd.doc_id)
        snap = await run_db(store.latest_snapshot, vd.doc_id)
        text, seq = (snap["text"], snap["seq"]) if snap else ("", 0)
        recent = []
        for o in await run_db(store.ops_after, vd.doc_id, seq):
            if o["seq"] != seq + 1:
                break
            text, seq = ot.apply(text, o["op"]), o["seq"]
            recent.append({"seq": o["seq"], "op": o["op"]})
        vd.text, vd.seq, vd.recent = text, seq, recent[-KEEP:]
        vd.title = (meta or {}).get("title") or ""
        self.stats["loads"] += 1

    async def _consume(self):
        async for msg in self.bus.consume():
            vd = self.docs.get(msg.get("doc_id"))
            if vd is None:
                continue                         # 沒人在看這份 → 不用維護
            async with vd.lock:
                seq = int(msg["seq"])
                if seq <= vd.seq:
                    self.stats["dup_skipped"] += 1
                    continue
                if seq != vd.seq + 1:            # 跳號 → 從 DB 重載，推一份新 snapshot
                    self.stats["gap_reload"] += 1
                    logger.info("viewer gap doc=%s have=%s got=%s → reload", vd.doc_id, vd.seq, seq)
                    await self._load(vd)
                    self._push(vd, {"event": "snapshot", "seq": vd.seq, "text": vd.text})
                    continue
                vd.text, vd.seq = ot.apply(vd.text, msg["op"]), seq
                vd.recent.append({"seq": seq, "op": msg["op"]})
                del vd.recent[:-KEEP]
                self.stats["ops_applied"] += 1
                self._push(vd, {"event": "op", "seq": seq, "op": msg["op"], "user_id": msg.get("user_id"),
                                "ts": msg.get("ts")})

    def _push(self, vd: ViewDoc, ev: dict):
        for q in list(vd.subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                vd.subs.discard(q)

    async def stream(self, doc_id: str, resume_seq: int | None):
        """SSE generator。"""
        vd = self.docs.get(doc_id)
        if vd is None:
            vd = self.docs[doc_id] = ViewDoc(doc_id)
            async with vd.lock:
                await self._load(vd)
        q: asyncio.Queue = asyncio.Queue(5000)
        async with vd.lock:
            vd.subs.add(q)
            oldest = vd.recent[0]["seq"] - 1 if vd.recent else vd.seq
            if resume_seq is not None and oldest <= resume_seq <= vd.seq:
                first = [{"event": "op", **o} for o in vd.recent if o["seq"] > resume_seq]
                self.stats["resumes"] += 1
            else:
                first = [{"event": "snapshot", "seq": vd.seq, "text": vd.text, "title": vd.title}]
        self.stats["viewers"] += 1
        try:
            yield _sse({"event": "hello", "viewer": self.node_id, "seq": vd.seq})
            for ev in first:
                yield _sse(ev)
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), 15)
                    yield _sse(ev)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            vd.subs.discard(q)
            if not vd.subs:
                asyncio.create_task(self._drop_later(vd))

    async def _drop_later(self, vd: ViewDoc):
        await asyncio.sleep(30)
        if not vd.subs:
            self.docs.pop(vd.doc_id, None)

    def state(self) -> dict:
        return {"node_id": self.node_id, "bus": self.bus.backend,
                "docs": [{"doc_id": d.doc_id, "seq": d.seq, "viewers": len(d.subs)} for d in self.docs.values()],
                "stats": dict(self.stats)}


def _sse(ev: dict) -> str:
    return f"event: {ev['event']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"


# ------------------------------------------------------------ 離線 GC worker（PDF：offline worker 週期性 compaction + GC）
class GcWorker:
    """ops ≤ (最新 snapshot.seq − RETAIN_OPS) 刪掉；舊 snapshot 只留最新 2 份。

    保留 RETAIN_OPS 個舊 op 的原因：base_seq 較舊的 client 仍要 transform、短暫斷線的 client 用 last_seq 補。
    Cassandra：`DELETE ... WHERE doc_id=? AND seq <= ?` 是一個 range tombstone（不是每列一個）。
    """

    def __init__(self, interval_s: float, retain_ops: int):
        self.interval_s, self.retain = interval_s, retain_ops
        self.stats = Counter()
        self.last_run = None

    async def run_forever(self):
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("gc error: %s", e)
            await asyncio.sleep(self.interval_s)

    async def run_once(self) -> dict:
        t0 = time.monotonic()
        docs = await run_db(store.all_doc_ids)
        deleted_ranges = 0
        for doc_id in docs:
            seqs = await run_db(store.snapshot_seqs, doc_id)
            if not seqs:
                continue
            cutoff = seqs[0] - self.retain
            st = await run_db(store.op_stats, doc_id)
            if cutoff > 0 and st["min_seq"] is not None and st["min_seq"] <= cutoff:
                await run_db(store.delete_ops_upto, doc_id, cutoff)
                deleted_ranges += 1
                self.stats["ops_deleted_est"] += cutoff - st["min_seq"] + 1
            if len(seqs) > 2:
                await run_db(store.delete_snapshots_before, doc_id, seqs[1])
                self.stats["snapshots_deleted"] += len(seqs) - 2
        self.stats["runs"] += 1
        self.last_run = {"t": time.time(), "docs": len(docs), "ranges_deleted": deleted_ranges,
                         "ms": int((time.monotonic() - t0) * 1000)}
        if deleted_ranges:
            logger.info("gc_run %s", self.last_run)
        return self.last_run
