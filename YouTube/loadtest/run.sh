#!/usr/bin/env bash
# k6 壓測包裝。用法（在 YouTube/loadtest 底下）：
#   ./run.sh watch                         # 50 VU 播放器、60s、走 CDN（nginx proxy_cache）；不清快取 = warm
#   CACHE=cold ./run.sh watch              # 先清空 nginx 快取再跑（冷 CDN）
#   TARGET=origin ./run.sh watch           # 繞過 CDN，segment 直接打 MinIO（對照組）
#   MIXED_AE=1 CACHE=cold ./run.sh watch   # 每個 VU 送不同的 Accept-Encoding（示範 Vary 造成的快取碎片）
#   VUS=100 DURATION=30s RENDITION=1080p MAX_SEGS=8 ./run.sh watch
#   IN_DOCKER=1 VUS=1000 PACE=4 DURATION=90s ./run.sh watch   # 1000 個「即時播放」的觀眾（起播塞 3 個 segment，之後每 4s 一個）
#   ./run.sh hot                           # 100 VU 狂打同一支影片的 POST /view + GET metadata，跑完等 flush 比對 DynamoDB
#   ./run.sh upload                        # 6 VU 同時上傳 45MB / 30s 720p，等全部 READY；每秒記錄 Temporal backlog；跑完刪掉（KEEP=1 保留）
#   VUS=8 KILL=worker-1 KILL_AT=40 ./run.sh upload   # 轉碼途中 docker compose kill worker-1，KILL_FOR 秒後 start
#   IN_DOCKER=1 ./run.sh watch|hot          # k6 跑在 compose 網路的容器裡（避開 Docker Desktop port-forward 的 200ms 尖峰）
#   SMOKE=1 ./run.sh watch|hot             # 冒煙（5 VU、15s）
# 第 2 個參數起原樣傳給 k6（例如 --summary-export=out.json）。
set -euo pipefail

SCENARIO="${1:-watch}"
shift || true
case "$SCENARIO" in watch|hot|upload|sample) ;; *)
  echo "usage: $0 <watch|hot|upload|sample> [extra k6 args]" >&2; exit 2;; esac
: "${BASE_URL:=http://localhost:8070}" "${DYNAMO_URL:=http://localhost:8102}" "${TABLE:=tube-local-videos}"
export BASE_URL
HERE="$(cd "$(dirname "$0")" && pwd)"
COMPOSE_DIR="$(dirname "$HERE")"
: "${SAMPLE:=/tmp/tubelt/up_30_720.mp4}"
export SAMPLE
OUT="$(mktemp -d /tmp/tubelt-run.XXXXXX)"; chmod 777 "$OUT"   # IN_DOCKER 時容器裡的 k6（uid 12345）要寫 summary

dc() { (cd "$COMPOSE_DIR" && docker compose "$@"); }
# IN_DOCKER=1：k6 跑在 compose 網路裡的容器（grafana/k6），直接打 nginx:80 / minio:9000，
# 避開 Docker Desktop 的 host port-forward（macOS 上會在 p99 製造固定 ~200ms 的尖峰，見 README）
k6run() {   # k6run <script> [k6 args...]；summary 一律寫到 $OUT/summary.json
  local script="$1"; shift
  if [[ "${IN_DOCKER:-0}" == "1" ]]; then
    local envs=() v
    for v in SCENARIO TARGET VUS DURATION RENDITION MAX_SEGS PACE BUFFER JITTER MIXED_AE VIDEO_ID VIDEO_IDS SMOKE; do
      [[ -n "${!v:-}" ]] && envs+=(-e "$v=${!v}")
    done
    docker run --rm --network "${COMPOSE_NETWORK:-youtube_default}" -v "$HERE:/lt:ro" -v "$OUT:/out" \
      -e BASE_URL=http://nginx -e ORIGIN_URL=http://minio:9000 "${envs[@]}" "${K6_IMAGE:-grafana/k6:0.54.0}" \
      run --summary-export=/out/summary.json "$@" "/lt/$(basename "$script")"
  else
    k6 run --summary-export="$OUT/summary.json" "$@" "$script"
  fi
}
sys() { curl -s --max-time 5 "$BASE_URL/api/system"; }
ddb_views() {   # DynamoDB 裡真正落地的 views（不含 Redis 裡還沒 flush 的）
  AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x aws dynamodb get-item --endpoint-url "$DYNAMO_URL" --region us-east-1 \
    --table-name "$TABLE" --key "{\"video_id\":{\"S\":\"$1\"}}" --projection-expression '#v' \
    --expression-attribute-names '{"#v":"views"}' --output json | jq -r '.Item.views.N // "0"'
}

# 上傳用的測試影片：make_sample.sh 的 testsrc2 壓縮率太好（30s 720p 只有 11MB），再用 CBR 12Mbps 重壓 → ~45MB / 6 個 part
make_upload_sample() {
  [[ -s "$SAMPLE" ]] && return
  mkdir -p "$(dirname "$SAMPLE")"
  echo "== 產生上傳用測試影片 ${SAMPLE}（worker-1 容器內 ffmpeg：30s 720p → CBR 12Mbps）"
  dc exec -T worker-1 sh scripts/make_sample.sh /tmp/lt_src.mp4 30 720 >/dev/null
  dc exec -T worker-1 ffmpeg -hide_banner -loglevel error -y -i /tmp/lt_src.mp4 -c:v libx264 -preset veryfast \
    -b:v 12M -minrate 12M -maxrate 12M -bufsize 12M -x264-params nal-hrd=cbr -g 120 -pix_fmt yuv420p -c:a copy \
    -movflags +faststart /tmp/lt_up.mp4
  dc cp worker-1:/tmp/lt_up.mp4 "$SAMPLE" >/dev/null 2>&1
  ls -l "$SAMPLE"
}

echo "== $(k6 version | head -1) =="
echo "== scenario=$SCENARIO base=$BASE_URL smoke=${SMOKE:-0} vus=${VUS:-default} duration=${DURATION:-default} out=$OUT =="
echo "== cache before: $(sys | jq -c .cache)"
rc=0

case "$SCENARIO" in
sample)
  make_upload_sample ;;

watch)
  if [[ "${CACHE:-warm}" == "cold" ]]; then
    echo "== 清空 nginx CDN 快取（rm -rf /var/cache/nginx/cdn/* + reload）"
    dc exec -T nginx sh -c 'rm -rf /var/cache/nginx/cdn/*' && dc exec -T nginx nginx -s reload >/dev/null 2>&1
    sleep 1
  fi
  echo "== nginx cache files before: $(dc exec -T nginx sh -c 'find /var/cache/nginx/cdn -type f | wc -l')"
  SCENARIO=watch k6run "$HERE/watch.js" "$@" || rc=$?
  echo "== nginx cache files after: $(dc exec -T nginx sh -c 'find /var/cache/nginx/cdn -type f | wc -l') ($(dc exec -T nginx du -sh /var/cache/nginx/cdn | cut -f1))"
  jq -r '.metrics | "== segments=\(.segments.count) bytes=\((.seg_bytes.count/1e9*100|floor)/100)GB (\((.seg_bytes.rate/1e6*8|floor))Mbps) plays=\(.plays.count) cdn_hit=\(.cdn_hit.value // "n/a") meta_cache_hit=\(.meta_cache_hit.value)"' "$OUT/summary.json"
  ;;

hot)
  VID="${VIDEO_ID:-$(curl -s "$BASE_URL/v1/videos?limit=100" | jq -r '[.[] | select(.status=="READY")][0].video_id')}"
  export VIDEO_ID="$VID"
  # 先等上一輪的 pending 都 flush 掉，before 才準
  sleep 6
  B_DB="$(ddb_views "$VID")"; B_FL="$(sys | jq .cache.flushes)"
  echo "== hot: video=$VID dynamodb views(before)=$B_DB flushes(before)=$B_FL"
  SCENARIO=hot k6run "$HERE/watch.js" "$@" || rc=$?
  POSTS="$(jq '.metrics.views_ok.count // 0' "$OUT/summary.json")"
  echo "== k6 成功的 POST /view = ${POSTS}；等 7s（> VIEW_FLUSH_S=5）讓 api flush 進 DynamoDB"
  sleep 7
  A_DB="$(ddb_views "$VID")"; A_FL="$(sys | jq .cache.flushes)"
  echo "== hot: dynamodb views(after)=$A_DB → +$((A_DB - B_DB))；POST 成功 $POSTS → $([[ $((A_DB - B_DB)) -eq $POSTS ]] && echo '✅ 一致' || echo "❌ 差 $((POSTS - (A_DB - B_DB)))")"
  echo "== hot: GET views=$(curl -s "$BASE_URL/v1/videos/$VID" | jq .views)（cache 裡的 meta + pending）"
  echo "== write amplification: flushes $B_FL → ${A_FL}（+$((A_FL - B_FL)) 次 DynamoDB ADD，涵蓋 $POSTS 次觀看；全系統計數，期間若有別支影片也會算進去）"
  [[ $((A_DB - B_DB)) -eq $POSTS ]] || rc=99
  ;;

upload)
  [[ "${IN_DOCKER:-0}" == "1" ]] && { echo "upload 不支援 IN_DOCKER（presigned URL 簽的是 localhost:9100）" >&2; exit 2; }
  make_upload_sample
  # 背景：每秒記錄 Temporal backlog / 每台 worker 在跑幾個 activity
  (
    t0=$(date +%s)
    while :; do
      s="$(sys)"
      echo "$(( $(date +%s) - t0 )) $(jq -r '[.queue.activity.backlog // "-", .queue.workflow.backlog // "-", ([.workers[] | if .down then "down" else (.running|length) end] | join("/")), (.queue.activity.pollers|length? // 0)] | @tsv' <<<"$s" 2>/dev/null)"
      sleep 1
    done
  ) > "$OUT/backlog.tsv" 2>/dev/null &
  SAMPLER=$!
  KILLER=""
  if [[ -n "${KILL:-}" ]]; then
    : "${KILL_AT:=40}" "${KILL_FOR:=20}"
    echo "== failover: t+${KILL_AT}s docker compose kill ${KILL}，t+$((KILL_AT + KILL_FOR))s start"
    ( sleep "$KILL_AT"; echo "[$(date +%T)] 💥 kill $KILL"; dc kill "$KILL" >/dev/null 2>&1
      sleep "$KILL_FOR"; echo "[$(date +%T)] ♻️  start $KILL"; dc start "$KILL" >/dev/null 2>&1 ) &
    KILLER=$!
  fi
  # Ctrl-C / 結束時：停掉 sampler / killer，被 kill 的 worker 一定拉回來（trap 裡也有 set -e，每個指令都要 || true）
  trap 'kill $SAMPLER 2>/dev/null || true; [[ -z "$KILLER" ]] || kill $KILLER 2>/dev/null || true; [[ -z "${KILL:-}" ]] || dc start "$KILL" >/dev/null 2>&1 || true' EXIT
  k6 run --summary-export="$OUT/summary.json" "$@" "$HERE/upload.js" 2>&1 | tee "$OUT/k6.log" || true
  rc=${PIPESTATUS[0]}
  [[ -n "$KILLER" ]] && wait "$KILLER" 2>/dev/null || true
  kill $SAMPLER 2>/dev/null || true; wait $SAMPLER 2>/dev/null || true
  echo "== backlog timeline（t 秒、activity backlog、workflow backlog、worker running、activity pollers）每 5s 一筆："
  awk 'NR % 5 == 1' "$OUT/backlog.tsv" | column -t
  # 清掉這次建立的影片（DynamoDB + S3 + cache）；KEEP=1 保留（之後拿來跑 watch）
  CREATED="$(grep -o 'LT_CREATED v_[0-9a-f]*' "$OUT/k6.log" | awk '{print $2}' | paste -sd, -)"
  if [[ -n "$CREATED" && "${KEEP:-0}" != "1" ]]; then
    echo "== cleanup: 刪除這次建立的 $(tr ',' '\n' <<<"$CREATED" | wc -l | tr -d ' ') 支影片（KEEP=1 可保留）"
    dc exec -T api-1 python -m app.tools.prune --delete-ids "$CREATED" | tail -3 || echo "(prune 失敗；手動：docker compose exec -T api-1 python -m app.tools.prune --delete-ids $CREATED)"
  fi
  echo "== activity backlog max = $(awk '$2 ~ /^[0-9]+$/ && $2 > m {m=$2} END {print m+0}' "$OUT/backlog.tsv")；全部 timeline 在 $OUT/backlog.tsv"
  ;;
esac

echo "== cache after: $(sys | jq -c .cache)"
exit $rc
