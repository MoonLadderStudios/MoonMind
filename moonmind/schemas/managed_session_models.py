"""Canonical contracts for the shared managed session plane."""

from __future__ import annotations

import json
import posixpath
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from moonmind.schemas._validation import NonBlankStr, require_non_blank
from moonmind.schemas.container_job_models import OwnerIdentity
from moonmind.schemas.temporal_payload_policy import (
    MAX_TEMPORAL_METADATA_REF_CHARS,
    MAX_TEMPORAL_METADATA_STRING_CHARS,
    validate_compact_temporal_mapping,
)

HandoffSeedArtifactRef = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=MAX_TEMPORAL_METADATA_REF_CHARS,
    ),
]

def _validate_absolute_posix_path(value: str, *, field_name: str) -> str:
    normalized = require_non_blank(value, field_name=field_name).replace("\\", "/")
    normalized = posixpath.normpath(normalized)
    if not normalized.startswith("/"):
        raise ValueError(f"{field_name} must be an absolute path")
    return normalized

_RESERVED_SESSION_ENV_PREFIX = "MOONMIND_SESSION_"
CODEX_TURN_RUNTIME_SELECTION_CONTRACT = "codex.turn_runtime_selection.v1"
_PER_TURN_SESSION_ENV_KEYS = frozenset(
    {
        "MOONMIND_ACTIVE_SKILLS_DIR",
        "MOONMIND_STEP_EXECUTION_ID",
    }
)

def build_codex_managed_session_turn_environment(
    *,
    active_skills_dir: str | None,
    step_execution_id: str | None,
) -> dict[str, str]:
    """Build the bounded environment refreshed for each managed Codex turn."""

    environment: dict[str, str] = {}
    if active_skills_dir and active_skills_dir.strip():
        environment["MOONMIND_ACTIVE_SKILLS_DIR"] = active_skills_dir.strip()
    if step_execution_id and step_execution_id.strip():
        environment["MOONMIND_STEP_EXECUTION_ID"] = step_execution_id.strip()
    return environment

ManagedSessionControlAction = Literal[
    "start_session",
    "resume_session",
    "send_turn",
    "steer_turn",
    "interrupt_turn",
    "clear_session",
    "cancel_session",
    "terminate_session",
]
ManagedSessionRequestTrackingAction = ManagedSessionControlAction | Literal[
    "reconcile_session"
]

ManagedSessionControlMode = Literal["remote_container"]
ManagedSessionRuntimeFamily = Literal["codex"]
ManagedSessionRuntimeId = Literal["codex_cli"]
ManagedSessionProtocol = Literal["codex_app_server"]
ManagedSessionContainerBackend = Literal["docker"]
ManagedSessionWorkloadMode = Literal[
    "container-jobs",
    "no-docker",
    "kubernetes-job",
]
ManagedGitHubCredentialSource = Literal["secret_ref", "managed_secret", "environment"]
ManagedSessionHandleStatus = Literal[
    "launching",
    "ready",
    "busy",
    "clearing",
    "interrupted",
    "terminating",
    "terminated",
    "failed",
]
ManagedSessionTurnStatus = Literal[
    "accepted",
    "running",
    "completed",
    "interrupted",
    "failed",
]
ManagedSessionRecordStatus = Literal[
    "launching",
    "ready",
    "busy",
    "terminating",
    "terminated",
    "degraded",
    "failed",
]
ManagedSessionRequestTrackingStatus = Literal[
    "accepted",
    "completed",
    "failed",
    "superseded",
]

MANAGED_SESSION_CONTROL_ACTIONS: tuple[ManagedSessionControlAction, ...] = (
    "start_session",
    "resume_session",
    "send_turn",
    "steer_turn",
    "interrupt_turn",
    "clear_session",
    "cancel_session",
    "terminate_session",
)
CODEX_MANAGED_SESSION_CONTROL_ACTIONS = MANAGED_SESSION_CONTROL_ACTIONS

CodexManagedSessionWorkflowStatus = Literal[
    "initializing",
    "active",
    "clearing",
    "terminating",
    "terminated",
]

def canonical_managed_session_runtime_id(
    runtime_id: str,
) -> ManagedSessionRuntimeId | None:
    """Return the canonical runtime ID for workflow-scoped managed sessions."""

    normalized = str(runtime_id or "").strip().lower().replace("-", "_")
    if normalized in {"codex", "codex_cli"}:
        return "codex_cli"
    return None


def canonical_codex_managed_runtime_id(runtime_id: str) -> str | None:
    """Return the canonical managed-session runtime ID for Codex."""

    normalized = str(runtime_id or "").strip().lower().replace("-", "_")
    if normalized in {"codex", "codex_cli"}:
        return "codex_cli"
    return None


def managed_session_runtime_family_for_runtime_id(
    runtime_id: str,
) -> ManagedSessionRuntimeFamily:
    """Return the managed-session runtime family for a canonical runtime ID."""

    canonical = canonical_managed_session_runtime_id(runtime_id)
    if canonical == "codex_cli":
        return "codex"
    raise ValueError("runtimeId must identify a managed-session runtime")

_ASSISTANT_TEXT_METADATA_KEYS = frozenset({"assistantText", "lastAssistantText"})
_ASSISTANT_TEXT_METADATA_MAX_BYTES = 8 * 1024
_OBSERVABILITY_EVENTS_METADATA_KEY = "observabilityEvents"
_OBSERVABILITY_EVENTS_MAX_BYTES = 4 * 1024
_OBSERVABILITY_EVENT_TEXT_MAX_CHARS = 500
_OBSERVABILITY_EVENT_METADATA_VALUE_MAX_CHARS = 500
_OBSERVABILITY_EVENT_METADATA_MAX_KEYS = 12
_OBSERVABILITY_EVENT_METADATA_KEYS = frozenset(
    {
        "activeTurnId",
        "kind",
        "metadata",
        "text",
        "turnId",
        "type",
    }
)

def _truncate_utf8_text(value: str, *, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore")

def _truncate_json_text(value: str, *, max_bytes: int) -> str:
    if len(json.dumps(value, allow_nan=False).encode("utf-8")) <= max_bytes:
        return value
    low = 0
    high = len(value)
    while low < high:
        midpoint = (low + high + 1) // 2
        candidate = value[:midpoint]
        encoded_size = len(json.dumps(candidate, allow_nan=False).encode("utf-8"))
        if encoded_size <= max_bytes:
            low = midpoint
        else:
            high = midpoint - 1
    return value[:low]

def _compact_observability_event_metadata(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    compact: dict[str, Any] = {}
    for raw_key, raw_value in value.items():
        if len(compact) >= _OBSERVABILITY_EVENT_METADATA_MAX_KEYS:
            break
        key = str(raw_key).strip()
        if not key:
            continue
        if raw_value is None:
            continue
        if isinstance(raw_value, str):
            text = raw_value.strip()
            if not text:
                continue
            compact[key] = text[:_OBSERVABILITY_EVENT_METADATA_VALUE_MAX_CHARS]
            continue
        if isinstance(raw_value, (bool, int, float)):
            compact[key] = raw_value
            continue
        if isinstance(raw_value, (dict, list, tuple)) and raw_value:
            compact[key] = raw_value
    return compact or None

def _compact_observability_event(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    compact: dict[str, Any] = {}
    for key in _OBSERVABILITY_EVENT_METADATA_KEYS:
        raw_value = value.get(key)
        if raw_value is None:
            continue
        if key in {"kind", "type", "turnId", "activeTurnId"}:
            text = str(raw_value).strip()
            if text:
                compact[key] = text[:_OBSERVABILITY_EVENT_METADATA_VALUE_MAX_CHARS]
            continue
        if key == "text":
            text = str(raw_value).strip()
            if not text:
                continue
            compact["textLength"] = len(text)
            if (value.get("kind") or value.get("type")) != "assistant_message_delta":
                compact["text"] = text[:_OBSERVABILITY_EVENT_TEXT_MAX_CHARS]
            continue
        if key == "metadata":
            event_metadata = _compact_observability_event_metadata(raw_value)
            if event_metadata is not None:
                compact[key] = event_metadata
    return compact or None

def _compact_observability_events(value: Any) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(value, list):
        return ([], 0)
    compact_events: list[dict[str, Any]] = []
    for raw_event in value:
        event = _compact_observability_event(raw_event)
        if event is None:
            continue
        candidate = [*compact_events, event]
        try:
            encoded_size = len(
                json.dumps(
                    candidate,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            )
        except (TypeError, ValueError):
            continue
        if encoded_size > _OBSERVABILITY_EVENTS_MAX_BYTES:
            break
        compact_events.append(event)
    return (compact_events, len(value) - len(compact_events))

def _compact_managed_session_metadata(
    value: dict[str, Any],
) -> dict[str, Any]:
    """Clamp provider assistant text snippets before Temporal payload validation."""

    normalized = dict(value)
    for key in _ASSISTANT_TEXT_METADATA_KEYS:
        raw_text = normalized.get(key)
        if not isinstance(raw_text, str):
            continue
        original_chars = len(raw_text)
        compact_text = raw_text[:MAX_TEMPORAL_METADATA_STRING_CHARS]
        compact_text = _truncate_utf8_text(
            compact_text,
            max_bytes=_ASSISTANT_TEXT_METADATA_MAX_BYTES,
        )
        compact_text = _truncate_json_text(
            compact_text,
            max_bytes=_ASSISTANT_TEXT_METADATA_MAX_BYTES,
        )
        if compact_text != raw_text:
            normalized[key] = compact_text
            normalized[f"{key}Truncated"] = True
            normalized[f"{key}OriginalChars"] = original_chars
    if _OBSERVABILITY_EVENTS_METADATA_KEY in normalized:
        compact_events, omitted_count = _compact_observability_events(
            normalized.get(_OBSERVABILITY_EVENTS_METADATA_KEY)
        )
        if compact_events:
            normalized[_OBSERVABILITY_EVENTS_METADATA_KEY] = compact_events
        else:
            normalized.pop(_OBSERVABILITY_EVENTS_METADATA_KEY, None)
        if omitted_count > 0:
            normalized["observabilityEventsOmittedCount"] = omitted_count
    return normalized

class ManagedSessionPlaneContract(BaseModel):
    """Shared workflow-scoped managed session plane contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    runtime_family: ManagedSessionRuntimeFamily = "codex"
    protocol: ManagedSessionProtocol = "codex_app_server"
    container_backend: ManagedSessionContainerBackend = "docker"
    session_scope: Literal["task"] = "task"
    session_container_policy: Literal["one_container_per_task"] = (
        "one_container_per_task"
    )
    cross_task_reuse: Literal[False] = False
    log_authority: Literal["artifact_first"] = "artifact_first"
    continuity_authority: Literal["artifact_first"] = "artifact_first"
    durable_state_rule: Literal[
        "artifacts_and_bounded_workflow_metadata_are_authoritative"
    ] = "artifacts_and_bounded_workflow_metadata_are_authoritative"
    clear_behavior: Literal["new_thread_same_container_new_epoch"] = (
        "new_thread_same_container_new_epoch"
    )
    control_actions: tuple[ManagedSessionControlAction, ...] = (
        MANAGED_SESSION_CONTROL_ACTIONS
    )

    @model_validator(mode="after")
    def _freeze_values(self) -> "ManagedSessionPlaneContract":
        if self.control_actions != MANAGED_SESSION_CONTROL_ACTIONS:
            raise ValueError(
                "control_actions must match the canonical managed-session action set"
            )
        return self


CodexManagedSessionPlaneContract = ManagedSessionPlaneContract

class CodexManagedSessionState(BaseModel):
    """Identity and continuity state for one workflow-scoped Codex session."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session_id: NonBlankStr = Field(..., alias="sessionId")
    session_epoch: int = Field(..., alias="sessionEpoch", ge=1)
    container_id: NonBlankStr = Field(..., alias="containerId")
    thread_id: NonBlankStr = Field(..., alias="threadId")
    active_turn_id: NonBlankStr | None = Field(None, alias="activeTurnId")

    def clear_session(self, *, new_thread_id: str) -> "CodexManagedSessionState":
        """Advance to a new session epoch inside the existing container."""

        normalized_thread_id = require_non_blank(
            new_thread_id, field_name="threadId"
        )
        if normalized_thread_id == self.thread_id:
            raise ValueError("clear_session must create a new threadId")
        return self.model_copy(
            update={
                "session_epoch": self.session_epoch + 1,
                "thread_id": normalized_thread_id,
                "active_turn_id": None,
            }
        )

class _CodexManagedSessionRemoteContract(BaseModel):
    """Base model that freezes the remote-container managed-session boundary."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    runtime_family: ManagedSessionRuntimeFamily = Field("codex", alias="runtimeFamily")
    protocol: ManagedSessionProtocol = Field(
        "codex_app_server", alias="protocol"
    )
    container_backend: ManagedSessionContainerBackend = Field(
        "docker", alias="containerBackend"
    )
    control_mode: ManagedSessionControlMode = Field(
        "remote_container", alias="controlMode"
    )

    @field_validator("metadata", mode="after", check_fields=False)
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_compact_temporal_mapping(
            _compact_managed_session_metadata(value),
            field_name="metadata",
        )

class CodexManagedSessionLocator(_CodexManagedSessionRemoteContract):
    """Canonical bounded identity for addressing one managed session remotely."""

    session_id: NonBlankStr = Field(..., alias="sessionId")
    session_epoch: int = Field(..., alias="sessionEpoch", ge=1)
    container_id: NonBlankStr = Field(..., alias="containerId")
    thread_id: NonBlankStr = Field(..., alias="threadId")

class ManagedGitHubCredentialDescriptor(BaseModel):
    """Non-sensitive launch-time GitHub credential materialization descriptor."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source: ManagedGitHubCredentialSource
    secret_ref: NonBlankStr | None = Field(None, alias="secretRef")
    env_var: NonBlankStr | None = Field(None, alias="envVar")
    required: bool = False

    @model_validator(mode="after")
    def _validate_descriptor(self) -> "ManagedGitHubCredentialDescriptor":
        if self.source == "secret_ref" and not self.secret_ref:
            raise ValueError("githubCredential.secretRef is required")
        if self.source != "secret_ref" and self.secret_ref:
            raise ValueError(
                "githubCredential.secretRef is only valid for source=secret_ref"
            )
        if self.source == "environment":
            self.env_var = require_non_blank(
                self.env_var or "GITHUB_TOKEN",
                field_name="githubCredential.envVar",
            )
        elif self.env_var:
            raise ValueError(
                "githubCredential.envVar is only valid for source=environment"
            )
        return self


ManagedSessionDockerCapabilityMode = Literal[
    "sidecar-dind",
    "sidecar-dind-rootless",
]
ManagedSessionDockerState = Literal[
    "not_allowed",
    "not_started",
    "starting",
    "ready",
    "failed",
]


class ManagedSessionEnsureDockerSidecarRequest(BaseModel):
    """Replay-compatible request retained for pre-cutover workflow histories."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session_id: NonBlankStr = Field(..., alias="sessionId")
    session_epoch: int = Field(..., alias="sessionEpoch", ge=1)
    container_id: NonBlankStr = Field(..., alias="containerId")
    thread_id: NonBlankStr | None = Field(None, alias="threadId")
    reason: NonBlankStr | None = Field(None, alias="reason")
    compose_required: bool = Field(False, alias="composeRequired")


class ManagedSessionDockerDaemonStatus(BaseModel):
    """Observed readiness for a replay-compatible Docker sidecar."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    ready: bool = Field(False, alias="ready")
    version: str = Field("", alias="version")


class ManagedSessionEnsureDockerSidecarResponse(BaseModel):
    """Replay-compatible result for already-scheduled sidecar Activities."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    state: ManagedSessionDockerState = Field(..., alias="state")
    docker_host: str | None = Field(None, alias="dockerHost")
    mode: ManagedSessionDockerCapabilityMode = Field("sidecar-dind", alias="mode")
    compose_available: bool = Field(False, alias="composeAvailable")
    daemon: ManagedSessionDockerDaemonStatus = Field(
        default_factory=ManagedSessionDockerDaemonStatus,
        alias="daemon",
    )
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")

class LaunchCodexManagedSessionRequest(_CodexManagedSessionRemoteContract):
    """Launch contract for a workflow-scoped remote Codex session container."""

    agent_run_id: NonBlankStr = Field(..., alias="agentRunId")
    workflow_id: NonBlankStr | None = Field(None, alias="workflowId")
    session_id: NonBlankStr = Field(..., alias="sessionId")
    session_epoch: int = Field(1, alias="sessionEpoch", ge=1)
    thread_id: NonBlankStr = Field(..., alias="threadId")
    replace_existing: bool = Field(False, alias="replaceExisting")
    workspace_path: NonBlankStr = Field(..., alias="workspacePath")
    session_workspace_path: NonBlankStr = Field(
        ..., alias="sessionWorkspacePath"
    )
    artifact_spool_path: NonBlankStr = Field(..., alias="artifactSpoolPath")
    codex_home_path: NonBlankStr = Field(..., alias="codexHomePath")
    image_ref: NonBlankStr = Field(..., alias="imageRef")
    workload_mode: ManagedSessionWorkloadMode = Field(
        "container-jobs", alias="workloadMode"
    )
    required_capabilities: tuple[NonBlankStr, ...] | None = Field(
        None,
        alias="requiredCapabilities",
    )
    execution_fanout_authorization: dict[str, Any] | None = Field(
        None,
        alias="executionFanoutAuthorization",
    )
    # Operator-admitted assessment scope from the trusted step policy; the
    # controller signs it into the session's container-job capability.
    container_job_assessment_scope: dict[str, Any] | None = Field(
        None,
        alias="containerJobAssessmentScope",
    )
    container_job_owner: OwnerIdentity | None = Field(
        None, alias="containerJobOwner"
    )
    turn_completion_timeout_seconds: int = Field(
        3600,
        alias="turnCompletionTimeoutSeconds",
        ge=1,
    )
    environment: dict[str, str] = Field(default_factory=dict, alias="environment")
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")
    github_credential: ManagedGitHubCredentialDescriptor | None = Field(
        None,
        alias="githubCredential",
    )
    workspace_spec: dict[str, Any] = Field(default_factory=dict, alias="workspaceSpec")

    @model_validator(mode="after")
    def _normalize_environment(self) -> "LaunchCodexManagedSessionRequest":
        self.workspace_path = _validate_absolute_posix_path(
            self.workspace_path,
            field_name="workspacePath",
        )
        self.session_workspace_path = _validate_absolute_posix_path(
            self.session_workspace_path,
            field_name="sessionWorkspacePath",
        )
        self.artifact_spool_path = _validate_absolute_posix_path(
            self.artifact_spool_path,
            field_name="artifactSpoolPath",
        )
        self.codex_home_path = _validate_absolute_posix_path(
            self.codex_home_path,
            field_name="codexHomePath",
        )
        normalized: dict[str, str] = {}
        for raw_key, raw_value in self.environment.items():
            key = require_non_blank(str(raw_key), field_name="environment key")
            value = str(raw_value)
            if key.startswith(_RESERVED_SESSION_ENV_PREFIX):
                raise ValueError(
                    "environment cannot override reserved session keys: " + key
                )
            if key == "MANAGED_AUTH_VOLUME_PATH":
                value = _validate_absolute_posix_path(
                    value,
                    field_name="environment.MANAGED_AUTH_VOLUME_PATH",
                )
                if value == self.codex_home_path:
                    raise ValueError(
                        "environment.MANAGED_AUTH_VOLUME_PATH must not equal "
                        "codexHomePath"
                    )
            normalized[key] = value
        self.environment = normalized
        self.workspace_spec = (
            dict(self.workspace_spec)
            if isinstance(self.workspace_spec, dict)
            else {}
        )
        return self

class SendCodexManagedSessionTurnRequest(CodexManagedSessionLocator):
    """Send a new turn to the remote session container."""

    # Session snapshots may report the valid initial epoch before the first
    # persisted transition.
    session_epoch: int = Field(..., alias="sessionEpoch", ge=0)
    instructions: NonBlankStr = Field(..., alias="instructions")
    reason: NonBlankStr | None = Field(None, alias="reason")
    request_id: NonBlankStr | None = Field(None, alias="requestId")
    model: str | None = Field(None, alias="model")
    effort: str | None = Field(None, alias="effort")
    bridge_publication: dict[str, Any] | None = Field(
        None, alias="bridgePublication"
    )
    environment: dict[str, str] = Field(default_factory=dict, alias="environment")

    @field_validator("model", "effort")
    @classmethod
    def _validate_runtime_selection(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("runtime selection value must not be blank")
        return value

    @field_validator("environment")
    @classmethod
    def _normalize_per_turn_environment(
        cls,
        value: dict[str, str],
    ) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for raw_key, raw_value in value.items():
            key = require_non_blank(str(raw_key), field_name="environment key")
            if key not in _PER_TURN_SESSION_ENV_KEYS:
                raise ValueError(f"environment key is not allowed: {key}")
            normalized_value = require_non_blank(
                str(raw_value),
                field_name=f"environment.{key}",
            )
            if key == "MOONMIND_ACTIVE_SKILLS_DIR":
                normalized_value = _validate_absolute_posix_path(
                    normalized_value,
                    field_name=f"environment.{key}",
                )
            normalized[key] = normalized_value
        return normalized

class SteerCodexManagedSessionTurnRequest(CodexManagedSessionLocator):
    """Provide follow-up steering to an in-flight turn."""

    turn_id: NonBlankStr = Field(..., alias="turnId")
    instructions: NonBlankStr = Field(..., alias="instructions")
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")

class InterruptCodexManagedSessionTurnRequest(CodexManagedSessionLocator):
    """Interrupt an in-flight turn on the remote session container."""

    turn_id: NonBlankStr = Field(..., alias="turnId")
    reason: NonBlankStr | None = Field(None, alias="reason")

class CodexManagedSessionClearRequest(CodexManagedSessionLocator):
    """Explicit session clear/reset request with a new thread boundary."""

    new_thread_id: NonBlankStr = Field(..., alias="newThreadId")
    reason: NonBlankStr | None = Field(None, alias="reason")
    request_id: NonBlankStr | None = Field(None, alias="requestId")

    @model_validator(mode="after")
    def _require_new_thread(self) -> "CodexManagedSessionClearRequest":
        if self.new_thread_id == self.thread_id:
            raise ValueError("newThreadId must differ from threadId")
        return self

class TerminateCodexManagedSessionRequest(CodexManagedSessionLocator):
    """Terminate a remote managed session container."""

    reason: NonBlankStr | None = Field(None, alias="reason")

class FetchCodexManagedSessionSummaryRequest(CodexManagedSessionLocator):
    """Fetch the latest continuity summary/checkpoint refs for one session."""

    include_artifact_refs: bool = Field(True, alias="includeArtifactRefs")

class PublishCodexManagedSessionArtifactsRequest(CodexManagedSessionLocator):
    """Publish continuity artifacts for the remote session container."""

    agent_run_id: NonBlankStr | None = Field(None, alias="agentRunId")
    step_run_id: NonBlankStr | None = Field(None, alias="stepRunId")
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")

class CodexManagedSessionHandle(_CodexManagedSessionRemoteContract):
    """Remote managed-session handle returned by launch/status/clear/terminate."""

    session_state: CodexManagedSessionState = Field(..., alias="sessionState")
    status: ManagedSessionHandleStatus = Field(..., alias="status")
    image_ref: NonBlankStr | None = Field(None, alias="imageRef")
    control_url: NonBlankStr | None = Field(None, alias="controlUrl")
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")

class CodexManagedSessionTurnResponse(_CodexManagedSessionRemoteContract):
    """Typed response for turn send/steer/interrupt activity calls."""

    session_state: CodexManagedSessionState = Field(..., alias="sessionState")
    turn_id: NonBlankStr = Field(..., alias="turnId")
    status: ManagedSessionTurnStatus = Field(..., alias="status")
    output_refs: tuple[NonBlankStr, ...] = Field(default=(), alias="outputRefs")
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")

class CodexManagedSessionSummary(_CodexManagedSessionRemoteContract):
    """Latest continuity projection refs for one managed session."""

    session_state: CodexManagedSessionState = Field(..., alias="sessionState")
    latest_summary_ref: NonBlankStr | None = Field(None, alias="latestSummaryRef")
    latest_checkpoint_ref: NonBlankStr | None = Field(
        None, alias="latestCheckpointRef"
    )
    latest_control_event_ref: NonBlankStr | None = Field(
        None, alias="latestControlEventRef"
    )
    latest_reset_boundary_ref: NonBlankStr | None = Field(
        None, alias="latestResetBoundaryRef"
    )
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")

class CodexManagedSessionArtifactsPublication(_CodexManagedSessionRemoteContract):
    """Artifact publication result for one managed session."""

    session_state: CodexManagedSessionState = Field(..., alias="sessionState")
    published_artifact_refs: tuple[NonBlankStr, ...] = Field(
        default=(), alias="publishedArtifactRefs"
    )
    latest_summary_ref: NonBlankStr | None = Field(None, alias="latestSummaryRef")
    latest_checkpoint_ref: NonBlankStr | None = Field(
        None, alias="latestCheckpointRef"
    )
    latest_control_event_ref: NonBlankStr | None = Field(
        None, alias="latestControlEventRef"
    )
    latest_reset_boundary_ref: NonBlankStr | None = Field(
        None, alias="latestResetBoundaryRef"
    )
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")

class CodexManagedSessionRecord(BaseModel):
    """Durable session-level supervision record for one managed session."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session_id: NonBlankStr = Field(..., alias="sessionId")
    session_epoch: int = Field(..., alias="sessionEpoch", ge=1)
    agent_run_id: NonBlankStr = Field(..., alias="agentRunId")
    container_id: NonBlankStr = Field(..., alias="containerId")
    thread_id: NonBlankStr = Field(..., alias="threadId")
    runtime_id: NonBlankStr = Field(..., alias="runtimeId")
    image_ref: NonBlankStr = Field(..., alias="imageRef")
    control_url: NonBlankStr = Field(..., alias="controlUrl")
    status: ManagedSessionRecordStatus = Field(..., alias="status")
    workspace_path: NonBlankStr = Field(..., alias="workspacePath")
    session_workspace_path: NonBlankStr = Field(..., alias="sessionWorkspacePath")
    artifact_spool_path: NonBlankStr = Field(..., alias="artifactSpoolPath")
    stdout_artifact_ref: str | None = Field(None, alias="stdoutArtifactRef")
    stderr_artifact_ref: str | None = Field(None, alias="stderrArtifactRef")
    diagnostics_ref: str | None = Field(None, alias="diagnosticsRef")
    observability_events_ref: str | None = Field(
        None,
        alias="observabilityEventsRef",
    )
    latest_summary_ref: str | None = Field(None, alias="latestSummaryRef")
    latest_checkpoint_ref: str | None = Field(None, alias="latestCheckpointRef")
    latest_control_event_ref: str | None = Field(None, alias="latestControlEventRef")
    latest_reset_boundary_ref: str | None = Field(None, alias="latestResetBoundaryRef")
    active_turn_id: str | None = Field(None, alias="activeTurnId")
    last_log_offset: int | None = Field(None, alias="lastLogOffset", ge=0)
    stdout_log_offset: int | None = Field(None, alias="stdoutLogOffset", ge=0)
    stderr_log_offset: int | None = Field(None, alias="stderrLogOffset", ge=0)
    last_log_at: datetime | None = Field(None, alias="lastLogAt")
    error_message: str | None = Field(None, alias="errorMessage")
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")
    started_at: datetime = Field(..., alias="startedAt")
    updated_at: datetime | None = Field(None, alias="updatedAt")

    @field_validator("metadata", mode="after")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_compact_temporal_mapping(value, field_name="metadata")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionRecord":
        self.session_id = require_non_blank(self.session_id, field_name="sessionId")
        self.agent_run_id = require_non_blank(self.agent_run_id, field_name="agentRunId")
        self.container_id = require_non_blank(self.container_id, field_name="containerId")
        self.thread_id = require_non_blank(self.thread_id, field_name="threadId")
        runtime_id = canonical_managed_session_runtime_id(self.runtime_id)
        if runtime_id is None:
            raise ValueError("runtimeId must identify a managed-session runtime")
        self.runtime_id = runtime_id
        self.image_ref = require_non_blank(self.image_ref, field_name="imageRef")
        self.control_url = require_non_blank(self.control_url, field_name="controlUrl")
        self.workspace_path = require_non_blank(self.workspace_path, field_name="workspacePath")
        self.session_workspace_path = require_non_blank(
            self.session_workspace_path,
            field_name="sessionWorkspacePath",
        )
        self.artifact_spool_path = require_non_blank(
            self.artifact_spool_path,
            field_name="artifactSpoolPath",
        )
        if self.stdout_artifact_ref is not None:
            self.stdout_artifact_ref = require_non_blank(
                self.stdout_artifact_ref,
                field_name="stdoutArtifactRef",
            )
        if self.stderr_artifact_ref is not None:
            self.stderr_artifact_ref = require_non_blank(
                self.stderr_artifact_ref,
                field_name="stderrArtifactRef",
            )
        if self.diagnostics_ref is not None:
            self.diagnostics_ref = require_non_blank(
                self.diagnostics_ref,
                field_name="diagnosticsRef",
            )
        if self.observability_events_ref is not None:
            self.observability_events_ref = require_non_blank(
                self.observability_events_ref,
                field_name="observabilityEventsRef",
            )
        if self.latest_summary_ref is not None:
            self.latest_summary_ref = require_non_blank(
                self.latest_summary_ref,
                field_name="latestSummaryRef",
            )
        if self.latest_checkpoint_ref is not None:
            self.latest_checkpoint_ref = require_non_blank(
                self.latest_checkpoint_ref,
                field_name="latestCheckpointRef",
            )
        if self.latest_control_event_ref is not None:
            self.latest_control_event_ref = require_non_blank(
                self.latest_control_event_ref,
                field_name="latestControlEventRef",
            )
        if self.latest_reset_boundary_ref is not None:
            self.latest_reset_boundary_ref = require_non_blank(
                self.latest_reset_boundary_ref,
                field_name="latestResetBoundaryRef",
            )
        if self.active_turn_id is not None:
            self.active_turn_id = require_non_blank(
                self.active_turn_id,
                field_name="activeTurnId",
            )
        if self.error_message is not None:
            self.error_message = require_non_blank(
                self.error_message,
                field_name="errorMessage",
            )
        if self.started_at.tzinfo is None:
            self.started_at = self.started_at.replace(tzinfo=UTC)
        if self.last_log_at is not None and self.last_log_at.tzinfo is None:
            self.last_log_at = self.last_log_at.replace(tzinfo=UTC)
        if self.updated_at is not None and self.updated_at.tzinfo is None:
            self.updated_at = self.updated_at.replace(tzinfo=UTC)
        return self

    def session_state(self) -> CodexManagedSessionState:
        return CodexManagedSessionState(
            sessionId=self.session_id,
            sessionEpoch=self.session_epoch,
            containerId=self.container_id,
            threadId=self.thread_id,
            activeTurnId=self.active_turn_id,
        )

    def published_artifact_refs(self) -> tuple[str, ...]:
        refs: list[str] = []
        for ref in (
            self.stdout_artifact_ref,
            self.stderr_artifact_ref,
            self.diagnostics_ref,
            self.observability_events_ref,
            self.latest_summary_ref,
            self.latest_checkpoint_ref,
            self.latest_control_event_ref,
            self.latest_reset_boundary_ref,
        ):
            if ref and ref not in refs:
                refs.append(ref)
        return tuple(refs)

class CodexManagedSessionBinding(BaseModel):
    """Bounded workflow-scoped session binding passed across workflow boundaries."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow_id: NonBlankStr = Field(..., alias="workflowId")
    agent_run_id: NonBlankStr = Field(..., alias="agentRunId")
    session_id: NonBlankStr = Field(..., alias="sessionId")
    session_epoch: int = Field(1, alias="sessionEpoch", ge=1)
    runtime_id: NonBlankStr = Field(..., alias="runtimeId")
    execution_profile_ref: str | None = Field(None, alias="executionProfileRef")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionBinding":
        self.workflow_id = require_non_blank(self.workflow_id, field_name="workflowId")
        self.agent_run_id = require_non_blank(self.agent_run_id, field_name="agentRunId")
        self.session_id = require_non_blank(self.session_id, field_name="sessionId")
        runtime_id = canonical_managed_session_runtime_id(self.runtime_id)
        if runtime_id is None:
            raise ValueError("runtimeId must identify a managed-session runtime")
        self.runtime_id = runtime_id
        if self.execution_profile_ref is not None:
            self.execution_profile_ref = require_non_blank(
                self.execution_profile_ref,
                field_name="executionProfileRef",
            )
        return self

    @classmethod
    def from_input(
        cls,
        *,
        workflow_id: str,
        session_input: "CodexManagedSessionWorkflowInput",
    ) -> "CodexManagedSessionBinding":
        runtime_id = session_input.runtime_id
        session_id = session_input.session_id or f"sess:{session_input.agent_run_id}:{runtime_id}"
        return cls(
            workflowId=workflow_id,
            agentRunId=session_input.agent_run_id,
            sessionId=session_id,
            sessionEpoch=session_input.session_epoch,
            runtimeId=runtime_id,
            executionProfileRef=session_input.execution_profile_ref,
        )

class CodexManagedSessionWorkflowInput(BaseModel):
    """Workflow input for one workflow-scoped managed runtime session."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    agent_run_id: NonBlankStr = Field(..., alias="agentRunId")
    runtime_id: NonBlankStr = Field(..., alias="runtimeId")
    execution_profile_ref: str | None = Field(None, alias="executionProfileRef")
    session_id: str | None = Field(None, alias="sessionId")
    session_epoch: int = Field(1, alias="sessionEpoch", ge=1)
    container_id: str | None = Field(None, alias="containerId")
    thread_id: str | None = Field(None, alias="threadId")
    active_turn_id: str | None = Field(None, alias="activeTurnId")
    last_control_action: ManagedSessionControlAction | None = Field(
        None, alias="lastControlAction"
    )
    last_control_reason: str | None = Field(None, alias="lastControlReason")
    latest_summary_ref: str | None = Field(None, alias="latestSummaryRef")
    latest_checkpoint_ref: str | None = Field(None, alias="latestCheckpointRef")
    latest_control_event_ref: str | None = Field(None, alias="latestControlEventRef")
    latest_reset_boundary_ref: str | None = Field(None, alias="latestResetBoundaryRef")
    continue_as_new_event_threshold: int | None = Field(
        None, alias="continueAsNewEventThreshold", ge=1
    )
    request_tracking_state: tuple["CodexManagedSessionRequestTrackingEntry", ...] = Field(
        default=(), alias="requestTrackingState"
    )

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionWorkflowInput":
        self.agent_run_id = require_non_blank(self.agent_run_id, field_name="agentRunId")
        runtime_id = canonical_managed_session_runtime_id(self.runtime_id)
        if runtime_id is None:
            raise ValueError("runtimeId must identify a managed-session runtime")
        self.runtime_id = runtime_id
        if self.execution_profile_ref is not None:
            self.execution_profile_ref = require_non_blank(
                self.execution_profile_ref,
                field_name="executionProfileRef",
            )
        if self.session_id is not None:
            self.session_id = require_non_blank(self.session_id, field_name="sessionId")
        if self.container_id is not None:
            self.container_id = require_non_blank(
                self.container_id,
                field_name="containerId",
            )
        if self.thread_id is not None:
            self.thread_id = require_non_blank(self.thread_id, field_name="threadId")
        if self.active_turn_id is not None:
            self.active_turn_id = require_non_blank(
                self.active_turn_id,
                field_name="activeTurnId",
            )
        if self.last_control_reason is not None:
            self.last_control_reason = require_non_blank(
                self.last_control_reason,
                field_name="lastControlReason",
            )
        if self.latest_summary_ref is not None:
            self.latest_summary_ref = require_non_blank(
                self.latest_summary_ref,
                field_name="latestSummaryRef",
            )
        if self.latest_checkpoint_ref is not None:
            self.latest_checkpoint_ref = require_non_blank(
                self.latest_checkpoint_ref,
                field_name="latestCheckpointRef",
            )
        if self.latest_control_event_ref is not None:
            self.latest_control_event_ref = require_non_blank(
                self.latest_control_event_ref,
                field_name="latestControlEventRef",
            )
        if self.latest_reset_boundary_ref is not None:
            self.latest_reset_boundary_ref = require_non_blank(
                self.latest_reset_boundary_ref,
                field_name="latestResetBoundaryRef",
            )
        return self

class CodexManagedSessionRequestTrackingEntry(BaseModel):
    """Compact metadata for an identified mutating control request."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    request_id: NonBlankStr = Field(..., alias="requestId")
    action: ManagedSessionRequestTrackingAction = Field(..., alias="action")
    session_epoch: int = Field(..., alias="sessionEpoch", ge=1)
    status: ManagedSessionRequestTrackingStatus = Field(..., alias="status")
    result_ref: str | None = Field(None, alias="resultRef")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionRequestTrackingEntry":
        self.request_id = require_non_blank(self.request_id, field_name="requestId")
        if self.result_ref is not None:
            self.result_ref = require_non_blank(self.result_ref, field_name="resultRef")
        return self

class CodexManagedSessionSendFollowUpRequest(BaseModel):
    """Typed workflow update request for sending a follow-up turn."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    message: NonBlankStr = Field(..., alias="message")
    reason: str | None = Field(None, alias="reason")
    request_id: str | None = Field(None, alias="requestId")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionSendFollowUpRequest":
        if self.reason is not None:
            self.reason = require_non_blank(self.reason, field_name="reason")
        if self.request_id is not None:
            self.request_id = require_non_blank(self.request_id, field_name="requestId")
        return self

class CodexManagedSessionInterruptRequest(BaseModel):
    """Typed workflow update request for interrupting an active turn."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session_epoch: int = Field(..., alias="sessionEpoch", ge=1)
    reason: str | None = Field(None, alias="reason")
    request_id: str | None = Field(None, alias="requestId")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionInterruptRequest":
        if self.reason is not None:
            self.reason = require_non_blank(self.reason, field_name="reason")
        if self.request_id is not None:
            self.request_id = require_non_blank(self.request_id, field_name="requestId")
        return self

class CodexManagedSessionSteerRequest(BaseModel):
    """Typed workflow update request for steering an active turn."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session_epoch: int = Field(..., alias="sessionEpoch", ge=1)
    message: NonBlankStr = Field(..., alias="message")
    reason: str | None = Field(None, alias="reason")
    request_id: str | None = Field(None, alias="requestId")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionSteerRequest":
        if self.reason is not None:
            self.reason = require_non_blank(self.reason, field_name="reason")
        if self.request_id is not None:
            self.request_id = require_non_blank(self.request_id, field_name="requestId")
        return self


class CodexManagedSessionReconcileRequest(BaseModel):
    """Typed, fenced request from the Omnigent stuck-state detector."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session_id: NonBlankStr = Field(..., alias="sessionId")
    request_id: NonBlankStr = Field(..., alias="requestId")
    reason_code: NonBlankStr = Field(..., alias="reasonCode")
    expected_revision: int = Field(..., alias="expectedRevision", ge=1)
    expected_fencing_generation: int = Field(
        ..., alias="expectedFencingGeneration", ge=0
    )

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionReconcileRequest":
        self.session_id = require_non_blank(self.session_id, field_name="sessionId")
        self.request_id = require_non_blank(self.request_id, field_name="requestId")
        self.reason_code = require_non_blank(self.reason_code, field_name="reasonCode")
        return self


class CodexManagedSessionWorkflowControlRequest(BaseModel):
    """Typed workflow update request for clear/cancel/terminate operations."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    reason: str | None = Field(None, alias="reason")
    request_id: str | None = Field(None, alias="requestId")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionWorkflowControlRequest":
        if self.reason is not None:
            self.reason = require_non_blank(self.reason, field_name="reason")
        if self.request_id is not None:
            self.request_id = require_non_blank(self.request_id, field_name="requestId")
        return self

class CodexManagedSessionAttachRuntimeHandlesSignal(BaseModel):
    """Typed workflow signal for attaching bounded runtime handles."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session_epoch: int | None = Field(None, alias="sessionEpoch", ge=1)
    container_id: str | None = Field(None, alias="containerId")
    thread_id: str | None = Field(None, alias="threadId")
    active_turn_id: str | None = Field(None, alias="activeTurnId")
    last_control_action: ManagedSessionControlAction | None = Field(
        None, alias="lastControlAction"
    )
    last_control_reason: str | None = Field(None, alias="lastControlReason")

    @model_validator(mode="after")
    def _normalize(self) -> "CodexManagedSessionAttachRuntimeHandlesSignal":
        if self.container_id is not None:
            self.container_id = require_non_blank(
                self.container_id,
                field_name="containerId",
            )
        if self.thread_id is not None:
            self.thread_id = require_non_blank(self.thread_id, field_name="threadId")
        if self.active_turn_id is not None:
            self.active_turn_id = require_non_blank(
                self.active_turn_id,
                field_name="activeTurnId",
            )
        if self.last_control_reason is not None:
            self.last_control_reason = require_non_blank(
                self.last_control_reason,
                field_name="lastControlReason",
            )
        return self

class CodexManagedSessionClearUpdateRequest(CodexManagedSessionWorkflowControlRequest):
    """Typed workflow update request for clearing session context."""

class CodexManagedSessionCancelUpdateRequest(CodexManagedSessionWorkflowControlRequest):
    """Typed workflow update request for canceling the active session turn."""

class CodexManagedSessionTerminateUpdateRequest(CodexManagedSessionWorkflowControlRequest):
    """Typed workflow update request for terminating the managed session."""

class CodexManagedSessionSnapshot(BaseModel):
    """Workflow-owned snapshot of one workflow-scoped managed runtime session."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    binding: CodexManagedSessionBinding = Field(..., alias="binding")
    status: CodexManagedSessionWorkflowStatus = Field(..., alias="status")
    container_id: str | None = Field(None, alias="containerId")
    thread_id: str | None = Field(None, alias="threadId")
    active_turn_id: str | None = Field(None, alias="activeTurnId")
    last_control_action: ManagedSessionControlAction | None = Field(
        None, alias="lastControlAction"
    )
    last_control_reason: str | None = Field(None, alias="lastControlReason")
    latest_summary_ref: str | None = Field(None, alias="latestSummaryRef")
    latest_checkpoint_ref: str | None = Field(None, alias="latestCheckpointRef")
    latest_control_event_ref: str | None = Field(None, alias="latestControlEventRef")
    latest_reset_boundary_ref: str | None = Field(None, alias="latestResetBoundaryRef")
    termination_requested: bool = Field(False, alias="terminationRequested")
    request_tracking_state: tuple[CodexManagedSessionRequestTrackingEntry, ...] = Field(
        default=(), alias="requestTrackingState"
    )


ManagedSessionArtifactsPublication = CodexManagedSessionArtifactsPublication
ManagedSessionAttachRuntimeHandlesSignal = CodexManagedSessionAttachRuntimeHandlesSignal
ManagedSessionBinding = CodexManagedSessionBinding
ManagedSessionCancelUpdateRequest = CodexManagedSessionCancelUpdateRequest
ManagedSessionClearRequest = CodexManagedSessionClearRequest
ManagedSessionClearUpdateRequest = CodexManagedSessionClearUpdateRequest
ManagedSessionHandle = CodexManagedSessionHandle
ManagedSessionInterruptRequest = CodexManagedSessionInterruptRequest
ManagedSessionLocator = CodexManagedSessionLocator
ManagedSessionRecord = CodexManagedSessionRecord
ManagedSessionRequestTrackingEntry = CodexManagedSessionRequestTrackingEntry
ManagedSessionSendFollowUpRequest = CodexManagedSessionSendFollowUpRequest
ManagedSessionSnapshot = CodexManagedSessionSnapshot
ManagedSessionState = CodexManagedSessionState
ManagedSessionSteerRequest = CodexManagedSessionSteerRequest
ManagedSessionSummary = CodexManagedSessionSummary
ManagedSessionTerminateUpdateRequest = CodexManagedSessionTerminateUpdateRequest
ManagedSessionTurnResponse = CodexManagedSessionTurnResponse
ManagedSessionWorkflowControlRequest = CodexManagedSessionWorkflowControlRequest
ManagedSessionWorkflowInput = CodexManagedSessionWorkflowInput
ManagedSessionWorkflowStatus = CodexManagedSessionWorkflowStatus
FetchManagedSessionSummaryRequest = FetchCodexManagedSessionSummaryRequest
InterruptManagedSessionTurnRequest = InterruptCodexManagedSessionTurnRequest
LaunchManagedSessionRequest = LaunchCodexManagedSessionRequest
PublishManagedSessionArtifactsRequest = PublishCodexManagedSessionArtifactsRequest
SendManagedSessionTurnRequest = SendCodexManagedSessionTurnRequest
SteerManagedSessionTurnRequest = SteerCodexManagedSessionTurnRequest
TerminateManagedSessionRequest = TerminateCodexManagedSessionRequest

__all__ = [
    "CODEX_MANAGED_SESSION_CONTROL_ACTIONS",
    "CodexManagedSessionArtifactsPublication",
    "CodexManagedSessionAttachRuntimeHandlesSignal",
    "CodexManagedSessionBinding",
    "CodexManagedSessionCancelUpdateRequest",
    "CodexManagedSessionClearRequest",
    "CodexManagedSessionClearUpdateRequest",
    "CodexManagedSessionHandle",
    "CodexManagedSessionInterruptRequest",
    "CodexManagedSessionLocator",
    "CodexManagedSessionPlaneContract",
    "CodexManagedSessionRecord",
    "CodexManagedSessionRequestTrackingEntry",
    "CodexManagedSessionReconcileRequest",
    "CodexManagedSessionSendFollowUpRequest",
    "CodexManagedSessionSnapshot",
    "CodexManagedSessionState",
    "CodexManagedSessionSteerRequest",
    "CodexManagedSessionSummary",
    "CodexManagedSessionTerminateUpdateRequest",
    "CodexManagedSessionTurnResponse",
    "CodexManagedSessionWorkflowControlRequest",
    "CodexManagedSessionWorkflowInput",
    "CodexManagedSessionWorkflowStatus",
    "FetchCodexManagedSessionSummaryRequest",
    "InterruptCodexManagedSessionTurnRequest",
    "LaunchCodexManagedSessionRequest",
    "FetchManagedSessionSummaryRequest",
    "InterruptManagedSessionTurnRequest",
    "LaunchManagedSessionRequest",
    "ManagedSessionArtifactsPublication",
    "ManagedSessionAttachRuntimeHandlesSignal",
    "ManagedSessionBinding",
    "ManagedSessionCancelUpdateRequest",
    "ManagedSessionClearRequest",
    "ManagedSessionClearUpdateRequest",
    "ManagedSessionHandle",
    "ManagedSessionInterruptRequest",
    "ManagedSessionLocator",
    "ManagedSessionPlaneContract",
    "ManagedSessionRecord",
    "ManagedSessionRequestTrackingEntry",
    "ManagedSessionRequestTrackingAction",
    "ManagedSessionSendFollowUpRequest",
    "ManagedSessionSnapshot",
    "ManagedSessionState",
    "ManagedSessionSteerRequest",
    "ManagedSessionSummary",
    "ManagedSessionTerminateUpdateRequest",
    "ManagedSessionTurnResponse",
    "ManagedSessionWorkflowControlRequest",
    "ManagedSessionWorkflowInput",
    "ManagedSessionWorkflowStatus",
    "ManagedSessionRuntimeFamily",
    "ManagedSessionRuntimeId",
    "ManagedGitHubCredentialDescriptor",
    "ManagedGitHubCredentialSource",
    "ManagedSessionDockerCapabilityMode",
    "ManagedSessionDockerDaemonStatus",
    "ManagedSessionDockerState",
    "ManagedSessionEnsureDockerSidecarRequest",
    "ManagedSessionEnsureDockerSidecarResponse",
    "ManagedSessionContainerBackend",
    "ManagedSessionWorkloadMode",
    "MANAGED_SESSION_CONTROL_ACTIONS",
    "ManagedSessionControlAction",
    "ManagedSessionControlMode",
    "ManagedSessionHandleStatus",
    "ManagedSessionProtocol",
    "ManagedSessionRecordStatus",
    "ManagedSessionRequestTrackingStatus",
    "ManagedSessionTurnStatus",
    "PublishCodexManagedSessionArtifactsRequest",
    "PublishManagedSessionArtifactsRequest",
    "build_codex_managed_session_turn_environment",
    "SendCodexManagedSessionTurnRequest",
    "SendManagedSessionTurnRequest",
    "SteerCodexManagedSessionTurnRequest",
    "SteerManagedSessionTurnRequest",
    "TerminateCodexManagedSessionRequest",
    "TerminateManagedSessionRequest",
    "canonical_codex_managed_runtime_id",
    "canonical_managed_session_runtime_id",
    "managed_session_runtime_family_for_runtime_id",
]
