"""Dropping the retired Manifest registry is gated on a verified export.

Revision ``376_drop_manifest_registry_4192`` drops only the ``manifest``
table. An empty table (fresh install) drops without approval; a populated or
unreadable one is refused until the operator binds the row count of a
verified ``pg_dump`` snapshot to an explicit approval. The drop is
irreversible and its downgrade points operators to that pre-upgrade export.
Revision ``381_manifest_drain_audit_4191`` applies the same gate to databases
where the table survived.
"""

from __future__ import annotations

import importlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from moonmind.gates.manifest_registry_migration_4191 import (
    DRAIN_APPROVAL_ENV_VAR,
    DRAIN_APPROVAL_VALUE,
    DRAIN_EXPORT_ROW_COUNT_ENV_VAR,
    is_drain_approved,
    require_registry_drop_approval,
)

_VERSIONS = "api_service.migrations.versions"


def _migration(name: str, connection, monkeypatch):
    module = importlib.import_module(f"{_VERSIONS}.{name}")
    monkeypatch.setattr(
        module, "op", Operations(MigrationContext.configure(connection))
    )
    return module


def _create_registry(connection, *, rows: int) -> None:
    connection.execute(sa.text("CREATE TABLE manifest (id INTEGER PRIMARY KEY)"))
    connection.execute(sa.text("CREATE INDEX ix_manifest_id ON manifest (id)"))
    for row_id in range(rows):
        connection.execute(
            sa.text("INSERT INTO manifest (id) VALUES (:id)"), {"id": row_id}
        )


def _tables(connection) -> set[str]:
    return set(sa.inspect(connection).get_table_names())


@pytest.fixture(autouse=True)
def _no_operator_approval(monkeypatch):
    monkeypatch.delenv(DRAIN_APPROVAL_ENV_VAR, raising=False)
    monkeypatch.delenv(DRAIN_EXPORT_ROW_COUNT_ENV_VAR, raising=False)


# ---------------------------------------------------------------------------
# Revision 376: the forward drop
# ---------------------------------------------------------------------------


def test_drop_migration_drops_an_empty_registry_and_nothing_else(monkeypatch) -> None:
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_registry(connection, rows=0)
        connection.execute(
            sa.text("CREATE TABLE temporal_executions (workflow_id TEXT PRIMARY KEY)")
        )
        connection.execute(
            sa.text("INSERT INTO temporal_executions VALUES ('mm:kept')")
        )
        migration = _migration(
            "376_drop_manifest_registry_4192", connection, monkeypatch
        )

        migration.upgrade()

        assert _tables(connection) == {"temporal_executions"}
        kept = connection.execute(
            sa.text("SELECT workflow_id FROM temporal_executions")
        )
        assert [row[0] for row in kept] == ["mm:kept"]


def test_drop_migration_keeps_a_populated_registry_until_export_is_bound(
    monkeypatch,
) -> None:
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        _create_registry(connection, rows=2)
        migration = _migration(
            "376_drop_manifest_registry_4192", connection, monkeypatch
        )

        with pytest.raises(RuntimeError, match="still holds 2 row") as refusal:
            migration.upgrade()
        assert "pg_dump" in str(refusal.value)
        assert (
            connection.execute(sa.text("SELECT COUNT(*) FROM manifest")).scalar() == 2
        )

        monkeypatch.setenv(DRAIN_APPROVAL_ENV_VAR, DRAIN_APPROVAL_VALUE)
        monkeypatch.setenv(DRAIN_EXPORT_ROW_COUNT_ENV_VAR, "2")
        migration.upgrade()
        assert "manifest" not in _tables(connection)


def test_drop_migration_downgrade_points_to_the_pre_upgrade_export() -> None:
    migration = importlib.import_module(f"{_VERSIONS}.376_drop_manifest_registry_4192")

    with pytest.raises(RuntimeError, match="pre-upgrade export"):
        migration.downgrade()


# ---------------------------------------------------------------------------
# Revision 381: audit for databases where the registry survived
# ---------------------------------------------------------------------------


def test_audit_migration_passes_a_dropped_registry_and_gates_a_surviving_one(
    monkeypatch,
) -> None:
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        audit = _migration("381_manifest_drain_audit_4191", connection, monkeypatch)
        audit.upgrade()

        _create_registry(connection, rows=1)
        with pytest.raises(RuntimeError, match="still holds 1 row"):
            audit.upgrade()
        assert "manifest" in _tables(connection)


# ---------------------------------------------------------------------------
# The drain gate both revisions import
# ---------------------------------------------------------------------------


def test_registry_drop_approval_allows_empty_without_approval() -> None:
    require_registry_drop_approval(manifest_row_count=0, approved=False)


def test_registry_drop_approval_refuses_populated_without_approval() -> None:
    with pytest.raises(RuntimeError, match="still holds 3 row"):
        require_registry_drop_approval(manifest_row_count=3, approved=False)


def test_registry_drop_approval_refuses_unobservable_without_approval() -> None:
    with pytest.raises(RuntimeError, match="unobservable"):
        require_registry_drop_approval(manifest_row_count=None, approved=False)


def test_registry_drop_approval_refuses_bare_approval_without_export() -> None:
    """A bare approved=True without bound export evidence must not drop."""
    with pytest.raises(RuntimeError, match="not bound to a verified export"):
        require_registry_drop_approval(manifest_row_count=3, approved=True)
    with pytest.raises(RuntimeError, match="not bound to a verified export"):
        require_registry_drop_approval(manifest_row_count=None, approved=True)


def test_registry_drop_approval_allows_populated_with_bound_export() -> None:
    require_registry_drop_approval(
        manifest_row_count=3,
        approved=True,
        export_row_count=3,
        export_verified=True,
    )
    require_registry_drop_approval(
        manifest_row_count=None,
        approved=True,
        export_row_count=3,
        export_verified=True,
    )


def test_registry_drop_approval_refuses_stale_export_count() -> None:
    with pytest.raises(RuntimeError, match="disagrees with the verified export"):
        require_registry_drop_approval(
            manifest_row_count=4,
            approved=True,
            export_row_count=3,
            export_verified=True,
        )


@pytest.mark.parametrize(
    "row_count,approved",
    [(3, False), (None, False), (3, True), (None, True)],
    ids=["populated", "unobservable", "unbound-approval", "unbound-unobservable"],
)
def test_registry_drop_refusal_names_a_shipped_preservation_path(
    row_count, approved
) -> None:
    """An unmigrated database is told what to run, never a removed tool."""
    with pytest.raises(RuntimeError) as refusal:
        require_registry_drop_approval(manifest_row_count=row_count, approved=approved)
    message = str(refusal.value)
    assert "tools/" not in message
    assert "pg_dump" in message
    assert DRAIN_APPROVAL_ENV_VAR in message


def test_drain_approval_env_parsing() -> None:
    assert DRAIN_APPROVAL_VALUE == "1"
    assert is_drain_approved({DRAIN_APPROVAL_ENV_VAR: "1"}) is True
    assert is_drain_approved({}) is False
    assert is_drain_approved({DRAIN_APPROVAL_ENV_VAR: ""}) is False
    assert is_drain_approved({DRAIN_APPROVAL_ENV_VAR: "yes"}) is False
