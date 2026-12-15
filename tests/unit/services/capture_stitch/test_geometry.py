"""Frame and equirect conventions shared by every capture-stitch module."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from app.services.capture_stitch.geometry import (
    ARKIT_TO_CV,
    arkit_to_cv,
    axis_angle,
    best_fit_rotation,
    cv_to_arkit,
    equirect_lonlat,
    lonlat_to_rays,
    matrix_to_quat,
    quat_to_matrix,
    rays_to_lonlat,
    rotation_angle_deg,
    rotation_from_yaw_pitch,
    yaw_pitch_from_rotation,
)
from app.services.capture_stitch.log_format import Quat

GOLDEN = Path(__file__).resolve().parents[3] / "fixtures" / "capture_log" / "v1_example.json"

RNG = np.random.default_rng(3)


def _random_rotation() -> np.ndarray:
    return axis_angle(RNG.normal(size=3), float(RNG.uniform(0, 180)))


def test_arkit_to_cv_matrix() -> None:
    assert np.array_equal(ARKIT_TO_CV, np.diag([1.0, -1.0, -1.0]))


def test_quat_round_trip() -> None:
    for _ in range(50):
        r = _random_rotation()
        q = matrix_to_quat(r)
        assert q.w >= 0
        assert rotation_angle_deg(quat_to_matrix(q), r) < 1e-9


def test_arkit_identity_is_cv_identity() -> None:
    assert np.allclose(arkit_to_cv(np.eye(3)), np.eye(3))


def test_arkit_cv_round_trip() -> None:
    for _ in range(10):
        r = _random_rotation()
        assert np.allclose(cv_to_arkit(arkit_to_cv(r)), r)


def test_arkit_turn_right_is_cv_yaw_90() -> None:
    # ARKit: turning right 90° is a −90° rotation about world +y (y up).
    r_arkit = axis_angle(np.array([0.0, 1.0, 0.0]), -90.0)
    yaw, pitch = yaw_pitch_from_rotation(arkit_to_cv(r_arkit))
    assert math.isclose(yaw, 90.0, abs_tol=1e-9)
    assert math.isclose(pitch, 0.0, abs_tol=1e-9)


def test_golden_frame_quaternion_is_yaw_45() -> None:
    # Golden contract frame 1: w = cos(22.5 deg), y = -sin(22.5 deg) -> turned 45 deg right, level.
    golden = json.loads(GOLDEN.read_text())
    q = golden["frames"][1]["pose"]["orientation_quat"]
    yaw, pitch = yaw_pitch_from_rotation(arkit_to_cv(quat_to_matrix(Quat(**q))))
    assert math.isclose(yaw, 45.0, abs_tol=1e-4)
    assert math.isclose(pitch, 0.0, abs_tol=1e-4)


def test_arkit_tilt_up_is_cv_pitch_30() -> None:
    # ARKit: looking up 30 deg is a +30 deg rotation about the camera +x axis (x right, y up, looks along -z).
    yaw, pitch = yaw_pitch_from_rotation(arkit_to_cv(axis_angle(np.array([1.0, 0.0, 0.0]), 30.0)))
    assert math.isclose(yaw, 0.0, abs_tol=1e-9)
    assert math.isclose(pitch, 30.0, abs_tol=1e-9)


def test_arkit_portrait_hold_keeps_axis_and_turns_image_x_vertical() -> None:
    # A phone held in portrait: the landscape sensor is rolled 90 deg about the optical axis.
    r_cv = arkit_to_cv(axis_angle(np.array([0.0, 0.0, 1.0]), 90.0))
    yaw, pitch = yaw_pitch_from_rotation(r_cv)
    assert math.isclose(yaw, 0.0, abs_tol=1e-9)
    assert math.isclose(pitch, 0.0, abs_tol=1e-9)
    assert math.isclose(abs(r_cv[1, 0]), 1.0, abs_tol=1e-9)  # image x is world vertical


def test_yaw_90_looks_at_plus_x() -> None:
    assert np.allclose(rotation_from_yaw_pitch(90, 0)[:, 2], [1, 0, 0], atol=1e-12)


def test_pitch_30_looks_up() -> None:
    assert np.allclose(rotation_from_yaw_pitch(0, 30)[:, 2], [0, -0.5, math.sqrt(3) / 2])


def test_yaw_pitch_round_trip() -> None:
    for yaw in range(-179, 180, 17):
        for pitch in range(-89, 90, 11):
            got = yaw_pitch_from_rotation(rotation_from_yaw_pitch(yaw, pitch))
            assert math.isclose(got[0], yaw, abs_tol=1e-9)
            assert math.isclose(got[1], pitch, abs_tol=1e-9)


def test_equirect_pixel_centres() -> None:
    lon, lat = equirect_lonlat(8)
    assert lon.shape == (4, 8)
    assert math.isclose(lon[0, 4], math.pi / 8)
    assert math.isclose(lon[0, 0], -7 * math.pi / 8)
    assert math.isclose(lat[2, 0], -math.pi / 8)


def test_forward_ray() -> None:
    assert np.allclose(lonlat_to_rays(np.array(0.0), np.array(0.0)), [0, 0, 1])
    lon, lat = rays_to_lonlat(np.array([1.0, 0.0, 0.0]))
    assert math.isclose(float(lon), math.pi / 2) and math.isclose(float(lat), 0.0, abs_tol=1e-12)
    _, lat_up = rays_to_lonlat(np.array([0.0, -1.0, 0.0]))
    assert math.isclose(float(lat_up), math.pi / 2)


def test_lonlat_ray_round_trip() -> None:
    lon, lat = equirect_lonlat(64)
    back_lon, back_lat = rays_to_lonlat(lonlat_to_rays(lon, lat))
    assert np.allclose(back_lon, lon) and np.allclose(back_lat, lat)


def test_best_fit_rotation_recovers_offset() -> None:
    offset = _random_rotation()
    sources = [_random_rotation() for _ in range(6)]
    targets = [offset @ s for s in sources]
    assert rotation_angle_deg(best_fit_rotation(targets, sources), offset) < 1e-6
