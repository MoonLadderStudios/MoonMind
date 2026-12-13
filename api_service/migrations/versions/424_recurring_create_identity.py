"""Record the Create request identity that saved each recurring definition."""

import sqlalchemy as sa
from alembic import op

revision = "424_recurring_create_identity"
down_revision = "423_catalog_pruning"
branch_labels = None
depends_on = None

_TABLE = "recurring_workflow_definitions"
_INDEX = "uq_recurring_workflow_definitions_create_idempotency_key"


def upgrade() -> None:
    # Existing definitions keep NULL: they predate replay and stay as saved.
    op.add_column(
        _TABLE,
        sa.Column("create_idempotency_key", sa.String(length=512), nullable=True),
    )
    op.add_column(
        _TABLE,
        sa.Column("create_request_digest", sa.String(length=71), nullable=True),
    )
    op.create_index(_INDEX, _TABLE, ["create_idempotency_key"], unique=True)


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, "create_request_digest")
    op.drop_column(_TABLE, "create_idempotency_key")
