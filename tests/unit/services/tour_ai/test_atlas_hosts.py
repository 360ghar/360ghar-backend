"""Reject incomplete provider configuration before any paid task."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services.tour_ai.world_providers import atlas
from app.services.tour_ai.world_providers.base import WorldProviderNotConfigured


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hosts",
    ["", " ", "localhost", "127.0.0.1", "*.example.org", "cdn.example.org,https://bad.example.org"],
)
async def test_no_paid_task_with_missing_or_unsafe_hosts(hosts, monkeypatch):
    monkeypatch.setattr(settings, "WORLD_PROVIDER", "atlas")
    monkeypatch.setattr(settings, "ATLAS_API_KEY", "fake")
    monkeypatch.setattr(settings, "ATLAS_PAID_NO_TRAINING", True)
    monkeypatch.setattr(settings, "ATLAS_DOWNLOAD_HOSTS", hosts)
    client = AsyncMock()
    with pytest.raises(WorldProviderNotConfigured):
        await atlas.task(client, "job", "images2PosedRGBD", {})
    client.post.assert_not_awaited()


def test_download_hosts_are_exact_names(monkeypatch):
    monkeypatch.setattr(settings, "ATLAS_DOWNLOAD_HOSTS", " cdn.example.org, STATIC.example.org ")
    assert atlas._download_hosts() == {"cdn.example.org", "static.example.org"}


@pytest.mark.asyncio
async def test_selected_photo_replaced_during_generation_blocks_storage(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from uuid import uuid4

    from app.models.enums import TourStatus, TourUploadKind
    from app.services.r2 import InMemoryObjectStore, keys
    from app.services.tour_ai.job_registry import NonRetryableJobError

    store = InMemoryObjectStore()
    tour = SimpleNamespace(status=TourStatus.draft, storage_prefix="a" * 24)
    db = AsyncMock()
    get_tour = AsyncMock(return_value=tour)
    inputs = [
        keys.upload_key(tour.storage_prefix, TourUploadKind.capture_frame, uuid4().hex, "jpg")
        for _ in range(2)
    ]
    versions = {}
    for key in inputs:
        await store.put_bytes(store.private_bucket, key, b"frame", content_type="image/jpeg")
        versions[key] = (await store.head(store.private_bucket, key)).etag
    ctx = SimpleNamespace(
        user_id=10,
        tour_id="tour",
        job_id=str(uuid4()),
        payload={
            "world_id": "world",
            "versions": versions,
            "body": {"input_keys": inputs, "mode": "draft", "consent": True},
        },
    )

    @asynccontextmanager
    async def session():
        yield db

    async def generate(*args, **kwargs):
        await store.put_bytes(
            store.private_bucket, inputs[-1], b"changed", content_type="image/jpeg"
        )
        return b"world"

    monkeypatch.setattr(atlas, "enabled", lambda: None)
    monkeypatch.setattr(atlas, "get_bg_session_factory", lambda: session)
    monkeypatch.setattr(atlas, "get_object_store", lambda: store)
    monkeypatch.setattr(atlas, "get_owned_live_tour", get_tour)
    monkeypatch.setattr(atlas, "private_still", lambda image: image)
    monkeypatch.setattr(atlas, "generate", generate)
    monkeypatch.setattr(atlas, "splat_count", lambda data: 1)
    monkeypatch.setattr(atlas, "lock_runner_output", AsyncMock())
    with pytest.raises(NonRetryableJobError, match="Selected photo changed"):
        await atlas.run_atlas(ctx)
    assert get_tour.await_args.kwargs["lock"]
    assert set(store.keys(store.private_bucket)) == set(inputs)
