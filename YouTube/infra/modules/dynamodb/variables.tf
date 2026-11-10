variable "ssm_prefix" { type = string }

# DYNAMO_TABLE_PREFIX（app/config.py）：表名 = 前綴 + videos / parts / tasks
variable "table_prefix" { type = string }

variable "point_in_time_recovery" {
  type    = bool
  default = false
}

variable "deletion_protection" {
  type    = bool
  default = false
}
