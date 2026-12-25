"""S3ObjectStore against a local S3 server (moto), started in this process.

Real Cloudflare R2 is not tested here.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from moto.server import ThreadedMotoServer

from app.services.r2 import MultipartUploadError, S3ObjectStore

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

MIB = 1024 * 1024


def _create_bucket(store: S3ObjectStore, bucket: str) -> None:
    # moto refuses a bucket without a location constraint for region "auto".
    store.client.create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "auto"}
    )


def _drop_bucket(store: S3ObjectStore, bucket: str) -> None:
    client = store.client
    for upload in client.list_multipart_uploads(Bucket=bucket).get("Uploads", []):
        client.abort_multipart_upload(Bucket=bucket, Key=upload["Key"], UploadId=upload["UploadId"])
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for item in page.get("Contents", []):
            client.delete_object(Bucket=bucket, Key=item["Key"])
    client.delete_bucket(Bucket=bucket)


@pytest.fixture(scope="module")
def endpoint() -> Iterator[str]:
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest_asyncio.fixture
async def store(endpoint: str) -> AsyncIterator[S3ObjectStore]:
    run = uuid.uuid4().hex[:10]
    s3 = S3ObjectStore(
        endpoint_url=endpoint,
        access_key_id="test",
        secret_access_key="test",
        private_bucket=f"tours-private-{run}",
        public_bucket=f"tours-public-{run}",
        public_base_url="https://media.example.com",
    )
    for bucket in (s3.private_bucket, s3.public_bucket):
        _create_bucket(s3, bucket)
    try:
        yield s3
    finally:
        for bucket in (s3.private_bucket, s3.public_bucket):
            _drop_bucket(s3, bucket)


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


async def test_presigned_put_then_head(store: S3ObjectStore):
    body = b"\xff\xd8\xff" + b"x" * 1000
    key = "t/0123456789abcdef01234567/originals/" + "a" * 32 + ".jpg"
    ticket = store.presign_put(
        store.private_bucket, key, content_type="image/jpeg", content_length=len(body)
    )

    query = _query(ticket.url)
    signed = query["X-Amz-SignedHeaders"][0].split(";")
    assert {"content-type", "content-length", "host"} <= set(signed)
    # R2 must not get SDK checksum parameters that the client cannot match.
    assert not [name for name in query if "checksum" in name.lower()]
    assert ticket.headers == {"Content-Type": "image/jpeg"}

    async with httpx.AsyncClient() as client:
        response = await client.put(ticket.url, content=body, headers=ticket.headers)
    assert response.status_code == 200, response.text

    info = await store.head(store.private_bucket, key)
    assert info is not None
    assert (info.key, info.size_bytes, info.content_type) == (key, len(body), "image/jpeg")
    assert info.etag
    assert await store.head(store.private_bucket, key + ".missing") is None


async def test_multipart_two_parts(store: S3ObjectStore):
    key = "t/0123456789abcdef01234567/video/" + "b" * 32 + ".mp4"
    parts = [b"a" * (5 * MIB), b"b" * 1024]
    upload_id = await store.create_multipart(store.private_bucket, key, content_type="video/mp4")

    done: list[tuple[int, str]] = []
    async with httpx.AsyncClient(timeout=60) as client:
        for number, data in enumerate(parts, start=1):
            url = store.presign_part(store.private_bucket, key, upload_id, number)
            response = await client.put(url, content=data)
            assert response.status_code == 200, response.text
            done.append((number, response.headers["ETag"]))

    await store.complete_multipart(store.private_bucket, key, upload_id, done)

    info = await store.head(store.private_bucket, key)
    assert info is not None
    assert info.size_bytes == 5 * MIB + 1024
    assert info.content_type == "video/mp4"


async def test_complete_unknown_upload_raises(store: S3ObjectStore):
    # moto answers 500 here, where S3 and R2 answer 404 NoSuchUpload. The code mapping
    # is checked with a stubbed client in tests/unit/services/r2/test_s3_store_errors.py.
    with pytest.raises(MultipartUploadError) as exc:
        await store.complete_multipart(
            store.private_bucket, "t/x/y.mp4", "no-such-id", [(1, '"e"')]
        )
    assert exc.value.code


async def test_abort_multipart(store: S3ObjectStore):
    key = "t/0123456789abcdef01234567/video/" + "c" * 32 + ".mp4"
    upload_id = await store.create_multipart(store.private_bucket, key, content_type="video/mp4")

    await store.abort_multipart(store.private_bucket, key, upload_id)
    await store.abort_multipart(store.private_bucket, key, upload_id)  # repeat: no error

    uploads = store.client.list_multipart_uploads(Bucket=store.private_bucket).get("Uploads", [])
    assert uploads == []


async def test_presigned_get(store: S3ObjectStore):
    key = "t/0123456789abcdef01234567/jobs/job-1/input.bin"
    await store.put_bytes(store.private_bucket, key, b"payload", content_type="application/x-bin")

    url = store.presign_get(store.private_bucket, key, expires_s=60)
    async with httpx.AsyncClient() as client:
        response = await client.get(url)

    assert response.status_code == 200
    assert response.content == b"payload"
    assert await store.get_bytes(store.private_bucket, key, max_bytes=100) == b"payload"


async def test_put_bytes_sets_cache_control(store: S3ObjectStore):
    key = "t/0123456789abcdef01234567/scenes/s1/abcdef012345/vr.jpg"
    await store.put_bytes(
        store.public_bucket,
        key,
        b"jpg",
        content_type="image/jpeg",
        cache_control="public, max-age=31536000, immutable",
    )

    head = store.client.head_object(Bucket=store.public_bucket, Key=key)
    assert head["CacheControl"] == "public, max-age=31536000, immutable"


async def test_delete_prefix_only_under_prefix(store: S3ObjectStore):
    prefix = "t/0123456789abcdef01234567/"
    other = "t/fedcba9876543210fedcba98/"
    bucket = store.private_bucket
    for key in ("originals/a.jpg", "video/b.mp4", "scenes/s/r/tiles/0/0_0.jpg"):
        await store.put_bytes(bucket, prefix + key, b"x", content_type="image/jpeg")
    await store.put_bytes(bucket, other + "originals/a.jpg", b"y", content_type="image/jpeg")
    # A started multipart upload under the prefix holds data too.
    await store.create_multipart(bucket, prefix + "video/open.mp4", content_type="video/mp4")

    deleted = await store.delete_prefix(bucket, prefix)

    assert deleted == 3
    remaining = [
        item["Key"] for item in store.client.list_objects_v2(Bucket=bucket).get("Contents", [])
    ]
    assert remaining == [other + "originals/a.jpg"]
    assert store.client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []
    assert await store.delete_prefix(bucket, prefix) == 0


async def test_delete_prefix_handles_more_than_one_page(store: S3ObjectStore):
    prefix = "t/0123456789abcdef01234567/"
    for index in range(1005):
        store.client.put_object(
            Bucket=store.public_bucket, Key=f"{prefix}tiles/{index}.jpg", Body=b""
        )

    assert await store.delete_prefix(store.public_bucket, prefix) == 1005
    assert store.client.list_objects_v2(Bucket=store.public_bucket).get("KeyCount") == 0


async def test_get_range_returns_requested_bytes(store):
    await store.put_bytes(
        store.private_bucket, "range.jpg", b"0123456789", content_type="image/jpeg"
    )
    assert await store.get_range(store.private_bucket, "range.jpg", start=2, length=4) == b"2345"
    assert await store.get_range(store.private_bucket, "range.jpg", start=7, length=50) == b"789"


async def test_conditional_get_rejects_equal_size_replacement(store: S3ObjectStore):
    from app.services.r2.service import ObjectChangedError

    key = "t/0123456789abcdef01234567/upload/versioned.jpg"
    await store.put_bytes(store.private_bucket, key, b"before", content_type="image/jpeg")
    info = await store.head(store.private_bucket, key)
    assert info and info.etag
    assert (
        await store.get_bytes(store.private_bucket, key, max_bytes=10, if_match=info.etag)
        == b"before"
    )
    await store.put_bytes(store.private_bucket, key, b"edited", content_type="image/jpeg")
    with pytest.raises(ObjectChangedError):
        await store.get_bytes(store.private_bucket, key, max_bytes=10, if_match=info.etag)
