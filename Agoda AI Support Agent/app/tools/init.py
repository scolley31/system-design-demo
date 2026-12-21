"""一次性初始化（compose 的 init 服務 / AWS 部署時跑一次）：建表 → 種子資料 → 知識庫 ingestion。

  python -m app.tools.init              建表 + 種子 + 直接 ingest 全部檔案
  python -m app.tools.init --upload     先把映像檔裡的 kb/ 上傳到 S3 / MinIO（KB_STORE=s3），再 ingest
  python -m app.tools.init --enqueue    不在這裡 ingest，改成每個檔案丟一個事件到佇列（看 worker 處理）
  python -m app.tools.init --reset      訂單 / 退款 / 稽核紀錄回到初始狀態
  python -m app.tools.init --reset-kb   清掉知識庫（換 embedding 模型、維度改變時）
"""
import asyncio
import sys

from app import db, ingest
from app.config import KB_STORE, ROOT
from app.embed import signature


async def main(argv):
    if "--reset-kb" in argv:
        await db.execute("DROP TABLE IF EXISTS kb_chunks, kb_documents, kb_wiki")
    await db.migrate()
    # 換了 embedding 模型（例如 hash → bge-small-zh）：舊向量跟新查詢不在同一個空間，全部重建
    sig = signature()
    row = await db.fetchone("SELECT value FROM kb_meta WHERE key = 'embedding'")
    if row and row["value"] != sig:
        print(f"embedding 從 {row['value']} 換成 {sig}：清掉舊的段落，重新 ingest")
        await db.execute("DELETE FROM kb_chunks")
        await db.execute("DELETE FROM kb_documents")
    await db.execute("""INSERT INTO kb_meta (key, value) VALUES ('embedding', %s)
                        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", sig)
    await db.seed(reset="--reset" in argv)
    if "--upload" in argv and KB_STORE == "s3":
        await asyncio.to_thread(ingest.ensure_bucket)
        src = ROOT / "kb"
        for p in sorted(src.rglob("*.md")):
            name = str(p.relative_to(src))
            if await asyncio.to_thread(ingest.read_object, name) is None:   # 已經在 bucket 的不覆蓋（保留在 UI 改過的版本）
                await asyncio.to_thread(ingest.write_object, name, p.read_text())
                print("uploaded", name)
    if "--enqueue" in argv:
        names = await asyncio.to_thread(ingest.list_objects)
        for name in names:
            await ingest.enqueue(name)
        print(f"queued {len(names)} documents")
    else:
        for res in await ingest.ingest_all():
            print(res)
    await db.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
