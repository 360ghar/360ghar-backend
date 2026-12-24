"""Stored first-party URLs are untrusted inputs, including browser host aliases."""

import pytest

from app.services.tour.publication import EMBED, public_gallery_url


@pytest.mark.parametrize(
    "raw",
    [
        "https://tours.360ghar.com/embed/unlisted",
        "https://TOURS.360ghar.com./embed/unlisted",
        "https://tours.360ghar.com:9000/view/unlisted",
        "https://external.invalid@tours.360ghar.com/embed/unlisted",
        "https://%74ours.360ghar.com/embed/unlisted",
        "https://tours。360ghar.com/embed/unlisted",
        " https://tours.360ghar.com/embed/private?q=secret#invite ",
        "https://tours.360ghar.com\\@example.org/embed/unlisted",
        "https://tours.360ghar.com:65536/embed/unlisted",
        "https://[tours.360ghar.com/embed/unlisted",
        "https://tours.360ghar.com@other.invalid/embed/unlisted",
        "http://tours.360ghar.com/embed/unlisted",
        "https://api.360ghar.com/v/secret?redirect=private",
        "https://API.360ghar.com.:443/share/tours/unlisted",
        "https://api.360ghar.com/%76%2Fsecret",
        "https://api.360ghar.com/a/../share/tours/unlisted",
        "https:missing-slashes.example/view",
        "https:///malformed.example/view",
        "https://example.org/a\\b",
        "https://example.org/space here",
        "javascript:alert(1)",
        "//tours.360ghar.com/embed/unlisted",
    ],
)
def test_untrusted_url_cannot_reveal_an_ineligible_tour(raw):
    assert public_gallery_url(raw, None) is None
    assert public_gallery_url(raw, "bad/id") is None
    assert public_gallery_url(raw, "live_1") == EMBED + "live_1"


def test_linked_only_and_external_precedence():
    assert public_gallery_url("HTTPS://Example.org/Path?Q=AB#C", "linked") == (
        "https://Example.org/Path?Q=AB#C"
    )
    assert public_gallery_url(None, "linked") is None
    assert public_gallery_url("", "linked") is None
    for url in (
        "https://example.org/view?theme=light#360",
        "https://example.org/share/tours/external",
        "https://api.360ghar.com/share/property/1",
        "https://api.360ghar.com/vr/123",
        "https://tours.360ghar.com.example.org:9443/embed/external",
    ):
        assert public_gallery_url(url, None) == url
        assert public_gallery_url(url, "linked") == url


def test_gallery_release_requirements(monkeypatch):
    from sqlalchemy.dialects import postgresql

    from app.config import settings
    from app.models.tours import Tour
    from app.services.tour.publication import gallery_release_clause

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    tour = Tour()
    assert not tour.media_release_ready
    tour.release_generation = "release"
    assert not tour.media_release_ready
    tour.release_manifest = {}
    assert not tour.media_release_ready
    from app.services.tour.delivery import token_for

    token = token_for("https://media.example.org/scene.jpg")
    tour.release_manifest = {token: {"key": "scene.jpg", "private": True, "levels": None}}
    assert tour.media_release_ready
    sql = str(gallery_release_clause().compile(dialect=postgresql.dialect()))
    assert "jsonb_typeof" in sql and "release_generation" in sql
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", False)
    assert not tour.media_release_ready
    assert str(gallery_release_clause()) == "false"
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    assert not tour.media_release_ready
    tour.release_manifest = None
    tour.generated_media = {"scene": "derived"}
    assert not tour.media_release_ready
    tour.generated_media = {}
    assert tour.media_release_ready
    sql = str(gallery_release_clause().compile(dialect=postgresql.dialect()))
    assert "generated_media" in sql and "release_manifest" in sql


@pytest.mark.asyncio
async def test_gallery_preserves_preference_during_origin_outage(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.config import settings
    from app.models.enums import TourStatus, TourVisibility
    from app.models.tours import Tour
    from app.services.tour import publication

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", False)
    tour = Tour(
        id="featured",
        property_id=1,
        user_id=2,
        status=TourStatus.published,
        visibility=TourVisibility.public,
        release_generation="release",
        release_manifest={"1234567890abcdef1234567890abcdef": {"key": "scene.jpg", "private": True}},
    )
    prop = SimpleNamespace(owner_id=2, virtual_tour_url=EMBED + tour.id)
    monkeypatch.setattr(publication, "locked_properties", AsyncMock(return_value={1: prop}))
    monkeypatch.setattr(publication, "winner", AsyncMock(return_value=None))
    db = AsyncMock()
    await publication.sync_gallery(db, tour)
    assert prop.virtual_tour_url == EMBED + tour.id
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    assert tour.media_release_ready
    await publication.sync_gallery(db, tour)
    assert prop.virtual_tour_url == EMBED + tour.id
    tour.visibility = TourVisibility.private
    await publication.sync_gallery(db, tour)
    assert prop.virtual_tour_url is None
