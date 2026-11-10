"""compose 的一次性初始化（init 容器）：DynamoDB Local 建表 + MinIO bucket / lifecycle / 事件通知。

正式版：表、bucket、lifecycle、S3 → EventBridge → SQS 都由 Terraform 建，app 沒有這些權限。

  python -m app.tools.ensure_infra
"""
import json
import sys
import time

from ..blob import MEDIA_BUCKET, RAW_BUCKET, blob
from ..store import store

# MinIO 的 webhook target ARN（target 名稱 "tube" 由 MinIO 的環境變數 MINIO_NOTIFY_WEBHOOK_*_TUBE 定義）
WEBHOOK_ARN = "arn:minio:sqs::TUBE:webhook"


def _retry(fn, what, n=60):
    for i in range(n):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            print(f"waiting for {what} ({i + 1}/{n}): {type(e).__name__}: {str(e)[:120]}")
            time.sleep(1)
    raise RuntimeError(f"{what} not ready")


def ensure_buckets() -> None:
    s3 = blob().s3
    existing = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    for b in (RAW_BUCKET, MEDIA_BUCKET):
        if b not in existing:
            s3.create_bucket(Bucket=b)
            print(f"bucket created: {b}")
    # 未完成的 multipart（上傳到一半放棄）：AWS 用 lifecycle AbortIncompleteMultipartUpload（Terraform 設）；
    # MinIO 不支援這條規則，改由 MINIO_API_STALE_UPLOADS_EXPIRY（預設 24h）自動清。轉碼中間產物 2 天過期
    s3.put_bucket_lifecycle_configuration(Bucket=MEDIA_BUCKET, LifecycleConfiguration={"Rules": [
        {"ID": "expire-work", "Status": "Enabled", "Filter": {"Prefix": "work/"}, "Expiration": {"Days": 2}}]})
    # 成品只開放 v/*（CDN origin）；work/ 中間產物與 raw 原片都不公開。AWS 上改成 CloudFront OAC（bucket 全私有）
    s3.put_bucket_policy(Bucket=MEDIA_BUCKET, Policy=json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Principal": {"AWS": ["*"]}, "Action": ["s3:GetObject"],
         "Resource": [f"arn:aws:s3:::{MEDIA_BUCKET}/v/*"]}]}))
    # 上傳完成（CompleteMultipartUpload）→ ObjectCreated 事件 → trigger
    s3.put_bucket_notification_configuration(Bucket=RAW_BUCKET, NotificationConfiguration={"QueueConfigurations": [
        {"Id": "uploaded", "QueueArn": WEBHOOK_ARN, "Events": ["s3:ObjectCreated:*"],
         "Filter": {"Key": {"FilterRules": [{"Name": "prefix", "Value": "raw/"},
                                            {"Name": "suffix", "Value": "/source"}]}}}]})
    print("lifecycle + notification configured:",
          json.dumps(s3.get_bucket_notification_configuration(Bucket=RAW_BUCKET).get("QueueConfigurations", [])))


def main() -> int:
    created = _retry(store.ensure_tables, "DynamoDB Local")
    print(f"tables ready (created: {created or 'none'})")
    _retry(ensure_buckets, "MinIO")
    return 0


if __name__ == "__main__":
    sys.exit(main())
