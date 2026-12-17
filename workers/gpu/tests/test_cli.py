"""python -m tours360_gpu run <job.json>."""

from __future__ import annotations

import json
from pathlib import Path

from tours360_gpu.cli import main

GOLDEN_JOB = Path(__file__).resolve().parents[1] / "contract" / "gpu-job-v1.example.json"


def test_run_without_callback_prints_the_failed_event(capsys):
    code = main(["run", str(GOLDEN_JOB), "--no-callback"])

    event = json.loads(capsys.readouterr().out)
    assert code == 1
    assert event["schema"] == "tours360.gpu-event/1"
    assert event["event"] == "failed"
    assert event["error"]["code"] == "not_implemented"


def test_run_with_callback_needs_the_secret(monkeypatch, capsys):
    monkeypatch.delenv("GPU_WEBHOOK_SECRET", raising=False)
    assert main(["run", str(GOLDEN_JOB)]) == 2
    assert "GPU_WEBHOOK_SECRET" in capsys.readouterr().err


def test_bad_job_file(tmp_path, capsys):
    bad = tmp_path / "job.json"
    bad.write_text("{}")
    assert main(["run", str(bad), "--no-callback"]) == 2
