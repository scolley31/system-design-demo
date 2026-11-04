"""Service Registry（PDF 深入探討 1：server 上線 register、下線 deregister；背後是 quorum consensus）。

技術選型定案：**etcd**（沿用 Messenger demo：httpx 打 etcd v3 JSON gateway，不裝 grpcio）。
這一題 registry 只需要「誰活著」—— owner 由各自在本地用 consistent hashing 算（app/ring.py），不用 claim。

key 佈局（ETCD_PREFIX 預設 /gdocs/）：
  nodes/{role}/{node_id} → {"ws","http"}   附 lease（TTL 5s）：節點活著才存在；掛掉 lease 過期自動刪
gateway / doc server / viewer 都 watch nodes/ → 本地 Cluster 物件 → doc 節點清單變了就重建 ring。

fencing 不靠 etcd（ring 收斂有時間差，兩台可能短暫都以為自己是 owner）→ 靠 Cassandra LWT：
同一個 (doc_id, server_seq) 只能寫入一次（app/store.py）。
"""
import asyncio
import base64
import json
import time

from .config import ETCD_PREFIX, ETCD_URL, LEASE_TTL_S
from .errors import logger
from .ring import HashRing


def _b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def _unb64(s: str | None) -> str:
    return base64.b64decode(s).decode() if s else ""


def _prefix_end(prefix: str) -> str:
    b = bytearray(prefix.encode())
    b[-1] += 1
    return base64.b64encode(bytes(b)).decode()


def _g(d: dict, snake: str, camel: str | None = None, default=None):
    if snake in d:
        return d[snake]
    if camel and camel in d:
        return d[camel]
    return default


def node_key(role: str, node_id: str) -> str:
    return f"{ETCD_PREFIX}nodes/{role}/{node_id}"


class EtcdClient:
    def __init__(self, url: str):
        import httpx  # 延遲匯入
        self._httpx = httpx
        self._c = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=httpx.Timeout(5.0, read=5.0))
        self.url = url

    async def _post(self, path: str, body: dict) -> dict:
        r = await self._c.post(path, json=body)
        r.raise_for_status()
        return r.json()

    async def grant(self, ttl: int) -> str:
        return str((await self._post("/v3/lease/grant", {"TTL": ttl}))["ID"])

    async def keepalive(self, lease: str) -> int:
        resp = await self._post("/v3/lease/keepalive", {"ID": lease})
        res = resp.get("result", resp)
        return int(res.get("TTL", 0) or 0)  # 0 / 缺欄位 = lease 已過期

    async def revoke(self, lease: str) -> None:
        await self._post("/v3/lease/revoke", {"ID": lease})

    async def put(self, key: str, value: str, lease: str | None = None) -> None:
        body = {"key": _b64(key), "value": _b64(value)}
        if lease:
            body["lease"] = lease
        await self._post("/v3/kv/put", body)

    async def get(self, key: str) -> dict | None:
        kvs = (await self._post("/v3/kv/range", {"key": _b64(key)})).get("kvs", [])
        return self._kv(kvs[0]) if kvs else None

    async def range_prefix(self, prefix: str) -> tuple[list[dict], int]:
        resp = await self._post("/v3/kv/range", {"key": _b64(prefix), "range_end": _prefix_end(prefix)})
        rev = int(_g(resp.get("header", {}), "revision", default=0))
        return [self._kv(kv) for kv in resp.get("kvs", [])], rev

    async def create_if_absent(self, key: str, value: str, lease: str) -> bool:
        """txn: key 不存在（create_revision == 0）才 put。這就是 shard claim 的 CAS。"""
        resp = await self._post("/v3/kv/txn", {
            "compare": [{"key": _b64(key), "result": "EQUAL", "target": "CREATE", "create_revision": "0"}],
            "success": [{"request_put": {"key": _b64(key), "value": _b64(value), "lease": lease}}],
        })
        return bool(resp.get("succeeded"))

    async def delete_if_value(self, key: str, value: str) -> bool:
        resp = await self._post("/v3/kv/txn", {
            "compare": [{"key": _b64(key), "result": "EQUAL", "target": "VALUE", "value": _b64(value)}],
            "success": [{"request_delete_range": {"key": _b64(key)}}],
        })
        return bool(resp.get("succeeded"))

    async def watch(self, prefix: str, start_revision: int):
        """async generator：yield (type, kv)。type = PUT | DELETE。"""
        body = {"create_request": {"key": _b64(prefix), "range_end": _prefix_end(prefix),
                                   "start_revision": str(start_revision)}}
        timeout = self._httpx.Timeout(5.0, read=None)
        async with self._c.stream("POST", "/v3/watch", json=body, timeout=timeout) as r:
            r.raise_for_status()
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                res = json.loads(line).get("result", {})
                for ev in res.get("events", []) or []:
                    yield ev.get("type", "PUT"), self._kv(ev.get("kv", {}))

    @staticmethod
    def _kv(kv: dict) -> dict:
        return {"key": _unb64(kv.get("key")), "value": _unb64(kv.get("value")),
                "mod_revision": int(_g(kv, "mod_revision", "modRevision", 0)),
                "create_revision": int(_g(kv, "create_revision", "createRevision", 0)),
                "lease": str(_g(kv, "lease", default="") or "")}

    async def aclose(self):
        await self._c.aclose()



class Cluster:
    """本地快取：活著的節點（依角色）+ doc 節點組成的 consistent hashing ring。"""

    def __init__(self):
        self.nodes: dict[str, dict[str, dict]] = {"doc": {}, "viewer": {}, "gateway": {}}
        self.ring = HashRing()
        self.revision = 0
        self.connected = False
        self.history: list[dict] = []   # demo：ring 變化紀錄
        self._event = asyncio.Event()
        self._callbacks = []

    def on_change(self, cb):
        self._callbacks.append(cb)

    async def wait_change(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._event.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def owner(self, doc_id: str) -> str | None:
        return self.ring.owner(doc_id)

    def doc_node(self, node_id: str) -> dict | None:
        return self.nodes["doc"].get(node_id)

    def _changed(self):
        if self.ring.set_nodes(list(self.nodes["doc"])):
            self.history.append({"t": time.time(), "doc_nodes": list(self.ring.nodes)})
            del self.history[:-30]
            logger.info("ring changed → doc nodes %s", self.ring.nodes)
        ev, self._event = self._event, asyncio.Event()
        ev.set()
        for cb in self._callbacks:
            try:
                cb()
            except Exception as e:  # noqa: BLE001
                logger.warning("cluster callback: %s", e)

    def replace(self, kvs: list[dict], rev: int):
        nodes = {"doc": {}, "viewer": {}, "gateway": {}}
        for kv in kvs:
            p = _parse(kv)
            if p:
                nodes.setdefault(p[0], {})[p[1]] = p[2]
        self.nodes, self.revision = nodes, max(self.revision, rev)
        self._changed()

    def apply(self, typ: str, kv: dict):
        rel = kv["key"][len(ETCD_PREFIX):].split("/")
        if len(rel) != 3 or rel[0] != "nodes":
            return
        role, nid = rel[1], rel[2]
        if typ == "DELETE":
            self.nodes.setdefault(role, {}).pop(nid, None)
        else:
            p = _parse(kv)
            if p:
                self.nodes.setdefault(role, {})[nid] = p[2]
        self.revision = max(self.revision, kv["mod_revision"])
        self._changed()

    def snapshot(self) -> dict:
        return {"revision": self.revision, "etcd_connected": self.connected,
                "nodes": {r: list(v.values()) for r, v in self.nodes.items()},
                "ring": {"doc_nodes": self.ring.nodes, "vnodes": self.ring.vnodes, "spread": self.ring.spread(2000)},
                "history": self.history[-10:]}


def _parse(kv: dict):
    rel = kv["key"][len(ETCD_PREFIX):].split("/")
    if len(rel) != 3 or rel[0] != "nodes":
        return None
    try:
        v = json.loads(kv["value"]) if kv["value"] else {}
    except ValueError:
        return None
    return rel[1], rel[2], {"node_id": rel[2], "role": rel[1], "ws": v.get("ws", ""), "http": v.get("http", ""),
                             "public": v.get("public", "")}


class ClusterView:
    """把 etcd 的 nodes/ 同步進 Cluster：先 range 整批，再從 revision+1 watch（斷線就重來）。"""

    def __init__(self, etcd: EtcdClient, cluster: Cluster):
        self.etcd, self.cluster = etcd, cluster
        self._task = None

    def start(self):
        self._task = asyncio.create_task(self._run())

    async def _run(self):
        prefix = f"{ETCD_PREFIX}nodes/"
        while True:
            try:
                kvs, rev = await self.etcd.range_prefix(prefix)
                self.cluster.replace(kvs, rev)
                self.cluster.connected = True
                async for typ, kv in self.etcd.watch(prefix, rev + 1):
                    self.cluster.apply(typ, kv)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.cluster.connected = False
                logger.warning("cluster view: etcd error (%s), retry in 1s", e)
                await asyncio.sleep(1)

    async def stop(self):
        if self._task:
            self._task.cancel()


class EtcdMember:
    """本節點在 etcd 的註冊：lease + keepalive。graceful 下線 → revoke（其他人立刻看到 ring 變化）。"""

    def __init__(self, etcd: EtcdClient, role: str, node_id: str, info: dict):
        self.etcd, self.role, self.node_id, self.info = etcd, role, node_id, info
        self.lease = None
        self.last_ok = 0.0
        self._task = None
        self._stopping = False

    async def start(self):
        await self._register()
        self._task = asyncio.create_task(self._keepalive())

    async def _register(self):
        self.lease = await self.etcd.grant(LEASE_TTL_S)
        await self.etcd.put(node_key(self.role, self.node_id), json.dumps(self.info), self.lease)
        self.last_ok = time.monotonic()
        logger.info("etcd: %s/%s registered (lease %s)", self.role, self.node_id, self.lease)

    async def _keepalive(self):
        while not self._stopping:
            await asyncio.sleep(max(0.5, LEASE_TTL_S / 3))
            try:
                if await self.etcd.keepalive(self.lease) > 0:
                    self.last_ok = time.monotonic()
                    continue
                logger.error("etcd: lease expired → re-register")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("etcd keepalive failed: %s", e)
                if time.monotonic() - self.last_ok < LEASE_TTL_S - 1:
                    continue
            try:
                await self._register()
            except Exception as e:  # noqa: BLE001
                logger.warning("etcd re-register failed: %s", e)

    def healthy(self) -> bool:
        return time.monotonic() - self.last_ok < LEASE_TTL_S - 1

    async def revoke(self):
        self._stopping = True
        if self._task:
            self._task.cancel()
        if self.lease:
            try:
                await self.etcd.revoke(self.lease)
            except Exception as e:  # noqa: BLE001
                logger.warning("etcd revoke failed: %s", e)
            self.lease = None


def static_cluster(node_id: str, info: dict) -> Cluster:
    """單 process 模式：本節點就是唯一的 doc / viewer / gateway。"""
    c = Cluster()
    c.nodes = {"doc": {node_id: {"node_id": node_id, "role": "doc", **info}},
               "viewer": {node_id: {"node_id": node_id, "role": "viewer", **info}},
               "gateway": {node_id: {"node_id": node_id, "role": "gateway", **info}}}
    c.ring.set_nodes([node_id])
    c.connected = True
    return c


def etcd_client():
    return EtcdClient(ETCD_URL) if ETCD_URL else None
