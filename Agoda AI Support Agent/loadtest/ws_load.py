"""沒有 k6 時的替代：asyncio 開 N 條 WebSocket，各自問 7 題，印 p50 / p95。

  python loadtest/ws_load.py --base ws://localhost:8080 --users 50
  python loadtest/ws_load.py --base ws://localhost:8090,ws://localhost:8091 --users 50   # 直接打兩台 api
"""
import argparse
import asyncio
import json
import statistics
import time

import websockets

QUESTIONS = ["退款需要幾天？", "哪些住宿可以帶寵物？", "海港高雄行館幾點可以入住？", "那可以帶寵物嗎？",
             "我還能免費取消 BK1001 嗎？", "When do I get my money back?", "附近有推薦的餐廳嗎？"]


async def user(url, first, final, errors):
    try:
        async with websockets.connect(f"{url}/v1/chat/ws?user=U1001") as ws:
            await ws.recv()
            for q in QUESTIONS:
                t0 = time.perf_counter()
                await ws.send(json.dumps({"message": q}))
                got = False
                while True:
                    ev = json.loads(await ws.recv())
                    if ev["type"] == "delta" and not got:
                        got = True
                        first.append((time.perf_counter() - t0) * 1000)
                    if ev["type"] in ("final", "error"):
                        final.append((time.perf_counter() - t0) * 1000)
                        if ev["type"] == "error":
                            errors.append(ev)
                        break
    except Exception as e:  # noqa: BLE001
        errors.append(repr(e))


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else float("nan")


async def main(bases, n):
    first, final, errors = [], [], []
    t0 = time.perf_counter()
    await asyncio.gather(*[user(bases[i % len(bases)], first, final, errors) for i in range(n)])
    dt = time.perf_counter() - t0
    print(f"{n} 個同時對話 × {len(QUESTIONS)} 題 = {len(final)} 個回答，{dt:.1f}s，{len(final) / dt:.0f} 回答/s，錯誤 {len(errors)}")
    print(f"第一段文字 p50 {statistics.median(first):.0f} ms  p95 {pct(first, .95):.0f} ms")
    print(f"整段回答   p50 {statistics.median(final):.0f} ms  p95 {pct(final, .95):.0f} ms")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="ws://localhost:8080")
    ap.add_argument("--users", type=int, default=50)
    a = ap.parse_args()
    asyncio.run(main(a.base.split(","), a.users))
