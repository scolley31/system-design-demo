data "aws_caller_identity" "current" {}

# Amazon Linux 2023 (arm64)
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

# ---------- ECR ----------
resource "aws_ecr_repository" "app" {
  name                 = var.project
  image_tag_mutability = "MUTABLE"
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

# IMAGE_URI 由部署流程更新（見 infra/README.md）
resource "aws_ssm_parameter" "image_uri" {
  name      = "${var.ssm_prefix}/IMAGE_URI"
  type      = "String"
  value     = "${aws_ecr_repository.app.repository_url}:latest"
  lifecycle {
    ignore_changes = [value]
  }
}

# ---------- App 設定 / 機密（容器啟動時從 SSM 讀）----------
resource "random_password" "internal" {
  length  = 32
  special = false
}

resource "aws_ssm_parameter" "internal_token" {
  name  = "${var.ssm_prefix}/INTERNAL_TOKEN"
  type  = "SecureString"
  value = random_password.internal.result
}

# API key 不經過 Terraform（不會進 state）：先建一個佔位值，apply 後用 aws ssm put-parameter --overwrite 寫入
resource "aws_ssm_parameter" "anthropic_api_key" {
  name  = "${var.ssm_prefix}/ANTHROPIC_API_KEY"
  type  = "SecureString"
  value = "unset"
  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_ssm_parameter" "app_config" {
  for_each = {
    LLM_PROVIDER   = var.llm_provider
    LLM_MODEL      = var.llm_model
    EMBED_PROVIDER = var.embed_provider
    ALLOW_DEBUG    = var.allow_debug ? "1" : "0"
    REVIEW_ABOVE   = tostring(var.review_above)
  }
  name  = "${var.ssm_prefix}/${each.key}"
  type  = "String"
  value = each.value
}

# ---------- IAM（EC2 instance role）----------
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

resource "aws_iam_role_policy" "app" {
  name = "${var.project}-app"
  role = aws_iam_role.ec2.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"]
        Resource = "arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter${var.ssm_prefix}/*"
      },
      {
        # 知識庫：api 的管理端點寫、ingest 讀
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "${var.kb_bucket_arn}/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = var.kb_bucket_arn
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:ChangeMessageVisibility"]
        Resource = var.sqs_queue_arn
      },
      {
        Effect = "Allow"
        Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [
          "arn:aws:logs:${var.region}:${data.aws_caller_identity.current.account_id}:log-group:/${var.project}/*",
          "arn:aws:logs:${var.region}:${data.aws_caller_identity.current.account_id}:log-group:/${var.project}/*:*",
        ]
      }
    ]
  })
}

resource "aws_iam_instance_profile" "ec2" {
  name_prefix = "${var.project}-ec2-"
  role        = aws_iam_role.ec2.name
}

# ---------- Public ALB（只收 CloudFront 進來的流量）----------
resource "aws_lb" "this" {
  name               = "${var.project}-alb"
  internal           = false
  load_balancer_type = "application"
  security_groups    = [var.alb_sg_id]
  subnets            = var.public_subnet_ids
  idle_timeout       = 300 # WebSocket 對話閒置 5 分鐘才斷
}

resource "aws_lb_target_group" "chat" {
  name                 = "${var.project}-chat"
  port                 = 8090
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
  # session 狀態在 Redis → 不需要 sticky
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.chat.arn
  }
}

# ---------- App ASG：每台跑 api + retrieval + booking 三個容器 ----------
# 三個角色各自獨立（同一個 image、不同 ROLE），流量大時可以拆成各自的 ASG / ECS service，code 不用改。
resource "aws_launch_template" "app" {
  name_prefix   = "${var.project}-app-"
  image_id      = data.aws_ssm_parameter.al2023.value
  instance_type = var.app_instance_type

  iam_instance_profile {
    arn = aws_iam_instance_profile.ec2.arn
  }
  vpc_security_group_ids = [var.app_sg_id]
  metadata_options {
    http_tokens = "required"
  }

  user_data = base64encode(templatefile("${path.module}/user_data.sh.tftpl", {
    region     = var.region
    ssm_prefix = var.ssm_prefix
    project    = var.project
    roles      = "api retrieval booking"
  }))

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.project}-app" }
  }

  lifecycle { create_before_destroy = true }
}

resource "aws_autoscaling_group" "app" {
  name_prefix               = "${var.project}-app-"
  min_size                  = var.app_asg_min_size
  max_size                  = var.app_asg_max_size
  desired_capacity          = var.app_asg_desired_capacity
  vpc_zone_identifier       = var.private_subnet_ids
  target_group_arns         = [aws_lb_target_group.chat.arn]
  health_check_type         = "ELB"
  health_check_grace_period = 180

  launch_template {
    id      = aws_launch_template.app.id
    version = "$Latest"
  }

  tag {
    key                 = "Name"
    value               = "${var.project}-app"
    propagate_at_launch = true
  }
  tag {
    key                 = "app"
    value               = var.project
    propagate_at_launch = true
  }

  lifecycle { create_before_destroy = true }
}

# CPU 60% target tracking（WebSocket 連線多時 CPU 會先上升）
resource "aws_autoscaling_policy" "app_cpu" {
  name                   = "${var.project}-app-cpu"
  autoscaling_group_name = aws_autoscaling_group.app.name
  policy_type            = "TargetTrackingScaling"
  target_tracking_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ASGAverageCPUUtilization"
    }
    target_value = 60
  }
}

# ---------- Ingest：一台（SQS 消費者；也負責第一次建表 / 種子 / 上傳 kb）----------
resource "aws_launch_template" "ingest" {
  name_prefix   = "${var.project}-ingest-"
  image_id      = data.aws_ssm_parameter.al2023.value
  instance_type = var.ingest_instance_type

  iam_instance_profile {
    arn = aws_iam_instance_profile.ec2.arn
  }
  vpc_security_group_ids = [var.app_sg_id]
  metadata_options {
    http_tokens = "required"
  }

  user_data = base64encode(templatefile("${path.module}/user_data.sh.tftpl", {
    region     = var.region
    ssm_prefix = var.ssm_prefix
    project    = var.project
    roles      = "init ingest"
  }))

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.project}-ingest" }
  }

  lifecycle { create_before_destroy = true }
}

resource "aws_autoscaling_group" "ingest" {
  name_prefix         = "${var.project}-ingest-"
  min_size            = 1
  max_size            = 1
  desired_capacity    = 1
  vpc_zone_identifier = var.private_subnet_ids

  launch_template {
    id      = aws_launch_template.ingest.id
    version = "$Latest"
  }

  tag {
    key                 = "Name"
    value               = "${var.project}-ingest"
    propagate_at_launch = true
  }
  tag {
    key                 = "app"
    value               = var.project
    propagate_at_launch = true
  }

  lifecycle { create_before_destroy = true }
}
