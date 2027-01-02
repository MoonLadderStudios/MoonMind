"""Run one Omnigent streaming-gateway execution for MM-1059."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx
from temporalio import activity

from moonmind.omnigent import activity_ownership
from moonmind.omnigent.bridge_artifacts import (
    LocalOmnigentArtifactGateway,
    OmnigentArtifactError,
    OmnigentArtifactGateway,
    OmnigentCaptureBundle,
    OmnigentContractError,
    _build_capture_bundle,
    _compact_summary,
    build_omnigent_result,
    build_omnigent_terminal_refs,
    parse_jsonl,
)
from moonmind.omnigent.bridge_events import (
    TERMINAL_RESPONSE_EVENT_TYPES,
    build_omnigent_bridge_event,
    normalize_omnigent_observation,
    reports_permission_prompt,
    retained_omnigent_event,
)
from moonmind.omnigent.bridge_security import (
    BridgeSessionBinding,
    OmnigentAuthorizationError,
    assert_bridge_session_binding,
    authorize_bridge_access,
    redact_raw_events,
)
from moonmind.omnigent.bridge_store import (
    FIRST_MESSAGE_ITEM_FRONTIER_KEY,
    FIRST_MESSAGE_NOT_PREPARED,
    FIRST_MESSAGE_POSTED,
    FIRST_MESSAGE_POSTING,
    FIRST_MESSAGE_TERMINAL,
    JOURNAL_RETENTION_KEY,
    JOURNAL_TAIL_KEY,
    SEALED_JOURNAL_CHUNKS_KEY,
    JournalBatch,
    OmnigentBridgeSessionStore,
    OmnigentDigestMismatchError,
)
from moonmind.omnigent.capture_settings import (
    DEFAULT_RETENTION_DAYS,
    resolve_capture_settings,
)
from moonmind.omnigent.child_sessions import child_session_from_event
from moonmind.omnigent.control_plane import spans as control_plane_spans
from moonmind.omnigent.failure_classification import (
    OmnigentFailureReason,
    classify_omnigent_failure,
    failure_class_for_terminal_status,
)
from moonmind.omnigent.harness_platform.failures import remediation_for
from moonmind.omnigent.native_account_usage import NativeAccountUsagePublisher
from moonmind.omnigent.session_deletion import (
    SessionDeletionRefused,
    build_capture_receipt,
    delete_captured_session,
)
from moonmind.omnigent.session_launch import (
    OmnigentLaunchReconciliationError,
    prepare_workflow_session_create,
)
from moonmind.omnigent.settings import (
    OMNIGENT_DISABLED_MESSAGE,
    OMNIGENT_RUNTIME_ACTIVE_SKILLS_DIR,
    build_omnigent_gate,
    resolved_api_token,
    resolved_default_agent_name,
    resolved_proxy_forward_headers,
    resolved_server_url,
)
from moonmind.omnigent.stream_queue import StreamQueue
from moonmind.omnigent.task_cancellation import cancel_and_wait
from moonmind.omnigent.transport import omnigent_httpx_client
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    AgentRunResult,
    resolve_execution_budget,
)
from moonmind.security.secret_shapes import redact_provider_tokens
from moonmind.utils.logging import redact_sensitive_text
from moonmind.workflows.adapters.omnigent_agent_adapter import (
    OmnigentAdapterError,
    OmnigentAgentSelection,
    OmnigentLaunchPermissionError,
    OmnigentToolAccessError,
    build_omnigent_selection,
    resolve_omnigent_target,
)
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentClientError,
    OmnigentHttpClient,
)
from moonmind.workflows.provider_failures import (
    PROVIDER_ERROR_CLASS_RATE_LIMIT,
    build_provider_failure_event,
    classify_provider_failure,
)
from moonmind.workflows.skills.run_projection import (
    append_remediation_attempt_context,
    prepend_skill_activation_summary,
)
from moonmind.workflows.temporal.activity_catalog import (
    ARTIFACT_STORAGE_OUTAGE_WINDOW_SECONDS,
)
from moonmind.workflows.temporal.artifacts import TemporalArtifactUnavailableError

_NON_TERMINAL_STATUSES = {
    "created",
    "launching",
    "provisioning",
    "running",
    "waiting",
    "idle",
}
_TERMINAL_STATUSES = {"completed", "failed", "canceled", "timed_out"}
# Launches refused before a session exists; the same request is refused again.
_REFUSED_LAUNCH_ERRORS = (OmnigentLaunchPermissionError, OmnigentToolAccessError)
_logger = logging.getLogger(__name__)

_ACTIVITY_HEARTBEAT_INTERVAL_SECONDS = 30.0
_MARKED_TURN_QUIET_PERIOD_SECONDS = 60.0
_MARKED_TOOL_ONLY_QUIET_PERIOD_SECONDS = 300.0
# A native harness that accepted the marked message projects its first ordered
# item within seconds. A live active response temporarily defers this budget,
# but only ordered progress permanently proves the marked turn started: the
# injection response itself can briefly appear active and a session-level
# ``running`` status is not correlated turn evidence. A response id whose exact
# response already emitted a terminal event is a stale projection, not live
# work. Once no live response remains, a visible marker with no later item proves
# the provider dropped the turn; waiting the full no-progress budget only delays
# an already-known failure.
_MARKED_TURN_START_TIMEOUT_SECONDS = 300.0
# A live host reconnects within seconds of an Omnigent server restart. A host
# still projected offline and not resumable after this grace died with its
# container, and the marked turn it was running can never finish.
_SESSION_HOST_LOSS_GRACE_SECONDS = 180.0
# The server itself can be down briefly while Docker restarts it (it exits when
# Postgres is still starting). Execution requests that never connected are
# re-sent for this long instead of failing the attempt on a refused connection.
_OMNIGENT_SERVER_OUTAGE_GRACE_SECONDS = 120.0
_TERMINAL_RECONCILIATION_INTERVAL_SECONDS = 30.0
# Frames that only show the session is alive. Omnigent sends heartbeats only on
# an idle stream, and a native TUI repainting behind a prompt keeps the stream
# busy with terminal activity instead, so all of these drive the periodic
# snapshot read that the turn's budgets depend on. Only heartbeats may also
# reconcile an inactive turn: that poll stops reading the stream, and on a busy
# stream it would pre-empt lifecycle frames queued behind a repaint, such as an
# interruption or a correlated idle edge. Lifecycle frames such as
# ``session.status`` are turn edges with their own handling.
_HEARTBEAT_FRAME_TYPES = frozenset({"response.heartbeat", "session.heartbeat"})
_LIVENESS_FRAME_TYPES = _HEARTBEAT_FRAME_TYPES | {
    "session.terminal.activity",
    "response.elicitation_request",
}
# Durable batches seal into immutable pairs at these limits.
_JOURNAL_CHUNK_MAX_EVENTS = 256
_JOURNAL_CHUNK_MAX_BYTES = 4 * 1024 * 1024
# While further provider frames are already queued, the stream loop defers its
# flush for at most this many events, amortizing fixed artifact and database
# overhead instead of falling behind a fast stream.
_JOURNAL_FLUSH_MAX_EVENTS = 32
# Frames received but not yet journaled, and journaled frames the turn's owner
# has yet to act on, each wait in a queue of this size. Omnigent drops a reader
# that falls 1,024 events behind, with everything it had waiting, so a full
# queue is the last resort: the journal keeps reading while anything else waits.
_STREAM_QUEUE_MAX_EVENTS = 1024
_STREAM_QUEUE_MAX_BYTES = 8 * 1024 * 1024
# How long an ending attempt may spend committing the frames it had received.
_JOURNAL_DRAIN_SECONDS = 30.0
# Contract drift is also recorded on each event in the journal.
_MAX_EVENT_DIAGNOSTICS = 256
# A storage outage defers publication, never durable progress. The terminal
# flush and capture share the same bounded window as live publication.
_JOURNAL_STORAGE_RETRY_DELAYS_SECONDS = (15.0, 30.0, 60.0, 120.0, 300.0)
_ACCOUNT_USAGE_FRAME_TYPE = "session.usage"
_JOURNAL_STORAGE_OUTAGE_WINDOW_SECONDS = float(ARTIFACT_STORAGE_OUTAGE_WINDOW_SECONDS)
# Statuses that end or pause the turn are committed before acting on them.
_JOURNAL_FLUSH_NOW_STATUSES = frozenset(
    {
        "awaiting_approval",
        "intervention_requested",
        "completed",
        "failed",
        "canceled",
        "timed_out",
        "idle",
    }
)
_MARKED_TURN_ACTIVITY_RETRY_RESERVE_SECONDS = 600.0
_ACTIVITY_HEARTBEAT_STATE: ContextVar[dict[str, Any] | None] = ContextVar(
    "omnigent_activity_heartbeat_state",
    default=None,
)


def _durable_terminal_status_with_evidence(durable_row: Any) -> str | None:
    """Return a restorable bridge terminal only after evidence publication.

    Indexed provider events may update the coarse row status before the marked
    turn is objectively terminal. ``mark_terminal`` publishes the compact refs
    in the same authority handoff that makes the status safe to restore.
    """

    status = str(getattr(durable_row, "status", "") or "").strip().lower()
    terminal_refs = getattr(durable_row, "terminal_refs", None)
    terminal_bundle_keys = {
        "outputRefs",
        "diagnosticsRef",
        "metadataRefs",
        "resourceProjection",
        "failureClass",
        "failureCode",
        "summary",
    }
    if (
        status not in _TERMINAL_STATUSES
        or getattr(durable_row, "first_message_posted_at", None) is None
        or not isinstance(terminal_refs, Mapping)
        or not terminal_bundle_keys <= set(terminal_refs)
        or not isinstance(terminal_refs.get("outputRefs"), list)
        or not isinstance(terminal_refs.get("metadataRefs"), Mapping)
        or not isinstance(terminal_refs.get("resourceProjection"), Mapping)
        or not str(terminal_refs.get("summary") or "").strip()
    ):
        return None
    return status


class OmnigentSessionStillRunningError(OmnigentClientError):
    """Raised when the stream ends while the provider session is still active."""

    code = "OMNIGENT_CURRENT_TURN_TERMINAL_AMBIGUOUS"

    def __init__(
        self,
        message: str,
        *,
        session_id: str | None = None,
        snapshot: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
        event_count: int | None = None,
        turn_state: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.session_id = session_id
        self.snapshot = dict(snapshot) if snapshot is not None else None
        self.timeout_seconds = timeout_seconds
        self.event_count = event_count
        self.turn_state = dict(turn_state) if turn_state is not None else None

    def diagnostics(self) -> dict[str, Any]:
        diagnostics = super().diagnostics()
        diagnostics.update(
            _marked_turn_timeout_diagnostics(
                session_id=self.session_id,
                snapshot=self.snapshot,
                timeout_seconds=self.timeout_seconds,
                event_count=self.event_count,
                turn_state=self.turn_state,
            )
        )
        return diagnostics


class OmnigentSameSessionContinuationRequired(OmnigentSessionStillRunningError):
    """Raised when a completed response still lacks session-terminal evidence.

    The provider emitted a post-dispatch completion event and the marked turn
    has a stable, fully matched tool-output boundary, but its authoritative
    session projection remains active.  This is recovery evidence, not terminal
    evidence: the same-session recovery owner may submit one fenced continuation while
    retaining the host and workspace leases; other callers must preserve the
    ambiguous-session cleanup fence.
    """

    code = "OMNIGENT_SAME_SESSION_CONTINUATION_REQUIRED"

    def __init__(
        self,
        message: str,
        *,
        session_id: str,
        snapshot: Mapping[str, Any],
    ) -> None:
        super().__init__(message, session_id=session_id, snapshot=snapshot)


class _MarkedTurnStalledError(OmnigentSessionStillRunningError):
    """Recovery is needed; a quiet active projection is never terminal proof."""

    code = "OMNIGENT_CURRENT_TURN_PROGRESS_STALLED"


class OmnigentTurnUnrecoverableError(OmnigentSessionStillRunningError):
    """Raised when the accepted marked turn can never produce provider work.

    Unlike its ambiguous parent there is no live work left to reattach to, so
    the execution boundary finalizes the decisive snapshot as terminal evidence
    and reports the typed code, whose remediation is a new step execution.
    """

    fallback_summary = "Omnigent marked turn cannot make progress"

    def __init__(
        self,
        message: str,
        *,
        snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, snapshot=snapshot)

    def terminal_diagnostics(self) -> dict[str, Any]:
        return {}


class OmnigentTurnNotStartedError(OmnigentTurnUnrecoverableError):
    """Raised when the provider accepted the marked turn but never started it.

    The marked user item is projected, no ordered item follows it within the
    bounded turn-start budget, and no active response remains. A transient
    injection response or session-level ``running`` status is not current-turn
    progress. No provider work exists to preserve, so the failure is reported
    as a distinct, retryable code instead of an ambiguous terminal.
    """

    code = "OMNIGENT_CURRENT_TURN_NOT_STARTED"
    fallback_summary = "Omnigent accepted the marked turn but never started it"

    def __init__(
        self,
        message: str,
        *,
        snapshot: Mapping[str, Any] | None = None,
        waited_seconds: float | None = None,
    ) -> None:
        super().__init__(message, snapshot=snapshot)
        # The decisive inactive snapshot is the terminal evidence for this
        # failure; the execution boundary captures it before finalizing.
        self.waited_seconds = waited_seconds

    def terminal_diagnostics(self) -> dict[str, Any]:
        return {
            "turnStartWaitSeconds": self.waited_seconds,
            "turnStartTimeoutSeconds": _MARKED_TURN_START_TIMEOUT_SECONDS,
        }


class OmnigentSessionHostLostError(OmnigentTurnUnrecoverableError):
    """Raised when the host running the marked turn is gone for good.

    A Docker engine restart stops on-demand host containers without restarting
    them. Omnigent then projects the session's runner and host offline and not
    resumable, and the turn stays frozen, typically inside a tool call whose
    output can never arrive. Its workspace survives in the saved checkpoint,
    so the step is retried on a fresh host instead of waiting on the dead one.
    """

    code = "OMNIGENT_SESSION_HOST_LOST"
    fallback_summary = "Omnigent session host was lost before the turn finished"

    def __init__(
        self,
        message: str,
        *,
        snapshot: Mapping[str, Any] | None = None,
        offline_seconds: float | None = None,
    ) -> None:
        super().__init__(message, snapshot=snapshot)
        self.offline_seconds = offline_seconds

    def terminal_diagnostics(self) -> dict[str, Any]:
        snapshot = self.snapshot or {}
        return {
            "hostId": snapshot.get("host_id"),
            "hostOfflineSeconds": self.offline_seconds,
            "hostLossGraceSeconds": _SESSION_HOST_LOSS_GRACE_SECONDS,
        }


class OmnigentApprovalUnansweredError(OmnigentTurnUnrecoverableError):
    """Raised when a workflow step waits on an approval nobody answers.

    Workflow steps run unattended, so a harness prompt left pending past the
    step's stall window would otherwise hold the session (and its budget)
    until the execution deadline. The failure names the prompt so the operator
    can fix the launch posture that produced it.
    """

    code = "OMNIGENT_APPROVAL_UNANSWERED"
    fallback_summary = "Omnigent session waited on an approval nobody answered"

    def __init__(
        self,
        message: str,
        *,
        snapshot: Mapping[str, Any] | None = None,
        waited_seconds: float | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        super().__init__(message, snapshot=snapshot)
        self.waited_seconds = waited_seconds
        self.timeout_seconds = timeout_seconds

    def terminal_diagnostics(self) -> dict[str, Any]:
        return {
            "approvalWaitSeconds": self.waited_seconds,
            "approvalWaitTimeoutSeconds": self.timeout_seconds,
        }


def _safe_prompt_text(text: str) -> str:
    """Redact, then bound, provider text that names a prompt in a failure."""

    return redact_provider_tokens(redact_sensitive_text(text))[:500]


_PERMISSION_MODE_ADVICE = "launch the harness in a no-prompt permission mode"


def _policy_ask_tool(preview: object) -> str:
    """Name the tool a policy card is about, never the arguments it saw."""

    try:
        name = json.loads(preview).get("name") if isinstance(preview, str) else None
    except (ValueError, AttributeError):
        # Omnigent cuts the preview at 1024 characters; the name comes first.
        start = re.match(r'\{"name": "([^"\\]{1,100})"', preview)
        name = start[1] if start else None
    if not isinstance(name, str) or not name.strip():
        return "a tool call"
    return f"tool call {_safe_prompt_text(name.strip())[:100]}"


def _pending_approval_prompt(
    snapshot: Mapping[str, Any],
) -> tuple[str, str, str] | None:
    """Return the oldest mirrored prompt's id, description and the fix to name."""

    pending = snapshot.get("pending_elicitations")
    if not isinstance(pending, list) or not pending:
        return None
    first = pending[0] if isinstance(pending[0], Mapping) else {}
    params = first.get("params") if isinstance(first.get("params"), Mapping) else {}
    parts = [
        str(value).strip()
        for value in (params.get("message"), first.get("reason"))
        if isinstance(value, str) and value.strip()
    ]
    description = _safe_prompt_text(" — ".join(parts)) or "an approval prompt"
    advice = _PERMISSION_MODE_ADVICE
    policy = params.get("policy_name")
    if isinstance(policy, str) and policy.strip():
        # Omnigent holds a policy's ask for a person whatever the harness's
        # permission mode (OpenCode asks policy about every call), so only the
        # policy can be changed.
        policy = _safe_prompt_text(policy.strip())[:100]
        tool = _policy_ask_tool(params.get("content_preview"))
        description += f" (Omnigent policy {policy} asked about {tool})"
        advice = f"change Omnigent policy {policy} to allow or deny it without asking"
    return str(first.get("elicitation_id") or description), description, advice


# Stands in for an elicitation id, which a terminal-only prompt does not have.
_NATIVE_PROMPT_ID = "native-permission-prompt"


class _NativePermissionPrompt:
    """Track a permission prompt that only the harness's terminal shows.

    Omnigent mirrors most prompts in ``pending_elicitations``. Any other is named
    by ``blocked_on``: each ``session.status`` edge sets or clears it, and newer
    servers also project it in the snapshot. Edges are read as they arrive rather
    than when the journal consumes them, because a slow read or a completion poll
    can leave a prompt, or its answer, waiting in the queue.
    """

    def __init__(self) -> None:
        self.pending_since: float | None = None
        # While the stream that reported a status stays open, it also reports the
        # edge that clears the prompt.
        self.stream_reports_status = False

    def _record(self, pending: bool, observed_at: float) -> None:
        if not pending:
            self.pending_since = None
        elif self.pending_since is None:
            self.pending_since = observed_at

    def restore(self, pending_since: float | None) -> None:
        if not self.stream_reports_status:
            self.pending_since = pending_since

    def observe_event(
        self, event: Mapping[str, Any], *, session_id: str, observed_at: float
    ) -> None:
        if (
            event.get("type") == "session.status"
            and event.get("conversation_id") == session_id
        ):
            self.stream_reports_status = True
            self._record(reports_permission_prompt(event), observed_at)

    def observe_stream_end(self) -> None:
        self.stream_reports_status = False

    def observe_snapshot(
        self,
        snapshot: Mapping[str, Any],
        *,
        transcript_moved: bool,
        observed_at: float,
    ) -> None:
        running = str(snapshot.get("status") or "").strip().lower() == "running"
        if running and "blocked_on" in snapshot:
            self._record(reports_permission_prompt(snapshot), observed_at)
        elif not self.stream_reports_status and (transcript_moved or not running):
            # The edge that cleared the prompt may have been missed. Never end
            # working steps on it: later work shows that somebody answered.
            self.pending_since = None


def _snapshot_projects_lost_host(snapshot: Mapping[str, Any]) -> bool:
    """Whether Omnigent reports the session's runner and host gone for good.

    Only explicit ``False`` liveness counts: a snapshot without the fields
    proves nothing, and a resumable host is expected to come back. An omitted
    ``host_resumable`` is uncertain liveness and must preserve existing work,
    so only an explicit ``False`` establishes a non-resumable host.
    """

    return (
        snapshot.get("runner_online") is False
        and snapshot.get("host_online") is False
        and snapshot.get("host_resumable") is False
    )


class _MarkedTurnStartWatchdog:
    """Bound the wait for the first evidence that an accepted marked turn started.

    One watchdog is owned by the post-dispatch path of an execution attempt and
    shared by reattach, heartbeat and idle-stream reconciliation, the
    stream-closed snapshot, and the terminal poll, so the budget is measured
    from the moment the provider accepted the marked message rather than from
    whichever SSE frame arrived or whenever durable bookkeeping finished. It is
    armed while no live active response exists and no ordered item follows the
    visible boundary. A current active response defers it only until that
    response clears or the stream reports that exact response terminal; this is
    necessary because stock runners can leave the message-injection response id
    projected after the response completed without starting the harness. Only
    ordered progress permanently disarms the watchdog. A session-level
    ``running`` status alone is not correlated evidence for the marked turn.
    Only an observation *initiated* after the deadline can fire it, so a slow
    read that began before the deadline never releases live-work authority.

    The same observations also bound an unfinished turn whose host is gone:
    once every observation across ``host_loss_grace_seconds`` projects the
    runner and host offline and not resumable, progress (or its absence) no
    longer matters and :class:`OmnigentSessionHostLostError` is raised. Any
    observation that does not project a lost host restarts that grace.

    A pending approval, mirrored or shown only in the terminal, proves the turn
    started and is bounded by ``approval_wait_timeout_seconds`` instead.
    """

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        timeout_seconds: float,
        started_at: float | None = None,
        host_loss_grace_seconds: float | None = None,
        stall_timeout_seconds: float | None = None,
        approval_wait_timeout_seconds: float | None = None,
        native_prompt: _NativePermissionPrompt | None = None,
    ):
        self._loop = loop
        self.started_at = loop.time() if started_at is None else float(started_at)
        self.timeout_seconds = max(0.0, float(timeout_seconds))
        self.deadline = self.started_at + self.timeout_seconds
        self.host_loss_grace_seconds = max(
            0.0,
            float(
                _SESSION_HOST_LOSS_GRACE_SECONDS
                if host_loss_grace_seconds is None
                else host_loss_grace_seconds
            ),
        )
        self.host_offline_since: float | None = None
        self.approval_wait_timeout_seconds = approval_wait_timeout_seconds
        self.approval_pending_since: float | None = None
        self.approval_pending_id: str | None = None
        self.native_prompt = native_prompt or _NativePermissionPrompt()
        self._approval_restored_from = 0.0
        self.ever_active = False
        self.currently_active = False
        self.active_response_known_terminal = False
        self.unsettled_work: str | None = None
        # A completion was withheld for unsettled work. The evidence that offered
        # it may not be sent again, so a closed stream must not end the turn.
        self.completion_held = False
        self.progress = False
        self._terminal_response_ids: dict[str, None] = {}
        self.stall_timeout_seconds = stall_timeout_seconds
        self.last_progress_at = self.started_at
        self.last_progress_wall_time = time.time() - (loop.time() - self.started_at)
        self.progress_signature: str | None = None

    def restore_progress(self, state: Mapping[str, Any]) -> None:
        signature = state.get("turnProgressSignature")
        observed_at = state.get("turnLastProgressAt")
        if (
            isinstance(signature, str)
            and signature
            and isinstance(observed_at, (int, float))
            and not isinstance(observed_at, bool)
            and math.isfinite(observed_at)
            and observed_at > 0
            and (
                self.progress_signature is None
                or observed_at >= self.last_progress_wall_time
            )
        ):
            self.progress_signature = signature
            self.last_progress_wall_time = min(time.time(), float(observed_at))
            self.last_progress_at = self._loop.time() - max(
                0.0, time.time() - self.last_progress_wall_time
            )

    def restore_progress_events(self, events: list[dict[str, Any]]) -> None:
        for event in events:
            metadata = event.get("metadata")
            if isinstance(metadata, Mapping):
                state = metadata.get("reconciliation")
                if isinstance(state, Mapping):
                    self.restore_progress(state)
                    self.restore_approval_wait(state)

    def restore_approval_wait(self, state: Mapping[str, Any]) -> None:
        """Keep an unanswered prompt's window across a retry or reattachment.

        Both the heartbeat and the journal carry this state, and either can be
        the older one, so the latest record wins.
        """

        recorded_at = state.get("turnApprovalObservedAt")
        if (
            not isinstance(recorded_at, (int, float))
            or recorded_at < self._approval_restored_from
        ):
            return
        self._approval_restored_from = recorded_at
        self.approval_pending_since = self._restored_time(
            state.get("turnApprovalPendingSince")
        )
        self.approval_pending_id = (
            state.get("turnApprovalPromptId")
            if self.approval_pending_since is not None
            else None
        )
        self.native_prompt.restore(
            self._restored_time(state.get("turnNativePromptSince"))
        )

    def _wall_time(self, observed_at: float | None) -> float | None:
        if observed_at is None:
            return None
        return time.time() - (self._loop.time() - observed_at)

    def _restored_time(self, wall_time: Any) -> float | None:
        if not isinstance(wall_time, (int, float)):
            return None
        return self._loop.time() - max(0.0, time.time() - wall_time)

    def _record_progress(self, observed_at: float) -> None:
        self.last_progress_at = observed_at
        self.last_progress_wall_time = self._wall_time(observed_at)

    def observe_progress_event(self, event: Mapping[str, Any]) -> None:
        if str(event.get("type") or event.get("eventType") or "") in {
            "response.output_text.delta",
            "response.function_call_arguments.delta",
            "response.output_item.added",
            "response.output_item.done",
        }:
            self._record_progress(self._loop.time())

    @staticmethod
    def _progress_signature(turn_state: Mapping[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps(turn_state.get("signature"), sort_keys=True).encode()
        ).hexdigest()

    def _observe_progress(
        self, snapshot, turn_state, *, started_at, completed_at
    ) -> None:
        if turn_state.get("boundarySource") is None:
            return
        signature = self._progress_signature(turn_state)
        if signature != self.progress_signature:
            self.progress_signature = signature
            self._record_progress(completed_at)
        if (
            self.stall_timeout_seconds is not None
            and (self.currently_active or self.unsettled_work)
            and normalize_omnigent_observation(snapshot)
            not in {"awaiting_approval", "intervention_requested"}
            and started_at - self.last_progress_at >= self.stall_timeout_seconds
        ):
            raise _MarkedTurnStalledError(
                f"Omnigent active turn made no observable progress for {started_at - self.last_progress_at:.3f}s; "
                "liveness heartbeats cannot renew its progress budget",
                snapshot=snapshot,
                timeout_seconds=self.stall_timeout_seconds,
                turn_state=turn_state,
            )

    def _remember_terminal_response_id(self, response_id: str) -> None:
        self._terminal_response_ids.pop(response_id, None)
        self._terminal_response_ids[response_id] = None
        while len(self._terminal_response_ids) > 8:
            del self._terminal_response_ids[next(iter(self._terminal_response_ids))]

    @property
    def armed(self) -> bool:
        return not (self.currently_active or self.progress)

    def observe_terminal_response_event(self, event: Mapping[str, Any]) -> None:
        """Remember exact provider responses that have reached a terminal edge."""

        event_type = str(event.get("type") or event.get("eventType") or "").strip()
        if event_type not in TERMINAL_RESPONSE_EVENT_TYPES:
            return
        response_id = _provider_response_id(event)
        if response_id:
            self._remember_terminal_response_id(response_id)

    def restore_terminal_response_ids(self, response_ids: Any) -> None:
        """Restore bounded terminal-response evidence from an Activity heartbeat."""

        if not isinstance(response_ids, list):
            return
        for value in response_ids[-8:]:
            response_id = str(value or "").strip()
            if response_id:
                self._remember_terminal_response_id(response_id)

    def observe(
        self,
        snapshot: Mapping[str, Any],
        turn_state: Mapping[str, Any],
        *,
        observation_started_at: float,
        observation_completed_at: float | None = None,
    ) -> None:
        active_response_id = _snapshot_active_response_id(snapshot)
        self.active_response_known_terminal = bool(
            active_response_id and active_response_id in self._terminal_response_ids
        )
        self.currently_active = bool(
            (active_response_id and not self.active_response_known_terminal)
            or _snapshot_projects_live_native_turn(snapshot)
        )
        if self.currently_active:
            self.ever_active = True
        if bool(turn_state.get("progress")):
            self.progress = True
        # Host liveness is observed when the snapshot arrives: a slow read
        # spends unobserved time retrying before any lost-host projection
        # exists, so the grace starts at completion. The turn-start watchdog
        # keeps the request-start time so a read initiated before its
        # deadline can only disarm the budget, never fire it.
        observation_observed_at = (
            float(observation_completed_at)
            if observation_completed_at is not None
            else float(observation_started_at)
        )
        self.native_prompt.observe_snapshot(
            snapshot,
            transcript_moved=(
                self.progress_signature is not None
                and turn_state.get("boundarySource") is not None
                and self._progress_signature(turn_state) != self.progress_signature
            ),
            observed_at=observation_observed_at,
        )
        self.unsettled_work = _snapshot_unsettled_work(
            snapshot, terminal_response_ids=self._terminal_response_ids
        ) or (
            "pending_permission_prompt"
            if self.native_prompt.pending_since is not None
            else None
        )
        self._observe_host_liveness(
            snapshot,
            turn_state,
            observation_started_at=observation_observed_at,
        )
        self._observe_approval_wait(
            snapshot, turn_state, observed_at=observation_observed_at
        )
        self._observe_progress(
            snapshot,
            turn_state,
            started_at=observation_started_at,
            completed_at=observation_observed_at,
        )
        if self.approval_pending_since is not None:
            self.deadline = observation_observed_at + self.timeout_seconds
        if not self.armed or turn_state.get("boundarySource") is None:
            return
        if observation_started_at < self.deadline:
            return
        waited_seconds = round(self._loop.time() - self.started_at, 3)
        active_projection = (
            "projected only a response already known terminal"
            if self.active_response_known_terminal
            else "has no active response"
        )
        raise OmnigentTurnNotStartedError(
            "Omnigent accepted the marked turn but the provider never "
            f"started it: the session {active_projection} and projected no "
            f"item after the marked message for {waited_seconds}s "
            f"(turn-start budget {self.timeout_seconds:g}s); no provider work "
            "exists, retry as a new step execution",
            snapshot=snapshot,
            waited_seconds=waited_seconds,
        )

    def _observe_approval_wait(
        self,
        snapshot: Mapping[str, Any],
        turn_state: Mapping[str, Any],
        *,
        observed_at: float,
    ) -> None:
        mirrored = _pending_approval_prompt(snapshot)
        # A terminal prompt ends with its runner; host loss owns that turn.
        native_since = (
            None
            if snapshot.get("runner_online") is False
            else self.native_prompt.pending_since
        )
        if self.approval_wait_timeout_seconds is None or (
            mirrored is None and native_since is None
        ):
            self.approval_pending_since = self.approval_pending_id = None
            return
        if mirrored is None:
            tool_name = str(turn_state.get("unfinishedToolName") or "").strip()
            prompt_id = _NATIVE_PROMPT_ID
            prompt = "a permission prompt shown only in the session's terminal" + (
                f" (unfinished tool call: {_safe_prompt_text(tool_name)})"
                if tool_name
                else ""
            )
            advice = _PERMISSION_MODE_ADVICE
        else:
            prompt_id, prompt, advice = mirrored
        if native_since is not None and self.approval_pending_id in {
            None,
            _NATIVE_PROMPT_ID,
        }:
            # A terminal prompt that Omnigent mirrors later is still the same one.
            self.approval_pending_since = max(
                native_since, self.approval_pending_since or native_since
            )
        elif prompt_id != self.approval_pending_id:
            # An answered prompt restarts the window for the next one.
            self.approval_pending_since = observed_at
        self.approval_pending_id = prompt_id
        waited_seconds = round(observed_at - self.approval_pending_since, 3)
        if waited_seconds < self.approval_wait_timeout_seconds:
            return
        raise OmnigentApprovalUnansweredError(
            f"Omnigent session waited {waited_seconds}s for an approval nobody "
            f"answered (window {self.approval_wait_timeout_seconds:g}s): {prompt}. "
            f"Workflow steps run unattended; {advice}",
            snapshot=snapshot,
            waited_seconds=waited_seconds,
            timeout_seconds=self.approval_wait_timeout_seconds,
        )

    def _observe_host_liveness(
        self,
        snapshot: Mapping[str, Any],
        turn_state: Mapping[str, Any],
        *,
        observation_started_at: float,
    ) -> None:
        if not _snapshot_projects_lost_host(snapshot) or (
            turn_state.get("terminalAssistantAfterWork") and not self.unsettled_work
        ):
            # A finished turn no longer needs its host. A preamble with work
            # still outstanding is not finished, whatever its last item is.
            self.host_offline_since = None
            return
        if self.host_offline_since is None:
            self.host_offline_since = observation_started_at
            return
        offline_seconds = round(observation_started_at - self.host_offline_since, 3)
        if offline_seconds < self.host_loss_grace_seconds:
            return
        host_id = str(snapshot.get("host_id") or "unknown")
        raise OmnigentSessionHostLostError(
            f"Omnigent session host {host_id} has been offline and not resumable "
            f"for {offline_seconds}s (host-loss grace "
            f"{self.host_loss_grace_seconds:g}s) with the marked turn unfinished; "
            "the turn cannot continue, retry as a new step execution",
            snapshot=snapshot,
            offline_seconds=offline_seconds,
        )

    def heartbeat_fields(self) -> dict[str, Any]:
        return {
            "turnEverActive": self.ever_active,
            "turnCurrentlyActive": self.currently_active,
            "turnActiveResponseKnownTerminal": self.active_response_known_terminal,
            "turnUnsettledWork": self.unsettled_work,
            "turnTerminalResponseIds": list(self._terminal_response_ids),
            "turnProgressSignature": self.progress_signature,
            "turnLastProgressAt": self.last_progress_wall_time,
            "turnApprovalObservedAt": time.time(),
            "turnApprovalPromptId": self.approval_pending_id,
            "turnApprovalPendingSince": self._wall_time(self.approval_pending_since),
            "turnNativePromptSince": self._wall_time(self.native_prompt.pending_since),
            "turnStartWaitSeconds": (
                round(self._loop.time() - self.started_at, 3)
                if not self.progress
                else None
            ),
            "turnStartTimeoutSeconds": (
                self.timeout_seconds if not self.progress else None
            ),
        }


def _session_id(payload: dict[str, Any]) -> str:
    raw = payload.get("id") or payload.get("session_id") or payload.get("sessionId")
    session_id = str(raw or "").strip()
    if not session_id:
        raise OmnigentContractError(
            "Omnigent session creation response missing session id"
        )
    return session_id


def _session_authority_observation(
    snapshot: Mapping[str, Any] | None,
) -> tuple[dict[str, bool] | None, str | None]:
    """Return only provider authority fields actually present in a snapshot."""

    if not isinstance(snapshot, Mapping):
        return None, None
    raw_capabilities = snapshot.get("interventionCapabilities")
    if not isinstance(raw_capabilities, Mapping):
        raw_capabilities = snapshot.get("capabilities")
    capabilities = (
        {
            str(key): value is True
            for key, value in raw_capabilities.items()
            if isinstance(key, str)
        }
        if isinstance(raw_capabilities, Mapping)
        else None
    )
    raw_status = snapshot.get("status")
    status = raw_status if isinstance(raw_status, str) and raw_status.strip() else None
    return capabilities, status


def _agent_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    items = payload.get("items") or payload.get("agents") or payload.get("data") or []
    if isinstance(items, dict):
        items = list(items.values())
    elif not isinstance(items, list):
        items = []
    return [item for item in items if isinstance(item, dict)]


def _resolve_agent_id(
    *, agents_payload: dict[str, Any], requested_name: str | None
) -> str:
    items = _agent_items(agents_payload)
    if not items:
        raise OmnigentContractError("Omnigent agent target could not be resolved")
    if requested_name:
        for item in items:
            if str(item.get("name") or "").strip() == requested_name:
                raw = item.get("id") or item.get("agent_id") or item.get("agentId")
                if raw:
                    return str(raw)
        raise OmnigentContractError(
            f"Requested Omnigent agent name '{requested_name}' could not be resolved"
        )
    raw = items[0].get("id") or items[0].get("agent_id") or items[0].get("agentId")
    if not raw:
        raise OmnigentContractError("Omnigent agent target is missing an id")
    return str(raw)


def _session_options(omni: dict[str, Any]) -> dict[str, Any]:
    session = omni.get("session")
    return session if isinstance(session, dict) else {}


async def _build_omnigent_first_message(
    *,
    request: AgentExecutionRequest,
    prompt: dict[str, Any],
    artifact_gateway: OmnigentArtifactGateway,
) -> dict[str, Any]:
    text = str(prompt.get("text") or "").strip()
    explicit_instruction_ref = str(prompt.get("instructionRef") or "").strip()
    inline_instruction = str(request.instruction_ref or "").strip()
    instruction_ref = explicit_instruction_ref or inline_instruction
    if not text and instruction_ref:
        if explicit_instruction_ref:
            text = (await artifact_gateway.read_text(instruction_ref)).strip()
        else:
            text = inline_instruction
    if not text:
        text = str((request.parameters or {}).get("description") or "").strip()
    if not text:
        title = str(
            (request.parameters or {}).get("title") or "MoonMind Agent Task"
        ).strip()
        workspace_blob = json.dumps(request.workspace_spec or {}, indent=2, default=str)
        parts = [
            f"Task title: {title}",
            f"Correlation ID: {request.correlation_id}",
            f"Workspace spec (JSON):\n{workspace_blob}",
        ]
        if request.input_refs:
            parts.append("Input refs: " + ", ".join(request.input_refs))
        text = "\n\n".join(parts)

    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    if parameters.get("reviewOutput") is True:
        from moonmind.workflows.review_sets import REVIEW_INSTRUCTIONS

        if REVIEW_INSTRUCTIONS.strip() not in text:
            text += REVIEW_INSTRUCTIONS
    omnigent = parameters.get("omnigent")
    profile_authorization = (
        omnigent.get("_moonmindProfileAuthorization")
        if isinstance(omnigent, Mapping)
        else None
    )
    if request.resolved_skillset_ref and isinstance(profile_authorization, Mapping):
        # The host preflight has already verified and mounted the
        # exact resolved snapshot at this fixed runner-visible path. Put the
        # canonical activation block in the actual first message so explicit
        # prompt text and artifact-backed prompts cannot bypass Skill delivery.
        text = prepend_skill_activation_summary(
            text,
            parameters=parameters,
            materialization_metadata={
                "visiblePath": OMNIGENT_RUNTIME_ACTIVE_SKILLS_DIR,
                "canonicalAliasAvailable": False,
            },
            skills_on_demand_enabled=False,
        )
    if isinstance(profile_authorization, Mapping):
        input_paths = profile_authorization.get("materializedInputPaths")
        if isinstance(input_paths, Mapping) and input_paths:
            text += "\n\nMoonMind materialized input files (relative to the workspace):\n"
            text += "\n".join(f"- {name}: {path}" for name, path in input_paths.items())
    text = append_remediation_attempt_context(text, parameters=parameters)
    from moonmind.workflows.temporal.step_evidence import (
        append_step_evidence_instructions,
    )

    text = append_step_evidence_instructions(text, parameters=parameters)
    metadata = parameters.get("metadata")
    moonmind = metadata.get("moonmind") if isinstance(metadata, dict) else {}
    if not isinstance(moonmind, dict):
        moonmind = {}
    continuation_authority_instruction = str(
        moonmind.get("terminalContinuationAuthorityInstruction") or ""
    ).strip()
    if (
        continuation_authority_instruction
        and continuation_authority_instruction not in text
    ):
        text = f"{text}\n\n{continuation_authority_instruction}"

    return {
        "type": "message",
        "data": {
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def _first_message_text(first_message: dict[str, Any]) -> str:
    data = first_message.get("data")
    if not isinstance(data, dict):
        return ""
    content = data.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if text:
                parts.append(text)
    return "\n".join(parts)


def _first_message_marker(*, request: AgentExecutionRequest) -> str:
    return "\n".join(
        [
            "MoonMind-Omnigent-Run:",
            f"  correlationId: {request.correlation_id}",
            f"  idempotencyKey: {request.idempotency_key}",
        ]
    )


@dataclass(frozen=True, slots=True)
class PromptContextResolution:
    """Retired native-RAG injection resolution (MoonLadderStudios/MoonMind#4192).

    The Manifest/RAG ingestion product is removed, so first-message
    preparation always resolves to the authored instruction unchanged with
    no retrieved items and no context-pack artifact. The shape mirrors the
    retired ``moonmind.rag`` resolution so downstream evidence paths keep
    working through the established degraded projection.
    """

    instruction: str
    items_count: int = 0
    artifact_path: Path | None = None


def _retrieval_evidence(request: AgentExecutionRequest) -> dict[str, Any]:
    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    metadata = parameters.get("metadata")
    moonmind = metadata.get("moonmind") if isinstance(metadata, dict) else {}
    if not isinstance(moonmind, dict):
        moonmind = {}
    ref = str(moonmind.get("latestContextPackRef") or "").strip() or None
    mode = str(moonmind.get("retrievalMode") or "disabled").strip()
    failure_class = str(moonmind.get("retrievalFailureClass") or "").strip()
    if mode.startswith("degraded"):
        state = "degraded"
    elif ref:
        state = "completed"
    elif failure_class == "denied":
        state = "denied"
    elif failure_class == "unavailable":
        state = "unavailable"
    elif failure_class or mode not in {"disabled", ""}:
        state = "failed"
    else:
        state = "disabled"
    return {
        "state": state,
        "contextPackRef": ref,
        "contextPackDigest": moonmind.get("retrievedContextDigest"),
        "queryDigest": moonmind.get("retrievalQueryDigest"),
        "queryPreview": moonmind.get("retrievalQueryPreview"),
        "transport": moonmind.get("retrievedContextTransport"),
        "resultCount": int(moonmind.get("retrievedContextItemCount") or 0),
        "sources": list(moonmind.get("retrievedContextSources") or [])[:20],
        "collections": list(moonmind.get("retrievalCollections") or [])[:10],
        "scope": dict(moonmind.get("retrievalScope") or {}),
        "budgets": dict(moonmind.get("retrievalBudgets") or {}),
        "usage": dict(moonmind.get("retrievalUsage") or {}),
        "overlay": dict(moonmind.get("retrievalOverlay") or {}),
        "embeddingConfigRef": moonmind.get("retrievalEmbeddingConfigRef"),
        "durationMs": moonmind.get("retrievalDurationMs"),
        "failureClass": failure_class or None,
        "truncated": bool(moonmind.get("retrievalContextTruncated", False)),
        "mode": mode,
        "reason": (
            moonmind.get("retrievalDegradedReason")
            or moonmind.get("retrievalDisabledReason")
        ),
        "initiationMode": moonmind.get("retrievalInitiationMode", "automatic"),
        "durabilityAuthority": moonmind.get("retrievalDurabilityAuthority"),
    }


async def _resolve_initial_context_message(
    *,
    request: AgentExecutionRequest,
    first_message: dict[str, Any],
    artifact_gateway: OmnigentArtifactGateway,
    run_store: OmnigentBridgeSessionStore | None,
    durable_row: Any,
    workspace: str | None,
    include_idempotency_marker: bool = True,
    runtime_command_harness_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve or restore the exact context-bearing first message."""

    existing = dict(
        ((getattr(durable_row, "metadata_", None) or {}).get("initialRetrieval") or {})
    )
    prepared_ref = str(existing.get("preparedMessageRef") or "").strip()
    if prepared_ref:
        restored = json.loads(await artifact_gateway.read_text(prepared_ref))
        if not isinstance(restored, dict) or not _first_message_text(restored):
            raise OmnigentContractError("persisted first-message artifact is invalid")
        restored_digest = hashlib.sha256(
            json.dumps(restored, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        expected_digest = str(existing.get("preparedMessageDigest") or "").removeprefix(
            "sha256:"
        )
        if expected_digest and restored_digest != expected_digest:
            raise OmnigentContractError(
                "persisted first-message artifact digest mismatch"
            )
        context_ref = str(existing.get("contextPackRef") or "").strip()
        if context_ref:
            moonmind = request.parameters.setdefault("metadata", {}).setdefault(
                "moonmind", {}
            )
            moonmind["latestContextPackRef"] = context_ref
        return restored, existing

    # Cut over rows prepared by the pre-retrieval bridge without attempting a
    # new retrieval. Reconstruct and verify the already committed message, then
    # add the portable artifact ref used by subsequent retries. The durable row
    # remains the authority for the original digest.
    durable_state = str(getattr(durable_row, "first_message_state", "") or "")
    if durable_state and durable_state != FIRST_MESSAGE_NOT_PREPARED:
        first_message.setdefault("metadata", {})[
            "moonmindIdempotencyKey"
        ] = request.idempotency_key
        if include_idempotency_marker:
            original_text = _first_message_text(first_message)
            first_message["data"]["content"][0][
                "text"
            ] = f"{original_text}\n\n{_first_message_marker(request=request)}".strip()
        message_bytes = json.dumps(
            first_message, sort_keys=True, separators=(",", ":")
        ).encode()
        reconstructed_digest = hashlib.sha256(message_bytes).hexdigest()
        return first_message, {
            "state": "disabled",
            "mode": "legacy_prepared_message",
            "reason": "pre_context_retrieval_cutover",
            # mark_prepared remains the durable digest authority and classifies
            # any reconstruction mismatch through the established user-error
            # path. Do not attempt fresh retrieval for this cutover row.
            "preparedMessageDigest": reconstructed_digest,
            "preparedMessageRef": await artifact_gateway.write_json(
                request=request,
                name="input.omnigent.first_message.prepared.json",
                payload=first_message,
                link_type="input.omnigent.first_message.prepared",
            ),
            "firstMessageConsumedContextRef": False,
        }

    text = _first_message_text(first_message)
    if text:
        # MoonLadderStudios/MoonMind#4192: native RAG context injection is
        # retired with the Manifest/RAG ingestion product. The authored
        # first message ships unchanged; downstream evidence records the
        # retired state through the established degraded path.
        resolution = PromptContextResolution(instruction=text)
        first_message["data"]["content"][0]["text"] = resolution.instruction
        # Copy only the compact RAG metadata back to the canonical request so it
        # is projected into terminal Step Execution evidence.
        moonmind = (
            request.parameters.get("metadata", {}).get("moonmind", {})
            if isinstance(request.parameters, dict)
            else {}
        )
        if resolution.artifact_path is not None:
            try:
                context_ref = await artifact_gateway.write_text(
                    request=request,
                    name="input.context-pack.json",
                    payload=resolution.artifact_path.read_text(encoding="utf-8"),
                    link_type="input.context-pack",
                    content_type="application/json",
                )
            except Exception as exc:
                authored_rag = request.parameters.get("rag")
                required = bool(
                    isinstance(authored_rag, dict) and authored_rag.get("required")
                )
                if required:
                    raise OmnigentContractError(
                        "required initial context artifact publication failed"
                    ) from exc
                first_message["data"]["content"][0]["text"] = text
                if isinstance(moonmind, dict):
                    moonmind.pop("latestContextPackRef", None)
                    moonmind.pop("retrievedContextArtifactPath", None)
                    moonmind["retrievalMode"] = "degraded_without_context"
                    moonmind["retrievalFailureClass"] = "artifact_publication_failed"
                    moonmind["retrievalDegradedReason"] = (
                        "context_artifact_publication_failed"
                    )
            else:
                if isinstance(moonmind, dict):
                    moonmind["latestContextPackRef"] = context_ref
                    moonmind["retrievedContextArtifactPath"] = context_ref
                    moonmind["retrievalDurabilityAuthority"] = "artifact_gateway"

    evidence = _retrieval_evidence(request)
    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    authored_rag = parameters.get("rag")
    retrieval_required = bool(
        isinstance(authored_rag, dict) and authored_rag.get("required")
    )
    evidence["required"] = retrieval_required
    if retrieval_required and evidence["state"] not in {"completed", "degraded"}:
        record_context = getattr(run_store, "record_initial_context", None)
        if callable(record_context):
            await record_context(
                request.idempotency_key,
                evidence=evidence,
            )
        raise OmnigentContractError(
            "required initial context retrieval is unavailable: "
            f"{evidence.get('reason') or 'retrieval_disabled'}"
        )
    command = request.runtime_command
    if (
        command is not None
        and command.recognition_mode == "selected_harness"
        and not runtime_command_harness_id
    ):
        raise OmnigentContractError(
            "runtime command requires the admitted Omnigent harness"
        )
    if runtime_command_harness_id and command is not None:
        from moonmind.omnigent.harness_platform.harness_registry import (
            harness_registration,
        )
        from moonmind.workflows.runtime_commands import (
            RuntimeCommandRenderer,
            SELECTED_HARNESS_RECOGNITION,
        )

        if (
            command.recognition_mode == SELECTED_HARNESS_RECOGNITION
            or command.requires_runtime_recognition
        ):
            supports_commands = harness_registration(
                runtime_command_harness_id
            ).slashCommandPassthrough
            if not supports_commands:
                # A slash-leading input for a non-command harness remains
                # literal text; it must not execute or lose its authored line.
                literal = "\n".join(
                    part
                    for part in (command.raw_command, command.instruction_body)
                    if part
                )
                command = command.model_copy(
                    update={
                        "recognition_mode": "escaped_literal",
                        "requires_runtime_recognition": False,
                        "instruction_body": literal,
                    }
                )
            rendered = RuntimeCommandRenderer(
                slash_passthrough=supports_commands
            ).render_runtime_command(
                request.model_copy(
                    update={
                        "instruction_ref": _first_message_text(first_message),
                        "runtime_command": command,
                    }
                )
            )
            if rendered.status != "ok":
                raise OmnigentContractError(
                    rendered.failure_reason or "runtime_command_render_failed"
                )
            first_message["data"]["content"][0]["text"] = rendered.rendered_instruction

    first_message.setdefault("metadata", {})[
        "moonmindIdempotencyKey"
    ] = request.idempotency_key
    marker = _first_message_marker(request=request)
    if include_idempotency_marker:
        first_message_text = _first_message_text(first_message)
        first_message["data"]["content"][0][
            "text"
        ] = f"{first_message_text}\n\n{marker}".strip()
    message_bytes = json.dumps(
        first_message, sort_keys=True, separators=(",", ":")
    ).encode()
    evidence["preparedMessageDigest"] = hashlib.sha256(message_bytes).hexdigest()
    evidence["preparedMessageRef"] = await artifact_gateway.write_json(
        request=request,
        name="input.omnigent.first_message.prepared.json",
        payload=first_message,
        link_type="input.omnigent.first_message.prepared",
    )
    evidence["firstMessageConsumedContextRef"] = (
        bool(evidence.get("contextPackRef") and resolution.items_count > 0)
        if text
        else False
    )
    record_context = getattr(run_store, "record_initial_context", None)
    if callable(record_context):
        await record_context(
            request.idempotency_key,
            evidence=evidence,
        )
    return first_message, evidence


def _new_external_state_evidence(
    *,
    endpoint_ref: object,
    idempotency_key: str,
) -> dict[str, Any]:
    return {
        "endpointRef": str(endpoint_ref or "default"),
        "retry": {
            "idempotencyKey": idempotency_key,
            "sessionResolution": "pending",
            "attached": False,
            "attachSource": None,
            "firstMessageOutcome": "pending",
        },
        "firstMessage": {},
    }


def _profile_authorization_evidence(
    request: AgentExecutionRequest,
) -> dict[str, Any]:
    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    omnigent = parameters.get("omnigent")
    if not isinstance(omnigent, dict):
        return {}
    payload = omnigent.get("_moonmindProfileAuthorization")
    if not isinstance(payload, dict):
        return {}
    allowed = {
        "providerProfileId",
        "credentialGeneration",
        "providerLeaseRef",
        "hostBindingRef",
        "hostLeaseRef",
        "endpointRef",
        "omnigentHostId",
        "bridgeSessionId",
        "executionPlanRef",
        "runtimeBindingRef",
        "hostClassRef",
        "launchPolicyRef",
        "executionRealizerRef",
    }
    return {key: payload[key] for key in allowed if payload.get(key) is not None}


def _snapshot_contains_first_message_marker(
    snapshot: dict[str, Any],
    *,
    digest: str,
    marker: str,
) -> bool:
    needle_values = {digest, marker}
    stack: list[Any] = [snapshot]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, str) and any(
            needle in value for needle in needle_values
        ):
            return True
    return False


def _nested_value_contains_text(value: Any, *, needle: str) -> bool:
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
        elif isinstance(current, str) and needle in current:
            return True
    return False


def _snapshot_contains_current_turn_progress(
    snapshot: Mapping[str, Any],
    *,
    marker: str,
    baseline_item_ids: frozenset[str] | None = None,
) -> bool:
    """Prove provider work occurred after this invocation's marked message.

    Omnigent can replay the previous turn's terminal SSE event when a stream is
    opened before posting the next message. Prefer the per-message marker; when
    the bounded stock snapshot has evicted that marker, item identities captured
    immediately before dispatch preserve the same ordering boundary.
    """

    return bool(
        _marked_turn_item_state(
            snapshot,
            marker=marker,
            baseline_item_ids=baseline_item_ids,
        )["progress"]
    )


def _snapshot_item_ids(snapshot: Mapping[str, Any] | None) -> frozenset[str] | None:
    """Capture the bounded item identity frontier before dispatching a turn."""

    if not isinstance(snapshot, Mapping):
        return None
    raw_items = snapshot.get("items")
    if not isinstance(raw_items, list):
        return None
    return frozenset(
        item_id
        for raw_item in raw_items
        if isinstance(raw_item, Mapping)
        if (item_id := str(raw_item.get("id") or "").strip())
    )


def _validated_pre_dispatch_item_ids(raw_item_ids: Any) -> frozenset[str]:
    """Validate one bounded persisted or heartbeat item frontier."""

    if not isinstance(raw_item_ids, list):
        raise OmnigentContractError("Persisted pre-dispatch item frontier is invalid")
    item_ids = frozenset(
        str(item_id).strip() for item_id in raw_item_ids if str(item_id).strip()
    )
    if len(item_ids) != len(raw_item_ids):
        raise OmnigentContractError("Persisted pre-dispatch item frontier is invalid")
    return item_ids


def _persisted_pre_dispatch_item_ids(durable_row: Any) -> frozenset[str] | None:
    """Restore the exact item frontier recorded before the message side effect."""

    metadata = getattr(durable_row, "metadata_", None)
    if (
        not isinstance(metadata, Mapping)
        or FIRST_MESSAGE_ITEM_FRONTIER_KEY not in metadata
    ):
        return None
    return _validated_pre_dispatch_item_ids(metadata[FIRST_MESSAGE_ITEM_FRONTIER_KEY])


# Native Codex mirrors each turn's working-tree diff as a ``turn_diff`` call and
# output appended after its final assistant text. The pair is evidence-only
# instrumentation, not agent work, so it must never turn a completed response
# back into an active tool boundary.
_TURN_INSTRUMENTATION_TOOL_NAMES = frozenset({"turn_diff"})


def turn_instrumentation_item_indexes(
    items: list[Any], *, harness: str | None
) -> frozenset[int]:
    """Return the indexes of native evidence-only instrumentation items.

    Only the provider session's canonical native Codex harness projects this
    instrumentation. Other and unknown harnesses may have real tools with the
    same name. Within Codex, outputs must match a recognized call id.
    """

    if harness != "codex-native":
        return frozenset()

    call_ids: set[str] = set()
    indexes: set[int] = set()
    for index, raw_item in enumerate(items):
        if not isinstance(raw_item, Mapping):
            continue
        item_type = str(raw_item.get("type") or "").strip()
        data = raw_item.get("data")
        item_data = data if isinstance(data, Mapping) else {}
        call_id = str(item_data.get("call_id") or "").strip()
        if (
            item_type == "function_call"
            and str(item_data.get("name") or "").strip()
            in _TURN_INSTRUMENTATION_TOOL_NAMES
        ):
            indexes.add(index)
            if call_id:
                call_ids.add(call_id)
        elif item_type == "function_call_output" and call_id in call_ids:
            indexes.add(index)
    return frozenset(indexes)


def _marked_turn_item_state(
    snapshot: Mapping[str, Any],
    *,
    marker: str,
    baseline_item_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Summarize ordered completion evidence after one marked user item.

    Native Codex can accept a new message as a steer while the preceding turn
    is still producing tools. Those items share the same session response id,
    so the completion boundary must come from item ordering: the marker when it
    remains projected, otherwise item IDs absent from the pre-dispatch snapshot.
    A textual assistant after the last tool is terminal, while an unmatched tool
    call is still active regardless of the stock server's stale ``idle`` state.
    """

    raw_items = snapshot.get("items")
    if not isinstance(raw_items, list):
        return {
            "markerIndex": -1,
            "boundarySource": None,
            "progress": False,
            "terminalAssistantAfterWork": False,
            "unfinishedToolCall": False,
            "unfinishedToolName": None,
            "signature": None,
        }

    marked_message_index = -1
    for index, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, Mapping):
            continue
        if str(raw_item.get("type") or "").strip() != "message":
            continue
        data = raw_item.get("data")
        item_data = data if isinstance(data, Mapping) else {}
        if str(item_data.get("role") or "").strip().lower() != "user":
            continue
        if _nested_value_contains_text(raw_item, needle=marker):
            marked_message_index = index

    progress_start_index: int | None = (
        marked_message_index + 1 if marked_message_index >= 0 else None
    )
    boundary_source = "marker" if progress_start_index is not None else None
    if progress_start_index is None and baseline_item_ids is not None:
        progress_start_index = next(
            (
                index
                for index, raw_item in enumerate(raw_items)
                if isinstance(raw_item, Mapping)
                and (item_id := str(raw_item.get("id") or "").strip())
                and item_id not in baseline_item_ids
            ),
            None,
        )
        if progress_start_index is not None:
            boundary_source = "pre_dispatch_item_ids"

    if progress_start_index is None:
        return {
            "markerIndex": -1,
            "boundarySource": None,
            "progress": False,
            "terminalAssistantAfterWork": False,
            "unfinishedToolCall": False,
            "unfinishedToolName": None,
            "signature": None,
        }

    last_tool_index = -1
    last_text_assistant_index = -1
    progress = False
    pending_call_ids: set[str] = set()
    pending_call_names: dict[str, str] = {}
    instrumentation_indexes = turn_instrumentation_item_indexes(
        raw_items, harness=snapshot.get("harness")
    )
    anonymous_pending_calls = 0
    anonymous_pending_call_names: list[str] = []
    for index, raw_item in enumerate(
        raw_items[progress_start_index:],
        start=progress_start_index,
    ):
        if not isinstance(raw_item, Mapping):
            continue
        item_type = str(raw_item.get("type") or "").strip()
        data = raw_item.get("data")
        item_data = data if isinstance(data, Mapping) else {}
        if index in instrumentation_indexes:
            progress = True
            continue
        if item_type == "function_call":
            progress = True
            last_tool_index = index
            call_id = str(item_data.get("call_id") or "").strip()
            tool_name = str(item_data.get("name") or "").strip()
            if call_id:
                pending_call_ids.add(call_id)
                pending_call_names[call_id] = tool_name
            else:
                anonymous_pending_calls += 1
                anonymous_pending_call_names.append(tool_name)
        elif item_type == "function_call_output":
            progress = True
            call_id = str(item_data.get("call_id") or "").strip()
            last_tool_index = index
            if call_id:
                pending_call_ids.discard(call_id)
                pending_call_names.pop(call_id, None)
            elif anonymous_pending_calls:
                anonymous_pending_calls -= 1
                anonymous_pending_call_names.pop(0)
        elif item_type == "message":
            role = str(item_data.get("role") or "").strip().lower()
            if role != "assistant":
                continue
            progress = True
            content = item_data.get("content")
            if isinstance(content, list) and any(
                isinstance(block, Mapping) and str(block.get("text") or "").strip()
                for block in content
            ):
                last_text_assistant_index = index
                # A later assistant message proves any earlier unmatched call
                # was omitted from the bounded projection (or failed without
                # an output item); calls that genuinely remain active are
                # ordered after that message and are added on later iterations.
                pending_call_ids.clear()
                pending_call_names.clear()
                anonymous_pending_calls = 0
                anonymous_pending_call_names.clear()

    last_item = next(
        (item for item in reversed(raw_items) if isinstance(item, Mapping)),
        {},
    )
    last_data = last_item.get("data")
    last_item_data = last_data if isinstance(last_data, Mapping) else {}
    signature = (
        len(raw_items),
        str(last_item.get("id") or ""),
        str(last_item.get("type") or ""),
        str(last_item.get("status") or ""),
        str(last_item_data.get("role") or ""),
        str(last_item_data.get("call_id") or ""),
        hashlib.sha256(
            json.dumps(
                [
                    {
                        "id": item.get("id"),
                        "type": item.get("type"),
                        "status": item.get("status"),
                        "data": item.get("data"),
                    }
                    for item in raw_items[progress_start_index:]
                    if isinstance(item, Mapping)
                    and item.get("type")
                    in {"function_call", "function_call_output", "message"}
                ],
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest(),
    )
    unfinished_tool_name = next(
        (name for name in pending_call_names.values() if name),
        next((name for name in anonymous_pending_call_names if name), None),
    )
    return {
        "markerIndex": marked_message_index,
        "boundarySource": boundary_source,
        "progress": progress,
        "terminalAssistantAfterWork": (
            last_text_assistant_index > max(progress_start_index - 1, last_tool_index)
        ),
        "unfinishedToolCall": bool(pending_call_ids or anonymous_pending_calls),
        "unfinishedToolName": unfinished_tool_name,
        "signature": signature,
    }


def _snapshot_provider_rate_limit_evidence(snapshot: Mapping[str, Any] | None) -> str:
    """Return a bounded statement about provider rate-limit evidence.

    Omnigent's snapshot contract exposes ``last_task_error`` even when it is
    null.  That lets timeout diagnostics distinguish "the provider reported no
    task error" from "this adapter supplied no provider-error evidence" without
    scanning arbitrary transcript text or inventing a quota verdict.
    """

    if not isinstance(snapshot, Mapping) or "last_task_error" not in snapshot:
        return "unavailable"
    last_task_error = snapshot.get("last_task_error")
    if last_task_error is None:
        return "not_observed"
    if not isinstance(last_task_error, Mapping):
        return "provider_error_observed_unclassified"

    provider_error_class = str(
        last_task_error.get("provider_error_class")
        or last_task_error.get("providerErrorClass")
        or ""
    ).strip()
    provider_error_code = str(last_task_error.get("code") or "").strip()
    provider_error_text = " ".join(
        str(last_task_error.get(key) or "").strip()
        for key in ("code", "title", "message", "cause", "remediation")
    ).strip()
    provider_failure = build_provider_failure_event(
        classification=classify_provider_failure(provider_error_text),
        provider_error_class=provider_error_class or None,
        provider_error_code=provider_error_code or None,
    )
    if (
        provider_failure is not None
        and provider_failure.provider_error_class == PROVIDER_ERROR_CLASS_RATE_LIMIT
    ):
        return "observed"
    return "provider_error_observed_non_rate_limit"


def _marked_turn_timeout_diagnostics(
    *,
    session_id: str | None,
    snapshot: Mapping[str, Any] | None,
    timeout_seconds: float | None,
    event_count: int | None,
    turn_state: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Build safe, compact evidence for an ambiguous marked-turn timeout."""

    state = dict(turn_state) if isinstance(turn_state, Mapping) else {}
    latest_snapshot = dict(snapshot) if isinstance(snapshot, Mapping) else {}
    raw_items = latest_snapshot.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    last_item = next(
        (item for item in reversed(items) if isinstance(item, Mapping)),
        {},
    )
    raw_data = last_item.get("data")
    last_item_data = raw_data if isinstance(raw_data, Mapping) else {}
    last_item_tool_name = (
        str(last_item_data.get("name") or "").strip()
        if str(last_item.get("type") or "").strip() == "function_call"
        else ""
    )
    unresolved_tool_name = str(state.get("unfinishedToolName") or "").strip()
    try:
        normalized_status = (
            normalize_omnigent_observation(latest_snapshot)
            if latest_snapshot
            else None
        )
    except OmnigentContractError:
        normalized_status = None

    return {
        "omnigentSessionId": session_id,
        "markedTurnTimeoutSeconds": timeout_seconds,
        "eventsCaptured": event_count,
        "sessionStatus": normalized_status,
        "currentTurnProgress": bool(state.get("progress")),
        "unfinishedToolCall": bool(state.get("unfinishedToolCall")),
        "lastItemType": str(last_item.get("type") or "").strip() or None,
        "lastItemStatus": str(last_item.get("status") or "").strip() or None,
        "lastToolName": unresolved_tool_name or last_item_tool_name or None,
        "providerRateLimitEvidence": _snapshot_provider_rate_limit_evidence(
            latest_snapshot
        ),
    }


def _marked_turn_evidence_message(
    reason: str,
    diagnostics: Mapping[str, Any],
) -> str:
    """Append bounded provider/session facts to an operator-facing error."""

    waited_seconds = diagnostics.get("markedTurnTimeoutSeconds")
    waited_detail = (
        f"waitedSeconds={waited_seconds}; " if waited_seconds is not None else ""
    )
    return (
        f"{reason}; "
        f"{waited_detail}"
        f"sessionStatus={diagnostics.get('sessionStatus') or 'unknown'}; "
        f"currentTurnProgress={str(bool(diagnostics.get('currentTurnProgress'))).lower()}; "
        f"unfinishedToolCall={str(bool(diagnostics.get('unfinishedToolCall'))).lower()}; "
        f"lastItemType={diagnostics.get('lastItemType') or 'unknown'}; "
        f"lastToolName={diagnostics.get('lastToolName') or 'none'}; "
        "providerRateLimitEvidence="
        f"{diagnostics.get('providerRateLimitEvidence') or 'unavailable'}"
    )


def _marked_turn_timeout_message(diagnostics: Mapping[str, Any]) -> str:
    """Render the bounded timeout evidence into the operator-facing error."""

    return _marked_turn_evidence_message(
        "Omnigent current marked turn did not reach terminal state before timeout",
        diagnostics,
    )


def _provider_response_id(payload: Mapping[str, Any]) -> str | None:
    """Extract a response identity without confusing a provider event id for it."""

    for key in ("response_id", "responseId", "turn_id", "turnId"):
        value = payload.get(key)
        response_id = str(value or "").strip()
        if response_id:
            return response_id
    for container_key in ("response", "data"):
        container = payload.get(container_key)
        if not isinstance(container, Mapping):
            continue
        nested = container.get("response") if container_key == "data" else container
        if not isinstance(nested, Mapping):
            continue
        for key in ("id", "response_id", "responseId", "turn_id", "turnId"):
            value = nested.get(key)
            response_id = str(value or "").strip()
            if response_id:
                return response_id
    return None


def _snapshot_active_response_id(snapshot: Mapping[str, Any]) -> str | None:
    response_id = str(
        snapshot.get("active_response_id") or snapshot.get("activeResponseId") or ""
    ).strip()
    return response_id or None


def _snapshot_projects_active_response(snapshot: Mapping[str, Any]) -> bool:
    """Return whether the stock server still tracks an in-flight response.

    A stale ``idle`` status can coexist with a live ``active_response_id``; the
    response id is the stronger signal that provider work is active.
    """

    return _snapshot_active_response_id(snapshot) is not None


def _snapshot_unsettled_work(
    snapshot: Mapping[str, Any], *, terminal_response_ids: Collection[str]
) -> str | None:
    """Name the live evidence that contradicts an idle projection, if any.

    Omnigent clears the active response on its own idle edge, so one projected
    beside ``idle`` began after that edge, unless the stream already reported
    that exact response ended. An unanswered prompt or an unconsumed message is
    work the provider still owes whatever its status says.
    """

    response_id = _snapshot_active_response_id(snapshot)
    if response_id and response_id not in terminal_response_ids:
        return "active_response"
    if snapshot.get("pending_elicitations"):
        return "pending_elicitation"
    if snapshot.get("pending_inputs"):
        return "pending_input"
    return None


def _snapshot_projects_live_native_turn(snapshot: Mapping[str, Any]) -> bool:
    """Return whether a native harness reports its own turn as still running.

    Native Codex mirrors its turn lifecycle into session status: ``running``
    from ``turn/started`` until ``turn/completed`` posts ``idle``. Its message
    injection response completes immediately, so an empty active response id
    is not evidence that the Codex turn ended (mm:337458ba remediation).
    """

    return (
        str(snapshot.get("harness") or "").strip() == "codex-native"
        and normalize_omnigent_observation(dict(snapshot)) == "running"
    )


def _snapshot_projects_inactive_turn(snapshot: Mapping[str, Any]) -> bool:
    normalized = normalize_omnigent_observation(dict(snapshot))
    if normalized in {"completed", "failed", "canceled", "timed_out", "idle"}:
        return True
    if normalized == "waiting" or _snapshot_projects_live_native_turn(snapshot):
        # Background work that is still running can continue a waiting turn.
        return False
    active_response_is_projected = (
        "active_response_id" in snapshot or "activeResponseId" in snapshot
    )
    active_response_id = str(
        snapshot.get("active_response_id") or snapshot.get("activeResponseId") or ""
    ).strip()
    return (
        normalized in _NON_TERMINAL_STATUSES
        and active_response_is_projected
        and not active_response_id
    )


def _snapshot_confirms_current_turn_terminal(
    snapshot: Mapping[str, Any],
    *,
    marker: str,
    baseline_item_ids: frozenset[str] | None = None,
) -> bool:
    """Identify a structurally terminal assistant candidate for a marked turn.

    Stock Omnigent can emit ``response.completed`` for an intermediate response
    while the Codex turn remains active. A stale inactive projection is therefore
    corroborative only. Even this structural candidate must pass the bounded
    transcript-quiescence gate before it owns a terminal decision because an
    assistant preamble can be followed by a tool that has not appeared yet.
    """

    state = _marked_turn_item_state(
        snapshot,
        marker=marker,
        baseline_item_ids=baseline_item_ids,
    )
    return bool(
        state["progress"]
        and state["terminalAssistantAfterWork"]
        and not state["unfinishedToolCall"]
        and _snapshot_projects_inactive_turn(snapshot)
    )


def _snapshot_confirms_native_final_answer(
    snapshot: Mapping[str, Any],
    *,
    session_id: str,
    response_id: str,
    turn_state: Mapping[str, Any],
) -> bool:
    """Corroborate an observed native running/idle pair without a quiet wait.

    Phase alone is not turn completion. The caller supplies a native response
    id only after observing both lifecycle edges on the uninterrupted live
    stream. Require the visible marked user item and completed final answer to
    belong to that response, with no intervening or outstanding work. Ambiguous
    or older projections retain the ordinary quiescence fallback.
    """

    labels = snapshot.get("labels", {})
    if (
        snapshot.get("id") != session_id
        or snapshot.get("harness") != "codex-native"
        or snapshot.get("status") != "idle"
        or "active_response_id" not in snapshot
        or snapshot["active_response_id"] is not None
        or _snapshot_projects_active_response(snapshot)
        or snapshot.get("pending_inputs") != []
        or snapshot.get("pending_elicitations") != []
        or snapshot.get("terminal_pending") is not False
        or snapshot.get("background_task_count") not in (None, 0)
        or snapshot.get("background_tasks") not in (None, [])
        or snapshot.get("last_task_error")
        or not isinstance(labels, Mapping)
        or labels.get("omnigent.codex_native.collaboration_mode")
        not in (None, "default")
        or turn_state.get("boundarySource") != "marker"
    ):
        return False
    items = snapshot.get("items")
    marker_index = turn_state["markerIndex"]
    if (
        not isinstance(items, list)
        or items[marker_index].get("response_id") != response_id
    ):
        return False
    pending_calls: set[str] = set()
    last_assistant: Mapping[str, Any] | None = None
    instrumentation = turn_instrumentation_item_indexes(items, harness="codex-native")
    for index, item in enumerate(items[marker_index + 1 :], start=marker_index + 1):
        if not isinstance(item, Mapping) or item.get("status") != "completed":
            return False
        if item.get("response_id") != response_id:
            return False
        data = item.get("data")
        if not isinstance(data, Mapping):
            return False
        item_type = item.get("type")
        if item_type in {"function_call", "function_call_output"}:
            call_id = data.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                return False
            if item_type == "function_call":
                pending_calls.add(call_id)
            else:
                pending_calls.discard(call_id)
            # Only completed, paired native diff instrumentation may follow
            # the answer. Unlike the quiet heuristic, no unmatched call is
            # forgiven merely because an assistant message appeared later.
            if index in instrumentation:
                continue
            last_assistant = None
        elif item_type == "message" and data.get("role") == "assistant":
            if data.get("interrupted") or data.get("subagent_return_id"):
                return False
            last_assistant = item
        else:
            return False
    if pending_calls or last_assistant is None:
        return False
    data = last_assistant["data"]
    content = data.get("content")
    return (
        data.get("phase") == "final_answer"
        and isinstance(content, list)
        and any(
            isinstance(block, Mapping)
            and isinstance(block.get("text"), str)
            and block["text"].strip()
            for block in content
        )
    )


def _marked_turn_failure_snapshot(
    event: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    *,
    session_id: str,
    marker: str,
    arrived_after_message_post: bool,
    observed_at: str | None = None,
) -> dict[str, Any] | None:
    """Accept a live native failure without requiring successful provider output.

    Session status errors can precede every assistant/tool item. The live edge,
    matching session, latest marked user message, and absence of an active
    response own this failure together; a replayed edge or unrelated turn does
    not. Preserve the error even if a later idle projection already erased it.

    A native harness that never started (for example Codex parked on its
    sign-in screen) fails the turn with a ``response.failed`` whose error is
    marked ``undelivered``: the marked message stays queued in
    ``pending_inputs`` and is never projected as a user item. That queued
    message, not an item, then proves the failure belongs to this turn.
    """
    if event.get("type") == "response.failed":
        response = event.get("response")
        error = response.get("error") if isinstance(response, Mapping) else None
        if not isinstance(error, Mapping) or error.get("undelivered") is not True:
            return None
        current_turn_field = "pending_inputs"
    elif (
        event.get("type") == "session.status"
        and event.get("status") == "failed"
        and event.get("conversation_id") == session_id
    ):
        error = event.get("error")
        current_turn_field = "items"
    else:
        return None
    if (
        not arrived_after_message_post
        or not isinstance(error, Mapping)
        or not isinstance(error.get("message"), str)
        or not error["message"].strip()
        or _snapshot_projects_active_response(snapshot)
    ):
        return None
    entries = snapshot.get(current_turn_field)
    if not isinstance(entries, list):
        return None
    if current_turn_field == "pending_inputs":
        marked_entry = next(
            (
                entry
                for entry in entries
                if _nested_value_contains_text(entry, needle=marker)
            ),
            None,
        )
    else:
        latest_user = next(
            (
                item
                for item in reversed(entries)
                if isinstance(item, Mapping)
                and item.get("type") == "message"
                and isinstance(item.get("data"), Mapping)
                and item["data"].get("role") == "user"
            ),
            None,
        )
        marked_entry = (
            latest_user
            if latest_user is not None
            and _nested_value_contains_text(latest_user, needle=marker)
            else None
        )
    if marked_entry is None:
        return None
    safe_error = redact_raw_events([dict(error)])[0]
    return {
        **snapshot,
        "status": "failed",
        "last_task_error": safe_error,
        "providerFailureObservedAt": observed_at,
        "summary": safe_error["message"],
        "providerErrorCode": safe_error.get("code"),
    }


async def _unsupported_bundle_upload(bundle_ref: str) -> dict[str, Any]:
    raise OmnigentContractError(
        f"Omnigent bundleRef cannot be resolved by this activity: {bundle_ref}"
    )


class _JournaledTurnEvidence:
    """Rebuild what a retry must know about its turn from the saved journal.

    A native rejection is recovered only with durably recorded dispatch
    provenance. Old journals lack it and remain readable, but cannot prove
    that a failure was live rather than replayed before message dispatch.
    """

    def __init__(
        self,
        start_watchdog: _MarkedTurnStartWatchdog,
        *,
        snapshot: Mapping[str, Any] | None,
        session_id: str,
        marker: str,
    ) -> None:
        self._start_watchdog = start_watchdog
        self._snapshot = snapshot
        self._session_id = session_id
        self._marker = marker
        # When the failed frames that followed the dispatch were observed.
        self._failed_at: dict[int, str | None] = {}
        self.failure_snapshot: dict[str, Any] | None = None

    def observe_normalized(self, events: list[dict[str, Any]]) -> None:
        self._start_watchdog.restore_progress_events(events)
        for event in events:
            if event.get("normalizedStatus") != "failed":
                continue
            reconciliation = (event.get("metadata") or {}).get("reconciliation") or {}
            index = reconciliation.get("postDispatchRawEventIndex")
            if type(index) is int:
                self._failed_at[index] = event.get("timestamp")

    def observe_raw(self, first_index: int, events: list[dict[str, Any]]) -> None:
        for index, event in enumerate(events, start=first_index):
            self._start_watchdog.observe_terminal_response_event(event)
            if index not in self._failed_at or self._snapshot is None:
                continue
            failed_snapshot = _marked_turn_failure_snapshot(
                event,
                self._snapshot,
                session_id=self._session_id,
                marker=self._marker,
                arrived_after_message_post=True,
                observed_at=self._failed_at[index],
            )
            if failed_snapshot is not None:
                self.failure_snapshot = failed_snapshot


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _safe_heartbeat(details: dict[str, Any]) -> None:
    state = _ACTIVITY_HEARTBEAT_STATE.get()
    payload = dict(details)
    if state is not None:
        # All lifecycle and streaming tasks spawned by one Activity share this
        # mutable accumulator. A substrate-level liveness heartbeat therefore
        # preserves the latest session/cursor evidence instead of replacing it.
        state.update(details)
        payload = dict(state)
    try:
        activity.heartbeat(payload)
    except RuntimeError as exc:
        _logger.debug("Skipping Omnigent heartbeat outside activity context: %s", exc)
    except asyncio.CancelledError:
        # Cancellation owns the Activity lifecycle; a heartbeat must never
        # swallow it or convert it into a terminal failure.
        raise
    except Exception as exc:
        # A transient transport failure must not kill the background liveness
        # task. The next interval retry preserves session/cursor evidence and
        # keeps the 120s heartbeat timeout from firing on a healthy turn.
        _logger.debug("Omnigent heartbeat failed, will retry next interval: %s", exc)


@asynccontextmanager
async def omnigent_activity_heartbeat(
    *, interval_seconds: float | None = None
) -> AsyncIterator[None]:
    """Heartbeat the complete Activity, including host/workspace preparation."""

    state: dict[str, Any] = {}
    token = _ACTIVITY_HEARTBEAT_STATE.set(state)
    interval = max(
        0.01,
        float(
            _ACTIVITY_HEARTBEAT_INTERVAL_SECONDS
            if interval_seconds is None
            else interval_seconds
        ),
    )

    async def heartbeat() -> None:
        while True:
            _safe_heartbeat({"activityAlive": True})
            await asyncio.sleep(interval)

    with activity_ownership.journal_delivery_scope():
        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            yield
        finally:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
            _ACTIVITY_HEARTBEAT_STATE.reset(token)


def _heartbeat_details() -> tuple[Any, ...]:
    try:
        raw = getattr(activity.info(), "heartbeat_details", ())
    except RuntimeError:
        return ()
    if raw is None:
        return ()
    if isinstance(raw, tuple):
        return raw
    if isinstance(raw, list):
        return tuple(raw)
    return (raw,)


def _heartbeat_state() -> dict[str, Any]:
    for detail in reversed(_heartbeat_details()):
        if isinstance(detail, dict):
            return detail
    return {}


def _heartbeat_session_id(state: dict[str, Any]) -> str:
    return str(
        state.get("omnigentSessionId")
        or state.get("session_id")
        or state.get("sessionId")
        or ""
    ).strip()


async def _periodic_stream_heartbeat(
    *,
    session_id: str,
    event_count: dict[str, int],
    status: dict[str, str],
    interval_seconds: float = 30.0,
) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        _safe_heartbeat(
            {
                "omnigentSessionId": session_id,
                "normalizedStatus": status.get("value", "running"),
                "eventsCaptured": event_count.get("value", 0),
                "alive": True,
            }
        )


async def _observe_session(
    client: OmnigentHttpClient, session_id: str
) -> dict[str, Any]:
    """Read what the watchdog and the terminal decision judge a turn by.

    They need the ordered items and the runner and host liveness, and never the
    usage. Omnigent sums that over the whole child tree on each read, so a turn
    leaves it out while it is watched and its capture reads it once.
    """

    return await client.get_session(
        session_id, include_items=True, include_liveness=True, include_usage=False
    )


async def _await_marked_turn_terminal(
    *,
    client: OmnigentHttpClient,
    session_id: str,
    marker: str,
    baseline_item_ids: frozenset[str] | None = None,
    event_count: int,
    terminal_status: str,
    native_terminal_response_id: str | None = None,
    observation_diagnostics: list[dict[str, Any]] | None = None,
    timeout_seconds: float = 1800.0,
    interval_seconds: float = 2.0,
    quiet_period_seconds: float = _MARKED_TURN_QUIET_PERIOD_SECONDS,
    tool_only_quiet_period_seconds: float = (_MARKED_TOOL_ONLY_QUIET_PERIOD_SECONDS),
    turn_start_timeout_seconds: float = _MARKED_TURN_START_TIMEOUT_SECONDS,
    start_watchdog: _MarkedTurnStartWatchdog | None = None,
    allow_same_session_continuation: bool = False,
    stream_open: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    """Wait until a terminal event is stably projected into the marked turn.

    Omnigent sessions are interactive and normally return to ``idle`` after a
    turn, so the session snapshot itself does not become terminal. Stock native
    sessions can replay the prior SSE terminal frame and can briefly project an
    assistant preamble as their last item before its next tool appears. Marked
    item ordering plus a bounded stable period normally owns the terminal
    decision. A live, response-correlated native running/idle pair may skip that
    wait only when the marked snapshot also proves a completed final answer.
    Generic terminal frames and transient last assistants remain candidates.

    An idle projection beside unsettled work (see :func:`_snapshot_unsettled_work`)
    is stale and never completes, however long the transcript stays quiet. This
    poll does not read the event stream, so a caller that still has one passes
    ``stream_open`` and gets ``None`` back: the frames that say how the work
    ends must be consumed, and its periodic observations re-enter this poll.
    Without a stream the poll itself waits. Either way the watchdog's stall,
    approval and host-loss budgets bound the wait.

    OpenCode can leave the interactive session status at ``running`` after a
    post-dispatch terminal event when the bounded transcript ends with a tool
    output instead of final assistant text. After the longer tool-only quiet
    period, an explicitly supplied continuation owner can receive
    :class:`OmnigentSameSessionContinuationRequired`; elapsed time never turns
    an active provider projection into terminal success. The continuation owner
    can use the typed signal to continue the same session without releasing the
    authoritative workspace. Without that owner, polling continues under the
    existing timeout until the provider projects a terminal turn.

    A turn that never starts is distinct from a turn that is slow. The
    :class:`_MarkedTurnStartWatchdog` (the caller's dispatch-scoped instance
    when given, otherwise one bounded by ``turn_start_timeout_seconds``) raises
    :class:`OmnigentTurnNotStartedError` while the marked boundary is visible,
    no active response remains, and no item follows the marker. An active
    response defers the check only while present; only ordered progress
    permanently disarms it. Session-level ``running`` alone is not marked-turn
    start evidence. The no-progress ``timeout_seconds`` budget owns a turn that
    produced progress but never reached a terminal boundary.
    """

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(1.0, timeout_seconds)
    watchdog = start_watchdog or _MarkedTurnStartWatchdog(
        loop=loop, timeout_seconds=turn_start_timeout_seconds
    )
    quiet_signature: tuple[Any, ...] | None = None
    quiet_since: float | None = None
    native_children_absent = False
    last_snapshot: dict[str, Any] | None = None
    last_turn_state: dict[str, Any] | None = None
    while loop.time() < deadline:
        observation_started_at = loop.time()
        snapshot = await _observe_session(client, session_id)
        observation_completed_at = loop.time()
        observation_latency_seconds = observation_completed_at - observation_started_at
        # A session read can block behind the provider while a new tool call is
        # being projected. Never let that unobserved interval satisfy the quiet
        # window: the returned snapshot may describe the state at request start,
        # before work that completed while the HTTP request was in flight.
        observation_was_slow = observation_latency_seconds > max(
            0.01,
            interval_seconds * 4,
        )
        normalized = normalize_omnigent_observation(snapshot)
        turn_state = _marked_turn_item_state(
            snapshot,
            marker=marker,
            baseline_item_ids=baseline_item_ids,
        )
        last_snapshot = dict(snapshot)
        last_turn_state = dict(turn_state)
        progress = bool(turn_state["progress"])
        if not isinstance(snapshot.get("items"), list) and normalized in {
            "completed",
            "failed",
            "canceled",
            "timed_out",
        }:
            # Older/alternate Omnigent adapters do not project ordered items.
            # For those adapters, a terminal snapshot corroborates the live
            # post-dispatch terminal event without inventing item evidence.
            return (
                normalized
                if normalized in {"failed", "canceled", "timed_out"}
                else terminal_status
            ), snapshot
        if (
            normalized in {"failed", "canceled", "timed_out"}
            and turn_state["boundarySource"] is not None
            and progress
        ):
            # A marked provider failure is stronger than a replayed successful
            # SSE frame. Preserve the provider's current terminal authority so
            # cleanup or downstream terminal-contract checks cannot be the
            # first place that discovers the failed turn.
            return normalized, snapshot
        inactive = _snapshot_projects_inactive_turn(snapshot)
        watchdog.observe(
            snapshot,
            turn_state,
            observation_started_at=observation_started_at,
            observation_completed_at=observation_completed_at,
        )
        if (
            terminal_status == "completed"
            and native_terminal_response_id
            and not observation_was_slow
            and not observation_diagnostics
            and _snapshot_confirms_native_final_answer(
                snapshot,
                session_id=session_id,
                response_id=native_terminal_response_id,
                turn_state=turn_state,
            )
        ):
            # Native child spawns are not parent transcript items, and the
            # parent snapshot does not roll up their liveness. Exclude every
            # child-bearing session rather than infer completion from child
            # status. This optional lookup runs once, never extending the
            # fallback with repeated failures or an unbounded outage retry.
            if not native_children_absent:
                try:
                    children = await asyncio.wait_for(
                        client.list_session_child_sessions(session_id), timeout=2.0
                    )
                except (OmnigentClientError, TimeoutError):
                    children = None
                if (
                    isinstance(children, Mapping)
                    and children.get("data") == []
                    and children.get("has_more") is False
                    and not observation_diagnostics
                ):
                    native_children_absent = True
                    # A user input, running turn or provider failure may have
                    # arrived during the lookup. Re-enter through a fresh read
                    # and the ordinary failure/slow-observation checks.
                    continue
                native_terminal_response_id = None
            else:
                _safe_heartbeat(
                    {
                        "omnigentSessionId": session_id,
                        "normalizedStatus": "completed",
                        "eventsCaptured": event_count,
                        "firstMessagePosted": True,
                        "markedTurnTerminalEvidence": "codex_native_final_answer",
                        "turnQuietTargetSeconds": 0.0,
                    }
                )
                return "completed", snapshot
        elif native_children_absent:
            # The corroborating read changed or is no longer trustworthy.
            native_terminal_response_id = None
        held = bool(
            inactive and terminal_status == "completed" and watchdog.unsettled_work
        )
        if held and stream_open:
            watchdog.completion_held = True
            return None
        terminal_event_tool_only_candidate = bool(
            not inactive
            and not _snapshot_projects_live_native_turn(snapshot)
            and terminal_status == "completed"
            and progress
            and not turn_state["terminalAssistantAfterWork"]
            and not turn_state["unfinishedToolCall"]
        )
        stable_candidate = bool(
            progress
            and not held
            and not turn_state["unfinishedToolCall"]
            and (
                inactive
                or (
                    terminal_event_tool_only_candidate
                    and allow_same_session_continuation
                )
            )
        )
        signature = turn_state["signature"]
        if stable_candidate and isinstance(signature, tuple):
            if observation_was_slow or quiet_signature != signature:
                quiet_signature = signature
                quiet_since = observation_completed_at
            required_quiet_seconds = max(
                0.0,
                (
                    quiet_period_seconds
                    if turn_state["terminalAssistantAfterWork"]
                    else tool_only_quiet_period_seconds
                ),
            )
            if quiet_since is not None and (
                loop.time() - quiet_since >= required_quiet_seconds
            ):
                # A preamble assistant can launch another tool after the stale
                # idle/completed projection, and some turns end immediately
                # after a tool result without a final assistant. Accept an
                # inactive shape only after its bounded quiet period. A live
                # completion event plus quiet matched tool output is enough to
                # request bounded same-session recovery, never enough to
                # override an explicitly active provider projection.
                if terminal_event_tool_only_candidate:
                    raise OmnigentSameSessionContinuationRequired(
                        "Omnigent completed a response with stable matched tool "
                        "output while the provider session remained active",
                        session_id=session_id,
                        snapshot=snapshot,
                    )
                return (
                    normalized
                    if normalized in {"failed", "canceled", "timed_out"}
                    else terminal_status
                ), snapshot
        else:
            quiet_signature = None
            quiet_since = None
        _safe_heartbeat(
            {
                "omnigentSessionId": session_id,
                "normalizedStatus": (
                    normalized if normalized in _NON_TERMINAL_STATUSES else "running"
                ),
                "eventsCaptured": event_count,
                "firstMessagePosted": True,
                "terminalSnapshotPolling": True,
                "currentTurnProgress": progress,
                "currentTurnBoundarySource": turn_state["boundarySource"],
                "terminalAssistantAfterWork": bool(
                    turn_state["terminalAssistantAfterWork"]
                ),
                "unfinishedToolCall": bool(turn_state["unfinishedToolCall"]),
                "terminalEventToolOnlyCandidate": (
                    terminal_event_tool_only_candidate
                ),
                "turnQuietSeconds": (
                    round(loop.time() - quiet_since, 3)
                    if quiet_since is not None
                    else 0.0
                ),
                "turnQuietTargetSeconds": (
                    max(
                        0.0,
                        (
                            quiet_period_seconds
                            if turn_state["terminalAssistantAfterWork"]
                            else tool_only_quiet_period_seconds
                        ),
                    )
                    if stable_candidate
                    else None
                ),
                "snapshotLatencySeconds": round(observation_latency_seconds, 3),
                "snapshotLatencyResetQuietWindow": observation_was_slow,
                **watchdog.heartbeat_fields(),
            }
        )
        await asyncio.sleep(max(0.1, interval_seconds))
    diagnostics = _marked_turn_timeout_diagnostics(
        session_id=session_id,
        snapshot=last_snapshot,
        timeout_seconds=timeout_seconds,
        event_count=event_count,
        turn_state=last_turn_state,
    )
    raise OmnigentSessionStillRunningError(
        _marked_turn_timeout_message(diagnostics),
        session_id=session_id,
        snapshot=last_snapshot,
        timeout_seconds=timeout_seconds,
        event_count=event_count,
        turn_state=last_turn_state,
    )


def _inactive_marked_turn_terminal_status(
    snapshot: dict[str, Any],
    *,
    marker: str,
    baseline_item_ids: frozenset[str] | None,
) -> str | None:
    """Return terminal authority for a structurally complete inactive turn."""

    turn_state = _marked_turn_item_state(
        snapshot,
        marker=marker,
        baseline_item_ids=baseline_item_ids,
    )
    if (
        not _snapshot_projects_inactive_turn(snapshot)
        or not turn_state["progress"]
        or turn_state["unfinishedToolCall"]
    ):
        return None
    normalized = normalize_omnigent_observation(snapshot)
    return (
        normalized if normalized in {"failed", "canceled", "timed_out"} else "completed"
    )


async def _reconcile_inactive_marked_turn(
    *,
    client: OmnigentHttpClient,
    session_id: str,
    marker: str,
    baseline_item_ids: frozenset[str] | None,
    event_count: int,
    snapshot: dict[str, Any] | None = None,
    snapshot_observed_at: float | None = None,
    snapshot_completed_at: float | None = None,
    timeout_seconds: float = 1800.0,
    interval_seconds: float = 2.0,
    quiet_period_seconds: float = _MARKED_TURN_QUIET_PERIOD_SECONDS,
    tool_only_quiet_period_seconds: float = (_MARKED_TOOL_ONLY_QUIET_PERIOD_SECONDS),
    start_watchdog: _MarkedTurnStartWatchdog | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Recover a terminal turn whose SSE completion edge was not observed.

    Activity retry and stream reconnect can happen after Omnigent has already
    returned an interactive session to idle. The new stream then contains only
    liveness heartbeats, so waiting exclusively for another terminal frame can
    consume the Activity's entire ScheduleToClose budget. Reconcile only when
    the provider snapshot is inactive and the marked turn has completed tool
    structure; the existing bounded quiet-period poll remains the terminal
    authority and prevents stale idle projections from ending active work. Its
    callers own a stream, so a turn it finds unsettled returns ``None``.

    When a ``start_watchdog`` is supplied, every candidate snapshot is observed
    by it *before* terminal eligibility is tested, so an active projection seen
    on reattach or heartbeat is never forgotten by an early return. A caller
    that supplies ``snapshot`` also supplies ``snapshot_observed_at`` (the loop
    time its read was initiated) and ``snapshot_completed_at`` (the loop time
    the read completed); a read initiated before the watchdog deadline
    can only disarm the budget, never fire it, while host liveness always
    uses the completion time.
    """

    if snapshot is None:
        snapshot_observed_at = asyncio.get_running_loop().time()
        candidate = await _observe_session(client, session_id)
        snapshot_completed_at = asyncio.get_running_loop().time()
    else:
        candidate = snapshot
    if start_watchdog is not None:
        start_watchdog.observe(
            candidate,
            _marked_turn_item_state(
                candidate,
                marker=marker,
                baseline_item_ids=baseline_item_ids,
            ),
            observation_started_at=(
                snapshot_observed_at
                if snapshot_observed_at is not None
                else start_watchdog.started_at
            ),
            observation_completed_at=snapshot_completed_at,
        )
    terminal_status = _inactive_marked_turn_terminal_status(
        candidate,
        marker=marker,
        baseline_item_ids=baseline_item_ids,
    )
    if terminal_status is None:
        return None
    return await _await_marked_turn_terminal(
        client=client,
        session_id=session_id,
        marker=marker,
        baseline_item_ids=baseline_item_ids,
        event_count=event_count,
        terminal_status=terminal_status,
        timeout_seconds=timeout_seconds,
        interval_seconds=interval_seconds,
        quiet_period_seconds=quiet_period_seconds,
        tool_only_quiet_period_seconds=tool_only_quiet_period_seconds,
        start_watchdog=start_watchdog,
        stream_open=True,
    )


def _stream_queue() -> StreamQueue:
    return StreamQueue(
        max_items=_STREAM_QUEUE_MAX_EVENTS, max_bytes=_STREAM_QUEUE_MAX_BYTES
    )


async def _enqueue_stream_events(
    *,
    client: OmnigentHttpClient,
    session_id: str,
    queue: StreamQueue,
    message_posted: asyncio.Event,
    admitted: asyncio.Event | None = None,
    observation_diagnostics: list[dict[str, Any]] | None = None,
    native_prompt: _NativePermissionPrompt | None = None,
) -> None:
    failure: Exception | None = None
    try:
        if admitted is not None:
            try:
                stream = client.stream_events(
                    session_id,
                    on_admitted=admitted.set,  # type: ignore[call-arg]
                )
            except TypeError:
                # Duck-typed test fakes predate the admission hook: there is
                # no real admission to wait for, so mark it granted.
                admitted.set()
                stream = client.stream_events(session_id)
        else:
            stream = client.stream_events(session_id)
        try:
            async for event in stream:
                if native_prompt is not None:
                    native_prompt.observe_event(
                        event,
                        session_id=session_id,
                        observed_at=asyncio.get_running_loop().time(),
                    )
                size = len(json.dumps(event, default=str))
                await queue.put((event, message_posted.is_set(), size), size)
        finally:
            if native_prompt is not None:
                native_prompt.observe_stream_end()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if (
            message_posted.is_set()
            and observation_diagnostics is not None
            and isinstance(exc, OmnigentClientError)
            and isinstance(exc.__cause__, (httpx.ReadError, httpx.RemoteProtocolError))
        ):
            # The stream is closed and its admission slot has been released.
            # Keep the consumer's existing idle ticks observing the same turn
            # until its marked-turn checks, deadline or cancellation settle it.
            # Never submit a replacement turn or replay a live-tail stream.
            diagnostic = exc.diagnostics()
            _logger.warning(
                "Omnigent observation stream interrupted after dispatch; "
                "reconciling the same session: %s",
                diagnostic["message"],
            )
            observation_diagnostics.append(
                {
                    "code": "omnigent_stream_read_interrupted",
                    "transportError": type(exc.__cause__).__name__,
                    **diagnostic,
                }
            )
            await asyncio.Future()
        else:
            failure = exc
    finally:
        queue.end(failure)


_STREAM_IDLE_TICK: Any = object()


@dataclass(slots=True)
class _TurnFrame:
    """A journaled frame that the turn's owner has to act on."""

    event: dict[str, Any]
    frame_type: str
    normalized_status: str | None
    observed_at: str
    arrived_after_message_post: bool
    # Set when the frame reports the end of the live native response.
    completed_response_id: str | None = None

    @property
    def only_shows_liveness(self) -> bool:
        return (
            self.normalized_status not in _JOURNAL_FLUSH_NOW_STATUSES
            and self.event.get("type") != _ACCOUNT_USAGE_FRAME_TYPE
        )


async def _turn_frames(
    frames: StreamQueue,
    *,
    last_received_at: Callable[[], float],
    idle_tick_seconds: float,
) -> AsyncIterator[Any]:
    """Yield journaled frames, interleaving idle ticks while the stream is silent.

    An open SSE stream that emits nothing would otherwise block the consumer
    indefinitely; the provider client's stream read timeout is unbounded by
    design. Frames that need no action are journaled without appearing here,
    so silence is measured from the last one received.
    """

    loop = asyncio.get_running_loop()
    while True:
        waiting_since = loop.time()
        while True:
            silent_at = max(waiting_since, last_received_at()) + idle_tick_seconds
            try:
                frame = await asyncio.wait_for(
                    frames.get(), timeout=max(0.01, silent_at - loop.time())
                )
            except TimeoutError:
                if loop.time() < max(waiting_since, last_received_at()) + (
                    idle_tick_seconds
                ):
                    continue
                frame = _STREAM_IDLE_TICK
            break
        if frame is None:
            return
        yield frame


async def _cancel_omnigent_session(
    client: OmnigentHttpClient,
    session_id: str,
) -> None:
    with suppress(Exception):
        await client.interrupt(session_id)
    with suppress(Exception):
        snapshot = await client.get_session(session_id)
        normalized = normalize_omnigent_observation(snapshot)
        if normalized in {
            "created",
            "launching",
            "provisioning",
            "running",
            "waiting",
            "idle",
            "awaiting_approval",
            "intervention_requested",
        }:
            await client.stop_session(session_id)


async def _capture_cancelled_omnigent_session(
    *,
    client: OmnigentHttpClient,
    artifact_gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    session_id: str,
    agent_id: str | None,
    initial_snapshot: dict[str, Any] | None,
    first_message_request: dict[str, Any] | None,
    first_message_response: dict[str, Any] | None,
    first_message_posted: bool,
    first_message_response_identifiers: dict[str, str],
    journal: _ActiveJournal | None,
    capture_policy: dict[str, Any] | None,
    external_state: dict[str, Any] | None = None,
    before_deletion: bool = False,
) -> OmnigentCaptureBundle | None:
    """Save a cancelled session's evidence, or log why it could not be saved."""

    try:
        final_snapshot = await client.get_session(session_id)
        return await _build_capture_bundle(
            client=client,
            artifact_gateway=artifact_gateway,
            request=request,
            session_id=session_id,
            agent_id=agent_id,
            initial_snapshot=initial_snapshot,
            final_snapshot=final_snapshot or {"status": "canceled"},
            first_message_request=first_message_request,
            first_message_response=first_message_response,
            first_message_posted=first_message_posted,
            first_message_response_identifiers=first_message_response_identifiers,
            journal=journal,
            terminal_status="canceled",
            diagnostics={
                "cancelled": True,
                "failureClass": "system_error",
            },
            harvest_resources=True,
            capture_policy=capture_policy,
            external_state=external_state,
            before_deletion=before_deletion,
        )
    except Exception as exc:
        _logger.warning(
            "Evidence of cancelled Omnigent session %s could not be saved: %s: %s",
            session_id,
            type(exc).__name__,
            redact_sensitive_text(str(exc))[:512],
        )
        return None


async def _delete_cancelled_omnigent_session(
    *,
    client: OmnigentHttpClient,
    artifact_gateway: OmnigentArtifactGateway,
    run_store: OmnigentBridgeSessionStore | None,
    request: AgentExecutionRequest,
    session_id: str,
    bundle: OmnigentCaptureBundle | None,
) -> None:
    """Delete a cancelled session once its saved copy is proven.

    A failure before the delete keeps the provider's copy. Every failure is
    recorded on the bridge row and none is raised: the caller's cancellation is
    the outcome of this run.
    """

    if run_store is None:
        _logger.warning(
            "Kept cancelled Omnigent session %s: there is no durable store to "
            "commit a capture receipt to",
            session_id,
        )
        return
    code = "capture_receipt_uncommitted"
    try:
        terminal_refs = None
        if bundle is not None:
            terminal_refs = build_omnigent_terminal_refs(
                bundle,
                terminal_status="canceled",
                final_snapshot={"summary": "Omnigent session canceled"},
            )
            # A cancellation can land while a reattached turn is still reloading
            # its journal. The row's own journal refs are the complete ones.
            for key in ("rawSseStreamRef", "normalizedEventStreamRef"):
                terminal_refs["metadataRefs"].pop(key, None)
        await run_store.mark_terminal(
            request.idempotency_key,
            status="canceled",
            terminal_refs=terminal_refs,
            capture_receipt=build_capture_receipt(session_id, bundle),
        )
        code = "deletion_unconfirmed"
        await delete_captured_session(
            store=run_store,
            client=client,
            artifact_gateway=artifact_gateway,
            session_id=session_id,
        )
        return
    except SessionDeletionRefused as exc:
        code, failure = exc.reason, exc
    except Exception as exc:
        failure = exc
    summary = f"{type(failure).__name__}: {redact_sensitive_text(str(failure))}"[:512]
    _logger.warning(
        "Cancelled Omnigent session %s has no confirmed deletion (%s): %s",
        session_id,
        code,
        summary,
    )
    with suppress(Exception):
        await run_store.record_lifecycle_event(
            request.idempotency_key,
            event_type="provider_session_deletion",
            status="failed",
            code=code,
            summary=summary,
        )


def _first_message_response_identifiers(
    response: dict[str, Any] | None = None,
    *,
    pending_id: object | None = None,
    item_id: object | None = None,
) -> dict[str, str]:
    identifiers: dict[str, str] = {}
    if isinstance(response, dict):
        pending_id = response.get("pending_id", pending_id)
        item_id = response.get("item_id", item_id)
    for key, value in (("pendingId", pending_id), ("itemId", item_id)):
        text = str(value).strip() if value is not None else ""
        if text:
            identifiers[key] = text
    return identifiers


def _activity_attempt() -> int:
    """Return the current Temporal attempt without requiring Activity context."""

    try:
        return max(1, int(activity.info().attempt))
    except RuntimeError:
        return 1


def _journal_jsonl(items: list[dict[str, Any]]) -> str:
    return "".join(
        f"{json.dumps(item, sort_keys=True, default=str)}\n" for item in items
    )


class _StagedBatch(NamedTuple):
    """Where a committed batch lies, without its events."""

    start: int
    count: int
    size: int

    @classmethod
    def of(cls, batch: JournalBatch) -> _StagedBatch:
        return cls(batch.start, batch.count, len(batch.raw) + len(batch.normalized))


async def _journal_text(
    artifact_gateway: OmnigentArtifactGateway, ref: str
) -> AsyncIterator[str]:
    """Read one journal artifact in pieces that each end with a line."""

    rest = b""
    async for piece in artifact_gateway.read_pieces(ref):
        lines, newline, tail = piece.rpartition(b"\n")
        if newline:
            yield (rest + lines + newline).decode("utf-8")
            rest = tail
        else:
            rest += piece
    if rest:
        yield rest.decode("utf-8") + "\n"


class _ActiveJournal:
    """Persist each flush, then publish bounded pairs of immutable artifacts.

    A database batch precedes its index commit. While the batch is open the
    session and event deduplication key locate the body. Sealing switches those
    rows to the complete artifact and removes the batch in one transaction.

    Memory holds only events that no flush has committed yet. Chunks are
    uploaded by a task of their own, because a slow upload must not stop the
    journal from accepting events. Without a durable store nothing is
    committed, so every event stays in memory.
    """

    def __init__(
        self,
        *,
        artifact_gateway: OmnigentArtifactGateway,
        request: AgentExecutionRequest,
        run_store: OmnigentBridgeSessionStore | None,
        bridge_session_id: str | None,
    ) -> None:
        self._artifact_gateway = artifact_gateway
        self._request = request
        self._run_store = run_store if bridge_session_id else None
        self._bridge_session_id = bridge_session_id or ""
        #: Events recorded so far, saved ones included.
        self.raw_count = 0
        self.event_count = 0
        self._raw: list[dict[str, Any]] = []
        self._normalized: list[dict[str, Any]] = []
        self._pending_bytes = 0
        # Freeze the flush boundary before the transaction. If its commit
        # acknowledgement is lost, retry exactly those bytes, even if new
        # events have been received in the meantime.
        self._staging: tuple[JournalBatch, int, int, list[dict[str, Any]]] | None = None
        # A staged batch whose events are not all indexed yet.
        self._unindexed: tuple[_StagedBatch, list[dict[str, Any]]] | None = None
        self._batches: deque[_StagedBatch] = deque()
        self._chunks: list[dict[str, str]] = []
        # Held while the row's journal state and this object's copy change.
        self._lock = asyncio.Lock()
        self._publisher: asyncio.Task[None] | None = None
        self._publish_all = False
        self._retry_now = asyncio.Event()
        self._storage_outage_started: float | None = None
        self._storage_failures = 0

    async def restore(self, durable_row: Any, evidence: _JournaledTurnEvidence) -> None:
        """Take over every event that earlier attempts committed.

        Older complete pairs come first, including pre-chunk journals. The
        unsealed tail may include bytes committed just before an index failure,
        and releases that sealed a chunk before indexing it can have left the
        newest pair unindexed, so both are indexed again. Replay deduplicates
        them by event identity.
        """

        metadata = getattr(durable_row, "metadata_", None) or {}
        newest = {
            "raw": getattr(durable_row, "raw_events_ref", None),
            "normalized": getattr(durable_row, "normalized_events_ref", None),
        }
        self._chunks = [
            chunk
            for chunk in (*(metadata.get(SEALED_JOURNAL_CHUNKS_KEY) or []), newest)
            if chunk.get("raw") or chunk.get("normalized")
        ]
        for chunk in self._chunks:
            if ref := chunk.get("normalized"):
                async for text in _journal_text(self._artifact_gateway, ref):
                    events = parse_jsonl(text)
                    if chunk is self._chunks[-1]:
                        await self._index(events, ref=ref)
                    evidence.observe_normalized(events)
                    self.event_count += len(events)
            if ref := chunk.get("raw"):
                async for text in _journal_text(self._artifact_gateway, ref):
                    events = parse_jsonl(text)
                    evidence.observe_raw(self.raw_count, events)
                    self.raw_count += len(events)
        if JOURNAL_TAIL_KEY not in metadata:
            return
        async for batch in self._stored_batches():
            if not self._batches and batch.start != metadata[JOURNAL_TAIL_KEY]:
                break
            if batch.start != self.event_count:
                raise OmnigentArtifactError("Discontinuous Omnigent journal tail")
            events = parse_jsonl(batch.normalized)
            await self._index(events)
            evidence.observe_normalized(events)
            raw_events = parse_jsonl(batch.raw)
            evidence.observe_raw(self.raw_count, raw_events)
            self.raw_count += len(raw_events)
            self.event_count += len(events)
            self._batches.append(_StagedBatch.of(batch))
        if not self._batches:
            raise OmnigentArtifactError("Missing Omnigent journal tail")

    def append_raw(self, event: dict[str, Any], size: int) -> None:
        """Record a received frame. The event it normalizes to commits it."""
        self._raw.append(event)
        self.raw_count += 1
        self._pending_bytes += size

    def append(self, event: dict[str, Any]) -> None:
        """Record a normalized event. Flush makes it durable and indexed."""
        self._normalized.append(event)
        self.event_count += 1

    @property
    def pending(self) -> int:
        """How many events no flush has committed yet."""
        return len(self._normalized)

    @property
    def flush_due(self) -> bool:
        """Whether a flush can no longer wait for the frames behind it."""
        return (
            self.pending >= _JOURNAL_FLUSH_MAX_EVENTS
            or self._pending_bytes >= _JOURNAL_CHUNK_MAX_BYTES
        )

    async def flush(self, *, wait_for_storage: bool = False) -> None:
        """Commit every recorded event, and publish the chunks that are full.

        The committed batch is already recoverable, so only the end of the turn
        waits for object storage, and publishes the last partial chunk.
        """
        if self._run_store is None:
            return
        async with self._lock:
            try:
                await self._commit()
            except Exception:
                # A publication that failed after its commit moved the row on,
                # so its error is the cause of this one.
                self.check_storage()
                raise
        self._publish_all = wait_for_storage
        self.check_storage()
        if self._publisher is None and self._chunk_due():
            self._publisher = asyncio.create_task(self._publish_chunks())
        if wait_for_storage and self._publisher is not None:
            # A publication that waits out an outage tries again at once.
            self._retry_now.set()
            # A cancelled caller must not cut a publication off inside its
            # commit. close() stops the task between commits.
            await asyncio.shield(self._publisher)
            self._publisher = None

    async def _commit(self) -> None:
        while self._unindexed is not None or self._normalized:
            if self._unindexed is None:
                if self._staging is None:
                    normalized = list(self._normalized)
                    batch = JournalBatch(
                        self.event_count - len(normalized),
                        _journal_jsonl(redact_raw_events(self._raw)),
                        _journal_jsonl(normalized),
                    )
                    self._staging = (
                        batch, len(self._raw), self._pending_bytes, normalized
                    )
                batch, raw_count, pending_bytes, normalized = self._staging
                await self._run_store.stage_journal_batch(
                    self._bridge_session_id,
                    batch,
                    previous_ref=(
                        self._chunks[-1].get("normalized") if self._chunks else None
                    ),
                )
                del self._raw[:raw_count], self._normalized[: len(normalized)]
                self._pending_bytes -= pending_bytes
                self._staging = None
                self._unindexed = (_StagedBatch.of(batch), normalized)
            staged, events = self._unindexed
            await self._index(events)
            self._batches.append(staged)
            self._unindexed = None

    async def _index(
        self, events: list[dict[str, Any]], *, ref: str | None = None
    ) -> None:
        """Index events whose bodies are in ``ref``, or else in a staged batch."""
        for start in range(0, len(events), _JOURNAL_CHUNK_MAX_EVENTS):
            await self._run_store.append_events(
                self._bridge_session_id,
                [
                    {**event, "artifactRef": ref}
                    for event in events[start : start + _JOURNAL_CHUNK_MAX_EVENTS]
                ],
            )

    def check_storage(self) -> None:
        """Raise the error that ended background publication, if one did."""
        if self._publisher is not None and self._publisher.done():
            publisher, self._publisher = self._publisher, None
            publisher.result()

    def storage_retry_delay(
        self, exc: TemporalArtifactUnavailableError
    ) -> float | None:
        """Return the wait before the next storage write, or ``None`` to give up.

        Chunk publication and the terminal capture share this outage clock, so
        one outage gets one window however its writes are split.
        """

        if exc.dependency != "storage":
            return None
        now = time.monotonic()
        if self._storage_outage_started is None:
            self._storage_outage_started = now
        if now - self._storage_outage_started >= _JOURNAL_STORAGE_OUTAGE_WINDOW_SECONDS:
            return None
        delays = _JOURNAL_STORAGE_RETRY_DELAYS_SECONDS
        delay = delays[min(self._storage_failures, len(delays) - 1)]
        self._storage_failures += 1
        _logger.warning(
            "Artifact storage unavailable: %s (%s); %d journal events staged, "
            "retrying in %.0fs",
            exc,
            exc.code,
            sum(batch.count for batch in self._batches),
            delay,
        )
        return delay

    def _chunk(self) -> tuple[list[_StagedBatch], bool]:
        """Return the batches of the next chunk and whether they fill it."""
        batches = []
        count = size = 0
        for batch in self._batches:
            batches.append(batch)
            count += batch.count
            size += batch.size
            if count >= _JOURNAL_CHUNK_MAX_EVENTS or size >= _JOURNAL_CHUNK_MAX_BYTES:
                return batches, True
        return batches, False

    def _chunk_due(self) -> bool:
        batches, full = self._chunk()
        return bool(batches) and (full or self._publish_all)

    async def _publish_chunks(self) -> None:
        while self._chunk_due():
            await self._publish_chunk(self._chunk()[0])

    async def _publish_chunk(self, covered: list[_StagedBatch]) -> None:
        # Retries publish this same immutable prefix even if more batches
        # arrive behind it during a storage outage.
        start, end = covered[0].start, covered[-1].start + covered[-1].count
        batches = await self._run_store.read_journal_batches(
            self._bridge_session_id, start=start, end=end
        )
        refs: dict[str, str] = {}
        for kind in ("raw", "normalized"):
            refs[kind] = await self._upload(
                kind,
                f"{start:08d}.{end - start:08d}",
                "".join(getattr(batch, kind) for batch in batches),
            )
        async with self._lock:
            await self._run_store.attach_active_journal_refs(
                self._bridge_session_id,
                raw_ref=refs["raw"],
                normalized_ref=refs["normalized"],
                new_chunk=True,
                batches=batches,
            )
            self._chunks.append(refs)
            for _ in covered:
                self._batches.popleft()

    async def _upload(self, kind: str, name: str, payload: str) -> str:
        while True:
            try:
                ref = await self._artifact_gateway.write_text(
                    request=self._request,
                    name=f"runtime.omnigent.sse.{kind}.{name}.jsonl",
                    payload=payload,
                    link_type=f"runtime.omnigent.sse.{kind}",
                    content_type="application/x-ndjson",
                )
            except TemporalArtifactUnavailableError as exc:
                delay = self.storage_retry_delay(exc)
                if delay is None:
                    raise
                self._retry_now.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._retry_now.wait(), timeout=delay)
                continue
            if self._storage_outage_started is not None:
                _logger.info(
                    "Live Omnigent journal publication resumed after %.0fs of "
                    "artifact storage outage",
                    time.monotonic() - self._storage_outage_started,
                )
            self._storage_outage_started = None
            self._storage_failures = 0
            return ref

    async def close(self) -> None:
        """Stop background publication. Committed batches stay recoverable."""
        async with self._lock:
            publisher, self._publisher = self._publisher, None
            if publisher is None:
                return
            with suppress(Exception):
                await cancel_and_wait(publisher)
            if not publisher.cancelled() and (error := publisher.exception()):
                _logger.warning(
                    "Omnigent journal publication had failed: %s",
                    type(error).__name__,
                )

    async def _stored_batches(
        self, *, end: int | None = None
    ) -> AsyncIterator[JournalBatch]:
        for start, stop in await self._run_store.journal_windows(
            self._bridge_session_id
        ):
            if end is not None:
                stop = end if stop is None else min(stop, end)
            for batch in await self._run_store.read_journal_batches(
                self._bridge_session_id, start=start, end=stop
            ):
                yield batch

    async def read(self, kind: str) -> AsyncIterator[str]:
        """Yield the ``raw`` or ``normalized`` journal in order, in whole lines."""
        if self._run_store is not None and activity_ownership.journal_delivery_identity():
            await self._run_store.assert_journal_delivery(self._bridge_session_id)
        # Publication would move batches into a chunk during the read.
        await self.close()
        for chunk in self._chunks:
            if ref := chunk.get(kind):
                async for text in _journal_text(self._artifact_gateway, ref):
                    yield text
        if self._batches or self._unindexed is not None:
            async for batch in self._stored_batches(
                end=self.event_count - len(self._normalized)
            ):
                yield getattr(batch, kind)
        pending = redact_raw_events(self._raw) if kind == "raw" else self._normalized
        if pending:
            yield _journal_jsonl(pending)


async def _append_terminal_snapshot(
    *,
    journal: _ActiveJournal,
    request: AgentExecutionRequest,
    bridge_session_id: str | None,
    session_id: str,
    terminal_status: str,
    snapshot: Mapping[str, Any],
    event_count: dict[str, int],
    source: str | None = None,
) -> None:
    """Record how the turn ended when no provider event says it.

    ``source`` names the observation that a reconciled outcome came from.
    """

    payload: dict[str, Any] = {
        "type": "session.final_snapshot",
        "session": {**snapshot, "status": terminal_status},
    }
    if source is not None:
        payload["metadata"] = {"terminalReconciliationSource": source}
    event = build_omnigent_bridge_event(
        payload=payload,
        sequence=event_count["value"] + 1,
        request=request,
        omnigent_session_id=session_id,
        bridge_session_id=bridge_session_id,
    ).event
    if source is not None:
        marker_digest = hashlib.sha256(
            f"{session_id}\n{_first_message_marker(request=request)}".encode()
        ).hexdigest()
        event["deduplicationKey"] = f"terminal-reconciliation:{marker_digest}"
        moonmind_metadata = event["metadata"]["moonmind"]
        moonmind_metadata["source"] = "omnigent_terminal_reconciliation"
        moonmind_metadata["terminalReconciliationSource"] = source
    journal.append(event)
    event_count["value"] += 1
    await journal.flush()


def _resolved_marked_turn_timeout_seconds(request: AgentExecutionRequest) -> float:
    """Reserve part of the published Activity budget for one safe retry.

    The parent workflow sizes both StartToClose and ScheduleToClose from the
    published base budget. The local poll must therefore finish early enough
    for its retryable exception, Temporal backoff, session reattachment, and a
    terminal quiet-period check to occur before ScheduleToClose expires. The
    reserve is capped so a large request no longer inherits the old hidden
    1,800-second deadline, and at half the budget so short explicit budgets
    still spend most of their available window on the initial attempt.
    """

    if request.execution_budget is not None:
        return request.execution_budget.remaining_seconds(datetime.now(UTC))
    # Requests without an execution budget retain the historical retry reserve.
    base_seconds = float(
        resolve_execution_budget(
            agent_kind=request.agent_kind,
            timeout_policy=request.timeout_policy,
        ).base_seconds
    )
    retry_reserve_seconds = min(
        _MARKED_TURN_ACTIVITY_RETRY_RESERVE_SECONDS,
        base_seconds / 2.0,
    )
    return max(1.0, base_seconds - retry_reserve_seconds)


def _approval_wait_timeout_seconds(request: AgentExecutionRequest) -> float:
    """Bound an unanswered approval by the step's progress-stall window."""

    if request.execution_budget is not None:
        budget = request.execution_budget.budget
    else:
        budget = resolve_execution_budget(
            agent_kind=request.agent_kind,
            timeout_policy=request.timeout_policy,
        )
    return float(budget.progress_stall_seconds)


async def run_omnigent_execution(
    request: AgentExecutionRequest,
    *,
    artifact_gateway: OmnigentArtifactGateway | None = None,
    run_store: OmnigentBridgeSessionStore | None = None,
    resume_session_id: str | None = None,
    first_message_text: str | None = None,
    defer_bridge_terminal: bool = False,
    allow_same_session_continuation: bool = False,
    session_authority_sink: Any | None = None,
    transport_pool: Any | None = None,
) -> AgentRunResult:
    """Execute one Omnigent session and return only terminal AgentRunResult.

    ``transport_pool`` injects the process-wide pooled ``httpx.AsyncClient``
    (MoonLadderStudios/MoonMind#3878). When omitted, each transport block owns
    a short-lived client exactly as before, so no caller is required to manage
    a pool it does not have.
    """

    marked_turn_timeout_seconds = _resolved_marked_turn_timeout_seconds(request)
    gate = build_omnigent_gate()
    if not gate.enabled:
        raise RuntimeError(
            f"{OMNIGENT_DISABLED_MESSAGE} (missing: {', '.join(gate.missing)})"
        )

    client: OmnigentHttpClient | None = None
    session_id = ""
    bridge_session_id: str | None = None
    stream_task: asyncio.Task[None] | None = None
    # Loop times of the two observations the turn-start budget is anchored to:
    # when this attempt learned the marked message was accepted, and when the
    # pre-dispatch session snapshot was read.
    turn_dispatched_at: float | None = None
    initial_snapshot_observed_at: float | None = None
    initial_snapshot_completed_at: float | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    artifact_gateway = artifact_gateway or LocalOmnigentArtifactGateway()
    first_message: dict[str, Any] | None = None
    first_message_response: dict[str, Any] | None = None
    first_message_posted = False
    first_message_response_identifiers: dict[str, str] = {}
    initial_snapshot: dict[str, Any] | None = None
    pre_dispatch_item_ids: frozenset[str] | None = None
    journal: _ActiveJournal | None = None
    journal_task: asyncio.Task[None] | None = None
    event_diagnostics: list[dict[str, Any]] = []
    target_agent_id: str | None = None
    delete_after_harvest = False
    capture_policy: dict[str, Any] | None = None
    external_state: dict[str, Any] | None = None
    terminal_status: str | None = None
    try:
        # §16 rule 1: authorize the MoonMind principal + workflow + AgentRun +
        # bridge session before any provider call. Fails closed on missing
        # identity through the non-retryable user-error result path below.
        authorization = authorize_bridge_access(request)
        # §16 rule 1: authorize the durable bridge session before any provider
        # call; refuse cross-owner reuse of an idempotency key.
        if run_store is not None:
            assert_bridge_session_binding(
                authorization,
                await run_store.get_binding(request.idempotency_key),
            )
        selection = build_omnigent_selection(request)
        capture_policy = selection.capture
        external_state = _new_external_state_evidence(
            endpoint_ref=selection.endpoint_ref or "default",
            idempotency_key=request.idempotency_key,
        )
        observation_diagnostics: list[dict[str, Any]] = []
        native_prompt = _NativePermissionPrompt()
        profile_authorization = _profile_authorization_evidence(request)
        external_state.update(profile_authorization)
        capture_settings = resolve_capture_settings(capture_policy)
        delete_after_harvest = capture_settings.enabled(
            "deleteOmnigentSessionAfterHarvest"
        )
        # Live chunks hold the same events as the final journal, so a chosen
        # period applies to both. The row carries it to deployment compaction.
        journal_gateway = artifact_gateway
        journal_metadata: dict[str, Any] = {}
        if capture_settings.retention_days != DEFAULT_RETENTION_DAYS:
            journal_gateway = artifact_gateway.with_retention(
                capture_settings.retention_days
            )
            journal_metadata[JOURNAL_RETENTION_KEY] = capture_settings.retention_days
        async with omnigent_httpx_client(transport_pool) as httpx_client:
            client = OmnigentHttpClient(
                base_url=resolved_server_url(),
                api_token=resolved_api_token(),
                client=httpx_client,
                upstream_header_allowlist=resolved_proxy_forward_headers(),
                connect_outage_grace_seconds=_OMNIGENT_SERVER_OUTAGE_GRACE_SECONDS,
            )

            async def list_agents() -> list[dict[str, Any]]:
                raw = await _maybe_await(client.list_agents())
                if isinstance(raw, list):
                    return [item for item in raw if isinstance(item, dict)]
                if isinstance(raw, dict):
                    return _agent_items(raw)
                return []

            target = await resolve_omnigent_target(
                selection,
                list_agents=list_agents,
                upload_agent_bundle=_unsupported_bundle_upload,
                default_agent=OmnigentAgentSelection(
                    agent_name=resolved_default_agent_name()
                ),
            )
            target_agent_id = target.agent_id
            durable_row = None
            durable_terminal_status: str | None = None
            if run_store is not None:
                durable_row = await run_store.get_or_create(
                    request=request,
                    endpoint_ref=str(selection.endpoint_ref or "default"),
                    agent_id=target.agent_id,
                    agent_name=target.agent_name,
                    target_metadata={
                        "hostType": selection.session.host_type,
                        "workspace": selection.session.workspace,
                        **journal_metadata,
                    },
                )
                bridge_session_id = str(
                    getattr(durable_row, "bridge_session_id", "") or ""
                )
                if bridge_session_id and activity_ownership.journal_delivery_identity():
                    durable_row = await run_store.claim_journal_delivery(
                        bridge_session_id
                    )
                required_profile_authority = {
                    "providerProfileId",
                    "credentialGeneration",
                    "providerLeaseRef",
                    "hostBindingRef",
                    "hostLeaseRef",
                    "endpointRef",
                    "executionPlanRef",
                    "runtimeBindingRef",
                }
                if required_profile_authority <= set(profile_authorization):
                    durable_row = await run_store.bind_profile_authorization(
                        request=request,
                        endpoint_ref=str(profile_authorization["endpointRef"]),
                        provider_profile_id=str(
                            profile_authorization["providerProfileId"]
                        ),
                        provider_lease_id=str(
                            profile_authorization["providerLeaseRef"]
                        ),
                        credential_generation=int(
                            profile_authorization["credentialGeneration"]
                        ),
                        host_binding_ref=str(profile_authorization["hostBindingRef"]),
                        host_lease_ref=str(profile_authorization["hostLeaseRef"]),
                        omnigent_host_id=str(
                            profile_authorization.get("omnigentHostId") or ""
                        )
                        or None,
                        effective_launch_snapshot={
                            key: profile_authorization[key]
                            for key in (
                                "executionPlanRef",
                                "runtimeBindingRef",
                                "hostClassRef",
                                "launchPolicyRef",
                                "executionRealizerRef",
                            )
                            if profile_authorization.get(key) is not None
                        },
                    )
                bridge_session_id = str(
                    getattr(durable_row, "bridge_session_id", "") or ""
                )
                durable_terminal_status = _durable_terminal_status_with_evidence(
                    durable_row
                )
                external_state["bridgeSessionId"] = bridge_session_id
                assert_bridge_session_binding(
                    authorization,
                    BridgeSessionBinding(
                        workflow_id=str(
                            getattr(
                                durable_row,
                                "moonmind_workflow_id",
                                authorization.workflow_id,
                            )
                        ),
                        agent_run_id=str(
                            getattr(
                                durable_row,
                                "moonmind_agent_run_id",
                                authorization.agent_run_id,
                            )
                        ),
                    ),
                )

            retry_state = _heartbeat_state()
            heartbeat_pre_dispatch_item_ids = (
                _validated_pre_dispatch_item_ids(retry_state["preDispatchItemIds"])
                if "preDispatchItemIds" in retry_state
                else None
            )
            durable_pre_dispatch_item_ids = _persisted_pre_dispatch_item_ids(
                durable_row
            )
            if (
                heartbeat_pre_dispatch_item_ids is not None
                and durable_pre_dispatch_item_ids is not None
                and heartbeat_pre_dispatch_item_ids != durable_pre_dispatch_item_ids
            ):
                raise OmnigentContractError(
                    "Omnigent retry item frontier conflicts with durable state"
                )
            pre_dispatch_item_ids = (
                durable_pre_dispatch_item_ids
                if durable_pre_dispatch_item_ids is not None
                else heartbeat_pre_dispatch_item_ids
            )
            durable_session_id = str(
                getattr(durable_row, "omnigent_session_id", None) or ""
            ).strip()
            heartbeat_session_id = _heartbeat_session_id(retry_state)
            requested_resume_session_id = str(resume_session_id or "").strip()
            resolved_existing_session_ids = {
                value
                for value in (
                    durable_session_id,
                    heartbeat_session_id,
                    requested_resume_session_id,
                )
                if value
            }
            if len(resolved_existing_session_ids) > 1:
                raise OmnigentContractError(
                    "Omnigent continuation session conflicts with durable retry state"
                )
            session_id = (
                durable_session_id
                or heartbeat_session_id
                or requested_resume_session_id
            )
            first_message_posted = bool(retry_state.get("firstMessagePosted"))
            first_message_reconcile_required = False
            if durable_row is not None:
                first_message_reconcile_required = (
                    durable_row.first_message_state == FIRST_MESSAGE_POSTING
                )
                first_message_posted = (
                    durable_row.first_message_state == FIRST_MESSAGE_POSTED
                    or (
                        durable_row.first_message_state == FIRST_MESSAGE_TERMINAL
                        and getattr(durable_row, "first_message_posted_at", None)
                        is not None
                    )
                )
                first_message_response_identifiers = (
                    _first_message_response_identifiers(
                        pending_id=getattr(
                            durable_row, "first_message_pending_id", None
                        ),
                        item_id=getattr(durable_row, "first_message_item_id", None),
                    )
                )
                external_state["firstMessage"][
                    "durableState"
                ] = durable_row.first_message_state
                if first_message_response_identifiers:
                    external_state["firstMessage"]["responseIdentifiers"] = dict(
                        first_message_response_identifiers
                    )
            if session_id:
                external_state["retry"].update(
                    {
                        "sessionResolution": "attached",
                        "attached": True,
                        "attachSource": (
                            "bridge_session_store"
                            if durable_session_id
                            else (
                                "coordinator_continuation"
                                if requested_resume_session_id
                                else "activity_heartbeat"
                            )
                        ),
                    }
                )
            context_phases = (
                getattr(
                    getattr(session_authority_sink, "binding", None),
                    "phaseResults",
                    None,
                )
                or {}
            )
            unfinished_context_setup = (
                context_phases.get("runtimeContextContinuation") is not None
                and "runtimeContextForkBound" not in context_phases
            )
            if not session_id or unfinished_context_setup:
                session_payload, recovered_id = await prepare_workflow_session_create(
                    request=request,
                    selection=selection,
                    target=target,
                    client=client,
                    bridge=durable_row,
                    run_store=run_store,
                    provider_idempotency_key=request.idempotency_key,
                    session_authority_sink=session_authority_sink,
                )
                session_payload["labels"].setdefault("moonmind.issue", "MM-1059")
                if recovered_id:
                    if session_id and recovered_id != session_id:
                        raise OmnigentContractError(
                            "Recovered context session conflicts with durable retry state"
                        )
                    session_id = recovered_id
                    if run_store is not None:
                        await run_store.attach_session(
                            request.idempotency_key, session_id
                        )
                    external_state["retry"].update(
                        {
                            "sessionResolution": "attached",
                            "attached": True,
                            "attachSource": "provider_session_reconciliation",
                        }
                    )
            if not session_id:
                with control_plane_spans.omnigent_span(
                    control_plane_spans.SESSION_ENSURE_PROVIDER_ATTACHMENT,
                    runtime="omnigent",
                    harness=str(session_payload.get("harness") or "unknown"),
                    attempt_ordinal=_activity_attempt(),
                ):
                    create_response = await client.create_session(session_payload)
                session_id = _session_id(create_response)
                external_state["retry"].update(
                    {
                        "sessionResolution": "created",
                        "attached": False,
                        "attachSource": None,
                    }
                )
                if run_store is not None:
                    await run_store.attach_session(
                        request.idempotency_key,
                        session_id,
                    )
                _safe_heartbeat(
                    {
                        "omnigentSessionId": session_id,
                        "normalizedStatus": "running",
                        "eventsCaptured": 0,
                        "firstMessagePosted": False,
                    }
                )
            elif (
                run_store is not None
                and requested_resume_session_id
                and not durable_session_id
            ):
                await run_store.attach_session(
                    request.idempotency_key,
                    requested_resume_session_id,
                )
            if session_authority_sink is not None:
                # The realizer's durable runtime binding must own the session id
                # before snapshot retrieval, prompt preparation, or message POST.
                await session_authority_sink.session_created(session_id)
            initial_snapshot_observed_at = asyncio.get_running_loop().time()
            with suppress(Exception):
                initial_snapshot = await client.get_session(session_id)
            from moonmind.omnigent.session_launch import validate_session_process_home
            validate_session_process_home(initial_snapshot, selection.session.process_home)
            initial_snapshot_completed_at = asyncio.get_running_loop().time()
            record_session_created = (
                getattr(run_store, "record_session_created", None)
                if run_store is not None
                else None
            )
            if callable(record_session_created):
                snapshot_capabilities, snapshot_status = _session_authority_observation(
                    initial_snapshot
                )
                await record_session_created(
                    request.idempotency_key,
                    session_id=session_id,
                    agent_id=target.agent_id,
                    endpoint_ref=str(selection.endpoint_ref or "default"),
                    capabilities=snapshot_capabilities,
                    session_status=snapshot_status,
                    session_snapshot=initial_snapshot,
                )
            if (
                pre_dispatch_item_ids is None
                and not first_message_posted
                and not first_message_reconcile_required
            ):
                pre_dispatch_item_ids = _snapshot_item_ids(initial_snapshot)
                if pre_dispatch_item_ids is not None and run_store is not None:
                    record_frontier = getattr(
                        run_store, "record_first_message_item_frontier", None
                    )
                    if callable(record_frontier):
                        durable_row = await record_frontier(
                            request.idempotency_key,
                            item_ids=sorted(pre_dispatch_item_ids),
                        )
                        persisted_frontier = _persisted_pre_dispatch_item_ids(
                            durable_row
                        )
                        if persisted_frontier is not None:
                            pre_dispatch_item_ids = persisted_frontier
            if pre_dispatch_item_ids is not None:
                _safe_heartbeat(
                    {
                        "omnigentSessionId": session_id,
                        "firstMessagePosted": first_message_posted,
                        "preDispatchItemIds": sorted(pre_dispatch_item_ids),
                    }
                )

            if first_message_text is not None:
                first_message = {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": str(first_message_text).strip(),
                            }
                        ],
                    },
                }
                first_message["data"]["content"][0]["text"] = (
                    f"{_first_message_text(first_message)}\n\n"
                    f"{_first_message_marker(request=request)}"
                ).strip()
                prepared_digest = hashlib.sha256(
                    json.dumps(
                        first_message,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                retrieval_evidence = {
                    "state": "disabled",
                    "mode": "session_continuation",
                    "reason": "repository_publication_terminal_contract",
                    "preparedMessageDigest": prepared_digest,
                    "preparedMessageRef": await artifact_gateway.write_json(
                        request=request,
                        name="input.omnigent.first_message.prepared.json",
                        payload=first_message,
                        link_type="input.omnigent.first_message.prepared",
                    ),
                    "firstMessageConsumedContextRef": False,
                }
            else:
                first_message = await _build_omnigent_first_message(
                    request=request,
                    prompt=selection.prompt,
                    artifact_gateway=artifact_gateway,
                )
                first_message, retrieval_evidence = (
                    await _resolve_initial_context_message(
                        request=request,
                        first_message=first_message,
                        artifact_gateway=artifact_gateway,
                        run_store=run_store,
                        durable_row=durable_row,
                        workspace=selection.session.workspace,
                        include_idempotency_marker=selection.prompt.get(
                            "includeIdempotencyMarker", True
                        ),
                        # Realizers bind this from the admitted plan. Never
                        # infer command transport from the ambient runtime or
                        # the generic "omnigent" execution id.
                        runtime_command_harness_id=selection.agent.harness_override,
                    )
                )
            digest = str(retrieval_evidence["preparedMessageDigest"])
            marker = _first_message_marker(request=request)
            external_state["firstMessage"].update(
                {
                    "digest": digest,
                    "idempotencyMarkerPresent": selection.prompt.get(
                        "includeIdempotencyMarker", True
                    ),
                    "postedBeforeRetry": first_message_posted,
                    "reconcileRequired": first_message_reconcile_required,
                    "state": "posted" if first_message_posted else "prepared",
                }
            )
            retrieval_evidence["firstMessageDigest"] = digest
            external_state["initialRetrieval"] = retrieval_evidence
            if run_store is not None:
                try:
                    durable_row = await run_store.mark_prepared(
                        request.idempotency_key,
                        digest=digest,
                        marker=marker,
                    )
                    first_message_reconcile_required = (
                        durable_row.first_message_state == FIRST_MESSAGE_POSTING
                    )
                    external_state["firstMessage"][
                        "durableState"
                    ] = durable_row.first_message_state
                    external_state["firstMessage"][
                        "reconcileRequired"
                    ] = first_message_reconcile_required
                except OmnigentDigestMismatchError as exc:
                    external_state["retry"].update(
                        {
                            "firstMessageOutcome": "unrecoverable_mismatch",
                            "mismatchReason": "digest_mismatch",
                        }
                    )
                    bundle = await _build_capture_bundle(
                        client=client,
                        artifact_gateway=artifact_gateway,
                        request=request,
                        session_id=session_id,
                        agent_id=target.agent_id,
                        initial_snapshot=initial_snapshot,
                        final_snapshot=initial_snapshot or {"status": "failed"},
                        first_message_request=first_message,
                        first_message_response=None,
                        first_message_posted=first_message_posted,
                        first_message_response_identifiers=first_message_response_identifiers,
                        journal=journal,
                        terminal_status="failed",
                        diagnostics={
                            "error": str(exc),
                            "nonRetryable": True,
                            "failureClass": classify_omnigent_failure(
                                OmnigentFailureReason.FIRST_MESSAGE_DIGEST_MISMATCH
                            ),
                        },
                        harvest_resources=False,
                        external_state=external_state,
                    )
                    return build_omnigent_result(
                        request=request,
                        terminal_status="failed",
                        session_id=session_id,
                        agent_id=target.agent_id,
                        final_snapshot={
                            "status": "failed",
                            "summary": "First-message digest mismatch",
                        },
                        event_count=0,
                        capture_bundle=bundle,
                        failure_summary="First-message digest mismatch",
                        provider_error_code="omnigent_first_message_digest_mismatch",
                        failure_reason=(
                            OmnigentFailureReason.FIRST_MESSAGE_DIGEST_MISMATCH
                        ),
                    )
            stream_queue: (
                asyncio.Queue[tuple[dict[str, Any], bool] | BaseException | None] | None
            ) = None
            message_posted_gate = asyncio.Event()
            if first_message_reconcile_required:
                reconciliation_snapshot = await client.get_session(session_id)
                if not _snapshot_contains_first_message_marker(
                    reconciliation_snapshot,
                    digest=digest,
                    marker=marker,
                ):
                    external_state["retry"].update(
                        {
                            "firstMessageOutcome": "unrecoverable_mismatch",
                            "mismatchReason": "reconcile_failed",
                            "reconciliationChecked": True,
                            "markerFound": False,
                        }
                    )
                    bundle = await _build_capture_bundle(
                        client=client,
                        artifact_gateway=artifact_gateway,
                        request=request,
                        session_id=session_id,
                        agent_id=target.agent_id,
                        initial_snapshot=initial_snapshot,
                        final_snapshot=reconciliation_snapshot,
                        first_message_request=first_message,
                        first_message_response=None,
                        first_message_posted=first_message_posted,
                        first_message_response_identifiers=first_message_response_identifiers,
                        journal=journal,
                        terminal_status="failed",
                        diagnostics={
                            "error": "Unable to reconcile first-message posting state",
                            "failureClass": classify_omnigent_failure(
                                OmnigentFailureReason.AMBIGUOUS_POSTING_RECONCILIATION
                            ),
                        },
                        harvest_resources=False,
                        external_state=external_state,
                    )
                    return build_omnigent_result(
                        request=request,
                        terminal_status="failed",
                        session_id=session_id,
                        agent_id=target.agent_id,
                        final_snapshot={
                            "status": "failed",
                            "summary": "Unable to reconcile first-message posting state",
                        },
                        event_count=0,
                        capture_bundle=bundle,
                        failure_summary="Unable to reconcile first-message posting state",
                        provider_error_code="omnigent_first_message_reconcile_failed",
                        failure_reason=(
                            OmnigentFailureReason.AMBIGUOUS_POSTING_RECONCILIATION
                        ),
                    )
                if run_store is not None:
                    await run_store.mark_posted(request.idempotency_key)
                first_message_posted = True
                # A prior attempt posted this message; the budget runs from
                # this attempt's first knowledge that it was accepted.
                turn_dispatched_at = asyncio.get_running_loop().time()
                external_state["retry"].update(
                    {
                        "firstMessageOutcome": "reconciled",
                        "reconciliationChecked": True,
                        "markerFound": True,
                    }
                )
                external_state["firstMessage"]["state"] = "posted"
            if not first_message_posted:
                from moonmind.workflows.adapters.omnigent_client import (
                    stream_admission_timeout_seconds,
                )

                stream_queue = _stream_queue()
                stream_admitted = asyncio.Event()
                stream_task = asyncio.create_task(
                    _enqueue_stream_events(
                        client=client,
                        session_id=session_id,
                        queue=stream_queue,
                        message_posted=message_posted_gate,
                        admitted=stream_admitted,
                        observation_diagnostics=observation_diagnostics,
                        native_prompt=native_prompt,
                    )
                )
                # Reserve observation capacity before mutating provider
                # state: when streams are saturated the admission timeout is
                # dequeued here and the run fails before the first message is
                # posted (safe retry, first_message_posted stays False)
                # instead of reporting failure after provider work started.
                admission_deadline = (
                    asyncio.get_running_loop().time()
                    + stream_admission_timeout_seconds()
                )
                while not stream_admitted.is_set() and not stream_task.done():
                    if asyncio.get_running_loop().time() >= admission_deadline:
                        break
                    await asyncio.sleep(0.01)
                if not stream_admitted.is_set():
                    await cancel_and_wait(stream_task)
                    if isinstance(stream_queue.error, OmnigentClientError):
                        raise stream_queue.error
                    raise OmnigentClientError(
                        "Omnigent stream admission exhausted; control and "
                        "cleanup operations remain available",
                        failure_class="integration_error",
                    )
                await asyncio.sleep(0)
                if run_store is not None:
                    await run_store.mark_posting(request.idempotency_key)
                # The server may emit current-turn SSE events before the POST
                # response is returned. Open the current-turn gate immediately
                # before dispatch; anything already queued remains pre-post
                # replay, while events emitted during request handling are live.
                message_posted_gate.set()
                with control_plane_spans.omnigent_span(
                    control_plane_spans.TURN_SUBMIT,
                    runtime="omnigent",
                    attempt_ordinal=_activity_attempt(),
                ):
                    if request.execution_budget is not None:
                        request.execution_budget.activity_timeouts(
                            now=datetime.now(UTC),
                            start_to_close_seconds=1,
                            schedule_to_close_seconds=1,
                        )
                    first_message_response = await client.post_event(
                        session_id, first_message
                    )
                first_message_posted = True
                # The provider accepted the marked message at this instant; the
                # turn-start budget is anchored here, before the durable
                # bookkeeping and journal restoration that follow.
                turn_dispatched_at = asyncio.get_running_loop().time()
                first_message_response_identifiers = (
                    _first_message_response_identifiers(first_message_response)
                )
                if run_store is not None:
                    await run_store.mark_posted(
                        request.idempotency_key,
                        response=first_message_response,
                    )
                _safe_heartbeat(
                    {
                        "omnigentSessionId": session_id,
                        "normalizedStatus": "running",
                        "eventsCaptured": 0,
                        "firstMessagePosted": True,
                        "firstMessageDigest": digest,
                    }
                )
                external_state["retry"]["firstMessageOutcome"] = "posted"
                external_state["firstMessage"]["state"] = "posted"
            elif external_state["retry"]["firstMessageOutcome"] == "pending":
                external_state["retry"]["firstMessageOutcome"] = "already_posted"
                external_state["firstMessage"]["state"] = "posted"

            journal = _ActiveJournal(
                artifact_gateway=journal_gateway,
                request=request,
                run_store=run_store,
                bridge_session_id=bridge_session_id,
            )
            # One start watchdog per execution attempt: the budget for the first
            # evidence that the accepted turn started runs from the dispatch
            # acceptance recorded above (or from reattach when a prior attempt
            # posted the message), whichever path (reattach, heartbeat or idle
            # stream reconciliation, stream close, or a terminal frame) observes
            # the provider snapshot.
            start_watchdog = _MarkedTurnStartWatchdog(
                loop=asyncio.get_running_loop(),
                timeout_seconds=_MARKED_TURN_START_TIMEOUT_SECONDS,
                started_at=turn_dispatched_at,
                # Quiet tools retain the execution budget they were granted.
                # Reserve the existing recovery window before Activity expiry;
                # the over-base progress-extension grace is not an early kill.
                stall_timeout_seconds=marked_turn_timeout_seconds,
                approval_wait_timeout_seconds=_approval_wait_timeout_seconds(request),
                native_prompt=native_prompt,
            )
            start_watchdog.restore_progress(retry_state)
            start_watchdog.restore_approval_wait(retry_state)
            start_watchdog.restore_terminal_response_ids(
                retry_state.get("turnTerminalResponseIds")
            )
            durable_cursor = 0
            journaled_evidence = _JournaledTurnEvidence(
                start_watchdog,
                snapshot=(
                    initial_snapshot if isinstance(initial_snapshot, dict) else None
                ),
                session_id=session_id,
                marker=marker,
            )
            if durable_row is not None and bridge_session_id:
                if activity_ownership.journal_delivery_identity() is not None:
                    durable_row = await run_store.claim_journal_delivery(
                        bridge_session_id
                    )
                    durable_terminal_status = _durable_terminal_status_with_evidence(
                        durable_row
                    )
                await journal.restore(durable_row, journaled_evidence)
                durable_cursor = await run_store.latest_stream_cursor(bridge_session_id)
            if durable_cursor:
                # The current Omnigent stream endpoint has no cursor/resume
                # parameter. Preserve that discontinuity explicitly and once
                # instead of implying that the new connection is contiguous.
                gap_event = build_omnigent_bridge_event(
                    payload={
                        "type": "stream.resume_gap",
                        "status": "running",
                        "metadata": {
                            "reason": "upstream_replay_unavailable",
                            "lastDurableCursor": durable_cursor,
                        },
                    },
                    sequence=durable_cursor + 1,
                    request=request,
                    omnigent_session_id=session_id,
                    bridge_session_id=bridge_session_id,
                ).event
                gap_event["deduplicationKey"] = f"resume-gap:{durable_cursor}"
                journal.append(gap_event)
                await journal.flush()
                durable_cursor += 1

            event_count = {"value": durable_cursor}
            heartbeat_status = {"value": "running"}
            terminal_status = durable_terminal_status
            terminal_snapshot_override: dict[str, Any] | None = None
            if durable_terminal_status is not None:
                terminal_snapshot_override = dict(initial_snapshot or {})
                terminal_snapshot_override["status"] = durable_terminal_status
                durable_terminal_refs = dict(
                    getattr(durable_row, "terminal_refs", None) or {}
                )
                durable_summary = str(
                    durable_terminal_refs.get("summary") or ""
                ).strip()
                if durable_summary:
                    terminal_snapshot_override["summary"] = durable_summary
                if durable_terminal_status == "failed":
                    # A later interactive turn's snapshot cannot replace the
                    # already committed failure of this execution attempt.
                    terminal_snapshot_override.pop("last_task_error", None)
                    terminal_snapshot_override["providerErrorCode"] = (
                        durable_terminal_refs.get("failureCode")
                    )
                    terminal_snapshot_override["providerFailure"] = (
                        durable_terminal_refs.get("providerFailure")
                    )
                external_state["terminalReconciliation"] = {
                    "source": "durable_bridge_terminal",
                    "status": durable_terminal_status,
                }
            if terminal_status is None:
                journaled_failure = journaled_evidence.failure_snapshot
                if journaled_failure is not None:
                    terminal_status = "failed"
                    terminal_snapshot_override = journaled_failure
                    heartbeat_status["value"] = terminal_status
                    external_state["terminalReconciliation"] = {
                        "source": "journaled_native_failure",
                        "status": terminal_status,
                    }
            if (
                terminal_status is None
                and first_message_posted
                and bool(external_state["retry"].get("attached"))
                and isinstance(initial_snapshot, dict)
            ):
                reattached_terminal = await _reconcile_inactive_marked_turn(
                    client=client,
                    session_id=session_id,
                    marker=marker,
                    baseline_item_ids=pre_dispatch_item_ids,
                    event_count=event_count["value"],
                    snapshot=initial_snapshot,
                    snapshot_observed_at=initial_snapshot_observed_at,
                    snapshot_completed_at=initial_snapshot_completed_at,
                    timeout_seconds=marked_turn_timeout_seconds,
                    start_watchdog=start_watchdog,
                )
                if reattached_terminal is not None:
                    (
                        terminal_status,
                        terminal_snapshot_override,
                    ) = reattached_terminal
                    external_state["terminalReconciliation"] = {
                        "source": "reattached_inactive_snapshot",
                        "status": terminal_status,
                    }
                    await _append_terminal_snapshot(
                        journal=journal,
                        request=request,
                        bridge_session_id=bridge_session_id,
                        session_id=session_id,
                        terminal_status=terminal_status,
                        snapshot=terminal_snapshot_override,
                        event_count=event_count,
                        source="reattached_inactive_snapshot",
                    )
            turn_open = terminal_status is None
            if turn_open:
                heartbeat_task = asyncio.create_task(
                    _periodic_stream_heartbeat(
                        session_id=session_id,
                        event_count=event_count,
                        status=heartbeat_status,
                    )
                )
                if stream_queue is None or stream_task is None:
                    # Every live stream is consumed through the queue so the
                    # wait for the next frame can be bounded (idle ticks below)
                    # without cancelling the provider's SSE read mid-frame.
                    stream_queue = _stream_queue()
                    live_stream_gate = asyncio.Event()
                    live_stream_gate.set()
                    stream_task = asyncio.create_task(
                        _enqueue_stream_events(
                            client=client,
                            session_id=session_id,
                            queue=stream_queue,
                            message_posted=live_stream_gate,
                            observation_diagnostics=observation_diagnostics,
                            native_prompt=native_prompt,
                        )
                    )
            # A turn whose end no provider event reports gets a synthetic one. It
            # is recorded last, after every frame received before the decision.
            terminal_edge: Mapping[str, Any] | None = None
            terminal_edge_source: str | None = None
            next_terminal_reconciliation_at = 0.0
            native_account_usage = NativeAccountUsagePublisher(
                profile_authorization=profile_authorization, session_id=session_id
            )
            turn_frames = _stream_queue()
            frame_received_at = 0.0

            async def journal_frames() -> None:
                """Commit every received frame, then pass on what needs action.

                This runs beside the turn's decisions because Omnigent drops a
                reader that falls behind: a snapshot read, a terminal poll or a
                slow upload must not stop the journal from reading. A frame can
                end the turn only after it is committed.
                """

                nonlocal native_completion_disqualified, frame_received_at
                live_native_response_id: str | None = None
                uncommitted: list[tuple[_TurnFrame, int]] = []
                failure: BaseException | None = None
                try:
                    while (received := await stream_queue.get()) is not None:
                        event, arrived_after_message_post, size = received
                        frame_received_at = asyncio.get_running_loop().time()
                        event_count["value"] += 1
                        journal.append_raw(retained_omnigent_event(event), size)
                        normalization = build_omnigent_bridge_event(
                            payload=event,
                            sequence=event_count["value"],
                            request=request,
                            omnigent_session_id=session_id,
                            bridge_session_id=bridge_session_id,
                        )
                        bridge_event = normalization.event
                        event_type = str(event.get("type") or "")
                        if (
                            event_type == "stream.resume_gap"
                            or event_type.startswith("session.child")
                            or child_session_from_event(
                                event, parent_session_id=session_id
                            )
                        ):
                            # Archived children are omitted by child_sessions, but
                            # native registration publishes this live signal before
                            # returning. Keep the veto even after a child disappears.
                            native_completion_disqualified = True
                        native_status_event = (
                            arrived_after_message_post
                            and not native_completion_disqualified
                            and external_state["retry"]["firstMessageOutcome"]
                            == "posted"
                            and not observation_diagnostics
                            and event.get("type") == "session.status"
                            and event.get("conversation_id") == session_id
                        )
                        if native_status_event and event.get("status") == "running":
                            live_native_response_id = _provider_response_id(event)
                        if arrived_after_message_post:
                            start_watchdog.observe_terminal_response_event(event)
                            start_watchdog.observe_progress_event(event)
                            # Persist observation provenance with the same journal
                            # pair as the event, before any crash-prone snapshot or
                            # harvest work. Provider payloads cannot set this field.
                            bridge_event["metadata"]["reconciliation"].update(
                                {
                                    "postDispatchRawEventIndex": journal.raw_count - 1,
                                    **start_watchdog.heartbeat_fields(),
                                }
                            )
                        if (
                            normalization.diagnostic is not None
                            and len(event_diagnostics) < _MAX_EVENT_DIAGNOSTICS
                        ):
                            event_diagnostics.append(normalization.diagnostic)
                        journal.append(bridge_event)
                        normalized = bridge_event["normalizedStatus"]
                        frame = _TurnFrame(
                            event=event,
                            frame_type=bridge_event["type"],
                            normalized_status=normalized,
                            observed_at=bridge_event["timestamp"],
                            arrived_after_message_post=arrived_after_message_post,
                            completed_response_id=(
                                live_native_response_id
                                if native_status_event
                                and event.get("status") == "idle"
                                and not event.get("error")
                                and live_native_response_id
                                == _provider_response_id(event)
                                else None
                            ),
                        )
                        if (
                            not frame.only_shows_liveness
                            or frame.frame_type in _LIVENESS_FRAME_TYPES
                        ):
                            uncommitted.append((frame, size))
                        # Commit the redacted batch and its index before waiting
                        # for the provider or passing on a turn-ending status;
                        # only while further frames are already queued may a
                        # bounded batch share one commit, so a fast stream cannot
                        # outpace persistence.
                        if (
                            stream_queue.empty()
                            or journal.flush_due
                            or normalized in _JOURNAL_FLUSH_NOW_STATUSES
                        ):
                            await journal.flush()
                            for committed, committed_size in uncommitted:
                                waiting = turn_frames.newest
                                if (
                                    committed.only_shows_liveness
                                    and waiting is not None
                                    and waiting.only_shows_liveness
                                ):
                                    # One observation answers both.
                                    waiting.frame_type = committed.frame_type
                                else:
                                    await turn_frames.put(committed, committed_size)
                            uncommitted.clear()
                        _safe_heartbeat(
                            {
                                "omnigentSessionId": session_id,
                                "normalizedStatus": normalized,
                                "eventsCaptured": event_count["value"],
                                "firstMessagePosted": True,
                                "eventType": bridge_event["type"],
                                **start_watchdog.heartbeat_fields(),
                            }
                        )
                except asyncio.CancelledError as exc:
                    if activity_ownership.delivery_was_revoked():
                        failure = exc
                    raise
                except BaseException as exc:
                    failure = exc
                    if isinstance(exc, Exception):
                        # A failing stream must not strand events it delivered.
                        with suppress(Exception):
                            await journal.flush()
                finally:
                    turn_frames.end(failure)

            async def stop_stream(*, keep_received: bool) -> None:
                """Stop reading, and journal the frames that had already arrived."""
                turn_frames.abandon()
                try:
                    await cancel_and_wait(heartbeat_task)
                    await cancel_and_wait(stream_task)
                    if stream_queue is not None:
                        # A task cancelled before its first step ends nothing.
                        stream_queue.end()
                    if keep_received and journal_task is not None:
                        _done, unfinished = await asyncio.wait(
                            {journal_task}, timeout=_JOURNAL_DRAIN_SECONDS
                        )
                        if unfinished:
                            _logger.warning(
                                "Frames of Omnigent session %s were received but "
                                "not journaled within %.0fs",
                                session_id,
                                _JOURNAL_DRAIN_SECONDS,
                            )
                finally:
                    await cancel_and_wait(journal_task)
                if stream_queue is not None:
                    _logger.info(
                        "Omnigent stream of session %s closed: %d events, at most "
                        "%d (%d bytes) waiting for the journal",
                        session_id,
                        event_count["value"],
                        stream_queue.peak_items,
                        stream_queue.peak_bytes,
                    )
                if observation_diagnostics:
                    external_state["observationDiagnostics"] = observation_diagnostics

            native_completion_disqualified = (
                external_state["retry"]["sessionResolution"] != "created"
                or pre_dispatch_item_ids != frozenset()
            )

            async def observe_marked_turn(
                source: str, *, reconcile: bool = True
            ) -> bool:
                """Read the provider snapshot and evaluate the marked turn once.

                Owned by the post-dispatch path and run on liveness frames and
                on idle stream ticks alike, so the turn's budgets and
                inactive-turn reconciliation never depend on a terminal SSE
                frame arriving. ``reconcile=False`` evaluates only the budgets,
                for frames that can have lifecycle edges queued behind them.
                Returns ``True`` when a terminal turn was reconciled.
                """

                nonlocal terminal_status, terminal_snapshot_override
                nonlocal next_terminal_reconciliation_at
                nonlocal terminal_edge, terminal_edge_source
                # A silent stream flushes nothing, so look for a failed upload here.
                journal.check_storage()
                observed_at = asyncio.get_running_loop().time()
                next_terminal_reconciliation_at = (
                    observed_at + _TERMINAL_RECONCILIATION_INTERVAL_SECONDS
                )
                observed_snapshot = await _observe_session(client, session_id)
                observed_completed_at = asyncio.get_running_loop().time()
                if reconcile:
                    reconciled = await _reconcile_inactive_marked_turn(
                        client=client,
                        session_id=session_id,
                        marker=marker,
                        baseline_item_ids=pre_dispatch_item_ids,
                        event_count=event_count["value"],
                        snapshot=observed_snapshot,
                        snapshot_observed_at=observed_at,
                        snapshot_completed_at=observed_completed_at,
                        timeout_seconds=marked_turn_timeout_seconds,
                        start_watchdog=start_watchdog,
                    )
                else:
                    start_watchdog.observe(
                        observed_snapshot,
                        _marked_turn_item_state(
                            observed_snapshot,
                            marker=marker,
                            baseline_item_ids=pre_dispatch_item_ids,
                        ),
                        observation_started_at=observed_at,
                        observation_completed_at=observed_completed_at,
                    )
                    reconciled = None
                observed_status = normalize_omnigent_observation(observed_snapshot)
                _safe_heartbeat(
                    {
                        "omnigentSessionId": session_id,
                        "normalizedStatus": (
                            observed_status
                            if observed_status in _NON_TERMINAL_STATUSES
                            else "running"
                        ),
                        "eventsCaptured": event_count["value"],
                        "firstMessagePosted": True,
                        "markedTurnObservationSource": source,
                        **start_watchdog.heartbeat_fields(),
                    }
                )
                if reconciled is None:
                    return False
                terminal_status, terminal_snapshot_override = reconciled
                external_state["terminalReconciliation"] = {
                    "source": source,
                    "status": terminal_status,
                }
                terminal_edge, terminal_edge_source = terminal_snapshot_override, source
                heartbeat_status["value"] = terminal_status
                return True

            try:
                if turn_open:
                    journal_task = asyncio.create_task(journal_frames())
                else:
                    turn_frames.end()
                async for frame in _turn_frames(
                    turn_frames,
                    last_received_at=lambda: frame_received_at,
                    idle_tick_seconds=_TERMINAL_RECONCILIATION_INTERVAL_SECONDS,
                ):
                    if frame is _STREAM_IDLE_TICK:
                        # The stream is open but silent. Neither the start
                        # budget nor terminal reconciliation may wait on a frame
                        # that is not coming.
                        if await observe_marked_turn("stream_idle_snapshot"):
                            break
                        continue
                    event = frame.event
                    normalized = frame.normalized_status
                    arrived_after_message_post = frame.arrived_after_message_post
                    # Bounded and never raises; quota is observation only.
                    await native_account_usage.observe(event)
                    frame_type = frame.frame_type
                    if (
                        frame_type in _LIVENESS_FRAME_TYPES
                        and asyncio.get_running_loop().time()
                        >= next_terminal_reconciliation_at
                    ):
                        # Liveness frames are the only stream evidence while a
                        # native harness works, waits on a prompt, or never
                        # starts; evaluate the turn's budgets without waiting
                        # for a terminal frame.
                        if await observe_marked_turn(
                            frame_type.replace(".", "_") + "_snapshot",
                            reconcile=frame_type in _HEARTBEAT_FRAME_TYPES,
                        ):
                            break
                    if normalized in {"awaiting_approval", "intervention_requested"}:
                        heartbeat_status["value"] = normalized
                        _safe_heartbeat(
                            {
                                "normalizedStatus": normalized,
                                "omnigentSessionId": session_id,
                                "eventsCaptured": event_count["value"],
                                "firstMessagePosted": True,
                            }
                        )
                        continue
                    if normalized in {
                        "completed",
                        "failed",
                        "canceled",
                        "timed_out",
                        "idle",
                    }:
                        # Native Codex reports a successful turn by returning
                        # the interactive session to idle. Treat that edge as
                        # a completion candidate only; the marked-turn
                        # structural and quiescence checks below still own the
                        # terminal decision.
                        terminal_event_status = (
                            "completed" if normalized == "idle" else normalized
                        )
                        terminal_observed_at = asyncio.get_running_loop().time()
                        terminal_snapshot = await _observe_session(client, session_id)
                        terminal_completed_at = asyncio.get_running_loop().time()
                        failed_snapshot = _marked_turn_failure_snapshot(
                            event,
                            terminal_snapshot,
                            session_id=session_id,
                            marker=marker,
                            arrived_after_message_post=arrived_after_message_post,
                            observed_at=frame.observed_at,
                        )
                        if failed_snapshot is not None:
                            terminal_status = "failed"
                            terminal_snapshot_override = failed_snapshot
                            heartbeat_status["value"] = terminal_status
                            break
                        terminal_turn_state = _marked_turn_item_state(
                            terminal_snapshot,
                            marker=marker,
                            baseline_item_ids=pre_dispatch_item_ids,
                        )
                        if (
                            terminal_event_status == "completed"
                            and isinstance(terminal_snapshot.get("items"), list)
                            and not terminal_turn_state["progress"]
                        ):
                            # Message injection can complete before the native
                            # harness starts. Keep consuming live failures and
                            # progress; the shared watchdog still bounds silence.
                            start_watchdog.observe(
                                terminal_snapshot,
                                terminal_turn_state,
                                observation_started_at=terminal_observed_at,
                                observation_completed_at=terminal_completed_at,
                            )
                            continue
                        current_turn_progress = (
                            _snapshot_confirms_current_turn_terminal(
                                terminal_snapshot,
                                marker=marker,
                                baseline_item_ids=pre_dispatch_item_ids,
                            )
                        )
                        if arrived_after_message_post and not current_turn_progress:
                            marker_visible = _snapshot_contains_first_message_marker(
                                terminal_snapshot,
                                digest=digest,
                                marker=marker,
                            )
                            if marker_visible:
                                for _ in range(20):
                                    await asyncio.sleep(0.25)
                                    terminal_snapshot = await _observe_session(
                                        client, session_id
                                    )
                                    current_turn_progress = (
                                        _snapshot_confirms_current_turn_terminal(
                                            terminal_snapshot,
                                            marker=marker,
                                            baseline_item_ids=pre_dispatch_item_ids,
                                        )
                                    )
                                    if current_turn_progress:
                                        break
                        if not current_turn_progress and not arrived_after_message_post:
                            # A terminal frame queued before the message was
                            # posted belongs to the preceding turn. Keep the
                            # stream open for the current turn's terminal event
                            # instead of accepting stale completion.
                            continue
                        settled = await _await_marked_turn_terminal(
                            client=client,
                            session_id=session_id,
                            marker=marker,
                            baseline_item_ids=pre_dispatch_item_ids,
                            event_count=event_count["value"],
                            terminal_status=terminal_event_status,
                            native_terminal_response_id=frame.completed_response_id,
                            observation_diagnostics=observation_diagnostics,
                            timeout_seconds=marked_turn_timeout_seconds,
                            start_watchdog=start_watchdog,
                            allow_same_session_continuation=allow_same_session_continuation,
                            stream_open=True,
                        )
                        if settled is None:
                            continue
                        terminal_status, terminal_snapshot_override = settled
                        if normalized == "idle" and terminal_status == "completed":
                            terminal_edge = (
                                terminal_snapshot_override or terminal_snapshot
                            )
                        heartbeat_status["value"] = terminal_status
                        break
            except BaseException as exc:
                # A successor may already own the journal of a revoked delivery.
                await stop_stream(
                    keep_received=isinstance(exc, Exception)
                    or (
                        isinstance(exc, asyncio.CancelledError)
                        and not activity_ownership.delivery_was_revoked()
                    )
                )
                if isinstance(exc, Exception):
                    with suppress(Exception):
                        await journal.flush()
                raise
            await stop_stream(keep_received=True)
            if terminal_status is not None and turn_frames.error is not None:
                _logger.warning(
                    "Omnigent stream of session %s failed after its turn had ended: %s",
                    session_id,
                    type(turn_frames.error).__name__,
                )
            if terminal_edge is not None:
                await _append_terminal_snapshot(
                    journal=journal,
                    request=request,
                    bridge_session_id=bridge_session_id,
                    session_id=session_id,
                    terminal_status=terminal_status,
                    snapshot=terminal_edge,
                    event_count=event_count,
                    source=terminal_edge_source,
                )
            # Terminal evidence is committed before the turn's outcome is acted on.
            await journal.flush(wait_for_storage=True)
            if bridge_session_id and activity_ownership.journal_delivery_identity():
                await run_store.assert_journal_delivery(bridge_session_id)

            final_snapshot_observed_at: float | None = None
            final_snapshot_completed_at: float | None = None
            if terminal_snapshot_override is not None:
                final_snapshot = terminal_snapshot_override
            else:
                final_snapshot_observed_at = asyncio.get_running_loop().time()
                final_snapshot = await client.get_session(session_id)
                final_snapshot_completed_at = asyncio.get_running_loop().time()
            if terminal_status is None:
                normalized_snapshot = normalize_omnigent_observation(final_snapshot)
                closed_turn_state = (
                    _marked_turn_item_state(
                        final_snapshot,
                        marker=marker,
                        baseline_item_ids=pre_dispatch_item_ids,
                    )
                    if isinstance(final_snapshot.get("items"), list)
                    else None
                )
                if (
                    closed_turn_state is not None
                    and final_snapshot_observed_at is not None
                ):
                    # A heartbeat snapshot may have projected the transient
                    # injection response as active immediately before the SSE
                    # stream closed. Refresh the shared watchdog from the
                    # stream-closed snapshot before deciding whether the start
                    # budget owns recovery; only ordered progress permanently
                    # disarms it.
                    start_watchdog.observe(
                        final_snapshot,
                        closed_turn_state,
                        observation_started_at=final_snapshot_observed_at,
                        observation_completed_at=final_snapshot_completed_at,
                    )
                if start_watchdog.completion_held or (
                    closed_turn_state is not None
                    and closed_turn_state["boundarySource"] is not None
                    and not closed_turn_state["progress"]
                    and start_watchdog.armed
                    and _snapshot_projects_inactive_turn(final_snapshot)
                    and not _snapshot_projects_active_response(final_snapshot)
                ):
                    # The stream closed before the accepted turn produced any
                    # work: the never-started signature. The start budget owns
                    # it rather than an immediate ambiguous failure. Keep
                    # polling the ordered snapshot; the watchdog fails with the
                    # typed code at its deadline, or the poll follows the turn
                    # to its terminal if work appears. A held turn polls too.
                    terminal_status, final_snapshot = await _await_marked_turn_terminal(
                        client=client,
                        session_id=session_id,
                        marker=marker,
                        baseline_item_ids=pre_dispatch_item_ids,
                        event_count=event_count["value"],
                        terminal_status=(
                            normalized_snapshot
                            if normalized_snapshot
                            in {"failed", "canceled", "timed_out"}
                            else "completed"
                        ),
                        timeout_seconds=marked_turn_timeout_seconds,
                        start_watchdog=start_watchdog,
                        allow_same_session_continuation=allow_same_session_continuation,
                    )
                    external_state["terminalReconciliation"] = {
                        "source": "stream_closed_snapshot",
                        "status": terminal_status,
                    }
                elif normalized_snapshot in {
                    "completed",
                    "failed",
                    "canceled",
                    "timed_out",
                }:
                    if closed_turn_state is not None:
                        if not closed_turn_state["progress"]:
                            diagnostics = _marked_turn_timeout_diagnostics(
                                session_id=session_id,
                                snapshot=final_snapshot,
                                timeout_seconds=None,
                                event_count=event_count["value"],
                                turn_state=closed_turn_state,
                            )
                            raise OmnigentSessionStillRunningError(
                                _marked_turn_evidence_message(
                                    "Omnigent stream ended before the current marked "
                                    "turn produced provider work",
                                    diagnostics,
                                ),
                                session_id=session_id,
                                snapshot=final_snapshot,
                                event_count=event_count["value"],
                                turn_state=closed_turn_state,
                            )
                        (
                            terminal_status,
                            final_snapshot,
                        ) = await _await_marked_turn_terminal(
                            client=client,
                            session_id=session_id,
                            marker=marker,
                            baseline_item_ids=pre_dispatch_item_ids,
                            event_count=event_count["value"],
                            terminal_status=normalized_snapshot,
                            timeout_seconds=marked_turn_timeout_seconds,
                            start_watchdog=start_watchdog,
                            allow_same_session_continuation=allow_same_session_continuation,
                        )
                    else:
                        terminal_status = normalized_snapshot
                elif normalized_snapshot in _NON_TERMINAL_STATUSES:
                    diagnostics = _marked_turn_timeout_diagnostics(
                        session_id=session_id,
                        snapshot=final_snapshot,
                        timeout_seconds=None,
                        event_count=event_count["value"],
                        turn_state=closed_turn_state,
                    )
                    raise OmnigentSessionStillRunningError(
                        _marked_turn_evidence_message(
                            "Omnigent stream ended while the provider session is still "
                            "running",
                            diagnostics,
                        ),
                        session_id=session_id,
                        snapshot=final_snapshot,
                        event_count=event_count["value"],
                        turn_state=closed_turn_state,
                    )
                if terminal_status is not None:
                    # The stream ended without emitting a terminal event but the
                    # final snapshot is terminal. Append an indexed terminal event
                    # derived from the snapshot so the durable event index records
                    # how the run ended; otherwise diagnostics/Workflow Chat would
                    # see a terminal session row with no terminal event (§7.2).
                    # An interactive session that finished still projects idle.
                    await _append_terminal_snapshot(
                        journal=journal,
                        request=request,
                        bridge_session_id=bridge_session_id,
                        session_id=session_id,
                        terminal_status=terminal_status,
                        snapshot=final_snapshot,
                        event_count=event_count,
                    )
                    await journal.flush(wait_for_storage=True)
            if terminal_status is None:
                raise OmnigentContractError(
                    "Omnigent stream ended before a terminal session outcome"
                )
            # The turn's receipt is recorded only after its evidence, so the
            # capture waits out a storage outage like the journal does.
            while True:
                try:
                    bundle = await _build_capture_bundle(
                        client=client,
                        artifact_gateway=artifact_gateway,
                        request=request,
                        session_id=session_id,
                        agent_id=target.agent_id,
                        initial_snapshot=initial_snapshot,
                        final_snapshot=final_snapshot,
                        first_message_request=first_message,
                        first_message_response=first_message_response,
                        first_message_posted=first_message_posted,
                        first_message_response_identifiers=(
                            first_message_response_identifiers
                        ),
                        journal=journal,
                        terminal_status=terminal_status,
                        diagnostics={
                            "failureClass": failure_class_for_terminal_status(
                                terminal_status
                            ),
                            "eventDiagnostics": event_diagnostics,
                        },
                        harvest_resources=True,
                        external_state=external_state,
                        capture_policy=capture_policy,
                    )
                    break
                except TemporalArtifactUnavailableError as exc:
                    delay = journal.storage_retry_delay(exc)
                    if delay is None:
                        raise
                await asyncio.sleep(delay)
            terminal_refs = build_omnigent_terminal_refs(
                bundle,
                terminal_status=terminal_status,
                final_snapshot=final_snapshot,
            )
            if run_store is not None and not defer_bridge_terminal:
                await run_store.mark_terminal(
                    request.idempotency_key,
                    status=terminal_status,
                    terminal_refs=terminal_refs,
                )
            # §17: an optional resource-harvest failure resolves to
            # completed-with-diagnostics unless policy requires full evidence,
            # in which case the missing required evidence escalates.
            harvest_failure_reason: OmnigentFailureReason | None = None
            if terminal_status == "completed" and bundle.resource_harvest_failure_class:
                harvest_failure_reason = (
                    OmnigentFailureReason.OPTIONAL_RESOURCE_HARVEST_FAILED
                )
            result = build_omnigent_result(
                request=request,
                terminal_status=terminal_status,
                session_id=session_id,
                agent_id=target.agent_id,
                final_snapshot=final_snapshot,
                event_count=event_count["value"],
                capture_bundle=bundle,
                failure_reason=harvest_failure_reason,
                require_full_evidence=harvest_failure_reason is not None,
                failure_summary=(
                    "Required Omnigent resource evidence was missing after "
                    "session completion"
                    if harvest_failure_reason is not None
                    else None
                ),
                provider_error_code=(
                    "omnigent_required_resource_evidence_missing"
                    if harvest_failure_reason is not None
                    else None
                ),
            )
            if defer_bridge_terminal:
                result_metadata = dict(result.metadata or {})
                result_metadata["deferredBridgeTerminal"] = {
                    "idempotencyKey": request.idempotency_key,
                    "status": terminal_status,
                    "terminalRefs": terminal_refs,
                }
                result = result.model_copy(update={"metadata": result_metadata})
            return result
    except asyncio.CancelledError:
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        if run_store is not None and activity_ownership.delivery_was_revoked():
            # Close this delivery's transports, retaining the durable bridge
            # identity and remote session for its Temporal retry. Explicit
            # workflow cancellation still owns stop/capture/delete below.
            raise
        if bridge_session_id and activity_ownership.journal_delivery_identity():
            await run_store.assert_journal_delivery(bridge_session_id)
        if client is not None and session_id:
            async with omnigent_httpx_client(transport_pool) as cleanup_httpx_client:
                cleanup_client = OmnigentHttpClient(
                    base_url=resolved_server_url(),
                    api_token=resolved_api_token(),
                    client=cleanup_httpx_client,
                    upstream_header_allowlist=resolved_proxy_forward_headers(),
                )
                await _cancel_omnigent_session(cleanup_client, session_id)
                cancelled_bundle = await _capture_cancelled_omnigent_session(
                    client=cleanup_client,
                    artifact_gateway=artifact_gateway,
                    request=request,
                    session_id=session_id,
                    agent_id=target_agent_id,
                    initial_snapshot=initial_snapshot,
                    first_message_request=first_message,
                    first_message_response=first_message_response,
                    first_message_posted=first_message_posted,
                    first_message_response_identifiers=first_message_response_identifiers,
                    journal=journal,
                    capture_policy=capture_policy,
                    external_state=external_state,
                    before_deletion=delete_after_harvest,
                )
                if delete_after_harvest:
                    await _delete_cancelled_omnigent_session(
                        client=cleanup_client,
                        artifact_gateway=artifact_gateway,
                        run_store=run_store,
                        request=request,
                        session_id=session_id,
                        bundle=cancelled_bundle,
                    )
        raise
    except OmnigentArtifactError as exc:
        # §17: required artifact-persistence failure -> system_error
        # (MoonMind artifact authority failed).
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        if client is not None and session_id:
            with suppress(Exception):
                await _cancel_omnigent_session(client, session_id)
        if run_store is not None:
            with suppress(Exception):
                await run_store.mark_terminal(
                    request.idempotency_key,
                    status="failed",
                )
        failure_class = classify_omnigent_failure(
            OmnigentFailureReason.REQUIRED_ARTIFACT_PERSISTENCE_FAILED
        )
        final_snapshot = {"status": "failed", "summary": str(exc)}
        try:
            bundle = await _build_capture_bundle(
                client=client,
                artifact_gateway=artifact_gateway,
                request=request,
                session_id=session_id,
                agent_id=target_agent_id,
                initial_snapshot=initial_snapshot,
                final_snapshot=final_snapshot,
                first_message_request=first_message,
                first_message_response=first_message_response,
                first_message_posted=first_message_posted,
                first_message_response_identifiers=first_message_response_identifiers,
                journal=journal,
                terminal_status="failed",
                diagnostics={
                    "error": str(exc),
                    "failureClass": failure_class,
                    "artifactAuthorityFailed": True,
                },
                harvest_resources=False,
                external_state=external_state,
                capture_policy=capture_policy,
            )
        except OmnigentArtifactError:
            # Artifact authority is unavailable even for evidence capture;
            # still surface the system_error terminal outcome.
            return AgentRunResult(
                summary=_compact_summary(
                    exc, fallback="Omnigent artifact persistence failed"
                ),
                failureClass=failure_class,
                providerErrorCode="omnigent_artifact_persistence_failed",
                metadata={
                    "normalizedStatus": "failed",
                    "providerName": "omnigent",
                    "artifactAuthorityFailed": True,
                },
            )
        return AgentRunResult(
            outputRefs=bundle.output_refs,
            summary=_compact_summary(
                exc, fallback="Omnigent artifact persistence failed"
            ),
            diagnosticsRef=bundle.diagnostics_ref,
            failureClass=failure_class,
            providerErrorCode="omnigent_artifact_persistence_failed",
            metadata={
                "normalizedStatus": "failed",
                "providerName": "omnigent",
                **bundle.metadata_refs,
            },
        )
    except TemporalArtifactUnavailableError as exc:
        if exc.dependency != "storage":
            raise
        # Artifact storage stayed unavailable past the journal's outage window.
        # Stop this attempt's turn and end its bridge row, which would
        # otherwise stay ``active``. A running turn is interrupted: the caller
        # keeps the workspace, so only the step restarts from it. A completed
        # turn stops without a retry, since a successor would bill it again.
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        if client is not None and session_id:
            with suppress(Exception):
                await _cancel_omnigent_session(client, session_id)
        if run_store is not None:
            with suppress(Exception):
                await run_store.mark_terminal(request.idempotency_key, status="failed")
        if terminal_status != "completed":
            raise
        return AgentRunResult(
            summary=(
                f"{exc}. The agent's turn completed, but its evidence could not "
                "be stored before the storage outage window closed."
            ),
            failureClass="integration_error",
            providerErrorCode="OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE",
            retryRecommendation="do_not_retry",
            metadata={
                "normalizedStatus": "failed",
                "providerName": "omnigent",
                "artifactStorageFailureCode": exc.code,
                "unfinishedPhase": "evidence",
            },
        )
    except OmnigentAuthorizationError as exc:
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        failure_class = exc.failure_class
        final_snapshot = {"status": "failed", "summary": str(exc)}
        diagnostics = {
            "error": str(exc),
            "failureClass": failure_class,
            "authorizationDenied": True,
        }
        try:
            bundle = await _build_capture_bundle(
                client=client,
                artifact_gateway=artifact_gateway,
                request=request,
                session_id=session_id,
                agent_id=target_agent_id,
                initial_snapshot=initial_snapshot,
                final_snapshot=final_snapshot,
                first_message_request=first_message,
                first_message_response=first_message_response,
                first_message_posted=first_message_posted,
                first_message_response_identifiers=first_message_response_identifiers,
                journal=journal,
                terminal_status="failed",
                diagnostics=diagnostics,
                harvest_resources=False,
                external_state=external_state,
                capture_policy=capture_policy,
            )
        except OmnigentArtifactError:
            return AgentRunResult(
                summary=_compact_summary(
                    exc, fallback="Omnigent bridge authorization denied"
                ),
                failureClass=failure_class,
                providerErrorCode="omnigent_authorization_denied",
                metadata={
                    "normalizedStatus": "failed",
                    "providerName": "omnigent",
                    "authorizationDenied": True,
                },
            )
        return AgentRunResult(
            outputRefs=bundle.output_refs,
            summary=_compact_summary(
                exc, fallback="Omnigent bridge authorization denied"
            ),
            diagnosticsRef=bundle.diagnostics_ref,
            failureClass=failure_class,
            providerErrorCode="omnigent_authorization_denied",
            metadata={
                "normalizedStatus": "failed",
                "providerName": "omnigent",
                "authorizationDenied": True,
                **bundle.metadata_refs,
            },
        )
    except (
        OmnigentContractError,
        OmnigentAdapterError,
        ValueError,
    ) as exc:
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        if isinstance(
            exc, OmnigentAdapterError
        ) and exc.failure_class == classify_omnigent_failure(
            OmnigentFailureReason.INVALID_SESSION_PAYLOAD
        ):
            # §17: invalid session-create payload -> user_error.
            failure_reason = OmnigentFailureReason.INVALID_SESSION_PAYLOAD
            provider_error_code = (
                exc.code
                if isinstance(exc, _REFUSED_LAUNCH_ERRORS)
                else "omnigent_invalid_session_payload"
            )
        else:
            # Contract/adapter integration faults surface as the §17
            # integration rows (upstream/host register/connect).
            failure_reason = OmnigentFailureReason.HOST_REGISTER_CONNECT
            provider_error_code = "omnigent_contract_error"
        failure_class = classify_omnigent_failure(failure_reason)
        final_snapshot = {"status": "failed", "summary": str(exc)}
        bundle = await _build_capture_bundle(
            client=client,
            artifact_gateway=artifact_gateway,
            request=request,
            session_id=session_id,
            agent_id=target_agent_id,
            initial_snapshot=initial_snapshot,
            final_snapshot=final_snapshot,
            first_message_request=first_message,
            first_message_response=first_message_response,
            first_message_posted=first_message_posted,
            first_message_response_identifiers=first_message_response_identifiers,
            journal=journal,
            terminal_status="failed",
            diagnostics={
                "error": str(exc),
                "failureClass": failure_class,
            },
            harvest_resources=bool(client and session_id),
            external_state=external_state,
            capture_policy=capture_policy,
        )
        return AgentRunResult(
            outputRefs=bundle.output_refs,
            summary=_compact_summary(exc, fallback="Omnigent contract error"),
            diagnosticsRef=bundle.diagnostics_ref,
            failureClass=failure_class,
            providerErrorCode=provider_error_code,
            # The same arguments are refused again, so a retry cannot help.
            retryRecommendation=(
                "do_not_retry" if isinstance(exc, _REFUSED_LAUNCH_ERRORS) else None
            ),
            metadata={
                "normalizedStatus": "failed",
                "providerName": "omnigent",
                **bundle.metadata_refs,
            },
        )
    except OmnigentTurnUnrecoverableError as exc:
        # The provider dropped the accepted marked turn, or the host running it
        # is gone. No live work exists to reattach to, so this attempt owns the
        # terminal evidence:
        # capture the decisive inactive snapshot, finalize the durable bridge
        # row, and return the typed failure as the terminal result that every
        # execution shape (realizer, coordinator, unprofiled) consumes through
        # its normal cleanup. The ambiguous parent keeps raising below so an
        # Activity retry can reattach to work that may still be live.
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        final_snapshot = dict(exc.snapshot or {"status": "idle"})
        # Persist the typed failure in the snapshot used for terminal refs so
        # a later Activity retry that restores the durable failure keeps its
        # recoverable code and retry recommendation instead of degrading to a
        # generic terminal failure.
        final_snapshot.setdefault("failureCode", exc.code)
        final_snapshot.setdefault("providerErrorCode", exc.code)
        final_snapshot.setdefault("summary", str(exc) or exc.fallback_summary)
        bundle = await _build_capture_bundle(
            client=client,
            artifact_gateway=artifact_gateway,
            request=request,
            session_id=session_id,
            agent_id=target_agent_id,
            initial_snapshot=initial_snapshot,
            final_snapshot=final_snapshot,
            first_message_request=first_message,
            first_message_response=first_message_response,
            first_message_posted=first_message_posted,
            first_message_response_identifiers=first_message_response_identifiers,
            journal=journal,
            terminal_status="failed",
            diagnostics={
                "error": str(exc),
                "failureClass": "integration_error",
                "providerErrorCode": exc.code,
                **exc.terminal_diagnostics(),
            },
            harvest_resources=False,
            external_state=external_state,
            capture_policy=capture_policy,
        )
        terminal_refs = build_omnigent_terminal_refs(
            bundle,
            terminal_status="failed",
            final_snapshot=final_snapshot,
        )
        result_metadata: dict[str, Any] = {
            "normalizedStatus": "failed",
            "providerName": "omnigent",
            "omnigentSessionId": session_id,
            **bundle.metadata_refs,
        }
        if defer_bridge_terminal:
            result_metadata["deferredBridgeTerminal"] = {
                "idempotencyKey": request.idempotency_key,
                "status": "failed",
                "terminalRefs": terminal_refs,
            }
        elif run_store is not None:
            await run_store.mark_terminal(
                request.idempotency_key,
                status="failed",
                terminal_refs=terminal_refs,
            )
        return AgentRunResult(
            outputRefs=bundle.output_refs,
            summary=_compact_summary(exc, fallback=exc.fallback_summary),
            diagnosticsRef=bundle.diagnostics_ref,
            failureClass="integration_error",
            providerErrorCode=exc.code,
            retryRecommendation=remediation_for(exc.code),
            metadata=result_metadata,
        )
    except _MarkedTurnStalledError as exc:
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        _safe_heartbeat(start_watchdog.heartbeat_fields())
        # Commit the recovery observation before interrupting provider work.
        # A retry restores the same semantic clock even if its heartbeat was lost.
        with suppress(Exception):
            recovery_event = build_omnigent_bridge_event(
                payload={"type": "session.status", "status": "running"},
                sequence=event_count["value"] + 1,
                request=request,
                omnigent_session_id=session_id,
                bridge_session_id=bridge_session_id,
            ).event
            recovery_event["metadata"]["reconciliation"].update(
                {
                    "source": "progress_stall_recovery",
                    "providerErrorCode": exc.code,
                    **start_watchdog.heartbeat_fields(),
                }
            )
            journal.append(recovery_event)
            await journal.flush()
        # Keep the original stall diagnostic in the existing artifact owner;
        # failed reporting cannot erase the journal or authorize terminalization.
        with suppress(Exception):
            diagnostic_ref = await artifact_gateway.write_text(
                request=request,
                name="runtime.omnigent.progress-stall.json",
                payload=json.dumps(
                    {
                        "providerErrorCode": exc.code,
                        "error": str(exc),
                        **start_watchdog.heartbeat_fields(),
                    }
                ),
                link_type="runtime.omnigent.diagnostics",
                content_type="application/json",
            )
            _safe_heartbeat({"turnRecoveryDiagnosticsRef": diagnostic_ref})
        raise
    except OmnigentSessionStillRunningError:
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        raise
    except (OmnigentClientError, httpx.HTTPError) as exc:
        # §17 transport rows: upstream unreachable / host register-connect /
        # auth failure map to integration_error, while 4xx client-input
        # failures (invalid session payload) map to user_error. The client
        # already classified this via the shared §17 classifier and preserves
        # redacted host/server diagnostics through OmnigentClientError.
        await cancel_and_wait(heartbeat_task)
        await cancel_and_wait(stream_task)
        status_code = exc.status_code if isinstance(exc, OmnigentClientError) else None
        transport_failure_class = classify_omnigent_failure(
            OmnigentFailureReason.HOST_REGISTER_CONNECT
        )
        failure_class = (
            exc.failure_class
            if isinstance(exc, OmnigentClientError)
            else transport_failure_class
        )
        final_snapshot = {"status": "failed", "summary": str(exc)}
        diagnostics = (
            exc.diagnostics()
            if isinstance(exc, OmnigentClientError)
            else {"error": str(exc), "failureClass": transport_failure_class}
        )
        # The attempt's owned transport has closed on async-with exit. Harvest
        # the accepted session's saved work over the injected pool or a fresh
        # owned transport, without dispatching another message or session.
        async with omnigent_httpx_client(transport_pool) as capture_httpx:
            capture_client = OmnigentHttpClient(
                base_url=resolved_server_url(),
                api_token=resolved_api_token(),
                client=capture_httpx,
                upstream_header_allowlist=resolved_proxy_forward_headers(),
            )
            bundle = await _build_capture_bundle(
                client=capture_client,
                artifact_gateway=artifact_gateway,
                request=request,
                session_id=session_id,
                agent_id=target_agent_id,
                initial_snapshot=initial_snapshot,
                final_snapshot=final_snapshot,
                first_message_request=first_message,
                first_message_response=first_message_response,
                first_message_posted=first_message_posted,
                first_message_response_identifiers=first_message_response_identifiers,
                journal=journal,
                terminal_status="failed",
                diagnostics=diagnostics,
                harvest_resources=bool(client and session_id),
                external_state=external_state,
                capture_policy=capture_policy,
            )
        # A status-less transport failure with no locally observed work is only
        # safe to retry fresh when reconciliation proves the server never
        # accepted the first message. An ambiguous POST timeout (server
        # accepted but the client timed out) leaves first_message_posted False
        # with empty event lists even though the session has begun work;
        # retrying that fresh would duplicate external actions and abandon
        # the authoritative workspace. Reconcile the remote first-message
        # marker before recommending a fresh step execution; fail safe to no
        # recommendation when reconciliation is unavailable or proves accept.
        retry_recommendation = None
        if (
            status_code is None
            and not isinstance(exc, OmnigentLaunchReconciliationError)
            and not first_message_posted
            and (journal is None or not journal.event_count)
        ):
            if first_message is None or not session_id:
                # POST never attempted (failure before message/session).
                retry_recommendation = "retry_step_execution"
            else:
                try:
                    reconcile_marker = _first_message_marker(request=request)
                    reconcile_digest = hashlib.sha256(
                        json.dumps(
                            first_message,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest()
                    # The attempt client is released after its async-with
                    # exit; reconcile over the pool (or a fresh short-lived
                    # client when no pool is injected).
                    async with omnigent_httpx_client(transport_pool) as reconcile_httpx:
                        reconcile_client = OmnigentHttpClient(
                            base_url=resolved_server_url(),
                            api_token=resolved_api_token(),
                            client=reconcile_httpx,
                            timeout_seconds=15.0,
                            upstream_header_allowlist=resolved_proxy_forward_headers(),
                        )
                        reconcile_snapshot = await reconcile_client.get_session(
                            session_id
                        )
                    if not _snapshot_contains_first_message_marker(
                        reconcile_snapshot,
                        digest=reconcile_digest,
                        marker=reconcile_marker,
                    ):
                        retry_recommendation = "retry_step_execution"
                except Exception:
                    # Ambiguous — preserve workspace authority, no fresh retry.
                    retry_recommendation = None
        return AgentRunResult(
            outputRefs=bundle.output_refs,
            summary=_compact_summary(exc, fallback="Omnigent integration error"),
            diagnosticsRef=bundle.diagnostics_ref,
            failureClass=failure_class,
            providerErrorCode=str(
                status_code or getattr(exc, "code", None) or "omnigent_http_error"
            ),
            retryRecommendation=retry_recommendation,
            metadata={
                "normalizedStatus": "failed",
                "providerName": "omnigent",
                **bundle.metadata_refs,
            },
        )
    finally:
        if journal is not None:
            await journal.close()


__all__ = [
    "OmnigentApprovalUnansweredError",
    "OmnigentContractError",
    "OmnigentSessionStillRunningError",
    "OmnigentSameSessionContinuationRequired",
    "OmnigentSessionHostLostError",
    "OmnigentTurnNotStartedError",
    "OmnigentTurnUnrecoverableError",
    "normalize_omnigent_observation",
    "run_omnigent_execution",
]
