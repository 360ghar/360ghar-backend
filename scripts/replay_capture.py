"""Replay a phone capture log into an equirect panorama and a quality report.

Usage:
    uv run python scripts/replay_capture.py <session_dir_or_zip> --out <dir> [--width 8192]

Writes <out>/pano.jpg and <out>/report.json and prints the report. Exit code 2
when the capture log is invalid. Contract: 360-tours/docs/capture-log-v1.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.services.capture_stitch.log_format import CaptureLogError  # noqa: E402
from app.services.capture_stitch.replay import replay_capture  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("capture", type=Path, help="session directory or .zip")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--width", type=int, default=8192)
    args = parser.parse_args(argv)
    if args.width < 64 or args.width % 2:
        parser.error("--width must be an even number >= 64")
    try:
        report = replay_capture(args.capture, args.out, width=args.width)
    except CaptureLogError as exc:
        print(f"invalid capture log: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
