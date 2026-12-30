"""Shared "occupied" definition: one lease status set for lists, reports and dashboards."""

from __future__ import annotations

from sqlalchemy import and_, exists, select

from app.models.pm_leases import OCCUPIED_LEASE_STATUSES, Lease
from app.models.properties import Property

__all__ = ["OCCUPIED_LEASE_STATUSES", "active_lease_exists"]


def active_lease_exists():  # noqa: ANN201 - SQLAlchemy Exists expression
    """Correlated EXISTS: the property has an occupying lease."""
    return exists(
        select(1).where(
            and_(
                Lease.property_id == Property.id,
                Lease.status.in_(OCCUPIED_LEASE_STATUSES),
            )
        )
    )
