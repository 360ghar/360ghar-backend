"""In-memory ``ObjectStore`` for tests and local runs without R2.

It keeps objects in a dict and gives ``memory://`` URLs. ``upload_part`` does
what a client PUT to a part URL does, so tests can run a multipart upload.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import uuid4

from app.core.utils import utc_now
from app.services.r2.service import (
    GET_EXPIRES_S,
    PART_EXPIRES_S,
    PUT_EXPIRES_S,
    MultipartUploadError,
    ObjectChangedError,
    ObjectInfo,
    ObjectNotFoundError,
    ObjectTooLargeError,
    PresignedRequest,
    check_folder_prefix,
)


def _etag(data: bytes) -> str:
    return f'"{hashlib.md5(data, usedforsecurity=False).hexdigest()}"'


@dataclass
class StoredObject:
    data: bytes
    content_type: str
    cache_control: str | None
    etag: str


@dataclass
class _OpenUpload:
    bucket: str
    key: str
    content_type: str
    parts: dict[int, bytes] = field(default_factory=dict)


class InMemoryObjectStore:
    """``ObjectStore`` that keeps everything in memory."""

    def __init__(
        self,
        *,
        private_bucket: str = "tours-private",
        public_bucket: str = "tours-public",
        public_base_url: str = "https://media.test",
    ) -> None:
        self.private_bucket = private_bucket
        self.public_bucket = public_bucket
        self.public_base_url = public_base_url.rstrip("/")
        self.objects: dict[tuple[str, str], StoredObject] = {}
        self.uploads: dict[str, _OpenUpload] = {}
        # (bucket, key, content_type, content_length) of each presign_put call.
        self.presigned_puts: list[tuple[str, str, str, int | None]] = []

    # -- helpers for tests ---------------------------------------------------

    @staticmethod
    def make_object(
        data: bytes, content_type: str, cache_control: str | None = None
    ) -> StoredObject:
        return StoredObject(data, content_type, cache_control, _etag(data))

    def keys(self, bucket: str) -> list[str]:
        return sorted(key for b, key in self.objects if b == bucket)

    def open_uploads(self, bucket: str) -> list[str]:
        return sorted(u.key for u in self.uploads.values() if u.bucket == bucket)

    def upload_part(
        self, bucket: str, key: str, upload_id: str, part_number: int, data: bytes
    ) -> str:
        """Store one part, as a client PUT to the part URL does. Returns its ETag."""
        upload = self.uploads.get(upload_id)
        if upload is None or (upload.bucket, upload.key) != (bucket, key):
            raise MultipartUploadError("NoSuchUpload")
        upload.parts[part_number] = data
        return _etag(data)

    # -- ObjectStore ---------------------------------------------------------

    def presign_put(
        self,
        bucket: str,
        key: str,
        *,
        content_type: str,
        content_length: int | None,
        expires_s: int = PUT_EXPIRES_S,
    ) -> PresignedRequest:
        self.presigned_puts.append((bucket, key, content_type, content_length))
        return PresignedRequest(
            url=f"memory://{bucket}/{key}?op=put&expires={expires_s}",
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
        return (
            f"memory://{bucket}/{key}?uploadId={upload_id}&partNumber={part_number}"
            f"&expires={expires_s}"
        )

    def presign_get(self, bucket: str, key: str, *, expires_s: int = GET_EXPIRES_S) -> str:
        return f"memory://{bucket}/{key}?op=get&expires={expires_s}"

    def public_url(self, key: str) -> str:
        return f"{self.public_base_url}/{key}"

    async def create_multipart(self, bucket: str, key: str, *, content_type: str) -> str:
        upload_id = uuid4().hex
        self.uploads[upload_id] = _OpenUpload(bucket, key, content_type)
        return upload_id

    async def complete_multipart(
        self, bucket: str, key: str, upload_id: str, parts: list[tuple[int, str]]
    ) -> None:
        upload = self.uploads.get(upload_id)
        if upload is None or (upload.bucket, upload.key) != (bucket, key):
            raise MultipartUploadError("NoSuchUpload")
        ordered = sorted(parts)
        if not ordered:
            raise MultipartUploadError("MalformedXML", "no parts")
        chunks: list[bytes] = []
        for number, etag in ordered:
            data = upload.parts.get(number)
            if data is None or _etag(data) != etag:
                raise MultipartUploadError("InvalidPart", f"part {number}")
            chunks.append(data)
        del self.uploads[upload_id]
        self.objects[(bucket, key)] = self.make_object(b"".join(chunks), upload.content_type)

    async def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        upload = self.uploads.get(upload_id)
        if upload is not None and (upload.bucket, upload.key) == (bucket, key):
            del self.uploads[upload_id]

    async def put_bytes(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        cache_control: str | None = None,
    ) -> None:
        self.objects[(bucket, key)] = self.make_object(data, content_type, cache_control)

    async def get_bytes(
        self, bucket: str, key: str, *, max_bytes: int, if_match: str | None = None
    ) -> bytes:
        stored = self.objects.get((bucket, key))
        if stored is None:
            raise ObjectNotFoundError(key)
        if if_match is not None and stored.etag != if_match:
            raise ObjectChangedError("Upload version changed")
        if len(stored.data) > max_bytes:
            raise ObjectTooLargeError(f"{key} is larger than {max_bytes} bytes")
        return stored.data

    async def get_range(self, bucket: str, key: str, *, start: int, length: int) -> bytes:
        """Read at most length bytes, starting at a zero-based offset."""
        if start < 0 or length <= 0:
            raise ValueError("Invalid byte range")
        stored = self.objects.get((bucket, key))
        if stored is None:
            raise ObjectNotFoundError(key)
        return stored.data[start : start + length]

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        stored = self.objects.get((bucket, key))
        if stored is None:
            return None
        return ObjectInfo(key, len(stored.data), stored.content_type, stored.etag)

    async def delete_object(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)

    async def delete_prefix(self, bucket: str, prefix: str) -> int:
        check_folder_prefix(prefix)
        doomed = [k for k in self.objects if k[0] == bucket and k[1].startswith(prefix)]
        for item in doomed:
            del self.objects[item]
        for upload_id, upload in list(self.uploads.items()):
            if upload.bucket == bucket and upload.key.startswith(prefix):
                del self.uploads[upload_id]
        return len(doomed)
