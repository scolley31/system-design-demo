"""後處理 DAG 的每個節點（Temporal activity）。PDF 深入探討 1：

  probe ─┬─► transcode(segment i, rendition r) × N×R（平行）─► package(r)（fan-in）─┐
         ├─► audio（整條一次）─────────────────────────────► package(audio) ───┼─► master manifest ─► finalize
         └─► thumbnail ─────────────────────────────────────────────────────────┘

設計重點：
- 原片不先整支下載：ffmpeg / ffprobe 直接用 presigned GET URL 走 HTTP Range 讀（-ss 先 seek 再解碼）
- 每個分段獨立編碼：開頭強制 IDR、固定 GOP / 幀率 / x264 參數 → 之後用 stream copy concat 起來就是連續的影片
- 音訊另外整條編一次（每段各自編 AAC 會在接縫產生 priming 雜音），當 HLS 的獨立音軌
- 中間產物放 MEDIA_BUCKET/work/{video_id}/（多台 worker 共用）；成品放 v/{video_id}/（CDN 對外）
- 長時間的 ffmpeg 一邊跑一邊 heartbeat：worker 被 kill → heartbeat 逾時 → Temporal 把這個 activity 重排到別台
- 每個節點的狀態另外寫一份到 DynamoDB tasks 表，給 UI 畫 DAG（真正的編排狀態在 Temporal）
"""
import asyncio
import json
import os
import shutil
import socket
import time

from temporalio import activity
from temporalio.exceptions import ApplicationError

from . import hls
from .blob import MEDIA_BUCKET, blob
from .config import (AUDIO_BITRATE_K, DEBUG_OVERLAY, GOP_SECONDS, NODE_ID, SEGMENT_SECONDS, WORK_DIR, X264_PRESET)
from .errors import logger
from .store import now_ms, run_db, store

WORKER = NODE_ID if NODE_ID not in ("worker", "all") else socket.gethostname()
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
RUNNING: dict[str, float] = {}           # 目前這台在跑的 activity（/debug/state）


def _work(video_id: str, *parts: str) -> str:
    d = os.path.join(WORK_DIR, video_id, *parts)
    os.makedirs(d, exist_ok=True)
    return d


async def _task(video_id: str, task: str, status: str, **extra):
    info = activity.info()
    try:
        await run_db(store.put_task, video_id, task, status=status, worker=WORKER, attempt=info.attempt,
                     updated_at=now_ms(), **extra)
    except Exception as e:  # noqa: BLE001 —— UI 用的狀態，寫不進去不影響處理
        logger.warning("task status write failed %s/%s: %s", video_id, task, e)


async def _run(cmd: list[str], label: str) -> str:
    """跑子程序；每 2s heartbeat 一次。activity 被取消（heartbeat 逾時 / workflow 取消）→ 殺掉子程序。"""
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    comm = asyncio.ensure_future(proc.communicate())
    try:
        while True:
            done, _ = await asyncio.wait({comm}, timeout=2)
            if done:
                break
            activity.heartbeat(label)
    except asyncio.CancelledError:
        proc.kill()
        raise
    out, err = comm.result()
    if proc.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed ({proc.returncode}): {err.decode(errors='replace')[-800:]}")
    return out.decode(errors="replace")


class _Tracked:
    """async with _Tracked(video_id, task): 記錄 RUNNING → DONE / FAILED 與耗時。"""

    def __init__(self, video_id: str, task: str):
        self.video_id, self.task, self.t0 = video_id, task, 0.0

    async def __aenter__(self):
        self.t0 = time.monotonic()
        RUNNING[f"{self.video_id}/{self.task}"] = time.time()
        await _task(self.video_id, self.task, "RUNNING", started_at=now_ms())
        return self

    async def __aexit__(self, et, ev, tb):
        RUNNING.pop(f"{self.video_id}/{self.task}", None)
        ms = int((time.monotonic() - self.t0) * 1000)
        if et is None:
            await _task(self.video_id, self.task, "DONE", ms=ms)
        elif et is asyncio.CancelledError:
            await _task(self.video_id, self.task, "RETRYING", ms=ms, error="cancelled")
        else:
            await _task(self.video_id, self.task, "RETRYING", ms=ms, error=str(ev)[:300])
        return False


# ------------------------------------------------------------ 狀態
@activity.defn
async def mark_status(video_id: str, status: str, fields: dict | None = None) -> None:
    await run_db(store.update_video, video_id, status=status, updated_at=now_ms(), **(fields or {}))
    from .cache import invalidate
    await invalidate(video_id)


@activity.defn
async def plan_tasks(video_id: str, tasks: list[str]) -> None:
    """把整張 DAG 的節點先寫成 PENDING（UI 一開始就能畫出全圖）。"""
    for t in tasks:
        await run_db(store.put_task, video_id, t, status="PENDING", updated_at=now_ms())


# ------------------------------------------------------------ 1. probe
@activity.defn
async def probe(video_id: str) -> dict:
    async with _Tracked(video_id, "probe"):
        url = blob().source_url(video_id)
        out = await _run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", url],
                         "probe")
        info = json.loads(out)
        v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
        if not v:
            raise ApplicationError("no video stream", non_retryable=True)
        duration = float(info.get("format", {}).get("duration") or v.get("duration") or 0)
        if duration <= 0:
            raise ApplicationError("unknown duration", non_retryable=True)
        w, h = int(v["width"]), int(v["height"])
        rot = int((v.get("tags") or {}).get("rotate", 0) or 0)
        if rot in (90, 270):
            w, h = h, w
        res = {"duration": round(duration, 3), "width": w, "height": h,
               "fps": hls.output_fps(hls.parse_fps(v.get("avg_frame_rate") or v.get("r_frame_rate"))),
               "src_codec": v.get("codec_name"), "has_audio": any(s.get("codec_type") == "audio"
                                                                    for s in info.get("streams", [])),
               "seg_s": SEGMENT_SECONDS, "src_bytes": int(info.get("format", {}).get("size") or 0)}
        await run_db(store.update_video, video_id, duration=res["duration"], width=w, height=h, fps=res["fps"],
                     has_audio=res["has_audio"], src_codec=res["src_codec"])
        return res


# ------------------------------------------------------------ 2. 分段轉碼（平行的主體）
@activity.defn
async def transcode_segment(video_id: str, r: dict, index: int, start: float, length: float, fps: float) -> dict:
    task = f"transcode:{r['name']}:{index:04d}"
    async with _Tracked(video_id, task):
        out = os.path.join(_work(video_id, r["name"]), f"{index:05d}.mp4")
        gop = max(1, round(fps * GOP_SECONDS))
        vf = f"scale=-2:{r['height']}:flags=bicubic,fps={fps:.6f}"
        if DEBUG_OVERLAY and os.path.exists(FONT):
            fs = max(14, r["height"] // 12)
            vf += (f",drawtext=fontfile={FONT}:text='{r['name']}':x=w-tw-{fs // 2}:y={fs // 2}:fontsize={fs}"
                   f":fontcolor=white:box=1:boxcolor=black@0.55:boxborderw={fs // 4}")
        kbps = r["kbps"]
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-ss", f"{start:.3f}", "-i", blob().source_url(video_id), "-t", f"{length:.3f}",
               "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
               "-c:v", "libx264", "-preset", X264_PRESET, "-profile:v", "main", "-level:v", r["level"],
               "-pix_fmt", "yuv420p", "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.3)}k",
               "-bufsize", f"{kbps * 2}k", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
               "-force_key_frames", f"expr:gte(t,n_forced*{GOP_SECONDS})", "-x264-params", "open-gop=0",
               "-threads", "2", "-video_track_timescale", "90000", "-movflags", "+faststart", out]
        await _run(cmd, task)
        size = blob().put_file(MEDIA_BUCKET, f"work/{video_id}/{r['name']}/{index:05d}.mp4", out, "video/mp4")
        os.remove(out)
        return {"index": index, "bytes": size}


# ------------------------------------------------------------ 3. 音訊（整條一次）
@activity.defn
async def encode_audio(video_id: str) -> dict:
    async with _Tracked(video_id, "audio"):
        out = os.path.join(_work(video_id, "audio"), "audio.m4a")
        await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", blob().source_url(video_id),
                    "-map", "0:a:0", "-vn", "-c:a", "aac", "-b:a", f"{AUDIO_BITRATE_K}k", "-ac", "2", "-ar", "48000",
                    out], "audio")
        size = blob().put_file(MEDIA_BUCKET, f"work/{video_id}/audio/audio.m4a", out, "audio/mp4")
        os.remove(out)
        return {"bytes": size}


# ------------------------------------------------------------ 4. 打包（fan-in）：concat → HLS fMP4
async def _hls_package(video_id: str, name: str, inputs: list[str], is_audio: bool, seg_s: int) -> dict:
    d = _work(video_id, "pkg", name)
    if len(inputs) == 1:
        src_args = ["-i", inputs[0]]
    else:
        lst = os.path.join(d, "list.txt")
        with open(lst, "w") as f:
            f.writelines(f"file '{p}'\n" for p in inputs)
        src_args = ["-f", "concat", "-safe", "0", "-i", lst]
    out_dir = os.path.join(d, "out")
    os.makedirs(out_dir, exist_ok=True)
    await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *src_args, "-c", "copy",
                *(["-map", "0:a:0"] if is_audio else ["-map", "0:v:0"]),
                "-f", "hls", "-hls_time", str(seg_s), "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
                "-hls_fmp4_init_filename", "init.mp4", "-hls_flags", "independent_segments",
                "-hls_segment_filename", os.path.join(out_dir, "seg_%05d.m4s"), os.path.join(out_dir, "index.m3u8")],
               f"package:{name}")
    with open(os.path.join(out_dir, "index.m3u8")) as f:
        playlist = f.read()
    segs = []
    for dur, uri in hls.parse_media_playlist(playlist):
        segs.append((dur, os.path.getsize(os.path.join(out_dir, uri))))
    # segment 不會變 → 長快取；manifest 也是 VOD（不會再變）
    for fn in sorted(os.listdir(out_dir)):
        ct = {"m3u8": "application/vnd.apple.mpegurl", "m4s": "video/iso.segment", "mp4": "video/mp4"}[fn.rsplit(".", 1)[1]]
        blob().put_file(MEDIA_BUCKET, f"v/{video_id}/{name}/{fn}", os.path.join(out_dir, fn), ct,
                        cache="public, max-age=31536000, immutable")
    peak, avg = hls.bandwidth(segs)
    shutil.rmtree(d, ignore_errors=True)
    return {"segments": len(segs), "peak_bps": peak, "avg_bps": avg, "bytes": sum(b for _, b in segs)}


@activity.defn
async def package_rendition(video_id: str, r: dict, nseg: int, width: int, seg_s: int) -> dict:
    task = f"package:{r['name']}"
    async with _Tracked(video_id, task):
        d = _work(video_id, "in", r["name"])
        paths = []
        for i in range(nseg):
            p = os.path.join(d, f"{i:05d}.mp4")
            blob().get_file(MEDIA_BUCKET, f"work/{video_id}/{r['name']}/{i:05d}.mp4", p)
            paths.append(p)
            activity.heartbeat(f"download {i}")
        res = await _hls_package(video_id, r["name"], paths, False, seg_s)
        shutil.rmtree(d, ignore_errors=True)
        return {**res, "name": r["name"], "height": r["height"], "width": width, "level": r["level"]}


@activity.defn
async def package_audio(video_id: str, seg_s: int) -> dict:
    async with _Tracked(video_id, "package:audio"):
        p = os.path.join(_work(video_id, "in", "audio"), "audio.m4a")
        blob().get_file(MEDIA_BUCKET, f"work/{video_id}/audio/audio.m4a", p)
        res = await _hls_package(video_id, "audio", [p], True, seg_s)
        os.remove(p)
        return res


# ------------------------------------------------------------ 5. 縮圖
@activity.defn
async def thumbnail(video_id: str, duration: float) -> dict:
    async with _Tracked(video_id, "thumbnail"):
        out = os.path.join(_work(video_id, "thumb"), "thumb.jpg")
        at = min(max(duration * 0.1, 0), max(duration - 0.5, 0), 5.0)
        await _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{at:.2f}",
                    "-i", blob().source_url(video_id), "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", out],
                   "thumbnail")
        size = blob().put_file(MEDIA_BUCKET, f"v/{video_id}/thumb.jpg", out, "image/jpeg",
                               cache="public, max-age=86400")
        os.remove(out)
        return {"bytes": size}


# ------------------------------------------------------------ 6. primary manifest + 完成
@activity.defn
async def write_master(video_id: str, renditions: list[dict], audio: dict | None, fps: float) -> dict:
    async with _Tracked(video_id, "manifest"):
        text = hls.master_playlist(renditions, audio, fps)
        p = os.path.join(_work(video_id), "master.m3u8")
        with open(p, "w") as f:
            f.write(text)
        blob().put_file(MEDIA_BUCKET, f"v/{video_id}/master.m3u8", p, "application/vnd.apple.mpegurl",
                        cache="public, max-age=60")
        return {"bytes": len(text)}


@activity.defn
async def finalize(video_id: str, fields: dict) -> None:
    async with _Tracked(video_id, "finalize"):
        await run_db(store.update_video, video_id, status="READY", ready_at=now_ms(), updated_at=now_ms(),
                     manifest=f"v/{video_id}/master.m3u8", thumb=f"v/{video_id}/thumb.jpg", **fields)
        from .cache import invalidate
        await invalidate(video_id)
        n = await asyncio.get_running_loop().run_in_executor(None, blob().delete_prefix, MEDIA_BUCKET,
                                                             f"work/{video_id}/")
        shutil.rmtree(os.path.join(WORK_DIR, video_id), ignore_errors=True)
        logger.info("video_ready id=%s work_objects_deleted=%d", video_id, n)


ALL = [mark_status, plan_tasks, probe, transcode_segment, encode_audio, package_rendition, package_audio, thumbnail,
       write_master, finalize]
