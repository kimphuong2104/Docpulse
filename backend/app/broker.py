"""Publish outbox rows to RabbitMQ. PostgreSQL stays the source of truth."""

import json
from typing import Any

import pika

from app.config import RABBITMQ_URL
from app.db import connect
from app.tracing import capture_traceparent, span

EVENTS = "docpulse.events"
RETRY = "docpulse.retry"
DLX = "docpulse.dlx"
INDEX_QUEUE = "docpulse.index"
INGEST_QUEUE = "docpulse.ingest"
DLQ = "docpulse.dlq"
ROUTES = {
    "page.index.requested": INDEX_QUEUE,
    "file.ingest.requested": INGEST_QUEUE,
    "document.ingest.requested": INGEST_QUEUE,
}
DELAYS = (5, 30, 120, 600, 900, 21600)


def delay_seconds(delay: float) -> int:
    for step in DELAYS:
        if delay <= step:
            return step
    return DELAYS[-1]


def connect_broker() -> pika.BlockingConnection:
    params = pika.URLParameters(RABBITMQ_URL)
    params.heartbeat = 0
    params.blocked_connection_timeout = 300
    params.connection_attempts = 2
    params.retry_delay = 1
    params.socket_timeout = 10
    connection = pika.BlockingConnection(params)
    declare(connection.channel())
    return connection


def declare(channel: pika.adapters.blocking_connection.BlockingChannel) -> None:
    channel.exchange_declare(exchange=EVENTS, exchange_type="topic", durable=True)
    channel.exchange_declare(exchange=RETRY, exchange_type="topic", durable=True)
    channel.exchange_declare(exchange=DLX, exchange_type="topic", durable=True)
    channel.queue_declare(queue=DLQ, durable=True)
    channel.queue_bind(queue=DLQ, exchange=DLX, routing_key="#")
    for routing_key, queue in ROUTES.items():
        channel.queue_declare(
            queue=queue,
            durable=True,
            arguments={"x-dead-letter-exchange": DLX},
        )
        channel.queue_bind(queue=queue, exchange=EVENTS, routing_key=routing_key)
    for routing_key in ROUTES:
        for seconds in DELAYS:
            name = f"docpulse.retry.{seconds}.{routing_key}"
            channel.queue_declare(
                queue=name,
                durable=True,
                arguments={
                    "x-message-ttl": seconds * 1000,
                    "x-dead-letter-exchange": EVENTS,
                    "x-dead-letter-routing-key": routing_key,
                },
            )
            channel.queue_bind(queue=name, exchange=RETRY, routing_key=f"{routing_key}.{seconds}")


def _row(record: tuple) -> dict[str, Any]:
    payload = record[3] if isinstance(record[3], dict) else json.loads(record[3] or "{}")
    return {
        "id": record[0],
        "event_type": record[1],
        "aggregate_id": record[2],
        "payload": payload,
        "trace_id": record[4],
        "attempt": int(record[5] or 0),
        "idempotency_key": record[6],
    }


_RETURNING = """
    event.id::text, event.event_type, event.aggregate_id, event.payload,
    event.trace_id, event.attempt, event.idempotency_key
"""


def take_unpublished(limit: int = 20) -> list[dict[str, Any]]:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH due AS (
                    SELECT id
                    FROM outbox_events
                    WHERE status IN ('pending', 'failed')
                      AND published_at IS NULL
                      AND next_run_at <= CURRENT_TIMESTAMP
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                )
                UPDATE outbox_events AS event
                SET published_at = CURRENT_TIMESTAMP
                FROM due
                WHERE event.id = due.id
                RETURNING {_RETURNING}
                """,
                (limit,),
            )
            rows = cur.fetchall()
        conn.commit()
    return [_row(row) for row in rows]


def claim_for_publish(event_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE outbox_events AS event
                SET published_at = CURRENT_TIMESTAMP
                WHERE id = %s::uuid
                  AND status IN ('pending', 'failed')
                  AND published_at IS NULL
                RETURNING {_RETURNING}
                """,
                (event_id,),
            )
            row = cur.fetchone()
        conn.commit()
    return _row(row) if row else None


def release_publish(event_id: str) -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE outbox_events
                SET published_at = NULL
                WHERE id = %s::uuid AND status IN ('pending', 'failed')
                """,
                (event_id,),
            )
        conn.commit()


def _properties(row: dict[str, Any], headers: dict[str, Any]) -> pika.BasicProperties:
    return pika.BasicProperties(
        delivery_mode=2,
        content_type="application/json",
        message_id=row["id"],
        headers=headers,
    )


def _body(row: dict[str, Any]) -> bytes:
    return json.dumps(
        {
            "event_id": row["id"],
            "event_type": row["event_type"],
            "aggregate_id": row["aggregate_id"],
            "idempotency_key": row["idempotency_key"],
            "trace_id": row["trace_id"],
            "payload": row["payload"],
        },
        ensure_ascii=False,
    ).encode()


def publish_row(channel: pika.adapters.blocking_connection.BlockingChannel, row: dict[str, Any]) -> None:
    if row["event_type"] not in ROUTES:
        raise RuntimeError(f"Không có queue cho {row['event_type']}")
    parent = {}
    traceparent = str(row["payload"].get("traceparent") or "")
    if traceparent:
        parent = {"traceparent": traceparent}
    from app.tracing import consume_context

    with consume_context(parent):
        with span("outbox.publish", event_id=row["id"], event_type=row["event_type"]):
            headers = {
                "x-attempt": row["attempt"],
                "x-idempotency-key": row["idempotency_key"],
            }
            current = capture_traceparent()
            if current:
                headers["traceparent"] = current
            elif traceparent:
                headers["traceparent"] = traceparent
            channel.basic_publish(
                exchange=EVENTS,
                routing_key=row["event_type"],
                body=_body(row),
                properties=_properties(row, headers),
            )


def publish_retry(
    channel: pika.adapters.blocking_connection.BlockingChannel,
    event: dict[str, Any],
    delay: float,
) -> None:
    seconds = delay_seconds(delay)
    row = {
        "id": event["id"],
        "event_type": event["event_type"],
        "aggregate_id": event.get("page_id") or event.get("aggregate_id"),
        "payload": event.get("payload") or {},
        "trace_id": event.get("trace_id") or "",
        "attempt": event.get("attempt") or 0,
        "idempotency_key": event.get("idempotency_key") or "",
    }
    with span("outbox.retry", event_id=row["id"], delay_s=seconds):
        headers = {"x-attempt": row["attempt"], "x-idempotency-key": row["idempotency_key"]}
        current = capture_traceparent()
        if current:
            headers["traceparent"] = current
        channel.basic_publish(
            exchange=RETRY,
            routing_key=f"{row['event_type']}.{seconds}",
            body=_body(row),
            properties=_properties(row, headers),
        )


def publish_existing(event_id: str) -> bool:
    row = claim_for_publish(event_id)
    if not row:
        return False
    connection = None
    try:
        connection = connect_broker()
        publish_row(connection.channel(), row)
        return True
    except Exception as exc:
        release_publish(event_id)
        print({"msg": "broker_publish_failed", "event_id": event_id, "detail": str(exc)[:180]}, flush=True)
        return False
    finally:
        if connection is not None and connection.is_open:
            connection.close()


def publish_due(channel: pika.adapters.blocking_connection.BlockingChannel) -> int:
    sent = 0
    for row in take_unpublished():
        try:
            publish_row(channel, row)
            sent += 1
        except Exception as exc:
            release_publish(row["id"])
            print({"msg": "broker_publish_failed", "event_id": row["id"], "detail": str(exc)[:180]}, flush=True)
    return sent


def queue_depth(channel: pika.adapters.blocking_connection.BlockingChannel, name: str) -> int:
    declared = channel.queue_declare(queue=name, passive=True)
    return int(declared.method.message_count)


def backfill_outbox() -> int:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO outbox_events (event_type, aggregate_id, idempotency_key, payload, trace_id)
                SELECT 'document.ingest.requested', id::text, 'document.ingest:' || id::text,
                       jsonb_build_object(
                           'job_id', id::text,
                           'file_hash', idempotency_key,
                           'namespace', namespace,
                           'filename', filename
                       ),
                       'backfill'
                FROM ingestion_jobs
                WHERE status = 'pending' AND upload_ready = TRUE
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            )
            documents = cur.rowcount
            cur.execute(
                """
                INSERT INTO outbox_events (event_type, aggregate_id, idempotency_key, payload, trace_id)
                SELECT 'file.ingest.requested', id::text, 'file.ingest:' || id::text,
                       jsonb_build_object(
                           'file_id', id::text,
                           'workspace_id', workspace_id::text,
                           'page_id', page_id::text,
                           'sha256', sha256
                       ),
                       'backfill'
                FROM workspace_files
                WHERE status = 'queued' AND upload_status = 'ready'
                  AND kind IN ('pdf', 'markdown', 'docx', 'pptx')
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            )
            files = cur.rowcount
        conn.commit()
    return int(documents or 0) + int(files or 0)
