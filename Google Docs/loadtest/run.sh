#!/usr/bin/env bash
# k6 WebSocket 壓測包裝。用法:
#   ./run.sh hot                                   # 30 VU 擠同一份文件、每人 5 次/s、60s（per-doc 定序器）
#   SMOKE=1 ./run.sh hot                           # 本機冒煙（5 VU、15s）
#   VUS=50 RATE=5 DURATION=60s ./run.sh hot        # 自訂壓力（每份文件 ≤ MAX_EDITORS=100）
#   ./run.sh many                                  # 200 VU / 50 份文件、每人 2 次/s（consistent hashing 分散到 doc-1 / doc-2）
#   KILL=hard KILL_AT=20 RESTART_AT=35 ./run.sh failover   # 跑的同時自動 kill / start 這份文件的 owner
#   KILL=graceful ./run.sh failover                # docker compose stop（SIGTERM → revoke lease → snapshot → 4302）
#   BASE_URL=https://<cloudfront> ./run.sh hot
# 第 2 個參數起原樣傳給 k6（例如 --summary-export=out.json）。
set -euo pipefail

SCENARIO="${1:-hot}"
shift || true
case "$SCENARIO" in hot|many|failover) ;; *)
  echo "usage: $0 <hot|many|failover> [extra k6 args]" >&2; exit 2;; esac
: "${BASE_URL:=http://localhost:8050}"
export BASE_URL
HERE="$(cd "$(dirname "$0")" && pwd)"
COMPOSE_DIR="$(dirname "$HERE")"

# 每台 doc server 目前在記憶體裡的文件數 / 編輯者 / 累計 ops（GET /api/cluster 的 doc_states）
cluster_summary() {
  # gateway_active = gateway 目前真的在代理的連線數；editors 是 doc server 記憶體裡的 session 數（兩者不一致 = 幽靈 session，見 README「發現的問題」）
  curl -s --max-time 5 "$BASE_URL/api/cluster" | jq -c '
    {gateway_active: .gateway.active_by_owner} + {doc: (.doc_states | to_entries | map({node: .key,
      docs: (if .value then (.value.docs | length) else "down" end),
      editors: (if .value then ([.value.docs[].editors] | add // 0) else 0 end),
      ops: (if .value then (.value.stats.ops // 0) else 0 end),
      loads: (if .value then (.value.stats.loads // 0) else 0 end)}))}' || echo "(cluster API 無回應)"
}

echo "== $(k6 version | head -1) =="
echo "== load test: scenario=$SCENARIO base=$BASE_URL smoke=${SMOKE:-0} vus=${VUS:-default} docs=${DOCS:-default} rate=${RATE:-default} duration=${DURATION:-default} =="
echo "== cluster before: $(cluster_summary)"

KILLER_PID=""
if [[ "$SCENARIO" == "failover" ]]; then
  : "${KILL:=hard}" "${KILL_AT:=20}" "${RESTART_AT:=35}"
  # 先建好文件 → 知道 owner 才能排程 kill；k6 用 DOC_ID 加入同一份
  resp="$(curl -s -X POST "$BASE_URL/v1/docs" -H 'Content-Type: application/json' -d '{"title":"lt-failover","user_id":"lt-failover"}')"
  DOC_ID="$(jq -r .doc_id <<<"$resp")"; OWNER="$(jq -r .owner <<<"$resp")"
  export DOC_ID
  echo "== failover: doc=$DOC_ID owner=$OWNER → t+${KILL_AT}s ${KILL}（$( [[ $KILL == hard ]] && echo 'docker compose kill' || echo 'docker compose stop')）, t+${RESTART_AT}s docker compose start =="
  (
    cd "$COMPOSE_DIR"
    sleep "$KILL_AT"
    echo "[$(date +%T)] 💥 $KILL $OWNER"
    if [[ "$KILL" == "hard" ]]; then docker compose kill "$OWNER" >/dev/null 2>&1; else docker compose stop "$OWNER" >/dev/null 2>&1; fi
    sleep $((RESTART_AT - KILL_AT))
    echo "[$(date +%T)] ♻️  start $OWNER"
    docker compose start "$OWNER" >/dev/null 2>&1
  ) &
  KILLER_PID=$!
  # 中途 Ctrl-C 也要把 doc server 拉回來
  trap '[[ -n "$KILLER_PID" ]] && kill "$KILLER_PID" 2>/dev/null; (cd "$COMPOSE_DIR" && docker compose start "$OWNER" >/dev/null 2>&1)' EXIT
fi

# SMOKE / VUS / DOCS / RATE / DURATION / DOC_ID 走環境變數，k6 由 __ENV 讀取（未設就用腳本預設）
rc=0
SCENARIO="$SCENARIO" k6 run "$@" "$HERE/edit_load.js" || rc=$?

[[ -n "$KILLER_PID" ]] && wait "$KILLER_PID" 2>/dev/null || true
echo "== cluster after: $(cluster_summary)"
exit $rc
