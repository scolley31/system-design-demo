variable "project" { type = string }
variable "az" { type = string }          # 與 subnet_id 同一個 AZ（EBS 資料盤要建在這）
variable "subnet_id" { type = string }   # 私有子網（第一個 AZ）
variable "subnet_cidr" { type = string } # 用來算固定 private_ip（cidrhost(cidr, 70)）
variable "redpanda_sg_id" { type = string }
variable "instance_type" { type = string }
variable "volume_size_gb" { type = number }
variable "ssm_prefix" { type = string }

# topic（KAFKA_TOPIC）設定
variable "topic" { type = string }
variable "partitions" { type = number }
variable "retention_ms" { type = number }

# 目前只支援 1；多節點 / MSK 見 infra/README.md
variable "node_count" {
  type = number
  validation {
    condition     = var.node_count == 1
    error_message = "Redpanda 模組目前只支援單節點。"
  }
}
