# 知識庫原始檔（Markdown）。versioning：改壞了可以回到上一版
resource "aws_s3_bucket" "kb" {
  bucket_prefix = "${var.project}-kb-"
  force_destroy = true # demo
}

resource "aws_s3_bucket_versioning" "kb" {
  bucket = aws_s3_bucket.kb.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "kb" {
  bucket                  = aws_s3_bucket.kb.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "kb" {
  bucket = aws_s3_bucket.kb.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# S3 → EventBridge
resource "aws_s3_bucket_notification" "kb" {
  bucket      = aws_s3_bucket.kb.id
  eventbridge = true
}

# 處理失敗 3 次 → DLQ（monitoring 對 DLQ 有警報）
resource "aws_sqs_queue" "dlq" {
  name                      = "${var.project}-kb-events-dlq"
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "events" {
  name                       = "${var.project}-kb-events"
  visibility_timeout_seconds = 120 # = ingest.py 的 VisibilityTimeout
  receive_wait_time_seconds  = 20
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dlq.arn
    maxReceiveCount     = 3
  })
}

resource "aws_cloudwatch_event_rule" "kb" {
  name        = "${var.project}-kb-object-changes"
  description = "Knowledge base objects created / deleted"
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created", "Object Deleted"]
    detail = {
      bucket = { name = [aws_s3_bucket.kb.id] }
      object = { key = [{ suffix = ".md" }] }
    }
  })
}

resource "aws_cloudwatch_event_target" "kb" {
  rule = aws_cloudwatch_event_rule.kb.name
  arn  = aws_sqs_queue.events.arn
}

resource "aws_sqs_queue_policy" "events" {
  queue_url = aws_sqs_queue.events.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "EventBridgeToSqs"
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.events.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.kb.arn } }
    }]
  })
}

resource "aws_ssm_parameter" "kb_bucket" {
  name  = "${var.ssm_prefix}/KB_BUCKET"
  type  = "String"
  value = aws_s3_bucket.kb.id
}

resource "aws_ssm_parameter" "sqs_queue_url" {
  name  = "${var.ssm_prefix}/SQS_QUEUE_URL"
  type  = "String"
  value = aws_sqs_queue.events.url
}
