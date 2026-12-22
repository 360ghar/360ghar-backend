"""WebSocket channels: first-frame auth, close codes, row polling and typed frame shapes.

The DB sessions, token verification, job lookup and the finished-jobs query
are patched, so these run without a database. The poll loops themselves are
covered in ``test_websocket_job_polling.py``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.api_v1.endpoints import websocket as ws_module
from app.core.websocket import ConnectionManager
from app.schemas.realtime import (
    ClientAuthFrame,
    JobUpdateData,
    JobUpdateFrame,
    UserNotificationFrame,
    UserNotificationPayload,
)

MODULE = "app.api.api_v1.endpoints.websocket"


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):  # noqa: ANN002
        return False

    async def commit(self) -> None:
        return None


def _fake_session_factory() -> _FakeSession:
    """The handlers open ``AsyncSessionLocal()`` (auth) and ``_poll_session_factory()`` (reads)."""
    return _FakeSession()


def _sessions():
    """Patch both session factories. ``_poll_session_factory`` is bound at import."""
    return (
        patch(f"{MODULE}.AsyncSessionLocal", _fake_session_factory),
        patch(f"{MODULE}._poll_session_factory", _fake_session_factory),
    )


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(ws_module.router)
    return TestClient(app)


def _job(status: str = "processing", progress: int = 40) -> SimpleNamespace:
    return SimpleNamespace(status=status, progress=progress, error_message=None, result=None)


def test_job_channel_authenticates_with_first_frame(client):
    auth_sessions, poll_sessions = _sessions()
    with (
        auth_sessions,
        poll_sessions,
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        patch(f"{MODULE}.tour_ai.get_ai_job", AsyncMock(return_value=_job())),
        client.websocket_connect("/ws/jobs/job-1") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        frame = json.loads(ws.receive_text())

    assert frame == {
        "type": "job_update",
        "job_id": "job-1",
        "data": {
            "status": "processing",
            "progress": 40,
            "error_message": None,
            "result": None,
        },
    }


def test_token_in_query_string_is_not_accepted(client):
    """A token in the URL is ignored. Without an auth frame the socket closes with 4001."""
    with (
        patch(f"{MODULE}.AsyncSessionLocal", _fake_session_factory),
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        client.websocket_connect("/ws/user?token=good-token") as ws,
    ):
        ws.send_text(json.dumps({"type": "hello"}))
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
    assert exc_info.value.code == 4001


def test_invalid_token_closes_with_4001(client):
    with (
        patch(f"{MODULE}.AsyncSessionLocal", _fake_session_factory),
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=None)),
        client.websocket_connect("/ws/user") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "bad"}))
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
    assert exc_info.value.code == 4001


def test_unknown_job_closes_with_4004(client):
    auth_sessions, poll_sessions = _sessions()
    with (
        auth_sessions,
        poll_sessions,
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        patch(
            f"{MODULE}.tour_ai.get_ai_job", AsyncMock(side_effect=HTTPException(status_code=404))
        ),
        client.websocket_connect("/ws/jobs/missing") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
    assert exc_info.value.code == 4004


def test_job_channel_pushes_a_change_found_by_the_poll(client):
    """After the snapshot, the route reads the job row on each tick and sends a changed state."""
    auth_sessions, poll_sessions = _sessions()
    with (
        auth_sessions,
        poll_sessions,
        patch(f"{MODULE}.JOB_POLL_INTERVAL_S", 0.01),
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        patch(
            f"{MODULE}.tour_ai.get_ai_job",
            AsyncMock(side_effect=[_job("processing"), _job("processing"), _job("completed", 100)]),
        ) as get_job,
        client.websocket_connect("/ws/jobs/job-1") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        snapshot = json.loads(ws.receive_text())
        change = json.loads(ws.receive_text())

    assert snapshot["data"]["status"] == "processing"
    assert change["type"] == "job_update"
    assert change["data"]["status"] == "completed"
    assert change["data"]["progress"] == 100
    # The poll stops after a final state: no read after the completed one.
    assert get_job.await_count == 3


def test_job_removed_during_the_poll_closes_with_4004(client):
    auth_sessions, poll_sessions = _sessions()
    with (
        auth_sessions,
        poll_sessions,
        patch(f"{MODULE}.JOB_POLL_INTERVAL_S", 0.01),
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        patch(
            f"{MODULE}.tour_ai.get_ai_job",
            AsyncMock(side_effect=[_job(), HTTPException(status_code=404)]),
        ),
        client.websocket_connect("/ws/jobs/job-1") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        assert json.loads(ws.receive_text())["type"] == "job_update"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
    assert exc_info.value.code == 4004


def test_job_channel_answers_ping(client):
    auth_sessions, poll_sessions = _sessions()
    with (
        auth_sessions,
        poll_sessions,
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        patch(f"{MODULE}.tour_ai.get_ai_job", AsyncMock(return_value=_job())),
        client.websocket_connect("/ws/jobs/job-1") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        ws.receive_text()  # snapshot
        ws.send_text("ping")
        assert ws.receive_text() == "pong"


@pytest.mark.asyncio
async def test_job_snapshot_lock_is_scoped_per_job():
    manager = ConnectionManager()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_snapshot(job_id: str) -> None:
        async with manager.job_snapshot_section(job_id):
            entered.set()
            await release.wait()

    first = asyncio.create_task(hold_snapshot("job-a"))
    await entered.wait()

    async def acquire_other_job() -> bool:
        async with manager.job_snapshot_section("job-b"):
            return True

    assert await asyncio.wait_for(acquire_other_job(), timeout=0.1)

    same_job = asyncio.create_task(hold_snapshot("job-a"))
    await asyncio.sleep(0)
    assert not same_job.done()

    release.set()
    await asyncio.wait_for(first, timeout=0.1)
    await asyncio.wait_for(same_job, timeout=0.1)


def test_tour_channel_is_not_mounted():
    """No client connects to /ws/tours, and nothing emits to it, so the route is gone."""
    paths = {getattr(route, "path", None) for route in ws_module.router.routes}
    assert "/ws/tours/{tour_id}" not in paths
    assert {"/ws/jobs/{job_id}", "/ws/user"} <= paths


def test_user_channel_sends_connected_frame(client):
    auth_sessions, poll_sessions = _sessions()
    with (
        auth_sessions,
        poll_sessions,
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        patch(f"{MODULE}._db_now", AsyncMock(return_value=datetime(2026, 12, 17, tzinfo=UTC))),
        client.websocket_connect("/ws/user") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        frame = json.loads(ws.receive_text())
    assert frame["type"] == "connected"


def test_user_channel_sends_job_notices_from_the_poll(client):
    finished = SimpleNamespace(
        id="job-9",
        status="completed",
        error_message=None,
        completed_at=datetime(2026, 12, 17, 9, 30, tzinfo=UTC),
    )
    auth_sessions, poll_sessions = _sessions()
    with (
        auth_sessions,
        poll_sessions,
        patch(f"{MODULE}.USER_JOB_POLL_INTERVAL_S", 0.01),
        patch(f"{MODULE}.resolve_websocket_user_id", AsyncMock(return_value=7)),
        patch(f"{MODULE}._db_now", AsyncMock(return_value=datetime(2026, 12, 17, tzinfo=UTC))),
        patch(f"{MODULE}._read_finished_jobs", AsyncMock(return_value=[finished])),
        client.websocket_connect("/ws/user") as ws,
    ):
        ws.send_text(json.dumps({"type": "auth", "token": "good-token"}))
        assert json.loads(ws.receive_text())["type"] == "connected"
        notice = json.loads(ws.receive_text())

    assert notice == {
        "type": "notification",
        "data": {
            "id": "job-9",
            "type": "job_completed",
            "title": "Processing complete",
            "message": "Your tour job has finished.",
            "created_at": "2026-12-17T09:30:00Z",
        },
    }


def test_auth_frame_rejects_unknown_keys():
    with pytest.raises(ValueError):
        ClientAuthFrame.model_validate({"type": "auth", "token": "t", "extra": 1})


def test_job_frame_schema_nests_status_under_data():
    frame = JobUpdateFrame(job_id="j", data=JobUpdateData(status="failed", error_message="boom"))
    payload = json.loads(frame.model_dump_json())
    assert set(payload) == {"type", "job_id", "data"}
    assert set(payload["data"]) == {"status", "progress", "error_message", "result"}
    assert payload["data"]["status"] == "failed"


def test_notification_frame_schema_fields_and_utc_timestamp():
    from datetime import datetime

    frame = UserNotificationFrame(
        data=UserNotificationPayload(
            id="n1",
            type="booking_confirmed",
            title="Booked",
            message="Your booking is confirmed",
            created_at=datetime(2026, 10, 14, 9, 30),
        )
    )
    payload = json.loads(frame.model_dump_json())
    assert payload["type"] == "notification"
    assert set(payload["data"]) == {"id", "type", "title", "message", "created_at"}
    assert payload["data"]["created_at"] == "2026-10-14T09:30:00Z"
