"""One phone number is one identity, whatever its spelling. Two numbers never are."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.users import User
from app.services import user as user_service
from app.services.user import (
    _phone_spellings,
    get_or_create_user_from_supabase,
    get_user_by_phone,
)

INDIAN = "7911123456"


async def _user(db: AsyncSession, phone: str, *, sid: str = "owner", active: bool = True) -> User:
    user = User(supabase_user_id=sid, phone=phone, role="user", is_active=active)
    db.add(user)
    await db.flush()
    return user


@pytest.mark.asyncio
@pytest.mark.parametrize("incoming", ["447911123456", "+447911123456", "17911123456", INDIAN])
@pytest.mark.parametrize("deactivated_first", [False, True])
async def test_a_foreign_number_with_the_same_last_ten_digits_is_another_person(
    db_session: AsyncSession, incoming: str, deactivated_first: bool
) -> None:
    owner = await _user(db_session, f"+91{INDIAN}")
    if deactivated_first:
        await _user(db_session, "old-row", sid="visitor", active=False)

    visitor = await get_or_create_user_from_supabase(
        db_session, {"id": "visitor", "phone": incoming, "phone_verified": True}
    )

    assert visitor.id != owner.id
    assert owner.supabase_user_id == "owner"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored", [f"+91{INDIAN}", f"91{INDIAN}", f"0091{INDIAN}", INDIAN, f"0{INDIAN}", "+91 79111-23456"]
)
@pytest.mark.parametrize("incoming", [f"91{INDIAN}", f"+91{INDIAN}", f"0091{INDIAN}"])
async def test_every_spelling_of_an_indian_number_finds_its_owner(
    db_session: AsyncSession, stored: str, incoming: str
) -> None:
    owner = await _user(db_session, stored)
    found = await get_user_by_phone(db_session, incoming)
    assert found is not None and found.id == owner.id


@pytest.mark.asyncio
async def test_a_foreign_number_is_not_read_as_an_indian_one(db_session: AsyncSession) -> None:
    """+65 1234 5678 has ten digits with its country code, like an Indian number without one."""
    await _user(db_session, "+6512345678")
    assert await get_user_by_phone(db_session, "+916512345678") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_first", [True, False])
@pytest.mark.parametrize("stored", [f"0{INDIAN}", None])
async def test_a_deactivated_duplicate_hands_its_login_to_the_active_account(
    db_session: AsyncSession, monkeypatch, owner_first: bool, stored: str | None
) -> None:
    """The unique login id must leave the old row before the active row takes it.

    ``stored`` is None when only the confirmed email leads to the active account.
    """

    monkeypatch.setattr(user_service, "_supabase_confirms_email", AsyncMock(return_value=True))

    async def owner() -> User:
        user = User(
            supabase_user_id="owner", phone=stored, email="a@example.com", role="user", is_active=True
        )
        db_session.add(user)
        await db_session.flush()
        return user

    async def duplicate() -> User:
        return await _user(db_session, "old-row", sid="login", active=False)

    active, old = (
        (await owner(), await duplicate()) if owner_first else reversed((await duplicate(), await owner()))
    )
    found = await get_or_create_user_from_supabase(
        db_session,
        {
            "id": "login",
            "phone": f"91{INDIAN}",
            "email": "a@example.com",
            "email_confirmed_at": None if stored else "2026-01-01T00:00:00Z",
        },
    )
    assert found.id == active.id
    assert active.supabase_user_id == "login"
    assert old.supabase_user_id == f"__migrated__{old.id}"


numbers = st.from_regex(r"[1-9][0-9]{6,14}", fullmatch=True)


@given(first=numbers, second=numbers, prefix=st.sampled_from(["", "+", "00"]))
def test_spellings_with_a_country_code_name_one_number(first: str, second: str, prefix: str) -> None:
    assert _phone_spellings(prefix + first) == _phone_spellings(first)
    with_code = {s for s in _phone_spellings(first) if s.startswith("+")}
    assert with_code == {f"+{first}"}
    assert (f"+{second}" in _phone_spellings(first)) == (first == second)
