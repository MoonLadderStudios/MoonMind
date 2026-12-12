"""Seek through retained observations and index their immutable JSON owners."""

import sqlalchemy as sa
from alembic import op

revision = "423_catalog_pruning"
down_revision = "422_artifact_lifecycle_indexes"
branch_labels = None
depends_on = None

_SNAPSHOTS = "omnigent_harness_catalog_snapshots"
_PLANS = "omnigent_execution_plans"
_PROFILES = "omnigent_agent_profile_versions"
_TRUST = "omnigent_harness_trust_records"
_ORDER = "ix_omnigent_catalog_endpoint_observed"
_PINS = (
    ("ix_omnigent_trust_catalog", _TRUST, "catalog_ref"),
    (
        "ix_omnigent_plan_catalog",
        _PLANS,
        "(CAST(payload_json ->> 'harnessCatalogRef' AS TEXT))",
    ),
    (
        "ix_omnigent_profile_catalog",
        _PROFILES,
        "(CAST(document ->> 'catalogRef' AS TEXT))",
    ),
    (
        "ix_omnigent_profile_harness_catalog",
        _PROFILES,
        "(CAST(document -> 'harness' ->> 'catalogRef' AS TEXT))",
    ),
    (
        "ix_omnigent_profile_legacy_catalog",
        _PROFILES,
        "(CAST(document ->> 'harnessCatalogRef' AS TEXT))",
    ),
)


def upgrade() -> None:
    op.create_table(
        "omnigent_catalog_prune_cursors",
        sa.Column("endpoint_ref", sa.String(128), primary_key=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("catalog_ref", sa.String(255), nullable=False),
    )
    op.drop_index(_ORDER, table_name=_SNAPSHOTS)
    op.create_index(_ORDER, _SNAPSHOTS, ["endpoint_ref", "observed_at", "catalog_ref"])
    for name, table, expression in _PINS:
        op.create_index(name, table, [sa.text(expression)])

    if op.get_bind().dialect.name == "postgresql":
        # JSON pins need the same row lock as the trust foreign key. Cover all
        # writers, including in-flight clients during an upgrade, without a
        # rewrite of the plan table or a second, caller-maintained reference.
        op.execute("""
            CREATE FUNCTION omnigent_lock_catalog_pin() RETURNS trigger
            LANGUAGE plpgsql AS $$
            DECLARE
                refs text[];
                ref text;
            BEGIN
                IF TG_TABLE_NAME = 'omnigent_execution_plans' THEN
                    refs := ARRAY[NEW.payload_json ->> 'harnessCatalogRef'];
                ELSE
                    refs := ARRAY[NEW.document ->> 'catalogRef',
                                  NEW.document -> 'harness' ->> 'catalogRef',
                                  NEW.document ->> 'harnessCatalogRef'];
                END IF;
                FOREACH ref IN ARRAY refs LOOP
                    IF ref IS NULL OR ref = '' THEN CONTINUE; END IF;
                    PERFORM 1 FROM omnigent_harness_catalog_snapshots
                        WHERE catalog_ref = ref FOR KEY SHARE;
                    IF NOT FOUND THEN
                        RAISE foreign_key_violation USING MESSAGE =
                            'Missing Omnigent harness catalog ' || ref;
                    END IF;
                END LOOP;
                RETURN NEW;
            END $$""")
        for table, column in ((_PLANS, "payload_json"), (_PROFILES, "document")):
            op.execute(
                f"CREATE TRIGGER lock_catalog_pin BEFORE INSERT OR UPDATE OF {column} "
                f"ON {table} FOR EACH ROW EXECUTE FUNCTION omnigent_lock_catalog_pin()"
            )
            op.execute(f"ANALYZE {table}")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for table in (_PLANS, _PROFILES):
            op.execute(f"DROP TRIGGER lock_catalog_pin ON {table}")
        op.execute("DROP FUNCTION omnigent_lock_catalog_pin()")
    for name, table, _ in _PINS:
        op.drop_index(name, table_name=table)
    op.drop_index(_ORDER, table_name=_SNAPSHOTS)
    op.create_index(_ORDER, _SNAPSHOTS, ["endpoint_ref", "observed_at"])
    op.drop_table("omnigent_catalog_prune_cursors")
