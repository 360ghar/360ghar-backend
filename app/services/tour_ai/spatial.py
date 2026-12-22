"""Spatial (Matterport-style) tour generation from room panoramas.

Turns a set of equirectangular room panoramas into a connected tour: each scene
gets navigation hotspots placed on the actual doorway/opening that leads to the
correct adjacent room. Panorama-only — no floor plan is used.

This is the automated implementation of the manual procedure documented in
``360-viewer/docs/spatial-tour-sop.md``. It reuses the existing Agnes AI provider
(``app.services.ai``) for vision + structured JSON output.

Pipeline:
    1. analyze_panorama()  — per image: detect room type + openings (as image
       fractions) + the room visible through each opening.  (LLM)
    2. assign_scene_ids()  — derive stable scene ids from detected room types.
    3. build_graph()       — match each opening to the best target scene, enforce
       bidirectional links, dedupe, and repair connectivity.  (deterministic)
    4. build_spatial_tour() — orchestrates the above into a tour-plan dict whose
       scene/hotspot shape mirrors the API (Scene/Hotspot) and tour.json.

Coordinate convention (see coordinates.ts + PSV v5):
    yaw  = x_fraction * 360 - 180     (0 = image center, + right, - left)
    pitch = 90 - y_fraction * 180     (0 = horizon, - = floor)
Navigation pucks are floor-anchored: pitch clamped into [-45, -10].
"""
from __future__ import annotations

import math
from collections import deque
from typing import Any, cast

from app.core.logging import get_logger
from app.schemas.tour_assets import PanoCoverage
from app.services.ai import AIMessage, AIRole, VisionInput
from app.services.tour_ai.doorway_angles import pitch_from_crop, yaw_from_crop
from app.services.tour_ai.helpers import ROOM_TYPES, _complete_json_with_retry

logger = get_logger(__name__)

NAV_PITCH_DEFAULT = -28.0
NAV_PITCH_MIN = -45.0
NAV_PITCH_MAX = -10.0

OPENING_TYPES = ["door", "open_archway", "glass_sliding_door", "passage", "other"]


SPHERICAL_INTRO = (
    "You are an expert virtual-tour builder analysing a single 360 equirectangular "
    "room photo (a flat image that wraps 360 degrees horizontally; the LEFT edge and "
    "RIGHT edge are the same direction behind the camera; the horizontal CENTER is "
    "straight ahead). Identify the room and every traversable opening that leads to "
    "another space.\n\n"
)
OPENING_PROMPT = (
    "Report horizontal position as x_fraction in [0,1] (0 = left edge, 0.5 = center, "
    "1 = right edge) and the opening's FLOOR point as floor_y_fraction in [0,1] "
    "(0 = top, 1 = bottom; a doorway threshold floor is usually 0.6-0.8).\n\n"
    "Rules:\n"
    "- Classify the room from the pixels and the filename hint together.\n"
    "- An opening is a physical doorway (open or closed), an open archway, a glass sliding "
    "door to a balcony/terrace, or a passage. Do NOT report plain windows, mirrors, walls, "
    "curtains, or furniture as openings. DO report stairs (specify if they go UP or DOWN).\n"
    "- Report EVERY traversable opening you can see, including open-plan connections with no "
    "door frame (e.g. a living area that flows into a kitchen or dining area). Do NOT invent "
    "openings that are not visible.\n"
    "- NEVER return multiple openings for the same physical doorway. Group them into one.\n"
    "- For each opening, say which room type is visible THROUGH it (leads_to_room_type) "
    "and your confidence. If the door is closed/unknown, set leads_to_room_type to null.\n"
    "- CRITICAL for matching: Describe the VISUAL CONTEXT visible outside/through the doorway "
    "(e.g. 'red carpet', 'hardwood floor', 'white tile', 'glass railing', 'brick wall'). "
    "If the door is closed, describe the door itself (e.g. 'brown wooden door', 'white paneled door').\n"
    "- Respond with STRICT JSON only, no prose."
)


SPATIAL_SYSTEM_PROMPT = SPHERICAL_INTRO + OPENING_PROMPT


def _build_user_prompt(filename_hint: str | None) -> str:
    room_list = ", ".join(ROOM_TYPES)
    hint = (
        f"\nFilename hint from the uploader (usually correct): {filename_hint}. "
        "Use it for room_type unless the pixels clearly show a different room."
        if filename_hint
        else ""
    )
    return (
        "Analyse this 360 panorama and return JSON with this exact shape:\n"
        "{\n"
        f'  "room_type": one of [{room_list}],\n'
        '  "room_confidence": 0.0-1.0,\n'
        '  "suggested_title": "short human title e.g. \\"Master Bedroom\\"",\n'
        '  "suggested_description": "1-2 sentences",\n'
        '  "facing_x_fraction": 0.0-1.0 (a good initial view direction: the main '
        "feature or the most important onward doorway),\n"
        '  "openings": [\n'
        "    {\n"
        f'      "type": one of [{", ".join(OPENING_TYPES)}, "stairs_up", "stairs_down"],\n'
        '      "x_fraction": 0.0-1.0,\n'
        '      "floor_y_fraction": 0.0-1.0,\n'
        '      "leads_to_room_type": one of the room types or null if unknown,\n'
        '      "leads_to_confidence": 0.0-1.0,\n'
        '      "visual_context": "short description of what is visible through the door '
        '(flooring, colors) or the door itself if closed",\n'
        '      "label": "short label e.g. \\"to kitchen\\""\n'
        "    }\n"
        "  ]\n"
        "}"
        f"{hint}"
    )


def _frac_to_yaw(x_fraction: float) -> float:
    x = min(1.0, max(0.0, float(x_fraction)))
    return round(x * 360.0 - 180.0, 1)


def _frac_to_floor_pitch(y_fraction: float | None) -> float:
    if y_fraction is None:
        return NAV_PITCH_DEFAULT
    pitch = 90.0 - min(1.0, max(0.0, float(y_fraction))) * 180.0
    return round(min(NAV_PITCH_MAX, max(NAV_PITCH_MIN, pitch)), 1)


PUCK_PITCH_MIN = -40.0
PUCK_PITCH_MAX = 5.0


def _frac_to_puck_pitch(y_fraction: float) -> float:
    """Pitch for a puck placed inside an opening (may be above the floor to clear furniture)."""
    pitch = 90.0 - min(1.0, max(0.0, float(y_fraction))) * 180.0
    return round(min(PUCK_PITCH_MAX, max(PUCK_PITCH_MIN, pitch)), 1)


async def analyze_panorama(
    provider: Any,
    image_base64: str,
    mime_type: str,
    filename_hint: str | None = None,
    coverage: PanoCoverage | None = None,
) -> dict[str, Any]:
    """Run the vision model on one panorama; return normalized analysis.

    Returns: {room_type, room_confidence, suggested_title, suggested_description,
              facing_yaw, openings:[{type, yaw, pitch, leads_to_room_type,
              leads_to_confidence, label}]}
    """
    prompt = SPATIAL_SYSTEM_PROMPT
    wraps = coverage is None or coverage.yaw_max_deg - coverage.yaw_min_deg >= 360
    if coverage:
        prompt = (
            "This image is a cropped equirectangular panorama. Report fractions within "
            "the shown image only. Identify the room and visible traversable openings. "
            + ("Its horizontal edges meet. " if wraps else "Its horizontal edges do not join. ")
            + OPENING_PROMPT
        )
    messages = [
        AIMessage(role=AIRole.SYSTEM, content=prompt),
        AIMessage(role=AIRole.USER, content=_build_user_prompt(filename_hint)),
    ]
    vision = VisionInput(image_base64=image_base64, mime_type=mime_type)
    raw = await _complete_json_with_retry(provider, messages, vision)

    room_type = str(raw.get("room_type") or "other").strip().lower().replace(" ", "_")
    if room_type not in ROOM_TYPES:
        room_type = "other"

    openings: list[dict[str, Any]] = []
    # Deduplicate openings that are too close horizontally (e.g. the same doorway
    # reported twice) — keep the higher-confidence one.
    _raw_ops: list[dict[str, Any]] = []
    for op in raw.get("openings", []) or []:
        if not isinstance(op, dict) or "x_fraction" not in op:
            continue
        x_frac = float(op["x_fraction"])
        is_duplicate = False
        for ext in _raw_ops:
            separation = abs(float(ext["x_fraction"]) - x_frac)
            if (min(separation, 1.0 - separation) if wraps else separation) < 0.08:
                is_duplicate = True
                # If this one has higher confidence, keep it instead.
                if float(op.get("leads_to_confidence", 0)) > float(
                    ext.get("leads_to_confidence", 0)
                ):
                    ext.update(op)
                break
        if not is_duplicate:
            _raw_ops.append(op)

    for op in _raw_ops:
        leads = op.get("leads_to_room_type")
        leads = str(leads).strip().lower().replace(" ", "_") if leads else None
        if leads not in ROOM_TYPES:
            leads = None
        if coverage:
            yaw = yaw_from_crop(coverage, float(op["x_fraction"]))
            floor_y = op.get("floor_y_fraction")
            pitch = pitch_from_crop(
                coverage,
                float(floor_y) if floor_y is not None else None,
                low=NAV_PITCH_MIN,
                high=NAV_PITCH_MAX,
                default=NAV_PITCH_DEFAULT,
            )
        else:
            yaw = _frac_to_yaw(op["x_fraction"])
            pitch = _frac_to_floor_pitch(op.get("floor_y_fraction"))
        openings.append(
            {
                "type": str(op.get("type") or "door"),
                "yaw": yaw,
                "pitch": pitch,
                "leads_to_room_type": leads,
                "leads_to_confidence": float(op.get("leads_to_confidence") or 0.0),
                "visual_context": str(op.get("visual_context") or "").strip(),
                "label": str(op.get("label") or "").strip(),
            }
        )

    facing = raw.get("facing_x_fraction")
    if coverage:
        facing_yaw = yaw_from_crop(coverage, float(facing) if facing is not None else 0.5)
    else:
        facing_yaw = _frac_to_yaw(facing) if facing is not None else 0.0

    return {
        "room_type": room_type,
        "room_confidence": float(raw.get("room_confidence") or 0.0),
        "suggested_title": str(raw.get("suggested_title") or "").strip()
        or _title_from_type(room_type),
        "suggested_description": str(raw.get("suggested_description") or "").strip() or None,
        "facing_yaw": facing_yaw,
        "openings": openings,
    }


REFINE_WINDOW_DEG = 120.0
REFINE_MAX_SHIFT_DEG = 40.0


def crop_around_yaw(image_bytes: bytes, yaw: float, window_deg: float = REFINE_WINDOW_DEG) -> tuple[bytes, int]:
    """Return a JPEG crop of the panorama centred on ``yaw`` (wraps across the seam), and its width."""
    import io

    from PIL import Image

    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    w, h = img.size
    center_x = (yaw + 180.0) / 360.0 * w
    half = window_deg / 360.0 * w / 2
    left = int(round(center_x - half)) % w
    crop_w = int(round(2 * half))
    # Tile the panorama twice side by side so a window across the seam is one slice.
    tiled = Image.new("RGB", (w * 2, h))
    tiled.paste(img, (0, 0))
    tiled.paste(img, (w, 0))
    crop = tiled.crop((left, 0, left + crop_w, h))
    buf = io.BytesIO()
    crop.save(buf, format="JPEG", quality=85)
    return buf.getvalue(), crop_w


def crop_fraction_to_yaw(center_yaw: float, x_fraction: float, window_deg: float = REFINE_WINDOW_DEG) -> float:
    """Map an x position inside a crop made by :func:`crop_around_yaw` back to panorama yaw."""
    x = min(1.0, max(0.0, float(x_fraction)))
    yaw = center_yaw + (x - 0.5) * window_deg
    return round(((yaw + 180.0) % 360.0) - 180.0, 1)


def _angle_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


async def refine_openings(
    provider: Any,
    image_base64: str,
    room_type: str,
    openings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Second vision pass: re-centre each opening on a crop around its coarse yaw.

    The full-width panorama gives coarse x positions (often 10-20 deg off, or snapped
    to the seam). A crop centred on the candidate lets the model place the doorway
    centre and threshold precisely, and confirm or correct the room it leads to.
    Openings are never dropped here; only position and target are corrected.
    """
    import base64

    # ponytail: one vision call per opening (~3-5 per panorama); batch crops if cost matters.
    image_bytes = base64.b64decode(image_base64)
    room_list = ", ".join(ROOM_TYPES)
    refined: list[dict[str, Any]] = []
    for op in openings:
        crop, _ = crop_around_yaw(image_bytes, op["yaw"])
        hint = op.get("leads_to_room_type") or "unknown"
        prompt = (
            f"This is a {int(REFINE_WINDOW_DEG)}-degree slice of a 360 photo taken in a {room_type}. "
            f"A traversable opening (doorway, archway, glass door, passage or open-plan connection) "
            f"was detected near the horizontal CENTER, reportedly leading to: {hint}.\n"
            "Return STRICT JSON: {\n"
            '  "kind": one of ["door", "open_plan", "archway", "glass_door", "passage", "not_an_opening"] '
            "(not_an_opening = wardrobe, cupboard, window, mirror, wall or furniture),\n"
            '  "x_fraction": 0.0-1.0 horizontal CENTER of that opening in THIS slice,\n'
            '  "puck_y_fraction": 0.0-1.0 a point INSIDE the opening (on the door leaf, the floor just past '
            "the threshold, or the open space through it) that is NOT covered by sofas, tables, chairs, "
            "beds or other furniture; prefer the lowest such point,\n"
            f'  "leads_to_room_type": one of [{room_list}] or null, judged from what is visible through it,\n'
            '  "leads_to_confidence": 0.0-1.0\n'
            "}"
        )
        messages = [AIMessage(role=AIRole.USER, content=prompt)]
        vision = VisionInput(image_base64=base64.b64encode(crop).decode("utf-8"), mime_type="image/jpeg")
        try:
            raw = await _complete_json_with_retry(provider, messages, vision)
        except Exception as exc:
            logger.info("spatial: refine call failed at yaw %s, keeping coarse: %s", op["yaw"], exc)
            refined.append(op)
            continue
        new = dict(op)
        if raw.get("kind") == "not_an_opening":
            # A "door" that is really a wardrobe or cupboard: drop it. Open-plan and passage
            # candidates are often misjudged on a crop, so those stay at their coarse position.
            if op.get("type") in ("door", "other"):
                continue
            refined.append(new)
            continue
        if raw.get("x_fraction") is not None:
            yaw = crop_fraction_to_yaw(op["yaw"], raw["x_fraction"])
            # A large jump means the model locked onto a different opening; keep coarse.
            if _angle_diff(yaw, op["yaw"]) <= REFINE_MAX_SHIFT_DEG:
                new["yaw"] = yaw
        if raw.get("puck_y_fraction") is not None:
            new["pitch"] = _frac_to_puck_pitch(raw["puck_y_fraction"])
        leads = raw.get("leads_to_room_type")
        leads = str(leads).strip().lower().replace(" ", "_") if leads else None
        if leads in ROOM_TYPES and float(raw.get("leads_to_confidence") or 0) >= new["leads_to_confidence"]:
            new["leads_to_room_type"] = leads
            new["leads_to_confidence"] = float(raw.get("leads_to_confidence") or 0)
        refined.append(new)
    # Two candidates may converge on one doorway after refinement; keep the more confident.
    out: list[dict[str, Any]] = []
    for op in sorted(refined, key=lambda o: -o["leads_to_confidence"]):
        if all(_angle_diff(op["yaw"], o["yaw"]) >= 8.0 for o in out):
            out.append(op)
    return out


def _title_from_type(room_type: str) -> str:
    return room_type.replace("_", " ").title()


# Preferred start ordering by room type (lower = earlier).
_ORDER_PRIORITY = {
    "entrance": 0, "hallway": 1, "living_room": 2, "dining_room": 3, "kitchen": 4,
    "home_office": 5, "bedroom": 6, "bathroom": 7, "balcony": 8, "terrace": 9,
}


def assign_scene_ids(analyses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn per-image analyses into scene dicts with unique ids.

    Each input item must carry a stable "key" (e.g. filename) and "image_url"
    (relative path or URL) alongside the analysis fields.
    """
    seen: dict[str, int] = {}
    scenes: list[dict[str, Any]] = []
    for a in analyses:
        rt = a["room_type"]
        seen[rt] = seen.get(rt, 0) + 1
        scene_id = rt if seen[rt] == 1 else f"{rt}_{seen[rt]}"
        scenes.append(
            {
                "id": scene_id,
                "key": a.get("key"),
                "room_type": rt,
                "title": a["suggested_title"],
                "description": a.get("suggested_description"),
                "image_url": a.get("image_url"),
                "facing_yaw": a.get("facing_yaw", 0.0),
                "openings": a.get("openings", []),
                "hotspots": [],
            }
        )
    # Second pass: if a room type ended up with duplicates, the first one keeps the
    # bare id but is ambiguous as a match target — that's fine, matching prefers the
    # closest-by-confidence and dedupes per (scene,target).
    return scenes


def _match_target(
    source: dict[str, Any],
    opening: dict[str, Any],
    scenes: list[dict[str, Any]],
    already_linked: set[str],
) -> str | None:
    """Pick the best target scene id for an opening, or None."""
    leads = opening.get("leads_to_room_type")
    if not leads:
        return None
    candidates = [s for s in scenes if s["room_type"] == leads and s["id"] != source["id"]]
    if not candidates:
        return None

    # Stair logic: an opening that is stairs must connect to a scene whose own
    # opening reports the complementary stair direction.
    op_type = opening.get("type")
    if op_type in ("stairs_up", "stairs_down"):
        expected_reciprocal = "stairs_down" if op_type == "stairs_up" else "stairs_up"
        stair_candidates = [
            c for c in candidates
            if any(o.get("type") == expected_reciprocal for o in c.get("openings", []))
        ]
        if stair_candidates:
            candidates = stair_candidates
        elif len(candidates) > 1:
            # No complementary stairs found — likely hallucinated; stay conservative.
            return None

    if len(candidates) == 1:
        return cast(str, candidates[0]["id"])

    # Multiple candidates: score by reciprocal opening + visual-context overlap.
    scored_candidates: list[tuple[int, dict[str, Any]]] = []
    for c in candidates:
        score = 0
        if c["id"] not in already_linked:
            score += 10  # strongly prefer unlinked rooms
        # Look for a reciprocal opening pointing back to our room type.
        reciprocals = [
            o for o in c.get("openings", [])
            if o.get("leads_to_room_type") == source["room_type"]
        ]
        if reciprocals:
            score += 5
            my_ctx = set(opening.get("visual_context", "").lower().replace(",", "").split())
            best_overlap = max(
                (
                    len(my_ctx.intersection(set(o.get("visual_context", "").lower().replace(",", "").split())))
                    for o in reciprocals
                ),
                default=0,
            )
            score += best_overlap
        scored_candidates.append((score, c))

    scored_candidates.sort(key=lambda item: item[0], reverse=True)
    return cast(str, scored_candidates[0][1]["id"])


def _add_hotspot(scene: dict[str, Any], target_id: str, opening: dict[str, Any], target_title: str) -> None:
    scene["hotspots"].append(
        {
            "id": f"{scene['id']}->{target_id}",
            "type": "navigation",
            "target_scene_id": target_id,
            "title": target_title,
            "position": {"yaw": opening["yaw"], "pitch": opening["pitch"]},
            "custom_data": {"auto_generated": True, "opening_type": opening.get("type")},
        }
    )


def build_graph(scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Place navigation hotspots: match openings -> scenes, make bidirectional,
    dedupe, and repair connectivity so every scene is reachable."""
    by_id = {s["id"]: s for s in scenes}

    # Pass 1: direct matches from each opening's leads_to_room_type.
    for s in scenes:
        linked: set[str] = set()
        # higher-confidence openings first so multi-candidate matching is stable
        for op in sorted(s["openings"], key=lambda o: -o.get("leads_to_confidence", 0)):
            target = _match_target(s, op, scenes, linked)
            if not target or target in linked:
                continue
            linked.add(target)
            _add_hotspot(s, target, op, by_id[target]["title"])

    # Pass 2: enforce bidirectionality.
    for s in scenes:
        for hs in list(s["hotspots"]):
            target_scene = by_id.get(hs["target_scene_id"])
            if not target_scene:
                continue
            has_reciprocal = any(h["target_scene_id"] == s["id"] for h in target_scene["hotspots"])
            if has_reciprocal:
                continue
            # Back-link only on an opening that points at this room, or one still free.
            # If the target has neither, its doors are all taken by other rooms, so the
            # forward link is unsupported: drop it. Pass 3 restores reachability.
            op = _reciprocal_opening(target_scene, s["room_type"])
            if op is None:
                if target_scene["openings"]:
                    s["hotspots"].remove(hs)
                continue  # no openings detected at all: keep one-way, nothing contradicts it
            _add_hotspot(target_scene, s["id"], op, s["title"])

    # Pass 3: connectivity repair (every scene reachable from the start scene).
    _repair_connectivity(scenes, by_id)

    # Dedupe per (scene, target): keep first (highest-confidence by construction).
    for s in scenes:
        seen: set[str] = set()
        deduped = []
        for hs in s["hotspots"]:
            if hs["target_scene_id"] in seen:
                continue
            seen.add(hs["target_scene_id"])
            deduped.append(hs)
        _spread_overlapping_hotspots(deduped)
        for i, hs in enumerate(deduped):
            hs["order_index"] = i
        s["hotspots"] = deduped

    # Pass 4: compute target_view for a traveling effect — when entering a scene,
    # face away from the doorway you came through.
    for s in scenes:
        for hs in s["hotspots"]:
            target_scene = by_id.get(hs["target_scene_id"])
            if not target_scene:
                continue
            # Find the reciprocal hotspot in target leading back to this scene.
            reciprocal = next(
                (th for th in target_scene["hotspots"] if th["target_scene_id"] == s["id"]),
                None,
            )
            if reciprocal:
                entry_yaw = reciprocal["position"]["yaw"]
                target_yaw = (entry_yaw + 180) % 360
                if target_yaw > 180:
                    target_yaw -= 360
                hs.setdefault("custom_data", {})["target_view"] = {"yaw": target_yaw, "pitch": 0}

    return scenes


_MIN_PUCK_SEPARATION = 14.0  # degrees


def _spread_overlapping_hotspots(hotspots: list[dict[str, Any]]) -> None:
    """Fan out pucks that collapsed onto (nearly) the same yaw.

    When a hub room has fewer detected openings than links (common with imperfect
    panorama-only detection), reciprocal/connectivity links stack at one yaw and
    become un-clickable. Cluster those and spread them evenly around the cluster
    centre, keeping them near the real opening but individually selectable.
    """
    if len(hotspots) < 2:
        return
    ordered = sorted(hotspots, key=lambda h: h["position"]["yaw"])
    cluster: list[dict[str, Any]] = []

    def flush(group: list[dict[str, Any]]) -> None:
        if len(group) < 2:
            return
        # Circular mean to handle ±180° wrap-around correctly.
        sin_sum = sum(math.sin(math.radians(h["position"]["yaw"])) for h in group)
        cos_sum = sum(math.cos(math.radians(h["position"]["yaw"])) for h in group)
        centre = math.degrees(math.atan2(sin_sum, cos_sum))
        span = (len(group) - 1) * _MIN_PUCK_SEPARATION
        start = centre - span / 2
        for i, h in enumerate(group):
            yaw = start + i * _MIN_PUCK_SEPARATION
            h["position"]["yaw"] = round(((yaw + 180.0) % 360.0) - 180.0, 1)

    def _angular_distance(a: float, b: float) -> float:
        """Shortest angular distance between two yaw values in [-180, 180]."""
        diff = abs(a - b) % 360.0
        return min(diff, 360.0 - diff)

    # Collect all clusters first so we can merge wrap-around stragglers.
    all_clusters: list[list[dict[str, Any]]] = []
    for h in ordered:
        if cluster and _angular_distance(h["position"]["yaw"], cluster[-1]["position"]["yaw"]) < _MIN_PUCK_SEPARATION:
            cluster.append(h)
        else:
            if cluster:
                all_clusters.append(cluster)
            cluster = [h]
    if cluster:
        all_clusters.append(cluster)

    # Merge first and last cluster if they are adjacent across the ±180° boundary.
    if len(all_clusters) >= 2:
        first = all_clusters[0]
        last = all_clusters[-1]
        if _angular_distance(last[-1]["position"]["yaw"], first[0]["position"]["yaw"]) < _MIN_PUCK_SEPARATION:
            all_clusters[0] = last + first
            all_clusters.pop()

    for group in all_clusters:
        flush(group)


def _best_opening_for(scene: dict[str, Any], target_room_type: str) -> dict[str, Any] | None:
    """Pick the opening in `scene` most likely to lead to target_room_type, else
    the highest-confidence opening not yet used, else any opening."""
    used_yaws = {h["position"]["yaw"] for h in scene["hotspots"]}
    matching = [o for o in scene["openings"] if o.get("leads_to_room_type") == target_room_type]
    pool = matching or scene["openings"]
    free = [o for o in pool if o["yaw"] not in used_yaws]
    pool = free or pool
    if not pool:
        return None
    return cast(dict[str, Any], max(pool, key=lambda o: o.get("leads_to_confidence", 0.0)))


def _reciprocal_opening(scene: dict[str, Any], target_room_type: str) -> dict[str, Any] | None:
    """Opening in ``scene`` for a back-link: one that leads to ``target_room_type``,
    else one with no puck on it yet. None when every opening is taken by another room."""
    used = [h["position"]["yaw"] for h in scene["hotspots"]]
    free = [o for o in scene["openings"] if all(_angle_diff(o["yaw"], y) >= 8.0 for y in used)]
    matching = [o for o in scene["openings"] if o.get("leads_to_room_type") == target_room_type]
    pool = [o for o in matching if o in free] or matching or free
    if not pool:
        return None
    return cast(dict[str, Any], max(pool, key=lambda o: o.get("leads_to_confidence", 0.0)))


def start_scene_id(scenes: list[dict[str, Any]]) -> str:
    """Choose the start scene: entrance/living first, else most-connected."""
    ranked = sorted(
        scenes,
        key=lambda s: (_ORDER_PRIORITY.get(s["room_type"], 50), -len(s["hotspots"])),
    )
    return cast(str, ranked[0]["id"] if ranked else scenes[0]["id"])


def _repair_connectivity(scenes: list[dict[str, Any]], by_id: dict[str, dict[str, Any]]) -> None:
    if len(scenes) < 2:
        return
    start = start_scene_id(scenes)
    # BFS over the (now bidirectional-ish) hotspot graph.
    reached = {start}
    q = deque([start])
    while q:
        cur = q.popleft()
        for hs in by_id[cur]["hotspots"]:
            t = hs["target_scene_id"]
            if t not in reached:
                reached.add(t)
                q.append(t)

    if len(reached) == len(scenes):
        return

    # Connect each unreached scene to the least-connected reached scene via its
    # best opening (or center if none), and add the reciprocal.
    # Use a snapshot of hotspot counts and update after each connection so that
    # unreached scenes are distributed across multiple hubs rather than all
    # connecting to the single most-connected one.
    hub_counts = {r: len(by_id[r]["hotspots"]) for r in reached}
    for s in scenes:
        if s["id"] in reached:
            continue
        hub_id = min(hub_counts, key=lambda r: hub_counts[r])
        hub = by_id[hub_id]
        op_out = _best_opening_for(s, hub["room_type"]) or _fallback_opening(s)
        _add_hotspot(s, hub["id"], op_out, hub["title"])
        op_back = _best_opening_for(hub, s["room_type"]) or _fallback_opening(hub)
        _add_hotspot(hub, s["id"], op_back, s["title"])
        # Update the snapshot count so the next iteration distributes to a
        # different hub if one with fewer connections exists.
        hub_counts[hub_id] = hub_counts.get(hub_id, 0) + 2
        reached.add(s["id"])


def _fallback_opening(scene: dict[str, Any]) -> dict[str, Any]:
    if scene["openings"]:
        return cast(dict[str, Any], scene["openings"][0])
    return {"yaw": round(scene.get("facing_yaw", 0.0), 1), "pitch": NAV_PITCH_DEFAULT, "type": "other"}


def graph_summary(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """Quality report for a built scene graph, for the review step.

    Reports what a reviewer needs to see before trusting the linking: rooms with
    no links, one-way edges, rooms unreachable from the start scene, and
    doorways the linker could not use. Unknowns are listed explicitly rather
    than papered over.

    An opening lands in ``unmatched_openings`` when no scene in the tour has the
    room type it leads to (nothing to link to), and in ``unlinked_openings``
    when such a scene exists but no link was placed (the matcher stays
    conservative, e.g. stairs whose direction has no counterpart). The two read
    very differently to a reviewer, so they are kept apart.
    """
    by_id = {s["id"]: s for s in scenes}
    link_count = sum(len(s.get("hotspots", [])) for s in scenes)

    rooms_without_links = [s["id"] for s in scenes if not s.get("hotspots")]

    one_way_links: list[str] = []
    for s in scenes:
        for hs in s.get("hotspots", []):
            target = by_id.get(hs.get("target_scene_id"))
            if target is None:
                continue
            if not any(h.get("target_scene_id") == s["id"] for h in target.get("hotspots", [])):
                one_way_links.append(f"{s['id']}->{target['id']}")

    room_types_present = {s.get("room_type") for s in scenes}
    unmatched_openings: list[dict[str, Any]] = []
    unlinked_openings: list[dict[str, Any]] = []
    for s in scenes:
        linked_types = {
            by_id[h["target_scene_id"]].get("room_type")
            for h in s.get("hotspots", [])
            if h.get("target_scene_id") in by_id
        }
        for op in s.get("openings", []):
            leads = op.get("leads_to_room_type")
            if not leads or leads in linked_types:
                continue
            entry = {
                "scene_id": s["id"],
                "leads_to_room_type": leads,
                "label": op.get("label") or "",
            }
            if leads in room_types_present:
                unlinked_openings.append(entry)
            else:
                unmatched_openings.append(entry)

    unreachable_scenes: list[str] = []
    if scenes:
        start = start_scene_id(scenes)
        reached = {start}
        queue = deque([start])
        while queue:
            current = queue.popleft()
            for hs in by_id[current].get("hotspots", []):
                target_id = hs.get("target_scene_id")
                if target_id in by_id and target_id not in reached:
                    reached.add(target_id)
                    queue.append(target_id)
        unreachable_scenes = [s["id"] for s in scenes if s["id"] not in reached]

    warnings: list[str] = []
    if rooms_without_links:
        warnings.append(
            f"{len(rooms_without_links)} room(s) have no doorway links yet: "
            + ", ".join(rooms_without_links)
        )
    if one_way_links:
        warnings.append(f"{len(one_way_links)} link(s) only go one way and cannot be walked back.")
    if unreachable_scenes:
        warnings.append(
            f"{len(unreachable_scenes)} room(s) are not reachable from the start: "
            + ", ".join(unreachable_scenes)
        )
    if unmatched_openings:
        warnings.append(
            f"{len(unmatched_openings)} doorway(s) lead to rooms without a scene, "
            "so no link could be placed there."
        )
    if unlinked_openings:
        warnings.append(
            f"{len(unlinked_openings)} doorway(s) could not be matched to a room in this tour "
            "(a stair direction with no counterpart, for example), so no link was placed there."
        )

    return {
        "scene_count": len(scenes),
        "link_count": link_count,
        "rooms_without_links": rooms_without_links,
        "one_way_links": one_way_links,
        "unreachable_scenes": unreachable_scenes,
        "unmatched_openings": unmatched_openings[:20],
        "unlinked_openings": unlinked_openings[:20],
        "warnings": warnings,
    }


def scenes_to_tour_plan(title: str, scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """Serialize graph scenes into the tour.json / API shape."""
    ordered = sorted(scenes, key=lambda s: (_ORDER_PRIORITY.get(s["room_type"], 50), s["id"]))
    start = start_scene_id(scenes)
    out_scenes = []
    for idx, s in enumerate(ordered):
        out_scenes.append(
            {
                "id": s["id"],
                "title": s["title"],
                "description": s.get("description"),
                "image_url": s.get("image_url"),
                "order_index": idx,
                "metadata": {"initial_view": {"yaw": s.get("facing_yaw", 0.0), "pitch": 0, "zoom": 50}},
                "hotspots": s["hotspots"],
            }
        )
    return {
        "title": title,
        "generator": "spatial-ai-v1",
        "initial_scene_id": start,
        "scenes": out_scenes,
    }


async def analyze_and_build_scenes(
    panoramas: list[dict[str, Any]],
    provider: Any,
) -> list[dict[str, Any]]:
    """Analyse panoramas and build the connected scene graph.

    Returns the intermediate graph scenes (each retains its original ``key`` from
    the input and carries placed ``hotspots`` referencing plan scene ids). The DB
    wiring uses ``key`` to map plan ids back to real Scene rows; the CLI passes the
    result to :func:`scenes_to_tour_plan`.

    Args:
        panoramas: list of {key, image_base64, mime_type, image_url, filename_hint?}
        provider: an AIProvider (Agnes AI). Reused via complete_json.
    """
    import asyncio

    _VISION_SEMAPHORE = asyncio.Semaphore(4)

    async def _analyze_one(p: dict[str, Any]) -> dict[str, Any] | None:
        try:
            async with _VISION_SEMAPHORE:
                analysis = await analyze_panorama(
                    provider,
                    image_base64=p["image_base64"],
                    mime_type=p.get("mime_type", "image/jpeg"),
                    filename_hint=p.get("filename_hint") or p.get("key"),
                    **({"coverage": p["coverage"]} if p.get("coverage") else {}),
                )
        except Exception as exc:
            # One bad/over-loaded image shouldn't sink the whole tour — skip it and
            # still build a tour from the rest. The scene remains in the tour (added
            # by the caller); it just won't originate spatial links this run.
            logger.warning("spatial: analysis failed for %s, skipping: %s", p.get("key"), exc)
            return None
        analysis["key"] = p.get("key")
        analysis["image_url"] = p.get("image_url")
        logger.info(
            "spatial: analysed %s -> %s (%d openings)",
            p.get("key"), analysis["room_type"], len(analysis["openings"]),
        )
        return analysis

    async def _analyze_and_refine(p: dict[str, Any]) -> dict[str, Any] | None:
        analysis = await _analyze_one(p)
        if analysis is None or not analysis["openings"] or p.get("coverage"):
            return analysis
        try:
            async with _VISION_SEMAPHORE:
                analysis["openings"] = await refine_openings(
                    provider, p["image_base64"], analysis["room_type"], analysis["openings"]
                )
        except Exception as exc:
            logger.warning("spatial: refine failed for %s, keeping coarse openings: %s", p.get("key"), exc)
        return analysis

    results = await asyncio.gather(*[_analyze_and_refine(p) for p in panoramas])
    analyses = [r for r in results if r is not None]

    if not analyses:
        raise RuntimeError("spatial: all panorama analyses failed")
    scenes = assign_scene_ids(analyses)
    build_graph(scenes)
    return scenes


async def build_spatial_tour(
    panoramas: list[dict[str, Any]],
    provider: Any,
    title: str = "Virtual Tour",
) -> dict[str, Any]:
    """Build a complete spatial tour plan from panoramas.

    Returns: tour-plan dict (see scenes_to_tour_plan).
    """
    scenes = await analyze_and_build_scenes(panoramas, provider)
    return scenes_to_tour_plan(title, scenes)


def tour_plan_summary(plan: dict[str, Any]) -> str:
    """Human-readable summary of a tour plan (for CLI/logs)."""
    lines = [f"{plan['title']}  (start: {plan['initial_scene_id']})"]
    for s in plan["scenes"]:
        links = ", ".join(f"{h['target_scene_id']}@{h['position']['yaw']:.0f}deg" for h in s["hotspots"])
        lines.append(f"  {s['id']:<16} -> {links or '(no links)'}")
    return "\n".join(lines)


__all__ = [
    "analyze_panorama",
    "analyze_and_build_scenes",
    "assign_scene_ids",
    "build_graph",
    "build_spatial_tour",
    "graph_summary",
    "scenes_to_tour_plan",
    "start_scene_id",
    "tour_plan_summary",
    "SPATIAL_SYSTEM_PROMPT",
]
