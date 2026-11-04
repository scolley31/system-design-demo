# CloudFront → ALB 的來源 IP 範圍（AWS 代管 prefix list）。
# 第一層：只有 CloudFront edge 打得到 ALB；第二層：listener rule 驗 X-Origin-Verify header
# （prefix list 涵蓋「所有」CloudFront distribution，別人的 distribution 也在內，所以兩層都要）。
data "aws_ec2_managed_prefix_list" "cloudfront" {
  name = "com.amazonaws.global.cloudfront.origin-facing"
}

# 埠號沿用 docker-compose：gateway 8053、doc 8051、viewer 8061、gc 8062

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

# gateway：只接受來自 ALB 的 8053（/ws、/v1/*、/api/*、/、/static/*、/health）
resource "aws_security_group" "gateway" {
  name_prefix = "${var.project}-gateway-"
  description = "Gateway EC2 (HTTP + WebSocket entry, metadata API)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "Gateway port from ALB"
    from_port       = 8053
    to_port         = 8053
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-gateway-sg" }

  lifecycle { create_before_destroy = true }
}

# doc：只接受來自 gateway 的 8051（/internal/ws 代理連線 + /internal/docs/* + /debug/*）
resource "aws_security_group" "doc" {
  name_prefix = "${var.project}-doc-"
  description = "Doc server EC2 (document owners)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "Internal WS/HTTP from gateway"
    from_port       = 8051
    to_port         = 8051
    protocol        = "tcp"
    security_groups = [aws_security_group.gateway.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-doc-sg" }

  lifecycle { create_before_destroy = true }
}

# viewer：ALB 的 /view/*（SSE）+ gateway 的 /debug/state（/api/cluster 彙整）
resource "aws_security_group" "viewer" {
  name_prefix = "${var.project}-viewer-"
  description = "Viewer EC2 (SSE read-only)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "SSE from ALB, debug state from gateway"
    from_port       = 8061
    to_port         = 8061
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id, aws_security_group.gateway.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-viewer-sg" }

  lifecycle { create_before_destroy = true }
}

# gc：沒有對外流量，只讓 gateway 讀 /debug/state（/api/cluster）、/api/debug/gc 觸發
resource "aws_security_group" "gc" {
  name_prefix = "${var.project}-gc-"
  description = "GC worker EC2 (offline ops GC + schema init)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "Debug state from gateway"
    from_port       = 8062
    to_port         = 8062
    protocol        = "tcp"
    security_groups = [aws_security_group.gateway.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-gc-sg" }

  lifecycle { create_before_destroy = true }
}

locals {
  app_sg_ids = [
    aws_security_group.gateway.id,
    aws_security_group.doc.id,
    aws_security_group.viewer.id,
    aws_security_group.gc.id,
  ]
}

# etcd：client 2379 給所有 app 角色（四種角色都會 register；gateway / doc watch ring）；2380 peer 只給自己
resource "aws_security_group" "etcd" {
  name_prefix = "${var.project}-etcd-"
  description = "etcd (service registry + lease)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "etcd client from app nodes"
    from_port       = 2379
    to_port         = 2379
    protocol        = "tcp"
    security_groups = local.app_sg_ids
  }
  ingress {
    description = "etcd peer (Raft) between etcd members"
    from_port   = 2380
    to_port     = 2380
    protocol    = "tcp"
    self        = true
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-etcd-sg" }

  lifecycle { create_before_destroy = true }
}

# Cassandra：CQL 9042 給所有 app 角色（gateway 讀寫 metadata、doc 寫 ops / snapshot、viewer 重載、gc 刪舊 ops）；
# 7000（節點間 gossip / streaming）只給自己
resource "aws_security_group" "cassandra" {
  name_prefix = "${var.project}-cassandra-"
  description = "Cassandra (operation store + metadata)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "CQL from app nodes"
    from_port       = 9042
    to_port         = 9042
    protocol        = "tcp"
    security_groups = local.app_sg_ids
  }
  ingress {
    description = "Cassandra inter-node (gossip / streaming)"
    from_port   = 7000
    to_port     = 7000
    protocol    = "tcp"
    self        = true
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-cassandra-sg" }

  lifecycle { create_before_destroy = true }
}

# Redpanda：Kafka 9092 給 doc（producer）與 viewer（consumer）；33145（RPC / Raft）只給自己
resource "aws_security_group" "redpanda" {
  name_prefix = "${var.project}-redpanda-"
  description = "Redpanda (Kafka API, doc-ops topic)"
  vpc_id      = var.vpc_id

  ingress {
    description     = "Kafka API from doc / viewer"
    from_port       = 9092
    to_port         = 9092
    protocol        = "tcp"
    security_groups = [aws_security_group.doc.id, aws_security_group.viewer.id]
  }
  ingress {
    description = "Redpanda internal RPC between brokers"
    from_port   = 33145
    to_port     = 33145
    protocol    = "tcp"
    self        = true
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags = { Name = "${var.project}-redpanda-sg" }

  lifecycle { create_before_destroy = true }
}
