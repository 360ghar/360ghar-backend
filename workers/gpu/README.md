# Tours GPU worker (`tours360-gpu-worker`)

This package runs the GPU jobs of 360 Tours v2. The API queues a job on the
`gpu` queue of `ai_jobs`. The API worker sends the job to this package through
a GPU backend (`app/services/compute/gpu.py`). This package runs the job and
sends signed events back to the API webhook `POST /api/v1/webhooks/gpu/events`.

The package has its own Python (3.13), its own lock file and its own image.
The API image does not include it (`.dockerignore` excludes `workers/`).

## Status

Jobs with `params.build_version=1` run the plan or video pipeline. A plan
build includes rendering. A video world build includes keyframe extraction.
Other handler slots and unversioned requests fail with `not_implemented`.
Keep capture stitching and panorama preprocessing on the CPU queue.

The API signs each dispatch attempt. Modal reserves the job
before it spawns a function. A duplicate returns the existing call ID.
An uncertain dispatch stays blocked. Check the provider dashboard before
recovering it. Only a new signed attempt after a verified retryable failure
may reserve a replacement. This requires a matching job ID and external call
ID. Versioned builds allow at most two attempts. Never log signed URLs or
the callback secret.

The image contains Blender, FFmpeg, COLMAP, CUDA, gsplat and the export
tools. Blender runs as a separate process. The 8K production render and
GPU training need a provisioned runner. Local previews use smaller output.

Each production plan camera renders a full sphere at 1.5 m. Keep the
8192×4096 VR JPEG and the 4096×2048 web JPEG. Before upload, the worker
samples the 8192×4096 Cycles range pass at one pixel per 4×4 cell to
produce a 2048×1024 single-channel, 16-bit PNG. Values are radial
millimetres. Zero means no measurement. Do not interpolate across invalid
pixels or object boundaries. The viewer rejects maps above 4096×2048 or
12 MiB. Preview mode retains the smaller native depth map.

The video pipeline uses FFmpeg at 2 fps and COLMAP sequential matching.
For 360° input, the worker extracts six overlapping perspective views per
frame. A matching pose track supplies metric scale. Without it, the output
uses the reconstruction scale. Do not report keyframe distances in metres
or infer a metric plan from an unscaled video. The viewer uses SOG. SPZ and
GLB exports stay in the private job folder.

### Mapper model selection

A mapper run can produce several components. For untracked phones, drones
and 360° videos the worker checks each numeric component for a complete
single PINHOLE camera model, registered views and a nonempty point cloud.
At least three distinct forward frame IDs are needed by the trainer.
It prefers the most forward frames, then most views including cube faces,
most points and lowest component number. Timestamps keep their original
frame IDs. Neither registration nor selected frame counts establish
camera accuracy or full coverage. A fragment can still be reconstructed.

Binary checks are bounded to 128 directory entries, 1 GiB total inventory,
512 MiB per file, 65,536 features per view and two million sparse points
per component. A very dense, long 360° recording can exceed these limits.
Without a supported component the worker reports a non-retryable coverage
failure. Try a shorter capture with overlapping, well-lit views. Measured
phone paths bypass the mapper and this selection entirely.

### Measured phone video

Only phone uploads with a pose sidecar use measured triangulation. Each
selected source frame needs a distinct pose within 10 ms of its decoded
timestamp. Move through the space while turning, keep the lens unchanged
and capture textured surfaces shared by several views. A stationary pan,
a straight path without turns or a long tracking gap may fail. An
unsupported track stops the job before training. There is no automatic
retry with unscaled geometry. Other videos keep the mapper path.

The worker fits a centered pinhole camera with square pixels. It needs at
least six verified pairs with 5° rotation and 10 cm translation. The fit
samples at most 400 pairs and 64 matches per pair. On held-out pairs it
requires at least 100 matches, over 75% within 2 px Sampson distance and
a separate focal estimate within 3%. Changing the focal length by ±15%
must reduce support by over 20 percentage points in each direction.
The worker estimates no lens distortion or rolling shutter correction.

COLMAP triangulates with fixed measured cameras. For each observation,
the worker triangulates again from the other rays and checks positive
depth and reprojection within 2 px for both point estimates. A landmark
needs three supporting views. Every frame needs at least 20 supported
landmarks spanning three quadrants. The views must form one connected
component using edges with five shared landmarks between consecutive
observations. Validation caps the pair count at 24 times the frame count,
image keypoints at 4 million and point observations at 600,000.
These conservative checks can reject
real captures. Test the deployed COLMAP version and actual phone videos
before enabling the workflow. Image consistency cannot authenticate a
sidecar or independently verify its absolute metric scale.

### Floor layout and furniture

For a supported single-floor phone capture the worker also seeks rectangular
rooms from at most 12,000 verified landmarks and the selected camera path.
It needs at least eight measured frames, 120 points near camera height
and 3 m of travel. Vertical planes must have evidence on both sides of
eye level. A door requires an actual traversal between observed edges.
The fit supports at most 15 connected rooms. A cupboard can look like
a wall and sparse edges can give an inaccurate width. Check dimensions,
walls and door locations before confirming any estimate. If this fit is
absent, the API can still derive contours from metric horizon samples.
Independent contours do not establish a door between them. Without enough
evidence, the job can deliver a splat without creating any floor plan.
Existing plans take precedence. A generated estimate starts unverified.

The worker uses ARKit right/up/−Z for raw splats. The scene and plan use
right/up/+Z. Room cameras on the same floor reference the corresponding
opaque public room ID. Frame keys such as `frame-0` retain their original
meaning. A confirmed plan may specify furniture centres in metres and a
positive yaw turning +Z toward +X. `null` retains procedural room defaults,
an empty array clears them and a populated array selects the saved
placements. The Blender process builds these items with primitives.
Moving furniture in a layout does not edit the captured scan or a
previously generated model. Request a new build for a new static render.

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
4 and 8 s on HTTP 409, 500, 502, 503, 504 and on a transport error. A 409 can come when the
event arrives before the API has stored the external id of the job. When all
tries fail, the Modal function still returns the final event. The API sweep
can recover that result from the authenticated status endpoint. This
works for completed and failed jobs while the provider retains the result.
A terminated worker with no final event requires separate investigation.

## Run a job locally

```bash
cd workers/gpu
uv sync
uv run python -m tours360_gpu run contract/gpu-job-v1.example.json --no-callback
```

The golden request omits `build_version`. It exercises contract handling
and returns `not_implemented` with exit code 1. It cannot validate rendering.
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
only parses `modal_app.py`. From the backend root, also run the FastAPI
gateway and PNG tests with the backend environment.

```bash
uv run --extra dev pytest -q tests/unit/services/compute/test_modal_gateway.py tests/unit/services/compute/test_render_depth.py
```

The gateway tests use a fake scheduler. The depth tests use OpenCV and
synthetic 8K data. Neither test needs a graphics device.

## Image

```bash
docker build -t tours360-gpu:local workers/gpu
```

The Dockerfile uses `nvidia/cuda:12.8.1-devel-ubuntu24.04` and Python
3.13. The Node 22 stage supplies the glTF and PlayCanvas CLIs. Ubuntu
supplies Blender, FFmpeg and COLMAP. The image installs PyTorch 2.8.0
for CUDA 12.8, gsplat 1.5.3 and OpenCV separately from the worker lock.
The distro packages can change between builds. Record their versions
with the image digest. The build checks pip in the worker environment, the CUDA toolchain,
compiled PyTorch version, Blender features and COLMAP option names.
It does not require a GPU. The COLMAP path uses sequential matching with
CPU SIFT. A specific COLMAP 4.2 build is not pinned.

Before enabling paid builds, run local checks in the built image. Check
the actual command flags as well as the version banners.

```bash
docker run --rm tours360-gpu:local blender --version
docker run --rm tours360-gpu:local ffmpeg -version
docker run --rm tours360-gpu:local colmap feature_extractor -h
docker run --rm tours360-gpu:local colmap sequential_matcher -h
docker run --rm --gpus all tours360-gpu:local python -c 'import cv2, gsplat, torch; assert torch.cuda.is_available()'
docker run --rm --gpus all tours360-gpu:local blender -b -t 1 --factory-startup --python-exit-code 1 --python-expr 'import bpy; p=bpy.context.preferences.addons["cycles"].preferences; p.compute_device_type="CUDA"; p.refresh_devices(); assert any(d.type=="CUDA" for d in p.devices)'
```

Check for `--SiftExtraction.use_gpu` and `--SiftMatching.use_gpu` in
the help output. Blender can fall back to CPU rendering when no compatible
device is visible. A working PyTorch GPU alone does not verify Cycles.
Confirm that the job completes a real 8K render and Draco export, and
that a known camera path completes COLMAP, gsplat CUDA compilation,
training and conversion. Check the final event and private outputs.
Measure elapsed time and provider cost separately. A preview render
or a successful import does not establish the 2BHK time or cost target.

## Modal (NOT-RUN)

`modal_app.py` defines the Modal app `tours360-gpu`:

- `run`: the GPU function (`L4`, timeout 14400 s). It runs one job and sends
  its events.
- `api`: one web app with Modal proxy auth. It serves `POST /submit`,
  `GET /status/{external_id}` and `POST /cancel/{external_id}`, the calls of
  `ModalHttpGpuBackend` in the API.

Set up only on an authorized account with a spending limit.

1. Create the Modal secret `tours360-gpu` with `GPU_WEBHOOK_SECRET`.
2. Create a Modal proxy auth token. Put its id and secret in the API settings
   `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`.
3. Deploy: `uv run --with modal --with fastapi modal deploy modal_app.py`.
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
