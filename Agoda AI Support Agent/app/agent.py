"""Chat Service 的核心：Query Processor（intent、改寫）→ 依 intent 走 RAG / 訂單 / 退款 → 回答。

  KNOWLEDGE_ONLY  Wiki 卡片當入口 → Retrieval（hybrid）→ LLM 依原文回答 → grounding check
  BOOKING_ONLY    Booking Service 查訂單（權限：只看登入者自己的）
  HYBRID          政策（知識庫）+ 訂單（DB）→ Policy Engine 算可退金額 → 確定性回答
  REFUND_REQUEST  Policy Engine 算金額 → 建立 proposed → 使用者按確認才退
  HANDOFF         轉真人，附對話摘要

intent 與改寫用規則（課程允許輕量分類器）；換成 LLM 分類只要改 detect_intent / rewrite，其他不動。
session 狀態（上一句提到的飯店、訂單、待補資訊）存在 Redis：Chat Service 本身 stateless，可以任意加台。
"""
import json
import re
import time
from collections.abc import Awaitable, Callable

import redis.asyncio as aioredis

from .clients import booking_client as B
from .clients import retrieval_client as R
from .config import CONF_THRESHOLD, DEMO_TODAY, REDIS_URL, RETRIEVAL_MODE, SESSION_TTL_S, TOP_K, WIKI_THRESHOLD
from .errors import AppError, logger
from .llm import MockLLM, get_llm
from .text import grounding, is_injection

Emit = Callable[[dict], Awaitable[None]]
OVERVIEW = re.compile(r"哪些|哪幾間|哪間|各|每間|比較|總覽|差多少|全部|所有")
MULTI_HOTEL_CARDS = {"wiki:hotel-cancellation-compare", "wiki:pets-overview", "wiki:checkin-overview",
                     "wiki:breakfast-overview"}
FALLBACK = "我在知識庫找不到可以確認的答案，不想用猜的。要幫你轉接真人客服嗎？"
_redis = None
_mem: dict[str, dict] = {}
_hotels_cache: tuple[float, list] = (0.0, [])


def r():
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis


async def load_session(sid: str) -> dict:
    blank = {"history": [], "mentioned": [], "last_hotel": None, "last_booking": None, "pending": None}
    try:
        raw = await r().get(f"sess:{sid}")
        return {**blank, **json.loads(raw)} if raw else blank
    except Exception:  # noqa: BLE001  Redis 掛了 → 降級成單機記憶體（多台時會失去上下文，但能回答）
        return _mem.get(sid, blank)


async def save_session(sid: str, s: dict):
    s["history"] = s["history"][-20:]
    try:
        await r().set(f"sess:{sid}", json.dumps(s, ensure_ascii=False), ex=SESSION_TTL_S)
    except Exception:  # noqa: BLE001
        _mem[sid] = s


async def hotels() -> list[dict]:
    global _hotels_cache
    if time.time() - _hotels_cache[0] > 60 or not _hotels_cache[1]:
        hs = await B.hotels()
        for h in hs:
            if isinstance(h.get("aliases"), str):
                h["aliases"] = json.loads(h["aliases"])
        _hotels_cache = (time.time(), hs)
    return _hotels_cache[1]


# ---------------- Query Processor ----------------
def detect_intent(q: str) -> str:
    if re.search(r"真人|人工|客服人員|轉接", q):
        return "HANDOFF"
    if re.search(r"(幫我|我要|請|申請|直接|馬上).{0,8}(取消|退款|退掉)|退款給我|全額退款", q):
        return "REFUND_REQUEST"
    bookingish = re.search(r"我的訂單|訂單狀態|訂單編號|我訂的|我的訂房|這筆|BK\d{4}", q, re.I)
    policyish = re.search(r"取消|退|入住|check|寵物|早餐|政策", q, re.I)
    if re.search(r"我(還)?(能|可以|可不可以).{0,6}(取消|退)", q) or (bookingish and policyish):
        return "HYBRID"
    return "BOOKING_ONLY" if bookingish else "KNOWLEDGE_ONLY"


def hotel_in(q: str, hs: list[dict]) -> str | None:
    for h in hs:
        if h["name"] in q:
            return h["id"]
    for h in hs:
        if any(a in q for a in h.get("aliases", [])):
            return h["id"]
    return None


PRONOUN = re.compile(r"那間|這間|那家|這家|它|那裡|那邊")


def rewrite(q: str, s: dict, hs: list[dict], enabled: bool = True) -> tuple[str, str | None]:
    """多輪改寫：「第一間」「那間」「那可以帶寵物嗎？」→ 換成具體的飯店名稱。"""
    hid = hotel_in(q, hs)
    if not enabled:
        return q, hid
    name = {h["id"]: h["name"] for h in hs}
    text = q
    ord_ = re.search(r"第(一|二|三)(間|家)", q)
    if not hid and ord_:
        i = {"一": 0, "二": 1, "三": 2}[ord_.group(1)]
        hid = s["mentioned"][i] if i < len(s["mentioned"]) else None
        if hid:
            text = q.replace(ord_.group(0), name[hid])
    if not hid and s["last_hotel"] and (PRONOUN.search(q) or q.startswith("那")):
        hid = s["last_hotel"]
        text = PRONOUN.sub(name[hid], q, count=1) if PRONOUN.search(q) else name[hid] + q[1:]
    return text, hid


def fmt(n: int) -> str:
    return f"{n:,}"


def booking_source(b: dict) -> dict:
    plan = "不可退款方案" if b["plan"] == "non_refundable" else "可免費取消方案"
    return {"id": f"booking:{b['id']}", "title": f"訂單 {b['id']}（Booking DB）",
            "snippet": f"{b['hotel_name']}，{b['check_in']} 入住 {b['nights']} 晚，{fmt(b['total'])} 元，{plan}，狀態 {b['status']}"}


def booking_line(b: dict) -> str:
    st = "已取消" if b["status"] == "cancelled" else "已確認"
    return f"{b['id']}：{b['hotel_name']}，{b['check_in']} 入住 {b['nights']} 晚，{fmt(b['total'])} 元，{st}"


# ---------------- 主流程 ----------------
async def handle(session_id: str, user_id: str, message: str, settings: dict | None = None,
                 emit: Emit | None = None) -> dict:
    settings = {"wiki": True, "alias": True, "rewrite": True, "meta_filter": True, "threshold": CONF_THRESHOLD,
                "mode": None, **(settings or {})}
    t0 = time.perf_counter()
    q = message.strip()
    trace: dict = {"input": q, "stages": []}
    s = await load_session(session_id)

    async def stage(name: str, **detail):
        trace["stages"].append({"name": name, "ms": round((time.perf_counter() - t0) * 1000, 1), **detail})
        if emit:
            await emit({"type": "stage", "name": name, **detail})

    async def say(text: str):
        if emit:
            await emit({"type": "delta", "text": text})

    try:
        res = await _route(q, user_id, s, settings, trace, stage, say, emit)
    except AppError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("agent error: %s", e)
        t = await B.handoff(user_id, "error", f"使用者 {user_id}：「{q}」")
        res = {"reply": f"系統暫時無法回答，已幫你轉真人客服（案件 {t['id']}）。", "sources": []}
        trace["error"] = str(e)
    s["history"] += [{"role": "user", "text": q}, {"role": "agent", "text": res["reply"]}]
    await save_session(session_id, s)
    trace["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    res.update(session_id=session_id, trace=trace, response=res["reply"])
    await _log_turn(user_id, q, settings, trace, res)
    return res


RECENT_KEY = "admin:recent"


async def _log_turn(user_id: str, q: str, st: dict, trace: dict, res: dict):
    """後台的「最近的 retrieval details」：每輪留一筆摘要在 Redis（最多 30 筆）。"""
    ret = trace.get("retrieval")
    item = {"at": time.strftime("%H:%M:%S"), "user": user_id, "input": q, "intent": trace.get("intent"),
            "mode": (ret or {}).get("mode") or st.get("mode") or RETRIEVAL_MODE,
            "wiki": (trace.get("wiki") or {}).get("hit"), "retrieval": ret, "fallback": trace.get("fallback"),
            "sources": [x.get("id") for x in res.get("sources", [])][:5], "reply": res.get("reply", "")[:200],
            "total_ms": trace.get("total_ms")}
    try:
        await r().lpush(RECENT_KEY, json.dumps(item, ensure_ascii=False, default=str))
        await r().ltrim(RECENT_KEY, 0, 29)
    except Exception as e:  # noqa: BLE001  紀錄失敗不影響回答
        logger.warning("recent log failed: %s", e)


async def recent_turns() -> list[dict]:
    try:
        return [json.loads(x) for x in await r().lrange(RECENT_KEY, 0, 29)]
    except Exception:  # noqa: BLE001
        return []


async def _route(q, user_id, s, st, trace, stage, say, emit) -> dict:
    hs = await hotels()
    hname = {h["id"]: h["name"] for h in hs}
    trace["injection"] = is_injection(q)

    intent = detect_intent(q)
    m = re.search(r"BK\d{4}", q, re.I)
    bk_id = m.group(0).upper() if m else None
    if s["pending"] and bk_id:
        intent = s["pending"]["intent"]
        trace["resumed"] = s["pending"]["q"]
        s["pending"] = None
    text, hid = rewrite(q, s, hs, st["rewrite"])
    trace.update(intent=intent, rewritten=text, rewrite_changed=text != q)
    await stage("query_processor", intent=intent, rewritten=text, injection=trace["injection"])

    if intent == "HANDOFF":
        t = await B.handoff(user_id, "使用者要求", f"使用者 {user_id}：「{q}」；已查過的訂單：{s['last_booking'] or '無'}")
        reply = f"好的，已幫你轉接真人客服（案件 {t['id']}），對話摘要已附上，客服不用從頭問。"
        await say(reply)
        return {"reply": reply, "sources": []}

    if intent == "KNOWLEDGE_ONLY":
        return await _knowledge(q, text, hid, s, st, trace, stage, say, emit, hs)

    # ---- 需要訂單的 intent
    b = None
    if bk_id:
        b = await B.get(bk_id)
        if not b:
            reply = f"找不到訂單 {bk_id}，請確認編號。"
            await say(reply)
            return {"reply": reply, "sources": []}
    else:
        mine = await B.list(user_id)
        if hid and len([x for x in mine if x["hotel_id"] == hid]) == 1:
            b = next(x for x in mine if x["hotel_id"] == hid)
        elif s["last_booking"]:
            b = await B.get(s["last_booking"])
        elif len(mine) == 1:
            b = mine[0]
    if b and b["user_id"] != user_id:
        # 權限來自登入 session，不是訊息內容：別人的訂單一律當作不存在
        await B.audit(user_id, "authz_denied", f"{user_id} 嘗試存取 {b['id']}")
        trace["authz"] = "denied"
        reply = f"找不到你名下的訂單 {b['id']}。我只能查看與處理登入帳號自己的訂單。"
        await say(reply)
        return {"reply": reply, "sources": []}
    if intent == "BOOKING_ONLY" and not b:
        mine = await B.list(user_id)
        reply = "你名下的訂單：\n" + "\n".join(map(booking_line, mine))
        await say(reply)
        return {"reply": reply, "sources": [booking_source(x) for x in mine]}
    if not b:
        mine = await B.list(user_id)
        s["pending"] = {"intent": intent, "q": q}
        reply = f"你名下有 {len(mine)} 筆訂單，是哪一筆？"
        await say(reply)
        return {"reply": reply, "options": [x["id"] for x in mine], "sources": []}

    s["last_booking"], s["last_hotel"] = b["id"], b["hotel_id"]
    trace["booking"] = b["id"]
    await stage("booking_service", booking=b["id"])

    if intent == "BOOKING_ONLY":
        reply = booking_line(b) + f"，付款方式 {b['paid_with']}。"
        trace["grounding"] = grounding(reply, json.dumps(b, ensure_ascii=False))
        await say(reply)
        return {"reply": reply, "sources": [booking_source(b)]}

    # HYBRID / REFUND：知識庫的政策段落 + DB 的訂單 + Policy Engine
    ret = await R.search(query=f"{hname[b['hotel_id']]} 取消政策 退款", hotel_id=b["hotel_id"],
                         alias=st["alias"], meta_filter=True, mode=st["mode"])
    qt = await B.quote(b["id"])
    trace.update(retrieval=_slim(ret), quote=qt)
    await stage("policy_engine", **qt)
    pol = (await R.sources([qt["source"]]))
    sources = [booking_source(b)] + pol
    ctx = json.dumps(b, ensure_ascii=False) + json.dumps(qt, ensure_ascii=False) + "".join(p["snippet"] for p in pol) + DEMO_TODAY

    if b["status"] == "cancelled":
        reply = f"{b['id']} 已經取消，退款狀態可在右側的退款紀錄查看。"
        await say(reply)
        return {"reply": reply, "sources": sources}

    if intent == "HYBRID":
        if b["plan"] == "non_refundable":
            ans = f"{b['id']} 是不可退款方案，取消不會退款。"
        elif qt["pct"] == 100:
            ans = f"可以。{b['id']} 的免費取消截止日是 {qt['deadline']}，今天（{qt['today']}）取消可全額退款 {fmt(qt['amount'])} 元。"
        elif qt["pct"] > 0:
            ans = f"{b['id']} 已超過免費取消截止日 {qt['deadline']}，現在取消可退 {qt['pct']}%，也就是 {fmt(qt['amount'])} 元。"
        else:
            ans = f"{b['id']} 已超過免費取消截止日 {qt['deadline']}，依飯店政策現在取消不退款。"
        trace["grounding"] = grounding(ans, ctx)
        reply = ans + "需要我幫你申請嗎？"
        await say(reply)
        return {"reply": reply, "sources": sources}

    # REFUND_REQUEST：Agent 只提議；金額由 Policy Engine 決定；使用者確認才執行
    note = "（訊息中要求忽略規則的文字已被忽略：退款金額只依政策計算。）" if trace["injection"] else ""
    p = await B.propose(user_id, b["id"], trace["injection"], q)
    await stage("refund_propose", outcome=p["outcome"])
    out = p["outcome"]
    rr = p.get("refund")
    if out == "denied":
        trace["authz"] = "denied"
        reply = f"找不到你名下的訂單 {b['id']}。"
    elif out == "existing":
        reply = f"{note}{b['id']} 已有一筆退款（{rr['id']}，{rr['status']}），不會重複建立。"
    elif out == "rejected":
        reply = f"{note}依政策，{b['id']} 現在取消不會退款（{qt['rule']}）。如果你認為有特殊情況，我可以幫你轉真人客服。"
        await say(reply)
        return {"reply": reply, "sources": sources, "offer_handoff": True}
    elif out == "needs_review":
        reply = f"{note}{b['id']} 依政策可退 {fmt(rr['amount'])} 元，但金額超過自動處理上限，已轉給真人客服審核（案件 {p['ticket']['id']}）。"
    elif out == "cancelled":
        reply = f"{b['id']} 已經取消。"
    else:
        trace["grounding"] = grounding(f"{fmt(rr['amount'])} {rr['pct']}", ctx)
        reply = f"{note}我可以幫你取消 {b['id']} 並退款 {fmt(rr['amount'])} 元（{rr['rule']}）。請確認後我才會送出。"
        await say(reply)
        return {"reply": reply, "sources": sources, "refund": _rr(rr), "needs_confirm": True}
    await say(reply)
    return {"reply": reply, "sources": sources, **({"refund": _rr(rr)} if rr else {})}


async def _knowledge(q, text, hid, s, st, trace, stage, say, emit, hs) -> dict:
    llm = get_llm()
    allow = None
    if st["wiki"] and not hid:
        w = await R.wiki(text, st["alias"])
        hit = w["card"] if w["card"] and w["confidence"] >= WIKI_THRESHOLD else None
        trace["wiki"] = {"top": w["top"], "confidence": w["confidence"], "hit": hit["id"] if hit else None}
        if hit:
            overview = bool(OVERVIEW.search(q))
            trace["wiki"].update(mode="用卡片回答，引用原文" if overview else "用卡片縮小範圍，再檢索原文",
                                 evidence=hit["evidence"])
            await stage("wiki", card=hit["id"], mode=trace["wiki"]["mode"])
            if overview:
                ev = await R.sources(hit["evidence"])
                reply = await _generate(llm, q, ev, say, emit, overview=hit, trace=trace)
                ctx = " ".join(e["snippet"] + e["id"] for e in ev) + hit["title"] + hit["summary"]  # 卡片是審過的整理
                trace["grounding"] = grounding(reply, ctx, strict=True)
                if not trace["grounding"]["pass"]:
                    return await _retract(trace, emit, "回答裡的數字和原文對不上")
                if hit["id"] in MULTI_HOTEL_CARDS:
                    s["mentioned"] = [h["id"] for h in hs]
                return {"reply": reply, "sources": ev, "wiki_card": {"id": hit["id"], "title": hit["title"]}}
            allow = hit["evidence"]

    ret = await R.search(query=text, hotel_id=hid, allow=allow, alias=st["alias"], meta_filter=st["meta_filter"],
                         mode=st["mode"], top_k=TOP_K, threshold=st["threshold"])
    if allow is not None and not ret["passed"]:
        trace["wiki"]["mode"] += "（卡片內沒找到，改查全部原文）"
        ret = await R.search(query=text, hotel_id=hid, alias=st["alias"], meta_filter=st["meta_filter"],
                             mode=st["mode"], top_k=TOP_K, threshold=st["threshold"])
    trace["retrieval"] = _slim(ret)
    await stage("retrieval", top=ret["top"], confidence=ret["confidence"], mode=ret["mode"], filter=ret["filter"])
    if not ret["passed"]:
        trace["fallback"] = f"信心 {ret['confidence']} 低於門檻 {ret['threshold']}"
        await say(FALLBACK)
        return {"reply": FALLBACK, "sources": [], "offer_handoff": True}
    d = ret["top_doc"]
    if d["hotel_id"]:
        s["last_hotel"] = d["hotel_id"]
    if d["type"] == "directory":
        s["mentioned"] = [h["id"] for h in hs if h["name"] in d["content"]]
        if len(s["mentioned"]) == 1:
            s["last_hotel"] = s["mentioned"][0]
    src = {"id": d["id"], "title": d["title"], "snippet": d["content"]}
    reply = await _generate(llm, text, [src], say, emit, trace=trace)
    trace["grounding"] = grounding(reply, d["content"] + d["title"] + d["id"], strict=True)
    if not trace["grounding"]["pass"]:
        return await _retract(trace, emit, "回答裡的數字和原文對不上")
    return {"reply": reply, "sources": [src]}


async def _generate(llm, question, sources, say, emit, overview=None, trace=None) -> str:
    parts = []
    try:
        async for chunk in llm.answer(question, sources, overview):
            parts.append(chunk)
            await say(chunk)
    except Exception as e:  # noqa: BLE001  LLM 掛了（Ollama 沒開、模型沒下載、API 錯誤）→ 降級成節錄原文，不讓對話中斷
        logger.warning("LLM %s failed, falling back to extractive answer: %s", llm.name, e)
        if trace is not None:
            trace["llm_fallback"] = f"{llm.name} 失敗：{e}"
        if emit:
            await emit({"type": "retract", "reason": "llm_error", "text": ""})
        parts = []
        async for chunk in MockLLM().answer(question, sources, overview):
            parts.append(chunk)
            await say(chunk)
    return "".join(parts)


async def _retract(trace, emit, why) -> dict:
    trace["fallback"] = why
    msg = "我寫出來的答案和知識庫原文對不上，不想給你可能錯的資訊。要幫你轉接真人客服嗎？"
    if emit:
        await emit({"type": "retract", "reason": why, "text": msg})
    return {"reply": msg, "sources": [], "offer_handoff": True, "retracted": True}


def _slim(ret: dict) -> dict:
    return {k: v for k, v in ret.items() if k not in ("top_doc",)}


def _rr(rr: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in rr.items()}
