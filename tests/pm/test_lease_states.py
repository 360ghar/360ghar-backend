"""Lease states: every status against every end date, and every step that makes a lease active."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models.enums import LeaseStatus
from app.models.pm_leases import Lease
from app.services.pm.lifecycle import expire_leases
from app.services.pm.occupancy import OCCUPIED_LEASE_STATUSES
from app.services.pm.rent_rules import business_today
from app.services.pm_leases import create_lease, list_leases
from tests.pm.test_pm_contract_wave3 import _property, _user

pytestmark = pytest.mark.asyncio


async def _lease(db, owner, prop, tenant, **values) -> Lease:
    """A stored row, past the service rules."""
    today = business_today()
    lease = Lease(
        **{
            "property_id": prop.id,
            "owner_id": owner.id,
            "tenant_user_id": tenant.id if tenant else None,
            "status": LeaseStatus.active,
            "start_date": today - timedelta(days=30),
            "end_date": today + timedelta(days=300),
            "monthly_rent": 20000,
            "security_deposit": 0,
            **values,
        }
    )
    db.add(lease)
    await db.flush()
    await db.refresh(lease)
    return lease


async def test_an_ended_lease_reads_as_expired_before_the_daily_job(db_session):
    """Python reads, SQL filters and lists say what the job stores later, and nothing more."""
    owner = await _user(db_session, name="Owner")
    today = business_today()
    leases = {}
    for status in LeaseStatus:
        for days in (-400, -1, 0, 1, 30, 31, 400):
            prop = await _property(db_session, owner)
            end = today + timedelta(days=days)
            leases[status, days] = await _lease(
                db_session, owner, prop, None, status=status, end_date=end,
                start_date=end - timedelta(days=300),
            )
    read = {case: lease.status for case, lease in leases.items()}
    for (status, days), shown in read.items():
        ended = status in OCCUPIED_LEASE_STATUSES and days < 0
        assert shown == (LeaseStatus.expired if ended else status), (status, days)

    ids = {lease.id: case for case, lease in leases.items()}
    for wanted in LeaseStatus:
        page, _, total = await list_leases(
            db_session, actor=owner, status=wanted, cursor_payload={}, limit=100, with_total=True
        )
        assert {ids[row.id] for row in page} == {c for c, shown in read.items() if shown == wanted}
        assert total == len(page)
    in_sql = await db_session.execute(select(Lease.id, Lease.status).where(Lease.id.in_(ids)))
    assert {ids[row.id]: row.status for row in in_sql} == read

    await expire_leases(db_session, today=today)
    stored = await db_session.execute(
        select(Lease.id, Lease.stored_status).where(Lease.id.in_(ids))
    )
    for lease_id, after_job in stored:
        assert (after_job == LeaseStatus.expired) == (read[ids[lease_id]] == LeaseStatus.expired)


async def test_an_ended_lease_does_not_block_the_next_one(db_session):
    """The same tenant again: the property must point at the new lease and the tenant."""
    owner, tenant = await _user(db_session, name="Owner"), await _user(db_session, name="Tenant")
    prop = await _property(db_session, owner)
    today = business_today()
    old = await _lease(
        db_session, owner, prop, tenant,
        start_date=today - timedelta(days=300), end_date=today - timedelta(days=1),
    )
    prop.current_lease_id, prop.current_tenant_id = old.id, tenant.id
    await db_session.flush()

    new = await create_lease(
        db_session, actor=owner, owner_id=owner.id, property_id=prop.id, tenant_user_id=tenant.id,
        tenant_name=None, tenant_phone=None, tenant_email=None, status=LeaseStatus.active,
        start_date=today, end_date=today + timedelta(days=300), monthly_rent=1, security_deposit=0,
    )
    await db_session.refresh(old)
    await db_session.refresh(prop)
    assert (old.stored_status, new.status) == (LeaseStatus.expired, LeaseStatus.active)
    assert (prop.current_lease_id, prop.current_tenant_id) == (new.id, tenant.id)
