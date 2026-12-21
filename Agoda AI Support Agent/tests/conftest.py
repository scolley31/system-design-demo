import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 測試一律用本機檔案 + mock LLM + hash embedding（確定性、不需要 key / 網路）
os.environ.setdefault("KB_STORE", "fs")
os.environ.setdefault("LLM_PROVIDER", "mock")
os.environ.setdefault("EMBED_PROVIDER", "hash")


@pytest.fixture(scope="session")
async def stack():
    """需要 Postgres（pgvector）+ Redis：DATABASE_URL / REDIS_URL。連不到就跳過整合測試。"""
    from app import db
    from app.tools import init
    try:
        await db.pool()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Postgres not reachable: {e}")
    await init.main(["--reset"])
    await db.pool()
    yield
    await db.close()
