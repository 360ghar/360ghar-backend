"""Tests for bounded push-notification fan-out."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.models.enums import AppKey
from app.services.notifications import send_to_user

USER_ID = "3f2b8c1e-1111-4a2b-9c3d-123456789abc"


@pytest.mark.asyncio
async def test_large_token_set_is_sent_in_bounded_batches_with_isolated_errors():
    tokens = [{"token": f"token-{index}", "id": f"device-{index}"} for index in range(25)]
    active_sends = 0
    max_active_sends = 0
    send_count = 0

    async def run_sync(fn):
        if fn.__name__ == "_sync_get_tokens":
            return tokens
        return None

    async def send_message(_message):
        nonlocal active_sends, max_active_sends, send_count
        send_count += 1
        current_send = send_count
        active_sends += 1
        max_active_sends = max(max_active_sends, active_sends)
        try:
            await asyncio.sleep(0)
            if current_send == 1:
                raise RuntimeError("one token failed")
            return {"name": f"message-{send_count}"}
        finally:
            active_sends -= 1

    with (
        patch(
            "app.services.notifications.push._record_notification",
            AsyncMock(return_value={"id": "notification-1"}),
        ),
        patch("app.services.notifications.push._run_sync", side_effect=run_sync),
        patch("app.services.notifications.push.fcm.build_message", return_value={}),
        patch("app.services.notifications.push.fcm.send_message", side_effect=send_message),
    ):
        result = await send_to_user(
            user_id=USER_ID,
            title="T",
            body="B",
            app_key=AppKey.ghar,
        )

    assert send_count == len(tokens)
    assert max_active_sends == 10
    assert result["sent"] == len(tokens) - 1
    assert result["failed"] == 1
    assert result["ok"] is True
