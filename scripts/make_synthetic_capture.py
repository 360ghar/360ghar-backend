"""Make a synthetic capture log (frames + session.json + truth.json) from an equirect panorama.

Usage:
    uv run python scripts/make_synthetic_capture.py <equirect> --out <dir>
        [--camera main|ultrawide] [--jitter-deg 1] [--drift-deg 2] [--outliers 3,12] [--seed 7]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.services.capture_stitch.synthetic import (  # noqa: E402
    PHONE_MAIN,
    PHONE_ULTRAWIDE,
    NoiseModel,
    make_synthetic_capture,
)

CAMERAS = {"main": PHONE_MAIN, "ultrawide": PHONE_ULTRAWIDE}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("equirect", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--camera", choices=sorted(CAMERAS), default="main")
    parser.add_argument("--jitter-deg", type=float, default=1.0)
    parser.add_argument("--drift-deg", type=float, default=2.0)
    parser.add_argument("--outliers", default="", help="comma-separated frame indexes")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)

    pano = cv2.imread(str(args.equirect), cv2.IMREAD_COLOR)
    if pano is None:
        print(f"cannot read panorama: {args.equirect}", file=sys.stderr)
        return 2
    outliers = tuple(int(x) for x in args.outliers.split(",") if x.strip())
    noise = NoiseModel(jitter_deg=args.jitter_deg, drift_deg=args.drift_deg, outliers=outliers, seed=args.seed)
    out = make_synthetic_capture(pano, args.out, CAMERAS[args.camera], noise, source_name=args.equirect.stem)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
