from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import app.services.notification_scheduler as mod
from app.infrastructure import scheduler as scheduler_mod


class DummyScheduler:
    def __init__(self):
        self.jobs = []

    def add_job(self, func, trigger, **kwargs):
        self.jobs.append({"func": func, "trigger": trigger, "kwargs": kwargs})


class DummySessionContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _trigger_timezone_name(trigger) -> str:
    timezone = getattr(trigger, "timezone", None)
    return getattr(timezone, "key", str(timezone))


@pytest.mark.asyncio
async def test_start_notification_scheduler_is_disabled(monkeypatch):
    monkeypatch.setattr(mod.settings, "ENABLE_NOTIF_SCHEDULER", False)
    dummy = DummyScheduler()
    monkeypatch.setattr(scheduler_mod, "_scheduler", dummy)

    mod.start_notification_scheduler(app=None)

    assert dummy.jobs == []


@pytest.mark.asyncio
async def test_start_notification_scheduler_registers_daily_job(monkeypatch):
    monkeypatch.setattr(mod.settings, "ENABLE_NOTIF_SCHEDULER", True)
    monkeypatch.setattr(mod.settings, "NOTIF_SCHED_TZ", "Asia/Kolkata")
    dummy = DummyScheduler()
    monkeypatch.setattr(scheduler_mod, "_scheduler", dummy)

    mod.start_notification_scheduler(app=None)

    assert len(dummy.jobs) == 1
    job = dummy.jobs[0]
    assert job["kwargs"] == {
        "id": "daily_marketing_notification",
        "replace_existing": True,
        "max_instances": 1,
        "coalesce": True,
    }
    assert _trigger_timezone_name(job["trigger"]) == "Asia/Kolkata"
    assert "hour='9'" in str(job["trigger"])
    assert "minute='0'" in str(job["trigger"])


@pytest.mark.asyncio
async def test_daily_marketing_job_dispatches_active_users_in_batches(monkeypatch):
    user_ids = list(range(mod.MARKETING_BATCH_SIZE + 1))
    find_users = AsyncMock(return_value=user_ids)
    dispatch = AsyncMock(return_value={"succeeded": 1})
    monkeypatch.setattr(mod, "find_user_ids_for_segment", find_users)
    monkeypatch.setattr(mod, "dispatch_notification_to_users", dispatch)
    monkeypatch.setattr(mod, "AsyncSessionLocalBG", DummySessionContext)

    await mod._daily_marketing_job()

    find_users.assert_awaited_once_with(dispatch.await_args.args[0], is_active=True, limit=None)
    assert dispatch.await_count == 2
    assert dispatch.await_args_list[0].kwargs["user_db_ids"] == list(range(mod.MARKETING_BATCH_SIZE))
    assert dispatch.await_args_list[1].kwargs["user_db_ids"] == [mod.MARKETING_BATCH_SIZE]
    assert all(call.kwargs["type_key"] == "promotion_generic" for call in dispatch.await_args_list)


@pytest.mark.asyncio
async def test_daily_marketing_job_logs_and_contains_dispatch_failures(monkeypatch, caplog):
    monkeypatch.setattr(mod, "find_user_ids_for_segment", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(mod, "AsyncSessionLocalBG", DummySessionContext)

    await mod._daily_marketing_job()

    assert "Daily marketing notification failed" in caplog.text
