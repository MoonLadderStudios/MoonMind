"""Guarded retirement of the skill-set and identity-migration ledger tables."""

from __future__ import annotations

import importlib
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from api_service.db.models import Base

MIGRATION = "api_service.migrations.versions.416_retire_unused_tables"
RETIRED = {"skill_sets", "skill_set_entries", "identity_migration_runs"}


def _run(connection, direction: str) -> None:
    migration = importlib.import_module(MIGRATION)
    with patch.object(
        migration, "op", Operations(MigrationContext.configure(connection))
    ):
        getattr(migration, direction)()


def _tables(connection) -> set[str]:
    return set(sa.inspect(connection).get_table_names())


@pytest.fixture
def database(tmp_path):
    """A database at revision 415 holding the retired tables, all empty."""

    engine = sa.create_engine(f"sqlite:///{tmp_path}/migration.db")

    @sa.event.listens_for(engine, "connect")
    def _foreign_keys(connection, _record) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TABLE agent_skill_definitions (id CHAR(32) PRIMARY KEY)")
        )
        connection.execute(
            sa.text("INSERT INTO agent_skill_definitions VALUES ('skill-1')")
        )
        # Downgrade recreates every absent retired table with its 415 schema.
        _run(connection, "downgrade")
        assert RETIRED <= _tables(connection)
    yield engine
    engine.dispose()


def test_migration_chains_onto_the_single_alembic_head():
    migration = importlib.import_module(MIGRATION)
    assert migration.down_revision == "415_provider_account_usage"
    assert len(migration.revision) <= 32
    config = Config("api_service/migrations/alembic.ini")
    config.set_main_option("script_location", "api_service/migrations")
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    assert migration.revision in {
        rev.revision for rev in script.walk_revisions(head=heads[0])
    }


def test_current_models_no_longer_declare_the_retired_tables():
    assert not RETIRED & set(Base.metadata.tables)


def test_upgrade_drops_empty_tables_and_keeps_unrelated_rows(database):
    with database.begin() as connection:
        _run(connection, "upgrade")
        tables = _tables(connection)
        assert not RETIRED & tables
        assert not {f"retired_{name}" for name in RETIRED} & tables
        assert connection.execute(
            sa.text("SELECT id FROM agent_skill_definitions")
        ).scalars().all() == ["skill-1"]


def test_upgrade_keeps_populated_ledger_rows_under_a_retired_name(database):
    with database.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO identity_migration_runs "
                "(id, preflight_digest, status, result_json) "
                "VALUES ('run-1', 'sha256:abc', 'completed', '{\"rows\": 2}')"
            )
        )
        _run(connection, "upgrade")
        tables = _tables(connection)
        assert not RETIRED & tables
        assert "retired_identity_migration_runs" in tables
        assert connection.execute(
            sa.text(
                "SELECT preflight_digest, status, result_json "
                "FROM retired_identity_migration_runs"
            )
        ).all() == [("sha256:abc", "completed", '{"rows": 2}')]


def test_upgrade_refuses_to_overwrite_an_existing_retained_copy(database):
    with database.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO identity_migration_runs "
                "(id, preflight_digest, status, result_json) "
                "VALUES ('run-1', 'sha256:abc', 'completed', '{}')"
            )
        )
        connection.execute(
            sa.text("CREATE TABLE retired_identity_migration_runs (id CHAR(32))")
        )
        with pytest.raises(RuntimeError, match="retired_identity_migration_runs"):
            _run(connection, "upgrade")
        assert (
            connection.execute(
                sa.text("SELECT COUNT(*) FROM identity_migration_runs")
            ).scalar_one()
            == 1
        )


def test_upgrade_tolerates_already_absent_tables(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path}/fresh.db")
    with engine.begin() as connection:
        _run(connection, "upgrade")
        assert _tables(connection) == set()
    engine.dispose()


def test_downgrade_restores_retained_rows_and_recreates_dropped_tables(database):
    with database.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO identity_migration_runs "
                "(id, preflight_digest, status, result_json) "
                "VALUES ('run-1', 'sha256:abc', 'completed', '{}')"
            )
        )
        _run(connection, "upgrade")
        _run(connection, "downgrade")
        tables = _tables(connection)
        assert RETIRED <= tables
        assert "retired_identity_migration_runs" not in tables
        assert connection.execute(
            sa.text("SELECT preflight_digest FROM identity_migration_runs")
        ).scalars().all() == ["sha256:abc"]
        assert (
            connection.execute(sa.text("SELECT COUNT(*) FROM skill_sets")).scalar_one()
            == 0
        )
