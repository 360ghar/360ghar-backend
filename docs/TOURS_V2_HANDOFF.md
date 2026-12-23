# 360 Tours v2 Phase 1 — Backend and worker

[Draft PR #68](https://github.com/360ghar/360ghar-backend/pull/68) · [Implementation plan](superpowers/plans/2026-12-17-tours-v2-p1-stitch-upload-assembly.md) · [All six repositories](https://github.com/360ghar/360-tours/blob/tours-v2/docs/TOURS_V2_HANDOFF.md)

Checkpoint on 2026-12-23. The draft includes main through `64e6bed`.
Continue on `tours-v2` against `main`. Read the plan, check `git status -sb`
and `git log -5 --oneline`, and compare the local HEAD with the live PR.
Keep later edits. Update this checklist as you complete each step.

## Where to resume

The owner approved the read-only production preview. The Cloud connection
closed before the migration script could read the ledger. No migrations ran.
Retry the preview from a network with access to the approved pooler. The
diff against main adds only `20261217000200_tour_request_keys.sql`. The
production backlog remains unknown.

- [x] Protect floor plan confirmation against concurrent replacements.
      The web client supplies the reviewed timestamp. The server checks
      it while holding the row lock. The four regenerated browser schemas
      match. The parameter is optional for existing callers.
- [x] Implement private capture and gallery intake, CPU stitch, privacy
      processing, variants, idempotent assembly, estimated links and layout,
      owner corrections and property linking. See [the API guide](tours-v2.md),
      [capture sessions](capture-sessions.md) and [OpenAPI](openapi.json).
- [x] Address the 14 independent review findings. Retain corrected or cleared
      map positions on duplicate. Queue a free derive for each copied pending
      scene. The public world-create route accepts ready files only.
- [x] Check the additive [request receipt migration](../supabase/migrations/20261217000200_tour_request_keys.sql)
      against a **local** ledger of 80 versions. The preview listed only
      this migration. The ledger stayed at 80.
- [ ] Confirm that the approved read-only connection is available. Check
      how the script reads environment variables before running
      `uv run python scripts/run_supabase_migrations.py --dry-run --env .env.dev`
      from this PR. Use the approved Cloud binding if the file is absent.
      Never expose credentials. Show the actual pending filenames to the
      owner. Stop on any unexpected difference. Do not apply migrations.
- [ ] Confirm the private and public R2 settings for both Railway services
      with the owner. They were absent from the last variable-name check.
      Uploads can return 503 until configured. Do not choose buckets or a host.
- [ ] After a contract change, regenerate the schema, sync the four web clients,
      compare their copies byte for byte, and check the mobile DTOs and fixtures.
      Keep revocation of public media on unpublish and restoration on republish
      open for Phase 2. A 404 on a tour does not prove its file URLs are revoked.

## Evidence and repeat checks

On 2026-12-23, review of the gallery retry path at `88e04da` reproduced
four cases where a repeat request queued a second job. The fix returns
the active job for the same original, image and options. It rejects a
change to the options until processing ends. All nine API cases in
`test_scene_preprocess.py` and all 11 integration cases in
`test_pano_derive_worker.py` passed. These include concurrent requests
after failed and completed jobs. The local drift database accepted 81
migrations and passed 446 contract tests. GitHub showed no review threads
at that commit. WellMerged failed and CodeRabbit skipped the draft.

Local Python 3.13 passed 6,331 tests with two skips covered by the separate
446-test schema check. HRERA passed 31 and the GPU package passed 78.
Python 3.12 CI selections passed 616, 2,294, 1,140 and 1,681 tests plus
148 additional tests. Nine S3 tests skipped without an endpoint in that
selection. Combined coverage was 74% against a 60% threshold.

A 25-frame synthetic replay at 8192 px gave 0.055° maximum rotation error
and 99.977% coverage. Chromium uploaded three files to local storage. The
API and CPU worker completed three preprocessing jobs and one assembly.
The viewer opened the next room. The 6144 px HTTP test checked 132 delivery
files and a 404 after unpublish. Vision, pose and depth used fixed responses.
The 111-property evaluation and live AI, storage and GPU checks are NOT-RUN.
The seed data and approved services were unavailable.

Use Python 3.13, uv, local Postgres with PostGIS and pgvector, Redis and
Moto. Isolate each run in a fresh local database. Never point
`TEST_DATABASE_URL` at a hosted database. Use `uv run python -m pytest`,
a fresh mypy cache, lint, drift, GPU tests and the local S3 endpoint.
Run `uv run python scripts/generate_openapi.py`, check
`git diff --exit-code docs/openapi.json` and run
`uv run python scripts/validate_docs_contracts.py`.

## Production order

Merge this PR first only after approval. Railway web applies migrations
in its pre-deploy command. Both web and worker redeploy on a main push.
Check both startup logs with `railway logs -d -n 300` for each service.
Require `https://api.360ghar.com/health` to say `healthy`, plus HTTP 200
for `/ready` and `/api/v1/properties?limit=1`. If the rollout fails, follow
the owner's immediate rollback instruction in section 8 of the brief
(`git revert -m 1 <merge>`), then investigate before releasing clients.

## Before merge

- [ ] Check GitHub Actions, external checks and review threads on the latest commit.
      Resolve defects with regression tests. Record the reason for any rejected finding.
      A draft can skip automated review. Request review when the work is ready.
- [ ] After all Phase 1 work, rerun the checks independently and send the results
      to the maintainer of `360-tours/docs/VERIFICATION_LOG.md` for the phase report.
- [ ] Obtain approval for this merge at the reviewed commit.
      Keep live service calls, deployments and store actions out of local tests.
