# Infra — AWS 部署 (Terraform)

YouTube（影片上傳 + 後處理 DAG + HLS 播放）的 production 雲端部署。架構：CloudFront (WAF) →〔`/v/*` → S3 media（OAC）｜其餘 → 對外 ALB (origin-verify header) → api ASG〕；瀏覽器用 presigned URL **直傳** S3 raw；S3 → EventBridge → SQS → trigger → 自架 Temporal（EC2 + RDS PostgreSQL）→ worker ASG（ffmpeg，Spot，依 backlog 0→N 擴縮）；metadata 在 DynamoDB、cache / 觀看數在 ElastiCache Redis。

app 原始碼在 `../`（`YouTube/`，FastAPI，同一個 image 靠 `ROLE` 分 api:8071 / trigger:8073 / worker:8074，`/health`）。
`../docker-compose.yml` 就是本地版的同一條 code path：雲端把 MinIO 換 S3、DynamoDB Local 換 DynamoDB、MinIO webhook 換 EventBridge → SQS、nginx proxy_cache 換 CloudFront，env 名稱完全相同。

```
                     ┌─────────────────────────────── VPC 10.30.0.0/16 (ap-northeast-1) ───────────────────────────────┐
                     │  public subnets            private subnets                                                      │
 Browser ─https──► CloudFront ──(其餘, X-Origin-Verify)──► ALB :80 ──► api ASG（t4g.small × 2–4，每台 3 個容器）        │
   │  (+ WAF)    │   │                               │  SG: 只放 CF   ├─ tube-api      :8071  /、/v1/*、/api/*、/static/* │
   │             │   │                               │  沒 header→403 ├─ tube-trigger  :8073  長輪詢 SQS → StartWorkflow   │
   │             │   └─(/v/*, OAC)──► S3 media ◄──────┼──────┐        └─ tube-metrics         task queue → CloudWatch     │
   │             │       v/{id}/master.m3u8 …        │      │ PUT v/*, work/*                    │ 7233                  │
   │             │                                   │   worker ASG（c7g.large Spot，0–N）◄─poll─► Temporal EC2 :7233      │
   │             │                                   │   Temporal worker + ffmpeg（ROLE=worker）    (t4g.small, 固定 IP .50) │
   │             │                                   │      │ GET raw（presigned, Range）           │ UI 127.0.0.1:8080       │
   │             │                                   │      ▼                                       ▼ 5432                  │
   └─presigned PUT（multipart part 直傳）──────────────► S3 raw  raw/{id}/source            RDS PostgreSQL (db.t4g.micro)   │
                                                     │      │ Object Created                                               │
                                                     │      └──► EventBridge ──► SQS tube-uploaded (+DLQ) ──► trigger       │
                                                     │   api / trigger / worker ──► DynamoDB（videos / parts / tasks）     │
                                                     │   api / worker ──────────► ElastiCache Redis :6379（cache + 觀看數）│
                                                     │   S3 / DynamoDB 走 VPC gateway endpoint（不經 NAT）                  │
                                                     └──────────────────────────────────────────────────────────────────────┘
   worker ASG 擴縮：tube-metrics 每 30s 發 TotalBacklog / RunningWorkflows / ActivityPollers → CloudWatch alarm → step scaling
```

## 資料層與角色

- **S3 ×2（`modules/storage`）**：名稱 `tube-raw-<account>`、`tube-media-<account>`，Block Public Access 全開、SSE-S3、BucketOwnerEnforced。
  - **raw**：`raw/{video_id}/source`。瀏覽器拿 api 簽的 presigned **UploadPart** URL 直接 PUT 每個 8MB part 到 S3 regional endpoint。CORS 只放行 CloudFront 網域（+ `extra_cors_origins`）的 `PUT`、`ExposeHeaders: ETag`（前端要讀 ETag 回報給 api，api 再 ListParts 比對）。Lifecycle：`AbortIncompleteMultipartUpload` 1 天（= 續傳期限 1 天）。開啟 **EventBridge notifications**。
  - **media**：`v/{id}/…`（HLS 成品 + 縮圖）只有 CloudFront OAC 能讀（bucket policy 綁 distribution ARN）；`work/{id}/…`（轉碼中間產物）不公開，finalize 後 worker 自己刪，lifecycle 2 天兜底。
- **上傳完成事件**：S3 `Object Created`（CompleteMultipartUpload）→ EventBridge rule（bucket = raw、key wildcard `raw/*/source`，= compose 的 MinIO prefix/suffix filter）→ SQS `tube-uploaded`（visibility 60s、long polling 20s、SSE）→ trigger 長輪詢（`SQS_QUEUE_URL`）。處理成功才刪訊息；失敗 5 次進 DLQ `tube-uploaded-dlq`（告警）。workflow id = video_id → 重複事件是 no-op。
- **DynamoDB（`modules/dynamodb`，on-demand）**：`tube-prod-videos`（PK `video_id`；GSI `by_created`：`feed` S + `created_at` N，ALL）、`tube-prod-parts`（`video_id` + `part_number` N）、`tube-prod-tasks`（`video_id` + `task` S）。`app/store.py` 的 `ensure_tables` 沒有 `DYNAMO_ENDPOINT` 時拒絕執行 → 表一定由 Terraform 建。
- **ElastiCache Redis（`modules/cache`，cache.t4g.micro 單節點）**：metadata cache-aside、觀看數 `INCR` + 每 5 秒 `GETDEL` flush。掛掉時 app 降級（直打 DynamoDB），不影響上傳 / 播放。⚠ 未開 transit encryption / AUTH，只靠 SG。
- **Temporal（`modules/temporal`）**：EC2（t4g.small，固定私有 IP 第一個私有子網 `.50`）跑 `temporalio/auto-setup:1.25.2`（與 compose 同版）+ `temporalio/ui:2.31.2`；持久層 + visibility = **RDS PostgreSQL 16（db.t4g.micro，20GB gp3，單 AZ）**。auto-setup 開機時建 / 升級 schema、註冊 `default` namespace（retention 72h）。`TEMPORAL_ADDRESS=10.30.10.50:7233` 寫進 SSM。DB 密碼 `random_password` → SSM SecureString `/tube-temporal/DB_PASSWORD`（**不同前綴**：app role 讀不到）。`SQL_MAX_CONNS=8`（db.t4g.micro 的 max_connections 只有 ~80）。
- **api ASG（t4g.small，min 2 / max 4）**：每台 3 個容器（同一映像，`--network host`）：
  - `tube-api`（`ROLE=api` :8071）：Video Service + 觀看數 flusher；掛 ALB target group（`/health`）。
  - `tube-trigger`（`ROLE=trigger` :8073）：SQS → `start_workflow`。每台 api 都有一個 → 兩台以上同時收 SQS，冪等。`TRIGGER_URL=http://127.0.0.1:8073` → api 的 `/api/system` 看得到本機 trigger 狀態。
  - `tube-metrics`：`infra/scripts/queue_metrics.py`（user_data 寫到 `/opt/tube/`，用 app 映像 `python /opt/queue_metrics.py` 執行，重用 `app.temporal.queue_info()` + `count_workflows`）。
- **worker ASG（`c7g.large` / `c6g.large` / `m7g.large`，min 0 / max 4，預設全 Spot `price-capacity-optimized` + capacity rebalance）**：`ROLE=worker`、`MAX_CONCURRENT_ACTIVITIES=2`（= vCPU），ffmpeg 暫存掛 host `/var/lib/tube-work`（root gp3 40GB）。沒有 ingress、不掛 ALB。Spot 被回收 → heartbeat 逾時（20s）→ Temporal 把那個 segment 的 activity 重排到別台。
- `NODE_ID = <role>-<instance-id>`。

注入容器的環境變數（SSM `/tube/*` + user_data，寫成 `/etc/tube/app.env`）：`AWS_REGION`、`DYNAMO_TABLE_PREFIX`（`tube-prod-`）、`RAW_BUCKET`、`MEDIA_BUCKET`、`REDIS_URL`、`TEMPORAL_ADDRESS`、`SQS_QUEUE_URL`、`CDN_BASE`（`/v`）、`TRIGGER_TOKEN`（隨機，SecureString）、`TRIGGER_URL`、`ALLOW_DEBUG`（0）、`DEBUG_OVERLAY`（0）、`MAX_CONCURRENT_ACTIVITIES`（2）、`X264_PRESET`、`TEMPORAL_UI_URL`（預設空）、`AUTH_ENABLED`、`COGNITO_*`。**不設** `S3_PUBLIC_ENDPOINT` / `DYNAMO_ENDPOINT` / `WORKER_URLS`。`S3_ENDPOINT` 預設不設（`s3_regional_endpoint = false`，見下方「presigned URL 的 endpoint」）。
`deploy-app.sh` 在 `DYNAMO_TABLE_PREFIX` / `RAW_BUCKET` / `MEDIA_BUCKET` / `REDIS_URL` / `TEMPORAL_ADDRESS`（api 另加 `SQS_QUEUE_URL`）任一缺少時**拒絕起容器**（app 預設值是 compose 用的 `tube-local-` / `tube-raw` / `localhost:7233`）。

### presigned URL 的 endpoint（`s3_regional_endpoint`）

背景：若用 `addressing_style="auto"`，boto3 1.35 會把 presigned URL 簽成 **global** endpoint `https://<bucket>.s3.amazonaws.com/...`。非 us-east-1 的新 bucket 在 DNS 傳播完成前（最多 ~24 小時）對 global endpoint 回 **307 redirect**，瀏覽器的 CORS preflight 不跟 redirect → apply 後第一天上傳會失敗。

app 已改成沒有 endpoint 時用 `addressing_style="virtual"` + `AWS_REGION` → presigned URL 是 `https://<bucket>.s3.ap-northeast-1.amazonaws.com/...`（regional），所以預設不注入 `S3_ENDPOINT`。`s3_regional_endpoint = true` 會改注入 `S3_ENDPOINT=https://s3.<region>.amazonaws.com`（path-style），保留給需要的情況。

### Worker auto scaling（Temporal task queue backlog）

| 指標（namespace `tube/temporal`，dimension `TaskQueue=video-processing`） | 來源 |
|---|---|
| `WorkflowBacklog` / `ActivityBacklog` / `TotalBacklog` | DescribeTaskQueue（enhanced）`approximate_backlog_count` |
| `ActivityPollers` | 正在 poll activity 的 worker identity 數 |
| `RunningWorkflows` | `count_workflows('TaskQueue="video-processing" AND ExecutionStatus="Running"')` |

- **scale-out**（alarm `tube-worker-backlog`，每分鐘、Maximum）：`FILL(TotalBacklog,0) + IF(RunningWorkflows>0 AND ActivityPollers==0, 1, 0) > 0` → step：backlog (0,10) +1、[10,40) +2、≥40 +4（warmup 180s）。第二項處理「0 台 worker」的起步（此時 workflow task 也卡在 queue）。alarm 持續 ALARM 就每分鐘再加，直到 max。
- **scale-in**（alarm `tube-worker-idle`）：`RunningWorkflows + TotalBacklog <= 0` 連續 10 分鐘 → `ExactCapacity = min`。只要還有一支影片在跑就不縮 → 不會砍掉跑到一半的 DAG（代價：尾段可能多開幾分鐘）。
- 指標缺值（publisher / Temporal 掛掉）→ `notBreaching`：不擴也不縮；另有 `tube-queue-metrics-missing` 告警。
- 多台 api 各自發同一個值 → 統計一律 Maximum，重複無妨。
- 從 0 台起步的延遲：alarm ~1 分鐘 + 開機 / 裝 docker / pull 映像 ~2–3 分鐘。要「立刻處理」設 `worker_asg_min_size = 1`。

### Security groups

| SG | ingress |
|---|---|
| alb | 80 ← CloudFront origin-facing prefix list |
| api | 8071 ← alb（trigger 8073 / metrics 不需要 ingress：都是 outbound） |
| worker | **無**（主動 long-poll Temporal） |
| temporal | 7233 ← api / worker（UI 只綁 127.0.0.1:8080，走 SSM port forwarding） |
| rds | 5432 ← temporal |
| redis | 6379 ← api / worker（worker 在狀態變更時 invalidate cache） |

影片上傳（瀏覽器 → S3）與播放（CloudFront → S3 OAC）都不經過 VPC。S3 / DynamoDB 走 **VPC gateway endpoint**（免費；worker 讀原片 / 寫 HLS 的大流量不經 NAT 的 $0.062/GB）。

### IAM（instance role，最小權限）

| role | 權限 |
|---|---|
| api instance（api + trigger + metrics 三個容器共用 IMDS） | **api**：`s3:PutObject` / `AbortMultipartUpload` / `ListMultipartUploadParts` on `raw/raw/*`（Create/UploadPart(presign)/Complete multipart 都是 PutObject）；DynamoDB `GetItem/PutItem/UpdateItem/Query` on 3 表 + index。**trigger**：`sqs:ReceiveMessage/DeleteMessage/ChangeMessageVisibility/GetQueueAttributes` on `tube-uploaded`。**metrics**：`cloudwatch:PutMetricData`（condition `cloudwatch:namespace = tube/temporal`） |
| worker instance | `s3:GetObject` on `raw/raw/*`；`s3:PutObject/GetObject/DeleteObject/AbortMultipartUpload` on `media/v/*`、`media/work/*`；`s3:ListBucket` on media（prefix `v/*`、`work/*`）；DynamoDB 同上 |
| 共用 | `AmazonSSMManagedInstanceCore`、`AmazonEC2ContainerRegistryReadOnly`、`ssm:GetParameter*` on `/tube/*`、CloudWatch Logs `/tube/*` |
| temporal instance | SSM core、`ssm:GetParameter` on `/tube-temporal/DB_PASSWORD`、Logs |
| GitHub Actions（`modules/cicd`） | ECR push（只限 `tube` repo）、`ssm:PutParameter` on `/tube/IMAGE_URI`、`ssm:SendCommand`、`ec2:DescribeInstances` |

## CloudFront / ALB（為什麼沒有 API Gateway）

- **一個 distribution、兩個 origin**：
  - `/v/*` → media bucket（**OAC**，SigV4；路徑原樣當 key：`/v/{id}/master.m3u8` → `v/{id}/master.m3u8`）。cache policy `Managed-CachingOptimized` → TTL 以 worker 上傳時設的 `Cache-Control` 為準（manifest `max-age=60`、segment / init `max-age=31536000, immutable`、縮圖 1 天）。不設 origin request policy → 播放器 demo 送的 `X-Throttle-Bps`（只給 compose 的 nginx `limit_rate` 用）不轉送、也不進 cache key。
  - 其餘 → 對外 ALB（`Managed-CachingDisabled` + `AllViewerExceptHostHeader`）。ALB SG 只放 CloudFront prefix list；listener 預設 **403**，只有帶正確 `X-Origin-Verify`（`random_password`，CloudFront custom header）才 forward 到 api TG。
- **為什麼沒有 API Gateway**：經過 api 的只有小 JSON（上傳本體、播放本體都不經過 api）→ ALB 就夠；API Gateway 只會多每 request 計價與 10MB payload / 30s 限制。
- **WAF**（us-east-1，per-IP / 5 分鐘）：`/api/*` + `/v1/*` 2000（上傳頁每 0.7 秒輪詢 DAG 進度，一個分頁 ~430 次）、全域 6000（看影片每 4 秒 video + audio segment，~150 次）。
- `price_class = PriceClass_200`（含日本 / 台灣邊緣節點）。
- **production 待補**：ALB 掛 ACM + CloudFront origin `https-only`（或 CloudFront VPC origin 直連 internal ALB）；自訂網域（CloudFront alias + ACM us-east-1，記得加進 `extra_cors_origins`）；付費內容改 CloudFront signed URL / cookie。

## Auth

Cognito user pool + SPA client 照建（沿用 Messenger / Google Docs 的 auth 模組），`COGNITO_*` 寫入 SSM。`auth_enabled` 預設 **false**；設 true 後上傳相關的 `/v1/videos*`（create / presign / parts / complete / abort）必須帶 `Authorization: Bearer <id token>`（`../app/auth.py`）。⚠ 目前前端不會送 token，開了上傳會 401。

## 單點（demo SPOF）

| 元件 | 掛掉的影響 | production |
|---|---|---|
| Temporal EC2 ×1 | 新影片停在 `QUEUED`（trigger 起不了 workflow → SQS 重送，最多 5 次後進 DLQ）；處理中的 DAG 暫停，回來後從 RDS 的事件歷史繼續 | Temporal Cloud，或 frontend / history / matching 各自成 ASG（history shard 數要先規劃） |
| RDS 單 AZ | 同上（Temporal 停擺）；資料有每日備份 | `multi_az = true` |
| Redis 單節點 | cache 失效（直打 DynamoDB）、那幾秒的觀看數遺失；不影響上傳 / 播放 | replication group Multi-AZ + TLS + AUTH |
| 單一 NAT | 該 AZ 掛掉時私有子網拉不到 ECR 映像（S3 / DynamoDB 走 endpoint 不受影響） | `single_nat_gateway = false` |

Temporal EC2 無狀態（狀態都在 RDS），t4g 預設開啟 simplified automatic recovery；tag 是 `app=tube-temporal`，CI/CD 部署永遠打不到。告警 `tube-temporal-status-check`。

## 監控

- Log groups：`/tube/app`（stream = `<api|trigger|metrics|worker>/<instance-id>`）、`/tube/temporal`（`temporal`、`temporal-ui`）。
- Metric filter → `tube/app`：`SqsEventFailed`、`SqsReceiveError`、`WorkerStopped`、`ViewFlushFailed`、`RedisFallback`、`TaskStatusWriteFail`、`UnhandledException`、`VideoReady`。
- 告警（SNS email）：api UnHealthyHost、ALB ELB 5xx、api CPU、`worker-stopped`、`sqs-event-failed`、DLQ 非空、主 queue 最舊訊息 > 5 分鐘、`temporal-backlog-stuck`（backlog 30 分鐘 > 200）、`queue-metrics-missing`、Temporal status check、RDS CPU / 剩餘空間 < 2GiB、CloudFront 5xx rate。另有兩個「動作是 auto scaling」的 alarm：`tube-worker-backlog`、`tube-worker-idle`。
- Dashboard `tube-overview`：backlog / running workflows vs worker 台數、SQS / VideoReady、ALB、CPU、CloudFront、Redis。

## 前置

- `terraform` ≥ 1.5
- AWS 認證已設定（`aws configure`，region ap-northeast-1）；本機要用 SSM port forwarding 的話裝 [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)
- IAM user 需有建立 VPC/EC2/EBS/ELB/CloudFront/WAF/S3/SQS/EventBridge/DynamoDB/RDS/ElastiCache/Cognito/IAM/ECR/SSM/CloudWatch/SNS 的權限
- 同帳號已 apply 過 Messenger / Google Docs（已有 GitHub OIDC provider）→ tfvars 設 `create_oidc_provider=false` + `existing_oidc_provider_arn`
- （選）遠端 state：先手動建 S3 bucket + DynamoDB table，再取消 `versions.tf` 的 backend 註解

## 部署步驟

```bash
cd YouTube/infra
cp terraform.tfvars.example terraform.tfvars   # 視需要調整規格/成本、alert_email、OIDC
terraform init
terraform plan      # 檢視
terraform apply     # 建立資源（會計費！CloudFront 約 5–10 分鐘、RDS 約 5–10 分鐘、ElastiCache 約 5 分鐘）
```

apply 後取得輸出：

```bash
terraform output cloudfront_url        # 對外服務網址
terraform output gha_deploy_role_arn   # 填到 GitHub repo variable
terraform output ecr_repository_url
terraform output asg_names
terraform output temporal_instance_id
```

## 首次部署 app（讓 EC2 真的跑起來）

EC2 開機時若 `IMAGE_URI` 還沒有對應映像，會跳過（無 app 可跑）。要讓服務上線，需先推一個映像：

**方式 A — 透過 CI/CD（建議）**
1. GitHub repo → Settings → Secrets and variables → Actions → Variables，新增
   `YOUTUBE_DEPLOY_ROLE_ARN` = `terraform output -raw gha_deploy_role_arn`。
   （每個 demo 各自一個 deploy role：只能推自己的 ECR / 打自己 tag 的 instance。）
2. 手動觸發 `Deploy YouTube to AWS` workflow（`.github/workflows/deploy-youtube.yml`；infra apply 後可把 `push:` 區塊取消註解改為自動）。
3. workflow：`pytest -q tests`（HLS 單元測試 + Temporal time-skipping 的 DAG 測試）→ build（linux/arm64）→ 推 ECR → 更新 `/tube/IMAGE_URI`（之後才擴出來的 worker 開機直接拉新版）→ SSM run-command **分段**部署：
   - `role=worker` 一次一半（沒有 running worker 就跳過）：SIGTERM → Temporal worker 停止接新任務，5 秒後取消剩下的 activity → Temporal 重排到另一半；
   - `role=api` 一次一半：每台依序換 trigger → api（ALB deregister 30s）→ metrics，`/health` 通過才換下一批。
   - Temporal / RDS / Redis 不受影響（不帶 `app=tube` tag）。
   - ⚠ workflow 程式碼有不相容改動時，處理到一半的影片在新 worker 上 replay 會 non-determinism 失敗 → 用 `workflow.patched()`，或等 `RunningWorkflows = 0` 再部署。

**方式 B — 手動推一次**
```bash
REPO=$(terraform output -raw ecr_repository_url)
aws ecr get-login-password --region ap-northeast-1 | docker login --username AWS --password-stdin "${REPO%/*}"
docker buildx build --platform linux/arm64 -t "$REPO:latest" --push ../    # app 在上一層（YouTube/）
aws ssm put-parameter --name /tube/IMAGE_URI --type String --value "$REPO:latest" --overwrite
run() { aws ssm send-command --document-name AWS-RunShellScript --max-concurrency "$2" \
  --targets Key=tag:app,Values=tube Key=tag:role,Values="$1" \
  --parameters "commands=[\"$3\"]"; }
run worker 50% /usr/local/bin/deploy-app.sh     # worker 若是 0 台會沒有目標，正常
run api 50% /usr/local/bin/deploy-app.sh
```

驗證：打開 `terraform output -raw cloudfront_url` → 上傳一支影片 → 約 1 分鐘內 `tube-worker-backlog` 進入 ALARM、worker ASG 從 0 擴出 → 處理完成後 10 分鐘縮回 0。

## Temporal UI（不對外，SSM port forwarding）

UI 只綁在 Temporal instance 的 `127.0.0.1:8080`（不開 SG、不經 ALB / CloudFront）。從本機轉發：

```bash
aws ssm start-session --region ap-northeast-1 \
  --target "$(terraform output -raw temporal_instance_id)" \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8080"],"localPortNumber":["8079"]}'
# → 瀏覽器開 http://localhost:8079（與 compose 的 Temporal UI 同一個 port）
```

想讓 demo 頁的「在 Temporal UI 看這個 workflow」連結可點：`temporal_ui_url = "http://localhost:8079"` 後 apply、重新部署 api（只有開著上面那條 port forwarding 的人點得開）。

本機要直接用 Temporal CLI / SDK 連 7233：同上把 `portNumber` 換成 `7233`（session 落在 Temporal instance 上，轉到它自己的 7233），`temporal --address localhost:7233 workflow list`。

## 維運小抄

```bash
# Temporal：在 instance 上用容器內建的 CLI
aws ssm start-session --target "$(terraform output -raw temporal_instance_id)"
  sudo docker exec temporal temporal workflow list --query 'ExecutionStatus="Running"'
  sudo docker exec temporal temporal task-queue describe --task-queue video-processing
  sudo docker logs --tail 100 temporal

# worker 擴縮狀態
aws cloudwatch describe-alarms --alarm-names tube-worker-backlog tube-worker-idle \
  --query 'MetricAlarms[].[AlarmName,StateValue]' --output table
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$(terraform output -json asg_names | jq -r .worker)" \
  --query 'AutoScalingGroups[0].[DesiredCapacity,length(Instances)]'

# DLQ 有東西（同一則上傳事件失敗 5 次）→ 修好後 redrive 回主 queue
aws sqs start-message-move-task --source-arn "$(aws sqs get-queue-attributes \
  --queue-url "$(aws sqs get-queue-url --queue-name tube-uploaded-dlq --query QueueUrl --output text)" \
  --attribute-names QueueArn --query Attributes.QueueArn --output text)"
```

`terraform destroy` 會刪掉 S3 裡的所有影片（`s3_force_destroy = true`）、DynamoDB 表與 RDS（`skip_final_snapshot`）。

## 成本注意（ap-northeast-1 on-demand 粗估，USD / 月，730 小時）

| 項目 | 規格 | worker min 0（閒置） | worker 常駐 4 台 |
|---|---|---|---|
| EC2 api | t4g.small × 2（$0.0216/h） | $32 | $32 |
| EC2 Temporal | t4g.small × 1 | $16 | $16 |
| EC2 worker | c7g.large（~$0.091/h on-demand；Spot 約 3–4 折） | ~$0（只在有影片時開；例：每天 4 台跑 1 小時 ≈ $11） | on-demand $266 / Spot ~$90 |
| RDS PostgreSQL | db.t4g.micro 單 AZ + 20GB gp3 | $22 | $22 |
| ElastiCache | cache.t4g.micro × 1 | $19 | $19 |
| EBS gp3 | api 2×20 + Temporal 20（+ worker 40GB/台） | $6 | $21 |
| NAT Gateway | 1 個（+ 流量 $0.062/GB；S3 / DynamoDB 走 endpoint 不算） | $45 | $45 |
| ALB | 固定費 + LCU（低流量） | $20–25 | $20–25 |
| Public IPv4 | ALB ×2 + NAT EIP | $11 | $11 |
| CloudFront + WAF | web ACL $5 + 2 rules $2 + request 費；**傳輸 $0.114/GB（日本）另計** | $8+ | $8+ |
| S3 / DynamoDB / SQS / EventBridge | 低用量（S3 $0.025/GB-月） | $1–5 | $1–5 |
| CloudWatch | ~20 alarms（metric math 依指標數計）+ 5 custom metrics + dashboard + logs | $8–12 | $8–12 |
| **合計** | | **約 $190–200 / 月（≈ $0.27 / 小時）** | **on-demand 約 $480 / Spot 約 $300** |

- 影片 egress 是最大的變動成本：1 支 720p 影片 ~2.8 Mbps，1,000 次 × 5 分鐘 ≈ 105GB ≈ $12。CloudFront cache 命中率越高，回源（S3 GET）越少。
- 不用時 `terraform destroy`（或把 api ASG 設 0、停 Temporal EC2 / RDS；NAT / ALB / ElastiCache 仍持續計費）。
- production 再升級：`single_nat_gateway=false`、RDS `multi_az`、Redis replication group + TLS、Temporal Cloud 或分 service 部署、ALB 加 ACM + https origin、`by_created` GSI 分桶、DynamoDB PITR。
