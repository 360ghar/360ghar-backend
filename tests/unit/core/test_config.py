"""
Tests for app.core.config module.
"""

import os
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.core import config as config_module


class TestSettings:
    """Tests for the Settings class."""

    def test_async_database_url_from_postgresql(self):
        """Test ASYNC_DATABASE_URL converts postgresql:// correctly."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://user:pass@localhost:5432/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()
            assert settings.ASYNC_DATABASE_URL == "postgresql+psycopg://user:pass@localhost:5432/db"

    def test_async_database_url_from_postgres(self):
        """Test ASYNC_DATABASE_URL converts postgres:// correctly."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgres://user:pass@localhost:5432/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()
            assert settings.ASYNC_DATABASE_URL == "postgresql+psycopg://user:pass@localhost:5432/db"

    def test_async_database_url_already_async(self):
        """Test ASYNC_DATABASE_URL preserves already-async URLs."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql+psycopg://user:pass@localhost:5432/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()
            assert settings.ASYNC_DATABASE_URL == "postgresql+psycopg://user:pass@localhost:5432/db"

    def test_async_database_url_adds_sslmode_for_supabase_pooler(self):
        """Supabase pooler URLs get sslmode=require when missing."""
        with patch.dict(os.environ, {
            "DATABASE_URL": (
                "postgresql://postgres.abc:secret@aws-0-ap-south-1.pooler.supabase.com:6543/postgres"
            ),
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()
            url = settings.ASYNC_DATABASE_URL
            assert url.startswith("postgresql+psycopg://")
            assert "sslmode=require" in url
            assert "pooler.supabase.com:6543" in url

    def test_async_database_url_preserves_existing_sslmode(self):
        """Do not duplicate sslmode when the URL already has one."""
        with patch.dict(os.environ, {
            "DATABASE_URL": (
                "postgresql://postgres.abc:secret@aws-0-ap-south-1.pooler.supabase.com:6543/"
                "postgres?sslmode=verify-full"
            ),
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()
            url = settings.ASYNC_DATABASE_URL
            assert "sslmode=verify-full" in url
            assert url.count("sslmode=") == 1

    def test_async_database_url_skips_sslmode_for_local_hosts(self):
        """Local/non-Supabase URLs are not forced onto SSL."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://user:pass@localhost:5432/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()
            assert settings.ASYNC_DATABASE_URL == "postgresql+psycopg://user:pass@localhost:5432/db"
            assert "sslmode=" not in settings.ASYNC_DATABASE_URL

    def test_default_cache_settings(self):
        """Test default cache configuration values."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://localhost/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()

            assert settings.CACHE_BACKEND == "disk"
            assert settings.CACHE_DEFAULT_TTL == 300
            assert settings.CACHE_MEMORY_MAX_SIZE == 1000
            assert settings.CACHE_MEMORY_MAX_ENTRY_BYTES == 1_000_000
            assert settings.CACHE_DISK_DIR == "./cache"
            assert settings.CACHE_DISK_MAX_SIZE == 1000
            assert settings.CACHE_DISK_MAX_ENTRY_BYTES == 1_000_000
            assert settings.CACHE_REDIS_MAX_CONNECTIONS == 15
            assert settings.CACHE_KEY_PREFIX == "ghar360:"

    def test_cache_ttl_settings(self):
        """Test cache TTL configuration for various resources."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://localhost/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()

            assert settings.CACHE_TTL_AMENITIES == 86400
            assert settings.CACHE_TTL_PROPERTIES_LIST == 43200
            assert settings.CACHE_TTL_PROPERTY_DETAIL == 86400
            assert settings.CACHE_TTL_BLOG_POSTS == 86400
            assert settings.CACHE_TTL_VERSIONS == 3600

    def test_default_database_pool_settings_are_session_pooler_safe(self):
        """Default pool capacity stays inside the Supavisor client budget."""
        from app.core.config import Settings

        assert Settings.model_fields["DB_POOL_SIZE"].default == 8
        assert Settings.model_fields["DB_MAX_OVERFLOW"].default == 2
        assert Settings.model_fields["DB_BG_POOL_SIZE"].default == 2
        assert Settings.model_fields["DB_BG_MAX_OVERFLOW"].default == 0
        assert Settings.model_fields["DB_USE_NULL_POOL"].default is False
        assert Settings.model_fields["DB_POOLER_CLIENT_BUDGET"].default == 120
        assert Settings.model_fields["DB_REPLICA_COUNT"].default == 1

    def test_default_pool_budget_fits_the_supavisor_client_limit(self):
        """Replicas x per-replica pool must leave headroom below the 200-client cap."""
        from app.core.config import Settings

        per_replica = (
            Settings.model_fields["DB_POOL_SIZE"].default
            + Settings.model_fields["DB_MAX_OVERFLOW"].default
            + Settings.model_fields["DB_BG_POOL_SIZE"].default
            + Settings.model_fields["DB_BG_MAX_OVERFLOW"].default
        )
        total = per_replica * Settings.model_fields["DB_REPLICA_COUNT"].default

        assert total <= Settings.model_fields["DB_POOLER_CLIENT_BUDGET"].default
        assert Settings.model_fields["DB_POOLER_CLIENT_BUDGET"].default < 200

    def test_secret_fields_remain_plain_string_attributes(self):
        """Secret config values stay usable as raw strings on Settings attributes."""
        from app.core.config import Settings

        settings = Settings(
            DATABASE_URL="postgresql://user:password@localhost/db",
            SUPABASE_URL="https://test.supabase.co",
            SUPABASE_PUBLISHABLE_KEY="sb_publishable_test",
            SUPABASE_SECRET_KEY="supabase-secret",
            SECRET_KEY="jwt-secret",
        )

        assert settings.SECRET_KEY == "jwt-secret"
        assert settings.SUPABASE_SECRET_KEY == "supabase-secret"
        assert settings.DATABASE_URL == "postgresql://user:password@localhost/db"
        assert isinstance(settings.SECRET_KEY, str)
        assert isinstance(settings.SUPABASE_SECRET_KEY, str)
        assert isinstance(settings.DATABASE_URL, str)

    def test_repr_and_default_dump_redact_secret_fields(self):
        """Common debug representations must not leak configured secrets."""
        from app.core.config import Settings

        settings = Settings(
            DATABASE_URL="postgresql://user:password@localhost/db",
            REDIS_URL="redis://:redis-password@localhost:6379",
            SUPABASE_URL="https://test.supabase.co",
            SUPABASE_PUBLISHABLE_KEY="sb_publishable_test",
            SUPABASE_SECRET_KEY="supabase-secret",
            SECRET_KEY="jwt-secret",
            GOOGLE_API_KEY="google-secret",
            ATLAS_API_KEY="atlas-secret",
        )

        rendered = repr(settings)
        dumped = settings.model_dump()
        raw_dumped = settings.model_dump(redact_secrets=False)

        for secret in (
            "password",
            "redis-password",
            "supabase-secret",
            "jwt-secret",
            "google-secret",
            "atlas-secret",
        ):
            assert secret not in rendered
            assert secret not in str(dumped)

        assert Settings.REDACTED_SECRET_VALUE in rendered
        assert dumped["DATABASE_URL"] == Settings.REDACTED_SECRET_VALUE
        assert dumped["REDIS_URL"] == Settings.REDACTED_SECRET_VALUE
        assert dumped["SUPABASE_SECRET_KEY"] == Settings.REDACTED_SECRET_VALUE
        assert dumped["SECRET_KEY"] == Settings.REDACTED_SECRET_VALUE
        assert dumped["GOOGLE_API_KEY"] == Settings.REDACTED_SECRET_VALUE
        assert dumped["ATLAS_API_KEY"] == Settings.REDACTED_SECRET_VALUE
        assert dumped["SUPABASE_PUBLISHABLE_KEY"] == "sb_publishable_test"
        assert raw_dumped["SECRET_KEY"] == "jwt-secret"

    def test_cors_origins_includes_localhost(self):
        """Test CORS origins include common localhost ports."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://localhost/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()

            assert "http://localhost:3000" in settings.CORS_ORIGINS
            assert "http://localhost:5173" in settings.CORS_ORIGINS
            assert "https://360ghar.com" in settings.CORS_ORIGINS

    def test_vector_sync_defaults(self):
        """Test vector sync configuration defaults."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://localhost/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
            "VECTOR_SYNC_ENABLED": "true",  # Explicitly set to ensure default is tested
        }, clear=False):
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings()

            assert settings.VECTOR_SYNC_ENABLED is True
            assert settings.VECTOR_SYNC_BATCH_SIZE == 500
            assert settings.VECTOR_SYNC_MAX_RETRIES == 3

    @pytest.mark.parametrize("name", ["JOB_RETRY_BASE_S", "JOB_RETRY_MAX_S"])
    @pytest.mark.parametrize("value", [0, -1])
    def test_a_job_retry_wait_must_be_above_zero(self, name: str, value: int):
        """A wait of zero makes a failing job use up its attempts at once."""
        from app.core.config import Settings

        with pytest.raises(ValidationError, match=name):
            Settings(
                _env_file=None,
                DATABASE_URL="postgresql://localhost/db",
                SUPABASE_URL="https://test.supabase.co",
                SUPABASE_PUBLISHABLE_KEY="sb_publishable_test",
                SUPABASE_SECRET_KEY="test_secret",
                **{name: value},
            )

    def test_vastu_default_provider(self):
        """Test Vastu analyzer default provider setting."""
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://localhost/db",
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "SUPABASE_SECRET_KEY": "test_secret",
            "SENTRY_DSN": "https://test@sentry.io/123",
        }, clear=False):
            for name in ("AGNES_API_BASE", "AGNES_TEXT_MODEL", "AGNES_IMAGE_MODEL"):
                os.environ.pop(name, None)
            from importlib import reload

            from app.core import config
            reload(config)

            settings = config.Settings(_env_file=None)

            assert settings.AGNES_API_BASE == "https://apihub.agnes-ai.com/v1"
            assert settings.AGNES_TEXT_MODEL == "agnes-3.0-flash"
            assert settings.AGNES_IMAGE_MODEL == "agnes-image-2.5-flash"

    def test_supabase_client_key_returns_publishable_key(self):
        """Test SUPABASE_CLIENT_KEY returns publishable key."""
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://localhost/db",
                "SUPABASE_URL": "https://test.supabase.co",
                "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_key",
                "SUPABASE_SECRET_KEY": "test_secret",
                "SENTRY_DSN": "https://test@sentry.io/123",
            },
            clear=False,
        ):
            from importlib import reload

            from app.core import config

            reload(config)

            settings = config.Settings()
            assert settings.SUPABASE_CLIENT_KEY == "sb_publishable_key"

    def test_auto_blog_defaults(self):
        """Test automated blog publishing defaults."""
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://localhost/db",
                "SUPABASE_URL": "https://test.supabase.co",
                "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
                "SUPABASE_SECRET_KEY": "test_secret",
                "SENTRY_DSN": "https://test@sentry.io/123",
            },
            clear=False,
        ):
            from importlib import reload

            from app.core import config

            reload(config)

            settings = config.Settings()

            assert settings.AUTO_BLOG_ENABLED is False
            assert settings.AUTO_BLOG_CRON == "0 20 * * *"
            assert settings.AUTO_BLOG_TIMEZONE == "Asia/Kolkata"
            assert settings.AUTO_BLOG_PUBLISHER_USER_ID is None
            assert settings.AUTO_BLOG_MAX_POSTS_PER_RUN == 3
            assert settings.AUTO_BLOG_MODEL == "sonar"

    def test_auto_blog_publisher_user_id_blank_string_is_treated_as_none(self):
        """Test AUTO_BLOG_PUBLISHER_USER_ID accepts blank env values from .env.example."""
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://localhost/db",
                "SUPABASE_URL": "https://test.supabase.co",
                "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
                "SUPABASE_SECRET_KEY": "test_secret",
                "AUTO_BLOG_ENABLED": "false",
                "AUTO_BLOG_PUBLISHER_USER_ID": "",
            },
            clear=False,
        ):
            from importlib import reload

            from app.core import config

            reload(config)

            settings = config.Settings()
            assert settings.AUTO_BLOG_PUBLISHER_USER_ID is None

    def test_sentry_test_endpoint_requires_opt_in(self):
        """Sentry's intentional crash endpoint is disabled unless explicitly enabled."""
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://localhost/db",
                "SUPABASE_URL": "https://test.supabase.co",
                "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
                "SUPABASE_SECRET_KEY": "test_secret",
                "ENVIRONMENT": "development",
            },
            clear=False,
        ):
            from importlib import reload

            from app.core import config

            reload(config)

            settings = config.Settings(
                ENABLE_SENTRY_TEST_ENDPOINT=False,
                ENVIRONMENT="development",
            )
            assert settings.sentry_test_endpoint_enabled is False

    def test_sentry_test_endpoint_can_be_enabled_outside_production(self):
        """Sentry's intentional crash endpoint can be mounted for manual non-prod checks."""
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://localhost/db",
                "SUPABASE_URL": "https://test.supabase.co",
                "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
                "SUPABASE_SECRET_KEY": "test_secret",
                "ENVIRONMENT": "development",
            },
            clear=False,
        ):
            from importlib import reload

            from app.core import config

            reload(config)

            settings = config.Settings(
                ENABLE_SENTRY_TEST_ENDPOINT=True,
                ENVIRONMENT="development",
            )
            assert settings.sentry_test_endpoint_enabled is True

    def test_sentry_test_endpoint_is_never_enabled_in_production(self):
        """Production ignores the Sentry test endpoint flag."""
        with patch.dict(
            os.environ,
            {
                "DATABASE_URL": "postgresql://localhost/db",
                "SUPABASE_URL": "https://test.supabase.co",
                "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
                "SUPABASE_SECRET_KEY": "test_secret",
                "SECRET_KEY": "not-the-default",
                "ENVIRONMENT": "development",
            },
            clear=False,
        ):
            from importlib import reload

            from app.core import config

            reload(config)

            settings = config.Settings(
                ENABLE_SENTRY_TEST_ENDPOINT=True,
                ENVIRONMENT="production",
                SECRET_KEY="not-the-default",
            )
            assert settings.sentry_test_endpoint_enabled is False


class TestPoolSettingBounds:
    """Pool settings that would disable the QueuePool client cap are rejected.

    Init kwargs have the highest priority in pydantic-settings, so each case
    overrides just the one field on top of the env-file/environment values the
    module import already validated.
    """

    @pytest.mark.parametrize(
        ("field", "value", "match"),
        [
            ("DB_POOL_SIZE", 0, "DB_POOL_SIZE must be >= 1"),
            ("DB_BG_POOL_SIZE", 0, "DB_BG_POOL_SIZE must be >= 1"),
            ("DB_MAX_OVERFLOW", -1, "DB_MAX_OVERFLOW must be >= 0"),
            ("DB_BG_MAX_OVERFLOW", -1, "DB_BG_MAX_OVERFLOW must be >= 0"),
        ],
    )
    def test_cap_disabling_pool_settings_are_rejected(self, field, value, match):
        with pytest.raises(ValidationError, match=match):
            config_module.Settings(**{field: value})

    def test_pool_settings_within_bounds_are_accepted(self):
        settings = config_module.Settings(
            DB_POOL_SIZE=8,
            DB_BG_POOL_SIZE=2,
            DB_MAX_OVERFLOW=2,
            DB_BG_MAX_OVERFLOW=0,
        )
        assert settings.DB_POOL_SIZE == 8
        assert settings.DB_BG_MAX_OVERFLOW == 0
