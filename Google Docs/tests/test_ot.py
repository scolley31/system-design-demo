"""OT 正確性測試：TP1 性質、PDF 範例、多 client 隨機併發收斂、Python ↔ JS 交叉比對。

  python -m pytest tests/ -q        （或 python tests/test_ot.py）
"""
import json
import os
import random
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import ot  # noqa: E402

ALPHA = "abcxyz 中文🙂"


def rand_op(rnd: random.Random, n: int) -> list:
    """對長度 n 的文件產生隨機 op（插入 / 刪除 / 混合）。"""
    op, i = [], 0
    while i < n:
        r = rnd.random()
        k = rnd.randint(1, max(1, min(4, n - i)))
        if r < 0.5:
            ot._retain(op, k)
            i += k
        elif r < 0.75:
            ot._delete(op, k)
            i += k
        else:
            ot._insert(op, "".join(rnd.choice(ALPHA) for _ in range(rnd.randint(1, 3))))
    if rnd.random() < 0.3:
        ot._insert(op, rnd.choice(ALPHA))
    return op


def rand_text(rnd, n):
    return "".join(rnd.choice(ALPHA) for _ in range(n))


def test_pdf_example():
    s = "This is a doc"
    a = [13, "ument"]          # A：INSERT(13, "ument")
    b = [13, "!"]              # B：INSERT(13, "!")
    # server 先收到 A → A 已定序，當 transform 的 a（優先）
    _, b1 = ot.transform(a, b)
    assert b1 == [18, "!"], b1                 # PDF：B 要轉換成 INSERT(18, "!")
    assert ot.apply(ot.apply(s, a), b1) == "This is a document!"
    # 反過來 B 先到 → "This is a doc!ument"（PDF 指出的另一種結果；先定序者優先）
    _, a1 = ot.transform(b, a)
    assert ot.apply(ot.apply(s, b), a1) == "This is a doc!ument"


def test_tp1_random():
    """TP1：apply(apply(S,a),b') == apply(apply(S,b),a')。"""
    rnd = random.Random(1)
    for _ in range(5000):
        s = rand_text(rnd, rnd.randint(0, 12))
        a, b = rand_op(rnd, len(s)), rand_op(rnd, len(s))
        a1, b1 = ot.transform(a, b)
        assert ot.apply(ot.apply(s, a), b1) == ot.apply(ot.apply(s, b), a1), (s, a, b)


def test_compose_random():
    rnd = random.Random(2)
    for _ in range(3000):
        s = rand_text(rnd, rnd.randint(0, 10))
        a = rand_op(rnd, len(s))
        b = rand_op(rnd, ot.target_len(a))
        assert ot.apply(s, ot.compose(a, b)) == ot.apply(ot.apply(s, a), b)


def test_from_diff():
    rnd = random.Random(3)
    for _ in range(2000):
        x, y = rand_text(rnd, rnd.randint(0, 8)), rand_text(rnd, rnd.randint(0, 8))
        assert ot.apply(x, ot.from_diff(x, y)) == y


# ------------------------------------------------------------ server + client 模擬（與 app/docserver.py / ot.js OTClient 相同規則）
class Server:
    def __init__(self, text=""):
        self.text, self.history = text, []          # history[i] = 第 i+1 個 op（server_seq = i+1）
        self.applied: dict[str, int] = {}           # client_id → 最後套用的 client_seq（去重）

    def receive(self, cid, cseq, base, op):
        if self.applied.get(cid, 0) >= cseq:
            return None                              # 重送：已套用過
        for h in self.history[base:]:                # 對 base 之後所有已定序的 op 做 transform（已定序者優先）
            _, op = ot.transform(h, op)
        self.text = ot.apply(self.text, op)
        self.history.append(op)
        self.applied[cid] = cseq
        return len(self.history), op


class Client:
    def __init__(self, cid, server_text):
        self.cid, self.seq, self.text = cid, 0, server_text
        self.inflight = self.buffer = None
        self.cseq, self.outbox = 0, []

    def local(self, op):
        if ot.is_noop(op):
            return
        self.text = ot.apply(self.text, op)
        if self.inflight is None:
            self._flush(op)
        else:
            self.buffer = op if self.buffer is None else ot.compose(self.buffer, op)

    def _flush(self, op):
        self.inflight, self.cseq = op, self.cseq + 1
        self.outbox.append((self.cid, self.cseq, self.seq, op))

    def ack(self, seq):
        self.seq, self.inflight = seq, None
        if self.buffer is not None:
            b, self.buffer = self.buffer, None
            self._flush(b)

    def remote(self, seq, op):
        if self.inflight is not None:
            op, self.inflight = ot.transform(op, self.inflight)
        if self.buffer is not None:
            op, self.buffer = ot.transform(op, self.buffer)
        self.text = ot.apply(self.text, op)
        self.seq = seq


def simulate(seed, n_clients=4, steps=400):
    rnd = random.Random(seed)
    srv = Server("hello")
    clients = [Client(f"c{i}", srv.text) for i in range(n_clients)]
    to_server = []                                    # (cid, cseq, base, op) — 網路上 client → server
    to_client = {c.cid: [] for c in clients}          # server → client 的有序佇列（每條 WS 內有序）
    for _ in range(steps):
        r = rnd.random()
        if r < 0.45:                                  # 某人打字
            c = rnd.choice(clients)
            c.local(rand_op(rnd, len(c.text)))
            to_server.extend(c.outbox)
            c.outbox.clear()
        elif r < 0.75 and to_server:                  # server 收到一個（不同 client 之間可亂序）
            cid, cseq, base, op = to_server.pop(rnd.randrange(len(to_server)))
            res = srv.receive(cid, cseq, base, op)
            if res:
                seq, op1 = res
                for c in clients:
                    to_client[c.cid].append(("ack", seq, None) if c.cid == cid else ("op", seq, op1))
        else:                                         # 某 client 收到下一個推送
            c = rnd.choice(clients)
            if to_client[c.cid]:
                kind, seq, op = to_client[c.cid].pop(0)
                c.ack(seq) if kind == "ack" else c.remote(seq, op)
                to_server.extend(c.outbox)
                c.outbox.clear()
    # 排空：網路安靜下來後所有人必須一致（eventual consistency）
    while to_server or any(to_client.values()):
        while to_server:
            cid, cseq, base, op = to_server.pop(0)
            res = srv.receive(cid, cseq, base, op)
            if res:
                seq, op1 = res
                for c in clients:
                    to_client[c.cid].append(("ack", seq, None) if c.cid == cid else ("op", seq, op1))
        for c in clients:
            while to_client[c.cid]:
                kind, seq, op = to_client[c.cid].pop(0)
                c.ack(seq) if kind == "ack" else c.remote(seq, op)
                to_server.extend(c.outbox)
                c.outbox.clear()
    return srv, clients


def test_convergence_random():
    for seed in range(300):
        srv, clients = simulate(seed)
        for c in clients:
            assert c.text == srv.text, f"seed {seed}: {c.cid} diverged"
            assert c.inflight is None and c.buffer is None


def test_cross_language_with_js():
    """同一批隨機輸入，Python 與 ot.js 的 transform / compose / transformIndex 結果必須逐位元相同。"""
    rnd = random.Random(42)
    cases = []
    for _ in range(1500):
        s = rand_text(rnd, rnd.randint(0, 10))
        a, b = rand_op(rnd, len(s)), rand_op(rnd, len(s))
        c = rand_op(rnd, ot.target_len(a))
        pos = rnd.randint(0, len(s))
        cases.append({"s": s, "a": a, "b": b, "c": c, "pos": pos,
                      "t": list(ot.transform(a, b)), "comp": ot.compose(a, c), "ti": [ot.transform_index(pos, a), ot.transform_index(pos, a, own=True)],
                      "applied": ot.apply(s, a)})
    js = os.path.join(os.path.dirname(__file__), "cross_check.mjs")
    out = subprocess.run(["node", js], input=json.dumps(cases), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"OK {len(cases)}", out.stdout


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("✅", name)
