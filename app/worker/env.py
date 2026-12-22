"""Process environment of the tour job worker (``python -m app.worker``).

Railway does not read Config as Code for a new service, so the worker sets its
DB pools and scheduler flags here, in code, before the settings load.

This module must not import ``app.core.config`` or ``app.config``, directly or
through another module: ``apply_worker_env`` must run before the settings read
the environment.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from types import MappingProxyType

DEFAULT_WORKER_CONCURRENCY = 2

# The env file that the settings load, by ENVIRONMENT. Same map as
# ``_ENV_FILE_MAP`` in ``app/core/config.py`` (a test keeps them equal); not
# imported from there, because that import loads the settings.
ENV_FILES: Mapping[str, str] = MappingProxyType(
    {"development": ".env.dev", "test": ".env.test", "production": ".env.prod"}
)
_BASE_DIR = Path(__file__).resolve().parents[2]

# Written over any inherited value. Railway shared variables can copy the API
# values to the worker, so ``setdefault`` is not enough.
WORKER_FORCED_ENV: Mapping[str, str] = MappingProxyType(
    {
        # In-process schedulers of the API (app/infrastructure/lifespan.py
        # ``_register_scheduler_jobs``). The worker never runs the lifespan;
        # these flags keep the schedulers off if a module starts one directly.
        "SERVERLESS_ENABLED": "true",
        "AUTO_BLOG_ENABLED": "false",
        "ENABLE_NOTIF_SCHEDULER": "false",
        "VECTOR_SYNC_ENABLED": "false",
        "DATA_HUB_ENABLED": "false",
        # Main pool: queue bookkeeping (claim, heartbeat, complete, fail,
        # release, recovery). Background pool: handlers (see apply_worker_env).
        "DB_USE_NULL_POOL": "false",
        "DB_POOL_SIZE": "2",
        "DB_MAX_OVERFLOW": "0",
        "DB_BG_MAX_OVERFLOW": "0",
    }
)

# Values that describe the deployment, not the process. The service env can
# set them. ``DB_RESERVED_CLIENT_SLOTS`` is the API total (8 + 2 + 2 + 0) at one
# API replica; set it to 12 × the API replica count.
WORKER_DEFAULT_ENV: Mapping[str, str] = MappingProxyType(
    {
        "DB_REPLICA_COUNT": "1",
        "DB_RESERVED_CLIENT_SLOTS": "12",
    }
)


def worker_bg_pool_size(concurrency: int) -> int:
    """Background pool size for ``concurrency`` handlers.

    Each tour AI runner holds one background session for its whole run and
    opens no second one. The extra connection is spare.
    """
    return concurrency + 1


def worker_client_total(concurrency: int) -> int:
    """Pooler clients that one worker process can hold (5 at concurrency 2)."""
    return (
        int(WORKER_FORCED_ENV["DB_POOL_SIZE"])
        + int(WORKER_FORCED_ENV["DB_MAX_OVERFLOW"])
        + worker_bg_pool_size(concurrency)
        + int(WORKER_FORCED_ENV["DB_BG_MAX_OVERFLOW"])
    )


def selected_env_file(environ: Mapping[str, str], base_dir: Path = _BASE_DIR) -> dict[str, str]:
    """The values of the env file that the settings load (empty when there is no file)."""
    path = base_dir / ENV_FILES.get(environ.get("ENVIRONMENT", "development"), ".env.dev")
    if not path.is_file():
        return {}
    from dotenv import dotenv_values

    return {key: value for key, value in dotenv_values(path).items() if value is not None}


def apply_worker_env(
    environ: MutableMapping[str, str] | None = None,
    env_file: Mapping[str, str] | None = None,
) -> None:
    """Write the worker values into ``environ`` (default ``os.environ``).

    - every ``WORKER_FORCED_ENV`` value, over any inherited value;
    - ``DB_BG_POOL_SIZE`` from ``WORKER_CONCURRENCY`` (default 2);
    - every ``WORKER_DEFAULT_ENV`` value that is not already set.

    ``env_file`` holds the values of the env file that the settings load
    (default: read with ``selected_env_file`` when ``environ`` is
    ``os.environ``). A value in ``environ`` wins over the file, as in the
    settings. So ``WORKER_CONCURRENCY`` in ``.env.dev`` sizes the pool, and a
    file value of a ``WORKER_DEFAULT_ENV`` key is not overwritten.
    """
    env: MutableMapping[str, str] = os.environ if environ is None else environ
    if env_file is None:
        env_file = selected_env_file(env) if env is os.environ else {}
    for key, value in WORKER_FORCED_ENV.items():
        env[key] = value
    concurrency = int(
        env.get(
            "WORKER_CONCURRENCY",
            env_file.get("WORKER_CONCURRENCY", str(DEFAULT_WORKER_CONCURRENCY)),
        )
    )
    if concurrency < 1:
        raise ValueError("WORKER_CONCURRENCY must be >= 1")
    env["DB_BG_POOL_SIZE"] = str(worker_bg_pool_size(concurrency))
    for key, value in WORKER_DEFAULT_ENV.items():
        if key not in env and key not in env_file:
            env[key] = value
