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
}

module "security" {
  source  = "./modules/security"
  project = var.project
  vpc_id  = module.network.vpc_id
}

module "etcd" {
  source        = "./modules/etcd"
  project       = var.project
  region        = var.region
  subnet_id     = module.network.private_subnet_ids[0]
  subnet_cidr   = var.private_subnet_cidrs[0]
  etcd_sg_id    = module.security.etcd_sg_id
  instance_type = var.etcd_instance_type
  node_count    = var.etcd_node_count
  ssm_prefix    = local.ssm_prefix
}

module "cassandra" {
  source          = "./modules/cassandra"
  project         = var.project
  azs             = var.azs
  subnet_ids      = module.network.private_subnet_ids
  subnet_cidrs    = var.private_subnet_cidrs
  cassandra_sg_id = module.security.cassandra_sg_id
  instance_type   = var.cassandra_instance_type
  node_count      = var.cassandra_node_count
  volume_size_gb  = var.cassandra_volume_size_gb
  max_heap        = var.cassandra_max_heap
  heap_newsize    = var.cassandra_heap_newsize
  ssm_prefix      = local.ssm_prefix
}

module "redpanda" {
  source         = "./modules/redpanda"
  project        = var.project
  az             = var.azs[0]
  subnet_id      = module.network.private_subnet_ids[0]
  subnet_cidr    = var.private_subnet_cidrs[0]
  redpanda_sg_id = module.security.redpanda_sg_id
  instance_type  = var.redpanda_instance_type
  node_count     = var.redpanda_node_count
  volume_size_gb = var.redpanda_volume_size_gb
  topic          = var.kafka_topic
  partitions     = var.kafka_partitions
  retention_ms   = var.kafka_retention_ms
  ssm_prefix     = local.ssm_prefix
}

module "compute" {
  source                       = "./modules/compute"
  project                      = var.project
  region                       = var.region
  vpc_id                       = module.network.vpc_id
  private_subnet_ids           = module.network.private_subnet_ids
  gateway_sg_id                = module.security.gateway_sg_id
  doc_sg_id                    = module.security.doc_sg_id
  viewer_sg_id                 = module.security.viewer_sg_id
  gc_sg_id                     = module.security.gc_sg_id
  instance_type                = var.ec2_instance_type
  gateway_asg_min_size         = var.gateway_asg_min_size
  gateway_asg_max_size         = var.gateway_asg_max_size
  gateway_asg_desired_capacity = var.gateway_asg_desired_capacity
  doc_asg_min_size             = var.doc_asg_min_size
  doc_asg_max_size             = var.doc_asg_max_size
  doc_asg_desired_capacity     = var.doc_asg_desired_capacity
  viewer_asg_min_size          = var.viewer_asg_min_size
  viewer_asg_max_size          = var.viewer_asg_max_size
  viewer_asg_desired_capacity  = var.viewer_asg_desired_capacity
  ssm_prefix                   = local.ssm_prefix
  etcd_url_ssm_param           = module.etcd.etcd_url_ssm_param
  cassandra_hosts_ssm_param    = module.cassandra.hosts_ssm_param
  kafka_bootstrap_ssm_param    = module.redpanda.bootstrap_ssm_param
  cassandra_rf                 = min(3, var.cassandra_node_count)
  kafka_topic                  = var.kafka_topic
  lease_ttl_s                  = var.lease_ttl_s
  snapshot_every               = var.snapshot_every
  retain_ops                   = var.retain_ops
  gc_interval_s                = var.gc_interval_s
  allow_debug                  = var.allow_debug
  auth_enabled                 = var.auth_enabled
}

module "edge" {
  source = "./modules/edge"
  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }
  project               = var.project
  public_subnet_ids     = module.network.public_subnet_ids
  alb_sg_id             = module.security.alb_sg_id
  gateway_tg_arn        = module.compute.gateway_tg_arn
  viewer_tg_arn         = module.compute.viewer_tg_arn
  waf_rate_limit_api    = var.waf_rate_limit_api
  waf_rate_limit_global = var.waf_rate_limit_global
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
  gateway_tg_arn_suffix      = module.compute.gateway_tg_arn_suffix
  viewer_tg_arn_suffix       = module.compute.viewer_tg_arn_suffix
  asg_names                  = module.compute.asg_names
  etcd_instance_id           = module.etcd.instance_id
  cassandra_instance_ids     = module.cassandra.instance_ids
  redpanda_instance_id       = module.redpanda.instance_id
  cloudfront_distribution_id = module.edge.cloudfront_distribution_id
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
