"""Temporal workflow：影片後處理 DAG（PDF 深入探討 1）。

workflow 程式碼必須是 deterministic（Temporal 靠重播事件歷史還原狀態），所以：
- 所有 I/O（ffmpeg、S3、DynamoDB）都在 activity 裡
- 平行 = 同時 await 多個 activity（asyncio.gather）；fan-in = 等某一組全部完成
- 重試、逾時、worker 掛掉後的重排，都由 Temporal 負責（RetryPolicy + heartbeat_timeout）
- workflow id = video_id：同一支影片重複的「上傳完成」事件不會啟動第二個 workflow
"""
import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from . import activities as A
    from . import hls

RETRY = RetryPolicy(initial_interval=timedelta(seconds=1), backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=20), maximum_attempts=6)


def _opts(minutes: int = 10, heartbeat_s: int | None = 20) -> dict:
    o = {"start_to_close_timeout": timedelta(minutes=minutes), "retry_policy": RETRY}
    if heartbeat_s:
        o["heartbeat_timeout"] = timedelta(seconds=heartbeat_s)
    return o


@workflow.defn
class ProcessVideo:
    def __init__(self):
        self.stage = "starting"
        self.done = 0
        self.total = 0

    @workflow.query
    def progress(self) -> dict:
        return {"stage": self.stage, "done": self.done, "total": self.total}

    async def _act(self, fn, *args, **opts):
        r = await workflow.execute_activity(fn, args=list(args), **(opts or _opts()))
        self.done += 1
        return r

    @workflow.run
    async def run(self, video_id: str) -> dict:
        try:
            await workflow.execute_activity(A.mark_status, args=[video_id, "PROCESSING", None],
                                            **_opts(1, None))
            self.stage = "probe"
            info = await self._act(A.probe, video_id, **_opts(5))
            ladder = hls.choose_ladder(info["height"])
            segs = hls.plan_segments(info["duration"], info["seg_s"])
            fps = info["fps"]

            tasks = ["probe", "thumbnail", "manifest", "finalize"]
            tasks += [f"transcode:{r['name']}:{i:04d}" for r in ladder for i in range(len(segs))]
            tasks += [f"package:{r['name']}" for r in ladder]
            if info["has_audio"]:
                tasks += ["audio", "package:audio"]
            self.total = len(tasks)
            await workflow.execute_activity(A.plan_tasks, args=[video_id, tasks[1:]], **_opts(1, None))
            self.stage = "transcode"

            async def rendition(r: dict) -> dict:
                # 這個畫質的每一段同時丟出去（fan-out）；全部完成才打包（fan-in）
                await asyncio.gather(*(self._act(A.transcode_segment, video_id, r, i, s, d, fps)
                                       for i, (s, d) in enumerate(segs)))
                width = hls.even_width(r["height"], info["width"], info["height"])
                return await self._act(A.package_rendition, video_id, r, len(segs), width, info["seg_s"])

            async def audio() -> dict | None:
                if not info["has_audio"]:
                    return None
                await self._act(A.encode_audio, video_id, **_opts(30))
                return await self._act(A.package_audio, video_id, info["seg_s"])

            results = await asyncio.gather(*(rendition(r) for r in ladder), audio(),
                                           self._act(A.thumbnail, video_id, info["duration"]))
            renditions, aud = list(results[:len(ladder)]), results[len(ladder)]

            self.stage = "manifest"
            await self._act(A.write_master, video_id, renditions, aud, fps)
            fields = {
                "renditions": [{"name": r["name"], "width": r["width"], "height": r["height"],
                                "kbps": round(r["avg_bps"] / 1000), "segments": r["segments"], "bytes": r["bytes"]}
                               for r in renditions],
                "segments": len(segs), "audio": bool(aud),
                "processing_ms": int((workflow.now() - workflow.info().start_time).total_seconds() * 1000),
            }
            await self._act(A.finalize, video_id, fields)
            self.stage = "done"
            return fields
        except ActivityError as e:
            self.stage = "failed"
            await workflow.execute_activity(A.mark_status, args=[video_id, "FAILED", {"error": str(e.cause or e)[:500]}],
                                            **_opts(1, None))
            raise
