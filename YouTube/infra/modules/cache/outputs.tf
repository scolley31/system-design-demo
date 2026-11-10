output "redis_url" {
  value = local.redis_url
}

output "redis_url_ssm_param" {
  value = aws_ssm_parameter.redis_url.name
}

output "cluster_id" {
  value = aws_elasticache_cluster.this.cluster_id
}
