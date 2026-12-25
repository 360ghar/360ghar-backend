"""
External service mocks for testing: the MCP request context.
"""

from unittest.mock import MagicMock

import pytest

# =============================================================================
# MCP Context Mocks
# =============================================================================

@pytest.fixture
def mock_mcp_context():
    """
    Mock MCP context for testing MCP server tools.

    Provides a mock context that simulates the MCP request context.
    """
    context = MagicMock()
    context.session = MagicMock()
    context.request_id = "test_request_id"
    yield context
