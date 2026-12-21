"""Evaluate the capture stitch on synthetic captures made from the seed equirect panoramas.

Usage:
    uv run python scripts/eval_capture_stitch.py --out <dir>
        [--seed-dir seed_data/hardcoded/properties] [--limit 20] [--camera main|ultrawide]

For each of the first --limit panoramas (sorted paths), make a synthetic capture
with the default noise model, replay it at 2048 px wide, and collect the truth
error, components, coverage, overlap difference and seam residual. Writes <out>/summary.json
(per-panorama rows, medians, worst 3) and keeps each pano.jpg + report.json
under <out>/panos/. The seed panoramas are git-ignored; when --seed-dir does
not exist the script prints a message and exits 0.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
from pathlib import Path
from typing import Any

import cv2

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.services.capture_stitch.replay import replay_capture  # noqa: E402
from app.services.capture_stitch.synthetic import (  # noqa: E402
    PHONE_MAIN,
    PHONE_ULTRAWIDE,
    NoiseModel,
    make_synthetic_capture,
)

SUMMARY_SCHEMA = "tours360.stitch-eval/1"
DEFAULT_SEED_DIR = PROJECT_ROOT / "seed_data" / "hardcoded" / "properties"
PANO_GLOB = "*/equirectangular_images/*"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
EVAL_WIDTH = 2048
WORST_COUNT = 3
CAMERAS = {"main": PHONE_MAIN, "ultrawide": PHONE_ULTRAWIDE}


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 4) if values else None


def _row(name: str, report: dict[str, Any]) -> dict[str, Any]:
    truth = report["truth_error_deg"] or {}
    seam = report["seam_residual_px_at_8192"] or {}
    return {
        "pano": name,
        "truth_error_mean_deg": truth.get("mean"),
        "truth_error_max_main_deg": truth.get("max_main"),
        "components": report["components"],
        "isolated": report["isolated"],
        "coverage": report["coverage"],
        "main_component_fraction": report["main_component_fraction"],
        "overlap_diff_gray": report["overlap_diff_gray"],
        "seam_residual_mean_px": seam.get("mean"),
        "seam_residual_p95_px": seam.get("p95"),
        "pairs": report["pairs"],
        "seconds": round(sum(report["timings_s"].values()), 2),
    }


def _summarise(camera: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if "error" not in r]

    def column(key: str) -> list[float]:
        return [float(r[key]) for r in ok if r.get(key) is not None]

    worst = sorted(ok, key=lambda r: r["truth_error_mean_deg"] or 0.0, reverse=True)[:WORST_COUNT]
    return {
        "schema": SUMMARY_SCHEMA,
        "camera": camera,
        "eval_width": EVAL_WIDTH,
        "noise": vars(NoiseModel()) | {"outliers": []},
        "count": len(rows),
        "failed": len(rows) - len(ok),
        "medians": {
            "truth_error_mean_deg": _median(column("truth_error_mean_deg")),
            "truth_error_max_main_deg": _median(column("truth_error_max_main_deg")),
            "main_component_frames": _median([float(r["components"][0]) for r in ok]),
            "isolated_frames": _median([float(len(r["isolated"])) for r in ok]),
            "coverage": _median(column("coverage")),
            "main_component_fraction": _median(column("main_component_fraction")),
            "overlap_diff_gray": _median(column("overlap_diff_gray")),
            "seam_residual_mean_px": _median(column("seam_residual_mean_px")),
            "seconds": _median(column("seconds")),
        },
        "worst": [{"pano": r["pano"], "truth_error_mean_deg": r["truth_error_mean_deg"]} for r in worst],
        "rows": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed-dir", type=Path, default=DEFAULT_SEED_DIR)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--camera", choices=sorted(CAMERAS), default="main")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1")

    if not args.seed_dir.is_dir():
        print(f"seed directory not found: {args.seed_dir} (seed panoramas are git-ignored); nothing to evaluate")
        return 0
    panos = sorted(p for p in args.seed_dir.glob(PANO_GLOB) if p.suffix.lower() in IMAGE_SUFFIXES)[: args.limit]
    if not panos:
        print(f"no panoramas under {args.seed_dir}/{PANO_GLOB}; nothing to evaluate")
        return 0

    rows: list[dict[str, Any]] = []
    for k, pano_path in enumerate(panos):
        name = f"{pano_path.parent.parent.name}/{pano_path.name}"
        pano = cv2.imread(str(pano_path), cv2.IMREAD_COLOR)
        if pano is None:
            rows.append({"pano": name, "error": "cannot decode image"})
            continue
        with tempfile.TemporaryDirectory() as tmp:
            capture = make_synthetic_capture(
                pano, Path(tmp) / "capture", CAMERAS[args.camera], NoiseModel(), source_name=pano_path.stem
            )
            try:
                report = replay_capture(capture, args.out / "panos" / f"{k:03d}_{pano_path.stem}", width=EVAL_WIDTH)
            except (cv2.error, RuntimeError, ValueError) as exc:
                rows.append({"pano": name, "error": str(exc)})
                print(f"[{k + 1}/{len(panos)}] {name}: FAILED {exc}")
                continue
        row = _row(name, report)
        rows.append(row)
        print(
            f"[{k + 1}/{len(panos)}] {name}: truth mean {row['truth_error_mean_deg']} deg, "
            f"isolated {len(row['isolated'])}, coverage {row['coverage']}"
        )

    summary = _summarise(args.camera, rows)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("camera", "count", "failed", "medians", "worst")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
