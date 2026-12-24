# Services layer

Active contributors: Saksham, Ravi

The services layer is where business logic lives. It is the largest layer in the codebase (50+ modules, including the largest file `app/services/user.py` at 951 lines) and the single home for rules shared by REST endpoints, MCP tools, and the AI agent. All services are async-first and inject `AsyncSession` via FastAPI dependencies, so database I/O never blocks the event loop.

The layer follows a service class pattern: each service takes an `AsyncSession` in its constructor and exposes async methods. Free functions are also common for stateless helpers (e.g. `get_user_by_phone`). Endpoints in `app/api/` are thin controllers that validate input, call a service method, and serialize the result.

## Directory layout

```
app/services/
├── core.py                         # CoreService (bugs, pages, app versions, FAQs)
├── user.py                         # User CRUD, account deletion, Supabase sync (951 lines)
├── property/                       # property/crud.py, search.py, recommendations.py, helpers.py, keyset.py
├── agent/                          # Agent service package
├── booking.py                      # 360 Stays bookings
├── visit.py                        # Property visit scheduling
├── swipe.py                        # Swipe interactions
├── lead.py                         # Public callback requests (leads)
├── visibility.py                   # Viewer identity and owner or counterparty contact masking
├── blog.py                         # Blog CRUD + SEO fields
├── blog_auto_publish.py            # Auto-publish pipeline
├── blog_auto_publish_scheduler.py  # Blog cron registration
├── blog_service/                   # Blog content generator
├── capture_stitch/                 # Tours v2: capture-log parsing, pose-seeded alignment, equirect composition
├── cloudinary/                     # Cloudinary media service
├── compute/                        # Tours v2: GPU job adapter (send jobs, apply GPU worker events)
├── content/                        # AI content engine: facts, prompts, validator, dedupe, runner
├── media/                          # Media helpers
├── core.py
├── custom_domain.py                # Custom domain DNS verification
├── data_hub/                       # Scrapers and provenance persistence
│   ├── developer_dossier.py        # Five-pillar developer score derivation
│   ├── market_pulse.py             # Daily per-city price and registration snapshot
│   ├── micro_market.py             # Micro-markets derived from filed address text
│   ├── provenance.py               # Typed evidence assertions, immutable revisions, safe summaries
│   ├── rera_portal_scan.py         # Operator-driven walk of HRERA filing pages by portal id
│   ├── rera_price_history.py       # Filed price points and interpolation between them
│   ├── rera_project_detail.py      # FORM REP-I parser and filing detail scraper
│   ├── watchlist.py                # Saved-project CRUD for a user
│   └── watchlist_alerts.py         # Change detection and watchlist alert dispatch
├── data_hub_scheduler.py           # Data hub cron registration
├── email.py                        # Email service
├── flatmates/                      # conversations, helpers, interactions, matching, moderation, profiles, compatibility, visits
├── image_processing.py             # Thumbnails, EXIF (Pillow)
├── notification_config.py          # NOTIFICATION_TYPES registry
├── notification_dispatcher.py      # Multi-channel dispatch
├── notification_scheduler.py       # Notification cron registration
├── notifications/                  # crud, fcm, helpers, push
├── oauth_token_store.py            # OAuth token/code storage via CacheManager
├── pm_*.py                         # 12 PM service modules (leases, rent, maintenance, etc.)
├── push_notification.py            # FCM push dispatch
├── r2/                             # Tours v2: R2 object storage for full-resolution tour media (+ in-memory store for tests)
├── sms.py
├── storage/                        # Storage service package
├── storage_paths.py                # Upload path generation + sanitization
├── tour/                           # Tour service package (+ floorplan_layout.py schematic plan renderer; tours v2 moderation.py, worlds.py, plan_models.py)
├── tour_ai/                        # Tour AI processing (+ stitch.py panorama stitching, world3d.py skybox-mesh GLB, daytona_service.py sandbox tour generation, spatial.py navigation graph, floor_plan_ai.py; tours v2 jobs.py queue, job_registry.py, handlers.py, world_providers/)
├── tour_credits/                   # Tours v2: entitlements, monthly grant, credit ledger, job costs
├── tour_media/                     # Tours v2: presigned R2 uploads, pano_derive, tiles, DPDP media purge
├── tour_reel/
├── vector_sync_scheduler.py        # Vector sync cron registration
└── ai/                             # AI provider factory + providers + vastu + image_gen
```

## Key abstractions

Anonymous property search checks the first-page cache before any embedding request or search SQL. On a cache miss, it resolves an optional external embedding before setting the statement timeout or issuing queries, avoiding a checked-out search connection during the provider wait. An unavailable embedding falls back to full-text filtering. When the provider fails, the property-search service logs the exception type without copying its message. This does not change the embedding client's existing retry logging.

| Abstraction | Example | Purpose |
|---|---|---|
| Service class | `class CoreService: def __init__(self, db: AsyncSession)` | Holds the session, exposes async methods |
| Free function | `async def get_user_by_phone(db, phone)` | Stateless helper that takes the session explicitly |
| 3-tuple return | `(items, next_cursor, has_more)` | Cursor pagination for list/search/recommendations |
| Background session | `AsyncSessionLocalBG` | Used by schedulers and SSE for non-request work |
| AI provider factory | `app/services/ai.get_ai_provider` | Gemini/GLM provider selection with retries |
| Shared tool logic | `app/mcp/tool_ops/` | Business logic reused by MCP servers and the AI agent |

## How it works

```mermaid
graph TD
    Endpoint["app/api endpoint"] -->|AsyncSession via Depends| Service["Service class<br/>__init__(db: AsyncSession)"]
    Service --> Repo["app/repositories<br/>complex queries"]
    Service --> Models["app/models ORM"]
    Service --> AI["app/services/ai<br/>Gemini/GLM providers"]
    Service --> Cache["app/core/cache<br/>CacheManager + decorators"]
    Service --> SSE["app/core/sse<br/>emit after commit"]
    MCP["app/mcp tool"] --> ToolOps["app/mcp/tool_ops"]
    ToolOps --> Service
    AIAgent["app/services/ai_agent"] --> ToolBridge["tool_bridge"]
    ToolBridge --> ToolOps
```

Only queue-backed `ai_jobs` need the worker. The API still runs scene thumbnail and metadata processing through `asyncio.create_task`. The API enqueues an `ai_jobs` row through `app/services/tour_ai/jobs.py` (`enqueue_job`), which also reserves the credits of a chargeable job (`app/services/tour_credits/`). The worker process (`python -m app.worker`) claims the row and runs the handler that `app/services/tour_ai/job_registry.py` names. `docs/tours-v2.md` describes the queue, the handlers, the credits, R2 and the GPU contract.

Services own the unit of work: they begin queries on the injected session, commit on success, and roll back on error. Flatmates user-visible state changes queue Supabase Realtime broadcasts via `queue_flatmates_realtime_event`, which publishes only after commit. List endpoints follow the recent cursor pagination refactor (June 2026): property list, search, recommendations, users, agents, bookings, visits, and blog all return `(items, next_cursor, has_more)` tuples.

## Integration points

- **Endpoints** in `app/api/api_v1/endpoints/` instantiate services with `Depends(get_db)`.
- **MCP servers** call the same services through `app/mcp/tool_ops/`, never re-implementing business rules. See [features/mcp-servers](../features/mcp-servers.md).
- **AI agent** routes tool calls through `app/services/ai_agent/tool_bridge.py` into `tool_ops`.
- **Schedulles** in `app/services/*_scheduler.py` register jobs on the shared scheduler; see [infrastructure](infrastructure.md).
- **Cache** is applied via `@cached` decorators and `PropertyCacheManager`; see [cache-subsystem](cache-subsystem.md).

## Entry points for modification

- New business rule: add a method to the relevant service (or a new service module), then call it from the endpoint, MCP tool, and AI agent tool bridge via `tool_ops`.
- New list endpoint: return `CursorPage[T]`, read `CursorParams`, pass the same filter dict to `decoded()` and `build_cursor_page()`, and use `keyset_filter` / `keyset_payload` from `app/schemas/pagination.py`. Property lists are the reference (see [features/ghar-core](../features/ghar-core.md)).
- New background job: register it on the shared scheduler via a `start_*_scheduler` function called from `app/infrastructure/lifespan.py`.

## Key source files

| File | Role |
|---|---|
| `app/services/user.py` | User CRUD, account deletion, Supabase sync |
| `app/services/visibility.py` | Who sees owner contact, listing_preferences moderator keys, and visit counterparty contact (`Viewer`, `mask_owner_contact`, `mask_listing_preferences`) |
| `app/services/property/crud.py` | Property CRUD with cache and repo integration |
| `app/services/content/served.py` | Served key cache and 15-second default manifest cache. All content writes invalidate both. |
| `app/services/property/search.py` | Search orchestration, complete-page count inference, grouped public landing counts, cache and ranking. The query builder owns the full-text column. |
| `app/services/property/keyset.py` | Keyset cursor predicate for property lists (sort keys, then id). `read_cursor_key` rejects a cursor whose shape, value types or ranges do not match the sort |
| `app/services/flatmates/compatibility.py` | 7-dimension flatmate compatibility engine |
| `app/services/core.py` | CoreService pattern reference |
| `app/services/booking.py` | 360 Stays permits overlapping stays. The booking service serializes edits, cancellations and manual payments per booking and prevents repricing closed stays. |
| `app/services/pm_authz.py` | PM authorization helpers |
| `app/services/notification_config.py` | `NOTIFICATION_TYPES` registry |
| `app/services/ai/` | AI provider factory, Gemini, GLM, vastu, image gen |
| `app/services/tour_ai/jobs.py` | Tours v2 durable job queue: enqueue (with the credit reserve), claim, lease, results, cancel, job list |
| `app/services/tour_ai/job_registry.py` | Handler registry for the tour job queue; the worker reads it |
| `app/services/tour_credits/service.py` | Tour entitlements, the monthly grant, reserve and refund on `ai_credit_ledger` |
| `app/services/tour_media/uploads.py` | Presigned R2 uploads of tour media and the upload kinds |
| `app/services/tour_media/derive.py` | `pano_derive`: web variant, VR texture and tiles of an uploaded panorama |
| `app/services/tour_media/purge.py` | DPDP media purge of a deleted tour (R2 and Cloudinary) |
| `app/services/tour/moderation.py` | Tour moderation: visibility rule, flag, admin actions, review queue |
| `app/services/tour/worlds.py`, `app/services/tour/plan_models.py` | Tours v2 3D worlds and metric plan models. Confirmation checks the optional `expected_updated_at` under the plan row lock. |
| `app/services/r2/service.py` | R2 object store for full-resolution tour media |
| `app/services/compute/gpu.py` | GPU job adapter and GPU worker events |
| `app/services/data_hub/neighbourhood.py` | Scheduled batches select up to 100 available non-seed listings that pass public moderation and have coordinates and no fresh score linked to the same listing. Unlinked scores have no effect. |
| `app/services/data_hub/provenance.py` | Data Hub source metadata, assertions, revisions, public-safe summaries |
| `app/services/data_hub/developer_dossier.py` | Five-pillar developer score (delivery, regulatory, complaints, financials, market reception) |
| `app/services/data_hub/market_pulse.py` | Daily per-city snapshot: registrations, complaints, sentiment. The mean price and the 90-day move are carried in the row but are always null — no register publishes a rate per square foot (see [data-hub](features/data-hub.md)) |
| `app/services/data_hub/micro_market.py` | Derives micro-markets from the sector/locality text filings name; refuses an unreadable address rather than inventing a place |
| `app/services/data_hub/rera_portal_scan.py` | Portal-id walk that discovers HRERA filings; operator-triggered only, never scheduled |
| `app/services/data_hub/rera_price_history.py` | Filed launch/filing price points plus clearly-marked derived interpolation; writes nothing today, because no filing states a price |
| `app/services/data_hub/rera_project_detail.py` | FORM REP-I parser (`parse_rep_i`) and the weekly filing detail scraper |
| `app/services/data_hub/watchlist.py` | Saved-project CRUD, idempotent add, per-user limit |
| `app/services/data_hub/watchlist_alerts.py` | Pure change checks plus the weekly watchlist alert dispatch |


## Bounded background work

In `data_hub/base_scraper.py`, `AuctionScraper` isolates invalid rows with savepoints and `BankAuctionSource` applies the source-specific city, date and update rules. Court auctions retain their own conflict key.

The auction-alert matcher checks every active alert on each daily run. It reads the active alert IDs (one integer each), then loads full alert rows in batches of 250, least recently notified first, and reads at most 10 unsent auctions per auction table per alert. A run stops after 1,000 matches; per-device and in-app notification writes can exceed that count. Matches stay eligible for 7 days, and AuctionAlertDelivery rows dedupe sends, so a match skipped by the cap is sent on a later run.

## P1 modules in `app/services`

- `capture/completion.py` checks waypoints and queues one stitch per group.
- `capture_stitch/undistort.py`, `pipeline.py` and `nadir.py` process calibrated frames. `tour_media/stitch_v3.py` checks quality and saves the private result.
- `tour_media/intake.py` and `intake_service.py` check photos. `preprocess.py`, `preprocess_ops.py` and `providers/` handle blur, level, nadir and depth before derivation.
- `request_preprocess` locks the scene and its tour. A repeated gallery request for the same original, scene image and options returns the pending or processing job. This prevents two workers from replacing the same image.
- `tour/locations.py`, `positions.py` and `property_link.py` apply owner edits.
- `tour_ai/assembly.py` uses `geometry_links.py` or the doorway graph. `assembly_eval.py` scores labelled samples offline.
- `tour_ai/assembly_media.py` reads managed renditions through authenticated storage and checks the tour owner and the exact object path.

## Customer operations

`app/services/customer.py` reads the service-only activity and directory views, ingests authenticated first-party events, computes cohort reports, and applies permission-checked customer actions. It also implements optional callback tasks and assignment for `app/services/lead.py`. The SQL migration owns the views, trigger and scoring weights. See [customer operations](https://github.com/360ghar/360ghar-backend/blob/main/docs/customer-operations.md).

### Staff operations

`app/services/operations.py` resolves staff permissions, enforces record scope, reads the operations views and commits work changes with their audit records. It also dispatches scheduled campaigns and records Design Studio outcomes. The portal uses bounded offset pages of up to 100 rows. The service binds user filters and selects SQL fragments from fixed mappings.

## Phase 2 publication and revocation

`tour.publication` serializes gallery changes and validates conversion attribution. `tour.delivery` handles review and generation-scoped streaming. `tour.sharing` serializes recipient opens and revocation.

## Shared implementation paths

Agent pagination lives in `agent/crud.py`. Upload validation and extension handling live in `storage/helpers.py`. The Data Hub auction scrapers pass source-specific parsing strategies to `_parse_auction_with_fallback` in `data_hub/utils.py`.

## Visit conflicts

For a given visitor and property, `app/services/visit.py` checks whether any active visit starts strictly inside the requested start time plus or minus the visit duration and buffer. Equal endpoints are allowed. Rescheduling excludes the current visit.

## Tour media release readiness

`gallery_release_clause()` filters property projections and featured selections before ranking. Gallery synchronization checks `Tour.media_release_ready` before promoting a link. Locked media requires a generation and a nonempty manifest object. Unlocked production excludes all tours. Unlocked non-production allows original media without a manifest or generated assets.

When media delivery becomes temporarily unavailable, a still-public, linked and moderation-eligible tour retains its stored featured preference. Public gallery queries independently exclude unavailable releases. Unlinking the tour or making it private still triggers reselection.
