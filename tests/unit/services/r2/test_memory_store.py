"""The in-memory object store (the test fake) and the store selection from settings."""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.services.r2 import (
    InMemoryObjectStore,
    MultipartUploadError,
    ObjectNotFoundError,
    ObjectTooLargeError,
    R2NotConfiguredError,
    S3ObjectStore,
    get_object_store,
    r2_configured,
    set_object_store,
)

pytestmark = pytest.mark.asyncio

R2_SETTINGS = {
    "R2_ACCOUNT_ID": "acct",
    "R2_ACCESS_KEY_ID": "key-id",
    "R2_SECRET_ACCESS_KEY": "secret",
    "R2_PRIVATE_BUCKET": "tours-private",
    "R2_PUBLIC_BUCKET": "tours-public",
    "R2_PUBLIC_BASE_URL": "https://media.example.com/",
    "R2_ENDPOINT": "",
}


@pytest.fixture(autouse=True)
def _reset_store():
    set_object_store(None)
    yield
    set_object_store(None)


@pytest.fixture
def r2_env(monkeypatch):
    for name, value in R2_SETTINGS.items():
        monkeypatch.setattr(settings, name, value)


async def test_put_head_get_and_delete_prefix():
    store = InMemoryObjectStore()
    await store.put_bytes(store.private_bucket, "t/p/a.jpg", b"abc", content_type="image/jpeg")
    await store.put_bytes(store.private_bucket, "t/p/b/c.jpg", b"de", content_type="image/jpeg")
    await store.put_bytes(store.private_bucket, "t/q/a.jpg", b"f", content_type="image/jpeg")
    await store.put_bytes(store.public_bucket, "t/p/a.jpg", b"g", content_type="image/jpeg")

    info = await store.head(store.private_bucket, "t/p/a.jpg")
    assert info is not None
    assert (info.size_bytes, info.content_type) == (3, "image/jpeg")
    assert await store.get_bytes(store.private_bucket, "t/p/a.jpg", max_bytes=10) == b"abc"
    assert await store.head(store.private_bucket, "t/missing") is None

    assert await store.delete_prefix(store.private_bucket, "t/p/") == 2
    assert store.keys(store.private_bucket) == ["t/q/a.jpg"]
    assert store.keys(store.public_bucket) == ["t/p/a.jpg"]


async def test_get_bytes_refuses_large_objects():
    store = InMemoryObjectStore()
    await store.put_bytes(store.private_bucket, "k", b"12345", content_type="text/plain")

    with pytest.raises(ObjectTooLargeError):
        await store.get_bytes(store.private_bucket, "k", max_bytes=4)


@pytest.mark.parametrize("prefix", ["", "/", "t", "t/p"])
async def test_delete_prefix_needs_a_folder_prefix(prefix):
    store = InMemoryObjectStore()

    with pytest.raises(ValueError):
        await store.delete_prefix(store.private_bucket, prefix)


async def test_multipart_round_trip():
    store = InMemoryObjectStore()
    bucket = store.private_bucket
    upload_id = await store.create_multipart(bucket, "t/p/v.mp4", content_type="video/mp4")
    etag1 = store.upload_part(bucket, "t/p/v.mp4", upload_id, 1, b"aa")
    etag2 = store.upload_part(bucket, "t/p/v.mp4", upload_id, 2, b"b")

    with pytest.raises(MultipartUploadError) as bad:
        await store.complete_multipart(bucket, "t/p/v.mp4", upload_id, [(1, etag1), (2, '"x"')])
    assert bad.value.code == "InvalidPart"

    await store.complete_multipart(bucket, "t/p/v.mp4", upload_id, [(2, etag2), (1, etag1)])
    assert await store.get_bytes(bucket, "t/p/v.mp4", max_bytes=10) == b"aab"
    info = await store.head(bucket, "t/p/v.mp4")
    assert info is not None and info.content_type == "video/mp4"

    with pytest.raises(MultipartUploadError) as gone:
        await store.complete_multipart(bucket, "t/p/v.mp4", upload_id, [(1, etag1)])
    assert gone.value.code == "NoSuchUpload"


async def test_abort_and_delete_prefix_drop_open_uploads():
    store = InMemoryObjectStore()
    bucket = store.private_bucket
    first = await store.create_multipart(bucket, "t/p/a.mp4", content_type="video/mp4")
    second = await store.create_multipart(bucket, "t/p/b.mp4", content_type="video/mp4")

    await store.abort_multipart(bucket, "t/p/a.mp4", first)
    await store.abort_multipart(bucket, "t/p/a.mp4", first)  # a repeat is not an error
    assert store.open_uploads(bucket) == ["t/p/b.mp4"]

    await store.delete_prefix(bucket, "t/p/")
    assert store.open_uploads(bucket) == []
    with pytest.raises(MultipartUploadError):
        await store.complete_multipart(bucket, "t/p/b.mp4", second, [])


async def test_presign_and_public_url():
    store = InMemoryObjectStore(public_base_url="https://media.test/")
    put = store.presign_put(
        store.private_bucket, "t/p/a.jpg", content_type="image/jpeg", content_length=10
    )

    assert put.method == "PUT"
    assert put.headers == {"Content-Type": "image/jpeg"}
    assert store.public_url("t/p/x.jpg") == "https://media.test/t/p/x.jpg"
    assert "t/p/a.jpg" in store.presign_get(store.private_bucket, "t/p/a.jpg")
    part = store.presign_part(store.private_bucket, "t/p/a.jpg", "u1", 2, expires_s=77)
    assert part.endswith("uploadId=u1&partNumber=2&expires=77")


async def test_not_configured_raises_503_error(monkeypatch):
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "")

    assert r2_configured() is False
    with pytest.raises(R2NotConfiguredError) as exc:
        get_object_store()
    assert exc.value.status_code == 503
    assert exc.value.error_code == "R2_NOT_CONFIGURED"


@pytest.mark.parametrize("missing", sorted(set(R2_SETTINGS) - {"R2_ACCOUNT_ID", "R2_ENDPOINT"}))
async def test_every_required_setting_is_checked(r2_env, monkeypatch, missing):
    monkeypatch.setattr(settings, missing, "")

    assert r2_configured() is False


async def test_endpoint_or_account_is_needed(r2_env, monkeypatch):
    monkeypatch.setattr(settings, "R2_ACCOUNT_ID", "")
    assert r2_configured() is False

    monkeypatch.setattr(settings, "R2_ENDPOINT", "http://127.0.0.1:9")
    assert r2_configured() is True


async def test_configured_settings_build_an_s3_store(r2_env):
    store = get_object_store()

    assert isinstance(store, S3ObjectStore)
    assert store.endpoint_url == "https://acct.r2.cloudflarestorage.com"
    assert (store.private_bucket, store.public_bucket) == ("tours-private", "tours-public")
    assert store.public_url("t/p/vr.jpg") == "https://media.example.com/t/p/vr.jpg"
    assert get_object_store() is store  # built once


async def test_endpoint_setting_overrides_the_account_endpoint(r2_env, monkeypatch):
    monkeypatch.setattr(settings, "R2_ENDPOINT", "http://127.0.0.1:59000")

    store = get_object_store()

    assert isinstance(store, S3ObjectStore)
    assert store.endpoint_url == "http://127.0.0.1:59000"


async def test_set_object_store_overrides_settings(monkeypatch):
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "")
    fake = InMemoryObjectStore()

    set_object_store(fake)

    assert get_object_store() is fake


def test_secrets_are_masked():
    assert "R2_SECRET_ACCESS_KEY" in settings.SECRET_FIELD_NAMES
    assert "R2_ACCESS_KEY_ID" in settings.SECRET_FIELD_NAMES


async def test_get_range():
    store = InMemoryObjectStore()
    await store.put_bytes(store.private_bucket, "key", b"0123456", content_type="image/jpeg")
    assert await store.get_range(store.private_bucket, "key", start=2, length=3) == b"234"
    assert await store.get_range(store.private_bucket, "key", start=5, length=20) == b"56"
    with pytest.raises(ObjectNotFoundError):
        await store.get_range(store.private_bucket, "absent", start=1, length=5)
    with pytest.raises(ValueError):
        await store.get_range(store.private_bucket, "key", start=-1, length=5)
