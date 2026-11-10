"""端到端冒煙測試（compose）。

  python scripts/smoke.py                         # 自動在 worker 容器裡產生 30s 1080p 測試影片
  python scripts/smoke.py --sample my.mp4         # 用自己的影片
  python scripts/smoke.py --kill-worker           # 轉碼進行中 kill 一台 worker → Temporal 把 activity 重排到另一台

驗證：
  1. multipart 上傳：先傳一半 →「斷線」→ 只靠 server 記錄找出已完成的 part → 續傳剩下的 → complete
  2. 物件儲存事件觸發 workflow（不是 API 啟動）；重送同一個事件 → duplicate，不會處理兩次
  3. DAG 跑完 → READY；master.m3u8 / 每種畫質的 media playlist / segment 都抓得到，segment 總長 ≈ 影片長度
  4. CDN：同一個 segment 第一次 MISS、第二次 HIT
  5. metadata：第二次 GET 是 Redis hit；觀看數累積在 Redis、幾秒後批次寫回 DynamoDB
"""
import argparse
import os
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = os.path.join(os.path.dirname(__file__), "..")
failed = 0


def check(cond, msg):
    global failed
    print(("  ✅ " if cond else "  ❌ ") + msg)
    failed += 0 if cond else 1


def make_sample(dur: int, height: int) -> str:
    out = os.path.join(tempfile.gettempdir(), f"tube_sample_{dur}s_{height}p.mp4")
    if os.path.exists(out):
        return out
    print(f"產生測試影片（worker-1 容器內 ffmpeg）{dur}s {height}p …")
    subprocess.run(["docker", "compose", "exec", "-T", "worker-1", "sh", "scripts/make_sample.sh",
                    "/tmp/sample.mp4", str(dur), str(height)], cwd=ROOT, check=True)
    subprocess.run(["docker", "compose", "cp", "worker-1:/tmp/sample.mp4", out], cwd=ROOT, check=True,
                   capture_output=True)
    return out


def upload_parts(http, base, vid, path, part_size, numbers):
    urls = {}
    for i in range(0, len(numbers), 100):
        r = http.post(f"{base}/v1/videos/{vid}/parts/presign", json={"part_numbers": numbers[i:i + 100]})
        r.raise_for_status()
        urls.update({int(k): v for k, v in r.json()["urls"].items()})
    done = []
    with open(path, "rb") as f:
        for n in numbers:
            f.seek((n - 1) * part_size)
            data = f.read(part_size)
            resp = httpx.put(urls[n], content=data, timeout=60)        # 直傳物件儲存，不經過我們的服務
            resp.raise_for_status()
            done.append({"part_number": n, "etag": resp.headers["ETag"].strip('"'), "size": len(data)})
    r = http.post(f"{base}/v1/videos/{vid}/parts", json={"parts": done})
    r.raise_for_status()
    return r.json()


def main(a) -> int:
    base = a.base.rstrip("/")
    sample = a.sample or make_sample(a.duration, a.height)
    size = os.path.getsize(sample)
    with httpx.Client(timeout=30) as http:
        meta = http.get(f"{base}/api/config/meta").json()
        print(f"sample {sample}（{size / 1e6:.1f} MB）· part {meta['part_size_mb']}MB · segment {meta['segment_seconds']}s")

        # ---------------------------------------------------- 1. 上傳（含中斷續傳）
        v = http.post(f"{base}/v1/videos", json={"title": a.title, "description": "smoke test",
                                                  "filename": os.path.basename(sample), "size": size,
                                                  "content_type": "video/mp4"}).json()
        vid, part_size, total = v["video_id"], v["part_size"], v["total_parts"]
        print(f"video {vid} · upload_id {v['upload_id'][:16]}… · {total} parts")
        first = list(range(1, max(1, total // 2) + 1))
        r1 = upload_parts(http, base, vid, sample, part_size, first)
        check(r1["verified"] == first and not r1["rejected"], f"先上傳 {len(first)} 個 part，server 用 ListParts 驗過 ETag")
        bad = http.post(f"{base}/v1/videos/{vid}/parts", json={"parts": [{"part_number": total, "etag": "deadbeef", "size": 1}]}).json()
        check(bad["rejected"] and not bad["verified"], "回報不存在的 part / 錯的 ETag → 拒絕")
        early = http.post(f"{base}/v1/videos/{vid}/complete")
        check(early.status_code == 409 if total > 1 else True, f"part 沒傳完就 complete → 409（缺 {total - len(first)} 個）")
        # ——「斷線」：client 什麼都不記得，只靠 server 的 chunk 狀態續傳
        st = http.get(f"{base}/v1/videos/{vid}/upload").json()
        remaining = [n for n in range(1, total + 1) if n not in set(st["done"])]
        check(st["done"] == first, f"續傳：server 記得已完成 {len(st['done'])} 個 part（{st['done_bytes'] / 1e6:.1f} MB），只傳剩下 {len(remaining)} 個")
        if remaining:
            upload_parts(http, base, vid, sample, part_size, remaining)
        c = http.post(f"{base}/v1/videos/{vid}/complete").json()
        check(c.get("status") in ("UPLOADED", "QUEUED", "PROCESSING"), f"CompleteMultipartUpload → {c.get('status')}")

        # ---------------------------------------------------- 2/3. 事件觸發 → DAG
        t0, killed, last = time.time(), None, ""
        while time.time() - t0 < a.timeout:
            t = http.get(f"{base}/v1/videos/{vid}/tasks").json()
            ts = t["tasks"]
            done = sum(1 for x in ts if x.get("status") == "DONE")
            line = f"    {t['status']:<10} {done}/{len(ts)} tasks"
            if line != last:
                print(line)
                last = line
            if a.kill_worker and not killed and t["status"] == "PROCESSING" and done >= 3:
                sysinfo = http.get(f"{base}/api/system").json()
                busy = [w for w in sysinfo["workers"] if w.get("running")]
                if busy:
                    killed = busy[0]["node_id"]
                    print(f"    💥 kill {killed}（正在跑 {len(busy[0]['running'])} 個 activity）")
                    subprocess.run(["docker", "compose", "kill", killed], cwd=ROOT, capture_output=True)
            if t["status"] in ("READY", "FAILED"):
                break
            time.sleep(1)
        elapsed = time.time() - t0
        info = http.get(f"{base}/v1/videos/{vid}").json()
        check(info["status"] == "READY", f"物件儲存事件 → Temporal DAG → READY（{elapsed:.1f}s，workflow {info.get('processing_ms')} ms）"
              + (f"；錯誤：{info.get('error')}" if info.get("error") else ""))
        trig = httpx.get(a.trigger + "/debug/state", timeout=5).json()
        check(trig["stats"].get("started", 0) >= 1, f"trigger 由事件啟動 workflow（stats {trig['stats']}）")
        dup = httpx.post(a.trigger + "/internal/s3-events", headers={"Authorization": "Bearer dev-token"}, json={
            "Records": [{"s3": {"bucket": {"name": "tube-raw"}, "object": {"key": f"raw/{vid}/source"}}}]}).json()
        check(dup["results"][0]["result"] == "duplicate", "重送同一個「上傳完成」事件 → duplicate（workflow id = video_id）")
        if killed:
            ts = http.get(f"{base}/v1/videos/{vid}/tasks").json()["tasks"]
            retried = [x for x in ts if (x.get("attempt") or 1) > 1]
            check(info["status"] == "READY" and retried,
                  f"kill {killed} 後影片照樣 READY；{len(retried)} 個 activity 被重試（例：{retried[0]['task'] if retried else '-'}）")
            subprocess.run(["docker", "compose", "start", killed], cwd=ROOT, capture_output=True)
        if info["status"] != "READY":
            print("FAIL")
            return 1

        # ---------------------------------------------------- 3. HLS 檔案
        master = http.get(f"{base}{info['manifest_url']}")
        check(master.status_code == 200 and "#EXT-X-STREAM-INF" in master.text,
              f"master.m3u8：{master.text.count('#EXT-X-STREAM-INF')} 種畫質 + {'音軌' if 'TYPE=AUDIO' in master.text else '無音軌'}")
        names = [ln.split("/")[0] for ln in master.text.splitlines() if ln.endswith("/index.m3u8") and not ln.startswith("#")]
        if "TYPE=AUDIO" in master.text:
            names.append("audio")
        from app.hls import parse_media_playlist  # noqa: E402
        cdn = []
        for n in names:
            pl = http.get(f"{base}/v/{vid}/{n}/index.m3u8").text
            segs = parse_media_playlist(pl)
            total_d = sum(d for d, _ in segs)
            u = f"{base}/v/{vid}/{n}/{segs[-1][1]}"
            h1 = http.get(u)
            h2 = http.get(u)
            cdn.append((h1.headers.get("x-cache-status"), h2.headers.get("x-cache-status")))
            check(abs(total_d - info["duration"]) < 0.6 and h1.status_code == 200 and "init.mp4" in pl,
                  f"{n:>6}: {len(segs)} segments、共 {total_d:.2f}s（影片 {info['duration']:.2f}s）、init.mp4 + fMP4")
        check(all(b == "HIT" for _, b in cdn), f"CDN（nginx proxy_cache）：同一個 segment 第二次 → HIT（{cdn[0]}）")

        # ---------------------------------------------------- 5. cache / views
        g1 = http.get(f"{base}/v1/videos/{vid}").json()
        g2 = http.get(f"{base}/v1/videos/{vid}").json()
        check(g2["cache"] == "hit", f"metadata cache-aside：{g1['cache']} → {g2['cache']}")
        for _ in range(7):
            http.post(f"{base}/v1/videos/{vid}/view")
        time.sleep(7)
        import boto3
        ddb = boto3.client("dynamodb", endpoint_url=a.dynamo, region_name="us-east-1",
                           aws_access_key_id="x", aws_secret_access_key="x")
        item = ddb.get_item(TableName="tube-local-videos", Key={"video_id": {"S": vid}})["Item"]
        db_views = int(item.get("views", {}).get("N", 0))
        check(db_views == 7, f"觀看數：Redis INCR ×7 → 批次 flush → DynamoDB views = {db_views}")
        print(f"\n  播放： {base}/#/watch/{vid}")
    print("PASS" if not failed else f"FAIL ({failed})")
    return 1 if failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8070")
    ap.add_argument("--trigger", default="http://localhost:8073")
    ap.add_argument("--dynamo", default="http://localhost:8102")
    ap.add_argument("--sample")
    ap.add_argument("--duration", type=int, default=30)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--title", default="Smoke test")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--kill-worker", action="store_true")
    sys.path.insert(0, ROOT)
    sys.exit(main(ap.parse_args()))
