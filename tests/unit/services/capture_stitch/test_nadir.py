from __future__ import annotations

import numpy as np
import pytest

from app.services.capture_stitch.nadir import fill_nadir, nadir_face_maps


def test_fill_nadir_only_touches_masked_pixels():
    pano = np.zeros((128, 256, 3), np.uint8)
    pano[:] = [50, 100, 200]
    coverage = np.ones(pano.shape[:2], dtype=bool)
    coverage[115:, :] = False
    coverage[30, 45] = False
    pano[~coverage] = 0

    def paint(face, mask):
        assert face.shape == (64, 64, 3)
        assert set(np.unique(mask)) == {0, 255}
        assert mask[32, 32] == 255 and mask[0, 0] == 0
        return np.full_like(face, 158)

    out = fill_nadir(pano, coverage, paint)
    assert out.fill_mask.dtype == np.uint8
    assert np.all(out.fill_mask[115:] == 255)
    assert not out.fill_mask[:115].any()
    assert out.filled_fraction == pytest.approx(13 / 128)
    assert (out.pano[115:] == 158).all()
    assert not out.pano[30, 45].any()
    np.testing.assert_array_equal(out.pano[coverage], pano[coverage])
    assert not pano[115:].any()


def test_fill_mask_marks_filled_pixels():
    pano = np.full((128, 256, 3), 50, np.uint8)
    coverage = np.ones(pano.shape[:2], dtype=bool)
    coverage[-2, 1] = False
    pano[-2, 1] = 0
    out = fill_nadir(pano, coverage, lambda img, mask: np.full_like(img, 60))
    assert out.pano[-2, 1, 0] == 60
    assert int(out.fill_mask.sum()) == 255
    assert out.filled_fraction == pytest.approx(1 / coverage.size)


@pytest.mark.parametrize("covered", (True, False))
def test_no_hole_or_no_context_no_fill(covered):
    pano = np.full((128, 256, 3), 80, np.uint8)
    out = fill_nadir(pano, np.full((128, 256), covered), lambda *_: pytest.fail("no valid fill"))
    assert out.filled_fraction == 0
    assert not out.fill_mask.any()
    np.testing.assert_array_equal(out.pano, pano)


def test_downward_map_centre_and_front():
    x, y, _ = nadir_face_maps(256, 65)
    assert y[32, 32] == pytest.approx(127.5)
    assert x[0, 32] == pytest.approx(127.5)
    assert y[0, 32] == pytest.approx(96, abs=1)
