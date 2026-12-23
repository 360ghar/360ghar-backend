"""Versioned worker tasks. Only the parent sees signed storage capabilities."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from tours360_gpu.contract import GpuJobRequest, GpuResult
from tours360_gpu.handlers import JobFailure


def viewer_depth(path: Path) -> None:
    """Decimate an 8K Cycles Z pass to the viewer's bounded 16-bit PNG.

    Keep one centre sample per 4x4 cell. Interpolation would turn zeros
    (invalid rays) or foreground edges into fictitious measurements.
    """
    import cv2

    depth = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if depth is None or depth.shape != (4096, 8192) or depth.dtype.name != "uint16":
        raise JobFailure("internal", "Unexpected radial depth map", retryable=False)
    if not cv2.imwrite(str(path), depth[2::4, 2::4]):
        raise JobFailure("internal", "Cannot encode radial depth map", retryable=False)


class Tools:
    def __init__(self, root: Path, timeout_s: int):
        self.root = root
        self.until = time.monotonic() + timeout_s

    def run(self, *args: str) -> bytes:
        env = {
            key: value
            for key, value in os.environ.items()
            if key
            in {
                "PATH",
                "CUDA_VISIBLE_DEVICES",
                "LD_LIBRARY_PATH",
                "CUDA_HOME",
                "NVIDIA_VISIBLE_DEVICES",
                "PYTHONPATH",
                "VIRTUAL_ENV",
            }
        }
        env["HOME"] = str(self.root)
        try:
            return subprocess.run(
                args,
                check=True,
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=max(0.1, self.until - time.monotonic()),
                env=env,
            ).stdout
        except subprocess.TimeoutExpired:
            raise JobFailure("timeout", "Build deadline elapsed", retryable=False) from None
        except (OSError, subprocess.CalledProcessError):
            raise JobFailure(
                "internal", f"Tool failed: {Path(args[0]).name}", retryable=False
            ) from None

    def render(self, params: dict[str, Any], *, preview: bool = False) -> None:
        (self.root / "render.json").write_text(json.dumps(params, allow_nan=False))
        script = Path(__file__).with_name("render_plan.py").resolve()
        self.run(
            "blender",
            "-b",
            *(["-t", "2"] if preview else []),
            "--factory-startup",
            "--disable-autoexec",
            "--python-exit-code",
            "1",
            "--python",
            str(script),
            "--",
            str(self.root),
            *(["--preview"] if preview else []),
        )
        self.run("gltf-transform", "draco", "geometry.glb", "world.glb")
        if b"KHR_draco_mesh_compression" not in (self.root / "world.glb").read_bytes():
            raise JobFailure("internal", "Missing mesh compression", retryable=False)
        for i in range(len(params["cameras"])):
            if not preview:
                viewer_depth(self.root / f"depth-{i}.png")
            self.run(
                "ffmpeg",
                "-loglevel",
                "error",
                "-y",
                "-i",
                f"room-{i}.jpg",
                "-vf",
                "scale=4096:2048",
                "-q:v",
                "2",
                f"web-{i}.jpg",
            )

    def extract(self, max_s: float, *, tracked: bool = False) -> int:
        info = json.loads(
            self.run(
                "ffprobe",
                "-f",
                "mov",
                "-protocol_whitelist",
                "file",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:stream_tags=rotate:stream_side_data=displaymatrix,rotation:format=duration",
                "-of",
                "json",
                "video.mp4",
            )
        )
        length = float(info["format"]["duration"])
        stream = info["streams"][0]
        width, height = stream["width"], stream["height"]
        if (
            not 0 < length <= max_s
            or not 96 <= width <= 8192
            or not 96 <= height <= 8192
            or width * height > 8192 * 4096
            or not 0.25 <= width / height <= 4
        ):
            raise JobFailure(
                "limit_exceeded", "Invalid video duration or resolution", retryable=False
            )
        # Native poses describe the camera grid, never the display. Do not
        # rotate or mirror that grid independently of its optical basis.
        if tracked and (
            stream.get("tags", {}).get("rotate", "0") != "0"
            or any(
                "displaymatrix" in side or side.get("rotation", 0)
                for side in stream.get("side_data_list", [])
            )
        ):
            raise JobFailure("input_unavailable", "Unexpected camera rotation", retryable=False)
        frames = self.root / "frames"
        frames.mkdir()
        sampling = "fps=2"
        if tracked:
            # fps rewrites PTS and can duplicate pictures over tracking gaps.
            # Keep the first real picture per half-second bin, in microseconds.
            sampling = (
                "settb=AVTB,select='isnan(prev_selected_t)+gt(floor(t*2),floor(prev_selected_t*2))'"
            )
        self.run(
            "ffmpeg",
            "-protocol_whitelist",
            "file",
            "-loglevel",
            "error",
            "-threads",
            "2",
            "-filter_threads",
            "2",
            "-f",
            "mov",
            *(["-noautorotate", "-copyts"] if tracked else []),
            "-i",
            "video.mp4",
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            f"{sampling},scale=min(4096\\,iw):min(4096\\,ih):"
            "force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-frames:v",
            str(min(1200, math.ceil(max_s * 2))),
            "-q:v",
            "2",
            *(
                [
                    "-fps_mode",
                    "passthrough",
                    "-enc_time_base",
                    "1:1000000",
                    "-frame_pts",
                    "1",
                    "frames/%d.jpg",
                ]
                if tracked
                else ["-start_number", "0", "frames/%05d.jpg"]
            ),
        )
        images = list(frames.glob("*.jpg"))
        count = len(images)
        if tracked and count:
            images.sort(key=lambda image: int(image.stem))
            times = [int(image.stem) / 1e6 for image in images]
            if (
                times[0] < 0
                or times[-1] > max_s
                or any(int(a * 2) >= int(b * 2) for a, b in zip(times, times[1:], strict=False))
            ):
                raise JobFailure("input_unavailable", "Invalid frame timing", retryable=False)
            for i, image in enumerate(images):
                image.rename(frames / f"{i:05d}.jpg")
            (self.root / "frame_times.json").write_text(json.dumps(times))
        if not count:
            raise JobFailure("input_unavailable", "Empty video", retryable=False)
        return count


def select_frames(
    poses: list[dict[str, Any]], count: int, frame_times: list[float] | None = None
) -> list[tuple[int, dict[str, Any]]]:
    """Choose the nearest recorded pose for each extracted frame and sample the walk."""
    if not poses:
        return []
    index = 0
    selected: list[tuple[int, dict[str, Any]]] = []
    for frame in range(count):
        t = frame * 0.5 if frame_times is None else frame_times[frame]
        while index + 1 < len(poses) and abs(poses[index + 1]["time_s"] - t) < abs(
            poses[index]["time_s"] - t
        ):
            index += 1
        pose = poses[index]
        if abs(pose["time_s"] - t) > (0.3 if frame_times is None else 1e-6):
            continue
        if (
            selected
            and math.dist([pose[k] for k in "xyz"], [selected[-1][1][k] for k in "xyz"]) < 1.8
        ):
            continue
        selected.append((frame, pose))
        if len(selected) == 60:
            break
    return selected


def _video_etag(value: object) -> str:
    # R2 HEAD and GET can differ in quoting. Never accept a wildcard, a weak
    # validator, multiple tokens or any header control character.
    if isinstance(value, str):
        match = re.fullmatch(r'("?)([A-Za-z0-9._:+-]{1,256})\1', value)
        if match:
            return f'"{match[2]}"'
    raise JobFailure("input_unavailable", "Missing video version", retryable=False)


def execute(request: GpuJobRequest, report: Callable[[int], None]) -> GpuResult:
    with (
        tempfile.TemporaryDirectory(prefix="tour-") as folder,
        httpx.Client(follow_redirects=False, timeout=90, trust_env=False) as client,
    ):
        root = Path(folder)
        tools = Tools(root, request.limits.timeout_s)
        result: dict[str, Any] = {}
        report(3)
        try:
            if request.job_type.startswith("floorplan"):
                tools.render(request.params)
            else:
                from tours360_gpu.video import reconstruct

                if len(request.inputs) != 1 or request.inputs[0].name != "video":
                    raise JobFailure("input_unavailable", "Expected one video", retryable=False)
                source = request.inputs[0]
                expected = _video_etag(request.params.get("video_etag"))
                headers = {"If-Match": expected, "Accept-Encoding": "identity"}
                with (
                    client.stream("GET", source.url, headers=headers) as response,
                    (root / "video.mp4").open("wb") as dst,
                ):
                    if response.status_code == 412:
                        raise JobFailure("input_unavailable", "Video changed", retryable=False)
                    response.raise_for_status()
                    if (
                        response.status_code != 200
                        or _video_etag(response.headers.get("etag")) != expected
                        or response.headers.get("content-encoding", "identity").lower()
                        != "identity"
                    ):
                        raise JobFailure("input_unavailable", "Video changed", retryable=False)
                    for chunk in response.iter_bytes(1024 * 1024):
                        if dst.tell() + len(chunk) > request.limits.max_input_bytes:
                            raise JobFailure("limit_exceeded", "Video too large", retryable=False)
                        dst.write(chunk)
                    if dst.tell() != source.size_bytes:
                        raise JobFailure("input_unavailable", "Video changed", retryable=False)
                report(10)
                result = reconstruct(tools, request, report)
            report(85)
            uploaded = {}
            for out in request.outputs:
                path = root / out.name
                if (
                    not path.is_file()
                    and out.name.startswith("web-")
                    and request.job_type.startswith("video")
                ):
                    continue
                with path.open("rb") as data:
                    response = client.put(
                        out.url,
                        content=data,
                        headers={
                            "Content-Type": out.content_type,
                            "Content-Length": str(path.stat().st_size),
                        },
                    )
                    response.raise_for_status()
                uploaded[out.name] = out.key
        except httpx.HTTPError:
            raise JobFailure(
                "input_unavailable", "Storage transfer failed", retryable=True
            ) from None
        return GpuResult(outputs=uploaded, data=result)
