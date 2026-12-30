"""
Tests for visit service module.
"""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException, ConflictException, ForbiddenException
from app.models.enums import VisitStatus


class TestCreateVisit:
    """Tests for create_visit function."""

    @pytest.mark.asyncio
    async def test_create_visit_success(
        self,
        db_session: AsyncSession,
        test_user,
        test_property,
    ):
        """Test successful visit creation."""
        from app.schemas.visit import VisitCreate
        from app.services.visit import create_visit

        scheduled = datetime.now(timezone.utc) + timedelta(days=7)
        visit_data = VisitCreate(
            property_id=test_property.id,
            scheduled_date=scheduled,
            special_requirements="I want to see the property",
        )

        result = await create_visit(db_session, test_user.id, visit_data)

        assert result is not None
        assert result.user_id == test_user.id
        assert result.property_id == test_property.id
        assert result.status == VisitStatus.requested

    @pytest.mark.asyncio
    async def test_create_visit_past_date_fails(
        self,
        db_session: AsyncSession,
        test_user,
        test_property,
    ):
        """Test visit creation fails with past date."""
        from app.schemas.visit import VisitCreate
        from app.services.visit import create_visit

        past_date = datetime.now(timezone.utc) - timedelta(days=1)
        visit_data = VisitCreate(
            property_id=test_property.id,
            scheduled_date=past_date,
        )

        with pytest.raises(BadRequestException) as exc_info:
            await create_visit(db_session, test_user.id, visit_data)

        assert exc_info.value.status_code == 400
        assert "future" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_create_visit_refuses_a_naive_date(
        self,
        db_session: AsyncSession,
        test_user,
        test_property,
    ):
        """A naive time must not be read as UTC: 10:00 IST would be stored 5h30m late."""
        from app.schemas.visit import VisitCreate
        from app.services.visit import create_visit

        # VisitCreate rejects a naive time when built, so build it without validation
        # to reach the service guard that a future caller could hit.
        visit_data = VisitCreate.model_construct(
            property_id=test_property.id,
            scheduled_date=datetime(2099, 7, 1, 10, 0),
        )

        with pytest.raises(BadRequestException) as exc_info:
            await create_visit(db_session, test_user.id, visit_data)

        assert exc_info.value.status_code == 400
        assert "UTC offset" in str(exc_info.value)


class TestGetVisit:
    """Tests for get_visit function."""

    @pytest.mark.asyncio
    async def test_get_visit_success(
        self,
        db_session: AsyncSession,
        test_visit,
    ):
        """Test getting visit by ID."""
        from app.services.visit import get_visit

        result = await get_visit(db_session, test_visit.id)

        assert result is not None
        assert result.id == test_visit.id

    @pytest.mark.asyncio
    async def test_get_visit_not_found(self, db_session: AsyncSession):
        """Test getting non-existent visit."""
        from app.services.visit import get_visit

        result = await get_visit(db_session, 99999)

        assert result is None


class TestGetUserVisits:
    """Tests for get_user_visits function."""

    @pytest.mark.asyncio
    async def test_get_user_visits(
        self,
        db_session: AsyncSession,
        test_user,
        test_visits,
    ):
        """Test getting all visits for a user."""
        from app.services.visit import get_user_visits

        rows, next_payload, count_total = await get_user_visits(db_session, test_user.id, cursor_payload={}, limit=100)

        assert isinstance(rows, list)
        assert len(rows) == len(test_visits)

    @pytest.mark.asyncio
    async def test_get_user_visits_status_filter(
        self,
        db_session: AsyncSession,
        test_user,
        test_visits,
    ):
        """Test filtering a user's visits by status."""
        from app.models.enums import VisitStatus
        from app.services.visit import get_user_visits

        scheduled, _next, _total = await get_user_visits(
            db_session, test_user.id, cursor_payload={}, limit=100, status=VisitStatus.requested
        )
        assert len(scheduled) == 1
        assert all(v.status == VisitStatus.requested for v in scheduled)

        completed, _next, _total = await get_user_visits(
            db_session, test_user.id, cursor_payload={}, limit=100, status=VisitStatus.completed
        )
        assert len(completed) == 1
        assert all(v.status == VisitStatus.completed for v in completed)

        cancelled, _next, _total = await get_user_visits(
            db_session, test_user.id, cursor_payload={}, limit=100, status=VisitStatus.cancelled
        )
        assert cancelled == []


class TestGetUserUpcomingVisits:
    """Tests for get_user_upcoming_visits function."""

    @pytest.mark.asyncio
    async def test_get_upcoming_visits(
        self,
        db_session: AsyncSession,
        test_user,
        test_visits,
    ):
        """Test getting upcoming visits."""
        from app.services.visit import get_user_upcoming_visits

        rows, _next, _total = await get_user_upcoming_visits(db_session, test_user.id, cursor_payload={}, limit=100)
        assert isinstance(rows, list)


class TestGetUserPastVisits:
    """Tests for get_user_past_visits function."""

    @pytest.mark.asyncio
    async def test_get_past_visits(
        self,
        db_session: AsyncSession,
        test_user,
        test_visits,
    ):
        """Test getting past visits."""
        from app.services.visit import get_user_past_visits

        rows, _next, _total = await get_user_past_visits(db_session, test_user.id, cursor_payload={}, limit=100)
        assert isinstance(rows, list)


class TestCancelVisit:
    """Tests for cancel_visit function."""

    @pytest.mark.asyncio
    async def test_cancel_visit_success(
        self,
        db_session: AsyncSession,
        test_visit,
    ):
        """Test successful visit cancellation."""
        from app.services.visit import cancel_visit

        result = await cancel_visit(db_session, test_visit.id, "Changed my mind")

        assert result is not None
        assert result.status == "cancelled"
        assert result.cancellation_reason == "Changed my mind"

    @pytest.mark.asyncio
    async def test_cancel_visit_not_found(self, db_session: AsyncSession):
        """Test cancelling non-existent visit."""
        from app.services.visit import cancel_visit

        result = await cancel_visit(db_session, 99999, "Reason")

        assert result is None

    @pytest.mark.asyncio
    async def test_cancel_already_cancelled_visit(
        self,
        db_session: AsyncSession,
        cancelled_visit,
    ):
        """Test cancelling already cancelled visit."""
        from app.services.visit import cancel_visit

        result = await cancel_visit(db_session, cancelled_visit.id, "Another reason")

        assert result is None


class TestRescheduleVisit:
    """Tests for reschedule_visit function."""

    @pytest.mark.asyncio
    async def test_reschedule_visit_success(
        self,
        db_session: AsyncSession,
        test_visit,
    ):
        """Test successful visit reschedule."""
        from app.services.visit import reschedule_visit

        new_date = datetime.now(timezone.utc) + timedelta(days=14)
        result = await reschedule_visit(db_session, test_visit.id, new_date, "New schedule")

        assert result is not None
        assert result.status == VisitStatus.reschedule_suggested

    @pytest.mark.asyncio
    async def test_reschedule_visit_past_date_fails(
        self,
        db_session: AsyncSession,
        test_visit,
    ):
        """Test rescheduling to past date fails."""
        from app.services.visit import reschedule_visit

        past_date = datetime.now(timezone.utc) - timedelta(days=1)
        result = await reschedule_visit(db_session, test_visit.id, past_date)

        assert result is None

    @pytest.mark.asyncio
    async def test_reschedule_visit_refuses_a_naive_date(
        self,
        db_session: AsyncSession,
        test_visit,
    ):
        """A naive new time must not be read as UTC."""
        from app.services.visit import reschedule_visit

        with pytest.raises(BadRequestException) as exc_info:
            await reschedule_visit(db_session, test_visit.id, datetime(2099, 7, 1, 10, 0))

        assert "UTC offset" in str(exc_info.value)


class TestMarkVisitCompleted:
    """Tests for mark_visit_completed function."""

    @pytest.mark.asyncio
    async def test_mark_visit_completed(
        self,
        db_session: AsyncSession,
        test_visit,
    ):
        """Test marking visit as completed."""
        from app.services.visit import mark_visit_completed

        result = await mark_visit_completed(
            db_session,
            test_visit.id,
            notes="Nice property",
            feedback="Great experience",
        )

        assert result is True

    @pytest.mark.asyncio
    async def test_mark_visit_completed_not_found(self, db_session: AsyncSession):
        """Test marking non-existent visit as completed."""
        from app.services.visit import mark_visit_completed

        result = await mark_visit_completed(db_session, 99999)

        assert result is False


class TestGetAllVisits:
    """Tests for get_all_visits function."""

    @pytest.mark.asyncio
    async def test_get_all_visits_no_filters(self, db_session: AsyncSession, test_visits):
        """Test getting all visits without filters."""
        from app.services.visit import get_all_visits

        rows, _next, _total = await get_all_visits(db_session, cursor_payload={}, limit=20)

        assert isinstance(rows, list)

    @pytest.mark.asyncio
    async def test_get_all_visits_with_status_filter(
        self,
        db_session: AsyncSession,
        test_visits,
    ):
        """Test getting visits filtered by status."""
        from app.services.visit import get_all_visits

        rows, _next, _total = await get_all_visits(
            db_session, cursor_payload={}, limit=20, status=VisitStatus.requested
        )

        assert isinstance(rows, list)


@pytest.mark.asyncio
async def test_every_operation_on_every_status(db_session: AsyncSession, test_visit):
    """Confirm, cancel, complete and reschedule from each status. Finished visits never change."""
    from app.schemas.visit import VisitUpdate
    from app.services import visit as svc

    async def confirm():
        return await svc.update_visit(
            db_session, test_visit.id, VisitUpdate(status=VisitStatus.confirmed)
        )

    later = datetime.now(timezone.utc) + timedelta(days=9)
    operations = {
        VisitStatus.confirmed: confirm,
        VisitStatus.cancelled: lambda: svc.cancel_visit(db_session, test_visit.id, "Busy"),
        VisitStatus.completed: lambda: svc.mark_visit_completed(db_session, test_visit.id),
        VisitStatus.reschedule_suggested: lambda: svc.reschedule_visit(
            db_session, test_visit.id, later
        ),
    }
    finished = {VisitStatus.completed, VisitStatus.cancelled}
    for status in VisitStatus:
        for target, operation in operations.items():
            test_visit.status = status
            await db_session.flush()
            try:
                accepted = bool(await operation())
            except BadRequestException:
                accepted = False
            await db_session.refresh(test_visit)
            assert accepted == (status not in finished), (status, target)
            assert test_visit.status == (target if accepted else status), (status, target)


@pytest.mark.asyncio
@pytest.mark.parametrize("descending", [True, False])
async def test_keyset_pages_with_equal_dates_are_the_whole_list(
    db_session: AsyncSession, test_user, test_property, descending
):
    """list_keyset serves most lists. Here nearly every page breaks between equal sort values."""
    from sqlalchemy import select

    from app.models.properties import Visit
    from app.repositories.base import list_keyset
    from app.schemas.pagination import decode_cursor, encode_cursor

    day = datetime(2027, 1, 1, tzinfo=timezone.utc)
    visits = [
        Visit(
            user_id=test_user.id,
            property_id=test_property.id,
            scheduled_date=day + timedelta(microseconds=n * 7 % 3),
        )
        for n in range(11)
    ]
    db_session.add_all(visits)
    await db_session.flush()
    ordered = sorted(visits, key=lambda v: (v.scheduled_date, v.id), reverse=descending)
    for limit in range(1, 13):
        ids, cursor = [], {}
        while cursor is not None and len(ids) <= len(visits):
            rows, cursor, total = await list_keyset(
                db_session,
                select(Visit).where(Visit.user_id == test_user.id),
                sort_col=Visit.scheduled_date,
                id_col=Visit.id,
                cursor_payload=cursor,
                limit=limit,
                operation_name="test",
                with_total=True,
                descending=descending,
            )
            assert total == len(visits)
            ids += [row.id for row in rows]
            cursor = cursor and decode_cursor(encode_cursor(cursor))
        assert ids == [visit.id for visit in ordered], limit


@pytest.mark.asyncio
async def test_a_finished_flatmate_meet_cannot_be_reopened(
    db_session: AsyncSession, test_visit, test_user_2
):
    from app.schemas.flatmates import FlatmateVisitUpdate
    from app.services.flatmates import update_visit_status

    test_visit.visit_context = "flatmate_meet"
    test_visit.counterparty_user_id = test_user_2.id
    day = test_visit.scheduled_date
    # The counterparty moves the meet: whatever it was, the other person now has to agree.
    asks = (None, VisitStatus.requested, VisitStatus.reschedule_suggested)
    changes = [FlatmateVisitUpdate(status=status) for status in VisitStatus]
    changes.append(FlatmateVisitUpdate(scheduled_date=day + timedelta(days=1)))
    for status in VisitStatus:
        for change in changes:
            test_visit.status, test_visit.scheduled_date = status, day
            await db_session.flush()
            finished = status in (VisitStatus.completed, VisitStatus.cancelled)
            confirms = change.status == VisitStatus.confirmed
            not_theirs = confirms and status == VisitStatus.reschedule_suggested
            try:
                await update_visit_status(db_session, test_user_2.id, test_visit.id, change)
                assert not finished and not not_theirs, (status, change)
            except BadRequestException:
                assert finished, (status, change)
            except ForbiddenException:
                assert not_theirs, (status, change)
            await db_session.refresh(test_visit)
            if finished:
                assert (test_visit.status, test_visit.scheduled_date) == (status, day)
            elif not_theirs:
                assert test_visit.status == status
            else:
                asked = change.status in asks
                assert test_visit.status == (
                    VisitStatus.reschedule_suggested if asked else change.status
                )


@pytest.mark.asyncio
async def test_a_new_date_for_a_flatmate_meet_follows_the_reschedule_rules(
    db_session: AsyncSession, test_visit, test_user, test_user_2, test_property
):
    """The time must be in the future and free, as for POST /visits/{id}/reschedule."""
    from app.schemas.flatmates import FlatmateVisitUpdate
    from app.services.flatmates import update_visit_status
    from app.services.visit import reschedule_visit
    from tests.fixtures.factories import VisitFactory

    day = test_visit.scheduled_date
    meet = await VisitFactory.create(
        db_session, user=test_user, property_obj=test_property, scheduled_date=day
    )
    meet.visit_context = "flatmate_meet"
    meet.counterparty_user_id = test_user_2.id
    free = day + timedelta(days=2)
    past = datetime.now(timezone.utc) - timedelta(days=1)

    async def outcome(change) -> str:
        """What the change did to an open meet two days after the other visit."""
        meet.scheduled_date, meet.status = free, VisitStatus.requested
        await db_session.flush()
        try:
            result = await change
        except (BadRequestException, ConflictException) as exc:
            await db_session.refresh(meet)
            assert (meet.scheduled_date, meet.status) == (free, VisitStatus.requested)
            return type(exc).__name__
        if result is None:
            return "BadRequestException"  # reschedule_visit returns None; its route answers 400
        await db_session.refresh(meet)
        return meet.scheduled_date.isoformat()

    times = [past, free, free + timedelta(days=1)]
    times += [day + timedelta(minutes=minutes) for minutes in range(-180, 181, 15)]
    seen = set()
    for when in times:
        asked = FlatmateVisitUpdate(scheduled_date=when)
        got = await outcome(update_visit_status(db_session, test_user_2.id, meet.id, asked))
        assert got == await outcome(reschedule_visit(db_session, meet.id, when)), when
        seen.add(got if got.endswith("Exception") else "moved")
    assert seen == {"BadRequestException", "ConflictException", "moved"}
    with pytest.raises(ValidationError, match="UTC offset"):
        FlatmateVisitUpdate(scheduled_date=free.replace(tzinfo=None))


@pytest.mark.asyncio
async def test_only_the_person_who_did_not_propose_the_time_confirms_a_meet(
    db_session: AsyncSession, test_visit, test_user, test_user_2, monkeypatch
):
    """From every open status: every proposal by either person, then every confirmation."""
    from app.schemas.flatmates import FlatmateVisitUpdate
    from app.schemas.visit import VisitUpdate
    from app.services.flatmates import update_visit_status
    from app.services.visit import reschedule_visit, update_visit

    monkeypatch.setattr(
        "app.services.flatmates.visits.queue_flatmates_realtime_event", lambda *a, **k: None
    )
    asker, other, stranger = test_user.id, test_user_2.id, 0
    assert test_visit.user_id == asker
    test_visit.visit_context = "flatmate_meet"
    test_visit.counterparty_user_id = other
    day = test_visit.scheduled_date
    meet = test_visit.id
    confirmed = VisitStatus.confirmed
    minutes = iter(range(1, 10_000))

    def later():
        return day + timedelta(days=1, minutes=next(minutes))

    proposals = {
        "POST reschedule": lambda who: reschedule_visit(db_session, meet, later(), actor_id=who),
        "PUT date": lambda who: update_visit_status(
            db_session, who, meet, FlatmateVisitUpdate(scheduled_date=later())
        ),
        "PUT date and confirmed": lambda who: update_visit_status(
            db_session, who, meet, FlatmateVisitUpdate(scheduled_date=later(), status=confirmed)
        ),
        "PUT requested": lambda who: update_visit_status(
            db_session, who, meet, FlatmateVisitUpdate(status=VisitStatus.requested)
        ),
        "PUT reschedule_suggested": lambda who: update_visit_status(
            db_session, who, meet, FlatmateVisitUpdate(status=VisitStatus.reschedule_suggested)
        ),
    }
    confirmations = {
        "PUT visits": lambda who: update_visit(
            db_session, meet, VisitUpdate(status=confirmed), actor_id=who
        ),
        "PUT flatmates visits": lambda who: update_visit_status(
            db_session, who, meet, FlatmateVisitUpdate(status=confirmed)
        ),
    }
    # (status, who proposed the time it holds). A confirmed meet can only be confirmed again.
    starts = [(VisitStatus.requested, asker), (VisitStatus.reschedule_suggested, other)]
    steps = [(status, None, proposer) for status, proposer in starts] + [
        (status, how, who)
        for status in (*(status for status, _ in starts), confirmed)
        for how in proposals
        for who in (asker, other)
    ]
    for start, how, proposer in steps:
        for route, confirm in confirmations.items():
            # The flatmates route answers "Visit not found" to a stranger.
            people = (asker, other) if route == "PUT flatmates visits" else (asker, other, stranger)
            for who in people:
                case = (start, how, proposer, route, who)
                test_visit.status, test_visit.scheduled_date = start, day
                await db_session.flush()
                if how is not None:
                    await proposals[how](proposer)
                await db_session.refresh(test_visit)
                before = test_visit.status
                assert before != confirmed, case
                allowed = who != stranger and who != proposer
                try:
                    await confirm(who)
                    assert allowed, case
                except ForbiddenException:
                    assert not allowed, case
                await db_session.refresh(test_visit)
                assert test_visit.status == (confirmed if allowed else before), case
                if allowed:
                    await confirm(who)  # a retry changes nothing
