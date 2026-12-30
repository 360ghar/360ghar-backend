"""One phone number is one identity, whatever its spelling. Two numbers never are."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import SupabaseClientManager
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
            "phone_confirmed_at": "2026-01-01T00:00:00Z",
            "email": "a@example.com",
            "email_confirmed_at": None if stored else "2026-01-01T00:00:00Z",
        },
    )
    assert found.id == active.id
    assert active.supabase_user_id == "login"
    assert old.supabase_user_id == f"__migrated__{old.id}"


# The claims that Supabase puts in an access token. None of them says that the phone is
# confirmed, and "phone" is in ``providers`` as soon as the account has a phone.
def _token(sid: str, phone: str, providers: list[str]) -> dict[str, Any]:
    return {
        "sub": sid,
        "role": "authenticated",
        "aal": "aal1",
        "amr": [{"method": "password", "timestamp": 1767225600}],
        "email": "visitor@example.com",
        "phone": phone,
        "app_metadata": {"provider": providers[0], "providers": providers},
        "user_metadata": {"email_verified": True, "phone_verified": True},
    }


@pytest_asyncio.fixture
async def auth_users(db_session: AsyncSession) -> AsyncSession:
    """The part of Supabase's own table that the service reads, gone after the test."""
    await db_session.execute(text("CREATE SCHEMA IF NOT EXISTS auth"))
    await db_session.execute(
        text(
            "CREATE TABLE auth.users (id uuid PRIMARY KEY, email text, email_confirmed_at "
            "timestamptz, phone text, phone_confirmed_at timestamptz)"
        )
    )
    return db_session


@pytest.mark.asyncio
@pytest.mark.parametrize("deactivated_first", [False, True])
@pytest.mark.parametrize("providers", [["email"], ["email", "phone"], ["phone"]])
@pytest.mark.parametrize("confirmed", [False, True])
async def test_only_a_confirmed_phone_links_a_login_to_a_stored_account(
    auth_users: AsyncSession, confirmed: bool, providers: list[str], deactivated_first: bool
) -> None:
    sid = str(uuid4())
    owner = await _user(auth_users, f"+91{INDIAN}")
    if deactivated_first:
        await _user(auth_users, "old-row", sid=sid, active=False)
    await auth_users.execute(
        text("INSERT INTO auth.users (id, phone, phone_confirmed_at) VALUES (:id, :phone, :at)"),
        {"id": sid, "phone": f"91{INDIAN}", "at": datetime.now(UTC) if confirmed else None},
    )
    data = SupabaseClientManager()._claims_to_user_dict("", _token(sid, f"91{INDIAN}", providers))
    assert data is not None

    login = await get_or_create_user_from_supabase(auth_users, data)

    assert (login.id == owner.id) is confirmed
    assert login.supabase_user_id == sid
    assert owner.supabase_user_id == (sid if confirmed else "owner")
    assert owner.phone == f"+91{INDIAN}"
    # The next request of the same login finds the same account.
    assert (await get_or_create_user_from_supabase(auth_users, data)).id == login.id


@pytest.mark.asyncio
async def test_a_first_login_keeps_a_phone_that_nobody_holds(db_session: AsyncSession) -> None:
    """No account can be taken over, so ``auth.users`` is not read (it is not here)."""
    login = await get_or_create_user_from_supabase(
        db_session, {"id": str(uuid4()), "phone": f"91{INDIAN}"}
    )
    assert login.phone == f"91{INDIAN}"


numbers = st.from_regex(r"[1-9][0-9]{6,14}", fullmatch=True)


@given(first=numbers, second=numbers, prefix=st.sampled_from(["", "+", "00"]))
def test_spellings_with_a_country_code_name_one_number(first: str, second: str, prefix: str) -> None:
    assert _phone_spellings(prefix + first) == _phone_spellings(first)
    with_code = {s for s in _phone_spellings(first) if s.startswith("+")}
    assert with_code == {f"+{first}"}
    assert (f"+{second}" in _phone_spellings(first)) == (first == second)
