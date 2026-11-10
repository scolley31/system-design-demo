# Load Test（k6）

對 YouTube demo 的三條路徑做壓力測試：**觀看**（PDF：每天 1 億次觀看，讀遠多於寫）、**熱門影片的觀看數**、**上傳 + 後處理**。

| 檔案 | 內容 |
|---|---|
| `watch.js` | `SCENARIO=watch`：每個 VU = 一個 HLS 播放器；`SCENARIO=hot`：狂打同一支影片的 POST /view + GET metadata |
| `upload.js` | 每個 VU 完整走一次 multipart 上傳（直傳 MinIO）→ 等 Temporal DAG 跑到 READY |
| `run.sh` | 包裝：清 CDN 快取、跑完比對 DynamoDB、背景記錄 Temporal backlog、kill worker、跑完刪掉上傳的影片 |

## 目的

| 要驗的 | 怎麼量 | threshold |
|---|---|---|
| CDN 真的擋住 origin | segment 回應的 `X-Cache-Status`（HIT / MISS）→ `cdn_hit`；HIT / MISS 分開記 `seg_ttfb_hit` / `seg_ttfb_miss`；對照組 `TARGET=origin` 直接打 MinIO | `seg_ttfb p95 < 500ms`、`errors == 0` |
| 播放順 | `seg_ttfb`（TTFB）/ `seg_ms`（整個 segment 下載完）、`startup_ms`（GET metadata → 第一個影像 + 音軌 segment 到手 ≈ 首幀）、`PACE` 模式下 `stalls`（一個 segment 下載時間 > segment 長度） | — |
| metadata cache-aside | `meta_ms`、回應的 `cache` 欄位 → `meta_cache_hit` | `meta_ms p95 < 300ms` |
| 觀看數不丟、不重複 | `hot`：k6 數成功的 POST /view；跑完等 7s（> `VIEW_FLUSH_S=5`）讀 DynamoDB Local 的 `views`，**增加量必須 == POST 成功數**；`/api/system → cache.flushes` 前後差 = DynamoDB 寫入次數 | 不一致 → `run.sh` exit 99 |
| 觀看數不倒退 | `hot`：每個 VU 記住看過的最大 `views`，GET 回來變小 → `views_regressions`、`views_drop` | —（用來抓 bug，見下方問題 1） |
| 上傳 | `create_ms` / `presign_ms` / `part_put_ms` / `report_ms` / `complete_ms`、`upload_s` / `upload_MBps`（每支影片：第一個 part 開始 → 最後一個 part 完成） | `upload_ok == 100%`、`errors == 0` |
| 後處理吞吐 | `ready_s`（complete → client 輪詢到 READY）、`processing_s`（server 記錄的 workflow 時間）、`ready_at_s` max = 整批完成時間；run.sh 每秒記 `/api/system → queue.activity.backlog` 與每台 worker 正在跑的 activity 數 | `videos_failed == 0` |

## 前置

```bash
brew install k6 jq awscli      # 本機驗證用 k6 v0.54.0；hot 場景用 aws cli 讀 DynamoDB Local
cd YouTube && docker compose up --build -d
docker pull grafana/k6:0.54.0  # IN_DOCKER=1 用
```

**`IN_DOCKER=1`（建議 watch / hot 都開）**：k6 改跑在 compose 網路裡的 `grafana/k6` 容器，直接打 `http://nginx`、`http://minio:9000`。原因：macOS 上 k6 → `localhost:8070` 要經過 Docker Desktop 的 port-forward，**p99 會出現固定 ~200ms 的尖峰**（seg_ttfb、meta_ms、view_ms 全部一樣，跟 CDN / API 無關；同參數在容器內 p99 9ms，見下表「host」那列）。upload 不能用 `IN_DOCKER`，因為 presigned URL 簽的是 `localhost:9100`（簽章含 host）。

上傳用的測試影片：`make_sample.sh` 的 testsrc2 壓縮率太好（30s 720p 只有 11MB），`run.sh` 第一次跑 upload 時會在 worker-1 裡產生 30s 720p，再用 CBR 12Mbps 重壓成 **45.6MB（6 個 8MB part）**，存到 `/tmp/tubelt/up_30_720.mp4`（`SAMPLE=` 可換）。轉碼成本跟「30s 720p」一樣，只有上傳量變大。

## 場景與參數

```bash
cd YouTube/loadtest
# --- 觀看（README 數字都用這 4 支：30s/1080p、90s/1080p ×2、30.5s/270p）
export VIDEO_IDS=v_c09fca4bbcc1,v_74a0496db8e9,v_1d6c61ae1a75,v_f490db4c81e7
IN_DOCKER=1 CACHE=cold VUS=50 DURATION=30s ./run.sh watch               # 冷 CDN（先 rm -rf 快取 + reload）
IN_DOCKER=1            VUS=50 DURATION=30s ./run.sh watch               # 熱 CDN
IN_DOCKER=1 TARGET=origin VUS=50 DURATION=30s ./run.sh watch            # 繞過 CDN，segment 直接打 MinIO
            VUS=50 DURATION=30s ./run.sh watch                          # k6 在 host（看 Docker Desktop 的 200ms 尖峰）
IN_DOCKER=1 MIXED_AE=1 CACHE=cold VUS=50 DURATION=30s ./run.sh watch    # 4 種 Accept-Encoding → Vary 快取碎片（問題 3）
IN_DOCKER=1 VUS=1000 PACE=4 DURATION=90s ./run.sh watch                 # 1000 個即時播放的觀眾
# --- 熱門影片觀看數
IN_DOCKER=1 VIDEO_ID=v_c09fca4bbcc1 VUS=100 DURATION=60s ./run.sh hot
# --- 上傳 + 後處理（跑完自動 app.tools.prune --delete-ids 刪掉這次建立的影片；KEEP=1 保留）
VUS=6 ./run.sh upload
VUS=8 KILL=worker-1 KILL_AT=15 KILL_FOR=20 ./run.sh upload              # 轉碼途中 docker compose kill worker-1，20s 後 start
SMOKE=1 ./run.sh watch                                                  # 冒煙（5 VU、15s）
```

**watch 的一次 iteration**（executor `constant-vus`）：隨機挑一支影片 → `GET /v1/videos/{id}` → `GET master.m3u8` → 依權重挑畫質（240p 5%、360p 15%、480p 25%、720p 35%、1080p 20%；只有 240p 的影片就是 240p；`RENDITION=` 可固定）→ 同時抓該畫質與 `audio/` 的 `index.m3u8` → 兩個 `init.mp4` → 依序抓每個 `seg_xxxxx.m4s`（影像 + 音軌用 `http.batch` 同時抓，像 hls.js 的 demuxed audio）→ 第一個 segment 到手後 `POST /view`。
- `PACE=0`（預設）：segment 抓完馬上抓下一個 = **壓最大吞吐**（每個 VU 是「下載最快的播放器」，不是一個真實觀眾）。
- `PACE=4`：前 `BUFFER`（3）個 segment 直接抓（起播塞 buffer），之後每 4s（= segment 長度）抓一個 = 即時播放；第一次 iteration 隨機延後 0–`JITTER`（20）s 起播，避免 1000 個 VU 同一毫秒按播放。
- 所有請求帶 `Accept-Encoding: gzip, deflate, br, zstd`（Chrome 的值）；`MIXED_AE=1` 時每個 VU 輪流用 4 種瀏覽器實際會送的值。
- segment 不保留 body（`discardResponseBodies`），bytes 用 `Content-Length` 算。

env 總表：`BASE_URL`（http://localhost:8070）、`ORIGIN_URL`（http://localhost:9100）、`SCENARIO`、`TARGET`（cdn | origin）、`VUS`、`DURATION`、`RENDITION`、`MAX_SEGS`、`PACE`、`BUFFER`、`JITTER`、`MIXED_AE`、`VIDEO_IDS`（watch）、`VIDEO_ID`（hot）、`SMOKE`、`IN_DOCKER`、`CACHE=cold`（run.sh）；upload：`SAMPLE`、`VUS`（6）、`PARALLEL`（3，同時 PUT 幾個 part）、`READY_TIMEOUT`（900s）、`STAGGER`、`KILL` / `KILL_AT` / `KILL_FOR`、`KEEP`。

## 實測結果

> **機器 caveat**：全部跑在**同一台筆電**（Apple M1 Max，10 核；Docker Desktop 分到 10 CPU / 16GB）：k6、nginx（CDN）、2 台 api、trigger、2 台 worker（ffmpeg）、MinIO、Temporal + Postgres、DynamoDB Local、Redis 全在同一台機器裡互搶 CPU；網路是 loopback / Docker bridge（RTT ≈ 0、頻寬 ≈ 記憶體頻寬）。所以「CDN vs origin」量到的是**每個 byte 由誰吐、花多少 CPU**，看不到真實 CDN 最大的好處（邊緣離使用者近、RTT 從 100ms 變 10ms）。2 台 worker 共用同一顆 CPU，加 worker 不會變快。絕對數字不代表 prod；看的是**趨勢與瓶頸在哪**。k6 v0.54.0（host 與 `grafana/k6:0.54.0`）。

### 1. watch：50 個「下載最快的播放器」（`PACE=0`，30s，4 支影片）

| 情境 | segment/s | 吞吐 | seg_ttfb p50 / p95 / p99 / max | seg_ms p95 | CDN hit | origin 請求 | meta_ms p95（Redis hit） | startup p95 | CPU（跑中 `docker stats`） |
|---|---|---|---|---|---|---|---|---|---|
| **冷 CDN**（IN_DOCKER） | 22,361 | 11.5 GB/s | 0.78 / 4.9 / 8.2 / **513** ms | 5.4ms | 99.94%（MISS 360 / 672,066） | 360 次 = 唯一物件數 | 14.9ms（99.87%） | 32ms | nginx 157%、MinIO ~0%、api 65%×2、k6 449% |
| **熱 CDN**（IN_DOCKER） | 20,440 | 10.5 GB/s | 0.95 / 5.6 / 8.9 / 55 ms | 6.1ms | **100%** | 0 | 17.4ms（99.92%） | 37ms | nginx 151%、MinIO 0%、api 66%×2、k6 463% |
| **繞過 CDN**（直打 MinIO，IN_DOCKER） | **9,531**（−53%） | 4.9 GB/s | 5.0 / **16.4** / 23.3 / 53 ms | 17.6ms | — | 287,136（全部） | 11.8ms | 60ms | **MinIO 467%**、nginx 10%、k6 170% |
| 熱 CDN，k6 在 host（經 Docker Desktop port-forward） | 8,304 | 4.3 GB/s | 1.6 / 3.6 / **202** / 2,970 ms | 12.4ms | 100% | 0 | 12.8ms，**p99 205ms** | **219ms** | nginx 114% |

全部 `errors = 0`、`http_req_failed = 0%`。

**解讀**
- **CDN 買到的是 origin 卸載**：冷 CDN 30 秒裡 MinIO 只被問了 360 次（= 4 支影片所有畫質 + 音軌的 segment / init 數，跑完 nginx 快取裡 384 個檔、257MB），其餘 671,706 次由 nginx 吐。`proxy_cache_lock on` 有效：50 個 VU 同時要同一個冷 segment，origin 只回源一次——MISS 數完全等於唯一物件數，沒有 thundering herd。
- 代價是 lock 的等待者：nginx 讓等鎖的請求每 **500ms** 輪詢一次，所以冷 CDN 的 max 是 513ms（等鎖的那些請求最後被記成 HIT）。熱 CDN max 只有 55ms。要再壓低可以調 `proxy_cache_lock_age` / `proxy_cache_lock_timeout`，或對熱門新片先 prewarm。
- **繞過 CDN**：同樣 50 個 VU，吞吐掉 53%，TTFB p95 從 5.6ms 變 16.4ms，MinIO 吃 467% CPU（CDN 模式下 nginx 吐兩倍流量只用 ~150%）。在真實環境還要加上「每個觀眾到 origin region 的 RTT」與 S3 GET 計費，差距只會更大。
- MISS 本身不慢（`seg_ttfb_miss` p95 6.7ms）：origin 跟 CDN 在同一台機器上，回源幾乎零 RTT——這是單機測試看不到 CDN 延遲優勢的原因。
- 瓶頸是 k6 本身（450% CPU、11 GB/s）：這個模式是測「CDN 吐得多快」，不是在模擬真實觀眾。
- metadata：4 支影片 × TTL 60s → Redis hit 99.9%，`meta_ms` p95 15–17ms，主要是 2 台 api（Python）各 ~65% CPU 在處理 ~1,300 req/s 的 GET metadata + POST /view。

### 2. watch：1000 個即時播放的觀眾（`PACE=4`，90s，熱 CDN）

| 指標 | 值 |
|---|---|
| 流量 | 516 segment/s、**2.05 Gbps**（~2 Mbps / 觀眾，跟加權平均畫質相符）、600 req/s |
| seg_ttfb p50 / p95 / p99 / max | **0.22 / 1.4 / 3.3 / 14.5 ms** |
| seg_ms p95 | 2.1ms（segment 長 4s → 下載時間 ≈ 0.05% 的播放時間） |
| startup_ms p50 / p95 | 4 / 8 ms |
| stalls | **0** |
| CDN hit / meta cache hit | 100% / 99.65%（7 次 miss：TTL 60s 到期後的回填） |
| meta_ms / view_ms p95 | 4.2 / 3.0 ms |
| CPU | nginx 7%、api 5–7%、MinIO 0%、k6 30% |

1000 個觀眾對這套 CDN 來說幾乎沒有負擔：真實觀眾的請求率很低（每 4s 一對 segment），成本在**頻寬**而不是請求數。PDF 的 1 億次觀看/天 ≈ 1,160 次觀看/s 起播，同時在看的人是數十萬到上百萬，每人 ~2–5 Mbps → 數 Tbps，這只有 CDN（多個 PoP）扛得住。

（結束時會有 12 筆 `request timeout`（k6 code 1050），都是在 `gracefulStop` 截止的那一刻還在飛的請求被 k6 中斷，不是 server 的錯。）

第一次跑這個情境時 **沒有** `JITTER`：1000 個 VU 在同一毫秒起播，每一輪播放結束又同步起播 → 每波 1000 個 GET metadata 同時湧進 2 台 api，`meta_ms` p95 447ms、`startup_ms` p95 831ms（segment 還是 p95 10ms）。（推估：PACE=0 時 2 台 api 各 ~65% CPU 處理 ~1,300 req/s，單一 uvicorn process 的上限約 1,000 req/s 量級，一波 1,000 個同時到就要排隊數百 ms）——**真實流量的尖峰（直播開始、推播通知）就長這樣**，要擋的話 api 要水平擴展或把 metadata 也放到 CDN（短 TTL）。

### 3. hot：100 VU 狂打同一支影片（POST /view + GET metadata，60s）

**修正問題 1、2 之後**（同參數重跑）：

| 指標 | 值 |
|---|---|
| POST /view 成功 | **116,173**（1,934/s，修正前的 3.5×） |
| DynamoDB `views` 增加 | 93,992 → 210,165 = **+116,173 ✅ 一致** |
| DynamoDB 寫入 | **+22 次 ADD 涵蓋 116,173 次觀看**（≈ 1 次寫入 / 5,300 次觀看） |
| view_ms / meta_ms p95 | 38 / 52 ms |
| **views_regressions** | **0**（修正前 24,254） |
| 失敗請求 | **0 / 232,348**（修正前 7,505 個 502） |

修正前：

| 指標 | 值 |
|---|---|
| POST /view 成功 | **33,009**（550/s） |
| DynamoDB `views` 增加 | 29,073 → 62,082 = **+33,009 ✅ 一致**（跑完等 7s 讓 flush 寫回） |
| DynamoDB 寫入（`cache.flushes` 前後差） | **+16 次 ADD 涵蓋 33,009 次觀看**（≈ 1 次寫入 / 2,000 次觀看；每 5s 一次 × 2 台 api，GETDEL 保證只有一台拿到值） |
| view_ms / meta_ms p95 | 49 / 56 ms |
| **views_regressions** | **24,254 次 GET 看到的 views 比自己上次看到的小，最多倒退 8,671** ← 問題 1 |
| 502 | **7,505 個請求 502**（`no live upstreams`）← 問題 2 |

觀看數**沒有丟、沒有重複**：即使有 7,505 個請求 502（失敗的 POST 本來就沒有 INCR），DynamoDB 增加量剛好等於 k6 收到 200 的 POST 數。寫入放大 1 : 2,000——熱門影片每秒上萬次播放也只變成每 5 秒一次 DynamoDB 寫入，這就是 Redis 計數 + 批次 flush 的目的。

第二次（25s）同樣：+31,910 = POST 成功 31,910 ✅；770 個 502；18,113 次倒退。

### 4. upload：M 支 45.6MB / 30s 720p 同時上傳 + 2 台 worker 轉碼

| M | create / presign / report / complete p95 | part PUT p50 / p95 | 每支上傳時間（6 parts，3 個並行） | complete → READY（每支） | 整批完成（第一個 create → 最後一支 READY） | activity backlog max |
|---|---|---|---|---|---|---|
| 1（參考：第一輪 6 VU 裡唯一沒被 ENOBUFS 打斷的那支） | 35 / 19 / 12 / 12 ms | — | 0.13s（343 MB/s） | **7.1s**（workflow 6.6s） | 7.3s | 26 |
| 6 | 55 / 10 / 25 / 18 ms | 74 / 287 ms | 0.17–1.1s（42–266 MB/s，p50 120） | 32.3–34.4s | **35.5s** | 162 |
| 6（第一次） | 24 / 15 / 22 / 26 ms | 62 / 157 ms | 0.14–0.30s | 37.3–38.3s | 38.6s | 195 |
| 8 | 24 / 18 / 33 / 21 ms | 91 / 283 ms | 0.15–0.40s | 47.4–50.5s | **51.0s** | 180 |
| 8 + **kill worker-1**（t+15s，20s 後 start） | 43 / 24 / 25 / 21 ms | 135 / 555 ms | 0.29–0.76s | 55.5–56.5s | **56.9s** | 264 |

全部 `upload_ok 100%`、`videos_failed 0`、`errors 0`；每支都產生 240p / 360p / 480p / 720p + 音軌、42 個 task。

**解讀**
- **API 不在上傳的資料路徑上**：45.6MB × 8 支（365MB）直接 PUT 到 MinIO，api 只處理 create / presign / report / complete 四個小請求，每個 p95 < 60ms（create 要打 S3 CreateMultipartUpload + DynamoDB，最慢；presign 是本地簽章，最快）。
- **後處理吞吐 ≈ 1 支 30s 720p / 6s**：1 支 7s、6 支 35s、8 支 51s，幾乎線性 → 瓶頸是 CPU（8 個並行 ffmpeg activity = 2 worker × `MAX_CONCURRENT_ACTIVITIES=4`，共用筆電的 10 核）。換算約 **5× 即時**（每秒處理 ~5 秒的影片）。真實環境的擴展方式是加 worker（每台自己的 CPU），backlog 就是 auto-scaling 的訊號。
- **Temporal task queue 是 FIFO、沒有 per-video 公平性**：6 支同時進來時每支的 DAG 都拆成 ~40 個 activity 排在同一個 queue，大家交錯前進、**幾乎同時完成**（6 支都在 32–34s READY，而不是 7s、14s、21s…）。等於每支影片的延遲都是「整批的延遲」，第一支上傳的人也要等 35s。要讓「先來的先好」可以按影片分 priority / 限制每個 workflow 的並行 fan-out，或用多個 task queue。
- **backlog**：burst 一進來 activity backlog 跳到 160–260，然後以 ~5–6 個/s 的速度消化（timeline 在 `$OUT/backlog.tsv`）。workflow backlog 一直是 0（workflow task 很輕）。
- **failover**：t+15s `docker compose kill worker-1`（它手上 4 個 activity 正在跑）→ 8 支照樣全部 READY、沒有一支 FAILED；4 個 transcode activity 以 attempt 2 重跑（例：`v_1f9d28beb40f` 的 `transcode:360p:0003`、`transcode:480p:0005`、`transcode:720p:0002`）。代價是整批從 51s → 57s：被殺的 activity 要等 `heartbeat_timeout`（20s）才會被判定失敗重排，那 20 秒只剩 4 個 slot 在跑。

## 發現的問題（三個都已修正並重測）

### 問題 1（bug，已修正）：熱門影片的觀看數會「倒退」——每 5 秒倒退一次，最多倒退數千

**修正**（`app/cache.py`、`app/routes.py`）：顯示用的觀看數改成獨立的 Redis 計數 `views:total:{id}`——每次觀看 INCR、flush 不碰它，所以只會往上加；第一次查詢時用 DB 值 + 待寫回量初始化（`SET NX`）。快取的 metadata 不再決定顯示的觀看數。**重測**：`views_regressions` 0。

**現象**：`hot` 60s 跑完 `views_regressions = 24,254`、`views_drop` max 8,671、p50 4,720：同一個 VU 連續 GET，`views` 一下 62,000、下一下 54,000。

**原因**（`app/routes.py` `get_video` + `app/cache.py`）：
```python
meta, how = await cache.get_meta(video_id, load)                 # Redis 快取的 metadata，views 是「填快取當下」DynamoDB 的值，TTL 60s
pend = await cache.pending_views([video_id])                    # Redis 裡還沒 flush 的 INCR
return {**meta, "views": (meta.get("views") or 0) + pend.get(video_id, 0), ...}
```
flusher 每 5s `GETDEL views:pending:{id}` → `ADD views` 進 DynamoDB，但**不更新 / 不刪 `video:{id}` 的快取**。flush 完 pending 歸零，而快取裡的 `views` 還是最多 60 秒前的舊值 → GET 回傳的數字少了剛 flush 的那一批（550 次/s × 5–15s ≈ 數千）。直到快取過期重新從 DynamoDB 讀才跳回來。另外 GETDEL 跟 DynamoDB ADD 之間也有一段那批觀看數「兩邊都沒有」的窗口。

**影響**：最終值正確（DynamoDB 一致），只是顯示的觀看數會鋸齒狀倒退，越熱門倒退越多。
**建議修法**（擇一）：flush 成功後對 `video:{id}` 做 `HINCRBY` / 改寫 views（或直接 `cache.invalidate`）；或 metadata 快取不存 views，views 另外用 `views:total:{id}`（flush 時從 DynamoDB 的 ADD 回傳值 `ReturnValues=UPDATED_NEW` 回寫）+ pending 組出來。

### 問題 2（bug，設定，已修正）：api 前面的 nginx 沒有 upstream keepalive → 每個請求一條新 TCP → 臨時 port 用完 → 502，而且 `max_fails=1` 把一次失敗放大成整個 api 層 5 秒全掛

**修正**（`nginx/nginx.conf`）：`upstream api` 與 `upstream origin` 加 `keepalive`、兩個 location 都 `proxy_set_header Connection ""`、`max_fails=5 fail_timeout=2s`。**重測**：0 / 232,348 失敗，吞吐 3.5×。

**現象**：`hot`（~1,200 req/s 打 api）跑到第 ~22 秒開始 **7,505 個 502**。nginx error log：
```
[crit] connect() to 192.168.107.12:8072 failed (99: Address not available) while connecting to upstream
[warn] upstream server temporarily disabled while connecting to upstream
[error] no live upstreams while connecting to upstream   ← 7,594 次
```
跑的同時看 nginx 容器的 `/proc/net/sockstat`：TIME_WAIT 每 4 秒 +9k～+14k → 4,887 → 19,057 → 31,552 → 40,674 → 49,453；`ip_local_port_range = 32768–60999`（每個 upstream ip:port 只有 ~28k 個 port，TIME_WAIT 要 60s 才釋放）。api 容器本身沒有任何錯誤、也沒重啟。

**原因**（`nginx/nginx.conf`）：`upstream api` 沒有 `keepalive`，`location /` 雖然設了 `proxy_http_version 1.1` 但沒有 `proxy_set_header Connection "";`，所以 nginx 對每個請求都開新連線再關掉。~1,200 req/s × 60s TIME_WAIT ≈ 72k > 2 × 28k。第一個 `EADDRNOTAVAIL` 出現後，`max_fails=1 fail_timeout=5s` 立刻把該 api 標成 down 5 秒；兩台都碰到一次 → 所有請求 `no live upstreams` 502。
**影響**：watch 場景（~1,300 req/s 到 api、只跑 30s）剛好沒碰到上限；任何持續 > ~25s、每秒上千個 API 請求的流量都會撞上。`/v/*` → MinIO（`upstream origin`）同樣沒有 keepalive（CDN 熱的時候回源很少，影響小）。
**建議修法**：
```nginx
upstream api { zone api 64k; least_conn; keepalive 64; server api-1:8071 max_fails=3 fail_timeout=5s resolve; ... }
upstream origin { zone origin 64k; keepalive 32; server minio:9000 resolve; }
location / { ...; proxy_set_header Connection ""; }
location /v/ { ...; proxy_set_header Connection ""; }
```
並把 `max_fails` 提高（或改成只在 `proxy_next_upstream` 真的是 server 掛掉時才算）。

### 問題 3（bug，設定，已修正）：MinIO 回的 `Vary: Origin, Accept-Encoding` 讓 CDN 依瀏覽器把同一個 segment 存成很多份

**修正**（`nginx/nginx.conf` 的 `/v/`）：`proxy_ignore_headers Vary` + `proxy_hide_header Vary`。**重測**（`MIXED_AE=1 CACHE=cold`，4 種 Accept-Encoding）：快取 **384 個檔案 / 257MB**（修正前 1,536 / 1.0GB）、回源 **360 次 = 每個檔案一次**（修正前 1,440）、CDN 命中 99.94%、0 錯誤。

**證據**：同一個 segment 換 `Accept-Encoding` 就 MISS（`gzip` MISS → `gzip` HIT → `br` MISS → `gzip, deflate, br, zstd` MISS → `identity` MISS → 不送 MISS），換 `Origin` 也 MISS（`Origin: http://x` MISS、`http://x` HIT、`http://z` MISS）；試完後 nginx 快取目錄裡 `480p/seg_00002` 有 **8 個檔案**。

壓測（冷 CDN、50 VU、30s，同 4 支影片）：

| | 快取檔案 / 大小 | origin MISS | CDN hit | seg_ttfb_miss max |
|---|---|---|---|---|
| 所有 VU 同一種 Accept-Encoding | 384 / 257MB | 360 | 99.94% | 10ms |
| `MIXED_AE=1`（4 種瀏覽器的 Accept-Encoding） | **1,536 / 1.0GB（4×）** | **1,440（4×）** | 99.75% | 515ms |

（中途刪掉的影片庫較大時，同一個測試把快取撐到 `max_size=2g` 上限：4,256 個檔、2.0GB，開始 LRU 淘汰，hit ratio 掉到 95.6%、origin MISS 19,489 次，是單一 Accept-Encoding 時的 14 倍。）

**原因**：nginx `proxy_cache` 會尊重 upstream 的 `Vary`，用 Vary 的 header 值當次要 key。segment / m3u8 是不壓縮的二進位，Vary 沒有意義；`Origin` 更糟——每個嵌入播放器的網站都是不同的 Origin。真實 CDN（CloudFront）預設不轉送這些 header 到 cache key，但本機的 nginx 會。
**建議修法**：`location /v/` 加 `proxy_ignore_headers Vary;`（nginx ≥ 1.7.7 支援）並 `proxy_hide_header Vary;`；或在 MinIO 的 bucket CORS 設定上避免 `Vary: Origin`。

### 其他觀察（非 bug）

- **Docker Desktop port-forward 的 200ms 尖峰**：k6 在 host 打 `localhost:8070` 時，所有請求（segment、metadata、view）p99 ≈ 202–206ms，`startup_ms` p95 219ms；同參數改在 compose 網路裡跑（`IN_DOCKER=1`）p99 降到 9–27ms、吞吐 ×2.5。這是 macOS + Docker Desktop 網路轉發的特性，不是 nginx / api 的問題；所以 README 的數字都用 `IN_DOCKER=1`（host 那列只當對照）。
- **macOS client 端 `write: no buffer space available`（ENOBUFS）**：第一次跑 upload（6 VU × 3 個並行 8MB PUT，剛好接在一個 59GB 的 watch 冒煙之後）有 11 個 PUT 在 k6 端直接失敗（status 0，請求沒送出去）。是 host 的 socket buffer 暫時耗盡，不是 MinIO 的錯；`upload.js` 現在對 status 0 / 5xx 的 part 重試 3 次（presigned URL 還有效，重送同一個 part——真的 uploader 也是這樣），之後的 4 輪上傳（6、8、8+kill、6 VU）都沒再發生（沒有任何 `Request Failed` / `part_retries`）。那 5 支卡在 UPLOADING 的影片已被 prune 掉。
- **一次沒重現的 origin 錯誤**：較早一次 `TARGET=origin`（直打 MinIO、50 VU、IN_DOCKER）有 43% 的請求失敗，之後同參數連跑 3 次都 0 錯誤，MinIO log 沒有任何紀錄，當時沒有留下錯誤內容（`watch.js` 之後才加了每個 VU 印前 3 筆錯誤的 `logErr`）。列在這裡但不當成結論。
- api 被重啟（rebuild）的那一段時間 metadata 會連續 502：`watch.js` 拿不到 metadata 時 sleep 1s 退避（不然 VU 會變成 tight loop、灌出幾十萬個錯誤）。

## 註

- 每次 `run.sh` 的 summary / backlog timeline / k6 log 都在 `/tmp/tubelt-run.XXXXXX/`（開頭會印出路徑）。
- `run.sh upload` 結束會呼叫 `docker compose exec -T api-1 python -m app.tools.prune --delete-ids <這次建立的 id>` 把影片（DynamoDB 列、S3 物件、Redis key）刪掉；nginx 快取裡的舊 segment 會留到過期。
- `run.sh hot` 開頭先等 6s 讓前一輪的 pending 都 flush 完，before 值才準；`cache.flushes` 是全系統計數（期間有別的影片被觀看也會算進去）。
