"""What PATCH /flatmates/profile leaves in the database, read back with its own query."""

from itertools import product
from typing import Any

import pytest
from sqlalchemy import select, update

from app.models.users import User

_FIELDS = {
    "age": (30, 34, 40),
    "profession": ("nurse", "pilot", "cook"),
    "gender": ("female", "male", "other"),
    "gender_preference": ("female", "male", "any"),
}
_ABSENT = object()


@pytest.mark.asyncio
async def test_every_mix_of_stored_top_level_and_preferences_value(
    db_session, user_client, test_user
):
    """The top-level field wins, then the preferences map, then the stored value."""
    for field, (old, new, mapped) in _FIELDS.items():
        for stored, top, in_map in product((_ABSENT, old), (_ABSENT, None, new), (_ABSENT, mapped)):
            before: dict[str, Any] = {"vibe_tags": ["Quiet"]}
            if stored is not _ABSENT:
                before[field] = stored
            await db_session.execute(
                update(User)
                .where(User.id == test_user.id)
                .values(preferences={"theme": "dark", "flatmates": before})
            )
            await db_session.commit()
            db_session.expire_all()

            body: dict[str, Any] = {"preferences": {"pets": "no_pets"}}
            if top is not _ABSENT:
                body[field] = top
            if in_map is not _ABSENT:
                body["preferences"][field] = in_map
            response = await user_client.patch("/api/v1/flatmates/profile", json=body)
            assert response.status_code == 200, response.text

            saved = await db_session.scalar(
                select(User.preferences["flatmates"]).where(User.id == test_user.id)
            )
            expected = next(value for value in (top, in_map, stored, None) if value is not _ABSENT)
            case = (field, stored, top, in_map)
            assert saved.get(field) == expected, case
            assert (field in saved) == (expected is not None), case
            assert saved["pets"] == "no_pets" and saved["vibe_tags"] == ["Quiet"], case
