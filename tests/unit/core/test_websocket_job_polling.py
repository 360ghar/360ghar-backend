"""Row polling for ``/ws/jobs/{job_id}`` and ``/ws/user`` (WS0 plan, Task 3).

The worker process ends every tour AI job and has no sockets, so the API reads
the job rows. These tests drive ``_serve_job`` and ``_serve_user`` with a fake
socket and patched reads; no database is used.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.api.api_v1.endpoints import websocket as ws_module
from app.core.websocket import (
    ConnectionManager,
    job_completed_notification,
    job_failed_notification,
)

T0 = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)


class FakeSocket:
    """A socket whose client sends what the test puts in ``incoming``."""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[str] = []
        self.close_code: int | None = None

    async def receive(self) -> dict[str, Any]:
        return await self.incoming.get()

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code

    def client_sends(self, text: str) -> None:
        self.incoming.put_nowait({"type": "websocket.receive", "text": text})

    def client_leaves(self) -> None:
        self.incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})

    def frames(self, frame_type: str) -> list[dict[str, Any]]:
        out = []
        for text in self.sent:
            if text.startswith("{"):
                frame = json.loads(text)
                if frame.get("type") == frame_type:
                    out.append(frame)
        return out


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):  # noqa: ANN002
        return False


def _job(status: str, progress: int, error: str | None = None, result=None) -> SimpleNamespace:
    return SimpleNamespace(status=status, progress=progress, error_message=error, result=result)


async def _wait_until(condition, timeout: float = 2.0) -> None:
    async def _poll() -> None:
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout=timeout)


async def _finish(task: asyncio.Task, socket: FakeSocket) -> None:
    socket.client_leaves()
    with pytest.raises(WebSocketDisconnect):
        await asyncio.wait_for(task, timeout=2)


@pytest.fixture
def fast_polls():
    with (
        patch.object(ws_module, "_poll_session_factory", _FakeSession),
        patch.object(ws_module, "JOB_POLL_INTERVAL_S", 0.01),
        patch.object(ws_module, "USER_JOB_POLL_INTERVAL_S", 0.01),
    ):
        yield


# ---------------------------------------------------------------------------
# /ws/jobs/{job_id}
# ---------------------------------------------------------------------------


async def test_ws_pushes_only_changes(fast_polls):
    reads = [_job("processing", 10), _job("processing", 10), _job("processing", 60)]
    reads.append(_job("completed", 100, result={"descriptions": []}))
    socket = FakeSocket()
    with patch.object(ws_module.tour_ai, "get_ai_job", AsyncMock(side_effect=reads)):
        task = asyncio.create_task(ws_module._serve_job(socket, "job-1", 7))
        await _wait_until(lambda: len(socket.frames("job_update")) == 3)
        await asyncio.sleep(0.05)
        await _finish(task, socket)

    frames = socket.frames("job_update")
    assert [(f["data"]["status"], f["data"]["progress"]) for f in frames] == [
        ("processing", 10),
        ("processing", 60),
        ("completed", 100),
    ]
    assert frames[-1]["data"]["result"] == {"descriptions": []}
    assert all(f["job_id"] == "job-1" for f in frames)


async def test_ws_sends_a_change_in_error_or_result_only(fast_polls):
    reads = [_job("processing", 50), _job("processing", 50, result={"tour_id": "t"})]
    reads.append(_job("failed", 50, error="boom", result={"tour_id": "t"}))
    socket = FakeSocket()
    with patch.object(ws_module.tour_ai, "get_ai_job", AsyncMock(side_effect=reads)):
        task = asyncio.create_task(ws_module._serve_job(socket, "job-1", 7))
        await _wait_until(lambda: len(socket.frames("job_update")) == 3)
        await _finish(task, socket)

    data = [f["data"] for f in socket.frames("job_update")]
    assert data[1]["result"] == {"tour_id": "t"}
    assert data[2]["status"] == "failed" and data[2]["error_message"] == "boom"


async def test_ws_stops_polling_after_terminal(fast_polls):
    get_job = AsyncMock(side_effect=[_job("processing", 10), _job("cancelled", 10)])
    socket = FakeSocket()
    with patch.object(ws_module.tour_ai, "get_ai_job", get_job):
        task = asyncio.create_task(ws_module._serve_job(socket, "job-1", 7))
        await _wait_until(lambda: len(socket.frames("job_update")) == 2)
        await asyncio.sleep(0.1)  # about ten poll intervals
        assert get_job.await_count == 2
        # The socket stays open and still answers pings.
        socket.client_sends("ping")
        await _wait_until(lambda: "pong" in socket.sent)
        assert not task.done()
        await _finish(task, socket)


async def test_ws_does_not_poll_a_job_that_is_already_final(fast_polls):
    get_job = AsyncMock()
    socket = FakeSocket()
    with patch.object(ws_module.tour_ai, "get_ai_job", get_job):
        task = asyncio.create_task(
            ws_module._serve_job(
                socket, "job-1", 7, last_state=("completed", 100, None, {"descriptions": []})
            )
        )
        await asyncio.sleep(0.1)
        await _finish(task, socket)
    get_job.assert_not_awaited()
    assert socket.frames("job_update") == []


async def test_ws_skips_the_frame_that_the_snapshot_already_sent(fast_polls):
    get_job = AsyncMock(side_effect=[_job("processing", 10), _job("processing", 20)])
    socket = FakeSocket()
    with patch.object(ws_module.tour_ai, "get_ai_job", get_job):
        task = asyncio.create_task(
            ws_module._serve_job(socket, "job-1", 7, last_state=("processing", 10, None, None))
        )
        await _wait_until(lambda: len(socket.frames("job_update")) == 1)
        await _finish(task, socket)
    assert socket.frames("job_update")[0]["data"]["progress"] == 20


async def test_ws_closes_with_4004_when_the_job_disappears(fast_polls):
    get_job = AsyncMock(side_effect=[_job("processing", 10), HTTPException(status_code=404)])
    socket = FakeSocket()
    with patch.object(ws_module.tour_ai, "get_ai_job", get_job):
        await asyncio.wait_for(ws_module._serve_job(socket, "job-1", 7), timeout=2)
    assert socket.close_code == 4004


async def test_ws_keeps_the_socket_open_when_a_read_fails(fast_polls):
    get_job = AsyncMock(side_effect=[RuntimeError("database is down"), _job("processing", 10)])
    socket = FakeSocket()
    with patch.object(ws_module.tour_ai, "get_ai_job", get_job):
        task = asyncio.create_task(ws_module._serve_job(socket, "job-1", 7))
        await _wait_until(lambda: len(socket.frames("job_update")) == 1)
        await _finish(task, socket)
    assert socket.close_code is None


async def test_ws_polls_on_time_while_the_client_pings_often(fast_polls):
    """A message from the client must not restart the poll timer."""
    get_job = AsyncMock(return_value=_job("processing", 10))
    socket = FakeSocket()
    with (
        patch.object(ws_module, "JOB_POLL_INTERVAL_S", 0.05),
        patch.object(ws_module.tour_ai, "get_ai_job", get_job),
    ):
        task = asyncio.create_task(ws_module._serve_job(socket, "job-1", 7))
        for _ in range(40):  # a ping every 10 ms for 0.4 s
            socket.client_sends("ping")
            await asyncio.sleep(0.01)
        await _finish(task, socket)
    assert socket.sent.count("pong") >= 30
    assert get_job.await_count >= 4


async def test_ws_sends_a_heartbeat_when_nothing_changes(fast_polls):
    socket = FakeSocket()
    with (
        patch.object(ws_module, "HEARTBEAT_INTERVAL", 0.05),
        patch.object(
            ws_module.tour_ai, "get_ai_job", AsyncMock(return_value=_job("processing", 1))
        ),
    ):
        task = asyncio.create_task(ws_module._serve_job(socket, "job-1", 7))
        await _wait_until(lambda: len(socket.frames("heartbeat")) >= 2)
        await _finish(task, socket)
    assert len(socket.frames("job_update")) == 1


# ---------------------------------------------------------------------------
# /ws/user
# ---------------------------------------------------------------------------


def _finished(job_id: str, status: str, completed_at: datetime, error: str | None = None):
    return SimpleNamespace(id=job_id, status=status, error_message=error, completed_at=completed_at)


async def _old_broadcast_data(method: str, *args: Any) -> dict[str, Any]:
    """What ``ConnectionManager`` sends to a user socket for a finished job."""
    manager = ConnectionManager()
    socket = MagicMock()
    socket.client_state = WebSocketState.CONNECTED
    socket.send_text = AsyncMock()
    await manager.connect_user(socket, 7)
    await getattr(manager, method)(*args)
    return json.loads(socket.send_text.call_args.args[0])


async def test_ws_user_sends_job_notices_from_poll(fast_polls):
    rows = [
        _finished("job-done", "completed", T0 + timedelta(seconds=1)),
        _finished("job-bad", "failed", T0 + timedelta(seconds=2), error="AI model failed"),
    ]
    read = AsyncMock(return_value=rows)  # the same rows on every poll
    socket = FakeSocket()
    with (
        patch.object(ws_module, "_db_now", AsyncMock(return_value=T0)),
        patch.object(ws_module, "_read_finished_jobs", read),
    ):
        task = asyncio.create_task(ws_module._serve_user(socket, 7))
        await _wait_until(lambda: len(socket.frames("notification")) == 2)
        await _wait_until(lambda: read.await_count >= 5)
        await _finish(task, socket)

    notices = socket.frames("notification")
    assert len(notices) == 2  # no repeat on later polls
    done, bad = notices
    old_done = await _old_broadcast_data("broadcast_job_completion", "job-done", 7, {"ok": 1})
    old_bad = await _old_broadcast_data("broadcast_job_error", "job-bad", 7, "AI model failed")
    for new, old in ((done, old_done), (bad, old_bad)):
        assert new["type"] == old["type"] == "notification"
        assert set(new["data"]) == set(old["data"])
        assert {k: new["data"][k] for k in ("id", "type", "title", "message")} == {
            k: old["data"][k] for k in ("id", "type", "title", "message")
        }
    assert done["data"]["created_at"] == "2026-12-17T09:00:01Z"
    assert bad["data"]["created_at"] == "2026-12-17T09:00:02Z"


async def test_ws_user_reads_only_after_the_connect_time(fast_polls):
    read = AsyncMock(return_value=[])
    socket = FakeSocket()
    with (
        patch.object(ws_module, "_db_now", AsyncMock(return_value=T0)),
        patch.object(ws_module, "_read_finished_jobs", read),
    ):
        task = asyncio.create_task(ws_module._serve_user(socket, 7))
        await _wait_until(lambda: read.await_count >= 1)
        await _finish(task, socket)
    args, kwargs = read.await_args
    assert args[0] == 7
    assert kwargs["after"] == T0
    assert kwargs["limit"] == ws_module.USER_JOB_NOTICE_LIMIT


async def test_ws_user_excludes_sent_jobs_and_keeps_a_short_overlap(fast_polls):
    first = _finished("job-a", "completed", T0 + timedelta(minutes=5))
    read = AsyncMock(side_effect=[[first], [], []])
    socket = FakeSocket()
    with (
        patch.object(ws_module, "_db_now", AsyncMock(return_value=T0)),
        patch.object(ws_module, "_read_finished_jobs", read),
    ):
        task = asyncio.create_task(ws_module._serve_user(socket, 7))
        await _wait_until(lambda: read.await_count >= 3)
        await _finish(task, socket)
    _args, kwargs = read.await_args_list[1]
    # A row that commits a little after a newer one is still found.
    assert kwargs["after"] == first.completed_at - timedelta(seconds=ws_module.USER_JOB_OVERLAP_S)
    assert set(kwargs["exclude_ids"]) == {"job-a"}


async def test_ws_user_keeps_the_socket_open_when_a_read_fails(fast_polls):
    row = _finished("job-a", "completed", T0 + timedelta(seconds=1))
    read = AsyncMock(side_effect=[RuntimeError("database is down"), [row], []])
    socket = FakeSocket()
    with (
        patch.object(ws_module, "_db_now", AsyncMock(return_value=T0)),
        patch.object(ws_module, "_read_finished_jobs", read),
    ):
        task = asyncio.create_task(ws_module._serve_user(socket, 7))
        await _wait_until(lambda: len(socket.frames("notification")) == 1)
        await _finish(task, socket)


# ---------------------------------------------------------------------------
# Notification builders
# ---------------------------------------------------------------------------


def test_job_notification_builders():
    assert job_completed_notification("j1", T0) == {
        "id": "j1",
        "type": "job_completed",
        "title": "Processing complete",
        "message": "Your tour job has finished.",
        "created_at": T0,
    }
    assert job_failed_notification("j2", "boom", T0) == {
        "id": "j2",
        "type": "job_failed",
        "title": "Processing failed",
        "message": "boom",
        "created_at": T0,
    }
    # ``message`` is a required string in the frame schema.
    assert job_failed_notification("j3", None, T0)["message"]
