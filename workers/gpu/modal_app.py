"""Modal app of the tours GPU worker. The live deploy and calls are NOT-RUN.

Deploy (needs a Modal account; not done in this repo):

    uv run --with modal modal deploy modal_app.py

One web app with proxy auth serves the three calls that
``ModalHttpGpuBackend`` (``app/services/compute/gpu.py`` in the API) makes:

- ``POST {base}/submit``: body ``tours360.gpu-job/1``, signed with
  ``X-Tours-GPU-Signature``. Starts ``run`` and returns ``{"external_id"}``
  (the Modal function call id).
- ``GET {base}/status/{external_id}``: ``{"state", "event"}``. ``state`` is
  ``queued``, ``running``, ``completed``, ``failed`` or ``unknown``.
- ``POST {base}/cancel/{external_id}``: cancels the call.

Modal proxy auth needs the headers ``Modal-Key`` and ``Modal-Secret`` (a Modal
proxy auth token). The Modal secret ``tours360-gpu`` must hold
``GPU_WEBHOOK_SECRET`` (the same value as in the API).

The tests only parse this file. They do not import ``modal``.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import httpx
import modal
from pydantic import ValidationError

from tours360_gpu.contract import SIGNATURE_HEADER, GpuEvent, GpuJobRequest
from tours360_gpu.runner import post_event, run_job
from tours360_gpu.signing import verify_signature

HERE = Path(__file__).resolve().parent
APP_NAME = "tours360-gpu"
SECRET_NAME = "tours360-gpu"
GPU_TYPE = "L4"
# Hard GPU limit of one job (4 h). The API sends a smaller timeout_s in the job.
RUN_TIMEOUT_S = 14400
CALLBACK_TIMEOUT_S = 30.0

image = modal.Image.from_dockerfile(HERE / "Dockerfile", context_dir=HERE).pip_install(
    "fastapi[standard]>=0.115,<1"
)
app = modal.App(APP_NAME, image=image)
secrets = [modal.Secret.from_name(SECRET_NAME)]


@app.function(gpu=GPU_TYPE, timeout=RUN_TIMEOUT_S, secrets=secrets)
def run(job: dict[str, Any]) -> dict[str, Any]:
    """Run one job, send the final event to the callback URL, and return the event."""
    request = GpuJobRequest.model_validate(job)
    external_id = modal.current_function_call_id()
    secret = os.environ["GPU_WEBHOOK_SECRET"]
    with httpx.Client(timeout=CALLBACK_TIMEOUT_S) as client:

        def send(event: GpuEvent) -> None:
            post_event(event, request.callback.url, secret, client=client)

        event = run_job(request, external_id=external_id, gpu_type=GPU_TYPE, on_progress=send)
        send(event)
    return event.model_dump(mode="json", by_alias=True)


@app.function(secrets=secrets)
@modal.asgi_app(requires_proxy_auth=True)
def api() -> Any:
    from fastapi import FastAPI, HTTPException, Request

    web = FastAPI(title="tours360-gpu")

    @web.post("/submit")
    async def submit(request: Request) -> dict[str, str]:
        body = await request.body()
        secret = os.environ["GPU_WEBHOOK_SECRET"]
        header = request.headers.get(SIGNATURE_HEADER)
        if not verify_signature(secret, body, header, now=int(time.time())):
            raise HTTPException(status_code=401, detail="invalid signature")
        try:
            job = GpuJobRequest.model_validate_json(body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="invalid job") from exc
        call = await run.spawn.aio(job.model_dump(mode="json", by_alias=True))
        return {"external_id": call.object_id}

    @web.get("/status/{external_id}")
    async def status(external_id: str) -> dict[str, Any]:
        try:
            call = modal.FunctionCall.from_id(external_id)
            event = await call.get.aio(timeout=0)
        except TimeoutError:
            return {"state": "running", "event": None}
        except modal.exception.OutputExpiredError:
            return {"state": "unknown", "event": None}
        except modal.exception.NotFoundError:
            return {"state": "unknown", "event": None}
        except Exception:  # noqa: BLE001 - the call raised; the API fails the job
            return {"state": "failed", "event": None}
        state = "completed" if event.get("event") == "completed" else "failed"
        return {"state": state, "event": event}

    @web.post("/cancel/{external_id}")
    async def cancel(external_id: str) -> dict[str, bool]:
        call = modal.FunctionCall.from_id(external_id)
        await call.cancel.aio(terminate_containers=True)
        return {"cancelled": True}

    return web
