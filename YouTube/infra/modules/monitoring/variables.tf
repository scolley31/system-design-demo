variable "project" { type = string }
variable "region" { type = string }
variable "alert_email" { type = string }

# 各資源識別子（從其他 module 輸出傳入）
variable "alb_arn_suffix" { type = string }
variable "api_tg_arn_suffix" { type = string }
variable "asg_names" { type = map(string) } # { api, worker }
variable "temporal_instance_id" { type = string }
variable "rds_instance_id" { type = string }
variable "redis_cluster_id" { type = string }
variable "queue_name" { type = string }
variable "dlq_name" { type = string }
variable "cloudfront_distribution_id" { type = string }

# queue_metrics.py 發的指標
variable "metrics_namespace" { type = string }
variable "task_queue" { type = string }

# backlog 持續 30 分鐘高於此值 → 通知（worker 擴到 max 也消不掉）
variable "backlog_alarm_threshold" {
  type    = number
  default = 200
}
