# ---------- Redpanda（Kafka API：doc owner 持久化後發 op → viewer cluster）----------
# 與 docker-compose 同一條 code path：app/bus.py 的 KafkaBus（aiokafka，PLAINTEXT 9092）。
# topic doc-ops：key = doc_id → 同一份文件的 op 在同一個 partition 內保序；
# 每台 viewer 用自己的 consumer group（viewer-<NODE_ID>）讀全部 partition。
#
# 為什麼不用 MSK：
#   - MSK Serverless 只收 IAM SASL（SASL_SSL + OAUTHBEARER）→ aiokafka 要自己接 token provider
#     （aws-msk-iam-sasl-signer），app 要改；
#   - MSK provisioned 可走 PLAINTEXT，是 production 的託管替代方案（最小 2 broker，月費遠高於 1 台 EC2）。
#
# ⚠ demo 單台 = 單點，但影響範圍小：publish 是 best-effort（Kafka 不可用不擋編輯），
#   viewer 看到 seq 跳號會從 Cassandra 重載 snapshot + ops。真相永遠在 operation store。
#
# 不放 ASG、不帶 app=gdocs tag（tag app=gdocs-redpanda）：CI/CD 的 SSM run-command 打不到這台。

# Amazon Linux 2023 (arm64) 最新 AMI
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

locals {
  # 固定私有 IP（子網第 70 個位址）：advertise-kafka-addr / KAFKA_BOOTSTRAP 都寫死這個位址
  private_ip = cidrhost(var.subnet_cidr, 70)
  bootstrap  = "${local.private_ip}:9092"
}

# ---------- IAM（只要 SSM Session Manager，方便 rpk 維運）----------
resource "aws_iam_role" "redpanda" {
  name_prefix = "${var.project}-rp-"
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
  role       = aws_iam_role.redpanda.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "redpanda" {
  name_prefix = "${var.project}-rp-"
  role        = aws_iam_role.redpanda.name
}

# ---------- 資料盤（獨立 EBS，instance 重建時保留 log segments）----------
resource "aws_ebs_volume" "data" {
  count             = var.node_count
  availability_zone = var.az
  size              = var.volume_size_gb
  type              = "gp3"
  encrypted         = true
  tags              = { Name = "${var.project}-redpanda-data-${count.index}" }
}

resource "aws_instance" "redpanda" {
  count                  = var.node_count
  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = var.instance_type
  subnet_id              = var.subnet_id
  private_ip             = local.private_ip
  vpc_security_group_ids = [var.redpanda_sg_id]
  iam_instance_profile   = aws_iam_instance_profile.redpanda.name

  # IMDSv2 only
  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required"
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 20
    encrypted   = true
  }

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    volume_id    = aws_ebs_volume.data[count.index].id
    node_ip      = local.private_ip
    topic        = var.topic
    partitions   = var.partitions
    retention_ms = var.retention_ms
  })

  lifecycle {
    ignore_changes = [ami, user_data]
  }

  tags = { Name = "${var.project}-redpanda-${count.index}", app = "${var.project}-redpanda" }
}

resource "aws_volume_attachment" "data" {
  count       = var.node_count
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.data[count.index].id
  instance_id = aws_instance.redpanda[count.index].id
}

# app（doc / viewer）開機 / 部署時由 deploy-app.sh 讀取注入容器 KAFKA_BOOTSTRAP
resource "aws_ssm_parameter" "bootstrap" {
  name      = "${var.ssm_prefix}/KAFKA_BOOTSTRAP"
  type      = "String"
  value     = local.bootstrap
  overwrite = true
}
