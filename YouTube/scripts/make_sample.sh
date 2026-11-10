#!/bin/sh
# 產生測試影片（需要 ffmpeg；compose 裡可以：docker compose run --rm init sh scripts/make_sample.sh /app/sample.mp4 60）
#   畫面：testsrc2（彩色圖樣 + 跑動的時間碼）+ 大字的秒數；聲音：每秒一個嗶聲 —— 方便看出轉碼後音畫是否同步、segment 接縫是否連續
OUT=${1:-sample.mp4}; DUR=${2:-60}; H=${3:-1080}
W=$(( H * 16 / 9 ))
ffmpeg -hide_banner -loglevel error -y \
  -f lavfi -i "testsrc2=size=${W}x${H}:rate=30:duration=${DUR}" \
  -f lavfi -i "sine=frequency=880:beep_factor=4:sample_rate=48000:duration=${DUR}" \
  -vf "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='%{eif\:t\:d}s':x=(w-tw)/2:y=h*0.62:fontsize=h/6:fontcolor=white:box=1:boxcolor=black@0.5" \
  -c:v libx264 -preset veryfast -pix_fmt yuv420p -g 120 -c:a aac -b:a 128k -movflags +faststart "$OUT"
echo "$OUT ($(du -h "$OUT" | cut -f1))"
