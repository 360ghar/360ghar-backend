#!/usr/bin/env python3
"""Run Supabase SQL migrations against the remote database.

Reads DATABASE_URL from the environment or a .env file, connects directly
to Postgres, and applies each migration in supabase/migrations/ in order.

Migrations are tracked in a ``schema_migrations`` table so running this
script multiple times is safe — only pending migrations are executed.

Usage:
    uv run python scripts/run_supabase_migrations.py              # apply all pending (uses .env.dev)
    uv run python scripts/run_supabase_migrations.py --dry-run    # preview only
    uv run python scripts/run_supabase_migrations.py --file 20260621000008_flatmates_social.sql
    uv run python scripts/run_supabase_migrations.py --env .env.prod  # use a different env file
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "supabase" / "migrations"

# ── Migration tracking DDL ────────────────────────────────────────────────────

_CREATE_MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def _discover_sql_files(target_file: str | None = None) -> list[Path]:
    """Return sorted list of .sql files from the migrations directory."""
    if not MIGRATIONS_DIR.is_dir():
        print(f"ERROR: Migrations directory not found: {MIGRATIONS_DIR}", file=sys.stderr)
        sys.exit(1)

    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not files:
        print(f"WARNING: No .sql files found in {MIGRATIONS_DIR}", file=sys.stderr)
        return []

    if target_file:
        matches = [f for f in files if f.name == target_file]
        if not matches:
            print(f"ERROR: Migration file not found: {target_file}", file=sys.stderr)
            print("Available files:", file=sys.stderr)
            for f in files:
                print(f"  {f.name}", file=sys.stderr)
            sys.exit(1)
        return matches

    return files


def _get_applied_versions(cursor) -> set[str]:
    """Return the set of migration versions already recorded."""
    cursor.execute("SELECT version FROM schema_migrations ORDER BY version")
    return {row[0] for row in cursor.fetchall()}


def _normalise_database_url(url: str) -> str:
    """Percent-encode special characters (like ``@``) in the password field.

    Decode first so a password that is already percent-encoded is not encoded twice.
    """
    from urllib.parse import quote, unquote, urlparse, urlunparse

    parsed = urlparse(url)
    if parsed.password:
        encoded_password = quote(unquote(parsed.password), safe="")
        netloc = f"{parsed.username}:{encoded_password}@{parsed.hostname}"
        if parsed.port:
            netloc += f":{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))
    return url


def _to_libpq_url(url: str) -> str:
    """Remove SQLAlchemy's psycopg driver suffix before a libpq connection."""
    if url.startswith("postgresql+psycopg://"):
        return "postgresql://" + url[len("postgresql+psycopg://") :]
    return url


def _ensure_safe_migration_start(
    cursor,
    applied: set[str],
    sql_files: list[Path],
    *,
    baseline_files: list[Path] | None = None,
) -> None:
    """Refuse to replay the initial migration on an existing schema.

    The runner owns ``schema_migrations``. An existing database without its
    history cannot be distinguished from a partially migrated database, so
    replaying the first migration could fail on already-existing tables/types.
    A fresh database has no ``public.users`` table and remains eligible for a
    complete migration run.
    """
    baseline_files = baseline_files or sql_files
    if not baseline_files or baseline_files[0].stem in applied:
        return

    cursor.execute("SELECT to_regclass('public.users')")
    if cursor.fetchone()[0] is not None:
        raise RuntimeError(
            "schema_migrations has no baseline history for an existing schema. "
            "Refusing to replay historical migrations. Bootstrap migration history "
            "before deploying."
        )


def _verify_tour_contract(cur) -> None:
    """Reject incompatible pre-deploys even when history marks the migration applied."""
    cur.execute(
        "SELECT source_mode, storage_prefix, moderation_status, moderation_note, "
        "moderated_by, moderated_at FROM public.tours LIMIT 0"
    )


def run_migrations(
    *, dry_run: bool = False, target_file: str | None = None, env_file: str | None = None
) -> None:
    """Connect to the database and apply pending migrations."""
    import psycopg

    env_path = Path(env_file) if env_file else None
    if env_path and not env_path.is_file():
        if env_file == ".env.dev":
            # Auto-discovery default: CI and env-var-driven runs have no .env
            # files in the checkout — fall back to the process environment
            # (DATABASE_URL) instead of failing before connecting.
            print("note: .env.dev not found; using process environment", file=sys.stderr)
            env_path = None
        else:
            print(f"ERROR: Env file not found: {env_path}", file=sys.stderr)
            sys.exit(1)
    load_dotenv(env_path)

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print(
            "ERROR: DATABASE_URL environment variable is not set.\n"
            "Set it in your shell or in a .env file in the project root.",
            file=sys.stderr,
        )
        sys.exit(1)

    database_url = _normalise_database_url(database_url)

    # psycopg accepts libpq URLs, while the application uses SQLAlchemy's
    # driver-qualified form for async connections.
    database_url = _to_libpq_url(database_url)

    # Supabase pooler requires SSL — append sslmode if not already present.
    # Local Postgres (CI drift DB, local dev) usually has SSL disabled, so only
    # enforce SSL for remote hosts.
    host = urlparse(database_url).hostname or ""
    if "sslmode=" not in database_url and host not in {"localhost", "127.0.0.1", "::1"}:
        separator = "&" if "?" in database_url else "?"
        database_url = f"{database_url}{separator}sslmode=require"

    all_sql_files = _discover_sql_files()
    sql_files = all_sql_files if target_file is None else _discover_sql_files(target_file)
    if not sql_files:
        print("No migration files found.")
        return

    with psycopg.connect(database_url) as conn:
        conn.autocommit = False
        if dry_run:
            conn.read_only = True

        with conn.cursor() as cur:
            if dry_run:
                # Even CREATE IF NOT EXISTS requires write privileges on a fresh database.
                cur.execute("SELECT to_regclass('schema_migrations')")
                applied = _get_applied_versions(cur) if cur.fetchone()[0] is not None else set()
            else:
                cur.execute(_CREATE_MIGRATIONS_TABLE)
                applied = _get_applied_versions(cur)
            _ensure_safe_migration_start(cur, applied, sql_files, baseline_files=all_sql_files)
            pending = [f for f in sql_files if f.stem not in applied]

            if not pending:
                if not dry_run and target_file is None:
                    _verify_tour_contract(cur)
                print(f"All {len(sql_files)} migration(s) already applied. Nothing to do.")
                return

            print(f"Found {len(pending)} pending migration(s) out of {len(sql_files)} total.\n")

            if dry_run:
                for f in pending:
                    print(f"  [DRY RUN] Would apply: {f.name}")
                print("\nNo changes were made.")
                return

            for f in pending:
                sql = f.read_text(encoding="utf-8")
                print(f"Applying {f.name}...", end=" ", flush=True)
                try:
                    cur.execute(sql)
                    cur.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s)",
                        (f.stem,),
                    )
                    conn.commit()
                    print("OK")
                except Exception as e:
                    conn.rollback()
                    print(f"FAILED\n\nError: {e}")
                    print(f"\nThe migration {f.name} failed. Remaining migrations were skipped.")
                    sys.exit(1)

            if target_file is None:
                _verify_tour_contract(cur)
            print(f"\nAll {len(pending)} migration(s) applied successfully.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Supabase SQL migrations against the remote database.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show which migrations would run without executing them.",
    )
    parser.add_argument(
        "--file",
        type=str,
        default=None,
        help="Run a specific migration file by name (e.g. 20260621000008_flatmates_social.sql).",
    )
    parser.add_argument(
        "--env",
        type=str,
        default=".env.dev",
        help="Path to the .env file to load (default: .env.dev).",
    )
    args = parser.parse_args()
    run_migrations(dry_run=args.dry_run, target_file=args.file, env_file=args.env)


if __name__ == "__main__":
    main()
