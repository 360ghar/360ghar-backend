"""Simulate a changed object even when the server ignores the precondition."""

from unittest.mock import Mock

import httpx
import pytest

from tours360_gpu import pipeline, video
from tours360_gpu.handlers import JobFailure

TOKEN = "a" * 32 + "-12"


class Body(httpx.SyncByteStream):
    consumed = False

    def __iter__(self):
        self.consumed = True
        yield b"same"


@pytest.mark.parametrize(
    "status,tag", [(412, TOKEN), (200, None), (200, "changed"), (200, 'W/"weak"'), (200, '""')]
)
def test_reject_before_read(monkeypatch, job_request, status, tag):
    job_request.params["video_etag"] = TOKEN
    job_request.inputs[0].size_bytes = 4
    stream = Body()

    def respond(request):
        assert request.headers["If-Match"] == '"' + TOKEN + '"'
        return httpx.Response(status, stream=stream, headers={"ETag": tag} if tag else {})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(pipeline.httpx, "Client", lambda **kwargs: client)
    reconstruct = Mock()
    monkeypatch.setattr(video, "reconstruct", reconstruct)
    with pytest.raises(JobFailure) as failure:
        pipeline.execute(job_request, lambda _: None)
    assert failure.value.code == "input_unavailable"
    assert not failure.value.retryable
    assert "https:" not in str(failure.value) and "Signature" not in str(failure.value)
    assert not stream.consumed
    reconstruct.assert_not_called()


@pytest.mark.parametrize("etag", [TOKEN, '"' + TOKEN + '"'])
def test_quoted_multipart_if_match(monkeypatch, job_request, etag):
    job_request.params["video_etag"] = etag
    job_request.inputs[0].size_bytes = 4
    job_request.outputs.clear()
    stream = Body()

    def respond(request):
        assert request.headers["If-Match"] == '"' + TOKEN + '"'
        return httpx.Response(200, stream=stream, headers={"ETag": '"' + TOKEN + '"'})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(pipeline.httpx, "Client", lambda **kwargs: client)

    def consume(tools, *args):
        assert (tools.root / "video.mp4").read_bytes() == b"same"
        return {"ok": True}

    monkeypatch.setattr(video, "reconstruct", consume)
    assert pipeline.execute(job_request, lambda _: None).data == {"ok": True}
    assert stream.consumed


@pytest.mark.parametrize("tag", [None, "", "*", '"bad","more"', "a\r\nb"])
def test_reject_invalid_precondition_before_http(monkeypatch, job_request, tag):
    job_request.params["video_etag"] = tag
    probe = Mock(side_effect=AssertionError("No signed request allowed"))
    monkeypatch.setattr(httpx.Client, "stream", probe)
    with pytest.raises(JobFailure):
        pipeline.execute(job_request, lambda _: None)
    probe.assert_not_called()


def test_storage_exception_does_not_expose_signed_url(monkeypatch, job_request):
    job_request.params["video_etag"] = TOKEN

    def respond(request):
        raise httpx.ReadTimeout(f"GET failed at {request.url}", request=request)

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(pipeline.httpx, "Client", lambda **kwargs: client)
    with pytest.raises(JobFailure) as failure:
        pipeline.execute(job_request, lambda _: None)
    assert failure.value.code == "input_unavailable"
    assert failure.value.retryable
    assert str(failure.value) == "Storage transfer failed"
    assert failure.value.__suppress_context__
