# Tours v2 P1: cloud stitch v3, capture sessions, map anchor, 360-photo intake, preprocess, tour assembly v2 and property link (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the backend part of phase P1 of the tours v2 design:

- WS1 M1.3: the cloud stitch v3 job `pano_stitch_v3` (CPU queue now);
- WS1 M1.4: capture sessions that upload frames to R2 and turn each waypoint into a scene;
- WS1 M1.5 (backend part): accept the Android pose source and Camera2 lens data;
- WS5b step 1: the map anchor (GPS and compass heading of a tour);
- WS2 steps 1–3 and 5: 360-photo intake, the per-scene preprocess job, tour assembly v2 and the evaluation harness;
- the tour-to-property link route;
- the P0 carry-over: INTEGER bounds on the admin `user_id` parameters.

## Contract updates after the Phase 0 merge

The backend plan review is complete. Start at T2 on `f69831f`. These changes
apply to the tasks below. They follow the review of the two client plans.

1. **Retry identity (T5 and T8).** Accept an optional `Idempotency-Key` header
   on tour creation, capture creation and assembly. Use the same owner, scope,
   request and key to return the original resource. Return 409 on a changed
   request. Serialize concurrent requests in Postgres. Check the live target
   and current owner on replay. Use the existing frame identity on register.
   One capture attempt creates at most one draft, and one assembly attempt
   reserves 10 credits once. Test response loss and simultaneous requests.
2. **Media (T3, T6 and T7).** Capture the expected scene image when queueing,
   propagate it to the chained job and check it again at the locked write.
   A late job cannot restore an old image, asset or VR URL. Protect the
   source of an attached upload against abort. Replay a batch item by original
   key under the tour lock and return the original scene and job. Renew
   multipart URLs through an owner-only `POST /tours/{tour_id}/uploads/refresh`
   with the key, multipart upload ID, MIME type and total bytes. Retain part
   numbers and ETags. Never store signed URLs on the client after a restart.
   Apply the default privacy step before the first public image. Include a
   CPU fallback for faces and plates and report the actual detector status.
3. **Duplicate (T6 and T7).** The owner chose to copy each unfinished scene
   and queue its derivation. Use only the authorized source. Preserve privacy
   processing. A stitch that still has no original must provide it to the
   copy when it finishes. Record any terminal failure on the copy.
4. **Geometry (T8).** Preserve manual and legacy navigation links on all
   spatial reruns, even if an older spatial marker remains in custom data.
   Test title-only edits, retargeting and confirmed links after relinking.
5. **Public world input (T4, F31).** Accept an omitted status or `ready`
   on manual world creation. Return 422 for a job state. This endpoint
   creates no build job. Workers still own every build state. Test the enum
   in OpenAPI and the internal status transitions separately.
6. **Validation (T10).** Use the local CI equivalents on this Linux machine.
   Run Python 3.13 for the worker and the full suite. Use a separate 3.12
   environment for the CI shards and mypy. Run test and drift databases
   separately. Keep both hosted services and physical device checks out
   of the automated tests.

### Baseline corrections

The Python 3.12 integration check exposed test order dependence in
`tests/pm/test_pm_contract_wave2.py`. The lazy Cloudinary service reads
the empty CI settings on first use. In a test fixture, initialize it
before setting dummy SDK fields and restore each field at teardown.
Keep signing and access assertions and make no external calls.

The Phase 0 replay on this host gave a lower mean error at each seed
when resizing from pixel centres. For OpenCV resize only, use
`(c + 0.5) * scale - 0.5` for each principal point. Preserve the
input calibration when the image size is unchanged. Use the same
pixel convention in the inverse map from a filled cube face.

**Architecture:**

- **Stitch.** The pure-compute package `app/services/capture_stitch/` (replay harness, M1.0) gets undistortion, a v3 pipeline and a nadir fill. A queue handler in `app/services/tour_media/stitch_v3.py` reads frames, runs the pipeline, applies the quality gate, writes the 8192×4096 original to R2 and queues the next job. The handler does not import FastAPI or the GPU adapter, so the GPU worker can run the same code later.
- **Capture.** A capture session names one tour (the client gives it, or the server makes a draft tour). Frames go to R2 through the P0 upload ticket with the new kind `capture_frame`. `complete` makes one scene and one `pano_stitch_v3` job for each waypoint, in one transaction with the credit reserve.
- **Intake.** `from-upload` (single) and `from-uploads` (batch) read the file header from R2 (GPano XMP, EXIF, size), refuse Insta360 raw files, mark partial panoramas, and queue `pano_preprocess`. That job levels the horizon, blurs faces, patches the nadir, writes a depth map and then runs the P0 derive code in the same job. So no public file of an uploaded or stitched scene exists before the privacy blur.
- **Models.** Depth (DA-2), pose (PanoVGGT), inpaint (LaMa) and privacy (EgoBlur) sit behind provider interfaces in `app/services/tour_media/providers/`. Each has a deterministic fake for tests and a slot class for the real model. The real models are NOT-RUN. OpenCV inpaint and a YuNet face detector (weights from a configured path) are the CPU fallbacks.
- **Assembly.** `generate_tour` gets a v2 branch (`options.assembly = "v2"`). It reads room types through `get_ai_provider` (Agnes), estimates positions through the pose provider, makes geometry hotspots, and writes an estimated plan model. Without poses, it falls back to the LLM doorway graph of `spatial.py`. AI geometry stays "estimated" until the owner confirms it through new position routes.

**Tech Stack:** Python 3.13 (3.12 for CI), FastAPI, SQLAlchemy 2.x async, Pydantic v2, PostgreSQL 15 (PostGIS, pgvector), OpenCV 5.0 headless (`cv2.detail`), NumPy 2.4, Pillow 12, boto3 (R2), pi-heif (HEIC decode, new). GPU worker (`workers/gpu/`, Python 3.13): unchanged except its README.

**Spec:** `360-tours/docs/design/2026-12-15-tours-v2-design.md`: WS1 M1.3–M1.5, WS2 items 1–3 and 5, WS3 "Link rule", WS5b item 1, design calls 13 and 16, "Verification → Stitch"; research Appendix E and F. The shared build brief (`…/tours-v2/brief-p1.md`) governs git, safety and gates. Base: the WS0 plan `docs/superpowers/plans/2026-12-16-tours-v2-ws0-foundations.md` and the replay-harness plan `docs/superpowers/plans/2026-12-15-capture-replay-harness.md`.

## Global Constraints

- **Branch and commits.** Work in place on `tours-v2`. No branch, worktree, stash, checkout, rebase, reset, amend, revert, cherry-pick, push, pull or fetch. Before each commit, check that `git config user.email` prints `saksham1991999@gmail.com`. If it does not, stop and report. Run `git add <new paths>` and then `git commit -m "<conventional msg>" -- <every path of the task>`. Never use `git add -A`, `git add .` or `git commit -a`. If `index.lock` blocks a commit, wait 5 s and retry, up to 10 times. Never delete `index.lock`.
- **Resume rule.** Before a task changes code, run `git log --oneline -20` and `git status --short`. If commits or files of the task exist, check them and continue from that state.
- **Paths.** Quote all paths. Repo: `/workspace/360ghar-backend`.
- **Migrations.** Only timestamps `20261217000000`–`20261217235959`. Additive only. Mirror every column, index and enum in the models. `ALTER TYPE … ADD VALUE` goes in its own file (see `20261024025000_market_sentiment_unknown_value.sql`). New PG enums use the `DO $$ … EXCEPTION WHEN duplicate_object` pattern. Keep `drift` green with no new allowlist line.
- **Enums.** Every new enum value goes in `app/models/enums.py`. Native PG enums use `db_enum(EnumCls, "pg_type_name")`. Schemas import these enums (`tests/contract/test_enum_parity.py`).
- **Python style.** Every new `.py` file starts with `from __future__ import annotations` (after a module docstring). Use `X | None`, `list[X]`, `zip(..., strict=True)` and `raise … from e`. Imports at the top, except the function-local imports that "Import order" names. Endpoints validate and delegate; services hold the logic. Keep new files under about 500 lines; split a file that grows past that.
- **Import order.** `app.services.tour_ai`, `app.services.tour_media`, `app.services.tour` and `app.services.capture` import their submodules eagerly (S9), and `tour_ai/handlers.py` imports the tour_media runners. A module that would import across these packages in a cycle uses a function-local import with a comment that names the cycle (as `derive.py:499-500` does for `app.services.tour`). Never use a module-level late import. `handlers.py` calls every runner through a wrapper that reads the module attribute at call time (as `handle_pano_derive` does), so a partly loaded module never breaks the registry. The fixed points: `stitch_v3.py` imports `sync_session_status` inside `run_pano_stitch_v3` (Task 5; `capture/completion.py` imports `stitch_v3.py` at the top); `intake_service.py` imports `app.services.tour` and `app.services.tour.locations` inside its functions (Task 6); `tour_ai/assembly.py` imports `app.services.tour` and its submodules (`plan_models`, `positions`) inside its functions, as `tour_ai/background.py` does (Task 8). `app/services/tour/positions.py` may import `app.services.tour_ai.geometry_links` at the top (the `tour` → `tour_ai` direction already exists: `tour/tours.py` imports `tour_ai.jobs`). Tasks 3 and 5–8 run the import-order check in Step 4: `for m in <the new modules of the task> app.services.tour_ai.handlers; do uv run python -c "import $m" || exit 1; done` (each module first, in a fresh interpreter). `tests/unit/app/test_import_order.py` (Task 3, extended by Tasks 5–8) runs the same imports in subprocesses.
- **P0 pins.** Before Step 1, grep `tests/` for every symbol, route, enum value, payload key and response shape that the task changes (for example `rg -n "pano_stitch_v3|PlanSource|from-upload|_job_routes" tests/`). Add every file that pins the old behaviour to the task's Files and to its Step 4 test paths, and update it in the same commit. The files named in each task come from this check at planning time; the implementer repeats the check.
- **Error envelope.** `{"error": {"code", "message", "details"?}}`. Codes are UPPER_SNAKE. Raise `BaseAPIException` subclasses from `app/core/exceptions.py`. A job failure that a client must read starts its `error_message` (and `scenes.processing_error`) with a code and a colon, for example `INSTA360_EXPORT_REQUIRED: Export as 360 photo from the Insta360 app first`.
- **Agnes only.** Vision and text calls go through `get_ai_provider`. Tests mock the provider. Vision jobs read the web variant (`assets.web.url`, else `image_url`), never `assets.original` (design call 13).
- **No live external calls in tested code.** This covers R2, Cloudinary, Agnes, Modal, model weights and any download. Use `InMemoryObjectStore`, mocked Cloudinary, fake providers. R2 integration tests run against moto and skip when `TOURS_S3_TEST_ENDPOINT` is unset.
- **Capture mode.** It stays a client parameter (`capture_meta.capture_mode`, for example `arkit_main` or `motion_ultrawide`). The server never fills a default. Never record a default-mode decision. Never fill the M5 gate table.
- **A person confirms AI geometry.** AI never overwrites a position with `estimated=false`, a `manual` or `NULL` hotspot, or a `verified=true` plan model.
- **Model weights.** Never commit model weights or binaries over 1 MB. Test fixtures stay small; make images at test time where you can.
- **Gate script.** `G=/workspace/scratch/gates/backend_gates.sh`. Always prefix `GATES_DB=test_db_lane DRIFT_DB=drift_db_lane`. For `types`, also set `MYPY_CACHE_DIR` to a new folder under the scratch path (WS0 S4). Scratch files (logs, probes) go under `/workspace/scratch/logs/`, never inside the repo.
- **Per-task gates.** Each task runs, from the repo root:
  - `GATES_DB=test_db_lane DRIFT_DB=drift_db_lane "$G" tests <task test paths>`;
  - the same script with `lint`, then `types` (Python 3.12, mypy 1.20.2, zero errors), then `drift` when models or migrations change;
  - `uv run python scripts/validate_docs_contracts.py`;
  - `uv run ruff format --check <files you wrote>` (advisory; report a diff, do not reformat files you did not write).
- **R2 tests.** Prefix `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000` and pass `-rs`; check that the moto tests ran and did not skip.
- **Route-adding tasks.** In the same commit: update `tests/fixtures/openapi_path_baseline.json`; give every `/api/v1` JSON route a `response_model`; register each new endpoint module in `docs/repo-contract.json` → `documented_endpoint_modules` and mount it in `app/api/api_v1/api.py`; run `uv run python scripts/generate_openapi.py` and commit `docs/openapi.json`.
- **Service-adding tasks.** Register each new `app/services/**.py` file (not `__init__.py`) in `docs/repo-contract.json` → `documented_service_modules`. Never add a top-level key to that JSON.
- **New job types.** Each `AIJobType` needs an entry in `AI_RESULT_MODELS` and in `AIJobResultUnion` (`app/schemas/tour.py`), a cost in `JOB_CREDIT_COSTS`, the value list in `tests/unit/schemas/test_tour_contract.py`, and the AGENTS.md enum list.
- **Tests.** Use `uv run python -m pytest` (through the gate script), never `uv run pytest`. Every new test folder gets an empty `__init__.py`. Job tests use `registry_override` and `Worker.run_once`; import `app.services.tour_ai.handlers` first. Tests that need two real transactions use `committed_session_factory` (`tests/integration/tour_queue/conftest.py`).
- **Writing style.** Docs, comments and commit bodies use ASD-STE100 Simplified Technical English.

## Pinned data shapes and conventions (every task uses these)

### Coordinate conventions

- **Frame pose (wire).** Same as capture log v1 (`360-tours/docs/capture-log-v1.md`): `orientation_quat {w, x, y, z}` is a unit quaternion (tolerance 1e-3) of the camera-to-world rotation. Camera axes: +x right, +y up, looks along −z. World: gravity-aligned, +y up, yaw origin arbitrary. `position_m {x, y, z}` in metres or null. The server converts with `R_cv = C · R · C`, `C = diag(1, −1, −1)` (`capture_stitch/geometry.py`). Android `game_rotation_vector` poses use the same convention; the app converts.
- **Intrinsics.** `intrinsics {fx, fy, cx, cy}` in pixels of the uploaded image grid, and `resolution [width, height]` of that grid. The server decodes frames with `cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION`, so EXIF orientation never changes the grid. When the decoded size is `s ×` the resolution (same aspect within 0.5 %), the server scales K by `s`. Another aspect fails the job (`FRAME_GEOMETRY_MISMATCH`).
- **Panorama yaw.** Equirect column x ↔ `lon = ((x + 0.5)/W)·360° − 180°`; yaw 0 is the centre column; positive yaw turns right (capture_stitch conventions).
- **Plan frame (positions).** `position_m {x, y, z, estimated}` in metres, +y up, origin at the first scene. +z is the yaw-0 direction of the first scene, +x is its yaw +90° direction. Bearing `β` of a horizontal vector `(dx, dz)` is `atan2(dx, dz)` in degrees, clockwise seen from above (0 = +z, 90 = +x).
- **`scenes.heading_deg`.** The plan bearing (0 ≤ h < 360) of the scene's pano yaw 0. A point at plan bearing β shows at pano yaw `wrap180(β − h)`. The first scene of a capture has heading 0.
- **`tour_locations.heading_deg`.** The compass bearing (true north, clockwise, 0 ≤ h < 360) of plan +z. The compass bearing of a scene's yaw 0 is `(tour heading + scene heading) mod 360`. A capture sets it from the compass heading at capture start (the first frame looks along plan +z).
- **Plan model 2D.** `PlanModelData` points `[x, y]` are plan `[x, z]`. `north_deg = (360 − tour heading) mod 360` (plan bearing of true north), or null.

### Enums (`app/models/enums.py`)

| Enum | Change | Storage |
|---|---|---|
| `AIJobType` | add `pano_preprocess` (22 values) | `ai_jobs.job_type` VARCHAR(50), no CHECK |
| `PlanSource` | add `panoramas` | PG `plan_model_source` (`ALTER TYPE … ADD VALUE`, own file) |
| `TourLocationSource` (new) | `capture`, `exif`, `owner` | PG `tour_location_source` |
| `TourUploadKind` | add `capture_frame` (folder `frames`) | API only |
| `CaptureTrackingBackend` | add `coremotion`, `game_rotation_vector`, `synthetic` | JSON only (`frame_metadata`) |

### Schema P1

- `supabase/migrations/20261217000000_plan_model_source_panoramas.sql`: `ALTER TYPE plan_model_source ADD VALUE IF NOT EXISTS 'panoramas';` and nothing else.
- `supabase/migrations/20261217000100_tours_v2_p1_capture_and_location.sql`:
  - `capture_sessions` + `capture_meta JSONB NULL` (client mode, lens and pose source within the combined 7800-byte budget for capture metadata and device information), `processing JSONB NULL` (server data: stitch items and skipped waypoints), `created_tour BOOLEAN NOT NULL DEFAULT false` (the session made its tour);
  - `capture_frames` + `r2_key VARCHAR(500) NULL`;
  - new PG enum `tour_location_source` (`capture`, `exif`, `owner`);
  - `tour_locations` + `source tour_location_source NULL`, `accuracy_m DOUBLE PRECISION NULL`, `heading_accuracy_deg DOUBLE PRECISION NULL`.
- `20261217000200_tour_request_keys.sql` adds row-level security and owner-scoped retry receipts. The two earlier files shipped with P0.
- No unique index on `tour_locations.tour_id` (see D12). The service keeps one row per tour.

### Settings (`app/core/config.py`, documented in `.env.example`; none are secrets)

| Setting | Default | Use |
|---|---|---|
| `TOUR_STITCH_V3_WIDTH` | 8192 | Output width of `pano_stitch_v3` (a job payload `width` overrides it; tests use 1024) |
| `TOUR_STITCH_V3_MAX_FRAMES` | 64 | Frames per stitch |
| `TOUR_INPAINT_PROVIDER` | `opencv` | `opencv` or `lama` (slot) |
| `TOUR_DEPTH_PROVIDER` | `disabled` | `disabled`, `fake`, `da2` (slot) |
| `TOUR_POSE_PROVIDER` | `disabled` | `disabled`, `fake`, `panovggt` (slot) |
| `TOUR_PRIVACY_DETECTOR` | `cpu` | `cpu`, `egoblur` (slot), `fake`, `disabled` |
| `TOUR_FACE_DETECTOR_MODEL_PATH` | `""` | Path of the YuNet ONNX file for the CPU face detector. The worker image sets this to the checked YuNet file. A missing file stops a job that requires blur. |
| `TOUR_CAMERA_HEIGHT_M` | 1.5 | Camera height for depth scale |

### Job types

| Job type | Queue | Payload | Result model | Credits | Attempts / timeout |
|---|---|---|---|---|---|
| `pano_stitch_v3` | `cpu` (was `gpu`) | `StitchV3Payload` | `PanoStitchV3Result` | 5 (P0) | 2 / 1800 s |
| `pano_preprocess` (new) | `cpu` | `{scene_id, original_key, options: ScenePreprocessOptions, intake?: IntakeInfo, scene_updates?: SceneUpdates}` | `PanoPreprocessResult` | 0 (provisional) | 3 / 2400 s |
| `pano_derive` | `cpu` | P0 `{scene_id, original_key}` + optional `intake`, `scene_updates` | `PanoDeriveResult` (P0) | 0 | 3 / 1800 s |
| `generate_tour` | `cpu` | P0 + `options.assembly: "v1" \| "v2"` and the v2 options | `TourGenerationResult` + `assembly: TourAssemblyReport \| null` | 10 (P0) | 3 / 3600 s |

- `pano_stitch_v3` stays in the GPU contract files (`workers/gpu/contract/`, `app/services/compute/contract.py`), so the GPU worker can take it later. Only the registry entry in `handlers.py` and the result model change.
- One stitch and one preprocess or derive run at a time per worker process (module semaphores: `_STITCH_SLOT` in `stitch_v3.py`; `_DERIVE_SLOT` in `derive.py`, shared by `pano_derive` and `pano_preprocess`). Only the queue handlers (`run_pano_stitch_v3`, `run_pano_derive`, `run_pano_preprocess`) take a slot. Shared code (`derive_scene_from_image`, `capture_stitch.pipeline.stitch_v3`) never takes one: `asyncio.Semaphore` is not re-entrant, so a nested take deadlocks the job.
- **Scene failure rule.** A stitch, preprocess or derive failure (quality-gate failure, non-retryable error, or a retryable error on any attempt) writes its coded message (for example `STITCH_QUALITY_FAILED: …`, `FRAME_GEOMETRY_MISMATCH: …`) to `scenes.processing_error`, but only when the scene's `is_processed` is not true. The helper is the P0 `derive._record_failure`, renamed `record_scene_failure(scene_id, message)` and exported. A processed scene (for example a `replace` target) keeps its image, assets, provenance and `processing_error`. A success clears `processing_error` (`_write_scene`). `enqueue_stitch_v3` and `enqueue_preprocess` set the target scene's `processing_error` to NULL in the enqueue transaction, so a stale message never marks a new run as failed. A cancelled job writes nothing.

### Frame metadata v3 (`app/schemas/stitch_v3.py`, shared by capture frames and `SceneStitchRequest`)

- `FrameQuat {w, x, y, z}` (finite; the unit check runs where the stitch input is built).
- `FrameVec3 {x, y, z}`.
- `FrameIntrinsics {fx > 0, fy > 0, cx, cy}`.
- `FrameDistortion`: one of
  - `{model: "opencv", coeffs: [k1, k2, p1, p2, k3]}` (4, 5 or 8 numbers, OpenCV order; Android Camera2 `LENS_DISTORTION [κ1..κ5]` maps to `[κ1, κ2, κ4, κ5, κ3]`);
  - `{model: "lookup_table", center: {x, y}, table: [2..64 floats]}` (iOS `lensDistortionLookupTable` with `lensDistortionCenter` in the frame grid; magnification at evenly spaced radii from 0 to the largest centre-to-corner distance; distorted point `= c + (p − c)·(1 + m(|p − c| / r_max))`).
  - `null`: no undistortion (mode B uses corrected ultra-wide output).
- `FrameExposure {duration_s > 0, iso > 0, locked: bool, ev_bias?: float}`; `FrameWhiteBalance {gains_rgb: [3 floats > 0], locked: bool}`; `FrameTarget {index ≥ 0, yaw_deg, pitch_deg}`.
- `StitchV3FrameInput {key?: str, url?: str, orientation_quat: FrameQuat, position_m?: FrameVec3, intrinsics: FrameIntrinsics, resolution: [w, h], distortion?: FrameDistortion, exposure?: FrameExposure, tracking_quality?: "good"|"limited"|"unavailable"}`. Exactly one of `key` (R2 private key of this tour) and `url` (https on `ALLOWED_FRAME_HOSTS`).
- `ALLOWED_FRAME_HOSTS` moves from `app/schemas/tour.py` to `app/schemas/tour_assets.py` (Task 1). `tour.py` imports it from there and keeps the name, so `from app.schemas.tour import ALLOWED_FRAME_HOSTS` (`app/services/content/property_summary.py`) still works. `stitch_v3.py` and `tour_pipeline.py` import it from `tour_assets.py`. Reason: `tour.py` imports both modules, so they cannot import `tour.py` (D20).
- `STITCH_V3_MAX_FRAMES = 64` (`app/schemas/stitch_v3.py`) is the hard cap of every v3 frame list. `TOUR_STITCH_V3_MAX_FRAMES` (default 64) must be ≤ this cap (config validator); the services check the setting.
- `StitchV3Payload {scene_id, tour_id, frames: [2..STITCH_V3_MAX_FRAMES StitchV3FrameInput], capture_meta: dict (≤ 8 KB), capture_session_id?: str, room_id?: str, waypoint_id?: str, width?: 512..16384}`.
- `CaptureFrameMetadata` (existing, strict) gains: `exposure`, `white_balance`, `timestamp_s ≥ 0`, `target`, `compass_heading_deg [0, 360)`. `CaptureCameraInfo` gains `distortion`. `CapturePose.orientation_quat`, `position_m`, `CaptureCameraInfo.intrinsics` and `resolution` keep their P0 types; `complete` validates them.
- `SceneFrameMetadata` (stitch route) gains every `StitchV3FrameInput` field (all optional) plus `tracking_backend`; `url` becomes optional (the host check skips `None`). `SceneStitchRequest.frame_urls` becomes optional; new optional `capture_mode` (1..32 chars, `^[A-Za-z0-9_-]+$`) and `pose_source: CaptureTrackingBackend`. `frames` gets `max_length=STITCH_V3_MAX_FRAMES` (was 32).
- `SceneStitchRequest` model validator (D19). A request is **v3** when `frames` is set and every frame has `orientation_quat`, `intrinsics` and `resolution`. v3: 2..`STITCH_V3_MAX_FRAMES` frames; each frame has exactly one of `url` and `key`; `frame_urls` is optional and ignored. **Legacy** (any other request): `frame_urls` is required (2..32, the P0 field rules); `frames`, when set, has 2..32 entries; each legacy frame needs `url` and must not send `key` (422). So `test_rejects_more_than_32_frames` (33 `frame_urls`) stays 422.
- The legacy route path stores each frame as `f.model_dump(include=LEGACY_FRAME_KEYS)` with `LEGACY_FRAME_KEYS = {"url", "yaw", "pitch", "roll", "target_index", "low_quality"}` (`scenes.py`, was `f.model_dump()`). The stored `payload["frames"]` keeps the P0 shape, with no null v3 keys (`tests/api/test_scene_stitch_endpoint.py::test_accepts_frame_metadata_and_camera_profile`). `tour_ai/stitch.py` reads these keys with `.get(…, default)`, so the P0 defaults stay as they were.

### Scene JSON additions (`app/schemas/tour_assets.py`)

- `PanoCoverage {yaw_min_deg ∈ [−180, 180), yaw_max_deg ∈ (−180, 540), pitch_min_deg ∈ [−90, 90), pitch_max_deg ∈ (−90, 90], estimated: bool}`. `yaw_max_deg > yaw_min_deg`; a span over the ±180° seam has `yaw_max_deg > 180`. `PublicSceneAssets.coverage: PanoCoverage | None` (null = full sphere). Clients build PSV `panoData` from it and the image size.
- `assets.depth_url`: 16-bit grey PNG, equirect 1024×512, millimetres, 0 = unknown, in metres scaled so the floor under the camera is at `TOUR_CAMERA_HEIGHT_M` when the provider is not metric.
- `assets.fill_mask_url`: 8-bit grey PNG, same size as the VR texture's 1/4 width (2048×1024 for 8192), 255 = filled pixel.
- `capture_meta` keys (owner only, at most 16 KB): `method` (`phone_stitch_v3` | `upload`), `capture_mode` (client), `pose_source` (client `tracking_backend`), `device`, `capture_session_id`, `room_id`, `waypoint_id`, `quality` (stitch), `intake {kind: full|partial, source: gpano|aspect, gpano?: {...}, camera?: {make, model}, filename?}`, `covered_yaw_deg [min, max]`, `covered_pitch_deg [min, max]`, `compass_heading_deg`, `preprocess {level, privacy, nadir, depth}`.

### Stitch quality block (`StitchV3Quality`, schema `tours360.stitch-quality/1`)

`{schema, width, height, frames, frames_used, components: [sizes, largest first], main_component_fraction, isolated: [frame index], pairs_kept, pairs_rejected, pose_correction_deg: {mean, max}, seam_residual_px_at_8192: {mean, p95}, overlap_diff_gray, coverage (0..1, before the nadir fill), nadir_fill_fraction, inpaint: "opencv"|"lama"|"none", flags: [str], problems: [str], passed: bool, timings_s: {fetch, align, compose, fill, encode}}`.

- `flags` vocabulary: `isolated_frames` (isolated not empty), `low_main_component` (< 0.8), `high_seam_residual` (mean > 6 px, provisional), `coverage_below_98`, `nadir_filled`, `inpaint_fallback`, `tracking_limited` (a frame with `tracking_quality ≠ good`).
- The gate fails (`passed = false`) when `main_component_fraction < 0.5` (checked by the pure pipeline), or when `panorama.validate_equirect(pano, coverage_after_fill × 100)` reports a problem (checked by the job handler, because `app/services/capture_stitch/` must not import `app.services.tour_ai`, see D17). The handler adds the P0 problems to `problems` and sets the final `passed`. Thresholds other than the P0 gate are provisional.
- `PanoStitchV3Result {scene_id, passed, quality, original_key|None, width|None, height|None, fill_mask_url|None, next_job_id|None, next_job_type|None}`. Clients follow `next_job_id` to know when the scene is ready.

### Intake classification (`app/services/tour_media/intake.py`)

| Input | Result |
|---|---|
| File name ends with `.insp` or `.insv` (any upload kind) | 422 `INSTA360_EXPORT_REQUIRED` |
| Pixels look like dual fisheye (two discs, dark corners) | job fails `INSTA360_EXPORT_REQUIRED:` (and 422 at `from-upload` when the probe already sees it) |
| GPano with `FullPanoWidthPixels` etc. | full when the crop is the full image (within 1 %), else partial with exact coverage (`estimated=false`) |
| No GPano, `|w/h − 2| ≤ 0.02` | full |
| No GPano, `w/h > 2.02` | partial: `pitch span = 65°` centred on 0, `yaw span = min(360, w/h × 65)` centred on 0, `estimated=true` (`PARTIAL_ASSUMED_VFOV_DEG = 65`, provisional) |
| No GPano, `w/h < 1.98` | 422 / job `NOT_A_PANORAMA` |

- An Insta360 export with GPano `ProjectionType=equirectangular` is accepted; EXIF `Make` alone never rejects a file.
- Partial originals: up to 16384×8192 pixels in total area; a long side over 16384 is scaled down before derive. A partial scene gets no tiles, a padded 2:1 VR texture (black outside the coverage) and `assets.coverage`. Level, nadir and depth do not run on a partial scene.
- HEIC/HEIF: decoded with `pi-heif` (registered once as a Pillow opener). `pano_original` accepts `image/heic` and `image/heif`.
- EXIF GPS (`image_processing.extract_exif`) goes to `scene_metadata.gps` and, when the tour has no location, to `tour_locations` with `source=exif`. GPano `PoseHeadingDegrees` goes to `capture_meta.compass_heading_deg` only.
- `extract_exif` returns `gps: {}` today (S12): on Pillow 12.2, `getexif().items()` gives `GPSInfo` as an IFD offset (`int`), so `_parse_gps_info` fails. Task 6 reads the GPS IFD with `getexif().get_ifd(0x8825)` at both call sites (`extract_exif` and `get_image_info`) and passes that dict to `_parse_gps_info`.

### Preprocess (`ScenePreprocessOptions`, `PanoPreprocessResult`)

- Options: `{level: bool = true, blur: bool = true, nadir: "none"|"inpaint"|"logo" = "none", nadir_radius_deg: 5..45 = 20, nadir_logo_url: https URL on ALLOWED_FRAME_HOSTS | null (required for "logo"), depth: bool = true}`. When every step is off, `from-upload` queues `pano_derive` instead.
- Order: decode → classify → level → blur → nadir → depth → derive core (in the same job, same revision folder).
- `level`: GPano `PosePitchDegrees`/`PoseRollDegrees` when present; else the vertical-line estimator. Apply when the tilt is 0.3°–15° and (GPano, or confidence ≥ 0.6). Result `{applied, source: gpano|lines|none, pitch_deg, roll_deg, confidence}`.
- `privacy`: `{detector, faces: {status: blurred|none_found|not_run, count}, plates: {status, count}, reason?}`. The CPU detector finds faces with YuNet only when `TOUR_FACE_DETECTOR_MODEL_PATH` is set; a missing required detector stops delivery before any public write. Use a CPU plate detector on the same views by default. `blur=false` gives `not_run` with reason `disabled by owner`. The result never says `blurred` when no detector ran.
- `nadir`: `{mode, applied, radius_deg, fill_fraction}`; writes `assets.fill_mask_url`.
- `depth`: `{status: written|not_run, reason?}`; writes `assets.depth_url`.
- `PanoPreprocessResult {scene_id, kind: full|partial, level|None, privacy, nadir|None, depth|None, derive: PanoDeriveResult}`.

### Provider interfaces (`app/services/tour_media/providers/`)

- `base.py`: `class ProviderUnavailableError(Exception)`; each provider module has `get_x_provider()` (from settings) and `set_x_provider(p | None)` for tests.
- `inpaint.py`: `InpaintProvider(Protocol) {name; inpaint(image_bgr, mask_u8) -> image_bgr}`; `OpenCvInpaintProvider` (`cv2.inpaint`, TELEA, radius 5); `LamaInpaintProvider` (slot: raises `ProviderUnavailableError`). A caller that gets the error falls back to OpenCV and adds the `inpaint_fallback` flag.
- `depth.py`: `DepthProvider(Protocol) {name; estimate(equirect_bgr) -> DepthResult(depth_m: float32 H×W, metric: bool)}`; `FakeDepthProvider` (analytic depth of a box room around the camera: half sizes 2.0 × 1.5 m, floor 1.5 m below, ceiling 1.3 m above; metric); `Da2DepthProvider` (slot).
- `pose.py`: `PoseProvider(Protocol) {name; estimate(inputs: list[PosePanoInput]) -> PoseEstimate | None}`; `PosePanoInput {scene_id, image_bgr (1024×512), depth_m | None}`; `PoseEstimate {method, positions: {scene_id: (x, y, z)} (any scale, +y up), headings_deg: {scene_id: plan bearing of yaw 0}, camera_height: {scene_id: float} | None (pose units), confidence}`; `FakePoseProvider(layout | None, scale = 0.37)`; `PanoVggtPoseProvider` (slot).
- `privacy.py`: `PrivacyDetector(Protocol) {name; detect(image_bgr) -> list[Detection(kind: face|plate, box: (x, y, w, h), score)]}`; `CpuPrivacyDetector(model_path)` (YuNet through `cv2.FaceDetectorYN`, score ≥ 0.7 for faces, and an OpenCV plate detector); `FakePrivacyDetector(boxes)`; `EgoBlurDetector` (slot). The preprocess code runs the detector on 6 cube faces and 8 horizon views (90° FOV, 1024 px) and maps boxes back to the equirect.

### Location rules (`app/services/tour/locations.py`)

- One row per tour. Every writer first locks the tour row (`SELECT … FOR UPDATE`), then reads the oldest row of the tour (`ORDER BY created_at, id`), then updates it or inserts one.
- `source=owner` (PATCH): writes the sent fields (a null clears), sets `source=owner`.
- `source=capture` or `exif`: inserts when no row exists. When a row with `source=owner` exists, changes nothing. Otherwise, fills only the fields that are null ("store once at capture start").
- Owner response `TourLocation {latitude, longitude, altitude_m (elevation), accuracy_m, heading_deg, heading_accuracy_deg, source, address, city, state, country, postal_code, updated_at}`. Public `PublicTourLocation {latitude, longitude, heading_deg}`, only when latitude and longitude are set.

### Capture session flow (`app/services/capture/`)

1. `POST /capture-sessions`: new optional `tour_id`, `property_id`, `capture_meta {capture_mode?, lens?, pose_source?, extra?}`, `location {latitude, longitude, altitude_m?, accuracy_m?, heading_deg?, heading_accuracy_deg?}`.
   - `tour_id` given: it must be the caller's live tour (404 `TOUR_NOT_FOUND`).
   - No `tour_id`: the server adds a draft tour in the same transaction (title = session title, `source_mode=capture`, private, `property_id` after `ensure_property_link_allowed`) and sets `created_tour=true`.
   - `location` goes to `record_location(source=capture)`.
2. Frames: the client gets a ticket from `POST /tours/{tour_id}/uploads` with `kind=capture_frame` (`image/jpeg`, at most 50 MiB, folder `frames`), PUTs the file, then calls `POST /capture-sessions/{id}/frames` with `r2_key`. Exactly one of `media_file_id`, `image_url`, `r2_key`. This rule is a **service** check, as in P0: none or more than one source gives **400** (`BadRequestException`), so `tests/api/test_capture_endpoints.py::test_frame_requires_url_or_media_id` stays as it is (D21). The key must be a `capture_frame` key of the session's tour (404 `UPLOAD_NOT_FOUND`) and exist (409 `UPLOAD_NOT_IN_STORAGE`). Stored `frame_metadata` keeps the P0 dump (`exclude_none=True`), so the P0 defaults `capture_mode=multi_yaw` and `pose.tracking_backend=imu_pdr` stay in it; `complete` never copies them (item 6).
3. `POST /capture-sessions/{id}/complete` (body optional: `{replace: [{room_id, waypoint_id, scene_id}] ≤ 200}`). The checks run in this order (D22):
   1. lock the session row (`FOR UPDATE`); when `processing` is already set, return the session as it is (idempotent; no new job; before the status check);
   2. status not in `capturing | review | uploading`: 400 (P0); no frames: 400 (P0);
   3. group frames by `(room_id, waypoint_id)`; a group is stitchable when it has 2..`TOUR_STITCH_V3_MAX_FRAMES` frames and each frame has a source (`r2_key`, or the URL of `image_url` / `media_file_id` on an allowed host), a unit `orientation_quat`, `intrinsics {fx, fy, cx, cy}` and `resolution`; other groups go to `skipped` with the first reason that applies, in this order: `too_few_frames`, `too_many_frames`, `missing_source`, `missing_pose`, `missing_intrinsics`;
   4. no stitchable group: 400 `CAPTURE_NOT_STITCHABLE` with `details.skipped`; the session does not change;
   5. R2 not configured: 503 `R2_NOT_CONFIGURED` (after the 400 checks, so a request that can never stitch always gets 400);
   6. the session has no tour (`tour_id` NULL: a session made before P1): add the draft tour with the same helper as create (title = session title, `source_mode=capture`, private, no property) and set `created_tour=true`, in this transaction (D23);
   7. per group: the scene is the `replace` target (must be in the tour, else 404 `SCENE_NOT_FOUND`) or a new scene (`image_url=""`, `is_processed=false`, `processing_error=NULL`, `provenance=phone_stitch`, `room_key=room_id[:64]`, `title=room_label`, last `order_index`);
   8. `enqueue_stitch_v3(…, commit=False)` per group, then set `status=processing`, `progress=0`, `processing={items, skipped, started_at}` and commit once. Too few credits: 402 `QUOTA_EXCEEDED`, everything rolls back (no job, no scene, no draft tour, session unchanged).
4. Status: `sync_session_status` runs at the end of each stitch job and on every session read. When every item job is final: `ready` if one or more completed, else `failed` (`error_message="All stitch jobs failed"`). `progress` is the mean job progress. Response items carry `status` and `next_job_id`.
5. Cancel (any status that P0 lets cancel: `draft`, `capturing`, `review`, `uploading`, `processing`; D24):
   1. cancel the open item jobs and their open chained jobs (`next_job_id` of a completed stitch: `pano_preprocess` or `pano_derive`) with `cancel_ai_job` (credits refund). It commits or rolls back per job and so releases row locks; it runs first, before the session lock. A chained job that is queued after this step finds no scene and fails non-retryable (P0 `_load_target`);
   2. lock the session row; delete the scenes of `processing.items` with `replaced=false` that are not processed (`is_processed` not true); set `status=cancelled`;
   3. when `created_tour` is true and the tour has no live scene left: `delete_tour` (soft delete; its `enqueue_job` queues `tour_media_purge`, which removes the R2 frames, and commits the cancel, the scene deletes and the tour delete together). Else commit. A session cancelled in `draft`…`uploading` after frame uploads so leaves no empty draft tour and no unpurged frames.
6. `capture_meta` of each scene: `method=phone_stitch_v3`; `capture_mode` and `pose_source` **only** from the session `capture_meta` (client values; absent when the client did not send them; never from the frames, whose stored metadata can hold the P0 defaults `multi_yaw` and `imu_pdr`; D25); `device` from `device_info`, `capture_session_id`, `room_id`, `waypoint_id`, `quality`. The frame of a waypoint with `compass_heading_deg` gives `capture_meta.compass_heading_deg`.

### Assembly v2 rules (`app/services/tour_ai/assembly.py`)

- **Input.** Ready scenes of the tour (`image_url != ""`) in `order_index` order. A scene is **processing** only when `image_url=""` and the scene has an open job (`pending` or `processing`) of type `pano_stitch_v3`, `pano_preprocess` or `pano_derive`. The open job is the only signal (D26): a job cancelled through `POST /ai/jobs/{id}/cancel`, or ended by timeout or lease recovery, writes no `processing_error`, and such a scene must not block. Every other scene with `image_url=""` never blocks assembly and goes to `skipped_scenes` with reason `failed` (it has a `processing_error`) or `not_ready` (it has none). No gap exists between jobs: each enqueue path commits the scene and its job together, and the stitch handler queues the next job before its own job ends. `POST /ai/tours/{id}/assemble` gives 409 `SCENES_PROCESSING` (`details.scene_ids`) when a scene is processing, unless `skip_processing_scenes=true`; 409 `SCENE_NOT_READY` when no scene is ready.
- **Room type and title.** `SCENE_ANALYSIS_PROMPT` per scene on the web variant. Writes `scene_metadata.room_type`; the title when the scene has none (or `generate_titles=false` skips it); `room_key` when empty (`room_type`, then `room_type_2`, … unique in the tour).
- **Positions.** `PoseProvider.estimate` on 1024×512 copies (and stored depth maps). Scale: `TOUR_CAMERA_HEIGHT_M / median(camera_height)` when the provider gives camera heights (`scale_source=pose_depth`), else 1 (`scale_source=assumed`). Anchor: with ≥ 2 confirmed positions, fit a 2D similarity (Umeyama, rotation about +y, scale, translation) from estimated to confirmed; with 1, translate only; with 0, the first ready scene is the origin with heading 0. Write `position_m {x, y, z, estimated: true}` and `heading_deg` only to scenes without a confirmed position.
- **Hotspots.** Links: the minimum spanning tree of the horizontal distances, plus every pair under 8 m, at most 4 links per scene. A link A→B gets yaw `wrap180(atan2(dx, dz) − h_A)` and pitch `−atan2(camera height, horizontal distance)`, `type=navigation`, `auto_source=geometry`, title = target title, both directions. With `replace_ai_hotspots`, first delete the tour's `geometry` and `llm` navigation hotspots; never touch `manual` or `NULL`; skip a pair that already has a `manual` or `NULL` link.
- **Fallback.** No pose estimate (provider disabled, unavailable, or `None`): run `_apply_spatial_navigation` (LLM doorway graph of `spatial.py`, `auto_source=llm`). Report `hotspots.source=llm`.
- **Plan.** With positions and depth maps: per scene, 72 yaw bins; wall distance = median of `depth·cos(pitch)` for pitch in [−5°, 5°]; points to plan `[x, z]`; `cv2.approxPolyDP` (0.1 m); one room per scene `{id: room_key, name: title, room_type, polygon, area_m2}`; walls and openings empty. Upsert floor 0 with `source=panoramas`, `verified=false`, unless the floor has a verified row or a row of another source (report `kept_verified` / `kept_other_source`).
- **Report** `TourAssemblyReport {version: 2, scenes, room_types: {scene_id: type}, positions: {status: estimated|not_run, method, scale_source, kept_confirmed: [ids]}, hotspots: {source: geometry|llm|none, created, removed}, plan_model: {status: written|kept_verified|kept_other_source|not_run, reason?}, skipped_scenes: [{scene_id, reason}]}`.

### New and changed routes (all under `/api/v1`; Bearer; a foreign or deleted tour gives 404)

| Method | Path | Access | Result |
|---|---|---|---|
| POST | `/capture-sessions` | Bearer | 201 `CaptureSessionResponse` (+ `capture_meta`, `processing`, `created_tour`; `tour_id` is always set) |
| POST | `/capture-sessions/{id}/frames` | Session owner | 201 `CaptureFrameResponse` (+ `r2_key`); 400 when not exactly one source (P0 rule) |
| POST | `/capture-sessions/{id}/complete` | Session owner | `CaptureSessionResponse` with `processing`; 400 `CAPTURE_NOT_STITCHABLE`, then 503 `R2_NOT_CONFIGURED`, 402 `QUOTA_EXCEEDED` |
| POST | `/capture-sessions/{id}/cancel` | Session owner | `CaptureSessionResponse`; also cancels stitch jobs, deletes unready session scenes and an empty created tour |
| POST | `/scenes/{scene_id}/stitch` | Owner | 202 `AIJobResponse`; v3 (2..64 frames) when every frame has pose, K and resolution; else legacy (`frame_urls` required, ≤ 32) |
| POST | `/tours/{tour_id}/scenes/from-upload` | Owner | 202 `SceneDeriveResponse`; job is `pano_preprocess` (or `pano_derive`) |
| POST | `/tours/{tour_id}/scenes/from-uploads` | Owner | 202 `SceneBatchDeriveResponse` (1..50 items, per-item errors) |
| POST | `/scenes/{scene_id}/preprocess` | Owner | 202 `AIJobResponse` (409 `SCENE_HAS_NO_ORIGINAL`) |
| GET, PATCH | `/tours/{tour_id}/location` | Owner | `TourLocationResponse {location: TourLocation \| null}` |
| PUT | `/tours/{tour_id}/scene-positions` | Owner | `ScenePositionsResponse` |
| POST | `/tours/{tour_id}/scene-positions/confirm` | Owner | `ScenePositionsResponse` |
| POST | `/ai/tours/{tour_id}/assemble` | Owner | 202 `AIJobResponse` (`generate_tour`, v2) |
| PUT | `/tours/{tour_id}/property` | Owner or admin | `TourPropertyLinkResponse {tour_id, property_id}` |

- Burst limits (`ai_limit`): `tours-capture:complete` 10/min, `tours-media:derive-batch` 10/min, `tours-media:preprocess` 30/min, `tours-ai:assemble` 3/min and 20/hour (same as `tours-ai:generate`).
- `GET /tours/{id}` (owner) and the public tour responses gain `location` (`TourLocation` for the owner, `PublicTourLocation` for others, or null).
- `/admin/tours/*`: every `user_id` query or path value must be 1..2147483647 (422 `VALIDATION_ERROR` in the envelope).

### Error codes (new)

`INSTA360_EXPORT_REQUIRED` (422; message "Export as 360 photo from the Insta360 app first"), `NOT_A_PANORAMA` (422), `CAPTURE_NOT_STITCHABLE` (400), `SCENES_PROCESSING` (409), `SCENE_HAS_NO_ORIGINAL` (409). Job message prefixes: `INSTA360_EXPORT_REQUIRED:`, `NOT_A_PANORAMA:`, `STITCH_QUALITY_FAILED:`, `FRAME_GEOMETRY_MISMATCH:`. Reused: `UPLOAD_NOT_FOUND`, `UPLOAD_NOT_IN_STORAGE`, `UPLOAD_TYPE_NOT_ALLOWED`, `UPLOAD_LIMIT_EXCEEDED`, `R2_NOT_CONFIGURED`, `QUOTA_EXCEEDED`, `SCENE_NOT_READY`, `PROPERTY_NOT_FOUND`, `PROPERTY_OWNERSHIP_REQUIRED`.

## Review Focus

1. **Outlier frames do not drift.** Frames with 5° pose error are isolated, keep their seed pose exactly, and `quality.flags` has `isolated_frames`. → Task 2 `test_five_degree_outliers_isolated_and_flagged`, Task 3 `test_outlier_frames_flagged_in_result`.
2. **A bad stitch never replaces a scene.** A gate failure keeps the old image and assets, ends the job `failed` with the quality block, and refunds the credits once. → Task 3 `test_quality_gate_failure_keeps_scene_and_refunds`.
3. **K matches the pixels.** EXIF orientation is ignored; a downscaled upload scales K; another aspect fails `FRAME_GEOMETRY_MISMATCH`. → Task 3.
4. **Complete twice, or at the same time.** One set of jobs only (session row lock). → Task 5 `test_complete_is_idempotent`, `test_parallel_complete_makes_one_job_set` (committed sessions).
5. **Credits for N waypoints are all or nothing.** → Task 5 `test_complete_reserves_credits_atomically_402`.
6. **The owner's location wins.** Capture and EXIF never overwrite it; two parallel writers make one row. → Task 4.
7. **Insta360 raw files** give a clear code; an Insta360 equirect export is accepted. → Task 6.
8. **Privacy before publication.** No public file of an uploaded or stitched scene exists before the blur step; no result says `blurred` without a detector. → Task 7 `test_stitch_chains_preprocess_with_blur_only`, `test_privacy_status_never_blurred_without_detector`, `test_from_upload_default_enqueues_preprocess`.
9. **AI geometry never overwrites a person's work** (confirmed positions, manual hotspots, verified plans). → Task 8.
10. **Vision never reads the original.** → Task 8 `test_vision_reads_web_variant_not_original`.
11. **Property link rule**, including the admin path. → Task 9.
12. **Admin INTEGER bounds** give 422 in the envelope, not 500. → Task 1.
13. **Only an open job blocks assembly.** A failed new scene shows its coded `processing_error`; a failed, cancelled or timed-out scene job never blocks `/assemble`. → Task 3 `test_gate_failure_on_new_scene_records_processing_error`, Task 8 `test_failed_new_scene_does_not_block_assemble`, `test_cancelled_job_scene_does_not_block_assemble`.
14. **No deadlock and no import cycle.** One preprocess job runs to the end through `Worker.run_once`; every new module imports first in a fresh interpreter. → Task 7 `test_preprocess_job_completes_through_worker`, `tests/unit/app/test_import_order.py`.
15. **P0 pins stay green.** The P0 tests that pin the changed behaviour are updated in the task that changes it, not found by the Task 10 full suite. → "P0 pins" constraint.

---

### Task 1: Schema, enums, result models and admin `user_id` bounds

**Files:**
- Create: `supabase/migrations/20261217000000_plan_model_source_panoramas.sql`, `supabase/migrations/20261217000100_tours_v2_p1_capture_and_location.sql`.
- Modify: `app/models/enums.py` (the enum table above); `app/models/capture.py` (`CaptureSession.capture_meta`, `processing`, `created_tour`; `CaptureFrame.r2_key`); `app/models/tours.py` (`TourLocation.source`, `accuracy_m`, `heading_accuracy_deg`).
- Modify: `app/services/tour_credits/costs.py` (`pano_preprocess: 0`); `app/services/r2/keys.py` (`UPLOAD_FOLDERS[capture_frame] = "frames"`); `app/services/tour_media/uploads.py` (`UPLOAD_RULES[capture_frame]`: `image/jpeg`, 50 MiB).
- Create: `app/schemas/tour_pipeline.py` with `PanoCoverage` (re-exported from `tour_assets.py`), `StitchV3Quality`, `PanoStitchV3Result`, `ScenePreprocessOptions`, `PreprocessLevel`, `PreprocessPrivacy`, `PreprocessNadir`, `PreprocessDepth`, `PanoPreprocessResult`, `TourAssemblyReport`. Move `PanoDeriveResult` from `tour.py` into this file (it needs only `TileLevel` from `tour_assets.py`) and re-export it from `tour.py`, so `from app.schemas.tour import PanoDeriveResult` still works. Of the `app.schemas` modules, this file imports only `tour_assets.py` (`TileLevel`, `PanoCoverage`, `ALLOWED_FRAME_HOSTS` for `ScenePreprocessOptions.nadir_logo_url`), so it has no cycle with `tour.py`.
- Modify: `app/schemas/tour_assets.py` (`PublicSceneAssets.coverage`; `ALLOWED_FRAME_HOSTS` moves here from `tour.py`, D20); `app/schemas/tour.py` (imports `ALLOWED_FRAME_HOSTS` from `tour_assets.py` and keeps the name for `app/services/content/property_summary.py`; `AI_RESULT_MODELS` and `AIJobResultUnion`: `pano_preprocess → PanoPreprocessResult`; `TourGenerationResult.assembly: TourAssemblyReport | None = None`). `pano_stitch_v3` keeps `GpuJobResult` until Task 3.
- `AIJobType.pano_preprocess` is appended as the last member (22 values).
- Modify: `app/core/constants/limits.py` (`PG_INT4_MAX = 2**31 - 1`); `app/api/api_v1/endpoints/tours_admin.py` (`user_id: int | None = Query(None, gt=0, le=PG_INT4_MAX)`; path `user_id: int = Path(..., gt=0, le=PG_INT4_MAX)` on `GET`/`PUT /entitlements/{user_id}` and `POST /credits/{user_id}/adjust`).
- Modify: `AGENTS.md` (AIJobType list: 22 values; new enums named).
- Modify (P0 pin): `tests/unit/models/test_tour_v2_models.py::test_new_enum_values`: `PlanSource` becomes `["image", "roomplan", "video", "panoramas"]`; `TourUploadKind` gains `"capture_frame"` (6 values); the `AIJobType` tail check becomes `_values(AIJobType)[-11:]` with `"pano_preprocess"` last.
- Test: `tests/unit/models/test_tour_v2_p1_models.py`, `tests/unit/models/test_tour_v2_models.py`, `tests/unit/schemas/test_tour_pipeline_schemas.py`, `tests/unit/schemas/test_tour_contract.py`, `tests/unit/services/test_tour_credits_costs.py`, `tests/api/test_tours_admin.py`.

**Interfaces:**
- Produces: the tables, columns and enums of "Schema P1"; the result and option models; `PG_INT4_MAX`.

- [x] **Step 1: Write the failing tests.**
  - `test_p1_enum_values` (exact lists of the changed enums); `test_capture_and_location_columns` (new columns, nullable and defaults).
  - `test_ai_job_type_enum_lists_the_written_types` lists 22 values; `test_pano_preprocess_costs_zero`; the updated `test_new_enum_values` (P0 pin, see Files).
  - `test_pano_coverage_rules` (span over the seam allowed, `yaw_max > yaw_min`, pitch order); `test_old_assets_without_coverage_validate`; `test_preprocess_options_logo_needs_url`; `test_preprocess_options_logo_url_host_allowlist`; `test_tour_generation_result_without_assembly_validates`; `test_allowed_frame_hosts_same_object_in_tour_and_tour_assets`.
  - In `tests/api/test_tours_admin.py`: `test_out_of_range_user_id_is_422` for `GET /admin/tours/jobs?user_id=9876543210`, `GET` and `PUT /admin/tours/entitlements/9876543210`, `POST /admin/tours/credits/9876543210/adjust`; each body is the envelope with code `VALIDATION_ERROR`.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/unit/models/test_tour_v2_p1_models.py tests/unit/models/test_tour_v2_models.py tests/unit/schemas/test_tour_pipeline_schemas.py tests/unit/schemas/test_tour_contract.py tests/unit/services/test_tour_credits_costs.py tests/api/test_tours_admin.py tests/contract/test_enum_parity.py`, then `lint`, `types`, `drift`. After `drift`, run `CONTRACT_DRIFT_DATABASE_URL=postgresql://test_user:test_password@localhost:55432/drift_db_lane uv run python -m pytest -q tests/contract`. Regenerate `docs/openapi.json`.
- [x] **Step 5: Commit.** `feat(tours-v2): add P1 schema, enums and result models; bound admin user_id`.

### Task 2: Stitch v3 pipeline (pure compute) and the inpaint provider

**Files:**
- Create: `app/services/capture_stitch/undistort.py`, `app/services/capture_stitch/pipeline.py`, `app/services/capture_stitch/nadir.py`.
- Do not change `app/services/capture_stitch/compose.py`. `ComposeResult.mask` already exists (uint8, H×W, 255 = covered; `test_compose.py:76`, `:99`). The pipeline uses `coverage_mask = result.mask > 0` (D31).
- Create: `app/services/tour_media/providers/__init__.py`, `base.py`, `inpaint.py`.
- Modify: `app/core/config.py` (`TOUR_STITCH_V3_WIDTH`, `TOUR_STITCH_V3_MAX_FRAMES`, `TOUR_INPAINT_PROVIDER`); `.env.example`; `docs/repo-contract.json`.
- Test: `tests/unit/services/capture_stitch/test_undistort.py`, `test_pipeline_v3.py`, `test_nadir.py`; `tests/unit/services/tour_media/providers/__init__.py`, `test_inpaint.py`.

**Interfaces:**
- Consumes: `align.align_frames`, `GATE_DEG`, `compose.compose_equirect`, `metrics.seam_residual_px`, `metrics.pose_correction_deg`, `geometry.*`, `synthetic.make_synthetic_capture`, `NoiseModel`, and the test helper `_pano.make_test_pano`.
- Produces:
  - `undistort.py`: `scale_intrinsics(k, from_wh, to_wh) -> np.ndarray` (raises `ValueError` when the aspect differs by more than 0.5 %); `undistort_image(image, k, *, model: Literal["opencv", "lookup_table"] | None, coeffs: Sequence[float] | None = None, center: tuple[float, float] | None = None, table: Sequence[float] | None = None) -> np.ndarray` (plain values, because the pydantic frame shapes come in Task 3; output keeps K and size; `model=None` returns the image; `opencv` → `cv2.initUndistortRectifyMap(k, coeffs, None, k, size, CV_32FC1)` + `remap`; `lookup_table` → a remap built from the table with linear interpolation).
  - `pipeline.py`: `FEATURE_LONG_SIDE = 1600`, `COMPOSE_FX_FACTOR = 1.25`, `MIN_MAIN_COMPONENT_FRACTION = 0.5`; `@dataclass StitchV3Frame(image, k, seed_cv, tracking_quality)`; `@dataclass StitchV3Output(pano, coverage_mask, fill_mask, quality: dict, alignment)`; `seed_from_capture_quat(q: Mapping[str, float]) -> np.ndarray` (CV rotation; raises `ValueError` when `abs(|q| − 1) > 1e-3`); `Inpainter = Callable[[np.ndarray, np.ndarray], np.ndarray]`; `stitch_v3(frames, *, width, inpaint: Inpainter | None, inpaint_name: str = "none", gate_deg=GATE_DEG) -> StitchV3Output`. The package keeps its rule: it imports only NumPy, OpenCV and the standard library (no `app.services.*`), so the job passes `provider.inpaint` as a plain callable.
    - Steps: undistort happens before this call (the job does it); feature copies with long side ≤ 1600 and scaled K → `align_frames` → compose copies scaled so `fx ≤ COMPOSE_FX_FACTOR · width / (2π)` (never upscaled) → `compose_equirect(..., width)` → `fill_nadir` (when `inpaint` is set) → quality block (see "Stitch quality block"; `seam_residual_px` at `ref_width=8192`; `coverage` is measured before the fill; here `passed` covers only the main-component check, the handler adds the P0 gate).
  - `nadir.py`: `nadir_face_maps(width, face_size) -> (map_x, map_y, inv)`; `fill_nadir(pano, coverage_mask, inpaint, *, face_size=None) -> NadirFill(pano, fill_mask, filled_fraction)`. Face size = width / 4. The mask is the uncovered pixels of the downward cube face (90° FOV). Only masked equirect pixels change.
  - `providers/inpaint.py`: see "Provider interfaces".

- [x] **Step 1: Write the failing tests.** Synthetic captures from `make_test_pano(2048)` with `PHONE_MAIN`, compose width 1024.
  - `test_two_degree_noise_recovers_within_half_degree`: `NoiseModel(jitter_deg=2.0, drift_deg=0.0)`; max rotation error over the main component (after `best_fit_rotation` to truth) < 0.5°; `quality.coverage ≥ 0.98`; `passed`.
  - `test_two_degree_noise_pixel_error_below_limit` (design "Verification → Stitch": pixel error against the source panorama). Same capture, `inpaint=None`. Resample the source `make_test_pano(2048)` into the stitch's gauge: `G = best_fit_rotation(truth, rotations)` over the main component; for each output pixel, ray `d` (`equirect_lonlat`, `lonlat_to_rays`) → `G·d` → source lon/lat → `cv2.remap` (linear, wrap). Mean absolute error (0–255, mean over BGR) over the pixels with `coverage_mask` true in rows 10–90 % must be ≤ `PIXEL_MAE_LIMIT = 12.0` (provisional, D30). Record the measured values for seeds 7, 11 and 23 in Surprises. A planning probe with `align_frames` + `compose_equirect` at width 1024 gave 8.78–8.99 (truth-pose compose: 7.60), max main-component error 0.048–0.050° and coverage ≥ 0.9999 (S13).
  - `test_five_degree_outliers_isolated_and_flagged`: `outliers=(3, 12)`, `outlier_deg=5.0`; `{3, 12} ⊆ quality.isolated`; their rotations equal their seeds; `"isolated_frames" in quality.flags`.
  - `test_low_main_component_fails_gate`: most frames replaced by flat grey → `passed is False`, `problems` names the main component.
  - `test_seed_from_capture_quat_matches_geometry` (identity, yaw 90°, non-unit raises).
  - `test_undistort_opencv_model_restores_pinhole` and `test_undistort_lookup_table_restores_pinhole`: distort a pinhole render with a known model, undistort, mean absolute error < 3 (0–255) in the central 80 %.
  - `test_scale_intrinsics_and_aspect_mismatch`.
  - `test_fill_nadir_only_touches_masked_pixels`, `test_fill_mask_marks_filled_pixels`, `test_no_hole_no_fill`.
  - `test_opencv_inpaint_fills_hole`, `test_lama_slot_unavailable`, `test_get_inpaint_provider_from_settings`.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.** Do not change `align.py` behaviour. Keep `BundleAdjusterReproj` with fixed intrinsics; do not switch to `BundleAdjusterRay`, which the lane goal names, because Ray refines the focal length whatever the mask says (D1).
- [x] **Step 4: Run the gates.** `tests tests/unit/services/capture_stitch tests/unit/services/tour_media/providers`, then `lint`, `types`. Record the test times of `test_pipeline_v3.py` in Surprises.
- [x] **Step 5: Commit.** `feat(capture-stitch): add stitch v3 pipeline with undistortion, quality block and nadir fill`.

### Task 3: `pano_stitch_v3` job on the CPU queue and the v3 stitch route

**Files:**
- Create: `app/schemas/stitch_v3.py` (frame shapes, `STITCH_V3_MAX_FRAMES` and `StitchV3Payload`, see "Frame metadata v3"; imports `ALLOWED_FRAME_HOSTS` from `tour_assets.py`, never `tour.py`).
- Modify: `app/schemas/tour.py` (`SceneFrameMetadata` v3 fields; `SceneStitchRequest.frame_urls` optional, `frames` `max_length=STITCH_V3_MAX_FRAMES`, `capture_mode`, `pose_source`, the v3/legacy model validator of "Frame metadata v3"; `AI_RESULT_MODELS` and union: `pano_stitch_v3 → PanoStitchV3Result`; remove it from `GPU_RESULT_JOB_TYPES`).
- Create: `app/services/tour_media/stitch_v3.py`:
  - `async enqueue_stitch_v3(db, *, user_id, tour: Tour, scene_id, frames: list[StitchV3FrameInput], capture_meta, capture_session_id=None, room_id=None, waypoint_id=None, commit=True) -> AIJob` (calls `get_object_store()` first, then `ensure_tour_storage_prefix`; sets the scene's `processing_error` to NULL in the same transaction);
  - `async run_pano_stitch_v3(ctx) -> dict | None` (handler; the only code that takes `_STITCH_SLOT`);
  - `async request_scene_stitch_v3(db, *, user_id, scene, body: SceneStitchRequest) -> AIJob`.
- Modify: `app/services/tour_ai/handlers.py` (remove `pano_stitch_v3` from its GPU tuple; register a CPU `JobSpec` with `max_attempts=2`, `timeout_s=1800`; the handler is a wrapper `handle_pano_stitch_v3(ctx)` that calls `media_stitch_v3.run_pano_stitch_v3(ctx)` at call time, as `handle_pano_derive` does); `app/services/tour_media/derive.py` (payload `scene_updates {provenance?, capture_meta?, heading_deg?, assets?: {fill_mask_url?, depth_url?, coverage?}}`, written in `_write_scene` with the assets; `capture_meta` merges key by key and must stay ≤ 16 KB; rename `_record_failure` to `record_scene_failure` and export it, "Scene failure rule"); `app/api/api_v1/endpoints/scenes.py` (v3 when the request is v3; else the legacy path, which stores `f.model_dump(include=LEGACY_FRAME_KEYS)`); `workers/gpu/README.md` (`pano_stitch_v3` runs on the CPU queue in P1; the contract keeps it).
- Modify: `docs/repo-contract.json` (`documented_service_modules` += `tour_media/stitch_v3.py`; `validate_docs_contracts.py` compares the list with the files exactly, and `docs/contribution-contract.md` needs the entry in the same change).
- Modify P0 tests that assume `pano_stitch_v3` is a GPU-queue type (use `depth` instead). Do not change `tests/unit/services/compute/test_contract.py` (the contract list stays).
- Modify (P0 pin): `tests/api/test_scene_stitch_endpoint.py` only if a test fails for a reason other than the planned rules; the planned rules keep every P0 test in it green (`test_accepts_frame_metadata_and_camera_profile`, `test_rejects_more_than_32_frames`, the host and single-frame checks). The file is in the gate.
- Create: `tests/unit/app/test_import_order.py` (parametrized; each module imported first in a subprocess `python -c "import <m>"`; Task 3 lists `app.schemas.stitch_v3`, `app.schemas.tour_pipeline`, `app.services.tour_media.stitch_v3`, `app.services.capture_stitch.pipeline`, `app.services.tour_ai.handlers`; Tasks 5–8 add theirs).
- Test: `tests/unit/schemas/test_stitch_v3_schemas.py`, `tests/unit/services/tour_media/_capture.py` (helper: a synthetic capture → frames in an `InMemoryObjectStore` + `StitchV3FrameInput` list), `tests/unit/services/tour_media/test_stitch_v3_job.py`, `tests/api/test_scene_stitch_v3.py`, `tests/unit/services/tour_media/test_pano_derive.py`, `tests/unit/app/test_import_order.py`.

**Interfaces:**
- Handler steps:
  1. Validate the payload (`StitchV3Payload`; a bad payload is `NonRetryableJobError`). Load the scene and its live tour (else non-retryable).
  2. Fetch frames: `key` → `store.get_bytes(private, key, max_bytes=50 MiB)` (key must be under this tour's prefix); `url` → `_download_image_bytes`. Decode with `IMREAD_IGNORE_ORIENTATION`, scale K (see "Intrinsics"), undistort.
  3. Under `_STITCH_SLOT` (taken by this handler only): `stitch_v3(..., width=payload.width or TOUR_STITCH_V3_WIDTH, inpaint=provider.inpaint, inpaint_name=provider.name)` in a thread (a `ProviderUnavailableError` from the LaMa slot falls back to OpenCV with the flag `inpaint_fallback`). Then run `panorama.validate_equirect(pano, coverage_after_fill × 100)`, add its problems to `quality.problems`, and set the final `passed`.
  4. Gate failed: `update_job_status(failed, error_message="STITCH_QUALITY_FAILED: …", result=PanoStitchV3Result(passed=False, …))`, `record_scene_failure(scene_id, "STITCH_QUALITY_FAILED: …")`, commit, sync the capture session, return `None`. The image, assets and provenance of the scene do not change. A scene that is not processed (a new capture scene) gets the coded `processing_error` (Scene failure rule), so it shows as failed and never blocks assembly.
  5. Gate passed: encode JPEG q92; `put_bytes(private, upload_key(prefix, pano_original, uuid4().hex, "jpg"))`; fill mask PNG to `{scene_public_base(prefix, scene_id, rev)}/fill_mask.png` (public, immutable cache); queue `pano_derive` (Task 7 changes this to `pano_preprocess`) with `scene_updates {provenance: phone_stitch, capture_meta (+ quality), assets.fill_mask_url}`; return `PanoStitchV3Result(passed=True, next_job_id, next_job_type)`.
  6. Every other failure follows `run_pano_derive`: `NonRetryableJobError` (for example `FRAME_GEOMETRY_MISMATCH: …`, a key of another tour) and each retryable error call `record_scene_failure` with the coded message, then raise; `AIJobCancelledError` raises and writes nothing.
  7. When the payload has `capture_session_id`, call `sync_session_status` (a no-op stub here; Task 5 fills it, with a function-local import, see "Import order").

- [x] **Step 1: Write the failing tests.**
  - Schemas: `test_legacy_stitch_request_still_valid`, `test_v3_frame_requires_url_or_key`, `test_v3_frame_url_host_allowlist`, `test_distortion_models`, `test_stitch_request_needs_frame_urls_or_frames`, `test_legacy_request_without_frame_urls_422` (frames without full pose and no `frame_urls`), `test_legacy_frame_with_key_422`, `test_v3_request_accepts_64_frames_legacy_caps_32`.
  - Route dump: `test_legacy_frames_stored_without_v3_keys` (stored `payload["frames"]` has only `LEGACY_FRAME_KEYS`).
  - Job (width 1024, in-memory store, Cloudinary mocked): `test_job_writes_original_and_enqueues_derive` (original under `originals/`, derive payload has `scene_updates`, result `passed`); `test_outlier_frames_flagged_in_result`; `test_quality_gate_failure_keeps_scene_and_refunds` (a processed scene: `image_url`, `assets`, `provenance` and `processing_error` unchanged, job `failed` with `STITCH_QUALITY_FAILED:`, exactly one refund row); `test_gate_failure_on_new_scene_records_processing_error` (`image_url=""`, `is_processed=false` scene: `processing_error` starts with `STITCH_QUALITY_FAILED:`); `test_enqueue_clears_processing_error`; `test_downscaled_frame_rescales_k`; `test_frame_aspect_mismatch_fails_nonretryable` (new scene gets `FRAME_GEOMETRY_MISMATCH:`); `test_exif_orientation_ignored` (a frame with EXIF orientation 6 decodes in its stored grid); `test_key_of_other_tour_fails_nonretryable`; `test_stitch_v3_spec_is_cpu`.
  - Route: `test_v3_request_enqueues_pano_stitch_v3_and_reserves_5`, `test_legacy_request_enqueues_panorama_stitch`, `test_v3_without_r2_is_503`, `test_foreign_scene_404`.
  - Derive: `test_scene_updates_written_with_assets` (provenance, merged capture_meta, fill mask URL), `test_capture_meta_over_16kb_fails_nonretryable`.
  - Import order: `tests/unit/app/test_import_order.py` with the Task 3 modules.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/unit/schemas/test_stitch_v3_schemas.py tests/unit/services/tour_media tests/unit/services/tour_ai tests/unit/services/compute tests/api/test_scene_stitch_v3.py tests/api/test_scene_stitch_endpoint.py tests/api/test_tour_round2_api.py tests/integration/tour_queue tests/unit/app`, then `lint`, `types`, the import-order check (Global Constraints) for `app.schemas.stitch_v3 app.services.tour_media.stitch_v3`. Run `cd workers/gpu && uv run --python 3.13 python -m pytest -q` (64 passed). Regenerate OpenAPI.
- [x] **Step 5: Commit.** `feat(tour-media): run pano_stitch_v3 on the CPU queue with a quality gate and nadir fill`.

### Task 4: Map anchor (tour location and north)

**Files:**
- Create: `app/services/tour/locations.py`, `app/schemas/tour_geo.py` (`CaptureLocation`, `TourLocation`, `PublicTourLocation`, `TourLocationPatch`, `TourLocationResponse`), `app/api/api_v1/endpoints/tour_geo.py` (router mounted at `/tours`).
- Modify: `app/schemas/tour.py` (`TourWithScenes.location: TourLocation | None = None`, `PublicTourWithScenes.location: PublicTourLocation | None = None`); `app/services/tour/tours.py` (`tour_detail_view` and `public_tour_view` take the location; every caller of `public_tour_view` passes it); `app/api/api_v1/api.py`; `docs/repo-contract.json`; `tests/fixtures/openapi_path_baseline.json`.
- Test: `tests/unit/services/tour/__init__.py` (if missing), `tests/unit/services/tour/test_locations.py`, `tests/integration/tour_queue/test_location_concurrency.py`, `tests/api/test_tour_location.py`.

**Interfaces:**
- `async record_location(db, tour_id, *, source: TourLocationSource, latitude=None, longitude=None, altitude_m=None, accuracy_m=None, heading_deg=None, heading_accuracy_deg=None) -> TourLocation | None` (no commit; rules in "Location rules").
- `async get_tour_location(db, tour_id, user_id) -> TourLocation | None`; `async patch_tour_location(db, tour_id, user_id, data) -> TourLocation` (commits); `async public_location(db, tour_id) -> PublicTourLocation | None`.
- `TourLocationPatch` (PatchModel): `latitude` and `longitude` are sent together or not at all (422); `heading_deg` 0 ≤ x < 360; `accuracy_m` and `heading_accuracy_deg` ≥ 0; text fields with the model lengths.

- [x] **Step 1: Write the failing tests.**
  - Service: `test_capture_inserts_once`, `test_exif_fills_only_missing_fields`, `test_owner_patch_wins_over_later_capture_and_exif`, `test_oldest_row_is_used_when_duplicates_exist`.
  - Concurrency (committed sessions): `test_two_parallel_writers_make_one_row`.
  - API: `test_owner_get_and_patch`, `test_patch_creates_row_with_source_owner`, `test_foreign_tour_404`, `test_heading_out_of_range_422`, `test_latitude_without_longitude_422`, `test_public_tour_exposes_location_and_heading`, `test_public_tour_without_location_is_null`, `test_owner_tour_detail_has_full_location`.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/unit/services/tour/test_locations.py tests/integration/tour_queue/test_location_concurrency.py tests/api/test_tour_location.py tests/api/test_tour_v2_fields.py tests/api/test_public_tour_moderation.py tests/unit/app/test_app_composition.py`, then `lint`, `types`. Baseline; OpenAPI.
- [x] **Step 5: Commit.** `feat(tours-v2): add the tour map anchor with owner north correction`.

### Task 5: Capture sessions to scenes (M1.4) and Android pose data (M1.5 backend)

**Files:**
- Modify: `app/schemas/capture.py` (create: `tour_id`, `property_id`, `capture_meta: CaptureSessionMeta`, `location: CaptureLocation`; frame: `r2_key` (≤ 500) and the "exactly one source" rule; `CaptureFrameMetadata` and `CaptureCameraInfo` additions; `CaptureSessionComplete`; responses: `capture_meta`, `processing: CaptureProcessing | None`, `created_tour`, frame `r2_key`).
- Modify: `app/services/capture/sessions.py` (create, add_frame, cancel); create `app/services/capture/completion.py` (`complete_session`, `sync_session_status`, `build_stitch_frames`; imports `stitch_v3.py` at the top); `app/services/capture/__init__.py`.
- Modify: `app/api/api_v1/endpoints/capture.py` (complete body optional; `ai_limit("tours-capture:complete", per_minute=10)`; docs of the routes); `app/services/tour_media/stitch_v3.py` (call `sync_session_status` through a function-local `from app.services.capture.completion import sync_session_status` inside `run_pano_stitch_v3`, with the comment "Imported here: capture.completion imports this module").
- Modify: `docs/capture-sessions.md` (the P1 flow); `docs/repo-contract.json`; `tests/fixtures/openapi_path_baseline.json` only if a path changes (none expected).
- Modify (P0 pins): `tests/api/test_capture_endpoints.py::test_complete_and_cancel_session`: the complete of a session with one unposed `image_url` frame (`cdn.example.com`) now gives 400 `CAPTURE_NOT_STITCHABLE` with `details.skipped == [{"room_id": "r1", "waypoint_id": "w1", "reason": "too_few_frames"}]` (was 200 `ready`/100); the session stays `capturing`; the cancel part also checks that the session's created tour is deleted. `test_frame_requires_url_or_media_id` stays 400 (service rule, D21). `tests/api/test_tour_ai_limits_and_credits.py`: add `test_capture_complete_has_ai_limit` (the capture router's `POST /{session_id}/complete` has one `AILimit` named `tours-capture:complete` with `{60: 10}`; `CaptureSessionResponse` is not added to `JOB_RESPONSE_MODELS`, because create also returns it).
- Modify: `tests/unit/app/test_import_order.py` (+ `app.services.capture.completion`).
- Test: `tests/api/test_capture_sessions_v3.py`, `tests/integration/tour_queue/test_capture_complete_concurrency.py`, `tests/e2e/test_capture_to_scene.py`, `tests/api/test_capture_endpoints.py`, `tests/api/test_tour_ai_limits_and_credits.py`.

**Interfaces:**
- Consumes: Task 3 `enqueue_stitch_v3(commit=False)`, Task 4 `record_location`, P0 `require_stored_upload`, `parse_upload_key`, `ensure_property_link_allowed`, `cancel_ai_job`, `delete_tour`.
- `build_stitch_frames(frames: list[CaptureFrame], media_urls: dict[str, str]) -> tuple[list[StitchV3FrameInput] | None, str | None]` (input or skip reason).
- `async complete_session(db, session_id, user_id, body: CaptureSessionComplete | None) -> dict` (rules in "Capture session flow").
- `async sync_session_status(db, session: CaptureSession) -> bool` (changed or not; the caller commits).

- [x] **Step 1: Write the failing tests.**
  - Create: `test_create_makes_capture_tour`, `test_create_with_tour_id_checks_owner`, `test_create_with_property_applies_link_rule` (403 for another owner's property), `test_create_records_location_once`.
  - Frames: `test_frame_with_r2_key`, `test_frame_needs_exactly_one_source` (none or two sources: 400, as in P0), `test_frame_r2_key_of_other_tour_404`, `test_frame_r2_key_missing_object_409`, `test_old_media_file_frames_still_register`, `test_android_tracking_backend_and_opencv_distortion_accepted`, `test_unknown_metadata_key_still_422`.
  - Complete: `test_complete_enqueues_one_job_per_waypoint` (scenes `provenance=phone_stitch`, `is_processed=false`, `room_key`; session `capture_meta.capture_mode` and `pose_source` copied), `test_capture_meta_ignores_frame_defaults` (frames omit `capture_mode` and `tracking_backend`, the session sends no `capture_meta`: the scene `capture_meta` has no `capture_mode` and no `pose_source` key), `test_complete_is_idempotent`, `test_complete_reserves_credits_atomically_402` (balance for 1 of 2 jobs: 402, no job, no scene, session unchanged), `test_complete_replace_target_scene` (no new scene; old image stays until derive), `test_complete_skips_waypoints_without_pose`, `test_complete_nothing_stitchable_400` (with no object store set: 400, not 503), `test_complete_without_r2_503` (stitchable `image_url` frames on `res.cloudinary.com`, no object store), `test_complete_pre_p1_session_without_tour_makes_draft_tour` (a session row with `tour_id` NULL and stitchable frames: a draft tour, `created_tour=true`, one job; a 402 leaves no tour).
  - Status and cancel: `test_status_ready_after_jobs_complete`, `test_status_failed_when_all_jobs_fail`, `test_cancel_processing_cancels_jobs_and_deletes_created_tour` (also cancels an open chained `pano_preprocess` job), `test_cancel_capturing_after_frame_uploads_deletes_created_tour` (a `tour_media_purge` job is queued), `test_cancel_draft_deletes_created_tour`, `test_cancel_keeps_tour_that_has_other_scenes`, `test_cancel_keeps_given_tour` (`created_tour=false`).
  - Concurrency: `test_parallel_complete_makes_one_job_set`.
  - End to end (`Worker.run_once`, in-memory store, Cloudinary mocked, width 1024): `test_capture_to_scene_end_to_end` (session → frames → complete → stitch → derive; the scene is ready; `capture_meta.method`, `pose_source` (from the session), `quality`; session `ready`).
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/api/test_capture_sessions_v3.py tests/integration/tour_queue tests/e2e/test_capture_to_scene.py tests/api/test_capture_endpoints.py tests/api/test_capture_terminal_states.py tests/api/test_tour_round2_api.py tests/api/test_tour_contract_api.py tests/api/test_tour_pass_b_api.py tests/api/test_tour_ai_limits_and_credits.py tests/unit/test_capture_schemas.py tests/unit/app`, then `lint`, `types`, the import-order check for `app.services.capture.completion app.services.tour_media.stitch_v3`. OpenAPI.
- [x] **Step 5: Commit.** `feat(capture): turn capture sessions into stitched scenes through R2 and pano_stitch_v3`.

### Task 6: 360-photo intake (WS2 step 1)

**Files:**
- Modify: `pyproject.toml`, `uv.lock` (add `pi-heif`; first read its PyPI page and the upstream licence files, and record the version and licences in the Decision Log, see D4).
- Modify: `app/services/r2/service.py` (`ObjectStore.get_range(bucket, key, *, start, length) -> bytes`; S3 `Range` header in `asyncio.to_thread`), `app/services/r2/memory.py`.
- Create: `app/services/tour_media/intake.py` (pure: `find_xmp`, `parse_gpano`, `GPanoInfo`, `HeaderProbe`, `probe_header(head, filename)`, `classify_panorama(width, height, gpano, *, filename) -> IntakeInfo`, `IntakeError(code, message)`, `looks_dual_fisheye(image_rgb_small) -> bool`, `PARTIAL_ASSUMED_VFOV_DEG = 65`, `PROBE_BYTES = 262144`).
- Create: `app/services/tour_media/intake_service.py` (moves `create_scene_from_upload` out of `derive.py`; adds the probe and `create_scenes_from_uploads`). `derive.py` does **not** re-export the name: drop it from `derive.__all__` (D27). Every import of `app.services.tour` and `app.services.tour.locations` in `intake_service.py` is function-local, with the comment of `derive.py:499-500` ("app.services.tour imports tour_ai, which imports tour_media").
- Modify (callers of the moved function): `app/api/api_v1/endpoints/tours.py` (`from app.services.tour_media import intake_service`; `intake_service.create_scene_from_upload`); `tests/integration/tour_queue/test_pano_derive_worker.py` (imports `intake_service` for `create_scene_from_upload`; the job and result checks stay `pano_derive` in this task).
- Modify: `app/services/image_processing.py` (`extract_exif` and `get_image_info`: read GPS with `getexif().get_ifd(0x8825)` and pass that dict to `_parse_gps_info`; S12). The intake probe uses `extract_exif` on the 256 KiB head.
- Modify: `app/services/tour_media/derive.py` (HEIF format `image/heic`; payload `intake`; partial path: no `check_equirect`, padded VR, no tiles, `assets.coverage`); `app/services/tour_media/tiles.py` (`make_partial_vr_texture(img, coverage) -> (bytes, w, h)`); `app/services/tour_media/uploads.py` (`pano_original` + `image/heic`, `image/heif`; `.insp`/`.insv` file names give 422 `INSTA360_EXPORT_REQUIRED` for every kind).
- Modify (P0 pins): `tests/api/test_tour_uploads.py::test_upload_rejects_heic_original` is replaced by `test_ticket_accepts_heic_pano` (when D4 refuses HEIC, the P0 test stays and `test_ticket_accepts_heic_pano` is not written). `tests/api/test_tour_ai_limits_and_credits.py`: add `"tour_intake": tour_intake_endpoints.router` to `ROUTERS`, `SceneBatchDeriveResponse` to `JOB_RESPONSE_MODELS`, and `("tour_intake", "/{tour_id}/scenes/from-uploads"): ("tours-media:derive-batch", {60: 10})` to `EXPECTED_LIMITS`.
- Modify: `tests/unit/app/test_import_order.py` (+ `app.services.tour_media.intake`, `app.services.tour_media.intake_service`).
- Create: `app/schemas/tour_intake.py` (`SceneBatchFromUpload {items: 1..50 SceneFromUpload}`, `SceneBatchItem {index, original_key, scene, job, error: {code, message} | None}`, `SceneBatchDeriveResponse`).
- Create: `app/api/api_v1/endpoints/tour_intake.py` (`POST /tours/{tour_id}/scenes/from-uploads`, mounted at `/tours`); modify `app/api/api_v1/endpoints/tours.py` (`from-upload` calls the moved service; 422 responses documented).
- Create: `tests/fixtures/intake/pano_64x32.heic` (made once with macOS `sips -s format heic`, a few KB; note the command in the test module docstring).
- Modify: `docs/repo-contract.json`, `tests/fixtures/openapi_path_baseline.json`.
- Test: `tests/unit/services/tour_media/test_intake.py`, `tests/unit/services/r2/test_memory_store.py`, `tests/integration/r2/test_s3_object_store.py`, `tests/unit/services/tour_media/test_pano_derive.py`, `tests/api/test_scene_intake.py`, `tests/api/test_tour_uploads.py`, `tests/unit/services/test_image_processing_exif.py`.

**Interfaces:**
- `from-upload` (single and per batch item): after `require_stored_upload`, read `PROBE_BYTES` with `get_range`; `probe_header` → `IntakeError` gives 422 (single) or the item error (batch); EXIF GPS → `scene_metadata.gps` and `record_location(source=exif)`; GPano → `capture_meta.intake`, `covered_*`, `compass_heading_deg`; the derive payload gets `intake {kind, coverage}`. Every item of a batch is its own transaction; a batch item error does not stop the others.
- The job decodes the full file and runs `classify_panorama` and `looks_dual_fisheye` again (authoritative; the probe may not know the size of a HEIC file).

- [x] **Step 1: Write the failing tests.** Make JPEG fixtures at test time with Pillow (`xmp=` and EXIF GPS writing; if a Pillow writer is missing, build the APP1 segments by hand in the helper).
  - Pure: `test_parse_gpano_attribute_and_element_forms`, `test_classify_full_2_to_1`, `test_classify_partial_from_gpano_crop`, `test_classify_wide_without_gpano_is_partial_estimated`, `test_classify_4_3_photo_not_a_panorama`, `test_insp_and_insv_names_rejected`, `test_dual_fisheye_detected`, `test_equirect_not_dual_fisheye`, `test_insta360_export_with_gpano_accepted`, `test_probe_reads_exif_gps` (on the first 256 KiB of the file).
  - EXIF: `test_extract_exif_reads_gps_written_by_pillow` (write GPS with `Image.Exif()` and IFD `0x8825`: N 28°36′, E 77°12′ → 28.6, 77.2 within 1e-6; S and W give negative values), `test_get_image_info_reads_gps`, `test_extract_exif_without_gps_is_empty`.
  - Store: `test_get_range` (memory) and moto `test_get_range_returns_requested_bytes`.
  - Derive: `test_heic_original_derives`, `test_partial_pano_has_coverage_padded_vr_and_no_tiles`, `test_dual_fisheye_job_fails_with_code` (job and `processing_error` start with `INSTA360_EXPORT_REQUIRED:`).
  - API: `test_from_upload_dual_fisheye_probe_422`, `test_from_upload_not_panorama_422`, `test_from_upload_records_exif_location_without_overwriting_owner`, `test_from_upload_partial_meta`, `test_batch_creates_scene_per_item_with_item_errors`, `test_batch_more_than_50_items_422`, `test_ticket_rejects_insp_name`, `test_ticket_accepts_heic_pano`, `test_ticket_accepts_capture_frame_jpeg_only`; the updated limits test (`from-uploads` limit).
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 … tests -rs tests/unit/services/tour_media tests/unit/services/r2 tests/unit/services/test_image_processing_exif.py tests/integration/r2 tests/integration/tour_queue tests/api/test_scene_intake.py tests/api/test_tour_uploads.py tests/api/test_scene_from_upload.py tests/api/test_tour_ai_limits_and_credits.py tests/unit/app`, then `lint`, `types`, the import-order check for `app.services.tour_media.intake app.services.tour_media.intake_service app.services.tour_media.derive`. Baseline; OpenAPI.
- [x] **Step 5: Commit.** `feat(tour-media): add 360-photo intake with GPano, partial panoramas, HEIC and Insta360 checks`.

### Task 7: Per-scene preprocess job (WS2 step 2)

**Files:**
- Create: `app/services/tour_media/providers/depth.py`, `app/services/tour_media/providers/privacy.py`.
- Create: `app/services/tour_media/preprocess_ops.py` (pure: `estimate_tilt(img) -> TiltEstimate`, `rotate_equirect(img, pitch_deg, roll_deg)`, `detect_on_equirect(img, detector) -> list[EquirectDetection]`, `blur_detections(img, detections)` (wrap-aware), `nadir_patch(img, *, mode, radius_deg, logo, inpaint) -> (img, mask)`, `depth_to_png16(depth_m) -> bytes`, `png16_to_depth(data) -> np.ndarray`, `floor_height_from_depth(depth_m) -> float | None`).
- Create: `app/services/tour_media/preprocess.py` (`run_pano_preprocess(ctx)`, `async enqueue_preprocess(db, *, user_id, scene, original_key, options, intake=None, scene_updates=None, commit=True)`).
- Modify tests whose expected defaults change here: `tests/api/test_scene_from_upload.py` and `tests/api/test_scene_intake.py` (`from-upload` now queues `pano_preprocess`), `tests/unit/services/tour_media/test_stitch_v3_job.py` (`test_job_writes_original_and_enqueues_derive` becomes `…_enqueues_preprocess`), `tests/e2e/test_capture_to_scene.py` (the chain is stitch → preprocess).
- Modify (P0 pins): `tests/integration/tour_queue/test_pano_derive_worker.py`: the two P0 tests send `SceneFromUpload.preprocess` with every step off (`{level: false, blur: false, nadir: "none", depth: false}`), so they still queue and check `pano_derive` (`tile_count == 8`, 9 public keys, the non-equirect failure); add `test_worker_preprocesses_then_derives_by_default` (default options: job type `pano_preprocess`, `result["derive"]["tile_count"] == 8`, the 9 derive public keys exist). `tests/api/test_tour_ai_limits_and_credits.py`: add `("scenes", "/{scene_id}/preprocess"): ("tours-media:preprocess", {60: 30})` to `EXPECTED_LIMITS`.
- Modify: `app/services/tour_media/derive.py` (export the derive core `derive_scene_from_image(ctx, *, scene_id, original: AssetOriginal, image, intake, scene_updates) -> PanoDeriveResult`, used by both handlers; it never takes `_DERIVE_SLOT`: `run_pano_derive` and `run_pano_preprocess` take it once, at the top of the handler); `app/services/tour_ai/handlers.py` (register `pano_preprocess`, CPU, 3 attempts, 2400 s, through a call-time wrapper); `app/services/tour_media/intake_service.py` (options default on; queue `pano_preprocess`, or `pano_derive` when every step is off); `app/services/tour_media/stitch_v3.py` (queue `pano_preprocess` with `{level: false, blur: true, nadir: "none", depth: true}` and the same `scene_updates`, D10); `app/api/api_v1/endpoints/scenes.py` (`POST /scenes/{scene_id}/preprocess`, body `ScenePreprocessOptions`, `ai_limit("tours-media:preprocess", per_minute=30)`); `app/schemas/tour.py` (`SceneFromUpload.preprocess: ScenePreprocessOptions | None`).
- Modify: `tests/unit/app/test_import_order.py` (+ `app.services.tour_media.preprocess`, `app.services.tour_media.preprocess_ops`).
- Modify: `app/core/config.py` (`TOUR_DEPTH_PROVIDER`, `TOUR_PRIVACY_DETECTOR`, `TOUR_FACE_DETECTOR_MODEL_PATH`, `TOUR_CAMERA_HEIGHT_M`); `.env.example`; `docs/repo-contract.json`; `tests/fixtures/openapi_path_baseline.json`.
- Test: `tests/unit/services/tour_media/_room.py` (helper: ray-cast a box room equirect with vertical stripes and a known tilt), `tests/unit/services/tour_media/test_preprocess_ops.py`, `tests/unit/services/tour_media/providers/test_depth_privacy.py`, `tests/unit/services/tour_media/test_preprocess_job.py`, `tests/api/test_scene_preprocess.py`.

**Interfaces:**
- Handler: take `_DERIVE_SLOT` once (the handler is the only code that takes it) → read the original (≤ 200 MiB) → decode (HEIC too) → classify → steps (see "Preprocess") → depth PNG to `{base}/depth.png` and fill mask to `{base}/fill_mask.png` (public, immutable) → `derive_scene_from_image(...)` (no slot inside) with `scene_updates` that add `capture_meta.preprocess`, `assets.depth_url`, `assets.fill_mask_url`, `assets.coverage` → `PanoPreprocessResult`. An unavailable depth provider gives `not_run` with a reason. Use the CPU fallback for both faces and plates. If detection is required and the fallback cannot run, stop before writing the image. Never commit weights.
- Failures follow the Scene failure rule: `NonRetryableJobError` (`INSTA360_EXPORT_REQUIRED: …`, `NOT_A_PANORAMA: …`) and every retryable error call `record_scene_failure` with the coded message, so a new scene that fails never stays "processing". `enqueue_preprocess` sets the scene's `processing_error` to NULL in its transaction.
- Re-run route: the scene must be the caller's and have `assets.original.key` (else 409 `SCENE_HAS_NO_ORIGINAL`); a scene of a deleted tour is 404.

- [x] **Step 1: Write the failing tests.**
  - Ops: `test_tilt_estimate_recovers_known_tilt` (box room, pitch 4°, roll −3°, error < 0.5°), `test_rotate_equirect_round_trip`, `test_blur_changes_only_detected_regions`, `test_blur_box_across_dateline`, `test_nadir_inpaint_mask_radius`, `test_nadir_logo_patch`, `test_depth_png_round_trip_mm`, `test_floor_height_from_fake_depth` (1.5 ± 0.02 m).
  - Providers: `test_fake_depth_box_room`, `test_da2_slot_unavailable`, `test_cpu_detector_with_default_settings`, `test_yunet_adapter_maps_boxes` (`cv2.FaceDetectorYN.create` mocked), `test_egoblur_slot_unavailable`.
  - Job: `test_preprocess_then_derive_in_one_job` (scene ready, one revision folder), `test_preprocess_job_completes_through_worker` (one `pano_preprocess` job through `Worker.run_once` inside `asyncio.wait_for(…, timeout=120)`: the job ends `completed`; a nested slot take would hang and fail the timeout), `test_privacy_status_never_blurred_without_detector`, `test_fake_detector_blurs_and_counts`, `test_depth_url_written_with_fake_provider`, `test_partial_skips_level_nadir_depth`, `test_gpano_pose_used_for_level`, `test_stitch_chains_preprocess_with_blur_only`, `test_failed_preprocess_records_coded_processing_error` (new scene, dual fisheye: `processing_error` starts with `INSTA360_EXPORT_REQUIRED:`).
  - API: `test_from_upload_default_enqueues_preprocess`, `test_from_upload_all_steps_off_enqueues_derive`, `test_batch_items_enqueue_preprocess`, `test_rerun_preprocess_route_owner_only`, `test_rerun_without_r2_original_409`; the updated limits test (`preprocess` limit).
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/unit/services/tour_media tests/api/test_scene_preprocess.py tests/api/test_scene_intake.py tests/api/test_scene_from_upload.py tests/api/test_tour_ai_limits_and_credits.py tests/integration/tour_queue tests/e2e/test_capture_to_scene.py tests/unit/app`, then `lint`, `types`, the import-order check for `app.services.tour_media.preprocess app.services.tour_media.preprocess_ops app.services.tour_media.intake_service`. Baseline; OpenAPI.
- [x] **Step 5: Commit.** `feat(tour-media): add the per-scene preprocess job (level, privacy blur, nadir, depth)`.

### Task 8: Tour assembly v2 and the position routes (WS2 step 3)

**Files:**
- Create: `app/services/tour_media/providers/pose.py`; `app/services/tour_ai/geometry_links.py` (`link_pairs(positions, *, max_links=4, near_m=8.0)`, `hotspot_yaw_pitch(p_from, heading_from, p_to, camera_height) -> (yaw, pitch)`, `umeyama_2d(src, dst) -> (scale, rot_deg, t)`, `room_polygon_from_depth(depth_m, position, heading_deg) -> list[[x, y]]`); `app/services/tour_ai/assembly.py` (`async run_assembly_v2(db, tour, provider, options, progress) -> TourAssemblyReport`; pure helpers separate from DB writes, so the evaluation script can call them); `app/services/tour/positions.py` (`put_scene_positions`, `confirm_scene_positions`, `recompute_geometry_hotspots`).
- Modify: `app/services/tour_ai/background.py` (`_run_tour_generation`: `options.assembly == "v2"` → `run_assembly_v2`; `generate_tour` stores `assembly`); `app/services/tour_ai/helpers.py` (`vision_image_url(scene) -> str`; every vision runner uses it); `app/services/tour/plan_models.py` (`upsert_estimated_plan_model(db, tour_id, plan) -> str`); `app/services/r2/keys.py` (`public_key_from_url(url, base_url) -> str | None`).
- Modify: `app/schemas/tour.py` (`TourGenerationRequest.assembly: Literal["v1", "v2"] = "v1"`; `TourAssembleRequest {generate_titles=True, generate_descriptions=False, language?, positions=True, hotspots=True, plan=True, replace_ai_hotspots=True, skip_processing_scenes=False}`); `app/schemas/tour_geo.py` (`ScenePositionItem {scene_id, x, y, z (|v| ≤ 1000), heading_deg?, floor_index?}`, `ScenePositionsPut {items: 1..200, recompute_hotspots=True}`, `ScenePositionsConfirm {scene_ids: list | None}`, `ScenePositionsResponse {items: [{scene_id, position_m, heading_deg, floor_index}]}`).
- Modify: `app/api/api_v1/endpoints/ai.py` (`POST /ai/tours/{tour_id}/assemble`, `ai_limit("tours-ai:assemble", per_minute=3, per_hour=20)`); `app/api/api_v1/endpoints/tour_geo.py` (`PUT /tours/{tour_id}/scene-positions`, `POST /tours/{tour_id}/scene-positions/confirm`); `app/core/config.py` (`TOUR_POSE_PROVIDER`); `.env.example`; `docs/repo-contract.json`; `tests/fixtures/openapi_path_baseline.json`.
- Modify (P0 pin): `tests/api/test_tour_ai_limits_and_credits.py`: add `("ai", "/tours/{tour_id}/assemble"): ("tours-ai:assemble", {60: 3, 3600: 20})` to `EXPECTED_LIMITS` (every POST of the ai router except job cancel counts as a job route).
- Modify: `tests/unit/app/test_import_order.py` (+ `app.services.tour_ai.assembly`, `app.services.tour_ai.geometry_links`, `app.services.tour.positions`, `app.services.tour_media.providers.pose`).
- Test: `tests/unit/services/tour_ai/test_geometry_links.py`, `tests/unit/services/tour_ai/test_assembly_v2.py`, `tests/api/test_tour_assemble.py`, `tests/api/test_scene_positions.py`, `tests/api/test_tour_ai_limits_and_credits.py`.

**Interfaces:**
- Rules in "Assembly v2 rules". Depth maps come from `assets.depth_url` through the object store (public bucket key from `public_key_from_url`); a scene without one has no room polygon.
- Position routes: every `scene_id` must be a scene of the tour (404 `SCENE_NOT_FOUND`, nothing written). A written position has `estimated=false`. `recompute_hotspots` moves only `auto_source=geometry` hotspots whose source or target moved.

- [x] **Step 1: Write the failing tests.**
  - Geometry: `test_yaw_pitch_from_positions_and_heading` (four compass cases), `test_links_mst_plus_near_connected_and_capped`, `test_umeyama_aligns_to_confirmed`, `test_room_polygon_from_box_depth_area` (within 5 % of 12 m²).
  - Assembly (provider mocked, fake pose and depth): `test_assembly_writes_room_types_positions_hotspots_plan`, `test_positions_scaled_by_camera_height`, `test_confirmed_positions_kept_and_used_as_anchor`, `test_pose_unavailable_falls_back_to_llm_graph`, `test_manual_and_legacy_hotspots_untouched`, `test_verified_plan_not_overwritten`, `test_vision_reads_web_variant_not_original` (no R2 read of `assets.original`), `test_report_shape`.
  - API: `test_assemble_enqueues_generate_tour_v2_and_charges_10`, `test_assemble_409_when_scenes_processing`, `test_assemble_skip_processing_flag`, `test_assemble_no_ready_scene_409`, `test_generate_accepts_assembly_v2`, `test_failed_new_scene_does_not_block_assemble` (one ready scene and one scene with `image_url=""`, `processing_error="STITCH_QUALITY_FAILED: …"` and no open job: 202; the report lists it in `skipped_scenes` with reason `failed`), `test_cancelled_job_scene_does_not_block_assemble` (`image_url=""`, no `processing_error`, its only job `cancelled`: 202, reason `not_ready`), `test_scene_with_open_job_and_stale_error_is_processing` (409 `SCENES_PROCESSING`). `test_assemble_409_when_scenes_processing` uses a scene with an open `pano_preprocess` job.
  - Positions: `test_put_positions_confirms`, `test_confirm_all_estimated`, `test_scene_of_other_tour_404_and_nothing_written`, `test_geometry_hotspots_recomputed`, `test_manual_hotspots_not_recomputed`.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/unit/services/tour_ai tests/api/test_tour_assemble.py tests/api/test_scene_positions.py tests/api/test_tour_ai_limits_and_credits.py tests/api/test_tour_round1_api.py tests/api/test_tour_round2_api.py tests/api/test_tour_worlds.py tests/unit/app`, then `lint`, `types`, the import-order check for `app.services.tour_ai.assembly app.services.tour.positions app.services.tour_media.providers.pose`. Baseline; OpenAPI.
- [x] **Step 5: Commit.** `feat(tour-ai): add tour assembly v2 with estimated positions, geometry hotspots and plan`.

### Task 9: Property link route and the evaluation harness (WS2 step 5)

**Files:**
- Create: `app/services/tour/property_link.py` (`async set_tour_property(db, tour_id, *, caller_id, is_admin, property_id: int | None) -> Tour`).
- Modify: `app/schemas/tour_geo.py` (`TourPropertyLinkPut {property_id: int (1..2^63−1) | None}`, `TourPropertyLinkResponse {tour_id, property_id}`); `app/api/api_v1/endpoints/tour_geo.py` (`PUT /tours/{tour_id}/property`).
- Create: `app/services/tour_ai/assembly_eval.py` (`ROOM_ALIASES`, `truth_room_type(scene_id) -> str | None`, `load_seed_property(path) -> EvalProperty | None`, `score_property(...)`, `summarize(...) -> EvalSummary`); `scripts/eval_tour_assembly.py`.
- Create: `tests/fixtures/tour_eval/p1/tour.json`, `tests/fixtures/tour_eval/p2/tour.json` (copied shape of a seed `tour.json`, 3–4 scenes; images are made at test time in `tmp_path`).
- Modify: `docs/repo-contract.json`, `tests/fixtures/openapi_path_baseline.json`.
- Test: `tests/api/test_tour_property_link_route.py`, `tests/unit/services/tour_ai/test_assembly_eval.py`.

**Interfaces:**
- Link: the caller must own the live tour, or be an admin (any live tour). Allowed when `tour.user_id == property.owner_id` or the caller is an admin. Missing property 404 `PROPERTY_NOT_FOUND`; refused 403 `PROPERTY_OWNERSHIP_REQUIRED`; `null` unlinks. `PATCH /tours/{id}` keeps its P0 rule. Filling `virtual_tour_url` is phase P2.
- Ground truth (D11): the room type is `truth_room_type(scene.id)` (strip a trailing `_<digits>`, then `ROOM_ALIASES` to the `ROOM_TYPES` words; for example `master_bedroom`, `kids_bedroom`, `guest_bedroom` → `bedroom`; `foyer`, `entry` → `entrance`; `drawing_room`, `lounge` → `living_room`; `study`, `office` → `home_office`; `utility` → `laundry_room`). An id with no alias is "unlabelled" and is left out of the accuracy. Links are the undirected pairs of `navigation` hotspots with a `target_scene_id`. The image is the file at the scene's `image_url`; the file name is never sent to the model (`filename_hint=None`).
- Script: `uv run python scripts/eval_tour_assembly.py [--seed-dir seed_data/hardcoded/properties] [--limit N] [--provider fake|agnes] --out <dir>`. It writes `summary.json` (`{properties, scenes_labelled, room_type_accuracy, link_precision, link_recall, link_f1, provider, pose_provider, created_at}`) and `rows.jsonl`. It exits 0 with a message when the seed folder does not exist. `--provider agnes` calls the live provider: NOT-RUN in this lane.

- [x] **Step 1: Write the failing tests.**
  - Link: `test_owner_links_own_property`, `test_owner_cannot_link_other_users_property_403`, `test_admin_links_any_tour_to_any_property`, `test_unlink_with_null`, `test_non_owner_non_admin_404`, `test_missing_property_404`, `test_deleted_tour_404`.
  - Evaluation: `test_room_type_truth_from_scene_id`, `test_links_truth_undirected`, `test_scores_perfect_fake`, `test_scores_known_errors` (exact precision and recall), `test_script_runs_offline_with_fake` (subprocess on the fixture folder; exit 0; `summary.json` keys), `test_script_missing_seed_dir_exits_0`.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/api/test_tour_property_link_route.py tests/api/test_tour_property_link.py tests/unit/services/tour_ai/test_assembly_eval.py tests/unit/app/test_app_composition.py`, then `lint`, `types`. Run the script once on the local seed set with `--provider fake --limit 20` and write the output under the scratch path; record the numbers as a smoke check only (the fake provider does not measure accuracy). Baseline; OpenAPI.
- [x] **Step 5: Commit.** `feat(tours-v2): add the tour-to-property link route and the assembly evaluation harness`.

### Task 10: Docs, wiki, OpenAPI, repo contract and full lane gates

**Files:**
- Modify: `docs/tours-v2.md` (new section "P1": routes, conventions, job types, capture flow, intake, preprocess, providers and slots, assembly rules, location rules, error codes, settings, NOT-RUN), `AGENTS.md` (key files: `capture/completion.py`, `tour_media/stitch_v3.py`, `preprocess.py`, `intake.py`, `providers/`, `tour_ai/assembly.py`; settings group), `docs/capture-sessions.md`, `docs/repo-contract.json`, `docs/openapi.json`, `.env.example`.
- Modify (`AGENTS.md` "Documentation Maintenance Policy"; all P1 commits go into one PR, so one docs commit meets "same commit or PR", D29; P0 did the same in `e33e15e`):
  - `.wiki/api/index.md` and `.wiki/features/virtual-tours.md`: the 12 new or changed routes (capture complete and cancel, v3 stitch, from-upload(s), preprocess, location, scene positions, assemble, property link);
  - `.wiki/systems/services-layer.md` and `.wiki/features/virtual-tours.md`: the new service modules (`capture/completion.py`, `capture_stitch/{undistort,pipeline,nadir}.py`, `tour_media/{stitch_v3,intake,intake_service,preprocess,preprocess_ops}.py`, `tour_media/providers/*`, `tour/{locations,positions,property_link}.py`, `tour_ai/{assembly,geometry_links,assembly_eval}.py`);
  - `.wiki/systems/models.md` and `.wiki/reference/data-models.md`: the new columns, `TourLocationSource`, and the enum values of "Enums";
  - `.wiki/systems/infrastructure.md`: the background jobs `pano_stitch_v3` (now on the CPU queue) and `pano_preprocess`;
  - `.wiki/reference/configuration.md`: the 8 settings of "Settings";
  - `.wiki/reference/dependencies.md`: `pi-heif` (version and licences from D4), or a note that HEIC stays refused;
  - `.wiki/background/design-decisions.md`: short entries for D1, D2, D10, D12, D13 and D17.
- Modify: this plan (Progress, Surprises, Decision Log, outcomes).

- [x] **Step 1: Docs.** Write the sections. Each new route, enum, setting and error code of this plan appears in `docs/tours-v2.md`. Update the `.wiki/` pages above; keep each change short and point to `docs/tours-v2.md` for detail.
- [x] **Step 2: Full gates.**
  - `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 GATES_DB=test_db_lane DRIFT_DB=drift_db_lane MYPY_CACHE_DIR=<new dir> "$G" all -rs` (lint, types, drift, full suite). The initial Cloud baseline on Python 3.13 had 6032 passes, 6 failures and 2 skips. The final Phase 1 repeat passed 6,331 tests with two drift checks run separately. See T10 below. It included the 8 moto tests. Five ignored seed files were absent and one Cloudinary test depended on the first settings read. Use generated inputs for those five schema tests only. Require zero type errors with mypy 1.20.2 on Python 3.12.
  - `cd workers/gpu && uv run --python 3.13 python -m pytest -q` (78 passed or more).
  - `uv run python scripts/generate_openapi.py && git diff --exit-code docs/openapi.json`.
  - `uv run python scripts/validate_docs_contracts.py`.
  - `CONTRACT_DRIFT_DATABASE_URL=postgresql://test_user:test_password@localhost:55432/drift_db_lane uv run python -m pytest -q tests/contract`.
  - Save every log under the scratch path.
- [x] **Step 3: Optional local timing.** Run one synthetic capture through `stitch_v3` at width 8192 on the Linux host (`scripts/replay_capture.py` style probe under the scratch path) and record time and peak memory in Surprises. The worker timing stays NOT-RUN.
- [x] **Step 4: Commit.** `docs(tours-v2): document P1 stitch, capture, intake, preprocess, assembly and map anchor`.
- [x] **Step 5: Return docs notes** for the phase docs step (root docs of `360-tours` are not written by this lane).

## Validation commands (summary)

| Check | Command |
|---|---|
| Task tests | `GATES_DB=test_db_lane DRIFT_DB=drift_db_lane "$G" tests <paths>` |
| Lint / types | `… "$G" lint`, `MYPY_CACHE_DIR=<new dir> … "$G" types` |
| Schema drift | `… "$G" drift` |
| Enum and drift contract | `CONTRACT_DRIFT_DATABASE_URL=…/drift_db_lane uv run python -m pytest -q tests/contract` |
| Full suite | `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 … "$G" all -rs` |
| GPU worker | `cd workers/gpu && uv run --python 3.13 python -m pytest -q` |
| OpenAPI | `uv run python scripts/generate_openapi.py && git diff --exit-code docs/openapi.json` |
| Docs contract | `uv run python scripts/validate_docs_contracts.py` |
| Evaluation smoke | `uv run python scripts/eval_tour_assembly.py --provider fake --limit 20 --out <scratch>` |

## NOT-RUN (cannot run here; report each with its reason)

1. **LaMa inpaint, EgoBlur, DA-2 depth, PanoVGGT poses.** No weights and no CUDA here; the brief forbids weights in git and live model downloads in tests. Slots exist; tests use fakes and the OpenCV fallback.
2. **YuNet on property photos.** Keep weights out of git. Test the adapter with a mock. Install the MIT model at a fixed checksum in the worker image and set `TOUR_FACE_DETECTOR_MODEL_PATH`. A local probe found one face at four resolutions on a public sample photo.
3. **Plate blur on site.** Test the CPU detector on property photos with the owner. EgoBlur remains a slot.
4. **Stitch at 8192 on the Railway worker** (time, memory). Tests run at width 1024; Task 10 may record one local 8192 run on this Linux host.
5. **Real captures** (iPhone mode A and B, Android mode B) and the M1.0/M5 device gate. Synthetic fixtures only; the M5 gate table stays empty.
6. **Hugin CLI fallback** (design M1.3). GPL tool for the GPU image; not built in P1.
7. **Live Agnes calls** (room types, the LLM doorway graph, the evaluation on the 111 seed properties). Tests mock the provider; the live evaluation needs the key and network.
8. **Real Cloudflare R2** (presigned PUT, multipart, ranged GET, CORS for `capture_frame`). Moto covers the S3 API only.
9. **Live Cloudinary** variants of partial and HEIC scenes. Tests mock the SDK.
10. **Real Insta360 `.insp` files and real iPhone Pano files.** Synthetic dual-fisheye and wide images only.
11. **Hosted Supabase migrations and Railway deploys.** These actions require specific approval.
12. **Client rendering** (PSV `panoData` from `assets.coverage`, depth measure tool, minimap). Web and mobile lanes.

## Open items for the user

- Credit costs: `pano_preprocess` is 0 (privacy steps should not need credits); `pano_stitch_v3` stays 5 per waypoint. Both provisional.
- Face model: deploy needs the YuNet ONNX file (MIT, OpenCV Zoo) at `TOUR_FACE_DETECTOR_MODEL_PATH`. The detector must run if the user requests blur.
- The CPU detector covers plates. Check detection quality with consent on a real property.
- HEIC uses `pi-heif` (BSD-3 code; its wheels bundle LGPL-3 libheif and libde265). Confirm that LGPL wheels are acceptable for the server image.
- The public tour response shows the tour GPS and heading. Decide if owners need a "hide location" switch.
- Partial panoramas have no tiles. The "fill the rest with AI" variant is not in P1.
- `tour_locations` has no unique index on `tour_id` (D12). Add one after a check of the hosted rows.
- Capture frames stay in R2 after a stitch (a later re-stitch can use them). They go with the tour purge. Decide on a lifecycle rule.
- An old app build (P0 capture) that calls `complete` without pose data now gets 400 `CAPTURE_NOT_STITCHABLE` instead of the P0 stub `ready`.
- Assembly v2 runs on request (`/ai/tours/{id}/assemble`); the client calls it after the scene jobs end.

## Progress

- [x] Task 1: schema, enums, result models and admin `user_id` bounds (2026-12-21).
- [x] Task 2: stitch v3 pipeline and the inpaint provider.
- [x] Task 3: `pano_stitch_v3` job and the v3 stitch route.
- [x] Task 4: map anchor.
- [x] Task 5: capture sessions to scenes and Android pose data.
- [x] Task 6: 360-photo intake.
- [x] Task 7: per-scene preprocess job.
- [x] Task 8: tour assembly v2 and the position routes.
- [x] Task 9: property link route and the evaluation harness.
- [x] Task 10: docs, wiki, OpenAPI, repo contract and full lane gates.

## Surprises & Discoveries

- T10, 22 December 2026. OpenAPI regeneration produced 327 paths with no diff. The docs validator,
Python 3.12 mypy 1.20.2, lint, all 446 drift contracts and 78 GPU package tests
passed. The first full Python 3.13 run included the eight local Moto tests.
It had 6314 passes, two separate drift skips and four failed preview card tests.
The SDK had already read the empty application settings. Run the signing test
before the imagery module to reproduce `Must supply cloud_name`. Apply the
dummy settings to both the lazy SDK and the application in the test fixture.
Both orders then passed all 29 tests. The [Phase 1 handoff](../../TOURS_V2_HANDOFF.md)
records 6,331 passes on Python 3.13 and two skips covered by the separate
446-test schema run. No failures were accepted. These results cover the
Phase 1 checkpoint only. Repeat the checks against the current PR before release. The T3 replay at 8192
used 68 seconds of local wall time. The synthetic 16K level and privacy run
used 2554 MiB peak resident memory. The detector can blur unrelated detail
in a room. Inspect faces and plates on real cameras before release.

- T9, 22 December 2026. The property route locks the live tour and the property before it checks ownership. Only explicit null unlinks a property. The task checks passed 66 tests and a fresh Python 3.12 type check. Lint, formatting, docs and OpenAPI (327 paths) passed. The 111 property folders are unavailable. The normal offline command returned NOT-RUN. The same command with `--provider fake --limit 20` on two synthetic local folders read eight scenes and seven labels. The fixed prediction matched 3/7 room types and 4/7 links for both precision and recall. These figures check the script only. The live Agnes evaluation is NOT-RUN.

- T8, 22 December 2026. Assembly v2 runs under the existing `generate_tour` job. Two simultaneous retries produced one 10-credit reserve. The worker reads the web image and optional public depth only. It checks the job lease, owner, current images and confirmed geometry again before commit. Both the legacy relink and v2 preserve manual and legacy navigation. The fake pose path anchored the plan to owner corrections. The fallback used the existing doorway graph with a mock provider. A test found a different north angle for old duplicate location rows. The plan now reads the same first row as the map. The task checks passed 420 cases, then 44 after the north correction. A seeded sweep passed 192 layouts from 2 to 200 cameras. OpenAPI has 326 paths. Ruff, cold imports, docs and fresh Python 3.12 mypy passed. No live model call ran.

- T7, 22 December 2026. A CPU job now uses one decode and one media slot. Blur runs by default for uploads, phone stitches and unfinished copies. An unavailable face detector stops delivery under D6. A missing depth model gives `not_run`. Reprocessing clears stale depth and patch assets. Tests found a missed straight plate and tilt bias on scaled input. The fix checks text rows at two scales and smooths resampled edges. The lane checks passed 418 tests, then 27 focused tests including the new upscaling case. Ruff, docs, cold imports, OpenAPI (323 paths) and Python 3.12 mypy passed. In a local 16384 × 8192 synthetic check with CPU YuNet, inpaint and fake depth, the worker image functions took 18.1 seconds and peaked at 2554 MiB. Tilt was 3.89° and −3.08° for inputs of 4° and −3°. The face and synthetic plate replay passed on both sides of the seam. Six CC0 controls included false detections on wallpaper and wood. These are smoke checks. No field accuracy estimate or live depth result is available.

- T6, 22 December 2026. The first run had 18 failures. The copy tests also reproduced F1. A copy now queues one free `pano_derive` per unfinished scene. A stable private key protects a pending stitch during purge. The queue waits for the source before it spends an attempt. A cancelled source gives a visible failure. The owner check also covers a copy of a copy. A direct stitch held frame keys only in its job payload, so the first abort test returned 204. It now returns 409. Replaced the P0 placeholder JPEG with a real fixture. To test the worker's aspect check, replace a valid image after the header probe. The task suite passed 428 tests. After the abort and full EXIF changes, 75 focused tests passed. Five cold imports, lint, format, OpenAPI, the docs contract and fresh Python 3.12 mypy passed after correcting the GPano arguments. The Linux HEIC fixture uses the commands in `tests/fixtures/intake/__init__.py`.

- T5, 22 December 2026. Fourteen red tests exposed the placeholder flow. A later run exposed a stale relationship after a session refresh and an extra null in the response. Materialize frames before refreshing and return the documented skip fields. All 236 task tests passed, including two-connection create and complete races, rollback on 402, cancel and a 25-frame worker replay. Five cold imports, lint, mypy on Python 3.12 and both contract generators passed. All 81 migrations applied to the local drift database. Schema drift was clean and 446 contract tests passed. The new request key table uses the additive migration 20261217000200.

- T4, 22 December 2026. Owner corrections lock the live tour. A two-connection test wrote one row
  with both fixes. Viewers receive the coordinates and heading only. The
  first pass compared the first response with a later change and still had
  the old route inventory. The test now reads the row again. The updated
  inventory and all 84 tests passed, with two SQLAlchemy warnings in the
  existing moderation test. An explicit type for the optional query result
  fixed a mypy error. Fresh mypy, Ruff, formatting, docs and OpenAPI generation
  passed. Manual world creation now accepts only ready files. Build jobs can
  still move through each internal state.

- T3, 22 December 2026. A 25-frame synthetic replay with 12 MP input and 8192 × 4096 output
  had 99.977% coverage before fill, 0.055° maximum error and 3,170 MiB
  peak RSS. No device ran. The first queue check failed because the test
  registered only the parent handler. The corrected registry runs both.
  The worker commits the child job and the parent result together. It
  checks ownership, the active claim and the original image at the final
  write. An invalid stitch on a new scene writes a coded error in the
  same transaction as the refund. 367 backend and 78 GPU tests passed.
  Cold imports, OpenAPI generation, doc contracts, Ruff, formatting and
  Python 3.12 mypy passed. The GPU contract still includes the stitch.
  Session synchronization follows in T5.

- T2, 22 December 2026. The compute and provider suites passed 99 tests in 184.29 s.
  With 25 main-camera images at 480 × 640 and 2° seed noise, the
  maximum errors for seeds 7, 11 and 23 were 0.04872°, 0.05009° and
  0.05158°. Coverage was 100% for each. Pixel MAE at 1,024 was
  9.92265, 10.22466 and 10.23933. Setup took 12.86, 14.55 and
  12.06 s. The 5° outlier test took 11.13 s. Frames 3 and 12 kept
  their seed poses and had the isolation flag. In six synthetic
  replays from the VR CC0 interiors, the alignment gate rejected
  Lebombo (24% main group) and Small Empty Room 3 (8%), both above
  99.9% coverage. This test uses one camera centre. It cannot measure
  parallax. Ruff lint, fresh Python 3.12 mypy and docs passed. Ruff
  format found old formatting outside the change in core/config.py.

Found while planning (2026-12-21):

- **S1.** OpenCV 5.0.0 headless has no Haar cascades (`cv2.data` holds only `__init__.py`) and no `CascadeClassifier`. `cv2.FaceDetectorYN` exists but needs an ONNX weights file. `cv2.createLineSegmentDetector`, `cv2.inpaint` and `cv2.detail_BundleAdjusterReproj` exist.
- **S2.** `seed_data/hardcoded/` is git-ignored. 104 of 111 properties have `tour.json` (generator `spatial-ai-v1`). Scenes have no `room_type`, and the scene id and the image file name can disagree (`00101…`: scene `entrance` uses `balcony_panorama.webp`).
- **S3.** `CaptureTrackingBackend` lives only in `frame_metadata` JSON (no PG enum). `ai_jobs.job_type` is VARCHAR(50) with no CHECK.
- **S4.** `tour_locations` has no service, no route and no unique `tour_id`. `scene_metadata.gps` and `image_processing.extract_exif` already exist.
- **S5.** The property link rule exists in tour create and update (`ensure_property_link_allowed`, `tests/api/test_tour_property_link.py`). `_ensure_tour_ownership` blocks an admin on another user's tour.
- **S6.** `pi-heif` 1.4.0 on PyPI: license field BSD-3-Clause, classifier LGPLv3 (bundled libheif and libde265); wheels for cp310–cp314, macOS arm64 included.
- **S7.** Capture log v1 reserves `distortion` for M1.3 (M1.0 writes null) and names the capture modes `arkit_main`, `motion_ultrawide`, `tripod_reference`, `synthetic`.
- **S8.** `pano_stitch_v3` is registered as a GPU type (`handlers.GPU_JOB_TYPES`, `GPU_RESULT_JOB_TYPES`); no route enqueues it yet.
- **S9.** `app/services/tour_ai/__init__.py` and `app/services/tour_media/__init__.py` import their submodules eagerly (handlers, background, purge, uploads). Code in `app/services/capture_stitch/` that imports either package stops being pure.
- **S10.** `capture_frames` has no CHECK on its source columns (`media_file_id`, `image_url` are both nullable; `20260722000001_capture_sessions.sql`). The existing synthetic replay tests reach coverage ≥ 0.98 before any nadir fill (`test_replay.py`, `test_compose.py`).
- **S11.** `PanoDeriveResult` lives in `app/schemas/tour.py`; `TileLevel` lives in `tour_assets.py`.

Found in the plan review (2026-12-21):

- **S12.** `image_processing.extract_exif` returns `gps: {}` on Pillow 12.2.0. `getexif().items()` gives `GPSInfo` as an IFD offset (`int`), so `_parse_gps_info` logs "'int' object has no attribute 'items'". `getexif().get_ifd(0x8825)` returns the GPS dict. Checked on this Mac with a JPEG written by Pillow (inline `uv run python -c` probe). `get_image_info` has the same code.
- **S13.** Pixel-error probe (`lanes/backend/p1/probes/pixel_mae_probe.py`): `make_test_pano(2048)`, `PHONE_MAIN`, `NoiseModel(jitter_deg=2.0, drift_deg=0.0)`, seeds 7, 11, 23; P0 `align_frames` + `compose_equirect` at width 1024. Max main-component error 0.048–0.050°, coverage 0.9999–1.0000, MAE in the fitted gauge (rows 10–90 %, covered pixels) 8.78 / 8.95 / 8.99; the truth-pose compose gives 7.60. Run time about 13 s for the three seeds.
- **S14.** P0 tests pin behaviour that P1 changes: `tests/unit/models/test_tour_v2_models.py::test_new_enum_values` (enum lists), `tests/api/test_scene_stitch_endpoint.py::test_accepts_frame_metadata_and_camera_profile` (stored legacy frame dicts), `tests/api/test_tour_ai_limits_and_credits.py::test_every_tour_ai_route_has_ai_limit` (job routes), `tests/integration/tour_queue/test_pano_derive_worker.py` (`derive.create_scene_from_upload`, `pano_derive` result), `tests/api/test_capture_endpoints.py::test_complete_and_cancel_session` (stub `ready`), `tests/api/test_tour_uploads.py::test_upload_rejects_heic_original`. Each task now names and gates its pins.
- **S15.** `cancel_ai_job` commits (or rolls back) per job, so it releases every row lock of the session. `delete_tour` commits through `enqueue_job`.
- **S16.** `tour_ai/stitch.py` reads stored legacy frame dicts with `.get(key, default)` (`yaw`, `pitch`, `roll`, `low_quality`) and `f["url"]`.
- **S17.** `capture_sessions.tour_id` exists (nullable) and P0 `create_session` never sets it, so every session made before P1 has no tour.
- **S18.** The P0 frame schemas give server defaults: `CaptureFrameMetadata.capture_mode = multi_yaw` (the P0 `CaptureMode`, a different notion from the client capture mode `arkit_main` …) and `CapturePose.tracking_backend = imu_pdr`. `add_frame` stores them (`exclude_none=True` keeps defaults).

Found in Task 1 (2026-12-21):

- **S19.** A FastAPI parameter `user_id: int = Path(...)` cannot come before the body parameter (Python gives "parameter without a default follows parameter with a default"). `tours_admin.py` uses the alias `AdminUserId = Annotated[int, Path(gt=0, le=PG_INT4_MAX, …)]`.
- **S20.** `Field(default=STITCH_QUALITY_SCHEMA)` on a `Literal[...]` field is a new mypy error when the constant is a plain `str`. The constant is `Final`, so mypy sees the literal type.
- **S21.** `PublicSceneAssets.coverage` (default null) adds `"coverage": null` to every scene `assets` body. The full suite (log `lanes/backend/p1/t1/full_suite.log`) found no test that compares the whole assets object.
- **S22.** `ruff format --check` reports a diff in `app/models/enums.py` and `app/schemas/tour.py` that exists at HEAD (blank lines after class docstrings, one line in `tour.py`). Task 1 did not reformat those files.

## Decision Log

- **D37 (retry safety).** Store a scoped digest on the server for create and assembly. Each client persists its opaque key before a request.
- **D38 (duplicates).** The owner chose to copy unfinished scenes. Each copy has a derive job with the original privacy options.
- **D39 (world create).** The owner delegated F31. Only accept ready files on the public create route. A processing file needs a build job.
- **D40 (metadata budget).** Keep device and capture inputs within 7800 UTF-8 bytes at create. The worker needs space in the 16 KiB scene field for quality and processing data.

- **D1 (bundle adjuster).** The lane goal says `BundleAdjusterRay`. The design (M1.3), research Appendix E/F and the executed harness plan (Task 4 step 6) use `BundleAdjusterReproj` with fixed intrinsics, because the Ray adjuster refines the focal length whatever the refinement mask says. Keep `align_frames` as it is.
- **D2 (`pano_stitch_v3` on CPU).** Register it on the CPU queue with its own result model. Keep it in the GPU contract files, so a later move to the GPU worker changes only the registry entry. The stitch code has no FastAPI or GPU-adapter import.
- **D3 (one quality gate).** Keep `panorama.validate_equirect` (the `stitch.py` gate) and add `main_component_fraction ≥ 0.5`. A gate failure writes the final status from the handler (as `stitch.py` does), so the result keeps the quality block.
- **D4 (HEIC).** Use the decode-only wheel of `pi-heif` 1.4.0. On 22 December 2026 we checked its [PyPI page](https://pypi.org/project/pi-heif/1.4.0/) and the upstream licences. The [binding](https://github.com/bigcat88/pillow_heif) uses BSD-3-Clause. The dynamically loaded [libheif](https://github.com/strukturag/libheif/blob/master/COPYING) and [libde265](https://github.com/strukturag/libde265/blob/master/COPYING) use LGPL-3. Keep the shared libraries replaceable. Retain all licence notices and the corresponding source information when distributing the worker. For the test image, use the separate Kvazaar encoder (BSD-3-Clause). The Linux fixture commands are in `tests/fixtures/intake/__init__.py`.
- **D5 (partial panoramas).** `PublicScene` has no `capture_meta`, so the covered angles also go to the public `assets.coverage`. `capture_meta.covered_yaw_deg` and `covered_pitch_deg` stay for the owner. Partial scenes get a padded 2:1 VR texture and no tiles.
- **D6 (face and plate fallback).** The CPU fallback is YuNet for faces, from a configured weights path. Run a CPU plate detector. Use `not_run` for an explicit opt-out. A missing required detector stops delivery.
- **D7 (`PlanSource.panoramas`).** No existing value fits a plan estimated from panoramas. `ADD VALUE` is in its own migration file.
- **D8 (property link).** The P0 rule stays on `PATCH /tours/{id}`. The new `PUT /tours/{id}/property` adds the admin path that `_ensure_tour_ownership` blocks, and checks `tour.user_id` (not the caller) against `properties.owner_id`.
- **D9 (capture tour).** A session names its tour at create time (given, or made by the server), because upload tickets and the storage prefix belong to a tour. Frames use the P0 ticket route with the new kind `capture_frame`; there is no second upload route.
- **D10 (privacy order).** Public files are immutable and stay after a scene delete. So uploads and phone stitches go through `pano_preprocess` (blur first), which runs the derive code in the same job. `from-upload` queues `pano_derive` only when the owner turns every step off. This also gives clients one job to follow per scene.
- **D11 (evaluation ground truth).** The room type comes from the scene id (aliases to the prompt words), not from the image file name; links are undirected navigation pairs. Tests use a small committed fixture.
- **D12 (one location row).** No unique index on `tour_locations.tour_id`: the hosted table may hold rows that would make the migration fail. Writers lock the tour row and use the oldest row.
- **D13 (headings).** `scenes.heading_deg` is the plan bearing of the pano's yaw 0; `tour_locations.heading_deg` is the compass bearing of plan +z. Neither field had a defined meaning or a client user before P1.
- **D14 (assembly start).** Assembly v2 runs on an existing tour through `POST /ai/tours/{id}/assemble` (job type `generate_tour`, `options.assembly="v2"`). It refuses with 409 while scenes still process, so a job never waits inside the queue and never uses its attempts on readiness.
- **D15 (distortion).** `distortion` is a tagged object: OpenCV coefficients (Android Camera2) or the iOS lookup table. `null` means no undistortion.
- **D16 (`r2_key` frames).** `capture_frames` has no source CHECK (S10), so the new `r2_key` column needs no constraint change. The "exactly one source" rule lives in the service only (400, D21).
- **D17 (pure stitch package).** `app/services/capture_stitch/` keeps its rule (NumPy, OpenCV, standard library only; S9). The inpaint provider enters as a plain callable, and the P0 gate `validate_equirect` runs in the job handler, not in the pipeline.
- **D18 (schema module).** `PanoDeriveResult` moves to `app/schemas/tour_pipeline.py` and `tour.py` re-exports it, so `PanoPreprocessResult` can hold it without an import cycle (S11).

Plan review fixes (2026-12-21; all 16 critic issues were real, none was rejected):

- **D19 (v3 and legacy stitch requests).** v3 needs `orientation_quat`, `intrinsics` and `resolution` on every frame; 2..64 frames. Every other request is legacy: `frame_urls` required, at most 32 frames, `url` on each frame, no `key`. The legacy path stores only `LEGACY_FRAME_KEYS`, not `exclude_unset`: `tour_ai/stitch.py` reads the keys with defaults (S16), and the stored payload stays identical to P0 for every client.
- **D20 (`ALLOWED_FRAME_HOSTS`).** The constant moves to `tour_assets.py`, the one schema module that `tour.py`, `stitch_v3.py` and `tour_pipeline.py` can all import. `tour.py` keeps the name for `property_summary.py`.
- **D21 (frame source rule).** "Exactly one of `r2_key`, `media_file_id`, `image_url`" stays a service check with 400, as in P0. A schema check would change a P0 status (422) for old clients and `test_frame_requires_url_or_media_id`.
- **D22 (complete check order).** Idempotent return, status, frames, stitchability (400), then R2 (503). A request that can never stitch gets the same 400 with or without R2, and API tests that set no object store get a fixed result.
- **D23 (session without tour).** `complete` makes the draft tour for a session made before P1 (S17), with the create helper, so cancel has one cleanup path (`created_tour`). A 400 or 402 rolls the tour back.
- **D24 (cancel cleanup).** Every cancel that has `created_tour` and leaves the tour with no live scene deletes the tour (`delete_tour` queues the purge, which removes the R2 frames). Before this fix, only a cancel in `processing` did, and a session cancelled after uploads left an empty draft tour and frames that no purge removed.
- **D25 (capture mode and pose source).** `complete` copies `capture_mode` and `pose_source` only from the session `capture_meta`. Stored frame metadata holds the P0 server defaults (S18), so a copy from the frames would record a value that the client never sent. Clients send both at session create.
- **D26 (failed new scenes).** Stitch and preprocess failures write the coded message to `scenes.processing_error` when `is_processed` is not true (the P0 `_record_failure` rule, renamed `record_scene_failure`). Enqueue clears it. Assembly counts a scene as processing only when it has an open scene job; `processing_error` is never the signal, because a cancelled, timed-out or lease-recovered job writes none. So no failed or abandoned scene blocks `/assemble`, and a stale message never hides a retry.
- **D27 (no derive re-export).** `create_scene_from_upload` moves to `intake_service.py` without a re-export in `derive.py`; `endpoints/tours.py` and `test_pano_derive_worker.py` import the new module. A re-export would make `derive.py` (imported by `handlers.py`) import `intake_service.py`, which needs `app.services.tour`, the cycle that `derive.py:499-500` avoids. Cross-package imports that close a cycle are function-local ("Import order").
- **D28 (derive slot).** `_DERIVE_SLOT` (`asyncio.Semaphore(1)`) is not re-entrant. Only the handlers take it; `derive_scene_from_image` never does. A test runs one preprocess job through `Worker.run_once` with a timeout.
- **D29 (wiki).** `AGENTS.md` "Documentation Maintenance Policy" names `.wiki/` pages for routes, services, models, settings, dependencies, background jobs and decisions. Task 10 updates them in one docs commit, as P0 did; all P1 commits go into one PR.
- **D30 (stitch pixel error).** The design asks for a pixel-error limit in the ±2° case. The test resamples the source into the fitted gauge and checks MAE ≤ 12.0 (0–255) on covered pixels before the fill. The planning probe measured 8.78–8.99 (S13); 12 leaves room for the v3 compose copies (scaled K). Provisional; Task 2 records the measured values.
- **D31 (compose mask).** `ComposeResult.mask` already exists (uint8, 255 = covered). Task 2 does not change `compose.py`; the pipeline uses `mask > 0`.

Task 1 decisions (2026-12-21):

- **D32 (nullable quality metrics).** `StitchV3Quality.pose_correction_deg`, `seam_residual_px_at_8192` and `overlap_diff_gray` are nullable, because `metrics.pose_correction_deg`, `metrics.seam_residual_px` and `ComposeResult.overlap_diff` return `None` when there is nothing to measure (as `replay.py` reports). `timings_s` steps default to 0. `flags` and `problems` stay open `list[str]`.
- **D33 (coverage span).** `PanoCoverage` also refuses a yaw span over 360° (`yaw_max_deg − yaw_min_deg ≤ 360`). `estimated` has no default: the server always writes it.
- **D34 (detection counts).** `PreprocessDetections {status, count}`: `blurred` needs `count ≥ 1`; `none_found` and `not_run` need `count = 0`. So a result cannot say `blurred` without a detection.
- **D35 (report shapes).** `TourAssemblyReport.scenes` is the number of ready scenes that the assembly used (an `int`). `skipped_scenes[].reason` is `failed`, `not_ready` or `processing` (the last one for `skip_processing_scenes=true`). `ScenePreprocessOptions.any_step` is false when every step is off (Task 6 then queues `pano_derive`).
- **D36 (admin bounds).** `user_id` of `/admin/tours/*` is bounded by `PG_INT4_MAX` (`app/core/constants/limits.py`) on the jobs filter and on the three path routes. OpenAPI shows `maximum: 2147483647`.

## Outcomes

Review of Task 7 found that a repeated gallery request could queue a
second worker after a lost reply. Use the scene lock to return the same
active job for matching options. Return 409 `SCENES_PROCESSING` for a
change to the options. Allow a new request after the job ends.

Phase 1 implements capture through a durable stitch and image job,
photo intake and processing, optional map anchors, assembly and property
linking. Review the capture guide and the P1 section of the backend
reference before integrating a client. The worker image contains the
licence and pinned download for YuNet. LaMa, EgoBlur, DA-2 and PanoVGGT
remain provider slots. A synthetic run validates the scoring harness.
Real property accuracy remains unknown. Independent review, any fixes
and the coordinator's final checks go in the phase verification log.
