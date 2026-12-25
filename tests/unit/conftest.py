"""
Unit test specific fixtures.

Provides a mock database session, so unit tests do not need a real database.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def mock_db_session() -> AsyncMock:
    """
    Mock AsyncSession for unit tests that don't need a real database.

    Use this when testing service functions in isolation.
    The mock has flush/refresh/execute/rollback configured as AsyncMocks.
    """
    session = AsyncMock(spec=AsyncSession)
    session.flush = AsyncMock()
    session.refresh = AsyncMock()
    session.execute = AsyncMock()
    session.rollback = AsyncMock()
    session.commit = AsyncMock()
    nested = MagicMock()
    nested.__aenter__ = AsyncMock(return_value=None)
    nested.__aexit__ = AsyncMock(return_value=None)
    session.begin_nested = MagicMock(return_value=nested)
    session.add = MagicMock()
    session.delete = MagicMock()
    return session
