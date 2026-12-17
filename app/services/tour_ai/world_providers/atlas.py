"""``AtlasProvider``: a slot for an external world-building API. Not configured.

Every method raises ``WorldProviderNotConfigured`` (503). A later task adds
the real client, its settings and its terms check.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob
from app.services.tour_ai.world_providers.base import (
    WorldBuildRequest,
    WorldProviderNotConfigured,
)

_NOT_CONFIGURED = "The Atlas world provider is not configured"


class AtlasProvider:
    name = "atlas"

    def supports(self, request: WorldBuildRequest) -> bool:
        raise WorldProviderNotConfigured(detail=_NOT_CONFIGURED)

    async def start_build(
        self, db: AsyncSession, request: WorldBuildRequest
    ) -> tuple[TourWorld, AIJob]:
        raise WorldProviderNotConfigured(detail=_NOT_CONFIGURED)

    async def cancel(self, db: AsyncSession, job_id: str, user_id: int) -> bool:
        raise WorldProviderNotConfigured(detail=_NOT_CONFIGURED)
