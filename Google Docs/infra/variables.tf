variable "project" {
  type    = string
  default = "gdocs"
}

variable "region" {
  type    = string
  default = "ap-northeast-1"
}

variable "azs" {
  type    = list(string)
  default = ["ap-northeast-1a", "ap-northeast-1c"]
}

variable "vpc_cidr" {
  type    = string
  default = "10.20.0.0/16"
}

variable "public_subnet_cidrs" {
  type    = list(string)
  default = ["10.20.0.0/24", "10.20.1.0/24"]
}

variable "private_subnet_cidrs" {
  type    = list(string)
  default = ["10.20.10.0/24", "10.20.11.0/24"]
}

# 成本控制：true = 單一 NAT（省錢，犧牲 AZ 容錯）。
variable "single_nat_gateway" {
  type    = bool
  default = true
}

# --- etcd（service registry + doc server lease；app/registry.py）---
variable "etcd_instance_type" {
  type    = string
  default = "t4g.micro" # ARM (Graviton)；etcd 只存 nodes/{role}/{id} 幾十個 key，micro 足夠
}

# ⚠ demo 只跑 1 台 etcd = 單點故障（SPOF）：它掛掉時 doc server 無法 keepalive → lease 過期 →
#   gateway 的 hash ring 變空，/ws 一律 1013（暫時沒有 owner），直到 etcd 回來。
# production = 3 台跨 3 AZ（--initial-cluster 靜態成員，Raft 容忍 1 台故障）。
variable "etcd_node_count" {
  type    = number
  default = 1
  validation {
    condition     = var.etcd_node_count == 1
    error_message = "目前 etcd 模組只支援單節點（demo SPOF）；3 節點叢集見 infra/README.md「單點」一節。"
  }
}

# --- Cassandra（operation store + metadata；LWT IF NOT EXISTS 當 fencing；app/store.py）---
# 官方 cassandra:4.1 映像（arm64 可用）。4.1 至少要 ~4GB RAM；t4g.large = 2 vCPU / 8GB。
variable "cassandra_instance_type" {
  type    = string
  default = "t4g.large"
}

# 1 = demo 單點；3 = 正式（RF 3 + LOCAL_QUORUM 容忍 1 台故障）。
# ⚠ 2 不建議：RF=2 時 QUORUM=2，任一台掛掉寫入（含 LWT）就失敗，沒有比 1 台更可用。
variable "cassandra_node_count" {
  type    = number
  default = 1
  validation {
    condition     = var.cassandra_node_count >= 1 && var.cassandra_node_count <= 6
    error_message = "cassandra_node_count 需介於 1–6（建議 1 或 3）。"
  }
}

# 每台一顆獨立 EBS gp3 掛在 /var/lib/cassandra（與 instance 生命週期分開，換機不丟資料）
variable "cassandra_volume_size_gb" {
  type    = number
  default = 50
}

# JVM heap（cassandra-env.sh 的 MAX_HEAP_SIZE / HEAP_NEWSIZE）；8GB 機器給 2G heap，其餘留給 page cache
variable "cassandra_max_heap" {
  type    = string
  default = "2G"
}

variable "cassandra_heap_newsize" {
  type    = string
  default = "400M"
}

# --- Redpanda（Kafka API；doc owner 持久化後發 op → viewer cluster）---
variable "redpanda_instance_type" {
  type    = string
  default = "t4g.medium" # 2 vCPU / 4GB；redpanda --smp 1 --memory 2G
}

# ⚠ demo 單台：Redpanda 掛掉只影響 viewer mode 的即時推送（publish 是 best-effort，
#   viewer 看到跳號會從 Cassandra 重載）；編輯不受影響。production：3 台 / MSK。
variable "redpanda_node_count" {
  type    = number
  default = 1
  validation {
    condition     = var.redpanda_node_count == 1
    error_message = "目前 Redpanda 模組只支援單節點；多節點 / MSK 見 infra/README.md。"
  }
}

variable "redpanda_volume_size_gb" {
  type    = number
  default = 30
}

# topic doc-ops：key = doc_id → 同一份文件的 op 在同一個 partition 內保序
variable "kafka_topic" {
  type    = string
  default = "doc-ops"
}

variable "kafka_partitions" {
  type    = number
  default = 6
}

# viewer 只需要「最近」的 op（跳號會回 Cassandra 重載），保留 1 天即可
variable "kafka_retention_ms" {
  type    = number
  default = 86400000
}

# --- Compute ---
variable "ec2_instance_type" {
  type    = string
  default = "t4g.small" # ARM (Graviton)；gateway / doc / viewer / gc 共用
}

# gateway ASG（對外 HTTP + WebSocket 入口，stateless，掛在 ALB 後；代理 /ws 到 doc owner）
variable "gateway_asg_min_size" {
  type    = number
  default = 1
}

variable "gateway_asg_max_size" {
  type    = number
  default = 4
}

variable "gateway_asg_desired_capacity" {
  type    = number
  default = 2
}

# doc ASG（文件 owner；不掛 ALB，gateway 經 etcd + consistent hashing 找到 owner 後直連）
# min 2：一台下線時 ring 上它的文件 handoff 給另一台，demo failover 才看得到。
variable "doc_asg_min_size" {
  type    = number
  default = 2
}

variable "doc_asg_max_size" {
  type    = number
  default = 4
}

variable "doc_asg_desired_capacity" {
  type    = number
  default = 2
}

# viewer ASG（SSE 唯讀；掛在 ALB 的 /view/* rule 後。每台各自一個 consumer group 讀全部 partition，
# 任何一台都能服務任何文件 → 不需要 sticky）
variable "viewer_asg_min_size" {
  type    = number
  default = 1
}

variable "viewer_asg_max_size" {
  type    = number
  default = 4
}

variable "viewer_asg_desired_capacity" {
  type    = number
  default = 1
}

# gc worker 固定 1 台（離線 GC + 一次性 schema init 都在這台跑，見 compute 模組）

# --- App 設定（注入容器 env；對應 app/config.py）---
# etcd lease TTL（LEASE_TTL_S）：doc server 硬掛時，最多這麼久後 ring 才把它移除。
variable "lease_ttl_s" {
  type    = number
  default = 5
}

# 每 N 個 op 寫一次 snapshot（SNAPSHOT_EVERY；PDF 建議 2k–10k，demo 調小看得到）
variable "snapshot_every" {
  type    = number
  default = 50
}

# GC：snapshot 之前保留多少個 op（RETAIN_OPS）
variable "retain_ops" {
  type    = number
  default = 200
}

variable "gc_interval_s" {
  type    = number
  default = 30
}

# /api/debug/kill、/api/debug/gc 等除錯端點（ALLOW_DEBUG）。對外環境預設關閉。
variable "allow_debug" {
  type    = bool
  default = false
}

# AUTH_ENABLED：true → /ws 必須帶 ?token=<Cognito id token>。
# demo 預設 false；Cognito 資源照建，切 true 即生效。
variable "auth_enabled" {
  type    = bool
  default = false
}

# --- CI/CD ---
variable "github_repo" {
  type    = string
  default = "scolley31/system-design-demo"
}

# 一個帳號只能有一個 GitHub OIDC provider；Messenger 等 demo 已建過時設 false 並給 ARN。
variable "create_oidc_provider" {
  type    = bool
  default = true
}

variable "existing_oidc_provider_arn" {
  type    = string
  default = ""
}

# --- Rate limiting（WAF on CloudFront）---
# WebSocket 只有「握手」與 SSE 的「建立」那一個 request 會被 WAF 計數；連線內的 frame / event 不算。
# 前端每 2s 輪詢 /api/cluster、每 3s 輪詢 /v1/docs/{id}/storage → 一個分頁 5 分鐘約 250 次。
variable "waf_rate_limit_api" {
  type    = number
  default = 1000 # per-IP / 5 分（/api/* + /v1/*）
}
variable "waf_rate_limit_global" {
  type    = number
  default = 3000 # per-IP / 5 分（全域，含 /ws 握手、/view/* SSE）
}

# --- Monitoring / Alerting ---
variable "alert_email" {
  type    = string
  default = "scolley31@gmail.com" # SNS 告警通知信箱（建立後需點確認信）
}
