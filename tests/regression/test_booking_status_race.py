"""A guest cancellation that lands during a staff status update must not be overwritten."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.mcp.tool_ops import bookings as bookings_tool_ops
from app.models.bookings import Booking
from app.models.enums import BookingStatus, PaymentStatus, PropertyPurpose, PropertyType
from app.models.properties import Property
from app.models.users import User
from app.services import booking as booking_svc


@pytest.mark.asyncio
async def test_status_update_does_not_overwrite_a_concurrent_cancellation(
    real_engine, new_session, monkeypatch
):
    owner = User(
        supabase_user_id="race-owner",
        phone="+919000000001",
        email="race-owner@example.com",
        full_name="Owner",
        role="user",
        is_active=True,
        is_verified=True,
    )
    new_session.add(owner)
    await new_session.flush()
    prop = Property(
        title="Race Property",
        property_type=PropertyType.apartment,
        purpose=PropertyPurpose.short_stay,
        base_price=2000,
        owner_id=owner.id,
    )
    new_session.add(prop)
    await new_session.flush()
    check_in = datetime.now(timezone.utc) + timedelta(days=5)
    booking = Booking(
        user_id=owner.id,
        property_id=prop.id,
        booking_reference="BKRACE0001",
        check_in_date=check_in,
        check_out_date=check_in + timedelta(days=2),
        nights=2,
        guests=1,
        base_amount=4000,
        taxes_amount=0,
        service_charges=0,
        discount_amount=0,
        total_amount=4000,
        booking_status=BookingStatus.confirmed,
        payment_status=PaymentStatus.paid,
        primary_guest_name="Guest",
        primary_guest_phone="+919000000002",
        primary_guest_email="guest@example.com",
    )
    new_session.add(booking)
    await new_session.commit()

    factory = async_sessionmaker(real_engine, class_=AsyncSession, expire_on_commit=False)

    async def guest_cancels() -> None:
        async with factory() as db:
            await booking_svc.cancel_booking(db, booking.id, "Plans changed")
            await db.commit()

    cancellation: list[asyncio.Task[None]] = []

    async def access_check(*_args, **_kwargs) -> None:
        """Start the cancellation while the status update is between its read and its write."""
        cancellation.append(asyncio.create_task(guest_cancels()))
        await asyncio.wait(cancellation, timeout=1)

    monkeypatch.setattr(bookings_tool_ops, "assert_can_access_property", access_check)

    async with factory() as staff_db:
        await bookings_tool_ops.update_booking_status(
            staff_db, actor=owner, booking_id=booking.id, status=BookingStatus.checked_in
        )
    await asyncio.wait_for(cancellation[0], timeout=10)

    await new_session.refresh(booking)
    assert booking.payment_status == PaymentStatus.refunded
    assert booking.booking_status == BookingStatus.cancelled
