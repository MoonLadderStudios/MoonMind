"""Give connections, secrets, provider profiles and schedules one owner.

Every existing row becomes the single operator's, whoever an account-era
column names: retained person ids stay where they are as provenance. Existing
connections leave the instance-wide ``system`` scope for the operator's own,
with the operator as the only admitted principal.

Forward-only: once two owners hold the same secret name, GitHub owner or
runtime default, the instance-wide indexes cannot be restored.
"""

import sqlalchemy as sa
from alembic import op

revision = "426_resource_owners"
down_revision = "425_recurring_input_copies"
branch_labels = None
depends_on = None

_OPERATOR = "00000000-0000-0000-0000-000000000000"
_OWNED_TABLES = (
    "managed_secrets",
    "secret_mutation_receipts",
    "secret_invalidation_outbox",
    "managed_agent_provider_profiles",
    "recurring_workflow_definitions",
    "repository_connection_audit_events",
)
_CONNECTIONS = "repository_connection_records"
_ROUTE_DEFAULTS = "repository_route_defaults"
_SETTINGS = "settings_overrides"


def _add_owner(table: str) -> None:
    op.add_column(
        table,
        sa.Column(
            "owner_id", sa.String(64), nullable=False, server_default=_OPERATOR
        ),
    )


def _own_connections() -> None:
    records = sa.table(
        _CONNECTIONS,
        sa.column("owner_ref", sa.String),
        sa.column("scope_type", sa.String),
        sa.column("scope_ref", sa.String),
        sa.column("allowed_principal_refs", sa.JSON),
    )
    op.execute(
        records.update().values(
            owner_ref=_OPERATOR,
            scope_type="workspace",
            scope_ref=_OPERATOR,
            allowed_principal_refs=[_OPERATOR],
        )
    )
    defaults = sa.table(
        _ROUTE_DEFAULTS,
        sa.column("scope_type", sa.String),
        sa.column("scope_ref", sa.String),
        sa.column("scope_key", sa.String),
    )
    # Every production writer has used system scope.
    op.execute(
        defaults.update()
        .where(defaults.c.scope_key == "system")
        .values(
            scope_type="workspace",
            scope_ref=_OPERATOR,
            scope_key=f"workspace:{_OPERATOR}",
        )
    )


def upgrade() -> None:
    for table in _OWNED_TABLES:
        _add_owner(table)

    op.drop_index("ix_managed_secrets_slug", table_name="managed_secrets")
    op.create_index(
        "ix_managed_secrets_slug", "managed_secrets", ["owner_id", "slug"], unique=True
    )
    # A request id identifies a mutation within its owner.
    with op.batch_alter_table("secret_mutation_receipts") as batch:
        batch.drop_constraint("secret_mutation_receipts_pkey", type_="primary")
        batch.create_primary_key(
            "secret_mutation_receipts_pkey", ["request_id", "owner_id"]
        )
    with op.batch_alter_table("repository_connection_audit_events") as batch:
        batch.drop_constraint("uq_repo_audit_request_action", type_="unique")
        batch.create_unique_constraint(
            "uq_repo_audit_request_action", ["owner_id", "request_id", "action"]
        )
    op.drop_index(
        "ux_provider_profiles_runtime_default",
        table_name="managed_agent_provider_profiles",
    )
    op.create_index(
        "ux_provider_profiles_runtime_default",
        "managed_agent_provider_profiles",
        ["owner_id", "runtime_id"],
        unique=True,
        sqlite_where=sa.text("is_default = 1"),
        postgresql_where=sa.text("is_default = true"),
    )

    # A create key replays a request of the owner who sent it.
    op.drop_index(
        "uq_recurring_workflow_definitions_create_idempotency_key",
        table_name="recurring_workflow_definitions",
    )
    op.create_index(
        "uq_recurring_workflow_definitions_create_idempotency_key",
        "recurring_workflow_definitions",
        ["owner_id", "create_idempotency_key"],
        unique=True,
    )

    op.drop_index("uq_repository_connections_github_owner", table_name=_CONNECTIONS)
    _own_connections()
    op.create_index(
        "uq_repository_connections_github_owner",
        _CONNECTIONS,
        ["owner_ref", "endpoint_normalized", "github_owner"],
        unique=True,
    )

    with op.batch_alter_table(_SETTINGS) as batch:
        batch.drop_constraint("ck_settings_overrides_scope", type_="check")
        batch.create_check_constraint(
            "ck_settings_overrides_scope", "scope in ('user', 'workspace', 'owner')"
        )
        batch.create_check_constraint(
            "ck_settings_overrides_owner_subject",
            "scope <> 'owner' OR user_id IS NOT NULL",
        )
    op.create_index(
        "uq_settings_overrides_owner_key",
        _SETTINGS,
        ["user_id", "key"],
        unique=True,
        postgresql_where=sa.text("scope = 'owner'"),
        sqlite_where=sa.text("scope = 'owner'"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "426_resource_owners is forward-only: per-owner rows have no "
        "instance-wide representation. Restore a backup to go back."
    )
