"""Checkpoint captures reuse an identical verified archive (MoonMind#5656).

Repeated saves of an unchanged workspace rebuilt, rescanned, recompressed and
re-uploaded the same archive, then read the stored copy back to verify it.
When the captured content, capture policy and scan mode match an earlier
committed capture, the archive blob is adopted after an identity check, and
the capture falls back to building the archive whenever that is not proven.
"""

from __future__ import annotations

import hashlib
import subprocess
import tarfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import Base, TemporalArtifactStatus
from moonmind.schemas.agent_runtime_models import ManagedRunRecord
from moonmind.workflows.executions.runtime_capabilities import (
    resolve_runtime_execution_capabilities,
)
from moonmind.workflows.temporal import activity_runtime as activity_runtime_module
from moonmind.workflows.temporal.activity_runtime import TemporalAgentRuntimeActivities
from moonmind.workflows.temporal.artifacts import (
    LocalTemporalArtifactStore,
    TemporalArtifactRepository,
    TemporalArtifactService,
)
from moonmind.workflows.temporal.runtime.store import ManagedRunStore
from moonmind.workflows.temporal.storage_io import storage_io_scope
from tests.artifact_access import access_for_test

pytestmark = [pytest.mark.asyncio]

ARCHIVE_TYPE = "application/vnd.moonmind.worktree-archive"


@asynccontextmanager
async def _service(tmp_path: Path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/reuse.db", future=True
    )
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with maker() as session:
            store = LocalTemporalArtifactStore(tmp_path / "artifacts")
            yield TemporalArtifactService(
                TemporalArtifactRepository(session), store=store
            ), store
    finally:
        await engine.dispose()


async def test_adopting_a_verified_blob_creates_a_reference_without_writing(
    tmp_path: Path,
) -> None:
    async with _service(tmp_path) as (service, store):
        payload = b"deterministic checkpoint archive"
        digest = hashlib.sha256(payload).hexdigest()
        first, _ = await service.put_content_addressed_payload_complete(
            principal="system",
            payload=payload,
            content_type=ARCHIVE_TYPE,
            scope="checkpoint_archive",
        )

        with storage_io_scope("workflow_save", sample_block_io=False) as scope:
            adopted = await service.adopt_content_addressed_blob(
                principal="system",
                sha256=digest,
                size_bytes=len(payload),
                content_type=ARCHIVE_TYPE,
                scope="checkpoint_archive",
                metadata_json={"artifact_kind": "checkpoint_archive"},
            )

        assert adopted is not None
        assert adopted.artifact_id != first.artifact_id
        assert adopted.storage_key == first.storage_key
        assert adopted.status is TemporalArtifactStatus.COMPLETE
        assert (adopted.sha256, adopted.size_bytes) == (digest, len(payload))
        assert "PUT" not in scope.summary()["operations"]
        _metadata, restored = await service.read(
            artifact_id=adopted.artifact_id, access=access_for_test("system")
        )
        assert restored == payload


@pytest.mark.parametrize("damage", ["missing", "corrupt", "pending_deletion"])
async def test_adoption_refuses_a_blob_that_is_gone_or_does_not_match(
    tmp_path: Path, damage: str
) -> None:
    async with _service(tmp_path) as (service, store):
        payload = b"deterministic checkpoint archive"
        first, _ = await service.put_content_addressed_payload_complete(
            principal="system",
            payload=payload,
            content_type=ARCHIVE_TYPE,
            scope="checkpoint_archive",
        )
        blob = store.resolve_storage_key(first.storage_key)
        if damage == "missing":
            blob.unlink()
        elif damage == "corrupt":
            blob.write_bytes(b"deterministic checkpoint archivf")
        else:
            # Cleanup committed to deleting the only reference; the bytes are
            # still present until the sweeper converges.
            await service.soft_delete(artifact_id=first.artifact_id, principal="system")
            await service._repository.record_deletion_intent(
                artifact_id=first.artifact_id, principal="system"
            )
            await service._repository.commit()

        adopted = await service.adopt_content_addressed_blob(
            principal="system",
            sha256=hashlib.sha256(payload).hexdigest(),
            size_bytes=len(payload),
            content_type=ARCHIVE_TYPE,
            scope="checkpoint_archive",
        )

        assert adopted is None


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
    )


def _workspace(tmp_path: Path) -> tuple[Path, ManagedRunStore]:
    repo = tmp_path / "agent-run-1" / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "tracked.txt").write_text("checkpoint evidence\n")
    (repo / "large.bin").write_bytes(bytes(range(256)) * 64)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    # Staged, unstaged and untracked binary work all belong to the capture.
    (repo / "tracked.txt").write_text("unstaged edit\n")
    (repo / "staged.txt").write_text("staged\n")
    _git(repo, "add", "staged.txt")
    (repo / "untracked.bin").write_bytes(b"\x00\xff\x01")
    now = datetime.now(UTC)
    store = ManagedRunStore(tmp_path / "managed_runs")
    store.save(
        ManagedRunRecord(
            runId="agent-run-1", workflowId="wf-1", agentId="codex_cli",
            ownerRunId="run-1", logicalStepId="implement", executionOrdinal=1,
            runtimeId="codex_cli", status="completed", startedAt=now,
            finishedAt=now, workspacePath=str(repo),
        )
    )
    return repo, store


def _request(key: str, **policy: object) -> dict[str, object]:
    return {
        "schemaVersion": "v1",
        "identity": {
            "workflowId": "wf-1",
            "runId": "run-1",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
        },
        "boundary": "after_execution",
        "checkpointKind": "worktree_archive",
        "workspaceLocator": {
            "kind": "managed_runtime",
            "runtimeId": "codex_cli",
            "agentRunId": "agent-run-1",
            "relativePath": "repo",
        },
        "expectedRuntimeId": "codex_cli",
        "capabilitySetVersion": "runtime-execution-capabilities-v1",
        "capabilityDigest": resolve_runtime_execution_capabilities(
            "codex_cli"
        ).capability_digest,
        "artifactNamespace": "step-checkpoints/implement",
        "idempotencyKey": key,
        "capturePolicy": {
            "includeTracked": True,
            "includeUntracked": True,
            "includeIgnored": False,
            "redactionProfile": "managed-code-workspace-v1",
            **policy,
        },
    }


class _ArchiveBuilds:
    """Count archive constructions while still building them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        original = activity_runtime_module.tarfile.open

        def counting_open(*args, **kwargs):
            if kwargs.get("mode") == "w":
                self.count += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(activity_runtime_module.tarfile, "open", counting_open)


async def _capture(activities, key: str, **policy: object) -> tuple[dict, dict]:
    with storage_io_scope("workflow_save", sample_block_io=False) as scope:
        result = await activities.agent_runtime_capture_workspace_checkpoint(
            _request(key, **policy)
        )
    return result, scope.summary()["operations"]


async def test_unchanged_workspace_reuses_the_verified_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, run_store = _workspace(tmp_path)
    builds = _ArchiveBuilds(monkeypatch)
    async with _service(tmp_path) as (service, _store):
        service.link_artifact = AsyncMock()
        activities = TemporalAgentRuntimeActivities(
            run_store=run_store, artifact_service=service, client_adapter=object()
        )

        first, first_ops = await _capture(activities, "capture-1")
        second, second_ops = await _capture(activities, "capture-2")

        assert builds.count == 1
        first_ws, second_ws = first["workspace"], second["workspace"]
        assert second_ws["archiveRef"] != first_ws["archiveRef"]
        assert second_ws["archiveDigest"] == first_ws["archiveDigest"]
        assert second_ws["archiveBytes"] == first_ws["archiveBytes"]
        assert second_ws["workspaceDigest"] == first_ws["workspaceDigest"]
        # Only the small per-capture indexes are written again.
        assert second_ops["PUT"]["bytes"] < first_ops["PUT"]["bytes"]
        assert (
            first_ops["PUT"]["bytes"] - second_ops["PUT"]["bytes"]
            >= first_ws["archiveBytes"]
        )

        # The adopted archive restores the exact captured bytes.
        _meta, archive = await service.read(
            artifact_id=second_ws["archiveRef"].removeprefix("artifact://").split(
                "?"
            )[0],
            access=access_for_test("system"),
        )
        with tarfile.open(fileobj=BytesIO(archive), mode="r:gz") as tar:
            assert tar.extractfile("untracked.bin").read() == b"\x00\xff\x01"
            assert tar.extractfile("tracked.txt").read() == b"unstaged edit\n"
            assert tar.extractfile("staged.txt").read() == b"staged\n"
        assert repo.exists()


async def test_changed_content_or_policy_or_missing_blob_builds_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, run_store = _workspace(tmp_path)
    builds = _ArchiveBuilds(monkeypatch)
    async with _service(tmp_path) as (service, store):
        service.link_artifact = AsyncMock()
        activities = TemporalAgentRuntimeActivities(
            run_store=run_store, artifact_service=service, client_adapter=object()
        )

        first, _ = await _capture(activities, "capture-1")
        (repo / "tracked.txt").write_text("small change\n")
        changed, _ = await _capture(activities, "capture-2")
        assert builds.count == 2
        assert changed["workspace"]["archiveDigest"] != first["workspace"]["archiveDigest"]

        policy_changed, _ = await _capture(
            activities, "capture-3", maxFileCount=5000
        )
        assert builds.count == 3

        # A removed blob is never assumed present: the capture rebuilds it.
        for path in (tmp_path / "artifacts").rglob("*"):
            if path.is_file() and "checkpoint_archive" in path.parts:
                path.unlink()
        rebuilt, _ = await _capture(activities, "capture-4", maxFileCount=5000)
        assert builds.count == 4
        assert (
            rebuilt["workspace"]["archiveDigest"]
            == policy_changed["workspace"]["archiveDigest"]
        )
        _meta, archive = await service.read(
            artifact_id=rebuilt["workspace"]["archiveRef"]
            .removeprefix("artifact://")
            .split("?")[0],
            access=access_for_test("system"),
        )
        assert "sha256:" + hashlib.sha256(archive).hexdigest() == (
            rebuilt["workspace"]["archiveDigest"]
        )


async def test_reused_capture_restores_exact_work_after_the_workspace_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture that adopted an earlier archive is as restorable as a built one."""

    import json
    import shutil

    from moonmind.workflows.temporal.runtime.checkpoint_restore import (
        ManagedCheckpointRestoreService,
    )

    def git(path: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(path), *args]
        ).decode().strip()

    remote = tmp_path / "remote"
    remote.mkdir()
    _git(remote, "init", "-q")
    (remote / "tracked.txt").write_text("base\n")
    _git(remote, "add", ".")
    _git(remote, "commit", "-qm", "baseline")
    repo = tmp_path / "agent-run-1" / "repo"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
    (repo / "candidate.txt").write_text("unpublished commit")
    _git(repo, "add", "candidate.txt")
    _git(repo, "commit", "-qm", "unpublished candidate")
    head = git(repo, "rev-parse", "HEAD")
    (repo / "tracked.txt").write_text("staged candidate")
    _git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_text("unstaged candidate")
    (repo / "untracked.bin").write_bytes(b"\x00\xff\x01")
    now = datetime.now(UTC)
    run_store = ManagedRunStore(tmp_path / "managed_runs")
    run_store.save(
        ManagedRunRecord(
            runId="agent-run-1", workflowId="wf-1", agentId="codex_cli",
            ownerRunId="run-1", logicalStepId="implement", executionOrdinal=1,
            runtimeId="codex_cli", status="completed", startedAt=now,
            finishedAt=now, workspacePath=str(repo),
        )
    )
    builds = _ArchiveBuilds(monkeypatch)
    async with _service(tmp_path) as (service, _store):
        service.link_artifact = AsyncMock()
        activities = TemporalAgentRuntimeActivities(
            run_store=run_store, artifact_service=service, client_adapter=object()
        )
        await _capture(activities, "capture-1")
        reused, _ = await _capture(activities, "capture-2")
        assert builds.count == 1
        workspace = reused["workspace"]
        checkpoint, _upload = await service.create(
            principal="system",
            content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
        )
        await service.write_complete(
            artifact_id=checkpoint.artifact_id,
            principal="system",
            payload=json.dumps(
                {
                    "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
                    "source": {
                        "workflowId": "wf-1", "runId": "run-1",
                        "logicalStepId": "implement", "executionOrdinal": 1,
                    },
                    "boundary": "after_execution",
                    "workspace": workspace,
                }
            ).encode(),
        )
        shutil.rmtree(repo)
        authority = tmp_path / "authority"
        restore = ManagedCheckpointRestoreService(
            authority_root=authority,
            artifact_service=service,
            repository_source_root=remote,
        )
        await restore.restore(
            {
                "schemaVersion": "v1",
                "recoveryIdentity": {
                    "workflowId": "recovery", "runId": "recovery-run",
                    "logicalStepId": "implement", "executionOrdinal": 2,
                },
                "source": {
                    "workflowId": "wf-1", "runId": "run-1",
                    "logicalStepId": "implement", "executionOrdinal": 1,
                    "checkpointRef": checkpoint.artifact_id,
                    "checkpointBoundary": "after_execution",
                    "sourceWorkspaceLocator": {
                        "kind": "managed_runtime", "runtimeId": "codex_cli",
                        "agentRunId": "agent-run-1", "relativePath": "repo",
                    },
                },
                "checkpoint": {
                    "kind": "worktree_archive",
                    "baseCommit": head,
                    "archiveRef": workspace["archiveRef"],
                    "archiveDigest": workspace["archiveDigest"],
                    "manifestRef": workspace["manifestRef"],
                    "manifestDigest": workspace["manifestDigest"],
                },
                "destination": {
                    "runtimeId": "codex_cli", "agentRunId": "new-run",
                    "repository": "MoonLadderStudios/MoonMind",
                    "relativePath": "repo",
                },
                "workspacePolicy": "restore_pre_execution",
                "resumePhase": "rerun_failed_step",
                "capabilitySetVersion": "runtime-execution-capabilities-v1",
                "capabilityDigest": "sha256:capability",
                "idempotencyKey": "restore-key",
            },
            access=access_for_test("system"),
        )

    restored = authority / "new-run" / "repo"
    assert git(restored, "rev-parse", "HEAD") == head
    assert (restored / "candidate.txt").read_text() == "unpublished commit"
    assert git(restored, "show", ":tracked.txt") == "staged candidate"
    assert (restored / "tracked.txt").read_text() == "unstaged candidate"
    assert (restored / "untracked.bin").read_bytes() == b"\x00\xff\x01"
