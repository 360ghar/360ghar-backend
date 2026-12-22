"""DB pool budget of the worker and the API.

Railway does not read Config as Code for a new service, so the worker pools
come from ``WORKER_FORCED_ENV`` in code. ``railway.toml`` configures the API only.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings
from app.models.enums import AIJobQueue
from app.worker.env import (
    WORKER_DEFAULT_ENV,
    WORKER_FORCED_ENV,
    worker_bg_pool_size,
    worker_client_total,
)
from app.worker.runner import Worker

REPO_ROOT = Path(__file__).resolve().parents[3]
_API_POOL_KEYS = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_BG_POOL_SIZE", "DB_BG_MAX_OVERFLOW")


def _api_env() -> dict[str, str]:
    data = tomllib.loads((REPO_ROOT / "railway.toml").read_text())
    return data["deploy"]["env"]


def _api_total(env: dict[str, str]) -> int:
    return sum(int(env[key]) for key in _API_POOL_KEYS)


def _worker(concurrency: int) -> Worker:
    return Worker(
        worker_id="w",
        queues=[AIJobQueue.cpu],
        concurrency=concurrency,
        poll_interval_s=1,
        lease_s=60,
        heartbeat_s=30,
        recovery_interval_s=60,
    )


@pytest.mark.parametrize("concurrency", [1, 2, 4, 8])
def test_bg_pool_covers_concurrency(concurrency):
    assert worker_bg_pool_size(concurrency) >= concurrency

    with (
        patch.object(settings, "DB_BG_POOL_SIZE", worker_bg_pool_size(concurrency)),
        patch.object(settings, "DB_BG_MAX_OVERFLOW", 0),
    ):
        _worker(concurrency)

    with (
        patch.object(settings, "DB_BG_POOL_SIZE", concurrency - 1 or 1),
        patch.object(settings, "DB_BG_MAX_OVERFLOW", 0),
    ):
        if concurrency > 1:
            with pytest.raises(RuntimeError, match="background DB pool"):
                _worker(concurrency)
        else:
            _worker(concurrency)


def test_worker_forced_pools_are_small_and_capped():
    assert WORKER_FORCED_ENV["DB_USE_NULL_POOL"] == "false"
    assert WORKER_FORCED_ENV["DB_POOL_SIZE"] == "2"
    assert WORKER_FORCED_ENV["DB_MAX_OVERFLOW"] == "0"
    assert WORKER_FORCED_ENV["DB_BG_MAX_OVERFLOW"] == "0"


def test_worker_and_api_fit_the_budget():
    env = _api_env()
    replicas = int(env["DB_REPLICA_COUNT"])
    budget = int(env["DB_POOLER_CLIENT_BUDGET"])
    assert worker_client_total(2) + _api_total(env) * replicas <= budget


def test_api_reserves_worker_slots():
    env = _api_env()
    assert env["DB_RESERVED_CLIENT_SLOTS"] == str(worker_client_total(2))
    assert WORKER_DEFAULT_ENV["DB_RESERVED_CLIENT_SLOTS"] == str(_api_total(env))


def test_no_worker_config_as_code_file():
    assert not (REPO_ROOT / "railway.worker.toml").exists()


def test_procfile_declares_the_worker():
    lines = (REPO_ROOT / "Procfile").read_text().splitlines()
    assert "web: python run.py" in lines
    assert "worker: python -m app.worker" in lines
