"""HTTP 端點。Video Service 是 stateless（PDF 深入探討 3）：狀態都在 DynamoDB / S3 / Redis / Temporal。"""
import asyncio
import os
import re
import uuid

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import cache
from .auth import get_current_user
from .blob import MEDIA_BUCKET, blob, plan_parts
from .config import ALLOW_DEBUG, CDN_BASE, NODE_ID, STATIC_DIR, TEMPORAL_UI_URL, TRIGGER_TOKEN, WORKER_URLS, public_meta
from .store import StatusConflict, now_ms, run_db, store

VID = re.compile(r"^v_[0-9a-f]{12}$")


def _err(code, msg, **extra):
    return JSONResponse(status_code=code, content={"detail": msg, **extra})


class CreateVideo(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    filename: str = Field(default="video.mp4", max_length=255)
    size: int = Field(gt=0)
    content_type: str = Field(default="video/mp4", max_length=100)


class PresignReq(BaseModel):
    part_numbers: list[int] = Field(min_length=1, max_length=100)


class PartDone(BaseModel):
    part_number: int = Field(ge=1, le=10000)
    etag: str = Field(min_length=1, max_length=100)
    size: int = Field(ge=0)


class PartsDone(BaseModel):
    parts: list[PartDone] = Field(min_length=1, max_length=100)


def public_view(v: dict) -> dict:
    """給播放器 / 首頁的 metadata（不含上傳內部資訊）。manifest / 縮圖走 CDN 路徑。"""
    vid = v["video_id"]
    ready = v.get("status") == "READY"
    return {
        "video_id": vid, "title": v.get("title"), "description": v.get("description", ""),
        "uploader": v.get("uploader"), "status": v.get("status"), "created_at": v.get("created_at"),
        "duration": v.get("duration"), "width": v.get("width"), "height": v.get("height"),
        "renditions": v.get("renditions", []), "views": v.get("views", 0), "size": v.get("size"),
        "manifest_url": f"{CDN_BASE}/{vid}/master.m3u8" if ready else None,
        "thumb_url": f"{CDN_BASE}/{vid}/thumb.jpg" if ready else None,
        "processing_ms": v.get("processing_ms"), "error": v.get("error"), "ready_at": v.get("ready_at"),
    }


async def _video(video_id: str) -> dict | None:
    if not VID.match(video_id):
        return None
    return await run_db(store.get_video, video_id)


# ======================================================================== Video Service（api）
def api_router() -> APIRouter:
    r = APIRouter()

    # ---------------------------------------------------- 上傳：建立（CreateMultipartUpload）
    @r.post("/v1/videos")
    async def create(req: CreateVideo, user: str = Depends(get_current_user)):
        try:
            part_size, total = plan_parts(req.size)
        except ValueError as e:
            return _err(422, str(e))
        if not req.content_type.startswith("video/"):
            return _err(422, "content_type must be video/*")
        vid = "v_" + uuid.uuid4().hex[:12]
        upload_id = await run_db(blob().create_multipart, vid, req.content_type)   # 這一步打 S3
        await run_db(store.create_video, {
            "video_id": vid, "title": req.title.strip(), "description": req.description, "uploader": user,
            "status": "UPLOADING", "created_at": now_ms(), "filename": req.filename, "size": req.size,
            "content_type": req.content_type, "upload_id": upload_id, "part_size": part_size,
            "total_parts": total, "views": 0})
        return {"video_id": vid, "upload_id": upload_id, "part_size": part_size, "total_parts": total}

    # ---------------------------------------------------- 上傳：presign（本地計算，不打 S3）
    @r.post("/v1/videos/{video_id}/parts/presign")
    async def presign(video_id: str, req: PresignReq, user: str = Depends(get_current_user)):
        v = await _video(video_id)
        if not v:
            return _err(404, "not found")
        if v.get("status") != "UPLOADING":
            return _err(409, "upload already completed", status=v.get("status"))
        bad = [n for n in req.part_numbers if not 1 <= n <= v["total_parts"]]
        if bad:
            return _err(422, f"part out of range: {bad[:5]}")
        b = blob()
        return {"urls": {n: b.presign_part(video_id, v["upload_id"], n) for n in req.part_numbers}}

    # ---------------------------------------------------- 上傳：client 回報 ETag → ListParts 比對 → 記錄 chunk 狀態
    @r.post("/v1/videos/{video_id}/parts")
    async def parts_done(video_id: str, req: PartsDone, user: str = Depends(get_current_user)):
        v = await _video(video_id)
        if not v:
            return _err(404, "not found")
        if v.get("status") != "UPLOADING":
            return _err(409, "upload already completed", status=v.get("status"))
        s3_parts = await run_db(blob().list_parts, video_id, v["upload_id"])     # PDF 3.d.i：ListParts 比對 ETag
        verified, rejected = [], []
        for p in req.parts:
            sp = s3_parts.get(p.part_number)
            etag = p.etag.strip('"')
            if sp and sp["etag"] == etag:
                await run_db(store.put_part, video_id, p.part_number, etag, sp["size"])
                verified.append(p.part_number)
            else:
                rejected.append({"part_number": p.part_number, "s3_etag": sp["etag"] if sp else None})
        return {"verified": verified, "rejected": rejected}

    # ---------------------------------------------------- 上傳：續傳時查哪些 chunk 已完成
    @r.get("/v1/videos/{video_id}/upload")
    async def upload_state(video_id: str):
        v = await _video(video_id)
        if not v:
            return _err(404, "not found")
        done = await run_db(store.list_parts, video_id) if v.get("status") == "UPLOADING" else {}
        return {"video_id": video_id, "status": v.get("status"), "size": v.get("size"), "filename": v.get("filename"),
                "part_size": v.get("part_size"), "total_parts": v.get("total_parts"),
                "done": sorted(done), "done_bytes": sum(p["size"] for p in done.values())}

    # ---------------------------------------------------- 上傳：CompleteMultipartUpload
    @r.post("/v1/videos/{video_id}/complete")
    async def complete(video_id: str, user: str = Depends(get_current_user)):
        v = await _video(video_id)
        if not v:
            return _err(404, "not found")
        if v.get("status") != "UPLOADING":
            return {"video_id": video_id, "status": v.get("status"), "already": True}
        recorded = await run_db(store.list_parts, video_id)
        missing = [n for n in range(1, v["total_parts"] + 1) if n not in recorded]
        if missing:
            return _err(409, "parts missing", missing=missing[:50], missing_count=len(missing))
        size = sum(p["size"] for p in recorded.values())
        if size != v["size"]:
            return _err(409, f"size mismatch: parts {size} != declared {v['size']}")
        etag = await run_db(blob().complete_multipart, video_id, v["upload_id"],
                            {n: p["etag"] for n, p in recorded.items()})
        try:
            v = await run_db(store.update_video, video_id, expect_status=["UPLOADING"], status="UPLOADED",
                             uploaded_at=now_ms(), source_etag=etag)
        except StatusConflict:
            v = await run_db(store.get_video, video_id)   # 事件比這裡快：trigger 已經把狀態推進了
        await cache.invalidate(video_id)
        # 這裡「不」啟動處理：S3 / MinIO 的 ObjectCreated 事件會觸發 trigger（解耦）
        return {"video_id": video_id, "status": v.get("status"), "etag": etag}

    @r.post("/v1/videos/{video_id}/abort")
    async def abort(video_id: str, user: str = Depends(get_current_user)):
        v = await _video(video_id)
        if not v or v.get("status") != "UPLOADING":
            return _err(409, "not uploading")
        await run_db(blob().abort_multipart, video_id, v["upload_id"])
        await run_db(store.update_video, video_id, status="ABORTED", updated_at=now_ms())
        return {"video_id": video_id, "status": "ABORTED"}

    # ---------------------------------------------------- 觀看：metadata（cache-aside）
    @r.get("/v1/videos/{video_id}")
    async def get_video(video_id: str):
        async def load():
            v = await _video(video_id)
            return public_view(v) if v else None
        meta, how = await cache.get_meta(video_id, load)
        if not meta:
            return _err(404, "not found")

        async def db_views():
            v = await run_db(store.get_video, video_id)
            return int((v or {}).get("views") or 0)
        views = await cache.display_views(video_id, db_views)
        if views is None:                              # 沒有 Redis：metadata 裡的值就是 DB 的值
            views = meta.get("views") or 0
        return {**meta, "views": views, "cache": how, "served_by": NODE_ID}

    @r.get("/v1/videos")
    async def feed(limit: int = 48):
        vids = [public_view(v) for v in await run_db(store.recent_videos, max(1, min(limit, 100)))]
        ids = [v["video_id"] for v in vids]
        totals, pend = await cache.display_views_many(ids), await cache.pending_views(ids)
        for v in vids:                                 # feed 本身就是剛從 DB 讀的 → DB 值 + 待寫回量也不會倒退太多
            v["views"] = totals.get(v["video_id"], (v["views"] or 0) + pend.get(v["video_id"], 0))
        return vids

    @r.post("/v1/videos/{video_id}/view")
    async def view(video_id: str):
        if not VID.match(video_id):
            return _err(404, "not found")
        ok = await cache.incr_view(video_id)
        if not ok:                                   # 沒有 Redis：直接寫 DB（降級）
            await run_db(store.add_views, video_id, 1)
        return {"ok": True}

    # ---------------------------------------------------- 後處理進度（DAG）
    @r.get("/v1/videos/{video_id}/tasks")
    async def tasks(video_id: str):
        v = await _video(video_id)
        if not v:
            return _err(404, "not found")
        ts = await run_db(store.list_tasks, video_id)
        progress = None
        if v.get("status") in ("QUEUED", "PROCESSING"):
            try:
                from .temporal import client
                h = (await client()).get_workflow_handle(video_id)
                progress = await asyncio.wait_for(h.query("progress"), 2)
            except Exception:  # noqa: BLE001
                progress = None
        return {"video_id": video_id, "status": v.get("status"), "tasks": ts, "progress": progress,
                "processing_ms": v.get("processing_ms"), "renditions": v.get("renditions", []),
                "temporal_url": f"{TEMPORAL_UI_URL}/namespaces/default/workflows/{video_id}" if TEMPORAL_UI_URL else None}

    # ---------------------------------------------------- 系統面板
    @r.get("/api/config/meta")
    def meta():
        return {**public_meta(), "served_by": NODE_ID}

    @r.get("/api/system")
    async def system():
        import httpx
        out = {"api": NODE_ID, "cache": await cache.stats()}
        try:
            from .temporal import queue_info
            out["queue"] = await asyncio.wait_for(queue_info(), 3)
        except Exception as e:  # noqa: BLE001
            out["queue"] = {"error": str(e)[:200]}

        async def fetch(u):
            try:
                async with httpx.AsyncClient(timeout=1.5) as c:
                    return (await c.get(f"{u}/debug/state")).json()
            except Exception:  # noqa: BLE001
                return {"url": u, "down": True}
        out["workers"] = await asyncio.gather(*(fetch(u) for u in WORKER_URLS))
        trig = os.getenv("TRIGGER_URL")
        out["trigger"] = await fetch(trig) if trig else None
        return out

    @r.post("/api/debug/kill-worker")
    async def kill_worker(node: str, mode: str = "hard"):
        import httpx
        if not ALLOW_DEBUG:
            return _err(403, "ALLOW_DEBUG=0")
        for u in WORKER_URLS:
            try:
                async with httpx.AsyncClient(timeout=1.5) as c:
                    st = (await c.get(f"{u}/debug/state")).json()
                    if st.get("node_id") == node:
                        return (await c.post(f"{u}/debug/exit", params={"mode": mode})).json()
            except Exception:  # noqa: BLE001
                continue
        return _err(404, "worker not found")

    @r.get("/health")
    def health():
        return {"status": "ok", "role": "api", "node_id": NODE_ID}

    @r.get("/")
    def index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    return r


# ======================================================================== trigger（物件儲存事件 → workflow）
def trigger_router() -> APIRouter:
    from . import trigger
    r = APIRouter()

    @r.post("/internal/s3-events")
    async def s3_events(request: Request, authorization: str | None = Header(default=None)):
        tok = (authorization or "").removeprefix("Bearer ").strip()
        if tok != TRIGGER_TOKEN:
            return _err(401, "bad token")
        body = await request.json()
        return {"results": await trigger.handle_event(body, "webhook")}

    @r.get("/debug/state")
    def state():
        return {"node_id": NODE_ID, "role": "trigger", "stats": dict(trigger.stats), "recent": trigger.recent[-10:]}

    @r.get("/health")
    def health():
        return {"status": "ok", "role": "trigger", "node_id": NODE_ID}

    return r


# ======================================================================== worker（只有 health / debug；工作來自 Temporal）
def worker_router(worker_state) -> APIRouter:
    r = APIRouter()

    @r.get("/debug/state")
    def state():
        return worker_state()

    @r.post("/debug/exit")
    async def exit_(mode: str = "hard"):
        if not ALLOW_DEBUG:
            return _err(403, "ALLOW_DEBUG=0")

        async def later():
            await asyncio.sleep(0.2)
            os._exit(0 if mode == "graceful" else 137)
        asyncio.create_task(later())
        return {"node_id": NODE_ID, "exiting": True, "mode": mode}

    @r.get("/health")
    def health():
        return {"status": "ok", "role": "worker", "node_id": NODE_ID}

    return r


__all__ = ["api_router", "trigger_router", "worker_router", "public_view", "MEDIA_BUCKET"]
