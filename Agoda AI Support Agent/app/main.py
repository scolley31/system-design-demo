"""組裝：同一個 image，ROLE 決定這個 process 扮演什麼。

  api        Chat Service（WebSocket 串流、POST /v1/chat、退款確認、前端）—— stateless，ALB 後面任意加
  retrieval  Retrieval Service（hybrid search + Wiki）—— stateless，索引從 Postgres 載入
  booking    Booking / Refund Service（Policy Engine、propose / confirm、audit）
  ingest     Ingestion worker（Redis Stream / SQS → 切段 → embedding → 寫 pgvector）
  all        本機開發：全部角色同一個 process
"""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import db
from .config import NODE_ID, ROLE, STATIC_DIR
from .errors import logger, setup_error_handling

ROLES = {"api", "retrieval", "booking", "ingest", "all"}


def create_app(role: str = ROLE) -> FastAPI:
    if role not in ROLES:
        raise RuntimeError(f"unknown ROLE={role!r}")
    tasks: list[asyncio.Task] = []

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.pool()
        if role in ("ingest", "all"):
            from . import ingest
            tasks.append(asyncio.create_task(ingest.consume_forever()))
        logger.info("startup: role=%s node=%s", role, NODE_ID)
        yield
        for t in tasks:
            t.cancel()
        await db.close()

    app = FastAPI(title=f"Agoda AI Support Agent ({role}:{NODE_ID})", lifespan=lifespan)
    setup_error_handling(app)
    from . import routes
    app.include_router(routes.health_router(role))
    if role in ("api", "all"):
        app.include_router(routes.api_router())
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    if role in ("retrieval", "all"):
        app.include_router(routes.retrieval_router())
    if role in ("booking", "all"):
        app.include_router(routes.booking_router())
    if role in ("ingest", "all"):
        app.include_router(routes.ingest_router())
    return app


app = create_app()
