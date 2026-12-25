"""Two requests change one visit at the same time: a finished visit stays finished."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import BadRequestException, ConflictException
from app.models.enums import PropertyPurpose, PropertyType, VisitStatus
from app.models.properties import Property, Visit
from app.models.users import User
from app.schemas.visit import VisitCreate, VisitUpdate
from app.services import visit as svc

SOON = datetime.now(UTC) + timedelta(days=5)


@pytest_asyncio.fixture
async def listing(new_session) -> Property:
    owner = User(supabase_user_id="visitor", phone="+919000000001", role="user", is_active=True)
    new_session.add(owner)
    await new_session.flush()
    prop = Property(
        title="Flat",
        property_type=PropertyType.apartment,
        purpose=PropertyPurpose.rent,
        base_price=20000,
        owner_id=owner.id,
    )
    new_session.add(prop)
    await new_session.commit()
    return prop


async def _confirm(db: AsyncSession, visit_id: int) -> bool:
    try:
        await svc.update_visit(db, visit_id, VisitUpdate(status=VisitStatus.confirmed))
    except BadRequestException:
        return False
    return True


async def _cancel(db: AsyncSession, visit_id: int) -> bool:
    return await svc.cancel_visit(db, visit_id, "Plans changed") is not None


async def _complete(db: AsyncSession, visit_id: int) -> bool:
    return await svc.mark_visit_completed(db, visit_id)


async def _reschedule(db: AsyncSession, visit_id: int) -> bool:
    return await svc.reschedule_visit(db, visit_id, SOON + timedelta(days=1)) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [_confirm, _cancel, _complete, _reschedule])
@pytest.mark.parametrize(
    ("finish", "final"), [(_cancel, VisitStatus.cancelled), (_complete, VisitStatus.completed)]
)
async def test_a_late_change_cannot_reopen_a_finished_visit(
    real_engine, new_session, listing, finish, final, late
) -> None:
    visit = Visit(user_id=listing.owner_id, property_id=listing.id, scheduled_date=SOON)
    new_session.add(visit)
    await new_session.commit()
    factory = async_sessionmaker(real_engine, class_=AsyncSession, expire_on_commit=False)

    async with factory() as first, factory() as second:
        await svc.get_visit(second, visit.id)  # the route's access check reads the row first
        assert await finish(first, visit.id)

        async def change_late() -> bool:
            changed = await late(second, visit.id)
            await second.commit()
            return changed

        task = asyncio.create_task(change_late())
        await asyncio.sleep(0.1)
        await first.commit()
        assert await asyncio.wait_for(task, timeout=10) is False

    await new_session.refresh(visit)
    assert visit.status == final


@pytest.mark.asyncio
async def test_a_double_tap_books_one_visit(real_engine, new_session, listing) -> None:
    factory = async_sessionmaker(real_engine, class_=AsyncSession, expire_on_commit=False)

    async def book() -> bool:
        async with factory() as db:
            try:
                await svc.create_visit(
                    db, listing.owner_id, VisitCreate(property_id=listing.id, scheduled_date=SOON)
                )
            except ConflictException:
                return False
            await db.commit()
            return True

    booked = await asyncio.wait_for(asyncio.gather(book(), book(), book()), timeout=10)
    assert booked.count(True) == 1
    assert await new_session.scalar(select(func.count()).select_from(Visit)) == 1
