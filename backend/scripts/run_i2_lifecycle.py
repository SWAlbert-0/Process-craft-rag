import argparse
import io
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).parents[2]
EVIDENCE_DIR = ROOT / "docs" / "评估记录" / "I2"
RAW_OUTPUT = EVIDENCE_DIR / "原始输出.json"
QUESTION_SET = EVIDENCE_DIR / "测试题集-v1.json"
OUTPUT = EVIDENCE_DIR / "管理链路.json"


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def request(client: httpx.Client, method: str, path: str, **kwargs) -> dict:
    response = client.request(method, path, **kwargs)
    if response.status_code >= 400:
        raise RuntimeError(
            f"{method} {path} returned HTTP {response.status_code}: {response.text[:300]}"
        )
    return response.json() if response.content else {}


def expected_error(
    client: httpx.Client, method: str, path: str, status: int, code: str, **kwargs
) -> dict:
    response = client.request(method, path, **kwargs)
    payload = response.json()
    actual_code = payload.get("error", {}).get("code")
    if response.status_code != status or actual_code != code:
        raise RuntimeError(
            f"Expected HTTP {status}/{code}, got "
            f"{response.status_code}/{actual_code}: {response.text}"
        )
    return {"http_status": response.status_code, "error_code": actual_code}


def wait_health(client: httpx.Client) -> None:
    deadline = time.monotonic() + 120
    while True:
        try:
            health = request(client, "GET", "/health")
            if health["status"] == "ready":
                return
        except (RuntimeError, httpx.HTTPError):
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("API did not become ready within 120 seconds")
        time.sleep(1)


def documents_by_hash(client: httpx.Client) -> dict[str, dict]:
    items = request(client, "GET", "/documents", params={"page_size": 100})["items"]
    return {item["content_sha256"]: item for item in items}


def wait_document(client: httpx.Client, document_id: str, targets: set[str]) -> dict:
    deadline = time.monotonic() + 3600
    while True:
        document = request(client, "GET", f"/documents/{document_id}")
        if document["status"] in targets:
            return document
        if time.monotonic() > deadline:
            raise TimeoutError(f"Document {document_id} did not reach {sorted(targets)}")
        time.sleep(1)


def wait_task(client: httpx.Client, task_id: str, targets: set[str]) -> dict:
    deadline = time.monotonic() + 3600
    while True:
        task = request(client, "GET", f"/ingestion-tasks/{task_id}")
        if task["status"] in targets:
            return task
        if time.monotonic() > deadline:
            raise TimeoutError(f"Task {task_id} did not reach {sorted(targets)}")
        time.sleep(1)


def upload(client: httpx.Client, path: Path) -> dict:
    with path.open("rb") as handle:
        return request(
            client,
            "POST",
            "/documents",
            files={"file": (path.name, handle, "application/pdf")},
        )


def delete_ready_document(client: httpx.Client, document_id: str) -> dict:
    result = request(client, "DELETE", f"/documents/{document_id}")
    task = wait_task(client, result["task_id"], {"succeeded", "failed"})
    if task["status"] != "succeeded" or task["stage"] != "deleted":
        raise RuntimeError(f"Delete task failed: {task}")
    expected_error(client, "GET", f"/documents/{document_id}", 404, "NOT_FOUND")
    return {"response": result, "task": task}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Exercise I2 lifecycle operations on real Docker services"
    )
    parser.add_argument("--api", default=os.getenv("API_BASE_URL", "http://127.0.0.1:8000/api/v1"))
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    raw = json.loads(RAW_OUTPUT.read_text(encoding="utf-8"))
    question_set = json.loads(QUESTION_SET.read_text(encoding="utf-8"))
    metadata = question_set["documents"]
    evidence = {
        "run_id": raw["run_id"],
        "started_at": timestamp(),
        "api_base_url": args.api,
        "evaluation_scope": "Real Docker lifecycle development acceptance",
        "events": {},
    }

    def save() -> None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")

    with httpx.Client(base_url=args.api, timeout=240) as client:
        wait_health(client)
        initial = documents_by_hash(client)
        core = {key: initial[item["sha256"]] for key, item in metadata.items()}
        if any(document["status"] != "ready" for document in core.values()):
            raise RuntimeError("All core documents must be ready before lifecycle acceptance")
        initial_versions = {document["index_version_id"] for document in core.values()}
        if len(initial_versions) != 1:
            raise RuntimeError("Core documents must start on one snapshot")
        evidence["initial_documents"] = core
        evidence["non_sensitive_settings"] = request(client, "GET", "/settings")
        save()

        reindex_response = request(client, "POST", f"/documents/{core['A4']['id']}/reindex")
        reindex_task = wait_task(client, reindex_response["task_id"], {"succeeded", "failed"})
        if reindex_task["status"] != "succeeded":
            raise RuntimeError(f"Reindex failed: {reindex_task}")
        after_reindex = documents_by_hash(client)
        reindexed = {key: after_reindex[item["sha256"]] for key, item in metadata.items()}
        reindexed_versions = {document["index_version_id"] for document in reindexed.values()}
        if len(reindexed_versions) != 1 or reindexed_versions == initial_versions:
            raise RuntimeError(
                "Reindex did not atomically move all core documents to a new snapshot"
            )
        expected_reuse = {document["id"] for document in core.values()}
        actual_reuse = set(reindex_task["checkpoint"].get("reused_document_ids", []))
        if actual_reuse != expected_reuse or reindex_task["checkpoint"].get(
            "embedded_document_ids"
        ):
            raise RuntimeError(f"Unchanged document vectors were not fully reused: {reindex_task}")
        evidence["events"]["reindex"] = {
            "before_version_ids": sorted(initial_versions),
            "after_version_ids": sorted(reindexed_versions),
            "task": reindex_task,
            "documents": reindexed,
        }
        save()
        print(f"Reindex: published {next(iter(reindexed_versions))}; all vectors reused")

        a2_answer = next(
            (
                result
                for result in raw["results"]
                if result["question"]["question_id"] == "I2-A2-03"
            ),
            None,
        )
        conversation_id = a2_answer["conversation_id"] if a2_answer else None
        before_messages = (
            request(client, "GET", f"/conversations/{conversation_id}/messages")
            if conversation_id
            else {"items": []}
        )
        a2_id = core["A2"]["id"]
        delete_response = request(client, "DELETE", f"/documents/{a2_id}")
        deleting_document = request(client, "GET", f"/documents/{a2_id}")
        scoped_conversation = request(
            client,
            "POST",
            "/conversations",
            json={"title": "I2 deleting-document scope", "document_ids": [a2_id]},
        )
        scope_error = expected_error(
            client,
            "POST",
            f"/conversations/{scoped_conversation['id']}/messages",
            409,
            "DOCUMENT_NOT_READY",
            json={"content": "Must not search a deleting document", "document_ids": [a2_id]},
        )
        delete_task = wait_task(client, delete_response["task_id"], {"succeeded", "failed"})
        if delete_task["status"] != "succeeded" or delete_task["document_id"] is not None:
            raise RuntimeError(
                f"Published document deletion did not finish correctly: {delete_task}"
            )
        not_found = expected_error(client, "GET", f"/documents/{a2_id}", 404, "NOT_FOUND")
        source_not_found = expected_error(
            client, "GET", f"/documents/{a2_id}/content", 404, "NOT_FOUND"
        )
        after_messages = (
            request(client, "GET", f"/conversations/{conversation_id}/messages")
            if conversation_id
            else {"items": []}
        )
        old_citations = [
            citation
            for message in after_messages["items"]
            if message["role"] == "assistant"
            for citation in message["citations"]
            if citation["document_id"] == a2_id
        ]
        if conversation_id and (
            not old_citations
            or any(citation["source_available"] is not False for citation in old_citations)
        ):
            raise RuntimeError(
                "Historical A2 citations were not preserved as unavailable snapshots"
            )
        evidence["events"]["delete_published"] = {
            "document_id": a2_id,
            "deleting_document": deleting_document,
            "scope_rejection": scope_error,
            "task": delete_task,
            "document_after": not_found,
            "source_after": source_not_found,
            "conversation_id": conversation_id,
            "historical_citation_check": "passed" if conversation_id else "blocked_llm_401",
            "citations_before": [
                citation
                for message in before_messages["items"]
                if message["role"] == "assistant"
                for citation in message["citations"]
                if citation["document_id"] == a2_id
            ],
            "citations_after": old_citations,
        }
        save()
        print("Delete: scope blocked, source removed, historical citations preserved")

        a4_path = (EVIDENCE_DIR / metadata["A4"]["path"]).resolve()
        with a4_path.open("rb") as handle:
            duplicate = expected_error(
                client,
                "POST",
                "/documents",
                409,
                "DUPLICATE_DOCUMENT",
                files={"file": (a4_path.name, handle, "application/pdf")},
            )
        corrupt_response = request(
            client,
            "POST",
            "/documents",
            files={
                "file": (
                    "i2-corrupt.pdf",
                    io.BytesIO(b"%PDF-1.4\nnot a valid PDF body"),
                    "application/pdf",
                )
            },
        )
        corrupt_id = corrupt_response["document"]["id"]
        corrupt_failed = wait_document(client, corrupt_id, {"failed"})
        request(client, "POST", f"/documents/{corrupt_id}/retry")
        retry_failed = wait_document(client, corrupt_id, {"failed"})
        if retry_failed["task_id"] == corrupt_failed["task_id"]:
            raise RuntimeError("Retry did not create a new task")
        client.delete(f"/documents/{corrupt_id}").raise_for_status()
        corrupt_deleted = expected_error(
            client, "GET", f"/documents/{corrupt_id}", 404, "NOT_FOUND"
        )
        evidence["events"]["failure_and_duplicate"] = {
            "duplicate": duplicate,
            "corrupt_initial": corrupt_failed,
            "corrupt_retry": retry_failed,
            "corrupt_deleted": corrupt_deleted,
        }
        save()
        print("Failure handling: duplicate rejected; corrupt PDF failed, retried, and deleted")

        restore_response = upload(client, (EVIDENCE_DIR / metadata["A2"]["path"]).resolve())
        restored_a2 = wait_document(client, restore_response["document"]["id"], {"ready", "failed"})
        if restored_a2["status"] != "ready" or restored_a2["id"] == a2_id:
            raise RuntimeError(f"A2 restoration failed: {restored_a2}")
        restored_all = documents_by_hash(client)
        restored_core = {key: restored_all[item["sha256"]] for key, item in metadata.items()}
        restored_versions = {document["index_version_id"] for document in restored_core.values()}
        if len(restored_versions) != 1:
            raise RuntimeError("Restored core documents do not share one snapshot")
        evidence["events"]["restore_a2"] = {
            "previous_document_id": a2_id,
            "document": restored_a2,
            "active_version_ids": sorted(restored_versions),
            "documents": restored_core,
        }
        save()
        print(f"A2 restored as {restored_a2['id']}")

        final_documents = request(client, "GET", "/documents", params={"page_size": 100})
        evidence["final_documents"] = final_documents["items"]
        evidence["finished_at"] = timestamp()
        save()


if __name__ == "__main__":
    main()
