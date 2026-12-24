# Guided capture sessions

Use the authenticated API under /api/v1/capture-sessions. Use the local
user ID from the token. A user can see only their own sessions.

## Start or resume

1. Get consent before capture and upload. Request location permission
   separately. A missing GPS fix does not prevent capture.
2. Save a new `Idempotency-Key` for this attempt before the first POST. Use
   the same key and JSON after a lost response. The server returns the same
   live resource. A different request with the same key returns 409
   `IDEMPOTENCY_KEY_CONFLICT`. A deleted tour returns 404. A new attempt
   needs a new key. POST /api/v1/tours has the same retry rule.
3. POST a title and the optional description, plan, device_info, capture_meta
   and location. The response gives an id and a tour_id. Send the actual
   capture mode, lens and pose source in capture_meta. When supplied,
   capture_meta must include capture_mode. A title-only request remains
   valid. Supply its mode when completing the session. The compact
   JSON object with capture_meta and device_info can use up to 7800 UTF-8
   bytes on create. Leave room for the server's measurements.
4. Supply tour_id for an existing tour that the user owns. Otherwise the
   server adds a private draft and returns created_tour=true. For a new
   draft, property_id requires property ownership or an administrator.
5. For location, send latitude and longitude together. Optional values are
   altitude_m, accuracy_m, heading_deg and heading_accuracy_deg. A capture
   can fill empty values. It cannot overwrite an owner correction. The
   owner can GET or PATCH `/api/v1/tours/{tour_id}/location`. Clear both
   coordinates to remove the public marker. An address stays private.

GET /api/v1/capture-sessions returns a cursor page. Use status, limit,
cursor and include_total to filter and page the list. GET
`/api/v1/capture-sessions/{id}` includes the registered frames.

## Register each frame

1. POST `/api/v1/tours/{tour_id}/uploads` with kind=capture_frame, the
   filename, content_type=image/jpeg and size_bytes. The limit is 50 MiB.
2. PUT the bytes to the signed URL with the returned headers. Keep the
   private key. Do not persist the signed URL or send it as image_url.
3. POST `/api/v1/capture-sessions/{id}/frames` with the following fields.
   The example shows the sensor grid before EXIF rotation. Replace the
   sample key with the one from the ticket.

    {
      "room_id": "living",
      "room_label": "Living room",
      "waypoint_id": "centre",
      "waypoint_index": 0,
      "frame_index": 0,
      "r2_key": "t/0123456789abcdef01234567/frames/0123456789abcdef0123456789abcdef.jpg",
      "metadata": {
        "timestamp_s": 0.35,
        "pose": {
          "orientation_quat": {"w": 1, "x": 0, "y": 0, "z": 0},
          "tracking_backend": "game_rotation_vector",
          "tracking_quality": "good"
        },
        "camera": {
          "intrinsics": {"fx": 1460, "fy": 1460, "cx": 2015.5, "cy": 1511.5},
          "resolution": [4032, 3024],
          "distortion": null
        },
        "exposure": {"duration_s": 0.01, "iso": 200, "locked": true},
        "white_balance": {"gains_rgb": [1.1, 1, 1.05], "locked": true},
        "target": {"index": 0, "yaw_deg": 0, "pitch_deg": 0}
      }
    }

Frame metadata retains the legacy capture_mode default of multi_yaw.
It never supplies the session mode or the calibrated stitch mode.

Use exactly one frame source. A private r2_key must belong to the
session's tour and exist in storage. A foreign key returns 404 and a
missing object returns 409. A legacy media_file_id must belong to the
caller and have upload_status=complete. A legacy image_url must use
HTTP or HTTPS. Only HTTPS on a permitted frame host can enter the stitch.

A repeat of the same session, room, waypoint and frame index replaces
that frame before completion. Keep those four identifiers stable across
network retries. The first frame advances draft to capturing.

## Complete and follow the jobs

POST `/api/v1/capture-sessions/{id}/complete` without a body to add scenes
when the session has a mode. For a session created without a mode,
supply the selected mode in the body, e.g. `{"capture_mode":"arkit_main"}`.
The server first checks for frames, a stitchable waypoint and valid
replacement waypoints. If those checks pass and neither the session nor
the request specifies a mode, it returns 400 `CAPTURE_MODE_REQUIRED`
before charging. You cannot change an existing mode during completion.
To replace a scene, supply a replace array of room_id, waypoint_id and
scene_id objects. Each target must be a stitchable waypoint.
Use each scene and waypoint only once. The old scene
image remains visible until the final job succeeds.

The service groups frames by room and waypoint. Each group needs 2 to
64 frames, within the configured limit, with a source, a unit quaternion,
intrinsics and resolution. processing.skipped reports too_few_frames,
too_many_frames, missing_source, missing_pose or missing_intrinsics.
If no group qualifies, the server returns 400 `CAPTURE_NOT_STITCHABLE` and
details.skipped. Check storage configuration only after those checks.

Each accepted group reserves five credits for `pano_stitch_v3`. A shortfall
returns 402 `QUOTA_EXCEEDED`. No part of the operation commits. Concurrent
completion requests return the same processing.items. Each item has a
scene_id, job_id, frame_count, replaced flag, status and next_job_id.
Check the item status and then follow next_job_id for the image. The
`pano_preprocess` job checks privacy before it writes web, VR and tile
images. It derives them in the same job. A missing required detector
stops the write. Keep the original and the instant preview private,
including when a user opts out of blur. A change to the target image
stops the old job from replacing it. A ready
session means that at least one stitch succeeded and all stitches ended.
An individual scene can still be in processing. Do not use the preview
as its public image.

PATCH allows transitions between capturing and review and between review
and uploading. The client can start a draft or report a failure. Only the
server sets processing and ready. POST `/{id}/cancel` stops open stitch and
image jobs. It preserves replacement targets and completed scenes. A new
empty draft is soft deleted and its media purge is queued. The service
keeps an existing tour or a draft still in use. Ready and failed are terminal.

## Storage and maintenance

The capture tables use owner policies. Only the API writes retry records.
A receipt contains a scoped key digest, a request digest and the resource
ID. It stores no frame metadata or location. Account deletion cascades to
the receipt. See the additive migrations 20260722000001, 20261217000100
and 20261217000200 in `supabase/migrations`.

The route module is `app/api/api_v1/endpoints/capture.py`. See the DTOs in
`app/schemas/capture.py` and the services in `app/services/capture/`. Run
`tests/e2e/test_capture_to_scene.py` against isolated PostgreSQL, in-memory
object storage and the mocked image service.

## Replay harness (tours v2 M1.0)

The replay harness turns a phone capture log into an equirect panorama and a
quality report, offline. The stitch job uses the same alignment
and composition code. Its worker also reads sensor calibration, fills the
nadir, validates the final panorama and queues the image job. The replay
command needs no database or API access.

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
  frames. Check time and peak memory on the target worker before release.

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
