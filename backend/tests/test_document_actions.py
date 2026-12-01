import httpx
import pytest_asyncio
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.api.documents as documents_api
from app.config import Settings, get_settings
from app.db import Base, get_db
from app.main import app as fastapi_app
from app.models import Document, IndexVersion, IndexVersionDocument, IngestionTask, KnowledgeBase


class FakeQdrantStore:
    deleted: list[str] = []

    def __init__(self, _url: str) -> None:
        pass

    async def delete(self, collection: str) -> None:
        self.deleted.append(collection)

    async def close(self) -> None:
        pass


@pytest_asyncio.fixture
async def document_client(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "data", qdrant_url="http://qdrant.test")
    settings.ensure_directories()
    engine = create_engine(settings.sqlalchemy_url)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def override_db():
        with sessions() as session:
            yield session

    fastapi_app.dependency_overrides[get_db] = override_db
    fastapi_app.dependency_overrides[get_settings] = lambda: settings
    monkeypatch.setattr(documents_api, "QdrantStore", FakeQdrantStore)
    FakeQdrantStore.deleted = []
    with sessions() as db:
        kb = KnowledgeBase(name="default")
        db.add(kb)
        db.flush()
        version = IndexVersion(
            id="failed-version",
            knowledge_base_id=kb.id,
            status="failed",
            parser_version="test",
            chunking_version="test",
            embedding_model="test",
            embedding_dimension=1024,
            qdrant_collection="kb_default__iv_failed-version",
            bm25_path="indexes/bm25/failed-version",
        )
        db.add(version)
        document = Document(
            id="failed-document",
            name="broken.pdf",
            content_sha256="a" * 64,
            size_bytes=5,
            status="failed",
            storage_key="failed.pdf",
            failure_stage="parsing",
            failure_message="parse failed",
        )
        db.add(document)
        db.add(
            IngestionTask(
                id="failed-task",
                document_id=document.id,
                index_version_id=version.id,
                status="failed",
                stage="parsing",
                error_message="parse failed",
            )
        )
        db.commit()
    (settings.data_dir / "documents" / "failed.pdf").write_bytes(b"%PDF-")
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test"
    )
    yield client, sessions, settings
    await client.aclose()
    fastapi_app.dependency_overrides.clear()


async def test_failed_document_can_retry(document_client) -> None:
    client, sessions, _settings = document_client
    response = await client.post("/api/v1/documents/failed-document/retry")
    assert response.status_code == 202
    assert response.json()["document"]["status"] == "pending"
    with sessions() as db:
        document = db.get(Document, "failed-document")
        assert document.status == "pending"
        assert document.failure_message is None
        assert db.get(IngestionTask, response.json()["task_id"]).status == "queued"


async def test_failed_document_can_be_deleted_with_staging_version(document_client) -> None:
    client, sessions, settings = document_client
    response = await client.delete("/api/v1/documents/failed-document")
    assert response.status_code == 204
    with sessions() as db:
        assert db.get(Document, "failed-document") is None
        assert db.get(IngestionTask, "failed-task") is None
        assert db.get(IndexVersion, "failed-version") is None
    assert not (settings.data_dir / "documents" / "failed.pdf").exists()
    assert FakeQdrantStore.deleted == ["kb_default__iv_failed-version"]


async def test_legacy_deleting_ingest_record_can_be_cleaned(document_client) -> None:
    client, sessions, settings = document_client
    with sessions() as db:
        document = db.get(Document, "failed-document")
        document.status = "deleting"
        db.commit()
    response = await client.delete("/api/v1/documents/failed-document")
    assert response.status_code == 204
    with sessions() as db:
        assert db.get(Document, "failed-document") is None
        assert db.get(IngestionTask, "failed-task") is None
        assert db.get(IndexVersion, "failed-version") is None
    assert not (settings.data_dir / "documents" / "failed.pdf").exists()
    assert FakeQdrantStore.deleted == ["kb_default__iv_failed-version"]


async def test_legacy_cleanup_rejects_other_failed_task_types(document_client) -> None:
    client, sessions, _settings = document_client
    with sessions() as db:
        document = db.get(Document, "failed-document")
        document.status = "deleting"
        db.get(IngestionTask, "failed-task").task_type = "reindex"
        db.commit()
    response = await client.delete("/api/v1/documents/failed-document")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DOCUMENT_NOT_READY"
    with sessions() as db:
        assert db.get(Document, "failed-document").status == "deleting"
    assert FakeQdrantStore.deleted == []


async def test_legacy_cleanup_rejects_active_snapshot_member(document_client) -> None:
    client, sessions, _settings = document_client
    with sessions() as db:
        document = db.get(Document, "failed-document")
        document.status = "deleting"
        version = db.get(IndexVersion, "failed-version")
        version.status = "ready"
        kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "default"))
        kb.active_index_version_id = version.id
        db.add(
            IndexVersionDocument(
                index_version_id=version.id,
                document_id=document.id,
                content_sha256=document.content_sha256,
                chunk_count=0,
            )
        )
        db.commit()
    response = await client.delete("/api/v1/documents/failed-document")
    assert response.status_code == 409
    with sessions() as db:
        assert db.get(Document, "failed-document") is not None
    assert FakeQdrantStore.deleted == []


async def test_ready_document_delete_creates_snapshot_task(document_client) -> None:
    client, sessions, _settings = document_client
    with sessions() as db:
        document = db.get(Document, "failed-document")
        document.status = "ready"
        db.commit()
    response = await client.delete("/api/v1/documents/failed-document")
    assert response.status_code == 202
    assert response.json()["document"]["status"] == "deleting"
    assert response.json()["document"]["task_type"] == "delete"
    with sessions() as db:
        assert db.get(IngestionTask, response.json()["task_id"]).task_type == "delete"


async def test_ready_document_can_reindex_without_going_offline(document_client) -> None:
    client, sessions, _settings = document_client
    with sessions() as db:
        document = db.get(Document, "failed-document")
        document.status = "ready"
        db.commit()
    response = await client.post("/api/v1/documents/failed-document/reindex")
    assert response.status_code == 202
    assert response.json()["document"]["status"] == "ready"
    assert response.json()["document"]["task_type"] == "reindex"
    duplicate = await client.post("/api/v1/documents/failed-document/reindex")
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "DOCUMENT_BUSY"


async def test_failed_reindex_and_delete_tasks_can_retry(document_client) -> None:
    client, sessions, _settings = document_client
    for task_type, status in [("reindex", "ready"), ("delete", "deleting")]:
        with sessions() as db:
            document = db.get(Document, "failed-document")
            document.status = status
            task = IngestionTask(
                document_id=document.id,
                task_type=task_type,
                status="failed",
                stage="indexing",
                error_message="interrupted",
            )
            db.add(task)
            db.commit()
        response = await client.post("/api/v1/documents/failed-document/retry")
        assert response.status_code == 202
        assert response.json()["document"]["task_type"] == task_type
        with sessions() as db:
            db.execute(
                IngestionTask.__table__.delete().where(
                    IngestionTask.document_id == "failed-document",
                    IngestionTask.status == "queued",
                )
            )
            db.commit()
