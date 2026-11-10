variable "project" {
  type    = string
  default = "tube"
}

variable "region" {
  type    = string
  default = "ap-northeast-1"
}

variable "azs" {
  type    = list(string)
  default = ["ap-northeast-1a", "ap-northeast-1c"]
}

# 不與 Messenger（10.0.0.0/16）、Google Docs（10.20.0.0/16）重疊 → 之後要 VPC peering 也沒問題
variable "vpc_cidr" {
  type    = string
  default = "10.30.0.0/16"
}

variable "public_subnet_cidrs" {
  type    = list(string)
  default = ["10.30.0.0/24", "10.30.1.0/24"]
}

variable "private_subnet_cidrs" {
  type    = list(string)
  default = ["10.30.10.0/24", "10.30.11.0/24"]
}

# 成本控制：true = 單一 NAT（省錢，犧牲 AZ 容錯）。S3 / DynamoDB 走 gateway endpoint，不經 NAT。
variable "single_nat_gateway" {
  type    = bool
  default = true
}

# --- DynamoDB（app/store.py）---
# DYNAMO_TABLE_PREFIX：表名 = <prefix>videos / parts / tasks
variable "dynamo_table_prefix" {
  type    = string
  default = "tube-prod-"
}

variable "dynamo_point_in_time_recovery" {
  type    = bool
  default = false
}

# --- S3 ---
# true：terraform destroy 時連同影片一起刪（demo 方便）；正式環境設 false
variable "s3_force_destroy" {
  type    = bool
  default = true
}

# raw bucket CORS 額外允許的 Origin（CloudFront 網址會自動加入）。例：["https://video.example.com"]
variable "extra_cors_origins" {
  type    = list(string)
  default = []
}

# true → 容器設 S3_ENDPOINT=https://s3.<region>.amazonaws.com（path-style regional endpoint）。
# 預設 false：app/blob.py 在沒有 endpoint 時用 addressing_style="virtual" + AWS_REGION
#   → presigned URL 是 https://<bucket>.s3.<region>.amazonaws.com/...（regional，不會遇到 global endpoint 對新 bucket
#   回 307、瀏覽器 CORS preflight 不跟 redirect 的問題）。保留這個開關給想強制 path-style 的情況。
variable "s3_regional_endpoint" {
  type    = bool
  default = false
}

# --- ElastiCache Redis（app/cache.py）---
variable "redis_node_type" {
  type    = string
  default = "cache.t4g.micro"
}

# --- Temporal（自架 EC2 + RDS PostgreSQL）---
variable "temporal_instance_type" {
  type    = string
  default = "t4g.small" # 2 vCPU / 2GB；單 process 跑 frontend / history / matching / worker + UI
}

variable "temporal_db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "temporal_namespace_retention" {
  type    = string
  default = "72h"
}

# --- api ASG（api + trigger + queue metrics publisher，同一台）---
variable "api_instance_type" {
  type    = string
  default = "t4g.small" # ARM (Graviton)
}

# ≥ 2：CI/CD 一次換一半時另一半還在服務；trigger 也同時有兩個在收 SQS
variable "api_asg_min_size" {
  type    = number
  default = 2
}

variable "api_asg_max_size" {
  type    = number
  default = 4
}

variable "api_asg_desired_capacity" {
  type    = number
  default = 2
}

# --- worker ASG（Temporal worker + ffmpeg，依 task queue backlog 擴縮）---
# 第一個 = 預設機型；其餘是 Spot 備選（都要 arm64：映像是 linux/arm64）
variable "worker_instance_types" {
  type    = list(string)
  default = ["c7g.large", "c6g.large", "m7g.large"]
}

# 0 = 閒置時一台都不開（新影片要等 worker 開機 ~2–3 分鐘才開始處理）；1 = 永遠有一台熱的
variable "worker_asg_min_size" {
  type    = number
  default = 0
}

variable "worker_asg_max_size" {
  type    = number
  default = 4
}

# 0 = 全 Spot（中斷 → Temporal heartbeat 逾時後重排 activity）；100 = 全 on-demand
variable "worker_on_demand_percentage" {
  type    = number
  default = 0
  validation {
    condition     = var.worker_on_demand_percentage >= 0 && var.worker_on_demand_percentage <= 100
    error_message = "worker_on_demand_percentage 需介於 0–100。"
  }
}

variable "worker_root_volume_gb" {
  type    = number
  default = 40
}

# 每台 worker 同時跑幾個 activity（MAX_CONCURRENT_ACTIVITIES）。c7g.large = 2 vCPU → 2（ffmpeg 吃滿 CPU）
variable "max_concurrent_activities" {
  type    = number
  default = 2
}

# scale-out 級距：backlog (0, step) → +1、[step, 4·step) → +2、≥ 4·step → +4
variable "worker_scale_out_backlog_step" {
  type    = number
  default = 10
}

# 沒有在跑的 workflow 也沒有 backlog 持續幾分鐘 → 縮回 min
variable "worker_scale_in_idle_minutes" {
  type    = number
  default = 10
}

# queue_metrics.py 多久發一次（CloudWatch 標準解析度 60 秒；30 秒發一次 → 每分鐘至少一點）
variable "metrics_interval_s" {
  type    = number
  default = 30
}

# --- App 設定（注入容器 env；對應 app/config.py）---
# /api/debug/kill-worker 等除錯端點（ALLOW_DEBUG）。對外環境預設關閉。
variable "allow_debug" {
  type    = bool
  default = false
}

# 把畫質名稱燒進畫面（看得出 ABR 切換）。demo 想展示 ABR 時打開。
variable "debug_overlay" {
  type    = bool
  default = false
}

variable "x264_preset" {
  type    = string
  default = "veryfast"
}

# demo 頁「在 Temporal UI 看這個 workflow」的連結前綴。UI 不對外；
# 若大家都用 SSM port forwarding 到本機 8079（見 README），可設 "http://localhost:8079"。
variable "temporal_ui_url" {
  type    = string
  default = ""
}

# AUTH_ENABLED：true → 上傳相關 /v1/videos* 必須帶 Authorization: Bearer <Cognito id token>。
# demo 預設 false；Cognito 資源照建。⚠ 目前前端不會送 token，開了上傳會 401。
variable "auth_enabled" {
  type    = bool
  default = false
}

# --- CI/CD ---
variable "github_repo" {
  type    = string
  default = "scolley31/system-design-demo"
}

# 一個帳號只能有一個 GitHub OIDC provider；Messenger / Google Docs 等 demo 已建過時設 false 並給 ARN。
variable "create_oidc_provider" {
  type    = bool
  default = true
}

variable "existing_oidc_provider_arn" {
  type    = string
  default = ""
}

# --- CDN / Rate limiting（WAF on CloudFront）---
variable "cloudfront_price_class" {
  type    = string
  default = "PriceClass_200"
}

# 上傳頁每 0.7 秒輪詢 DAG 進度 → 一個分頁 5 分鐘 ~430 次 /v1/*
variable "waf_rate_limit_api" {
  type    = number
  default = 2000 # per-IP / 5 分（/api/* + /v1/*）
}

# 看影片：每 4 秒 video + audio 各一個 segment → 一個分頁 5 分鐘 ~150 次 /v/*
variable "waf_rate_limit_global" {
  type    = number
  default = 6000 # per-IP / 5 分（全域，含 /v/*）
}

# --- Monitoring / Alerting ---
variable "alert_email" {
  type    = string
  default = "scolley31@gmail.com" # SNS 告警通知信箱（建立後需點確認信）
}
