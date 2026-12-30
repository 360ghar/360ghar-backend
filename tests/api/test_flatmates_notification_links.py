"""The links of the match and listing-approved notifications name the right record."""

from unittest.mock import AsyncMock, patch

import pytest

from app.models.enums import FlatmatesProfileStatus, PropertyType
from app.models.users import User
from app.schemas.flatmates import SwipeRequest
from app.services.flatmates.matching import record_swipe

_DISPATCH = "app.services.notification_dispatcher.dispatch_notification_to_user"


@pytest.mark.asyncio
async def test_both_people_of_a_match_get_the_link_of_its_chat(db_session, test_user, test_user_2):
    first, second = test_user.id, test_user_2.id
    for user_id in (first, second):
        user = await db_session.get(User, user_id)
        user.flatmates_profile_status = FlatmatesProfileStatus.active
        user.flatmates_onboarding_completed = True
    await db_session.commit()

    def like(target: int) -> SwipeRequest:
        return SwipeRequest(target_type="user", action="like", target_user_id=target)

    with patch(_DISPATCH, new=AsyncMock(return_value={"ok": True})) as dispatch:
        await record_swipe(db_session, first, like(second))
        assert dispatch.await_count == 0
        result = await record_swipe(db_session, second, like(first))

    link = f"/flatmates/chat/{result['conversation_id']}"
    sent = {
        call.kwargs["user_db_id"]: call.kwargs["deep_link"] for call in dispatch.await_args_list
    }
    assert sent == {first: link, second: link}


@pytest.mark.asyncio
async def test_an_approved_listing_links_to_itself(db_session, admin_client, test_property):
    test_property.property_type = PropertyType.flatmate
    await db_session.commit()
    listing_id = test_property.id
    with patch(_DISPATCH, new=AsyncMock(return_value={"ok": True})) as dispatch:
        response = await admin_client.put(
            f"/api/v1/flatmates/moderation/listings/{listing_id}", json={"action": "approve"}
        )
    assert response.status_code == 200, response.text
    assert dispatch.await_args.kwargs["deep_link"] == f"/flatmates/listing/{listing_id}"
