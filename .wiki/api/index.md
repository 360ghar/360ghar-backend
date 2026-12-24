# API

360Ghar exposes a single REST surface at `/api/v1/*` plus two MCP servers at `/mcp` and `/mcp-admin`. This page maps the REST route groups. For the MCP surface, see [features/mcp-servers.md](../features/mcp-servers.md). For auth, see [authentication.md](authentication.md).

Active contributors: Saksham, Ravi

## Router composition

All REST routers are mounted by `app/api/api_v1/api.py` onto a single `APIRouter` named `api_router`, which the app factory mounts at `/api/v1`. The file imports 56 endpoint modules (the deep-link fallback pages in `app/api/deeplinks.py` are mounted at the root, not under `/api/v1`) and calls `include_router` 58 times, with explicit `prefix` and `tags`. Tags drive the OpenAPI grouping in Swagger UI at `/api/v1/docs`. The authoritative full OpenAPI spec is committed at `docs/openapi.json` (regenerate with `uv run python scripts/generate_openapi.py`); a curated flatmates-only subset lives at `docs/flatmates-openapi.yaml`.

## Route groups

| Prefix | Tag | Module | Notes |
|---|---|---|---|
| `/auth` | auth | `app/api/api_v1/endpoints/auth.py` | Account deletion, config. No login/refresh/logout - clients use Supabase SDK. |
| `/users` | users | `users.py` | Profile, preferences, account. |
| `/customers` | customers | `customer.py` | Signed-in event ingestion, admin-only customer directory, activity, reporting, CRM and audit. |
| `/operations` | operations | `operations.py` | Staff views and audited actions. Agent scope is derived from the authenticated account. |
| `/properties/locality-inventory` | properties | `properties.py` | GET returns anonymous cursor pages of locality cards, including address matching and creation time, newest first. |
| `/properties/landing-counts` | properties | `properties.py` | GET with a required city returns public counts by purpose and type for that city and all cities. Missing groups count as zero. |
| `/properties` | properties | `properties.py` | Marketplace listings, search, recommendations. `GET /api/v1/properties/cards` returns a compact `CursorPage[PropertyCard]` for listing cards and maps. It omits contact details and linked-tour metadata. `CursorPage` with filter-bound cursors. `owner_contact` and `listing_preferences` are masked per viewer. `POST` returns 201, `DELETE` returns 204. |
| `/visits` | visits | `visits.py` | Property tours and flatmate meetings. |
| `/bookings` | bookings | `bookings.py` | 360 Stays short-stay reservations. |
| `/swipes` | swipes | `swipes.py` | Tinder-like property and user interactions. |
| `/leads` | leads | `leads.py` | Public callback requests (`POST /leads`). Returns 201 with `{id}`. No sign-in needed. Rate limited per IP and per phone number. Admin reads the stored requests with `GET /leads` (CursorPage, newest first, no filters yet). |
| `/agents` | agents | `agents.py` | Agent directory, profiles, interactions. |
| `/amenities` | amenities | `amenities.py` | Amenity catalog. `CursorPage[Amenity]`. |
| `/upload` | upload | `upload.py` | Cloudinary media uploads. `folder_type` is a `StorageFolderType` enum on every upload route. Batch returns one result per file. Batch limits: 20 files (400 `BATCH_TOO_MANY_FILES`) and 200 MB total (413 `BATCH_TOO_LARGE`). Presign returns `signature`, `api_key`, `timestamp` and `public_id`. Image and video public_ids have no extension; raw files keep it. Documents are stored as Cloudinary `authenticated` assets. `/upload` and `/upload/batch` return 422 `FOLDER_TYPE_NOT_ALLOWED` for folder types that need a property or scene id; use `/upload/presigned` for them. |
| (none) | core | `core.py` | Misc: pages, FAQs, bug reports, app versions. |
| `/content` | content | `content.py` | Public generated content. `GET /content/{entity_type}/{slug}?locale=` serves `auto` and `approved` blocks with `s-maxage` cache headers. `GET /content/manifest` lists served rows (`truncated` is true past `limit`). While `HRERA_DATA_ENABLED=false`, locality content and manifest rows are hidden without affecting property content or stored blocks. |
| `/admin/content` | content-admin | `admin_content.py` | `POST /run` (header `X-Cron-Secret`, bounded batch, returns `next_after` and `done`), `GET /review` (admin, CursorPage, filters), `PATCH /{id}/status` (admin), `POST /market-digest` (header `X-Cron-Secret`, weekly Gurugram data digest saved through the blog service; disabled before queries/model calls unless HRERA is enabled). |
| `/blog` | blog | `blog.py` | Blog posts, categories, tags, SEO fields. |
| `/flatmates` | flatmates, flatmates-admin | `flatmates.py`, `flatmates_admin.py` | Two routers share the prefix. Admin handles moderation. `POST /flatmates/maintenance/pause-stale-listings` (header `X-Cron-Secret`) auto-pauses listings older than `STALE_LISTING_PAUSE_DAYS` and returns `{paused}`; it runs nightly from `.github/workflows/flatmates-maintenance-nightly.yml`, not inline on read paths. |
| `/notifications` | notifications | `notifications.py` | Notification inbox (`GET /me`, read state per delivery), device tokens (`/devices/register`, `/devices/unregister`), admin typed and marketing sends. Topic sends return 409. |
| (root) | oauth | `oauth/` | OAuth 2.1 endpoints for MCP. Mounted at root for MCP compatibility. |
| `/pm/dashboard` | pm-dashboard | `pm_dashboard.py` | PM owner/agent overview. |
| `/pm/properties` | pm-properties | `pm_properties.py` | Managed property CRUD. |
| `/pm/assignments` | pm-assignments | `pm_assignments.py` | Owner-to-RM assignments. |
| `/pm/applications`, `/pm/public` | pm-applications, pm-public | `pm_applications.py` | Rental applications. Public router for applicant-facing flows. |
| `/pm/tenants` | pm-tenants | `pm_tenants.py` | Tenant management. |
| `/pm/leases` | pm-leases | `pm_leases.py` | Lease lifecycle. |
| `/pm/rent` | pm-rent | `pm_rent.py` | Rent charges and payments. |
| `/pm/expenses` | pm-expenses | `pm_expenses.py` | Owner expenses. |
| `/pm/maintenance` | pm-maintenance | `pm_maintenance.py` | Maintenance requests and work orders. |
| `/pm/documents` | pm-documents | `pm_documents.py` | PM document storage. |
| `/pm/inspections` | pm-inspections | `pm_inspections.py` | Move-in/move-out checklists. |
| `/pm/reports` | pm-reports | `pm_reports.py` | PM financial and occupancy reports. |
| `/design-studio` | design-studio | `design_studio.py` | AI image generation (public, 10/min per IP). `POST /design-studio/stage` virtually stages a room photo: fixed room and style choices, a visible "Virtually staged" band, `staged: true`, 5/min per IP, body cap 7.2 MB. |
| `/vastu` | vastu | `vastu.py` | Vastu checker (public). |
| (root) | deeplinks | `app/api/deeplinks.py` | Public deep-link fallback pages and well-known files (no auth), mounted at the root. Apps: 360 Ghar, Estate, FlatMates, Stays and 360 Tours (`/tours/create/{propertyId}`, `new` when there is no property). See `docs/deep-linking.md`. The JSON link-generation API was removed. |
| `/tours` | tours | `tours.py` | Virtual tour CRUD. Includes `POST /tours/{tour_id}/generate-3d` (textured skybox mesh AIJob) and `POST /tours/{tour_id}/scenes/from-upload` (scene from an R2 original; queues `pano_derive`, 202). |
| `/tours` | tours | `tour_uploads.py` | Presigned R2 uploads of tour originals, video, capture logs, plans and capture frames: `POST /tours/{tour_id}/uploads`, `/uploads/complete`, `/uploads/abort` (owner). See `docs/tours-v2.md`. |
| `/tours` | tours | `tour_worlds.py` | 3D worlds (`/tours/{tour_id}/worlds`) and the metric plan model (`/tours/{tour_id}/plan-model`, `/plan-model/confirm`), owner only. Confirmation accepts `expected_updated_at` to reject stale reviews. |
| `/admin/tours` | tours-admin | `tours_admin.py` | Admin: tour jobs with timing and GPU cost, entitlements, credit adjustments, and the moderation queue. |
| `/scenes` | scenes | `scenes.py` | Tour scenes. Includes `POST /scenes/{scene_id}/stitch` (cloud panorama stitch AIJob). |
| `/hotspots` | hotspots | `hotspots.py` | Scene hotspots. |
| `/tours` | floor-plans | `floor_plans.py` | Floor plan CRUD. Includes `POST /tours/{tour_id}/floor-plans/generate`, which draws a schematic plan from the tour's analyzed rooms and doorway links (replaces the previous AI-estimated row). |
| `/dashboard` | dashboard | `dashboard.py` | Tour analytics dashboard. |
| `/public` | public-tours | `public.py` | Unauthenticated tour viewer. |
| `/ai` | ai | `listing_draft.py`, `legal_draft.py` | `POST /ai/listing-draft` (auth; 1 to 8 photos as Cloudinary URLs or base64, size, magic-byte and decode checks; title, description, room tags, flags; 3/min and 20/h per IP; body cap 36 MB; `legal-draft` body cap 32 KB). `POST /ai/legal-draft` (public; rent agreement or legal notice from fixed clauses, the model only rewords free text, fixed disclaimer on every response, 5/h per IP, fields never logged). |
| `/ai` | ai | `ai.py` | Tour AI processing endpoints. Includes `POST /ai/tours/{tour_id}/connect-spatial` (re-runs doorway linking on an existing tour) and `GET /ai/credits` (tour credit balance). Job routes reserve credits (402 `QUOTA_EXCEEDED`) and queue the job for the worker. |
| `/lab` | lab | `lab.py` (removed) | Removed 2026-08-08 (commit `d7f16cf`); routes no longer exist. History: the 3D Splat Lab ran Gaussian splatting pipeline jobs (create/start/upload/list). `POST /jobs/{id}/start` ran the Daytona sandbox pipeline (`lab_pipeline.py`) when `DAYTONA_API_KEY` was set, else the Modal GPU worker. |
| `/custom-domains` | custom-domains | `custom_domains.py` | Vanity domain DNS verification. |
| `/agent` | ai-agent | `agent_chat.py` | Pydantic AI agent chat (auth + public). Both take an optional closed-set `context` (property id or locality slug): the server loads the fact sheet, quotes owner text, caps the message at 500 characters; context calls on both `chat` and `chat-public` are 10/min and 40/day per IP. |
| `/properties` | properties | `nl_search.py` | `POST /properties/nl-search {q <= 300}` returns `{filters, explanation}` for `GET /properties` (schema read from its query params, unknown keys dropped, 24 h cache, 20/min per IP). |
| (root) | imagery | `imagery.py` | `GET /og/{kind}/{slug}` (property, locality, blog or post, city) 302 to a composed 1200x630 share card or the brand fallback; `POST /admin/imagery/run` (header `X-Cron-Secret`, bounded batch, 4-way concurrency, a provider 429 gives HTTP 429 with `Retry-After` when nothing was made, otherwise 200 with `retry_after` in the body). |
| `/data-hub` | data-hub | `data_hub/` | Bank auctions, RERA, circle rates, gazette, jamabandi, zoning, neighbourhood. Public neighbourhood scores require an available listing that passes public moderation. The four public RERA/builder routes return 503 before DB access while `HRERA_DATA_ENABLED=false`; manual HRERA triggers are rejected before import. |
| (root) | webhooks | `webhooks/` | Inbound integrations: `/webhooks/auth/...` and `POST /webhooks/gpu/events` (GPU job events, HMAC header `X-Tours-GPU-Signature`, no Bearer). |

## Health and docs

- `/health` - root-level health check (Railway healthcheck target)
- `/api/v1/health` - redirects to `/health`
- `/api/v1/docs` - Swagger UI
- `/api/v1/redoc` - ReDoc
- `/api/v1/openapi.yaml` - OpenAPI spec

## Flatmates compatibility endpoint

The `/flatmates` group now exposes a per-user compatibility endpoint at:

- `GET /flatmates/profiles/{user_id}/compatibility` — returns a `CompatibilityBreakdown` with per-dimension scores, summaries, and top-match chips.

The engine is implemented in `app/services/flatmates/compatibility.py` and is also used to populate `match_percentage` on `FlatmatesPeer` results and `compatibility_score` on `Property` detail/search/recommendation responses.

## Conventions

- Endpoints are thin controllers. They validate input via Pydantic schemas, enforce auth through dependencies, and delegate to `app/services/`.
- List endpoints return 3-tuples `(items, next_cursor, has_more)` for keyset cursor pagination (June 2026 refactor).
- Every non-2xx JSON response uses one envelope: `{"error": {"code", "message", "details"?}}`. Validation errors (422) list `details.fields` as `[{"field", "msg", "type"}]`. Build error bodies with `error_body` / `error_response` in `app/infrastructure/errors.py`.
- Every 422 body has `details.fields` (an empty list when no field applies), so clients read one shape.
- Unknown query keys return 422 `VALIDATION_ERROR` with `query.<name>` in `details.fields`. Accepted everywhere: `cursor`, `limit`, `include_total`.
- A cursor value of the wrong type, an id out of range, or a UTC offset of 16 hours or more returns 400 `INVALID_CURSOR`. The check runs inside `keyset_filter` and `read_keyset`, so every list is covered.
- `docs/openapi.json` is the wire contract. `app/infrastructure/openapi.py` adds the `ErrorEnvelope` and `ValidationErrorEnvelope` components, a `default` error response and a 422 on every operation, the `HTTPBearer` scheme with `security` per operation, and standard numeric bound keywords.
- `GET /agent/conversations/{id}/messages` (bare list) is removed. Use `GET /agent/conversations/{id}/messages/page`.
- A cursor is bound to the request filters. A cursor sent with other filters returns 422 `INVALID_CURSOR`.
- Streaming endpoints (SSE, AI agent chat) release the main DB session and use the background pool via `get_bg_db`.
- MCP routes (`/mcp`, `/mcp-admin`) are mounted outside `api_router` and bypass the request ID middleware for streaming tool calls.

## Capture and assembly v2

The session or tour owner signs in. See `docs/tours-v2.md` for errors and retry rules.

| Method | Path under `/api/v1` | Result |
|---|---|---|
| POST | `/capture-sessions` | 201. A new or existing draft with `tour_id`, `created_tour` and `capture_meta` |
| POST | `/capture-sessions/{id}/frames` | 201. Register a frame with one source, including a private `r2_key` |
| POST | `/capture-sessions/{id}/complete` | Stitch job IDs in `processing.items` and reasons in `processing.skipped` |
| POST | `/capture-sessions/{id}/cancel` | Cancel pending work and remove unused draft scenes |
| POST | `/scenes/{scene_id}/stitch` | 202. Calibrated v3 or legacy stitch job |
| POST | `/tours/{tour_id}/scenes/from-upload` | 202. Scene and image job |
| POST | `/tours/{tour_id}/scenes/from-uploads` | 202. Results for 1 to 50 uploads, including individual errors |
| POST | `/scenes/{scene_id}/preprocess` | 202. Process the saved original or return its active job. A change to the options during processing gives 409 `SCENES_PROCESSING`. |
| GET, PATCH | `/tours/{tour_id}/location` | Read or correct the map anchor and north |
| PUT | `/tours/{tour_id}/scene-positions` | Correct positions in metres |
| POST | `/tours/{tour_id}/scene-positions/confirm` | Confirm positions after review |
| POST | `/ai/tours/{tour_id}/assemble` | 202. A `generate_tour` job for assembly v2 |
| PUT | `/tours/{tour_id}/property` | Owner or admin can link or unlink a property |

## Phase 2 publication and revocation

Use PUT `/properties/{id}/featured-tour` to select a public tour. Owners manage `/tours/{id}/share-links`. Admins read `/admin/tours/{id}/preview` and `/admin/tours/credits/{user_id}/ledger`. All paths use the v1 prefix.

## Tour media release readiness

Owner tour list and detail responses include `media_release_ready`. A false value excludes the tour from gallery promotion. The Tours web client suppresses sharing in this case to avoid broken playback. This field does not authorize or revoke links. The public viewer checks media independently. The server defaults to false if readiness is unknown. Older servers may omit the field. The public response does not expose this flag.
