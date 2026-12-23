from __future__ import annotations

from pathlib import Path

import pytest

from scripts.run_supabase_migrations import (
    _ensure_safe_migration_start,
    _normalise_database_url,
    _to_libpq_url,
)


def test_raw_special_characters_are_encoded() -> None:
    url = "postgresql://user.ref:p@ss@db.example.com:6543/postgres"
    assert _normalise_database_url(url) == "postgresql://user.ref:p%40ss@db.example.com:6543/postgres"


def test_already_encoded_password_is_not_encoded_twice() -> None:
    url = "postgresql://user.ref:p%40ss@db.example.com:6543/postgres"
    assert _normalise_database_url(url) == url


def test_driver_qualified_url_can_be_converted_for_psycopg() -> None:
    url = "postgresql+psycopg://user:password@db.example.com:6543/postgres"
    assert _to_libpq_url(url) == "postgresql://user:password@db.example.com:6543/postgres"


def test_libpq_url_is_unchanged() -> None:
    url = "postgresql://user:password@db.example.com:6543/postgres"
    assert _to_libpq_url(url) == url


class _UsersTableCursor:
    def execute(self, _query: str) -> None:
        pass

    def fetchone(self) -> tuple[str]:
        return ("users",)


class _FreshDatabaseCursor:
    def execute(self, _query: str) -> None:
        pass

    def fetchone(self) -> tuple[None]:
        return (None,)


def test_existing_schema_without_baseline_history_fails_closed() -> None:
    files = [Path("20260621000000_extensions_and_functions.sql")]
    with pytest.raises(RuntimeError, match="Refusing to replay historical migrations"):
        _ensure_safe_migration_start(_UsersTableCursor(), set(), files)


def test_fresh_schema_can_start_without_baseline_history() -> None:
    files = [Path("20260621000000_extensions_and_functions.sql")]
    _ensure_safe_migration_start(_FreshDatabaseCursor(), set(), files)


def test_selected_target_uses_the_complete_migration_list_for_baseline() -> None:
    baseline = Path("20260621000000_extensions_and_functions.sql")
    selected = Path("20260621000001_core_identity.sql")

    with pytest.raises(RuntimeError, match="Refusing to replay historical migrations"):
        _ensure_safe_migration_start(
            _UsersTableCursor(), set(), [selected], baseline_files=[baseline, selected]
        )

    _ensure_safe_migration_start(
        _UsersTableCursor(), {baseline.stem}, [selected], baseline_files=[baseline, selected]
    )


def test_tour_predeploy_contract_propagates_schema_failure() -> None:
    from scripts.run_supabase_migrations import _verify_tour_contract

    class MissingColumn:
        def execute(self, sql: str) -> None:
            assert sql == (
                "SELECT source_mode, storage_prefix, moderation_status, moderation_note, "
                "moderated_by, moderated_at FROM public.tours LIMIT 0"
            )
            raise RuntimeError("missing column")

    with pytest.raises(RuntimeError, match="missing column"):
        _verify_tour_contract(MissingColumn())
