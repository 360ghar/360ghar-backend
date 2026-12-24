"""Check operator-reviewed evidence from stdin. Write only with --apply.

The privileged reviewer verifies time, coordinates, direction, camera provenance,
absence of AI edits and redaction against originals. Never use a client claim.
The evidence must include the SHA-256 of the exact reviewed web rendition.
This tool grants no consent for Google or other external services.
"""

import argparse
import asyncio
import sys

from app.core.database import get_bg_session_factory
from app.services.tour_ai.street_view import CaptureProof, record_review


async def main(apply: bool) -> None:
    proof = CaptureProof.model_validate_json(sys.stdin.buffer.read(16385))
    async with get_bg_session_factory()() as db:
        await record_review(db, proof)
        if apply:
            await db.commit()
        else:
            await db.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Store evidence for this release")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.apply))
    except Exception:
        sys.exit("Review failed. Check authorization, evidence, media digest and release.")
    print("Stored reviewed evidence." if args.apply else "Evidence matches. No changes committed.")
