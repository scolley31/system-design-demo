"""Operational Transformation（純文字）。與 app/static/ot.js 是同一套演算法、同一種編碼。

PDF 的範例：A、B 同時看到 "This is a doc"
  A：INSERT(13, "ument")    B：INSERT(13, "!")
server 先收到 A → B 必須被「轉換」成 INSERT(18, "!")，大家才會一致得到 "This is a document!"。

編碼（ot.js 風格，一個 operation 必須「走完整份文件」）：
  正整數 n  → retain n 個字元（不動）
  字串 s    → 在這裡插入 s
  負整數 -n → 刪掉 n 個字元
  例：在 "This is a doc"（13 字）結尾插入 "ument" = [13, "ument"]
      刪掉第 5 個字 = [4, -1, 8]

長度單位 = Unicode code point（Python len()）；ot.js 也用 code point（Array.from），兩邊才對得上。

tie-break：transform(a, b) 時 **a 優先**（同一位置都插入 → a 的插在前面）。
server 一律以「已定序的 op」當 a → 先定序的贏，PDF 範例得到 "document!" 而不是 "doc!ument"。
"""
from __future__ import annotations

Op = list  # list[int | str]


class OTError(ValueError):
    pass


# ------------------------------------------------------------ builder（自動合併相鄰同類、insert 排在 delete 前）
def _retain(ops: Op, n: int) -> None:
    if n == 0:
        return
    if ops and isinstance(ops[-1], int) and ops[-1] > 0:
        ops[-1] += n
    else:
        ops.append(n)


def _insert(ops: Op, s: str) -> None:
    if not s:
        return
    if ops and isinstance(ops[-1], str):
        ops[-1] += s
    elif ops and isinstance(ops[-1], int) and ops[-1] < 0:
        # 正規化：insert 一律放在相鄰的 delete 之前（ot.js 同規則），否則 transform 結果會因順序不同而不唯一
        if len(ops) >= 2 and isinstance(ops[-2], str):
            ops[-2] += s
        else:
            ops.insert(len(ops) - 1, s)
    else:
        ops.append(s)


def _delete(ops: Op, n: int) -> None:
    if n == 0:
        return
    if ops and isinstance(ops[-1], int) and ops[-1] < 0:
        ops[-1] -= n
    else:
        ops.append(-n)


def normalize(op: Op) -> Op:
    out: Op = []
    for c in op:
        if isinstance(c, str):
            _insert(out, c)
        elif isinstance(c, int) and c > 0:
            _retain(out, c)
        elif isinstance(c, int) and c < 0:
            _delete(out, -c)
        elif c == 0:
            continue
        else:
            raise OTError(f"bad component {c!r}")
    # 結尾的 retain 可省略（不影響語意），但為了 base_len 檢查保留
    return out


# ------------------------------------------------------------ 長度 / 套用
def base_len(op: Op) -> int:
    return sum(c if c > 0 else -c for c in op if isinstance(c, int))


def target_len(op: Op) -> int:
    return sum(c if isinstance(c, int) and c > 0 else len(c) if isinstance(c, str) else 0 for c in op)


def apply(text: str, op: Op) -> str:
    if base_len(op) != len(text):
        raise OTError(f"base length {base_len(op)} != text length {len(text)}")
    out, i = [], 0
    for c in op:
        if isinstance(c, str):
            out.append(c)
        elif c > 0:
            out.append(text[i:i + c])
            i += c
        else:
            i -= c
    return "".join(out)


def is_noop(op: Op) -> bool:
    return all(isinstance(c, int) and c > 0 for c in op)


# ------------------------------------------------------------ transform（核心）
def transform(a: Op, b: Op) -> tuple[Op, Op]:
    """a、b 都基於同一份文件。回傳 (a', b')，使 apply(apply(S,a),b') == apply(apply(S,b),a')。a 優先。"""
    if base_len(a) != base_len(b):
        raise OTError(f"transform: base length mismatch {base_len(a)} vs {base_len(b)}")
    a1: Op = []
    b1: Op = []
    i1 = i2 = 0
    o1 = a[0] if a else None
    o2 = b[0] if b else None

    def nxt1():
        nonlocal i1
        i1 += 1
        return a[i1] if i1 < len(a) else None

    def nxt2():
        nonlocal i2
        i2 += 1
        return b[i2] if i2 < len(b) else None

    while o1 is not None or o2 is not None:
        if isinstance(o1, str):                       # a 的插入：優先，b' 要跳過它
            _insert(a1, o1)
            _retain(b1, len(o1))
            o1 = nxt1()
            continue
        if isinstance(o2, str):
            _retain(a1, len(o2))
            _insert(b1, o2)
            o2 = nxt2()
            continue
        if o1 is None or o2 is None:
            raise OTError("transform: operations have different lengths")
        if o1 > 0 and o2 > 0:                          # retain / retain
            m = min(o1, o2)
            _retain(a1, m)
            _retain(b1, m)
            o1 = o1 - m if o1 > m else nxt1()
            o2 = o2 - m if o2 > m else nxt2()
        elif o1 < 0 and o2 < 0:                        # 兩邊都刪同一段：互相抵銷
            m = min(-o1, -o2)
            o1 = o1 + m if -o1 > m else nxt1()
            o2 = o2 + m if -o2 > m else nxt2()
        elif o1 < 0 < o2:                              # a 刪、b 保留
            m = min(-o1, o2)
            _delete(a1, m)
            o1 = o1 + m if -o1 > m else nxt1()
            o2 = o2 - m if o2 > m else nxt2()
        else:                                          # a 保留、b 刪
            m = min(o1, -o2)
            _delete(b1, m)
            o1 = o1 - m if o1 > m else nxt1()
            o2 = o2 + m if -o2 > m else nxt2()
    return a1, b1


# ------------------------------------------------------------ compose（a 之後接著 b → 一個等效 op；client 用來合併連續按鍵）
def compose(a: Op, b: Op) -> Op:
    if target_len(a) != base_len(b):
        raise OTError(f"compose: target {target_len(a)} != base {base_len(b)}")
    out: Op = []
    i1 = i2 = 0
    o1 = a[0] if a else None
    o2 = b[0] if b else None

    def nxt1():
        nonlocal i1
        i1 += 1
        return a[i1] if i1 < len(a) else None

    def nxt2():
        nonlocal i2
        i2 += 1
        return b[i2] if i2 < len(b) else None

    while o1 is not None or o2 is not None:
        if isinstance(o1, int) and o1 < 0:
            _delete(out, -o1)
            o1 = nxt1()
            continue
        if isinstance(o2, str):
            _insert(out, o2)
            o2 = nxt2()
            continue
        if o1 is None or o2 is None:
            raise OTError("compose: operations have different lengths")
        if isinstance(o1, int) and o1 > 0 and o2 > 0:     # retain / retain
            m = min(o1, o2)
            _retain(out, m)
            o1 = o1 - m if o1 > m else nxt1()
            o2 = o2 - m if o2 > m else nxt2()
        elif isinstance(o1, str) and o2 < 0:               # a 插入、b 又刪掉 → 抵銷
            m = min(len(o1), -o2)
            o1 = o1[m:] if len(o1) > m else nxt1()
            o2 = o2 + m if -o2 > m else nxt2()
        elif isinstance(o1, str) and o2 > 0:               # a 插入、b 保留 → 保留插入
            m = min(len(o1), o2)
            _insert(out, o1[:m])
            o1 = o1[m:] if len(o1) > m else nxt1()
            o2 = o2 - m if o2 > m else nxt2()
        else:                                              # a 保留、b 刪
            m = min(o1, -o2)
            _delete(out, m)
            o1 = o1 - m if o1 > m else nxt1()
            o2 = o2 + m if -o2 > m else nxt2()
    return out


# ------------------------------------------------------------ 游標 / diff
def transform_index(pos: int, op: Op, own: bool = False) -> int:
    """op 套用後，位置 pos 移到哪。剛好插在 pos 上：別人的游標不動（字出現在游標後）；
    own=True（這個 op 就是游標主人打的）→ 游標跟著移到插入的字後面。"""
    i, new = 0, pos
    for c in op:
        if i > pos:
            break
        if isinstance(c, str):
            if i < pos or (own and i == pos):
                new += len(c)
        elif c > 0:
            i += c
        else:
            n = -c
            if i < pos:
                new -= min(n, pos - i)
            i += n
    return max(0, new)


def from_diff(old: str, new: str) -> Op:
    """兩份文字 → 一個 op（共同前綴 retain、中間 delete+insert、共同後綴 retain）。textarea 每次 input 用。"""
    p = 0
    m = min(len(old), len(new))
    while p < m and old[p] == new[p]:
        p += 1
    s = 0
    while s < m - p and old[len(old) - 1 - s] == new[len(new) - 1 - s]:
        s += 1
    op: Op = []
    _retain(op, p)
    _insert(op, new[p:len(new) - s])
    _delete(op, len(old) - p - s)
    _retain(op, s)
    return op
