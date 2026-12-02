"""Retire the skill-set and identity-migration ledger tables.

Nothing reads or writes ``skill_sets``, ``skill_set_entries`` or
``identity_migration_runs`` any more. Skill sets only ever had a test-only
writer; ``identity_migration_runs`` was written by the operator identity
migration, which was removed with account retirement, so a deployment that ran
it can still hold its ledger rows.

An absent or empty table is dropped. A table that still holds rows is renamed
to ``retired_<name>`` instead, so the default upgrade succeeds without deleting
the only copy of those records; export and drop it when it is no longer
needed. Downgrade restores the original name of a retained table and recreates
an empty schema for a dropped one.
"""

import logging

import sqlalchemy as sa
from alembic import op

revision = "416_retire_unused_tables"
down_revision = "415_provider_account_usage"
branch_labels = None
depends_on = None

# Children before parents: skill_set_entries references skill_sets.
_TABLES = ("skill_set_entries", "skill_sets", "identity_migration_runs")

logger = logging.getLogger("alembic.runtime.migration")


def upgrade():
    bind = op.get_bind()
    for table in _TABLES:
        present = set(sa.inspect(bind).get_table_names())
        if table not in present:
            continue
        rows = bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table}"')).scalar_one()
        if not rows:
            op.drop_table(table)
            continue
        retained = f"retired_{table}"
        if retained in present:
            raise RuntimeError(
                f"Cannot retire {table}: it holds {rows} row(s) and {retained} "
                "already exists. Export and drop one of them, then upgrade again."
            )
        op.rename_table(table, retained)
        logger.warning(
            "Kept %d row(s) of retired table %s as %s; export and drop it when "
            "no longer needed.",
            rows,
            table,
            retained,
        )


def downgrade():
    present = set(sa.inspect(op.get_bind()).get_table_names())
    for table in reversed(_TABLES):
        if f"retired_{table}" in present:
            op.rename_table(f"retired_{table}", table)
        elif table not in present:
            _create_empty(table)


def _timestamp(name):
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    )


def _create_empty(table):
    if table == "identity_migration_runs":
        op.create_table(
            table,
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("preflight_digest", sa.String(length=128), nullable=False),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="in_progress",
            ),
            sa.Column(
                "result_json",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            ),
            _timestamp("created_at"),
            _timestamp("updated_at"),
            sa.UniqueConstraint(
                "preflight_digest", name="uq_identity_migration_runs_digest"
            ),
        )
    elif table == "skill_sets":
        op.create_table(
            table,
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column("slug", sa.String(length=255), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            _timestamp("created_at"),
            _timestamp("updated_at"),
        )
        op.create_index("ix_skill_sets_slug", table, ["slug"], unique=True)
    else:
        op.create_table(
            table,
            sa.Column("id", sa.Uuid(), primary_key=True),
            sa.Column(
                "skill_set_id",
                sa.Uuid(),
                sa.ForeignKey("skill_sets.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "skill_id",
                sa.Uuid(),
                sa.ForeignKey("agent_skill_definitions.id", ondelete="CASCADE"),
                nullable=False,
            ),
            _timestamp("created_at"),
            sa.UniqueConstraint("skill_set_id", "skill_id", name="uq_skill_set_entry"),
        )
        op.create_index("ix_skill_set_entries_set", table, ["skill_set_id"])
