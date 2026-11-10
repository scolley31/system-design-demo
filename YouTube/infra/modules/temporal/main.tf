# ---------- Temporal（後處理 DAG 的編排；app/workflow.py、app/temporal.py）----------
# 自架 Temporal server（temporalio/auto-setup，與 compose 同版本）跑在一台 EC2，持久層 = RDS PostgreSQL。
#   - auto-setup 開機時自己建 / 升級 schema（temporal + temporal_visibility 兩個 DB）、註冊 default namespace
#   - 單一 process 跑 frontend / history / matching / worker 四個 service；api / worker 經 7233（固定私有 IP）連
#   - Temporal UI 只綁 127.0.0.1:8080 → 不對外，經 SSM port forwarding 看（見 infra/README.md）
#
# ⚠ demo 單點：這台掛掉 → 新上傳的影片停在 QUEUED（trigger 起不了 workflow，SQS 會重送）、
#   處理中的 DAG 暫停；回來後從 RDS 的事件歷史繼續（workflow 狀態不在這台機器上）。
#   EC2 本身無狀態（狀態都在 RDS）→ 換機只要同一個固定 IP。t4g 預設開啟 simplified automatic recovery。
#   正式版：Temporal Cloud，或 frontend / history / matching 各自成 ASG（history shard 數開機後不能改，要先規劃）。
#
# 不放 ASG：TEMPORAL_ADDRESS 寫死固定 IP（與 etcd 模組同做法），也不帶 app=<project> tag → CI/CD 打不到。

data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

data "aws_caller_identity" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  # 固定私有 IP（第一個私有子網的第 50 個位址）
  private_ip       = cidrhost(var.subnet_cidr, 50)
  temporal_address = "${local.private_ip}:7233"
  # DB 密碼放在「不同於 app 的」SSM 前綴：app instance role 能讀 /<project>/*，但讀不到這裡
  db_password_param = "${var.secret_prefix}/DB_PASSWORD"
}

# ---------- RDS PostgreSQL ----------
resource "random_password" "db" {
  length  = 32
  special = false # 會進 auto-setup 的 env / 連線字串，避免跳脫問題
}

resource "aws_ssm_parameter" "db_password" {
  name      = local.db_password_param
  type      = "SecureString" # AWS 代管 key（aws/ssm）
  value     = random_password.db.result
  overwrite = true
}

resource "aws_db_subnet_group" "this" {
  name       = "${var.project}-temporal"
  subnet_ids = var.subnet_ids
}

# PostgreSQL 15+ 預設 rds.force_ssl=1。auto-setup 的 schema tool 與 server 的 TLS 設定是兩組不同的 env，
# demo 先關掉強制 TLS（VPC 內、SG 只放 Temporal 這台）。正式版：開回 force_ssl + SQL_TLS_* env + RDS CA bundle。
resource "aws_db_parameter_group" "this" {
  name_prefix = "${var.project}-temporal-pg16-"
  family      = "postgres16"

  parameter {
    name  = "rds.force_ssl"
    value = "0"
  }

  lifecycle { create_before_destroy = true }
}

resource "aws_db_instance" "this" {
  identifier             = "${var.project}-temporal"
  engine                 = "postgres"
  engine_version         = "16"
  instance_class         = var.db_instance_class
  allocated_storage      = var.db_allocated_storage_gb
  storage_type           = "gp3"
  storage_encrypted      = true
  username               = "temporal"
  password               = random_password.db.result
  db_subnet_group_name   = aws_db_subnet_group.this.name
  parameter_group_name   = aws_db_parameter_group.this.name
  vpc_security_group_ids = [var.rds_sg_id]
  publicly_accessible    = false
  multi_az               = false # demo；正式版 true（同步備援，failover ~1–2 分鐘）

  backup_retention_period    = 1
  auto_minor_version_upgrade = true
  apply_immediately          = true
  deletion_protection        = false
  skip_final_snapshot        = var.skip_final_snapshot
  final_snapshot_identifier  = var.skip_final_snapshot ? null : "${var.project}-temporal-final"
}

# ---------- IAM（SSM Session Manager + 讀 DB 密碼 + CloudWatch Logs）----------
resource "aws_iam_role" "temporal" {
  name_prefix = "${var.project}-temporal-"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.temporal.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "temporal" {
  name = "${var.project}-temporal"
  role = aws_iam_role.temporal.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = "arn:aws:ssm:${var.region}:${local.account_id}:parameter${local.db_password_param}"
      },
      {
        Effect = "Allow"
        Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [
          "arn:aws:logs:${var.region}:${local.account_id}:log-group:/${var.project}/*",
          "arn:aws:logs:${var.region}:${local.account_id}:log-group:/${var.project}/*:*",
        ]
      }
    ]
  })
}

resource "aws_iam_instance_profile" "temporal" {
  name_prefix = "${var.project}-temporal-"
  role        = aws_iam_role.temporal.name
}

# ---------- EC2 ----------
resource "aws_instance" "temporal" {
  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = var.instance_type
  subnet_id              = var.subnet_id
  private_ip             = local.private_ip
  vpc_security_group_ids = [var.temporal_sg_id]
  iam_instance_profile   = aws_iam_instance_profile.temporal.name

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required" # IMDSv2 only
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 20
    encrypted   = true
  }

  # auto-setup 的 env（docker/config_template.yaml）：
  #   BIND_ON_IP=0.0.0.0 + TEMPORAL_BROADCAST_ADDRESS=<固定 IP>：--network host 下讓 7233 綁到所有介面、
  #     membership（ringpop）對外宣告固定 IP；TEMPORAL_ADDRESS：auto-setup 自己註冊 namespace 時連的位址
  #   SQL_MAX_CONNS：db.t4g.micro 的 max_connections 只有 ~80；單 process 四個 service 各自一個連線池
  #     （× temporal / visibility 兩個 store），預設 20 會把 RDS 連線用光 → 壓低
  user_data_replace_on_change = true
  user_data                   = <<-EOT
    #!/bin/bash
    # 不開 set -x：下面會把 DB 密碼讀進變數，xtrace 會把它印進 /var/log/cloud-init-output.log
    set -euo pipefail
    dnf install -y docker
    systemctl enable --now docker

    PW="$(aws ssm get-parameter --region ${var.region} --name '${local.db_password_param}' --with-decryption \
      --query Parameter.Value --output text)"
    mkdir -p /etc/temporal
    umask 077
    cat > /etc/temporal/temporal.env <<ENV
    DB=postgres12
    DB_PORT=5432
    POSTGRES_SEEDS=${aws_db_instance.this.address}
    POSTGRES_USER=temporal
    POSTGRES_PWD=$PW
    BIND_ON_IP=0.0.0.0
    TEMPORAL_BROADCAST_ADDRESS=${local.private_ip}
    TEMPORAL_ADDRESS=${local.temporal_address}
    DEFAULT_NAMESPACE=default
    DEFAULT_NAMESPACE_RETENTION=${var.namespace_retention}
    SQL_MAX_CONNS=${var.sql_max_conns}
    SQL_MAX_IDLE_CONNS=${var.sql_max_conns}
    ENV

    LOGOPTS="--log-driver=awslogs --log-opt awslogs-region=${var.region} --log-opt awslogs-group=/${var.project}/temporal --log-opt awslogs-create-group=true"

    docker rm -f temporal temporal-ui 2>/dev/null || true
    # auto-setup：等 Postgres 可連 → 建 / 升級 schema → 註冊 default namespace → 起 server（restart always）
    docker run -d --name temporal --restart always --network host \
      --env-file /etc/temporal/temporal.env \
      $LOGOPTS --log-opt awslogs-stream=temporal \
      ${var.temporal_image}

    # UI：只綁 loopback（不開 SG、不經 ALB），經 SSM port forwarding 存取
    docker run -d --name temporal-ui --restart always \
      -p 127.0.0.1:8080:8080 \
      -e TEMPORAL_ADDRESS=${local.temporal_address} \
      -e TEMPORAL_UI_PORT=8080 \
      $LOGOPTS --log-opt awslogs-stream=temporal-ui \
      ${var.temporal_ui_image}
  EOT

  # AMI 更新不要觸發重建；user_data（映像版本 / env）變更才換機（無狀態，換機 = 重跑 auto-setup，schema 已存在會略過）
  lifecycle {
    ignore_changes = [ami]
  }

  tags = { Name = "${var.project}-temporal", app = "${var.project}-temporal" }
}

# app（api / trigger / worker）開機 / 部署時由 deploy-app.sh 讀進 TEMPORAL_ADDRESS
resource "aws_ssm_parameter" "temporal_address" {
  name      = "${var.ssm_prefix}/TEMPORAL_ADDRESS"
  type      = "String"
  value     = local.temporal_address
  overwrite = true
}
