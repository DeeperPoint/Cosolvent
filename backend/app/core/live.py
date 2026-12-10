"""Live updates for each logged-in user: one WebSocket per browser tab at ``/api/live``.

Only "something changed" signals travel here, never data::

    {"type": "deal_changed", "deal_id": "..."}
    {"type": "conversation_changed", "conversation_id": "..."}
    {"type": "notification", "notification_type": "...", "data": {...}}

The page that cares refetches through the normal REST endpoints, which apply every
permission check, so a signal can never show anyone data they couldn't already load.
(A notification signal carries the notification's own ``data``, which is already the
recipient's.)

Signals come from:
  * every new notification (``notifications.service.create_notification``);
  * every successful write under ``/api/deals/{id}/...`` -> all the deal's parties;
  * every successful write under ``/api/conversations/{id}/...`` -> both participants,
    and every message sent over the conversation WebSocket.

Signals travel over Redis pub/sub, so a notification created by the background worker
reaches open tabs too. If Redis is down, the API still delivers its own signals
in-process. Pushing is best effort: a failed push never fails the request behind it.

Protocol: connect, then send ``{"type": "auth", "token": "<session token>"}`` within
``AUTH_TIMEOUT_SECONDS`` (the token may be omitted when the ``session_token`` cookie is
sent). The server answers ``{"type": "connected"}``; send ``{"type": "ping"}`` to get
``{"type": "pong"}``. Close code 4001 means the session is missing or invalid, 4400 a
malformed first message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("cosolvent.live")
router = APIRouter()

CHANNEL = "cosolvent:live"
AUTH_TIMEOUT_SECONDS = 10.0
WS_CLOSE_AUTH = 4001
WS_CLOSE_BAD_REQUEST = 4400


class LiveHub:
    """This process's open sockets, by user id."""

    def __init__(self) -> None:
        self._sockets: dict[str, set[WebSocket]] = {}

    def add(self, user_id: str, ws: WebSocket) -> None:
        self._sockets.setdefault(user_id, set()).add(ws)

    def remove(self, user_id: str, ws: WebSocket) -> None:
        conns = self._sockets.get(user_id)
        if conns:
            conns.discard(ws)
            if not conns:
                self._sockets.pop(user_id, None)

    def connected(self, user_id: str) -> int:
        return len(self._sockets.get(user_id, ()))

    async def deliver(self, user_ids: list[str] | set[str], event: dict[str, Any]) -> None:
        text = json.dumps(event)
        for uid in {str(u) for u in user_ids if u}:
            for ws in list(self._sockets.get(uid, ())):
                try:
                    await ws.send_text(text)
                except Exception:  # noqa: BLE001 - a dead socket is dropped, never raised
                    self.remove(uid, ws)


hub = LiveHub()

_redis_client: Any = None
# True while this process is subscribed to CHANNEL (the API process). Then signals reach
# local sockets through Redis, and publish() must not also deliver them in-process.
_listening = False


async def _redis() -> Any:
    global _redis_client
    if _redis_client is None:
        import redis.asyncio as aioredis

        from app.core.config import settings

        _redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
    return _redis_client


async def close() -> None:
    global _redis_client
    if _redis_client is not None:
        try:
            await _redis_client.aclose()
        except Exception:  # noqa: BLE001
            logger.debug("live: Redis close failed", exc_info=True)
        _redis_client = None


async def publish(user_ids: list[str] | set[str], event: dict[str, Any]) -> None:
    """Signal these users' open tabs, in any process. Never raises."""
    users = sorted({str(u) for u in user_ids if u})
    if not users:
        return
    sent = False
    try:
        await (await _redis()).publish(CHANNEL, json.dumps({"users": users, "event": event}))
        sent = True
    except Exception:  # noqa: BLE001
        logger.debug("live: Redis publish failed; delivering in-process", exc_info=True)
    if not sent or not _listening:
        try:
            await hub.deliver(users, event)
        except Exception:  # noqa: BLE001
            logger.debug("live: in-process delivery failed", exc_info=True)


async def listen_forever(retry_seconds: float = 3.0) -> None:
    """API process only: relay Redis signals to this process's sockets; reconnects on failure."""
    global _listening
    while True:
        pubsub = None
        try:
            pubsub = (await _redis()).pubsub()
            await pubsub.subscribe(CHANNEL)
            _listening = True
            async for msg in pubsub.listen():
                if msg.get("type") != "message":
                    continue
                try:
                    payload = json.loads(msg["data"])
                    await hub.deliver(payload.get("users", []), payload.get("event", {}))
                except Exception:  # noqa: BLE001
                    logger.debug("live: bad signal", exc_info=True)
        except asyncio.CancelledError:
            _listening = False
            raise
        except Exception:  # noqa: BLE001
            _listening = False
            logger.warning("live: Redis listener lost; retrying in %ss", retry_seconds, exc_info=True)
            await asyncio.sleep(retry_seconds)
        finally:
            _listening = False
            if pubsub is not None:
                try:
                    await pubsub.aclose()
                except Exception:  # noqa: BLE001
                    pass


@router.websocket("/api/live")
async def live_socket(websocket: WebSocket) -> None:
    from app.core.dependencies import get_current_user_from_token

    await websocket.accept()
    user_id = ""
    try:
        try:
            first = json.loads(
                await asyncio.wait_for(websocket.receive_text(), timeout=AUTH_TIMEOUT_SECONDS)
            )
        except asyncio.TimeoutError:
            await websocket.close(code=WS_CLOSE_AUTH, reason="Auth required")
            return
        except json.JSONDecodeError:
            await websocket.close(code=WS_CLOSE_BAD_REQUEST, reason="Invalid payload")
            return
        if not isinstance(first, dict) or first.get("type") != "auth":
            await websocket.close(code=WS_CLOSE_AUTH, reason="Auth required")
            return
        token = first.get("token") or websocket.cookies.get("session_token")
        if not token:
            await websocket.close(code=WS_CLOSE_AUTH, reason="Auth required")
            return
        user = await get_current_user_from_token(token)
        user_id = str(user["_id"])
        hub.add(user_id, websocket)
        await websocket.send_text(json.dumps({"type": "connected"}))
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("type") == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
    except HTTPException:
        await websocket.close(code=WS_CLOSE_AUTH, reason="Invalid session")
    except WebSocketDisconnect:
        pass
    finally:
        if user_id:
            hub.remove(user_id, websocket)


_DEAL = re.compile(r"^/api/deals/([0-9a-fA-F-]{36})(?:/|$)")
_CONV = re.compile(r"^/api/conversations/([0-9a-fA-F-]{36})(?:/|$)")
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


async def signal_deal(deal_id: str) -> None:
    from app.core.database import get_collection

    deal = await get_collection("deals").find_one({"_id": deal_id})
    if deal:
        ids = [p.get("user_id") for p in deal.get("parties", [])]
        await publish(ids, {"type": "deal_changed", "deal_id": deal_id})


async def signal_conversation(conversation_id: str) -> None:
    from app.modules.communication import repository as comms

    conv = await comms.get_conversation(conversation_id)
    if conv:
        ids = [p.get("user_id") for p in conv.get("participants", [])]
        await publish(ids, {"type": "conversation_changed", "conversation_id": conversation_id})


async def after_write(method: str, path: str, status: int) -> None:
    """Signal the people behind a deal or conversation that a successful write changed it."""
    if method not in _WRITE_METHODS or not 200 <= status < 400:
        return
    try:
        m = _DEAL.match(path)
        if m:
            await signal_deal(m.group(1))
            return
        m = _CONV.match(path)
        if m:
            await signal_conversation(m.group(1))
    except Exception:  # noqa: BLE001
        logger.debug("live: after_write failed", exc_info=True)


class LiveSignalMiddleware:
    """Pure ASGI middleware: after a write response has been sent, signal who it concerns.

    Runs after the last body chunk goes out, so the client's response is never delayed.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in _WRITE_METHODS:
            await self.app(scope, receive, send)
            return
        status = 0

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        await self.app(scope, receive, send_wrapper)
        await after_write(scope["method"], scope["path"], status)
