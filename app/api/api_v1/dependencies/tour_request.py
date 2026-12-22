"""The optional retry key for tour creation, capture and assembly."""

from __future__ import annotations

from typing import Annotated

from fastapi import Header

TourRequestHeader = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=128,
        pattern=r"^[!-~]+$",
        description="Reuse this key only to retry the same request as the same owner.",
    ),
]
