"""Markdown 知識庫 → section（引用 id = 檔名#anchor）與 Wiki 卡片。

  ---                        front matter：type、hotel_id（metadata filter 用）
  type: hotel_policy
  hotel_id: H001
  ---
  # 晨曦台北旅店
  ## 寵物 {#pets policy_type=pet}
  內文…

切段策略 = Week 5 的 Markdown KB：一個 ## 一段，標題留著（BM25 標題加權、回答引用）。
"""
import hashlib
import re

HEADING = re.compile(r"^##\s+(.+?)\s*(?:\{#([\w\-]+)([^}]*)\})?\s*$")


def _front_matter(text: str) -> tuple[dict, str]:
    meta: dict = {}
    if not text.startswith("---"):
        return meta, text
    end = text.index("\n---", 3)
    key = None
    for line in text[3:end].strip().splitlines():
        if line.startswith("  - ") and key:
            meta.setdefault(key, []).append(line[4:].strip())
        elif ":" in line:
            key, val = line.split(":", 1)
            key, val = key.strip(), val.strip()
            if val:
                meta[key] = val
    return meta, text[end + 4:]


def slug(s: str) -> str:
    return re.sub(r"[^\w\-]+", "-", s.lower()).strip("-") or hashlib.md5(s.encode()).hexdigest()[:8]


def parse_doc(name: str, text: str) -> list[dict]:
    meta, body = _front_matter(text)
    h1 = ""
    sections: list[dict] = []
    cur = None
    for line in body.splitlines():
        if line.startswith("# "):
            h1 = line[2:].strip()
            continue
        m = HEADING.match(line)
        if m:
            heading, anchor, attrs = m.group(1), m.group(2) or slug(m.group(1)), m.group(3) or ""
            extra = dict(kv.split("=", 1) for kv in attrs.split() if "=" in kv)
            title = f"{h1}：{heading}" if meta.get("hotel_id") else heading
            cur = {"id": f"{name}#{anchor}", "doc": name, "title": title, "path": [h1, heading],
                   "type": meta.get("type", "faq"), "hotel_id": meta.get("hotel_id"),
                   "policy_type": extra.get("policy_type"), "lines": []}
            sections.append(cur)
        elif cur is not None:
            cur["lines"].append(line)
    for s in sections:
        s["content"] = "\n".join(s.pop("lines")).strip()
        s["content_hash"] = hashlib.sha256((s["title"] + "\n" + s["content"]).encode()).hexdigest()
    return [s for s in sections if s["content"]]


def parse_wiki(text: str) -> dict:
    meta, body = _front_matter(text)
    return {"id": meta["id"], "title": meta["title"], "keywords": meta.get("keywords", ""),
            "evidence": meta.get("evidence", []), "summary": body.strip()}
