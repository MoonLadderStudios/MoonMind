"""Canonical, backend-neutral container-job contracts (MoonMind#3252)."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import PurePosixPath
from enum import StrEnum
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from moonmind.provider_profiles.template_renderer import SENSITIVE_ENVIRONMENT_KEY_PATTERN
from moonmind.schemas.repository_scanner_models import (
    CloudAssessment,
    EndpointAssessment,
    FeedRefresh,
    ImageAssessment,
    NetworkConfigAssessment,
    RepositoryScan,
    TLSAssessment,
    WebAssessment,
)
from moonmind.schemas.workload_models import (
    WorkloadGpuCapability,
    WorkloadGpuRequest,
    WorkloadGpuRequestError,
    WorkloadGpuVendor,
    parse_size_bytes,
)
from moonmind.schemas.workspace_locator_models import (
    ExternalStateLocator,
    ManagedWorkspaceLocator,
    SandboxWorkspaceLocator,
    WorkspaceLocator,
)
from moonmind.security.dns_assessments import DNSAssessment
from moonmind.security.native_network import NativeNetworkSelection
from moonmind.security.service_inventory import ServiceInventoryOptions
from moonmind.utils.logging import redact_sensitive_text

CONTAINER_JOB_CONTRACT_VERSION = "v1"
MAX_TEMPORAL_PAYLOAD_BYTES = 64 * 1024
MAX_LOG_PAGE_ENTRIES = 500
MAX_ARTIFACT_PAGE_ENTRIES = 200
_JOB_ID = re.compile(r"^container-job:[0-9a-f]{32}$")
_FORBIDDEN_KEYS = {
    "dockerhost", "dockerurl", "socketpath", "tlspath", "hostpath", "sourcepath",
    "privileged", "devices", "pidmode", "ipcmode", "utsmode", "usernsmode",
    "label", "labels", "ownershiplabel", "registrycredentials",
}


def _validate_job_id(value: str) -> str:
    if not _JOB_ID.fullmatch(value):
        raise ValueError("jobId must be a container-job identifier")
    return value


def workspace_locator_identity(locator: WorkspaceLocator) -> str:
    """Return the stable logical identity segment for a canonical #3147 locator.

    The identity is a logical name, never a host path or mount source; resolving
    it into a filesystem location is a trusted-worker/backend responsibility.
    """

    if isinstance(locator, ExternalStateLocator):
        return locator.artifact_ref
    if isinstance(locator, SandboxWorkspaceLocator):
        return locator.workspace_id
    if isinstance(locator, ManagedWorkspaceLocator):
        return f"{locator.runtime_id}-{locator.agent_run_id}"
    raise ValueError("unsupported workspace locator kind")


class ContractModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", use_enum_values=True)


class TemporalContractModel(ContractModel):
    """Compact public or worker contract permitted to cross workflow history."""

    @model_validator(mode="before")
    @classmethod
    def reject_sensitive_or_authority_fields(cls, value: Any) -> Any:
        _reject_forbidden(value)
        return value

    @model_validator(mode="after")
    def temporal_size(self) -> "TemporalContractModel":
        ensure_temporal_safe(self)
        return self


class ContainerJobState(StrEnum):
    QUEUED = "queued"
    # Preparation phases. The finer-grained phases below are emitted by the
    # durable workflow so a status reader can distinguish workspace resolution
    # from image acquisition and container startup (MoonLadderStudios/MoonMind#3258).
    # ``PREPARING`` is retained as a still-valid umbrella value so any record
    # persisted before the finer phases existed remains decodable.
    PREPARING = "preparing"
    RESOLVING_WORKSPACE = "resolving_workspace"
    WORKSPACE_NOT_VISIBLE = "workspace_not_visible"
    ACQUIRING_IMAGE = "acquiring_image"
    BUILDING_IMAGE = "building_image"
    STARTING = "starting"
    WAITING_FOR_CAPACITY = "waiting_for_capacity"
    RUNNING = "running"
    CANCELING = "canceling"
    PUBLISHING_ARTIFACTS = "publishing_artifacts"
    CLEANING_UP = "cleaning_up"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    TIMED_OUT = "timed_out"
    REJECTED = "rejected"


class ContainerJobFailureClass(StrEnum):
    VALIDATION = "validation"
    AUTHORIZATION = "authorization"
    WORKSPACE = "workspace"
    IMAGE = "image"
    IMAGE_NOT_FOUND = "image_not_found"
    IMAGE_PULL_TIMEOUT = "image_pull_timeout"
    IMAGE_PULL_AUTH_FAILED = "image_pull_auth_failed"
    IMAGE_BUILD_NOT_CONFIGURED = "image_build_not_configured"
    IMAGE_BUILD_INPUTS_UNAVAILABLE = "image_build_inputs_unavailable"
    IMAGE_BUILD_TIMEOUT = "image_build_timeout"
    IMAGE_BUILD_FAILED = "image_build_failed"
    IMAGE_VALIDATION_FAILED = "image_validation_failed"
    IMAGE_PLATFORM_MISMATCH = "image_platform_mismatch"
    IMAGE_BACKEND_UNAVAILABLE = "image_backend_unavailable"
    LAUNCH = "launch"
    EXECUTION = "execution"
    TIMEOUT = "timeout"
    CANCELED = "canceled"
    INFRASTRUCTURE = "infrastructure"
    TEMPORAL_START = "temporal_start"
    # Private-image authorization with ephemeral registry credentials (#3257).
    IMAGE_USE_DENIED = "image_use_denied"
    CREDENTIAL_UNRESOLVED = "credential_unresolved"
    REPOSITORY_SCOPE_MISMATCH = "repository_scope_mismatch"
    REGISTRY_AUTH_FAILED = "registry_auth_failed"
    CREDENTIAL_CLEANUP_FAILED = "credential_cleanup_failed"
    # Scoped workload credentials: an elapsed grant, or a session the issuer
    # refused or could not renew.
    CREDENTIAL_EXPIRED = "credential_expired"
    CREDENTIAL_ISSUANCE_FAILED = "credential_issuance_failed"
    ASSESSMENT_AUTHORITY_DENIED = "assessment_authority_denied"
    RESOURCE_LIMIT_EXCEEDED = "resource_limit_exceeded"
    # Generic accelerator/GPU resource outcomes (#3779). Every value describes a
    # resource-request decision the service made; none names a vendor product,
    # an application, or a framework.
    GPU_REQUEST_INVALID = "gpu_request_invalid"
    GPU_VENDOR_UNSUPPORTED = "gpu_vendor_unsupported"
    GPU_COUNT_UNSUPPORTED = "gpu_count_unsupported"
    GPU_BACKEND_UNSUPPORTED = "gpu_backend_unsupported"
    GPU_RUNTIME_UNAVAILABLE = "gpu_runtime_unavailable"
    GPU_RESOURCE_UNAVAILABLE = "gpu_resource_unavailable"


class AuxiliaryOutcomeState(StrEnum):
    NOT_ATTEMPTED = "not_attempted"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class OwnerIdentity(ContractModel):
    principal_id: str = Field(alias="principalId", min_length=1, max_length=255)
    principal_type: Literal["user", "service", "system"] = Field(alias="principalType")


class SourceCorrelation(ContractModel):
    source: Literal["http", "mcp", "workflow", "managed_session", "omnigent"]
    caller_request_id: str | None = Field(None, alias="callerRequestId", max_length=255)
    workflow_id: str | None = Field(None, alias="workflowId", max_length=255)
    run_id: str | None = Field(None, alias="runId", max_length=255)
    step_id: str | None = Field(None, alias="stepId", max_length=255)
    managed_session_id: str | None = Field(None, alias="managedSessionId", max_length=255)
    agent_run_id: str | None = Field(None, alias="agentRunId", max_length=255)
    omnigent_session_id: str | None = Field(None, alias="omnigentSessionId", max_length=255)
    omnigent_conversation_id: str | None = Field(None, alias="omnigentConversationId", max_length=255)


def _opaque_secret_reference(value: str | None) -> str | None:
    if value is not None and "://" not in value:
        raise ValueError("secret references must use an opaque reference URI")
    return value


class EnvironmentOverride(ContractModel):
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    value: str | None = Field(None, max_length=4096)
    secret_ref: str | None = Field(None, alias="secretRef", max_length=1024)

    _validate_secret_ref = field_validator("secret_ref")(_opaque_secret_reference)

    @model_validator(mode="after")
    def exactly_one_value(self) -> "EnvironmentOverride":
        if (self.value is None) == (self.secret_ref is None):
            raise ValueError("exactly one of value or secretRef is required")
        if (
            SENSITIVE_ENVIRONMENT_KEY_PATTERN.search(self.name)
            and self.value is not None
        ):
            raise ValueError("sensitive environment keys require secretRef")
        return self


class CacheMount(ContractModel):
    cache_ref: str = Field(alias="cacheRef", min_length=1, max_length=255)
    # A normalized absolute container path: every segment is non-empty, so a
    # bare ``/``, a trailing slash, and a doubled separator are all refused.
    # The leading segment previously admitted ``/`` itself, which made the
    # per-segment group unreachable and accepted un-normalized targets that
    # the deployment's declared cache target could never match exactly.
    target: str = Field(pattern=r"^/[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*$", max_length=512)
    read_only: bool = Field(False, alias="readOnly")

    @field_validator("target")
    @classmethod
    def _target_is_normalized(cls, value: str) -> str:
        if ".." in value.split("/"):
            raise ValueError("target must be a normalized absolute container path")
        return value


class ResourceLimits(ContractModel):
    # Historical documents may carry cpuMillis=0 (shared pool) or a
    # minimumMemoryMiB range (adaptive negotiation). Both remain decodable so
    # persisted jobs and Temporal histories replay, but new requests must use
    # explicit positive limits (see require_explicit_resources). Resource
    # limits are ceilings enforced directly by Docker, never reservations
    # subtracted from a machine-derived pool.
    cpu_millis: int = Field(2000, alias="cpuMillis", ge=0, le=128000)
    memory_mib: int = Field(alias="memoryMiB", ge=16, le=1048576)
    minimum_memory_mib: int | None = Field(
        None, alias="minimumMemoryMiB", ge=16, le=1048576
    )
    pids: int = Field(256, ge=16, le=32768)
    # A caller-supplied device request. Absent for every CPU-only job. The
    # request contract is shared with the container launch boundary so a GPU
    # resource has exactly one canonical shape.
    gpu: WorkloadGpuRequest | None = None
    # A caller-supplied shared-memory size, spelled as a Docker size string so
    # the contract matches the workload launch boundary. Absent means the
    # deployment default applies; a request above the deployment ceiling is
    # refused at the launch boundary rather than clamped, so the realized value
    # never differs from the value the caller asked for.
    shm_size: str | None = Field(None, alias="shmSize", max_length=32)

    @model_validator(mode="after")
    def valid_memory_range(self) -> "ResourceLimits":
        if (
            self.minimum_memory_mib is not None
            and self.minimum_memory_mib > self.memory_mib
        ):
            raise ValueError("minimumMemoryMiB must not exceed memoryMiB")
        return self

    @field_validator("shm_size")
    @classmethod
    def _shm_size_is_a_size(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_size_bytes(value)
        return value


def is_historical_shared_or_adaptive(resources: "ResourceLimits") -> bool:
    """Return True when ``resources`` uses a retired historical interpretation.

    Zero CPU once selected the shared pool; a ``minimumMemoryMiB`` range once
    requested adaptive negotiation. Both remain decodable, never executable.
    """

    return resources.cpu_millis == 0 or resources.minimum_memory_mib is not None


def require_explicit_resources(resources: "ResourceLimits") -> "ResourceLimits":
    """Reject retired resource interpretations for new container-job requests.

    A new zero-valued CPU request must never mean unlimited CPU, silently
    select a fallback, or reach a removed pool implementation, and a memory
    range must never trigger adaptive negotiation. Historical documents stay
    readable; only new execution is gated here.
    """

    if resources.cpu_millis < 1:
        raise ValueError("cpuMillis must be a positive explicit limit for new jobs")
    if resources.minimum_memory_mib is not None:
        raise ValueError(
            "minimumMemoryMiB was retired; new jobs must set one fixed memoryMiB limit"
        )
    return resources


#: Fixed CPU limit an unstarted legacy job's successor executes under
#: (MoonLadderStudios/MoonMind#4456). This is the same stock product default
#: new jobs already carry (``ResourceLimits`` default, the ``moonmind
#: container python-tests`` submission, and the Omnigent bootstrap fixed
#: successor): deployment-authorized configuration, not a caller-supplied
#: fallback. Memory is never defaulted here because every persisted document
#: already carries an explicit ``memoryMiB``; the successor keeps it.
STOCK_FIXED_CPU_MILLIS = 2000


def legacy_fixed_successor_resources(
    resources: "ResourceLimits",
) -> "ResourceLimits | None":
    """Return the executable fixed-resource successor for a legacy request.

    An already-admitted, unstarted job whose persisted resources use a retired
    interpretation (shared-pool ``cpuMillis=0`` or a ``minimumMemoryMiB``
    range) cannot be re-executed as written, but it is owed an executable
    continuation, not a terminal replan message. The successor fixes only the
    retired semantics -- stock CPUs for a zero CPU value, the persisted
    ``memoryMiB`` as the single fixed limit -- and preserves every other
    explicit field (custom memory, pids, GPU, shared memory) unchanged.

    Returns ``None`` when ``resources`` are already explicit (no successor
    needed) or when no fixed successor can be derived. The input document is
    never mutated: the original serialized request stays historically readable
    and remains the idempotency identity. Resolution is a pure deterministic
    function of the original, so repeated retries converge on the same
    successor and never create multiple continuations.
    """

    if not is_historical_shared_or_adaptive(resources):
        return None
    successor = resources.model_copy(
        update={
            "cpu_millis": (
                STOCK_FIXED_CPU_MILLIS if resources.cpu_millis < 1
                else resources.cpu_millis
            ),
            "minimum_memory_mib": None,
        }
    )
    try:
        require_explicit_resources(successor)
    except ValueError:
        return None
    return successor


class OutputDeclaration(ContractModel):
    name: str = Field(min_length=1, max_length=128)
    relative_path: str = Field(alias="relativePath", min_length=1, max_length=1000)

    @field_validator("relative_path")
    @classmethod
    def relative_only(cls, value: str) -> str:
        parts = value.replace("\\", "/").split("/")
        if value.startswith("/") or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("relativePath must be normalized and relative")
        return "/".join(parts)


#: Container paths of job-owned attachment storage. Inputs are read-only
#: copies; outputs and scratch are writable and separate from every input.
INPUT_ATTACHMENTS_TARGET = "/inputs"
OUTPUT_ATTACHMENT_TARGET = "/outputs"
SCRATCH_ATTACHMENT_TARGET = "/tmp"


class InputAttachment(ContractModel):
    """One logical, read-only Container Job input mounted at ``/inputs/<name>``.

    The source is a path inside the job's own admitted ``workspaceRef`` or an
    artifact the job owner may read. The worker captures it once into
    job-owned storage, so later edits to a mutable working copy cannot change
    the input, and every retry of the same job sees the same captured bytes.
    Callers never name host paths, volumes, or Docker endpoints.
    """

    name: str = Field(
        pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$",
        description="Logical name; the input is mounted at /inputs/<name>.",
    )
    workspace_path: str | None = Field(
        None,
        alias="workspacePath",
        max_length=1000,
        description=(
            "Relative directory inside the job's workspaceRef to snapshot; "
            "'.' captures the whole workspace."
        ),
    )
    artifact_ref: str | None = Field(
        None,
        alias="artifactRef",
        pattern=r"^art_[0-9A-Za-z]{1,64}$",
        description="Completed artifact the job owner can read.",
    )
    file_name: str | None = Field(
        None,
        alias="fileName",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
        description="File name for an artifact input (default 'content').",
    )
    include_git: bool = Field(
        True,
        alias="includeGit",
        description=(
            "Include .git metadata in a workspace snapshot; the captured "
            "coverage records whether history was present or shallow."
        ),
    )
    max_files: int = Field(200_000, alias="maxFiles", ge=1, le=1_000_000)
    max_bytes: int = Field(4 * 1024**3, alias="maxBytes", ge=1, le=16 * 1024**3)

    @field_validator("workspace_path")
    @classmethod
    def _normalized_workspace_path(cls, value: str | None) -> str | None:
        if value is None or value == ".":
            return value
        parts = value.split("/")
        if value.startswith("/") or any(p in {"", ".", ".."} for p in parts):
            raise ValueError("workspacePath must be '.' or a normalized relative path")
        return value

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "InputAttachment":
        if (self.workspace_path is None) == (self.artifact_ref is None):
            raise ValueError("exactly one of workspacePath or artifactRef is required")
        if self.file_name is not None and self.artifact_ref is None:
            raise ValueError("fileName applies only to an artifact input")
        return self


_REF_PATTERN = r"^[a-z0-9][a-z0-9.-]{0,127}$"


class WorkloadCredentialSelection(ContractModel):
    """A requested reference for one profile credential slot; never a value."""

    slot: str = Field(pattern=_REF_PATTERN)
    credential_ref: str = Field(alias="credentialRef", max_length=1024)
    account: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,254}$")

    _validate_credential_ref = field_validator("credential_ref")(
        _opaque_secret_reference
    )


class WorkloadProfileSelection(ContractModel):
    """Caller choice within a deployment-declared workload profile.

    Admission renders the profile's image, argv, environment, caches, network
    and outputs into the spec; the caller never supplies them directly.
    ``assessmentRef`` is stamped from a scoped session capability.
    ``credentials`` request admitted references for the profile's slots.
    """

    profile_ref: str = Field(alias="profileRef", pattern=r"^[a-z0-9][a-z0-9.-]{0,127}$")
    mode: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,127}$")
    arguments: dict[str, StrictStr | StrictInt] = Field(
        default_factory=dict, max_length=32
    )
    configuration_exceptions: list[str] = Field(
        default_factory=list, alias="configurationExceptions", max_length=16
    )
    assessment_ref: str | None = Field(
        None, alias="assessmentRef", pattern=r"^[a-z0-9][a-z0-9.-]{0,127}$"
    )
    native_network: NativeNetworkSelection | None = Field(None, alias="nativeNetwork")
    dns_assessment: DNSAssessment | None = Field(None, alias="dnsAssessment")
    service_inventory: ServiceInventoryOptions | None = Field(
        None, alias="serviceInventory"
    )
    # A live host's read-only OpenSCAP evaluation (``target: host`` only).
    endpoint_assessment: EndpointAssessment | None = Field(
        None, alias="endpointAssessment"
    )

    @model_serializer(mode="wrap")
    def _legacy_native_shape(self, handler):
        value = handler(self)
        if self.endpoint_assessment is None:
            value.pop("endpointAssessment", None)
            value.pop("endpoint_assessment", None)
        if self.service_inventory is None:
            value.pop("serviceInventory", None)
            value.pop("service_inventory", None)
        if self.native_network is None:
            value.pop("nativeNetwork", None)
            value.pop("native_network", None)
        if self.dns_assessment is None:
            value.pop("dnsAssessment", None)
            value.pop("dns_assessment", None)
        return value

    # None keeps the serialized shape of profile jobs admitted before slots.
    credentials: list[WorkloadCredentialSelection] | None = Field(None, max_length=8)


class DisposableScratch(ContractModel):
    """Explicit attestation that temporary bytes are never durable outputs."""

    # Default to disk-backed, separately owned storage. A size limit opts
    # into a kernel-enforced tmpfs rather than falsely claiming a portable
    # disk-quota mechanism across local Docker backends.
    size_mib: int | None = Field(None, alias="sizeMiB", strict=True, ge=1, le=1048576)
    workspace_path: str | None = Field(
        None, alias="workspacePath", max_length=512,
        pattern=r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$",
    )

    @field_validator("workspace_path")
    @classmethod
    def safe_workspace_path(cls, value: str | None) -> str | None:
        if value is not None and any(
            part.casefold() in {".", "..", ".git"} for part in value.split("/")
        ):
            raise ValueError("scratch path must be a normalized non-Git directory")
        return value
    regenerable: Literal[True]

    @field_validator("regenerable", mode="before")
    @classmethod
    def explicitly_attested(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("scratch requires explicit regenerability attestation")
        return value


class ContainerJobSpec(ContractModel):
    repository_scan: RepositoryScan | None = Field(None, alias="repositoryScan")
    feed_refresh: FeedRefresh | None = Field(None, alias="feedRefresh")
    image_assessment: ImageAssessment | None = Field(None, alias="imageAssessment")
    tls_assessment: TLSAssessment | None = Field(None, alias="tlsAssessment")
    web_assessment: WebAssessment | None = Field(None, alias="webAssessment")
    cloud_assessment: CloudAssessment | None = Field(None, alias="cloudAssessment")
    endpoint_assessment: EndpointAssessment | None = Field(
        None, alias="endpointAssessment"
    )
    network_config_assessment: NetworkConfigAssessment | None = Field(
        None, alias="networkConfigAssessment"
    )
    workload_profile: WorkloadProfileSelection | None = Field(
        None, alias="workloadProfile"
    )
    image: str | None = Field(None, min_length=1, max_length=512)
    image_source_ref: str | None = Field(
        None,
        alias="imageSourceRef",
        pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,126}[a-z0-9])?$",
        max_length=128,
    )
    # Omitted only by source-free jobs, which mount and capture no workspace.
    workspace_ref: WorkspaceLocator | None = Field(None, alias="workspaceRef")
    # None preserves the exact serialized shape of already-admitted v1 jobs.
    # Scoped transports stamp True from signed read-only session authority.
    workspace_read_only: bool | None = Field(
        None, alias="workspaceReadOnly", strict=True
    )
    command: list[str] = Field(default_factory=list, max_length=128)
    entrypoint: list[str] = Field(default_factory=list, max_length=32)
    workdir: str = Field("/workspace", pattern=r"^/workspace(?:/[^/]+)*$", max_length=512)
    environment: list[EnvironmentOverride] = Field(default_factory=list, max_length=128)
    caches: list[CacheMount] = Field(default_factory=list, max_length=32)
    network_mode: Literal["none", "bridge", "service"] = Field("none", alias="networkMode")
    service_ref: str | None = Field(None, alias="serviceRef", pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,126}[a-z0-9])?$", max_length=128)
    egress_policy_ref: str | None = Field(
        None, alias="egressPolicyRef", pattern=r"^[a-z0-9][a-z0-9.-]{0,127}$"
    )
    resources: ResourceLimits
    timeout_seconds: int = Field(1800, alias="timeoutSeconds", ge=1, le=86400)
    pull_policy: Literal["if-missing", "always", "never"] = Field("if-missing", alias="pullPolicy")
    registry_credential_ref: str | None = Field(None, alias="registryCredentialRef", max_length=1024)
    outputs: list[OutputDeclaration] = Field(default_factory=list, max_length=64)
    # None preserves workspace-only jobs and their serialized shape. When set,
    # the live workspace is not mounted: inputs are read-only captured copies
    # and declared outputs resolve against the job-owned /outputs directory.
    input_attachments: list[InputAttachment] | None = Field(
        None,
        alias="inputAttachments",
        max_length=16,
        description=(
            "Read-only captured inputs mounted at /inputs/<name>. Declaring "
            "the list, even empty, replaces the live /workspace mount with "
            "job-owned writable /outputs (where declared outputs resolve) and "
            "/tmp."
        ),
    )

    disposable_scratch: DisposableScratch | None = Field(
        None,
        alias="disposableScratch",
        description="Explicit regenerable job-owned scratch; optional size limit uses RAM.",
    )

    @model_validator(mode="after")
    def _validate_disposable_scratch(self) -> "ContainerJobSpec":
        scratch = self.disposable_scratch
        if scratch is not None:
            if scratch.size_mib is not None and scratch.size_mib >= self.resources.memory_mib:
                raise ValueError("scratch size must leave memory for the workload")
            if self.input_attachments is None:
                if scratch.workspace_path is None:
                    raise ValueError("workspace scratch needs an explicit workspacePath or captured inputs")
                if self.repository_scan is not None:
                    raise ValueError("scanner checkout scratch is not supported")
                if not isinstance(self.workspace_ref, SandboxWorkspaceLocator):
                    raise ValueError("workspace scratch requires a sandbox workspace")
                if self.workspace_read_only:
                    raise ValueError("workspace scratch requires a writable workspace")
                target = "/workspace/" + scratch.workspace_path
                for output in self.outputs:
                    path = output.relative_path
                    if (
                        path == scratch.workspace_path
                        or path.startswith(scratch.workspace_path + "/")
                        or scratch.workspace_path.startswith(path + "/")
                    ):
                        raise ValueError("required outputs cannot overlap disposable scratch")
                for cache in self.caches:
                    cache_target = str(PurePosixPath(cache.target))
                    if (
                        target == cache_target
                        or target.startswith(cache_target + "/")
                        or cache_target.startswith(target + "/")
                    ):
                        raise ValueError("shared caches cannot overlap disposable scratch")
            elif scratch.workspace_path is not None:
                raise ValueError("captured inputs do not permit a workspace scratch path")
        return self

    _validate_registry_credential_ref = field_validator("registry_credential_ref")(_opaque_secret_reference)

    @model_validator(mode="before")
    @classmethod
    def _expand_typed_feed_refresh(cls, value: Any) -> Any:
        from moonmind.security.scanner_feeds import expand_feed_refresh_job

        return expand_feed_refresh_job(value)

    @model_validator(mode="after")
    def _workspace_only_when_read(self) -> "ContainerJobSpec":
        if self.workspace_ref is None and (
            self.input_attachments is None
            or any(item.workspace_path is not None for item in self.input_attachments)
        ):
            raise ValueError(
                "workspaceRef is required unless the job is source-free "
                "(declared inputAttachments with no workspacePath)"
            )
        return self

    @field_validator("input_attachments")
    @classmethod
    def _unique_attachment_names(
        cls, value: list[InputAttachment] | None
    ) -> list[InputAttachment] | None:
        if value is not None and len({a.name for a in value}) != len(value):
            raise ValueError("inputAttachments names must be unique")
        return value

    @model_validator(mode="after")
    def _caches_stay_outside_attachments(self) -> "ContainerJobSpec":
        # A mutable cache must never overlay authoritative input or the owned
        # output/scratch locations.
        if self.input_attachments is not None:
            for cache in self.caches:
                for reserved in (
                    INPUT_ATTACHMENTS_TARGET,
                    OUTPUT_ATTACHMENT_TARGET,
                    SCRATCH_ATTACHMENT_TARGET,
                ):
                    if cache.target == reserved or cache.target.startswith(
                        reserved + "/"
                    ):
                        raise ValueError(
                            "cache targets cannot overlay attachment locations"
                        )
        return self

    @model_validator(mode="after")
    def exactly_one_image_authority(self) -> "ContainerJobSpec":
        if self.workload_profile is not None:
            # Admission resolves the profile's image source; until then the
            # request carries no image authority of its own.
            if (
                self.image is not None
                or self.repository_scan is not None
                or self.image_assessment is not None
                or self.tls_assessment is not None
                or self.web_assessment is not None
                or self.cloud_assessment is not None
                or self.endpoint_assessment is not None
                or self.network_config_assessment is not None
            ):
                raise ValueError(
                    "workload profile jobs cannot select an image or scanner"
                )
            if self.input_attachments is None:
                raise ValueError(
                    "workload profile jobs read captured input attachments"
                )
        elif (self.image is None) == (self.image_source_ref is None):
            raise ValueError("exactly one of image or imageSourceRef is required")
        if self.image_source_ref is not None and self.registry_credential_ref is not None:
            raise ValueError(
                "registryCredentialRef cannot override a deployment-owned image source"
            )
        if self.image_source_ref is not None and self.pull_policy != "if-missing":
            raise ValueError(
                "pullPolicy cannot override a deployment-owned image source"
            )
        if (self.network_mode == "service") != (self.service_ref is not None):
            raise ValueError("service network mode requires exactly one serviceRef")
        if self.service_ref is not None and self.image_source_ref is None:
            raise ValueError("service access requires a deployment-owned image source")
        if self.service_ref is not None and any(item.name.startswith("MOONMIND_SERVICE_") for item in self.environment):
            raise ValueError("service connection environment is deployment-owned")
        if self.egress_policy_ref is not None:
            if self.network_mode != "bridge" or self.image_source_ref is None:
                raise ValueError("egress policy requires bridge and a deployment-owned image source")
            if any(
                item.name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
                or item.name.startswith("MOONMIND_EGRESS_")
                for item in self.environment
            ):
                raise ValueError("egress proxy environment is deployment-owned")
        from moonmind.security.cloud_assessments import validate_cloud_assessment_job
        from moonmind.security.endpoint_assessments import (
            validate_endpoint_assessment_job,
        )
        from moonmind.security.image_assessments import validate_image_assessment_job
        from moonmind.security.network_configs import validate_network_config_job
        from moonmind.security.repository_scanners import validate_scanner_job
        from moonmind.security.scanner_feeds import validate_feed_refresh_job
        from moonmind.security.tls_assessments import validate_tls_assessment_job
        from moonmind.security.web_assessments import validate_web_assessment_job

        validate_tls_assessment_job(self)
        validate_scanner_job(self)
        validate_feed_refresh_job(self)
        validate_image_assessment_job(self)
        validate_web_assessment_job(self)
        validate_cloud_assessment_job(self)
        validate_endpoint_assessment_job(self)
        validate_network_config_job(self)
        return self

    @field_validator("workdir")
    @classmethod
    def normalized_workdir(cls, value: str) -> str:
        if any(part in {".", ".."} for part in value.split("/")):
            raise ValueError("workdir must remain within /workspace")
        return value

    @field_validator("command", "entrypoint")
    @classmethod
    def bounded_argv(cls, value: list[str]) -> list[str]:
        if any(not item or len(item) > 4096 for item in value):
            raise ValueError("argv entries must contain 1..4096 characters")
        return value


class ContainerJobSubmitRequest(TemporalContractModel):
    contract_version: Literal["v1"] = Field("v1", alias="contractVersion")
    idempotency_key: str = Field(alias="idempotencyKey", min_length=1, max_length=255)
    source: SourceCorrelation
    spec: ContainerJobSpec


class ContainerJobAccepted(TemporalContractModel):
    contract_version: Literal["v1"] = Field("v1", alias="contractVersion")
    job_id: str = Field(alias="jobId")
    state: Literal["queued"] = "queued"
    replayed: bool = False
    created_at: datetime = Field(alias="createdAt")

    @field_validator("job_id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        return _validate_job_id(value)


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_DOCKER_HUB_ALIASES = frozenset(
    {"docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}
)


class NormalizedImageReference(ContractModel):
    """Backend-neutral registry/repository/reference decomposition (#3257).

    Normalization is authorization input only; it never carries credentials.
    """

    registry: str = Field(min_length=1, max_length=255)
    repository: str = Field(min_length=1, max_length=255)
    tag: str | None = Field(None, max_length=128)
    digest: str | None = Field(None, pattern=r"^sha256:[0-9a-f]{64}$")
    reference: str = Field(max_length=512)


def normalize_image_reference(image: str) -> NormalizedImageReference:
    """Decompose an image string into registry/repository/tag/digest.

    Mirrors Docker's reference rules closely enough for repository-scope
    authorization: an unqualified first path component defaults to ``docker.io``
    and Docker Hub short names gain the ``library/`` prefix.
    """

    raw = str(image or "").strip()
    if not raw:
        raise ValueError("image reference must not be empty")

    digest: str | None = None
    remainder = raw
    if "@" in remainder:
        remainder, _, digest_part = remainder.partition("@")
        digest = digest_part.strip()
        if not _DIGEST.fullmatch(digest):
            raise ValueError("image digest must be a sha256 reference")

    first, sep, rest = remainder.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        registry = first.lower()
        path = rest
    else:
        registry = "docker.io"
        path = remainder
    if registry in _DOCKER_HUB_ALIASES:
        registry = "docker.io"

    tag: str | None = None
    last_slash = path.rfind("/")
    last_segment = path[last_slash + 1 :]
    if ":" in last_segment:
        name_tail, _, tag_part = last_segment.rpartition(":")
        tag = tag_part.strip() or None
        path = path[: last_slash + 1] + name_tail

    if tag is None and digest is None:
        tag = "latest"

    repository = path.strip("/")
    if not repository:
        raise ValueError("image reference is missing a repository")
    if registry == "docker.io" and "/" not in repository:
        repository = f"library/{repository}"

    reference = f"{registry}/{repository}"
    if digest is not None:
        reference = f"{reference}@{digest}"
    elif tag is not None:
        reference = f"{reference}:{tag}"

    return NormalizedImageReference(
        registry=registry,
        repository=repository,
        tag=tag,
        digest=digest,
        reference=reference,
    )


class RegistryAuthorization(ContractModel):
    """Non-sensitive private-image authorization outcome (#3257).

    Records the bounded decision and authorized scope only; it never carries a
    username, token, password, or Docker auth blob. It is safe to persist and to
    cross Temporal workflow history.
    """

    authorized: bool
    registry: str = Field(min_length=1, max_length=255)
    repository: str = Field(min_length=1, max_length=255)
    reference: str = Field(max_length=512)
    credential_ref: str | None = Field(None, alias="credentialRef", max_length=1024)
    scope: str | None = Field(None, max_length=255)
    digest: str | None = Field(
        None, alias="requiredDigest", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    failure_class: ContainerJobFailureClass | None = Field(
        None, alias="failureClass"
    )
    message: str | None = Field(None, max_length=512)

    _validate_credential_ref = field_validator("credential_ref")(
        _opaque_secret_reference
    )


class WorkloadCredentialAuthorization(ContractModel):
    """Value-free admission decision for one workload credential slot.

    Admission derives it from the scoped session's grant and binds it to one
    job, principal, assessment and profile. The worker checks it again, with
    the secret's current revision, before resolving or issuing anything, so a
    retry, sibling job or other assessment cannot adopt it.
    """

    job_id: str = Field(alias="jobId")
    principal: str = Field(min_length=1, max_length=300)
    assessment_ref: str = Field(alias="assessmentRef", pattern=_REF_PATTERN)
    profile_ref: str = Field(alias="profileRef", pattern=_REF_PATTERN)
    slot: str = Field(pattern=_REF_PATTERN)
    purpose: Literal["cloud_inventory", "application_auth", "host_inspection"]
    credential_ref: str = Field(alias="credentialRef", max_length=1024)
    account: str = Field(max_length=255)
    expires_at: datetime = Field(alias="expiresAt")
    credential_revision: int | None = Field(None, alias="credentialRevision", ge=1)
    role_arn: str | None = Field(None, alias="roleArn", max_length=600)
    max_session_seconds: int = Field(3600, alias="maxSessionSeconds", ge=900, le=43200)
    access_level: Literal["read_only"] = Field("read_only", alias="accessLevel")

    _valid_job_id = field_validator("job_id")(_validate_job_id)
    _validate_credential_ref = field_validator("credential_ref")(
        _opaque_secret_reference
    )


CONTAINER_JOB_FAILURE_MARKER = "container-job-failure:"


class ContainerJobBackendError(RuntimeError):
    """Trusted-backend error that carries a stable container-job failure class.

    The failure class is encoded into the message with a stable marker so the
    workflow can recover it even after Temporal wraps the activity failure and
    the original Python type is lost.
    """

    def __init__(
        self, failure_class: ContainerJobFailureClass, detail: str
    ) -> None:
        self.failure_class = failure_class
        super().__init__(
            f"{CONTAINER_JOB_FAILURE_MARKER}{failure_class.value}: {detail}"
        )


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Return one bounded exception chain, including Temporal wrappers."""

    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        chain.append(current)
        seen.add(id(current))
        nested = current.__cause__ or current.__context__ or getattr(current, "cause", None)
        current = nested if isinstance(nested, BaseException) else None
    return chain


def failure_class_from_exception(
    exc: BaseException,
) -> ContainerJobFailureClass | None:
    """Recover a container-job failure class from an exception, if present.

    Prefers a direct ``failure_class`` attribute (in-process activity calls),
    then a Temporal ``ApplicationError.type``, and finally the stable marker
    embedded in the message. The whole exception chain is walked because
    Temporal wraps activity failures before returning them to workflows.
    """

    for current in _exception_chain(exc):
        direct = getattr(current, "failure_class", None)
        if isinstance(direct, ContainerJobFailureClass):
            return direct
        typed = getattr(current, "type", None)
        if isinstance(typed, str):
            try:
                return ContainerJobFailureClass(typed)
            except ValueError:
                pass
        text = str(current)
        marker_index = text.find(CONTAINER_JOB_FAILURE_MARKER)
        if marker_index != -1:
            token = text[marker_index + len(CONTAINER_JOB_FAILURE_MARKER) :]
            token = token.split(":", 1)[0].strip()
            try:
                return ContainerJobFailureClass(token)
            except ValueError:
                pass
    return None


def _decoded_failure_text(text: str) -> str:
    """Strip the failure marker and scrub credential-shaped values.

    The recovered text crosses the workflow boundary into the durable terminal
    outcome and its projection, so it is redacted here rather than only in the
    downstream CLI and evidence publisher.
    """

    marker_index = text.find(CONTAINER_JOB_FAILURE_MARKER)
    if marker_index == -1:
        return redact_sensitive_text(text)
    encoded = text[marker_index + len(CONTAINER_JOB_FAILURE_MARKER) :]
    _token, _colon, detail = encoded.partition(":")
    return redact_sensitive_text(detail.strip() or encoded.strip())


def failure_message_from_exception(exc: BaseException) -> str | None:
    """Recover the first trusted failure message from activity wrappers.

    Temporal's outer ``ActivityError`` message is intentionally generic, so the
    chain is walked to reach the backend's own failure. It stops at the first
    normalized message a trusted backend produced -- a carried
    ``failure_class``, the stable failure marker, or a typed
    ``ApplicationError`` -- because a backend that normalizes a lower-level
    exception owns the durable terminal text. Continuing past that boundary
    would replace the actionable normalized cause with internal detail from the
    deepest exception.
    """

    fallback: str | None = None
    for current in _exception_chain(exc):
        direct = getattr(current, "message", None)
        text = str(direct if isinstance(direct, str) and direct else current).strip()
        if not text:
            continue
        typed = getattr(current, "type", None)
        normalized = (
            isinstance(
                getattr(current, "failure_class", None), ContainerJobFailureClass
            )
            or CONTAINER_JOB_FAILURE_MARKER in text
            or bool(isinstance(typed, str) and typed)
        )
        if normalized:
            return _decoded_failure_text(text)
        # No normalization boundary yet; keep the deepest cause so a plain
        # wrapper chain still recovers something more actionable than the
        # generic outer message.
        fallback = _decoded_failure_text(text)
    return fallback


class ImageObservation(ContractModel):
    requested_reference: str = Field(alias="requestedReference", max_length=512)
    source_kind: Literal["registry", "local-build"] | None = Field(
        None, alias="sourceKind"
    )
    image_source_ref: str | None = Field(
        None, alias="imageSourceRef", max_length=128
    )
    resolved_digest: str | None = Field(None, alias="resolvedDigest", pattern=r"^sha256:[0-9a-f]{64}$")
    cache_present: bool = Field(False, alias="cachePresent")
    cache_hit: bool = Field(False, alias="cacheHit")
    build_key: str | None = Field(
        None, alias="buildKey", pattern=r"^sha256:[0-9a-f]{64}$"
    )
    fresh_at_start: bool | None = Field(None, alias="freshAtStart")
    provision_action: Literal["reuse", "pull", "build", "none"] = Field(
        "none", alias="provisionAction"
    )
    provision_waited_on_lock: bool = Field(
        False, alias="provisionWaitedOnLock"
    )
    pull_lock_wait_ms: int = Field(0, alias="pullLockWaitMs", ge=0)
    pull_duration_ms: int | None = Field(None, alias="pullDurationMs", ge=0)
    build_duration_ms: int | None = Field(None, alias="buildDurationMs", ge=0)


class GpuObservation(ContractModel):
    """Bounded, non-sensitive observation of one resolved GPU resource request.

    It records the caller's semantic request, whether the selected backend
    reported support for it, whether the container was launched carrying it, and
    the stable generic classification when it was refused. It deliberately
    carries no Docker device-request structure, flag, device path, endpoint,
    driver version, or ownership label, so it is safe to persist, to project to
    the caller, and to cross Temporal workflow history.
    """

    vendor: WorkloadGpuVendor
    count: int | Literal["all"]
    capabilities: tuple[WorkloadGpuCapability, ...] | None = None
    backend_supported: bool | None = Field(None, alias="backendSupported")
    launched: bool = False
    failure_class: ContainerJobFailureClass | None = Field(None, alias="failureClass")


#: Stable generic classifications that describe a GPU resource decision. A
#: terminal outcome carrying one of these is a GPU refusal; anything else is an
#: ordinary image, workspace, launch, execution, timeout, or cleanup failure.
GPU_FAILURE_CLASSES: frozenset[ContainerJobFailureClass] = frozenset(
    {
        ContainerJobFailureClass.GPU_REQUEST_INVALID,
        ContainerJobFailureClass.GPU_VENDOR_UNSUPPORTED,
        ContainerJobFailureClass.GPU_COUNT_UNSUPPORTED,
        ContainerJobFailureClass.GPU_BACKEND_UNSUPPORTED,
        ContainerJobFailureClass.GPU_RUNTIME_UNAVAILABLE,
        ContainerJobFailureClass.GPU_RESOURCE_UNAVAILABLE,
    }
)


#: Stable classifications a trusted backend can only reach *after* it reported
#: backend support for the request: the daemon accepted the vendor and the
#: device-request API, and only then refused the actual runtime or device when
#: the container was created or started. The class is therefore itself the
#: support evidence, so the observation survives an activity that raised before
#: it could return the support report it had already obtained.
GPU_BACKEND_SUPPORTED_FAILURE_CLASSES: frozenset[ContainerJobFailureClass] = frozenset(
    {
        ContainerJobFailureClass.GPU_RUNTIME_UNAVAILABLE,
        ContainerJobFailureClass.GPU_RESOURCE_UNAVAILABLE,
    }
)


def gpu_observation(
    gpu: WorkloadGpuRequest | None,
    *,
    backend_supported: bool | None = None,
    launched: bool = False,
) -> GpuObservation | None:
    """Return the backend's observation of ``gpu``, or ``None`` when CPU-only."""

    if gpu is None:
        return None
    return GpuObservation(
        vendor=gpu.vendor,
        count=gpu.count,
        capabilities=gpu.capabilities,
        backendSupported=backend_supported,
        launched=launched,
    )


def terminal_gpu_observation(
    *,
    gpu: WorkloadGpuRequest | None,
    observed: GpuObservation | None,
    failure_class: ContainerJobFailureClass | None,
) -> GpuObservation | None:
    """Return the terminal GPU observation for one job, or ``None`` when CPU-only.

    The submitted request is always the identity: only the resolved
    support/launch evidence is taken from ``observed``, so a job that failed
    before the backend reported anything still projects what it requested. A
    non-GPU terminal class is dropped here because it belongs to the terminal
    outcome, not to the GPU resource decision.

    A refusal the backend can only reach after it reported support carries that
    support evidence itself: the activity that obtained the report raised before
    it could return one, so the durable status would otherwise contradict
    evidence that was actually obtained at the backend boundary.
    """

    if gpu is None:
        return None
    gpu_failure_class = (
        failure_class if failure_class in GPU_FAILURE_CLASSES else None
    )
    observed_support = observed.backend_supported if observed is not None else None
    if (
        observed_support is None
        and gpu_failure_class in GPU_BACKEND_SUPPORTED_FAILURE_CLASSES
    ):
        observed_support = True
    return GpuObservation(
        vendor=gpu.vendor,
        count=gpu.count,
        capabilities=gpu.capabilities,
        backendSupported=observed_support,
        launched=bool(observed.launched) if observed is not None else False,
        failureClass=gpu_failure_class,
    )


_GPU_REQUEST_FAILURE_CLASSES: dict[str, ContainerJobFailureClass] = {
    "gpu_request_invalid": ContainerJobFailureClass.GPU_REQUEST_INVALID,
    "gpu_vendor_unsupported": ContainerJobFailureClass.GPU_VENDOR_UNSUPPORTED,
    "gpu_count_unsupported": ContainerJobFailureClass.GPU_COUNT_UNSUPPORTED,
}


def _gpu_request_failure_class(exc: BaseException) -> ContainerJobFailureClass | None:
    """Map one typed GPU request refusal to its stable failure class."""

    if isinstance(exc, WorkloadGpuRequestError):
        return _GPU_REQUEST_FAILURE_CLASSES.get(exc.gpu_failure)
    return None


def gpu_failure_class_from_validation_error(
    exc: BaseException,
) -> ContainerJobFailureClass | None:
    """Recover the stable GPU classification from a rejected submission.

    The GPU request contract raises a typed refusal that pydantic preserves in
    its validation-error context, so the reason is read from that typed value
    rather than re-derived from an error string. A structural rejection inside
    the ``gpu`` field -- an unknown field or a wrong JSON type, which pydantic
    refuses before any validator runs -- classifies as an invalid GPU request.
    """

    for current in _exception_chain(exc):
        direct = _gpu_request_failure_class(current)
        if direct is not None:
            return direct
        errors = getattr(current, "errors", None)
        if not callable(errors):
            continue
        try:
            line_errors = list(errors())
        except TypeError:
            continue
        structural: ContainerJobFailureClass | None = None
        for line_error in line_errors:
            if not isinstance(line_error, dict):
                continue
            context = line_error.get("ctx")
            nested = context.get("error") if isinstance(context, dict) else None
            if isinstance(nested, BaseException):
                typed = _gpu_request_failure_class(nested)
                if typed is not None:
                    return typed
            location = line_error.get("loc") or ()
            if "gpu" in tuple(str(part) for part in location):
                structural = ContainerJobFailureClass.GPU_REQUEST_INVALID
        if structural is not None:
            return structural
    return None


class TerminalOutcome(ContractModel):
    exit_code: int | None = Field(None, alias="exitCode")
    failure_class: ContainerJobFailureClass | None = Field(None, alias="failureClass")
    message: str | None = Field(None, max_length=2048)


class AuxiliaryOutcome(ContractModel):
    state: AuxiliaryOutcomeState
    diagnostics_ref: str | None = Field(None, alias="diagnosticsRef", max_length=1024)


class ContainerJobStatus(TemporalContractModel):
    contract_version: Literal["v1"] = Field("v1", alias="contractVersion")
    job_id: str = Field(alias="jobId")
    state: ContainerJobState
    backend_kind: str | None = Field(None, alias="backendKind", max_length=64)
    backend_ref: str | None = Field(None, alias="backendRef", max_length=255)
    image: ImageObservation | None = None
    authorization: RegistryAuthorization | None = None
    # Absent for every CPU-only job; present whenever the caller requested a
    # GPU resource, including a job refused before the container started.
    gpu: GpuObservation | None = None
    terminal: TerminalOutcome | None = None
    publication: AuxiliaryOutcome = Field(default_factory=lambda: AuxiliaryOutcome(state="not_attempted"))
    cleanup: AuxiliaryOutcome = Field(default_factory=lambda: AuxiliaryOutcome(state="not_attempted"))
    logs_ref: str | None = Field(None, alias="logsRef", max_length=1024)
    artifacts_ref: str | None = Field(None, alias="artifactsRef", max_length=1024)
    updated_at: datetime = Field(alias="updatedAt")

    _valid_job_id = field_validator("job_id")(_validate_job_id)


class ContainerJobLogQuery(ContractModel):
    cursor: str | None = Field(None, max_length=512)
    limit: int = Field(100, ge=1, le=MAX_LOG_PAGE_ENTRIES)


class ContainerJobLogEntry(ContractModel):
    sequence: int = Field(ge=0)
    timestamp: datetime
    stream: Literal["stdout", "stderr", "system"]
    text: str = Field(max_length=8192)


class ContainerJobLogPage(ContractModel):
    job_id: str = Field(alias="jobId")
    entries: list[ContainerJobLogEntry] = Field(max_length=MAX_LOG_PAGE_ENTRIES)
    next_cursor: str | None = Field(None, alias="nextCursor", max_length=512)

    _valid_job_id = field_validator("job_id")(_validate_job_id)


class ArtifactCollectionStatus(StrEnum):
    """Per-output collection outcome for the durable output manifest (#3258)."""

    COLLECTED = "collected"
    MISSING = "missing"
    REJECTED = "rejected"
    TRUNCATED = "truncated"


class ContainerJobArtifact(ContractModel):
    name: str = Field(max_length=255)
    # ``artifact_ref`` is empty for outputs that were declared but not collected
    # (missing/rejected); the ``collection_status`` records why.
    artifact_ref: str | None = Field(None, alias="artifactRef", max_length=1024)
    size_bytes: int = Field(0, alias="sizeBytes", ge=0)
    # ``sha256`` is only present for successfully collected content.
    sha256: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    media_type: str | None = Field(None, alias="mediaType", max_length=255)
    relative_path: str | None = Field(None, alias="relativePath", max_length=1000)
    collection_status: ArtifactCollectionStatus = Field(
        ArtifactCollectionStatus.COLLECTED, alias="collectionStatus"
    )
    detail: str | None = Field(None, max_length=512)


class ContainerJobArtifactPage(ContractModel):
    job_id: str = Field(alias="jobId")
    artifacts: list[ContainerJobArtifact] = Field(max_length=MAX_ARTIFACT_PAGE_ENTRIES)
    next_cursor: str | None = Field(None, alias="nextCursor", max_length=512)
    publication: AuxiliaryOutcome

    _valid_job_id = field_validator("job_id")(_validate_job_id)


class ContainerJobCancelRequest(TemporalContractModel):
    idempotency_key: str = Field(alias="idempotencyKey", min_length=1, max_length=255)
    reason: str | None = Field(None, max_length=512)


class ContainerJobCancelResult(TemporalContractModel):
    job_id: str = Field(alias="jobId")
    state: ContainerJobState
    accepted: bool
    replayed: bool = False

    _valid_job_id = field_validator("job_id")(_validate_job_id)


class ContainerJobWorkflowInput(TemporalContractModel):
    """Compact input for the versioned ``MoonMind.ContainerJob`` workflow."""

    contract_version: Literal["v1"] = Field("v1", alias="contractVersion")
    job_id: str = Field(alias="jobId")
    owner: OwnerIdentity = Field(
        default_factory=lambda: OwnerIdentity(
            principalId="container_job", principalType="system"
        )
    )
    request: ContainerJobSubmitRequest
    registry_authorization: RegistryAuthorization | None = Field(
        None, alias="registryAuthorization"
    )
    # Image assessment target credential; separate from the job image's pull.
    target_authorization: RegistryAuthorization | None = Field(
        None, alias="targetAuthorization"
    )
    # None keeps histories started before workload credentials decodable.
    workload_credentials: tuple[WorkloadCredentialAuthorization, ...] | None = Field(
        None, alias="workloadCredentials", max_length=8
    )
    observe_interval_seconds: int = Field(
        10, alias="observeIntervalSeconds", ge=1, le=300
    )

    _valid_job_id = field_validator("job_id")(_validate_job_id)

    @model_validator(mode="before")
    @classmethod
    def normalize_v1_workspace_locator(cls, value: Any) -> Any:
        """Keep already-recorded v1 workflow histories decodable at the boundary."""
        if not isinstance(value, dict):
            return value
        payload = dict(value)
        request = payload.get("request")
        if not isinstance(request, dict):
            return payload
        request = dict(request)
        spec = request.get("spec")
        if not isinstance(spec, dict):
            return payload
        spec = dict(spec)
        locator = spec.get("workspaceRef")
        if not isinstance(locator, dict):
            return payload
        kind = locator.get("kind")
        if kind == "artifact-workspace" and locator.get("artifactRef"):
            spec["workspaceRef"] = {
                "kind": "external_state",
                "artifactRef": locator["artifactRef"],
            }
        elif kind in {"moonmind-session", "omnigent-session"} and locator.get(
            "sessionId"
        ):
            # The v1 backend resolved these opaque identities directly below its
            # authority root. External-state preserves that legacy resolution
            # without admitting the superseded vocabulary to new submissions.
            spec["workspaceRef"] = {
                "kind": "external_state",
                "artifactRef": locator["sessionId"],
            }
        request["spec"] = spec
        payload["request"] = request
        return payload

    @property
    def ownership_token(self) -> str:
        return f"{self.job_id}:{self.contract_version}"


class EgressDenialObservation(TemporalContractModel):
    """Compact pointer to a confirmed, durably published denial observation."""

    artifact_ref: str = Field(alias="artifactRef", min_length=1, max_length=1024)
    denied_connection_count: int = Field(alias="deniedConnectionCount", ge=1)


class ContainerJobActivityRequest(TemporalContractModel):
    """Typed, retry-safe request crossing a container-job Activity boundary."""

    contract_version: Literal["v1"] = Field("v1", alias="contractVersion")
    wait_for_capacity: bool = Field(False, alias="waitForCapacity")
    resolved_resources: ResourceLimits | None = Field(None, alias="resolvedResources")
    job_id: str = Field(alias="jobId")
    owner: OwnerIdentity = Field(
        default_factory=lambda: OwnerIdentity(
            principalId="container_job", principalType="system"
        )
    )
    ownership_token: str = Field(alias="ownershipToken", min_length=1, max_length=300)
    request: ContainerJobSubmitRequest
    registry_authorization: RegistryAuthorization | None = Field(
        None, alias="registryAuthorization"
    )
    # Image assessment target credential; separate from the job image's pull.
    target_authorization: RegistryAuthorization | None = Field(
        None, alias="targetAuthorization"
    )
    # None keeps histories started before workload credentials decodable.
    workload_credentials: tuple[WorkloadCredentialAuthorization, ...] | None = Field(
        None, alias="workloadCredentials", max_length=8
    )
    state: ContainerJobState | None = None
    resolved_workspace_ref: str | None = Field(
        None, alias="resolvedWorkspaceRef", max_length=1024
    )
    resolved_workspace_volume_name: str | None = Field(
        None, alias="resolvedWorkspaceVolumeName", max_length=255
    )
    resolved_workspace_volume_subpath: str | None = Field(
        None, alias="resolvedWorkspaceVolumeSubpath", max_length=1024
    )
    resolved_image_ref: str | None = Field(
        None, alias="resolvedImageRef", max_length=1024
    )
    resolved_cache_refs: tuple[str, ...] = Field(
        default_factory=tuple, alias="resolvedCacheRefs", max_length=32
    )
    image_observation: ImageObservation | None = Field(
        None, alias="imageObservation"
    )
    gpu_observation: GpuObservation | None = Field(None, alias="gpuObservation")
    container_ref: str | None = Field(None, alias="containerRef", max_length=1024)
    egress_attestation_ref: str | None = Field(
        None, alias="egressAttestationRef", max_length=1024
    )
    egress_denial_observation: EgressDenialObservation | None = Field(
        None, alias="egressDenialObservation"
    )
    terminal_state: ContainerJobState | None = Field(None, alias="terminalState")
    projection_sequence: int = Field(0, alias="projectionSequence", ge=0)
    publication_token: str | None = Field(
        None, alias="publicationToken", max_length=300
    )
    exit_code: int | None = Field(None, alias="exitCode")
    failure_class: ContainerJobFailureClass | None = Field(None, alias="failureClass")
    message: str | None = Field(None, max_length=2048)
    publication: AuxiliaryOutcome | None = None
    cleanup_outcome: AuxiliaryOutcome | None = Field(None, alias="cleanup")
    logs_ref: str | None = Field(None, alias="logsRef", max_length=1024)
    artifacts_ref: str | None = Field(None, alias="artifactsRef", max_length=1024)
    events_ref: str | None = Field(None, alias="eventsRef", max_length=1024)
    # Resumable live-log cursor carried across observe polls, and the compact
    # timing/probe observations threaded into the terminal projection (#3258).
    log_cursor: str | None = Field(None, alias="logCursor", max_length=512)
    workspace_probe: str | None = Field(
        None, alias="workspaceProbe", max_length=64
    )
    started_at: datetime | None = Field(None, alias="startedAt")
    finished_at: datetime | None = Field(None, alias="finishedAt")
    duration_ms: int | None = Field(None, alias="durationMs", ge=0)

    _valid_job_id = field_validator("job_id")(_validate_job_id)


class ContainerJobActivityResult(TemporalContractModel):
    """Bounded result returned by trusted container-job Activities."""

    contract_version: Literal["v1"] = Field("v1", alias="contractVersion")
    capacity_wait: str | None = Field(None, alias="capacityWait", max_length=2048)
    # A reconciled owned container must reach evidence publication even when
    # current authority forbids further execution.
    assessment_authority_denial: str | None = Field(
        None, alias="assessmentAuthorityDenial", max_length=2048
    )
    resolved_resources: ResourceLimits | None = Field(None, alias="resolvedResources")
    resolved_workspace_ref: str | None = Field(
        None, alias="resolvedWorkspaceRef", max_length=1024
    )
    resolved_workspace_volume_name: str | None = Field(
        None, alias="resolvedWorkspaceVolumeName", max_length=255
    )
    resolved_workspace_volume_subpath: str | None = Field(
        None, alias="resolvedWorkspaceVolumeSubpath", max_length=1024
    )
    resolved_image_ref: str | None = Field(
        None, alias="resolvedImageRef", max_length=1024
    )
    resolved_cache_refs: tuple[str, ...] = Field(
        default_factory=tuple, alias="resolvedCacheRefs", max_length=32
    )
    image_observation: ImageObservation | None = Field(
        None, alias="imageObservation"
    )
    gpu_observation: GpuObservation | None = Field(None, alias="gpuObservation")
    container_ref: str | None = Field(None, alias="containerRef", max_length=1024)
    running: bool | None = None
    terminal_state: ContainerJobState | None = Field(None, alias="terminalState")
    exit_code: int | None = Field(None, alias="exitCode")
    logs_ref: str | None = Field(None, alias="logsRef", max_length=1024)
    artifacts_ref: str | None = Field(None, alias="artifactsRef", max_length=1024)
    diagnostics_ref: str | None = Field(
        None, alias="diagnosticsRef", max_length=1024
    )
    egress_denial_observation: EgressDenialObservation | None = Field(
        None, alias="egressDenialObservation"
    )
    cleanup_succeeded: bool | None = Field(None, alias="cleanupSucceeded")
    # Durable observability-event journal ref (the terminal fallback for the
    # bounded live log stream) and the resumable live-log paging cursor (#3258).
    events_ref: str | None = Field(None, alias="eventsRef", max_length=1024)
    log_cursor: str | None = Field(None, alias="logCursor", max_length=512)
    # Non-sensitive workspace visibility probe result (never a source path) and
    # container start/end/duration timing observations (#3258).
    workspace_probe: str | None = Field(
        None, alias="workspaceProbe", max_length=64
    )
    started_at: datetime | None = Field(None, alias="startedAt")
    finished_at: datetime | None = Field(None, alias="finishedAt")
    duration_ms: int | None = Field(None, alias="durationMs", ge=0)


class ContainerJobWorkflowResult(TemporalContractModel):
    """Authoritative terminal snapshot; auxiliary failures cannot replace outcome."""

    contract_version: Literal["v1"] = Field("v1", alias="contractVersion")
    job_id: str = Field(alias="jobId")
    state: ContainerJobState
    terminal: TerminalOutcome
    publication: AuxiliaryOutcome
    cleanup: AuxiliaryOutcome
    logs_ref: str | None = Field(None, alias="logsRef", max_length=1024)
    artifacts_ref: str | None = Field(None, alias="artifactsRef", max_length=1024)
    projection_sequence: int = Field(alias="projectionSequence", ge=0)
    projection_repair_required: bool = Field(alias="projectionRepairRequired")

    _valid_job_id = field_validator("job_id")(_validate_job_id)


def container_job_workflow_id(job_id: str) -> str:
    """Return stable start-or-attach identity for a durable container job."""

    return f"container-job-workflow:{_validate_job_id(job_id)}"


def _reject_forbidden(value: Any, path: str = "request") -> None:
    if isinstance(value, dict):
        for raw_key, nested in value.items():
            key = re.sub(r"[^a-z0-9]", "", str(raw_key).lower())
            if key in _FORBIDDEN_KEYS or SENSITIVE_ENVIRONMENT_KEY_PATTERN.fullmatch(
                key
            ):
                raise ValueError(f"{path}.{raw_key} is forbidden")
            _reject_forbidden(nested, f"{path}.{raw_key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _reject_forbidden(nested, f"{path}[{index}]")


def ensure_temporal_safe(model: BaseModel) -> bytes:
    payload = model.model_dump(mode="json", by_alias=True, exclude_none=True)
    _reject_forbidden(payload)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > MAX_TEMPORAL_PAYLOAD_BYTES:
        raise ValueError(f"payload must serialize to <= {MAX_TEMPORAL_PAYLOAD_BYTES} bytes")
    return encoded
