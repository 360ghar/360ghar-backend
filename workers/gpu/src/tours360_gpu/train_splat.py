"""Local image preparation and self-hosted Gaussian optimisation. No network access."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import cv2
import numpy as np


def checked_write(path, image):
    if not cv2.imwrite(str(path), image):
        raise ValueError("Cannot save processed frame")


def redact(image, classifiers, *, sideways):
    # Haar cascades assume upright subjects. Search native camera recordings
    # in every quarter-turn and edit views of the original, keeping its axes.
    h, w = image.shape[:2]
    scale = min(1.0, 1024 / (max(h, w) if sideways else w))
    gray = cv2.cvtColor(cv2.resize(image, None, fx=scale, fy=scale), cv2.COLOR_BGR2GRAY)
    for turn in range(4 if sideways else 1):
        probe = np.ascontiguousarray(np.rot90(gray, turn))
        target = np.rot90(image, turn)
        h, w = target.shape[:2]
        for classifier in classifiers:
            for x, y, a, b in classifier.detectMultiScale(probe, 1.12, 4):
                x1, y1 = max(0, int((x - 0.25 * a) / scale)), max(0, int((y - 0.25 * b) / scale))
                x2, y2 = min(w, int((x + 1.25 * a) / scale)), min(h, int((y + 1.25 * b) / scale))
                target[y1:y2, x1:x2] = cv2.resize(
                    cv2.resize(target[y1:y2, x1:x2], (4, 4)), (x2 - x1, y2 - y1)
                )


def prepare(mode):
    cv2.setNumThreads(2)
    Path("sanitized").mkdir()
    Path("images").mkdir()
    faces = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    plates = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_russian_plate_number.xml")
    if faces.empty() or plates.empty():
        raise ValueError("Missing redaction detectors")
    for path in sorted(Path("frames").glob("*.jpg")):
        image = cv2.imread(str(path))
        if image is None:
            raise ValueError("Unreadable video frame")
        h, w = image.shape[:2]
        if not (96 <= w <= 4096 and 96 <= h <= 4096 and 0.25 <= w / h <= 4):
            raise ValueError("Unexpected frame geometry")
        redact(
            image, (faces, plates), sideways=mode == "phone" and Path("frame_times.json").is_file()
        )
        # Never read the input folder for delivery, even after an interrupted write.
        checked_write(Path("sanitized") / path.name, image)
        path.unlink()
        if mode == "360":
            if abs(w / h - 2) > 0.04:
                raise ValueError("An equirectangular frame must be 2:1")
            # Overlapping perspective views allow sequential matching across the seam.
            yy, xx = np.mgrid[-1:1:640j, -1:1:640j]
            pitch = np.arctan2(yy, np.sqrt(1 + xx**2))
            for i in range(6):
                yaw = np.arctan2(xx, 1) + i * np.pi / 3
                face = cv2.remap(
                    image,
                    ((yaw / (2 * np.pi) + 0.5) * w).astype("f"),
                    ((pitch / np.pi + 0.5) * h).astype("f"),
                    cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_WRAP,
                )
                checked_write(f"images/{path.stem}-{i}.jpg", face)
        else:
            checked_write(
                f"images/{path.stem}-0.jpg",
                cv2.resize(image, (round(800 * w / max(w, h)), round(800 * h / max(w, h)))),
            )


def rows(name):
    return [line for line in Path(name).read_text().splitlines() if not line.startswith("#")]


def model():
    cam = rows("cameras.txt")[0].split()
    if cam[1] != "PINHOLE":
        raise ValueError("Expected pinhole intrinsics")
    w, h = int(cam[2]), int(cam[3])
    fx, fy, cx, cy = map(float, cam[4:8])
    K = np.array([[fx, 0, cx], [0, fy, cy], [0, 0, 1]], dtype="f")
    frames = []
    for line in rows("images.txt")[::2]:
        fields = line.split()
        q, x, y, z, tx, ty, tz = map(float, fields[1:8])
        view = np.eye(4, dtype="f")
        view[:3, :3] = [
            [1 - 2 * (y * y + z * z), 2 * (x * y - q * z), 2 * (x * z + q * y)],
            [2 * (x * y + q * z), 1 - 2 * (x * x + z * z), 2 * (y * z - q * x)],
            [2 * (x * z - q * y), 2 * (y * z + q * x), 1 - 2 * (x * x + y * y)],
        ]
        view[:3, 3] = tx, ty, tz
        frames.append((fields[9], view))
    points = np.array(
        [list(map(float, s.split()[1:7])) for s in rows("points3D.txt") if s], dtype="f"
    )
    return frames, points, K, w, h


def orientation(pose):
    """ARKit local-to-world rotation, converted to COLMAP's right/down/forward basis."""
    q = np.array([pose[k] for k in ("qx", "qy", "qz", "qw")])
    if not 0.99 <= np.linalg.norm(q) <= 1.01:
        raise ValueError("Invalid pose orientation")
    x, y, z, w = q / np.linalg.norm(q)
    skew = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    return (np.eye(3) + 2 * w * skew + 2 * skew @ skew) @ np.diag([1.0, -1.0, -1.0])


def register(frames, track, frame_times=None):
    # Align COLMAP to the ARKit metric reference when at least three poses overlap.
    positions = {
        int(name[:5]): np.linalg.inv(v)[:3, 3] for name, v in frames if name.endswith("-0.jpg")
    }
    views = {int(name[:5]): v[:3, :3] for name, v in frames if name.endswith("-0.jpg")}
    if len(positions) < 3:
        raise ValueError("Insufficient pose coverage")
    if frame_times is not None and max(positions) >= len(frame_times):
        raise ValueError("Missing frame timing")

    def timestamp(i):
        return i / 2 if frame_times is None else frame_times[i]

    if track:
        pairs = []
        rotations = []
        times = set()
        for i, p in positions.items():
            stamp = timestamp(i)
            pose = min(track, key=lambda t: abs(t["time_s"] - stamp))
            if abs(pose["time_s"] - timestamp(i)) <= (0.26 if frame_times is None else 0.010):
                if pose["time_s"] in times:
                    continue
                times.add(pose["time_s"])
                rotations.append(orientation(pose) @ views[i])
                pairs.append((p, [pose[k] for k in "xyz"]))
        if len(pairs) < 3:
            raise ValueError("Pose timing mismatch")
        src, dst = map(np.asarray, zip(*pairs, strict=True))
        a, b = src - src.mean(0), dst - dst.mean(0)
        if np.linalg.norm(a) < 1e-6 or np.linalg.norm(b) < 0.10:
            raise ValueError("No usable baseline for metric scale")
        # A straight walk cannot constrain roll by position alone. Anchor the
        # similarity with measured camera orientations, keeping det(R) positive.
        covariance = b.T @ a / (np.linalg.norm(a) * np.linalg.norm(b))
        u, _, v = np.linalg.svd(covariance + 0.05 * np.mean(rotations, axis=0))
        R = u @ np.diag([1, 1, np.sign(np.linalg.det(u @ v))]) @ v
        rotated = a @ R.T
        scale = np.sum(rotated * b) / np.sum(a * a)
        residual = np.linalg.norm(rotated * scale - b) / np.linalg.norm(b)
        cos_angles = (np.trace(np.asarray(rotations) @ R.T, axis1=1, axis2=2) - 1) / 2
        if residual > 0.20 or np.median(cos_angles) < np.cos(np.pi / 4):
            raise ValueError("Camera track does not match reconstruction")
        offset = dst.mean(0) - scale * R @ src.mean(0)
    else:
        R = np.diag([1.0, -1.0, -1.0]) @ views[min(positions)]
        scale = 1.0
        offset = -R @ positions[min(positions)] + [0, 1.5, 0]
    if not np.isfinite(scale) or scale <= 0:
        raise ValueError("Invalid reconstruction scale")
    aligned = []
    for name, view in frames:
        matrix = np.eye(4, dtype="f")
        matrix[:3, :3] = view[:3, :3] @ R.T
        matrix[:3, 3] = view[:3, 3] * scale - matrix[:3, :3] @ offset
        aligned.append((name, matrix))
    poses = []
    for i, p in sorted(positions.items()):
        forward = R @ views[i][2]
        heading = float(np.degrees(np.arctan2(forward[0], -forward[2]))) % 360.0
        poses.append(
            {
                "time_s": timestamp(i),
                "heading_deg": heading if heading < 360 else 0.0,
                **dict(zip("xyz", (R @ p * scale + offset).tolist(), strict=True)),
            }
        )
    return aligned, poses, R, scale, offset


def write_ply(xyz, colors, opacity, scales, rot):
    names = (
        "x y z nx ny nz f_dc_0 f_dc_1 f_dc_2 opacity "
        "scale_0 scale_1 scale_2 rot_0 rot_1 rot_2 rot_3"
    )
    values = np.column_stack(
        [xyz, np.zeros_like(xyz), (colors - 0.5) / 0.28209479177, opacity, scales, rot]
    )
    values = values[np.isfinite(values).all(1) & (opacity > -4) & (scales.max(1) < 1)]
    # Drop isolated points using two grids offset by half a cell. WebGPU
    # voxelization is unavailable when exporting on a CPU-only host.
    keep = np.zeros(len(values), dtype=bool)
    for shift in (0.0, 0.5):
        cells = np.floor(values[:, :3] / 0.12 + shift)
        _, indices, counts = np.unique(cells, axis=0, return_inverse=True, return_counts=True)
        keep |= counts[indices.reshape(-1)] > 1
    values = values[keep]
    if not len(values):
        raise ValueError("No coherent splats")
    with Path("raw.ply").open("wb") as out:
        out.write(f"ply\nformat binary_little_endian 1.0\nelement vertex {len(values)}\n".encode())
        for key in names.split():
            out.write(f"property float {key}\n".encode())
        out.write(b"end_header\n")
        values.astype("<f4").tofile(out)
    # Exclude low opacity (< 0.2) and large, poorly localized Gaussians
    # from geometry estimates even when useful for RGB appearance.
    useful = (values[:, 9] >= np.log(0.25)) & (values[:, 10:13].max(1) <= np.log(0.30))
    return values[useful, :3]


def train(mode):
    import torch
    from gsplat import rasterization

    from tours360_gpu.pipeline import select_frames
    from tours360_gpu.video import horizon_ranges

    frames, points, K, w, h = model()
    track = json.loads(Path("track.json").read_text())
    times = json.loads(Path("frame_times.json").read_text()) if track and mode == "phone" else None
    frames, poses, R, scale, offset = register(frames, track, times)
    # Start with SfM points and small local samples around them.
    rng = np.random.default_rng(72)
    points = points[rng.choice(len(points), min(len(points) * 5, 500000))]

    def tensor(a):
        return torch.as_tensor(a, dtype=torch.float32, device="cuda")

    def param(a):
        return torch.nn.Parameter(tensor(a))

    means = param(points[:, :3] @ R.T * scale + offset + rng.normal(0, 0.01, (len(points), 3)))
    rgb = param(points[:, 3:] / 255.0)
    scales = param(np.full((len(points), 3), -3.8))
    rotations = param(np.tile([1, 0, 0, 0], (len(points), 1)))
    opacity = param(np.full(len(points), -1.5))
    args = [means, rgb, opacity, scales, rotations]
    optimizer = torch.optim.Adam(
        [
            {"params": [p], "lr": lr}
            for p, lr in zip(args, [0.001, 0.008, 0.025, 0.005, 0.002], strict=True)
        ]
    )

    def render(view, k, width, height):
        return rasterization(
            means,
            rotations,
            scales.exp(),
            opacity.sigmoid(),
            rgb.clamp(0, 1),
            tensor(view)[None],
            tensor(k)[None],
            width,
            height,
            packed=True,
        )[0][0]

    for _ in range(3000):
        name, view = frames[rng.integers(len(frames))]
        target = tensor(cv2.imread("images/" + name)[:, :, ::-1].copy()) / 255
        optimizer.zero_grad(set_to_none=True)
        loss = (render(view, K, w, h) - target).abs().mean()
        loss.backward()
        optimizer.step()
    with torch.no_grad():
        rotations /= rotations.norm(dim=1, keepdim=True).clamp_min(1e-6)
        cloud = write_ply(*(p.cpu().numpy() for p in args))
        if mode in ("phone", "360"):
            samples = cloud.tolist() if track else []
            # Attach to the very pose selected for the panorama. The parent
            # reselects these by time, including when registration skips frames.
            for idx, (_, pose) in enumerate(
                select_frames(poses, len(times) if times else 1200, times)
            ):
                pose["ranges_mm"] = horizon_ranges(samples, pose, metric=bool(track))
                if mode == "phone":
                    panorama(pose, idx, render)
        Path("estimated.json").write_text(json.dumps(poses, allow_nan=False))


def panorama(pose, idx, render):
    # Inverse map each spherical direction to the dominant face of a 90 degree cube.
    yy, xx = np.mgrid[0:2048, 0:4096]
    yaw = (xx / 4096 - 0.5) * 2 * np.pi
    pitch = (0.5 - yy / 2048) * np.pi
    dirs = np.stack(
        [np.sin(yaw) * np.cos(pitch), np.sin(pitch), -np.cos(yaw) * np.cos(pitch)], axis=-1
    )
    output = np.zeros((2048, 4096, 3), dtype=np.uint8)
    for _i, axis in enumerate(np.vstack([np.eye(3), -np.eye(3)])):
        up = [0, 1, 0] if axis[1] == 0 else [0, 0, 1]
        right = np.cross(axis, up)
        mat = np.stack([right, np.cross(axis, right), axis])
        view = np.eye(4)
        view[:3, :3] = mat
        view[:3, 3] = -mat @ np.array([pose[k] for k in "xyz"])
        face = render(view, [[512, 0, 512], [0, 512, 512], [0, 0, 1]], 1024, 1024)
        uv = dirs @ mat.T
        valid = (uv[:, :, 2] > 0) & (uv[:, :, 2] >= np.abs(uv[:, :, :2]).max(2))
        coords = np.clip((512 + 512 * uv[valid, :2] / uv[valid, 2:]).astype(int), 0, 1023)
        output[valid] = (face.cpu().numpy()[coords[:, 1], coords[:, 0]].clip(0, 1) * 255).astype(
            "uint8"
        )
    checked_write(f"web-{idx}.jpg", output[:, :, ::-1])


if __name__ == "__main__":
    (prepare if sys.argv[1] == "prepare" else train)(sys.argv[2])
