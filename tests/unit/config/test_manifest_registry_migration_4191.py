"""Manifest registry drain gate and registry-removal guards (#4191).

Covers the execution-time drop refusal that Alembic revisions
``376_drop_manifest_registry_4192`` and ``381_manifest_drain_audit_4191``
import, migration ancestry and self-contained imports, shared enum/type
decoding and historical reads for both entry contracts, and artifact
retention authority independent of the registry.

Hermetic boundary: these tests run against SQLite/helper logic and the
stdlib gate module. Real supported PostgreSQL migration coverage stays
deployment-owned and is explicitly distinguished here (see
``test_postgres_coverage_is_deployment_owned_not_sqlite``); required CI runs
this suite via the existing impact selector.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from moonmind.gates.manifest_registry_migration_4191 import (
    DRAIN_APPROVAL_ENV_VAR,
    DRAIN_APPROVAL_VALUE,
    DROP_REVISION,
    is_drain_approved,
    require_registry_drop_approval,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DROP_MIGRATION = (
    REPO_ROOT / "api_service/migrations/versions/376_drop_manifest_registry_4192.py"
)
INITIAL_MIGRATION = (
    REPO_ROOT
    / "api_service/migrations/versions/0b8e4befb8e5_initial_clean_migration.py"
)


# ---------------------------------------------------------------------------
# Forward migration ancestry and self-contained imports.
# ---------------------------------------------------------------------------


def test_drop_migration_ancestry_is_intact() -> None:
    follow_up = (
        REPO_ROOT
        / "api_service/migrations/versions/377_repository_connections_4005.py"
    )
    assert follow_up.exists()
    child_text = follow_up.read_text(encoding="utf-8")
    assert DROP_REVISION in child_text or "376_drop_manifest_registry" in child_text


def test_fresh_migration_avoids_removed_runtime_imports() -> None:
    versions = REPO_ROOT / "api_service/migrations/versions"
    offenders: list[str] = []
    for path in sorted(versions.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for forbidden in (
            "api_service.services.manifests_service",
            "api_service.services.manifest_sync_service",
            "from moonmind.manifest import",
            "from moonmind.manifest.",
        ):
            if forbidden in text:
                offenders.append(f"{path.name}: {forbidden}")
    assert offenders == []


# ---------------------------------------------------------------------------
# REQ-5, ACC-3, ACC-4: shared decoding, both entry contracts, lineage.
# ---------------------------------------------------------------------------


def test_historical_enum_member_still_decodes() -> None:
    from api_service.db.models import TemporalWorkflowType

    assert TemporalWorkflowType("MoonMind.ManifestIngest").name == "MANIFEST_INGEST"
    assert TemporalWorkflowType.MANIFEST_INGEST.value == "MoonMind.ManifestIngest"


def test_shared_manifest_ref_columns_survive_registry_removal() -> None:
    from api_service.db import models

    assert "manifest_ref" in dir(models.TemporalExecutionCanonicalRecord)
    assert "manifest_ref" in dir(models.TemporalExecutionRecord)
    assert not hasattr(models, "ManifestRecord")


def test_both_historical_entry_contracts_stay_supported() -> None:
    from api_service.db.models import TemporalWorkflowType
    from moonmind.workflows.temporal.service import WORKFLOW_ENTRY_BY_TYPE

    assert WORKFLOW_ENTRY_BY_TYPE[TemporalWorkflowType.MANIFEST_INGEST] == "manifest"


def test_lineage_fallback_survives_registry_removal() -> None:
    router_text = (
        REPO_ROOT / "api_service/api/routers/executions.py"
    ).read_text(encoding="utf-8")
    assert "manifest_ref" in router_text


# ---------------------------------------------------------------------------
# REQ-7, ACC-6: retention/GC authority independent of the registry.
# ---------------------------------------------------------------------------


def test_registry_drop_cascades_into_no_shared_evidence() -> None:
    drop_text = DROP_MIGRATION.read_text(encoding="utf-8")
    ddl_statements = [
        line.strip()
        for line in drop_text.splitlines()
        if line.strip().startswith("op.")
    ]
    assert ddl_statements, "drop migration must contain DDL operations"
    for statement in ddl_statements:
        assert '"manifest"' in statement or "'manifest'" in statement, statement
    for protected in (
        "temporal_executions",
        "temporal_execution_sources",
        "saved_work",
        "workspace",
        "profile",
    ):
        assert protected not in "\n".join(ddl_statements).lower(), protected


# ---------------------------------------------------------------------------
# PostgreSQL coverage ownership and CI selection.
# ---------------------------------------------------------------------------


def test_postgres_coverage_is_deployment_owned_not_sqlite() -> None:
    """Hermetic SQLite/helper tests do not certify the production upgrade.

    The logic in this module (drain refusal, chain ancestry)
    runs in required CI; the real supported PostgreSQL migration — fresh
    ``alembic upgrade head`` plus populated old-database upgrade with
    authorized generic historical reads — is deployment-owned evidence for
    #4189 and the integration gate, and must not be reported as qualified
    by this module.
    """
    assert "postgresql" in INITIAL_MIGRATION.read_text(encoding="utf-8").lower()


def test_required_ci_collects_this_migration_suite() -> None:
    from tools.select_test_suites import select_suites

    selection = select_suites(
        ["tests/unit/config/test_manifest_registry_migration_4191.py"]
    )
    assert selection.unit_fast is True


# ---------------------------------------------------------------------------
# REQ-6, ACC-5: migration-execution wiring (no `alembic upgrade` bypass).
# ---------------------------------------------------------------------------


def test_drop_migration_enforces_drain_gate_at_execution() -> None:
    """Pin the operator enforcement point: upgrade() must consult the gate.

    Fails when the wiring is absent (plain unconditional DDL). The migration
    counts live ``manifest`` rows at execution time, requires explicit
    operator approval for populated/unreadable tables, and still drops the
    registry plus fails closed on downgrade.
    """
    drop_text = DROP_MIGRATION.read_text(encoding="utf-8")
    assert "require_registry_drop_approval" in drop_text
    assert "is_drain_approved" in drop_text
    assert "SELECT COUNT(*) FROM manifest" in drop_text
    assert DRAIN_APPROVAL_ENV_VAR in drop_text
    assert "read_drain_export_row_count" in drop_text
    assert "MOONMIND_MANIFEST_REGISTRY_EXPORT_ROW_COUNT" in drop_text
    assert "pg_advisory_xact_lock" in drop_text
    assert "manifest_registry_migration_4191" in drop_text
    # DDL + closed downgrade still present (no silent rewrite of outcomes).
    assert 'op.drop_table("manifest")' in drop_text or (
        "op.drop_table('manifest')" in drop_text
    )
    assert "raise RuntimeError" in drop_text


def test_registry_drop_approval_allows_empty_without_approval() -> None:
    require_registry_drop_approval(manifest_row_count=0, approved=False)


def test_registry_drop_approval_refuses_populated_without_approval() -> None:
    with pytest.raises(RuntimeError, match="still holds 3 row"):
        require_registry_drop_approval(manifest_row_count=3, approved=False)


def test_registry_drop_approval_refuses_unobservable_without_approval() -> None:
    with pytest.raises(RuntimeError, match="unobservable"):
        require_registry_drop_approval(manifest_row_count=None, approved=False)


def test_registry_drop_approval_refuses_bare_approval_without_export() -> None:
    """A bare approved=True without bound export evidence must not drop."""
    with pytest.raises(RuntimeError, match="not bound to a verified export"):
        require_registry_drop_approval(manifest_row_count=3, approved=True)
    with pytest.raises(RuntimeError, match="not bound to a verified export"):
        require_registry_drop_approval(manifest_row_count=None, approved=True)


def test_registry_drop_approval_allows_populated_with_bound_export() -> None:
    require_registry_drop_approval(
        manifest_row_count=3,
        approved=True,
        export_row_count=3,
        export_verified=True,
    )
    require_registry_drop_approval(
        manifest_row_count=None,
        approved=True,
        export_row_count=3,
        export_verified=True,
    )


def test_registry_drop_approval_refuses_stale_export_count() -> None:
    with pytest.raises(RuntimeError, match="disagrees with the verified export"):
        require_registry_drop_approval(
            manifest_row_count=4,
            approved=True,
            export_row_count=3,
            export_verified=True,
        )


@pytest.mark.parametrize(
    "row_count,approved",
    [(3, False), (None, False), (3, True), (None, True)],
    ids=["populated", "unobservable", "unbound-approval", "unbound-unobservable"],
)
def test_registry_drop_refusal_names_a_shipped_preservation_path(
    row_count, approved
) -> None:
    """An unmigrated database is told what to run, never a removed tool."""
    with pytest.raises(RuntimeError) as refusal:
        require_registry_drop_approval(manifest_row_count=row_count, approved=approved)
    message = str(refusal.value)
    assert "tools/" not in message
    assert "pg_dump" in message
    assert DRAIN_APPROVAL_ENV_VAR in message


def test_drain_approval_env_parsing() -> None:
    assert DRAIN_APPROVAL_VALUE == "1"
    assert is_drain_approved({DRAIN_APPROVAL_ENV_VAR: "1"}) is True
    assert is_drain_approved({}) is False
    assert is_drain_approved({DRAIN_APPROVAL_ENV_VAR: ""}) is False
    assert is_drain_approved({DRAIN_APPROVAL_ENV_VAR: "yes"}) is False


# ---------------------------------------------------------------------------
# REQ-7, ACC-6: retention/authorization matrix after registry removal.
# ---------------------------------------------------------------------------


def _retention_artifact(**overrides):  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    from api_service.db.models import (
        TemporalArtifactRedactionLevel,
        TemporalArtifactStatus,
    )

    base = {
        "artifact_id": "art_matrix_1",
        "created_by_principal": "owner-1",
        "redaction_level": TemporalArtifactRedactionLevel.NONE,
        "metadata_json": {},
        "status": TemporalArtifactStatus.COMPLETE,
        "expires_at": None,
        "deleted_at": None,
        "hard_deleted_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_retention_availability_matrix_stays_truthful() -> None:
    from datetime import UTC, datetime, timedelta

    from api_service.db.models import TemporalArtifactRedactionLevel
    from moonmind.workflows.temporal.artifacts import TemporalArtifactService

    now = datetime.now(UTC)
    # Clean evidence is the only available outcome.
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(), now=now
        )
        == "available"
    )
    # Missing bytes, digest mismatch, quarantine, expiry, deletion each win
    # over a bare COMPLETE row in that precedence order.
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(), bytes_missing=True, now=now
        )
        == "incomplete"
    )
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(), digest_mismatch=True, now=now
        )
        == "corrupt"
    )
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(expires_at=now - timedelta(seconds=1)), now=now
        )
        == "expired"
    )
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(deleted_at=now), now=now
        )
        == "deleted"
    )
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(
                metadata_json={"quarantine": "true"},
                redaction_level=TemporalArtifactRedactionLevel.RESTRICTED,
            ),
            now=now,
        )
        == "quarantined"
    )
    # A real expired timestamp (not just the flag) is expired, and a
    # never-verified row is not reported as available.
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(expires_at=now - timedelta(seconds=1)), now=now
        )
        == "expired"
    )
    assert (
        TemporalArtifactService.saved_work_availability_of(
            _retention_artifact(), never_verified_complete=True, now=now
        )
        == "locally_retained_but_unsaved"
    )


@pytest.mark.asyncio
async def test_retention_raw_authorization_matrix(tmp_path) -> None:
    from api_service.db.models import TemporalArtifactRedactionLevel
    from moonmind.workflows.temporal.artifacts import (
        ArtifactAccessContext,
        LocalTemporalArtifactStore,
        TemporalArtifactAuthorizationError,
        TemporalArtifactRepository,
        TemporalArtifactService,
    )
    from tests.unit.workflows.temporal.test_artifacts import temporal_db

    service = TemporalArtifactService.__new__(TemporalArtifactService)
    open_artifact = _retention_artifact(
        redaction_level=TemporalArtifactRedactionLevel.NONE
    )
    assert (
        service._raw_access_allowed(
            open_artifact, access=ArtifactAccessContext.for_service("anyone")
        )
        is True
    )
    restricted = _retention_artifact(
        redaction_level=TemporalArtifactRedactionLevel.RESTRICTED
    )
    owner_access = ArtifactAccessContext.for_service("owner-1")
    # Owner reads restricted bytes; wrong-owner and bare service readers do not.
    assert service._raw_access_allowed(restricted, access=owner_access) is True
    assert (
        service._raw_access_allowed(
            restricted, access=ArtifactAccessContext.for_service("owner-2")
        )
        is False
    )
    assert (
        service._raw_access_allowed(
            restricted, access=ArtifactAccessContext.for_service("service:gc")
        )
        is False
    )
    # Trusted input admission persists exact raw rights for the destination.
    # A reader's owner label alone cannot stand in for that delegation.
    async with temporal_db(tmp_path) as sessions:
        async with sessions() as session:
            artifacts = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "raw-grant"),
            )
            artifact, _ = await artifacts.create(
                principal="owner-1",
                redaction_level=TemporalArtifactRedactionLevel.RESTRICTED,
            )
            await artifacts.write_complete(
                artifact_id=artifact.artifact_id,
                principal="owner-1",
                payload=b"retained raw",
            )
            await artifacts.delegate_read_access(
                artifact_ids=[artifact.artifact_id],
                workflow_id="retained-consumer",
                access=owner_access,
            )
            _artifact, payload = await artifacts.read(
                artifact_id=artifact.artifact_id,
                access=ArtifactAccessContext.for_execution(
                    "retained-consumer", principal="service:gc"
                ),
            )
            assert payload == b"retained raw"
            with pytest.raises(TemporalArtifactAuthorizationError):
                await artifacts.read(
                    artifact_id=artifact.artifact_id,
                    access=ArtifactAccessContext.for_execution(
                        "unrelated-consumer", principal="service:gc"
                    ),
                )
    # Quarantine denies even the owner: a data-safety state, not auth.
    quarantined = _retention_artifact(
        redaction_level=TemporalArtifactRedactionLevel.RESTRICTED,
        metadata_json={"quarantine": "true"},
    )
    assert service._raw_access_allowed(quarantined, access=owner_access) is False


def test_registry_removal_owns_no_saved_work_evidence() -> None:
    """Deleting a registry entry cannot cascade into shared evidence.

    The drop DDL touches only the ``manifest`` table (pinned above), and the
    retention lifecycle owner keeps sole saved-work copies addressable by
    artifact id — never by registry row — so registry deletion leaves the
    artifact lifecycle tables and their authority untouched.
    """
    from moonmind.schemas import saved_work_retention as retention

    drop_text = DROP_MIGRATION.read_text(encoding="utf-8")
    assert "temporal_artifact" not in drop_text.lower()
    assert "saved_work" not in drop_text.lower()
    # The lifecycle contract still distinguishes the sole-copy states the
    # registry must never overwrite: corrupt/expired/deleted stay terminal.
    assert retention.describe_artifact_availability(
        status="complete", digest_mismatch=True
    ) == "corrupt"
    assert retention.describe_artifact_availability(
        status="complete", expires_at_expired=True
    ) == "expired"
    assert retention.describe_artifact_availability(
        status="complete", deletion_started=True
    ) == "deleted"


# ---------------------------------------------------------------------------
# Forward cutover for databases that already dropped the registry.
# ---------------------------------------------------------------------------


def test_forward_audit_migration_covers_applied_drops() -> None:
    audit = (
        REPO_ROOT
        / "api_service/migrations/versions/381_manifest_drain_audit_4191.py"
    )
    assert audit.exists()
    text = audit.read_text(encoding="utf-8")
    assert "380_account_lifecycle_4122" in text
    assert "require_registry_drop_approval" in text
    assert "already dropped" in text or "already applied" in text
