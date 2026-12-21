FROM python:3.11-slim

# curl：HEALTHCHECK
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# EMBED_PROVIDER=fastembed 時才需要：docker build --build-arg WITH_FASTEMBED=1
ARG WITH_FASTEMBED=0
RUN if [ "$WITH_FASTEMBED" = "1" ]; then pip install --no-cache-dir fastembed==0.10.0; fi

COPY app ./app
COPY kb ./kb
COPY seed ./seed
COPY eval ./eval
COPY scripts ./scripts

ENV PORT=8090 ROLE=api
EXPOSE 8090

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD curl -fsS "http://localhost:${PORT}/health" || exit 1

# 同一個 image：ROLE=api | retrieval | booking | ingest | all
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
