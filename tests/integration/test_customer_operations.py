"""Exercise the deployed SQL views, authorization and atomic CRM mutations together."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import TypeAdapter
from sqlalchemy import text

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.config import settings
from app.models.enums import UserRole
from app.schemas import customer_reads as reads
from app.services.customer import callback_workflow

BASE = "/api/v1/customers"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_customer_operations(db_session, client, test_app, monkeypatch):
    migration = (
        Path(__file__).parents[2] / "supabase/migrations/20261223000000_customer_operations.sql"
    )
    conn = await db_session.connection()
    await conn.exec_driver_sql(migration.read_text())

    async def make_user(role):
        return (
            await db_session.execute(
                text("""insert into users(supabase_user_id,role,is_active,is_verified)
        values(gen_random_uuid()::text,:role,true,:verified) returning id"""),
                {"role": role, "verified": role == "admin"},
            )
        ).scalar_one()

    uid, admin = await make_user("user"), await make_user("admin")
    principal = SimpleNamespace(id=uid, role=UserRole.user, is_active=True)
    test_app.dependency_overrides[get_current_active_user] = lambda: principal
    monkeypatch.setattr(settings, "CRM_ROLES", {admin: "super"})
    event = {
        "product": "Ghar",
        "kind": "Session",
        "platform": "web",
        "source": "Campaign",
        "campaign": "launch-2026-12-23",
        "referral": "555-1234",
        "content": "Alice Smith needs a room",
        "term": "private",
    }
    assert (
        await client.post(BASE + "/events", json={**event, "user_id": admin})
    ).status_code == 422
    monkeypatch.setattr(settings, "CRM_EVENTS_ENABLED", False)
    assert (await client.post(BASE + "/events", json=event)).status_code == 204
    assert (
        await db_session.execute(
            text("select count(*) from customer_events where user_id=:uid"), {"uid": uid}
        )
    ).scalar() == 0
    monkeypatch.setattr(settings, "CRM_EVENTS_ENABLED", True)
    for _ in range(2):
        response = await client.post(BASE + "/events", json=event)
        assert response.status_code == 204, response.text
    for role in [UserRole.user, UserRole.agent]:
        principal.role = role
        for path in ("overview", "directory", "audit", "reports", "activity", f"profile/{uid}"):
            assert (await client.get(BASE + "/" + path)).status_code == 403
    principal.role = UserRole.admin
    principal.id = admin
    activity = await client.get(BASE + "/activity", params={"kind": "Session"})
    assert len(activity.json()) == 1
    TypeAdapter(list[reads.CustomerActivity]).validate_python(activity.json(), strict=True)
    assert activity.headers["cache-control"] == "private, no-store"
    action = {"ids": [uid], "kind": "Stage", "value": "Qualified", "reason": "Requested visit"}
    assert (
        await client.post(BASE + "/actions", json={**action, "ids": [uid, admin]})
    ).status_code == 404
    assert (await client.get(BASE + "/audit")).json() == []
    monkeypatch.setattr(settings, "CRM_ROLES", {admin: "reader"})
    assert (await client.post(BASE + "/actions", json=action)).status_code == 403
    monkeypatch.setattr(settings, "CRM_ROLES", {admin: "sales"})
    assert (await client.post(BASE + "/actions", json=action)).status_code == 200
    assert (
        await client.post(BASE + "/actions", json={**action, "kind": "Assign", "value": "0"})
    ).status_code == 422
    monkeypatch.setattr(settings, "CRM_CALLBACK_HOURS", 3)
    await callback_workflow(db_session, uid, 10)
    people = (
        await client.get(
            BASE + "/directory", params={"queue": "Tasks", "stage": "Qualified", "joined_days": 7}
        )
    ).json()
    assert people[0]["source"] == "Campaign"
    for search, found in (("ampaig", 1), ("%", 0)):
        response = await client.get(BASE + "/directory", params={"q": search})
        assert len(response.json()) == found
    for source, found in (("campaign", 1), ("C%", 0)):
        response = await client.get(BASE + "/directory", params={"source": source})
        assert len(response.json()) == found
    profile = (await client.get(BASE + f"/profile/{uid}")).json()
    assert len(profile["touches"]) == 1
    touch = profile["touches"][0]
    assert touch["campaign"] == "launch-2026-12-23"
    assert touch["referral"] is touch["content"] is touch["term"] is None
    TypeAdapter(list[reads.DirectoryCustomer]).validate_python(people, strict=True)
    TypeAdapter(reads.CustomerProfile).validate_python(profile, strict=True)
    assert (await client.get(BASE + "/audit", params={"uid": 2**63})).status_code == 422
    send = AsyncMock(return_value={"succeeded": 1})
    monkeypatch.setattr("app.services.customer.dispatch_notification_to_users", send)
    for expected in [200, 200, 400]:
        attempt = await client.post(
            BASE + "/actions", json={**action, "kind": "Notify", "value": "Test"}
        )
        assert attempt.status_code == expected, attempt.text
    assert send.await_count == 2
    task = profile["tasks"][0]
    complete = {**action, "kind": "Complete", "value": str(task["id"])}
    assert (await client.post(BASE + "/actions", json=complete)).status_code == 200
    assert (await client.post(BASE + "/actions", json=complete)).status_code == 400
    assert (await client.get(BASE + "/overview")).json()["queues"]["Tasks"] == 0
    assert (await client.get(BASE + "/reports")).json()["Signup funnel"][0]["signups"] == 1

    revoke = AsyncMock()
    monkeypatch.setattr("app.services.customer.revoke_all_user_sessions", revoke)
    request = {**action, "kind": "Revoke", "value": "Revoke"}
    assert (await client.post(BASE + "/actions", json=request)).status_code == 403
    monkeypatch.setattr(settings, "CRM_ROLES", {admin: "super"})
    assert (await client.post(BASE + "/actions", json=request)).status_code == 200
    revoke.assert_awaited_once()
    ai = Mock()
    completion = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=None))]
        )
    )
    ai.return_value.with_options.return_value.chat.completions.create = completion
    monkeypatch.setattr(settings, "AGNES_AI_API_KEY", "test")
    monkeypatch.setattr("app.services.ai_agent.agent_service._agnes_client", ai)
    assert (await client.post(BASE + f"/brief/{uid}")).status_code == 502
    completion.return_value = SimpleNamespace(choices=[])
    assert (await client.post(BASE + f"/brief/{uid}")).status_code == 502
    await db_session.execute(
        text("update users set preferences=jsonb_build_object('purpose','buy') where id=:uid"),
        {"uid": uid},
    )
    assert (await client.get(BASE + f"/profile/{uid}")).json()["person"]["intent"] == "buy"
    await db_session.execute(
        text("update users set supabase_user_id='__deleted__'||id,preferences=null where id=:uid"),
        {"uid": uid},
    )
    assert (await client.get(BASE + f"/profile/{uid}")).status_code == 404
    assert (await client.get(BASE + "/audit")).json() == []
    assert (
        await db_session.scalar(
            text("select count(*) from customer_events where user_id=:uid"), {"uid": uid}
        )
    ) == 0

    assert (await client.get(BASE + "/reports")).json()["Signup forecast"] == []
    await db_session.execute(
        text("""insert into users(supabase_user_id,role,is_active,is_verified,created_at)
      select gen_random_uuid()::text,'user',true,false,now()-make_interval(days=>7*n+1)
      from generate_series(0,8) n cross join generate_series(1,6) copies""")
    )
    report = (await client.get(BASE + "/reports", params={"days": 90})).json()
    forecast = report["Signup forecast"][0]
    assert float(forecast["expected_signups"]) == 6
    assert float(forecast["mean_absolute_error"]) == 0
    assert sum(row["eligible"] for row in report["Weekly retention"]) == 42
    assert report["Acquisition"][0]["customers"] == 54
