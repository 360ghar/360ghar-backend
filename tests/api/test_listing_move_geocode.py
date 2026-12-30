"""The map point of a flatmate listing follows its address."""

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.core import http
from app.models.properties import Property

_OLD, _NEW = (28.45, 77.05), (12.97, 77.59)
_PLACE = {
    "city": "Gurugram",
    "locality": "Sector 45",
    "sub_locality": "Palm Court",
    "full_address": "12 Main Road",
}


class _Maps:
    """Stands in for the Google client. ``answer`` is a point, None for no result, or an error."""

    def __init__(self) -> None:
        self.answer: tuple[float, float] | Exception | None = _NEW
        self.asked: list[str] = []

    async def get(self, url, *, params, timeout):
        self.asked.append(params["address"])
        if isinstance(self.answer, Exception):
            raise self.answer
        location = self.answer and {"lat": self.answer[0], "lng": self.answer[1]}
        results = [{"geometry": {"location": location}}] if location else []
        return SimpleNamespace(json=lambda: {"results": results})


@pytest.fixture
def maps(monkeypatch):
    client = _Maps()
    monkeypatch.setattr(http, "get_general_client", lambda: client)
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test")
    return client


@pytest.fixture
def save(db_session, user_client, test_user):
    """Store a listing at _OLD, send ``body``, and return the stored (lat, lng, point)."""
    owner_id = test_user.id

    async def run(body: dict) -> tuple:
        listing = Property(
            title="Room",
            property_type="flatmate",
            purpose="rent",
            base_price=15000,
            monthly_rent=15000,
            owner_id=owner_id,
            latitude=_OLD[0],
            longitude=_OLD[1],
            location=f"SRID=4326;POINT({_OLD[1]} {_OLD[0]})",
            **_PLACE,
        )
        db_session.add(listing)
        await db_session.commit()
        listing_id = listing.id
        response = await user_client.put(f"/api/v1/properties/{listing_id}", json=body)
        assert response.status_code == 200, response.text
        db_session.expire_all()
        row = await db_session.execute(
            select(Property.latitude, Property.longitude, func.ST_AsText(Property.location)).where(
                Property.id == listing_id
            )
        )
        return tuple(row.one())

    return run


def _stored(point: tuple[float, float] | None) -> tuple:
    if point is None:
        return (None, None, None)
    return (*point, f"POINT({point[1]} {point[0]})")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", list(_PLACE))
async def test_a_new_address_moves_the_point_or_clears_it(maps, save, field):
    for answer in (_NEW, None, RuntimeError("down")):
        maps.answer = answer
        # The app sends the whole address on every save. Only one part is new.
        saved = await save({**_PLACE, field: "Somewhere Else"})
        assert saved == _stored(answer if answer is _NEW else None), (field, answer)
        assert "Somewhere Else" in maps.asked[-1]


@pytest.mark.asyncio
async def test_the_stored_coordinates_sent_back_with_a_new_address_do_not_hold_the_point(
    maps, save
):
    # The website's edit form loads the stored coordinates and sends them on every save.
    form = {**_PLACE, "latitude": _OLD[0], "longitude": _OLD[1]}
    assert await save({**form, "city": "Mumbai"}) == _stored(_NEW)
    assert "Mumbai" in maps.asked[-1]

    maps.asked.clear()
    assert await save({**form, "title": "New title"}) == _stored(_OLD)
    assert maps.asked == []


@pytest.mark.asyncio
async def test_the_point_stays_when_the_place_does_not_change(maps, save):
    assert await save({**_PLACE, "title": "New title"}) == _stored(_OLD)
    assert maps.asked == []


@pytest.mark.asyncio
async def test_sent_coordinates_win(maps, save):
    sent = (19.07, 72.87)
    body = {"city": "Mumbai", "latitude": sent[0], "longitude": sent[1]}
    assert await save(body) == _stored(sent)
    assert maps.asked == []


@pytest.mark.asyncio
async def test_without_a_key_nothing_changes(maps, save, monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY")
    assert await save({"city": "Mumbai"}) == _stored(_OLD)
    assert maps.asked == []
