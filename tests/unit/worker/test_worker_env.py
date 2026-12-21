"""The worker process environment: schedulers off, small pools, no FastAPI app."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

from app.core import config as config_module
from app.core.config import Settings
from app.worker.env import (
    ENV_FILES,
    WORKER_DEFAULT_ENV,
    WORKER_FORCED_ENV,
    apply_worker_env,
    selected_env_file,
    worker_bg_pool_size,
    worker_client_total,
)

REPO_ROOT = Path(__file__).resolve().parents[3]

# Runs in a new interpreter: tests/conftest.py already imported app.factory here.
_IMPORT_PROBE = """
import sys
from app.worker.env import apply_worker_env
assert "app.core.config" not in sys.modules, "app.worker.env loaded the settings"
assert "app.config" not in sys.modules, "app.worker.env loaded the settings"
apply_worker_env()
import app.worker.runner
from app.config import settings
from app.infrastructure.scheduler import get_scheduler
loaded = [name for name in ("app.factory", "app.main", "app.infrastructure.lifespan") if name in sys.modules]
assert not loaded, loaded
assert settings.SERVERLESS_ENABLED
assert not settings.AUTO_BLOG_ENABLED
assert not settings.ENABLE_NOTIF_SCHEDULER
assert not settings.VECTOR_SYNC_ENABLED
assert not settings.DATA_HUB_ENABLED
assert (settings.DB_POOL_SIZE, settings.DB_MAX_OVERFLOW) == (2, 0)
assert (settings.DB_BG_POOL_SIZE, settings.DB_BG_MAX_OVERFLOW) == (3, 0)
assert not settings.DB_USE_NULL_POOL
assert not get_scheduler().running
print("worker-env-ok")
"""


def _settings_with(monkeypatch, env: dict[str, str]) -> Settings:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings()


def test_worker_env_turns_schedulers_off(monkeypatch):
    env: dict[str, str] = {
        "SERVERLESS_ENABLED": "false",
        "AUTO_BLOG_ENABLED": "true",
        "ENABLE_NOTIF_SCHEDULER": "true",
        "VECTOR_SYNC_ENABLED": "true",
        "DATA_HUB_ENABLED": "true",
    }
    apply_worker_env(env)

    fresh = _settings_with(monkeypatch, env)

    assert fresh.SERVERLESS_ENABLED is True
    assert fresh.AUTO_BLOG_ENABLED is False
    assert fresh.ENABLE_NOTIF_SCHEDULER is False
    assert fresh.VECTOR_SYNC_ENABLED is False
    assert fresh.DATA_HUB_ENABLED is False


def test_worker_process_never_loads_the_app_or_its_schedulers():
    env = {key: value for key, value in os.environ.items() if not key.startswith("WORKER_")}
    for key in (*WORKER_FORCED_ENV, *WORKER_DEFAULT_ENV, "DB_BG_POOL_SIZE"):
        env.pop(key, None)
    completed = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    assert "worker-env-ok" in completed.stdout


def test_worker_env_overrides_pools_and_keeps_deploy_values(monkeypatch):
    env = {
        "DB_POOL_SIZE": "8",
        "DB_MAX_OVERFLOW": "2",
        "DB_BG_POOL_SIZE": "2",
        "DB_USE_NULL_POOL": "true",
        "DB_RESERVED_CLIENT_SLOTS": "20",
        "WORKER_CONCURRENCY": "4",
    }
    apply_worker_env(env)

    assert env["DB_POOL_SIZE"] == "2"
    assert env["DB_MAX_OVERFLOW"] == "0"
    assert env["DB_BG_POOL_SIZE"] == "5"
    assert env["DB_BG_MAX_OVERFLOW"] == "0"
    assert env["DB_USE_NULL_POOL"] == "false"
    assert env["DB_RESERVED_CLIENT_SLOTS"] == "20"  # set by the service: kept
    assert env["DB_REPLICA_COUNT"] == "1"  # not set: default

    fresh = _settings_with(monkeypatch, env)
    assert fresh.DB_POOL_SIZE == 2
    assert fresh.DB_BG_POOL_SIZE == 5
    assert fresh.DB_RESERVED_CLIENT_SLOTS == 20
    assert fresh.WORKER_CONCURRENCY == 4


def test_worker_env_default_concurrency():
    env: dict[str, str] = {}
    apply_worker_env(env)
    assert env["DB_BG_POOL_SIZE"] == str(worker_bg_pool_size(2)) == "3"
    assert env["DB_RESERVED_CLIENT_SLOTS"] == "12"
    assert worker_client_total(2) == 5


def test_worker_env_reads_the_env_file_of_the_settings(tmp_path):
    (tmp_path / ".env.dev").write_text("WORKER_CONCURRENCY=4\nDB_RESERVED_CLIENT_SLOTS=24\n")
    file_values = selected_env_file({}, base_dir=tmp_path)
    assert file_values == {"WORKER_CONCURRENCY": "4", "DB_RESERVED_CLIENT_SLOTS": "24"}
    assert selected_env_file({"ENVIRONMENT": "production"}, base_dir=tmp_path) == {}

    env: dict[str, str] = {}
    apply_worker_env(env, file_values)

    assert env["DB_BG_POOL_SIZE"] == "5"  # from the file's WORKER_CONCURRENCY=4
    assert "DB_RESERVED_CLIENT_SLOTS" not in env  # the file value stays in force
    assert env["DB_REPLICA_COUNT"] == "1"

    exported: dict[str, str] = {"WORKER_CONCURRENCY": "1"}
    apply_worker_env(exported, file_values)
    assert exported["DB_BG_POOL_SIZE"] == "2"  # the process env wins over the file


def test_worker_env_reads_the_env_file_when_given_os_environ(monkeypatch):
    """``apply_worker_env(os.environ)`` is the same call as ``apply_worker_env()``."""
    from app.worker import env as env_module

    monkeypatch.delenv("WORKER_CONCURRENCY", raising=False)
    monkeypatch.setenv("DB_BG_POOL_SIZE", "0")  # monkeypatch restores it after the test
    for key in (*WORKER_FORCED_ENV, *WORKER_DEFAULT_ENV):
        monkeypatch.setenv(key, os.environ.get(key, "0"))
    monkeypatch.setattr(env_module, "selected_env_file", lambda _env: {"WORKER_CONCURRENCY": "4"})

    apply_worker_env(os.environ)

    assert os.environ["DB_BG_POOL_SIZE"] == "5"  # from the file's WORKER_CONCURRENCY=4


def test_worker_env_files_match_the_settings():
    assert dict(ENV_FILES) == config_module._ENV_FILE_MAP


def test_main_module_imports_only_the_env_module_at_top_level():
    """``__main__`` must apply the env before anything loads the settings."""
    tree = ast.parse((REPO_ROOT / "app" / "worker" / "__main__.py").read_text())
    top_level = [
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in tree.body
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    ]
    assert set(top_level) == {"__future__", "app.worker.env"}
    assert (REPO_ROOT / "app" / "worker" / "__init__.py").read_text().strip() == ""
