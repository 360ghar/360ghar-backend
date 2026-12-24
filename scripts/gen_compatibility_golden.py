#!/usr/bin/env python3
"""Write the flatmates compatibility golden file, meant for the backend, web and mobile engines.

Usage: uv run python scripts/gen_compatibility_golden.py

Every case holds two lifestyle profiles and the exact ``calculate_compatibility`` result.
Only the backend is tested against it so far. A client repository can copy the file and run
its local engine against it.
"""

from __future__ import annotations

import json
import sys
from itertools import combinations_with_replacement
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.models.enums import (
    Cleanliness,
    FlatmatesDrinkingType,
    FlatmatesSmokingType,
    FoodHabits,
    GuestsPolicy,
    SleepSchedule,
    WorkStyle,
)
from app.services.flatmates.compatibility import calculate_compatibility

GOLDEN = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "flatmates_compatibility_golden.json"

DIMENSIONS = {
    "sleep_schedule": SleepSchedule,
    "cleanliness": Cleanliness,
    "food_habits": FoodHabits,
    "smoking": FlatmatesSmokingType,
    "drinking": FlatmatesDrinkingType,
    "guests_policy": GuestsPolicy,
    "work_style": WorkStyle,
}

_FULL = {
    "sleep_schedule": "early_bird",
    "cleanliness": "tidy",
    "food_habits": "vegetarian",
    "smoking": "never",
    "drinking": "never",
    "guests_policy": "occasional_ok",
    "work_style": "office",
}
_OPPOSITE = {
    "sleep_schedule": "night_owl",
    "cleanliness": "minimal",
    "food_habits": "non_vegetarian",
    "smoking": "regularly",
    "drinking": "regularly",
    "guests_policy": "open_house",
    "work_style": "wfh",
}
_GAPS = {"cleanliness": "minimal", "food_habits": "no_preference"}

# Whole profiles: complete, partial, blank and unknown answers, and exact halves.
_PROFILES: list[tuple[str, dict[str, str], dict[str, str]]] = [
    ("complete profiles, all equal", _FULL, _FULL),
    ("complete profiles, far apart", _FULL, _OPPOSITE),
    ("complete profiles, far apart, sides swapped", _OPPOSITE, _FULL),
    ("complete profiles, two gaps", _FULL, _FULL | {"sleep_schedule": "night_owl", "smoking": "regularly"}),
    ("both blank", {}, {}),
    ("peer blank", _FULL, {}),
    ("user blank", {}, _FULL),
    ("empty string and spaces count as missing", _FULL, _FULL | {"sleep_schedule": "", "cleanliness": "  "}),
    ("no answered dimension in common", {"smoking": "never"}, {"drinking": "never"}),
    ("one shared answer out of several", _FULL, {"guests_policy": "open_house"}),
    ("missing answers are left out of the average", _FULL, {"food_habits": "vegetarian", "smoking": "regularly"}),
    ("82.5 rounds to the even 82", _FULL, _FULL | _GAPS | {"work_style": "wfh"}),
    ("85.5 rounds to the even 86", _FULL, _FULL | _GAPS),
    ("an unknown value scores 0 but counts as answered", _FULL, _FULL | {"cleanliness": "not_a_value"}),
]


def _user(profile: dict[str, str]) -> Any:
    return SimpleNamespace(**{f"flatmates_{key}": profile.get(key) for key in DIMENSIONS})


def _case(name: str, user: dict[str, str], peer: dict[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "user": {key: user.get(key) for key in DIMENSIONS},
        "peer": {key: peer.get(key) for key in DIMENSIONS},
        "expected": calculate_compatibility(_user(user), _user(peer)),
    }


def render() -> str:
    """The exact file content, one case per line: every value pair, then whole profiles."""
    cases = [
        _case(f"{key}: {a.value} / {b.value}", {key: a.value}, {key: b.value})
        for key, values in DIMENSIONS.items()
        for a, b in combinations_with_replacement(values, 2)
    ]
    cases += [_case(*profile) for profile in _PROFILES]
    lines = ",\n".join(json.dumps(case) for case in cases)
    return f'{{"cases": [\n{lines}\n]}}\n'


def main() -> int:
    GOLDEN.write_text(render(), encoding="utf-8")
    print(f"wrote {GOLDEN}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
