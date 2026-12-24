"""Handler slots of the GPU job types.

Each job type has one slot in ``HANDLERS``. A handler gets the request and a
``report`` function for progress (0 to 100), and returns a ``GpuResult``. It
raises ``JobFailure`` for an expected failure with a contract error code.

Versioned builds run in the isolated worker. Unknown payload versions and
unconfigured job families do not execute tools.
"""

from __future__ import annotations

from collections.abc import Callable

from tours360_gpu.contract import GPU_JOB_TYPES, GpuErrorCode, GpuJobRequest, GpuResult

ProgressReporter = Callable[[int], None]
Handler = Callable[[GpuJobRequest, ProgressReporter], GpuResult]


class JobFailure(Exception):
    """An expected job failure. ``code`` is a contract error code."""

    def __init__(self, code: GpuErrorCode, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code: GpuErrorCode = code
        self.message = message
        self.retryable = retryable


class NotImplementedJob(JobFailure):
    """The job type has a slot but no implementation yet."""

    def __init__(self, job_type: str) -> None:
        super().__init__(
            "not_implemented",
            f"The GPU job type {job_type!r} is not implemented yet.",
            retryable=False,
        )
        self.job_type = job_type


def _not_implemented(job_type: str) -> Handler:
    def handle(request: GpuJobRequest, report: ProgressReporter) -> GpuResult:
        version = request.params.get("build_version")
        if (
            type(version) is int
            and version == 1
            and job_type
            in {
                "floorplan_build",
                "floorplan_render",
                "video_to_tour",
                "video_to_world",
            }
        ):
            from tours360_gpu.pipeline import execute

            return execute(request, report)
        raise NotImplementedJob(job_type)

    handle.__name__ = f"handle_{job_type}"
    handle.__qualname__ = handle.__name__
    return handle


HANDLERS: dict[str, Handler] = {job_type: _not_implemented(job_type) for job_type in GPU_JOB_TYPES}
