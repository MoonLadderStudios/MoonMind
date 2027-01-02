"""Retain native GitHub dispatch effects on their recurring occurrence."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '429_github_dispatch_effects'
down_revision = '428_schedule_provider_wait'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('recurring_workflow_runs', sa.Column(
        'github_dispatch_effects', sa.JSON().with_variant(JSONB(), 'postgresql'), nullable=True,
    ))


def downgrade():
    # Dropping a retained effect would turn a known/uncertain POST into a fresh
    # attempt. Refuse the downgrade while dispatch evidence still exists.
    table = sa.table('recurring_workflow_runs', sa.column('github_dispatch_effects'))
    if op.get_bind().execute(sa.select(sa.func.count()).select_from(table).where(table.c.github_dispatch_effects.is_not(None))).scalar():
        raise RuntimeError('Retained GitHub dispatch effects prevent this downgrade')
    op.drop_column('recurring_workflow_runs', 'github_dispatch_effects')
