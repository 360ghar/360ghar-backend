"""Small labelled layouts check scoring and CLI isolation without the private corpus."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from app.services.tour_ai.assembly_eval import (
    evaluate_property,
    load_seed_property,
    score_property,
    summarize,
    truth_room_type,
)

FIXTURES = Path("tests/fixtures/tour_eval")


@pytest.fixture
def corpus(tmp_path):
    root = tmp_path / "properties"
    shutil.copytree(FIXTURES, root)
    for model in root.glob("*/tour.json"):
        for i, scene in enumerate(json.loads(model.read_text())["scenes"]):
            path = model.parent / scene["image_url"]
            path.parent.mkdir(exist_ok=True)
            Image.new("RGB", (128, 64), (i * 40, 100, 0)).save(path)
    return root


@pytest.mark.parametrize(
    "key,answer",
    [
        ("master_bedroom_2", "bedroom"),
        ("kids_bedroom", "bedroom"),
        ("guest_bedroom", "bedroom"),
        ("foyer_3", "entrance"),
        ("entry", "entrance"),
        ("lounge", "living_room"),
        ("drawing_room", "living_room"),
        ("study", "home_office"),
        ("office", "home_office"),
        ("utility", "laundry_room"),
        ("office_space_99", None),
        ("bedroom", "bedroom"),
    ],
)
def test_room_type_truth_from_scene_id(key, answer):
    assert truth_room_type(key) == answer


def test_links_truth_undirected_and_perfect_prediction(corpus):
    item = load_seed_property(corpus / "p1")
    assert item.links == {("lounge", "master_bedroom_2"), ("master_bedroom_2", "utility")}
    row = score_property(item, item.labels, {*item.links, ("utility", "master_bedroom_2")})
    summary = summarize([row], provider="fake", pose_provider="fake")
    assert (
        summary.room_type_accuracy
        == summary.link_precision
        == summary.link_recall
        == summary.link_f1
        == 1
    )
    assert summary.properties == 1 and summary.scenes_labelled == 3


def test_scores_known_errors_and_ignores_unlabelled_rooms(corpus):
    item = load_seed_property(corpus / "p2")
    assert "unlabelled" not in item.labels
    row = score_property(
        item,
        {"foyer": "entrance", "kitchen": "bedroom", "office_3": "home_office"},
        {("kitchen", "foyer"), ("unlabelled", "foyer")},
    )
    summary = summarize([row], provider="fake", pose_provider=None)
    assert summary.scenes_labelled == 3 and summary.room_type_accuracy == pytest.approx(2 / 3)
    assert summary.link_precision == 0.5 and summary.link_recall == pytest.approx(1 / 3)
    assert summary.link_f1 == pytest.approx(0.4)


def test_load_rejects_path_outside_property(corpus):
    model = corpus / "p1" / "tour.json"
    body = json.loads(model.read_text())
    body["scenes"][0]["image_url"] = "../p2/equirectangular_images/0.jpg"
    model.write_text(json.dumps(body))
    with pytest.raises(ValueError, match="image"):
        load_seed_property(model.parent)


@pytest.mark.asyncio
async def test_provider_does_not_see_labels_or_paths(corpus):
    class Recorder:
        calls = 0

        async def complete_json(self, messages, vision_input=None):
            assert vision_input
            self.calls += 1
            assert "master_bedroom_2" not in str(messages)
            assert "equirectangular_images" not in str(messages)
            return {"room_type": "bedroom", "openings": []}

    ai = Recorder()
    row = await evaluate_property(load_seed_property(corpus / "p1"), ai, None)
    assert ai.calls >= 3 and row.scenes_correct == 1


def run(root, out):
    return subprocess.run(
        [
            sys.executable,
            "scripts/eval_tour_assembly.py",
            "--provider",
            "fake",
            "--seed-dir",
            str(root),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=80,
    )


def test_script_runs_offline_with_fake(tmp_path, corpus):
    out = tmp_path / "out"
    result = run(corpus, out)
    assert result.returncode == 0, result.stderr
    summary = json.loads((out / "summary.json").read_text())
    assert summary["properties"] == 2 and summary["scenes_labelled"] == 6
    assert summary["provider"] == "fake" and summary["pose_provider"] == "fake"
    assert {
        "link_precision",
        "link_recall",
        "link_f1",
        "room_type_accuracy",
        "created_at",
    } <= summary.keys()
    assert len((out / "rows.jsonl").read_text().splitlines()) == 2


def test_script_missing_seed_dir_exits_0(tmp_path):
    result = run(tmp_path / "absent", tmp_path / "out")
    assert result.returncode == 0 and "NOT-RUN" in result.stdout
    assert not (tmp_path / "out" / "summary.json").exists()
