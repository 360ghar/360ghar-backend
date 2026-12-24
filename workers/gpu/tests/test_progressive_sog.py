"""No CUDA or network required. Stub only the pinned converter's output."""

import json
import zipfile
from io import BytesIO
from types import SimpleNamespace

import pytest

from tours360_gpu.video import _canonical_sog, export_sog


def archive(path, count):
    names = ["means_l.webp", "means_u.webp", "quats.webp", "scales.webp", "sh0.webp"]
    meta = {"version": 2, "count": count, "means": {"files": names[:2]}}
    for field, name in zip(["quats", "scales", "sh0"], names[2:], strict=True):
        meta[field] = {"files": [name]}
    with zipfile.ZipFile(path, "w") as out:
        for name in names:
            header = b"RIFF" + (17).to_bytes(4, "little") + b"WEBPVP8L" + bytes(4) + b"/"
            out.writestr(name, header + ((255 << 14) | 255).to_bytes(4, "little"))
        out.writestr("meta.json", json.dumps(meta))


def test_decimated_first_member_is_independent_and_full_profile_unchanged(tmp_path):
    calls = []

    def convert(*args):
        calls.append(args)
        if args[-1].endswith(".sog"):
            archive(tmp_path / args[-1], 4096 if args[-1] == "preview.sog" else 32768)

    export_sog(SimpleNamespace(root=tmp_path, run=convert), 32768)
    assert calls[1][-3:] == ("--decimate", "4096", "preview.ply")
    with zipfile.ZipFile(tmp_path / "world.sog") as full:
        first = full.infolist()[0]
        assert first.filename == "preview.sog" and first.header_offset == 0
        assert first.compress_type == 0 and first.flag_bits == 0
        assert json.loads(full.read("meta.json"))["count"] == 32768
        with zipfile.ZipFile(BytesIO(full.read(first))) as preview:
            assert json.loads(preview.read("meta.json"))["count"] == 4096
            assert "preview.sog" not in preview.namelist()


@pytest.mark.parametrize("invalid", ["../image.webp", "nested.zip", "https://fake.invalid/header"])
def test_no_nested_or_external_entries(tmp_path, invalid):
    path = tmp_path / "preview.sog"
    archive(path, 4096)
    with zipfile.ZipFile(path, "a") as out:
        out.writestr(invalid, b"PK")
    with pytest.raises(ValueError):
        _canonical_sog(path, 4096)
