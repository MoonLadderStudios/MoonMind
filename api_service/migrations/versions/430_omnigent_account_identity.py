"""Persist upstream account incarnations and a singleton adoption receipt."""

import sqlalchemy as sa
from alembic import op

revision = "430_omnigent_account_identity"
down_revision = "429_github_dispatch_effects"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "omnigent_account_identities",
        sa.Column("owner_id", sa.String(64), primary_key=True),
        sa.Column("upstream_id", sa.String(255), nullable=False),
        sa.Column("upstream_created_at", sa.BigInteger(), nullable=False),
        sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removal_pending_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_omnigent_account_active_incarnation",
        "omnigent_account_identities",
        ["upstream_id", "upstream_created_at"],
        unique=True,
        postgresql_where=sa.text("retired_at IS NULL"),
        sqlite_where=sa.text("retired_at IS NULL"),
    )
    table = op.create_table(
        "omnigent_owner_adoption",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "adopter_owner_id",
            sa.String(64),
            sa.ForeignKey("omnigent_account_identities.owner_id"),
            nullable=True,
        ),
        sa.Column("adopted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_omnigent_adoption_singleton"),
    )
    op.execute(table.insert().values(id=1))


def downgrade():
    # Do not erase account-owner provenance after a real adoption.
    raise RuntimeError("Account owner identities are forward-only; restore a backup")
