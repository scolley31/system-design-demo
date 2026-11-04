"""端到端冒煙測試（dev 單 process 與 compose cluster 共用）。

  python scripts/smoke_ws.py http://localhost:8050                    # dev / compose（經 nginx）
  python scripts/smoke_ws.py http://localhost:8050 --kill-owner hard   # 隨機編輯中殺掉這份文件的 owner

驗證：
  1. PDF 範例：A、B 同時在 "This is a doc" 結尾插入 "ument" / "!" → 三方一致（document! 或 doc!ument，取決於誰先到）
  2. 3 人隨機併發編輯 → 網路安靜後，每個 client 的內容 == owner 的內容（eventual consistency）
  3. 斷線期間有未送出的編輯 → 重連帶 last_seq（resume）→ 照樣收斂、不重複套用
  4. viewer（SSE）看到的內容 == 最終內容
  5. snapshot / GC：ops 超過 SNAPSHOT_EVERY 後有 snapshot；GC 後 ops 表變少
"""
import argparse
import asyncio
import json
import os
import random
import sys
import time
import uuid

import httpx
import websockets

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import ot  # noqa: E402


class Client:
    """與 app/static/ot.js 的 OTClient 同規則（inflight 一個 + buffer compose）。"""

    def __init__(self, base, doc_id, user):
        self.base, self.doc_id, self.user = base, doc_id, user
        self.client_id = "py-" + uuid.uuid4().hex[:10]
        self.text, self.seq = "", -1
        self.inflight = self.buffer = None
        self.cseq, self.inflight_seq = 0, None
        self.ws = None
        self.owner = None
        self.events = []
        self.ready = asyncio.Event()
        self.closed_codes = []

    async def connect(self):
        ws_url = self.base.replace("http", "ws", 1) + "/ws?" + str(httpx.QueryParams(
            doc_id=self.doc_id, user_id=self.user, name=self.user, client_id=self.client_id))
        self.ready.clear()
        self.ws = await websockets.connect(ws_url, max_queue=None)
        await self.ws.send(json.dumps({"type": "join", "last_seq": self.seq}))
        self.task = asyncio.create_task(self._reader())
        await asyncio.wait_for(self.ready.wait(), 10)
        return self

    async def _reader(self):
        try:
            async for raw in self.ws:
                f = json.loads(raw)
                t = f["type"]
                if t == "init":
                    self.text, self.seq, self.owner = f["text"], f["seq"], f["owner"]
                    if f.get("reset"):
                        self.inflight = self.buffer = None
                    self.ready.set()
                elif t == "resume":
                    self.owner = f["owner"]
                    for o in f["ops"]:
                        self._server_op(o)
                    self.ready.set()
                    self._resend()
                elif t == "ack":
                    if f["client_seq"] == self.inflight_seq:     # 重送造成的 dup ack 要忽略，不然會誤清掉下一個 inflight
                        self._ack(f["seq"])
                elif t == "op":
                    self._server_op(f)
                else:
                    self.events.append(f)
        except websockets.ConnectionClosed:
            pass
        self.closed_codes.append(self.ws.close_code)

    def _server_op(self, o):
        if o["client_id"] == self.client_id:          # 重連後看到自己的 op = 它其實已經被套用了 → 當成 ack
            if self.inflight is not None and o["client_seq"] == self.inflight_seq:
                self._ack(o["seq"])
            return
        op = o["op"]
        if self.inflight is not None:
            op, self.inflight = ot.transform(op, self.inflight)
        if self.buffer is not None:
            op, self.buffer = ot.transform(op, self.buffer)
        self.text = ot.apply(self.text, op)
        self.seq = o["seq"]

    def _ack(self, seq):
        self.seq, self.inflight, self.inflight_seq = seq, None, None
        if self.buffer is not None:
            b, self.buffer = self.buffer, None
            self._flush(b)

    def _flush(self, op):
        self.inflight, self.cseq = op, self.cseq + 1
        self.inflight_seq = self.cseq
        self._send({"type": "op", "client_seq": self.cseq, "base_seq": self.seq, "op": op})

    def _resend(self):
        if self.inflight is not None:
            self._send({"type": "op", "client_seq": self.inflight_seq, "base_seq": self.seq, "op": self.inflight})

    def _send(self, f):
        if self.ws is not None and self.ws.state.name == "OPEN":
            asyncio.create_task(self.ws.send(json.dumps(f)))

    def edit(self, op):
        if ot.is_noop(op):
            return
        self.text = ot.apply(self.text, op)
        if self.inflight is None:
            self._flush(op)
        else:
            self.buffer = op if self.buffer is None else ot.compose(self.buffer, op)

    @property
    def synced(self):
        return self.inflight is None and self.buffer is None

    async def close(self):
        await self.ws.close()


def check(cond, msg):
    print(("  ✅ " if cond else "  ❌ ") + msg)
    if not cond:
        check.failed += 1


check.failed = 0


async def until(pred, timeout=15):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


def rand_edit(rnd, text):
    n = len(text)
    if n and rnd.random() < 0.35:
        i = rnd.randrange(n)
        k = min(n - i, rnd.randint(1, 3))
        return [i, -k, n - i - k] if n - i - k else ([i, -k] if i else [-k])
    i = rnd.randint(0, n)
    s = rnd.choice(["a", "b", "中", "文", " ", "🙂", "xy"])
    return [x for x in (i, s, n - i) if x not in (0, "")]


async def content(http, base, doc_id):
    return (await http.get(f"{base}/v1/docs/{doc_id}/content")).json()


async def keep_connected(c):
    """連線被關（moved / owner 掛掉）就自動重連（帶 last_seq）。"""
    while True:
        await c.task
        await asyncio.sleep(0.3)
        for _ in range(60):
            try:
                await c.connect()
                break
            except Exception:  # noqa: BLE001
                await asyncio.sleep(0.5)


async def main(base, kill_owner):
    async with httpx.AsyncClient(timeout=10) as http:
        meta = (await http.get(f"{base}/api/config/meta")).json()
        print(f"mode={meta['mode']} store={meta['store_backend']} queue={meta['queue_backend']} "
              f"snapshot_every={meta['snapshot_every']}")
        doc = (await http.post(f"{base}/v1/docs", json={"title": "smoke", "user_id": "alice"})).json()
        doc_id = doc["doc_id"]
        print(f"doc {doc_id} owner={doc['owner']} ring={doc['doc_nodes']}")

        A = await Client(base, doc_id, "alice").connect()
        B = await Client(base, doc_id, "bob").connect()
        C = await Client(base, doc_id, "carol").connect()

        # ---- 1. PDF 範例
        A.edit(["This is a doc"])
        await until(lambda: B.text == C.text == "This is a doc" and A.synced)
        A.edit([13, "ument"])       # 兩個 op 都基於同一個版本送出（彼此還沒看到對方）
        B.edit([13, "!"])
        ok = await until(lambda: A.synced and B.synced and A.text == B.text == C.text)
        check(ok and A.text in ("This is a document!", "This is a doc!ument"),
              f"PDF 範例：三方一致 → {A.text!r}")

        # ---- 2. 隨機併發
        rnd = random.Random(7)
        watchers = []
        if kill_owner:
            watchers = [asyncio.create_task(keep_connected(c)) for c in (A, B, C)]
        t0 = time.monotonic()
        for i in range(240):
            c = rnd.choice((A, B, C))
            if c.ws.state.name == "OPEN" and c.ready.is_set():
                c.edit(rand_edit(rnd, c.text))
            if kill_owner and i == 80:
                r = await http.post(f"{base}/api/debug/kill", json={"node_id": A.owner, "mode": kill_owner})
                print(f"    💥 kill owner {A.owner}（{kill_owner}）→ {r.status_code}")
            await asyncio.sleep(rnd.uniform(0, 0.02))
        ok = await until(lambda: all(c.synced and c.ready.is_set() for c in (A, B, C)) and A.text == B.text == C.text,
                         timeout=30)
        srv = await content(http, base, doc_id)
        if not ok:
            for c in (A, B, C):
                print(f"    [{c.user}] synced={c.synced} ready={c.ready.is_set()} seq={c.seq} ws={c.ws.state.name} "
                      f"closes={c.closed_codes} inflight_seq={c.inflight_seq} len={len(c.text)}")
            print(f"    [server] seq={srv.get('seq')} len={len(srv.get('text') or '')}")
        check(ok and srv.get("text") == A.text,
              f"240 個隨機併發編輯（{time.monotonic() - t0:.1f}s）→ 3 個 client 與 owner 一致（{len(A.text)} 字、seq {srv.get('seq')}）")
        if kill_owner:
            check(srv.get("seq") is not None, f"owner 換成 {A.owner}，client 自動重連後續編")

        # ---- 3. 斷線期間的本地編輯 + resume
        await C.close()
        await until(lambda: bool(C.closed_codes))
        C.edit([len(C.text), "【C 離線時打的】"])        # 還沒送出（連線已關）
        for _ in range(10):
            A.edit(rand_edit(rnd, A.text))
            await asyncio.sleep(0.01)
        await until(lambda: A.synced)
        await C.connect()                                # join(last_seq) → resume → 重送 inflight
        ok = await until(lambda: C.synced and A.text == B.text == C.text and A.synced and B.synced)
        check(ok and "【C 離線時打的】" in A.text, "斷線期間的編輯：重連 resume 後送出、三方一致")

        # ---- 4. viewer（SSE）
        vurl = (await http.get(f"{base}/v1/docs/{doc_id}")).json().get("viewer_url")
        vtext = None
        if vurl:
            async with http.stream("GET", f"{base}{vurl}", timeout=10) as resp:
                vt, vseq = "", 0
                async for line in resp.aiter_lines():
                    if line.startswith("data:"):
                        ev = json.loads(line[5:])
                        if ev["event"] == "snapshot":
                            vt, vseq = ev["text"], ev["seq"]
                        elif ev["event"] == "op":
                            vt, vseq = ot.apply(vt, ev["op"]), ev["seq"]
                        if ev["event"] in ("snapshot", "op") and vseq >= (await content(http, base, doc_id))["seq"]:
                            vtext = vt
                            break
        check(vtext == A.text, f"viewer（SSE {vurl}）看到的內容 == 最終內容")

        # ---- 5. snapshot / GC
        st = (await http.get(f"{base}/v1/docs/{doc_id}/storage")).json()
        check(len(st["snapshots"]) >= 1, f"已有 snapshot：{st['snapshots'][:3]}；ops 表 {st['ops']['count']} 列")
        if meta["mode"] == "single":
            await http.post(f"{base}/api/debug/gc")
            st2 = (await http.get(f"{base}/v1/docs/{doc_id}/storage")).json()
            check(st2["ops"]["count"] <= st["ops"]["count"],
                  f"GC：ops {st['ops']['count']} → {st2['ops']['count']} 列（保留 snapshot 前 {meta['retain_ops']} 個）")

        for w in watchers:
            w.cancel()
        for c in (A, B, C):
            await c.close()
    print("PASS" if not check.failed else f"FAIL ({check.failed})")
    return 1 if check.failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("base", nargs="?", default="http://localhost:8050")
    ap.add_argument("--kill-owner", choices=["hard", "graceful"])
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.base.rstrip("/"), a.kill_owner)))
