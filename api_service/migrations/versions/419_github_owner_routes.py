"""Associate a GitHub token connection with a repository owner."""

import sqlalchemy as sa
from alembic import op

revision = "419_github_owner_routes"
down_revision = "418_omnigent_readiness_indexes"
branch_labels = None
depends_on = None

_TABLE = "repository_connection_records"
_INDEX = "uq_repository_connections_github_owner"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("github_owner", sa.String(39), nullable=True))
    op.create_index(_INDEX, _TABLE, ["endpoint_normalized", "github_owner"], unique=True)


def downgrade() -> None:
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, "github_owner")
