"""Ingestion worker：知識庫檔案的事件 → 切段 → embedding → write-then-delete。

  本地 / compose：管理 API 把 Markdown 寫進 KB_DIR（或 MinIO）→ XADD 到 Redis Stream kb-events
  AWS：         S3 PutObject / DeleteObject → EventBridge → SQS → 這個 worker

write-then-delete：新版本的段落整批寫進去之後，同一個 transaction 裡才刪掉舊版本，
查詢永遠看得到一份完整的文件（不會有「刪了舊的、新的還沒寫完」的空窗）。
內容 hash 沒變的段落直接沿用舊 embedding，不重算（省 embedding 成本）。
"""
import asyncio
import hashlib
import json
import time

import redis.asyncio as aioredis

from . import db
from .config import (AWS_REGION, KB_BUCKET, KB_DIR, KB_QUEUE, KB_STORE, KB_STREAM, NODE_ID, REDIS_URL, S3_ENDPOINT,
                     SQS_QUEUE_URL)
from .embed import embed, to_pg
from .errors import logger
from .kbparse import parse_doc, parse_wiki

STATE = {"processed": 0, "skipped_embeddings": 0, "embedded": 0, "last": [], "errors": 0}
_redis = None


def r() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis


# ---------- 物件儲存 ----------
_s3_client = None


def _s3():
    global _s3_client
    if _s3_client is None:
        import boto3
        from botocore.config import Config
        # MinIO / 本地 S3：path-style（http://minio:9000/bucket/key）
        cfg = Config(s3={"addressing_style": "path"}) if S3_ENDPOINT else None
        _s3_client = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name=AWS_REGION, config=cfg)
    return _s3_client


def ensure_bucket():
    s3 = _s3()
    try:
        s3.head_bucket(Bucket=KB_BUCKET)
    except Exception:  # noqa: BLE001
        s3.create_bucket(Bucket=KB_BUCKET)


def read_object(name: str) -> str | None:
    if KB_STORE == "fs":
        p = KB_DIR / name
        return p.read_text() if p.exists() else None
    try:
        return _s3().get_object(Bucket=KB_BUCKET, Key=name)["Body"].read().decode()
    except Exception as e:  # noqa: BLE001
        if "NoSuchKey" in str(e):
            return None
        raise


def write_object(name: str, text: str):
    if KB_STORE == "fs":
        p = KB_DIR / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    else:
        _s3().put_object(Bucket=KB_BUCKET, Key=name, Body=text.encode(), ContentType="text/markdown")


def list_objects() -> list[str]:
    if KB_STORE == "fs":
        return sorted(str(p.relative_to(KB_DIR)) for p in KB_DIR.rglob("*.md"))
    out, token = [], None
    while True:
        kw = {"Bucket": KB_BUCKET, **({"ContinuationToken": token} if token else {})}
        page = _s3().list_objects_v2(**kw)
        out += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".md")]
        if not page.get("IsTruncated"):
            return out
        token = page["NextContinuationToken"]


# ---------- 寫入 ----------
async def bump_version():
    try:
        await r().incr("kb:version")
    except Exception as e:  # noqa: BLE001
        logger.warning("kb:version bump failed (retrieval 會在 30s 內自己重載): %s", e)


async def ingest_wiki(name: str, text: str | None):
    if text is None:
        await db.execute("DELETE FROM kb_wiki WHERE id = %s", "wiki:" + name.split("/")[-1].removesuffix(".md"))
        return {"doc": name, "deleted": True}
    c = parse_wiki(text)
    await db.execute("""INSERT INTO kb_wiki (id, title, keywords, summary, evidence) VALUES (%s,%s,%s,%s,%s)
                        ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title, keywords=EXCLUDED.keywords,
                          summary=EXCLUDED.summary, evidence=EXCLUDED.evidence, updated_at=now()""",
                     c["id"], c["title"], c["keywords"], c["summary"], json.dumps(c["evidence"]))
    return {"doc": name, "wiki": c["id"]}


async def ingest_doc(name: str) -> dict:
    t0 = time.perf_counter()
    text = await asyncio.to_thread(read_object, name)
    if name.startswith("wiki/"):
        res = await ingest_wiki(name, text)
        await bump_version()
        return res
    pool = await db.pool()
    if text is None:
        async with pool.connection() as c:
            async with c.transaction():
                await c.execute("DELETE FROM kb_chunks WHERE doc = %s", (name,))
                await c.execute("DELETE FROM kb_documents WHERE name = %s", (name,))
        await bump_version()
        return {"doc": name, "deleted": True}

    sections = parse_doc(name, text)
    old = {row["content_hash"]: row["embedding"] for row in await db.fetch(
        "SELECT content_hash, embedding::text AS embedding FROM kb_chunks WHERE doc = %s", name)}
    need = [s for s in sections if s["content_hash"] not in old]
    vecs = embed([s["title"] + "\n" + s["content"] for s in need]) if need else []
    fresh = {s["content_hash"]: to_pg(v) for s, v in zip(need, vecs)}
    STATE["embedded"] += len(need)
    STATE["skipped_embeddings"] += len(sections) - len(need)

    async with pool.connection() as c:
        async with c.transaction():
            cur = await c.execute("SELECT version FROM kb_documents WHERE name = %s FOR UPDATE", (name,))
            row = await cur.fetchone()
            version = (row["version"] if row else 0) + 1
            for s in sections:                                       # 1. write：新版本
                await c.execute(
                    """INSERT INTO kb_chunks (id, version, doc, title, path, type, hotel_id, policy_type, content,
                                              content_hash, embedding)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)""",
                    (s["id"], version, name, s["title"], json.dumps(s["path"], ensure_ascii=False), s["type"],
                     s["hotel_id"], s["policy_type"], s["content"], s["content_hash"],
                     fresh.get(s["content_hash"]) or old[s["content_hash"]]))
            await c.execute("DELETE FROM kb_chunks WHERE doc = %s AND version < %s", (name, version))  # 2. delete：舊版本
            await c.execute("""INSERT INTO kb_documents (name, version, content_hash, sections) VALUES (%s,%s,%s,%s)
                               ON CONFLICT (name) DO UPDATE SET version=EXCLUDED.version,
                                 content_hash=EXCLUDED.content_hash, sections=EXCLUDED.sections, updated_at=now()""",
                            (name, version, hashlib.sha256(text.encode()).hexdigest(), len(sections)))
    await bump_version()
    res = {"doc": name, "version": version, "sections": len(sections), "embedded": len(need),
           "reused": len(sections) - len(need), "ms": round((time.perf_counter() - t0) * 1000)}
    logger.info("ingested %s", res)
    return res


async def ingest_all() -> list[dict]:
    out = []
    for name in await asyncio.to_thread(list_objects):
        out.append(await ingest_doc(name))
    return out


# ---------- 事件來源 ----------
async def enqueue(name: str, event: str = "put"):
    """本地模式：模擬 S3 → EventBridge → SQS。AWS 上由 S3 自己發事件，不會呼叫這裡。"""
    await r().xadd(KB_STREAM, {"key": name, "event": event, "at": str(time.time())}, maxlen=10000)


def _record(res):
    STATE["processed"] += 1
    STATE["last"] = ([res] + STATE["last"])[:10]


async def redis_loop():
    group = "ingest"
    # XREADGROUP 會 block 5 秒：這條連線的 socket timeout 要比它長
    rs = aioredis.from_url(REDIS_URL, decode_responses=True, socket_timeout=30)
    try:
        await rs.xgroup_create(KB_STREAM, group, id="0", mkstream=True)
    except Exception as e:  # noqa: BLE001
        if "BUSYGROUP" not in str(e):
            raise
    logger.info("ingest consumer %s reading stream %s", NODE_ID, KB_STREAM)
    while True:
        try:
            # 先撿回自己之前沒 ack 的（上次處理到一半當機），再讀新的
            for start in ("0", ">"):
                resp = await rs.xreadgroup(group, NODE_ID, {KB_STREAM: start}, count=10,
                                            block=None if start == "0" else 5000)
                for _, msgs in resp or []:
                    for mid, f in msgs:
                        try:
                            _record(await ingest_doc(f["key"]))
                        except Exception as e:  # noqa: BLE001
                            STATE["errors"] += 1
                            logger.exception("ingest %s failed: %s", f.get("key"), e)
                            continue        # 不 ack → 下一輪重試
                        await rs.xack(KB_STREAM, group, mid)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("redis stream error: %s", e)
            await asyncio.sleep(2)


async def sqs_loop():
    import boto3
    sqs = boto3.client("sqs", region_name=AWS_REGION)
    logger.info("ingest consumer %s polling SQS", NODE_ID)
    while True:
        resp = await asyncio.to_thread(sqs.receive_message, QueueUrl=SQS_QUEUE_URL, MaxNumberOfMessages=10,
                                       WaitTimeSeconds=20, VisibilityTimeout=120)
        for m in resp.get("Messages", []):
            try:
                body = json.loads(m["Body"])
                # EventBridge 的 S3 事件：detail-type = "Object Created" / "Object Deleted"
                key = body["detail"]["object"]["key"]
                _record(await ingest_doc(key))
            except Exception as e:  # noqa: BLE001
                STATE["errors"] += 1
                logger.exception("sqs message failed（visibility timeout 後重試，超過次數進 DLQ）: %s", e)
                continue
            await asyncio.to_thread(sqs.delete_message, QueueUrl=SQS_QUEUE_URL, ReceiptHandle=m["ReceiptHandle"])


async def consume_forever():
    await (sqs_loop() if KB_QUEUE == "sqs" else redis_loop())
