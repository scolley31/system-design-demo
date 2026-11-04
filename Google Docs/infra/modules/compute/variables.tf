variable "project" { type = string }
variable "region" { type = string }
variable "vpc_id" { type = string }
variable "private_subnet_ids" { type = list(string) }
variable "gateway_sg_id" { type = string }
variable "doc_sg_id" { type = string }
variable "viewer_sg_id" { type = string }
variable "gc_sg_id" { type = string }
variable "instance_type" { type = string }

# gateway ASG（掛 ALB 後的 HTTP + WebSocket 入口）
variable "gateway_asg_min_size" { type = number }
variable "gateway_asg_max_size" { type = number }
variable "gateway_asg_desired_capacity" { type = number }

# doc ASG（文件 owner，不掛 ALB）
variable "doc_asg_min_size" { type = number }
variable "doc_asg_max_size" { type = number }
variable "doc_asg_desired_capacity" { type = number }

# viewer ASG（SSE，掛 ALB 的 /view/* rule）
variable "viewer_asg_min_size" { type = number }
variable "viewer_asg_max_size" { type = number }
variable "viewer_asg_desired_capacity" { type = number }

variable "ssm_prefix" { type = string }

# 來自資料模組的 SSM 參數名（/gdocs/ETCD_URL 等；也讓 ASG 晚於這些參數建立）
variable "etcd_url_ssm_param" { type = string }
variable "cassandra_hosts_ssm_param" { type = string }
variable "kafka_bootstrap_ssm_param" { type = string }

# App 設定（注入容器 env；見 app/config.py）
variable "cassandra_rf" { type = number } # = min(3, cassandra_node_count)
variable "kafka_topic" { type = string }
variable "lease_ttl_s" { type = number }
variable "snapshot_every" { type = number }
variable "retain_ops" { type = number }
variable "gc_interval_s" { type = number }
variable "allow_debug" { type = bool }
variable "auth_enabled" { type = bool }
