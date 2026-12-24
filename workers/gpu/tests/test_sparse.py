"""Minimal binary COLMAP outputs from a single-camera mapper."""

import struct

import pytest

from tours360_gpu.handlers import JobFailure
from tours360_gpu.sparse import best_sparse


def mapped(root, number, views, points, *, sides=0):
    path = root / str(number)
    path.mkdir()
    (path / "cameras.bin").write_bytes(
        struct.pack("<QIiQQ4d", 1, 1, 1, 480, 800, 600, 600, 240, 400)
    )
    with (path / "images.bin").open("wb") as out:
        out.write(struct.pack("<Q", views + sides))
        for i in range(views + sides):
            out.write(struct.pack("<I7dI", i + 1, 1, 0, 0, 0, i, 0, 0, 1))
            out.write(f"{i % views:05d}-{i // views}.jpg\0".encode())
            out.write(struct.pack("<Q", points))
            for j in range(points):
                out.write(struct.pack("<ddQ", 1, 1, j + 1))
    with (path / "points3D.bin").open("wb") as out:
        out.write(struct.pack("<Q", points))
        for i in range(points):
            out.write(struct.pack("<Q3d3BdQ", i + 1, 0, 0, 1, 1, 1, 1, 0, 2))
            out.write(struct.pack("<4I", 1, i, 2, i))
    return path


def test_rank_sparse(tmp_path):

    mapped(tmp_path, 0, 4, 0)
    mapped(tmp_path, 12, 5, 5)
    mapped(tmp_path, 3, 4, 10)
    mapped(tmp_path, 1, 5, 4)
    mapped(tmp_path, 9, 5, 5)
    assert best_sparse(tmp_path, 6, "phone") == "sparse/9"


def test_360_requires_actual_forward_views(tmp_path):

    mapped(tmp_path, 0, 2, 20, sides=8)
    mapped(tmp_path, 1, 3, 5, sides=8)
    mapped(tmp_path, 2, 5, 1, sides=3)
    assert best_sparse(tmp_path, 6, "360") == "sparse/2"


@pytest.mark.parametrize("asset", ["cameras.bin", "points3D.bin", "images.bin"])
def test_truncated_sparse(tmp_path, asset):

    folder = mapped(tmp_path, 2, 5, 3)
    file = folder / asset
    file.write_bytes(file.read_bytes()[:-1])
    mapped(tmp_path, 1, 2, 4)
    mapped(tmp_path, 0, 4, 0)
    with pytest.raises(JobFailure, match="coverage") as exc:
        best_sparse(tmp_path, 6, "phone")
    assert exc.value.code == "input_unavailable" and not exc.value.retryable
    file.write_bytes(b"\xff" * 8)
    mapped(tmp_path, 3, 3, 1)
    assert best_sparse(tmp_path, 6, "phone") == "sparse/3"


@pytest.mark.parametrize("invalid", [b"00004-0", b"00000-1", b"00002-0"])
def test_invalid_names_and_gapped_coverage(tmp_path, invalid):
    images = mapped(tmp_path, 0, 4, 5) / "images.bin"
    images.write_bytes(images.read_bytes().replace(b"00001-0", invalid))
    images = mapped(tmp_path, 1, 3, 1) / "images.bin"
    images.write_bytes(images.read_bytes().replace(b"00002-0", b"00003-0"))
    assert best_sparse(tmp_path, 4, "phone") == "sparse/1"


def test_repeated_observations_in_a_track(tmp_path):
    # Real COLMAP merges can produce a track longer than the number of images.
    folder = mapped(tmp_path, 0, 3, 2)
    asset = folder / "points3D.bin"
    data = asset.read_bytes()
    offset = 8 + struct.calcsize("<Q3d3Bd")
    asset.write_bytes(data[:offset] + struct.pack("<Q4I", 4, 3, 0, 3, 1) + data[offset + 8 :])
    assert best_sparse(tmp_path, 3, "phone") == "sparse/0"


def test_bound_inventory_and_ignore_links(tmp_path):
    root = tmp_path / "sparse"
    root.mkdir()
    for _ in range(2):
        with pytest.raises(JobFailure, match="coverage"):
            best_sparse(root, 4, "phone")
        if not (root / "0").is_symlink():
            (root / "0").symlink_to(mapped(tmp_path, 0, 4, 5))
    large = mapped(root, 1, 4, 5) / "points3D.bin"
    with large.open("wb") as f:
        f.truncate(512 * 1024**2 + 1)
    mapped(root, 2, 3, 1)
    assert best_sparse(root, 4, "phone") == "sparse/2"
    for i in range(3, 129):
        (root / str(i)).mkdir()
    with pytest.raises(JobFailure, match="coverage"):
        best_sparse(root, 4, "phone")
