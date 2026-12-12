"""Exercise the automation history upgrade with the deployed PostgreSQL schema."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from tests.unit.api_service.test_automation_history_retirement_migration import TABLES

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci]


def _seed(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            """
            INSERT INTO automation_runs
                (id, repository, base_branch, status, requested_spec_input)
            VALUES (:run, 'owner/repo', 'main', 'no_commit', 'saved input');

            INSERT INTO automation_task_states
                (id, run_id, phase, status, attempt, metadata)
            VALUES (:task, :run, 'moonspec_plan', 'completed', 2, '{"key": "value"}');

            INSERT INTO automation_artifacts
                (id, run_id, task_state_id, name, artifact_type,
                 storage_path, expires_at)
            VALUES (:artifact, :run, :task, 'output', 'stdout_log', '/logs/out', now());

            INSERT INTO automation_agent_configs
                (id, run_id, agent_backend, agent_version)
            VALUES (:config, :run, 'codex', '1');

            INSERT INTO codex_auth_volumes (name, worker_affinity, status)
            VALUES ('volume', 'worker', 'ready');

            INSERT INTO codex_worker_shards
                (queue_name, volume_name, status, hash_modulo)
            VALUES ('queue', 'volume', 'active', 3);

            INSERT INTO workflow_runs
                (id, feature_key, status, phase, codex_queue, codex_volume)
            VALUES (:workflow, 'feature', 'succeeded', 'complete', 'queue', 'volume');
            """
        ),
        {
            "run": uuid4(),
            "task": uuid4(),
            "artifact": uuid4(),
            "config": uuid4(),
            "workflow": uuid4(),
        },
    )


def _snapshot(connection: sa.Connection, prefix: str = "") -> dict[str, sa.Row]:
    # A stable tableoid rules out dropping and re-creating the original table.
    return {
        name: connection.exec_driver_sql(
            f"SELECT tableoid, * FROM {prefix}{name}"
        ).one()
        for name in TABLES
    }


def test_retirement_keeps_all_rows_and_workflow_values(
    control_plane_postgres_url, monkeypatch
):
    url = sa.make_url(control_plane_postgres_url).set(drivername="postgresql+psycopg2")
    monkeypatch.setenv("POSTGRES_HOST", str(url.host))
    monkeypatch.setenv("POSTGRES_PORT", str(url.port))
    monkeypatch.setenv("POSTGRES_USER", str(url.username))
    monkeypatch.setenv("POSTGRES_PASSWORD", url.password or "")
    monkeypatch.setenv("POSTGRES_DB", str(url.database))
    config = Config()
    config.set_main_option("script_location", "api_service/migrations")
    previous = "420_omnigent_journal_batches"
    command.upgrade(config, previous)
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            _seed(connection)
            before = _snapshot(connection)
            workflow = connection.exec_driver_sql("SELECT * FROM workflow_runs").one()

        command.upgrade(config, "421_retire_automation_history")
        with engine.connect() as connection:
            inspector = sa.inspect(connection)
            assert set(TABLES).isdisjoint(inspector.get_table_names())
            assert _snapshot(connection, "retired_") == before
            current = connection.exec_driver_sql("SELECT * FROM workflow_runs").one()
            assert current == workflow
            assert not any(
                key["constrained_columns"] in (["codex_queue"], ["codex_volume"])
                for key in inspector.get_foreign_keys("workflow_runs")
            )

        command.downgrade(config, previous)
        with engine.connect() as connection:
            assert _snapshot(connection) == before
            assert {"codex_worker_shards", "codex_auth_volumes"} <= {
                key["referred_table"]
                for key in sa.inspect(connection).get_foreign_keys("workflow_runs")
            }
    finally:
        engine.dispose()
