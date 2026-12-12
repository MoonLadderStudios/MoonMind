"""Keep the unsealed end of an Omnigent journal durable between uploads."""

import sqlalchemy as sa
from alembic import op

revision = "420_omnigent_journal_batches"
down_revision = "419_github_owner_routes"
branch_labels = None
depends_on = None

_TABLE = "omnigent_journal_batches"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column(
            "bridge_session_id",
            sa.String(255),
            sa.ForeignKey("omnigent_bridge_sessions.bridge_session_id"),
            primary_key=True,
        ),
        sa.Column("start_offset", sa.BigInteger(), primary_key=True),
        sa.Column("raw_jsonl", sa.Text(), nullable=False),
        sa.Column("normalized_jsonl", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(f"SELECT 1 FROM {_TABLE} LIMIT 1")):
        raise RuntimeError(
            "Compact live Omnigent journals before dropping their batches"
        )
    op.drop_table(_TABLE)
