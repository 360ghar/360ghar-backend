"""Exercise real FastAPI request binding and replay safety with a fake scheduler."""

from __future__ import annotations

import asyncio
import json
import runpy
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from app.services.compute.contract import SIGNATURE_HEADER, sign_body

ROOT = Path(__file__).resolve().parents[4] / "workers/gpu"
pytestmark = pytest.mark.asyncio


class Scheduler:
    def __init__(self):
        self.calls = []
        self.records = {}
        self.events = {}

    async def put(self, key, value, *, skip_if_exists=False):
        if key in self.records and skip_if_exists:
            return False
        self.records[key] = value
        return True

    async def get(self, key):
        return self.records.get(key)

    async def spawn(self, job):
        self.calls.append(job)
        name = f"fc-{len(self.calls)}"
        await asyncio.sleep(0)
        return SimpleNamespace(object_id=name)

    def function(self, external_id):
        async def read(timeout):
            if external_id not in self.events:
                raise TimeoutError
            return self.events[external_id]

        return SimpleNamespace(get=SimpleNamespace(aio=read))


@pytest.fixture
def gateway(monkeypatch):
    scheduler = Scheduler()
    fake = MagicMock()
    fake.Dict.from_name.return_value = SimpleNamespace(
        put=SimpleNamespace(aio=scheduler.put), get=SimpleNamespace(aio=scheduler.get)
    )
    fake.App.return_value.function.return_value = lambda fn: fn
    fake.asgi_app.return_value = lambda fn: fn
    fake.FunctionCall.from_id = scheduler.function
    monkeypatch.setitem(sys.modules, "modal", fake)
    monkeypatch.setenv("GPU_WEBHOOK_SECRET", "test-secret")
    monkeypatch.syspath_prepend(str(ROOT / "src"))
    module = runpy.run_path(str(ROOT / "modal_app.py"))
    monkeypatch.setattr(module["run"], "spawn", SimpleNamespace(aio=scheduler.spawn), raising=False)
    app = module["api"]()
    scheduler.app = app
    scheduler.run = module["run"]
    fake.current_function_call_id.return_value = "fc-1"
    job = json.loads((ROOT / "contract/gpu-job-v1.example.json").read_text())

    async def send(attempt=1, signed=True):
        job["params"]["dispatch_attempt"] = attempt
        body = json.dumps(job).encode()
        headers = (
            {SIGNATURE_HEADER: sign_body("test-secret", body, timestamp=int(time.time()))}
            if signed
            else {}
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post("/submit", content=body, headers=headers)

    return scheduler, send


async def test_submit_read_body_and_reserve_once(gateway):
    scheduler, send = gateway
    assert (await send(signed=False)).status_code == 401
    assert (await send(attempt=3)).status_code == 422
    assert not scheduler.calls
    responses = await asyncio.gather(send(), send())
    assert sorted(r.status_code for r in responses) == [200, 503]
    assert (await send()).json() == {"external_id": "fc-1"}
    assert (await send(2)).json() == {"external_id": "fc-1"}
    assert len(scheduler.calls) == 1


async def test_retry_only_matching_terminal_failure_and_deduplicate_replays(gateway):
    scheduler, send = gateway
    assert (await send()).status_code == 200
    event = json.loads((ROOT / "contract/gpu-event-v1.example.json").read_text())
    event["external_id"] = "fc-1"
    scheduler.events["fc-1"] = event
    assert (await send(2)).json() == {"external_id": "fc-1"}
    event.update(
        event="failed",
        result=None,
        error={"code": "internal", "message": "failed", "retryable": False},
    )
    assert (await send(2)).json() == {"external_id": "fc-1"}
    event["error"]["retryable"] = True
    event["external_id"] = "other"
    assert (await send(2)).json() == {"external_id": "fc-1"}
    event["external_id"] = "fc-1"
    assert (await send()).json() == {"external_id": "fc-1"}
    assert len(scheduler.calls) == 1
    responses = await asyncio.gather(send(2), send(2))
    assert sorted(r.status_code for r in responses) == [200, 503]
    scheduler.events.clear()
    assert (await send(2)).json() == {"external_id": "fc-2"}
    assert len(scheduler.calls) == 2


@pytest.mark.parametrize("failed", [False, True])
async def test_final_transport_failure_preserves_terminal_event_for_polling(
    gateway, monkeypatch, failed, caplog
):
    scheduler, send = gateway
    assert (await send()).json() == {"external_id": "fc-1"}
    namespace = scheduler.run.__globals__
    sample = json.loads((ROOT / "contract/gpu-event-v1.example.json").read_text())
    sample["external_id"] = "fc-1"
    if failed:
        sample.update(
            event="failed",
            result=None,
            error={"code": "internal", "message": "failed", "retryable": False},
        )
    event = namespace["GpuEvent"].model_validate(sample)
    monkeypatch.setitem(namespace, "run_job", MagicMock(return_value=event))
    missed = MagicMock(side_effect=httpx.ConnectError("sensitive-callback-error"))
    monkeypatch.setitem(namespace, "post_event", missed)
    scheduler.events["fc-1"] = scheduler.run(scheduler.calls[0])
    missed.assert_called_once()
    assert "sensitive-callback-error" not in caplog.text
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=scheduler.app), base_url="http://test"
    ) as client:
        status = await client.get("/status/fc-1")
    assert status.json() == {
        "state": event.event,
        "event": event.model_dump(mode="json", by_alias=True),
    }
    assert (await send(2)).json() == {"external_id": "fc-1"}
    assert len(scheduler.calls) == 1


async def test_missing_first_dispatch_cannot_open_a_retry_slot(gateway):
    scheduler, send = gateway
    assert (await send(2)).status_code == 409
    assert scheduler.records == {}
    assert scheduler.calls == []
    assert (await send(1)).json() == {"external_id": "fc-1"}
