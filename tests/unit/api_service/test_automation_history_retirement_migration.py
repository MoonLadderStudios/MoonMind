"""Guard the retirement of queue-era automation history."""

import importlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from api_service.db.models import Base, WorkflowRun
from moonmind.schemas import WorkflowRunModel

MIGRATION = "api_service.migrations.versions.421_retire_automation_history"
TABLES = (
    "automation_runs",
    "automation_task_states",
    "automation_artifacts",
    "automation_agent_configs",
    "codex_auth_volumes",
    "codex_worker_shards",
)


def test_fresh_metadata_has_no_automation_tables_or_shard_dependencies():
    assert set(TABLES).isdisjoint(Base.metadata.tables)
    assert not WorkflowRun.codex_queue.foreign_keys
    assert not WorkflowRun.codex_volume.foreign_keys
    assert {"codexQueue", "codexVolume"} <= set(
        WorkflowRunModel.model_json_schema()["properties"]
    )


def test_upgrade_checks_for_archive_collisions_before_renaming_any_table():
    migration = importlib.import_module(MIGRATION)
    with sa.create_engine("sqlite://").begin() as connection:
        for table in (*TABLES, "retired_codex_worker_shards"):
            connection.exec_driver_sql(f"CREATE TABLE {table} (id TEXT PRIMARY KEY)")
            connection.exec_driver_sql(f"INSERT INTO {table} VALUES ('{table}')")
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="retired_codex_worker_shards"):
                migration.upgrade()

        for table in (*TABLES, "retired_codex_worker_shards"):
            row = connection.exec_driver_sql(f"SELECT id FROM {table}").scalar_one()
            assert row == table


def test_sqlite_retry_preserves_inline_links_and_dependent_workflow_rows():
    migration = importlib.import_module(MIGRATION)
    with sa.create_engine("sqlite://").begin() as connection:
        execute = connection.exec_driver_sql
        execute("PRAGMA foreign_keys=ON")
        execute("CREATE TABLE codex_auth_volumes (name TEXT PRIMARY KEY)")
        execute(
            "CREATE TABLE workflow_runs (id INTEGER PRIMARY KEY, "
            "codex_volume TEXT REFERENCES codex_auth_volumes(name) ON DELETE SET NULL)"
        )
        execute(
            "CREATE TABLE workflow_artifacts (workflow_run_id INTEGER "
            "REFERENCES workflow_runs(id) ON DELETE CASCADE)"
        )
        execute("INSERT INTO codex_auth_volumes VALUES ('volume')")
        execute("INSERT INTO workflow_runs VALUES (1, 'volume')")
        execute("INSERT INTO workflow_artifacts VALUES (1)")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()

        assert execute("PRAGMA foreign_key_check").all() == []
        assert execute(
            "SELECT name FROM retired_codex_auth_volumes "
            "JOIN workflow_runs ON name = codex_volume "
            "JOIN workflow_artifacts ON workflow_run_id = workflow_runs.id"
        ).scalar_one() == "volume"
