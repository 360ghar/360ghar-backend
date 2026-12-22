"""R2 object storage for full-resolution tour media.

``get_object_store()`` gives the configured store or raises
``R2NotConfiguredError`` (HTTP 503). ``keys`` holds the key layout and the lazy
per-tour storage prefix.
"""

from __future__ import annotations

from app.services.r2 import keys
from app.services.r2.memory import InMemoryObjectStore
from app.services.r2.service import (
    PUBLIC_CACHE_CONTROL,
    MultipartUploadError,
    ObjectInfo,
    ObjectNotFoundError,
    ObjectStore,
    ObjectStoreError,
    ObjectTooLargeError,
    PresignedRequest,
    R2NotConfiguredError,
    S3ObjectStore,
    get_object_store,
    r2_configured,
    set_object_store,
)

__all__ = [
    "PUBLIC_CACHE_CONTROL",
    "InMemoryObjectStore",
    "MultipartUploadError",
    "ObjectInfo",
    "ObjectNotFoundError",
    "ObjectStore",
    "ObjectStoreError",
    "ObjectTooLargeError",
    "PresignedRequest",
    "R2NotConfiguredError",
    "S3ObjectStore",
    "get_object_store",
    "keys",
    "r2_configured",
    "set_object_store",
]
