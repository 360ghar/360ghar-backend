"""Mobile recovery only ever returns the caller's exact, still-current plan."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.enums import TourUploadKind
from app.models.tours import AIJob, Tour
from app.services.r2 import keys
from app.services.r2.memory import InMemoryObjectStore
from app.services.tour_ai import parse_plan
from tests.api.test_plan_models import _plan, _tour
from tests.api.test_plan_models import act_as as act_as

pytestmark = pytest.mark.asyncio
KEY = {"Idempotency-Key": "roomplan-recovery-1"}


async def setup(db, user, monkeypatch):
    store = InMemoryObjectStore()
    monkeypatch.setattr(parse_plan, "get_object_store", lambda: store)
    tid = await _tour(db, user)
    tour = await db.get(Tour, tid)
    prefix = keys.new_storage_prefix()
    tour.storage_prefix = prefix
    await db.commit()
    key = keys.upload_key(prefix, TourUploadKind.roomplan, uuid4().hex, "json")
    await store.put_bytes(
        store.private_bucket, key, json.dumps(_plan()).encode(), content_type="application/json"
    )
    return f"/api/v1/tours/{tid}/plan-model", {"source": "roomplan", "input_key": key}, store


def conflict(result, code):
    assert result.status_code == 409, result.text
    assert result.json()["error"]["code"] == code, result.text


async def test_parse_confirm_recovery_owner_edit_and_changed_request(
    act_as, db_session, test_user, test_user_2, monkeypatch
):
    client, switch = act_as
    path, body, _ = await setup(db_session, test_user, monkeypatch)
    switch(test_user)

    async def parse(payload=body):
        return await client.post(path + "/parse", json=payload, headers=KEY)

    first = await parse()
    assert first.status_code == 200, first.text
    assert not first.json()["verified"] and not first.json()["verified_at"]
    assert (await parse()).json() == first.json()
    conflict(await parse({**body, "area_m2": 6}), "IDEMPOTENCY_KEY_CONFLICT")
    assert (
        len(
            (
                await db_session.scalars(
                    select(AIJob).where(AIJob.tour_id == first.json()["tour_id"])
                )
            ).all()
        )
        == 1
    )

    async def confirm(floor=0):
        return await client.post(
            path + "/confirm",
            headers=KEY,
            params={"floor_index": floor, "expected_updated_at": first.json()["updated_at"]},
        )

    confirmed = await confirm()
    assert confirmed.status_code == 200 and confirmed.json()["verified"], confirmed.text
    assert (await confirm()).json() == confirmed.json()
    conflict(await confirm(1), "IDEMPOTENCY_KEY_CONFLICT")
    conflict(await parse(), "PLAN_MODEL_CHANGED")
    changed = await client.put(
        path, json={"source": "roomplan", "plan": {**_plan(), "ceiling_height_m": 3.4}}
    )
    assert changed.status_code == 200
    conflict(await confirm(), "PLAN_MODEL_CHANGED")
    conflict(await parse(), "PLAN_MODEL_CHANGED")
    assert (await client.get(path)).json() == changed.json()
    await db_session.refresh(test_user_2)
    switch(test_user_2)
    assert (await parse()).status_code == 404
    assert (await confirm()).status_code == 404


async def test_parse_version_binding_and_running_failed_receipts(
    act_as, db_session, test_user, monkeypatch
):
    client, switch = act_as
    path, body, store = await setup(db_session, test_user, monkeypatch)
    switch(test_user)

    async def parse():
        return await client.post(path + "/parse", json=body, headers=KEY)

    response = await parse()
    assert response.status_code == 200, response.text
    await store.put_bytes(
        store.private_bucket, body["input_key"], b"{}", content_type="application/json"
    )
    conflict(await parse(), "PLAN_INPUT_CHANGED")
    tid = response.json()["tour_id"]
    for status in ("pending", "processing", "failed", "cancelled"):
        job = (await db_session.scalars(select(AIJob).where(AIJob.tour_id == tid))).one()
        job.status = status
        await db_session.commit()
        conflict(
            await parse(),
            "PLAN_PARSE_RUNNING" if status in ("pending", "processing") else "PLAN_MODEL_CHANGED",
        )


async def test_no_key_retains_create_only_semantics(act_as, db_session, test_user, monkeypatch):
    client, switch = act_as
    path, body, _ = await setup(db_session, test_user, monkeypatch)
    switch(test_user)
    first = await client.post(path + "/parse", json=body)
    assert first.status_code == 200, first.text
    conflict(await client.post(path + "/parse", json=body), "PLAN_MODEL_CHANGED")
    assert (await client.post(path + "/confirm")).status_code == 200


async def test_replay_preserves_pre_furniture_receipts(act_as, db_session, test_user, monkeypatch):
    from hashlib import sha256

    from app.models.tour_v2 import PlanModel, TourRequestKey

    client, switch = act_as
    path, body, _ = await setup(db_session, test_user, monkeypatch)
    switch(test_user)
    first = await client.post(path + "/parse", json=body, headers=KEY)
    assert first.status_code == 200
    tid = first.json()["tour_id"]
    row = (await db_session.scalars(select(PlanModel).where(PlanModel.tour_id == tid))).one()
    job = (await db_session.scalars(select(AIJob).where(AIJob.tour_id == tid))).one()
    legacy = {k: v for k, v in row.plan.items() if k != "furniture"}
    row.plan = legacy
    await db_session.flush()
    await db_session.refresh(row)
    from app.schemas.tour import PlanModelResponse

    receipt = PlanModelResponse.model_validate(row).model_dump(mode="json")
    receipt["plan"].pop("furniture")
    job.result = receipt
    await db_session.commit()
    assert (await client.post(path + "/parse", json=body, headers=KEY)).status_code == 200
    result = await client.post(path + "/confirm", headers=KEY)
    assert result.status_code == 200
    confirmation = result.json()
    confirmation["plan"].pop("furniture")
    digest = sha256(json.dumps(confirmation, sort_keys=True).encode()).hexdigest()[:36]
    assert digest == await db_session.scalar(
        select(TourRequestKey.resource_id).where(TourRequestKey.scope == f"plan-confirm/{tid}")
    )
    assert (await client.post(path + "/confirm", headers=KEY)).json() == result.json()
