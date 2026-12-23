"""Owner-only, explicit co-view invitations across independent sockets."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager, nullcontext
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.config import settings
from app.services.tour import co_view
from app.services.tour.tours import publish_tour, unpublish_tour
from tests.api.test_publication_v2 import fixture_tour
from tests.api.test_publication_v2 import store as store

pytestmark = pytest.mark.asyncio


class Socket:
    @property
    def query_params(self):
        raise AssertionError("Co-view must ignore all URL credentials")

    def __init__(self):
        self.inbox = asyncio.Queue()
        self.outbox = asyncio.Queue()

    async def accept(self):
        pass

    def write(self, **frame):
        self.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(frame)})

    async def receive(self):
        return await self.inbox.get()

    async def send_json(self, value):
        self.outbox.put_nowait(value)

    async def close(self, code):
        self.outbox.put_nowait(code)

    async def read(self):
        return await asyncio.wait_for(self.outbox.get(), 3)


class Broker:
    """Fake for offline runs. The same handshake also runs with loopback Redis."""

    def __init__(self):
        self.state = {}
        self.listeners = {}
        self.attempts = 0

    def pipeline(self):
        return nullcontext(self)

    def incr(self, key):
        self.attempts += 1

    def expire(self, *args, **kwargs):
        pass

    async def execute(self):
        return [self.attempts, True]

    async def get(self, key):
        return self.state.get(key)

    async def set(self, key, value, *, ex, nx=False, xx=False):
        assert ex == 60
        if nx and key in self.state or xx and key not in self.state:
            return False
        self.state[key] = value
        return True

    async def delete(self, key):
        self.state.pop(key, None)

    async def publish(self, key, msg):
        for queue in self.listeners.get(key, []):
            queue.put_nowait(msg)

    @asynccontextmanager
    async def pubsub(self):
        queue = asyncio.Queue()
        listeners = self.listeners

        class Subscription:
            async def subscribe(self, key):
                listeners.setdefault(key, []).append(queue)

            async def get_message(self, *, ignore_subscribe_messages, timeout):
                try:
                    return await asyncio.wait_for(queue.get(), timeout)
                except TimeoutError:
                    return None

        yield Subscription()


@pytest.fixture
def room(monkeypatch):
    broker = Broker()
    monkeypatch.setattr(settings, "CACHE_KEY_PREFIX", f"test:{uuid4()}:")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/14")
    if os.environ.get("CO_VIEW_LOCAL_REDIS") != "1":
        monkeypatch.setattr(Redis, "from_url", lambda *a, **kw: nullcontext(broker))
    monkeypatch.setattr(co_view, "verify_supabase_token", AsyncMock(return_value={"id": "owner"}))

    async def check(tid, scene, owner=None):
        if tid != "tour" or scene not in ("a", "b") or owner not in (None, "owner"):
            raise co_view.Denied
        return "generation"

    monkeypatch.setattr(co_view, "_release", check)
    return broker


@asynccontextmanager
async def connect(tid="tour", **first):
    ws = Socket()
    ws.write(**first)
    task = asyncio.create_task(co_view.serve(ws, tid, "127.0.0.1"))
    try:
        yield ws
    finally:
        ws.inbox.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(task, 3)


async def test_sync_disconnect_and_no_replay(room):
    async with connect(type="host", token="secret", scene_id="a") as host:
        ready = await host.read()
        assert ready["type"] == "ready" and ready["expires_in"] == 1800
        invite = ready["invite"]
        assert len(invite) == 43
        assert "secret" not in str(room.state) and invite not in str(room.state)
        async with connect("other", type="join", invite=invite) as other:
            assert await other.read() == 4403
        async with connect(type="join", invite=invite) as viewer:
            assert await viewer.read() == {"type": "scene", "scene_id": "a"}
            viewer.write(type="ping")
            assert await viewer.read() == {"type": "pong"}
            host.write(type="scene", scene_id="b")
            assert await host.read() == await viewer.read() == {"type": "scene", "scene_id": "b"}
            host.inbox.put_nowait({"type": "websocket.disconnect"})
            assert await viewer.read() == {"type": "end"}
            assert await viewer.read() == 1000
    async with connect(type="join", invite=invite) as replay:
        assert await replay.read() == 4403


async def test_forbidden_and_unavailable(room, monkeypatch):
    async with connect(type="host", token="secret", scene_id="a") as host:
        async with connect(type="join", invite=(await host.read())["invite"]) as viewer:
            assert (await viewer.read())["scene_id"] == "a"
            viewer.write(type="scene", scene_id="b")
            assert await viewer.read() == 4403
            host.write(type="scene", scene_id="foreign")
            assert await host.read() == 4403
    for extra in ({"email": "no"}, {"token": "x" * 8192}):
        async with connect(**({"type": "host", "token": "secret", "scene_id": "a"} | extra)) as ws:
            assert await ws.read() == 4403
    monkeypatch.setattr(co_view, "verify_supabase_token", AsyncMock(return_value=None))
    async with connect(type="host", token="bad", scene_id="a") as ws:
        assert await ws.read() == 4403
    monkeypatch.setattr(settings, "REDIS_URL", "")
    async with connect(type="host", token="bad", scene_id="a") as ws:
        assert await ws.read() == 1013


async def test_revocation_rate_and_expiry(room, monkeypatch):
    monkeypatch.setattr(co_view, "CHECK_SECONDS", 0.05)
    async with connect(type="host", token="secret", scene_id="a") as ws:
        assert (await ws.read())["type"] == "ready"
        for _ in range(6):
            ws.write(type="ping")
        for _ in range(5):
            assert await ws.read() == {"type": "pong"}
        assert await ws.read() == 4403
    async with connect(type="host", token="secret", scene_id="a") as ws:
        assert (await ws.read())["type"] == "ready"
        monkeypatch.setattr(co_view, "_release", AsyncMock(return_value="replaced"))
        assert await ws.read() == 4403
    monkeypatch.setattr(co_view, "MAX_SECONDS", 0.1)
    async with connect(type="host", token="secret", scene_id="a") as ws:
        assert (await ws.read())["type"] == "ready"
        assert await ws.read() == {"type": "end"}
        assert await ws.read() == 4408


async def test_release_ownership_scene_and_unpublish(db_session, test_user, store, monkeypatch):
    monkeypatch.setattr(co_view, "AsyncSessionLocal", lambda: nullcontext(db_session))
    t = await fixture_tour(db_session, test_user, store)
    published = await publish_tour(db_session, t.id, test_user.id)
    sid = published.scenes[0].id
    assert (
        await co_view._release(t.id, sid, test_user.supabase_user_id)
        == published.release_generation
    )
    with pytest.raises(co_view.Denied):
        await co_view._release(t.id, sid, "another")
    with pytest.raises(co_view.Denied):
        await co_view._release(t.id, str(uuid4()))
    await unpublish_tour(db_session, t.id, test_user.id)
    with pytest.raises(co_view.Denied):
        await co_view._release(t.id, sid)


async def test_heartbeat_keeps_idle_host_and_viewer_connected(room, monkeypatch):
    elapsed = 0
    monkeypatch.setattr(co_view, "monotonic", lambda: elapsed)
    async with connect(type="host", token="secret", scene_id="a") as host:
        ready = await host.read()
        async with connect(type="join", invite=ready["invite"]) as viewer:
            assert await viewer.read() == {"type": "scene", "scene_id": "a"}
            for _ in range(9):
                elapsed += 20
                for socket in (host, viewer):
                    socket.write(type="ping")
                    assert await socket.read() == {"type": "pong"}
            host.write(type="scene", scene_id="b")
            assert await host.read() == await viewer.read() == {"type": "scene", "scene_id": "b"}
