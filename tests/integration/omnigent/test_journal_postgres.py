"""Real database and object totals for the default live journal workload."""

import pytest

from tests.unit.omnigent.test_bridge_store import (
    assert_latest_stream_cursor,
    assert_overlapping_journal_delivery_handoff,
    assert_recent_event_kinds,
)
from tests.unit.omnigent.test_execute import (
    _durable_journal_harness,
    _measure_journal,
)

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci, pytest.mark.asyncio]


@pytest.mark.timeout(180)
@pytest.mark.parametrize("batch_size", [1, 32], ids=["paced", "burst"])
async def test_live_journal_totals(
    monkeypatch, tmp_path, control_plane_postgres_url, batch_size
):
    metrics = await _measure_journal(
        monkeypatch, tmp_path, batch_size, control_plane_postgres_url
    )
    assert metrics["live"]["index_inserts"] == 515
    assert metrics["total"]["wal_bytes"] > 0
    assert metrics["total"]["blks_hit"] > 0


async def test_retry_cursor_reads_one_value_from_postgres(
    monkeypatch, tmp_path, control_plane_postgres_url
):
    harness = await _durable_journal_harness(
        monkeypatch, tmp_path, control_plane_postgres_url
    )
    try:
        await assert_latest_stream_cursor(harness.store)
    finally:
        await harness.engine.dispose()


async def test_recent_event_kinds_read_frame_fields_from_postgres(
    monkeypatch, tmp_path, control_plane_postgres_url
):
    harness = await _durable_journal_harness(
        monkeypatch, tmp_path, control_plane_postgres_url
    )
    try:
        await assert_recent_event_kinds(harness.store)
    finally:
        await harness.engine.dispose()


async def test_journal_migration_preserves_sessions_and_pending_work(
    control_plane_postgres_url,
):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    migration = import_module(
        "api_service.migrations.versions.420_omnigent_journal_batches"
    )

    def migrate(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    engine = create_async_engine(control_plane_postgres_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE omnigent_bridge_sessions (bridge_session_id varchar(255) PRIMARY KEY)"
                )
            )
            await conn.execute(
                text("INSERT INTO omnigent_bridge_sessions VALUES ('live')")
            )
            await conn.run_sync(migrate, migration.upgrade)
            await conn.execute(
                text(
                    "INSERT INTO omnigent_journal_batches VALUES ('live', 0, '{}', '{}')"
                )
            )
            with pytest.raises(RuntimeError, match="Compact live"):
                await conn.run_sync(migrate, migration.downgrade)
            assert (
                await conn.scalar(text("SELECT count(*) FROM omnigent_journal_batches"))
                == 1
            )
            await conn.execute(text("DELETE FROM omnigent_journal_batches"))
            await conn.run_sync(migrate, migration.downgrade)
            assert (
                await conn.scalar(
                    text("SELECT bridge_session_id FROM omnigent_bridge_sessions")
                )
                == "live"
            )
    finally:
        await engine.dispose()


async def test_overlapping_journal_delivery_handoff_on_postgres(
    monkeypatch, tmp_path, control_plane_postgres_url
):
    harness = await _durable_journal_harness(
        monkeypatch, tmp_path, control_plane_postgres_url
    )
    try:
        await assert_overlapping_journal_delivery_handoff(harness.store, monkeypatch)
    finally:
        await harness.engine.dispose()
