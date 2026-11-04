"""一次性建 keyspace / table（compose 的 init-schema、正式版的部署 job）。app 本身不帶 DDL 權限。"""
from ..errors import logger
from ..store import connect_store, store

if __name__ == "__main__":
    connect_store(retries=90, create_schema=True)
    logger.info("schema ready (%s)", type(store).__name__)
    print("schema ready")
