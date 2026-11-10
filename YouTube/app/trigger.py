"""上傳完成 → 啟動後處理 workflow（物件儲存事件驅動）。

來源（同一個 handler）：
- compose：MinIO bucket notification（s3:ObjectCreated:*，含 CompleteMultipartUpload）→ webhook POST /internal/s3-events
  MinIO 設了 queue_dir：trigger 暫時掛掉時事件先存在 MinIO 的磁碟，回來後補送
- AWS：S3 → EventBridge（Object Created）→ SQS → 這裡長輪詢 SQS（SQS_QUEUE_URL）

為什麼不讓 API 在 CompleteMultipartUpload 後直接啟動：上傳與處理解耦；任何方式產生的原片（例如 CLI 直傳、
補跑舊資料）都會被處理；trigger / Temporal 暫時不可用時事件不會掉。

冪等：workflow id = video_id，重複事件 → WorkflowAlreadyStartedError → 視為成功（at-least-once 事件 + 冪等處理）。
"""
import asyncio
import json
from collections import Counter
from urllib.parse import unquote_plus

from .blob import RAW_BUCKET, video_id_from_raw_key
from .config import SQS_QUEUE_URL, TASK_QUEUE
from .errors import logger
from .store import StatusConflict, now_ms, run_db, store
from .temporal import client

stats = Counter()
recent: list[dict] = []


def keys_from_event(body: dict) -> list[tuple[str, str]]:
    """(bucket, key)；支援 S3 / MinIO notification（Records[]）與 EventBridge（detail.object.key）。"""
    out = []
    for rec in body.get("Records", []) or []:
        s3 = rec.get("s3", {})
        out.append((s3.get("bucket", {}).get("name", ""), unquote_plus(s3.get("object", {}).get("key", ""))))
    if body.get("source") == "aws.s3" and "detail" in body:
        d = body["detail"]
        out.append((d.get("bucket", {}).get("name", ""), d.get("object", {}).get("key", "")))
    return out


async def handle_event(body: dict, source: str) -> list[dict]:
    results = []
    for bucket, key in keys_from_event(body):
        vid = video_id_from_raw_key(key)
        if bucket != RAW_BUCKET or not vid:
            stats["ignored"] += 1
            continue
        results.append(await start_processing(vid, source))
    return results


async def start_processing(video_id: str, source: str) -> dict:
    from temporalio.client import WorkflowExecutionStatus  # noqa: F401
    from temporalio.common import WorkflowIDReusePolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError
    from .workflow import ProcessVideo
    stats["events"] += 1
    meta = await run_db(store.get_video, video_id)
    if not meta:
        stats["unknown_video"] += 1
        return {"video_id": video_id, "result": "unknown_video"}
    try:
        await run_db(store.update_video, video_id, expect_status=["UPLOADED", "UPLOADING"], status="QUEUED",
                     queued_at=now_ms())
    except StatusConflict:
        pass                                    # 已經在處理 / 處理完：仍交給 Temporal 判斷（id 重複會被擋）
    try:
        c = await client()
        await c.start_workflow(ProcessVideo.run, video_id, id=video_id, task_queue=TASK_QUEUE,
                               id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
        stats["started"] += 1
        r = {"video_id": video_id, "result": "started", "source": source}
    except WorkflowAlreadyStartedError:
        stats["duplicate"] += 1
        r = {"video_id": video_id, "result": "duplicate", "source": source}
    logger.info("trigger %s", r)
    recent.append({**r, "t": now_ms()})
    del recent[:-30]
    return r


async def sqs_loop():
    """AWS：長輪詢 SQS。處理成功才刪訊息；失敗留著，visibility timeout 到了會重送（at-least-once）。"""
    import boto3
    sqs = boto3.client("sqs")
    while True:
        try:
            r = await asyncio.get_running_loop().run_in_executor(None, lambda: sqs.receive_message(
                QueueUrl=SQS_QUEUE_URL, MaxNumberOfMessages=10, WaitTimeSeconds=20))
            for m in r.get("Messages", []):
                try:
                    await handle_event(json.loads(m["Body"]), "sqs")
                    await asyncio.get_running_loop().run_in_executor(
                        None, lambda h=m["ReceiptHandle"]: sqs.delete_message(QueueUrl=SQS_QUEUE_URL, ReceiptHandle=h))
                except Exception as e:  # noqa: BLE001
                    stats["errors"] += 1
                    logger.warning("sqs event failed (will be redelivered): %s", e)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("sqs receive error: %s", e)
            await asyncio.sleep(5)
