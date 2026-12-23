"""Wire shapes of the tours admin API (``/api/v1/admin/tours``).

Jobs with timing and cost, credit entitlements and adjustments, and the
moderation queue of public tours. The rules live in
``app/services/tour_ai/jobs.py``, ``app/services/tour_credits/`` and
``app/services/tour/moderation.py``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
    model_validator,
)

from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    TourModerationAction,
    TourModerationStatus,
    TourStatus,
    TourTier,
    TourVisibility,
)
from app.schemas.base import UtcDateTime, WriteModel
from app.schemas.tour_credits import TourCreditSummary

# Actions that need a note: the owner and other admins must see the reason.
NOTE_REQUIRED_ACTIONS = frozenset({TourModerationAction.flag, TourModerationAction.reject})
MAX_CREDIT_ADJUST = 100_000
MAX_MONTHLY_GRANT = 1_000_000


def _seconds_between(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round(max((end - start).total_seconds(), 0.0), 3)


def _as_float(value: Any) -> Any:
    """gpu_cost_usd is NUMERIC(10,4); the wire shape is a JSON number."""
    return float(value) if isinstance(value, Decimal) else value


class AdminAIJob(BaseModel):
    """One tour job as an admin sees it: queue state, attempts, credits, GPU cost and timing.

    job_type is the stored string (also for a type this API version does not know).
    queue_wait_s is started_at − created_at, and run_s is completed_at −
    started_at; each is null until both times are set. started_at is the first
    claim, so a retried job counts its retries in run_s.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    job_type: str
    status: AIJobStatus
    queue: AIJobQueue
    user_id: int
    tour_id: str | None = None
    scene_id: str | None = None
    progress: int
    attempts: int
    max_attempts: int
    cost_credits: int
    gpu_seconds: float | None = None
    gpu_cost_usd: Annotated[float | None, BeforeValidator(_as_float)] = None
    external_id: str | None = None
    locked_by: str | None = None
    error_message: str | None = None
    created_at: UtcDateTime
    started_at: UtcDateTime | None = None
    completed_at: UtcDateTime | None = None
    run_after: UtcDateTime | None = None
    lease_until: UtcDateTime | None = None
    heartbeat_at: UtcDateTime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def queue_wait_s(self) -> float | None:
        """Seconds from enqueue to the first claim, or null before the first claim."""
        return _seconds_between(self.created_at, self.started_at)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def run_s(self) -> float | None:
        """Seconds from the first claim to the end, or null while the job has not ended."""
        return _seconds_between(self.started_at, self.completed_at)


class AdminTourCreditSummary(TourCreditSummary):
    """The credits of one user in the current UTC month, for an admin.

    granted_by is the admin who set the tier, or null while the tier follows the role.
    """

    user_id: int
    granted_by: int | None = None


class AdminEntitlementUpdate(WriteModel):
    """Body of PUT /admin/tours/entitlements/{user_id}. monthly_grant null means the tier default."""

    tier: TourTier
    monthly_grant: int | None = Field(default=None, ge=0, le=MAX_MONTHLY_GRANT)


class AdminCreditAdjust(WriteModel):
    """Body of POST /admin/tours/credits/{user_id}/adjust. The note is the reason."""

    delta: int = Field(
        ...,
        ge=-MAX_CREDIT_ADJUST,
        le=MAX_CREDIT_ADJUST,
        description="Credits to add (positive) or take away (negative). Not 0.",
    )
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]

    @field_validator("delta")
    @classmethod
    def _not_zero(cls, value: int) -> int:
        if value == 0:
            raise ValueError("delta must not be 0")
        return value


class AdminTourModerationRequest(WriteModel):
    """Body of POST /admin/tours/{tour_id}/moderation. flag and reject need a note."""

    action: TourModerationAction
    expected_review_revision: str | None = None
    note: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]
        | None
    ) = None

    @model_validator(mode="after")
    def _note_when_required(self) -> AdminTourModerationRequest:
        if self.action in NOTE_REQUIRED_ACTIONS and not self.note:
            raise ValueError(f"note is required for {self.action.value}")
        return self


class AdminTourModerationItem(BaseModel):
    """A tour in the moderation queue. flagged and rejected tours are hidden on public paths."""

    tour_id: str
    title: str
    user_id: int
    status: TourStatus
    visibility: TourVisibility
    moderation_status: TourModerationStatus
    moderation_note: str | None = None
    moderated_by: int | None = None
    moderated_at: UtcDateTime | None = None
    updated_at: UtcDateTime

    @classmethod
    def from_tour(cls, tour: Any) -> AdminTourModerationItem:
        return cls(
            tour_id=tour.id,
            title=tour.title,
            user_id=tour.user_id,
            status=tour.status,
            visibility=tour.visibility,
            moderation_status=tour.moderation_status,
            moderation_note=tour.moderation_note,
            moderated_by=tour.moderated_by,
            moderated_at=tour.moderated_at,
            updated_at=tour.updated_at,
        )


__all__ = [
    "NOTE_REQUIRED_ACTIONS",
    "AdminAIJob",
    "AdminCreditAdjust",
    "AdminEntitlementUpdate",
    "AdminTourCreditSummary",
    "AdminTourModerationItem",
    "AdminTourModerationRequest",
]
