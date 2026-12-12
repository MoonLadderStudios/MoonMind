"""Generic checkpoints can be published without retaining their source host."""

import hashlib
import json
import os
import shutil
from types import SimpleNamespace

import pytest

from moonmind.omnigent.workspace_publication import OmnigentWorkspacePublicationService
from moonmind.publish.saved_work_source import materialize_saved_work
from moonmind.schemas.saved_work_models import workspace_content_digest
from moonmind.workflows.temporal.runtime.workspace_archive import (
    build_workspace_archive,
)


def _install_service(monkeypatch, artifact_module, service):
    class BoundService(artifact_module.TemporalArtifactService):
        def __new__(cls, *_args, **_kwargs):
            if hasattr(service, "_transaction_ownership"):
                service._transaction_ownership = _kwargs["transaction_ownership"]
            return service

    monkeypatch.setattr(artifact_module, "TemporalArtifactService", BoundService)


def digest(payload):
    return "sha256:" + hashlib.sha256(payload).hexdigest()


class Artifacts:
    def __init__(self):
        self.objects = {}
        self.writes = []
        self.corrupt = False

    async def read_bytes(self, ref):
        payload = self.objects[ref]
        return payload + b"corrupt" if self.corrupt and ref == "artifact:new" else payload

    async def write_bytes(self, **kwargs):
        self.writes.append(kwargs)
        self.objects["artifact:new"] = kwargs["payload"]
        return "artifact:new"


def fixture(tmp_path, target=b"report.md"):
    source = tmp_path / "source"
    source.mkdir()
    (source / "report.md").write_text("generated report\n")
    (source / os.fsdecode(target)).write_text("generated report\n")
    (source / "latest").symlink_to(os.fsdecode(target))
    (source / "image.bin").write_bytes(b"\x00\xff\x01")
    archive, entries = build_workspace_archive(source, high_security_mode=False)
    artifacts = Artifacts()
    artifacts.objects["artifact:archive"] = archive
    checkpoint = {
        "archiveRef": "artifact:archive", "archiveDigest": digest(archive),
        "entries": entries,
    }
    payload = json.dumps(checkpoint).encode()
    artifacts.objects["artifact:checkpoint"] = payload
    saved = {
        "archiveRef": "artifact:archive", "archiveDigest": digest(archive),
        "manifestRef": "artifact:checkpoint", "manifestDigest": digest(payload),
        "workspaceDigest": workspace_content_digest(entries),
    }
    request = SimpleNamespace(idempotency_key="attempt", step_execution=SimpleNamespace(
        workflow_id="workflow", run_id="run", logical_step_id="step", execution_ordinal=1,
    ))
    return source, artifacts, saved, request


@pytest.mark.asyncio
async def test_saved_index_retains_the_source_attempts_original_task(tmp_path):
    _source, artifacts, saved, request = fixture(tmp_path)
    request.step_execution.omnigent_execution_plan = SimpleNamespace(
        task_input_snapshot_ref="artifact:original-task",
        task_input_snapshot_digest="sha256:" + "a" * 64,
    )
    refs = await OmnigentWorkspacePublicationService(
        tmp_path,
        artifact_gateway=artifacts,
    )._index_saved_workspace(
        request, saved, manifest_bytes=artifacts.objects["artifact:checkpoint"]
    )
    manifest = json.loads(artifacts.objects[refs["savedWorkRef"]])
    assert manifest["source"]["taskInputSnapshotRef"] == "artifact:original-task"
    assert manifest["source"]["taskInputSnapshotDigest"] == "sha256:" + "a" * 64


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [b"report.md", b"report-\xff.md"])
async def test_generic_index_materializes_files_and_links_without_source(tmp_path, target):
    source, artifacts, saved, request = fixture(tmp_path, target)
    refs = await OmnigentWorkspacePublicationService(
        tmp_path, artifact_gateway=artifacts,
    )._index_saved_workspace(request, saved, manifest_bytes=artifacts.objects["artifact:checkpoint"])
    shutil.rmtree(source)

    async def read(ref, _types):
        return await artifacts.read_bytes(ref)

    result = await materialize_saved_work(
        read=read, saved_work_ref=refs["savedWorkRef"],
        saved_work_digest=refs["savedWorkDigest"], root=tmp_path / "restored",
    )
    assert (result.root / "report.md").read_text() == "generated report\n"
    assert (result.root / "latest").is_symlink()
    assert os.readlink(os.fsencode(result.root / "latest")) == target
    assert (result.root / "image.bin").read_bytes() == b"\x00\xff\x01"
    manifest = json.loads(artifacts.objects[refs["savedWorkRef"]])
    assert "git" not in manifest
    assert manifest["requiredFormats"] == ["full_snapshot"]
    assert manifest["scan"]["disposition"] in {"unknown", "not_scanned"}
    assert manifest["limitations"]
    self_digest = manifest.pop("manifestDigest")
    assert self_digest == digest(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
    assert len(artifacts.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["manifest_bytes", "archive_identity", "workspace_identity"])
async def test_generic_index_failure_never_returns_saved_reference(tmp_path, failure):
    _source, artifacts, saved, request = fixture(tmp_path)
    if failure == "manifest_bytes":
        artifacts.objects["artifact:checkpoint"] += b"corrupt"
    elif failure == "archive_identity":
        saved["archiveDigest"] = "sha256:" + "0" * 64
    elif failure == "workspace_identity":
        saved["workspaceDigest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError):
        await OmnigentWorkspacePublicationService(
            tmp_path, artifact_gateway=artifacts,
        )._index_saved_workspace(request, saved, manifest_bytes=artifacts.objects["artifact:checkpoint"])
    assert artifacts.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "write", "read", "mismatch", "lookup"])
async def test_durable_saved_index_is_linked_only_after_verified_readback(
    tmp_path, monkeypatch, failure
):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from moonmind.omnigent.bridge_artifacts import (
        OmnigentArtifactError,
        TemporalOmnigentArtifactGateway,
    )
    from moonmind.workflows.temporal import artifacts as artifact_module
    from tests.unit.publish.test_saved_work_publication_journey import _artifact_service

    payload = b'{"outputs": [], "requiredFormats": []}'
    async with _artifact_service(tmp_path) as service:
        # Exercise the actual seal, including the order of readback and linkage.
        for name in ("put_content_addressed_payload_complete", "read", "link_artifact"):
            monkeypatch.setattr(service, name, AsyncMock(wraps=getattr(service, name)))
        if failure == "lookup":
            service.list_for_execution = AsyncMock(side_effect=OSError("lookup failed"))
        elif failure == "write":
            service.put_content_addressed_payload_complete.side_effect = OSError(
                "write failed"
            )
        elif failure == "read":
            service.read.side_effect = OSError("read failed")
        elif failure == "mismatch":
            service.read.return_value = (None, payload[:-1] + b"!")
        _install_service(monkeypatch, artifact_module, service)

        @asynccontextmanager
        async def sessions():
            yield service._repository._session

        gateway = TemporalOmnigentArtifactGateway(sessions)
        _, _, _, request = fixture(tmp_path)
        call = gateway.write_bytes(
            request=request,
            name="saved_work_manifest",
            payload=payload,
            content_type="application/vnd.moonmind.saved-work-manifest+json;version=1",
            link_type="checkpoint.saved_work",
        )
        if failure:
            with pytest.raises(
                OmnigentArtifactError if failure == "mismatch" else OSError
            ):
                await call
            service.link_artifact.assert_not_awaited()
        else:
            ref = await call
            service.link_artifact.assert_awaited_once()
            assert (
                ref
                == "artifact:" + service.link_artifact.call_args.kwargs["artifact_id"]
            )
            service.read.assert_awaited_once()
        if failure == "lookup":
            service.put_content_addressed_payload_complete.assert_not_awaited()
            return
        kwargs = service.put_content_addressed_payload_complete.call_args.kwargs
        assert "link" not in kwargs
        assert kwargs["metadata_json"]["artifact_kind"] == "saved_work_manifest"


@pytest.mark.asyncio
async def test_checkpoint_retry_reuses_durable_objects_before_saved_index(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from moonmind.omnigent.bridge_artifacts import TemporalOmnigentArtifactGateway
    from moonmind.workflows.temporal import artifacts as artifact_module
    from moonmind.workflows.temporal.artifacts import ExecutionRef
    from tests.unit.publish.test_saved_work_publication_journey import _artifact_service

    async with _artifact_service(tmp_path) as service:
        _install_service(monkeypatch, artifact_module, service)

        @asynccontextmanager
        async def sessions():
            yield service._repository._session

        gateway = TemporalOmnigentArtifactGateway(sessions)
        request = SimpleNamespace(correlation_id="workflow", step_execution=None)
        monkeypatch.setattr(gateway, "_execution_link", lambda *args, **kwargs: ExecutionRef(
            namespace="default", workflow_id="workflow", run_id="run", link_type="evidence.recovery",
        ))
        first = await gateway.write_bytes(
            request=request, name="checkpoint_archive", payload=b"unchanged captured bytes",
            content_type="application/vnd.moonmind.worktree-archive", link_type="evidence.recovery",
        )
        second = await gateway.write_bytes(
            request=request, name="checkpoint_archive", payload=b"unchanged captured bytes",
            content_type="application/vnd.moonmind.worktree-archive", link_type="evidence.recovery",
        )
        assert second == first


def _sandbox(tmp_path):
    from moonmind.workflows.temporal.runtime.workspace_locators import (
        SandboxWorkspaceRecord,
        SandboxWorkspaceRecordStore,
    )

    step_id = "workflow:run:step:execution:1"
    workspace_id = hashlib.sha256(f"workflow:{step_id}".encode()).hexdigest()[:24]
    root = tmp_path / "temporal_sandbox" / workspace_id / "repo"
    root.mkdir(parents=True)
    SandboxWorkspaceRecordStore(tmp_path).ensure(
        SandboxWorkspaceRecord(workspace_id, "workflow", step_id, "repo")
    )
    request = SimpleNamespace(
        step_execution=SimpleNamespace(
            workflow_id="workflow",
            run_id="run",
            logical_step_id="step",
            step_execution_id=step_id,
            execution_ordinal=1,
            prepared_input_refs=[],
            omnigent_execution_plan=None,
        ),
        workspace_spec={
            "workspaceLocator": {
                "kind": "sandbox",
                "workspaceId": workspace_id,
                "relativePath": "repo",
            }
        },
        correlation_id="workflow",
        idempotency_key="attempt",
        omnigent_execution_plan=None,
        parameters={},
    )
    return root, request


@pytest.mark.asyncio
async def test_unverified_gateway_still_needs_exact_readback(tmp_path):
    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError

    source, request = _sandbox(tmp_path)
    (source / "work").write_text("only copy")
    gateway = Artifacts()
    gateway.corrupt = True
    publisher = OmnigentWorkspacePublicationService(tmp_path, artifact_gateway=gateway)
    with pytest.raises(HarnessPlatformError, match="Remote checkpoint bytes differ"):
        await publisher.save_request_workspace(request)
    assert [item["name"] for item in gateway.writes] == ["checkpoint_archive"]
    assert (source / "work").read_text() == "only copy"


@pytest.mark.asyncio
@pytest.mark.parametrize("scan", [False, True])
@pytest.mark.parametrize("checksum", [False, True])
async def test_fresh_checkpoint_io(tmp_path, monkeypatch, scan, checksum):
    """Measure one cold save, including the canonical checkpoint and saved index."""
    import base64
    import random
    import time
    import tracemalloc

    from moonmind.config.settings import settings
    from moonmind.omnigent.bridge_artifacts import TemporalOmnigentArtifactGateway
    from moonmind.workflows.temporal.artifacts import TemporalArtifactService
    from tests.unit.workflows.temporal.test_storage_io import _db, _s3_store
    from tests.unit.workflows.temporal.test_workspace_archive import count_archive_io

    monkeypatch.setenv("MOONMIND_HIGH_SECURITY_MODE", str(scan))
    monkeypatch.setattr(settings.security, "high_security_mode", scan)
    store, client = _s3_store(monkeypatch)
    client.checksums = checksum
    monkeypatch.setattr(
        TemporalArtifactService,
        "_build_store_from_settings",
        staticmethod(lambda: store),
    )
    root, request = _sandbox(tmp_path)
    source = root / "data.txt"
    source.write_bytes(base64.b64encode(random.Random(5660).randbytes(9 * 1024**2)))
    async with _db(tmp_path) as sessions:
        gateway = TemporalOmnigentArtifactGateway(sessions)
        task = await gateway.write_bytes(
            request=request, name="input", link_type="input", payload=b"task"
        )
        request.omnigent_execution_plan = SimpleNamespace(
            task_input_snapshot_ref=task,
            task_input_snapshot_digest=digest(b"task"),
            plan_artifact_ref="temporal://workflow/run/plan",
            plan_digest=digest(b"plan"),
        )
        publisher = OmnigentWorkspacePublicationService(
            tmp_path, artifact_gateway=gateway
        )
        client.by_key.clear()
        temporary = count_archive_io(monkeypatch, source)
        tracemalloc.start()
        try:
            start = time.perf_counter()
            saved = await publisher.save_request_workspace(request)
            elapsed = time.perf_counter() - start
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert saved["checkpointRef"] and saved["savedWorkRef"]
        (key,) = (k for k in client.objects if k.endswith(saved["archiveDigest"][7:]))
        archive = client.objects[key][0]
        counts = client.by_key[key]
        remote = sum(c["read"] for c in client.by_key.values())
        source_read = temporary.pop("sourceRead")
        assert source_read == source.stat().st_size
        print(
            "fresh-save",
            json.dumps(
                dict(
                    scan=scan,
                    checksum=checksum,
                    source=source_read,
                    archive=len(archive),
                    archiveIO=counts,
                    temporary=temporary,
                    peakPythonBytes=peak,
                    remoteRead=remote,
                    seconds=round(elapsed, 3),
                    totalRead=source_read + temporary["read"] + remote,
                    digest=digest(archive),
                )
            ),
        )
        assert counts["PUT"] == 1
        assert counts["GET"] == (1 if checksum else 4)
        assert counts["read"] == counts["GET"] * len(archive)
        assert counts["HEAD"] == 4
        assert temporary["written"] <= len(archive)
        assert temporary["read"] <= len(archive)
