"""Tests for the shared-cache limits on public tour writes."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request

from app.api.api_v1.endpoints import public
from app.core.cache.backends.memory import InMemoryCacheBackend
from app.core.cache.manager import CacheManager
from app.schemas.tour import TourEventPayload, ViewerEventType


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/public/tours/test",
            "headers": [],
            "client": ("127.0.0.1", 1234),
        }
    )


@pytest.mark.asyncio
async def test_event_limit_uses_shared_cache_counter(monkeypatch):
    cache = CacheManager(backend=InMemoryCacheBackend(max_size=100))
    await cache.connect()
    monkeypatch.setattr(public, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(public.time, "time", lambda: 60)

    for _ in range(public._EVENT_RATE_LIMIT):
        assert await public._is_event_rate_limited("192.0.2.1") is False
    assert await public._is_event_rate_limited("192.0.2.1") is True


@pytest.mark.asyncio
async def test_like_and_unlike_share_the_same_cache_counter(monkeypatch):
    cache = CacheManager(backend=InMemoryCacheBackend(max_size=100))
    await cache.connect()
    monkeypatch.setattr(public, "get_cache_manager", lambda: cache)
    monkeypatch.setattr(public.time, "time", lambda: 60)

    for _ in range(public._LIKE_RATE_LIMIT - 1):
        assert await public._is_like_rate_limited("192.0.2.2") is False
    assert await public._is_like_rate_limited("192.0.2.2") is False
    assert await public._is_like_rate_limited("192.0.2.2") is True


@pytest.mark.asyncio
async def test_public_rate_limit_errors_include_retry_after(monkeypatch):
    monkeypatch.setattr(public, "_is_event_rate_limited", AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as event_error:
        await public.track_tour_event(
            "not-a-tour",
            _request(),
            TourEventPayload(event_type=ViewerEventType.share),
            db=AsyncMock(),
        )
    assert event_error.value.headers == {"Retry-After": "60"}

    monkeypatch.setattr(public, "_is_like_rate_limited", AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as like_error:
        await public.like_tour("not-a-tour", _request(), db=AsyncMock())
    assert like_error.value.headers == {"Retry-After": "60"}
