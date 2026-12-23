"""HTTP / WebSocket 路由。每個角色只掛自己的 router。"""
import json
import uuid

from fastapi import APIRouter, Body, Header, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse

from .config import (ALLOW_DEBUG, BOOKING_URL, DEMO_TODAY, DEMO_USERS, EMBED_PROVIDER, INTERNAL_TOKEN, LLM_MODEL,
                     LLM_PROVIDER, NODE_ID, OLLAMA_MODEL, RETRIEVAL_MODE, RETRIEVAL_URL, ROLE, STATIC_DIR)
from .errors import AppError


def _user(x_demo_user: str | None) -> str:
    """demo 的登入：header 帶使用者 id（UI 的下拉選單）。正式版換成 JWT（Cognito / ALB 驗證後的 claim）。
    權限一律看這裡，不看對話內容：訊息裡寫「我是 U2002」不會變成 U2002。"""
    u = x_demo_user or DEMO_USERS[0]
    if u not in DEMO_USERS:
        raise AppError(401, "unauthenticated", "unknown user")
    return u


def _internal(token: str | None):
    if token != INTERNAL_TOKEN:
        raise AppError(401, "unauthenticated", "internal token required")


def _settings(raw: dict | None) -> dict | None:
    if not raw or not ALLOW_DEBUG:
        return None
    keep = {"wiki", "alias", "rewrite", "meta_filter", "threshold", "mode"}
    return {k: v for k, v in raw.items() if k in keep}


def health_router(role: str) -> APIRouter:
    rt = APIRouter()

    @rt.get("/health")
    async def health():
        return {"ok": True, "role": role, "node": NODE_ID}

    return rt


# ---------------- Chat Service（對外）----------------
def api_router() -> APIRouter:
    from . import agent, ingest
    from .clients import booking_client as B

    rt = APIRouter()

    @rt.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @rt.post("/v1/chat")
    async def chat(body: dict = Body(...), x_demo_user: str | None = Header(None)):
        """課程的 API：POST /chat {session_id?, user_id, message} → {session_id, response, sources[]}
        （user_id 不從 body 拿，以登入身分為準）"""
        user = _user(x_demo_user)
        sid = body.get("session_id") or uuid.uuid4().hex
        res = await agent.handle(sid, user, str(body.get("message", ""))[:2000], _settings(body.get("settings")))
        return jsonable_encoder(res)

    @rt.websocket("/v1/chat/ws")
    async def chat_ws(ws: WebSocket, user: str = Query(DEMO_USERS[0]), session_id: str | None = Query(None)):
        """串流版：client 送 {message, settings?}；server 依序推 stage → delta… → final（或 retract）。"""
        await ws.accept()
        try:
            user = _user(user)
        except AppError:
            await ws.close(code=4401)
            return
        sid = session_id or uuid.uuid4().hex
        await ws.send_json({"type": "session", "session_id": sid})

        async def emit(ev):
            await ws.send_json(jsonable_encoder(ev))

        try:
            while True:
                msg = await ws.receive_json()
                try:
                    res = await agent.handle(sid, user, str(msg.get("message", ""))[:2000],
                                             _settings(msg.get("settings")), emit)
                    await emit({"type": "final", **res})
                except AppError as e:
                    await emit({"type": "error", "code": e.code, "message": e.message})
        except WebSocketDisconnect:
            return

    @rt.post("/v1/refunds/{refund_id}/confirm")
    async def confirm(refund_id: str, x_demo_user: str | None = Header(None)):
        user = _user(x_demo_user)
        r = await B.confirm(user, refund_id)
        rr = r["refund"]
        if r.get("duplicate"):
            r["reply"] = f"{rr['id']} 已經處理過，不會再退一次。"
        else:
            r["reply"] = f"已送出：{rr['booking_id']} 已取消，{rr['amount']:,} 元會在 5–7 個工作天退回原付款方式。"
        return jsonable_encoder(r)

    @rt.get("/v1/bookings")
    async def bookings(x_demo_user: str | None = Header(None)):
        return jsonable_encoder(await B.list(_user(x_demo_user)))

    @rt.get("/api/system")
    async def system(x_demo_user: str | None = Header(None)):
        from . import booking, retrieval
        user = _user(x_demo_user)
        model = {"anthropic": LLM_MODEL, "ollama": OLLAMA_MODEL}.get(LLM_PROVIDER)
        out = {"node": NODE_ID, "role": ROLE, "llm": {"provider": LLM_PROVIDER, "model": model},
               "embedding": EMBED_PROVIDER, "retrieval_mode": RETRIEVAL_MODE, "today": DEMO_TODAY,
               "services": {"retrieval": RETRIEVAL_URL or "in-process", "booking": BOOKING_URL or "in-process"}}
        if RETRIEVAL_URL:
            from .clients import _call
            out["kb"] = await _call(RETRIEVAL_URL, "GET", "/internal/kb")
        else:
            out["kb"] = await retrieval.stats()
        if BOOKING_URL:
            from .clients import _call
            out["audit"] = await _call(BOOKING_URL, "GET", "/internal/audit")
            out["refunds"] = await _call(BOOKING_URL, "GET", "/internal/refunds", params={"user_id": user})
        else:
            out["audit"] = await booking.audit_log()
            out["refunds"] = await booking.refunds_of(user)
        return jsonable_encoder(out)

    # ---- 後台：Indexed Docs、demo 題目、Markdown KB 與 Vector DB 對照、最近的 retrieval details
    @rt.get("/admin")
    async def admin_page():
        return FileResponse(STATIC_DIR / "admin.html")

    @rt.get("/api/admin/index")
    async def admin_index():
        from .clients import retrieval_client as R
        return jsonable_encoder(await R.index())

    @rt.get("/api/admin/questions")
    async def admin_questions():
        from . import demo_questions as D
        return {"cases": [{"query": q, "expected": e, "kind": k} for q, e, k in _cases()],
                "groups": [{**g, "cases": [{"query": q, "expected": e} for q, e in g["cases"]]} for g in D.GROUPS],
                "rewrite": [{"name": x["name"], "turns": [{"query": q, "expected": e} for q, e in x["turns"]]} for x in D.REWRITE]}

    @rt.post("/api/admin/compare")
    async def admin_compare(body: dict = Body(...)):
        from . import demo_questions as D
        from .clients import retrieval_client as R
        query = str(body.get("query", "")).strip()[:500]
        if not query:
            raise AppError(400, "bad_request", "query required")
        alias = bool(body.get("alias", True))
        known = {q: e for q, e, _ in _cases()} | {q: e for g in D.GROUPS for q, e in g["cases"]}
        expected = known.get(query)
        out = {"query": query, "expected": expected, "alias": alias, "results": {}}
        for mode in ("bm25", "vector", "hybrid"):
            r = await R.search(query=query, mode=mode, top_k=5, alias=alias)
            snip = {x["id"]: x["snippet"] for x in await R.sources([t["id"] for t in r["top"][:3]])}
            for t in r["top"]:
                t["snippet"] = snip.get(t["id"], "")[:220]
            cite = r["top"][0]["id"] if r["passed"] and r["top"] else None
            hit = D.hit(cite, expected)
            r.pop("top_doc", None)
            out["results"][mode] = {**r, "citation": cite, "hit": hit}
        return jsonable_encoder(out)

    @rt.post("/api/admin/rewrite")
    async def admin_rewrite(body: dict = Body(...)):
        """多輪 demo：同一個新 session 依序問，回傳每一句的改寫結果與檢索第一名。"""
        from . import demo_questions as D
        turns = [str(t)[:300] for t in (body.get("turns") or [])][:6]
        if not turns:
            raise AppError(400, "bad_request", "turns required")
        exp = {q: e for x in D.REWRITE for q, e in x["turns"]}
        mode = body.get("mode") if body.get("mode") in ("bm25", "vector", "hybrid") else None
        sid = "admin-rw-" + uuid.uuid4().hex[:8]
        rows = []
        for q in turns:
            res = await agent.handle(sid, "U1001", q, {"wiki": False, "mode": mode})
            t = res["trace"]
            ret = t.get("retrieval") or {}
            top = (ret.get("top") or [{}])[0].get("id")
            cite = top if ret.get("passed") else None
            rows.append({"input": q, "rewritten": t.get("rewritten"), "changed": bool(t.get("rewrite_changed")),
                         "top": top, "confidence": ret.get("confidence"), "citation": cite,
                         "expected": exp.get(q), "hit": D.hit(cite, exp.get(q)), "reply": res["reply"][:160]})
        return jsonable_encoder({"rows": rows})

    @rt.get("/api/admin/recent")
    async def admin_recent():
        return await agent.recent_turns()

    # ---- 知識庫管理（demo：直接改一份 Markdown → 事件 → ingestion → 新版本上線）
    @rt.get("/admin/kb/{name:path}")
    async def kb_get(name: str):
        _safe(name)
        text = ingest.read_object(name)
        if text is None:
            raise AppError(404, "not_found", name)
        return {"name": name, "text": text}

    @rt.put("/admin/kb/{name:path}")
    async def kb_put(name: str, request: Request):
        if not ALLOW_DEBUG:
            raise AppError(403, "forbidden", "admin disabled")
        _safe(name)
        text = (await request.body()).decode()[:200_000]
        ingest.write_object(name, text)
        from .config import KB_QUEUE
        if KB_QUEUE == "redis":
            await ingest.enqueue(name, "put")     # AWS：S3 → EventBridge → SQS 自己會發事件
        return {"name": name, "queued": True}

    @rt.post("/api/debug/reset")
    async def reset():
        if not ALLOW_DEBUG:
            raise AppError(403, "forbidden", "debug disabled")
        from . import db
        await db.seed(reset=True)
        return {"ok": True}

    return rt


def _cases() -> list[tuple]:
    try:
        from eval.cases import CASES
        return CASES
    except Exception:  # noqa: BLE001  image 裡沒有 eval/ 時，後台就不列題目
        return []


def _safe(name: str):
    if ".." in name or name.startswith("/") or not name.endswith(".md"):
        raise AppError(400, "bad_name", "only relative *.md names")


# ---------------- Retrieval Service（內部）----------------
def retrieval_router() -> APIRouter:
    from . import retrieval
    rt = APIRouter(prefix="/internal")

    @rt.post("/retrieve")
    async def retrieve(body: dict = Body(...), x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        keep = {"query", "hotel_id", "allow", "alias", "meta_filter", "mode", "top_k", "threshold"}
        return jsonable_encoder(await retrieval.search(**{k: v for k, v in body.items() if k in keep}))

    @rt.post("/wiki")
    async def wiki(body: dict = Body(...), x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await retrieval.match_wiki(body["query"], body.get("alias", True))

    @rt.post("/sources")
    async def sources(body: dict = Body(...), x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await retrieval.sources(body["ids"])

    @rt.get("/kb")
    async def kb(x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await retrieval.stats()

    @rt.get("/index")
    async def index_overview(x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return jsonable_encoder(await retrieval.index_overview())

    return rt


# ---------------- Booking / Refund Service（內部）----------------
def booking_router() -> APIRouter:
    from . import booking
    rt = APIRouter(prefix="/internal")

    @rt.get("/hotels")
    async def hotels(x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await booking.hotels()

    @rt.get("/bookings")
    async def bookings(user_id: str, x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await booking.list_bookings(user_id)

    @rt.get("/bookings/{booking_id}")
    async def get_booking(booking_id: str, x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        b = await booking.get_booking(booking_id)
        if not b:
            raise AppError(404, "not_found", booking_id)
        return b

    @rt.get("/bookings/{booking_id}/quote")
    async def quote(booking_id: str, x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await booking.quote(booking_id)

    @rt.post("/refunds/propose")
    async def propose(body: dict = Body(...), x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return jsonable_encoder(await booking.propose(body["user_id"], body["booking_id"],
                                                      bool(body.get("injection")), body.get("message", "")))

    @rt.post("/refunds/{refund_id}/confirm")
    async def confirm(refund_id: str, body: dict = Body(...), x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return jsonable_encoder(await booking.confirm(body["user_id"], refund_id))

    @rt.get("/refunds")
    async def refunds(user_id: str, x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await booking.refunds_of(user_id)

    @rt.post("/handoff")
    async def handoff(body: dict = Body(...), x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await booking.handoff(body["user_id"], body["reason"], body["summary"])

    @rt.post("/audit")
    async def audit(body: dict = Body(...), x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        await booking.audit(body.get("user_id"), body["event"], body["detail"])
        return {"ok": True}

    @rt.get("/audit")
    async def audit_log(x_internal_token: str | None = Header(None)):
        _internal(x_internal_token)
        return await booking.audit_log()

    return rt


def ingest_router() -> APIRouter:
    from . import ingest
    rt = APIRouter(prefix="/internal")

    @rt.get("/ingest/state")
    async def state():
        return ingest.STATE

    return rt


_ = json
