import argparse
import hashlib
import json
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).parents[2]
EVIDENCE_DIR = ROOT / "docs" / "评估记录" / "I2"
QUESTION_SET = EVIDENCE_DIR / "测试题集-v1.json"
RAW_OUTPUT = EVIDENCE_DIR / "原始输出.json"
SELECTED_QUESTIONS = {
    "I2-A1-02",
    "I2-A1-11",
    "I1-04",
    "I1-07",
    "I2-A4-09",
    "I2-A2-03",
    "I2-A2-08",
}


def request(client: httpx.Client, method: str, path: str, **kwargs) -> dict:
    response = client.request(method, path, **kwargs)
    if response.status_code >= 400:
        raise RuntimeError(
            f"{method} {path} returned HTTP {response.status_code}: {response.text[:300]}"
        )
    return response.json() if response.content else {}


def wait_ready(client: httpx.Client, document: dict, name: str) -> dict:
    deadline = time.monotonic() + 3600
    while document["status"] not in {"ready", "failed"}:
        if time.monotonic() > deadline:
            raise TimeoutError(f"{name} ingestion did not finish within 60 minutes")
        time.sleep(2)
        document = request(client, "GET", f"/documents/{document['id']}")
    if document["status"] != "ready":
        raise RuntimeError(f"{name} ingestion failed: {document['failure_message']}")
    return document


def ensure_document(client: httpx.Client, key: str, metadata: dict) -> dict:
    path = (EVIDENCE_DIR / metadata["path"]).resolve()
    content_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    if content_sha256 != metadata["sha256"]:
        raise RuntimeError(f"{key} SHA-256 does not match the frozen question set")
    documents = request(client, "GET", "/documents", params={"page_size": 100})["items"]
    document = next((item for item in documents if item["content_sha256"] == content_sha256), None)
    if document is None:
        with path.open("rb") as handle:
            result = request(
                client,
                "POST",
                "/documents",
                files={"file": (path.name, handle, "application/pdf")},
            )
        document = result["document"]
    document = wait_ready(client, document, key)
    print(f"{key}: ready, {document['page_count']} pages, {document['chunk_count']} chunks")
    return document


def all_chunks(client: httpx.Client, document_id: str) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        result = request(
            client,
            "GET",
            f"/documents/{document_id}/chunks",
            params={"page": page, "page_size": 100},
        )
        items.extend(result["items"])
        if len(items) >= result["total"]:
            return items
        page += 1


def save_output(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run representative I2 questions against a real API"
    )
    parser.add_argument("--api", default=os.getenv("API_BASE_URL", "http://127.0.0.1:8000/api/v1"))
    parser.add_argument("--output", type=Path, default=RAW_OUTPUT)
    args = parser.parse_args()
    question_set = json.loads(QUESTION_SET.read_text(encoding="utf-8"))
    questions = [q for q in question_set["questions"] if q["question_id"] in SELECTED_QUESTIONS]
    if len(questions) != len(SELECTED_QUESTIONS):
        raise RuntimeError("The representative I2 question selection is incomplete")

    run_id = str(uuid.uuid4())
    started_at = datetime.now(UTC).isoformat()
    records: list[dict] = []
    with httpx.Client(base_url=args.api, timeout=240) as client:
        health = request(client, "GET", "/health")
        if health["status"] != "ready":
            raise RuntimeError(f"API dependencies are not ready: {health}")
        documents = {
            key: ensure_document(client, key, metadata)
            for key, metadata in question_set["documents"].items()
        }
        documents = {
            key: request(client, "GET", f"/documents/{document['id']}")
            for key, document in documents.items()
        }
        version_ids = {document["index_version_id"] for document in documents.values()}
        if len(version_ids) != 1:
            raise RuntimeError(f"Core documents do not share one active snapshot: {version_ids}")
        settings = request(client, "GET", "/settings")
        chunks = {key: all_chunks(client, document["id"]) for key, document in documents.items()}
        chunk_by_id = {
            chunk["id"]: chunk for document_chunks in chunks.values() for chunk in document_chunks
        }
        payload = {
            "run_id": run_id,
            "started_at": started_at,
            "api_base_url": args.api,
            "dataset_id": question_set["dataset_id"],
            "dataset_version": question_set["version"],
            "evaluation_scope": (
                "I2 development check: 7 representative questions, "
                "not the full 30-question formal evaluation"
            ),
            "annotation_method": question_set["annotation_method"],
            "documents": documents,
            "active_index_version_id": next(iter(version_ids)),
            "non_sensitive_settings": settings,
            "results": records,
        }
        save_output(args.output, payload)

        for question in questions:
            document_ids = [documents[key]["id"] for key in question["document_keys"]]
            conversation = request(
                client,
                "POST",
                "/conversations",
                json={
                    "title": question["question_id"],
                    "mode": question["mode"],
                    "document_ids": document_ids,
                },
            )
            relevant_chunks = {}
            for key in question["document_keys"]:
                expected_pages = question.get("expected_pages_by_document", {}).get(
                    key, question["expected_pages"] if key == question["document_key"] else []
                )
                relevant_chunks[key] = [
                    chunk["id"]
                    for chunk in chunks[key]
                    if any(
                        chunk["page_start"] <= page <= chunk["page_end"] for page in expected_pages
                    )
                ]
            started = time.perf_counter()
            answer = request(
                client,
                "POST",
                f"/conversations/{conversation['id']}/messages",
                json={
                    "content": question["question"],
                    "mode": question["mode"],
                    "document_ids": document_ids,
                    "client_request_id": f"{run_id}-{question['question_id']}",
                },
            )
            diagnostics = answer["retrieval_diagnostics"]
            citations = answer["citations"]
            expected_by_document = question.get("expected_pages_by_document") or {
                question["document_key"]: question["expected_pages"]
            }
            expected_page_checks = {}
            for key, expected_pages in expected_by_document.items():
                actual_pages = {
                    page
                    for citation in citations
                    if citation["document_id"] == documents[key]["id"]
                    for page in range(citation["page_start"], citation["page_end"] + 1)
                }
                expected_page_checks[key] = {
                    "expected_pages": expected_pages,
                    "actual_pages": sorted(actual_pages),
                    "hit": bool(actual_pages & set(expected_pages)) if expected_pages else None,
                }
            checks = {
                "both_retrieval_routes_nonempty": bool(diagnostics["dense"])
                and bool(diagnostics["sparse"]),
                "fusion_and_rerank_nonempty": bool(diagnostics["fusion"])
                and bool(diagnostics["rerank"]),
                "citation_snapshots_match_chunks": all(
                    citation["chunk_id"] in chunk_by_id
                    and citation["excerpt"] == chunk_by_id[citation["chunk_id"]]["text"]
                    for citation in citations
                ),
                "expected_page_cited_by_document": expected_page_checks,
                "refusal_flag_when_required": answer.get("insufficient_evidence") is True
                if question["should_refuse"]
                else None,
                "single_active_snapshot": answer["run_config"]["index_version_id"]
                == next(iter(version_ids)),
            }
            records.append(
                {
                    "question": question,
                    "conversation_id": conversation["id"],
                    "relevant_chunk_ids_from_annotated_pages": relevant_chunks,
                    "answer": answer,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                    "automated_checks": checks,
                    "manual_review": {
                        "status": "pending",
                        "correctness": None,
                        "completeness": None,
                        "citation_correctness": None,
                        "expression": None,
                        "serious_failure": None,
                        "notes": "",
                    },
                }
            )
            save_output(args.output, payload)
            print(f"{question['question_id']}: saved; manual review pending")

        payload["finished_at"] = datetime.now(UTC).isoformat()
        save_output(args.output, payload)


if __name__ == "__main__":
    main()
