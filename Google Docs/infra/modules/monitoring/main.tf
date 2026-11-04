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
}

# ---------- App logs ----------
resource "aws_cloudwatch_log_group" "app" {
  name              = "/${var.project}/app"
  retention_in_days = 14
}

# ---------- Log metric filters（app 日誌 → 自訂指標）----------
# doc_handoff         ：doc server 把文件交給新 owner（app/docserver.py）。部署 / 縮容時會有一波，平時應為 0 → 只上 dashboard。
# seq_conflict        ：LWT INSERT IF NOT EXISTS 失敗 = 同一份文件同時有兩個 owner 搶同一個 seq（fencing 生效）→ 告警。
# op gap              ：載入時 ops 序號不連續（store 不一致）→ 必告警。
# kafka publish failed：owner 發 op 到 Redpanda 失敗（viewer 會靠跳號偵測從 Cassandra 補，編輯不受影響）。
# viewer gap          ：viewer 看到跳號 → 從 Cassandra 重載（publish 失敗 / consumer rebalance 的結果）。
# lease expired       ：etcd lease 過期後重新 register（etcd 抖動 / 節點卡住）。
locals {
  log_metrics = {
    DocHandoff         = "doc_handoff"
    SeqConflict        = "seq_conflict"
    OpGap              = "op gap"
    KafkaPublishFailed = "kafka publish failed"
    ViewerGapReload    = "viewer gap"
    LeaseExpired       = "lease expired"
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
resource "aws_cloudwatch_metric_alarm" "alb_unhealthy" {
  for_each = {
    gateway = var.gateway_tg_arn_suffix
    viewer  = var.viewer_tg_arn_suffix
  }
  alarm_name          = "${var.project}-alb-${each.key}-unhealthy-hosts"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  threshold           = 1
  namespace           = "AWS/ApplicationELB"
  metric_name         = "UnHealthyHostCount"
  period              = 60
  statistic           = "Maximum"
  dimensions          = { LoadBalancer = var.alb_arn_suffix, TargetGroup = each.value }
  alarm_actions       = local.actions
  ok_actions          = local.actions
}

# ALB 自己產生的 5xx（502/503/504：gateway / viewer 全掛 / 無健康 target / 握手逾時）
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

resource "aws_cloudwatch_metric_alarm" "asg_cpu" {
  for_each            = var.asg_names
  alarm_name          = "${var.project}-${each.key}-cpu-high"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  threshold           = 80
  namespace           = "AWS/EC2"
  metric_name         = "CPUUtilization"
  period              = 300
  statistic           = "Average"
  dimensions          = { AutoScalingGroupName = each.value }
  alarm_actions       = local.actions
}

# 自架的有狀態元件（demo 都是單點）：instance / system status check 失敗就通知
#   etcd      → LEASE_TTL_S 後 ring 變空，/ws 一律 1013
#   cassandra → 讀寫全失敗，編輯中斷
#   redpanda  → 只影響 viewer 即時推送（viewer 會從 Cassandra 補）
locals {
  stateful_instances = merge(
    { etcd = var.etcd_instance_id, redpanda = var.redpanda_instance_id },
    { for i, id in var.cassandra_instance_ids : "cassandra-${i}" => id },
  )
}

resource "aws_cloudwatch_metric_alarm" "stateful_status" {
  for_each            = local.stateful_instances
  alarm_name          = "${var.project}-${each.key}-status-check"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 2
  threshold           = 1
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed"
  period              = 60
  statistic           = "Maximum"
  dimensions          = { InstanceId = each.value }
  alarm_actions       = local.actions
  ok_actions          = local.actions
}

# Cassandra 是 burstable（t4g）時 CPU credit 用完會被降速 → LWT 延遲飆高
resource "aws_cloudwatch_metric_alarm" "cassandra_cpu" {
  for_each            = { for i, id in var.cassandra_instance_ids : "cassandra-${i}" => id }
  alarm_name          = "${var.project}-${each.key}-cpu-high"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 3
  threshold           = 80
  namespace           = "AWS/EC2"
  metric_name         = "CPUUtilization"
  period              = 300
  statistic           = "Average"
  dimensions          = { InstanceId = each.value }
  alarm_actions       = local.actions
}

# seq_conflict / op gap 出現就要查（單一寫入者保證被挑戰 / store 不一致）
resource "aws_cloudwatch_metric_alarm" "correctness" {
  for_each = {
    seq-conflict = "SeqConflict"
    op-gap       = "OpGap"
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

resource "aws_cloudwatch_metric_alarm" "kafka_publish_failed" {
  alarm_name          = "${var.project}-kafka-publish-failed"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  threshold           = 10
  namespace           = local.app_metric_ns
  metric_name         = "KafkaPublishFailed"
  period              = 300
  statistic           = "Sum"
  alarm_actions       = local.actions
  treat_missing_data  = "notBreaching"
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
          title  = "ALB 連線 / 5xx / healthy gateways / viewers",
          region = var.region,
          metrics = [
            ["AWS/ApplicationELB", "ActiveConnectionCount", "LoadBalancer", var.alb_arn_suffix, { stat = "Sum" }],
            [".", "HTTPCode_ELB_5XX_Count", ".", ".", { stat = "Sum" }],
            [".", "HealthyHostCount", "TargetGroup", var.gateway_tg_arn_suffix, "LoadBalancer", var.alb_arn_suffix],
            [".", "HealthyHostCount", "TargetGroup", var.viewer_tg_arn_suffix, "LoadBalancer", var.alb_arn_suffix],
          ]
        }
      },
      {
        type = "metric", x = 12, y = 0, width = 12, height = 6,
        properties = {
          title  = "App：doc_handoff / seq_conflict / op gap / kafka publish failed / viewer gap / lease expired",
          region = var.region,
          stat   = "Sum",
          metrics = [
            [local.app_metric_ns, "DocHandoff"],
            [".", "SeqConflict"],
            [".", "OpGap"],
            [".", "KafkaPublishFailed"],
            [".", "ViewerGapReload"],
            [".", "LeaseExpired"],
          ]
        }
      },
      {
        type = "metric", x = 0, y = 6, width = 12, height = 6,
        properties = {
          title   = "EC2 CPU（gateway / doc / viewer / gc）",
          region  = var.region,
          metrics = [for k, n in var.asg_names : ["AWS/EC2", "CPUUtilization", "AutoScalingGroupName", n, { label = k }]]
        }
      },
      {
        type = "metric", x = 12, y = 6, width = 12, height = 6,
        properties = {
          title  = "自架元件 CPU（etcd / Cassandra / Redpanda）",
          region = var.region,
          metrics = [
            for k, id in local.stateful_instances : ["AWS/EC2", "CPUUtilization", "InstanceId", id, { label = k }]
          ]
        }
      },
    ]
  })
}
