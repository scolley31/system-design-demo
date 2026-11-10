locals {
  ssm_prefix = "/${var.project}"
  # Temporal DB 密碼放另一個前綴：app instance role 只能讀 /<project>/*
  secret_prefix = "/${var.project}-temporal"
  # = app/config.py 的 TASK_QUEUE 預設值（worker 擴縮指標的 dimension）
  task_queue        = "video-processing"
  metrics_namespace = "${var.project}/temporal"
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
}

module "security" {
  source  = "./modules/security"
  project = var.project
  vpc_id  = module.network.vpc_id
}

# videos / parts / tasks（+ GSI by_created）
module "dynamodb" {
  source                 = "./modules/dynamodb"
  ssm_prefix             = local.ssm_prefix
  table_prefix           = var.dynamo_table_prefix
  point_in_time_recovery = var.dynamo_point_in_time_recovery
}

# raw / media bucket + S3 → EventBridge → SQS（上傳完成事件）
module "storage" {
  source        = "./modules/storage"
  project       = var.project
  ssm_prefix    = local.ssm_prefix
  force_destroy = var.s3_force_destroy
  # 瀏覽器在 CloudFront 網域上，直接 PUT part 到 S3（跨來源）
  cors_allowed_origins = concat([module.edge.cloudfront_url], var.extra_cors_origins)
}

module "cache" {
  source      = "./modules/cache"
  project     = var.project
  subnet_ids  = module.network.private_subnet_ids
  redis_sg_id = module.security.redis_sg_id
  node_type   = var.redis_node_type
  ssm_prefix  = local.ssm_prefix
}

module "temporal" {
  source              = "./modules/temporal"
  project             = var.project
  region              = var.region
  subnet_id           = module.network.private_subnet_ids[0]
  subnet_cidr         = var.private_subnet_cidrs[0]
  subnet_ids          = module.network.private_subnet_ids
  temporal_sg_id      = module.security.temporal_sg_id
  rds_sg_id           = module.security.rds_sg_id
  ssm_prefix          = local.ssm_prefix
  secret_prefix       = local.secret_prefix
  instance_type       = var.temporal_instance_type
  db_instance_class   = var.temporal_db_instance_class
  namespace_retention = var.temporal_namespace_retention
}

module "compute" {
  source             = "./modules/compute"
  project            = var.project
  region             = var.region
  vpc_id             = module.network.vpc_id
  private_subnet_ids = module.network.private_subnet_ids
  api_sg_id          = module.security.api_sg_id
  worker_sg_id       = module.security.worker_sg_id
  ssm_prefix         = local.ssm_prefix

  raw_bucket_arn                = module.storage.raw_bucket_arn
  media_bucket_arn              = module.storage.media_bucket_arn
  sqs_queue_arn                 = module.storage.queue_arn
  dynamodb_table_and_index_arns = module.dynamodb.table_and_index_arns
  data_ssm_params = [
    module.dynamodb.table_prefix_ssm_param,
    module.storage.raw_bucket_ssm_param,
    module.storage.media_bucket_ssm_param,
    module.storage.sqs_queue_url_ssm_param,
    module.cache.redis_url_ssm_param,
    module.temporal.temporal_address_ssm_param,
  ]

  api_instance_type        = var.api_instance_type
  api_asg_min_size         = var.api_asg_min_size
  api_asg_max_size         = var.api_asg_max_size
  api_asg_desired_capacity = var.api_asg_desired_capacity

  worker_instance_types         = var.worker_instance_types
  worker_asg_min_size           = var.worker_asg_min_size
  worker_asg_max_size           = var.worker_asg_max_size
  worker_on_demand_percentage   = var.worker_on_demand_percentage
  worker_root_volume_gb         = var.worker_root_volume_gb
  worker_scale_out_backlog_step = var.worker_scale_out_backlog_step
  worker_scale_in_idle_minutes  = var.worker_scale_in_idle_minutes

  metrics_namespace  = local.metrics_namespace
  metrics_interval_s = var.metrics_interval_s
  task_queue         = local.task_queue

  allow_debug               = var.allow_debug
  debug_overlay             = var.debug_overlay
  auth_enabled              = var.auth_enabled
  max_concurrent_activities = var.max_concurrent_activities
  x264_preset               = var.x264_preset
  temporal_ui_url           = var.temporal_ui_url
  s3_endpoint               = var.s3_regional_endpoint ? "https://s3.${var.region}.amazonaws.com" : ""
}

module "edge" {
  source = "./modules/edge"
  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }
  project                           = var.project
  public_subnet_ids                 = module.network.public_subnet_ids
  alb_sg_id                         = module.security.alb_sg_id
  api_tg_arn                        = module.compute.api_tg_arn
  media_bucket_id                   = module.storage.media_bucket
  media_bucket_arn                  = module.storage.media_bucket_arn
  media_bucket_regional_domain_name = module.storage.media_bucket_regional_domain_name
  price_class                       = var.cloudfront_price_class
  waf_rate_limit_api                = var.waf_rate_limit_api
  waf_rate_limit_global             = var.waf_rate_limit_global
}

module "auth" {
  source         = "./modules/auth"
  project        = var.project
  region         = var.region
  ssm_prefix     = local.ssm_prefix
  cloudfront_url = module.edge.cloudfront_url
}

module "monitoring" {
  source = "./modules/monitoring"
  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }
  project                    = var.project
  region                     = var.region
  alert_email                = var.alert_email
  alb_arn_suffix             = module.edge.alb_arn_suffix
  api_tg_arn_suffix          = module.compute.api_tg_arn_suffix
  asg_names                  = module.compute.asg_names
  temporal_instance_id       = module.temporal.instance_id
  rds_instance_id            = module.temporal.db_instance_id
  redis_cluster_id           = module.cache.cluster_id
  queue_name                 = module.storage.queue_name
  dlq_name                   = module.storage.dlq_name
  cloudfront_distribution_id = module.edge.cloudfront_distribution_id
  metrics_namespace          = local.metrics_namespace
  task_queue                 = local.task_queue
}

module "cicd" {
  source                     = "./modules/cicd"
  project                    = var.project
  region                     = var.region
  github_repo                = var.github_repo
  ssm_prefix                 = local.ssm_prefix
  ecr_repository_arn         = module.compute.ecr_repository_arn
  create_oidc_provider       = var.create_oidc_provider
  existing_oidc_provider_arn = var.existing_oidc_provider_arn
}
