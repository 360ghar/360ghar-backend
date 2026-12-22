"""Evaluate the room labels and navigation graph against local tour.json files.

Run uv run python scripts/eval_tour_assembly.py --out DIR for an offline smoke
check. The explicit --provider agnes option sends web images to the live model.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def run(args: argparse.Namespace) -> int:
    if not args.seed_dir.is_dir():
        print(f"NOT-RUN. No property folder at {args.seed_dir}.")
        return 0
    if args.provider == "fake":
        # Keep local runs independent of .env files and hosted credentials.
        os.environ.update(
            PYTHON_DOTENV_DISABLED="1",
            ENVIRONMENT="test",
            DATABASE_URL="postgresql+psycopg://test:test@127.0.0.1:1/test",
            SUPABASE_URL="https://mock.supabase.co",
            SUPABASE_PUBLISHABLE_KEY="mock",
            SUPABASE_SECRET_KEY="mock",
        )
    from app.services.tour_ai.assembly_eval import (
        FakeRoomProvider,
        evaluate_property,
        load_seed_property,
        summarize,
    )
    from app.services.tour_media.providers.pose import FakePoseProvider

    if args.provider == "fake":
        provider = FakeRoomProvider()
        pose = FakePoseProvider()
        print("Offline smoke check. The fixed responses do not measure model accuracy.")
    else:
        from app.services.tour_ai.helpers import _get_ai_provider_safe

        provider = await _get_ai_provider_safe()
        pose = None

    rows = []
    for path in sorted(args.seed_dir.iterdir()):
        if not path.is_dir() or path.is_symlink():
            continue
        item = load_seed_property(path)
        if item is None:
            continue
        rows.append(await evaluate_property(item, provider, pose))
        if args.limit and len(rows) >= args.limit:
            break
    if not rows:
        print("NOT-RUN. No property contains a tour.json file.")
        return 0
    args.out.mkdir(parents=True, exist_ok=True)
    summary = summarize(rows, provider=args.provider, pose_provider=pose.name if pose else None)
    (args.out / "rows.jsonl").write_text(
        "".join(row.model_dump_json() + "\n" for row in rows), encoding="utf-8"
    )
    (args.out / "summary.json").write_text(
        summary.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    print(summary.model_dump_json())
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--seed-dir", type=Path, default=ROOT / "seed_data" / "hardcoded" / "properties"
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--provider", choices=["fake", "agnes"], default="fake")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive.")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
