"""A text search finds the text as typed: ``%`` and ``_`` are not wildcards."""

from __future__ import annotations

import pytest
from sqlalchemy import event

from app.config import settings
from app.models.data_hub import AuctionAlert
from app.services.data_hub.alerts import AlertMatcherService

TERM = r"50%_a\b"
ESCAPED = r"50\%\_a\\b"


@pytest.fixture
def bound_terms(test_engine):
    """The search terms sent to Postgres, without the surrounding ``%``."""
    terms: list[str] = []

    def collect(_conn, _cursor, _statement, parameters, _context, _many):
        values = parameters.values() if isinstance(parameters, dict) else parameters
        terms.extend(v[1:-1] for v in values if isinstance(v, str) and v[:1] == v[-1:] == "%")

    event.listen(test_engine.sync_engine, "before_cursor_execute", collect)
    yield terms
    event.remove(test_engine.sync_engine, "before_cursor_execute", collect)


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/bookings/all", ["q"]),
        ("/visits/all", ["q"]),
        ("/users", ["q"]),
        ("/tours", ["search"]),
        ("/upload/media", ["search"]),
        ("/blog/posts", ["q"]),
        ("/pm/properties", ["q"]),
        ("/pm/applications/forms", ["q"]),
        ("/data-hub/circle-rates", ["sector", "property_type"]),
        ("/data-hub/rera-projects", ["q"]),
        ("/data-hub/builders", ["q"]),
        ("/data-hub/developers", ["q"]),
        ("/data-hub/projects", ["q"]),
        ("/data-hub/zoning", ["sector"]),
        ("/data-hub/gazette", ["q"]),
        ("/data-hub/auctions", ["bank", "city"]),
        ("/data-hub/auctions?type=court", ["city"]),
    ],
)
async def test_a_list_search_escapes_the_term(
    admin_authenticated_client, bound_terms, monkeypatch, path: str, params: list[str]
) -> None:
    monkeypatch.setattr(settings, "HRERA_DATA_ENABLED", True)
    url = admin_authenticated_client.build_request("GET", f"/api/v1{path}").url
    response = await admin_authenticated_client.get(
        url.copy_merge_params(dict.fromkeys(params, TERM))
    )
    assert response.status_code == 200, response.text
    assert len(bound_terms) >= len(params)
    assert set(bound_terms) == {ESCAPED}


async def test_an_auction_alert_escapes_its_words(db_session, test_user, bound_terms) -> None:
    db_session.add(AuctionAlert(user_id=test_user.id, city=TERM, keyword=TERM, bank_name=TERM))
    await db_session.flush()
    await AlertMatcherService()._find_matches(db_session)
    assert bound_terms == [ESCAPED] * 5
