"""設定（全部來自環境變數；compose / AWS 用同一套 code path）。"""
import os


def _int(k, d):
    return int(os.getenv(k, d))


def _float(k, d):
    return float(os.getenv(k, d))


def _bool(k, d="0"):
    return os.getenv(k, d).lower() in ("1", "true", "yes", "on")


ROLE = os.getenv("ROLE", "all")                # api | trigger | worker | all（all = 本機開發：三個角色同一個 process）
NODE_ID = os.getenv("NODE_ID", ROLE)
PORT = _int("PORT", 8071)

# ---- metadata（DynamoDB；compose 連 DynamoDB Local）
DYNAMO_TABLE_PREFIX = os.getenv("DYNAMO_TABLE_PREFIX", "tube-local-")
DYNAMO_ENDPOINT = os.getenv("DYNAMO_ENDPOINT")             # 有設 → DynamoDB Local；未設 → AWS
AWS_REGION = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1"))

# ---- 物件儲存（S3 / MinIO）
S3_ENDPOINT = os.getenv("S3_ENDPOINT")                     # 服務端連線用（compose：http://minio:9000）
S3_PUBLIC_ENDPOINT = os.getenv("S3_PUBLIC_ENDPOINT", S3_ENDPOINT or "")  # presigned URL 的 host（瀏覽器直傳；簽章含 host）
RAW_BUCKET = os.getenv("RAW_BUCKET", "tube-raw")           # 原始上傳
MEDIA_BUCKET = os.getenv("MEDIA_BUCKET", "tube-media")     # 轉碼後的 HLS / 縮圖（經 CDN 對外）+ 中間產物 work/
CDN_BASE = os.getenv("CDN_BASE", "/v")                     # 播放器拿 manifest / segment 的前綴（nginx proxy_cache / CloudFront）
PRESIGN_TTL_S = _int("PRESIGN_TTL_S", 3600)

# ---- 上傳
PART_SIZE_MB = _int("PART_SIZE_MB", 8)                     # S3 multipart：每個 part ≥ 5MB（最後一個除外），最多 10,000 個
MAX_UPLOAD_GB = _int("MAX_UPLOAD_GB", 50)                  # PDF：單支影片可達數十 GB

# ---- cache（Redis）
REDIS_URL = os.getenv("REDIS_URL")                         # 未設 → 不快取（仍可運作）
CACHE_TTL_S = _int("CACHE_TTL_S", 60)
VIEW_FLUSH_S = _float("VIEW_FLUSH_S", 5)

# ---- Temporal
TEMPORAL_ADDRESS = os.getenv("TEMPORAL_ADDRESS", "localhost:7233")
TEMPORAL_NAMESPACE = os.getenv("TEMPORAL_NAMESPACE", "default")
TASK_QUEUE = os.getenv("TASK_QUEUE", "video-processing")
TEMPORAL_UI_URL = os.getenv("TEMPORAL_UI_URL", "")         # demo 頁的「在 Temporal UI 看這個 workflow」連結
MAX_CONCURRENT_ACTIVITIES = _int("MAX_CONCURRENT_ACTIVITIES", max(2, (os.cpu_count() or 2)))

# ---- 轉碼
SEGMENT_SECONDS = _int("SEGMENT_SECONDS", 4)               # 每個平行轉碼任務 / HLS segment 的長度
GOP_SECONDS = _int("GOP_SECONDS", 2)                       # keyframe 間隔（segment 一定從 keyframe 開始）
X264_PRESET = os.getenv("X264_PRESET", "veryfast")
DEBUG_OVERLAY = _bool("DEBUG_OVERLAY", "1")                # 把畫質名稱燒進畫面（看得出 ABR 切換）
AUDIO_BITRATE_K = _int("AUDIO_BITRATE_K", 128)
WORK_DIR = os.getenv("WORK_DIR", "/tmp/tube-work")

# ---- 觸發（物件儲存事件）
TRIGGER_TOKEN = os.getenv("TRIGGER_TOKEN", "dev-token")    # MinIO webhook 的 Authorization（Bearer）
SQS_QUEUE_URL = os.getenv("SQS_QUEUE_URL")                 # AWS：S3 → EventBridge → SQS；有設 → trigger 長輪詢 SQS

# ---- 其他
WORKER_URLS = [u for u in os.getenv("WORKER_URLS", "").split(",") if u]   # api 的系統面板 / kill 按鈕用
ALLOW_DEBUG = _bool("ALLOW_DEBUG", "1" if ROLE == "all" else "0")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

# 畫質梯（高度, 視訊位元率 kbps, H.264 level）：只產生 ≤ 原片高度的畫質
LADDER = [
    ("240p", 240, 400, "3.0"),
    ("360p", 360, 800, "3.0"),
    ("480p", 480, 1400, "3.1"),
    ("720p", 720, 2800, "3.1"),
    ("1080p", 1080, 5000, "4.0"),
]


def public_meta() -> dict:
    return {
        "role": ROLE, "node_id": NODE_ID, "segment_seconds": SEGMENT_SECONDS, "part_size_mb": PART_SIZE_MB,
        "max_upload_gb": MAX_UPLOAD_GB, "cdn_base": CDN_BASE, "task_queue": TASK_QUEUE,
        "temporal_ui_url": TEMPORAL_UI_URL, "cache": "redis" if REDIS_URL else "none",
        "ladder": [r[0] for r in LADDER], "allow_debug": ALLOW_DEBUG, "debug_overlay": DEBUG_OVERLAY,
    }
