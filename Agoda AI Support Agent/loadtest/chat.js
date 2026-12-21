// k6：模擬同時在線的客服對話（WebSocket）。每個 VU = 一個使用者，連上後依序問幾題、收完串流再問下一題。
//   k6 run -e BASE=ws://localhost:8080 -e VUS=50 -e DURATION=60s loadtest/chat.js
import ws from "k6/ws";
import { check } from "k6";
import { Trend, Counter } from "k6/metrics";

const BASE = __ENV.BASE || "ws://localhost:8080";
const firstToken = new Trend("chat_first_delta_ms", true);
const fullAnswer = new Trend("chat_final_ms", true);
const fallbacks = new Counter("chat_fallbacks");

export const options = {
  vus: Number(__ENV.VUS || 20),
  duration: __ENV.DURATION || "60s",
  thresholds: { chat_final_ms: ["p(95)<1500"], checks: ["rate>0.99"] },
};

const QUESTIONS = ["退款需要幾天？", "哪些住宿可以帶寵物？", "海港高雄行館幾點可以入住？", "那可以帶寵物嗎？",
  "我還能免費取消 BK1001 嗎？", "When do I get my money back?", "附近有推薦的餐廳嗎？"];

export default function () {
  const res = ws.connect(`${BASE}/v1/chat/ws?user=U1001`, null, (socket) => {
    let i = 0, t0 = 0, gotFirst = false;
    const next = () => {
      if (i >= QUESTIONS.length) { socket.close(); return; }
      t0 = Date.now(); gotFirst = false;
      socket.send(JSON.stringify({ message: QUESTIONS[i++] }));
    };
    socket.on("message", (raw) => {
      const ev = JSON.parse(raw);
      if (ev.type === "session") return next();
      if (ev.type === "delta" && !gotFirst) { gotFirst = true; firstToken.add(Date.now() - t0); }
      if (ev.type === "final") {
        fullAnswer.add(Date.now() - t0);
        if (ev.trace && ev.trace.fallback) fallbacks.add(1);
        check(ev, { "has reply": (e) => !!e.reply });
        socket.setTimeout(next, 500);   // 使用者讀回答的時間
      }
    });
    socket.setTimeout(() => socket.close(), 30000);
  });
  check(res, { "ws 101": (r) => r && r.status === 101 });
}
