"""S3ObjectStore error mapping with a stubbed boto3 client (no network)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from botocore.stub import Stubber

from app.services.r2 import (
    MultipartUploadError,
    ObjectNotFoundError,
    ObjectStoreError,
    S3ObjectStore,
)

pytestmark = pytest.mark.asyncio

BUCKET = "tours-private"


@pytest.fixture
def store() -> S3ObjectStore:
    return S3ObjectStore(
        endpoint_url="http://127.0.0.1:9",
        access_key_id="k",
        secret_access_key="s",
        private_bucket=BUCKET,
        public_bucket="tours-public",
        public_base_url="https://media.example.com",
    )


@pytest.fixture
def stub(store: S3ObjectStore) -> Iterator[Stubber]:
    with Stubber(store.client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


async def test_complete_maps_the_s3_error_code(store, stub):
    stub.add_client_error(
        "complete_multipart_upload", service_error_code="NoSuchUpload", http_status_code=404
    )

    with pytest.raises(MultipartUploadError) as exc:
        await store.complete_multipart(BUCKET, "t/k.mp4", "u-1", [(1, '"e"')])

    assert exc.value.code == "NoSuchUpload"


async def test_abort_of_an_unknown_upload_is_not_an_error(store, stub):
    stub.add_client_error(
        "abort_multipart_upload", service_error_code="NoSuchUpload", http_status_code=404
    )

    await store.abort_multipart(BUCKET, "t/k.mp4", "u-1")


async def test_abort_other_errors_raise(store, stub):
    stub.add_client_error(
        "abort_multipart_upload", service_error_code="AccessDenied", http_status_code=403
    )

    with pytest.raises(Exception, match="AccessDenied"):
        await store.abort_multipart(BUCKET, "t/k.mp4", "u-1")


async def test_head_of_a_missing_key_is_none(store, stub):
    stub.add_client_error("head_object", service_error_code="404", http_status_code=404)

    assert await store.head(BUCKET, "t/missing.jpg") is None


async def test_get_bytes_of_a_missing_key(store, stub):
    stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)

    with pytest.raises(ObjectNotFoundError):
        await store.get_bytes(BUCKET, "t/missing.jpg", max_bytes=10)


async def test_delete_prefix_raises_when_a_key_stays(store, stub):
    stub.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "t/p/a.jpg"}, {"Key": "t/p/b.jpg"}], "IsTruncated": False},
        {"Bucket": BUCKET, "Prefix": "t/p/"},
    )
    stub.add_response(
        "delete_objects",
        {"Errors": [{"Key": "t/p/b.jpg", "Code": "InternalError", "Message": "try again"}]},
    )

    with pytest.raises(ObjectStoreError, match="t/p/b.jpg: InternalError"):
        await store.delete_prefix(BUCKET, "t/p/")


@pytest.mark.parametrize("prefix", ["", "t/", "/t/p/", "t/p"])
async def test_delete_prefix_refuses_a_short_prefix(store, prefix):
    with pytest.raises(ValueError):
        await store.delete_prefix(BUCKET, prefix)
