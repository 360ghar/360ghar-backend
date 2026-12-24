"""Exercise both seed generators with only the checked-in synthetic catalog."""

from __future__ import annotations

import runpy
import shutil
import subprocess
import sys
from pathlib import Path

from freezegun import freeze_time


def generate_catalog(workdir: Path) -> Path:
    source = Path(__file__).resolve().parents[2] / "seed_data"
    catalog = workdir / "seed_data"
    scripts = catalog / "generators"
    scripts.mkdir(parents=True)
    shutil.copytree(Path(__file__).parent / "seed_inputs", catalog / "hardcoded")
    for name in ("__init__.py", "shared.py"):
        shutil.copyfile(source / name, catalog / name)

    # Both generators resolve their inputs and outputs relative to __file__.
    # Separate interpreters also isolate random.seed and shared.py's import-time reads.
    for name in ("01_generate_seed_data.py", "02_generate_activity.py"):
        script = scripts / name
        shutil.copyfile(source / "generators" / name, script)
        subprocess.run(
            [sys.executable, "-I", __file__, script],
            cwd=workdir,
            env={"TZ": "UTC"},
            check=True,
        )
    return catalog


if __name__ == "__main__":
    with freeze_time("2026-01-15 12:00:00"):
        runpy.run_path(sys.argv[1], run_name="__main__")
