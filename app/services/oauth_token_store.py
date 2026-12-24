"""
OAuth Token Store Service

Manages OAuth tokens, authorization codes, and sessions
using the centralized CacheManager for all storage operations.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from app.core.cache import get_cache_manager
from app.core.logging import get_logger

logger = get_logger(__name__)

MAX_USER_TOKEN_REFERENCES = 10
USER_TOKEN_REFERENCE_TTL_SECONDS = 24 * 60 * 60


class OAuthStorageError(Exception):
    """Raised when OAuth token store cannot persist or retrieve security-critical data."""
    pass


class OAuthTokenStore:
    """OAuth token store delegating to the app-wide CacheManager.

    All storage operations (Redis / in-memory / null) are handled by
    CacheManager's backend selection and fallback chain.  This class
    only provides OAuth-specific key conventions and consume-on-read
    semantics for auth codes.
    """

    @staticmethod
    def _key(prefix: str, identifier: str) -> str:
        return f"oauth:{prefix}:{identifier}"

    @staticmethod
    def _valid_user_token_references(existing: Any, cutoff: float) -> list[dict[str, Any]]:
        if not isinstance(existing, list):
            if existing is not None:
                logger.warning("Discarding malformed OAuth user token reference cache")
            return []

        references: list[dict[str, Any]] = []
        for token in existing:
            if not isinstance(token, Mapping):
                logger.warning("Discarding malformed OAuth user token reference")
                continue
            if token.get("created_at", 0) > cutoff:
                references.append(dict(token))
        return references[-MAX_USER_TOKEN_REFERENCES:]

    def _ensure_cache_available(self) -> None:
        """Ensure cache backend is not NullCacheBackend for security-critical operations."""
        from app.core.cache.manager import NullCacheBackend

        cache = get_cache_manager()
        if isinstance(cache.backend, NullCacheBackend):
            raise OAuthStorageError(
                "OAuth token store cannot operate with NullCacheBackend — "
                "configure Redis or in-memory cache for production"
            )

    # ------------------------------------------------------------------
    # Authorization Codes
    # ------------------------------------------------------------------

    async def store_auth_code(
        self,
        code: str,
        user_id: str,
        client_id: str,
        redirect_uri: str | None,
        scope: str,
        code_challenge: str | None = None,
        code_challenge_method: str | None = None,
        resource: str | None = None,
        expires_in: int = 600,
    ) -> bool:
        self._ensure_cache_available()
        try:
            cache = get_cache_manager()
            data = {
                "user_id": user_id,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "resource": resource,
                "created_at": time.time(),
                "expires_at": time.time() + expires_in,
            }
            await cache.set(self._key("auth_code", code), data, ttl=expires_in)
            logger.debug("Stored auth code", extra={"user_id": user_id, "client_id": client_id})
            return True
        except Exception as e:
            logger.error("Failed to store auth code: %s", e)
            raise OAuthStorageError(f"Failed to store auth code: {e}") from e

    async def get_auth_code(self, code: str) -> dict[str, Any] | None:
        """Retrieve and consume an authorization code (one-time use, atomic)."""
        try:
            cache = get_cache_manager()
            key = self._key("auth_code", code)
            data = await cache.get_and_delete(key)
            if data is None:
                logger.debug("Auth code not found or already consumed")
                return None
            if not isinstance(data, Mapping):
                logger.warning("Auth code payload was malformed")
                return None
            # Check if expired (belt-and-suspenders for in-memory backend)
            if time.time() > data.get("expires_at", 0):
                logger.debug("Auth code expired")
                return None
            logger.debug("Auth code retrieved and consumed", extra={"user_id": data.get("user_id")})
            return dict[str, Any](data)
        except Exception as e:
            # Surface infrastructure failures (e.g. cache backend down) instead of
            # returning None, which the token endpoint would misreport as
            # invalid_grant and hide outages from operators.
            logger.error("Failed to get auth code: %s", e)
            raise OAuthStorageError(f"Failed to get auth code: {e}") from e

    # ------------------------------------------------------------------
    # Access & Refresh Tokens
    # ------------------------------------------------------------------

    async def store_oauth_tokens(
        self,
        access_token: str,
        refresh_token: str,
        user_id: str,
        scope: str,
        client_id: str | None = None,
        resource: str | None = None,
        access_token_expires_in: int = 3600,
        refresh_token_expires_in: int = 2592000,
    ) -> bool:
        self._ensure_cache_available()
        try:
            cache = get_cache_manager()
            now = time.time()

            access_data = {
                "user_id": user_id,
                "scope": scope,
                "client_id": client_id,
                "resource": resource,
                "token_type": "Bearer",
                "created_at": now,
                "expires_at": now + access_token_expires_in,
                "refresh_token": refresh_token,
            }
            refresh_data = {
                "user_id": user_id,
                "scope": scope,
                "client_id": client_id,
                "resource": resource,
                "created_at": now,
                "expires_at": now + refresh_token_expires_in,
                "access_token": access_token,
            }

            user_tokens_key = self._key("user_tokens", user_id)
            cutoff = now - USER_TOKEN_REFERENCE_TTL_SECONDS
            existing = self._valid_user_token_references(
                await cache.get(user_tokens_key),
                cutoff,
            )
            existing.append({
                "access_token": access_token,
                "refresh_token": refresh_token,
                "client_id": client_id,
                "created_at": now,
            })
            existing = existing[-MAX_USER_TOKEN_REFERENCES:]

            access_stored = await cache.set(
                self._key("access_token", access_token),
                access_data,
                ttl=access_token_expires_in,
            )
            if not access_stored:
                raise OAuthStorageError("cache rejected access token write")

            refresh_stored = await cache.set(
                self._key("refresh_token", refresh_token),
                refresh_data,
                ttl=refresh_token_expires_in,
            )
            if not refresh_stored:
                await cache.delete(self._key("access_token", access_token))
                raise OAuthStorageError("cache rejected refresh token write")

            references_stored = await cache.set(
                user_tokens_key,
                existing,
                ttl=refresh_token_expires_in,
            )
            if not references_stored:
                await cache.delete(self._key("access_token", access_token))
                await cache.delete(self._key("refresh_token", refresh_token))
                raise OAuthStorageError("cache rejected user token reference write")

            logger.debug("Stored OAuth tokens for user %s", user_id)
            return True
        except Exception as e:
            logger.error("Failed to store OAuth tokens: %s", e)
            raise OAuthStorageError(f"Failed to store OAuth tokens: {e}") from e

    async def get_access_token(self, access_token: str) -> dict[str, Any] | None:
        try:
            cache = get_cache_manager()
            data = await cache.get(self._key("access_token", access_token))
            if data is None:
                logger.debug("Access token not found")
                return None
            # Belt-and-suspenders expiry check
            if time.time() > data.get("expires_at", 0):
                await cache.delete(self._key("access_token", access_token))
                logger.debug("Access token expired")
                return None
            logger.debug("Access token found", extra={"user_id": data.get("user_id")})
            return dict[str, Any](data)
        except Exception as e:
            logger.error("Failed to get access token: %s", e)
            return None

    async def get_refresh_token(self, refresh_token: str) -> dict[str, Any] | None:
        try:
            cache = get_cache_manager()
            data = await cache.get(self._key("refresh_token", refresh_token))
            if data is None:
                return None
            if time.time() > data.get("expires_at", 0):
                await cache.delete(self._key("refresh_token", refresh_token))
                return None
            return dict[str, Any](data)
        except Exception as e:
            logger.error("Failed to get refresh token: %s", e)
            return None

    async def revoke_token(self, token: str) -> bool:
        try:
            cache = get_cache_manager()
            await cache.delete(self._key("access_token", token))
            logger.debug("Revoked access token")
            return True
        except Exception as e:
            logger.error("Failed to revoke token: %s", e)
            return False

    async def delete_refresh_token(self, refresh_token: str) -> bool:
        try:
            cache = get_cache_manager()
            await cache.delete(self._key("refresh_token", refresh_token))
            return True
        except Exception as e:
            logger.error("Failed to delete refresh token: %s", e)
            return False

    async def revoke_refresh_token(self, refresh_token: str) -> bool:
        try:
            refresh_data = await self.get_refresh_token(refresh_token)
            if refresh_data and refresh_data.get("access_token"):
                await self.revoke_token(refresh_data["access_token"])
            await self.delete_refresh_token(refresh_token)
            return True
        except Exception as e:
            logger.error("Failed to revoke refresh token: %s", e)
            return False

    async def revoke_token_pair(
        self,
        *,
        access_token: str | None = None,
        refresh_token: str | None = None,
    ) -> bool:
        try:
            if refresh_token:
                refresh_data = await self.get_refresh_token(refresh_token)
                if refresh_data and refresh_data.get("access_token"):
                    await self.revoke_token(refresh_data["access_token"])
                await self.delete_refresh_token(refresh_token)

            if access_token:
                access_data = await self.get_access_token(access_token)
                if access_data and access_data.get("refresh_token"):
                    await self.delete_refresh_token(access_data["refresh_token"])
                await self.revoke_token(access_token)

            return True
        except Exception as e:
            logger.error("Failed to revoke token pair: %s", e)
            return False

    # ------------------------------------------------------------------
    # OAuth Sessions
    # ------------------------------------------------------------------

    async def store_oauth_session(
        self,
        session_id: str,
        client_id: str,
        redirect_uri: str | None,
        scope: str,
        state: str | None = None,
        code_challenge: str | None = None,
        code_challenge_method: str | None = None,
        resource: str | None = None,
        expires_in: int = 1800,
    ) -> bool:
        self._ensure_cache_available()
        try:
            cache = get_cache_manager()
            data = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "resource": resource,
                "created_at": time.time(),
                "expires_at": time.time() + expires_in,
            }
            await cache.set(self._key("session", session_id), data, ttl=expires_in)
            return True
        except Exception as e:
            logger.error("Failed to store OAuth session: %s", e)
            raise OAuthStorageError(f"Failed to store OAuth session: {e}") from e

    async def get_oauth_session(self, session_id: str) -> dict[str, Any] | None:
        try:
            cache = get_cache_manager()
            data = await cache.get(self._key("session", session_id))
            if data is None:
                return None
            if time.time() > data.get("expires_at", 0):
                await cache.delete(self._key("session", session_id))
                return None
            return dict[str, Any](data)
        except Exception as e:
            logger.error("Failed to get OAuth session: %s", e)
            return None

    async def delete_session(self, session_id: str) -> bool:
        try:
            cache = get_cache_manager()
            await cache.delete(self._key("session", session_id))
            return True
        except Exception as e:
            logger.error("Failed to delete OAuth session: %s", e)
            return False

    # ------------------------------------------------------------------
    # Dynamic Client Registration (RFC 7591)
    # ------------------------------------------------------------------

    async def store_client(
        self,
        client_id: str,
        metadata: dict[str, Any],
        expires_in: int | None = None,
    ) -> bool:
        try:
            cache = get_cache_manager()
            data = {
                **metadata,
                "client_id": client_id,
                "client_id_issued_at": int(time.time()),
            }
            if expires_in:
                data["expires_at"] = time.time() + expires_in
                await cache.set(self._key("client", client_id), data, ttl=expires_in)
            else:
                # No expiry — use a very long TTL (10 years) since CacheManager requires one
                await cache.set(self._key("client", client_id), data, ttl=315360000)
            logger.info("Stored OAuth client: %s", client_id)
            return True
        except Exception as e:
            logger.error("Failed to store OAuth client: %s", e)
            raise OAuthStorageError(f"Failed to store OAuth client: {e}") from e

    async def get_client(self, client_id: str) -> dict[str, Any] | None:
        try:
            cache = get_cache_manager()
            data = await cache.get(self._key("client", client_id))
            if data is None:
                return None
            if "expires_at" in data and time.time() > data["expires_at"]:
                await cache.delete(self._key("client", client_id))
                return None
            # Sanitize optional string fields
            for field in ["client_uri", "logo_uri"]:
                if field in data and data[field] is None:
                    data[field] = ""
            return dict[str, Any](data)
        except Exception as e:
            logger.error("Failed to get OAuth client: %s", e)
            return None


# Global token store instance
oauth_token_store = OAuthTokenStore()
