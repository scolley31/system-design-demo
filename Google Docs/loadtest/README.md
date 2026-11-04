# Load Test（k6 WebSocket）

對 Google Docs 協作編輯做 WebSocket 壓力測試：每個 VU = 一個編輯者 = 一條長連線（failover 時會重連），固定節奏打字（隨機插入 / 刪除），同時收別人的 op、用 OT 轉換後套用；停手後驗證**每個 VU 的內容 == server 內容**。

腳本 `edit_load.js`（單檔三場景），包裝 `run.sh`。

## 目的

| 要驗的 | 怎麼量 | threshold（hot / many） |
|---|---|---|
| **最終一致（收斂）** | 停手後每個 VU 等到 synced（沒有 inflight / buffer），反覆 `GET /v1/docs/{id}/content`，`server.seq == client.seq` 時比對全文 → `converged` / `diverged`；30s 內等不到 → `sync_timeout` | `converged == VUS`、`diverged == 0`、`sync_timeout == 0` |
| **定序連續** | 同一條連線上收到的 `op` / `ack`（含 `resume.ops`）的 seq 必須剛好是 `client.seq + 1` → 否則 `seq_anomalies` | `seq_anomalies == 0` |
| 送出確認快 | 第一次送出 op → 收到自己的 `ack`（owner 排隊拿 doc lock + transform + **Cassandra LWT 寫入** + 廣播）→ `ack_ms` | `ack_ms p95 < 500ms` |
| 廣播快 | 別人的 op：server 定序時間戳 `ts` → 本 VU 收到 → `remote_op_ms`（同一台機器的時鐘；Docker VM 可能偏 ±1ms，所以 min 可能是 -1ms） | — |

其他 metric：`local_edits`（打字次數）、`ops_sent`（實際送出的 op；inflight 未 ack 時後續編輯 compose 進 buffer，所以 ≤ `local_edits`）、`ops_acked`、`ops_resent`（重連後用同一個 `client_seq` 重送）、`transformed`（ack 的 `transformed > 0` 比例 = server 要對 base 之後的 op 做 transform）、`remote_ops`、`reconnect_ms`（連線被關 → 重新拿到 init / resume）、`ws_closes{reason}`、`server_errors{code}`、`resets` / `lost_local_edits`（重連拿到 `init reset` 時丟掉的「尚未 ack」本地編輯——不是已 ack 的資料遺失）、`connect_failures`。

**已 ack 的 op 有沒有在 failover 時遺失**也由收斂檢查抓：遺失的 op 在送出者（與已收到廣播的人）本地有、新 owner 沒有 → `diverged`。

## OT 實作：直接 import 瀏覽器那份 `ot.js`

```js
import { OTClient, transform, compose, apply, ... } from "../app/static/ot.js";
```
k6（goja）吃得下 ES module，所以 transform / compose 跟瀏覽器、`app/ot.py` 是同一套（一個來源）。client 狀態機用 `OTClient`（inflight 最多 1 個 + buffer compose），外面包的重連規則同 `scripts/smoke_ws.py`：
- 第一個 frame `{"type":"join","last_seq":client.seq}`（第一次 = -1 → `init`；重連 → `resume` 或 `init reset`）
- `ack.client_seq != inflightSeq` → 忽略（重送造成的 dup ack）
- `resume.ops` 裡出現自己的 op 且 `client_seq == inflightSeq` → 當成 ack（斷線前其實已定序）
- `resume` 處理完 → 用**同一個 `client_seq`** 重送 inflight（server 依 `applied[client_id]` 去重）
- 被關線（moved / owner 掛掉 / 暫無 owner / base 太舊）→ 退避重連（moved 50ms、其他 300–500ms）；斷線期間不打字（讓 `reconnect_ms` 乾淨）

**唯一的改動：`apply` 走 BMP 快速路徑。** `ot.js` 的 `apply` 每次 `Array.from(整份文件)` 再 `join`，在 goja 裡 3,000 字的文件一次 ~1.6ms；50 人同一份文件時每個 VU 每秒要套 ~80 個別人的 op × 50 VU → **k6 自己先吃滿 CPU（實測 590%）**，量到的是壓測機：`remote_op_ms` p95 被灌到 2.7s、打字率只剩設定的 28%。腳本裡 `LoadClient extends OTClient` 只覆寫 `applyLocal` / `onRemote`，文件裡沒有 surrogate pair 時直接用原生 `slice`（code point index == UTF-16 index），有就退回 `ot.js` 的 `apply`。因此隨機編輯的字元**不含 emoji**（含中文、全形逗號）；emoji / code point 長度的正確性由 `scripts/smoke_ws.py` 驗。修正後 k6 CPU 降到 ~200%、`remote_op_ms` p95 12ms。

## 前置

```bash
brew install k6        # 需要 k6 ≥ v0.43（k6/timers）；本機驗證用 v0.54.0
cd "Google Docs" && docker compose up --build -d          # nginx → http://localhost:8050（Cassandra 第一次開機約 60s）
curl -s localhost:8050/api/cluster | jq '.ring'           # doc_nodes = [doc-1, doc-2]
```
`run.sh` 需要 `jq`、`curl`；failover 場景要在 `Google Docs/` 的 compose 專案裡執行 `docker compose kill/stop/start`（腳本自己 `cd` 過去）。

**k6 版本與 WebSocket 模組**：k6 ≥ v1.0 是 `k6/websockets`，v0.x 是 `k6/experimental/websockets`（API 相同），腳本用 `require` 依序嘗試。**k6 v0.54 的 close event 不帶 close code**，所以 `ws_closes` 依「關線前最後收到的 frame」分類：`moved:<reason>`（server 送了 `moved` 再 4302）、`error:<code>`（`NOT_OWNER` 4303、`BASE_TOO_OLD` 4410、`TOO_MANY_EDITORS` 4429…）、`no_frame`（沒有任何說明就斷 = gateway 的 1012 owner 掛掉 / 1013 暫無 owner）。新版 k6 有 `e.code` 時會記成 `code:<n>`。

setup 做的事：`POST /v1/docs` 建 `DOCS` 份文件（`many`），或建 1 份（`hot`），或用 `DOC_ID` 指定的那份（`failover` 由 run.sh 先建好，才知道要 kill 哪台）。setup 印出每台 owner 分到幾份。所有 VU 在**同一個絕對時間點**（setup 結束 + 3s + `DURATION`）停手，1s 後開始收斂檢查。每次跑都是全新的文件 / user / client_id。

## 場景

| SCENARIO | 做什麼 | threshold |
|---|---|---|
| `hot` | `VUS`（30）個編輯者擠**同一份**文件、每人 `RATE`（5）次/s → 一份文件只有一個 owner，量的是 **per-doc 定序器** | 上表 |
| `many` | `VUS`（200）個編輯者分散到 `DOCS`（50）份文件（每份 4 人）、每人 2 次/s → consistent hashing 把文件攤到 doc-1 / doc-2 | 上表 |
| `failover` | 同 `hot` 的流量；run.sh 在 t+`KILL_AT`（20）s `kill`（`KILL=hard`）或 `stop`（`KILL=graceful`）這份文件的 owner，t+`RESTART_AT`（35）s `start` 回來（ring 又變 → 再 handoff 一次） | `ack_ms p95 < 3s`（hard kill 要等 lease TTL 5s，max 不看）；正確性不放寬：`converged == VUS`、`diverged == 0`、`sync_timeout == 0`、`seq_anomalies == 0` |

executor：`per-vu-iterations`、每 VU 1 次 iteration。env：`BASE_URL`（預設 `http://localhost:8050`，ws 網址自動換成 `ws://`）、`SCENARIO`（run.sh 第 1 參數）、`VUS`、`DOCS`、`RATE`、`DURATION`（60s）、`DOC_ID`、`SMOKE`（VUS 5、DOCS 2、DURATION 15s）、`KILL` / `KILL_AT` / `RESTART_AT`（只給 run.sh）。每份文件人數 > `MAX_EDITORS`（100）直接報錯。

run.sh 前後各印一次 `GET /api/cluster` 摘要：`gateway_active`（gateway 正在代理的連線數 / owner）、每台 doc server 的 `docs`（記憶體中的文件數）、`editors`、`ops`（累計）、`loads`。

## 跑法

```bash
cd "Google Docs/loadtest"
SMOKE=1 ./run.sh hot                                  # 冒煙
./run.sh hot                                          # 30 VU / 1 份 / 5 次/s / 60s
VUS=50 ./run.sh hot                                   # 50 人同一份
./run.sh many                                         # 200 VU / 50 份 / 2 次/s
KILL=hard ./run.sh failover                           # t+20s docker compose kill owner，t+35s start
KILL=graceful ./run.sh failover                       # t+20s docker compose stop owner（SIGTERM）
./run.sh hot --summary-export=hot.json                # 第 2 參數起原樣給 k6
```

## 實測結果

> **機器 caveat**：全部跑在**同一台筆電**（Apple Silicon，10 核、Docker Desktop 分到 10 CPU / 16GB）：k6、nginx、gateway、2 台 doc server、單節點 Cassandra（RF=1）、Redpanda、etcd、viewer、gc-worker 全在同一台機器的 Docker 裡互搶 CPU，網路是 loopback / Docker bridge（RTT ≈ 0）。絕對數字不代表 prod；看的是**趨勢與瓶頸在哪**。k6 v0.54.0。

### 1. hot：N 人同一份文件（每人 5 次/s）

| VUS | 期間 | 打字 local_edits/s | 送出 ops/s（= 定序吞吐） | ack_ms p50 / p95 / p99 | remote_op_ms p95 | transformed | 收斂 |
|---|---|---|---|---|---|---|---|
| 5 | 30s | 24 | 24 | 14 / 36 / 44 ms | 4 ms | 36% | 5/5 |
| 10 | 30s | 48 | 48 | 21 / 49 / 62 ms | 5 ms | 70% | 10/10 |
| 20 | 30s | 95 | **93** | 176 / 241 / 257 ms | 7 ms | 99.7% | 20/20 |
| 30 | 60s | 145 | **89** | 334 / 378 / 391 ms | 9 ms | 99.98% | 30/30 |
| 50 | 60s | 241 | **79** | 627 / 692 / 718 ms | 12 ms | 99.98% | 50/50 |

全部 `diverged = 0`、`seq_anomalies = 0`、`sync_timeout = 0`、沒有任何 server error。

**解讀：單一文件的定序吞吐上限 ≈ 80–90 ops/s，瓶頸是「持 doc lock 寫 Cassandra LWT」。**
- `_handle_op` 在 `ds.lock` 裡 `await store.append_op`（`INSERT … IF NOT EXISTS`，LWT 當 fencing）才 ack / 廣播 → 同一份文件的 op 完全序列化。直接在 doc-1 容器裡量 200 次 LWT：**p50 11.9ms、p95 16.8ms** → 1 / ~11ms ≈ 90 ops/s，跟實測天花板吻合。壓測期間 doc server CPU 只有 25–35%、Cassandra ~10%，沒有任何元件吃滿 → 是**延遲串行**，不是 CPU。
- 過了天花板（≥ 20 人）之後 `ack_ms` ≈ `VUS / 吞吐`（Little's law：每人最多 1 個 inflight，30 / 89 ≈ 337ms、50 / 79 ≈ 633ms），而且很穩（p99 ≈ p50 × 1.15）——就是排隊。
- **使用者體感沒壞**：本地編輯立即套用；ack 慢的那段時間內的打字被 compose 進 buffer，下個 op 一次帶走（50 人時每個 op 平均合併 3 次打字，送出 79/s、打字 241/s）。別人看到你的字的延遲 = ack 排隊 + `remote_op_ms`（p95 ≤ 12ms）。
- 50 人時吞吐反而從 89 掉到 79：每個 op 要廣播給 49 人（server 對每個 session 各 `json.dumps` 一次、gateway 再轉一次），~3,900 frame/s 的 fan-out 開始吃掉定序迴圈的時間。
- 要再往上：把 LWT 換成「owner 持有 lease / epoch fencing + 一般 INSERT」、或在 lock 裡做 group commit（一次 batch 寫多個 op），都能讓單一文件吞吐不被一次 Paxos round trip 綁死。PDF 的 MAX_EDITORS=100 情境下，100 人 × 正常打字（~1–2 次/s，compose 後更少）在這個天花板內。

### 2. many：200 人 / 50 份文件（每人 2 次/s）

| 指標 | 值 |
|---|---|
| setup 分配 | `owners={"doc-1":25,"doc-2":25}`（consistent hashing、100 vnodes） |
| 送出 / ack | 24,859 ops、**380 ops/s**（打字全數送出，沒有 compose——每份只有 4 人、ack 很快） |
| ack_ms p50 / p95 / p99 / max | **7 / 14 / 19 / 39 ms** |
| remote_op_ms p50 / p95 | 2 / 5 ms |
| transformed | 7.95% |
| 收斂 | **200/200**、diverged 0、seq_anomalies 0 |
| `/api/cluster` 前後 ops 差 | doc-1 +12,428、doc-2 +12,431（各一半）；跑中 `gateway.active_by_owner = {"doc-1":100,"doc-2":100}` |
| CPU（跑中 `docker stats`） | doc-1 24%、doc-2 23%、Cassandra 19%、gateway 15%、Redpanda 11%、k6 34% |

同樣 380 ops/s，攤到 50 份文件時 ack p95 只有 14ms（vs. hot 單份 89 ops/s 就排到 378ms）→ 擴展性靠「文件數」水平切，單份文件的上限由 per-doc 序列化決定。

### 3. failover：30 人同一份文件、t+20s 殺 owner、t+35s 拉回來

| 模式 | ack_ms p50 / p95 / p99 / max | reconnect_ms p50 / p95 / max | ws_closes（reason） | ops_resent | 收斂 |
|---|---|---|---|---|---|
| `KILL=hard`（`docker compose kill`） | 337 / 387 / 407 ms / **5.76s** | **2.4s / 5.17s / 5.23s** | 381：`no_frame` 351（重連時 gateway 還指向死掉的 owner → 1013，一直退避重試到 lease TTL 5s 過期）、`moved:ring_changed` 30（restart 後 handoff 回去） | 60 | **30/30** |
| `KILL=graceful`（`docker compose stop`），修正前 | 340 / 391 / 420 ms / 744ms | 237ms / 538ms / 543ms | 60：`no_frame` 30（stop）、`moved:ring_changed` 30（restart） | 51 | **30/30** |
| `KILL=graceful`，**修正問題 2 後** | 345 / 394 / 413 ms / 767ms | **123ms / 216ms / 217ms** | 60：全部 `moved:ring_changed`（stop 30 + restart 30），`no_frame` 0 | — | **30/30** |

兩種模式都 `diverged = 0`、`seq_anomalies = 0`、`sync_timeout = 0`、`resets = 0`（重連都拿到 `resume`，沒有丟本地編輯）。新 owner 從 snapshot + ops 重建（doc-2 log：`doc_load … snapshot@1810 + replay 0 ops (8ms)`）；重送的 inflight 用同一個 `client_seq`，server 去重，沒有重複套用。第一次 hard 跑的結果（同參數）：reconnect max 4.51s、ack max 5.1s、30/30 收斂。

修正前 graceful 的 stop 那一下是 `no_frame`（裸斷線），原因見下方問題 2；修正後 client 都先收到 `moved` 再被關（reason 是 `ring_changed`：revoke lease 後 ring 變動先觸發 handoff）。

## 發現的問題（兩個都已修正，附證據）

壓測時沒有改 `app/`；以下兩個問題事後已修正並重新驗證。

### 問題 1（嚴重，已修正）：gateway 漏關上游連線 → doc server 留下「幽靈 editor」、gateway 記憶體持續上漲、最後擋掉真的使用者（4429）

**修正**（`app/gateway.py` `proxy`）：`finally` 裡不管哪一邊先結束，都關掉上游與 client 兩條連線（各自 try）；doc server 的 session writer 在 session 結束 2s 後取消。**驗證**：同樣的重現腳本，循序 / 同時 / 帶編輯的關線都是 0 幽靈；同一份文件 40 輪「10 條同時連 + 關」後幽靈 0、gateway active `{}`，新使用者正常拿到 `init`。

現象：壓測結束、所有 client 都斷了之後，`/api/cluster` 的 `gateway.active_by_owner = {}`（gateway 認為沒有在代理任何連線），但 doc server 的 `editors` 不歸零：
```
50 VU hot 跑完：doc-1 那份文件 editors=28（50 人裡 28 個沒被清掉）
gateway 容器 /proc/net/tcp：ESTABLISHED 到 doc 8051/8052 的連線 = 126，而 active_by_owner = {}
doc-1 容器：:8051 上 ESTABLISHED 89 條；docker logs doc-1 統計 "connection open" 340 次、"connection closed" 251 次（差 89）
gateway 記憶體：62MiB（剛開始）→ 261MiB（壓測後閒置）
```
重現（`/tmp/gdrepro/leak*.py`，純 client，未動 server）：
| 動作（每次 10 條連線，join 後正常 close） | gateway 上游 ESTABLISHED | 幽靈 editor |
|---|---|---|
| 依序連、依序關（沒有其他流量） | +0 | 0 |
| 依序、每條先送 1 個 op | +0 | 0 |
| **10 條同時連、同時關**（只有 presence join/leave 廣播） | **+3** | **3** |
| **10 條同時連、各送 1 op、同時關** | **+8** | **8** |
| 同一份文件重複「10 條同時連 + 關」多輪 → 累積 83 個幽靈，再開 20 條真的連線 | — | **前 17 條 init、後 3 條 `{"type":"error","code":"TOO_MANY_EDITORS","max":100}`**（此時 gateway 顯示 0 個活連線） |

推測根因（`app/gateway.py` `Gateway.proxy`）：
```python
done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
...
if t2 in done:                       # owner 先關（moved / not owner / 掛掉）
    code = up.close_code or 1012
    await client_ws.close(...)       # ← 只關 client，沒有 up.close()
else:
    await up.close()
```
`t2`（u2c）結束不一定代表「上游先關」：client 關線的同時剛好有 frame 要轉給它（別人的 presence leave / op 廣播），`client_ws.send_text` 丟 `ClientDisconnected` → `t2` 先完成（或與 `t1` 同時在 `done`）→ 走 `t2 in done` 分支只關 client，**上游 `up` 永遠不關**。外層 `except Exception: pass` 吞掉 `client_ws.close()` 的錯，`finally` 照樣把 `active` 減掉，所以 gateway 統計看起來正常。上游 `websockets` 連線有 ping 保活、`max_queue=None` → 那條上游會一直收這份文件的所有廣播、堆在沒人讀的佇列（gateway 記憶體上漲）；doc server 那端的 session 永遠不會收到 disconnect → 留在 `ds.sessions`：佔 `MAX_EDITORS` 名額、每個 op 多做一次 `json.dumps` + 送出、文件永遠不 idle unload、presence 名單裡有幽靈。修法方向：不管哪個 task 先結束，`finally` 裡都 `await up.close()`（以及 `client_ws.close()`，各自 try）。

附帶小問題：doc server log 有大量 `Task was destroyed but it is pending! … Session._drain()`——session 結束時沒有 cancel `_writer` task（停在 `q.get()`），只能等 GC 收掉。

### 問題 2（中，已修正）：graceful stop 時 client 收不到 `moved`，`doc.shutdown()` 比 uvicorn 關 WebSocket 晚

**修正**（`app/main.py` `_handoff_before_uvicorn_exit`）：doc server 啟動時攔下 SIGTERM，先 `await doc.shutdown()`（revoke lease → snapshot → `moved` + 4302），再交給 uvicorn 原本的 handler；`shutdown()` 改成可重複呼叫。**驗證**：見上表「修正問題 2 後」那列，reconnect p95 538ms → 216ms，`no_frame` 30 → 0。

`docker-compose.yml` / `main.py` 的設計是「SIGTERM → revoke lease → snapshot → 送 `moved` + 4302 → client 立刻到新 owner」。實際 log（`docker compose stop doc-1`）：
```
12:46:56.388 INFO: Shutting down                   ← uvicorn 收到 SIGTERM，先把所有 WebSocket 關掉
12:46:56.389 INFO: connection closed  ×30          ← client 只收到關線、沒有 moved frame
12:46:56.403 session …/k6-fjma8y-6 ended: WebSocket is not connected. Need to call "accept" first.  ×30
12:46:56.692 INFO: Waiting for application shutdown.   ← 這時才跑 @on_event("shutdown") → doc.shutdown()
12:46:56.696 ring changed → doc nodes ['doc-2']     ← lease revoke（比關線晚 ~300ms）
12:46:56.699 doc_handoff … reason=ring_changed seq=5112 → doc-2   （snapshot 有寫，所以資料沒事）
```
影響：client 被關線後的 ~300ms 內重連，gateway 還把它導到正在關機的 doc-1 → 1013 → 再退避；k6 量到 graceful 的 reconnect p95 538ms（而不是 moved 路徑該有的 ~50ms），`ws_closes` 裡 stop 那一下全是 `no_frame` 而非 `moved:shutdown`。正確性不受影響（30/30 收斂、snapshot 有寫）。修法方向：在 uvicorn 開始關連線前就做 handoff（例如自己攔 SIGTERM 先 `await doc.shutdown()` 再交給 uvicorn，或用 lifespan + `--timeout-graceful-shutdown` 之前的 hook）。

## 觀察什麼

- **k6 summary**：`converged` / `diverged` / `sync_timeout` / `seq_anomalies`（正確性）、`ack_ms`、`remote_op_ms`、`ops_sent` vs `local_edits`（compose 比例）、`transformed`、`reconnect_ms`、`ws_closes{reason:…}`。
- **cluster**：`curl -s localhost:8050/api/cluster | jq '{gw: .gateway, docs: (.doc_states | map_values(.docs))}'`——每台 doc server 的文件、`editors`、`seq`、`snapshot_seq`，`stats.ops` / `transformed_ops` / `loads` / `snapshots` / `resumes` / `handoff_*` / `seq_conflict`。`gateway.active_by_owner` 與 `editors` 對不上 = 有幽靈 session（問題 1，已修正）。
- **單一文件**：`curl -s localhost:8050/v1/docs/<doc>/storage | jq`（ops 表列數、snapshot seq）。
- **docker stats**：hot 場景下沒有元件吃滿（瓶頸是 LWT 延遲串行）；k6 本身的 CPU 也要看（見上面 `fastApply` 的說明）。

## 善後

每次跑都會在 Cassandra 留下 `lt-*` 文件與 ops（GC worker 只刪 snapshot 之前、超過 `RETAIN_OPS` 的舊 ops）。要清空：`docker compose down -v && docker compose up -d`。若中途 Ctrl-C 了 failover，run.sh 的 trap 會 `docker compose start` 被殺的 owner；保險起見 `docker compose ps` 確認 doc-1 / doc-2 都是 healthy。
