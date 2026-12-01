import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pymupdf
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.services.ingestion as ingestion_module
from app.config import Settings
from app.db import Base
from app.models import Document, IndexVersion, IndexVersionDocument, IngestionTask, KnowledgeBase
from app.services.ingestion import IngestionService


class MemoryStore:
    def __init__(self) -> None:
        self.collections: dict[str, dict[str, list[float]]] = {}
        self.deleted: list[str] = []

    async def create_version(self, collection, _version_id, chunks, vectors, _dimensions) -> None:
        self.collections[collection] = {
            chunk.id: vector for chunk, vector in zip(chunks, vectors, strict=True)
        }

    async def chunk_ids(self, collection: str) -> set[str]:
        return set(self.collections.get(collection, {}))

    async def vectors_for_chunks(self, collection, _version_id, chunk_ids) -> dict:
        missing = set(chunk_ids) - self.collections.get(collection, {}).keys()
        if missing:
            raise RuntimeError("可复用快照缺少向量")
        return {chunk_id: self.collections[collection][chunk_id] for chunk_id in chunk_ids}

    async def delete(self, collection: str) -> None:
        self.collections.pop(collection, None)
        self.deleted.append(collection)

    async def close(self) -> None:
        pass


class CountingEmbeddings:
    calls: list[list[str]] = []

    def __init__(self, _settings: Settings) -> None:
        pass

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        vectors = []
        for text in texts:
            value = sum(ord(character) for character in text)
            vector = [0.0] * 16
            vector[value % 16] = 1.0
            vectors.append(vector)
        return vectors

    async def close(self) -> None:
        pass


def make_pdf(path, text: str) -> bytes:
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), (text + " ") * 3)
        content = pdf.tobytes()
    path.write_bytes(content)
    return content


def make_document(settings: Settings, name: str, text: str) -> Document:
    storage_key = f"{uuid.uuid4()}.pdf"
    content = make_pdf(settings.data_dir / "documents" / storage_key, text)
    return Document(
        name=name,
        content_sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        storage_key=storage_key,
    )


async def test_snapshot_reuse_reindex_and_delete(tmp_path, monkeypatch) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        embedding_dimensions=16,
        chunk_target_chars=100,
        chunk_overlap_chars=10,
        chunk_min_chars=20,
    )
    settings.ensure_directories()
    engine = create_engine(settings.sqlalchemy_url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(ingestion_module, "SessionLocal", sessions)
    monkeypatch.setattr(ingestion_module, "EmbeddingClient", CountingEmbeddings)
    CountingEmbeddings.calls = []
    store = MemoryStore()
    service = IngestionService(settings, store=store)

    with sessions() as db:
        first = make_document(
            settings, "first.pdf", "Machine calibration requires a reference artifact."
        )
        second = make_document(
            settings, "second.pdf", "Statistical process control uses control charts."
        )
        db.add(first)
        db.flush()
        first_task = IngestionTask(document_id=first.id)
        db.add(first_task)
        db.commit()
        first_id = first.id
        first_task_id = first_task.id
    await service.process(first_task_id)
    first_embedding_calls = len(CountingEmbeddings.calls)
    with sessions() as db:
        assert db.get(Document, first_id).status == "ready"
        first_version_id = db.get(Document, first_id).index_version_id
        second = make_document(
            settings, "second.pdf", "Statistical process control uses control charts."
        )
        db.add(second)
        db.flush()
        second_task = IngestionTask(document_id=second.id)
        db.add(second_task)
        db.commit()
        second_id = second.id
        second_task_id = second_task.id
    await service.process(second_task_id)

    with sessions() as db:
        first = db.get(Document, first_id)
        second = db.get(Document, second_id)
        assert first.status == second.status == "ready"
        assert first.index_version_id == second.index_version_id
        second_version_id = second.index_version_id
        assert second_version_id != first_version_id
        task = db.get(IngestionTask, second_task_id)
        assert task.checkpoint["reused_document_ids"] == [first_id]
        assert task.checkpoint["embedded_document_ids"] == [second_id]
        members = db.scalars(
            select(IndexVersionDocument.document_id).where(
                IndexVersionDocument.index_version_id == second_version_id
            )
        ).all()
        assert set(members) == {first_id, second_id}
    assert len(CountingEmbeddings.calls) == first_embedding_calls + 1

    with sessions() as db:
        retired = db.get(IndexVersion, first_version_id)
        assert retired.status == "retired"
        retired.updated_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
        retired_collection = retired.qdrant_collection
    settings.retired_index_retention_seconds = 0
    await service.cleanup_retired_versions()
    with sessions() as db:
        assert db.get(IndexVersion, first_version_id) is None
        active = db.get(IndexVersion, second_version_id)
        assert active.status == "ready"
    assert retired_collection not in store.collections
    assert store.collections.keys() == {active.qdrant_collection}

    with sessions() as db:
        reindex_task = IngestionTask(document_id=first_id, task_type="reindex")
        db.add(reindex_task)
        db.commit()
        reindex_task_id = reindex_task.id
    await service.process(reindex_task_id)
    with sessions() as db:
        assert db.get(Document, first_id).status == "ready"
        assert db.get(IngestionTask, reindex_task_id).status == "succeeded"
        assert db.get(IngestionTask, reindex_task_id).checkpoint["embedded_document_ids"] == []
    assert len(CountingEmbeddings.calls) == first_embedding_calls + 1

    with sessions() as db:
        first = db.get(Document, first_id)
        first.status = "deleting"
        delete_task = IngestionTask(document_id=first_id, task_type="delete")
        db.add(delete_task)
        db.commit()
        delete_task_id = delete_task.id
    await service.process(delete_task_id)
    with sessions() as db:
        assert db.get(Document, first_id) is None
        assert db.get(Document, second_id).status == "ready"
        completed = db.get(IngestionTask, delete_task_id)
        assert completed.status == "succeeded"
        assert completed.stage == "deleted"
        assert completed.document_id is None
        assert completed.checkpoint["document_id"] == first_id
        kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "default"))
        active = db.get(IndexVersion, kb.active_index_version_id)
        members = db.scalars(
            select(IndexVersionDocument.document_id).where(
                IndexVersionDocument.index_version_id == active.id
            )
        ).all()
        assert members == [second_id]
    assert store.collections.keys() == {active.qdrant_collection}

    with sessions() as db:
        second = db.get(Document, second_id)
        second.status = "deleting"
        final_task = IngestionTask(document_id=second_id, task_type="delete")
        db.add(final_task)
        db.commit()
        final_task_id = final_task.id
        final_storage_key = second.storage_key
    await service.process(final_task_id)
    with sessions() as db:
        assert db.get(Document, second_id) is None
        assert db.get(IngestionTask, final_task_id).status == "succeeded"
        kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "default"))
        assert kb.active_index_version_id is None
    assert not (settings.data_dir / "documents" / final_storage_key).exists()
    assert store.collections == {}


async def test_interrupted_task_recovery_respects_document_type(tmp_path, monkeypatch) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        task_max_attempts=2,
    )
    settings.ensure_directories()
    engine = create_engine(settings.sqlalchemy_url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(ingestion_module, "SessionLocal", sessions)
    service = IngestionService(settings, store=MemoryStore())
    with sessions() as db:
        document = make_document(settings, "recovery.pdf", "Recovery test document contents.")
        document.status = "parsing"
        db.add(document)
        db.flush()
        task = IngestionTask(
            document_id=document.id,
            status="running",
            attempts=1,
        )
        db.add(task)
        db.commit()
        task_id = task.id
    service.recover_expired_tasks()
    with sessions() as db:
        assert db.get(IngestionTask, task_id).status == "queued"
        task = db.get(IngestionTask, task_id)
        task.status = "running"
        task.attempts = 2
        db.commit()
    service.recover_expired_tasks()
    with sessions() as db:
        task = db.get(IngestionTask, task_id)
        assert task.status == "failed"
        assert task.error_code == "TASK_INTERRUPTED"
        assert db.get(Document, task.document_id).status == "failed"
