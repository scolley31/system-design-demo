"""Temporal task queue 狀態 → CloudWatch 自訂指標（worker ASG auto scaling 的訊號）。

在每台 api instance 上，用「app 的同一個映像」跑成一個獨立容器（tube-metrics），重用 app.temporal 的
client / queue_info()（DescribeTaskQueue enhanced mode 的 approximate_backlog_count）：

  docker run ... -e PYTHONPATH=/app -v /opt/tube/queue_metrics.py:/opt/queue_metrics.py:ro <IMAGE> \
      python /opt/queue_metrics.py

每 METRICS_INTERVAL_S 秒 put_metric_data 一次（namespace = METRICS_NAMESPACE，dimension TaskQueue）：
  WorkflowBacklog   workflow task 的 backlog（worker 數 = 0 時，新影片的第一個 workflow task 會卡在這裡）
  ActivityBacklog   activity task 的 backlog（轉碼 segment 等著被執行）
  TotalBacklog      上面兩個相加 → scale-out 的訊號
  ActivityPollers   正在 poll activity 的 worker 數
  RunningWorkflows  這個 task queue 上還在跑的 workflow 數 → 0 持續 N 分鐘才 scale-in（不會砍掉跑到一半的 DAG）

多台 api 會各自發同一個值 → alarm 用 Maximum 統計，重複不影響。
取不到值（Temporal 掛掉 / 逾時）就「不發」→ alarm 的 missing data = notBreaching → 不會因此誤縮容。

這支腳本放在 infra/（不在 app/）：Terraform 的 compute 模組把它寫進 api instance 的 user_data。
"""
import asyncio
import logging
import os
import time

import boto3

from app.config import TASK_QUEUE
from app.temporal import client, queue_info

NAMESPACE = os.environ.get("METRICS_NAMESPACE", "tube/temporal")
INTERVAL_S = float(os.environ.get("METRICS_INTERVAL_S", "30"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s queue-metrics %(levelname)s %(message)s")
log = logging.getLogger("queue-metrics")
cw = boto3.client("cloudwatch")


async def collect() -> dict[str, float]:
    m: dict[str, float] = {}
    q = await asyncio.wait_for(queue_info(), 10)
    act, wf = q.get("activity") or {}, q.get("workflow") or {}
    if wf.get("backlog") is not None:
        m["WorkflowBacklog"] = wf["backlog"]
    if act.get("backlog") is not None:
        m["ActivityBacklog"] = act["backlog"]
    if "WorkflowBacklog" in m or "ActivityBacklog" in m:
        m["TotalBacklog"] = m.get("WorkflowBacklog", 0) + m.get("ActivityBacklog", 0)
    m["ActivityPollers"] = len(act.get("pollers") or [])
    try:
        c = await client()
        r = await asyncio.wait_for(
            c.count_workflows(f'TaskQueue="{TASK_QUEUE}" AND ExecutionStatus="Running"'), 10)
        m["RunningWorkflows"] = r.count
    except Exception as e:  # noqa: BLE001 —— visibility 查詢失敗：這一輪不發 RunningWorkflows（不會觸發縮容）
        log.warning("count_workflows failed: %s", e)
    return m


def publish(m: dict[str, float]) -> None:
    dims = [{"Name": "TaskQueue", "Value": TASK_QUEUE}]
    cw.put_metric_data(Namespace=NAMESPACE, MetricData=[
        {"MetricName": k, "Dimensions": dims, "Value": float(v), "Unit": "Count"} for k, v in m.items()])


async def main() -> None:
    log.info("publishing %s (TaskQueue=%s) every %.0fs", NAMESPACE, TASK_QUEUE, INTERVAL_S)
    while True:
        t0 = time.monotonic()
        try:
            m = await collect()
            await asyncio.get_running_loop().run_in_executor(None, publish, m)
            log.info("published %s", m)
        except Exception as e:  # noqa: BLE001
            log.warning("collect/publish failed (skip this round): %s", e)
        await asyncio.sleep(max(1.0, INTERVAL_S - (time.monotonic() - t0)))


if __name__ == "__main__":
    asyncio.run(main())
