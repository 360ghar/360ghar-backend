"""run_job and post_event."""

from __future__ import annotations

import json

import httpx
import pytest

from tours360_gpu.contract import (
    GPU_JOB_TYPES,
    MAX_INPUT_BYTES,
    SIGNATURE_HEADER,
    GpuEvent,
    GpuJobRequest,
    GpuResult,
)
from tours360_gpu.handlers import HANDLERS, JobFailure
from tours360_gpu.runner import event_body, post_event, run_job
from tours360_gpu.signing import verify_signature

SECRET = "worker-test-secret"
URL = "https://api.example.test/api/v1/webhooks/gpu/events"


def _request(job_request: GpuJobRequest, **changes) -> GpuJobRequest:
    data = job_request.model_dump(mode="json")
    data.update(changes)
    return GpuJobRequest.model_validate(data)


@pytest.mark.parametrize("job_type", GPU_JOB_TYPES)
def test_every_slot_returns_not_implemented(job_request, job_type):
    request = _request(job_request, job_type=job_type, params={})

    event = run_job(request, external_id="fc-1")

    assert set(HANDLERS) == set(GPU_JOB_TYPES)
    assert event.event == "failed"
    assert event.job_id == request.job_id
    assert event.external_id == "fc-1"
    assert event.result is None
    assert event.error is not None
    assert event.error.code == "not_implemented"
    assert event.error.retryable is False
    assert event.metrics is not None


@pytest.mark.parametrize(
    ("job_type", "params", "size"),
    [
        ("video_to_world", {"video_duration_s": 601}, 1),
        ("video_to_tour", {}, MAX_INPUT_BYTES + 1),
        ("floorplan_build", {"plan": {"rooms": [{"id": str(i)} for i in range(16)]}}, 1),
    ],
)
def test_runner_limits(job_request, job_type, params, size):
    data = job_request.model_dump(mode="json")
    data.update(job_type=job_type, params=params)
    data["inputs"][0]["size_bytes"] = size
    request = GpuJobRequest.model_validate(data)
    called: list[str] = []

    def handler(req, report):
        called.append(req.job_id)
        return GpuResult()

    event = run_job(request, handlers={job_type: handler})

    assert called == []
    assert event.event == "failed"
    assert event.error is not None
    assert event.error.code == "limit_exceeded"
    assert event.error.retryable is False


def test_completed_event_has_result_metrics_and_progress(job_request):
    progress: list[GpuEvent] = []

    def handler(req, report):
        report(30)
        report(150)
        return GpuResult(outputs={"world.sog": req.outputs[0].key}, data={"splat_count": 7})

    event = run_job(
        job_request,
        external_id="fc-2",
        gpu_type="L4",
        on_progress=progress.append,
        handlers={job_request.job_type: handler},
    )

    assert event.event == "completed"
    assert event.progress == 100
    assert event.result is not None
    assert event.result.outputs == {"world.sog": job_request.outputs[0].key}
    assert event.metrics is not None and event.metrics.gpu_type == "L4"
    assert [(e.event, e.progress, e.external_id) for e in progress] == [
        ("progress", 30, "fc-2"),
        ("progress", 99, "fc-2"),
    ]


def test_a_progress_send_error_does_not_stop_the_job(job_request):
    def handler(req, report):
        report(40)
        return GpuResult(outputs={"world.sog": req.outputs[0].key})

    def unreachable(event):
        raise httpx.ConnectError("the API is down")

    event = run_job(job_request, on_progress=unreachable, handlers={job_request.job_type: handler})

    assert event.event == "completed"


def test_job_failure_and_unexpected_errors(job_request):
    def expected(req, report):
        raise JobFailure("input_unavailable", "the video URL gave 403", retryable=True)

    def unexpected(req, report):
        raise RuntimeError("boom")

    failed = run_job(job_request, handlers={job_request.job_type: expected})
    crashed = run_job(job_request, handlers={job_request.job_type: unexpected})

    assert failed.error is not None
    assert (failed.error.code, failed.error.retryable) == ("input_unavailable", True)
    assert crashed.error is not None
    assert (crashed.error.code, crashed.error.retryable) == ("internal", True)
    assert "RuntimeError: boom" in crashed.error.message


def _event(job_request: GpuJobRequest) -> GpuEvent:
    return run_job(job_request, external_id="fc-3")


def test_post_event_signs_body(job_request):
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"applied": True})

    event = _event(job_request)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        response = post_event(event, URL, SECRET, client=client, clock=lambda: 1_765_965_600)

    assert response.status_code == 200
    assert len(seen) == 1
    sent = seen[0]
    assert str(sent.url) == URL
    assert sent.headers["content-type"] == "application/json"
    assert sent.content == event_body(event)
    assert json.loads(sent.content)["schema"] == "tours360.gpu-event/1"
    assert verify_signature(SECRET, sent.content, sent.headers[SIGNATURE_HEADER], now=1_765_965_600)


def test_post_event_retries_409_then_succeeds(job_request):
    answers = iter([409, 503, 200])
    sleeps: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(answers))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        response = post_event(_event(job_request), URL, SECRET, client=client, sleep=sleeps.append)

    assert response.status_code == 200
    assert sleeps == [2.0, 4.0]


def test_post_event_gives_up_after_three_retries(job_request):
    calls: list[int] = []
    sleeps: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(502)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        response = post_event(_event(job_request), URL, SECRET, client=client, sleep=sleeps.append)

    assert response.status_code == 502
    assert len(calls) == 4
    assert sleeps == [2.0, 4.0, 8.0]


def test_post_event_does_not_retry_a_client_error(job_request):
    calls: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        response = post_event(_event(job_request), URL, SECRET, client=client, sleep=lambda s: None)

    assert response.status_code == 401
    assert len(calls) == 1


def test_post_event_retries_transport_errors(job_request):
    answers = iter([httpx.ConnectError("down"), httpx.Response(200)])

    def respond(request: httpx.Request) -> httpx.Response:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        response = post_event(_event(job_request), URL, SECRET, client=client, sleep=lambda s: None)

    assert response.status_code == 200


@pytest.mark.parametrize("version", [True, 1.0, "1", 2])
def test_version_must_be_exact_integer_one(job_request, version):
    request = _request(job_request, job_type="video_to_world", params={"build_version": version})
    event = run_job(request, external_id="fc-1")
    assert event.error and event.error.code == "not_implemented"
