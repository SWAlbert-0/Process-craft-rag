import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select, text

from app.config import Settings
from app.db import SessionLocal
from app.models import Chunk, Document, IndexVersion, IndexVersionDocument, KnowledgeBase
from app.services.bm25 import BM25Index
from app.services.vector_store import QdrantStore

ROOT = Path(__file__).parents[2]
OUTPUT = ROOT / "docs" / "评估记录" / "I2" / "快照一致性.json"


async def main() -> None:
    parser = argparse.ArgumentParser(description="Verify the active I2 snapshot across all stores")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    settings = Settings()
    store = QdrantStore(settings.qdrant_url)
    try:
        with SessionLocal() as db:
            kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "default"))
            if not kb or not kb.active_index_version_id:
                raise RuntimeError("No active snapshot")
            version = db.get(IndexVersion, kb.active_index_version_id)
            sqlite_ids = set(
                db.scalars(select(Chunk.id).where(Chunk.index_version_id == version.id)).all()
            )
            documents = db.scalars(
                select(Document)
                .join(IndexVersionDocument, IndexVersionDocument.document_id == Document.id)
                .where(IndexVersionDocument.index_version_id == version.id)
                .order_by(Document.created_at, Document.id)
            ).all()
            migration = db.scalar(text("SELECT version_num FROM alembic_version"))
            bm25 = BM25Index.load(Path(settings.data_dir) / version.bm25_path)
            bm25_ids = {chunk.id for chunk in bm25.chunks}
            qdrant_ids = await store.chunk_ids(version.qdrant_collection)
            if sqlite_ids != bm25_ids or sqlite_ids != qdrant_ids:
                raise RuntimeError(
                    "Active snapshot chunk IDs differ across SQLite, Qdrant, and BM25"
                )
            if any(
                document.status != "ready" or document.index_version_id != version.id
                for document in documents
            ):
                raise RuntimeError("Active snapshot contains a document with inconsistent state")
            result = {
                "verified_at": datetime.now(UTC).isoformat(),
                "migration": migration,
                "active_index_version_id": version.id,
                "qdrant_collection": version.qdrant_collection,
                "chunk_counts": {
                    "sqlite": len(sqlite_ids),
                    "qdrant": len(qdrant_ids),
                    "bm25": len(bm25_ids),
                },
                "chunk_id_sets_equal": True,
                "configuration": version.configuration,
                "documents": [
                    {
                        "id": document.id,
                        "name": document.name,
                        "content_sha256": document.content_sha256,
                        "status": document.status,
                        "page_count": document.page_count,
                        "chunk_count": document.chunk_count,
                        "index_version_id": document.index_version_id,
                    }
                    for document in documents
                ],
            }
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(result["chunk_counts"], ensure_ascii=False))
    finally:
        await store.close()


if __name__ == "__main__":
    asyncio.run(main())
