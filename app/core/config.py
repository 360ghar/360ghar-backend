from __future__ import annotations

import os
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]

_ENV_FILE_MAP = {
    "development": ".env.dev",
    "test": ".env.test",
    "production": ".env.prod",
}
_CURRENT_ENV = os.getenv("ENVIRONMENT", "development")
_ENV_FILE = _ENV_FILE_MAP.get(_CURRENT_ENV, ".env.dev")

_SUPABASE_HOST_MARKERS = (".supabase.com", ".pooler.supabase.com")


def _ensure_supabase_sslmode(url: str) -> str:
    """Append ``sslmode=require`` for Supabase hosts when not already set."""
    if "sslmode=" in url:
        return url
    host = ""
    try:
        # Lightweight parse: scheme://user:pass@host:port/db?...
        after_scheme = url.split("://", 1)[-1]
        authority = after_scheme.split("/", 1)[0]
        host_port = authority.rsplit("@", 1)[-1]
        host = host_port.rsplit(":", 1)[0].lower()
    except Exception:
        host = ""
    if not host or not any(host.endswith(marker) for marker in _SUPABASE_HOST_MARKERS):
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}sslmode=require"


class Settings(BaseSettings):
    SECRET_FIELD_NAMES: ClassVar[frozenset[str]] = frozenset(
        {
            "AGNES_AI_API_KEY",
            "CRON_SECRET",
            "DAYTONA_API_KEY",
            "ATLAS_API_KEY",
            "TOUR_HOST_API_TOKEN",
            "TOUR_HOST_EDGE_SECRET",
            "CLOUDINARY_API_KEY",
            "CLOUDINARY_API_SECRET",
            "DATABASE_URL",
            "EMAIL_SMTP_PASSWORD",
            "GEMINI_API_KEY",
            "GOOGLE_API_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GPU_WEBHOOK_SECRET",
            "MODAL_TOKEN_ID",
            "MODAL_TOKEN_SECRET",
            "PERPLEXITY_API_KEY",
            "PEXELS_API_KEY",
            "PIXABAY_API_KEY",
            "R2_ACCESS_KEY_ID",
            "R2_SECRET_ACCESS_KEY",
            "RAZORPAY_SECRET",
            "RAZORPAY_WEBHOOK_SECRET",
            "REDIS_URL",
            "SENTRY_DSN",
            "SERPAPI_API_KEY",
            "SMS_PROVIDER_API_KEY",
            "SUPABASE_SECRET_KEY",
            "SUPABASE_WEBHOOK_SECRET",
            "SECRET_KEY",
            "VALID_API_KEYS",
        }
    )
    REDACTED_SECRET_VALUE: ClassVar[str] = "********"

    # ── Core ────────────────────────────────────────────────────────────────────
    API_V1_STR: str = "/api/v1"
    SECRET_KEY: str = "change-me-in-production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    APP_VERSION: str = "2.0.0"
    ENVIRONMENT: str = "development"
    # Optional restrictions on the new CRM surface, keyed by internal admin id.
    CRM_ROLES: dict[
        int, Literal["super", "operations", "sales", "support", "analyst", "reader"]
    ] = {}
    CRM_EVENTS_ENABLED: bool = True
    DESIGN_EVENTS_ENABLED: bool = True
    CRM_CALLBACK_HOURS: int = Field(default=0, ge=0, le=720)
    CRM_BALANCE_CALLBACKS: bool = False
    OPS_SUPER_ADMIN_IDS: list[int] = Field(default_factory=list)
    OPS_CAMPAIGNS_ENABLED: bool = False
    DEBUG: bool = False
    SENTRY_DSN: str | None = None
    SENTRY_ENABLE_TRACING: bool = False
    SENTRY_ENABLE_SQLALCHEMY_TRACING: bool = False
    SENTRY_TRACES_SAMPLE_RATE: float | None = None
    ENABLE_SENTRY_TEST_ENDPOINT: bool = False
    VALID_API_KEYS: str = ""  # API keys for middleware (comma-separated)

    # ── Serverless ──────────────────────────────────────────────────────────────
    SERVERLESS_ENABLED: bool = (
        False  # When true, skips in-process schedulers to allow scale-to-zero
    )

    # ── Public URLs ─────────────────────────────────────────────────────────────
    PUBLIC_BASE_URL: str | None = None  # e.g., https://xyz.ngrok-free.app (OAuth/MCP)
    PUBLIC_APP_URL: str | None = None  # e.g., https://360viewer.360ghar.com (share previews)
    # Shown as the contact for a listing when its owner's number is hidden and no agent is assigned.
    COMPANY_CONTACT_NUMBER: str | None = None

    # ── CORS ─────────────────────────────────────────────────────────────────────
    # Set CORS_ORIGINS_STR via env to override the default list (comma-separated).
    # Example: CORS_ORIGINS_STR=https://app.example.com,https://admin.example.com
    CORS_ORIGINS_STR: str = ""  # Comma-separated override for CORS origins
    CORS_ORIGINS: list[str] = [
        # Local development
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8080",
        "http://localhost:55179",
        "http://localhost:54848",
        "http://localhost:4173",
        "http://localhost:4000",
        "http://localhost:5000",
        "http://localhost:6000",
        "http://localhost:7000",
        "http://localhost:9000",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8080",
        "http://127.0.0.1:55179",
        "http://127.0.0.1:54848",
        "http://127.0.0.1:4173",
        "http://127.0.0.1:4000",
        "http://127.0.0.1:5000",
        "http://127.0.0.1:6000",
        "http://127.0.0.1:7000",
        "http://127.0.0.1:9000",
        # Production domains
        "https://360ghar.com",
        "https://www.360ghar.com",
        "https://flatmates.360ghar.com",
        "https://admin.360ghar.com",
        "https://tours.360ghar.com",
        # ChatGPT App domains (for widget iframes and MCP calls)
        "https://chatgpt.com",
        "https://chat.openai.com",
        "https://platform.openai.com",
    ]

    @field_validator("CORS_ORIGINS", mode="after")
    @classmethod
    def _cors_origins_from_env(cls, value: list[str], info: ValidationInfo) -> list[str]:
        """Override CORS_ORIGINS from CORS_ORIGINS_STR if provided."""
        origins_str = info.data.get("CORS_ORIGINS_STR", "")
        if origins_str and origins_str.strip():
            origins = [origin.strip() for origin in origins_str.split(",") if origin.strip()]
            for origin in origins:
                if not origin.startswith(("http://", "https://")):
                    raise ValueError(
                        f"Invalid CORS origin: {origin!r}. Must start with http:// or https://"
                    )
            return origins
        return value

    @field_validator("SECRET_KEY", mode="after")
    @classmethod
    def _secret_key_not_default_in_production(cls, value: str, info: ValidationInfo) -> str:
        env = info.data.get("ENVIRONMENT", "development")
        if value == "change-me-in-production" and env == "production":
            raise ValueError("SECRET_KEY must be changed from default in production environment")
        return value

    # ── Database & Supabase ──────────────────────────────────────────────────────
    DATABASE_URL: str
    SUPABASE_URL: str
    SUPABASE_PUBLISHABLE_KEY: str
    SUPABASE_SECRET_KEY: str
    # HMAC secret used to verify inbound Supabase webhooks (e.g. password-changed
    # session revocation). Empty by default; must be set in production.
    SUPABASE_WEBHOOK_SECRET: str = ""
    # Encoding of the X-Supabase-Signature header: "hex" (default) or "base64".
    SUPABASE_WEBHOOK_SIGNATURE_ENCODING: str = "hex"
    REDIS_URL: str = "redis://localhost:6379"

    # Use SQLAlchemy NullPool (one physical connection per request) instead of
    # the bounded QueuePool. Only enable on a platform that truly cannot hold
    # connections open (scale-to-zero idle detection). NullPool removes the
    # client-side cap, so every concurrent request becomes a Supavisor client
    # slot; the 200-slot Supavisor limit then surfaces as EMAXCONN.
    # Deliberately independent of SERVERLESS_ENABLED (which only skips
    # in-process schedulers).
    DB_USE_NULL_POOL: bool = False
    # Main pool (HTTP/MCP request traffic)
    DB_POOL_SIZE: int = 8
    DB_MAX_OVERFLOW: int = 2
    # Seconds to wait for a free pooled connection before failing the request.
    # Keep this short so pooler pressure returns 503 instead of open hangs.
    DB_POOL_TIMEOUT: int = 10
    DB_POOL_RECYCLE: int = 180
    # Background pool (schedulers, scrapers, long-running tasks)
    DB_BG_POOL_SIZE: int = 2
    DB_BG_MAX_OVERFLOW: int = 0

    @field_validator(
        "DB_POOL_SIZE",
        "DB_BG_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_BG_MAX_OVERFLOW",
        mode="after",
    )
    @classmethod
    def _pool_settings_keep_client_cap(cls, value: int, info: ValidationInfo) -> int:
        """Refuse values that silently disable the QueuePool client cap.

        SQLAlchemy treats ``pool_size=0`` as "no size limit" and
        ``max_overflow=-1`` as "unlimited overflow", which re-opens the exact
        Supavisor EMAXCONN exhaustion this deployment guards against. The
        startup budget in ``app.core.database`` assumes the real cap equals
        pool sizes + overflow, so these bounds must hold before it runs.
        """
        field = info.field_name or ""
        if field.endswith("POOL_SIZE") and value < 1:
            raise ValueError(f"{field} must be >= 1 (0 would disable the pool size cap)")
        if field.endswith("MAX_OVERFLOW") and value < 0:
            raise ValueError(f"{field} must be >= 0 (-1 would disable the overflow cap)")
        return value

    # Supavisor client slots shared by every replica of this service. Startup
    # refuses to run in production when
    # DB_REPLICA_COUNT × (DB_POOL_SIZE + DB_MAX_OVERFLOW +
    #                     DB_BG_POOL_SIZE + DB_BG_MAX_OVERFLOW)
    # exceeds this budget. Leave headroom below Supavisor's hard limit (200)
    # for migrations, scripts, and other clients.
    DB_POOLER_CLIENT_BUDGET: int = 120
    # Expected number of application replicas. Set explicitly because the
    # process cannot discover Railway's replica count.
    DB_REPLICA_COUNT: int = 1
    # Client slots that other services of this project hold on the same pooler
    # (for example the tour job worker). Startup adds them to the total that it
    # compares with DB_POOLER_CLIENT_BUDGET.
    DB_RESERVED_CLIENT_SLOTS: int = Field(default=0, ge=0)
    # Hard bound (seconds) for opening a request session. Covers NullPool
    # connect + Supavisor checkout wait. Must stay below typical mobile
    # receive timeouts so clients get a 503 instead of hanging.
    DB_ACQUIRE_TIMEOUT_S: float = 10.0
    # TCP/handshake timeout (seconds) passed to psycopg connect_args.
    DB_CONNECT_TIMEOUT_S: int = 5
    # Default statement timeout (ms) applied at connection open via libpq
    # ``options=-c statement_timeout=…``. Avoids opening a transaction in
    # ``get_db`` just to run ``SET LOCAL`` (which would pin a Supavisor
    # transaction-mode backend for the entire request). 0 disables the
    # connection-level guardrail (server/role default applies).
    # Services may still call ``apply_statement_timeout`` for a tighter
    # per-transaction override after they begin work.
    DB_READ_STATEMENT_TIMEOUT_MS: int = 8000
    # Seconds uvicorn waits for in-flight requests after SIGTERM before
    # forcing exit. Keeps engine.dispose() reachable on Railway redeploy
    # instead of waiting forever on SSE/WebSocket clients.
    UVICORN_GRACEFUL_SHUTDOWN_S: int = 20

    @property
    def ASYNC_DATABASE_URL(self) -> str:
        """Convert DATABASE_URL to async format for psycopg (better PgBouncer support).

        Supabase pooler hosts always get ``sslmode=require`` when missing — the
        same guarantee the migration script applies. Without it, cold-start
        handshakes against Supavisor can fail intermittently under Railway.
        """
        url = self.DATABASE_URL
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+psycopg://", 1)
        elif url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql+psycopg://", 1)
        return _ensure_supabase_sslmode(url)

    @property
    def SUPABASE_CLIENT_KEY(self) -> str:
        """Return the key used for non-privileged Supabase auth flows."""
        return self.SUPABASE_PUBLISHABLE_KEY.strip()

    @property
    def sentry_test_endpoint_enabled(self) -> bool:
        """Return True when the intentional Sentry crash route should be mounted."""
        return self.ENABLE_SENTRY_TEST_ENDPOINT and self.ENVIRONMENT.lower() != "production"

    # ── Google OAuth client IDs (surfaced to clients via /api/v1/auth/config) ───
    GOOGLE_WEB_CLIENT_ID: str | None = None
    GOOGLE_IOS_CLIENT_ID: str | None = None
    GOOGLE_ANDROID_CLIENT_ID: str | None = None

    # ── Cache ────────────────────────────────────────────────────────────────────
    CACHE_BACKEND: str = "disk"  # "disk", "memory", or "redis"
    CACHE_DEFAULT_TTL: int = 300  # 5 minutes default
    CACHE_MEMORY_MAX_SIZE: int = 1000  # Max entries for in-memory cache
    CACHE_MEMORY_MAX_ENTRY_BYTES: int = 1_000_000
    # Disk cache path — use a persistent volume in Docker to survive restarts
    CACHE_DISK_DIR: str = "./cache"
    CACHE_DISK_MAX_SIZE: int = 1000
    CACHE_DISK_MAX_ENTRY_BYTES: int = 1_000_000
    CACHE_REDIS_MAX_CONNECTIONS: int = 15
    CACHE_KEY_PREFIX: str = "ghar360:"  # Redis key prefix
    # Endpoint-specific TTLs (in seconds)
    CACHE_TTL_AMENITIES: int = 86400  # 24 hours
    CACHE_TTL_PROPERTIES_LIST: int = 43200  # 12 hours
    CACHE_TTL_PROPERTY_DETAIL: int = 86400  # 24 hours
    CACHE_TTL_BLOG_POSTS: int = 86400  # 24 hours
    CACHE_TTL_BLOG_CATEGORIES: int = 86400  # 24 hours
    CACHE_TTL_BLOG_TAGS: int = 86400  # 24 hours
    CACHE_TTL_FAQS: int = 86400  # 24 hours
    CACHE_TTL_VERSIONS: int = 3600  # 1 hour
    AUTH_USER_CACHE_TTL_SECONDS: int = 45

    # ── Flatmates Realtime ────────────────────────────────────────────────────
    FLATMATES_REALTIME_ENABLED: bool = True
    SUPABASE_REALTIME_BROADCAST_TIMEOUT_SECONDS: float = 2.0

    # ── Daytona Sandbox (isolated virtual tour generation) ─────────────────────
    DAYTONA_API_KEY: str | None = None
    DAYTONA_API_URL: str = "https://app.daytona.io/api"
    DAYTONA_TARGET: str = "us"
    # When True, spatial tour generation runs inside a Daytona sandbox; the job
    # fails with a clear error if DAYTONA_API_KEY is missing.
    USE_DAYTONA_SANDBOX: bool = False
    DAYTONA_SANDBOX_TIMEOUT_SECONDS: int = 900
    # Gemini model used by the agent script inside the sandbox.
    DAYTONA_AGENT_GEMINI_MODEL: str = "gemini-2.5-flash"
    # Gemini key injected into the Daytona sandbox agent only. Not an app LLM provider.
    GEMINI_API_KEY: str | None = None

    # ── Tour job queue and worker (python -m app.worker) ───────────────────────
    # Comma-separated ai_jobs queues that this worker claims (cpu, gpu).
    WORKER_QUEUES: str = "cpu,gpu"
    # Jobs that one worker process runs at the same time. The worker sets
    # DB_BG_POOL_SIZE to this value + 1 (app/worker/env.py).
    WORKER_CONCURRENCY: int = Field(default=2, ge=1)
    WORKER_POLL_INTERVAL_S: float = Field(default=2.0, gt=0)
    # A claim holds the row for this time. Heartbeats extend it.
    WORKER_LEASE_S: int = Field(default=120, ge=1)
    WORKER_HEARTBEAT_S: float = Field(default=30, gt=0)
    WORKER_RECOVERY_INTERVAL_S: float = Field(default=60, gt=0)
    # After SIGTERM, running jobs get this time to end before the worker releases them.
    WORKER_SHUTDOWN_GRACE_S: float = Field(default=25, ge=0)
    # Longest wait between two checks for the ai_jobs queue columns at start.
    WORKER_SCHEMA_WAIT_MAX_S: float = Field(default=60, gt=0)
    # Retry backoff: min(JOB_RETRY_BASE_S × 2^(attempts − 1), JOB_RETRY_MAX_S).
    JOB_RETRY_BASE_S: int = Field(default=30, ge=0)
    JOB_RETRY_MAX_S: int = Field(default=900, ge=0)
    # Recovery fails a legacy row (payload NULL) that did not change for this time.
    JOB_STALE_PROCESSING_S: int = Field(default=900, ge=0)

    # ── Tour credits (app/services/tour_credits/) ──────────────────────────────
    # Monthly credit grant of each tier, used when tour_entitlements.monthly_grant
    # is NULL. Provisional values; the launch numbers are an open decision.
    TOUR_CREDITS_GRANT_FREE: int = Field(default=30, ge=0)
    TOUR_CREDITS_GRANT_AGENT: int = Field(default=200, ge=0)
    TOUR_CREDITS_GRANT_BUILDER: int = Field(default=1000, ge=0)
    TOUR_CREDITS_GRANT_TEAM: int = Field(default=10000, ge=0)

    # Calibrated phone capture. Both output dimensions are exact integers.
    TOUR_STITCH_V3_WIDTH: int = Field(default=8192, ge=512, le=16384, multiple_of=2)
    TOUR_STITCH_V3_MAX_FRAMES: int = Field(default=64, ge=2, le=64)
    TOUR_INPAINT_PROVIDER: Literal["opencv", "lama"] = "opencv"
    TOUR_POSE_PROVIDER: Literal["disabled", "fake", "panovggt"] = "disabled"
    TOUR_DEPTH_PROVIDER: Literal["disabled", "fake", "da2"] = "disabled"
    TOUR_PRIVACY_DETECTOR: Literal["cpu", "egoblur", "fake", "disabled"] = "cpu"
    TOUR_RELEASE_MODE: Literal["blocked", "review_required"] = "blocked"
    TOUR_MEDIA_ORIGIN_LOCKED: bool = False
    TOUR_HOST_PROVIDER: Literal["disabled", "cloudflare"] = "disabled"
    TOUR_HOST_ZONE_ID: str = ""
    TOUR_HOST_API_TOKEN: str = ""
    TOUR_HOST_EDGE_SECRET: str = ""
    TOUR_PUBLISH_REVIEW_TIMEOUT_SECONDS: int = Field(default=45, ge=1, le=180)
    TOUR_FACE_DETECTOR_MODEL_PATH: str = ""
    TOUR_CAMERA_HEIGHT_M: float = Field(default=1.5, gt=0, le=20, allow_inf_nan=False)

    # ── GPU jobs (app/services/compute/gpu.py, workers/gpu) ────────────────────
    # disabled: GPU jobs fail without retry and refund their credits.
    # fake: LocalFakeGpuBackend in this process (local runs and tests only).
    # modal: ModalHttpGpuBackend (needs MODAL_GPU_BASE_URL, MODAL_TOKEN_ID,
    # MODAL_TOKEN_SECRET and GPU_WEBHOOK_SECRET).
    GPU_BACKEND: Literal["disabled", "fake", "modal"] = "disabled"
    # Base URL of the Modal web app (the api function of workers/gpu/modal_app.py).
    MODAL_GPU_BASE_URL: str = ""
    # Modal proxy auth token (headers Modal-Key and Modal-Secret).
    MODAL_TOKEN_ID: str = ""
    MODAL_TOKEN_SECRET: str = ""
    # Signs the submit body and the webhook events (X-Tours-GPU-Signature).
    # Empty: POST /webhooks/gpu/events gives 503 GPU_WEBHOOK_DISABLED.
    GPU_WEBHOOK_SECRET: str = ""
    # GPU time limit of one job. The hard cap is 14400 s (4 h).
    GPU_JOB_TIMEOUT_S: int = Field(default=3600, ge=60, le=14400)
    # Base URL of this API for the GPU webhook. Empty: PUBLIC_BASE_URL.
    GPU_CALLBACK_BASE_URL: str = ""
    # Provider of 3D world builds (app/services/tour_ai/world_providers/).
    WORLD_PROVIDER: Literal["self_hosted", "atlas"] = "self_hosted"
    ATLAS_API_KEY: str = ""
    ATLAS_PAID_NO_TRAINING: bool = False
    ATLAS_DOWNLOAD_HOSTS: str = ""

    # ── AI Providers ─────────────────────────────────────────────────────────────
    # Agnes AI (OpenAI-compatible) — chat, vision, agent and image generation
    AGNES_AI_API_KEY: str | None = None
    AGNES_API_BASE: str = "https://apihub.agnes-ai.com/v1"
    AGNES_TEXT_MODEL: str = "agnes-3.0-flash"
    AGNES_IMAGE_MODEL: str = "agnes-image-2.5-flash"
    # Content engine (app/services/content). Cron callers send CRON_SECRET in X-Cron-Secret.
    # Calls are spaced by CONTENT_MIN_CALL_INTERVAL_S to stay inside the Agnes request limits
    # (about 1,500 per 5 hours and 15,000 per week).
    CRON_SECRET: str | None = None
    CONTENT_MIN_CALL_INTERVAL_S: float = Field(default=12.0, ge=0, le=300)
    # Generate a property summary in the background when a listing is created or updated.
    CONTENT_ON_WRITE_ENABLED: bool = False
    # Neutral brand card that /og/{kind}/{slug} redirects to while a subject has no art yet.
    OG_FALLBACK_IMAGE_URL: str = "https://360ghar.com/og-image-home.jpg"
    # HRERA-derived project, complaint, and builder data. Enabled by product decision;
    # set to False to withhold every HRERA surface at once (endpoints return 503 and the
    # scrapers skip their runs). See app/api/api_v1/endpoints/data_hub/rera.py.
    HRERA_DATA_ENABLED: bool = True
    # Publish a market digest only after validation and explicit opt-in.
    MARKET_DIGEST_AUTO_PUBLISH: bool = False
    # Gemini — embeddings only (Agnes has no embedding model)
    GOOGLE_API_KEY: str | None = None
    GEMINI_EMBED_MODEL: str = "gemini-embedding-2"
    # Perplexity (web search for blog & agent)
    PERPLEXITY_API_KEY: str | None = None
    PERPLEXITY_MODEL: str = "sonar"
    # SerpAPI (Google Images search for blog)
    SERPAPI_API_KEY: str | None = None
    SERPAPI_SEARCH_ENDPOINT: str = "https://serpapi.com/search.json"
    # Image APIs (blog cover image acquisition)
    PIXABAY_API_KEY: str | None = None
    PEXELS_API_KEY: str | None = None

    # ── Blog Auto-Publish ────────────────────────────────────────────────────────
    AUTO_BLOG_ENABLED: bool = False
    AUTO_BLOG_CRON: str = "0 20 * * *"
    AUTO_BLOG_TIMEZONE: str = "Asia/Kolkata"
    AUTO_BLOG_PUBLISHER_USER_ID: int | None = None
    AUTO_BLOG_MAX_POSTS_PER_RUN: int = 3
    AUTO_BLOG_MODEL: str = "sonar"

    @field_validator("AUTO_BLOG_PUBLISHER_USER_ID", mode="before")
    @classmethod
    def _blank_auto_blog_publisher_user_id_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # ── Notifications ────────────────────────────────────────────────────────────
    ENABLE_NOTIF_SCHEDULER: bool = False
    NOTIF_SCHED_TZ: str = "Asia/Kolkata"
    # Email
    EMAIL_SENDER_ADDRESS: str | None = None
    EMAIL_SENDER_NAME: str | None = None
    EMAIL_SMTP_HOST: str | None = None
    EMAIL_SMTP_PORT: int = 587
    EMAIL_SMTP_USERNAME: str | None = None
    EMAIL_SMTP_PASSWORD: str | None = None
    # SMS
    SMS_PROVIDER_API_URL: str | None = None
    SMS_PROVIDER_API_KEY: str | None = None
    SMS_SENDER_ID: str | None = None
    # Firebase / FCM push
    FIREBASE_PROJECT_ID: str | None = None
    GOOGLE_APPLICATION_CREDENTIALS: str | None = None  # path to service account JSON

    # ── Visits ──────────────────────────────────────────────────────────────────
    # Each visit is treated as occupying a fixed-duration window starting at
    # scheduled_date (the Visit model has no explicit duration column).
    VISIT_DEFAULT_DURATION_MINUTES: int = 60
    # Buffer (in minutes) applied to both sides of the overlap check so that
    # back-to-back visits are still considered conflicting.
    VISIT_CONFLICT_BUFFER_MINUTES: int = 0

    # ── Storage ──────────────────────────────────────────────────────────────────
    CLOUDINARY_CLOUD_NAME: str = ""
    CLOUDINARY_API_KEY: str = ""
    CLOUDINARY_API_SECRET: str = ""
    MAX_UPLOAD_SIZE_MB: int = 50
    # Cloudflare R2 (S3 API) for full-resolution tour media (app/services/r2/).
    # R2 is configured only when the keys, both buckets, the public base URL and
    # R2_ENDPOINT or R2_ACCOUNT_ID are set. Otherwise the R2 routes give 503
    # R2_NOT_CONFIGURED. The endpoint is R2_ENDPOINT (tests, local S3) or
    # https://<R2_ACCOUNT_ID>.r2.cloudflarestorage.com.
    R2_ACCOUNT_ID: str = ""
    R2_ACCESS_KEY_ID: str = ""
    R2_SECRET_ACCESS_KEY: str = ""
    R2_PRIVATE_BUCKET: str = ""
    R2_PUBLIC_BUCKET: str = ""
    # Base URL of the public bucket, for example https://media.360ghar.com.
    R2_PUBLIC_BASE_URL: str = ""
    R2_ENDPOINT: str = ""

    # ── Reverse-proxy / IP extraction ──────────────────────────────────────────
    # Number of trusted reverse-proxy hops in front of the app. Each proxy appends
    # the address it received the request from to X-Forwarded-For, so the client IP
    # is the entry TRUSTED_PROXY_HOPS from the right (1 = one proxy in front). 0
    # ignores the header. Entries to the left are client-supplied. Bump this if you
    # chain a CDN and the app. A wrong value lets a client send a new
    # X-Forwarded-For on each request and bypass the per-IP limit.
    TRUSTED_PROXY_HOPS: int = 1

    # ── Tax & Service Rates ────────────────────────────────────────────────────
    GST_RATE: float = 0.18  # 18% GST for booking tax calculation
    SERVICE_CHARGE_RATE: float = 0.05  # 5% service charge for bookings

    # ── Razorpay (payments) ────────────────────────────────────────────────────
    RAZORPAY_KEY_ID: str | None = None
    RAZORPAY_SECRET: str | None = None
    RAZORPAY_WEBHOOK_SECRET: str | None = None
    RAZORPAY_CURRENCY: str = "INR"

    # ── Data Hub ────────────────────────────────────────────────────────────────
    DATA_HUB_ENABLED: bool = True
    GOOGLE_PLACES_API_KEY: str | None = None
    GOOGLE_PLACES_MAX_DAILY_CALLS: int = 1000
    NEIGHBOURHOOD_SCORE_RADIUS_M: int = 1500
    NEIGHBOURHOOD_SCORE_STALE_DAYS: int = 30
    STALE_LISTING_PAUSE_DAYS: int = 60  # auto-pause flatmate listings not updated in this many days
    JAMABANDI_CACHE_TTL_DAYS: int = 7
    # Haryana stamp duty rates (as percentages for display, not computation)
    STAMP_DUTY_RATE_MALE: float = 7.0
    STAMP_DUTY_RATE_FEMALE: float = 5.0
    STAMP_DUTY_RATE_JOINT: float = 6.0

    # ── Deep Links / App Links / Universal Links ────────────────────────────────
    # Centralised, backend-driven deep linking for all 360Ghar apps. Replaces the
    # separate static-hosted repos (ghar_sale_links / the360ghar_links).
    #
    # The canonical public domain that the mobile apps declare in their
    # AndroidManifest intent-filters and iOS associated-domains. The backend must
    # be reachable at this host (directly or via reverse-proxy) for Android App
    # Link / iOS Universal Link verification to succeed.
    DEEPLINK_DOMAIN: str = "360ghar.com"
    # Apple Developer Team ID used to build the AASA appID values (TEAMID.bundle_id).
    # MUST be overridden in production with the real 10-character Team ID.
    DEEPLINK_APPLE_TEAM_ID: str = "TEAMID"
    # Android release signing SHA-256 cert fingerprints per app (comma-separated,
    # colon-delimited hex). These are the canonical Play Console App-signing
    # fingerprints supplied by the product owner. SHA-256 cert fingerprints are
    # public (they appear in the served assetlinks.json), so they live here.
    DEEPLINK_GHAR_ANDROID_SHA256: str = "E2:9C:60:26:A3:79:20:19:25:5F:93:BE:D1:35:CF:5F:3A:89:52:DD:44:EA:F9:41:08:87:7C:08:74:B0:64:E2"
    DEEPLINK_ESTATE_ANDROID_SHA256: str = "22:D1:C2:25:DA:5E:3A:A9:98:C3:22:A7:C9:1D:F5:D8:1D:DD:FB:E3:31:3A:A5:C1:7B:40:D8:E0:79:07:85:3F"
    DEEPLINK_FLATMATES_ANDROID_SHA256: str = "5F:D6:8C:1A:EB:C0:9C:85:B3:69:3C:D1:E4:C3:59:0B:E4:F8:9B:57:2C:3F:09:26:2D:2D:C7:31:F9:B0:F3:65"
    # Legacy FlatMates package (com.the360ghar.flatmates) signing fingerprint(s).
    # Left empty by default: the legacy entry is emitted with an empty
    # fingerprint list until the old app-signing SHA-256 is supplied, so it can
    # never verify against the wrong key. Set this to re-enable App Links for
    # users still on the old build.
    DEEPLINK_FLATMATES_LEGACY_ANDROID_SHA256: str = ""
    DEEPLINK_STAYS_ANDROID_SHA256: str = "EE:6D:96:51:3A:2C:53:0D:33:66:6B:26:02:C4:1B:20:F3:5B:5D:65:94:CE:46:EF:B9:16:53:B3:5A:13:96:0D"
    # 360 Tours app ("Create 360 tour" link: /tours/create/{propertyId} and
    # tours360://create/{propertyId}). The ids default to the current app ids;
    # an empty value also gives the default. The registry reads these values
    # once, at import; only the fingerprints are read for each request.
    DEEPLINK_TOURS_IOS_BUNDLE_ID: str = "app.agentpilot.tours360"
    DEEPLINK_TOURS_ANDROID_PACKAGE: str = "app.agentpilot.tours360"
    # Empty until the Play App Signing SHA-256 is known: the assetlinks entry
    # then has an empty fingerprint list and does not verify.
    DEEPLINK_TOURS_ANDROID_SHA256: str = ""
    # Store pages. When both are empty, the fallback page has no store button.
    DEEPLINK_TOURS_APP_STORE_URL: str = ""
    DEEPLINK_TOURS_PLAY_STORE_URL: str = ""
    # "View on Website" link of the fallback page. "{id}" becomes the
    # percent-encoded property id (or "new"). Empty: the canonical HTTPS path.
    DEEPLINK_TOURS_WEB_LINK_TEMPLATE: str = (
        "https://tours.360ghar.com/tours/create?property_id={id}"
    )
    # When True, the lifespan startup hook raises if DEEPLINK_APPLE_TEAM_ID is
    # the placeholder "TEAMID" (or otherwise malformed). Defaults False so
    # local dev and CI can boot with the placeholder; production must set
    # this to True via env (the deploy templates set it as part of prod).
    DEEPLINK_FAIL_ON_PLACEHOLDER: bool = False

    # ── Vector Embeddings & Sync ────────────────────────────────────────────────
    VECTOR_SYNC_ENABLED: bool = True
    VECTOR_SYNC_CRON: str | None = "0 9 * * *"  # once daily at 9:00 AM
    VECTOR_SYNC_INTERVAL_SECONDS: int = 86400  # used when CRON not provided (daily)
    VECTOR_SYNC_BATCH_SIZE: int = 500
    VECTOR_SYNC_MAX_RETRIES: int = 3

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / _ENV_FILE),
        case_sensitive=True,
        extra="ignore",
    )

    def __repr_args__(self):
        for field_name, value in super().__repr_args__():
            if self._should_redact_field(field_name):
                yield field_name, self._redact_secret_value(value)
            else:
                yield field_name, value

    def model_dump(self, *args: Any, redact_secrets: bool = True, **kwargs: Any) -> dict[str, Any]:
        data = super().model_dump(*args, **kwargs)
        if not redact_secrets:
            return data
        return self._redact_mapping(data)

    def model_dump_redacted(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs.pop("redact_secrets", None)
        return self.model_dump(*args, redact_secrets=True, **kwargs)

    def safe_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.model_dump_redacted(*args, **kwargs)

    @classmethod
    def _redact_mapping(cls, data: dict[str, Any]) -> dict[str, Any]:
        return {
            field_name: (
                cls._redact_secret_value(value) if cls._should_redact_field(field_name) else value
            )
            for field_name, value in data.items()
        }

    @classmethod
    def _should_redact_field(cls, field_name: str) -> bool:
        return field_name in cls.SECRET_FIELD_NAMES

    @classmethod
    def _redact_secret_value(cls, value: Any) -> Any:
        if value is None or value == "":
            return value
        return cls.REDACTED_SECRET_VALUE


settings = Settings()  # type: ignore[call-arg]
