"""集中讀取環境變數（全部 env-gated；本機不設 → 單 process dev 模式）。

角色（同一個 image，靠 ROLE 分流）：
- all      單 process：gateway + doc server + viewer 同在一個 uvicorn（SQLite + 記憶體 registry + 記憶體 bus）
- gateway  API Gateway + Metadata Service：REST 建立/列出文件；/ws 依 consistent hashing 找 owner 並代理 WebSocket
- doc      Document Service（edit cluster）：文件 owner，OT 定序 + 持久化 + 廣播 + 游標 + snapshot
- viewer   Document Service（viewer cluster）：消費 Kafka，SSE 推給唯讀使用者
- gc       離線 GC worker：刪掉 snapshot 之前、超過保留量的舊 ops
"""
import os


def _bool(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes")


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


ROLE = os.getenv("ROLE", "all")
NODE_ID = os.getenv("NODE_ID", "dev")
PORT = _int("PORT", 8050)
ADVERTISE_WS = os.getenv("ADVERTISE_WS", f"ws://127.0.0.1:{PORT}/internal/ws")    # doc server：給 gateway 代理連線
ADVERTISE_HTTP = os.getenv("ADVERTISE_HTTP", f"http://127.0.0.1:{PORT}")
PUBLIC_PATH = os.getenv("PUBLIC_PATH", "")   # viewer：瀏覽器經 nginx 連的前綴（compose：/viewer/viewer-1）

# --- service registry ---
ETCD_URL = os.getenv("ETCD_URL")             # 有設 → etcd；未設 → 本節點就是唯一節點
ETCD_PREFIX = os.getenv("ETCD_PREFIX", "/gdocs/")
LEASE_TTL_S = _int("LEASE_TTL_S", 5)
RING_VNODES = _int("RING_VNODES", 100)       # consistent hashing：每台 doc server 的虛擬節點數

# --- 儲存 ---
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./gdocs.db")
CASSANDRA_HOSTS = os.getenv("CASSANDRA_HOSTS")        # 有設 → Cassandra（逗號分隔）；未設 → SQLite
CASSANDRA_PORT = _int("CASSANDRA_PORT", 9042)
CASSANDRA_KEYSPACE = os.getenv("CASSANDRA_KEYSPACE", "gdocs")
CASSANDRA_DC = os.getenv("CASSANDRA_DC", "datacenter1")
CASSANDRA_RF = _int("CASSANDRA_RF", 1)

# --- event queue（viewer mode）---
KAFKA_BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP")         # 有設 → Kafka API（Redpanda / MSK）；未設 → 行程內 bus
KAFKA_TOPIC = os.getenv("KAFKA_TOPIC", "doc-ops")

# --- OT / snapshot / GC ---
SNAPSHOT_EVERY = _int("SNAPSHOT_EVERY", 50)            # 每 N 個 op 寫一次 snapshot（PDF 建議 2k–10k；demo 調小看得到）
HISTORY_KEEP = _int("HISTORY_KEEP", 500)               # owner 記憶體保留多少個最近的 op（給 base 較舊的 client transform）
RETAIN_OPS = _int("RETAIN_OPS", 200)                   # GC：snapshot 之前保留多少個 op（版本歷史 / 慢 client 重連）
GC_INTERVAL_S = _float("GC_INTERVAL_S", 30.0)
CURSOR_THROTTLE_MS = _int("CURSOR_THROTTLE_MS", 100)   # PDF：每 100ms 回報一次游標
MAX_EDITORS = _int("MAX_EDITORS", 100)                 # PDF：單一文件最多 100 人同時編輯
MAX_DOC_CHARS = _int("MAX_DOC_CHARS", 200_000)

ALLOW_DEBUG = _bool("ALLOW_DEBUG", "1" if ROLE == "all" else "0")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def store_backend() -> str:
    return "cassandra" if CASSANDRA_HOSTS else "sqlite"


def public_meta() -> dict:
    return {
        "role": ROLE, "node_id": NODE_ID, "mode": "single" if ROLE == "all" else "cluster",
        "store_backend": store_backend(), "registry_backend": "etcd" if ETCD_URL else "memory",
        "queue_backend": "kafka" if KAFKA_BOOTSTRAP else "memory",
        "snapshot_every": SNAPSHOT_EVERY, "retain_ops": RETAIN_OPS, "max_editors": MAX_EDITORS,
        "ring_vnodes": RING_VNODES, "lease_ttl_s": LEASE_TTL_S, "allow_debug": ALLOW_DEBUG,
    }
