"""Durable event queue（PDF 深入探討 3：edit owner 持久化後把 op 發到 Kafka，viewer cluster 消費）。

技術選型定案：**Kafka API**（compose 用 Redpanda；正式版 MSK）。topic `doc-ops`，key = doc_id
→ 同一份文件的 op 一定在同一個 partition → 消費順序 = edit owner 持久化的順序。
未設 KAFKA_BOOTSTRAP → 行程內 LocalBus（dev 單 process：doc server 與 viewer 在同一個 process）。

好處（PDF）：viewer cluster 掛掉或塞車不影響 edit server（解耦）；viewer 重連可從 offset replay。
本實作的 viewer 另外有自我修復：看到 seq 跳號就從 Cassandra 重載 snapshot + ops，所以 publish 是 best-effort
（Kafka 暫時不可用不會擋住編輯；真相永遠在 operation store）。
"""
import asyncio
import json

from .config import KAFKA_BOOTSTRAP, KAFKA_TOPIC, NODE_ID
from .errors import logger


class LocalBus:
    backend = "memory"

    def __init__(self):
        self._subs: list[asyncio.Queue] = []

    async def start(self):
        pass

    async def publish(self, doc_id: str, msg: dict):
        for q in self._subs:
            q.put_nowait(msg)

    async def consume(self):
        q: asyncio.Queue = asyncio.Queue()
        self._subs.append(q)
        while True:
            yield await q.get()

    async def stop(self):
        pass


class KafkaBus:
    backend = "kafka"

    def __init__(self, bootstrap: str):
        self.bootstrap = bootstrap
        self._producer = None
        self.published = 0
        self.failed = 0

    async def start(self):
        """先等最多 ~30s；還連不上就在背景一直重試（不擋 doc server 開機，也不會永久放棄）。"""
        if await self._connect(attempts=15):
            return
        logger.warning("kafka not reachable yet → keep retrying in background（viewer 期間靠跳號偵測從 DB 補）")
        self._retry_task = asyncio.create_task(self._connect(attempts=None, delay=5))

    async def _connect(self, attempts, delay=2) -> bool:
        from aiokafka import AIOKafkaProducer  # 延遲匯入
        i = 0
        while attempts is None or i < attempts:
            i += 1
            p = AIOKafkaProducer(bootstrap_servers=self.bootstrap, acks="all", enable_idempotence=True, linger_ms=2)
            try:
                await p.start()
                self._producer = p
                logger.info("kafka producer connected (%s)", self.bootstrap)
                return True
            except Exception as e:  # noqa: BLE001
                logger.info("waiting for kafka (%d): %s", i, type(e).__name__)
                try:
                    await p.stop()
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(delay)
        return False

    async def publish(self, doc_id: str, msg: dict):
        if self._producer is None:
            self.failed += 1
            return
        try:
            # send() 只等「進了 producer buffer」；idempotence + 同 key → 同 partition 內保序
            await self._producer.send(KAFKA_TOPIC, key=doc_id.encode(), value=json.dumps(msg).encode())
            self.published += 1
        except Exception as e:  # noqa: BLE001
            self.failed += 1
            logger.warning("kafka publish failed (viewer 會靠跳號偵測從 DB 補): %s", e)

    async def consume(self):
        from aiokafka import AIOKafkaConsumer
        while True:
            consumer = AIOKafkaConsumer(KAFKA_TOPIC, bootstrap_servers=self.bootstrap,
                                        group_id=f"viewer-{NODE_ID}", auto_offset_reset="latest",
                                        enable_auto_commit=True)
            try:
                await consumer.start()
                logger.info("kafka consumer started (group viewer-%s)", NODE_ID)
                async for rec in consumer:
                    yield json.loads(rec.value)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("kafka consumer error, retry: %s", e)
                await asyncio.sleep(2)
            finally:
                try:
                    await consumer.stop()
                except Exception:  # noqa: BLE001
                    pass

    async def stop(self):
        t = getattr(self, "_retry_task", None)
        if t:
            t.cancel()
        if self._producer:
            await self._producer.stop()


def build_bus():
    return KafkaBus(KAFKA_BOOTSTRAP) if KAFKA_BOOTSTRAP else LocalBus()
