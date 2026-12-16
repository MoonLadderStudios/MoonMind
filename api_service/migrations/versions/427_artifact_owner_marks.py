"""Tell a current owner's artifacts from an account-era person's.

Both name their creator by UUID, and admission waits for the guarded conversion
while an account-era person's work is unconverted. Existing rows stay unmarked,
so retained and restored work keeps waiting for it. The recovery index leaves
marked rows out, which keeps the check on every request from walking them.
"""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "427_artifact_owner_marks"
down_revision = "426_resource_owners"
branch_labels = None
depends_on = None

_TABLE = "temporal_artifacts"
_INDEX = "ix_temporal_artifacts_recovery_owner"


def _replace_index(postgresql_where: str, sqlite_where: str) -> None:
    # Revision 401 froze the owner classification, which does not change here.
    frozen = import_module(
        "api_service.migrations.versions.401_artifact_recovery_lookup_indexes"
    )
    op.drop_index(_INDEX, table_name=_TABLE)
    op.create_index(
        _INDEX,
        _TABLE,
        [frozen._recovery_owner_class()],
        postgresql_where=sa.text(postgresql_where),
        sqlite_where=sa.text(sqlite_where),
    )


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "created_by_owner",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    _replace_index(
        "operator_recovery_granted IS NOT TRUE AND created_by_owner IS NOT TRUE",
        "operator_recovery_granted IS NOT 1 AND created_by_owner IS NOT 1",
    )


def downgrade() -> None:
    _replace_index(
        "operator_recovery_granted IS NOT TRUE", "operator_recovery_granted IS NOT 1"
    )
    op.drop_column(_TABLE, "created_by_owner")
