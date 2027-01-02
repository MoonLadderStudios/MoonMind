from __future__ import annotations

import fcntl
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from moonmind.schemas.agent_runtime_models import ManagedRunRecord
from moonmind.schemas.managed_session_models import CodexManagedSessionRecord
from moonmind.workflows.temporal.runtime import cleanup as cleanup_module
from moonmind.workflows.temporal.runtime.cleanup import (
    DockerReferenceState,
    ManagedRuntimeCleanupConfig,
    ManagedRuntimeCleanupDecision,
    ManagedRuntimeWorkspaceJanitor,
)
from moonmind.workflows.temporal.runtime.managed_session_store import (
    ManagedSessionStore,
)
from moonmind.workflows.temporal.runtime.store import ManagedRunStore

NOW = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=45)
RECENT = NOW - timedelta(days=1)
_LEGACY_AGENT_RUN_KEY = "task" + "RunId"


def _config(root: Path, *, dry_run: bool = True) -> ManagedRuntimeCleanupConfig:
    return ManagedRuntimeCleanupConfig(
        enabled=True,
        dry_run=dry_run,
        workspace_retention=timedelta(days=30),
        artifact_retention=timedelta(days=30),
        record_retention=timedelta(days=30),
        grace=timedelta(hours=1),
        max_delete_paths=25,
        max_delete_bytes=None,
        lock_path=root / ".janitor.lock",
        runtime_store_root=root,
        artifact_root=root / "artifacts",
    )


def _run(
    run_id: str,
    status: str,
    *,
    root: Path,
    workspace_path: str | None = None,
    active_turn_id: str | None = None,
    finished_at: datetime | None = OLD,
    artifact_ref: str | None = None,
) -> ManagedRunRecord:
    return ManagedRunRecord(
        runId=run_id,
        workflowId=f"mm:{run_id}",
        agentId="agent-1",
        runtimeId="codex-cli",
        status=status,
        startedAt=OLD - timedelta(hours=1),
        finishedAt=finished_at,
        workspacePath=workspace_path or str(root / run_id / "repo"),
        activeTurnId=active_turn_id,
        stdoutArtifactRef=artifact_ref,
    )


def _session(
    session_id: str,
    status: str,
    *,
    root: Path,
    agent_run_id: str,
    active_turn_id: str | None = None,
    updated_at: datetime | None = OLD,
) -> CodexManagedSessionRecord:
    return CodexManagedSessionRecord(
        sessionId=session_id,
        sessionEpoch=1,
        agentRunId=agent_run_id,
        containerId=f"ctr-{session_id}",
        threadId=f"thread-{session_id}",
        runtimeId="codex_cli",
        imageRef="ghcr.io/moonladderstudios/moonmind:latest",
        controlUrl=f"docker-exec://{session_id}",
        status=status,
        workspacePath=str(root / agent_run_id / "repo"),
        sessionWorkspacePath=str(root / agent_run_id / "session"),
        artifactSpoolPath=str(root / agent_run_id / "artifacts"),
        activeTurnId=active_turn_id,
        startedAt=OLD - timedelta(hours=1),
        updatedAt=updated_at,
    )


def _stores(root: Path) -> tuple[ManagedRunStore, ManagedSessionStore]:
    return ManagedRunStore(root / "managed_runs"), ManagedSessionStore(
        root / "managed_sessions"
    )


def _touch_old(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    old_epoch = OLD.timestamp()
    os.utime(path, (old_epoch, old_epoch))


def _janitor(
    root: Path,
    run_store: ManagedRunStore,
    session_store: ManagedSessionStore,
    *,
    dry_run: bool = True,
    docker_state: DockerReferenceState | None = None,
) -> ManagedRuntimeWorkspaceJanitor:
    return ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=_config(root, dry_run=dry_run),
        docker_reference_provider=(
            None if docker_state is None else lambda: docker_state
        ),
        now=lambda: NOW,
    )


def test_mm_949_groups_shared_ownership_root_and_protects_active_owner(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    shared = root / "workspaces" / "mm:workflow-123"
    _touch_old(shared)
    run_store, session_store = _stores(root)
    run_store.save(
        _run(
            "run-old",
            "completed",
            root=root,
            workspace_path=str(shared / "repo"),
        )
    )
    run_store.save(
        _run(
            "run-active",
            "running",
            root=root,
            workspace_path=str(shared / "repo"),
        )
    )

    result = _janitor(root, run_store, session_store).run()

    assert result.scanned_workspace_roots == 1
    assert result.decisions[0].ownership_root == str(shared)
    assert result.decisions[0].classification == "protected_shared"
    assert result.decisions[0].reason == "active owner or active turn"


def test_mm_949_terminal_old_per_run_workspace_is_eligible_in_dry_run(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))
    session_store.save(_session("sess-1", "terminated", root=root, agent_run_id="run-1"))

    result = _janitor(root, run_store, session_store).run()

    workspace_decisions = [d for d in result.decisions if d.kind == "workspace"]
    assert len(workspace_decisions) == 1
    assert workspace_decisions[0].classification == "eligible"
    assert workspace_decisions[0].reason == "dry-run would delete"
    assert result.metrics["resource.workspace.eligible"] == 1
    assert result.candidate_samples[0].kind == "workspace"
    assert result.candidate_samples[0].classification == "eligible"
    assert run_root.exists()


def test_missing_record_workspace_does_not_exhaust_delete_budget(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    missing = root / "a-missing"
    retained = root / "z-retained"
    retained.mkdir(parents=True)
    (retained / "work.txt").write_text("saved work", encoding="utf-8")
    os.utime(retained, (OLD.timestamp(), OLD.timestamp()))
    run_store, session_store = _stores(root)
    run_store.save(
        _run("missing", "completed", root=root, workspace_path=str(missing / "repo"))
    )
    run_store.save(
        _run("retained", "completed", root=root, workspace_path=str(retained / "repo"))
    )

    janitor = ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=replace(
            _config(root, dry_run=False), max_delete_paths=1, record_retention=None
        ),
        docker_reference_provider=DockerReferenceState,
        now=lambda: NOW,
    )
    result = janitor.run()

    assert result.deleted_roots == 1
    assert result.estimated_deleted_bytes == len("saved work")
    assert not retained.exists()
    assert any(
        decision.path == str(missing) and decision.classification == "already_absent"
        for decision in result.decisions
    )


def test_mm_949_filesystem_workspace_without_records_is_ambiguous(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    unowned = root / "workspaces" / "mm:unowned"
    _touch_old(unowned)
    run_store, session_store = _stores(root)

    result = _janitor(root, run_store, session_store).run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.path == str(unowned)
    assert workspace_decision.classification == "skipped_ambiguous_owner"
    assert workspace_decision.reason == "no durable owner records reference candidate"


def test_mm_949_corrupt_owner_record_fails_closed_without_blocking_the_pass(
    tmp_path: Path,
) -> None:
    """An unreadable record must not hide every other candidate from cleanup."""

    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))
    corrupt = root / "managed_runs" / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")

    result = _janitor(root, run_store, session_store, dry_run=False).run()

    assert result.errors
    assert result.errors[0].startswith("unreadable_owner_record: corrupt.json")
    assert result.unreadable_owner_records == 1
    # The unreadable record names no paths, so it is reported and retained
    # rather than deleted on a guess.
    corrupt_decision = next(
        d for d in result.decisions if d.path == str(corrupt)
    )
    assert corrupt_decision.classification == "skipped_ambiguous_owner"
    assert corrupt.exists()
    # The unrelated readable workspace is still reclaimed.
    workspace_decision = next(
        d for d in result.decisions if d.path == str(run_root)
    )
    assert workspace_decision.classification == "deleted"
    assert not run_root.exists()


def test_disabled_cleanup_reports_actual_unreadable_record_count(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    run_store, session_store = _stores(root)
    records = root / "managed_runs"
    records.mkdir(parents=True, exist_ok=True)
    for index in range(25):
        (records / f"corrupt-{index}.json").write_text("{not json", encoding="utf-8")

    result = ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=replace(_config(root), enabled=False),
        now=lambda: NOW,
    ).run()

    assert result.unreadable_owner_records == 25
    assert len(result.errors) == 21


def test_legacy_schema_owner_record_protects_only_the_paths_it_names(
    tmp_path: Path,
) -> None:
    """Replay the pre-cutover session record that silently killed the janitor."""

    root = tmp_path / "agent_jobs"
    legacy_root = root / "mm:legacy"
    other_root = root / "run-1"
    _touch_old(legacy_root / "repo")
    _touch_old(legacy_root)
    _touch_old(other_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))
    # Written before the agent-run identifier rename: valid JSON, no longer a
    # valid CodexManagedSessionRecord. Construct the historical key so the
    # terminology gate continues to reject it from current contracts.
    legacy = root / "managed_sessions" / "sess:mm:legacy:codex_cli.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "sessionId": "sess:mm:legacy:codex_cli",
                "sessionEpoch": 1,
                _LEGACY_AGENT_RUN_KEY: "resolver:pr:1878:head:55",
                "runtimeId": "codex_cli",
                "status": "terminated",
                "workspacePath": str(legacy_root / "repo"),
                "updatedAt": "2026-05-01T22:54:16.290526Z",
            }
        ),
        encoding="utf-8",
    )

    result = _janitor(root, run_store, session_store, dry_run=False).run()

    assert result.unreadable_owner_records == 1
    assert result.skipped_unreadable_owner >= 1
    legacy_decision = next(
        d for d in result.decisions if d.path == str(legacy_root)
    )
    assert legacy_decision.classification == "protected_unreadable_owner"
    assert legacy_decision.reason == "owner record is unreadable"
    assert legacy_root.exists()
    # The record file itself is retained while it still names a live path.
    legacy_record_decision = next(
        d for d in result.decisions if d.path == str(legacy)
    )
    assert legacy_record_decision.classification == "protected_unreadable_owner"
    assert legacy.exists()
    # Reclamation of unrelated state proceeds.
    assert not other_root.exists()


def test_orphaned_legacy_owner_record_is_deleted_once_its_paths_are_gone(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    run_store, session_store = _stores(root)
    legacy = root / "managed_sessions" / "sess:mm:orphan:codex_cli.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "sessionId": "sess:mm:orphan:codex_cli",
                _LEGACY_AGENT_RUN_KEY: "resolver:pr:1878:head:55",
                "status": "terminated",
                "workspacePath": str(root / "mm:orphan" / "repo"),
            }
        ),
        encoding="utf-8",
    )
    old_epoch = OLD.timestamp()
    os.utime(legacy, (old_epoch, old_epoch))

    result = _janitor(root, run_store, session_store, dry_run=False).run()

    decision = next(d for d in result.decisions if d.path == str(legacy))
    assert decision.classification == "deleted"
    assert decision.reason == "deleted orphan unreadable record"
    assert not legacy.exists()
    assert result.deleted_record_files == 1


def test_unreadable_owner_record_is_retained_when_record_cleanup_is_disabled(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    run_store, session_store = _stores(root)
    legacy = root / "managed_sessions" / "sess:mm:orphan:codex_cli.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "sessionId": "sess:mm:orphan:codex_cli",
                "workspacePath": str(root / "mm:orphan" / "repo"),
            }
        ),
        encoding="utf-8",
    )
    os.utime(legacy, (OLD.timestamp(), OLD.timestamp()))

    result = ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=replace(_config(root, dry_run=False), record_retention=None),
        docker_reference_provider=DockerReferenceState,
        now=lambda: NOW,
    ).run()

    decision = next(d for d in result.decisions if d.path == str(legacy))
    assert decision.classification == "protected_recent"
    assert decision.reason == "record retention disabled"
    assert legacy.exists()


def test_unreadable_owner_record_protects_raw_artifact_references(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    artifact_dir = root / "artifacts" / "mm:legacy"
    _touch_old(artifact_dir)
    run_store, session_store = _stores(root)
    legacy = root / "managed_sessions" / "sess:mm:legacy:codex_cli.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "sessionId": "sess:mm:legacy:codex_cli",
                "stdoutArtifactRef": "mm:legacy/stdout.log",
                "diagnosticsRef": "mm:legacy/diagnostics.json",
                "latestCheckpointRef": "mm:legacy/checkpoint.tgz",
            }
        ),
        encoding="utf-8",
    )

    result = _janitor(root, run_store, session_store, dry_run=False).run()

    decision = next(d for d in result.decisions if d.path == str(artifact_dir))
    assert decision.classification == "protected_unreadable_owner"
    assert artifact_dir.exists()


def test_unreadable_owner_record_is_retained_in_dry_run(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    run_store, session_store = _stores(root)
    legacy = root / "managed_sessions" / "sess:mm:orphan:codex_cli.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps(
            {
                "sessionId": "sess:mm:orphan:codex_cli",
                _LEGACY_AGENT_RUN_KEY: "resolver:pr:1878",
                "workspacePath": str(root / "mm:orphan" / "repo"),
            }
        ),
        encoding="utf-8",
    )
    old_epoch = OLD.timestamp()
    os.utime(legacy, (old_epoch, old_epoch))

    result = _janitor(root, run_store, session_store).run()

    decision = next(d for d in result.decisions if d.path == str(legacy))
    assert decision.classification == "eligible"
    assert legacy.exists()


def test_mm_949_recent_filesystem_timestamp_prevents_deletion(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    os.utime(run_root, (RECENT.timestamp(), RECENT.timestamp()))
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root, finished_at=OLD))

    result = _janitor(root, run_store, session_store).run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "protected_recent"
    assert workspace_decision.reason == "retention window has not elapsed"
    assert workspace_decision.newest_activity_at == RECENT


def test_mm_949_symlink_and_ambiguous_owner_are_specific_skips(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    target = tmp_path / "target"
    target.mkdir()
    symlink_root = root / "run-symlink"
    symlink_root.parent.mkdir(parents=True, exist_ok=True)
    symlink_root.symlink_to(target, target_is_directory=True)
    run_store, session_store = _stores(root)
    run_store.save(
        _run("run-symlink", "completed", root=root, workspace_path=str(symlink_root / "repo"))
    )
    run_store.save(
        _run(
            "run-ambiguous",
            "completed",
            root=root,
            workspace_path=str(root / "managed_runs" / "run-ambiguous.json"),
        )
    )

    result = _janitor(root, run_store, session_store).run()
    workspace_classifications = {
        Path(d.path).name: d.classification
        for d in result.decisions
        if d.kind == "workspace"
    }

    assert workspace_classifications["run-symlink"] == "skipped_unsafe_path"
    assert workspace_classifications["run-ambiguous.json"] == "skipped_ambiguous_owner"


def test_workspace_through_symlinked_parent_is_unsafe(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    outside = tmp_path / "outside"
    workspace = outside / "run-1"
    _touch_old(workspace)
    root.mkdir()
    (root / "workspaces").symlink_to(outside, target_is_directory=True)
    run_store, session_store = _stores(root)
    run_store.save(
        _run(
            "run-1",
            "completed",
            root=root,
            workspace_path=str(root / "workspaces" / "run-1" / "repo"),
        )
    )

    result = _janitor(root, run_store, session_store, dry_run=False).run()

    decision = next(d for d in result.decisions if d.kind == "workspace")
    assert decision.classification == "skipped_unsafe_path"
    assert workspace.exists()


def test_mm_949_live_docker_reference_prevents_deletion(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))

    result = _janitor(
        root,
        run_store,
        session_store,
        docker_state=DockerReferenceState(active_mount_paths=frozenset({str(run_root)})),
    ).run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "protected_active"
    assert workspace_decision.reason == "live Docker reference"


def test_shared_runtime_root_mount_does_not_protect_every_child(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))

    result = _janitor(
        root,
        run_store,
        session_store,
        docker_state=DockerReferenceState(active_mount_paths=frozenset({str(root)})),
    ).run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "eligible"
    assert workspace_decision.reason == "dry-run would delete"


def test_matching_docker_owner_reference_protects_child_of_shared_mount(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))

    result = _janitor(
        root,
        run_store,
        session_store,
        docker_state=DockerReferenceState(
            active_container_refs=frozenset({"mm:run-1"}),
            active_mount_paths=frozenset({str(root)}),
        ),
    ).run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "protected_active"
    assert workspace_decision.reason == "live Docker reference"


def test_mm_949_final_rescan_rechecks_live_docker_reference(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))
    docker_states = iter(
        (
            DockerReferenceState(),
            DockerReferenceState(active_mount_paths=frozenset({str(run_root)})),
        )
    )

    janitor = ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=_config(root, dry_run=False),
        docker_reference_provider=lambda: next(docker_states),
        now=lambda: NOW,
    )

    result = janitor.run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "protected_active"
    assert workspace_decision.reason == "failed rescan before delete"
    assert run_root.exists()


def test_mm_949_final_rescan_rechecks_filesystem_recency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from moonmind.workflows.temporal.runtime import cleanup

    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))

    def touch_during_size_walk(path: Path, **_kwargs: object) -> int:
        os.utime(path, (RECENT.timestamp(), RECENT.timestamp()))
        return 0

    monkeypatch.setattr(cleanup, "_path_size", touch_during_size_walk)
    result = _janitor(root, run_store, session_store, dry_run=False).run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "protected_active"
    assert workspace_decision.reason == "failed rescan before delete"
    assert run_root.exists()


def test_mm_949_stale_janitor_lock_is_recovered(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    lock_path = root / ".janitor.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text("stale-owner", encoding="utf-8")
    os.utime(lock_path, (OLD.timestamp(), OLD.timestamp()))
    run_store, session_store = _stores(root)

    result = _janitor(root, run_store, session_store).run()

    assert result.errors == ()
    assert not lock_path.exists()


def test_recent_unheld_janitor_lock_does_not_block_pass(tmp_path: Path) -> None:
    # A hard-killed worker leaves its lock file behind; the next pass must not
    # wait out the grace window for it.
    root = tmp_path / "agent_jobs"
    lock_path = root / ".janitor.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text("12345", encoding="utf-8")
    run_store, session_store = _stores(root)

    result = _janitor(root, run_store, session_store).run()

    assert result.errors == ()
    assert not lock_path.exists()


def test_held_janitor_lock_blocks_pass(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    lock_path = root / ".janitor.lock"
    lock_path.parent.mkdir(parents=True)
    run_store, session_store = _stores(root)
    holder = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with pytest.raises(OSError, match="held by another cleanup pass"):
            _janitor(root, run_store, session_store).run()

        assert lock_path.exists()
    finally:
        os.close(holder)


def test_janitor_lock_retries_when_its_file_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The previous holder unlinks the file and exits between this pass opening
    # it and locking it; the pass must lock the file now at the path, or a
    # second pass could run beside it.
    root = tmp_path / "agent_jobs"
    lock_path = root / ".janitor.lock"
    run_store, session_store = _stores(root)
    janitor = _janitor(root, run_store, session_store)
    real_flock = fcntl.flock
    replaced = False

    def flock_after_replacement(fd: int, operation: int) -> None:
        nonlocal replaced
        if not replaced:
            replaced = True
            lock_path.unlink()
            lock_path.write_text("", encoding="utf-8")
        real_flock(fd, operation)

    observed: list[str] = []
    run_pass = janitor._run_enabled_pass

    def probe_lock_then_run():
        probe = os.open(lock_path, os.O_RDWR)
        try:
            real_flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed.append("unlocked")
        except BlockingIOError:
            observed.append("locked")
        finally:
            os.close(probe)
        return run_pass()

    monkeypatch.setattr(cleanup_module.fcntl, "flock", flock_after_replacement)
    monkeypatch.setattr(janitor, "_run_enabled_pass", probe_lock_then_run)

    result = janitor.run()

    assert replaced
    assert observed == ["locked"]
    assert result.errors == ()
    assert not lock_path.exists()


def test_mm_949_cleanup_emits_progress_during_filesystem_walk(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    (run_root / "repo").mkdir()
    (run_root / "repo" / "README.md").write_text("done\n", encoding="utf-8")
    os.utime(run_root, (OLD.timestamp(), OLD.timestamp()))
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))
    progress: list[dict[str, object]] = []

    janitor = ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=_config(root, dry_run=True),
        progress_callback=lambda payload: progress.append(dict(payload)),
        now=lambda: NOW,
    )

    result = janitor.run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "eligible"
    assert {"classify", "size", "size_walk"}.issubset(
        {str(payload["phase"]) for payload in progress}
    )


def test_mm_949_enabled_delete_uses_rescan_and_deletes_records_after_retention(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))
    session_store.save(_session("sess-1", "terminated", root=root, agent_run_id="run-1"))
    os.utime(root / "managed_runs" / "run-1.json", (OLD.timestamp(), OLD.timestamp()))
    os.utime(
        root / "managed_sessions" / "sess-1.json",
        (OLD.timestamp(), OLD.timestamp()),
    )

    result = _janitor(root, run_store, session_store, dry_run=False).run()

    classifications = {(d.kind, Path(d.path).name): d.classification for d in result.decisions}
    assert classifications[("workspace", "run-1")] == "deleted"
    assert classifications[("run_record", "run-1.json")] == "deleted"
    assert classifications[("session_record", "sess-1.json")] == "deleted"
    assert result.scanned_record_files == 2
    assert result.deleted_samples
    assert result.deleted_samples[0].classification == "deleted"
    assert not run_root.exists()
    assert run_store.load("run-1") is None
    assert session_store.load("sess-1") is None


def test_mm_951_delete_budget_exhaustion_skips_size_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from moonmind.workflows.temporal.runtime import cleanup

    root = tmp_path / "agent_jobs"
    run_root = root / "run-1"
    _touch_old(run_root)
    run_store, session_store = _stores(root)
    run_store.save(_run("run-1", "completed", root=root))
    config = _config(root, dry_run=False)
    config = ManagedRuntimeCleanupConfig(
        enabled=config.enabled,
        dry_run=config.dry_run,
        workspace_retention=config.workspace_retention,
        artifact_retention=config.artifact_retention,
        record_retention=config.record_retention,
        grace=config.grace,
        max_delete_paths=0,
        max_delete_bytes=config.max_delete_bytes,
        lock_path=config.lock_path,
        runtime_store_root=config.runtime_store_root,
        artifact_root=config.artifact_root,
    )

    monkeypatch.setattr(
        cleanup,
        "_path_size",
        lambda *_args, **_kwargs: pytest.fail(
            "path budget must be checked before recursive size walks"
        ),
    )
    result = ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=config,
        now=lambda: NOW,
    ).run()

    workspace_decision = next(d for d in result.decisions if d.kind == "workspace")
    assert workspace_decision.classification == "budget_exhausted"
    assert result.delete_budget_exhausted == 1
    assert result.metrics["resource.workspace.budget_exhausted"] == 1
    assert workspace_decision.estimated_bytes == 0
    assert run_root.exists()


def test_mm_949_temporal_result_uses_bounded_samples(tmp_path: Path) -> None:
    root = tmp_path / "agent_jobs"
    run_store, session_store = _stores(root)
    for index in range(100):
        run_id = f"run-{index:03d}"
        _touch_old(root / run_id)
        run_store.save(_run(run_id, "completed", root=root))

    result = _janitor(root, run_store, session_store).run()
    payload = result.to_dict()

    assert len(result.decisions) > 20
    assert "decisions" not in payload
    assert len(payload["candidateSamples"]) == 20
    assert len(json.dumps(payload)) < 20_000

    error_payload = replace(
        result,
        errors=tuple(f"cleanup error {index}" for index in range(100)),
    ).to_dict()
    assert len(error_payload["errors"]) == 21
    assert error_payload["errors"][-1] == "80 additional cleanup errors"


def test_mm_949_cleanup_summary_only_bounds_errors_at_temporal_projection(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent_jobs"
    run_store, session_store = _stores(root)
    janitor = ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=_config(root),
        now=lambda: NOW,
    )
    decisions = tuple(
        ManagedRuntimeCleanupDecision(
            kind="workspace",
            path=f"store:workspaces/run-{index:03d}",
            ownership_root=None,
            classification="error",
            reason=f"cleanup error {index}",
        )
        for index in range(100)
    )

    result = janitor._summarize(
        decisions,
        scanned_run_records=0,
        scanned_session_records=0,
        errors=(),
    )
    payload = result.to_dict()

    assert len(result.errors) == 100
    assert len(payload["errors"]) == 21
    assert payload["errors"][-1] == "80 additional cleanup errors"


def test_mm_949_config_from_env_normalizes_artifact_root_and_caps() -> None:
    root = Path("/tmp/agent_jobs")
    config = ManagedRuntimeCleanupConfig.from_env(
        {
            "MOONMIND_AGENT_RUNTIME_STORE": str(root),
            "MOONMIND_AGENT_RUNTIME_ARTIFACTS": str(root),
            "MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED": "1",
            "MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN": "0",
            "MOONMIND_MANAGED_RUNTIME_WORKSPACE_RETENTION_DAYS": "7",
            "MOONMIND_MANAGED_RUNTIME_SAVED_TERMINAL_WORKSPACE_RETENTION_DAYS": "9",
            "MOONMIND_MANAGED_RUNTIME_ARTIFACT_RETENTION_DAYS": "11",
            "MOONMIND_MANAGED_RUNTIME_RECORD_RETENTION_DAYS": "13",
            "MOONMIND_MANAGED_RUNTIME_JANITOR_GRACE_SECONDS": "17",
            "MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_PATHS": "3",
            "MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_BYTES": "19",
            "MOONMIND_MANAGED_RUNTIME_JANITOR_LOCK_PATH": str(root / "lock"),
        }
    )

    assert config.enabled is True
    assert config.dry_run is False
    assert config.artifact_root == root / "artifacts"
    assert config.workspace_retention == timedelta(days=7)
    assert config.saved_terminal_workspace_retention == timedelta(days=9)
    assert config.artifact_retention == timedelta(days=11)
    assert config.record_retention == timedelta(days=13)
    assert config.grace == timedelta(seconds=17)
    assert config.max_delete_paths == 3
    assert config.max_delete_bytes == 19
    assert config.lock_path == root / "lock"


def test_managed_runtime_cleanup_config_has_operational_defaults() -> None:
    direct = ManagedRuntimeCleanupConfig()
    from_empty_env = ManagedRuntimeCleanupConfig.from_env({})

    for config in (direct, from_empty_env):
        assert config.enabled is True
        assert config.dry_run is False
        assert config.workspace_retention == timedelta(days=7)
        assert config.saved_terminal_workspace_retention == timedelta(days=3)
        assert config.artifact_retention == timedelta(days=7)
        assert config.record_retention is None
        assert config.grace == timedelta(hours=1)
        assert config.max_delete_paths == 100
        assert config.max_delete_bytes is None
        assert config.runtime_store_root == Path("/work/agent_jobs")
        assert config.artifact_root == Path("/work/agent_jobs/artifacts")


def test_pressure_watermark_follows_the_docker_storage_critical_watermark() -> None:
    key = "MOONMIND_DOCKER_STORAGE_CRITICAL_WATERMARK_PERCENT"

    assert ManagedRuntimeCleanupConfig().pressure_watermark_percent == 90
    assert ManagedRuntimeCleanupConfig.from_env({}).pressure_watermark_percent == 90
    assert (
        ManagedRuntimeCleanupConfig.from_env({key: "95"}).pressure_watermark_percent
        == 95
    )
    # A value that would evict at any usage keeps the safe default instead.
    for invalid in ("0", "1", "100", "lots"):
        config = ManagedRuntimeCleanupConfig.from_env({key: invalid})
        assert config.pressure_watermark_percent == 90


def test_pressure_free_floor_and_target_are_configurable_in_available_bytes() -> None:
    floor_key = "MOONMIND_MANAGED_RUNTIME_PRESSURE_FREE_FLOOR_BYTES"
    target_key = "MOONMIND_MANAGED_RUNTIME_PRESSURE_FREE_TARGET_BYTES"
    gib = 1 << 30

    # Omitting the settings and using their documented defaults agree.
    for default in (
        ManagedRuntimeCleanupConfig(),
        ManagedRuntimeCleanupConfig.from_env({}),
    ):
        assert default.pressure_free_floor_bytes == 10 * gib
        assert default.pressure_free_target_bytes == 20 * gib

    config = ManagedRuntimeCleanupConfig.from_env(
        {floor_key: str(5 * gib), target_key: str(8 * gib)}
    )
    assert (config.pressure_free_floor_bytes, config.pressure_free_target_bytes) == (
        5 * gib,
        8 * gib,
    )
    # A target below the floor would stop eviction while still under it.
    config = ManagedRuntimeCleanupConfig.from_env(
        {floor_key: str(5 * gib), target_key: str(gib)}
    )
    assert config.pressure_free_target_bytes == 5 * gib
    # Zero turns the floor off; the percent watermark still applies.
    config = ManagedRuntimeCleanupConfig.from_env({floor_key: "0"})
    assert config.pressure_free_floor_bytes == 0
    # Unparseable or negative values keep the defaults instead of evicting.
    for invalid in ("lots", "-1"):
        config = ManagedRuntimeCleanupConfig.from_env(
            {floor_key: invalid, target_key: invalid}
        )
        assert config.pressure_free_floor_bytes == 10 * gib
        assert config.pressure_free_target_bytes == 20 * gib


@pytest.mark.parametrize("value", ["", "0", "false", "FALSE", "no", "off"])
def test_managed_runtime_cleanup_false_boolean_overrides(value: str) -> None:
    enabled = ManagedRuntimeCleanupConfig.from_env(
        {"MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED": value}
    )
    dry_run = ManagedRuntimeCleanupConfig.from_env(
        {"MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN": value}
    )

    assert enabled.enabled is False
    assert dry_run.dry_run is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_managed_runtime_cleanup_true_boolean_overrides(value: str) -> None:
    enabled = ManagedRuntimeCleanupConfig.from_env(
        {"MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED": value}
    )
    dry_run = ManagedRuntimeCleanupConfig.from_env(
        {"MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN": value}
    )

    assert enabled.enabled is True
    assert dry_run.dry_run is True


def test_host_pressure_watermark_is_independent_of_guest_fallback() -> None:
    high = "MOONMIND_DOCKER_HOST_STORAGE_HIGH_WATERMARK_PERCENT"
    critical = "MOONMIND_DOCKER_HOST_STORAGE_CRITICAL_WATERMARK_PERCENT"
    guest = "MOONMIND_DOCKER_STORAGE_CRITICAL_WATERMARK_PERCENT"
    assert ManagedRuntimeCleanupConfig.from_env({critical: "97", guest: "lots"}).host_critical_watermark_percent == 97
    for invalid in ("0", "100", "90", "lots"):
        assert ManagedRuntimeCleanupConfig.from_env({critical: invalid}).host_critical_watermark_percent == 95
    assert ManagedRuntimeCleanupConfig.from_env({high: "95", critical: "95"}).host_critical_watermark_percent == 95


def test_git_cache_idle_cleanup_respects_read_lease_and_dry_run(tmp_path):
    import time

    from moonmind.omnigent.host_services.git_reference_cache import GitReferenceCache

    root = tmp_path / "agent_jobs"
    root.mkdir()
    run_store, session_store = _stores(root)
    cache = GitReferenceCache(root)
    cache.root.mkdir(mode=0o700)
    key = "a" * 64
    reference = cache.root / key
    reference.mkdir(mode=0o700)
    (reference / "objects").mkdir()
    (reference / "HEAD").write_text("ref: refs/heads/main\n")
    other = cache.root / ("b"*64)
    other.mkdir(mode=0o700)
    (other / "objects").mkdir()
    (other / "HEAD").write_text("ref: refs/heads/main\n")
    old = time.time() - 48*3600
    os.utime(other, (old, old))
    os.utime(reference, (old, old))
    report = _janitor(root, run_store, session_store, dry_run=True).run()
    assert report.scanned_workspace_roots == 0
    assert reference.exists() and other.exists()

    # Keep an originally fresh borrower active through expiry.
    os.utime(reference, None)
    with cache.borrow(key) as available:
        assert available
        os.utime(reference, (old, old))
        report = _janitor(root, run_store, session_store, dry_run=False).run()
        # The global shared lease blocks all generation deletion.
        assert reference.exists() and other.exists()
        assert report.metrics.get("resource.git_cache.deleted", 0) == 0
    report = _janitor(root, run_store, session_store, dry_run=False).run()
    assert not reference.exists() and not other.exists()
    assert report.metrics["resource.git_cache.deleted"] == 2
