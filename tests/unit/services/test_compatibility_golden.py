"""The compatibility golden file the web and mobile engines are tested against is current."""

from __future__ import annotations

import json

from scripts.gen_compatibility_golden import DIMENSIONS, GOLDEN, render


def test_golden_file_matches_the_engine():
    assert GOLDEN.read_text(encoding="utf-8") == render(), (
        "the golden file is stale. Run: uv run python scripts/gen_compatibility_golden.py"
    )


def test_golden_file_covers_every_value_and_the_unknown_result():
    cases = json.loads(GOLDEN.read_text(encoding="utf-8"))["cases"]

    for key, values in DIMENSIONS.items():
        assert {case["user"][key] for case in cases} >= {value.value for value in values}
    assert any(case["expected"]["percentage"] is None for case in cases)
