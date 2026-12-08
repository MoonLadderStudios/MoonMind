"""Upgrading adds the indexes that bound Create readiness's ledger reads.

MoonLadderStudios/MoonMind#5494: the readiness poll reads the append-only
Omnigent ledgers through these indexes, so an upgraded deployment must end
with the indexes the models declare, and a downgrade removes only them.
"""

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

MIGRATION = "api_service.migrations.versions.418_omnigent_readiness_indexes"
_LEDGER_TABLES = (
    "omnigent_oauth_host_leases",
    "omnigent_bridge_sessions",
    "omnigent_sessions",
    "omnigent_observations",
)


@pytest.fixture
def engine(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path}/migration.db")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _run(engine, step: str) -> None:
    migration = importlib.import_module(MIGRATION)
    with engine.begin() as connection, patch.object(
        migration, "op", Operations(MigrationContext.configure(connection))
    ):
        getattr(migration, step)()


def _indexes(engine) -> dict[str, dict[str, tuple[str, ...]]]:
    inspector = sa.inspect(engine)
    return {
        table: {
            index["name"]: tuple(index["column_names"])
            for index in inspector.get_indexes(table)
        }
        for table in _LEDGER_TABLES
    }


def test_migration_chains_onto_the_single_alembic_head():
    migration = importlib.import_module(MIGRATION)
    assert migration.down_revision == "417_retire_startup_cleanups"
    assert len(migration.revision) <= 32
    config = Config("api_service/migrations/alembic.ini")
    config.set_main_option("script_location", "api_service/migrations")
    script = ScriptDirectory.from_config(config)
    # Later migrations may extend the chain past this revision.
    heads = script.get_heads()
    assert len(heads) == 1
    assert migration.revision in {
        revision.revision for revision in script.walk_revisions(head=heads[0])
    }


def test_upgrade_adds_the_readiness_indexes_the_models_declare(engine):
    declared = _indexes(engine)

    _run(engine, "downgrade")
    before = _indexes(engine)
    assert {
        table: {
            name: columns
            for name, columns in declared[table].items()
            if name not in before[table]
        }
        for table in _LEDGER_TABLES
    } == {
        "omnigent_oauth_host_leases": {
            "ix_omnigent_oauth_host_lease_status": ("status",)
        },
        "omnigent_bridge_sessions": {
            "ix_omnigent_bridge_sessions_updated": ("updated_at",)
        },
        "omnigent_sessions": {
            "ix_omnigent_sessions_schema_version": ("schema_version",)
        },
        "omnigent_observations": {
            "ix_omnigent_observations_type_observed": (
                "observation_type",
                "observed_at",
            ),
            "ix_omnigent_observations_schema_version": ("schema_version",),
        },
    }

    _run(engine, "upgrade")
    assert _indexes(engine) == declared
