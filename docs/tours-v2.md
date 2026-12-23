# 360 Tours v2 backend

Use this reference to build a tour from captured frames or uploaded panoramas.
It describes the API, job queue, worker, media storage and privacy checks.

- Implementation plan and decision log (`D1`–`D83`, surprises `S1`–`S35`):
  [WS0 plan](superpowers/plans/2026-12-16-tours-v2-ws0-foundations.md).
- Product design: `360-tours/docs/design/2026-12-15-tours-v2-design.md`
  (sections "Tour model v2" and "WS0 — Foundations").
- Request and response shapes: [`docs/openapi.json`](openapi.json).

Clients can ignore added response fields. When an owner adds an existing
world, the request must omit `status` or set it to `ready`. Only a build
job can start a world in another state.

## New routes

All routes are under `/api/v1`. "Owner" means the signed-in owner of a live
tour. Another user's tour (also a published one) and a deleted tour give 404.

| Method | Path | Access | Result |
|---|---|---|---|
| GET | `/ai/credits` | Bearer | `TourCreditSummary` (tier, grant, period, balance, usage, costs) |
| POST | `/tours/{tour_id}/uploads` | Owner | 201 `TourUploadTicket` (presigned PUT or multipart) |
| POST | `/tours/{tour_id}/uploads/refresh` | Owner | `TourUploadTicket` for the same multipart upload |
| POST | `/tours/{tour_id}/uploads/complete` | Owner | `TourUploadResult` |
| POST | `/tours/{tour_id}/uploads/abort` | Owner | 204 |
| POST | `/tours/{tour_id}/scenes/from-uploads` | Owner | 202 `SceneBatchDeriveResponse` (1–50 items) |
| POST | `/tours/{tour_id}/scenes/from-upload` | Owner | 202 `SceneDeriveResponse` (new scene and its media job) |
| POST | `/scenes/{scene_id}/preprocess` | Owner | Repeat processing of the stored original |
| PUT | `/tours/{tour_id}/property` | Owner or admin | `TourPropertyLinkResponse` |
| POST | `/ai/tours/{tour_id}/assemble` | Owner | 202 `AIJobResponse`, `generate_tour` v2 |
| PUT | `/tours/{tour_id}/scene-positions` | Owner | Correct positions and update geometry links |
| POST | `/tours/{tour_id}/scene-positions/confirm` | Owner | Confirm selected positions or all estimates |
| GET | `/tours/{tour_id}/worlds` | Owner | `CursorPage[TourWorld]` |
| POST | `/tours/{tour_id}/worlds` | Owner | 201 `TourWorld` |
| DELETE | `/tours/{tour_id}/worlds/{world_id}` | Owner | 204 |
| GET | `/tours/{tour_id}/plan-model?floor_index=0` | Owner | `PlanModelResponse` |
| PUT | `/tours/{tour_id}/plan-model` | Owner | `PlanModelResponse` (upsert, sets `verified=false`) |
| POST | `/tours/{tour_id}/plan-model/confirm?floor_index=0` | Owner | `PlanModelResponse` (`verified=true`) |
| POST | `/webhooks/gpu/events` | HMAC signature, no Bearer | `GpuEventAck` |
| GET | `/admin/tours/jobs` | Admin | `CursorPage[AdminAIJob]` |
| GET | `/admin/tours/jobs/{job_id}` | Admin | `AdminAIJob` |
| GET, PUT | `/admin/tours/entitlements/{user_id}` | Admin | credit summary; set tier and grant |
| POST | `/admin/tours/credits/{user_id}/adjust` | Admin | 201 `CreditLedgerEntry` |
| GET | `/admin/tours/moderation?status=flagged` | Admin | `CursorPage[AdminTourModerationItem]` |
| POST | `/admin/tours/{tour_id}/moderation` | Admin | `AdminTourModerationItem` |

The tours-app deep link (`/tours/create/{propertyId}`, `tours360://create/{propertyId}`)
is in [deep-linking.md](deep-linking.md), section 3.1.

## P1

See the [implementation plan](superpowers/plans/2026-12-17-tours-v2-p1-stitch-upload-assembly.md)
and [capture session guide](capture-sessions.md). Sign in for all routes in
this table. Only the session or tour owner can use the resource unless the
table gives another role.

| Method | Path under `/api/v1` | Result |
|---|---|---|
| POST | `/capture-sessions` | 201. A new or existing draft with `tour_id`, `created_tour` and `capture_meta` |
| POST | `/capture-sessions/{id}/frames` | 201. Register a frame with one source, including a private `r2_key` |
| POST | `/capture-sessions/{id}/complete` | Stitch job IDs in `processing.items` and reasons in `processing.skipped` |
| POST | `/capture-sessions/{id}/cancel` | Cancel pending work and remove unused draft scenes |
| POST | `/scenes/{scene_id}/stitch` | 202. Calibrated v3 or legacy stitch job |
| POST | `/tours/{tour_id}/scenes/from-upload` | 202. Scene and image job |
| POST | `/tours/{tour_id}/scenes/from-uploads` | 202. Results for 1 to 50 uploads, including individual errors |
| POST | `/scenes/{scene_id}/preprocess` | 202. Process the saved original again |
| GET, PATCH | `/tours/{tour_id}/location` | Read or correct the map anchor and north |
| PUT | `/tours/{tour_id}/scene-positions` | Correct positions in metres |
| POST | `/tours/{tour_id}/scene-positions/confirm` | Confirm positions after review |
| POST | `/ai/tours/{tour_id}/assemble` | 202. A `generate_tour` job for assembly v2 |
| PUT | `/tours/{tour_id}/property` | Owner or admin can link or unlink a property |

### Capture and retry

Get consent before capture and upload. Request the GPS fix and compass
heading once at the start, outside the AR session. A missing fix does not
block capture. Send the actual mode and tracking source. A calibrated
stitch requires `capture_mode`. Set it in session `capture_meta` or, for
a session created without metadata, in the completion body. Individual
frame metadata keeps its legacy `multi_yaw` default. The server never
infers the session mode from that value. Legacy `frame_urls` requests
may omit the mode. Reuse the same `Idempotency-Key` and body after
a lost tour, session or assembly response. A key with a different body
returns 409 `IDEMPOTENCY_KEY_CONFLICT`. The receipt stores digests and a
resource ID. It contains no frames or coordinates. The API allows the
`Idempotency-Key` header in CORS preflight requests from the configured
origins. Send only the ticket headers to the storage provider.

Use a `capture_frame` ticket to put a JPEG in private storage. Send the
key, pose, camera data and exposure to the session. Completing a session
again returns its existing jobs. Each accepted room and waypoint costs
five credits. Follow `next_job_id` to the image job before showing a
public scene. Treat the local preview as private.

If the stitch succeeds and the image job fails, send `{}` to
`POST /scenes/{scene_id}/preprocess`. Follow the job ID in that response.
The API reuses the private stitch when the expected scene image still
matches. A retry costs zero credits. The old image stays in place until
the new one passes the checks. A new phone image replaces the old crop,
location and lens metadata. It keeps unrelated owner metadata.

### Calibrated stitching

Each of 2 to 64 calibrated frames needs a camera-to-world unit quaternion
`{w,x,y,z}`, pixel intrinsics `{fx,fy,cx,cy}` and `[width,height]`. The
camera looks along −z with +x right and +y up. Send `position_m` in
metres when available. Describe lens distortion with OpenCV coefficients
or the iOS lookup table. Use the uploaded grid before EXIF rotation.
The worker scales intrinsics for the same aspect ratio within 0.5%.
The legacy request requires 2 to 32 permitted HTTPS `frame_urls`.

The CPU worker undistorts frames and matches overlapping SIFT features.
Reject a pair without a homography or with rotation error above 3°.
Refine rotations per component with fixed intrinsics. An unmatched frame
keeps its seed pose and a flag. Compensate exposure, find seams, blend
and fill the masked nadir on a cube face. A main component below half
the frames or a failed equirectangular quality check stops the stitch.
The job stores the private 8192 × 4096 original by default. It queues
`pano_preprocess` for blur and derivation with the expected scene image.
A later image edit takes precedence. A replacement keeps the old image
until the final write. A new image invalidates the old `assets` and `vr_url`.

### Map anchor and north

The service locks the tour before it writes `tour_locations`. It uses
the first row by `created_at` then `id`. Capture or EXIF data can fill
missing values. An owner correction protects the whole row from later
automatic changes. Send both coordinates as null to clear the public
marker. Non-owners see only a valid pair rounded to 0.01 degrees
(roughly one kilometre), plus the heading when valid. The owner's
precise fix, accuracy and street address stay private.
The scene list applies the same public field rules to every viewer other
than the owner. It withholds the original GPS, EXIF, device data,
processing errors and inactive hotspots.

Yaw zero is at the centre of the panorama. Positive yaw turns right.
In plan space +y is up. +z is the first scene's forward direction.
`scenes.heading_deg` is the clockwise plan bearing of a scene's yaw
zero. `tour_locations.heading_deg` is the true compass bearing of plan
+z. Add these headings modulo 360 to get the scene's compass bearing.
Plan points use `[x,z]`. Plan north is `(-tour heading) mod 360`.

### Errors and limits

- A session with no usable group gives 400 `CAPTURE_NOT_STITCHABLE`.
  An unavailable store gives 503 `R2_NOT_CONFIGURED`. Insufficient
  credits give 402 `QUOTA_EXCEEDED`.
- Check `UPLOAD_NOT_FOUND`, `UPLOAD_NOT_IN_STORAGE`,
  `UPLOAD_TYPE_NOT_ALLOWED` and `UPLOAD_LIMIT_EXCEEDED` before retry.
  For 422 `INSTA360_EXPORT_REQUIRED`, show “Export as 360 photo from the
  Insta360 app first”. For `NOT_A_PANORAMA`, ask for another image.
- A missing source gives 409 `SCENE_HAS_NO_ORIGINAL`. Wait for image
  jobs on `SCENES_PROCESSING` or `SCENE_NOT_READY`. A changed scene can
  fail a running job with `SCENE_IMAGE_REPLACED`.
- Check failed job messages for `FRAME_GEOMETRY_MISMATCH`,
  `STITCH_QUALITY_FAILED`, `PRIVACY_UNAVAILABLE` and the intake codes.
- Handle `PROPERTY_NOT_FOUND` and `PROPERTY_OWNERSHIP_REQUIRED` before
  saving a link. Admin `user_id` inputs outside 1 to 2147483647 give
  422 `VALIDATION_ERROR`.
- The per-IP limits are 10 completions, 10 batches, 30 preprocess
  requests and 3 assemblies per minute. Assembly also has a limit
  of 20 per hour.

### Capture and scene settings

| Setting | Default | Use |
|---|---|---|
| `TOUR_STITCH_V3_WIDTH` | 8192 | Even width of the equirectangular image in pixels |
| `TOUR_STITCH_V3_MAX_FRAMES` | 64 | Maximum number of images in a calibrated stitch |
| `TOUR_INPAINT_PROVIDER` | `opencv` | Fill a masked patch on the nadir face. The `lama` slot needs a provider. |
| `TOUR_PRIVACY_DETECTOR` | `cpu` | Detect faces and plates. Other values are `egoblur`, `fake` and `disabled`. |
| `TOUR_FACE_DETECTOR_MODEL_PATH` | Empty | YuNet ONNX file. The worker image sets the path. Missing weights stop required blur. |
| `TOUR_DEPTH_PROVIDER` | `disabled` | Optional `da2` provider or `fake` for tests |
| `TOUR_POSE_PROVIDER` | `disabled` | Optional `panovggt` provider or `fake` for tests |
| `TOUR_CAMERA_HEIGHT_M` | 1.5 | Reference camera height in metres for scale |

Use fakes only in tests. The M5 device gate, worker timing on Railway,
111-property evaluation and the LaMa, EgoBlur, DA-2 and PanoVGGT slots
are NOT-RUN. They need hardware, source data or an approved provider.
Inspect privacy results before release. A CPU detector can miss a face
or plate and can blur unrelated detail.

## Job queue (`ai_jobs`)

The table `ai_jobs` is a durable queue. Code:
[`app/services/tour_ai/jobs.py`](../app/services/tour_ai/jobs.py) (queue
functions), [`app/services/tour_ai/job_registry.py`](../app/services/tour_ai/job_registry.py)
(registry) and [`app/services/tour_ai/handlers.py`](../app/services/tour_ai/handlers.py)
(job specs).

### States

```text
enqueue_job ──► pending ── claim (FOR UPDATE SKIP LOCKED) ──► processing ──► completed
                  │  ▲                                           │       ──► failed (final)
                  │  └───────────────────────────────────────────┘       ──► cancelled
                  │     retryable failure or expired lease
                  │     (run_after = now() + backoff), or
                  │     release at shutdown (run_after = now())
                  └──► cancelled (user cancel before the claim)
```

- `pending`: waits for a worker. The worker claims it only when
  `run_after <= now()` and `payload IS NOT NULL`.
- `processing`: a worker holds the row (`locked_by`, `lease_until`), or an
  external GPU job runs (`external_id` set, `locked_by` NULL).
- `completed`, `failed`, `cancelled`: final. A final status clears
  `lease_until` and `locked_by`.

Every queue time uses the database clock (`now()`), not the host clock.

### Queue columns

| Column | Use |
|---|---|
| `queue` | `cpu` or `gpu` (`ai_job_queue`). From the job spec. |
| `payload` | Handler arguments (JSONB). `enqueue_job` stores `{}` for no arguments, so `NULL` marks a legacy row. |
| `input_ref` | Optional reference to the input (for example an R2 key). |
| `attempts`, `max_attempts` | A claim adds 1 to `attempts`. `max_attempts` comes from the job spec (default 3). |
| `run_after` | Earliest claim time. A retry moves it forward. |
| `lease_until`, `heartbeat_at`, `locked_by` | The lease of the worker that holds the row. |
| `external_id` | The id of the GPU job at the GPU backend. |
| `cost_credits` | Credits reserved for the job. |
| `gpu_seconds`, `gpu_cost_usd` | GPU time and cost from the GPU event. |

### Enqueue

`enqueue_job(db, user_id=…, job_type=…, tour_id=…, scene_id=…, payload=…, charge=True)`:

1. adds the row with the queue and `max_attempts` of the job spec;
2. reserves the credits of the job type when `charge` is true and the cost is
   above 0 (see [Credits](#credits-and-quotas));
3. commits the job, the reserve and the caller's pending rows in one
   transaction. On a quota failure it rolls all of them back and raises 402.

System jobs (`tour_media_purge`) use `charge=False`.

### Claim, lease and heartbeat

- `claim_next_job` selects one due `pending` row of the worker's queues
  (`ORDER BY run_after, created_at LIMIT 1 FOR UPDATE SKIP LOCKED`). Two
  workers never get the same row, and neither waits for the other.
- The claim sets `processing`, `attempts += 1`, `locked_by`,
  `lease_until = now() + WORKER_LEASE_S` (120 s) and `started_at` (first claim
  only).
- The worker sends a heartbeat every `WORKER_HEARTBEAT_S` (30 s). The
  heartbeat moves `lease_until` forward. When the heartbeat finds that the
  row is not `processing` under this worker (cancelled or recovered), the
  worker stops the handler.
- A handler that lost its lease cannot write the row again:
  `update_job_status` raises `AIJobLeaseLostError` inside a worker run.

### Results and retries

| Handler outcome | Queue write |
|---|---|
| Returns a dict | `complete_job`: validates the result (`AI_RESULT_MODELS`), then `completed`, `progress=100`. A result that does not validate fails the job without retry. |
| Returns `AwaitingExternal` | `mark_awaiting_external`: stays `processing`, sets `external_id`, `lease_until = deadline`, `locked_by = NULL`. |
| Returns `None` | The handler wrote the final status itself. If the row is still `processing`, the job fails without retry. |
| Raises `NonRetryableJobError` | `fail_job(retryable=False)`: `failed`. |
| Raises another error, or passes `JobSpec.timeout_s` | `fail_job(retryable=True)`. |
| Raises `AIJobCancelledError` | The worker stops and writes nothing. |

A retryable failure with `attempts < max_attempts` sets the row back to
`pending` with `run_after = now() + min(JOB_RETRY_BASE_S × 2^(attempts − 1), JOB_RETRY_MAX_S)`
(30 s, 60 s, 120 s, … up to 900 s). It also clears the lease and
`external_id`, so a late GPU event for the old attempt cannot end the new
attempt. Otherwise the job becomes `failed`.

### Recovery

The worker runs `recover_expired_leases` at start and every
`WORKER_RECOVERY_INTERVAL_S` (60 s). One pass changes at most 100 rows of each
kind.

- **Expired lease.** A `processing` row with a payload, `lease_until < now()`
  and no `external_id` goes through the retryable failure path with the
  message `lease expired`. The last attempt ends `failed`.
- **Legacy row.** A row with `payload IS NULL` (written by an API process from
  before the queue) that is `pending` or `processing` and did not change for
  `JOB_STALE_PROCESSING_S` (900 s) becomes `failed` with the message
  `legacy job without payload`. There is no retry. The wait keeps recovery
  from failing a row that an old API process still runs during a rolling
  deploy. The claim never takes a row without a payload.
- **External GPU jobs** are not recovered here. The GPU sweep ends them (see
  [GPU contract](#gpu-contract)).

### Cancel

`POST /api/v1/ai/jobs/{job_id}/cancel` calls `cancel_ai_job`:

- A final job (`completed`, `failed` or `cancelled`) gives 409
  `JOB_NOT_CANCELLABLE`, and nothing changes.
- A system job (`tour_media_purge`) gives 409 `JOB_NOT_CANCELLABLE`. A user
  cannot stop a DPDP purge.
- Otherwise the route returns 200 with the job. The row becomes
  `cancelled`, the credits come back, and a world
  that the job builds becomes `failed`, in one transaction. After the commit,
  the `on_cancel` hook of the job type runs when the row has an `external_id`
  (GPU jobs: cancel at the GPU backend). The hook is best effort.
- The worker sees the cancel at the next heartbeat or status write and stops.

### Handler registry

`JobSpec(job_type, queue, handler, max_attempts=3, timeout_s=900, on_cancel=None)`.
`register_job` refuses a duplicate type. `handlers.py` registers every type
when `app.services.tour_ai` is imported, so the API reads the queue and
`max_attempts` at enqueue. A new job type needs a spec, a result model in
`AI_RESULT_MODELS` and `AIJobResultUnion`, and a cost in `JOB_CREDIT_COSTS`.

| Job types | Queue | Attempts | Handler timeout |
|---|---|---|---|
| `analyze_scenes`, `generate_descriptions`, `generate_tour`, `optimize_tour`, `spatial_connect`, `suggest_tour_hotspots` | cpu | 3 | 3600 s |
| `analyze_scene`, `generate_description`, `suggest_hotspots`, `analyze_floor_plan` | cpu | 3 | 600 s |
| `panorama_stitch` | cpu | 3 | 900 s |
| `pano_derive` | cpu | 3 | 1800 s |
| `pano_preprocess` | cpu | 3 | 2400 s |
| `tour_media_purge` | cpu | 3 | 1800 s |
| `pano_stitch_v3` | cpu | 2 | 1800 s |
| `floorplan_build`, `floorplan_render`, `video_to_tour`, `video_to_world`, `depth`, `blur`, `inpaint` | gpu | 2 | 300 s (submit only; GPU time limit is `GPU_JOB_TIMEOUT_S`) |

The tour AI handlers call the existing runners with the payload as keyword
arguments. A payload that does not fit the runner fails without retry. A
runner catches its own errors and writes `failed` itself (the "Returns `None`"
row above), so for these types the attempts count only a handler timeout, a
lost lease or a worker crash. The AI provider retries transient HTTP errors
inside one attempt.

`pano_stitch_v3`, `pano_preprocess`, `pano_derive` and `tour_media_purge` use direct handlers. Their handlers raise
the error, and the worker records it and retries the job up to the attempts
above. `NonRetryableJobError` (for example a bad payload or a deleted tour)
fails the job without retry.

## Worker service (`python -m app.worker`)

The worker is a second process from the same image as the API. It claims
jobs, runs the handlers, sends heartbeats, recovers expired leases and runs
the GPU sweep. It never builds the FastAPI app or its lifespan. Code:
[`app/worker/`](../app/worker/).

### Process rules

- `apply_worker_env` ([`app/worker/env.py`](../app/worker/env.py)) runs before
  the settings load. It writes these values over any inherited value:
  - scheduler flags: `SERVERLESS_ENABLED=true`, `AUTO_BLOG_ENABLED=false`,
    `ENABLE_NOTIF_SCHEDULER=false`, `VECTOR_SYNC_ENABLED=false`,
    `DATA_HUB_ENABLED=false`;
  - main pool (queue bookkeeping): `DB_USE_NULL_POOL=false`, `DB_POOL_SIZE=2`,
    `DB_MAX_OVERFLOW=0`;
  - background pool (handlers): `DB_BG_POOL_SIZE = WORKER_CONCURRENCY + 1`,
    `DB_BG_MAX_OVERFLOW=0`.
- It reads `WORKER_CONCURRENCY` from the service env first, then from the env
  file that the settings load (`ENVIRONMENT` selects it). Default: 2.
- It keeps `DB_REPLICA_COUNT` and `DB_RESERVED_CLIENT_SLOTS` from the service
  env or that env file. When neither sets them, it uses `1` and `12`.
- The worker refuses to start when the background pool is smaller than
  `WORKER_CONCURRENCY`, or when `WORKER_QUEUES` names an unknown queue.
- Before recovery or job claims, the worker waits for the queue columns
  (`ai_jobs.queue`, `payload`, `lease_until`) and the publication columns on
  `tours` (`generated_media`, `release_generation`, `release_manifest`,
  `reviewed_digest`, `purge_recheck_at`). If a column is missing, it logs a warning and
  waits 5 s, doubling up to `WORKER_SCHEMA_WAIT_MAX_S` (60 s). It does not
  exit, so it does not restart-loop before the API migration has run.
- On SIGTERM or SIGINT the worker stops claiming, waits
  `WORKER_SHUTDOWN_GRACE_S` (25 s), and then releases the jobs that still run
  (`pending`, `attempts − 1`, `run_after = now()`).
- `pano_preprocess` and `pano_derive` share one slot per process (memory limit), whatever the
  concurrency is.
- Sentry uses the tag `service=worker`.

### Image memory

One calibrated stitch and one preprocess or derive can overlap in the
same process. Plan memory for both when `WORKER_CONCURRENCY` is 2.
Local Linux tests on synthetic inputs gave the following results.

| Operation | Input and output | Elapsed | Peak resident memory |
|---|---|---|---|
| Stitch replay | 25 frames at 12 MP to 8192 × 4096 | 68 s including startup | 3170 MiB |
| Preprocessing | 16384 × 8192 with CPU blur and level | 18.1 s | 2554 MiB |

Actual memory varies with image size and content. The frame reader
limits one frame to 50 million pixels and a batch to 800 million pixels.
Check the worker with representative captures before increasing any
limit. The hosted load test is NOT-RUN.

### Worker settings

| Setting | Default | Use |
|---|---|---|
| `WORKER_QUEUES` | `cpu,gpu` | Queues that this process claims. `gpu` also turns on the GPU sweep. |
| `WORKER_CONCURRENCY` | 2 | Jobs that run at the same time. |
| `WORKER_POLL_INTERVAL_S` | 2.0 | Wait when no job is due. |
| `WORKER_LEASE_S` | 120 | Lease of a claim. |
| `WORKER_HEARTBEAT_S` | 30 | Heartbeat interval. At most half of `WORKER_LEASE_S`, else the worker does not start. |
| `WORKER_RECOVERY_INTERVAL_S` | 60 | Recovery and GPU sweep interval. |
| `WORKER_SHUTDOWN_GRACE_S` | 25 | Wait after SIGTERM before release. |
| `WORKER_SCHEMA_WAIT_MAX_S` | 60 | Longest wait between two schema checks. |
| `JOB_RETRY_BASE_S`, `JOB_RETRY_MAX_S` | 30, 900 | Retry backoff. |
| `JOB_STALE_PROCESSING_S` | 900 | Age of a legacy row before recovery fails it. |

### Railway setup (manual)

Railway does not read Config as Code for a new service ("New services cannot
opt into Config as Code", docs.railway.com/infrastructure-as-code). The worker
sets its pools and scheduler flags in code.

The API service does not read [`railway.toml`](../railway.toml) either.
Checked on 2026-12-22 with the Railway API: the `web` service has
`usesConfigAsCode: false`, and its deployments resolve no config file
(`fileServiceManifest` is empty). So every setting and variable of both
services lives in the Railway service settings, not in this repo.
`railway.toml` is a record only.

State on 2026-12-22 (project "360 Ghar", environment `production`):

- `web` (the API): start command `python run.py`; pre-deploy command
  `python scripts/run_supabase_migrations.py` (set on 2026-12-22; before that
  date no deploy ran the migrations); no health check path; restart
  `ON_FAILURE` with 10 retries; app sleeping on; 1 replica in
  `asia-southeast1`. Pool variables: `DB_POOL_SIZE=4`, `DB_MAX_OVERFLOW=10`,
  `DB_BG_POOL_SIZE=2`, `DB_BG_MAX_OVERFLOW=8`, `DB_RESERVED_CLIENT_SLOTS=5`.
- `worker`: created on 2026-12-22 with the steps below. Its variables are
  references (`${{web.KEY}}`) to every `web` variable except the `RAILWAY_*`
  system variables and `DB_RESERVED_CLIENT_SLOTS`, plus its own
  `WORKER_CONCURRENCY=2`, `DB_REPLICA_COUNT=1` and
  `DB_RESERVED_CLIENT_SLOTS=24`. A reference copies no secret value and
  follows changes to the `web` variable.

To set up the worker service again:

1. In the API project, add a service from the same GitHub repo and branch.
   Builder: Dockerfile (the same `Dockerfile` as the API).
2. Start command: `python -m app.worker`.
3. Restart policy: `ALWAYS`.
4. Health check: none. The worker has no HTTP server.
5. Pre-deploy command: none. The API deploy runs the migrations.
6. Variables:
   - the shared API variables that the handlers need: `DATABASE_URL`,
     `ENVIRONMENT=production`, `SUPABASE_*`, `CLOUDINARY_*`, `AGNES_*`,
     `R2_*`, `GPU_*`, `MODAL_*`, `PUBLIC_BASE_URL`, `SENTRY_DSN`, `REDIS_URL`;
   - `WORKER_CONCURRENCY` (default 2);
   - `DB_REPLICA_COUNT` = the worker replica count (normally 1). Set it
     explicitly: a shared variable can copy the API value;
   - `DB_RESERVED_CLIENT_SLOTS` = the API clients per replica × the API
     replica count (24 × 1 in production; see the budget below).
7. Replicas: 1 to start. More worker replicas need a larger
   `DB_RESERVED_CLIENT_SLOTS` on the API (see the budget below).

The same setup as a `.railway/railway.ts` Infrastructure-as-Code snippet. This
is documentation only. It is not in the repo and was not applied.

```ts
// Not applied. Every service of the project must be in this file first.
import { defineRailway, project, service } from "railway/iac";

const worker = service("worker", {
  build: { builder: "DOCKERFILE" },
  start: "python -m app.worker",
  replicas: 1,
  env: {
    WORKER_CONCURRENCY: "2",
    DB_REPLICA_COUNT: "1",
    DB_RESERVED_CLIENT_SLOTS: "12",
    // plus the shared API variables listed above
  },
});
```

**Warning.** `railway config apply` applies one project definition, and it
deletes every resource that the file omits (services, databases, volumes).
Do not apply a file that lists only the worker. Add the API service and every
other resource of the project first, and read the plan before you apply.

The Railway IaC reference (read on 2026-12-18) gives no restart-policy key.
Set the restart policy `ALWAYS` in the dashboard. The snippet has no
`healthcheck` and no `preDeploy` on purpose.

### Database connection budget

Every process on the Supabase pooler counts toward `DB_POOLER_CLIENT_BUDGET`
(120 in production).

- API, per replica: `DB_POOL_SIZE + DB_MAX_OVERFLOW + DB_BG_POOL_SIZE +
  DB_BG_MAX_OVERFLOW`. The production service variables give
  `4 + 10 + 2 + 8 = 24` clients. (The code defaults and `railway.toml` give
  `8 + 2 + 2 + 0 = 12`, but production does not use them.)
- Worker, per replica: `worker_client_total(c) = 2 + 0 + (c + 1) + 0`, so 5 at
  `WORKER_CONCURRENCY=2`.
- Rule: `24 × API replicas + worker_client_total(c) × worker replicas ≤ DB_POOLER_CLIENT_BUDGET`.
- Each process checks its own part at import of `app/core/database.py`:
  `DB_REPLICA_COUNT × own pools + DB_RESERVED_CLIENT_SLOTS ≤ DB_POOLER_CLIENT_BUDGET`.
  Production refuses to start when the check fails.
- The `web` service variable `DB_RESERVED_CLIENT_SLOTS=5` reserves one worker
  replica at concurrency 2. With 5 reserved, up to 4 API replicas fit
  (`4 × 24 + 5 = 101`). The `worker` variable `DB_RESERVED_CLIENT_SLOTS=24`
  reserves one API replica. Change both when a replica count, a pool
  variable or the concurrency changes.

### Railway Config-as-Code deprecation

Railway stops reading Config-as-Code files (`railway.toml`) on 2027-01-01. The
API service must move to Infrastructure-as-Code (`railway config migrate`)
before that date. Add the worker to the same IaC file at that time. This is an
open item; it needs project access and was not run.

### Deploy order

Before a backend merge, run
`uv run python scripts/run_supabase_migrations.py --dry-run --env .env.dev`
from the review branch. Check the list of pending files against the diff.
The preview uses a read-only transaction. A new database keeps its empty
schema. A database with users and no baseline record still fails the check.

After the queue change, the API only enqueues tour AI jobs. No job runs until
the worker service exists.

1. Deploy the API release that has the queue. Its pre-deploy command
   (`scripts/run_supabase_migrations.py`, a `web` service setting) adds the
   queue and publication columns before the new API starts. A failed migration fails the
   deploy, and the old deployment stays live.
2. Create the worker service (steps above) and deploy the same commit with
   that API release. A worker that starts before the migration waits for the
   queue and publication columns.
3. Jobs that the new API enqueues before the worker runs stay `pending` and
   run when the worker starts. Rows that an old API process wrote during the
   rolling deploy have no payload; recovery fails them after
   `JOB_STALE_PROCESSING_S` if the old process did not finish them.

## Job progress over WebSocket

Both routes read job rows on a timer, so they see writes from the worker and
work with more than one API replica. Code:
[`app/api/api_v1/endpoints/websocket.py`](../app/api/api_v1/endpoints/websocket.py).

- **`/ws/jobs/{job_id}`.** After the snapshot, the route reads the row every
  1 s (`JOB_POLL_INTERVAL_S`) and sends a job frame only when `status`,
  `progress`, `error_message` or `result` changed. After a final frame it
  stops reading and keeps answering `ping`. A heartbeat goes out after 30 s
  with no frame. A job that disappears closes the socket with 4004.
- **`/ws/user`.** The route reads the caller's newly finished jobs every 5 s
  (`USER_JOB_POLL_INTERVAL_S`), at most 20 a read, and sends one
  `notification` frame for each job. The frame data is the same as before:
  `{id, type: job_completed | job_failed, title, message, created_at}`.
  - There is no backlog: only jobs that end after the connect.
  - A notice can arrive up to about 5 s after the job ends.
  - A `cancelled` job sends no notice. A system job (`tour_media_purge`)
    sends no notice.
  - Each read uses a 30 s overlap and skips the ids that the socket already
    sent, so a job that commits late is not lost.
  - Other `/ws/user` notifications still reach only sockets in the process
    that sends them.

`update_job_status` sends no socket frames. Every job ends in the worker
process, which has no sockets.

## Credits and quotas

Code: [`app/services/tour_credits/`](../app/services/tour_credits/). Tables:
`tour_entitlements` and `ai_credit_ledger`.

- **Tier.** `tour_entitlements.tier` when an admin set it (`granted_by` not
  NULL). Otherwise the role default: `agent → agent`, `admin → team`, any
  other role → `free`. The entitlement row is created lazily.
- **Monthly grant.** `tour_entitlements.monthly_grant` when set. Otherwise the
  tier default: `TOUR_CREDITS_GRANT_FREE=30`, `TOUR_CREDITS_GRANT_AGENT=200`,
  `TOUR_CREDITS_GRANT_BUILDER=1000`, `TOUR_CREDITS_GRANT_TEAM=10000`. These
  numbers are provisional.
- **Period.** The UTC month `YYYY-MM`. Credits do not roll over. The balance
  is the sum of the user's ledger rows in the current period. The
  `monthly_grant` ledger row is written once per user and period, on the
  first balance read or reserve.
- **Grant change during a month.** The grant row of a period is written once.
  A tier or grant change applies from the next period. An admin gives credits
  now with an adjustment.
- **Reserve.** At enqueue, under `SELECT … FOR UPDATE` on the entitlement row:
  a ledger row with `delta = −cost`. Two parallel enqueues cannot spend the
  same balance.
- **Refund.** Once, when the job reaches final `failed` or `cancelled`, in the
  period of its reserve. A retry does not refund. A job without a reserve row
  (cost 0, `charge=False`, or a legacy row) gets no refund.

### Costs (provisional)

| Job type | Credits |
|---|---|
| `analyze_scene`, `generate_description`, `suggest_hotspots` | 1 |
| `generate_descriptions`, `panorama_stitch`, `depth`, `blur` | 2 |
| `analyze_scenes`, `analyze_floor_plan`, `suggest_tour_hotspots`, `inpaint` | 3 |
| `optimize_tour`, `spatial_connect`, `pano_stitch_v3` | 5 |
| `generate_tour` | 10 |
| `floorplan_build` | 20 |
| `floorplan_render` | 30 |
| `video_to_tour` | 60 |
| `video_to_world` | 100 |
| `pano_derive`, `pano_preprocess`, `tour_media_purge` | 0 |

`GET /api/v1/ai/credits` returns the costs with the summary.

### Quota error (402)

When the balance is smaller than the cost, the enqueue gives HTTP 402 with the
code `QUOTA_EXCEEDED` (UPPER_SNAKE, like every envelope code). No job row and
no ledger row remain.

```json
{
  "error": {
    "code": "QUOTA_EXCEEDED",
    "message": "Not enough tour credits for generate_tour: needs 10, balance 4. Credits reset on 2027-01-01.",
    "details": {
      "reason": "insufficient_credits",
      "job_type": "generate_tour",
      "cost": 10,
      "balance": 4,
      "tier": "free",
      "monthly_grant": 30,
      "period": "2026-12",
      "resets_at": "2027-01-01T00:00:00Z"
    }
  }
}
```

### Burst limits

Every job-creating tour AI route has a per-IP burst limit (`ai_limit`,
429 when passed): `tours-ai:analyze` 10/min, `tours-ai:connect-spatial`
5/min, `tours-ai:generate` 3/min and 20/hour, `tours-ai:scene-hotspots`
10/min, `tours-ai:descriptions` 10/min, `tours-ai:stitch` 6/min and
`tours-media:derive` 30/min. `POST /ai/tours/generate` checks the balance
before it uploads the images.

## R2 storage

Code: [`app/services/r2/`](../app/services/r2/) (`ObjectStore` protocol,
`S3ObjectStore` on boto3, `InMemoryObjectStore` for tests).

- Two buckets: private (`R2_PRIVATE_BUCKET`: originals, uploads, GPU inputs
  and outputs) and public (`R2_PUBLIC_BUCKET`, served at
  `R2_PUBLIC_BASE_URL`, proposed custom domain `media.360ghar.com`).
- The endpoint is `R2_ENDPOINT` or `https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com`,
  region `auto`, SigV4, path-style addressing.
- R2 is configured only when the keys, both buckets, the public base URL and
  the endpoint or account id are set. Otherwise the R2 routes give 503
  `R2_NOT_CONFIGURED`.
- Presigned URLs carry no checksum parameters, so a browser PUT works.

### Key layout

Each tour gets a random storage prefix on first use (the first upload ticket
or the first GPU job): `secrets.token_hex(12)`, 24 lowercase hex characters,
stored in `tours.storage_prefix` and never changed. A tour without a prefix
has no R2 objects. `duplicate_tour` does not copy the prefix.

Private bucket:

```text
t/{prefix}/originals/{upload_id}.{ext}      pano_original uploads
t/{prefix}/video/{upload_id}.{ext}          video uploads
t/{prefix}/capture/{upload_id}.zip          capture_log uploads
t/{prefix}/plans/{upload_id}.{ext}          floor_plan uploads
t/{prefix}/roomplan/{upload_id}.{ext}       roomplan uploads
t/{prefix}/frames/{upload_id}.jpg           capture_frame uploads
t/{prefix}/jobs/{job_id}/{name}             GPU job inputs and outputs
```

Public bucket (objects have `Cache-Control: public, max-age=31536000, immutable`):

```text
t/{prefix}/scenes/{scene_id}/{rev}/vr.jpg
t/{prefix}/scenes/{scene_id}/{rev}/tiles/{level}/{col}_{row}.jpg
t/{prefix}/worlds/{world_id}/{name}
```

`rev` is the first 12 hex characters of the media job id. A new
derive writes a new folder, so cached files never go stale.

### Uploads

The API never handles the file bytes.

1. `POST /tours/{tour_id}/uploads` with `{kind, filename, content_type, size_bytes}`.
   - A file of at most 100 MiB gets one presigned `PUT` (15 min). The URL
     signs `Content-Type` and `Content-Length`; send the `headers` of the
     ticket.
   - A larger file gets a multipart upload with 64 MiB parts. The ticket has
     every part URL (6 h).
2. The client sends the bytes. For multipart, it reads the `ETag` header of
   each part response. Keep the key, upload ID, size, type, part numbers
   and ETags. To resume, send `{key, multipart_upload_id, content_type, size_bytes}`
   to `POST /tours/{tour_id}/uploads/refresh`. Upload only the missing parts.
   Discard expired URLs.
3. `POST /tours/{tour_id}/uploads/complete` with `{key, multipart_upload_id?, parts?}`.
   The server reads the object (HEAD) and checks the size and type again. An
   object over the limits is deleted (422). A missing object gives 409
   `UPLOAD_NOT_IN_STORAGE`. A key outside this tour gives 404
   `UPLOAD_NOT_FOUND`. A repeat call after success gives 200.
4. To stop, `POST /tours/{tour_id}/uploads/abort` with `{key, multipart_upload_id?}`
   (204). The server aborts the multipart upload and removes the object.
   A reference from a scene, a capture frame or an active media job gives
   409 `UPLOAD_IN_USE`. This includes copies that share the source file.

| Kind | Max size | Content types |
|---|---|---|
| `pano_original` | 200 MiB | `image/jpeg`, `image/png`, `image/webp`, `image/heic`, `image/heif`. |
| `video` | 4 GiB | `video/mp4`, `video/quicktime` |
| `capture_log` | 500 MiB | `application/zip`, `application/x-zip-compressed` |
| `floor_plan` | 50 MiB | JPEG, PNG, WebP, GIF, HEIC, HEIF, AVIF, TIFF, BMP, PDF. No SVG. |
| `roomplan` | 200 MiB | `application/json`, `model/vnd.usdz+zip` |
| `capture_frame` | 50 MiB | `image/jpeg`. One frame of a phone capture session; the key is `t/{prefix}/frames/{upload_id}.jpg`. |

Other types give 422 `UPLOAD_TYPE_NOT_ALLOWED`; larger files give 422
`UPLOAD_LIMIT_EXCEEDED`.

### Bucket CORS

Browsers send the bytes straight to R2 with presigned URLs, so the buckets
need CORS rules. Paste each JSON into the Cloudflare dashboard, bucket
**Settings → CORS Policy**, JSON tab. (The `wrangler r2 bucket cors set` file
uses another format, `{"rules": [...]}`.) Add the dev origins that you use.
Setting these rules is NOT-RUN: there are no R2 buckets yet.

Private bucket (uploads from the tours web app; `ETag` is needed for
multipart complete):

```json
[
  {
    "AllowedOrigins": [
      "https://tours.360ghar.com",
      "http://localhost:5173",
      "http://localhost:4173"
    ],
    "AllowedMethods": ["PUT", "GET", "HEAD"],
    "AllowedHeaders": ["Content-Type"],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3600
  }
]
```

Public bucket (VR textures, tiles and world files for any viewer and embed):

```json
[
  {
    "AllowedOrigins": ["*"],
    "AllowedMethods": ["GET", "HEAD"],
    "MaxAgeSeconds": 86400
  }
]
```

After a change to the public bucket rules on a custom domain, purge the CDN
cache so cached files get the new headers. R2 sends no CORS headers on an
expired presigned URL response.

## Full-resolution panoramas (`pano_preprocess` and `pano_derive`)

[Intake](../app/services/tour_media/intake_service.py) reads up to 256 KiB
from the private file. [The worker](../app/services/tour_media/derive.py)
checks the full image again. A raw `.insp` or `.insv` file or a pair of
fisheye images gives `INSTA360_EXPORT_REQUIRED`. Export as a 360 photo from
the Insta360 app first.

For a folder, send `{items: [ … ]}` to `POST /tours/{tour_id}/scenes/from-uploads`.
Each item has the same fields as the single request. Each response item has
an index, the original key, and either a scene and job or an error with a code
and message. A file error does not roll back other files. Reuse the original
key on retry. A lock on the tour protects scene order and returns the existing
scene and job for a key that is still attached.

1. Upload the original as `pano_original` (above).
2. `POST /tours/{tour_id}/scenes/from-upload` with `{original_key, preprocess?, filename?, title?, description?, provenance?, capture_meta?, position_m?, heading_deg?, floor_index?, room_key?}`.
   - The key must be a `pano_original` of this tour that exists (404
     `UPLOAD_NOT_FOUND`, 409 `UPLOAD_NOT_IN_STORAGE`).
   - The route creates the scene with `image_url = ""`, `is_processed=false`
     and `assets.original`, and queues `pano_preprocess` (0 credits). Set all steps
     to off for `pano_derive`. The route returns 202 with the scene and the job.
   - When the body has no `provenance`, the scene stores `null`. The server
     never guesses `camera_360`. Clients send the provenance that they know.
3. The worker reads at most 200 MiB and checks the decoded image.
   - Accept JPEG, PNG, WebP or HEIF. The limit is 16384 × 8192 pixels.
     A full panorama has an aspect ratio within 0.02 of 2 and a width of at
     most 16384. A narrower image needs a valid GPano crop.
   - GPano crop bounds give exact coverage. A wider photo without bounds
     uses an estimated 65° vertical field of view. The owner gets the angles
     in `capture_meta`. Viewers get `assets.coverage`. The VR texture has black
     padding outside the crop. The worker skips tiles for a crop.
   - EXIF coordinates set `scene_metadata.gps` and fill missing location
     fields. Owner corrections take precedence. GPano compass heading stays
     in `capture_meta`.
   - Make the Cloudinary web variant (4096 px WebP) and thumbnail (512 px).
   - Write the VR texture (`vr.jpg`, width `min(8192, source width)`, JPEG
     quality 88) and the tiles to the public bucket.
   - Write `image_url`, `thumbnail_url`, `vr_url`, `is_processed=true` and
     `assets` (`original`, `web`, `vr`, `tiles`).
4. Follow the job on `/ws/jobs/{job_id}`.

A failed derive leaves a new scene empty. The owner can inspect
`processing_error` and repeat the job with `POST /scenes/{scene_id}/preprocess`.
Send `ScenePreprocessOptions` in the body. The API takes the key from the scene.
A missing original gives 409 `SCENE_HAS_NO_ORIGINAL`. The owner can also
repeat a job on a ready scene. Its old image stays in place until the new
job succeeds.

If the response is lost, repeat the request with the same options. For the
same gallery original and current scene image, the API returns the active
job while it is pending or processing. A change to these options returns
409 `SCENES_PROCESSING`. Wait for the job to finish before changing the
options. After a job ends, an explicit request starts a new job.

A new image sets `thumbnail_url`, `assets` and `vr_url` to `null`, because
they were made from the old image: a `PATCH /scenes/{scene_id}` that changes
`image_url` (a `thumbnail_url` in the same body is kept), or a panorama stitch
(its scene step then makes the new thumbnail). A derive that ends after such a change writes nothing and
fails without retry (no `processing_error`); its files stay until the tour
purge.

**2048 px fix.** A 2:1 image in a panorama folder (`TOUR_ORIGINAL`,
`SCENE_ORIGINAL`, `SCENE_WEB`, `GENERIC_UPLOAD`) is now cut to 4096 px, not
2048 px. Other folders keep their bound.

### Process a scene before delivery

The worker reads and classifies the private original once. It applies
these steps before creating the web image, VR texture and tiles.

1. Level a full panorama. Use GPano pitch and roll if present. Otherwise
   use vertical lines when the estimate has confidence of 0.6 or more.
   Ignore tilts below 0.3° or above 15°. A phone stitch skips this step.
2. Blur faces and licence plates by default. `TOUR_PRIVACY_DETECTOR=cpu`
   uses YuNet and an OpenCV plate detector on 14 perspective views.
   A partial scene uses overlapping crops. The Docker image pins the
   YuNet weights and MIT licence by SHA-256. A local worker needs the
   same weights at `TOUR_FACE_DETECTOR_MODEL_PATH`. If required detection
   fails, the job stops with `PRIVACY_UNAVAILABLE` before it writes a photo.
   The detector can miss subjects or blur signs and repeated patterns.
   Check each result before publishing. Only an explicit `blur=false`
   disables this step. The report records the reason and counts.
3. To cover the tripod, choose `nadir=inpaint` or `nadir=logo` and a radius
   from 5° to 45°. Supply `nadir_logo_url` on an allowed HTTPS host for a
   logo. The default is `none`. The patch writes `assets.fill_mask_url`.
   The mask is a binary 8-bit grayscale PNG at a quarter of the width
   and height of the VR texture.
4. Request depth by default. `TOUR_DEPTH_PROVIDER=disabled` records
   `not_run`. A metric provider writes `assets.depth_url` as a 16-bit PNG
   of 1024 × 512 pixels in millimetres. Zero means unknown. The worker can scale relative
   depth with the floor and `TOUR_CAMERA_HEIGHT_M` (1.5 m). A partial
   panorama skips level, nadir and depth.

The report is in `capture_meta.preprocess`. `pano_preprocess` returns the
report and a nested `derive` result. A copy of an unfinished scene runs
`pano_derive` with the same privacy checks. EgoBlur and Depth Anything V2
are provider slots. Tests can use local fakes.

### Scene readiness

A scene is ready when `image_url != ""`.

- Public views, the non-owner scenes page and its `total`, the property tour
  cover, and share previews skip scenes that are not ready.
- Tour-wide AI jobs use ready scenes only.
- `analyze_scene`, `generate_description` and `suggest_hotspots` on a scene
  that is not ready give 409 `SCENE_NOT_READY` before the enqueue, so no
  credits are reserved.

## Assemble a tour from ready scenes

Send `POST /ai/tours/{tour_id}/assemble` with an empty JSON object for
default options. The CPU job reserves 10 credits once. Reuse the same
`Idempotency-Key` and options after response loss. A different request
with the same key gives 409 `IDEMPOTENCY_KEY_CONFLICT`. The older form
`POST /ai/tours/generate` still uses v1 unless `assembly=v2` is supplied.

Both algorithms use the same private intake, including requests that omit
`assembly`. They accept 1 to 50 JPEG, PNG, WebP, HEIC or HEIF panoramas
up to 200 MiB in total. R2 must be configured. Originals go into the
private folder of the new tour. Reuse the same `Idempotency-Key` with the
same ordered files and options on retries.
The server adds a delayed purge before the first write. If the process
stops, the purge can remove abandoned uploads after 24 hours. The
transaction that saves the draft, image jobs and credit reserve also
removes this purge. A normal upload failure triggers immediate cleanup.

Each image runs the default privacy checks before publication. The
generation job waits for all of these jobs without spending attempts.
Both algorithms lock the tour and reload the scenes, original keys and
processed web URLs before vision starts. They release the locks before
storage and AI calls, then recheck the same inputs under lock before
saving output. A failed, added, removed, replaced or reordered input
stops generation and refunds the 10 credits. The draft stays available
to the owner for repair.
Cancelling generation leaves the separate image jobs in the draft.
Use the presigned uploader for larger batches or resumable transfers.
On the v2 form, set `spatial=false` to disable doorway detection. Then
`suggest_hotspots=true` adds links in scene order. With both options off,
the worker adds no links. The result lists the IDs it saved and includes
the current owner tour fields, including the listing and share code.

An empty scene with an open stitch, preprocess or derive job gives
409 `SCENES_PROCESSING` with `details.scene_ids`. The owner can send
`skip_processing_scenes=true`. With no ready scenes, the response is
409 `SCENE_NOT_READY`. A cancelled job or failed scene does not block
the remaining images. The result includes `assembly.skipped_scenes`
with reasons `processing`, `failed` or `not_ready`.

The worker reads the web variant without redirects. It stops the
download above 25 MiB and checks that the image decodes before it sends
the variant to Agnes. For a partial image, the worker maps doorway
fractions into its covered angles. It skips full-sphere refinement on
that image and keeps navigation links inside the visible crop. It assigns room types and
unique room keys. It fills missing titles by default. To fill missing
descriptions, set `generate_descriptions=true`. Use `language` for the
output language. The owner can turn off `generate_titles`, `positions`,
`hotspots`, `plan` or `replace_ai_hotspots`.

`TOUR_POSE_PROVIDER=disabled` uses the AI doorway graph. `panovggt` is
a deployment slot and `fake` is for local tests. With poses, the worker
uses metric floor depth or a 1.5 m camera height to scale the layout.
Confirmed positions anchor the other cameras. The worker makes two-way
links from a spanning tree and nearby pairs. New geometry has up to four
neighbours per scene. A relink keeps manual and legacy hotspots. Moving
or retargeting a link makes it manual. A title change leaves its source
unchanged.

Position coordinates are metres. The y axis points up. Plan heading 0°
points along +z, and 90° points along +x. For a scene, `heading_deg` is
the plan bearing of panorama yaw 0. Add the tour heading for the compass
bearing. A plan uses [x, z] pairs. Its north bearing is the negative tour
heading modulo 360.

With depth, floor 0 can have a `plan_models` row with `source=panoramas`
and `verified=false`. The worker keeps verified plans and plans from
other sources. Show estimates for review. The owner can correct up to
200 positions in `items` with `scene_id`, `x`, `y`, `z` and optional
`heading_deg` and `floor_index`. A correction confirms that position.
Set `recompute_hotspots=false` to leave geometry links in place. Send
`scene_ids` to the confirmation route or omit the field to confirm all
positions. Confirm the plan separately.

## Link a property

Send `PUT /tours/{tour_id}/property` with `{"property_id":123}`. An
owner must own both records. An administrator can link any live tour
to any existing property. Send `{"property_id":null}` to unlink.
A missing or foreign tour gives 404 `TOUR_NOT_FOUND`. A missing property
gives 404 `PROPERTY_NOT_FOUND`. A different property owner gives
403 `PROPERTY_OWNERSHIP_REQUIRED`. The P1 route sets `tours.property_id`.

## Evaluate assembly

Use `uv run python scripts/eval_tour_assembly.py --provider fake --out /tmp/tour-eval`
for a local smoke check. Supply `--seed-dir` to use a folder other than
`seed_data/hardcoded/properties`. `--limit 20` uses the first 20 properties
in path order. A missing folder produces a `NOT-RUN` message. The script
writes `summary.json` and one line per property in `rows.jsonl`.

The script gets labels from scene ids in `tour.json`. It omits unknown
ids from room accuracy. It counts a navigation link once in either
direction. Scores use total correct labels and links across all evaluated
properties. A zero denominator gives null. The fixed local provider and
fake poses only test the pipeline. `--provider agnes` sends web images
to the configured model and checks the doorway graph. Get approval and
check image consent before a live run.

## Tiles layout and Photo Sphere Viewer mapping

Code: [`app/services/tour_media/tiles.py`](../app/services/tour_media/tiles.py).

- Tiles are 512 × 512 px JPEG (quality 85).
- Candidate level widths are 2048, 4096, 8192 and 16384. A level is used only
  when its width is at most the source width. A source narrower than 2048 px
  gets no tiles (`assets.tiles` is `null`).
- Each level has `cols = width / 512` and `rows = cols / 2` (powers of two, as
  PSV requires). Level 0 is the smallest level.
- `col` counts from the left (yaw −180°), `row` from the top.
- The tile URL is `{assets.tiles.base_url}/{level}/{col}_{row}.jpg`.

`scene.assets.tiles`:

```json
{
  "base_url": "https://media.360ghar.com/t/{prefix}/scenes/{scene_id}/{rev}/tiles",
  "tile_size": 512,
  "format": "jpg",
  "levels": [
    {"width": 2048, "cols": 4, "rows": 2},
    {"width": 4096, "cols": 8, "rows": 4}
  ]
}
```

Photo Sphere Viewer `EquirectangularTilesAdapter` (multi-level). Pass
`levels` as it is; `zoomRange` is deprecated in PSV.

```js
panorama: {
  baseUrl: scene.image_url,
  levels: scene.assets.tiles.levels,
  tileUrl: (col, row, level) =>
    `${scene.assets.tiles.base_url}/${level}/${col}_${row}.jpg`,
}
```

The VR app reads `scene.vr_url` (8192 px at most). The browser render of the
tiles is NOT-RUN in this lane (web lane work).

## GPU contract

The API sends `queue=gpu` jobs to a GPU backend. The GPU worker in
[`workers/gpu/`](../workers/gpu/README.md) runs them and calls back with a
signed webhook. Both sides validate the same golden files in
[`workers/gpu/contract/`](../workers/gpu/contract/). API code:
[`app/services/compute/`](../app/services/compute/).

### Job request (`tours360.gpu-job/1`)

```text
{schema, job_id, job_type, params, inputs, outputs, limits, callback, submitted_at}
inputs:   [{name, url (signed GET), content_type, size_bytes|null}]
outputs:  [{name, url (signed PUT), content_type, key}]
limits:   {timeout_s, max_video_s: 600, max_input_bytes: 4294967296, max_plan_rooms: 15}
callback: {url, signature_header: "X-Tours-GPU-Signature"}
```

The contract still accepts `pano_stitch_v3`. The worker runs that job on
the CPU queue. GPU dispatch accepts `floorplan_build`, `floorplan_render`,
`video_to_tour`, `video_to_world`, `depth`, `blur`, `inpaint`. Inputs must be
files of the job's tour. Signed URLs are valid for the GPU timeout + 1 h.

### Event (`tours360.gpu-event/1`)

```text
{schema, job_id, external_id|null, event: progress|completed|failed, progress: 0..100,
 result|null, error: {code, message, retryable}|null,
 metrics: {gpu_seconds, gpu_type|null, cost_usd|null}|null, sent_at}
```

Contract error codes are lower case: `not_implemented`, `limit_exceeded`,
`input_unavailable`, `timeout`, `internal`. They are separate from the API
envelope codes. A `completed` result is `{outputs: {name: key}, data}`. Each
output key must be `t/{prefix}/jobs/{job_id}/{name}`. The job stores
`GpuJobResult {outputs, metrics, data}` with keys, never URLs.

### Signing

- Header `X-Tours-GPU-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(GPU_WEBHOOK_SECRET, "<t>." + raw body)>`.
- Tolerance ±300 s. Any matching `v1=` value passes, so the secret can rotate.
- The same header signs the API → GPU submit body.
- `workers/gpu/contract/signing-vector.json` holds a fixed vector that both
  test suites check.

### Limits

`GPU_LIMIT_EXCEEDED` (422, details `{limit, value}`) and the worker check:

- every input at most 4 GiB (all job types);
- `video_duration_s` at most 600 for `video_to_tour` and `video_to_world`;
- at most 15 rooms in `plan.rooms` for `floorplan_build` and `floorplan_render`;
- GPU time at most `GPU_JOB_TIMEOUT_S` (default 3600, hard cap 14400).

### Flow

1. The worker claims the gpu row and calls `dispatch_gpu_job`: it signs the
   inputs and outputs, submits to the backend and returns `AwaitingExternal`
   with the deadline `now() + GPU_JOB_TIMEOUT_S + 300 s`. Missing GPU or R2
   config fails the job without retry (credits come back).
2. The GPU worker posts events to `POST /api/v1/webhooks/gpu/events`:
   - an empty `GPU_WEBHOOK_SECRET` gives 503 `GPU_WEBHOOK_DISABLED`;
   - a bad or stale signature gives 401 `GPU_SIGNATURE_INVALID`;
   - an unknown job gives 404; an `external_id` that differs from the stored
     one gives 409 `GPU_EVENT_MISMATCH` (the worker retries a 409);
   - success gives 200 `GpuEventAck {job_id, status, applied}`. A duplicate
     event, an event for a final job and an event for a retried (`pending`)
     job change nothing (`applied=false`);
   - `completed` stores the reported GPU time and optional provider cost.
     A versioned job checks the output keys, sizes and content types. It locks
     the draft and corresponding world, checks the plan revision if present,
     then commits the world, scenes and completed job together. A failed
     event can trigger one retry when `error.retryable` is true.
   - rate limit 600 calls a minute per IP.
3. The worker sweep (every recovery tick, when the worker claims `gpu`) polls
   rows past `lease_until` or unchanged for 600 s. Past the deadline it
   cancels at the backend and fails the job with `GPU timeout`.
4. A user cancel calls the backend cancel after the commit.

### Backends

`GPU_BACKEND`:

- `disabled` (default): GPU jobs fail without retry and refund.
- `fake`: `LocalFakeGpuBackend` in the process. Local runs and tests only.
- `modal`: `ModalHttpGpuBackend` (`POST {base}/submit`, `GET {base}/status/{id}`,
  `POST {base}/cancel/{id}`, Modal proxy-auth headers). Needs
  `MODAL_GPU_BASE_URL`, `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` and
  `GPU_WEBHOOK_SECRET`, else 503 `GPU_NOT_CONFIGURED`. The callback base URL is
  `GPU_CALLBACK_BASE_URL` or `PUBLIC_BASE_URL`. The live check is NOT-RUN.

The owner route `POST /api/v1/tours/{tour_id}/builds` creates a pending
world and an AI job in one transaction. A versioned `floorplan_build`
includes rendering. A versioned `video_to_world` includes keyframe
extraction for indoor tours. Massing runs on the CPU queue. The other
GPU handler slots remain unavailable unless the worker explicitly
supports the job family and payload version.

The API signs the dispatch attempt. Modal reserves each call before it
starts work. A second paid call requires a newer attempt and a matching
terminal failure marked retryable. Check an ambiguous reservation before
resubmitting. If the final webhook fails, the Modal function still returns
the event for the worker sweep to recover. See the
[GPU worker guide](../workers/gpu/README.md) for image checks, device
requirements and output formats. Live GPU compatibility and cost remain
unverified.

### World providers

The versioned builds route selects its own CPU or GPU job. The
[world provider interface](../app/services/tour_ai/world_providers/)
also exposes `SelfHostedProvider` and `AtlasProvider`. The separate
`POST /api/v1/tours/{tour_id}/atlas` route accepts perspective stills.
It returns 503 `WORLD_PROVIDER_NOT_CONFIGURED` without the Atlas
selection, key and paid training opt-out. Configure the download host
allowlist before enabling paid calls. The worker checks it before a
remote asset download. A failed or cancelled build marks its pending
world failed.

## Schema v2

Migrations: `supabase/migrations/20261216000000_tours_v2_schema.sql` and
`20261216000100_tours_v2_queue_and_credits.sql`; for P1,
`20261217000000_plan_model_source_panoramas.sql` and
`20261217000100_tours_v2_p1_capture_and_location.sql` shipped with P0.
P1 adds `20261217000200_tour_request_keys.sql`. All changes are additive.

| Table | New columns or table |
|---|---|
| `scenes` | `position_m` (JSON `{x, y, z, estimated}`, metres, +y up, origin at the first scene), `heading_deg` (0 ≤ x < 360), `floor_index` (0..200), `room_key` (≤ 64), `assets` (JSON, server-written), `provenance`, `capture_meta` (JSON object, at most 16 KB). `vr_url` already existed. |
| `tours` | `source_mode`, `storage_prefix`, `moderation_status` (default `none`), `moderation_note`, `moderated_by`, `moderated_at` |
| `hotspots` | `auto_source` |
| `tour_locations` | `heading_deg`. P1: `source` (`TourLocationSource`), `accuracy_m`, `heading_accuracy_deg`. There is no unique index on `tour_id`; the service keeps one row per tour. |
| `capture_sessions` (P1) | `capture_meta` (at most 7800 UTF-8 bytes together with `device_info` on create), `processing` (JSON server data of complete), `created_tour` (default `false`). The owner receives `capture_meta`. |
| `capture_frames` (P1) | `r2_key` (private R2 key of a `capture_frame` upload). Use exactly one source. |
| `tour_request_keys` | Retry receipts keyed by `user_id`, `scope` and `key_hash`. Each holds `request_hash`, `resource_id` and `created_at`. |
| `tour_worlds` (new) | `kind`, `format`, `url`, `transform_4x4` (16 numbers, row-major), `geo_anchor`, `splat_count`, `provenance`, `status`, `job_id` |
| `plan_models` (new) | `floor_index`, `floor_plan_id`, `source`, `plan` (JSON `tours360.plan-model/1`), `verified`, `verified_by`, `verified_at`; one row per tour and floor |
| `ai_jobs` | the [queue columns](#queue-columns) |
| `tour_entitlements`, `ai_credit_ledger` (new) | [credits](#credits-and-quotas) |

Enums (`app/models/enums.py`):

| Enum | Values |
|---|---|
| `SceneProvenance` | `camera_360`, `phone_stitch`, `rendered_from_plan`, `video_keyframe`, `ai_edited`, `ai_generated` |
| `TourSourceMode` | `capture`, `upload`, `video`, `floor_plan`, `mixed`, `map` |
| `TourModerationStatus` | `none`, `flagged`, `approved`, `rejected` |
| `WorldKind` | `splat`, `mesh`, `dollhouse`, `massing`, `exterior` |
| `WorldFormat` | `sog`, `spz`, `rad`, `glb` |
| `WorldStatus` | `pending`, `processing`, `ready`, `failed` |
| `WorldProvenance` | `video_capture`, `rendered_from_plan`, `map_data`, `ai_generated`, `uploaded` |
| `PlanSource` | `image`, `roomplan`, `video`, `panoramas` (P1) |
| `TourLocationSource` (P1) | `capture`, `exif`, `owner`. `capture` and `exif` fill only empty fields; `owner` always wins. |
| `CaptureTrackingBackend` (new values) | `coremotion`, `game_rotation_vector`, `synthetic` |
| `TourModerationAction` (API only, not stored) | `flag`, `approve`, `reject` |
| `TourUploadKind` (API only, not stored) | `pano_original`, `video`, `capture_log`, `floor_plan`, `roomplan`, `capture_frame` |
| `HotspotAutoSource` | `geometry`, `llm`, `manual` |
| `AIJobQueue` | `cpu`, `gpu` |
| `TourTier` | `free`, `agent`, `builder`, `team` |
| `CreditLedgerReason` | `monthly_grant`, `reserve`, `refund`, `adjust` |
| `AIJobType` (new values) | `pano_derive`, `tour_media_purge`, `pano_stitch_v3`, `floorplan_build`, `floorplan_render`, `video_to_tour`, `video_to_world`, `depth`, `blur`, `inpaint`, `pano_preprocess` (P1) |

Response rules:

- Owner responses include `scenes[].assets.original` and `capture_meta`.
  Public responses and the scene list of a non-owner set both to `null`
  (`PublicScene` has no `capture_meta`).
- `capture_meta` has free keys. Expected keys: `method`, `capture_mode`,
  `device`, `pose_source`, `quality`, `covered_yaw_deg`. The capture mode is
  a client value; the server never fills it.
- A position written with `estimated=false` is confirmed by a person.
- `duplicate_tour` copies the v2 scene and hotspot fields, `vr_url` and
  `source_mode`. Each unfinished copy has a zero-credit `pano_derive` job
  and its own output prefix. The copy keeps an independent record of an
  owner correction or a cleared map pin. A pending job waits for the original stitch.
  A cancelled or failed stitch gives the copy `SOURCE_STITCH_FAILED`. The
  [copy service](../app/services/tour_media/copies.py) checks the owner of the
  original on each attempt. The copy starts with a new moderation state.
  A tour that moderation flagged or rejected gives 409
  `TOUR_UNDER_MODERATION` (`details.moderation_status`), so a copy cannot
  make hidden content public again.

### Hotspot `auto_source`

The server sets `auto_source`; no request body accepts it. Clients show
`geometry` and `llm` hotspots as "estimated" until a person confirms them.

| Write path | `auto_source` |
|---|---|
| `POST /scenes/{scene_id}/hotspots` (owner) | `manual` |
| Owner applies AI suggestions; AI tour plan and spatial connect | `llm` |
| Sequential fallback links at yaw 0 | `geometry` |
| Generated phone and 360 video navigation links | `geometry`. Correcting a scene position or heading updates both directions unless the owner has moved the marker. |
| Links through floor-plan doorways | `null`. Keep the doorway bearing when the owner moves a room marker. |
| `PATCH /hotspots/{id}` with `position` or `target_scene_id`, or `PUT /hotspots/{id}/position` (the confirm action) | `manual` |
| `PATCH` of other fields only | unchanged |
| `duplicate_tour` | copied |
| Rows from before the migration | `null` (treat like `manual`) |

A `PATCH` that sends `position` or `target_scene_id` confirms the hotspot,
also when the value did not change. Send only the fields that changed.

### Publish rule

`POST /tours/{tour_id}/publish` succeeds when the tour has at least one ready
scene (`image_url != ""`) or at least one `ready` world. Otherwise it gives
400 `BAD_REQUEST`: `Cannot publish a tour without a scene or a ready 3D world`.

### Worlds and plan models

- **Worlds.** The owner adds a world file that already exists:
  `{kind, format, url, transform_4x4?, geo_anchor?, splat_count?, provenance, status = ready}`.
  The URL must be `https` with a host, at most 500 characters. A URL that
  names another tour's storage prefix or Cloudinary folder gives 422
  `WORLD_URL_NOT_ALLOWED`. A tour has at most 50 worlds (409
  `WORLD_LIMIT_REACHED`). A delete cancels a running build job first. The
  owner tour detail lists every world; the public tour response lists only
  `ready` worlds (`PublicTourWorld`, no `job_id`).
- **Plan model.** `PUT` stores a `PlanModelData` plan
  (`{schema: "tours360.plan-model/1", units: "m", ceiling_height_m, north_deg, declared_carpet_area_m2, walls, openings, rooms}`;
  at most 500 walls, 300 openings and 60 rooms; every coordinate at most
  1000 m; every `opening.wall_id` names a wall). Each `PUT` sets
  `verified=false`; `confirm` sets it to `true`. A `floor_plan_id` of another
  tour gives 422 `FLOOR_PLAN_NOT_IN_TOUR`. A missing model gives 404
  `PLAN_MODEL_NOT_FOUND`. On confirmation, pass the plan's exact `updated_at`
  string as the optional `expected_updated_at` query parameter. Preserve the
  timezone and fractional seconds. The server checks it under the plan row
  lock and returns 409 `PLAN_MODEL_CHANGED` if the plan has changed. Fetch
  the latest plan and ask the owner to review it again. Omitting the parameter
  keeps the original behavior of confirming the current plan.

## Moderation

A tour has `moderation_status` `none`, `flagged`, `approved` or `rejected`.

- A `flagged` or `rejected` tour gives 404 on every public path:
  `GET /public/tours/{id}`, `GET /public/tours/{id}/scenes`, likes, events and
  embeds, `GET /tours/{id}` for a signed-in user who is not the owner, and
  `/share/tours/{id}`. A property does not link to it (`tour_id` and
  `tour_cover_pano_url` are `null`).
- The owner still sees the tour and its `moderation_status` and
  `moderation_note`.
- Admins work the queue with `GET /admin/tours/moderation?status=flagged`
  and act with `POST /admin/tours/{tour_id}/moderation` (`flag`, `approve`,
  `reject`; a note of 3 to 1000 characters is required for `flag` and
  `reject`).
- The owner cannot duplicate a `flagged` or `rejected` tour (409
  `TOUR_UNDER_MODERATION`).
- No user route flags a tour yet. The owner is not told when an admin flags
  or rejects the tour.

## Admin API

All routes need the admin role (403 `ADMIN_REQUIRED` otherwise).

- `GET /admin/tours/jobs?status&job_type&user_id&queue&tour_id` (newest
  first, cursor bound to the filters) returns jobs with attempts, lease,
  error, credits, GPU time and cost, `queue_wait_s` (`started_at − created_at`)
  and `run_s` (`completed_at − started_at`, retries included).
- `GET`/`PUT /admin/tours/entitlements/{user_id}`: read the credit summary;
  set `{tier, monthly_grant: 0..1000000 | null}`. A change applies from the
  next period.
- `POST /admin/tours/credits/{user_id}/adjust` with
  `{delta: −100000..100000, not 0, note: 3..500}` writes an `adjust` ledger row
  in the current period (201).
- An unknown user gives 404 `USER_NOT_FOUND`.

## DPDP media purge

`delete_tour` soft-deletes the tour and enqueues `tour_media_purge`
(`charge=False`) in one transaction. Code:
[`app/services/tour_media/purge.py`](../app/services/tour_media/purge.py).

What the purge deletes:

- every R2 object under `t/{prefix}/` in both buckets, and the open multipart
  uploads under it;
- the Cloudinary folder `360ghar/tours/{tour_id}/` (image, video and raw
  files; upload and authenticated types).

Rules:

- A tour that is not deleted is skipped (`tour_not_deleted`).
- A tour without a prefix skips the R2 part (`no_storage_prefix`). The
  Cloudinary part runs without R2.
- A tour with a prefix and no R2 config runs the Cloudinary part and then
  fails with retry. After 3 attempts the job is `failed`, so an admin sees
  that R2 objects remain.
- Guard: when a live tour of the same owner has a scene, thumbnail, floor
  plan or world URL that contains this tour's `t/{prefix}/` or
  `/tours/{tour_id}/`, the matching part is skipped
  (`referenced_by_live_tour`). Only the owner can duplicate a tour, so a
  duplicate is always a tour of the same owner. A tour of another user never
  stops the purge: those URLs come from the user, and a user could otherwise
  name another user's folder or prefix. When the tour row is gone, the guard
  uses the user of the purge job (the owner at delete time).
- Cascade: after the deletes, the purge enqueues a purge for each
  soft-deleted tour of the same owner that this tour's media pointed at and
  that has no queued or running purge, when one of these is true: it has no
  purge yet, a guard skipped a part of its last purge (for example the source
  of a duplicate), or its last purge did not complete (`failed` after its
  retries, or `cancelled`), so media can remain.
- The user cannot cancel the purge, and `/ws/user` sends no notice for it.
  `GET /ai/jobs` lists it.
- A stitch, preprocess or derive worker schedules a separate purge before
  it writes files. It removes this job under the live tour lock after all
  writes stop. If the tour was deleted during a write, the job runs as
  soon as the worker finishes. This also covers a write that saved a file
  but returned a timeout. If the worker stops unexpectedly, the job runs
  after 24 hours. It checks for a live tour and live copies before deletion.
  A cancelled R2 write waits for its storage thread to finish.
- The older stitch and thumbnail steps check the tour under a shared
  lock when they write the scene. They discard a new file if the tour was
  deleted. If they write first, the delete waits for their transaction.

- A successful R2 purge that started within 24 hours of deletion schedules
  one more pass at the end of that window. The worker checks both buckets
  and open multipart uploads again. This covers previously signed PUTs
  (15 minutes), GPU output URLs (up to 5 hours), multipart parts (6 hours)
  and transfers that finish within 24 hours of deletion. Shared media
  retains the same live-copy guard. Monitor failed jobs and transfers
  that exceed this window. The sweep depends on a running CPU worker.

Limits (open items in the plan):

- Account deletion does not purge the user's tours yet.
- Wizard uploads (`uploads/{user_id}`) and media library rows are not purged.
- When two tours that use each other's media are deleted within seconds, a
  skipped part can stay.

### Disclosure on public share previews

Both `/share/tours/{tour_id}` and `/v/{code}` label ready plan renders as
“AI visualisation — artist’s impression” in the page, Open Graph and Twitter
metadata. This includes recipient links and a mixed tour that starts on a
photograph. Generated and edited imagery keeps its own label. A pending
upload or a pending world cannot add a disclosure. World URLs stay out of
these previews. The visibility, moderation and redirect checks still apply.

## Configuration

Every setting is in `app/core/config.py` and in `.env.example` with a
placeholder. Secrets (`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
`GPU_WEBHOOK_SECRET`, `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`) are in
`SECRET_FIELD_NAMES`.

| Group | Settings |
|---|---|
| Worker and queue | `WORKER_*`, `JOB_RETRY_BASE_S`, `JOB_RETRY_MAX_S`, `JOB_STALE_PROCESSING_S` |
| DB budget | `DB_RESERVED_CLIENT_SLOTS` |
| Credits | `TOUR_CREDITS_GRANT_FREE`, `_AGENT`, `_BUILDER`, `_TEAM` |
| R2 | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_PRIVATE_BUCKET`, `R2_PUBLIC_BUCKET`, `R2_PUBLIC_BASE_URL`, `R2_ENDPOINT` |
| GPU | `GPU_BACKEND`, `MODAL_GPU_BASE_URL`, `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`, `GPU_WEBHOOK_SECRET`, `GPU_JOB_TIMEOUT_S`, `GPU_CALLBACK_BASE_URL`, `WORLD_PROVIDER` |
| Tours deep link | `DEEPLINK_TOURS_*` (see [deep-linking.md](deep-linking.md)) |

## Tests

- Queue tests that need two real transactions use `committed_session_factory`
  in `tests/integration/tour_queue/conftest.py`.
- R2 integration tests run against a local moto S3 server and skip without
  `TOURS_S3_TEST_ENDPOINT` (for example `http://127.0.0.1:59000`).
- GPU worker tests: `cd workers/gpu && uv run --python 3.13 python -m pytest -q`.

See [testing-contract.md](testing-contract.md).

## Not run here

These checks need accounts, devices or deploys that this build does not have:
Modal live calls, the GPU image on a real GPU, real Cloudflare R2 (presigned
uploads, bucket CORS, the `media.360ghar.com` domain), live Cloudinary upload
and delete, the Railway worker service and its deploy, hosted Supabase
migrations, deep links on devices, live Agnes calls, and the browser render of
the tiles. The plan lists each one with its reason.

## Phase 2 publication and revocation

### Cutover

Apply migration `20261218000000_tour_publication.sql` before deploying web and worker. Drain old writers and cached public responses. Keep `TOUR_RELEASE_MODE=blocked` during the rollout. Set `PUBLIC_BASE_URL` to the API origin. Disable anonymous reads of both storage buckets, including custom-domain and development endpoints, invalidate previously cached renditions and test old URLs anonymously. Keep `R2_PUBLIC_BASE_URL` as the logical rendition prefix. Only then set `TOUR_MEDIA_ORIGIN_LOCKED=true` on both processes. Verify the vision provider and explicit moderation path before setting `TOUR_RELEASE_MODE=review_required`. Test publication, unpublish, rejection and republish against disposable owned media before launch. Roll back by blocking new releases and keeping origins locked.

External URLs require managed re-upload. Neither app revocation nor a database migration retracts third-party assets, downloaded copies, old public CDN links or an in-flight transfer. Retire historical Cloudinary URLs at the origin and invalidate caches separately. Existing production tours lacking a release need review and republishing. A new deployment should prepare this migration before traffic moves.

### Behavior

Publishing a managed panorama sends only its web rendition to vision review. A timeout or malformed result blocks publication. Any draft with a ready world requires human approval of the current media, even when panoramas are present. Re-upload external world assets to managed storage before review. Admin clients GET `/admin/tours/{id}/preview` and submit its `review_revision` as `expected_review_revision` with approval. Refresh the preview on 409. The owner publishes the approved draft. Authenticated preview requests require a bearer token, including media requests. The public stream checks publication, visibility, moderation, manifest and generation on every request. It accepts one byte range. Unpublish retires that generation. Republish creates a new one. A copied tour has its own release even when the objects are shared. A published public tour replaces a managed gallery selection until the next explicit selection. External gallery URLs remain untouched.

The recipient link API uses an opaque code and a per-tour request UUID. Count a matching session start once per link and session digest. A link is attribution, never an authorization credential. Optional tour IDs on lead, booking and visit requests are checked against the current property. The public minimap strips measurements and provenance not in the viewer allowlist. The verified capture signal stays false until there is trusted evidence.

Run `pytest tests/api/test_publication_v2.py tests/integration/tour_queue/test_publication_races.py tests/unit/services/tour_media/test_purge.py` against a disposable local database. These tests simulate the provider and storage. They cannot verify deployed origin ACLs, purge propagation or provider safety.

## Building a draft in Phases 3 to 5

The routes below use the authenticated owner and the `/api/v1/tours/{tour_id}` prefix. Clients must keep the same `Idempotency-Key` for retries of the same build, Atlas or staging request. Plan parse and confirmation also accept this key. A replay must still match the stored upload version, owner and current plan. Retry PLAN_PARSE_RUNNING with the same key. Review the current drawing again after PLAN_MODEL_CHANGED. Use a new key for changed input. Refresh the job and tour before showing the result. Run the API and worker with the same contract.

| Route | Accepted input and effect |
| --- | --- |
| POST `/plan-model/parse` | Use a stored plan drawing or RoomPlan JSON. Pass the current floor revision when replacing a plan. Parsing reserves a CPU job and returns the model. Check dimensions, openings and scale before confirmation. |
| POST `/floor-plans/{floor_plan_id}/analyze` | Match the floor image to rooms with the existing analysis worker. |
| POST `/builds` | A dollhouse needs the confirmed plan timestamp, style and daylight. Massing needs an anchor, floor count and zero-based selected floor. Draw a local polygon in metres if OpenStreetMap has no footprint. The map job requests nearby buildings and roads together. It prefers an outline that contains the pin. Otherwise it selects the nearest wall within 12 m. Check which building it selected before publishing. Road widths are illustrative. The road mesh is limited to 2,048 segments within 300 m. An owner outline needs no network request. The GLB node extras record the local footprint, selected floor, elevation and level height in metres for placement. The horizontal axes point east and south. A video needs a private key, duration and mode. A drone exterior also needs coordinates. |
| POST `/staging` | Send a processed scene, style, mode and consent. Inspect the AI-edited alternative and its original before approval. |
| POST `/atlas` | Use 2 to 12 distinct ordinary photos, consent and draft or restyle mode. Supply a prompt for a restyle. Require a paid account with training disabled. |
| POST `/street-view` | Require operator evidence for the exact released image, the owner's Google access token, explicit consent and acknowledgement of separate publication. A later tour deletion cannot recall an external copy. |

The schematic generator writes a private PNG and registers it with the
tour under the owner lock. A new generation invalidates the old release.
The owner receives a protected preview. A publication creates a separate
public link for that generation. If R2 is unavailable, retry after storage
is configured. Never fall back to an unrestricted image upload.

Assembly and room analysis use authenticated storage for managed scene
images. The reader checks the owner's storage prefixes and the expected
rendition path. A private job output also needs a matching entry in the
tour's generated media. Keep the origin locked. Only approved legacy
hosts use the HTTP downloader.

A floor-plan render uses one panorama camera per room polygon. A partition inside a room does not create another panorama. The camera needs 14 cm of clearance around walls, including openings, and 10 cm around tall furniture. If no sampled location is clear, the build request returns `PLAN_GEOMETRY_INVALID`. Review the walls and furniture. Tracked video uses the recorded cameras. Only the door links are needed to check that a video floor is connected.

The video worker checks the stored version and reads with If-Match. It exports a self-contained SOG for playback plus SPZ and GLB archives. Generated scenes stay in the draft. The room label job uses the existing scene analysis queue and preserves edits. Only scale-aligned captures with sufficient horizon returns can add an estimated plan. An existing plan takes priority. Camera motion and dimensions need human review. Rendering, staging and generation must retain their provenance labels.

The new credit costs in `app/services/tour_credits/costs.py` are provisional. The release owner must confirm pricing before live use. Before enabling Atlas, configure `WORLD_PROVIDER=atlas`, `ATLAS_PAID_NO_TRAINING=true`, `ATLAS_API_KEY` and `ATLAS_DOWNLOAD_HOSTS`. A flag alone does not change a provider agreement. The worker must have access to the approved privacy detector. Keep the direct media origin locked.

The Atlas adapter requests one draft with 500,000 splats. Verify that the paid account supports this target before enabling it. Restyle requests use 1,280 × 720 frames and omit depth confidence maps for Chisel. Each operation requests provider cleanup. Confirm the provider retention policy separately. The adapter copies the result into owner storage. It accepts a single gzip member for SPZ versions 1 to 3 or a complete set of Zstandard streams for version 4. Unsupported extensions, truncated streams and results over 500,000 splats fail validation before the draft can become ready.

A phone track must match the source video timestamps. Missing or repeated measurements, a difference above 10 ms, insufficient motion or poor image support stop tracked reconstruction. The worker does not silently discard a submitted track. A clip without a track follows the uncalibrated path. Do not promise metric measurements for an unscaled reconstruction.

## Capture review and remote viewing

A privileged operator can check an evidence document with `uv run python -m scripts.review_tour_capture < evidence.json`. Use the `CaptureProof` fields from `app/services/tour_ai/street_view.py`. Review the original source, GPS, time, heading, edits, redaction and the SHA-256 digest of the released web rendition independently. Do not check this document into Git. The default run rolls back. Only the authorized operator can use `--apply` to store the decision. The public scene receives a boolean. The owner separately authorizes Street View. A change of release invalidates the previous proof.

Use WebSocket upgrades on `/api/v1/public/tours/{tour_id}/co-view` and shared Redis. The first message supplies the host credential or a guest invitation. Never log frames or invitations. The host can share only a scene in the current release. Disconnect, unpublish and expiry end access. A worker crash can leave a session key for up to 60 seconds. Ordinary viewing must work without co-view.

The `ready.expires_in` value is the hard invite lifetime (30 minutes).
Hosts and guests send `{"type":"ping"}` every 20 seconds while connected,
including when no scene changes. The server responds with `{"type":"pong"}`
and closes connections with no client input for 60 seconds. Redis polling
checks the release independently and cannot keep a disconnected host alive.

## Reproducible evaluation

Run `uv run python -m scripts.eval_floor_plans --results DIR` on locally saved, uncorrected traces. The module docstring describes the human reference files. The test counts extra and missing rooms. It compares type counts independent of predicted room IDs. Record the method with the metrics. Passing requires 111 properties, 80% exact counts, 85% matching room types and 70% of total areas within 10%. Missing references block evaluation. This check does not call a provider.

## Branded tour hosts

The optional host adapter checks a Cloudflare for SaaS hostname. It never
creates a custom hostname, requests a certificate or changes DNS. A hosting
operator must onboard the hostname, configure TLS and route the customer
host to the trusted edge. Keep `TOUR_HOST_PROVIDER=disabled` until that work
is complete.

1. On the API, set `TOUR_HOST_ZONE_ID` to the 32-character hexadecimal
   Cloudflare zone ID. Set `TOUR_HOST_API_TOKEN` to a read-only credential
   scoped to custom hostname status for that zone.
2. Store the same high-entropy `TOUR_HOST_EDGE_SECRET` on the API and the
   trusted edge. Use 32 to 256 visible ASCII characters. Keep both tokens
   out of browser code, logs and query strings. Set `TOUR_HOST_PROVIDER=cloudflare`.
3. The owner creates a domain at `POST /api/v1/custom-domains`. Publish the
   exact TXT value at `_360ghar-verify.{hostname}`. Check it with
   `POST /api/v1/custom-domains/{domain_id}/verify`. Retain the TXT record.
   If DNS succeeds before TLS, repeat the check after the provider reports
   the hostname and SSL status as active.
4. The edge accepts the customer's HTTPS path `/view/{tour_id}`. Derive the
   lower-case hostname from the validated incoming URL. Send a fresh GET to
   `/tours-host/{hostname}/view/{tour_id}` on the fixed API origin. Set
   `X-Tour-Host-Secret` on that request only. Do not forward visitor headers,
   cookies or query parameters. Never cache the response.

The API checks DNS and certificate status again for each viewer. It then
checks the latest mapping, active owner and public release. Missing proof,
an inactive certificate, an unpublished tour or another owner's tour gives
404. The HTML only frames the canonical tour embed. Remove access by
deleting the mapping or unpublishing the tour. Deprovision the provider
hostname and DNS separately. Run `tests/api/test_hosted_tour.py` locally
with simulated DNS and provider responses. A live routing and TLS check
needs operator access.
