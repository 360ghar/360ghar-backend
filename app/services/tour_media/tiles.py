"""Equirect tiles and the VR texture of a panorama. Pure compute (Pillow); no I/O.

Tiles use the multi-level layout that Photo Sphere Viewer's
``EquirectangularTilesAdapter`` reads (docs/tours-v2.md, "Tiles layout"):

- tiles are 512 px JPEG squares (quality 85);
- the candidate level widths are 2048, 4096, 8192 and 16384. A width is used
  only when it is at most the source width, so a source narrower than 2048 px
  gets no tiles;
- ``cols = width / 512`` and ``rows = cols / 2``, both powers of two;
- level 0 is the smallest level;
- the tile URL is ``{base_url}/{level}/{col}_{row}.jpg``. ``col`` counts from
  the left (yaw -180 degrees) and ``row`` from the top.

Every function here is CPU bound. Async callers run them in a thread
(``asyncio.to_thread``), so the worker heartbeat keeps running.
"""

from __future__ import annotations

import io
from collections.abc import Iterator

from PIL import Image

from app.schemas.tour_assets import PanoCoverage, TileLevel

TILE_SIZE = 512
LEVEL_WIDTHS = (2048, 4096, 8192, 16384)
MAX_SOURCE_WIDTH = 16384
VR_MAX_WIDTH = 8192
TILE_JPEG_QUALITY = 85
VR_JPEG_QUALITY = 88

# (level index, column, row, JPEG bytes)
Tile = tuple[int, int, int, bytes]


def plan_tile_levels(source_width: int) -> list[TileLevel]:
    """The tile levels of a source, smallest first. Empty when the source is narrower than 2048 px."""
    return [
        TileLevel(width=width, cols=width // TILE_SIZE, rows=width // TILE_SIZE // 2)
        for width in LEVEL_WIDTHS
        if width <= source_width
    ]


def tile_count(levels: list[TileLevel]) -> int:
    return sum(level.cols * level.rows for level in levels)


def to_rgb(img: Image.Image) -> Image.Image:
    """The image in RGB mode. A panorama has no use for alpha, so alpha is dropped."""
    return img if img.mode == "RGB" else img.convert("RGB")


def _jpeg(img: Image.Image, quality: int, *, optimize: bool = False) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=optimize)
    return buf.getvalue()


def _resized(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    return img if img.size == size else img.resize(size, Image.Resampling.LANCZOS)


def make_vr_texture(img: Image.Image) -> tuple[bytes, int, int]:
    """The VR texture: JPEG (quality 88), width ``min(8192, even source width)``, height width / 2.

    Returns ``(jpeg, width, height)``. ``img`` must be RGB.
    """
    width = min(VR_MAX_WIDTH, img.width - img.width % 2)
    height = width // 2
    texture = _resized(img, (width, height))
    try:
        return _jpeg(texture, VR_JPEG_QUALITY, optimize=True), width, height
    finally:
        if texture is not img:
            texture.close()


def make_partial_vr_texture(img: Image.Image, coverage: PanoCoverage) -> tuple[bytes, int, int]:
    """Place the crop in a black 2:1 sphere, wrapping across the back seam."""
    x_fraction = (coverage.yaw_max_deg - coverage.yaw_min_deg) / 360
    y_fraction = (coverage.pitch_max_deg - coverage.pitch_min_deg) / 180
    width = min(VR_MAX_WIDTH, max(2, round(img.width / x_fraction / 2) * 2))
    height = width // 2
    x = round((coverage.yaw_min_deg + 180) / 360 * width) % width
    y = max(0, min(height - 1, round((90 - coverage.pitch_max_deg) / 180 * height)))
    crop_size = (
        max(1, round(width * x_fraction)),
        min(height - y, max(1, round(height * y_fraction))),
    )
    crop = _resized(img, crop_size)
    try:
        with Image.new("RGB", (width, height), "black") as texture:
            texture.paste(crop, (x, y))
            if x + crop.width > width:
                texture.paste(crop, (x - width, y))
            return _jpeg(texture, VR_JPEG_QUALITY, optimize=True), width, height
    finally:
        if crop is not img:
            crop.close()


def encode_level_tiles(img: Image.Image, level_index: int, level: TileLevel) -> list[Tile]:
    """Every tile of one level. The level image is resized once (LANCZOS) from ``img``.

    ``img`` must be RGB. Tiles come column by column, each column from the top.
    """
    height = level.rows * TILE_SIZE
    level_img = _resized(img, (level.width, height))
    try:
        found: list[Tile] = []
        for col in range(level.cols):
            for row in range(level.rows):
                left, top = col * TILE_SIZE, row * TILE_SIZE
                tile = level_img.crop((left, top, left + TILE_SIZE, top + TILE_SIZE))
                try:
                    found.append((level_index, col, row, _jpeg(tile, TILE_JPEG_QUALITY)))
                finally:
                    tile.close()
        return found
    finally:
        if level_img is not img:
            level_img.close()


def iter_tiles(img: Image.Image, levels: list[TileLevel]) -> Iterator[Tile]:
    """Yield ``(level, col, row, jpeg)`` for every tile of every level, smallest level first."""
    for level_index, level in enumerate(levels):
        yield from encode_level_tiles(img, level_index, level)


__all__ = [
    "LEVEL_WIDTHS",
    "MAX_SOURCE_WIDTH",
    "TILE_SIZE",
    "Tile",
    "encode_level_tiles",
    "iter_tiles",
    "make_partial_vr_texture",
    "make_vr_texture",
    "plan_tile_levels",
    "tile_count",
    "to_rgb",
]
