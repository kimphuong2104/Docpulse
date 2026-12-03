"""Worker nạp PDF: nhận job đang chờ, bóc tách, embed, rồi ghi trạng thái."""

import json
import time
from pathlib import Path

from app.ingest import ingest_pdf_file
from app.jobs import claim_job, materialize_job, recover_stuck_jobs, schedule_retry, update_job

_QUOTA_MARKERS = ("hạn mức", "quota", "RESOURCE_EXHAUSTED", "per day")
_RETRY_MARKERS = ("429", "503", "timed out", "Timeout", "temporarily")


def _permanent(exc: BaseException) -> bool:
    text = str(exc)
    return any(marker in text for marker in _QUOTA_MARKERS)


def _retryable(exc: BaseException) -> bool:
    if _permanent(exc):
        return False
    text = str(exc)
    return any(marker in text for marker in _RETRY_MARKERS)


def _backoff(attempt: int) -> float:
    return min(45.0, 5.0 * (3 ** max(attempt - 1, 0)))


def process_job(job: dict) -> None:
    job_id = job["id"]

    def on_stage(stage: str, progress: int) -> None:
        status = stage if stage in {"parsing", "indexing"} else "indexing"
        update_job(job_id, status=status, stage=stage, progress=progress)

    local = ""
    temporary = False
    try:
        local, temporary = materialize_job(job)
        result = ingest_pdf_file(
            local,
            original_filename=job["filename"],
            namespace=job["namespace"],
            on_stage=on_stage,
        )
    except Exception as exc:
        if _retryable(exc) and job["attempt"] < job["max_attempts"]:
            delay = _backoff(job["attempt"])
            schedule_retry(job_id, delay, f"Lần {job['attempt']} lỗi tạm thời, chạy lại sau {delay:.0f}s.")
            print(f"[worker] {job_id} retry in {delay:.0f}s", flush=True)
            return
        update_job(job_id, status="failed", stage="failed", progress=100, error=str(exc)[:500])
        print(f"[worker] {job_id} failed: {exc}", flush=True)
        return
    finally:
        if temporary and local:
            Path(local).unlink(missing_ok=True)

    status = "duplicate" if result["status"] == "duplicate" else "ready"
    update_job(
        job_id,
        status=status,
        stage=status,
        progress=100,
        document_id=result["document_id"],
        chunk_count=result["chunk_count"],
        error=None,
    )
    print(f"[worker] {job_id} {status} chunks={result['chunk_count']}", flush=True)


def _postgres_once() -> None:
    from app.indexing import beat, claim_event, process_event

    from app.files import claim_workspace_file, process_workspace_file

    beat("postgres")
    uploaded = claim_workspace_file()
    if uploaded:
        try:
            process_workspace_file(uploaded)
        except Exception as exc:
            print(f"[worker] file {uploaded['id']} failed: {exc}", flush=True)
        return
    job = claim_job()
    if job:
        try:
            process_job(job)
        except Exception as exc:
            print(f"[worker] crash on {job['id']}: {exc}", flush=True)
        return
    event = claim_event()
    if not event:
        time.sleep(1)
        return
    try:
        process_event(event)
    except Exception as exc:
        print(f"[worker] index crash on {event['id']}: {exc}", flush=True)


def _deliver(channel, method, properties, body) -> None:
    from app.broker import publish_retry, release_publish
    from app.dispatch import handle
    from app.indexing import claim_event_by_id, finish_outbox
    from app.tracing import consume_context, span

    try:
        data = json.loads(body)
        event_id = str(data["event_id"])
    except Exception:
        channel.basic_ack(method.delivery_tag)
        return
    with consume_context(getattr(properties, "headers", None)):
        with span("worker.consume", event_id=event_id):
            event = claim_event_by_id(event_id, redelivered=bool(method.redelivered))
            if event is None:
                channel.basic_ack(method.delivery_tag)
                return
            try:
                outcome, delay = handle(event)
            except Exception as exc:
                print(f"[worker] delivery {event_id} failed: {exc}", flush=True)
                outcome = "dead" if event["attempt"] >= event["max_attempts"] else "failed"
                delay = 30.0
                finish_outbox(event_id, outcome, str(exc)[:500])
            if outcome == "dead":
                channel.basic_nack(method.delivery_tag, requeue=False)
                return
            if outcome == "failed":
                try:
                    publish_retry(channel, event, delay)
                except Exception as exc:
                    print(f"[worker] retry publish {event_id} failed: {exc}", flush=True)
                    release_publish(event_id)
            channel.basic_ack(method.delivery_tag)


def _serve_rabbit() -> None:
    from app.broker import INDEX_QUEUE, INGEST_QUEUE, backfill_outbox, connect_broker, publish_due, queue_depth
    from app.indexing import beat

    filled = backfill_outbox()
    connection = connect_broker()
    channel = connection.channel()
    print(f"[worker] rabbit connected, backfill={filled}", flush=True)
    try:
        while True:
            try:
                detail = (
                    f"rabbit index={queue_depth(channel, INDEX_QUEUE)} "
                    f"ingest={queue_depth(channel, INGEST_QUEUE)} "
                    f"dlq={queue_depth(channel, 'docpulse.dlq')}"
                )
            except Exception:
                detail = "rabbit"
            beat(detail)
            publish_due(channel)
            handled = False
            for queue in (INDEX_QUEUE, INGEST_QUEUE):
                method, properties, body = channel.basic_get(queue, auto_ack=False)
                if method is None:
                    continue
                _deliver(channel, method, properties, body)
                handled = True
                break
            if not handled:
                connection.process_data_events(time_limit=1)
    finally:
        if connection.is_open:
            connection.close()


def run() -> None:
    from app.indexing import recover_stuck_events
    from app.tracing import init_tracing

    from app.files import recover_stuck_files

    init_tracing("docpulse-worker")
    recovered = recover_stuck_jobs()
    recovered_events = recover_stuck_events()
    recovered_files = recover_stuck_files()
    print(
        f"[worker] listening, recovered={recovered}, events={recovered_events}, files={recovered_files}",
        flush=True,
    )
    while True:
        try:
            _serve_rabbit()
        except Exception as exc:
            print(f"[worker] broker unavailable, postgres fallback: {exc}", flush=True)
            _postgres_once()
            time.sleep(2)


if __name__ == "__main__":
    run()
