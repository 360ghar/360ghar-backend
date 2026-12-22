"""Tours v2 models: 3D worlds and metric plan models of a tour.

Mirrors supabase/migrations/20261216000000_tours_v2_schema.sql. Tour has no ORM
relationship to these tables: the DB FKs cascade on tour delete, and services
query TourWorld and PlanModel directly, so no async lazy load can occur.
JSON shapes: app/schemas/tour_assets.py (GeoAnchor, PlanModelData).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func, text

from app.core.database import Base, db_enum
from app.models.enums import PlanSource, WorldFormat, WorldKind, WorldProvenance, WorldStatus


def _uuid() -> str:
    return str(uuid4())


class TourWorld(Base):
    """A 3D world of a tour: splat, mesh, dollhouse, massing or exterior."""

    __tablename__ = "tour_worlds"
    __table_args__ = (Index("idx_tour_worlds_tour_id", "tour_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tour_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tours.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[WorldKind] = mapped_column(db_enum(WorldKind, "tour_world_kind"), nullable=False)
    format: Mapped[WorldFormat] = mapped_column(
        db_enum(WorldFormat, "tour_world_format"), nullable=False
    )
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # 16 numbers, row-major.
    transform_4x4: Mapped[list[float] | None] = mapped_column(JSONB, nullable=True)
    # {lat, lng, alt_m, heading_deg}
    geo_anchor: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    splat_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provenance: Mapped[WorldProvenance] = mapped_column(
        db_enum(WorldProvenance, "tour_world_provenance"), nullable=False
    )
    status: Mapped[WorldStatus] = mapped_column(
        db_enum(WorldStatus, "tour_world_status"),
        default=WorldStatus.pending,
        server_default=text("'pending'"),
        nullable=False,
    )
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("ai_jobs.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PlanModel(Base):
    """The metric plan (walls, openings, rooms in metres) of one tour floor.

    AI output stays unverified until a person confirms it in the editor.
    """

    __tablename__ = "plan_models"
    __table_args__ = (UniqueConstraint("tour_id", "floor_index", name="uq_plan_models_tour_floor"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    tour_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tours.id", ondelete="CASCADE"), nullable=False
    )
    floor_index: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    floor_plan_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("floor_plans.id", ondelete="SET NULL"), nullable=True
    )
    source: Mapped[PlanSource] = mapped_column(
        db_enum(PlanSource, "plan_model_source"), nullable=False
    )
    plan: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    verified_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class TourRequestKey(Base):
    """Replay a tour operation only for the same caller, scope and request body."""

    __tablename__ = "tour_request_keys"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    scope: Mapped[str] = mapped_column(String(96), primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


__all__ = ["PlanModel", "TourRequestKey", "TourWorld"]
