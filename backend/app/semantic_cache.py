"""Cache ngữ nghĩa trên Redis, khóa theo workspace và đúng tập trang được đọc."""

import hashlib
import json
import math
import uuid
from typing import Any

from app.config import AI_CACHE_THRESHOLD, AI_CACHE_TTL_SECONDS, REDIS_URL

_INDEX = "docpulse:aicache:index:"
_ITEM = "docpulse:aicache:item:"
_MAX = 64
_client: Any = None


def _redis() -> Any:
    global _client
    if _client is not None:
        return _client
    import redis

    _client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
    return _client


def scope_hash(workspace_id: str, page_ids: list[str]) -> str:
    ordered = ",".join(sorted({str(page_id) for page_id in page_ids}))
    return hashlib.sha256(f"{workspace_id}|{ordered}".encode()).hexdigest()


def cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for first, second in zip(left, right):
        dot += first * second
        left_norm += first * first
        right_norm += second * second
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    return dot / math.sqrt(left_norm * right_norm)


def lookup(workspace_id: str, page_ids: list[str], vector: list[float]) -> dict[str, Any] | None:
    if not page_ids or not vector:
        return None
    allowed = {str(page_id) for page_id in page_ids}
    digest = scope_hash(workspace_id, page_ids)
    try:
        client = _redis()
        members = client.lrange(_INDEX + digest, 0, _MAX - 1)
    except Exception:
        return None
    best: dict[str, Any] | None = None
    best_score = AI_CACHE_THRESHOLD
    stale: list[str] = []
    for item_id in members:
        try:
            raw = client.get(_ITEM + item_id)
        except Exception:
            return best
        if not raw:
            stale.append(item_id)
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            stale.append(item_id)
            continue
        stored_pages = {str(page_id) for page_id in entry.get("page_ids") or []}
        if stored_pages != allowed or entry.get("workspace_id") != workspace_id:
            continue
        citations = entry.get("citations") or []
        if any(item.get("page_id") and str(item.get("page_id")) not in allowed for item in citations):
            continue
        embedding = entry.get("embedding") or []
        score = cosine(vector, [float(value) for value in embedding])
        if score >= best_score:
            best_score = score
            best = {
                "answer": entry.get("answer") or "",
                "citations": citations,
                "model": entry.get("model") or "",
                "similarity": round(score, 6),
            }
    if stale:
        try:
            for item_id in stale:
                client.lrem(_INDEX + digest, 0, item_id)
        except Exception:
            return best
    return best


def remember(
    workspace_id: str,
    page_ids: list[str],
    vector: list[float],
    answer: str,
    citations: list[dict[str, Any]],
    model: str,
) -> None:
    if not page_ids or not vector or not answer:
        return
    allowed = {str(page_id) for page_id in page_ids}
    if any(item.get("page_id") and str(item.get("page_id")) not in allowed for item in citations):
        return
    digest = scope_hash(workspace_id, page_ids)
    item_id = uuid.uuid4().hex
    payload = json.dumps(
        {
            "workspace_id": workspace_id,
            "page_ids": sorted(allowed),
            "embedding": vector,
            "answer": answer[:8000],
            "citations": citations,
            "model": model,
        },
        ensure_ascii=False,
    )
    try:
        client = _redis()
        pipe = client.pipeline()
        pipe.set(_ITEM + item_id, payload, ex=AI_CACHE_TTL_SECONDS)
        pipe.lpush(_INDEX + digest, item_id)
        pipe.ltrim(_INDEX + digest, 0, _MAX - 1)
        pipe.expire(_INDEX + digest, AI_CACHE_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:
        print({"msg": "semantic_cache_write_failed", "detail": str(exc)[:160]}, flush=True)
