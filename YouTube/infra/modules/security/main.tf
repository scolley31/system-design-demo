# CloudFront → ALB 的來源 IP 範圍（AWS 代管 prefix list）。
# 第一層：只有 CloudFront edge 打得到 ALB；第二層：listener rule 驗 X-Origin-Verify header
# （prefix list 涵蓋「所有」CloudFront distribution，別人的 distribution 也在內，所以兩層都要）。
data "aws_ec2_managed_prefix_list" "cloudfront" {
  name = "com.amazonaws.global.cloudfront.origin-facing"
}

# 埠號沿用 docker-compose：api 8071、trigger 8073、worker 8074、Temporal 7233、Postgres 5432、Redis 6379
#
# 注意：影片上傳（瀏覽器 → S3 presigned PUT）與播放（CloudFront → S3 OAC）都不經過 VPC，
# 所以這裡沒有任何「影片流量」的 ingress。

# 對外 ALB（public subnets）：只接受 CloudFront origin-facing IP 的 80
resource "aws_security_group" "alb" {
  name_prefix = "${var.project}-alb-"
  description = "Internet-facing ALB (CloudFront origin only)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "HTTP from CloudFront origin-facing"
    from_port       = 80
    to_port         = 80
    protocol        = "tcp"
    prefix_list_ids = [data.aws_ec2_managed_prefix_list.cloudfront.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-alb-sg" }

  lifecycle { create_before_destroy = true }
}

# api instance（api 8071 + 同機的 trigger 8073 + queue metrics publisher）：只接受 ALB 的 8071。
# trigger 長輪詢 SQS（outbound），不需要 ingress；/internal/s3-events webhook 只給 compose 的 MinIO 用。
resource "aws_security_group" "api" {
  name_prefix = "${var.project}-api-"
  description = "API EC2 (Video Service + trigger + queue metrics publisher)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "API port from ALB"
    from_port       = 8071
    to_port         = 8071
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-api-sg" }

  lifecycle { create_before_destroy = true }
}

# worker（Temporal worker + ffmpeg）：沒有任何 ingress —— 工作是 worker 主動 long-poll Temporal 拿的。
# （compose 的 api 會打 worker 的 /debug/state 畫系統面板；AWS 上 WORKER_URLS 為空，不需要開 8074。）
resource "aws_security_group" "worker" {
  name_prefix = "${var.project}-worker-"
  description = "Temporal worker EC2 (ffmpeg transcode, no ingress)"
  vpc_id      = var.vpc_id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-worker-sg" }

  lifecycle { create_before_destroy = true }
}

# Temporal server（frontend gRPC 7233）：api（client：start workflow / query / describe task queue）與 worker（poll）。
# Temporal UI 只綁在 instance 的 127.0.0.1:8080，經 SSM port forwarding 存取，不開 SG。
resource "aws_security_group" "temporal" {
  name_prefix = "${var.project}-temporal-"
  description = "Temporal server EC2 (frontend gRPC)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "Temporal frontend gRPC from api / worker"
    from_port       = 7233
    to_port         = 7233
    protocol        = "tcp"
    security_groups = [aws_security_group.api.id, aws_security_group.worker.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-temporal-sg" }

  lifecycle { create_before_destroy = true }
}

# RDS PostgreSQL（Temporal 的持久層 + visibility）：只給 Temporal server
resource "aws_security_group" "rds" {
  name_prefix = "${var.project}-rds-"
  description = "RDS PostgreSQL (Temporal persistence)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "Postgres from Temporal server"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.temporal.id]
  }
  tags = { Name = "${var.project}-rds-sg" }

  lifecycle { create_before_destroy = true }
}

# ElastiCache Redis（metadata cache-aside + 觀看數）：api（讀寫 / flush）與 worker（狀態變更時 invalidate）
resource "aws_security_group" "redis" {
  name_prefix = "${var.project}-redis-"
  description = "ElastiCache Redis (metadata cache + view counters)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "Redis from api / worker"
    from_port       = 6379
    to_port         = 6379
    protocol        = "tcp"
    security_groups = [aws_security_group.api.id, aws_security_group.worker.id]
  }
  tags = { Name = "${var.project}-redis-sg" }

  lifecycle { create_before_destroy = true }
}
