"""The WebSocket poll loops see rows that another session commits (WS0 plan, Task 3).

The worker process ends the jobs, so the API must read committed rows. The
poll loops read through ``_poll_session_factory``; here it is
``committed_session_factory`` on the test engine, and a second session writes
with real commits, the same as a worker on another host.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import update
from starlette.websockets import WebSocketDisconnect

from app.api.api_v1.endpoints import websocket as ws_module
from app.models.enums import AIJobType
from app.models.tours import AIJob
from app.services.tour_ai.jobs import cancel_ai_job, enqueue_job, update_job_status

DESCRIPTION_RESULT = {"descriptions": [{"scene_id": "scene-1", "description": "A bright hall."}]}


class FakeSocket:
    """``receive()`` waits until the test lets the client leave."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.left = asyncio.Event()
        self.close_code: int | None = None

    async def receive(self) -> dict[str, Any]:
        await self.left.wait()
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code

    def frames(self, frame_type: str) -> list[dict[str, Any]]:
        out = []
        for text in self.sent:
            frame = json.loads(text)
            if frame.get("type") == frame_type:
                out.append(frame)
        return out


async def _wait_until(condition, timeout: float = 5.0) -> None:
    async def _poll() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_poll(), timeout=timeout)


async def _leave(task: asyncio.Task, socket: FakeSocket) -> None:
    socket.left.set()
    with pytest.raises(WebSocketDisconnect):
        await asyncio.wait_for(task, timeout=5)


async def _set(factory, job_id: str, **values: Any) -> None:
    async with factory() as db:
        await db.execute(update(AIJob).where(AIJob.id == job_id).values(**values))
        await db.commit()


async def _enqueue(factory, user, job_type=AIJobType.generate_description) -> AIJob:
    async with factory() as db:
        return await enqueue_job(db, user_id=user.id, job_type=job_type, payload={"x": 1})


async def test_ws_sees_commits_from_another_session(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user)
    await _set(committed_session_factory, job.id, status="processing", progress=10)
    socket = FakeSocket()

    with (
        patch.object(ws_module, "_poll_session_factory", committed_session_factory),
        patch.object(ws_module, "JOB_POLL_INTERVAL_S", 0.05),
    ):
        task = asyncio.create_task(ws_module._serve_job(socket, job.id, committed_user.id))
        await _wait_until(lambda: len(socket.frames("job_update")) == 1)

        await _set(committed_session_factory, job.id, progress=60)
        await _wait_until(lambda: len(socket.frames("job_update")) == 2)

        async with committed_session_factory() as db:
            await update_job_status(db, job.id, "completed", 100, result=DESCRIPTION_RESULT)
        await _wait_until(lambda: len(socket.frames("job_update")) == 3)

        # The poll stopped: a later change to the final row sends nothing.
        await _set(committed_session_factory, job.id, progress=1)
        await asyncio.sleep(0.3)
        await _leave(task, socket)

    data = [frame["data"] for frame in socket.frames("job_update")]
    assert [(d["status"], d["progress"]) for d in data] == [
        ("processing", 10),
        ("processing", 60),
        ("completed", 100),
    ]
    assert data[-1]["result"] == DESCRIPTION_RESULT


async def test_ws_closes_with_4004_when_another_session_deletes_the_job(
    committed_session_factory, committed_user
):
    job = await _enqueue(committed_session_factory, committed_user)
    socket = FakeSocket()
    with (
        patch.object(ws_module, "_poll_session_factory", committed_session_factory),
        patch.object(ws_module, "JOB_POLL_INTERVAL_S", 0.05),
    ):
        task = asyncio.create_task(ws_module._serve_job(socket, job.id, committed_user.id))
        await _wait_until(lambda: len(socket.frames("job_update")) == 1)
        async with committed_session_factory() as db:
            await db.execute(AIJob.__table__.delete().where(AIJob.id == job.id))
            await db.commit()
        await asyncio.wait_for(task, timeout=5)
    assert socket.close_code == 4004


async def test_ws_user_sees_job_finished_in_another_session(
    committed_session_factory, committed_user
):
    before = await _enqueue(committed_session_factory, committed_user)
    async with committed_session_factory() as db:
        await update_job_status(db, before.id, "completed", 100, result=DESCRIPTION_RESULT)
    done = await _enqueue(committed_session_factory, committed_user)
    bad = await _enqueue(committed_session_factory, committed_user)
    cancelled = await _enqueue(committed_session_factory, committed_user)
    socket = FakeSocket()

    with (
        patch.object(ws_module, "_poll_session_factory", committed_session_factory),
        patch.object(ws_module, "USER_JOB_POLL_INTERVAL_S", 0.05),
    ):
        task = asyncio.create_task(ws_module._serve_user(socket, committed_user.id))
        await asyncio.sleep(0.2)  # a few polls; the job that ended before connect is not sent
        assert socket.frames("notification") == []

        async with committed_session_factory() as db:
            assert await cancel_ai_job(db, cancelled.id, committed_user.id)
        async with committed_session_factory() as db:
            await update_job_status(db, done.id, "completed", 100, result=DESCRIPTION_RESULT)
        async with committed_session_factory() as db:
            await update_job_status(db, bad.id, "failed", error_message="AI model failed")
        await _wait_until(lambda: len(socket.frames("notification")) == 2)
        await asyncio.sleep(0.3)  # later polls send no repeat
        await _leave(task, socket)

    notices = [frame["data"] for frame in socket.frames("notification")]
    assert [(n["id"], n["type"]) for n in notices] == [
        (done.id, "job_completed"),
        (bad.id, "job_failed"),
    ]
    assert notices[0]["title"] == "Processing complete"
    assert notices[1]["title"] == "Processing failed"
    assert notices[1]["message"] == "AI model failed"
