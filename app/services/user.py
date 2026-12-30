from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime, time, timezone
from typing import Any

from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from app.core.auth import _is_failure, admin_delete_user
from app.core.db_resilience import extract_db_error_code
from app.core.exceptions import (
    BadRequestException,
    BaseAPIException,
    ConflictException,
    ForbiddenException,
    ServiceUnavailableException,
    ValidationException,
)
from app.core.logging import get_logger
from app.core.utils import is_valid_uuid, utc_now
from app.models.enums import AppKey, AuthMethod, FlatmatesProfileStatus, UserRole
from app.models.users import User
from app.schemas.common import NotificationSettingsWrite, PrivacySettingsPatch
from app.schemas.pagination import keyset_filter, keyset_payload, keyset_sort_value
from app.schemas.user import UserPreferences, UserUpdate, read_typed_blob
from app.services.auth_user_cache import invalidate_auth_user
from app.utils.geo import contains_text
from app.utils.validators import ValidationUtils

logger = get_logger(__name__)


def _merge_settings(stored: Any, sent: dict[str, Any] | None, model: type[BaseModel]) -> Any:
    """Apply the sent keys to the stored settings blob.

    A null body means "no change". Keys outside ``model`` are dropped from the stored blob.
    """
    current = (
        {k: v for k, v in stored.items() if k in model.model_fields}
        if isinstance(stored, dict)
        else {}
    )
    if sent is None:
        return current
    return {**current, **sent}


def read_preferences(raw: Any) -> UserPreferences:
    """Typed view of the stored preferences. A key that fails validation is dropped, not fatal."""
    return read_typed_blob(UserPreferences, raw)


def _coerce_date_of_birth_for_storage(value: Any) -> Any:
    """Normalize profile DOB for the User.date_of_birth DateTime column.

    ``UserUpdate.date_of_birth`` is a ``date`` (ISO ``YYYY-MM-DD`` from clients),
    but the ORM column is ``DateTime(timezone=True)``. Assigning a bare ``date``
    can fail or bind inconsistently under async SQLAlchemy / PostgreSQL, which
    leaves the profile_completion gate stuck after an apparently successful
    ``PUT /users/me``. Store midnight-UTC instead.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc)
    return value


def _phone_spellings(phone: str) -> list[str]:
    """Every way one number is stored, without spaces and dashes.

    A number is identified with its country code. Only an Indian number (91 and ten digits)
    can also be stored without it. Matching the last ten digits alone would give the UK
    number +44 7911 123456 the account of +91 79111 23456.
    """
    digits = re.sub(r"[^0-9]", "", phone).removeprefix("00")
    if not digits:
        return []
    spellings = [f"+{digits}", digits, f"00{digits}"]
    if len(digits) == 12 and digits.startswith("91"):
        spellings += [digits[2:], f"0{digits[2:]}"]
    return spellings


def _same_phone(phone: str) -> ColumnElement[bool]:
    """SQL match of ``users.phone`` against every spelling of ``phone``."""
    stored = func.replace(func.replace(User.phone, "-", ""), " ", "")
    return stored.in_(_phone_spellings(phone))


async def get_user_by_phone(db: AsyncSession, phone: str) -> User | None:
    """Fetch a user by phone number, if present.

    Phone has a unique constraint, so this returns at most one user.
    Tries exact match first, then the other spellings of the same number.
    Prioritizes active users over inactive ones if duplicates exist.
    """
    logger.debug("Fetching user by phone: %s", phone)
    try:
        stmt = (
            select(User)
            .where(User.phone == phone)
            .order_by(User.is_active.desc(), User.created_at.desc())
        )
        result = await db.execute(stmt)
        user = result.scalars().first()
        if user:
            logger.debug("User found with ID %s for phone %s", user.id, phone)
            return user
        # Fallback: the same number in another spelling
        stmt_norm = (
            select(User)
            .where(_same_phone(phone))
            .order_by(User.is_active.desc(), User.created_at.desc())
        )
        result_norm = await db.execute(stmt_norm)
        user = result_norm.scalars().first()
        if user:
            logger.debug(
                "User found via normalized phone match: ID %s for phone %s", user.id, phone
            )
            return user
        logger.debug("No user found with phone %s", phone)
        return None
    except Exception as e:
        logger.error("Failed to fetch user by phone %s: %s", phone, e, exc_info=True)
        raise


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    logger.debug("Fetching user by email: %s", email)
    try:
        stmt = (
            select(User)
            .where(User.email == email)
            .order_by(User.is_active.desc(), User.created_at.desc())
        )
        result = await db.execute(stmt)
        user = result.scalars().first()
        if user:
            logger.debug("User found with ID %s", user.id)
        else:
            logger.debug("No user found with email %s", email)
        return user
    except Exception as e:
        logger.error("Failed to fetch user by email %s: %s", email, e, exc_info=True)
        raise


async def get_user_by_supabase_id(db: AsyncSession, supabase_user_id: str) -> User | None:
    logger.debug("Fetching user by Supabase ID: %s", supabase_user_id)
    try:
        stmt = select(User).where(User.supabase_user_id == supabase_user_id)
        result = await db.execute(stmt)
        user = result.scalars().first()
        if user:
            logger.debug("User found with ID %s", user.id)
        else:
            logger.debug("No user found with Supabase ID %s", supabase_user_id)
        return user
    except Exception as e:
        logger.error(
            "Failed to fetch user by Supabase ID %s: %s", supabase_user_id, e, exc_info=True
        )
        raise


async def _supabase_confirms_email(
    db: AsyncSession, supabase_user_id: str | None, email: str
) -> bool:
    """True when Supabase confirms ``email`` on the identity ``supabase_user_id``.

    Reads ``auth.users``. The local ``email_verified`` flag cannot answer this: it is
    true when either channel is confirmed. Database errors propagate, so an outage
    never releases a stored email.
    """
    if not supabase_user_id or not is_valid_uuid(supabase_user_id):
        return False
    result = await db.execute(
        text(
            "SELECT 1 FROM auth.users "
            "WHERE id = :uid AND lower(email) = lower(:email) "
            "AND email_confirmed_at IS NOT NULL LIMIT 1"
        ),
        {"uid": supabase_user_id, "email": email},
    )
    return result.first() is not None


async def _may_link_phone(db: AsyncSession, supabase_user_id: str, phone: str) -> bool:
    """False when another account holds ``phone`` and Supabase has not confirmed it here.

    An access token carries the phone but not whether it is confirmed, so ``auth.users``
    decides. Database errors propagate, as for the email.
    """
    held_by_another = await db.scalar(
        select(User.id).where(_same_phone(phone), User.supabase_user_id != supabase_user_id).limit(1)
    )
    if held_by_another is None:
        return True
    if not is_valid_uuid(supabase_user_id):
        return False
    result = await db.execute(
        text(
            "SELECT 1 FROM auth.users "
            "WHERE id = :uid AND phone = ANY(:phones) "
            "AND phone_confirmed_at IS NOT NULL LIMIT 1"
        ),
        {"uid": supabase_user_id, "phones": _phone_spellings(phone)},
    )
    if result.first() is not None:
        return True
    logger.warning(
        "Not linking Supabase user %s to user %s: the phone is not confirmed",
        supabase_user_id,
        held_by_another,
    )
    return False


async def _linkable_user_by_email(db: AsyncSession, email: str) -> User | None:
    """The local row that holds ``email``, when Supabase still confirms it for that row.

    A stored address that its own identity does not confirm is a legacy value (written
    before confirmation was required) or a stale value after a Supabase email change.
    It must not link a confirmed identity. It also blocks the real owner's unique email,
    so it is released here (the email is cleared, the row is not repointed).
    """
    holder = await get_user_by_email(db, email)
    if holder is None:
        return None
    if await _supabase_confirms_email(db, holder.supabase_user_id, email):
        return holder
    logger.warning(
        "Releasing unconfirmed local email on user %s (not confirmed by its Supabase identity)",
        holder.id,
    )
    holder.email = None
    holder.email_verified = False
    holder.is_verified = bool(holder.phone_verified)
    await db.flush()
    return None


async def _upgrade_user_from_supabase_payload(
    db: AsyncSession,
    user: User,
    *,
    email_verified: bool,
    phone_verified: bool,
    email: str | None = None,
    email_confirmed: bool = False,
) -> User:
    """Upgrade verification flags from token payload; never downgrade.

    JWTs often omit confirmed_at, so we only set flags True when the payload
    indicates verified. Missing claims must not reset verified→False.

    Supabase is the only email writer. A confirmed email in the verified token that
    differs from the local row replaces the local value.
    """
    updated = False
    if (
        email
        and email_confirmed
        and (user.email or "").lower() != email.lower()
    ):
        holder = await _linkable_user_by_email(db, email)
        if holder is None or holder.id == user.id:
            user.email = email
            user.email_verified = True
            updated = True
        else:
            logger.warning(
                "Skipping email sync for user %s: email already owned by user %s",
                user.id,
                holder.id,
            )
    if email_verified and not user.email_verified:
        user.email_verified = True
        updated = True
    if phone_verified and not user.phone_verified:
        user.phone_verified = True
        updated = True
    if (user.email_verified or user.phone_verified) and not user.is_verified:
        user.is_verified = True
        updated = True
    if updated:
        await db.flush()
    return user


async def get_or_create_user_from_supabase(
    db: AsyncSession, supabase_user_data: dict[str, Any]
) -> User:
    """Get or create a local user mirroring a Supabase auth user.

    Email is the canonical linking key (email-linked, multi-method identity).
    Precedence:
      1. Find by ``supabase_user_id`` → upgrade verification flags if needed, return.
      2. Fallback dedup by VERIFIED email only (only when the incoming token's
         ``email_confirmed_at`` is set, and only when Supabase confirms the stored
         address for its row), then by ``phone``. A phone that another account
         holds is used only when Supabase confirms it for this identity.
      3. No match → create a new user.

    Legacy duplicate handling: if a local row is found by email/phone whose
    ``supabase_user_id`` differs from the incoming canonical id, REPOINT that
    row's ``supabase_user_id`` to the incoming id (logged) rather than creating
    a second row. This preserves ownership of properties/visits.
    """
    logger.debug(
        "Getting or creating user from Supabase data for user %s", supabase_user_data["id"]
    )

    try:
        # Normalize incoming fields
        supabase_id = str(supabase_user_data.get("id") or "")
        email = supabase_user_data.get("email") or None
        phone = supabase_user_data.get("phone") or None
        full_name = (supabase_user_data.get("user_metadata") or {}).get("full_name")
        email_verified = bool(supabase_user_data.get("email_verified", False))
        phone_verified = bool(supabase_user_data.get("phone_verified", False))
        # Per-channel confirmation drives the email-linking decision: we ONLY
        # dedup by / persist an email when that email is actually confirmed,
        # driven SOLELY by email_confirmed_at. The aggregate `email_verified`
        # flag is true when EITHER channel is confirmed, so a phone-verified
        # user with an unconfirmed email would otherwise have that unconfirmed
        # email persisted into the unique email column — which we must avoid.
        email_confirmed = supabase_user_data.get("email_confirmed_at") is not None
        phone_confirmed = supabase_user_data.get("phone_confirmed_at") is not None

        inactive_user = None

        # Hot path: existing active users do not need serialization. The lock
        # below is only needed for first-time creates or duplicate-repoint work.
        if supabase_id:
            user = await get_user_by_supabase_id(db, supabase_id)
            if user and user.is_active:
                # Still upgrade verification flags when the token advances them
                # (e.g. email confirmed after initial phone signup). Never
                # downgrade when claims omit confirmed_at.
                await _upgrade_user_from_supabase_payload(
                    db,
                    user,
                    email_verified=email_verified,
                    phone_verified=phone_verified,
                    email=email,
                    email_confirmed=email_confirmed,
                )
                logger.debug("User already exists with ID %s", user.id)
                return user

        # Serialize concurrent first-time creates for the SAME Supabase user.
        # Right after login the frontend fires several authenticated requests in
        # parallel (profile + auth-state); without this lock two of them can
        # both reach the create branch (3) below and INSERT the same new row.
        # The loser's flush raises IntegrityError, and the reconciliation below
        # then can't see the winner's still-uncommitted row under READ COMMITTED.
        # A transaction-scoped advisory lock keyed on supabase_user_id makes the
        # loser block until the winner commits, so its lookup sees the committed
        # row instead of racing. xact-scoped (not session-scoped) so it is safe
        # under PgBouncer transaction pooling and released at commit.
        if supabase_id:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:sid))"),
                {"sid": supabase_id},
            )

        # (1) Canonical lookup by supabase_user_id.
        user = await get_user_by_supabase_id(db, supabase_id)

        if user and user.is_active:
            await _upgrade_user_from_supabase_payload(
                db,
                user,
                email_verified=email_verified,
                phone_verified=phone_verified,
                email=email,
                email_confirmed=email_confirmed,
            )
            logger.debug("User already exists with ID %s", user.id)
            return user

        if phone and not phone_confirmed and not await _may_link_phone(db, supabase_id, phone):
            phone = None

        if user and not user.is_active:
            # Found an inactive duplicate — skip it so we can find the active
            # account via phone/email dedup below.
            inactive_user = user
            logger.info(
                "Supabase ID %s maps to inactive user %s — falling back to phone/email dedup",
                supabase_id,
                user.id,
            )
            user = None

            # Before generic lookup, try to find an ACTIVE user with the same
            # normalized phone.  This handles the common case where a duplicate
            # (inactive) row was created with a slightly different phone format.
            if phone:
                active_by_phone = await db.execute(
                    select(User).where(User.is_active.is_(True), _same_phone(phone))
                )
                active_match = active_by_phone.scalars().first()
                if active_match:
                    logger.info(
                        "Found active user %s via normalized phone match for inactive user %s",
                        active_match.id,
                        inactive_user.id,
                    )
                    # Transfer the supabase_user_id from the inactive row
                    # to the active one so future logins resolve directly.
                    if active_match.supabase_user_id != supabase_id:
                        # Release the old claim first to avoid unique violation
                        inactive_user.supabase_user_id = f"__migrated__{inactive_user.id}"
                        await db.flush()
                        active_match.supabase_user_id = supabase_id
                    await db.flush()
                    await db.refresh(active_match)
                    return active_match

        # (2) Fallback dedup: VERIFIED email first, then phone.
        if email and email_confirmed:
            user = await _linkable_user_by_email(db, email)
        if not user and phone:
            user = await get_user_by_phone(db, phone)

        if user:
            # Account linking / legacy-duplicate repoint: repoint the existing
            # row to the incoming canonical supabase_user_id.
            if user.supabase_user_id != supabase_id:
                logger.info(
                    "Repointing local user %s: supabase_user_id %s -> %s "
                    "(matched by %s; email=%s phone=%s)",
                    user.id,
                    user.supabase_user_id,
                    supabase_id,
                    "email" if (email and email_confirmed and user.email == email) else "phone",
                    "present" if email else "none",
                    "present" if phone else "none",
                )
                if inactive_user and inactive_user.supabase_user_id == supabase_id:
                    inactive_user.supabase_user_id = f"__migrated__{inactive_user.id}"
                    await db.flush()
                user.supabase_user_id = supabase_id
            # Backfill missing fields without overwriting existing data.
            # Skip the phone backfill if that phone already belongs to a
            # DIFFERENT local user (phone is unique-when-present) — adopting it
            # would violate the unique constraint.
            if phone and not user.phone:
                phone_owner = await get_user_by_phone(db, phone)
                if phone_owner is None or phone_owner.id == user.id:
                    user.phone = phone
                else:
                    logger.info(
                        "Skipping phone backfill for user %s: phone already owned by user %s",
                        user.id,
                        phone_owner.id,
                    )
            if full_name and not user.full_name:
                user.full_name = full_name
            # Only adopt the incoming email when the row has none AND the email
            # is verified (never overwrite, never attach an unverified email
            # that could collide with the unique constraint).
            if email and email_confirmed and not user.email:
                email_owner = await _linkable_user_by_email(db, email)
                if email_owner is None or email_owner.id == user.id:
                    user.email = email
                else:
                    logger.info(
                        "Skipping email backfill for user %s: email already owned by user %s",
                        user.id,
                        email_owner.id,
                    )
            # Mirror verification state from the token.
            if email_verified:
                user.email_verified = True
            if phone_verified:
                user.phone_verified = True
            # is_verified = True when EITHER channel is confirmed.
            if email_verified or phone_verified:
                user.is_verified = True
        else:
            # (3) Create a new local user.
            logger.info(
                "Creating new user from Supabase data: phone=%s email=%s email_confirmed=%s",
                "present" if phone else "none",
                "present" if email else "none",
                email_confirmed,
            )
            if inactive_user and inactive_user.supabase_user_id == supabase_id:
                inactive_user.supabase_user_id = f"__migrated__{inactive_user.id}"
            user = User(
                supabase_user_id=supabase_id,
                # Only persist an email locally when it is verified, so the
                # unique-email linking key never holds unconfirmed addresses.
                email=email if (email and email_confirmed) else None,
                full_name=full_name,
                phone=phone,
                is_active=True,
                # is_verified = True when EITHER channel is confirmed.
                is_verified=email_verified or phone_verified,
                email_verified=email_verified,
                phone_verified=phone_verified,
            )
            db.add(user)

        # Flush with protection against race-condition / legacy duplicates.
        try:
            await db.flush()
        except IntegrityError as ie:
            logger.warning(
                "IntegrityError during user insert/update, reconciling by "
                "supabase_user_id -> email -> phone: %s",
                str(ie),
            )
            await db.rollback()
            reconciled = await get_user_by_supabase_id(db, supabase_id)
            if not reconciled and email and email_confirmed:
                reconciled = await _linkable_user_by_email(db, email)
            if (
                not reconciled
                and phone
                and (phone_confirmed or await _may_link_phone(db, supabase_id, phone))
            ):
                reconciled = await get_user_by_phone(db, phone)
            if not reconciled:
                raise
            if reconciled.supabase_user_id != supabase_id:
                reconciled.supabase_user_id = supabase_id
                await db.flush()
            user = reconciled
        else:
            await db.refresh(user)
            logger.info("User synced from Supabase with ID %s", user.id)

        return user
    except Exception as e:
        logger.error("Failed to get or create user from Supabase: %s", e, exc_info=True)
        raise


async def set_last_auth_method(db: AsyncSession, user: User, method: AuthMethod) -> User:
    """Record the last authentication method used by ``user``.

    Stores both the method (TEXT, CHECK-constrained in the DB) and the UTC
    timestamp. Returns the refreshed user.
    """
    logger.debug("Setting last_auth_method=%s for user %s", method, user.id)
    user.last_auth_method = method
    user.last_auth_method_at = utc_now()
    await db.flush()
    await db.commit()
    await db.refresh(user)
    return user


async def _reset_unmapped_user_columns(db: AsyncSession, user_id: int) -> None:
    """Reset every ``users`` column the ORM does not map, with raw SQL.

    A column kept in the database after the ORM stopped mapping it can still hold what the
    user typed (for example ``flatmates_smoking_drinking``). A nullable column becomes NULL.
    A NOT NULL column with a default gets its default. The column list comes from the
    database, so a column that is absent is skipped: a schema built from the ORM has none.
    """
    mapped = {column.name for column in User.__table__.columns}
    rows = (
        await db.execute(
            text(
                "SELECT column_name, is_nullable, column_default IS NOT NULL "
                "FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'users' "
                "AND is_generated = 'NEVER' AND is_identity = 'NO'"
            )
        )
    ).all()
    quote = postgresql.dialect().identifier_preparer.quote
    assignments: list[str] = []
    for name, nullable, has_default in rows:
        if name in mapped:
            continue
        if nullable == "YES":
            assignments.append(f"{quote(name)} = NULL")
        elif has_default:
            assignments.append(f"{quote(name)} = DEFAULT")
        else:
            logger.warning("Account deletion cannot reset NOT NULL column users.%s", name)
    if assignments:
        await db.execute(
            text(f"UPDATE users SET {', '.join(assignments)} WHERE id = :user_id"),
            {"user_id": user_id},
        )


async def delete_user_account(db: AsyncSession, user: User) -> None:
    """Permanently delete ``user``'s account (App Store Guideline 5.1.1(v)).

    The account becomes **permanently unusable**:

    1. The Supabase Auth user is **hard-deleted** via the GoTrue Admin API,
       which immediately invalidates all of the user's sessions and refresh
       tokens (session revocation) and removes the identity from Supabase
       Auth. ``device_tokens`` / ``notifications`` referencing ``auth.users``
       are nullified by their ``ON DELETE SET NULL`` rules.
    2. The local ``users`` row is **anonymized and soft-deleted** —
       ``is_active = False``, all PII nulled, ``supabase_user_id`` tombstoned.
       Soft-delete preserves referential integrity with properties/visits/
       bookings; the PII scrub satisfies the data-removal requirement.

    Raises :class:`ServiceUnavailableException` (503) if the identity provider
    is unreachable, or :class:`BaseAPIException` (500) if deletion fails for
    another reason — the local row is left untouched in either case so the
    caller can retry. ``admin_delete_user`` is idempotent (404 → success), so
    retries after a partial failure are safe.
    """
    supabase_user_id = user.supabase_user_id
    user_id = user.id

    result = await admin_delete_user(supabase_user_id)
    if _is_failure(result):
        # Transient network/DNS error → advise the client to retry; do NOT
        # touch the local row so the account stays intact until success.
        logger.warning(
            "Account deletion aborted for user %s: identity provider unreachable",
            user.id,
        )
        raise ServiceUnavailableException(
            detail="Identity provider is temporarily unavailable, please retry",
            headers={"Retry-After": "30"},
        )
    if result is not True:
        # GoTrue returned a non-success, non-404 status — unexpected infra
        # error. Surface a retryable error; the local row is unchanged.
        logger.error(
            "Account deletion failed for user %s: Supabase auth delete unsuccessful",
            user.id,
        )
        raise BaseAPIException(detail="Failed to delete account, please try again")

    # Anonymize PII + soft-delete locally. The ``__deleted__`` tombstone on
    # ``supabase_user_id`` releases the unique claim and marks the row clearly
    # (mirrors the existing ``__migrated__`` convention in user reconciliation).
    user.is_active = False
    user.supabase_user_id = f"__deleted__{user.id}"

    # Delete avatar from storage before nullifying the URL so we don't leave
    # orphaned files.  Best-effort: a failure here should not abort the
    # account deletion (the Supabase auth user is already hard-deleted).
    if user.profile_image_url:
        try:
            from app.services.storage import storage_service

            old_path = storage_service.extract_path_from_url(user.profile_image_url)
            if old_path:
                storage_service.delete_file(old_path)
        except Exception:
            logger.warning(
                "Failed to delete avatar from storage for user %s during account deletion",
                user.id,
            )

    # Identity & contact PII
    user.email = None
    user.phone = None
    user.full_name = None
    user.profile_image_url = None
    user.date_of_birth = None
    user.email_verified = False
    user.phone_verified = False
    # Location PII
    user.current_latitude = None
    user.current_longitude = None
    # Preference payloads (may carry personal data)
    user.preferences = None
    user.notification_settings = None
    user.privacy_settings = None
    # Flatmates profile PII (shared backend also serves the flatmates app)
    user.flatmates_mode = None
    user.flatmates_bio = None
    user.flatmates_city = None
    user.flatmates_locality = None
    user.flatmates_budget_min = None
    user.flatmates_budget_max = None
    user.flatmates_move_in_timeline = None
    user.flatmates_sleep_schedule = None
    user.flatmates_cleanliness = None
    user.flatmates_food_habits = None
    user.flatmates_smoking = None
    user.flatmates_drinking = None
    user.native_place = None
    user.linkedin_url = None
    user.flatmates_age = None
    user.flatmates_guests_policy = None
    user.flatmates_work_style = None
    # Verification & status fields
    user.is_verified = False
    user.flatmates_profile_status = FlatmatesProfileStatus.draft
    user.flatmates_onboarding_completed = False
    user.flatmates_last_active_at = None
    # Auth metadata & cross-app onboarding
    user.last_auth_method = None
    user.last_auth_method_at = None
    user.stays_onboarding_completed = False
    user.estate_onboarding_completed = False
    # Columns the ORM no longer maps still hold user data until reset here.
    await _reset_unmapped_user_columns(db, user_id)
    try:
        await db.flush()
        # Commit before the 204 is sent. get_db commits only after the response.
        await db.commit()
    except Exception:
        # The Supabase identity is already deleted, so the access token cannot
        # retry this call. The local row stays active with its PII until ops
        # reconciles it: users with is_active = true whose supabase_user_id is
        # not in auth.users. Status note: be-user-45.
        logger.error(
            "ACCOUNT_DELETE_RECONCILE: local scrub not committed for user %s after the Supabase identity was deleted",
            user_id,
            exc_info=True,
        )
        raise
    # Drop any short-lived auth snapshot so deleted users cannot keep serving
    # as authenticated via the auth-user cache.
    if supabase_user_id and not str(supabase_user_id).startswith("__deleted__"):
        await invalidate_auth_user(str(supabase_user_id))
    logger.info(
        "User %s account deleted (Supabase auth user removed, local PII anonymized)",
        user_id,
    )


def _normalize_phone_to_e164(identifier: str) -> str | None:
    """Normalize a phone identifier to E.164 for matching ``auth.users.phone``.

    Reuses :meth:`ValidationUtils.validate_phone` (India default +91). Returns
    ``None`` when the input cannot be parsed as a phone number so callers can
    safely treat the identifier as non-existent instead of querying with garbage.
    """
    raw = identifier.strip()
    if not raw:
        return None
    try:
        normalized = ValidationUtils.validate_phone(raw)
    except ValidationException:
        return None
    return normalized or None


async def get_identifier_status(db: AsyncSession, identifier: str) -> dict[str, Any]:
    """Compute the auth status of an identifier for the login state-machine.

    Detects the channel (``'@' in identifier`` → email, else phone) and looks
    the identifier up directly in Supabase's ``auth.users`` table. This is the
    authoritative source: ``encrypted_password IS NOT NULL`` reliably reports
    whether a password credential exists (the prior GoTrue
    ``app_metadata.providers`` heuristic did not), and ``*_confirmed_at``
    reports channel verification.

    Returns a dict with keys:
      - ``exists``: the identifier maps to an auth user
      - ``verified``: the matching channel is confirmed (email/phone)
      - ``has_password``: a password credential exists for the user
      - ``channel``: ``"email"`` or ``"phone"``
      - ``next_step``: ``"password"`` iff exists AND verified AND has_password,
        else ``"otp"``

    Raises:
      ServiceUnavailableException: If the ``auth.users`` lookup fails (DB
        connectivity / permissions). This prevents treating existing users as
        new during transient outages.
    """
    channel = "email" if "@" in identifier else "phone"

    try:
        if channel == "email":
            # GoTrue stores emails lowercased; `lower()` is applied to the bound
            # value (not the column) so the unique btree index on `email` is
            # still usable.
            stmt = text(
                """
                SELECT id, email, phone,
                       email_confirmed_at, phone_confirmed_at,
                       (encrypted_password IS NOT NULL) AS has_password
                FROM auth.users
                WHERE email = lower(:email)
                LIMIT 1
                """
            )
            params: dict[str, Any] = {"email": identifier.strip()}
        else:
            # GoTrue stores auth.users.phone WITHOUT a leading "+" (e.g.
            # "916280137577"); the normalized E.164 form has it ("+916280137577").
            # Match both forms so the lookup is robust to either storage style.
            # removeprefix strips at most one "+" so malformed input can't be
            # massaged into a valid key (lstrip would strip every "+").
            phone_value = _normalize_phone_to_e164(identifier)
            if phone_value is None:
                return {
                    "exists": False,
                    "verified": False,
                    "has_password": False,
                    "channel": channel,
                    "next_step": "otp",
                }
            phone_noplus = phone_value.removeprefix("+")
            stmt = text(
                """
                SELECT id, email, phone,
                       email_confirmed_at, phone_confirmed_at,
                       (encrypted_password IS NOT NULL) AS has_password
                FROM auth.users
                WHERE phone IN (:phone_e164, :phone_noplus)
                LIMIT 1
                """
            )
            params = {"phone_e164": phone_value, "phone_noplus": phone_noplus}

        result = await db.execute(stmt, params)
        row = result.mappings().first()
    except Exception as exc:  # noqa: BLE001 — any failure must not misroute
        # Log only the exception type, never the message: SQLAlchemy DBAPI
        # errors can include the SQL and bound params (the user's email/phone),
        # which must not reach production logs on this public endpoint.
        logger.warning(
            "identifier-status: auth.users lookup failed for %s channel (err=%s)",
            channel,
            type(exc).__name__,
        )
        error_code = extract_db_error_code(exc) or type(exc).__name__
        raise ServiceUnavailableException(
            detail="Identity provider is temporarily unavailable, please retry",
            headers={"Retry-After": "30"},
            details={"error_code": error_code, "channel": channel},
        ) from exc

    exists = row is not None
    verified = False
    has_password = False

    if row:
        if channel == "email":
            verified = row["email_confirmed_at"] is not None
        else:
            verified = row["phone_confirmed_at"] is not None
        has_password = bool(row["has_password"])

    next_step = "password" if (exists and verified and has_password) else "otp"

    return {
        "exists": exists,
        "verified": verified,
        "has_password": has_password,
        "channel": channel,
        "next_step": next_step,
    }


# ── Auth gate-state computation ──────────────────────────────────────────────
# The gate model: IDENTIFIER_VERIFICATION -> PASSWORD_SETUP -> PROFILE_COMPLETION
# -> APP_ONBOARDING -> ACTIVE.  Computed here (single source of truth) so the
# clients just read the stage from GET /users/me/auth-state and route accordingly.
#
# No denormalized gate columns are used.  Every gate is evaluated from the
# actual field values on each request, so there is zero drift risk.


# Mandatory profile fields for the PROFILE_COMPLETION gate.
# Default applies to all apps unless overridden in _APP_PROFILE_FIELDS.
_PROFILE_REQUIRED_FIELDS: tuple[str, ...] = ("full_name", "date_of_birth")

# Per-app profile field overrides.  Apps not listed use the default above.
_APP_PROFILE_FIELDS: dict[str, tuple[str, ...]] = {
    # "estate": ("full_name", "date_of_birth", "company_name"),  # example
}


# ── Multi-app onboarding registry ────────────────────────────────────────────
# Each app has a callable that inspects the live User row and returns True when
# that app's onboarding is complete: a boolean column on the users table.

_APP_ONBOARDING_CHECKS: dict[str, Callable[[User], bool]] = {
    "flatmates": lambda u: bool(getattr(u, "flatmates_onboarding_completed", False)),
    "stays": lambda u: bool(getattr(u, "stays_onboarding_completed", False)),
    "estate": lambda u: bool(getattr(u, "estate_onboarding_completed", False)),
    # NOTE: ghar has no auth-level onboarding flow (its first-launch intro is
    # handled locally on the device). It is intentionally absent, so the gate
    # never returns app_onboarding for it.
}

# Maps an app slug to the User column that records its onboarding completion.
# Used by :func:`complete_app_onboarding` to persist completion. Must stay in
# sync with ``_APP_ONBOARDING_CHECKS``: only apps with an actual onboarding
# flow belong here. ``ghar`` is intentionally absent (no auth-level
# onboarding, see the NOTE above): completing it is a no-op.
_APP_ONBOARDING_COLUMNS: dict[str, str] = {
    "flatmates": "flatmates_onboarding_completed",
    "stays": "stays_onboarding_completed",
    "estate": "estate_onboarding_completed",
}


async def complete_app_onboarding(db: AsyncSession, user: User, *, app: str) -> User:
    """Mark the given app's onboarding as complete for ``user``.

    Sets the matching ``<app>_onboarding_completed`` column to ``True`` and
    returns the refreshed user. ``ghar`` has no auth-level onboarding flow, so
    the call is a no-op that returns the user. Clients can then call it for
    every app. Unknown slugs raise :class:`BadRequestException`.
    """
    if app == AppKey.ghar.value:
        return user
    column = _APP_ONBOARDING_COLUMNS.get(app)
    if column is None:
        raise BadRequestException(detail=f"Unknown app slug: {app}")
    # Re-bind if a prior transient retry invalidated the request session.
    bound = await db.get(User, user.id)
    if bound is None:
        raise BadRequestException(detail="User not found")
    logger.info("Marking onboarding complete for user %s app=%s", bound.id, app)
    setattr(bound, column, True)
    await db.flush()
    # Commit before the response: get_db commits only after the response is sent.
    await db.commit()
    await db.refresh(bound)
    return bound


async def compute_auth_gate_state(
    db: AsyncSession, user: User, *, app: str = "flatmates"
) -> dict[str, Any]:
    """Compute the current auth gate stage for a user.

    Parameters:
        db: the async DB session.
        user: the live :class:`User` row (field values read as-is).
        app: the app slug whose onboarding to check (``"flatmates"``,
            ``"stays"``, etc.).  Defaults to ``"flatmates"``.

    Returns a dict:
      - ``stage``: the current gate (``identifier_verification``,
        ``password_setup``, ``profile_completion``, ``app_onboarding``,
        ``active``)
      - ``next_action``: what the client should do next
      - ``missing_fields``: list of profile fields still required (if applicable)
    """
    # Re-bind if a prior session invalidate left a detached User.
    bound = await db.get(User, user.id)
    if bound is not None:
        user = bound

    # ── IDENTIFIER_VERIFICATION: is at least one channel confirmed? ──────
    if not user.email_verified and not user.phone_verified:
        return {
            "stage": "identifier_verification",
            "next_action": "verify_identifier",
            "missing_fields": [],
        }

    # ── PASSWORD_SETUP: does the account have a password? ────────────────
    # Queried from auth.users because the local mirror does not store it.
    # Snapshot id first so a detached instance cannot break the UUID check path.
    supabase_id = str(user.supabase_user_id) if user.supabase_user_id else ""
    has_password = await _check_user_has_password(db, supabase_id)
    if not has_password:
        return {
            "stage": "password_setup",
            "next_action": "set_password",
            "missing_fields": [],
        }

    # ── PROFILE_COMPLETION: are all mandatory fields present? ────────────
    profile_fields = _APP_PROFILE_FIELDS.get(app, _PROFILE_REQUIRED_FIELDS)
    missing = [field for field in profile_fields if not getattr(user, field, None)]
    if missing:
        return {
            "stage": "profile_completion",
            "next_action": "complete_profile",
            "missing_fields": missing,
        }

    # ── APP_ONBOARDING: look up the app-specific check from the registry. ─
    onboarding_check = _APP_ONBOARDING_CHECKS.get(app, lambda u: True)
    try:
        onboarding_complete = onboarding_check(user)
    except Exception as exc:  # noqa: BLE001  fail closed for the auth gate
        logger.warning(
            "Onboarding check failed for app=%s user=%s (err=%s), defaulting to incomplete",
            app,
            user.id,
            type(exc).__name__,
        )
        onboarding_complete = False
    if not onboarding_complete:
        return {
            "stage": "app_onboarding",
            "next_action": "complete_onboarding",
            "missing_fields": [],
        }

    # ── ACTIVE ───────────────────────────────────────────────────────────
    return {
        "stage": "active",
        "next_action": "grant_access",
        "missing_fields": [],
    }


async def _check_user_has_password(db: AsyncSession, supabase_user_id: str) -> bool:
    """Check whether the Supabase auth user has a password credential."""
    # auth.users.id is UUID. Legacy seed placeholders like seed-{email} raise
    # "invalid input syntax for type uuid" and must not hit the database.
    if not is_valid_uuid(supabase_user_id):
        logger.debug("auth-state: skipping password check for non-UUID supabase_user_id")
        return False
    try:
        stmt = text(
            "SELECT (encrypted_password IS NOT NULL) AS has_password "
            "FROM auth.users WHERE id = :uid LIMIT 1"
        )
        result = await db.execute(stmt, {"uid": supabase_user_id})
        row = result.mappings().first()
        return bool(row and row["has_password"]) if row else False
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "auth-state: password check failed for %s (err=%s)",
            supabase_user_id,
            type(exc).__name__,
        )
        # On failure, assume password exists so we don't block the user
        # unnecessarily (the gate can be re-evaluated on next request).
        return True


async def get_user_by_id(db: AsyncSession, user_id: int) -> User | None:
    """Fetch a user by internal ID."""
    try:
        stmt = select(User).options(selectinload(User.agent)).where(User.id == user_id)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()
    except Exception as e:
        logger.error("Failed to fetch user by id %s: %s", user_id, e)
        raise


async def get_all_users(
    db: AsyncSession,
    *,
    cursor_payload: dict,
    limit: int = 20,
    with_total: bool = False,
    search_query: str | None = None,
    filter_agent_id: int | None = None,
    filter_unassigned: bool = False,
    filter_is_active: bool | None = None,
    filter_phone_verified: bool | None = None,
) -> tuple[list[User], dict | None, int | None]:
    """Return users with optional agent/search/status filters, keyset-paginated."""
    try:
        conditions = []
        if filter_agent_id is not None:
            conditions.append(User.agent_id == filter_agent_id)
        if filter_unassigned:
            conditions.append(User.agent_id.is_(None))
        if filter_is_active is not None:
            conditions.append(User.is_active == filter_is_active)
        if filter_phone_verified is not None:
            conditions.append(User.phone_verified == filter_phone_verified)
        if search_query:
            conditions.append(
                or_(*(contains_text(c, search_query) for c in (User.full_name, User.email, User.phone)))
            )

        stmt = select(User).options(selectinload(User.agent))
        if conditions:
            stmt = stmt.where(and_(*conditions))

        count_total = None
        if with_total:
            count_result = await db.execute(select(func.count()).select_from(stmt.subquery()))
            count_total = count_result.scalar_one()

        predicate = keyset_filter(User.created_at, User.id, cursor_payload, descending=True)
        if predicate is not None:
            stmt = stmt.where(predicate)
        stmt = stmt.order_by(User.created_at.desc(), User.id.desc()).limit(limit + 1)
        result = await db.execute(stmt)
        users = list(result.scalars().all())

        next_payload = None
        if len(users) > limit:
            users = users[:limit]
            next_payload = keyset_payload(keyset_sort_value(users[-1].created_at), users[-1].id)

        return users, next_payload, count_total
    except Exception as e:
        logger.error("Failed to list users: %s", e)
        raise


async def update_user(
    db: AsyncSession, user_id: int, user_update: UserUpdate, actor: User | None = None
) -> User | None:
    logger.info("Updating user %s", user_id)

    try:
        user = await get_user_by_id(db, user_id)

        if not user:
            logger.warning("User %s not found for update", user_id)
            return None

        update_data = user_update.model_dump(exclude_unset=True)
        logger.debug("Updating user %s with fields: %s", user_id, list(update_data.keys()))

        # Account status is admin-only. Check it before the agent filter below, which
        # would otherwise drop is_active silently for an agent actor.
        if actor is not None and actor.role != UserRole.admin.value and "is_active" in update_data:
            raise ForbiddenException(
                detail="Only admins can change account status", error_code="ADMIN_REQUIRED"
            )

        # RBAC: enforce role-based authorization on the target user.
        #  - admins can update any user
        #  - agents can update a limited field set for users assigned to them
        #  - all other roles (regular users) can only update their own profile
        if actor is not None and actor.role != UserRole.admin.value:
            if actor.role == UserRole.agent.value and actor.id != user_id:
                # Ensure the agent is assigned to this user
                if actor.agent_id is None or user.agent_id != actor.agent_id:
                    raise ForbiddenException(detail="Agent not authorized to update this user")
                # Agents can update display and preference fields but NOT
                # identity/contact fields (email, phone) — changing those
                # would let an agent take over a user's account.
                allowed_fields = {
                    "full_name",
                    "notification_settings",
                    "privacy_settings",
                }
                update_data = {k: v for k, v in update_data.items() if k in allowed_fields}
                logger.debug("Agent update filtered fields: %s", list(update_data.keys()))
            elif actor.id != user_id:
                # Regular users (and any non-admin, non-agent role) can only
                # update their own profile. Without this check, any authenticated
                # user could mutate another user's record by knowing the user_id.
                raise ForbiddenException(detail="Not authorized to update this user")
        # Email is not writable here: email changes go through Supabase, which
        # keeps the login identity and the local row in step (the schema has no email field).

        # Settings blobs merge: only the keys the client sent change. Stored keys
        # outside the typed model (for example the old "categories" block) are dropped.
        if "notification_settings" in update_data:
            update_data["notification_settings"] = _merge_settings(
                user.notification_settings,
                update_data["notification_settings"],
                NotificationSettingsWrite,
            )
        if "privacy_settings" in update_data:
            update_data["privacy_settings"] = _merge_settings(
                user.privacy_settings, update_data["privacy_settings"], PrivacySettingsPatch
            )

        # Handle phone update symmetrically: a changed phone must be
        # re-confirmed via OTP, so reset phone_verified.  Without this a user
        # could change their phone via PUT /users/me and keep phone_verified=True.
        if "phone" in update_data and update_data["phone"] != user.phone:
            user.phone_verified = False
            logger.debug("Phone changed for user %s, resetting phone_verified", user_id)

        # Recompute the aggregate is_verified flag after any per-channel reset
        # above so it stays consistent with email_verified / phone_verified.
        user.is_verified = bool(user.email_verified or user.phone_verified)

        # Apply updates
        for field, value in update_data.items():
            if field == "date_of_birth":
                value = _coerce_date_of_birth_for_storage(value)
            setattr(user, field, value)

        await db.flush()
        # Commit before the HTTP response is returned. FastAPI runs `get_db`
        # cleanup *after* the response is sent, so a follow-up
        # GET /users/me/auth-state from the client can race an uncommitted
        # flush and still report profile_completion (missing full_name/DOB).
        await db.commit()
        await db.refresh(user)
        logger.info("User %s updated successfully", user_id)

        return user
    except BaseAPIException:
        # Re-raise custom API exceptions as-is
        raise
    except IntegrityError as e:
        logger.error("Integrity error updating user %s: %s", user_id, e)
        await db.rollback()
        if "phone" in user_update.model_fields_set:
            raise ConflictException(
                detail="Phone number is already associated with another account",
                error_code="PHONE_TAKEN",
            ) from None
        raise BadRequestException(detail="Data integrity constraint violated") from None
    except Exception as e:
        logger.error("Failed to update user %s: %s", user_id, e, exc_info=True)
        raise BaseAPIException(
            detail="Internal server error occurred while updating user"
        ) from None


async def update_user_preferences(db: AsyncSession, user_id: int, preferences: dict) -> User | None:
    """Apply a preferences patch. A key sent as None is removed from the stored object.

    This is the only writer of ``users.preferences``. Keys the patch does not send stay as they are.
    """
    logger.info("Updating preferences for user %s", user_id)

    try:
        user = await db.get(User, user_id)
        if user:
            merged = dict(user.preferences) if isinstance(user.preferences, dict) else {}
            for key, value in preferences.items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
            user.preferences = merged
            await db.flush()
            await db.commit()
            await db.refresh(user)
            logger.info("Preferences updated for user %s", user_id)
        else:
            logger.warning("User %s not found for preferences update", user_id)
        return user
    except Exception as e:
        logger.error("Failed to update preferences for user %s: %s", user_id, e, exc_info=True)
        raise


async def update_user_location(
    db: AsyncSession, user_id: int, latitude: float, longitude: float
) -> User | None:
    logger.info("Updating location for user %s: (%s, %s)", user_id, latitude, longitude)

    try:
        user = await db.get(User, user_id)
        if user:
            user.current_latitude = latitude
            user.current_longitude = longitude
            await db.flush()
            await db.commit()
            await db.refresh(user)
            logger.info("Location updated for user %s", user_id)
        else:
            logger.warning("User %s not found for location update", user_id)
        return user
    except Exception as e:
        logger.error("Failed to update location for user %s: %s", user_id, e, exc_info=True)
        raise


async def update_user_notification_settings(
    db: AsyncSession,
    user_id: int,
    settings: dict,
) -> User | None:
    """Merge the sent notification keys into the stored blob. Unsent keys keep their stored value."""
    logger.info("Updating notification settings for user %s", user_id)
    try:
        user = await db.get(User, user_id)
        if user:
            user.notification_settings = _merge_settings(
                user.notification_settings, settings, NotificationSettingsWrite
            )
            await db.flush()
            await db.commit()
            await db.refresh(user)
            logger.info("Notification settings updated for user %s", user_id)
        else:
            logger.warning("User %s not found for notification settings update", user_id)
        return user
    except Exception as e:
        logger.error(
            "Failed to update notification settings for user %s: %s",
            user_id,
            e,
            exc_info=True,
        )
        raise


async def update_user_privacy_settings(
    db: AsyncSession,
    user_id: int,
    settings: dict,
) -> User | None:
    """Merge the sent privacy keys into the stored blob. Unsent keys keep their stored value."""
    logger.info("Updating privacy settings for user %s", user_id)
    try:
        user = await db.get(User, user_id)
        if user:
            user.privacy_settings = _merge_settings(
                user.privacy_settings, settings, PrivacySettingsPatch
            )
            await db.flush()
            await db.commit()
            await db.refresh(user)
            logger.info("Privacy settings updated for user %s", user_id)
        else:
            logger.warning("User %s not found for privacy settings update", user_id)
        return user
    except Exception as e:
        logger.error(
            "Failed to update privacy settings for user %s: %s",
            user_id,
            e,
            exc_info=True,
        )
        raise
