"""
360Ghar Backend Test Suite - Main Configuration

This is the main conftest.py providing:
- PostgreSQL database fixtures with transaction rollback
- Authentication fixtures (user, agent, admin)
- Test client fixtures for API testing
- External service mocking setup
"""

import os

# Disable Sentry before any app import can read SENTRY_DSN from .env.* and
# ship intentional test exceptions (boom, ECHECKOUTTIMEOUT fixtures, MagicMock
# users) to the production project.
os.environ["SENTRY_DSN"] = ""
os.environ.setdefault("ENVIRONMENT", "test")

from collections.abc import AsyncGenerator, Iterator
from unittest.mock import patch

import hypothesis
import pytest
import pytest_asyncio
import sentry_sdk
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    create_async_engine,
)
from sqlalchemy.pool import NullPool
from starlette.datastructures import State

# Ensure no leftover client from a prior import of app.main in this process.
sentry_sdk.init(dsn=None)

# Import all models to ensure they're registered with SQLAlchemy.
# Late on purpose: sentry_sdk.init above must run before app code loads.
import app.models  # noqa: E402, F401
from app.core.database import Base  # noqa: E402
from app.core.utils import utc_now_iso  # noqa: E402
from app.factory import create_app  # noqa: E402

# =============================================================================
# Shared SQL

# PL/pgSQL block that drops all non-extension-owned tables in the public schema.
_DROP_NON_EXTENSION_TABLES = text(
    "DO $$ DECLARE r RECORD; "
    "BEGIN "
    "FOR r IN ("
    "  SELECT tablename FROM pg_tables "
    "  WHERE schemaname = 'public' "
    "  AND tablename NOT IN ("
    "    SELECT c.relname FROM pg_depend d "
    "    JOIN pg_extension e ON d.refobjid = e.oid "
    "    JOIN pg_class c ON d.objid = c.oid "
    "    WHERE d.deptype = 'e' AND c.relkind = 'r'"
    "  )"
    ") LOOP "
    "EXECUTE 'DROP TABLE IF EXISTS public.' || quote_ident(r.tablename) || ' CASCADE'; "
    "END LOOP; END $$;"
)

# PL/pgSQL block that drops all non-extension-owned enum types in the public
# schema. Without it, create_all keeps an enum type from an earlier model
# version (checkfirst sees the name), so a label added to a Python enum never
# reaches the test database.
_DROP_NON_EXTENSION_ENUMS = text(
    "DO $$ DECLARE r RECORD; "
    "BEGIN "
    "FOR r IN ("
    "  SELECT t.typname FROM pg_type t "
    "  JOIN pg_namespace n ON n.oid = t.typnamespace "
    "  WHERE n.nspname = 'public' AND t.typtype = 'e' "
    "  AND t.oid NOT IN ("
    "    SELECT d.objid FROM pg_depend d "
    "    JOIN pg_extension e ON d.refobjid = e.oid "
    "    WHERE d.deptype = 'e'"
    "  )"
    ") LOOP "
    "EXECUTE 'DROP TYPE IF EXISTS public.' || quote_ident(r.typname) || ' CASCADE'; "
    "END LOOP; END $$;"
)

# =============================================================================
# Configuration
# =============================================================================

# Test database URL - defaults to local PostgreSQL
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://test_user:test_password@localhost:5432/test_db",
)

# Check if we're running in CI environment
IS_CI = os.getenv("CI", "false").lower() == "true"

# Hypothesis picks its own "ci" profile in CI (fixed examples, no time limit per example).
# Elsewhere keep random examples, but no limit either: a busy machine is not a failure.
hypothesis.settings.register_profile("local", deadline=None)
if not IS_CI:
    hypothesis.settings.load_profile("local")


# =============================================================================
# Database Fixtures
# =============================================================================


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def test_engine():
    """
    Create the test database engine (session-scoped for performance).

    Creates all tables at the start of the test session and drops them
    at the end. Uses NullPool for compatibility with pgbouncer and
    to avoid connection pooling issues in tests.
    """
    engine = create_async_engine(
        TEST_DATABASE_URL,
        echo=False,
        poolclass=NullPool,
        connect_args={"prepare_threshold": None},
    )

    # Ensure required extensions exist (idempotent; must run before drop_all
    # because dropping tables doesn't remove extensions, and creating them
    # after a fresh schema is very slow for PostGIS).
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))

    # Drop all application tables for a clean slate (raw SQL handles circular FK
    # deps).  Exclude extension-owned tables (e.g. PostGIS's spatial_ref_sys)
    # because they cannot be dropped while the extension is installed.
    async with engine.begin() as conn:
        await conn.execute(_DROP_NON_EXTENSION_TABLES)
        await conn.execute(_DROP_NON_EXTENSION_ENUMS)
        await conn.run_sync(Base.metadata.create_all)

    yield engine

    # Cleanup: drop application tables only (keep extensions for faster re-runs)
    async with engine.begin() as conn:
        await conn.execute(_DROP_NON_EXTENSION_TABLES)

    await engine.dispose()


@pytest_asyncio.fixture(scope="function")
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    """
    Create a test database session with automatic transaction rollback.

    Each test function gets its own session wrapped in a transaction
    that is rolled back at the end of the test, ensuring test isolation.

    Uses connection-level transaction with savepoint pattern for proper
    isolation between tests.
    """
    # Create a new connection for this test
    connection = await test_engine.connect()

    # Start a transaction that we'll rollback at the end
    transaction = await connection.begin()

    # Create a session bound to this connection
    session = AsyncSession(
        bind=connection,
        expire_on_commit=False,
        autoflush=False,
    )

    # Start a nested transaction (savepoint) for the actual test
    await connection.begin_nested()

    @event.listens_for(session.sync_session, "after_transaction_end")
    def restart_savepoint(session_sync, transaction_inner):
        """Restart the savepoint when a transaction ends."""
        if transaction_inner.nested and not transaction_inner._parent.nested:
            # Expired savepoint, create a new one
            connection.sync_connection.begin_nested()

    try:
        yield session
    finally:
        # Close the session
        await session.close()

        # Rollback the transaction (this discards all changes)
        await transaction.rollback()

        # Close the connection
        await connection.close()


# NOTE: Removed legacy aliases `db` and `test_db` — use `db_session` directly.
# If you see NameError for `db` or `test_db`, replace with `db_session`.


# =============================================================================
# Application Fixtures
# =============================================================================


@pytest.fixture(scope="session")
def _shared_app() -> FastAPI:
    """
    The application, built once: building it takes over a second.

    Also adds root-level endpoints that are defined in app/main.py
    but not in the factory.
    """
    from app.config import settings

    app = create_app(testing=True)

    # Add root-level endpoints that are normally in main.py
    @app.get("/")
    async def root():
        return {
            "message": "360Ghar Real Estate Platform API",
            "version": "2.0.0",
            "docs": f"{settings.API_V1_STR}/docs",
            "status": "running",
        }

    @app.get("/health")
    async def health_check():
        return {
            "status": "healthy",
            "database": "connected",
            "timestamp": utc_now_iso(),
            "version": "2.0.0",
        }

    return app


@pytest.fixture
def test_app(_shared_app: FastAPI, db_session: AsyncSession) -> Iterator[FastAPI]:
    """
    The shared application with this test's own overrides.

    Overrides the database dependency to use the test session,
    ensuring all database operations in tests use the same
    transaction that will be rolled back.

    A test may change only ``dependency_overrides`` and ``state``; both are
    replaced for each test. A test that needs another app (its own settings,
    routes or middleware) must call ``create_app`` itself.
    """
    from app.core.database import get_db

    async def override_get_db():
        yield db_session

    _shared_app.dependency_overrides = {get_db: override_get_db}
    _shared_app.state = State()

    yield _shared_app

    _shared_app.dependency_overrides = {}


@pytest_asyncio.fixture(scope="function")
async def client(test_app) -> AsyncGenerator[AsyncClient, None]:
    """
    Create an async HTTP client for API testing.

    Uses httpx's ASGI transport to make requests directly to the
    application without needing a running server.
    """
    transport = ASGITransport(app=test_app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        timeout=60.0,
    ) as ac:
        yield ac


# =============================================================================
# Load Fixtures from Submodules
# =============================================================================

# Register fixture plugins from submodules
pytest_plugins = [
    "tests.fixtures.auth",
    "tests.fixtures.mocks",
    "tests.fixtures.data",
    "tests.fixtures.content",
]


@pytest.fixture(autouse=True)
def _fresh_global_cache_manager() -> Iterator[None]:
    """Give each test a new global cache manager (``app.core.cache.get_cache_manager``).

    Tests do not run the app lifespan, so the cache is never connected. With
    ``SERVERLESS_ENABLED`` false (CI has no ``.env.test``), the manager then
    serves its in-memory fallback, which lives for the whole process. Without a
    reset, a page that one test caches (for example the anonymous property list,
    TTL 12 h) is served to a later test with the same filters.
    """
    from app.core.cache import reset_cache_manager

    reset_cache_manager()
    yield
    reset_cache_manager()


@pytest_asyncio.fixture(autouse=True)
async def _isolated_rate_limit_cache():
    """Give each test its own rate-limit counters and a set Agnes key.

    A shared Redis keeps counters across tests (CI), so per-IP limits would trip
    unrelated tests. Tests that need a specific cache patch it themselves.
    """
    from app.config import settings
    from app.core.cache.backends.memory import InMemoryCacheBackend
    from app.core.cache.manager import CacheManager

    cache = CacheManager(backend=InMemoryCacheBackend(max_size=1000, default_ttl=60))
    await cache.connect()
    key = settings.AGNES_AI_API_KEY or "test-agnes-key"
    with (
        patch("app.middleware.rate_limit.get_cache_manager", return_value=cache),
        patch("app.api.api_v1.endpoints.public.get_cache_manager", return_value=cache),
        patch.object(settings, "AGNES_AI_API_KEY", key),
    ):
        yield


@pytest.fixture
def reviewed_tour(monkeypatch):
    """Unit fixture for legacy tests of the state transition after a review."""
    from app.services.tour import delivery

    async def reviewed(db, tour):
        return tour, None

    monkeypatch.setattr(delivery, "review", reviewed)
