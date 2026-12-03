"""Redis Pub/Sub for live indexing status. Failures stay on the worker log."""

import json
from typing import Any

from app.config import REDIS_URL

CHANNEL = "docpulse:index"
_client: Any = None


def _redis() -> Any:
    global _client
    if _client is not None:
        return _client
    import redis

    _client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
    return _client


def publish_index(page_id: str | None, status: str, label: str, **extra: Any) -> None:
    if not page_id:
        return
    message = {"page_id": page_id, "status": status, "label": label}
    for key, value in extra.items():
        if value is not None:
            message[key] = value
    try:
        _redis().publish(CHANNEL, json.dumps(message, ensure_ascii=False))
    except Exception as exc:
        print({"msg": "redis_publish_failed", "detail": str(exc)[:160]}, flush=True)


def listen(on_message) -> None:
    import redis

    client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=None)
    pubsub = client.pubsub()
    pubsub.subscribe(CHANNEL)
    for item in pubsub.listen():
        if item.get("type") != "message":
            continue
        try:
            payload = json.loads(item["data"])
        except (TypeError, json.JSONDecodeError):
            continue
        on_message(payload)
