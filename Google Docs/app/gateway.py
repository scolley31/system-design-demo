"""API Gateway + Metadata Service。

- 建立 / 列出文件：簡單 CRUD（PDF HLD 1），寫 Metadata Store（Cassandra docs + docs_by_user）。
- 開始編輯：gateway 用 registry 推來的 healthy_nodes 在本地算 owner = ring.owner(doc_id)，把 client 導到那台
  （PDF 深入探討 1 的流程 2–3）。本實作由 gateway **代理** WebSocket（client ↔ gateway ↔ owner）：
    · 對外只要一個入口（ALB / nginx 後面就是一排 gateway），不必把每台 doc server 暴露出去
    · owner 換人時 owner 關閉上游（4302 moved）→ gateway 原碼轉給 client → client 回來重連 → 導到新 owner
  代價：gateway 也要扛連線數（但 gateway 是 stateless，可任意加機器）。另一種做法是回傳 owner 位址讓 client 直連（PDF 原文）。
"""
import asyncio
import uuid
from collections import Counter
from urllib.parse import urlencode

from .errors import logger
from .ring import HashRing


class Gateway:
    def __init__(self, node_id: str, cluster, local_doc=None, local_viewer=None):
        self.node_id, self.cluster = node_id, cluster
        self.local_doc, self.local_viewer = local_doc, local_viewer   # 單 process 模式直接呼叫
        self.stats = Counter()
        self.active: Counter = Counter()                              # owner → 目前代理中的連線數

    def new_doc_id(self) -> str:
        return "d_" + uuid.uuid4().hex[:12]

    def owner_info(self, doc_id: str) -> dict:
        owner = self.cluster.owner(doc_id)
        return {"owner": owner, "doc_nodes": self.cluster.ring.nodes}

    def viewer_url(self, doc_id: str) -> str | None:
        viewers = self.cluster.nodes.get("viewer", {})
        if not viewers:
            return None
        nid = HashRing(list(viewers)).owner(doc_id)          # 同一份文件的 viewer 盡量集中在同一台
        prefix = viewers[nid].get("public", "") if self.local_viewer is None else ""
        return f"{prefix}/view/{doc_id}/events"

    async def proxy(self, client_ws, params: dict):
        doc_id = params["doc_id"]
        owner = self.cluster.owner(doc_id)
        if self.local_doc is not None:                          # ROLE=all：同 process
            self.stats["local_sessions"] += 1
            await self.local_doc.serve(client_ws, doc_id, params["user_id"], params["name"], params["client_id"],
                                       params.get("mode", "edit"))
            return
        node = self.cluster.doc_node(owner) if owner else None
        if not node:
            self.stats["no_owner"] += 1
            await client_ws.close(code=1013)                    # 暫時沒有健康的 doc server：client 退避重連
            return
        import websockets  # 延遲匯入
        url = f"{node['ws']}?{urlencode(params)}"
        try:
            up = await websockets.connect(url, open_timeout=3, max_queue=None, ping_interval=20, ping_timeout=20)
        except Exception as e:  # noqa: BLE001
            logger.info("proxy: owner %s unreachable (%s)", owner, e)
            self.stats["upstream_fail"] += 1
            await client_ws.close(code=1013)
            return
        self.stats["proxied"] += 1
        self.active[owner] += 1

        async def c2u():
            while True:
                await up.send(await client_ws.receive_text())

        async def u2c():
            async for msg in up:
                await client_ws.send_text(msg)

        t1, t2 = asyncio.create_task(c2u()), asyncio.create_task(u2c())
        try:
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                t.exception()                                    # 斷線屬正常結束：取走例外，避免 "never retrieved" 雜訊
            if t2 in done and up.close_code is not None:         # owner 先關（moved / not owner / 掛掉）→ 原碼轉給 client
                code = up.close_code
                await client_ws.close(code=code if 1000 <= code < 5000 and code != 1006 else 1012)
        except Exception:  # noqa: BLE001
            pass
        finally:
            # 不管哪一邊先斷（包含「送給 client 失敗」讓 u2c 提早結束），兩邊都要關，
            # 否則上游連線留著 → doc server 上出現幽靈編輯者（k6 壓測抓到）
            for close in (up.close, lambda: client_ws.close(code=1012)):
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass
            self.active[owner] -= 1
            if self.active[owner] <= 0:
                del self.active[owner]
