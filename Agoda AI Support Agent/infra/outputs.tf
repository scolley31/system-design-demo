output "url" {
  description = "對外網址（CloudFront，HTTPS + WebSocket）"
  value       = module.edge.url
}

output "alb_dns_name" {
  value = module.compute.alb_dns_name
}

output "ecr_repository_url" {
  value = module.compute.ecr_repository_url
}

output "kb_bucket" {
  description = "知識庫 bucket：放 / 改 / 刪 *.md 都會觸發 ingestion"
  value       = module.kb.bucket_name
}

output "kb_queue_url" {
  value = module.kb.queue_url
}

output "anthropic_api_key_ssm_param" {
  description = "LLM_PROVIDER=anthropic 時，把 API key 寫進這個 SSM SecureString"
  value       = module.compute.anthropic_api_key_param
}

output "db_endpoint" {
  value = module.data.db_endpoint
}
