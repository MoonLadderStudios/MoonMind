"""Retain one coalesced provider readiness waiting episode per schedule."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from alembic import op

revision = "428_schedule_provider_wait"
down_revision = "427_artifact_owner_marks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("recurring_workflow_definitions", sa.Column(
        "provider_readiness_wait", sa.JSON().with_variant(JSONB(astext_type=sa.Text()), "postgresql"), nullable=True,
    ))


def downgrade() -> None:
    op.drop_column("recurring_workflow_definitions", "provider_readiness_wait")
