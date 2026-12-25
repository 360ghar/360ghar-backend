"""R2 key layout and the lazy per-tour storage prefix."""

from __future__ import annotations

import re
import uuid

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import select

from app.models.enums import TourStatus, TourUploadKind, TourVisibility
from app.models.tours import Tour
from app.services.r2 import keys

HEX24 = re.compile(r"^[0-9a-f]{24}$")
PREFIX = "0123456789abcdef01234567"
UPLOAD_ID = "a" * 32


def test_new_prefix_is_24_lowercase_hex():
    prefixes = {keys.new_storage_prefix() for _ in range(50)}

    assert len(prefixes) == 50
    assert all(HEX24.match(p) for p in prefixes)


@pytest.mark.parametrize(
    ("kind", "ext", "expected"),
    [
        (TourUploadKind.pano_original, "jpg", f"t/{PREFIX}/originals/{UPLOAD_ID}.jpg"),
        (TourUploadKind.video, "mp4", f"t/{PREFIX}/video/{UPLOAD_ID}.mp4"),
        (TourUploadKind.capture_log, "zip", f"t/{PREFIX}/capture/{UPLOAD_ID}.zip"),
        (TourUploadKind.floor_plan, "pdf", f"t/{PREFIX}/plans/{UPLOAD_ID}.pdf"),
        (TourUploadKind.roomplan, "usdz", f"t/{PREFIX}/roomplan/{UPLOAD_ID}.usdz"),
    ],
)
def test_upload_key_layout(kind, ext, expected):
    assert keys.upload_key(PREFIX, kind, UPLOAD_ID, ext) == expected


def test_capture_log_key_is_always_zip():
    assert keys.upload_key(PREFIX, TourUploadKind.capture_log, UPLOAD_ID, "bin").endswith(".zip")


def test_other_keys():
    assert keys.tour_root(PREFIX) == f"t/{PREFIX}/"
    assert keys.job_key(PREFIX, "job-1", "out.ply") == f"t/{PREFIX}/jobs/job-1/out.ply"
    assert keys.scene_public_base(PREFIX, "scene-1", "abcdef012345") == (
        f"t/{PREFIX}/scenes/scene-1/abcdef012345"
    )


@pytest.mark.parametrize("bad", ["", "abc", "0123456789ABCDEF01234567", "../x", PREFIX + "0"])
def test_bad_prefix_is_refused(bad):
    with pytest.raises(ValueError):
        keys.tour_root(bad)


@pytest.mark.parametrize("name", ["", "../x", "a/b", ".hidden"])
def test_bad_names_are_refused(name):
    with pytest.raises(ValueError):
        keys.job_key(PREFIX, "job-1", name)


def test_parse_tour_key():
    assert keys.parse_tour_key(f"t/{PREFIX}/originals/{UPLOAD_ID}.jpg") == (PREFIX, "originals")
    assert keys.parse_tour_key(f"t/{PREFIX}/scenes/s/rev/vr.jpg") == (PREFIX, "scenes")
    assert keys.parse_tour_key("t/short/originals/x.jpg") is None
    assert keys.parse_tour_key(f"x/{PREFIX}/originals/x.jpg") is None
    assert keys.parse_tour_key(f"t/{PREFIX}/") is None


def test_parse_upload_key():
    assert keys.parse_upload_key(f"t/{PREFIX}/video/{UPLOAD_ID}.mov") == (
        PREFIX,
        TourUploadKind.video,
    )
    # Not an upload folder, a bad upload id, a path step, or a nested path.
    assert keys.parse_upload_key(f"t/{PREFIX}/scenes/{UPLOAD_ID}.jpg") is None
    assert keys.parse_upload_key(f"t/{PREFIX}/originals/xyz.jpg") is None
    assert keys.parse_upload_key(f"t/{PREFIX}/originals/../{UPLOAD_ID}.jpg") is None
    assert keys.parse_upload_key(f"t/{PREFIX}/originals/a/{UPLOAD_ID}.jpg") is None
    # A capture log is always a zip (upload_key forces the extension).
    assert keys.parse_upload_key(f"t/{PREFIX}/capture/{UPLOAD_ID}.zip") == (
        PREFIX,
        TourUploadKind.capture_log,
    )
    assert keys.parse_upload_key(f"t/{PREFIX}/capture/{UPLOAD_ID}.jpg") is None


async def _tour(db_session, owner) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Prefix Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    db_session.add(tour)
    await db_session.flush()
    return tour


@pytest.mark.asyncio
async def test_prefix_is_24_hex_and_set_once(db_session, test_user):
    tour = await _tour(db_session, test_user)
    assert tour.storage_prefix is None

    first = await keys.ensure_tour_storage_prefix(db_session, tour)
    second = await keys.ensure_tour_storage_prefix(db_session, tour)

    assert HEX24.match(first)
    assert second == first
    assert tour.storage_prefix == first
    stored = (
        await db_session.execute(select(Tour.storage_prefix).where(Tour.id == tour.id))
    ).scalar_one()
    assert stored == first


@pytest.mark.asyncio
async def test_prefix_is_not_replaced_when_another_writer_set_it(db_session, test_user):
    """A stale ORM object (prefix None) gets the stored prefix, not a new one."""
    tour = await _tour(db_session, test_user)
    tour_id = tour.id
    await db_session.execute(
        Tour.__table__.update().where(Tour.id == tour_id).values(storage_prefix=PREFIX)
    )

    assert tour.storage_prefix is None  # the object does not know
    assert await keys.ensure_tour_storage_prefix(db_session, tour) == PREFIX


@given(
    prefix=st.from_regex(r"[0-9a-f]{24}", fullmatch=True),
    kind=st.sampled_from(TourUploadKind),
    upload_id=st.from_regex(r"[0-9a-f]{32}", fullmatch=True),
    ext=st.sampled_from(["jpg", "png", "zip", "mp4", "spz"]),
)
def test_an_upload_key_reads_back_as_its_tour_and_kind(prefix, kind, upload_id, ext) -> None:
    assert keys.parse_upload_key(keys.upload_key(prefix, kind, upload_id, ext)) == (prefix, kind)
