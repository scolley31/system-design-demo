"""共用的 Temporal client（啟動重試：compose 裡 Temporal server 起得比 app 慢）。"""
import asyncio

from .config import TASK_QUEUE, TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE
from .errors import logger

_client = None
_lock = asyncio.Lock()


async def client():
    global _client
    if _client is not None:
        return _client
    async with _lock:
        if _client is None:
            from temporalio.client import Client
            for i in range(90):
                try:
                    _client = await Client.connect(TEMPORAL_ADDRESS, namespace=TEMPORAL_NAMESPACE)
                    logger.info("temporal connected %s", TEMPORAL_ADDRESS)
                    break
                except Exception as e:  # noqa: BLE001
                    logger.info("waiting for temporal (%d/90): %s", i + 1, type(e).__name__)
                    await asyncio.sleep(2)
            else:
                raise RuntimeError("temporal not reachable")
    return _client


async def queue_info() -> dict:
    """task queue 的 poller（活著的 worker）與 backlog（等著被執行的任務數）→ 系統面板 / auto-scaling 指標。

    用 DescribeTaskQueue 的 enhanced 模式（report_stats）：回傳每種任務類型的 approximate_backlog_count。
    """
    from temporalio.api.enums.v1 import DescribeTaskQueueMode, TaskQueueType
    from temporalio.api.taskqueue.v1 import TaskQueue, TaskQueueVersionSelection
    from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
    c = await client()
    r = await c.workflow_service.describe_task_queue(DescribeTaskQueueRequest(
        namespace=TEMPORAL_NAMESPACE, task_queue=TaskQueue(name=TASK_QUEUE),
        api_mode=DescribeTaskQueueMode.DESCRIBE_TASK_QUEUE_MODE_ENHANCED,
        versions=TaskQueueVersionSelection(unversioned=True),
        task_queue_types=[TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY, TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW],
        report_stats=True, report_pollers=True))
    out = {"task_queue": TASK_QUEUE}
    names = {TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY: "activity", TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW: "workflow"}
    for vinfo in r.versions_info.values():
        for typ, info in vinfo.types_info.items():
            name = names.get(typ)
            if not name:
                continue
            st = info.stats if info.HasField("stats") else None
            out[name] = {"pollers": sorted({p.identity for p in info.pollers}),
                         "backlog": int(st.approximate_backlog_count) if st else None,
                         "add_rate": round(st.tasks_add_rate, 2) if st else None,
                         "dispatch_rate": round(st.tasks_dispatch_rate, 2) if st else None}
    return out
