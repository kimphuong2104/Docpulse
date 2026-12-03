"""Lưu snapshot Yjs và chiếu lại thành workspace_blocks để search vẫn đọc được."""

import threading
import uuid
from typing import Any

from psycopg.types.json import Json
from pycrdt import Doc, XmlElement, XmlFragment, XmlText

from app.db import connect
from app.indexing import content_hash, enqueue_index, text_from_blocks
from app.pages import _refresh_file_blocks

_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


def page_state(page_id: str) -> bytes:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT yjs_state FROM workspace_pages WHERE id = %s::uuid",
                (page_id,),
            )
            row = cur.fetchone()
    if not row or row[0] is None:
        return b""
    return bytes(row[0])


def apply_page_update(page_id: str, workspace_id: str, update: bytes, actor_id: str | None) -> bool:
    if not update or len(update) > 2_000_000:
        return False
    lock = _page_lock(page_id)
    with lock:
        try:
            return _merge(page_id, workspace_id, update, actor_id)
        except Exception as exc:
            print({"msg": "yjs_apply_failed", "detail": str(exc)[:200]}, flush=True)
            return False


def _page_lock(page_id: str) -> threading.Lock:
    with _guard:
        lock = _locks.get(page_id)
        if lock is None:
            lock = threading.Lock()
            _locks[page_id] = lock
        return lock


def _merge(page_id: str, workspace_id: str, update: bytes, actor_id: str | None) -> bool:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT workspace_id::text, title, yjs_state
                FROM workspace_pages
                WHERE id = %s::uuid
                FOR UPDATE
                """,
                (page_id,),
            )
            row = cur.fetchone()
            if not row or row[0] != workspace_id:
                return False
            title = row[1] or ""
            stored = bytes(row[2]) if row[2] is not None else b""
            doc = Doc()
            if stored:
                doc.apply_update(stored)
            doc.apply_update(update)
            fragment = doc.get("default", type=XmlFragment)
            if len(fragment.children) == 0 and _page_has_text(cur, page_id):
                return False
            state = doc.get_update()
            blocks = _blocks_from_fragment(fragment)
            cleaned = _clean(page_id, blocks)
            _refresh_file_blocks(cur, workspace_id, cleaned)
            cur.execute(
                """
                DELETE FROM workspace_blocks
                WHERE page_id = %s::uuid
                  AND COALESCE(content->>'pdf_page', '') = ''
                """,
                (page_id,),
            )
            cur.executemany(
                """
                INSERT INTO workspace_blocks (id, page_id, block_type, content, position)
                VALUES (%s::uuid, %s::uuid, %s, %s, %s)
                """,
                cleaned,
            )
            cur.execute(
                """
                SELECT block_type, content
                FROM workspace_blocks
                WHERE page_id = %s::uuid
                  AND COALESCE(content->>'pdf_page', '') <> ''
                ORDER BY position
                """,
                (page_id,),
            )
            pdf_blocks = [
                {"type": item[0], "content": item[1] if isinstance(item[1], dict) else {}}
                for item in cur.fetchall()
            ]
            plain_blocks = [{"type": item[2], "content": item[3].obj} for item in cleaned]
            plain = text_from_blocks(title, plain_blocks + pdf_blocks)
            digest = content_hash(plain)
            cur.execute(
                "SELECT content_hash FROM page_index_state WHERE page_id = %s::uuid",
                (page_id,),
            )
            previous = cur.fetchone()
            cur.execute(
                """
                UPDATE workspace_pages
                SET yjs_state = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s::uuid
                """,
                (state, page_id),
            )
            if not previous or previous[0] != digest:
                cur.execute(
                    """
                    UPDATE workspace_pages
                    SET version = version + 1
                    WHERE id = %s::uuid
                    RETURNING version
                    """,
                    (page_id,),
                )
                version = int(cur.fetchone()[0])
                enqueue_index(
                    cur,
                    page_id=page_id,
                    workspace_id=workspace_id,
                    version=version,
                    plain=plain,
                    trace_id=str(uuid.uuid4()),
                    actor_id=actor_id,
                )
        conn.commit()
    return True


def _page_has_text(cur, page_id: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM workspace_blocks
        WHERE page_id = %s::uuid
          AND COALESCE(content->>'pdf_page', '') = ''
          AND length(COALESCE(content->>'text', '')) > 0
        LIMIT 1
        """,
        (page_id,),
    )
    return cur.fetchone() is not None


def _blocks_from_fragment(fragment: XmlFragment) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for child in fragment.children:
        if isinstance(child, XmlElement):
            blocks.extend(_emit(child))
    return blocks[:400]


def _emit(node: XmlElement) -> list[dict[str, Any]]:
    tag = node.tag
    if tag == "bulletList":
        return _items(node, "bullet")
    if tag == "orderedList":
        return _items(node, "numbered")
    if tag == "taskList":
        return _items(node, "todo")
    if tag == "heading":
        level = min(3, max(1, _level(_attrs(node))))
        return [_block(f"heading{level}", node)]
    mapped = {
        "paragraph": "paragraph",
        "blockquote": "quote",
        "codeBlock": "code",
        "callout": "callout",
        "horizontalRule": "divider",
        "fileAttachment": "file",
        "databaseView": "database",
    }
    if tag in mapped:
        return [_block(mapped[tag], node)]
    rows: list[dict[str, Any]] = []
    for child in node.children:
        if isinstance(child, XmlElement):
            rows.extend(_emit(child))
    return rows


def _items(node: XmlElement, kind: str) -> list[dict[str, Any]]:
    rows = []
    for child in node.children:
        if isinstance(child, XmlElement) and child.tag in {"listItem", "taskItem"}:
            rows.append(_block(kind, child))
    return rows


def _block(kind: str, node: XmlElement) -> dict[str, Any]:
    attrs = _attrs(node)
    text = "" if kind == "divider" else _text(node).strip()
    if kind == "file":
        text = str(attrs.get("filename") or text)[:240]
    if kind == "database" and not text:
        text = "Tasks"
    return {
        "id": _uuid(attrs.get("id")),
        "type": kind,
        "content": {
            "text": text,
            "checked": _checked(attrs) if kind == "todo" else False,
            "view": "board" if attrs.get("view") == "board" else "table",
            "rows": [],
            "source": "tasks" if kind == "database" else "",
            "file_id": str(attrs.get("fileId") or ""),
            "filename": str(attrs.get("filename") or "")[:240],
            "byte_size": attrs.get("byteSize") or 0,
            "kind": str(attrs.get("kind") or ""),
            "status": str(attrs.get("status") or ""),
            "progress": attrs.get("progress") or 0,
            "chunk_count": attrs.get("chunkCount") or 0,
            "error": str(attrs.get("error") or "")[:500],
        },
    }


def _text(node: Any) -> str:
    if isinstance(node, XmlText):
        value = node.to_py()
        return value if isinstance(value, str) else ""
    if isinstance(node, XmlElement):
        if node.tag == "hardBreak":
            return "\n"
        return "".join(_text(child) for child in node.children)
    return ""


def _attrs(node: XmlElement) -> dict[str, Any]:
    try:
        return dict(node.attributes)
    except Exception:
        return {}


def _level(attrs: dict[str, Any]) -> int:
    try:
        return int(float(attrs.get("level") or 1))
    except (TypeError, ValueError):
        return 1


def _checked(attrs: dict[str, Any]) -> bool:
    value = attrs.get("checked")
    return value is True or value in {1, 1.0, "true"}


def _uuid(value: Any) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return str(uuid.uuid4())


def _clean(page_id: str, blocks: list[dict[str, Any]]) -> list[tuple]:
    from app.pages import BLOCK_TYPES, _bounded_int, _uuid_or_blank

    cleaned = []
    for index, block in enumerate(blocks[:400]):
        block_type = block["type"] if block["type"] in BLOCK_TYPES else "paragraph"
        content = block.get("content") if isinstance(block.get("content"), dict) else {}
        kind = content.get("kind") if content.get("kind") in {"pdf", "markdown", "docx", "pptx"} else ""
        status = content.get("status") if content.get("status") in {"queued", "parsing", "indexing", "indexed", "failed"} else ""
        cleaned.append(
            (
                _uuid(block.get("id")),
                page_id,
                block_type,
                Json(
                    {
                        "text": str(content.get("text") or "")[:20000],
                        "checked": bool(content.get("checked")),
                        "view": "board" if content.get("view") == "board" else "table",
                        "rows": [],
                        "source": "tasks" if content.get("source") == "tasks" else "",
                        "file_id": _uuid_or_blank(content.get("file_id")),
                        "filename": str(content.get("filename") or "")[:240],
                        "byte_size": _bounded_int(content.get("byte_size"), 0, 50_000_000),
                        "kind": kind,
                        "status": status,
                        "progress": _bounded_int(content.get("progress"), 0, 100),
                        "chunk_count": _bounded_int(content.get("chunk_count"), 0, 10_000),
                        "pdf_page": None,
                        "error": str(content.get("error") or "")[:500],
                    }
                ),
                float(index),
            )
        )
    if not cleaned:
        from app.pages import _empty_block

        cleaned.append(_empty_block(page_id))
    return cleaned
