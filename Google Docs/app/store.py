"""持久層（env-gated 工廠，比照 sibling demo）。

技術選型定案：**Cassandra**（PDF：operation store 寫入吞吐極高，doc_id 當 partition key）。metadata 也放同一個
cluster 的另一組表（PDF 說 SQL / NoSQL 都可；不再多養一套 DB）。dev 模式 SQLite。

表（Cassandra query-first 建模）：
  docs          doc_id                              | title, created_by, created_at   （Metadata Store）
  docs_by_user  (user_id), created_at DESC, doc_id  | title                          （「我的文件」清單）
  ops           (doc_id), server_seq                | client_id, client_seq, user_id, op, ts  （Operation Store）
  snapshots     (doc_id), seq DESC                  | text, client_seqs              （compaction 結果）

PDF 用 ts 當 sorting key；這裡用 server_seq（owner 指派的連續序號）：
  - 時鐘不可靠、ts 也不唯一；server_seq 才是 OT 的「全序」
  - `INSERT ... IF NOT EXISTS`（Cassandra LWT / Paxos）讓同一個 (doc_id, server_seq) 只能被寫入一次 →
    ring 收斂的空窗裡兩台都以為自己是 owner 時，只有一台寫得進去（fencing）

所有方法都是同步的；呼叫端用 run_db() 丟到專用 thread pool。
"""
import asyncio
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .config import (CASSANDRA_DC, CASSANDRA_HOSTS, CASSANDRA_KEYSPACE, CASSANDRA_PORT, CASSANDRA_RF,
                     DATABASE_URL)

_executor = ThreadPoolExecutor(max_workers=32, thread_name_prefix="db")


async def run_db(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_executor, lambda: fn(*args))


class SeqConflict(Exception):
    """這個 (doc_id, server_seq) 已經被寫過（另一個 owner）→ 本節點對這份文件的狀態已過期。"""


class Duplicate(Exception):
    """同一個 (client_id, client_seq) 已經寫過（重送）。"""

    def __init__(self, seq):
        super().__init__(seq)
        self.seq = seq


def now_ms() -> int:
    return int(time.time() * 1000)


def _op_row(r: dict) -> dict:
    op = r["op"]
    return {"seq": int(r["seq"]), "client_id": r.get("client_id"), "client_seq": int(r.get("client_seq") or 0),
            "user_id": r.get("user_id"), "op": json.loads(op) if isinstance(op, str) else op,
            "ts": int(r.get("ts") or 0)}


# ---------------------------------------------------------------- SQLite（dev）
class SqlStore:
    backend = "sqlite"

    def __init__(self, url: str):
        self._path = url.removeprefix("sqlite:///")
        self._local = threading.local()
        self._conn().executescript("""
        CREATE TABLE IF NOT EXISTS docs (doc_id TEXT PRIMARY KEY, title TEXT, created_by TEXT, created_at INTEGER);
        CREATE TABLE IF NOT EXISTS ops (doc_id TEXT, seq INTEGER, client_id TEXT, client_seq INTEGER, user_id TEXT,
            op TEXT, ts INTEGER, PRIMARY KEY (doc_id, seq));
        CREATE TABLE IF NOT EXISTS snapshots (doc_id TEXT, seq INTEGER, text TEXT, client_seqs TEXT, created_at INTEGER,
            PRIMARY KEY (doc_id, seq));
        """)

    def _conn(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self._path, timeout=30, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            c.row_factory = sqlite3.Row
            self._local.c = c
        return c

    def create_doc(self, doc_id, title, user_id):
        self._conn().execute("INSERT INTO docs VALUES (?,?,?,?)", (doc_id, title, user_id, now_ms()))

    def get_doc(self, doc_id):
        r = self._conn().execute("SELECT * FROM docs WHERE doc_id=?", (doc_id,)).fetchone()
        return dict(r) if r else None

    def list_docs(self, user_id, limit=50):
        return [dict(r) for r in self._conn().execute(
            "SELECT * FROM docs WHERE created_by=? ORDER BY created_at DESC LIMIT ?", (user_id, limit))]

    def recent_docs(self, limit=20):
        return [dict(r) for r in self._conn().execute("SELECT * FROM docs ORDER BY created_at DESC LIMIT ?", (limit,))]

    def all_doc_ids(self):
        return [r[0] for r in self._conn().execute("SELECT doc_id FROM docs")]

    def append_op(self, doc_id, seq, client_id, client_seq, user_id, op):
        c = self._conn()
        try:
            c.execute("INSERT INTO ops VALUES (?,?,?,?,?,?,?)",
                      (doc_id, seq, client_id, client_seq, user_id, json.dumps(op, ensure_ascii=False), now_ms()))
        except sqlite3.IntegrityError:
            r = c.execute("SELECT client_id, client_seq FROM ops WHERE doc_id=? AND seq=?", (doc_id, seq)).fetchone()
            if r and r[0] == client_id and r[1] == client_seq:
                raise Duplicate(seq)
            raise SeqConflict(f"{doc_id}#{seq}")

    def ops_after(self, doc_id, after_seq, limit=100_000):
        return [_op_row(dict(r)) for r in self._conn().execute(
            "SELECT * FROM ops WHERE doc_id=? AND seq>? ORDER BY seq LIMIT ?", (doc_id, after_seq, limit))]

    def op_stats(self, doc_id):
        r = self._conn().execute("SELECT COUNT(*), MIN(seq), MAX(seq) FROM ops WHERE doc_id=?", (doc_id,)).fetchone()
        return {"count": r[0], "min_seq": r[1], "max_seq": r[2]}

    def latest_snapshot(self, doc_id):
        r = self._conn().execute("SELECT * FROM snapshots WHERE doc_id=? ORDER BY seq DESC LIMIT 1", (doc_id,)).fetchone()
        return {"seq": r["seq"], "text": r["text"], "client_seqs": json.loads(r["client_seqs"] or "{}")} if r else None

    def save_snapshot(self, doc_id, seq, text, client_seqs):
        self._conn().execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?,?)",
                             (doc_id, seq, text, json.dumps(client_seqs), now_ms()))

    def snapshot_seqs(self, doc_id):
        return [r[0] for r in self._conn().execute("SELECT seq FROM snapshots WHERE doc_id=? ORDER BY seq DESC", (doc_id,))]

    def delete_ops_upto(self, doc_id, seq):
        return self._conn().execute("DELETE FROM ops WHERE doc_id=? AND seq<=?", (doc_id, seq)).rowcount

    def delete_snapshots_before(self, doc_id, seq):
        return self._conn().execute("DELETE FROM snapshots WHERE doc_id=? AND seq<?", (doc_id, seq)).rowcount


# ---------------------------------------------------------------- Cassandra
SCHEMA = [
    "CREATE KEYSPACE IF NOT EXISTS {ks} WITH replication = {{'class': 'SimpleStrategy', 'replication_factor': {rf}}}",
    "CREATE TABLE IF NOT EXISTS {ks}.docs (doc_id text PRIMARY KEY, title text, created_by text, created_at timestamp)",
    "CREATE TABLE IF NOT EXISTS {ks}.docs_by_user (user_id text, created_at timestamp, doc_id text, title text, "
    "PRIMARY KEY ((user_id), created_at, doc_id)) WITH CLUSTERING ORDER BY (created_at DESC, doc_id ASC)",
    "CREATE TABLE IF NOT EXISTS {ks}.ops (doc_id text, seq bigint, client_id text, client_seq int, user_id text, "
    "op text, ts timestamp, PRIMARY KEY ((doc_id), seq))",
    "CREATE TABLE IF NOT EXISTS {ks}.snapshots (doc_id text, seq bigint, text text, client_seqs text, "
    "created_at timestamp, PRIMARY KEY ((doc_id), seq)) WITH CLUSTERING ORDER BY (seq DESC)",
]


class CassandraStore:
    backend = "cassandra"

    def __init__(self, hosts: str, keyspace: str):
        from cassandra.cluster import Cluster  # 延遲匯入
        from cassandra.policies import DCAwareRoundRobinPolicy
        self.ks = keyspace
        self._cluster = Cluster(hosts.split(","), port=CASSANDRA_PORT, protocol_version=5,
                                load_balancing_policy=DCAwareRoundRobinPolicy(local_dc=CASSANDRA_DC))
        self._s = None
        self._ps = {}

    def connect(self, create_schema=False):
        from cassandra import ConsistencyLevel
        from cassandra.query import dict_factory
        self._s = self._cluster.connect()
        self._s.row_factory = dict_factory
        self._s.default_consistency_level = ConsistencyLevel.LOCAL_QUORUM
        if create_schema:
            for stmt in SCHEMA:
                self._s.execute(stmt.format(ks=self.ks, rf=CASSANDRA_RF), timeout=60)
        self._s.set_keyspace(self.ks)
        q = {
            "ins_doc": "INSERT INTO docs (doc_id, title, created_by, created_at) VALUES (?, ?, ?, ?)",
            "ins_doc_user": "INSERT INTO docs_by_user (user_id, created_at, doc_id, title) VALUES (?, ?, ?, ?)",
            "get_doc": "SELECT * FROM docs WHERE doc_id = ?",
            "list_docs": "SELECT * FROM docs_by_user WHERE user_id = ? LIMIT ?",
            "ins_op": "INSERT INTO ops (doc_id, seq, client_id, client_seq, user_id, op, ts) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?) IF NOT EXISTS",
            "ops_after": "SELECT * FROM ops WHERE doc_id = ? AND seq > ? LIMIT ?",
            "op_stats": "SELECT COUNT(*) AS n, MIN(seq) AS lo, MAX(seq) AS hi FROM ops WHERE doc_id = ?",
            "snap_latest": "SELECT * FROM snapshots WHERE doc_id = ? LIMIT 1",
            "snap_ins": "INSERT INTO snapshots (doc_id, seq, text, client_seqs, created_at) VALUES (?, ?, ?, ?, ?)",
            "snap_seqs": "SELECT seq FROM snapshots WHERE doc_id = ?",
            "del_ops": "DELETE FROM ops WHERE doc_id = ? AND seq <= ?",
            "del_snaps": "DELETE FROM snapshots WHERE doc_id = ? AND seq < ?",
            "all_docs": "SELECT doc_id FROM docs",
            "recent_docs": "SELECT * FROM docs LIMIT ?",
        }
        self._ps = {k: self._s.prepare(v) for k, v in q.items()}
        from cassandra import ConsistencyLevel as CL
        self._ps["ins_op"].serial_consistency_level = CL.LOCAL_SERIAL
        return self

    def _x(self, name, *args):
        return self._s.execute(self._ps[name], args)

    def create_doc(self, doc_id, title, user_id):
        from datetime import datetime, timezone
        ts = datetime.now(timezone.utc)
        self._x("ins_doc", doc_id, title, user_id, ts)
        self._x("ins_doc_user", user_id, ts, doc_id, title)

    def get_doc(self, doc_id):
        rows = list(self._x("get_doc", doc_id))
        return _doc(rows[0]) if rows else None

    def list_docs(self, user_id, limit=50):
        return [_doc(r) for r in self._x("list_docs", user_id, limit)]

    def recent_docs(self, limit=20):
        return sorted((_doc(r) for r in self._x("recent_docs", 200)), key=lambda d: -d["created_at"])[:limit]

    def all_doc_ids(self):
        return [r["doc_id"] for r in self._x("all_docs")]

    def append_op(self, doc_id, seq, client_id, client_seq, user_id, op):
        from datetime import datetime, timezone
        res = self._x("ins_op", doc_id, seq, client_id, client_seq, user_id, json.dumps(op, ensure_ascii=False),
                      datetime.now(timezone.utc))
        row = res.one()
        if row.get("[applied]", True):
            return
        if row.get("client_id") == client_id and row.get("client_seq") == client_seq:
            raise Duplicate(seq)
        raise SeqConflict(f"{doc_id}#{seq}")

    def ops_after(self, doc_id, after_seq, limit=100_000):
        out = []
        for r in self._x("ops_after", doc_id, after_seq, limit):
            r = dict(r)
            r["ts"] = int(r["ts"].timestamp() * 1000) if r.get("ts") else 0
            out.append(_op_row(r))
        return out

    def op_stats(self, doc_id):
        r = self._x("op_stats", doc_id).one()
        return {"count": r["n"], "min_seq": r["lo"], "max_seq": r["hi"]}

    def latest_snapshot(self, doc_id):
        r = self._x("snap_latest", doc_id).one()
        return {"seq": r["seq"], "text": r["text"], "client_seqs": json.loads(r["client_seqs"] or "{}")} if r else None

    def save_snapshot(self, doc_id, seq, text, client_seqs):
        from datetime import datetime, timezone
        self._x("snap_ins", doc_id, seq, text, json.dumps(client_seqs), datetime.now(timezone.utc))

    def snapshot_seqs(self, doc_id):
        return [r["seq"] for r in self._x("snap_seqs", doc_id)]

    def delete_ops_upto(self, doc_id, seq):
        self._x("del_ops", doc_id, seq)  # range tombstone（一個 tombstone 蓋一整段，不是每列一個）
        return None

    def delete_snapshots_before(self, doc_id, seq):
        self._x("del_snaps", doc_id, seq)
        return None


def _doc(r) -> dict:
    ca = r.get("created_at")
    return {"doc_id": r["doc_id"], "title": r.get("title"), "created_by": r.get("created_by") or r.get("user_id"),
            "created_at": int(ca.timestamp() * 1000) if hasattr(ca, "timestamp") else int(ca or 0)}


def _build():
    if CASSANDRA_HOSTS:
        return CassandraStore(CASSANDRA_HOSTS, CASSANDRA_KEYSPACE)
    return SqlStore(DATABASE_URL)


store = _build()


def connect_store(retries: int = 60, create_schema: bool = False):
    """Cassandra 開機要 ~60s：重試連線。SQLite 直接回傳。"""
    if not isinstance(store, CassandraStore):
        return store
    from .errors import logger
    for i in range(retries):
        try:
            return store.connect(create_schema=create_schema)
        except Exception as e:  # noqa: BLE001
            logger.info("waiting for Cassandra (%d/%d): %s", i + 1, retries, type(e).__name__)
            time.sleep(2)
    raise RuntimeError("Cassandra not reachable")
