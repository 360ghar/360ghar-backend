"""Work on many rows must not send one statement per row."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

import pytest
from sqlalchemy import event, select

from app.models.pm_finance import RentCharge
from app.services.pm_rent import generate_rent_charges

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@contextmanager
def recorded_statements(db_session) -> Iterator[list[str]]:
    """Collect every SQL statement the test session sends."""
    statements: list[str] = []
    connection = db_session.bind.sync_connection

    def keep(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(connection, "before_cursor_execute", keep)
    try:
        yield statements
    finally:
        event.remove(connection, "before_cursor_execute", keep)


async def test_rent_charges_are_inserted_together(db_session, test_user, test_active_lease):
    test_active_lease.end_date = date(2085, 12, 31)
    await db_session.flush()
    month = date(2080, 1, 1)
    counts = {}
    for months in (1, 24):
        with recorded_statements(db_session) as statements:
            result = await generate_rent_charges(
                db_session,
                actor=test_user,
                lease_id=test_active_lease.id,
                start_month=month,
                months=months,
            )
        counts[months] = len(statements)
        # The second run bills the months after the first one, which it skips.
        assert result == {"created": max(1, months - 1), "skipped": 0 if months == 1 else 1}
    assert counts[24] == counts[1]
    billed = select(RentCharge.billing_month).where(RentCharge.lease_id == test_active_lease.id)
    assert len(set((await db_session.execute(billed)).scalars())) == 24
