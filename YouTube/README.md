# YouTube（Tube demo）

依「Design YouTube」PDF 實作的可跑原型：**上傳影片**（presigned URL 直傳、S3 multipart、斷線後續傳）→ 物件儲存事件觸發 **Temporal 後處理 DAG**（分段平行轉碼成 240p～1080p + 獨立音軌）→ **HLS 自適應位元率**播放（經 CDN 快取）。UI 參考 YouTube 的版面：首頁縮圖格、觀看頁、上傳工作室。

設計依據見 [`DESIGN.md`](./DESIGN.md)（三大架構決策、上傳流程、DAG、觸發、ABR、擴展、已知限制）。

## 技術棧

FastAPI + **Temporal**（Python SDK）+ **ffmpeg** + **DynamoDB**（compose：DynamoDB Local）+ **S3**（compose：MinIO）+ **Redis** + **hls.js** + nginx（入口 + CDN 快取）。Python 3.11。

```
browser ─► nginx :8070 ─┬─ /, /v1/*, /api/* ─► api-1 / api-2（stateless）─► DynamoDB · Redis · S3(presign / multipart)
                        └─ /v/*（CDN 快取）──► MinIO tube-media（HLS segment / manifest / 縮圖）
browser ─PUT part（presigned）─► MinIO :9100 tube-raw ─ObjectCreated 事件─► trigger ─► Temporal ─► worker-1 / worker-2（ffmpeg）
```

## 快速開始

```bash
cd YouTube
docker compose up --build -d       # 第一次會 build image（含 ffmpeg）；Temporal 起來約 20s
open http://localhost:8070/        # 「＋ 建立」→ 拖一支影片進去
```

沒有手邊的影片：

```bash
docker compose exec worker-1 sh scripts/make_sample.sh /tmp/s.mp4 90 1080   # 90 秒 1080p 測試影片（時間碼 + 嗶聲）
docker compose cp worker-1:/tmp/s.mp4 ./sample.mp4
```

| 服務 | port |
|---|---|
| nginx（入口 + demo 頁 + `/v/` CDN） | **8070** |
| api-1 / api-2 | 8071 / 8072 |
| trigger（`/debug/state`） | 8073 |
| MinIO S3 API（瀏覽器直傳）/ console | 9100 / 9101（帳密 `tubeadmin` / `tubeadmin-secret`） |
| Temporal UI | **8079** |
| Temporal gRPC | 17233 |
| DynamoDB Local | 8102 |
| Redis | 6382 |
| Postgres（Temporal） | 5435 |

```bash
docker compose kill worker-1     # 轉碼中 kill：heartbeat 逾時後 Temporal 把任務重排到 worker-2
docker compose start worker-1
docker compose down -v           # 全部關掉並清資料
```

> worker 用 CPU 跑 libx264，轉碼速度取決於 Docker 分到的 CPU 數。`MAX_CONCURRENT_ACTIVITIES`（compose 每台 4）可調。

## Demo 頁（`app/static/`，零建置）

- **上傳工作室**（`#/upload`）：拖放上傳；每個 part 一格（等待 → 上傳中（直傳 S3）→ 已上傳 → server 以 ListParts 驗過 ETag）；**暫停 / 繼續**；**💥 模擬中斷**（丟掉頁面上所有狀態，再選同一個檔案 → 從 server 記錄續傳）。上傳完自動顯示**後處理 DAG 即時進度**：每段 × 每畫質一格，顏色 = 狀態、底線 = 哪台 worker；可以直接 kill 一台忙碌的 worker，看任務被重排（格子變黃 → 重試 → 綠）。附 Temporal UI 連結。
- **首頁**（`#/`）：縮圖、長度、觀看數；處理中的影片顯示進度條。
- **觀看頁**（`#/watch/{id}`）：hls.js 播放器；**畫質**（自動 ABR / 手動）；**模擬頻寬**（不限 / 6M / 3M / 1.5M / 800k / 400k，nginx 真的限速）；**📊 統計資料**（目前畫質、下一段畫質、頻寬估計、buffer、丟幀、每個 segment 的畫質 / 大小 / 耗時 / **CDN HIT/MISS**）。畫面右上角燒了畫質名稱，切換時看得出來。下方有每種畫質的位元率、segment 數、大小，以及 metadata 是否命中 Redis。
- **系統狀態**（`#/system`）：Temporal task queue 的 backlog / pollers、每台 worker 正在跑的 activity（kill 按鈕）、Redis 命中率與觀看數 flush、trigger 收到的事件（started / duplicate）。

> 推薦玩法：上傳一支 90s 影片 → DAG 跑到一半按「kill 一台忙碌的 worker」→ 看格子變黃後由另一台補完 → 觀看 → 打開統計資料、把頻寬改成 400 kbps → 畫質從 1080p 一路降到 240p、播放不中斷 → 改回不限 → 回到高畫質。

## API

| Method | Path | 說明 |
|---|---|---|
| POST | `/v1/videos` | 建立 + CreateMultipartUpload → `{video_id, upload_id, part_size, total_parts}` |
| POST | `/v1/videos/{id}/parts/presign` | `{part_numbers}` → presigned UploadPart URL |
| PUT | *presigned URL* | 直傳 part 到 S3 / MinIO，讀回 `ETag` |
| POST | `/v1/videos/{id}/parts` | `{parts:[{part_number, etag, size}]}` → ListParts 比對後記錄 |
| GET | `/v1/videos/{id}/upload` | 已完成的 part（續傳） |
| POST | `/v1/videos/{id}/complete` | CompleteMultipartUpload |
| GET | `/v1/videos/{id}` | metadata（Redis cache-aside）+ `manifest_url` |
| GET | `/v1/videos` | 最新影片 |
| POST | `/v1/videos/{id}/view` | 觀看數 +1 |
| GET | `/v1/videos/{id}/tasks` | DAG 節點狀態 |
| GET | `/v/{id}/master.m3u8` … | HLS（CDN） |
| GET | `/api/system`、POST `/api/debug/kill-worker?node=` | demo 用 |

## 與設計決策的對應

| 決策 | 實作位置 |
|------|---------|
| 角色組裝（api / trigger / worker） | `app/main.py` |
| 上傳 API：multipart、presign、ListParts 驗 ETag、complete | `app/routes.py`、`app/blob.py` |
| 瀏覽器端分段上傳、續傳、暫停 / 模擬中斷 | `app/static/app.js`（`Uploader`） |
| 物件儲存事件 → workflow（webhook / SQS、冪等） | `app/trigger.py` |
| DAG 編排（fan-out / fan-in、重試、FAILED） | `app/workflow.py` |
| DAG 節點：ffprobe、分段轉碼、音訊、打包、縮圖、manifest | `app/activities.py` |
| 畫質梯、分段、master manifest、BANDWIDTH 計算 | `app/hls.py` |
| metadata cache-aside、觀看數 INCR + GETDEL 批次寫回 | `app/cache.py` |
| DynamoDB（videos / parts / tasks、狀態機條件更新） | `app/store.py` |
| CDN 快取、`X-Cache-Status`、限速模擬 | `nginx/nginx.conf` |
| 建表、bucket、lifecycle、bucket policy、事件通知 | `app/tools/ensure_infra.py` |
| ABR 播放器、統計資料面板 | `app/static/app.js`（`watch`） |

## 驗證

```bash
pytest -q tests                                     # 11 項：畫質梯 / 分段 / manifest / part 規劃 / 事件解析 + Temporal workflow（time-skipping）
python scripts/smoke.py                             # 端到端（compose）：自動產生 30s 1080p 測試影片
python scripts/smoke.py --sample /tmp/s90.mp4 --kill-worker   # 處理中 kill 一台 worker
```

`tests/test_workflow.py` 用 Temporal 的 time-skipping 測試環境 + 假的 activity：每種畫質的 package 一定在它全部 segment 之後、manifest 在所有 package 之後、finalize 最後；同時最多有 ≥ 8 個 activity 在跑（fan-out）；暫時失敗會被重試；`non_retryable` → `FAILED`；沒有音軌的影片不走音訊分支。

已實測（本機 Docker）：

| 情境 | 結果 |
|---|---|
| `pytest` | 11 passed |
| 上傳 4 個 part →「斷線」→ 續傳 | server 記得 4 個（33.6MB），只傳剩下 4 個；錯的 ETag 被拒、part 沒傳完 complete → 409 |
| 30s 1080p：事件 → READY | 9.6s；51 個節點；5 種畫質 + 音軌，每種 8 個 segment、共 30.00s |
| 90s 1080p：事件 → READY | 23.1s；126 個節點 |
| 處理中 kill worker-1（4 個 activity 跑到一半） | 25.7s 照樣 READY；4 個 activity 由 worker-2 重試完成 |
| 重送同一個「上傳完成」事件 | `duplicate`（workflow id = video_id），不會處理兩次 |
| CDN | 同一個 segment：MISS → HIT |
| metadata | 第二次 GET 命中 Redis |
| 觀看數 | Redis INCR ×7 → 5s 後批次寫回 → DynamoDB `views = 7` |
| Playwright（Chrome）：上傳 → 模擬中斷 → 重選檔案續傳 | 從 4/8 個 part 接著傳完，DAG 即時顯示 |
| Playwright：播放中限速 400 kbps | 1080p → 360p → 240p，buffer 保持正值；解除後 → 720p；手動選 240p 生效 |

> Playwright 內建的 Chromium 沒有 H.264 解碼器（開源版不含專利 codec），播放測試要用 `channel="chrome"`。

## 壓測

`loadtest/`（k6）：`watch`（HLS 播放器）、`hot`（熱門影片觀看數）、`upload`（multipart 上傳 + 後處理吞吐）。見 [`loadtest/README.md`](./loadtest/README.md)。本機 M1 Max、Docker Desktop 10 CPU / 16GB，k6 跑在 compose 網路裡（`IN_DOCKER=1`）。

| 場景 | 結果 |
|---|---|
| watch：50 VU 全速下載，冷 CDN | 22,361 segments/s（11.5 GB/s），TTFB p95 4.9 ms，CDN 命中 99.94%；MinIO 只收到 360 個請求（每個檔案一次，`proxy_cache_lock`） |
| watch：同上但繞過 CDN 直打 MinIO | 9,531 segments/s（−53%），TTFB p95 16.4 ms，MinIO CPU 467% |
| watch：1000 個即時觀眾（每 4s 一段） | 2.05 Gbps，TTFB p95 1.4 ms，起播 p95 8 ms，0 卡頓，所有元件 CPU < 8% |
| hot：100 VU 打同一支影片 60s | 116,173 次觀看 → DynamoDB +116,173（一致），只寫了 22 次；顯示的觀看數 0 次倒退；0 / 232,348 失敗 |
| upload：8 支 45.6MB 同時上傳 | API p95 < 35 ms；上傳 0.15–0.4s / 支；全部 READY 51s（≈ 每 6s 處理完一支 30s 影片），backlog 最高 180 |
| upload：同上，t+15s kill worker-1 | 8 支全部 READY（56.9s），4 個 activity 被重試 |

壓測抓到並已修正 3 個 bug：
- **觀看數會倒退**：快取的 metadata 帶著 views，flush 後顯示少一批 → 改成獨立的累計計數
- **持續負載下 api 502**：nginx 到 api 沒有 keepalive，臨時 port 用完；`max_fails=1` 把一次失敗放大成整層停擺 → keepalive + 放寬 max_fails（吞吐 3.5×）
- **CDN 快取碎片**：MinIO 回 `Vary: Origin, Accept-Encoding` → 同一個 segment 存成多份、回源 4× → 忽略 Vary

## 簡報

```bash
pip install python-pptx && python build_ppt.py          # → YouTube.pptx
FONTCONFIG_FILE=/opt/homebrew/etc/fonts/fonts.conf /Applications/LibreOffice.app/Contents/MacOS/soffice --headless --convert-to pdf YouTube.pptx
```

匯入 Google Slides：先用 LibreOffice `--convert-to pptx` 轉一輪再上傳。

## AWS 部署（production）

Terraform 在 [`./infra/`](./infra/)（`ap-northeast-1`），細節見 [`infra/README.md`](./infra/README.md)。

```
browser ─https─► CloudFront（+WAF）─┬─ /v/* ──OAC──► S3 media（HLS / 縮圖，immutable 長快取）
                                   └─ 其餘 ─► ALB ─► api ASG（api + trigger + metrics 三個容器）
browser ─PUT part（presigned）─► S3 raw ─► EventBridge ─► SQS ─► trigger ─► Temporal（EC2 + RDS Postgres）
                                                                            └─► worker ASG（Spot，min 0；依 backlog 擴縮）
DynamoDB（on-demand）· ElastiCache Redis · S3 / DynamoDB gateway endpoint（worker 搬影片不走 NAT）
```

- worker ASG 平常 0 台：metrics 容器每 30s 把 Temporal backlog 發到 CloudWatch → backlog > 0 就開機（+1 / +2 / +4 依 backlog）；`RunningWorkflows + backlog` 連續 10 分鐘為 0 才縮回去，不會殺掉跑到一半的 DAG
- 成本約 **$190–200 / 月**（worker 縮到 0）；4 台 worker 常駐約 $480（on-demand）/ $300（Spot）；影片流量另計
- CI/CD：`.github/workflows/deploy-youtube.yml`（workflow_dispatch；repo variable `YOUTUBE_DEPLOY_ROLE_ARN`）：pytest → build arm64 → SSM 寫 image URI → worker / api 各 50% 滾動

```bash
cd infra
terraform init && terraform apply     # 會計費
terraform destroy
```
