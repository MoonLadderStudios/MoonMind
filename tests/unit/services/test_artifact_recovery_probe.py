"""Admission probes stay indexed while observing new recovery work immediately."""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Column, MetaData, Table, Uuid, event, insert, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api_service.db import models
from api_service.db.models import TemporalArtifact, TemporalArtifactDeletionIntent
from api_service.services import single_user_conversion as conversion
from moonmind.workflows.temporal.artifacts import TemporalArtifactRepository

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def artifact_database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/artifacts.db")
    async with engine.begin() as connection:
        await connection.run_sync(TemporalArtifact.__table__.create)
        await connection.run_sync(TemporalArtifactDeletionIntent.__table__.create)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.mark.parametrize("auth_provider", ["disabled", "oidc"])
async def test_negative_admission_probe_does_not_walk_artifact_history(
    artifact_database, monkeypatch, auth_provider
):
    monkeypatch.setenv("AUTH_PROVIDER", auth_provider)
    monkeypatch.delenv("DEFAULT_USER_ID", raising=False)
    captured = []

    def capture(_connection, _cursor, statement, parameters, *_args):
        if statement.startswith("SELECT temporal_artifacts.artifact_id"):
            captured.append((statement, parameters))

    async with AsyncSession(artifact_database) as session:
        await session.execute(
            insert(TemporalArtifact),
            [
                {
                    "artifact_id": f"history-{number}",
                    "storage_key": f"history-{number}",
                    "created_by_principal": "operator",
                }
                for number in range(200)
            ],
        )
        await session.commit()
        event.listen(artifact_database.sync_engine, "before_cursor_execute", capture)
        try:
            assert not await conversion._has_pending_artifact_recovery(session)
        finally:
            event.remove(
                artifact_database.sync_engine, "before_cursor_execute", capture
            )
        statement, parameters = captured.pop()
        connection = await session.connection()
        plan = (
            await connection.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + statement, parameters
            )
        ).all()
        assert any(
            "USING INDEX ix_temporal_artifacts_recovery_owner" in row[-1]
            for row in plan
        ), plan


@pytest.mark.parametrize(
    ("principal", "pending"),
    [
        ("operator", False),
        ("\t system\n", False),
        ("agent_workflow", False),
        ("agent_runtime", False),
        ("service:journal", False),
        ("\u2003workflow:run\t", False),
        ("system:maintenance", False),
        ("workflow:", True),
        ("service:\t\u2003", True),
        ("Workflow:run", True),
        ("SYSTEM", True),
        (None, True),
        ("", True),
        ("unknown-owner", True),
        ("11111111-1111-4111-8111-111111111111", True),
        ("user:11111111-1111-4111-8111-111111111111", True),
    ],
)
async def test_recovery_probe_preserves_machine_and_ambiguous_owner_boundaries(
    artifact_database, monkeypatch, principal, pending
):
    monkeypatch.setenv("AUTH_PROVIDER", "oidc")
    async with AsyncSession(artifact_database) as session:
        session.add(
            TemporalArtifact(
                artifact_id="evidence",
                storage_key="evidence",
                created_by_principal=principal,
            )
        )
        await session.commit()
        assert await conversion._has_pending_artifact_recovery(session) is pending


RETIRED_PERSON = UUID("22222222-2222-4222-8222-222222222222")


@pytest.mark.parametrize(
    ("principal", "pending"),
    [
        ("11111111-1111-4111-8111-111111111111", False),
        # Container-job evidence names its owner's type too.
        ("user:11111111-1111-4111-8111-111111111111", False),
        ("operator", False),
        # Their work may still be running after the upgrade that retired them.
        (str(RETIRED_PERSON), True),
        (f"user:{RETIRED_PERSON}", True),
        ("unknown-owner", True),
        ("user:unknown-owner", True),
        ("user:" + conversion.DEPLOYMENT_SUBJECT_ID, True),
    ],
)
async def test_work_an_owner_saves_now_is_not_unconverted_history(
    artifact_database, monkeypatch, principal, pending
):
    monkeypatch.setenv("AUTH_PROVIDER", "oidc")
    accounts = Table("retired_user", MetaData(), Column("id", Uuid))
    async with AsyncSession(artifact_database) as session:
        await (await session.connection()).run_sync(accounts.create)
        await session.execute(insert(accounts).values(id=RETIRED_PERSON))
        created = await TemporalArtifactRepository(session).create_artifact(
            artifact_id="saved-now",
            created_by_principal=principal,
            content_type="text/plain",
            size_bytes=1,
            sha256=None,
            storage_backend=models.TemporalArtifactStorageBackend.LOCAL_FS,
            storage_key="saved-now",
            encryption=models.TemporalArtifactEncryption.NONE,
            retention_class=models.TemporalArtifactRetentionClass.STANDARD,
            redaction_level=models.TemporalArtifactRedactionLevel.NONE,
            metadata_json=None,
            expires_at=None,
            upload_mode=models.TemporalArtifactUploadMode.SINGLE_PUT,
            upload_id=None,
            upload_expires_at=None,
        )
        # The operator gains no recovery access to another owner's bytes.
        assert created.operator_recovery_granted is False
        await session.commit()
        assert await conversion._has_pending_artifact_recovery(session) is pending

        # A restored row of the same person is history, and still blocks.
        session.add(
            TemporalArtifact(
                artifact_id="restored",
                storage_key="restored",
                created_by_principal="11111111-1111-4111-8111-111111111111",
            )
        )
        await session.commit()
        assert await conversion._has_pending_artifact_recovery(session)


@pytest.mark.parametrize("auth_provider", ["disabled", "oidc"])
@pytest.mark.parametrize("prefix", ["", "user:"])
async def test_reserved_scope_is_only_exempt_for_the_unchanged_disabled_scope(
    artifact_database, monkeypatch, auth_provider, prefix
):
    monkeypatch.setenv("AUTH_PROVIDER", auth_provider)
    monkeypatch.delenv("DEFAULT_USER_ID", raising=False)
    async with AsyncSession(artifact_database) as session:
        session.add(
            TemporalArtifact(
                artifact_id="local",
                storage_key="local",
                created_by_principal=prefix + conversion.DEPLOYMENT_SUBJECT_ID,
            )
        )
        await session.commit()
        assert await conversion._has_pending_artifact_recovery(session) is (
            auth_provider != "disabled"
        )
        monkeypatch.setenv("DEFAULT_USER_ID", str(uuid4()))
        assert await conversion._has_pending_artifact_recovery(session)


async def test_recovery_probe_observes_insert_owner_change_and_revoked_grant(
    artifact_database, monkeypatch
):
    monkeypatch.setenv("AUTH_PROVIDER", "oidc")
    async with AsyncSession(artifact_database) as session:
        assert not await conversion._has_pending_artifact_recovery(session)
        session.add(
            TemporalArtifact(
                artifact_id="later",
                storage_key="later",
                created_by_principal=str(uuid4()),
            )
        )
        await session.commit()
        assert await conversion._has_pending_artifact_recovery(session)
        await session.execute(
            update(TemporalArtifact).values(operator_recovery_granted=True)
        )
        await session.commit()
    async with AsyncSession(artifact_database) as restarted:
        assert not await conversion._has_pending_artifact_recovery(restarted)
        await restarted.execute(
            update(TemporalArtifact).values(operator_recovery_granted=False)
        )
        await restarted.commit()
        assert await conversion._has_pending_artifact_recovery(restarted)
        await restarted.execute(
            update(TemporalArtifact).values(created_by_principal="service:runtime")
        )
        await restarted.commit()
        assert not await conversion._has_pending_artifact_recovery(restarted)
        await restarted.execute(
            update(TemporalArtifact).values(created_by_principal=None)
        )
        await restarted.commit()
        assert await conversion._has_pending_artifact_recovery(restarted)
