"""Fixtures for queue tests that need real commits.

``db_session`` runs a test in one connection with savepoints, so a second
transaction can neither see nor lock its rows. ``SKIP LOCKED``, row locks and
"another process wrote this" need real transactions. The fixtures here commit
on ``test_engine`` and delete, by primary key, every row that their sessions
inserted when the test ends.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest_asyncio
from sqlalchemy import Table, delete, event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.models.enums import AuthMethod, UserRole
from app.models.tours import AIJob
from app.models.users import User


@pytest_asyncio.fixture
async def committed_session_factory(test_engine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A session factory with real commits. Inserted rows are deleted at teardown."""
    inserted: list[tuple[Table, list[tuple[Any, Any]]]] = []

    class _TrackingSession(Session):
        """Records the primary key of every row that this session inserts."""

    def _record_inserts(session: Session, _flush_context: Any) -> None:
        for obj in session.new:
            mapper = sa_inspect(obj).mapper
            key = mapper.primary_key_from_instance(obj)
            inserted.append((mapper.local_table, list(zip(mapper.primary_key, key, strict=True))))

    event.listen(_TrackingSession, "after_flush", _record_inserts)
    factory = async_sessionmaker(
        test_engine,
        class_=AsyncSession,
        sync_session_class=_TrackingSession,
        expire_on_commit=False,
        autoflush=False,
    )
    try:
        yield factory
    finally:
        event.remove(_TrackingSession, "after_flush", _record_inserts)
        async with test_engine.begin() as conn:
            for table, key in reversed(inserted):
                await conn.execute(delete(table).where(*[column == value for column, value in key]))


@pytest_asyncio.fixture
async def committed_user(committed_session_factory, test_engine) -> AsyncIterator[User]:
    """A committed user. Teardown deletes its jobs and the user."""
    marker = uuid.uuid4()
    async with committed_session_factory() as db:
        user = User(
            supabase_user_id=str(marker),
            email=f"queue_{marker.hex[:12]}@example.com",
            phone=f"+919{marker.int % 10**9:09d}",
            full_name="Queue Test User",
            role=UserRole.user.value,
            is_active=True,
            is_verified=True,
            email_verified=True,
            phone_verified=True,
            last_auth_method=AuthMethod.email_password.value,
            preferences={},
            notification_settings={},
            privacy_settings={},
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
    try:
        yield user
    finally:
        async with test_engine.begin() as conn:
            await conn.execute(delete(AIJob).where(AIJob.user_id == user.id))
            await conn.execute(delete(User).where(User.id == user.id))
