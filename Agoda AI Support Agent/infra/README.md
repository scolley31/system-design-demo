# Infra — AWS 部署（Terraform）

Agoda AI Support Agent 的雲端部署（`ap-northeast-1`）：

```
browser ─https / wss─► CloudFront ─► ALB（public，SG 只收 CloudFront 的 prefix list）
                                     └─► app ASG（private subnet，每台 3 個容器：api :8090、retrieval :8092、booking :8093）
                                           ├─► RDS PostgreSQL 16（pgvector：知識庫 + 訂單 / 退款 / 稽核）
                                           └─► ElastiCache Redis（session 記憶、kb:version）
管理端 / CI ─PutObject *.md─► S3 kb bucket（versioning）─► EventBridge（Object Created / Deleted, *.md）
                                                          ─► SQS kb-events（3 次失敗 → DLQ）─► ingest ASG（1 台）─► RDS
```

`terraform validate` 已通過（Terraform 1.9、AWS provider 5.82）；**沒有實際 apply 過**（這個環境沒有 AWS 帳號）。

## 資料層與角色

| 元件 | 用途 | 設定來源 |
|---|---|---|
| RDS PostgreSQL 16 | `kb_chunks`（pgvector HNSW）、`kb_wiki`、`bookings`、`refunds`、`payments`、`audit_log` | `/<project>/DATABASE_URL`（SSM SecureString） |
| ElastiCache Redis | `sess:*`、`kb:version` | `/<project>/REDIS_URL` |
| S3 kb bucket | 知識庫原始 Markdown（= 唯一的真實來源） | `/<project>/KB_BUCKET` |
| SQS kb-events + DLQ | S3 物件事件 → ingest | `/<project>/SQS_QUEUE_URL` |
| app ASG | api + retrieval + booking（同一台用 localhost 互叫；要分開擴縮時拆成各自的 ASG / ECS service，code 不用改） | user_data → `deploy-app.sh` |
| ingest ASG（1 台） | 開機先跑 `python -m app.tools.init --upload`（建表、種子、把 image 裡的 kb/ 上傳到 S3），再常駐消費 SQS | 同上 |

## 機密：ANTHROPIC_API_KEY

Terraform 只建一個值為 `unset` 的 SecureString（`ignore_changes`，key 不會進 state）。要用 Claude：

```bash
aws ssm put-parameter --name /agoda-agent/ANTHROPIC_API_KEY --type SecureString --value '<你的 key>' --overwrite
aws ssm put-parameter --name /agoda-agent/LLM_PROVIDER --type String --value anthropic --overwrite
# 重新部署（容器啟動時才讀 SSM）
aws ssm send-command --document-name AWS-RunShellScript --targets Key=tag:app,Values=agoda-agent \
  --parameters 'commands=["/usr/local/bin/deploy-app.sh"]'
```

（或改 `terraform.tfvars` 的 `llm_provider = "anthropic"` 再 apply；key 一樣用上面第一行寫。）

## Security groups / IAM

- ALB：80 只收 `com.amazonaws.global.cloudfront.origin-facing`（直接打 ALB 會被擋）
- app / ingest：8090 只收 ALB；RDS 5432、Redis 6379 只收 app SG
- instance role：讀 `/<project>/*` SSM、kb bucket 的 Get/Put/Delete/List、SQS 的 Receive/Delete、寫 `/<project>/*` 的 CloudWatch Logs、ECR 唯讀、SSM Session Manager

## 監控（SNS → `alert_email`）

Chat 5xx、unhealthy host、**kb DLQ 不是空的**、kb 事件積壓 > 10 分鐘、RDS CPU > 80%。容器日誌在 CloudWatch Logs `/agoda-agent/<role>`。

## 前置

- `terraform` ≥ 1.5、AWS 認證（`aws configure`，region ap-northeast-1）
- 可以建立 VPC / EC2 / ALB / RDS / ElastiCache / S3 / SQS / EventBridge / CloudFront / IAM / ECR / SSM 的權限
- （選）遠端 state：先手動建 S3 bucket + DynamoDB table，再取消 `versions.tf` 的 backend 註解

## 部署步驟

```bash
cd "Agoda AI Support Agent/infra"
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform plan
terraform apply          # 會計費（NAT Gateway、ALB、RDS、ElastiCache、EC2 ×3、CloudFront）
```

## 首次部署 app

EC2 開機時 `IMAGE_URI` 還沒有映像會跳過。推一次映像（arm64，對應 t4g）：

```bash
REPO=$(terraform output -raw ecr_repository_url)
aws ecr get-login-password --region ap-northeast-1 | docker login --username AWS --password-stdin "${REPO%/*}"
docker buildx build --platform linux/arm64 -t "$REPO:latest" --push ..
aws ssm send-command --document-name AWS-RunShellScript --targets Key=tag:app,Values=agoda-agent \
  --parameters 'commands=["/usr/local/bin/deploy-app.sh"]'
```

> ingest 那台要先跑完 init（建表、上傳知識庫），app 那幾台才答得出知識庫題；第一次部署可以對 ingest 先送一次 command，再送 app。

## 驗證

```bash
URL=$(terraform output -raw url)
curl -s "$URL/health"
python ../scripts/smoke.py --base "$URL"          # WebSocket 走 wss://（CloudFront 支援 WebSocket）
# 更新知識庫：直接放到 S3，EventBridge → SQS → ingest 會自己處理
aws s3 cp ../kb/faq.md "s3://$(terraform output -raw kb_bucket)/faq.md"
```

## 已知限制（demo）

- 登入是 `x-demo-user` header；對外開放前要換成 Cognito / OIDC（ALB authenticate action 或 app 驗 JWT），並把 `allow_debug = false`
- CloudFront → ALB 是 HTTP（ALB 沒掛 ACM 憑證）；正式版加憑證並改 `https-only`
- 單一 NAT、單 AZ RDS、單節點 Redis（成本考量）；正式版 `single_nat_gateway = false`、`db_multi_az = true`、Redis 多節點 + automatic failover
- 費用：apply 前用 AWS Pricing Calculator 估一次；`LLM_PROVIDER=anthropic` 另有 Claude API 用量費用

```bash
terraform destroy
```
