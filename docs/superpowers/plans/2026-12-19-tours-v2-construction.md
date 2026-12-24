# Tours v2 construction and delivery

## Contract

The API prefix is `/api/v1`. Only an active owner can submit work. Check a tour lock, storage prefix, existing request identity, input kind, world count and job limits before dispatch. Return the existing job on an exact build retry. Keep generated objects private.

1. Phase 3. Use `POST /tours/{tour_id}/plan-model/parse` for a private drawing or RoomPlan export. Run `floorplan_parse` on CPU. Check wall openings, scale and simple room polygons. Keep the trace estimated until a person confirms the current model. Expose the existing floor plan analysis runner. Test stale revisions.
2. Phase 3. Use `POST /tours/{tour_id}/builds` with an Idempotency-Key. A dollhouse starts `floorplan_build` and renders the confirmed floor. A massing request runs `building_massing` on CPU from an owner outline or nearby OSM ways. Return job_id and world_id. Check storage outputs, ownership, world identity, draft state and the plan revision before changing the world or creating rooms.
3. Phase 4. Splat and exterior builds use `video_to_world`. Pin the uploaded video version through download. Combine the tour and world passes. Test selection, redaction, frame count, trajectory, room labels, 3D exports, geo anchors, completion, cancellation and retry.
4. Phases 4 and 5. Require consent on `POST /tours/{tour_id}/staging` and `POST /tours/{tour_id}/atlas`. Keep originals available. Gate Atlas by provider selection, paid training opt-out and a download allowlist. Restrict Google publishing to an exact reviewed release with separate consent. Authenticate the host over WebSocket. Share only released scene identifiers. Require OAuth for partner tools.
5. Run Python and worker checks in separate local environments. Compare generated schemas across clients. Record device, provider, render, seed and release evidence separately. No hosted migration or deployment is part of these checks.

## Review decisions

Use a conditional read after checking the video version. A size check alone misses a replacement. Lock and revalidate before each paid staging call. Release the lock during generation. Bind the capture badge to operator evidence for this release. Never trust an owner's metadata flag. Use one queue job for GPU build and render so that a retry cannot spawn another charge for the same job ID.
