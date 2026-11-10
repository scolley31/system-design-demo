"""ProcessVideo workflow（Temporal time-skipping 測試環境 + 假的 activity，不跑 ffmpeg）。

驗證 DAG 的相依：
  - 每種畫質的 package 一定在它所有 segment 轉碼完成之後（fan-in）
  - master manifest 在所有 package（含音軌）之後；finalize 最後
  - 不同畫質 / 不同 segment 的轉碼是同時在跑的（fan-out）
  - activity 暫時失敗 → Temporal 重試後成功；不可重試的錯誤 → 影片標成 FAILED
"""
import asyncio
import uuid

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.workflow import ProcessVideo


class Fake:
    def __init__(self, duration=10.0, height=720, has_audio=True, fail_probe=False, flaky=None):
        self.duration, self.height, self.has_audio, self.fail_probe = duration, height, has_audio, fail_probe
        self.flaky = dict(flaky or {})          # task -> 前幾次要失敗
        self.log: list[tuple[str, str]] = []    # (event, task)
        self.status: list[str] = []
        self.running = 0
        self.max_running = 0

    def acts(self):
        f = self

        async def step(task):
            f.log.append(("start", task))
            f.running += 1
            f.max_running = max(f.max_running, f.running)
            await asyncio.sleep(0.01)
            f.running -= 1
            if f.flaky.get(task, 0) > 0:
                f.flaky[task] -= 1
                f.log.append(("fail", task))
                raise RuntimeError(f"transient failure {task}")
            f.log.append(("end", task))

        @activity.defn(name="mark_status")
        async def mark_status(video_id, status, fields):
            f.status.append(status)

        @activity.defn(name="plan_tasks")
        async def plan_tasks(video_id, tasks):
            f.planned = tasks

        @activity.defn(name="probe")
        async def probe(video_id):
            await step("probe")
            if f.fail_probe:
                raise ApplicationError("no video stream", non_retryable=True)
            return {"duration": f.duration, "width": f.height * 16 // 9, "height": f.height, "fps": 30.0,
                    "has_audio": f.has_audio, "seg_s": 4, "src_codec": "h264", "src_bytes": 1}

        @activity.defn(name="transcode_segment")
        async def transcode_segment(video_id, r, index, start, length, fps):
            await step(f"transcode:{r['name']}:{index:04d}")
            return {"index": index, "bytes": 1000}

        @activity.defn(name="encode_audio")
        async def encode_audio(video_id):
            await step("audio")
            return {"bytes": 1}

        @activity.defn(name="package_rendition")
        async def package_rendition(video_id, r, nseg, width, seg_s):
            await step(f"package:{r['name']}")
            return {"segments": nseg, "peak_bps": r["kbps"] * 1100, "avg_bps": r["kbps"] * 1000, "bytes": 10,
                    "name": r["name"], "height": r["height"], "width": width, "level": r["level"]}

        @activity.defn(name="package_audio")
        async def package_audio(video_id, seg_s):
            await step("package:audio")
            return {"segments": 3, "peak_bps": 130000, "avg_bps": 128000, "bytes": 1}

        @activity.defn(name="thumbnail")
        async def thumbnail(video_id, duration):
            await step("thumbnail")
            return {"bytes": 1}

        @activity.defn(name="write_master")
        async def write_master(video_id, renditions, audio, fps):
            await step("manifest")
            f.master_args = (renditions, audio)
            return {"bytes": 1}

        @activity.defn(name="finalize")
        async def finalize(video_id, fields):
            await step("finalize")
            f.final = fields

        return [mark_status, plan_tasks, probe, transcode_segment, encode_audio, package_rendition, package_audio,
                thumbnail, write_master, finalize]

    def idx(self, event, task):
        return self.log.index((event, task))


async def _run(fake: Fake):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        tq = f"test-{uuid.uuid4().hex[:6]}"
        async with Worker(env.client, task_queue=tq, workflows=[ProcessVideo], activities=fake.acts(),
                          max_concurrent_activities=32):
            return await env.client.execute_workflow(ProcessVideo.run, "v_0123456789ab",
                                                     id=f"wf-{uuid.uuid4().hex[:6]}", task_queue=tq)


@pytest.mark.asyncio
async def test_dag_order_and_parallelism():
    f = Fake(duration=10.0, height=720)          # 10s / 4s = 3 段；720 → 240/360/480/720 四種畫質
    out = await _run(f)
    rends = ["240p", "360p", "480p", "720p"]
    assert [r["name"] for r in out["renditions"]] == rends and out["segments"] == 3 and out["audio"]
    for r in rends:
        pkg = f.idx("start", f"package:{r}")
        for i in range(3):
            assert f.idx("end", f"transcode:{r}:{i:04d}") < pkg            # fan-in：全部段落完成才打包
    man = f.idx("start", "manifest")
    assert all(f.idx("end", f"package:{r}") < man for r in rends + ["audio"])
    assert f.idx("end", "thumbnail") < man
    assert f.log[-1] == ("end", "finalize")
    assert f.max_running >= 8                                              # fan-out：同時跑很多段
    assert f.status == ["PROCESSING"]
    # 除 probe 外的所有節點：thumbnail / manifest / finalize + 3 段 × 4 畫質 + 4 個 package + audio / package:audio
    assert len(f.planned) == 3 + 12 + 4 + 2 and "probe" not in f.planned
    assert f.master_args[1]["avg_bps"] == 128000


@pytest.mark.asyncio
async def test_transient_failure_is_retried():
    f = Fake(duration=8.0, height=360, flaky={"transcode:360p:0001": 2, "package:240p": 1})
    out = await _run(f)
    assert ("fail", "transcode:360p:0001") in f.log and f.log.count(("end", "transcode:360p:0001")) == 1
    assert ("fail", "package:240p") in f.log
    assert [r["name"] for r in out["renditions"]] == ["240p", "360p"]


@pytest.mark.asyncio
async def test_non_retryable_marks_failed_and_no_audio_path():
    f = Fake(fail_probe=True)
    with pytest.raises(WorkflowFailureError):
        await _run(f)
    assert f.status == ["PROCESSING", "FAILED"]
    assert f.log.count(("start", "probe")) == 1                            # non_retryable：不重試

    g = Fake(duration=4.0, height=240, has_audio=False)
    out = await _run(g)
    assert not out["audio"] and ("start", "audio") not in g.log and g.master_args[1] is None
