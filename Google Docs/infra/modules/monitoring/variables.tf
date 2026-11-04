variable "project" { type = string }
variable "region" { type = string }
variable "alert_email" { type = string }

# 各資源識別子（從其他 module 輸出傳入）
variable "alb_arn_suffix" { type = string }
variable "gateway_tg_arn_suffix" { type = string }
variable "viewer_tg_arn_suffix" { type = string }
variable "asg_names" { type = map(string) } # { gateway, doc, viewer, gc }
variable "etcd_instance_id" { type = string }
variable "cassandra_instance_ids" { type = list(string) }
variable "redpanda_instance_id" { type = string }
variable "cloudfront_distribution_id" { type = string }
