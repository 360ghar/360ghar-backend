"""Command line: ``python -m tours360_gpu run <job.json> [--no-callback]``.

``run`` reads a ``tours360.gpu-job/1`` file, runs the job and prints the final
event as JSON. Without ``--no-callback`` it also sends the event to the
callback URL, signed with the secret in ``GPU_WEBHOOK_SECRET``.

Exit codes: 0 for a completed job, 1 for a failed job, 2 for a bad job file
or a missing secret, 3 when the callback did not accept the event.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import httpx
from pydantic import ValidationError

from tours360_gpu.contract import GpuJobRequest
from tours360_gpu.runner import event_body, post_event, run_job

SECRET_ENV = "GPU_WEBHOOK_SECRET"
CALLBACK_TIMEOUT_S = 30.0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tours360_gpu", description="Tours GPU worker")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run one job file")
    run.add_argument("job", type=Path, help="path of a tours360.gpu-job/1 JSON file")
    run.add_argument(
        "--no-callback", action="store_true", help="print the event; do not send it to the API"
    )
    return parser


def _run(job_path: Path, *, callback: bool) -> int:
    try:
        request = GpuJobRequest.model_validate_json(job_path.read_bytes())
    except (OSError, ValidationError) as exc:
        print(f"Cannot read the job file {job_path}: {exc}", file=sys.stderr)
        return 2
    secret = os.environ.get(SECRET_ENV, "")
    if callback and not secret:
        print(f"Set {SECRET_ENV}, or use --no-callback.", file=sys.stderr)
        return 2

    event = run_job(request)
    print(json.dumps(json.loads(event_body(event)), indent=2))
    if callback:
        with httpx.Client(timeout=CALLBACK_TIMEOUT_S) as client:
            try:
                response = post_event(event, request.callback.url, secret, client=client)
            except httpx.TransportError as exc:
                print(f"The callback failed: {exc}", file=sys.stderr)
                return 3
        if not response.is_success:  # a 3xx is not followed: the event did not arrive
            print(f"The callback gave HTTP {response.status_code}.", file=sys.stderr)
            return 3
    return 0 if event.event == "completed" else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "run":
        return _run(args.job, callback=not args.no_callback)
    return 2  # pragma: no cover - argparse requires a command
