"""各角色的 HTTP / WebSocket 端點。"""
import asyncio
import os
import re

from fastapi import APIRouter, WebSocket
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .auth import user_from_ws
from .config import ALLOW_DEBUG, STATIC_DIR, public_meta
from .store import run_db, store

UID = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")


class CreateDoc(BaseModel):
    title: str = Field(default="未命名文件", max_length=120)
    user_id: str = Field(min_length=1, max_length=32)


class KillRequest(BaseModel):
    node_id: str
    mode: str = "graceful"


def _err(code, msg):
    return JSONResponse(status_code=code, content={"detail": msg})


# ---------------------------------------------------------------- gateway（+ metadata service）
def gateway_router(gw, cluster, doc_local=None, viewer_local=None, gc_local=None) -> APIRouter:
    r = APIRouter()

    @r.post("/v1/docs")
    async def create_doc(req: CreateDoc):
        if not UID.match(req.user_id):
            return _err(422, "bad user_id")
        doc_id = gw.new_doc_id()
        await run_db(store.create_doc, doc_id, req.title.strip() or "未命名文件", req.user_id)
        return {"doc_id": doc_id, **gw.owner_info(doc_id)}

    @r.get("/v1/docs")
    async def list_docs(user_id: str = "", recent: int = 0):
        if recent or not user_id:
            return await run_db(store.recent_docs, 20)
        return await run_db(store.list_docs, user_id)

    @r.get("/v1/docs/{doc_id}")
    async def get_doc(doc_id: str):
        meta = await run_db(store.get_doc, doc_id)
        if not meta:
            return _err(404, "not found")
        return {**meta, **gw.owner_info(doc_id), "viewer_url": gw.viewer_url(doc_id)}

    @r.get("/v1/docs/{doc_id}/content")
    async def content(doc_id: str):
        """owner 記憶體中的最新內容（k6 / smoke 用來驗最終一致）。"""
        if doc_local is not None:
            c = await doc_local.content(doc_id)
            return c or _err(404, "not found")
        owner = cluster.owner(doc_id)
        node = cluster.doc_node(owner) if owner else None
        if not node:
            return _err(503, "no owner")
        import httpx
        async with httpx.AsyncClient(timeout=5) as c:
            resp = await c.get(f"{node['http']}/internal/docs/{doc_id}/content")
        return JSONResponse(status_code=resp.status_code, content=resp.json())

    @r.get("/v1/docs/{doc_id}/storage")
    async def storage(doc_id: str):
        """compaction / GC 的效果：ops 表還剩幾列、有哪些 snapshot。"""
        st = await run_db(store.op_stats, doc_id)
        return {"doc_id": doc_id, "ops": st, "snapshots": await run_db(store.snapshot_seqs, doc_id)}

    @r.websocket("/ws")
    async def ws(client: WebSocket):
        q = client.query_params
        user = user_from_ws(client)
        doc_id, cid = q.get("doc_id", ""), q.get("client_id", "")
        if not user or not re.match(r"^d_[0-9a-f]{12}$", doc_id) or not re.match(r"^[A-Za-z0-9_-]{4,40}$", cid):
            await client.close(code=4400)
            return
        await client.accept()
        await gw.proxy(client, {"doc_id": doc_id, "user_id": user, "name": (q.get("name") or user)[:24],
                                "client_id": cid, "mode": "view" if q.get("mode") == "view" else "edit"})

    @r.get("/api/config/meta")
    def meta():
        return {**public_meta(), "gateway_id": gw.node_id}

    @r.get("/api/cluster")
    async def api_cluster():
        snap = cluster.snapshot()
        snap["gateway"] = {"node_id": gw.node_id, "stats": dict(gw.stats), "active_by_owner": dict(gw.active)}
        if doc_local is not None:
            snap["doc_states"] = {doc_local.node_id: doc_local.state()}
            snap["viewer_states"] = {viewer_local.node_id: viewer_local.state()} if viewer_local else {}
            snap["gc"] = {"last_run": gc_local.last_run, "stats": dict(gc_local.stats)} if gc_local else None
            return snap
        import httpx

        async def fetch(n):
            try:
                async with httpx.AsyncClient(timeout=1.5) as c:
                    return n["node_id"], (await c.get(f"{n['http']}/debug/state")).json()
            except Exception:  # noqa: BLE001
                return n["node_id"], None
        docs = await asyncio.gather(*(fetch(n) for n in cluster.nodes.get("doc", {}).values()))
        views = await asyncio.gather(*(fetch(n) for n in cluster.nodes.get("viewer", {}).values()))
        gcs = await asyncio.gather(*(fetch(n) for n in cluster.nodes.get("gc", {}).values()))
        snap["doc_states"], snap["viewer_states"] = dict(docs), dict(views)
        snap["gc"] = next((v for _, v in gcs if v), None)
        return snap

    @r.post("/api/debug/kill")
    async def kill(req: KillRequest):
        if not ALLOW_DEBUG or doc_local is not None:
            return _err(400, "只有 cluster 模式且 ALLOW_DEBUG=1 能 kill")
        node = cluster.doc_node(req.node_id)
        if not node:
            return _err(404, "unknown doc node")
        import httpx
        async with httpx.AsyncClient(timeout=3) as c:
            resp = await c.post(f"{node['http']}/debug/exit", params={"mode": req.mode})
        return {"requested": req.node_id, "mode": req.mode, "response": resp.json()}

    @r.post("/api/debug/gc")
    async def run_gc():
        if gc_local is None:
            return _err(400, "GC 由獨立的 gc-worker 執行（cluster 模式）")
        return await gc_local.run_once()

    @r.get("/health")
    def health():
        return {"status": "ok", "role": "gateway", "node_id": gw.node_id}

    @r.get("/")
    def index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    return r


# ---------------------------------------------------------------- doc server
def doc_router(ds) -> APIRouter:
    r = APIRouter()

    @r.websocket("/internal/ws")
    async def internal(ws: WebSocket):
        q = ws.query_params
        await ws.accept()
        await ds.serve(ws, q["doc_id"], q["user_id"], q.get("name", q["user_id"]), q["client_id"], q.get("mode", "edit"))

    @r.get("/internal/docs/{doc_id}/content")
    async def content(doc_id: str):
        if not ds.is_owner(doc_id):
            return _err(409, "not owner")
        c = await ds.content(doc_id)
        return c or _err(404, "not found")

    @r.get("/debug/state")
    def state():
        return ds.state()

    @r.post("/debug/exit")
    async def exit_(mode: str = "graceful"):
        if not ALLOW_DEBUG:
            return _err(404, "ALLOW_DEBUG=0")

        async def later():
            await asyncio.sleep(0.2)
            if mode == "graceful":
                await ds.shutdown()
            os._exit(0 if mode == "graceful" else 1)
        asyncio.create_task(later())
        return {"node_id": ds.node_id, "mode": mode, "exiting": True}

    @r.get("/health")
    def health():
        return {"status": "ok", "role": "doc", "node_id": ds.node_id, "docs": len(ds.docs)}

    return r


# ---------------------------------------------------------------- viewer
def viewer_router(vn, standalone=True) -> APIRouter:
    r = APIRouter()

    @r.get("/view/{doc_id}/events")
    async def events(doc_id: str, resume_seq: int | None = None):
        if not re.match(r"^d_[0-9a-f]{12}$", doc_id):
            return _err(422, "bad doc_id")
        if not await run_db(store.get_doc, doc_id):
            return _err(404, "not found")
        return StreamingResponse(vn.stream(doc_id, resume_seq), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    if standalone:
        @r.get("/debug/state")
        def state():
            return vn.state()

        @r.get("/health")
        def health():
            return {"status": "ok", "role": "viewer", "node_id": vn.node_id}

    return r
