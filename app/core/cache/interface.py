"""
Abstract cache interface following Protocol pattern for structural subtyping.
This allows backends to be swapped without inheritance coupling.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class CacheBackend(Protocol):
    """Protocol defining the cache backend interface.

    All cache backends must implement these methods. Using Protocol
    instead of ABC allows for structural subtyping and better testing.
    """

    async def get(self, key: str) -> Any | None:
        """Retrieve value from cache. Returns None if not found or expired."""
        ...

    async def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
        """Store value in cache with optional TTL in seconds. Returns success status."""
        ...

    async def get_counter(self, key: str) -> int:
        """Read a live fixed-window counter without changing its TTL or value."""
        ...

    async def get_and_delete(self, key: str) -> Any | None:
        """Atomically retrieve value and delete key. Returns None if not found or expired.

        This prevents TOCTOU race conditions where a value is read and then
        deleted in separate non-atomic steps.
        """
        ...

    async def delete(self, key: str) -> bool:
        """Delete a single key. Returns True if deleted, False if not found."""
        ...

    async def delete_pattern(self, pattern: str) -> int:
        """Delete all keys matching pattern (e.g., 'properties:*'). Returns count deleted."""
        ...

    async def exists(self, key: str) -> bool:
        """Check if key exists in cache."""
        ...

    async def clear(self) -> bool:
        """Clear all keys from cache. Returns success status."""
        ...

    async def connect(self) -> None:
        """Initialize connection (if needed). Called during app startup."""
        ...

    async def disconnect(self) -> None:
        """Close connection (if needed). Called during app shutdown."""
        ...

    def is_available(self) -> bool:
        """Check if cache backend is ready for operations."""
        ...


@dataclass
class CacheStats:
    """Cache statistics for monitoring and debugging."""

    hits: int = field(default=0)
    misses: int = field(default=0)
    sets: int = field(default=0)
    deletes: int = field(default=0)
    errors: int = field(default=0)
