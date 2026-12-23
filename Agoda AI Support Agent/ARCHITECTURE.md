# 架構圖：本地版與雲端版

兩個版本跑的是同一份程式、同一個 `Dockerfile`。`ROLE` 決定容器扮演哪個服務，環境變數決定它連到哪裡。

- [對照表](#對照表)
- [本地版：docker compose + Ollama](#本地版docker-compose--ollama)
- [雲端版：AWS + Terraform](#雲端版aws--terraform)

兩個版本各有三張圖：對話與退款怎麼走、知識庫怎麼更新、整套怎麼啟動或部署。

## 對照表

| 用途 | 本地版 | 雲端版 |
|---|---|---|
| 設定檔 | `docker-compose.yml` + `docker-compose.local.yml` | `infra/`（Terraform，`ap-northeast-1`） |
| 入口 | nginx `:8080`（HTTP / WS） | CloudFront（HTTPS / WSS）→ ALB `:80` |
| Chat Service | `api-1`、`api-2` 兩個容器 | app ASG，預設 2 台 EC2（1–4 台） |
| Retrieval、Booking | 各 1 個容器，兩台 api 共用 | 每台 app EC2 各跑一份，用 `127.0.0.1` 互叫 |
| LLM | Mac 主機上的 Ollama `qwen2.5:7b` | 預設 `mock`；可改用 Claude API |
| Embedding | fastembed `bge-small-zh-v1.5` | 預設 `hash`；fastembed 要另外 build |
| 資料庫 | `pgvector/pgvector:pg16` 容器 | RDS PostgreSQL 16（pgvector） |
| Session、`kb:version` | Redis 容器 | ElastiCache Redis |
| 知識庫檔案 | MinIO `agoda-kb` | S3（versioning） |
| 知識庫事件 | api 寫入 Redis Stream `kb-events` | S3 → EventBridge → SQS（+ DLQ） |
| 初始化 | `init` 容器，跑完就結束 | ingest EC2 部署時先跑一次 `init` |
| 設定與機密 | compose 的 `environment`、`.env` | SSM Parameter Store |

## 本地版：docker compose + Ollama

### 對話與退款

```mermaid
flowchart TB
  user["瀏覽器"]

  subgraph mac["Mac 主機"]
    subgraph compose["Docker Desktop（docker compose）"]
      nginx["nginx :8080"]
      api["Chat Service × 2<br/>api-1 :8090<br/>api-2 :8091"]
      redis[("Redis :6390")]
      retrieval["retrieval :8092<br/>BM25、pgvector、Wiki"]
      booking["booking :8093<br/>Policy Engine"]
      pg[("Postgres :5440<br/>pgvector")]
    end
    ollama["Ollama :11434<br/>qwen2.5:7b"]
  end

  user -->|"HTTP / WebSocket"| nginx
  nginx -->|"least_conn"| api
  api -->|"session"| redis
  api -->|"檢索"| retrieval
  api -->|"訂單、退款"| booking
  api -->|"產生回答"| ollama
  retrieval --> pg
  booking --> pg
```

- 圖上的 port 是 Mac 上看到的。容器之間走 compose 網路，Postgres、Redis、MinIO 用各自的預設 port `5432`、`6379`、`9000`。
- 容器用 `host.docker.internal:11434` 連到 Mac 上的 Ollama。Ollama 裝在主機而不是容器裡，因為 Docker Desktop 的容器用不到 Apple GPU。Ollama 沒開時，回答會降級成節錄原文。
- Session 存在 Redis，所以關掉其中一台 api，對話仍接得上。

### 知識庫更新

```mermaid
flowchart LR
  api["api-1 / api-2"]
  minio[("MinIO<br/>agoda-kb")]
  stream["Redis Stream<br/>kb-events"]
  ingest["ingest :8094<br/>切段、embedding"]
  pg[("Postgres")]
  ver["Redis<br/>kb:version"]
  retrieval["retrieval"]

  api -->|"1. 儲存 *.md"| minio
  api -->|"2. XADD"| stream
  stream -->|"3. 讀事件"| ingest
  minio -->|"4. 讀檔"| ingest
  ingest -->|"5. 換上新段落"| pg
  ingest -->|"6. 版本 +1"| ver
  ver -->|"7. 版本變了"| retrieval
  pg -->|"8. 重載索引"| retrieval
```

在頁面的「知識庫」分頁存檔，就會走一次這個流程。`kb-events` 和 `kb:version` 在同一個 Redis 裡。直接改 MinIO 裡的檔案不會觸發更新，因為事件是 api 送出的。

### 啟動順序

```mermaid
flowchart LR
  subgraph files["疊加兩份設定"]
    base["docker-compose.yml<br/>服務、port、資料層"]
    local["docker-compose.local.yml<br/>Ollama、fastembed"]
  end
  image["image<br/>agoda-agent:local-full"]
  deps["postgres（healthy）<br/>redis、minio"]
  init["init<br/>建表、種子資料<br/>上傳 kb/、第一次 ingestion"]
  apps["retrieval、booking<br/>ingest、api-1、api-2"]
  nginx["nginx :8080"]
  models[("models volume<br/>bge-small-zh")]

  base & local --> image
  image --> init
  deps --> init
  init -->|"成功結束"| apps
  apps --> nginx
  init -->|"第一次啟動時下載"| models
  models -->|"之後離線使用"| apps
```

`ollama serve` 和 `ollama pull` 要自己在 Mac 上執行，compose 不會管它。指令見 [README](./README.md#本地完整版macos全部離線)。

## 雲端版：AWS + Terraform

> Terraform 只通過 `terraform validate`，還沒有實際 apply 過。下面畫的是設定檔會建出來的樣子。

### 對話與退款

```mermaid
flowchart TB
  user["瀏覽器"]
  cf["CloudFront<br/>快取 /static/*"]

  subgraph vpc["VPC 10.30.0.0/16，2 個 AZ"]
    subgraph public["Public subnets"]
      alb["ALB :80<br/>只收 CloudFront"]
    end
    subgraph private["Private subnets"]
      subgraph app["app ASG：每台 EC2 都有這三個容器"]
        api["api :8090<br/>Chat Service"]
        retrieval["retrieval :8092"]
        booking["booking :8093"]
      end
      redis[("ElastiCache<br/>Redis")]
      rds[("RDS PostgreSQL<br/>pgvector")]
    end
  end
  claude["Claude API<br/>選用"]

  user -->|"HTTPS / WSS"| cf
  cf -->|"HTTP"| alb
  alb --> api
  api -->|"localhost"| retrieval
  api -->|"localhost"| booking
  api -->|"session"| redis
  retrieval --> rds
  booking --> rds
  api -->|"經 NAT Gateway"| claude
```

- Claude API 只有在 `LLM_PROVIDER=anthropic` 時才會用到，預設的 `mock` 不會對外呼叫 LLM。
- Private subnet 對外的連線都走 NAT，包括 S3、SQS、SSM 和 ECR。為了讓圖好讀，只標出 Claude API 那一條。NAT 預設只有 1 個。
- Security group 只開放 CloudFront → ALB `:80` → app `:8090`；RDS 和 Redis 只收 app 與 ingest 共用的那個 security group。
- 這份 Terraform 沒有部署 Ollama，也沒有傳入 `OLLAMA_URL`。雲端要用本機模型得另外加。

### 知識庫更新

```mermaid
flowchart LR
  src["管理者 / CI<br/>或頁面（經 api）"]
  s3[("S3<br/>kb bucket")]
  eb["EventBridge<br/>*.md 建立 / 刪除"]
  sqs["SQS<br/>kb-events"]
  dlq["DLQ"]
  ingest["ingest ASG<br/>1 台 EC2"]
  rds[("RDS")]
  ver["ElastiCache<br/>kb:version"]
  retrieval["retrieval"]

  src -->|"1. 上傳"| s3
  s3 -->|"2. 事件"| eb
  eb -->|"3. 送入"| sqs
  sqs -->|"4. 讀事件"| ingest
  sqs -->|"失敗 3 次"| dlq
  s3 -->|"5. 讀檔"| ingest
  ingest -->|"6. 換上新段落"| rds
  ingest -->|"7. 版本 +1"| ver
  ver -->|"8. 版本變了"| retrieval
  rds -->|"9. 重載索引"| retrieval
```

和本地版的差別只在事件來源：這裡由 S3 自己發事件，所以直接改 bucket 裡的檔案也會更新。

### 部署、設定與監控

```mermaid
flowchart LR
  dev["開發者"]
  tf["Terraform<br/>infra/"]
  ecr["ECR<br/>arm64 image"]
  ssm["SSM Parameter Store<br/>連線字串、LLM 設定<br/>ANTHROPIC_API_KEY"]
  run["SSM Run Command"]

  subgraph ec2["app / ingest EC2"]
    script["deploy-app.sh"]
    box["依 ROLES 啟動容器"]
  end

  metrics["ALB、SQS、RDS 指標"]
  logs["CloudWatch Logs<br/>/agoda-agent/角色"]
  alarm["CloudWatch Alarms"]
  sns["SNS → email"]

  dev -->|"terraform apply"| tf
  tf -->|"建立資源、寫入設定"| ssm
  dev -->|"docker buildx --push"| ecr
  dev -->|"手動寫入 API key"| ssm
  dev -->|"send-command"| run
  run --> script
  ssm -->|"產生 env 檔"| script
  ecr -->|"docker pull"| script
  script --> box
  box --> logs
  metrics --> alarm
  alarm --> sns
```

- EC2 開機時也會自己跑一次 `deploy-app.sh`，之後改版才用 Run Command 觸發。
- 第一次部署要先送 ingest 那台，它會跑 `init` 建表並上傳知識庫，再送 app。
- 警報有五個：Chat 5xx、unhealthy host、DLQ 不是空的、知識庫事件積壓超過 10 分鐘、RDS CPU 超過 80%。要設 `alert_email` 才會寄信。

### Terraform 模組

| 模組 | 建立的資源 |
|---|---|
| [`network`](./infra/modules/network/main.tf) | VPC、public / private subnets、Internet Gateway、NAT |
| [`security`](./infra/modules/security/main.tf) | ALB、app、RDS、Redis 的 security groups |
| [`data`](./infra/modules/data/main.tf) | RDS PostgreSQL、ElastiCache Redis，連線字串寫進 SSM |
| [`kb`](./infra/modules/kb/main.tf) | S3 bucket、EventBridge rule、SQS、DLQ |
| [`compute`](./infra/modules/compute/main.tf) | ECR、IAM role、ALB、app ASG、ingest ASG、SSM 參數 |
| [`edge`](./infra/modules/edge/main.tf) | CloudFront |
| [`monitoring`](./infra/modules/monitoring/main.tf) | CloudWatch Alarms、SNS |

部署指令、費用與已知限制見 [`infra/README.md`](./infra/README.md)。
