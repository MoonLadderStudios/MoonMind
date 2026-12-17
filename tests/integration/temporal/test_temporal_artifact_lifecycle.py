"""Integration checks for lifecycle cleanup flow."""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import Base, TemporalArtifactStatus
from moonmind.workflows.temporal.artifacts import (
    ExecutionRef,
    LocalTemporalArtifactStore,
    TemporalArtifactRepository,
    TemporalArtifactService,
)
from tests.artifact_access import access_for_test

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]

@asynccontextmanager
async def _db(tmp_path: Path):
    url = f"sqlite+aiosqlite:///{tmp_path}/temporal_lifecycle_integration.db"
    engine = create_async_engine(url, future=True)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield maker
    finally:
        await engine.dispose()

async def test_lifecycle_soft_then_hard_delete(tmp_path: Path) -> None:
    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
                lifecycle_hard_delete_after_seconds=1,
            )
            artifact, _upload = await service.create(
                principal="owner", content_type="text/plain"
            )
            await service.write_complete(
                artifact_id=artifact.artifact_id,
                principal="owner",
                payload=b"payload",
                content_type="text/plain",
            )
            row = await service._repository.get_artifact(artifact.artifact_id)
            row.expires_at = datetime.now(UTC) - timedelta(days=1)
            await service._repository.commit()

            await service.sweep_lifecycle(
                principal="service:lifecycle", now=datetime.now(UTC)
            )
            refreshed = await service._repository.get_artifact(artifact.artifact_id)
            assert refreshed.status is TemporalArtifactStatus.DELETED

            await service.sweep_lifecycle(
                principal="service:lifecycle",
                now=datetime.now(UTC) + timedelta(seconds=3),
            )
            refreshed = await service._repository.get_artifact(artifact.artifact_id)
            assert refreshed.hard_deleted_at is not None


async def test_lifecycle_keeps_shared_checkpoint_blob_until_last_ref_expires(
    tmp_path: Path,
) -> None:
    async with _db(tmp_path) as maker:
        async with maker() as session:
            store = LocalTemporalArtifactStore(tmp_path / "shared-artifacts")
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=store,
                lifecycle_hard_delete_after_seconds=1,
            )
            payload = b"same checkpoint bytes"
            first, _ = await service.put_content_addressed_payload_complete(
                principal="system",
                payload=payload,
                content_type="application/vnd.moonmind.worktree-archive",
                scope="checkpoint_archive",
            )
            second, reused = await service.put_content_addressed_payload_complete(
                principal="system",
                payload=payload,
                content_type="application/vnd.moonmind.worktree-archive",
                scope="checkpoint_archive",
            )
            assert reused
            assert first.storage_key == second.storage_key
            blob_path = store.resolve_storage_key(first.storage_key)

            first.expires_at = datetime.now(UTC) - timedelta(days=1)
            await service._repository.commit()
            sweep_started = datetime.now(UTC)
            await service.sweep_lifecycle(
                principal="service:lifecycle",
                now=sweep_started,
            )
            await service.sweep_lifecycle(
                principal="service:lifecycle",
                now=sweep_started + timedelta(seconds=3),
            )
            assert blob_path.read_bytes() == payload
            assert second.status is TemporalArtifactStatus.COMPLETE

            second.expires_at = sweep_started - timedelta(days=1)
            await service._repository.commit()
            await service.sweep_lifecycle(
                principal="service:lifecycle",
                now=sweep_started + timedelta(seconds=4),
            )
            await service.sweep_lifecycle(
                principal="service:lifecycle",
                now=sweep_started + timedelta(seconds=7),
            )
            assert not blob_path.exists()


async def test_trusted_multipart_payload_round_trips_through_configured_store(
    tmp_path: Path,
) -> None:
    """Activity-owned large payloads should complete against the real S3 backend."""

    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                direct_upload_max_bytes=1,
            )
            payload = b"m" * ((8 * 1024 * 1024) + 17)
            artifact, upload = await service.create(
                principal="system:integration-test",
                content_type="application/vnd.moonmind.worktree-archive",
                size_bytes=len(payload),
            )

            assert upload.mode == "multipart"
            completed = await service.write_payload_complete(
                artifact_id=artifact.artifact_id,
                principal="system:integration-test",
                payload=payload,
                content_type="application/vnd.moonmind.worktree-archive",
            )
            _stored, stored_payload = await service.read(
                artifact_id=artifact.artifact_id,
                access=access_for_test("system:integration-test"),
            )

            assert completed.status is TemporalArtifactStatus.COMPLETE
            assert completed.size_bytes == len(payload)
            assert stored_payload == payload


async def test_pieces_round_trip_through_configured_store(tmp_path: Path) -> None:
    """A payload whose size is unknown until it ends is uploaded part by part."""

    line = b"journal line %07d\n"
    count = 600_000

    async def pieces():
        for start in range(0, count, 1000):
            yield b"".join(line % index for index in range(start, start + 1000))

    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalArtifactService(TemporalArtifactRepository(session))
            completed = await service.write_pieces_complete(
                principal="system:integration-test",
                pieces=pieces(),
                content_type="application/x-ndjson",
            )
            _stored, chunks = await service.read_chunks(
                artifact_id=completed.artifact_id,
                access=access_for_test("system:integration-test"),
            )
            stored = b"".join(chunks)

    assert completed.status is TemporalArtifactStatus.COMPLETE
    assert completed.upload_mode.value == "multipart"
    assert completed.size_bytes == len(stored) == count * len(line % 0)
    assert completed.sha256 == hashlib.sha256(stored).hexdigest()
    assert stored.splitlines(keepends=True) == [line % index for index in range(count)]


async def test_content_addressed_publish_repairs_corrupt_configured_store_blob(
    tmp_path: Path,
) -> None:
    """The configured object store must validate bytes before checkpoint reuse."""

    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalArtifactService(TemporalArtifactRepository(session))
            payload = f"checkpoint-{uuid4()}".encode()
            first, _ = await service.put_content_addressed_payload_complete(
                principal="system:integration-test",
                payload=payload,
                content_type="application/vnd.moonmind.worktree-archive",
                scope="checkpoint_archive",
            )
            service._store.write_bytes(
                first.storage_key,
                b"corrupt",
                content_type="application/vnd.moonmind.worktree-archive",
            )

            second, reused = await service.put_content_addressed_payload_complete(
                principal="system:integration-test",
                payload=payload,
                content_type="application/vnd.moonmind.worktree-archive",
                scope="checkpoint_archive",
            )
            _artifact, restored = await service.read(
                artifact_id=second.artifact_id,
                access=access_for_test("system:integration-test"),
            )

            assert not reused
            assert first.storage_key == second.storage_key
            assert restored == payload

async def test_report_delete_does_not_cascade_to_observability_artifacts(
    tmp_path: Path,
) -> None:
    """MM-463: Report deletion must not delete unrelated runtime observability."""

    async with _db(tmp_path) as maker:
        async with maker() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
            )
            execution = {
                "namespace": "moonmind",
                "workflow_id": "wf-report",
                "run_id": "run-report",
            }
            report, _upload = await service.create(
                principal="owner",
                content_type="text/markdown",
                link={**execution, "link_type": "report.primary"},
                metadata_json={"title": "Final report"},
            )
            await service.write_complete(
                artifact_id=report.artifact_id,
                principal="owner",
                payload=b"# Final report",
                content_type="text/markdown",
            )
            stdout, _upload = await service.create(
                principal="owner",
                content_type="text/plain",
                link=ExecutionRef(**execution, link_type="runtime.stdout"),
                metadata_json={"artifact_kind": "runtime_stdout"},
            )
            await service.write_complete(
                artifact_id=stdout.artifact_id,
                principal="owner",
                payload=b"stdout stays",
                content_type="text/plain",
            )

            await service.soft_delete(
                artifact_id=report.artifact_id,
                principal="owner",
            )

            deleted_report = await service._repository.get_artifact(report.artifact_id)
            retained_stdout = await service._repository.get_artifact(stdout.artifact_id)
            assert deleted_report.status is TemporalArtifactStatus.DELETED
            assert retained_stdout.status is TemporalArtifactStatus.COMPLETE
            _artifact, payload = await service.read(
                artifact_id=stdout.artifact_id, access=access_for_test("owner")
            )
            assert payload == b"stdout stays"
