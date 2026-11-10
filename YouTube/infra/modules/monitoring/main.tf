terraform {
  required_providers {
    aws = {
      source                = "hashicorp/aws"
      configuration_aliases = [aws.us_east_1] # CloudFront 指標在 us-east-1
    }
  }
}

# ---------- SNS（email 通知）----------
resource "aws_sns_topic" "alerts" {
  name = "${var.project}-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email # ⚠ 建立後需收信點確認才生效
}

locals {
  actions       = [aws_sns_topic.alerts.arn]
  app_metric_ns = "${var.project}/app"
  queue_dims    = { TaskQueue = var.task_queue }
}

# ---------- Log groups ----------
# /tube/app：api / trigger / metrics / worker 容器（awslogs driver，stream = <container>/<instance-id>）
# /tube/temporal：Temporal server + UI
resource "aws_cloudwatch_log_group" "app" {
  name              = "/${var.project}/app"
  retention_in_days = 14
}

resource "aws_cloudwatch_log_group" "temporal" {
  name              = "/${var.project}/temporal"
  retention_in_days = 7
}

# ---------- Log metric filters（app 日誌 → 自訂指標）----------
# sqs event failed    ：trigger 處理上傳完成事件失敗（Temporal / DynamoDB 不可用）→ 訊息留在 SQS 重送
# sqs receive error   ：trigger 收 SQS 失敗（權限 / 網路）
# worker stopped      ：Temporal worker 迴圈異常結束（容器還活著但不再接任務！）→ 告警
# view flush failed   ：觀看數寫回 DynamoDB 失敗（數字會還回 Redis，下一輪再試）
# redis get failed    ：Redis 不可用，讀 metadata 降級直打 DynamoDB
# task status write   ：DAG 節點狀態寫 DynamoDB 失敗（只影響 UI 進度，不影響處理）
# unhandled exception ：api 未處理例外（500）
# video_ready         ：影片處理完成（吞吐量）
locals {
  log_metrics = {
    SqsEventFailed      = "sqs event failed"
    SqsReceiveError     = "sqs receive error"
    WorkerStopped       = "worker stopped"
    ViewFlushFailed     = "view flush failed"
    RedisFallback       = "redis get failed"
    TaskStatusWriteFail = "task status write failed"
    UnhandledException  = "unhandled exception"
    VideoReady          = "video_ready"
  }
}

resource "aws_cloudwatch_log_metric_filter" "app" {
  for_each       = local.log_metrics
  name           = "${var.project}-${replace(each.value, " ", "_")}"
  log_group_name = aws_cloudwatch_log_group.app.name
  pattern        = "\"${each.value}\""

  metric_transformation {
    name          = each.key
    namespace     = local.app_metric_ns
    value         = "1"
    default_value = "0"
  }
}

# ---------- Alarms（→ SNS）----------
resource "aws_cloudwatch_metric_alarm" "api_unhealthy" {
  alarm_name          = "${var.project}-api-unhealthy-hosts"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  threshold           = 0
  namespace           = "AWS/ApplicationELB"
  metric_name         = "UnHealthyHostCount"
  period              = 60
  statistic           = "Maximum"
  dimensions          = { LoadBalancer = var.alb_arn_suffix, TargetGroup = var.api_tg_arn_suffix }
  alarm_actions       = local.actions
  ok_actions          = local.actions
}

# ALB 自己產生的 5xx（502/503/504：api 全掛 / 無健康 target）
resource "aws_cloudwatch_metric_alarm" "alb_5xx" {
  alarm_name          = "${var.project}-alb-elb-5xx"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 5
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_ELB_5XX_Count"
  period              = 300
  statistic           = "Sum"
  dimensions          = { LoadBalancer = var.alb_arn_suffix }
  alarm_actions       = local.actions
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "api_cpu" {
  alarm_name          = "${var.project}-api-cpu-high"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  threshold           = 80
  namespace           = "AWS/EC2"
  metric_name         = "CPUUtilization"
  period              = 300
  statistic           = "Average"
  dimensions          = { AutoScalingGroupName = var.asg_names["api"] }
  alarm_actions       = local.actions
}

# worker 已經擴到 max 了 backlog 還是很久不消（轉碼跟不上上傳 / worker 起不來）→ 通知
resource "aws_cloudwatch_metric_alarm" "backlog_stuck" {
  alarm_name          = "${var.project}-temporal-backlog-stuck"
  alarm_description   = "Temporal task queue backlog 持續 30 分鐘 > ${var.backlog_alarm_threshold}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 6
  threshold           = var.backlog_alarm_threshold
  namespace           = var.metrics_namespace
  metric_name         = "TotalBacklog"
  dimensions          = local.queue_dims
  period              = 300
  statistic           = "Minimum"
  alarm_actions       = local.actions
  treat_missing_data  = "notBreaching"
}

# publisher 沒在發指標 = worker ASG 失去擴縮訊號（api 全掛 / Temporal 掛掉 / publisher crash）
resource "aws_cloudwatch_metric_alarm" "metrics_missing" {
  alarm_name          = "${var.project}-queue-metrics-missing"
  alarm_description   = "queue_metrics.py 15 分鐘沒有發 RunningWorkflows → worker auto scaling 失效"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 3
  threshold           = 1
  namespace           = var.metrics_namespace
  metric_name         = "RunningWorkflows"
  dimensions          = local.queue_dims
  period              = 300
  statistic           = "SampleCount"
  alarm_actions       = local.actions
  ok_actions          = local.actions
  treat_missing_data  = "breaching"
}

# 上傳完成事件：DLQ 有東西 = 同一則事件失敗 5 次 → 那支影片卡在 UPLOADED，要人工 redrive
resource "aws_cloudwatch_metric_alarm" "dlq" {
  alarm_name          = "${var.project}-uploaded-dlq-not-empty"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  period              = 300
  statistic           = "Maximum"
  dimensions          = { QueueName = var.dlq_name }
  alarm_actions       = local.actions
  treat_missing_data  = "notBreaching"
}

# 主 queue 最舊訊息 > 5 分鐘 = trigger 沒在消費（api instance 全掛 / 權限錯）
resource "aws_cloudwatch_metric_alarm" "queue_age" {
  alarm_name          = "${var.project}-uploaded-queue-stale"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 300
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  period              = 300
  statistic           = "Maximum"
  dimensions          = { QueueName = var.queue_name }
  alarm_actions       = local.actions
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "app_errors" {
  for_each = {
    worker-stopped   = "WorkerStopped"
    sqs-event-failed = "SqsEventFailed"
  }
  alarm_name          = "${var.project}-${each.key}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 0
  namespace           = local.app_metric_ns
  metric_name         = each.value
  period              = 300
  statistic           = "Sum"
  alarm_actions       = local.actions
  treat_missing_data  = "notBreaching"
}

# Temporal（demo 單點）：instance / system status check 失敗 → 新影片停在 QUEUED、DAG 暫停
resource "aws_cloudwatch_metric_alarm" "temporal_status" {
  alarm_name          = "${var.project}-temporal-status-check"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  threshold           = 1
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed"
  period              = 60
  statistic           = "Maximum"
  dimensions          = { InstanceId = var.temporal_instance_id }
  alarm_actions       = local.actions
  ok_actions          = local.actions
}

# RDS（Temporal 持久層）：db.t4g.micro 是 burstable，CPU credit 用完會降速；磁碟滿了 Temporal 直接停擺
resource "aws_cloudwatch_metric_alarm" "rds_cpu" {
  alarm_name          = "${var.project}-rds-cpu-high"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  threshold           = 80
  namespace           = "AWS/RDS"
  metric_name         = "CPUUtilization"
  period              = 300
  statistic           = "Average"
  dimensions          = { DBInstanceIdentifier = var.rds_instance_id }
  alarm_actions       = local.actions
}

resource "aws_cloudwatch_metric_alarm" "rds_storage" {
  alarm_name          = "${var.project}-rds-free-storage-low"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 1
  threshold           = 2147483648 # 2 GiB
  namespace           = "AWS/RDS"
  metric_name         = "FreeStorageSpace"
  period              = 300
  statistic           = "Minimum"
  dimensions          = { DBInstanceIdentifier = var.rds_instance_id }
  alarm_actions       = local.actions
}

# CloudFront 指標在 us-east-1
resource "aws_cloudwatch_metric_alarm" "cloudfront_5xx" {
  provider            = aws.us_east_1
  alarm_name          = "${var.project}-cloudfront-5xx-rate"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 5
  namespace           = "AWS/CloudFront"
  metric_name         = "5xxErrorRate"
  period              = 300
  statistic           = "Average"
  dimensions          = { DistributionId = var.cloudfront_distribution_id, Region = "Global" }
  alarm_actions       = local.actions
  treat_missing_data  = "notBreaching"
}

# ---------- Dashboard ----------
resource "aws_cloudwatch_dashboard" "main" {
  dashboard_name = "${var.project}-overview"
  dashboard_body = jsonencode({
    widgets = [
      {
        type = "metric", x = 0, y = 0, width = 12, height = 6,
        properties = {
          title  = "Temporal task queue（backlog / running workflows）vs worker 台數",
          region = var.region,
          stat   = "Maximum",
          period = 60,
          metrics = [
            [var.metrics_namespace, "TotalBacklog", "TaskQueue", var.task_queue],
            [".", "ActivityBacklog", ".", "."],
            [".", "WorkflowBacklog", ".", "."],
            [".", "RunningWorkflows", ".", "."],
            [".", "ActivityPollers", ".", "."],
            ["AWS/AutoScaling", "GroupInServiceInstances", "AutoScalingGroupName", var.asg_names["worker"], { yAxis = "right", label = "worker in service" }],
            [".", "GroupDesiredCapacity", ".", ".", { yAxis = "right", label = "worker desired" }],
          ]
        }
      },
      {
        type = "metric", x = 12, y = 0, width = 12, height = 6,
        properties = {
          title  = "上傳完成事件（SQS）/ 處理完成 / trigger 失敗",
          region = var.region,
          stat   = "Sum",
          period = 300,
          metrics = [
            ["AWS/SQS", "NumberOfMessagesReceived", "QueueName", var.queue_name],
            [".", "ApproximateNumberOfMessagesVisible", ".", var.dlq_name, { stat = "Maximum", label = "DLQ visible" }],
            [local.app_metric_ns, "VideoReady"],
            [".", "SqsEventFailed"],
            [".", "WorkerStopped"],
          ]
        }
      },
      {
        type = "metric", x = 0, y = 6, width = 12, height = 6,
        properties = {
          title  = "ALB request / 5xx / healthy api",
          region = var.region,
          metrics = [
            ["AWS/ApplicationELB", "RequestCount", "LoadBalancer", var.alb_arn_suffix, { stat = "Sum" }],
            [".", "HTTPCode_ELB_5XX_Count", ".", ".", { stat = "Sum" }],
            [".", "HTTPCode_Target_5XX_Count", ".", ".", { stat = "Sum" }],
            [".", "HealthyHostCount", "TargetGroup", var.api_tg_arn_suffix, "LoadBalancer", var.alb_arn_suffix],
          ]
        }
      },
      {
        type = "metric", x = 12, y = 6, width = 12, height = 6,
        properties = {
          title  = "CPU（api / worker ASG、Temporal、RDS）",
          region = var.region,
          stat   = "Average",
          metrics = concat(
            [for k, n in var.asg_names : ["AWS/EC2", "CPUUtilization", "AutoScalingGroupName", n, { label = k }]],
            [
              ["AWS/EC2", "CPUUtilization", "InstanceId", var.temporal_instance_id, { label = "temporal" }],
              ["AWS/RDS", "CPUUtilization", "DBInstanceIdentifier", var.rds_instance_id, { label = "rds" }],
            ]
          )
        }
      },
      {
        type = "metric", x = 0, y = 12, width = 12, height = 6,
        properties = {
          title  = "CloudFront（requests / cache hit rate / bytes out）",
          region = "us-east-1",
          metrics = [
            ["AWS/CloudFront", "Requests", "Region", "Global", "DistributionId", var.cloudfront_distribution_id, { stat = "Sum" }],
            [".", "BytesDownloaded", ".", ".", ".", ".", { stat = "Sum", yAxis = "right" }],
          ]
        }
      },
      {
        type = "metric", x = 12, y = 12, width = 12, height = 6,
        properties = {
          title  = "Redis（ElastiCache）/ cache 降級",
          region = var.region,
          metrics = [
            ["AWS/ElastiCache", "CurrConnections", "CacheClusterId", var.redis_cluster_id, { stat = "Maximum" }],
            [".", "CacheHits", ".", ".", { stat = "Sum" }],
            [".", "CacheMisses", ".", ".", { stat = "Sum" }],
            [local.app_metric_ns, "RedisFallback", { stat = "Sum" }],
          ]
        }
      },
    ]
  })
}
