"""Consistent hashing ring（PDF 深入探討 1：owner = hash(doc_id, healthy_nodes)）。

gateway 與每台 doc server 都從 registry 拿到同一份 healthy_nodes，各自在本地算出同一個 owner —— 不需要
一張集中式的「doc → server」對照表（數十億份文件存不下，也不需要）。

- 每台實體節點放 RING_VNODES 個虛擬節點，分佈才平均
- 節點加入 / 離開時，只有落在它附近那段環上的文件換 owner（約 1/N），其他文件不動
- hash 用 md5 前 8 bytes：所有 process / 語言算出來都一樣（不能用 Python 內建 hash()，每個 process 隨機化）
"""
import bisect
import hashlib

from .config import RING_VNODES


def _h(key: str) -> int:
    return int.from_bytes(hashlib.md5(key.encode("utf-8")).digest()[:8], "big")


class HashRing:
    def __init__(self, nodes: list[str] | None = None, vnodes: int = RING_VNODES):
        self.vnodes = vnodes
        self.nodes: list[str] = []
        self._keys: list[int] = []
        self._owners: list[str] = []
        self.set_nodes(nodes or [])

    def set_nodes(self, nodes) -> bool:
        nodes = sorted(set(nodes))
        if nodes == self.nodes:
            return False
        points = sorted((_h(f"{n}#{i}"), n) for n in nodes for i in range(self.vnodes))
        self._keys = [p[0] for p in points]
        self._owners = [p[1] for p in points]
        self.nodes = nodes
        return True

    def owner(self, doc_id: str) -> str | None:
        if not self._keys:
            return None
        i = bisect.bisect(self._keys, _h(doc_id)) % len(self._keys)
        return self._owners[i]

    def spread(self, sample: int = 10_000) -> dict[str, float]:
        """demo：每台節點大約分到多少比例的文件。"""
        if not self.nodes:
            return {}
        cnt = {n: 0 for n in self.nodes}
        for i in range(sample):
            cnt[self.owner(f"probe-{i}")] += 1
        return {n: round(c / sample, 3) for n, c in cnt.items()}
