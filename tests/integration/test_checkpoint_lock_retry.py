"""Real row-lock contention never publishes an unsealed checkpoint."""

import json

import pytest
from sqlalchemy import select

from api_service.db.models import TemporalArtifact, TemporalArtifactLink
from moonmind.config.settings import settings
from moonmind.omnigent.bridge_artifacts import TemporalOmnigentArtifactGateway
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    TemporalArtifactRepository,
    TemporalArtifactUnavailableError,
)
from tests.integration.reliability.test_schedule_input_retention_postgres import context
from tests.unit.omnigent.test_generic_saved_work_index import fixture
from tests.unit.workflows.temporal.test_saved_work_retention_4017 import _service

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


@pytest.mark.parametrize("release", [True, False])
async def test_checkpoint_retries_real_dependency_row_lock(
    tmp_path, monkeypatch, control_plane_postgres_url, release
):
    monkeypatch.setenv("MOONMIND_TEST_POSTGRES_URL", control_plane_postgres_url)
    monkeypatch.setattr(settings.workflow, "temporal_artifact_backend", "local_fs")
    monkeypatch.setattr(
        settings.workflow, "temporal_artifact_root", str(tmp_path / "artifacts")
    )
    _, objects, _, request = fixture(tmp_path)
    async with context(tmp_path) as sessions:
        gateway = TemporalOmnigentArtifactGateway(sessions)
        archive = await gateway.write_bytes(
            request=request,
            name="checkpoint_archive",
            payload=objects.objects["artifact:archive"],
            link_type="evidence.recovery",
        )
        archive_id = archive.removeprefix("artifact:")
        checkpoint = json.loads(objects.objects["artifact:checkpoint"])
        checkpoint["archiveRef"] = archive
        payload = json.dumps(checkpoint).encode()
        async with sessions() as holder:
            await TemporalArtifactRepository(holder).get_artifact_for_update(archive_id)
            sleeps = []

            async def release_lock(delay):
                sleeps.append(delay)
                # Another transaction sees no partial root/link from failed seal.
                async with sessions() as observer:
                    links = (await observer.scalars(select(TemporalArtifactLink))).all()
                    assert [link.artifact_id for link in links] == [archive_id]
                if release:
                    await holder.rollback()

            monkeypatch.setattr(
                "moonmind.omnigent.bridge_artifacts.asyncio.sleep", release_lock
            )
            kwargs = dict(
                request=request,
                name="checkpoint_manifest",
                payload=payload,
                content_type="application/json",
                link_type="evidence.recovery",
            )
            if release:
                root = await gateway.write_bytes(**kwargs)
                assert len(sleeps) == 1
                assert await gateway.write_bytes(**kwargs) == root
                async with sessions() as observer:
                    closure = await _service(observer, tmp_path).verified_dependencies(
                        root_artifact_id=root.removeprefix("artifact:"),
                        access=ArtifactAccessContext.for_execution(
                            "workflow", principal="service:omnigent-generic-host"
                        ),
                    )
                    assert any(
                        entry.artifact_id == archive_id and entry.required
                        for entry in closure.dependencies
                    )
                    links = (await observer.scalars(select(TemporalArtifactLink))).all()
                    assert len(links) == 2
            else:
                with pytest.raises(TemporalArtifactUnavailableError) as caught:
                    await gateway.write_bytes(**kwargs)
                assert caught.value.artifact_id == archive_id
                assert caught.value.operation == "lock_dependencies"
                assert len(sleeps) == 4
            await holder.rollback()
        assert await gateway.read_bytes(archive) == objects.objects["artifact:archive"]
        async with sessions() as observer:
            rows = (await observer.scalars(select(TemporalArtifact))).all()
            # Failed attempts roll back logical rows; accepted parts stay intact.
            assert len(rows) == (2 if release else 1)


@pytest.mark.parametrize("fault", ["interrupted", "lost_ack"])
async def test_cleanup_during_save_preserves_recovery(
    tmp_path, monkeypatch, control_plane_postgres_url, fault
):
    """Run cleanup before the gateway commits, then lose the original host."""
    import asyncio
    import shutil
    from datetime import UTC, datetime, timedelta

    from api_service.db.models import Base
    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
    from moonmind.omnigent.workspace_publication import (
        OmnigentWorkspacePublicationService,
    )
    from moonmind.publish.saved_work_source import (
        SavedPublicationError,
        materialize_saved_work,
    )
    from moonmind.workflows.temporal.artifacts import TemporalArtifactService
    from moonmind.workflows.temporal.runtime.workspace_locators import (
        SandboxWorkspaceRecordStore,
    )
    from tests.support.isolated_postgres import isolated_postgres
    from tests.unit.omnigent.test_generic_saved_work_index import _sandbox

    monkeypatch.setenv("MOONMIND_TEST_POSTGRES_URL", control_plane_postgres_url)
    monkeypatch.setattr(settings.workflow, "temporal_artifact_backend", "local_fs")
    monkeypatch.setattr(
        settings.workflow, "temporal_artifact_root", str(tmp_path / "artifacts")
    )
    source, request = _sandbox(tmp_path)
    (source / "work").write_bytes(b"only recoverable work")
    records = SandboxWorkspaceRecordStore(tmp_path)
    async with isolated_postgres(list(Base.metadata.sorted_tables)) as sessions:
        gateway = TemporalOmnigentArtifactGateway(sessions)
        publisher = OmnigentWorkspacePublicationService(
            tmp_path, artifact_gateway=gateway
        )
        read = TemporalArtifactService.read
        observed = []

        async def sweep_before_readback(service, **kwargs):
            async with sessions() as observer:
                await asyncio.wait_for(
                    _service(observer, tmp_path).sweep_lifecycle(
                        principal="service:lifecycle",
                        now=datetime.now(UTC) + timedelta(days=2),
                    ),
                    timeout=5,
                )
                assert not (await observer.scalars(select(TemporalArtifactLink))).all()
            artifact, data = await read(service, **kwargs)
            observed.append(
                (
                    artifact.artifact_id,
                    service._store.read_path(artifact.storage_key),
                    data,
                )
            )
            session = service._repository._session
            commit = session.commit

            async def fail_commit():
                if fault == "lost_ack":
                    await commit()
                raise ConnectionError(fault)

            patch.setattr(session, "commit", fail_commit)
            return artifact, data

        with monkeypatch.context() as patch:
            patch.setattr(TemporalArtifactService, "read", sweep_before_readback)
            with pytest.raises(HarnessPlatformError, match=fault):
                await publisher.save_request_workspace(request)
        assert (source / "work").read_bytes() == b"only recoverable work"
        assert not records.save_is_current(source.parent.name)
        ((archive_id, path, original),) = observed
        assert path.read_bytes() == original
        async with sessions() as observer:
            links = (await observer.scalars(select(TemporalArtifactLink))).all()
            assert [link.artifact_id for link in links] == (
                [archive_id] if fault == "lost_ack" else []
            )
        damaged = original[:-1] + bytes([original[-1] ^ 1])
        if fault == "lost_ack":
            path.write_bytes(damaged)
            with pytest.raises(HarnessPlatformError, match="differs"):
                await publisher.save_request_workspace(request)
            assert (source / "work").read_bytes() == b"only recoverable work"
            path.write_bytes(original)

        saved = await publisher.save_request_workspace(request)
        if fault == "lost_ack":
            assert saved["archiveRef"] == "artifact://" + archive_id
        shutil.rmtree(source)

        async def restore():
            async def read_saved(ref, _types):
                return await gateway.read_bytes(ref)

            return await materialize_saved_work(
                read=read_saved,
                saved_work_ref=saved["savedWorkRef"],
                saved_work_digest=saved["savedWorkDigest"],
                root=tmp_path / "restored",
            )

        path.write_bytes(damaged)
        with pytest.raises(SavedPublicationError, match="snapshot bytes differ"):
            await restore()
        path.write_bytes(original)
        restored = await restore()
        assert (restored.root / "work").read_bytes() == b"only recoverable work"
