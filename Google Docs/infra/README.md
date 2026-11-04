# Infra — AWS 部署 (Terraform)

Google Docs（協作編輯）的 production 雲端部署。架構：CloudFront (WAF) → 對外 ALB (origin-verify header) → gateway ASG ⇄ doc ASG、viewer ASG (`/view/*`)、gc（皆 Docker）+ 自架 etcd / Cassandra / Redpanda（EC2）。

app 原始碼在 `../`（`Google Docs/`，FastAPI + WebSocket + SSE，同一個 image 靠 `ROLE` 分 gateway:8053 / doc:8051 / viewer:8061 / gc:8062，`/health`）。
`../docker-compose.yml` 就是本地版的同一條 code path：雲端只把 compose 的每個 service 換成 ASG / EC2，env 名稱完全相同。

```
                    ┌──────────────────────────── VPC (ap-northeast-1) ─────────────────────────────────┐
                    │  public subnets             private subnets                                      │
 Client ──wss/https─┼─► ALB :80 ──(X-Origin-Verify)─┬─► gateway ASG :8053 ──/internal/ws 代理──► doc ASG :8051
   │                │   SG: 只放 CloudFront          │   (stateless, 1–4)                        (文件 owner, 2–4)
   ▼                │   prefix list                  │   /、/v1/*、/api/*、/ws                    │ OT 定序 + 持久化
 CloudFront ────────┘   沒帶 header → 403            │                                           │ + 廣播 + snapshot
 (+ WAF per-IP)     │                                └─► viewer ASG :8061（/view/* SSE，1–4）   │
                    │                                        ▲ consume doc-ops                  │ produce doc-ops
                    │                                        └──────── Redpanda :9092 ◄─────────┘
                    │                                                  (t4g.medium, 固定 IP .70)
                    │   gateway / doc / viewer / gc ──register / watch──► etcd :2379 (t4g.micro, 固定 IP .50)
                    │   gateway / doc / viewer / gc ──CQL──────────────► Cassandra :9042 (t4g.large × N, 固定 IP .60+i)
                    │   gc（固定 1 台）：離線 GC 舊 ops + 一次性 schema init
                    └────────────────────────────────────────────────────────────────────────────────────┘
```

## 資料層與角色

- **Cassandra（自架 EC2，官方 `cassandra:4.1`，`cassandra_node_count` 台，預設 1）**：operation store + metadata store（`../app/store.py`）。
  - keyspace `gdocs`（SimpleStrategy，`CASSANDRA_RF = min(3, node_count)`）、表 `docs` / `docs_by_user` / `ops` / `snapshots`。
  - ops 寫入是 **LWT `INSERT ... IF NOT EXISTS`**（`LOCAL_SERIAL`）＝ fencing：同一個 `(doc_id, seq)` 只有一個 owner 寫得進去；一般讀寫 `LOCAL_QUORUM`。
  - 每台固定私有 IP（第 i 台 = 第 `i % 2` 個私有子網的 `.60+i`，輪流放兩個 AZ），第 0 台是 seed；資料在**獨立 EBS gp3**（`/var/lib/cassandra`，instance 重建時保留）。多台時非 seed 依序延後 120 秒啟動（Cassandra 不允許多台同時 bootstrap）。
  - IP 清單寫進 SSM `/gdocs/CASSANDRA_HOSTS`；`CASSANDRA_DC=datacenter1`（GossipingPropertyFileSnitch）。
  - ⚠ `node_count=2` 不建議：RF=2 時 QUORUM=2，任一台掛掉寫入就失敗，沒有比 1 台更可用。正式版 3 台。
  - ⚠ 未開 `PasswordAuthenticator` 與 client TLS，只靠 SG（9042 只開給 app 四種角色）。
- **Redpanda（自架 EC2，`redpandadata/redpanda:v24.2.7`，單台）**：Kafka API（`../app/bus.py`，aiokafka PLAINTEXT）。
  - topic `doc-ops`、6 partitions、`retention.ms` 1 天，開機時 user-data 建（同 compose 的 `init-topic`）。key = `doc_id` → 同一份文件的 op 在同一個 partition 內保序。
  - 每台 viewer 用自己的 consumer group（`viewer-<NODE_ID>`）讀**全部** partition。
  - advertise 固定私有 IP `.70:9092`，寫進 SSM `/gdocs/KAFKA_BOOTSTRAP`。資料在獨立 EBS gp3。
- **etcd（單台 EC2，`quay.io/coreos/etcd:v3.5.17`）**：沿用 Messenger 的模組。四種角色都 grant lease → `nodes/{role}/{node_id}`；gateway 與 doc server watch `nodes/doc/`，用同一份 healthy 清單在本地算 consistent hashing ring（`../app/registry.py`、`../app/ring.py`）。固定 IP `.50`，寫進 SSM `/gdocs/ETCD_URL`。
- **四組 ASG（同一映像，靠 `ROLE` env 區分）**：
  - `gateway`：對外 HTTP + WebSocket 入口 + Metadata API（`/v1/docs`）+ 靜態 UI；掛 ALB 預設 rule。`/ws` 依 ring 找 owner，**代理** WebSocket 到 doc server 的 `ADVERTISE_WS`。stateless，可任意擴縮。
  - `doc`：文件 owner（OT 定序 + 持久化 + 廣播 + 游標 + snapshot），不掛 ALB；在 etcd 註冊 `ADVERTISE_WS=ws://<private-ip>:8051/internal/ws`、`ADVERTISE_HTTP=http://<private-ip>:8051`（IMDSv2 取私有 IP、容器 `--network host`，與 Messenger 的 pubsub 相同做法）。
  - `viewer`：消費 Kafka、SSE 推給唯讀使用者；掛 ALB 的 **`/view/*` rule**。`PUBLIC_PATH=""` → gateway 回給瀏覽器的 `viewer_url` 就是 `/view/{doc_id}/events`，ALB 不剝前綴、原樣轉給 viewer。任何一台 viewer 都能服務任何文件（讀全部 partition + 沒人在看的文件從 Cassandra 載入），所以**不需要 sticky**。
  - `gc`：**固定 1 台**，離線刪 snapshot 之前、超過 `RETAIN_OPS` 的舊 ops；也是唯一跑 schema init 的地方（不會多台同時下 DDL）。
  - `NODE_ID = <role>-<instance-id>`。

注入容器的環境變數（SSM `/gdocs/*` + user_data，寫成 `/etc/gdocs/app.env`）：`ROLE`、`NODE_ID`、`PORT`、`ADVERTISE_WS`、`ADVERTISE_HTTP`、`PUBLIC_PATH`（空）、`ETCD_URL`、`CASSANDRA_HOSTS`、`CASSANDRA_DC`、`CASSANDRA_RF`、`KAFKA_BOOTSTRAP`、`KAFKA_TOPIC`（doc-ops）、`LEASE_TTL_S`（5）、`SNAPSHOT_EVERY`（50）、`RETAIN_OPS`（200）、`GC_INTERVAL_S`（30）、`ALLOW_DEBUG`（0）、`AUTH_ENABLED`、`COGNITO_*`。

### Security groups

| SG | ingress |
|---|---|
| alb | 80 ← CloudFront origin-facing prefix list |
| gateway | 8053 ← alb |
| doc | 8051 ← gateway（`/internal/ws` 代理、`/internal/docs/*`、`/debug/*`） |
| viewer | 8061 ← alb（SSE）、gateway（`/api/cluster` 讀 `/debug/state`） |
| gc | 8062 ← gateway（`/debug/state`） |
| etcd | 2379 ← gateway / doc / viewer / gc；2380 ← self |
| cassandra | 9042 ← gateway / doc / viewer / gc；7000 ← self |
| redpanda | 9092 ← doc / viewer；33145 ← self |

## 為什麼自架 Cassandra / Redpanda（而不是託管服務）

- **同一條 code path**：compose 驗過的 `CassandraStore` / `KafkaBus` 原封不動上雲，只換 env。
- **Amazon Keyspaces**（託管 Cassandra 相容）是 production 的替代方案，但：
  1. 只收 **TLS 9142 + SigV4**（或 service-specific credential）→ app 要加 SSL context 與 auth provider；
  2. **CQL 相容性落差**：`/v1/docs/{id}/storage` 用的 `COUNT / MIN / MAX` 聚合、LWT 的行為與計費、`SimpleStrategy` keyspace DDL 都不同；
  3. 換過去要重新驗證 LWT fencing（本設計正確性的核心）。
- **MSK**：MSK Serverless 只收 **IAM SASL**（SASL_SSL + OAUTHBEARER）→ aiokafka 要接 `aws-msk-iam-sasl-signer` token provider；**MSK provisioned** 可走 PLAINTEXT，是託管替代方案（最少 2 broker，月費遠高於 1 台 t4g.medium）。
- Redpanda 單點的影響很小：publish 是 best-effort（Kafka 不可用不擋編輯），viewer 看到 seq 跳號會從 Cassandra 重載。真相永遠在 operation store。

## 為什麼沒有 API Gateway

- **HTTP API** 不能代理 WebSocket Upgrade → `/ws` 連不上；SSE 長回應也會被 30 秒整合逾時切斷。
- **WebSocket API** 也不採用：每則訊息 + 連線分鐘計價（每次按鍵、每 100ms 游標都是一則）、單一連線最長 2 小時、廣播要對每條連線各打一次 `@connections` POST（一個 op 給 100 位編輯者 = 100 次 RPC），而 doc owner 本來就在記憶體裡直接 fan-out。
- 改為 **CloudFront（原生支援 WebSocket）→ 對外 ALB**（與 Messenger 相同）：
  - ALB SG 只放 `com.amazonaws.global.cloudfront.origin-facing`；listener 預設回 **403**，只有帶正確 `X-Origin-Verify`（`random_password`，CloudFront custom header 注入）才 forward：priority 1 `/view/*` → viewer TG，priority 10 其餘 → gateway TG；
  - ALB `idle_timeout = 300`；app 端 `--ws-ping-interval 20`、SSE 每 15 秒一行 `: ping`，CloudFront origin 讀取逾時（30s，封包間隔）也不會觸發；
  - WAF（per-IP rate limit）掛在 CloudFront：`/api/*` + `/v1/*` 每 5 分鐘 1000（前端每個分頁約 250 次輪詢），全域 3000；只計 HTTP request 與 `/ws` 握手、SSE 建立。
- **production 待補**：ALB 掛 ACM 憑證 + CloudFront origin 改 `https-only`；或改用 **CloudFront VPC origin** 直連 internal ALB。

## Auth

Cognito user pool + SPA client 照建（沿用 Messenger 的 auth 模組），COGNITO_* 寫入 SSM。`auth_enabled` 預設 **false**；設 true 後 `/ws` 必須帶 `?token=<id token>`（gateway 驗 JWT，`../app/auth.py`）。注意：`POST /v1/docs` 目前用 body 的 `user_id`，不受 `AUTH_ENABLED` 保護。

## 單點（demo SPOF）

| 元件 | 掛掉的影響 | production |
|---|---|---|
| etcd ×1 | doc server 無法 keepalive → `LEASE_TTL_S` 後 ring 變空 → `/ws` 一律 1013；正確性仍由 Cassandra LWT 保證 | 3 台跨 3 AZ（`--initial-cluster` 靜態成員） |
| Cassandra ×1 | 讀寫全失敗 → 編輯中斷、列表 / viewer 載入失敗 | `cassandra_node_count=3`（RF 3、LOCAL_QUORUM 容忍 1 台）或 Keyspaces |
| Redpanda ×1 | 只有 viewer 即時推送中斷（編輯不受影響、viewer 會從 DB 補） | 3 broker（RF 3）或 MSK |

三者都不放 ASG（成員身分綁固定 IP + data dir），tag 是 `app=gdocs-etcd` / `gdocs-cassandra` / `gdocs-redpanda`，CI/CD 部署永遠打不到。告警：`gdocs-<元件>-status-check`（EC2 StatusCheckFailed）。

## 監控

- Log group `/gdocs/app`（awslogs driver，stream = `<role>/<instance-id>`）。
- Metric filter → `gdocs/app` namespace：`DocHandoff`（`doc_handoff`）、`SeqConflict`（`seq_conflict`，告警）、`OpGap`（`op gap`，告警）、`KafkaPublishFailed`（> 10 / 5 分告警）、`ViewerGapReload`、`LeaseExpired`。
- 告警：ALB 兩個 TG 的 UnHealthyHost、ELB 5xx、四組 ASG CPU、Cassandra CPU（t4g credit 用完會降速）、自架元件 status check、CloudFront 5xx rate。
- Dashboard `gdocs-overview`。

## 前置

- `terraform` ≥ 1.5
- AWS 認證已設定（`aws configure`，region ap-northeast-1）
- IAM user 需有建立 VPC/EC2/EBS/ELB/CloudFront/WAF/Cognito/IAM/ECR/SSM/CloudWatch/SNS 的權限
- 同帳號已 apply 過 Messenger 等 demo（已有 GitHub OIDC provider）→ tfvars 設 `create_oidc_provider=false` + `existing_oidc_provider_arn`
- （選）遠端 state：先手動建 S3 bucket + DynamoDB table，再取消 `versions.tf` 的 backend 註解

## 部署步驟

```bash
cd "Google Docs/infra"
cp terraform.tfvars.example terraform.tfvars   # 視需要調整規格/成本、alert_email、OIDC
terraform init
terraform plan      # 檢視
terraform apply     # 建立資源（會計費！CloudFront 建立約 5–10 分鐘；Cassandra 首次開機約 1–2 分鐘）
```

apply 後取得輸出：

```bash
terraform output cloudfront_url        # 對外服務網址
terraform output ws_url                # wss://<cloudfront>/ws
terraform output gha_deploy_role_arn   # 填到 GitHub repo variable
terraform output ecr_repository_url
terraform output cassandra_hosts
terraform output kafka_bootstrap
terraform output asg_names
```

## 首次部署 app（讓 EC2 真的跑起來）

EC2 開機時若 `IMAGE_URI` 還沒有對應映像，會跳過（無 app 可跑）。要讓服務上線，需先推一個映像：

**方式 A — 透過 CI/CD（建議）**
1. GitHub repo → Settings → Secrets and variables → Actions → Variables，新增
   `GDOCS_DEPLOY_ROLE_ARN` = `terraform output -raw gha_deploy_role_arn`。
   （刻意不用其他 demo 共用的 `AWS_DEPLOY_ROLE_ARN`：每個 demo 的 deploy role 只能推自己的 ECR / 打自己的 instance。）
2. 手動觸發 `Deploy Google Docs to AWS` workflow（`.github/workflows/deploy-gdocs.yml`；infra apply 後可把 `push:` 區塊取消註解改為自動）。
3. workflow：`pytest -q tests`（含 node 跑 JS 交叉驗證）→ build（linux/arm64）→ 推 ECR → 更新 `/gdocs/IMAGE_URI` →
   **schema init**（SSM 在 gc 那台跑 `deploy-app.sh schema` = `python -m app.tools.ensure_schema`）→ SSM run-command **分段**部署：
   - `role=doc` 一次一台（`--max-concurrency 1`）：`docker stop -t 20` 送 SIGTERM → revoke lease → ring 立刻變 → 寫 snapshot + 4302 moved → client 經 gateway 重連到新 owner；新容器 `/health` 通過才換下一台；
   - `role=viewer`、`role=gateway` 各一次一半（`50%`）：EventSource / WebSocket 自動重連到另一半；
   - `role=gc`。

**方式 B — 手動推一次**
```bash
REPO=$(terraform output -raw ecr_repository_url)
aws ecr get-login-password --region ap-northeast-1 | docker login --username AWS --password-stdin "${REPO%/*}"
docker buildx build --platform linux/arm64 -t "$REPO:latest" --push ../    # app 在上一層（Google Docs/）
aws ssm put-parameter --name /gdocs/IMAGE_URI --type String --value "$REPO:latest" --overwrite
run() { aws ssm send-command --document-name AWS-RunShellScript --max-concurrency "$2" \
  --targets Key=tag:app,Values=gdocs Key=tag:role,Values="$1" \
  --parameters "commands=[\"$3\"]"; }
run gc 1 "/usr/local/bin/deploy-app.sh schema"    # 先建 schema
run doc 1 /usr/local/bin/deploy-app.sh            # 再 doc（一次一台）→ viewer / gateway / gc
run viewer 50% /usr/local/bin/deploy-app.sh
run gateway 50% /usr/local/bin/deploy-app.sh
run gc 1 /usr/local/bin/deploy-app.sh
```

（首次 apply 時 gc 開機會自己先跑一次 schema init；doc / viewer / gateway 在 keyspace 建好前會一直重試連線，`--restart unless-stopped` 自動拉起。）

## 維運小抄

```bash
aws ssm start-session --target "$(terraform output -json cassandra_instance_ids | jq -r '.[0]')"
  sudo docker exec cassandra nodetool status
  sudo docker exec -it cassandra cqlsh -e "SELECT count(*) FROM gdocs.ops"
aws ssm start-session --target "$(terraform output -raw redpanda_instance_id)"
  sudo docker exec redpanda rpk topic describe doc-ops -p
aws ssm start-session --target "$(terraform output -raw etcd_instance_id)"
  sudo docker exec etcd etcdctl get --prefix /gdocs/ --keys-only
```

`terraform destroy` 會連 EBS 資料盤一起刪（Cassandra 的 ops / snapshot 全部消失）；要留資料先對 `gdocs-cassandra-data-*` 打 EBS snapshot。

## 成本注意（ap-northeast-1 on-demand 粗估，USD / 月）

| 項目 | 規格 | 約 |
|---|---|---|
| EC2 app | t4g.small × 6（gateway 2 + doc 2 + viewer 1 + gc 1） | $95 |
| Cassandra | t4g.large × 1 | $63 |
| Redpanda | t4g.medium × 1 | $32 |
| etcd | t4g.micro × 1 | $8 |
| EBS gp3 | root + 資料盤（Cassandra 50GB、Redpanda 30GB）約 190GB | $18 |
| NAT Gateway | 1 個（+ 流量 $0.062/GB） | $45 |
| ALB | 固定費 + LCU（低流量） | $20–25 |
| Public IPv4 | ALB ×2 + NAT EIP | $11 |
| CloudFront + WAF | web ACL $5 + 2 rules $2 + request 費 | $8+ |
| CloudWatch | ~20 alarms + dashboard + logs | $5–10 |
| **合計** | | **約 $300 / 月（≈ $0.42 / 小時）** |

不用時 `terraform destroy`（或把四組 ASG desired 設 0、停掉三台自架 EC2；NAT / ALB 仍持續計費）。
`terraform.tfvars` 預設已走省錢設定（單一 NAT、etcd / Cassandra / Redpanda 各 1 台）。production 再升級 `single_nat_gateway=false`、etcd 3 台、`cassandra_node_count=3`（Cassandra 改 m7g.large 以上非 burstable）、Redpanda 3 台或 MSK、ALB 加 ACM + https origin、`SNAPSHOT_EVERY` 拉到 2k–10k。
