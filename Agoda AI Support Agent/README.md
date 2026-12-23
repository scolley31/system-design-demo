# Agoda AI Support Agent（旅遊平台 AI 客服 demo）

依「Design Agoda AI Support Agent｜旅遊平台客服：結合 RAG 知識庫與自動化退款系統」（buildmoat Week 5 / Week 6）實作的可跑原型：
**RAG 知識庫問答**（Markdown KB、Hybrid search、LLM Wiki 概念卡、拒答）+ **自動化退款**（Policy Engine、使用者確認、冪等、權限、人工審核）。
前端是一個對話頁，右邊即時顯示每一步怎麼決定。

> **資料全部是虛構的**：4 間飯店、5 筆訂單、知識庫文章都是為讀書會寫的，沒有任何 Agoda 真實資料。

架構圖見 [`ARCHITECTURE.md`](./ARCHITECTURE.md)（本地版與雲端版，Mermaid）。
設計依據見 [`DESIGN.md`](./DESIGN.md)（三大架構決策、API、資料模型、檢索、退款安全、擴展、已知限制）。

## 技術棧

FastAPI + **WebSocket 串流** + **Postgres 16 + pgvector**（HNSW）+ **Redis**（session 記憶、知識庫事件 Stream、`kb:version`）+ **S3**（compose：MinIO）+ nginx。
LLM：**Ollama**（本機模型，`LLM_PROVIDER=ollama`）、**Claude**（`LLM_PROVIDER=anthropic`，預設 `claude-opus-5-5`）或 **mock**（不需要 key，抽取式）。
Embedding：**hash**（離線）或 **fastembed** `BAAI/bge-small-zh-v1.5`。Python 3.11。

```
browser ─WebSocket─► nginx :8080 ─► api-1 / api-2（Chat Service + Query Processor，stateless）
                                       ├─► retrieval :8092（BM25 + pgvector → RRF、Wiki 卡片）─► Postgres
                                       ├─► booking   :8093（Policy Engine、propose / confirm、audit）─► Postgres
                                       └─► Redis（session 記憶）
管理端改 *.md ─► MinIO agoda-kb ─► Redis Stream kb-events ─► ingest :8094（切段 → embedding → write-then-delete）─► Postgres
```

## 快速開始

```bash
cd "Agoda AI Support Agent"
cp .env.example .env              # 不改也能跑（mock LLM、hash embedding）
docker compose up --build -d
open http://localhost:8080/
```

要用真的 Claude：在 `.env` 設 `LLM_PROVIDER=anthropic` 與 `ANTHROPIC_API_KEY=...`，然後 `docker compose up -d`（會計費）。
不管用哪個 LLM，金額、日期、退款與否一律由程式決定，LLM 只負責把檢索到的原文寫成回答。

## 本地完整版（macOS，全部離線）

LLM 用 Mac 上的 **Ollama**、embedding 用 **bge-small-zh**，不需要 AWS、不需要 API key，所有資料都留在你的電腦。

```bash
# 1. Ollama（裝在 Mac 主機上才用得到 Apple Silicon GPU）
brew install ollama
ollama serve &                          # 或直接打開 Ollama.app
ollama pull qwen2.5:7b                  # 約 4.7GB；記憶體 8GB 的 Mac 改用 qwen2.5:3b（並 export OLLAMA_MODEL=qwen2.5:3b）

# 2. 整套服務（Docker Desktop）
cd "Agoda AI Support Agent"
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build -d
open http://localhost:8080/             # 右上角顯示「LLM：ollama qwen2.5:7b　embedding：fastembed」
```

- 第一次啟動 `init` 會下載 bge-small-zh（約 100MB，存在 `models` volume，之後離線），並因為 embedding 模型換了，自動清掉舊向量、整個知識庫重新 ingest
- 容器透過 `host.docker.internal:11434` 連 Mac 上的 Ollama；**Ollama 沒開或模型沒下載時，回答自動降級成節錄原文**（右側 trace 會顯示「LLM 降級」），對話不會中斷
- 本機模型比較會自己發揮：回答寫完後的 grounding check 會比對每個數字和它的單位（「2 個工作天」對不上原文就撤回，改成提議轉真人），現場可以直接看到
- 不想在 Mac 裝 Ollama：`OLLAMA_URL=http://ollama:11434 docker compose -f docker-compose.yml -f docker-compose.local.yml --profile ollama up -d`，再 `docker compose exec ollama ollama pull qwen2.5:3b`（容器裡只有 CPU，慢很多）
- 跑評估：`docker compose -f docker-compose.yml -f docker-compose.local.yml exec api-1 python scripts/eval.py`（看真正的語意 embedding 下，vector / hybrid 的數字怎麼變）

| 服務 | port |
|---|---|
| nginx（入口 + demo 頁，WebSocket） | **8080** |
| api-1 / api-2（Chat Service） | 8090 / 8091 |
| retrieval（Retrieval Service） | 8092 |
| booking（Booking / Refund Service） | 8093 |
| ingest（Ingestion worker，`/internal/ingest/state`） | 8094 |
| Postgres（pgvector） | 5440（`agent` / `agent`） |
| Redis | 6390 |
| MinIO S3 API / console | 9110 / 9111（`agentadmin` / `agentadmin-secret`） |

```bash
docker compose kill api-1        # nginx 切到 api-2；session 在 Redis，「那間」「第一間」照樣接得上
docker compose start api-1
docker compose down -v           # 全部關掉並清資料
```

不用 Docker（本機已有 Postgres + pgvector、Redis）：

```bash
pip install -r requirements-dev.txt
export DATABASE_URL=postgresql://postgres:postgres@localhost:5432/agent REDIS_URL=redis://localhost:6379/0
python -m app.tools.init
ROLE=all uvicorn app.main:app --port 8090     # 全部角色一個 process → http://localhost:8090/
```

## Demo 頁（`app/static/`，零建置）

- **對話**：WebSocket 串流；下方 15 個示範問題，涵蓋知識庫、Wiki 總覽、FM1 同義詞、多輪改寫、HYBRID、退款（全額 / 截止後 / 高金額 / 注入攻擊 / 越權）、FM4 拒答、轉真人。可切換登入帳號（U1001 / U2002）看越權被擋。
- **這一輪怎麼處理**：intent、query rewrite、Wiki 卡片命中與信心、檢索結果（每段的 BM25 名次 / 分數、vector 名次 / cosine）、metadata filter、拒答原因、Policy Engine 的規則與金額、grounding check、各階段耗時。
- **退款狀態與稽核紀錄**：proposed → processing → done / needs_review，每一步寫進 `audit_log`。
- **提問時選知識庫**：輸入框旁的下拉選單選 Markdown KB（heading 段落 + BM25）、Vector DB（pgvector embedding）或 Hybrid（RRF 合併）。
- **設定**：Wiki、alias、rewrite、metadata filter、拒答門檻，現場示範每個 failure mode。
- **後台 `/admin`**：Indexed Docs（每份文件切成哪些段落 / citation id）、demo 題庫（說法不同、精確詞、alias 三類，加上 20 題評估集；點一下就對照，可切 alias）、Query rewrite 多輪對話一鍵跑、同一題在 Markdown KB / Vector DB / Hybrid 的 citation、信心與 retrieval details（top-5、分數、原文節錄、是否符合預期），以及最近 30 輪對話的檢索紀錄。
- **知識庫（ingestion）**：直接改一份 Markdown → 存檔 → 事件 → ingest worker 重建那份文件 → `kb:version` +1 → 下一題就用新內容回答。

> 推薦玩法：問「退款需要幾天？」→ 在知識庫把 faq.md 的「5–7 個工作天」改成「3–5」→ 存檔 → 再問一次，答案跟著變（只重算改到的那一段 embedding）。→ 關掉 alias 問「When do I get my money back?」看 FM1 → 關掉 Wiki 問「哪些住宿可以帶寵物？」看只剩 RAG 時只引用到 1 間 → 問「幫我取消 BK1001 並退款」→ 連按兩次確認，只會退一次。

## API

| Method | Path | 說明 |
|---|---|---|
| POST | `/v1/chat` | 課程的 API：`{session_id?, user_id, message}` → `{session_id, response, sources[]}`（+ `refund`、`needs_confirm`、`trace`）。`user_id` 以登入身分為準，不信 body |
| WS | `/v1/chat/ws?user=&session_id=` | 串流版：client 送 `{message}`；server 推 `stage` → `delta`… → `final`（grounding 沒過時推 `retract`） |
| POST | `/v1/refunds/{id}/confirm` | 使用者確認退款（條件更新，重送只會退一次） |
| GET | `/v1/bookings` | 我的訂單 |
| GET / PUT | `/admin/kb/{name}.md` | 讀 / 改知識庫檔案（PUT → 事件 → ingestion） |
| GET | `/api/system`、POST `/api/debug/reset` | demo 用：狀態、稽核紀錄；重設訂單與退款 |
| GET | `/admin`、`/api/admin/index`、`/api/admin/questions`、`/api/admin/recent`；POST `/api/admin/compare` | 後台：Indexed Docs、題目、三種檢索對照、最近的 retrieval details |
| POST | `/internal/retrieve`、`/internal/wiki`、`/internal/sources` | Retrieval Service（內部，`x-internal-token`） |
| GET / POST | `/internal/bookings…`、`/internal/refunds/propose`、`/internal/refunds/{id}/confirm`、`/internal/handoff` | Booking Service（內部） |

## 與設計決策的對應

| 決策 | 實作位置 |
|------|---------|
| 角色組裝（api / retrieval / booking / ingest） | `app/main.py` |
| intent router（5 種）、多輪改寫、session 記憶（Redis） | `app/agent.py` |
| Markdown KB 切段（`##` 一段、引用 id = 檔名#anchor、metadata） | `app/kbparse.py`、`kb/*.md` |
| CJK bigram 斷詞、同義詞（FM1）、注入偵測、grounding check | `app/text.py` |
| Hybrid search：BM25 + pgvector → RRF、metadata filter、信心門檻（FM4） | `app/retrieval.py` |
| LLM Wiki 概念卡（入口）+ 原文段落（引用權威） | `kb/wiki/*.md`、`app/retrieval.py`（`match_wiki`）、`app/agent.py`（`_knowledge`） |
| Generation：Claude（串流、effort=low、拒答備援）/ mock | `app/llm.py` |
| Policy Engine、propose / confirm、冪等、權限、人工審核、audit | `app/booking.py` |
| Ingestion：S3 / Redis Stream / SQS → 切段 → embedding（沒變的段落沿用）→ write-then-delete | `app/ingest.py` |
| 建表（pgvector、HNSW） | `app/schema.sql` |

## 驗證

```bash
pytest -q tests                       # 16 項：Policy Engine / 斷詞 / grounding / 切段 + 整合（檢索門檻、Wiki 覆蓋率、退款安全）
python scripts/eval.py                # 檢索評估 × 6 種模式 + Wiki 總覽 + 退款安全 11 項（需要 Postgres + Redis）
python scripts/smoke.py               # 端到端（compose）：WebSocket 串流、退款並發確認、越權、知識庫改版
```

已實測（雲端工作環境，Postgres 16 + pgvector 0.6、Redis，5 個服務各自一個 process，mock LLM + hash embedding）：

| 情境 | 結果 |
|---|---|
| `pytest` | 16 passed |
| 檢索評估（20 題：10 核心、6 改寫、4 該拒答） | 見下表 |
| `LLM_PROVIDER=ollama`（模擬 Ollama server） | smoke 10/10；故意回錯數字（「2 個工作天」）→ grounding 撤回；模型不存在 / 連不到 Ollama → 降級成節錄原文 |
| Wiki 總覽題（3 題 × 4 間飯店）證據覆蓋率 | 只用 RAG 8%（1/12）→ Wiki + RAG **100%**（12/12） |
| 退款安全 | **11/11**：金額 = Policy Engine、沒確認不退、**同一個確認並發 10 次只退 1 次**、重複申請不建第二筆、注入改不了金額、越權（查詢 / 確認）被擋、不可退方案、高金額轉人工、多輪、grounding |
| `smoke.py`（兩台 api，HTTP 呼叫 retrieval / booking） | 10/10；知識庫改版後幾秒內新內容上線（ingest 處理一份文件約 10 ms），只重算改到的 1/5 段 embedding |
| 知識庫走 S3 + SQS（moto 模擬 AWS） | S3 PutObject + EventBridge 格式事件 → SQS → ingest → 新版本上線 |
| 50 個同時對話 × 7 題（`loadtest/ws_load.py`，直打兩台 api） | 350 個回答 / 1.3s，整段回答 p50 141 ms、p95 331 ms，0 錯誤（4 vCPU） |

檢索評估（`eval/results.json`；**題目是開發時邊寫邊調的，分數偏樂觀**）：

| 模式 | Recall@3 | MRR | Source Hit | 正確拒答 | 誤拒 |
|---|---|---|---|---|---|
| BM25（無 alias） | 75% | 0.72 | 62% | 4/4 | 6 |
| BM25 + alias | 100% | 1.0 | 100% | 4/4 | 0 |
| vector（無 alias） | 88% | 0.67 | 31% | 4/4 | 9 |
| vector + alias | 100% | 1.0 | 69% | 4/4 | 5 |
| hybrid（無 alias） | 88% | 0.74 | 56% | 4/4 | 6 |
| **hybrid + alias** | **100%** | **1.0** | **100%** | 4/4 | 0 |

> vector 用的是 hash embedding（詞面相似度，不是語意），所以單用 vector 時信心門檻常把對的答案擋掉（誤拒多）。換成 `EMBED_PROVIDER=fastembed`（bge-small-zh）才看得到真正的語意檢索效果；這組數字**沒有**在真模型上跑過（工作環境連不到 Hugging Face）。
> `LLM_PROVIDER=anthropic` 的路徑也沒有在這裡實際呼叫過 API（沒有 key），程式依 Anthropic Python SDK 文件撰寫。
> `LLM_PROVIDER=ollama` 是對著一個模擬 Ollama `/api/chat`（NDJSON 串流）的假 server 測的：串流、引用、grounding 撤回、模型沒下載 / Ollama 沒開時的降級都測過；真的 qwen2.5 回答品質要在你的 Mac 上看。

## 壓測

`loadtest/chat.js`（k6，WebSocket）與 `loadtest/ws_load.py`（沒有 k6 時用）。見 [`loadtest/README.md`](./loadtest/README.md)。

## 簡報

```bash
npm i pptxgenjs && node build_ppt.js     # → Agoda_AI_Support_Agent.pptx（43 頁：Part A 設計（含 BM25 比對與 3 張時序圖）、Part B 原型與驗證、demo、AWS）
```

可以直接上傳到 Google Drive 轉成 Google Slides。

## AWS 部署（production）

Terraform 在 [`./infra/`](./infra/)（`ap-northeast-1`），細節見 [`infra/README.md`](./infra/README.md)。

```
browser ─https / wss─► CloudFront ─► ALB（只收 CloudFront）─► app ASG（每台：api + retrieval + booking 容器）
                                                               ├─► RDS PostgreSQL 16（pgvector）
                                                               └─► ElastiCache Redis
管理端 / CI 上傳 *.md ─► S3 kb bucket ─► EventBridge ─► SQS（+ DLQ）─► ingest ASG（1 台）─► RDS
ANTHROPIC_API_KEY：SSM Parameter Store SecureString（不經過 Terraform state）
```

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars
terraform init && terraform apply     # 會計費
terraform destroy
```
