from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import quote, unquote, urlparse

import psycopg
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from scripts import run_supabase_migrations as runner
from scripts.import_localities import parse_url
from scripts.run_supabase_migrations import (
    _ensure_safe_migration_start,
    _normalise_database_url,
    _to_libpq_url,
)


def test_raw_special_characters_are_encoded() -> None:
    url = "postgresql://user.ref:p@ss@db.example.com:6543/postgres"
    assert (
        _normalise_database_url(url) == "postgresql://user.ref:p%40ss@db.example.com:6543/postgres"
    )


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


@pytest.mark.parametrize(("history", "users"), [(True, True), (False, False), (False, True)])
def test_preview_is_read_only_even_without_history(monkeypatch, capsys, history, users) -> None:
    baseline = Path("20260621000000_bootstrap.sql")
    pending = Path("20261217000200_request_keys.sql")
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/test_preview")
    monkeypatch.setattr(runner, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(runner, "_discover_sql_files", lambda: [baseline, pending])
    connect = MagicMock()
    monkeypatch.setattr(psycopg, "connect", connect)
    conn = connect.return_value.__enter__.return_value
    conn.read_only = False
    cur = conn.cursor.return_value.__enter__.return_value

    def verify_query(query):
        assert conn.read_only is True, "preview opened a writable transaction"
        assert query.strip().startswith("SELECT ")
        if "to_regclass('schema_migrations')" in query:
            cur.fetchone.return_value = ("schema_migrations" if history else None,)
        elif "to_regclass('public.users')" in query:
            cur.fetchone.return_value = ("users" if users else None,)
        else:
            assert history and "SELECT version FROM schema_migrations" in query
            cur.fetchall.return_value = [(baseline.stem,)]

    cur.execute.side_effect = verify_query
    if users and not history:
        with pytest.raises(RuntimeError, match="Refusing to replay"):
            runner.run_migrations(dry_run=True)
    else:
        runner.run_migrations(dry_run=True)
        display = capsys.readouterr().out
        assert pending.name in display
        assert (baseline.name in display) is not history
    conn.commit.assert_not_called()


@given(password=st.text(st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=20))
@example(password="p@ss")
def test_any_password_reaches_the_database_unchanged(password: str) -> None:
    """Both scripts, with the password encoded and, where a URL can hold it, as typed."""
    encoded = f"postgresql://user.ref:{quote(password, safe='')}@db.example.com:6543/postgres"
    normal = _normalise_database_url(encoded)
    assert unquote(urlparse(normal).password or "") == password
    assert _normalise_database_url(normal) == normal
    assert parse_url(encoded).password == password
    if not set(password) & set("%/?#[]"):
        typed = f"postgresql://user.ref:{password}@db.example.com:6543/postgres"
        assert _normalise_database_url(typed) == encoded
        assert parse_url(typed).password == password
