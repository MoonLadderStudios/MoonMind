"""Keep a database copy of each schedule's saved inputs."""

import sqlalchemy as sa
from alembic import op

revision = "425_recurring_input_copies"
down_revision = "424_recurring_create_identity"
branch_labels = None
depends_on = None

_TABLE = "recurring_workflow_input_copies"


def upgrade() -> None:
    # Starts empty: each schedule's copies are taken from artifact storage on
    # the next schedule refresh, for inputs storage still holds.
    op.create_table(
        _TABLE,
        sa.Column("definition_id", sa.Uuid(), nullable=False),
        sa.Column("artifact_id", sa.String(length=64), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(
            ["definition_id"],
            ["recurring_workflow_definitions.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("definition_id", "artifact_id"),
    )


def downgrade() -> None:
    op.drop_table(_TABLE)
