"""API tests for the tours admin API (tours v2, Task 8): /api/v1/admin/tours.

Jobs with filters and timing, entitlements (tier and grant), manual credit
adjustments, and the moderation queue. Every route needs the admin role.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    TourModerationStatus,
    TourStatus,
    TourTier,
    TourVisibility,
)
from app.models.tours import AIJob, Tour
from app.services.tour_credits import tier_default_grant

pytestmark = pytest.mark.asyncio

_T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)


def _job(user_id: int, **fields) -> AIJob:
    values = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "job_type": AIJobType.analyze_scene.value,
        "status": AIJobStatus.pending.value,
        "queue": AIJobQueue.cpu,
        "payload": {},
        "progress": 0,
    }
    values.update(fields)
    return AIJob(**values)


async def _jobs(db_session, test_user, test_user_2) -> dict[str, str]:
    tour_a, tour_b = str(uuid.uuid4()), str(uuid.uuid4())
    done = _job(
        test_user.id,
        tour_id=tour_a,
        status=AIJobStatus.completed.value,
        progress=100,
        attempts=1,
        cost_credits=1,
        created_at=_T0,
        started_at=_T0 + timedelta(seconds=5),
        completed_at=_T0 + timedelta(seconds=65),
    )
    gpu = _job(
        test_user.id,
        tour_id=tour_a,
        job_type=AIJobType.video_to_world.value,
        status=AIJobStatus.failed.value,
        queue=AIJobQueue.gpu,
        attempts=2,
        max_attempts=2,
        cost_credits=100,
        external_id="fc-123",
        gpu_seconds=12.5,
        gpu_cost_usd=Decimal("0.0123"),
        error_message="not_implemented: video_to_world",
        created_at=_T0 + timedelta(seconds=10),
        started_at=_T0 + timedelta(seconds=40),
        completed_at=_T0 + timedelta(seconds=100),
    )
    waiting = _job(
        test_user_2.id,
        tour_id=tour_b,
        job_type=AIJobType.generate_tour.value,
        created_at=_T0 + timedelta(seconds=20),
    )
    db_session.add_all([done, gpu, waiting])
    await db_session.commit()
    return {"done": done.id, "gpu": gpu.id, "waiting": waiting.id, "tour_a": tour_a}


async def test_admin_jobs_filters_and_timing(admin_client, db_session, test_user, test_user_2):
    ids = await _jobs(db_session, test_user, test_user_2)
    url = "/api/v1/admin/tours/jobs"

    every = await admin_client.get(url, params={"include_total": True})
    assert every.status_code == 200, every.text
    assert [j["id"] for j in every.json()["items"]] == [ids["waiting"], ids["gpu"], ids["done"]]
    assert every.json()["total"] == 3

    by_id = {j["id"]: j for j in every.json()["items"]}
    done = by_id[ids["done"]]
    assert done["queue_wait_s"] == 5.0
    assert done["run_s"] == 60.0
    assert done["job_type"] == "analyze_scene"
    assert done["attempts"] == 1 and done["cost_credits"] == 1
    gpu = by_id[ids["gpu"]]
    assert gpu["queue_wait_s"] == 30.0 and gpu["run_s"] == 60.0
    assert gpu["queue"] == "gpu"
    assert gpu["gpu_seconds"] == 12.5
    assert gpu["gpu_cost_usd"] == pytest.approx(0.0123)
    assert gpu["external_id"] == "fc-123"
    assert gpu["error_message"] == "not_implemented: video_to_world"
    assert gpu["max_attempts"] == 2
    waiting = by_id[ids["waiting"]]
    assert waiting["queue_wait_s"] is None and waiting["run_s"] is None
    assert waiting["user_id"] == test_user_2.id

    cases = [
        ({"status": "completed"}, [ids["done"]]),
        ({"job_type": "video_to_world"}, [ids["gpu"]]),
        ({"user_id": test_user_2.id}, [ids["waiting"]]),
        ({"queue": "gpu"}, [ids["gpu"]]),
        ({"tour_id": ids["tour_a"]}, [ids["gpu"], ids["done"]]),
        ({"queue": "cpu", "user_id": test_user.id}, [ids["done"]]),
    ]
    for params, expected in cases:
        response = await admin_client.get(url, params=params)
        assert response.status_code == 200, (params, response.text)
        assert [j["id"] for j in response.json()["items"]] == expected, params

    assert (await admin_client.get(url, params={"job_type": "nope"})).status_code == 422
    assert (await admin_client.get(url, params={"status": "nope"})).status_code == 422


async def test_admin_jobs_cursor_is_bound_to_filters(
    admin_client, db_session, test_user, test_user_2
):
    ids = await _jobs(db_session, test_user, test_user_2)
    url = "/api/v1/admin/tours/jobs"

    first = await admin_client.get(url, params={"limit": 1, "user_id": test_user.id})
    assert first.status_code == 200, first.text
    assert [j["id"] for j in first.json()["items"]] == [ids["gpu"]]
    cursor = first.json()["next_cursor"]
    second = await admin_client.get(
        url, params={"limit": 1, "user_id": test_user.id, "cursor": cursor}
    )
    assert [j["id"] for j in second.json()["items"]] == [ids["done"]]
    assert second.json()["has_more"] is False

    other = await admin_client.get(url, params={"limit": 1, "cursor": cursor})
    assert other.status_code == 422, other.text
    assert other.json()["error"]["code"] == "INVALID_CURSOR"


async def test_admin_job_detail(admin_client, db_session, test_user, test_user_2):
    ids = await _jobs(db_session, test_user, test_user_2)

    response = await admin_client.get(f"/api/v1/admin/tours/jobs/{ids['gpu']}")
    assert response.status_code == 200, response.text
    assert response.json()["id"] == ids["gpu"]
    assert response.json()["run_s"] == 60.0

    missing = await admin_client.get(f"/api/v1/admin/tours/jobs/{uuid.uuid4()}")
    assert missing.status_code == 404, missing.text


async def test_admin_grant_and_adjust(admin_client, db_session, test_user, test_admin_user):
    user_id, admin_id = test_user.id, test_admin_user.id
    await db_session.commit()
    base = f"/api/v1/admin/tours/entitlements/{user_id}"

    before = await admin_client.get(base)
    assert before.status_code == 200, before.text
    free_grant = tier_default_grant(TourTier.free)
    assert before.json()["user_id"] == user_id
    assert before.json()["tier"] == "free"
    assert before.json()["monthly_grant"] == free_grant
    assert before.json()["balance"] == free_grant
    assert before.json()["granted_by"] is None
    assert "analyze_scene" in before.json()["costs"]

    granted = await admin_client.put(base, json={"tier": "agent", "monthly_grant": 500})
    assert granted.status_code == 200, granted.text
    assert granted.json() == {
        **granted.json(),
        "user_id": user_id,
        "tier": "agent",
        "monthly_grant": 500,
        "granted_by": admin_id,
    }

    after = await admin_client.get(base)
    assert after.json()["tier"] == "agent"
    assert after.json()["monthly_grant"] == 500
    assert after.json()["granted_by"] == admin_id
    # This month's grant row exists, so the new grant applies from next month.
    assert after.json()["balance"] == free_grant

    adjusted = await admin_client.post(
        f"/api/v1/admin/tours/credits/{user_id}/adjust",
        json={"delta": 50, "note": "Launch week bonus"},
    )
    assert adjusted.status_code == 201, adjusted.text
    entry = adjusted.json()
    assert entry["delta"] == 50
    assert entry["reason"] == "adjust"
    assert entry["note"] == "Launch week bonus"
    assert entry["created_by"] == admin_id
    assert entry["user_id"] == user_id

    summary = await admin_client.get(base)
    assert summary.json()["balance"] == free_grant + 50
    assert summary.json()["adjusted"] == 50

    default_grant = await admin_client.put(base, json={"tier": "builder", "monthly_grant": None})
    assert default_grant.status_code == 200, default_grant.text
    assert default_grant.json()["monthly_grant"] is None


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("entitlements", {"tier": "agent", "monthly_grant": -1}),
        ("entitlements", {"tier": "gold"}),
        ("adjust", {"delta": 0, "note": "zero change"}),
        ("adjust", {"delta": 100001, "note": "too large"}),
        ("adjust", {"delta": -100001, "note": "too small"}),
        ("adjust", {"delta": 5, "note": "ab"}),
        ("adjust", {"delta": 5, "note": "x" * 501}),
        ("adjust", {"delta": 5}),
    ],
)
async def test_admin_credit_bodies_are_validated(admin_client, db_session, test_user, path, body):
    user_id = test_user.id
    url = (
        f"/api/v1/admin/tours/entitlements/{user_id}"
        if path == "entitlements"
        else f"/api/v1/admin/tours/credits/{user_id}/adjust"
    )
    send = admin_client.put if path == "entitlements" else admin_client.post

    response = await send(url, json=body)

    assert response.status_code == 422, response.text


async def test_admin_credit_routes_404_for_unknown_user(admin_client):
    missing = 987654321
    assert (
        await admin_client.get(f"/api/v1/admin/tours/entitlements/{missing}")
    ).status_code == 404
    assert (
        await admin_client.put(
            f"/api/v1/admin/tours/entitlements/{missing}", json={"tier": "agent"}
        )
    ).status_code == 404
    assert (
        await admin_client.post(
            f"/api/v1/admin/tours/credits/{missing}/adjust", json={"delta": 5, "note": "hello"}
        )
    ).status_code == 404


# P0 carry-over: ai_jobs.user_id and tour_entitlements.user_id are INTEGER. A larger
# user_id gave 500 (DataError). Each route now bounds user_id to 1..PG_INT4_MAX.
_OUT_OF_RANGE_CALLS = [
    ("get", "/api/v1/admin/tours/jobs", {"params": {"user_id": 9876543210}}),
    ("get", "/api/v1/admin/tours/entitlements/9876543210", {}),
    ("put", "/api/v1/admin/tours/entitlements/9876543210", {"json": {"tier": "agent"}}),
    (
        "post",
        "/api/v1/admin/tours/credits/9876543210/adjust",
        {"json": {"delta": 5, "note": "valid note"}},
    ),
]


@pytest.mark.parametrize(("method", "url", "kwargs"), _OUT_OF_RANGE_CALLS)
async def test_out_of_range_user_id_is_422(admin_client, method, url, kwargs):
    response = await getattr(admin_client, method)(url, **kwargs)

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert "user_id" in response.text


async def test_user_id_bounds_are_the_int4_range(admin_client):
    top = 2147483647
    assert (
        await admin_client.get("/api/v1/admin/tours/jobs", params={"user_id": top})
    ).status_code == 200
    assert (await admin_client.get(f"/api/v1/admin/tours/entitlements/{top}")).status_code == 404
    for user_id in (top + 1, 0, -1):
        jobs = await admin_client.get("/api/v1/admin/tours/jobs", params={"user_id": user_id})
        assert jobs.status_code == 422, (user_id, jobs.text)
        assert jobs.json()["error"]["code"] == "VALIDATION_ERROR"
        for method, url, kwargs in (
            ("get", f"/api/v1/admin/tours/entitlements/{user_id}", {}),
            ("put", f"/api/v1/admin/tours/entitlements/{user_id}", {"json": {"tier": "agent"}}),
            (
                "post",
                f"/api/v1/admin/tours/credits/{user_id}/adjust",
                {"json": {"delta": 5, "note": "valid note"}},
            ),
        ):
            response = await getattr(admin_client, method)(url, **kwargs)
            assert response.status_code == 422, (url, response.text)
            assert response.json()["error"]["code"] == "VALIDATION_ERROR"


async def _tour(db_session, owner, moderation: TourModerationStatus, **fields) -> str:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title=fields.pop("title", "Moderated tour"),
        status=TourStatus.published,
        is_public=True,
        visibility=TourVisibility.public,
        moderation_status=moderation,
        **fields,
    )
    db_session.add(tour)
    await db_session.commit()
    return tour.id


async def test_admin_moderation_queue_and_actions(
    admin_client, db_session, test_user, test_admin_user
):
    admin_id = test_admin_user.id
    old = await _tour(
        db_session,
        test_user,
        TourModerationStatus.flagged,
        moderated_at=_T0,
        moderation_note="Reported twice",
        title="Old flag",
    )
    new = await _tour(
        db_session,
        test_user,
        TourModerationStatus.flagged,
        moderated_at=_T0 + timedelta(hours=1),
        moderation_note="Reported",
        title="New flag",
    )
    clean = await _tour(db_session, test_user, TourModerationStatus.none)
    deleted = await _tour(
        db_session,
        test_user,
        TourModerationStatus.flagged,
        moderated_at=_T0,
        deleted_at=_T0,
    )

    queue = await admin_client.get("/api/v1/admin/tours/moderation")
    assert queue.status_code == 200, queue.text
    items = queue.json()["items"]
    assert [item["tour_id"] for item in items] == [old, new]
    assert items[0]["title"] == "Old flag"
    assert items[0]["user_id"] == test_user.id
    assert items[0]["moderation_status"] == "flagged"
    assert items[0]["moderation_note"] == "Reported twice"
    assert items[0]["status"] == "published"
    assert items[0]["visibility"] == "public"
    assert deleted not in {item["tour_id"] for item in items}

    no_note = await admin_client.post(
        f"/api/v1/admin/tours/{new}/moderation", json={"action": "reject"}
    )
    assert no_note.status_code == 422, no_note.text
    blank = await admin_client.post(
        f"/api/v1/admin/tours/{new}/moderation", json={"action": "flag", "note": "   "}
    )
    assert blank.status_code == 422, blank.text

    rejected = await admin_client.post(
        f"/api/v1/admin/tours/{new}/moderation",
        json={"action": "reject", "note": "Shows a private address"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["tour_id"] == new
    assert rejected.json()["moderation_status"] == "rejected"
    assert rejected.json()["moderation_note"] == "Shows a private address"
    assert rejected.json()["moderated_by"] == admin_id
    assert rejected.json()["moderated_at"] is not None

    approved = await admin_client.post(
        f"/api/v1/admin/tours/{old}/moderation", json={"action": "approve"}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["moderation_status"] == "approved"
    assert approved.json()["moderation_note"] is None

    flagged = await admin_client.post(
        f"/api/v1/admin/tours/{clean}/moderation", json={"action": "flag", "note": "Check it"}
    )
    assert flagged.status_code == 200, flagged.text
    assert flagged.json()["moderation_status"] == "flagged"

    queue = await admin_client.get("/api/v1/admin/tours/moderation")
    assert [item["tour_id"] for item in queue.json()["items"]] == [clean]
    rejected_list = await admin_client.get(
        "/api/v1/admin/tours/moderation", params={"status": "rejected"}
    )
    assert [item["tour_id"] for item in rejected_list.json()["items"]] == [new]

    stored = (
        await db_session.execute(
            select(Tour.moderation_status, Tour.moderated_by).where(Tour.id == new)
        )
    ).one()
    assert tuple(stored) == (TourModerationStatus.rejected, admin_id)

    for tour_id in (deleted, str(uuid.uuid4())):
        gone = await admin_client.post(
            f"/api/v1/admin/tours/{tour_id}/moderation", json={"action": "approve"}
        )
        assert gone.status_code == 404, gone.text


async def test_admin_moderation_queue_pages_with_cursor(admin_client, db_session, test_user):
    # A tour without moderated_at sorts by created_at (now): after _T0, before tomorrow.
    first = await _tour(db_session, test_user, TourModerationStatus.flagged, moderated_at=_T0)
    second = await _tour(
        db_session,
        test_user,
        TourModerationStatus.flagged,
        moderated_at=_T0 + timedelta(minutes=5),
    )
    third = await _tour(db_session, test_user, TourModerationStatus.flagged)
    fourth = await _tour(
        db_session,
        test_user,
        TourModerationStatus.flagged,
        moderated_at=datetime.now(UTC) + timedelta(days=1),
    )
    url = "/api/v1/admin/tours/moderation"

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, object] = {"limit": 1, "include_total": "true"}
        if cursor is not None:
            params["cursor"] = cursor
        page = await admin_client.get(url, params=params)
        assert page.status_code == 200, page.text
        body = page.json()
        assert body["total"] == 4
        seen.extend(item["tour_id"] for item in body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert seen == [first, second, third, fourth]

    page = await admin_client.get(url, params={"limit": 1})
    other_filter = await admin_client.get(
        url, params={"limit": 1, "status": "rejected", "cursor": page.json()["next_cursor"]}
    )
    assert other_filter.status_code == 422, other_filter.text
    assert other_filter.json()["error"]["code"] == "INVALID_CURSOR"


async def test_moderation_reject_requires_note(admin_client, db_session, test_user):
    tour_id = await _tour(db_session, test_user, TourModerationStatus.flagged)

    for body in ({"action": "reject"}, {"action": "reject", "note": None}):
        response = await admin_client.post(f"/api/v1/admin/tours/{tour_id}/moderation", json=body)
        assert response.status_code == 422, response.text


async def test_admin_requires_admin(user_client, db_session, test_user):
    tour_id = await _tour(db_session, test_user, TourModerationStatus.flagged)
    user_id = test_user.id
    calls = [
        ("get", "/api/v1/admin/tours/jobs", None),
        ("get", f"/api/v1/admin/tours/jobs/{uuid.uuid4()}", None),
        ("get", f"/api/v1/admin/tours/entitlements/{user_id}", None),
        ("put", f"/api/v1/admin/tours/entitlements/{user_id}", {"tier": "team"}),
        (
            "post",
            f"/api/v1/admin/tours/credits/{user_id}/adjust",
            {"delta": 9, "note": "valid note"},
        ),
        ("get", "/api/v1/admin/tours/moderation", None),
        ("post", f"/api/v1/admin/tours/{tour_id}/moderation", {"action": "approve"}),
    ]
    for method, url, body in calls:
        kwargs = {"json": body} if body is not None else {}
        response = await getattr(user_client, method)(url, **kwargs)
        assert response.status_code == 403, (url, response.text)
        assert response.json()["error"]["code"] == "ADMIN_REQUIRED"
