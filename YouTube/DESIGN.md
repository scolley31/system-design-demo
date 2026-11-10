# YouTube — 設計討論文件（含選項與優劣）

## Context

依「Design YouTube」PDF 做一個可跑的影片平台原型，只做 PDF 的兩個功能：**上傳影片**、**串流觀看**（搜尋、留言、推薦不在範圍內）。

PDF 點到為止的地方，這裡都做成會跑、可驗證的程式：

- client 怎麼**直傳**物件儲存，以及 multipart upload 的 UploadId / ETag / ListParts / Complete 怎麼串成**可續傳**上傳（深入探討 2）
- 後處理 pipeline 為什麼是 **DAG**、怎麼平行，以及 worker 掛掉時誰負責重試（深入探討 1）
- 自適應位元率串流（ABR）實際長什麼樣：manifest、segment、播放器怎麼依網路切畫質（HLD 2）
- 擴展：stateless service、NoSQL、熱門影片快取、依佇列長度擴縮、CDN（深入探討 3）

## 三大關鍵架構決策（決策地圖）

| # | 問題 | 決策 | 主要替代方案 |
|---|---|---|---|
| 1 | 數十 GB 的影片怎麼上傳？ | **client 用 presigned URL 直傳物件儲存**，切成 8MB part 走 **S3 multipart**；server 只發 URL、驗 ETag、記錄每個 part 的狀態 → 斷線後從 server 記錄續傳 | 上傳到我們的 service 再轉傳 S3（PDF 明確否定：頻寬與連線都卡在 service）；tus 協定 + 自己存檔 |
| 2 | 上傳後怎麼變成可串流的格式？ | **Temporal 編排的 DAG**：probe → 每段（4s）× 每種畫質平行轉碼 → 每個畫質打包 fMP4（fan-in）→ master manifest → READY；音訊整條另外轉一次 | 單一 ffmpeg 一次輸出全部畫質（簡單但不能平行）；自己用 queue + DB 寫 DAG 排程器；託管服務（MediaConvert） |
| 3 | 怎麼在低頻寬下也低延遲地播放、並撐住 1 億次 / 日觀看？ | **HLS 自適應位元率**（多畫質 + manifest，播放器依頻寬切換）+ **CDN** 快取 segment + **Redis** 擋熱門影片的 metadata | 漸進式下載整支 mp4（不能隨網路調整畫質）；不用 CDN（離 S3 遠的人起播慢） |

## 需求摘要

功能性（PDF）：上傳影片、串流觀看。

非功能性（PDF）與對應：

| 需求 | 對應 |
|---|---|
| 高可用、可用性優先於一致性 | service 全 stateless；觀看數在 Redis 累積、幾秒後才寫回 DB；metadata 快取 60s；Redis 掛掉時降級：metadata 直接讀 DB、觀看數直接寫 DB |
| 單支影片數十 GB | multipart：part 8MB 起，超過 10,000 個 part 時自動放大（上限 50GB 可調）；直傳 S3，不經過 service |
| 低頻寬也要低延遲 | 240p～1080p 五種畫質、4s segment，播放器依量到的頻寬自動切換；CDN 就近提供 |
| ~1M 上傳 / 日、~100M 觀看 / 日 | 上傳只打 S3；處理依 Temporal backlog 擴縮 worker；觀看幾乎都在 CDN 命中，DB 只負責 metadata |

## 技術選型定案（三輪討論）

| 項目 | 定案 | 為什麼 |
|---|---|---|
| 後處理編排 | **Temporal**（Python SDK） | PDF 點名；workflow 本身 durable，worker 掛掉會自動重排；平行 fan-out / fan-in 直接用 `asyncio.gather`；UI 看得到每一步 |
| 轉碼粒度 | **每段 × 每畫質一個 activity**，音訊獨立 | PDF 的 DAG：段落之間可平行。音訊每段各自編 AAC 會在接縫產生 priming 雜音，所以整條編一次當 HLS 獨立音軌 |
| Metadata | **DynamoDB**（compose：DynamoDB Local） | PDF：~365M 列 / 年 → 可水平分割的 NoSQL，`video_id` 當 partition key；AWS 上全託管、按量計費 |
| 串流格式 | **HLS + hls.js**，H.264 + AAC，**fMP4** segment | Safari 原生、其他瀏覽器用 hls.js；fMP4 與 DASH 共用（CMAF），之後要加 DASH 只要多寫一份 manifest |
| 物件儲存 | 本地 **MinIO**（S3 API）、AWS **S3** | presign / multipart / ListParts / bucket notification 與 S3 同一套 API |
| CDN | 本地 **nginx proxy_cache**、AWS **CloudFront + OAC** | 每個 segment 回 `X-Cache-Status`，播放器統計面板看得到 HIT / MISS |
| 觸發處理 | **物件儲存事件**（MinIO webhook / S3 → EventBridge → SQS） | 上傳與處理解耦；任何方式寫進 raw bucket 的原片都會被處理；trigger 暫時掛掉時事件不會掉（MinIO queue_dir / SQS） |
| 熱門快取 | **Redis cache-aside** + 觀看數 Redis INCR、批次寫回 | PDF 深入探討 3 的 hot key：每秒上萬次播放只變成每 5 秒一次 DB 寫入 |
| AWS 轉碼算力 | **EC2 ASG**，依 Temporal backlog 擴縮（可縮到 0、可 Spot） | PDF：用 queue 中的 job 數做 auto-scaling；與本地同一套 worker |

## API（定案）

PDF 原本的 `POST /videos/upload` 在 HLD 裡改成「跟 service 要 presigned URL」；加上深入探討 2 的 multipart，實際 API 如下：

| Method | Path | 說明 |
|---|---|---|
| POST | `/v1/videos` `{title, description, filename, size, content_type}` | 建 metadata（`UPLOADING`）+ **CreateMultipartUpload**（唯一打 S3 的一步）→ `{video_id, upload_id, part_size, total_parts}` |
| POST | `/v1/videos/{id}/parts/presign` `{part_numbers}` | 每個 part 的 presigned **UploadPart** URL（server 本地計算，不打 S3；一次最多 100 個） |
| PUT | *presigned URL*（直接打 S3 / MinIO） | client 上傳 part，從回應讀 `ETag` |
| POST | `/v1/videos/{id}/parts` `{parts:[{part_number, etag, size}]}` | client 回報 → server **ListParts** 比對 ETag → 記錄 chunk 狀態（`parts` 表）；回 `verified` / `rejected` |
| GET | `/v1/videos/{id}/upload` | 續傳用：已驗證的 part 清單 |
| POST | `/v1/videos/{id}/complete` | 檢查每個 part 都有記錄、總大小相符 → **CompleteMultipartUpload**（用 server 記錄的 (partNumber, ETag)）→ `UPLOADED`。**不在這裡啟動處理** |
| POST | `/v1/videos/{id}/abort` | AbortMultipartUpload |
| GET | `/v1/videos/{id}` | PDF 的 `GET /videos/:videoId`：metadata（Redis cache-aside）+ `manifest_url`（CDN 路徑）。PDF 原文：「實務上回傳播放清單 URL，而非整支影片」 |
| GET | `/v1/videos` | 首頁：最新影片（GSI `by_created`） |
| POST | `/v1/videos/{id}/view` | 觀看數 +1（Redis） |
| GET | `/v1/videos/{id}/tasks` | DAG 每個節點的狀態 + workflow 的 `progress` query |
| GET | `/v/{id}/master.m3u8`、`/v/{id}/{rendition}/index.m3u8`、`…/init.mp4`、`…/seg_00000.m4s` | **CDN**（不經過 service） |

## 資料模型

DynamoDB（前綴 `DYNAMO_TABLE_PREFIX`）：

```
videos  video_id (PK)                    title, description, uploader, status, created_at,
                                         size, upload_id, part_size, total_parts,        ← 上傳
                                         duration, width, height, fps, has_audio,        ← probe
                                         renditions[{name,width,height,kbps,segments,bytes}], manifest, thumb,
                                         processing_ms, views, error
        GSI by_created: feed (PK，常數) + created_at (SK)   → 首頁最新影片
parts   video_id (PK) + part_number (SK) etag, size, verified_at                         ← 可續傳上傳的 chunk 狀態
tasks   video_id (PK) + task (SK)        status, worker, attempt, ms, error              ← DAG 節點（給 UI；編排狀態在 Temporal）
```

狀態：`UPLOADING → UPLOADED → QUEUED → PROCESSING → READY`（或 `FAILED`；上傳中放棄 → `ABORTED`）。轉換都用 DynamoDB 條件更新（`status IN (...)`）。

物件儲存：

```
tube-raw/raw/{video_id}/source                 原片（multipart；lifecycle：未完成的 multipart 1 天後 abort）
tube-media/v/{video_id}/master.m3u8            primary manifest（Cache-Control 60s）
tube-media/v/{video_id}/{240p…1080p}/index.m3u8 + init.mp4 + seg_00000.m4s …   （immutable，快取 1 年）
tube-media/v/{video_id}/audio/…、thumb.jpg
tube-media/work/{video_id}/…                   轉碼中間產物（finalize 時刪除；lifecycle 2 天過期）
```

- PDF 經驗法則：大於 10MB、不需要 SQL 查詢 → blob storage。影片從頭到尾都不進 DB，DB 只存 metadata 與 S3 key。
- `feed` GSI 用單一 partition：demo 夠用；正式版要分桶（`feed#0..N`）或用時間分區，避免熱 partition。

## 上傳（PDF HLD 1 + 深入探討 2）

```
client                         Video Service (api)                     S3 / MinIO
  │ POST /v1/videos ──────────► CreateMultipartUpload ───────────────► UploadId
  │ ◄──────────── video_id, upload_id, part_size, total_parts
  │ POST parts/presign ───────► 本地計算簽章（不打 S3）
  │ ◄──────────── presigned UploadPart URLs
  │ PUT part n（4 路平行，File.slice）─────────────────────────────────► 存 part，回 ETag
  │ POST parts {n, etag} ─────► ListParts → 比對 ETag → parts 表記錄
  │   …（斷線 / 重整頁面 / 換裝置）…
  │ GET upload ───────────────► parts 表 → 已完成的 part 清單 → client 跳過
  │ POST complete ────────────► CompleteMultipartUpload(server 記錄的 ETag) ► 組成最終物件
  │                                                                       └─ ObjectCreated 事件 → trigger
```

- **為什麼 server 要用 ListParts 再驗一次**：client 回報的 ETag 不可信；以 S3 的實際狀態為準，記錄進 DB 的才算數。`complete` 只用 server 記錄的 ETag，不接受 client 在 complete 時才給的清單。
- **續傳靠 server，不靠 client**：前端用檔案指紋（name + size + lastModified）在 localStorage 記住 video_id；就算頁面狀態全丟了（demo 頁的「模擬中斷」按鈕），重新選同一個檔案，從 `GET /upload` 拿到已完成的 part 就能接著傳。
- presigned URL 有效 1 小時；過期（403）時 client 會重新 presign 那個 part。
- 實測（smoke，90s 1080p，66MB，8 個 part）：先傳 4 個 →「斷線」→ server 記得 4 個（33.6MB）→ 只傳剩下 4 個 → complete。
- 本機 MinIO 不支援 lifecycle 的 `AbortIncompleteMultipartUpload`，改由它自己的 stale upload 清理（預設 24h）；AWS 上由 Terraform 設 lifecycle 規則。

## 深入探討 1：後處理 DAG（Temporal）

```
probe（ffprobe：長度 / 解析度 / 幀率 / 有無音訊）
 ├─► transcode(segment i, rendition r)  × N×R        ← fan-out（90s 片 = 23 段 × 5 畫質 = 115 個 activity）
 │     每個 rendition 的 N 段全部完成 ─► package(r)    ← fan-in：concat（stream copy）→ HLS fMP4
 ├─► audio（整條 AAC）─► package(audio)
 └─► thumbnail
package(全部) ─► master manifest（BANDWIDTH 用實際 segment 大小算）─► finalize（READY、清快取、刪中間產物）
```

### 每個節點怎麼做

| 節點 | 做法 |
|---|---|
| probe | `ffprobe` 直接讀 presigned GET URL（HTTP Range，不必先下載整支） |
| transcode | `ffmpeg -ss start -i <url> -t 4`：只讀這 4 秒；縮放到目標高度、固定幀率；**開頭強制 IDR**、GOP 2s、`sc_threshold 0`、固定 x264 參數 → 各段獨立編碼，接起來仍是連續的影片。輸出暫存在 `work/` |
| package | 把同一畫質的段落 concat（stream copy，不重新編碼）→ `ffmpeg -f hls -hls_segment_type fmp4` 切成 4s segment + `init.mp4` + `index.m3u8` → 上傳到 `v/` |
| audio | 整條編一次 AAC 128k（避免每段各自編碼的接縫雜音）→ 打包成獨立音軌 |
| manifest | 自己產生 master.m3u8：每種畫質一行 `EXT-X-STREAM-INF`（BANDWIDTH = 最大 segment 位元率 + 音訊、AVERAGE-BANDWIDTH、RESOLUTION、CODECS），音軌用 `EXT-X-MEDIA TYPE=AUDIO` |
| finalize | `READY`、寫入 renditions / 處理時間、刪 Redis 快取、刪 `work/` |

畫質梯：240p 400k / 360p 800k / 480p 1.4M / 720p 2.8M / 1080p 5M，只產生 ≤ 原片高度的。`DEBUG_OVERLAY=1` 時把畫質名稱燒進畫面，demo 時看得出 ABR 切換。

### 為什麼用 Temporal

- **durable**：workflow 的進度存在 Temporal（Postgres），api / worker 全部重開也能從中斷處繼續
- **重試與重排**：activity 有 RetryPolicy（最多 6 次、指數退避）；長時間的 ffmpeg 每 2s heartbeat，worker 被 kill → 20s heartbeat 逾時 → 重排到另一台
- **冪等的啟動**：workflow id = video_id，重複的「上傳完成」事件被 `REJECT_DUPLICATE` 擋下
- **deterministic**：所有 I/O 都在 activity；workflow 只有編排邏輯
- 錯誤分類：原片沒有視訊軌、長度未知 → `non_retryable`，直接標 `FAILED`

### 實測（本機 Docker，2 台 worker × 4 個併發 activity）

| 影片 | DAG 節點 | 從事件到 READY |
|---|---|---|
| 30s 1080p | 51 | 9.6s |
| 90s 1080p | 126 | 23.1s |
| 90s 1080p，處理中 kill worker-1（4 個 activity 跑到一半） | 126（4 個被重試） | 25.7s |

## 觸發：物件儲存事件

`CompleteMultipartUpload` 之後 api **不**直接啟動處理；由物件儲存發出 `ObjectCreated` 事件：

- compose：MinIO bucket notification → webhook `POST /internal/s3-events`（Bearer token）。設了 `queue_dir`：trigger 掛掉時事件先存在 MinIO 磁碟，回來後補送
- AWS：S3 → EventBridge → SQS → trigger 長輪詢；處理成功才刪訊息（at-least-once）

事件是 at-least-once，所以處理必須冪等：trigger 用 `workflow_id = video_id` 啟動，重複事件得到 `WorkflowAlreadyStartedError` → 記為 duplicate（smoke 驗證：重送同一個事件 → `duplicate`）。

## 觀看：自適應位元率（PDF HLD 2）

1. `GET /v1/videos/{id}` → metadata + `manifest_url`
2. 播放器（hls.js）抓 master.m3u8 → 依頻寬估計選畫質 → 抓那個畫質的 index.m3u8 → `init.mp4` → `seg_00000.m4s` …
3. 邊播邊抓，buffer 只往前抓約 12s；每抓完一段就更新頻寬估計；下載中途發現來不及會**放棄這段改抓低畫質**

demo 頁的「模擬頻寬」在**網路層**真的限速：播放器送 `X-Throttle-Bps`，nginx 用 `$limit_rate` 限制回應速度。實測：1080p 播放中改成 400 kbps → hls.js 降到 360p → 240p，buffer 保持正值、沒有卡住；解除後回到 720p。

## 深入探討 3：擴展

| 元件 | 做法 |
|---|---|
| Video Service | stateless（狀態都在 DynamoDB / S3 / Redis / Temporal），ALB / nginx 後面任意加機器；compose 是 2 台 |
| Video Metadata | DynamoDB，`video_id` partition key；熱門影片：Redis cache-aside（READY 影片 TTL 60s、處理中 3s，狀態改變時主動刪） |
| 觀看數 | Redis INCR；api 每 5s 用 `GETDEL` 原子取走累積量、一次 `ADD` 寫回 DynamoDB → 多台 api 同時 flush 也不會重複加；寫失敗就把數字還回 Redis |
| Video Processing | Temporal task queue 就是 PDF 說的「內部 queue」：吸收上傳高峰；`approximate_backlog_count` 當 auto-scaling 指標（系統頁看得到） |
| S3 / CDN | segment immutable → CDN 快取 1 年；master.m3u8 60s；`proxy_cache_lock` 讓同一個 segment 同時很多人要時只回源一次（防 thundering herd） |

本地 CDN：nginx `proxy_cache` 放在 MinIO 前面，對外的 `/v/*` 都經過它；每個回應帶 `X-Cache-Status`。smoke 驗證：同一個 segment 第一次 MISS、第二次 HIT。

### 壓測學到的三件事（k6，見 `loadtest/README.md`）

1. **CDN 的效益**：50 個全速播放器，走 CDN 22,361 segments/s、TTFB p95 4.9 ms；直打 MinIO 少 53%、TTFB p95 16.4 ms、MinIO CPU 467%。冷快取時 MinIO 只收到 360 個請求（每個檔案一次）——`proxy_cache_lock` 把同時的 miss 合併成一次回源。
2. **Vary 會打碎 CDN 快取**：origin 回 `Vary: Origin, Accept-Encoding` → 每種瀏覽器 header 各存一份（同一個 segment 8 份、回源 4×）。segment 不會因這些 header 而不同 → CDN 忽略 Vary。CloudFront 預設的 cache policy 不把這些 header 放進 cache key，同樣不會碎。
3. **觀看數的「顯示值」與「持久值」要分開**：DB 的值靠 GETDEL + ADD 批次寫回（實測 116,173 次觀看只寫 22 次、數字完全一致），但若顯示值 = 快取的 metadata.views + 待寫回量，flush 之後快取還是舊的 → 顯示倒退一整批。改成獨立的 `views:total:{id}`（只 INCR）後 0 次倒退。

## 原型 vs Production

| 面向 | compose | AWS |
|---|---|---|
| 物件儲存 | MinIO（Chainguard image，digest 固定） | S3（raw 私有；media 只允許 CloudFront OAC 讀） |
| CDN | nginx proxy_cache | CloudFront |
| 觸發 | MinIO webhook（queue_dir） | S3 → EventBridge → SQS |
| Metadata / cache | DynamoDB Local / Redis | DynamoDB on-demand / ElastiCache |
| Temporal | auto-setup + Postgres（容器） | EC2 + RDS Postgres |
| Worker | 2 個容器 | EC2 ASG（c7g.large Spot），依 backlog 擴縮（min 0 → 冷啟動約 3–4 分鐘；min 1 每月多約 $67） |
| debug（kill worker、畫質燒字） | 開 | `ALLOW_DEBUG=0`、`DEBUG_OVERLAY=0` |
| Auth | dev user | `AUTH_ENABLED` → Cognito JWT |

## AWS 部署（`infra/`）

- **入口**：CloudFront + WAF；`/v/*` → S3 media（OAC，bucket 全私有）；其餘 → ALB（只收 CloudFront prefix list + `X-Origin-Verify`）→ api ASG
- **上傳**：瀏覽器直接 PUT 到 S3 raw（presigned，virtual-hosted regional endpoint；CORS 只允許 CloudFront 網域、暴露 ETag）
- **觸發**：S3 → EventBridge → SQS（5 次失敗進 DLQ）→ 每台 api 機器上的 trigger 容器（冪等，所以多台一起收沒關係）
- **編排**：Temporal 自架在一台 EC2（UI 只聽 127.0.0.1，用 SSM port forward 看）+ RDS PostgreSQL
- **轉碼**：worker ASG，平常 0 台；metrics 容器每 30s 把 backlog 發到 CloudWatch → 有工作就開機，閒置 10 分鐘縮回
- **其他**：DynamoDB on-demand、ElastiCache Redis、S3 / DynamoDB gateway endpoint（worker 搬影片不走 NAT）
- **成本**：約 $190–200 / 月（worker 縮到 0）；影片流量另計

## 附錄

### A. 為什麼不用單一 ffmpeg 一次輸出全部畫質

單一指令最簡單，但一支 1 小時的影片就是一個跑幾十分鐘、無法分散的任務：worker 掛掉要整支重來，也無法用更多機器加速。分段之後每個任務只有幾秒的影片，失敗只重做那一段，處理時間大致隨 worker 數下降。代價是要保證每段的編碼參數、幀率一致，而且段落開頭要是 keyframe（本實作強制 IDR + 固定 GOP），音訊要另外處理。

### B. 已知限制

- 轉碼用 CPU 的 libx264 `veryfast`；正式系統會用 GPU / 硬體編碼，並對熱門影片再做一次高品質編碼（per-title encoding）
- 沒有 DRM、字幕、多音軌語言
- 首頁 feed 是單一 partition 的 GSI（見資料模型）
- Safari 走原生 HLS，統計面板與限速模擬只在 hls.js 下有效
- 本機 MinIO 只有一台、沒有 erasure coding；AWS S3 是 11 個 9 的耐久度
- 上傳沒有檢查內容是否真的是影片，直到 probe 才發現（→ `FAILED`）
- demo 前端沒有登入流程：後端支援 `AUTH_ENABLED`（Cognito JWT），但開啟後前端不帶 token → 上傳 API 會 401
- workflow 程式碼不相容的改版會讓處理中的影片重播失敗；正式改版要用 `workflow.patched()` 或 worker versioning
- 可續傳上傳只在 1 天內有效（AWS lifecycle 會 abort 未完成的 multipart）
