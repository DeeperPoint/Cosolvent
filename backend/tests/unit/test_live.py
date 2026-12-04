"""Live "something changed" signals (app/core/live.py)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core import live

DEAL_ID = "11111111-2222-3333-4444-555555555555"
CONV_ID = "66666666-7777-8888-9999-000000000000"


class _Socket:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail = fail

    async def send_text(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("closed")
        self.sent.append(json.loads(text))


@pytest.fixture(autouse=True)
def fresh_hub(monkeypatch):
    monkeypatch.setattr(live, "hub", live.LiveHub())
    monkeypatch.setattr(live, "_listening", False)
    yield


class _Redis:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.published: list[tuple[str, dict]] = []

    async def publish(self, channel: str, message: str) -> None:
        if self.fail:
            raise ConnectionError("redis down")
        self.published.append((channel, json.loads(message)))


def _use_redis(monkeypatch, redis: _Redis) -> None:
    monkeypatch.setattr(live, "_redis", AsyncMock(return_value=redis))


# ── hub ──────────────────────────────────────────────────────────


async def test_hub_delivers_only_to_named_users():
    a, b = _Socket(), _Socket()
    live.hub.add("user-a", a)
    live.hub.add("user-b", b)

    await live.hub.deliver(["user-a"], {"type": "deal_changed", "deal_id": DEAL_ID})

    assert a.sent == [{"type": "deal_changed", "deal_id": DEAL_ID}]
    assert b.sent == []


async def test_hub_reaches_every_tab_of_a_user():
    tab1, tab2 = _Socket(), _Socket()
    live.hub.add("user-a", tab1)
    live.hub.add("user-a", tab2)

    await live.hub.deliver(["user-a"], {"type": "notification"})

    assert len(tab1.sent) == len(tab2.sent) == 1


async def test_hub_drops_a_dead_socket_without_raising():
    dead, alive = _Socket(fail=True), _Socket()
    live.hub.add("user-a", dead)
    live.hub.add("user-a", alive)

    await live.hub.deliver(["user-a"], {"type": "notification"})

    assert live.hub.connected("user-a") == 1
    assert alive.sent


# ── publish ──────────────────────────────────────────────────────


async def test_publish_goes_through_redis_and_not_twice_when_listening(monkeypatch):
    redis = _Redis()
    _use_redis(monkeypatch, redis)
    monkeypatch.setattr(live, "_listening", True)
    sock = _Socket()
    live.hub.add("user-a", sock)

    await live.publish(["user-a", "user-a", None], {"type": "notification"})

    assert redis.published == [(live.CHANNEL, {"users": ["user-a"], "event": {"type": "notification"}})]
    assert sock.sent == []  # the listener delivers it, not publish()


async def test_publish_delivers_in_process_when_redis_is_down(monkeypatch):
    _use_redis(monkeypatch, _Redis(fail=True))
    sock = _Socket()
    live.hub.add("user-a", sock)

    await live.publish(["user-a"], {"type": "notification"})

    assert sock.sent == [{"type": "notification"}]


async def test_publish_delivers_in_process_when_nobody_listens(monkeypatch):
    _use_redis(monkeypatch, _Redis())
    sock = _Socket()
    live.hub.add("user-a", sock)

    await live.publish(["user-a"], {"type": "notification"})

    assert sock.sent == [{"type": "notification"}]


async def test_publish_with_no_users_does_nothing(monkeypatch):
    redis = _Redis()
    _use_redis(monkeypatch, redis)

    await live.publish([None, ""], {"type": "notification"})

    assert redis.published == []


# ── which writes signal whom ─────────────────────────────────────


@pytest.fixture
def captured(monkeypatch):
    calls: list[tuple[list[str], dict]] = []

    async def fake_publish(user_ids, event):
        calls.append((sorted(user_ids), event))

    monkeypatch.setattr(live, "publish", fake_publish)
    return calls


async def test_deal_write_signals_every_party(monkeypatch, captured):
    deals = AsyncMock()
    deals.find_one.return_value = {"_id": DEAL_ID, "parties": [{"user_id": "u1"}, {"user_id": "u2"}]}
    monkeypatch.setattr("app.core.database.get_collection", lambda name: deals)

    await live.after_write("POST", f"/api/deals/{DEAL_ID}/advance", 200)

    assert captured == [(["u1", "u2"], {"type": "deal_changed", "deal_id": DEAL_ID})]


async def test_conversation_write_signals_both_people(monkeypatch, captured):
    conv = {"_id": CONV_ID, "participants": [{"user_id": "u1"}, {"user_id": "u2"}]}
    monkeypatch.setattr(
        "app.modules.communication.repository.get_conversation", AsyncMock(return_value=conv)
    )

    await live.after_write("POST", f"/api/conversations/{CONV_ID}/messages", 201)

    assert captured == [(["u1", "u2"], {"type": "conversation_changed", "conversation_id": CONV_ID})]


@pytest.mark.parametrize(
    "method,path,status",
    [
        ("GET", f"/api/deals/{DEAL_ID}", 200),  # reads never signal
        ("POST", f"/api/deals/{DEAL_ID}/advance", 403),  # failed writes never signal
        ("POST", f"/api/deals/{DEAL_ID}/advance", 500),
        ("POST", "/api/deals/reminders/run", 200),  # not a deal id
        ("POST", "/api/profiles/me", 200),  # not a deal or conversation
    ],
)
async def test_no_signal(monkeypatch, captured, method, path, status):
    lookup = AsyncMock()
    monkeypatch.setattr("app.core.database.get_collection", lambda name: lookup)

    await live.after_write(method, path, status)

    assert captured == []
    lookup.find_one.assert_not_called()


async def test_after_write_never_raises(monkeypatch, captured):
    def broken(name):
        raise RuntimeError("db down")

    monkeypatch.setattr("app.core.database.get_collection", broken)

    await live.after_write("POST", f"/api/deals/{DEAL_ID}/advance", 200)

    assert captured == []


def test_middleware_signals_after_the_response_with_its_status(monkeypatch):
    seen: list[tuple[str, str, int]] = []

    async def fake_after_write(method, path, status):
        seen.append((method, path, status))

    monkeypatch.setattr(live, "after_write", fake_after_write)
    app = FastAPI()
    app.add_middleware(live.LiveSignalMiddleware)

    @app.post("/api/deals/{deal_id}/advance")
    async def advance(deal_id: str):
        return {"ok": True}

    @app.get("/api/deals/{deal_id}")
    async def read(deal_id: str):
        return {"ok": True}

    with TestClient(app) as client:
        assert client.post(f"/api/deals/{DEAL_ID}/advance").json() == {"ok": True}
        assert client.get(f"/api/deals/{DEAL_ID}").status_code == 200

    assert seen == [("POST", f"/api/deals/{DEAL_ID}/advance", 200)]


async def test_new_notification_is_signalled_to_its_user(monkeypatch, captured):
    from app.modules.notifications import service

    monkeypatch.setattr(
        service.repo,
        "create_notification",
        AsyncMock(return_value={"_id": "n1", "user_id": "u1", "type": "deal_update",
                                "data": {"deal_id": DEAL_ID}, "is_read": False}),
    )

    await service.create_notification("u1", "deal_update", {"deal_id": DEAL_ID})

    assert captured == [(["u1"], {"type": "notification", "notification_type": "deal_update",
                                  "data": {"deal_id": DEAL_ID}})]


# ── the socket ───────────────────────────────────────────────────


@pytest.fixture
def socket_client(monkeypatch):
    async def fake_user(token):
        if token != "good-token":
            raise HTTPException(401, "Invalid session")
        return {"_id": "user-a"}

    monkeypatch.setattr("app.core.dependencies.get_current_user_from_token", fake_user)
    app = FastAPI()
    app.include_router(live.router)
    with TestClient(app) as client:
        yield client


def test_socket_authenticates_and_answers_ping(socket_client):
    with socket_client.websocket_connect("/api/live") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        assert ws.receive_json() == {"type": "connected"}
        assert live.hub.connected("user-a") == 1
        ws.send_text(json.dumps({"type": "ping"}))
        assert ws.receive_json() == {"type": "pong"}
    assert live.hub.connected("user-a") == 0


def test_socket_accepts_the_session_cookie(socket_client):
    socket_client.cookies.set("session_token", "good-token")
    with socket_client.websocket_connect("/api/live") as ws:
        ws.send_text(json.dumps({"type": "auth"}))
        assert ws.receive_json() == {"type": "connected"}


@pytest.mark.parametrize(
    "first,code",
    [
        (json.dumps({"type": "auth", "token": "bad-token"}), live.WS_CLOSE_AUTH),
        (json.dumps({"type": "auth"}), live.WS_CLOSE_AUTH),  # no token, no cookie
        (json.dumps({"type": "ping"}), live.WS_CLOSE_AUTH),  # must authenticate first
        ("not json", live.WS_CLOSE_BAD_REQUEST),
    ],
)
def test_socket_refuses(socket_client, first, code):
    with socket_client.websocket_connect("/api/live") as ws:
        ws.send_text(first)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == code
    assert live.hub.connected("user-a") == 0


def test_socket_times_out_without_auth(socket_client, monkeypatch):
    monkeypatch.setattr(live, "AUTH_TIMEOUT_SECONDS", 0.05)
    with socket_client.websocket_connect("/api/live") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == live.WS_CLOSE_AUTH
