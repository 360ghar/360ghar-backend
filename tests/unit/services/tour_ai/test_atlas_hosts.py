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
