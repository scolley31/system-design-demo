variable "project" { type = string }
variable "region" { type = string }
variable "vpc_id" { type = string }
variable "private_subnet_ids" { type = list(string) }
variable "api_sg_id" { type = string }
variable "worker_sg_id" { type = string }
variable "ssm_prefix" { type = string }

# --- 資料模組的 ARN（IAM 最小權限）---
variable "raw_bucket_arn" { type = string }
variable "media_bucket_arn" { type = string }
variable "sqs_queue_arn" { type = string }
variable "dynamodb_table_and_index_arns" { type = list(string) }

# 資料模組寫入的 SSM 參數名（只用來讓 ASG 晚於這些參數建立：開機時的 deploy-app.sh 要讀得到）
variable "data_ssm_params" { type = list(string) }

# --- api ASG（api + trigger + metrics publisher）---
variable "api_instance_type" { type = string }
variable "api_asg_min_size" { type = number }
variable "api_asg_max_size" { type = number }
variable "api_asg_desired_capacity" { type = number }

# --- worker ASG ---
variable "worker_instance_types" { type = list(string) } # 第一個 = launch template 預設；其餘是 Spot 備選
variable "worker_asg_min_size" { type = number }
variable "worker_asg_max_size" { type = number }
variable "worker_on_demand_percentage" { type = number } # 0 = 全 Spot；100 = 全 on-demand
variable "worker_root_volume_gb" { type = number }
variable "worker_scale_out_backlog_step" { type = number }
variable "worker_scale_in_idle_minutes" { type = number }

# --- 擴縮訊號（infra/scripts/queue_metrics.py）---
variable "metrics_namespace" { type = string }
variable "metrics_interval_s" { type = number }
variable "task_queue" { type = string } # = app/config.py 的 TASK_QUEUE（指標的 dimension）

# --- App 設定（注入容器 env；見 app/config.py）---
variable "allow_debug" { type = bool }
variable "debug_overlay" { type = bool }
variable "auth_enabled" { type = bool }
variable "max_concurrent_activities" { type = number }
variable "x264_preset" { type = string }
variable "temporal_ui_url" { type = string }
variable "s3_endpoint" { type = string } # "" = 不設（boto3 預設 endpoint）
