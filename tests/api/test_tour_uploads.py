"""Presigned tour uploads (POST /api/v1/tours/{id}/uploads, /complete, /abort) and the purge enqueue.

The object store is ``InMemoryObjectStore``. No R2 or network call is made.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, TourStatus, TourVisibility
from app.models.tours import AIJob, Tour
from app.services.r2 import InMemoryObjectStore, set_object_store

pytestmark = pytest.mark.asyncio

MIB = 1024 * 1024
GIB = 1024 * MIB
HEX24 = re.compile(r"^[0-9a-f]{24}$")
OTHER_PREFIX = "fedcba9876543210fedcba98"


@pytest.fixture
def store() -> Iterator[InMemoryObjectStore]:
    fake = InMemoryObjectStore()
    set_object_store(fake)
    yield fake
    set_object_store(None)


async def _tour(db_session, owner, *, published: bool = False, prefix: str | None = None) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Upload Tour",
        status=TourStatus.published if published else TourStatus.draft,
        is_public=published,
        visibility=TourVisibility.public if published else TourVisibility.private,
        storage_prefix=prefix,
    )
    db_session.add(tour)
    await db_session.commit()
    return tour


def _body(kind: str = "pano_original", content_type: str = "image/jpeg", size: int = 1000) -> dict:
    return {"kind": kind, "filename": "room.jpg", "content_type": content_type, "size_bytes": size}


async def _stored_prefix(db_session, tour_id: str) -> str | None:
    return (
        await db_session.execute(select(Tour.storage_prefix).where(Tour.id == tour_id))
    ).scalar_one()


async def test_r2_not_configured_503(user_client, db_session, test_user, monkeypatch):
    set_object_store(None)
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "")
    tour = await _tour(db_session, test_user)

    for path, body in (
        ("uploads", _body()),
        ("uploads/complete", {"key": "t/x"}),
        ("uploads/abort", {"key": "t/x"}),
    ):
        response = await user_client.post(f"/api/v1/tours/{tour.id}/{path}", json=body)
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "R2_NOT_CONFIGURED"
    assert await _stored_prefix(db_session, tour.id) is None


async def test_create_tour_has_no_prefix_until_first_upload(user_client, db_session, store):
    created = await user_client.post("/api/v1/tours", json={"title": "New"})
    assert created.status_code == 201, created.text
    tour_id = created.json()["id"]
    assert await _stored_prefix(db_session, tour_id) is None

    first = await user_client.post(f"/api/v1/tours/{tour_id}/uploads", json=_body())
    second = await user_client.post(f"/api/v1/tours/{tour_id}/uploads", json=_body())

    assert first.status_code == 201, first.text
    prefix = await _stored_prefix(db_session, tour_id)
    assert prefix is not None and HEX24.match(prefix)
    for response in (first, second):
        key = response.json()["key"]
        assert re.fullmatch(rf"t/{prefix}/originals/[0-9a-f]{{32}}\.jpg", key), key
    assert first.json()["key"] != second.json()["key"]


async def test_single_put_ticket(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads",
        json=_body(content_type="Image/PNG; charset=binary", size=100 * MIB),
    )

    assert response.status_code == 201, response.text
    ticket = response.json()
    assert ticket["kind"] == "pano_original"
    assert ticket["multipart"] is False
    assert ticket["method"] == "PUT"
    assert ticket["url"] and ticket["key"] in ticket["url"]
    assert ticket["headers"] == {"Content-Type": "image/png"}
    assert ticket["key"].endswith(".png")
    assert ticket["multipart_upload_id"] is None
    assert ticket["part_size"] is None
    assert ticket["parts"] == []
    assert ticket["expires_at"]
    assert store.presigned_puts[-1] == (store.private_bucket, ticket["key"], "image/png", 100 * MIB)


async def test_upload_single_vs_multipart_threshold(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)

    at_limit = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads", json=_body(size=100 * MIB)
    )
    above = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads", json=_body(size=100 * MIB + 1)
    )

    assert at_limit.json()["multipart"] is False
    assert above.status_code == 201, above.text
    ticket = above.json()
    assert ticket["multipart"] is True
    assert ticket["url"] is None
    assert ticket["part_size"] == 64 * MIB
    assert [p["part_number"] for p in ticket["parts"]] == [1, 2]
    assert all(ticket["multipart_upload_id"] in p["url"] for p in ticket["parts"])
    assert store.open_uploads(store.private_bucket) == [ticket["key"]]


async def test_large_video_gets_64_parts(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads", json=_body("video", "video/quicktime", 4 * GIB)
    )

    assert response.status_code == 201, response.text
    ticket = response.json()
    assert ticket["key"].endswith(".mov")
    assert "/video/" in ticket["key"]
    assert len(ticket["parts"]) == 64


@pytest.mark.parametrize("mime", ["image/heic", "image/heif"])
async def test_ticket_accepts_heic_pano(user_client, db_session, test_user, store, mime):
    tour = await _tour(db_session, test_user)
    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads", json=_body(content_type=mime)
    )
    assert response.status_code == 201, response.text
    assert response.json()["key"].endswith("." + mime.split("/")[1])


@pytest.mark.parametrize("name", ["raw.insP", "video.insV"])
async def test_ticket_rejects_insp_name(user_client, db_session, test_user, store, name):
    tour = await _tour(db_session, test_user)
    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads", json={**_body("video", "video/mp4"), "filename": name}
    )
    assert (
        response.status_code == 422
        and response.json()["error"]["code"] == "INSTA360_EXPORT_REQUIRED"
    )


async def test_ticket_accepts_capture_frame_jpeg_only(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    path = f"/api/v1/tours/{tour.id}/uploads"
    assert (await user_client.post(path, json=_body("capture_frame"))).status_code == 201
    assert (
        await user_client.post(path, json=_body("capture_frame", "image/heic"))
    ).status_code == 422


async def test_refresh_keeps_multipart_and_parts(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    path = f"/api/v1/tours/{tour.id}/uploads"
    body = _body(size=130 * MIB)
    first = (await user_client.post(path, json=body)).json()
    key, upload_id = first["key"], first["multipart_upload_id"]
    payload = {
        "key": key,
        "multipart_upload_id": upload_id,
        "size_bytes": body["size_bytes"],
        "content_type": "image/jpeg",
    }
    response = await user_client.post(path + "/refresh", json=payload)
    assert response.status_code == 200, response.text
    ticket = response.json()
    assert ticket["key"] == key and ticket["multipart_upload_id"] == upload_id
    assert [part["part_number"] for part in ticket["parts"]] == [1, 2, 3]
    assert len(store.open_uploads(store.private_bucket)) == 1
    assert (
        await user_client.post(path + "/refresh", json={**payload, "key": "bad"})
    ).status_code == 404
    assert (
        await user_client.post(path + "/refresh", json={**payload, "content_type": "video/mp4"})
    ).status_code == 422


@pytest.mark.parametrize(
    ("kind", "content_type", "size", "code"),
    [
        ("pano_original", "image/jpeg", 200 * MIB + 1, "UPLOAD_LIMIT_EXCEEDED"),
        ("video", "video/mp4", 4 * GIB + 1, "UPLOAD_LIMIT_EXCEEDED"),
        ("video", "image/jpeg", 10, "UPLOAD_TYPE_NOT_ALLOWED"),
        ("capture_log", "application/zip", 500 * MIB + 1, "UPLOAD_LIMIT_EXCEEDED"),
        ("capture_log", "application/json", 10, "UPLOAD_TYPE_NOT_ALLOWED"),
        ("floor_plan", "application/pdf", 50 * MIB + 1, "UPLOAD_LIMIT_EXCEEDED"),
        ("floor_plan", "image/svg+xml", 10, "UPLOAD_TYPE_NOT_ALLOWED"),
        ("floor_plan", "video/mp4", 10, "UPLOAD_TYPE_NOT_ALLOWED"),
        ("roomplan", "model/vnd.usdz+zip", 200 * MIB + 1, "UPLOAD_LIMIT_EXCEEDED"),
        ("roomplan", "text/plain", 10, "UPLOAD_TYPE_NOT_ALLOWED"),
    ],
)
async def test_upload_rejects_kind_type_and_size(
    user_client, db_session, test_user, store, kind, content_type, size, code
):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads", json=_body(kind, content_type, size)
    )

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error["details"]["kind"] == kind
    # A refused request does not give the tour a prefix.
    assert await _stored_prefix(db_session, tour.id) is None


@pytest.mark.parametrize(
    ("kind", "content_type", "ext"),
    [
        ("pano_original", "image/webp", "webp"),
        ("video", "video/mp4", "mp4"),
        ("capture_log", "application/zip", "zip"),
        ("floor_plan", "image/png", "png"),
        ("floor_plan", "application/pdf", "pdf"),
        ("roomplan", "application/json", "json"),
        ("roomplan", "model/vnd.usdz+zip", "usdz"),
    ],
)
async def test_upload_accepts_each_kind(
    user_client, db_session, test_user, store, kind, content_type, ext
):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads", json=_body(kind, content_type, 1000)
    )

    assert response.status_code == 201, response.text
    assert response.json()["key"].endswith(f".{ext}")


@pytest.mark.parametrize("bad", [{"size_bytes": 0}, {"filename": ""}, {"kind": "selfie"}])
async def test_upload_body_validation(user_client, db_session, test_user, store, bad):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(f"/api/v1/tours/{tour.id}/uploads", json=_body() | bad)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_foreign_tour_404(user_client, db_session, test_user_2, store):
    # A published public tour of another user: get_tour would return it, ownership must not.
    tour = await _tour(db_session, test_user_2, published=True, prefix=OTHER_PREFIX)
    key = f"t/{OTHER_PREFIX}/originals/{'a' * 32}.jpg"
    await store.put_bytes(store.private_bucket, key, b"x", content_type="image/jpeg")

    for path, body in (
        ("uploads", _body()),
        ("uploads/complete", {"key": key}),
        ("uploads/abort", {"key": key}),
    ):
        response = await user_client.post(f"/api/v1/tours/{tour.id}/{path}", json=body)
        assert response.status_code == 404, (path, response.text)
    assert await store.head(store.private_bucket, key) is not None


async def test_deleted_tour_404(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    assert (await user_client.delete(f"/api/v1/tours/{tour.id}")).status_code == 204

    response = await user_client.post(f"/api/v1/tours/{tour.id}/uploads", json=_body())

    assert response.status_code == 404


async def _ticket(user_client, tour_id: str, **body) -> dict:
    response = await user_client.post(f"/api/v1/tours/{tour_id}/uploads", json=_body(**body))
    assert response.status_code == 201, response.text
    return response.json()


async def test_complete_single_put(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(user_client, tour.id)
    await store.put_bytes(
        store.private_bucket, ticket["key"], b"x" * 1000, content_type="image/jpeg"
    )

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/complete", json={"key": ticket["key"]}
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "key": ticket["key"],
        "kind": "pano_original",
        "size_bytes": 1000,
        "content_type": "image/jpeg",
    }


async def test_complete_missing_object_409(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(user_client, tour.id)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/complete", json={"key": ticket["key"]}
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "UPLOAD_NOT_IN_STORAGE"


async def test_complete_rejects_foreign_prefix(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    await _ticket(user_client, tour.id)  # gives the tour its prefix
    foreign = f"t/{OTHER_PREFIX}/originals/{'a' * 32}.jpg"
    await store.put_bytes(store.private_bucket, foreign, b"x", content_type="image/jpeg")

    for key in (foreign, "t/../x", "anything", f"t/{OTHER_PREFIX}/scenes/{'a' * 32}.jpg"):
        response = await user_client.post(
            f"/api/v1/tours/{tour.id}/uploads/complete", json={"key": key}
        )
        assert response.status_code == 404, (key, response.text)
        assert response.json()["error"]["code"] == "UPLOAD_NOT_FOUND"
        abort = await user_client.post(f"/api/v1/tours/{tour.id}/uploads/abort", json={"key": key})
        assert abort.status_code == 404
    assert await store.head(store.private_bucket, foreign) is not None


async def test_complete_without_prefix_404(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/complete",
        json={"key": f"t/{OTHER_PREFIX}/originals/{'a' * 32}.jpg"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "UPLOAD_NOT_FOUND"


async def test_complete_deletes_an_object_over_the_limit(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(
        user_client, tour.id, kind="floor_plan", content_type="image/png", size=10
    )
    # The client wrote more than the kind allows (only possible through a multipart upload).
    store.objects[(store.private_bucket, ticket["key"])] = store.make_object(
        b"x" * (50 * MIB + 1), "image/png"
    )

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/complete", json={"key": ticket["key"]}
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "UPLOAD_LIMIT_EXCEEDED"
    assert await store.head(store.private_bucket, ticket["key"]) is None


async def test_complete_multipart(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(
        user_client, tour.id, kind="video", content_type="video/mp4", size=101 * MIB
    )
    upload_id = ticket["multipart_upload_id"]
    bucket, key = store.private_bucket, ticket["key"]
    etags = [
        store.upload_part(bucket, key, upload_id, 1, b"a" * 10),
        store.upload_part(bucket, key, upload_id, 2, b"b" * 5),
    ]
    body = {
        "key": key,
        "multipart_upload_id": upload_id,
        "parts": [{"part_number": n, "etag": e} for n, e in enumerate(etags, start=1)],
    }

    response = await user_client.post(f"/api/v1/tours/{tour.id}/uploads/complete", json=body)
    repeat = await user_client.post(f"/api/v1/tours/{tour.id}/uploads/complete", json=body)

    assert response.status_code == 200, response.text
    assert response.json()["size_bytes"] == 15
    assert response.json()["kind"] == "video"
    # A repeat after success finds the object, so a retry by the client is safe.
    assert repeat.status_code == 200, repeat.text


async def test_complete_multipart_with_bad_parts_409(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(
        user_client, tour.id, kind="video", content_type="video/mp4", size=101 * MIB
    )

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/complete",
        json={
            "key": ticket["key"],
            "multipart_upload_id": ticket["multipart_upload_id"],
            "parts": [{"part_number": 1, "etag": '"nope"'}],
        },
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "UPLOAD_NOT_IN_STORAGE"
    assert error["details"]["reason"] == "InvalidPart"


@pytest.mark.parametrize(
    "parts",
    [None, [], [{"part_number": 1, "etag": "a"}, {"part_number": 1, "etag": "b"}]],
)
async def test_complete_multipart_needs_distinct_parts(
    user_client, db_session, test_user, store, parts
):
    tour = await _tour(db_session, test_user)
    body = {"key": "t/x", "multipart_upload_id": "u-1", "parts": parts}

    response = await user_client.post(f"/api/v1/tours/{tour.id}/uploads/complete", json=body)

    assert response.status_code == 422


async def test_abort_multipart_and_delete(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(
        user_client, tour.id, kind="video", content_type="video/mp4", size=101 * MIB
    )
    single = await _ticket(user_client, tour.id)
    await store.put_bytes(store.private_bucket, single["key"], b"x", content_type="image/jpeg")

    multi = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/abort",
        json={"key": ticket["key"], "multipart_upload_id": ticket["multipart_upload_id"]},
    )
    plain = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/abort", json={"key": single["key"]}
    )
    again = await user_client.post(
        f"/api/v1/tours/{tour.id}/uploads/abort", json={"key": single["key"]}
    )

    assert (multi.status_code, plain.status_code, again.status_code) == (204, 204, 204)
    assert store.open_uploads(store.private_bucket) == []
    assert await store.head(store.private_bucket, single["key"]) is None


async def test_delete_tour_enqueues_purge(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user, prefix=OTHER_PREFIX)
    tour_id = tour.id

    response = await user_client.delete(f"/api/v1/tours/{tour_id}")

    assert response.status_code == 204, response.text
    job = (await db_session.execute(select(AIJob).where(AIJob.tour_id == tour_id))).scalar_one()
    assert job.job_type == AIJobType.tour_media_purge.value
    assert job.status == AIJobStatus.pending.value
    assert job.queue == AIJobQueue.cpu
    assert job.cost_credits == 0
    assert job.user_id == test_user.id
    assert job.payload == {"tour_id": tour_id, "storage_prefix": OTHER_PREFIX}
    deleted_at = (
        await db_session.execute(select(Tour.deleted_at).where(Tour.id == tour_id))
    ).scalar_one()
    assert deleted_at is not None


@pytest.mark.parametrize("atlas", [True, False])
async def test_abort_preserves_atlas_frames_and_failed_panorama_inputs(
    user_client, db_session, test_user, store, atlas
):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(user_client, tour.id, kind="capture_frame" if atlas else "pano_original")
    key = ticket["key"]
    await store.put_bytes(store.private_bucket, key, b"image", content_type="image/jpeg")
    job = AIJob(
        id=str(uuid.uuid4()),
        user_id=test_user.id,
        tour_id=tour.id,
        job_type="atlas_draft" if atlas else "pano_preprocess",
        queue=AIJobQueue.cpu,
        status="processing" if atlas else "failed",
        progress=0,
        input_ref=None if atlas else key,
        payload={"body": {"input_keys": [key]}} if atlas else {},
    )
    db_session.add(job)
    await db_session.commit()
    response = await user_client.post(f"/api/v1/tours/{tour.id}/uploads/abort", json={"key": key})
    assert response.status_code == 409, response.text
    assert await store.head(store.private_bucket, key)


async def test_private_plan_uses_a_clean_owner_copy_and_analysis_receipt(
    user_client, db_session, test_user, store
):
    import io

    from PIL import Image

    tour = await _tour(db_session, test_user)
    tid = tour.id
    drawing = io.BytesIO()
    Image.new("RGB", (400, 320), "navy").save(drawing, "PNG")
    raw = drawing.getvalue() + b"file-metadata"
    ticket = await _ticket(
        user_client, tid, kind="floor_plan", content_type="image/png", size=len(raw)
    )
    key = ticket["key"]
    await store.put_bytes(store.private_bucket, key, raw, content_type="image/png")
    base = f"/api/v1/tours/{tid}/floor-plans"
    payload = {"name": "First floor", "image_url": "r2://" + key}
    response = await user_client.post(base, json=payload)
    assert response.status_code == 201, response.text
    plan = response.json()
    url = plan["image_url"]
    assert "/preview/media/" in url and key not in url
    assert not store.keys(store.public_bucket)
    await store.put_bytes(store.private_bucket, key, b"new", content_type="image/png")
    preview = await user_client.get(url)
    assert preview.status_code == 200, preview.text[:120]
    assert preview.content.startswith(b"\xff\xd8") and b"file-metadata" not in preview.content
    path = f"{base}/{plan['id']}"
    assert (await user_client.get(path)).json()["image_url"] == url
    assert (await user_client.put(path, json={"image_url": url})).json()["image_url"] == url
    key_header = {"Idempotency-Key": "check-plan"}
    first = await user_client.post(path + "/analyze", headers=key_header)
    assert first.status_code == 202, first.text
    second = await user_client.post(path + "/analyze", headers=key_header)
    assert second.status_code == 202 and second.json() == first.json()
    other = await _tour(db_session, test_user)
    response = await user_client.post(f"/api/v1/tours/{other.id}/floor-plans", json=payload)
    assert response.status_code == 404, response.text
    response = await user_client.put(path, json=payload)
    assert response.status_code == 422, response.text
    assert (await user_client.get(path)).json()["image_url"] == url


async def test_plan_upload_aborted_between_head_and_read(
    user_client, db_session, test_user, store, monkeypatch
):
    tour = await _tour(db_session, test_user)
    ticket = await _ticket(
        user_client, tour.id, kind="floor_plan", content_type="image/png", size=5
    )
    key = ticket["key"]
    await store.put_bytes(store.private_bucket, key, b"image", content_type="image/png")
    read = store.get_bytes

    async def aborted(bucket, object_key, **kwargs):
        await store.delete_object(bucket, object_key)
        return await read(bucket, object_key, **kwargs)

    monkeypatch.setattr(store, "get_bytes", aborted)
    result = await user_client.post(
        f"/api/v1/tours/{tour.id}/floor-plans",
        json={"name": "Ground", "image_url": "r2://" + key},
    )
    assert result.status_code == 409, result.text
    assert "changed" in result.text


@pytest.mark.parametrize("replace", [False, True])
async def test_locked_plan_preserves_concurrent_media(db_session, test_user, store, replace):
    from sqlalchemy import update

    from app.schemas.tour import FloorPlanCreate
    from app.services.r2 import keys
    from app.services.tour.floor_plans import _attach_plan, _locked_plan, create_floor_plan
    from app.services.tour.helpers import get_owned_live_tour

    prefix = keys.new_storage_prefix()
    tour = await _tour(db_session, test_user, prefix=prefix)
    if replace:
        plan = await create_floor_plan(
            db_session,
            tour.id,
            test_user.id,
            FloorPlanCreate(name="Existing", image_url="https://example.com/plan.jpg"),
        )
    # Emulate a competing writer that committed while this identity-map
    # instance was loaded for the ticket HEAD request.
    prior = {"https://generated.invalid/already": keys.job_key(prefix, "prior", "web-0.jpg")}
    await db_session.execute(
        update(Tour)
        .where(Tour.id == tour.id)
        .values(generated_media=prior)
        .execution_options(synchronize_session=False)
    )
    assert not tour.generated_media
    locked = (
        await _locked_plan(db_session, plan, test_user.id)
        if replace
        else await get_owned_live_tour(db_session, tour.id, test_user.id, lock=True)
    )
    url = await _attach_plan(db_session, locked, (prefix, b"jpeg"))
    await db_session.refresh(locked)
    assert locked.generated_media.keys() == {*prior, url}
    assert (
        locked.generated_media["https://generated.invalid/already"]
        == prior["https://generated.invalid/already"]
    )
