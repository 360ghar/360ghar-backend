from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Literal, get_args

from pydantic import AwareDatetime, Field, PositiveInt, StringConstraints, model_validator

from app.schemas.base import WriteModel

Label = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[\w .+-]+$"),
]
Intent = Literal[
    "buy", "rent", "list", "flatmate", "pg", "short_stay", "manage", "invest", "explore"
]


CustomerId = Annotated[PositiveInt, Field(le=9223372036854775807)]


class Touch(WriteModel):
    product: Literal["Ghar", "Flatmates", "Tours", "Stays", "PM"]
    platform: Literal["web", "android", "ios", "other"]
    kind: Literal["Session", "View", "Intent"]
    property_id: CustomerId | None = None
    intent: Intent | None = None
    source: Label | None = None
    medium: Label | None = None
    campaign: Label | None = None
    content: Label | None = None
    term: Label | None = None
    referral: Label | None = None
    landing: Label | None = None

    @model_validator(mode="after")
    def validate_event(self):
        if (
            self.kind == "View"
            and not self.property_id
            or self.kind == "Intent"
            and not self.intent
        ):
            raise ValueError("Missing event subject")
        # Older clients may still send free text. Drop unsafe attribution without
        # losing the valid event or echoing rejected labels in validation errors.
        self.term = None
        for field in ("source", "medium", "campaign", "content", "referral", "landing"):
            value = getattr(self, field)
            if value is None:
                continue
            if field == "source" and value in {
                "Deep link",
                "Google Ads",
                "google.com",
                "google.co.in",
                "bing.com",
                "instagram.com",
                "facebook.com",
                "whatsapp.com",
                "t.co",
            }:
                continue
            if field == "landing" and value in {"Create tour", "Tour viewer", "Shared tour"}:
                continue
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", value):
                if sum(char.isdigit() for char in value) < 7:
                    continue
                if field == "campaign" and re.fullmatch(
                    r"[A-Za-z_-]+20[0-9]{2}-[0-9]{2}-[0-9]{2}", value
                ):
                    try:
                        date.fromisoformat(value[-10:])
                    except ValueError:
                        pass
                    else:
                        continue
            setattr(self, field, None)
        return self


class CustomerAction(WriteModel):
    ids: list[CustomerId] = Field(min_length=1, max_length=50)
    kind: Literal[
        "Note",
        "Task",
        "Complete",
        "Tag",
        "Untag",
        "Stage",
        "Intent",
        "Assign",
        "Balance",
        "Suspend",
        "Reactivate",
        "Revoke",
        "Export",
        "Notify",
    ]
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=240)]
    due: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if len(set(self.ids)) != len(self.ids) or (self.kind == "Task") != bool(self.due):
            raise ValueError("Check recipients and task deadline")
        if self.kind == "Intent" and self.value not in get_args(Intent):
            raise ValueError("Invalid intent")
        if self.kind == "Stage" and self.value not in (
            "New",
            "Assigned",
            "Contacted",
            "Qualified",
            "Visit scheduled",
            "Negotiation",
            "Converted",
            "Lost",
            "Follow-up",
            "Inactive",
        ):
            raise ValueError("Invalid stage")
        if self.kind in ("Complete", "Assign") and (
            not self.value.isdecimal() or len(self.value) > 18 or int(self.value) == 0
        ):
            raise ValueError("Expected an ID")
        if self.kind in ("Complete", "Revoke") and len(self.ids) != 1:
            raise ValueError("Select exactly one customer")
        if self.kind in ("Tag", "Untag") and ("," in self.value or len(self.value) > 40):
            raise ValueError("Expected a single short tag")
        return self
