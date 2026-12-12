"""Index unsealed roots and the time at which a hard delete became pending."""

import sqlalchemy as sa
from alembic import op

revision = "422_artifact_lifecycle_indexes"
down_revision = "421_retire_automation_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_temporal_artifacts_pending_delete",
        "temporal_artifacts",
        [
            sa.text(
                "(CASE WHEN status = 'deleted' AND hard_deleted_at IS NULL "
                "THEN deleted_at END)"
            )
        ],
    )
    if op.get_bind().dialect.name == "postgresql":
        op.create_index(
            "ix_temporal_artifacts_unsealed_roots",
            "temporal_artifacts",
            ["artifact_id"],
            postgresql_where=sa.text(
                """
                status = 'complete' AND deleted_at IS NULL AND hard_deleted_at IS NULL
                AND dependency_closure_version IS NULL
                AND dependency_closure_sha256 IS NULL
                AND dependency_request_sha256 IS NULL
                AND (
                    content_type IN (
                        'application/vnd.moonmind.saved-work-manifest+json;version=1',
                        'application/vnd.moonmind.managed-workspace-checkpoint-manifest+json;version=1',
                        'application/vnd.moonmind.step-execution-checkpoint+json;version=1'
                    )
                    OR metadata ->> 'artifact_kind' IN (
                        'checkpoint_manifest', 'saved_work_manifest', 'step_execution_checkpoint'
                    )
                    OR metadata ->> 'producer' = 'security.assess'
                )
                """
            ),
        )
        # Get the new expression's null fraction before the first sweep.
        op.execute("ANALYZE temporal_artifacts")
    op.drop_index("ix_temporal_artifacts_deleted_at", table_name="temporal_artifacts")


def downgrade() -> None:
    op.create_index(
        "ix_temporal_artifacts_deleted_at", "temporal_artifacts", ["deleted_at"]
    )
    if op.get_bind().dialect.name == "postgresql":
        op.drop_index(
            "ix_temporal_artifacts_unsealed_roots", table_name="temporal_artifacts"
        )
    op.drop_index(
        "ix_temporal_artifacts_pending_delete", table_name="temporal_artifacts"
    )
