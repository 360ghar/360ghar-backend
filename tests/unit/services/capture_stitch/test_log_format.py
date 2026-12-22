"""Capture log v1 contract: parse, write byte-identical, and fail with clear errors."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from app.services.capture_stitch.log_format import (
    SCHEMA_ID,
    CaptureLog,
    CaptureLogError,
    load_capture_log,
    write_capture_log,
)

FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "capture_log" / "v1_example.json"


def _session_dir(tmp_path: Path, payload: dict | None = None, frames: tuple[str, ...] = ("0000.jpg", "0001.jpg")) -> Path:
    root = tmp_path / "session"
    (root / "frames").mkdir(parents=True)
    if payload is None:
        shutil.copy(FIXTURE, root / "session.json")
    else:
        (root / "session.json").write_text(json.dumps(payload))
    for name in frames:
        (root / "frames" / name).write_bytes(b"\xff\xd8\xff\xd9")
    return root


def _payload() -> dict:
    return json.loads(FIXTURE.read_text())


def test_example_round_trips_byte_identical(tmp_path: Path) -> None:
    log = CaptureLog.model_validate_json(FIXTURE.read_text())
    out = write_capture_log(log, tmp_path)
    assert out == tmp_path / "session.json"
    assert out.read_bytes() == FIXTURE.read_bytes()


def test_schema_id_constant() -> None:
    assert SCHEMA_ID == "tours360.capture-log/1"
    assert CaptureLog.model_validate_json(FIXTURE.read_text()).schema_id == SCHEMA_ID


def test_load_resolves_frame_paths(tmp_path: Path) -> None:
    loaded = load_capture_log(_session_dir(tmp_path))
    assert [p.name for p in loaded.frame_paths] == ["0000.jpg", "0001.jpg"]
    assert all(p.is_file() for p in loaded.frame_paths)
    assert loaded.log.frames[1].target is None
    assert loaded.log.frames[0].pose.tracking_backend == "arkit"


def test_load_from_zip(tmp_path: Path) -> None:
    root = _session_dir(tmp_path)
    archive = tmp_path / "capture.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for path in root.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(root.parent))
    loaded = load_capture_log(archive)
    assert [p.name for p in loaded.frame_paths] == ["0000.jpg", "0001.jpg"]
    assert loaded.root.name == "session"


def test_wrong_schema_rejected(tmp_path: Path) -> None:
    payload = _payload()
    payload["schema"] = "tours360.capture-log/2"
    with pytest.raises(CaptureLogError, match="schema"):
        load_capture_log(_session_dir(tmp_path, payload))


def test_missing_frame_file_named(tmp_path: Path) -> None:
    with pytest.raises(CaptureLogError, match="frames/0001.jpg"):
        load_capture_log(_session_dir(tmp_path, frames=("0000.jpg",)))


def test_non_unit_quaternion_rejected(tmp_path: Path) -> None:
    payload = _payload()
    payload["frames"][0]["pose"]["orientation_quat"] = {"w": 1.2, "x": 0.0, "y": 0.0, "z": 0.0}
    with pytest.raises(CaptureLogError, match="orientation_quat"):
        load_capture_log(_session_dir(tmp_path, payload))


def test_unknown_key_rejected(tmp_path: Path) -> None:
    payload = _payload()
    payload["frames"][0]["surprise"] = 1
    with pytest.raises(CaptureLogError, match="surprise"):
        load_capture_log(_session_dir(tmp_path, payload))


def test_missing_session_json(tmp_path: Path) -> None:
    with pytest.raises(CaptureLogError, match="session.json"):
        load_capture_log(tmp_path)


def test_non_finite_quaternion_rejected(tmp_path: Path) -> None:
    payload = _payload()
    payload["frames"][0]["pose"]["orientation_quat"] = {"w": float("nan"), "x": 0.0, "y": 0.0, "z": 0.0}
    with pytest.raises(CaptureLogError, match="orientation_quat"):
        load_capture_log(_session_dir(tmp_path, payload))


def test_empty_frame_list_rejected(tmp_path: Path) -> None:
    payload = _payload()
    payload["frames"] = []
    with pytest.raises(CaptureLogError, match="frames"):
        load_capture_log(_session_dir(tmp_path, payload, frames=()))


def test_invalid_utf8_session_rejected(tmp_path: Path) -> None:
    root = _session_dir(tmp_path)
    (root / "session.json").write_bytes(b"\xff\xfe{}")
    with pytest.raises(CaptureLogError, match="session.json"):
        load_capture_log(root)


def test_corrupt_zip_rejected(tmp_path: Path) -> None:
    archive = tmp_path / "capture.zip"
    archive.write_bytes(b"not a zip")
    with pytest.raises(CaptureLogError, match="capture.zip"):
        load_capture_log(archive)


def test_zip_entry_outside_the_archive_rejected(tmp_path: Path) -> None:
    archive = tmp_path / "capture.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("session/session.json", FIXTURE.read_text())
        zf.writestr("../evil.json", "{}")
    with pytest.raises(CaptureLogError, match="escapes the archive"):
        load_capture_log(archive)


def test_frame_file_outside_the_session_rejected(tmp_path: Path) -> None:
    payload = _payload()
    payload["frames"][0]["file"] = "../x.jpg"
    root = _session_dir(tmp_path, payload)
    (root.parent / "x.jpg").write_bytes(b"\xff\xd8\xff\xd9")
    with pytest.raises(CaptureLogError, match="escapes the session directory"):
        load_capture_log(root)
