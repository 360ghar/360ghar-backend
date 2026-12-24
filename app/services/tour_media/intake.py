"""Classify one panorama. The worker repeats all header checks on the original."""

from __future__ import annotations

import io
import math
import re
import warnings
from dataclasses import asdict, dataclass
from typing import Any, Literal
from xml.etree import ElementTree

import numpy as np
import pi_heif
from PIL import Image

from app.schemas.tour_assets import PanoCoverage
from app.services.image_processing import extract_exif
from app.services.tour_media.tiles import MAX_SOURCE_WIDTH

PROBE_BYTES = 262144
PARTIAL_ASSUMED_VFOV_DEG = 65
MAX_AREA = MAX_SOURCE_WIDTH * (MAX_SOURCE_WIDTH // 2)
INSTA_MESSAGE = "Export as 360 photo from the Insta360 app first"
NOT_PANO = "Upload a 2:1 equirectangular panorama or a panoramic crop."
FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "HEIF": "image/heic"}
_NAMESPACE = "{http://ns.google.com/photos/1.0/panorama/}"
_FIELDS = (
    "FullPanoWidthPixels",
    "FullPanoHeightPixels",
    "CroppedAreaImageWidthPixels",
    "CroppedAreaImageHeightPixels",
    "CroppedAreaLeftPixels",
    "CroppedAreaTopPixels",
)
pi_heif.register_heif_opener()


class IntakeError(ValueError):
    """The owner needs to export another file. A job retry cannot fix this file."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def check_filename(filename: str | None) -> None:
    if filename and filename.rstrip().lower().endswith((".insp", ".insv")):
        raise IntakeError("INSTA360_EXPORT_REQUIRED", INSTA_MESSAGE)


@dataclass(frozen=True)
class GPanoInfo:
    full_width: int | None = None
    full_height: int | None = None
    width: int | None = None
    height: int | None = None
    left: int | None = None
    top: int | None = None
    heading: float | None = None
    pitch: float | None = None
    roll: float | None = None


@dataclass(frozen=True)
class IntakeInfo:
    kind: Literal["full", "partial"]
    source: Literal["aspect", "gpano"]
    coverage: PanoCoverage | None = None
    gpano: GPanoInfo | None = None
    gps: dict[str, float] | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "coverage": self.coverage.model_dump() if self.coverage else None,
        }

    def metadata(self) -> dict[str, Any]:
        details: dict[str, Any] = {"kind": self.kind, "source": self.source}
        output: dict[str, Any] = {"intake": details}
        if self.gpano:
            details["gpano"] = {k: v for k, v in asdict(self.gpano).items() if v is not None}
            if self.gpano.heading is not None:
                output["compass_heading_deg"] = self.gpano.heading
        if self.coverage:
            output["covered_yaw_deg"] = [self.coverage.yaw_min_deg, self.coverage.yaw_max_deg]
            output["covered_pitch_deg"] = [self.coverage.pitch_min_deg, self.coverage.pitch_max_deg]
        return output


@dataclass(frozen=True)
class HeaderProbe:
    info: IntakeInfo | None
    gps: dict[str, float]
    camera: dict[str, str]


def find_xmp(head: bytes) -> bytes | None:
    """Read a complete XML packet only. A worker can also use the decoder's XMP block."""
    head = head[:PROBE_BYTES]
    for name in (b"x:xmpmeta", b"xmpmeta", b"rdf:RDF"):
        start = head.find(b"<" + name)
        if start >= 0:
            marker = b"</" + name + b">"
            end = head.find(marker, start)
            if end >= 0:
                return head[start : end + len(marker)]
    return None


def parse_gpano(packet: bytes | None) -> GPanoInfo | None:
    if not packet or len(packet) > PROBE_BYTES or b"\x00" in packet or b"<!" in packet:
        return None
    try:
        root = ElementTree.fromstring(packet.decode("utf-8"))
    except (ElementTree.ParseError, UnicodeError, ValueError):
        return None
    values: dict[str, str] = {}
    for node in root.iter():
        for key, value in (*node.attrib.items(), (node.tag, node.text)):
            if key.startswith(_NAMESPACE) and value:
                values[key[len(_NAMESPACE) :]] = value.strip()
    if not values:
        return None
    if values.get("ProjectionType", "equirectangular").lower() != "equirectangular":
        raise IntakeError("NOT_A_PANORAMA", NOT_PANO)
    heading = None
    if "PoseHeadingDegrees" in values:
        try:
            degrees = float(values["PoseHeadingDegrees"])
            if math.isfinite(degrees) and 0 <= degrees <= 360:
                heading = degrees % 360
        except ValueError:
            pass

    def angle(name: str, limit: int) -> float | None:
        try:
            value = float(values[name])
        except (KeyError, ValueError):
            return None
        return value if -limit <= value <= limit else None

    pitch = angle("PosePitchDegrees", 90)
    roll = angle("PoseRollDegrees", 180)
    if not any(k in values for k in _FIELDS):
        return GPanoInfo(heading=heading, pitch=pitch, roll=roll)
    if not all(re.fullmatch(r"[0-9]{1,8}", values.get(k, "")) for k in _FIELDS):
        raise IntakeError("NOT_A_PANORAMA", "The GPano crop is incomplete or invalid.")
    fw, fh, cw, ch, left, top = (int(values[k]) for k in _FIELDS)
    return GPanoInfo(fw, fh, cw, ch, left, top, heading=heading, pitch=pitch, roll=roll)


def _gpano_coverage(width: int, height: int, gp: GPanoInfo) -> PanoCoverage | None:
    fw, fh, cw, ch = gp.full_width or 0, gp.full_height or 0, gp.width or 0, gp.height or 0
    left, top = gp.left or 0, gp.top or 0
    # A resized export can keep the original GPano distances. The aspect must still agree.
    if (
        min(fw, fh, cw, ch) <= 0
        or abs(fw - 2 * fh) > 0.02 * fh
        or cw > fw
        or ch > fh
        or not 0 <= left <= fw - cw
        or not 0 <= top <= fh - ch
        or abs(width * ch - height * cw) > 0.01 * max(width * ch, height * cw)
    ):
        raise IntakeError("NOT_A_PANORAMA", "The GPano crop does not match the image.")
    if cw >= fw * 0.99 and ch >= fh * 0.99:
        return None
    yaw = 360 * left / fw - 180
    return PanoCoverage(
        yaw_min_deg=yaw,
        yaw_max_deg=yaw + 360 * cw / fw,
        pitch_min_deg=90 - 180 * (top + ch) / fh,
        pitch_max_deg=90 - 180 * top / fh,
        estimated=False,
    )


def classify_panorama(
    width: int, height: int, gpano: GPanoInfo | None, *, filename: str | None = None
) -> IntakeInfo:
    check_filename(filename)
    if width <= 0 or height <= 0:
        raise IntakeError("NOT_A_PANORAMA", NOT_PANO)
    if width * height > MAX_AREA:
        raise IntakeError("PANORAMA_TOO_LARGE", "The panorama has more than 16384x8192 pixels.")
    if gpano and gpano.full_width is not None:
        crop = _gpano_coverage(width, height, gpano)
        if crop:
            return IntakeInfo("partial", "gpano", crop, gpano)
    elif 100 * width > 202 * height:
        half_pitch = PARTIAL_ASSUMED_VFOV_DEG / 2
        half_yaw = min(180, width / height * half_pitch)
        return IntakeInfo(
            "partial",
            "aspect",
            PanoCoverage(
                yaw_min_deg=-half_yaw,
                yaw_max_deg=half_yaw,
                pitch_min_deg=-half_pitch,
                pitch_max_deg=half_pitch,
                estimated=True,
            ),
            gpano,
        )
    if abs(100 * width - 200 * height) > 2 * height:
        raise IntakeError("NOT_A_PANORAMA", f"{NOT_PANO} This image is {width}x{height}.")
    if width > MAX_SOURCE_WIDTH:
        raise IntakeError("PANORAMA_TOO_LARGE", "The panorama is wider than 16384 px.")
    return IntakeInfo("full", "gpano" if gpano else "aspect", gpano=gpano)


def looks_dual_fisheye(image_rgb_small: Image.Image | np.ndarray) -> bool:
    """Look for a circular edge on each side, with dark pixels outside both lenses."""
    image = (
        Image.fromarray(image_rgb_small)
        if isinstance(image_rgb_small, np.ndarray)
        else image_rgb_small
    )
    if not 1.8 <= image.width / image.height <= 2.2 or image.height < 24:
        return False
    small = image.resize((192, 96), Image.Resampling.BILINEAR)
    gray = np.asarray(small.convert("L"))
    y, x = np.ogrid[:96, :96]
    radius = np.hypot(x - 47.5, y - 47.5) / 48
    for half in (gray[:, :96], gray[:, 96:]):
        outside = half[radius > 1.04]
        inside = half[radius < 0.77]
        if (outside < 20).mean() < 0.96 or (inside > 28).mean() < 0.55:
            return False
        # Black bars or a low-light room alone do not form a pair of discs.
        if (half[(radius > 0.76) & (radius < 0.88)] > 24).mean() < 0.5:
            return False
    return True


def classify_image(image: Image.Image, head: bytes, filename: str | None = None) -> IntakeInfo:
    if image.format not in FORMATS:
        raise IntakeError("NOT_A_PANORAMA", "The original must be JPEG, PNG, WebP or HEIC.")
    packet = image.info.get("xmp")
    gp = parse_gpano(packet if isinstance(packet, bytes) and packet else find_xmp(head))
    return classify_panorama(*image.size, gp, filename=filename)


def check_pixels(image: Image.Image) -> None:
    if looks_dual_fisheye(image):
        raise IntakeError("INSTA360_EXPORT_REQUIRED", INSTA_MESSAGE)


def probe_header(head: bytes, filename: str | None = None) -> HeaderProbe:
    """Probe at most 256 KiB. Never decode a large frame on an API thread."""
    check_filename(filename)
    head = head[:PROBE_BYTES]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(head), formats=tuple(FORMATS)) as image:
                info = classify_image(image, head, filename)
                if image.width * image.height <= 2_000_000 and len(head) < PROBE_BYTES:
                    check_pixels(image)
                exif = extract_exif(head)
    except IntakeError:
        raise
    except (ValueError, OSError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        # WebP and HEIC can need the end of the file. JPEG can have large APP blocks.
        if len(head) == PROBE_BYTES and (
            head[4:8] == b"ftyp"
            or head[:4] == b"RIFF"
            or head.startswith((b"\xff\xd8", b"\x89PNG"))
        ):
            return HeaderProbe(None, {}, {})
        raise IntakeError("NOT_A_PANORAMA", "The original is not a readable image.") from exc
    camera = {
        k: v[:128]
        for k, v in exif["camera"].items()
        if k in ("make", "model") and isinstance(v, str)
    }
    return HeaderProbe(info, exif["gps"], camera)
