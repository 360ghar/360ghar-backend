"""
Tests for user service module.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BaseAPIException
from app.models.enums import UserRole
from app.models.users import User


class TestGetUserByPhone:
    """Tests for get_user_by_phone function."""

    @pytest.mark.asyncio
    async def test_get_user_by_phone_found(self, db_session: AsyncSession, test_user):
        """Test finding user by phone number."""
        from app.services.user import get_user_by_phone

        result = await get_user_by_phone(db_session, test_user.phone)

        assert result is not None
        assert result.id == test_user.id
        assert result.phone == test_user.phone

    @pytest.mark.asyncio
    async def test_get_user_by_phone_not_found(self, db_session: AsyncSession):
        """Test when user not found by phone."""
        from app.services.user import get_user_by_phone

        result = await get_user_by_phone(db_session, "+919999999999")

        assert result is None


class TestGetUserByEmail:
    """Tests for get_user_by_email function."""

    @pytest.mark.asyncio
    async def test_get_user_by_email_found(self, db_session: AsyncSession, test_user):
        """Test finding user by email."""
        from app.services.user import get_user_by_email

        result = await get_user_by_email(db_session, test_user.email)

        assert result is not None
        assert result.id == test_user.id
        assert result.email == test_user.email

    @pytest.mark.asyncio
    async def test_get_user_by_email_not_found(self, db_session: AsyncSession):
        """Test when user not found by email."""
        from app.services.user import get_user_by_email

        result = await get_user_by_email(db_session, "nonexistent@example.com")

        assert result is None


class TestGetUserBySupabaseId:
    """Tests for get_user_by_supabase_id function."""

    @pytest.mark.asyncio
    async def test_get_user_by_supabase_id_found(self, db_session: AsyncSession, test_user):
        """Test finding user by Supabase ID."""
        from app.services.user import get_user_by_supabase_id

        result = await get_user_by_supabase_id(db_session, test_user.supabase_user_id)

        assert result is not None
        assert result.id == test_user.id

    @pytest.mark.asyncio
    async def test_get_user_by_supabase_id_not_found(self, db_session: AsyncSession):
        """Test when user not found by Supabase ID."""
        from app.services.user import get_user_by_supabase_id

        result = await get_user_by_supabase_id(db_session, str(uuid.uuid4()))

        assert result is None


class TestGetOrCreateUserFromSupabase:
    """Tests for get_or_create_user_from_supabase function."""

    @pytest.mark.asyncio
    async def test_get_existing_user_by_supabase_id(self, db_session: AsyncSession, test_user):
        """Test getting existing user by Supabase ID."""
        from app.services.user import get_or_create_user_from_supabase

        supabase_data = {
            "id": test_user.supabase_user_id,
            "phone": test_user.phone,
            "email": test_user.email,
            "email_verified": True,
            "user_metadata": {"full_name": test_user.full_name},
        }

        result = await get_or_create_user_from_supabase(db_session, supabase_data)

        assert result is not None
        assert result.id == test_user.id

    @pytest.mark.asyncio
    async def test_existing_active_user_skips_advisory_lock(self):
        """Existing active users return on the fast path without taking the lock."""
        from app.services.user import get_or_create_user_from_supabase

        db = AsyncMock(spec=AsyncSession)
        existing = MagicMock()
        existing.id = 1
        existing.is_active = True
        # Already fully verified so upgrade helper is a no-op (no flush).
        existing.email_verified = True
        existing.phone_verified = True
        existing.is_verified = True

        with patch(
            "app.services.user.get_user_by_supabase_id",
            new=AsyncMock(return_value=existing),
        ):
            result = await get_or_create_user_from_supabase(
                db,
                {
                    "id": str(uuid.uuid4()),
                    "phone": "+919111222333",
                    "email": None,
                    "phone_verified": True,
                    "email_confirmed_at": None,
                    "user_metadata": {},
                },
            )

        assert result is existing
        db.execute.assert_not_awaited()
        db.flush.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_existing_active_user_upgrades_verification_flags(self):
        """Hot path still upgrades email/phone/is_verified when payload advances them."""
        from app.services.user import get_or_create_user_from_supabase

        db = AsyncMock(spec=AsyncSession)
        existing = MagicMock()
        existing.id = 1
        existing.is_active = True
        existing.email = "later@example.com"  # same as the token: no email sync query
        existing.email_verified = False
        existing.phone_verified = False
        existing.is_verified = False

        with patch(
            "app.services.user.get_user_by_supabase_id",
            new=AsyncMock(return_value=existing),
        ):
            result = await get_or_create_user_from_supabase(
                db,
                {
                    "id": str(uuid.uuid4()),
                    "phone": "+919111222333",
                    "email": "later@example.com",
                    "email_verified": True,
                    "phone_verified": True,
                    "email_confirmed_at": "2025-01-01T00:00:00Z",
                    "user_metadata": {},
                },
            )

        assert result is existing
        assert existing.email_verified is True
        assert existing.phone_verified is True
        assert existing.is_verified is True
        db.flush.assert_awaited()
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_existing_active_user_does_not_downgrade_verification(self):
        """Missing/false verification claims must not clear already-verified flags."""
        from app.services.user import get_or_create_user_from_supabase

        db = AsyncMock(spec=AsyncSession)
        existing = MagicMock()
        existing.id = 1
        existing.is_active = True
        existing.email_verified = True
        existing.phone_verified = True
        existing.is_verified = True

        with patch(
            "app.services.user.get_user_by_supabase_id",
            new=AsyncMock(return_value=existing),
        ):
            result = await get_or_create_user_from_supabase(
                db,
                {
                    "id": str(uuid.uuid4()),
                    "phone": "+919111222333",
                    "email": "user@example.com",
                    # JWT often omits confirmed_at / verified flags entirely
                    "email_confirmed_at": None,
                    "user_metadata": {},
                },
            )

        assert result is existing
        assert existing.email_verified is True
        assert existing.phone_verified is True
        assert existing.is_verified is True
        db.flush.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_create_new_user(self, db_session: AsyncSession):
        """Test creating new user from Supabase data."""
        from app.services.user import get_or_create_user_from_supabase

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "phone": "+919111222333",
            "email": "newuser@example.com",
            "email_verified": True,
            # A confirmed email always carries email_confirmed_at from
            # /auth/v1/user; only then is it persisted to the unique column.
            "email_confirmed_at": "2025-01-01T00:00:00Z",
            "user_metadata": {"full_name": "New User"},
        }

        result = await get_or_create_user_from_supabase(db_session, supabase_data)

        assert result is not None
        assert result.supabase_user_id == new_supabase_id
        assert result.phone == "+919111222333"
        assert result.email == "newuser@example.com"

    @pytest.mark.asyncio
    async def test_link_existing_user_by_phone(self, db_session: AsyncSession, test_user):
        """Test linking existing user by phone to new Supabase ID."""
        from app.services.user import get_or_create_user_from_supabase

        # Create user without Supabase ID
        user_without_supabase = User(
            supabase_user_id=str(uuid.uuid4()),
            phone="+919444555666",
            email="existing@example.com",
            full_name="Existing User",
            role=UserRole.user.value,
            is_active=True,
        )
        db_session.add(user_without_supabase)
        await db_session.flush()

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "phone": "+919444555666",
            "phone_confirmed_at": "2025-01-01T00:00:00Z",
            "email": "existing@example.com",
            "email_verified": True,
            "user_metadata": {},
        }

        result = await get_or_create_user_from_supabase(db_session, supabase_data)

        assert result is not None
        assert result.phone == "+919444555666"

    @pytest.mark.asyncio
    async def test_concurrent_create_serializes_via_advisory_lock(self):
        """The create path acquires a per-supabase_user_id advisory lock.

        Why this matters: right after login the frontend fires several
        authenticated requests in parallel (profile + auth-state); two of them
        can both reach the create branch and INSERT the same new row. The
        loser's flush raises IntegrityError, and reconciliation can't see the
        winner's still-uncommitted row (READ COMMITTED; commit happens only at
        request end via get_db) → it re-raises → a spurious 401 → the frontend
        login loop. The advisory lock serializes them so the loser sees the
        committed row.

        We can't reproduce a live two-session race in this harness: the loser
        would block on the lock until the winner's transaction commits, which
        never happens inside ``get_or_create`` (flush only, no commit), so the
        test would hang. Instead we assert the lock is acquired after the
        initial fast-path miss, with the correct key, before the locked re-check
        and create path. The reconciliation safety net is covered by
        ``test_integrity_error_reconciles_by_supabase_id``.
        """
        from app.services.user import get_or_create_user_from_supabase

        supabase_id = str(uuid.uuid4())
        db = AsyncMock(spec=AsyncSession)
        db.flush = AsyncMock()
        db.refresh = AsyncMock()

        with (
            patch(
                "app.services.user.get_user_by_supabase_id", new_callable=AsyncMock
            ) as mock_by_sb,
            patch("app.services.user.get_user_by_email", new_callable=AsyncMock) as mock_by_email,
            patch("app.services.user.get_user_by_phone", new_callable=AsyncMock) as mock_by_phone,
        ):
            mock_by_sb.return_value = None
            mock_by_email.return_value = None
            mock_by_phone.return_value = None

            supabase_data = {
                "id": supabase_id,
                "phone": "+919111222333",
                "email": None,
                "phone_verified": True,
                "email_confirmed_at": None,
                "user_metadata": {},
            }
            await get_or_create_user_from_supabase(db, supabase_data)

        # The first direct DB statement is the transaction-scoped advisory lock,
        # keyed on the supabase id, after the initial fast-path miss.
        first = db.execute.call_args_list[0]
        assert "pg_advisory_xact_lock" in str(first.args[0])
        assert "hashtext" in str(first.args[0])
        assert first.args[1] == {"sid": supabase_id}
        assert mock_by_sb.await_count == 2


class TestEmailLinkedIdentity:
    """Tests for the email-linked, multi-method identity model."""

    @pytest.mark.asyncio
    async def test_link_by_verified_email(self, db_session: AsyncSession):
        """Verified email in the token links to the existing local row."""
        from app.services.user import get_or_create_user_from_supabase

        existing = User(
            supabase_user_id=str(uuid.uuid4()),
            email="linkme@example.com",
            phone=None,
            full_name="Link Me",
            role=UserRole.user.value,
            is_active=True,
            email_verified=True,
        )
        db_session.add(existing)
        await db_session.flush()
        existing_id = existing.id

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "email": "linkme@example.com",
            "phone": None,
            "email_verified": True,
            "email_confirmed_at": "2025-01-01T00:00:00Z",
            "user_metadata": {},
        }

        # The stored email is confirmed by its own identity (auth.users).
        with patch("app.services.user._supabase_confirms_email", new=AsyncMock(return_value=True)):
            result = await get_or_create_user_from_supabase(db_session, supabase_data)

        # Same local row, repointed to the new supabase id.
        assert result.id == existing_id
        assert result.supabase_user_id == new_supabase_id

    @pytest.mark.asyncio
    async def test_refuse_link_on_unverified_email(self, db_session: AsyncSession):
        """Unverified email must NOT link; a new row is created instead."""
        from app.services.user import get_or_create_user_from_supabase

        existing = User(
            supabase_user_id=str(uuid.uuid4()),
            email="noverify@example.com",
            phone=None,
            full_name="No Verify",
            role=UserRole.user.value,
            is_active=True,
            email_verified=True,
        )
        db_session.add(existing)
        await db_session.flush()
        existing_id = existing.id
        existing_supabase_id = existing.supabase_user_id

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "email": "noverify@example.com",
            "phone": None,
            # Email present but NOT confirmed → must not link by email.
            "email_verified": False,
            "email_confirmed_at": None,
            "user_metadata": {},
        }

        result = await get_or_create_user_from_supabase(db_session, supabase_data)

        # A new row keyed on the new supabase id; the existing row is untouched.
        assert result.supabase_user_id == new_supabase_id
        assert result.id != existing_id
        # Unverified incoming email is NOT persisted (would collide with unique key).
        assert result.email is None

        refreshed = await db_session.get(User, existing_id)
        assert refreshed.supabase_user_id == existing_supabase_id

    @pytest.mark.asyncio
    async def test_phone_verified_unconfirmed_email_not_persisted(self, db_session: AsyncSession):
        """A phone-verified user with an UNCONFIRMED email must NOT have that
        email persisted/linked.

        Regression guard: the aggregate ``email_verified`` flag is True when
        EITHER channel is confirmed. For a phone-verified user carrying an
        unconfirmed email, the email-linking decision must be driven SOLELY by
        ``email_confirmed_at`` (here None), so the unconfirmed email is never
        written to the unique email column.
        """
        from app.services.user import get_or_create_user_from_supabase

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "email": "unconfirmed@example.com",
            "phone": "+919000000099",
            # Aggregate flag is True (phone is confirmed), but the EMAIL itself
            # is NOT confirmed → email must not be persisted.
            "email_verified": True,
            "phone_verified": True,
            "email_confirmed_at": None,
            "phone_confirmed_at": "2025-01-01T00:00:00Z",
            "user_metadata": {},
        }

        result = await get_or_create_user_from_supabase(db_session, supabase_data)

        assert result.supabase_user_id == new_supabase_id
        assert result.phone == "+919000000099"
        assert result.phone_verified is True
        # The unconfirmed email is NOT persisted into the unique email column.
        assert result.email is None

    @pytest.mark.asyncio
    async def test_verified_google_over_unverified_local(self, db_session: AsyncSession):
        """A verified-email Google login links to a local row that has the email."""
        from app.services.user import get_or_create_user_from_supabase

        existing = User(
            supabase_user_id=str(uuid.uuid4()),
            email="google@example.com",
            phone="+919000000001",
            full_name="Google User",
            role=UserRole.user.value,
            is_active=True,
            email_verified=False,
        )
        db_session.add(existing)
        await db_session.flush()
        existing_id = existing.id

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "email": "google@example.com",
            "phone": None,
            "email_verified": True,
            "email_confirmed_at": "2025-01-01T00:00:00Z",
            "user_metadata": {"full_name": "Google User"},
        }

        with patch("app.services.user._supabase_confirms_email", new=AsyncMock(return_value=True)):
            result = await get_or_create_user_from_supabase(db_session, supabase_data)

        assert result.id == existing_id
        assert result.supabase_user_id == new_supabase_id
        # Verification mirrored from the verified token.
        assert result.email_verified is True

    @pytest.mark.asyncio
    async def test_phone_backfill_conflict_skip(self, db_session: AsyncSession):
        """When linking by email, an incoming phone that already belongs to a
        DIFFERENT user is not force-written (no duplicate-phone violation)."""
        from app.services.user import get_or_create_user_from_supabase

        # User A owns the phone.
        owner_phone = "+919000000010"
        user_a = User(
            supabase_user_id=str(uuid.uuid4()),
            email="a@example.com",
            phone=owner_phone,
            role=UserRole.user.value,
            is_active=True,
            email_verified=True,
        )
        # User B has the email we will link by, and no phone.
        user_b = User(
            supabase_user_id=str(uuid.uuid4()),
            email="b@example.com",
            phone=None,
            role=UserRole.user.value,
            is_active=True,
            email_verified=True,
        )
        db_session.add_all([user_a, user_b])
        await db_session.flush()
        user_b_id = user_b.id

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "email": "b@example.com",
            # Phone collides with user A — backfill onto B would violate unique.
            "phone": owner_phone,
            "phone_confirmed_at": "2025-01-01T00:00:00Z",
            "email_verified": True,
            "email_confirmed_at": "2025-01-01T00:00:00Z",
            "user_metadata": {},
        }

        # Linking by verified email finds B first (B has no phone, so it would
        # try to backfill the colliding phone). We assert it does NOT corrupt
        # the data: B keeps no phone or the flush reconciles without raising.
        with patch("app.services.user._supabase_confirms_email", new=AsyncMock(return_value=True)):
            result = await get_or_create_user_from_supabase(db_session, supabase_data)

        assert result.id == user_b_id
        assert result.supabase_user_id == new_supabase_id
        # B did not steal A's phone.
        refreshed_a = await db_session.get(User, user_a.id)
        assert refreshed_a.phone == owner_phone

    @pytest.mark.asyncio
    async def test_legacy_duplicate_repoint(self, db_session: AsyncSession):
        """A legacy row found by phone is repointed, not duplicated."""
        from app.services.user import get_or_create_user_from_supabase

        legacy = User(
            supabase_user_id=str(uuid.uuid4()),
            email=None,
            phone="+919000000020",
            full_name="Legacy",
            role=UserRole.user.value,
            is_active=True,
        )
        db_session.add(legacy)
        await db_session.flush()
        legacy_id = legacy.id

        new_supabase_id = str(uuid.uuid4())
        supabase_data = {
            "id": new_supabase_id,
            "email": None,
            "phone": "+919000000020",
            "phone_verified": True,
            "phone_confirmed_at": "2025-01-01T00:00:00Z",
            "user_metadata": {},
        }

        result = await get_or_create_user_from_supabase(db_session, supabase_data)

        assert result.id == legacy_id
        assert result.supabase_user_id == new_supabase_id
        assert result.phone_verified is True

    @pytest.mark.asyncio
    async def test_integrity_error_reconciles_by_supabase_id(self):
        """IntegrityError on flush reconciles by supabase_user_id."""
        from app.services.user import get_or_create_user_from_supabase

        supabase_id = str(uuid.uuid4())
        reconciled = User(
            id=99,
            supabase_user_id=supabase_id,
            email="recon@example.com",
            phone="+919000000030",
            role=UserRole.user.value,
            is_active=True,
        )

        db = AsyncMock(spec=AsyncSession)
        # Fast-path and locked lookups both miss, then rollback reconciliation
        # finds the row that won the concurrent insert race.
        db.flush.side_effect = [IntegrityError("dup", None, Exception("dup")), None]

        with (
            patch(
                "app.services.user.get_user_by_supabase_id", new_callable=AsyncMock
            ) as mock_by_sb,
            patch("app.services.user.get_user_by_email", new_callable=AsyncMock) as mock_by_email,
            patch("app.services.user.get_user_by_phone", new_callable=AsyncMock) as mock_by_phone,
        ):
            mock_by_sb.side_effect = [None, None, reconciled]
            mock_by_email.return_value = None
            mock_by_phone.return_value = None

            supabase_data = {
                "id": supabase_id,
                "email": "recon@example.com",
                "phone": "+919000000030",
                "email_verified": True,
                "email_confirmed_at": "2025-01-01T00:00:00Z",
                "user_metadata": {},
            }

            result = await get_or_create_user_from_supabase(db, supabase_data)

        assert result is reconciled
        db.rollback.assert_awaited()


class TestSetLastAuthMethod:
    """Tests for set_last_auth_method helper."""

    @pytest.mark.asyncio
    async def test_records_method_and_timestamp(self, db_session: AsyncSession, test_user):
        from app.models.enums import AuthMethod
        from app.services.user import set_last_auth_method

        result = await set_last_auth_method(db_session, test_user, AuthMethod.google)

        assert result.last_auth_method == AuthMethod.google.value
        assert result.last_auth_method_at is not None

    @pytest.mark.asyncio
    async def test_records_apple_method(self, db_session: AsyncSession, test_user):
        """Sign in with Apple is a valid last_auth_method (DB CHECK allows it)."""
        from app.models.enums import AuthMethod
        from app.services.user import set_last_auth_method

        result = await set_last_auth_method(db_session, test_user, AuthMethod.apple)

        assert result.last_auth_method == AuthMethod.apple.value
        assert result.last_auth_method_at is not None


class TestGetIdentifierStatus:
    """Tests for get_identifier_status (direct auth.users query).

    The service now reads Supabase's auth.users directly. We mock the DB
    session's execute() so result.mappings().first() returns the desired row
    (or None), and assert the derived status + the bound params.
    """

    def _fake_db(self, row=None, *, execute_exc=None) -> AsyncMock:
        """Build an AsyncSession mock whose execute().mappings().first() returns row."""
        db = AsyncMock(spec=AsyncSession)
        result_mock = MagicMock()
        mappings_mock = MagicMock()
        mappings_mock.first.return_value = row
        result_mock.mappings.return_value = mappings_mock
        if execute_exc is not None:
            db.execute = AsyncMock(side_effect=execute_exc)
        else:
            db.execute = AsyncMock(return_value=result_mock)
        return db

    @pytest.mark.asyncio
    async def test_verified_email_with_password_yields_password(self):
        from app.services.user import get_identifier_status

        db = self._fake_db(
            {
                "id": str(uuid.uuid4()),
                "email": "known@example.com",
                "phone": None,
                "email_confirmed_at": "2025-01-01T00:00:00Z",
                "phone_confirmed_at": None,
                "has_password": True,
            }
        )
        result = await get_identifier_status(db, "known@example.com")

        assert result == {
            "exists": True,
            "verified": True,
            "has_password": True,
            "channel": "email",
            "next_step": "password",
        }

    @pytest.mark.asyncio
    async def test_verified_phone_with_password_yields_password(self):
        from app.services.user import get_identifier_status

        db = self._fake_db(
            {
                "id": str(uuid.uuid4()),
                "email": None,
                "phone": "+919876543210",
                "email_confirmed_at": None,
                "phone_confirmed_at": "2025-01-01T00:00:00Z",
                "has_password": True,
            }
        )
        result = await get_identifier_status(db, "+919876543210")

        assert result == {
            "exists": True,
            "verified": True,
            "has_password": True,
            "channel": "phone",
            "next_step": "password",
        }

    @pytest.mark.asyncio
    async def test_verified_email_without_password_yields_otp(self):
        """OAuth/magic-link user: verified email but no encrypted_password."""
        from app.services.user import get_identifier_status

        db = self._fake_db(
            {
                "id": str(uuid.uuid4()),
                "email": "oauth@example.com",
                "phone": None,
                "email_confirmed_at": "2025-01-01T00:00:00Z",
                "phone_confirmed_at": None,
                "has_password": False,
            }
        )
        result = await get_identifier_status(db, "oauth@example.com")

        assert result["exists"] is True
        assert result["verified"] is True
        assert result["has_password"] is False
        assert result["next_step"] == "otp"

    @pytest.mark.asyncio
    async def test_unverified_with_password_yields_otp(self):
        """Has a password but the matching channel is unconfirmed → otp."""
        from app.services.user import get_identifier_status

        db = self._fake_db(
            {
                "id": str(uuid.uuid4()),
                "email": "unverified@example.com",
                "phone": None,
                "email_confirmed_at": None,
                "phone_confirmed_at": None,
                "has_password": True,
            }
        )
        result = await get_identifier_status(db, "unverified@example.com")

        assert result["exists"] is True
        assert result["verified"] is False
        assert result["has_password"] is True
        assert result["next_step"] == "otp"

    @pytest.mark.asyncio
    async def test_unknown_email_yields_otp(self):
        from app.services.user import get_identifier_status

        db = self._fake_db(None)
        result = await get_identifier_status(db, "nobody@example.com")

        assert result == {
            "exists": False,
            "verified": False,
            "has_password": False,
            "channel": "email",
            "next_step": "otp",
        }

    @pytest.mark.asyncio
    async def test_unknown_phone_yields_otp(self):
        from app.services.user import get_identifier_status

        db = self._fake_db(None)
        result = await get_identifier_status(db, "+919999999999")

        assert result == {
            "exists": False,
            "verified": False,
            "has_password": False,
            "channel": "phone",
            "next_step": "otp",
        }

    @pytest.mark.asyncio
    async def test_db_error_raises_service_unavailable(self):
        """Any DB failure must surface as 503, never as exists=false."""
        from app.core.exceptions import ServiceUnavailableException
        from app.services.user import get_identifier_status

        db = self._fake_db(execute_exc=RuntimeError("connection refused"))
        with pytest.raises(ServiceUnavailableException) as exc_info:
            await get_identifier_status(db, "x@example.com")

        assert exc_info.value.headers == {"Retry-After": "30"}
        assert exc_info.value.details == {
            "error_code": "RuntimeError",
            "channel": "email",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw,expected_e164",
        [
            ("9876543210", "+919876543210"),
            ("+91 987-654-3210", "+919876543210"),
            ("00919876543210", "+919876543210"),
            ("+919876543210", "+919876543210"),
        ],
    )
    async def test_phone_identifier_normalized_to_e164(self, raw, expected_e164):
        """Phone channel binds E.164 (with +) and digits-only (GoTrue storage) forms."""
        from app.services.user import get_identifier_status

        db = self._fake_db(None)
        await get_identifier_status(db, raw)

        db.execute.assert_awaited_once()
        bound_params = db.execute.call_args.args[1]
        assert bound_params["phone_e164"] == expected_e164
        assert bound_params["phone_noplus"] == expected_e164.lstrip("+")

    @pytest.mark.asyncio
    async def test_email_identifier_bound_stripped(self):
        from app.services.user import get_identifier_status

        db = self._fake_db(None)
        await get_identifier_status(db, "  Known@Example.com  ")

        db.execute.assert_awaited_once()
        bound_params = db.execute.call_args.args[1]
        assert bound_params["email"] == "Known@Example.com"


class TestUserRoles:
    """Tests for user role handling."""

    @pytest.mark.asyncio
    async def test_user_has_user_role(self, test_user):
        """Test user has correct role."""
        assert test_user.role == UserRole.user.value

    @pytest.mark.asyncio
    async def test_admin_user_has_admin_role(self, test_admin_user):
        """Test admin user has correct role."""
        assert test_admin_user.role == UserRole.admin.value

    @pytest.mark.asyncio
    async def test_agent_user_has_agent_role(self, test_agent_user):
        """Test agent user has correct role."""
        assert test_agent_user.role == UserRole.agent.value


class TestUpdateUser:
    """Tests for update_user function."""

    def _make_existing_user(self, *, user_id: int = 1, role: str = UserRole.user.value) -> User:
        return User(
            id=user_id,
            supabase_user_id=str(uuid.uuid4()),
            phone="+919876543210",
            email="target@example.com",
            full_name="Target User",
            role=role,
            is_active=True,
        )

    def _make_actor(
        self, *, user_id: int = 2, role: str = UserRole.user.value, agent_id=None
    ) -> User:
        return User(
            id=user_id,
            supabase_user_id=str(uuid.uuid4()),
            phone="+919999999999",
            email="actor@example.com",
            full_name="Actor",
            role=role,
            is_active=True,
            agent_id=agent_id,
        )

    @pytest.mark.asyncio
    async def test_regular_user_cannot_update_other_user(self):
        """A non-admin actor must not be able to update another user's row.

        Regression for the missing role check on PUT /users/{user_id}: a plain
        ``user`` role caller passing any user_id used to fall through and mutate
        the target. It must now raise ForbiddenException.
        """
        from app.core.exceptions import ForbiddenException
        from app.schemas.user import UserUpdate
        from app.services.user import update_user

        target = self._make_existing_user(user_id=10, role=UserRole.user.value)
        actor = self._make_actor(user_id=20, role=UserRole.user.value)

        db = AsyncMock(spec=AsyncSession)

        with patch("app.services.user.get_user_by_id", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = target

            with pytest.raises(ForbiddenException) as exc_info:
                await update_user(
                    db, target.id, UserUpdate(full_name="Hijack Attempt"), actor=actor
                )

        assert exc_info.value.status_code == 403
        # No flush / commit should have happened for the unauthorized update
        db.flush.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_can_update_their_own_profile(self):
        """Self-update must continue to work for the same user_id."""
        from app.schemas.user import UserUpdate
        from app.services.user import update_user

        target = self._make_existing_user(user_id=42, role=UserRole.user.value)
        actor = self._make_actor(user_id=42, role=UserRole.user.value)
        # In self-update, actor IS the target user_id.

        db = AsyncMock(spec=AsyncSession)
        db.flush = AsyncMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        with patch("app.services.user.get_user_by_id", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = target
            updated = await update_user(db, target.id, UserUpdate(full_name="Renamed"), actor=actor)

        assert updated is target
        assert target.full_name == "Renamed"
        db.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_self_update_coerces_date_of_birth_to_utc_datetime(self):
        """Client sends ISO date; ORM column is DateTime(timezone=True).

        Without coercion, assigning a bare ``date`` can leave profile_completion
        stuck after PUT /users/me appears to succeed.
        """
        from datetime import date, datetime, timezone

        from app.schemas.user import UserUpdate
        from app.services.user import update_user

        target = self._make_existing_user(user_id=42, role=UserRole.user.value)
        actor = self._make_actor(user_id=42, role=UserRole.user.value)
        db = AsyncMock(spec=AsyncSession)
        db.flush = AsyncMock()
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        with patch("app.services.user.get_user_by_id", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = target
            await update_user(
                db,
                target.id,
                UserUpdate(full_name="Gate User", date_of_birth=date(2000, 1, 15)),
                actor=actor,
            )

        assert target.full_name == "Gate User"
        assert isinstance(target.date_of_birth, datetime)
        assert target.date_of_birth == datetime(2000, 1, 15, tzinfo=timezone.utc)
        db.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_admin_can_update_any_user(self):
        """Admins retain the ability to update any user's row."""
        from app.schemas.user import UserUpdate
        from app.services.user import update_user

        target = self._make_existing_user(user_id=77, role=UserRole.user.value)
        actor = self._make_actor(user_id=1, role=UserRole.admin.value)

        db = AsyncMock(spec=AsyncSession)
        db.flush = AsyncMock()
        db.refresh = AsyncMock()

        with patch("app.services.user.get_user_by_id", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = target
            updated = await update_user(
                db, target.id, UserUpdate(full_name="Admin Set"), actor=actor
            )

        assert updated is target
        assert target.full_name == "Admin Set"

    @pytest.mark.asyncio
    async def test_agent_update_other_user_without_assignment_is_forbidden(self):
        """An agent without assignment to the target user is rejected."""
        from app.core.exceptions import ForbiddenException
        from app.schemas.user import UserUpdate
        from app.services.user import update_user

        target = self._make_existing_user(user_id=10, role=UserRole.user.value)
        target.agent_id = 5  # assigned to a different agent
        actor = self._make_actor(user_id=2, role=UserRole.agent.value, agent_id=99)

        db = AsyncMock(spec=AsyncSession)

        with patch("app.services.user.get_user_by_id", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = target
            with pytest.raises(ForbiddenException):
                await update_user(
                    db, target.id, UserUpdate(full_name="Hijack Attempt"), actor=actor
                )

        db.flush.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_user_unexpected_error_is_wrapped(self):
        """Unexpected update errors should stay in the standard API envelope."""
        from app.schemas.user import UserUpdate
        from app.services.user import update_user

        db = AsyncMock(spec=AsyncSession)
        db.flush.side_effect = RuntimeError("boom")

        existing_user = User(
            id=1,
            supabase_user_id=str(uuid.uuid4()),
            phone="+919876543210",
            email="test@example.com",
            full_name="Test User",
            role=UserRole.user.value,
            is_active=True,
        )

        with patch("app.services.user.get_user_by_id", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = existing_user

            with pytest.raises(BaseAPIException) as exc_info:
                await update_user(
                    db,
                    1,
                    UserUpdate(full_name="Updated Name"),
                    actor=existing_user,
                )

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Internal server error occurred while updating user"


class TestCompleteAppOnboarding:
    """Tests for complete_app_onboarding and the multi-app onboarding registry.

    Mock-based (no DB): ``complete_app_onboarding`` only setattr's a column,
    flushes, and refreshes, so a mocked session + a transient User is enough and
    keeps these tests PostGIS-independent.
    """

    def _make_user(self) -> User:
        return User(
            id=1,
            supabase_user_id=str(uuid.uuid4()),
            email="onboard@example.com",
            full_name="Onboard User",
            role=UserRole.user.value,
            is_active=True,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "app,column",
        [
            ("flatmates", "flatmates_onboarding_completed"),
            ("stays", "stays_onboarding_completed"),
            ("estate", "estate_onboarding_completed"),
        ],
    )
    async def test_sets_correct_column_and_returns_user(self, app, column):
        from app.services.user import complete_app_onboarding

        user = self._make_user()
        db = AsyncMock(spec=AsyncSession)
        # complete_app_onboarding re-binds via db.get(...) and returns that row.
        db.get = AsyncMock(return_value=user)

        result = await complete_app_onboarding(db, user, app=app)

        assert result is user
        assert getattr(result, column) is True
        db.flush.assert_awaited_once()
        db.refresh.assert_awaited_once_with(user)

    @pytest.mark.asyncio
    async def test_unknown_slug_raises_bad_request(self):
        from app.core.exceptions import BadRequestException
        from app.services.user import complete_app_onboarding

        with pytest.raises(BadRequestException):
            await complete_app_onboarding(
                AsyncMock(spec=AsyncSession), self._make_user(), app="unknown-app"
            )

    @pytest.mark.asyncio
    async def test_ghar_onboarding_is_a_noop(self):
        """ghar has no auth-level onboarding flow: the call returns the user and writes nothing."""
        from app.services.user import complete_app_onboarding

        db = AsyncMock(spec=AsyncSession)
        user = self._make_user()

        result = await complete_app_onboarding(db, user, app="ghar")

        assert result is user
        db.flush.assert_not_awaited()
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_retired_ghar360_is_an_unknown_app_slug(self):
        """ghar360 is retired. As an onboarding slug it is unknown and raises 400."""
        from app.core.exceptions import BadRequestException
        from app.services.user import complete_app_onboarding

        with pytest.raises(BadRequestException):
            await complete_app_onboarding(
                AsyncMock(spec=AsyncSession), self._make_user(), app="ghar360"
            )


class TestComputeAuthGateState:
    """Tests for compute_auth_gate_state — the auth gate state machine."""

    def _make_profiled_user(self) -> User:
        """A verified, fully-profiled user that clears the first three gates."""
        from datetime import datetime, timezone

        return User(
            id=1,
            supabase_user_id=str(uuid.uuid4()),
            email="gate@example.com",
            phone="+919000000077",
            full_name="Gate User",
            date_of_birth=datetime(1995, 1, 1, tzinfo=timezone.utc),
            role=UserRole.user.value,
            is_active=True,
            email_verified=True,
            phone_verified=True,
        )

    @pytest.mark.asyncio
    async def test_app_onboarding_stage_when_incomplete(self):
        from app.services.user import compute_auth_gate_state

        user = self._make_profiled_user()
        db = AsyncMock(spec=AsyncSession)
        # compute_auth_gate_state re-binds the user via db.get; return the real
        # user so its (incomplete) onboarding column is what gets inspected.
        db.get = AsyncMock(return_value=user)
        with patch(
            "app.services.user._check_user_has_password",
            new_callable=AsyncMock,
            return_value=True,
        ):
            result = await compute_auth_gate_state(db, user, app="flatmates")

        assert result["stage"] == "app_onboarding"
        assert result["next_action"] == "complete_onboarding"
        assert result["missing_fields"] == []

    @pytest.mark.asyncio
    async def test_active_after_completing_onboarding(self):
        from app.services.user import complete_app_onboarding, compute_auth_gate_state

        user = self._make_profiled_user()
        db = AsyncMock(spec=AsyncSession)
        await complete_app_onboarding(db, user, app="flatmates")

        with patch(
            "app.services.user._check_user_has_password",
            new_callable=AsyncMock,
            return_value=True,
        ):
            result = await compute_auth_gate_state(db, user, app="flatmates")

        assert result["stage"] == "active"
        assert result["next_action"] == "grant_access"

    @pytest.mark.asyncio
    async def test_failing_onboarding_check_defaults_to_incomplete(self, monkeypatch):
        """A registered check that raises must fail closed → app_onboarding."""

        def _raising_check(_user: User) -> bool:
            raise RuntimeError("boom")

        from app.services.user import _APP_ONBOARDING_CHECKS, compute_auth_gate_state

        user = self._make_profiled_user()
        monkeypatch.setitem(_APP_ONBOARDING_CHECKS, "broken-app", _raising_check)

        with patch(
            "app.services.user._check_user_has_password",
            new_callable=AsyncMock,
            return_value=True,
        ):
            result = await compute_auth_gate_state(
                AsyncMock(spec=AsyncSession), user, app="broken-app"
            )

        assert result["stage"] == "app_onboarding"
        assert result["next_action"] == "complete_onboarding"

    @pytest.mark.asyncio
    async def test_per_app_profile_field_override(self, monkeypatch):
        """Apps can override the mandatory profile fields via _APP_PROFILE_FIELDS."""
        from app.services.user import _APP_PROFILE_FIELDS, compute_auth_gate_state

        user = self._make_profiled_user()
        db = AsyncMock(spec=AsyncSession)
        # Re-bind via db.get must return the real user, else its all-truthy mock
        # attributes make every profile field look present.
        db.get = AsyncMock(return_value=user)
        # estate requires a company_name the profiled user lacks.
        monkeypatch.setitem(_APP_PROFILE_FIELDS, "estate", ("full_name", "company_name"))

        with patch(
            "app.services.user._check_user_has_password",
            new_callable=AsyncMock,
            return_value=True,
        ):
            result = await compute_auth_gate_state(db, user, app="estate")

        assert result["stage"] == "profile_completion"
        assert "company_name" in result["missing_fields"]


def test_completing_an_apps_onboarding_satisfies_that_apps_check_only() -> None:
    from app.services.user import _APP_ONBOARDING_CHECKS, _APP_ONBOARDING_COLUMNS

    assert _APP_ONBOARDING_CHECKS.keys() == _APP_ONBOARDING_COLUMNS.keys()
    for app, column in _APP_ONBOARDING_COLUMNS.items():
        user = User(**{column: True})
        assert [name for name, done in _APP_ONBOARDING_CHECKS.items() if done(user)] == [app]
