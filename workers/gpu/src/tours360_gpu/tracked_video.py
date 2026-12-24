"""Metric phone reconstruction. Loaded only for jobs with measured camera poses.

Fit one centered, square-pixel pinhole camera from verified image matches.
The measured poses are priors, never evidence of image support on their own.
"""

from __future__ import annotations

import math
import sqlite3
from bisect import bisect_left
from contextlib import closing

import numpy as np

from tours360_gpu.handlers import JobFailure
from tours360_gpu.pipeline import Tools
from tours360_gpu.train_splat import orientation

# At 2 fps there are at most 1,200 views. Bound the additional CPU and memory
# cost independently of how much texture COLMAP finds in each image.
_MAX_FEATURES = 4_000_000
_MAX_OBSERVATIONS = 600_000
_MAX_FIT_PAIRS = 400
_MAX_SAMPLES_PER_PAIR = 64
_PAIR_BASE = 2**31 - 1


def _require(ok, reason):
    if not ok:
        raise JobFailure("input_unavailable", reason, retryable=False)


def _measurements(track, frame_times):
    _require(3 <= len(track) <= 18_000, "Invalid camera track length")
    times = [p["time_s"] for p in track]
    _require(
        3 <= len(frame_times) <= 1200
        and all(math.isfinite(t) for t in [*times, *frame_times])
        and all(b > a for a, b in zip(times, times[1:], strict=False))
        and all(b > a for a, b in zip(frame_times, frame_times[1:], strict=False)),
        "Invalid camera timestamps",
    )
    centers, rotations, quaternions = [], [], []
    last = -1
    for t in frame_times:
        idx = bisect_left(times, t)
        k = min(range(max(0, idx - 1), min(idx + 1, len(times))), key=lambda i: abs(times[i] - t))
        _require(k > last and abs(t - times[k]) <= 0.010, "Camera timestamp mismatch")
        last = k
        p = track[k]
        centers.append([p[a] for a in "xyz"])
        q = np.array([p[a] for a in ("qx", "qy", "qz", "qw")], dtype=float)
        norm = np.linalg.norm(q)
        _require(0.99 <= norm <= 1.01, "Invalid camera orientation")
        x, y, z, w = q / norm
        # Camera-to-world ARKit -> world-to-camera COLMAP: Rx(pi) * inverse(q).
        quaternions.append([x, w, z, -y])
        rotations.append(orientation(p).T)
    centers = np.asarray(centers, dtype=float)
    _require(
        np.isfinite(centers).all()
        and np.max(np.linalg.norm(centers - centers.mean(axis=0), axis=1)) >= 0.25,
        "Insufficient camera motion",
    )
    return centers, np.asarray(rotations), quaternions


def _pairs(db, index, centers, rotations):
    # Use only image pairs with both rotation and parallax. Straight forward
    # motion alone can leave the focal length completely unobservable.
    for (pid,) in db.execute(
        "SELECT pair_id FROM two_view_geometries WHERE rows>=15 ORDER BY pair_id"
    ):
        first, second = divmod(pid, _PAIR_BASE)
        i, j = index[first], index[second]
        a = rotations[j] @ rotations[i].T
        if np.trace(a) > 1 + 2 * math.cos(math.radians(5)):
            continue
        b = rotations[j] @ (centers[i] - centers[j])
        distance = np.linalg.norm(b)
        if distance < 0.10:
            continue
        x, y, z = b / distance
        essential = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]]) @ a
        yield pid, i, j, essential


def _residuals(samples):
    # Sampson distance in pixels. For centered observations x=(u,v,f),
    # x2.T E x1 and the squared gradient norm are quadratic in focal length.
    numerators, denominators = [], []
    for e, u, v in samples:
        a = u @ e[:2, :2].T
        numerators.append(
            np.column_stack([(v * a).sum(1), v @ e[:2, 2] + u @ e[2, :2], np.full(len(u), e[2, 2])])
        )
        line = np.column_stack([a, v @ e[:2, :2]])
        slope = np.r_[e[:2, 2], e[2, :2]]
        denominators.append(
            np.column_stack(
                [(line * line).sum(1), 2 * line @ slope, np.full(len(line), slope @ slope)]
            )
        )
    x, y, z = np.concatenate(numerators).T
    p, q, r = np.concatenate(denominators).T

    def distance(f):
        return np.abs(x + f * (y + f * z)) / np.sqrt(np.maximum(p + f * (q + f * r), 1.0e-12))

    return distance


def _fit(distance, size):
    trials = np.geomspace(0.2 * size, 4 * size, 141)
    for _ in range(3):
        k = np.argmin([np.mean(np.minimum(distance(f) ** 2, 16)) for f in trials])
        _require(0 < k < len(trials) - 1, "Unconstrained camera focal length")
        best = trials[k]
        trials = np.linspace(trials[k - 1], trials[k + 1], 25)
    return best


def _calibrate(db, index, centers, rotations, keypoints, w, h):
    pairs = list(_pairs(db, index, centers, rotations))
    _require(len(pairs) >= 6, "Insufficient camera turns with translation")
    samples = []
    for k in np.linspace(0, len(pairs) - 1, min(len(pairs), _MAX_FIT_PAIRS), dtype=int):
        pid, i, j, e = pairs[k]
        (blob,) = db.execute(
            "SELECT data FROM two_view_geometries WHERE pair_id=?", (pid,)
        ).fetchone()
        ids = np.frombuffer(blob, dtype="<u4").reshape(-1, 2)
        ids = ids[np.linspace(0, len(ids) - 1, min(len(ids), _MAX_SAMPLES_PER_PAIR), dtype=int)]
        samples.append(
            (e, keypoints[i][ids[:, 0]] - [w / 2, h / 2], keypoints[j][ids[:, 1]] - [w / 2, h / 2])
        )
    # Hold out entire pairs. Reject flat optima as well as disagreement.
    train = _residuals(samples[::2])
    check = _residuals(samples[1::2])
    f = _fit(train, max(w, h))
    other = _fit(check, max(w, h))
    residual = check(f)
    agreement = np.mean(residual <= 2)
    _require(
        len(residual) >= 100
        and abs(other - f) < 0.03 * f
        and agreement > 0.75
        and all(np.mean(check(scale * f) <= 2) < agreement - 0.2 for scale in (0.85, 1.15)),
        "Camera calibration does not match video",
    )
    return f


def _matvec(matrix, vector):
    return np.einsum("nij,nj->ni", matrix, vector)


def _verify_batch(batch, centers, rotations, keypoints, w, h, f, quadrants, links):
    # Predict each pixel without using that observation to triangulate the
    # point. Rotations about one center cannot supply the missing baseline.
    lengths = [len(obs) for _, obs in batch]
    ids = np.repeat(np.arange(len(batch)), lengths)
    observations = np.concatenate([obs for _, obs in batch])
    views = observations[:, 0]
    px = np.array([keypoints[i][j] for i, j in observations], dtype=float)
    rotation = rotations[views]
    origin = centers[views]
    offset = np.array([w / 2, h / 2])
    d = np.column_stack([(px - offset) / f, np.ones(len(px))])
    ray = _matvec(rotation.transpose(0, 2, 1), d)
    ray /= np.linalg.norm(ray, axis=1)[:, None]
    proj = np.eye(3) - ray[:, :, None] * ray[:, None, :]
    a = np.zeros((len(batch), 3, 3))
    b = np.zeros((len(batch), 3))
    rhs = _matvec(proj, origin)
    np.add.at(a, ids, proj)
    np.add.at(b, ids, rhs)
    system = a[ids] - proj
    valid = np.linalg.eigvalsh(system)[:, 0] > 0.0002
    estimate = np.zeros_like(origin)
    estimate[valid] = np.linalg.solve(system[valid], (b[ids] - rhs)[valid, :, None])[:, :, 0]

    def agrees(points):
        camera = _matvec(rotation, points - origin)
        uv = f * camera[:, :2] / np.maximum(camera[:, 2:], 1.0e-9) + offset
        return (camera[:, 2] > 0.05) & (np.linalg.norm(uv - px, axis=1) <= 2)

    xyz = np.array([point for point, _ in batch])[ids]
    good = valid & agrees(estimate) & agrees(xyz)
    supported = np.bincount(ids[good], minlength=len(batch)) >= 3
    good &= supported[ids]
    sector = (px[:, 0] > w / 2).astype(int) + 2 * (px[:, 1] > h / 2)
    np.add.at(quadrants, (views[good], sector[good]), 1)
    # Count shared landmarks only between consecutive observations of a
    # track to avoid quadratic work for long, widely visible tracks.
    order = np.lexsort((views[good], ids[good]))
    labels = ids[good][order]
    image = views[good][order]
    same = labels[1:] == labels[:-1]
    np.add.at(links, (image[:-1][same], image[1:][same]), 1)
    return supported


def _validate(folder, index, centers, rotations, keypoints, w, h, f):
    size = len(index)
    quadrants = np.zeros((size, 4), dtype=int)
    links = np.zeros((size, size), dtype=np.int32)
    total = 0
    batch = []
    lines = []
    pending = 0
    output = folder / "supported.txt"
    with (folder / "points3D.txt").open() as points, output.open("x") as out:

        def flush():
            keep = _verify_batch(batch, centers, rotations, keypoints, w, h, f, quadrants, links)
            out.writelines(line for line, ok in zip(lines, keep, strict=True) if ok)
            lines.clear()
            batch.clear()

        for line in points:
            if not line.strip() or line.startswith("#"):
                continue
            fields = line.split()
            obs = np.asarray(fields[8:], dtype=int).reshape(-1, 2)
            total += len(obs)
            _require(total <= _MAX_OBSERVATIONS, "Too many triangulated observations")
            if len(obs) < 3:
                continue
            obs[:, 0] = [index[i] for i in obs[:, 0]]
            batch.append((list(map(float, fields[1:4])), obs))
            lines.append(line)
            pending += len(obs)
            if pending >= 20_000:
                flush()
                pending = 0
        if batch:
            flush()
    _require(
        np.all(quadrants.sum(1) >= 20) and np.all((quadrants > 0).sum(1) >= 3),
        "Insufficient multi-view support for measured poses",
    )
    seen = set()
    todo = [0]
    connected = (links + links.T) >= 5
    while todo:
        view = todo.pop()
        if view not in seen:
            seen.add(view)
            todo.extend(np.flatnonzero(connected[view]))
    _require(len(seen) == size, "Disconnected camera track")
    # The trainer reads only XYZ/RGB from this file. Never train on unsupported points.
    output.replace(folder / "points3D.txt")


def triangulate_tracked(tools: Tools, track, frame_times):
    """Use no untracked fallback on calibration, timestamp or coverage failure."""
    centers, rotations, quaternions = _measurements(track, frame_times)
    root = tools.root
    prior = root / "measured"
    prior.mkdir()
    result = root / "triangulated"
    result.mkdir()
    with closing(sqlite3.connect(f"{(root / 'model.db').as_uri()}?mode=rw", uri=True)) as db:
        names = dict(db.execute("SELECT image_id,name FROM images"))
        # The sequential matcher uses overlap 10 and logarithmic long-range
        # pairs. Do not materialize an exhaustive graph on long recordings.
        (pairs,) = db.execute("SELECT COUNT(*) FROM two_view_geometries").fetchone()
        _require(pairs <= 24 * len(centers), "Too many image pairs")
        index = {i: int(name[:5]) for i, name in names.items()}
        _require(
            set(names.values()) == {f"{i:05d}-0.jpg" for i in range(len(centers))},
            "Camera frame list mismatch",
        )
        cameras = db.execute("SELECT camera_id,model,width,height FROM cameras").fetchall()
        _require(len(cameras) == 1 and cameras[0][1] == 1, "Expected one pinhole camera")
        camera, _, w, h = cameras[0]
        (count,) = db.execute("SELECT SUM(rows) FROM keypoints").fetchone()
        _require(0 < (count or 0) <= _MAX_FEATURES, "Unexpected number of camera features")
        keypoints = {
            index[i]: np.frombuffer(blob, dtype="<f4").reshape(n, c)[:, :2].copy()
            for i, n, c, blob in db.execute("SELECT image_id,rows,cols,data FROM keypoints")
        }
        # COLMAP requires every supplied image to be present in its match cache.
        active = set()
        for (pid,) in db.execute("SELECT pair_id FROM two_view_geometries WHERE rows>=15"):
            active.update(divmod(pid, _PAIR_BASE))
        _require(active == set(names), "Unmatched camera frames")
        f = _calibrate(db, index, centers, rotations, keypoints, w, h)
        params = np.array([f, f, w / 2, h / 2], dtype="<f8")
        db.execute("UPDATE cameras SET prior_focal_length=1,params=?", (params.tobytes(),))
        db.commit()
    (prior / "cameras.txt").write_text(f"{camera} PINHOLE {w} {h} {f} {f} {w / 2} {h / 2}\n")
    (prior / "points3D.txt").write_text("")
    with (prior / "images.txt").open("w") as out:
        for i, k in index.items():
            t = -rotations[k] @ centers[k]
            out.write(" ".join(map(str, [i, *quaternions[k], *t, camera, names[i]])) + "\n\n")
    tools.run(
        "colmap",
        "point_triangulator",
        "--database_path",
        "model.db",
        "--image_path",
        "images",
        "--input_path",
        "measured",
        "--output_path",
        "sparse",
        "--Mapper.num_threads",
        "1",
        "--refine_intrinsics",
        "0",
    )
    tools.run(
        "colmap",
        "model_converter",
        "--input_path",
        "sparse",
        "--output_path",
        "triangulated",
        "--output_type",
        "TXT",
    )
    _validate(result, index, centers, rotations, keypoints, w, h, f)
    # Use exactly the measured transforms and calibrated intrinsics that passed
    # validation. Nothing at the trainer's paths is created until all gates pass.
    for filename in ("cameras.txt", "images.txt"):
        (prior / filename).replace(root / filename)
    (result / "points3D.txt").replace(root / "points3D.txt")

    # Landmarks have passed the same multi-view and reprojection checks as
    # the trainer. Send only bounded plan geometry, never the raw feature set.
    from tours360_gpu.video_layout import estimate

    with (root / "points3D.txt").open() as src:
        xyz = np.fromiter(
            (float(v) for line in src for v in line.split(maxsplit=4)[1:4]), dtype=float
        )
    return estimate(xyz.reshape((-1, 3)), centers, frame_times)
