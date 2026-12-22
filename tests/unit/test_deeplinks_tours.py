"""Tours-app deep link: the "Create 360 tour" link (tours v2, WS7).

Contract (tours v2 brief, "Fixed contracts"):

* universal link ``https://api.360ghar.com/tours/create/{propertyId}``, with
  ``new`` when there is no property;
* custom-scheme fallback ``tours360://create/{propertyId}``;
* iOS bundle id and Android package come from settings, with
  ``app.agentpilot.tours360`` as the default;
* store page URLs are settings, empty by default; the fallback page has no
  store button when both are empty.

The bundle id, package, store URLs and web link template are read when the
registry module is imported. Tests that need other values call
``build_tours_app`` with a settings copy. Only the fingerprints are read at
call time, so those tests monkeypatch ``settings``.

These tests use no database (same approach as ``tests/unit/test_deeplinks.py``).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, settings
from app.factory import create_app
from app.services.deeplinks import (
    APP_REGISTRY,
    build_apple_app_site_association,
    build_assetlinks,
    get_app,
    get_app_for_path,
    render_fallback_page,
)
from app.services.deeplinks.registry import build_tours_app

TEAM_ID = "ABCDE12345"
TOURS_ID = "app.agentpilot.tours360"
WEB_TEMPLATE = "https://tours.360ghar.com/tours/create?property_id={id}"


@pytest.fixture(autouse=True)
def _seed_deeplink_settings(monkeypatch):
    monkeypatch.setattr(settings, "DEEPLINK_APPLE_TEAM_ID", TEAM_ID)
    monkeypatch.setattr(settings, "DEEPLINK_FAIL_ON_PLACEHOLDER", False)


@pytest.fixture(scope="module")
def test_client():
    # Not entered as a context manager, so the app lifespan does not run.
    return TestClient(create_app(testing=True))


def _tours_with(**overrides: str):
    return build_tours_app(settings.model_copy(update=overrides))


# ---------------------------------------------------------------------------
# Registry entry
# ---------------------------------------------------------------------------


def test_tours_setting_defaults():
    fields = Settings.model_fields
    assert fields["DEEPLINK_TOURS_IOS_BUNDLE_ID"].default == TOURS_ID
    assert fields["DEEPLINK_TOURS_ANDROID_PACKAGE"].default == TOURS_ID
    assert fields["DEEPLINK_TOURS_ANDROID_SHA256"].default == ""
    assert fields["DEEPLINK_TOURS_APP_STORE_URL"].default == ""
    assert fields["DEEPLINK_TOURS_PLAY_STORE_URL"].default == ""
    assert fields["DEEPLINK_TOURS_WEB_LINK_TEMPLATE"].default == WEB_TEMPLATE


def test_tours_app_defaults():
    tours = get_app("tours")
    assert tours is not None
    assert tours.name == "360 Tours"
    assert tours.ios_bundle_id == TOURS_ID
    assert tours.android_packages == (TOURS_ID,)
    assert tours.custom_scheme == "tours360"
    assert tours.path_prefix == "tours"
    assert [e.entity for e in tours.entities] == ["create"]
    assert tours.entities[0].public is True
    assert tours.use_webcredentials is False
    assert tours.fingerprint_setting == "DEEPLINK_TOURS_ANDROID_SHA256"
    assert tours.play_store_url == ""
    assert tours.app_store_url == ""
    assert tours.web_link_template == WEB_TEMPLATE


def test_tours_app_reads_settings():
    tours = _tours_with(
        DEEPLINK_TOURS_IOS_BUNDLE_ID="x.y",
        DEEPLINK_TOURS_ANDROID_PACKAGE="x.y.android",
        DEEPLINK_TOURS_APP_STORE_URL="https://apps.apple.com/app/id1",
        DEEPLINK_TOURS_PLAY_STORE_URL="https://play.google.com/store/apps/details?id=x.y",
        DEEPLINK_TOURS_WEB_LINK_TEMPLATE="https://example.test/new?p={id}",
    )
    assert tours.ios_bundle_id == "x.y"
    assert tours.android_packages == ("x.y.android",)
    assert tours.app_store_url == "https://apps.apple.com/app/id1"
    assert tours.play_store_url == "https://play.google.com/store/apps/details?id=x.y"
    assert tours.web_link_template == "https://example.test/new?p={id}"
    # The contract values do not come from settings.
    assert tours.key == "tours"
    assert tours.custom_scheme == "tours360"
    assert tours.path_prefix == "tours"


def test_tours_app_empty_ids_use_the_defaults():
    """An empty or blank id setting must not emit ``TEAMID.`` or an empty package."""
    tours = _tours_with(DEEPLINK_TOURS_IOS_BUNDLE_ID="  ", DEEPLINK_TOURS_ANDROID_PACKAGE="")
    assert tours.ios_bundle_id == TOURS_ID
    assert tours.android_packages == (TOURS_ID,)


def test_other_app_ids_do_not_change():
    ids = {a.key: (a.ios_bundle_id, a.android_packages) for a in APP_REGISTRY}
    assert ids == {
        "ghar": ("com.the360ghar.ghar360", ("com.the360ghar.ghar360",)),
        "estate": ("com.the360ghar.estateApp", ("com.the360ghar.estate_app",)),
        "flatmates": (
            "com.the360ghar.flatmates360",
            ("com.the360ghar.flatmates360", "com.the360ghar.flatmates"),
        ),
        "stays": ("com.the360ghar.stays_app", ("com.the360ghar.stays_app",)),
        "tours": (TOURS_ID, (TOURS_ID,)),
    }


@pytest.mark.parametrize("identifier", ["new", "42"])
def test_tours_create_path_resolves(identifier):
    resolved = get_app_for_path(f"/tours/create/{identifier}")
    assert resolved is not None
    app, entity, got = resolved
    assert (app.key, entity, got) == ("tours", "create", identifier)
    assert app.https_path(entity, got) == f"/tours/create/{identifier}"


def test_tours_unknown_entity_or_missing_id_does_not_resolve():
    assert get_app_for_path("/tours/view/42") is None
    assert get_app_for_path("/tours/create/") is None
    assert get_app_for_path("/tours/create") is None
    assert get_app_for_path("/tours") is None


def test_tours_scheme_url():
    tours = get_app("tours")
    assert tours is not None
    assert tours.scheme_url("create", "42") == "tours360://create/42"
    assert tours.scheme_url("create", "new") == "tours360://create/new"


# ---------------------------------------------------------------------------
# Verification files
# ---------------------------------------------------------------------------


def test_aasa_has_tours_create_glob():
    aasa = build_apple_app_site_association()
    details = {d["appID"]: d["paths"] for d in aasa["applinks"]["details"]}
    assert details[f"{TEAM_ID}.{TOURS_ID}"] == ["/tours/create/*"]
    # No webcredentials for the tours app.
    assert f"{TEAM_ID}.{TOURS_ID}" not in aasa["webcredentials"]["apps"]


def _tours_statement(statements):
    found = [s for s in statements if s["target"]["package_name"] == TOURS_ID]
    assert len(found) == 1
    return found[0]


def test_assetlinks_has_tours_package(monkeypatch):
    monkeypatch.setattr(settings, "DEEPLINK_TOURS_ANDROID_SHA256", "")
    stmt = _tours_statement(build_assetlinks())
    assert stmt["relation"] == ["delegate_permission/common.handle_all_urls"]
    assert stmt["target"]["namespace"] == "android_app"
    assert stmt["target"]["sha256_cert_fingerprints"] == []


def test_assetlinks_tours_reads_fingerprints_at_call_time(monkeypatch):
    fp_a = "AA:BB:CC:DD"
    fp_b = "11:22:33:44"
    monkeypatch.setattr(settings, "DEEPLINK_TOURS_ANDROID_SHA256", f" {fp_a} , {fp_b} ")
    stmt = _tours_statement(build_assetlinks())
    assert stmt["target"]["sha256_cert_fingerprints"] == [fp_a, fp_b]


def test_wellknown_aasa_lists_five_apps(test_client):
    resp = test_client.get("/.well-known/apple-app-site-association")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["applinks"]["details"]) == 5
    app_ids = {d["appID"] for d in data["applinks"]["details"]}
    assert f"{TEAM_ID}.{TOURS_ID}" in app_ids


def test_wellknown_assetlinks_lists_tours(test_client):
    resp = test_client.get("/.well-known/assetlinks.json")
    assert resp.status_code == 200
    packages = [s["target"]["package_name"] for s in resp.json()]
    assert packages.count(TOURS_ID) == 1


# ---------------------------------------------------------------------------
# Fallback page
# ---------------------------------------------------------------------------


def test_fallback_page_tours_hides_store_button_and_uses_web_template():
    tours = get_app("tours")
    assert tours is not None
    page = render_fallback_page(tours, "create", "42")
    assert "360 Tours" in page
    assert "tours360://create/42" in page
    assert "https://tours.360ghar.com/tours/create?property_id=42" in page
    # No store URL: no "Get the App" button.
    assert 'id="storeLink"' not in page
    assert "Get the App" not in page
    # The script must not set a property on a missing element: without the
    # button, an unguarded ``getElementById("storeLink").href`` throws before
    # the custom-scheme launch runs.
    assert 'document.getElementById("storeLink").href' not in page
    assert "if (storeLink)" in page
    # The web link is still there.
    assert 'id="webLink"' in page


def test_fallback_page_tours_new_uses_web_template():
    page = render_fallback_page(get_app("tours"), "create", "new")
    assert "tours360://create/new" in page
    assert "https://tours.360ghar.com/tours/create?property_id=new" in page


def test_fallback_page_tours_percent_encodes_the_id_in_the_web_link():
    page = render_fallback_page(get_app("tours"), "create", 'a b&c"<x>')
    assert "property_id=a%20b%26c%22%3Cx%3E" in page
    assert '<x>"' not in page
    assert "property_id=a b" not in page


def test_fallback_page_tours_template_with_other_braces_does_not_fail():
    tours = _tours_with(DEEPLINK_TOURS_WEB_LINK_TEMPLATE="https://example.test/{x}/c?id={id}")
    page = render_fallback_page(tours, "create", "7")
    assert "https://example.test/{x}/c?id=7" in page


def test_fallback_page_tours_without_template_uses_canonical_path():
    tours = _tours_with(DEEPLINK_TOURS_WEB_LINK_TEMPLATE="")
    page = render_fallback_page(tours, "create", "42")
    assert f"https://{settings.DEEPLINK_DOMAIN.strip().rstrip('/')}/tours/create/42" in page


def test_fallback_page_tours_shows_store_button_when_a_store_url_is_set():
    play = "https://play.google.com/store/apps/details?id=app.agentpilot.tours360"
    tours = _tours_with(DEEPLINK_TOURS_PLAY_STORE_URL=play)
    page = render_fallback_page(tours, "create", "42")
    assert 'id="storeLink"' in page
    assert "Get the App" in page
    assert play in page


def test_fallback_page_existing_apps_keep_the_store_button():
    for key in ("ghar", "estate", "flatmates", "stays"):
        app = get_app(key)
        assert app is not None
        entity = app.entities[0].entity
        page = render_fallback_page(app, entity, "1")
        assert 'id="storeLink"' in page, key
        assert app.play_store_url in page, key


@pytest.mark.parametrize("identifier", ["new", "42"])
def test_fallback_route_tours_create(test_client, identifier):
    resp = test_client.get(f"/tours/create/{identifier}")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "360 Tours" in resp.text
    assert f"tours360://create/{identifier}" in resp.text


def test_fallback_route_tours_unknown_entity_and_empty_id_404(test_client):
    assert test_client.get("/tours/view/42").status_code == 404
    assert test_client.get("/tours/create/").status_code == 404


def test_fallback_route_is_not_in_openapi():
    schema_paths = create_app(testing=True).openapi().get("paths", {})
    assert not any(p.startswith("/tours/") for p in schema_paths)
