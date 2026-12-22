"""Handler registry for the durable tour job queue.

The worker (``python -m app.worker``) looks up a ``JobSpec`` for each claimed
``ai_jobs`` row by its job type. A spec gives the queue, the handler, the retry
limit, the timeout and an optional cancel hook.

This module must not import a module that imports ``jobs.py``: ``jobs.py``
imports this module, so that import would make a cycle.
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeAlias

from app.core.logging import get_logger
from app.models.enums import AIJobQueue, AIJobType
from app.models.tours import AIJob

logger = get_logger(__name__)

DEFAULT_HANDLERS_MODULE = "app.services.tour_ai.handlers"


@dataclass(frozen=True)
class JobContext:
    """What a handler gets for one attempt of one job."""

    job_id: str
    job_type: AIJobType
    user_id: int
    tour_id: str | None
    scene_id: str | None
    payload: dict[str, Any]
    input_ref: str | None
    attempt: int
    worker_id: str


@dataclass(frozen=True)
class AwaitingExternal:
    """Handler result: an external system (for example the GPU worker) now runs the job.

    The row stays ``processing`` until a webhook or a sweep ends it. ``deadline``
    becomes the lease end of the row.
    """

    external_id: str
    deadline: datetime


# ``None`` means that the handler wrote a final status itself.
HandlerResult: TypeAlias = dict[str, Any] | AwaitingExternal | None
JobHandler: TypeAlias = Callable[[JobContext], Awaitable[HandlerResult]]
CancelHook: TypeAlias = Callable[[AIJob], Awaitable[None]]


class NonRetryableJobError(Exception):
    """Raise in a handler when a new attempt cannot succeed. The job fails at once."""


@dataclass(frozen=True)
class JobSpec:
    """How the worker runs one job type."""

    job_type: AIJobType
    queue: AIJobQueue
    handler: JobHandler
    max_attempts: int = 3
    # Seconds. The worker cancels the handler after this time and retries the job.
    timeout_s: float = 900
    # Called after a cancel commits, when the row has an ``external_id``.
    on_cancel: CancelHook | None = None

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("JobSpec.max_attempts must be >= 1")
        if self.timeout_s <= 0:
            raise ValueError("JobSpec.timeout_s must be > 0")


_registry: dict[AIJobType, JobSpec] = {}


def register_job(spec: JobSpec) -> None:
    """Add a spec. Raises ``ValueError`` when the job type already has a spec."""
    if spec.job_type in _registry:
        raise ValueError(f"A handler is already registered for job type {spec.job_type.value!r}")
    _registry[spec.job_type] = spec


def get_job_spec(job_type: str | AIJobType) -> JobSpec | None:
    """Return the spec for a job type, or ``None`` for an unknown or unregistered type."""
    if not isinstance(job_type, AIJobType):
        try:
            job_type = AIJobType(job_type)
        except ValueError:
            return None
    return _registry.get(job_type)


def registered_job_types() -> frozenset[AIJobType]:
    """Return every job type that has a spec."""
    return frozenset(_registry)


def load_default_handlers() -> None:
    """Import the default handlers module when it exists. Safe to call more than once.

    The module registers its specs when it is imported. An import error inside
    the module is not caught: a broken handlers module must stop the worker at
    start, not fail every job later with "no handler for job type".
    """
    if importlib.util.find_spec(DEFAULT_HANDLERS_MODULE) is None:
        logger.info("No default tour job handlers module (%s)", DEFAULT_HANDLERS_MODULE)
        return
    importlib.import_module(DEFAULT_HANDLERS_MODULE)


@contextmanager
def registry_override(*specs: JobSpec) -> Iterator[None]:
    """Use a registry that holds only ``specs`` until the block ends. For tests.

    ``register_job`` calls inside the block write to the temporary registry.
    Import handler modules before the block, because a module registers only
    on its first import.
    """
    global _registry
    saved = _registry
    _registry = {}
    try:
        for spec in specs:
            register_job(spec)
        yield
    finally:
        _registry = saved
