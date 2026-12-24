"""Customer-host shell with simulated DNS, certificate provider, and trusted edge."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import dns.asyncresolver
import httpx
import pytest
from sqlalchemy import update

from app.config import settings
from app.core import http
from app.models.enums import TourVisibility
from app.models.tours import CustomDomain, Tour
from app.services import custom_domain as domains
from app.services.tour import hosted
from tests.api.test_tour_property_link import _tour

pytestmark = pytest.mark.asyncio
HOST = "tour.example.org"
TOKEN = "360ghar-verify-" + "f" * 32
SECRET = "offline-edge-secret-" + "g" * 32
HEADERS = {"X-Tour-Host-Secret": SECRET}


@pytest.fixture
async def provider(monkeypatch):
    monkeypatch.setattr(settings, "TOUR_HOST_PROVIDER", "cloudflare")
    monkeypatch.setattr(settings, "TOUR_HOST_ZONE_ID", "a" * 32)
    monkeypatch.setattr(settings, "TOUR_HOST_API_TOKEN", "fake-provider-credential")
    monkeypatch.setattr(settings, "TOUR_HOST_EDGE_SECRET", SECRET)
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    dns_answer = AsyncMock(
        return_value=[SimpleNamespace(strings=[TOKEN[:14].encode(), TOKEN[14:].encode()])]
    )
    monkeypatch.setattr(dns.asyncresolver, "resolve", dns_answer)
    response = {"hostname": HOST, "status": "active", "ssl": {"status": "active"}}

    def reply(request):
        assert request.method == "GET" and request.url.host == "api.cloudflare.com"
        assert request.url.params["hostname"] == HOST
        assert request.headers["Authorization"] == "Bearer fake-provider-credential"
        return httpx.Response(200, json={"success": True, "result": [response]})

    monkeypatch.setattr(http, "_tour_host_client", None)
    original = httpx.AsyncClient
    monkeypatch.setattr(
        hosted.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(reply), **kw),
    )
    yield dns_answer, response
    if http._tour_host_client is not None:
        await http._tour_host_client.aclose()


async def test_certificate_checks_reuse_a_bounded_client_until_shutdown(provider, monkeypatch):
    for key in ("_blog_client", "_scraper_client", "_general_client", "_supabase_auth_client"):
        monkeypatch.setattr(http, key, None)
    assert await hosted.certificate_active(HOST)
    pool = http.get_tour_host_client()
    assert not pool.trust_env and not pool.follow_redirects and pool.timeout.read == 4
    assert await hosted.certificate_active(HOST)
    assert http.get_tour_host_client() is pool
    await http.close_all_clients()
    assert pool.is_closed
    assert await hosted.certificate_active(HOST)
    assert http.get_tour_host_client() is not pool


async def fixture(db, owner, *, token=TOKEN):
    domain = CustomDomain(domain=HOST, user_id=owner.id, verification_token=token)
    db.add(domain)
    tour = await _tour(db, owner)
    tour.release_manifest = {"approved": {"key": "internal"}}
    tour.release_generation = "first"
    await db.commit()
    return domain.id, owner.id, tour.id


async def test_missing_token_and_partial_txt_never_verify(db_session, test_user, provider):
    dns_answer, _ = provider
    did, uid, _ = await fixture(db_session, test_user, token=None)
    result = await domains.verify_domain(db_session, did, uid)
    assert not result.is_verified and result.txt_record_value.startswith("360ghar-verify-")
    dns_answer.assert_not_awaited()
    dns_answer.return_value = [
        SimpleNamespace(strings=[b"not-" + result.txt_record_value.encode()])
    ]
    result = await domains.verify_domain(db_session, did, uid)
    assert not result.is_verified
    dns_answer.side_effect = dns.exception.Timeout
    assert not await domains._check_dns_txt_record(HOST, TOKEN)


async def test_host_shell_only_active_owner_release(
    client, db_session, test_user, test_user_2, provider, monkeypatch
):
    dns_answer, cert = provider
    other = await _tour(db_session, test_user_2)
    other.release_generation = "second"
    other.release_manifest = {"other": {"key": "internal"}}
    other_id = other.id
    did, uid, tid = await fixture(db_session, test_user)
    assert (await domains.verify_domain(db_session, did, uid)).is_verified
    path = f"/tours-host/{HOST}/view/{tid}"
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    ok = await client.get(path, headers=HEADERS)
    assert ok.status_code == 200, ok.text
    assert f"https://tours.360ghar.com/embed/{tid}" in ok.text
    for private in (TOKEN, SECRET, "internal", HOST, "<script"):
        assert private not in ok.text
    assert ok.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in ok.headers["cache-control"]
    csp = ok.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "script-src 'none'" in csp
    assert "default-src 'self'" not in csp and "frame-src https://tours.360ghar.com/embed/" in csp
    for url, headers in [
        (path, {}),
        (path, {"X-Tour-Host-Secret": "wrong"}),
        (path.replace(tid, other_id), HEADERS),
        (path.replace(HOST, "360ghar.com"), HEADERS),
        (path.replace(HOST, "other.example.org"), HEADERS),
    ]:
        denied = await client.get(url, headers=headers)
        assert denied.status_code == 404 and "no-store" in denied.headers["cache-control"]
        assert "iframe" not in denied.text
    cert["ssl"]["status"] = "pending"
    assert (await client.get(path, headers=HEADERS)).status_code == 404
    cert["ssl"]["status"] = "active"
    cert["hostname"] = "another.example.org"
    assert (await client.get(path, headers=HEADERS)).status_code == 404
    cert["hostname"] = HOST
    dns_answer.return_value = []
    assert (await client.get(path, headers=HEADERS)).status_code == 404
    dns_answer.return_value = [SimpleNamespace(strings=[TOKEN.encode()])]
    monkeypatch.setattr(settings, "TOUR_HOST_PROVIDER", "disabled")
    assert (await client.get(path, headers=HEADERS)).status_code == 404
    monkeypatch.setattr(settings, "TOUR_HOST_PROVIDER", "cloudflare")

    async def revoke(hostname):
        await db_session.execute(
            update(Tour)
            .where(Tour.id == tid)
            .values(visibility=TourVisibility.private, is_public=False)
        )
        await db_session.commit()
        return True

    monkeypatch.setattr(hosted, "certificate_active", revoke)
    assert (await client.get(path, headers=HEADERS)).status_code == 404


async def test_missing_certificate_or_domain_removed_during_check(
    client, db_session, test_user, provider, monkeypatch
):
    _, cert = provider
    did, uid, tid = await fixture(db_session, test_user)
    path = f"/tours-host/{HOST}/view/{tid}"
    cert["status"] = "pending"
    assert (await domains.verify_domain(db_session, did, uid)).is_verified
    assert (await client.get(path, headers=HEADERS)).status_code == 404
    cert["status"] = "active"
    assert (await domains.verify_domain(db_session, did, uid)).is_verified

    async def remove(hostname):
        assert await domains.delete_custom_domain(db_session, did, uid)
        return True

    monkeypatch.setattr(hosted, "certificate_active", remove)
    assert (await client.get(path, headers=HEADERS)).status_code == 404


async def test_secrets_are_not_exported(provider):
    from app.main import _scrub_sentry_credentials

    event = {
        "request": {"headers": dict(HEADERS)},
        "spans": [SECRET],
        "exception": {"values": [{"stacktrace": {"frames": [{"vars": {"token": SECRET}}]}}]},
    }
    assert SECRET not in str(_scrub_sentry_credentials(event, {}))
    for value in (SECRET, settings.TOUR_HOST_API_TOKEN):
        assert value not in repr(settings)
        assert value not in str(settings.model_dump())


async def test_transient_recheck_preserves_previous_success(db_session, test_user, provider):
    dns_answer, cert = provider
    did, uid, _ = await fixture(db_session, test_user)
    assert (await domains.verify_domain(db_session, did, uid)).is_verified
    cert["status"] = "pending"
    assert (await domains.verify_domain(db_session, did, uid)).is_verified
    dns_answer.side_effect = dns.exception.Timeout
    assert not (await domains.verify_domain(db_session, did, uid)).is_verified
    stored = await db_session.get(CustomDomain, did)
    assert (stored.verification_status, stored.ssl_status) == ("verified", "active")
