"""物件儲存（S3 / MinIO）。PDF：影片 > 10MB、不需要 SQL 查詢 → blob storage；client 直傳，不經過我們的 service。

兩個 client：
- _s3：服務端自己打 S3（CreateMultipartUpload / ListParts / Complete、worker 讀寫物件）
- _pub：只用來「在本地」產生 presigned URL（不打網路）。簽章包含 host → 要用瀏覽器看得到的位址
  （compose：http://localhost:9100；AWS：S3 regional endpoint）

key 規劃：
  raw:   tube-raw/raw/{video_id}/source          原始上傳（multipart）
  media: tube-media/v/{video_id}/master.m3u8     primary manifest
         tube-media/v/{video_id}/{rendition}/index.m3u8 + init.mp4 + seg_00000.m4s …
         tube-media/v/{video_id}/audio/…、thumb.jpg
         tube-media/work/{video_id}/…            轉碼中間產物（finalize 後刪掉）
"""
import math

from .config import (AWS_REGION, MAX_UPLOAD_GB, MEDIA_BUCKET, PART_SIZE_MB, PRESIGN_TTL_S, RAW_BUCKET, S3_ENDPOINT,
                     S3_PUBLIC_ENDPOINT)

MIN_PART = 5 * 1024 * 1024
MAX_PARTS = 10_000


def raw_key(video_id: str) -> str:
    return f"raw/{video_id}/source"


def video_id_from_raw_key(key: str) -> str | None:
    parts = key.split("/")
    return parts[1] if len(parts) == 3 and parts[0] == "raw" and parts[2] == "source" else None


def plan_parts(size: int, part_mb: int = PART_SIZE_MB) -> tuple[int, int]:
    """(part_size, total_parts)：預設 8MB；檔案大到會超過 10,000 個 part 時把 part 放大（S3 限制）。"""
    if size <= 0:
        raise ValueError("size must be > 0")
    if size > MAX_UPLOAD_GB * 1024 ** 3:
        raise ValueError(f"file larger than {MAX_UPLOAD_GB}GB")
    part = max(MIN_PART, part_mb * 1024 * 1024)
    if math.ceil(size / part) > MAX_PARTS:
        part = math.ceil(size / MAX_PARTS / (1024 * 1024)) * 1024 * 1024
    return part, math.ceil(size / part)


def _client(endpoint: str | None):
    import boto3
    from botocore.config import Config
    # MinIO：path-style。AWS：virtual-hosted + 區域 endpoint（"auto" 會簽成全域 <bucket>.s3.amazonaws.com，
    # 新建的 bucket 頭 24h 會回 307，而瀏覽器的 CORS 預檢不跟 redirect → 直傳失敗）
    cfg = Config(signature_version="s3v4", s3={"addressing_style": "path" if endpoint else "virtual"},
                 retries={"max_attempts": 5, "mode": "standard"})
    kw = {"endpoint_url": endpoint} if endpoint else {}
    return boto3.client("s3", region_name=AWS_REGION, config=cfg, **kw)


class Blob:
    def __init__(self):
        self._s3 = _client(S3_ENDPOINT)
        self._pub = _client(S3_PUBLIC_ENDPOINT or None)

    @property
    def s3(self):
        return self._s3

    # ------------------------------------------------------------ multipart（PDF 深入探討 2 的 1–4 步）
    def create_multipart(self, video_id: str, content_type: str) -> str:
        r = self._s3.create_multipart_upload(Bucket=RAW_BUCKET, Key=raw_key(video_id), ContentType=content_type,
                                             Metadata={"video_id": video_id})
        return r["UploadId"]

    def presign_part(self, video_id: str, upload_id: str, part_number: int) -> str:
        """本地計算簽章，不打 S3。"""
        return self._pub.generate_presigned_url(
            "upload_part", ExpiresIn=PRESIGN_TTL_S,
            Params={"Bucket": RAW_BUCKET, "Key": raw_key(video_id), "UploadId": upload_id, "PartNumber": part_number})

    def list_parts(self, video_id: str, upload_id: str) -> dict[int, dict]:
        out, marker = {}, 0
        while True:
            r = self._s3.list_parts(Bucket=RAW_BUCKET, Key=raw_key(video_id), UploadId=upload_id,
                                    PartNumberMarker=marker, MaxParts=1000)
            for p in r.get("Parts", []):
                out[p["PartNumber"]] = {"etag": p["ETag"].strip('"'), "size": p["Size"]}
            if not r.get("IsTruncated"):
                return out
            marker = r["NextPartNumberMarker"]

    def complete_multipart(self, video_id: str, upload_id: str, parts: dict[int, str]) -> str:
        r = self._s3.complete_multipart_upload(
            Bucket=RAW_BUCKET, Key=raw_key(video_id), UploadId=upload_id,
            MultipartUpload={"Parts": [{"PartNumber": n, "ETag": f'"{e}"'} for n, e in sorted(parts.items())]})
        return r.get("ETag", "").strip('"')

    def abort_multipart(self, video_id: str, upload_id: str) -> None:
        self._s3.abort_multipart_upload(Bucket=RAW_BUCKET, Key=raw_key(video_id), UploadId=upload_id)

    # ------------------------------------------------------------ worker 用
    def source_url(self, video_id: str, ttl: int = 6 * 3600) -> str:
        """給 ffmpeg / ffprobe 直接用 HTTP Range 讀原片（不必先整支下載到本機）。用服務端 endpoint。"""
        return self._s3.generate_presigned_url("get_object", ExpiresIn=ttl,
                                               Params={"Bucket": RAW_BUCKET, "Key": raw_key(video_id)})

    def put_file(self, bucket: str, key: str, path: str, content_type: str, cache: str | None = None) -> int:
        import os
        extra = {"ContentType": content_type}
        if cache:
            extra["CacheControl"] = cache
        self._s3.upload_file(path, bucket, key, ExtraArgs=extra)
        return os.path.getsize(path)

    def get_file(self, bucket: str, key: str, path: str) -> None:
        self._s3.download_file(bucket, key, path)

    def delete_prefix(self, bucket: str, prefix: str) -> int:
        n = 0
        for page in self._s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            for i in range(0, len(keys), 1000):
                self._s3.delete_objects(Bucket=bucket, Delete={"Objects": keys[i:i + 1000], "Quiet": True})
                n += len(keys[i:i + 1000])
        return n

    def head(self, bucket: str, key: str) -> dict | None:
        try:
            return self._s3.head_object(Bucket=bucket, Key=key)
        except Exception:  # noqa: BLE001
            return None


_blob: Blob | None = None


def blob() -> Blob:
    global _blob
    if _blob is None:
        _blob = Blob()
    return _blob


__all__ = ["blob", "plan_parts", "raw_key", "video_id_from_raw_key", "RAW_BUCKET", "MEDIA_BUCKET"]
