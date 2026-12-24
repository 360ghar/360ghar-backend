"""Validate Atlas drafts before making one byte available to a viewer."""

from __future__ import annotations

import base64
import gzip
import struct

import pytest
import zstandard as zstd

from app.services.tour_ai.world_providers import atlas

# Three synthetic Gaussians saved by splat-transform 3.13.1 in both export formats.
V3 = base64.b64decode(
    "H4sIAAAAAAAAA/NzDw5gZmBgAGEGHhDB8J+fIZWBgRXMSGFg4IIxdu3atXbV8pVLFy1bND8LBoDqD8AwAL2P0QhMAAAA"
)
V4 = base64.b64decode(
    "TkdTUAQAAAADAAAAAAwABSAAAAAAAAAAAAAAAAAAAAAkAAAAAAAAABsAAAAAAAAADAAAAAAAAAADAAAAAAAAABIAAAAA"
    "AAAACQAAAAAAAAASAAAAAAAAAAkAAAAAAAAAFQAAAAAAAAAMAAAAAAAAACi1L/0gG9kAAAAAAP8PAGUAAAUAAP8PAGQA"
    "AAoAAP8PAGQAACi1L/0gAxkAALq6uii1L/0gCUkAAK2qp6mloqainyi1L/0gCUkAAGpqampqampqaii1L/0gDGEAAAAAAMAAAADAAAAAwA=="
)


def legacy(version, position):
    header = struct.pack("<4sIIBBBB", b"NGSP", version, 1, 0, 12, 0, 0)
    return gzip.compress(header + position + b"\xff" + b"\x80" * 9)


@pytest.mark.parametrize("version", [1, 2])
def test_complete_legacy_stream(version):
    assert atlas.splat_count(legacy(version, bytes(6 if version == 1 else 9))) == 1


@pytest.mark.parametrize("data", [V3, V4])
def test_real_exports_and_every_truncation(data):
    assert atlas.splat_count(data) == 3
    for n in range(len(data)):
        with pytest.raises(ValueError):
            atlas.splat_count(data[:n])
    for tail in [b"\x00", V3, V4, gzip.compress(b"")]:
        with pytest.raises(ValueError):
            atlas.splat_count(data + tail)


def test_legacy_crc_oversized_and_nonfinite():
    raw = gzip.decompress(V3)
    for data in [
        V3[:-8] + b"\0" * 8,
        gzip.compress(raw[:-1]),
        gzip.compress(raw + bytes(1 << 20)),
        gzip.compress(raw[:8] + struct.pack("<I", 500001) + raw[12:]),
        gzip.compress(raw[:12] + bytes([5]) + raw[13:]),
        gzip.compress(V4),
        legacy(1, struct.pack("<eee", 1.0, 2.0, float("nan"))),
        raw,
    ]:
        with pytest.raises(ValueError):
            atlas.splat_count(data)


@pytest.mark.parametrize(
    "offset,value",
    [
        (0, b"BAD!"),
        (4, b"\x03"),
        (8, struct.pack("<I", 500001)),
        (12, b"\x05"),
        (13, b"\xff"),
        (14, b"\x02"),
        (15, b"\x06"),
        (16, b"\x21"),
        (20, b"\x01"),
        (32, bytes(8)),
        (32, b"\xff" * 8),
        (40, b"\xff" * 8),
        (112, b"CORRUPT"),
    ],
)
def test_reject_v4_invalid_header_toc_or_zstd(offset, value):
    with pytest.raises(ValueError):
        atlas.splat_count(V4[:offset] + value + V4[offset + len(value) :])


def test_v4_checks_frames_not_only_the_table(monkeypatch):
    # TOC claims exactly 27 position bytes, even for an oversized frame.
    encoder = zstd.ZstdCompressor(write_checksum=True)
    correct = encoder.compress(bytes(27))
    for data in [
        encoder.compress(bytes(26)),
        encoder.compress(bytes(1 << 20)),
        correct[:-1] + bytes([correct[-1] ^ 1]),
        correct + correct,
        correct + b"garbage",
    ]:
        payload = V4[:32] + struct.pack("<Q", len(data)) + V4[40:112] + data + V4[148:]
        with pytest.raises(ValueError):
            atlas.splat_count(payload)
    monkeypatch.setattr(atlas, "_MAX_BYTES", len(V4) - 1)
    with pytest.raises(ValueError, match="too large"):
        atlas.splat_count(V4)
