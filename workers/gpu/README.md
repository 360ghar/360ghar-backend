# Tours GPU worker (`tours360-gpu-worker`)

This package runs the GPU jobs of 360 Tours v2. The API queues a job on the
`gpu` queue of `ai_jobs`. The API worker sends the job to this package through
a GPU backend (`app/services/compute/gpu.py`). This package runs the job and
sends signed events back to the API webhook `POST /api/v1/webhooks/gpu/events`.

The package has its own Python (3.13), its own lock file and its own image.
The API image does not include it (`.dockerignore` excludes `workers/`).

## Status

No GPU job type is built yet. Each of the 8 job types has a handler slot in
`src/tours360_gpu/handlers.py`. Every slot fails with the contract error
`not_implemented` (`retryable: false`). The API then fails the job and refunds
its credits.

| Job type | Planned work |
|---|---|
| `pano_stitch_v3` | Panorama stitch from capture frames. Phase 1 runs it on the CPU queue. The GPU contract reserves this name. |
| `floorplan_build` | Metric plan and dollhouse from a floor plan |
| `floorplan_render` | Rendered panoramas from a plan |
| `video_to_tour` | Panorama tour from a walk-through video |
| `video_to_world` | Gaussian splat from a walk-through video |
| `depth` | Depth map of a panorama |
| `blur` | Face and plate blur |
| `inpaint` | Object removal |

The tools of each job type (for example COLMAP, gsplat, Blender, LaMa) come
into the image with that job type. Use only tools with a commercial-OK
licence. GPL tools run only as separate processes.

## Contract

The models are in `src/tours360_gpu/contract.py`. The API keeps a copy in
`app/services/compute/contract.py`. A backend test compares the JSON schema of
both copies. The golden files in `contract/` are checked by both test suites.

- **Job** `tours360.gpu-job/1` (`contract/gpu-job-v1.example.json`):
  `{schema, job_id, job_type, params, inputs, outputs, limits, callback, submitted_at}`.
  - `inputs[]`: `{name, url, content_type, size_bytes}`. `url` is a signed GET URL.
  - `outputs[]`: `{name, url, content_type, key}`. `url` is a signed PUT URL.
    Send the PUT with the header `Content-Type: <content_type>`.
  - `limits`: `{timeout_s, max_video_s: 600, max_input_bytes: 4294967296, max_plan_rooms: 15}`.
  - `callback`: `{url, signature_header: "X-Tours-GPU-Signature"}`.
- **Event** `tours360.gpu-event/1` (`contract/gpu-event-v1.example.json`):
  `{schema, job_id, external_id, event, progress, result, error, metrics, sent_at}`.
  - `event` is `progress`, `completed` or `failed`.
  - `result` (completed only): `{outputs: {name: key}, data: {}}`.
  - `error` (failed only): `{code, message, retryable}`. The codes are
    `not_implemented`, `limit_exceeded`, `input_unavailable`, `timeout` and
    `internal`.
  - `metrics`: `{gpu_seconds, gpu_type, cost_usd}`. The API stores them on the job.
- **Limits.** The API checks the limits before it submits a job. The runner
  checks them again: a video longer than 600 s, an input larger than 4 GiB or a
  plan with more than 15 rooms gives `limit_exceeded`.

## Signature

Header `X-Tours-GPU-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>." + body)>`.
The receiver accepts a time within 300 s. The same header signs the submit
body (API to worker) and the event body (worker to API). The secret is
`GPU_WEBHOOK_SECRET` on both sides. `contract/signing-vector.json` holds a
fixed vector; its `expected` value was computed with `openssl dgst`.

`runner.post_event` signs the exact bytes that it sends. It retries after 2,
4 and 8 s on HTTP 409, on 5xx and on a transport error. A 409 can come when the
event arrives before the API has stored the external id of the job. When all
tries fail, the API sweep polls the backend for the job.

## Run a job locally

```bash
cd workers/gpu
uv sync
uv run python -m tours360_gpu run contract/gpu-job-v1.example.json --no-callback
```

The command prints the final event. Without `--no-callback` it also sends the
event to `callback.url`; set `GPU_WEBHOOK_SECRET` first. Exit codes: 0
completed, 1 failed, 2 bad job file or no secret, 3 callback refused.

## Tests

```bash
cd workers/gpu
uv run --python 3.13 python -m pytest -q
uv run ruff check src tests
```

The tests do not call the network or Modal. `tests/test_modal_app_static.py`
only parses `modal_app.py`.

## Image

```bash
docker build -t tours360-gpu:local workers/gpu
```

The image is `python:3.13-slim` with `ffmpeg` and the locked dependencies.

## Modal (NOT-RUN)

`modal_app.py` defines the Modal app `tours360-gpu`:

- `run`: the GPU function (`L4`, timeout 14400 s). It runs one job and sends
  its events.
- `api`: one web app with Modal proxy auth. It serves `POST /submit`,
  `GET /status/{external_id}` and `POST /cancel/{external_id}`, the calls of
  `ModalHttpGpuBackend` in the API.

Set up (not done here; there is no Modal account for this project yet):

1. Create the Modal secret `tours360-gpu` with `GPU_WEBHOOK_SECRET`.
2. Create a Modal proxy auth token. Put its id and secret in the API settings
   `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`.
3. Deploy: `uv run --with modal modal deploy modal_app.py`.
4. Set the API settings `GPU_BACKEND=modal`, `MODAL_GPU_BASE_URL=<url of the api function>`,
   `GPU_WEBHOOK_SECRET` and `GPU_CALLBACK_BASE_URL` (or `PUBLIC_BASE_URL`).

### Progressive SOG export

For 32,768 to 500,000 clean splats the CPU converter decimates to one
eighth of the original count, then writes both levels as SOG v2. The
converter needs an intermediate PLY for the reduced level. The worker
packs that level first as a stored `preview.sog` member in `world.sog`.
Existing clients can read the full root manifest. No extra object keys,
public URLs or out-of-band fetches are required. The reduced level is
limited to 2 MiB and the combined file to 64 MiB. The fixed SH0 WebP
profile excludes nested members and external texture references. Recheck
the profile, counts and streaming decode before changing the pinned CLI.
