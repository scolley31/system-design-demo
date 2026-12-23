# Agoda AI Support Agent — 設計討論文件（含選項與優劣）

## Context

依「Design Agoda AI Support Agent｜旅遊平台客服：結合 RAG 知識庫與自動化退款系統」（buildmoat Week 5：Knowledge Base QA Bot Prototype、Week 6：Deep Dive）做一個可跑的客服 agent。範圍是課程的兩件事：

- **知識庫問答（RAG）**：使用者問政策、FAQ、飯店設施，agent 從知識庫找到段落、照原文回答並附引用；找不到就說不知道、提議轉真人
- **自動化退款**：使用者要取消 / 退款，agent 查訂單、算可退金額、請使用者確認後才執行

課程點到為止的地方，這裡都做成會跑、可驗證的程式：

- Markdown KB 怎麼切段、引用 id 怎麼穩定、metadata filter 怎麼用（Week 5）
- BM25 vs vector vs hybrid 的差別，以及四種 failure mode（FM1 keyword miss、FM2 多輪指代、FM3 跨文件總覽、FM4 該拒答）怎麼一個一個修（Week 6）
- 退款為什麼不能讓 LLM 決定金額、冪等與並發怎麼做、權限從哪裡來
- 知識庫更新怎麼不中斷服務（event-driven ingestion、write-then-delete）

所有資料都是虛構的。

## 三大關鍵架構決策（決策地圖）

| # | 問題 | 決策 | 主要替代方案 |
|---|------|------|-------------|
| 1 | LLM 該做多少事？ | **LLM 只做 Generation**（把檢索到的原文寫成回答）。intent、改寫、金額、執行都由程式決定；退款金額由 **Policy Engine**（確定性規則）算，**使用者確認**後才執行 | 讓 LLM 用 tool calling 自己決定要不要退、退多少（彈性高，但 prompt injection 一句話就能改金額） |
| 2 | 怎麼找到對的段落？ | **Hybrid search**：BM25（關鍵字）+ pgvector（語意）→ **RRF** 合併；加 **metadata filter**（hotel_id）、**同義詞**、**信心門檻**；跨文件總覽題用 **LLM Wiki 概念卡**當入口 | 只用 vector（中文短查詢、專有名詞、數字常輸給 BM25）；只用 BM25（換句話說就找不到） |
| 3 | 知識庫怎麼更新？ | **事件驅動 ingestion**：S3 物件事件 → EventBridge → SQS → worker 切段、embedding、**write-then-delete**；內容沒變的段落沿用舊 embedding | 定時全量重建（簡單，但更新慢、浪費 embedding 成本、重建期間可能查到半套） |

## 需求摘要

功能性：知識庫問答（附引用）、查訂單、判斷可否取消與可退金額、申請退款、轉真人。

非功能性與對應：

| 需求 | 對應 |
|---|---|
| 回答要正確、可追溯 | 只照檢索到的原文回答；每個回答附 citation id；**grounding check**：回答裡每個數字 / 日期 / 時間都必須出現在原文，否則撤回 |
| 不知道就說不知道 | 檢索信心 < 門檻 → 拒答並提議轉真人（FM4） |
| 退款不能錯、不能重複、不能被騙 | Policy Engine 算金額、使用者確認、idempotency key、條件更新、權限來自登入 session、> 20,000 人工審核、audit log |
| 低延遲（對話感） | WebSocket 串流；檢索在記憶體（BM25）+ pgvector HNSW；mock 模式整段回答 p95 331 ms（50 個同時對話） |
| 高可用、可擴展 | Chat / Retrieval / Booking 都 stateless（session 在 Redis），ALB 後面任意加台；Redis 掛掉時降級成單機記憶體 |
| 知識庫更新不停機 | 事件驅動、write-then-delete、`kb:version` 觸發各台 retrieval 重載索引 |

## 技術選型定案

| 項目 | 定案 | 為什麼 |
|---|---|---|
| 服務切分 | **Chat Service**（含 Query Processor）、**Retrieval Service**、**Booking / Refund Service**、**Ingestion worker**；同一個 image，`ROLE` 決定角色 | 課程 HLD 的切法；檢索與退款的擴縮需求、權限邊界不同。`ROLE=all` 時全部在一個 process，方便本機開發 |
| 串流 | **WebSocket**（`/v1/chat/ws`）；另保留課程的 `POST /chat` | 雙向：同一條連線上可以中途送確認、取消；SSE 只能單向。內部服務之間用 HTTP（正式版可換 gRPC streaming） |
| 向量庫 | **Postgres + pgvector**（HNSW, cosine） | 段落數萬到百萬級都夠用；跟訂單 / 退款同一個 DB，少一套系統要維運。到千萬級再換專用向量庫 |
| 關鍵字檢索 | **BM25（記憶體）**，CJK bigram 斷詞，標題加權 ×2 | 中文沒有空格，bigram 是最便宜、不用字典的做法；段落少時記憶體最快。量大換 OpenSearch（介面不變） |
| 合併 | **RRF**（k = 60） | 兩路分數尺度不同（BM25 無上限、cosine 0–1），只用名次合併最穩，不用調權重 |
| Embedding | **bge-small-zh-v1.5**（fastembed，CPU）；離線用 **hash** | 中文、512 維、CPU 可跑；hash 讓沒有網路的環境也能跑完整 pipeline |
| LLM | **Ollama**（本機，`qwen2.5:7b`，中文好、M 系列 Mac 跑得動）；**Claude**（`claude-opus-5-5`，effort=low，串流，server-side fallback）；**mock**（抽取式） | 本地版完全離線、不花錢；客服回答短，Claude 用 low effort 延遲低；mock 讓評估確定性。LLM 失敗時自動降級成節錄原文 |
| Session 記憶 | **Redis**（30 分鐘 TTL） | 多輪改寫需要「上一句提到的飯店 / 訂單」；放 Redis 才能讓 Chat Service stateless |
| 知識庫事件 | 本地 **Redis Stream**（consumer group、未 ack 重試）；AWS **S3 → EventBridge → SQS（+ DLQ）** | 兩邊語意一樣：至少一次、失敗重試、可觀察積壓 |

## API（定案）

課程的 API：`POST /chat {session_id?, user_id, message}` → `{session_id, response, sources[]}`。實作上：

| Method | Path | 說明 |
|---|---|---|
| POST | `/v1/chat` | 同上，另外回 `refund`（提議）、`needs_confirm`、`options`（要補的資訊）、`offer_handoff`、`trace`。**`user_id` 不從 body 拿**：以登入身分（demo：`x-demo-user` header；正式：JWT）為準 |
| WS | `/v1/chat/ws` | `{message, settings?}` →（server）`session` / `stage` / `delta` / `retract` / `final` / `error` |
| POST | `/v1/refunds/{id}/confirm` | 使用者確認；**不經過 LLM**，是 UI 上的按鈕 |
| GET | `/v1/bookings` | 我的訂單 |

退款兩段式：`propose`（Agent 呼叫 Booking Service，建立 `proposed`）→ 使用者按確認 → `confirm`（`proposed → processing → done`）。LLM 的輸出裡沒有任何能觸發 confirm 的路徑。

## 資料模型

Postgres（`app/schema.sql`）：

```
kb_documents  name (PK = S3 key)            version, content_hash, sections, updated_at
kb_chunks     (id, version) PK              doc, title, path, type, hotel_id, policy_type, content,
              id = faq.md#refund-timeline   content_hash, embedding vector(512)  ← HNSW (cosine)
kb_wiki       id (PK) wiki:pets-overview    title, keywords, summary, evidence[]（原文 section id）

hotels        id                            name, city, price, free_cancel_days, late_refund_pct, aliases
bookings      id                            user_id, hotel_id, check_in, nights, total, plan, status, paid_with
refunds       id (RF001)                    booking_id, user_id, amount, pct, rule, source,
                                            idempotency_key UNIQUE (refund:<booking_id>), status
payments      idempotency_key (PK)          refund_id, amount        ← 假的 Payment Service：同一個 key 只扣一次
tickets       id (T101)                     user_id, reason, summary ← 轉真人 / 人工審核
audit_log     id                            at, user_id, event, detail
```

Redis：`sess:{session_id}`（對話狀態 JSON）、`kb:version`（知識庫版本，ingest 每次 +1）、`kb-events`（Stream）。

## 知識庫與切段（Week 5）

- 一份 Markdown = 一個 S3 object；**一個 `##` 一段**（課程的 Markdown KB 策略：客服文章本來就是一題一段）
- 引用 id = `檔名#anchor`，anchor 寫在標題上（`## 寵物 {#pets policy_type=pet}`），改標題文字不會讓引用失效
- front matter 帶 metadata（`type`、`hotel_id`），讓檢索可以先過濾再排序
- 飯店的取消規則有兩份：`hotels` 表（Policy Engine 讀的結構化欄位）與 `hotel_*.md`（給人看、給檢索的文字）。正式版應該從同一份來源產生，避免不一致（這裡是同一份虛構資料產生的）

## 檢索（Week 6）

```
query ─► 同義詞展開（FM1）─► [metadata filter] ─┬─► BM25（記憶體）──┐
                                              └─► pgvector（HNSW）─┴─► RRF ─► top-k ─► 信心 ≥ 門檻？─► 回答 / 拒答
```

- **信心**：第一名段落的 BM25 分數 ÷ 查詢詞 idf 總和。知識庫沒見過的詞（「餐廳」「高鐵」）會拉低信心 → 拒答。vector 模式改用 cosine（另一個門檻）
- **metadata filter**：問到特定飯店時，只看那間的段落 + 通用政策；同時把飯店名從查詢拿掉（不然那間的每一段都一樣符合名稱）
- **四種 failure mode 與修法**（設定面板都能關掉重現）：

| FM | 症狀 | 修法 | 位置 |
|---|---|---|---|
| FM1 keyword miss | 「錢多久會拿回來？」找不到「退款需要多久」 | 同義詞展開（alias）；vector 也能補一部分 | `app/text.py` `ALIASES` |
| FM2 多輪指代 | 「那可以帶寵物嗎？」不知道「那」是哪間 | session 記住上一個飯店 / 列表，改寫成完整問題 | `app/agent.py` `rewrite` |
| FM3 跨文件總覽 | 「哪些住宿可以帶寵物？」答案散在 4 份文件，top-3 只拿到 1 份 | **LLM Wiki 概念卡**當入口，卡片列出要引用的原文 | `kb/wiki/`、`_knowledge` |
| FM4 該拒答 | 知識庫沒有的事（天氣、餐廳）硬答 | 信心門檻 + grounding check | `retrieval.search`、`text.grounding` |

### LLM Wiki + RAG

Wiki 卡片是 LLM 離線從原文整理、人工審過的「概念頁」（這裡先寫好）：`title`、`keywords`、`summary`、`evidence`（原文段落 id）。

- 總覽題（「哪些」「各」「比較」）：用卡片回答，**引用卡片列出的每一段原文**，grounding check 對照原文
- 其他題：卡片只用來**縮小檢索範圍**（只在 evidence 裡找）；找不到再查全部
- 引用的權威永遠是原文段落，卡片只是索引。實測：總覽題證據覆蓋率 8% → 100%

## 退款安全（深入探討）

| 關卡 | 做法 | 測試 |
|---|---|---|
| 金額 | Policy Engine：`hotels.free_cancel_days / late_refund_pct` + 入住日 + 方案 → 純函式；跟對話內容無關 | 金額 = Policy Engine、注入攻擊改不了金額 |
| 確認 | `propose` 只建 `proposed`；UI 按鈕呼叫 `confirm` | 沒確認不退 |
| 冪等 | `idempotency_key = refund:<booking_id>` UNIQUE；`confirm` 用 `UPDATE … WHERE status = 'proposed'` 條件更新；Payment Service 以 key 為主鍵 | **同一個確認並發 10 次 → 只退 1 次、只扣 1 筆**；再申請一次不會建第二筆 |
| 權限 | user 來自登入 session，不來自訊息；查詢與確認都檢查 `user_id` | 別人的訂單查不到、拿到別人的 refund id 也不能確認（403） |
| 高金額 | > `REVIEW_ABOVE`（20,000）→ `needs_review` + 開案件給真人 | BK1003（25,000）轉人工 |
| 稽核 | 每一步寫 `audit_log`（proposed / rejected / confirmed / payment_requested / done / authz_denied / injection_flagged） | UI 右側即時顯示 |

## Ingestion（事件驅動）

```
PUT *.md ─► S3 / MinIO ─► 事件（EventBridge → SQS，或 Redis Stream）─► ingest worker
   ├─ 讀檔、切段、算每段 content_hash
   ├─ hash 沒變 → 沿用舊 embedding；變了 → 重算（改一段只花一段的 embedding 成本）
   ├─ 同一個 transaction：寫入 version N+1 的所有段落 → 刪掉 version ≤ N（write-then-delete，不會有空窗）
   └─ kb:version + 1 → 每台 retrieval 下一個請求發現版本變了 → 重載索引
```

失敗：Redis Stream 不 ack → 下一輪重試；SQS visibility timeout 後重試，3 次失敗進 DLQ（有警報）。

## 擴展

- Chat / Retrieval / Booking 都 stateless，ALB 後面加台即可；WebSocket 不需要 sticky（session 在 Redis）
- 檢索：段落數到百萬級 → BM25 換 OpenSearch、pgvector 改 IVF / 分割、或專用向量庫；Retrieval Service 介面不變
- LLM 是延遲與成本的大頭：prompt caching（system prompt 固定在前）、effort 調低、熱門問題的回答快取（以 kb:version 作為 cache key 的一部分）
- 退款寫入量小，瓶頸在外部 Payment Service：用 queue 非同步處理 `processing`，冪等 key 讓重試安全

## 原型 vs Production

| 項目 | 原型 | Production |
|---|---|---|
| 登入 | `x-demo-user` header（UI 下拉選單，任何人都能選） | Cognito / OIDC，ALB 驗 JWT，`user_id` 取自 claim |
| intent / 改寫 | 規則 | 輕量分類模型或 LLM（介面不變），加評估集 |
| Wiki 卡片 | 手寫 | LLM 從原文產生 + 人工審核 + 原文改動時標記過期 |
| Payment | 假的（`payments` 表） | 真的 Payment Service（同樣傳 idempotency key） |
| 評估 | 20 題自己寫的題目（偏樂觀） | 真實客服對話抽樣標註、線上回饋、拒答率與轉人工率監控 |
| 「今天」 | 固定 `DEMO_TODAY=2026-12-23`（結果可重現） | 真實日期（時區以飯店所在地為準） |
| LLM | 本機 Ollama / mock（可離線） | 託管模型（Claude）+ prompt caching + 備援模型；本機模型可留作降級路徑 |

## AWS 部署（`infra/`）

CloudFront（HTTPS / WSS）→ ALB（只收 CloudFront）→ app ASG（每台 api + retrieval + booking 容器）→ RDS PostgreSQL 16（pgvector）+ ElastiCache Redis；S3 kb bucket → EventBridge → SQS（+ DLQ）→ ingest ASG。API key 放 SSM SecureString，不進 Terraform state。架構圖見 [`ARCHITECTURE.md`](./ARCHITECTURE.md)，細節見 [`infra/README.md`](./infra/README.md)。

## 附錄

### A. 為什麼信心用 BM25、不用 RRF 分數

RRF 只看名次，第一名永遠有分數，沒辦法表達「其實都不像」。BM25 分數 ÷ 查詢詞 idf 總和代表「查詢裡有多少資訊量被第一名段落命中」，知識庫沒見過的詞會讓它下降，剛好是 FM4 要的訊號。

### B. 已知限制

- hash embedding 只是詞面相似度；vector 單獨使用時效果差（評估看得出來）。真模型（bge-small-zh）的數字沒有在這個環境跑過
- `LLM_PROVIDER=anthropic` 沒有在這個環境實際呼叫過 API；`ollama` 只對模擬 server 測過，真模型的回答品質要在 Mac 上看
- grounding check 只檢查數字（含後面的單位），不檢查文字敘述有沒有被改寫錯（例如把「不可以帶寵物」寫成「可以」）；要更嚴可以加 NLI / LLM-as-judge
- 同義詞表、停用詞是看著評估題目調的，換一批真實問題分數會下降
- 一個 session 同時開兩個分頁送訊息時，Redis 上的 session 狀態是後寫贏（沒有鎖）
- BM25 索引在每台 retrieval 的記憶體裡，知識庫很大時重載要時間（量大換 OpenSearch）
