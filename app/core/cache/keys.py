"""
Cache key generation utilities with consistent hashing.
"""

import hashlib
import json
from typing import Any


def generate_hash(data: Any) -> str:
    """Generate short MD5 hash from data.

    Args:
        data: Data to hash (dict, list, or any serializable type)

    Returns:
        16-character hex hash string
    """
    if isinstance(data, dict):
        # Sort keys for consistent hashing
        serialized = json.dumps(
            data, sort_keys=True, default=lambda o: getattr(o, "value", str(o))
        )
    else:
        serialized = str(data)
    return hashlib.md5(serialized.encode()).hexdigest()[:16]


def build_cache_key(
    prefix: str,
    *args: Any,
    include_user: bool = False,
    user_id: int | None = None,
    **kwargs: Any,
) -> str:
    """Build a cache key from prefix, positional args, and keyword args.

    Args:
        prefix: Key prefix (e.g., 'amenities', 'properties')
        *args: Positional values to include in key
        include_user: Whether to include user_id in key
        user_id: User ID if include_user is True
        **kwargs: Additional key-value pairs to hash

    Returns:
        Cache key string (e.g., 'amenities:v1:abc123' or 'properties:u5:p1:l20:f4d3c2b1')
    """
    parts = [prefix]

    # Add positional args
    for arg in args:
        if arg is not None:
            parts.append(str(arg))

    # Add user if requested
    if include_user:
        parts.append(f"u{user_id or 0}")

    # Add hash of kwargs if present
    if kwargs:
        # Filter out None values
        filtered = {k: v for k, v in kwargs.items() if v is not None}
        if filtered:
            parts.append(generate_hash(filtered))

    return ":".join(parts)


class CacheKeyPatterns:
    """Standard cache key patterns for invalidation.

    Use these patterns with cache.delete_pattern() to invalidate
    groups of related cache entries.
    """

    AMENITIES = "amenities:*"
    PROPERTIES = "properties:*"
    PROPERTY_DETAIL = "property:*"
    BLOG_POSTS = "blog:posts:*"
    BLOG_CATEGORIES = "blog:categories:*"
    BLOG_TAGS = "blog:tags:*"
    FAQS = "faqs:*"
    VERSIONS = "versions:*"
