"""Repeated-repository storage workload, measured with and without #5656.

Runs one workload twice in separate roots: once with checkpoint content reuse,
the local store's remembered verification and the available-bytes pressure
floor disabled (the earlier behavior), once with all three enabled. The workload clones a synthetic repository into fresh
workspaces and covers a cold run, a same-step retry, a small-change
checkpoint, a warm fresh execution, concurrent captures, an archive read-back
restore and a cleanup window. Each phase records wall time, artifact-store
operations by caller, and block I/O sampled at its boundaries.

What this harness cannot see: it uses the local filesystem artifact store, so
S3/MinIO request costs and the backend's own idle and maintenance I/O are not
measured; the cleanup window's disk-usage reading is simulated, because
reserved filesystem blocks cannot be created without privileges.

Usage: python -m tools.benchmark_workflow_storage --output report.json
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import subprocess
import tarfile
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import Base
from moonmind.schemas.agent_runtime_models import ManagedRunRecord
from moonmind.workflows.executions.runtime_capabilities import (
    resolve_runtime_execution_capabilities,
)
from moonmind.workflows.temporal import activity_runtime
from moonmind.workflows.temporal.activity_runtime import TemporalAgentRuntimeActivities
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    LocalTemporalArtifactStore,
    TemporalArtifactRepository,
    TemporalArtifactService,
    TemporalArtifactStore,
)
from moonmind.workflows.temporal.runtime.cleanup import (
    DockerReferenceState,
    ManagedRuntimeCleanupConfig,
    ManagedRuntimeWorkspaceJanitor,
)
from moonmind.workflows.temporal.runtime.docker_storage_maintenance import (
    DiskUsageSnapshot,
)
from moonmind.workflows.temporal.runtime.managed_session_store import (
    ManagedSessionStore,
)
from moonmind.workflows.temporal.runtime.store import ManagedRunStore
from moonmind.workflows.temporal.runtime.workspace_locators import (
    SandboxWorkspaceRecord,
    SandboxWorkspaceRecordStore,
)
from moonmind.workflows.temporal.storage_io import storage_io_scope

_GIT = ["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid"]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run([*_GIT, *args], cwd=cwd, check=True, capture_output=True)


def _tree_bytes(path: Path) -> int:
    """Allocated bytes under ``path`` (benchmark accounting only)."""

    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_file() and not child.is_symlink():
                total += child.stat().st_blocks * 512
        except OSError:
            continue
    return total


def make_origin(root: Path, *, files: int, file_bytes: int, seed: int = 5656) -> Path:
    """A synthetic repository of incompressible files plus some text."""

    origin = root / "origin"
    origin.mkdir(parents=True)
    _git(origin, "init", "-q", "-b", "main")
    rng = random.Random(seed)
    for index in range(files):
        directory = origin / f"pkg{index % 16:02d}"
        directory.mkdir(exist_ok=True)
        if index % 4 == 0:
            (directory / f"module_{index}.py").write_text(
                "".join(f"VALUE_{index}_{line} = {line}\n" for line in range(64))
            )
        else:
            (directory / f"blob_{index}.bin").write_bytes(rng.randbytes(file_bytes))
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "synthetic base")
    return origin


class _Workload:
    def __init__(self, root: Path, origin: Path, *, reuse: bool) -> None:
        self.root = root
        self.origin = origin
        self.reuse = reuse
        self.phases: list[dict[str, Any]] = []
        self.run_store = ManagedRunStore(root / "managed_runs")
        self.sandbox = SandboxWorkspaceRecordStore(root)
        self.archive_builds = 0
        self.captures: dict[str, dict[str, Any]] = {}

    @contextmanager
    def phase(self, name: str, caller: str) -> Iterator[dict[str, Any]]:
        os.sync()
        record: dict[str, Any] = {"phase": name}
        started = time.perf_counter()
        builds = self.archive_builds
        with storage_io_scope(caller) as scope:
            yield record
            os.sync()
        record["seconds"] = round(time.perf_counter() - started, 4)
        record["archiveBuilds"] = self.archive_builds - builds
        record.update(scope.summary())
        self.phases.append(record)

    def clone(self, execution: str) -> Path:
        workspace_id = hashlib.sha256(execution.encode()).hexdigest()[:24]
        repo = self.root / "temporal_sandbox" / workspace_id / "repo"
        repo.parent.mkdir(parents=True)
        subprocess.run(
            ["git", "clone", "-q", "--single-branch", str(self.origin), str(repo)],
            check=True,
            capture_output=True,
        )
        self.sandbox.ensure(
            SandboxWorkspaceRecord(
                workspace_id=workspace_id,
                workflow_id=f"wf-{execution}",
                step_execution_id=f"wf-{execution}:step:1",
                relative_path="repo",
            )
        )
        self.sandbox.mark_ready(workspace_id, {"targetOwnerWorkflowId": f"wf-{execution}"})
        now = datetime.now(UTC)
        self.run_store.save(
            ManagedRunRecord(
                runId=f"agent-{execution}", workflowId=f"wf-{execution}",
                agentId="codex_cli", ownerRunId=f"run-{execution}",
                logicalStepId="implement", executionOrdinal=1,
                runtimeId="codex_cli", status="completed", startedAt=now,
                finishedAt=now, workspacePath=str(repo),
            )
        )
        return repo

    def request(self, execution: str, key: str) -> dict[str, Any]:
        return {
            "schemaVersion": "v1",
            "identity": {
                "workflowId": f"wf-{execution}", "runId": f"run-{execution}",
                "logicalStepId": "implement", "executionOrdinal": 1,
            },
            "boundary": "after_execution",
            "checkpointKind": "worktree_archive",
            "workspaceLocator": {
                "kind": "managed_runtime", "runtimeId": "codex_cli",
                "agentRunId": f"agent-{execution}", "relativePath": "repo",
            },
            "expectedRuntimeId": "codex_cli",
            "capabilitySetVersion": "runtime-execution-capabilities-v1",
            "capabilityDigest": resolve_runtime_execution_capabilities(
                "codex_cli"
            ).capability_digest,
            "artifactNamespace": "step-checkpoints/implement",
            "idempotencyKey": key,
            "capturePolicy": {
                "includeTracked": True, "includeUntracked": True,
                "includeIgnored": False,
                "redactionProfile": "managed-code-workspace-v1",
            },
        }


@asynccontextmanager
async def _artifact_sessions(root: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{root}/artifacts.db", future=True)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield maker
    finally:
        await engine.dispose()


@asynccontextmanager
async def _artifact_service(maker, root: Path):
    """One session per activity call, as each worker activity has."""

    async with maker() as session:
        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(root / "artifact_store"),
            # The local store has no multipart upload; S3 would split.
            direct_upload_max_bytes=1 << 30,
        )
        # Execution linkage needs canonical execution rows this harness does
        # not model; it is not storage I/O.
        service.link_artifact = AsyncMock()
        yield service


async def _run_mode(root: Path, origin: Path, *, reuse: bool) -> dict[str, Any]:
    root.mkdir(parents=True)
    work = _Workload(root, origin, reuse=reuse)
    original_open = activity_runtime.tarfile.open

    def counting_open(*args: Any, **kwargs: Any):
        if kwargs.get("mode") == "w":
            work.archive_builds += 1
        return original_open(*args, **kwargs)

    patches = [mock.patch.object(activity_runtime.tarfile, "open", counting_open)]
    if not reuse:
        patches += [
            mock.patch.object(
                activity_runtime, "_read_checkpoint_content", lambda *a, **k: None
            ),
            mock.patch.object(
                LocalTemporalArtifactStore,
                "object_matches",
                TemporalArtifactStore.object_matches,
            ),
            mock.patch.object(
                LocalTemporalArtifactStore,
                "_remember_digest",
                lambda *args, **kwargs: None,
            ),
        ]
    for patch in patches:
        patch.start()
    try:
        async with _artifact_sessions(root) as maker:

            async def capture(execution: str, key: str) -> dict[str, Any]:
                started = time.perf_counter()
                async with _artifact_service(maker, root) as service:
                    activities = TemporalAgentRuntimeActivities(
                        run_store=work.run_store,
                        artifact_service=service,
                        client_adapter=object(),
                    )
                    result = await activities.agent_runtime_capture_workspace_checkpoint(
                        work.request(execution, key)
                    )
                work.captures[key] = {
                    "seconds": round(time.perf_counter() - started, 4),
                    "archiveDigest": result["workspace"]["archiveDigest"],
                    "archiveRef": result["workspace"]["archiveRef"],
                    "archiveBytes": result["workspace"]["archiveBytes"],
                }
                return result

            with work.phase("cold_clone", "repo_clone"):
                repo_a = work.clone("a")
            with work.phase("cold_capture", "workflow_save"):
                await capture("a", "a-1")
            with work.phase("retry_capture_unchanged", "workflow_save"):
                await capture("a", "a-2")
            (repo_a / "pkg01" / "module_small_change.py").write_text("CHANGED = 1\n")
            with work.phase("small_change_capture", "workflow_save"):
                await capture("a", "a-3")
            with work.phase("warm_clone", "repo_clone"):
                repo_b = work.clone("b")
            with work.phase("warm_capture_unchanged", "workflow_save"):
                await capture("b", "b-1")
            (repo_b / "pkg02" / "module_concurrent.py").write_text("CONCURRENT = 1\n")
            with work.phase("concurrent_captures", "workflow_save"):
                await asyncio.gather(capture("a", "a-4"), capture("b", "b-2"))
            with work.phase("restore_read_back", "workflow_restore"):
                async with _artifact_service(maker, root) as service:
                    restored = await _restore(
                        service, work.captures["a-3"], root / "restore"
                    )
            cleanup = _cleanup_window(work, floor_enabled=reuse)
    finally:
        for patch in patches:
            patch.stop()
    retained = {
        "artifactStoreBytes": _tree_bytes(root / "artifact_store"),
        "workspaceBytes": _tree_bytes(root / "temporal_sandbox"),
    }
    retained["uniqueRetainedBytes"] = sum(retained.values())
    return {
        "mode": "after" if reuse else "before",
        "phases": work.phases,
        "captures": work.captures,
        "restore": restored,
        "cleanupWindow": cleanup,
        "retained": retained,
        "totals": _totals(work.phases),
    }


async def _restore(
    service: TemporalArtifactService, capture: dict[str, Any], destination: Path
) -> dict[str, Any]:
    """Read one archive back and extract it where no workspace exists."""

    started = time.perf_counter()
    artifact_id = str(capture["archiveRef"]).removeprefix("artifact://").split("?")[0]
    _meta, payload = await service.read(
        artifact_id=artifact_id,
        access=ArtifactAccessContext.for_service("system"),
    )
    if "sha256:" + hashlib.sha256(payload).hexdigest() != capture["archiveDigest"]:
        raise RuntimeError("restored archive digest mismatch")
    destination.mkdir(parents=True)
    with tarfile.open(fileobj=BytesIO(payload), mode="r:gz") as archive:
        archive.extractall(destination, filter="data")
    return {
        "seconds": round(time.perf_counter() - started, 4),
        "files": sum(1 for path in destination.rglob("*") if path.is_file()),
    }


def _cleanup_window(work: _Workload, *, floor_enabled: bool) -> dict[str, Any]:
    """Janitor pass after both executions close, on a reserved-block disk.

    Raw usage stays below the percent watermark while available bytes are
    below the floor, the case the earlier percent-only gate missed.
    """

    sandbox_root = work.root / "temporal_sandbox"
    recorded = datetime.now(UTC) - timedelta(days=2)
    for workspace in sandbox_root.iterdir():
        if workspace.name.startswith("."):
            continue
        work.sandbox.mark_saved(workspace.name, recorded_at=recorded)
    # Run records were only needed for capture authority.
    for record in (work.root / "managed_runs").glob("*.json"):
        record.unlink()
    old = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    store_root = work.sandbox.store_root
    for path in [
        sandbox_root,
        *sandbox_root.rglob("*"),
        store_root,
        *store_root.rglob("*"),
    ]:
        try:
            os.utime(path, (old, old), follow_symlinks=False)
        except OSError:
            continue
    workspace_bytes = _tree_bytes(sandbox_root)
    reserved = workspace_bytes * 2
    total = workspace_bytes * 20

    def usage(_path: Path) -> DiskUsageSnapshot:
        used = workspace_bytes * 15 + _tree_bytes(sandbox_root)
        return DiskUsageSnapshot(total=total, used=used, free=total - used - reserved)

    before = usage(sandbox_root)
    config = replace(
        ManagedRuntimeCleanupConfig(),
        lock_path=work.root / ".janitor.lock",
        runtime_store_root=work.root,
        artifact_root=work.root / "artifacts",
        pressure_free_floor_bytes=before.free + workspace_bytes // 2 if floor_enabled else 0,
        pressure_free_target_bytes=before.free + workspace_bytes if floor_enabled else 0,
    )
    started = time.perf_counter()
    with storage_io_scope("scheduled_cleanup") as scope:
        result = ManagedRuntimeWorkspaceJanitor(
            run_store=work.run_store,
            session_store=ManagedSessionStore(work.root / "managed_sessions"),
            config=config,
            docker_reference_provider=DockerReferenceState,
            closed_workflow_provider=lambda ids: {
                workflow_id: datetime.now(UTC) - timedelta(days=2)
                for workflow_id in ids
            },
            storage_usage_provider=usage,
        ).run()
    payload = result.to_dict()
    return {
        "seconds": round(time.perf_counter() - started, 4),
        "usagePercentBefore": payload.get("storageUsagePercentBefore"),
        "freeBytesBefore": payload.get("storageFreeBytesBefore"),
        "freeBytesAfter": payload.get("storageFreeBytesAfter"),
        "pressureEvictedRoots": payload["pressureEvictedRoots"],
        "relieved": payload.get("storagePressureRelieved"),
        "protections": payload.get("storagePressureProtections"),
        "simulatedDisk": {"total": total, "reserved": reserved},
        **scope.summary(),
    }


def _totals(phases: list[dict[str, Any]]) -> dict[str, int]:
    totals = {
        "storeReadBytes": 0,
        "storeWriteBytes": 0,
        "storeOperations": 0,
        "blockReadBytes": 0,
        "blockWriteBytes": 0,
        "blockOperations": 0,
        "ioWaitMicros": 0,
        "processReadBytes": 0,
        "processWriteBytes": 0,
        "processIoCalls": 0,
        "archiveBuilds": 0,
        "saveSeconds": 0.0,
    }
    for phase in phases:
        for operation, counts in phase["operations"].items():
            totals["storeOperations"] += counts["count"]
            if operation == "GET":
                totals["storeReadBytes"] += counts["bytes"]
            if operation == "PUT":
                totals["storeWriteBytes"] += counts["bytes"]
        block = phase.get("blockIo") or {}
        totals["blockReadBytes"] += block.get("readBytes", 0)
        totals["blockWriteBytes"] += block.get("writeBytes", 0)
        totals["blockOperations"] += block.get("readOps", 0) + block.get("writeOps", 0)
        totals["ioWaitMicros"] += block.get("ioWaitMicros", 0)
        totals["processReadBytes"] += block.get("processReadBytes", 0)
        totals["processWriteBytes"] += block.get("processWriteBytes", 0)
        totals["processIoCalls"] += block.get("processReadCalls", 0) + block.get(
            "processWriteCalls", 0
        )
        totals["archiveBuilds"] += phase["archiveBuilds"]
        if phase["caller"] == "workflow_save":
            totals["saveSeconds"] += phase["seconds"]
    totals["saveSeconds"] = round(totals["saveSeconds"], 4)
    return totals


async def run_benchmark(
    work_root: Path, *, files: int = 1200, file_bytes: int = 32 * 1024
) -> dict[str, Any]:
    origin = make_origin(work_root, files=files, file_bytes=file_bytes)
    before = await _run_mode(work_root / "before", origin, reuse=False)
    after = await _run_mode(work_root / "after", origin, reuse=True)
    return {
        "schemaVersion": "moonmind-storage-benchmark/v1",
        "workload": {"files": files, "fileBytes": file_bytes},
        "before": before,
        "after": after,
        "limitations": [
            (
                "Local filesystem artifact store: S3/MinIO requests and backend "
                "idle or maintenance I/O are not measured."
            ),
            (
                "Cleanup-window disk usage is simulated with reserved blocks; "
                "eviction and protections are the production janitor's."
            ),
            (
                "Block I/O is container-wide (cgroup io.stat), includes activity "
                "outside the workload, and misses reads served from page cache; "
                "process counters cover this process's read/write calls only, "
                "not git child processes."
            ),
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--files", type=int, default=1200)
    parser.add_argument("--file-bytes", type=int, default=32 * 1024)
    args = parser.parse_args(argv)
    args.work_root.mkdir(parents=True, exist_ok=True)
    report = asyncio.run(
        run_benchmark(args.work_root, files=args.files, file_bytes=args.file_bytes)
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
