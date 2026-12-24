"""
360 Virtual Tour Models

This module contains SQLAlchemy models for the 360 virtual tour platform:
- Tour: The main virtual tour entity
- Scene: Individual 360° panorama scenes within a tour
- Hotspot: Interactive elements placed within scenes
- TourAnalyticsEvent: Analytics tracking for tour views and interactions
"""

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func, text

from app.core.database import Base, db_enum
from app.models.enums import (
    AIJobQueue,
    HotspotAutoSource,
    HotspotType,
    SceneProvenance,
    TourLocationSource,
    TourModerationStatus,
    TourSourceMode,
    TourStatus,
    TourVisibility,
)

if TYPE_CHECKING:
    from app.models.users import User


def generate_uuid() -> str:
    """Generate a UUID string for primary keys."""
    return str(uuid4())


class Tour(Base):
    """
    Virtual Tour model.

    A tour is a collection of 360° panoramic scenes that users can navigate through.
    Tours can be published publicly or kept as drafts for editing.
    """

    __tablename__ = "tours"
    __table_args__ = (
        Index("idx_tours_user_id", "user_id"),
        Index(
            "idx_tours_purge_recheck",
            "purge_recheck_at",
            postgresql_where=text("purge_recheck_at IS NOT NULL"),
        ),
        Index("idx_tours_status", "status"),
        Index("idx_tours_user_status", "user_id", "status"),
        # Mirrors supabase/migrations/20261027000000_tour_property_link.sql.
        Index("idx_tours_property_id", "property_id"),
        # Mirrors supabase/migrations/20260723000000_tour_short_code.sql (partial unique index).
        Index(
            "idx_tours_short_code",
            "short_code",
            unique=True,
            postgresql_where=text("short_code IS NOT NULL"),
        ),
        # Mirrors supabase/migrations/20261216000000_tours_v2_schema.sql.
        Index(
            "idx_tours_storage_prefix",
            "storage_prefix",
            unique=True,
            postgresql_where=text("storage_prefix IS NOT NULL"),
        ),
        Index(
            "idx_tours_moderation_flagged",
            "moderation_status",
            postgresql_where=text("moderation_status = 'flagged'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # The listing this tour shows. A property delete unlinks the tour; it does not delete it.
    property_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("properties.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[TourStatus] = mapped_column(
        db_enum(TourStatus, "tour_status"), default=TourStatus.draft, nullable=False
    )
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    short_code: Mapped[str | None] = mapped_column(String(12), nullable=True)
    visibility: Mapped[TourVisibility] = mapped_column(
        db_enum(TourVisibility, "tour_visibility"), default=TourVisibility.private, nullable=False
    )
    is_featured: Mapped[bool] = mapped_column(Boolean, default=False)
    view_count: Mapped[int] = mapped_column(Integer, default=0)
    like_count: Mapped[int] = mapped_column(Integer, default=0)
    share_count: Mapped[int] = mapped_column(Integer, default=0)
    settings: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    thumbnail_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Tours v2 (20261216000000_tours_v2_schema.sql).
    source_mode: Mapped[TourSourceMode | None] = mapped_column(
        db_enum(TourSourceMode, "tour_source_mode"), nullable=True
    )
    # Random R2 key prefix (24 hex characters). Set once on first use; never changes.
    storage_prefix: Mapped[str | None] = mapped_column(String(32), nullable=True)
    purge_recheck_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    generated_media: Mapped[dict | None] = mapped_column(JSONB)
    release_generation: Mapped[str | None] = mapped_column(String(36))
    release_manifest: Mapped[dict | None] = mapped_column(JSONB)

    @property
    def media_release_ready(self) -> bool:
        """Check delivery prerequisites without exposing private media metadata."""
        from app.config import settings

        if settings.TOUR_MEDIA_ORIGIN_LOCKED:
            return (
                bool(self.release_generation)
                and isinstance(self.release_manifest, dict)
                and bool(self.release_manifest)
            )
        return (
            settings.ENVIRONMENT != "production"
            and self.release_manifest is None
            and not self.generated_media
        )

    reviewed_digest: Mapped[str | None] = mapped_column(String(64))
    moderation_status: Mapped[TourModerationStatus] = mapped_column(
        db_enum(TourModerationStatus, "tour_moderation_status"),
        default=TourModerationStatus.none,
        server_default=text("'none'"),
        nullable=False,
    )
    moderation_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    moderated_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    moderated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships. moderated_by is a second FK to users, so user names user_id.
    # tour_worlds and plan_models have no ORM link: the DB FKs cascade, and services
    # query TourWorld and PlanModel directly (no async lazy load).
    user: Mapped["User"] = relationship("User", back_populates="tours", foreign_keys=[user_id])
    scenes: Mapped[list["Scene"]] = relationship(
        "Scene",
        back_populates="tour",
        cascade="all, delete-orphan",
        # Match assembly and owner media checks when two positions coincide.
        order_by=lambda: (Scene.order_index, Scene.id),
    )
    floor_plans: Mapped[list["FloorPlan"]] = relationship(
        "FloorPlan",
        order_by="FloorPlan.floor_number",
        passive_deletes=True,
    )

    @property
    def scene_count(self) -> int:
        """Get the number of scenes in this tour."""
        return len(self.scenes) if self.scenes else 0


class Scene(Base):
    """
    Scene model for 360° panoramic images within a tour.

    Each scene represents a single 360° panorama with its own hotspots
    and view settings.
    """

    __tablename__ = "scenes"
    __table_args__ = (
        Index("idx_scenes_tour_id", "tour_id"),
        Index("idx_scenes_order", "tour_id", "order_index"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    tour_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tours.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    image_url: Mapped[str] = mapped_column(String(500), nullable=False)
    thumbnail_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    vr_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    scene_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    is_processed: Mapped[bool] = mapped_column(Boolean, default=False)
    processing_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Tours v2 (20261216000000_tours_v2_schema.sql). Shapes: app/schemas/tour_assets.py.
    position_m: Mapped[dict | None] = mapped_column(JSONB, nullable=True)  # {x, y, z, estimated}
    heading_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    floor_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    room_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    assets: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    provenance: Mapped[SceneProvenance | None] = mapped_column(
        db_enum(SceneProvenance, "scene_provenance"), nullable=True
    )
    capture_meta: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # Relationships
    tour: Mapped["Tour"] = relationship("Tour", back_populates="scenes")
    hotspots: Mapped[list["Hotspot"]] = relationship(
        "Hotspot",
        back_populates="scene",
        cascade="all, delete-orphan",
        order_by="Hotspot.order_index",
        foreign_keys="Hotspot.scene_id",
    )


class Hotspot(Base):
    """
    Hotspot model for interactive elements within scenes.

    Hotspots can be navigation points (linking to other scenes),
    information popups, audio/video players, or custom elements.
    """

    __tablename__ = "hotspots"
    __table_args__ = (
        Index("idx_hotspots_scene_id", "scene_id"),
        # Partial index from the base DDL (20260621000002_tours_and_media.sql).
        Index(
            "idx_hotspots_target_scene",
            "target_scene_id",
            postgresql_where=text("target_scene_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    scene_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("scenes.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[HotspotType] = mapped_column(
        db_enum(HotspotType, "hotspot_type"), default=HotspotType.info, nullable=False
    )
    position: Mapped[dict] = mapped_column(JSONB, nullable=False)  # {yaw, pitch, radius?}
    target_scene_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("scenes.id", ondelete="CASCADE"), nullable=True
    )
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    icon: Mapped[str | None] = mapped_column(String(50), nullable=True)
    icon_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    icon_color: Mapped[str | None] = mapped_column(String(7), nullable=True)  # #RRGGBB
    icon_size: Mapped[int] = mapped_column(
        Integer, default=32, server_default=text("32"), nullable=False
    )
    content: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    custom_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Who placed the hotspot. NULL on rows written before tours v2 (clients treat it as manual).
    auto_source: Mapped[HotspotAutoSource | None] = mapped_column(
        db_enum(HotspotAutoSource, "hotspot_auto_source"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # Relationships
    scene: Mapped["Scene"] = relationship(
        "Scene", back_populates="hotspots", foreign_keys=[scene_id]
    )


class TourAnalyticsEvent(Base):
    """
    Analytics event tracking for tours.

    Records various user interactions like tour views, scene navigation,
    hotspot clicks, and shares for analytics purposes.
    """

    __tablename__ = "tour_analytics_events"
    __table_args__ = (
        Index("idx_analytics_tour_id", "tour_id"),
        Index("idx_analytics_created_at", "created_at"),
        Index("idx_analytics_event_type", "tour_id", "event_type"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tour_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tours.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    scene_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    hotspot_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    event_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    device_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    browser: Mapped[str | None] = mapped_column(String(50), nullable=True)
    os: Mapped[str | None] = mapped_column(String(50), nullable=True)
    screen_resolution: Mapped[str | None] = mapped_column(String(20), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class AIJob(Base):
    """
    AI Processing Job model.

    Tracks the status of AI processing tasks like scene analysis,
    hotspot suggestions, and description generation.
    """

    __tablename__ = "ai_jobs"
    __table_args__ = (
        Index("idx_ai_jobs_user_id", "user_id"),
        Index("idx_ai_jobs_status", "status"),
        Index("idx_ai_jobs_tour_id", "tour_id"),
        # Mirrors supabase/migrations/20261216000100_tours_v2_queue_and_credits.sql.
        Index(
            "idx_ai_jobs_claim",
            "queue",
            "run_after",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "idx_ai_jobs_lease",
            "lease_until",
            postgresql_where=text("status = 'processing'"),
        ),
        Index("idx_ai_jobs_type_created", "job_type", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    tour_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    scene_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    job_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # analyze_scenes, suggest_hotspots, generate_descriptions
    status: Mapped[str] = mapped_column(
        String(20), default="pending"
    )  # pending, processing, completed, failed, cancelled
    progress: Mapped[int] = mapped_column(Integer, default=0)  # 0-100
    retry_count: Mapped[int] = mapped_column(Integer, default=0)  # Number of retry attempts
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # Durable queue (20261216000100_tours_v2_queue_and_credits.sql).
    queue: Mapped[AIJobQueue] = mapped_column(
        db_enum(AIJobQueue, "ai_job_queue"),
        default=AIJobQueue.cpu,
        server_default=text("'cpu'"),
        nullable=False,
    )
    # Handler arguments. NULL marks a legacy row written before the queue; it never runs.
    # none_as_null: Python None is stored as SQL NULL, never as JSON null, so
    # ``payload IS NULL`` finds every row without arguments.
    payload: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    input_ref: Mapped[str | None] = mapped_column(String(500), nullable=True)
    attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, default=3, server_default=text("3"), nullable=False
    )
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), server_default=func.now(), nullable=False
    )
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    cost_credits: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    gpu_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    gpu_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)


# ====================
# Additional Tour Data Models
# ====================


class MediaFile(Base):
    """Media file metadata for uploads and processing."""

    __tablename__ = "media_files"
    __table_args__ = (
        Index("idx_media_files_user_id", "user_id"),
        Index("idx_media_files_mime_type", "mime_type"),
        Index("idx_media_files_folder", "folder"),
        Index("idx_media_files_visibility", "visibility"),
        Index("idx_media_files_processed", "is_processed"),
        Index("idx_media_files_created_at", "created_at"),
        Index("idx_media_files_expires_at", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    tour_id: Mapped[str | None] = mapped_column(
        ForeignKey("tours.id", ondelete="SET NULL"), nullable=True
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    original_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    file_url: Mapped[str] = mapped_column(String(512), nullable=False)
    thumbnail_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cdn_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration: Mapped[int | None] = mapped_column(Integer, nullable=True)
    folder: Mapped[str | None] = mapped_column(String(255), nullable=True)
    visibility: Mapped[str] = mapped_column(String(20), default="private")
    is_processed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Upload tracking fields
    upload_status: Mapped[str] = mapped_column(String(20), default="complete")
    bucket_name: Mapped[str | None] = mapped_column(String(100), default="360ghar-storage")
    storage_path: Mapped[str | None] = mapped_column(String(512), nullable=True)


class TourLocation(Base):
    """Location metadata for tours."""

    __tablename__ = "tour_locations"
    __table_args__ = (
        Index("idx_locations_tour_id", "tour_id"),
        Index("idx_locations_country_city", "country", "city"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    tour_id: Mapped[str] = mapped_column(ForeignKey("tours.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    postal_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    elevation: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Compass bearing (true north, clockwise, 0 <= h < 360) of plan +z.
    heading_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Tours v2 P1: who wrote the row, and the accuracy of the GPS fix and heading.
    source: Mapped[TourLocationSource | None] = mapped_column(
        db_enum(TourLocationSource, "tour_location_source"), nullable=True
    )
    accuracy_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    heading_accuracy_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class FloorPlan(Base):
    """Floor plan images and markers for tours."""

    __tablename__ = "floor_plans"
    __table_args__ = (Index("idx_floor_plans_tour_id", "tour_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    tour_id: Mapped[str] = mapped_column(ForeignKey("tours.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    image_url: Mapped[str] = mapped_column(String(512), nullable=False)
    floor_number: Mapped[int] = mapped_column(Integer, default=1)
    markers: Mapped[list] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CustomDomain(Base):
    """Custom domain configuration for branded tour URLs."""

    __tablename__ = "custom_domains"
    __table_args__ = (
        Index("idx_custom_domains_user_id", "user_id"),
        Index("idx_custom_domains_domain", "domain"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    domain: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    verification_status: Mapped[str] = mapped_column(String(20), default="pending")
    ssl_status: Mapped[str] = mapped_column(String(20), default="pending")
    verification_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TourLike(Base):
    """One viewer's like on a tour. The primary key counts a like once per viewer.

    viewer_key is the client IP as the server sees it (get_client_ip). A client session id
    is not used, because a client can change it on every request.
    """

    __tablename__ = "tour_likes"

    tour_id: Mapped[str] = mapped_column(
        ForeignKey("tours.id", ondelete="CASCADE"), primary_key=True
    )
    viewer_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TourShareLink(Base):
    """One opaque recipient link. No contact details are stored."""

    __tablename__ = "tour_share_links"
    __table_args__ = (Index("uq_tour_share_request", "tour_id", "request_id", unique=True),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    tour_id: Mapped[str] = mapped_column(String(36), ForeignKey("tours.id", ondelete="CASCADE"))
    code: Mapped[str] = mapped_column(String(32), unique=True)
    request_id: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TourShareOpen(Base):
    """Deduplicate opens with a per-link digest, never a raw viewer identifier."""

    __tablename__ = "tour_share_opens"
    link_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tour_share_links.id", ondelete="CASCADE"), primary_key=True
    )
    session_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
