"""python -m tours360_gpu run <job.json>."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tours360_gpu import cli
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


@pytest.mark.parametrize("status", [200, 202, 307, 404, 500])
def test_only_a_2xx_callback_counts_as_delivered(monkeypatch, capsys, status):
    monkeypatch.setenv("GPU_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setattr(
        cli,
        "post_event",
        lambda *args, **kwargs: httpx.Response(status, request=httpx.Request("POST", "https://x")),
    )
    code = main(["run", str(GOLDEN_JOB)])
    assert code == (1 if 200 <= status < 300 else 3)  # 1: the golden job fails not_implemented
