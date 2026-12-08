"""Index the Omnigent ledger reads behind Create readiness.

MoonLadderStudios/MoonMind#5494. Workflow Create polls
``GET /api/omnigent/codex-catalog-readiness`` every two seconds while it shows
a recoverable gate reason. These indexes turn its reads of the append-only
Omnigent ledgers into seeks bounded by live state: live host leases, the newest
bridge sessions, the newest observation of each type, and the newest persisted
schema version. Only indexes change; no rows are read, rewritten or removed.

Revision ID: 418_omnigent_readiness_indexes
Revises: 417_retire_startup_cleanups
"""

from alembic import op

revision = "418_omnigent_readiness_indexes"
down_revision = "417_retire_startup_cleanups"
branch_labels = None
depends_on = None

_INDEXES = (
    ("ix_omnigent_oauth_host_lease_status", "omnigent_oauth_host_leases", ["status"]),
    ("ix_omnigent_bridge_sessions_updated", "omnigent_bridge_sessions", ["updated_at"]),
    ("ix_omnigent_sessions_schema_version", "omnigent_sessions", ["schema_version"]),
    (
        "ix_omnigent_observations_type_observed",
        "omnigent_observations",
        ["observation_type", "observed_at"],
    ),
    (
        "ix_omnigent_observations_schema_version",
        "omnigent_observations",
        ["schema_version"],
    ),
)


def upgrade() -> None:
    for name, table, columns in _INDEXES:
        op.create_index(name, table, columns)


def downgrade() -> None:
    for name, table, _columns in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
