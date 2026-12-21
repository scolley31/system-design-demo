"""Postgres（pgvector）連線池、建表、種子資料。"""
import json
from datetime import date

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import DATABASE_URL, EMBED_DIM, ROOT
from .errors import logger

_pool: AsyncConnectionPool | None = None


async def pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        _pool = AsyncConnectionPool(DATABASE_URL, min_size=1, max_size=10, open=False,
                                    kwargs={"row_factory": dict_row, "autocommit": True})
        await _pool.open(wait=True, timeout=30)
    return _pool


async def close():
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def fetch(sql: str, *args) -> list[dict]:
    async with (await pool()).connection() as c:
        cur = await c.execute(sql, args)
        return await cur.fetchall() if cur.description else []


async def fetchone(sql: str, *args) -> dict | None:
    rows = await fetch(sql, *args)
    return rows[0] if rows else None


async def execute(sql: str, *args) -> None:
    async with (await pool()).connection() as c:
        await c.execute(sql, args)


async def migrate():
    sql = (ROOT / "app" / "schema.sql").read_text().replace("{dim}", str(EMBED_DIM))
    async with (await pool()).connection() as c:
        # 多個 process 同時啟動時只讓一個建表
        await c.execute("SELECT pg_advisory_lock(42)")
        try:
            await c.execute(sql)
            row = await (await c.execute(
                "SELECT atttypmod FROM pg_attribute WHERE attrelid = 'kb_chunks'::regclass AND attname = 'embedding'")).fetchone()
            if row and row["atttypmod"] != EMBED_DIM:
                raise RuntimeError(f"kb_chunks.embedding 是 vector({row['atttypmod']})，但 EMBED_DIM={EMBED_DIM}；"
                                   "換 embedding 模型要重建知識庫：python -m app.tools.reset --kb")
        finally:
            await c.execute("SELECT pg_advisory_unlock(42)")
    logger.info("schema ready (vector dim %d)", EMBED_DIM)


async def seed(reset: bool = False):
    """種子資料（全部是虛構的：沒有任何真實 Agoda 資料）。reset=True → 訂單、退款、案件回到初始狀態。"""
    hotels = json.loads((ROOT / "seed" / "hotels.json").read_text())
    bookings = json.loads((ROOT / "seed" / "bookings.json").read_text())
    async with (await pool()).connection() as c:
        async with c.transaction():
            if reset:
                await c.execute("TRUNCATE payments, refunds, tickets, audit_log")
                await c.execute("ALTER SEQUENCE refund_seq RESTART")
                await c.execute("ALTER SEQUENCE ticket_seq RESTART WITH 101")
            for h in hotels:
                await c.execute(
                    """INSERT INTO hotels (id, name, city, price, free_cancel_days, late_refund_pct, aliases)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, city=EXCLUDED.city, price=EXCLUDED.price,
                         free_cancel_days=EXCLUDED.free_cancel_days, late_refund_pct=EXCLUDED.late_refund_pct,
                         aliases=EXCLUDED.aliases""",
                    (h["id"], h["name"], h["city"], h["price"], h["free_cancel_days"], h["late_refund_pct"],
                     json.dumps(h.get("aliases", []), ensure_ascii=False)))
            for b in bookings:
                await c.execute(
                    f"""INSERT INTO bookings (id, user_id, hotel_id, check_in, nights, total, plan, status, paid_with)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (id) DO {"UPDATE SET status=EXCLUDED.status" if reset else "NOTHING"}""",
                    (b["id"], b["user"], b["hotel_id"], date.fromisoformat(b["check_in"]), b["nights"], b["total"],
                     b["plan"], b["status"], b["paid_with"]))
    logger.info("seed ready (reset=%s)", reset)
