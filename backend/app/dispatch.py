"""Turn one outbox delivery into the existing index, file, or document job."""

from typing import Any

from app.files import claim_workspace_file_by_id, process_workspace_file, requeue_file
from app.indexing import finish_outbox, process_event
from app.jobs import claim_job_by_id, document_exists, get_job
from app.security import redact
from app.statusbus import publish_index
from app.tracing import span


def handle(event: dict[str, Any]) -> tuple[str, float]:
    kind = event["event_type"]
    with span("worker.handle", event_id=event["id"], event_type=kind, idempotency_key=event.get("idempotency_key")):
        if kind == "page.index.requested":
            return process_event(event)
        if kind == "file.ingest.requested":
            return _file(event)
        if kind == "document.ingest.requested":
            return _document(event)
    finish_outbox(event["id"], "dead", f"Không có handler cho {kind}.")
    return "dead", 0.0


def _file(event: dict[str, Any]) -> tuple[str, float]:
    payload = event["payload"]
    file_id = str(payload.get("file_id") or event["page_id"])
    page_id = str(payload.get("page_id") or "")
    record = claim_workspace_file_by_id(file_id)
    if record is None:
        finish_outbox(event["id"], "done", None)
        return "done", 0.0
    publish_index(page_id, "parsing", "Parsing…", file_id=file_id)
    try:
        with span("document.parse", file_id=file_id):
            process_workspace_file(record)
    except Exception as exc:
        message = redact(str(exc))[:500]
        publish_index(page_id, "failed", "Failed", file_id=file_id)
        if event["attempt"] < event["max_attempts"]:
            requeue_file(file_id)
            finish_outbox(event["id"], "failed", message)
            return "failed", min(600.0, 5.0 * (2 ** max(event["attempt"] - 1, 0)))
        finish_outbox(event["id"], "dead", message)
        return "dead", 0.0
    publish_index(page_id, "indexing", "Indexing…", file_id=file_id)
    finish_outbox(event["id"], "done", None)
    return "done", 0.0


def _document(event: dict[str, Any]) -> tuple[str, float]:
    payload = event["payload"]
    file_hash = str(payload.get("file_hash") or "")
    job_id = str(payload.get("job_id") or event["page_id"])
    if file_hash and document_exists(file_hash):
        finish_outbox(event["id"], "done", None)
        return "done", 0.0
    from app.worker import process_job

    job = claim_job_by_id(job_id)
    if job is None:
        current = get_job(job_id)
        if current and current["status"] in {"ready", "duplicate"}:
            finish_outbox(event["id"], "done", None)
            return "done", 0.0
        if current and current["status"] == "failed":
            finish_outbox(event["id"], "dead", current.get("error"))
            return "dead", 0.0
        finish_outbox(event["id"], "failed", "Job chưa sẵn sàng.")
        return "failed", 30.0
    with span("document.parse", job_id=job["id"], idempotency_key=job.get("idempotency_key")):
        process_job(job)
    current = get_job(job["id"])
    status = current["status"] if current else "failed"
    if status in {"ready", "duplicate"}:
        finish_outbox(event["id"], "done", None)
        return "done", 0.0
    if status == "pending" and event["attempt"] < event["max_attempts"]:
        finish_outbox(event["id"], "failed", (current or {}).get("error"))
        return "failed", min(600.0, 5.0 * (2 ** max(event["attempt"] - 1, 0)))
    finish_outbox(event["id"], "dead", (current or {}).get("error"))
    return "dead", 0.0
