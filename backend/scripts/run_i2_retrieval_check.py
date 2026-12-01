import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from app.config import Settings
from app.db import SessionLocal
from app.models import Document
from app.services.rag import RAGService
from app.services.runtime_settings import public_settings
from scripts.run_i2_acceptance import SELECTED_QUESTIONS

ROOT = Path(__file__).parents[2]
EVIDENCE_DIR = ROOT / "docs" / "评估记录" / "I2"
QUESTION_SET = EVIDENCE_DIR / "测试题集-v1.json"
OUTPUT = EVIDENCE_DIR / "检索核查.json"


async def main() -> None:
    question_set = json.loads(QUESTION_SET.read_text(encoding="utf-8"))
    questions = [
        question
        for question in question_set["questions"]
        if question["question_id"] in SELECTED_QUESTIONS
    ]
    settings = Settings()
    service = RAGService(settings)
    results = []
    with SessionLocal() as db:
        version = service.active_version(db)
        documents = {}
        for key, metadata in question_set["documents"].items():
            document = db.scalar(
                select(Document).where(Document.content_sha256 == metadata["sha256"])
            )
            if not document or document.status != "ready":
                raise RuntimeError(f"{key} is not ready")
            documents[key] = document
        for question in questions:
            document_ids = [documents[key].id for key in question["document_keys"]]
            validated_ids = service.validate_document_filter(db, version, document_ids)
            items, diagnostics = await service._retrieve(
                question["question"], version, validated_ids
            )
            if diagnostics["index_version_id"] != version.id:
                raise RuntimeError("Retrieval crossed snapshot boundaries")
            allowed = set(document_ids)
            if any(
                candidate["document_id"] not in allowed
                for stage in ("dense", "sparse", "fusion", "rerank")
                for candidate in diagnostics[stage]
            ):
                raise RuntimeError("Retrieval escaped the requested document scope")
            results.append(
                {
                    "question_id": question["question_id"],
                    "question": question["question"],
                    "document_ids": document_ids,
                    "index_version_id": version.id,
                    "diagnostics": diagnostics,
                    "context": [item.citation for item in items],
                    "automated_checks": {
                        "dense_nonempty": bool(diagnostics["dense"]),
                        "sparse_nonempty": bool(diagnostics["sparse"]),
                        "fusion_nonempty": bool(diagnostics["fusion"]),
                        "rerank_nonempty": bool(diagnostics["rerank"]),
                        "scope_is_valid": True,
                        "single_active_snapshot": True,
                    },
                    "manual_answer_review": "not_run_llm_401",
                }
            )
            print(f"{question['question_id']}: retrieval saved; generation not run")
    OUTPUT.write_text(
        json.dumps(
            {
                "started_at": datetime.now(UTC).isoformat(),
                "evaluation_scope": (
                    "Seven-question real retrieval check; no LLM generation or answer scoring"
                ),
                "active_index_version_id": version.id,
                "non_sensitive_settings": public_settings(settings),
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    asyncio.run(main())
