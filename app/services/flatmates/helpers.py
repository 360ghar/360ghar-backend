"""Shared helpers for the flatmates service package."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import FlatmatesProfileStatus, ListingGenderPreference, UserMatchStatus
from app.models.properties import Property
from app.models.social import UserBlock, UserMatch
from app.models.users import User
from app.utils.geo import wkt_point

logger = get_logger(__name__)

# A match in one of these states is closed: no match, conversation or message until it reopens.
# Unmatch never reopens. A block reopens only after an unblock and a new like from both users.
CLOSED_MATCH_STATUSES = (UserMatchStatus.unmatched, UserMatchStatus.blocked)


def _canonical_pair(user_id: int, other_user_id: int) -> tuple[int, int]:
    return (user_id, other_user_id) if user_id < other_user_id else (other_user_id, user_id)


def live_listing_predicate() -> Any:
    """SQL predicate: the listing is approved. A missing moderation_status reads as pending_review."""
    return (
        func.coalesce(
            Property.listing_preferences["moderation_status"].as_string(),
            "pending_review",
        )
        == "live"
    )


def _flatmates_preferences(user: User) -> dict[str, Any]:
    if not isinstance(user.preferences, dict):
        return {}
    raw = user.preferences.get("flatmates")
    return raw if isinstance(raw, dict) else {}


# ---------------------------------------------------------------------------
# Profile and Peer Builders
# ---------------------------------------------------------------------------


def age_bucket_for_age(age: int | None) -> str | None:
    """Map an exact age to a privacy bucket, or None when the age is unknown.

    Exact ages are never exposed on peer payloads; clients only receive the bucket.
    """
    if age is None:
        return None
    if age <= 24:
        return "18-24"
    if age <= 30:
        return "25-30"
    if age <= 35:
        return "31-35"
    if age <= 40:
        return "36-40"
    if age <= 45:
        return "41-45"
    return "46+"


def resolve_profile_age(user: User) -> int | None:
    """Resolve the user's flatmates age for filtering and bucketing.

    Resolution order: preferences.flatmates.age (the display-age store) →
    the denormalized flatmates_age column → age derived from date_of_birth.
    """
    prefs = _flatmates_preferences(user)
    raw_age = prefs.get("age")
    if isinstance(raw_age, int):
        return raw_age
    if isinstance(raw_age, float):
        return int(raw_age)
    if isinstance(raw_age, str) and raw_age.isdigit():
        return int(raw_age)
    if user.flatmates_age is not None:
        return user.flatmates_age
    if user.date_of_birth is None:
        return None
    today = datetime.now(UTC).date()
    born = user.date_of_birth.date() if hasattr(user.date_of_birth, "date") else user.date_of_birth
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def _profile_profession(prefs: dict[str, Any]) -> str | None:
    raw = prefs.get("profession")
    return str(raw).strip() if raw is not None and str(raw).strip() else None


def _profile_gender(prefs: dict[str, Any]) -> str | None:
    raw = prefs.get("gender")
    return str(raw).strip() if raw is not None and str(raw).strip() else None


# Profiles saved before the shared enum used these values. "other" has no listing
# equivalent and reads as unset.
_LEGACY_GENDER_PREFERENCE = {"no_preference": "any", "male_only": "male", "female_only": "female"}
_GENDER_PREFERENCE_VALUES = {member.value for member in ListingGenderPreference}


def _profile_gender_preference(prefs: dict[str, Any]) -> str | None:
    raw = prefs.get("gender_preference")
    if raw is None:
        return None
    value = _LEGACY_GENDER_PREFERENCE.get(str(raw).strip(), str(raw).strip())
    return value if value in _GENDER_PREFERENCE_VALUES else None


def _profile_non_negotiables(prefs: dict[str, Any]) -> list[str]:
    raw = prefs.get("non_negotiables")
    if not isinstance(raw, list):
        return []
    return [str(value) for value in raw if str(value).strip()]


def _compatibility_result(current_user: User | None, peer: User) -> dict[str, Any]:
    """Compatibility result used to populate peer match fields."""
    from app.services.flatmates.compatibility import calculate_compatibility

    return calculate_compatibility(current_user, peer)


def _build_profile_payload(user: User) -> dict[str, Any]:
    prefs = _flatmates_preferences(user)
    profile_age = resolve_profile_age(user)
    return {
        "id": user.id,
        "full_name": user.full_name,
        "email": user.email,
        "phone": user.phone,
        "profile_image_url": user.profile_image_url,
        "mode": user.flatmates_mode,
        "profile_status": user.flatmates_profile_status or FlatmatesProfileStatus.draft,
        "onboarding_completed": user.flatmates_onboarding_completed,
        "bio": user.flatmates_bio,
        "age": profile_age,
        "profession": _profile_profession(prefs),
        "budget_min": user.flatmates_budget_min,
        "budget_max": user.flatmates_budget_max,
        "move_in_timeline": user.flatmates_move_in_timeline,
        "city": user.flatmates_city,
        "locality": user.flatmates_locality,
        "sleep_schedule": user.flatmates_sleep_schedule,
        "cleanliness": user.flatmates_cleanliness,
        "food_habits": user.flatmates_food_habits,
        "smoking": user.flatmates_smoking,
        "drinking": user.flatmates_drinking,
        "native_place": user.native_place,
        "linkedin_url": user.linkedin_url,
        "age_bucket": age_bucket_for_age(profile_age),
        "guests_policy": user.flatmates_guests_policy,
        "work_style": user.flatmates_work_style,
        "gender": _profile_gender(prefs),
        "gender_preference": _profile_gender_preference(prefs),
        "preferences": prefs,
        "last_active_at": user.flatmates_last_active_at,
    }


def _peer_display_name(user: User) -> str | None:
    """Full name, or the first name only when the user set hide_last_name in privacy settings."""
    raw_privacy = getattr(user, "privacy_settings", None)
    privacy = raw_privacy if isinstance(raw_privacy, dict) else {}
    name = user.full_name
    parts = name.split() if name else []
    if parts and privacy.get("hide_last_name") is True:
        return parts[0]
    return name


def _build_peer_payload(
    user: User,
    current_user: User | None = None,
    property_obj: Property | None = None,
) -> dict[str, Any]:
    prefs = _flatmates_preferences(user)
    payload: dict[str, Any] = {
        "id": user.id,
        "full_name": _peer_display_name(user),
        "profile_image_url": user.profile_image_url,
        "mode": user.flatmates_mode,
        "city": user.flatmates_city,
        "locality": user.flatmates_locality,
        # Exact age is intentionally NOT exposed on peer payloads (privacy
        # decision) — clients get the derived age_bucket instead.
        "age_bucket": age_bucket_for_age(resolve_profile_age(user)),
        "profession": _profile_profession(prefs),
        "bio": user.flatmates_bio,
        "budget_min": user.flatmates_budget_min,
        "budget_max": user.flatmates_budget_max,
        "move_in_timeline": user.flatmates_move_in_timeline,
        "sleep_schedule": user.flatmates_sleep_schedule,
        "cleanliness": user.flatmates_cleanliness,
        "food_habits": user.flatmates_food_habits,
        "smoking": user.flatmates_smoking,
        "drinking": user.flatmates_drinking,
        "native_place": user.native_place,
        "linkedin_url": user.linkedin_url,
        "guests_policy": user.flatmates_guests_policy,
        "work_style": user.flatmates_work_style,
        "gender": _profile_gender(prefs),
        "gender_preference": _profile_gender_preference(prefs),
        "non_negotiables": _profile_non_negotiables(prefs),
        "has_pets": str(prefs.get("pets", "")).strip().lower()
        in {"have_pets", "has_pets", "yes", "true"},
        "party_habit": (
            str(prefs["parties_at_home"]) if prefs.get("parties_at_home") is not None else None
        ),
        "match_percentage": None,
        "top_matches": [],
    }

    if current_user is not None and current_user.id != user.id:
        compat = _compatibility_result(current_user, user)
        payload["match_percentage"] = compat["percentage"]
        payload["top_matches"] = compat["top_match_chips"]

    if property_obj is not None:
        payload["listing"] = _build_peer_listing(property_obj)

    return payload


def _build_peer_listing(property_obj: Property) -> dict[str, Any]:
    """Listing summary for a room-poster peer. Validated by PeerListingSummary."""
    # Build image_urls from the related PropertyImage rows (already eager-loaded).
    image_urls: list[str] = []
    for img in getattr(property_obj, "images", []) or []:
        if img and getattr(img, "image_url", None):
            image_urls.append(img.image_url)
    # Fallback: if no related images, but main_image_url is set, expose it as a single-item list.
    if not image_urls and property_obj.main_image_url:
        image_urls = [property_obj.main_image_url]

    amenities: list[str] = []
    for pa in getattr(property_obj, "property_amenities", []) or []:
        amenity = getattr(pa, "amenity", None)
        if amenity and getattr(amenity, "title", None):
            amenities.append(amenity.title)

    listing_prefs = (
        property_obj.listing_preferences
        if isinstance(property_obj.listing_preferences, dict)
        else {}
    )
    sharing_type = listing_prefs.get("sharing_type")
    return {
        "property_id": property_obj.id,
        "title": property_obj.title,
        "main_image_url": property_obj.main_image_url,
        "image_urls": image_urls,
        "monthly_rent": property_obj.monthly_rent,
        "security_deposit": property_obj.security_deposit,
        "maintenance_charges": property_obj.maintenance_charges,
        "available_from": (
            property_obj.available_from.date() if property_obj.available_from is not None else None
        ),
        "room_type": str(sharing_type) if sharing_type is not None else None,
        "bedrooms": property_obj.bedrooms,
        "bathrooms": property_obj.bathrooms,
        "balconies": property_obj.balconies,
        "area_sqft": property_obj.area_sqft,
        "floor_number": property_obj.floor_number,
        "total_floors": property_obj.total_floors,
        "city": property_obj.city,
        "locality": property_obj.locality,
        "sub_locality": property_obj.sub_locality,
        "landmark": property_obj.landmark,
        "latitude": property_obj.latitude,
        "longitude": property_obj.longitude,
        "features": [str(feature) for feature in property_obj.features or []],
        "amenities": amenities,
        "video_tour_url": property_obj.video_tour_url,
        "virtual_tour_url": property_obj.virtual_tour_url,
    }


def _build_property_context(property_obj: Property | None) -> dict[str, Any] | None:
    if property_obj is None:
        return None
    return {
        "id": property_obj.id,
        "title": property_obj.title,
        "locality": property_obj.locality,
        "city": property_obj.city,
        "monthly_rent": property_obj.monthly_rent,
        "main_image_url": property_obj.main_image_url,
        "owner_name": property_obj.owner_name,
        "owner_image_url": None,
    }


async def _is_blocked(db: AsyncSession, user_id: int, other_user_id: int) -> bool:
    stmt = select(UserBlock.id).where(
        or_(
            and_(
                UserBlock.blocker_user_id == user_id,
                UserBlock.blocked_user_id == other_user_id,
            ),
            and_(
                UserBlock.blocker_user_id == other_user_id,
                UserBlock.blocked_user_id == user_id,
            ),
        )
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none() is not None


async def _pair_match_status(
    db: AsyncSession, user_id: int, other_user_id: int
) -> UserMatchStatus | None:
    """Status of the canonical pair's UserMatch row, or None when the pair has no row."""
    user_one_id, user_two_id = _canonical_pair(user_id, other_user_id)
    return (
        await db.execute(
            select(UserMatch.status).where(
                UserMatch.user_one_id == user_one_id,
                UserMatch.user_two_id == user_two_id,
            )
        )
    ).scalar_one_or_none()


async def _is_closed_match(db: AsyncSession, user_id: int, other_user_id: int) -> bool:
    """Return True when the pair's UserMatch row is unmatched or blocked.

    A request cannot reopen a closed pair. An unmatch is final. A block ends only through
    an unblock followed by a new like from both users (matching._reopen_blocked_pair).
    """
    return await _pair_match_status(db, user_id, other_user_id) in CLOSED_MATCH_STATUSES


def _notification_type(row: dict[str, Any]) -> str:
    data: dict[str, Any] = row.get("data") or {}
    raw_meta = data.get("_meta")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    return str(meta.get("type_key") or data.get("type") or data.get("type_key") or "general")


def _notification_reference_id(row: dict[str, Any]) -> int | None:
    data = row.get("data") or {}
    for key in ("reference_id", "conversation_id", "property_id", "visit_id", "listing_id"):
        raw = data.get(key)
        if raw is None:
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _serialize_flatmate_notification(row: dict[str, Any]) -> dict[str, Any]:
    data = row.get("data") or {}
    return {
        "id": str(row.get("id")),
        "type": _notification_type(row),
        "title": row.get("title") or "Notification",
        "body": row.get("body") or "",
        "is_read": bool(data.get("is_read") or data.get("read_at")),
        "reference_id": _notification_reference_id(row),
        "route": data.get("route") or data.get("deep_link"),
        "created_at": row.get("created_at"),
    }


async def _ensure_match(
    db: AsyncSession,
    *,
    user_id: int,
    other_user_id: int,
    context_property_id: int | None = None,
) -> UserMatch:
    """Atomically upsert a UserMatch row for the canonical user pair.

    A mutual like can race from both sides; the unique index on the canonical
    pair is used as the conflict target for a single atomic upsert.
    """
    user_one_id, user_two_id = _canonical_pair(user_id, other_user_id)
    now = utc_now()
    insert_stmt = pg_insert(UserMatch).values(
        user_one_id=user_one_id,
        user_two_id=user_two_id,
        context_property_id=context_property_id,
        status=UserMatchStatus.active,
        updated_at=now,
    )
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=["user_one_id", "user_two_id"],
        # A closed pair stays closed here. A blocked pair reopens only in matching._reopen_blocked_pair.
        where=UserMatch.status.not_in(CLOSED_MATCH_STATUSES),
        set_={
            "status": UserMatchStatus.active,
            "updated_at": now,
            "context_property_id": func.coalesce(
                insert_stmt.excluded.context_property_id,
                UserMatch.context_property_id,
            ),
        },
    ).returning(UserMatch.id)
    match_id = (await db.execute(stmt)).scalar_one_or_none()
    if match_id is None:
        # The conflict row is closed (unmatched or blocked), so the upsert wrote nothing.
        # Return it unchanged.
        match_id = (
            await db.execute(
                select(UserMatch.id).where(
                    UserMatch.user_one_id == user_one_id,
                    UserMatch.user_two_id == user_two_id,
                )
            )
        ).scalar_one()
    match = await db.get(UserMatch, match_id)
    if match is None:
        raise RuntimeError("Failed to load user match")
    return match


async def geocode_listing(db: AsyncSession, property_id: int, *, moved: bool = False) -> None:
    """Best-effort geocoding for a listing. Uses Google Maps Geocoding API if configured.

    ``moved`` means the address changed and no new coordinates came with it: the stored point is
    of the old address. It is replaced, or cleared when the new address has no result.
    """
    import os

    api_key = os.getenv("GOOGLE_MAPS_API_KEY")
    if not api_key:
        return

    stmt = select(Property).where(Property.id == property_id)
    prop = (await db.execute(stmt)).scalar_one_or_none()
    if prop is None:
        return
    if not moved and prop.latitude is not None and prop.longitude is not None:
        if prop.location is None:
            prop.location = wkt_point(prop.longitude, prop.latitude)
            await db.flush()
        return

    address_parts = [prop.full_address, prop.sub_locality, prop.locality, prop.city, prop.state]
    address = ", ".join(p for p in address_parts if p)
    point = await _geocode(address, api_key) if address else None
    if point is None and not moved:
        return
    prop.latitude, prop.longitude = point or (None, None)
    prop.location = wkt_point(point[1], point[0]) if point else None
    await db.flush()


async def _geocode(address: str, api_key: str) -> tuple[float, float] | None:
    """The (latitude, longitude) of an address, or None when there is no answer."""
    try:
        from app.core.http import get_general_client

        client = get_general_client()
        resp = await client.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={"address": address, "key": api_key},
            timeout=10.0,
        )
        results = resp.json().get("results")
        if results:
            loc = results[0]["geometry"]["location"]
            return loc["lat"], loc["lng"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Property geocoding failed (best-effort): %s", exc, exc_info=True)
    return None
