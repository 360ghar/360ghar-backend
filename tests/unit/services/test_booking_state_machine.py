"""Every booking status and payment status against every operation that changes them."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.exceptions import BadRequestException
from app.mcp.tool_ops.bookings import update_booking_status
from app.models.enums import BookingStatus as B
from app.models.enums import PaymentStatus as P
from app.models.enums import PropertyPurpose
from app.schemas.booking import BookingPayment, BookingUpdate
from app.services import booking as svc

CLOSED = {B.cancelled, B.completed, B.checked_out}


def expected(operation: str, status: B, payment: P) -> tuple[B, P] | None:
    """The state after the operation, or None when it must be refused."""
    if status in CLOSED:
        return None
    if operation == "change dates":
        return B.pending, P.pending
    if operation == "cancel":
        return B.cancelled, P.refunded if payment == P.paid else payment
    # A payment confirms a new booking. It does not send a guest back out of the house.
    return (B.confirmed if status == B.pending else status), P.paid


@pytest.mark.asyncio
async def test_guest_operations_follow_the_booking_lifecycle(db_session, test_booking) -> None:
    booking = test_booking
    first_day, nights = booking.check_in_date, 3
    for operation, status, payment in product(["change dates", "cancel", "pay"], B, P):
        booking.booking_status, booking.payment_status = status, payment
        booking.check_out_date = first_day + timedelta(days=nights)
        booking.total_amount, booking.refund_amount = Decimal("1.00"), None
        booking.transaction_id = None
        await db_session.flush()
        try:
            if operation == "change dates":
                later = BookingUpdate(check_out_date=first_day + timedelta(days=nights + 1))
                await svc.update_booking(db_session, booking.id, later)
            elif operation == "cancel":
                await svc.cancel_booking(db_session, booking.id, "Plans changed")
            else:
                await svc.process_payment(
                    db_session,
                    BookingPayment(
                        booking_id=booking.id, amount=1, payment_method="upi", transaction_id="t"
                    ),
                )
            result = (booking.booking_status, booking.payment_status)
        except BadRequestException:
            result = None
            await db_session.refresh(booking)
            assert (booking.booking_status, booking.payment_status) == (status, payment)
        case = (operation, status, payment)
        assert result == expected(*case), case
        refunded = operation == "cancel" and result is not None and payment == P.paid
        assert booking.refund_amount == (Decimal("1.00") if refunded else None), case


@pytest.mark.asyncio
async def test_staff_cannot_reopen_a_cancelled_booking_or_refund_a_closed_stay(
    db_session, test_booking, test_admin_user
) -> None:
    for status, target in product(B, B):
        test_booking.booking_status = status
        await db_session.flush()
        refused = (status == B.cancelled) if target != B.cancelled else status in CLOSED
        try:
            await update_booking_status(
                db_session, actor=test_admin_user, booking_id=test_booking.id, status=target
            )
            assert not refused, (status, target)
            assert test_booking.booking_status == target
        except BadRequestException:
            assert refused, (status, target)


offsets = st.integers(-14 * 60, 14 * 60).map(lambda m: timezone(timedelta(minutes=m)))
rates = st.decimals(Decimal("0.01"), Decimal(10**8), places=2)


def _price(rate: Decimal, start: datetime, end: datetime) -> dict:
    listing = SimpleNamespace(
        daily_rate=rate, monthly_rent=None, base_price=None, purpose=PropertyPurpose.short_stay
    )
    db = AsyncMock()
    db.execute.return_value = Mock(scalar_one_or_none=lambda: listing)
    return asyncio.run(svc.calculate_pricing(db, 1, start, end, 1))


@given(
    rate=rates,
    start=st.datetimes(datetime(2026, 1, 2), datetime(2027, 12, 30), timezones=st.just(UTC)),
    nights=st.integers(1, 60),
    guest_zone=offsets,
    server_zone=offsets,
)
def test_the_total_is_the_sum_of_its_parts_in_every_time_zone(
    rate, start, nights, guest_zone, server_zone
) -> None:
    end = start + timedelta(days=nights)
    price = _price(rate, start, end)
    assert price["nights"] == nights
    parts = [price[k] for k in ("base_amount", "taxes_amount", "service_charges")]
    assert Decimal(str(price["total_amount"])) == sum(Decimal(str(part)) for part in parts)
    assert Decimal(str(price["base_amount"])) == rate * nights

    abroad = _price(rate, start.astimezone(guest_zone), end.astimezone(server_zone))
    assert abroad["nights"] == nights
    assert abroad["total_amount"] == price["total_amount"]
