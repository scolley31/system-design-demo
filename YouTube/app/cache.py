"""Redis：metadata cache-aside + 觀看數（PDF 深入探討 3：hot videos → DB 前面加 cache 擋 hot key）。

- GET /videos/:id：先查 Redis；miss → DynamoDB → 回填（TTL CACHE_TTL_S）。狀態改變（READY / FAILED）時主動刪 key。
- 觀看數：每次播放 INCR views:pending:{id}（Redis 單執行緒、極快）；api 每 VIEW_FLUSH_S 秒用 GETDEL
  原子地「取走」累積量、一次 ADD 進 DynamoDB → 熱門影片每秒上萬次播放也只變成每 5 秒一次 DB 寫入。
  多台 api 同時 flush 也不會重複加（GETDEL 只有一台拿得到值）。代價：DB 裡的數字最多落後幾秒（可用性 > 一致性）。
- Redis 掛掉：讀直接打 DB、觀看數那幾秒的 INCR 遺失 —— 不影響播放（降級而非失敗）。
"""
import asyncio
import json

from .config import CACHE_TTL_S, REDIS_URL, VIEW_FLUSH_S
from .errors import logger

_r = None


def redis():
    global _r
    if _r is None and REDIS_URL:
        import redis.asyncio as aioredis
        _r = aioredis.from_url(REDIS_URL, decode_responses=True, socket_timeout=1, socket_connect_timeout=1)
    return _r


def _k(video_id: str) -> str:
    return f"video:{video_id}"


async def get_meta(video_id: str, loader):
    """回傳 (meta, 'hit' | 'miss' | 'off')。"""
    r = redis()
    if r is None:
        return await loader(), "off"
    try:
        raw = await r.get(_k(video_id))
        if raw is not None:
            await r.incr("stats:cache:hit")
            return json.loads(raw), "hit"
    except Exception as e:  # noqa: BLE001
        logger.warning("redis get failed (fallback to DB): %s", e)
        return await loader(), "off"
    meta = await loader()
    try:
        await r.incr("stats:cache:miss")
        if meta is not None:
            # 還在處理中的影片 TTL 短一點（狀態會變）；READY 之後內容基本不變
            ttl = CACHE_TTL_S if meta.get("status") == "READY" else 3
            await r.set(_k(video_id), json.dumps(meta), ex=ttl)
    except Exception:  # noqa: BLE001
        pass
    return meta, "miss"


async def invalidate(video_id: str) -> None:
    r = redis()
    if r is not None:
        try:
            await r.delete(_k(video_id))
        except Exception:  # noqa: BLE001
            pass


# 顯示用的累計觀看數 views:total:{id}：只會往上加（flush 不碰它）。
# 不能用「快取的 metadata.views + 待寫回量」來顯示：flush 把待寫回量搬進 DB 後，快取裡的 views 還是舊的 →
# 顯示的數字會倒退一整批（k6 hot 場景抓到）。
_INCR_IF_EXISTS = "if redis.call('EXISTS', KEYS[1]) == 1 then return redis.call('INCR', KEYS[1]) end return false"
TOTAL_TTL_S = 86400


async def incr_view(video_id: str) -> bool:
    r = redis()
    if r is None:
        return False
    try:
        p = r.pipeline(transaction=True)
        p.incr(f"views:pending:{video_id}")
        p.sadd("views:dirty", video_id)
        p.eval(_INCR_IF_EXISTS, 1, f"views:total:{video_id}")
        await p.execute()
        return True
    except Exception:  # noqa: BLE001
        return False


async def display_views(video_id: str, load_db_views) -> int | None:
    """累計觀看數。第一次（或過期後）用 DB 的值 + 待寫回量初始化（SET NX），之後只靠 INCR 往上加。"""
    r = redis()
    if r is None:
        return None
    try:
        v = await r.get(f"views:total:{video_id}")
        if v is not None:
            return int(v)
        db = await load_db_views()
        pend = int(await r.get(f"views:pending:{video_id}") or 0)
        await r.set(f"views:total:{video_id}", db + pend, nx=True, ex=TOTAL_TTL_S)
        return int(await r.get(f"views:total:{video_id}") or db + pend)
    except Exception:  # noqa: BLE001
        return None


async def display_views_many(ids: list[str]) -> dict[str, int]:
    """首頁用：只取已初始化的累計值（沒有的就用 metadata.views + 待寫回量，見 routes.feed）。"""
    r = redis()
    if r is None or not ids:
        return {}
    try:
        vals = await r.mget([f"views:total:{i}" for i in ids])
        return {i: int(v) for i, v in zip(ids, vals) if v is not None}
    except Exception:  # noqa: BLE001
        return {}


async def pending_views(ids: list[str]) -> dict[str, int]:
    r = redis()
    if r is None or not ids:
        return {}
    try:
        vals = await r.mget([f"views:pending:{i}" for i in ids])
        return {i: int(v) for i, v in zip(ids, vals) if v}
    except Exception:  # noqa: BLE001
        return {}


async def flush_views_once(add_views) -> int:
    """把累積的觀看數寫回 DB。add_views(video_id, n) 是 async。回傳寫了幾支影片。"""
    r = redis()
    if r is None:
        return 0
    n = 0
    for vid in await r.smembers("views:dirty"):
        await r.srem("views:dirty", vid)
        cnt = await r.getdel(f"views:pending:{vid}")
        if not cnt or int(cnt) <= 0:
            continue
        try:
            await add_views(vid, int(cnt))
            n += 1
        except Exception as e:  # noqa: BLE001 —— 寫失敗：把數字還回去，下一輪再試
            await r.incrby(f"views:pending:{vid}", int(cnt))
            await r.sadd("views:dirty", vid)
            logger.warning("view flush failed %s: %s", vid, e)
    if n:
        await r.incrby("stats:views:flushed_videos", n)
    return n


async def flush_views_forever(add_views):
    while True:
        try:
            await flush_views_once(add_views)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("view flusher error: %s", e)
        await asyncio.sleep(VIEW_FLUSH_S)


async def stats() -> dict:
    r = redis()
    if r is None:
        return {"backend": "none"}
    try:
        hit, miss, fl = await r.mget("stats:cache:hit", "stats:cache:miss", "stats:views:flushed_videos")
        hit, miss = int(hit or 0), int(miss or 0)
        return {"backend": "redis", "hit": hit, "miss": miss,
                "hit_ratio": round(hit / (hit + miss), 3) if hit + miss else None,
                "views_pending_videos": await r.scard("views:dirty"), "flushes": int(fl or 0)}
    except Exception as e:  # noqa: BLE001
        return {"backend": "redis", "error": str(e)}
