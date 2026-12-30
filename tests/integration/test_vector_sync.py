"""The incremental property embedding sync, run against real pgvector tables."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.vector import sync
from app.vector.store import acquire_advisory_lock
from tests.fixtures.factories import PropertyFactory
from tests.integration.test_statement_counts import recorded_statements


def _vector_for(title: str) -> list[float]:
    """A 768-d vector that identifies the title it was made from."""
    return [float(len(title))] + [0.0] * 767


@pytest_asyncio.fixture
async def vector_db(db_session, monkeypatch):
    """The two sync tables (migration-only, so not in the model metadata) and a fake embedder."""
    await db_session.execute(
        text(
            "CREATE TABLE property_embeddings (property_id BIGINT PRIMARY KEY, "
            "embedding vector(768) NOT NULL, metadata JSONB NOT NULL, emb_text_hash TEXT NOT NULL, "
            "created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ)"
        )
    )
    await db_session.execute(
        text("CREATE TABLE vector_sync_state (key TEXT PRIMARY KEY, last_watermark TIMESTAMPTZ)")
    )
    await db_session.execute(text("INSERT INTO vector_sync_state VALUES ('properties', NULL)"))

    @asynccontextmanager
    async def session():
        yield db_session

    async def fake_embed(texts):
        return [_vector_for(t.splitlines()[0]) for t in texts]

    monkeypatch.setattr(sync, "AsyncSessionLocalBG", session)
    monkeypatch.setattr(sync, "embed", fake_embed)
    return db_session


async def _stored(db) -> dict[int, float]:
    rows = await db.execute(
        text("SELECT property_id, (embedding::real[])[1] FROM property_embeddings")
    )
    return {pid: first for pid, first in rows.all()}


@pytest.mark.asyncio
async def test_a_priced_property_is_embedded(vector_db, test_property):
    await vector_db.commit()

    await sync.run_property_vector_sync()

    prices = await vector_db.execute(
        text("SELECT metadata->'base_price', metadata->'monthly_rent' FROM property_embeddings")
    )
    assert prices.one() == (float(test_property.base_price), 50000.0)


@pytest.mark.asyncio
async def test_changed_row_after_an_unchanged_row_gets_its_own_vector(vector_db, test_user):
    db = vector_db
    a = await PropertyFactory.create(db, owner=test_user, title="A")
    b = await PropertyFactory.create(db, owner=test_user, title="BB")
    await db.commit()
    await sync.run_property_vector_sync()
    before = await _stored(db)

    # Both rows are touched, but only b's embedding text changes.
    await db.execute(
        text("UPDATE properties SET updated_at = now() + interval '1 hour' WHERE id = :id"),
        {"id": a.id},
    )
    await db.execute(
        text(
            "UPDATE properties SET title = 'BBBBBBBB', updated_at = now() + interval '2 hours' "
            "WHERE id = :id"
        ),
        {"id": b.id},
    )
    await db.commit()

    stats = await sync.run_property_vector_sync()

    after = await _stored(db)
    assert after[a.id] == before[a.id]
    assert after[b.id] != before[b.id]
    assert stats == {"scanned": 2, "embedded": 1, "updated": 2}


@pytest.mark.asyncio
async def test_every_changed_row_of_a_batch_gets_its_own_vector(vector_db, test_user):
    db = vector_db
    rows = [
        await PropertyFactory.create(db, owner=test_user, title=t)
        for t in ("A", "B" * 20, "C" * 40)
    ]
    await db.commit()
    await sync.run_property_vector_sync()
    first = await _stored(db)
    assert len(set(first.values())) == 3

    # The first and the last text change, with the unchanged row between them in the batch.
    for hours, (row, title) in enumerate(
        zip(rows, ("A" * 8, "B" * 20, "C" * 49), strict=True), start=1
    ):
        await db.execute(
            text(
                "UPDATE properties SET title = :title, "
                "updated_at = now() + make_interval(hours => :hours) WHERE id = :id"
            ),
            {"title": title, "hours": hours, "id": row.id},
        )
    await db.commit()
    stats = await sync.run_property_vector_sync()

    assert stats == {"scanned": 3, "embedded": 2, "updated": 3}
    a, b, c = (row.id for row in rows)
    second = await _stored(db)
    assert second == {a: first[a] + 7, b: first[b], c: first[c] + 9}


@pytest.mark.asyncio
async def test_rows_that_share_a_timestamp_across_a_batch_edge_are_all_embedded(
    vector_db, test_user, monkeypatch
):
    """A bulk UPDATE stamps every row with one transaction time, so a batch can end inside a tie."""
    db = vector_db
    ids = [(await PropertyFactory.create(db, owner=test_user, title=t)).id for t in "ABC"]
    await db.execute(text("UPDATE properties SET updated_at = now()"))
    await db.commit()
    monkeypatch.setattr(sync.settings, "VECTOR_SYNC_BATCH_SIZE", 2)

    await sync.run_property_vector_sync()
    await sync.run_property_vector_sync()

    assert sorted(await _stored(db)) == sorted(ids)


@pytest.mark.asyncio
async def test_stored_hashes_are_read_together(vector_db, test_user):
    db = vector_db
    counts = {}
    for day, title in enumerate("ABC", start=1):
        listing = await PropertyFactory.create(db, owner=test_user, title=title)
        listing.updated_at = datetime(2090, 1, day, tzinfo=UTC)
        await db.commit()
        changed = await sync._fetch_changed_properties(db, None, 10)
        with recorded_statements(db) as statements:
            *_, need_embed = await sync._prepare_batch(db, changed)
        counts[len(changed)] = len(statements)
        # Every row but the new one is stored with the hash it still has.
        assert need_embed.count(True) == 1
        await sync.run_property_vector_sync()
    assert counts == {1: 2, 2: 2, 3: 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_the_lock_ends_with_the_transaction(vector_db, test_engine, monkeypatch, fails):
    """The pooler may give the next transaction another connection, so no later unlock is safe."""
    free = []

    async def try_lock_elsewhere():
        async with AsyncSession(test_engine) as other:
            free.append(await acquire_advisory_lock(other))

    async def read_nothing(*_args):
        await try_lock_elsewhere()
        if fails:
            raise RuntimeError("read failed")
        return []

    @asynccontextmanager
    async def pooled_session():
        # The connection stays open after the session, as it does behind a pooler.
        async with test_engine.connect() as connection, AsyncSession(connection) as db:
            try:
                yield db
            finally:
                await db.rollback()
                await try_lock_elsewhere()

    monkeypatch.setattr(sync, "AsyncSessionLocalBG", pooled_session)
    monkeypatch.setattr(sync, "read_watermark", AsyncMock(return_value=None))
    monkeypatch.setattr(sync, "_fetch_changed_properties", read_nothing)

    if fails:
        with pytest.raises(RuntimeError, match="read failed"):
            await sync.run_property_vector_sync()
    else:
        assert (await sync.run_property_vector_sync())["scanned"] == 0

    assert free == [False, True]  # during the read, after the run
