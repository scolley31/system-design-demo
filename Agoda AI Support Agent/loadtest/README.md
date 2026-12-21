# 壓測（k6）

`chat.js`：每個 VU 開一條 WebSocket，依序問 7 題（知識庫、Wiki 總覽、多輪、HYBRID、拒答），量
`chat_first_delta_ms`（第一段文字回來）與 `chat_final_ms`（整段回答完成）。

```bash
docker compose up --build -d
k6 run -e BASE=ws://localhost:8080 -e VUS=50 -e DURATION=60s loadtest/chat.js
```

> mock LLM 的延遲幾乎都是檢索 + DB；換成 `LLM_PROVIDER=anthropic` 後，延遲主要來自模型（而且會計費），壓測前先調低 VU。
