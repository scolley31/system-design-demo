"""Embedding provider。

  hash       字元 n-gram 雜湊到固定維度再 L2 正規化（離線、確定性、免下載模型）。
             它其實是「詞面相似度」，抓不到真正的語意（錢拿回來 ≈ 退款 這種），
             用來讓整條 pipeline 在沒有網路的環境也能跑；效果比真模型差，評估會看得出來。
  fastembed  BAAI/bge-small-zh-v1.5（512 維，中文；CPU 可跑；第一次會從 Hugging Face 下載模型，之後完全離線）
"""
import hashlib
import math

from .config import EMBED_DIM, EMBED_MODEL, EMBED_PROVIDER, FASTEMBED_CACHE_PATH
from .text import tokenize

_model = None


def _hash_vec(text: str) -> list[float]:
    v = [0.0] * EMBED_DIM
    toks = tokenize(text)
    # 單字 + bigram + 英文詞；雙重雜湊決定位置與正負號，降低碰撞偏差
    feats = toks + [c for c in text if "\u3400" <= c <= "\u9fff"]
    for f in feats:
        h = hashlib.blake2b(f.encode(), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % EMBED_DIM
        sign = 1.0 if h[4] & 1 else -1.0
        v[idx] += sign
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def embed(texts: list[str], kind: str = "passage") -> list[list[float]]:
    global _model
    if EMBED_PROVIDER == "hash":
        return [_hash_vec(t) for t in texts]
    if EMBED_PROVIDER == "fastembed":
        from fastembed import TextEmbedding
        if _model is None:
            _model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=FASTEMBED_CACHE_PATH)
        # bge 系列：查詢端加 instruction 前綴效果較好
        if kind == "query":
            texts = ["为这个句子生成表示以用于检索相关文章：" + t for t in texts]
        return [list(map(float, v)) for v in _model.embed(texts)]
    raise RuntimeError(f"unknown EMBED_PROVIDER={EMBED_PROVIDER!r}")


def signature() -> str:
    """知識庫的 embedding 是用哪個模型算的。換模型（向量空間不同）→ 必須全部重算。"""
    model = EMBED_MODEL if EMBED_PROVIDER != "hash" else "hash-ngram"
    return f"{EMBED_PROVIDER}:{model}:{EMBED_DIM}"


def to_pg(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
