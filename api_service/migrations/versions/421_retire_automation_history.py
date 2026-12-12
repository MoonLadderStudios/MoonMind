"""Retire queue-era automation history without copying or deleting rows.

Rename the entire group, including empty tables, so internal foreign keys,
native types and indexes survive and downgrade can restore the exact schema.
Keep the queue and volume labels on workflow_runs as historical values.
"""

import sqlalchemy as sa
from alembic import op

revision = "421_retire_automation_history"
down_revision = "420_omnigent_journal_batches"
branch_labels = None
depends_on = None

_TABLES = (
    "automation_runs",
    "automation_task_states",
    "automation_artifacts",
    "automation_agent_configs",
    "codex_auth_volumes",
    "codex_worker_shards",
)
_WORKFLOW_LINKS = (
    ("codex_queue", "codex_worker_shards", "queue_name"),
    ("codex_volume", "codex_auth_volumes", "name"),
)


def _existing_tables() -> set[str]:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    for name in _TABLES:
        if name in tables and f"retired_{name}" in tables:
            raise RuntimeError(
                f"Both {name} and retired_{name} exist. Preserve and reconcile "
                "both copies before retrying the migration."
            )
    return tables


def upgrade() -> None:
    tables = _existing_tables()
    bind = op.get_bind()
    # SQLite follows table renames automatically. Rebuilding workflow_runs
    # there to drop inline keys could cascade deletes to its children.
    if "workflow_runs" in tables and bind.dialect.supports_alter:
        for key in sa.inspect(bind).get_foreign_keys("workflow_runs"):
            for column, table, target in _WORKFLOW_LINKS:
                if (
                    key["constrained_columns"] == [column]
                    and key["referred_table"] == table
                    and key["referred_columns"] == [target]
                ):
                    op.drop_constraint(key["name"], "workflow_runs", type_="foreignkey")

    for name in _TABLES:
        if name in tables:
            op.rename_table(name, f"retired_{name}")


def downgrade() -> None:
    tables = _existing_tables()
    for name in _TABLES:
        if f"retired_{name}" in tables:
            op.rename_table(f"retired_{name}", name)

    if "workflow_runs" in tables and op.get_bind().dialect.supports_alter:
        for column, table, target in _WORKFLOW_LINKS:
            if f"retired_{table}" in tables:
                op.create_foreign_key(
                    None,
                    "workflow_runs",
                    table,
                    [column],
                    [target],
                    ondelete="SET NULL",
                )
