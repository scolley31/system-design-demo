"""組裝：同一個 image，ROLE 決定這個 process 扮演什麼（all / gateway / doc / viewer / gc）。"""
import asyncio
import os
import signal

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .config import (ADVERTISE_HTTP, ADVERTISE_WS, GC_INTERVAL_S, NODE_ID, PUBLIC_PATH, RETAIN_OPS, ROLE,
                     STATIC_DIR)
from .errors import logger, setup_error_handling
from .registry import Cluster, ClusterView, EtcdMember, etcd_client, static_cluster
from .store import connect_store


REQUIRED = {   # cluster 角色缺後端設定就直接啟動失敗，不要默默退回 SQLite / 記憶體 registry / 行程內 bus
    "gateway": ("ETCD_URL", "CASSANDRA_HOSTS"),
    "doc": ("ETCD_URL", "CASSANDRA_HOSTS", "KAFKA_BOOTSTRAP"),
    "viewer": ("ETCD_URL", "CASSANDRA_HOSTS", "KAFKA_BOOTSTRAP"),
    "gc": ("CASSANDRA_HOSTS",),
}


def _require_backends():
    missing = [k for k in REQUIRED.get(ROLE, ()) if not os.getenv(k)]
    if missing and os.getenv("ALLOW_FALLBACK") != "1":
        raise RuntimeError(f"ROLE={ROLE} 需要 {', '.join(missing)}（本機實驗可設 ALLOW_FALLBACK=1）")


def _handoff_before_uvicorn_exit(doc):
    """uvicorn 收到 SIGTERM 會先關掉所有 WebSocket、之後才跑 lifespan shutdown → client 收不到 moved，
    且 lease 還沒 revoke，立刻重連會被導回這台。所以先攔下 SIGTERM：revoke + snapshot + moved，再交給 uvicorn。"""
    prev = signal.getsignal(signal.SIGTERM)
    if not callable(prev):
        return
    loop = asyncio.get_running_loop()

    def handler(sig, frame):
        async def go():
            try:
                await asyncio.wait_for(doc.shutdown(), 10)
            except Exception as e:  # noqa: BLE001
                logger.warning("handoff on SIGTERM failed: %s", e)
            await asyncio.sleep(0.2)                       # 讓 moved frame 經 gateway 送到 client
            prev(sig, frame)
        loop.call_soon_threadsafe(lambda: loop.create_task(go()))
    signal.signal(signal.SIGTERM, handler)


def create_app() -> FastAPI:
    _require_backends()
    app = FastAPI(title=f"Google Docs ({ROLE}:{NODE_ID})")
    setup_error_handling(app)
    info = {"ws": ADVERTISE_WS, "http": ADVERTISE_HTTP, "public": PUBLIC_PATH}
    tasks: list = []

    if ROLE == "all":
        from . import routes
        from .bus import LocalBus
        from .docserver import DocServer
        from .gateway import Gateway
        from .viewer import GcWorker, ViewerNode

        connect_store()
        cluster = static_cluster(NODE_ID, info)
        bus = LocalBus()
        doc = DocServer(NODE_ID, cluster, bus)
        viewer = ViewerNode(NODE_ID, bus)
        gc = GcWorker(GC_INTERVAL_S, RETAIN_OPS)
        gw = Gateway(NODE_ID, cluster, local_doc=doc, local_viewer=viewer)
        app.include_router(routes.gateway_router(gw, cluster, doc_local=doc, viewer_local=viewer, gc_local=gc))
        app.include_router(routes.viewer_router(viewer, standalone=False))

        @app.on_event("startup")
        async def _s():
            viewer.start()
            tasks.append(asyncio.create_task(gc.run_forever()))
            logger.info("startup: role=all node=%s（SQLite / memory registry / memory bus）", NODE_ID)

    elif ROLE == "gateway":
        from . import routes
        from .gateway import Gateway

        connect_store()
        etcd, cluster = etcd_client(), Cluster()
        view = ClusterView(etcd, cluster)
        gw = Gateway(NODE_ID, cluster)
        member = EtcdMember(etcd, "gateway", NODE_ID, info)
        app.include_router(routes.gateway_router(gw, cluster))

        @app.on_event("startup")
        async def _s():
            view.start()
            await member.start()
            logger.info("startup: role=gateway node=%s", NODE_ID)

        @app.on_event("shutdown")
        async def _d():
            await member.revoke()

    elif ROLE == "doc":
        from . import routes
        from .bus import build_bus
        from .docserver import DocServer

        connect_store()
        etcd, cluster = etcd_client(), Cluster()
        view = ClusterView(etcd, cluster)
        bus = build_bus()
        member = EtcdMember(etcd, "doc", NODE_ID, info)
        doc = DocServer(NODE_ID, cluster, bus, member=member)
        app.include_router(routes.doc_router(doc))

        @app.on_event("startup")
        async def _s():
            await bus.start()
            view.start()
            await member.start()
            _handoff_before_uvicorn_exit(doc)
            logger.info("startup: role=doc node=%s advertise=%s", NODE_ID, ADVERTISE_WS)

        @app.on_event("shutdown")
        async def _d():
            await doc.shutdown()   # SIGTERM → revoke lease → snapshot + 把 client 送到新 owner
            await bus.stop()

    elif ROLE == "viewer":
        from . import routes
        from .bus import build_bus
        from .viewer import ViewerNode

        connect_store()
        etcd = etcd_client()
        bus = build_bus()
        viewer = ViewerNode(NODE_ID, bus)
        member = EtcdMember(etcd, "viewer", NODE_ID, info)
        app.include_router(routes.viewer_router(viewer))

        @app.on_event("startup")
        async def _s():
            viewer.start()
            await member.start()
            logger.info("startup: role=viewer node=%s public=%s", NODE_ID, PUBLIC_PATH)

        @app.on_event("shutdown")
        async def _d():
            await member.revoke()

    elif ROLE == "gc":
        from .viewer import GcWorker

        connect_store()
        etcd = etcd_client()
        gc = GcWorker(GC_INTERVAL_S, RETAIN_OPS)
        member = EtcdMember(etcd, "gc", NODE_ID, info) if etcd else None

        @app.get("/debug/state")
        def state():
            return {"node_id": NODE_ID, "last_run": gc.last_run, "stats": dict(gc.stats)}

        @app.get("/health")
        def health():
            return {"status": "ok", "role": "gc"}

        @app.on_event("startup")
        async def _s():
            tasks.append(asyncio.create_task(gc.run_forever()))
            if member:
                await member.start()
            logger.info("startup: role=gc every %ss retain %d ops", GC_INTERVAL_S, RETAIN_OPS)
    else:
        raise RuntimeError(f"unknown ROLE={ROLE!r}")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


app = create_app()
