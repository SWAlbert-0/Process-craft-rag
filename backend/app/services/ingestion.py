import asyncio
import json
import logging
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select

from app.config import Settings
from app.db import SessionLocal
from app.models import (
    Chunk,
    Document,
    IndexVersion,
    IndexVersionDocument,
    IngestionTask,
    KnowledgeBase,
    utcnow,
)
from app.services.bm25 import BM25Index
from app.services.chunking import chunk_pages
from app.services.domain import ChunkData
from app.services.embeddings import EmbeddingClient, ModelServiceError
from app.services.pdf import PDFParseError, parse_pdf
from app.services.vector_store import QdrantStore

logger = logging.getLogger(__name__)


def snapshot_configuration(settings: Settings) -> dict:
    return {
        "parser_version": settings.parser_version,
        "chunking_version": settings.chunking_version,
        "chunk_target_chars": settings.chunk_target_chars,
        "chunk_overlap_chars": settings.chunk_overlap_chars,
        "chunk_min_chars": settings.chunk_min_chars,
        "embedding_provider": settings.embedding_provider,
        "embedding_model": settings.embedding_model,
        "embedding_dimensions": settings.embedding_dimensions,
    }


class IngestionService:
    def __init__(self, settings: Settings, store: QdrantStore | None = None) -> None:
        self.settings = settings
        self.store = store or QdrantStore(settings.qdrant_url)

    def recover_expired_tasks(self) -> None:
        with SessionLocal() as db:
            tasks = db.scalars(select(IngestionTask).where(IngestionTask.status == "running")).all()
            for task in tasks:
                task.lease_expires_at = None
                document = db.get(Document, task.document_id) if task.document_id else None
                if task.attempts >= self.settings.task_max_attempts:
                    task.status = "failed"
                    task.stage = "interrupted"
                    task.error_code = "TASK_INTERRUPTED"
                    task.error_message = "任务多次被中断，请手动重试"
                    if document:
                        document.status = "deleting" if task.task_type == "delete" else (
                            "ready" if task.task_type == "reindex" else "failed"
                        )
                        document.failure_stage = "interrupted"
                        document.failure_message = task.error_message
                else:
                    task.status = "queued"
                    task.stage = "recovering"
                    if document and task.task_type == "ingest":
                        document.status = "pending"
            db.commit()

    def claim_next(self) -> str | None:
        with SessionLocal() as db:
            task = db.scalar(
                select(IngestionTask)
                .where(IngestionTask.status == "queued")
                .order_by(IngestionTask.created_at)
                .limit(1)
            )
            if not task or not task.document_id:
                return None
            document = db.get(Document, task.document_id)
            if not document:
                task.status = "failed"
                task.error_code = "DOCUMENT_NOT_FOUND"
                task.error_message = "任务关联的文档不存在"
                db.commit()
                return None
            task.status = "running"
            task.stage = "file_check"
            task.attempts += 1
            task.lease_expires_at = datetime.now(UTC) + timedelta(minutes=30)
            document.status = "deleting" if task.task_type == "delete" else (
                "ready" if task.task_type == "reindex" else "parsing"
            )
            document.failure_stage = None
            document.failure_message = None
            db.commit()
            return task.id

    def _set_stage(self, task_id: str, stage: str, status: str | None = None) -> None:
        with SessionLocal() as db:
            task = db.get(IngestionTask, task_id)
            task.stage = stage
            task.checkpoint = {**(task.checkpoint or {}), "current_stage": stage}
            task.lease_expires_at = datetime.now(UTC) + timedelta(minutes=30)
            document = db.get(Document, task.document_id) if task.document_id else None
            if document and stage in {"embedding", "indexing", "publishing"}:
                document.status = "deleting" if task.task_type == "delete" else (
                    "ready" if task.task_type == "reindex" else "indexing"
                )
            if status:
                task.status = status
            db.commit()

    async def _remove_versions(self, versions: list[IndexVersion]) -> None:
        for version in versions:
            await self.store.delete(version.qdrant_collection)
            shutil.rmtree(self.settings.data_dir / "parsed" / version.id, ignore_errors=True)
            shutil.rmtree(self.settings.data_dir / version.bm25_path, ignore_errors=True)
        version_ids = [version.id for version in versions]
        if not version_ids:
            return
        with SessionLocal() as db:
            db.execute(delete(Chunk).where(Chunk.index_version_id.in_(version_ids)))
            db.execute(
                delete(IndexVersionDocument).where(
                    IndexVersionDocument.index_version_id.in_(version_ids)
                )
            )
            db.execute(delete(IndexVersion).where(IndexVersion.id.in_(version_ids)))
            db.commit()

    async def _discard_previous_attempt(self, task_id: str) -> None:
        with SessionLocal() as db:
            task = db.get(IngestionTask, task_id)
            version_id = task.index_version_id if task else None
            if not version_id:
                return
            kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "default"))
            if kb and kb.active_index_version_id == version_id:
                return
            version = db.get(IndexVersion, version_id)
        if version and version.status == "building":
            await self._remove_versions([version])
        with SessionLocal() as db:
            task = db.get(IngestionTask, task_id)
            if task:
                task.index_version_id = None
                db.commit()

    def _document_chunks(
        self, version: IndexVersion, document_id: str, name: str
    ) -> list[ChunkData]:
        with SessionLocal() as db:
            rows = db.scalars(
                select(Chunk)
                .where(Chunk.index_version_id == version.id, Chunk.document_id == document_id)
                .order_by(Chunk.ordinal)
            ).all()
            return [
                ChunkData(
                    id=row.id,
                    document_id=row.document_id,
                    document_name=name,
                    ordinal=row.ordinal,
                    text=row.text,
                    page_start=row.page_start,
                    page_end=row.page_end,
                    section_path=row.section_path,
                    char_start=row.char_start,
                    char_end=row.char_end,
                    token_count=row.token_count,
                )
                for row in rows
            ]

    async def process(self, task_id: str) -> None:
        version_id = str(uuid.uuid4())
        collection = f"kb_default__iv_{version_id}"
        bm25_relative = Path("indexes") / "bm25" / version_id
        task_type = "ingest"
        try:
            await self._discard_previous_attempt(task_id)
            with SessionLocal() as db:
                task = db.get(IngestionTask, task_id)
                if not task or not task.document_id:
                    raise RuntimeError("任务或关联文档不存在")
                task_type = task.task_type
                current = db.get(Document, task.document_id)
                if not current:
                    raise RuntimeError("任务关联的文档不存在")
                source = self.settings.data_dir / "documents" / current.storage_key
                if task_type != "delete" and not source.is_file():
                    raise PDFParseError("原始 PDF 文件不可用，请重新上传")
                kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "default"))
                if not kb:
                    kb = KnowledgeBase(name="default")
                    db.add(kb)
                    db.flush()
                previous = (
                    db.get(IndexVersion, kb.active_index_version_id)
                    if kb.active_index_version_id
                    else None
                )
                version = IndexVersion(
                    id=version_id,
                    knowledge_base_id=kb.id,
                    parser_version=self.settings.parser_version,
                    chunking_version=self.settings.chunking_version,
                    embedding_provider=self.settings.embedding_provider,
                    embedding_model=self.settings.embedding_model,
                    embedding_dimension=self.settings.embedding_dimensions,
                    configuration=snapshot_configuration(self.settings),
                    qdrant_collection=collection,
                    bm25_path=bm25_relative.as_posix(),
                )
                task.index_version_id = version_id
                task.error_code = None
                task.error_message = None
                task.checkpoint = {
                    **(task.checkpoint or {}),
                    "document_id": current.id,
                    "document_name": current.name,
                }
                db.add(version)
                documents = []
                if previous:
                    documents = db.scalars(
                        select(Document)
                        .join(
                            IndexVersionDocument,
                            IndexVersionDocument.document_id == Document.id,
                        )
                        .where(
                            IndexVersionDocument.index_version_id == previous.id,
                            Document.status == "ready",
                        )
                        .order_by(Document.created_at, Document.id)
                    ).all()
                if task_type != "delete" and current.id not in {item.id for item in documents}:
                    documents.append(current)
                document_infos = [
                    {
                        "id": document.id,
                        "name": document.name,
                        "sha256": document.content_sha256,
                        "storage_key": document.storage_key,
                        "page_count": document.page_count,
                    }
                    for document in documents
                ]
                db.commit()

            if task_type == "delete" and not document_infos:
                with SessionLocal() as db:
                    version = db.get(IndexVersion, version_id)
                    task = db.get(IngestionTask, task_id)
                    kb = db.get(KnowledgeBase, version.knowledge_base_id)
                    previous_id = kb.active_index_version_id
                    if previous_id:
                        previous = db.get(IndexVersion, previous_id)
                        if previous:
                            previous.status = "retired"
                    kb.active_index_version_id = None
                    task.index_version_id = None
                    db.delete(version)
                    db.commit()
                await self._finish_delete(task_id)
                return

            self._set_stage(task_id, "parsing")
            all_chunks: list[ChunkData] = []
            pages_by_document: dict[str, list] = {}
            counts: dict[str, int] = {}
            page_counts: dict[str, int] = {}
            vectors_by_chunk: dict[str, list[float]] = {}
            reused_document_ids: list[str] = []
            parsed_dir = Path(self.settings.data_dir) / "parsed" / version_id
            parsed_dir.mkdir(parents=True, exist_ok=True)
            for info in document_infos:
                reused = self._document_chunks(previous, info["id"], info["name"]) if (
                    previous and previous.configuration == snapshot_configuration(self.settings)
                ) else []
                if reused:
                    all_chunks.extend(reused)
                    counts[info["id"]] = len(reused)
                    page_counts[info["id"]] = info["page_count"] or max(
                        chunk.page_end for chunk in reused
                    )
                    reused_document_ids.append(info["id"])
                    vectors_by_chunk.update(
                        await self.store.vectors_for_chunks(
                            previous.qdrant_collection,
                            previous.id,
                            [chunk.id for chunk in reused],
                        )
                    )
                    old_parsed = (
                        Path(self.settings.data_dir)
                        / "parsed"
                        / previous.id
                        / f"{info['id']}.json"
                    )
                    if old_parsed.is_file():
                        shutil.copyfile(old_parsed, parsed_dir / f"{info['id']}.json")
                    continue

                path = Path(self.settings.data_dir) / "documents" / info["storage_key"]
                pages = await asyncio.to_thread(parse_pdf, path, self.settings.max_pdf_pages)
                pages_by_document[info["id"]] = pages
                chunks = chunk_pages(
                    pages,
                    content_sha256=info["sha256"],
                    document_id=info["id"],
                    document_name=info["name"],
                    version=self.settings.chunking_version,
                    target_chars=self.settings.chunk_target_chars,
                    overlap_chars=self.settings.chunk_overlap_chars,
                    min_chars=self.settings.chunk_min_chars,
                )
                counts[info["id"]] = len(chunks)
                page_counts[info["id"]] = len(pages)
                all_chunks.extend(chunks)
                (parsed_dir / f"{info['id']}.json").write_text(
                    json.dumps([page.__dict__ for page in pages], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            with SessionLocal() as db:
                for chunk in all_chunks:
                    db.add(
                        Chunk(
                            id=chunk.id,
                            index_version_id=version_id,
                            document_id=chunk.document_id,
                            ordinal=chunk.ordinal,
                            text=chunk.text,
                            page_start=chunk.page_start,
                            page_end=chunk.page_end,
                            section_path=chunk.section_path,
                            char_start=chunk.char_start,
                            char_end=chunk.char_end,
                            token_count=chunk.token_count,
                        )
                    )
                for info in document_infos:
                    db.add(
                        IndexVersionDocument(
                            index_version_id=version_id,
                            document_id=info["id"],
                            content_sha256=info["sha256"],
                            chunk_count=counts[info["id"]],
                        )
                    )
                db.commit()

            new_chunks = [chunk for chunk in all_chunks if chunk.id not in vectors_by_chunk]
            if new_chunks:
                self._set_stage(task_id, "embedding")
                embedder = EmbeddingClient(self.settings)
                try:
                    new_vectors = await embedder.embed([chunk.text for chunk in new_chunks])
                finally:
                    await embedder.close()
                vectors_by_chunk.update(
                    {
                        chunk.id: vector
                        for chunk, vector in zip(new_chunks, new_vectors, strict=True)
                    }
                )
            vectors = [vectors_by_chunk[chunk.id] for chunk in all_chunks]

            self._set_stage(task_id, "indexing")
            await self.store.create_version(
                collection,
                version_id,
                all_chunks,
                vectors,
                self.settings.embedding_dimensions,
            )
            bm25 = BM25Index.build(all_chunks)
            await asyncio.to_thread(bm25.save, Path(self.settings.data_dir) / bm25_relative)
            vector_ids = await self.store.chunk_ids(collection)
            bm25_ids = {chunk.id for chunk in bm25.chunks}
            sqlite_ids = {chunk.id for chunk in all_chunks}
            if (
                vector_ids != bm25_ids
                or vector_ids != sqlite_ids
                or len(vector_ids) != len(all_chunks)
            ):
                raise RuntimeError("SQLite、Qdrant 与 BM25 的分块一致性检查失败")

            self._set_stage(task_id, "publishing")
            with SessionLocal() as db:
                version = db.get(IndexVersion, version_id)
                kb = db.get(KnowledgeBase, version.knowledge_base_id)
                previous_id = kb.active_index_version_id
                if previous_id and previous_id != version_id:
                    previous_version = db.get(IndexVersion, previous_id)
                    if previous_version:
                        previous_version.status = "retired"
                version.status = "ready"
                version.chunk_count = len(all_chunks)
                version.published_at = utcnow()
                kb.active_index_version_id = version_id
                for info in document_infos:
                    document = db.get(Document, info["id"])
                    document.status = "ready"
                    document.page_count = page_counts[info["id"]]
                    document.chunk_count = counts[info["id"]]
                    document.index_version_id = version_id
                    document.failure_stage = None
                    document.failure_message = None
                task = db.get(IngestionTask, task_id)
                task.checkpoint = {
                    **(task.checkpoint or {}),
                    "chunk_count": len(all_chunks),
                    "index_version_id": version_id,
                    "reused_document_ids": reused_document_ids,
                    "embedded_document_ids": [
                        info["id"]
                        for info in document_infos
                        if info["id"] not in reused_document_ids
                    ],
                }
                if task_type == "delete":
                    task.stage = "deleting_source"
                else:
                    task.status = "succeeded"
                    task.stage = "published"
                    task.lease_expires_at = None
                db.commit()
            if task_type == "delete":
                await self._finish_delete(task_id)
        except Exception as exc:
            await self._mark_failed(task_id, version_id, exc)

    async def _finish_delete(self, task_id: str) -> None:
        with SessionLocal() as db:
            task = db.get(IngestionTask, task_id)
            document_id = task.document_id
            document = db.get(Document, document_id) if document_id else None
            if not document:
                raise RuntimeError("待删除文档不存在")
            storage_key = document.storage_key
            checkpoint = dict(task.checkpoint or {})
            versions = db.scalars(
                select(IndexVersion)
                .join(
                    IndexVersionDocument,
                    IndexVersionDocument.index_version_id == IndexVersion.id,
                )
                .where(IndexVersionDocument.document_id == document_id)
            ).all()
        await self._remove_versions(versions)
        with SessionLocal() as db:
            task = db.get(IngestionTask, task_id)
            document = db.get(Document, document_id)
            tasks = db.scalars(
                select(IngestionTask).where(IngestionTask.document_id == document_id)
            ).all()
            for item in tasks:
                item.document_id = None
                item.checkpoint = {**(item.checkpoint or {}), **checkpoint}
            task.status = "succeeded"
            task.stage = "deleted"
            task.lease_expires_at = None
            task.checkpoint = checkpoint
            db.delete(document)
            db.commit()
        source = self.settings.data_dir / "documents" / storage_key
        source.unlink(missing_ok=True)

    async def cleanup_retired_versions(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(
            seconds=self.settings.retired_index_retention_seconds
        )
        with SessionLocal() as db:
            kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "default"))
            versions = db.scalars(
                select(IndexVersion).where(IndexVersion.status == "retired")
            ).all()
            expired = []
            for version in versions:
                if kb and kb.active_index_version_id == version.id:
                    continue
                updated_at = version.updated_at
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=UTC)
                if updated_at <= cutoff:
                    expired.append(version)
        await self._remove_versions(expired)

    async def _mark_failed(self, task_id: str, version_id: str, exc: Exception) -> None:
        if isinstance(exc, PDFParseError | ModelServiceError):
            message = str(exc)
            code = (
                "DOCUMENT_PARSE_FAILED" if isinstance(exc, PDFParseError) else "MODEL_UNAVAILABLE"
            )
        elif isinstance(exc, RuntimeError) and "一致性" in str(exc):
            message = str(exc)
            code = "INDEX_CONSISTENCY_FAILED"
        else:
            message = "文档处理失败，请检查文件和服务状态后重试"
            code = "INGESTION_FAILED"
        with SessionLocal() as db:
            task = db.get(IngestionTask, task_id)
            if task:
                task.status = "failed"
                task.error_code = code
                task.error_message = message
                task.lease_expires_at = None
                document = db.get(Document, task.document_id) if task.document_id else None
                if document:
                    document.status = "deleting" if task.task_type == "delete" else (
                        "ready" if task.task_type == "reindex" else "failed"
                    )
                    document.failure_stage = task.stage
                    document.failure_message = message
            version = db.get(IndexVersion, version_id)
            if version and version.status == "building":
                version.status = "failed"
            db.commit()
        logger.exception("Ingestion task %s failed: %s", task_id, code)

    async def close(self) -> None:
        await self.store.close()


async def worker_loop(once: bool = False) -> None:
    settings = Settings()
    settings.ensure_directories()
    service = IngestionService(settings)
    last_cleanup = 0.0
    try:
        while True:
            settings = Settings()
            settings.ensure_directories()
            service.settings = settings
            service.recover_expired_tasks()
            task_id = await asyncio.to_thread(service.claim_next)
            if task_id:
                await service.process(task_id)
                await service.cleanup_retired_versions()
                last_cleanup = asyncio.get_running_loop().time()
            elif once:
                return
            else:
                now = asyncio.get_running_loop().time()
                if now - last_cleanup >= 60:
                    await service.cleanup_retired_versions()
                    last_cleanup = now
                await asyncio.sleep(1)
    finally:
        await service.close()
