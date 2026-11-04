# Google Docs

依「Design Google Docs」PDF 實作的可跑原型：建立文件 → 多人透過 WebSocket **同時編輯同一份文件** → 所有人最終看到**逐字相同**的內容（OT）→ 看得到彼此的游標；唯讀使用者走 Kafka → viewer cluster → SSE；operation log 用 snapshot + GC 控制大小。

設計依據見 [`DESIGN.md`](./DESIGN.md)（三大架構決策、OT 細節、三個深入探討、handoff / fencing、已知限制）。本程式**真的多 process**：`docker compose up` 起 2 台 doc server + gateway + viewer + GC worker + etcd + Cassandra + Redpanda，可以在 demo 頁上 kill 掉文件的 owner，看文件轉到另一台、正在打的字一個都沒掉。

## 技術棧

FastAPI + **WebSocket**（uvicorn / websockets）+ **自己實作的 OT**（`app/ot.py` 與 `app/static/ot.js` 兩份，逐位元交叉驗證）+ **etcd**（httpx 打 v3 JSON API）+ **Cassandra**（operation store + metadata；dev 模式 SQLite）+ **Redpanda**（Kafka API；aiokafka）+ SSE + nginx。Python 3.11。

三大技術核心（見 DESIGN）：**OT + 每份文件一個中央序列器** · **consistent hashing ring + etcd registry + handoff** · **Cassandra op log（LWT fencing）+ snapshot / GC**。

```
                          ┌──── watch /gdocs/nodes/ ────┐
client ─WS─► nginx ─► gateway ── owner = ring(doc_id) ──► doc-1 ─┐
client ─WS─►            （代理 WS）                  └──► doc-2 ─┼─► Cassandra（ops / snapshots / docs）
                                                                └─► Redpanda ─► viewer-1 ─SSE─► 唯讀 client
                     etcd ◄── lease TTL 5s ── 每台節點            gc-worker ── 刪舊 op / 舊 snapshot
```

## 快速開始

### A. 本地部署（建議；= 正式版 code path）

```bash
cd "Google Docs"
docker compose up --build -d     # Cassandra 第一次開機約 60s；init-schema / init-topic 跑完才會起 app
open http://localhost:8050/
```

| 服務 | port |
|---|---|
| nginx（入口 + demo 頁；`/viewer/viewer-1/` → viewer） | **8050** |
| doc-1 / doc-2（`/debug/state`） | 8051 / 8052 |
| gateway | 8053 |
| viewer-1 | 8061 |
| Cassandra | 19042 |
| Redpanda（Kafka） | 19092 |
| etcd | 23791 |

```bash
docker compose stop doc-1      # graceful：revoke lease → snapshot → 4302 moved → client 重連到 doc-2
docker compose kill doc-1      # hard：lease 5s 過期後 ring 才變，新 owner 從 snapshot + ops 重建
docker compose start doc-1     # 重新加入，屬於它的文件 handoff 回來
docker compose down -v         # 全部關掉並清資料
```

### B. 單 process dev 模式（改 code 用；零外部依賴）

```bash
cd "Google Docs"
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8050 --timeout-graceful-shutdown 3
```

`ROLE=all`：gateway + doc server + viewer + GC 同一個 process、SQLite、單節點 ring、行程內 bus。

> cluster 角色（`ROLE=gateway|doc|viewer|gc`）缺 `ETCD_URL` / `CASSANDRA_HOSTS` / `KAFKA_BOOTSTRAP` 會直接啟動失敗，不會默默退回 SQLite。

## Demo 頁（`app/static/index.html`，單檔零建置）

- **兩個編輯窗 = 兩位使用者**（alice / bob，各自一條 WebSocket、一個 `OTClient`）。每個窗可以調**人工延遲**（0 / 300ms / 1.5s / 4s）或切**離線**，用來製造真正的併發。
- 每個窗顯示：client 狀態（`synced` / `awaiting-ack` / `awaiting+buffer`）、inflight 與 buffer 的 op 內容、目前 `seq`、owner、載入時的 `snapshot@S + 重放 N 個 op`、被 server transform 過幾次。
- **協作者游標**：彩色 caret + 名字（textarea 上疊一層 mirror div）。
- **Viewer Mode**：同一份文件經 Kafka → viewer → SSE 的唯讀畫面，顯示端到端延遲。
- **Doc Server Ring**：每台分到的文件比例、載入中的文件、handoff / transform 統計，**graceful / kill -9 按鈕**。
- **儲存 / Compaction**：ops 表列數、snapshot 列表、「立刻跑 GC」（dev 模式）。

> 推薦玩法：
> 1. 兩邊都設 1.5s 延遲，alice 在結尾打 `ument`、bob 在結尾打 `!`（PDF 範例）→ 一開始兩邊不一樣，1.5s 後收斂成同一份。
> 2. bob 切離線、兩邊各自打一段 → bob 恢復連線 → resume 補 op、重送自己的編輯 → 收斂。
> 3. 兩人一直打字的同時對「目前文件 owner」按 kill -9 → 約 5 秒後文件轉到另一台，字一個都不少。

## WebSocket API

連線：`ws://HOST/ws?doc_id=&user_id=&name=&client_id=` → 第一個 frame 送 `join {last_seq}` → `init` 或 `resume`。

| client → server | 回應 |
|---|---|
| `join {last_seq}` | `init {seq, text, snapshot_seq, replayed_on_load, owner, users, cursors}` / `resume {ops[]}` |
| `op {client_seq, base_seq, op}` | 作者收 `ack {client_seq, seq, transformed}`；其他人收 `op {seq, op, client_id, …}` |
| `cursor {pos, seq}` | 其他人收 `cursor {pos, seq, name, color}` |
| `ping {t}` | `pong` |

op 格式（ot.js 風格，長度以 code point 計）：正整數 = retain、字串 = insert、負整數 = delete，例如 `[13, "ument"]`、`[2, -1, 10]`。完整欄位、close code 見 DESIGN「API」。

HTTP：`POST /v1/docs`、`GET /v1/docs[/{id}[/content|/storage]]`、`GET /view/{id}/events?resume_seq=`（SSE）、`GET /api/cluster`、`POST /api/debug/kill {node_id, mode}`、`POST /api/debug/gc`。

## 與設計決策的對應

| 決策 | 實作位置 |
|------|---------|
| OT：transform / compose / apply / transformIndex / from_diff | `app/ot.py`、`app/static/ot.js` |
| client 狀態機（inflight + buffer、重連 resume、去重 ack） | `app/static/ot.js` `OTClient`、`app/static/index.html` `Pane` |
| 序列器：去重 → transform → 先持久化再 ack / 廣播 → Kafka → snapshot | `app/docserver.py` `_handle_op` |
| ownership、handoff、graceful shutdown、SeqConflict fencing | `app/docserver.py` |
| consistent hashing ring | `app/ring.py` |
| etcd lease / watch → healthy nodes | `app/registry.py` |
| gateway：算 owner、代理 WebSocket、轉發 close code | `app/gateway.py` |
| Cassandra / SQLite（LWT `IF NOT EXISTS`、snapshot、range delete） | `app/store.py`、`app/tools/ensure_schema.py` |
| Kafka / 行程內 bus | `app/bus.py` |
| viewer（跳號重載、SSE、resume_seq）、GC worker | `app/viewer.py` |
| 角色組裝（all / gateway / doc / viewer / gc） | `app/main.py` |

## 原型 vs Production（env-gated）

| 面向 | dev | 本地部署 / 正式版 | env |
|---|---|---|---|
| 角色 | `ROLE=all` | `gateway` / `doc` / `viewer` / `gc` | `ROLE` |
| Registry | 單節點 | etcd | `ETCD_URL` |
| 儲存 | SQLite | Cassandra | `CASSANDRA_HOSTS`、`CASSANDRA_RF` |
| Queue | 行程內 | Redpanda / Kafka | `KAFKA_BOOTSTRAP` |
| Auth | `?user_id` | Cognito JWT | `AUTH_ENABLED` |
| debug kill / gc | 開 | compose 開、AWS 關 | `ALLOW_DEBUG` |

其他：`SNAPSHOT_EVERY`（50）、`RETAIN_OPS`（200）、`HISTORY_KEEP`（500）、`GC_INTERVAL_S`（30）、`LEASE_TTL_S`（5）、`RING_VNODES`（100）、`MAX_EDITORS`（100）、`CURSOR_THROTTLE_MS`（100）。

## 驗證

```bash
pytest -q tests          # OT：PDF 範例、TP1 × 5000、收斂模擬 300 seed、Python ↔ JS 交叉比對（需要 node）
python scripts/smoke_ws.py http://localhost:8050                       # dev 或 compose
python scripts/smoke_ws.py http://localhost:8050 --kill-owner hard     # 隨機編輯中途 kill -9 owner（compose）
python scripts/smoke_ws.py http://localhost:8050 --kill-owner graceful
```

`smoke_ws.py` 用與瀏覽器同規則的 Python OT client：PDF 範例 → 3 人 240 個隨機併發編輯（含中文、emoji）→ 斷線期間編輯 + resume → viewer（SSE）內容比對 → snapshot / GC。

已實測（本機）：

| 情境 | 結果 |
|---|---|
| `pytest`（6 項） | 全部通過 |
| PDF 範例（dev / compose） | 三方一致 `"This is a document!"` |
| 240 個隨機併發編輯（compose） | 2.6s；3 個 client 與 owner 逐字相同 |
| 中途 **kill -9** owner | 12.0s（含 lease TTL 5s + 退避）；全部一致、文件轉到另一台 |
| 中途 **graceful** 關 owner | 2.7s（沒 kill 時 2.6s）；handoff 時寫 snapshot@95 |
| owner 重新加入 | `doc_handoff reason=ring_changed → doc-1` |
| 斷線期間的編輯 → 重連 | resume 後送出、三方一致、沒有重複套用 |
| viewer（SSE） | 內容 == 最終內容 |
| GC（dev，`RETAIN_OPS` 調成 50） | ops 254 → 54 列（GC 前 snapshots `[250, 200, 150]`，只留最新 2 份） |
| Playwright：兩人打字中按 kill -9 | 104 個字一個都沒少，新 owner doc-1，游標位置正確 |

## 壓測

`loadtest/`（k6 WebSocket，直接 import 瀏覽器那份 `ot.js`）：每個 VU 最後都等到 synced，再和 owner 的內容逐字比對。見 [`loadtest/README.md`](./loadtest/README.md)。

| 場景（本機 Docker，k6 v0.54） | 吞吐 | ack p50 / p95 / p99 | 收斂 |
|---|---|---|---|
| hot：10 人同一份文件 | 48 ops/s | 21 / 49 / 62 ms | 10/10 |
| hot：30 人同一份文件 | **89 ops/s**（單一文件上限） | 334 / 378 / 391 ms | 30/30 |
| hot：50 人同一份文件 | 79 ops/s | 627 / 692 / 718 ms | 50/50 |
| many：200 人 / 50 份文件 | 380 ops/s（doc-1 / doc-2 各 25 份、op 數各半） | 7 / 14 / 19 ms | 200/200 |
| failover hard（30 人，kill owner） | — | p95 387 ms、max 5.76s；重連 p95 5.17s（lease TTL 5s） | 30/30 |
| failover graceful（30 人，stop owner） | — | p95 394 ms；重連 p95 216 ms | 30/30 |

- 單一文件約 **80–90 ops/s** 封頂：每個 op 在 doc lock 內等一次 Cassandra LWT（p50 11.9ms），屬於排隊延遲，不是 CPU。等 ack 期間的打字會 compose 進下一個 op（50 人時打字 241 次/s、只送 79 個 op），所以使用者打字仍然順。
- 壓測抓到並已修正兩個 bug：gateway 漏關上游連線造成幽靈編輯者（最後誤擋 `TOO_MANY_EDITORS`）；graceful 關機時 uvicorn 先關 WebSocket，client 收不到 `moved`（修正後重連 p95 538 → 216 ms）。

## 簡報

```bash
pip install python-pptx && python build_ppt.py          # → GoogleDocs.pptx
FONTCONFIG_FILE=/opt/homebrew/etc/fonts/fonts.conf /Applications/LibreOffice.app/Contents/MacOS/soffice --headless --convert-to pdf GoogleDocs.pptx
```

匯入 Google Slides：先用 LibreOffice `--convert-to pptx` 轉一輪再上傳。

## AWS 部署（production）

Terraform 在 [`./infra/`](./infra/)（`ap-northeast-1`，約 $300 / 月）。

```
Client ─wss/https─► CloudFront (+WAF) ─► ALB ─┬─ /view/* ─► viewer ASG ◄── Redpanda（EC2）
                                              └─ 其餘 ───► gateway ASG ─內部WS─► doc ASG ─► Cassandra（EC2）
                                                                 └──── etcd（EC2）◄──┘
```

Cassandra / Redpanda 自架在 EC2（與 compose 同一套 code path）；託管替代方案（Keyspaces / MSK）的取捨見 DESIGN。CI/CD：`.github/workflows/deploy-gdocs.yml`（workflow_dispatch；repo variable `GDOCS_DEPLOY_ROLE_ARN`）：pytest → build → schema init → doc server 逐台 graceful 重啟 → viewer / gateway → gc。

```bash
cd infra
terraform init && terraform apply     # 會計費
terraform destroy
```
