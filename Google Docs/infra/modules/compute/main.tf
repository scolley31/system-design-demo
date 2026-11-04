data "aws_caller_identity" "current" {}

# Amazon Linux 2023 (arm64) 最新 AMI
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

locals {
  account_id = data.aws_caller_identity.current.account_id
}

# ---------- ECR ----------
# 單一 image：gateway / doc / viewer / gc 四種角色跑同一份映像，靠 ROLE env 區分（見下方四組 ASG）。
resource "aws_ecr_repository" "app" {
  name                 = var.project
  image_tag_mutability = "MUTABLE"
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

# IMAGE_URI 由 CI/CD 更新；先放預設 latest tag。
resource "aws_ssm_parameter" "image_uri" {
  name      = "${var.ssm_prefix}/IMAGE_URI"
  type      = "String"
  value     = "${aws_ecr_repository.app.repository_url}:latest"
  overwrite = true
  lifecycle {
    ignore_changes = [value] # CI/CD 會改它，Terraform 不要覆蓋回去
  }
}

# App 設定（開機 / 部署時由 deploy-app.sh 撈進容器；對應 app/config.py）
# ETCD_URL / CASSANDRA_HOSTS / KAFKA_BOOTSTRAP 由 etcd / cassandra / redpanda 模組寫入；COGNITO_* 由 auth 模組寫入。
locals {
  app_params = {
    CASSANDRA_DC   = "datacenter1"
    CASSANDRA_RF   = tostring(var.cassandra_rf)
    KAFKA_TOPIC    = var.kafka_topic
    LEASE_TTL_S    = tostring(var.lease_ttl_s)
    SNAPSHOT_EVERY = tostring(var.snapshot_every)
    RETAIN_OPS     = tostring(var.retain_ops)
    GC_INTERVAL_S  = tostring(var.gc_interval_s)
    ALLOW_DEBUG    = var.allow_debug ? "1" : "0"
    AUTH_ENABLED   = var.auth_enabled ? "true" : "false"
  }
}

resource "aws_ssm_parameter" "app" {
  for_each  = local.app_params
  name      = "${var.ssm_prefix}/${each.key}"
  type      = "String"
  value     = each.value
  overwrite = true
}

# ---------- IAM (EC2 instance role，四種角色共用) ----------
# 沒有任何 AWS 資料服務權限：資料在 Cassandra / Redpanda / etcd（都在 VPC 內，靠 SG 控管）。
resource "aws_iam_role" "ec2" {
  name_prefix = "${var.project}-ec2-"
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
  role       = aws_iam_role.ec2.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy_attachment" "ecr_read" {
  role       = aws_iam_role.ec2.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

# 讀取 /<project>/* SSM 參數 + 送 CloudWatch Logs
resource "aws_iam_role_policy" "app_config" {
  name = "${var.project}-app-config"
  role = aws_iam_role.ec2.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"]
        Resource = "arn:aws:ssm:${var.region}:${local.account_id}:parameter${var.ssm_prefix}/*"
      },
      {
        # Monitoring：容器用 awslogs driver 送 CloudWatch Logs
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

resource "aws_iam_instance_profile" "ec2" {
  name_prefix = "${var.project}-ec2-"
  role        = aws_iam_role.ec2.name
}

# ---------- Target groups（ALB 本體與 listener rule 在 edge 模組）----------
# WebSocket / SSE 走一般 HTTP target group 即可（ALB 原生支援 Upgrade 與長回應）。
# deregistration_delay 30：縮容 / 換機時給既有連線 30 秒收尾，client 之後自動重連到別台。
resource "aws_lb_target_group" "gateway" {
  name                 = "${var.project}-gw-tg"
  port                 = 8053
  protocol             = "HTTP"
  vpc_id               = var.vpc_id
  target_type          = "instance"
  deregistration_delay = 30

  health_check {
    path                = "/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

# viewer：ALB 依 path /view/* 轉來（SSE）。PUBLIC_PATH=""，gateway 回的 viewer_url = /view/{doc}/events。
# 每台 viewer 各自一個 consumer group 讀全部 partition、沒人在看的文件從 Cassandra 載入 → 任何一台都能服務
# 任何文件，不需要 stickiness（gateway 用 hash ring 選 viewer 只影響回傳的 node 名稱，路徑相同）。
resource "aws_lb_target_group" "viewer" {
  name                 = "${var.project}-viewer-tg"
  port                 = 8061
  protocol             = "HTTP"
  vpc_id               = var.vpc_id
  target_type          = "instance"
  deregistration_delay = 30

  health_check {
    path                = "/health"
    matcher             = "200"
    interval            = 15
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

# ---------- 四種角色（同 AMI、同映像，差在 ROLE / port / SG / 是否掛 ALB）----------
# stop_timeout：deploy-app.sh 的 docker stop -t。uvicorn --timeout-graceful-shutdown 5，
#   doc server 在那之前要 revoke lease → 寫 snapshot → 把 client 送到新 owner（4302 moved），給 20 秒餘裕。
locals {
  roles = {
    gateway = {
      port         = 8053
      sg_id        = var.gateway_sg_id
      min          = var.gateway_asg_min_size
      max          = var.gateway_asg_max_size
      desired      = var.gateway_asg_desired_capacity
      tg_arns      = [aws_lb_target_group.gateway.arn]
      health_check = "ELB"
      stop_timeout = 10
    }
    doc = {
      port         = 8051
      sg_id        = var.doc_sg_id
      min          = var.doc_asg_min_size
      max          = var.doc_asg_max_size
      desired      = var.doc_asg_desired_capacity
      tg_arns      = []
      health_check = "EC2"
      stop_timeout = 20
    }
    viewer = {
      port         = 8061
      sg_id        = var.viewer_sg_id
      min          = var.viewer_asg_min_size
      max          = var.viewer_asg_max_size
      desired      = var.viewer_asg_desired_capacity
      tg_arns      = [aws_lb_target_group.viewer.arn]
      health_check = "ELB"
      stop_timeout = 10
    }
    # gc：固定 1 台（兩台同時跑 GC 雖然冪等但浪費；schema init 也只該有一處在跑 DDL）
    gc = {
      port         = 8062
      sg_id        = var.gc_sg_id
      min          = 1
      max          = 1
      desired      = 1
      tg_arns      = []
      health_check = "EC2"
      stop_timeout = 10
    }
  }
}

resource "aws_launch_template" "app" {
  for_each      = local.roles
  name_prefix   = "${var.project}-${each.key}-lt-"
  image_id      = data.aws_ssm_parameter.al2023.value
  instance_type = var.instance_type

  iam_instance_profile {
    arn = aws_iam_instance_profile.ec2.arn
  }
  vpc_security_group_ids = [each.value.sg_id]

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required" # IMDSv2 only
  }

  user_data = base64encode(templatefile("${path.module}/user_data.sh.tftpl", {
    region                = var.region
    ssm_prefix            = var.ssm_prefix
    project               = var.project
    etcd_url_param        = var.etcd_url_ssm_param
    cassandra_hosts_param = var.cassandra_hosts_ssm_param
    kafka_bootstrap_param = var.kafka_bootstrap_ssm_param
    role                  = each.key
    port                  = each.value.port
    stop_timeout          = each.value.stop_timeout
  }))

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.project}-${each.key}", role = each.key }
  }

  lifecycle { create_before_destroy = true }
}

# ---------- ASGs ----------
# gateway / viewer：掛 ALB target group、ELB health check，stateless → 可任意擴縮。
# doc：不掛 ALB、EC2 health check。文件歸屬由 etcd 上的 healthy 清單 + consistent hashing 決定，
#   ASG 只負責「台數」：縮容 / 換機時 SIGTERM → revoke lease → ring 立刻變、文件 handoff；硬掛則等 LEASE_TTL_S。
# gc：固定 1 台，不掛 ALB。
resource "aws_autoscaling_group" "app" {
  for_each                  = local.roles
  name_prefix               = "${var.project}-${each.key}-asg-"
  min_size                  = each.value.min
  max_size                  = each.value.max
  desired_capacity          = each.value.desired
  vpc_zone_identifier       = var.private_subnet_ids
  target_group_arns         = each.value.tg_arns
  health_check_type         = each.value.health_check
  health_check_grace_period = 180 # 開機：裝 docker + pull + 等 Cassandra 連上

  launch_template {
    id      = aws_launch_template.app[each.key].id
    version = "$Latest"
  }

  tag {
    key                 = "Name"
    value               = "${var.project}-${each.key}"
    propagate_at_launch = true
  }
  # 供 CI/CD 用 SSM 依 tag 找實例（app=<project> + role=gateway|doc|viewer|gc 分批部署）
  tag {
    key                 = "app"
    value               = var.project
    propagate_at_launch = true
  }
  tag {
    key                 = "role"
    value               = each.key
    propagate_at_launch = true
  }

  lifecycle { create_before_destroy = true }

  # app 參數要先存在，開機時的 deploy-app.sh 才讀得到
  # （ETCD_URL / CASSANDRA_HOSTS / KAFKA_BOOTSTRAP 經 *_param 變數隱式依賴各資料模組）
  depends_on = [aws_ssm_parameter.app]
}
