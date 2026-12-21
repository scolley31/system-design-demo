"""設定（全部來自環境變數；compose / AWS 用同一套 code path）。"""
import os
from pathlib import Path


def _int(k, d):
    return int(os.getenv(k, d))


def _float(k, d):
    return float(os.getenv(k, d))


def _bool(k, d="0"):
    return os.getenv(k, d).lower() in ("1", "true", "yes", "on")


ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"

# api       Chat Service（WebSocket / POST /v1/chat）+ Query Processor（intent、rewrite）+ 前端
# retrieval Retrieval Service（Hybrid：BM25 + pgvector → RRF；LLM Wiki 卡片）
# booking   Booking / Refund Service（Policy Engine、propose → confirm、idempotency、audit）
# ingest    Ingestion worker（S3 事件 / Redis Stream → 切段 → embedding → write-then-delete）
# all       本機開發：全部角色同一個 process
ROLE = os.getenv("ROLE", "all")
NODE_ID = os.getenv("NODE_ID", ROLE)
PORT = _int("PORT", 8090)

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/agent")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# 服務之間的呼叫：沒設 URL → 同一個 process 直接呼叫（ROLE=all / 測試）
RETRIEVAL_URL = os.getenv("RETRIEVAL_URL", "")
BOOKING_URL = os.getenv("BOOKING_URL", "")
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "dev-internal-token")

# ---- 知識庫來源與事件
KB_STORE = os.getenv("KB_STORE", "fs")                     # fs（本地資料夾）| s3（MinIO / AWS S3）
KB_DIR = Path(os.getenv("KB_DIR", str(ROOT / "kb")))
KB_BUCKET = os.getenv("KB_BUCKET", "agoda-kb")
S3_ENDPOINT = os.getenv("S3_ENDPOINT") or None
KB_QUEUE = os.getenv("KB_QUEUE", "redis")                  # redis（Redis Stream）| sqs（S3 → EventBridge → SQS）
KB_STREAM = os.getenv("KB_STREAM", "kb-events")
SQS_QUEUE_URL = os.getenv("SQS_QUEUE_URL", "")
AWS_REGION = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "ap-northeast-1"))

# ---- Embedding
EMBED_PROVIDER = os.getenv("EMBED_PROVIDER", "hash")       # hash（離線、確定性）| fastembed（BAAI/bge-small-zh-v1.5）
EMBED_MODEL = os.getenv("EMBED_MODEL", "BAAI/bge-small-zh-v1.5")
EMBED_DIM = _int("EMBED_DIM", 512)                         # 要跟 schema 的 vector(N) 一致；bge-small-zh = 512
FASTEMBED_CACHE_PATH = os.getenv("FASTEMBED_CACHE_PATH") or None   # 模型檔放哪（compose：共用 volume，只下載一次）

# ---- LLM（只負責把檢索到的原文寫成回答；金額、日期、退款永遠由程式決定）
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "mock")           # mock（不需 key，抽取式）| ollama（本機模型）| anthropic
LLM_MODEL = os.getenv("LLM_MODEL", "claude-opus-5-5")
LLM_EFFORT = os.getenv("LLM_EFFORT", "low")                # 客服短回答：low 就夠，延遲低
LLM_MAX_TOKENS = _int("LLM_MAX_TOKENS", 2048)
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")   # compose 內連 Mac 本機：http://host.docker.internal:11434
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")          # 中文好、M 系列 Mac 跑得動；記憶體小可用 qwen2.5:3b

# ---- 檢索
RETRIEVAL_MODE = os.getenv("RETRIEVAL_MODE", "hybrid")     # hybrid | bm25 | vector
TOP_K = _int("TOP_K", 3)
CANDIDATES = _int("CANDIDATES", 20)                        # 每一路各取幾個候選再做 RRF
RRF_K = _int("RRF_K", 60)
CONF_THRESHOLD = _float("CONF_THRESHOLD", 0.25)            # 低於這個信心 → 不回答，提議轉真人（FM4）
WIKI_THRESHOLD = _float("WIKI_THRESHOLD", 0.3)

# ---- 退款
DEMO_TODAY = os.getenv("DEMO_TODAY", "2026-12-23")         # 固定「今天」，demo 結果可重現；正式版用真實日期
REVIEW_ABOVE = _int("REVIEW_ABOVE", 20000)                 # 超過這個金額 → 人工審核
PROPOSAL_TTL_S = _int("PROPOSAL_TTL_S", 600)

SESSION_TTL_S = _int("SESSION_TTL_S", 1800)
ALLOW_DEBUG = _bool("ALLOW_DEBUG", "1")                    # UI 的設定開關（關 Wiki / alias…）；正式版關掉
DEMO_USERS = os.getenv("DEMO_USERS", "U1001,U2002").split(",")
