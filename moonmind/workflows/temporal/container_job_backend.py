"""Production Docker Engine backend for durable container-job activities.

This module defines the narrow, deployment-selected backend boundary for
``kind=docker-engine`` (MoonLadderStudios/MoonMind#3254):

* ``ContainerJobBackend`` is the small adapter Protocol the trusted Temporal
  container-job Activities depend on. It covers readiness, image observation,
  the create/start/observe/wait/log-attach primitives, stop/kill with bounded
  grace, remove, and label-based reconciliation — and nothing else.
* ``DockerContainerJobBackend`` is the one production implementation. It accepts
  only a resolved, authorized launch plan, enforces non-overridable
  security/resource policy at the final launch boundary, creates or reattaches
  to an owned container idempotently, observes execution, and stops/removes only
  that container.

Endpoint and daemon-reachability configuration lives in
``ContainerBackendSettings`` and is only ever read by trusted worker
construction; it never crosses a public contract.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import shutil
import stat
import tarfile
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from io import BytesIO
from logging import getLogger
from pathlib import Path
from typing import Protocol, runtime_checkable

from moonmind.config.container_backend_settings import (
    CacheSource,
    ContainerBackendReadinessError,
    ContainerBackendSettings,
    LocalImageRecipe,
    RegistryImageSource,
    resolve_container_backend_settings,
)
from moonmind.observability.transport import SpoolLogPublisher
from moonmind.schemas.agent_runtime_models import RunObservabilityEvent
from moonmind.schemas.container_job_models import (
    INPUT_ATTACHMENTS_TARGET,
    MAX_LOG_PAGE_ENTRIES,
    OUTPUT_ATTACHMENT_TARGET,
    SCRATCH_ATTACHMENT_TARGET,
    ArtifactCollectionStatus,
    CacheObservation,
    CacheWorkloadCounters,
    AuxiliaryOutcome,
    ContainerJobActivityRequest,
    ContainerJobActivityResult,
    ContainerJobArtifact,
    ContainerJobArtifactPage,
    ContainerJobBackendError,
    ContainerJobFailureClass,
    ContainerJobLogEntry,
    ContainerJobState,
    EgressDenialObservation,
    GpuObservation,
    ImageObservation,
    RegistryAuthorization,
    ResourceLimits,
    failure_message_from_exception,
    gpu_observation,
    is_historical_shared_or_adaptive,
    legacy_fixed_successor_resources,
    require_explicit_resources,
)
from moonmind.schemas.workload_models import (
    WORKLOAD_GPU_VENDORS,
    WorkloadGpuRequest,
    parse_size_bytes,
)
from moonmind.schemas.workspace_locator_models import (
    ExternalStateLocator,
    ManagedWorkspaceLocator,
    SandboxWorkspaceLocator,
)
from moonmind.security.acting_owner import acting_for_run, workflow_owner_id
from moonmind.security.operator_admission import login_mode_enabled
from moonmind.security.resource_owner import OPERATOR_OWNER_ID, names_owner
from moonmind.security.cloud_assessments import (
    CloudImage,
    summarize_cloud_assessment,
)
from moonmind.security.cloud_assessments import (
    parse_report as parse_cloud_report,
)
from moonmind.security.container_services import (
    SERVICE_DIGEST_LABEL,
    SERVICE_LABEL,
    attest_service_workload,
    ensure_service_connection,
)
from moonmind.security.egress import (
    DEFAULT_EGRESS_PROFILE,
    DOCKER_FINISHED_STATES,
    attest_docker_egress,
    attest_docker_workload_egress,
    bounded_denial_diagnostics,
    denied_connection_count,
    restricted_proxy_env,
)
from moonmind.security.egress_conformance_evidence import serialize_conformance_evidence
from moonmind.security.endpoint_assessments import (
    EndpointExecution,
    EndpointResultsError,
    endpoint_assessment_of,
    parse_results,
    sanitize_results,
    summarize,
)
from moonmind.security.image_assessments import (
    TARGET_AUTH_TARGET,
    ImageAssessmentSummary,
    ImageExecution,
    RetainedSbom,
    SbomError,
    inspect_sbom,
    normalize_image_report,
)
from moonmind.security.network_configs import input_name as network_input_name
from moonmind.security.network_configs import prepare_exports as prepare_network_exports
from moonmind.security.network_configs import snapshot_files as network_snapshot_files
from moonmind.security.network_configs import summarize_network_config
from moonmind.security.repository_scanners import (
    WITHHELD_LOG,
    RepositoryScan,
    ScannerExecution,
    ScannerOutputSanitizer,
    ScannerSummary,
    normalize_native,
    sanitize_native,
    validate_scanner_job,
)
from moonmind.security.scoped_egress import ScopedEgressLease
from moonmind.security.web_assessments import (
    API_FILES,
    API_INPUT,
    WEB_OUTPUT_FILES,
    WebEvidenceError,
    check_api_definition,
    render_web_assessment_plan,
    sanitize_messages,
    sanitize_report,
    summarize_web_assessment,
)
from moonmind.security.web_assessments import (
    CREDENTIAL_TARGET as WEB_CREDENTIAL_TARGET,
)
from moonmind.security.workload_credentials import (
    READ_ONLY_POLICY_ARNS,
    AwsStsSessionIssuer,
    CloudSessionIssuer,
    CredentialIssueError,
    launch_authorizations,
    parse_aws_source,
    session_seconds,
    web_identity_authorization,
)
from moonmind.security.workload_profiles import (
    WORKLOAD_CREDENTIALS_TARGET,
    validate_profile_launch,
)
from moonmind.utils.logging import redact_sensitive_payload, redact_sensitive_text
from moonmind.workflows.temporal import container_job_attachments as attachments
from moonmind.workflows.temporal.container_image_acquisition import (
    FilesystemImageAcquisitionLock,
    ImageAcquisitionError,
    ImageAcquisitionLock,
    classify_pull_failure,
    image_lock_key,
    normalize_image_reference,
    parse_resolved_digest,
)
from moonmind.workflows.temporal.runtime.command_runner import run_runtime_command
from moonmind.workflows.temporal.runtime.managed_api_key_resolve import (
    github_derived_ghcr_credentials,
)
from moonmind.workflows.temporal.runtime.registry_auth_resolve import (
    RegistryAuthResolutionError,
    RegistryCredential,
    resolve_registry_pull_credentials,
)
from moonmind.workflows.temporal.runtime.workspace_locators import (
    ManagedRunRecordStore,
    SandboxWorkspaceRecordStore,
    resolve_sandbox_workspace_locator,
    resolve_managed_workspace_locator,
)
from moonmind.workloads.container_security import structured_container_security_args
from moonmind.workloads.gpu import (
    GpuLaunchFailureReason,
    gpu_device_request_args,
    gpu_launch_refusal,
)

CommandRunner = Callable[[Sequence[str]], Awaitable[tuple[int, bytes, bytes]]]
EvidencePublisher = Callable[[ContainerJobActivityRequest, str, bytes], Awaitable[str]]
EvidenceReconciler = Callable[[ContainerJobActivityRequest, str], Awaitable[tuple[str, bytes] | None]]
ProjectionWriter = Callable[[ContainerJobActivityRequest], Awaitable[None]]
AssessmentAuthority = Callable[[ContainerJobActivityRequest, bool], AbstractAsyncContextManager[datetime | None]]
AssessmentEvidenceReader = Callable[[ContainerJobActivityRequest], Awaitable[dict | None]]
# Reads one artifact's bytes under the job owner's artifact authority.
ArtifactReader = Callable[[ContainerJobActivityRequest, str], Awaitable[bytes]]
RegistryAuthResolver = Callable[[str], Awaitable[RegistryCredential]]
# ``(secretRef, required credential revision)`` -> plaintext.
SecretResolver = Callable[[str, int | None], Awaitable[str]]
#: Issued cloud sessions are renewed this long before they expire.
_SESSION_RENEWAL_MARGIN_SECONDS = 300
_MAX_INSPECTED_ARCHIVE_BYTES = 256 * 1024 * 1024

logger = getLogger(__name__)


def _redact(text: str, secrets: Sequence[str]) -> str:
    """Remove any resolved credential material from an observable string."""

    redacted = text
    for secret in secrets:
        token = str(secret or "").strip()
        if token:
            redacted = redacted.replace(token, "[redacted]")
    return redacted


def _redact_strings(value: object) -> object:
    """Credential-shaped text removed from every string in a JSON value."""

    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {key: _redact_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_strings(item) for item in value]
    return value


def _without_delivered(
    payload: bytes, media_type: str | None, delivered: Sequence[str]
) -> bytes | None:
    """Redact delivered credential values; withhold an archive containing one.

    An archive too large or malformed to inspect within the bound is withheld.
    """

    if media_type == "application/gzip":
        import zlib

        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            expanded = inflater.decompress(payload, _MAX_INSPECTED_ARCHIVE_BYTES)
        except zlib.error:
            return None
        if inflater.unconsumed_tail:
            return None
        return None if any(v.encode() in expanded for v in delivered) else payload
    for value in delivered:
        payload = payload.replace(value.encode(), b"[redacted]")
    return payload


# Ownership/correlation/expiry label keys. These are applied unconditionally by
# the backend and can never be supplied or overridden through the public spec
# (the contract layer rejects ``label``/``labels`` keys outright).
LABEL_CONTAINER_JOB = "moonmind.container_job"
LABEL_OWNERSHIP = "moonmind.ownership"
LABEL_CORRELATION = "moonmind.correlation"
LABEL_EXPIRES_AT = "moonmind.expires_at"
LABEL_OBJECT_KIND = "moonmind.object_kind"
LABEL_BACKEND_REF = "moonmind.backend_ref"
LABEL_OWNERSHIP_SCHEMA = "moonmind.ownership_schema"
OWNERSHIP_SCHEMA_VERSION = "container-job/v1"

# Grace added to the job timeout when computing the reaper expiry label so a
# container that is still being torn down is not swept mid-cleanup.
_EXPIRY_GRACE_SECONDS = 300

# Forbidden tokens that must never reach ``docker create`` for an owned job
# container. This is a defense-in-depth re-check at the final launch boundary;
# the public contract already rejects these, but the adapter refuses to launch
# if construction ever produced one.
# ``--privileged`` is handled separately because the hardened baseline emits the
# explicit, safe ``--privileged=false``. Every other flag here must never appear.
_FORBIDDEN_LAUNCH_FLAGS = frozenset(
    {
        "--add-host",
        "--device",
        "--device-cgroup-rule",
        "--dns",
        "--dns-option",
        "--dns-search",
        "--pid",
        "--ipc",
        "--uts",
        "--userns",
        "--cgroupns",
        "--cap-add",
        "--sysctl",
    }
)
_TRUTHY_PRIVILEGED = frozenset({"--privileged", "--privileged=true", "--privileged=1"})
_FORBIDDEN_MOUNT_SOURCES = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/var/lib/docker",
)
_MIN_VOLUME_SUBPATH_DOCKER_MAJOR = 26
# Docker Engine 19.03 introduced the device-request API that realizes a typed
# GPU resource. An older daemon accepts the ordinary container request but has
# no way to attach the requested devices, so a GPU job is refused before start
# rather than silently executed on a less-capable substrate.
_MIN_DEVICE_REQUEST_DOCKER_MAJOR = 19
# Generic mapping from the shared launch-refusal classifier's vendor/runtime
# reason to the canonical container-job failure class. The classifier owns the
# diagnostic evidence; this table only names the stable service-level outcome.
_GPU_LAUNCH_FAILURE_CLASSES: dict[
    GpuLaunchFailureReason, ContainerJobFailureClass
] = {
    "nvidia_runtime_unavailable": ContainerJobFailureClass.GPU_RUNTIME_UNAVAILABLE,
    "gpu_device_unavailable": ContainerJobFailureClass.GPU_RESOURCE_UNAVAILABLE,
    "device_request_unsupported": ContainerJobFailureClass.GPU_BACKEND_UNSUPPORTED,
    "gpu_device_request_rejected": ContainerJobFailureClass.GPU_BACKEND_UNSUPPORTED,
}
_CAPACITY_LOCK_WAIT_SECONDS = 45.0
_CAPACITY_LOCK_POLL_SECONDS = 0.1
#: Docker's answer when the object an ``inspect`` names does not exist. Any
#: other failure means the daemon did not answer the question at all.
_DOCKER_NOT_FOUND_MARKERS = ("no such object", "no such container")


@dataclass(frozen=True)
class _CapacityAdmissionLease:
    file_descriptor: int


class CapacityAdmissionLock(Protocol):
    """Mutually exclusive cross-worker lock for one capacity snapshot."""

    async def acquire(
        self,
        key: str,
        *,
        wait_seconds: float,
        poll_seconds: float,
    ) -> _CapacityAdmissionLease:
        """Wait for and return exclusive ownership of ``key``."""

    async def release(self, lease: _CapacityAdmissionLease) -> None:
        """Release a lease returned by ``acquire``."""


class FilesystemCapacityAdmissionLock:
    """OS-held advisory lock that is released automatically on worker death."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self._local_lock = asyncio.Lock()

    def _path(self, key: str) -> Path:
        return self._root / f"{key}.lock"

    @staticmethod
    def _try_lock(file_descriptor: int) -> None:
        # Docker Engine workers run on Linux. Keeping the import local avoids
        # making this production adapter unimportable on non-POSIX dev hosts.
        import fcntl

        fcntl.flock(file_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(file_descriptor: int) -> None:
        import fcntl

        try:
            fcntl.flock(file_descriptor, fcntl.LOCK_UN)
        finally:
            os.close(file_descriptor)

    async def acquire(
        self,
        key: str,
        *,
        wait_seconds: float,
        poll_seconds: float,
    ) -> _CapacityAdmissionLease:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        local_acquired = False
        file_descriptor: int | None = None
        try:
            await asyncio.wait_for(
                self._local_lock.acquire(), timeout=wait_seconds
            )
            local_acquired = True
            self._root.mkdir(parents=True, exist_ok=True)
            file_descriptor = os.open(
                self._path(key), os.O_CREAT | os.O_RDWR, 0o600
            )
            while True:
                try:
                    self._try_lock(file_descriptor)
                    return _CapacityAdmissionLease(file_descriptor)
                except BlockingIOError:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TimeoutError(
                            "container-job capacity admission remained busy"
                        ) from None
                    await asyncio.sleep(min(poll_seconds, remaining))
        except BaseException:
            if file_descriptor is not None:
                os.close(file_descriptor)
            if local_acquired:
                self._local_lock.release()
            raise

    async def release(self, lease: _CapacityAdmissionLease) -> None:
        try:
            self._unlock(lease.file_descriptor)
        finally:
            self._local_lock.release()


def _docker_major_version(server_version: str) -> int | None:
    match = re.match(r"\s*(\d+)(?:\.\d+)?", str(server_version or ""))
    return int(match.group(1)) if match is not None else None


@runtime_checkable
class ContainerJobBackend(Protocol):
    """Narrow adapter the container-job Activities depend on."""

    async def check_readiness(self) -> ContainerJobActivityResult: pass

    async def resolve_workspace(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def acquire_image(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def reconcile_container(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def create_container(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def start_container(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def observe_container(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def stop_container(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def remove_container(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def publish_evidence(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def project_status(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def repair_projection(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

    async def cleanup(
        self, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult: pass

# Only the exact image id and registry repo digests are read; never the full
# manifest, so unbounded inspect output cannot reach the observation payload.
# Older Docker clients decode RepoDigests as []interface{}, which cannot be
# passed to join's []string parameter. Range preserves the same CSV payload
# for both typed and untyped inspect results.
_INSPECT_FORMAT = (
    "{{.Id}}\t{{range $index, $digest := .RepoDigests}}"
    "{{if $index}},{{end}}{{$digest}}{{end}}"
)
_LOCAL_INSPECT_FORMAT = (
    '{"id":{{json .Id}},"repoDigests":{{json .RepoDigests}},'
    '"created":{{json .Created}},"os":{{json .Os}},'
    '"architecture":{{json .Architecture}},"labels":{{json .Config.Labels}}}'
)
# Bytes of bounded pull progress retained as diagnostics evidence. The full,
# unbounded pull output never crosses the activity/Temporal boundary.
_PULL_DIAGNOSTICS_MAX_BYTES = 8192
_BUILD_DIAGNOSTICS_MAX_BYTES = 16_384

LABEL_IMAGE_SOURCE = "io.moonmind.image-source"
LABEL_IMAGE_BUILD_KEY = "io.moonmind.build-key"
LABEL_IMAGE_BUILT_AT = "io.moonmind.built-at"
LABEL_IMAGE_RECIPE_VERSION = "io.moonmind.recipe-version"


@dataclass(frozen=True)
class _LocalImageObservation:
    present: bool
    resolved_ref: str
    digest: str | None
    fresh: bool

# Live incremental-log plane bounds (MoonLadderStudios/MoonMind#3258). Live
# events are a bounded, best-effort projection published to the shared Live Logs
# spool while a job runs; the durable terminal artifacts remain authoritative.
# ``_MAX_LIVE_LOG_EVENTS`` is the total retention ceiling per job, enforced via
# the monotonic sequence carried in the resumable cursor.
_MAX_LIVE_LOG_EVENTS = 5000
_LIVE_LOG_ENTRY_MAX_CHARS = 8192
_LIVE_EVENTS_JOURNAL_NAME = "observability.events.jsonl"
# Bounded in-Activity retry for transient credential-directory removal failures.
# The removal is idempotent, so retrying a transient OSError cannot leak state.
_CREDENTIAL_CLEANUP_ATTEMPTS = 3
_CREDENTIAL_CLEANUP_BACKOFF_SECONDS = 0.1
# ``docker logs --timestamps`` prefixes every line with an RFC3339Nano instant.
_DOCKER_TS_LINE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))(?:\s(?P<text>.*))?$"
)
# File types accepted by declared-output collection. Anything else (device,
# fifo, socket, symlink target escaping the workspace) is rejected, not copied.
_ALLOWED_OUTPUT_MEDIA_FALLBACK = "application/octet-stream"
# Capture omissions the scanner cannot see, named as the runner names the same
# omission when it reads a live workspace.
_CAPTURE_SCANNER_LIMITATIONS = {
    "files_changed_during_capture": "input_changed_during_snapshot",
    "git_metadata_external": "external_git_metadata_not_admitted",
    "special_files_omitted": "nonregular_input_not_examined",
    "symlinks_omitted": "symlink_input_not_examined",
}


def _parse_rfc3339(value: str) -> datetime | None:
    """Parse an RFC3339 (Docker) timestamp into an aware datetime, or ``None``.

    Docker emits nanosecond precision, which ``fromisoformat`` cannot parse; the
    fractional part is truncated to microseconds and a trailing ``Z`` is
    normalized to an explicit UTC offset.
    """

    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    match = re.match(r"^(.*?\.\d{6})\d*(.*)$", text)
    if match:
        text = match.group(1) + match.group(2)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_container_timing(
    state: dict,
) -> tuple[datetime | None, datetime | None, int | None]:
    """Extract start/finish/duration from a ``docker inspect .State`` payload."""

    started = _parse_rfc3339(str(state.get("StartedAt") or ""))
    finished = _parse_rfc3339(str(state.get("FinishedAt") or ""))
    # Docker reports the zero instant for a boundary that never occurred.
    if started is not None and started.year <= 1:
        started = None
    if finished is not None and finished.year <= 1:
        finished = None
    duration_ms: int | None = None
    if started is not None and finished is not None and finished >= started:
        duration_ms = int((finished - started).total_seconds() * 1000)
    return started, finished, duration_ms


def _parse_log_cursor(cursor: str | None) -> tuple[datetime | None, int, int]:
    """Decode ``timestamp|sequence|timestamp-offset`` (legacy cursors allowed)."""

    if not cursor:
        return None, 0, 0
    parts = str(cursor).split("|")
    raw_ts = parts[0]
    raw_seq = parts[1] if len(parts) > 1 else "0"
    raw_offset = parts[2] if len(parts) > 2 else "0"
    since = _parse_rfc3339(raw_ts) if raw_ts else None
    try:
        sequence = max(0, int(raw_seq))
    except (TypeError, ValueError):
        sequence = 0
    try:
        timestamp_offset = max(0, int(raw_offset))
    except (TypeError, ValueError):
        timestamp_offset = 0
    return since, sequence, timestamp_offset


class _OutputRejected(RuntimeError):
    """Internal signal that a declared output breaches a collection policy."""


class _CapacityWait(RuntimeError):
    """The durable workflow, rather than an Activity retry, owns this wait."""


def _withholds_console(spec) -> bool:
    """Scanner console output can repeat inputs; evidence is the checked output."""
    return (
        spec.repository_scan is not None
        or spec.image_assessment is not None
        or spec.tls_assessment is not None
        or spec.web_assessment is not None
        or spec.cloud_assessment is not None
        or spec.endpoint_assessment is not None
        or spec.network_config_assessment is not None
        or (
            spec.workload_profile is not None
            and (
                spec.workload_profile.service_inventory is not None
                or spec.workload_profile.dns_assessment is not None
                or spec.workload_profile.endpoint_assessment is not None
            )
        )
    )


class DockerContainerJobBackend:
    """Thin, deployment-selected Docker CLI adapter with owned identities."""

    def __init__(
        self,
        *,
        workspace_root: str | Path,
        settings: ContainerBackendSettings | None = None,
        docker_binary: str = "docker",
        docker_host: str | None = None,
        backend_ref: str = "system",
        command_runner: CommandRunner | None = None,
        evidence_publisher: EvidencePublisher | None = None,
        evidence_reconciler: EvidenceReconciler | None = None,
        artifact_reader: ArtifactReader | None = None,
        projection_writer: ProjectionWriter | None = None,
        assessment_authority: AssessmentAuthority | None = None,
        assessment_evidence_reader: AssessmentEvidenceReader | None = None,
        registry_auth_resolver: RegistryAuthResolver | None = None,
        auth_root: str | Path | None = None,
        image_lock: ImageAcquisitionLock | None = None,
        capacity_lock: CapacityAdmissionLock | None = None,
        image_lock_root: str | Path | None = None,
        pull_lease_ttl_seconds: float = 240.0,
        pull_lock_poll_seconds: float = 2.0,
        pull_lock_max_wait_seconds: float = 280.0,
        secret_resolver: SecretResolver | None = None,
        cloud_session_issuer: CloudSessionIssuer | None = None,
        managed_run_store: ManagedRunRecordStore | None = None,
        workspace_volume_name: str | None = None,
        log_spool_root: str | Path | None = None,
        live_log_max_events: int = _MAX_LIVE_LOG_EVENTS,
    ) -> None:
        self._workspace_root = Path(workspace_root).resolve()
        # Deployment-owned policy. Default to env-independent defaults so unit
        # construction is deterministic; trusted worker code passes resolved
        # settings sourced from deployment configuration.
        self._settings = settings or resolve_container_backend_settings({})
        self._docker_binary = docker_binary
        self._docker_host = docker_host or self._settings.endpoint
        self._backend_ref = backend_ref
        self._runner = command_runner or self._run
        self._uses_default_runner = command_runner is None
        self._publish = evidence_publisher
        self._reconcile_evidence = evidence_reconciler
        self._read_artifact = artifact_reader
        self._write_projection = projection_writer
        self._assessment_authority = assessment_authority
        self._read_assessment_evidence = assessment_evidence_reader
        self._resolve_registry_auth = (
            registry_auth_resolver or resolve_registry_pull_credentials
        )
        # Per-job ephemeral Docker auth material lives under a dedicated,
        # deployment-writable root, never inside the mounted job workspace.
        self._auth_root = (
            Path(auth_root).resolve()
            if auth_root is not None
            else self._workspace_root.parent / ".mm-container-job-auth"
        )
        lock_root = (
            Path(image_lock_root)
            if image_lock_root is not None
            else self._workspace_root.parent / ".moonmind-image-acquisition-locks"
        )
        self._image_lock = image_lock or FilesystemImageAcquisitionLock(lock_root)
        self._capacity_lock = capacity_lock or FilesystemCapacityAdmissionLock(
            lock_root / "capacity"
        )
        self._pull_lease_ttl_seconds = pull_lease_ttl_seconds
        self._pull_lock_poll_seconds = pull_lock_poll_seconds
        self._pull_lock_max_wait_seconds = pull_lock_max_wait_seconds
        self._resolve_secret = secret_resolver
        self._cloud_sessions = cloud_session_issuer or AwsStsSessionIssuer()
        self._managed_run_store = managed_run_store
        self._workspace_volume_name = str(workspace_volume_name or "").strip() or None
        if self._workspace_volume_name is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*", self._workspace_volume_name
        ):
            raise ValueError("workspace_volume_name has invalid format")
        # Live incremental logs are published to a MoonMind-controlled spool
        # root, never into the caller's mounted job workspace (which the
        # container itself sees at /workspace). When unset, live logging is a
        # no-op and only the durable terminal artifacts are produced.
        self._log_spool_root = (
            Path(log_spool_root).resolve() if log_spool_root is not None else None
        )
        self._live_log_max_events = max(0, int(live_log_max_events))

    # ------------------------------------------------------------------ helpers

    async def _run(
        self,
        args: Sequence[str],
        *,
        on_output=None,
        output_limit_bytes=None,
        timeout_seconds=None
    ) -> tuple[int, bytes, bytes]:
        env = os.environ.copy()
        if self._docker_host:
            env["DOCKER_HOST"] = self._docker_host
        # Only fixed native evidence archives use binary transport. Text commands
        # and stderr retain the shared redaction boundary; archive contents are
        # validated by ScopedEgressLease before diagnostic publication.
        archive = (
            len(args) == 3
            and args[0] == "cp"
            and args[2] == "-"
            and re.fullmatch(
                r"[0-9a-f]{64}:/var/lib/moonmind-native-egress(?:/(?:startup|snapshot)\.json)?",
                args[1],
            )
            is not None
        )
        return await run_runtime_command(
            (self._docker_binary, *args),
            env=env,
            on_output=on_output,
            output_limit_bytes=(
                output_limit_bytes
                if output_limit_bytes is not None
                else _PULL_DIAGNOSTICS_MAX_BYTES if on_output else None
            ),
            **(
                {"binary_stdout_limit_bytes": 1048576, "timeout_seconds": 30}
                if archive
                else {"timeout_seconds": timeout_seconds}
            ),
        )

    async def _checked(self, *args: str) -> str:
        code, stdout, stderr = await self._runner(args)
        if code:
            detail = stderr.decode(errors="replace").strip()[:1000]
            raise RuntimeError(f"docker {' '.join(args[:2])} failed: {detail}")
        return stdout.decode(errors="replace").strip()

    @staticmethod
    def _name(request: ContainerJobActivityRequest) -> str:
        suffix = hashlib.sha256(request.ownership_token.encode()).hexdigest()[:20]
        return f"moonmind-container-job-{suffix}"

    @staticmethod
    async def _human_job_owner(request: ContainerJobActivityRequest) -> str:
        if request.owner.principal_type == "user":
            owner = request.owner.principal_id
        else:
            owner = await workflow_owner_id(
                request.request.source.workflow_id or "", require_user=True
            )
        if not names_owner(owner) or owner == OPERATOR_OWNER_ID:
            raise RuntimeError("container job requires a recorded human owner")
        return owner

    async def _versioned_cache_identity(
        self, cache: CacheSource, request: ContainerJobActivityRequest,
    ) -> tuple[str, str, dict[str, str]]:
        owner = await self._human_job_owner(request) if login_mode_enabled() else "operator"
        # The operator's volume name is the explicit shared trust scope. In
        # login mode the human owner further partitions it, even for readers.
        identity = hashlib.sha256(json.dumps([
            self._settings.deployment, self._backend_ref, owner, cache.volume_name, cache.compatibility_version,
            *([cache.owner_uid, cache.owner_gid] if cache.owner_uid or cache.owner_gid else []),
        ], separators=(",", ":")).encode()).hexdigest()
        labels = {"moonmind.kind": "container-job-cache",
                  "moonmind.cache_identity": identity,
                  "moonmind.deployment": self._settings.deployment}
        return f"moonmind-versioned-cache-{identity[:48]}", identity, labels

    async def _versioned_cache_volume(
        self, cache: CacheSource, request: ContainerJobActivityRequest, *, provision: bool,
    ) -> tuple[str, CacheObservation]:
        name, identity, labels = await self._versioned_cache_identity(cache, request)
        if provision:
            # create_container holds the same lock as idle reclamation until
            # the daemon establishes its own container reference.
            marker = self._workspace_root / ".versioned-cache-idle" / f"{name}.json"
            marker.unlink(missing_ok=True)
        inspect = ("volume", "inspect", "--format", "{{json .}}", name)
        code, raw, stderr = await self._runner(inspect)
        present = code == 0
        if code:
            if b"no such volume" not in stderr.lower() or not provision:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache volume inspection failed")
            args = ["volume", "create"]
            for key, value in labels.items():
                args.extend(("--label", f"{key}={value}"))
            code, _, _ = await self._runner((*args, name))
            if code:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache volume provisioning failed")
            code, raw, _ = await self._runner(inspect)
            if code:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache volume inspection failed")
        try:
            actual = json.loads(raw)
        except (ValueError, TypeError):
            actual = None
        if (
            not isinstance(actual, dict)
            or actual.get("Name") != name
            or actual.get("Driver") != "local"
            or actual.get("Options") not in (None, {})
            or not isinstance(actual.get("Labels"), dict)
            or any(actual["Labels"].get(key) != value for key, value in labels.items())
        ):
            raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                           "required cache volume identity could not be verified")
        if provision and cache.init_image is not None:
            # The helper is immutable and explicitly deployment-owned. It has no
            # network, credentials, workspace, or workload image, and chowns only
            # the mount root (never descendants). Retry is idempotent after a crash.
            code, _, _ = await self._runner((
                "run", "--rm", "--pull=never", "--network=none", "--read-only",
                "--cap-drop=ALL", "--cap-add=CHOWN", "--security-opt=no-new-privileges",
                "--user=0:0", "--pids-limit=16", "--memory=32m", "--cpus=0.25",
                "--mount", f"type=volume,src={name},dst=/cache-init,volume-nocopy",
                "--entrypoint=/bin/chown", cache.init_image,
                f"{cache.owner_uid}:{cache.owner_gid}", "/cache-init",
            ))
            if code:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache ownership initialization failed")
        return name, CacheObservation(cacheRef=cache.cache_ref, identity=identity,
            compatibilityVersion=cache.compatibility_version, target=cache.target,
            readOnly=cache.read_only, presence="present" if present else "absent",
            mountVerified=False)

    async def _verify_versioned_cache_mounts(
        self, name: str, expected: list[tuple[str, CacheObservation]],
    ) -> tuple[CacheObservation, ...]:
        if not expected:
            return ()
        try:
            mounts = json.loads(await self._checked("inspect", "--format", "{{json .Mounts}}", name))
            if not isinstance(mounts, list):
                raise ValueError("not mount list")
            for volume_name, observation in expected:
                matches = [m for m in mounts if m.get("Destination") == observation.target]
                if len(matches) != 1:
                    raise ValueError("ambiguous mount")
                mount = matches[0]
                if (mount.get("Type") != "volume" or mount.get("Name") != volume_name
                        or mount.get("RW") is not (not observation.read_only)):
                    raise ValueError("mount mismatch")
        except Exception as exc:
            raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                           "required cache mount could not be verified") from exc
        return tuple(o.model_copy(update={"mount_verified": True}) for _, o in expected)

    async def _recover_versioned_cache_mounts(
        self, request: ContainerJobActivityRequest, name: str,
    ) -> tuple[CacheObservation, ...]:
        expected = []
        for requested in request.request.spec.caches:
            try:
                configured = self._settings.cache_source(requested.cache_ref)
            except Exception as exc:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache declaration unavailable") from exc
            if requested.compatibility_version != configured.compatibility_version:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache compatibility changed")
            if configured.compatibility_version is None:
                continue
            if requested.target != configured.target or requested.read_only != configured.read_only:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache mount policy changed")
            try:
                volume, observation = await self._versioned_cache_volume(configured, request, provision=False)
            except ContainerJobBackendError:
                raise
            except Exception as exc:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache volume could not be verified") from exc
            # A restart proves the current attachment, not cold/warm at launch.
            expected.append((volume, observation.model_copy(update={"presence": "unknown"})))
        return await self._verify_versioned_cache_mounts(name, expected)

    async def _ensure_cache_volume(
        self, cache: CacheSource, *, request: ContainerJobActivityRequest,
    ) -> str:
        """Materialize the deployment's declared cache volume for reuse.

        Job principals are execution-scoped, so a volume keyed by principal
        was a fresh, never-reused cache per run. Volumes from that scheme carry
        a ``moonmind.cache_owner`` label, which storage maintenance reclaims;
        this volume never does. Login mode instead reuses one verified private
        cache per human owner, including read-only caches. Creating an existing
        volume returns it as is, so its labels are checked before attachment.
        """

        name = cache.volume_name
        labels = {
            "moonmind.kind": "container-job-cache",
            "moonmind.cache_ref": cache.cache_ref,
        }
        isolated = login_mode_enabled()
        if isolated:
            owner = await self._human_job_owner(request)
            # Even a read-only cache could contain another owner's private data.
            # Use a new namespace, not an existing shared or per-execution cache.
            digest = hashlib.sha256(f"{owner}\0{name}".encode()).hexdigest()
            name = f"moonmind-owner-cache-{digest[:32]}"
            # Multiple authorized cache references may mount one underlying
            # volume (e.g. scanner feed writer and read-only database reader).
            # Verify the volume identity; mount permissions remain per reference.
            del labels["moonmind.cache_ref"]
            labels["moonmind.cache_volume"] = cache.volume_name
            labels["moonmind.cache_owner_id"] = hashlib.sha256(owner.encode()).hexdigest()
        args = ["volume", "create"]
        for key, value in labels.items():
            args.extend(("--label", f"{key}={value}"))
        code, _stdout, _stderr = await self._runner((*args, name))
        if code:
            raise RuntimeError("container cache volume could not be materialized")
        if isolated:
            # Docker volume create is idempotent but does not relabel an existing volume.
            actual = json.loads(await self._checked("volume", "inspect", "--format", "{{json .Labels}}", name))
            if not isinstance(actual, dict) or any(actual.get(key) != value for key, value in labels.items()):
                raise RuntimeError("container cache volume owner cannot be verified")
        return name

    async def _owned_ownership_label(self, name: str) -> str | None:
        """Return the ownership label of an existing container, or ``None``.

        A container the daemon confirms does not exist yields ``None``. A
        container that exists but carries no MoonMind ownership label yields an
        empty string so callers can treat it as a foreign collision.

        Only a confirmed not-found answer is absence. An unreachable daemon, a
        timeout, or any other ``inspect`` failure proves nothing about the
        container, so those fail closed instead of reading as a vanished
        consumer.
        """

        # Generic inspect searches other object families after a container 404.
        # The restricted proxy denies plugins, masking absence with a 403 and
        # blocking both first launch and idempotent cleanup. Query containers
        # explicitly so only their existence/ownership controls this boundary.
        code, stdout, stderr = await self._runner(
            (
                "inspect", "--format", "{{json .Config.Labels}}",
                "--type", "container", name,
            )
        )
        if code:
            detail = stderr.decode(errors="replace").strip()
            lowered = detail.lower()
            if not any(marker in lowered for marker in _DOCKER_NOT_FOUND_MARKERS):
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.INFRASTRUCTURE,
                    "container ownership could not be read from the container "
                    "backend",
                )
            return None
        try:
            labels = json.loads(stdout.decode(errors="replace").strip())
        except (json.JSONDecodeError, TypeError):
            return ""
        return str(labels.get(LABEL_OWNERSHIP, "")) if isinstance(labels, dict) else ""

    async def _reject_ownership_collision(
        self, request: ContainerJobActivityRequest, name: str
    ) -> str | None:
        existing = await self._owned_ownership_label(name)
        if existing is not None and existing != request.ownership_token:
            raise RuntimeError(
                "container name collision: an existing container is owned by a "
                "different job and will not be reused"
            )
        return existing

    async def _discard_unstarted_launch(self, name: str) -> None:
        """Remove this job's never-started container before a create retry.

        The workflow starts a container only after create returns, so an owned
        container still in ``created`` state was left by a create attempt whose
        worker was lost and holds no workload. Replacing it lets the retry
        launch with its own evidence. A container in any other state is kept,
        and ``docker create`` refuses the name as before.

        Attempts can overlap: a stalled attempt may resume after a newer one
        replaced the container and the workflow started it. Removal therefore
        targets the inspected container ID, never the reused name, and is
        never forced, so the daemon refuses to remove a running container.
        """

        code, stdout, _ = await self._runner(
            (
                "inspect", "--format", "{{.Id}} {{.State.Status}}",
                "--type", "container", name,
            )
        )
        observed = stdout.decode(errors="replace").split()
        if not code and len(observed) == 2 and observed[1] == "created":
            await self._runner(("rm", observed[0]))

    def _correlation_label(self, request: ContainerJobActivityRequest) -> str:
        source = request.request.source
        for candidate in (
            source.workflow_id,
            source.caller_request_id,
            source.managed_session_id,
            source.agent_run_id,
            source.omnigent_session_id,
        ):
            if candidate:
                return str(candidate)[:255]
        return str(source.source)

    def _expiry_label(self, request: ContainerJobActivityRequest) -> str:
        ttl = request.request.spec.timeout_seconds + _EXPIRY_GRACE_SECONDS
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
        return expires_at.isoformat().replace("+00:00", "Z")

    def _enforce_resource_ceilings(
        self,
        request: ContainerJobActivityRequest,
        *,
        resources: ResourceLimits | None = None,
    ) -> None:
        spec = request.request.spec
        effective = resources if resources is not None else spec.resources
        try:
            require_explicit_resources(effective)
        except ValueError as exc:
            # Historical documents stay decodable for replay, but an unstarted
            # historical request (shared-pool cpuMillis=0 or adaptive
            # minimumMemoryMiB) resolves to its fixed-resource successor at the
            # create step (MoonLadderStudios/MoonMind#4456); only a request
            # with no derivable successor fails here with an explicit replan
            # disposition rather than a silent substitution.
            historical = ""
            try:
                if is_historical_shared_or_adaptive(effective):
                    historical = (
                        " Retired shared-pool/adaptive semantics cannot be "
                        "re-executed; replan the job with one fixed explicit "
                        "cpuMillis/memoryMiB limit."
                    )
            except Exception:  # noqa: BLE001 - guidance only, never masks gate
                historical = ""
            raise ContainerJobBackendError(
                ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED,
                f"container-job resources are not explicit: {exc}.{historical}",
            ) from exc
        ceilings = self._settings
        checks = (
            (effective.cpu_millis, ceilings.max_cpu_millis, "cpuMillis"),
            (
                effective.memory_mib,
                ceilings.max_memory_mib,
                "memoryMiB",
            ),
            (effective.pids, ceilings.max_pids, "pids"),
            (spec.timeout_seconds, ceilings.max_timeout_seconds, "timeoutSeconds"),
        )
        for requested, ceiling, name in checks:
            if requested > ceiling:
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED,
                    f"{name}={requested} exceeds the deployment ceiling {ceiling} "
                    "and cannot be raised by a caller",
                )
        requested_shm = effective.shm_size
        if requested_shm is not None:
            requested_shm_mib = parse_size_bytes(requested_shm) / (1024 * 1024)
            if requested_shm_mib > ceilings.max_shm_size_mib:
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED,
                    f"shmSize={requested_shm} exceeds the deployment ceiling "
                    f"{ceilings.max_shm_size_mib}MiB and cannot be raised by a "
                    "caller",
                )
        gpu = effective.gpu
        if gpu is not None and ceilings.max_gpu_count is not None:
            # ``all`` is unbounded by definition, so a deployment that publishes
            # a finite device ceiling rejects it rather than silently clamping a
            # billing-relevant resource value.
            requested_devices = gpu.count
            if requested_devices == "all" or requested_devices > ceilings.max_gpu_count:
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.GPU_COUNT_UNSUPPORTED,
                    f"gpu.count={requested_devices} exceeds the deployment ceiling "
                    f"{ceilings.max_gpu_count} and cannot be raised by a caller",
                )

    async def _report_gpu_support(
        self, gpu: WorkloadGpuRequest
    ) -> GpuObservation:
        """Return the selected daemon's support report for one GPU request.

        Reports before the container starts, so an unsupported vendor or a
        daemon without the device-request API is refused with a stable generic
        class instead of running the caller's workload without the resource it
        asked for. Runtime and device availability are not observable without a
        launch; the daemon's own refusal is classified at create/start instead.
        """

        if gpu.vendor not in WORKLOAD_GPU_VENDORS:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.GPU_VENDOR_UNSUPPORTED,
                f"gpu.vendor={gpu.vendor} is not realizable by the selected "
                "container backend",
            )
        code, stdout, stderr = await self._runner(
            ("version", "--format", "{{.Server.Version}}")
        )
        if code:
            # This message becomes the caller-visible terminal outcome, and the
            # daemon's own connection diagnostic can name the deployment-owned
            # endpoint, its TLS material, or credential-bearing connection
            # detail. The caller contract stays a fixed string; the redacted
            # diagnostic goes only to trusted backend logs.
            logger.warning(
                "Container-job GPU support probe could not reach the container "
                "backend endpoint: %s",
                redact_sensitive_text(
                    stderr.decode(errors="replace").strip()[:500]
                ),
            )
            raise ContainerJobBackendError(
                ContainerJobFailureClass.INFRASTRUCTURE,
                "container backend endpoint is unreachable",
            )
        server_version = stdout.decode(errors="replace").strip()
        major_version = _docker_major_version(server_version)
        if major_version is None or major_version < _MIN_DEVICE_REQUEST_DOCKER_MAJOR:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.GPU_BACKEND_UNSUPPORTED,
                "selected container backend does not support device requests; "
                f"daemon reported {server_version or 'unknown'}",
            )
        return gpu_observation(gpu, backend_supported=True)

    def _reject_gpu_launch_refusal(
        self, gpu: WorkloadGpuRequest | None, *, stderr: bytes, exit_code: int
    ) -> None:
        """Raise the stable GPU class when the daemon refused the device request.

        The shared launch classifier is the single authority for what counts as a
        refused device request, so the canonical backend and the unrestricted
        launcher agree on the evidence. Container create and start are their own
        commands here, so such a failure is never an application exit. The daemon
        diagnostic itself is never echoed: it can name trusted host paths and
        endpoints.
        """

        failure = gpu_launch_refusal(
            gpu=gpu,
            stderr=stderr.decode(errors="replace"),
            exit_code=exit_code,
        )
        if failure is None:
            return
        raise ContainerJobBackendError(
            _GPU_LAUNCH_FAILURE_CLASSES[failure.reason],
            "selected container backend refused the requested GPU resource "
            f"({failure.reason})",
        )

    def _capacity_lock_key(self) -> str:
        raw = f"{self._backend_ref}\ncontainer-job-slots".encode()
        return hashlib.sha256(raw).hexdigest()

    async def _acquire_capacity_lock(self) -> _CapacityAdmissionLease:
        key = self._capacity_lock_key()
        try:
            return await self._capacity_lock.acquire(
                key,
                wait_seconds=_CAPACITY_LOCK_WAIT_SECONDS,
                poll_seconds=_CAPACITY_LOCK_POLL_SECONDS,
            )
        except TimeoutError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.INFRASTRUCTURE,
                "container-job capacity admission remained busy",
            ) from exc

    #: Container states that still hold a container-job slot. Admission is
    #: decided at ``start`` under the cross-worker capacity lock, so a merely
    #: created container has not yet claimed a slot: counting it would
    #: deadlock N+1 created waiters at a limit of N, with each waiter seeing
    #: the others as full and none ever starting. Only a container the daemon
    #: reports as started (restarting/running/paused) or being removed holds
    #: a slot. A stopped (exited/dead) or removed container holds nothing:
    #: the slot is released once the container is confirmed stopped. A created
    #: container that never reaches start is reaped by the ordinary
    #: stop/remove/cleanup path, never by the slot count.
    _SLOT_HOLDING_STATES = frozenset(
        {"restarting", "running", "paused", "removing"}
    )
    async def _container_states(self) -> dict[str, str]:
        """Return {container name: state} for every owned container job."""

        code, stdout, stderr = await self._runner(
            (
                "ps",
                "--all",
                "--filter",
                f"label={LABEL_CONTAINER_JOB}",
                "--format",
                "{{.Names}}\t{{.State}}",
            )
        )
        if code:
            # This message becomes the caller-visible terminal outcome, and the
            # daemon's own connection diagnostic can name the deployment-owned
            # endpoint, its TLS material, or credential-bearing connection
            # detail. The caller contract stays a fixed string; the redacted
            # diagnostic goes only to trusted backend logs.
            logger.warning(
                "Container-job slot inventory is unavailable: %s",
                redact_sensitive_text(
                    stderr.decode(errors="replace").strip()[:500]
                ),
            )
            raise ContainerJobBackendError(
                ContainerJobFailureClass.INFRASTRUCTURE,
                "container-job slot inventory is unavailable",
            )
        states: dict[str, str] = {}
        for line in stdout.decode(errors="replace").splitlines():
            name, _, state = line.partition("\t")
            name = name.strip().strip("/")
            if name:
                states[name] = state.strip().lower()
        return states

    async def _slot_holders(self) -> dict[str, str]:
        """Return {container name: state} for every owned container-job slot.

        The daemon is the slot ledger: a container the daemon reports in a
        slot-holding state occupies a slot however the worker that launched it
        fared, so a worker lost after a successful start can neither duplicate
        execution nor free a slot whose outcome is uncertain. Admission itself
        runs at ``start`` under the cross-worker capacity lock, so a merely
        created container has not yet claimed a slot and is not counted here.
        An unreadable daemon fails closed rather than reading as an empty
        backend.
        """

        return self._holding_slots(await self._container_states())

    @classmethod
    def _holding_slots(cls, states: dict[str, str]) -> dict[str, str]:
        return {
            name: state
            for name, state in states.items()
            if state in cls._SLOT_HOLDING_STATES
        }

    def _slot_wait_message(self) -> str:
        limit = int(self._settings.max_active_jobs)
        return (
            "Waiting for a container-job slot. "
            f"The configured limit is {limit}."
        )

    async def _admit_job_slot(
        self,
        request: ContainerJobActivityRequest,
        *,
        container_name: str,
        states: dict[str, str],
    ) -> None:
        """Admit one job into its container-job slot or wait for one.

        The caller holds the cross-worker capacity lock, so the daemon
        enumeration and the ``docker start`` that follows are one serialized
        operation: two workers racing for the final slot cannot both observe
        it free. A retry never acquires a second slot for the same job — a
        job whose own container already holds a slot (restarting, running,
        paused, or being removed) is admitted unconditionally. A job whose
        container is only created has not yet claimed a slot, so it is
        admitted on the same basis as a job with no container yet; the lock
        serializes competing created waiters so exactly one starts per free
        slot. Agent hosts and their subordinate test jobs use separate counts
        (host leases vs this job ledger), so an agent occupying the final
        host slot can still launch the test job it is waiting for.
        """

        holders = self._holding_slots(states)
        own_state = holders.get(container_name)
        if own_state in self._SLOT_HOLDING_STATES:
            # A retry after an uncertain start: the container provably holds
            # this job's slot, so it must proceed, never wait or double-count.
            # This covers every slot-holding daemon state, not just running:
            # a paused/restarting/removing own container still occupies the
            # slot and must not be parked behind other holders.
            return
        others = sum(1 for name in holders if name != container_name)
        if others < int(self._settings.max_active_jobs):
            return
        message = self._slot_wait_message()
        if request.wait_for_capacity:
            raise _CapacityWait(message)
        raise ContainerJobBackendError(
            ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED,
            message,
        )

    @staticmethod
    def _reject_forbidden_launch_args(
        args: Sequence[str], *, expected_network: str | None = None,
        expected_service_host: str | None = None,
        expected_scoped_ip: str | None = None,
    ) -> None:
        service_flags = set()
        if expected_service_host is not None:
            for flag, expected in (("--dns", "127.0.0.1"), ("--add-host", expected_service_host)):
                values = []
                for index, token in enumerate(args):
                    if token == flag:
                        values.append(args[index + 1] if index + 1 < len(args) else None)
                    elif token.startswith(flag + "="):
                        values.append(token.split("=", 1)[1])
                if values != [expected]:
                    raise RuntimeError("service name resolution is not deployment-authorized")
                service_flags.add(flag)
        if expected_scoped_ip is not None:
            if [args[i + 1] for i, token in enumerate(args[:-1]) if token == "--ip"] != [expected_scoped_ip]:
                raise RuntimeError("scoped egress address is not deployment-authorized")
            service_flags.add("--ip")
        network_values: list[str] = []
        for index, token in enumerate(args):
            if token == "--network":
                if index + 1 >= len(args):
                    raise RuntimeError("refusing to launch without a network value")
                network_values.append(args[index + 1])
            elif token.startswith("--network="):
                network_values.append(token.split("=", 1)[1])
        if expected_network is not None and network_values != [expected_network]:
            raise RuntimeError(
                "refusing to launch owned container with an unapproved network"
            )
        for token in args:
            flag = token.split("=", 1)[0]
            if flag in _FORBIDDEN_LAUNCH_FLAGS and flag not in service_flags:
                raise RuntimeError(
                    f"refusing to launch owned container with forbidden flag: {flag}"
                )
            if token.lower() in _TRUTHY_PRIVILEGED:
                raise RuntimeError(
                    "refusing to launch owned container in privileged mode"
                )
            if any(source in token for source in _FORBIDDEN_MOUNT_SOURCES):
                raise RuntimeError(
                    "refusing to launch owned container with a forbidden mount source"
                )

    # -------------------------------------------------------------- operations

    async def check_readiness(self) -> ContainerJobActivityResult:
        """Fail fast when the deployment-selected endpoint is missing/unreachable."""

        if not self._settings.enabled:
            raise ContainerBackendReadinessError(
                "container-job backend is disabled by deployment configuration"
            )
        self._settings.require_endpoint()
        code, stdout, stderr = await self._runner(
            ("version", "--format", "{{.Server.Version}}")
        )
        if code:
            detail = stderr.decode(errors="replace").strip()[:500]
            raise ContainerBackendReadinessError(
                f"container-job backend endpoint is unreachable: {detail}"
            )
        if self._workspace_volume_name is not None:
            server_version = stdout.decode(errors="replace").strip()
            major_version = _docker_major_version(server_version)
            if (
                major_version is None
                or major_version < _MIN_VOLUME_SUBPATH_DOCKER_MAJOR
            ):
                observed = server_version or "unknown"
                raise ContainerBackendReadinessError(
                    "container-job backend requires Docker Engine 26 or newer "
                    "for workspace volume subpath mounts; selected daemon "
                    f"reported {observed}"
                )
        return ContainerJobActivityResult()

    async def assessment_readiness(self, request, *, kind, selection, caches):
        """Prepare the admitted tool image, then inspect it without target authority.

        Image preparation retains its normal deployment policy and lock owner.
        The diagnostic has no workspace, credentials or egress, never reserves
        an assessment job, and cannot create a missing feed volume implicitly.
        """
        from api_service.services.assessment_runtime_readiness import readiness_failure

        mounted = []
        for selected in caches:
            cache = next(
                (
                    item
                    for item in self._settings.cache_sources
                    if item.cache_ref == selected["cacheRef"]
                ),
                None,
            )
            if (
                cache is None
                or not cache.read_only
                or not selected["readOnly"]
                or cache.target != selected["target"]
            ):
                return readiness_failure("feed_cache_unavailable")
            code, _, _ = await self._runner(("volume", "inspect", cache.volume_name))
            if code:
                return readiness_failure("feed_cache_unavailable")
            mounted.extend(
                (
                    "--mount",
                    f"type=volume,src={cache.volume_name},dst={cache.target},readonly,volume-nocopy",
                )
            )
        try:
            acquired = await self.acquire_image(request)
        except (ImageAcquisitionError, ContainerJobBackendError):
            return readiness_failure("scanner_image_unavailable", unavailable=True)
        image = acquired.resolved_image_ref
        if not image:
            return readiness_failure("scanner_image_unavailable", unavailable=True)
        name = "mm-assessment-readiness-" + uuid.uuid4().hex
        # Opengrep executes its unpacked runtime from private scratch.
        # The fixed localhost name keeps offline Java startup out of DNS.
        args = [
            "run",
            "--rm",
            "--name",
            name,
            "--pull=never",
            "--network",
            "none",
            "--hostname",
            "localhost",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--cpus",
            "1",
            "--memory",
            "1g",
            "--pids-limit",
            "128",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=536870912",
            "--env",
            "HOME=/tmp",
            "--env",
            "TMPDIR=/tmp",
            *mounted,
        ]
        if kind in {"repository-scan", "image-assessment"}:
            field = "repositoryScan" if kind == "repository-scan" else "imageAssessment"
            args.extend(
                (
                    "--entrypoint",
                    "timeout",
                    image,
                    "--signal=TERM",
                    "--kill-after=5s",
                    "75s",
                    "python",
                    "-I",
                    "-m",
                    "moonmind.security.scanner_readiness",
                    json.dumps({field: selection}, separators=(",", ":")),
                )
            )
        elif kind == "cloud-assessment":
            args.extend(
                (
                    "--entrypoint",
                    "timeout",
                    image,
                    "--signal=TERM",
                    "--kill-after=5s",
                    "75s",
                    "sh",
                    "-c",
                    # The supported upstream image keeps its console script in
                    # its user's virtualenv rather than on the overridden PATH.
                    'p="$(command -v prowler)"; if [ -z "$p" ]; then '
                    'for candidate in /home/*/.venv/bin/prowler; do '
                    'if [ -x "$candidate" ]; then p="$candidate"; break; fi; '
                    'done; fi; [ -n "$p" ] || exit 127; exec "$p" --version',
                )
            )
        elif kind == "endpoint-assessment":
            # OpenSCAP runs and the selected shipped datastream matches the
            # image's content manifest; no input, target or network.
            args.extend(
                (
                    "--entrypoint",
                    "timeout",
                    image,
                    "--signal=TERM",
                    "--kill-after=5s",
                    "75s",
                    "python",
                    "-I",
                    "-m",
                    "moonmind.security.endpoint_assessment_runner",
                    "--readiness",
                    json.dumps(selection, separators=(",", ":")),
                )
            )
        elif kind == "web-assessment":
            args.extend(
                (
                    "--entrypoint",
                    "timeout",
                    image,
                    "--signal=TERM",
                    "--kill-after=5s",
                    "75s",
                    "/zap/zap.sh",
                    "-Xmx512m",
                    "-dir",
                    "/tmp/zap",
                    "-version",
                )
            )
        else:
            return readiness_failure("invalid_assessment_input")
        try:
            async with asyncio.timeout(90):
                if self._uses_default_runner:

                    async def discard_output(stream, line):
                        pass

                    code, stdout, _ = await self._run(
                        tuple(args),
                        on_output=discard_output,
                        output_limit_bytes=16385,
                        timeout_seconds=90,
                    )
                else:
                    code, stdout, _ = await self._runner(tuple(args))
            if code:
                return readiness_failure("scanner_probe_unavailable", unavailable=True)
            if len(stdout) > 16384:
                return readiness_failure("scanner_probe_unavailable", unavailable=True)
            if kind in {"cloud-assessment", "web-assessment", "endpoint-assessment"}:
                # Fixed offline entrypoints; don't expose upstream console text.
                if not re.search(rb"[0-9]+\.[0-9]+", stdout):
                    return readiness_failure("scanner_probe_unavailable", unavailable=True)
                return {
                    "status": "ready",
                    "diagnostics": [],
                    "checks": [
                        {
                            "component": "scanner",
                            "status": "ready",
                            "code": "scanner_available",
                        },
                        (
                            {
                                "component": "content",
                                "status": "ready",
                                "code": "content_available",
                            }
                            if kind == "endpoint-assessment"
                            else {
                                "component": "targetAccess",
                                "status": "unverified",
                                "code": "not_probed",
                            }
                        ),
                    ],
                }
            from api_service.services.assessment_runtime_readiness import (
                validate_probe_result,
            )

            return validate_probe_result(stdout, kind=kind, selection=selection)
        except (TimeoutError, ValueError, OSError):
            return readiness_failure("scanner_probe_unavailable", unavailable=True)
        finally:
            # The in-container timeout also bounds lifetime if this worker dies.
            # A canceled Docker CLI need not stop its daemon-owned container.
            # Unique names belong only to this invocation, including retries.
            async def remove_diagnostic():
                # Put the deadline inside the shield so cancellation cannot
                # orphan an unbounded Docker cleanup CLI.
                async with asyncio.timeout(15):
                    return await self._runner(("rm", "-f", name))

            try:
                await asyncio.shield(remove_diagnostic())
            except (TimeoutError, OSError):
                logger.warning("assessment readiness container cleanup unavailable")

    async def network_ready(self, network_ref: str) -> bool:
        """Return live Docker authority for one deployment-owned network ref."""

        code, _, _ = await self._runner(("network", "inspect", network_ref))
        return code == 0

    @property
    def command_runner(self) -> CommandRunner:
        """Expose only the normalized trusted runner for backend attestation."""

        return self._runner

    async def resolve_workspace(self, request: ContainerJobActivityRequest):
        locator = request.request.spec.workspace_ref
        if locator is None:
            # Source-free: the job reads only captured artifacts and job-owned
            # storage, so there is no workspace to authorize or mount.
            return ContainerJobActivityResult(workspaceProbe="not_mounted")
        if login_mode_enabled():
            # Other locator kinds have no verified human owner at this boundary.
            if not isinstance(locator, SandboxWorkspaceLocator):
                raise RuntimeError("container-job workspace owner cannot be verified")
            record = SandboxWorkspaceRecordStore(self._workspace_root).load(locator.workspace_id)
            if (
                record is None
                or await workflow_owner_id(record.workflow_id, require_user=True)
                != await self._human_job_owner(request)
            ):
                raise RuntimeError("container-job workspace owner cannot be verified")
            root = self._workspace_root / "temporal_sandbox" / locator.workspace_id
            if root.is_symlink():
                raise RuntimeError("container-job workspace owner root is a symbolic link")
            workspace = resolve_sandbox_workspace_locator(
                locator,
                workspace_root=self._workspace_root,
                expected_workspace_id=record.workspace_id,
                owner_record=record,
                expected_workflow_id=record.workflow_id,
                expected_step_execution_id=record.step_execution_id,
            )
        elif isinstance(locator, ManagedWorkspaceLocator):
            if self._managed_run_store is None:
                raise RuntimeError("managed run store is unavailable")
            workspace = resolve_managed_workspace_locator(
                locator,
                store=self._managed_run_store,
                current_agent_run_id=locator.agent_run_id,
                current_runtime_id=locator.runtime_id,
            )
        elif isinstance(locator, SandboxWorkspaceLocator):
            sandbox_root = (self._workspace_root / "temporal_sandbox").resolve()
            workspace_root = (sandbox_root / locator.workspace_id).resolve()
            if workspace_root.parent != sandbox_root:
                raise RuntimeError("container-job sandbox identity escapes its authority")
            workspace = (workspace_root / locator.relative_path).resolve()
            if not workspace.is_relative_to(workspace_root):
                raise RuntimeError("authorized container-job workspace escapes its authority")
        elif isinstance(locator, ExternalStateLocator):
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", locator.artifact_ref)
            workspace = (self._workspace_root / safe).resolve()
        else:  # pragma: no cover - discriminated schema prevents this
            raise RuntimeError("unsupported container-job workspace locator")
        if (
            workspace == self._workspace_root
            or not workspace.is_relative_to(self._workspace_root)
            # Job-owned attachment storage shares the store but is never a
            # workspace another job could mount.
            or workspace.is_relative_to(
                self._workspace_root / attachments.ATTACHMENT_ROOT_NAME
            )
            or not workspace.is_dir()
        ):
            raise RuntimeError("authorized container-job workspace is unavailable")
        # Report a non-sensitive probe result only; the resolved host path is
        # returned for the trusted launch boundary but never recorded as an
        # observation.
        result = ContainerJobActivityResult(
            resolvedWorkspaceRef=str(workspace), workspaceProbe="visible"
        )
        if self._workspace_volume_name is not None:
            relative = workspace.relative_to(self._workspace_root).as_posix()
            if not relative or relative == "." or "," in relative:
                raise RuntimeError(
                    "authorized container-job workspace has an invalid volume subpath"
                )
            result.resolved_workspace_volume_name = self._workspace_volume_name
            result.resolved_workspace_volume_subpath = relative
        return result

    async def _inspect_image(
        self, image: str
    ) -> tuple[bool, str, str | None]:
        """Return ``(present, resolved_launch_ref, resolved_digest)``.

        Presence is probed on the selected daemon, never in the caller
        container. The resolved launch reference is the exact image id so the
        container launches the observed content, not a mutable tag.
        """

        code, stdout, stderr = await self._runner(
            ("image", "inspect", "--format", _INSPECT_FORMAT, image)
        )
        if code:
            detail = stderr.decode(errors="replace")
            if "no such image" not in detail.lower() and "not found" not in detail.lower():
                failure = classify_pull_failure(detail)
                if failure == ContainerJobFailureClass.IMAGE:
                    failure = ContainerJobFailureClass.IMAGE_BACKEND_UNAVAILABLE
                raise ImageAcquisitionError(
                    "docker image inspection failed",
                    failure_class=failure,
                )
            return False, image, None
        text = stdout.decode(errors="replace").strip()
        image_id, _, repo_digests = text.partition("\t")
        image_id = image_id.strip()
        digest = parse_resolved_digest(repo_digests, image_id)
        return True, (image_id or image), digest

    async def _publish_pull_diagnostics(
        self,
        request: ContainerJobActivityRequest,
        stdout: bytes,
        stderr: bytes,
    ) -> str | None:
        """Publish a bounded tail of pull output as durable diagnostics.

        The bounded tail is the only pull output that leaves this activity; the
        raw, potentially multi-gigabyte progress stream never reaches Temporal
        history.
        """

        if self._publish is None:
            return None
        combined = stdout + (b"\n[stderr]\n" + stderr if stderr else b"")
        bounded = combined[-_PULL_DIAGNOSTICS_MAX_BYTES:]
        try:
            return await self._publish(
                request, f"{request.job_id}-image-pull.txt", bounded
            )
        except Exception:
            # Diagnostics are auxiliary evidence and must never mask the pull
            # outcome; a failure to persist them is tolerated.
            return None

    async def _pull_image(
        self,
        request: ContainerJobActivityRequest,
        image: str,
        *,
        image_source_ref: str | None = None,
        direct_reference: bool = False,
        auth_dir: Path | None = None,
        secrets: Sequence[str] = (),
    ) -> tuple[int, str | None]:
        """Pull ``image``, returning ``(duration_ms, diagnostics_ref)``.

        Raises :class:`ImageAcquisitionError` with a granular failure class when
        the pull fails, attaching the bounded diagnostics reference. An
        ``auth_dir`` only selects the transport: an authorized pull is still
        classified and diagnosed exactly like an anonymous one, so a missing
        tag, backend outage, or timeout keeps its own failure class instead of
        collapsing into an authentication error.
        """

        started = time.monotonic()
        argv = (
            ("pull", image)
            if auth_dir is None
            else ("--config", str(auth_dir), "pull", image)
        )
        tails = {"stdout": b"", "stderr": b""}
        diagnostics_ref = None
        last_publish_at = None

        async def publish_progress() -> None:
            nonlocal diagnostics_ref, last_publish_at
            ref = await self._publish_pull_diagnostics(
                request, tails["stdout"], tails["stderr"]
            )
            last_publish_at = time.monotonic()
            if ref is not None:
                diagnostics_ref = ref
                request.logs_ref = ref
                if self._write_projection is not None:
                    try:
                        await self._write_projection(request)
                    except Exception:
                        # A stale live projection is auxiliary; it must never
                        # interrupt or reclassify the pull itself.
                        pass

        async def on_output(stream: str, line: bytes) -> None:
            safe = _redact(line.decode(errors="replace"), secrets).encode()
            tails[stream] = (tails[stream] + safe)[-_PULL_DIAGNOSTICS_MAX_BYTES:]
            if last_publish_at is None or time.monotonic() - last_publish_at >= 15:
                await publish_progress()

        if self._uses_default_runner:
            try:
                code, stdout, stderr = await self._run(argv, on_output=on_output)
            finally:
                # Cancellation kills the CLI through the shared runner; retain
                # the last safe output before the Activity releases ownership.
                if any(tails.values()):
                    await publish_progress()
        else:
            code, stdout, stderr = await self._runner(argv)
        duration_ms = int((time.monotonic() - started) * 1000)
        if secrets:
            stdout = _redact(stdout.decode(errors="replace"), secrets).encode()
            stderr = _redact(stderr.decode(errors="replace"), secrets).encode()
        if not self._uses_default_runner:
            diagnostics_ref = await self._publish_pull_diagnostics(
                request, stdout, stderr
            )
        if code:
            failure = classify_pull_failure(stderr.decode(errors="replace"))
            detail = f"docker pull failed for the requested image ({failure.value})"
            if failure is ContainerJobFailureClass.IMAGE_PULL_AUTH_FAILED:
                detail += (
                    " A registry denial does not establish that the repository or "
                    "tag exists. Verify successful image publication and the exact "
                    "reference, then the existing pull identity's permissions before "
                    "changing credentials or image admission."
                )
            if (
                failure is ContainerJobFailureClass.IMAGE_PULL_AUTH_FAILED
                and auth_dir is None
                and image_source_ref is not None
                and direct_reference
            ):
                # The job named an image inside a declared ghcr.io repository,
                # which authenticates only through the deployment GitHub
                # credential. A source registryCredentialRef would not apply
                # to this request, so never advise it here.
                detail += (
                    " The image is in the repository of deployment image source "
                    f"{image_source_ref!r}, but no deployment GitHub credential "
                    "was available, so the pull was anonymous and the registry "
                    "denied it. Give the deployment GitHub credential "
                    "(repository-connection:git-default, or GITHUB_TOKEN while "
                    "that connection is not recorded) read:packages and leave "
                    "MOONMIND_GHCR_PULL_FROM_GITHUB_TOKEN_ENABLED enabled, or "
                    f"submit imageSourceRef {image_source_ref!r} instead of a "
                    "direct image."
                )
            elif (
                failure is ContainerJobFailureClass.IMAGE_PULL_AUTH_FAILED
                and auth_dir is None
                and image_source_ref is not None
            ):
                # This source took the public path because it declares no
                # credential, and the registry denied the anonymous pull. Name
                # the source, the registry, and the setting; an operator should
                # not have to read the backend to learn which of several
                # deployment sources needs authenticating. Never name the
                # credential itself.
                registry = normalize_image_reference(image).registry
                detail += (
                    f" Deployment image source {image_source_ref!r} resolved to "
                    f"{registry} without a registryCredentialRef, so the pull was "
                    "anonymous and the registry denied it. Configure that source's "
                    "registryCredentialRef with a managed secret holding "
                    "'username:token' for that registry, or point the source at a "
                    "publicly readable image."
                )
            elif (
                failure is ContainerJobFailureClass.IMAGE_PULL_AUTH_FAILED
                and auth_dir is not None
            ):
                detail += " The pull used an existing authorized registry identity."
            raise ImageAcquisitionError(
                detail,
                failure_class=failure,
                diagnostics_ref=diagnostics_ref,
            )
        return duration_ms, diagnostics_ref

    def _declared_registry_source_ref(self, image: str) -> str | None:
        """Return the credential-free ghcr.io source declaring ``image``'s repository.

        Matching is exact on registry and repository, never on tag or digest,
        so the requested reference is pulled unchanged. Only ``ghcr.io`` can
        match, because only there does a declared source supply a credential
        (the deployment GitHub identity). A source bound to its own
        ``registryCredentialRef`` never matches: that identity is selected
        through the source and its grant, not replaced by another one.
        """

        requested = normalize_image_reference(image)
        if requested.registry.lower() != "ghcr.io":
            return None
        for source in self._settings.image_sources:
            if not isinstance(source, RegistryImageSource):
                continue
            if source.registry_credential_ref:
                continue
            declared = normalize_image_reference(source.image)
            if (
                declared.registry.lower() == requested.registry.lower()
                and declared.repository == requested.repository
            ):
                return source.source_ref
        return None

    async def _deployment_ghcr_credential(
        self, image: str, image_source_ref: str | None
    ) -> RegistryCredential | None:
        """Derive a ``ghcr.io`` identity for a deployment-declared image.

        Restricted on purpose. The repository must come from a deployment image
        source, never from job input alone, and the registry must be
        ``ghcr.io``, because a GitHub token is meaningless anywhere else and
        must not be presented to a registry or repository an image string
        could name.
        """

        if image_source_ref is None:
            return None
        if normalize_image_reference(image).registry.lower() != "ghcr.io":
            return None
        derived = await github_derived_ghcr_credentials()
        if derived is None:
            return None
        username, secret = derived
        return RegistryCredential(username=username, secret=secret)

    def _local_build_key(self, recipe: LocalImageRecipe, platform: str) -> str:
        """Hash the normalized recipe and only its declared effective inputs."""

        root = recipe.context_root.resolve()
        digest = hashlib.sha256()
        normalized_recipe = {
            "sourceRef": recipe.source_ref,
            "image": recipe.image,
            "dockerfile": recipe.dockerfile,
            "target": recipe.target,
            "buildArgs": list(recipe.build_args),
            "fingerprintInputs": list(recipe.fingerprint_inputs),
            "recipeVersion": recipe.recipe_version,
            "platform": platform,
        }
        digest.update(
            json.dumps(
                normalized_recipe, sort_keys=True, separators=(",", ":")
            ).encode()
        )
        for pattern in recipe.fingerprint_inputs:
            matches: list[Path] = []
            for candidate in root.glob(pattern):
                resolved = candidate.resolve()
                if not resolved.is_relative_to(root) or (
                    recipe.recipe_version == "installed-v1" and candidate.is_symlink()
                ):
                    raise ImageAcquisitionError(
                        "local image build input escapes the deployment root",
                        failure_class=ContainerJobFailureClass.IMAGE_BUILD_INPUTS_UNAVAILABLE,
                    )
                if resolved.is_file() or (
                    recipe.recipe_version == "installed-v1" and resolved.is_dir()
                ):
                    matches.append(resolved)
            if not matches:
                raise ImageAcquisitionError(
                    f"local image build input is unavailable: {pattern}",
                    failure_class=ContainerJobFailureClass.IMAGE_BUILD_INPUTS_UNAVAILABLE,
                )
            for path in sorted(set(matches)):
                relative = path.relative_to(root).as_posix()
                metadata = json.dumps(
                    [
                        relative,
                        path.stat().st_mode & 0o777,
                        "directory" if path.is_dir() else "file",
                    ]
                ).encode()
                digest.update(len(metadata).to_bytes(8, "big"))
                digest.update(metadata)
                if path.is_dir():
                    continue
                contents = hashlib.sha256()
                with path.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        contents.update(chunk)
                digest.update(contents.digest())
        return f"sha256:{digest.hexdigest()}"

    async def _daemon_platform(self) -> str:
        code, stdout, stderr = await self._runner(
            ("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}")
        )
        platform = stdout.decode(errors="replace").strip()
        if code or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", platform):
            detail = stderr.decode(errors="replace").strip()[:500]
            raise ImageAcquisitionError(
                f"container backend platform is unavailable: {detail}",
                failure_class=ContainerJobFailureClass.IMAGE_BACKEND_UNAVAILABLE,
            )
        return platform.lower()

    async def _inspect_local_image(
        self,
        recipe: LocalImageRecipe,
        *,
        build_key: str,
        platform: str,
    ) -> _LocalImageObservation:
        code, stdout, stderr = await self._runner(
            ("image", "inspect", "--format", _LOCAL_INSPECT_FORMAT, recipe.image)
        )
        if code:
            detail = stderr.decode(errors="replace").lower()
            if "no such image" in detail or "not found" in detail:
                return _LocalImageObservation(False, recipe.image, None, False)
            raise ImageAcquisitionError(
                "docker image inspection failed",
                failure_class=ContainerJobFailureClass.IMAGE_BACKEND_UNAVAILABLE,
            )
        try:
            observed = json.loads(stdout.decode(errors="replace"))
        except (json.JSONDecodeError, TypeError) as exc:
            raise ImageAcquisitionError(
                "docker returned an invalid local image observation",
                failure_class=ContainerJobFailureClass.IMAGE_BACKEND_UNAVAILABLE,
            ) from exc
        image_id = str(observed.get("id") or "").strip()
        repo_digests = ",".join(observed.get("repoDigests") or [])
        digest = parse_resolved_digest(repo_digests, image_id)
        labels = observed.get("labels") or {}
        observed_platform = (
            f"{str(observed.get('os') or '').lower()}/"
            f"{str(observed.get('architecture') or '').lower()}"
        )
        fresh = (
            isinstance(labels, dict)
            and labels.get(LABEL_IMAGE_SOURCE) == recipe.source_ref
            and labels.get(LABEL_IMAGE_BUILD_KEY) == build_key
            and labels.get(LABEL_IMAGE_RECIPE_VERSION) == recipe.recipe_version
            and observed_platform == platform
        )
        if fresh and recipe.max_age_seconds is not None:
            built_at = _parse_rfc3339(str(labels.get(LABEL_IMAGE_BUILT_AT) or ""))
            if built_at is None:
                fresh = False
            else:
                age = datetime.now(timezone.utc) - built_at
                fresh = timedelta(0) <= age <= timedelta(
                    seconds=recipe.max_age_seconds
                )
        return _LocalImageObservation(
            True, image_id or recipe.image, digest, fresh
        )

    async def _publish_build_diagnostics(
        self,
        request: ContainerJobActivityRequest,
        stdout: bytes,
        stderr: bytes,
    ) -> str | None:
        if self._publish is None:
            return None
        combined = stdout + (b"\n[stderr]\n" + stderr if stderr else b"")
        try:
            return await self._publish(
                request,
                f"{request.job_id}-image-build.txt",
                combined[-_BUILD_DIAGNOSTICS_MAX_BYTES:],
            )
        except Exception:
            return None

    async def _build_local_image(
        self,
        request: ContainerJobActivityRequest,
        recipe: LocalImageRecipe,
        *,
        build_key: str,
        platform: str,
    ) -> tuple[int, str | None]:
        root = recipe.context_root.resolve()
        dockerfile = (root / recipe.dockerfile).resolve()
        if not dockerfile.is_relative_to(root) or not dockerfile.is_file():
            raise ImageAcquisitionError(
                "configured local image Dockerfile is unavailable",
                failure_class=ContainerJobFailureClass.IMAGE_BUILD_INPUTS_UNAVAILABLE,
            )
        if self._write_projection is not None:
            request.state = ContainerJobState.BUILDING_IMAGE
            try:
                await self._write_projection(request)
            except Exception:
                # The durable workflow remains authoritative. A failed status
                # projection must not turn a successful provision into failure.
                pass
        built_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        args: list[str] = [
            "build",
            # The deployment uses a Buildx docker-container builder. Without an
            # explicit output mode that builder can report a successful build
            # while leaving the daemon's existing tag unchanged, so the
            # authoritative post-build inspection correctly sees a stale image.
            # Load the result into the selected Docker Engine before validating
            # the freshness labels.
            "--load",
            "--file",
            str(dockerfile),
            "--tag",
            recipe.image,
            "--platform",
            platform,
            "--pull",
            "--label",
            f"{LABEL_IMAGE_SOURCE}={recipe.source_ref}",
            "--label",
            f"{LABEL_IMAGE_BUILD_KEY}={build_key}",
            "--label",
            f"{LABEL_IMAGE_BUILT_AT}={built_at}",
            "--label",
            f"{LABEL_IMAGE_RECIPE_VERSION}={recipe.recipe_version}",
        ]
        if recipe.target:
            args.extend(("--target", recipe.target))
        for name, value in recipe.build_args:
            args.extend(("--build-arg", f"{name}={value}"))
        args.append(str(root))
        started = time.monotonic()
        code, stdout, stderr = await self._runner(tuple(args))
        duration_ms = int((time.monotonic() - started) * 1000)
        diagnostics_ref = await self._publish_build_diagnostics(request, stdout, stderr)
        if code:
            detail = stderr.decode(errors="replace").lower()
            failure = (
                ContainerJobFailureClass.IMAGE_BUILD_TIMEOUT
                if "timed out" in detail or "deadline exceeded" in detail
                else ContainerJobFailureClass.IMAGE_BUILD_FAILED
            )
            raise ImageAcquisitionError(
                f"local image build failed for source {recipe.source_ref!r}",
                failure_class=failure,
                diagnostics_ref=diagnostics_ref,
            )
        return duration_ms, diagnostics_ref

    async def _validate_local_image(
        self, recipe: LocalImageRecipe, resolved_ref: str
    ) -> None:
        args = (
            "run",
            "--rm",
            "--network",
            recipe.validation_network_mode,
            resolved_ref,
            *recipe.validation_command,
        )
        code, _, _ = await self._runner(args)
        if code:
            raise ImageAcquisitionError(
                f"local image validation failed for source {recipe.source_ref!r}",
                failure_class=ContainerJobFailureClass.IMAGE_VALIDATION_FAILED,
            )

    async def _acquire_local_image(
        self, request: ContainerJobActivityRequest, recipe: LocalImageRecipe
    ) -> ContainerJobActivityResult:
        platform = await self._daemon_platform()
        build_key = await asyncio.to_thread(
            self._local_build_key, recipe, platform
        )
        observed = await self._inspect_local_image(
            recipe, build_key=build_key, platform=platform
        )
        present_at_start = observed.present
        fresh_at_start = observed.fresh
        if observed.fresh:
            await self._validate_local_image(recipe, observed.resolved_ref)
            return self._local_image_result(
                recipe,
                observed,
                build_key=build_key,
                cache_present=True,
                cache_hit=True,
                fresh_at_start=True,
                lock_wait_ms=0,
                action="reuse",
            )

        key = hashlib.sha256(
            f"{self._backend_ref}\n{recipe.source_ref}\n{platform}\n{build_key}".encode()
        ).hexdigest()
        owner_id = f"{os.getpid()}:{request.job_id}:{uuid.uuid4().hex}"
        waited_started = time.monotonic()
        lease_ttl = max(
            self._pull_lease_ttl_seconds,
            float(request.request.spec.timeout_seconds + 60),
        )
        max_wait = max(
            self._pull_lock_max_wait_seconds,
            float(request.request.spec.timeout_seconds + 60),
        )
        while True:
            lock_wait_ms = int((time.monotonic() - waited_started) * 1000)
            acquired = await self._image_lock.try_acquire(
                key, ttl_seconds=lease_ttl, owner_id=owner_id
            )
            if acquired:
                try:
                    observed = await self._inspect_local_image(
                        recipe, build_key=build_key, platform=platform
                    )
                    if observed.fresh:
                        await self._validate_local_image(
                            recipe, observed.resolved_ref
                        )
                        return self._local_image_result(
                            recipe,
                            observed,
                            build_key=build_key,
                            cache_present=present_at_start,
                            cache_hit=True,
                            fresh_at_start=fresh_at_start,
                            lock_wait_ms=lock_wait_ms,
                            action="reuse",
                        )
                    build_ms, diagnostics_ref = await self._build_local_image(
                        request,
                        recipe,
                        build_key=build_key,
                        platform=platform,
                    )
                    observed = await self._inspect_local_image(
                        recipe, build_key=build_key, platform=platform
                    )
                    if not observed.fresh:
                        raise ImageAcquisitionError(
                            "local image is not fresh after a completed build",
                            failure_class=ContainerJobFailureClass.IMAGE_BUILD_FAILED,
                            diagnostics_ref=diagnostics_ref,
                        )
                    await self._validate_local_image(recipe, observed.resolved_ref)
                    return self._local_image_result(
                        recipe,
                        observed,
                        build_key=build_key,
                        cache_present=present_at_start,
                        cache_hit=False,
                        fresh_at_start=fresh_at_start,
                        lock_wait_ms=lock_wait_ms,
                        action="build",
                        build_duration_ms=build_ms,
                        diagnostics_ref=diagnostics_ref,
                    )
                finally:
                    await self._image_lock.release(key, owner_id)

            await asyncio.sleep(self._pull_lock_poll_seconds)
            observed = await self._inspect_local_image(
                recipe, build_key=build_key, platform=platform
            )
            if observed.fresh:
                await self._validate_local_image(recipe, observed.resolved_ref)
                return self._local_image_result(
                    recipe,
                    observed,
                    build_key=build_key,
                    cache_present=present_at_start,
                    cache_hit=True,
                    fresh_at_start=fresh_at_start,
                    lock_wait_ms=int((time.monotonic() - waited_started) * 1000),
                    action="reuse",
                )
            if time.monotonic() - waited_started > max_wait:
                raise ImageAcquisitionError(
                    "timed out waiting for concurrent local image provisioning",
                    failure_class=ContainerJobFailureClass.IMAGE_BUILD_TIMEOUT,
                )

    def _local_image_result(
        self,
        recipe: LocalImageRecipe,
        observed: _LocalImageObservation,
        *,
        build_key: str,
        cache_present: bool,
        cache_hit: bool,
        fresh_at_start: bool,
        lock_wait_ms: int,
        action: str,
        build_duration_ms: int | None = None,
        diagnostics_ref: str | None = None,
    ) -> ContainerJobActivityResult:
        return ContainerJobActivityResult(
            resolvedImageRef=observed.resolved_ref,
            imageObservation=ImageObservation(
                requestedReference=recipe.image,
                sourceKind="local-build",
                imageSourceRef=recipe.source_ref,
                resolvedDigest=observed.digest,
                cachePresent=cache_present,
                cacheHit=cache_hit,
                buildKey=build_key,
                freshAtStart=fresh_at_start,
                provisionAction=action,
                provisionWaitedOnLock=lock_wait_ms > 0,
                pullLockWaitMs=max(0, lock_wait_ms),
                buildDurationMs=build_duration_ms,
            ),
            diagnosticsRef=diagnostics_ref,
        )

    async def acquire_image(self, request: ContainerJobActivityRequest):
        spec = request.request.spec
        # Workspace visibility is authorized before any expensive acquisition,
        # so a missing-image pull can never precede workspace resolution.
        if not request.resolved_workspace_ref and spec.workspace_ref is not None:
            raise ImageAcquisitionError(
                "workspace must be resolved before image acquisition",
                failure_class=ContainerJobFailureClass.WORKSPACE,
            )

        if request.wait_for_capacity and os.environ.get("MOONMIND_AGENT_RUNTIME_STORE"):
            from moonmind.workflows.temporal.runtime.docker_storage_maintenance import observe_storage_pressure
            pressure = observe_storage_pressure()
            if pressure.critical:
                # Reattaching an existing owned container is recovery, not
                # fresh disk-growing work, and must not be held by pressure.
                ownership = await self._reject_ownership_collision(request, self._name(request))
                if ownership is None:
                    return ContainerJobActivityResult(
                        capacityWait=(
                            f"Waiting for local storage headroom ({pressure.limiting_filesystem or 'unknown'}); "
                            f"workspace free bytes={pressure.workspace.free if pressure.workspace else 'unknown'}, "
                            f"host free bytes={pressure.host.free if pressure.host else 'unknown'}"
                        )
                    )

        if spec.image_source_ref is not None:
            try:
                source = self._settings.image_source(spec.image_source_ref)
            except Exception as exc:
                raise ImageAcquisitionError(
                    "requested deployment image source is not configured",
                    failure_class=ContainerJobFailureClass.IMAGE_BUILD_NOT_CONFIGURED,
                ) from exc
            if isinstance(source, LocalImageRecipe):
                return await self._acquire_local_image(request, source)
            if not isinstance(source, RegistryImageSource):
                raise ImageAcquisitionError(
                    "requested deployment image source kind is unsupported",
                    failure_class=ContainerJobFailureClass.IMAGE_BUILD_NOT_CONFIGURED,
                )
            image = source.image
            policy = source.pull_policy
            image_source_ref = source.source_ref
            credential_ref = source.registry_credential_ref
            declared_source_ref = image_source_ref
        else:
            if spec.image is None:  # schema validation is the public guard
                raise ImageAcquisitionError(
                    "container image is not configured",
                    failure_class=ContainerJobFailureClass.IMAGE_NOT_FOUND,
                )
            image = spec.image
            policy = spec.pull_policy
            image_source_ref = None
            credential_ref = spec.registry_credential_ref
            # A direct reference inside a repository the deployment already
            # declared is that source's image at another tag or digest, so it
            # authenticates as that source would. Any other reference stays
            # workflow input and is pulled anonymously.
            declared_source_ref = (
                self._declared_registry_source_ref(image)
                if credential_ref is None
                else None
            )

        authorization = request.registry_authorization
        if authorization is not None and authorization.credential_ref != credential_ref:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.IMAGE_USE_DENIED,
                "registry credential does not match the authorized reference",
            )
        if authorization is not None and (
            normalize_image_reference(authorization.reference).identity
            != normalize_image_reference(image).identity
        ):
            raise ContainerJobBackendError(
                ContainerJobFailureClass.REPOSITORY_SCOPE_MISMATCH,
                "resolved image does not match the authorized reference",
            )
        if credential_ref is not None:
            return await self._acquire_private_image(
                request, image, policy, credential_ref
            )

        normalized = normalize_image_reference(image)
        key = image_lock_key(self._backend_ref, normalized)

        present, resolved_ref, digest = await self._inspect_image(image)
        present_at_start = present

        # Cache reuse: a present image under a reuse policy pulls nothing.
        if present and policy != "always":
            return self._image_result(
                resolved_ref,
                requested=image,
                digest=digest,
                cache_present=True,
                cache_hit=True,
                fresh_at_start=True,
                lock_wait_ms=0,
                image_source_ref=image_source_ref,
                action="reuse",
            )

        if policy == "never":
            if image_source_ref is not None:
                detail = (
                    f"deployment image source {image_source_ref!r} is absent on "
                    "the selected backend and pullPolicy=never; provision its "
                    "configured image on that backend or change the "
                    "deployment-owned pull policy"
                )
            else:
                detail = "requested image is absent and pullPolicy=never"
            raise ImageAcquisitionError(
                detail,
                failure_class=ContainerJobFailureClass.IMAGE_NOT_FOUND,
            )

        # A missing image (or an authorized `always` refresh) is acquired once
        # per normalized identity on this backend while concurrent jobs wait and
        # re-inspect. Unrelated images use distinct keys and are not serialized.
        owner_id = f"{os.getpid()}:{request.job_id}:{uuid.uuid4().hex}"
        waited_started = time.monotonic()
        while True:
            lock_wait_ms = int((time.monotonic() - waited_started) * 1000)
            acquired = await self._image_lock.try_acquire(
                key,
                ttl_seconds=self._pull_lease_ttl_seconds,
                owner_id=owner_id,
            )
            if acquired:
                try:
                    # Re-inspect after winning the lease: a concurrent owner may
                    # have completed the pull, and the lease alone is never
                    # treated as proof the image is present.
                    present, resolved_ref, digest = await self._inspect_image(image)
                    if present and policy != "always":
                        return self._image_result(
                            resolved_ref,
                            requested=image,
                            digest=digest,
                            cache_present=present_at_start,
                            cache_hit=True,
                            fresh_at_start=present_at_start,
                            lock_wait_ms=lock_wait_ms,
                            image_source_ref=image_source_ref,
                            action="reuse",
                        )
                    derived = await self._deployment_ghcr_credential(
                        image, declared_source_ref
                    )
                    if derived is None:
                        pull_ms, diagnostics_ref = await self._pull_image(
                            request,
                            image,
                            image_source_ref=declared_source_ref,
                            direct_reference=image_source_ref is None,
                        )
                    else:
                        auth_dir = self._auth_dir(request)
                        try:
                            self._materialize_registry_auth(
                                auth_dir,
                                normalize_image_reference(image).registry,
                                derived,
                            )
                            pull_ms, diagnostics_ref = await self._pull_image(
                                request,
                                image,
                                image_source_ref=declared_source_ref,
                                direct_reference=image_source_ref is None,
                                auth_dir=auth_dir,
                                secrets=(derived.username, derived.secret),
                            )
                        finally:
                            # Ephemeral auth never outlives the pull, and never
                            # reaches the agent or a snapshot.
                            self._remove_auth_dir(auth_dir, best_effort=True)
                    present, resolved_ref, digest = await self._inspect_image(image)
                    if not present:
                        raise ImageAcquisitionError(
                            "image is still absent after a completed pull",
                            failure_class=ContainerJobFailureClass.IMAGE,
                            diagnostics_ref=diagnostics_ref,
                        )
                    return self._image_result(
                        resolved_ref,
                        requested=image,
                        digest=digest,
                        cache_present=present_at_start,
                        cache_hit=False,
                        fresh_at_start=present_at_start,
                        lock_wait_ms=lock_wait_ms,
                        pull_duration_ms=pull_ms,
                        diagnostics_ref=diagnostics_ref,
                        image_source_ref=image_source_ref,
                        action="pull",
                    )
                finally:
                    await self._image_lock.release(key, owner_id)

            # Another worker owns the pull; wait, then re-inspect for reuse.
            await asyncio.sleep(self._pull_lock_poll_seconds)
            present, resolved_ref, digest = await self._inspect_image(image)
            if present and policy != "always":
                return self._image_result(
                    resolved_ref,
                    requested=image,
                    digest=digest,
                    cache_present=False,
                    cache_hit=True,
                    fresh_at_start=False,
                    lock_wait_ms=int((time.monotonic() - waited_started) * 1000),
                    image_source_ref=image_source_ref,
                    action="reuse",
                )
            if time.monotonic() - waited_started > self._pull_lock_max_wait_seconds:
                raise ImageAcquisitionError(
                    "timed out waiting for a concurrent image pull to complete",
                    failure_class=ContainerJobFailureClass.IMAGE_PULL_TIMEOUT,
                )

    def _image_result(
        self,
        resolved_ref: str,
        *,
        requested: str,
        digest: str | None,
        cache_present: bool,
        cache_hit: bool,
        fresh_at_start: bool,
        lock_wait_ms: int,
        pull_duration_ms: int | None = None,
        diagnostics_ref: str | None = None,
        image_source_ref: str | None = None,
        action: str = "none",
    ) -> ContainerJobActivityResult:
        observation = ImageObservation(
            requestedReference=requested,
            sourceKind="registry",
            imageSourceRef=image_source_ref,
            resolvedDigest=digest,
            cachePresent=cache_present,
            cacheHit=cache_hit,
            freshAtStart=fresh_at_start,
            provisionAction=action,
            provisionWaitedOnLock=lock_wait_ms > 0,
            pullLockWaitMs=max(0, lock_wait_ms),
            pullDurationMs=pull_duration_ms,
        )
        return ContainerJobActivityResult(
            resolvedImageRef=resolved_ref,
            imageObservation=observation,
            diagnosticsRef=diagnostics_ref,
        )

    async def _acquire_private_image(
        self,
        request: ContainerJobActivityRequest,
        image: str,
        policy: str,
        credential_ref: str,
    ):
        # Authorization is re-checked on every run before either a cache hit or
        # a pull is accepted: image presence in the shared daemon never bypasses
        # policy. The API-owned decision travels with the request; the worker
        # only enforces and resolves the credential, it does not re-decide.
        authorization = request.registry_authorization
        if authorization is None or not authorization.authorized:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.IMAGE_USE_DENIED,
                "private image use was not authorized for this job",
            )
        normalized = normalize_image_reference(image)
        self._enforce_authorized_scope(normalized, authorization)
        # A local inspect needs no registry authentication.
        inspect_code, stdout, _ = await self._runner(
            ("image", "inspect", "--format", "{{.Id}}", image)
        )
        cache_present = inspect_code == 0
        need_pull = policy == "always" or (not cache_present and policy == "if-missing")
        if policy == "never" and not cache_present:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.IMAGE,
                "private image is absent under the 'never' pull policy",
            )

        if need_pull:
            credential = await self._resolve_credential(credential_ref)
            secrets = (credential.username, credential.secret)
            auth_dir = self._auth_dir(request)
            try:
                self._materialize_registry_auth(
                    auth_dir, normalized.registry, credential
                )
                await self._authorized_pull(image, auth_dir, secrets)
            finally:
                # Remove ephemeral auth immediately after the pull. The terminal
                # ``cleanup`` activity re-removes it deterministically so a crash
                # between here and cleanup cannot leak credentials.
                self._remove_auth_dir(auth_dir, best_effort=True)
            inspect_code, stdout, _ = await self._runner(
                ("image", "inspect", "--format", "{{.Id}}", image)
            )

        if inspect_code:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.IMAGE,
                "private image is unavailable under the selected pull policy",
            )
        resolved = stdout.decode(errors="replace").strip() or image
        return ContainerJobActivityResult(resolvedImageRef=resolved)

    @staticmethod
    def _enforce_authorized_scope(
        normalized, authorization: RegistryAuthorization
    ) -> None:
        if normalized.registry.lower() != authorization.registry.lower():
            raise ContainerJobBackendError(
                ContainerJobFailureClass.REPOSITORY_SCOPE_MISMATCH,
                "resolved registry is outside the authorized scope",
            )
        if normalized.repository != authorization.repository:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.REPOSITORY_SCOPE_MISMATCH,
                "resolved repository is outside the authorized scope",
            )
        if authorization.digest is not None and normalized.digest != authorization.digest:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.REPOSITORY_SCOPE_MISMATCH,
                "resolved digest does not match the authorized digest",
            )

    async def _resolve_credential(self, credential_ref: str) -> RegistryCredential:
        try:
            return await self._resolve_registry_auth(credential_ref)
        except RegistryAuthResolutionError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_UNRESOLVED,
                "registry credential reference could not be resolved",
            ) from exc

    def _auth_dir(self, request: ContainerJobActivityRequest) -> Path:
        suffix = hashlib.sha256(request.ownership_token.encode()).hexdigest()[:20]
        return self._auth_root / f"job-{suffix}"

    def _materialize_registry_auth(
        self, auth_dir: Path, registry: str, credential: RegistryCredential
    ) -> None:
        """Write a per-job Docker config with restrictive ownership and mode."""

        self._remove_auth_dir(auth_dir, best_effort=True)
        auth_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(auth_dir, stat.S_IRWXU)  # 0o700
        auth_key = (
            "https://index.docker.io/v1/" if registry == "docker.io" else registry
        )
        config = {"auths": {auth_key: credential.docker_auth_entry()}}
        config_path = auth_dir / "config.json"
        fd = os.open(
            config_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            stat.S_IRUSR | stat.S_IWUSR,  # 0o600
        )
        try:
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with handle:
            json.dump(config, handle)

    def _remove_auth_dir(self, auth_dir: Path, *, best_effort: bool) -> None:
        if best_effort:
            shutil.rmtree(auth_dir, ignore_errors=True)
            return
        if auth_dir.exists():
            shutil.rmtree(auth_dir)

    async def _authorized_pull(
        self, image: str, auth_dir: Path, secrets: tuple[str, ...]
    ) -> None:
        code, _, stderr = await self._runner(
            ("--config", str(auth_dir), "pull", image)
        )
        if code:
            detail = _redact(stderr.decode(errors="replace").strip()[:1000], secrets)
            raise ContainerJobBackendError(
                ContainerJobFailureClass.REGISTRY_AUTH_FAILED,
                f"authorized registry pull failed: {detail}",
            )

    async def reconcile_container(self, request: ContainerJobActivityRequest):
        async with self._assessment_guard(request, live=False):
            pass
        name = self._name(request)
        ownership = await self._reject_ownership_collision(request, name)
        if ownership is None:
            # Absence must remain absence across the workflow boundary.  A
            # synthetic ref here makes the workflow treat the container as a
            # reconciled prior attempt and skip the authoritative create step.
            return ContainerJobActivityResult(running=False)
        code, stdout, _ = await self._runner(
            ("inspect", "--format", "{{.State.Running}}", name)
        )
        if code:
            return ContainerJobActivityResult()
        # A reconciled container skips the authoritative create step, so its
        # durable launch-attestation reference would otherwise be lost and both
        # the runtime diagnostics and post-cleanup lifecycle artifacts would
        # publish launchAttestationRef=null. Re-attest the live restricted-egress
        # state and republish the attestation evidence so the recovery path can
        # correlate the running workload with its enforced launch policy.
        running = stdout.strip() == b"true"
        try:
            cache_observations = await self._recover_versioned_cache_mounts(request, name) if any(
                c.compatibility_version is not None for c in request.request.spec.caches
            ) else ()
        except ContainerJobBackendError as exc:
            if exc.failure_class != ContainerJobFailureClass.CACHE_UNAVAILABLE:
                raise
            return ContainerJobActivityResult(
                containerRef=name, cacheDenial=(failure_message_from_exception(exc) or str(exc))[:2048],
            )
        if running:
            try:
                await self._check_running_assessment(request)
            except ContainerJobBackendError as exc:
                if exc.failure_class != ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED:
                    raise
                # Return the confirmed owned identity with the denial. Raising
                # here would lose the ref at the Activity boundary and skip its
                # retained logs during terminal publication.
                return ContainerJobActivityResult(
                    containerRef=name,
                    assessmentAuthorityDenial=(failure_message_from_exception(exc) or str(exc))[:2048],
                )
        diagnostics_ref = await self._recover_launch_attestation(
            request,
            name,
            running=running,
        )
        return ContainerJobActivityResult(
            containerRef=name,
            running=running,
            cacheObservations=cache_observations,
            diagnosticsRef=diagnostics_ref,
            # An owned container that exists is stronger evidence than a
            # capability report: the daemon already accepted this job's device
            # request, and a running container already carries it.
            gpuObservation=gpu_observation(
                request.request.spec.resources.gpu,
                backend_supported=True,
                launched=running,
            ),
        )

    async def _service_evidence(self, request, *, workload=False):
        connection = self._settings.authorize_service(request.request.spec)
        if connection is None:
            raise RuntimeError("service connection authority is absent")
        if self._publish is None:
            raise RuntimeError("service access evidence publisher is unavailable")
        evidence = await ensure_service_connection(self._runner, connection)
        if workload:
            evidence["workload"] = await attest_service_workload(
                self._runner, connection, request.container_ref or self._name(request),
                str(request.resolved_image_ref or ""),
            )
        return connection, evidence

    def _scoped_lease(
        self, request: ContainerJobActivityRequest
    ) -> ScopedEgressLease | None:
        policy = self._settings.authorize_egress(request.request)
        if policy is None:
            return None
        return ScopedEgressLease(
            self._runner,
            policy,
            ownership=request.ownership_token,
            job_id=request.job_id,
            workload_ref=request.container_ref or self._name(request),
            native_selection=(
                request.request.spec.workload_profile.native_network
                if request.request.spec.workload_profile
                else None
            ),
            native_connect_timeout_seconds=(
                request.request.spec.workload_profile.service_inventory.connect_timeout_seconds
                if request.request.spec.workload_profile is not None
                and request.request.spec.workload_profile.service_inventory is not None
                else None
            ),
        )

    async def _publish_scoped_egress(
        self, request, evidence, *, suffix="egress-attestation"
    ):
        if self._publish is None:
            raise RuntimeError("scoped egress evidence publisher is unavailable")
        ref = await self._publish(
            request,
            f"{request.job_id}-{suffix}.json",
            serialize_conformance_evidence(
                self._safe_scoped_evidence(evidence), location="egress-attestation"
            ),
        )
        if not ref:
            raise RuntimeError("scoped egress evidence could not be persisted")
        return ref

    async def _retain_scoped_denials(self, request, evidence):
        previous = request.egress_denial_observation
        count = evidence["deniedConnectionCount"]
        if not count or (previous and count <= previous.denied_connection_count):
            return previous
        ref = await self._publish_scoped_egress(
            request,
            {
                **evidence,
                "evidenceKind": "denial_observation",
                "observedAt": datetime.now(timezone.utc).isoformat(),
            },
            suffix="egress-denials",
        )
        return EgressDenialObservation(artifactRef=ref, deniedConnectionCount=count)

    @staticmethod
    def _safe_scoped_evidence(evidence):
        evidence = dict(evidence)
        address = evidence.pop("clientAddress", None)
        evidence.pop("proxyAddress", None)
        if address:
            evidence["attachmentAddressDigest"] = (
                "sha256:" + hashlib.sha256(address.encode()).hexdigest()
            )
        return evidence

    async def _publish_service_evidence(self, request, evidence):
        if self._publish is None:
            raise RuntimeError("service access evidence publisher is unavailable")
        ref = await self._publish(
            request, f"{request.job_id}-service-access.json",
            json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode(),
        )
        if not ref:
            raise RuntimeError("service access evidence could not be persisted")
        return ref

    async def _recover_launch_attestation(
        self,
        request: ContainerJobActivityRequest,
        name: str,
        *,
        running: bool,
    ) -> str | None:
        """Re-attest and republish launch evidence for a reconciled bridge job."""

        scoped = self._scoped_lease(request)
        if scoped is not None:
            evidence = await scoped.attest(
                workload=True, expected_image=request.resolved_image_ref
            )
            return await self._publish_scoped_egress(request, evidence)
        if request.request.spec.network_mode == "service":
            _, evidence = await self._service_evidence(request, workload=True)
            return await self._publish_service_evidence(request, evidence)
        if request.request.spec.network_mode != "bridge" or self._publish is None:
            return None
        egress_attestation = await attest_docker_egress(
            runner=self._runner,
            profile=DEFAULT_EGRESS_PROFILE,
            backend_ref=self._backend_ref,
        )
        workload_evidence = None
        if running:
            workload_evidence = await attest_docker_workload_egress(
                runner=self._runner,
                profile=DEFAULT_EGRESS_PROFILE,
                attestation=egress_attestation,
                attachment_identity=name,
                expected_image_ref=str(request.resolved_image_ref or ""),
                started_at=request.started_at,
                finished_at=request.finished_at,
            )
        return await self._publish_container_job_egress_launch(
            request,
            attestation=egress_attestation,
            attachment_identity=name,
            workload_evidence=workload_evidence,
            reconciliation_result="recovered",
        )

    async def _publish_container_job_egress_launch(
        self,
        request: ContainerJobActivityRequest,
        *,
        attestation,
        attachment_identity: str,
        workload_evidence: dict[str, object] | None,
        reconciliation_result: str,
    ) -> str | None:
        """Publish one immutable launch-authority row through the real adapter."""

        if self._publish is None:
            return None
        if workload_evidence is not None:
            expected_image = str(request.resolved_image_ref or "").strip()
            observed_image = str(
                workload_evidence.get("workloadImageDigest") or ""
            ).strip()
            # The production image-acquisition owner returns an exact daemon
            # image id. Preserve in-flight compatibility for older tag-shaped
            # payloads, but never accept a different id for a current launch.
            if (
                expected_image.startswith("sha256:")
                and observed_image != expected_image
            ):
                raise RuntimeError(
                    "restricted-egress workload image does not match resolved authority"
                )
        evidence = {
            "schemaVersion": 1,
            "kind": "restricted-egress-launch-attestation",
            "conformanceRow": "generic_container_job",
            "evidenceStage": "running" if workload_evidence else "created_unstarted",
            "containerJobContractVersion": request.contract_version,
            "agentProfileRef": "container_job",
            "agentProfileVersion": request.request.contract_version,
            "securityPolicyRef": DEFAULT_EGRESS_PROFILE.security_review_ref,
            "securityPolicyVersion": DEFAULT_EGRESS_PROFILE.version,
            "egressProfileVersion": DEFAULT_EGRESS_PROFILE.version,
            "backendRef": self._backend_ref,
            "runtimeProvenance": "container_job/docker-engine",
            "requestedImageRef": request.request.spec.image,
            "resolvedImageRef": request.resolved_image_ref,
            "imageObservation": (
                request.image_observation.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                )
                if request.image_observation is not None
                else None
            ),
            "attachmentIdentity": attachment_identity,
            "attestation": attestation.model_dump(by_alias=True, mode="json"),
            "deniedConnectionCount": 0,
            "denialDiagnostics": [],
            "cleanupResult": "pending",
            "reconciliationResult": reconciliation_result,
        }
        if workload_evidence is not None:
            evidence.update(workload_evidence)
        return await self._publish(
            request,
            f"{request.job_id}-egress-attestation.json",
            serialize_conformance_evidence(
                evidence, location="egress-attestation"
            ),
        )

    async def _materialized_env(
        self, request: ContainerJobActivityRequest
    ) -> list[str]:
        """Return ``--env`` argv pairs for plain values.

        ``secretRef`` entries are admitted workload credential slots; their
        values reach the container only through the job-owned env file
        :meth:`_deliver_workload_credentials` wrote, never through argv.
        """

        args: list[str] = []
        for item in request.request.spec.environment:
            if item.secret_ref is None:
                args.extend(("--env", f"{item.name}={item.value}"))
        return args

    async def _resolve_workload_secret(self, request, decision) -> str:
        """Resolve one admitted credential as the owner of the launching run.

        That run's scope names the credential. The job's own workflow has no
        recorded owner, so it would otherwise read the operator's secrets.
        """

        if self._resolve_secret is None:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_UNRESOLVED,
                "workload credential resolution is unavailable on this worker",
            )
        try:
            with acting_for_run(request.request.source.workflow_id):
                return await self._resolve_secret(
                    decision.credential_ref, decision.credential_revision
                )
        except Exception as exc:  # noqa: BLE001 - resolver text may echo refs
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_UNRESOLVED,
                f"workload credential {decision.slot} is missing, revoked or "
                "no longer at its admitted revision",
            ) from exc

    def _workload_decisions(self, request, now: datetime):
        try:
            return launch_authorizations(
                request, self._settings.workload_profiles, now=now
            )
        except TimeoutError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_EXPIRED, str(exc)
            ) from exc
        except (PermissionError, ValueError) as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.AUTHORIZATION, str(exc)
            ) from exc

    async def _issue_session(self, request, storage, lease, slot, decision, now):
        """Issue one read-only session, recording issuance before it happens.

        A record still marked ``issuing`` means an earlier attempt's outcome
        is unknown. That session is bounded by its own duration and holds only
        read-only policies, so it is counted and left to expire; the stored
        source key is never rotated or deleted.
        """

        try:
            seconds = session_seconds(
                decision,
                now=now,
                budget_end=datetime.fromisoformat(lease["budgetEndsAt"]),
            )
        except TimeoutError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_EXPIRED, str(exc)
            ) from exc
        source_value = await self._resolve_workload_secret(request, decision)
        try:
            source = parse_aws_source(source_value)
        except ValueError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_UNRESOLVED, str(exc)
            ) from exc
        record = lease["sessions"].setdefault(
            slot.name, {"renewals": -1, "uncertainIssuances": 0}
        )
        if record.get("state") == "issuing":
            record["uncertainIssuances"] += 1
        record.update(state="issuing", account=decision.account)
        await asyncio.to_thread(
            attachments.write_workload_lease,
            storage,
            lease,
            ownership_token=request.ownership_token,
        )
        try:
            session = await self._cloud_sessions.issue(
                source=source,
                role_arn=decision.role_arn,
                session_name="moonmind-"
                + hashlib.sha256(request.job_id.encode()).hexdigest()[:20],
                duration_seconds=seconds,
                policy_arns=READ_ONLY_POLICY_ARNS,
            )
        except CredentialIssueError as exc:
            record.update(
                state="issuing" if exc.uncertain else "failed", failureCode=exc.code
            )
            await asyncio.to_thread(
                attachments.write_workload_lease,
                storage,
                lease,
                ownership_token=request.ownership_token,
            )
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_ISSUANCE_FAILED,
                f"cloud session issuance for {slot.name} failed: {exc.code}",
            ) from None
        record.pop("failureCode", None)
        record.update(
            state="issued",
            expiresAt=session.expiration.isoformat(),
            renewals=record["renewals"] + 1,
        )
        return session

    async def _deliver_workload_credentials(
        self, request: ContainerJobActivityRequest
    ) -> list[str]:
        """Deliver admitted workload credentials; return mount and env args.

        Runs on every create, including retries and restarts, so each launch
        receives freshly resolved values under a fresh authority check. The
        job budget is fixed at first delivery and never extended by a retry.
        """

        now = datetime.now(timezone.utc)
        pairs = self._workload_decisions(request, now)
        if not pairs:
            return []
        storage = self._attachment_storage(request)
        lease = await asyncio.to_thread(attachments.load_workload_lease, storage)
        if lease is None:
            budget_end = now + timedelta(seconds=request.request.spec.timeout_seconds)
            lease = {"budgetEndsAt": budget_end.isoformat(), "sessions": {}}
        files: dict[str, bytes] = {}
        environment: dict[str, str] = {}
        args: list[str] = []
        for slot, decision in pairs:
            if slot.issuer == "aws-sts":
                session = await self._issue_session(
                    request, storage, lease, slot, decision, now
                )
                files[slot.name] = session.credentials_file()
                credentials_file = f"{WORKLOAD_CREDENTIALS_TARGET}/{slot.name}"
                args.extend(
                    (
                        "--env",
                        f"AWS_SHARED_CREDENTIALS_FILE={credentials_file}",
                        "--env",
                        "AWS_CONFIG_FILE=/dev/null",
                        "--env",
                        "AWS_EC2_METADATA_DISABLED=true",
                    )
                )
            elif slot.delivery == "env":
                environment[slot.environment_name] = (
                    await self._resolve_workload_secret(request, decision)
                )
            else:
                files[slot.name] = (
                    await self._resolve_workload_secret(request, decision)
                ).encode()
        try:
            await asyncio.to_thread(
                attachments.write_workload_lease,
                storage,
                lease,
                ownership_token=request.ownership_token,
            )
            env_file = await asyncio.to_thread(
                attachments.deliver_workload_credentials,
                storage,
                ownership_token=request.ownership_token,
                files=files,
                environment=environment,
            )
        except (attachments.AttachmentStorageError, OSError) as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE,
                "workload credentials could not be delivered",
            ) from exc
        if files:
            args.extend(
                (
                    "--mount",
                    self._attachment_mount(
                        storage,
                        "workload-credentials/files",
                        WORKLOAD_CREDENTIALS_TARGET,
                        read_only=True,
                    ),
                )
            )
        if env_file is not None:
            args.extend(("--env-file", str(env_file)))
        return args

    async def _recheck_host_credentials(
        self, request: ContainerJobActivityRequest
    ) -> None:
        """Fail a running host evaluation closed once its credential lapses.

        Each observation rechecks the grant's expiry and resolves the secret
        at its admitted revision, so expiry, revocation and rotation stop the
        job with the existing credential failure classes. The value is not kept.
        """

        selection = request.request.spec.workload_profile
        if selection is None or selection.endpoint_assessment is None:
            return
        try:
            for _, decision in self._workload_decisions(
                request, datetime.now(timezone.utc)
            ):
                await self._resolve_workload_secret(request, decision)
        except ContainerJobBackendError:
            await self.stop_container(request)
            raise

    async def _renew_workload_sessions(
        self, request: ContainerJobActivityRequest
    ) -> None:
        """Renew issued sessions near expiry, within the grant and job budget."""

        storage = self._attachment_storage(request)
        if storage is None or request.request.spec.workload_profile is None:
            return
        lease = await asyncio.to_thread(attachments.load_workload_lease, storage)
        if not lease or not lease.get("sessions"):
            return
        now = datetime.now(timezone.utc)
        budget_end = datetime.fromisoformat(lease["budgetEndsAt"])
        if now >= budget_end:
            return

        def expires(record) -> datetime | None:
            if record.get("state") != "issued":
                return None
            return datetime.fromisoformat(record["expiresAt"])

        # A session lasting through the job budget never needs renewal.
        due = {
            name
            for name, record in lease["sessions"].items()
            if (expiry := expires(record)) is None
            or (
                expiry < budget_end
                and expiry - now < timedelta(seconds=_SESSION_RENEWAL_MARGIN_SECONDS)
            )
        }
        if not due:
            return
        for slot, decision in self._workload_decisions(request, now):
            if slot.name not in due:
                continue
            try:
                session = await self._issue_session(
                    request, storage, lease, slot, decision, now
                )
            except ContainerJobBackendError as exc:
                current = expires(lease["sessions"][slot.name])
                if (
                    exc.failure_class is ContainerJobFailureClass.CREDENTIAL_EXPIRED
                    and current is not None
                    and current > now
                ):
                    # The grant is too close to its end for another session;
                    # the current one serves the job until it expires.
                    continue
                raise
            try:
                await asyncio.to_thread(
                    attachments.replace_workload_credential_file,
                    storage,
                    ownership_token=request.ownership_token,
                    name=slot.name,
                    body=session.credentials_file(),
                )
            except (attachments.AttachmentStorageError, OSError) as exc:
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.CREDENTIAL_ISSUANCE_FAILED,
                    "renewed cloud session could not be delivered",
                ) from exc
            await asyncio.to_thread(
                attachments.write_workload_lease,
                storage,
                lease,
                ownership_token=request.ownership_token,
            )

    async def _delivered_values(
        self, request: ContainerJobActivityRequest
    ) -> list[str]:
        storage = self._attachment_storage(request)
        if storage is None:
            return []
        try:
            return await asyncio.to_thread(
                attachments.delivered_workload_values, storage
            )
        except OSError:
            return []

    @asynccontextmanager
    async def _assessment_guard(self, request, *, live=True):
        if self._assessment_authority is None:
            # Standalone adapters have no API storage. The production worker
            # always injects the durable authority owner.
            yield None
        else:
            async with self._assessment_authority(request, live) as deadline:
                if (
                    live
                    and deadline is not None
                    and deadline <= datetime.now(UTC)
                ):
                    raise ContainerJobBackendError(
                        ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED,
                        "assessment job exhausted its original deadline",
                    )
                yield deadline

    async def _assessment_launch_command(self, request, args):
        async with self._assessment_guard(request) as deadline:
            if deadline is None:
                return await self._runner(args)
            # Do not hold revocation/cancellation locks behind an unbounded
            # daemon request. A timed-out start is uncertain, never replayed as
            # new work; the existing workflow stop/evidence path reconciles it.
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED,
                    "assessment job exhausted its original deadline",
                )
            try:
                return await asyncio.wait_for(
                    self._runner(args), timeout=min(30, remaining)
                )
            except TimeoutError as exc:
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED,
                    "assessment launch outcome is uncertain after its bounded deadline",
                ) from exc

    async def _check_running_assessment(self, request):
        try:
            async with self._assessment_guard(request):
                pass
        except ContainerJobBackendError as exc:
            if (
                exc.failure_class
                == ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED
            ):
                try:
                    await self.stop_container(request)
                except Exception as stop_exc:
                    raise ContainerJobBackendError(
                        ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED,
                        "assessment authority ended and owned workload shutdown is unconfirmed",
                    ) from stop_exc
            raise

    async def create_container(self, request: ContainerJobActivityRequest):
        if not any(c.compatibility_version is not None for c in request.request.spec.caches):
            return await self._create_container(request)
        lock = FilesystemCapacityAdmissionLock(self._workspace_root / ".versioned-cache-idle")
        lease = await lock.acquire("admission", wait_seconds=30, poll_seconds=0.1)
        try:
            return await self._create_container(request)
        finally:
            await lock.release(lease)

    async def _create_container(self, request: ContainerJobActivityRequest):
        async with self._assessment_guard(request) as assessment_deadline:
            pass
        spec = request.request.spec
        if not request.resolved_image_ref or (
            not request.resolved_workspace_ref and spec.workspace_ref is not None
        ):
            raise RuntimeError("resolved workspace and image are required")
        if login_mode_enabled() and spec.workspace_ref is not None:
            authorized = await self.resolve_workspace(request)
            if not (
                authorized.resolved_workspace_ref == request.resolved_workspace_ref
                and authorized.resolved_workspace_volume_name == request.resolved_workspace_volume_name
                and authorized.resolved_workspace_volume_subpath == request.resolved_workspace_volume_subpath
            ):
                raise RuntimeError("resolved workspace no longer matches its owner authority")
        validate_scanner_job(spec)
        try:
            # Retries and restarts reach this point too: a profile job runs
            # only while its persisted content equals the current profile.
            validate_profile_launch(spec, self._settings.workload_profiles)
        except ValueError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.LAUNCH, str(exc)
            ) from exc
        try:
            self._enforce_resource_ceilings(request)
            resources = spec.resources
        except ContainerJobBackendError as exc:
            # An already-admitted, unstarted legacy job (shared-pool CPU or
            # adaptive memory range) executes through its deterministic
            # fixed-resource successor (MoonLadderStudios/MoonMind#4456). The
            # workflow only reaches create when reconcile found no existing
            # container, so no running or uncertain consumer is replaced; the
            # persisted original request is never rewritten. A successor the
            # deployment ceiling cannot admit still fails closed below.
            if (
                exc.failure_class
                is not ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED
                or not is_historical_shared_or_adaptive(spec.resources)
            ):
                raise
            successor = legacy_fixed_successor_resources(spec.resources)
            if successor is None:
                raise
            self._enforce_resource_ceilings(request, resources=successor)
            resources = successor
        # Explicit per-container CPU ceiling as an ordinary Docker quota.
        # There is no pool to subtract from and no fallback to select.
        cpu_limit = int(resources.cpu_millis)
        # Report the selected daemon's support for a caller-requested GPU
        # resource before anything is created, so an unsupported request never
        # reaches the caller's workload.
        resolved_gpu = (
            await self._report_gpu_support(resources.gpu)
            if resources.gpu is not None
            else None
        )
        name = self._name(request)
        if spec.network_mode not in {"none", "bridge", "service"}:
            raise RuntimeError("container network mode is unsupported")
        # Prove network-layer egress enforcement before probing container state
        # or reserving a name; an unattested launch must fail closed first.
        egress_attestation = None
        network_mode = spec.network_mode
        scoped = self._scoped_lease(request)
        scoped_evidence = None
        service_connection = service_evidence = None
        if spec.network_mode == "service":
            service_connection, service_evidence = await self._service_evidence(request)
            network_mode = service_connection.network_ref
        if scoped is not None:
            if self._publish is None:
                raise RuntimeError("scoped egress evidence publisher is unavailable")
            scoped_evidence = await scoped.prepare(
                timeout_seconds=spec.timeout_seconds,
                deadline=assessment_deadline,
                previously_admitted=bool(request.egress_attestation_ref),
            )
            network_mode = scoped.network_ref
        elif spec.network_mode == "bridge":
            egress_attestation = await attest_docker_egress(
                runner=self._runner,
                profile=DEFAULT_EGRESS_PROFILE,
                backend_ref=self._backend_ref,
            )
            network_mode = egress_attestation.network_ref
        if await self._reject_ownership_collision(request, name) is not None:
            await self._discard_unstarted_launch(name)
        workspace_mount = None
        if spec.workspace_ref is not None:
            volume_name = request.resolved_workspace_volume_name
            volume_subpath = request.resolved_workspace_volume_subpath
            if (
                not volume_name
                and not volume_subpath
                and self._workspace_volume_name is not None
            ):
                # Already-running workflows may carry the pre-volume Activity shape.
                # Reconstruct only deployment-owned metadata at the trusted launch
                # boundary so those histories use the same daemon-visible mount.
                workspace = Path(request.resolved_workspace_ref).resolve()
                if not workspace.is_relative_to(self._workspace_root):
                    raise RuntimeError("resolved workspace escapes its authority")
                derived_subpath = workspace.relative_to(self._workspace_root).as_posix()
                if (
                    not derived_subpath
                    or derived_subpath == "."
                    or "," in derived_subpath
                ):
                    raise RuntimeError(
                        "resolved workspace has an invalid volume subpath"
                    )
                volume_name = self._workspace_volume_name
                volume_subpath = derived_subpath
            if bool(volume_name) != bool(volume_subpath):
                raise RuntimeError("resolved workspace volume metadata is incomplete")
            if volume_name and volume_subpath:
                if volume_name != self._workspace_volume_name:
                    raise RuntimeError(
                        "resolved workspace volume is not deployment-authorized"
                    )
                workspace = Path(request.resolved_workspace_ref).resolve()
                if not workspace.is_relative_to(self._workspace_root):
                    raise RuntimeError("resolved workspace escapes its authority")
                expected_subpath = workspace.relative_to(
                    self._workspace_root
                ).as_posix()
                if volume_subpath != expected_subpath:
                    raise RuntimeError(
                        "resolved workspace volume subpath does not match workspace"
                    )
                workspace_mount = (
                    f"type=volume,src={volume_name},dst=/workspace,"
                    f"volume-subpath={volume_subpath}"
                )
            else:
                # Preserve the pre-volume activity shape for already-started runs.
                workspace_mount = (
                    f"type=bind,src={request.resolved_workspace_ref},dst=/workspace"
                )
            if spec.workspace_read_only:
                workspace_mount += ",readonly"
        # An attachment job never sees the live workspace: its inputs are
        # captured read-only copies and it writes only to job-owned storage.
        mounts = (
            await self._prepare_attachments(request)
            if spec.input_attachments is not None
            else [workspace_mount]
        )
        mounts.extend(await self._deliver_target_credential(request))
        mounts.extend(await self._prepare_web_assessment(request))
        await self._prepare_cloud_assessment(request)
        await self._prepare_network_config_assessment(request)
        credential_args = await self._deliver_workload_credentials(request)
        args = [
            "create",
            "--name",
            name,
            "--label",
            f"{LABEL_CONTAINER_JOB}={request.job_id}",
            "--label",
            f"{LABEL_OWNERSHIP}={request.ownership_token}",
            "--label",
            f"{LABEL_CORRELATION}={self._correlation_label(request)}",
            "--label",
            f"{LABEL_EXPIRES_AT}={self._expiry_label(request)}",
            "--label",
            f"{LABEL_OBJECT_KIND}=container",
            "--label",
            f"{LABEL_BACKEND_REF}={self._backend_ref}",
            "--label",
            f"{LABEL_OWNERSHIP_SCHEMA}={OWNERSHIP_SCHEMA_VERSION}",
            "--network",
            network_mode,
            *structured_container_security_args(),
            "--memory",
            f"{min(resources.memory_mib, self._settings.max_memory_mib)}m",
            "--shm-size",
            # The caller owns this resource once the deployment ceiling has
            # admitted it; the deployment default only applies when the request
            # omits it.
            resources.shm_size or f"{self._settings.shm_size_mib}m",
            "--pids-limit",
            str(resources.pids),
            "--workdir",
            spec.workdir,
        ]
        for mount in mounts:
            args.extend(("--mount", mount))
        args.extend(("--cpus", str(cpu_limit / 1000)))
        if spec.repository_scan is not None and spec.input_attachments is not None:
            # The scanner writes only to its job-owned /outputs and /tmp; its
            # image root stays read-only. Opengrep's one-file release executes
            # an extracted child from that /tmp, so scratch must stay exec.
            args.append("--read-only")
        if spec.repository_scan is not None and spec.input_attachments is None:
            output = self._scanner_output_directory(request)
            if volume_name and volume_subpath:
                output_mount = (
                    f"type=volume,src={volume_name},dst=/scan-output,"
                    f"volume-subpath={volume_subpath}/{spec.repository_scan.output_directory}"
                )
            else:
                output_mount = f"type=bind,src={output},dst=/scan-output"
            args.extend(("--mount", output_mount))
        if resources.gpu is not None:
            # The caller owns the device request; the backend only realizes it as
            # the vendor's Docker device request after the deployment ceiling has
            # already admitted the count.
            args.extend(gpu_device_request_args(resources.gpu))
        resolved_cache_refs: list[str] = []
        versioned_caches = []
        for requested_cache in spec.caches:
            try:
                cache = self._settings.cache_source(requested_cache.cache_ref)
            except Exception as exc:
                raise RuntimeError(
                    f"container cache source {requested_cache.cache_ref!r} is not "
                    "deployment-authorized"
                ) from exc
            if requested_cache.target != cache.target:
                raise RuntimeError(
                    f"container cache source {cache.cache_ref!r} requires target "
                    f"{cache.target!r}"
                )
            if requested_cache.read_only != cache.read_only:
                access = "read-only" if cache.read_only else "read-write"
                raise RuntimeError(
                    f"container cache source {cache.cache_ref!r} requires "
                    f"{access} access"
                )
            if requested_cache.compatibility_version != cache.compatibility_version:
                raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                                               "required cache compatibility does not match deployment declaration")
            if cache.compatibility_version is not None:
                if not cache.read_only and cache.init_image is None:
                    code, raw_user, _ = await self._runner((
                        "image", "inspect", "--format", "{{.Config.User}}", request.resolved_image_ref,
                    ))
                    # A rootless image needs deployment-declared ownership;
                    # never silently launch with a root-owned 0755 cache.
                    if code or raw_user.decode(errors="replace").strip().split(":", 1)[0] not in {"", "0", "root"}:
                        raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE,
                            "non-root versioned writable cache requires declared ownerUid/ownerGid and initImage")
                cache_volume, observation = await self._versioned_cache_volume(cache, request, provision=True)
                versioned_caches.append((cache_volume, observation))
            else:
                cache_volume = await self._ensure_cache_volume(cache, request=request)
            mount = (
                f"type=volume,src={cache_volume},dst={cache.target}"
            )
            if cache.compatibility_version is not None:
                mount += ",volume-nocopy"
            if cache.read_only:
                mount += ",readonly"
            args.extend(("--mount", mount))
            resolved_cache_refs.append(cache.cache_ref)
        args.extend(await self._materialized_env(request))
        args.extend(credential_args)
        scoped_host = None
        if scoped is not None:
            scoped_host = f"{scoped.gateway_ref}:{scoped_evidence['proxyAddress']}"
            args.extend((
                "--ip", scoped_evidence["clientAddress"], "--dns", "127.0.0.1",
                "--add-host", scoped_host,
                "--label", f"moonmind.egress.scope={scoped.policy.digest}",
                "--label", f"moonmind.egress.gateway-id={scoped_evidence['gatewayIdentity']}",
                "--label", f"moonmind.egress.snapshot-digest={scoped_evidence['snapshotDigest']}",
            ))
            for item in scoped.proxy_env():
                args.extend(("--env", item))
            if spec.workload_profile is not None and (
                spec.workload_profile.service_inventory is not None
                or spec.workload_profile.endpoint_assessment is not None
            ):
                # Keep the original lease expiry across retries, never a fresh
                # duration; a live host evaluation reserves cleanup time before it.
                args.extend((
                    "--env", f"MOONMIND_EGRESS_DEADLINE={scoped_evidence['expiresAt']}"
                ))
        if service_connection is not None:
            args.extend((
                "--dns", "127.0.0.1",
                "--add-host", f"{service_connection.server_name}:{service_connection.relay.listen_host}",
                "--label", f"{SERVICE_LABEL}={service_connection.service_ref}",
                "--label", f"{SERVICE_DIGEST_LABEL}={service_connection.digest}",
                "--env", f"MOONMIND_SERVICE_HOST={service_connection.server_name}",
                "--env", f"MOONMIND_SERVICE_PORT={service_connection.relay.listen_port}",
            ))
        if egress_attestation is not None:
            args.extend(
                (
                    "--label",
                    f"moonmind.egress.profile={egress_attestation.profile_ref}",
                    "--label",
                    "moonmind.egress.profile_digest="
                    f"{egress_attestation.profile_digest}",
                    "--label",
                    "moonmind.egress.applied_rule_digest="
                    f"{egress_attestation.applied_rule_digest}",
                )
            )
            for proxy_env in restricted_proxy_env():
                args.extend(("--env", proxy_env))
        if spec.entrypoint:
            args.extend(("--entrypoint", spec.entrypoint[0]))
        self._reject_forbidden_launch_args(
            args, expected_network=network_mode,
            expected_service_host=(f"{service_connection.server_name}:{service_connection.relay.listen_host}" if service_connection else scoped_host),
            expected_scoped_ip=(scoped_evidence["clientAddress"] if scoped_evidence else None),
        )
        args.append(request.resolved_image_ref)
        args.extend(spec.entrypoint[1:])
        args.extend(spec.command)
        code, _, create_stderr = await self._assessment_launch_command(request, args)
        if code:
            # A refused device request is reported with its stable generic class
            # before the ordinary launch failure, so a caller can tell an
            # unavailable GPU resource from an unusable workspace.
            self._reject_gpu_launch_refusal(
                resources.gpu, stderr=create_stderr, exit_code=code
            )
            # Docker mount errors echo the trusted host source. Keep it out of
            # workflow history and caller-visible terminal diagnostics.
            raise RuntimeError("docker create failed for the resolved workspace")
        try:
            cache_observations = await self._verify_versioned_cache_mounts(name, versioned_caches)
        except ContainerJobBackendError:
            await self._runner(("rm", "--force", name))
            raise
        egress_evidence_ref = None
        if scoped_evidence is not None:
            try:
                egress_evidence_ref = await self._publish_scoped_egress(request, scoped_evidence)
            except Exception:
                await self.remove_container(request)
                raise
        if service_evidence is not None:
            try:
                egress_evidence_ref = await self._publish_service_evidence(request, service_evidence)
            except Exception:
                await self._runner(("rm", "--force", name))
                raise
        if egress_attestation is not None and self._publish is not None:
            try:
                egress_evidence_ref = await self._publish_container_job_egress_launch(
                    request,
                    attestation=egress_attestation,
                    attachment_identity=name,
                    workload_evidence=None,
                    reconciliation_result="not_required",
                )
            except Exception as exc:
                # Evidence is part of readiness at this authority boundary. A
                # container that cannot publish it must never be started.
                await self._runner(("rm", "--force", name))
                raise RuntimeError(
                    "restricted-egress launch evidence could not be persisted"
                ) from exc
        return ContainerJobActivityResult(
            containerRef=name,
            diagnosticsRef=egress_evidence_ref,
            resolvedResources=resources.model_copy(update={
                "cpu_millis": cpu_limit,
                "memory_mib": min(resources.memory_mib, self._settings.max_memory_mib),
            }),
            resolvedCacheRefs=tuple(resolved_cache_refs),
            cacheObservations=cache_observations,
            gpuObservation=resolved_gpu,
        )

    def _attachment_storage(
        self, request: ContainerJobActivityRequest
    ) -> attachments.JobAttachmentStorage | None:
        if request.request.spec.input_attachments is None:
            return None
        return attachments.storage_for(self._workspace_root, request.job_id)

    def _attachment_mount(
        self,
        storage: attachments.JobAttachmentStorage,
        child: str,
        target: str,
        *,
        read_only: bool,
    ) -> str:
        if self._workspace_volume_name is not None:
            mount = (
                f"type=volume,src={self._workspace_volume_name},dst={target},"
                f"volume-subpath={storage.relative}/{child}"
            )
        else:
            mount = f"type=bind,src={storage.root / child},dst={target}"
        return mount + ",readonly" if read_only else mount

    async def _prepare_attachments(
        self, request: ContainerJobActivityRequest
    ) -> list[str]:
        """Capture inputs once into job-owned storage and return its mounts."""

        storage = self._attachment_storage(request)
        # Source-free jobs have no workspace and capture no workspace paths.
        workspace = (
            Path(request.resolved_workspace_ref).resolve()
            if request.resolved_workspace_ref
            else None
        )
        admitted = {item.name: item for item in request.request.spec.input_attachments}

        async def capture(name: str, destination: Path) -> dict:
            item = admitted[name]
            if item.workspace_path is not None:
                return await asyncio.to_thread(
                    attachments.capture_directory,
                    workspace,
                    item.workspace_path,
                    destination,
                    include_git=item.include_git,
                    max_files=item.max_files,
                    max_bytes=item.max_bytes,
                )
            if self._read_artifact is None:
                raise attachments.AttachmentStorageError(
                    "artifact inputs are unavailable on this worker"
                )
            try:
                payload = await self._read_artifact(request, item.artifact_ref)
            except Exception as exc:
                # Retention or authority may have changed since admission.
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.AUTHORIZATION,
                    "input attachment artifact is not readable by the job owner",
                ) from exc
            if len(payload) > item.max_bytes:
                if request.request.spec.network_config_assessment is None:
                    raise attachments.AttachmentStorageError(
                        "input attachment exceeds its admitted bound"
                    )
                # Each export is analyzed on its own, so an oversized one is
                # that file's input_too_large gap, never the whole batch's
                # failure. None of its bytes are captured.
                captured = await asyncio.to_thread(
                    attachments.capture_omitted, destination, "input_too_large"
                )
                return {**captured, "artifactRef": item.artifact_ref}
            captured = await asyncio.to_thread(
                attachments.capture_bytes,
                payload,
                destination,
                item.file_name or "content",
            )
            return {**captured, "artifactRef": item.artifact_ref}

        try:
            await attachments.prepare(
                storage,
                ownership_token=request.ownership_token,
                names=list(admitted),
                capture=capture,
            )
        except attachments.AttachmentStorageError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE, str(exc)
            ) from exc
        except OSError as exc:
            # Filesystem errors carry host paths; keep them out of history.
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE,
                "input attachments could not be captured",
            ) from exc
        return [
            *(
                self._attachment_mount(
                    storage,
                    f"inputs/{name}",
                    f"{INPUT_ATTACHMENTS_TARGET}/{name}",
                    read_only=True,
                )
                for name in admitted
            ),
            self._attachment_mount(
                storage, "outputs", OUTPUT_ATTACHMENT_TARGET, read_only=False
            ),
            self._attachment_mount(
                storage, "scratch", SCRATCH_ATTACHMENT_TARGET, read_only=False
            ),
        ]

    async def _deliver_target_credential(
        self, request: ContainerJobActivityRequest
    ) -> list[str]:
        """Mount the authorized target-registry credential as a Docker config.

        The API-owned decision travels with the request; the worker enforces
        it, resolves the value, and writes it only to job-owned storage. The
        value never enters argv, environment, the request or evidence. The
        scanner image's own pull authority is a separate deployment source.
        """

        assessment = request.request.spec.image_assessment
        if assessment is None or assessment.target_credential_ref is None:
            return []
        authorization = request.target_authorization
        if (
            authorization is None
            or not authorization.authorized
            or authorization.credential_ref != assessment.target_credential_ref
        ):
            raise ContainerJobBackendError(
                ContainerJobFailureClass.IMAGE_USE_DENIED,
                "target registry credential was not authorized for this job",
            )
        normalized = normalize_image_reference(assessment.image_reference)
        self._enforce_authorized_scope(normalized, authorization)
        credential = await self._resolve_credential(assessment.target_credential_ref)
        registry = (
            "https://index.docker.io/v1/"
            if normalized.registry == "docker.io"
            else normalized.registry
        )
        body = json.dumps(
            {"auths": {registry: credential.docker_auth_entry()}}
        ).encode()
        storage = self._attachment_storage(request)
        try:
            await asyncio.to_thread(
                attachments.deliver_credential,
                storage,
                body,
                ownership_token=request.ownership_token,
            )
        except (attachments.AttachmentStorageError, OSError) as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE,
                "target registry credential could not be delivered",
            ) from exc
        return [
            self._attachment_mount(
                storage, "credentials", TARGET_AUTH_TARGET, read_only=True
            )
        ]

    async def _prepare_web_assessment(
        self, request: ContainerJobActivityRequest
    ) -> list[str]:
        """Check the definition, write the plan and deliver the identity secret.

        Runs on every create. The plan is rendered from the admitted
        assessment alone; the secret is a read-only file outside the plan,
        argv and environment, and is removed once the container exits.
        """

        web = request.request.spec.web_assessment
        if web is None:
            return []
        storage = self._attachment_storage(request)
        if web.api_definition is not None:
            captured = storage.inputs / API_INPUT / API_FILES[web.api_definition.format]
            try:
                body = await asyncio.to_thread(captured.read_bytes)
                check_api_definition(web, body)
            except (OSError, WebEvidenceError) as exc:
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.AUTHORIZATION,
                    "API definition is unreadable or outside the admitted scope",
                ) from exc
        try:
            await asyncio.to_thread(
                attachments.write_plan,
                storage.outputs / web.output_directory,
                render_web_assessment_plan(web),
            )
        except OSError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE,
                "web assessment plan could not be written",
            ) from exc
        try:
            decision = web_identity_authorization(
                request, now=datetime.now(timezone.utc)
            )
        except TimeoutError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.CREDENTIAL_EXPIRED, str(exc)
            ) from exc
        except PermissionError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.AUTHORIZATION, str(exc)
            ) from exc
        if decision is None:
            return []
        secret = await self._resolve_workload_secret(request, decision)
        try:
            await asyncio.to_thread(
                attachments.deliver_credential,
                storage,
                secret.encode(),
                ownership_token=request.ownership_token,
                file_name="secret",
            )
        except (attachments.AttachmentStorageError, OSError) as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE,
                "web identity credential could not be delivered",
            ) from exc
        return [
            self._attachment_mount(
                storage, "credentials", WEB_CREDENTIAL_TARGET, read_only=True
            )
        ]

    def _network_exports(self, request: ContainerJobActivityRequest) -> dict:
        """Captured export bytes by file name; an oversize capture is absent."""
        settings = request.request.spec.network_config_assessment
        storage = self._attachment_storage(request)
        exports = {}
        for index, export in enumerate(settings.exports):
            path = storage.inputs / network_input_name(index) / "export"
            if path.is_symlink() or not path.is_file():
                exports[export.file_name] = None
                continue
            with path.open("rb") as source:
                exports[export.file_name] = source.read(settings.max_input_bytes + 1)
        return exports

    async def _prepare_network_config_assessment(
        self, request: ContainerJobActivityRequest
    ) -> None:
        """Write the sanitized snapshot the analyzer reads, on every create.

        Secret values are replaced before the analyzer starts, so its answers,
        logs and reports never see them. The raw exports stay captured inputs
        that nothing parses or publishes.
        """

        settings = request.request.spec.network_config_assessment
        if settings is None:
            return
        storage = self._attachment_storage(request)
        try:
            raw = await asyncio.to_thread(self._network_exports, request)
            prepared = prepare_network_exports(settings, raw)
            files = network_snapshot_files(settings, prepared)
            root = storage.outputs / settings.output_directory
            await asyncio.to_thread(
                attachments.write_job_files,
                root,
                {
                    path.removeprefix(f"{settings.output_directory}/"): body
                    for path, body in files.items()
                },
            )
        except (OSError, attachments.AttachmentStorageError) as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE,
                "network configuration snapshot could not be written",
            ) from exc

    async def _prepare_cloud_assessment(
        self, request: ContainerJobActivityRequest
    ) -> None:
        """Prowler opens its log file before creating its output directory."""

        cloud = request.request.spec.cloud_assessment
        if cloud is None:
            return
        storage = self._attachment_storage(request)
        try:
            await asyncio.to_thread(
                attachments.prepare_output_directory,
                storage.outputs / cloud.output_directory,
            )
        except OSError as exc:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.WORKSPACE,
                "cloud assessment output directory could not be prepared",
            ) from exc

    def _output_root(self, request: ContainerJobActivityRequest) -> Path:
        storage = self._attachment_storage(request)
        if storage is not None:
            return storage.outputs
        return Path(request.resolved_workspace_ref or "").resolve()

    async def _publish_artifact(
        self, request: ContainerJobActivityRequest, name: str, payload: bytes
    ) -> str:
        """Publish terminal evidence; attachment jobs reuse confirmed bytes."""

        storage = self._attachment_storage(request)
        if storage is None:
            return await self._publish(request, name, payload)
        return await attachments.publish_once(
            storage,
            name,
            payload,
            lambda: self._publish(request, name, payload),
            ownership_token=request.ownership_token,
        )

    async def start_container(self, request: ContainerJobActivityRequest):
        async with self._assessment_guard(request, live=False):
            pass
        container_name = request.container_ref or self._name(request)
        requested_gpu = request.request.spec.resources.gpu
        started_at = datetime.now(timezone.utc)
        scoped = self._scoped_lease(request)
        if scoped is not None:
            try:
                await scoped.attest(workload=True, expected_image=request.resolved_image_ref)
            except Exception:
                await self.stop_container(request)
                raise
        if request.request.spec.network_mode == "service":
            # Revalidate after capacity waits/restarts, before any command runs.
            await self._service_evidence(request, workload=True)
        capacity_lease = await self._acquire_capacity_lock()
        try:
            states = await self._container_states()
            if request.resolved_resources is None:
                request.resolved_resources = request.request.spec.resources.model_copy()
            finished_before_start = states.get(container_name) in DOCKER_FINISHED_STATES
            finished = finished_before_start
            # Reconcile an uncertain start without repeating a completed command.
            # Its retained network/image authority can still be published below.
            if not finished:
                async with self._assessment_guard(request):
                    pass
                # Fixed count-only admission under the cross-worker lock. Waiting
                # work returns to the durable capacity-wait state; the workflow
                # retries under the existing overall job timeout and cancellation.
                try:
                    await self._admit_job_slot(
                        request, container_name=container_name, states=states
                    )
                except _CapacityWait as exc:
                    return ContainerJobActivityResult(capacityWait=str(exc)[:2048])
                if any(c.compatibility_version is not None for c in request.request.spec.caches):
                    await self._recover_versioned_cache_mounts(request, container_name)
                code, _, start_stderr = await self._assessment_launch_command(
                    request, ("start", container_name)
                )
                if code:
                    # The daemon resolves a device request when the container
                    # starts, so this is where an unavailable GPU runtime or device
                    # is refused. Classify it before the ordinary launch failure.
                    self._reject_gpu_launch_refusal(
                        requested_gpu, stderr=start_stderr, exit_code=code
                    )
                    detail = start_stderr.decode(errors="replace").strip()[:1000]
                    raise RuntimeError(f"docker start failed: {detail}")
        finally:
            try:
                await self._capacity_lock.release(capacity_lease)
            except Exception:  # noqa: BLE001 - OS releases locks on worker exit
                logger.warning(
                    "Container-job capacity lock release failed; process exit "
                    "will release the OS-held lock",
                    exc_info=True,
                )
        diagnostics_ref = request.egress_attestation_ref
        if request.request.spec.network_mode == "service":
            try:
                _, evidence = await self._service_evidence(request, workload=True)
                diagnostics_ref = await self._publish_service_evidence(request, evidence)
            except Exception:
                await self.stop_container(request)
                raise
        if scoped is not None:
            try:
                evidence = await scoped.attest(workload=True, expected_image=request.resolved_image_ref)
                diagnostics_ref = await self._publish_scoped_egress(request, evidence)
            except Exception:
                await self.stop_container(request)
                raise
        elif request.request.spec.network_mode == "bridge":
            try:
                attestation = await attest_docker_egress(
                    runner=self._runner,
                    profile=DEFAULT_EGRESS_PROFILE,
                    backend_ref=self._backend_ref,
                )
                workload_evidence = await attest_docker_workload_egress(
                    runner=self._runner,
                    profile=DEFAULT_EGRESS_PROFILE,
                    attestation=attestation,
                    attachment_identity=container_name,
                    expected_image_ref=str(request.resolved_image_ref or ""),
                    started_at=started_at,
                )
                finished = (
                    finished or workload_evidence.get("evidenceStage") == "finished"
                )
                diagnostics_ref = await self._publish_container_job_egress_launch(
                    request,
                    attestation=attestation,
                    attachment_identity=container_name,
                    workload_evidence=workload_evidence,
                    reconciliation_result=(
                        "recovered" if finished_before_start else "not_required"
                    ),
                )
                if not diagnostics_ref:
                    raise RuntimeError(
                        "restricted-egress evidence publisher is unavailable"
                    )
            except Exception as exc:
                # Stop a workload whose authority cannot be confirmed, but keep
                # its logs/results for the workflow's normal evidence publication
                # and cleanup. A reporting failure must not delete the only copy.
                try:
                    await self.stop_container(request)
                except Exception as stop_exc:
                    # The existing Activity retry owns another shutdown attempt;
                    # an unconfirmed stop is not a terminal launch rejection.
                    raise ContainerJobBackendError(
                        ContainerJobFailureClass.INFRASTRUCTURE,
                        "restricted-egress launch failed and owned container "
                        "shutdown could not be confirmed",
                    ) from stop_exc
                raise ContainerJobBackendError(
                    ContainerJobFailureClass.LAUNCH,
                    "restricted-egress running launch evidence could not be persisted",
                ) from exc
        return ContainerJobActivityResult(
            containerRef=container_name,
            running=not finished,
            resolvedResources=request.resolved_resources,
            diagnosticsRef=diagnostics_ref,
            gpuObservation=gpu_observation(
                requested_gpu, backend_supported=True, launched=True
            ),
        )

    async def observe_container(self, request: ContainerJobActivityRequest):
        # Observe terminal effects before checking live authority: expiry never
        # turns a completed command into a new action or deletes its evidence.
        ref = request.container_ref or self._name(request)
        observed_state = json.loads(await self._checked("inspect", "--format", "{{json .State}}", ref))
        if observed_state.get("Running"):
            await self._check_running_assessment(request)
        else:
            async with self._assessment_guard(request, live=False):
                pass
        scoped = self._scoped_lease(request)
        denial_observation = request.egress_denial_observation
        if scoped is not None:
            try:
                scoped_evidence = await scoped.attest(
                    workload=True, expected_image=request.resolved_image_ref
                )
                denial_observation = await self._retain_scoped_denials(
                    request, scoped_evidence
                )
            except Exception:
                await self.stop_container(request)
                raise
        if request.request.spec.network_mode == "service":
            try:
                await self._service_evidence(request, workload=True)
            except Exception:
                await self.stop_container(request)
                raise
        ref = request.container_ref or self._name(request)
        state = observed_state
        # Publish any incremental log delta produced since the last poll to the
        # shared Live Logs spool. This is bounded and best-effort; a failure
        # here never fails the observation of container liveness/terminality.
        log_cursor = await self._collect_live_logs(request, ref)
        if state.get("Running"):
            await self._recheck_host_credentials(request)
            await self._renew_workload_sessions(request)
            return ContainerJobActivityResult(
                containerRef=ref,
                running=True,
                logCursor=log_cursor,
                egressDenialObservation=denial_observation,
            )
        if scoped is not None:
            # Recheck after confirming exit so the last requests cannot race
            # the earlier denial read and produce a clean terminal result.
            scoped_evidence = await scoped.attest(
                workload=True, expected_image=request.resolved_image_ref
            )
            denial_observation = await self._retain_scoped_denials(
                request, scoped_evidence
            )
        exit_code = int(state.get("ExitCode", 1))
        started_at, finished_at, duration_ms = _parse_container_timing(state)
        return ContainerJobActivityResult(
            containerRef=ref,
            running=False,
            terminalState=(
                "succeeded"
                if exit_code == 0 and denial_observation is None
                else "failed"
            ),
            exitCode=exit_code,
            logCursor=log_cursor,
            startedAt=started_at,
            finishedAt=finished_at,
            durationMs=duration_ms,
            egressDenialObservation=denial_observation,
        )

    # ------------------------------------------------------- live log producer

    def _live_spool_dir(self, request: ContainerJobActivityRequest) -> Path | None:
        if self._log_spool_root is None:
            return None
        suffix = hashlib.sha256(request.ownership_token.encode()).hexdigest()[:20]
        return self._log_spool_root / f"job-{suffix}"

    async def _collect_live_logs(
        self, request: ContainerJobActivityRequest, ref: str
    ) -> str | None:
        """Publish the bounded incremental log delta to the shared Live spool.

        Returns the resumable cursor (``"<rfc3339>|<sequence>"``) so the next
        poll fetches only newer lines. Live logging is opt-in (a spool root must
        be configured), bounded by a total-retention ceiling, redacted before
        persistence, and strictly non-authoritative: any error is swallowed and
        the previous cursor is preserved.
        """

        spool_dir = self._live_spool_dir(request)
        if spool_dir is None:
            return request.log_cursor
        try:
            since_dt, base_seq, timestamp_offset = _parse_log_cursor(
                request.log_cursor
            )
            if base_seq >= self._live_log_max_events:
                return request.log_cursor
            entries = await self._read_incremental_log_entries(
                ref, since_dt, base_seq, timestamp_offset
            )
            if _withholds_console(request.request.spec):
                for entry in entries:
                    entry.text = WITHHELD_LOG
            delivered = await self._delivered_values(request)
            for entry in entries:
                entry.text = _redact(entry.text, delivered)
            if not entries:
                return request.log_cursor
            spool_dir.mkdir(parents=True, exist_ok=True)
            publisher = SpoolLogPublisher(workspace_path=str(spool_dir))
            last = entries[-1]
            for entry in entries:
                publisher.publish(
                    RunObservabilityEvent(
                        runId=request.job_id,
                        sequence=entry.sequence,
                        stream=entry.stream if entry.stream != "system" else "system",
                        timestamp=entry.timestamp.isoformat(),
                        text=entry.text,
                        kind="stdout_chunk"
                        if entry.stream == "stdout"
                        else "stderr_chunk",
                    )
                )
            prior_at_last = timestamp_offset if last.timestamp == since_dt else 0
            emitted_at_last = sum(
                entry.timestamp == last.timestamp for entry in entries
            )
            return (
                f"{last.timestamp.isoformat()}|{last.sequence}|"
                f"{prior_at_last + emitted_at_last}"
            )
        except Exception:
            return request.log_cursor

    async def _read_incremental_log_entries(
        self,
        ref: str,
        since_dt: datetime | None,
        base_seq: int,
        timestamp_offset: int = 0,
    ) -> list[ContainerJobLogEntry]:
        """Read and merge the new stdout/stderr delta as bounded log entries."""

        # Bound the daemon response itself; slicing after the subprocess exits
        # still permits a noisy container to exhaust worker memory.
        args: list[str] = ["logs", "--timestamps", "--tail", str(MAX_LOG_PAGE_ENTRIES)]
        if since_dt is not None:
            args.extend(("--since", since_dt.isoformat()))
        args.append(ref)
        code, stdout, stderr = await self._runner(tuple(args))
        # ``docker logs`` writes container stdout/stderr to the corresponding
        # streams for a non-TTY container, so they can be attributed exactly.
        merged: list[tuple[datetime, str, str]] = []
        seen_at_cursor = 0
        for stream, blob in (("stdout", stdout), ("stderr", stderr)):
            for line in blob.decode("utf-8", errors="replace").splitlines():
                match = _DOCKER_TS_LINE.match(line)
                if not match:
                    continue
                ts = _parse_rfc3339(match.group("ts"))
                if ts is None:
                    continue
                if since_dt is not None and ts < since_dt:
                    continue
                if since_dt is not None and ts == since_dt:
                    seen_at_cursor += 1
                    if seen_at_cursor <= timestamp_offset:
                        continue
                text = redact_sensitive_text(match.group("text") or "")[
                    :_LIVE_LOG_ENTRY_MAX_CHARS
                ]
                merged.append((ts, stream, text))
        merged.sort(key=lambda item: item[0])
        remaining = min(
            MAX_LOG_PAGE_ENTRIES, self._live_log_max_events - base_seq
        )
        entries: list[ContainerJobLogEntry] = []
        for index, (ts, stream, text) in enumerate(merged[:remaining]):
            entries.append(
                ContainerJobLogEntry(
                    sequence=base_seq + index + 1,
                    timestamp=ts,
                    stream=stream,
                    text=text,
                )
            )
        return entries

    async def stop_container(self, request: ContainerJobActivityRequest):
        ref = request.container_ref or self._name(request)
        stopped = ContainerJobActivityResult(containerRef=ref, running=False)
        last_error = None
        for command in (("stop", "--time", "10", ref), ("kill", ref)):
            # Recheck ownership before escalation: a failed command may race
            # removal and replacement. Never delete the container's evidence.
            ownership = await self._owned_ownership_label(ref)
            if ownership is None:
                return stopped
            if ownership != request.ownership_token:
                raise RuntimeError("container job ownership mismatch; refusing stop")
            try:
                await self._checked(*command)
            except Exception as exc:
                last_error = exc
                try:
                    running = await self._checked(
                        "inspect", "--format", "{{.State.Running}}", ref
                    )
                except Exception:
                    logger.warning(
                        "Container-job stop outcome could not be observed",
                        exc_info=True,
                    )
                else:
                    if running == "false":
                        return stopped
            else:
                return stopped
        raise RuntimeError(
            "owned container shutdown could not be confirmed"
        ) from last_error

    async def remove_container(self, request: ContainerJobActivityRequest):
        # Re-read immutable ownership immediately before deletion. A prior
        # observe/reconcile result is not deletion authority: the expected name
        # may have been removed and replaced between Activities. Missing is an
        # idempotent success; a replacement with different ownership fails
        # closed.
        ref = request.container_ref or self._name(request)
        ownership = await self._owned_ownership_label(ref)
        if ownership is None:
            # Already gone: idempotent success. The slot frees itself because
            # the daemon no longer reports the container.
            return ContainerJobActivityResult()
        if ownership != request.ownership_token:
            raise RuntimeError("container job ownership mismatch; refusing removal")
        await self._checked("rm", "--force", ref)
        # The slot frees itself: the daemon no longer reports the container,
        # so later admissions observe it as gone.
        return ContainerJobActivityResult()

    @staticmethod
    def _bound_tail(data: bytes, limit: int) -> bytes:
        """Bound captured output to ``limit`` bytes, keeping the failure tail."""

        if len(data) > limit:
            return b"[truncated]\n" + data[-limit:]
        return data

    @staticmethod
    def _pre_container_evidence_message(
        request: ContainerJobActivityRequest,
    ) -> str:
        """Describe a terminal outcome reached before a container existed.

        The terminal state and failure class own the outcome, so the fallback
        never contradicts them by publishing "failed" for an operator
        cancellation or a timeout.
        """

        if request.message:
            return request.message
        if (
            request.terminal_state == ContainerJobState.CANCELED
            or request.failure_class == ContainerJobFailureClass.CANCELED
        ):
            return "container job was canceled before a container was created"
        if (
            request.terminal_state == ContainerJobState.TIMED_OUT
            or request.failure_class == ContainerJobFailureClass.TIMEOUT
        ):
            return "container job timed out before a container was created"
        if request.terminal_state == ContainerJobState.SUCCEEDED:
            return "container job completed before a container was created"
        return "container job failed before a container was created"

    async def publish_evidence(self, request: ContainerJobActivityRequest):
        limit = self._settings.max_output_bytes
        # The container has exited: take delivered values out of its mount,
        # keeping them worker-only so this and any retried publication can
        # redact them. Cleanup deletes them.
        storage = self._attachment_storage(request)
        if storage is not None:
            try:
                await asyncio.to_thread(
                    attachments.retire_workload_credentials, storage
                )
            except OSError:
                # Cleanup removes them again and reports a failure.
                pass
        delivered = await self._delivered_values(request)
        if request.container_ref is None:
            # ``container_ref`` is the only authority that a reconcile or create
            # Activity actually produced a container. A deterministic container
            # name is not that evidence, so querying it here would replace the
            # authoritative terminal cause with Docker's derived "No such
            # container" response.
            message = redact_sensitive_text(
                self._pre_container_evidence_message(request)
            )
            stdout_raw = b""
            stderr_raw = b""
            combined_raw = f"[system]\n{message}\n".encode()
        else:
            ref = request.container_ref or self._name(request)
            code, stdout, stderr = await self._runner(("logs", ref))
            if _withholds_console(request.request.spec):
                # Scanner diagnostics may contain source/metadata the generic
                # credential patterns cannot recognize. No raw console bytes
                # cross either the live or terminal persistence boundary.
                stdout = (WITHHELD_LOG + "\n").encode() if stdout else b""
                stderr = (WITHHELD_LOG + "\n").encode() if stderr else b""
            # Redact container-emitted secrets before anything is persisted. For
            # a non-TTY container ``docker logs`` writes container stdout/stderr
            # to the matching streams, so each is captured deterministically.
            stdout_raw = redact_sensitive_text(
                _redact(stdout.decode("utf-8", errors="replace"), delivered)
            ).encode("utf-8")
            stderr_raw = redact_sensitive_text(
                _redact(stderr.decode("utf-8", errors="replace"), delivered)
            ).encode("utf-8")
            combined_raw = stdout_raw + (
                b"\n[stderr]\n" + stderr_raw if stderr_raw else b""
            )
            if code and not (stdout_raw or stderr_raw):
                raise RuntimeError("container evidence is unavailable")
        combined = self._bound_tail(combined_raw, limit)
        stdout_bytes = self._bound_tail(stdout_raw, limit)
        stderr_bytes = self._bound_tail(stderr_raw, limit)

        if self._publish is None:
            return ContainerJobActivityResult()

        job = request.job_id
        # A combined logs artifact preserves the terminal reconstruction
        # fallback; separate stdout/stderr artifacts satisfy the deterministic
        # per-stream requirement.
        logs_ref = await self._publish_artifact(request, f"{job}-logs.txt", combined)
        stdout_ref = await self._publish_artifact(
            request, f"{job}-stdout.txt", stdout_bytes
        )
        stderr_ref = await self._publish_artifact(
            request, f"{job}-stderr.txt", stderr_bytes
        )

        manifest = await self._collect_declared_outputs(request, delivered)
        engagement = await self._collect_assessment_engagement(request)
        if engagement is not None:
            manifest.append(engagement)
        if storage is not None and any(
            item.collection_status
            in {ArtifactCollectionStatus.REJECTED, ArtifactCollectionStatus.TRUNCATED}
            for item in manifest
        ):
            # Publishing the manifest does not publish these outputs; their
            # files stay the only copy, so cleanup must keep them.
            await asyncio.to_thread(
                attachments.retain_outputs,
                storage,
                ownership_token=request.ownership_token,
            )
        artifacts_ref = await self._publish_output_manifest(request, manifest)
        diagnostics_ref = await self._publish_runtime_diagnostics(
            request,
            logs_ref=logs_ref,
            stdout_ref=stdout_ref,
            stderr_ref=stderr_ref,
            manifest=manifest,
        )
        events_ref = await self._persist_live_events_journal(request)
        return ContainerJobActivityResult(
            logsRef=logs_ref,
            artifactsRef=artifacts_ref,
            diagnosticsRef=diagnostics_ref,
            eventsRef=events_ref,
        )

    async def _collect_assessment_engagement(self, request):
        if self._read_assessment_evidence is None:
            return None
        try:
            snapshot = await self._read_assessment_evidence(request)
            if snapshot is None:
                return None
            payload = json.dumps(
                snapshot, sort_keys=True, separators=(",", ":")
            ).encode()
            if len(payload) > 262144:
                return ContainerJobArtifact(
                    name="assessment-engagement",
                    collectionStatus="rejected",
                    detail="Assessment engagement evidence exceeds its 256 KiB bound.",
                )
            ref = await self._publish_artifact(
                request,
                f"{request.job_id}-assessment-engagement.json",
                payload,
            )
            return ContainerJobArtifact(
                name="assessment-engagement",
                artifactRef=ref,
                sizeBytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
                mediaType="application/json",
            )
        except Exception:  # noqa: BLE001 - retain logs and expose partial evidence
            # A missing authority artifact cannot erase already-published logs
            # or other completed outputs. The manifest exposes the exact gap.
            return ContainerJobArtifact(
                name="assessment-engagement",
                collectionStatus="missing",
                detail="Retained assessment engagement evidence is unavailable.",
            )

    # ----------------------------------------------- declared-output collection

    def _build_output_entries(
        self, workspace: Path, outputs: Sequence
    ) -> list[dict]:
        """Validate and read declared outputs under the approved workspace root.

        Rejects traversal/symlink escape, unsupported file types, and outputs
        that would breach the deployment file-count or total-size ceilings.
        Missing declared outputs are preserved as partial evidence rather than
        aborting the whole collection (so cancellation/timeout still publishes
        what exists).
        """

        workspace_real = Path(os.path.realpath(workspace))
        files_budget = self._settings.max_output_files
        bytes_budget = self._settings.max_output_total_bytes
        results: list[dict] = []
        for decl in outputs:
            entry: dict = {
                "name": decl.name,
                "relative_path": decl.relative_path,
                "status": ArtifactCollectionStatus.COLLECTED,
                "detail": None,
                "media_type": None,
                "payload": None,
            }
            candidate = workspace / decl.relative_path
            if not os.path.lexists(candidate):
                entry["status"] = ArtifactCollectionStatus.MISSING
                entry["detail"] = "declared output was not produced"
                results.append(entry)
                continue
            real = Path(os.path.realpath(candidate))
            if real != workspace_real and workspace_real not in real.parents:
                entry["status"] = ArtifactCollectionStatus.REJECTED
                entry["detail"] = "declared output escapes the approved workspace root"
                results.append(entry)
                continue
            if candidate.is_symlink():
                entry["status"] = ArtifactCollectionStatus.REJECTED
                entry["detail"] = "declared output is a symlink"
                results.append(entry)
                continue
            try:
                info = candidate.stat()
            except OSError:
                entry["status"] = ArtifactCollectionStatus.MISSING
                entry["detail"] = "declared output could not be read"
                results.append(entry)
                continue
            if stat.S_ISREG(info.st_mode):
                if files_budget < 1 or info.st_size > bytes_budget:
                    entry["status"] = ArtifactCollectionStatus.REJECTED
                    entry["detail"] = "declared output exceeds the collection ceiling"
                    results.append(entry)
                    continue
                entry["payload"] = candidate.read_bytes()
                entry["media_type"] = (
                    mimetypes.guess_type(candidate.name)[0]
                    or _ALLOWED_OUTPUT_MEDIA_FALLBACK
                )
                files_budget -= 1
                bytes_budget -= len(entry["payload"])
                results.append(entry)
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    archive, used_files, used_bytes = self._archive_directory(
                        candidate, workspace_real, files_budget, bytes_budget
                    )
                except _OutputRejected as exc:
                    entry["status"] = ArtifactCollectionStatus.REJECTED
                    entry["detail"] = str(exc)
                    results.append(entry)
                    continue
                entry["payload"] = archive
                entry["media_type"] = "application/gzip"
                files_budget -= used_files
                bytes_budget -= used_bytes
                results.append(entry)
                continue
            # Device, fifo, socket, or other special file.
            entry["status"] = ArtifactCollectionStatus.REJECTED
            entry["detail"] = "declared output is an unsupported file type"
            results.append(entry)
        return results

    @staticmethod
    def _archive_directory(
        root: Path, workspace_real: Path, files_budget: int, bytes_budget: int
    ) -> tuple[bytes, int, int]:
        """Archive only regular in-workspace files, never following symlinks."""

        buffer = BytesIO()
        used_files = 0
        used_bytes = 0
        with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                # Never descend into symlinked directories (escape prevention).
                dirnames[:] = sorted(
                    name
                    for name in dirnames
                    if not os.path.islink(os.path.join(dirpath, name))
                )
                for name in sorted(filenames):
                    full = Path(dirpath) / name
                    if full.is_symlink():
                        continue
                    try:
                        member = full.stat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(member.st_mode):
                        continue
                    real = Path(os.path.realpath(full))
                    if real != workspace_real and workspace_real not in real.parents:
                        raise _OutputRejected(
                            "directory output contains an escaping path"
                        )
                    used_files += 1
                    used_bytes += member.st_size
                    if used_files > files_budget or used_bytes > bytes_budget:
                        raise _OutputRejected(
                            "declared output exceeds the collection ceiling"
                        )
                    bundle.add(
                        str(full),
                        arcname=os.path.relpath(full, root),
                        recursive=False,
                    )
        return buffer.getvalue(), used_files, used_bytes

    async def _rgs_input_refs(
        self, request: ContainerJobActivityRequest
    ) -> dict[str, str]:
        refs = {}
        for attachment in request.request.spec.input_attachments or ():
            if attachment.artifact_ref is not None:
                refs[attachment.name] = attachment.artifact_ref
                continue
            storage = self._attachment_storage(request)
            if storage is None:
                raise ValueError("RGS workspace input capture is unavailable")
            archive, _, _ = await asyncio.to_thread(
                self._archive_directory,
                storage.inputs / attachment.name,
                storage.inputs.resolve(),
                attachment.max_files,
                attachment.max_bytes,
            )
            refs[attachment.name] = await self._publish_artifact(
                request, f"{request.job_id}-input-{attachment.name}.tar.gz", archive
            )
        return refs

    def _application_access_spec_body(
        self, request, invocation, argument="--spec"
    ) -> bytes:
        """Read the exact immutable file used by the profile, including archive inputs."""
        from moonmind.security.assessments import MAX_RETAINED_REPORT_BYTES

        paths = [
            arg.split("=", 1)[1] for arg in invocation if arg.startswith(argument + "=")
        ]
        paths += [
            invocation[i + 1]
            for i, arg in enumerate(invocation[:-1])
            if arg == argument
        ]
        storage = self._attachment_storage(request)
        if len(paths) != 1 or storage is None or not paths[0].startswith("/inputs/"):
            raise ValueError(
                "application access specification must be a captured input"
            )
        relative = paths[0][len("/inputs/") :]
        parts = relative.split("/")
        names = {
            attachment.name
            for attachment in request.request.spec.input_attachments or ()
        }
        if parts[0] not in names or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("application access input path is outside captured inputs")
        path = storage.inputs
        for part in parts:
            path = path / part
            if path.is_symlink():
                raise ValueError("application access input cannot be a symlink")
        if not path.is_file():
            raise ValueError("application access specification is unavailable")
        with path.open("rb") as source:
            body = source.read(MAX_RETAINED_REPORT_BYTES + 1)
        if len(body) > MAX_RETAINED_REPORT_BYTES:
            raise ValueError("application access specification exceeds its bound")
        return body

    async def _collect_declared_outputs(
        self, request: ContainerJobActivityRequest, delivered: Sequence[str] = ()
    ) -> list[ContainerJobArtifact]:
        if request.request.spec.repository_scan is not None:
            return await self._collect_scanner_outputs(request)
        if request.request.spec.image_assessment is not None:
            return await self._collect_image_assessment_outputs(request)
        if endpoint_assessment_of(request.request.spec) is not None:
            return await self._collect_endpoint_assessment_outputs(request)
        if request.request.spec.tls_assessment is not None:
            return await self._collect_tls_assessment_outputs(request)
        profile = request.request.spec.workload_profile
        if profile is not None and profile.dns_assessment is not None:
            return await self._collect_dns_assessment_outputs(request)
        if profile is not None and profile.service_inventory is not None:
            return await self._collect_service_inventory_outputs(request)
        if request.request.spec.web_assessment is not None:
            return await self._collect_web_assessment_outputs(request)
        if request.request.spec.cloud_assessment is not None:
            return await self._collect_cloud_assessment_outputs(request, delivered)
        if request.request.spec.network_config_assessment is not None:
            return await self._collect_network_config_outputs(request)
        outputs = request.request.spec.outputs
        if not outputs or self._publish is None:
            return []
        raw = await asyncio.to_thread(
            self._build_output_entries, self._output_root(request), list(outputs)
        )
        # The ordinary output collector already bounds and confines these
        # reads. Only a declared, attached cache can contribute numeric
        # counters. Workload claims never become daemon-verified hits.
        metric_names = {c.cache_ref: c.metrics_output for c in request.request.spec.caches
                        if c.metrics_output is not None}
        observations = []
        for observation in request.cache_observations:
            name = metric_names.get(observation.cache_ref)
            body = next((e["payload"] for e in raw if e["name"] == name), None)
            counters = None
            if observation.mount_verified and body is not None and len(body) <= 4096:
                try:
                    counters = CacheWorkloadCounters.model_validate_json(body)
                except (ValueError, TypeError):
                    pass
            observations.append(observation.model_copy(update={"workload_counters": counters}))
        request.cache_observations = tuple(observations)
        invocation = (
            *request.request.spec.entrypoint[1:],
            *request.request.spec.command,
        )
        rgs_target = "moonmind.security.rgs_target" in invocation
        access_target = "moonmind.security.application_access_target" in invocation
        if rgs_target or access_target:
            # A live observation's recoverable capture must be retained before
            # publishing the report that depends on it.
            raw.sort(key=lambda entry: entry["name"] != "capture")
        capture_ref = None
        rgs_input_refs = None
        access_capture_body = None
        manifest: list[ContainerJobArtifact] = []
        for entry in raw:
            payload = entry["payload"]
            if payload is not None and "moonmind.security.game_math" in invocation:
                from moonmind.security.game_math import GameMathAssessment, GameMathJob
                from moonmind.security.game_math_evidence import bind_job, verify_inputs

                try:
                    summary = GameMathAssessment.model_validate_json(payload)
                    if summary.job is not None or entry["name"] != "assessment":
                        raise ValueError(
                            "workload cannot author game math job evidence"
                        )
                    bodies = {}
                    for name in ("spec", "settlements", "records"):
                        flag = "--" + name
                        if name == "spec" or any(
                            arg == flag or arg.startswith(flag + "=")
                            for arg in invocation
                        ):
                            body = await asyncio.to_thread(
                                self._application_access_spec_body,
                                request,
                                invocation,
                                flag,
                            )
                            if (
                                delivered
                                and _without_delivered(
                                    body, "application/json", delivered
                                )
                                != body
                            ):
                                raise ValueError("game math input contains credentials")
                            bodies[name] = body
                    # Oversized simulations remain retained but unclassified.
                    await asyncio.to_thread(verify_inputs, summary, bodies)
                    refs = {
                        name: await self._publish_artifact(
                            request,
                            f"{request.job_id}-input-game-math-{name}.json",
                            body,
                        )
                        for name, body in bodies.items()
                    }
                    summary = bind_job(
                        summary,
                        GameMathJob(
                            job_id=request.job_id,
                            terminal_state=str(request.terminal_state or "failed"),
                            exit_code=request.exit_code,
                            input_refs=refs,
                            input_digests={
                                name: hashlib.sha256(body).hexdigest()
                                for name, body in bodies.items()
                            },
                        ),
                    )
                    payload = summary.model_dump_json(by_alias=True).encode()
                except (ValueError, OSError, PermissionError):
                    payload = None
                    entry.update(
                        status=ArtifactCollectionStatus.REJECTED,
                        detail="invalid game math assessment output",
                    )
            if payload is not None and access_target:
                from moonmind.security.application_access import (
                    ApplicationAccessReport,
                    ApplicationAccessSpec,
                )
                from moonmind.security.application_access import (
                    bind_job_result as bind_access_job,
                )
                from moonmind.security.application_access import verify_report_evidence
                from moonmind.security.application_access_target import (
                    ApplicationAccessCapture,
                    validate_capture_spec,
                )
                from moonmind.security.target_assessments import TargetScope
                from moonmind.security.workload_profiles import TARGET_SCOPE_ENV

                try:
                    if entry["name"] == "capture":
                        capture = ApplicationAccessCapture.model_validate_json(payload)
                        configured = next(
                            (
                                item.value
                                for item in request.request.spec.environment
                                if item.name == TARGET_SCOPE_ENV
                            ),
                            None,
                        )
                        if (
                            configured is None
                            or capture.scope
                            != TargetScope.model_validate_json(configured)
                        ):
                            raise ValueError(
                                "capture target differs from admitted scope"
                            )
                    else:
                        if (
                            entry["name"] != "assessment"
                            or capture_ref is None
                            or access_capture_body is None
                        ):
                            raise ValueError(
                                "application access capture was not retained"
                            )
                        summary = ApplicationAccessReport.model_validate_json(payload)
                        if summary.job is not None:
                            raise ValueError(
                                "workload cannot author ContainerJob outcome"
                            )
                        spec_body = await asyncio.to_thread(
                            self._application_access_spec_body, request, invocation
                        )
                        if (
                            delivered
                            and _without_delivered(
                                spec_body, "application/json", delivered
                            )
                            != spec_body
                        ):
                            raise ValueError(
                                "application access input contains credentials"
                            )
                        access_spec = ApplicationAccessSpec.model_validate_json(
                            spec_body
                        )
                        capture = ApplicationAccessCapture.model_validate_json(
                            access_capture_body
                        )
                        validate_capture_spec(access_spec, capture)
                        verify_report_evidence(
                            summary,
                            access_spec,
                            capture.bundle,
                            spec_body,
                            access_capture_body,
                        )
                        spec_ref = await self._publish_artifact(
                            request,
                            f"{request.job_id}-input-access-spec.json",
                            spec_body,
                        )
                        payload = bind_access_job(
                            payload,
                            str(request.terminal_state or "failed"),
                            request.exit_code,
                            {"spec": spec_ref, "capture": capture_ref},
                        )
                except (ValueError, OSError, PermissionError):
                    payload = None
                    entry.update(
                        status=ArtifactCollectionStatus.REJECTED,
                        detail="invalid application access assessment output",
                    )
            if payload is not None and (
                rgs_target or "moonmind.security.rgs_assessment" in invocation
            ):
                from moonmind.security.rgs_assessment import (
                    RgsTraceBundle,
                    bind_job_result,
                )

                try:
                    if rgs_target and entry["name"] == "capture":
                        RgsTraceBundle.model_validate_json(payload)
                    else:
                        if rgs_target and capture_ref is None:
                            raise ValueError("RGS target capture was not retained")
                        if rgs_input_refs is None:
                            rgs_input_refs = await self._rgs_input_refs(request)
                        input_refs = dict(rgs_input_refs)
                        if capture_ref:
                            input_refs["capture"] = capture_ref
                        payload = bind_job_result(
                            payload,
                            str(request.terminal_state or "failed"),
                            request.exit_code,
                            input_refs,
                        )
                except ValueError:
                    payload = None
                    entry.update(
                        status=ArtifactCollectionStatus.REJECTED,
                        detail="invalid RGS assessment output",
                    )
            if payload is not None and "moonmind.security.rng_assessment" in (
                *request.request.spec.entrypoint[1:],
                *request.request.spec.command,
            ):
                # A completed file alone cannot erase a failed job (including
                # a kill after the CLI wrote it). Revalidate before exporting;
                # seeds, state and raw samples are outside this result contract.
                from moonmind.security.rng_assessment import bind_job_result

                try:
                    payload = bind_job_result(
                        payload,
                        str(request.terminal_state or "failed"),
                        request.exit_code,
                    )
                except ValueError:
                    payload = None
                    entry.update(
                        status=ArtifactCollectionStatus.REJECTED,
                        detail="invalid RNG assessment output",
                    )
            if payload is not None and delivered:
                payload = _without_delivered(payload, entry["media_type"], delivered)
                if payload is None:
                    entry.update(
                        status=ArtifactCollectionStatus.REJECTED,
                        detail="output contains delivered credential material",
                    )
            if payload is None:
                manifest.append(
                    ContainerJobArtifact(
                        name=entry["name"],
                        relativePath=entry["relative_path"],
                        collectionStatus=entry["status"],
                        detail=entry["detail"],
                    )
                )
                continue
            # Preserve the source suffix so the artifact publisher can assign
            # the media type already detected during collection.
            suffixes = "".join(Path(entry["relative_path"]).suffixes)
            name = f"{request.job_id}-output-{entry['name']}{suffixes}"
            if entry["media_type"] == "application/gzip":
                name = name.removesuffix(suffixes) + ".tar.gz"
            ref = await self._publish_artifact(request, name, payload)
            if (rgs_target or access_target) and entry["name"] == "capture":
                capture_ref = ref
                if access_target:
                    access_capture_body = payload
            manifest.append(
                ContainerJobArtifact(
                    name=entry["name"],
                    artifactRef=ref,
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType=entry["media_type"],
                    relativePath=entry["relative_path"],
                    collectionStatus=entry["status"],
                )
            )
        return manifest

    def _scanner_output_directory(self, request: ContainerJobActivityRequest) -> Path:
        """Admitted output storage is the only writable source-volume submount."""
        validate_scanner_job(request.request.spec)
        workspace = Path(request.resolved_workspace_ref).resolve()
        target = workspace
        for part in request.request.spec.repository_scan.output_directory.split("/"):
            target = target / part
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                raise ValueError("scanner output location is not a regular directory")
            target.mkdir(exist_ok=True)
        if any(target.iterdir()):
            raise ValueError("scanner output directory must be empty before launch")
        return target

    async def _collect_scanner_outputs(self, request: ContainerJobActivityRequest):
        """Sanitize again at ingestion, before calling the artifact publisher."""
        if self._publish is None:
            return []
        spec = request.request.spec
        validate_scanner_job(spec)
        scan = spec.repository_scan
        entries = await asyncio.to_thread(
            self._build_output_entries, self._output_root(request), list(spec.outputs)
        )
        by_name = {e["name"]: e for e in entries}
        manifest, refs, results, limitations = [], {}, {}, []
        terminal = str(request.terminal_state or "failed")
        if terminal != "succeeded":
            limitations.append(f"container_job_{terminal}")
        bytes_remaining = self._settings.max_output_total_bytes
        files_remaining = self._settings.max_output_files
        execution = None
        try:
            execution = ScannerExecution.model_validate_json(
                by_name["execution"]["payload"] or b""
            )
            if set(execution.exits) != set(scan.modes) or set(execution.states) != set(
                scan.modes
            ):
                raise ValueError("scanner execution modes differ from admission")
            # Omitted identity selects the current immutable snapshot in the
            # admitted cache. Explicit identities still require exact evidence.
            if execution.database_digest is not None and (
                not scan.database_cache_ref
                or (
                    scan.database_digest
                    and execution.database_digest != scan.database_digest
                )
                or execution.feed is None
                or execution.feed.snapshot is None
                or execution.feed.snapshot.snapshot_id != execution.database_digest
            ):
                raise ValueError("scanner database differs from admission")
            if (
                execution.feed is not None
                and execution.feed.snapshot is not None
                and (execution.feed.snapshot.snapshot_id != execution.database_digest)
            ):
                raise ValueError("scanner database differs from execution")
            if (
                execution.effective_rules is not None
                and scan.rules is not None
                and (execution.effective_rules != scan.rules)
            ):
                raise ValueError("scanner rules differ from admission")
            if (
                scan.scanner == "opengrep"
                and scan.rules is None
                and not execution.effective_rules
            ):
                limitations.append("scanner_rules_unavailable")
            # Image provenance comes from the worker, not scanner-controlled JSON.
            execution.source_image = request.resolved_image_ref
            if len(execution.assets) > scan.max_files:
                raise ValueError("scanner input exceeds admission")
            limitations.extend(execution.limitations)
            if scan.database_cache_ref and execution.database_digest is None:
                limitations.append("feed_snapshot_unavailable")
        except (ValueError, TypeError):
            execution = None
            limitations.append("missing_or_invalid_execution_evidence")
        limitations.extend(await self._capture_limitations(request))
        sanitizer = ScannerOutputSanitizer(
            execution.redacted_metadata_hashes if execution else ()
        )
        unsafe_metadata = False
        for mode in scan.modes:
            payload = by_name[mode]["payload"]
            if payload is None:
                unsafe_metadata = True
            else:
                try:
                    sanitizer.observe_native(
                        scan.scanner, payload, scan.max_report_bytes
                    )
                except (ValueError, TypeError, RecursionError):
                    unsafe_metadata = True
        # Stage sanitization for every mode before publishing any metadata.
        # A valid sibling cannot establish the secret corpus of missing or
        # malformed evidence, and sanitization itself may fail after parsing.
        safe_payloads = {}
        for mode in scan.modes:
            try:
                payload = by_name[mode]["payload"]
                if payload is None:
                    raise ValueError("native evidence unavailable")
                safe_payloads[mode] = sanitize_native(
                    scan.scanner, payload, scan.max_report_bytes, sanitizer=sanitizer
                )
            except (ValueError, TypeError, RecursionError):
                unsafe_metadata = True
        display_scan = None
        if not unsafe_metadata:
            try:
                effective = scan.model_dump()
                if execution is not None:
                    if execution.effective_rules is not None:
                        effective["rules"] = [
                            r.model_dump() for r in execution.effective_rules
                        ]
                    if execution.database_digest is not None:
                        effective["database_digest"] = execution.database_digest
                display_scan = RepositoryScan.model_validate(
                    sanitizer.metadata(effective)
                )
            except (ValueError, TypeError, RecursionError):
                unsafe_metadata = True
                limitations.append("metadata_sanitization_failed")
        if unsafe_metadata:
            # Do not guess which admitted strings contain an unavailable
            # secret. Withhold the admission rather than fabricate a config;
            # the report consumer can still retain findings as partial.
            limitations.append("unsafe_metadata_withheld")
        output_directory = (
            display_scan.output_directory
            if display_scan is not None
            else f"redacted-{hashlib.sha256(scan.output_directory.encode()).hexdigest()}"
        )
        if execution is not None:
            if unsafe_metadata:
                execution.assets, execution.untracked_files = [], []
            try:
                execution = ScannerExecution.model_validate(
                    sanitizer.metadata(execution.model_dump())
                )
            except (ValueError, TypeError, RecursionError):
                execution = None
                limitations.append("metadata_sanitization_failed")
        for mode in scan.modes:
            payload, ref = safe_payloads.get(mode), None
            try:
                if payload is None:
                    raise ValueError("native evidence unavailable")
                if len(payload) > bytes_remaining or files_remaining < 1:
                    raise ValueError("sanitized output exceeds the collection ceiling")
                ref = await self._publish_artifact(
                    request, f"{request.job_id}-output-{mode}.json", payload
                )
                refs[mode] = ref
                bytes_remaining -= len(payload)
                files_remaining -= 1
                manifest.append(
                    ContainerJobArtifact(
                        name=mode,
                        artifactRef=ref,
                        sizeBytes=len(payload),
                        sha256=hashlib.sha256(payload).hexdigest(),
                        mediaType="application/json",
                        relativePath=f"{output_directory}/{mode}.json",
                        collectionStatus="collected",
                    )
                )
            except (ValueError, TypeError, RecursionError):
                payload = b""
                limitations.append("native_evidence_unavailable")
                # An unproduced report (a stopped scan) leaves nothing to keep;
                # a rejected one is the only copy, so release retains it.
                missing = by_name[mode]["status"] == ArtifactCollectionStatus.MISSING
                manifest.append(
                    ContainerJobArtifact(
                        name=mode,
                        relativePath=f"{output_directory}/{mode}.json",
                        collectionStatus="missing" if missing else "rejected",
                        detail=(
                            "Native evidence was not produced."
                            if missing
                            else "Native evidence unavailable or sanitization failed."
                        ),
                    )
                )
            state = execution.states[mode] if execution else terminal
            results[mode] = normalize_native(
                scan.scanner,
                payload,
                exit_code=execution.exits[mode] if execution else None,
                terminal_state=state,
                native_ref=ref or "unavailable",
            )
        # Keep the declared execution record independently readable if summary
        # generation/publication later fails. It shares the same output budget.
        if execution is not None:
            execution.redacted_metadata_hashes = sorted(
                sanitizer.redacted_metadata_hashes
            )
        execution_payload = (
            redact_sensitive_text(execution.model_dump_json(by_alias=True)).encode()
            if execution is not None
            else None
        )
        if (
            execution_payload is not None
            and len(execution_payload) <= min(scan.max_report_bytes, bytes_remaining)
            and files_remaining > 0
        ):
            execution_ref = await self._publish_artifact(
                request, f"{request.job_id}-output-execution.json", execution_payload
            )
            manifest.append(
                ContainerJobArtifact(
                    name="execution",
                    artifactRef=execution_ref,
                    sizeBytes=len(execution_payload),
                    sha256=hashlib.sha256(execution_payload).hexdigest(),
                    mediaType="application/json",
                    relativePath=f"{output_directory}/execution.json",
                    collectionStatus="collected",
                )
            )
            bytes_remaining -= len(execution_payload)
            files_remaining -= 1
        else:
            limitations.append("execution_artifact_unavailable")
            manifest.append(
                ContainerJobArtifact(
                    name="execution",
                    relativePath=f"{output_directory}/execution.json",
                    collectionStatus="rejected",
                    detail="Execution evidence unavailable or exceeds the output bound.",
                )
            )
        if execution is None or any(v.coverage == "partial" for v in results.values()):
            limitations.append("scanner_coverage_incomplete")
        summary = ScannerSummary(
            scanner=scan.scanner,
            admission=display_scan,
            execution=execution,
            results=results,
            nativeRefs=refs,
            coverage="partial" if limitations else "complete",
            limitations=sorted(set(limitations)),
        )
        payload = summary.model_dump_json(by_alias=True).encode()
        # A summary that cannot fit is incomplete evidence, never silently cut
        # JSON or an unbounded model-visible object.
        if (
            len(payload) > min(scan.max_report_bytes, bytes_remaining)
            or files_remaining < 1
        ):
            manifest.append(
                ContainerJobArtifact(
                    name="summary",
                    collectionStatus="rejected",
                    detail="Scanner summary exceeds the admitted output bound.",
                )
            )
            return manifest
        ref = await self._publish_artifact(
            request, f"{request.job_id}-output-summary.json", payload
        )
        manifest.append(
            ContainerJobArtifact(
                name="summary",
                artifactRef=ref,
                sizeBytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
                mediaType="application/json",
                relativePath=f"{output_directory}/summary.json",
                collectionStatus="collected",
            )
        )
        return manifest

    async def _collect_image_assessment_outputs(
        self, request: ContainerJobActivityRequest
    ):
        """Check image, archive and SBOM evidence again before publication."""
        storage = self._attachment_storage(request)
        if storage is not None:
            # The container has exited; its target credential is not needed.
            await asyncio.to_thread(attachments.remove_credentials, storage)
        if self._publish is None:
            return []
        spec = request.request.spec
        assessment = spec.image_assessment
        generate = assessment.operation == "sbom-generate"
        native_name = "sbom" if generate else "report"
        entries = await asyncio.to_thread(
            self._build_output_entries, self._output_root(request), list(spec.outputs)
        )
        by_name = {e["name"]: e for e in entries}
        manifest, limitations = [], []
        terminal = str(request.terminal_state or "failed")
        if terminal != "succeeded":
            limitations.append(f"container_job_{terminal}")
        bytes_remaining = self._settings.max_output_total_bytes
        files_remaining = self._settings.max_output_files

        def relative(name):
            return f"{assessment.output_directory}/{name}.json"

        async def publish(name, payload, *, limit):
            nonlocal bytes_remaining, files_remaining
            if len(payload) > min(limit, bytes_remaining) or files_remaining < 1:
                raise ValueError("output exceeds the collection ceiling")
            ref = await self._publish_artifact(
                request, f"{request.job_id}-output-{name}.json", payload
            )
            bytes_remaining -= len(payload)
            files_remaining -= 1
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    artifactRef=ref,
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType="application/json",
                    relativePath=relative(name),
                    collectionStatus="collected",
                )
            )
            return ref

        def rejected(name, detail):
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    relativePath=relative(name),
                    collectionStatus="rejected",
                    detail=detail,
                )
            )

        execution = None
        try:
            # Sanitized once: the execution and summary artifacts both carry
            # SBOM metadata the job read from its input.
            execution = ImageExecution.model_validate(
                _redact_strings(
                    ImageExecution.model_validate_json(
                        by_name["execution"]["payload"] or b""
                    ).model_dump(mode="json", by_alias=True)
                )
            )
            if (execution.operation, execution.target) != (
                assessment.operation,
                assessment.target,
            ):
                raise ValueError("image execution differs from admission")
            if execution.database_digest not in (None, assessment.database_digest) or (
                execution.feed is not None
                and execution.feed.snapshot is not None
                and execution.feed.snapshot.snapshot_id != assessment.database_digest
            ):
                raise ValueError("image database differs from admission")
            limitations.extend(execution.limitations)
            if assessment.database_digest and execution.database_digest is None:
                limitations.append("feed_snapshot_unavailable")
        except (ValueError, TypeError):
            execution = None
            limitations.append("missing_or_invalid_execution_evidence")
        limitations.extend(await self._capture_limitations(request))
        subject = execution.subject if execution else None
        if subject is None:
            limitations.append("target_identity_unavailable")
        native_ref, safe, sbom = None, b"", None
        try:
            payload = by_name[native_name]["payload"]
            if payload is None:
                raise ValueError("native evidence unavailable")
            if generate:
                # Retained as a standard document, so it is checked rather
                # than rewritten: credential-shaped text withholds it.
                inventory, _ = inspect_sbom(payload, assessment.max_sbom_bytes)
                text = payload.decode()
                if inventory.format != "cyclonedx" or (
                    redact_sensitive_text(text) != text
                ):
                    raise ValueError("generated SBOM is not admissible evidence")
                safe = payload
                limit = assessment.max_sbom_bytes
            else:
                safe = sanitize_native("trivy", payload, assessment.max_report_bytes)
                limit = assessment.max_report_bytes
            native_ref = await publish(native_name, safe, limit=limit)
            if generate:
                sbom = RetainedSbom(
                    artifactRef=native_ref,
                    sha256=hashlib.sha256(safe).hexdigest(),
                    sizeBytes=len(safe),
                    inventory=inventory,
                )
        except (SbomError, ValueError, TypeError, RecursionError, UnicodeDecodeError):
            safe = b""
            limitations.append("native_evidence_unavailable")
            rejected(native_name, "Native evidence unavailable or failed checks.")
        result = None
        if not generate:
            result = normalize_image_report(
                safe,
                subject_asset=subject.asset if subject else "unavailable",
                exit_code=execution.exit_code if execution else None,
                terminal_state=execution.state if execution else terminal,
                native_ref=native_ref or "unavailable",
            )
        if execution is not None:
            try:
                await publish(
                    "execution",
                    execution.model_dump_json(by_alias=True).encode(),
                    limit=assessment.max_report_bytes,
                )
            except ValueError:
                limitations.append("execution_artifact_unavailable")
                rejected("execution", "Execution evidence exceeds the output bound.")
        else:
            rejected("execution", "Execution evidence unavailable.")
        if (
            execution is None
            or (result is not None and result.coverage == "partial")
            or (generate and sbom is None)
        ):
            limitations.append("scanner_coverage_incomplete")
        summary = ImageAssessmentSummary(
            admission=assessment,
            execution=execution,
            subject=subject,
            result=result,
            nativeRef=native_ref,
            sbom=sbom,
            coverage="partial" if limitations else "complete",
            limitations=sorted(set(limitations)),
        )
        try:
            await publish(
                "summary",
                summary.model_dump_json(by_alias=True).encode(),
                limit=assessment.max_report_bytes,
            )
        except ValueError:
            rejected("summary", "Image assessment summary exceeds the output bound.")
        return manifest

    async def _collect_endpoint_assessment_outputs(
        self, request: ContainerJobActivityRequest
    ):
        """Rebuild endpoint results and their summary before publication.

        The job's results are sanitized and summarized again here, so neither
        a crafted input nor the job decides what is retained or concluded.
        """
        if self._publish is None:
            return []
        spec = request.request.spec
        assessment = endpoint_assessment_of(spec)
        entries = await asyncio.to_thread(
            self._build_output_entries, self._output_root(request), list(spec.outputs)
        )
        by_name = {e["name"]: e for e in entries}
        manifest, limitations = [], []
        terminal = str(request.terminal_state or "failed")
        if terminal != "succeeded":
            limitations.append(f"container_job_{terminal}")
        bytes_remaining = self._settings.max_output_total_bytes
        files_remaining = self._settings.max_output_files
        limit = assessment.max_report_bytes
        suffixes = {"results": "xml", "execution": "json", "summary": "json"}

        def relative(name):
            return f"{assessment.output_directory}/{name}.{suffixes[name]}"

        async def publish(name, payload):
            nonlocal bytes_remaining, files_remaining
            if len(payload) > min(limit, bytes_remaining) or files_remaining < 1:
                raise ValueError("output exceeds the collection ceiling")
            ref = await self._publish_artifact(
                request,
                f"{request.job_id}-output-{name}.{suffixes[name]}",
                payload,
            )
            bytes_remaining -= len(payload)
            files_remaining -= 1
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    artifactRef=ref,
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType=(
                        "application/xml" if name == "results" else "application/json"
                    ),
                    relativePath=relative(name),
                    collectionStatus="collected",
                )
            )
            return ref

        def rejected(name, detail):
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    relativePath=relative(name),
                    collectionStatus="rejected",
                    detail=detail,
                )
            )

        execution = None
        try:
            execution = EndpointExecution.model_validate(
                _redact_strings(
                    EndpointExecution.model_validate_json(
                        by_name["execution"]["payload"] or b""
                    ).model_dump(mode="json", by_alias=True)
                )
            )
            if execution.target != assessment.target or execution.content_file not in (
                None,
                assessment.datastream,
            ):
                raise ValueError("endpoint execution differs from admission")
        except (ValueError, TypeError):
            execution = None
        limitations.extend(await self._capture_limitations(request))
        native, native_ref = None, None
        try:
            payload = by_name["results"]["payload"]
            if payload is None:
                raise ValueError("native results unavailable")
            safe = sanitize_results(
                payload, limit, keep_target=assessment.target == "results"
            )
            native = parse_results(safe, limit)
            native_ref = await publish("results", safe)
        except (EndpointResultsError, ValueError, TypeError):
            native = None
            rejected("results", "Native results unavailable or failed checks.")
        if execution is not None:
            try:
                await publish(
                    "execution", execution.model_dump_json(by_alias=True).encode()
                )
            except ValueError:
                limitations.append("execution_artifact_unavailable")
                rejected("execution", "Execution evidence exceeds the output bound.")
        else:
            rejected("execution", "Execution evidence unavailable.")
        summary = summarize(
            assessment,
            execution,
            native,
            native_ref=native_ref,
            limitations=limitations,
        )
        try:
            await publish("summary", summary.model_dump_json(by_alias=True).encode())
        except ValueError:
            rejected("summary", "Endpoint assessment summary exceeds the output bound.")
        return manifest

    async def _collect_service_inventory_outputs(
        self, request: ContainerJobActivityRequest
    ):
        """Retain bounded native observations before deriving trusted coverage."""
        from moonmind.security.service_inventory import (
            MAX_SERVICE_INVENTORY_OUTPUT_BYTES,
            build_service_inventory_plan,
            serialize_service_inventory_execution,
            service_inventory_pinned_identities,
            summarize_service_inventory,
            validate_service_inventory_execution,
            validate_service_inventory_receipt,
        )

        if self._publish is None:
            return []
        spec = request.request.spec
        selection = spec.workload_profile
        plan = build_service_inventory_plan(
            selection.native_network, selection.service_inventory
        )
        # Workload-authored summaries never participate in retention or comparison.
        entries = await asyncio.to_thread(
            self._build_output_entries,
            self._output_root(request),
            [
                output
                for output in spec.outputs
                if output.name == "service-inventory-execution"
            ],
        )
        entry = entries[0]
        manifest = []
        remaining = self._settings.max_output_total_bytes
        files = self._settings.max_output_files

        async def publish(kind, payload):
            nonlocal remaining, files
            name = f"service-inventory-{kind}"
            relative = f"service-inventory/{kind}.json"
            if files < 1 or len(payload) > min(
                remaining, MAX_SERVICE_INVENTORY_OUTPUT_BYTES
            ):
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative,
                        collectionStatus="rejected",
                        detail="Service inventory output exceeds collection bounds.",
                    )
                )
                return None
            ref = await self._publish_artifact(
                request, f"{request.job_id}-output-{name}.json", payload
            )
            if not ref:
                raise RuntimeError("service inventory artifact could not be persisted")
            remaining -= len(payload)
            files -= 1
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    relativePath=relative,
                    artifactRef=ref,
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType="application/json",
                    collectionStatus="collected",
                )
            )
            return ref

        execution = evidence_ref = None
        if entry["payload"] is not None:
            try:
                if len(entry["payload"]) > MAX_SERVICE_INVENTORY_OUTPUT_BYTES:
                    raise ValueError("service inventory exceeds output bound")
                execution = validate_service_inventory_execution(
                    plan, json.loads(entry["payload"])
                )
            except (ValueError, TypeError, KeyError, RecursionError, UnicodeDecodeError):
                manifest.append(
                    ContainerJobArtifact(
                        name="service-inventory-execution",
                        relativePath=entry["relative_path"],
                        collectionStatus="rejected",
                        detail="Service inventory evidence failed validation.",
                    )
                )
            else:
                evidence_ref = await publish(
                    "execution", serialize_service_inventory_execution(plan, execution)
                )
        else:
            manifest.append(
                ContainerJobArtifact(
                    name="service-inventory-execution",
                    relativePath=entry["relative_path"],
                    collectionStatus=entry["status"],
                    detail=entry["detail"],
                )
            )

        pins, attestation_ref = (), None
        receipt_mismatch = False
        job_state = str(request.terminal_state) if request.terminal_state else None
        try:
            resolution = await self._runtime_egress_evidence(request)
        except (RuntimeError, ValueError, OSError):
            resolution = None
        if resolution:
            # Use the existing lease evidence/digest and artifact owners. Bind the
            # collector's admitted plan and terminal state, not runner assertions.
            bound = {
                **resolution,
                "serviceInventoryPlanKey": plan.plan_key,
                "containerJobState": job_state,
            }
            try:
                attestation_ref = await self._publish_artifact(
                    request,
                    f"{request.job_id}-service-inventory-attestation.json",
                    serialize_conformance_evidence(
                        bound, location="service-inventory-attestation"
                    ),
                )
            except (RuntimeError, ValueError, OSError):
                # Auxiliary evidence failure cannot erase already retained progress.
                # No retained attestation means the summary cannot compare absence.
                attestation_ref = None
            if attestation_ref:
                try:
                    pins = service_inventory_pinned_identities(plan, resolution)
                except (ValueError, TypeError, KeyError):
                    pins = ()
                if pins and execution:
                    try:
                        validate_service_inventory_receipt(plan, execution, resolution)
                    except (ValueError, TypeError, KeyError):
                        receipt_mismatch = True
        summary = summarize_service_inventory(
            plan,
            execution if evidence_ref else None,
            evidence_ref or "unavailable",
            pinned_identities=pins,
            attestation_ref=attestation_ref,
            job_state=job_state,
            native_receipt_mismatch=receipt_mismatch,
        )
        await publish("summary", summary.model_dump_json(by_alias=True).encode())
        return manifest

    async def _collect_dns_assessment_outputs(self, request: ContainerJobActivityRequest):
        """Recompute DNS artifacts from the persisted deployment-resolved invocation."""
        from moonmind.security.dns_assessments import (
            DNS_RUNNER_MODULE,
            decode_dns_query_plan,
            serialize_dns_artifacts,
            validate_dns_execution,
        )

        if self._publish is None:
            return []
        spec = request.request.spec
        # The persisted command is rendered by admission, never supplied by the
        # runner. Do not switch historical resolver identity on a config update.
        if spec.entrypoint != ["python"] or spec.command[:3] != [
            "-I",
            "-m",
            DNS_RUNNER_MODULE,
        ]:
            raise ValueError("DNS collection requires its fixed admitted invocation")
        plan = decode_dns_query_plan(spec.command[3:])
        if plan.assessment != spec.workload_profile.dns_assessment:
            raise ValueError("DNS invocation differs from admitted selection")
        entries = await asyncio.to_thread(
            self._build_output_entries,
            self._output_root(request),
            [output for output in spec.outputs if output.name == "execution"],
        )
        if len(entries) != 1:
            raise ValueError("DNS execution output is unavailable")
        entry = entries[0]
        manifest = []

        def rejected(name, detail, status="rejected"):
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    relativePath=f"dns-assessment/{name}.json",
                    collectionStatus=status,
                    detail=detail,
                )
            )

        if entry["payload"] is None:
            rejected("execution", entry["detail"], entry["status"])
            return manifest
        try:
            if len(entry["payload"]) > plan.assessment.max_output_bytes:
                raise ValueError("DNS execution exceeds admitted output budget")
            execution = validate_dns_execution(plan, json.loads(entry["payload"]))
            if str(request.terminal_state) != "succeeded":
                # Retain completed answers on failure/cancellation; a container
                # that did not finish cannot assert complete job coverage.
                execution = execution.model_copy(
                    update={
                        "stop_reason": "canceled"
                        if str(request.terminal_state) == "canceled"
                        else "failed",
                        "finished_at": execution.checkpoint_at,
                        "observations": tuple(
                            row.model_copy(update={"transport_outcome": "interrupted"})
                            if row.transport_outcome == "in_flight"
                            else row
                            for row in execution.observations
                        ),
                    }
                )
            bodies = serialize_dns_artifacts(plan, execution, "execution.json")
        except (ValueError, TypeError, KeyError, RecursionError, UnicodeDecodeError):
            rejected(
                "execution", "DNS evidence failed admitted plan or semantic validation."
            )
            return manifest
        remaining = min(
            self._settings.max_output_total_bytes, plan.assessment.max_output_bytes
        )
        files = self._settings.max_output_files

        async def publish(name, body):
            nonlocal remaining, files
            if len(body) > remaining or files < 1:
                rejected(name, "DNS output exceeds collection bounds.")
                return None
            ref = await self._publish_artifact(
                request, f"{request.job_id}-output-{name}.json", body
            )
            if not ref:
                raise RuntimeError("DNS artifact could not be persisted")
            remaining -= len(body)
            files -= 1
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    relativePath=f"dns-assessment/{name}.json",
                    artifactRef=ref,
                    sizeBytes=len(body),
                    sha256=hashlib.sha256(body).hexdigest(),
                    mediaType="application/json",
                    collectionStatus="collected",
                )
            )
            return ref

        native_ref = await publish("execution", bodies["execution.json"])
        if native_ref:
            try:
                # The retained reference is larger than the runner-local name;
                # apply the original combined limit again, preserving native
                # progress even when the summary cannot fit.
                bodies = serialize_dns_artifacts(plan, execution, native_ref)
            except ValueError:
                rejected("summary", "DNS summary exceeds original combined output budget.")
            else:
                await publish("summary", bodies["summary.json"])
        return manifest

    async def _collect_tls_assessment_outputs(self, request: ContainerJobActivityRequest):
        """Retain checked per-probe evidence before the existing cleanup owner runs."""
        from moonmind.security.tls_assessments import (
            summarize_tls_assessment,
            validate_tls_execution,
        )

        if self._publish is None:
            return []
        spec = request.request.spec
        assessment = spec.tls_assessment
        # The summary is worker-generated, never accepted from the workload.
        entries = await asyncio.to_thread(
            self._build_output_entries,
            self._output_root(request),
            [o for o in spec.outputs if o.name == "execution"],
        )
        entry = entries[0]
        manifest = []
        remaining = self._settings.max_output_total_bytes
        files = self._settings.max_output_files

        async def publish(name, payload):
            nonlocal remaining, files
            relative = f"{assessment.output_directory}/{name}.json"
            if len(payload) > min(remaining, 8 * 1024 * 1024) or files < 1:
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative,
                        collectionStatus="rejected",
                        detail="TLS output exceeds collection bounds.",
                    )
                )
                return None
            ref = await self._publish_artifact(
                request, f"{request.job_id}-output-{name}.json", payload
            )
            remaining -= len(payload)
            files -= 1
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    relativePath=relative,
                    artifactRef=ref,
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType="application/json",
                    collectionStatus="collected",
                )
            )
            return ref

        execution, evidence_ref, limitations = {}, None, []
        if entry["payload"] is not None:
            try:
                execution = validate_tls_execution(assessment, json.loads(entry["payload"]))
            except (ValueError, TypeError, KeyError, RecursionError, UnicodeDecodeError):
                limitations.append("invalid_execution_evidence")
                manifest.append(
                    ContainerJobArtifact(
                        name="execution",
                        relativePath=entry["relative_path"],
                        collectionStatus="rejected",
                        detail="TLS evidence failed validation.",
                    )
                )
            else:
                evidence_ref = await publish(
                    "execution", json.dumps(execution, sort_keys=True).encode()
                )
        else:
            manifest.append(
                ContainerJobArtifact(
                    name="execution",
                    relativePath=entry["relative_path"],
                    collectionStatus=entry["status"],
                    detail=entry["detail"],
                )
            )
            limitations.append("missing_execution_evidence")
        try:
            resolution = await self._runtime_egress_evidence(request) or {}
        except (RuntimeError, ValueError, OSError):
            resolution = {}
            limitations.append("egress_attestation_unavailable")
        if resolution.get("resolution") != "validated_pinned_job_snapshot":
            limitations.append("pinned_resolution_unverified")
        if resolution.get("coverage") != "complete":
            limitations.append("egress_coverage_incomplete")
        if str(request.terminal_state) != "succeeded":
            limitations.append(f"container_job_{request.terminal_state or 'failed'}")
        if not evidence_ref:
            limitations.append("execution_artifact_unavailable")
        summary = summarize_tls_assessment(
            assessment, execution, evidence_ref or "unavailable", resolution=resolution
        )
        if limitations:
            summary.status = "partial"
            summary.limitations = sorted(set(summary.limitations + limitations))
        await publish("summary", summary.model_dump_json(by_alias=True).encode())
        return manifest

    async def _collect_network_config_outputs(
        self, request: ContainerJobActivityRequest
    ):
        """Publish sanitized exports, the analyzer's answers and their summary.

        The exports are sanitized again from the captured inputs rather than
        read back from the analyzer's writable directory, and the summary is
        worker-generated, never accepted from the workload.
        """

        if self._publish is None:
            return []
        spec = request.request.spec
        settings = spec.network_config_assessment
        raw = await asyncio.to_thread(self._network_exports, request)
        prepared = prepare_network_exports(settings, raw)
        manifest = []
        remaining = self._settings.max_output_total_bytes
        files = self._settings.max_output_files

        async def publish(name, relative, payload, media_type, limit):
            nonlocal remaining, files
            if len(payload) > min(remaining, limit) or files < 1:
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative,
                        collectionStatus="rejected",
                        detail="Network configuration output exceeds collection bounds.",
                    )
                )
                return None
            suffix = ".json" if media_type == "application/json" else ".txt"
            ref = await self._publish_artifact(
                request, f"{request.job_id}-output-{name}{suffix}", payload
            )
            remaining -= len(payload)
            files -= 1
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    relativePath=relative,
                    artifactRef=ref,
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType=media_type,
                    collectionStatus="collected",
                )
            )
            return ref

        sanitized_refs = {}
        for index, export in enumerate(settings.exports):
            body = prepared.sanitized.get(export.file_name)
            if body is None:
                continue
            ref = await publish(
                f"export-{index}",
                f"{settings.output_directory}/snapshot/{export.file_name}",
                body,
                "text/plain",
                settings.max_input_bytes,
            )
            if ref:
                sanitized_refs[export.file_name] = ref
        entry = (
            await asyncio.to_thread(
                self._build_output_entries,
                self._output_root(request),
                list(spec.outputs),
            )
        )[0]
        native, native_ref = None, None
        if entry["payload"] is not None:
            try:
                native = _redact_strings(json.loads(entry["payload"]))
                if not isinstance(native, dict):
                    raise ValueError("analyzer answers are not an object")
            except (ValueError, TypeError, RecursionError, UnicodeDecodeError):
                native = None
                manifest.append(
                    ContainerJobArtifact(
                        name="native",
                        relativePath=entry["relative_path"],
                        collectionStatus="rejected",
                        detail="Analyzer answers failed validation.",
                    )
                )
            else:
                native_ref = await publish(
                    "native",
                    entry["relative_path"],
                    json.dumps(native, sort_keys=True).encode(),
                    "application/json",
                    8 * 1024 * 1024,
                )
                if native_ref is None:
                    native = None
        else:
            manifest.append(
                ContainerJobArtifact(
                    name="native",
                    relativePath=entry["relative_path"],
                    collectionStatus=entry["status"],
                    detail=entry["detail"],
                )
            )
        summary = summarize_network_config(
            settings,
            prepared,
            native,
            native_ref=native_ref or "unavailable",
            sanitized_refs=sanitized_refs,
        )
        await publish(
            "summary",
            f"{settings.output_directory}/summary.json",
            summary.model_dump_json(by_alias=True).encode(),
            "application/json",
            8 * 1024 * 1024,
        )
        return manifest

    async def _collect_web_assessment_outputs(
        self, request: ContainerJobActivityRequest
    ):
        """Sanitize ZAP's native evidence and publish it with its summary.

        Reads whatever exists, so a timeout or cancellation during active
        testing still publishes the passive phase. The identity secret leaves
        the container's mount but stays worker-only until cleanup, so this
        and any retried publication scrub every copy.
        """
        storage = self._attachment_storage(request)
        secrets: list[str] = []
        if storage is not None:
            secret = await asyncio.to_thread(
                attachments.retire_credential, storage, "secret"
            )
            if secret:
                secrets.append(secret)
        if self._publish is None:
            return []
        spec = request.request.spec
        web = spec.web_assessment
        entries = await asyncio.to_thread(
            self._build_output_entries, self._output_root(request), list(spec.outputs)
        )
        payloads = {e["name"]: e["payload"] for e in entries}
        manifest: list[ContainerJobArtifact] = []
        bytes_remaining = self._settings.max_output_total_bytes
        files_remaining = self._settings.max_output_files
        limit = web.max_report_bytes

        async def publish(name, payload, *, media_type, relative_path):
            nonlocal bytes_remaining, files_remaining
            if len(payload) > min(limit, bytes_remaining) or files_remaining < 1:
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative_path,
                        collectionStatus="rejected",
                        detail="Output exceeds the collection ceiling.",
                    )
                )
                return None
            suffix = os.path.splitext(relative_path)[1]
            ref = await self._publish_artifact(
                request, f"{request.job_id}-output-{name}{suffix}", payload
            )
            bytes_remaining -= len(payload)
            files_remaining -= 1
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    artifactRef=ref,
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType=media_type,
                    relativePath=relative_path,
                    collectionStatus="collected",
                )
            )
            return ref

        limitations: list[str] = []
        refs: dict[str, str | None] = dict.fromkeys(WEB_OUTPUT_FILES)
        safe: dict[str, bytes | None] = dict.fromkeys(WEB_OUTPUT_FILES)
        for output in spec.outputs:
            name, relative = output.name, output.relative_path
            payload = payloads.get(name)
            if payload is None:
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative,
                        collectionStatus="missing",
                        detail="ZAP did not produce this output.",
                    )
                )
                continue
            sanitize = (
                sanitize_report if relative.endswith(".json") else sanitize_messages
            )
            try:
                safe[name] = sanitize(payload, secrets, limit)
            except WebEvidenceError as exc:
                limitations.append(f"{name}_{exc}")
                safe[name] = None
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative,
                        collectionStatus="rejected",
                        detail="Native evidence is malformed or exceeds its bound.",
                    )
                )
                continue
            refs[name] = await publish(
                name, safe[name], media_type="application/json", relative_path=relative
            )
        plan_ref = await publish(
            "plan",
            render_web_assessment_plan(web),
            media_type="application/yaml",
            relative_path=f"{web.output_directory}/plan.yaml",
        )
        summary = summarize_web_assessment(
            web,
            report=safe["report"],
            messages=safe["messages"],
            passive_report=safe["passive-report"],
            passive_messages=safe["passive-messages"],
            exit_code=request.exit_code,
            terminal_state=str(request.terminal_state or "failed"),
            native_ref=refs["report"] or refs["passive-report"],
            messages_ref=refs["messages"] or refs["passive-messages"],
            plan_ref=plan_ref,
            limitations=limitations,
        )
        await publish(
            "summary",
            summary.model_dump_json(by_alias=True).encode(),
            media_type="application/json",
            relative_path=f"{web.output_directory}/summary.json",
        )
        return manifest

    async def _collect_cloud_assessment_outputs(
        self, request: ContainerJobActivityRequest, delivered: Sequence[str]
    ) -> list[ContainerJobArtifact]:
        """Publish Prowler's native OCSF and log with a cloud-posture summary.

        Reads whatever exists, so a timeout, cancellation or failed run still
        publishes its usable records, classified as incomplete. Every
        delivered session value is redacted, also on a publication retry.
        """
        if self._publish is None:
            return []
        spec = request.request.spec
        cloud = spec.cloud_assessment
        entries = await asyncio.to_thread(
            self._build_output_entries, self._output_root(request), list(spec.outputs)
        )
        manifest: list[ContainerJobArtifact] = []
        limitations: list[str] = []
        bodies: dict[str, bytes | None] = {}
        refs: dict[str, str | None] = {}
        for entry in entries:
            name, relative = entry["name"], entry["relative_path"]
            payload = entry["payload"]
            bodies[name] = refs[name] = None
            if payload is None:
                missing = entry["status"] == ArtifactCollectionStatus.MISSING
                if not missing:
                    limitations.append(f"{name}_exceeds_limit")
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative,
                        collectionStatus=entry["status"],
                        detail=(
                            "Prowler did not produce this output."
                            if missing
                            else entry["detail"]
                        ),
                    )
                )
                continue
            payload = _without_delivered(payload, None, delivered)
            status = ArtifactCollectionStatus.COLLECTED
            if name == "log":
                # Free-text provider messages; only a bounded, redacted tail.
                payload = redact_sensitive_text(
                    payload.decode("utf-8", errors="replace")
                ).encode("utf-8")
                bodies[name] = payload
                if len(payload) > cloud.max_report_bytes:
                    payload = payload[-cloud.max_report_bytes :]
                    status = ArtifactCollectionStatus.TRUNCATED
                media_type = "text/plain"
            elif len(payload) > cloud.max_report_bytes:
                limitations.append("report_exceeds_limit")
                manifest.append(
                    ContainerJobArtifact(
                        name=name,
                        relativePath=relative,
                        collectionStatus=ArtifactCollectionStatus.REJECTED,
                        detail="Native report exceeds the admitted bound.",
                    )
                )
                continue
            else:
                try:
                    try:
                        native = json.loads(payload)
                    except (ValueError, RecursionError):
                        native, problem = parse_cloud_report(payload)
                        if problem:
                            limitations.append(problem)
                        if not native or problem != "report_truncated":
                            raise ValueError(
                                "native report has no complete records"
                            ) from None
                        # Reuse the OCSF owner's complete-prefix recovery. Never
                        # publish the incomplete tail, but keep its sole local
                        # copy through the existing truncated-output lifecycle.
                        status = ArtifactCollectionStatus.TRUNCATED
                        limitations.append("incomplete_native_tail_withheld")
                    sanitized = _redact_strings(redact_sensitive_payload(native))
                    if sanitized != native:
                        limitations.append("credential_shaped_text_redacted")
                    if (
                        sanitized != native
                        or status == ArtifactCollectionStatus.TRUNCATED
                    ):
                        payload = json.dumps(sanitized, ensure_ascii=False).encode("utf-8")
                    if len(payload) > cloud.max_report_bytes:
                        raise ValueError("sanitized report exceeds admission")
                except (ValueError, TypeError, RecursionError):
                    limitations.append("report_sanitization_failed")
                    manifest.append(
                        ContainerJobArtifact(
                            name=name, relativePath=relative,
                            collectionStatus=ArtifactCollectionStatus.REJECTED,
                            detail="Native report could not be safely retained.",
                        )
                    )
                    continue
                bodies[name] = payload
                media_type = "application/json"
            suffix = os.path.splitext(relative)[1]
            refs[name] = await self._publish_artifact(
                request, f"{request.job_id}-output-{name}{suffix}", payload
            )
            manifest.append(
                ContainerJobArtifact(
                    name=name,
                    artifactRef=refs[name],
                    sizeBytes=len(payload),
                    sha256=hashlib.sha256(payload).hexdigest(),
                    mediaType=media_type,
                    relativePath=relative,
                    collectionStatus=status,
                )
            )
        observed = request.image_observation
        summary = summarize_cloud_assessment(
            cloud,
            image=CloudImage(
                sourceRef=spec.image_source_ref,
                requestedReference=observed.requested_reference if observed else None,
                resolvedRef=(
                    observed.resolved_digest
                    if observed and observed.resolved_digest
                    else request.resolved_image_ref
                ),
            ),
            report=bodies.get("report"),
            log=bodies.get("log"),
            exit_code=request.exit_code,
            terminal_state=getattr(
                request.terminal_state, "value", request.terminal_state or "failed"
            ),
            native_ref=refs.get("report"),
            log_ref=refs.get("log"),
            started_at=request.started_at.isoformat() if request.started_at else None,
            finished_at=(
                request.finished_at.isoformat() if request.finished_at else None
            ),
            limitations=limitations,
        )
        body = summary.model_dump_json(by_alias=True).encode()
        relative = f"{cloud.output_directory}/summary.json"
        ref = await self._publish_artifact(
            request, f"{request.job_id}-output-summary.json", body
        )
        manifest.append(
            ContainerJobArtifact(
                name="summary",
                artifactRef=ref,
                sizeBytes=len(body),
                sha256=hashlib.sha256(body).hexdigest(),
                mediaType="application/json",
                relativePath=relative,
                collectionStatus=ArtifactCollectionStatus.COLLECTED,
            )
        )
        return manifest

    async def _capture_limitations(
        self, request: ContainerJobActivityRequest
    ) -> list[str]:
        """Scanner limitations for entries capture left out of the snapshot.

        The scanner reads only the captured copy, so it cannot observe what
        capture omitted; without these an incomplete snapshot would yield a
        complete security result.
        """

        storage = self._attachment_storage(request)
        if storage is None:
            return []
        captured = await asyncio.to_thread(attachments.load_manifest, storage)
        inputs = (captured or {}).get("inputs") or {}
        recorded = {
            item
            for entry in inputs.values()
            for item in (entry.get("coverage") or {}).get("limitations", ())
        }
        return [
            scanner
            for capture, scanner in _CAPTURE_SCANNER_LIMITATIONS.items()
            if capture in recorded
        ]

    async def _publish_output_manifest(
        self,
        request: ContainerJobActivityRequest,
        manifest: list[ContainerJobArtifact],
    ) -> str | None:
        if self._publish is None or not manifest:
            return None
        collected = any(
            item.collection_status == ArtifactCollectionStatus.COLLECTED
            for item in manifest
        )
        page = ContainerJobArtifactPage(
            jobId=request.job_id,
            artifacts=manifest,
            publication=AuxiliaryOutcome(
                state="succeeded" if collected else "failed"
            ),
        )
        data = redact_sensitive_text(
            page.model_dump_json(by_alias=True, exclude_none=True)
        ).encode("utf-8")
        return await self._publish_artifact(
            request, f"{request.job_id}-artifacts.json", data
        )

    async def _publish_runtime_diagnostics(
        self,
        request: ContainerJobActivityRequest,
        *,
        logs_ref: str | None,
        stdout_ref: str | None,
        stderr_ref: str | None,
        manifest: list[ContainerJobArtifact],
    ) -> str | None:
        if self._publish is None:
            return None
        # Egress evidence is auxiliary diagnostic collection performed after the
        # logs and output artifacts have already been uploaded. If the gateway,
        # its access log, or the workload attachment cannot be inspected, isolate
        # that failure into the diagnostics body rather than letting it propagate
        # and discard the already-published primary terminal evidence.
        egress_evidence: dict | None
        egress_error: str | None = None
        try:
            egress_evidence = await self._runtime_egress_evidence(request)
        except Exception as exc:
            egress_evidence = None
            egress_error = str(exc)[:512] or type(exc).__name__
        diagnostics = {
            "jobId": request.job_id,
            "requestedResources": request.request.spec.resources.model_dump(
                by_alias=True, exclude_none=True
            ),
            "resolvedResources": (
                request.resolved_resources.model_dump(by_alias=True, exclude_none=True)
                if request.resolved_resources
                else None
            ),
            "contractVersion": "v1",
            "terminalState": getattr(
                request.terminal_state, "value", request.terminal_state
            ),
            "exitCode": request.exit_code,
            "failureClass": getattr(
                request.failure_class, "value", request.failure_class
            ),
            "message": (
                WITHHELD_LOG
                if _withholds_console(request.request.spec) and request.message
                else request.message
            ),
            "startedAt": request.started_at.isoformat() if request.started_at else None,
            "finishedAt": (
                request.finished_at.isoformat() if request.finished_at else None
            ),
            "durationMs": request.duration_ms,
            "backendRef": self._backend_ref,
            "imageSourceRef": request.request.spec.image_source_ref,
            "image": (
                request.image_observation.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                )
                if request.image_observation is not None
                else None
            ),
            "resolvedCacheRefs": list(request.resolved_cache_refs),
            "cacheObservations": [o.model_dump(mode="json", by_alias=True) for o in request.cache_observations],
            "logsRef": logs_ref,
            "stdoutRef": stdout_ref,
            "stderrRef": stderr_ref,
            "outputs": [
                item.model_dump(mode="json", by_alias=True, exclude_none=True)
                for item in manifest
            ],
        }
        storage = self._attachment_storage(request)
        if storage is not None:
            # The captured identity and coverage of every input, so evidence
            # names exactly what the job examined (absent when the job ended
            # before capture).
            captured = await asyncio.to_thread(attachments.load_manifest, storage)
            diagnostics["inputAttachments"] = (captured or {}).get("inputs")
            # Value-free issuance record: account, state, expiry, renewals,
            # uncertain issuances and the issuer's original failure code.
            lease = await asyncio.to_thread(attachments.load_workload_lease, storage)
            if lease:
                diagnostics["workloadCredentials"] = lease.get("sessions")
        if egress_evidence is not None:
            egress_evidence["launchAttestationRef"] = (
                request.egress_attestation_ref
            )
            diagnostics["egressEvidence"] = egress_evidence
        elif egress_error is not None:
            # Record the auxiliary failure without discarding the primary refs.
            diagnostics["egressEvidence"] = {
                "state": "unavailable",
                "error": egress_error,
                "launchAttestationRef": request.egress_attestation_ref,
                **({"profileRef": request.request.spec.egress_policy_ref, "coverage": "partial", "limitations": ["network_evidence_unavailable"]} if request.request.spec.egress_policy_ref else {}),
            }
        if request.egress_denial_observation is not None:
            # This artifact records a past, attested observation. Keep it even
            # when current attestation fails; it never certifies current scope.
            network = diagnostics.setdefault("egressEvidence", {})
            network["retainedDenialObservation"] = (
                request.egress_denial_observation.model_dump(by_alias=True)
            )
            network["deniedConnectionCount"] = max(
                network.get("deniedConnectionCount", 0),
                request.egress_denial_observation.denied_connection_count,
            )
            network["coverage"] = "partial"
            limitations = network.setdefault("limitations", [])
            if "required_network_scope_denied" not in limitations:
                limitations.append("required_network_scope_denied")
        # Preserve the typed, value-free issuance receipt and JSON structure;
        # text assignment redaction of serialized objects corrupts this record.
        data = json.dumps(
            redact_sensitive_payload(diagnostics),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return await self._publish_artifact(
            request, f"{request.job_id}-diagnostics.json", data
        )

    async def _runtime_egress_evidence(
        self, request: ContainerJobActivityRequest
    ) -> dict | None:
        """Observe bounded denial and attachment evidence before cleanup."""

        # Only an actual container reference proves a container exists to
        # inspect; a deterministic name would make ``docker inspect`` report a
        # missing container as drifted network evidence.
        scoped = self._scoped_lease(request)
        if scoped is not None and request.container_ref is not None:
            try:
                evidence = await scoped.attest(
                    workload=True, expected_image=request.resolved_image_ref,
                    started_at=request.started_at, finished_at=request.finished_at,
                )
            except Exception:
                if scoped.native_selection is None:
                    raise
                evidence = await scoped.terminal_evidence()
            return self._safe_scoped_evidence(evidence)
        if request.request.spec.network_mode == "service" and request.container_ref is not None:
            _, evidence = await self._service_evidence(request, workload=True)
            return evidence
        if (
            request.request.spec.network_mode != "bridge"
            or request.container_ref is None
        ):
            return None
        ref = request.container_ref
        # Inspect the complete network map, not just the approved network. If
        # daemon state drifted or another trusted client attached a second
        # network, indexing only the approved network would still return a valid
        # IP and let terminal evidence claim restricted egress while the workload
        # holds a direct bypass route. Require the approved network to be the sole
        # attachment before emitting passing evidence.
        code, stdout, _ = await self._runner(
            (
                "inspect",
                "--format",
                "{{json .NetworkSettings.Networks}}",
                ref,
            )
        )
        if code or not stdout.strip():
            raise RuntimeError("restricted-egress attachment evidence is unavailable")
        try:
            networks = json.loads(stdout.decode(errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError(
                "restricted-egress attachment evidence is malformed"
            ) from exc
        if not isinstance(networks, dict) or set(networks) != {
            DEFAULT_EGRESS_PROFILE.network_ref
        }:
            raise RuntimeError(
                "restricted-egress attachment is not the sole approved network"
            )
        client_address = str(
            (networks[DEFAULT_EGRESS_PROFILE.network_ref] or {}).get("IPAddress") or ""
        ).strip()
        if not client_address:
            raise RuntimeError("restricted-egress attachment evidence is unavailable")
        code, access_log, _ = await self._runner(
            (
                "exec",
                DEFAULT_EGRESS_PROFILE.gateway_ref,
                "cat",
                "/var/log/squid/access.log",
            )
        )
        if code:
            raise RuntimeError("restricted-egress denial evidence is unavailable")
        # Scope denials to this launch by client address and, when known, the
        # container start/finish interval so a reused bridge IP cannot attribute
        # a prior holder's denials from the gateway log to this job. The complete
        # log is scanned so older in-lifetime denials cannot fall outside a tail;
        # only the bounded normalized sample below enters durable evidence.
        denial_diagnostics = bounded_denial_diagnostics(
            access_log,
            client_address=client_address,
            started_at=request.started_at,
            finished_at=request.finished_at,
        )
        # The retained diagnostic sample is capped; count denials independently so
        # terminal evidence does not underreport traffic above the cap.
        denied_count = denied_connection_count(
            access_log,
            client_address=client_address,
            started_at=request.started_at,
            finished_at=request.finished_at,
        )
        return {
            "profileRef": DEFAULT_EGRESS_PROFILE.ref,
            "profileDigest": DEFAULT_EGRESS_PROFILE.digest,
            "networkRef": DEFAULT_EGRESS_PROFILE.network_ref,
            "gatewayRef": DEFAULT_EGRESS_PROFILE.gateway_ref,
            "attachmentIdentity": ref,
            "attachmentAddressDigest": "sha256:"
            + hashlib.sha256(client_address.encode()).hexdigest(),
            "deniedConnectionCount": denied_count,
            "denialDiagnostics": list(denial_diagnostics),
        }

    async def _persist_live_events_journal(
        self, request: ContainerJobActivityRequest
    ) -> str | None:
        """Persist the live spool as the durable terminal log fallback (#3258).

        Active jobs are followed through the live spool; terminal jobs are
        reconstructed from this durable journal without the container or the
        live stream.
        """

        if self._publish is None:
            return None
        spool_dir = self._live_spool_dir(request)
        if spool_dir is None:
            return None
        spool_path = spool_dir / "live_streams.spool"
        try:
            if not spool_path.is_file() or spool_path.stat().st_size <= 0:
                return None
            data = spool_path.read_bytes()
        except OSError:
            return None
        ref = await self._publish_artifact(
            request, f"{request.job_id}-{_LIVE_EVENTS_JOURNAL_NAME}", data
        )
        # The durable journal is authoritative once publication succeeds.
        shutil.rmtree(spool_dir, ignore_errors=True)
        return ref

    async def project_status(self, request: ContainerJobActivityRequest):
        if self._write_projection is None:
            raise RuntimeError("durable container-job projection writer is unavailable")
        await self._write_projection(request)
        return ContainerJobActivityResult(terminalState=request.terminal_state)

    async def repair_projection(self, request: ContainerJobActivityRequest):
        return await self.project_status(request)

    async def _release_attachments(
        self,
        request: ContainerJobActivityRequest,
        storage: attachments.JobAttachmentStorage,
    ) -> None:
        """Remove job-owned storage without losing the only copy of evidence.

        Nothing is removed while the job's container may still use it. Outputs
        stay retained unless terminal evidence was published, so a failed or
        interrupted publication leaves them recoverable.
        """

        ref = request.container_ref or self._name(request)
        if await self._owned_ownership_label(ref) is not None:
            raise attachments.AttachmentStorageError(
                "job container still exists; attachment storage retained"
            )
        published = (
            request.publication is not None
            and request.publication.state == "succeeded"
        )
        released = await asyncio.to_thread(
            attachments.release,
            storage,
            ownership_token=request.ownership_token,
            retain_outputs=not published,
        )
        if released == "outputs_retained":
            raise attachments.AttachmentStorageError(
                "unpublished job outputs retained for recovery"
            )

    async def cleanup(self, request: ContainerJobActivityRequest):
        # Deterministic, job-owned removal of any ephemeral registry auth. This
        # runs on success, failure, cancellation, timeout, and orphan
        # reconciliation, so credential material never outlives the job. A
        # cleanup failure is reported through the workflow's separate cleanup
        # auxiliary outcome and never rewrites the primary workload result.
        auth_dir = self._auth_dir(request)
        cleanup_succeeded = True
        failure_code: str | None = None
        # Retry the credential removal in-Activity for transient OSErrors before
        # surrendering. Reporting cleanupSucceeded=false returns the Activity
        # normally (to still publish durable lifecycle evidence), which suppresses
        # the workflow's configured cleanup retries; a bounded inner retry keeps a
        # transient filesystem error from leaving registry credentials on disk.
        for attempt in range(_CREDENTIAL_CLEANUP_ATTEMPTS):
            try:
                self._remove_auth_dir(auth_dir, best_effort=False)
                cleanup_succeeded = True
                failure_code = None
                break
            except OSError:
                cleanup_succeeded = False
                failure_code = "credential_cleanup_failed"
                if attempt + 1 < _CREDENTIAL_CLEANUP_ATTEMPTS:
                    await asyncio.sleep(_CREDENTIAL_CLEANUP_BACKOFF_SECONDS)

        storage = self._attachment_storage(request)
        if storage is not None:
            try:
                await asyncio.to_thread(
                    attachments.remove_workload_credentials, storage
                )
            except OSError:
                cleanup_succeeded = False
                failure_code = "credential_cleanup_failed"
            try:
                await self._release_attachments(request, storage)
            except (
                ContainerJobBackendError,
                attachments.AttachmentStorageError,
                OSError,
            ):
                cleanup_succeeded = False
                failure_code = failure_code or "attachment_storage_retained"

        diagnostics_ref = None
        native_final_ref = None
        scoped = (
            ScopedEgressLease(
                self._runner,
                None,
                ownership=request.ownership_token,
                job_id=request.job_id,
                workload_ref=request.container_ref or self._name(request),
                native_selection=(
                    request.request.spec.workload_profile.native_network
                    if request.request.spec.workload_profile
                    else None
                ),
                native_connect_timeout_seconds=(
                    request.request.spec.workload_profile.service_inventory.connect_timeout_seconds
                    if request.request.spec.workload_profile is not None
                    and request.request.spec.workload_profile.service_inventory is not None
                    else None
                ),
            )
            if request.request.spec.egress_policy_ref
            else None
        )
        if scoped is not None:
            try:
                if scoped.native_selection is not None:
                    await scoped.stop_native()
                    retained = (
                        await self._reconcile_evidence(
                            request, f"{request.job_id}-native-egress-final.json"
                        )
                        if self._reconcile_evidence is not None
                        else None
                    )
                    if retained is not None:
                        native_final_ref, payload = retained
                        if len(payload) > 1048576:
                            raise RuntimeError(
                                "native final receipt exceeds evidence bound"
                            )
                        final_evidence = json.loads(payload)
                        scoped.validate_final_receipt(final_evidence)
                        if (
                            final_evidence.get("profileRef")
                            != request.request.spec.egress_policy_ref
                        ):
                            raise RuntimeError("native final receipt policy mismatch")
                    else:
                        final_evidence = await scoped.terminal_evidence()
                        native_final_ref = await self._publish_scoped_egress(
                            request,
                            final_evidence,
                            suffix="native-egress-final",
                        )
                    if (
                        "nativeNetwork" not in final_evidence
                        and "nativeNoUseWitness" not in final_evidence
                    ):
                        # Publishing a read failure is not retaining the counters.
                        # Preserve the stopped owner and volume for recovery.
                        raise RuntimeError("native final counters were not retained")
                await scoped.cleanup()
            except Exception:
                cleanup_succeeded = False
                failure_code = failure_code or "scoped_attachment_cleanup_failed"
        if request.request.spec.network_mode in {"bridge", "service"}:
            # remove_container runs immediately before cleanup. Observe that no
            # job-owned attachment remains rather than turning an attempted
            # delete into terminal evidence. Filters are ownership scoped, so
            # this check neither discovers nor mutates another job's resource.
            code, stdout, _ = await self._runner(
                (
                    "ps",
                    "-aq",
                    "--filter",
                    f"label={LABEL_CONTAINER_JOB}={request.job_id}",
                    "--filter",
                    f"label={LABEL_OWNERSHIP}={request.ownership_token}",
                )
            )
            if code or stdout.strip():
                cleanup_succeeded = False
                failure_code = failure_code or "attachment_still_present"
            if self._publish is None:
                raise RuntimeError(
                    "restricted-egress lifecycle evidence publisher is unavailable"
                )
            profile_ref = (
                request.request.spec.egress_policy_ref
                or request.request.spec.service_ref
                or DEFAULT_EGRESS_PROFILE.ref
            )
            lifecycle = {
                "schemaVersion": 1,
                **({"nativeEgressFinalRef": native_final_ref} if native_final_ref else {}),
                "profileRef": profile_ref,
                **(
                    {}
                    if scoped or request.request.spec.network_mode == "service"
                    else {"profileDigest": DEFAULT_EGRESS_PROFILE.digest}
                ),
                "workloadAttachmentIdentity": request.container_ref
                or self._name(request),
                "runtimeDiagnosticsRef": (
                    request.publication.diagnostics_ref
                    if request.publication is not None
                    else None
                ),
                "launchAttestationRef": request.egress_attestation_ref,
                **(
                    {
                        "retainedDenialObservation": request.egress_denial_observation.model_dump(
                            by_alias=True
                        )
                    }
                    if request.egress_denial_observation is not None
                    else {}
                ),
                "reconciliationResult": (
                    "succeeded" if not (code or stdout.strip()) else "failed"
                ),
                "cleanupResult": "succeeded" if cleanup_succeeded else "failed",
            }
            if failure_code is not None:
                lifecycle["failureCode"] = failure_code
            diagnostics_ref = await self._publish(
                request,
                f"{request.job_id}-egress-lifecycle.json",
                serialize_conformance_evidence(
                    lifecycle, location="egress-lifecycle"
                ),
            )
        return ContainerJobActivityResult(
            diagnosticsRef=diagnostics_ref,
            cleanupSucceeded=cleanup_succeeded,
        )
