"""SQLite regressions for partial feedback and transactional idempotency."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from pacebase.adapters.sqlite.database import (  # type: ignore[import-untyped]
    open_database,
    run_migrations,
)
from pacebase.adapters.sqlite.repositories import SQLiteRepository  # type: ignore[import-untyped]
from pacebase.domain.entities import SubjectiveFeeling  # type: ignore[import-untyped]
from pacebase.domain.errors import ConflictError  # type: ignore[import-untyped]

TIMESTAMP = datetime(2026, 8, 11, 20, 0, tzinfo=UTC)


def _feeling(*, energy: int | None = 4, note: str | None = None) -> SubjectiveFeeling:
    return SubjectiveFeeling(timestamp=TIMESTAMP, energy=energy, note=note)


async def _count(repository: SQLiteRepository) -> int:
    cursor = await repository._db.execute("SELECT COUNT(*) FROM subjective_feelings")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


@pytest.mark.asyncio
async def test_idempotent_retry_returns_original_row(migrated_db: SQLiteRepository) -> None:
    first = await migrated_db.save_feeling(
        _feeling(), idempotency_key="retry-1", request_fingerprint="same-request"
    )
    second = await migrated_db.save_feeling(
        _feeling(), idempotency_key="retry-1", request_fingerprint="same-request"
    )

    assert second.id == first.id
    assert second.timestamp == first.timestamp
    assert second.created_at == first.created_at
    assert await _count(migrated_db) == 1


@pytest.mark.asyncio
async def test_conflicting_idempotency_reuse_rejected(migrated_db: SQLiteRepository) -> None:
    await migrated_db.save_feeling(
        _feeling(), idempotency_key="retry-2", request_fingerprint="first-request"
    )

    with pytest.raises(ConflictError, match="different request"):
        await migrated_db.save_feeling(
            _feeling(energy=2),
            idempotency_key="retry-2",
            request_fingerprint="different-request",
        )

    assert await _count(migrated_db) == 1


@pytest.mark.asyncio
async def test_retry_after_delete_does_not_resurrect(migrated_db: SQLiteRepository) -> None:
    created = await migrated_db.save_feeling(
        _feeling(), idempotency_key="retry-3", request_fingerprint="same-request"
    )
    assert created.id is not None
    await migrated_db.delete_feeling(created.id)

    replacement = await migrated_db.save_feeling(_feeling(energy=2))
    assert replacement.id != created.id

    with pytest.raises(ConflictError, match="deleted"):
        await migrated_db.save_feeling(
            _feeling(), idempotency_key="retry-3", request_fingerprint="same-request"
        )

    assert await _count(migrated_db) == 1


@pytest.mark.asyncio
async def test_note_only_feedback_persists_without_invented_ratings(
    migrated_db: SQLiteRepository,
) -> None:
    saved = await migrated_db.save_feeling(_feeling(energy=None, note="rest day"))
    fetched = await migrated_db.get_feeling(saved.id)
    assert fetched is not None
    assert fetched.note == "rest day"
    assert fetched.energy is None
    assert fetched.sleep_quality is None


@pytest.mark.asyncio
async def test_concurrent_same_key_creates_one_row(db_path: Path) -> None:
    async with open_database(db_path) as db:
        await run_migrations(db)

    async with open_database(db_path) as db1, open_database(db_path) as db2:
        repo1 = SQLiteRepository(db1)
        repo2 = SQLiteRepository(db2)
        first, second = await asyncio.gather(
            repo1.save_feeling(
                _feeling(), idempotency_key="retry-4", request_fingerprint="same-request"
            ),
            repo2.save_feeling(
                _feeling(), idempotency_key="retry-4", request_fingerprint="same-request"
            ),
        )

        assert first.id == second.id
        assert await _count(repo1) == 1
