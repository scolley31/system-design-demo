data "aws_caller_identity" "current" {}

# ---------- 兩個 bucket（app/blob.py 的 key 規劃）----------
#   raw   : raw/{video_id}/source                     原始上傳（瀏覽器 multipart 直傳，presigned UploadPart）
#   media : v/{video_id}/master.m3u8、{rendition}/…   HLS 成品 + 縮圖（CloudFront OAC 讀 v/*）
#           work/{video_id}/…                         轉碼中間產物（finalize 後 worker 自己刪；lifecycle 2 天兜底）
# 名稱含帳號 ID → 全域唯一。兩個 bucket 都全私有（Block Public Access 全開）。
locals {
  account_id   = data.aws_caller_identity.current.account_id
  raw_bucket   = "${var.project}-raw-${local.account_id}"
  media_bucket = "${var.project}-media-${local.account_id}"
}

resource "aws_s3_bucket" "raw" {
  bucket        = local.raw_bucket
  force_destroy = var.force_destroy
}

resource "aws_s3_bucket" "media" {
  bucket        = local.media_bucket
  force_destroy = var.force_destroy
}

resource "aws_s3_bucket_public_access_block" "raw" {
  bucket                  = aws_s3_bucket.raw.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_public_access_block" "media" {
  bucket                  = aws_s3_bucket.media.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "raw" {
  bucket = aws_s3_bucket.raw.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_ownership_controls" "media" {
  bucket = aws_s3_bucket.media.id
  rule { object_ownership = "BucketOwnerEnforced" }
}

# SSE-S3（AES256）：不用 KMS CMK → presigned PUT / CloudFront OAC 都不需要額外的 kms 權限
resource "aws_s3_bucket_server_side_encryption_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "media" {
  bucket = aws_s3_bucket.media.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

# ---------- Lifecycle ----------
# raw：上傳到一半放棄的 multipart（已傳的 part 照樣計費、但 ListObjects 看不到）1 天後清掉。
#   ⚠ 這也代表「續傳」的期限是 1 天：超過後 S3 把 upload_id 作廢，ListParts 會 404。
resource "aws_s3_bucket_lifecycle_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id
  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

# media：work/ 中間產物 2 天過期（正常路徑 finalize 就刪了；workflow 失敗 / 中斷時的兜底）。
#   worker 的 upload_file 對大檔也會走 multipart → 一併清掉未完成的。
resource "aws_s3_bucket_lifecycle_configuration" "media" {
  bucket = aws_s3_bucket.media.id
  rule {
    id     = "expire-work"
    status = "Enabled"
    filter { prefix = "work/" }
    expiration { days = 2 }
  }
  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

# ---------- CORS（raw）----------
# 瀏覽器用 presigned URL 直接 PUT 每個 part 到 S3 regional endpoint（跨來源：頁面在 CloudFront 網域）。
# ETag 要 expose，前端才讀得到每個 part 的 ETag 回報給 api（api 再 ListParts 比對）。
# media 不需要 CORS：播放器從同一個 CloudFront 網域的 /v/* 拿 manifest / segment（same-origin）。
resource "aws_s3_bucket_cors_configuration" "raw" {
  bucket = aws_s3_bucket.raw.id
  cors_rule {
    allowed_methods = ["PUT"]
    allowed_origins = var.cors_allowed_origins
    allowed_headers = ["*"]
    expose_headers  = ["ETag"]
    max_age_seconds = 3000
  }
}

# ---------- 上傳完成事件：S3 → EventBridge → SQS → trigger ----------
# CompleteMultipartUpload 會產生 "Object Created"（reason = CompleteMultipartUpload）。
# 為什麼經 EventBridge 而不是 S3 → SQS 直連：S3 原生通知一個 bucket 只能有一組不重疊的 prefix/suffix 規則，
# EventBridge 可以多個消費者（之後加 Lambda / 稽核）各自訂閱；SQS 給 at-least-once + 重送 + DLQ。
resource "aws_s3_bucket_notification" "raw" {
  bucket      = aws_s3_bucket.raw.id
  eventbridge = true
}

# DLQ：同一則事件處理失敗 5 次（Temporal / DynamoDB 長時間不可用）→ 移到 DLQ，告警後人工 redrive
resource "aws_sqs_queue" "uploaded_dlq" {
  name                      = "${var.project}-uploaded-dlq"
  message_retention_seconds = 1209600 # 14 天
  sqs_managed_sse_enabled   = true
}

# visibility 60s：trigger 處理一則事件只是 GetItem + UpdateItem + StartWorkflow（毫秒級）；
# 失敗沒刪 → 60 秒後重送。receive_wait 20s = long polling（app/trigger.py 也指定 WaitTimeSeconds=20）。
resource "aws_sqs_queue" "uploaded" {
  name                       = "${var.project}-uploaded"
  visibility_timeout_seconds = 60
  message_retention_seconds  = 345600 # 4 天
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.uploaded_dlq.arn
    maxReceiveCount     = 5
  })
}

resource "aws_cloudwatch_event_rule" "uploaded" {
  name        = "${var.project}-raw-uploaded"
  description = "raw bucket: raw/{video_id}/source created -> SQS -> trigger"
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail = {
      bucket = { name = [aws_s3_bucket.raw.id] }
      # = compose 的 MinIO notification：prefix raw/ + suffix /source（trigger 端還會再驗一次 key 格式）
      object = { key = [{ wildcard = "raw/*/source" }] }
    }
  })
}

resource "aws_cloudwatch_event_target" "uploaded" {
  rule      = aws_cloudwatch_event_rule.uploaded.name
  target_id = "sqs"
  arn       = aws_sqs_queue.uploaded.arn
}

# 只有這條 EventBridge rule 能往 queue 送訊息
resource "aws_sqs_queue_policy" "uploaded" {
  queue_url = aws_sqs_queue.uploaded.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AllowEventBridgeRule"
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.uploaded.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.uploaded.arn } }
    }]
  })
}

# ---------- SSM（deploy-app.sh 讀進容器 env）----------
resource "aws_ssm_parameter" "raw_bucket" {
  name      = "${var.ssm_prefix}/RAW_BUCKET"
  type      = "String"
  value     = aws_s3_bucket.raw.id
  overwrite = true
}

resource "aws_ssm_parameter" "media_bucket" {
  name      = "${var.ssm_prefix}/MEDIA_BUCKET"
  type      = "String"
  value     = aws_s3_bucket.media.id
  overwrite = true
}

resource "aws_ssm_parameter" "sqs_queue_url" {
  name      = "${var.ssm_prefix}/SQS_QUEUE_URL"
  type      = "String"
  value     = aws_sqs_queue.uploaded.url
  overwrite = true
}
