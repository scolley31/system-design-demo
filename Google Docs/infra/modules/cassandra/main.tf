# ---------- Cassandra（operation store + metadata store）----------
# 與 docker-compose 同一條 code path：app/store.py 的 CassandraStore 直連 9042（cassandra-driver，
# DCAwareRoundRobinPolicy(local_dc=datacenter1)，預設 LOCAL_QUORUM；ops 寫入用 LWT INSERT IF NOT EXISTS
# + LOCAL_SERIAL 當 fencing）。
#
# 為什麼不用 Amazon Keyspaces（託管的 Cassandra 相容服務）：
#   1) 只收 TLS 9142 + SigV4（或 service-specific credential）→ app 要加 SSL context 與 auth provider；
#   2) CQL 相容性有落差：/v1/docs/{id}/storage 用的 COUNT / MIN / MAX 聚合、LWT 的計費與限制都不同；
#   3) 本 demo 要展示「同一套 code 從 compose 搬上雲」，所以先自架。Keyspaces 是 production 的託管替代方案。
#
# 拓撲：node_count 台 EC2（各自固定私有 IP，輪流放在不同 AZ 的私有子網），官方 cassandra:4.1 映像，
#   --network host；第 0 台是 seed。資料在獨立的 EBS gp3（/var/lib/cassandra），與 instance 生命週期分開。
#   多台時非 seed 節點依序延後啟動（Cassandra 不允許多台同時 bootstrap）。
#   keyspace 用 SimpleStrategy、RF = min(3, node_count)（app/tools/ensure_schema.py 建；CASSANDRA_RF）。
#
# ⚠ demo 預設 1 台 = 單點：它掛掉 → 所有讀寫失敗（doc server 無法持久化 op → 編輯中斷；viewer / 列表也失敗）。
#   production = 3 台跨 3 AZ（RF 3 + LOCAL_QUORUM 容忍 1 台故障），或改 Keyspaces。
# ⚠ 未開 authenticator（PasswordAuthenticator）與 client TLS：只靠 SG（只有 app 節點連得到 9042）。
#
# 不放 ASG、不帶 app=gdocs tag（tag app=gdocs-cassandra）：CI/CD 的 SSM run-command 打不到這幾台。

# Amazon Linux 2023 (arm64) 最新 AMI
data "aws_ssm_parameter" "al2023" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

locals {
  subnet_count = length(var.subnet_ids)
  # 固定私有 IP：第 i 台放在第 (i % 子網數) 個私有子網，位址 = 子網第 (60 + i) 個
  nodes = [for i in range(var.node_count) : {
    index     = i
    subnet_id = var.subnet_ids[i % local.subnet_count]
    az        = var.azs[i % local.subnet_count]
    ip        = cidrhost(var.subnet_cidrs[i % local.subnet_count], 60 + i)
  }]
  seed_ip = local.nodes[0].ip
  hosts   = join(",", [for n in local.nodes : n.ip])
}

# ---------- IAM（只要 SSM Session Manager，方便 nodetool / cqlsh 維運）----------
resource "aws_iam_role" "cassandra" {
  name_prefix = "${var.project}-cass-"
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
  role       = aws_iam_role.cassandra.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "cassandra" {
  name_prefix = "${var.project}-cass-"
  role        = aws_iam_role.cassandra.name
}

# ---------- 資料盤（獨立 EBS，instance 重建時保留）----------
resource "aws_ebs_volume" "data" {
  count             = var.node_count
  availability_zone = local.nodes[count.index].az
  size              = var.volume_size_gb
  type              = "gp3"
  encrypted         = true
  tags              = { Name = "${var.project}-cassandra-data-${count.index}" }
}

resource "aws_instance" "cassandra" {
  count                  = var.node_count
  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = var.instance_type
  subnet_id              = local.nodes[count.index].subnet_id
  private_ip             = local.nodes[count.index].ip
  vpc_security_group_ids = [var.cassandra_sg_id]
  iam_instance_profile   = aws_iam_instance_profile.cassandra.name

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
    node_ip      = local.nodes[count.index].ip
    seed_ip      = local.seed_ip
    cluster_name = var.project
    max_heap     = var.max_heap
    heap_newsize = var.heap_newsize
    # 非 seed 節點延後啟動：第 i 台等 i × 120 秒（Cassandra 不允許多台同時 bootstrap 加入 ring）
    start_delay_s = count.index * 120
  })

  # AMI 更新不要觸發重建（重建雖然資料盤還在，但會整台重開，RF=1 時就是停機）
  lifecycle {
    ignore_changes = [ami, user_data]
  }

  tags = { Name = "${var.project}-cassandra-${count.index}", app = "${var.project}-cassandra" }
}

resource "aws_volume_attachment" "data" {
  count       = var.node_count
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.data[count.index].id
  instance_id = aws_instance.cassandra[count.index].id
}

# app 各角色開機 / 部署時由 deploy-app.sh 讀取注入容器 CASSANDRA_HOSTS（逗號分隔私有 IP）
resource "aws_ssm_parameter" "hosts" {
  name      = "${var.ssm_prefix}/CASSANDRA_HOSTS"
  type      = "String"
  value     = local.hosts
  overwrite = true
}
