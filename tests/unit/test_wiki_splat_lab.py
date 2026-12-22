"""The Splat Lab API was removed on 2026-08-08 (commit ``d7f16cf``).

The wiki keeps the old rows as history, but every line that names the Splat
Lab must say that it was removed, so no reader takes it for a live feature.
The check ignores case: "Splat Lab", "splat lab", "Removed" and "removed" all
count.
"""

from __future__ import annotations

from pathlib import Path

WIKI_DIR = Path(__file__).resolve().parents[2] / ".wiki"


def _wiki_pages() -> list[Path]:
    return sorted(p for p in WIKI_DIR.rglob("*.md") if "node_modules" not in p.parts)


def test_wiki_folder_has_pages():
    assert WIKI_DIR.is_dir()
    assert _wiki_pages(), "no .md pages under .wiki/"


def test_no_live_splat_lab_mentions():
    live: list[str] = []
    for page in _wiki_pages():
        for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), start=1):
            folded = line.casefold()
            if "splat lab" in folded and "removed" not in folded:
                live.append(f"{page.relative_to(WIKI_DIR)}:{number}: {line.strip()}")
    assert not live, "Splat Lab lines that do not say 'removed':\n" + "\n".join(live)
