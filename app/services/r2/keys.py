"""R2 key layout for tour media (docs/tours-v2.md, "R2 key layout").

Every object of a tour sits under ``t/{prefix}/``. The prefix is 24 random
lowercase hex characters, stored on ``tours.storage_prefix`` on first use and
never changed. A tour without a prefix has no R2 objects.

Private bucket: ``originals/``, ``video/``, ``capture/``, ``plans/``,
``roomplan/``, ``frames/`` (client uploads) and ``jobs/{job_id}/`` (GPU job files).
Public bucket: ``scenes/{scene_id}/{rev}/`` (VR texture and tiles) and
``worlds/{world_id}/``.
"""

from __future__ import annotations

import re
import secrets

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.models.enums import TourUploadKind
from app.models.tours import Tour

PREFIX_BYTES = 12
UPLOAD_FOLDERS: dict[TourUploadKind, str] = {
    TourUploadKind.pano_original: "originals",
    TourUploadKind.video: "video",
    TourUploadKind.capture_log: "capture",
    TourUploadKind.floor_plan: "plans",
    TourUploadKind.roomplan: "roomplan",
    TourUploadKind.capture_frame: "frames",
}
_FOLDER_KINDS = {folder: kind for kind, folder in UPLOAD_FOLDERS.items()}

_PREFIX_RE = re.compile(r"[0-9a-f]{24}")
_EXT_RE = re.compile(r"[a-z0-9]{1,8}")
_UPLOAD_ID_RE = re.compile(r"[0-9a-f]{32}")
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_TOUR_KEY_RE = re.compile(r"t/(?P<prefix>[0-9a-f]{24})/(?P<folder>[a-z]+)/.+")
_UPLOAD_KEY_RE = re.compile(
    r"t/(?P<prefix>[0-9a-f]{24})/(?P<folder>[a-z]+)/[0-9a-f]{32}\.[a-z0-9]{1,8}"
)


def new_storage_prefix() -> str:
    """A new random tour prefix: 24 lowercase hex characters."""
    return secrets.token_hex(PREFIX_BYTES)


def is_storage_prefix(value: object) -> bool:
    return isinstance(value, str) and _PREFIX_RE.fullmatch(value) is not None


def _checked(pattern: re.Pattern[str], value: str, what: str) -> str:
    if not pattern.fullmatch(value) or ".." in value:
        raise ValueError(f"invalid {what}: {value!r}")
    return value


def tour_root(prefix: str) -> str:
    """``t/{prefix}/``: the folder that holds every object of one tour."""
    return f"t/{_checked(_PREFIX_RE, prefix, 'storage prefix')}/"


def upload_key(prefix: str, kind: TourUploadKind, upload_id: str, ext: str) -> str:
    """Key of a client upload. A capture log is always ``.zip``."""
    if kind is TourUploadKind.capture_log:
        ext = "zip"
    upload_id = _checked(_UPLOAD_ID_RE, upload_id, "upload id")
    ext = _checked(_EXT_RE, ext, "extension")
    return f"{tour_root(prefix)}{UPLOAD_FOLDERS[kind]}/{upload_id}.{ext}"


def job_key(prefix: str, job_id: str, name: str) -> str:
    """Key of a GPU job input or output in the private bucket."""
    return f"{tour_root(prefix)}jobs/{_checked(_ID_RE, job_id, 'job id')}/{_checked(_NAME_RE, name, 'name')}"


def scene_public_base(prefix: str, scene_id: str, rev: str) -> str:
    """Folder of the viewer files of one scene revision in the public bucket (no end slash)."""
    scene_id = _checked(_ID_RE, scene_id, "scene id")
    return f"{tour_root(prefix)}scenes/{scene_id}/{_checked(_ID_RE, rev, 'revision')}"


def world_key(prefix: str, world_id: str, name: str) -> str:
    """Key of a world file in the public bucket."""
    world_id = _checked(_ID_RE, world_id, "world id")
    return f"{tour_root(prefix)}worlds/{world_id}/{_checked(_NAME_RE, name, 'name')}"


def parse_tour_key(key: str) -> tuple[str, str] | None:
    """``(prefix, folder)`` of a key under ``t/{prefix}/{folder}/``, or ``None``."""
    match = _TOUR_KEY_RE.fullmatch(key)
    if match is None or ".." in key:
        return None
    return match["prefix"], match["folder"]


def parse_upload_key(key: str) -> tuple[str, TourUploadKind] | None:
    """``(prefix, kind)`` of a client upload key, or ``None`` when the key is not one.

    A capture log key must end in ``.zip``, as ``upload_key`` makes it.
    """
    match = _UPLOAD_KEY_RE.fullmatch(key)
    if match is None:
        return None
    kind = _FOLDER_KINDS.get(match["folder"])
    if kind is TourUploadKind.capture_log and not key.endswith(".zip"):
        return None
    return (match["prefix"], kind) if kind is not None else None


async def ensure_tour_storage_prefix(db: AsyncSession, tour: Tour) -> str:
    """The tour's storage prefix. Sets a new one when the tour has none. Does not commit.

    The ``UPDATE … WHERE storage_prefix IS NULL`` makes the first writer win:
    a second writer waits for the row lock, finds the prefix set, and writes
    nothing. Both then read the stored value.
    """
    if tour.storage_prefix:
        return tour.storage_prefix
    await db.execute(
        update(Tour)
        .where(Tour.id == tour.id, Tour.storage_prefix.is_(None))
        .values(storage_prefix=new_storage_prefix())
        .execution_options(synchronize_session=False)
    )
    prefix = (await db.execute(select(Tour.storage_prefix).where(Tour.id == tour.id))).scalar_one()
    if prefix is None:
        raise RuntimeError(f"tour {tour.id} has no storage prefix after the update")
    set_committed_value(tour, "storage_prefix", prefix)
    return str(prefix)


def public_key_from_url(url: str, base_url: str) -> str | None:
    """Take a key only from our exact base. Never fetch arbitrary URLs or private paths."""
    base = base_url.rstrip("/") + "/"
    if not base_url or not url.startswith(base):
        return None
    key = url[len(base) :]
    parsed = parse_tour_key(key)
    if not parsed or parsed[1] not in {"scenes", "worlds"}:
        return None
    parts = key.split("/")
    # A world needs an ID and a file. A scene needs an ID, a revision and
    # a file (or the tiles base used by a level manifest).
    if len(parts) < (5 if parsed[1] == "worlds" else 6):
        return None
    if not all(_NAME_RE.fullmatch(part) for part in parts):
        return None
    return key
