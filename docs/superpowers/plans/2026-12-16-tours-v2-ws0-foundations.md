# Tours v2 WS0 foundations (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the tours v2 modes a durable base. The base has these parts:

- a Postgres job queue and a separate worker process;
- a GPU worker contract with an adapter;
- R2 storage for full-resolution files;
- a derive job that makes the web, VR and tiled panorama assets;
- per-user credits;
- admin endpoints;
- a world-provider interface;
- the additive schema v2;
- a tours-app deep link;
- the Splat Lab cleanup in `.wiki/`.

**Architecture:**

- **Queue.** `ai_jobs` becomes the queue. The API enqueues a row, which reserves credits in the same transaction. The worker (`python -m app.worker`, a second Railway service from the same image) claims rows with `SELECT … FOR UPDATE SKIP LOCKED`, holds a lease, sends heartbeats and retries with backoff. Handlers come from a registry keyed by job type.
- **GPU jobs.** The worker sends `queue=gpu` rows to a GPU backend through `app/services/compute/gpu.py`. The GPU worker in `workers/gpu/` calls back with an HMAC-signed webhook.
- **Storage.** R2 holds originals and viewer files under a random per-tour prefix. Cloudinary keeps the 4096 px web variant and the thumbnail.
- **Job progress.** `/ws/jobs/{id}` reads the job row every 1 s. `/ws/user` reads the caller's newly finished jobs every 5 s. Both work with more than one process.
- **Worker config.** Railway does not read Config as Code for a new service, so the worker sets its DB pools and scheduler flags in code (`apply_worker_env`). The Railway service itself is set up by hand (NOT-RUN).

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2.x async, Pydantic v2, PostgreSQL 15 (PostGIS, pgvector), boto3 (S3 API for R2), Pillow, httpx. GPU worker: Python 3.13, Pydantic v2, httpx, and Modal (live NOT-RUN).

**Spec:** `360-tours/docs/design/2026-12-15-tours-v2-design.md`, sections "Tour model v2" and "WS0 — Foundations" items 1–8 (item 6: backend API only); WS7 item 2 (deep links); E4 (backend `.wiki/`). The shared build brief governs git, safety and gates.

## Global Constraints

- **Branch and commits.** Work in place on `refactor/untangle-2026-12-15`. No branch, worktree, stash, checkout, rebase, reset, amend, push or pull. Before each commit, check that `git config user.email` prints `saksham1991999@gmail.com`. If it does not, stop. Run `git add <new paths>` and then `git commit -m "<conventional msg>" -- <every path of the task>`. Never use `git add -A`, `git add .` or `git commit -a`. If `index.lock` blocks a commit, wait 5 s and retry, up to 10 times.
- **Paths.** Quote them. The workspace folder `Personal ` ends with a space. Repo: `/Users/sakshammittal/Documents/Personal /360ghar/360ghar/360ghar-backend`.
- **Migrations.** Only timestamps `20261216000000`–`20261216235959`. Additive only. Mirror every column, index, unique constraint and FK in the models. Enable RLS on new tables. Use the `DO $$ … EXCEPTION WHEN duplicate_object` pattern for new PG enums (see `20260722000001_capture_sessions.sql`). Add `update_updated_at_column()` triggers on new tables that have `updated_at`.
- **Enums.** Every new enum goes in `app/models/enums.py`. Native PG enums use `db_enum(EnumCls, "pg_type_name")`. Schemas import these enums; they do not redefine them (`tests/contract/test_enum_parity.py`).
- **Python style.** Every new `.py` file starts with `from __future__ import annotations`. Use `X | None`, `list[X]`, `zip(..., strict=True)` and `raise … from e`. All imports go at the top. Follow the AGENTS.md layering: endpoints validate and delegate, services hold the logic, models persist, schemas shape the wire.
- **Error envelope.** Use `{"error": {"code", "message", "details"?}}`. Codes are UPPER_SNAKE like every other code in the repo, so the quota code is `QUOTA_EXCEEDED`, not `quota_exceeded`. Raise `BaseAPIException` subclasses from `app/core/exceptions.py`.
- **Agnes only.** Moved handlers keep calling `get_ai_provider`. Tests mock the provider.
- **No live external calls in tested code.** This covers R2, Cloudinary, Modal, Agnes and OSM. Use fakes and mocks. R2 integration tests run against the local moto server and skip when `TOURS_S3_TEST_ENDPOINT` is unset.
- **Capture mode.** It stays a parameter. Never record a default capture mode. Never fill the M5 gate table.
- **Gate script.** `G=/Users/sakshammittal/.claude-personal/projects/-Users-sakshammittal-Documents-Personal--360ghar-360ghar/97b1365b-cb9c-42d8-bb52-8c93438da179/tours-v2/bin/backend_gates.sh`. The old scratchpad (`/private/tmp/claude-501/…/scratchpad`) is retired; do not use it. In this plan, `… backend_gates.sh` means `$G`. Write scratch files (gate logs, probes) under `/Users/sakshammittal/.claude-personal/projects/-Users-sakshammittal-Documents-Personal--360ghar-360ghar/97b1365b-cb9c-42d8-bb52-8c93438da179/tours-v2/lanes/backend/`, never inside the repo. The full-suite baseline at `21079e5` (5395 passed, 2 skipped) is `…/tours-v2/backend_baseline.log`.
- **Per-task gates.** Each task runs these from the repo root:
  - `GATES_DB=test_db_lane DRIFT_DB=drift_db_lane "$G" tests <task test paths>`
  - the same script with `lint`, then with `types`, then with `drift` when models or migrations change;
  - `uv run python scripts/validate_docs_contracts.py`;
  - `uv run ruff format --check <files you wrote>`. The repo has no `[tool.ruff.format]`, so this is advisory: report any diff, but do not reformat files you did not write.
- **R2 integration tests.** Prefix the tests command with `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000`. Otherwise the tests skip and prove nothing.
- **Route-adding tasks.** In the same commit:
  - update `tests/fixtures/openapi_path_baseline.json`, which is an equality test in `tests/unit/app/test_app_composition.py`;
  - give every `/api/v1` JSON route a `response_model` (`tests/contract/test_response_models.py`);
  - register each new endpoint module in `docs/repo-contract.json` → `documented_endpoint_modules`;
  - run `uv run python scripts/generate_openapi.py` and commit `docs/openapi.json`.
- **Service-adding tasks.** Register each new `app/services/**.py` file, except `__init__.py`, in `docs/repo-contract.json` → `documented_service_modules` in the same commit. `RepoContract.load` does `cls(**data)`, so never add a new top-level key to that JSON.
- **New job types.** Each new `AIJobType` value needs a result model in `AI_RESULT_MODELS` and in `AIJobResultUnion` (`app/schemas/tour.py`). Otherwise `validate_ai_result` raises.
- **Tests.**
  - Use `uv run python -m pytest`, never `uv run pytest`.
  - Every new test folder (for example `tests/unit/worker/`, `tests/integration/tour_queue/`, `tests/integration/r2/`, `tests/unit/services/r2/`, `tests/unit/services/tour_media/`, `tests/unit/services/compute/`, `tests/unit/services/storage/`) gets an empty `__init__.py`. Pytest uses the default import mode, so test files with the same base name clash without it.
  - `db_session` is one connection with savepoints, and the schema comes from `Base.metadata.create_all`, not from the migrations. Tests that need two real transactions (SKIP LOCKED, row locks) use the `committed_session_factory` fixture from Task 2. It uses real commits on `test_engine` and deletes its rows by id at teardown.
- **Writing style.** Docs, comments and commit bodies use ASD-STE100 Simplified Technical English.

## Pinned data shapes and conventions (every task uses these)

### Enums (`app/models/enums.py`, PG type in brackets)

| Python enum | Values | PG type |
|---|---|---|
| `AIJobQueue` | `cpu`, `gpu` | `ai_job_queue` |
| `AIJobType` (add) | `pano_derive`, `tour_media_purge`, `pano_stitch_v3`, `floorplan_build`, `floorplan_render`, `video_to_tour`, `video_to_world`, `depth`, `blur`, `inpaint` | (string column) |
| `SceneProvenance` | `camera_360`, `phone_stitch`, `rendered_from_plan`, `video_keyframe`, `ai_edited`, `ai_generated` | `scene_provenance` |
| `TourSourceMode` | `capture`, `upload`, `video`, `floor_plan`, `mixed`, `map` | `tour_source_mode` |
| `TourModerationStatus` | `none`, `flagged`, `approved`, `rejected` | `tour_moderation_status` |
| `TourModerationAction` | `flag`, `approve`, `reject` | (API only) |
| `WorldKind` | `splat`, `mesh`, `dollhouse`, `massing`, `exterior` | `tour_world_kind` |
| `WorldFormat` | `sog`, `spz`, `rad`, `glb` | `tour_world_format` |
| `WorldStatus` | `pending`, `processing`, `ready`, `failed` | `tour_world_status` |
| `WorldProvenance` | `video_capture`, `rendered_from_plan`, `map_data`, `ai_generated`, `uploaded` | `tour_world_provenance` |
| `PlanSource` | `image`, `roomplan`, `video` | `plan_model_source` |
| `HotspotAutoSource` | `geometry`, `llm`, `manual` | `hotspot_auto_source` |
| `TourTier` | `free`, `agent`, `builder`, `team` | `tour_tier` |
| `CreditLedgerReason` | `monthly_grant`, `reserve`, `refund`, `adjust` | `credit_ledger_reason` |
| `TourUploadKind` | `pano_original`, `video`, `capture_log`, `floor_plan`, `roomplan` | (API only) |

### Schema v2 (migration `20261216000000_tours_v2_schema.sql` + `20261216000100_tours_v2_queue_and_credits.sql`)

- `scenes` + `position_m JSONB NULL`, `heading_deg DOUBLE PRECISION NULL`, `floor_index INTEGER NULL`, `room_key VARCHAR(64) NULL`, `assets JSONB NULL`, `provenance scene_provenance NULL`, `capture_meta JSONB NULL`. `vr_url` already exists.
- `tours`:
  - add `source_mode tour_source_mode NULL`;
  - add `storage_prefix VARCHAR(32) NULL`, with unique partial index `idx_tours_storage_prefix … WHERE storage_prefix IS NOT NULL`;
  - add `moderation_status tour_moderation_status NOT NULL DEFAULT 'none'`, `moderation_note TEXT NULL`, `moderated_by INTEGER NULL REFERENCES users(id) ON DELETE SET NULL` and `moderated_at TIMESTAMPTZ NULL`;
  - add index `idx_tours_moderation_flagged (moderation_status) WHERE moderation_status = 'flagged'`.
  - The second FK to `users` makes `Tour.user` and `User.tours` ambiguous. Set `foreign_keys=[Tour.user_id]` on both relationships.
- `hotspots` + `auto_source hotspot_auto_source NULL`. `tour_locations` + `heading_deg DOUBLE PRECISION NULL`.
- `tour_worlds` (new):
  - `id VARCHAR(36) PK`;
  - `tour_id VARCHAR(36) NOT NULL → tours ON DELETE CASCADE`;
  - `kind tour_world_kind NOT NULL`, `format tour_world_format NOT NULL`;
  - `url VARCHAR(500) NULL`;
  - `transform_4x4 JSONB NULL` (16 numbers, row-major);
  - `geo_anchor JSONB NULL`;
  - `splat_count INTEGER NULL`;
  - `provenance tour_world_provenance NOT NULL`;
  - `status tour_world_status NOT NULL DEFAULT 'pending'`;
  - `job_id VARCHAR(36) NULL → ai_jobs ON DELETE SET NULL`;
  - `created_at`, `updated_at`; index on `tour_id`.
- `plan_models` (new):
  - `id VARCHAR(36) PK`;
  - `tour_id NOT NULL → tours CASCADE`;
  - `floor_index INTEGER NOT NULL DEFAULT 0`;
  - `floor_plan_id VARCHAR(36) NULL → floor_plans ON DELETE SET NULL`;
  - `source plan_model_source NOT NULL`;
  - `plan JSONB NOT NULL`;
  - `verified BOOLEAN NOT NULL DEFAULT false`;
  - `verified_by INTEGER NULL → users SET NULL`;
  - `verified_at TIMESTAMPTZ NULL`;
  - `created_at`, `updated_at`;
  - constraint `uq_plan_models_tour_floor UNIQUE (tour_id, floor_index)`.
- `ai_jobs`:
  - add `queue ai_job_queue NOT NULL DEFAULT 'cpu'`;
  - add `payload JSONB NULL` (handler arguments);
  - add `input_ref VARCHAR(500) NULL`;
  - add `attempts INTEGER NOT NULL DEFAULT 0`, `max_attempts INTEGER NOT NULL DEFAULT 3`;
  - add `run_after TIMESTAMPTZ NOT NULL DEFAULT now()`;
  - add `lease_until TIMESTAMPTZ NULL`, `heartbeat_at TIMESTAMPTZ NULL`, `locked_by VARCHAR(64) NULL`;
  - add `external_id VARCHAR(128) NULL`;
  - add `cost_credits INTEGER NOT NULL DEFAULT 0`;
  - add `gpu_seconds DOUBLE PRECISION NULL`, `gpu_cost_usd NUMERIC(10,4) NULL`;
  - add index `idx_ai_jobs_claim (queue, run_after) WHERE status = 'pending'`;
  - add index `idx_ai_jobs_lease (lease_until) WHERE status = 'processing'`;
  - add index `idx_ai_jobs_type_created (job_type, created_at)`.
- `tour_entitlements` (new):
  - `user_id INTEGER PK → users CASCADE`;
  - `tier tour_tier NOT NULL`;
  - `monthly_grant INTEGER NULL` (NULL means the tier default);
  - `granted_by INTEGER NULL → users SET NULL`;
  - `created_at`, `updated_at`.
- `ai_credit_ledger` (new):
  - `id BIGSERIAL PK`;
  - `user_id INTEGER NOT NULL → users CASCADE`;
  - `delta INTEGER NOT NULL`;
  - `reason credit_ledger_reason NOT NULL`;
  - `period VARCHAR(7) NOT NULL` (`YYYY-MM`, UTC);
  - `job_id VARCHAR(36) NULL → ai_jobs ON DELETE SET NULL`;
  - `note TEXT NULL`;
  - `created_by INTEGER NULL → users SET NULL`;
  - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`;
  - index `(user_id, period)`;
  - unique `uq_ai_credit_ledger_monthly_grant (user_id, period) WHERE reason = 'monthly_grant'`;
  - unique `uq_ai_credit_ledger_job_reason (job_id, reason) WHERE job_id IS NOT NULL`.

### JSON shapes (Pydantic, `app/schemas/tour_assets.py`)

- `ScenePosition {x: float, y: float, z: float, estimated: bool = True}`. Metres. +y is up. The origin is the first scene. A person confirms a position by writing it with `estimated=false` (design call 16).
- `TileLevel {width: int, cols: int, rows: int}`.
- `SceneTiles {base_url: str, tile_size: int = 512, format: Literal["jpg"] = "jpg", levels: list[TileLevel]}`.
- `AssetImage {url, width, height}`.
- `AssetOriginal {key, width|None, height|None, size_bytes|None, content_type|None}`. Owner only; never public.
- `SceneVariant {key, label, url, provenance: SceneProvenance}`.
- `SceneAssets {original: AssetOriginal|None, web: AssetImage|None, vr: AssetImage|None, tiles: SceneTiles|None, depth_url|None, fill_mask_url|None, variants: list[SceneVariant] = []}`.
- `PublicSceneAssets` is `SceneAssets` without `original`.
- `capture_meta`: a JSON object of at most 16 KB, with free keys. Expected keys: `method`, `capture_mode`, `device`, `pose_source`, `quality`, `covered_yaw_deg`.
- `GeoAnchor {lat: −90..90, lng: −180..180, alt_m: float|None, heading_deg: 0..<360|None}`.
- `PlanModelData`:
  - top-level fields: `{schema: Literal["tours360.plan-model/1"], units: Literal["m"], ceiling_height_m: float = 3.0, north_deg: float|None, declared_carpet_area_m2: float|None, walls, openings, rooms}`;
  - `walls`: list of `{id, a: [x,y], b: [x,y], thickness_m}`, at most 500;
  - `openings`: list of `{id, wall_id, kind: door|window|opening, offset_m, width_m, height_m|None, sill_m|None}`, at most 300;
  - `rooms`: list of `{id, name|None, room_type|None, polygon: [[x,y], ≥3], area_m2|None}`, at most 60;
  - `|coordinate| ≤ 1000`;
  - every `opening.wall_id` names a wall.

### Hotspot `auto_source` rules

`auto_source` tells clients who placed a hotspot. Clients show `geometry` and `llm` hotspots as "estimated" until a person confirms them (brief rule: a person confirms AI geometry). The server sets it; no request body accepts it.

| Write path | `auto_source` |
|---|---|
| `POST /api/v1/scenes/{scene_id}/hotspots` (REST create by the owner) | `manual` |
| `apply_hotspot_suggestions` (owner applies AI suggestions) | `llm` |
| `_apply_spatial_navigation` and `_apply_spatial_tour_plan` in `tour_ai/background.py` (AI tour plan and spatial connect) | `llm` |
| `helpers._ensure_navigation_hotspots` (sequential fallback links at yaw 0) | `geometry` |
| `duplicate_tour` | copied from the source hotspot |
| `update_hotspot` with `position` or `target_scene_id` in the sent fields, or `update_hotspot_position` (owner moves or re-targets, which is the confirm action) | `manual` |
| `update_hotspot` that changes only other fields (title, icon, content) | unchanged |
| Rows written before this migration | `NULL` (unknown; clients treat it like `manual`) |

### Scene readiness

A scene from `POST /scenes/from-upload` (Task 6) has `image_url = ""` until `pano_derive` ends. "Ready" means `image_url != ""`. From Task 6 on:

- public views (`public_tour_view`, the non-owner page and `total` of `get_scenes_page`, the property tour cover subquery) skip scenes that are not ready;
- tour-wide AI runners skip them;
- single-scene AI jobs (`analyze_scene`, `generate_description`, `suggest_hotspots`) on a scene that is not ready raise 409 `SCENE_NOT_READY` before the enqueue, so no credits are reserved. `panorama_stitch` writes the scene image, so it does not check readiness.

### R2 key layout (`app/services/r2/keys.py`)

- The prefix is `secrets.token_hex(12)`: 24 lowercase hex characters. `ensure_tour_storage_prefix` stores it on `tours.storage_prefix` on first use (the first upload ticket or the first GPU job of the tour) and never changes it. `create_tour` does not set it. A tour without a prefix has no R2 objects. `duplicate_tour` does not copy it.
- Private bucket:
  - `t/{prefix}/originals/{upload_id}.{ext}`;
  - `t/{prefix}/video/{upload_id}.{ext}`;
  - `t/{prefix}/capture/{upload_id}.zip`;
  - `t/{prefix}/plans/{upload_id}.{ext}`;
  - `t/{prefix}/roomplan/{upload_id}.{ext}`;
  - `t/{prefix}/jobs/{job_id}/{name}` (GPU inputs and outputs).
- Public bucket, served at `R2_PUBLIC_BASE_URL` (proposed custom domain `media.360ghar.com`):
  - `t/{prefix}/scenes/{scene_id}/{rev}/vr.jpg`;
  - `t/{prefix}/scenes/{scene_id}/{rev}/tiles/{level}/{col}_{row}.jpg`;
  - `t/{prefix}/worlds/{world_id}/{name}`.
  - `rev` is the 12-character hex id of the derive job. Public objects carry `Cache-Control: public, max-age=31536000, immutable`.

### Tiles layout (Photo Sphere Viewer `EquirectangularTilesAdapter`, multi-level)

- Tiles are 512 px. Candidate level widths are 2048, 4096, 8192 and 16384. A width is used only when it is at most the source width. A source narrower than 2048 gets no tiles.
- `cols = width / 512` and `rows = cols / 2`, so both are powers of two, as PSV requires. Level 0 is the smallest level.
- The tile URL is `{base_url}/{level}/{col}_{row}.jpg`, where `col` counts from the left (yaw −180°) and `row` from the top. Tiles are JPEG, quality 85.
- Client mapping:

  ```js
  panorama: {
    baseUrl: scene.image_url,
    levels: tiles.levels,
    tileUrl: (col, row, level) => `${tiles.base_url}/${level}/${col}_${row}.jpg`,
  }
  ```

### GPU contract (`workers/gpu/contract/`, both sides validate the same golden files)

- **Request** `tours360.gpu-job/1`:

  ```
  {schema, job_id, job_type, params, inputs, outputs, limits, callback, submitted_at}
  inputs:   [{name, url (signed GET), content_type, size_bytes|null}]
  outputs:  [{name, url (signed PUT), content_type, key}]
  limits:   {timeout_s, max_video_s: 600, max_input_bytes: 4294967296, max_plan_rooms: 15}
  callback: {url, signature_header: "X-Tours-GPU-Signature"}
  ```

  `job_type` is one of `pano_stitch_v3 | floorplan_build | floorplan_render | video_to_tour | video_to_world | depth | blur | inpaint`.
- **Event** `tours360.gpu-event/1`:

  ```
  {schema, job_id, external_id|null, event: progress|completed|failed, progress: 0..100,
   result|null, error: {code, message, retryable}|null,
   metrics: {gpu_seconds, gpu_type|null, cost_usd|null}|null, sent_at}
  ```

  Contract error codes: `not_implemented`, `limit_exceeded`, `input_unavailable`, `timeout`, `internal`. These live in the GPU JSON contract, so they stay lower case. API envelope codes are separate.
- **Signature.** Header `X-Tours-GPU-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(GPU_WEBHOOK_SECRET, "<t>." + raw body)>`. Tolerance is ±300 s. The same header signs the API→GPU submit body. `workers/gpu/contract/signing-vector.json` holds one fixed vector `{secret, t, body, expected}` that both test suites check.

### Quota rules (`app/services/tour_credits/`)

- **Tier.** The effective tier is `tour_entitlements.tier` when `granted_by` is set. Otherwise it is the role default: `agent→agent`, `admin→team`, any other role → `free`.
- **Grant.** The monthly grant is `monthly_grant` when set. Otherwise it is the tier default from settings: `TOUR_CREDITS_GRANT_FREE=30`, `_AGENT=200`, `_BUILDER=1000`, `_TEAM=10000`. These numbers are provisional; the user sets the launch numbers.
- **Period.** The UTC month `YYYY-MM`. Credits do not roll over.
  - Balance = `SUM(delta)` over the user's ledger rows in the current period.
  - The `monthly_grant` row is inserted lazily, once per user and period, on balance read or reserve (`ON CONFLICT DO NOTHING` on the partial unique index).
  - An admin adjustment applies to the current period.
- **Reserve.** In the same transaction as the job insert, after `SELECT … FOR UPDATE` on the user's `tour_entitlements` row, which is created lazily. The reserve row is `delta = −cost`. When `balance < cost`, raise `QuotaExceededError`.
- **Refund.** Once, when a job reaches final `failed` or `cancelled`. Not on a retry. The refund row is `delta = +cost`, with the period of its reserve row. Idempotency comes from `uq_ai_credit_ledger_job_reason`. A job without a reserve row (cost 0, `charge=False`, or a legacy row from before Task 4) gets no refund row.
- **Error.** `QuotaExceededError` is HTTP 402 with code `QUOTA_EXCEEDED`. Its message is `Not enough tour credits for <job_type>: needs <cost>, balance <balance>. Credits reset on <YYYY-MM-DD>.` Its details are `{reason: "insufficient_credits", job_type, cost, balance, tier, monthly_grant, period, resets_at}`.
- **Costs** (`JOB_CREDIT_COSTS`, provisional):

  | Job type | Credits |
  |---|---|
  | `analyze_scene` | 1 |
  | `analyze_scenes` | 3 |
  | `generate_description` | 1 |
  | `generate_descriptions` | 2 |
  | `generate_tour` | 10 |
  | `optimize_tour` | 5 |
  | `spatial_connect` | 5 |
  | `analyze_floor_plan` | 3 |
  | `suggest_hotspots` | 1 |
  | `suggest_tour_hotspots` | 3 |
  | `panorama_stitch` | 2 |
  | `pano_derive` | 0 |
  | `tour_media_purge` | 0 |
  | `pano_stitch_v3` | 5 |
  | `floorplan_build` | 20 |
  | `floorplan_render` | 30 |
  | `video_to_tour` | 60 |
  | `video_to_world` | 100 |
  | `depth` | 2 |
  | `blur` | 2 |
  | `inpaint` | 3 |

## Review Focus

1. **Two workers claim at the same moment.** Each job must go to exactly one worker. Neither worker may block. → Task 2 `test_concurrent_claims_never_share_a_job`.
2. **A worker dies mid-job.** After the lease expires, recovery puts the job back to `pending` with backoff. On the last attempt, the job becomes `failed` and its credits are refunded once. → Task 2 `test_expired_lease_is_retried_then_failed`, Task 4 `test_final_failure_refunds_once`.
3. **Two parallel enqueues with credits for only one.** Exactly one succeeds. The other gets 402 `QUOTA_EXCEEDED`, and no orphan job row is left. → Task 4 `test_parallel_reserves_respect_balance`.
4. **A replayed or stale GPU webhook.** It is refused with 401. A duplicate `completed` event changes nothing. An event for a cancelled job does not revive it. → Task 7.
5. **Tour delete.** The purge removes R2 objects under the tour prefix in both buckets, and the Cloudinary folder `360ghar/tours/{tour_id}`. It skips a store when a live tour (for example a duplicate) still points at it through a scene URL, `tours.thumbnail_url`, `floor_plans.image_url` or `tour_worlds.url`. The Cloudinary purge runs when R2 is not configured. → Task 5.
6. **The WebSocket sees a change written by another session.** `test_ws_sees_commits_from_another_session` commits progress changes through `committed_session_factory` (real commits), and the poll loop reads them through its own session. The frame arrives within about 1 s. → Task 3.
7. **The worker process never starts the API schedulers or the FastAPI lifespan.** → Task 2 `test_worker_env_turns_schedulers_off`.
8. **The worker DB pools are big enough, and they are set in code.** Railway does not read Config as Code for a new service, so `apply_worker_env` sets the pools. The background pool is at least `WORKER_CONCURRENCY`. Queue bookkeeping uses the main pool. → Task 2 `test_worker_pool_budget`.
9. **A flagged or rejected tour is hidden on every public path:** the public tour, the public scenes page, the authenticated non-owner `GET /tours/{id}`, share pages and the property tour link. → Task 8.
10. **Legacy rows that have no payload** never run with empty arguments. → Task 2 `test_legacy_rows_without_payload_fail_without_retry`.

---

### Task 1: Schema v2 migration, models, enums and optional response fields

**Files:**
- Create: `supabase/migrations/20261216000000_tours_v2_schema.sql`, `supabase/migrations/20261216000100_tours_v2_queue_and_credits.sql`
- Create: `app/models/tour_v2.py` (`TourWorld`, `PlanModel`), `app/models/tour_credits.py` (`TourEntitlement`, `AICreditLedger`); export them from `app/models/__init__.py`
- Modify:
  - `app/models/tours.py`: new columns on `Tour`, `Scene`, `Hotspot`, `AIJob` and `TourLocation`; the `foreign_keys` fix. Do not add ORM relationships from `Tour` to the new tables (the DB FKs cascade). Services query `TourWorld` and `PlanModel` directly, so no async lazy load can occur;
  - `app/models/users.py`: `foreign_keys` on `User.tours`;
  - `app/models/enums.py`: the enums above.
- Create: `app/schemas/tour_assets.py` (the JSON shapes above)
- Modify: `app/schemas/tour.py`:
  - `Scene`: `position_m`, `heading_deg`, `floor_index`, `room_key`, `assets: SceneAssets|None`, `provenance`, `capture_meta`;
  - `PublicScene`: the same, except `assets: PublicSceneAssets|None` and no `capture_meta`;
  - `SceneCreate` / `SceneUpdate`: accept `position_m`, `heading_deg`, `floor_index` (0..200), `room_key` (≤64), `provenance`, `capture_meta`;
  - `TourCore`: `source_mode`;
  - `Tour`: `moderation_status`, `moderation_note`;
  - `TourCreate` / `TourUpdate`: `source_mode`;
  - `Hotspot`: `auto_source`;
  - `AIJobBase`: `queue`, `attempts`, `max_attempts`, `cost_credits`, `run_after`.
  - Every new field is optional with a default.
- Modify: `app/services/tour/scenes.py`, `app/services/tour/tours.py` so that they persist the new writable fields.
- Modify `app/services/tour/tours.py` `duplicate_tour`:
  - each new `Scene` also copies `vr_url`, `assets`, `provenance`, `position_m`, `heading_deg`, `floor_index`, `room_key` and `capture_meta`;
  - each new `Hotspot` also copies `auto_source`;
  - the new `Tour` copies `source_mode`;
  - it does not copy `storage_prefix` or the moderation fields (`moderation_status` stays `none`; `moderation_note`, `moderated_by` and `moderated_at` stay NULL).
- Modify, for the "Hotspot `auto_source` rules" table:
  - `app/services/tour/hotspots.py`: `create_hotspot(db, scene_id, user_id, data, *, auto_source: HotspotAutoSource = HotspotAutoSource.manual)`; `update_hotspot` sets `manual` when `position` or `target_scene_id` is in the sent fields; `update_hotspot_position` sets `manual`;
  - `app/services/tour_ai/background.py`: `apply_hotspot_suggestions` passes `auto_source=llm`; the `Hotspot(...)` rows in `_apply_spatial_navigation` and `_apply_spatial_tour_plan` get `auto_source=llm`;
  - `app/services/tour_ai/helpers.py`: `_ensure_navigation_hotspots` sets `auto_source=geometry`.
- Modify: `tests/unit/schemas/test_tour_contract.py`: `test_ai_job_type_enum_lists_the_written_types` lists all 21 `AIJobType` values (the 11 current values and the 10 new ones).
- Modify: `app/infrastructure/lifespan.py` only if `_verify_schema_columns` needs it. It must not, because the columns exist after migration.
- Test: `tests/unit/models/test_tour_v2_models.py`, `tests/unit/schemas/test_tour_v2_schemas.py`, `tests/api/test_tour_v2_fields.py`, `tests/unit/services/test_hotspot_auto_source.py`

**Interfaces:**
- Produces: the tables, columns and enums in "Pinned data shapes"; the models `TourWorld`, `PlanModel`, `TourEntitlement` and `AICreditLedger`; and the schemas in `app/schemas/tour_assets.py`.

- [x] **Step 1: Write the failing tests.**
  - `test_new_enum_values` checks the exact value lists.
  - `test_scene_v2_round_trip` creates a scene through `POST /api/v1/tours/{id}/scenes` with `position_m`, `heading_deg`, `floor_index`, `room_key`, `provenance` and `capture_meta`. `GET` returns them.
  - `test_public_scene_hides_original_and_capture_meta`.
  - `test_old_payloads_still_validate`: a v1 scene or tour JSON without the new keys validates and serialises with `null`.
  - `test_capture_meta_over_16kb_rejected` (422).
  - `test_plan_model_data_rejects_unknown_wall_ref`.
  - `test_hotspot_rest_create_sets_manual`.
  - `test_ai_job_defaults`: a new `AIJob` has `queue=cpu`, `attempts=0`, `max_attempts=3`, `cost_credits=0`.
  - `test_duplicate_tour_copies_v2_fields`: the source scene has `vr_url`, `assets`, `provenance`, `position_m`, `heading_deg`, `floor_index`, `room_key` and `capture_meta`, and its hotspot has `auto_source=llm`. The copy has the same values. The source tour has `storage_prefix` and `moderation_status=approved`. The copy has `storage_prefix=NULL` and `moderation_status=none`.
  - In `tests/unit/services/test_hotspot_auto_source.py`:
    - `test_apply_suggestions_sets_llm`;
    - `test_spatial_navigation_sets_llm` (provider mocked);
    - `test_ensure_navigation_hotspots_sets_geometry`;
    - `test_owner_position_update_sets_manual` (both `PATCH /hotspots/{id}` with `position` and `PUT /hotspots/{id}/position`);
    - `test_title_only_update_keeps_auto_source`.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement the migrations, models and schemas.**
- [x] **Step 4: Run the gates.**
  - `tests tests/unit/models/test_tour_v2_models.py tests/unit/schemas/test_tour_v2_schemas.py tests/api/test_tour_v2_fields.py tests/unit/services/test_hotspot_auto_source.py tests/unit/schemas/test_tour_contract.py tests/contract/test_enum_parity.py tests/api/test_tour_round1_api.py tests/api/test_tour_round2_api.py`, then `lint`, `types`, `drift`.
  - `drift` must pass with no new allowlist line.
  - After `drift` has built `drift_db_lane`, run `CONTRACT_DRIFT_DATABASE_URL=postgresql://test_user:test_password@localhost:55432/drift_db_lane uv run python -m pytest -q tests/contract/test_enum_parity.py tests/contract/test_schema_drift.py`.
  - Regenerate `docs/openapi.json`.
- [x] **Step 5: Commit.** `feat(tours-v2): add schema v2 tables, columns and optional fields`.

### Task 2: Durable job queue core, handler registry and worker process

**Files:**
- Modify:
  - `app/services/tour_ai/jobs.py`: queue functions;
  - `app/core/config.py`: worker settings and `DB_RESERVED_CLIENT_SLOTS: int = 0`;
  - `app/core/database.py`: add `DB_RESERVED_CLIENT_SLOTS` to the total in `_validate_database_pooler_config`;
  - `railway.toml` (API service only): add `DB_RESERVED_CLIENT_SLOTS = "5"` (the worker total from `apply_worker_env` at 1 worker replica) and a comment that the worker service is set up as in `docs/tours-v2.md`.
- Create:
  - `app/services/tour_ai/job_registry.py`;
  - `app/worker/__init__.py` (empty, no settings import), `app/worker/env.py`, `app/worker/runner.py`, `app/worker/__main__.py`.
- Do not create `railway.worker.toml` or `.railway/railway.ts` (see Decision Log D2).
- Modify: `Procfile` (add `worker: python -m app.worker`), `.dockerignore` (add `workers/`), `docs/repo-contract.json` (`tour_ai/job_registry.py`; add `app/worker` to `top_level_paths`).
- Test:
  - `tests/integration/tour_queue/__init__.py` (empty), `tests/integration/tour_queue/conftest.py`: `committed_session_factory`, `committed_user`;
  - `tests/integration/tour_queue/test_queue_claim.py`;
  - `tests/unit/worker/__init__.py` (empty), `tests/unit/worker/test_worker_runner.py`, `tests/unit/worker/test_worker_env.py`, `tests/unit/worker/test_worker_pool_budget.py`;
  - `tests/unit/core/test_database_pooler_config.py`, extended.

**Interfaces:**
- **Settings.**

  | Setting | Default |
  |---|---|
  | `WORKER_QUEUES` | `"cpu,gpu"` |
  | `WORKER_CONCURRENCY` | 2 |
  | `WORKER_POLL_INTERVAL_S` | 2.0 |
  | `WORKER_LEASE_S` | 120 |
  | `WORKER_HEARTBEAT_S` | 30 |
  | `WORKER_RECOVERY_INTERVAL_S` | 60 |
  | `WORKER_SHUTDOWN_GRACE_S` | 25 |
  | `WORKER_SCHEMA_WAIT_MAX_S` | 60 |
  | `JOB_RETRY_BASE_S` | 30 |
  | `JOB_RETRY_MAX_S` | 900 |
  | `JOB_STALE_PROCESSING_S` | 900 |
- **`job_registry.py`.**
  - `JobContext(job_id: str, job_type: AIJobType, user_id: int, tour_id: str|None, scene_id: str|None, payload: dict[str, Any], input_ref: str|None, attempt: int, worker_id: str)`. Frozen dataclass.
  - `AwaitingExternal(external_id: str, deadline: datetime)`.
  - `HandlerResult = dict[str, Any] | AwaitingExternal | None`. `None` means the handler wrote a final status itself.
  - `JobHandler = Callable[[JobContext], Awaitable[HandlerResult]]`.
  - `CancelHook = Callable[[AIJob], Awaitable[None]]`.
  - `JobSpec(job_type, queue: AIJobQueue, handler, max_attempts: int = 3, timeout_s: int = 900, on_cancel: CancelHook | None = None)`. `on_cancel` lets a job type stop external work on cancel (Task 7 uses it for GPU jobs). `job_registry.py` imports no module that imports `jobs.py`, so there is no import cycle.
  - `class NonRetryableJobError(Exception)`.
  - `register_job(spec)`: raises on a duplicate.
  - `get_job_spec(job_type: str | AIJobType) -> JobSpec | None`.
  - `registered_job_types() -> frozenset[AIJobType]`.
  - `load_default_handlers() -> None`: imports `app.services.tour_ai.handlers` when it exists. Idempotent.
  - `registry_override() -> contextmanager`: for tests.
- **`jobs.py`.** No function commits unless stated.
  - `retry_delay_s(attempts: int) -> float = min(JOB_RETRY_BASE_S · 2^(attempts−1), JOB_RETRY_MAX_S)`.
  - `async enqueue_job(db, *, user_id, job_type: AIJobType, tour_id=None, scene_id=None, payload=None, input_ref=None, charge: bool = True, run_after=None) -> AIJob`.
    - It stores `payload or {}`. A new row never has a NULL payload, so `payload IS NULL` marks a legacy row (written by `create_ai_job` before Task 3).
    - Queue and `max_attempts` come from `get_job_spec`. Default: `cpu`, 3.
    - The function commits and refreshes. Task 4 adds the credit reserve here, before the commit.
  - `async claim_next_job(db, *, queues: Sequence[AIJobQueue], worker_id: str, lease_s: int) -> AIJob | None`:
    - selects `status='pending' AND payload IS NOT NULL AND queue = ANY(:queues) AND run_after <= now()`, `ORDER BY run_after, created_at`, `LIMIT 1 FOR UPDATE SKIP LOCKED`;
    - sets `status=processing`, `attempts += 1`, `locked_by`, `lease_until = now()+lease`, `heartbeat_at`, and `started_at` when it is null;
    - commits.
  - `async heartbeat_job(db, job_id, worker_id, *, lease_s, progress: int|None = None) -> bool`. Returns False when the row is not `processing` with `locked_by == worker_id`. Commits.
  - **Owner guard** for `complete_job` and `fail_job`. The row must be `processing`, and:
    - when `worker_id` is set: `locked_by == worker_id`;
    - when `worker_id` is `None` (an external job after `mark_awaiting_external`; Task 7 webhook and sweep): `external_id` is set and equals the row's `external_id`.
    - When the guard does not match, the function writes nothing, logs a warning and returns `None`.
  - `async complete_job(db, job_id, worker_id: str | None, result: dict|None, *, external_id: str | None = None) -> AIJob | None`. Validates with `validate_ai_result`, sets `completed`, `progress=100`, `completed_at`, clears the lease, and commits.
  - `async fail_job(db, job_id, worker_id: str | None, error_message, *, retryable: bool, external_id: str | None = None) -> AIJob | None`:
    - when retryable and `attempts < max_attempts`: `status=pending`, `run_after = now()+retry_delay_s(attempts)`, and clear `lease_until`, `locked_by`, `heartbeat_at` and `external_id` (so a late GPU event for the old attempt cannot complete the new one);
    - otherwise: `failed`, `completed_at`, then `_on_job_terminal`;
    - commits.
  - `async release_job(db, job_id, worker_id) -> None`. For shutdown: `pending`, `attempts −= 1`, `run_after = now()`.
  - `async mark_awaiting_external(db, job_id, worker_id, *, external_id, deadline) -> None`. Status stays `processing`. Sets `external_id`, `lease_until = deadline`, `locked_by = NULL`.
  - `async recover_expired_leases(db, *, now=None) -> int`. It locks rows with `FOR UPDATE SKIP LOCKED` and covers two kinds of row:
    - `processing` rows with `payload IS NOT NULL`, `lease_until < now` and `external_id IS NULL`: they go through the internal fail path with `retryable=True` and the message `"lease expired"`;
    - legacy rows: `payload IS NULL`, status `pending` or `processing`, and `updated_at < now − JOB_STALE_PROCESSING_S`. They become `failed` with the message `"legacy job without payload"`, with no retry and no attempt change, then `_on_job_terminal`. The stale window keeps recovery from failing a row that an old API process (rolling deploy) still runs in memory.
    - Recovery uses an internal `_fail_row(db, job, message, *, retryable)` that skips the owner guard, because the owner is gone.
  - `async cancel_ai_job(db, job_id, user_id) -> bool`: after it commits `cancelled` and calls `_on_job_terminal`, it calls `get_job_spec(job.job_type).on_cancel(job)` when the spec has a hook and `job.external_id` is set. The call runs after the commit, so it holds no row lock. It is best effort: it logs an exception and does not raise.
  - `async _on_job_terminal(db, job) -> None`. A no-op hook. Task 4 adds the refund. `update_job_status` (final `failed`/`cancelled`), `fail_job`, `cancel_ai_job` and recovery all call it.
- **`app/worker/env.py`.**
  - `WORKER_FORCED_ENV: Mapping[str, str]`:
    - scheduler flags: `SERVERLESS_ENABLED=true`, `AUTO_BLOG_ENABLED=false`, `ENABLE_NOTIF_SCHEDULER=false`, `VECTOR_SYNC_ENABLED=false`, `DATA_HUB_ENABLED=false`. Read `_register_scheduler_jobs` in `app/infrastructure/lifespan.py` and add any other scheduler flag that it uses;
    - pools: `DB_USE_NULL_POOL=false`, `DB_POOL_SIZE=2`, `DB_MAX_OVERFLOW=0`, `DB_BG_MAX_OVERFLOW=0`.
  - `WORKER_DEFAULT_ENV = {"DB_REPLICA_COUNT": "1", "DB_RESERVED_CLIENT_SLOTS": "12"}`. These describe the deployment, not the process, so the service env can set them. `12` is the API total (8+2+2+0) at 1 API replica.
  - `worker_bg_pool_size(concurrency: int) -> int` returns `concurrency + 1`. Each runner holds one background session for its whole run, and no runner opens a second one (checked: `background.py`, `scene_analysis.py`, `hotspot_suggestions.py`, `stitch.py`). The extra connection is spare.
  - `worker_client_total(concurrency: int) -> int` returns `2 + 0 + worker_bg_pool_size(concurrency) + 0` (5 at concurrency 2).
  - `apply_worker_env(environ=os.environ) -> None`:
    - writes every `WORKER_FORCED_ENV` value (override, not `setdefault`; Railway shared variables can copy the API pool values to the worker);
    - writes `DB_BG_POOL_SIZE = str(worker_bg_pool_size(int(environ.get("WORKER_CONCURRENCY", "2"))))`;
    - writes `WORKER_DEFAULT_ENV` with `setdefault`.
- **`app/worker/runner.py`.**
  - `Worker(*, worker_id, queues, concurrency, poll_interval_s, lease_s, heartbeat_s, recovery_interval_s, session_factory=None)`.
    - `session_factory` is for queue bookkeeping (claim, heartbeat, complete, fail, release, recovery, and the Task 7 sweep). `None` means `AsyncSessionLocal` (the main pool, 2 connections). Each bookkeeping call opens a short session and closes it.
    - Handlers keep `get_bg_session_factory()` (the background pool, `concurrency + 1` connections). New handlers in Tasks 5–7 do the same.
    - At construction, raise `RuntimeError` when `settings.DB_BG_POOL_SIZE + settings.DB_BG_MAX_OVERFLOW < concurrency`.
  - `async run_once() -> bool`: claims and runs at most one job. For tests.
  - `async run_forever(stop: asyncio.Event)`.
  - `async recover() -> int`.
  - `async wait_for_queue_schema(stop) -> None`: reads `information_schema.columns` for `ai_jobs.queue`, `ai_jobs.payload` and `ai_jobs.lease_until`. While any is missing, it logs a warning and waits 5 s, doubling up to `WORKER_SCHEMA_WAIT_MAX_S`. It does not exit, so the service does not restart-loop before the API pre-deploy migration has run.
  - `make_worker_id() -> str`: `host:pid:hex6`, at most 64 characters.
- **Run rules.**
  - `run_forever` calls `wait_for_queue_schema` first.
  - Run the handler under `asyncio.wait_for(spec.timeout_s)`. Start a heartbeat task every `heartbeat_s`. When `heartbeat_job` returns False, cancel the handler task.
  - On `AIJobCancelledError`: stop quietly.
  - On `NonRetryableJobError`: `fail_job(retryable=False)`.
  - On a timeout or another exception: `fail_job(retryable=True)`.
  - On a dict result: `complete_job`. On `AwaitingExternal`: `mark_awaiting_external`.
  - On `None` while the row is still `processing`: `fail_job(retryable=False, "handler ended without a final status")`.
  - A claimed row whose type has no spec: `fail_job(retryable=False, "no handler for job type")`.
  - On SIGTERM: stop claiming, wait `WORKER_SHUTDOWN_GRACE_S`, then `release_job` the jobs that still run.
  - Run `recover()` at start and every `recovery_interval_s`.
  - The worker never builds `create_app()` or the lifespan.
- **`__main__.py`.** It calls `apply_worker_env()` before any `app.core.config` import. It then initialises logging and Sentry, calls `load_default_handlers()`, and runs the worker.
- **Railway.** Railway does not read Config as Code for a new service (docs.railway.com/infrastructure-as-code: "New services cannot opt into Config as Code"). The worker therefore gets its pools and scheduler flags from `apply_worker_env` in code, not from a file. Task 10 documents the service setup (start command `python -m app.worker`, restart policy `ALWAYS`, no health check, no pre-deploy command, env) for the dashboard and as a `.railway/railway.ts` snippet. Creating the service is NOT-RUN.

- [x] **Step 1: Write the failing tests.**
  - `test_claim_marks_processing_and_sets_lease`.
  - `test_concurrent_claims_never_share_a_job`: two sessions, 5 jobs, ten parallel claims. Every job is claimed once.
  - `test_claim_respects_run_after_and_queue`.
  - `test_claim_skips_rows_without_payload`.
  - `test_enqueue_stores_empty_payload_not_null`.
  - `test_heartbeat_extends_lease_and_detects_cancel`.
  - `test_expired_lease_is_retried_then_failed`: `max_attempts=2`. The first expiry gives `pending` and a later `run_after`. The second gives `failed`.
  - `test_legacy_rows_without_payload_fail_without_retry`: one `pending` and one `processing` row with `payload=NULL` and `updated_at` older than `JOB_STALE_PROCESSING_S`. After `recover_expired_leases`, both are `failed` with `"legacy job without payload"`, `attempts` is unchanged, and no handler ran. A fresh legacy `pending` row (inside the window) is neither claimed nor failed.
  - `test_release_job_restores_attempt`.
  - `test_external_job_complete_and_fail_need_matching_external_id`: after `mark_awaiting_external`, `complete_job(worker_id=None, external_id=<stored>)` completes; a wrong `external_id` returns `None` and writes nothing; `fail_job(worker_id=None, retryable=True, external_id=<stored>)` gives `pending` with `external_id=NULL`.
  - `test_cancel_calls_on_cancel_hook_after_commit`: a spec with an `on_cancel` mock and a row with `external_id`. The hook gets the cancelled row. A hook that raises does not change the return value.
  - Worker tests use `registry_override`:
    - `test_worker_completes_dict_result`;
    - `test_worker_retries_on_exception`;
    - `test_worker_non_retryable`;
    - `test_worker_timeout_fails_retryable`;
    - `test_worker_stops_quietly_on_cancel`;
    - `test_worker_awaiting_external`;
    - `test_worker_bookkeeping_uses_given_factory`: the bookkeeping calls use the `session_factory` argument, not `get_bg_session_factory()`;
    - `test_worker_waits_for_queue_schema`: with the column check patched to return "missing" twice, `run_forever` sleeps with backoff and then claims; it does not raise.
  - `test_worker_env_turns_schedulers_off`: after `apply_worker_env`, a fresh `Settings()` has the flags off. Importing `app.worker.runner` does not import `app.factory`. The scheduler from `get_scheduler()` is not running.
  - `test_worker_env_overrides_pools_and_keeps_deploy_values`: an environ with `DB_POOL_SIZE=8` and `DB_RESERVED_CLIENT_SLOTS=20` gives `DB_POOL_SIZE=2` and keeps `20`.
  - In `test_worker_pool_budget.py` (it reads `WORKER_FORCED_ENV` and `railway.toml`, not a worker file):
    - `test_bg_pool_covers_concurrency`: for concurrency 1, 2, 4 and 8, `worker_bg_pool_size(c) >= c`, and `Worker(...)` raises when the bg pool is smaller than the concurrency;
    - `test_worker_and_api_fit_the_budget`: `worker_client_total(2) + 12 × API DB_REPLICA_COUNT ≤ DB_POOLER_CLIENT_BUDGET` from `railway.toml`;
    - `test_api_reserves_worker_slots`: `railway.toml` `DB_RESERVED_CLIENT_SLOTS == str(worker_client_total(2))`, and `WORKER_DEFAULT_ENV["DB_RESERVED_CLIENT_SLOTS"]` equals the API total in `railway.toml`;
    - `test_no_worker_config_as_code_file`: `railway.worker.toml` does not exist.
  - `test_reserved_slots_count_toward_budget`.
- [x] **Step 2: Run.** Expect FAIL. (See S6: the queue code came before most tests; mutation checks replace this step.)
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/integration/tour_queue tests/unit/worker tests/unit/core/test_database_pooler_config.py tests/unit/services/test_tour_ai_job_cancel.py`, then `lint`, `types`.
- [x] **Step 5: Commit.** `feat(tour-jobs): add durable job queue, handler registry and worker process`.

### Task 3: Move every background caller onto the queue; poll job rows for `/ws/jobs` and `/ws/user`

**Files:**
- Create: `app/services/tour_ai/handlers.py`. It registers a `JobSpec` (queue `cpu`) for each of the 11 existing job types: `analyze_scene`, `analyze_scenes`, `generate_description`, `generate_descriptions`, `generate_tour`, `optimize_tour`, `spatial_connect`, `analyze_floor_plan`, `suggest_hotspots`, `suggest_tour_hotspots` and `panorama_stitch`. Register it in `docs/repo-contract.json`.
- Modify:
  - `app/services/tour_ai/background.py`, `stitch.py`, `scene_analysis.py`, `hotspot_suggestions.py`: replace every `create_ai_job(...)` + `_track_background_task(_run_with_semaphore(_run_x(job.id, …)))` pair with `enqueue_job(db, user_id=…, job_type=…, tour_id=…, scene_id=…, payload={…})`.
  - `app/services/tour_ai/helpers.py`: delete `_track_background_task`. Delete `_run_with_semaphore`, `_AI_TASK_SEMAPHORE` and `_BACKGROUND_TASKS` when nothing uses them.
  - `app/services/tour_ai/__init__.py`: the exports.
  - `app/services/tour_ai/jobs.py`: `update_job_status` no longer calls `ws_manager.send_job_update`, `broadcast_job_completion` or `broadcast_job_error`. After this task every job ends in the worker process, which has no sockets. `/ws/user` gets job notices from its own poll (below).
  - `app/core/websocket.py`: extract pure builders `job_completed_notification(job_id, completed_at) -> dict` and `job_failed_notification(job_id, error_message, completed_at) -> dict`. They return the same `notification` data as `broadcast_job_completion` and `broadcast_job_error` today (`type` `job_completed` or `job_failed`, the same titles and messages). The two broadcast methods use the builders.
  - `app/api/api_v1/endpoints/websocket.py`: polling for `/ws/jobs/{job_id}` and `/ws/user`.
- Test (rewrite):
  - `tests/api/test_scene_stitch_endpoint.py`, `tests/api/test_ai_spatial_connect_api.py`, `tests/unit/services/test_tour_round2_services.py`: assert an enqueued row with the payload, not a patched `_track_background_task`;
  - `tests/unit/services/test_tour_ai_job_cancel.py`: replace `test_background_runner_stops_quietly…` with a worker-level test;
  - `tests/unit/core/test_websocket_channels.py`.
- Test (new):
  - `tests/unit/services/tour_ai/test_job_handlers.py`;
  - `tests/unit/core/test_websocket_job_polling.py`;
  - `tests/integration/tour_queue/test_queue_handlers.py` and `tests/integration/tour_queue/test_ws_job_polling_db.py`. They are in `tests/integration/tour_queue/` because `committed_session_factory` lives in that folder's `conftest.py`.

**Interfaces:**
- **Payload rule.** `payload` is the keyword arguments of the existing `_run_x` function except `job_id`, as JSON. The handler is `lambda ctx: _run_x(ctx.job_id, **ctx.payload)` and returns `None`.
- **Poll session.** `websocket.py` has a module attribute `_poll_session_factory = AsyncSessionLocal`. Both poll loops open a new short session from it for each read. Tests that need real commits set it to `committed_session_factory` (same event loop, same `test_engine`).
- **`/ws/jobs/{job_id}`.** `JOB_POLL_INTERVAL_S = 1.0`. `websocket_job_updates` sends the snapshot and then runs `_serve_job(websocket, job_id, user_id)`:
  - wait on `receive()` with timeout `JOB_POLL_INTERVAL_S`; answer `ping` with `pong`;
  - on each timeout, read the row with `tour_ai.get_ai_job` in a new `_poll_session_factory()` session;
  - send `job_frame` only when `(status, progress, error_message, result)` changed;
  - send a heartbeat after 30 s of no frames;
  - stop polling after a terminal frame, but keep answering pings until the client closes;
  - close with 4004 if the job disappears.
  - Remove `manager.connect_job` and `job_snapshot_section` use from this route.
- **`/ws/user`.** `USER_JOB_POLL_INTERVAL_S = 5.0`. After `connected`, `_serve_user(websocket, user_id)`:
  - sets `since = now()` at connect (no backlog);
  - waits on `receive()` with timeout `USER_JOB_POLL_INTERVAL_S`; answers `ping` with `pong`;
  - on each timeout, reads `ai_jobs` rows with `user_id = :user_id AND status IN ('completed', 'failed') AND completed_at > :since`, ordered by `completed_at, id`, at most 20, in a new `_poll_session_factory()` session (index `idx_ai_jobs_user_id`);
  - sends one `notification` frame per row, built with `job_completed_notification` or `job_failed_notification`, and moves `since` to the last `completed_at`;
  - keeps `manager.connect_user`, so other in-process user notifications still arrive.
  - This works with more than one API replica. A `cancelled` job sends no notice (the user cancelled it).
- [x] **Step 1: Write the failing tests.**
  - `test_every_job_type_has_a_handler`: `registered_job_types()` ⊇ the 11 types.
  - `test_no_in_process_background_tasks`: AST-scan `app/services/tour_ai/*.py`. There is no `_track_background_task` and no `asyncio.create_task`.
  - `test_generate_tour_enqueues_payload`.
  - `test_stitch_endpoint_enqueues_payload` (202, row `pending`, payload has `frame_urls`).
  - `test_update_job_status_sends_no_socket_frames`: `ws_manager` mocked; no call.
  - In `tests/integration/tour_queue/test_queue_handlers.py`: `test_handler_calls_runner_with_payload`: patch `_run_tour_generation` and run `Worker.run_once` on a committed job.
  - In `tests/unit/core/test_websocket_job_polling.py`:
    - `test_ws_pushes_only_changes`: `get_ai_job` returns processing/10, then processing/10, then processing/60, then completed. Patch the interval to 0.01. Expect exactly 3 frames in order;
    - `test_ws_stops_polling_after_terminal`;
    - `test_ws_user_sends_job_notices_from_poll`: the poll query is patched to return one completed and one failed row. Expect two `notification` frames with the same `data` keys and `type` values as the old broadcasts, and no repeat on the next poll.
  - In `tests/integration/tour_queue/test_ws_job_polling_db.py`: `test_ws_sees_commits_from_another_session`. Set `_poll_session_factory` to `committed_session_factory`. Commit a job (`processing`, 10). Run `_serve_job` with a fake socket (its `receive()` waits on an event) in the same event loop. From another `committed_session_factory()` session, commit progress 60 and then `completed`. Expect frames for 60 and `completed`, then the poll stops. Also `test_ws_user_sees_job_finished_in_another_session` for `_serve_user`.
- [x] **Step 2: Run.** Expect FAIL. (See S8.)
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/unit/services/tour_ai tests/integration/tour_queue tests/unit/services/test_tour_stitch.py tests/unit/services/test_tour_ai_completion.py tests/unit/services/test_tour_round2_services.py tests/unit/services/test_tour_ai_job_cancel.py tests/api/test_scene_stitch_endpoint.py tests/api/test_ai_spatial_connect_api.py tests/api/test_ai_tour_upload.py tests/unit/core/test_websocket_channels.py tests/unit/core/test_websocket_job_polling.py tests/unit/core/test_websocket.py tests/unit/core/test_websocket_auth_frames.py tests/unit/core/test_pr47_review_fixes.py`, then `lint`, `types`.
- [x] **Step 5: Commit.** `refactor(tour-ai): run tour AI jobs on the queue; poll job rows for websocket progress`.

### Task 4: Credits, entitlements, burst limits and the balance endpoint

**Files:**
- Create: `app/services/tour_credits/__init__.py`, `costs.py`, `service.py` (register them); `app/schemas/tour_credits.py`.
- Modify:
  - `app/core/exceptions.py`: `QuotaExceededError(BaseAPIException)`, status 402, `error_code="QUOTA_EXCEEDED"`. It takes `details` with the keys in "Quota rules".
  - `app/services/tour_ai/jobs.py`: `enqueue_job` reserves when `charge` is set and the cost is above 0. `_on_job_terminal` refunds.
  - `app/core/config.py`: the grant settings.
  - `app/api/api_v1/endpoints/ai.py`:
    - add `GET /credits`;
    - add an `ai_limit()` dependency on every job-creating route: `tours-ai:analyze` 10/min, `tours-ai:connect-spatial` 5/min, `tours-ai:generate` 3/min and 20/hour, `tours-ai:scene-hotspots` 10/min, `tours-ai:descriptions` 10/min;
    - on `POST /tours/generate`, call `assert_can_afford` before the uploads.
  - `app/api/api_v1/endpoints/scenes.py`: `tours-ai:stitch` 6/min on `POST /{scene_id}/stitch`.
- Test: `tests/integration/tour_queue/test_credits.py`, `tests/unit/services/test_tour_credits_costs.py`, `tests/api/test_tour_ai_limits_and_credits.py`

**Interfaces:**
- `JOB_CREDIT_COSTS: Mapping[AIJobType, int]` and `credit_cost(job_type) -> int`. Every `AIJobType` has an entry.
- `default_tier_for_role(role) -> TourTier`, `tier_default_grant(tier) -> int`, `current_period(now=None) -> str`, `period_reset_at(period) -> datetime`.
- `@dataclass CreditSummary(user_id, tier, monthly_grant, period, balance, used, refunded, adjusted, resets_at, granted_by: int|None)`.
- `async get_entitlement(db, user_id, *, lock=False) -> TourEntitlement`. Lazy insert; it syncs the tier to the role default while `granted_by` is NULL.
- `async ensure_monthly_grant(db, user_id, ent, period) -> None`.
- `async get_credit_summary(db, user_id) -> CreditSummary`.
- `async assert_can_afford(db, user_id, job_type) -> None`. No lock.
- `async reserve_credits(db, *, user_id, job, cost) -> None`. No commit. Sets `job.cost_credits`.
- `async refund_job_credits(db, job) -> bool`. No commit. Idempotent.
- `async grant_tier(db, *, user_id, tier, monthly_grant: int|None, admin_id) -> TourEntitlement`. Commits.
- `async adjust_credits(db, *, user_id, delta, note, admin_id) -> AICreditLedger`. Commits.
- **Schemas.**
  - `TourCreditSummary {tier, monthly_grant, period, balance, used, refunded, adjusted, resets_at, costs: dict[str, int]}`.
  - `CreditLedgerEntry {id, user_id, delta, reason, period, job_id, note, created_by, created_at}`.
  - `TourEntitlementResponse {user_id, tier, monthly_grant, granted_by, updated_at}`.
- `GET /api/v1/ai/credits` (Bearer) returns `TourCreditSummary`.

- [x] **Step 1: Write the failing tests.**
  - `test_role_defaults` covers agent, admin and user.
  - `test_monthly_grant_inserted_once` covers two reads.
  - `test_reserve_debits_and_sets_cost`.
  - `test_quota_exceeded_envelope`: 402, the code and every details key.
  - `test_parallel_reserves_respect_balance`: balance 10, cost 10, two parallel `enqueue_job` calls. Exactly one row is left.
  - `test_final_failure_refunds_once`: `fail_job(retryable=False)` twice gives one refund row.
  - `test_retry_does_not_refund`.
  - `test_no_refund_without_reserve`: the final failure of a `charge=False` job and of a legacy row (no reserve row) writes no ledger row.
  - `test_cancel_refunds`.
  - `test_refund_uses_reserve_period` (freezegun across a month change).
  - `test_admin_grant_overrides_role`.
  - `test_get_credits_endpoint`.
  - `test_every_tour_ai_route_has_ai_limit`: walk `ai.router` and `scenes.router` POST routes that create jobs. Each has an `AILimit` in its dependant.
  - `test_burst_limit_returns_429` (11th analyze call).
  - `test_generate_checks_quota_before_upload`: `upload_batch` is not called when the user cannot afford the job.
- [x] **Step 2: Run.** Expect FAIL. (Seen: the three new test files fail at collection, because `app.services.tour_credits` does not exist.)
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/integration/tour_queue tests/unit/services/test_tour_credits_costs.py tests/api/test_tour_ai_limits_and_credits.py tests/contract/test_error_envelope.py`, then `lint`, `types`. Update the path baseline; regenerate `docs/openapi.json`. (Also run every test that reaches `enqueue_job`; see S12.)
- [x] **Step 5: Commit.** `feat(tour-credits): reserve and refund credits per job; add burst limits and balance endpoint`.

### Task 5: R2 storage module, presigned uploads and tour purge (DPDP)

**Files:**
- Modify: `pyproject.toml` and `uv.lock` (add `boto3`; check its current version on PyPI first). `app/core/config.py`: R2 settings. Add `R2_SECRET_ACCESS_KEY` and `R2_ACCESS_KEY_ID` to `SECRET_FIELD_NAMES`.
- Create: `app/services/r2/__init__.py`, `service.py`, `memory.py`, `keys.py`; `app/services/tour_media/__init__.py`, `purge.py`; `app/schemas/tour_uploads.py`; `app/api/api_v1/endpoints/tour_uploads.py` (router mounted at `/tours` in `api.py`).
- Modify:
  - `app/services/cloudinary/service.py`: `delete_by_prefix(prefix: str) -> int`, over resource types image, video and raw and delivery types upload and authenticated, through `api.delete_resources_by_prefix`, then `api.delete_folder`. A missing folder is not an error.
  - `app/services/tour/tours.py`: `delete_tour` enqueues `tour_media_purge` (`charge=False`). `create_tour` does not set `storage_prefix`; the upload route sets it lazily with `ensure_tour_storage_prefix`.
  - `app/services/tour_ai/handlers.py`: register `tour_media_purge`.
  - `app/schemas/tour.py`: `TourMediaPurgeResult` in `AI_RESULT_MODELS` and in `AIJobResultUnion`.
- Test: `tests/unit/services/r2/__init__.py`, `tests/integration/r2/__init__.py`, `tests/unit/services/tour_media/__init__.py` (empty), `tests/unit/services/r2/test_keys.py`, `tests/unit/services/r2/test_memory_store.py`, `tests/integration/r2/test_s3_object_store.py` (moto), `tests/api/test_tour_uploads.py`, `tests/unit/services/tour_media/test_purge.py`

**Interfaces:**
- **Settings.** `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_PRIVATE_BUCKET`, `R2_PUBLIC_BUCKET`, `R2_PUBLIC_BASE_URL`, `R2_ENDPOINT`. All default to `""`. The endpoint is `R2_ENDPOINT` or `https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com`, region `auto`, SigV4, path-style addressing.
- **`service.py`.**
  - `class R2NotConfiguredError(ServiceUnavailableException)`, code `R2_NOT_CONFIGURED`.
  - `@dataclass PresignedRequest(url, method, headers: dict[str, str], expires_at)`.
  - `@dataclass ObjectInfo(key, size_bytes, content_type, etag)`.
  - `class ObjectStore(Protocol)`:
    - attributes `private_bucket`, `public_bucket`;
    - `presign_put(bucket, key, *, content_type, content_length|None, expires_s=900) -> PresignedRequest`;
    - `presign_part(bucket, key, upload_id, part_number, *, expires_s=21600) -> str`;
    - `presign_get(bucket, key, *, expires_s=900) -> str`;
    - `public_url(key) -> str`;
    - async `create_multipart(bucket, key, *, content_type) -> str`;
    - async `complete_multipart(bucket, key, upload_id, parts: list[tuple[int, str]])`;
    - async `abort_multipart(...)`;
    - async `put_bytes(bucket, key, data, *, content_type, cache_control=None)`;
    - async `get_bytes(bucket, key, *, max_bytes) -> bytes`;
    - async `head(bucket, key) -> ObjectInfo|None`;
    - async `delete_prefix(bucket, prefix) -> int`.
  - `S3ObjectStore` (boto3; network calls in `asyncio.to_thread`).
  - `get_object_store()` raises `R2NotConfiguredError`. `set_object_store(store|None)` is for tests. `InMemoryObjectStore` lives in `memory.py`.
- **`keys.py`.** The layout above:
  - `new_storage_prefix()`;
  - `async ensure_tour_storage_prefix(db, tour) -> str`: `UPDATE … WHERE storage_prefix IS NULL`, then re-read; no commit. Callers: the upload ticket route (this task) and `build_gpu_request` (Task 7);
  - `upload_key(prefix, kind, upload_id, ext)`;
  - `job_key(prefix, job_id, name)`;
  - `scene_public_base(prefix, scene_id, rev)`;
  - `world_key(prefix, world_id, name)`;
  - `parse_tour_key(key) -> (prefix, folder)`.
- **Routes** (owner of the tour; a foreign tour gives 404):
  - `POST /api/v1/tours/{tour_id}/uploads`. It calls `get_object_store()` first (503 `R2_NOT_CONFIGURED`), then `ensure_tour_storage_prefix`, then commits. Body `TourUploadCreate {kind: TourUploadKind, filename (1..255), content_type, size_bytes > 0}`. Returns 201 `TourUploadTicket {key, kind, multipart: bool, method: "PUT", url|None, headers, multipart_upload_id|None, part_size|None, parts: [{part_number, url}], expires_at}`.
    - A file of at most 100 MiB gets a single PUT, signed with Content-Type and Content-Length.
    - A larger file gets multipart with 64 MiB parts; all part URLs are issued now.
    - Size and type limits per kind:

      | Kind | Max size | Content types |
      |---|---|---|
      | `pano_original` | 200 MiB | `image/jpeg`, `image/png`, `image/webp` (no HEIC: Pillow cannot decode it without `pillow-heif`; clients convert HEIC to JPEG) |
      | `video` | 4 GiB | mp4, quicktime |
      | `capture_log` | 500 MiB | zip |
      | `floor_plan` | 50 MiB | image/*, pdf |
      | `roomplan` | 200 MiB | json, usdz |

      Out of limits gives 422 `UPLOAD_LIMIT_EXCEEDED` or `UPLOAD_TYPE_NOT_ALLOWED`.
  - `POST /api/v1/tours/{tour_id}/uploads/complete`. Body `TourUploadComplete {key, multipart_upload_id|None, parts: [{part_number, etag}]|None}`. The client reads the `ETag` header of each part PUT (the private bucket CORS exposes it). Returns `TourUploadResult {key, kind, size_bytes, content_type}`. The key must sit under this tour's prefix, otherwise 404 `UPLOAD_NOT_FOUND`. A missing object gives 409 `UPLOAD_NOT_IN_STORAGE`. An object over the kind limit is deleted and gives 422.
  - `POST /api/v1/tours/{tour_id}/uploads/abort`. Body `TourUploadAbort {key, multipart_upload_id}`. Aborts the multipart upload and deletes the object if it exists. Returns 204.
- **`purge.py`.** `async purge_tour_media(ctx) -> dict`. Payload `{tour_id, storage_prefix|None}`. The R2 part and the Cloudinary part run separately; one part never blocks the other.
  - **Still deleted.** When the tour row has `deleted_at IS NULL` (no restore path exists today, but one may come), skip both parts with `skipped_reason="tour_not_deleted"`.
  - **Media references of a tour** (`_tour_media_refs(db, tour_ids)`): every scene `image_url`, `thumbnail_url`, `vr_url` and `assets::text`; `tours.thumbnail_url`; every `floor_plans.image_url`; every `tour_worlds.url`. `duplicate_tour` copies `tours.thumbnail_url` (Cloudinary `tours/{id}/thumbnail`) and `floor_plans.image_url`, so the scene URLs alone are not enough.
  - **Guard.** Read the media references of every live tour (`deleted_at IS NULL`, `id ≠ tour_id`) that contain `t/{prefix}/` or `/tours/{tour_id}/`:
    - a reference that contains `t/{prefix}/` skips the R2 part (`r2_skipped_reason="referenced_by_live_tour"`);
    - a reference that contains `/tours/{tour_id}/` skips the Cloudinary part (`cloudinary_skipped_reason="referenced_by_live_tour"`).
  - **R2 part.**
    - When `storage_prefix` is NULL, skip it with `r2_skipped_reason="no_storage_prefix"`. The prefix is set lazily on the first upload, so such a tour has no R2 objects.
    - When the prefix is set and R2 is not configured, run the Cloudinary part first, then raise a retryable error `"R2 not configured; objects under t/{prefix}/ remain"`. The job retries and then ends `failed`, so an admin sees that R2 objects remain. A retry runs the Cloudinary part again; that is idempotent.
    - Otherwise, delete the prefix `t/{prefix}/` in both buckets.
  - **Cloudinary part.** `delete_by_prefix("360ghar/tours/{tour_id}/")`. It does not need R2.
  - **Cascade re-check.** Before it deletes, the handler reads this tour's own media references and collects the other tour ids and prefixes that they point at (`/tours/{other_id}/`, `t/{other_prefix}/`). After it deletes, it enqueues `tour_media_purge` (`charge=False`) for each of those tours that is soft-deleted. This closes the gap where the original tour is deleted first (its purge is skipped because a duplicate uses its media) and the duplicate is deleted later.
  - Returns `TourMediaPurgeResult {tour_id, r2_private_deleted, r2_public_deleted, cloudinary_deleted, r2_skipped_reason|None, cloudinary_skipped_reason|None, skipped_reason|None}`.
  - Files outside the tour folder (wizard uploads in `uploads/{user_id}`, media library rows) are not purged. This is an open item.
- **Bucket CORS** goes into `docs/tours-v2.md` in Task 10. Private bucket: PUT, GET, HEAD from `https://tours.360ghar.com` and the dev origins; expose `ETag`. Public bucket: GET, HEAD from `*`.

- [x] **Step 1: Write the failing tests.**
  - `test_purge_cascades_to_deleted_source_tour`: delete the original, then the duplicate. Both media sets are gone at the end.
  - `test_purge_skips_live_tour`.
  - `test_purge_guard_sees_tour_thumbnail_floor_plan_and_world`: three cases. A live duplicate refers to the original only through `tours.thumbnail_url`, only through a `floor_plans.image_url`, or only through a `tour_worlds.url` under `t/{prefix}/`. The matching part is skipped each time.
  - `test_purge_runs_cloudinary_without_r2`: `get_object_store` raises `R2NotConfiguredError` and the tour has no prefix. The job completes, Cloudinary `delete_by_prefix` is called, and `r2_skipped_reason="no_storage_prefix"`.
  - `test_purge_with_prefix_and_no_r2_retries_after_cloudinary`: the prefix is set and R2 is not configured. Cloudinary is called, then the handler raises a retryable error.
  - `test_create_tour_has_no_prefix_until_first_upload`.
  - `test_prefix_is_24_hex_and_set_once`.
  - `test_upload_rejects_heic_original` (422 `UPLOAD_TYPE_NOT_ALLOWED`).
  - `test_upload_single_vs_multipart_threshold`.
  - `test_upload_rejects_kind_type_and_size`.
  - `test_complete_rejects_foreign_prefix`.
  - `test_foreign_tour_404`.
  - `test_r2_not_configured_503`.
  - moto: `test_presigned_put_then_head`, `test_multipart_two_parts` (5 MiB + 1 KiB), `test_presigned_get`, `test_delete_prefix_only_under_prefix`.
  - `test_delete_tour_enqueues_purge`.
  - `test_purge_deletes_both_buckets_and_cloudinary` (in-memory store and a mocked Cloudinary).
  - `test_purge_skips_when_duplicate_references_prefix`.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.**
  - `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 … tests -rs tests/unit/services/r2 tests/integration/r2 tests/api/test_tour_uploads.py tests/unit/services/tour_media tests/unit/services/test_tour_round2_services.py tests/api/test_tour_round2_api.py tests/unit/app/test_app_composition.py`, then `lint`, `types`.
  - Check that the moto tests passed and did not skip (`-rs`).
  - Update the baseline; regenerate OpenAPI.
- [x] **Step 5: Commit.** `feat(r2): add R2 storage, presigned tour uploads and tour media purge`.

### Task 6: Full-resolution panorama derive (`pano_derive`) and the 2048 px fix

**Files:**
- Create: `app/services/tour_media/tiles.py` (pure compute), `app/services/tour_media/derive.py` (job handler). Register both.
- Modify:
  - `app/services/storage/processing.py`: extract `derive_cloudinary_variants(cloudinary, *, image: PIL.Image.Image, tour_id, scene_id, file_id) -> dict` with keys `web_url`, `web_width`, `web_height`, `thumbnail_url`. `upload_scene_image` keeps its signature and behaviour and calls the new function.
  - `app/services/storage/service.py`:
    - `PANORAMA_MAX_DIMENSION = 4096`;
    - `OPTIMIZE_SETTINGS` gets `SCENE_ORIGINAL`, `SCENE_WEB` and `TOUR_ORIGINAL` at `(4096, 85)`;
    - `PANORAMA_FOLDERS = frozenset({TOUR_ORIGINAL, SCENE_ORIGINAL, SCENE_WEB, GENERIC_UPLOAD})`;
    - `upload_with_path`: an image in a `PANORAMA_FOLDERS` folder with `|w/h − 2| ≤ 0.02` uses `max(folder bound, PANORAMA_MAX_DIMENSION)`. This covers `GENERIC_UPLOAD` from the AI wizard. Other folders (`AVATAR`, `AGENT_AVATAR`, `PROPERTY_IMAGE`, `BLOG_COVER` and the rest) keep their bound for every aspect ratio.
  - `app/api/api_v1/endpoints/tours.py`: `POST /{tour_id}/scenes/from-upload`.
  - `app/core/exceptions.py`: `SceneNotReadyError(ConflictException)`, 409, `error_code="SCENE_NOT_READY"`.
  - For "Scene readiness" (pinned section):
    - `app/services/tour/tours.py`: `public_tour_view` drops scenes whose `image_url` is `""`;
    - `app/services/tour/scenes.py` `get_scenes_page`: when the caller is not the owner (`user_id is None` or `tour.user_id != user_id`), the page query and the `total` count both add `Scene.image_url != ""`;
    - `app/services/property/crud.py` `attach_tour_links`: the cover subquery adds `Scene.image_url != ""`;
    - `app/services/tour_ai/helpers.py`: `scene_is_ready(scene) -> bool` (`bool(scene.image_url)`) and `ready_scenes(scenes) -> list`;
    - the tour-wide runners use `ready_scenes(tour.scenes)`: `_run_tour_analysis` and `_run_tour_description_generation` (`scene_analysis.py`), `_run_tour_hotspot_suggestions` (`hotspot_suggestions.py`), and the generate, optimize and spatial runners in `background.py` (`_run_tour_generation` and every other runner that reads `tour.scenes`);
    - `analyze_scene`, `generate_scene_description` (`scene_analysis.py`) and `suggest_scene_hotspots` (`hotspot_suggestions.py`) raise `SceneNotReadyError` before `enqueue_job` when the scene is not ready.
  - `app/schemas/tour.py`: `SceneFromUpload`, `SceneDeriveResponse {scene: Scene, job: AIJobBase}`, `PanoDeriveResult` in `AI_RESULT_MODELS` and in `AIJobResultUnion`.
  - `handlers.py`: register `pano_derive` (cpu, `max_attempts` 3, `timeout_s` 1800). The handler uses `get_bg_session_factory()`.
- Test: `tests/unit/services/storage/__init__.py` (empty), `tests/unit/services/tour_media/test_tiles.py`, `tests/unit/services/tour_media/test_pano_derive.py`, `tests/unit/services/storage/test_panorama_bound.py`, `tests/api/test_scene_from_upload.py`, `tests/unit/services/tour_ai/test_unready_scenes.py`

**Interfaces:**
- **`tiles.py`.**
  - `TILE_SIZE = 512`, `LEVEL_WIDTHS = (2048, 4096, 8192, 16384)`, `MAX_SOURCE_WIDTH = 16384`.
  - `plan_tile_levels(source_width: int) -> list[TileLevel]`.
  - `make_vr_texture(img) -> tuple[bytes, int, int]`: width `min(8192, even(source width))`, height = width / 2, JPEG quality 88.
  - `iter_tiles(img, levels) -> Iterator[tuple[int, int, int, bytes]]`. Yields `(level, col, row, jpeg)`. Each level is resized once with LANCZOS from the source.
- **`derive.py`.** `async run_pano_derive(ctx) -> dict`. Payload `{scene_id, original_key}`.
  1. Get the bytes from the private bucket (`max_bytes` 200 MiB).
  2. Decode with Pillow, with `MAX_IMAGE_PIXELS = 16384·8192`.
  3. When the image is not 2:1 within 0.02, or is wider than 16384, raise `NonRetryableJobError`.
  4. Make the Cloudinary web and thumbnail variants.
  5. Put the VR texture and the tiles in the public bucket, at most 8 uploads at a time.
  6. Update the scene:
     - `image_url = web_url`, `thumbnail_url`, `vr_url`;
     - `assets.original {key, width, height, size_bytes, content_type}`;
     - `assets.web`, `assets.vr`;
     - `assets.tiles {base_url = public_url(scene_public_base(...)) + "/tiles", tile_size, format, levels}`;
     - `is_processed = true`.
  7. Return `PanoDeriveResult {scene_id, width, height, web_url, thumbnail_url, vr_url, tile_levels, tile_count}`.
- **Route.** `POST /api/v1/tours/{tour_id}/scenes/from-upload` (owner, `ai_limit("tours-media:derive", per_minute=30)`). Body `SceneFromUpload {original_key, title?, description?, provenance: SceneProvenance | None = None, capture_meta?, position_m?, heading_deg?, floor_index?, room_key?}`.
  - The key must be under this tour's `originals/` and exist (HEAD). Otherwise 404 `UPLOAD_NOT_FOUND` or 409 `UPLOAD_NOT_IN_STORAGE`.
  - The route creates the scene with `image_url=""`, `is_processed=false`, last `order_index`, and `provenance` from the body. When the body has no `provenance`, the scene gets `NULL` (unknown). The server never guesses `camera_360`, because a phone-stitched or AI-made original would then carry a false camera label. Clients send the provenance they know.
  - It enqueues `pano_derive` and returns 202 `SceneDeriveResponse`.
- Existing scenes keep their URLs. `pano_derive` writes only the scene named in its payload.

- [x] **Step 1: Write the failing tests.**
  - `test_plan_levels`: 1500 gives []; 6000 gives [2048, 4096]; 8192 gives three levels; 16384 gives four. cols and rows are powers of two and `rows = cols/2`.
  - `test_tile_count_and_size`: every tile is 512×512.
  - `test_vr_texture_caps_at_8192`.
  - `test_pano_derive_writes_scene_assets`: in-memory store, mocked Cloudinary, a 4096×2048 synthetic panorama.
  - `test_pano_derive_rejects_non_equirect` (non-retryable).
  - `test_panorama_upload_not_cut_to_2048`: a 6000×3000 file in `GENERIC_UPLOAD` gives 4096×2048. A 4000×3000 file gives long side 2048.
  - `test_panorama_bound_only_in_tour_folders`: a 6000×3000 file in `PROPERTY_IMAGE` and in `BLOG_COVER` gives 2048×1024; a 2:1 file in `AVATAR` gives long side 512.
  - `test_from_upload_creates_pending_scene_and_job`.
  - `test_from_upload_without_provenance_stores_null`.
  - `test_public_view_hides_unprocessed_scene`.
  - `test_public_scenes_page_hides_unprocessed_scene`: `GET /api/v1/public/tours/{id}/scenes` with `include_total=true` returns only the ready scene, and `total` is 1. The owner page returns both.
  - `test_property_cover_skips_unprocessed_scene`: the first scene by `order_index` is not ready; `tour_cover_pano_url` is the next ready scene's `image_url`.
  - In `tests/unit/services/tour_ai/test_unready_scenes.py`:
    - `test_tour_runners_skip_unready_scenes`: a tour with one ready and one unready scene. With the provider mocked, `_run_tour_analysis`, `_run_tour_description_generation`, `_run_tour_hotspot_suggestions` and the spatial runner send only the ready scene to the provider;
    - `test_single_scene_job_on_unready_scene_409`: `analyze_scene`, `generate_scene_description` and `suggest_scene_hotspots` raise `SceneNotReadyError`, and no `ai_jobs` row is written.
- [x] **Step 2: Run.** Expect FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/unit/services/tour_media tests/unit/services/storage tests/unit/services/tour_ai tests/api/test_scene_from_upload.py tests/unit/services/test_storage_service.py tests/unit/services/test_storage_contract.py tests/api/test_ai_tour_upload.py tests/api/test_upload_endpoints.py tests/api/test_tour_property_link.py tests/api/test_tour_round1_api.py tests/unit/app/test_app_composition.py`, then `lint`, `types`. Baseline; OpenAPI.
- [x] **Step 5: Commit.** `feat(tour-media): derive web, VR and tiled panorama assets from R2 originals`.

### Task 7: GPU worker package, GPU adapter, signed webhook and world providers

**Files:**
- Create in `workers/gpu/`:
  - `pyproject.toml`: `tours360-gpu-worker`, `requires-python = ">=3.13,<3.14"`, deps `pydantic>=2.13` and `httpx>=0.28`, dev group `pytest` and `ruff`;
  - `uv.lock`, `README.md`;
  - `Dockerfile`: `python:3.13-slim` + `ffmpeg`, `uv sync --frozen`. Heavy tools (COLMAP, Blender, gsplat) come with their job types later;
  - `modal_app.py`;
  - `src/tours360_gpu/{__init__,contract,signing,handlers,runner,cli}.py`;
  - `contract/gpu-job-v1.example.json`, `contract/gpu-event-v1.example.json`, `contract/signing-vector.json`;
  - `tests/{test_contract,test_signing,test_runner,test_modal_app_static}.py`.
- Create:
  - `app/services/compute/__init__.py`, `app/services/compute/gpu.py`, `app/services/compute/contract.py` (API copies of the Pydantic contract models);
  - `app/services/tour_ai/world_providers/{__init__,base,self_hosted,atlas}.py`;
  - `app/api/api_v1/endpoints/webhooks/gpu.py`.
- Modify:
  - `app/api/api_v1/endpoints/webhooks/__init__.py`: one router that includes `auth` and `gpu`;
  - `app/infrastructure/openapi.py`: scheme `GpuWebhookSignature` (apiKey, header `X-Tours-GPU-Signature`) for paths under `/api/v1/webhooks/gpu/`;
  - `tests/contract/test_openapi_contract.py` expectations;
  - `app/core/config.py`: GPU settings; add the secrets to `SECRET_FIELD_NAMES`;
  - `handlers.py`: register the 8 GPU types, queue `gpu`, `max_attempts` 2, `on_cancel=cancel_gpu_external`;
  - `app/schemas/tour.py`: `GpuJobResult {outputs: dict[str, str], metrics: dict[str, Any], data: dict[str, Any]}` for the 8 types;
  - `app/worker/runner.py`: call `sweep_gpu_jobs` with the recovery tick;
  - `.gitignore`: `workers/gpu/.venv/`;
  - `docs/repo-contract.json`: services, endpoint `webhooks/gpu`, `top_level_paths` += `workers/gpu`.

**Interfaces:**
- **Settings.**
  - `GPU_BACKEND`: `"disabled"`, `"fake"` or `"modal"`; default `disabled`.
  - `MODAL_GPU_BASE_URL`, `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`, `GPU_WEBHOOK_SECRET`.
  - `GPU_JOB_TIMEOUT_S`: default 3600, hard cap 14400.
  - `GPU_CALLBACK_BASE_URL`: falls back to `PUBLIC_BASE_URL`.
  - `WORLD_PROVIDER`: `"self_hosted"`.
- **`gpu.py`.**
  - `class GpuBackend(Protocol)`: `name`; async `submit(GpuJobRequest) -> str`; async `poll(external_id) -> GpuPollStatus{state: queued|running|completed|failed|unknown, event: GpuEvent|None}`; async `cancel(external_id)`.
  - `LocalFakeGpuBackend`: records `submitted: list[GpuJobRequest]` and `cancelled: list[str]`; `set_status(external_id, status)`.
  - `ModalHttpGpuBackend`: `POST {base}/submit`, `GET {base}/status/{id}`, `POST {base}/cancel/{id}`. Uses `get_general_client()` and Modal proxy-auth headers. Live is NOT-RUN.
  - `get_gpu_backend()` raises `GpuNotConfiguredError` (503 `GPU_NOT_CONFIGURED`). `set_gpu_backend()` is for tests.
  - `sign_body(secret, body: bytes, *, timestamp: int) -> str` and `verify_signature(secret, body, header, *, now: int, tolerance_s=300) -> bool`.
  - `check_gpu_limits(job_type, params, input_sizes) -> None`. It raises 422 `GPU_LIMIT_EXCEEDED` with details `{limit, value}`. Rules: `video_duration_s ≤ 600` and every input ≤ 4 GiB for the video types; `len(plan.rooms) ≤ 15` for the floorplan types.
  - `async build_gpu_request(db, job) -> GpuJobRequest`. Payload `{inputs: [{name, key}], outputs: [{name, content_type}], params}`. It calls `ensure_tour_storage_prefix` for the job's tour. Inputs get signed GETs, outputs get signed PUTs to `job_key`, both valid for timeout + 1 h.
  - `async dispatch_gpu_job(ctx) -> AwaitingExternal`: the deadline is `now + GPU_JOB_TIMEOUT_S + 300 s`. It maps `GpuNotConfiguredError` and `R2NotConfiguredError` to `NonRetryableJobError` (a retry cannot fix missing config; the final failure refunds the credits).
  - `async cancel_gpu_external(job: AIJob) -> None`: the `on_cancel` hook of the 8 GPU specs. When `job.external_id` is set, it calls `get_gpu_backend().cancel(job.external_id)`. It catches `GpuNotConfiguredError` and transport errors and logs a warning. `cancel_ai_job` calls it after the commit (Task 2).
  - **External jobs have no worker id.** After `mark_awaiting_external`, `locked_by` is NULL. `apply_gpu_event` and `sweep_gpu_jobs` call `complete_job(db, job_id, None, result, external_id=<stored external_id>)` and `fail_job(db, job_id, None, msg, retryable=…, external_id=<stored external_id>)`. This is the Task 2 owner guard for `worker_id=None`.
  - `async apply_gpu_event(db, event) -> tuple[AIJob, bool]`:
    - Idempotent. A terminal job ignores the event and returns `applied=False`. A `pending` row (a retry cleared `external_id`) also ignores it.
    - When the event has an `external_id`, it must equal the stored one (else the route gives 409). When it is null, the row must be a `processing` gpu row with a stored `external_id`.
    - `progress` updates the progress.
    - `completed` stores `gpu_seconds` and `gpu_cost_usd`, runs `GPU_COMPLETION_HOOKS[job_type]` (empty now), then `complete_job(worker_id=None, …)`.
    - `failed` maps to `fail_job(worker_id=None, retryable=error.retryable, …)`.
  - `async sweep_gpu_jobs(db, backend, *, now) -> int`. Handles `processing` gpu rows past `lease_until`: poll, and either apply the event or cancel and fail with `"GPU timeout"` (both with `worker_id=None`).
- **Webhook route.** `POST /api/v1/webhooks/gpu/events`. No Bearer. The route reads the raw body and checks the signature.
  - An empty secret gives 503 `GPU_WEBHOOK_DISABLED`.
  - A bad or stale signature gives 401 `GPU_SIGNATURE_INVALID`.
  - An unknown job gives 404.
  - An `external_id` that differs from the stored one gives 409 `GPU_EVENT_MISMATCH`.
  - Success returns 200 `GpuEventAck {job_id, status, applied}`.
  - Limit: 600 calls a minute per IP.
- **Worker package.**
  - `contract.py`: the same models.
  - `signing.py`.
  - `handlers.py`: `HANDLERS: dict[str, Callable]`. All 8 handlers raise `NotImplementedJob`.
  - `runner.run_job(request) -> GpuEvent`: checks the limits again; maps `NotImplementedJob` to a failed event `{code: "not_implemented", retryable: false}`.
  - `runner.post_event(event, url, secret, *, client)`. It retries up to 3 times (2 s, 4 s, 8 s) on 409 and 5xx; a 409 can come when the event arrives before `mark_awaiting_external` has stored the `external_id`. `sweep_gpu_jobs` polls the jobs that it still misses.
  - `cli`: `python -m tours360_gpu run <job.json> [--no-callback]`.
- **`modal_app.py`.**
  - `modal.App("tours360-gpu")` with an image from the `Dockerfile`.
  - `run` is a GPU function with `timeout = 14400`.
  - `submit`, `status` and `cancel` are web endpoints with proxy auth.
  - Check the current Modal decorator names in the Modal docs before you write them.
  - Tests only parse this file; they do not import `modal`.
- **World providers.**
  - `base.py`:
    - `@dataclass WorldBuildRequest(tour_id, user_id, kind: WorldKind, source: Literal["video", "floor_plan", "photos"], input_keys: list[str], params: dict)`;
    - `class WorldProvider(Protocol)`: `name`, `supports(request) -> bool`, async `start_build(db, request) -> tuple[TourWorld, AIJob]`, async `cancel(db, job_id, user_id) -> bool`;
    - `WorldProviderNotConfigured` (503 `WORLD_PROVIDER_NOT_CONFIGURED`), `WorldBuildNotSupported` (422).
  - `SelfHostedProvider`: video → `video_to_world`; floor_plan → `floorplan_build`. It enqueues the job on the gpu queue and creates a `TourWorld(status=pending, job_id)`.
  - `AtlasProvider`: every method raises `WorldProviderNotConfigured`.
  - `get_world_provider(name=None)`.

- [x] **Step 1: Write the failing tests.**
  - Backend:
    - `test_golden_job_and_event_validate`: reads `workers/gpu/contract/*.json`;
    - `test_signing_vector_matches`;
    - `test_verify_rejects_stale_and_tampered`;
    - `test_limits` covers a video of 601 s, an input of 4 GiB + 1 and a plan with 16 rooms;
    - `test_dispatch_submits_and_waits` (fake backend);
    - `test_webhook_completes_job_and_logs_cost`;
    - `test_webhook_duplicate_is_noop`;
    - `test_webhook_on_cancelled_job_is_ignored`;
    - `test_webhook_bad_signature_401`;
    - `test_sweep_times_out_and_cancels`;
    - `test_external_job_events_need_no_worker_id`: after `dispatch_gpu_job` and `mark_awaiting_external`, a `completed` webhook event completes the row (`locked_by` is NULL), and a `failed` event with `retryable=true` gives `pending` with `external_id=NULL`;
    - `test_cancel_calls_gpu_backend_cancel`: a gpu row with `external_id` and `LocalFakeGpuBackend`. `cancel_ai_job` returns True, the row is `cancelled`, and `backend.cancelled == [external_id]`. With `GPU_BACKEND=disabled`, cancel still returns True;
    - `test_dispatch_without_backend_is_non_retryable`: `GPU_BACKEND=disabled`. The worker fails the job once (no retry) and refunds;
    - `test_not_implemented_failure_refunds`;
    - `test_atlas_not_configured`;
    - `test_self_hosted_creates_world_and_gpu_job`.
  - Worker:
    - `test_every_slot_returns_not_implemented`;
    - `test_runner_limits`;
    - `test_signing_vector`;
    - `test_post_event_signs_body` (httpx `MockTransport`);
    - `test_modal_app_parses`.
- [x] **Step 2: Run.** Expect FAIL. (Not seen: the code came first. Mutation checks replace this step, S21.)
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.**
  - `tests tests/unit/services/compute tests/unit/services/tour_ai/test_world_providers.py tests/api/test_gpu_webhook.py tests/integration/tour_queue tests/contract/test_openapi_contract.py tests/unit/app/test_app_composition.py`, then `lint`, `types`.
  - `cd workers/gpu && uv run --python 3.13 python -m pytest -q && uv run ruff check src tests`.
  - Optional: `docker build -t tours360-gpu:local workers/gpu`. If you do not run it, report it as NOT-RUN.
  - Update the baseline; regenerate OpenAPI.
- [x] **Step 5: Commit.** `feat(gpu): add GPU worker contract, adapter, signed webhook and world providers`.

### Task 8: Tour worlds, plan models, publish rule, moderation and the admin API

**Files:**
- Create:
  - `app/services/tour/worlds.py`, `app/services/tour/plan_models.py`, `app/services/tour/moderation.py`;
  - `app/schemas/tour_admin.py`;
  - `app/api/api_v1/endpoints/tour_worlds.py` (prefix `/tours`);
  - `app/api/api_v1/endpoints/tours_admin.py` (prefix `/admin/tours`, `get_current_admin`).
- Modify:
  - `app/services/tour_ai/jobs.py`: `list_jobs_admin`;
  - `app/services/tour/tours.py`:
    - publish rule;
    - attach `worlds` to owner detail and public views through an explicit `TourWorld` query (there is no ORM relationship);
    - `PublicTourWithScenes.worlds` holds only `ready` worlds;
  - `app/schemas/tour.py`: `TourWithScenes.worlds: list[TourWorld] = []`, `PublicTourWithScenes.worlds: list[PublicTourWorld] = []`;
  - Hide flagged and rejected tours on every public path, with one rule `is_publicly_visible(tour)` (`moderation_status` not in `flagged`, `rejected`):
    - `app/services/tour/tours.py` `get_tour`: the non-owner branch is `is_publicly_accessible and is_publicly_visible(tour)`, else `TourNotFoundException`. This one change covers `GET /api/v1/public/tours/{id}` (it calls `get_tour` directly), `_get_public_tour` (likes, events, embeds), `GET /api/v1/public/tours/{id}/scenes` (`get_scenes_page` calls `get_tour` with `user_id=None`), and the non-owner branch of the authenticated `GET /api/v1/tours/{tour_id}`. The owner still sees the tour and its `moderation_status`;
    - `app/api/share.py` (`/share/tours/{tour_id}` builds its own query): 404 when `not is_publicly_visible(tour)`;
    - `app/services/property/crud.py` `attach_tour_links`: add `Tour.moderation_status.not_in([flagged, rejected])` to the tour link query, so a property does not link to a hidden tour. The property detail cache stores the property before `attach_tour_links` runs, so a moderation change needs no cache invalidation.
  - `app/services/tour/moderation.py` holds `is_publicly_visible` as a pure function and does not import `tour/tours.py`, so `tours.py` can import it without a cycle.
  - Register every new module.

**Interfaces:**
- **Publish rule.** `publish_tour` succeeds when the tour has at least one scene with `image_url ≠ ""` or at least one `ready` world. Otherwise it raises 400 (`BAD_REQUEST`) with the message `Cannot publish a tour without a scene or a ready 3D world`.
- **Worlds** (owner):
  - `GET /api/v1/tours/{tour_id}/worlds` returns `CursorPage[TourWorld]`, keyset on `created_at, id`.
  - `POST /api/v1/tours/{tour_id}/worlds` takes `TourWorldCreate {kind, format, url (https, ≤500), transform_4x4: list[float] of length 16 | None, geo_anchor: GeoAnchor|None, splat_count ≥ 0 | None, provenance: WorldProvenance, status: WorldStatus = ready}` and returns 201 `TourWorld {id, tour_id, kind, format, url, transform_4x4, geo_anchor, splat_count, provenance, status, job_id, created_at, updated_at}`.
  - `DELETE /api/v1/tours/{tour_id}/worlds/{world_id}` returns 204.
  - `PublicTourWorld` is `TourWorld` without `job_id`.
- **Plan model** (owner):
  - `GET /api/v1/tours/{tour_id}/plan-model?floor_index=0` returns `PlanModelResponse`. A missing model gives 404 `PLAN_MODEL_NOT_FOUND`.
  - `PUT /api/v1/tours/{tour_id}/plan-model` takes `PlanModelPut {floor_index: 0..200 = 0, source: PlanSource, floor_plan_id|None, plan: PlanModelData}`. It upserts and sets `verified=false`.
  - `POST /api/v1/tours/{tour_id}/plan-model/confirm?floor_index=0` sets `verified=true`, `verified_by` and `verified_at`.
  - `PlanModelResponse {id, tour_id, floor_index, floor_plan_id, source, plan, verified, verified_at, created_at, updated_at}`.
  - A `floor_plan_id` from another tour gives 422.
- **Moderation.**
  - `flag_tour(db, tour_id, *, note, actor_id|None)`, `moderate_tour(db, tour_id, action: TourModerationAction, note, admin_id) -> Tour`, `is_publicly_visible(tour) -> bool`.
  - A note is required for `flag` and `reject`.
- **Admin** (role admin):
  - `GET /api/v1/admin/tours/jobs?status&job_type&user_id&queue&tour_id` with cursor and limit returns `CursorPage[AdminAIJob]`. `AdminAIJob` has:
    - `id`, `job_type` (raw string), `status`, `queue`;
    - `user_id`, `tour_id`, `scene_id`;
    - `progress`, `attempts`, `max_attempts`;
    - `cost_credits`, `gpu_seconds`, `gpu_cost_usd`;
    - `external_id`, `locked_by`, `error_message`;
    - `created_at`, `started_at`, `completed_at`, `run_after`, `lease_until`, `heartbeat_at`;
    - computed `queue_wait_s` and `run_s`.
  - `GET /api/v1/admin/tours/jobs/{job_id}` returns `AdminAIJob`.
  - `GET /api/v1/admin/tours/entitlements/{user_id}` returns `TourCreditSummary` + `granted_by`.
  - `PUT /api/v1/admin/tours/entitlements/{user_id}` takes `{tier, monthly_grant: int ≥ 0 | None}` and returns `TourEntitlementResponse`.
  - `POST /api/v1/admin/tours/credits/{user_id}/adjust` takes `{delta: int ≠ 0, −100000..100000, note: 3..500}` and returns `CreditLedgerEntry`.
  - `GET /api/v1/admin/tours/moderation?status=flagged` returns `CursorPage[AdminTourModerationItem {tour_id, title, user_id, status, visibility, moderation_status, moderation_note, moderated_by, moderated_at, updated_at}]`.
  - `POST /api/v1/admin/tours/{tour_id}/moderation` takes `{action, note|None}` and returns `AdminTourModerationItem`.
  - A non-admin gets 403.

- [x] **Step 1: Write the failing tests.** (`test_flagged_tour_hidden_from_public_and_share` is part of `test_flagged_tour_hidden_on_every_public_path`, which also checks `/v/{code}`, likes and events.)
  - `test_publish_with_only_ready_world`.
  - `test_publish_empty_tour_400`.
  - `test_worlds_crud_owner_only`.
  - `test_public_tour_lists_ready_worlds_only`.
  - `test_plan_model_put_get_confirm`.
  - `test_plan_model_rejects_foreign_floor_plan`.
  - `test_admin_jobs_filters_and_timing`.
  - `test_admin_grant_and_adjust`.
  - `test_admin_requires_admin` (403).
  - `test_flagged_tour_hidden_from_public_and_share`.
  - `test_flagged_tour_hidden_on_every_public_path`: for `flagged` and for `rejected`, each gives 404: `GET /api/v1/public/tours/{id}`, `GET /api/v1/public/tours/{id}/scenes`, `GET /api/v1/tours/{id}` as another signed-in user, `GET /share/tours/{id}`. The owner `GET /api/v1/tours/{id}` still returns 200 with `moderation_status`.
  - `test_property_tour_link_skips_flagged_tour`: a property whose only published public tour is flagged has `tour_id=None` and `tour_cover_pano_url=None` in the list and detail responses. After `approve`, both are set again.
  - `test_moderation_reject_requires_note`.
- [x] **Step 2: Run.** Expect FAIL. (Seen: S27.)
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the gates.** `tests tests/api/test_tour_worlds.py tests/api/test_plan_models.py tests/api/test_tours_admin.py tests/api/test_public_tour_moderation.py tests/api/test_tour_round1_api.py tests/api/test_tour_round2_api.py tests/api/test_tour_pass_b_api.py tests/api/test_tour_share_links.py tests/api/test_tour_property_link.py tests/api/test_tour_contract_api.py tests/unit/app/test_app_composition.py tests/contract/test_response_models.py`, then the existing `tests/unit/services/test_tour*`, then `lint`, `types`. Baseline; OpenAPI.
- [x] **Step 5: Commit.** `feat(tours-v2): add tour worlds, plan models, moderation and tours admin API`.

### Task 9: Tours-app deep link (WS7) and Splat Lab cleanup in `.wiki/` (E4)

**Files:**
- Modify:
  - `app/core/config.py`: settings `DEEPLINK_TOURS_IOS_BUNDLE_ID="app.agentpilot.tours360"`, `DEEPLINK_TOURS_ANDROID_PACKAGE="app.agentpilot.tours360"`, `DEEPLINK_TOURS_ANDROID_SHA256=""`, `DEEPLINK_TOURS_APP_STORE_URL=""`, `DEEPLINK_TOURS_PLAY_STORE_URL=""`, `DEEPLINK_TOURS_WEB_LINK_TEMPLATE="https://tours.360ghar.com/tours/create?property_id={id}"`;
  - `app/services/deeplinks/registry.py`:
    - new `AppLinkConfig` field `web_link_template: str = ""`;
    - `build_tours_app(settings) -> AppLinkConfig`: key `tours`, name `360 Tours`, scheme `tours360`, `path_prefix="tours"`, `entities=(EntityPattern("create", "Create a 360 tour for a property id or 'new'", public=True),)`, `use_webcredentials=False`, `fingerprint_setting="DEEPLINK_TOURS_ANDROID_SHA256"`;
    - append it to `APP_REGISTRY`, built from `settings` at import;
  - `app/services/deeplinks/service.py`:
    - `render_fallback_page`: a set `web_link_template` gives the web link (`{id}` is percent-encoded);
    - when an app has no store URL, the page has no "Get the App" button, and the script must not fail when `storeLink` is absent;
  - `tests/unit/test_deeplinks.py`: update the counts (`len(details) == 5`, assetlinks per package);
  - `docs/deep-linking.md`;
  - `.wiki/api/index.md` (line 55): mark the `/lab` row "Removed 2026-08-08 (commit `d7f16cf`); routes no longer exist". Keep the row text readable as history;
  - `.wiki/reference/dependencies.md` (line 40): the `daytona` entry no longer says "splat lab"; add "(Splat Lab removed 2026-08-08)".
  - Do not change the iOS or Android identifiers of any app.
- Test: `tests/unit/test_deeplinks_tours.py`, `tests/unit/test_wiki_splat_lab.py`. Deep-link routes are `include_in_schema=False`, so `docs/openapi.json` does not change.

- [x] **Step 1: Write the failing tests.**
  - `test_tours_app_defaults`: bundle id and package `app.agentpilot.tours360`, scheme `tours360`.
  - `test_tours_app_reads_settings`: `build_tours_app(Settings(DEEPLINK_TOURS_IOS_BUNDLE_ID="x.y", …))`.
  - `test_tours_create_path_resolves`: `/tours/create/new` and `/tours/create/42`.
  - `test_tours_scheme_url`: `tours360://create/42`.
  - `test_aasa_has_tours_create_glob`: `/tours/create/*` under `TEAMID.app.agentpilot.tours360`.
  - `test_assetlinks_has_tours_package`: empty fingerprints by default.
  - `test_fallback_page_tours_hides_store_button_and_uses_web_template`.
  - `test_wellknown_aasa` counts 5.
  - `test_no_live_splat_lab_mentions` (in `tests/unit/test_wiki_splat_lab.py`): every `.wiki` line that mentions "splat lab" (case-insensitive) also contains "removed" (case-insensitive). The planned `dependencies.md` text says "removed" in lower case, so a case-sensitive check would fail.
- [x] **Step 2: Run.** Expect FAIL. (Seen: S32.)
- [x] **Step 3: Implement.** (D81–D83.)
- [x] **Step 4: Run the gates.** `tests tests/unit/test_deeplinks.py tests/unit/test_deeplinks_tours.py tests/unit/test_wiki_splat_lab.py tests/unit/app/test_mcp_lifespan.py tests/contract/test_postman_docs.py tests/unit/app/test_app_composition.py`, then `lint`, `types`.
- [x] **Step 5: Commit.** `feat(deeplinks): add tours app create link; mark Splat Lab as removed in wiki`.

### Task 10: Docs, OpenAPI, repo contract and full lane gates

**Files:**
- Create: `docs/tours-v2.md`. It covers:
  - the queue: states, lease, heartbeat, retry and backoff, recovery, cancel, and the handler registry;
  - the worker service:
    - Railway does not read Config as Code for a new service, so there is no worker config file. `apply_worker_env` sets the pools (main 2/0 for queue bookkeeping, background `WORKER_CONCURRENCY + 1`/0 for handlers) and the scheduler flags in code;
    - setup steps for the Railway dashboard: same repo and Dockerfile, start command `python -m app.worker`, restart policy `ALWAYS`, no health check, no pre-deploy command, env (the shared API variables, `WORKER_CONCURRENCY`, `DB_REPLICA_COUNT=1`, `DB_RESERVED_CLIENT_SLOTS` = 12 × API replicas);
    - the same setup as a `.railway/railway.ts` snippet (`service("worker", { start: "python -m app.worker", env: {…} })`), documentation only. Warn that `railway config apply` deletes every resource that the file omits, so the file must list every service of the project before anyone applies it; take the restart-policy key from the Railway IaC reference;
    - the DB pool sum: API `12 × DB_REPLICA_COUNT` + worker `worker_client_total(WORKER_CONCURRENCY)` ≤ `DB_POOLER_CLIENT_BUDGET`; `railway.toml` `DB_RESERVED_CLIENT_SLOTS=5`;
    - the Railway Config-as-Code deprecation for the API service (read until 2027-01-01) with the IaC migration as an open item;
    - the deploy order (see "Open items");
  - the GPU contract and signing;
  - the R2 layout and CORS JSON for both buckets;
  - the tiles layout and PSV mapping;
  - quotas: tiers, grants, costs, the 402 envelope;
  - schema v2 and the publish rule;
  - `/ws/jobs/{id}` (1 s row poll) and `/ws/user` (5 s poll of the caller's newly finished jobs; same `notification` frames as before; no notice for `cancelled`);
  - hotspot `auto_source` rules and scene readiness (`SCENE_NOT_READY`);
  - moderation: a flagged or rejected tour gives 404 on every public path;
  - the DPDP purge scope and its limits.
- Modify:
  - `docs/repo-contract.json`: `required_docs` += `docs/tours-v2.md`; check `top_level_paths`;
  - `docs/architecture-contract.md`: runtime surfaces (worker, GPU worker); DB connection budget across services; approved extension points (job registry, `GpuBackend`, `ObjectStore`, `WorldProvider`);
  - `docs/testing-contract.md`: `committed_session_factory`, moto, workers/gpu tests;
  - `AGENTS.md`: key files rows, the new entities and enums, `python -m app.worker`, the GPU worker folder. Keep it short;
  - `.env.example`: every new env var with a placeholder;
  - `docs/openapi.json`.
- Contract notes for the other lanes (return them in the task output; do not edit other repos):
  - web, mobile and admin: the quota error code is `QUOTA_EXCEEDED` (HTTP 402), not `quota_exceeded`. The design goal says `quota_exceeded`; the repo convention is UPPER_SNAKE for every envelope code, so clients must match `QUOTA_EXCEEDED`;
  - web: `/ws/user` job notices now come from a 5 s poll (same frame shape), so a notice can arrive up to about 5 s after the job ends; `cancelled` jobs send no notice;
  - web and mobile: `POST /scenes/from-upload` stores `provenance=null` when the body has none; send the known provenance. `pano_original` uploads accept JPEG, PNG and WebP only (convert HEIC on the device);
  - web and mobile: show `auto_source` `geometry` and `llm` hotspots as "estimated"; a position or target update by the owner sets `manual`;
  - web, VR and web-ui: a flagged or rejected tour gives 404 on public paths, and a property does not link to it.

- [x] **Step 1: Write the docs.** (D84–D89; also `.wiki/` pointers.)
- [x] **Step 2: Run** `uv run python scripts/generate_openapi.py`, then `git diff --exit-code docs/openapi.json` after the commit. Run `uv run python scripts/validate_docs_contracts.py`. (S36.)
- [x] **Step 3: Run the full lane gates.** (S37, S38.)
  - `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 GATES_DB=test_db_lane DRIFT_DB=drift_db_lane "$G" all`.
  - Compare the counts with the baseline log (5395 passed, 2 skipped at `21079e5`). The new count must be the baseline plus the new tests, with no new failure.
  - `CONTRACT_DRIFT_DATABASE_URL=postgresql://test_user:test_password@localhost:55432/drift_db_lane uv run python -m pytest -q tests/contract`.
  - `cd workers/gpu && uv run --python 3.13 python -m pytest -q`.
  - Record the pass and fail counts. Fix every failure that this lane caused. If a failure is in code that this lane did not touch, report it with its output and the reason. Do not hide it.
- [x] **Step 4: Commit.** `docs(tours-v2): document queue, worker, GPU contract, R2, tiles, credits and schema v2`.

## Validation commands (summary)

| Check | Command |
|---|---|
| Lint / types | `… backend_gates.sh lint`, `… types` |
| Schema drift | `… backend_gates.sh drift` (fresh `drift_db_lane` from all migrations) |
| Enum and drift contract | `CONTRACT_DRIFT_DATABASE_URL=…/drift_db_lane uv run python -m pytest -q tests/contract` |
| Full suite | `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 … backend_gates.sh all` |
| GPU worker | `cd workers/gpu && uv run --python 3.13 python -m pytest -q` |
| OpenAPI | `uv run python scripts/generate_openapi.py && git diff --exit-code docs/openapi.json` |
| Docs contract | `uv run python scripts/validate_docs_contracts.py` |

## NOT-RUN (cannot run here; report each with its reason)

1. **Modal live checks:** deploy, submit, status, cancel, and the webhook from Modal over the internet. There is no GPU provider account, and the brief prohibits live calls.
2. **GPU image on a real GPU** (CUDA runtime). The local `docker build` of `workers/gpu` is optional. If it is skipped, report it. (Task 7 ran the local build and a CPU run of the golden job, S26.)
3. **Real Cloudflare R2:** presigned PUT and multipart against R2, the bucket CORS rules (`wrangler r2 bucket cors put`), and the custom domain `media.360ghar.com`. There are no R2 buckets or keys. Moto covers the S3 API only.
4. **Live Cloudinary upload and delete** (derive variants, `delete_by_prefix`). Tests mock the SDK.
5. **Railway:**
   - creating the worker service in the Railway dashboard (or through IaC), with the start command, restart policy and env from `docs/tours-v2.md`, and its deploy. Railway does not read Config as Code for a new service. Until the worker runs, queued tour AI jobs stay `pending` (see the deploy order in the open items);
   - the pooler budget under production load;
   - the migration of the API service from deprecated Config-as-Code to Infrastructure-as-Code (`railway config migrate`), and adding the worker to that IaC file. It needs project access, and deploys are prohibited.
6. **Hosted Supabase migrations** (`scripts/run_supabase_migrations.py` against dev or prod). The brief prohibits them. The migrations run only on the local `drift_db_lane` and `test_db_lane`.
7. **Deep-link checks on devices:** AASA and assetlinks served on `https://api.360ghar.com` with the real Apple team ID and the tours app signing fingerprint, and Universal or App Link verification on iOS and Android. They need production config and devices.
8. **Live Agnes calls** in the moved handlers. Tests mock the provider.
9. **Browser rendering of the generated tiles** with PSV `EquirectangularTilesAdapter`. That is web lane (WS3) work.

## Open items for the user

- **Deploy order.** After Task 3, the API only enqueues tour AI jobs. No job runs until the worker service exists. The worker has no pre-deploy command, so the API deploy runs the migrations.
  1. Deploy the API release that contains Tasks 1–3. Its `preDeployCommand` (`scripts/run_supabase_migrations.py`) adds the queue columns before the new API starts.
  2. Create the worker service (dashboard setup in `docs/tours-v2.md`) and deploy the same commit together with that API release. If the worker starts before the migration has run, it waits with backoff for the `ai_jobs` queue columns (`wait_for_queue_schema`) and does not exit, so it does not restart-loop.
  3. Jobs that the new API enqueues before the worker runs stay `pending` and run when it starts. Rows that an old API process wrote during the rolling deploy have no payload; recovery fails them after `JOB_STALE_PROCESSING_S` if the old process did not finish them.
  - Creating and deploying that service is NOT-RUN here.

- **GPU jobs (Task 7).**
  - No GPU job type does work yet: each worker slot fails with `not_implemented` and the credits come back. No route enqueues a GPU job or a world build yet. Task 8 added the world routes for a world file that the owner already has (an https URL); a route that starts a world build (`world_providers`) is still to come.
  - Going live needs a Modal account: `modal secret create tours360-gpu GPU_WEBHOOK_SECRET=…`, `modal deploy workers/gpu/modal_app.py`, a proxy-auth token, and on the API `GPU_BACKEND=modal`, `MODAL_GPU_BASE_URL`, `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`, `GPU_WEBHOOK_SECRET` (the same value) and `GPU_CALLBACK_BASE_URL` or `PUBLIC_BASE_URL`. All NOT-RUN.
  - The default `WORKER_QUEUES=cpu,gpu` worker submits GPU jobs and runs the GPU sweep. A submit holds a worker slot for at most 300 s.
  - `GPU_JOB_TIMEOUT_S` and the GPU type (L4) set the cost of one job; the credit prices of the GPU types are provisional like the other prices.

- The credit numbers and tier grants are provisional and need your decision before launch.
- Account deletion (`delete_user_account`) does not purge the user's tour media yet. Neither do wizard uploads in `uploads/{user_id}`.
- `/ws/user` job notices come from a 5 s poll of `ai_jobs`, so they work with more than one API replica. Redis pub/sub can replace the poll later. Other `/ws/user` notifications still reach only sockets in the process that sends them.
- Railway Config-as-Code stops being read on 2027-01-01. The API service must move to Infrastructure-as-Code before that date. The worker never used Config as Code; add it to the same IaC file when the project migrates.
- **Tour moderation.** No user route flags a tour yet (`flag_tour` has no caller); admins flag through `POST /admin/tours/{tour_id}/moderation`. The owner is not told when the tour is flagged or rejected. `duplicate_tour` refuses a flagged or rejected tour (D92), but the owner can still make a new tour by hand with the same image URLs; moderation then sees a new tour with no link to the rejected one.
- HEIC panorama originals are not accepted. If HEIC upload is needed, decide on a decoder (for example `pillow-heif`) and check its licence first.
- **Late upload after a tour delete.** A single-PUT URL lives 15 min. A file sent with a URL that was issued just before the delete can arrive after the purge, and then stays in R2 under the deleted tour's prefix. (`delete_prefix` aborts open multipart uploads, so multipart is covered.) Options: a second purge some time after the delete, or an R2 lifecycle rule on the private bucket. Also, the media of a tour that a cascade skips (D52) stays; no admin route queues a purge again yet.
- **Scenes that are not ready (Task 6).**
  - `duplicate_tour` copies a scene that is not ready: the copy has `image_url ""` and an `assets.original` key in the source tour's private prefix, and no derive job. Decide: skip such scenes, or queue a derive for the copy.
  - The owner can make a hotspot that targets a scene that is not ready. The public view drops that scene but keeps the hotspot, so the viewer link goes nowhere until the derive ends.
  - The publish rule (Task 8) counts ready scenes only: a tour whose scenes are all not ready, and that has no ready world, gives 400 on publish.
  - A scene delete does not delete its derived R2 files; the tour purge deletes them.
  - A derive that fails 3 times, times out or is cancelled leaves the scene with `image_url ""`. No re-derive route exists: the client deletes the scene and calls `from-upload` again with the same key. The cancel and timeout paths write no `processing_error`, and the files of that revision stay until the tour purge.
  - `pano_derive` is not a system job, so the user can cancel it (`POST /ai/jobs/{id}/cancel`).
  - A worker process runs one derive at a time, whatever `WORKER_CONCURRENCY` is. The wait for that slot counts against the 1800 s job timeout, so many derives queued on one worker can time out. Scale with more worker processes, or move the derive to its own queue.
- **Wiki pages for the v2 models and services (D89).** `.wiki/systems/models.md`, `.wiki/reference/data-models.md` and `.wiki/systems/services-layer.md` do not list `TourWorld`, `PlanModel`, `TourEntitlement`, `AICreditLedger` and the new service packages yet. `docs/tours-v2.md` describes them.

## Progress

- [x] Task 1: schema v2 migration, models, enums and optional response fields (2026-12-17).
- [x] Task 2: durable job queue core, handler registry and worker process (2026-12-17).
- [x] Task 3: move every background caller onto the queue; poll job rows for `/ws/jobs` and `/ws/user` (2026-12-17).
- [x] Task 4: credits, entitlements, burst limits and the balance endpoint (2026-12-17).
- [x] Task 5: R2 storage module, presigned uploads and tour purge (DPDP) (2026-12-17).
- [x] Task 6: full-resolution panorama derive (`pano_derive`) and the 2048 px fix (2026-12-17).
- [x] Task 7: GPU worker package, GPU adapter, signed webhook and world providers (2026-12-17).
- [x] Task 8: tour worlds, plan models, publish rule, moderation and the admin API (2026-12-17).
- [x] Task 9: tours-app deep link (WS7) and Splat Lab cleanup in `.wiki/` (E4) (2026-12-18).
- [x] Task 10: docs, OpenAPI, repo contract and full lane gates (2026-12-18).

## Surprises & Discoveries

- **S1 (Task 1, interrupted run).** An earlier Task 1 run stopped at a usage limit after it wrote every Task 1 file and ran the task tests, but before the commit. The resumed run checked each file against Task 1 and the pinned shapes, kept them, and ran all gates again. Step 2 ("expect FAIL") was not seen in the resumed run, because the tests and the code were already present.
- **S2 (Task 1, `types` gate).** `mypy app/` exits 1 before and after Task 1. In the repo it gives 13 errors in 7 files (`core/cache/backends/redis.py`, `core/jwt_verification.py`, `infrastructure/openapi.py`, `mcp/apps_sdk.py`, `mcp/auth_provider.py`, `tour_ai/panorama.py`, `tour_ai/stitch.py`). A copy of `app/` outside the repo gives 14 other errors, all in `services/capture_stitch/`. The like-for-like run (a copy of HEAD and a copy of the working tree, same command) gives the same 14 errors for both. Task 1 adds no mypy error. Later tasks compare against these lists, not against 0.
- **S3 (Task 1, `drift`).** `verify_schema_drift.py` reports "allowlisted differences: 1" before Task 1 too. Task 1 adds no allowlist line.
- **S4 (Task 2, `types` gate).** The in-repo `mypy app/` run gave one more error than S2: `app/utils/validators.py:5 Unused "type: ignore"`. Task 2 does not touch that file. The same run with a new cache (`--cache-dir` under `tours-v2/lanes/backend/`) gives the 13 errors in 7 files of S2, and copies of HEAD and of the working tree give the same 13 errors. The extra line comes from the state of the `.mypy_cache` in the repo: it first appeared after a `mypy` run on four paths that wrote to that cache, and no run with a new cache shows it. Later tasks: run the gate as `MYPY_CACHE_DIR=<new dir under tours-v2/lanes/backend/> GATES_DB=test_db_lane DRIFT_DB=drift_db_lane "$G" types`. After Task 2 this gives the 13 errors of S2. Do not delete the repo `.mypy_cache`.
- **S5 (Task 2, JSON null).** `AIJob.payload` was `JSONB` with the SQLAlchemy default `none_as_null=False`. An explicit `payload=None` on an ORM object was stored as JSON `null`, so `payload IS NULL` was false and the claim would run that row with empty arguments (Review Focus 10). Checked with a probe against the test database. Fix: `JSONB(none_as_null=True)` on `payload` (D31). Legacy rows from `create_ai_job` were never affected, because that function leaves `payload` out.
- **S6 (Task 2, test order).** The queue functions were written before most Task 2 tests, so Step 2 ("expect FAIL") was not seen for them. Instead, two mutation checks ran: without `skip_locked=True`, `test_claim_skips_a_locked_row_without_waiting` fails (timeout); without the `payload IS NOT NULL` filter, both payload tests fail. The code was restored and compared byte for byte.
- **S7 (Task 3, detached task outside `tour_ai`).** The stitch runner started the thumbnail step with `schedule_scene_processing` (`app/services/tour/scenes.py`), an `asyncio.create_task` outside `app/services/tour_ai/`. In the worker this task would be lost at shutdown, and the AST test (which scans only `tour_ai`) would not see it. The runner now awaits `process_scene_image_background` (D36).
- **S8 (Task 3, Step 2).** Seen before any code change: 4 collection errors (no `handlers` module, no `job_completed_notification`, no `AIJobLeaseLostError`), then 16 failed and 19 passed in the other new and rewritten tests.
- **S9 (Task 3, rollback expires the row).** The first owner-check code logged `job.status` after `db.rollback()`. A rollback expires every ORM object, so the read started a lazy load, and the async session raised `MissingGreenlet`. The integration test `test_runner_that_lost_its_lease_cannot_take_the_row_back` found it. The values are now read before the rollback. Tests that keep an ORM object across a refused write also read its id first.
- **S10 (Task 3, shared test database).** A second pytest run on `test_db_lane` while the first still ran made the first fail with `relation "users" does not exist`. The session-scoped `test_engine` fixture in `tests/conftest.py` drops every application table at the start and at the end of each pytest session, so the second run dropped the tables under the first. Run one pytest session per database at a time.
- **S11 (Task 4, the grant row hid a missing lock).** The first `test_parallel_reserves_respect_balance` also passed with the `FOR UPDATE` on the entitlement removed. Both transactions inserted the period's `monthly_grant` row, and the second one waited on the unique index until the first committed. That wait serialised them, but only for the first reserve of a period. The test now commits the grant row first (one balance read). With that change it fails in 3 of 3 runs without the lock and passes in 3 of 3 runs with it.
- **S12 (Task 4, every enqueue now charges).** `enqueue_job` charges by default, so every test that reaches it now reserves credits. Two older tests changed: `test_enqueue_stores_empty_payload_not_null` (Task 2) pinned `cost_credits == 0` for a charged enqueue, and is now `1` (the cost of `generate_description`); the `ai_client` fixture of `tests/api/test_ai_tour_upload.py` stubs `assert_can_afford`, because those tests replace the session factory with a `MagicMock`. A quota failure rolls the session back. Under `db_session` that drops rows that were only flushed and expires the ORM objects, so the new API tests commit their fixture rows and read ids before the call (the same cause as S9).
- **S13 (Task 5, Step 2).** Seen before the code: 5 collection errors (no module `app.services.r2`, no `TourMediaPurgeResult` in `app.schemas.tour`).
- **S14 (Task 5, moto).** The moto server refuses `create_bucket` in region `auto` without `CreateBucketConfiguration={"LocationConstraint": "auto"}`; the test fixture sends it. For `complete_multipart_upload` of an unknown upload id, moto gives error code `500`, not `NoSuchUpload` as S3 and R2 do. The moto test checks only that the call raises `MultipartUploadError`. `tests/unit/services/r2/test_s3_store_errors.py` checks the `NoSuchUpload` mapping (and the other error mappings) with a botocore `Stubber`.
- **S15 (Task 5, `delete_tour` commits through `enqueue_job`).** `test_delete_state_uses_one_archive_timestamp` (`tests/unit/services/test_tour_visibility_columns.py`) used a fake session with only `commit`. It now patches `tours.enqueue_job` and checks that the delete queues one purge. `test_user_cannot_cancel_a_purge` first read `job.status` after the refused cancel; the rollback had expired the object (the same cause as S9), so the test reads the ids first and the status with a new query.
- **S16 (Task 6, Step 2).** Seen before the code: `test_tiles.py`, `test_pano_derive.py` and `test_unready_scenes.py` failed at import (no `tiles`, no `derive`, no `ready_scenes`); `test_scene_from_upload.py` gave 12 failed and 1 passed (no route, no filters). The `upload_scene_image` characterization test (`tests/unit/services/storage/test_scene_variants.py`) ran against the code before the change and passed, and passes after it. `test_panorama_bound.py` was written before the code but was not run before it, so its FAIL was not seen. A mutation check: with `ready_scenes` returning every scene, 8 of the 9 tests in `test_unready_scenes.py` fail.
- **S17 (Task 6, fake scenes).** `test_ai_navigation_hotspot_order_index_follows_the_last_hotspot` (`tests/unit/services/test_tour_round2_services.py`) used `SimpleNamespace` scenes without `image_url`; `_ensure_navigation_hotspots` now reads it. The fakes now carry an image URL (they model ready scenes). The runner tests read ids before the call, because `_run_tour_generation` calls `db.expire_all()` on the shared test session (the same cause as S9).
- **S18 (Task 6, format drift at HEAD).** `ruff format --check` already fails at HEAD for `app/api/share.py`, `app/core/exceptions.py`, `app/schemas/tour.py` and `app/services/tour_ai/helpers.py`. The new lines in these files follow each file's style; the files are not reformatted, so the diff has no unrelated changes. Every other file that Task 6 writes passes the check.
- **S19 (Task 6, PSV levels).** The Photo Sphere Viewer source (`packages/equirectangular-tiles-adapter/src/model.ts`, main branch) defines a level as `{width, cols, rows}`, with `cols` and `rows` powers of 2; `zoomRange` is deprecated and typed `never`. `TileLevel` has the same fields, so the web lane passes `assets.tiles.levels` as it is. The browser render stays NOT-RUN (item 9).
- **S20 (Task 6, a 16384 px source).** A scratch script (outside the repo) ran the derive compute on a synthetic 16384×8192 JPEG, with Cloudinary mocked and the in-memory store: decode, web and thumbnail encode, the 8192×4096 VR texture and 680 tiles in 4.5 s; the process peaked at 1.14 GB RSS, including the in-memory build of the source. A smooth synthetic image encodes faster than a photo, and no upload time to real R2 or Cloudinary is in this number. `S3ObjectStore` runs every boto3 call in `asyncio.to_thread`, so uploads do not block the event loop.
- **S21 (Task 7, Step 2).** The FAIL of Step 2 was not seen: the code came before the tests, in the worker and in the API. Mutation checks replace it. Worker: without the `.` in the signed message, `test_signing_vector` fails; without the runner limit check, 3 `test_runner_limits` cases fail. API: without the final-row check in `apply_gpu_event`, `test_duplicate_and_late_events_change_nothing` fails (the `complete_job` owner guard still refuses a second completion, so the webhook duplicate tests pass); without the sweep cancel, `test_sweep_times_out_and_cancels` fails; without the 300 s window, `test_verify_rejects_stale_and_tampered` and `test_webhook_bad_signature_401` fail. Each file was restored and the tests pass.
- **S22 (Task 7, unique prefix).** `tours.storage_prefix` has a unique index (`idx_tours_storage_prefix`). Tests that make more than one tour need a new prefix for each tour.
- **S23 (Task 7, rollback expires rows).** `AsyncSession.rollback()` expires every loaded row, also with `expire_on_commit=False`. Reading `job.id` after the rollback starts lazy IO and raises `MissingGreenlet`. `apply_gpu_event` reads the fields before a rollback and returns a `GpuEventOutcome` value, not the ORM row (D66).
- **S24 (Task 7, mypy).** A `Literal["X-Tours-GPU-Signature"]` field with the default `SIGNATURE_HEADER` fails mypy when the constant is a plain `str`; both contract copies declare it `Final`. `UnauthorizedException` sets `headers = {"WWW-Authenticate": "Bearer"}`; setting `headers = None` in a subclass fails mypy, so `GpuSignatureInvalidError` subclasses `BaseAPIException` with `status_code = 401` (no Bearer challenge on a webhook). The type gate is at the S2 baseline again (13 errors in 7 files).
- **S25 (Task 7, Modal API).** The Modal docs (checked on 2026-12-17) name `@modal.fastapi_endpoint` (formerly `web_endpoint`) and `@modal.asgi_app(requires_proxy_auth=True)`; proxy auth uses the headers `Modal-Key` and `Modal-Secret`. `Function.spawn` gives a `FunctionCall`; `FunctionCall.from_id(id).get(timeout=0)` raises `TimeoutError` while the call runs, and `OutputExpiredError` after the result expires. `modal.Image.from_dockerfile(path, context_dir=...)` builds from the worker `Dockerfile`.
- **S26 (Task 7, image).** `docker build` of `workers/gpu` passed (python 3.13.18, ffmpeg 7.1.6, 892 MB). In the container, `python -m tours360_gpu run contract/gpu-job-v1.example.json --no-callback` printed a `failed` event with `not_implemented` and exited 1. The test image was removed after the check.
- **S27 (Task 8, Step 2).** Seen before the code: `test_public_tour_moderation.py` failed at import (no `app.services.tour.moderation`); the other 3 files gave 47 failed and 2 passed. The kept log does not name the 2 passes. They are most likely the 2 tests of behaviour that was already true: a world whose job retries stays `pending`, and an unknown user gives 404 on the admin credit routes (a route that does not exist is also 404).
- **S28 (Task 8, refused create).** A refused world create (URL or limit) rolls the session back to release the tour lock. Under `db_session` that dropped a tour that the test had only flushed, and the next call gave 404 (the same cause as S12). The world test fixtures commit their rows.
- **S29 (Task 8, purge guard).** `tour_media/purge._live_tour_uses` keeps the files of a deleted tour while any live tour has a scene, thumbnail, floor plan or world URL that contains `t/{prefix}/` or `/tours/{id}/` of it. These URLs come from the owner, so a user can name another user's tour in them and stop its DPDP purge. Task 8 refuses this for world URLs (D75). The other 3 fields had the same gap before Task 8; it is an open item. Resolved after the lane review: D91.
- **S30 (Task 8, test warning).** `test_property_tour_link_skips_flagged_tour` logs `SAWarning: nested transaction already deassociated from connection` from `sys:1` (garbage collection after the test). The cause was not found. Smaller probes of the same calls (an admin action, then the property detail) do not log it, and `tests/api/test_tour_property_link.py` passes with `-W error::SAWarning`. The test passes.
- **S31 (Task 8, public-path sweep).** A search of `app/` for tour reads by status or visibility found no other public path: every non-owner read goes through `get_tour`, `share._get_shareable_tour` or `attach_tour_links`; a single scene or floor plan by id is owner only; MCP tools read no tours. `test_admin_moderation_queue_pages_with_cursor` walks the queue with `limit=1` past a tour without `moderated_at`; with the cursor value set to `moderated_at` alone, it fails.
- **S32 (Task 9, Step 2).** Seen before the code: `test_deeplinks_tours.py` failed at import (no `build_tours_app`); `test_deeplinks.py` gave 6 failures (the `tours` key, the two `/tours/create/*` paths, the two AASA counts of 4, the AASA globs); `test_no_live_splat_lab_mentions` failed on the 2 wiki lines. Log: `tours-v2/lanes/backend/t9_step2.log`.
- **S33 (Task 9, store button script).** At HEAD, the fallback page script sets `document.getElementById("storeLink").href` without a check, before the custom-scheme launch. A Node run of the HEAD script with a fake DOM that has no store button threw a `TypeError`, so the launch never ran. The new script checks the element first. The same Node run (Android user agent) of the new tours page goes to `tours360://create/42`; the estate page still sets the store link and goes to `estate360://property/42`. Scratch files: `tours-v2/lanes/backend/t9_js_*`.
- **S34 (Task 9, app facts, read only).** The tours app declares `applinks:api.360ghar.com` (iOS) and host `api.360ghar.com` with path prefix `/tours/` (Android); its bundle id and `applicationId` are `app.agentpilot.tours360`, and its team is `HMWGCVU4SV`, the same team as the ghar and flatmates projects. So the single `DEEPLINK_APPLE_TEAM_ID` holds for the tours entry, and the tours link needs no reverse proxy. The Android manifest also lists the scheme hosts `view` and `v`; the registry claims only `create` (D83). A verified Android App Link for `/tours/view/...` would open the app, but the backend gives 404 for that path in a browser.
- **S35 (Task 9, format).** `app/core/config.py` already fails `ruff format --check` at HEAD (as in S18). The new lines are format-clean; the file was not reformatted. `registry.py` and `service.py` were format-clean at HEAD and are formatted.
- **S36 (Task 10, OpenAPI).** `scripts/generate_openapi.py` at HEAD `1b2a7ee` (319 paths) gave no diff in `docs/openapi.json`: Tasks 1–9 had committed it. Task 10 changes no route or schema. `uv run python scripts/validate_docs_contracts.py` passes with `docs/tours-v2.md` in `required_docs`, so its local links resolve.
- **S37 (Task 10, Docker stop).** During the first full run (at HEAD, before the doc edits), Docker Desktop stopped at about 00:29. The system log gives no reason, and memory was 33 % free afterwards. The Postgres container went down, so every database test from `tests/api/test_tour_uploads.py` on gave errors; the tests before it (about 15 % of the suite) had passed. The run was stopped. Docker Desktop and the container `tours-test-postgres` were started again (no container, volume or database was deleted), and the full run was repeated on the final tree. Logs: `tours-v2/lanes/backend/t10_all_head.log` (stopped run) and `t10_all_final.log`.
- **S38 (Task 10, full lane gates).** Final tree, `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 GATES_DB=test_db_lane DRIFT_DB=drift_db_lane "$G" all -rs` with a new `MYPY_CACHE_DIR`:
  - `lint`: passed.
  - `types`: 13 errors in the 7 files of S2 (`redis.py` 5, `auth_provider.py` 2, `apps_sdk.py` 2, `jwt_verification.py`, `openapi.py`, `panorama.py`, `stitch.py`). No new error. This makes the script exit 1, as at the baseline.
  - `drift`: `OK: models match the database (allowlisted differences: 1)`, the same allowlist as S3.
  - Full suite: 5925 passed, 2 skipped, 0 failed, 31 warnings, in 780 s. Baseline at `21079e5`: 5395 passed, 2 skipped, 29 warnings. The lane adds 530 tests. The 2 skips are the same as at the baseline (`test_enum_parity.py` and `test_schema_drift.py` without `CONTRACT_DRIFT_DATABASE_URL`). The 2 new warnings are the S30 `SAWarning` of `test_public_tour_moderation.py`. The moto tests in `tests/integration/r2/` ran (8 passed, not skipped).
  - `tests/contract` with `CONTRACT_DRIFT_DATABASE_URL=…/drift_db_lane` (D90): 446 passed, none skipped.
  - `workers/gpu`: 64 passed; `ruff check src tests` passed.
- **S39 (lane review fixes, gates).** After commit `ce183a2` (D91–D93), `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 GATES_DB=test_db_lane DRIFT_DB=drift_db_lane "$G" all -rs` with a new `MYPY_CACHE_DIR` (log `tours-v2/lanes/backend/fix_all.log`):
  - `lint`: passed.
  - `types`: the same 13 errors in the 7 files of S2. No new error. The script exits 1, as at the baseline.
  - `drift`: `OK: models match the database (allowlisted differences: 1)`.
  - Full suite: 5936 passed, 2 skipped, 0 failed, 31 warnings, in 1077 s. That is S38 plus the 11 new tests. The 2 skips are the same as in S38. The moto tests in `tests/integration/r2/` ran (8 passed).
  - `workers/gpu`: 64 passed; `ruff check src tests` passed.
  - `scripts/generate_openapi.py` then `git diff --exit-code docs/openapi.json`: no diff (the duplicate route text changed in `ce183a2`).
  - Before the fixes, the 5 new purge cases and `test_a_job_that_ends_at_once_still_fails_its_world` failed on the old code (the files were put back to `HEAD` for one run each, then restored).

## Decision Log

Revision of 2026-12-16 after the plan review. Each entry gives the review finding, the decision and the reason. No finding was rejected.

- **D1 (finding 1, worker DB pool).** Queue bookkeeping runs on `AsyncSessionLocal` (main pool 2/0). Handlers keep the background pool, sized `WORKER_CONCURRENCY + 1`/0 in code. Each runner holds one background session for its whole run and opens no second one (checked in `background.py`, `scene_analysis.py`, `hotspot_suggestions.py`, `stitch.py`), so one spare connection is enough. The worker refuses to start when the background pool is smaller than the concurrency. The worker total is 5 at concurrency 2; `railway.toml` reserves 5 for it, and the worker reserves 12 for the API. Main 2/0 instead of the suggested 1/0 gives heartbeats a second connection while a recovery pass runs.
- **D2 (finding 2, Railway config).** Railway does not read Config as Code for a new service (docs.railway.com/infrastructure-as-code). `railway.worker.toml` is dropped. `apply_worker_env` sets the pools and scheduler flags in code; it keeps `DB_REPLICA_COUNT` and `DB_RESERVED_CLIENT_SLOTS` from the service env when they are set, because they describe the deployment. No `.railway/railway.ts` is added to the repo: `railway config apply` deletes every resource that the file omits, and the page gives no restart-policy key. The IaC snippet stays in `docs/tours-v2.md` with that warning. The pool test reads `WORKER_FORCED_ENV` and `railway.toml`.
- **D3 (finding 3, deploy order).** The API deploy runs the migrations; the worker deploys with that API release and waits with backoff for the queue columns.
- **D4 (finding 4, moderation).** The rule sits in the non-owner branch of `get_tour`, which covers four routes at once; `share.py` and the property tour link query add it separately. `attach_tour_links` runs after the property detail cache read, so no cache invalidation is needed.
- **D5 (findings 5 and 9, duplicate and `auto_source`).** `duplicate_tour` copies the v2 scene and hotspot fields and `vr_url`, but not `storage_prefix` or moderation state. `auto_source` follows the table in "Hotspot `auto_source` rules". An owner position or target update is the confirm action.
- **D6 (findings 6 and 7, purge).** The guard and the cascade read scene URLs, tour thumbnails, floor plan images and world URLs. The prefix is set lazily on the first upload or GPU job, so a tour without R2 use has no prefix. The Cloudinary part runs without R2. A tour with a prefix and no R2 config ends `failed` after its retries, so an admin sees that R2 objects remain (DPDP).
- **D7 (finding 8, legacy rows).** Refined: `claim_next_job` skips rows with `payload IS NULL` instead of failing them, and recovery fails them (pending or processing) without retry only after `JOB_STALE_PROCESSING_S`. Failing them at once could race an old API process that still runs the job in memory during a rolling deploy. `enqueue_job` stores `{}` for an empty payload, so NULL marks legacy rows only.
- **D8 (findings 10 and 11, GPU cancel and external jobs).** `JobSpec.on_cancel` carries the GPU cancel call, so `jobs.py` does not import `compute/gpu.py` (no import cycle). The call runs after the commit and is best effort. `complete_job` and `fail_job` accept `worker_id=None` with a matching `external_id`. A retryable failure clears `external_id`. `dispatch_gpu_job` maps missing GPU or R2 config to `NonRetryableJobError`.
- **D9 (finding 12, provenance).** `SceneFromUpload.provenance` is optional and defaults to `null`, not `camera_360`. Chosen over "required" so that existing clients that do not know the field still work.
- **D10 (finding 13, HEIC).** HEIC is removed from `pano_original`. No HEIC decoder is added in this phase; a decoder needs a licence check first (open item).
- **D11 (finding 14, scenes not ready).** Public paths and tour-wide runners skip scenes with `image_url = ""`; single-scene AI jobs give 409 `SCENE_NOT_READY` before the enqueue, so no credits are reserved. The non-owner `total` count and the property cover subquery use the same filter.
- **D12 (finding 15).** Task 1 updates `test_ai_job_type_enum_lists_the_written_types` to the 21 values.
- **D13 (finding 16).** `test_ws_sees_commits_from_another_session` commits through `committed_session_factory` and runs in `tests/integration/tour_queue/`, where that fixture lives. The poll loop reads through `_poll_session_factory`, which the test points at the test engine.
- **D14 (finding 17, `/ws/user`).** `/ws/user` polls the caller's newly finished jobs every 5 s and sends the same `notification` frames, so the web `Header` keeps its job notices on every replica. `update_job_status` no longer broadcasts, so there are no duplicate frames.
- **D15 (finding 18).** The 2:1 panorama bound applies only to `TOUR_ORIGINAL`, `SCENE_ORIGINAL`, `SCENE_WEB` and `GENERIC_UPLOAD`. The wiki test compares without case.
- **D16 (finding 19).** The code stays `QUOTA_EXCEEDED` (repo convention). Task 10 returns it as a contract note to the web, mobile and admin lanes.
- **D17 (completion pass, 2026-12-16).** The revision above stopped at a usage limit after commit `f9a0532`. A second pass checked each of the 19 findings against this file and against the code. All 19 are fixed by D1–D16. The code facts were checked again: `get_scenes_page` and both public tour routes call `get_tour` with `user_id=None`; `attach_tour_links` holds the cover subquery and the tour link query; the four AI hotspot write paths exist under the names in the `auto_source` table; every tour AI runner opens one `get_bg_session_factory()` session; `ai_jobs.updated_at` has an update trigger, so the legacy stale window works; the API pool total in `railway.toml` is 8+2+2+0 = 12. The pass also made these changes:
  - The gate script path moves from the retired scratchpad to the `tours-v2/bin/` path (brief, "Path change"). Scratch files go under `tours-v2/lanes/backend/`.
  - The full-suite step compares its counts with the baseline log.
  - Quota rules: a job without a reserve row gets no refund. Task 4 adds `test_no_refund_without_reserve`.
- **D18 (Task 1, non-owner scene list).** `GET /api/v1/tours/{id}/scenes` returns the owner `Scene` shape. A signed-in caller who does not own the published tour now gets `capture_meta = null` and `assets.original = null` (`scene_for_non_owner` in `services/tour/tours.py`). Reason: owner-only data must not leak through the authenticated list route. `GET /tours/{id}` already gives the public shape to a non-owner. The owner check sits in the endpoint, the same as in the `get_tour` endpoint. The public routes use `PublicScene`, which has no `capture_meta` and uses `PublicSceneAssets` (no `original`).
- **D19 (Task 1, defaults before flush).** `Tour.moderation_status` and the `AIJobBase` fields `queue`, `attempts`, `max_attempts` and `cost_credits` read `None` as the column default (`_default_when_none` in `schemas/tour.py`). An ORM object gets its Python defaults only at flush, and a response can be built from an object that was not flushed. The response therefore never shows `null` for a NOT NULL column.
- **D20 (Task 1, plan JSON key).** `PlanModelData` keeps the wire key `schema`. The Python field is `schema_id` with alias `schema`, because a field named `schema` shadows `BaseModel.schema`. Input accepts only `schema`, and output writes only `schema` (`serialize_by_alias=True`).
- **D21 (Task 1, write rules).** `SceneCreate` and `SceneUpdate` do not accept `assets`: the server writes it (Task 6), so a body with `assets` gives 422. `heading_deg` is `0 ≤ x < 360`. `room_key` is 1 to 64 characters. `capture_meta` gives 422 for NaN or Infinity and for more than 16 KB of compact UTF-8 JSON. The server never fills `capture_meta.capture_mode`: the capture mode stays a client parameter. A `SceneUpdate` field sent as `null` clears the stored value.
- **D22 (Task 1, `auto_source` on PATCH).** `update_hotspot` sets `manual` when `position` or `target_scene_id` is in the sent fields, also when the value did not change. Clients must send only the fields that changed. Otherwise a title edit that also sends the old position confirms an estimated hotspot.
- **D23 (Task 2, one clock).** Every queue time uses the database clock. `claim_next_job`, `fail_job`, `release_job` and the other writes read `now()` in the same statement that locks the row; `heartbeat_job` writes `now() + lease`; `recover_expired_leases(now=None)` reads `now()`. Reason: `run_after` defaults to the database `now()`, so a worker clock would add skew between hosts.
- **D24 (Task 2, transactions).** The queue functions own the transaction. A path that writes nothing (no due row, owner guard does not match) rolls back to release the row lock. Callers give a session with no pending changes. The owner guard logs a warning and returns `None`.
- **D25 (Task 2, timeouts).** The worker runs the handler in an `asyncio.timeout(spec.timeout_s)` scope. Only the expiry of that scope gives the retryable message `timed out after <n> s`. A `TimeoutError` that the handler raises itself is an ordinary retryable error (`TimeoutError: …`). `JobSpec.timeout_s` is a float, so tests can use 0.05 s.
- **D26 (Task 2, results).** `complete_job` validates the result before any change and raises `ValueError` when it does not match. The worker then fails the job without retry (`invalid result: …`), because the same handler gives the same result again. A result that is not a dict, `None`, or `AwaitingExternal` also fails without retry. A retry sets `progress` to 0. Every final status (through `complete_job`, `fail_job`, recovery, `cancel_ai_job` or `update_job_status`) clears `lease_until` and `locked_by`; `complete_job` keeps `heartbeat_at` and `external_id` as history. `_on_job_terminal` runs before the commit in every final `failed` or `cancelled` path, so the Task 4 refund commits with the status.
- **D27 (Task 2, Sentry).** `app/main.py` sets up Sentry inline and calls `create_app()`, so the worker cannot import it. `app/worker/runner.py` has its own `_init_sentry` with the same options (no PII, `LoggingIntegration(event_level=None)`) and the tag `service=worker`. The worker sends unexpected handler exceptions with `capture_exception`; it does not send `NonRetryableJobError` or timeouts.
- **D28 (Task 2, registry).** `load_default_handlers` uses `importlib.util.find_spec`, so a missing `handlers` module is skipped, but an import error inside it stops the worker at start. `registry_override(*specs)` holds only the given specs. A module registers its specs only on its first import, so Task 3 tests import `handlers` before they enter an override.
- **D29 (Task 2, worker settings).** `WORKER_HEARTBEAT_S`, `WORKER_RECOVERY_INTERVAL_S`, `WORKER_SHUTDOWN_GRACE_S` and `WORKER_SCHEMA_WAIT_MAX_S` are floats (defaults as in the table), and `Worker` takes optional `shutdown_grace_s` and `schema_wait_max_s`, so tests use short times. `WORKER_QUEUES` is parsed at start; an unknown queue name stops the worker. `apply_worker_env` reads `WORKER_CONCURRENCY` from the process environment only (the settings are not loaded yet). If an env file sets a larger `WORKER_CONCURRENCY`, the `Worker` pool check stops the worker at start. One recovery pass changes at most 100 rows of each kind.
- **D30 (Task 2, deploy files).** `railway.toml` keeps configuring the API only and gets `DB_RESERVED_CLIENT_SLOTS = "5"`; its budget comment now says that up to 9 API replicas fit (9 × 12 + 5 = 113 ≤ 120). The `Procfile` gets `worker: python -m app.worker`. `.dockerignore` gets `workers/`, because the GPU worker has its own image (Task 7).
- **D31 (Task 2, payload NULL).** `AIJob.payload` uses `JSONB(none_as_null=True)` (see S5). The column type in the database does not change, and `drift` stays green with the same allowlist.
- **D32 (Task 3, handlers and the API process).** `app/services/tour_ai/handlers.py` registers one `cpu` spec for each of the 11 types when it is imported, and `tour_ai/__init__.py` imports it. Reason: the API process calls `enqueue_job`, which reads the queue and `max_attempts` from the spec, and the specs must exist before a test enters `registry_override`. `runner_handler(module, name)` finds the runner by name at call time (tests patch the module attribute) and binds `ctx.payload` to the runner signature first. A payload that does not fit fails the job without retry (`NonRetryableJobError`), because a retry gives the same payload.
- **D33 (Task 3, timeouts).** Before Task 3 the runners had no time limit. `timeout_s` is 3600 s for tour-wide jobs (`analyze_scenes`, `generate_descriptions`, `generate_tour`, `optimize_tour`, `spatial_connect`, `suggest_tour_hotspots`), 600 s for single-scene jobs (`analyze_scene`, `generate_description`, `suggest_hotspots`, `analyze_floor_plan`) and 900 s for `panorama_stitch` (its own 300 s stitch limit stays inside). A retry after a timeout runs the runner again; the hotspot writes skip existing targets.
- **D34 (Task 3, owner check; Task 2 hand-off note 1).** `Worker._run_handler` sets a `ContextVar` with `(job_id, worker_id)` (`run_as_worker`). For that job, `update_job_status` locks the row and writes only when the row is `processing` and `locked_by` is this worker. Otherwise it rolls back (this also drops the runner's pending changes) and raises `AIJobLeaseLostError`, a subclass of `AIJobCancelledError`. The runners' `except Exception` blocks call `update_job_status(…, "failed")`, which raises again, and the worker stops the attempt without a write. So a runner that lost its lease cannot set a recovered `pending` row back to `processing` with no lease, and it cannot write over a new owner. Calls outside a worker (tests, legacy rows) keep the old behaviour.
- **D35 (Task 3, `completed_at` clock).** `update_job_status` and `cancel_ai_job` set `started_at` and `completed_at` from `statement_timestamp()`, not `now()`: a runner holds its transaction for minutes, and `now()` is the start of the transaction. `/ws/user` compares `completed_at` with the database clock (D23).
- **D36 (Task 3, stitch thumbnail step).** The stitch runner awaits `process_scene_image_background` instead of a detached task (S7). It runs after the 300 s stitch limit and after the stitch semaphore: the store functions return the stored panorama, and `_run_scene_stitch` runs the thumbnail step and then writes `completed`. Reason: the scene already has the new panorama, so a slow thumbnail step must not fail the job. The step opens its own background session. At that time the runner session holds no connection: it committed the scene, and a commit returns the connection to the pool (checked with a probe on a pool of size 1 and no overflow). So a stitch job holds at most one background connection at a time, and D1 stays true.
- **D37 (Task 3, `/ws/jobs` loop).** The loop uses deadlines, not one `receive()` timeout per wait, so a client that sends `ping` often does not delay the reads. `_serve_job` takes `last_state` from the snapshot, so the first poll sends nothing when nothing changed, and a snapshot that is already final starts no poll. Only a missing job closes with 4004. Other read errors are logged, and the next tick reads again. A `pong` counts as a frame for the 30 s heartbeat.
- **D38 (Task 3, `/ws/user` window).** The plan said "move `since` to the last `completed_at`". `completed_at` is set before the commit, so a job can become visible after a newer one, and that rule would skip it. Instead each socket keeps the ids it sent; each read uses `completed_at > max(since, newest_sent − USER_JOB_OVERLAP_S)` (30 s) and leaves out the sent ids. `since` is the database `now()` at connect (the host clock if that read fails). A `failed` row with no error message gets the message "Your tour job failed.", because the frame needs a string.
- **D39 (Task 3, kept code).** `ConnectionManager.connect_job`, `send_job_update` and `job_snapshot_section` stay: the routes do not use them now, but `tests/unit/core/test_websocket.py` and the snapshot-lock test do. `create_ai_job` stays for tests that need a legacy row (`payload IS NULL`). `helpers.py` loses `_track_background_task`, `_run_with_semaphore`, `_AI_TASK_SEMAPHORE` and `_BACKGROUND_TASKS`; `WORKER_CONCURRENCY` now limits how many jobs run at once.
- **D40 (Task 4, reserve transaction).** `enqueue_job` adds the job, then `reserve_credits` locks the entitlement (lazy insert, then `SELECT … FOR UPDATE`), inserts the period's grant row when it is missing, and reads `SUM(delta)` in a new statement after the lock. When the balance is too low it raises `QuotaExceededError`; `enqueue_job` rolls back and re-raises, so no job row and no reserve row remain. Otherwise it flushes the job (the ledger row refers to it; the session does not autoflush) and inserts the reserve row, and `enqueue_job` commits. The refund takes no entitlement lock (it only adds credits), so it cannot deadlock with a reserve. `adjust_credits` takes the lock, so an admin debit and a reserve cannot both spend the same balance.
- **D41 (Task 4, `generate_tour` is one transaction).** `generate_tour` flushed and committed the tour and its scenes before `enqueue_job`, so a 402 from a race past the early check left an empty draft tour. It now only flushes them; `enqueue_job` commits the tour, the scenes, the job and the reserve together, and a 402 rolls all of them back. `enqueue_job` documents that its commit or rollback covers the caller's pending changes. Uploaded images of such a request stay in Cloudinary; the early check before the upload makes this rare.
- **D42 (Task 4, check before upload).** `POST /ai/tours/generate` has no request session (short-session auth), so it calls `assert_can_afford` in a short `get_bg_session_factory()` session after the file-type checks and before `upload_batch`. The check takes no lock and does not commit its lazy rows; the reserve checks again under the lock.
- **D43 (Task 4, a grant change during a month).** The `monthly_grant` row of a period is written once. A tier or grant change (`grant_tier`, or a role change while `granted_by` is NULL) after that row exists applies from the next period; an admin gives credits now with `adjust_credits`. `CreditSummary.monthly_grant` (and the 402 details) show the configured grant (entitlement value or tier default), not the amount of this period's row. This follows the quota rules as written; a top-up on upgrade is not added. Task 8 shows this in the admin API docs.
- **D44 (Task 4, period clock).** Periods use the Python UTC clock (`current_period()`), not the database clock: the unit is a month, and the tests move it with `freeze_time(..., real_asyncio=True)` so the event loop keeps its real clock. Queue times stay on the database clock (D23). `resets_at` in the 402 details is an ISO string with `Z`, because the error handler writes `details` into JSON as it is.
- **D45 (Task 4, wire shapes).** `CreditSummary` has a `costs` property, and `TourCreditSummary` validates from it with `from_attributes`, so `app/schemas/tour_credits.py` imports no service module. The six job routes document 402 and 429 in `docs/openapi.json`. `credit_cost` raises `ValueError` for an unknown job type; `adjust_credits` raises `ValueError` for `delta = 0`, and `grant_tier` for a negative grant (Task 8 validates both in the request schemas).
- **D46 (Task 5, modules).** The upload rules and the route logic are in `app/services/tour_media/uploads.py` (not in the plan); the route file only calls it. `ObjectStore` has one more method, `delete_object(bucket, key)`: complete deletes a file over the limits, and abort deletes the object. `docs/repo-contract.json` lists `r2/keys.py`, `r2/memory.py`, `r2/service.py`, `tour_media/purge.py`, `tour_media/uploads.py` and the endpoint module `tour_uploads`.
- **D47 (Task 5, content types).** The server makes the content type lower case and removes parameters (`Image/PNG; x=y` gives `image/png`). The key extension comes from the content type, not from the file name. `floor_plan` "image/*" is a list of raster types: JPEG, PNG, WebP, GIF, HEIC, HEIF, AVIF, TIFF, BMP, plus PDF. SVG is refused, because it can hold script. `capture_log` also accepts `application/x-zip-compressed` (the type that Windows browsers send). `roomplan` accepts `application/json` and `model/vnd.usdz+zip`. A 422 gives `details` `{kind, content_type, allowed}` or `{kind, size_bytes, max_bytes}`.
- **D48 (Task 5, ticket order).** `get_object_store()` (503), then the caller's own tour that is not deleted (else 404, also for a published tour of another user; `get_tour` gives 403 there), then the limits (a refused file sets no prefix), then `ensure_tour_storage_prefix` and commit, then the signature. The upload id in the key is `uuid4().hex`. A single PUT signs `Content-Type` and `Content-Length`; the ticket `headers` has `Content-Type`. A multipart ticket has all part URLs (6 h); its `expires_at` is the part expiry.
- **D49 (Task 5, complete and abort).** Complete reads the object with HEAD and checks size and content type again, because the client can send other bytes to a part URL. A multipart error gives 409 `UPLOAD_NOT_IN_STORAGE` with `details.reason` (the S3 error code). `NoSuchUpload` when the object exists gives 200, so a repeat call after success works. In abort, `multipart_upload_id` is optional (the plan has it required), so a client can also delete a single-PUT object. Abort ignores an unknown upload id and a missing object (204).
- **D50 (Task 5, S3 client).** `S3ObjectStore` imports boto3 in `__init__`, so the API process loads boto3 only when R2 is configured and used. The client sets `request_checksum_calculation` and `response_checksum_validation` to `when_required`; otherwise botocore 1.36 and later adds CRC32 checksum parameters to the presigned PUT, and a browser PUT of other bytes fails. The moto test checks that the URL has no checksum parameter. `get_object_store()` caches the store per settings values. `delete_prefix` lists with `list_objects_v2` pages, deletes in batches of 1000 (`Quiet`), raises `ObjectStoreError` when the response has `Errors` (the job retries), then aborts the open multipart uploads under the prefix (their parts are user data). It refuses a prefix that is not a folder under the bucket root.
- **D51 (Task 5, purge order).** The purge reads the prefix from the tour row (an upload ticket can set it after the delete wrote the payload); it uses the payload only when the row is gone. An invalid tour id or prefix gives `NonRetryableJobError`. The read transaction commits before the network calls. Cloudinary runs first, then R2. A Cloudinary or R2 error raises, so the job retries (3 attempts, timeout 1800 s). `delete_by_prefix` sends `invalidate=True` (CDN cache) and follows `next_cursor` while the response is `partial`. A `delete_folder` error other than "not found" is only logged: the assets are already gone. The guard reads the seven reference columns with `LIKE` (`autoescape=True`) joined to live tours.
- **D52 (Task 5, cascade loop).** After the deletes, the purge queues a purge only for a soft-deleted tour that has no pending or processing purge job, and whose last purge is missing or completed with a `referenced_by_live_tour` skip. Without this, two deleted tours that use each other's media would queue each other forever. The job belongs to the owner of that tour. Known gap: when the other tour's purge is still `processing` (it read its guard while this tour was live), no new purge is queued, and the part that it skipped stays. This needs the two deletes within seconds of each other; the open item "Late upload after a tour delete" lists the fix options.
- **D53 (Task 5, system job).** `tour_media_purge` is in `SYSTEM_JOB_TYPES` (`app/services/tour_ai/jobs.py`). `POST /ai/jobs/{id}/cancel` gives 409 `JOB_NOT_CANCELLABLE` for it (a user must not stop a DPDP purge), and `/ws/user` sends no job notice for it (the user did not ask for it). The handler is `handle_tour_media_purge` in `handlers.py`; it reads `purge.purge_tour_media` at call time. `GET /ai/jobs` still lists the purge jobs of the user (the user can see that the media was deleted). The Task 4 burst limits are per IP on the enqueue routes, so purge rows do not count against them. `tests/integration/tour_queue/test_media_purge_worker.py` runs the purge through `Worker.run_once`: the worker stores the result, and the no-R2 case retries 3 times, ends `failed`, and writes no refund row (cost 0).
- **D54 (Task 5, delete commit).** `delete_tour` no longer commits itself: `enqueue_job` commits the soft delete and the purge job (`charge=False`, cost 0) together, so a deleted tour always has its purge job. `create_tour` sets no prefix; the first upload ticket sets it. `delete_tour` is the only place in `app/` that sets `tours.deleted_at`, and the tour delete route is its only caller. `tours.storage_prefix` has a unique partial index, and `duplicate_tour` does not copy it, so a purge cannot delete the private files of another tour.
- **D55 (Task 6, Cloudinary variants).** `storage/processing.py` splits the scene variants into `encode_scene_variants(image)` (CPU only: 512 px WebP thumbnail and 4096 px WebP web image), `upload_scene_variants(...)` (thumbnail, then web) and `derive_cloudinary_variants(...)` (both). `upload_scene_image` keeps its signature and its upload order (original, thumbnail, web); a characterization test pins the calls, folders, public ids and result keys. `fit_within` is public.
- **D56 (Task 6, 2048 px fix).** `optimize_setting(folder, image_bytes)` gives `(max dimension, quality)`. It reads only the image header; an image in `PANORAMA_FOLDERS` with `|w/h − 2| ≤ 0.02` gets `max(folder bound, 4096)`. A header that Pillow cannot read gives the folder bound.
- **D57 (Task 6, derive run).** Pillow and Cloudinary calls run in `asyncio.to_thread`, so the worker heartbeat keeps the lease. No database session is open during the compute: each step opens a short session. Progress goes through `update_job_status` (5, 20, 40, then 50 to 95 by tile count), so a cancelled job stops at the next step with `AIJobCancelledError`. One derive runs at a time per process (`asyncio.Semaphore(1)`): a 16384 px source takes about 400 MB as RGB. The Cloudinary helpers get a copy scaled to 4096 px, not the source. Tiles are encoded one level at a time and uploaded at most 8 at a time, so memory holds one level of tiles at most (512 tiles at 16384 px).
- **D58 (Task 6, decode limits).** The derive does not change the global `Image.MAX_IMAGE_PIXELS`: it applies to every upload path in the process. It ignores `DecompressionBombWarning` locally and checks the header before `load()`: 2:1 within 0.02, width ≤ 16384 and pixels ≤ 16384·8192. Pillow's `DecompressionBombError` (above twice its default limit) and an unreadable file give `NonRetryableJobError`. The format must be JPEG, PNG or WebP. RGBA and palette images become RGB.
- **D59 (Task 6, revision and retries).** `rev` is the first 12 hex characters of the job id. It is the public folder and also the Cloudinary file id (`{rev}_web`, `{rev}_thumb`; Cloudinary uploads use `overwrite=False`). A retry writes the same keys and ids and gives the same result. Not retried (`NonRetryableJobError`): a bad payload, a deleted scene or tour, a key that is not a `pano_original` of the scene's tour, a missing or too large original, an unreadable or wrong-shape image, and R2 not configured. A storage or Cloudinary error raises as it is, so the job retries (3 attempts, timeout 1800 s). Every failure writes `scenes.processing_error` (at most 500 characters, best effort, only while the scene is not processed); success clears it.
- **D60 (Task 6, final write).** The scene row is locked (`FOR UPDATE`) and read with its tour's `deleted_at`. When the scene is gone or the tour is deleted, the derive deletes the files of its own revision (the public prefix and the two Cloudinary ids, best effort) and fails without retry. Otherwise it writes `image_url`, `thumbnail_url`, `vr_url`, `is_processed`, `scene_metadata.dimensions`, `scene_metadata.is_panorama` and a new `assets` dict: the stored keys stay, `original`, `web`, `vr` and `tiles` are replaced. `tiles` is null when the source is narrower than 2048 px.
- **D61 (Task 6, route).** `create_scene_from_upload` (in `derive.py`) checks in this order: R2 configured (503), the caller's own live tour (404), the key (`require_stored_upload` in `uploads.py`: 404 `UPLOAD_NOT_FOUND` when it is not a `pano_original` key of this tour, also for a tour without a prefix; 409 `UPLOAD_NOT_IN_STORAGE`; 422 for the stored type or size; the object is not deleted). The scene gets `assets.original {key, size_bytes, content_type}` at once; width and height come with the derive. `enqueue_job` commits the scene and the job together. `pano_derive` costs 0 credits, so no reserve row is written.
- **D62 (Task 6, readiness beyond the pinned list).** The enqueue checks count ready scenes: `analyze_tour_scenes` and `generate_tour_descriptions` need one, `suggest_tour_hotspots` needs two (400 as before). `_ensure_navigation_hotspots`, `_apply_spatial_navigation`, `_apply_spatial_tour_plan` and the floor plan markers use ready scenes only, and the link targets of `_run_hotspot_suggestions` are ready scenes. `public_tour_view` (also used by `GET /tours/{id}` for a non-owner) sets `scene_count` to the ready count and sets `settings.initial_scene_id` to null when it names a scene that is not ready. The share preview takes `og:image` from the first ready scene. `POST /ai/scenes/{id}/hotspots` documents 409 `SCENE_NOT_READY`. The job result of `_run_tour_generation` still lists every scene: only the owner reads it.
- **D63 (Task 7, Modal app).** `modal_app.py` serves one `@modal.asgi_app(requires_proxy_auth=True)` FastAPI app with `POST /submit`, `GET /status/{external_id}` and `POST /cancel/{external_id}`, so `MODAL_GPU_BASE_URL` is one base URL. `/submit` checks the `X-Tours-GPU-Signature` of the job body with `GPU_WEBHOOK_SECRET` (the API signs it) and validates the job, then `run.spawn`; the external id is the `FunctionCall` id. `run` is an L4 GPU function with `timeout=14400`; it posts each event to the callback URL. `/status` maps `TimeoutError` to `running` and an expired or unknown call to `unknown`. The package also has `src/tours360_gpu/__main__.py` (for `python -m tours360_gpu`) and `tests/test_cli.py`.
- **D64 (Task 7, limits).** `find_limit_violation` is one function in both contract copies. Every input of every type is at most 4 GiB (the plan named the video types only; a 4 GiB input is too large for any job). `video_duration_s` applies to `video_to_tour` and `video_to_world`: a value that is not a number, negative or above 600 is a violation; no value passes. `plan.rooms` above 15 applies to the floorplan types. The dispatch reads the input sizes with HEAD calls; `SelfHostedProvider` checks the params before it reserves credits.
- **D65 (Task 7, results).** The worker result is `{outputs: {name: key}, data}`. The API stores `GpuJobResult {outputs, metrics, data}`. Every output name must be a payload output, and its key must be `job_key(prefix, job_id, name)`; else the job fails without retry (`invalid result: …`). Results hold keys, not URLs. `GPU_COMPLETION_HOOKS` is empty; a hook error raises (HTTP 500), so the worker sends the event again.
- **D66 (Task 7, `apply_gpu_event`).** It returns `GpuEventOutcome(job_id, status, applied)`, not `tuple[AIJob, bool]` (S23). It locks the row `FOR UPDATE`. A non-gpu row gives 409. A final or `pending` row gives `applied=False`. A row without a stored `external_id`, or an event id that differs from it, gives 409. `progress` keeps the highest value. `gpu_seconds` and `gpu_cost_usd` (rounded to 4 places) are written with a guarded `UPDATE` (status `processing` and the same `external_id`), because `complete_job` and `fail_job` read the row with `populate_existing`. The failed message is `"<code>: <message>"`.
- **D67 (Task 7, sweep).** `sweep_gpu_jobs` reads at most 50 `processing` gpu rows with an `external_id` that are past `lease_until`, or that did not change for 600 s (`GPU_POLL_STALE_S`, so a lost webhook is found before the deadline). It holds no lock while it polls; a poll error skips the row. A final event from the poll goes to `apply_gpu_event`. Past the deadline and still queued or running: cancel (best effort) and fail `"GPU timeout"` without retry (a retry would run as long again). Past the deadline and failed or unknown without an event: fail with retry (`"GPU job lost (backend state …)"`). With no backend, rows past the deadline fail without retry, so the credits come back. A poll error past the deadline also cancels (best effort) and fails without retry (`"GPU timeout: the GPU backend did not answer"`). An event that cannot be applied (another external job, a hook error) counts as no event, so the row still ends at its deadline. An error on one row does not stop the batch; rows are read in `lease_until` order, nulls first. `Worker.recover()` runs the sweep when the worker claims the `gpu` queue; an error is logged and the tick goes on.
- **D68 (Task 7, cancel during submit).** `mark_awaiting_external` returns `bool`. When it writes nothing (the row was cancelled while the handler submitted), `Worker._finish` calls the spec's `on_cancel` with a transient `AIJob` that carries the new `external_id`, so the submitted GPU job is stopped.
- **D69 (Task 7, GPU specs).** The 8 GPU types use queue `gpu`, `max_attempts` 2 and a handler timeout of 300 s: the handler only submits. The GPU time limit is `GPU_JOB_TIMEOUT_S` (60 to 14400, default 3600); the deadline is the database `now()` + timeout + 300 s. `handlers.py` wraps `dispatch_gpu_job` and `cancel_gpu_external` in functions that read the `compute.gpu` module at call time, so there is no import cycle. The dispatch commits the tour prefix before any storage call and holds no session during `backend.submit`. An input key must be a file of the job's tour (`parse_tour_key`); a missing input, a bad payload, a deleted tour, missing GPU config and a limit violation fail without retry.
- **D70 (Task 7, webhook).** The route has no body parameter: it reads the raw body, checks the signature, then parses (a signed bad body gives 422 with `body` locations; an unsigned body gives 401 first). The rate limit (600 a minute per IP) comes first. `openapi.py` adds `GpuEvent` and the models it uses to the components (`models_json_schema`), and the route sets its request body to `GpuEvent` with `openapi_extra`. `GpuEventAck` is in `app/schemas/tour.py`. Any matching `v1=` passes, so the secret can rotate.
- **D71 (Task 7, world providers).** `SelfHostedProvider` maps (source, kind): (video, splat) → `video_to_world`, `sog`, `video_capture`; (video, mesh) → `video_to_world`, `glb`, `video_capture`; (floor_plan, dollhouse or massing) → `floorplan_build`, `glb`, `rendered_from_plan`. Video inputs must be `video` uploads; plan inputs `floor_plan` or `roomplan` uploads of the same tour (1 to 8 keys). The job payload gets `params.world_id`, `kind` and `format`; outputs `world.sog` or `world.glb`. `enqueue_job` commits the world and the job together (a 402 leaves neither), then `world.job_id` is set. `cancel` cancels the job and sets the world `failed`. When the job fails, the world stays `pending`: Task 8 (or the first built GPU job type) must follow the job status. No route calls the providers yet.
- **D72 (Task 7, config).** `GPU_WEBHOOK_SECRET`, `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` are in `SECRET_FIELD_NAMES`; `.env.example` lists every GPU setting empty, with `GPU_BACKEND=disabled`. `GPU_BACKEND=modal` needs the 4 Modal and webhook settings, else 503 `GPU_NOT_CONFIGURED`. `GPU_BACKEND=fake` gives one `LocalFakeGpuBackend` per process; it runs nothing.
- **D73 (Task 8, tour detail with worlds).** `Tour` has no ORM relationship to `tour_worlds`. `tours.tour_detail_view(db, tour, viewer_id)` loads the worlds with one query (`created_at, id`): the owner gets `TourWithScenes` with every world and `job_id`; any other caller gets `public_tour_view(tour, worlds)` with the `ready` worlds as `PublicTourWorld`. `GET /tours/{id}` and `GET /public/tours/{id}` use it (the public route counts the view first, as before).
- **D74 (Task 8, publish rule).** `publish_tour` checks the loaded scenes first (`image_url` not empty) and queries for a `ready` world only when no scene is ready, so the unit tests with a mocked session need no world query. Message: `Cannot publish a tour without a scene or a ready 3D world` (400 `BAD_REQUEST`).
- **D75 (Task 8, world URL).** `TourWorldCreate.url` must be `https` with a host and no user name or password (≤ 500 characters). The service also refuses (422 `WORLD_URL_NOT_ALLOWED`, `details.reference`) a URL that contains `t/{prefix}/` (24 hex) of another tour or `/tours/{id}/` of another tour, because the purge guard counts world URLs (S29). The tour's own prefix and folder are allowed. `transform_4x4` takes 16 finite numbers; `splat_count` is 0 to 2^31−1.
- **D76 (Task 8, world limits and owner routes).** A tour has at most 50 worlds (409 `WORLD_LIMIT_REACHED`); the create locks the tour row, so parallel creates cannot pass the limit. The world and plan routes are owner only: another user's tour, also a published one, and a deleted tour give 404 `TOUR_NOT_FOUND` (`helpers.get_owned_live_tour`). An unknown world gives 404 `WORLD_NOT_FOUND`.
- **D77 (Task 8, world and its job).** `DELETE /tours/{id}/worlds/{world_id}` cancels the world's build job first when it is `pending` or `processing` (`cancel_ai_job`: credits come back, a GPU job is stopped), then deletes the row. The world files stay in R2 until the tour purge. `_on_job_terminal` sets the `pending` or `processing` worlds of a `gpu` job to `failed` in the same transaction as the final `failed` or `cancelled` status (this closes the D71 gap). A retry does not change the world. Setting a world `ready` stays with the first built GPU job type.
- **D78 (Task 8, plan model).** `PUT /plan-model` is one `INSERT … ON CONFLICT (tour_id, floor_index) DO UPDATE` that also sets `verified=false`, `verified_by=NULL`, `verified_at=NULL` and `updated_at=now()`: a new plan needs a new confirm. The plan is stored with `PlanModelData.model_dump(mode="json")`, so the JSON key is `schema`. The response does not use `read_json` (it drops the aliased key). A `floor_plan_id` that is not a floor plan of the same tour gives 422 `FLOOR_PLAN_NOT_IN_TOUR`.
- **D79 (Task 8, moderation).** `is_publicly_visible` reads `None` (a tour not flushed yet) as `none`. `publicly_visible_clause()` is the SQL form for `attach_tour_links`. `moderate_tour` and `flag_tour` select the tour directly (not through `get_tour`, which refuses a non-owner), lock it, set the status, note, `moderated_by` and `moderated_at`, and commit. The note replaces the earlier note; `approve` without a note clears it. Any status can change to any other. A deleted tour gives 404. The request schema requires a note of 3 to 1000 characters for `flag` and `reject`; the service raises `ValueError` as a second guard.
- **D80 (Task 8, admin API).** `GET /admin/tours/jobs` is newest first (`created_at, id` desc) and `GET /admin/tours/moderation` is oldest action first (`coalesce(moderated_at, created_at), id`); both bind the cursor to the filters (another filter with the same cursor gives 422 `INVALID_CURSOR`). `queue_wait_s` = `started_at − created_at` and `run_s` = `completed_at − started_at`, in seconds (3 decimals), null until both times exist; `started_at` is the first claim, so `run_s` includes retries. `gpu_cost_usd` is a JSON number. `GET /entitlements/{user_id}` returns `AdminTourCreditSummary` (`TourCreditSummary` + `user_id`, `granted_by`). `PUT /entitlements/{user_id}` limits `monthly_grant` to 0..1000000; its docs state D43. `POST /credits/{user_id}/adjust` returns 201 (a new ledger row). An unknown user gives 404 `USER_NOT_FOUND`; a non-admin gets 403 `ADMIN_REQUIRED` on every route.
- **D81 (Task 9, registry entry).** `build_tours_app(settings)` is an item of the `APP_REGISTRY` tuple, not a later append: `_BY_KEY`, `_PREFIXED_APPS`, `_ROOT_ENTITY_INDEX` and the redirect routes are built once from the tuple. The ids, store URLs and web link template are read at import (a change needs a restart); the fingerprints are read for each request, as for the other apps. A blank id setting gives the `Settings` field default, so the AASA file never has `TEAMID.` and assetlinks never has an empty `package_name`. Store URLs and the template are stripped. `web_fallback_url` is `https://tours.360ghar.com` (used only without an id, which the routes never give).
- **D82 (Task 9, fallback page).** The store button is left out only when both store URLs are empty; the hint then says "continue on the website". The four other apps keep their button and their behaviour (iOS still falls back to the Play URL). `web_link(id)` fills `{id}` with `str.replace` and `quote(id, safe="")`, so other braces in a configured template do not raise; an empty template gives the canonical HTTPS path. `property_id=new` goes to the web create page, which reads `property_id` with `parsePropertyId` and treats `new` as no property.
- **D83 (Task 9, scope).** Only the `create` entity: `view` and `v` from the tours manifest are not in the fixed contract. No `webcredentials` for the tours app. `.env.example` gets the six settings now, as Tasks 5 and 7 did for theirs. The wiki `/deeplinks` row names the tours link. `.wiki/reference/configuration.md` has no deep-link section; Task 10 decides whether to add one. `docs/openapi.json` does not change (checked with `scripts/generate_openapi.py`).
- **D84 (Task 10, docs source).** `docs/tours-v2.md` follows the code and this Decision Log where they differ from the older Interfaces text (for example D38, D43, D49, D53, D64, D66, D69 and D75–D80). The route table lists the 16 new paths from `docs/openapi.json`. `docs/openapi.json` did not change in Task 10 (S36).
- **D85 (Task 10, Railway snippet).** The Railway IaC reference (read on 2026-12-18) shows the `service()` keys `build`, `start`, `env`, `replicas`, `healthcheck` and `preDeploy`, and no restart-policy key. The `.railway/railway.ts` snippet in `docs/tours-v2.md` uses only `build: { builder: "DOCKERFILE" }`, `start`, `replicas` and `env`, is marked "not applied", and carries the warning that `railway config apply` deletes every resource that the file omits. The restart policy `ALWAYS`, no health check and no pre-deploy command are dashboard steps. No `.railway/railway.ts` file is added (D2).
- **D86 (Task 10, bucket CORS).** The CORS JSON uses the Cloudflare dashboard format (an array of rules with `AllowedOrigins`, `AllowedMethods`, `AllowedHeaders`, `ExposeHeaders`, `MaxAgeSeconds`; Cloudflare R2 CORS page, read on 2026-12-18). The `wrangler r2 bucket cors set` file has another format (`{"rules": [...]}`) and is not given. The private rule allows the `Content-Type` request header, because the single-PUT URL signs it, and exposes `ETag` for multipart complete. Its dev origins are `http://localhost:5173` and `http://localhost:4173` (Vite dev and preview defaults); add others as needed. The public rule is GET and HEAD from `*`.
- **D87 (Task 10, `.env.example`).** The 16 settings that were missing (`DB_RESERVED_CLIENT_SLOTS`, the 8 `WORKER_*`, the 3 `JOB_*` and the 4 `TOUR_CREDITS_GRANT_*`) are commented lines with the defaults, like the `DB_*` lines: a blank value for an `int` field fails `Settings`. A script compared every setting that `app/core/config.py` added since `21079e5` with the file; none is missing now.
- **D88 (Task 10, repo contract).** `required_docs` gets `docs/tours-v2.md`. `required_doc_path_mentions` (an existing key) gets an entry for `docs/tours-v2.md` (`app/worker/env.py`, `python -m app.worker`, `app/services/tour_ai/jobs.py`, `workers/gpu/contract/`, `QUOTA_EXCEEDED`) and the mention `tests/integration/tour_queue/conftest.py` for `docs/testing-contract.md`. No new top-level key. `top_level_paths` already had `app/worker` and `workers/gpu` (Tasks 2 and 7).
- **D89 (Task 10, wiki).** The AGENTS.md maintenance table sends new settings, routes, background jobs and dependencies to `.wiki/` (D83 left this to Task 10). Task 10 adds short pointers to `docs/tours-v2.md`: a settings table in `.wiki/reference/configuration.md`, the new route rows and the module counts (52 modules, 54 `include_router` calls) in `.wiki/api/index.md`, a worker section in `.wiki/systems/infrastructure.md`, `boto3` in `.wiki/reference/dependencies.md`, and a "Tours v2 foundations" section in `.wiki/features/virtual-tours.md`. It also fixes the lines of that page that still described the in-process background tasks that Task 3 removed (`_AI_TASK_SEMAPHORE`, `_track_background_task`). `.wiki/systems/models.md`, `.wiki/reference/data-models.md` and `.wiki/systems/services-layer.md` do not list the v2 models and services yet (open item).
- **D90 (Task 10, contract test command).** The bare `uv run python -m pytest -q tests/contract` gets no `TEST_DATABASE_URL`, so `tests/conftest.py` falls back to `localhost:5432`, and the app settings can read `.env`. The run used the gate script, which sets the local test URLs: `CONTRACT_DRIFT_DATABASE_URL=postgresql://test_user:test_password@localhost:55432/drift_db_lane GATES_DB=test_db_lane "$G" tests tests/contract`.
- **D91 (review F1, purge guard owner).** `_live_tour_uses` counts only live tours of the deleted tour's owner (`tours.user_id` from the tour row; the job's `user_id` when the row is gone). This closes S29: a user can write another user's `t/{prefix}/` or `/tours/{id}/` into an own scene, thumbnail or floor plan URL, and before this fix that stopped the DPDP purge of the other user's tour. Only the owner can duplicate a tour (`_ensure_tour_ownership`), so the duplicate case still holds. `_queue_cascade` also queues only the owner's soft-deleted tours: another owner's guard does not count this owner's tours, so this delete cannot change its result. The world URL check (D75) stays as a second guard. Rejected alternative: the `foreign_storage_ref` check on scene, thumbnail and floor plan writes. It misses rows that already exist, and a duplicate holds the source's URLs on purpose. Tests: `test_another_users_live_tour_does_not_block_the_purge` (scene, tour thumbnail, floor plan), `test_purge_of_a_missing_row_counts_the_job_users_tours`, `test_cascade_skips_tours_of_another_owner`. All 5 cases failed on the code before the fix.
- **D92 (review F2, duplicate and moderation).** `duplicate_tour` gives 409 `TOUR_UNDER_MODERATION` (`TourUnderModerationError`, `details.moderation_status`) for a `flagged` or `rejected` tour. It uses `is_publicly_visible`, the one moderation rule. The copy still starts at moderation `none` (D5: no moderation fields are copied), so copying the state was not chosen. `none` and `approved` tours copy as before. Test: `test_duplicate_refuses_a_flagged_or_rejected_tour` (4 cases; a refused call adds no tour row).
- **D93 (review F3, world and job in one commit).** `enqueue_job` has a keyword `commit` (default `True`). With `commit=False` it flushes the job row and its credit reserve, and the caller commits. `SelfHostedProvider.start_build` uses it: it adds the `TourWorld` with `job_id` after the flush, then commits once. Before, the job committed first and `world.job_id` came in a second commit, so a worker that ended the job between the two commits left the world `pending` for ever. The job row must be flushed first because `tour_worlds.job_id` is a foreign key to `ai_jobs.id`, and SQLAlchemy sorts the inserts of two mappers without a `relationship()` by class path (`app.models.tour_v2.TourWorld` before `app.models.tours.AIJob`), not by foreign key. Rejected alternative: read the job status again after the second commit. A crash between the two commits still leaves a world without a job. Tests: `test_a_job_that_ends_at_once_still_fails_its_world` (a worker claims and fails the job inside the commit that makes it visible; it failed on the code before the fix) and `test_self_hosted_402_leaves_no_world_and_no_job`.
