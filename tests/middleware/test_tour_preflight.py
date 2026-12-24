"""Production CORS checks for idempotent tour requests from the web editor."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.infrastructure.middleware import register_middleware

ORIGIN = "https://tours.360ghar.com"
HEADERS = {
    "Origin": ORIGIN,
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "authorization,content-type,idempotency-key",
}


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "CORS_ORIGINS", [ORIGIN])
    app = FastAPI()
    register_middleware(app, testing=False)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("path", ["tours", "capture-sessions", "ai/tours/123/assemble"])
def test_browser_can_retry_resource_creation(browser, path):
    response = browser.options(f"/api/v1/{path}", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.headers["access-control-allow-origin"] == ORIGIN
    allowed = {
        s.strip().lower() for s in response.headers["access-control-allow-headers"].split(",")
    }
    assert {"authorization", "content-type", "idempotency-key"} <= allowed


def test_browser_retry_key_does_not_expand_the_allowlist(browser):
    headers = {**HEADERS, "Origin": ORIGIN + ".example.invalid"}
    response = browser.options("/api/v1/tours", headers=headers)
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
