"""demo 清理：只保留部分影片，其餘的從 DynamoDB / 物件儲存 / Redis 全部刪掉。

  docker compose exec api-1 python -m app.tools.prune --keep 10                 # 保留最新的 10 支 READY
  docker compose exec api-1 python -m app.tools.prune --keep-ids v_aaa,v_bbb    # 只保留指定的
  docker compose exec api-1 python -m app.tools.prune --delete-ids v_ccc,v_ddd  # 只刪指定的（k6 上傳壓測自己清理）
  ... --dry-run                                                                 # 只列出會刪什麼

每支被刪的影片：abort 未完成的 multipart → 刪 raw/{id}/、v/{id}/、work/{id}/ → 刪 videos / parts / tasks 的列 →
刪 Redis 快取與待寫回的觀看數。處理中的影片會先 terminate 它的 Temporal workflow。
CDN（nginx proxy_cache）裡的舊 segment 會留到過期；需要的話另外清 nginx 快取目錄。
"""
import argparse
import asyncio
import sys

from ..blob import MEDIA_BUCKET, RAW_BUCKET, blob
from ..store import store


async def _redis_cleanup(ids):
    from ..cache import redis
    r = redis()
    if r is None:
        return
    for vid in ids:
        await r.delete(f"video:{vid}", f"views:pending:{vid}", f"views:total:{vid}")
        await r.srem("views:dirty", vid)


async def _terminate(ids):
    from ..temporal import client
    c = await client()
    for vid in ids:
        try:
            await c.get_workflow_handle(vid).terminate(reason="pruned")
            print(f"  terminated workflow {vid}")
        except Exception:  # noqa: BLE001 —— 沒有在跑的 workflow
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--keep", type=int, help="保留最新的 N 支 READY 影片")
    g.add_argument("--keep-ids", help="逗號分隔，只保留這些 video_id")
    g.add_argument("--delete-ids", help="逗號分隔，只刪這些 video_id")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    vids = store.recent_videos(1000)
    if a.delete_ids:
        dels = set(a.delete_ids.split(","))
        keep = {v["video_id"] for v in vids if v["video_id"] not in dels}
    elif a.keep_ids:
        keep = set(a.keep_ids.split(","))
    else:
        keep = set([v["video_id"] for v in vids if v.get("status") == "READY"][:a.keep])   # recent_videos 已是新 → 舊
    drop = [v for v in vids if v["video_id"] not in keep]
    print(f"{len(vids)} 支影片：保留 {len(vids) - len(drop)}、刪除 {len(drop)}")
    for v in vids:
        print(f"  {'keep' if v['video_id'] in keep else 'DROP'}  {v['video_id']}  {v.get('status'):<10} {v.get('title', '')[:40]}")
    if a.dry_run or not drop:
        return 0

    busy = [v["video_id"] for v in drop if v.get("status") in ("QUEUED", "PROCESSING")]
    if busy:
        asyncio.run(_terminate(busy))
    b = blob()
    for v in drop:
        vid = v["video_id"]
        if v.get("status") == "UPLOADING" and v.get("upload_id"):
            try:
                b.abort_multipart(vid, v["upload_id"])
            except Exception:  # noqa: BLE001
                pass
        n = b.delete_prefix(RAW_BUCKET, f"raw/{vid}/") + b.delete_prefix(MEDIA_BUCKET, f"v/{vid}/") \
            + b.delete_prefix(MEDIA_BUCKET, f"work/{vid}/")
        rows = store.delete_video(vid)
        print(f"  deleted {vid}: {n} objects, rows {rows}")
    asyncio.run(_redis_cleanup([v["video_id"] for v in drop]))
    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
