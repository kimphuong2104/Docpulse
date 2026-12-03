"""Hàng đợi nạp tài liệu. PostgreSQL vừa lưu trạng thái vừa là hàng đợi (SKIP LOCKED)."""

import hashlib
import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from psycopg import errors
from psycopg.types.json import Json

from app.config import UPLOAD_DIR, MAX_UPLOAD_MB
from app.accounts import PlatformError
from app.db import connect

TERMINAL = {"ready", "failed", "duplicate"}
_RATE: dict[str, list[float]] = {}

_COLUMNS = """
    id, filename, namespace, status, stage, progress, attempt, max_attempts,
    idempotency_key, file_path, document_id, chunk_count, error, created_at, updated_at,
    object_key, mime_type, upload_ready
"""


def _row_to_job(row: tuple) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "filename": row[1],
        "namespace": row[2],
        "status": row[3],
        "stage": row[4],
        "progress": int(row[5]),
        "attempt": int(row[6]),
        "max_attempts": int(row[7]),
        "idempotency_key": row[8],
        "file_path": row[9],
        "document_id": row[10],
        "chunk_count": row[11],
        "error": row[12],
        "created_at": row[13].isoformat() if row[13] else None,
        "updated_at": row[14].isoformat() if row[14] else None,
        "object_key": row[15] if len(row) > 15 else None,
        "mime_type": row[16] if len(row) > 16 else None,
        "upload_ready": bool(row[17]) if len(row) > 17 else True,
    }


def allow_upload(client_key: str, limit: int = 20) -> bool:
    now = time.time()
    recent = [stamp for stamp in _RATE.get(client_key, []) if now - stamp < 60]
    if len(recent) >= limit:
        _RATE[client_key] = recent
        return False
    recent.append(now)
    _RATE[client_key] = recent
    return True


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def get_job(job_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM ingestion_jobs WHERE id = %s::uuid", (job_id,))
            row = cur.fetchone()
    return _row_to_job(row) if row else None


def list_jobs(limit: int = 20) -> dict[str, Any]:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM ingestion_jobs ORDER BY created_at DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
    jobs = [_row_to_job(row) for row in rows]
    return {"total": len(jobs), "jobs": jobs}


def _insert_job(cur, **fields) -> dict[str, Any]:
    cur.execute(
        f"""
        INSERT INTO ingestion_jobs (
            id, filename, namespace, status, stage, progress, idempotency_key, file_path,
            document_id, chunk_count, error
        )
        VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING {_COLUMNS}
        """,
        (
            fields["id"],
            fields["filename"],
            fields["namespace"],
            fields["status"],
            fields["stage"],
            fields["progress"],
            fields["idempotency_key"],
            fields["file_path"],
            fields.get("document_id"),
            fields.get("chunk_count"),
            fields.get("error"),
        ),
    )
    return _row_to_job(cur.fetchone())


def document_exists(file_hash: str) -> bool:
    if not file_hash:
        return False
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM documents WHERE file_hash = %s", (file_hash,))
            return cur.fetchone() is not None


def claim_job_by_id(job_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE ingestion_jobs AS job
                SET status = 'parsing',
                    stage = 'parsing',
                    progress = 10,
                    attempt = job.attempt + 1,
                    error = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE job.id = %s::uuid AND job.status = 'pending' AND job.upload_ready = TRUE
                RETURNING {_COLUMNS}
                """,
                (job_id,),
            )
            row = cur.fetchone()
        conn.commit()
    return _row_to_job(row) if row else None


def accept_upload(source: Path, filename: str, namespace: str, file_hash: str, trace_id: str | None = None) -> dict[str, Any]:
    """Ghi job. File đã có trong kho thì kết thúc ngay, không xếp hàng."""
    namespace = namespace.strip() or "default"
    job_id = str(uuid.uuid4())
    destination = Path(UPLOAD_DIR) / f"{job_id}.pdf"
    destination.parent.mkdir(parents=True, exist_ok=True)

    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM documents WHERE file_hash = %s", (file_hash,))
            existing = cur.fetchone()
            if existing:
                job = _insert_job(
                    cur,
                    id=job_id,
                    filename=filename,
                    namespace=namespace,
                    status="duplicate",
                    stage="already_indexed",
                    progress=100,
                    idempotency_key=file_hash,
                    file_path="",
                    document_id=existing[0],
                    chunk_count=None,
                    error=None,
                )
                conn.commit()
                return job

            cur.execute(
                """
                SELECT id::text FROM ingestion_jobs
                WHERE idempotency_key = %s AND status IN ('pending', 'parsing', 'indexing')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (file_hash,),
            )
            active = cur.fetchone()
            if active:
                conn.commit()
                found = get_job(active[0])
                if found:
                    return found

            shutil.copyfile(source, destination)
            from app.storage import put_bytes

            object_key = f"corpus/{namespace}/{job_id}/{Path(filename).name}"
            put_bytes(object_key, destination.read_bytes(), "application/octet-stream")
            try:
                job = _insert_job(
                    cur,
                    id=job_id,
                    filename=filename,
                    namespace=namespace,
                    status="pending",
                    stage="queued",
                    progress=0,
                    idempotency_key=file_hash,
                    file_path=str(destination),
                    document_id=None,
                    chunk_count=None,
                    error=None,
                )
                cur.execute(
                    """
                    UPDATE ingestion_jobs
                    SET object_key = %s, upload_ready = TRUE, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s::uuid
                    """,
                    (object_key, job_id),
                )
                job["object_key"] = object_key
                from app.indexing import enqueue_event

                enqueue_event(
                    cur,
                    event_type="document.ingest.requested",
                    aggregate_id=job_id,
                    idempotency_key=f"document.ingest:{job_id}",
                    payload={
                        "job_id": job_id,
                        "file_hash": file_hash,
                        "namespace": namespace,
                        "filename": filename,
                    },
                    trace_id=trace_id or job_id,
                )
            except errors.UniqueViolation:
                conn.rollback()
                destination.unlink(missing_ok=True)
                with conn.cursor() as again:
                    again.execute(
                        """
                        SELECT id::text FROM ingestion_jobs
                        WHERE idempotency_key = %s AND status IN ('pending', 'parsing', 'indexing')
                        LIMIT 1
                        """,
                        (file_hash,),
                    )
                    row = again.fetchone()
                return get_job(row[0]) if row else {}
        conn.commit()
    return job


def update_job(job_id: str, **fields) -> dict[str, Any]:
    assignments = ["updated_at = CURRENT_TIMESTAMP"]
    values: list[Any] = []
    for key, value in fields.items():
        assignments.append(f"{key} = %s")
        values.append(value)
    values.append(job_id)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE ingestion_jobs
                SET {", ".join(assignments)}
                WHERE id = %s::uuid
                RETURNING {_COLUMNS}
                """,
                values,
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        raise KeyError(job_id)
    return _row_to_job(row)


def claim_job() -> dict[str, Any] | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH picked AS (
                    SELECT id FROM ingestion_jobs
                    WHERE status = 'pending'
                      AND upload_ready = TRUE
                      AND next_run_at <= CURRENT_TIMESTAMP
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE ingestion_jobs AS job
                SET status = 'parsing',
                    stage = 'parsing',
                    progress = 10,
                    attempt = job.attempt + 1,
                    error = NULL,
                    updated_at = CURRENT_TIMESTAMP
                FROM picked
                WHERE job.id = picked.id
                RETURNING job.id, job.filename, job.namespace, job.status, job.stage, job.progress,
                          job.attempt, job.max_attempts, job.idempotency_key, job.file_path,
                          job.document_id, job.chunk_count, job.error, job.created_at, job.updated_at
                """
            )
            row = cur.fetchone()
        conn.commit()
    return _row_to_job(row) if row else None


def recover_stuck_jobs() -> int:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ingestion_jobs
                SET status = 'pending', stage = 'requeued', next_run_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE status IN ('parsing', 'indexing')
                """
            )
            recovered = cur.rowcount
        conn.commit()
    return recovered


def replay_job(job_id: str) -> dict[str, Any] | None:
    job = get_job(job_id)
    if not job or job["status"] != "failed":
        return None
    if job.get("object_key"):
        from app.storage import exists

        if not exists(job["object_key"]):
            return update_job(job_id, error="Object không còn trong kho để chạy lại.")
    elif not job["file_path"] or not Path(job["file_path"]).exists():
        return update_job(job_id, error="File tạm không còn để chạy lại.")
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE ingestion_jobs
                SET status = 'pending', stage = 'replayed', progress = 0, error = NULL,
                    attempt = 0, next_run_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s::uuid
                RETURNING {_COLUMNS}
                """,
                (job_id,),
            )
            row = cur.fetchone()
        conn.commit()
    job = _row_to_job(row) if row else None
    if job:
        _republish_document(job, "replay")
    return job


def _republish_document(job: dict[str, Any], trace_id: str) -> None:
    from app.tracing import capture_traceparent

    payload = {
        "job_id": job["id"],
        "file_hash": job["idempotency_key"],
        "namespace": job["namespace"],
        "filename": job["filename"],
    }
    parent = capture_traceparent()
    if parent:
        payload["traceparent"] = parent
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO outbox_events (
                    event_type, aggregate_id, idempotency_key, payload, trace_id, status, attempt, published_at
                )
                VALUES ('document.ingest.requested', %s, %s, %s, %s, 'pending', 0, NULL)
                ON CONFLICT (idempotency_key) DO UPDATE SET
                    status = 'pending',
                    attempt = 0,
                    last_error = NULL,
                    published_at = NULL,
                    next_run_at = CURRENT_TIMESTAMP,
                    payload = EXCLUDED.payload,
                    trace_id = EXCLUDED.trace_id,
                    updated_at = CURRENT_TIMESTAMP
                RETURNING id::text
                """,
                (job["id"], f"document.ingest:{job['id']}", Json(payload), trace_id),
            )
            event_id = cur.fetchone()[0]
        conn.commit()
    from app.broker import publish_existing

    publish_existing(event_id)


def materialize_job(job: dict[str, Any]) -> tuple[str, bool]:
    key = str(job.get("object_key") or "")
    if key:
        from app.storage import download

        return download(key, Path(str(job.get("filename") or "file")).suffix), True
    return str(job.get("file_path") or ""), False


def prepare_corpus_upload(filename: str, byte_size: int, namespace: str) -> dict[str, Any]:
    from app.files import _filename, _object_name
    from app.storage import presign_put

    namespace = namespace.strip() or "default"
    name, _kind = _filename(filename)
    if byte_size <= 0:
        raise PlatformError(400, "File trống.")
    if byte_size > MAX_UPLOAD_MB * 1024 * 1024:
        raise PlatformError(413, f"File vượt quá {MAX_UPLOAD_MB}MB.")
    job_id = str(uuid.uuid4())
    object_key = f"corpus/{namespace}/{job_id}/{_object_name(name)}"
    with connect() as conn:
        with conn.cursor() as cur:
            _insert_job(
                cur,
                id=job_id,
                filename=name,
                namespace=namespace,
                status="pending",
                stage="awaiting_upload",
                progress=0,
                idempotency_key=f"upload:{job_id}",
                file_path=object_key,
                document_id=None,
                chunk_count=None,
                error=None,
            )
            cur.execute(
                """
                UPDATE ingestion_jobs
                SET object_key = %s, upload_ready = FALSE, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s::uuid
                """,
                (object_key, job_id),
            )
        conn.commit()
    return {"job_id": job_id, "upload_url": presign_put(object_key), "expires_in": 900}


def complete_corpus_upload(job_id: str, trace_id: str | None = None) -> dict[str, Any] | None:
    from app.indexing import enqueue_event
    from app.storage import stat_and_hash

    job = get_job(job_id)
    if not job:
        return None
    if job.get("upload_ready"):
        return job
    if not job.get("object_key"):
        return None
    size, digest = stat_and_hash(job["object_key"])
    if size <= 0 or size > MAX_UPLOAD_MB * 1024 * 1024:
        raise PlatformError(413, f"File trống hoặc vượt quá {MAX_UPLOAD_MB}MB.")
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM documents WHERE file_hash = %s", (digest,))
            existing = cur.fetchone()
            if existing:
                cur.execute(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'duplicate', stage = 'already_indexed', progress = 100,
                        idempotency_key = %s, upload_ready = TRUE, document_id = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s::uuid
                    RETURNING id
                    """,
                    (digest, existing[0], job_id),
                )
                conn.commit()
                return get_job(job_id)
            try:
                cur.execute(
                    """
                    UPDATE ingestion_jobs
                    SET idempotency_key = %s, upload_ready = TRUE, stage = 'queued',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s::uuid AND upload_ready = FALSE
                    """,
                    (digest, job_id),
                )
            except errors.UniqueViolation:
                conn.rollback()
                return update_job(
                    job_id,
                    status="duplicate",
                    stage="already_indexed",
                    progress=100,
                    upload_ready=True,
                    error=None,
                )
            enqueue_event(
                cur,
                event_type="document.ingest.requested",
                aggregate_id=job_id,
                idempotency_key=f"document.ingest:{job_id}",
                payload={
                    "job_id": job_id,
                    "file_hash": digest,
                    "namespace": job["namespace"],
                    "filename": job["filename"],
                },
                trace_id=trace_id or job_id,
            )
        conn.commit()
    return get_job(job_id)


def iter_job_events(job_id: str):
    """SSE bằng cách đọc trạng thái trong database cho tới khi job kết thúc."""
    started = time.time()
    while time.time() - started < 900:
        current = get_job(job_id)
        if not current:
            yield 'event: error\ndata: {"detail": "missing"}\n\n'
            return
        yield f"data: {json.dumps(current, ensure_ascii=False)}\n\n"
        if current["status"] in TERMINAL:
            return
        time.sleep(2)


def schedule_retry(job_id: str, delay_seconds: float, error: str) -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ingestion_jobs
                SET status = 'pending',
                    stage = 'retrying',
                    error = %s,
                    next_run_at = CURRENT_TIMESTAMP + (%s || ' seconds')::interval,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s::uuid
                """,
                (error, str(int(delay_seconds)), job_id),
            )
        conn.commit()
