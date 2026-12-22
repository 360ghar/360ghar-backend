"""Errors that allow a caller to select a documented fallback."""

from __future__ import annotations


class ProviderUnavailableError(Exception):
    """The selected model or its runtime is unavailable."""
