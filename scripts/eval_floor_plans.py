"""Score previously saved floor-plan traces without contacting a provider.

Use one directory per property under --seeds. Each contains floor_plan.png and
a human-checked floor_plan.truth.json with room_types (a list) and area_m2.
Put one raw tours360.plan-model/1 document per property in --results/<id>.json.
Scoring uses no filenames as room hints. Missing and invalid traces score zero.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

from app.schemas.tour_assets import PlanModelData
from app.services.tour_ai.assembly_eval import truth_room_type
from app.services.tour_ai.metric_plan import validate_plan


def room_type(value: str) -> str:
    return truth_room_type(value) or value.strip().lower().replace(" ", "_")


def evaluate(seeds: Path, results: Path) -> dict[str, Any]:
    count = exact = within = correct = slots = invalid = 0
    for image in sorted(seeds.glob("*/floor_plan.png")):
        truth = image.with_name("floor_plan.truth.json")
        if not image.resolve().is_relative_to(
            seeds.resolve()
        ) or not truth.resolve().is_relative_to(seeds.resolve()):
            raise ValueError("Reference must be local to the seed set")
        record = json.loads(truth.read_text(encoding="utf-8"))
        types = record["room_types"]
        area = float(record["area_m2"])
        if (
            not math.isfinite(area)
            or area <= 0
            or not isinstance(types, list)
            or not types
            or not all(isinstance(t, str) and t.strip() for t in types)
        ):
            raise ValueError("Invalid floor plan truth")
        count += 1
        actual: list[str] = []
        predicted = results / f"{image.parent.name}.json"
        if not predicted.resolve().is_relative_to(results.resolve()):
            raise ValueError("Result must be local to the results directory")
        try:
            plan = validate_plan(PlanModelData.model_validate_json(predicted.read_bytes()))
            actual = [room_type(room.room_type or "") for room in plan.rooms]
            total = sum(r.area_m2 or 0 for r in plan.rooms)
            within += int(abs(total - area) <= area * 0.1)
            exact += int(len(actual) == len(types))
        except (FileNotFoundError, ValueError):
            invalid += 1
        # A repeated type needs a distinct match. Both missing and extra rooms cost a slot.
        correct += sum((Counter(actual) & Counter(map(room_type, types))).values())
        slots += max(len(types), len(actual))
    if not count:
        raise ValueError("No floor_plan.png references. Evaluation did not run.")
    return {
        "properties": count,
        "invalid_or_missing": invalid,
        "exact_room_count": exact / count,
        "room_type_multiset_accuracy": correct / slots,
        "area_within_10_percent": within / count,
        "passes": count == 111
        and exact / count >= 0.8
        and correct / slots >= 0.85
        and within / count >= 0.7,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=Path, default=Path("seed_data/hardcoded/properties"))
    parser.add_argument("--results", type=Path, required=True)
    opts = parser.parse_args()
    try:
        report = evaluate(opts.seeds, opts.results)
    except (OSError, KeyError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report["passes"] else 1)
