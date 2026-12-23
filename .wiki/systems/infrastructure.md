# Infrastructure wiring

Active contributors: Saksham, Ravi

The infrastructure layer is the composition root: it builds the FastAPI app, wires lifespan startup and shutdown, registers middleware, exception handlers, and routes, constructs the two MCP HTTP sub-apps, and owns the shared APScheduler singleton. `app/factory.py` is a thin entry point that delegates to `app/infrastructure/`. Everything that needs to happen once at process start (or once at process end) lives here.

## Directory layout

```
app/
├── factory.py                      # Thin composition root (create_app)
├── infrastructure/
│   ├── lifespan.py                 # Startup/shutdown orchestration
│   ├── middleware.py              # Middleware registration
│   ├── errors.py                  # Exception handlers
│   ├── mcp.py                     # MCP HTTP app construction (lazy)
│   ├── routing.py                 # Route and mount registration
│   ├── scheduler.py               # Shared AsyncIOScheduler singleton
│   └── request_context.py         # Re-export of request ID helpers from core/logging
└── middleware/
    ├── security.py                # SecurityHeaders, RequestID, RequestLogging
    ├── rate_limit.py              # RateLimitMiddleware + EndpointRateLimiter
    ├── body_limit.py              # BodyLimitMiddleware (413 for oversized public upload bodies)
    ├── ai_limits.py               # ai_limit(): shared per-IP minute/hour/day limits for AI endpoints (public and signed-in)
    ├── cache_control.py           # CacheControlMiddleware
    └── trailing_slash.py          # StripTrailingSlashMiddleware
```

## Key abstractions

| Abstraction | Location | Purpose |
|---|---|---|
| `create_app(testing)` | `app/factory.py` | Builds the FastAPI instance, OpenAPI tags, lifespan, middleware, MCP apps |
| `create_lifespan(testing, user_mcp_app, admin_mcp_app)` | `app/infrastructure/lifespan.py` | Returns the FastAPI lifespan context manager |
| `register_middleware(app, testing)` | `app/infrastructure/middleware.py` | Adds CORS, rate limit, security, cache control, trailing slash, request ID, request logging |
| `register_exception_handlers(app)` | `app/infrastructure/errors.py` | Registers handlers for 401, 403, `BaseAPIException`, `HTTPException`, `ValueError`, `Exception` |
| `register_routes(app, user_mcp_app, admin_mcp_app)` | `app/infrastructure/routing.py` | Mounts REST, WS, share, OAuth well-known, MCP apps |
| `build_mcp_http_apps()` | `app/infrastructure/mcp.py` | Returns lazy user/admin MCP ASGI proxies |
| `get_scheduler()` / `start_scheduler()` / `shutdown_scheduler()` | `app/infrastructure/scheduler.py` | Shared `AsyncIOScheduler` singleton |

## How it works

### Startup

```mermaid
graph TD
    Start["create_app(testing)"] --> Build["build_mcp_http_apps<br/>LazyMCPHTTPApp user + admin"]
    Build --> App["FastAPI(lifespan=..., openapi_tags=OPENAPI_TAGS)"]
    App --> RegMW["register_middleware<br/>CORS → rate limit → security → cache control → trailing slash → request ID → logging"]
    App --> RegErr["register_exception_handlers"]
    App --> RegRoutes["register_routes<br/>api_router, ws, share, oauth, /mcp, /mcp-admin"]
    Lifespan["lifespan(app)"] --> Cache["initialize_cache"]
    Lifespan --> Migrations["_apply_pending_migrations<br/>ALTER TYPE / ADD COLUMN IF NOT EXISTS"]
    Lifespan --> DNS["_prewarm_supabase_dns<br/>getaddrinfo against SUPABASE_URL"]
    Lifespan --> Sched["_register_scheduler_jobs<br/>blog, notifications, vector sync, data hub"]
    Sched --> StartSched["start_scheduler"]
```

The lifespan context manager wraps the inner MCP app lifespans. When not in testing mode, startup runs four steps in order: initialize the cache, apply lightweight one-off DDL that cannot go through Supabase CLI migrations (enum value adds, column adds), prewarm Supabase DNS by resolving `SUPABASE_URL` once so misconfigured DNS surfaces in startup logs, and register scheduler jobs on the shared `AsyncIOScheduler` before starting it. In serverless mode (`SERVERLESS_ENABLED=True`), scheduler registration is skipped to allow scale-to-zero.

The startup migrations are idempotent `ALTER TYPE ... ADD VALUE IF NOT EXISTS` and `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` statements for changes that the Supabase CLI migration workflow cannot apply (Postgres enum extension is one example). Each statement is wrapped in a try/except that logs a warning on failure without blocking startup.

### Shutdown

Shutdown runs in reverse: stop the scheduler, close cached AI provider HTTP clients, close the FCM and SMS shared clients, close all shared httpx clients (`app/core/http.close_all_clients`), shut down the notification thread pool, disconnect the cache, and dispose both DB engines (main and background). Each step is wrapped in a try/except so a failure in one shutdown step does not prevent the rest from running.

### Middleware

Middleware is registered in a specific order because Starlette executes middleware in reverse registration order (bottom-up). CORS is outermost (first inbound, last outbound). Inside CORS sits the rate limiter (500 req/min per IP global, with tighter per-route limits via `EndpointRateLimiter`). Innermost are the security headers, cache control, trailing slash, request ID, and request logging middleware. In development or testing mode CORS allows `*` without credentials; in production it uses `settings.CORS_ORIGINS` with credentials.

The allowed CORS headers include `Idempotency-Key` for tour and session
creation and assembly. Keep the API origin list separate from bucket CORS.

### Exception handlers

`register_exception_handlers` installs handlers for 401 and 403 that add `WWW-Authenticate: Bearer resource_metadata=...` headers on MCP routes (so MCP hosts trigger OAuth), a `BaseAPIException` handler that emits the standardized `{error: {code, message, details}}` shape, an `HTTPException` handler that preserves OAuth error payloads, a `ValueError` handler (422), and a catch-all `Exception` handler that logs to Sentry and returns a generic 500 (leaking the exception string only when `DEBUG` is on). The catch-all maps transient DB/pooler failures (`ECHECKOUTTIMEOUT`, `EDBHANDLEREXITED`, `EMAXCONN`, statement timeouts) to a 503 with `Retry-After`, so clients retry instead of recording an application bug; `EMAXCONN`/`max client connections reached` get 30 seconds rather than 5 because retrying a full pooler only deepens the storm.

### MCP HTTP apps

`build_mcp_http_apps` returns two `LazyMCPHTTPApp` instances. These are ASGI proxies that build the concrete MCP app on first request, so the heavy `mcp` and widget registration imports stay off the app import path. The concrete builder registers ChatGPT widgets, wires `BearerAuthBackend` with the `SupabaseTokenVerifier` (requiring `mcp:read` and `mcp:write` scopes), and creates the FastMCP HTTP app with `stateless_http=True`. The inner MCP lifespans are entered through the public FastMCP/Starlette lifespan context when the parent app lifespan runs; a mounted MCP app without such a context is rejected at startup with an explicit type error.

### Shared scheduler

`app/infrastructure/scheduler.py` holds a single module-level `_scheduler` (an `AsyncIOScheduler` with timezone `Asia/Kolkata`). `get_scheduler()` creates it lazily, `start_scheduler()` starts it once, and `shutdown_scheduler()` stops and clears it. All background jobs (blog auto-publish, notifications, vector sync, data hub scrapers) register on this one instance via their `start_*_scheduler` functions, which are called from `_register_scheduler_jobs` in lifespan. No module creates its own scheduler.

The Data Hub weekly job registers the HRERA filing refresh, complaints, price history, developer dossier, micro-markets, UP RERA and Delhi RERA only while `HRERA_DATA_ENABLED` is true; the daily job adds the market-pulse snapshot under the same flag. Manual triggers and the scraper implementations independently enforce the same gate, and turning it off keeps existing rows readable. The flag is an operator off-switch and is on by default.

### GitHub Actions crons

Two jobs run outside the process, because Railway production runs `SERVERLESS_ENABLED=true` and therefore registers no in-process schedulers:

| Workflow | Schedule | Calls |
|---|---|---|
| `.github/workflows/content-nightly.yml` | 02:00 IST | `POST /api/v1/admin/content/run` |
| `.github/workflows/flatmates-maintenance-nightly.yml` | 01:15 IST | `POST /api/v1/flatmates/maintenance/pause-stale-listings` |

Both authenticate with the `X-Cron-Secret` header (`CRON_SECRET`) and skip with a notice when `BACKEND_BASE_URL` or `CRON_SECRET` is unset. The flatmates pause used to run inline on every property browse, search and recommendation, and on the admin moderation queue; it now runs once a night so read requests never open a cleanup write transaction (and its Supavisor client) before the search cache is checked.

`ReraProjectScraper` is not scheduled anywhere: HRERA's project search is CAPTCHA-gated, so it can never succeed and a permanent weekly failure would only teach operators to ignore failures. It reports `HRERA_SEARCH_REQUIRES_CAPTCHA` when triggered by hand. Discovery runs through `rera_portal_scan`, which is deliberately not a cron job either — it walks a government portal's identifier space, so an operator states a range, each run is capped, requests are paced, and a run without an `end_id` fails rather than defaulting to an unbounded crawl.

### Tour job worker

Only queue-backed `ai_jobs` need the worker. The API still runs scene thumbnail and metadata processing through `asyncio.create_task`. The API writes a row to `ai_jobs` (`enqueue_job`), and a separate process, `python -m app.worker` (`app/worker/`), claims it with `FOR UPDATE SKIP LOCKED`, holds a lease, sends heartbeats, retries with backoff and recovers expired leases. The worker never runs the FastAPI lifespan, and it turns the schedulers off and sets its own DB pools in code (`app/worker/env.py`). It runs as a second Railway service from the same image, set up by hand. See `docs/tours-v2.md`.

## Integration points

- **Core** supplies the cache, DB engines, HTTP clients, and logging that lifespan initializes and shuts down. See [core-cross-cutting](core-cross-cutting.md).
- **Services** register schedulers via `start_*_scheduler` functions called from lifespan. See [services-layer](services-layer.md).
- **MCP servers** are mounted by `register_routes` and lazily built by `build_mcp_http_apps`. See [features/mcp-servers](../features/mcp-servers.md).
- **Middleware** in `app/middleware/` is registered by `register_middleware`.

## Entry points for modification

- New middleware: implement it in `app/middleware/`, add it in `register_middleware` at the right position (remember execution is reverse-order).
- New background job: write a `start_*_scheduler(app)` function that calls `get_scheduler().add_job(...)`, then call it from `_register_scheduler_jobs` in `app/infrastructure/lifespan.py`.
- New startup migration: add a `(label, sql)` tuple to `_apply_pending_migrations`.
- New exception shape: subclass `BaseAPIException` in `app/core/exceptions.py`; the existing handler will serialize it.

## Key source files

| File | Role |
|---|---|
| `app/factory.py` | App factory, OpenAPI tags |
| `app/infrastructure/lifespan.py` | Startup/shutdown orchestration, startup migrations, DNS prewarm |
| `app/infrastructure/middleware.py` | Middleware registration order |
| `app/infrastructure/errors.py` | Exception handlers, MCP `WWW-Authenticate` injection |
| `app/infrastructure/mcp.py` | Lazy MCP HTTP app construction |
| `app/infrastructure/routing.py` | REST, WS, share, OAuth, MCP mounts |
| `app/infrastructure/scheduler.py` | Shared `AsyncIOScheduler` singleton |
| `app/middleware/security.py` | Security headers, request ID, request logging |
| `app/middleware/rate_limit.py` | Global + per-route rate limiting |

## CPU image jobs

`pano_stitch_v3` runs on CPU with two attempts and a timeout of 1800 s.
`pano_preprocess` allows three attempts of 2400 s each. It shares the
derive slot and applies privacy checks before the first public image.
See `docs/tours-v2.md` for GPU compatibility and memory limits.

## Campaign dispatch

With `OPS_CAMPAIGNS_ENABLED=true` and `SERVERLESS_ENABLED=false`, the shared scheduler runs `operations.send_campaign` once a minute. A worker claims a single due campaign with a row lock and skips locked rows. It rechecks staff authorization and commits Dispatching before calling the consent-aware notification dispatcher. Investigate interrupted Dispatching records manually before planning another send.

## Phase 2 publication and revocation

The tour worker rechecks durable purge skips in batches. Deleted sources remain eligible for cleanup once live same-owner copies stop referencing them.
