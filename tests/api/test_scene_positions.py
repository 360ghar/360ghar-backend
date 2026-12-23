"""An owner's corrections move only links that still follow the inferred layout."""

from uuid import uuid4

import pytest

from app.models.enums import HotspotAutoSource, HotspotType
from app.models.tours import Hotspot
from tests.api.test_tour_v2_fields import _scene, _tour

pytestmark = pytest.mark.asyncio


def at(x, z, estimated=True):
    return {"x": x, "y": 0, "z": z, "estimated": estimated}


@pytest.mark.parametrize("partial", [True, False])
async def test_put_positions_confirms_and_recomputes_geometry_only(
    user_client, db_session, test_user, partial
):
    tour = await _tour(db_session, test_user)
    a = await _scene(db_session, tour, position_m=at(0, 0), heading_deg=0)
    b = await _scene(db_session, tour, position_m=at(0, 2))
    if partial:
        a.assets = {
            "coverage": {
                "yaw_min_deg": -30,
                "yaw_max_deg": 30,
                "pitch_min_deg": -10,
                "pitch_max_deg": 10,
                "estimated": True,
            }
        }
    links = []
    for source in [
        HotspotAutoSource.geometry,
        HotspotAutoSource.manual,
        None,
        HotspotAutoSource.llm,
    ]:
        h = Hotspot(
            id=str(uuid4()),
            scene_id=a.id,
            target_scene_id=b.id,
            type=HotspotType.navigation,
            auto_source=source,
            order_index=len(links),
            position={"yaw": 10, "pitch": -5},
        )
        db_session.add(h)
        links.append(h)
    await db_session.commit()
    url = f"/api/v1/tours/{tour.id}/scene-positions"
    result = await user_client.put(
        url,
        json={
            "items": [
                {"scene_id": b.id, "x": 2, "y": 0, "z": 0, "heading_deg": 180, "floor_index": 2}
            ]
        },
    )
    assert result.status_code == 200, result.text
    item = result.json()["items"][0]
    assert item["scene_id"] == b.id and item["position_m"] == at(2, 0, False)
    assert item["heading_deg"] == 180 and item["floor_index"] == 2
    for link in links:
        await db_session.refresh(link)
    assert links[0].position["yaw"] == pytest.approx(30 if partial else 90)
    assert links[0].position["pitch"] == pytest.approx(-10 if partial else -36.87, abs=0.01)
    assert all(h.position == {"yaw": 10, "pitch": -5} for h in links[1:])


async def test_confirm_all_estimated_and_ignore_scenes_without_estimates(
    user_client, db_session, test_user
):
    tour = await _tour(db_session, test_user)
    a = await _scene(db_session, tour, position_m=at(1, 1))
    b = await _scene(db_session, tour, position_m=at(0, -1))
    c = await _scene(db_session, tour)
    url = f"/api/v1/tours/{tour.id}/scene-positions/confirm"
    first = await user_client.post(url, json={"scene_ids": [a.id]})
    assert first.status_code == 200, first.text
    await db_session.refresh(a)
    assert not a.position_m["estimated"] and b.position_m["estimated"]
    all_items = await user_client.post(url, json={})
    assert all_items.status_code == 200, all_items.text
    await db_session.refresh(b)
    assert not b.position_m["estimated"] and c.position_m is None


async def test_foreign_scene_or_owner_is_404_and_nothing_written(
    user_client, db_session, test_user, test_user_2
):
    own = await _tour(db_session, test_user)
    other = await _tour(db_session, test_user_2)
    a = await _scene(db_session, own, position_m=at(0, 0))
    b = await _scene(db_session, other)
    await db_session.commit()
    payload = {"items": [{"scene_id": s.id, "x": 1, "y": 0, "z": 0} for s in (a, b)]}
    for tour in [own, other]:
        url = f"/api/v1/tours/{tour.id}/scene-positions"
        response = await user_client.put(url, json=payload)
        assert response.status_code == 404, response.text
        assert (
            await user_client.post(url + "/confirm", json={"scene_ids": [a.id, b.id]})
        ).status_code == 404
    await db_session.refresh(a)
    assert a.position_m == at(0, 0)


async def test_rejects_bad_coordinates_and_duplicate_ids(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user)
    a = await _scene(db_session, tour)
    url = f"/api/v1/tours/{tour.id}/scene-positions"
    item = {"scene_id": a.id, "x": 1, "y": 0, "z": 0}
    for items in (
        [],
        [item, item],
        [{**item, "x": 1001}],
        [{**item, "heading_deg": 360}],
        [{**item, "estimated": True}],
    ):
        assert (await user_client.put(url, json={"items": items})).status_code == 422
