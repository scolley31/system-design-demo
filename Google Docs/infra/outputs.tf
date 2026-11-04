output "vpc_id" {
  value = module.network.vpc_id
}

output "private_subnet_ids" {
  value = module.network.private_subnet_ids
}

output "public_subnet_ids" {
  value = module.network.public_subnet_ids
}

# --- etcd ---
output "etcd_instance_id" {
  description = "etcd EC2（demo SPOF；aws ssm start-session 進去跑 etcdctl）"
  value       = module.etcd.instance_id
}

output "etcd_url" {
  value = module.etcd.etcd_url
}

# --- Cassandra ---
output "cassandra_instance_ids" {
  description = "Cassandra EC2（aws ssm start-session 進去跑 docker exec cassandra nodetool status / cqlsh）"
  value       = module.cassandra.instance_ids
}

output "cassandra_hosts" {
  description = "CASSANDRA_HOSTS（逗號分隔私有 IP）"
  value       = module.cassandra.hosts
}

# --- Redpanda ---
output "redpanda_instance_id" {
  description = "Redpanda EC2（aws ssm start-session 進去跑 docker exec redpanda rpk topic describe doc-ops）"
  value       = module.redpanda.instance_id
}

output "kafka_bootstrap" {
  value = module.redpanda.bootstrap
}

# --- compute / edge / cicd ---
output "ecr_repository_url" {
  value = module.compute.ecr_repository_url
}

output "asg_names" {
  description = "{ gateway, doc, viewer, gc }"
  value       = module.compute.asg_names
}

output "image_uri_ssm_param" {
  value = module.compute.image_uri_ssm_param
}

output "alb_dns_name" {
  description = "直打 ALB 會被回 403（缺 X-Origin-Verify）；對外一律走 cloudfront_url"
  value       = module.edge.alb_dns_name
}

output "cloudfront_url" {
  description = "對外服務網址（/、/v1/*、/api/*、/view/*、/health）"
  value       = module.edge.cloudfront_url
}

output "ws_url" {
  description = "WebSocket 入口（wss://<cloudfront>/ws?doc_id=...）"
  value       = module.edge.ws_url
}

output "waf_web_acl_arn" {
  value = module.edge.waf_web_acl_arn
}

output "cognito_user_pool_id" {
  value = module.auth.user_pool_id
}

output "cognito_client_id" {
  value = module.auth.client_id
}

output "cognito_hosted_ui_domain" {
  value = module.auth.hosted_ui_domain
}

output "alerts_sns_topic_arn" {
  value = module.monitoring.sns_topic_arn
}

output "dashboard_name" {
  value = module.monitoring.dashboard_name
}

output "gha_deploy_role_arn" {
  description = "GitHub Actions OIDC 用的 role ARN（填進 workflow / repo variable）"
  value       = module.cicd.deploy_role_arn
}
