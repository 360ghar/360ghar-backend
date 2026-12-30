from __future__ import annotations

import asyncio
import logging
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import sentry_sdk
import sentry_sdk.integrations.fastapi
import yaml  # type: ignore[import-untyped, unused-ignore]
from dotenv import load_dotenv
from fastapi import Request
from fastapi.responses import Response
from sentry_sdk.integrations.logging import LoggingIntegration
from sqlalchemy import text

from app.config import settings
from app.core.db_resilience import is_transient_db_error
from app.core.logging import get_logger, setup_logging
from app.core.utils import utc_now_iso
from app.factory import create_app

load_dotenv()

# Configure logging
setup_logging()
logger = get_logger(__name__)


# Exact fixture messages from the test suite that must never reach Sentry if a
# DSN leaks into a test/dev process. Keep these specific — substring "boom"
# alone is too broad and could hide real errors.
_SENTRY_DROP_EXACT_MESSAGES = frozenset({
    "boom",
    "unexpected programming error",
    "sentry test error - this is intentional",
})
# Substrings that only appear on test mocks / intentional noise.
_SENTRY_DROP_SUBSTRINGS = (
    "magicmock",
    "name='mock.email'",
)


def _scrub_sentry_credentials(event, hint):
    """Remove credentials from exceptions and performance traces before transport."""
    request = event.get("request") or {}
    headers = request.get("headers")
    sensitive = any(path in str(request.get("url", "")) for path in ("/street-view", "/tours-host/", "/custom-domains/"))
    mcp_tool = "mcp.tool" in (event.get("tags") or {})
    if isinstance(headers, dict):
        for name in list(headers):
            normalized = name.lower()
            if normalized in {"x-google-access-token", "x-tour-host-secret"}:
                sensitive = True
            if normalized in {"authorization", "x-api-key", "x-google-access-token", "x-tour-host-secret"}:
                headers.pop(name)
    if sensitive:
        # The Google upload URL is a short-lived capability. Trace spans and
        # breadcrumbs can also contain provider URL parameters and frame locals.
        event.pop("spans", None)
    if sensitive or mcp_tool:
        event.pop("breadcrumbs", None)
        for entry in (event.get("exception") or {}).get("values") or []:
            if mcp_tool:
                # What the caller sent is in the text too, such as the values of a SQL
                # statement. The log keeps the full text.
                entry.pop("value", None)
            for frame in (entry.get("stacktrace") or {}).get("frames") or []:
                frame.pop("vars", None)
    return event


def _sentry_before_send(event, hint):
    """Filter test noise and strip sensitive headers from Sentry payloads.

    Production transient DB / pooler failures are intentionally NOT dropped
    here — capacity issues must stay visible. Test isolation is enforced by
    blanking ``SENTRY_DSN`` in ``tests/conftest.py`` and ``.env.test``.
    """
    _scrub_sentry_credentials(event, hint)

    user = event.get("user") or {}
    for field in ("email", "id", "username", "ip_address"):
        value = user.get(field)
        if value is not None and "magicmock" in str(value).lower():
            return None

    message_parts: list[str] = []
    if event.get("message"):
        message_parts.append(str(event["message"]))
    for entry in event.get("exception", {}).get("values") or []:
        if entry.get("value"):
            message_parts.append(str(entry["value"]))
        if entry.get("type"):
            message_parts.append(str(entry["type"]))
    combined = " ".join(message_parts).lower()

    # Exact message match (exception value alone).
    for part in message_parts:
        if part.strip().lower() in _SENTRY_DROP_EXACT_MESSAGES:
            return None
    if any(marker in combined for marker in _SENTRY_DROP_SUBSTRINGS):
        return None

    return event


# Initialize Sentry
if settings.SENTRY_DSN:
    sentry_integrations = [
        sentry_sdk.integrations.fastapi.FastApiIntegration(),
        LoggingIntegration(
            level=logging.WARNING,
            event_level=None,
        ),
    ]
    if settings.SENTRY_ENABLE_SQLALCHEMY_TRACING:
        from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

        sentry_integrations.append(SqlalchemyIntegration())

    traces_sample_rate = None
    if settings.SENTRY_ENABLE_TRACING:
        traces_sample_rate = (
            settings.SENTRY_TRACES_SAMPLE_RATE
            if settings.SENTRY_TRACES_SAMPLE_RATE is not None
            else 0.05
        )

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.ENVIRONMENT,
        traces_sample_rate=traces_sample_rate,
        send_default_pii=False,
        release=f"360ghar-backend@{settings.APP_VERSION}",
        before_send=_sentry_before_send,
        before_send_transaction=_scrub_sentry_credentials,
        integrations=sentry_integrations,
    )
    logger.info(
        "Sentry initialized",
        extra={
            "environment": settings.ENVIRONMENT,
            "tracing_enabled": settings.SENTRY_ENABLE_TRACING,
            "sqlalchemy_tracing_enabled": settings.SENTRY_ENABLE_SQLALCHEMY_TRACING,
        },
    )
else:
    logger.warning("Sentry DSN not configured - error tracking disabled")

# Create app using factory
app = create_app()


@app.get("/")
async def root():
    return {
        "message": "360Ghar Real Estate Platform API",
        "version": settings.APP_VERSION,
        "docs": f"{settings.API_V1_STR}/docs",
        "status": "running",
    }


@app.get("/health")
async def health_check(request: Request):
    """Liveness check that does not touch downstream dependencies.

    Always returns HTTP 200 so Railway healthchecks do not restart-loop on
    transient database/pooler pressure. When required startup degraded (e.g.
    Supavisor ECHECKOUTTIMEOUT), ``status`` is ``degraded`` but the process
    remains reachable. Use ``/ready`` for true DB readiness.
    """
    startup_degraded = bool(getattr(request.app.state, "startup_degraded", False))
    return {
        "status": "degraded" if startup_degraded else "healthy",
        "startup_degraded": startup_degraded,
        "timestamp": utc_now_iso(),
        "version": settings.APP_VERSION,
    }


@app.get("/ready")
async def readiness_check(response: Response):
    """Readiness check with database connectivity."""
    db_connected, db_status = await _probe_database_ready()
    if not db_connected:
        response.status_code = 503

    return {
        "status": "ready" if db_connected else "unready",
        "database": db_status,
        "timestamp": utc_now_iso(),
        "version": settings.APP_VERSION,
    }


async def _probe_database_ready() -> tuple[bool, str]:
    """Probe database connectivity for readiness checks.

    Hard-bounded so load balancers / clients never hang with 0 response bytes
    when the pooler is wedged. Prefer a fast ``unready`` over open waits.
    """
    # Outer bound for the entire probe (includes one optional transient retry).
    _READY_PROBE_BUDGET_S = 8.0
    try:
        from app.core.database import engine

        async with asyncio.timeout(_READY_PROBE_BUDGET_S):
            for _attempt in range(2):
                try:
                    async with engine.connect() as conn:
                        await conn.execute(text("SELECT 1"))
                    return True, "connected"
                except Exception as db_e:
                    if _attempt == 0 and is_transient_db_error(db_e):
                        logger.warning(
                            "Transient DB error on readiness check; retrying: %s",
                            db_e,
                        )
                        continue
                    logger.error("Database readiness check failed: %s", db_e)
                    return False, "disconnected"
    except TimeoutError:
        logger.error(
            "Database readiness check timed out after %.1fs",
            _READY_PROBE_BUDGET_S,
            extra={"event": "ready_probe_timeout"},
        )
        return False, "timeout"
    except Exception as e:
        logger.error("Readiness DB probe failed unexpectedly: %s", e)
    return False, "disconnected"


@app.get("/config")
async def get_config():
    """Get app configuration (non-sensitive)"""
    return {
        "api_version": settings.API_V1_STR,
        "environment": settings.ENVIRONMENT,
        "database": "SQLAlchemy + PostgreSQL",
        "auth": "Supabase",
        "features": [
            "User Authentication",
            "Property Discovery",
            "Location-based Search",
            "Swipe Functionality",
            "Visit Scheduling",
            "Short-stay Bookings",
            "Analytics",
        ],
    }


@app.get(f"{settings.API_V1_STR}/openapi.yaml")
async def get_openapi_yaml():
    """Download OpenAPI specification as YAML file"""
    openapi_json = app.openapi()
    yaml_str = yaml.dump(openapi_json, default_flow_style=False, sort_keys=False)
    return Response(
        content=yaml_str,
        media_type="application/x-yaml",
        headers={
            "Content-Disposition": "attachment; filename=360ghar-openapi-spec.yaml"
        },
    )


if settings.sentry_test_endpoint_enabled:

    @app.get("/debug-sentry", include_in_schema=False)
    async def trigger_sentry_error():
        """Trigger a test error for Sentry verification when explicitly enabled."""
        raise RuntimeError("Sentry test error - this is intentional")
