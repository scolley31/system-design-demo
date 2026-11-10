FROM python:3.11-slim

# ffmpeg / ffprobe：轉碼與探測；fonts-dejavu：DEBUG_OVERLAY 把畫質名稱燒進畫面；curl：HEALTHCHECK
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

ENV PORT=8071 ROLE=api
EXPOSE 8071

HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD curl -fsS "http://localhost:${PORT}/health" || exit 1

# 同一個 image：ROLE=api | trigger | worker。--timeout-graceful-shutdown：worker 收到 SIGTERM 時讓
# Temporal worker 有時間停止接新任務（正在跑的 activity 會因 heartbeat 逾時被別台重試）
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --timeout-graceful-shutdown 8"]
