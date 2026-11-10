# ---------- ElastiCache Redis（app/cache.py）----------
# - GET /v1/videos/{id}：cache-aside（TTL CACHE_TTL_S；狀態變更時 api / worker 主動 DEL）
# - 觀看數：INCR views:pending:{id} → api 每 VIEW_FLUSH_S 秒 GETDEL 後一次 ADD 進 DynamoDB
# 單節點 cache.t4g.micro：掛掉時 app 降級（讀直打 DynamoDB、那幾秒的觀看數遺失），不影響上傳 / 播放。
# ⚠ demo 未開 transit encryption / AUTH token（app 用 redis:// 明文），只靠 SG（6379 只給 api / worker）。
#   正式版：replication group（Multi-AZ 自動 failover）+ transit_encryption + auth token（REDIS_URL 改 rediss://）。
resource "aws_elasticache_subnet_group" "this" {
  name       = "${var.project}-redis"
  subnet_ids = var.subnet_ids
}

resource "aws_elasticache_cluster" "this" {
  cluster_id           = "${var.project}-redis"
  engine               = "redis"
  engine_version       = "7.1"
  node_type            = var.node_type
  num_cache_nodes      = 1
  port                 = 6379
  parameter_group_name = "default.redis7"
  subnet_group_name    = aws_elasticache_subnet_group.this.name
  security_group_ids   = [var.redis_sg_id]
  apply_immediately    = true
}

locals {
  redis_url = "redis://${aws_elasticache_cluster.this.cache_nodes[0].address}:6379/0"
}

resource "aws_ssm_parameter" "redis_url" {
  name      = "${var.ssm_prefix}/REDIS_URL"
  type      = "String"
  value     = local.redis_url
  overwrite = true
}
