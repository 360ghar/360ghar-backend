"""Entry point of the tour job worker: ``python -m app.worker``.

``apply_worker_env`` must run before anything imports ``app.core.config``,
because the settings object reads the environment once, when it loads.
"""

from __future__ import annotations

from app.worker.env import apply_worker_env


def main() -> None:
    apply_worker_env()
    # Imported after apply_worker_env on purpose: this import loads the settings.
    from app.worker.runner import run_worker_process

    run_worker_process()


if __name__ == "__main__":
    main()
