"""Local tour evaluation. Only downscaled pixels reach a provider, never filenames or answers."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image
from pydantic import BaseModel

from app.services.tour_ai.assembly import _pose_image, doorway_analysis, make_doorway_graph
from app.services.tour_ai.geometry_links import link_pairs
from app.services.tour_ai.helpers import ROOM_TYPES
from app.services.tour_ai.scene_analysis import analyze_room
from app.services.tour_media.providers.pose import PosePanoInput, PoseProvider

ROOM_ALIASES = {
    **{room: room for room in ROOM_TYPES},
    "master_bedroom": "bedroom",
    "guest_bedroom": "bedroom",
    "kids_bedroom": "bedroom",
    "children_bedroom": "bedroom",
    "primary_bedroom": "bedroom",
    "bed_room": "bedroom",
    "living": "living_room",
    "living_dining": "living_room",
    "drawing_room": "living_room",
    "lounge": "living_room",
    "foyer": "entrance",
    "entry": "entrance",
    "entryway": "entrance",
    "office": "home_office",
    "study": "home_office",
    "study_room": "home_office",
    "utility": "laundry_room",
    "utility_room": "laundry_room",
    "attached_bathroom": "bathroom",
    "master_bathroom": "bathroom",
    "common_bathroom": "bathroom",
    "washroom": "bathroom",
    "toilet": "bathroom",
    "powder_room": "bathroom",
    "bath": "bathroom",
    "dining": "dining_room",
    "corridor": "hallway",
    "passage": "hallway",
    "store_room": "storage",
}
Link = tuple[str, str]


@dataclass(frozen=True)
class EvalProperty:
    identifier: str
    images: dict[str, Path]
    labels: dict[str, str]
    links: set[Link]


class EvalRow(BaseModel):
    property_id: str
    scenes: int
    scenes_labelled: int
    scenes_correct: int
    links_expected: int
    links_predicted: int
    links_correct: int
    predicted_types: dict[str, str]
    predicted_links: list[Link]


class EvalSummary(BaseModel):
    properties: int
    scenes_labelled: int
    room_type_accuracy: float | None
    link_precision: float | None
    link_recall: float | None
    link_f1: float | None
    provider: str
    pose_provider: str | None
    created_at: datetime


def truth_room_type(scene_id: str) -> str | None:
    key = re.sub(r"_\d+$", "", scene_id.strip().lower().replace("-", "_").replace(" ", "_"))
    return ROOM_ALIASES.get(key)


def _pair(a: str, b: str) -> Link:
    return (a, b) if a < b else (b, a)


def load_seed_property(path: Path) -> EvalProperty | None:
    """Load tour.json relative to one property. Refuse symlinks to other properties."""
    root = path.resolve()
    manifest = root / "tour.json"
    if not manifest.is_file():
        return None
    if not manifest.resolve().is_relative_to(root):
        raise ValueError("A tour file must be inside the property folder.")
    body = json.loads(manifest.read_text(encoding="utf-8"))
    scenes = body.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise ValueError(f"{root.name} needs a nonempty scenes array.")
    images = {}
    labels = {}
    links = set()
    for scene in scenes:
        key = scene["id"]
        if not isinstance(key, str) or not key or key in images:
            raise ValueError(f"{root.name} needs distinct scene ids.")
        raw = scene.get("image_url")
        if not isinstance(raw, str) or not raw or Path(raw).is_absolute():
            raise ValueError(f"Invalid image path in {root.name}.")
        image = (root / raw).resolve()
        if not image.is_relative_to(root) or not image.is_file():
            raise ValueError(f"Missing or invalid image in {root.name}.")
        images[key] = image
        if label := truth_room_type(key):
            labels[key] = label
        for edge in scene.get("hotspots") or []:
            target = edge.get("target_scene_id")
            if (
                edge.get("type") == "navigation"
                and isinstance(target, str)
                and target
                and target != key
            ):
                links.add(_pair(key, target))
    if any(a not in images or b not in images for a, b in links):
        raise ValueError(f"{root.name} contains a link to an unknown scene.")
    return EvalProperty(str(body.get("id") or root.name), images, labels, links)


def score_property(item: EvalProperty, room_types: dict[str, str], links: set[Link]) -> EvalRow:
    predicted = {_pair(a, b) for a, b in links if a != b}
    return EvalRow(
        property_id=item.identifier,
        scenes=len(item.images),
        scenes_labelled=len(item.labels),
        scenes_correct=sum(room_types.get(key) == label for key, label in item.labels.items()),
        links_expected=len(item.links),
        links_predicted=len(predicted),
        links_correct=len(item.links & predicted),
        predicted_types=room_types,
        predicted_links=sorted(predicted),
    )


def summarize(rows: list[EvalRow], *, provider: str, pose_provider: str | None) -> EvalSummary:
    """Compute micro-averages over labels and undirected links. Undefined scores are null."""
    labelled = sum(row.scenes_labelled for row in rows)
    correct = sum(row.scenes_correct for row in rows)
    expected = sum(row.links_expected for row in rows)
    predicted = sum(row.links_predicted for row in rows)
    matches = sum(row.links_correct for row in rows)
    return EvalSummary(
        properties=len(rows),
        scenes_labelled=labelled,
        room_type_accuracy=correct / labelled if labelled else None,
        link_precision=matches / predicted if predicted else None,
        link_recall=matches / expected if expected else None,
        link_f1=2 * matches / (predicted + expected) if predicted + expected else None,
        provider=provider,
        pose_provider=pose_provider,
        created_at=datetime.now(UTC),
    )


class FakeRoomProvider:
    """A fixed response to exercise the offline path. It sees no answer key."""

    async def complete_json(self, messages: Any, vision_input: Any) -> dict[str, Any]:
        return {"room_type": "bedroom", "suggested_title": "Room", "openings": []}


def _web_copy(path: Path) -> str:
    with Image.open(path) as im:
        im.thumbnail((4096, 2048), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "WEBP", quality=85, exif=b"")
        return base64.b64encode(buf.getvalue()).decode("ascii")


async def evaluate_property(
    item: EvalProperty, provider: Any, pose_provider: PoseProvider | None
) -> EvalRow:
    """Use opaque identifiers for the geometry model and strip metadata before analysis."""
    index = {f"scene_{i}": sid for i, sid in enumerate(item.images)}
    inputs = []
    room_types = {}
    doors = {}
    for key, sid in index.items():
        image = await asyncio.to_thread(_web_copy, item.images[sid])
        analysis = await analyze_room(provider, image, "image/webp")
        room_types[sid] = analysis["room_type"]
        if pose_provider is not None:
            inputs.append(PosePanoInput(key, await asyncio.to_thread(_pose_image, image)))
        else:
            doors[key] = await doorway_analysis(provider, image, "image/webp")
    if pose_provider is not None:
        pose = await asyncio.to_thread(pose_provider.estimate, inputs)
        if pose is None:
            raise ValueError("The selected pose provider returned no positions.")
        heights = sorted(v for v in (pose.camera_height or {}).values() if v > 0)
        ratio = 1.5 / heights[len(heights) // 2] if heights else 1.0
        scaled = {k: (ratio * x, ratio * y, ratio * z) for k, (x, y, z) in pose.positions.items()}
        links = {_pair(index[a], index[b]) for a, b in link_pairs(scaled)}
    else:
        graph = make_doorway_graph(doors)
        mapping = {node["id"]: index[node["key"]] for node in graph}
        links = {
            _pair(mapping[node["id"]], mapping[edge["target_scene_id"]])
            for node in graph
            for edge in node.get("hotspots", [])
        }
    return score_property(item, room_types, links)
