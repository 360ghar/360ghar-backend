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
- **Job progress.** `/ws/jobs/{id}` reads the job row every 1 s. This works with more than one process.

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
- **Per-task gates.** Each task runs these from the repo root:
  - `GATES_DB=test_db_lane DRIFT_DB=drift_db_lane /private/tmp/claude-501/s/346214801122/scratchpad/bin/backend_gates.sh tests <task test paths>`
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

### R2 key layout (`app/services/r2/keys.py`)

- The prefix is `secrets.token_hex(12)`: 24 lowercase hex characters. The service stores it on `tours.storage_prefix` on first use and never changes it.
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
- **Refund.** Once, when a job reaches final `failed` or `cancelled`. Not on a retry. The refund row is `delta = +cost`, with the period of its reserve row. Idempotency comes from `uq_ai_credit_ledger_job_reason`.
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
5. **Tour delete.** The purge removes R2 objects under the tour prefix in both buckets, and the Cloudinary folder `360ghar/tours/{tour_id}`. It skips when a live tour (for example a duplicate) still points at those URLs. → Task 5.
6. **The WebSocket sees a change written by another process.** The test commits from another session; the socket gets the frame within about 1 s. → Task 3.
7. **The worker process never starts the API schedulers or the FastAPI lifespan.** → Task 2 `test_worker_env_turns_schedulers_off`.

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
- Modify: `app/services/tour/scenes.py`, `app/services/tour/tours.py` so that they persist the new writable fields. In `app/services/tour/hotspots.py`, a REST-created hotspot gets `auto_source=manual`.
- Modify: `app/infrastructure/lifespan.py` only if `_verify_schema_columns` needs it. It must not, because the columns exist after migration.
- Test: `tests/unit/models/test_tour_v2_models.py`, `tests/unit/schemas/test_tour_v2_schemas.py`, `tests/api/test_tour_v2_fields.py`

**Interfaces:**
- Produces: the tables, columns and enums in "Pinned data shapes"; the models `TourWorld`, `PlanModel`, `TourEntitlement` and `AICreditLedger`; and the schemas in `app/schemas/tour_assets.py`.

- [ ] **Step 1: Write the failing tests.**
  - `test_new_enum_values` checks the exact value lists.
  - `test_scene_v2_round_trip` creates a scene through `POST /api/v1/tours/{id}/scenes` with `position_m`, `heading_deg`, `floor_index`, `room_key`, `provenance` and `capture_meta`. `GET` returns them.
  - `test_public_scene_hides_original_and_capture_meta`.
  - `test_old_payloads_still_validate`: a v1 scene or tour JSON without the new keys validates and serialises with `null`.
  - `test_capture_meta_over_16kb_rejected` (422).
  - `test_plan_model_data_rejects_unknown_wall_ref`.
  - `test_hotspot_rest_create_sets_manual`.
  - `test_ai_job_defaults`: a new `AIJob` has `queue=cpu`, `attempts=0`, `max_attempts=3`, `cost_credits=0`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement the migrations, models and schemas.**
- [ ] **Step 4: Run the gates.**
  - `tests tests/unit/models/test_tour_v2_models.py tests/unit/schemas/test_tour_v2_schemas.py tests/api/test_tour_v2_fields.py tests/unit/schemas/test_tour_contract.py tests/contract/test_enum_parity.py`, then `lint`, `types`, `drift`.
  - `drift` must pass with no new allowlist line.
  - After `drift` has built `drift_db_lane`, run `CONTRACT_DRIFT_DATABASE_URL=postgresql://test_user:test_password@localhost:55432/drift_db_lane uv run python -m pytest -q tests/contract/test_enum_parity.py tests/contract/test_schema_drift.py`.
  - Regenerate `docs/openapi.json`.
- [ ] **Step 5: Commit.** `feat(tours-v2): add schema v2 tables, columns and optional fields`.

### Task 2: Durable job queue core, handler registry and worker process

**Files:**
- Modify:
  - `app/services/tour_ai/jobs.py`: queue functions;
  - `app/core/config.py`: worker settings and `DB_RESERVED_CLIENT_SLOTS: int = 0`;
  - `app/core/database.py`: add `DB_RESERVED_CLIENT_SLOTS` to the total in `_validate_database_pooler_config`.
- Create:
  - `app/services/tour_ai/job_registry.py`;
  - `app/worker/__init__.py` (empty, no settings import), `app/worker/env.py`, `app/worker/runner.py`, `app/worker/__main__.py`;
  - `railway.worker.toml`.
- Modify: `Procfile` (add `worker: python -m app.worker`), `.dockerignore` (add `workers/`), `docs/repo-contract.json` (`tour_ai/job_registry.py`; add `app/worker` to `top_level_paths`).
- Test:
  - `tests/integration/tour_queue/conftest.py`: `committed_session_factory`, `committed_user`;
  - `tests/integration/tour_queue/test_queue_claim.py`;
  - `tests/unit/worker/test_worker_runner.py`, `tests/unit/worker/test_worker_env.py`;
  - `tests/unit/app/test_railway_worker_config.py`;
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
  | `JOB_RETRY_BASE_S` | 30 |
  | `JOB_RETRY_MAX_S` | 900 |
  | `JOB_STALE_PROCESSING_S` | 900 |
- **`job_registry.py`.**
  - `JobContext(job_id: str, job_type: AIJobType, user_id: int, tour_id: str|None, scene_id: str|None, payload: dict[str, Any], input_ref: str|None, attempt: int, worker_id: str)`. Frozen dataclass.
  - `AwaitingExternal(external_id: str, deadline: datetime)`.
  - `HandlerResult = dict[str, Any] | AwaitingExternal | None`. `None` means the handler wrote a final status itself.
  - `JobHandler = Callable[[JobContext], Awaitable[HandlerResult]]`.
  - `JobSpec(job_type, queue: AIJobQueue, handler, max_attempts: int = 3, timeout_s: int = 900)`.
  - `class NonRetryableJobError(Exception)`.
  - `register_job(spec)`: raises on a duplicate.
  - `get_job_spec(job_type: str | AIJobType) -> JobSpec | None`.
  - `registered_job_types() -> frozenset[AIJobType]`.
  - `load_default_handlers() -> None`: imports `app.services.tour_ai.handlers` when it exists. Idempotent.
  - `registry_override() -> contextmanager`: for tests.
- **`jobs.py`.** No function commits unless stated.
  - `retry_delay_s(attempts: int) -> float = min(JOB_RETRY_BASE_S · 2^(attempts−1), JOB_RETRY_MAX_S)`.
  - `async enqueue_job(db, *, user_id, job_type: AIJobType, tour_id=None, scene_id=None, payload=None, input_ref=None, charge: bool = True, run_after=None) -> AIJob`. Queue and `max_attempts` come from `get_job_spec`. Default: `cpu`, 3. The function commits and refreshes. Task 4 adds the credit reserve here, before the commit.
  - `async claim_next_job(db, *, queues: Sequence[AIJobQueue], worker_id: str, lease_s: int) -> AIJob | None`:
    - selects `status='pending' AND queue = ANY(:queues) AND run_after <= now()`, `ORDER BY run_after, created_at`, `LIMIT 1 FOR UPDATE SKIP LOCKED`;
    - sets `status=processing`, `attempts += 1`, `locked_by`, `lease_until = now()+lease`, `heartbeat_at`, and `started_at` when it is null;
    - commits.
  - `async heartbeat_job(db, job_id, worker_id, *, lease_s, progress: int|None = None) -> bool`. Returns False when the row is not `processing` with `locked_by == worker_id`. Commits.
  - `async complete_job(db, job_id, worker_id, result: dict|None) -> AIJob`. Validates with `validate_ai_result` and commits.
  - `async fail_job(db, job_id, worker_id, error_message, *, retryable: bool) -> AIJob`:
    - when retryable and `attempts < max_attempts`: `status=pending`, `run_after = now()+retry_delay_s(attempts)`, clear the lease;
    - otherwise: `failed`, `completed_at`, then `_on_job_terminal`;
    - commits.
  - `async release_job(db, job_id, worker_id) -> None`. For shutdown: `pending`, `attempts −= 1`, `run_after = now()`.
  - `async mark_awaiting_external(db, job_id, worker_id, *, external_id, deadline) -> None`. Status stays `processing`. Sets `external_id`, `lease_until = deadline`, `locked_by = NULL`.
  - `async recover_expired_leases(db, *, now=None) -> int`. It covers two kinds of row:
    - `processing` rows with `lease_until < now` and `external_id IS NULL`;
    - legacy `processing` rows with `lease_until IS NULL` and `updated_at < now − JOB_STALE_PROCESSING_S`.
    - Each row goes through the `fail_job(retryable=True)` path with the message `"lease expired"`. A row whose payload is NULL and whose type has no spec fails with no retry.
  - `async _on_job_terminal(db, job) -> None`. A no-op hook. Task 4 adds the refund. `update_job_status` (final `failed`/`cancelled`), `fail_job`, `cancel_ai_job` and recovery all call it.
- **`app/worker/env.py`.**
  - `WORKER_FORCED_ENV = {"SERVERLESS_ENABLED": "true", "AUTO_BLOG_ENABLED": "false", "ENABLE_NOTIF_SCHEDULER": "false", "VECTOR_SYNC_ENABLED": "false", "DATA_HUB_ENABLED": "false"}`.
  - Read `_register_scheduler_jobs` in `app/infrastructure/lifespan.py` and add any other scheduler flag that it uses.
  - `apply_worker_env(environ=os.environ) -> None` sets these values. It overrides; it does not use `setdefault`.
- **`app/worker/runner.py`.**
  - `Worker(*, worker_id, queues, concurrency, poll_interval_s, lease_s, heartbeat_s, recovery_interval_s, session_factory=None)`.
  - `async run_once() -> bool`: claims and runs at most one job. For tests.
  - `async run_forever(stop: asyncio.Event)`.
  - `async recover() -> int`.
  - `make_worker_id() -> str`: `host:pid:hex6`, at most 64 characters.
- **Run rules.**
  - Run the handler under `asyncio.wait_for(spec.timeout_s)`. Start a heartbeat task every `heartbeat_s`. When `heartbeat_job` returns False, cancel the handler task.
  - On `AIJobCancelledError`: stop quietly.
  - On `NonRetryableJobError`: `fail_job(retryable=False)`.
  - On a timeout or another exception: `fail_job(retryable=True)`.
  - On a dict result: `complete_job`. On `AwaitingExternal`: `mark_awaiting_external`.
  - On `None` while the row is still `processing`: `fail_job(retryable=False, "handler ended without a final status")`.
  - On SIGTERM: stop claiming, wait `WORKER_SHUTDOWN_GRACE_S`, then `release_job` the jobs that still run.
  - Run `recover()` at start and every `recovery_interval_s`.
  - The worker never builds `create_app()` or the lifespan.
- **`__main__.py`.** It calls `apply_worker_env()` before any `app.core.config` import. It then initialises logging and Sentry, calls `load_default_handlers()`, and runs the worker. `session_factory=None` means `get_bg_session_factory()`.
- **`railway.worker.toml`.**
  - `startCommand = "python -m app.worker"`, `restartPolicyType = "ALWAYS"`, no `healthcheckPath`, no `preDeployCommand`.
  - env: the forced flags, `DB_POOL_SIZE=2`, `DB_MAX_OVERFLOW=1`, `DB_BG_POOL_SIZE=1`, `DB_BG_MAX_OVERFLOW=0`, `DB_REPLICA_COUNT=1`, `DB_RESERVED_CLIENT_SLOTS=12`.
  - In `railway.toml`, the API gets `DB_RESERVED_CLIENT_SLOTS = "4"`.

- [ ] **Step 1: Write the failing tests.**
  - `test_claim_marks_processing_and_sets_lease`.
  - `test_concurrent_claims_never_share_a_job`: two sessions, 5 jobs, ten parallel claims. Every job is claimed once.
  - `test_claim_respects_run_after_and_queue`.
  - `test_heartbeat_extends_lease_and_detects_cancel`.
  - `test_expired_lease_is_retried_then_failed`: `max_attempts=2`. The first expiry gives `pending` and a later `run_after`. The second gives `failed`.
  - `test_legacy_processing_row_without_lease_is_recovered`.
  - `test_release_job_restores_attempt`.
  - Worker tests use `registry_override`:
    - `test_worker_completes_dict_result`;
    - `test_worker_retries_on_exception`;
    - `test_worker_non_retryable`;
    - `test_worker_timeout_fails_retryable`;
    - `test_worker_stops_quietly_on_cancel`;
    - `test_worker_awaiting_external`.
  - `test_worker_env_turns_schedulers_off`: after `apply_worker_env`, a fresh `Settings()` has the flags off. Importing `app.worker.runner` does not import `app.factory`. The scheduler from `get_scheduler()` is not running.
  - `test_railway_worker_config`: parse with `tomllib`. Check the start command, that there is no health check and no pre-deploy command, and that `12×DB_REPLICA_COUNT + 4 ≤ DB_POOLER_CLIENT_BUDGET`. Check that each file's `DB_RESERVED_CLIENT_SLOTS` equals the other service's client total.
  - `test_reserved_slots_count_toward_budget`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.** `tests tests/integration/tour_queue tests/unit/worker tests/unit/app/test_railway_worker_config.py tests/unit/core/test_database_pooler_config.py tests/unit/services/test_tour_ai_job_cancel.py`, then `lint`, `types`.
- [ ] **Step 5: Commit.** `feat(tour-jobs): add durable job queue, handler registry and worker process`.

### Task 3: Move every background caller onto the queue; poll the job row for `/ws/jobs`

**Files:**
- Create: `app/services/tour_ai/handlers.py`. It registers a `JobSpec` (queue `cpu`) for each of the 11 existing job types: `analyze_scene`, `analyze_scenes`, `generate_description`, `generate_descriptions`, `generate_tour`, `optimize_tour`, `spatial_connect`, `analyze_floor_plan`, `suggest_hotspots`, `suggest_tour_hotspots` and `panorama_stitch`. Register it in `docs/repo-contract.json`.
- Modify:
  - `app/services/tour_ai/background.py`, `stitch.py`, `scene_analysis.py`, `hotspot_suggestions.py`: replace every `create_ai_job(...)` + `_track_background_task(_run_with_semaphore(_run_x(job.id, …)))` pair with `enqueue_job(db, user_id=…, job_type=…, tour_id=…, scene_id=…, payload={…})`.
  - `app/services/tour_ai/helpers.py`: delete `_track_background_task`. Delete `_run_with_semaphore`, `_AI_TASK_SEMAPHORE` and `_BACKGROUND_TASKS` when nothing uses them.
  - `app/services/tour_ai/__init__.py`: the exports.
  - `app/services/tour_ai/jobs.py`: `update_job_status` no longer calls `ws_manager.send_job_update`. It keeps `broadcast_job_completion` and `broadcast_job_error` for `/ws/user`. These reach only sockets in the same process (documented limitation).
  - `app/api/api_v1/endpoints/websocket.py`: polling.
- Test (rewrite):
  - `tests/api/test_scene_stitch_endpoint.py`, `tests/api/test_ai_spatial_connect_api.py`, `tests/unit/services/test_tour_round2_services.py`: assert an enqueued row with the payload, not a patched `_track_background_task`;
  - `tests/unit/services/test_tour_ai_job_cancel.py`: replace `test_background_runner_stops_quietly…` with a worker-level test;
  - `tests/unit/core/test_websocket_channels.py`.
- Test (new): `tests/unit/services/tour_ai/test_job_handlers.py`, `tests/unit/core/test_websocket_job_polling.py`.

**Interfaces:**
- **Payload rule.** `payload` is the keyword arguments of the existing `_run_x` function except `job_id`, as JSON. The handler is `lambda ctx: _run_x(ctx.job_id, **ctx.payload)` and returns `None`.
- **WebSocket.** In `websocket.py`: `JOB_POLL_INTERVAL_S = 1.0`. `websocket_job_updates` sends the snapshot and then runs `_serve_job(websocket, job_id, user_id)`:
  - wait on `receive()` with timeout `JOB_POLL_INTERVAL_S`; answer `ping` with `pong`;
  - on each timeout, read the row with `tour_ai.get_ai_job` in a new `AsyncSessionLocal()`;
  - send `job_frame` only when `(status, progress, error_message, result)` changed;
  - send a heartbeat after 30 s of no frames;
  - stop polling after a terminal frame, but keep answering pings until the client closes;
  - close with 4004 if the job disappears.
  - Remove `manager.connect_job` and `job_snapshot_section` use from this route.
- [ ] **Step 1: Write the failing tests.**
  - `test_every_job_type_has_a_handler`: `registered_job_types()` ⊇ the 11 types.
  - `test_no_in_process_background_tasks`: AST-scan `app/services/tour_ai/*.py`. There is no `_track_background_task` and no `asyncio.create_task`.
  - `test_generate_tour_enqueues_payload`.
  - `test_stitch_endpoint_enqueues_payload` (202, row `pending`, payload has `frame_urls`).
  - `test_handler_calls_runner_with_payload`: patch `_run_tour_generation` and run `Worker.run_once` on a committed job.
  - `test_ws_pushes_changes_from_another_session`: `get_ai_job` returns processing/10, then processing/10, then processing/60, then completed. Patch the interval to 0.01. Expect exactly 3 frames in order.
  - `test_ws_stops_polling_after_terminal`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.** `tests tests/unit/services/tour_ai tests/unit/services/test_tour_stitch.py tests/unit/services/test_tour_ai_completion.py tests/unit/services/test_tour_round2_services.py tests/unit/services/test_tour_ai_job_cancel.py tests/api/test_scene_stitch_endpoint.py tests/api/test_ai_spatial_connect_api.py tests/api/test_ai_tour_upload.py tests/unit/core/test_websocket_channels.py tests/unit/core/test_websocket_job_polling.py tests/unit/core/test_pr47_review_fixes.py`, then `lint`, `types`.
- [ ] **Step 5: Commit.** `refactor(tour-ai): run tour AI jobs on the queue; poll job rows for websocket progress`.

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

- [ ] **Step 1: Write the failing tests.**
  - `test_role_defaults` covers agent, admin and user.
  - `test_monthly_grant_inserted_once` covers two reads.
  - `test_reserve_debits_and_sets_cost`.
  - `test_quota_exceeded_envelope`: 402, the code and every details key.
  - `test_parallel_reserves_respect_balance`: balance 10, cost 10, two parallel `enqueue_job` calls. Exactly one row is left.
  - `test_final_failure_refunds_once`: `fail_job(retryable=False)` twice gives one refund row.
  - `test_retry_does_not_refund`.
  - `test_cancel_refunds`.
  - `test_refund_uses_reserve_period` (freezegun across a month change).
  - `test_admin_grant_overrides_role`.
  - `test_get_credits_endpoint`.
  - `test_every_tour_ai_route_has_ai_limit`: walk `ai.router` and `scenes.router` POST routes that create jobs. Each has an `AILimit` in its dependant.
  - `test_burst_limit_returns_429` (11th analyze call).
  - `test_generate_checks_quota_before_upload`: `upload_batch` is not called when the user cannot afford the job.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.** `tests tests/integration/tour_queue tests/unit/services/test_tour_credits_costs.py tests/api/test_tour_ai_limits_and_credits.py tests/contract/test_error_envelope.py`, then `lint`, `types`. Update the path baseline; regenerate `docs/openapi.json`.
- [ ] **Step 5: Commit.** `feat(tour-credits): reserve and refund credits per job; add burst limits and balance endpoint`.

### Task 5: R2 storage module, presigned uploads and tour purge (DPDP)

**Files:**
- Modify: `pyproject.toml` and `uv.lock` (add `boto3`; check its current version on PyPI first). `app/core/config.py`: R2 settings. Add `R2_SECRET_ACCESS_KEY` and `R2_ACCESS_KEY_ID` to `SECRET_FIELD_NAMES`.
- Create: `app/services/r2/__init__.py`, `service.py`, `memory.py`, `keys.py`; `app/services/tour_media/__init__.py`, `purge.py`; `app/schemas/tour_uploads.py`; `app/api/api_v1/endpoints/tour_uploads.py` (router mounted at `/tours` in `api.py`).
- Modify:
  - `app/services/cloudinary/service.py`: `delete_by_prefix(prefix: str) -> int`, over resource types image, video and raw and delivery types upload and authenticated, through `api.delete_resources_by_prefix`, then `api.delete_folder`. A missing folder is not an error.
  - `app/services/tour/tours.py`: `create_tour` sets `storage_prefix`. `delete_tour` enqueues `tour_media_purge` (`charge=False`).
  - `app/services/tour_ai/handlers.py`: register `tour_media_purge`.
  - `app/schemas/tour.py`: `TourMediaPurgeResult` in `AI_RESULT_MODELS`.
- Test: `tests/unit/services/r2/test_keys.py`, `tests/unit/services/r2/test_memory_store.py`, `tests/integration/r2/test_s3_object_store.py` (moto), `tests/api/test_tour_uploads.py`, `tests/unit/services/tour_media/test_purge.py`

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
  - `async ensure_tour_storage_prefix(db, tour) -> str`: `UPDATE … WHERE storage_prefix IS NULL`, then re-read; no commit;
  - `upload_key(prefix, kind, upload_id, ext)`;
  - `job_key(prefix, job_id, name)`;
  - `scene_public_base(prefix, scene_id, rev)`;
  - `world_key(prefix, world_id, name)`;
  - `parse_tour_key(key) -> (prefix, folder)`.
- **Routes** (owner of the tour; a foreign tour gives 404):
  - `POST /api/v1/tours/{tour_id}/uploads`. Body `TourUploadCreate {kind: TourUploadKind, filename (1..255), content_type, size_bytes > 0}`. Returns 201 `TourUploadTicket {key, kind, multipart: bool, method: "PUT", url|None, headers, multipart_upload_id|None, part_size|None, parts: [{part_number, url}], expires_at}`.
    - A file of at most 100 MiB gets a single PUT, signed with Content-Type and Content-Length.
    - A larger file gets multipart with 64 MiB parts; all part URLs are issued now.
    - Size and type limits per kind:

      | Kind | Max size | Content types |
      |---|---|---|
      | `pano_original` | 200 MiB | jpeg, png, webp, heic |
      | `video` | 4 GiB | mp4, quicktime |
      | `capture_log` | 500 MiB | zip |
      | `floor_plan` | 50 MiB | image/*, pdf |
      | `roomplan` | 200 MiB | json, usdz |

      Out of limits gives 422 `UPLOAD_LIMIT_EXCEEDED` or `UPLOAD_TYPE_NOT_ALLOWED`.
  - `POST /api/v1/tours/{tour_id}/uploads/complete`. Body `TourUploadComplete {key, multipart_upload_id|None, parts: [{part_number, etag}]|None}`. The client reads the `ETag` header of each part PUT (the private bucket CORS exposes it). Returns `TourUploadResult {key, kind, size_bytes, content_type}`. The key must sit under this tour's prefix, otherwise 404 `UPLOAD_NOT_FOUND`. A missing object gives 409 `UPLOAD_NOT_IN_STORAGE`. An object over the kind limit is deleted and gives 422.
  - `POST /api/v1/tours/{tour_id}/uploads/abort`. Body `TourUploadAbort {key, multipart_upload_id}`. Aborts the multipart upload and deletes the object if it exists. Returns 204.
- **`purge.py`.** `async purge_tour_media(ctx) -> dict`. Payload `{tour_id, storage_prefix|None}`.
  - **Still deleted.** When the tour row has `deleted_at IS NULL` (no restore path exists today, but one may come), skip with `skipped_reason="tour_not_deleted"`.
  - **Guard.** When a live tour (`deleted_at IS NULL`, `id ≠ tour_id`) has a scene whose `image_url`, `thumbnail_url`, `vr_url` or `assets::text` contains `t/{prefix}/` or `/tours/{tour_id}/`, skip that store and set `skipped_reason="referenced_by_live_tour"`.
  - Then delete the R2 prefix in both buckets and run Cloudinary `delete_by_prefix("360ghar/tours/{tour_id}/")`.
  - **Cascade re-check.** Before it deletes, the handler reads this tour's scene URLs and collects the other tour ids and prefixes that they point at (`/tours/{other_id}/`, `t/{other_prefix}/`). After it deletes, it enqueues `tour_media_purge` for each of those tours that is soft-deleted. This closes the gap where the original tour is deleted first (its purge is skipped because a duplicate uses its media) and the duplicate is deleted later.
  - Returns `TourMediaPurgeResult {tour_id, r2_private_deleted, r2_public_deleted, cloudinary_deleted, skipped_reason|None}`.
  - When R2 is not configured and the prefix is set, raise a retryable error.
  - Files outside the tour folder (wizard uploads in `uploads/{user_id}`, media library rows) are not purged. This is an open item.
- **Bucket CORS** goes into `docs/tours-v2.md` in Task 10. Private bucket: PUT, GET, HEAD from `https://tours.360ghar.com` and the dev origins; expose `ETag`. Public bucket: GET, HEAD from `*`.

- [ ] **Step 1: Write the failing tests.**
  - `test_purge_cascades_to_deleted_source_tour`: delete the original, then the duplicate. Both media sets are gone at the end.
  - `test_purge_skips_live_tour`.
  - `test_prefix_is_24_hex_and_set_once`.
  - `test_upload_single_vs_multipart_threshold`.
  - `test_upload_rejects_kind_type_and_size`.
  - `test_complete_rejects_foreign_prefix`.
  - `test_foreign_tour_404`.
  - `test_r2_not_configured_503`.
  - moto: `test_presigned_put_then_head`, `test_multipart_two_parts` (5 MiB + 1 KiB), `test_presigned_get`, `test_delete_prefix_only_under_prefix`.
  - `test_delete_tour_enqueues_purge`.
  - `test_purge_deletes_both_buckets_and_cloudinary` (in-memory store and a mocked Cloudinary).
  - `test_purge_skips_when_duplicate_references_prefix`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.**
  - `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 … tests tests/unit/services/r2 tests/integration/r2 tests/api/test_tour_uploads.py tests/unit/services/tour_media tests/unit/services/test_tour_round2_services.py`, then `lint`, `types`.
  - Check that the moto tests passed and did not skip (`-rs`).
  - Update the baseline; regenerate OpenAPI.
- [ ] **Step 5: Commit.** `feat(r2): add R2 storage, presigned tour uploads and tour media purge`.

### Task 6: Full-resolution panorama derive (`pano_derive`) and the 2048 px fix

**Files:**
- Create: `app/services/tour_media/tiles.py` (pure compute), `app/services/tour_media/derive.py` (job handler). Register both.
- Modify:
  - `app/services/storage/processing.py`: extract `derive_cloudinary_variants(cloudinary, *, image: PIL.Image.Image, tour_id, scene_id, file_id) -> dict` with keys `web_url`, `web_width`, `web_height`, `thumbnail_url`. `upload_scene_image` keeps its signature and behaviour and calls the new function.
  - `app/services/storage/service.py`:
    - `PANORAMA_MAX_DIMENSION = 4096`;
    - `OPTIMIZE_SETTINGS` gets `SCENE_ORIGINAL`, `SCENE_WEB` and `TOUR_ORIGINAL` at `(4096, 85)`;
    - `upload_with_path`: an image with `|w/h − 2| ≤ 0.02` uses `max(folder bound, 4096)`. This covers `GENERIC_UPLOAD` from the AI wizard.
  - `app/api/api_v1/endpoints/tours.py`: `POST /{tour_id}/scenes/from-upload`.
  - `app/services/tour/tours.py`: `public_tour_view` drops scenes whose `image_url` is `""`.
  - `app/schemas/tour.py`: `SceneFromUpload`, `SceneDeriveResponse {scene: Scene, job: AIJobBase}`, `PanoDeriveResult` in `AI_RESULT_MODELS`.
  - `handlers.py`: register `pano_derive` (cpu, `max_attempts` 3, `timeout_s` 1800).
- Test: `tests/unit/services/tour_media/test_tiles.py`, `tests/unit/services/tour_media/test_pano_derive.py`, `tests/unit/services/storage/test_panorama_bound.py`, `tests/api/test_scene_from_upload.py`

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
- **Route.** `POST /api/v1/tours/{tour_id}/scenes/from-upload` (owner, `ai_limit("tours-media:derive", per_minute=30)`). Body `SceneFromUpload {original_key, title?, description?, provenance?, capture_meta?, position_m?, heading_deg?, floor_index?, room_key?}`.
  - The key must be under this tour's `originals/` and exist (HEAD). Otherwise 404 or 409.
  - The route creates the scene with `image_url=""`, `is_processed=false`, last `order_index`, and `provenance` from the body (default `camera_360`).
  - It enqueues `pano_derive` and returns 202 `SceneDeriveResponse`.
- Existing scenes keep their URLs. `pano_derive` writes only the scene named in its payload.

- [ ] **Step 1: Write the failing tests.**
  - `test_plan_levels`: 1500 gives []; 6000 gives [2048, 4096]; 8192 gives three levels; 16384 gives four. cols and rows are powers of two and `rows = cols/2`.
  - `test_tile_count_and_size`: every tile is 512×512.
  - `test_vr_texture_caps_at_8192`.
  - `test_pano_derive_writes_scene_assets`: in-memory store, mocked Cloudinary, a 4096×2048 synthetic panorama.
  - `test_pano_derive_rejects_non_equirect` (non-retryable).
  - `test_panorama_upload_not_cut_to_2048`: a 6000×3000 file in `GENERIC_UPLOAD` gives 4096×2048. A 4000×3000 file gives long side 2048.
  - `test_from_upload_creates_pending_scene_and_job`.
  - `test_public_view_hides_unprocessed_scene`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.** `tests tests/unit/services/tour_media tests/unit/services/storage tests/api/test_scene_from_upload.py tests/unit/services/test_storage_service.py tests/unit/services/test_storage_contract.py tests/api/test_ai_tour_upload.py tests/api/test_upload_endpoints.py`, then `lint`, `types`. Baseline; OpenAPI.
- [ ] **Step 5: Commit.** `feat(tour-media): derive web, VR and tiled panorama assets from R2 originals`.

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
  - `handlers.py`: register the 8 GPU types, queue `gpu`, `max_attempts` 2;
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
  - `LocalFakeGpuBackend`: records `submitted: list[GpuJobRequest]`; `set_status(external_id, status)`.
  - `ModalHttpGpuBackend`: `POST {base}/submit`, `GET {base}/status/{id}`, `POST {base}/cancel/{id}`. Uses `get_general_client()` and Modal proxy-auth headers. Live is NOT-RUN.
  - `get_gpu_backend()` raises `GpuNotConfiguredError` (503 `GPU_NOT_CONFIGURED`). `set_gpu_backend()` is for tests.
  - `sign_body(secret, body: bytes, *, timestamp: int) -> str` and `verify_signature(secret, body, header, *, now: int, tolerance_s=300) -> bool`.
  - `check_gpu_limits(job_type, params, input_sizes) -> None`. It raises 422 `GPU_LIMIT_EXCEEDED` with details `{limit, value}`. Rules: `video_duration_s ≤ 600` and every input ≤ 4 GiB for the video types; `len(plan.rooms) ≤ 15` for the floorplan types.
  - `async build_gpu_request(db, job) -> GpuJobRequest`. Payload `{inputs: [{name, key}], outputs: [{name, content_type}], params}`. Inputs get signed GETs, outputs get signed PUTs to `job_key`, both valid for timeout + 1 h.
  - `async dispatch_gpu_job(ctx) -> AwaitingExternal`: the deadline is `now + GPU_JOB_TIMEOUT_S + 300 s`.
  - `async apply_gpu_event(db, event) -> tuple[AIJob, bool]`:
    - Idempotent. A terminal job ignores the event and returns `applied=False`.
    - `progress` updates the progress.
    - `completed` stores `gpu_seconds` and `gpu_cost_usd`, runs `GPU_COMPLETION_HOOKS[job_type]` (empty now), then `complete`.
    - `failed` maps to `fail_job(retryable=error.retryable)`.
  - `async sweep_gpu_jobs(db, backend, *, now) -> int`. Handles `processing` gpu rows past `lease_until`: poll, and either apply the event or cancel and fail with `"GPU timeout"`.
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
  - `runner.post_event(event, url, secret, *, client)`.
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

- [ ] **Step 1: Write the failing tests.**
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
    - `test_not_implemented_failure_refunds`;
    - `test_atlas_not_configured`;
    - `test_self_hosted_creates_world_and_gpu_job`.
  - Worker:
    - `test_every_slot_returns_not_implemented`;
    - `test_runner_limits`;
    - `test_signing_vector`;
    - `test_post_event_signs_body` (httpx `MockTransport`);
    - `test_modal_app_parses`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.**
  - `tests tests/unit/services/compute tests/unit/services/tour_ai/test_world_providers.py tests/api/test_gpu_webhook.py tests/contract/test_openapi_contract.py`, then `lint`, `types`.
  - `cd workers/gpu && uv run --python 3.13 python -m pytest -q && uv run ruff check src tests`.
  - Optional: `docker build -t tours360-gpu:local workers/gpu`. If you do not run it, report it as NOT-RUN.
  - Update the baseline; regenerate OpenAPI.
- [ ] **Step 5: Commit.** `feat(gpu): add GPU worker contract, adapter, signed webhook and world providers`.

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
  - `app/api/api_v1/endpoints/public.py` `_get_public_tour` and `app/api/share.py`: 404 when `moderation_status` is `flagged` or `rejected`.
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

- [ ] **Step 1: Write the failing tests.**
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
  - `test_moderation_reject_requires_note`.
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.** `tests tests/api/test_tour_worlds.py tests/api/test_plan_models.py tests/api/test_tours_admin.py tests/api/test_public_tour_moderation.py`, the existing `tests/api/test_tour*` and `tests/unit/services/test_tour*`, then `lint`, `types`. Baseline; OpenAPI.
- [ ] **Step 5: Commit.** `feat(tours-v2): add tour worlds, plan models, moderation and tours admin API`.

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

- [ ] **Step 1: Write the failing tests.**
  - `test_tours_app_defaults`: bundle id and package `app.agentpilot.tours360`, scheme `tours360`.
  - `test_tours_app_reads_settings`: `build_tours_app(Settings(DEEPLINK_TOURS_IOS_BUNDLE_ID="x.y", …))`.
  - `test_tours_create_path_resolves`: `/tours/create/new` and `/tours/create/42`.
  - `test_tours_scheme_url`: `tours360://create/42`.
  - `test_aasa_has_tours_create_glob`: `/tours/create/*` under `TEAMID.app.agentpilot.tours360`.
  - `test_assetlinks_has_tours_package`: empty fingerprints by default.
  - `test_fallback_page_tours_hides_store_button_and_uses_web_template`.
  - `test_wellknown_aasa` counts 5.
  - `test_no_live_splat_lab_mentions`: every `.wiki` line that mentions "Splat Lab" also says "Removed".
- [ ] **Step 2: Run.** Expect FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the gates.** `tests tests/unit/test_deeplinks.py tests/unit/app/test_mcp_lifespan.py tests/contract/test_postman_docs.py`, then `lint`, `types`.
- [ ] **Step 5: Commit.** `feat(deeplinks): add tours app create link; mark Splat Lab as removed in wiki`.

### Task 10: Docs, OpenAPI, repo contract and full lane gates

**Files:**
- Create: `docs/tours-v2.md`. It covers:
  - the queue: states, lease, heartbeat, retry and backoff, recovery, cancel, and the handler registry;
  - the worker service: start command, forced env, DB pool sum across services, and the Railway Config-as-Code deprecation (read until 2027-01-01) with the IaC migration as an open item;
  - the GPU contract and signing;
  - the R2 layout and CORS JSON for both buckets;
  - the tiles layout and PSV mapping;
  - quotas: tiers, grants, costs, the 402 envelope;
  - schema v2 and the publish rule;
  - the `/ws/user` cross-process limitation;
  - the DPDP purge scope and its limits.
- Modify:
  - `docs/repo-contract.json`: `required_docs` += `docs/tours-v2.md`; check `top_level_paths`;
  - `docs/architecture-contract.md`: runtime surfaces (worker, GPU worker); DB connection budget across services; approved extension points (job registry, `GpuBackend`, `ObjectStore`, `WorldProvider`);
  - `docs/testing-contract.md`: `committed_session_factory`, moto, workers/gpu tests;
  - `AGENTS.md`: key files rows, the new entities and enums, `python -m app.worker`, the GPU worker folder. Keep it short;
  - `.env.example`: every new env var with a placeholder;
  - `docs/openapi.json`.

- [ ] **Step 1: Write the docs.**
- [ ] **Step 2: Run** `uv run python scripts/generate_openapi.py`, then `git diff --exit-code docs/openapi.json` after the commit. Run `uv run python scripts/validate_docs_contracts.py`.
- [ ] **Step 3: Run the full lane gates.**
  - `TOURS_S3_TEST_ENDPOINT=http://127.0.0.1:59000 GATES_DB=test_db_lane DRIFT_DB=drift_db_lane /private/tmp/claude-501/s/346214801122/scratchpad/bin/backend_gates.sh all`.
  - `CONTRACT_DRIFT_DATABASE_URL=postgresql://test_user:test_password@localhost:55432/drift_db_lane uv run python -m pytest -q tests/contract`.
  - `cd workers/gpu && uv run --python 3.13 python -m pytest -q`.
  - Record the pass and fail counts. Fix every failure that this lane caused. If a failure is in code that this lane did not touch, report it with its output and the reason. Do not hide it.
- [ ] **Step 4: Commit.** `docs(tours-v2): document queue, worker, GPU contract, R2, tiles, credits and schema v2`.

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
2. **GPU image on a real GPU** (CUDA runtime). The local `docker build` of `workers/gpu` is optional. If it is skipped, report it.
3. **Real Cloudflare R2:** presigned PUT and multipart against R2, the bucket CORS rules (`wrangler r2 bucket cors put`), and the custom domain `media.360ghar.com`. There are no R2 buckets or keys. Moto covers the S3 API only.
4. **Live Cloudinary upload and delete** (derive variants, `delete_by_prefix`). Tests mock the SDK.
5. **Railway:**
   - creating the worker service, its deploy, and its Config File path setting. Until it runs, queued tour AI jobs stay `pending` (see the deploy order in the open items);
   - the pooler budget under production load;
   - the migration of both services from deprecated Config-as-Code to Infrastructure-as-Code (`railway config migrate`). It needs project access, and deploys are prohibited.
6. **Hosted Supabase migrations** (`scripts/run_supabase_migrations.py` against dev or prod). The brief prohibits them. The migrations run only on the local `drift_db_lane` and `test_db_lane`.
7. **Deep-link checks on devices:** AASA and assetlinks served on `https://api.360ghar.com` with the real Apple team ID and the tours app signing fingerprint, and Universal or App Link verification on iOS and Android. They need production config and devices.
8. **Live Agnes calls** in the moved handlers. Tests mock the provider.
9. **Browser rendering of the generated tiles** with PSV `EquirectangularTilesAdapter`. That is web lane (WS3) work.

## Open items for the user

- **Deploy order.** After Task 3, the API only enqueues tour AI jobs. No job runs until the worker service exists. Create and deploy the Railway worker service (`railway.worker.toml`, `python -m app.worker`) before or together with the API deploy that contains Task 3. Creating that service is NOT-RUN here.

- The credit numbers and tier grants are provisional and need your decision before launch.
- Account deletion (`delete_user_account`) does not purge the user's tour media yet. Neither do wizard uploads in `uploads/{user_id}`.
- `/ws/user` job-completion frames reach only sockets in the process that finished the job. Clients use `/ws/jobs/{id}` or `GET /ai/jobs/{id}`. Redis pub/sub can fix this when Redis is live.
- Railway Config-as-Code stops being read on 2027-01-01. Both services must move to Infrastructure-as-Code before that date.
