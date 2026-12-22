from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType

from fastapi import HTTPException, Request, status
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import settings
from app.core.cache import get_cache_manager
from app.core.logging import get_logger
from app.infrastructure.errors import error_response

logger = get_logger(__name__)


class RateLimitMiddleware:
    """Rate limiting middleware using fixed-window counter approach.

    Uses two windows (current and previous) to approximate
    a sliding window in O(1) time and space, instead of the
    previous O(n) list-based sliding window.

    Implemented as pure ASGI middleware to avoid BaseHTTPMiddleware
    deprecation in Starlette 1.0+ and to support streaming responses.

    ``PATH_LIMITS`` gives a path its own per-IP limit (calls per period) in its
    own counter, instead of the global one. The path is still counted here, so
    a 413 of the inner BodyLimitMiddleware counts too.
    """

    # The GPU worker sends every job event from a few egress IPs; its route
    # allows 600 calls a minute (app/api/api_v1/endpoints/webhooks/gpu.py).
    PATH_LIMITS: Mapping[str, int] = MappingProxyType({"/api/v1/webhooks/gpu/events": 600})

    def __init__(self, app: ASGIApp, calls: int = 100, period: int = 60, scope: str = "global"):
        self.app = app
        self.calls = calls
        self.period = period
        self.scope = scope

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "/")

        # Skip rate limiting for exempt paths
        if self._is_exempt_path(path):
            await self.app(scope, receive, send)
            return

        # Get client identifier from scope
        client_id = self._get_client_id_from_scope(scope)

        # Check rate limit
        path_limit = self.PATH_LIMITS.get(path)
        limit = self.calls if path_limit is None else path_limit
        if not await self.check_rate_limit(client_id, path, calls=path_limit):
            response = error_response(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "RATE_LIMIT_EXCEEDED",
                "Rate limit exceeded",
                headers={
                    "Retry-After": str(self.period),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Period": str(self.period),
                },
            )
            await response(scope, receive, send)
            return

        # Inject rate-limit headers into the response
        original_send = send
        headers_added = False

        async def send_with_headers(message):
            nonlocal headers_added
            if message["type"] == "http.response.start" and not headers_added:
                headers_added = True
                headers = list(message.get("headers", []))
                headers.append((b"X-RateLimit-Limit", str(limit).encode()))
                headers.append((b"X-RateLimit-Period", str(self.period).encode()))
                message["headers"] = headers
            await original_send(message)

        await self.app(scope, receive, send_with_headers)

    def _is_exempt_path(self, path: str) -> bool:
        """Return True for endpoints that should not be rate limited."""
        exempt_paths = {
            "/",
            "/health",
            "/docs",
            "/redoc",
            "/openapi.json",
            "/openapi.yaml",
        }
        if path in exempt_paths:
            return True

        # FastAPI docs are served under settings.API_V1_STR (e.g. /api/v1/docs)
        if path.endswith("/docs") or path.endswith("/redoc"):
            return True
        if path.endswith("/openapi.json") or path.endswith("/openapi.yaml"):
            return True

        # MCP endpoints use streaming, exempt from rate limiting
        if path.startswith("/mcp"):
            return True

        # SSE endpoints are long-lived streaming connections: a single held-open
        # connection would otherwise consume a client's per-IP request budget on
        # connect. List them explicitly so new routes can't be silently exempted
        # by an accidental ``/sse`` suffix match.
        sse_paths = {
            "/api/v1/agent/chat",
            "/api/v1/agent/chat-public",
        }
        if path in sse_paths:
            return True

        return False

    def _get_client_id_from_scope(self, scope: Scope) -> str:
        """Get unique client identifier from ASGI scope."""
        # Try to get authenticated user ID from scope state
        state = scope.get("state", {})
        if "user_id" in state:
            return f"user:{state['user_id']}"

        # Same trusted-hop rule as the endpoint limiters (headers only, no body read).
        return f"ip:{get_client_ip(Request(scope))}"

    def get_client_id(self, request: Request) -> str:
        """Get unique client identifier from Request (for EndpointRateLimiter)."""
        if hasattr(request.state, "user_id"):
            return f"user:{request.state.user_id}"

        return f"ip:{get_client_ip(request)}"

    async def check_rate_limit(self, client_id: str, path: str, calls: int | None = None) -> bool:
        """Check rate limit using fixed-window counter approach.

        Uses two windows (current and previous) to approximate
        a sliding window in O(1) time and space. ``calls`` (a ``PATH_LIMITS``
        value) uses that limit and a counter of its own for ``path``.
        """
        cache = get_cache_manager()
        # Serverless mode uses an in-memory backend per instance. Redis shares
        # the counter across instances when distributed limits are required.

        now = int(time.time())
        current_window = now // self.period
        previous_window = current_window - 1

        limit = self.calls if calls is None else calls
        bucket = client_id if calls is None else f"{client_id}:{path}"
        current_key = f"rate_limit:{self.scope}:{bucket}:{current_window}"
        previous_key = f"rate_limit:{self.scope}:{bucket}:{previous_window}"

        # INCR is atomic on Redis and the in-memory backend. Increment first so
        # concurrent requests cannot all observe the same current-window count.
        current_count = await cache.incr(current_key, ttl=self.period * 2)
        previous_count = await cache.get_counter(previous_key)

        # Calculate weighted count (previous window contribution decays over time).
        # Use math.ceil so the previous window is never under-counted due to
        # integer truncation — without this, a single request in the previous
        # window is silently dropped when weight < 1.0, allowing the limit to
        # be exceeded by 1.
        elapsed_in_window = now % self.period
        weight = 1.0 - (elapsed_in_window / self.period)
        estimated_count = math.ceil(previous_count * weight) + current_count

        if estimated_count > limit:
            await cache.decr(current_key)
            logger.warning("Rate limit exceeded for %s on %s", client_id, path)
            return False

        return True


def get_client_ip(request: Request) -> str:
    """Return the client IP, trusting only ``settings.TRUSTED_PROXY_HOPS`` proxies.

    Each trusted proxy appends the address it received the request from to
    X-Forwarded-For. The client is therefore ``TRUSTED_PROXY_HOPS`` entries from the
    right. Entries to its left are client-supplied and ignored.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if hops and settings.TRUSTED_PROXY_HOPS > 0:
            # A chain shorter than the hop count clamps to its leftmost entry.
            return hops[max(0, len(hops) - settings.TRUSTED_PROXY_HOPS)]

    # X-Real-IP is not trusted: a client can send any value unless the edge overwrites it.
    return request.client.host if request.client else "unknown"


class EndpointRateLimiter:
    """Decorator for endpoint-specific rate limiting"""

    def __init__(self, calls: int = 10, period: int = 60):
        self.calls = calls
        self.period = period

    def __call__(self, func: Callable) -> Callable:
        async def wrapper(request: Request, *args, **kwargs):
            client_id = self.get_client_id(request)
            endpoint = f"{request.method}:{request.url.path}"

            if not await self.check_rate_limit(client_id, endpoint):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Rate limit exceeded. Max {self.calls} calls per {self.period} seconds",
                    headers={"Retry-After": str(self.period)},
                )

            return await func(request, *args, **kwargs)

        return wrapper

    def get_client_id(self, request: Request) -> str:
        """Get client identifier from request"""
        if hasattr(request.state, "user_id") and request.state.user_id:
            return f"user:{request.state.user_id}"

        return f"ip:{get_client_ip(request)}"

    async def check_rate_limit(self, client_id: str, endpoint: str) -> bool:
        """Count this call in a fixed window and return False once the window is full.

        ``cache.incr`` is atomic on Redis and in memory, so concurrent calls cannot
        overshoot the cap, and the window starts at the first call.
        """
        cache = get_cache_manager()
        key = f"endpoint_limit:{endpoint}:{client_id}"
        return await cache.incr(key, ttl=self.period) <= self.calls

    async def refund(self, client_id: str, endpoint: str) -> None:
        """Take back one count that ``check_rate_limit`` added (a request refused elsewhere)."""
        await get_cache_manager().decr(f"endpoint_limit:{endpoint}:{client_id}")
