data "aws_caller_identity" "current" {}

# Amazon Linux 2023 (arm64) 最新 AMI（api t4g / worker c7g 都是 Graviton）
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

locals {
  account_id = data.aws_caller_identity.current.account_id
}

# ---------- ECR ----------
# 單一 image：api / trigger / worker 三種角色跑同一份映像，靠 ROLE env 區分。
resource "aws_ecr_repository" "app" {
  name                 = var.project
  image_tag_mutability = "MUTABLE"
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

# 只留最近 20 個映像（每次部署推一個 <sha> tag）
resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "keep last 20 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 20 }
      action       = { type = "expire" }
    }]
  })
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

# ---------- App 設定（開機 / 部署時由 deploy-app.sh 撈進容器；對應 app/config.py）----------
# DYNAMO_TABLE_PREFIX / RAW_BUCKET / MEDIA_BUCKET / SQS_QUEUE_URL / REDIS_URL / TEMPORAL_ADDRESS 由各資料模組寫入；
# COGNITO_* 由 auth 模組寫入。
# AWS 上不設 DYNAMO_ENDPOINT / S3_PUBLIC_ENDPOINT；S3_ENDPOINT 預設設成 regional endpoint（見 var.s3_endpoint），
# presigned UploadPart URL = https://s3.<region>.amazonaws.com/<raw-bucket>/raw/...（瀏覽器直傳）。
locals {
  app_params = merge({
    CDN_BASE                  = "/v" # CloudFront 的 /v/* behavior → media bucket（key = v/{video_id}/…）
    ALLOW_DEBUG               = var.allow_debug ? "1" : "0"
    DEBUG_OVERLAY             = var.debug_overlay ? "1" : "0"
    AUTH_ENABLED              = var.auth_enabled ? "true" : "false"
    MAX_CONCURRENT_ACTIVITIES = tostring(var.max_concurrent_activities)
    X264_PRESET               = var.x264_preset
    }, var.temporal_ui_url == "" ? {} : {
    # SSM String 不能是空字串 → 沒設就不建，deploy-app.sh 讀不到時給空值（UI 不顯示 Temporal 連結）
    TEMPORAL_UI_URL = var.temporal_ui_url
    }, var.s3_endpoint == "" ? {} : {
    # 見 root variables.tf 的 s3_regional_endpoint：讓 presigned URL 用 regional endpoint（避開 global endpoint 的 307）
    S3_ENDPOINT = var.s3_endpoint
  })
}

# 資料模組（dynamodb / storage / cache / temporal）寫的 SSM 參數名 → 讓 ASG 晚於它們建立
resource "terraform_data" "data_params" {
  input = var.data_ssm_params
}

resource "aws_ssm_parameter" "app" {
  for_each  = local.app_params
  name      = "${var.ssm_prefix}/${each.key}"
  type      = "String"
  value     = each.value
  overwrite = true
}

# TRIGGER_TOKEN：/internal/s3-events（MinIO webhook 用）的 Bearer token。AWS 上走 SQS 不會用到這個端點，
# 但 app 預設值是 dev-token → 換成隨機值，避免同 VPC 內有人知道預設值就能觸發處理。
resource "random_password" "trigger_token" {
  length  = 32
  special = false
}

resource "aws_ssm_parameter" "trigger_token" {
  name      = "${var.ssm_prefix}/TRIGGER_TOKEN"
  type      = "SecureString"
  value     = random_password.trigger_token.result
  overwrite = true
}

# ---------- IAM（兩個 instance role：api instance、worker instance）----------
# 同一台 instance 上的容器共用 instance role（IMDS）→ 「api instance」= api + trigger + metrics publisher 三者權限的聯集；
# 三組權限分成三個 inline policy，各自最小化。worker 是另一個 role（看不到 SQS、不能寫 raw）。
locals {
  roles = toset(["api", "worker"])
}

resource "aws_iam_role" "app" {
  for_each    = local.roles
  name_prefix = "${var.project}-${each.key}-"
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
  for_each   = local.roles
  role       = aws_iam_role.app[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy_attachment" "ecr_read" {
  for_each   = local.roles
  role       = aws_iam_role.app[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
}

# 共用：讀 /<project>/* SSM 參數（Temporal DB 密碼在另一個前綴，讀不到）+ 送 CloudWatch Logs
resource "aws_iam_role_policy" "app_config" {
  for_each = local.roles
  name     = "${var.project}-app-config"
  role     = aws_iam_role.app[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"]
        Resource = "arn:aws:ssm:${var.region}:${local.account_id}:parameter${var.ssm_prefix}/*"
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

# api：multipart 上傳的 server 端那幾步 + 簽 presigned UploadPart（presigned URL 用簽署者的權限執行 → 需要 PutObject）。
#   CreateMultipartUpload / UploadPart / CompleteMultipartUpload = s3:PutObject；ListParts = s3:ListMultipartUploadParts。
#   只限 raw bucket 的 raw/* 前綴；不能讀原片、也碰不到 media bucket。
resource "aws_iam_role_policy" "api" {
  name = "${var.project}-api"
  role = aws_iam_role.app["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "RawMultipartUpload"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource = "${var.raw_bucket_arn}/raw/*"
      },
      {
        Sid      = "Metadata"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
        Resource = var.dynamodb_table_and_index_arns
      }
    ]
  })
}

# trigger（同機另一個容器）：長輪詢 SQS、處理成功才刪；DynamoDB 讀 video + 條件更新 status=QUEUED（上面的 Metadata 已涵蓋）
resource "aws_iam_role_policy" "trigger" {
  name = "${var.project}-trigger"
  role = aws_iam_role.app["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "UploadedEvents"
      Effect   = "Allow"
      Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]
      Resource = var.sqs_queue_arn
    }]
  })
}

# metrics publisher（同機第三個容器）：只能寫自己的 namespace
resource "aws_iam_role_policy" "metrics" {
  name = "${var.project}-queue-metrics"
  role = aws_iam_role.app["api"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = ["cloudwatch:PutMetricData"]
      Resource  = "*" # PutMetricData 不支援 resource-level，改用 namespace condition
      Condition = { StringEquals = { "cloudwatch:namespace" = var.metrics_namespace } }
    }]
  })
}

# worker：ffmpeg 用 presigned GET 讀原片（HTTP Range）→ s3:GetObject on raw/*；
#   media：寫 v/…（成品）與 work/…（中間產物）、讀回 work/…、finalize 後 ListBucket + DeleteObjects 清 work/。
resource "aws_iam_role_policy" "worker" {
  name = "${var.project}-worker"
  role = aws_iam_role.app["worker"].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadRaw"
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = "${var.raw_bucket_arn}/raw/*"
      },
      {
        Sid      = "WriteMedia"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject", "s3:AbortMultipartUpload"]
        Resource = ["${var.media_bucket_arn}/v/*", "${var.media_bucket_arn}/work/*"]
      },
      {
        Sid      = "ListMedia"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = var.media_bucket_arn
        Condition = {
          StringLike = { "s3:prefix" = ["v/*", "work/*"] }
        }
      },
      {
        Sid      = "Metadata"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
        Resource = var.dynamodb_table_and_index_arns
      }
    ]
  })
}

resource "aws_iam_instance_profile" "app" {
  for_each    = local.roles
  name_prefix = "${var.project}-${each.key}-"
  role        = aws_iam_role.app[each.key].name
}

# ---------- Target group（ALB 本體與 listener rule 在 edge 模組）----------
resource "aws_lb_target_group" "api" {
  name                 = "${var.project}-api-tg"
  port                 = 8071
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

# ---------- Launch templates（同 AMI、同映像；user_data 依 role 起不同容器）----------
locals {
  lt = {
    api = {
      instance_type = var.api_instance_type
      sg_id         = var.api_sg_id
      root_gb       = 20
    }
    # worker：ffmpeg 的暫存（每個 segment 的轉碼輸出、package 時下載回來的 segment）在本機磁碟 → 給大一點
    worker = {
      instance_type = var.worker_instance_types[0]
      sg_id         = var.worker_sg_id
      root_gb       = var.worker_root_volume_gb
    }
  }
}

resource "aws_launch_template" "app" {
  for_each      = local.lt
  name_prefix   = "${var.project}-${each.key}-lt-"
  image_id      = data.aws_ssm_parameter.al2023.value
  instance_type = each.value.instance_type

  iam_instance_profile {
    arn = aws_iam_instance_profile.app[each.key].arn
  }
  vpc_security_group_ids = [each.value.sg_id]

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # IMDSv2 only
    http_put_response_hop_limit = 2          # 容器拿 instance role 憑證（本設計都用 --network host，1 跳就夠；2 = bridge 網路也可用）
  }

  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_type           = "gp3"
      volume_size           = each.value.root_gb
      encrypted             = true
      delete_on_termination = true
    }
  }

  user_data = base64encode(templatefile("${path.module}/user_data.sh.tftpl", {
    region            = var.region
    ssm_prefix        = var.ssm_prefix
    project           = var.project
    role              = each.key
    metrics_namespace = var.metrics_namespace
    metrics_interval  = var.metrics_interval_s
    # 只有 api instance 需要 publisher 腳本（infra/scripts/queue_metrics.py）
    metrics_script = each.key == "api" ? file("${path.module}/../../scripts/queue_metrics.py") : ""
  }))

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${var.project}-${each.key}", role = each.key }
  }

  lifecycle { create_before_destroy = true }
}

# ---------- api ASG（api + trigger + metrics publisher；掛 ALB，stateless → 可任意擴縮）----------
resource "aws_autoscaling_group" "api" {
  name_prefix               = "${var.project}-api-asg-"
  min_size                  = var.api_asg_min_size
  max_size                  = var.api_asg_max_size
  desired_capacity          = var.api_asg_desired_capacity
  vpc_zone_identifier       = var.private_subnet_ids
  target_group_arns         = [aws_lb_target_group.api.arn]
  health_check_type         = "ELB"
  health_check_grace_period = 240 # 開機：裝 docker + pull（含 ffmpeg 的映像 ~700MB）+ 連上 Temporal

  launch_template {
    id      = aws_launch_template.app["api"].id
    version = "$Latest"
  }

  tag {
    key                 = "Name"
    value               = "${var.project}-api"
    propagate_at_launch = true
  }
  # 供 CI/CD 用 SSM 依 tag 找實例（app=<project> + role=api|worker）
  tag {
    key                 = "app"
    value               = var.project
    propagate_at_launch = true
  }
  tag {
    key                 = "role"
    value               = "api"
    propagate_at_launch = true
  }

  lifecycle { create_before_destroy = true }

  # app 參數要先存在，開機時的 deploy-app.sh 才讀得到（資料模組的參數見 terraform_data.data_params）
  depends_on = [aws_ssm_parameter.app, aws_ssm_parameter.trigger_token, terraform_data.data_params]
}

# ---------- worker ASG（Temporal worker + ffmpeg；不掛 ALB，依 task queue backlog 擴縮，可用 Spot）----------
# - min 預設 0：沒有影片要處理時一台都不開（新影片的 workflow task 會在 Temporal 裡排隊，scale-out 後才被執行）
# - Spot：轉碼 activity 每 2 秒 heartbeat，被回收 → heartbeat 逾時（20s）→ Temporal 把那個 activity 重排到別台；
#   每個 activity 只處理一個 4 秒 segment，重做的成本很低 → 很適合 Spot。capacity_rebalance 提早換機。
# - desired_capacity 不由 Terraform 管（scaling policy 在調），也就不會被 apply 改回去。
resource "aws_autoscaling_group" "worker" {
  name_prefix               = "${var.project}-worker-asg-"
  min_size                  = var.worker_asg_min_size
  max_size                  = var.worker_asg_max_size
  vpc_zone_identifier       = var.private_subnet_ids
  health_check_type         = "EC2"
  health_check_grace_period = 240
  capacity_rebalance        = true
  default_instance_warmup   = 180

  # GroupInServiceInstances 等指標（dashboard 畫 worker 台數 vs backlog）
  enabled_metrics = ["GroupDesiredCapacity", "GroupInServiceInstances", "GroupPendingInstances", "GroupTerminatingInstances"]

  mixed_instances_policy {
    instances_distribution {
      on_demand_base_capacity                  = 0
      on_demand_percentage_above_base_capacity = var.worker_on_demand_percentage
      spot_allocation_strategy                 = "price-capacity-optimized"
    }
    launch_template {
      launch_template_specification {
        launch_template_id = aws_launch_template.app["worker"].id
        version            = "$Latest"
      }
      # 多個 arm64 機型 → Spot 池子大，比較不會「整個機型都沒貨」
      dynamic "override" {
        for_each = var.worker_instance_types
        content {
          instance_type = override.value
        }
      }
    }
  }

  tag {
    key                 = "Name"
    value               = "${var.project}-worker"
    propagate_at_launch = true
  }
  tag {
    key                 = "app"
    value               = var.project
    propagate_at_launch = true
  }
  tag {
    key                 = "role"
    value               = "worker"
    propagate_at_launch = true
  }

  lifecycle { create_before_destroy = true }

  depends_on = [aws_ssm_parameter.app, aws_ssm_parameter.trigger_token, terraform_data.data_params]
}

# ---------- worker auto scaling（訊號 = api instance 上的 publisher 發的 Temporal task queue 指標）----------
# scale-out：TotalBacklog > 0（或「有 workflow 在跑但沒有任何 worker 在 poll」= 從 0 台起步）→ 依 backlog 大小 +1 / +2 / +4。
#   alarm 持續 ALARM 時 step policy 每分鐘再評估一次 → backlog 沒消就繼續加，直到 max。
# scale-in：RunningWorkflows + TotalBacklog 連續 N 分鐘 = 0 → 直接設回 min（不會砍掉跑到一半的 DAG）。
#   代價：只要還有一支影片在跑，就不縮（demo 規模可接受；正式版可改 target tracking「backlog / worker」）。
# 指標缺值（publisher / Temporal 掛掉）→ notBreaching：不擴也不縮。
locals {
  metric_dims = { TaskQueue = var.task_queue }
  step        = var.worker_scale_out_backlog_step
}

resource "aws_autoscaling_policy" "worker_scale_out" {
  name                      = "${var.project}-worker-scale-out"
  autoscaling_group_name    = aws_autoscaling_group.worker.name
  policy_type               = "StepScaling"
  adjustment_type           = "ChangeInCapacity"
  metric_aggregation_type   = "Maximum"
  estimated_instance_warmup = 180

  # 區間是相對於 alarm threshold（0）的 backlog 值
  step_adjustment {
    metric_interval_lower_bound = 0
    metric_interval_upper_bound = local.step
    scaling_adjustment          = 1
  }
  step_adjustment {
    metric_interval_lower_bound = local.step
    metric_interval_upper_bound = local.step * 4
    scaling_adjustment          = 2
  }
  step_adjustment {
    metric_interval_lower_bound = local.step * 4
    scaling_adjustment          = 4
  }
}

resource "aws_autoscaling_policy" "worker_scale_in" {
  name                   = "${var.project}-worker-scale-in"
  autoscaling_group_name = aws_autoscaling_group.worker.name
  policy_type            = "StepScaling"
  adjustment_type        = "ExactCapacity"

  step_adjustment {
    metric_interval_upper_bound = 0
    scaling_adjustment          = var.worker_asg_min_size
  }
}

resource "aws_cloudwatch_metric_alarm" "worker_backlog" {
  alarm_name          = "${var.project}-worker-backlog"
  alarm_description   = "Temporal task queue 有 backlog（或有 workflow 但沒有 worker）→ worker scale-out"
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_autoscaling_policy.worker_scale_out.arn]

  metric_query {
    id          = "signal"
    expression  = "FILL(backlog, 0) + IF(FILL(running, 0) > 0 AND FILL(pollers, 0) == 0, 1, 0)"
    label       = "scale-out signal"
    return_data = true
  }
  metric_query {
    id = "backlog"
    metric {
      namespace   = var.metrics_namespace
      metric_name = "TotalBacklog"
      dimensions  = local.metric_dims
      period      = 60
      stat        = "Maximum"
    }
  }
  metric_query {
    id = "running"
    metric {
      namespace   = var.metrics_namespace
      metric_name = "RunningWorkflows"
      dimensions  = local.metric_dims
      period      = 60
      stat        = "Maximum"
    }
  }
  metric_query {
    id = "pollers"
    metric {
      namespace   = var.metrics_namespace
      metric_name = "ActivityPollers"
      dimensions  = local.metric_dims
      period      = 60
      stat        = "Maximum"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "worker_idle" {
  alarm_name          = "${var.project}-worker-idle"
  alarm_description   = "沒有在跑的 workflow 也沒有 backlog 持續 ${var.worker_scale_in_idle_minutes} 分鐘 → worker 縮回 min"
  comparison_operator = "LessThanOrEqualToThreshold"
  threshold           = 0
  evaluation_periods  = var.worker_scale_in_idle_minutes
  datapoints_to_alarm = var.worker_scale_in_idle_minutes
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_autoscaling_policy.worker_scale_in.arn]

  metric_query {
    id          = "idle"
    expression  = "running + FILL(backlog, 0)"
    label       = "running workflows + backlog"
    return_data = true
  }
  metric_query {
    id = "running"
    metric {
      namespace   = var.metrics_namespace
      metric_name = "RunningWorkflows"
      dimensions  = local.metric_dims
      period      = 60
      stat        = "Maximum"
    }
  }
  metric_query {
    id = "backlog"
    metric {
      namespace   = var.metrics_namespace
      metric_name = "TotalBacklog"
      dimensions  = local.metric_dims
      period      = 60
      stat        = "Maximum"
    }
  }
}
