"""The owner's own form answers in listing_preferences: kept, bounded, and private."""

import pytest
from sqlalchemy import select, update

from app.api.api_v1.dependencies import auth
from app.api.api_v1.dependencies.auth import get_current_user_optional
from app.models.agents import Agent
from app.models.enums import AgentType, ExperienceLevel
from app.models.properties import Property
from app.schemas.user import SelfUser

_URL = "/api/v1/properties/"
_ANSWERS = {
    "electricity_included": "separate",
    "electricity_est": 1200.5,
    "cook_cost": 3000,
    "maid_cost": 0,
    "preferred_age_min": 22,
    "preferred_age_max": 35,
    "non_negotiables": ["no_smoking", "no_pets"],
}


def _answers(listing: dict) -> dict:
    prefs = listing["listing_preferences"]
    return {key: prefs[key] for key in _ANSWERS if prefs.get(key) is not None}


async def _create(user_client, **preferences) -> dict:
    response = await user_client.post(
        _URL,
        json={
            "title": "Room in Sector 45",
            "property_type": "flatmate",
            "purpose": "rent",
            "base_price": 15000,
            "monthly_rent": 15000,
            "city": "Gurugram",
            "listing_preferences": preferences,
        },
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


@pytest.mark.asyncio
async def test_owner_answers_are_stored_and_returned_to_the_owner(db_session, user_client):
    created = await _create(user_client, **_ANSWERS, moderated_by=9)
    assert _answers(created) == _ANSWERS

    detail = await user_client.get(f"{_URL}{created['id']}")
    assert _answers(detail.json()) == _ANSWERS
    mine = await user_client.get(f"{_URL}me")
    assert [_answers(item) for item in mine.json()["items"]] == [_ANSWERS]

    # An update changes what it names, null clears, the rest stays.
    changed = await user_client.put(
        f"{_URL}{created['id']}",
        json={"listing_preferences": {"cook_cost": None, "preferred_age_max": 40}},
    )
    expected = {**_ANSWERS, "preferred_age_max": 40}
    del expected["cook_cost"]
    assert _answers(changed.json()) == expected
    stored = await db_session.scalar(
        select(Property.listing_preferences).where(Property.id == created["id"])
    )
    assert "moderated_by" not in stored


@pytest.mark.asyncio
async def test_other_people_do_not_get_the_owner_answers(
    db_session, test_app, user_client, test_user_2
):
    created = await _create(user_client, **_ANSWERS, gender_preference="any")
    await db_session.execute(
        update(Property)
        .where(Property.id == created["id"])
        .values(
            owner_id=test_user_2.id,
            is_available=True,
            listing_preferences={
                **_ANSWERS,
                "gender_preference": "any",
                "moderation_status": "live",
            },
        )
    )
    await db_session.commit()
    db_session.expire_all()

    async def read() -> dict:
        response = await user_client.get(f"{_URL}{created['id']}")
        assert response.status_code == 200, response.text
        return response.json()

    signed_in = await read()
    test_app.dependency_overrides[get_current_user_optional] = lambda: None
    for listing in (signed_in, await read()):
        assert listing["listing_preferences"]["gender_preference"] == "any"
        assert _answers(listing) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "method"), [(_URL, "PUT"), ("/api/v1/pm/properties/", "PATCH")], ids=["core", "pm"]
)
async def test_an_agent_who_sends_the_preferences_back_keeps_the_owner_answers(
    db_session, test_app, user_client, test_user, test_agent_user, url, method
):
    created = await _create(user_client, **_ANSWERS, pets="no_pets")
    agent = Agent(
        name="Manager",
        agent_type=AgentType.general,
        experience_level=ExperienceLevel.intermediate,
    )
    db_session.add(agent)
    await db_session.flush()
    test_user.agent_id = test_agent_user.agent_id = agent.id
    await db_session.commit()
    await db_session.refresh(test_agent_user)
    viewer = SelfUser.model_validate(test_agent_user, from_attributes=True)
    for dependency in (
        auth.get_current_user,
        auth.get_current_active_user,
        auth.get_current_cached_active_user,
        auth.get_current_user_optional,
    ):
        test_app.dependency_overrides[dependency] = lambda: viewer

    read = await user_client.get(f"/api/v1/pm/properties/{created['id']}")
    assert read.status_code == 200, read.text
    listing = read.json().get("property") or read.json()
    assert _answers(listing) == {}

    # The dashboard edits the preferences as one JSON object and sends all of it.
    preferences = {**listing["listing_preferences"], "pets": "pets_ok"}
    saved = await user_client.request(
        method, f"{url}{created['id']}", json={"listing_preferences": preferences}
    )
    assert saved.status_code == 200, saved.text
    db_session.expire_all()
    stored = await db_session.scalar(
        select(Property.listing_preferences).where(Property.id == created["id"])
    )
    assert _answers({"listing_preferences": stored}) == _ANSWERS
    assert stored["pets"] == "pets_ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"electricity_included": "maybe"},
        {"electricity_est": -1},
        {"cook_cost": 10_000_000_000},
        {"maid_cost": "x"},
        {"preferred_age_min": 17},
        {"preferred_age_max": 101},
        {"non_negotiables": ["no_pets"] * 21},
        {"non_negotiables": ["x" * 65]},
        {"non_negotiables": "no_pets"},
    ],
)
async def test_an_answer_out_of_bounds_is_a_422(user_client, bad):
    created = await _create(user_client)
    response = await user_client.put(f"{_URL}{created['id']}", json={"listing_preferences": bad})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_an_old_row_with_a_bad_value_still_reads(db_session, user_client):
    created = await _create(user_client)
    await db_session.execute(
        update(Property)
        .where(Property.id == created["id"])
        .values(listing_preferences={"cook_cost": "ask me", "maid_cost": 500, "pets": "no_pets"})
    )
    await db_session.commit()
    mine = await user_client.get(f"{_URL}me")
    assert mine.status_code == 200, mine.text
    assert _answers(mine.json()["items"][0]) == {"maid_cost": 500}
