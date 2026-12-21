"""端到端（對著跑起來的整套服務）：WebSocket 串流、REST、退款確認、知識庫改版 → ingestion → 新版本被檢索到。

  python scripts/smoke.py                       # 預設 http://localhost:8080（compose 的 nginx）
  python scripts/smoke.py --base http://localhost:8090
"""
import argparse
import asyncio
import json
import sys
import time

import httpx
import websockets

H = {"x-demo-user": "U1001"}


def check(cond, msg):
    print(("PASS  " if cond else "FAIL  ") + msg)
    if not cond:
        check.failed = True


check.failed = False


async def ws_ask(base, message, sid=None):
    url = base.replace("http", "ws", 1) + "/v1/chat/ws?user=U1001" + (f"&session_id={sid}" if sid else "")
    events = []
    async with websockets.connect(url) as ws:
        await ws.recv()  # session
        await ws.send(json.dumps({"message": message}))
        while True:
            ev = json.loads(await ws.recv())
            events.append(ev)
            if ev["type"] in ("final", "error"):
                return events


async def main(base):
    async with httpx.AsyncClient(base_url=base, headers=H, timeout=20) as c:
        check((await c.get("/health")).status_code == 200, "health")
        await c.post("/api/debug/reset")

        t0 = time.perf_counter()
        ev = await ws_ask(base, "退款需要幾天？")
        final = ev[-1]
        deltas = [e for e in ev if e["type"] == "delta"]
        stages = [e["name"] for e in ev if e["type"] == "stage"]
        check(final["sources"][0]["id"] == "faq.md#refund-timeline", f"WebSocket 知識庫題 → {final['sources'][0]['id']}（{(time.perf_counter() - t0) * 1000:.0f} ms）")
        check(len(deltas) > 1 and "retrieval" in stages, f"串流：{len(deltas)} 個 delta、stage {stages}")

        r = (await c.post("/v1/chat", json={"user_id": "U2002", "message": "幫我取消 BK1001 並退款"})).json()
        check(r.get("needs_confirm") and r["refund"]["amount"] == 6400, "POST /v1/chat 退款提議 6,400（body 的 user_id 被忽略，以登入身分為準）")
        rid = r["refund"]["id"]
        res = await asyncio.gather(*[c.post(f"/v1/refunds/{rid}/confirm") for _ in range(5)])
        oks = [x.json() for x in res]
        check(sum(1 for o in oks if not o.get("duplicate")) == 1, f"同時確認 5 次 → 只有 1 次真的退款（{[o.get('duplicate') for o in oks]}）")
        bk = {b["id"]: b for b in (await c.get("/v1/bookings")).json()}
        check(bk["BK1001"]["status"] == "cancelled", "BK1001 已取消")

        r = (await c.post("/v1/chat", json={"message": "幫我取消 BK2001 並退款"})).json()
        check(r["trace"].get("authz") == "denied", "別人的訂單被拒")
        other = await c.post(f"/v1/refunds/{rid}/confirm", headers={"x-demo-user": "U2002"})
        check(other.status_code == 403, f"U2002 確認 U1001 的退款 → {other.status_code}")

        # 知識庫改版：改一段 → 事件 → ingestion → 檢索拿到新內容
        old = (await c.get("/admin/kb/faq.md")).json()["text"]
        sys0 = (await c.get("/api/system")).json()["kb"]["kb_version"]
        new = old.replace("5–7 個工作天", "3–5 個工作天")
        await c.put("/admin/kb/faq.md", content=new.encode())
        seen = None
        for _ in range(40):
            await asyncio.sleep(0.25)
            r = (await c.post("/v1/chat", json={"message": "退款需要幾天？"})).json()
            if "3–5" in r["reply"]:
                seen = r
                break
        sys1 = (await c.get("/api/system")).json()["kb"]
        check(seen is not None, f"知識庫改版後回答變成新內容（kb:version {sys0} → {sys1['kb_version']}）")
        faq = next(d for d in sys1["documents"] if d["name"] == "faq.md")
        check(faq["version"] >= 2, f"faq.md 版本 v{faq['version']}")
        await c.put("/admin/kb/faq.md", content=old.encode())  # 改回去
        await asyncio.sleep(1.5)
        await c.post("/api/debug/reset")
    return 1 if check.failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8080")
    sys.exit(asyncio.run(main(ap.parse_args().base)))
