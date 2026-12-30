"""Shared "occupied" definition: one lease status set for lists, reports and dashboards."""

from __future__ import annotations

from sqlalchemy import and_, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pm_leases import OCCUPIED_LEASE_STATUSES, Lease
from app.models.properties import Property
from app.schemas.property import Property as PropertySchema

__all__ = ["OCCUPIED_LEASE_STATUSES", "active_lease_exists", "clear_ended_leases"]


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


async def clear_ended_leases(db: AsyncSession, props: list[PropertySchema]) -> None:
    """Drop the current lease and tenant of a property once that lease has ended.

    The daily job clears the stored pointers. Until it runs, the response does it.
    """
    lease_ids = [prop.current_lease_id for prop in props if prop.current_lease_id is not None]
    if not lease_ids:
        return
    current = set(
        await db.scalars(
            select(Lease.id).where(
                Lease.id.in_(lease_ids), Lease.status.in_(OCCUPIED_LEASE_STATUSES)
            )
        )
    )
    for prop in props:
        if prop.current_lease_id not in current:
            prop.current_lease_id = None
            prop.current_tenant_id = None
