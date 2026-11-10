variable "project" { type = string }
variable "subnet_ids" { type = list(string) }
variable "redis_sg_id" { type = string }
variable "node_type" { type = string }
variable "ssm_prefix" { type = string }
