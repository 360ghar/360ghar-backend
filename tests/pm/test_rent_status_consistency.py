"""One rent status, computed in SQL and in Python. Every kind of charge goes through both."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import product

import pytest

from app.models.enums import RentChargeStatus as S
from app.models.enums import RentPaymentStatus
from app.models.pm_finance import RentCharge, RentPayment
from app.services.pm.lifecycle import assess_overdue_charges
from app.services.pm.rent_due import list_rent_charge_page
from app.services.pm.rent_rules import business_today
from app.services.pm_rent import list_rent_charges
from tests.pm.test_pm_contract_wave3 import _property, _user
from tests.pm.test_pm_round3_rent import _rent_lease

pytestmark = pytest.mark.asyncio

RENT, FEE = Decimal("1000.10"), Decimal("50.05")
PAID = [Decimal(0), Decimal("400.40"), RENT, RENT + FEE, RENT * 2]
UNPAID = (S.pending, S.partial, S.overdue)


def shown_status(stored: S, balance: Decimal, days_late: int, grace: int) -> S:
    if stored not in UNPAID:
        return stored
    if balance <= 0:
        return S.paid
    return S.overdue if days_late > grace else stored


@pytest.fixture
async def charges(db_session):
    """Every stored status, days late around the grace period, settled total and stored fee."""
    owner = await _user(db_session, name="Owner")
    today, rows = business_today(), []
    for grace in (0, 3):
        lease = await _rent_lease(
            db_session, owner, await _property(db_session, owner), rent=str(RENT), grace=grace
        )
        lease.late_fee_amount = FEE
        kinds = product(S, (-2, 0, 1, 3, 4), PAID, (Decimal(0), FEE))
        for month, (stored, late, paid, fee) in enumerate(kinds):
            first = date(2000 + month // 12, month % 12 + 1, 1)
            charge = RentCharge(
                lease_id=lease.id,
                property_id=lease.property_id,
                owner_id=owner.id,
                billing_month=first,
                period_start=first,
                period_end=first,
                due_date=today - timedelta(days=late),
                amount_due=RENT,
                late_fee_assessed=fee,
                status=stored,
            )
            db_session.add(charge)
            rows.append((charge, late, paid, grace))
    await db_session.flush()
    for charge, _, paid, _ in rows:
        # The claim that waits for the owner must not count.
        for amount, status in (
            (paid, RentPaymentStatus.settled),
            (Decimal(7), RentPaymentStatus.pending),
        ):
            if amount:
                db_session.add(
                    RentPayment(
                        charge_id=charge.id,
                        lease_id=charge.lease_id,
                        property_id=charge.property_id,
                        owner_id=owner.id,
                        paid_at=datetime.now(UTC),
                        amount_paid=amount,
                        status=status,
                    )
                )
    await db_session.flush()
    return owner, rows


async def _shown(db, owner, status=None) -> dict[int, tuple[S, Decimal]]:
    items, _, total = await list_rent_charges(
        db, actor=owner, status=status, cursor_payload={}, limit=1000, with_total=True
    )
    assert total == len(items)
    return {item["charge"].id: (item["status"], item["outstanding"]) for item in items}


async def _due_pages(db, owner, **filters) -> list[dict]:
    items, cursor = [], {}
    while cursor is not None:
        page = await list_rent_charge_page(
            db, owner_ids=[owner.id], cursor_payload=cursor, limit=7, **filters
        )
        items += page.items
        cursor = page.next_payload
    return items


async def test_the_status_filter_and_the_shown_status_agree(db_session, charges) -> None:
    owner, rows = charges
    shown = await _shown(db_session, owner)
    for charge, late, paid, grace in rows:
        balance = max(charge.amount_due + charge.late_fee_assessed - paid, Decimal(0))
        expected = shown_status(charge.status, balance, late, grace)
        assert shown[charge.id] == (expected, balance), (charge.status, late, paid, grace)
    for status in S:
        filtered = await _shown(db_session, owner, status)
        assert filtered == {k: v for k, v in shown.items() if v[0] == status}, status


async def test_due_pages_cover_every_unpaid_charge_once(db_session, charges) -> None:
    owner, _ = charges
    shown = await _shown(db_session, owner)
    due = [item["id"] for item in await _due_pages(db_session, owner)]
    assert len(due) == len(set(due))
    assert set(due) == {k for k, (status, _) in shown.items() if status in UNPAID}
    overdue = await _due_pages(db_session, owner, overdue_only=True)
    assert {item["id"] for item in overdue} == {k for k, v in shown.items() if v[0] == S.overdue}
    assert all(item["status"] == "overdue" and item["is_overdue"] for item in overdue)


async def test_the_daily_job_changes_nothing_a_reader_sees_and_runs_once(
    db_session, charges
) -> None:
    owner, _ = charges
    before = await _due_pages(db_session, owner)
    first = await assess_overdue_charges(db_session, today=business_today())
    assert first["late_fees_assessed"] > 0 and first["charges_overdue"] > 0
    assert await _due_pages(db_session, owner) == before
    again = await assess_overdue_charges(db_session, today=business_today())
    assert set(again.values()) == {0}
