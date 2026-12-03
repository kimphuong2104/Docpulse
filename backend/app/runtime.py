"""Tìm kiếm có lọc quyền, câu trả lời AI theo đoạn đã truy xuất, và số liệu vận hành."""

import json
import re
import time
import uuid
from typing import Any, Iterator

import httpx

from app.accounts import PlatformError, consume_rate, require_workspace
from app.config import EMBEDDING_API_KEY, EMBEDDING_DIM, EMBEDDING_MODEL, LLM_API_KEY, LLM_MODEL
from app.routing import choose_model
from app.semantic_cache import lookup as cache_lookup
from app.semantic_cache import remember as cache_remember
from app.db import connect
from app.realtime import room_snapshot
from app.security import redact
from app.tracing import span

_failures = 0
_open_until = 0.0


def _circuit_open() -> bool:
    return time.time() < _open_until


def _circuit_success() -> None:
    global _failures
    _failures = 0


def _circuit_failure() -> None:
    global _failures, _open_until
    _failures += 1
    if _failures >= 3:
        _open_until = time.time() + 60
        _failures = 0


def _extra_ids(values: list[str] | None) -> list[str]:
    parsed: list[str] = []
    for value in values or []:
        try:
            parsed.append(str(uuid.UUID(str(value))))
        except (ValueError, TypeError, AttributeError):
            continue
    return parsed[:8]


def _page_ids(
    cur,
    workspace_id: str,
    scope: str,
    page_id: str | None,
    extra_page_ids: list[str] | None = None,
) -> list[str]:
    if scope == "page" and page_id:
        cur.execute(
            """
            SELECT id::text FROM workspace_pages
            WHERE id = %s::uuid AND workspace_id = %s::uuid AND archived = FALSE
            """,
            (page_id, workspace_id),
        )
    elif scope == "children" and page_id:
        cur.execute(
            """
            WITH RECURSIVE tree AS (
                SELECT id FROM workspace_pages
                WHERE id = %s::uuid AND workspace_id = %s::uuid AND archived = FALSE
                UNION ALL
                SELECT child.id
                FROM workspace_pages child
                JOIN tree ON child.parent_id = tree.id
                WHERE child.archived = FALSE
            )
            SELECT id::text FROM tree
            """,
            (page_id, workspace_id),
        )
    else:
        cur.execute(
            "SELECT id::text FROM workspace_pages WHERE workspace_id = %s::uuid AND archived = FALSE",
            (workspace_id,),
        )
    ids = [row[0] for row in cur.fetchall()]
    extras = [item for item in _extra_ids(extra_page_ids) if item not in ids]
    if not extras:
        return ids
    cur.execute(
        """
        SELECT id::text FROM workspace_pages
        WHERE workspace_id = %s::uuid AND archived = FALSE AND id::text = ANY(%s)
        """,
        (workspace_id, extras),
    )
    ids.extend(row[0] for row in cur.fetchall())
    return ids


def _keyword_hits(cur, workspace_id: str, page_ids: list[str], query: str) -> list[dict[str, Any]]:
    if not page_ids:
        return []
    cur.execute(
        """
        SELECT c.page_id::text, p.title, p.icon,
               ts_headline('simple', c.content, plainto_tsquery('simple', %s),
                           'MaxFragments=2, MinWords=6, MaxWords=28'),
               ts_rank_cd(c.search_vector, plainto_tsquery('simple', %s))
        FROM page_chunks c
        JOIN workspace_pages p ON p.id = c.page_id
        WHERE c.workspace_id = %s::uuid
          AND c.page_id::text = ANY(%s)
          AND c.search_vector @@ plainto_tsquery('simple', %s)
        ORDER BY ts_rank_cd(c.search_vector, plainto_tsquery('simple', %s)) DESC
        LIMIT 8
        """,
        (query, query, workspace_id, page_ids, query, query),
    )
    hits = [
        {
            "page_id": row[0],
            "title": row[1],
            "icon": row[2],
            "snippet": row[3],
            "score": round(float(row[4]), 6),
            "score_kind": "ts_rank",
        }
        for row in cur.fetchall()
    ]
    if hits:
        return hits
    cur.execute(
        """
        SELECT id::text, title, icon, title
        FROM workspace_pages
        WHERE workspace_id = %s::uuid AND archived = FALSE AND id::text = ANY(%s)
          AND title ILIKE %s
        LIMIT 8
        """,
        (workspace_id, page_ids, f"%{query}%"),
    )
    return [
        {
            "page_id": row[0],
            "title": row[1],
            "icon": row[2],
            "snippet": row[3],
            "score": 0.0,
            "score_kind": "title",
        }
        for row in cur.fetchall()
    ]


def to_pgvector_literal(values: list[float]) -> str:
    return "[" + ",".join(f"{value:.8f}" for value in values) + "]"


def _embed_once(text: str) -> list[float] | None:
    try:
        with httpx.Client(timeout=8.0) as client:
            response = client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{EMBEDDING_MODEL}:embedContent",
                params={"key": EMBEDDING_API_KEY},
                json={
                    "content": {"parts": [{"text": text[:2000]}]},
                    "outputDimensionality": EMBEDDING_DIM,
                },
            )
        if response.status_code >= 400:
            return None
        values = response.json().get("embedding", {}).get("values")
        if not values:
            return None
        return [float(value) for value in values]
    except Exception:
        return None


def _vector_hits(cur, workspace_id: str, page_ids: list[str], vector: list[float]) -> list[dict[str, Any]]:
    literal = to_pgvector_literal(vector)
    cur.execute(
        """
        SELECT c.page_id::text, p.title, p.icon, left(c.content, 280),
               1 - (c.embedding::halfvec(3072) <=> %s::halfvec) AS similarity
        FROM page_chunks c
        JOIN workspace_pages p ON p.id = c.page_id
        WHERE c.workspace_id = %s::uuid
          AND c.embedding IS NOT NULL
          AND c.page_id::text = ANY(%s)
        ORDER BY c.embedding::halfvec(3072) <=> %s::halfvec
        LIMIT 8
        """,
        (literal, workspace_id, page_ids, literal),
    )
    return [
        {
            "page_id": row[0],
            "title": row[1],
            "icon": row[2],
            "snippet": row[3],
            "score": round(float(row[4]), 6),
            "score_kind": "cosine",
        }
        for row in cur.fetchall()
    ]


def _rrf(keyword: list[dict[str, Any]], dense: list[dict[str, Any]]) -> list[dict[str, Any]]:
    scores: dict[tuple[str, str], float] = {}
    chosen: dict[tuple[str, str], dict[str, Any]] = {}
    for group in (keyword, dense):
        for rank, item in enumerate(group, start=1):
            key = (item["page_id"], item["snippet"])
            scores[key] = scores.get(key, 0.0) + 1.0 / (60.0 + rank)
            chosen[key] = item
    ordered = sorted(scores, key=lambda key: scores[key], reverse=True)
    merged = []
    for key in ordered[:8]:
        item = dict(chosen[key])
        item["score"] = round(scores[key], 6)
        item["score_kind"] = "rrf"
        merged.append(item)
    return merged


def _citation(item: dict[str, Any]) -> dict[str, Any]:
    snippet = item.get("snippet") or ""
    match = re.search(r"PDF page (\d+)", snippet)
    cited = {
        "page_id": item["page_id"],
        "title": item["title"],
        "snippet": snippet,
        "score": item["score"],
        "score_kind": item["score_kind"],
    }
    if match:
        cited["pdf_page"] = int(match.group(1))
    return cited


def search(
    user_id: str,
    slug: str,
    query: str,
    *,
    page_id: str | None,
    scope: str,
    extra_page_ids: list[str] | None = None,
    vector: list[float] | None = None,
    skip_embed: bool = False,
) -> dict[str, Any]:
    workspace = require_workspace(user_id, slug)
    cleaned = " ".join(query.split())
    if len(cleaned) < 2:
        raise PlatformError(400, "Câu tìm kiếm quá ngắn.")
    mode = "keyword"
    matches: list[dict[str, Any]] = []
    with connect() as conn:
        with conn.cursor() as cur:
            page_ids = _page_ids(cur, workspace["id"], scope, page_id, extra_page_ids)
            matches = _keyword_hits(cur, workspace["id"], page_ids, cleaned)
            if vector is None and not skip_embed:
                vector = _embed_once(cleaned)
            if vector is not None:
                try:
                    dense = _vector_hits(cur, workspace["id"], page_ids, vector)
                except Exception:
                    conn.rollback()
                    dense = []
                if dense:
                    matches = _rrf(matches, dense)
                    mode = "hybrid"
    return {
        "query": cleaned,
        "mode": mode,
        "scope": scope if scope in {"page", "children", "workspace"} else "workspace",
        "matches": matches,
        "page_ids": page_ids,
        "vector": vector,
    }


def _quota_left(workspace_id: str, quota: int) -> int:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(tokens), 0) FROM usage_events WHERE workspace_id = %s::uuid AND ok = TRUE",
                (workspace_id,),
            )
            used = int(cur.fetchone()[0])
    return quota - used


def _guard(user_id: str, slug: str) -> dict[str, Any]:
    workspace = require_workspace(user_id, slug)
    if not consume_rate(f"ai:{user_id}", 15):
        raise PlatformError(429, "Quá nhiều yêu cầu AI trong một phút.")
    if _quota_left(workspace["id"], workspace["token_quota"]) <= 0:
        raise PlatformError(429, "Workspace đã dùng hết hạn mức token.")
    return workspace


def _passages(
    user_id: str,
    slug: str,
    prompt: str,
    page_id: str | None,
    scope: str,
    extra_page_ids: list[str] | None = None,
) -> dict[str, Any]:
    workspace = _guard(user_id, slug)
    scope_name = scope if scope in {"page", "children", "workspace"} else "workspace"
    with connect() as conn:
        with conn.cursor() as cur:
            page_ids = _page_ids(cur, workspace["id"], scope_name, page_id, extra_page_ids)
    vector = _embed_once(prompt)
    cached = cache_lookup(workspace["id"], page_ids, vector) if vector else None
    if cached:
        return {
            "user_id": user_id,
            "workspace": workspace,
            "prompt": prompt,
            "mode": "cache",
            "scope": scope_name,
            "passages": [],
            "page_ids": page_ids,
            "vector": vector,
            "cached": cached,
        }
    found = search(
        user_id,
        slug,
        prompt,
        page_id=page_id,
        scope=scope,
        extra_page_ids=extra_page_ids,
        vector=vector,
        skip_embed=True,
    )
    return {
        "user_id": user_id,
        "workspace": workspace,
        "prompt": prompt,
        "mode": found["mode"],
        "scope": found["scope"],
        "passages": found["matches"][:5],
        "page_ids": found.get("page_ids") or page_ids,
        "vector": vector,
        "cached": None,
    }


def _record(
    prepared: dict[str, Any],
    *,
    tokens: int,
    latency_ms: int,
    cache_hit: bool,
    ok: bool,
    answer: str,
    model: str,
) -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO usage_events (workspace_id, user_id, kind, tokens, latency_ms, cache_hit, ok, model)
                VALUES (%s::uuid, %s::uuid, 'ai', %s, %s, %s, %s, %s)
                """,
                (prepared["workspace"]["id"], prepared["user_id"], tokens, latency_ms, cache_hit, ok, model),
            )
        conn.commit()


def _chunk_text(obj: dict[str, Any]) -> tuple[str, int | None]:
    candidates = obj.get("candidates") or []
    text = ""
    if candidates:
        parts = ((candidates[0].get("content") or {}).get("parts") or [])
        text = "".join(part.get("text") or "" for part in parts if isinstance(part, dict))
    usage = obj.get("usageMetadata") or {}
    total = usage.get("totalTokenCount")
    return text, int(total) if total else None


def _sources(passages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    citations: list[dict[str, Any]] = []
    blocks: list[str] = []
    for index, item in enumerate(passages, start=1):
        cited = _citation(item)
        cited["source_id"] = index
        citations.append(cited)
        page = f" · PDF page {cited['pdf_page']}" if cited.get("pdf_page") else ""
        blocks.append(f"[Nguồn {index}] {item['title']}{page}\n{item['snippet']}")
    return "\n\n".join(blocks), citations


def _complete(model: str, system: str, user_prompt: str) -> tuple[str, int, str]:
    chosen = model
    with span("llm.generate", model=chosen):
        with httpx.Client(timeout=40.0) as client:
            response = client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{chosen}:generateContent",
                params={"key": LLM_API_KEY},
                json={
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {"temperature": 0.1},
                },
            )
            if response.status_code == 404 and chosen != LLM_MODEL:
                chosen = LLM_MODEL
                response = client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{chosen}:generateContent",
                    params={"key": LLM_API_KEY},
                    json={
                        "systemInstruction": {"parts": [{"text": system}]},
                        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                        "generationConfig": {"temperature": 0.1},
                    },
                )
            if response.status_code >= 400:
                body = redact(response.text)
                raise RuntimeError(f"LLM HTTP {response.status_code}: {body}")
    text, usage = _chunk_text(response.json())
    return text.strip(), int(usage or 0), chosen


def _proposals(raw: str, blocks: list[dict[str, str]]) -> list[dict[str, str]]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return []
        try:
            payload = json.loads(match.group(0))
        except json.JSONDecodeError:
            return []
    known = {item["id"]: item["text"] for item in blocks}
    found: list[dict[str, str]] = []
    for item in payload.get("proposals") or []:
        if not isinstance(item, dict):
            continue
        block_id = str(item.get("block_id") or "")
        after = str(item.get("after") or "")
        if block_id not in known or not after.strip() or after == known[block_id]:
            continue
        found.append(
            {
                "block_id": block_id,
                "before": known[block_id],
                "after": after[:8000],
                "reason": str(item.get("reason") or "")[:500],
            }
        )
        if len(found) >= 20:
            break
    return found


def _editable_blocks(workspace_id: str, page_id: str | None) -> list[dict[str, str]]:
    if not page_id:
        raise PlatformError(400, "Đề xuất sửa block cần trang đang mở.")
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT b.id::text, b.block_type, b.content
                FROM workspace_blocks b
                JOIN workspace_pages p ON p.id = b.page_id
                WHERE b.page_id = %s::uuid AND p.workspace_id = %s::uuid AND p.archived = FALSE
                ORDER BY b.position
                """,
                (page_id, workspace_id),
            )
            rows = cur.fetchall()
    blocks: list[dict[str, str]] = []
    for row in rows:
        content = row[2] if isinstance(row[2], dict) else {}
        if row[1] in {"file", "database"} or content.get("source") == "tasks" or content.get("pdf_page"):
            continue
        text = str(content.get("text") or "")
        if not text.strip():
            continue
        blocks.append({"id": row[0], "type": row[1], "text": text})
    return blocks


def _iter_edit(
    user_id: str,
    slug: str,
    prompt: str,
    page_id: str | None,
) -> Iterator[dict[str, Any]]:
    workspace = _guard(user_id, slug)
    blocks = _editable_blocks(workspace["id"], page_id)
    started = time.perf_counter()
    model, route = choose_model(prompt, mode="edit", passage_count=0, scope="page", attachment_count=0)
    prepared = {"user_id": user_id, "workspace": workspace}
    yield {"event": "status", "data": {"stage": "edit", "mode": route, "matches": len(blocks)}}
    if not blocks:
        answer = "Trang đang mở không có block chữ để đề xuất sửa."
        latency = int((time.perf_counter() - started) * 1000)
        _record(prepared, tokens=0, latency_ms=latency, cache_hit=False, ok=True, answer=answer, model=model)
        yield {"event": "token", "data": {"text": answer}}
        yield {"event": "done", "data": _done(answer, model, route, latency, latency, 0, [], False, proposals=[])}
        return
    catalog = json.dumps(
        [{"block_id": item["id"], "type": item["type"], "text": item["text"][:2000]} for item in blocks],
        ensure_ascii=False,
    )
    system = (
        "You propose edits to the open blocks. Return JSON only, with this shape: "
        "{\"proposals\":[{\"block_id\":\"...\",\"after\":\"...\",\"reason\":\"...\"}]}. "
        "Copy block_id exactly. Include a block only when the request asks to change it. "
        "The after field is the full replacement text. Do not wrap the JSON in markdown."
    )
    user_prompt = f"BLOCKS:\n{catalog}\n\nREQUEST:\n{prompt.strip()}"
    try:
        raw, tokens, model = _complete(model, system, user_prompt)
        proposals = _proposals(raw, blocks)
    except Exception as exc:
        _circuit_failure()
        latency = int((time.perf_counter() - started) * 1000)
        _record(prepared, tokens=0, latency_ms=latency, cache_hit=False, ok=False, answer="", model=model)
        yield {"event": "error", "data": {"detail": redact(str(exc))}}
        return
    _circuit_success()
    if not tokens:
        tokens = max(1, len(raw) // 4)
    answer = f"Đề xuất {len(proposals)} chỉnh sửa." if proposals else "Không có block nào cần đổi theo yêu cầu này."
    latency = int((time.perf_counter() - started) * 1000)
    _record(prepared, tokens=tokens, latency_ms=latency, cache_hit=False, ok=True, answer=answer, model=model)
    yield {"event": "token", "data": {"text": answer}}
    yield {"event": "done", "data": _done(answer, model, route, latency, latency, tokens, [], True, proposals=proposals)}


def _done(
    answer: str,
    model: str,
    route: str,
    latency: int,
    ttft: int,
    tokens: int,
    citations: list[dict[str, Any]],
    grounded: bool,
    *,
    cache_hit: bool = False,
    similarity: float | None = None,
    proposals: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    payload = {
        "answer": answer,
        "cache_hit": cache_hit,
        "model": model,
        "route": route,
        "latency_ms": latency,
        "ttft_ms": ttft,
        "tokens": tokens,
        "citations": citations,
        "grounded": grounded,
        "proposals": proposals or [],
    }
    if similarity is not None:
        payload["similarity"] = similarity
    return payload


def iter_ai(
    user_id: str,
    slug: str,
    prompt: str,
    *,
    page_id: str | None,
    scope: str,
    extra_page_ids: list[str] | None = None,
    mode: str = "answer",
) -> Iterator[dict[str, Any]]:
    if mode == "edit":
        yield from _iter_edit(user_id, slug, prompt.strip(), page_id)
        return
    prepared = _passages(user_id, slug, prompt.strip(), page_id, scope, extra_page_ids)
    passages = prepared["passages"]
    started = time.perf_counter()
    match_count = len(prepared["cached"]["citations"]) if prepared.get("cached") else len(passages)
    yield {"event": "status", "data": {"stage": "retrieve", "mode": prepared["mode"], "matches": match_count}}
    if prepared["cached"]:
        hit = prepared["cached"]
        answer = hit["answer"]
        citations = hit.get("citations") or []
        model = hit.get("model") or LLM_MODEL
        latency = int((time.perf_counter() - started) * 1000)
        _record(prepared, tokens=0, latency_ms=latency, cache_hit=True, ok=True, answer=answer, model=model)
        yield {"event": "token", "data": {"text": answer}}
        yield {
            "event": "done",
            "data": _done(
                answer,
                model,
                "cache",
                latency,
                latency,
                0,
                citations,
                bool(citations),
                cache_hit=True,
                similarity=hit.get("similarity"),
            ),
        }
        return
    context, citations = _sources(passages)
    model, route = choose_model(
        prompt,
        mode="answer",
        passage_count=len(passages),
        scope=prepared["scope"],
        attachment_count=len(extra_page_ids or []),
    )
    if not passages:
        answer = "Không có đoạn nào trong workspace khớp câu này sau khi lọc theo quyền của bạn."
        latency = int((time.perf_counter() - started) * 1000)
        _record(prepared, tokens=0, latency_ms=latency, cache_hit=False, ok=True, answer=answer, model=model)
        yield {"event": "token", "data": {"text": answer}}
        yield {"event": "done", "data": _done(answer, model, route, latency, latency, 0, [], False)}
        return
    if _circuit_open():
        yield {"event": "error", "data": {"detail": "Mạch AI đang mở sau vài lỗi liên tiếp. Thử lại sau một phút."}}
        return
    system = (
        "Answer only from the passages labeled [Nguồn 1], [Nguồn 2], and so on. "
        "Every claim taken from a passage must end with that exact label, for example [Nguồn 1]. "
        "Use only labels that appear in the passages. "
        "If the passages do not contain the answer, say so and do not invent a label. "
        "Do not invent metrics, names, or mechanisms. Use the same language as the question."
    )
    user_prompt = f"PASSAGES:\n{context}\n\nQUESTION:\n{prompt.strip()}"
    pieces: list[str] = []
    tokens = 0
    ttft_ms: int | None = None
    attempts = [model] if model == LLM_MODEL else [model, LLM_MODEL]
    try:
        for chosen in attempts:
            pieces = []
            tokens = 0
            ttft_ms = None
            model = chosen
            with span("llm.generate", model=chosen):
                with httpx.Client(timeout=40.0) as client:
                    with client.stream(
                        "POST",
                        f"https://generativelanguage.googleapis.com/v1beta/models/{chosen}:streamGenerateContent",
                        params={"alt": "sse", "key": LLM_API_KEY},
                        json={
                            "systemInstruction": {"parts": [{"text": system}]},
                            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                            "generationConfig": {"temperature": 0.2},
                        },
                    ) as response:
                        if response.status_code == 404 and chosen != attempts[-1]:
                            continue
                        if response.status_code >= 400:
                            body = redact(response.read().decode("utf-8", errors="replace"))
                            raise RuntimeError(f"LLM HTTP {response.status_code}: {body}")
                        for line in response.iter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if not raw or raw == "[DONE]":
                                continue
                            obj = json.loads(raw)
                            text, usage = _chunk_text(obj)
                            if usage:
                                tokens = usage
                            if not text:
                                continue
                            if ttft_ms is None:
                                ttft_ms = int((time.perf_counter() - started) * 1000)
                            pieces.append(text)
                            yield {"event": "token", "data": {"text": text}}
            break
    except Exception as exc:
        _circuit_failure()
        latency = int((time.perf_counter() - started) * 1000)
        _record(prepared, tokens=0, latency_ms=latency, cache_hit=False, ok=False, answer="", model=model)
        yield {"event": "error", "data": {"detail": redact(str(exc))}}
        return
    answer = "".join(pieces).strip()
    if not answer:
        _circuit_failure()
        yield {"event": "error", "data": {"detail": "Mô hình không trả về nội dung."}}
        return
    _circuit_success()
    if not tokens:
        tokens = max(1, len(answer) // 4)
    latency = int((time.perf_counter() - started) * 1000)
    _record(prepared, tokens=tokens, latency_ms=latency, cache_hit=False, ok=True, answer=answer, model=model)
    if prepared.get("vector"):
        cache_remember(prepared["workspace"]["id"], prepared["page_ids"], prepared["vector"], answer, citations, model)
    yield {
        "event": "done",
        "data": _done(
            answer,
            model,
            route,
            latency,
            ttft_ms if ttft_ms is not None else latency,
            tokens,
            citations,
            True,
        ),
    }


def telemetry(user_id: str, slug: str) -> dict[str, Any]:
    workspace = require_workspace(user_id, slug)
    workspace_id = workspace["id"]
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT status, COUNT(*)
                FROM outbox_events
                WHERE payload->>'workspace_id' = %s
                GROUP BY status
                """,
                (workspace_id,),
            )
            counts = {row[0]: int(row[1]) for row in cur.fetchall()}
            cur.execute(
                """
                SELECT EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - MIN(created_at)))
                FROM outbox_events
                WHERE payload->>'workspace_id' = %s AND status IN ('pending', 'failed', 'processing')
                """,
                (workspace_id,),
            )
            lag = cur.fetchone()[0]
            cur.execute(
                """
                SELECT id::text, event_type, aggregate_id, last_error, attempt, status, updated_at
                FROM outbox_events
                WHERE payload->>'workspace_id' = %s AND status IN ('failed', 'dead')
                ORDER BY updated_at DESC
                LIMIT 20
                """,
                (workspace_id,),
            )
            letters = [
                {
                    "id": row[0],
                    "event_type": row[1],
                    "page_id": row[2],
                    "error": row[3],
                    "attempt": int(row[4]),
                    "status": row[5],
                    "updated_at": row[6].isoformat() if row[6] else None,
                    "source": "outbox",
                }
                for row in cur.fetchall()
            ]
            cur.execute(
                """
                SELECT id::text, filename, error, attempt, status, updated_at
                FROM ingestion_jobs
                WHERE status = 'failed'
                ORDER BY updated_at DESC
                LIMIT 8
                """
            )
            documents = [
                {
                    "id": row[0],
                    "event_type": "document.ingest",
                    "page_id": None,
                    "filename": row[1],
                    "error": row[2],
                    "attempt": int(row[3]),
                    "status": row[4],
                    "updated_at": row[5].isoformat() if row[5] else None,
                    "source": "ingestion",
                }
                for row in cur.fetchall()
            ]
            cur.execute(
                """
                SELECT p.id::text, p.title, COALESCE(s.status, 'pending'), COALESCE(s.chunk_count, 0),
                       COALESCE(s.vector_ready, FALSE), s.error, s.updated_at
                FROM workspace_pages p
                LEFT JOIN page_index_state s ON s.page_id = p.id
                WHERE p.workspace_id = %s::uuid AND p.archived = FALSE
                ORDER BY p.position
                """,
                (workspace_id,),
            )
            stream = [
                {
                    "page_id": row[0],
                    "title": row[1],
                    "status": row[2],
                    "chunk_count": int(row[3]),
                    "vector_ready": bool(row[4]),
                    "error": row[5],
                    "updated_at": row[6].isoformat() if row[6] else None,
                }
                for row in cur.fetchall()
            ]
            cur.execute(
                """
                SELECT COALESCE(percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms), 0),
                       COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms), 0),
                       COUNT(*),
                       COUNT(*) FILTER (WHERE cache_hit),
                       COUNT(*) FILTER (WHERE NOT cache_hit),
                       COALESCE(SUM(tokens) FILTER (WHERE ok), 0)
                FROM usage_events
                WHERE workspace_id = %s::uuid AND kind = 'ai'
                  AND created_at > CURRENT_TIMESTAMP - INTERVAL '1 day'
                """,
                (workspace_id,),
            )
            stats = cur.fetchone()
            cur.execute(
                "SELECT COALESCE(SUM(tokens), 0) FROM usage_events WHERE workspace_id = %s::uuid AND ok = TRUE",
                (workspace_id,),
            )
            used_total = int(cur.fetchone()[0])
            cur.execute(
                """
                SELECT COALESCE(NULLIF(model, ''), 'unknown'), COUNT(*)
                FROM usage_events
                WHERE workspace_id = %s::uuid AND kind = 'ai'
                  AND created_at > CURRENT_TIMESTAMP - INTERVAL '1 day'
                GROUP BY 1
                ORDER BY 2 DESC
                """,
                (workspace_id,),
            )
            models = [{"model": row[0], "count": int(row[1])} for row in cur.fetchall()]
            cur.execute(
                "SELECT seen_at, detail FROM worker_heartbeats WHERE name = 'docpulse_worker'"
            )
            beat = cur.fetchone()
            cur.execute(
                """
                SELECT COUNT(*) FROM ingestion_jobs
                WHERE status IN ('pending', 'parsing', 'indexing')
                """
            )
            ingest_depth = int(cur.fetchone()[0])
    hits = int(stats[3])
    misses = int(stats[4])
    samples = hits + misses
    healthy = False
    seen_at = None
    if beat and beat[0]:
        seen_at = beat[0].isoformat()
        healthy = (time.time() - beat[0].timestamp()) < 20
    pending = counts.get("pending", 0) + counts.get("failed", 0) + counts.get("processing", 0)
    dead = counts.get("dead", 0)
    if not healthy:
        summary = "Worker offline"
    elif dead or documents:
        summary = "Dead letters waiting"
    else:
        summary = "Worker heartbeat current"
    indexed = sum(1 for item in stream if item["status"] == "indexed")
    return {
        "summary": summary,
        "worker": {"name": "docpulse_worker", "healthy": healthy, "seen_at": seen_at, "detail": beat[1] if beat else None},
        "realtime": room_snapshot(),
        "queue": {
            "pending": pending,
            "dead": dead,
            "done": counts.get("done", 0),
            "ingestion_active": ingest_depth,
            "lag_seconds": round(float(lag), 1) if lag is not None else 0,
        },
        "latency": {"p50_ms": round(float(stats[0]), 1), "p95_ms": round(float(stats[1]), 1), "samples": int(stats[2])},
        "cache": {"hits": hits, "misses": misses, "ratio": round(hits / samples, 4) if samples else None},
        "models": models,
        "tokens": {"used": used_total, "used_today": int(stats[5]), "quota": workspace["token_quota"]},
        "freshness": {"indexed": indexed, "total": len(stream)},
        "stream": stream,
        "dead_letters": letters + documents,
        "circuit_open": _circuit_open(),
    }
