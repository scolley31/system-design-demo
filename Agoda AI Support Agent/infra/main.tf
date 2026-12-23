locals {
  ssm_prefix = "/${var.project}"
}

module "network" {
  source               = "./modules/network"
  project              = var.project
  region               = var.region
  vpc_cidr             = var.vpc_cidr
  azs                  = var.azs
  public_subnet_cidrs  = var.public_subnet_cidrs
  private_subnet_cidrs = var.private_subnet_cidrs
  single_nat_gateway   = var.single_nat_gateway

  bpa_exclude_public_subnets = var.bpa_exclude_public_subnets
}

module "security" {
  source  = "./modules/security"
  project = var.project
  vpc_id  = module.network.vpc_id
}

# RDS PostgreSQL（pgvector + 訂單 / 退款 / 稽核）+ ElastiCache Redis
module "data" {
  source               = "./modules/data"
  project              = var.project
  ssm_prefix           = local.ssm_prefix
  private_subnet_ids   = module.network.private_subnet_ids
  rds_sg_id            = module.security.rds_sg_id
  redis_sg_id          = module.security.redis_sg_id
  db_engine_version    = var.db_engine_version
  db_instance_class    = var.db_instance_class
  db_allocated_storage = var.db_allocated_storage
  db_multi_az          = var.db_multi_az
  redis_node_type      = var.redis_node_type
  redis_engine_version = var.redis_engine_version
}

# 知識庫：S3 → EventBridge → SQS（+ DLQ）→ ingest worker
module "kb" {
  source     = "./modules/kb"
  project    = var.project
  ssm_prefix = local.ssm_prefix
}

module "compute" {
  source             = "./modules/compute"
  project            = var.project
  region             = var.region
  vpc_id             = module.network.vpc_id
  public_subnet_ids  = module.network.public_subnet_ids
  private_subnet_ids = module.network.private_subnet_ids
  alb_sg_id          = module.security.alb_sg_id
  app_sg_id          = module.security.app_sg_id
  ssm_prefix         = local.ssm_prefix

  kb_bucket_arn = module.kb.bucket_arn
  sqs_queue_arn = module.kb.queue_arn

  app_instance_type        = var.app_instance_type
  app_asg_min_size         = var.app_asg_min_size
  app_asg_max_size         = var.app_asg_max_size
  app_asg_desired_capacity = var.app_asg_desired_capacity
  ingest_instance_type     = var.ingest_instance_type

  llm_provider   = var.llm_provider
  llm_model      = var.llm_model
  embed_provider = var.embed_provider
  allow_debug    = var.allow_debug
  review_above   = var.review_above
}

# CloudFront（HTTPS、WebSocket）→ ALB；/static/* 快取
module "edge" {
  source       = "./modules/edge"
  project      = var.project
  alb_dns_name = module.compute.alb_dns_name
}

module "monitoring" {
  source         = "./modules/monitoring"
  project        = var.project
  alert_email    = var.alert_email
  alb_arn_suffix = module.compute.alb_arn_suffix
  tg_arn_suffix  = module.compute.tg_arn_suffix
  db_instance_id = module.data.db_instance_id
  dlq_name       = module.kb.dlq_name
  queue_name     = module.kb.queue_name
  app_asg_name   = module.compute.app_asg_name
}
