# Configuration

All configuration is environment-variable driven, loaded by `pydantic-settings` in `app/core/config.py`. Copy `.env.example` to `.env` for local dev. The same variables work in Docker, Railway, and Wasmer Edge deployments - only the values change.

Active contributors: Saksham, Ravi

## Database and Supabase

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection string. SQLAlchemy converts `postgresql://`/`postgres://` to `postgresql+psycopg://`. Railway/serverless Supabase deploys must use the transaction pooler on port `6543`; a Supabase pooler URL on any other port is rejected in production. |
| `DB_USE_NULL_POOL` | Use SQLAlchemy `NullPool` (one physical connection per request) instead of the bounded `AsyncAdaptedQueuePool`. Default `false`. Only enable on a platform that cannot hold connections open for scale-to-zero; under `NullPool` every concurrent request becomes a Supavisor client, so the pooler's 200-slot limit surfaces as `EMAXCONN`. Independent of `SERVERLESS_ENABLED`. |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`, `DB_POOL_RECYCLE` | Main pool tuning (HTTP/MCP traffic). Defaults are `8`, `2`, `10`, `180`; production (Railway service variables) sets `4`, `10`, `5`, `180`. Inert when `DB_USE_NULL_POOL=true`. |
| `DB_BG_POOL_SIZE`, `DB_BG_MAX_OVERFLOW` | Background pool tuning (schedulers, scrapers, long-running tasks). Defaults are `2`, `0`. |
| `DB_POOLER_CLIENT_BUDGET` | Supavisor client slots shared by every replica. Startup refuses to run in production when `DB_REPLICA_COUNT × (DB_POOL_SIZE + DB_MAX_OVERFLOW + DB_BG_POOL_SIZE + DB_BG_MAX_OVERFLOW)` exceeds it; other environments log a warning. Default `120`, leaving headroom below Supavisor's hard limit of 200 for migrations and scripts. |
| `DB_REPLICA_COUNT` | Expected number of application replicas. Set explicitly because the process cannot discover Railway's replica count. Default `1`. |
| `DB_READ_STATEMENT_TIMEOUT_MS` | Per-request statement timeout (ms, default `8000`) for interactive read endpoints like property search. Applied at connection open via libpq `options`, and re-applied inside the transaction (`SET LOCAL` via `apply_statement_timeout`) by uncached property searches — the Supavisor transaction pooler does not reliably honour startup options, so a stalled query fails fast and frees its pooler connection instead of holding it until the 2-minute server default. `0` disables the guardrail. |
| `SERVERLESS_ENABLED` | When `true`, skips in-process schedulers and falls back to the in-memory cache backend so the service can scale to zero. It no longer selects the DB pool — use `DB_USE_NULL_POOL` for that. Use Supabase transaction pooling (`:6543`) in Railway. |
| `SUPABASE_URL` | Supabase project URL. Used for JWKS fetch, auth introspection, push notifications. |
| `SUPABASE_PUBLISHABLE_KEY` | Supabase anon/publishable key. |
| `SUPABASE_SECRET_KEY` | Supabase service-role key (admin operations like user deletion). |
| `SUPABASE_WEBHOOK_SECRET` | HMAC secret for verifying inbound Supabase webhooks. Generate with `openssl rand -hex 32`. |
| `AUTH_USER_CACHE_TTL_SECONDS` | Short-lived TTL for Supabase auth subject -> local user snapshot caching. Default `45`. |
| `FLATMATES_REALTIME_ENABLED` | Enables Supabase Realtime private Broadcast publishing for flatmates app-wide events. Default `true`. |
| `SUPABASE_REALTIME_BROADCAST_TIMEOUT_SECONDS` | Per-request timeout for backend calls to the Supabase Realtime Broadcast API. Default `2`. |
| `GOOGLE_WEB_CLIENT_ID`, `GOOGLE_IOS_CLIENT_ID`, `GOOGLE_ANDROID_CLIENT_ID` | Google OAuth client IDs, surfaced via `GET /api/v1/auth/config`. Optional. |

## Redis and cache

| Variable | Purpose |
|---|---|
| `REDIS_URL` | Redis connection string (default `redis://localhost:6379`). When unavailable, cache falls back to in-memory. |

## AI providers

| Variable | Purpose |
|---|---|
| `PERPLEXITY_API_KEY`, `PERPLEXITY_MODEL` | Perplexity Sonar for blog generation. |
| `SERPAPI_API_KEY`, `SERPAPI_SEARCH_ENDPOINT` | SerpAPI for blog cover image search. |
| `GOOGLE_API_KEY` | Google API key for Gemini embeddings only. |
| `AGNES_AI_API_KEY` | Agnes AI key. Required for vastu, tour AI, the AI agent and design-studio image generation. |
| `AGNES_API_BASE`, `AGNES_TEXT_MODEL`, `AGNES_IMAGE_MODEL` | Optional. Defaults: `https://apihub.agnes-ai.com/v1`, `agnes-3.0-flash`, `agnes-image-2.5-flash`. |
| `OG_FALLBACK_IMAGE_URL` | Optional. Brand card that `GET /og/{kind}/{slug}` redirects to while a subject has no generated art. Default `https://360ghar.com/og-image-home.jpg`. |
| `CRON_SECRET` | Shared secret for scheduled callers. They send it in `X-Cron-Secret`. Unset means the cron endpoints return 503. |
| `CONTENT_MIN_CALL_INTERVAL_S` | Minimum seconds between content-engine model calls. Default 12, range 0 to 300. Keeps runs inside the Agnes limits (about 1,500 requests per 5 hours, 15,000 per week). |
| `CONTENT_ON_WRITE_ENABLED` | Default false. When true, creating or updating a listing schedules a background content run for that property. |
| `HRERA_DATA_ENABLED` | Default true. Enables HRERA scraping, public RERA/builder data, locality facts, and market-digest generation. Set to false to withhold every HRERA surface at once as an operator off-switch. |
| `MARKET_DIGEST_AUTO_PUBLISH` | Default false. Set true only after explicit review/opt-in; validated weekly digests otherwise remain drafts. The publisher is `AUTO_BLOG_PUBLISHER_USER_ID`. |
| `GEMINI_EMBED_MODEL` | Gemini embedding model for pgvector sync (key: `GOOGLE_API_KEY`). |

## Daytona sandbox (virtual tour generation)

| Variable | Purpose |
|---|---|
| `DAYTONA_API_KEY` | Daytona API key. Required (hard error) for sandbox tour generation when `USE_DAYTONA_SANDBOX=true`. |
| `DAYTONA_API_URL` | Daytona API base (default `https://app.daytona.io/api`). |
| `DAYTONA_TARGET` | Daytona region target (default `us`). |
| `USE_DAYTONA_SANDBOX` | When `true`, spatial tour plan generation runs inside an isolated Daytona sandbox (Gemini agent). When `false`, spatial mode falls back to the in-process navigation hotspot pipeline. |
| `DAYTONA_SANDBOX_TIMEOUT_SECONDS` | Per-job sandbox timeout (default `900`). |
| `DAYTONA_AGENT_GEMINI_MODEL` | Gemini model used by the agent script inside the sandbox (default `gemini-2.5-flash`). |
| `GEMINI_API_KEY` | Legacy alias for the Gemini key; also injected into the sandbox agent for tour generation. |

## Notifications

| Variable | Purpose |
|---|---|
| `FIREBASE_PROJECT_ID` | Firebase project for FCM push. |
| `GOOGLE_APPLICATION_CREDENTIALS` | Path to the FCM service account JSON. |
| `ENABLE_NOTIF_SCHEDULER` | Whether to register the notification scheduler job. |
| `NOTIF_SCHED_TZ` | Timezone for notification scheduling (default `Asia/Kolkata`). |
| `EMAIL_SENDER_ADDRESS`, `EMAIL_SENDER_NAME`, `EMAIL_SMTP_HOST`, `EMAIL_SMTP_PORT`, `EMAIL_SMTP_USERNAME`, `EMAIL_SMTP_PASSWORD` | SMTP relay config. |
| `SMS_PROVIDER_API_URL`, `SMS_PROVIDER_API_KEY`, `SMS_SENDER_ID` | SMS gateway config (sender ID defaults to `360GHAR`). |

## Vector search

| Variable | Purpose |
|---|---|
| `VECTOR_SYNC_ENABLED` | Master switch for the vector sync scheduler. |
| `VECTOR_SYNC_CRON` | Cron schedule (mutually exclusive with interval). |
| `VECTOR_SYNC_INTERVAL_SECONDS` | Interval-based schedule (default 300). |
| `VECTOR_SYNC_BATCH_SIZE` | Embeddings per batch (default 500). |
| `VECTOR_SYNC_MAX_RETRIES` | Retry count per batch (default 3). |

## Blog auto-publish

| Variable | Purpose |
|---|---|
| `AUTO_BLOG_ENABLED` | Master switch for the blog auto-publish scheduler. |
| `AUTO_BLOG_CRON` | Cron schedule (default `0 20 * * *` - 8 PM daily). |
| `AUTO_BLOG_TIMEZONE` | Schedule timezone (default `Asia/Kolkata`). |
| `AUTO_BLOG_PUBLISHER_USER_ID` | User ID to attribute auto-published posts to. |
| `AUTO_BLOG_MAX_POSTS_PER_RUN` | Cap per scheduler tick (default 3). |
| `AUTO_BLOG_MODEL` | Perplexity model for auto-publish (default `sonar`). |

## Serverless and deployment

| Variable | Purpose |
|---|---|
| `ENVIRONMENT` | `development`, `production`, or `test`. Drives logging format, HSTS, CSP, sample rates. |
| `SECRET_KEY`, `ALGORITHM`, `ACCESS_TOKEN_EXPIRE_MINUTES` | App-level secret and JWT config (informational - Supabase controls actual token expiry). |
| `PUBLIC_BASE_URL` | Public API URL for OAuth metadata, MCP resource URIs, share previews. Required in production. |
| `PUBLIC_APP_URL` | Frontend URL for share previews. |
| `COMPANY_CONTACT_NUMBER` | Company phone shown as a listing contact to viewers who are not the owner or an admin, when the listing has no assigned agent. Unset means no fallback contact. |
| `SENTRY_DSN` | Sentry project DSN. When unset, error tracking is disabled. |
| `SENTRY_ENABLE_TRACING` | Enables Sentry performance tracing. Defaults to `false` so small-tier deployments send errors only unless explicitly opted in. |
| `SENTRY_TRACES_SAMPLE_RATE` | Performance sample rate used only when `SENTRY_ENABLE_TRACING=true`. Defaults to `0.05` when tracing is enabled and no explicit rate is set. |
| `SENTRY_ENABLE_SQLALCHEMY_TRACING` | Enables Sentry SQLAlchemy instrumentation. Defaults to `false` to avoid SQL query tracing overhead and event volume on small-tier Sentry projects. |
| `ENABLE_SENTRY_TEST_ENDPOINT` | Opt-in local/test diagnostic flag for mounting `GET /debug-sentry`, which intentionally raises a Sentry test exception. Defaults to `false` and is ignored in production. |

## CORS

| Variable | Purpose |
|---|---|
| `CORS_ORIGINS_STR` | Comma-separated origins that override the default `CORS_ORIGINS` list. Useful for per-environment CORS without code changes. |

## Tours v2 (job worker, credits, R2, GPU)

Details and defaults: `docs/tours-v2.md`. Placeholders: `.env.example`.

| Variable | Purpose |
|---|---|
| `WORKER_QUEUES`, `WORKER_CONCURRENCY`, `WORKER_POLL_INTERVAL_S`, `WORKER_LEASE_S`, `WORKER_HEARTBEAT_S`, `WORKER_RECOVERY_INTERVAL_S`, `WORKER_SHUTDOWN_GRACE_S`, `WORKER_SCHEMA_WAIT_MAX_S` | Tour job worker (`python -m app.worker`). The worker sets its DB pools from `WORKER_CONCURRENCY`. |
| `JOB_RETRY_BASE_S`, `JOB_RETRY_MAX_S`, `JOB_STALE_PROCESSING_S` | Job retry backoff and the age at which recovery fails a legacy job row. |
| `DB_RESERVED_CLIENT_SLOTS` | Pooler clients that other services hold (the API reserves the worker clients). Added to the startup budget check. |
| `TOUR_CREDITS_GRANT_FREE`, `TOUR_CREDITS_GRANT_AGENT`, `TOUR_CREDITS_GRANT_BUILDER`, `TOUR_CREDITS_GRANT_TEAM` | Monthly tour credit grant of each tier (provisional). |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_PRIVATE_BUCKET`, `R2_PUBLIC_BUCKET`, `R2_PUBLIC_BASE_URL`, `R2_ENDPOINT` | Cloudflare R2 for tour media. Blank turns R2 off (503 `R2_NOT_CONFIGURED`). |
| `GPU_BACKEND`, `MODAL_GPU_BASE_URL`, `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`, `GPU_WEBHOOK_SECRET`, `GPU_JOB_TIMEOUT_S`, `GPU_CALLBACK_BASE_URL` | GPU jobs (`disabled`, `fake` or `modal`) and the signed GPU webhook. |
| `WORLD_PROVIDER` | 3D world build provider (`self_hosted` or `atlas`). |
| `DEEPLINK_TOURS_*` | 360 Tours app deep link (`/tours/create/{propertyId}`). See `docs/deep-linking.md`. |

## Per-environment files

The repo ships `.env.example`, `.env.dev`, `.env.test`, and `.env.prod` templates. Use `.env.example` as the canonical reference; the others are starting points for each environment. Never commit real secrets - the `.gitignore` excludes `.env` (but not the example templates).

## Tours v2 P1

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

## Customer CRM

`CRM_ROLES` maps internal admin IDs to CRM action roles as a JSON object. The empty map keeps existing admins fully enabled. When configured, unmapped admins have read-only CRM access. `CRM_CALLBACK_HOURS` sets a follow-up deadline from 1 to 720 hours, with 0 disabling automatic tasks. `CRM_BALANCE_CALLBACKS` enables least-loaded assignment for unassigned customers on signed-in callback requests. Defaults are 0 and false. See [customer operations](https://github.com/360ghar/360ghar-backend/blob/main/docs/customer-operations.md).

### Operations workspace

`OPS_SUPER_ADMIN_IDS` defaults to an empty JSON array. Include only internal user IDs for trusted active admins. `OPS_CAMPAIGNS_ENABLED` defaults to false. Scheduled delivery requires this setting and an active scheduler with `SERVERLESS_ENABLED=false`. [Rollout and role details](https://github.com/360ghar/360ghar-backend/blob/main/docs/customer-operations.md#staff-operations).
Set `CRM_EVENTS_ENABLED=false` to discard incoming client telemetry without affecting authentication or historical reporting. The default is true.

`DESIGN_EVENTS_ENABLED` defaults to true. Disable it to stop Design Studio outcome logging.

## Phase 2 publication and revocation

Set `TOUR_RELEASE_MODE=review_required` only after `TOUR_MEDIA_ORIGIN_LOCKED=true`, a configured `PUBLIC_BASE_URL`, cache invalidation and verified private storage. The default blocks publication. `TOUR_PUBLISH_REVIEW_TIMEOUT_SECONDS` bounds vision review.
