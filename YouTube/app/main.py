"""組裝：同一個 image，ROLE 決定這個 process 扮演什麼。

  api      Video Service（上傳 presign / multipart、metadata、觀看數 flush）—— stateless，ALB 後面任意加
  trigger  物件儲存事件 → 啟動 Temporal workflow（MinIO webhook / AWS SQS）
  worker   Temporal worker：跑後處理 DAG 的 activity（ffmpeg）
  all      本機開發：三個角色同一個 process
"""
import asyncio
import time

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .config import MAX_CONCURRENT_ACTIVITIES, NODE_ID, ROLE, SQS_QUEUE_URL, STATIC_DIR, TASK_QUEUE
from .errors import logger, setup_error_handling


def _worker_lifecycle(app: FastAPI, tasks: list):
    from . import activities as A
    from .temporal import client
    from .workflow import ProcessVideo
    state = {"worker": None, "started_at": time.time(), "error": None}

    async def run():
        from temporalio.worker import Worker
        try:
            w = Worker(await client(), task_queue=TASK_QUEUE, workflows=[ProcessVideo], activities=A.ALL,
                       max_concurrent_activities=MAX_CONCURRENT_ACTIVITIES, identity=f"{NODE_ID}",
                       graceful_shutdown_timeout=__import__("datetime").timedelta(seconds=5))
            state["worker"] = w
            logger.info("temporal worker %s polling %s（max %d activities）", NODE_ID, TASK_QUEUE,
                        MAX_CONCURRENT_ACTIVITIES)
            await w.run()
        except Exception as e:  # noqa: BLE001
            state["error"] = str(e)
            logger.error("worker stopped: %s", e)

    def worker_state():
        return {"node_id": NODE_ID, "role": "worker", "running": sorted(A.RUNNING),
                "max_concurrent": MAX_CONCURRENT_ACTIVITIES, "uptime_s": int(time.time() - state["started_at"]),
                "error": state["error"]}

    @app.on_event("startup")
    async def _start():
        tasks.append(asyncio.create_task(run()))

    @app.on_event("shutdown")
    async def _stop():
        if state["worker"]:
            await state["worker"].shutdown()

    return worker_state


def create_app() -> FastAPI:
    app = FastAPI(title=f"Tube ({ROLE}:{NODE_ID})")
    setup_error_handling(app)
    tasks: list = []
    from . import routes

    if ROLE in ("api", "all"):
        from . import cache
        from .store import run_db, store
        app.include_router(routes.api_router())

        @app.on_event("startup")
        async def _flusher():
            async def add(vid, n):
                await run_db(store.add_views, vid, n)
            tasks.append(asyncio.create_task(cache.flush_views_forever(add)))

    if ROLE in ("trigger", "all"):
        from . import trigger
        tr = routes.trigger_router()
        if ROLE == "all":
            tr.routes = [rt for rt in tr.routes if getattr(rt, "path", "") not in ("/health",)]
        app.include_router(tr)
        if SQS_QUEUE_URL:
            @app.on_event("startup")
            async def _sqs():
                tasks.append(asyncio.create_task(trigger.sqs_loop()))

    if ROLE in ("worker", "all"):
        ws = _worker_lifecycle(app, tasks)
        if ROLE == "worker":
            app.include_router(routes.worker_router(ws))

    if ROLE not in ("api", "trigger", "worker", "all"):
        raise RuntimeError(f"unknown ROLE={ROLE!r}")

    @app.on_event("startup")
    async def _log():
        logger.info("startup: role=%s node=%s", ROLE, NODE_ID)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


app = create_app()
