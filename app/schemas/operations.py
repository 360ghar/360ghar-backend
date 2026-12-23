from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints

from app.models.enums import AgentInteractionType
from app.schemas.base import WriteModel
from app.schemas.customer import CustomerId

Capability = Literal["finance", "team", "campaigns", "products", "export", "review", "assistant"]


class Operation(WriteModel):
    action: Literal[
        "Create",
        "Update",
        "Contact",
        "Shortlist",
        "Grant",
        "Target",
        "Rules",
        "Draft",
        "Approve",
        "Cancel",
        "Availability",
        "Export",
        "Ask",
        "Complete",
        "Review",
    ]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
    target: CustomerId | None = None
    customer: CustomerId | None = None
    property_id: CustomerId | None = None
    agent: CustomerId | None = None
    title: str = Field("", max_length=140)
    category: Literal[
        "Follow-up",
        "Inspection",
        "Support",
        "Approval",
        "Reassignment",
        "Verification",
        "Payment review",
        "Correction",
        "Reminder",
    ] = "Follow-up"
    priority: Literal["Normal", "High", "Urgent"] = "Normal"
    due: AwareDatetime | None = None
    status: Literal["Open", "In progress", "Escalated", "Resolved", "Approved", "Rejected"] = "Open"
    modules: list[Capability] = Field(default_factory=list, max_length=7)
    audience: Literal["Inactive", "New", "High intent", "Incomplete onboarding"] = "New"
    capacity: int = Field(0, ge=0, le=100000)
    monthly_target: int = Field(0, ge=0, le=100000)
    commission_bps: int = Field(0, ge=0, le=10000)
    sla_hours: int = Field(24, ge=1, le=720)
    inactivity_days: int = Field(30, ge=1, le=365)
    priority_score: int = Field(20, ge=1, le=100)
    available: bool | None = None
    channel: AgentInteractionType = AgentInteractionType.call
