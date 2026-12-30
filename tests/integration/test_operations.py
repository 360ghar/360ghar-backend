from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter
from sqlalchemy import text

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.config import settings
from app.models.enums import UserRole
from app.schemas import customer_reads as reads

BASE = "/api/v1/operations"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ops(db_session, client, test_app, monkeypatch):
    conn = await db_session.connection()
    for name in ("20261223000000_customer_operations", "20261223000100_operations"):
        await conn.exec_driver_sql(
            (Path(__file__).parents[2] / f"supabase/migrations/{name}.sql").read_text()
        )
    aid = (
        await db_session.execute(
            text("""insert into agents(name,is_active,is_available,agent_type,experience_level,user_satisfaction_rating,total_users_assigned)
        values('Taylor',true,true,'general','beginner',0,0) returning id""")
        )
    ).scalar()

    async def make_user(role, assigned=None):
        return (
            await db_session.execute(
                text("""insert into users(supabase_user_id,role,is_active,is_verified,agent_id)
        values(gen_random_uuid()::text,:role,true,:verified,:assigned) returning id"""),
                {"role": role, "verified": role != "user", "assigned": assigned},
            )
        ).scalar_one()

    root, admin = await make_user("admin"), await make_user("admin")
    agent = await make_user("agent", aid)
    uid, other = await make_user("user", aid), await make_user("user")
    pid = (
        await db_session.execute(
            text("""insert into properties(owner_id,title,property_type,purpose,status,base_price,country,minimum_stay_days,view_count,like_count,interest_count,is_available,is_managed,management_status,grace_period_days,payment_due_day)
    values(:uid,'Test home','house','rent','available',100,'India',1,0,0,0,true,false,'draft',0,1) returning id"""),
            {"uid": uid},
        )
    ).scalar()
    principal = SimpleNamespace(id=uid, role=UserRole.user, agent_id=None, is_active=True)
    test_app.dependency_overrides[get_current_active_user] = lambda: principal
    monkeypatch.setattr(settings, "OPS_SUPER_ADMIN_IDS", [root])
    monkeypatch.setattr(settings, "CRM_ROLES", {})

    async def post(action, code=200, **kwargs):
        res = await client.post(BASE, json={"action": action, "reason": "Test change", **kwargs})
        assert res.status_code == code, res.text
        if code == 200:
            TypeAdapter(reads.OperationsResult).validate_python(res.json(), strict=True)
        return res.json()

    assert (await client.get(BASE + "/people")).status_code == 403
    principal.id = root
    principal.role = UserRole.admin
    for view in "access summary people properties property activity journey team market finance campaigns staff audit health inbox calendar".split():
        res = await client.get(
            BASE + "/" + view, params={"target": pid if view == "property" else uid}
        )
        assert res.status_code == 200, (view, res.text)
        TypeAdapter(reads.OperationsRead).validate_python(res.json(), strict=True)
    everyone = await client.get(BASE + "/people")
    nobody = await client.get(BASE + "/people", params={"q": "%"})
    assert everyone.json()["items"] and nobody.json()["items"] == []
    await post("Grant", target=admin, modules=["review"])
    await post("Target", agent=aid, capacity=3)
    await post("Rules", sla_hours=48)
    await post("Review", property_id=pid, status="Approved")
    await post("Ask")
    principal.id = admin
    assert (await client.get(BASE + "/finance")).status_code == 403
    await post("Grant", 403, target=admin)
    principal.id = agent
    principal.role = UserRole.agent
    principal.agent_id = aid
    assert (await client.get(BASE + "/journey", params={"target": other})).status_code == 403
    assert [x["id"] for x in (await client.get(BASE + "/people?agent=999")).json()["items"]] == [
        uid
    ]
    assert (await client.get(BASE + "/summary")).json()["totals"]["accounts"] == 1
    await post("Contact", 403, customer=other)
    leads = (
        (
            await db_session.execute(
                text(
                    "insert into leads(user_id,phone,source) values(:uid,'9999999999','web'),(:uid,'9999999999','web') returning id"
                ),
                {"uid": uid},
            )
        )
        .scalars()
        .all()
    )
    await post("Contact", customer=uid)
    await post("Contact", customer=uid, target=leads[0])
    pending = (await client.get(BASE + "/inbox", params={"state": "Callback"})).json()["items"]
    assert [int(row["ref"]) for row in pending] == [leads[1]]
    listing_task = (await post("Create", property_id=pid, title="Inspect"))["id"]
    await db_session.execute(text("update users set agent_id=null where id=:uid"), {"uid": uid})
    assert (await client.get(BASE + "/work", params={"target": listing_task})).status_code == 403
    await post("Update", 403, target=listing_task, status="Resolved")
    await db_session.execute(
        text("update users set agent_id=:aid where id=:uid"), {"uid": uid, "aid": aid}
    )
    await post("Update", target=listing_task, status="Resolved")
    await post("Shortlist", customer=uid, property_id=pid)
    wid = (await post("Create", category="Approval", title="Review", customer=uid))["id"]
    await post("Update", 403, target=wid, status="Approved")
    await post("Update", target=wid, status="Escalated")
    assert (await client.get(BASE + "/work", params={"target": wid})).json()["work"][
        "status"
    ] == "Escalated"
    principal.id = admin
    principal.role = UserRole.admin
    await post("Update", target=wid, status="Approved")
    await post("Update", 400, target=wid, status="Open")
    principal.id = root
    for view in (
        "properties",
        "people",
        "activity",
        "audit",
        "finance",
        "market",
        "team",
        "inbox",
        "calendar",
    ):
        res = await client.get(
            BASE + "/" + view,
            params={"start": "2020-01-01", "end": "2040-12-01", "q": "Test", "agent": aid},
        )
        assert res.status_code == 200, (view, res.text)
        TypeAdapter(reads.OperationsRead).validate_python(res.json(), strict=True)
    await post("Availability", agent=aid, available=False)
    await post("Export")
    task = (
        await db_session.execute(
            text(
                "insert into customer_actions(kind,user_id,actor,reason,value,due) values('Task',:uid,:actor,'test','Contact',now()) returning id"
            ),
            {"uid": uid, "actor": root},
        )
    ).scalar()
    await post("Complete", customer=uid, target=task)
    await post("Complete", 400, customer=uid, target=task)
    await post("Grant", target=admin, modules=["campaigns"])
    draft = (await post("Draft", title="Welcome", due="2099-05-01T10:30:00Z"))["id"]
    monkeypatch.setattr(settings, "OPS_CAMPAIGNS_ENABLED", False)
    principal.id = admin
    await post("Approve", 403, target=draft)
    monkeypatch.setattr(settings, "OPS_CAMPAIGNS_ENABLED", True)
    monkeypatch.setattr(settings, "SERVERLESS_ENABLED", False)
    principal.id = root
    await post("Approve", 403, target=draft)
    principal.id = admin
    await post("Approve", target=draft)
    await post("Cancel", target=draft)
    assert (await client.get(BASE + "/campaigns")).json()["items"][0]["status"] == "Cancelled"
    # The scheduler must require a separate approver, select customers only
    # and never send the same batch twice.
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from app.services import operations

    sender = AsyncMock(return_value={"succeeded": 2})
    monkeypatch.setattr(operations, "dispatch_notification_to_users", sender)
    monkeypatch.setattr(
        operations, "get_bg_session_factory", lambda: lambda: nullcontext(db_session)
    )
    principal.id = root
    second = (await post("Draft", title="Welcome", due="2099-08-01T02:00:00Z"))["id"]
    principal.id = admin
    await post("Approve", target=second)
    await db_session.execute(
        text("update ops_campaign set due=now()-interval '1 minute' where id=:id"), {"id": second}
    )
    await operations.send_campaign()
    await operations.send_campaign()
    await db_session.execute(
        text(
            "update ops_campaign set status='Dispatching',claimed_at=now()-interval '2 hours' where id=:id"
        ),
        {"id": second},
    )
    await operations.send_campaign()
    assert (
        await db_session.scalar(
            text("select status from ops_campaign where id=:id"), {"id": second}
        )
    ) == "Needs review"
    sender.assert_awaited_once()
    assert set(sender.await_args.kwargs["user_db_ids"]) == {uid, other}
    await db_session.execute(text("update properties set base_price=200 where id=:id"), {"id": pid})
    history = (await client.get(BASE + "/property", params={"target": pid})).json()["history"]
    assert history[0]["action"] == "Price change"
    assert (await client.get(BASE + "/properties", params={"state": "Price changes"})).json()[
        "items"
    ][0]["id"] == pid


@pytest.mark.integration
@pytest.mark.asyncio
async def test_claim_skips_locked_campaign(test_engine):
    """Exercise two real transactions in an isolated test schema."""
    from uuid import uuid4

    from app.services.operations import claim_campaign

    schema = "claim_" + uuid4().hex
    async with test_engine.begin() as db:
        await db.execute(text(f"create schema {schema}"))
        await db.execute(
            text(f"create table {schema}.ops_campaign (id integer, status text, due timestamptz)")
        )
        await db.execute(text(f"insert into {schema}.ops_campaign values (1,'Scheduled',now())"))
    try:
        async with test_engine.begin() as first, test_engine.begin() as second:
            for conn in (first, second):
                await conn.execute(text(f"set local search_path to {schema}"))
            assert (await claim_campaign(first))[0]["id"] == 1
            assert await claim_campaign(second) == []
            await first.execute(text("update ops_campaign set status='Dispatching' where id=1"))
        async with test_engine.begin() as third:
            await third.execute(text(f"set local search_path to {schema}"))
            assert await claim_campaign(third) == []
    finally:
        async with test_engine.begin() as conn:
            await conn.execute(text(f"drop schema {schema} cascade"))
