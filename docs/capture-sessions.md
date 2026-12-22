# Guided Capture Sessions API (Phase 0)

Additive API for the mobile capture client. Does **not** replace
`POST /upload` or the existing panorama tour create flow.

## Base path

`/api/v1/capture-sessions`

All endpoints require `Authorization: Bearer <supabase_jwt>`.

## Lifecycle

```text
draft → capturing → review → uploading → processing → ready
                              ↘ failed / cancelled
```

Phase 0 implements session CRUD, frame registration, cancel, and a **stub**
complete endpoint (marks `ready` without creating a tour). Tour generation
is Phase 5.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | `/capture-sessions` | Create session |
| GET | `/capture-sessions` | List sessions (`?status=&cursor=&limit=&include_total=`), CursorPage |
| GET | `/capture-sessions/{id}` | Detail + frames |
| PATCH | `/capture-sessions/{id}` | Update title/plan/status/progress |
| POST | `/capture-sessions/{id}/frames` | Register uploaded frame + metadata |
| POST | `/capture-sessions/{id}/complete` | Finish (stub processing) |
| POST | `/capture-sessions/{id}/cancel` | Cancel in-progress session |

## Create body

```json
{
  "title": "2BHK Walkthrough",
  "description": "optional",
  "plan": {
    "template": "2bhk",
    "rooms": [
      {
        "id": "room-living",
        "label": "Living Room",
        "size": "medium",
        "order_index": 0,
        "waypoints": [
          { "id": "wp-0", "index": 0, "label": "Center", "kind": "center" }
        ]
      }
    ]
  },
  "device_info": {
    "platform": "ios",
    "model": "iPhone15,2",
    "os_version": "18.0",
    "app_version": "0.1.0"
  }
}
```

## Frame registration

1. Upload binary via `POST /api/v1/upload` or presigned flow.
2. Register:

```json
{
  "room_id": "room-living",
  "room_label": "Living Room",
  "waypoint_id": "wp-0",
  "waypoint_index": 0,
  "frame_index": 2,
  "image_url": "https://…/frame.jpg",
  "media_file_id": "optional-media-uuid",
  "metadata": {
    "capture_mode": "multi_yaw",
    "timestamp_iso": "2026-07-22T12:00:00Z",
    "pose": {
      "yaw_deg": 90.0,
      "pitch_deg": -2.0,
      "roll_deg": 0.0,
      "tracking_backend": "imu_pdr",
      "tracking_quality": "good",
      "position_m": { "x": 0, "y": 0, "z": 0 },
      "position_frame": "session_local"
    },
    "camera": {
      "fov_h_deg": 65,
      "resolution": [4032, 3024]
    },
    "quality": {
      "blur_score": 0.85,
      "exposure_ok": true
    }
  }
}
```

Either `image_url` or `media_file_id` is required.

When `media_file_id` is supplied it must reference a `media_files` row owned by
the current user with `upload_status = 'complete'` (400 otherwise), so a frame
can never point at a file that does not exist or was not uploaded.

## Status transitions

Clients may only move forward through the capture states via PATCH
(`draft → capturing → review → uploading`, with `review ⇄ capturing` and
`uploading → review` allowed for reshoots). `processing`, `ready`, `failed`
and `cancelled` are server-controlled — `ready` is only reachable through
`POST /{id}/complete` (which requires at least one frame), and `cancel`
refuses `ready`/`failed` sessions.

## Row Level Security

Both tables enable RLS with per-owner policies. `capture_sessions.user_id` is
the local `users.id`, so policies resolve ownership through `users` in a
SECURITY DEFINER helper (`capture_session_owned_by` / `capture_frame_owned_by`)
that binds `auth.uid()` from the request JWT — same pattern as the flatmates
realtime authorization fix. Frame ownership is derived through its session.

## Migration

`supabase/migrations/20260722000001_capture_sessions.sql`

## Related code

- Models: `app/models/capture.py`
- Schemas: `app/schemas/capture.py`
- Service: `app/services/capture/sessions.py`
- Routes: `app/api/api_v1/endpoints/capture.py`

## Replay harness (tours v2 M1.0)

The replay harness turns a phone capture log into an equirect panorama and a
quality report, offline. It holds the first version of the pose-seeded stitch
that the `pano_stitch_v3` job (tours v2 WS1 M1.3) will use. It does not touch
the database or the API.

- Capture log contract: `360-tours/docs/capture-log-v1.md` (frames, `session.json`,
  optional `truth.json`). Conventions: CV camera frame (x right, y down, z
  forward); the log stores ARKit-frame quaternions.
- Code: `app/services/capture_stitch/` — `log_format.py` (parse and write the
  log), `geometry.py` (frame and equirect conventions), `synthetic.py` (render
  frames with known truth from an equirect), `align.py` (pose-seeded
  alignment), `compose.py` (equirect blend), `metrics.py`, `replay.py`.
- Alignment: SIFT; match only pairs whose seed axes overlap; reject a pair when
  the rotation from its homography is more than 3° from the seed prior, or when
  it has no homography; `BundleAdjusterReproj` with fixed intrinsics per
  connected component; each component is rotated to best fit its seed poses.
  Frames with no accepted pair keep their seed pose and are listed in
  `isolated`. The alignment seeds OpenCV's RNG, so one capture always gives
  one result.
- Composition: block gains and graph-cut seams are estimated on a 1024 px wide
  copy and applied at full resolution; a 5-band multiband blend joins the
  frames. 25 frames of 12 MP at 8192 px take about 15 s and 4.5 GB.

Commands:

```sh
# Synthetic capture with known truth from any equirect image
uv run python scripts/make_synthetic_capture.py <equirect> --out <dir> \
    [--camera main|ultrawide] [--jitter-deg 1] [--drift-deg 2] [--outliers 3,12] [--seed 7] \
    [--landscape --roll-deg 90]   # ARKit mode A shape: landscape sensor grid held in portrait

# Replay a capture log (directory or .zip): writes <out>/pano.jpg and <out>/report.json
uv run python scripts/replay_capture.py <session_dir_or_zip> --out <dir> [--width 8192]

# Evaluate on the local seed panoramas (git-ignored); writes <out>/summary.json
uv run python scripts/eval_capture_stitch.py --out <dir> [--limit 20] [--camera main|ultrawide]
```

`replay_capture.py` exits with code 2 when the capture log is invalid.

Report fields (`tours360.replay-report/1`):

| Field | Meaning |
|---|---|
| `components` | Sizes of the connected components of accepted pairs, largest first |
| `main_component_fraction` | Frames in the largest component / all frames |
| `isolated` | Frames with no accepted pair; they keep the seed pose |
| `pairs.kept` / `pairs.rejected` | Pairs that passed or failed the pose-prior gate |
| `pose_correction_deg` | Mean and max change from seed to refined pose (non-isolated frames) |
| `seam_residual_px_at_8192` | Mean and p95 angle between matched rays, in pixels of an 8192 px wide equirect. It only sees matched points |
| `overlap_diff_gray` | Mean grey difference (0–255) where two frames overlap, after gain compensation, at 2048 px wide. It needs no matches; compare it only between captures of the same room |
| `coverage` | Fraction of the output equirect covered by at least one frame |
| `tracking_good_fraction`, `capture_duration_s` | From the log |
| `truth_error_deg` | Only with `truth.json`: mean over all frames and max over the largest component, with the global rotation fitted on the largest component |
| `timings_s` | Load, align and compose time |
| `warnings` | For example, distortion in the log (the replay treats frames as pinhole) |

Tests: `uv run python -m pytest -q tests/unit/services/capture_stitch/` (pure
compute; a procedural panorama replaces the git-ignored seed set). Results of
the seed-set evaluation are in `360-tours/docs/VERIFICATION_LOG.md`.
