from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import threading
from collections import Counter
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from moonmind.schemas.checkpoint_restore_models import (
    CheckpointRestoreError,
    ManagedWorkspaceRestoreRequest,
    SandboxRestoreDestination,
)
from moonmind.workflows.skills.artifact_store import InMemoryArtifactStore
from moonmind.workflows.temporal import activity_runtime as activity_runtime_module
from moonmind.workflows.temporal.activity_runtime import TemporalSandboxActivities
from moonmind.workflows.temporal.artifacts import ArtifactAccessContext
from moonmind.workflows.temporal.runtime.checkpoint_restore import (
    ManagedCheckpointRestoreService,
)
from tests.artifact_access import access_for_test


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox_destination", [False, True])
@pytest.mark.parametrize("excluded_skill", [False, True])
async def test_unpublished_head_restores_after_source_loss_with_owned_destination(tmp_path, sandbox_destination, excluded_skill):
    from moonmind.workflows.temporal.runtime.workspace_locators import (
        SandboxWorkspaceRecord,
        SandboxWorkspaceRecordStore,
    )

    remote, _ = _repo(tmp_path / "remote")
    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args]).decode().strip()
    (remote / "deleted.txt").write_text("remove me")
    if excluded_skill:
        excluded = remote / ".agents" / "skills" / "owned" / "SKILL.md"
        excluded.parent.mkdir(parents=True)
        excluded.write_text("repository-owned skill")
    git(remote, "add", ".")
    git(remote, "commit", "-m", "baseline")
    baseline = git(remote, "rev-parse", "HEAD")
    source = tmp_path / "temporal_sandbox" / "source"
    source.parent.mkdir()
    subprocess.run(["git", "clone", str(remote), str(source)], check=True, capture_output=True)
    git(source, "config", "user.email", "test@example.com")
    git(source, "config", "user.name", "Test")
    (source / "candidate.txt").write_text("unpublished commit")
    git(source, "add", "candidate.txt")
    git(source, "commit", "-m", "unpublished candidate")
    head = git(source, "rev-parse", "HEAD")
    (source / "deleted.txt").unlink()
    (source / "tracked.txt").write_text("staged candidate")
    git(source, "add", "-A")
    (source / "tracked.txt").write_text("subsequent unstaged candidate")
    (source / "partial.bin").write_bytes(b"\x00\xff\x01")
    git(source, "add", "partial.bin")
    (source / "partial.bin").write_bytes(b"\x00\xff\x02")
    (source / "untracked.bin").write_bytes(b"\x00\xff\x01")
    store = InMemoryArtifactStore()
    capture = await TemporalSandboxActivities(workspace_root=tmp_path, artifact_store=store).workspace_capture_checkpoint({
        "identity": {"workflowId": "source", "runId": "source-run", "logicalStepId": "implement", "executionOrdinal": 1},
        "boundary": "before_execution", "kind": "worktree_archive", "workspacePath": str(source),
        "artifactNamespace": "checkpoint", "idempotencyKey": "capture", "includeUntracked": True,
    })
    assert capture["workspace"]["baseCommit"] == head != baseline
    manifest = json.loads(store.get_bytes(capture["workspace"]["manifestRef"]))
    assert manifest["gitHistory"]["baselineCommit"] == baseline
    checkpoint_ref = store.put_bytes(json.dumps({
        "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
        "source": {"workflowId": "source", "runId": "source-run", "logicalStepId": "implement", "executionOrdinal": 1},
        "boundary": "before_execution", "workspace": capture["workspace"],
    }).encode(), content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1").artifact_ref
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=head)
    authority = tmp_path / "authority"
    restored = authority / "new-run" / "repo"
    if sandbox_destination:
        workspace_id = hashlib.sha256(b"recovery:implement-2").hexdigest()[:24]
        SandboxWorkspaceRecordStore(authority).ensure(SandboxWorkspaceRecord(workspace_id, "recovery", "implement-2", "repo"))
        request["destination"] = {"kind": "sandbox", "workspaceId": workspace_id, "stepExecutionId": "implement-2", "repository": "MoonLadderStudios/MoonMind"}
        restored = authority / "temporal_sandbox" / workspace_id / "repo"
    shutil.rmtree(source)
    assert git(remote, "rev-parse", "HEAD") == baseline
    service = ManagedCheckpointRestoreService(authority_root=authority, artifact_store=store, repository_source_root=remote)
    result = await service.restore(request, access=access_for_test("workflow:source"))
    assert git(restored, "rev-parse", "HEAD") == head
    assert (restored / "candidate.txt").read_text() == "unpublished commit"
    assert not (restored / "deleted.txt").exists()
    if excluded_skill:
        assert (restored / ".agents/skills/owned/SKILL.md").read_text() == "repository-owned skill"
    assert (restored / "untracked.bin").read_bytes() == b"\x00\xff\x01"
    assert git(restored, "diff", "--cached", "--name-only").splitlines() == ["deleted.txt", "partial.bin", "tracked.txt"]
    assert git(restored, "show", ":tracked.txt") == "staged candidate"
    assert (restored / "tracked.txt").read_text() == "subsequent unstaged candidate"
    staged_binary = subprocess.check_output(["git", "-C", str(restored), "show", ":partial.bin"])
    assert staged_binary == b"\x00\xff\x01"
    assert (restored / "partial.bin").read_bytes() == b"\x00\xff\x02"
    assert result["destinationWorkspaceLocator"]["kind"] == ("sandbox" if sandbox_destination else "managed_runtime")
    assert (
        await service.restore(request, access=access_for_test("workflow:source"))
        == result
    )
    shutil.rmtree(restored)
    await service.restore(request, access=access_for_test("workflow:source"))
    assert git(restored, "rev-parse", "HEAD") == head
    # Equal file bytes do not authorize adoption of a different Git candidate.
    git(restored, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "new candidate")
    with pytest.raises(CheckpointRestoreError, match="CHECKPOINT_RESTORE_IDEMPOTENCY_CONFLICT"):
        await service.restore(request, access=access_for_test("workflow:source"))


def _sha(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _repo(path: Path) -> tuple[Path, str]:
    path.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=path, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "tracked.txt").write_text("base\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "base"], cwd=path, check=True, capture_output=True
    )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=path, text=True
    ).strip()
    return path, commit


def test_history_baseline_cost_does_not_scale_with_remote_branch_count(
    tmp_path, monkeypatch
):
    """Clones with thousands of origin branches must stay within the budget."""
    from moonmind.workflows.temporal.runtime import checkpoint_history

    workspace, base = _repo(tmp_path / "source")
    git = partial(subprocess.run, cwd=workspace, check=True, capture_output=True)
    (workspace / "tracked.txt").write_text("published\n")
    git(["git", "commit", "-qam", "published"])
    published = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=workspace, text=True
    ).strip()
    git(["git", "update-ref", "refs/remotes/origin/main", published])
    git(["git", "update-ref", "refs/remotes/origin/old", base])
    (workspace / "tracked.txt").write_text("unpublished\n")
    git(["git", "commit", "-qam", "unpublished"])
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=workspace, text=True
    ).strip()
    original_popen = checkpoint_history.subprocess.Popen
    calls: list[list[str]] = []

    def count(command, *args, **kwargs):
        calls.append(command)
        return original_popen(command, *args, **kwargs)

    monkeypatch.setattr(checkpoint_history.subprocess, "Popen", count)

    def capture():
        calls.clear()
        _, evidence = checkpoint_history.capture_git_history(workspace, head)
        assert evidence["baselineCommit"] == published
        return len(calls)

    few = capture()
    # Distinct stale branch tips, as in a real long-lived clone.
    git(
        ["git", "fast-import", "--quiet"],
        input="".join(
            f"commit refs/remotes/origin/branch-{index}\n"
            "committer Test <test@example.com> 0 +0000\n"
            f"data {len(str(index))}\n{index}\nfrom {base}\n\n"
            for index in range(200)
        ).encode(),
    )
    assert capture() == few


def test_history_git_failures_distinguish_budget_from_git_errors(tmp_path, monkeypatch):
    import time

    from moonmind.workflows.temporal.runtime import checkpoint_history

    workspace, _ = _repo(tmp_path / "source")
    with pytest.raises(ValueError, match="git merge-base exited with status 128"):
        checkpoint_history._git(workspace, ["merge-base", "HEAD", "missing"])

    original_popen = checkpoint_history.subprocess.Popen
    monkeypatch.setattr(
        checkpoint_history.subprocess,
        "Popen",
        lambda _command, **kwargs: original_popen(["sleep", "30"], **kwargs),
    )
    with pytest.raises(
        ValueError, match="exhausted its capture budget during git rev-list"
    ):
        checkpoint_history._git(
            workspace, ["rev-list", "HEAD"], deadline=time.monotonic() + 0.2
        )


def test_index_capture_scans_binary_index_bytes_before_export(tmp_path):
    from moonmind.workflows.temporal.runtime.checkpoint_history import (
        capture_git_index_patch,
    )

    workspace, head = _repo(tmp_path / "source")
    secret_file = workspace / "binary.bin"
    secret_file.write_bytes(b"\x00api_key=fixture-private-value\n")
    subprocess.run(["git", "-C", str(workspace), "add", "binary.bin"], check=True)
    secret_file.write_bytes(b"\x00redacted working copy\n")
    with pytest.raises(ValueError, match="index failed export secret scanning"):
        capture_git_index_patch(workspace, head)


@pytest.mark.asyncio
async def test_restore_preserves_authorized_index_after_export_policy_changes(
    tmp_path, monkeypatch
):
    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.security, "high_security_mode", False)
    source, _ = _repo(tmp_path / "temporal_sandbox" / "source")
    fixture_content = "api_key = synthetic-checkpoint-fixture\n"
    (source / "history.txt").write_text(fixture_content)
    subprocess.run(["git", "-C", str(source), "add", "history.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(source), "commit", "-qm", "unpublished fixture"], check=True
    )
    base = subprocess.check_output(
        ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
    ).strip()
    (source / "tracked.txt").write_text(fixture_content)
    subprocess.run(["git", "-C", str(source), "add", "tracked.txt"], check=True)
    (source / "tracked.txt").write_text("safe worktree\n")
    store = InMemoryArtifactStore()
    capture = await TemporalSandboxActivities(
        workspace_root=tmp_path, artifact_store=store
    ).workspace_capture_checkpoint(
        {
            "identity": {
                "workflowId": "source",
                "runId": "source-run",
                "logicalStepId": "implement",
                "executionOrdinal": 1,
            },
            "boundary": "before_execution",
            "kind": "worktree_archive",
            "workspacePath": str(source),
            "artifactNamespace": "checkpoint",
            "idempotencyKey": "capture",
            "includeUntracked": True,
        }
    )
    assert capture["status"] == "captured"
    checkpoint_ref = store.put_bytes(
        json.dumps(
            {
                "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
                "source": {
                    "workflowId": "source",
                    "runId": "source-run",
                    "logicalStepId": "implement",
                    "executionOrdinal": 1,
                },
                "boundary": "before_execution",
                "workspace": capture["workspace"],
            }
        ).encode(),
        content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
    ).artifact_ref
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=base)
    monkeypatch.setattr(settings.security, "high_security_mode", True)
    shutil.rmtree(source)
    authority = tmp_path / "authority"
    service = ManagedCheckpointRestoreService(
        authority_root=authority, artifact_store=store, repository_source_root=source
    )
    result = await service.restore(request, access=access_for_test("workflow:source"))
    assert (
        await service.restore(request, access=access_for_test("workflow:source"))
        == result
    )
    restored = authority / "new-run" / "repo"
    index_content = subprocess.check_output(
        ["git", "-C", str(restored), "show", ":tracked.txt"], text=True
    )
    assert index_content == fixture_content
    assert (restored / "tracked.txt").read_text() == "safe worktree\n"
    assert (restored / "history.txt").read_text() == fixture_content


def _request(
    *, checkpoint_ref: str, capture: dict, base: str, key: str = "restore-key"
) -> dict:
    workspace = capture["workspace"]
    return {
        "schemaVersion": "v1",
        "recoveryIdentity": {
            "workflowId": "recovery",
            "runId": "recovery-run",
            "logicalStepId": "implement",
            "executionOrdinal": 2,
        },
        "source": {
            "workflowId": "source",
            "runId": "source-run",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
            "checkpointRef": checkpoint_ref,
            "checkpointBoundary": "before_execution",
            "sourceWorkspaceLocator": {
                "kind": "managed_runtime",
                "runtimeId": "codex_cli",
                "agentRunId": "old-run",
                "relativePath": "repo",
            },
        },
        "checkpoint": {
            "kind": "worktree_archive",
            "baseCommit": base,
            "archiveRef": workspace["archiveRef"],
            "archiveDigest": workspace["archiveDigest"],
            "manifestRef": workspace["manifestRef"],
            "manifestDigest": workspace["manifestDigest"],
        },
        "destination": {
            "runtimeId": "codex_cli",
            "agentRunId": "new-run",
            "repository": "MoonLadderStudios/MoonMind",
            "relativePath": "repo",
        },
        "workspacePolicy": "restore_pre_execution",
        "resumePhase": "rerun_failed_step",
        "capabilitySetVersion": "runtime-execution-capabilities-v1",
        "capabilityDigest": "sha256:capability",
        "idempotencyKey": key,
    }


@pytest.mark.asyncio
async def test_sandbox_capture_trusts_only_the_resolved_workspace_for_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, base = _repo(tmp_path / "temporal_sandbox" / "source")
    resolved_source = str(source.resolve())
    expected_prefix = [
        "git",
        "-c",
        f"safe.directory={resolved_source}",
        "-C",
        resolved_source,
    ]
    commands: list[list[str]] = []
    checkpoint_commands: list[list[str]] = []
    from moonmind.workflows.temporal.runtime import checkpoint_history

    original_popen = checkpoint_history.subprocess.Popen

    def enforce_history_directory(command, *args, **kwargs):
        normalized = [str(part) for part in command]
        if normalized[0] == "git":
            assert normalized[:6] == [
                "git",
                "--literal-pathspecs",
                *expected_prefix[1:],
            ]
            checkpoint_commands.append(normalized)
        return original_popen(command, *args, **kwargs)

    async def enforce_safe_directory(command, **_kwargs):
        normalized = [str(part) for part in command]
        commands.append(normalized)
        if normalized[: len(expected_prefix)] != expected_prefix:
            raise RuntimeError(
                f"fatal: detected dubious ownership in repository at '{resolved_source}'"
            )
        operation = normalized[len(expected_prefix) :]
        if operation[:2] == ["rev-parse", "HEAD"]:
            return activity_runtime_module.CmdRes(f"{base}\n".encode())
        if operation == ["branch", "--show-current"]:
            return activity_runtime_module.CmdRes(b"saved-branch\n")
        if operation[0] == "status":
            return activity_runtime_module.CmdRes(b"")
        if operation[0] == "ls-files":
            return activity_runtime_module.CmdRes(b"tracked.txt\0")
        raise AssertionError(f"unexpected git command: {operation}")

    monkeypatch.setattr(activity_runtime_module, "_run_command", enforce_safe_directory)
    monkeypatch.setattr(
        checkpoint_history.subprocess, "Popen", enforce_history_directory
    )
    sandbox = TemporalSandboxActivities(
        workspace_root=tmp_path,
        artifact_store=InMemoryArtifactStore(),
    )

    capture = await sandbox.workspace_capture_checkpoint(
        {
            "identity": {
                "workflowId": "source",
                "runId": "source-run",
                "logicalStepId": "implement",
                "executionOrdinal": 1,
            },
            "boundary": "after_execution",
            "kind": "worktree_archive",
            "workspacePath": resolved_source,
            "artifactNamespace": "checkpoint",
            "idempotencyKey": "capture-safe-directory",
            "baseCommit": base,
        }
    )

    assert capture["status"] == "captured"
    operations = {command[len(expected_prefix)] for command in commands}
    operations.update(command[6] for command in checkpoint_commands)
    assert {"rev-parse", "status", "ls-files"} <= operations
    assert all(command[: len(expected_prefix)] == expected_prefix for command in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_kind", ["workspace_copy", "archive"])
async def test_sandbox_workspace_restore_keeps_the_worker_loop_serviceable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_kind: str
) -> None:
    """Tree copies and archive extraction must not stall the shared worker loop."""

    sandbox = tmp_path / "temporal_sandbox"
    source = sandbox / "source"
    source.mkdir(parents=True)
    (source / "saved-work.txt").write_text("restored")
    target = sandbox / "target"
    target.mkdir()
    (target / "stale.txt").write_text("stale")
    activities = TemporalSandboxActivities(workspace_root=tmp_path)
    held = threading.Event()
    released = threading.Event()
    released_while_loop_ran: list[bool] = []

    def _hold() -> None:
        held.set()
        # Only a coroutine on the activity's event loop releases the work;
        # a loop blocked on it waits out the timeout.
        released_while_loop_ran.append(released.wait(timeout=5))

    if restore_kind == "workspace_copy":
        real_copytree = shutil.copytree

        def _slow_copytree(*args, **kwargs):
            _hold()
            return real_copytree(*args, **kwargs)

        monkeypatch.setattr(activity_runtime_module.shutil, "copytree", _slow_copytree)
        workspace_payload = {
            "kind": "ephemeral_workspace_ref",
            "workspaceRef": str(source),
        }
    else:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(source / "saved-work.txt", arcname="saved-work.txt")
        archive_bytes = buffer.getvalue()

        async def _read_checkpoint_bytes(_artifact_ref: str) -> bytes:
            return archive_bytes

        real_extractall = tarfile.TarFile.extractall

        def _slow_extractall(self, *args, **kwargs):
            _hold()
            return real_extractall(self, *args, **kwargs)

        monkeypatch.setattr(activities, "_read_checkpoint_bytes", _read_checkpoint_bytes)
        monkeypatch.setattr(tarfile.TarFile, "extractall", _slow_extractall)
        workspace_payload = {
            "kind": "worktree_archive",
            "archiveRef": "artifact://checkpoint-archive",
        }

    async def _concurrent_activity() -> None:
        while not held.is_set():
            await asyncio.sleep(0.005)
        released.set()

    await asyncio.wait_for(
        asyncio.gather(
            activities._apply_workspace_policy_to_target(
                "restore_pre_execution", workspace_payload, target
            ),
            _concurrent_activity(),
        ),
        timeout=30,
    )

    assert released_while_loop_ran == [True]
    assert (target / "saved-work.txt").read_text() == "restored"
    assert not (target / "stale.txt").exists()


@pytest.mark.asyncio
async def test_cold_restore_survives_source_deletion_and_is_idempotent(
    tmp_path: Path,
) -> None:
    store = InMemoryArtifactStore()
    source, base = _repo(tmp_path / "temporal_sandbox" / "source")
    (source / "tracked.txt").write_text("changed\n")
    (source / "binary.bin").write_bytes(b"\x00\xff\x10")
    (source / "run.sh").write_text("#!/bin/sh\n")
    (source / "run.sh").chmod(0o755)
    (source / "safe-link").symlink_to("tracked.txt")
    sandbox = TemporalSandboxActivities(workspace_root=tmp_path, artifact_store=store)
    capture = await sandbox.workspace_capture_checkpoint(
        {
            "identity": {
                "workflowId": "source",
                "runId": "source-run",
                "logicalStepId": "implement",
                "executionOrdinal": 1,
            },
            "boundary": "before_execution",
            "kind": "worktree_archive",
            "workspacePath": str(source),
            "artifactNamespace": "checkpoint",
            "idempotencyKey": "capture",
            "includeUntracked": True,
            "baseCommit": base,
        }
    )
    assert capture["workspace"]["workspaceIdentityDigest"].startswith("sha256:")
    assert capture["workspace"]["workspaceDigest"].startswith("sha256:")
    checkpoint = {
        "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
        "source": {
            "workflowId": "source",
            "runId": "source-run",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
        },
        "boundary": "before_execution",
        "workspace": capture["workspace"],
    }
    checkpoint_ref = store.put_bytes(
        json.dumps(checkpoint).encode(),
        content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
    ).artifact_ref
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=base)
    source.rename(tmp_path / "source-destroyed")
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority",
        artifact_store=store,
        repository_source_root=tmp_path / "source-destroyed",
    )

    first, second = await asyncio.gather(
        service.restore(request, access=access_for_test("workflow:source")),
        service.restore(request, access=access_for_test("workflow:source")),
    )

    restored = tmp_path / "authority" / "new-run" / "repo"
    assert first == second
    assert first["destinationWorkspaceLocator"]["agentRunId"] == "new-run"
    assert (restored / "tracked.txt").read_text() == "changed\n"
    assert (restored / "binary.bin").read_bytes() == b"\x00\xff\x10"
    assert (restored / "run.sh").stat().st_mode & 0o111
    assert (restored / "safe-link").readlink() == Path("tracked.txt")
    service.assert_ready_for_launch(
        agent_run_id="new-run",
        checkpoint_ref=checkpoint_ref,
        capability_digest="sha256:capability",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox_without_origin,invalid_origin", [(False, False), (True, False), (True, True)])
async def test_self_contained_cold_restore_needs_no_source_credential_or_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox_without_origin, invalid_origin
) -> None:
    """A checkpoint without an origin baseline restores with no credential.

    Its bundle carries every object, so the restore needs neither the original
    host, a repository clone, nor any repository credential lookup (#4003).
    """

    from moonmind.workflows.temporal.runtime import checkpoint_restore

    async def no_source_credential(*_args, **_kwargs):
        raise AssertionError("self-contained restore must not look up a credential")

    monkeypatch.setattr(
        checkpoint_restore, "resolve_admitted_git_read", no_source_credential
    )
    store = InMemoryArtifactStore()
    source, _ = _repo(tmp_path / "temporal_sandbox" / "source")
    (source / "candidate.txt").write_text("unpublished\n")
    subprocess.run(["git", "add", "candidate.txt"], cwd=source, check=True)
    subprocess.run(
        ["git", "commit", "-m", "candidate"], cwd=source, check=True, capture_output=True
    )
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=source, text=True
    ).strip()
    (source / "tracked.txt").write_text("unsaved edit\n")
    capture = await TemporalSandboxActivities(
        workspace_root=tmp_path, artifact_store=store
    ).workspace_capture_checkpoint(
        {
            "identity": {
                "workflowId": "source",
                "runId": "source-run",
                "logicalStepId": "implement",
                "executionOrdinal": 1,
            },
            "boundary": "before_execution",
            "kind": "worktree_archive",
            "workspacePath": str(source),
            "artifactNamespace": "checkpoint",
            "idempotencyKey": "capture",
            "includeUntracked": True,
        }
    )
    manifest = json.loads(store.get_bytes(capture["workspace"]["manifestRef"]))
    assert manifest["gitHistory"]["requiresSourceObjects"] is False
    checkpoint_ref = store.put_bytes(
        json.dumps(
            {
                "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
                "source": {
                    "workflowId": "source",
                    "runId": "source-run",
                    "logicalStepId": "implement",
                    "executionOrdinal": 1,
                },
                "boundary": "before_execution",
                "workspace": capture["workspace"],
            }
        ).encode(),
        content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
    ).artifact_ref
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=head)
    shutil.rmtree(source)
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority", artifact_store=store
    )
    if sandbox_without_origin:
        from moonmind.workflows.temporal.runtime.workspace_locators import (
            SandboxWorkspaceRecord,
            SandboxWorkspaceRecordStore,
        )

        workspace_id = hashlib.sha256(b"recovery:implement-2").hexdigest()[:24]
        SandboxWorkspaceRecordStore(service.root).ensure(SandboxWorkspaceRecord(workspace_id, "recovery", "implement-2", "repo"))
        request["destination"] = {"kind": "sandbox", "workspaceId": workspace_id, "stepExecutionId": "implement-2"}
        if invalid_origin:
            request["destination"].update(repository="acme/repo", repositoryIdentity={
                "endpoint": "https://github.com", "displayName": "acme/repo",
                "canonicalRemote": "https://other.example.test/acme/repo.git",
            })
            with pytest.raises(CheckpointRestoreError, match="admitted repository remote is unsafe"):
                await service.restore(request, access=access_for_test("workflow:source"))
            return

    await service.restore(request, access=access_for_test("workflow:source"))

    restored = tmp_path / "authority" / "new-run" / "repo"
    if sandbox_without_origin:
        restored = service.root / "temporal_sandbox" / workspace_id / "repo"
        remotes = subprocess.check_output(["git", "remote"], cwd=restored)
        assert not remotes
    restored_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=restored, text=True
    ).strip()
    assert restored_head == head
    assert (restored / "candidate.txt").read_text() == "unpublished\n"
    assert (restored / "tracked.txt").read_text() == "unsaved edit\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("authority", "expected_token"),
    [
        ("recorded_connection", "synthetic-selected-pat"),
        ("frozen_plan", "synthetic-selected-pat"),
        ("frozen_anonymous", None),
        ("conflicting_target", "unavailable"),
        ("missing_repository", "unavailable"),
    ],
)
async def test_cold_restore_needing_origin_objects_uses_source_run_admitted_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authority, expected_token
) -> None:
    """Origin objects come through the source run's admitted connection (#4003).

    The source run selected ``repository-connection:pat-b`` (or explicit
    anonymous access). The cold restore clones with exactly that authority:
    neither the deployment default connection nor an ambient token is read,
    and an unavailable selection fails closed before any clone.
    """

    from moonmind.auth import github_credentials
    from moonmind.workflows.temporal.runtime import (
        checkpoint_restore,
        managed_api_key_resolve,
    )
    from tests.unit.workflows.adapters.test_github_service_admitted_operations import (
        _record_authority,
    )

    async def no_default_credential(*_args, **_kwargs):
        raise AssertionError("cold restore must not read the default credential")

    for module, name in (
        (managed_api_key_resolve, "resolve_default_github_connection_credential"),
        (managed_api_key_resolve, "resolve_github_token_for_launch"),
        (github_credentials, "resolve_deployment_github_credential"),
        (github_credentials, "resolve_github_credential"),
    ):
        monkeypatch.setattr(module, name, no_default_credential, raising=False)
    engine, reads = await _record_authority(
        monkeypatch,
        tmp_path,
        admitted_operations=(
            ("read",) if authority in {"frozen_plan", "frozen_anonymous"} else None
        ),
        anonymous=authority == "frozen_anonymous",
        recorded_repository=(
            "acme/other" if authority == "conflicting_target" else "acme/repo"
        ),
    )
    # The admitted remote is GitHub; route it to the local origin so the test
    # observes which credential the clone receives without network access.
    remote, base = _repo(tmp_path / "origin")
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f'[url "{remote}"]\n\tinsteadOf = https://github.com/acme/repo.git\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    clone_tokens: list[tuple[str | None, str]] = []
    real_environment = checkpoint_restore.build_github_token_git_environment

    def record_environment(token, **kwargs):
        clone_tokens.append((token, kwargs.get("host", "github.com")))
        return real_environment(token, **kwargs)

    monkeypatch.setattr(
        checkpoint_restore, "build_github_token_git_environment", record_environment
    )
    store = InMemoryArtifactStore()
    source = tmp_path / "temporal_sandbox" / "source"
    source.parent.mkdir()
    subprocess.run(
        ["git", "clone", str(remote), str(source)], check=True, capture_output=True
    )
    (source / "tracked.txt").write_text("saved edit\n")
    identity = {
        "workflowId": "mm:run-b",
        "runId": "run-0",
        "logicalStepId": "implement",
        "executionOrdinal": 1,
    }
    capture = await TemporalSandboxActivities(
        workspace_root=tmp_path, artifact_store=store
    ).workspace_capture_checkpoint(
        {
            "identity": identity,
            "boundary": "before_execution",
            "kind": "worktree_archive",
            "workspacePath": str(source),
            "artifactNamespace": "checkpoint",
            "idempotencyKey": "capture",
            "includeUntracked": True,
            "baseCommit": base,
        }
    )
    manifest = json.loads(store.get_bytes(capture["workspace"]["manifestRef"]))
    assert (manifest.get("gitHistory") or {}).get("requiresSourceObjects") is not False
    checkpoint_ref = store.put_bytes(
        json.dumps(
            {
                "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
                "source": identity,
                "boundary": "before_execution",
                "workspace": capture["workspace"],
            }
        ).encode(),
        content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
    ).artifact_ref
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=base)
    request["source"].update(identity)
    request["destination"]["repository"] = "acme/repo"
    shutil.rmtree(source)
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority", artifact_store=store
    )

    if authority == "missing_repository":
        from moonmind.workflows.temporal.runtime.workspace_locators import (
            SandboxWorkspaceRecord,
            SandboxWorkspaceRecordStore,
        )

        workspace_id = hashlib.sha256(b"recovery:implement-2").hexdigest()[:24]
        SandboxWorkspaceRecordStore(service.root).ensure(SandboxWorkspaceRecord(workspace_id, "recovery", "implement-2", "repo"))
        request["destination"] = {"kind": "sandbox", "workspaceId": workspace_id, "stepExecutionId": "implement-2"}

    try:
        if expected_token == "unavailable":
            with pytest.raises(
                CheckpointRestoreError, match="CHECKPOINT_REPOSITORY_UNAVAILABLE"
            ):
                await service.restore(
                    request, access=access_for_test("workflow:source")
                )
            assert reads == [] and clone_tokens == []
            return
        await service.restore(request, access=access_for_test("workflow:source"))
    finally:
        await engine.dispose()

    restored = tmp_path / "authority" / "new-run" / "repo"
    assert (restored / "tracked.txt").read_text() == "saved edit\n"
    if expected_token is None:
        assert reads == [] and clone_tokens == []
    else:
        assert reads == ["env://SYNTHETIC_PAT"]
        assert clone_tokens == [(expected_token, "github.com")]


def test_historical_sandbox_restore_keeps_its_receipt_identity():
    destination = {
        "kind": "sandbox",
        "workspaceId": "saved-work",
        "relativePath": "repo",
        "repository": "acme/repo",
        "stepExecutionId": "restore-step",
    }
    decoded = SandboxRestoreDestination.model_validate(destination)
    assert decoded.model_dump(mode="json", by_alias=True) == destination


@pytest.mark.parametrize("repository", [None, "acme/other"])
def test_restore_repository_identity_cannot_change_the_selected_repository(repository):
    with pytest.raises(ValidationError, match="repository identity"):
        SandboxRestoreDestination.model_validate(
            {
                "kind": "sandbox",
                "workspaceId": "saved-work",
                "stepExecutionId": "restore-step",
                "repository": repository,
                "repositoryIdentity": {
                    "endpoint": "https://github.enterprise.test",
                    "canonicalRemote": "https://github.enterprise.test/acme/repo.git",
                    "displayName": "acme/repo",
                },
            }
        )


def test_restore_contract_rejects_reused_identity_and_arbitrary_destination_path() -> (
    None
):
    base = {
        "schemaVersion": "v1",
        "recoveryIdentity": {
            "workflowId": "same",
            "runId": "same",
            "logicalStepId": "x",
            "executionOrdinal": 1,
        },
        "source": {
            "workflowId": "same",
            "runId": "same",
            "logicalStepId": "x",
            "executionOrdinal": 1,
            "checkpointRef": "a",
            "checkpointBoundary": "before_execution",
        },
        "checkpoint": {
            "kind": "worktree_archive",
            "baseCommit": "a",
            "archiveRef": "a",
            "archiveDigest": "sha256:" + "0" * 64,
            "manifestRef": "m",
            "manifestDigest": "sha256:" + "0" * 64,
        },
        "destination": {
            "runtimeId": "codex_cli",
            "agentRunId": "new",
            "repository": "owner/repo",
            "relativePath": "/tmp",
        },
        "workspacePolicy": "restore_pre_execution",
        "resumePhase": "rerun_failed_step",
        "capabilitySetVersion": "v1",
        "capabilityDigest": "d",
        "idempotencyKey": "k",
    }
    with pytest.raises(ValidationError):
        ManagedWorkspaceRestoreRequest.model_validate(base)


@pytest.mark.parametrize("fault", [None, "same-step", "same-workspace", "publication-phase", "managed-destination", "pre-execution"])
@pytest.mark.parametrize("boundary", ["after_execution", "before_publication"])
def test_step_input_restore_requires_a_distinct_sandbox_step(fault, boundary):
    request = _request(checkpoint_ref="checkpoint", capture={"workspace": {
        "archiveRef": "archive", "archiveDigest": "sha256:" + "0" * 64,
        "manifestRef": "manifest", "manifestDigest": "sha256:" + "1" * 64,
    }}, base="a" * 40)
    request["source"].update(workflowId="recovery", runId="recovery-run", checkpointBoundary=boundary, sourceWorkspaceLocator={
        "kind": "sandbox", "workspaceId": "source-step", "relativePath": "repo",
    })
    request["destination"] = {"kind": "sandbox", "workspaceId": "destination-step", "relativePath": "repo", "stepExecutionId": "recovery:recovery-run:implement:execution:2", "repository": "MoonLadderStudios/MoonMind"}
    request["workspacePolicy"] = "restore_step_input"
    if fault == "same-step":
        request["recoveryIdentity"]["executionOrdinal"] = 1
    elif fault == "same-workspace":
        request["destination"]["workspaceId"] = "source-step"
    elif fault == "publication-phase":
        request["resumePhase"] = "resume_publication"
    elif fault == "managed-destination":
        request["destination"] = {"runtimeId": "codex_cli", "agentRunId": "new-run", "repository": "MoonLadderStudios/MoonMind"}
    elif fault == "pre-execution":
        request["source"]["checkpointBoundary"] = "before_execution"
    if fault:
        with pytest.raises(ValidationError):
            ManagedWorkspaceRestoreRequest.model_validate(request)
    else:
        assert ManagedWorkspaceRestoreRequest.model_validate(request).workspace_policy == "restore_step_input"


def test_secure_extractor_rejects_traversal_special_files_and_unsafe_symlink(
    tmp_path: Path,
) -> None:
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=InMemoryArtifactStore()
    )
    cases = [
        ("../escape", tarfile.REGTYPE, ""),
        (".", tarfile.REGTYPE, ""),
        ("fifo", tarfile.FIFOTYPE, ""),
        ("link", tarfile.SYMTYPE, "../../escape"),
    ]
    for name, kind, link in cases:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = link
            archive.addfile(info, io.BytesIO(b"") if kind == tarfile.REGTYPE else None)
        manifest = {
            "entries": [
                {
                    "path": name,
                    "type": "symlink" if kind == tarfile.SYMTYPE else "file",
                    "target": link,
                    "digest": _sha(b""),
                    "mode": "0644",
                }
            ]
        }
        with pytest.raises(CheckpointRestoreError):
            service._extract(
                output.getvalue(), tmp_path / f"stage-{len(name)}", manifest
            )


def test_secure_extractor_enforces_limits_and_stable_failure_envelope(
    tmp_path: Path,
) -> None:
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=InMemoryArtifactStore()
    )
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        info = tarfile.TarInfo("large.bin")
        info.size = 4
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(b"data"))
    manifest = {
        "entries": [{
            "path": "large.bin", "type": "file", "digest": _sha(b"data"),
            "mode": "0644", "bytes": 4,
        }]
    }
    with pytest.raises(CheckpointRestoreError) as raised:
        service._extract(
            output.getvalue(), tmp_path / "stage-limit", manifest,
            max_entries=1, max_bytes=3,
        )
    assert raised.value.code == "CHECKPOINT_RESTORE_LIMIT_EXCEEDED"
    assert raised.value.failure_envelope["failureClass"] == "recovery_restoration"
    assert raised.value.failure_envelope["retryRecommendation"] == "do_not_retry"


@pytest.mark.asyncio
async def test_restore_rejects_incompatible_artifact_content_type(tmp_path: Path) -> None:
    store = InMemoryArtifactStore()
    checkpoint_ref = store.put_bytes(b"{}", content_type="application/json").artifact_ref
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority", artifact_store=store
    )
    capture = {"workspace": {
        "archiveRef": "artifact://archive", "archiveDigest": "sha256:" + "0" * 64,
        "manifestRef": "artifact://manifest", "manifestDigest": "sha256:" + "0" * 64,
    }}
    with pytest.raises(CheckpointRestoreError) as raised:
        await service.restore(
            _request(checkpoint_ref=checkpoint_ref, capture=capture, base="a"),
            access=access_for_test("workflow:source"),
        )
    assert raised.value.code == "CHECKPOINT_ARTIFACT_CONTENT_TYPE_MISMATCH"


@pytest.mark.asyncio
async def test_restore_rejects_digest_mismatch_and_idempotency_drift(
    tmp_path: Path,
) -> None:
    store = InMemoryArtifactStore()
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority", artifact_store=store
    )
    archive = store.put_bytes(
        b"bad", content_type="application/vnd.moonmind.worktree-archive"
    ).artifact_ref
    manifest = store.put_bytes(b"{}", content_type="application/json").artifact_ref
    capture = {
        "workspace": {
            "archiveRef": archive,
            "archiveDigest": _sha(b"expected"),
            "manifestRef": manifest,
            "manifestDigest": _sha(b"{}"),
        }
    }
    checkpoint_ref = store.put_bytes(
        json.dumps(
            {
                "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
                "source": {
                    "workflowId": "source",
                    "runId": "source-run",
                    "logicalStepId": "implement",
                    "executionOrdinal": 1,
                },
                "boundary": "before_execution",
                "workspace": {
                    **capture["workspace"],
                    "kind": "worktree_archive",
                    "baseCommit": "deadbeef",
                },
            }
        ).encode(),
        content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
    ).artifact_ref
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base="deadbeef")
    with pytest.raises(CheckpointRestoreError, match="CHECKPOINT_ARCHIVE_CORRUPTED"):
        await service.restore(request, access=access_for_test("workflow:source"))
    drift = dict(request)
    drift["capabilityDigest"] = "changed"
    with pytest.raises(
        CheckpointRestoreError, match="CHECKPOINT_RESTORE_IDEMPOTENCY_CONFLICT"
    ):
        await service.restore(drift, access=access_for_test("workflow:source"))


def _repo_with(path: Path, files: dict[str, str]) -> tuple[Path, str]:
    path.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=path, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    for name, contents in files.items():
        (path / name).write_text(contents)
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "base"], cwd=path, check=True, capture_output=True
    )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=path, text=True
    ).strip()
    return path, commit


async def _capture_ref(
    tmp_path: Path, store: InMemoryArtifactStore, source: Path, base: str
) -> tuple[str, dict]:
    sandbox = TemporalSandboxActivities(workspace_root=tmp_path, artifact_store=store)
    capture = await sandbox.workspace_capture_checkpoint(
        {
            "identity": {
                "workflowId": "source",
                "runId": "source-run",
                "logicalStepId": "implement",
                "executionOrdinal": 1,
            },
            "boundary": "before_execution",
            "kind": "worktree_archive",
            "workspacePath": str(source),
            "artifactNamespace": "checkpoint",
            "idempotencyKey": "capture",
            "baseCommit": base,
        }
    )
    checkpoint = {
        "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
        "source": {
            "workflowId": "source",
            "runId": "source-run",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
        },
        "boundary": "before_execution",
        "workspace": capture["workspace"],
    }
    checkpoint_ref = store.put_bytes(
        json.dumps(checkpoint).encode(),
        content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
    ).artifact_ref
    return checkpoint_ref, capture


@pytest.mark.asyncio
async def test_cold_restore_keeps_worker_responsive_during_clone_and_verification(
    tmp_path, monkeypatch
):
    origin, base = _repo(tmp_path / "origin")
    source = tmp_path / "temporal_sandbox/source"
    source.parent.mkdir()
    await asyncio.to_thread(
        subprocess.run, ["git", "clone", str(origin), str(source)], check=True
    )
    (source / "tracked.txt").write_text("saved edit\n")
    store = InMemoryArtifactStore()
    ref, capture = await _capture_ref(tmp_path, store, source, base)
    request = _request(checkpoint_ref=ref, capture=capture, base=base)
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=store, repository_source_root=origin
    )
    loop = asyncio.get_running_loop()
    observed = set()

    def check_progress(operation, call, *args, **kwargs):
        heartbeat = threading.Event()
        loop.call_soon_threadsafe(heartbeat.set)
        assert heartbeat.wait(timeout=3), f"{operation} blocked the worker loop"
        observed.add(operation)
        return call(*args, **kwargs)

    run = subprocess.run

    def run_git(command, **kwargs):
        return check_progress(command[1], run, command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_git)
    monkeypatch.setattr(
        service, "_extract", partial(check_progress, "extract", service._extract)
    )
    first = await service.restore(request, access=access_for_test("workflow:source"))
    assert {"clone", "extract", "status"} <= observed
    assert (tmp_path / "new-run/repo/tracked.txt").read_text() == "saved edit\n"
    assert first == await service.restore(
        request, access=access_for_test("workflow:source")
    )


async def _hostless_restore(tmp_path, source, base):
    store = InMemoryArtifactStore()
    ref, capture = await _capture_ref(tmp_path, store, source, base)
    request = _request(checkpoint_ref=ref, capture=capture, base=base)
    shutil.rmtree(source)
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=store
    )
    return service, request


@pytest.mark.asyncio
async def test_cancelled_restore_keeps_staging_and_lock_until_extraction_stops(
    tmp_path, monkeypatch
):
    source, base = _repo(tmp_path / "temporal_sandbox/source")
    service, request = await _hostless_restore(tmp_path, source, base)
    other = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=service.artifact_store
    )
    loop = asyncio.get_running_loop()
    started = loop.create_future()
    release = threading.Event()
    extract = service._extract

    def hold_extraction(archive, staging, *args, **kwargs):
        loop.call_soon_threadsafe(started.set_result, staging)
        assert release.wait(timeout=5)
        return extract(archive, staging, *args, **kwargs)

    monkeypatch.setattr(service, "_extract", hold_extraction)
    access = access_for_test("workflow:source")
    first = asyncio.create_task(service.restore(request, access=access))
    try:
        staging = await asyncio.wait_for(started, timeout=5)
        first.cancel()
        await asyncio.sleep(0)
        retry = asyncio.create_task(other.restore(request, access=access))
        await asyncio.sleep(0)
        assert not first.done() and not retry.done()
        assert staging.exists()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not staging.exists()
    assert (await retry)["baseCommit"] == base


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unchanged", "one-edit", "mixed"])
async def test_cold_restore_worktree_io(tmp_path, monkeypatch, change, record_property):
    files = {f"file-{i}": "a" * 4096 for i in range(256)}
    if change == "mixed":
        files.update({".gitattributes": "filtered text eol=crlf\n", "filtered": "lf\n"})
    source, base = _repo_with(tmp_path / "temporal_sandbox/source", files)
    if change != "unchanged":
        (source / "file-0").write_bytes(b"b" * 4096)
    if change == "mixed":
        (source / "file-1").chmod(0o775)
        (source / "file-2").unlink()
        (source / "new.bin").write_bytes(b"\x00\xff")
        subprocess.run(["git", "add", "new.bin"], cwd=source, check=True)

    def files_and_modes(repo):
        return {
            p.name: (p.read_bytes(), p.stat().st_mode & 0o777)
            for p in repo.iterdir()
            if p.is_file()
        }

    expected = files_and_modes(source)
    service, request = await _hostless_restore(tmp_path, source, base)

    # Count Git's materialized leaves at the handoff, then the actual Python
    # stream operations. Exclude Git metadata and restoration receipts.
    counts = Counter(checkoutWrites=0, checkoutBytes=0)
    extract = service._extract
    verify = service._verify_materialized
    original_open = io.open
    member_read = tarfile.ExFileObject.read

    def read_member(stream, *args):
        data = member_read(stream, *args)
        counts["archiveRead"] += len(data)
        return data

    def count_open(*args, **kwargs):
        stream = original_open(*args, **kwargs)
        read, write = stream.read, stream.write

        def counted_read(*args):
            data = read(*args)
            counts["worktreeRead"] += len(data)
            return data

        def counted_write(data):
            size = write(data)
            counts["writes"] += 1
            counts["written"] += size
            return size

        stream.read = counted_read
        stream.write = counted_write
        return stream

    def measured_extract(archive, staging, *args, **kwargs):
        for path in staging.iterdir():
            if path.is_file():
                counts["checkoutWrites"] += 1
                counts["checkoutBytes"] += path.stat().st_size
        with monkeypatch.context() as patch:
            patch.setattr(tarfile.ExFileObject, "read", read_member)
            patch.setattr(io, "open", count_open)
            for name in ("unlink", "chmod", "fchmod"):
                patch.setattr(os, name, Mock(wraps=getattr(os, name)))
            result = extract(archive, staging, *args, **kwargs)
            counts["unlinks"] = os.unlink.call_count
            counts["modeChanges"] = os.chmod.call_count + os.fchmod.call_count
        return result

    def measured_verify(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(io, "open", count_open)
            return verify(*args, **kwargs)

    monkeypatch.setattr(service, "_extract", measured_extract)
    monkeypatch.setattr(service, "_verify_materialized", measured_verify)
    result = await service.restore(request, access=access_for_test("workflow:source"))
    assert files_and_modes(tmp_path / "new-run/repo") == expected
    size = sum(len(data) for data, _ in expected.values())
    record_property("restore_io", json.dumps(counts))
    assert counts["archiveRead"] == counts["worktreeRead"] == size
    assert counts["checkoutWrites"] == counts["checkoutBytes"] == 0
    assert counts["writes"] == len(expected)
    assert counts["written"] == size == result["restoredBytes"]
    assert counts["unlinks"] == 0
    assert counts["modeChanges"] <= len(expected)


@pytest.mark.asyncio
async def test_cold_restore_type_changes(tmp_path):
    source, _ = _repo(tmp_path / "temporal_sandbox/source")
    (source / "folder").mkdir()
    (source / "folder/old").write_text("old")
    (source / "link").symlink_to("tracked.txt")
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "commit", "-qm", "types"], cwd=source, check=True)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=source, text=True
    ).strip()
    (source / "tracked.txt").unlink()
    (source / "tracked.txt").mkdir()
    (source / "tracked.txt/child").write_text("new")
    shutil.rmtree(source / "folder")
    (source / "folder").symlink_to("tracked.txt")
    (source / "link").unlink()
    (source / "link").write_bytes(b"\x00\x01")
    subprocess.run(["git", "add", "-A"], cwd=source, check=True)
    status = ["git", "status", "--porcelain=v1", "-z"]
    expected = subprocess.check_output(status, cwd=source)
    service, request = await _hostless_restore(tmp_path, source, base)
    await service.restore(request, access=access_for_test("workflow:source"))
    restored = tmp_path / "new-run/repo"
    assert (restored / "tracked.txt/child").read_text() == "new"
    assert (restored / "folder").readlink() == Path("tracked.txt")
    assert not (restored / "link").is_symlink()
    assert (restored / "link").read_bytes() == b"\x00\x01"
    restored_status = subprocess.check_output(status, cwd=restored)
    assert restored_status == expected


@pytest.mark.asyncio
async def test_restore_leaves_only_exclusions_and_empty_gitlinks_to_git(tmp_path):
    source, head = _repo(tmp_path / "temporal_sandbox/source")
    excluded = source / ".agents/skills/owned/SKILL.md"
    excluded.parent.mkdir(parents=True)
    excluded.write_bytes(b"base\n")
    (source / ".gitattributes").write_text("*.md text eol=crlf\n")
    (source / "empty").mkdir()
    for args in (
        ["add", "."],
        ["update-index", "--add", "--cacheinfo", f"160000,{head},empty"],
        ["commit", "-qm", "excluded filter and empty gitlink"],
        ["checkout", "--detach"],
    ):
        subprocess.run(["git", *args], cwd=source, check=True)
    base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=source, text=True
    ).strip()
    excluded.write_text("unsaved local projection")
    service, request = await _hostless_restore(tmp_path, source, base)
    await service.restore(request, access=access_for_test("workflow:source"))
    restored = tmp_path / "new-run/repo"
    branch = subprocess.check_output(["git", "branch", "--show-current"], cwd=restored)
    assert branch == b""
    assert not list((restored / "empty").iterdir())
    assert (restored / excluded.relative_to(source)).read_bytes() == b"base\r\n"


@pytest.mark.asyncio
async def test_restore_rejects_symlink_to_another_run(tmp_path):
    source, base = _repo(tmp_path / "temporal_sandbox/source")
    service, request = await _hostless_restore(tmp_path, source, base)
    other, _ = _repo(tmp_path / "other-run/repo")
    (other / "tracked.txt").write_text("other work")
    (tmp_path / "new-run").symlink_to(other.parent)
    with pytest.raises(
        CheckpointRestoreError, match="CHECKPOINT_DESTINATION_IDENTITY_MISMATCH"
    ):
        await service.restore(request, access=access_for_test("workflow:source"))
    assert (other / "tracked.txt").read_text() == "other work"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["install", "interrupted", "receipt", "both"])
async def test_cold_restore_keeps_previous_workspace_until_ready(
    tmp_path, monkeypatch, failure
):
    source, base = _repo(tmp_path / "temporal_sandbox/source")
    service, request = await _hostless_restore(tmp_path, source, base)
    workspace, prior = _repo(tmp_path / "new-run/repo")
    (workspace / "tracked.txt").write_text("unsaved prior work")
    backup = workspace.parent / ".restore-previous"
    if failure == "interrupted":
        workspace.rename(backup)  # Process exited between the two renames.
    elif failure == "both":
        backup.mkdir()
        (backup / "saved").write_text("earlier copy")

    replace = os.replace

    def fail_install(src, dst):
        if dst == workspace and src != backup:
            raise OSError("install failed")
        return replace(src, dst)

    async def fail_receipt(payload):
        raise OSError("receipt failed")

    with monkeypatch.context() as patch:
        if failure in {"receipt", "both"}:
            patch.setattr(service, "_write", fail_receipt)
        else:
            patch.setattr(os, "replace", fail_install)
        with pytest.raises(OSError, match="failed"):
            await service.restore(request, access=access_for_test("workflow:source"))
    if failure == "both":
        assert (backup / "saved").read_text() == "earlier copy"
    assert (workspace / "tracked.txt").read_text() == "unsaved prior work"
    restored_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=workspace, text=True
    ).strip()
    assert restored_head == prior
    result = await service.restore(request, access=access_for_test("workflow:source"))
    assert result["baseCommit"] == base
    assert (workspace / "tracked.txt").read_text() == "base\n"
    assert not backup.exists()


@pytest.mark.asyncio
async def test_restore_replays_base_file_deletions(tmp_path: Path) -> None:
    """A file present at baseCommit but deleted in the worktree must not remain."""
    store = InMemoryArtifactStore()
    source, base = _repo_with(
        tmp_path / "temporal_sandbox" / "source",
        {"tracked.txt": "base\n", "removed.txt": "gone\n"},
    )
    (source / "tracked.txt").write_text("changed\n")
    (source / "removed.txt").unlink()
    checkpoint_ref, capture = await _capture_ref(tmp_path, store, source, base)
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=base)
    source.rename(tmp_path / "source-destroyed")
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority",
        artifact_store=store,
        repository_source_root=tmp_path / "source-destroyed",
    )

    await service.restore(request, access=access_for_test("workflow:source"))

    restored = tmp_path / "authority" / "new-run" / "repo"
    assert (restored / "tracked.txt").read_text() == "changed\n"
    # The deleted tracked file from baseCommit is replayed away, not left behind.
    assert not (restored / "removed.txt").exists()


@pytest.mark.asyncio
async def test_restore_allowed_before_run_record_exists(tmp_path: Path) -> None:
    """Cold restore runs before agent_runtime.launch writes the run record."""
    store = InMemoryArtifactStore()
    source, base = _repo_with(
        tmp_path / "temporal_sandbox" / "source", {"tracked.txt": "base\n"}
    )
    (source / "tracked.txt").write_text("changed\n")
    checkpoint_ref, capture = await _capture_ref(tmp_path, store, source, base)
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=base)
    source.rename(tmp_path / "source-destroyed")

    class _RunStore:
        def load(self, agent_run_id: str):
            return None

    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority",
        artifact_store=store,
        repository_source_root=tmp_path / "source-destroyed",
        run_store=_RunStore(),
    )

    result = await service.restore(request, access=access_for_test("workflow:source"))
    assert result["destinationWorkspaceLocator"]["agentRunId"] == "new-run"


@pytest.mark.asyncio
async def test_restore_rejects_bound_run_record_mismatch(tmp_path: Path) -> None:
    """When a run record exists, its binding is still enforced."""
    from types import SimpleNamespace

    store = InMemoryArtifactStore()
    source, base = _repo_with(
        tmp_path / "temporal_sandbox" / "source", {"tracked.txt": "base\n"}
    )
    (source / "tracked.txt").write_text("changed\n")
    checkpoint_ref, capture = await _capture_ref(tmp_path, store, source, base)
    request = _request(checkpoint_ref=checkpoint_ref, capture=capture, base=base)
    source.rename(tmp_path / "source-destroyed")

    class _RunStore:
        def load(self, agent_run_id: str):
            return SimpleNamespace(
                runtime_id="other", workflow_id="recovery", workspace_path="/nope"
            )

    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority",
        artifact_store=store,
        repository_source_root=tmp_path / "source-destroyed",
        run_store=_RunStore(),
    )

    with pytest.raises(
        CheckpointRestoreError, match="CHECKPOINT_DESTINATION_IDENTITY_MISMATCH"
    ):
        await service.restore(request, access=access_for_test("workflow:source"))


@pytest.mark.asyncio
async def test_restore_rejects_non_object_checkpoint(tmp_path: Path) -> None:
    store = InMemoryArtifactStore()
    checkpoint_ref = store.put_bytes(
        json.dumps([1, 2, 3]).encode(),
        content_type="application/vnd.moonmind.step-execution-checkpoint+json;version=1",
    ).artifact_ref
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority", artifact_store=store
    )
    capture = {
        "workspace": {
            "archiveRef": "artifact://archive",
            "archiveDigest": "sha256:" + "0" * 64,
            "manifestRef": "artifact://manifest",
            "manifestDigest": "sha256:" + "0" * 64,
        }
    }
    with pytest.raises(CheckpointRestoreError, match="CHECKPOINT_MANIFEST_CORRUPTED"):
        await service.restore(
            _request(checkpoint_ref=checkpoint_ref, capture=capture, base="a"),
            access=access_for_test("workflow:source"),
        )


@pytest.mark.parametrize(
    "fault", ["digest", "mode", "entries", "bytes", "parent", "hardlink"]
)
def test_extract_checks_members_even_with_matching_files(tmp_path, fault):
    staging = tmp_path / "staging"
    staging.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_bytes(b"data")
    sentinel.chmod(0o600)
    if fault == "parent":
        (staging / "dir").symlink_to(outside)
    else:
        (staging / "dir").mkdir()
    leaf = staging / "dir/sentinel"
    if fault == "hardlink":
        leaf.hardlink_to(sentinel)
    elif fault != "parent":
        leaf.write_bytes(b"data")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in ("first", "dir/sentinel"):
            member = tarfile.TarInfo(name)
            member.size = 4
            if name != "first" and fault == "mode":
                member.mode = 0o755
            data = b"bad!" if name != "first" and fault == "digest" else b"data"
            tar.addfile(member, io.BytesIO(data))
    (staging / "first").write_bytes(b"data")
    manifest = {
        "entries": [
            {"path": path, "type": "file", "digest": _sha(b"data"), "mode": "0644"}
            for path in ("first", "dir/sentinel")
        ]
    }
    service = ManagedCheckpointRestoreService(authority_root=tmp_path)
    if fault == "hardlink":
        service._extract(buf.getvalue(), staging, manifest)
        service._verify_materialized(staging, manifest)
        assert not leaf.samefile(sentinel)
    else:
        code = {
            "parent": "CHECKPOINT_SYMLINK_ESCAPE",
            "bytes": "CHECKPOINT_RESTORE_LIMIT_EXCEEDED",
            "entries": "CHECKPOINT_RESTORE_LIMIT_EXCEEDED",
        }.get(fault, "CHECKPOINT_ENTRY_DIGEST_MISMATCH")
        with pytest.raises(CheckpointRestoreError, match=code):
            service._extract(
                buf.getvalue(), staging, manifest,
                max_entries=1 if fault == "entries" else 2,
                max_bytes=7 if fault == "bytes" else 8,
            )
    assert sentinel.read_bytes() == b"data"
    assert sentinel.stat().st_mode & 0o777 == 0o600


def test_extract_checks_link_containment_with_later_symlink_parents(tmp_path):
    # The second member changes the meaning of ".." in the first target.
    links = {"first": "dir/up/../../outside", "dir/up": ".."}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, target in links.items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    manifest = {
        "entries": [
            {"path": path, "type": "symlink", "target": target}
            for path, target in links.items()
        ]
    }
    service = ManagedCheckpointRestoreService(authority_root=tmp_path)
    with pytest.raises(CheckpointRestoreError, match="CHECKPOINT_SYMLINK_ESCAPE"):
        service._extract(buf.getvalue(), tmp_path / "stage", manifest)


def test_extract_rejects_replaced_staging_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"prior work")
    staging = tmp_path / "staging"
    staging.symlink_to(outside)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.addfile(tarfile.TarInfo("file"), io.BytesIO())
    manifest = {"entries": [{"path": "file", "type": "file", "digest": _sha(b"")}]}
    service = ManagedCheckpointRestoreService(authority_root=tmp_path)
    with pytest.raises(CheckpointRestoreError, match="CHECKPOINT_SYMLINK_ESCAPE"):
        service._extract(buf.getvalue(), staging, manifest)
    assert (outside / "file").read_bytes() == b"prior work"


def test_extract_rejects_invalid_manifest_mode(tmp_path: Path) -> None:
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=InMemoryArtifactStore()
    )
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        info = tarfile.TarInfo("f.txt")
        info.size = 1
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(b"x"))
    manifest = {
        "entries": [
            {"path": "f.txt", "type": "file", "digest": _sha(b"x"), "mode": "not-octal"}
        ]
    }
    with pytest.raises(CheckpointRestoreError) as raised:
        service._extract(output.getvalue(), tmp_path / "stage-mode", manifest)
    assert raised.value.code == "CHECKPOINT_MANIFEST_CORRUPTED"


def test_extract_replaces_base_symlink_without_following_it(tmp_path: Path) -> None:
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=InMemoryArtifactStore()
    )
    staging = tmp_path / "stage-symlink-conflict"
    staging.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("original\n")
    # Simulate the base checkout having materialized a symlink at this path that
    # points outside the workspace; the checkpoint turns it into a regular file.
    (staging / "f.txt").symlink_to(outside)
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        info = tarfile.TarInfo("f.txt")
        info.size = 4
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(b"data"))
    manifest = {
        "entries": [
            {"path": "f.txt", "type": "file", "digest": _sha(b"data"), "mode": "0644"}
        ]
    }

    service._extract(output.getvalue(), staging, manifest)

    assert not (staging / "f.txt").is_symlink()
    assert (staging / "f.txt").read_bytes() == b"data"
    # Writing must not have followed the symlink and clobbered the outside target.
    assert outside.read_text() == "original\n"


def test_verify_materialized_keeps_directory_symlinks(tmp_path: Path) -> None:
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path, artifact_store=InMemoryArtifactStore()
    )
    staging = tmp_path / "stage-dirlink"
    staging.mkdir()
    (staging / "realdir").mkdir()
    (staging / "link").symlink_to("realdir")
    manifest = {"entries": [{"path": "link", "type": "symlink", "target": "realdir"}]}
    # A symlink pointing at a directory is a manifest leaf; it must not be
    # filtered out of the materialized path set.
    service._verify_materialized(staging, manifest)


def test_assert_ready_skips_corrupted_records(tmp_path: Path) -> None:
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority", artifact_store=InMemoryArtifactStore()
    )
    records = tmp_path / "authority" / "managed_restores"
    records.mkdir(parents=True)
    (records / "corrupt.json").write_text("{ not valid json")
    (records / "empty.json").write_text("")
    (records / "valid.json").write_text(
        json.dumps(
            {
                "status": "ready",
                "agentRunId": "run-1",
                "capabilityDigest": "cap",
                "result": {"checkpointRef": "ckpt"},
            }
        )
    )
    # Corrupted sibling records must not crash the launch gate.
    service.assert_ready_for_launch(
        agent_run_id="run-1", checkpoint_ref="ckpt", capability_digest="cap"
    )


@pytest.mark.asyncio
async def test_restore_handler_maps_checkpoint_error_to_typed_application_error() -> None:
    from temporalio import exceptions as temporal_exceptions
    from temporalio.testing import ActivityEnvironment

    from moonmind.workflows.temporal.activity_runtime import (
        TemporalAgentRuntimeActivities,
    )

    activities = object.__new__(TemporalAgentRuntimeActivities)

    class _FailingRestore:
        def __init__(self, code: str) -> None:
            self._code = code

        async def restore(self, request, *, access):
            ArtifactAccessContext.require(access)
            raise CheckpointRestoreError(self._code, "boom")

    activities._checkpoint_restore = _FailingRestore("CHECKPOINT_ARCHIVE_CORRUPTED")
    with pytest.raises(temporal_exceptions.ApplicationError) as raised:
        await ActivityEnvironment().run(
            activities.agent_runtime_restore_workspace_checkpoint, {}
        )
    assert raised.value.type == "CHECKPOINT_ARCHIVE_CORRUPTED"
    assert raised.value.non_retryable is True

    # A retry-recommended failure code stays retryable.
    activities._checkpoint_restore = _FailingRestore("CHECKPOINT_ARTIFACT_MISSING")
    with pytest.raises(temporal_exceptions.ApplicationError) as retryable:
        await ActivityEnvironment().run(
            activities.agent_runtime_restore_workspace_checkpoint, {}
        )
    assert retryable.value.type == "CHECKPOINT_ARTIFACT_MISSING"
    assert retryable.value.non_retryable is False


def _initial_source_ref_fixture(tmp_path, *, detached=True, ancestor=True):
    """Real object graph, but no preexisting selected refs or remote authority."""
    workspace, base = _repo(tmp_path / "initial-ref-restore")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(workspace), *args], text=True).strip()

    branch = "authored-base"
    git("branch", "-M", branch)
    if ancestor:
        (workspace / "tracked.txt").write_text("selected branch tip\n")
        git("add", "tracked.txt")
        git("commit", "-m", "selected tip")
    tip = git("rev-parse", "HEAD")
    git("checkout", "--detach", base if detached else tip)
    git("branch", "-D", branch)
    if not detached:
        git("checkout", "-b", branch)
    manifest = {"baseCommit": base if detached else tip, "git": {"branch": "" if detached else branch}}
    descriptor = {
        **({"selectedBranch": branch} if detached else {}),
        "gitRefs": {
            "refs/heads/" + branch: {"commit": tip},
            "refs/remotes/origin/" + branch: {"commit": tip},
            "refs/remotes/origin/HEAD": {
                "commit": tip, "symbolicTarget": "refs/remotes/origin/" + branch,
            },
        },
    }
    service = ManagedCheckpointRestoreService(
        authority_root=tmp_path / "authority", artifact_store=InMemoryArtifactStore()
    )
    return service, workspace, descriptor, manifest, git


@pytest.mark.parametrize("ancestor", [False, True], ids=["pin-at-tip", "pin-at-ancestor"])
@pytest.mark.parametrize("origin_head", [False, True], ids=["without-origin-head", "with-origin-head"])
def test_initial_source_detached_pin_restores_selected_refs_without_attaching_head(tmp_path, ancestor, origin_head):
    service, workspace, descriptor, manifest, git = _initial_source_ref_fixture(tmp_path, ancestor=ancestor)
    if not origin_head:
        descriptor["gitRefs"].pop("refs/remotes/origin/HEAD")
    service._restore_initial_refs(workspace, descriptor, manifest)
    assert git("rev-parse", "HEAD") == manifest["baseCommit"]
    assert subprocess.run(["git", "-C", str(workspace), "symbolic-ref", "-q", "HEAD"], capture_output=True).returncode == 1
    for name, value in descriptor["gitRefs"].items():
        assert git("rev-parse", name) == value["commit"]
        if "symbolicTarget" in value:
            assert git("symbolic-ref", name) == value["symbolicTarget"]
    assert git("merge-base", "--is-ancestor", manifest["baseCommit"], "refs/heads/authored-base") == ""
    assert git("config", "branch.authored-base.remote") == "origin"
    assert git("config", "branch.authored-base.merge") == "refs/heads/authored-base"
    assert subprocess.run(["git", "-C", str(workspace), "config", "--get", "remote.origin.url"], capture_output=True).returncode == 1


def test_initial_source_legacy_attached_descriptor_keeps_existing_branch_contract(tmp_path):
    service, workspace, descriptor, manifest, git = _initial_source_ref_fixture(tmp_path, detached=False)
    assert "selectedBranch" not in descriptor
    service._restore_initial_refs(workspace, descriptor, manifest)
    assert git("symbolic-ref", "--short", "HEAD") == "authored-base"
    assert git("rev-parse", "HEAD") == manifest["baseCommit"]
    assert git("rev-parse", "refs/remotes/origin/authored-base") == manifest["baseCommit"]


@pytest.mark.parametrize("damage", [
    "missing-selected-branch", "missing-local", "missing-origin", "mismatched-tips",
    "foreign-ref", "foreign-symbolic-target", "symbolic-local", "direct-origin-head",
    "unrelated-tip", "abbreviated-tip", "invalid-branch", "attached-manifest",
    "non-object-git-state", "attached-head", "branch-shorthand",
])
def test_initial_source_detached_refs_refuse_incomplete_or_unrelated_authority(tmp_path, damage):
    service, workspace, descriptor, manifest, git = _initial_source_ref_fixture(tmp_path)
    refs = descriptor["gitRefs"]
    if damage == "attached-head":
        git("checkout", "-b", "unselected")
    before_refs = git("for-each-ref", "--format=%(refname):%(objectname)")
    if damage == "branch-shorthand":
        descriptor["selectedBranch"] = "@{-1}"
    elif damage == "non-object-git-state":
        manifest["git"] = "invalid-state"
    elif damage == "invalid-branch":
        descriptor["selectedBranch"] = "unsafe branch"
    elif damage == "attached-manifest":
        manifest["git"]["branch"] = "authored-base"
    elif damage == "missing-selected-branch":
        descriptor.pop("selectedBranch")
    elif damage == "missing-local":
        refs.pop("refs/heads/authored-base")
    elif damage == "missing-origin":
        refs.pop("refs/remotes/origin/authored-base")
    elif damage == "mismatched-tips":
        refs["refs/heads/authored-base"]["commit"] = manifest["baseCommit"]
    elif damage == "foreign-ref":
        refs["refs/heads/sibling"] = dict(refs["refs/heads/authored-base"])
    elif damage == "foreign-symbolic-target":
        refs["refs/remotes/origin/HEAD"]["symbolicTarget"] = "refs/remotes/origin/sibling"
    elif damage == "symbolic-local":
        refs["refs/heads/authored-base"]["symbolicTarget"] = "refs/remotes/origin/authored-base"
    elif damage == "direct-origin-head":
        refs["refs/remotes/origin/HEAD"].pop("symbolicTarget")
    elif damage == "unrelated-tip":
        unrelated = git("commit-tree", git("rev-parse", manifest["baseCommit"] + "^{tree}"), "-m", "unrelated root")
        for value in refs.values():
            value["commit"] = unrelated
    elif damage == "abbreviated-tip":
        for value in refs.values():
            value["commit"] = value["commit"][:8]
    with pytest.raises(CheckpointRestoreError) as error:
        service._restore_initial_refs(workspace, descriptor, manifest)
    assert error.value.code == "CHECKPOINT_MANIFEST_CORRUPTED"
    assert "unsafe branch" not in str(error.value)
    assert git("for-each-ref", "--format=%(refname):%(objectname)") == before_refs
    assert git("rev-parse", "HEAD") == manifest["baseCommit"]


def _target_initial_source_ref_fixture(tmp_path):
    service, workspace, descriptor, manifest, git = _initial_source_ref_fixture(
        tmp_path, ancestor=False
    )
    git("checkout", "-b", "authored-target")
    descriptor["targetBranch"] = "authored-target"
    manifest["git"]["branch"] = "authored-target"
    return service, workspace, descriptor, manifest, git


@pytest.mark.parametrize("origin_head", [False, True], ids=["without-origin-head", "with-origin-head"])
def test_initial_source_target_branch_restores_selected_refs_without_tracking_target(tmp_path, origin_head):
    service, workspace, descriptor, manifest, git = _target_initial_source_ref_fixture(tmp_path)
    if not origin_head:
        descriptor["gitRefs"].pop("refs/remotes/origin/HEAD")
    service._restore_initial_refs(workspace, descriptor, manifest)
    assert git("symbolic-ref", "HEAD") == "refs/heads/authored-target"
    assert git("rev-parse", "HEAD") == manifest["baseCommit"]
    assert git("for-each-ref", "--format=%(refname)").splitlines() == sorted(
        {"refs/heads/authored-target", *descriptor["gitRefs"]}
    )
    for name, value in descriptor["gitRefs"].items():
        assert git("rev-parse", name) == value["commit"]
        if "symbolicTarget" in value:
            assert git("symbolic-ref", name) == value["symbolicTarget"]
    assert git("config", "branch.authored-base.remote") == "origin"
    assert git("config", "branch.authored-base.merge") == "refs/heads/authored-base"
    assert git("config", "remote.origin.fetch") == "+refs/heads/authored-base:refs/remotes/origin/authored-base"
    for absent in ("remote.origin.url", "branch.authored-target.remote", "branch.authored-target.merge"):
        assert subprocess.run(
            ["git", "-C", str(workspace), "config", "--get", absent], capture_output=True
        ).returncode == 1


@pytest.mark.parametrize("damage", [
    "missing-selection", "null-target", "source-target-collision", "namespace-collision",
    "wrong-stage-branch", "detached-head", "wrong-base", "invalid-target",
    "foreign-ref", "missing-origin", "foreign-symref",
])
def test_initial_source_target_branch_refuses_mismatched_authority_without_writes(tmp_path, damage):
    service, workspace, descriptor, manifest, git = _target_initial_source_ref_fixture(tmp_path)
    refs = descriptor["gitRefs"]
    if damage == "missing-selection":
        descriptor.pop("selectedBranch")
    elif damage == "null-target":
        descriptor["targetBranch"] = None
    elif damage in {"source-target-collision", "namespace-collision"}:
        branch = "authored-base" if damage == "source-target-collision" else "authored-base/nested"
        git("branch", "-m", branch)
        descriptor["targetBranch"] = manifest["git"]["branch"] = branch
    elif damage == "wrong-stage-branch":
        git("branch", "-m", "different-target")
    elif damage == "detached-head":
        git("checkout", "--detach")
    elif damage == "wrong-base":
        other = git("commit-tree", git("rev-parse", "HEAD^{tree}"), "-m", "distinct root")
        for value in refs.values():
            value["commit"] = other
    elif damage == "invalid-target":
        descriptor["targetBranch"] = "unsafe branch"
    elif damage == "foreign-ref":
        refs["refs/heads/authored-target"] = {"commit": manifest["baseCommit"]}
    elif damage == "missing-origin":
        refs.pop("refs/remotes/origin/authored-base")
    elif damage == "foreign-symref":
        refs["refs/remotes/origin/HEAD"]["symbolicTarget"] = "refs/remotes/origin/authored-target"
    before = (git("for-each-ref", "--format=%(refname):%(objectname)"), git("config", "--local", "--list"))
    with pytest.raises(CheckpointRestoreError) as error:
        service._restore_initial_refs(workspace, descriptor, manifest)
    assert error.value.code == "CHECKPOINT_MANIFEST_CORRUPTED"
    assert "unsafe branch" not in str(error.value)
    assert (git("for-each-ref", "--format=%(refname):%(objectname)"), git("config", "--local", "--list")) == before


def _pinned_target_initial_source_ref_fixture(tmp_path, *, ancestor=True):
    service, workspace, descriptor, manifest, git = _initial_source_ref_fixture(
        tmp_path, ancestor=ancestor,
    )
    git("checkout", "-b", "authored-target")
    descriptor.update(targetBranch="authored-target", checkoutPin=manifest["baseCommit"])
    manifest["git"]["branch"] = "authored-target"
    return service, workspace, descriptor, manifest, git


@pytest.mark.parametrize("ancestor", [False, True], ids=["tip", "ancestor"])
def test_initial_source_pinned_target_restores_selected_tip_without_moving_checkout(tmp_path, ancestor):
    service, workspace, descriptor, manifest, git = _pinned_target_initial_source_ref_fixture(
        tmp_path, ancestor=ancestor,
    )
    service._restore_initial_refs(workspace, descriptor, manifest)
    assert git("symbolic-ref", "HEAD") == "refs/heads/authored-target"
    assert git("rev-parse", "HEAD") == descriptor["checkoutPin"] == manifest["baseCommit"]
    for name, value in descriptor["gitRefs"].items():
        assert git("rev-parse", name) == value["commit"]
        if "symbolicTarget" in value:
            assert git("symbolic-ref", name) == value["symbolicTarget"]
    assert git("config", "branch.authored-base.remote") == "origin"
    assert git("config", "branch.authored-base.merge") == "refs/heads/authored-base"
    for absent in ("remote.origin.url", "branch.authored-target.remote"):
        assert subprocess.run(
            ["git", "-C", str(workspace), "config", "--get", absent], capture_output=True
        ).returncode == 1


@pytest.mark.parametrize("damage", [
    "missing-pin", "null-pin", "wrong-pin", "abbreviated-pin", "unrelated-tip",
    "wrong-stage-branch", "detached-checkout", "marker-without-target", "marker-on-legacy",
])
def test_initial_source_pinned_target_rejects_invalid_checkout_authority_before_writes(tmp_path, damage):
    if damage == "marker-on-legacy":
        service, workspace, descriptor, manifest, git = _initial_source_ref_fixture(
            tmp_path, detached=False,
        )
        descriptor["checkoutPin"] = manifest["baseCommit"]
    else:
        service, workspace, descriptor, manifest, git = _pinned_target_initial_source_ref_fixture(
            tmp_path, ancestor=damage != "null-pin",
        )
    if damage == "missing-pin":
        descriptor.pop("checkoutPin")
    elif damage == "null-pin":
        descriptor["checkoutPin"] = None
    elif damage == "wrong-pin":
        descriptor["checkoutPin"] = descriptor["gitRefs"]["refs/heads/authored-base"]["commit"]
    elif damage == "abbreviated-pin":
        descriptor["checkoutPin"] = descriptor["checkoutPin"][:8]
    elif damage == "unrelated-tip":
        other = git("commit-tree", git("rev-parse", "HEAD^{tree}"), "-m", "distinct root")
        for value in descriptor["gitRefs"].values():
            value["commit"] = other
    elif damage == "wrong-stage-branch":
        git("branch", "-m", "different-target")
    elif damage in {"detached-checkout", "marker-without-target"}:
        git("checkout", "--detach")
        if damage == "marker-without-target":
            descriptor.pop("targetBranch")
            manifest["git"]["branch"] = ""
    before = (
        git("rev-parse", "HEAD"),
        git("for-each-ref", "--format=%(refname):%(objectname)"),
        git("config", "--local", "--list"),
    )
    with pytest.raises(CheckpointRestoreError) as error:
        service._restore_initial_refs(workspace, descriptor, manifest)
    assert error.value.code == "CHECKPOINT_MANIFEST_CORRUPTED"
    assert (
        git("rev-parse", "HEAD"),
        git("for-each-ref", "--format=%(refname):%(objectname)"),
        git("config", "--local", "--list"),
    ) == before
