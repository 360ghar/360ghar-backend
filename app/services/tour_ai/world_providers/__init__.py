"""World providers: who builds the 3D world (``tour_worlds``) of a tour.

``get_world_provider()`` gives the provider named by ``WORLD_PROVIDER``
(``self_hosted`` or ``atlas``).
"""

from __future__ import annotations

from app.config import settings
from app.services.tour_ai.world_providers.atlas import AtlasProvider
from app.services.tour_ai.world_providers.base import (
    WorldBuildNotSupported,
    WorldBuildRequest,
    WorldProvider,
    WorldProviderNotConfigured,
    WorldSource,
)
from app.services.tour_ai.world_providers.self_hosted import SelfHostedProvider


def get_world_provider(name: str | None = None) -> WorldProvider:
    """The provider ``name`` (default ``WORLD_PROVIDER``). An unknown name raises 503."""
    chosen = name or settings.WORLD_PROVIDER
    if chosen == "self_hosted":
        return SelfHostedProvider()
    if chosen == "atlas":
        return AtlasProvider()
    raise WorldProviderNotConfigured(detail=f"Unknown world provider {chosen!r}")


__all__ = [
    "AtlasProvider",
    "SelfHostedProvider",
    "WorldBuildNotSupported",
    "WorldBuildRequest",
    "WorldProvider",
    "WorldProviderNotConfigured",
    "WorldSource",
    "get_world_provider",
]
