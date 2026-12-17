"""GPU backends, the backend factory and the callback URL. No network: the Modal
backend talks to an ``httpx.MockTransport``."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import settings
from app.services.compute.contract import SIGNATURE_HEADER, GpuJobRequest, verify_signature
from app.services.compute.gpu import (
    GpuBackend,
    GpuBackendError,
    GpuNotConfiguredError,
    LocalFakeGpuBackend,
    ModalHttpGpuBackend,
    get_gpu_backend,
    gpu_callback_url,
    job_timeout_s,
    set_gpu_backend,
)

ROOT = Path(__file__).resolve().parents[4]
GOLDEN_JOB = ROOT / "workers" / "gpu" / "contract" / "gpu-job-v1.example.json"
NOW = 1765965600


@pytest.fixture(autouse=True)
def no_override() -> Iterator[None]:
    set_gpu_backend(None)
    yield
    set_gpu_backend(None)


def _request() -> GpuJobRequest:
    return GpuJobRequest.model_validate(json.loads(GOLDEN_JOB.read_text()))


def _modal(handler, **kwargs: Any) -> ModalHttpGpuBackend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ModalHttpGpuBackend(
        base_url="https://gpu.example.test/",
        token_id="wk-test",
        token_secret="ws-test",
        webhook_secret="gpu-secret",
        client=client,
        clock=lambda: NOW,
        **kwargs,
    )


async def test_fake_backend_records_calls():
    backend = LocalFakeGpuBackend()
    assert isinstance(backend, GpuBackend)

    external_id = await backend.submit(_request())

    assert backend.external_ids == [external_id]
    assert (await backend.poll(external_id)).state == "queued"
    assert (await backend.poll("fake-unknown")).state == "unknown"
    await backend.cancel(external_id)
    assert backend.cancelled == [external_id]


async def test_modal_backend_signs_submit_and_sends_proxy_auth():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"external_id": "fc-123"})

    backend = _modal(handler)
    assert isinstance(backend, GpuBackend)

    assert await backend.submit(_request()) == "fc-123"

    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "https://gpu.example.test/submit"
    assert request.headers["Modal-Key"] == "wk-test"
    assert request.headers["Modal-Secret"] == "ws-test"
    body = request.content
    assert json.loads(body)["schema"] == "tours360.gpu-job/1"
    assert verify_signature("gpu-secret", body, request.headers[SIGNATURE_HEADER], now=NOW)


async def test_modal_backend_poll_and_cancel():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.raw_path.decode()))
        if request.url.path.startswith("/status/"):
            return httpx.Response(200, json={"state": "running", "event": None})
        return httpx.Response(200, json={"cancelled": True})

    backend = _modal(handler)

    assert (await backend.poll("fc/1")).state == "running"
    await backend.cancel("fc-1")
    assert calls == [("GET", "/status/fc%2F1"), ("POST", "/cancel/fc-1")]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"external_id": ""}),
        httpx.Response(200, json=["fc-1"]),
    ],
)
async def test_modal_backend_bad_answers_raise(response):
    backend = _modal(lambda request: response)

    with pytest.raises(GpuBackendError):
        await backend.submit(_request())


async def test_modal_backend_transport_error_and_bad_status():
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(GpuBackendError):
        await _modal(broken).cancel("fc-1")
    with pytest.raises(GpuBackendError):
        await _modal(lambda request: httpx.Response(200, json={"state": "lost"})).poll("fc-1")


def test_get_gpu_backend_follows_the_settings(monkeypatch):
    monkeypatch.setattr(settings, "GPU_BACKEND", "disabled")
    with pytest.raises(GpuNotConfiguredError) as raised:
        get_gpu_backend()
    assert raised.value.status_code == 503
    assert raised.value.error_code == "GPU_NOT_CONFIGURED"

    monkeypatch.setattr(settings, "GPU_BACKEND", "fake")
    fake = get_gpu_backend()
    assert isinstance(fake, LocalFakeGpuBackend)
    assert get_gpu_backend() is fake

    monkeypatch.setattr(settings, "GPU_BACKEND", "modal")
    monkeypatch.setattr(settings, "MODAL_GPU_BASE_URL", "https://gpu.example.test")
    monkeypatch.setattr(settings, "MODAL_TOKEN_ID", "wk-test")
    monkeypatch.setattr(settings, "MODAL_TOKEN_SECRET", "")
    monkeypatch.setattr(settings, "GPU_WEBHOOK_SECRET", "gpu-secret")
    with pytest.raises(GpuNotConfiguredError, match="MODAL_TOKEN_SECRET"):
        get_gpu_backend()
    monkeypatch.setattr(settings, "MODAL_TOKEN_SECRET", "ws-test")
    modal = get_gpu_backend()
    assert isinstance(modal, ModalHttpGpuBackend)
    assert modal.base_url == "https://gpu.example.test"

    override = LocalFakeGpuBackend()
    set_gpu_backend(override)
    assert get_gpu_backend() is override


def test_callback_url_and_timeout(monkeypatch):
    monkeypatch.setattr(settings, "GPU_CALLBACK_BASE_URL", "")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "")
    with pytest.raises(GpuNotConfiguredError):
        gpu_callback_url()

    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://api.example.test/")
    assert gpu_callback_url() == "https://api.example.test/api/v1/webhooks/gpu/events"
    monkeypatch.setattr(settings, "GPU_CALLBACK_BASE_URL", "https://hooks.example.test")
    assert gpu_callback_url() == "https://hooks.example.test/api/v1/webhooks/gpu/events"

    monkeypatch.setattr(settings, "GPU_JOB_TIMEOUT_S", 7200)
    assert job_timeout_s() == 7200


def test_gpu_job_timeout_setting_is_capped():
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(GPU_JOB_TIMEOUT_S=14401)
