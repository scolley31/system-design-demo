output "vpc_id" {
  value = module.network.vpc_id
}

output "private_subnet_ids" {
  value = module.network.private_subnet_ids
}

output "public_subnet_ids" {
  value = module.network.public_subnet_ids
}

# --- 資料層 ---
output "dynamodb_tables" {
  description = "{ videos, parts, tasks }"
  value       = module.dynamodb.table_names
}

output "raw_bucket" {
  value = module.storage.raw_bucket
}

output "media_bucket" {
  value = module.storage.media_bucket
}

output "uploaded_queue_url" {
  description = "S3 → EventBridge → SQS（trigger 長輪詢）"
  value       = module.storage.queue_url
}

output "redis_url" {
  value = module.cache.redis_url
}

# --- Temporal ---
output "temporal_instance_id" {
  description = "Temporal server EC2（Temporal UI：aws ssm start-session --document-name AWS-StartPortForwardingSession，見 README）"
  value       = module.temporal.instance_id
}

output "temporal_address" {
  value = module.temporal.temporal_address
}

output "temporal_db_endpoint" {
  value = module.temporal.db_endpoint
}

# --- compute / edge / cicd ---
output "ecr_repository_url" {
  value = module.compute.ecr_repository_url
}

output "asg_names" {
  description = "{ api, worker }"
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
  description = "對外服務網址（/、/v1/*、/api/* → ALB；/v/* → media bucket）"
  value       = module.edge.cloudfront_url
}

output "cloudfront_distribution_id" {
  value = module.edge.cloudfront_distribution_id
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
  description = "GitHub Actions OIDC 用的 role ARN（填進 repo variable YOUTUBE_DEPLOY_ROLE_ARN）"
  value       = module.cicd.deploy_role_arn
}
