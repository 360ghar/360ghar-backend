from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import sentry_sdk
from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import AuthFailureReason, _is_failure, verify_supabase_token
from app.core.database import get_bg_session_factory, get_db
from app.core.db_resilience import (
    extract_db_error_code,
    is_statement_timeout,
    is_transient_db_error,
)
from app.core.logging import get_logger
from app.models.enums import UserRole
from app.models.users import User
from app.services.auth_user_cache import (
    AuthUserSnapshot,
    cache_auth_user,
    get_cached_auth_user,
    snapshot_from_user,
)
from app.services.user import get_or_create_user_from_supabase

logger = get_logger(__name__)

_RETRY_AFTER_SECONDS = "5"


def _safe_sentry_field(value: Any) -> str | None:
    """Serialize a user field for Sentry; drop mocks / non-scalars."""
    if value is None:
        return None
    type_name = type(value).__name__
    if type_name in {"MagicMock", "AsyncMock", "Mock", "NonCallableMagicMock"}:
        return None
    text = str(value)
    if "MagicMock" in text or "AsyncMock" in text:
        return None
    return text


def _set_sentry_user(user: Any) -> None:
    sentry_sdk.set_user(
        {
            "id": _safe_sentry_field(getattr(user, "id", None)),
            "email": _safe_sentry_field(getattr(user, "email", None)),
            "username": _safe_sentry_field(getattr(user, "phone", None)),
        }
    )


def _eager_load_user_columns(user: User) -> None:
    """Load all column attrs so they remain usable after session invalidate.

    ``execute_with_transient_retry`` can invalidate the request session and
    detach ORM instances. Loaded scalar columns stay readable; unloaded ones
    raise ``DetachedInstanceError`` on access.
    """
    try:
        state = sa_inspect(user)
    except Exception:  # noqa: BLE001
        return
    for attr in state.mapper.column_attrs:
        try:
            getattr(user, attr.key)
        except Exception:  # noqa: BLE001
            continue


def _provider_unavailable_response() -> HTTPException:
    """Build a 503 response for an unreachable Supabase host.

    The token may be valid; the server just can't reach Supabase right
    now.  Returning 503 (instead of 401) lets the client distinguish
    a transient outage from a bad token.
    """
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "AUTH_PROVIDER_UNREACHABLE",
            "message": "Authentication provider is temporarily unreachable, please retry",
        },
        headers={"Retry-After": _RETRY_AFTER_SECONDS},
    )


def _auth_db_unavailable_response(exc: Exception) -> HTTPException:
    """Build a 503 response for transient local auth-sync database failures."""
    error_code = extract_db_error_code(exc) or (
        "STATEMENT_TIMEOUT" if is_statement_timeout(exc) else "AUTH_DB_UNAVAILABLE"
    )
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "AUTH_DB_UNAVAILABLE",
            "message": "Authentication data is temporarily unavailable, please retry",
            "details": {"error_code": error_code},
        },
        headers={"Retry-After": _RETRY_AFTER_SECONDS},
    )


async def _rollback_optional_auth(db: AsyncSession) -> None:
    """Clear a failed optional-auth transaction before public endpoint work continues."""
    try:
        await db.rollback()
    except Exception as rollback_exc:  # noqa: BLE001
        logger.warning("Optional auth rollback failed: %s", rollback_exc)
    # Do not re-open a transaction with SET LOCAL here — connection-level
    # statement_timeout (libpq options) still applies, and starting a new
    # idle transaction would pin a Supavisor backend until the request ends.


def _parse_bearer_token(authorization: str | None) -> str:
    if not authorization:
        logger.debug("Authorization header missing")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "AUTH_HEADER_MISSING",
                "message": "Authorization header missing",
            },
        )

    try:
        scheme, token = authorization.split()
    except ValueError as exc:
        logger.warning(
            "Invalid authorization header format",
            extra={"reason": "invalid_header_format"},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "INVALID_AUTH_HEADER",
                "message": "Invalid authorization header format",
            },
        ) from exc

    if scheme.lower() != "bearer":
        logger.warning(
            "Invalid authentication scheme",
            extra={"reason": "invalid_scheme", "scheme": scheme},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "INVALID_AUTH_SCHEME",
                "message": "Invalid authentication scheme. Use Bearer.",
            },
        )

    return token


async def _verified_claims(token: str) -> dict[str, Any]:
    """Return the Supabase user behind a token, or raise 503 (provider down) or 401."""
    token_suffix = token[-8:] if len(token) > 8 else token
    claims = await verify_supabase_token(token)
    if claims and not _is_failure(claims):
        return claims
    if not claims:
        logger.info(
            "Invalid or expired token (suffix=%s)",
            token_suffix,
            extra={"reason": "token_invalid_or_expired", "token_suffix": token_suffix},
        )
    elif claims.get("reason") == AuthFailureReason.PROVIDER_UNREACHABLE.value:
        logger.warning(
            "Auth provider unreachable (suffix=%s): %s",
            token_suffix,
            claims.get("error"),
            extra={"reason": "auth_provider_unreachable", "token_suffix": token_suffix},
        )
        raise _provider_unavailable_response()
    else:
        logger.warning(
            "Auth provider error (suffix=%s): %s",
            token_suffix,
            claims.get("error"),
            extra={"reason": "auth_provider_error", "token_suffix": token_suffix},
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "TOKEN_INVALID", "message": "Invalid or expired token"},
    )


@contextmanager
def _mapped_auth_errors() -> Iterator[None]:
    """Turn an unexpected failure into 503 when the database is at fault, otherwise 401."""
    try:
        yield
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        if is_transient_db_error(exc) or is_statement_timeout(exc):
            logger.warning(
                "Authentication DB sync temporarily unavailable: %s",
                exc,
                exc_info=True,
                extra={
                    "reason": "authentication_db_unavailable",
                    "error_type": type(exc).__name__,
                },
            )
            raise _auth_db_unavailable_response(exc) from exc
        logger.error(
            "Authentication error: %s",
            exc,
            exc_info=True,
            extra={"reason": "authentication_exception", "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "AUTHENTICATION_FAILED",
                "message": "Authentication failed",
            },
        ) from exc


def _require_active(user: Any) -> None:
    if not getattr(user, "is_active", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "USER_INACTIVE", "message": "Inactive user"},
        )


async def get_current_user(
    request: Request,
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Resolve the current user from the Authorization bearer token."""
    token = _parse_bearer_token(authorization)

    with _mapped_auth_errors():
        supabase_user_data = await _verified_claims(token)
        db_user = await get_or_create_user_from_supabase(db, supabase_user_data)
        # Touch all column attrs before commit so a later session invalidate
        # (transient retry) does not force a refresh that raises DetachedInstanceError.
        _eager_load_user_columns(db_user)
        # Auth sync uses a transaction-scoped advisory lock. It is independent
        # from endpoint business writes, so release it before endpoint logic runs.
        # Commit ends the txn so Supavisor can free the backend until the next
        # query; connection-level statement_timeout still applies.
        await db.commit()
        request.state.user_id = getattr(db_user, "id", None)
        # Store raw Supabase user data so endpoints that need identity
        # metadata can read it without a second round-trip.
        request.state.supabase_user_data = supabase_user_data
        _set_sentry_user(db_user)
        logger.debug(
            "User authenticated successfully", extra={"user_id": getattr(db_user, "id", None)}
        )
        return db_user


async def get_current_active_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Return the current user only if active."""
    _require_active(current_user)
    return current_user


async def get_current_cached_active_user(
    request: Request,
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
) -> AuthUserSnapshot:
    """Resolve active user through a short-lived local auth snapshot cache."""
    token = _parse_bearer_token(authorization)

    with _mapped_auth_errors():
        supabase_user_data = await _verified_claims(token)
        supabase_user_id = str(supabase_user_data.get("id") or "")
        snapshot = await get_cached_auth_user(supabase_user_id) if supabase_user_id else None
        if snapshot is None:
            db_user = await get_or_create_user_from_supabase(db, supabase_user_data)
            _eager_load_user_columns(db_user)
            await db.commit()
            snapshot = snapshot_from_user(db_user)
            await cache_auth_user(snapshot)

        _require_active(snapshot)
        request.state.user_id = snapshot.id
        request.state.supabase_user_data = supabase_user_data
        _set_sentry_user(snapshot)
        return snapshot


async def get_current_user_short_session(
    request: Request,
    authorization: str | None = Header(None),
) -> User:
    """Resolve the current user without holding a request DB session open.

    Uses a short-lived background-pool session that closes before endpoint logic
    runs, so endpoints that open their own session (e.g. tour generation) do not
    hold the main connection pool for the whole request. The token is read from the
    header only, never from a query value.
    """
    token = _parse_bearer_token(authorization)

    with _mapped_auth_errors():
        supabase_user_data = await _verified_claims(token)
        session_factory = get_bg_session_factory()
        async with session_factory() as db:
            try:
                db_user = await get_or_create_user_from_supabase(db, supabase_user_data)
                _eager_load_user_columns(db_user)
                db.expunge(db_user)
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        request.state.user_id = getattr(db_user, "id", None)
        _set_sentry_user(db_user)
        return db_user


async def get_current_active_user_short_session(
    current_user: User = Depends(get_current_user_short_session),
) -> User:
    """Return the current user only if active, without a long request DB session."""
    _require_active(current_user)
    return current_user


async def get_current_user_optional(
    request: Request,
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    """Return the authenticated user if present; otherwise None."""
    if not authorization:
        return None

    try:
        token = _parse_bearer_token(authorization)

        try:
            supabase_user_data = await _verified_claims(token)
        except HTTPException:
            return None

        db_user = await get_or_create_user_from_supabase(db, supabase_user_data)
        _eager_load_user_columns(db_user)
        await db.commit()
        request.state.user_id = getattr(db_user, "id", None)
        _set_sentry_user(db_user)
        return db_user
    except Exception:
        logger.warning("Optional auth resolution failed", exc_info=True)
        await _rollback_optional_auth(db)
        return None


async def get_current_agent(
    current_user: User = Depends(get_current_active_user),
) -> User:
    """Ensure the current user has agent role."""
    if getattr(current_user, "role", None) != UserRole.agent:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "AGENT_REQUIRED",
                "message": "Agent privileges required",
            },
        )
    return current_user


async def get_current_admin(
    current_user: User = Depends(get_current_active_user),
) -> User:
    """Ensure the current user has admin role."""
    if getattr(current_user, "role", None) != UserRole.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMIN_REQUIRED",
                "message": "Admin privileges required",
            },
        )
    return current_user
