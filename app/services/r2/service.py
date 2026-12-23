"""Object storage for full-resolution tour media: Cloudflare R2 through the S3 API.

Two buckets:

- the private bucket holds originals, videos, capture logs, plans and GPU job
  files. Clients and workers reach it only through presigned URLs;
- the public bucket holds viewer files (VR textures, tiles, worlds). It is
  served at ``R2_PUBLIC_BASE_URL``.

``ObjectStore`` is the interface. ``S3ObjectStore`` is the real adapter (boto3).
``InMemoryObjectStore`` (``memory.py``) is the test fake. ``get_object_store()``
gives the configured store and raises ``R2NotConfiguredError`` (HTTP 503) when
the R2 settings are missing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from app.config import settings
from app.core.exceptions import ServiceUnavailableException
from app.core.logging import get_logger
from app.core.utils import utc_now

if TYPE_CHECKING:
    from app.core.config import Settings

logger = get_logger(__name__)

# Viewer files never change under one key (the key holds the derive revision).
PUBLIC_CACHE_CONTROL = "public, max-age=31536000, immutable"
PUT_EXPIRES_S = 900
PART_EXPIRES_S = 21600
GET_EXPIRES_S = 900
# S3 DeleteObjects takes at most 1000 keys.
_DELETE_BATCH = 1000
_MISSING_CODES = frozenset({"404", "NoSuchKey", "NotFound"})


class R2NotConfiguredError(ServiceUnavailableException):
    """The R2 settings are missing, so no object store is available (HTTP 503)."""

    error_code = "R2_NOT_CONFIGURED"
    detail = "Tour media storage (R2) is not configured"


class ObjectStoreError(Exception):
    """An object store call failed. Not an HTTP error: callers map it."""


class ObjectChangedError(ObjectStoreError):
    """The storage version no longer matches the approved upload."""


class ObjectNotFoundError(ObjectStoreError):
    """The object does not exist."""


class ObjectTooLargeError(ObjectStoreError):
    """The object is larger than the caller allows."""


class MultipartUploadError(ObjectStoreError):
    """S3 refused a multipart call. ``code`` is the S3 error code, for example ``NoSuchUpload``."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


@dataclass(frozen=True)
class PresignedRequest:
    """A presigned HTTP request. The client sends ``headers`` exactly as given."""

    url: str
    method: str
    headers: dict[str, str]
    expires_at: datetime


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size_bytes: int
    content_type: str | None
    etag: str | None


@runtime_checkable
class ObjectStore(Protocol):
    """Private and public buckets with presigned access. Network calls are async."""

    private_bucket: str
    public_bucket: str

    def presign_put(
        self,
        bucket: str,
        key: str,
        *,
        content_type: str,
        content_length: int | None,
        expires_s: int = PUT_EXPIRES_S,
    ) -> PresignedRequest: ...

    def presign_part(
        self,
        bucket: str,
        key: str,
        upload_id: str,
        part_number: int,
        *,
        expires_s: int = PART_EXPIRES_S,
    ) -> str: ...

    def presign_get(self, bucket: str, key: str, *, expires_s: int = GET_EXPIRES_S) -> str: ...

    def public_url(self, key: str) -> str: ...

    async def create_multipart(self, bucket: str, key: str, *, content_type: str) -> str: ...

    async def complete_multipart(
        self, bucket: str, key: str, upload_id: str, parts: list[tuple[int, str]]
    ) -> None: ...

    async def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None: ...

    async def put_bytes(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        cache_control: str | None = None,
    ) -> None: ...

    async def get_bytes(
        self, bucket: str, key: str, *, max_bytes: int, if_match: str | None = None
    ) -> bytes: ...

    async def get_range(self, bucket: str, key: str, *, start: int, length: int) -> bytes: ...

    async def head(self, bucket: str, key: str) -> ObjectInfo | None: ...

    async def delete_object(self, bucket: str, key: str) -> None: ...

    async def delete_prefix(self, bucket: str, prefix: str) -> int: ...


def check_folder_prefix(prefix: str) -> None:
    """Refuse a prefix that is not one folder deep at least (``a/`` or deeper).

    A short or empty prefix could delete a whole bucket.
    """
    if not prefix.endswith("/") or "/" not in prefix.strip("/") or prefix.startswith("/"):
        raise ValueError(f"delete_prefix needs a folder prefix such as 't/<id>/', not {prefix!r}")


def r2_configured(config: Settings | None = None) -> bool:
    """True when every R2 setting that the store needs is set."""
    s = config or settings
    required = (
        s.R2_ACCESS_KEY_ID,
        s.R2_SECRET_ACCESS_KEY,
        s.R2_PRIVATE_BUCKET,
        s.R2_PUBLIC_BUCKET,
        s.R2_PUBLIC_BASE_URL,
    )
    return all(required) and bool(s.R2_ENDPOINT or s.R2_ACCOUNT_ID)


def r2_endpoint(config: Settings | None = None) -> str:
    s = config or settings
    return s.R2_ENDPOINT or f"https://{s.R2_ACCOUNT_ID}.r2.cloudflarestorage.com"


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    return str(response.get("Error", {}).get("Code", ""))


class S3ObjectStore:
    """``ObjectStore`` on an S3 API (Cloudflare R2 in production, moto in tests).

    Region ``auto``, SigV4 and path-style addressing, as R2 needs. SDK
    checksums are sent only when an operation needs them: presigned URLs must
    not carry checksum parameters that a browser cannot match. The boto3
    client is thread-safe; network calls run in ``asyncio.to_thread``.
    """

    def __init__(
        self,
        *,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        private_bucket: str,
        public_bucket: str,
        public_base_url: str,
        region: str = "auto",
    ) -> None:
        # boto3 is imported here, not at module top: it is large, and only the
        # processes that use R2 need it.
        import boto3
        from botocore.config import Config

        self.endpoint_url = endpoint_url
        self.private_bucket = private_bucket
        self.public_bucket = public_bucket
        self.public_base_url = public_base_url.rstrip("/")
        self.client: Any = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )

    @classmethod
    def from_settings(cls, config: Settings | None = None) -> S3ObjectStore:
        s = config or settings
        return cls(
            endpoint_url=r2_endpoint(s),
            access_key_id=s.R2_ACCESS_KEY_ID,
            secret_access_key=s.R2_SECRET_ACCESS_KEY,
            private_bucket=s.R2_PRIVATE_BUCKET,
            public_bucket=s.R2_PUBLIC_BUCKET,
            public_base_url=s.R2_PUBLIC_BASE_URL,
        )

    # -- presigned URLs (local signing, no network) --------------------------

    def _presign(self, operation: str, params: dict[str, Any], expires_s: int) -> str:
        return cast(
            str,
            self.client.generate_presigned_url(operation, Params=params, ExpiresIn=expires_s),
        )

    def presign_put(
        self,
        bucket: str,
        key: str,
        *,
        content_type: str,
        content_length: int | None,
        expires_s: int = PUT_EXPIRES_S,
    ) -> PresignedRequest:
        """A PUT URL signed with Content-Type and, when given, Content-Length.

        The client sends the ``Content-Type`` header as given. HTTP clients set
        ``Content-Length`` themselves; it must equal the signed size.
        """
        params: dict[str, Any] = {"Bucket": bucket, "Key": key, "ContentType": content_type}
        if content_length is not None:
            params["ContentLength"] = content_length
        return PresignedRequest(
            url=self._presign("put_object", params, expires_s),
            method="PUT",
            headers={"Content-Type": content_type},
            expires_at=utc_now() + timedelta(seconds=expires_s),
        )

    def presign_part(
        self,
        bucket: str,
        key: str,
        upload_id: str,
        part_number: int,
        *,
        expires_s: int = PART_EXPIRES_S,
    ) -> str:
        params = {"Bucket": bucket, "Key": key, "UploadId": upload_id, "PartNumber": part_number}
        return self._presign("upload_part", params, expires_s)

    def presign_get(self, bucket: str, key: str, *, expires_s: int = GET_EXPIRES_S) -> str:
        return self._presign("get_object", {"Bucket": bucket, "Key": key}, expires_s)

    def public_url(self, key: str) -> str:
        return f"{self.public_base_url}/{key}"

    # -- network calls -------------------------------------------------------

    async def create_multipart(self, bucket: str, key: str, *, content_type: str) -> str:
        response = await asyncio.to_thread(
            self.client.create_multipart_upload, Bucket=bucket, Key=key, ContentType=content_type
        )
        return str(response["UploadId"])

    async def complete_multipart(
        self, bucket: str, key: str, upload_id: str, parts: list[tuple[int, str]]
    ) -> None:
        from botocore.exceptions import ClientError

        ordered = [{"PartNumber": n, "ETag": etag} for n, etag in sorted(parts)]
        try:
            await asyncio.to_thread(
                self.client.complete_multipart_upload,
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": ordered},
            )
        except ClientError as exc:
            raise MultipartUploadError(_error_code(exc) or "MultipartError", str(exc)) from exc

    async def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        """Abort an open multipart upload. An unknown upload is not an error."""
        from botocore.exceptions import ClientError

        try:
            await asyncio.to_thread(
                self.client.abort_multipart_upload, Bucket=bucket, Key=key, UploadId=upload_id
            )
        except ClientError as exc:
            if _error_code(exc) in {"NoSuchUpload", *_MISSING_CODES}:
                return
            raise

    async def put_bytes(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        cache_control: str | None = None,
    ) -> None:
        extra: dict[str, Any] = {"ContentType": content_type}
        if cache_control:
            extra["CacheControl"] = cache_control
        # Cancelling an await does not stop the boto thread. A writer must
        # drain its last PUT before releasing the tour's cleanup guard.
        upload = asyncio.create_task(
            asyncio.to_thread(self.client.put_object, Bucket=bucket, Key=key, Body=data, **extra)
        )
        try:
            await asyncio.shield(upload)
        except asyncio.CancelledError:
            await asyncio.gather(upload, return_exceptions=True)
            raise

    async def get_bytes(
        self, bucket: str, key: str, *, max_bytes: int, if_match: str | None = None
    ) -> bytes:
        from botocore.exceptions import ClientError

        def _read() -> bytes:
            try:
                options = {"IfMatch": if_match} if if_match is not None else {}
                response = self.client.get_object(Bucket=bucket, Key=key, **options)
            except ClientError as exc:
                if _error_code(exc) in {"412", "PreconditionFailed"}:
                    raise ObjectChangedError("Upload version changed") from None
                if _error_code(exc) in _MISSING_CODES:
                    raise ObjectNotFoundError(key) from exc
                raise
            body = response["Body"]
            try:
                if if_match is not None and response.get("ETag") != if_match:
                    raise ObjectChangedError("Upload version changed")
                if int(response.get("ContentLength") or 0) > max_bytes:
                    raise ObjectTooLargeError(f"{key} is larger than {max_bytes} bytes")
                data = cast(bytes, body.read(max_bytes + 1))
            finally:
                body.close()
            if len(data) > max_bytes:
                raise ObjectTooLargeError(f"{key} is larger than {max_bytes} bytes")
            return data

        return await asyncio.to_thread(_read)

    async def get_range(self, bucket: str, key: str, *, start: int, length: int) -> bytes:
        """Read at most length bytes, starting at a zero-based offset."""
        if start < 0 or length <= 0:
            raise ValueError("Invalid byte range")
        from botocore.exceptions import ClientError

        def _read() -> bytes:
            try:
                response = self.client.get_object(
                    Bucket=bucket, Key=key, Range=f"bytes={start}-{start + length - 1}"
                )
            except ClientError as exc:
                if _error_code(exc) in _MISSING_CODES:
                    raise ObjectNotFoundError(key) from exc
                if _error_code(exc) in {"InvalidRange", "416"}:
                    return b""
                raise
            body = response["Body"]
            try:
                return cast(bytes, body.read(length))
            finally:
                body.close()

        return await asyncio.to_thread(_read)

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        from botocore.exceptions import ClientError

        try:
            response = await asyncio.to_thread(self.client.head_object, Bucket=bucket, Key=key)
        except ClientError as exc:
            if _error_code(exc) in _MISSING_CODES:
                return None
            raise
        return ObjectInfo(
            key=key,
            size_bytes=int(response.get("ContentLength") or 0),
            content_type=response.get("ContentType"),
            etag=response.get("ETag"),
        )

    async def delete_object(self, bucket: str, key: str) -> None:
        """Delete one object. A missing object is not an error."""
        await asyncio.to_thread(self.client.delete_object, Bucket=bucket, Key=key)

    async def delete_prefix(self, bucket: str, prefix: str) -> int:
        """Delete every object and every open multipart upload under ``prefix``.

        Returns the number of deleted objects. Raises ``ObjectStoreError`` when
        S3 reports a key that it could not delete, so a caller can retry.
        """
        check_folder_prefix(prefix)
        return await asyncio.to_thread(self._delete_prefix_sync, bucket, prefix)

    def _delete_prefix_sync(self, bucket: str, prefix: str) -> int:
        deleted = 0
        pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        for page in pages:
            keys = [item["Key"] for item in page.get("Contents", [])]
            for start in range(0, len(keys), _DELETE_BATCH):
                batch = keys[start : start + _DELETE_BATCH]
                response = self.client.delete_objects(
                    Bucket=bucket,
                    Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
                )
                errors = response.get("Errors") or []
                if errors:
                    first = errors[0]
                    raise ObjectStoreError(
                        f"{len(errors)} objects under {prefix} were not deleted "
                        f"(first: {first.get('Key')}: {first.get('Code')})"
                    )
                deleted += len(batch)
        uploads = self.client.get_paginator("list_multipart_uploads").paginate(
            Bucket=bucket, Prefix=prefix
        )
        for page in uploads:
            for upload in page.get("Uploads", []):
                self.client.abort_multipart_upload(
                    Bucket=bucket, Key=upload["Key"], UploadId=upload["UploadId"]
                )
        logger.info("Deleted %d objects under %s in bucket %s", deleted, prefix, bucket)
        return deleted


# -- store selection -----------------------------------------------------------

_override: ObjectStore | None = None
_cached: tuple[tuple[str, ...], S3ObjectStore] | None = None


def _settings_key() -> tuple[str, ...]:
    return (
        r2_endpoint(),
        settings.R2_ACCESS_KEY_ID,
        settings.R2_SECRET_ACCESS_KEY,
        settings.R2_PRIVATE_BUCKET,
        settings.R2_PUBLIC_BUCKET,
        settings.R2_PUBLIC_BASE_URL,
    )


def get_object_store() -> ObjectStore:
    """The object store. Raises ``R2NotConfiguredError`` (503) when R2 is not configured.

    A store set with ``set_object_store`` wins. Otherwise one ``S3ObjectStore``
    is built from the settings and reused while the settings stay the same.
    """
    global _cached  # noqa: PLW0603
    if _override is not None:
        return _override
    if not r2_configured():
        raise R2NotConfiguredError()
    key = _settings_key()
    if _cached is None or _cached[0] != key:
        _cached = (key, S3ObjectStore.from_settings())
    return _cached[1]


def set_object_store(store: ObjectStore | None) -> None:
    """Use ``store`` for every ``get_object_store()`` call. ``None`` goes back to the settings."""
    global _override, _cached  # noqa: PLW0603
    _override = store
    _cached = None
