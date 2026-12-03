"""Phát hiện thay đổi trang giữa các process qua PostgreSQL LISTEN/NOTIFY."""

import asyncio
import threading
import time
from typing import Any

from fastapi import WebSocket

from app.db import connect

_rooms: dict[str, set[WebSocket]] = {}
_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_stop = threading.Event()


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def connection_count() -> int:
    with _lock:
        return sum(len(sockets) for sockets in _rooms.values())


async def join(page_id: str, socket: WebSocket) -> None:
    with _lock:
        _rooms.setdefault(page_id, set()).add(socket)


async def broadcast_frame(page_id: str, payload: bytes, exclude: WebSocket | None = None) -> None:
    with _lock:
        sockets = [item for item in _rooms.get(page_id, ()) if item is not exclude]
    for socket in sockets:
        try:
            await socket.send_bytes(payload)
        except Exception:
            await leave(page_id, socket)


async def leave(page_id: str, socket: WebSocket) -> None:
    with _lock:
        sockets = _rooms.get(page_id)
        if not sockets:
            return
        sockets.discard(socket)
        if not sockets:
            _rooms.pop(page_id, None)


def publish_reload(page_id: str) -> None:
    if _loop is None or not page_id:
        return
    asyncio.run_coroutine_threadsafe(_fanout(page_id), _loop)


async def _fanout(page_id: str) -> None:
    with _lock:
        sockets = list(_rooms.get(page_id, ()))
    for socket in sockets:
        try:
            await socket.send_json({"type": "changed", "page_id": page_id})
        except Exception:
            await leave(page_id, socket)


def publish_status(page_id: str, payload: dict[str, Any]) -> None:
    if _loop is None or not page_id:
        return
    asyncio.run_coroutine_threadsafe(_fanout_status(page_id, payload), _loop)


async def _fanout_status(page_id: str, payload: dict[str, Any]) -> None:
    message = {"type": "index_status", **payload}
    with _lock:
        sockets = list(_rooms.get(page_id, ()))
    for socket in sockets:
        try:
            await socket.send_json(message)
        except Exception:
            await leave(page_id, socket)


def start_listener() -> None:
    if getattr(start_listener, "started", False):
        return
    setattr(start_listener, "started", True)
    threading.Thread(target=_redis_listen, name="docpulse-index-status", daemon=True).start()


def _redis_listen() -> None:
    while not _stop.is_set():
        try:
            from app.statusbus import listen

            listen(lambda payload: publish_status(str(payload.get("page_id") or ""), payload))
        except Exception as exc:
            print({"msg": "redis_listen_restart", "detail": str(exc)[:200]}, flush=True)
            time.sleep(2)


def stop_listener() -> None:
    _stop.set()


def _listen() -> None:
    while not _stop.is_set():
        try:
            with connect() as conn:
                conn.autocommit = True
                conn.execute("LISTEN docpulse_page")
                while not _stop.is_set():
                    for notify in conn.notifies(timeout=0.05):
                        publish_reload(notify.payload)
                    time.sleep(0.4)
        except Exception as exc:
            print({"msg": "listen_restart", "detail": str(exc)[:200]}, flush=True)
            time.sleep(2)


def room_snapshot() -> dict[str, Any]:
    with _lock:
        connections = sum(len(sockets) for sockets in _rooms.values())
        return {"connections": connections, "rooms": len(_rooms)}
