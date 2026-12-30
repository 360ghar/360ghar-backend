"""Lease states: every status against every end date, and every step that makes a lease active."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.exceptions import BadRequestException
from app.models.enums import LeaseStatus
from app.models.pm_leases import Lease
from app.services.pm.lifecycle import expire_leases
from app.services.pm.occupancy import OCCUPIED_LEASE_STATUSES
from app.services.pm.rent_rules import business_today
from app.services.pm_leases import activate_lease, create_lease, list_leases, renew_lease
from tests.pm.test_pm_contract_wave3 import _client, _property, _user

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


async def test_a_property_is_vacant_once_its_lease_has_ended(test_app, db_session):
    """The property list and page say the same as the lease before the daily job clears them."""
    owner, tenant = await _user(db_session, name="Owner"), await _user(db_session, name="Tenant")
    today = business_today()
    for days in (-1, 0):
        prop = await _property(db_session, owner)
        lease = await _lease(
            db_session, owner, prop, tenant, end_date=today + timedelta(days=days)
        )
        prop.current_lease_id, prop.current_tenant_id = lease.id, tenant.id
        await db_session.flush()
        async with await _client(test_app, owner) as client:
            page = (await client.get("/api/v1/pm/properties")).json()["items"]
            shown = [row for row in page if row["id"] == prop.id]
            shown.append((await client.get(f"/api/v1/pm/properties/{prop.id}")).json()["property"])
            changed = await client.patch(
                f"/api/v1/pm/properties/{prop.id}", json={"payment_due_day": 3}
            )
        shown.append(changed.json())
        want = (None, None) if days < 0 else (lease.id, tenant.id)
        assert [(row["current_lease_id"], row["current_tenant_id"]) for row in shown] == [want] * 3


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


async def test_a_renewal_retires_the_old_lease_only_when_the_new_one_starts(db_session):
    """Every kind of tenant, renewed at once or as a draft that is made active later."""
    owner = await _user(db_session, name="Owner")
    account = await _user(db_session, name="Tenant")
    typed = {"tenant_name": "Typed", "tenant_phone": "+919000000001"}
    today = business_today()
    terms = {
        "actor": owner,
        "start_date": today,
        "end_date": today + timedelta(days=600),
    }
    for tenant, details, make_active in (
        (account, {}, False), (None, typed, False), (account, {}, True), (None, {}, True),
    ):
        prop = await _property(db_session, owner)
        old = await _lease(db_session, owner, prop, tenant, **details)
        prop.current_lease_id = old.id
        await db_session.flush()

        new = await renew_lease(db_session, lease_id=old.id, make_active=make_active, **terms)
        if not make_active:
            await db_session.refresh(prop)
            assert (old.status, new.status) == (LeaseStatus.active, LeaseStatus.draft)
            assert prop.current_lease_id == old.id
            new = await activate_lease(db_session, actor=owner, lease_id=new.id)
        await db_session.refresh(prop)
        assert (old.status, new.status) == (LeaseStatus.renewed, LeaseStatus.active)
        assert (prop.current_lease_id, prop.current_tenant_id) == (new.id, new.tenant_user_id)


async def test_a_renewal_does_not_replace_a_running_lease_before_it_starts(db_session):
    """Whatever the dates, the months until the new start stay billable on the old lease."""
    owner, tenant = await _user(db_session, name="Owner"), await _user(db_session, name="Tenant")
    today = business_today()
    for start in (-30, 0, 1, 90, 301):
        for old_end in (-1, 0, 89, 300):
            for make_active in (False, True):
                case = (start, old_end, make_active)
                if make_active and old_end < 0:
                    continue  # an ended lease cannot be renewed
                prop = await _property(db_session, owner)
                old = await _lease(
                    db_session, owner, prop, tenant, end_date=today + timedelta(days=old_end)
                )
                prop.current_lease_id = old.id
                dates = {
                    "start_date": today + timedelta(days=start),
                    "end_date": today + timedelta(days=600),
                }
                draft = await _lease(
                    db_session, owner, prop, tenant, status=LeaseStatus.draft, **dates
                )
                if make_active:
                    step = renew_lease(
                        db_session, actor=owner, lease_id=old.id, make_active=True, **dates
                    )
                else:
                    step = activate_lease(db_session, actor=owner, lease_id=draft.id)
                if start > 0 and old_end >= 0:
                    with pytest.raises(BadRequestException, match="still runs"):
                        await step
                    current = old
                else:
                    current = await step
                await db_session.refresh(old)
                await db_session.refresh(prop)
                assert (old.status == LeaseStatus.active) == (current is old), case
                assert current.status == LeaseStatus.active, case
                assert prop.current_lease_id == current.id, case


async def test_activating_every_status_against_every_current_lease(db_session):
    owner = await _user(db_session, name="Owner")
    one, two = await _user(db_session, name="One"), await _user(db_session, name="Two")
    today = business_today()
    typed = {"tenant_name": "Typed", "tenant_phone": "+919000000001"}
    ended = {"end_date": today - timedelta(days=1)}
    # The current lease of the property and whether a draft of tenant one or Typed replaces it.
    current = {
        "none": (None, None),
        "same account": ((one, {}), True),
        "same account, notice window": ((one, {"status": LeaseStatus.expiring_soon}), True),
        "other account": ((two, {}), False),
        "typed": ((None, typed), False),
        "nobody": ((None, {}), False),
        "other account, ended": ((two, ended), None),
    }
    for status in LeaseStatus:
        for case, (now, same) in current.items():
            if now and status in OCCUPIED_LEASE_STATUSES:
                continue  # the unique index allows one
            prop = await _property(db_session, owner)
            old = await _lease(db_session, owner, prop, now[0], **now[1]) if now else None
            before = old.status if old else None
            lease = await _lease(db_session, owner, prop, one, status=status)
            allowed = status in OCCUPIED_LEASE_STATUSES or (
                status == LeaseStatus.draft and same is not False
            )
            try:
                result = await activate_lease(db_session, actor=owner, lease_id=lease.id)
                assert allowed, (status, case)
                assert result.status in OCCUPIED_LEASE_STATUSES
            except BadRequestException:
                assert not allowed, (status, case)
                await db_session.refresh(lease)
                assert lease.status == status, (status, case)
            if old:
                await db_session.refresh(old)
                renewed = allowed and same
                assert old.status == (LeaseStatus.renewed if renewed else before), (status, case)

    # Nobody named on both leases is not "the same tenant", and a draft can be too old to start.
    prop = await _property(db_session, owner)
    await _lease(db_session, owner, prop, None)
    unnamed = await _lease(db_session, owner, prop, None, status=LeaseStatus.draft)
    free = await _property(db_session, owner)
    late = await _lease(db_session, owner, free, one, status=LeaseStatus.draft, **ended)
    for lease in (unnamed, late):
        with pytest.raises(BadRequestException):
            await activate_lease(db_session, actor=owner, lease_id=lease.id)


async def test_only_the_owner_side_activates_a_lease(test_app, db_session):
    owner, tenant = await _user(db_session, name="Owner"), await _user(db_session, name="Tenant")
    prop = await _property(db_session, owner)
    draft = await _lease(db_session, owner, prop, tenant, status=LeaseStatus.draft)
    url = f"/api/v1/pm/leases/{draft.id}/activate"
    async with await _client(test_app, tenant) as client:
        assert (await client.post(url)).status_code == 403
    async with await _client(test_app, owner) as client:
        for _ in range(2):  # a retry gets the same answer
            done = await client.post(url)
            assert (done.status_code, done.json()["status"]) == (200, "active"), done.text
