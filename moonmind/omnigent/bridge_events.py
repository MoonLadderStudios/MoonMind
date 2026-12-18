"""Event normalization boundary for the Omnigent bridge.

Owned by MM-1157: this module converts provider stream observations into the
MoonMind-safe ``moonmind.omnigent_bridge.event.v1`` shape and applies the
contract-drift split from ``docs/Omnigent/OmnigentBridge.md`` section 10.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_serializer

from moonmind.omnigent.bridge_artifacts import OmnigentContractError
from moonmind.omnigent.bridge_security import redact_raw_events
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

BRIDGE_EVENT_SCHEMA_VERSION = "moonmind.omnigent_bridge.event.v1"
BRIDGE_EVENT_DEDUPLICATION_KEY_MAX_LENGTH = 128

_COMPLETED_RESPONSE_EVENT_TYPES = frozenset({"response.completed"})
_FAILED_RESPONSE_EVENT_TYPES = frozenset(
    {
        "response.error",
        "response.failed",
        "response.incomplete",
        "response.policy_denied",
    }
)
_CANCELED_RESPONSE_EVENT_TYPES = frozenset({"response.cancelled"})
TERMINAL_RESPONSE_EVENT_TYPES = frozenset(
    _COMPLETED_RESPONSE_EVENT_TYPES
    | _FAILED_RESPONSE_EVENT_TYPES
    | _CANCELED_RESPONSE_EVENT_TYPES
)
# Outcomes of one response or turn. They end that turn, not the session, which
# can go on to run more turns until its owner records the session terminal.
TURN_TERMINAL_EVENT_TYPES = TERMINAL_RESPONSE_EVENT_TYPES | frozenset(
    {"turn.completed", "turn.failed", "turn.cancelled"}
)

_TERMINAL_STATUSES = {
    "completed",
    "failed",
    "canceled",
    "cancelled",
    "timed_out",
    "timeout",
}
_NON_TERMINAL_STATUSES = {
    "created",
    "launching",
    "provisioning",
    "running",
    "waiting",
    "idle",
}
# Omnigent names why a running native session is parked in ``blocked_on``. Only
# this reason confirms a permission prompt. The others (a provider retry, a
# question, an unclassified dialog) keep the turn's ordinary budgets, as does
# free text from the terminal itself, which no longer says what kind it is.
_PERMISSION_PROMPT_REASON = "permission prompt"
_RECOGNIZED_EXACT_EVENT_TYPES = {
    "",
    "browser.action_request",
    "completed",
    "failed",
    "host.capabilities",
    "host.heartbeat",
    "injection.consumed",
    "resource.changed_file",
    "resource.session_file",
    "response.cancelled",
    "response.client_task.cancel",
    "response.compaction.completed",
    "response.compaction.failed",
    "response.compaction.in_progress",
    "response.completed",
    "response.created",
    "response.delta",
    "response.elicitation_request",
    "response.elicitation_resolved",
    "response.error",
    "response.failed",
    "response.function_call_output.delta",
    "response.heartbeat",
    "response.in_progress",
    "response.incomplete",
    "response.output",
    "response.policy_denied",
    "response.queued",
    "response.reasoning.started",
    "response.reasoning_summary_text.delta",
    "response.reasoning_text.delta",
    "response.retry",
    "session.agent_changed",
    "session.changed_files.invalidated",
    "session.collaboration_mode",
    "session.codex_approval_mode",
    "session.created",
    "session.final_snapshot",
    "session.heartbeat",
    "session.interrupted",
    "session.mcp_startup",
    "session.model",
    "session.model_options",
    "session.permission_mode",
    "session.presence",
    "session.reasoning_effort",
    "session.resource.created",
    "session.resource.deleted",
    "session.sandbox_status",
    "session.skills",
    "session.started",
    "session.status",
    "session.superseded",
    "session.terminal.activity",
    "session.terminal_pending",
    "session.todos",
    "session.usage",
    "stream.done",
    "stream.resume_gap",
    "turn.cancelled",
    "turn.completed",
    "turn.failed",
    "turn.started",
}
_RECOGNIZED_EVENT_PREFIXES = (
    "response.output",
    "session.child",
    "session.input",
    "session.item",
)
_RETAINED_TEXT_MAX_LENGTH = 500
# The index keeps this much of an event's text, stripped of outer whitespace.
TEXT_PREVIEW_MAX_CHARS = _RETAINED_TEXT_MAX_LENGTH
# Approval events have no native frame, so the index keeps their identity and
# Omnigent's verdict vocabulary.
_ELICITATION_EVENT_TYPES = frozenset(
    {"response.elicitation_request", "response.elicitation_resolved"}
)
_ELICITATION_ACTIONS = frozenset({"accept", "decline", "cancel"})
_ELICITATION_REASONS = frozenset({"unanswered"})
# Native session-stream frames that Workflow Chat replays to the native client:
# turn lifecycle, streamed content, committed items and session state, each as
# the raw journal keeps it. Other frames need a capability the facade grants
# separately (terminals, sub-agents, approvals) or show nothing in a transcript.
_NATIVE_CHAT_FRAME_TYPES = frozenset(
    {
        "response.cancelled",
        "response.compaction.completed",
        "response.compaction.failed",
        "response.compaction.in_progress",
        "response.completed",
        "response.created",
        "response.error",
        "response.failed",
        "response.function_call_output.delta",
        "response.in_progress",
        "response.incomplete",
        "response.output_item.done",
        "response.output_text.delta",
        "response.queued",
        "response.reasoning.started",
        "response.reasoning_summary_text.delta",
        "response.reasoning_text.delta",
        "response.retry",
        "session.background_tasks",
        "session.input.consumed",
        "session.interrupted",
        "session.model",
        "session.status",
        "session.title",
        "session.usage",
    }
)
# Omnigent names the conversation in these; one without it is MoonMind's own.
_CONVERSATION_NAMED_FRAME_TYPES = frozenset(
    {
        "session.background_tasks",
        "session.model",
        "session.status",
        "session.title",
        "session.usage",
    }
)
# A larger frame is left to the client's own snapshot reads.
_NATIVE_CHAT_FRAME_MAX_CHARS = 256 * 1024


class _InformationalFrame(BaseModel):
    """An Omnigent notification that says nothing about the turn's outcome.

    Omnigent always sends the required fields, so a frame without them is
    contract drift. Serializing a frame yields the evidence the journals keep.
    """

    model_config = ConfigDict(strict=True, extra="ignore")

    conversation_id: str


class _BackgroundTasksFrame(_InformationalFrame):
    background_task_count: int = Field(ge=0)
    # The count is the evidence; the entries carry whole command lines.
    background_tasks: list[dict[str, Any]] = Field(default_factory=list, exclude=True)


class _TitleFrame(_InformationalFrame):
    title: str

    @field_serializer("title")
    def _bound_title(self, title: str) -> str:
        return title[:_RETAINED_TEXT_MAX_LENGTH]


class _SideChatFrame(_InformationalFrame):
    question: str
    answer: str
    truncated: bool = False

    @field_serializer("question", "answer")
    def _withhold_text(self, _text: str) -> str:
        # Omnigent shows a side chat to live viewers and never stores it.
        return "[REDACTED]"


class _JournalEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: str
    position: int
    created_at: int
    step: str | None = None
    kind: str
    content: dict[str, Any]

    @field_serializer("content")
    def _keep_task_status(self, content: dict[str, Any]) -> dict[str, str]:
        # Notes and plans stay in Omnigent's journal, which is their source.
        status = content.get("status")
        if not isinstance(status, str):
            return {}
        return {"status": status[:_RETAINED_TEXT_MAX_LENGTH]}


class _JournalAppendedFrame(_InformationalFrame):
    """A task journal entry: its status is the plan step's, never the turn's."""

    entry: _JournalEntry


_INFORMATIONAL_FRAMES: dict[str, type[_InformationalFrame]] = {
    "session.background_tasks": _BackgroundTasksFrame,
    "session.title": _TitleFrame,
    "session.btw_sidechat": _SideChatFrame,
    "session.journal.appended": _JournalAppendedFrame,
}


@dataclass(frozen=True, slots=True)
class BridgeEventNormalization:
    """Normalized bridge event plus optional degraded-drift diagnostic."""

    event: dict[str, Any]
    diagnostic: dict[str, Any] | None = None


def bounded_deduplication_key(key: str) -> str:
    """Fit a durable event identity without discarding distinguishing suffixes."""

    if "\x00" in key:
        # PostgreSQL rejects NUL even in lookup parameters. Hash the original
        # identity so replacement characters cannot collapse distinct events.
        return "sha256:" + hashlib.sha256(key.encode()).hexdigest()
    if len(key) <= BRIDGE_EVENT_DEDUPLICATION_KEY_MAX_LENGTH:
        return key
    digest = hashlib.sha256(key.encode()).hexdigest()
    prefix_length = (
        BRIDGE_EVENT_DEDUPLICATION_KEY_MAX_LENGTH - len(digest) - 1
    )
    return f"{key[:prefix_length]}:{digest}"


def normalize_omnigent_observation(payload: dict[str, Any]) -> str | None:
    """Normalize Omnigent observations.

    Execution-critical contract drift raises ``OmnigentContractError``. Optional
    resource drift is handled by ``build_omnigent_bridge_event`` because that
    path can attach a diagnostic and degrade without changing run status.
    """

    return _normalize_status(payload, allow_optional_resource_drift=False)


def reports_permission_prompt(observation: Mapping[str, Any]) -> bool:
    """Whether a status edge or snapshot confirms an open terminal permission prompt."""

    return (
        str(observation.get("status") or "").strip().lower() == "running"
        and str(observation.get("blocked_on") or "").strip().lower()
        == _PERMISSION_PROMPT_REASON
    )


def retained_omnigent_event(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the part of one provider event that the raw journal may keep.

    Informational frames keep only their evidence fields. A malformed one keeps
    only its type: the contract error already names what is wrong with it.
    """

    event_type = _event_type(payload)
    if event_type not in _INFORMATIONAL_FRAMES:
        return dict(payload)
    try:
        frame = _parse_informational_frame(event_type, payload)
    except OmnigentContractError:
        return {"type": event_type}
    return {"type": event_type, **frame.model_dump(exclude_none=True)}


def build_omnigent_bridge_event(
    *,
    payload: dict[str, Any],
    sequence: int,
    request: AgentExecutionRequest,
    omnigent_session_id: str,
    bridge_session_id: str | None = None,
) -> BridgeEventNormalization:
    """Build the canonical v1 bridge event and index projection fields."""

    event_type = _event_type(payload)
    diagnostic: dict[str, Any] | None = None
    try:
        normalized_status = _normalize_status(
            payload,
            allow_optional_resource_drift=True,
        )
    except _OptionalResourceDrift as exc:
        normalized_status = "running"
        diagnostic = {
            "code": "omnigent_optional_resource_contract_drift",
            "eventType": event_type,
            "message": str(exc),
            "sequence": sequence,
            "severity": "degraded",
        }
    payload = retained_omnigent_event(payload)

    event = {
        "schemaVersion": BRIDGE_EVENT_SCHEMA_VERSION,
        "sequence": sequence,
        "timestamp": _timestamp(payload),
        "bridgeSessionId": str(bridge_session_id or ""),
        "omnigentSessionId": omnigent_session_id,
        "moonmindWorkflowId": _workflow_id(request),
        "moonmindAgentRunId": _agent_run_id(request),
        "direction": _direction(payload),
        "type": event_type,
        "eventType": event_type,
        "normalizedStatus": normalized_status or "running",
        "data": _safe_event_data(payload),
        "artifactRefs": _artifact_refs(payload),
        "metadata": {
            "moonmind": {
                "workflowChatVisible": _workflow_chat_visible(event_type),
                "source": "omnigent_stream",
            }
        },
    }
    provider_event_id, provider_identity_is_event = _provider_event_id(payload)
    reconciliation = {"streamCursor": sequence}
    if provider_event_id:
        reconciliation["providerEventId"] = provider_event_id
        deduplication_key = (
            f"provider:{provider_event_id}"
            if provider_identity_is_event
            else f"provider-item:{provider_event_id}:cursor:{sequence}"
        )
    else:
        # Cursor is intentionally part of the fallback: replaying the same
        # position deduplicates, while identical deltas at different positions
        # remain distinct.
        digest = hashlib.sha256(
            json.dumps(
                redact_raw_events([payload])[0],
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()
        deduplication_key = f"cursor:{sequence}:{digest}"
    event["metadata"]["reconciliation"] = reconciliation
    native_frame = _native_chat_frame(event_type, payload)
    if native_frame is not None:
        event["metadata"]["nativeFrame"] = native_frame
    if event_type in _ELICITATION_EVENT_TYPES:
        event["metadata"]["elicitation"] = _elicitation_evidence(payload)
    event["deduplicationKey"] = bounded_deduplication_key(deduplication_key)
    if diagnostic is not None:
        event["metadata"]["moonmind"]["contractDrift"] = diagnostic
    text_preview = _text_preview(payload)
    if text_preview:
        event["textPreview"] = text_preview
    artifact_ref = _first_artifact_ref(event["artifactRefs"])
    if artifact_ref:
        event["artifactRef"] = artifact_ref
    return BridgeEventNormalization(event=event, diagnostic=diagnostic)


def _provider_event_id(payload: dict[str, Any]) -> tuple[str | None, bool]:
    for key in ("event_id", "eventId"):
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()[:255], True
    for key in ("item_id", "itemId", "id"):
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()[:255], False
    return None, False


def _native_chat_frame(
    event_type: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Return the redacted native frame Workflow Chat may replay for an event.

    The index preview is stripped and cut short, so the stream needs the frame
    itself.
    """

    if event_type not in _NATIVE_CHAT_FRAME_TYPES:
        return None
    if event_type in _CONVERSATION_NAMED_FRAME_TYPES and not isinstance(
        payload.get("conversation_id"), str
    ):
        return None
    # Shell entries carry whole command lines; their count stays.
    frame = redact_raw_events(
        [
            {
                key: value
                for key, value in retained_omnigent_event(payload).items()
                if key not in {"type", "sequence_number", "background_tasks"}
            }
        ]
    )[0]
    if _json_length(frame) <= _NATIVE_CHAT_FRAME_MAX_CHARS:
        return frame
    response = frame.get("response")
    if isinstance(response, dict) and "output" in response:
        # A turn outcome keeps its identity and status; the client reads the
        # turn's items from the session when the turn ends.
        frame = {
            **frame,
            "response": {
                key: value for key, value in response.items() if key != "output"
            },
        }
        if _json_length(frame) <= _NATIVE_CHAT_FRAME_MAX_CHARS:
            return frame
    return None


def _elicitation_evidence(payload: dict[str, Any]) -> dict[str, str]:
    """Return an approval's id and verdict, when Omnigent recorded one."""

    evidence: dict[str, str] = {}
    elicitation_id = payload.get("elicitation_id")
    if isinstance(elicitation_id, str) and elicitation_id.strip():
        evidence["elicitationId"] = elicitation_id.strip()[:255]
    for key, vocabulary in (
        ("action", _ELICITATION_ACTIONS),
        ("reason", _ELICITATION_REASONS),
    ):
        value = payload.get(key)
        if isinstance(value, str) and value in vocabulary:
            evidence[key] = value
    return evidence


def _json_length(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), default=str))


class _OptionalResourceDrift(RuntimeError):
    """Raised internally when optional resource drift should degrade."""


def _parse_informational_frame(
    event_type: str, payload: dict[str, Any]
) -> _InformationalFrame:
    try:
        return _INFORMATIONAL_FRAMES[event_type].model_validate(payload)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, error['loc']))}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False)
        )
    # Raised outside the handler: the validation error quotes the payload, and
    # a chained exception would carry that text into tracebacks and logs.
    raise OmnigentContractError(f"Malformed Omnigent {event_type} event: {problems}")


def _normalize_status(
    payload: dict[str, Any],
    *,
    allow_optional_resource_drift: bool,
) -> str | None:
    event_type = _event_type(payload)
    if event_type == "stream.done":
        return None
    if event_type in _INFORMATIONAL_FRAMES:
        _parse_informational_frame(event_type, payload)
        return None
    if event_type in _COMPLETED_RESPONSE_EVENT_TYPES | {
        "turn.completed",
        "completed",
    }:
        return "completed"
    if event_type in _FAILED_RESPONSE_EVENT_TYPES | {
        "turn.failed",
        "failed",
    }:
        return "failed"
    if event_type in _CANCELED_RESPONSE_EVENT_TYPES | {
        "session.interrupted",
        "session.superseded",
        "turn.cancelled",
    }:
        return "canceled"
    if event_type in {"response.elicitation_request", "elicitation_request"}:
        return "awaiting_approval"
    if event_type == "browser.action_request":
        return "intervention_requested"
    if event_type == "session.created":
        return "created"
    if event_type in {
        "response.created",
        "response.heartbeat",
        "response.in_progress",
        "response.queued",
        "response.retry",
        "session.heartbeat",
        "session.started",
        "turn.started",
    }:
        return "running"
    if not _is_recognized_event_type(event_type):
        message = f"Unsupported Omnigent event type: {event_type}"
        if allow_optional_resource_drift and _is_optional_resource_event(event_type):
            raise _OptionalResourceDrift(message)
        raise OmnigentContractError(message)

    status = payload.get("status")
    session = payload.get("session")
    if isinstance(session, dict) and status is None:
        status = session.get("status")
    response = payload.get("response")
    if isinstance(response, dict) and status is None:
        status = response.get("status")
    data = payload.get("data")
    if isinstance(data, dict) and status is None:
        data_response = data.get("response")
        if isinstance(data_response, dict):
            status = data_response.get("status")
    if status is None:
        return None

    raw = str(status).strip().lower()
    if raw in {"cancelled", "timeout"}:
        return {"cancelled": "canceled", "timeout": "timed_out"}[raw]
    if raw in _TERMINAL_STATUSES:
        return raw
    if raw == "waiting" and _has_pending_elicitation(payload):
        return "awaiting_approval"
    if raw in _NON_TERMINAL_STATUSES:
        return raw
    message = f"Unsupported Omnigent status: {raw}"
    if allow_optional_resource_drift and _is_optional_resource_event(event_type):
        raise _OptionalResourceDrift(message)
    raise OmnigentContractError(message)


def _event_type(payload: dict[str, Any]) -> str:
    return str(payload.get("type") or payload.get("eventType") or "").strip()


def _is_recognized_event_type(event_type: str) -> bool:
    return event_type in _RECOGNIZED_EXACT_EVENT_TYPES or event_type.startswith(
        _RECOGNIZED_EVENT_PREFIXES
    )


def _is_optional_resource_event(event_type: str) -> bool:
    return event_type.startswith("resource.")


def _has_pending_elicitation(payload: dict[str, Any]) -> bool:
    """Whether an approval is recorded beside a ``waiting`` status.

    ``waiting`` alone means that only background work is left, and
    ``pending_inputs`` are messages the agent has not consumed yet. Neither
    asks an operator for anything.
    """

    session = payload.get("session")
    return any(
        source.get(key)
        for source in (payload, session)
        if isinstance(source, dict)
        for key in ("pending_elicitations", "elicitation", "elicitation_request")
    )


def _timestamp(payload: dict[str, Any]) -> str:
    raw = payload.get("timestamp") or payload.get("created_at") or payload.get("createdAt")
    if raw:
        return str(raw)
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _direction(payload: dict[str, Any]) -> str:
    raw = str(payload.get("direction") or "").strip()
    if raw in {"moonmind_to_host", "host_to_moonmind", "system"}:
        return raw
    return "host_to_moonmind"


def _safe_event_data(payload: dict[str, Any]) -> dict[str, Any]:
    redacted = redact_raw_events([payload])[0]
    data = redacted.get("data")
    if isinstance(data, dict):
        return data
    extracted: dict[str, Any] = {}
    for key in ("id", "item_id", "itemId", "pending_id", "pendingId", "status"):
        value = redacted.get(key)
        if value is not None:
            extracted[key] = value
    text = _text_preview(redacted)
    if text:
        extracted["text"] = text
    return extracted


def _artifact_refs(payload: dict[str, Any]) -> dict[str, Any]:
    refs: dict[str, Any] = {}
    for key, value in payload.items():
        if key.endswith("Ref") or key.endswith("Refs"):
            refs[key] = value
    data = payload.get("data")
    if isinstance(data, dict):
        for key, value in data.items():
            if key.endswith("Ref") or key.endswith("Refs"):
                refs[key] = value
    return refs


def _first_artifact_ref(refs: dict[str, Any]) -> str | None:
    for value in refs.values():
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item:
                    return item
    return None


def _text_preview(payload: dict[str, Any]) -> str | None:
    candidates = [
        payload.get("text"),
        payload.get("delta"),
        payload.get("message"),
    ]
    data = payload.get("data")
    if isinstance(data, dict):
        candidates.extend([data.get("text"), data.get("delta"), data.get("message")])
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()[:TEXT_PREVIEW_MAX_CHARS]
    return None


def _workflow_chat_visible(event_type: str) -> bool:
    return not event_type.startswith("host.") and event_type != "session.btw_sidechat"


def _workflow_id(request: AgentExecutionRequest) -> str:
    if request.step_execution is not None:
        return request.step_execution.workflow_id
    return request.correlation_id


def _agent_run_id(request: AgentExecutionRequest) -> str:
    if request.step_execution is not None:
        return request.step_execution.run_id
    return request.correlation_id


__all__ = [
    "BRIDGE_EVENT_SCHEMA_VERSION",
    "TERMINAL_RESPONSE_EVENT_TYPES",
    "TEXT_PREVIEW_MAX_CHARS",
    "TURN_TERMINAL_EVENT_TYPES",
    "BridgeEventNormalization",
    "build_omnigent_bridge_event",
    "normalize_omnigent_observation",
    "reports_permission_prompt",
    "retained_omnigent_event",
]
