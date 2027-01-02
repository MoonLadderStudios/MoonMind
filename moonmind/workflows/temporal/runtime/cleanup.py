"""Retained-state managed runtime cleanup classification.

Implements MM-949 from source issue MM-940.
"""

from __future__ import annotations

import asyncio
import enum
import errno
import fcntl
import json
import os
import re
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from moonmind.schemas.agent_runtime_models import (
    ManagedRunRecord,
    TERMINAL_AGENT_RUN_STATES,
)
from moonmind.schemas.managed_session_models import CodexManagedSessionRecord
from moonmind.workflows.temporal.runtime.docker_storage_maintenance import (
    CRITICAL_WATERMARK_ENV,
    DEFAULT_CRITICAL_WATERMARK_PERCENT,
    DiskUsageProvider,
    DockerStorageMaintenanceConfig, StoragePressureObservation, observe_storage_pressure,
)
from moonmind.workflows.temporal.runtime.managed_session_store import (
    TERMINAL_MANAGED_SESSION_STATUSES,
    ManagedSessionStore,
)
from moonmind.workflows.temporal.runtime.paths import managed_runtime_artifact_root
from moonmind.workflows.temporal.runtime.store import ManagedRunStore
from moonmind.workflows.temporal.runtime.workspace_locators import (
    SandboxWorkspaceRecordStore,
    WorkspaceLocatorResolutionError,
)

ManagedRuntimeCandidateKind = Literal[
    "workspace",
    "artifact",
    "run_record",
    "session_record",
]
ManagedRuntimeCleanupClassification = Literal[
    "already_absent",
    "protected_active",
    "protected_recent",
    "protected_shared",
    "protected_unreadable_owner",
    "protected_unsaved",
    "eligible",
    "deleted",
    "budget_exhausted",
    "skipped_unsafe_path",
    "skipped_ambiguous_owner",
    "error",
]

# Raw path keys read from an unreadable owner record. Ownership must be honored
# even when the record body no longer satisfies the current model.
_RAW_OWNED_PATH_KEYS = (
    "workspacePath",
    "workspace_path",
    "sessionWorkspacePath",
    "session_workspace_path",
    "artifactSpoolPath",
    "artifact_spool_path",
)
_RAW_ARTIFACT_REF_KEYS = (
    "logArtifactRef",
    "log_artifact_ref",
    "stdoutArtifactRef",
    "stdout_artifact_ref",
    "stderrArtifactRef",
    "stderr_artifact_ref",
    "mergedLogArtifactRef",
    "merged_log_artifact_ref",
    "diagnosticsRef",
    "diagnostics_ref",
    "observabilityEventsRef",
    "observability_events_ref",
    "latestCheckpointRef",
    "latest_checkpoint_ref",
)
_MAX_REPORTED_UNREADABLE_RECORDS = 20
_MAX_REPORTED_CLEANUP_ERRORS = 20

_FALSEY = frozenset({"", "0", "false", "no", "off"})

PRESSURE_FREE_FLOOR_ENV = "MOONMIND_MANAGED_RUNTIME_PRESSURE_FREE_FLOOR_BYTES"
PRESSURE_FREE_TARGET_ENV = "MOONMIND_MANAGED_RUNTIME_PRESSURE_FREE_TARGET_BYTES"
DEFAULT_PRESSURE_FREE_FLOOR_BYTES = 10 << 30
DEFAULT_PRESSURE_FREE_TARGET_BYTES = 20 << 30


def _bounded_cleanup_errors(errors: Sequence[str]) -> tuple[str, ...]:
    bounded = tuple(errors[:_MAX_REPORTED_CLEANUP_ERRORS])
    omitted = len(errors) - len(bounded)
    if omitted <= 0:
        return bounded
    return (*bounded, f"{omitted} additional cleanup errors")


@dataclass(frozen=True)
class ManagedRuntimeCleanupConfig:
    enabled: bool = True
    dry_run: bool = False
    workspace_retention: timedelta = timedelta(days=7)
    saved_terminal_workspace_retention: timedelta = timedelta(days=3)
    artifact_retention: timedelta = timedelta(days=7)
    record_retention: timedelta | None = None
    grace: timedelta = timedelta(hours=1)
    max_delete_paths: int = 100
    max_delete_bytes: int | None = None
    lock_path: Path = Path("/work/agent_jobs/.janitor.lock")
    runtime_store_root: Path = Path("/work/agent_jobs")
    artifact_root: Path = Path("/work/agent_jobs/artifacts")
    # Filesystem usage at which saved sandbox workspaces lose their remaining
    # retention, oldest first. Shared with Docker storage maintenance.
    pressure_watermark_percent: int = DEFAULT_CRITICAL_WATERMARK_PERCENT
    # Available bytes (excluding root-reserved blocks) below which the same
    # eviction starts, and the available bytes it then restores. Raw percent
    # alone misses a disk whose reserved blocks hide how little is left.
    pressure_free_floor_bytes: int = DEFAULT_PRESSURE_FREE_FLOOR_BYTES
    pressure_free_target_bytes: int = DEFAULT_PRESSURE_FREE_TARGET_BYTES
    host_data_path: Path | None = None
    host_critical_watermark_percent: int = 95

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None
    ) -> "ManagedRuntimeCleanupConfig":
        source = os.environ if env is None else env
        runtime_store_root = Path(
            source.get("MOONMIND_AGENT_RUNTIME_STORE", "/work/agent_jobs")
            or "/work/agent_jobs"
        )
        artifact_root = (
            managed_runtime_artifact_root()
            if env is None
            else runtime_store_root / "artifacts"
        )
        if env is not None:
            raw_artifact_root = source.get("MOONMIND_AGENT_RUNTIME_ARTIFACTS")
            if raw_artifact_root is not None:
                artifact_root = Path(raw_artifact_root or str(runtime_store_root))
                if artifact_root.name != "artifacts":
                    artifact_root = artifact_root / "artifacts"
        floor = _env_non_negative_int(
            source, PRESSURE_FREE_FLOOR_ENV, DEFAULT_PRESSURE_FREE_FLOOR_BYTES
        )
        return cls(
            enabled=_env_bool(
                source, "MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED", True
            ),
            dry_run=_env_bool(
                source, "MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN", False
            ),
            workspace_retention=timedelta(
                days=_env_int(
                    source, "MOONMIND_MANAGED_RUNTIME_WORKSPACE_RETENTION_DAYS", 7
                )
            ),
            saved_terminal_workspace_retention=timedelta(
                days=max(
                    3,
                    _env_int(
                        source,
                        "MOONMIND_MANAGED_RUNTIME_SAVED_TERMINAL_WORKSPACE_RETENTION_DAYS",
                        3,
                    ),
                )
            ),
            artifact_retention=timedelta(
                days=_env_int(
                    source, "MOONMIND_MANAGED_RUNTIME_ARTIFACT_RETENTION_DAYS", 7
                )
            ),
            record_retention=_env_optional_days(
                source, "MOONMIND_MANAGED_RUNTIME_RECORD_RETENTION_DAYS"
            ),
            grace=timedelta(
                seconds=_env_int(
                    source, "MOONMIND_MANAGED_RUNTIME_JANITOR_GRACE_SECONDS", 3600
                )
            ),
            max_delete_paths=max(
                0,
                _env_int(
                    source, "MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_PATHS", 100
                ),
            ),
            max_delete_bytes=_env_optional_int(
                source, "MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_BYTES"
            ),
            lock_path=Path(
                source.get(
                    "MOONMIND_MANAGED_RUNTIME_JANITOR_LOCK_PATH",
                    str(runtime_store_root / ".janitor.lock"),
                )
            ),
            runtime_store_root=runtime_store_root,
            artifact_root=artifact_root,
            pressure_watermark_percent=_pressure_watermark(source),
            host_data_path=(Path(source["MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR"]) if source.get("MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR") else None),
            host_critical_watermark_percent=_host_pressure_watermark(source),
            pressure_free_floor_bytes=floor,
            pressure_free_target_bytes=max(
                floor,
                _env_non_negative_int(
                    source,
                    PRESSURE_FREE_TARGET_ENV,
                    DEFAULT_PRESSURE_FREE_TARGET_BYTES,
                ),
            ),
        )


@dataclass(frozen=True)
class SandboxWorkspaceOwner:
    """Owner evidence for one ``temporal_sandbox/<workspace_id>`` workspace.

    Sandbox and Omnigent workspaces have no run/session record; their owner
    record names the workflow that materialized them, and existing-workspace
    claims name any other workflow still granted use of them.
    """

    workspace_id: str
    workflow_id: str = ""
    claim_grantees: tuple[str, ...] = ()
    record_paths: tuple[Path, ...] = ()
    error: str | None = None
    # The unsaved-work decision of a required save no verified save has
    # superseded; the workspace is the only copy.
    unsaved: Mapping[str, Any] | None = None
    # A verified save postdates every later use, so another copy exists.
    save_current: bool = False

    @property
    def workflow_ids(self) -> tuple[str, ...]:
        return (self.workflow_id, *self.claim_grantees)


@dataclass(frozen=True)
class ManagedRuntimeCleanupCandidate:
    kind: ManagedRuntimeCandidateKind
    path: Path
    ownership_root: Path | None = None
    run_records: tuple[ManagedRunRecord, ...] = ()
    session_records: tuple[CodexManagedSessionRecord, ...] = ()
    sandbox_owner: SandboxWorkspaceOwner | None = None
    quarantine: bool = False


@dataclass(frozen=True)
class ManagedRuntimeCleanupDecision:
    kind: ManagedRuntimeCandidateKind
    path: str
    ownership_root: str | None
    classification: ManagedRuntimeCleanupClassification
    reason: str
    newest_activity_at: datetime | None = None
    estimated_bytes: int = 0
    # Removed (or, in dry-run, selected) before retention under disk pressure.
    pressure: bool = False
    # Selected before the ordinary window; removed after final revalidation.
    saved_terminal_early: bool = False


@dataclass(frozen=True)
class ManagedRuntimeCleanupSample:
    kind: ManagedRuntimeCandidateKind
    path: str
    classification: ManagedRuntimeCleanupClassification
    reason: str
    estimated_bytes: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "path": self.path,
            "classification": self.classification,
            "reason": self.reason,
            "estimatedBytes": self.estimated_bytes,
        }


@dataclass(frozen=True)
class ManagedRuntimeCleanupResult:
    disabled: bool
    dry_run: bool
    scanned_run_records: int
    scanned_session_records: int
    scanned_workspace_roots: int
    scanned_artifact_dirs: int
    scanned_record_files: int
    protected_roots: int
    eligible_roots: int
    deleted_roots: int
    deleted_artifact_dirs: int
    deleted_record_files: int
    estimated_deleted_bytes: int
    skipped_active: int
    skipped_recent: int
    skipped_unsafe_path: int
    skipped_ambiguous_owner: int
    skipped_unreadable_owner: int
    skipped_unsaved: int
    unreadable_owner_records: int
    delete_budget_exhausted: int
    errors: tuple[str, ...]
    metrics: dict[str, int] = field(default_factory=dict)
    candidate_samples: tuple[ManagedRuntimeCleanupSample, ...] = ()
    deleted_samples: tuple[ManagedRuntimeCleanupSample, ...] = ()
    decisions: tuple[ManagedRuntimeCleanupDecision, ...] = ()
    pressure_evicted_roots: int = 0
    storage_usage_percent_before: int | None = None
    storage_usage_percent_after: int | None = None
    storage_pressure: "StoragePressureOutcome | None" = None
    saved_terminal_workspace_retention_days: int = 3
    available_bytes_before: int | None = None
    available_bytes_after: int | None = None
    workspace_protections: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "disabled": self.disabled,
            "dryRun": self.dry_run,
            "scannedRunRecords": self.scanned_run_records,
            "scannedSessionRecords": self.scanned_session_records,
            "scannedWorkspaceRoots": self.scanned_workspace_roots,
            "scannedArtifactDirs": self.scanned_artifact_dirs,
            "scannedRecordFiles": self.scanned_record_files,
            "protectedRoots": self.protected_roots,
            "eligibleRoots": self.eligible_roots,
            "deletedRoots": self.deleted_roots,
            "deletedArtifactDirs": self.deleted_artifact_dirs,
            "deletedRecordFiles": self.deleted_record_files,
            "estimatedDeletedBytes": self.estimated_deleted_bytes,
            "skippedActive": self.skipped_active,
            "skippedRecent": self.skipped_recent,
            "skippedUnsafePath": self.skipped_unsafe_path,
            "skippedAmbiguousOwner": self.skipped_ambiguous_owner,
            "skippedUnreadableOwner": self.skipped_unreadable_owner,
            "skippedUnsaved": self.skipped_unsaved,
            "unreadableOwnerRecords": self.unreadable_owner_records,
            "deleteBudgetExhausted": self.delete_budget_exhausted,
            "errors": list(_bounded_cleanup_errors(self.errors)),
            "metrics": dict(self.metrics),
            "candidateSamples": [
                sample.to_dict() for sample in self.candidate_samples
            ],
            "deletedSamples": [sample.to_dict() for sample in self.deleted_samples],
            "pressureEvictedRoots": self.pressure_evicted_roots,
            "savedTerminalWorkspaceRetentionDays": self.saved_terminal_workspace_retention_days,
            "availableBytesBefore": self.available_bytes_before,
            "availableBytesAfter": self.available_bytes_after,
            "workspaceProtections": dict(self.workspace_protections),
            "storageUsagePercentBefore": self.storage_usage_percent_before,
            "storageUsagePercentAfter": self.storage_usage_percent_after,
            **(self.storage_pressure.to_dict() if self.storage_pressure else {}),
        }


@dataclass(frozen=True)
class StoragePressureOutcome:
    """What one pass did about a full shared disk, in available bytes."""

    usage_percent_before: int
    usage_percent_after: int
    free_bytes_before: int
    free_bytes_after: int
    free_target_bytes: int
    relieved: bool
    # Why each remaining workspace was kept while pressure persisted.
    protections: Mapping[str, int] = field(default_factory=dict)
    before: StoragePressureObservation | None = None
    after: StoragePressureObservation | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "storageFreeBytesBefore": self.free_bytes_before,
            "storageFreeBytesAfter": self.free_bytes_after,
            "storageFreeTargetBytes": self.free_target_bytes,
            "storagePressureRelieved": self.relieved,
            "storagePressureProtections": dict(self.protections),
            "storagePressureBefore": self.before.to_dict() if self.before else None,
            "storagePressureAfter": self.after.to_dict() if self.after else None,
        }


@dataclass(frozen=True)
class UnreadableOwnerRecord:
    """One durable owner record that no longer satisfies its current model.

    The janitor cannot verify what such a record owns, so every path it names
    stays protected. The record file itself is reclaimable only once all of
    those paths are gone, which makes it a provable orphan.
    """

    path: Path
    kind: ManagedRuntimeCandidateKind
    error: str
    owned_paths: tuple[Path, ...] = ()


@dataclass
class _CleanupBudget:
    deleted_paths: int = 0
    deleted_bytes: int = 0


@dataclass(frozen=True)
class DockerReferenceState:
    active_container_refs: frozenset[str] = field(default_factory=frozenset)
    active_mount_paths: frozenset[str] = field(default_factory=frozenset)
    failed: bool = False
    reason: str | None = None


DockerReferenceProvider = Callable[[], DockerReferenceState | Mapping[str, object]]
CleanupProgressCallback = Callable[[Mapping[str, object]], None]
# Maps each workflow id Temporal reports closed to its close time (``None``
# when Temporal no longer retains the history). Omitted ids are open or
# unknown and keep their workspaces.
ClosedWorkflowProvider = Callable[[Sequence[str]], Mapping[str, datetime | None]]

_SANDBOX_STORE = "temporal_sandbox"
# Name ``_delete_candidate`` gives a path while it is being removed.
_QUARANTINE_NAME = re.compile(r"^\.gc-[0-9a-f]{32}-(?P<original>.+)$")
_CLOSED_WORKFLOW_STATUSES = frozenset(
    {"COMPLETED", "FAILED", "CANCELED", "TERMINATED", "TIMED_OUT"}
)


class _OwnerLookup(enum.Enum):
    """Outcome of asking Temporal whether one owner workflow has closed."""

    CLOSED = enum.auto()
    OPEN = enum.auto()
    FAILED = enum.auto()


class ClosedWorkflowLookupError(RuntimeError):
    """Some owner lookups failed; ``closed`` holds the answers that succeeded.

    The failed workflows are treated as open, so their workspaces stay
    protected, while the error keeps the Temporal outage visible.
    """

    def __init__(
        self, closed: Mapping[str, datetime | None], failed: Sequence[str]
    ) -> None:
        self.closed = dict(closed)
        self.failed = tuple(failed)
        super().__init__(
            f"owner workflow lookup failed for {len(self.failed)} workflow(s): "
            + ", ".join(self.failed[:5])
        )


async def resolve_closed_workflows(
    workflow_ids: Iterable[str],
    *,
    describe: Callable[[str], Awaitable[Any]],
    concurrency: int = 16,
) -> dict[str, datetime | None]:
    """Return close times for the workflows Temporal reports closed.

    A workflow whose history Temporal no longer retains closed before the
    namespace retention window, so it is closed with an unknown time.
    Running workflows are omitted and stay protected. Failed lookups are
    omitted too, then raised together as :class:`ClosedWorkflowLookupError`
    carrying the answers that did succeed.
    """

    from temporalio.service import RPCError, RPCStatusCode

    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def lookup(
        workflow_id: str,
    ) -> tuple[str, _OwnerLookup, datetime | None]:
        async with semaphore:
            try:
                description = await describe(workflow_id)
            except RPCError as exc:
                if exc.status == RPCStatusCode.NOT_FOUND:
                    return workflow_id, _OwnerLookup.CLOSED, None
                return workflow_id, _OwnerLookup.FAILED, None
            except Exception:
                return workflow_id, _OwnerLookup.FAILED, None
        status = getattr(getattr(description, "status", None), "name", None)
        if status not in _CLOSED_WORKFLOW_STATUSES:
            return workflow_id, _OwnerLookup.OPEN, None
        close_time = getattr(description, "close_time", None)
        return (
            workflow_id,
            _OwnerLookup.CLOSED,
            _ensure_aware(close_time) if isinstance(close_time, datetime) else None,
        )

    ids = [workflow_id for workflow_id in dict.fromkeys(workflow_ids) if workflow_id]
    results = await asyncio.gather(*(lookup(workflow_id) for workflow_id in ids))
    closed = {
        workflow_id: closed_at
        for workflow_id, outcome, closed_at in results
        if outcome is _OwnerLookup.CLOSED
    }
    failed = [
        workflow_id
        for workflow_id, outcome, _ in results
        if outcome is _OwnerLookup.FAILED
    ]
    if failed:
        raise ClosedWorkflowLookupError(closed, failed)
    return closed


class _SandboxWorkspaceClaimed(Exception):
    """A sandbox workspace gained an open claim before it could be removed."""


class _SandboxWorkspaceUnsaved(Exception):
    """A sandbox workspace became the only copy of unsaved work before removal."""


class ManagedRuntimeWorkspaceJanitor:
    """Classify and optionally delete retained managed-runtime filesystem state."""

    def __init__(
        self,
        *,
        run_store: ManagedRunStore,
        session_store: ManagedSessionStore,
        config: ManagedRuntimeCleanupConfig | None = None,
        docker_reference_provider: DockerReferenceProvider | None = None,
        closed_workflow_provider: ClosedWorkflowProvider | None = None,
        progress_callback: CleanupProgressCallback | None = None,
        now: Callable[[], datetime] | None = None,
        storage_usage_provider: DiskUsageProvider | None = None,
    ) -> None:
        self._run_store = run_store
        self._session_store = session_store
        self._config = config or ManagedRuntimeCleanupConfig.from_env()
        self._docker_reference_provider = docker_reference_provider
        self._closed_workflow_provider = closed_workflow_provider
        # Without a usage reading the janitor never evicts before retention.
        self._storage_usage_provider = storage_usage_provider
        self._progress_callback = progress_callback
        self._now = now or (lambda: datetime.now(tz=UTC))
        self._unreadable_protected_paths: frozenset[Path] = frozenset()
        self._sandbox_store = SandboxWorkspaceRecordStore(
            self._config.runtime_store_root
        )
        self._closed_workflows: dict[str, datetime | None] = {}
        self._pass_errors: list[str] = []

    def run(self) -> ManagedRuntimeCleanupResult:
        config = self._config
        if not config.enabled:
            unreadable_count = 0
            try:
                run_records, session_records, unreadable = self._load_owner_records()
                scanned_run_records = len(run_records)
                scanned_session_records = len(session_records)
                unreadable_count = len(unreadable)
                errors: tuple[str, ...] = _unreadable_record_errors(unreadable)
            except OSError as exc:
                scanned_run_records = 0
                scanned_session_records = 0
                errors = (f"unreadable_store: {exc}",)
            return ManagedRuntimeCleanupResult(
                disabled=True,
                dry_run=config.dry_run,
                saved_terminal_workspace_retention_days=max(
                    3, config.saved_terminal_workspace_retention.days
                ),
                scanned_run_records=scanned_run_records,
                scanned_session_records=scanned_session_records,
                scanned_workspace_roots=0,
                scanned_artifact_dirs=0,
                protected_roots=0,
                eligible_roots=0,
                deleted_roots=0,
                deleted_artifact_dirs=0,
                deleted_record_files=0,
                estimated_deleted_bytes=0,
                skipped_active=0,
                skipped_recent=0,
                skipped_unsafe_path=0,
                skipped_ambiguous_owner=0,
                skipped_unreadable_owner=0,
                skipped_unsaved=0,
                unreadable_owner_records=unreadable_count,
                scanned_record_files=0,
                delete_budget_exhausted=0,
                errors=errors,
            )
        with _JanitorLock(config.lock_path):
            return self._run_enabled_pass()

    def _run_enabled_pass(self) -> ManagedRuntimeCleanupResult:
        errors: list[str] = []
        self._pass_errors = errors
        try:
            run_records, session_records, unreadable = self._load_owner_records()
        except OSError as exc:
            return self._empty_enabled_error(f"unreadable_store: {exc}")
        errors.extend(_unreadable_record_errors(unreadable))
        docker_state = self._docker_reference_state()
        if docker_state.failed:
            errors.append(docker_state.reason or "docker_reference_scan_failed")
        candidates = self._build_candidates(
            run_records, session_records, unreadable=unreadable
        )
        self._refresh_closed_workflows(candidates, errors=errors)
        available_before = self._available_storage_bytes(errors)
        budget = _CleanupBudget()
        decisions: list[ManagedRuntimeCleanupDecision] = []
        for index, candidate in enumerate(candidates):
            self._emit_progress("classify", candidate, index=index, total=len(candidates))
            decisions.append(
                self._classify_candidate(
                    candidate,
                    docker_state=docker_state,
                    budget=budget,
                )
            )
        storage_pressure = self._relieve_storage_pressure(
            candidates,
            decisions,
            docker_state=docker_state,
            budget=budget,
            errors=errors,
        )
        decisions.extend(
            self._classify_unreadable_records(
                unreadable,
                docker_state=docker_state,
                budget=budget,
            )
        )
        available_after = self._available_storage_bytes(errors)
        return self._summarize(
            tuple(decisions),
            scanned_run_records=len(run_records),
            scanned_session_records=len(session_records),
            unreadable_owner_records=len(unreadable),
            errors=tuple(errors),
            storage_pressure=storage_pressure,
            available_bytes_before=available_before,
            available_bytes_after=available_after,
        )

    def _available_storage_bytes(self, errors: list[str]) -> int | None:
        if self._storage_usage_provider is None:
            return None
        try:
            return self._storage_usage_provider(self._config.runtime_store_root).free
        except (OSError, ValueError) as exc:
            errors.append(f"storage usage unavailable: {exc}")
            return None

    def _relieve_storage_pressure(
        self,
        candidates: Sequence[ManagedRuntimeCleanupCandidate],
        decisions: list[ManagedRuntimeCleanupDecision],
        *,
        docker_state: DockerReferenceState,
        budget: _CleanupBudget,
        errors: list[str],
    ) -> StoragePressureOutcome | None:
        """Evict the oldest saved sandbox workspaces while the disk is critical.

        Retention keeps finished checkouts for debugging, never at the cost of
        the shared disk every artifact write needs. The disk is critical at the
        percent watermark or when available bytes fall below the free floor;
        ``free`` excludes root-reserved blocks, which raw percent also omits.
        Closed-owner sandbox workspaces past the grace window whose verified
        save is current then lose their remaining retention, oldest first,
        until usage is below the watermark and available bytes reach the free
        target. A workspace without that positive evidence may hold the only
        copy of its work and keeps full retention. Every other gate still
        applies: open owners or claims, live mounts and an unsuperseded
        unsaved-work marker keep the workspace. When the target is not met,
        the outcome counts the protections that kept the remaining workspaces.
        """

        provider = self._storage_usage_provider
        if provider is None:
            return None
        root = self._config.runtime_store_root
        storage_config = DockerStorageMaintenanceConfig(
            data_path=root, host_data_path=self._config.host_data_path,
            critical_watermark_percent=self._config.pressure_watermark_percent,
            host_critical_watermark_percent=self._config.host_critical_watermark_percent,
            workspace_min_free_bytes=self._config.pressure_free_floor_bytes,
        )
        before = observe_storage_pressure(storage_config, disk_usage=provider)
        usage = before.workspace
        if usage is None:
            errors.append("workspace storage usage unavailable")
            return None
        observation = before
        if before.host_observation == "unavailable":
            errors.append("host storage usage unavailable")
        total = usage.total
        used, free = usage.used, usage.free
        before_percent, before_free = _percent(used, total), free
        watermark = self._config.pressure_watermark_percent
        floor = self._config.pressure_free_floor_bytes
        target = max(floor, self._config.pressure_free_target_bytes) if floor else 0

        def relieved() -> bool:
            return used * 100 < total * watermark and free >= target and not observation.host_critical

        critical = used * 100 >= total * watermark or free < floor or before.host_critical
        order = sorted(
            (
                index
                for index, candidate in enumerate(candidates)
                if self._pressure_evictable(candidate, decisions[index])
            ),
            key=lambda index: decisions[index].newest_activity_at,  # type: ignore[arg-type,return-value]
        )
        for index in order if critical else ():
            if relieved():
                break
            decision = self._classify_candidate(
                candidates[index],
                docker_state=docker_state,
                budget=budget,
                pressure=True,
            )
            if decision.classification == "deleted":
                decision = replace(
                    decision,
                    pressure=True,
                    reason="deleted under critical storage pressure",
                )
            elif decision.classification == "eligible":
                decision = replace(
                    decision,
                    pressure=True,
                    reason="dry-run would delete under critical storage pressure",
                )
            decisions[index] = decision
            if (
                decision.classification == "budget_exhausted"
                and budget.deleted_paths >= self._config.max_delete_paths
            ):
                break
            if decision.classification == "eligible":
                used -= decision.estimated_bytes
                free += decision.estimated_bytes
            elif decision.classification == "deleted":
                observation = observe_storage_pressure(storage_config, disk_usage=provider)
                usage = observation.workspace
                if usage is None or (before.host_critical and observation.host is None):
                    errors.append("storage usage unavailable after reclamation")
                    break
                used, free = usage.used, usage.free
        done = (not critical or relieved()) and observation.workspace is not None and not (before.host_critical and observation.host is None)
        return StoragePressureOutcome(
            usage_percent_before=before_percent,
            usage_percent_after=_percent(used, total),
            free_bytes_before=before_free,
            free_bytes_after=free,
            free_target_bytes=target,
            relieved=done,
            protections={} if done else self._pressure_protections(
                candidates, decisions
            ),
            before=before, after=observation,
        )

    def _pressure_protections(
        self,
        candidates: Sequence[ManagedRuntimeCleanupCandidate],
        decisions: Sequence[ManagedRuntimeCleanupDecision],
    ) -> dict[str, int]:
        """Count why each remaining workspace survived a critical disk."""

        counts: dict[str, int] = {}
        for candidate, decision in zip(candidates, decisions):
            if candidate.kind != "workspace" or decision.classification in {
                "deleted",
                "eligible",
                "already_absent",
            }:
                continue
            reason: str = decision.classification
            if reason == "protected_recent":
                owner = candidate.sandbox_owner
                reason = (
                    "within_grace"
                    if owner is not None and owner.save_current
                    else "save_not_confirmed"
                )
            counts[reason] = counts.get(reason, 0) + 1
        return dict(sorted(counts.items()))

    def _pressure_evictable(
        self,
        candidate: ManagedRuntimeCleanupCandidate,
        decision: ManagedRuntimeCleanupDecision,
    ) -> bool:
        """Only retention keeps this saved sandbox workspace."""

        return (
            candidate.kind == "workspace"
            and candidate.sandbox_owner is not None
            and candidate.sandbox_owner.save_current
            and not candidate.quarantine
            and decision.classification == "protected_recent"
            and decision.newest_activity_at is not None
            and self._now() - decision.newest_activity_at >= self._config.grace
        )

    def _quarantine_candidates(self) -> tuple[ManagedRuntimeCleanupCandidate, ...]:
        """Resume interrupted deletion through normal safety/budget gates."""

        root = self._config.runtime_store_root
        candidates: dict[Path, ManagedRuntimeCleanupCandidate] = {}
        for parent in dict.fromkeys(
            (
                root,
                root / "workspaces",
                root / _SANDBOX_STORE,
                self._config.artifact_root,
            )
        ):
            try:
                paths = sorted(parent.iterdir())
            except FileNotFoundError:
                continue
            except OSError as exc:
                self._pass_errors.append(f"quarantine scan failed for {parent}: {exc}")
                continue
            for path in paths:
                match = _QUARANTINE_NAME.fullmatch(path.name)
                if match is None:
                    continue
                candidates[path] = ManagedRuntimeCleanupCandidate(
                    kind=(
                        "artifact"
                        if parent == self._config.artifact_root
                        else "workspace"
                    ),
                    path=path,
                    ownership_root=path.with_name(match.group("original")),
                    quarantine=True,
                )
        return tuple(candidates.values())

    def _load_owner_records(
        self,
    ) -> tuple[
        tuple[ManagedRunRecord, ...],
        tuple[CodexManagedSessionRecord, ...],
        tuple[UnreadableOwnerRecord, ...],
    ]:
        """Read every durable owner record, isolating unreadable ones.

        A record that no longer satisfies its model (for example a payload
        written before a field rename) must not hide every other candidate from
        reclamation. Such a record is returned separately so the janitor can
        fail closed for the paths it names and report it.
        """

        run_records: list[ManagedRunRecord] = []
        session_records: list[CodexManagedSessionRecord] = []
        unreadable: list[UnreadableOwnerRecord] = []
        for kind, store in (
            ("run_record", self._run_store),
            ("session_record", self._session_store),
        ):
            for path, record, error in store.iter_all_entries():
                if error is not None:
                    unreadable.append(
                        UnreadableOwnerRecord(
                            path=path,
                            kind=kind,  # type: ignore[arg-type]
                            error=error,
                            owned_paths=_raw_owned_paths(
                                path, artifact_root=self._config.artifact_root
                            ),
                        )
                    )
                    continue
                if kind == "run_record":
                    run_records.append(record)  # type: ignore[arg-type]
                else:
                    session_records.append(record)  # type: ignore[arg-type]
        return tuple(run_records), tuple(session_records), tuple(unreadable)

    def _classify_unreadable_records(
        self,
        unreadable: Sequence[UnreadableOwnerRecord],
        *,
        docker_state: DockerReferenceState,
        budget: _CleanupBudget,
    ) -> list[ManagedRuntimeCleanupDecision]:
        """Reclaim only unreadable owner records proven to own nothing."""

        decisions: list[ManagedRuntimeCleanupDecision] = []
        for entry in unreadable:
            candidate = ManagedRuntimeCleanupCandidate(kind=entry.kind, path=entry.path)
            if not entry.owned_paths:
                decisions.append(
                    self._decision(
                        candidate,
                        "skipped_ambiguous_owner",
                        "unreadable owner record without inferable paths",
                    )
                )
                continue
            retention = self._config.record_retention
            if retention is None:
                decisions.append(
                    self._decision(
                        candidate,
                        "protected_recent",
                        "record retention disabled",
                    )
                )
                continue
            if any(path.exists() for path in entry.owned_paths):
                decisions.append(
                    self._decision(
                        candidate,
                        "protected_unreadable_owner",
                        "unreadable owner record still names existing paths",
                    )
                )
                continue
            if docker_state.failed:
                decisions.append(
                    self._decision(
                        candidate,
                        "protected_active",
                        docker_state.reason or "docker reference scan failed",
                    )
                )
                continue
            try:
                newest = _path_mtime(entry.path)
            except OSError as exc:
                decisions.append(
                    self._decision(candidate, "error", f"filesystem error: {exc}")
                )
                continue
            if newest is None or self._now() - newest < retention:
                decisions.append(
                    self._decision(
                        candidate,
                        "protected_recent",
                        "record retention window has not elapsed",
                        newest,
                    )
                )
                continue
            if budget.deleted_paths >= self._config.max_delete_paths:
                decisions.append(
                    self._decision(
                        candidate, "budget_exhausted", "delete path cap reached", newest
                    )
                )
                continue
            if self._config.dry_run:
                decisions.append(
                    self._decision(
                        candidate, "eligible", "dry-run would delete orphan record", newest
                    )
                )
                continue
            try:
                entry.path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                decisions.append(
                    self._decision(candidate, "error", f"filesystem error: {exc}")
                )
                continue
            budget.deleted_paths += 1
            decisions.append(
                self._decision(
                    candidate, "deleted", "deleted orphan unreadable record", newest
                )
            )
        return decisions

    def _empty_enabled_error(self, error: str) -> ManagedRuntimeCleanupResult:
        return ManagedRuntimeCleanupResult(
            disabled=False,
            dry_run=self._config.dry_run,
            saved_terminal_workspace_retention_days=max(
                3, self._config.saved_terminal_workspace_retention.days
            ),
            scanned_run_records=0,
            scanned_session_records=0,
            scanned_workspace_roots=0,
            scanned_artifact_dirs=0,
            protected_roots=0,
            eligible_roots=0,
            deleted_roots=0,
            deleted_artifact_dirs=0,
            deleted_record_files=0,
            estimated_deleted_bytes=0,
            skipped_active=0,
            skipped_recent=0,
            skipped_unsafe_path=0,
            skipped_ambiguous_owner=0,
            skipped_unreadable_owner=0,
            skipped_unsaved=0,
            unreadable_owner_records=0,
            scanned_record_files=0,
            delete_budget_exhausted=0,
            errors=(error,),
        )

    def _build_candidates(
        self,
        run_records: Sequence[ManagedRunRecord],
        session_records: Sequence[CodexManagedSessionRecord],
        *,
        unreadable: Sequence[UnreadableOwnerRecord] = (),
    ) -> tuple[ManagedRuntimeCleanupCandidate, ...]:
        self._unreadable_protected_paths = self._protected_paths_for_unreadable(
            unreadable
        )
        groups: dict[Path, dict[str, list[object]]] = defaultdict(
            lambda: {"runs": [], "sessions": []}
        )
        sandbox_owners = self._sandbox_owners()
        ambiguous: list[ManagedRuntimeCleanupCandidate] = []
        for record in run_records:
            root = self._ownership_root_for_path(record.workspace_path)
            if root is None:
                if record.workspace_path:
                    ambiguous.append(
                        ManagedRuntimeCleanupCandidate(
                            kind="workspace",
                            path=Path(record.workspace_path),
                            run_records=(record,),
                        )
                    )
                continue
            groups[root]["runs"].append(record)
        for record in session_records:
            roots = {
                self._ownership_root_for_path(record.workspace_path),
                self._ownership_root_for_path(record.session_workspace_path),
            }
            roots.discard(None)
            if not roots:
                ambiguous.append(
                    ManagedRuntimeCleanupCandidate(
                        kind="workspace",
                        path=Path(record.workspace_path),
                        session_records=(record,),
                    )
                )
                continue
            for root in roots:
                assert root is not None
                groups[root]["sessions"].append(record)
        candidates = [
            ManagedRuntimeCleanupCandidate(
                kind="workspace",
                path=root,
                ownership_root=root,
                run_records=tuple(values["runs"]),  # type: ignore[arg-type]
                session_records=tuple(values["sessions"]),  # type: ignore[arg-type]
                sandbox_owner=sandbox_owners.get(root),
            )
            for root, values in sorted(groups.items(), key=lambda item: str(item[0]))
        ]
        known_roots = {candidate.path for candidate in candidates}
        candidates.extend(self._workspace_path_candidates(known_roots))
        candidates.extend(
            ManagedRuntimeCleanupCandidate(
                kind="workspace",
                path=path,
                ownership_root=path,
                sandbox_owner=owner,
            )
            for path, owner in sandbox_owners.items()
            if path not in known_roots
        )
        candidates.extend(ambiguous)
        candidates.extend(self._artifact_candidates(run_records, session_records))
        candidates.extend(self._record_candidates(run_records, session_records))
        quarantines = self._quarantine_candidates()
        quarantine_paths = {candidate.path for candidate in quarantines}
        return (
            *quarantines,
            *(
                candidate
                for candidate in candidates
                if candidate.path not in quarantine_paths
            ),
        )

    def _workspace_path_candidates(
        self, known_roots: set[Path]
    ) -> list[ManagedRuntimeCleanupCandidate]:
        runtime_root = self._config.runtime_store_root
        candidates: list[ManagedRuntimeCleanupCandidate] = []
        workspace_parent = runtime_root / "workspaces"
        if workspace_parent.exists():
            for path in sorted(child for child in workspace_parent.iterdir() if child.is_dir()):
                if path not in known_roots:
                    candidates.append(
                        ManagedRuntimeCleanupCandidate(
                            kind="workspace",
                            path=path,
                            ownership_root=path,
                        )
                    )
        if runtime_root.exists():
            reserved = {
                "artifacts",
                "managed_runs",
                "managed_sessions",
                "workspaces",
                _SANDBOX_STORE,
            }
            for path in sorted(child for child in runtime_root.iterdir() if child.is_dir()):
                if path.name in reserved or path in known_roots:
                    continue
                candidates.append(
                    ManagedRuntimeCleanupCandidate(
                        kind="workspace",
                        path=path,
                        ownership_root=path,
                    )
                )
        return candidates

    def _sandbox_owners(self) -> dict[Path, SandboxWorkspaceOwner | None]:
        """Map each sandbox workspace to its owner record (``None`` if absent).

        The record store and deletion quarantines are dot-prefixed and are
        never workspaces themselves.
        """

        sandbox_root = self._config.runtime_store_root / _SANDBOX_STORE
        if not sandbox_root.is_dir():
            return {}
        return {
            path: self._sandbox_owner(path.name)
            for path in sorted(sandbox_root.iterdir())
            if path.is_dir() and not path.name.startswith(".")
        }

    def _sandbox_owner(self, workspace_id: str) -> SandboxWorkspaceOwner | None:
        store = self._sandbox_store
        try:
            record = store.load(workspace_id)
        except (OSError, ValueError) as exc:
            return SandboxWorkspaceOwner(workspace_id=workspace_id, error=str(exc))
        if record is None:
            return None
        try:
            grantees = store.active_claim_grantees(workspace_id, now=self._now())
            record_paths = store.record_paths(workspace_id)
            unsaved = store.read_unsaved(workspace_id)
            save_current = store.save_is_current(workspace_id)
            unsaved_superseded = unsaved is not None and store.unsaved_superseded(
                workspace_id
            )
        except (OSError, ValueError) as exc:
            return SandboxWorkspaceOwner(
                workspace_id=workspace_id,
                workflow_id=record.workflow_id,
                error=str(exc),
            )
        return SandboxWorkspaceOwner(
            workspace_id=workspace_id,
            workflow_id=record.workflow_id,
            claim_grantees=grantees,
            record_paths=record_paths,
            unsaved=None if unsaved_superseded else unsaved,
            save_current=save_current,
        )

    def _unsaved_protects(self, candidate: ManagedRuntimeCleanupCandidate) -> bool:
        # An elapsed retention window is not a save: the only copy stays until
        # a verified save newer than the failed one holds its work.
        owner = candidate.sandbox_owner
        return owner is not None and owner.unsaved is not None

    def _unsaved_reason(self, owner: SandboxWorkspaceOwner) -> str:
        unsaved = owner.unsaved or {}
        window = datetime.fromisoformat(unsaved["retainUntil"])
        return (
            "required save incomplete (locally_retained_but_unsaved, "
            f"{unsaved.get('reasonCode') or 'unknown'}); retention window "
            f"{'ended' if self._now() >= window else 'ends'} {window.isoformat()}, "
            "kept until a verified save"
        )

    def _refresh_closed_workflows(
        self,
        candidates: Iterable[ManagedRuntimeCleanupCandidate],
        *,
        errors: list[str] | None = None,
    ) -> None:
        """Ask Temporal which sandbox owners and claim holders have closed."""

        workflow_ids = sorted(
            {
                workflow_id
                for candidate in candidates
                if candidate.sandbox_owner is not None
                for workflow_id in candidate.sandbox_owner.workflow_ids
                if workflow_id
            }
        )
        if not workflow_ids:
            return
        for workflow_id in workflow_ids:
            self._closed_workflows.pop(workflow_id, None)
        if self._closed_workflow_provider is None:
            return
        try:
            closed = self._closed_workflow_provider(workflow_ids)
        except ClosedWorkflowLookupError as exc:
            # Keep the answers Temporal gave; the failed owners stay protected.
            closed = exc.closed
            (errors if errors is not None else self._pass_errors).append(str(exc))
        except Exception as exc:
            (errors if errors is not None else self._pass_errors).append(
                f"owner workflow lookup failed: {exc}"
            )
            return
        for workflow_id in workflow_ids:
            if workflow_id in closed:
                self._closed_workflows[workflow_id] = closed[workflow_id]

    def _sandbox_claim_open(self, candidate: ManagedRuntimeCleanupCandidate) -> bool:
        owner = candidate.sandbox_owner
        return owner is not None and any(
            grantee not in self._closed_workflows for grantee in owner.claim_grantees
        )

    def _artifact_candidates(
        self,
        run_records: Sequence[ManagedRunRecord],
        session_records: Sequence[CodexManagedSessionRecord],
    ) -> list[ManagedRuntimeCleanupCandidate]:
        refs_by_job: dict[str, dict[str, list[object]]] = defaultdict(
            lambda: {"runs": [], "sessions": []}
        )
        for record in run_records:
            for ref in _run_artifact_refs(record):
                job = _artifact_job_id(ref)
                if job:
                    refs_by_job[job]["runs"].append(record)
        for record in session_records:
            for ref in record.published_artifact_refs():
                job = _artifact_job_id(ref)
                if job:
                    refs_by_job[job]["sessions"].append(record)
        candidates: list[ManagedRuntimeCleanupCandidate] = []
        root = self._config.artifact_root
        if root.exists():
            for path in sorted(child for child in root.iterdir() if child.is_dir()):
                values = refs_by_job.get(path.name, {"runs": [], "sessions": []})
                candidates.append(
                    ManagedRuntimeCleanupCandidate(
                        kind="artifact",
                        path=path,
                        ownership_root=path,
                        run_records=tuple(values["runs"]),  # type: ignore[arg-type]
                        session_records=tuple(values["sessions"]),  # type: ignore[arg-type]
                    )
                )
        return candidates

    def _record_candidates(
        self,
        run_records: Sequence[ManagedRunRecord],
        session_records: Sequence[CodexManagedSessionRecord],
    ) -> list[ManagedRuntimeCleanupCandidate]:
        if self._config.record_retention is None:
            return []
        runtime_root = self._config.runtime_store_root
        return [
            *(
                ManagedRuntimeCleanupCandidate(
                    kind="run_record",
                    path=runtime_root / "managed_runs" / f"{record.run_id}.json",
                    run_records=(record,),
                )
                for record in run_records
            ),
            *(
                ManagedRuntimeCleanupCandidate(
                    kind="session_record",
                    path=runtime_root
                    / "managed_sessions"
                    / f"{record.session_id}.json",
                    session_records=(record,),
                )
                for record in session_records
            ),
        ]

    def _protected_paths_for_unreadable(
        self,
        unreadable: Sequence[UnreadableOwnerRecord],
    ) -> frozenset[Path]:
        """Return every path an unreadable owner record may still own."""

        protected: set[Path] = set()
        for entry in unreadable:
            for owned in entry.owned_paths:
                protected.add(owned)
                root = self._ownership_root_for_path(str(owned))
                if root is not None:
                    protected.add(root)
        return frozenset(protected)

    def _ownership_root_for_path(self, raw_path: str | None) -> Path | None:
        if not raw_path:
            return None
        path = Path(raw_path)
        runtime_root = self._config.runtime_store_root
        for store_root in (runtime_root / "workspaces", runtime_root / _SANDBOX_STORE):
            try:
                relative = path.absolute().relative_to(store_root.absolute())
            except (OSError, ValueError):
                # Paths outside this store fall through to the next check.
                continue
            # A store is never itself one workspace's ownership root.
            return store_root / relative.parts[0] if relative.parts else None
        try:
            relative = path.absolute().relative_to(runtime_root.absolute())
            if relative.parts and relative.parts[0] not in {
                "artifacts",
                "managed_runs",
                "managed_sessions",
                "workspaces",
            }:
                return runtime_root / relative.parts[0]
        except (OSError, ValueError):
            # Paths outside the runtime root have no cleanup ownership root.
            pass
        return None

    def _classify_candidate(
        self,
        candidate: ManagedRuntimeCleanupCandidate,
        *,
        docker_state: DockerReferenceState,
        budget: _CleanupBudget,
        pressure: bool = False,
    ) -> ManagedRuntimeCleanupDecision:
        path = candidate.path
        kind = candidate.kind
        try:
            if not self._path_allowed(kind, path):
                return self._decision(candidate, "skipped_unsafe_path", "unsafe path")
            if path.is_symlink():
                return self._decision(
                    candidate, "skipped_unsafe_path", "candidate path is a symlink"
                )
            if not path.exists():
                return self._decision(
                    candidate, "already_absent", "candidate path no longer exists"
                )
            if self._unreadable_owner_protects(candidate):
                return self._decision(
                    candidate,
                    "protected_unreadable_owner",
                    "owner record is unreadable",
                )
            if kind == "workspace" and candidate.ownership_root is None:
                return self._decision(
                    candidate,
                    "skipped_ambiguous_owner",
                    "ownership root could not be derived",
                )
            if candidate.sandbox_owner is not None and candidate.sandbox_owner.error:
                return self._decision(
                    candidate,
                    "protected_unreadable_owner",
                    "sandbox workspace owner record is unreadable",
                )
            if (
                kind == "workspace"
                and not candidate.run_records
                and not candidate.session_records
                and candidate.sandbox_owner is None
                and not candidate.quarantine
            ):
                return self._decision(
                    candidate,
                    "skipped_ambiguous_owner",
                    "no durable owner records reference candidate",
                )
            if docker_state.failed:
                return self._decision(
                    candidate,
                    "protected_active",
                    docker_state.reason or "docker reference scan failed",
                )
            if self._has_active_owner(candidate):
                classification: ManagedRuntimeCleanupClassification = (
                    "protected_shared"
                    if kind == "workspace"
                    and (
                        len(candidate.run_records) + len(candidate.session_records) > 1
                        or self._sandbox_claim_open(candidate)
                    )
                    else "protected_active"
                )
                return self._decision(
                    candidate, classification, "active owner or active turn"
                )
            if self._has_live_docker_reference(candidate, docker_state):
                return self._decision(
                    candidate, "protected_active", "live Docker reference"
                )
            if self._unsaved_protects(candidate):
                assert candidate.sandbox_owner is not None
                return self._decision(
                    candidate,
                    "protected_unsaved",
                    self._unsaved_reason(candidate.sandbox_owner),
                )
            newest = self._newest_activity(candidate)
            if newest is None:
                return self._decision(
                    candidate,
                    "protected_recent",
                    "missing owner and filesystem timestamps",
                )
            retention = self._retention_for(candidate, pressure=pressure)
            if retention is None:
                return self._decision(
                    candidate, "protected_recent", "record retention disabled", newest
                )
            age = self._now() - newest
            if not candidate.quarantine and age < retention:
                return self._decision(
                    candidate,
                    "protected_recent",
                    "retention window has not elapsed",
                    newest,
                )
            if not candidate.quarantine and age < self._config.grace:
                return self._decision(
                    candidate, "protected_recent", "grace window has not elapsed", newest
                )
            if budget.deleted_paths >= self._config.max_delete_paths:
                return self._decision(
                    candidate,
                    "budget_exhausted",
                    "delete path cap reached",
                    newest,
                )
            self._emit_progress("size", candidate)
            estimated_bytes = _path_size(path, progress_callback=self._progress_callback)
            max_bytes = self._config.max_delete_bytes
            if max_bytes is not None and budget.deleted_bytes + estimated_bytes > max_bytes:
                return self._decision(
                    candidate,
                    "budget_exhausted",
                    "delete byte cap reached",
                    newest,
                    estimated_bytes,
                )
            if self._config.dry_run:
                return self._decision(
                    candidate, "eligible", "dry-run would delete", newest, estimated_bytes
                )
            if self._rescan_blocks_delete(candidate, pressure=pressure):
                return self._decision(
                    candidate,
                    "protected_active",
                    "failed rescan before delete",
                    newest,
                    estimated_bytes,
                )
            self._emit_progress("delete", candidate)
            try:
                deleted = self._delete_candidate(candidate, pressure=pressure)
            except _SandboxWorkspaceClaimed as exc:
                return self._decision(
                    candidate, "protected_shared", str(exc), newest, estimated_bytes
                )
            except _SandboxWorkspaceUnsaved as exc:
                return self._decision(
                    candidate, "protected_unsaved", str(exc), newest, estimated_bytes
                )
            if not deleted:
                return self._decision(
                    candidate, "already_absent", "candidate path vanished before deletion"
                )
            budget.deleted_paths += 1
            budget.deleted_bytes += estimated_bytes
            # Count completed deletions originally selected under the shorter
            # retention, after final revalidation. The ordinary expiry instant
            # may have passed during deletion; pressure, quarantine and dry-run
            # are distinct.
            saved_terminal_early = (
                not pressure
                and not candidate.quarantine
                and kind == "workspace"
                and candidate.sandbox_owner is not None
                and candidate.sandbox_owner.save_current
                and retention <= age < self._config.workspace_retention
            )
            return replace(
                self._decision(
                    candidate,
                    "deleted",
                    "deleted under shortened saved-terminal retention"
                    if saved_terminal_early else "deleted",
                    newest,
                    estimated_bytes,
                ),
                saved_terminal_early=saved_terminal_early,
            )
        except OSError as exc:
            return self._decision(candidate, "error", f"filesystem error: {exc}")

    def _unreadable_owner_protects(
        self, candidate: ManagedRuntimeCleanupCandidate
    ) -> bool:
        """Return whether an unreadable owner record may own this candidate."""

        protected = self._unreadable_protected_paths
        if not protected:
            return False
        return candidate.path in protected or (
            candidate.ownership_root is not None
            and candidate.ownership_root in protected
        )

    def _decision(
        self,
        candidate: ManagedRuntimeCleanupCandidate,
        classification: ManagedRuntimeCleanupClassification,
        reason: str,
        newest: datetime | None = None,
        estimated_bytes: int = 0,
    ) -> ManagedRuntimeCleanupDecision:
        return ManagedRuntimeCleanupDecision(
            kind=candidate.kind,
            path=str(candidate.path),
            ownership_root=(
                str(candidate.ownership_root) if candidate.ownership_root else None
            ),
            classification=classification,
            reason=reason,
            newest_activity_at=newest,
            estimated_bytes=estimated_bytes,
        )

    def _path_allowed(self, kind: ManagedRuntimeCandidateKind, path: Path) -> bool:
        roots = {
            "workspace": (self._config.runtime_store_root,),
            "artifact": (self._config.artifact_root,),
            "run_record": (self._config.runtime_store_root / "managed_runs",),
            "session_record": (self._config.runtime_store_root / "managed_sessions",),
        }[kind]
        try:
            candidate = path.resolve()
            return any(candidate.is_relative_to(root.resolve()) for root in roots)
        except (OSError, RuntimeError):
            return False

    def _has_active_owner(self, candidate: ManagedRuntimeCleanupCandidate) -> bool:
        owner = candidate.sandbox_owner
        if owner is not None and (
            owner.workflow_id not in self._closed_workflows
            or self._sandbox_claim_open(candidate)
        ):
            return True
        return any(
            record.status not in TERMINAL_AGENT_RUN_STATES or record.active_turn_id
            for record in candidate.run_records
        ) or any(
            record.status not in TERMINAL_MANAGED_SESSION_STATUSES
            or record.active_turn_id
            for record in candidate.session_records
        )

    def _has_live_docker_reference(
        self,
        candidate: ManagedRuntimeCleanupCandidate,
        docker_state: DockerReferenceState,
    ) -> bool:
        ids = set()
        paths = {str(candidate.path)}
        quarantine_match = (
            _QUARANTINE_NAME.fullmatch(candidate.path.name)
            if candidate.quarantine
            else None
        )
        if quarantine_match is not None:
            original_name = quarantine_match.group("original")
            ids.add(original_name)
            paths.add(str(candidate.path.with_name(original_name)))
        for record in candidate.run_records:
            ids.update(
                value
                for value in (
                    record.run_id,
                    record.workflow_id,
                    record.owner_run_id,
                    record.session_id,
                    record.container_id,
                )
                if value
            )
            if record.workspace_path:
                paths.add(str(record.workspace_path))
        for record in candidate.session_records:
            ids.update(
                value
                for value in (record.session_id, record.agent_run_id, record.container_id)
                if value
            )
            paths.update(
                (
                    record.workspace_path,
                    record.session_workspace_path,
                    record.artifact_spool_path,
                )
            )
        if candidate.sandbox_owner is not None:
            ids.update(
                workflow_id
                for workflow_id in candidate.sandbox_owner.workflow_ids
                if workflow_id
            )
        if ids.intersection(docker_state.active_container_refs):
            return True
        if candidate.path.parent.name == _SANDBOX_STORE:
            # Host containers mount the workspace volume by subpath, so Docker
            # reports daemon-side paths that never equal the worker path.
            names = {candidate.path.name}
            if quarantine_match is not None:
                names.add(quarantine_match.group("original"))
            if any(
                mount.endswith(segment) or f"{segment}/" in mount
                for name in names
                for segment in (f"/{_SANDBOX_STORE}/{name}",)
                for mount in docker_state.active_mount_paths
            ):
                return True
        return any(
            mount == path
            or mount.startswith(f"{path.rstrip('/')}/")
            for mount in docker_state.active_mount_paths
            for path in paths
        )

    def _newest_activity(
        self, candidate: ManagedRuntimeCleanupCandidate
    ) -> datetime | None:
        timestamps: list[datetime] = []
        for record in candidate.run_records:
            timestamps.extend(
                ts
                for ts in (
                    record.finished_at,
                    record.last_heartbeat_at,
                    record.last_log_at,
                    record.started_at,
                )
                if ts is not None
            )
        for record in candidate.session_records:
            timestamps.extend(
                ts
                for ts in (record.updated_at, record.last_log_at, record.started_at)
                if ts is not None
            )
        owner = candidate.sandbox_owner
        if owner is not None:
            timestamps.extend(
                closed_at
                for workflow_id in owner.workflow_ids
                if (closed_at := self._closed_workflows.get(workflow_id)) is not None
            )
        try:
            if candidate.path.exists():
                timestamps.append(
                    datetime.fromtimestamp(candidate.path.stat().st_mtime, tz=UTC)
                )
            if owner is not None:
                timestamps.extend(
                    mtime
                    for path in owner.record_paths
                    if (mtime := _path_mtime(path)) is not None
                )
        except OSError:
            return None
        if not timestamps:
            return None
        return max(_ensure_aware(ts) for ts in timestamps)

    def _retention_for(
        self, candidate: ManagedRuntimeCleanupCandidate, *, pressure: bool = False
    ) -> timedelta | None:
        kind = candidate.kind
        if pressure and kind == "workspace":
            # Only the grace window still applies under critical pressure.
            return timedelta(0)
        if kind == "artifact":
            return self._config.artifact_retention
        if kind in {"run_record", "session_record"}:
            return self._config.record_retention
        owner = candidate.sandbox_owner
        if kind == "workspace" and owner is not None and owner.save_current:
            return max(
                timedelta(days=3), self._config.saved_terminal_workspace_retention
            )
        return self._config.workspace_retention

    def _docker_reference_state(self) -> DockerReferenceState:
        if self._docker_reference_provider is None:
            return DockerReferenceState()
        try:
            raw = self._docker_reference_provider()
        except Exception as exc:
            return DockerReferenceState(
                failed=True, reason=f"docker reference scan failed: {exc}"
            )
        if isinstance(raw, DockerReferenceState):
            return raw
        return DockerReferenceState(
            active_container_refs=frozenset(
                str(v) for v in raw.get("activeContainerRefs", ()) or ()
            ),
            active_mount_paths=frozenset(
                str(v) for v in raw.get("activeMountPaths", ()) or ()
            ),
            failed=bool(raw.get("failed", False)),
            reason=str(raw.get("reason") or "") or None,
        )

    def _rescan_blocks_delete(
        self, candidate: ManagedRuntimeCleanupCandidate, *, pressure: bool = False
    ) -> bool:
        if not self._path_allowed(
            candidate.kind, candidate.path
        ) or candidate.path.is_symlink():
            return True
        protected_before = self._unreadable_protected_paths
        try:
            run_records, session_records, unreadable = self._load_owner_records()
            current = self._build_candidates(
                run_records,
                session_records,
                unreadable=unreadable,
            )
        except OSError:
            self._unreadable_protected_paths = protected_before
            return True
        try:
            if self._unreadable_owner_protects(candidate):
                return True
            docker_state = self._docker_reference_state()
            if docker_state.failed:
                return True
            if candidate.quarantine:
                return self._has_live_docker_reference(candidate, docker_state)
            for fresh in current:
                if fresh.kind == candidate.kind and fresh.path == candidate.path:
                    self._refresh_closed_workflows((fresh,))
                    if (
                        (
                            candidate.sandbox_owner is not None
                            and (fresh.sandbox_owner is None or fresh.sandbox_owner.error)
                        )
                        or self._has_active_owner(fresh)
                        or self._has_live_docker_reference(fresh, docker_state)
                        or self._unsaved_protects(fresh)
                    ):
                        return True
                    if (
                        pressure
                        or (
                            candidate.sandbox_owner is not None
                            and candidate.sandbox_owner.save_current
                        )
                    ) and not (
                        fresh.sandbox_owner is not None
                        and fresh.sandbox_owner.save_current
                    ):
                        return True
                    newest = self._newest_activity(fresh)
                    retention = self._retention_for(fresh, pressure=pressure)
                    if newest is None or retention is None:
                        return True
                    age = self._now() - newest
                    return age < retention or age < self._config.grace
            return (
                candidate.sandbox_owner is not None
                or self._has_live_docker_reference(candidate, docker_state)
            )
        finally:
            # The rescan's fresher view decides this delete only; the pass keeps
            # reporting against the ownership view it classified with.
            self._unreadable_protected_paths = protected_before

    def _delete_candidate(
        self, candidate: ManagedRuntimeCleanupCandidate, *, pressure: bool = False
    ) -> bool:
        if not candidate.path.exists():
            return False
        if candidate.kind == "run_record":
            for record in candidate.run_records:
                self._run_store.delete(record.run_id)
            return True
        if candidate.kind == "session_record":
            for record in candidate.session_records:
                self._session_store.delete(record.session_id)
            return True
        if candidate.quarantine:
            _delete_path(candidate.path, progress_callback=self._progress_callback)
            return True
        quarantine = candidate.path.with_name(
            f".gc-{uuid.uuid4().hex}-{candidate.path.name}"
        )
        owner = candidate.sandbox_owner
        if owner is None:
            candidate.path.rename(quarantine)
        else:
            self._quarantine_sandbox_workspace(
                candidate, owner, quarantine, pressure=pressure
            )
        _delete_path(quarantine, progress_callback=self._progress_callback)
        return True

    def _quarantine_sandbox_workspace(
        self,
        candidate: ManagedRuntimeCleanupCandidate,
        owner: SandboxWorkspaceOwner,
        quarantine: Path,
        *,
        pressure: bool = False,
    ) -> None:
        """Move a sandbox workspace aside while no new claim can be accepted.

        A claim taken after the final rescan would otherwise be discarded with
        the workspace its workflow is about to use. Holding the claims mutex
        across the last claim check, the rename and the record removal closes
        that window; the slow recursive delete runs after it is released.
        """

        store = self._sandbox_store
        try:
            with store.claims_locked(owner.workspace_id):
                grantees = store.active_claim_grantees(
                    owner.workspace_id, now=self._now()
                )
                if any(grantee not in self._closed_workflows for grantee in grantees):
                    raise _SandboxWorkspaceClaimed(
                        "workspace was claimed before delete"
                    )
                if store.read_unsaved(
                    owner.workspace_id
                ) is not None and not store.unsaved_superseded(owner.workspace_id):
                    raise _SandboxWorkspaceUnsaved(
                        "required save became incomplete before delete"
                    )
                if (pressure or owner.save_current) and self._rescan_blocks_delete(
                    candidate, pressure=pressure
                ):
                    raise _SandboxWorkspaceClaimed(
                        "workspace eligibility changed before delete"
                    )
                candidate.path.rename(quarantine)
                store.discard(owner.workspace_id)
        except WorkspaceLocatorResolutionError as exc:
            raise _SandboxWorkspaceClaimed(
                "workspace claims are contended; delete deferred"
            ) from exc

    def _emit_progress(
        self,
        phase: str,
        candidate: ManagedRuntimeCleanupCandidate,
        *,
        index: int | None = None,
        total: int | None = None,
    ) -> None:
        if self._progress_callback is None:
            return
        payload: dict[str, object] = {
            "phase": phase,
            "kind": candidate.kind,
            "path": str(candidate.path),
        }
        if index is not None:
            payload["index"] = index
        if total is not None:
            payload["total"] = total
        self._progress_callback(payload)

    def _summarize(
        self,
        decisions: Sequence[ManagedRuntimeCleanupDecision],
        *,
        scanned_run_records: int,
        scanned_session_records: int,
        errors: tuple[str, ...],
        unreadable_owner_records: int = 0,
        storage_pressure: StoragePressureOutcome | None = None,
        available_bytes_before: int | None = None,
        available_bytes_after: int | None = None,
    ) -> ManagedRuntimeCleanupResult:
        all_errors = list(errors)
        all_errors.extend(
            f"{decision.path}: {decision.reason}"
            for decision in decisions
            if decision.classification == "error"
        )
        metrics: dict[str, int] = {}
        workspace_protections: dict[str, int] = {}
        for decision in decisions:
            if decision.kind == "workspace" and decision.classification.startswith(
                ("protected_", "skipped_")
            ):
                reason = decision.classification
                workspace_protections[reason] = workspace_protections.get(reason, 0) + 1
            if decision.saved_terminal_early:
                key = "resource.workspace.deleted_saved_terminal_early"
                metrics[key] = metrics.get(key, 0) + 1
                key = "bytes.workspace.deleted_saved_terminal_early"
                metrics[key] = metrics.get(key, 0) + decision.estimated_bytes
            key = f"resource.{decision.kind}.{decision.classification}"
            metrics[key] = metrics.get(key, 0) + 1
            # Bytes come from the sizes this pass already measured; protected
            # roots are never walked just to be counted.
            if decision.estimated_bytes:
                key = f"bytes.{decision.kind}.{decision.classification}"
                metrics[key] = metrics.get(key, 0) + decision.estimated_bytes
        candidate_samples = tuple(
            ManagedRuntimeCleanupSample(
                kind=decision.kind,
                path=decision.path,
                classification=decision.classification,
                reason=decision.reason,
                estimated_bytes=decision.estimated_bytes,
            )
            for decision in decisions[:20]
        )
        deleted_samples = tuple(
            ManagedRuntimeCleanupSample(
                kind=decision.kind,
                path=decision.path,
                classification=decision.classification,
                reason=decision.reason,
                estimated_bytes=decision.estimated_bytes,
            )
            for decision in decisions
            if decision.classification == "deleted"
        )[:20]
        return ManagedRuntimeCleanupResult(
            disabled=False,
            dry_run=self._config.dry_run,
            scanned_run_records=scanned_run_records,
            scanned_session_records=scanned_session_records,
            scanned_workspace_roots=sum(1 for d in decisions if d.kind == "workspace"),
            scanned_artifact_dirs=sum(1 for d in decisions if d.kind == "artifact"),
            scanned_record_files=sum(
                1 for d in decisions if d.kind in {"run_record", "session_record"}
            ),
            protected_roots=sum(
                1
                for d in decisions
                if d.kind == "workspace"
                and d.classification
                in {
                    "protected_active",
                    "protected_recent",
                    "protected_shared",
                    "protected_unreadable_owner",
                    "protected_unsaved",
                }
            ),
            eligible_roots=sum(1 for d in decisions if d.classification == "eligible"),
            deleted_roots=sum(
                1
                for d in decisions
                if d.kind == "workspace" and d.classification == "deleted"
            ),
            deleted_artifact_dirs=sum(
                1
                for d in decisions
                if d.kind == "artifact" and d.classification == "deleted"
            ),
            deleted_record_files=sum(
                1
                for d in decisions
                if d.kind in {"run_record", "session_record"}
                and d.classification == "deleted"
            ),
            estimated_deleted_bytes=sum(
                d.estimated_bytes for d in decisions if d.classification == "deleted"
            ),
            skipped_active=sum(
                1
                for d in decisions
                if d.classification in {"protected_active", "protected_shared"}
            ),
            skipped_recent=sum(
                1 for d in decisions if d.classification == "protected_recent"
            ),
            skipped_unsafe_path=sum(
                1 for d in decisions if d.classification == "skipped_unsafe_path"
            ),
            skipped_ambiguous_owner=sum(
                1 for d in decisions if d.classification == "skipped_ambiguous_owner"
            ),
            skipped_unreadable_owner=sum(
                1
                for d in decisions
                if d.classification == "protected_unreadable_owner"
            ),
            skipped_unsaved=sum(
                1 for d in decisions if d.classification == "protected_unsaved"
            ),
            unreadable_owner_records=unreadable_owner_records,
            delete_budget_exhausted=sum(
                1 for d in decisions if d.classification == "budget_exhausted"
            ),
            errors=tuple(all_errors),
            metrics=metrics,
            candidate_samples=candidate_samples,
            deleted_samples=deleted_samples,
            decisions=tuple(decisions),
            pressure_evicted_roots=sum(
                1 for d in decisions if d.pressure and d.classification == "deleted"
            ),
            storage_usage_percent_before=(
                storage_pressure.usage_percent_before if storage_pressure else None
            ),
            storage_usage_percent_after=(
                storage_pressure.usage_percent_after if storage_pressure else None
            ),
            storage_pressure=storage_pressure,
            saved_terminal_workspace_retention_days=max(
                3, self._config.saved_terminal_workspace_retention.days
            ),
            available_bytes_before=available_bytes_before,
            available_bytes_after=available_bytes_after,
            workspace_protections=workspace_protections,
        )


class _JanitorLock:
    """Kernel lock held for one cleanup pass.

    ``flock`` releases when its holder exits, so a hard-killed worker never
    blocks the next pass. The holder unlinks the file before releasing it, so a
    contender that locked an unlinked inode retries on the file now at the path.
    """

    _ATTEMPTS = 5

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def __enter__(self) -> "_JanitorLock":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(self._ATTEMPTS):
            fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                break
            if _names_open_file(self._path, fd):
                self._fd = fd
                return self
            os.close(fd)
        raise BlockingIOError(
            errno.EWOULDBLOCK,
            "managed-runtime janitor lock is held by another cleanup pass",
            str(self._path),
        )

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fd is None:
            return
        try:
            self._path.unlink()
        except FileNotFoundError:
            # Another cleanup path already removed the lock; exit remains successful.
            pass
        finally:
            os.close(self._fd)
            self._fd = None


def _names_open_file(path: Path, fd: int) -> bool:
    try:
        current = path.stat()
    except FileNotFoundError:
        return False
    opened = os.fstat(fd)
    return (current.st_dev, current.st_ino) == (opened.st_dev, opened.st_ino)


def cleanup_managed_runtime_files(
    *,
    run_store: ManagedRunStore,
    session_store: ManagedSessionStore,
    config: ManagedRuntimeCleanupConfig | None = None,
    docker_reference_provider: DockerReferenceProvider | None = None,
    closed_workflow_provider: ClosedWorkflowProvider | None = None,
    progress_callback: CleanupProgressCallback | None = None,
    storage_usage_provider: DiskUsageProvider | None = None,
) -> ManagedRuntimeCleanupResult:
    """Run one managed-runtime retained cleanup pass."""
    return ManagedRuntimeWorkspaceJanitor(
        run_store=run_store,
        session_store=session_store,
        config=config,
        docker_reference_provider=docker_reference_provider,
        closed_workflow_provider=closed_workflow_provider,
        progress_callback=progress_callback,
        storage_usage_provider=storage_usage_provider,
    ).run()


def _env_bool(source: Mapping[str, str], key: str, default: bool) -> bool:
    raw = source.get(key)
    if raw is None:
        return default
    return raw.strip().lower() not in _FALSEY


def _env_int(source: Mapping[str, str], key: str, default: int) -> int:
    raw = source.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_non_negative_int(source: Mapping[str, str], key: str, default: int) -> int:
    value = _env_int(source, key, default)
    return value if value >= 0 else default


def _pressure_watermark(source: Mapping[str, str]) -> int:
    # Docker storage maintenance rejects an out-of-range value loudly; the
    # janitor keeps the default rather than evicting at a nonsensical bound.
    value = _env_int(source, CRITICAL_WATERMARK_ENV, DEFAULT_CRITICAL_WATERMARK_PERCENT)
    return value if 2 <= value <= 99 else DEFAULT_CRITICAL_WATERMARK_PERCENT


def _host_pressure_watermark(source: Mapping[str, str]) -> int:
    # Keep cleanup independent of invalid Docker-only or guest settings.
    high = _env_int(source, "MOONMIND_DOCKER_HOST_STORAGE_HIGH_WATERMARK_PERCENT", 90)
    critical = _env_int(source, "MOONMIND_DOCKER_HOST_STORAGE_CRITICAL_WATERMARK_PERCENT", 95)
    return critical if 1 <= high < critical <= 99 else 95


def _percent(used: int, total: int) -> int:
    return min(100, max(0, round(used * 100 / total)))


def _env_optional_int(source: Mapping[str, str], key: str) -> int | None:
    raw = source.get(key)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _env_optional_days(source: Mapping[str, str], key: str) -> timedelta | None:
    value = _env_optional_int(source, key)
    if value is None:
        return None
    return timedelta(days=value)


def _ensure_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _run_artifact_refs(record: ManagedRunRecord) -> tuple[str, ...]:
    refs: list[str] = []
    for ref in (
        record.log_artifact_ref,
        record.stdout_artifact_ref,
        record.stderr_artifact_ref,
        record.merged_log_artifact_ref,
        record.diagnostics_ref,
        record.observability_events_ref,
    ):
        if ref and ref not in refs:
            refs.append(ref)
    return tuple(refs)


def _artifact_job_id(ref: str) -> str | None:
    cleaned = ref.strip().lstrip("/")
    if not cleaned:
        return None
    return cleaned.split("/", 1)[0]


def _raw_owned_paths(record_path: Path, *, artifact_root: Path) -> tuple[Path, ...]:
    """Return filesystem paths named by an unreadable owner record.

    The record body is read as raw JSON: ownership must be honored even when the
    payload no longer validates against the current model.
    """

    try:
        data = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(data, Mapping):
        return ()
    paths: list[Path] = []
    for key in _RAW_OWNED_PATH_KEYS:
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            candidate = Path(raw.strip())
            if candidate not in paths:
                paths.append(candidate)
    for key in _RAW_ARTIFACT_REF_KEYS:
        raw = data.get(key)
        if isinstance(raw, str):
            job_id = _artifact_job_id(raw)
            if job_id:
                candidate = artifact_root / job_id
                if candidate not in paths:
                    paths.append(candidate)
    return tuple(paths)


def _unreadable_record_errors(
    unreadable: Sequence[UnreadableOwnerRecord],
) -> tuple[str, ...]:
    """Return bounded, actionable text for unreadable owner records."""

    if not unreadable:
        return ()
    reported = [
        f"unreadable_owner_record: {entry.path.name}: {entry.error}"
        for entry in unreadable[:_MAX_REPORTED_UNREADABLE_RECORDS]
    ]
    remaining = len(unreadable) - len(reported)
    if remaining > 0:
        reported.append(
            f"unreadable_owner_record: {remaining} additional unreadable records"
        )
    return tuple(reported)


def _path_mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except FileNotFoundError:
        return None


def _path_size(
    path: Path,
    *,
    progress_callback: CleanupProgressCallback | None = None,
) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        total = 0
        for child in path.rglob("*"):
            if progress_callback is not None:
                progress_callback({"phase": "size_walk", "path": str(child)})
            try:
                if child.is_file():
                    total += child.stat().st_size
            except OSError:
                continue
        return total
    except OSError:
        return 0


def _delete_path(
    path: Path,
    *,
    progress_callback: CleanupProgressCallback | None = None,
) -> None:
    if not path.exists():
        return
    if path.is_file():
        if progress_callback is not None:
            progress_callback({"phase": "delete_path", "path": str(path)})
        path.unlink(missing_ok=True)
        return
    if not path.is_dir():
        path.unlink(missing_ok=True)
        return
    children = sorted(path.rglob("*"), key=lambda child: len(child.parts), reverse=True)
    for child in children:
        if progress_callback is not None:
            progress_callback({"phase": "delete_path", "path": str(child)})
        try:
            if child.is_dir() and not child.is_symlink():
                child.rmdir()
            else:
                child.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
    if progress_callback is not None:
        progress_callback({"phase": "delete_path", "path": str(path)})
    path.rmdir()
