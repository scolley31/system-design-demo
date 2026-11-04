FROM python:3.11-slim

# curl 供 HEALTHCHECK；cassandra-driver / aiokafka 都有 wheel，無需編譯
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

ENV PORT=8050 ROLE=all
EXPOSE 8050

HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD curl -fsS "http://localhost:${PORT}/health" || exit 1

# 同一個 image：ROLE=gateway | doc | viewer | gc | all。文件狀態在記憶體 → 每個 process 一個 worker。
# --timeout-graceful-shutdown：有 WebSocket / SSE 長連線時 SIGTERM 仍能結束（doc server 先 revoke lease + handoff）
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --ws-ping-interval 20 --ws-ping-timeout 20 --timeout-graceful-shutdown 5"]
