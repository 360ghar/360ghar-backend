"""Seed JSON must fit the ORM and the migrated schema (contract-audit S1, S3)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.models.core import AppVersion
from app.models.data_hub import AuctionAlert
from app.models.enums import AppKey, DevicePlatform, RentalApplicationStatus
from app.models.users import User
from tests.fixtures.seed_catalog import generate_catalog

SEED = Path(__file__).resolve().parents[2] / "seed_data"


@pytest.fixture(scope="module")
def catalog(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return generate_catalog(tmp_path_factory.mktemp("seed-contract"))


def _datasets(catalog: Path, rel: str) -> Iterator[list[dict]]:
    """Always check the generated fixture and independently check each local file present."""
    local = SEED / rel
    paths = [catalog / rel]
    if local.exists():
        paths.append(local)
    for path in paths:
        records = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(records, list)
            or not records
            or not all(isinstance(row, dict) and row for row in records)
        ):
            pytest.fail(f"{path} must contain a non-empty array of non-empty records")
        yield records


def _unknown_keys(records: list[dict], model) -> set[str]:
    cols = set(model.__table__.columns.keys())
    keys = {k for r in records for k in r if not k.startswith("_")}
    return {k for k in keys if k not in cols and not k.endswith("_ref")}


@pytest.mark.parametrize("rel", ["seed/01_users.json", "hardcoded/01_users.json"])
def test_user_records_use_only_orm_columns(catalog, rel):
    for records in _datasets(catalog, rel):
        assert _unknown_keys(records, User) == set()
        assert all(r.get("email") or r.get("phone") for r in records)


def test_auction_alert_records_use_only_orm_columns(catalog):
    for records in _datasets(catalog, "generated/15_auction_alerts.json"):
        assert _unknown_keys(records, AuctionAlert) == set()
        assert all(r.get("user_id_ref") or r.get("user_id") for r in records)


def test_app_versions_use_allowed_app_keys(catalog):
    for records in _datasets(catalog, "hardcoded/07_app_versions.json"):
        assert _unknown_keys(records, AppVersion) == set()
        assert {r["app"] for r in records} <= {k.value for k in AppKey}
        assert {r["platform"] for r in records} <= {p.value for p in DevicePlatform}
        assert all(r["version"] for r in records)


def test_rental_application_statuses_are_valid(catalog):
    allowed = {s.value for s in RentalApplicationStatus}
    for records in _datasets(catalog, "seed/16_rental_applications.json"):
        assert {r["_type"] for r in records} <= {"form", "application"}
        statuses = {r["status"] for r in records if r["_type"] == "application"}
        assert statuses
        assert statuses <= allowed
