"""Only the owner can set the map anchor. Viewers get the three public numbers."""

from __future__ import annotations

import pytest

from app.models.enums import TourStatus, TourVisibility
from app.schemas.tour import TourWorldCreate
from tests.api.test_tour_worlds import _IMG, _body, _tour
from tests.api.test_tour_worlds import act_as as act_as

pytestmark = pytest.mark.asyncio


async def test_owner_get_and_patch(act_as, db_session, test_user, test_user_2):
    client, switch = act_as
    tour = await _tour(
        db_session,
        test_user,
        status=TourStatus.published,
        visibility=TourVisibility.public,
        scene_urls=(_IMG,),
    )
    route = f"/api/v1/tours/{tour}"
    public = f"/api/v1/public/tours/{tour}?track=false"
    switch(None)
    assert (await client.get(public)).json()["location"] is None
    switch(test_user)
    assert (await client.get(route + "/location")).json() == {"location": None}
    anchor = {"latitude": 28.46, "longitude": 77.02, "heading_deg": 268.5}
    fields = {
        **anchor,
        "latitude": 28.46123,
        "longitude": 77.02123,
        "altitude_m": 215.3,
        "accuracy_m": 8,
        "heading_accuracy_deg": 10.4,
        "address": "Private location",
        "postal_code": "122001",
    }
    changed = await client.patch(route + "/location", json=fields)
    assert changed.status_code == 200, changed.text
    location = changed.json()["location"]
    assert location["source"] == "owner" and location["updated_at"]
    assert fields.items() <= location.items()
    assert (await client.get(route)).json()["location"] == location
    switch(test_user_2)
    assert (await client.get(route)).json()["location"] == anchor
    assert (await client.get(route + "/location")).status_code == 404
    assert (await client.patch(route + "/location", json=anchor)).status_code == 404
    switch(None)
    assert (await client.get(public)).json()["location"] == anchor
    switch(test_user)
    response = await client.patch(route + "/location", json={"latitude": None, "longitude": None})
    assert response.json()["location"]["heading_deg"] == 268.5
    switch(None)
    assert (await client.get(public)).json()["location"] is None


@pytest.mark.parametrize(
    "fields",
    [
        {"latitude": 20},
        {"longitude": 0},
        {"latitude": None, "longitude": 0},
        {"latitude": 0, "longitude": 181},
        {"latitude": -91, "longitude": 0},
        {"accuracy_m": -1},
        {"heading_deg": 360},
        {"heading_deg": -1},
        {"heading_accuracy_deg": -1},
        {"postal_code": "1" * 21},
        {"city": "a" * 101},
        {"source": "exif"},
        {},
    ],
)
async def test_owner_patch_rejects_invalid_fields(user_client, db_session, test_user, fields):
    tour = await _tour(db_session, test_user)
    assert (
        await user_client.patch(f"/api/v1/tours/{tour}/location", json=fields)
    ).status_code == 422


@pytest.mark.parametrize("status", ["pending", "processing", "failed", "ready"])
async def test_manual_world_accepts_only_ready(user_client, db_session, test_user, status):
    tour = await _tour(db_session, test_user)
    response = await user_client.post(f"/api/v1/tours/{tour}/worlds", json=_body(status=status))
    assert response.status_code == (201 if status == "ready" else 422), response.text
    schema = TourWorldCreate.model_json_schema()["properties"]["status"]
    assert schema["const"] == "ready" and schema["default"] == "ready"


@pytest.mark.parametrize("cleared", [True, False])
async def test_original_gps_stays_private_after_clearing_or_moving_marker(
    act_as, db_session, test_user, test_user_2, cleared
):
    from tests.api.test_tour_v2_fields import _scene, _tour

    client, switch = act_as
    tour = await _tour(db_session, test_user, published=True)
    gps = {"latitude": 28.46123, "longitude": 77.03012}
    original = {"gps": gps, "exif": {"GPSInfo": gps, "serial": "private-camera"}}
    await _scene(
        db_session,
        tour,
        scene_metadata={**original, "room_type": "living_room"},
        processing_error="private-worker-details",
    )
    route = f"/api/v1/tours/{tour.id}"
    public = f"/api/v1/public/tours/{tour.id}"
    switch(test_user)
    assert (await client.patch(route + "/location", json=gps)).status_code == 200
    marker = {"latitude": 28.47, "longitude": 77.01}
    patch = {"latitude": None, "longitude": None} if cleared else marker
    changed = await client.patch(route + "/location", json=patch)
    assert changed.status_code == 200, changed.text

    for viewer, path in ((test_user_2, route), (None, public)):
        switch(viewer)
        for target, key in ((path + "/scenes", "items"), (path, "scenes")):
            response = await client.get(target)
            assert response.status_code == 200, response.text
            body = response.json()
            scene = body[key][0]
            assert scene["scene_metadata"]["room_type"] == "living_room"
            assert scene["scene_metadata"].get("gps") is None
            assert scene["scene_metadata"].get("exif") is None
            assert scene.get("processing_error") is None
            assert "private-camera" not in response.text
            assert "28.46123" not in response.text
            if key == "scenes":
                assert body["location"] == (None if cleared else {**marker, "heading_deg": None})

    switch(test_user)
    owner = (await client.get(route + "/scenes")).json()["items"][0]
    assert original.items() <= owner["scene_metadata"].items()
    assert owner["processing_error"] == "private-worker-details"
