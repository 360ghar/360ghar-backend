# Testing Contract

The test suite is organized by intent. Add tests in the narrowest layer that proves the behavior.

## Suite Shape
- `app/modules/<domain>/tests/`: co-located characterization or unit tests for migrated domain code.
- `tests/unit/`: isolated logic with mocks or lightweight objects.
- `tests/api/`: REST endpoint behavior against the ASGI app and overridden dependencies.
- `tests/integration/`: database-backed integration tests, including PostGIS and full-text behavior.
- `tests/e2e/`: user-facing business flows that traverse multiple layers.
- `tests/mcp/`: MCP server behavior, Apps SDK formatting, widget registration, and auth wiring.
- `tests/pm/`: focused PM domain behavior that spans authz and ledger rules.
- `tests/middleware/`: request pipeline behavior.

## Fixture Expectations
- [`tests/conftest.py`](../tests/conftest.py) is the base fixture contract for the async engine, transaction rollback session, and ASGI test client.
- Tests that touch the database should use the shared session fixtures instead of creating their own engines or persistent state.
- External network calls should be mocked with `respx`, `AsyncMock`, or equivalent local fakes.
- `db_session` is one connection with savepoints. Tests that need two real transactions (`FOR UPDATE SKIP LOCKED`, row locks, a WebSocket poll that reads commits from another session) use `committed_session_factory` and `committed_user` from `tests/integration/tour_queue/conftest.py`. They commit for real on `test_engine` and delete their rows by id at teardown. A test that commits fixture rows reads ids before a call that can roll back, because a rollback expires every loaded ORM object.
- Run one pytest session per test database at a time. The session-scoped `test_engine` fixture drops every application table at the start and at the end of a session, so a second session on the same database breaks the first.
- Tour job tests use `registry_override` (`app/services/tour_ai/job_registry.py`) and run jobs with `Worker.run_once`. Import `app.services.tour_ai.handlers` before you enter an override.
- R2 tests use `InMemoryObjectStore` through `set_object_store`. The S3 integration tests in `tests/integration/r2/` run against a local moto server and skip unless `TOURS_S3_TEST_ENDPOINT` is set (for example `http://127.0.0.1:59000`). Never point them at real R2.
- GPU tests use `LocalFakeGpuBackend` through `set_gpu_backend`. Never call Modal in tests.
- The GPU worker package has its own suite: `cd workers/gpu && uv run --python 3.13 python -m pytest -q`. Both suites validate the golden files in `workers/gpu/contract/`; change a contract model only together with its golden file and both test suites.

## Determinism Rules
- Do not rely on live third-party services in default test runs.
- Freeze or inject time when behavior depends on dates, expiration, or scheduled work.
- Keep assertions on MCP and AI-agent flows focused on stable artifacts such as tool names, structured payloads, persisted message roles, and SSE event types.

## Coverage Expectations
- New endpoint modules require API or e2e coverage.
- New service logic requires unit coverage and integration coverage when database semantics are important.
- Data Hub provenance unit tests cover allowlists, safe summaries, no-op/changed revisions, and complete/partial/failed outcomes. PostgreSQL FK/check constraints and revision immutability require an isolated local database; never substitute hosted Supabase.
- HRERA-rights gate and public-isolation tests in `tests/unit/services/test_hrera_rights.py` and `tests/unit/api/test_hrera_rights.py` must be mock-only, run with `--noconftest` and dotenv disabled, and assert no DB/network call on disabled paths. Never use live HRERA, a database, or an external portal for these tests. Cover scheduler/manual gates, RERA route query prevention, locality/property isolation, digest filters across query and cached routes, reviewer-backed verification, source-to-checked-time mapping, and deterministic builder ordering.
- RSS/CDN cache state is external to the backend test contract; tests must not purge it. Backend-only suppression cannot invalidate existing RSS XML, which may remain cached for up to 24 hours.
- New MCP tools require `tests/mcp/` coverage and should verify tool metadata or response structure.
- New AI-agent behavior requires unit coverage for helper behavior and API coverage where SSE persistence or widget emission changes.
- Public route stability is characterized by `tests/fixtures/openapi_path_baseline.json`; behavior-preserving architecture refactors must not change that path list without explicit API approval.
- `tests/contract/test_enum_parity.py` and `tests/contract/test_schema_drift.py` compare the models with a database built from every migration. They skip unless `CONTRACT_DRIFT_DATABASE_URL` points at such a local database.
