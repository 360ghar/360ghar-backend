"""All outbound operations are backed by in-memory test doubles."""

from __future__ import annotations

import hashlib
import io
import json
from uuid import uuid4

import httpx
import pytest
from PIL import Image
from sqlalchemy import select

from app.models.enums import SceneProvenance, TourModerationStatus, TourVisibility
from app.models.tours import Scene
from app.services.r2 import keys
from app.services.tour import delivery
from app.services.tour_ai import street_view as sv
from tests.api.test_publication_v2 import store as store
from tests.api.test_tour_property_link import _tour

pytestmark = pytest.mark.asyncio


async def fixture(db, user, store, monkeypatch):
    monkeypatch.setattr(sv, "get_object_store", lambda: store)
    tour = await _tour(db, user)
    tour.storage_prefix = keys.new_storage_prefix()
    scene = (await db.scalars(select(Scene).where(Scene.tour_id == tour.id))).first()
    key = keys.scene_public_base(tour.storage_prefix, scene.id, "rev") + "/web.jpg"
    scene.image_url = store.public_url(key)
    scene.is_processed = True
    scene.provenance = SceneProvenance.camera_360
    scene.capture_meta = {"verified_capture": True}
    buf = io.BytesIO()
    Image.new("RGB", (4096, 2048)).save(buf, "JPEG", xmp=b"private-device-identifier")
    data = buf.getvalue()
    await store.put_bytes(store.public_bucket, key, data, content_type="image/jpeg")
    scene_id = scene.id
    tour.release_generation = str(uuid4())
    tour.moderation_status = TourModerationStatus.approved
    token = delivery.token_for(scene.image_url)
    source = {"key": key, "private": False, "levels": None}
    tour.reviewed_digest = delivery.fingerprint({token: source})
    proof = {
        "owner_id": user.id,
        "tour_id": tour.id,
        "scene_id": scene.id,
        "generation": tour.release_generation,
        "sha256": hashlib.sha256(data).hexdigest(),
        "captured_at": "2026-01-01T01:02:03Z",
        "latitude": 20.0,
        "longitude": 80.0,
        "heading": 30.0,
        "verified_capture": True,
        "redaction_reviewed": True,
        "ai_edited": False,
    }
    tour.release_manifest = {token: {**source, "street_view_proof": proof}}
    await db.commit()
    headers = {"X-Google-Access-Token": "secret-test-token", "Idempotency-Key": str(uuid4())}
    body = {
        "consent": True,
        "external_publication_acknowledged": True,
        "release_generation": tour.release_generation,
        "scene_id": scene_id,
    }
    return tour, scene, headers, body, f"/api/v1/tours/{tour.id}/street-view"


async def test_street_view_sanitizes_and_replays(
    user_client, test_user, db_session, store, monkeypatch, caplog
):
    tour, scene, headers, body, path = await fixture(db_session, test_user, store, monkeypatch)
    target = sv.BASE + "/media/user/123/photo/456"
    calls = []

    def respond(req):
        assert req.headers["authorization"] == "Bearer secret-test-token"
        calls.append(str(req.url))
        if len(calls) == 1:
            return httpx.Response(200, json={"uploadUrl": target})
        if len(calls) == 2:
            return httpx.Response(200, headers={"X-Goog-Upload-URL": target + "?upload_id=ABC"})
        if len(calls) == 3:
            assert b"private-device-identifier" not in req.content
            assert b'GPano:ProjectionType="equirectangular"' in req.content
            assert not Image.open(io.BytesIO(req.content)).getexif()
            return httpx.Response(200)
        assert json.loads(req.content) == {
            "uploadReference": {"uploadUrl": target},
            "captureTime": "2026-01-01T01:02:03Z",
            "pose": {"latLngPair": {"latitude": 20.0, "longitude": 80.0}},
        }
        return httpx.Response(200, json={"photoId": {"id": "photo-123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(sv, "get_general_client", lambda: client)
        for _ in range(2):
            r = await user_client.post(path, json=body, headers=headers)
            assert r.status_code == 201, r.text
            assert r.json() == {"photo_id": "photo-123"}
        assert len(calls) == 4
        tour.visibility = TourVisibility.unlisted
        await db_session.commit()
        assert (await user_client.post(path, json=body, headers=headers)).status_code == 409
        assert len(calls) == 4 and "secret-test-token" not in caplog.text


async def test_street_view_denies_client_claims_and_stale_inputs(
    user_client, test_user, db_session, store, monkeypatch
):
    tour, scene, headers, body, path = await fixture(db_session, test_user, store, monkeypatch)
    monkeypatch.setattr(sv, "get_general_client", lambda: pytest.fail("provider invoked"))
    assert (await user_client.post(path, json=body)).status_code == 422
    for field in ("consent", "external_publication_acknowledged"):
        assert (
            await user_client.post(path, json={**body, field: False}, headers=headers)
        ).status_code == 403
    for field in ("scene_id", "release_generation"):
        assert (
            await user_client.post(path, json={**body, field: str(uuid4())}, headers=headers)
        ).status_code == 409
    token = delivery.token_for(scene.image_url)
    source = tour.release_manifest[token]
    proof = source["street_view_proof"]
    for patch in (
        {"ai_edited": True},
        {"redaction_reviewed": False},
        {"sha256": "stale"},
        {"owner_id": -1},
        None,
    ):
        tour.release_manifest = {
            token: {**source, "street_view_proof": {**proof, **patch} if patch else None}
        }
        await db_session.commit()
        assert (await user_client.post(path, json=body, headers=headers)).status_code == 409


async def test_street_view_no_redirection_or_ambiguous_retry(
    user_client, test_user, db_session, store, monkeypatch
):
    _, _, headers, body, path = await fixture(db_session, test_user, store, monkeypatch)
    calls = []

    def respond(req):
        calls.append(req.url.host)
        return httpx.Response(
            200, json={"uploadUrl": sv.BASE + ".example/media/user/123/photo/456"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(sv, "get_general_client", lambda: client)
        assert (await user_client.post(path, json=body, headers=headers)).status_code == 503
        assert (await user_client.post(path, json=body, headers=headers)).status_code == 409
        assert calls == ["streetviewpublish.googleapis.com"]


async def test_nonowner_and_telemetry_secrets(
    user_client, test_user_2, db_session, store, monkeypatch
):
    from app.main import _scrub_sentry_credentials, _sentry_before_send

    _, _, headers, body, path = await fixture(db_session, test_user_2, store, monkeypatch)
    monkeypatch.setattr(sv, "get_general_client", lambda: pytest.fail("provider invoked"))
    assert (await user_client.post(path, json=body, headers=headers)).status_code == 404
    secret = headers["X-Google-Access-Token"]
    for send in (_scrub_sentry_credentials, _sentry_before_send):
        event = {
            "request": {
                "url": path,
                "headers": {**headers, "Authorization": secret, "x-API-key": secret},
            },
            "spans": [secret],
            "breadcrumbs": [secret],
            "exception": {"values": [{"stacktrace": {"frames": [{"vars": {"token": secret}}]}}]},
        }
        result = send(event, {})
        assert result is not None and secret not in str(result)
        assert result["request"]["headers"] == {"Idempotency-Key": headers["Idempotency-Key"]}


async def test_operator_review_binds_badge_to_exact_release(
    test_user, db_session, store, monkeypatch
):
    from app.core.exceptions import ConflictException
    from app.schemas.tour import PublicScene

    tour, scene, *_ = await fixture(db_session, test_user, store, monkeypatch)
    token = delivery.token_for(scene.image_url)
    entry = dict(tour.release_manifest[token])
    proof = sv.CaptureProof.model_validate(entry.pop("street_view_proof"))
    tour.release_manifest = {token: entry}
    await db_session.commit()
    await db_session.refresh(scene, ["hotspots"])
    public = PublicScene.model_validate(scene)
    assert not delivery.for_public(tour, public).verified_capture
    with pytest.raises(ConflictException):
        await sv.record_review(db_session, proof.model_copy(update={"sha256": "0" * 64}))
    assert not delivery.for_public(tour, public).verified_capture
    await sv.record_review(db_session, proof)
    view = delivery.for_public(tour, public)
    assert view.verified_capture
    assert (
        "latitude" not in view.model_dump_json()
        and "street_view_proof" not in view.model_dump_json()
    )
    tour.release_generation = str(uuid4())
    assert not delivery.for_public(tour, public).verified_capture


async def test_street_view_can_retry_denied_locked_recheck(
    user_client, test_user, db_session, store, monkeypatch
):
    _, _, headers, body, path = await fixture(db_session, test_user, store, monkeypatch)
    eligible = sv.eligible
    checks = 0
    sends = 0

    async def check(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 2:
            raise sv.denied()
        return await eligible(*args, **kwargs)

    async def send(*args):
        nonlocal sends
        sends += 1
        return sv.StreetViewReceipt(photo_id="approved")

    monkeypatch.setattr(sv, "eligible", check)
    monkeypatch.setattr(sv, "send", send)
    assert (await user_client.post(path, json=body, headers=headers)).status_code == 409
    assert sends == 0
    assert (await user_client.post(path, json=body, headers=headers)).status_code == 201
    assert sends == 1
