# Google Docs — 設計討論文件（含選項與優劣）

## Context

依「Design Google Docs」PDF 做一個**真的能多人同時編輯**的原型：建立文件 → 多人透過 WebSocket 同時打字 → 所有人最終看到同一份內容（eventual consistency）→ 看得到彼此的游標；另外支援唯讀的 viewer mode，並控制 operation log 的儲存成本。

重點不是畫架構圖，而是把 PDF 點到為止的幾件事做成會跑、可驗證的程式：

- OT 的 `transform` 到底怎麼寫、client 端為什麼也要做 OT（PDF HLD 3 情境二）
- 「同一份文件的 edit 都到同一台 server」在多台機器 + 機器上下線時怎麼成立（PDF 深入探討 1）
- snapshot / compaction / GC 實際怎麼切（PDF 深入探討 2）
- viewer cluster 如何靠 Kafka 拿到與 edit owner 完全一致的順序（PDF 深入探討 3）

## 三大關鍵架構決策（決策地圖）

| # | 問題 | 決策 | 主要替代方案 |
|---|---|---|---|
| 1 | 併發編輯如何收斂？ | **OT（自己實作）+ 中央序列器**：每份文件一個 owner 指派 `server_seq`，對 base 之後的 op 做 transform；client 也跑 OT 狀態機 | CRDT（Yjs / Automerge）：可離線多主，但 metadata / tombstone 較多、GC 要等所有 replica |
| 2 | 數百萬連線，怎麼保證同一份文件到同一台？ | **consistent hashing ring `owner = ring(doc_id, healthy_nodes)` + etcd registry（lease + watch）**；gateway 與 doc server 各自在本地算；ring 變動時 **handoff** | 固定 shard 表 + 協調者指派（Messenger demo 用的做法）；sticky LB（無法保證全部到同一台） |
| 3 | 儲存成本與載入速度？ | **Cassandra operation store**（`(doc_id) / seq`）+ owner **每 N 個 op 與 handoff 時寫 snapshot** + **離線 GC worker** 刪舊 op；新 client 只拿 `snapshot@S + ops(S+1…head)` | 每次都存整份快照（PDF Option 1，不可行）；永遠重播全部 op |

另外兩個配套決策：**Cassandra LWT `IF NOT EXISTS` 當 fencing**（兩台短暫都以為自己是 owner 也不會分岔），以及 **viewer mode 走 Kafka（Redpanda）→ viewer cluster → SSE**。

## 需求摘要

功能性（PDF）：
1. 建立文件
2. 多人同時編輯同一份文件
3. 修改即時同步給其他編輯者
4. 即時看到協作者游標

非功能性（PDF）：
1. eventual consistency：所有人最終內容一致 ← **smoke / k6 / Playwright 都以「最終逐字相同」為驗收條件**
2. 單一文件 ≤ 100 位同時編輯者 ← `MAX_EDITORS=100`，超過回 close 4429
3. 低延遲 ← 本地 echo（打字不等 server），op 只是一個 inflight 的 RTT
4. 數十億份文件、數百萬同時在線 ← doc server 水平擴展（ring），文件不在記憶體時只占儲存

## 技術選型定案（與討論結論）

| 項目 | 定案 | 為什麼 |
|---|---|---|
| 協作演算法 | 自己實作 OT（ot.js 風格 retain / insert / delete） | PDF 選 OT；自己寫才看得到 transform / compose / client 狀態機；Python 與 JS 兩份實作逐位元交叉驗證 |
| 多 process | 真的 2 台 doc server + gateway + viewer + gc worker | 「同一份文件到同一台」、handoff、fencing 只有多 process 才看得到 |
| Registry | etcd（lease TTL 5s + watch；httpx 打 v3 JSON gateway，不裝 grpcio） | PDF 提 Zookeeper / Consul；etcd 與 Messenger demo 共用 client 程式碼 |
| 分配 | consistent hashing（md5，每台 100 個虛擬節點） | PDF 深入探討 1 原文；量測：2 台約 50/50、加一台只搬約 1/3 文件、拿掉一台只搬它自己的 |
| Operation store + metadata | Cassandra（compose：`cassandra:4.1`） | PDF 指定（高寫入吞吐、`doc_id` partition + 排序鍵）；LWT 正好當 fencing；metadata 放同一個 cluster 不同 table |
| Viewer 推送 | Redpanda（Kafka API）→ viewer service → SSE | PDF 深入探討 3 原文；Redpanda 單一 binary、compose 起得快，API 與 MSK 相同 |
| Compaction | owner 線上 snapshot（每 `SNAPSHOT_EVERY=50` 個 op + handoff 時）＋ 離線 GC worker | PDF 的 hybrid 模式；client 端 buffer compose 等於 PDF 說的「小批次輕量 compaction」 |
| 編輯器 | 純 `<textarea>` + 自己畫的游標 overlay（mirror div） | 不引入 ProseMirror / CodeMirror，讓 OT 的每一步都在 demo 頁上看得到 |
| AWS 上的 Cassandra / Kafka | 自架在 EC2（與 compose 同一套 code path） | Keyspaces 需 TLS 9142 + SigV4，且 COUNT/MIN/MAX 等聚合、LWT 行為有差異；MSK Serverless 只支援 IAM SASL。託管替代：Keyspaces / provisioned MSK |

## API（定案）

### HTTP（gateway；PDF「建立文件」是簡單 CRUD）

| Method | Path | 說明 |
|---|---|---|
| POST | `/v1/docs` `{title, user_id}` | 建立文件 → `{doc_id, owner, doc_nodes}`（寫 `docs` + `docs_by_user`） |
| GET | `/v1/docs?user_id=` / `?recent=1` | 某人建立的文件 / 最近的文件 |
| GET | `/v1/docs/{id}` | metadata + 目前 owner + `viewer_url` |
| GET | `/v1/docs/{id}/content` | owner 記憶體中的最新 `{seq, text}`（驗最終一致用） |
| GET | `/v1/docs/{id}/storage` | ops 表列數、snapshot 列表（看 compaction / GC 效果） |
| GET | `/view/{id}/events?resume_seq=` | viewer mode SSE（viewer node；compose 經 nginx 前綴 `/viewer/viewer-1`） |
| GET | `/api/cluster`、POST `/api/debug/kill`、`/api/debug/gc` | demo 用：ring、各節點狀態、kill 節點、立刻跑 GC |

### WebSocket `/ws?doc_id=&user_id=&name=&client_id=`（PDF 的 insert / delete / updateCursor）

PDF 的 `insert` / `delete` 合併成一個 **op**：從頭到尾描述整份文件的變化（正整數 = retain、字串 = insert、負整數 = delete，長度以 Unicode code point 計）。例如 `"This is a doc"` 結尾插入 `ument` = `[13, "ument"]`；刪掉第 3 個字 = `[2, -1, 10]`。一個 op 可以同時含多段插入與刪除（client 的 buffer 會把連續按鍵 compose 成一個）。

Client → server：

| type | 欄位 | 說明 |
|---|---|---|
| `join` | `last_seq` | 第一個 frame；`-1` = 新連線，否則是重連 |
| `op` | `client_seq, base_seq, op` | `base_seq` = 這個 op 是基於哪個版本寫的；同一個 client 同時只有一個 op 在途 |
| `cursor` | `pos, seq` | 游標（code point，`seq` 版本的座標）；client 每 100ms 最多一次（PDF） |
| `ping` | `t` | 量 RTT |

Server → client：

| type | 說明 |
|---|---|
| `init` | `{seq, text, snapshot_seq, replayed_on_load, owner, users, cursors, you, reset}` |
| `resume` | 重連且 `last_seq` 還在 owner 記憶體歷史內 → 只補 `ops`（可能含自己的 op，client 當成 ack） |
| `ack` | `{client_seq, seq, transformed}`：已定序、**已持久化**；`transformed` = server 對幾個併發 op 做了 transform |
| `op` | 別人的 op：`{seq, op, client_id, client_seq, user_id, ts}` |
| `cursor` / `presence` | 協作者游標（已換算到 head 座標）、上線 / 離線 |
| `moved` | 文件換 owner（handoff / fencing），隨後關閉 4302 |
| `error` | `BASE_TOO_OLD`（4410）、`BAD_OP`、`DOC_TOO_LARGE`、`READ_ONLY`、`TOO_MANY_EDITORS`（4429）… |

Close code：`4302` moved（立刻重連）、`1013` 暫時沒有 doc server（退避重連）、`4410` base 太舊（重 join 拿 init）、`4409` 同 client_id 在別處連線、`4404` 文件不存在。

## 資料模型（Cassandra keyspace `gdocs`）

```sql
docs         (doc_id text PRIMARY KEY, title, created_by, created_at)
docs_by_user ((user_id), created_at DESC, doc_id) -- 「我的文件」：以使用者為 partition 的反正規化
ops          ((doc_id), seq bigint, client_id, client_seq, user_id, op text, ts)
snapshots    ((doc_id), seq bigint DESC, text, client_seqs text, created_at)
```

- `ops` 以 `doc_id` 為 partition、`seq` 為 clustering key：PDF 寫的是 `ts` 當排序鍵，這裡改用 **server 指派的連續 `seq`**，因為 (1) 時間戳在多台之間不可靠、(2) 連續 seq 才能 LWT fencing、跳號偵測、`ops_after(seq)`。
- 寫 op：`INSERT … IF NOT EXISTS`（`serial_consistency = LOCAL_SERIAL`）。同一個 `(doc_id, seq)` 只會成功一次 → 見深入探討 1 的 fencing。
- `snapshots.client_seqs`：snapshot 當下每個 client 最後套用的 `client_seq`。新 owner 從 snapshot 載入後仍能對重送的 op 去重。
- 單一 partition 大小受 GC 控制：ops 只留「最新 snapshot 之前 `RETAIN_OPS` 個」+ 之後的，snapshot 只留 2 份。
- dev 模式（`ROLE=all`）同一組 table 用 SQLite 實作（`app/store.py` 的 `SqlStore`）。

## OT 細節（PDF HLD 2、3）

### transform 與 PDF 範例

`transform(a, b) → (a', b')`，滿足 `apply(apply(S, a), b') == apply(apply(S, b), a')`（TP1）。**同一位置同時插入時，a 先**。Server 永遠把「已定序」的 op 當 a，所以先到 server 的人優先。

PDF 範例：A、B 同時看到 `"This is a doc"`，A `[13,"ument"]`、B `[13,"!"]`：

- A 先到 server：A 得 seq 1；B 的 op 對 A 的 op transform → `[18,"!"]`（= PDF 說的 `INSERT(18,"!")`）→ `"This is a document!"`
- B 先到：B 優先 → `"This is a doc!ument"`；三方仍一致（OT 保證的是**收斂**，不是猜中意圖）

### Server 序列器（`app/docserver.py` `_handle_op`）

1. 去重：`(client_id, client_seq)` 已套用 → 回同一個 ack（重連後的重送）
2. `base_seq` 太舊（不在記憶體 `HISTORY_KEEP=500` 個歷史內）→ `BASE_TOO_OLD`，client 重新 join
3. 對 `history` 中 `seq > base_seq` 的每個 op 做 `transform(h, op)`
4. `seq = head + 1`，**先寫 Cassandra（LWT）才 ack / 廣播**：ack 過的 op 不會因為 owner 掛掉而消失
5. ack 給作者、broadcast 給其他人、publish 到 Kafka、每 50 個 op 寫 snapshot

### Client 狀態機（`app/static/ot.js` `OTClient`，PDF「client 端也必須執行 OT」）

三個狀態：`synced` → `awaiting-ack`（一個 inflight）→ `awaiting+buffer`（之後的按鍵 compose 成一個 buffer）。

- 本地打字：立刻套用到 textarea（零延遲），然後送出或併入 buffer
- 收到別人的 op `s`：`(s', inflight') = transform(s, inflight)`、`(s'', buffer') = transform(s', buffer)`，套用 `s''`。這就是 PDF 說的「server 看到 Ea → Eb，B 看到 Eb → Ea，B 要對 Ea 再做一次 OT」
- 收到 ack：buffer 變成新的 inflight 送出
- 重連：`join{last_seq}` → `resume`（補 op；看到自己的 op = 其實已送達 → 當成 ack）→ 用**同一個 `client_seq`** 重送 inflight，server 去重

textarea 給的是 UTF-16 index，OT 用 code point：`u16ToCp` / `cpToU16` 換算（`🙂` 在 UTF-16 是 2、在 code point 是 1；隨機測試刻意混 emoji 與中文）。

### 驗證

- `tests/test_ot.py`：PDF 範例、TP1 × 5000 組隨機 op、compose、`from_diff`、**Python 伺服器 + 多 client 收斂模擬 300 個 seed**、**Python ↔ JS 交叉比對 1,500 組**（transform / compose / transformIndex / apply 逐位元相同）+ JS `OTClient` 收斂模擬 200 次。
- `scripts/smoke_ws.py`：真的連 WebSocket，dev 與 compose 都跑（見 README）。

## 深入探討 1：如何擴展到數百萬個 WebSocket 連線？

```
                          ┌──── watch /gdocs/nodes/ ────┐
client ─WS─► nginx/ALB ─► gateway ── owner = ring(doc_id) ──► doc-1（文件 A、C…）─┐
client ─WS─►              （stateless，可多台）        └──► doc-2（文件 B、D…）─┼─► Cassandra
                                                                             └─► Kafka ─► viewer ─SSE─► viewer client
                                    etcd ◄── lease（TTL 5s）+ keepalive ── 每台 doc / viewer / gateway
```

1. **Registry（etcd）**：每台節點在 `/gdocs/nodes/{role}/{node_id}` 註冊（帶 lease）。gateway 與 doc server 都 `range + watch` 這個 prefix，拿到 healthy nodes 後**各自在本地**用同一個 ring 算 `owner(doc_id)`（PDF：registry 推 ring_config，雙方在本地算）。
2. **導向**：本實作由 gateway **代理** WebSocket（client ↔ gateway ↔ owner）。對外只要一個入口、doc server 不必暴露，owner 換人時 gateway 原封轉發 close code。PDF 原文是回傳 owner 位址讓 client 直連，省掉 gateway 的連線成本；代價是每台 doc server 都要可公開連線。
3. **載入**：owner 第一次收到這份文件的連線 → 從 Cassandra 讀 `snapshot@S + ops(S+1…head)`（PDF 流程 4）。`init` 裡的 `replayed_on_load` 顯示這次重放了幾個 op。

### Handoff 與 failover

| 情境 | 發生什麼 | 實測（`smoke_ws.py --kill-owner`，240 個隨機併發編輯中途 kill） |
|---|---|---|
| graceful（SIGTERM / `docker compose stop`） | revoke lease → 0.3s 後對每份文件寫 snapshot → `moved` + close 4302 → client 立刻重連 → gateway 已看到新 ring → 新 owner 從 snapshot 載入（幾乎不用重放） | 2.7s（沒 kill 時 2.6s），三方 + owner 一致 |
| hard（`kill -9`） | 連線斷 → client 退避重連；lease TTL 5s 過期前 gateway 仍導到死掉的那台 → 1013 → 過期後 ring 變 → 新 owner 從 snapshot + ops 重建；client 的 inflight 用同一個 `client_seq` 重送，server 去重 | 12.0s（含 5s TTL + 退避），一致；Playwright 實測打字中 kill -9，**一個字都沒掉** |
| 節點加入（`docker compose start`） | ring 變動，屬於新節點的文件由舊 owner 主動 handoff（snapshot + 4302） | log：`doc_handoff … reason=ring_changed seq=109 → doc-1` |

### Fencing：兩台同時以為自己是 owner

ring 變動時，各節點看到新 ring 的時間點不同；網路分割時，舊 owner 甚至可能沒發現自己已經不是 owner。保證不分岔的是 **`INSERT … IF NOT EXISTS` on `(doc_id, seq)`**：

- 每個 writer 只會寫 `seq = 自己的 head + 1`，而自己的狀態一定是 log 的某個前綴（載入的或自己寫的）
- 同一個 seq 只有一台寫得進去；輸的那台（`SeqConflict`）知道自己的狀態過期 → 丟掉這份文件、把 client 用 4302 送去重連
- 被拒絕的 op 還在 client 的 inflight，重連後重送 → 不會遺失
- 結果：log 永遠是單一一條、每個 op 都是在完整前綴上 transform 出來的

和 Messenger demo 的差異：Messenger 是固定 shard + etcd CAS 搶 shard（明確的 claim），這裡照 PDF 用 consistent hashing（沒有 claim，owner 是「算出來的」），所以必須靠儲存層 fencing 收尾。

## 深入探討 2：如何控制儲存成本？

| 層級 | 做法 | 對應 PDF |
|---|---|---|
| client | 等 ack 期間的按鍵 compose 成一個 op（`insert("H")`+`insert("i")` → `insert("Hi")`） | 「每 50–100ms 對同一 client 的小批次 ops 做輕量 compaction」 |
| owner（線上） | 每 `SNAPSHOT_EVERY=50` 個 op 與 handoff 時寫 `snapshot@seq`；新 client 只拿 `snapshot@S + ops(S+1…head)` | 觸發條件：每 N 個 op、ownership handoff |
| GC worker（離線） | 每 30s：刪 `seq ≤ 最新 snapshot − RETAIN_OPS` 的 op（Cassandra 一個 range tombstone）；snapshot 只留最新 2 份 | 「offline worker 週期性做 durable compaction 並負責 GC」 |

- 保留 `RETAIN_OPS` 個舊 op：base 較舊的 client 仍要 transform、短暫斷線的 client 可以 resume。
- 實測（dev，測試時把 `RETAIN_OPS` 調成 50；預設 200）：ops 254 列 → GC 後 54 列；GC 前 snapshots 為 `[250, 200, 150]`，GC 會刪掉最新 2 份以前的（150）。
- 正式版的 N 應該更大（PDF：2k–10k），並加上「每 T 分鐘」「delta 超過 1–4MB」兩個觸發條件；舊 op 可以先移到 cold storage（S3）再刪，保留版本歷史。

## 深入探討 3：如何支援 Viewer Mode？

1. owner **持久化之後**把 op 發到 Kafka topic `doc-ops`，key = `doc_id` → 同一份文件在同一個 partition，順序 = server_seq。
2. viewer node 只對「有人在看」的文件維護 `text / seq`，依序套用（不需要 OT），用 **SSE** 推給 viewer（單向、比 WebSocket 輕）。概念上就是「只有一位作者在對你廣播」。
3. viewer 重連帶 `resume_seq`：在最近 500 個 op 內 → 只補 op；太舊 → 直接給 `snapshot@head`（PDF）。
4. **自我修復**：Kafka publish 是 best-effort（不擋編輯）；viewer 看到 seq 跳號（晚啟動、publish 失敗、rebalance）就從 Cassandra 重載並推新的 snapshot。真相永遠在 operation store。
5. 每台 viewer 用自己的 consumer group（`viewer-{NODE_ID}`）讀全部 partition，所以任何一台都能服務任何文件；gateway 仍用 hash 把同一份文件的 viewer 盡量集中在同一台，省記憶體。

已知取捨：owner 寫 Cassandra 成功、還沒 publish 就掛掉 → 這個 op 不會進 Kafka，viewer 要等到下一個 op 跳號才補。要更強的保證可以改成 outbox / CDC（例如 Cassandra CDC → Kafka）。

## 游標與 presence（PDF HLD 4）

- 只放記憶體、不持久化；client 每 100ms 最多回報一次，server 也做節流；離線時直接移除。
- 位置要跟著文件變化移動：server 每定序一個 op 就 `transformIndex` 所有游標；client 收到別人的 op 也一樣。
- 兩個實作細節（開發時抓到的 bug）：
  1. **作者自己的游標**要跟著自己插入的字往後（`transformIndex(pos, op, own=true)`）；別人的游標遇到「剛好插在游標上」不動。
  2. client 只在 `synced` 時回報游標：有未確認的本地編輯時，本地座標 ≠ `seq` 版本的座標。

## 原型 vs Production（env-gated）

| 面向 | dev（`ROLE=all`） | compose / AWS |
|---|---|---|
| Registry | 單節點靜態 ring | etcd（`ETCD_URL`） |
| Store | SQLite | Cassandra（`CASSANDRA_HOSTS`） |
| Queue | 行程內 bus | Kafka API（`KAFKA_BOOTSTRAP`；Redpanda） |
| Debug（kill / gc） | 開 | `ALLOW_DEBUG`（AWS 預設 0） |
| Auth | `user_id` query | `AUTH_ENABLED` → Cognito JWT（`?token=`） |

cluster 角色缺少必要的後端環境變數時直接啟動失敗（`app/main.py` `REQUIRED`），不會默默退回 SQLite / 記憶體。

## AWS 部署（`infra/`，詳見 `infra/README.md`）

- **Edge**：CloudFront（WAF 每 IP rate limit）→ ALB（只允許 CloudFront prefix list + `X-Origin-Verify` header）；`/view/*` → viewer target group，其餘 → gateway；idle timeout 300s。不用 API Gateway：HTTP API 不能代理 WebSocket upgrade / 長時間 SSE。
- **Compute**：一個 arm64 image（ECR），四個 ASG（t4g.small）：gateway（ALB 後，1–4）、doc（不在 ALB 後，2–4，以 private IP 註冊 etcd，逐台部署、`docker stop -t 20` 讓 graceful handoff 跑完）、viewer（1–4）、gc（固定 1，也是唯一跑 schema init 的地方）。
- **State**（固定 private IP、不在 ASG 內，部署不會動到）：etcd（t4g.micro）、Cassandra（t4g.large，可設節點數，RF = min(3, n)）、Redpanda（t4g.medium，`doc-ops` 6 partitions）。
- **CI/CD**：`.github/workflows/deploy-gdocs.yml`：pytest（含 node 交叉驗證）→ build/push → SSM 寫 image URI → schema init → doc 逐台 → viewer / gateway 各 50% → gc。
- **Monitoring**：log metric filter（`doc_handoff`、`seq_conflict`、`op gap`、`kafka publish failed`、`viewer gap`、`lease expired`）+ alarm + dashboard。
- 成本約 $300 / 月（ap-northeast-1 on-demand）。

## 附錄

### A. 為什麼不用 CRDT

PDF 的經驗法則：有穩定中心服務、≤100 人同時編輯、要決定性總序（建議模式、註解錨點、樣式都仰賴穩定順序）→ OT。CRDT 適合強離線、多主、P2P。代價對照：OT 需要「同一份文件到同一台」（本設計深入探討 1 的全部複雜度都來自這裡）；CRDT 不需要中央序列器，但每個字元要帶 ID、刪除要留 tombstone，GC 要等所有 replica 都看過。

### B. 單一文件的上限

一份文件只有一個序列器，是 OT 的本質限制（PDF：「對併發使用者數有上限」）。每個 op 要 transform 過 `base_seq` 之後的所有 op，併發越高、RTT 越長，transform 次數越多。`MAX_EDITORS=100` 與 k6 壓測（`loadtest/`）量的就是這個上限：本機單一文件約 **80–90 ops/s** 封頂。原因是每個 op 在 doc lock 內等一次 Cassandra LWT（p50 11.9ms），過了上限後 ack 時間 ≈ 編輯人數 ÷ 吞吐（每人最多一個 inflight）。打字體感不受影響，因為等 ack 期間的按鍵會 compose 進下一個 op。要再往上可以：(1) 在 lock 內 group commit（一次寫多個 op）；(2) 把 LWT 換成 owner epoch fencing + 一般 INSERT。

### C. 已知限制

- Python 單 process 單 worker：一台 doc server 的吞吐受 GIL 限制；正式系統會用 Go / Java / Rust 寫序列器。
- consistent hashing 沒做 bounded load：熱門文件集中在同一台時不會自動分散（每份文件本來就只能在一台）。
- `POST /v1/docs` 在 `AUTH_ENABLED` 下仍信任 body 的 `user_id`（只有 `/ws` 驗 token）；正式版要改成從 JWT 取。
- Cassandra 從 1 台擴到 3 台要手動 `ALTER KEYSPACE` + `nodetool repair`（`ensure_schema` 用 `IF NOT EXISTS`）；RF=2 時 QUORUM=2，不具容錯。
- 沒有權限模型（誰能編輯 / 只能看）；viewer mode 目前只是「走另一條路」，不是授權。
