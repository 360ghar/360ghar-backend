"""World provider interface: who builds the 3D world (``tour_worlds``) of a tour.

``SelfHostedProvider`` queues a GPU job on the tour job queue (``workers/gpu``).
``AtlasProvider`` is a slot for an external world API; it is not configured.
``get_world_provider()`` (package ``__init__``) picks one from ``WORLD_PROVIDER``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ServiceUnavailableException, ValidationException
from app.models.enums import WorldKind
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob

WorldSource = Literal["video", "floor_plan", "photos"]


@dataclass(frozen=True)
class WorldBuildRequest:
    """One world build. ``input_keys`` are R2 upload keys of the tour (private bucket)."""

    tour_id: str
    user_id: int
    kind: WorldKind
    source: WorldSource
    input_keys: list[str]
    params: dict[str, Any] = field(default_factory=dict)


class WorldProviderNotConfigured(ServiceUnavailableException):
    """The world provider is not configured (HTTP 503)."""

    error_code = "WORLD_PROVIDER_NOT_CONFIGURED"
    detail = "The 3D world provider is not configured"


class WorldBuildNotSupported(ValidationException):
    """The provider cannot build this world from these inputs (HTTP 422)."""

    error_code = "WORLD_BUILD_NOT_SUPPORTED"
    detail = "This 3D world build is not supported"


@runtime_checkable
class WorldProvider(Protocol):
    """Starts and cancels world builds. ``start_build`` commits the world and its job."""

    name: str

    def supports(self, request: WorldBuildRequest) -> bool: ...

    async def start_build(
        self, db: AsyncSession, request: WorldBuildRequest
    ) -> tuple[TourWorld, AIJob]: ...

    async def cancel(self, db: AsyncSession, job_id: str, user_id: int) -> bool: ...
