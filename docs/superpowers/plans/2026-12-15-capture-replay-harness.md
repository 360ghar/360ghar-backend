# Capture replay harness (tours v2 WS1 M1.0, backend part) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Read a phone capture log (frames + poses + intrinsics), align the frames with a pose-seeded bundle adjustment, compose an equirect panorama, and write a quality report — and make synthetic capture logs with known truth from any equirect panorama, so all of this is testable without a phone.

**Architecture:** A new pure-compute service package `app/services/capture_stitch/` (no DB, no network) holds the capture-log parser, geometry conventions, synthetic renderer, seeded alignment, composer, and metrics. Two thin CLIs in `scripts/` drive it. M1.3 later wraps the same package in a queue job.

**Tech Stack:** Python 3.12, OpenCV 5.0.0 (`opencv-python-headless`, `cv2.detail`), NumPy 2.4, Pydantic v2, pytest.

**Spec:** `360-tours/docs/design/2026-12-15-tours-v2-design.md` (WS1 M1.0, M1.3, Verification "Stitch"). The mobile half is `360-tours/mobile/docs/exec-plans/active/ws1-m1-0-capture-spike.md`.

## Global Constraints

- Work in place on the current branch (`refactor/untangle-2026-12-15`); commit after every task; identity `saksham1991999 <saksham1991999@gmail.com>`; no push.
- Every new `.py` file starts with `from __future__ import annotations` (after the module docstring).
- Every new module under `app/services/` is listed in `docs/repo-contract.json` → `documented_service_modules` in the same commit (`uv run python scripts/validate_docs_contracts.py` passes).
- Tests are pure compute: run with `uv run python -m pytest --noconftest -q tests/unit/services/capture_stitch/`. No DB, no network, no files outside `tmp_path`. Never set `TEST_DATABASE_URL` to hosted Supabase.
- `uv run ruff check app/ scripts/ tests/unit/services/capture_stitch/` and `uv run mypy app/services/capture_stitch/` pass.
- Seed panoramas (`seed_data/hardcoded/properties/*/equirectangular_images/`, 1774×887 WebP) are git-ignored. Tests must not need them; they are only for the optional local evaluation in Task 7.
- Angles in public APIs are degrees; internal math is radians.

### Conventions (pinned — every task uses these)

- **CV frame** (all internal math): camera +x right, +y down, +z forward. World: gravity-aligned, +y down, yaw origin = first frame's heading.
- **Capture-log frame** (on disk): ARKit — camera +x right, +y up, looks along −z; world +y up. Pose = camera-to-world rotation as unit quaternion `{w,x,y,z}`.
- **Conversion:** `C = diag(1, -1, -1)`; `R_cv = C @ R_arkit @ C` and back the same way.
- **Equirect:** column x ↔ `lon = ((x + 0.5) / W) * 2π − π`, row y ↔ `lat = π/2 − ((y + 0.5) / H) * π`, `H = W / 2`. For a CV world ray d: `lon = atan2(d.x, d.z)`, `lat = asin(−d.y / |d|)`.
- **Yaw/pitch → rotation:** `R_cv(yaw, pitch) = Ry(yaw) @ Rx(pitch)` with `Ry(a) = [[c,0,s],[0,1,0],[-s,0,c]]` (positive yaw turns right) and `Rx(a) = [[1,0,0],[0,c,-s],[0,s,c]]` (positive pitch looks up).
- **Matcher homography:** OpenCV's `BestOf2NearestMatcher` fits `H` on keypoints shifted by half the image size, mapping image `src_img_idx` → `dst_img_idx`. The relative rotation is `orthonormalize(Kc_j⁻¹ H Kc_i)` with `Kc = [[fx,0,cx−w/2],[0,fy,cy−h/2],[0,0,1]]`, and the prior is `R_j.T @ R_i`.

## Review Focus

1. A frame with no texture (white ceiling, blank wall) has no confident pair — expect it to keep its seed pose exactly, not drift. (Spike, 2026-12-15: whole-set bundle adjustment moved such frames by 23–35°.) → Task 4 `test_textureless_frame_keeps_seed_pose`.
2. A frame whose sensor pose is off by ≥ 5° — expect every pair touching it to fail the 3° gate, the frame to be listed in `isolated`, and to keep its seed pose. → Task 4 `test_outlier_frames_are_isolated`.
3. A frame that straddles yaw ±180° — expect no gap or hard seam at the panorama's left/right edge. → Task 5 `test_no_seam_gap_at_dateline`.
4. The zenith and nadir frames (contain a pole) — expect full-width footprint, no crash in the footprint unwrap. → Task 5 `test_pole_frames_cover_poles`.
5. A capture log whose frame file is missing, or whose `schema` is not `tours360.capture-log/1` — expect a clear `CaptureLogError` naming the file or field, not a stack trace from OpenCV. → Task 1 tests.

---

### Task 1: Capture log v1 contract and parser

**Files:**
- Create: `360-tours/docs/capture-log-v1.md` (contract prose — in the other repo; commit there too)
- Create: `360-tours/docs/capture-log-v1.example.json` (golden example, 2 frames)
- Create: `tests/fixtures/capture_log/v1_example.json` (byte-identical copy of the golden)
- Create: `app/services/capture_stitch/__init__.py`, `app/services/capture_stitch/log_format.py`
- Modify: `docs/repo-contract.json` (add `capture_stitch/log_format.py`; add `capture_stitch/__init__.py` only if the validator lists `__init__` files)
- Test: `tests/unit/services/capture_stitch/__init__.py`, `tests/unit/services/capture_stitch/test_log_format.py`

**Interfaces:**
- Produces (in `log_format.py`):
  - `SCHEMA_ID = "tours360.capture-log/1"`
  - `class CaptureLogError(ValueError)`
  - Pydantic models (strict, `extra="forbid"`): `Quat(w,x,y,z: float)`, `Vec3(x,y,z: float)`, `Intrinsics(fx,fy,cx,cy: float)`, `FrameTarget(index: int, yaw_deg: float, pitch_deg: float)`, `FramePose(orientation_quat: Quat, position_m: Vec3 | None, tracking_quality: Literal["good","limited","unavailable"], tracking_backend: Literal["arkit","coremotion","game_rotation_vector","synthetic"])`, `Exposure(duration_s: float, iso: float, locked: bool)`, `WhiteBalance(gains_rgb: tuple[float,float,float], locked: bool)`, `DeviceInfo(platform: Literal["ios","android","synthetic"], model: str, os_version: str, app_version: str)`, `Distortion(model: Literal["apple_lut"], lookup_table: list[float], center: tuple[float,float])` (reserved for M1.3; `null` in M1.0), `CaptureFrame(index, file, target: FrameTarget | None, timestamp_s, resolution: tuple[int,int], intrinsics, distortion: Distortion | None, pose, exposure: Exposure | None, white_balance: WhiteBalance | None)` — declare fields in exactly this order (it is the JSON key order), `CaptureLog(schema_: str (alias "schema"), session_id, created_at: str, mode: Literal["arkit_main","motion_ultrawide","tripod_reference","synthetic"], device, frames: list[CaptureFrame])`
  - `@dataclass(frozen=True) class LoadedCapture: log: CaptureLog; root: Path; frame_paths: list[Path]`
  - `def load_capture_log(path: Path) -> LoadedCapture` — `path` is a session directory or a `.zip` of one (extract to a temp dir that lives as long as the process; use `tempfile.mkdtemp`).
  - `def write_capture_log(log: CaptureLog, root: Path) -> Path` — writes `root/session.json` (UTF-8, `indent=2`, keys in model field order, trailing newline) and returns its path.

The contract doc states: directory layout `session.json` + `frames/NNNN.jpg`; pixels stored as delivered by the sensor (EXIF orientation 1); intrinsics and pose refer to that pixel grid; the conventions above; zip export for AirDrop; both repos keep a byte-identical copy of the example (`360-tours/docs/capture-log-v1.example.json`, backend `tests/fixtures/capture_log/v1_example.json`, mobile `app/test/fixtures/capture_log_v1_example.json`).

- [x] **Step 1: Write the failing tests**

```python
def test_example_round_trips_byte_identical(tmp_path):
    src = FIXTURES / "v1_example.json"
    log = CaptureLog.model_validate_json(src.read_text())
    out = write_capture_log(log, tmp_path)
    assert out.read_bytes() == src.read_bytes()

def test_load_resolves_frame_paths(tmp_path):  # copies example + creates frames/0000.jpg, 0001.jpg
    loaded = load_capture_log(tmp_path)
    assert [p.name for p in loaded.frame_paths] == ["0000.jpg", "0001.jpg"]

def test_load_from_zip(tmp_path): ...  # same as above via a .zip; same frame names

def test_wrong_schema_rejected(tmp_path):  # schema "tours360.capture-log/2"
    with pytest.raises(CaptureLogError, match="schema"): load_capture_log(tmp_path)

def test_missing_frame_file_named(tmp_path):  # frames/0001.jpg absent
    with pytest.raises(CaptureLogError, match="frames/0001.jpg"): load_capture_log(tmp_path)

def test_non_unit_quaternion_rejected(tmp_path):  # |q| = 1.2
    with pytest.raises(CaptureLogError, match="orientation_quat"): load_capture_log(tmp_path)
```

Quaternion check: reject when `abs(|q| − 1) > 1e-3`. Pydantic `ValidationError` is wrapped into `CaptureLogError` with the field path in the message.

- [x] **Step 2: Run tests — expect FAIL (module missing)**
  `uv run python -m pytest --noconftest -q tests/unit/services/capture_stitch/test_log_format.py`
- [x] **Step 3: Write the contract doc, the example JSON (copy it to the backend fixture), and implement `log_format.py`**
- [x] **Step 4: Run tests — expect PASS**; run `uv run python scripts/validate_docs_contracts.py` — expect no errors.
- [x] **Step 5: Commit both repos**
  - `360-tours`: `git add docs/capture-log-v1.md docs/capture-log-v1.example.json && git commit -m "docs: add capture log v1 contract"`
  - backend: `git add app/services/capture_stitch tests/unit/services/capture_stitch tests/fixtures/capture_log docs/repo-contract.json && git commit -m "feat(capture-stitch): parse capture log v1"`

### Task 2: Geometry conventions

**Files:**
- Create: `app/services/capture_stitch/geometry.py`; register in `docs/repo-contract.json`
- Test: `tests/unit/services/capture_stitch/test_geometry.py`

**Interfaces:**
- Produces (all `np.ndarray` float64):
  - `ARKIT_TO_CV: np.ndarray` (= `diag(1,-1,-1)`)
  - `quat_to_matrix(q: Quat) -> np.ndarray`, `matrix_to_quat(r: np.ndarray) -> Quat` (w ≥ 0)
  - `arkit_to_cv(r: np.ndarray) -> np.ndarray`, `cv_to_arkit(r: np.ndarray) -> np.ndarray`
  - `rotation_from_yaw_pitch(yaw_deg: float, pitch_deg: float) -> np.ndarray` (CV)
  - `yaw_pitch_from_rotation(r_cv: np.ndarray) -> tuple[float, float]` (degrees, of the optical axis)
  - `rotation_angle_deg(a: np.ndarray, b: np.ndarray) -> float`
  - `axis_angle(axis: np.ndarray, angle_deg: float) -> np.ndarray`
  - `best_fit_rotation(targets: list[np.ndarray], sources: list[np.ndarray]) -> np.ndarray` — `G` minimising Σ‖G·sᵢ − tᵢ‖ (SVD of Σ tᵢ sᵢᵀ, det fixed to +1)
  - `intrinsics_matrix(i: Intrinsics) -> np.ndarray`
  - `equirect_lonlat(width: int) -> tuple[np.ndarray, np.ndarray]` (per-pixel lon, lat grids, shape `(W/2, W)`)
  - `lonlat_to_rays(lon: np.ndarray, lat: np.ndarray) -> np.ndarray` (…×3 unit CV rays)
  - `rays_to_lonlat(rays: np.ndarray) -> tuple[np.ndarray, np.ndarray]`

- [x] **Step 1: Write the failing tests**

```python
def test_quat_round_trip(): # 50 random rotations: rotation_angle_deg(quat_to_matrix(matrix_to_quat(R)), R) < 1e-9
def test_arkit_identity_is_cv_identity(): assert np.allclose(arkit_to_cv(np.eye(3)), np.eye(3))
def test_arkit_cv_round_trip(): # random R: cv_to_arkit(arkit_to_cv(R)) == R
def test_yaw_90_looks_at_plus_x(): assert np.allclose(rotation_from_yaw_pitch(90, 0)[:, 2], [1, 0, 0], atol=1e-12)
def test_pitch_30_looks_up(): assert np.allclose(rotation_from_yaw_pitch(0, 30)[:, 2], [0, -0.5, np.sqrt(3) / 2])
def test_yaw_pitch_round_trip(): # yaw in [-179,179], pitch in [-89,89] step grid → recovered within 1e-9
def test_equirect_pixel_centres():  # W=8 → lon[0, 4] == π/8, lat[2, 0] == −π/8, lon[0, 0] == −7π/8
def test_forward_ray():  # lonlat_to_rays(0.0, 0.0) == [0, 0, 1]; rays_to_lonlat of [1, 0, 0] == (π/2, 0); of [0, −1, 0] has lat == π/2
def test_best_fit_rotation_recovers_offset(): # tᵢ = G·sᵢ for random G → returned G within 1e-9 deg
```

- [x] **Step 2: Run — expect FAIL.** `uv run python -m pytest --noconftest -q tests/unit/services/capture_stitch/test_geometry.py`
- [x] **Step 3: Implement `geometry.py`** (NumPy only; `cv2.Rodrigues` allowed for `axis_angle`).
- [x] **Step 4: Run — expect PASS.**
- [x] **Step 5: Commit** `git add app/services/capture_stitch/geometry.py tests/unit/services/capture_stitch/test_geometry.py docs/repo-contract.json && git commit -m "feat(capture-stitch): add frame and equirect conventions"`

### Task 3: Synthetic capture generator

**Files:**
- Create: `app/services/capture_stitch/synthetic.py`; register in `docs/repo-contract.json`
- Create: `scripts/make_synthetic_capture.py`
- Create: `tests/unit/services/capture_stitch/_pano.py` (test helper, not a test module)
- Test: `tests/unit/services/capture_stitch/test_synthetic.py`

**Interfaces:**
- Consumes: Task 1 `CaptureLog`, `write_capture_log`; Task 2 geometry.
- Produces:
  - `@dataclass(frozen=True) class CameraModel: width: int; height: int; fx: float` (square pixels, principal point at centre). Presets `PHONE_MAIN = CameraModel(480, 640, 470.0)` (≈ 54°×69°, portrait) and `PHONE_ULTRAWIDE = CameraModel(480, 640, 250.0)` (≈ 88°×104°).
  - `plan_targets(camera: CameraModel, overlap: float = 0.30) -> list[tuple[float, float]]` — the same rings as mobile `CaptureTargetPlanner.createPlan` (`app/lib/features/capture/domain/capture_targets.dart:221`), then one nadir target `(0.0, -90.0)`.
  - `render_pinhole(pano: np.ndarray, camera: CameraModel, r_cv: np.ndarray) -> np.ndarray` — `cv2.remap`, `INTER_LINEAR`, `BORDER_WRAP`, using the Task 2 conventions.
  - `@dataclass(frozen=True) class NoiseModel: jitter_deg: float = 1.0; drift_deg: float = 2.0; outliers: tuple[int, ...] = (); outlier_deg: float = 5.0; seed: int = 7`. Seed pose of frame k (of n) = `Ry(drift_deg·k/(n−1)) @ R_true @ axis_angle(random axis, U(0, jitter_deg))`, then for k in `outliers` right-multiply `axis_angle(random axis, outlier_deg)`. Use `np.random.default_rng(seed)`.
  - `make_synthetic_capture(pano: np.ndarray, out_dir: Path, camera: CameraModel = PHONE_MAIN, noise: NoiseModel = NoiseModel(), source_name: str = "synthetic") -> Path` — writes frames (`frames/NNNN.jpg`, JPEG q95), `session.json` (`mode="synthetic"`, `tracking_backend="synthetic"`, `tracking_quality="good"`, `timestamp_s = 1.5·k`, poses in ARKit convention), and `truth.json` = `{"schema": "tours360.capture-truth/1", "source": source_name, "frames": [{"index": k, "orientation_quat": {...}}]}`. Returns `out_dir`.
  - Test helper `make_test_pano(width: int = 1024, seed: int = 0) -> np.ndarray` — deterministic, SIFT-rich: sum of five octaves of uniform noise grids (8, 16, 32, 64, 128 cells across) upscaled with `INTER_CUBIC`, plus 200 random filled rectangles and circles; uint8 BGR, shape `(width/2, width, 3)`.
- CLI: `uv run python scripts/make_synthetic_capture.py <equirect> --out <dir> [--camera main|ultrawide] [--jitter-deg 1] [--drift-deg 2] [--outliers 3,12] [--seed 7]`.

- [x] **Step 1: Write the failing tests**

```python
def test_plan_matches_mobile_planner_main():  # PHONE_MAIN fov ≈ 54.1×68.5 → 25 targets incl. nadir (mobile 24 + 1)
    t = plan_targets(PHONE_MAIN); assert len(t) == 25 and t[-1] == (0.0, -90.0)
def test_render_centre_samples_forward_pixel():  # pano with a 9×9 red block at lon 0, lat 0 → render with R=I: centre pixel red
def test_render_yaw_90_samples_east():  # red block at lon +90° → render with rotation_from_yaw_pitch(90,0): centre red
def test_synthetic_capture_is_loadable(tmp_path):  # make_synthetic_capture(make_test_pano(512), tmp_path) → load_capture_log ok; 25 frames; truth.json has 25 entries
def test_seed_noise_within_model(tmp_path):  # jitter 1, drift 2, no outliers → every seed-vs-truth angle ≤ 3.0°; outliers=(3,) → frame 3 angle ≥ 3.0°
```

- [x] **Step 2: Run — expect FAIL.**
- [x] **Step 3: Implement `synthetic.py`, the helper, and the CLI.**
- [x] **Step 4: Run — expect PASS.**
- [x] **Step 5: Commit** `git commit -m "feat(capture-stitch): generate synthetic captures with known truth"`

### Task 4: Pose-seeded alignment

**Files:**
- Create: `app/services/capture_stitch/align.py`; register in `docs/repo-contract.json`
- Test: `tests/unit/services/capture_stitch/test_align.py`

**Interfaces:**
- Consumes: Task 2 geometry; Task 3 `make_synthetic_capture`, `make_test_pano` (tests only).
- Produces:
  - `GATE_DEG = 3.0`, `CONF_THRESH = 1.0`
  - `relative_rotation_from_homography(h: np.ndarray, k_i: np.ndarray, k_j: np.ndarray, size_i: tuple[int,int], size_j: tuple[int,int]) -> np.ndarray` (see Conventions; SVD orthonormalise, fix det to +1)
  - `@dataclass class AlignmentResult: rotations_cv: list[np.ndarray]; seeds_cv: list[np.ndarray]; components: list[list[int]]; isolated: list[int]; pairs_kept: int; pairs_rejected: int; features: list[cv2.detail.ImageFeatures]; matches: list[cv2.detail.MatchesInfo]`
  - `align_frames(images: list[np.ndarray], intrinsics: list[np.ndarray], seeds_cv: list[np.ndarray], gate_deg: float = GATE_DEG) -> AlignmentResult`

Algorithm (decided by the 2026-12-15 spike — keep it):
1. Features: `cv2.SIFT_create(nfeatures=2000)` via `cv2.detail.computeImageFeatures2` on each image (grayscale is fine); set `img_idx = i`.
2. Pair mask: `mask[i, j] = 1` when `i ≠ j` and the angle between the seed optical axes (`seed[:, 2]`) is below `max(hfov_i, vfov_i)`.
3. Match: `cv2.detail_BestOf2NearestMatcher(False, 0.3).apply2(features, mask)`.
4. Gate (`_gate_pairs`): decide each pair once from its `i < j` entry with `confidence > 0`: compute the relative rotation from `H` and the prior `seed_j.T @ seed_i`; if they differ by more than `gate_deg`, or `H` is missing (OpenCV can return `confidence > 1` with no `H`), set `confidence = 0` and `num_inliers = 0` on both directions.
5. Components: connected components of the graph whose edges are matches with `confidence > CONF_THRESH`.
6. **Bundle adjustment per component** of size ≥ 2 only: build sub-lists of `ImageFeatures` and `MatchesInfo` re-indexed to the component (copy fields into new objects; keep `src_img_idx = −1` entries as −1), `CameraParams` from the seeds (`focal = fx`, `aspect = fy/fx`, `ppx = cx`, `ppy = cy`, `R` float32), `cv2.detail_BundleAdjusterReproj()` with `setConfThresh(CONF_THRESH)` and a zero `setRefinementMask` (intrinsics fixed). Changed from `BundleAdjusterRay` during execution: the Ray adjuster refines focal length whatever the mask says. If `apply` returns `ok = False`, keep that component at its seeds and add a warning.
7. Gauge: per component, `G = best_fit_rotation(seeds, adjusted)`; final `R = G @ R_adjusted`.
8. Frames in components of size 1 keep their seed exactly and are listed in `isolated`.

- [x] **Step 1: Write the failing tests** (fixture: `make_test_pano(2048)` — a 1024-wide pano upsamples too much for sharp keypoints — and `PHONE_MAIN`)

```python
def test_relative_rotation_from_exact_homography():  # H = Kc_j R_j.T R_i Kc_i⁻¹ from two known rotations → angle to prior < 1e-6
def test_recovers_rotations_under_drift_noise(tmp_path):  # NoiseModel(1.0, 2.0)
    # error vs truth after best_fit_rotation(truth, result): max over connected frames < 0.5°, mean over all < 0.3°
def test_outlier_frames_are_isolated(tmp_path):  # outliers=(3, 12)
    assert {3, 12} <= set(res.isolated); assert np.allclose(res.rotations_cv[3], res.seeds_cv[3])
def test_textureless_frame_keeps_seed_pose(tmp_path):  # replace image 5 with flat grey (128)
    assert 5 in res.isolated; assert np.allclose(res.rotations_cv[5], res.seeds_cv[5])
    # and every other frame still meets the 0.5° connected bound
```

Spike reference (3 seed living rooms, `PHONE_MAIN`, jitter 1°, drift 2°): mean error 0.77° → 0.13–0.15°; connected frames ≤ 0.4°; isolated frames keep seed error (≤ 0.74°). Record the procedural-pano numbers in the mobile ExecPlan's Artifacts.

- [x] **Step 2: Run — expect FAIL.**
- [x] **Step 3: Implement `align.py`.**
- [x] **Step 4: Run — expect PASS.**
- [x] **Step 5: Commit** `git commit -m "feat(capture-stitch): pose-seeded alignment with per-component bundle adjustment"`

### Task 5: Equirect composer

**Files:**
- Create: `app/services/capture_stitch/compose.py`; register in `docs/repo-contract.json`
- Test: `tests/unit/services/capture_stitch/test_compose.py`

**Interfaces:**
- Consumes: Task 2 geometry; Task 4 `AlignmentResult.rotations_cv`.
- Produces:
  - `@dataclass class ComposeResult: pano: np.ndarray (uint8 BGR, H×W); coverage: float; placements: int`
  - `compose_equirect(images: list[np.ndarray], intrinsics: list[np.ndarray], rotations_cv: list[np.ndarray], width: int) -> ComposeResult`

Algorithm:
1. Footprint per frame: map border pixels (every 8 px) and the centre through `R` to lon/lat. The footprint is full width (`lon ∈ [−π, π)`) and reaches the pole when a pole ray (`(0,∓1,0)` CV) has camera z > 0 and projects inside the image grown by 2 px (top-ring frames touch the zenith with their top edge), or when the unwrapped lon range is ≥ 300°. Otherwise unwrap lon around the centre ray's lon.
2. Extended canvas: `pad` = smallest multiple of 64 px ≥ the largest overhang past `[−π, π)`; canvas width `W + 2·pad`, height `W/2`; canvas x = equirect x + pad.
3. Placement: warp each frame into its footprint bbox with `cv2.remap` (output pixel → lon/lat → CV ray → `R.T @ ray` → valid if z > 0 and the projected pixel is inside the image). A footprint that spills past the right edge is placed again shifted by −W; past the left edge, again shifted by +W. Pole frames are placed once at full width.
4. `cv2.detail_BlocksGainCompensator()` over all placements; `cv2.detail_GraphCutSeamFinder("COST_COLOR")` at a scale where the canvas is 1024 px wide (resize masks back with `INTER_NEAREST`, then AND with the full-scale masks); `cv2.detail_MultiBandBlender(0, 5)` (5 bands).
5. Crop `[:, pad : pad + W]`. `coverage` = fraction of cropped pixels with blend mask > 0.

- [x] **Step 1: Write the failing tests** (synthetic capture from `make_test_pano(1024)`, rotations = truth, `width=1024`)

```python
def test_compose_reproduces_source():  # coverage ≥ 0.98; mean abs error vs source over rows 10 %–90 % < 10 (0–255 scale)
def test_no_seam_gap_at_dateline():  # mean abs diff between column 0 and column W−1 ≤ 2 × mean abs diff between adjacent interior columns
def test_pole_frames_cover_poles():  # top 2 % and bottom 2 % of rows: coverage ≥ 0.95
def test_output_shape():  # width 2048 → pano.shape == (1024, 2048, 3), dtype uint8
```

- [x] **Step 2: Run — expect FAIL.**
- [x] **Step 3: Implement `compose.py`.** Record the measured MAE in the mobile ExecPlan's Artifacts; if the 10 limit is too loose or too tight against the first real run, change it there with a Decision Log entry.
- [x] **Step 4: Run — expect PASS.**
- [x] **Step 5: Commit** `git commit -m "feat(capture-stitch): compose equirect with gain, graph-cut seams and multiband blend"`

### Task 6: Metrics, replay pipeline and CLI

**Files:**
- Create: `app/services/capture_stitch/metrics.py`, `app/services/capture_stitch/replay.py`; register both
- Create: `scripts/replay_capture.py`
- Test: `tests/unit/services/capture_stitch/test_replay.py`

**Interfaces:**
- Consumes: Tasks 1–5.
- Produces:
  - `seam_residual_px(result: AlignmentResult, intrinsics: list[np.ndarray], ref_width: int = 8192) -> tuple[float, float]` — over every inlier match of every kept pair (`confidence > CONF_THRESH`): angle between the two back-projected world rays × `ref_width / (2π)`; returns `(mean, p95)`. Keypoints come from `features[src].keypoints[m.queryIdx]` and `features[dst].keypoints[m.trainIdx]`, inliers from `inliers_mask`.
  - `pose_correction_deg(result: AlignmentResult) -> tuple[float, float]` — `(mean, max)` of `rotation_angle_deg(seed, refined)` over non-isolated frames (how wrong the phone's pose was).
  - `truth_error_deg(rotations_cv: list[np.ndarray], truth_cv: list[np.ndarray], main_component: list[int]) -> tuple[float, float]` — global rotation fitted on the largest component; `(mean over all, max over main_component)`. Changed during execution from a fit over all frames, which let isolated seeds skew the main component.
  - `REPORT_SCHEMA = "tours360.replay-report/1"`
  - `replay_capture(capture: Path, out_dir: Path, width: int = 8192) -> dict` — load (Task 1), convert poses to CV, run `align_frames`, `compose_equirect`, write `out_dir/pano.jpg` (q92) and `out_dir/report.json`, return the report dict:
    `{"schema", "session_id", "mode", "frames", "components": [sizes, largest first], "isolated": [...], "pairs": {"kept", "rejected"}, "pose_correction_deg": {"mean", "max"}, "seam_residual_px_at_8192": {"mean", "p95"}, "coverage", "tracking_good_fraction", "capture_duration_s", "truth_error_deg": {"mean", "max_main"} | null, "output": {"file": "pano.jpg", "width"}, "timings_s": {"load", "align", "compose"}}`
    `truth_error_deg` is filled when `truth.json` exists next to `session.json`.
- CLI: `uv run python scripts/replay_capture.py <session_dir_or_zip> --out <dir> [--width 8192]` prints the report as JSON; exit code 0, or 2 on `CaptureLogError` (message to stderr).

- [x] **Step 1: Write the failing tests**

```python
def test_replay_synthetic_end_to_end(tmp_path):  # make_synthetic_capture(make_test_pano(1024), …); replay_capture(…, width=1024)
    r = json.loads((out / "report.json").read_text())
    assert r["schema"] == "tours360.replay-report/1" and (out / "pano.jpg").exists()
    assert r["truth_error_deg"]["max_main"] < 0.5 and r["coverage"] >= 0.98
    assert r["seam_residual_px_at_8192"]["mean"] < 2.5
def test_seam_residual_small_for_truth():  # align result with rotations replaced by truth → mean < 2.0 px at 8192
# 1 px of a 480×640, f=470 frame ≈ 0.12° ≈ 2.8 px at 8192, so these limits sit near keypoint noise.
def test_cli_bad_log_exit_code(tmp_path):  # subprocess on a dir with schema v2 → returncode 2, stderr mentions "schema"
```

- [x] **Step 2: Run — expect FAIL.**
- [x] **Step 3: Implement `metrics.py`, `replay.py`, and the CLI.** If a residual limit fails on the procedural pano, report the measured value in the mobile ExecPlan instead of loosening it silently.
- [x] **Step 4: Run the whole package** `uv run python -m pytest --noconftest -q tests/unit/services/capture_stitch/` — expect all PASS; `uv run ruff check app/ scripts/ tests/unit/services/capture_stitch/`; `uv run mypy app/services/capture_stitch/`; `uv run python scripts/validate_docs_contracts.py`.
- [x] **Step 5: Commit** `git commit -m "feat(capture-stitch): replay capture logs into panorama and quality report"`

### Task 7: Local evaluation on the seed set and docs

**Files:**
- Create: `scripts/eval_capture_stitch.py`
- Modify: `docs/capture-sessions.md` (add a short "Replay harness (tours v2 M1.0)" section: purpose, the two CLIs, the report fields, the conventions link to `360-tours/docs/capture-log-v1.md`)
- Modify: `360-tours/docs/VERIFICATION_LOG.md` (results table) — other repo

**Interfaces:**
- CLI: `uv run python scripts/eval_capture_stitch.py [--seed-dir seed_data/hardcoded/properties] [--limit 20] [--camera main|ultrawide] --out <dir>` — for each of the first `--limit` panoramas (sorted paths), make a synthetic capture (default `NoiseModel`), replay at width 2048, collect `truth_error_deg`, `isolated`, `coverage`, `seam_residual_px_at_8192`; write `summary.json` with per-pano rows and medians; exit 0 with a message when `--seed-dir` does not exist.

- [x] **Step 1: Implement the script** (no test — it is a local evaluation wrapper around tested code).
- [x] **Step 2: Run** `uv run python scripts/eval_capture_stitch.py --limit 20 --out /tmp/…/eval` for `main` and `ultrawide`. Expected: median `truth_error_deg.mean` < 0.3°, median coverage ≥ 0.98.
- [x] **Step 3: Record** both result tables (date, command, medians, worst 3 panoramas) in `360-tours/docs/VERIFICATION_LOG.md` and the mobile ExecPlan's Artifacts.
- [x] **Step 4: Commit both repos**
  - backend: `git commit -m "feat(capture-stitch): add seed-set evaluation script and docs"`
  - `360-tours`: `git commit -m "docs: record capture replay evaluation"`

## Execution notes (2026-12-16)

Changes made after review, beyond the tasks above. Evidence is in `360-tours/docs/VERIFICATION_LOG.md` and the mobile ExecPlan.

- `align_frames` calls `cv2.setRNGSeed(RNG_SEED)` first: the matcher drew from OpenCV's global RNG, so one capture gave different pairs from run to run. Test: `test_alignment_is_repeatable`.
- `compose_equirect` estimates block gains on the 1024 px seam copy and applies them at full resolution; full-resolution estimation was killed at 8192 px for 12 MP frames.
- `ComposeResult.overlap_diff` and report fields `overlap_diff_gray` and `main_component_fraction`: seam residual cannot see frames outside the match graph. Test: `test_overlap_diff_sees_misplaced_frames`.
- `replay_capture` warns when a log carries distortion.
- `CameraModel(cx, cy)` and `make_synthetic_capture(roll_deg=...)` produce the ARKit mode-A shape (landscape grid, portrait hold, off-centre principal point). Tests: `test_replay_mode_a_shape`, and ARKit convention pins in `test_geometry.py`.
