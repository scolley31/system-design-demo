variable "project" {
  type    = string
  default = "agoda-agent"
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

# 成本控制：true = 單一 NAT（省錢，犧牲 AZ 容錯）
variable "single_nat_gateway" {
  type    = bool
  default = true
}

# --- RDS PostgreSQL（pgvector：RDS PostgreSQL 15.2+ 內建 vector extension）---
variable "db_engine_version" {
  type    = string
  default = "16"
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_allocated_storage" {
  type    = number
  default = 20
}

variable "db_multi_az" {
  type    = bool
  default = false
}

# --- ElastiCache Redis（session 記憶、kb:version）---
variable "redis_node_type" {
  type    = string
  default = "cache.t4g.micro"
}

variable "redis_engine_version" {
  type    = string
  default = "7.1"
}

# --- EC2（Docker）---
variable "app_instance_type" {
  type    = string
  default = "t4g.small"
}

variable "app_asg_min_size" {
  type    = number
  default = 1
}

variable "app_asg_max_size" {
  type    = number
  default = 4
}

variable "app_asg_desired_capacity" {
  type    = number
  default = 2
}

variable "ingest_instance_type" {
  type    = string
  default = "t4g.small"
}

# --- App 設定（寫進 SSM，容器啟動時讀）---
# mock = 不需要 key；anthropic = 需要先寫入 /<project>/ANTHROPIC_API_KEY（見 infra/README.md）
variable "llm_provider" {
  type    = string
  default = "mock"
}

variable "llm_model" {
  type    = string
  default = "claude-opus-5-5"
}

# hash = 離線；fastembed = BAAI/bge-small-zh-v1.5（image 要用 --build-arg WITH_FASTEMBED=1 build，instance 要能連 Hugging Face）
variable "embed_provider" {
  type    = string
  default = "hash"
}

# 讀書會 demo：UI 的設定開關、知識庫編輯、重設按鈕。正式對外時設 false
variable "allow_debug" {
  type    = bool
  default = true
}

variable "review_above" {
  type    = number
  default = 20000
}

variable "alert_email" {
  type    = string
  default = ""
}

# 帳號開了 VPC Block Public Access（block-ingress）時，替 public subnets 開例外，CloudFront 才連得到 ALB。
# 這會放寬帳號的安全管制：先取得管制方同意再設 true。
variable "bpa_exclude_public_subnets" {
  type    = bool
  default = false
}
