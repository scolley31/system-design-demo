variable "project" { type = string }
variable "region" { type = string }
variable "subnet_id" { type = string }        # Temporal EC2 的私有子網（第一個 AZ）
variable "subnet_cidr" { type = string }      # 算固定 private_ip（cidrhost(cidr, 50)）
variable "subnet_ids" { type = list(string) } # RDS subnet group（至少 2 個 AZ）
variable "temporal_sg_id" { type = string }
variable "rds_sg_id" { type = string }
variable "ssm_prefix" { type = string }    # /tube（TEMPORAL_ADDRESS 給 app 讀）
variable "secret_prefix" { type = string } # /tube-temporal（DB 密碼；app role 讀不到）

variable "instance_type" { type = string }
variable "db_instance_class" { type = string }

variable "db_allocated_storage_gb" {
  type    = number
  default = 20
}

variable "skip_final_snapshot" {
  type    = bool
  default = true
}

variable "temporal_image" {
  type    = string
  default = "temporalio/auto-setup:1.25.2"
}

variable "temporal_ui_image" {
  type    = string
  default = "temporalio/ui:2.31.2"
}

# workflow 關閉後事件歷史保留多久（之後從 RDS 刪除，UI 也查不到）
variable "namespace_retention" {
  type    = string
  default = "72h"
}

# 每個 store 的連線池上限（見 main.tf 的 SQL_MAX_CONNS 註解）
variable "sql_max_conns" {
  type    = number
  default = 8
}
