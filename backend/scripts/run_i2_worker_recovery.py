import argparse
import hashlib
import json
import os
import time

import httpx
from run_i2_lifecycle import (
    EVIDENCE_DIR,
    ROOT,
    delete_ready_document,
    documents_by_hash,
    request,
    timestamp,
    upload,
    wait_document,
    wait_health,
)

A5_PATH = ROOT / "docs" / "样例文件" / "04-鲁棒性与压力测试" / "nistir-7734-process-planning.pdf"
STATE_PATH = ROOT / "data" / "i2-worker-recovery.json"
MANAGEMENT_OUTPUT = EVIDENCE_DIR / "管理链路.json"


def save_state(payload: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def prepare(client: httpx.Client) -> None:
    content_sha256 = hashlib.sha256(A5_PATH.read_bytes()).hexdigest()
    existing = documents_by_hash(client).get(content_sha256)
    if existing:
        if existing["status"] != "ready":
            raise RuntimeError(f"Existing A5 is not ready for recovery setup: {existing}")
        delete_ready_document(client, existing["id"])
    response = upload(client, A5_PATH)
    document_id = response["document"]["id"]
    task_id = response["task_id"]
    state = {
        "document_id": document_id,
        "task_id": task_id,
        "content_sha256": content_sha256,
        "uploaded_at": timestamp(),
    }
    save_state(state)
    deadline = time.monotonic() + 120
    while True:
        task = request(client, "GET", f"/ingestion-tasks/{task_id}")
        if task["status"] == "running":
            state["running_at"] = timestamp()
            state["running_task"] = task
            save_state(state)
            print(f"A5 running: stop the Worker now; task={task_id}")
            return
        if task["status"] != "queued" or time.monotonic() > deadline:
            raise RuntimeError(f"A5 did not enter running state: {task}")
        time.sleep(0.02)


def mark_stopped(client: httpx.Client) -> None:
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    state["worker_stopped_at"] = timestamp()
    state["task_while_stopped"] = request(client, "GET", f"/ingestion-tasks/{state['task_id']}")
    save_state(state)
    print("Recorded interrupted task while the Worker is stopped")


def finish(client: httpx.Client) -> None:
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    state["worker_started_at"] = timestamp()
    document = wait_document(client, state["document_id"], {"ready", "failed"})
    task = request(client, "GET", f"/ingestion-tasks/{state['task_id']}")
    if document["status"] != "ready" or task["status"] != "succeeded" or task["attempts"] < 2:
        save_state(state)
        raise RuntimeError(f"Worker recovery failed: document={document}, task={task}")
    cleanup = delete_ready_document(client, document["id"])
    state.update({"recovered_document": document, "recovered_task": task, "cleanup": cleanup})
    save_state(state)
    evidence = json.loads(MANAGEMENT_OUTPUT.read_text(encoding="utf-8"))
    evidence["events"]["worker_restart"] = state
    evidence["final_documents"] = request(client, "GET", "/documents", params={"page_size": 100})[
        "items"
    ]
    evidence["finished_at"] = timestamp()
    MANAGEMENT_OUTPUT.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    STATE_PATH.unlink()
    print(f"Worker restart passed: task recovered with {task['attempts']} attempts")


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare or verify a real I2 Worker interruption")
    parser.add_argument("phase", choices=["prepare", "mark-stopped", "finish"])
    parser.add_argument("--api", default=os.getenv("API_BASE_URL", "http://127.0.0.1:8000/api/v1"))
    args = parser.parse_args()
    with httpx.Client(base_url=args.api, timeout=240) as client:
        wait_health(client)
        if args.phase == "prepare":
            prepare(client)
        elif args.phase == "mark-stopped":
            mark_stopped(client)
        else:
            finish(client)


if __name__ == "__main__":
    main()
