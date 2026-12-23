"""Retrieval Service：Hybrid search（BM25 + pgvector → RRF）+ metadata filter + LLM Wiki 卡片。

  BM25     記憶體內索引，從 kb_chunks 載入；kb:version（Redis）變了就重載。
           段落數到百萬級時換成 OpenSearch / Postgres FTS，介面不變。
  vector   pgvector：ORDER BY embedding <=> query（cosine），同樣套 metadata filter。
  RRF      score = Σ 1 / (k + rank)，k = 60；兩路的分數尺度不同，所以只用名次合併。
  信心     top 段落的 BM25 分數 ÷ 查詢詞 idf 總和：知識庫沒見過的詞會拉低信心 → 低於門檻就不回答（FM4）。
           vector 模式用 cosine 當信心（門檻另設）。
"""
import asyncio
import json
import math
import time

import redis.asyncio as aioredis

from . import db
from .config import CANDIDATES, CONF_THRESHOLD, REDIS_URL, RETRIEVAL_MODE, RRF_K, TOP_K, WIKI_THRESHOLD
from .embed import embed, to_pg
from .errors import logger
from .text import expand, tokenize

VEC_THRESHOLD = 0.35
_redis = None


def r():
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis


class BM25:
    def __init__(self, docs: list[list[str]], k1=1.2, b=0.75):
        self.docs, self.k1, self.b = docs, k1, b
        self.N = len(docs)
        self.avgdl = sum(map(len, docs)) / (self.N or 1)
        self.df: dict[str, int] = {}
        self.tf = []
        for t in docs:
            for w in set(t):
                self.df[w] = self.df.get(w, 0) + 1
            tf: dict[str, int] = {}
            for w in t:
                tf[w] = tf.get(w, 0) + 1
            self.tf.append(tf)

    def idf(self, w):
        df = self.df.get(w, 0)
        return math.log(1 + (self.N - df + 0.5) / (df + 0.5))

    def score(self, q: list[str], i: int) -> float:
        tf, dl, s = self.tf[i], len(self.docs[i]), 0.0
        for w in set(q):
            f = tf.get(w)
            if f:
                s += self.idf(w) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
        return s

    def max_weight(self, q: list[str]) -> float:
        return sum(self.idf(w) for w in set(q)) or 1.0


class Index:
    def __init__(self, chunks: list[dict], wiki: list[dict], version: str):
        self.chunks, self.wiki, self.version = chunks, wiki, version
        self.by_id = {c["id"]: c for c in chunks}
        # 標題算兩次（Week 5：heading 加權）
        self.bm25 = BM25([tokenize(c["title"] + " " + c["title"] + " " + c["content"]) for c in chunks])
        # Wiki 卡片只比對標題與 keywords：摘要裡順帶出現的詞（例如「付款方式」）不會把錯的卡片拉上來
        self.wbm25 = BM25([tokenize(w["title"] + " " + w["title"] + " " + w["keywords"]) for w in wiki])
        self.hotel_names = {}
        for c in chunks:
            if c["hotel_id"]:
                self.hotel_names[c["hotel_id"]] = c["path"][0]
        self.loaded_at = time.time()


_index: Index | None = None
_lock = asyncio.Lock()


async def _version() -> str:
    try:
        return str(await r().get("kb:version") or "0")
    except Exception:  # noqa: BLE001  Redis 掛了 → 每 30 秒重載一次
        return f"t{int(time.time() // 30)}"


async def get_index(force=False) -> Index:
    global _index
    v = await _version()
    if _index is not None and _index.version == v and not force:
        return _index
    async with _lock:
        if _index is None or _index.version != v or force:
            chunks = await db.fetch("SELECT id, doc, version, title, path, type, hotel_id, policy_type, content "
                                    "FROM kb_chunks ORDER BY id")
            wiki = await db.fetch("SELECT id, title, keywords, summary, evidence FROM kb_wiki ORDER BY id")
            for c in chunks:
                c["path"] = c["path"] if isinstance(c["path"], list) else json.loads(c["path"])
            for w in wiki:
                w["evidence"] = w["evidence"] if isinstance(w["evidence"], list) else json.loads(w["evidence"])
            _index = Index(chunks, wiki, v)
            logger.info("index loaded: %d chunks, %d wiki cards (kb:version %s)", len(chunks), len(wiki), v)
    return _index


def _allowed(c: dict, hotel_id: str | None, allow: list[str] | None) -> bool:
    if allow is not None and c["id"] not in allow:
        return False
    if hotel_id:
        # metadata filter：只看這間飯店的段落 + 通用政策（不看住宿目錄）
        return c["hotel_id"] == hotel_id if c["hotel_id"] else c["type"] != "directory"
    return True


async def _vector(qvec: str, hotel_id, allow, limit) -> list[tuple[str, float]]:
    where, args = [], [qvec]
    if hotel_id:
        where.append("(hotel_id = %s OR (hotel_id IS NULL AND type <> 'directory'))")
        args.append(hotel_id)
    if allow is not None:
        where.append("id = ANY(%s)")
        args.append(allow)
    sql = ("SELECT id, 1 - (embedding <=> %s::vector) AS sim FROM kb_chunks"
           + (" WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY embedding <=> %s::vector LIMIT %s")
    rows = await db.fetch(sql, *args, qvec, limit)
    return [(x["id"], float(x["sim"])) for x in rows]


async def search(query: str, hotel_id: str | None = None, allow: list[str] | None = None,
                 alias: bool = True, meta_filter: bool = True, mode: str | None = None,
                 top_k: int = TOP_K, threshold: float = CONF_THRESHOLD) -> dict:
    t0 = time.perf_counter()
    idx = await get_index()
    mode = mode or RETRIEVAL_MODE
    hid = hotel_id if meta_filter else None
    # 有 metadata filter 時飯店已經選定 → 從查詢拿掉飯店名稱（不然那間飯店的每一段都一樣符合名稱）
    q0 = query.replace(idx.hotel_names.get(hid, "\0"), " ") if hid else query
    expanded = expand(q0, alias)
    qt = tokenize(expanded)
    cands = [i for i, c in enumerate(idx.chunks) if _allowed(c, hid, allow)]

    bm = sorted(((idx.bm25.score(qt, i), i) for i in cands), reverse=True)
    bm = [(s, i) for s, i in bm if s > 0][:CANDIDATES]
    bm_rank = {idx.chunks[i]["id"]: n + 1 for n, (_, i) in enumerate(bm)}
    bm_score = {idx.chunks[i]["id"]: s for s, i in bm}
    maxw = idx.bm25.max_weight(qt)

    vec_rank, vec_sim = {}, {}
    if mode in ("hybrid", "vector") and cands:
        qv = to_pg((await asyncio.to_thread(embed, [expanded], "query"))[0])
        for n, (cid, sim) in enumerate(await _vector(qv, hid, allow, CANDIDATES)):
            vec_rank[cid], vec_sim[cid] = n + 1, sim

    if mode == "bm25":
        fused = {cid: bm_score[cid] for cid in bm_rank}
    elif mode == "vector":
        fused = dict(vec_sim)
    else:
        fused = {}
        for ranks in (bm_rank, vec_rank):
            for cid, rk in ranks.items():
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rk)
    order = sorted(fused, key=lambda c: -fused[c])
    top_id = order[0] if order else None
    if mode == "vector":
        confidence = vec_sim.get(top_id, 0.0)
        thr = VEC_THRESHOLD
    else:
        # 信心看 BM25：融合後的第一名若完全沒有關鍵字命中 → 信心 0
        confidence = bm_score.get(top_id, 0.0) / maxw
        thr = threshold
    top = [{"id": cid, "title": idx.by_id[cid]["title"], "score": round(fused[cid], 4),
            "bm25_rank": bm_rank.get(cid), "vector_rank": vec_rank.get(cid),
            "bm25": round(bm_score.get(cid, 0.0), 2), "cosine": round(vec_sim[cid], 3) if cid in vec_sim else None}
           for cid in order[:top_k]]
    return {
        "mode": mode, "expanded": expanded, "tokens": qt,
        "filter": (f"只看 Wiki 卡片的 {len(allow)} 段原文" if allow is not None
                   else f"hotel_id = {hid}" if hid else "無"),
        "top": top, "top_doc": idx.by_id[top_id] if top_id else None,
        "confidence": round(confidence, 2), "threshold": thr, "passed": bool(top_id) and confidence >= thr,
        "ms": round((time.perf_counter() - t0) * 1000, 1), "kb_version": idx.version,
    }


async def match_wiki(query: str, alias: bool = True, threshold: float = WIKI_THRESHOLD) -> dict:
    idx = await get_index()
    if not idx.wiki:
        return {"card": None, "confidence": 0, "top": [], "hit": False}
    qt = list(dict.fromkeys(tokenize(expand(query, alias))))
    rows = sorted(((idx.wbm25.score(qt, i), i) for i in range(len(idx.wiki))), reverse=True)
    best_s, best_i = rows[0]
    conf = round(best_s / idx.wbm25.max_weight(qt), 2)
    card = idx.wiki[best_i] if best_s > 0 else None
    return {"card": card, "confidence": conf, "hit": bool(card) and conf >= threshold,
            "top": [{"id": idx.wiki[i]["id"], "title": idx.wiki[i]["title"], "score": round(s, 2)} for s, i in rows[:3]]}


async def sources(ids: list[str]) -> list[dict]:
    idx = await get_index()
    return [{"id": i, "title": idx.by_id[i]["title"], "snippet": idx.by_id[i]["content"]} for i in ids if i in idx.by_id]


async def hotel_names() -> dict:
    return dict((await get_index()).hotel_names)


async def index_overview() -> dict:
    """後台用：每份文件切成哪些段落（citation id），以及 Wiki 卡片。"""
    idx = await get_index()
    docs = {d["name"]: d for d in await db.fetch("SELECT name, version, sections, updated_at FROM kb_documents ORDER BY name")}
    by_doc: dict[str, list] = {}
    for c in idx.chunks:
        by_doc.setdefault(c["doc"], []).append({"id": c["id"], "title": c["title"], "path": c["path"], "type": c["type"],
                                               "hotel_id": c["hotel_id"], "chars": len(c["content"])})
    out = []
    for name, secs in sorted(by_doc.items()):
        d = docs.get(name) or {}
        out.append({"name": name, "version": d.get("version"), "sections": secs,
                    "updated_at": d["updated_at"].isoformat() if d.get("updated_at") else None})
    return {"kb_version": idx.version, "documents": out,
            "wiki": [{"id": w["id"], "title": w["title"], "evidence": len(w["evidence"])} for w in idx.wiki]}


async def stats() -> dict:
    idx = await get_index()
    docs = await db.fetch("SELECT name, version, sections, updated_at FROM kb_documents ORDER BY name")
    meta = await db.fetchone("SELECT value FROM kb_meta WHERE key = 'embedding'")
    return {"kb_version": idx.version, "chunks": len(idx.chunks), "wiki_cards": len(idx.wiki),
            "embedding": meta["value"] if meta else None,
            "documents": [{**d, "updated_at": d["updated_at"].isoformat()} for d in docs]}
