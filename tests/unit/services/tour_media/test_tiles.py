"""Equirect tile levels, tiles and the VR texture (app/services/tour_media/tiles.py)."""

from __future__ import annotations

import io

from PIL import Image

from app.schemas.tour_assets import TileLevel
from app.services.tour_media import tiles


def _image(width: int, height: int, mode: str = "RGB") -> Image.Image:
    color: tuple[int, ...] = (200, 100, 50, 128) if mode == "RGBA" else (200, 100, 50)
    return Image.new(mode, (width, height), color)


def _decode(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def _is_power_of_two(value: int) -> bool:
    return value > 0 and value & (value - 1) == 0


def test_constants():
    assert tiles.TILE_SIZE == 512
    assert tiles.LEVEL_WIDTHS == (2048, 4096, 8192, 16384)
    assert tiles.MAX_SOURCE_WIDTH == 16384


def test_plan_levels():
    assert tiles.plan_tile_levels(1500) == []
    assert tiles.plan_tile_levels(2047) == []
    assert [lv.width for lv in tiles.plan_tile_levels(6000)] == [2048, 4096]
    assert [lv.width for lv in tiles.plan_tile_levels(8192)] == [2048, 4096, 8192]
    assert [lv.width for lv in tiles.plan_tile_levels(16384)] == [2048, 4096, 8192, 16384]
    assert tiles.plan_tile_levels(4096) == [
        TileLevel(width=2048, cols=4, rows=2),
        TileLevel(width=4096, cols=8, rows=4),
    ]
    for level in tiles.plan_tile_levels(16384):
        assert level.cols == level.width // 512
        assert level.rows == level.cols // 2
        assert _is_power_of_two(level.cols) and _is_power_of_two(level.rows)


def test_tile_count_and_size():
    img = _image(4096, 2048)
    levels = tiles.plan_tile_levels(4096)

    found = list(tiles.iter_tiles(img, levels))

    assert len(found) == 4 * 2 + 8 * 4 == tiles.tile_count(levels)
    assert {(lv, col, row) for lv, col, row, _ in found} == {
        (index, col, row)
        for index, level in enumerate(levels)
        for col in range(level.cols)
        for row in range(level.rows)
    }
    for _, _, _, data in found:
        tile = _decode(data)
        assert tile.format == "JPEG"
        assert tile.size == (512, 512)


def test_tiles_follow_the_source_columns():
    # Left half red, right half blue: the left columns are red at every level.
    img = _image(4096, 2048)
    img.paste((0, 0, 255), (2048, 0, 4096, 2048))
    img.paste((255, 0, 0), (0, 0, 2048, 2048))
    levels = tiles.plan_tile_levels(4096)

    for level_index, col, row, data in tiles.iter_tiles(img, levels):
        red, _, blue = _decode(data).getpixel((256, 256))  # type: ignore[misc]
        left = col < levels[level_index].cols // 2
        assert (red > blue) is left, (level_index, col, row)


def test_encode_level_tiles_matches_iter_tiles():
    img = _image(4096, 2048)
    levels = tiles.plan_tile_levels(4096)

    one_level = tiles.encode_level_tiles(img, 1, levels[1])

    assert [(lv, c, r) for lv, c, r, _ in one_level] == [
        (lv, c, r) for lv, c, r, _ in tiles.iter_tiles(img, levels) if lv == 1
    ]


def test_vr_texture_caps_at_8192():
    data, width, height = tiles.make_vr_texture(_image(16384, 8192))
    assert (width, height) == (8192, 4096)
    vr = _decode(data)
    assert vr.format == "JPEG" and vr.size == (8192, 4096)


def test_vr_texture_keeps_a_smaller_source_with_an_even_width():
    _, width, height = tiles.make_vr_texture(_image(4096, 2048))
    assert (width, height) == (4096, 2048)
    data, width, height = tiles.make_vr_texture(_image(5001, 2500))
    assert (width, height) == (5000, 2500)
    assert _decode(data).size == (5000, 2500)


def test_rgba_and_palette_sources_give_rgb_jpeg():
    for img in (_image(2048, 1024, "RGBA"), _image(2048, 1024, "RGB").convert("P")):
        rgb = tiles.to_rgb(img)
        assert rgb.mode == "RGB"
        data, _, _ = tiles.make_vr_texture(rgb)
        assert _decode(data).mode == "RGB"
        assert all(
            _decode(t).mode == "RGB"
            for *_, t in tiles.iter_tiles(rgb, tiles.plan_tile_levels(2048))
        )
