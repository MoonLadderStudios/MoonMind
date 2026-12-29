"""Canonical Omnigent bridge session store and event index.

Source design: ``docs/Omnigent/OmnigentBridge.md`` §7.1/§7.2 and §17
(MM-1152, source issue MM-1140).

This module is the single durable store for Omnigent bridge sessions,
first-message idempotency, and the session event index. It supersedes the
``omnigent_external_runs`` mapping formerly owned by ``OmnigentRunStore``; there
is no parallel table, alias, or compatibility wrapper.

Session ``status`` is a terminal-safe coalescence of the normalized statuses
produced by :mod:`moonmind.omnigent.execute`: non-terminal normalized statuses
collapse into ``active`` while terminal statuses pass through, keeping
``timed_out`` distinct (``system_error``). The full, non-lossy normalized status
stream is preserved per event on ``omnigent_bridge_session_events``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import secrets
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from logging import getLogger
from typing import Any, NamedTuple
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import and_, delete, func, inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from api_service.db.models import (
    OmnigentBridgeSession,
    OmnigentBridgeSessionEvent,
    OmnigentJournalBatch,
)
from moonmind.omnigent import activity_ownership
from moonmind.omnigent.bridge_events import (
    TURN_TERMINAL_EVENT_TYPES,
    _first_artifact_ref,
    bounded_deduplication_key,
)
from moonmind.omnigent.bridge_security import BridgeSessionBinding, redact_raw_events
from moonmind.omnigent.control_plane.identities import (
    EGRESS_CLEANUP_AUTHORITY_KEY,
    EGRESS_CLEANUP_AUTHORITY_VERSION,
)
from moonmind.omnigent.control_plane.repositories import OmnigentControlPlaneStore
from moonmind.omnigent.session_deletion import CaptureReceipt
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.utils.logging import redact_sensitive_payload
from moonmind.workflows.adapters.omnigent_agent_adapter import (
    CLAUDE_DISALLOWED_TOOLS_DEFAULTS_KEY,
)
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    ArtifactTransactionOwnership,
)

# Traceability: MM-1152 created the canonical store; MM-1156 moved the
# first-message idempotency state machine onto it from the superseded mapping.
BRIDGE_STORE_TRACEABILITY_ISSUES = ("MM-1152", "MM-1156", "MM-1140")

logger = getLogger(__name__)
# ``<kind>.<count>`` names one accumulated journal prefix; ``<kind>.<start>.<count>``
# names a prefix of the chunk that begins at normalized event ``start``.
_ACTIVE_JOURNAL_NAME = re.compile(
    r"runtime\.omnigent\.(?:embedded\.)?sse\.(raw|normalized)[./]"
    r"(?:(\d+)\.)?(\d+)\.jsonl"
)


def _journal_artifact_id(ref: str | None) -> str | None:
    value = (ref or "").removeprefix("artifact:")
    return value if value.startswith("art_") else None


def _journal_prefix(
    artifact: Any,
) -> tuple[tuple[str, int | None, str], int] | None:
    """Return a live journal's (kind, chunk, correlation) family and length.

    Versions within one family are successive prefixes of the same journal
    chunk, so a longer version supersedes a shorter one.
    """
    metadata = artifact.metadata_json or {}
    match = _ACTIVE_JOURNAL_NAME.fullmatch(str(metadata.get("name", "")))
    correlation = str(metadata.get("correlation_id", ""))
    if match is None or not correlation:
        return None
    chunk = int(match[2]) if match[2] is not None else None
    return (match[1], chunk, correlation), int(match[3])


def _journal_artifact_service(session: AsyncSession) -> Any:
    from moonmind.workflows.temporal.artifacts import (
        TemporalArtifactRepository,
        TemporalArtifactService,
    )

    return TemporalArtifactService(
        TemporalArtifactRepository(session),
        transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
    )


# Pin worker-derived workflow launch defaults before any provider side effect.
# Missing metadata is ambiguous across older workers: reconcile any provider
# effect before selecting defaults for an attempt without a saved decision.
# Nobody answers prompts in a workflow step, so every harness pins a no-prompt
# permission mode rather than inheriting a CLI default an upgrade can change.
# The permission default yields to an authored permission choice. The tool deny
# does not: a workflow step ends with its turn, so nothing owns a deferred
# ``ScheduleWakeup`` continuation (the direct Claude strategy denies it too).
WORKFLOW_LAUNCH_DEFAULTS_KEY = "workflowLaunchDefaults"
WORKFLOW_LAUNCH_DEFAULTS = {
    "claude-native": ["--permission-mode", "bypassPermissions"],
    CLAUDE_DISALLOWED_TOOLS_DEFAULTS_KEY: ["ScheduleWakeup"],
    "codex-native": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
}


FIRST_MESSAGE_NOT_PREPARED = "not_prepared"
FIRST_MESSAGE_PREPARED = "prepared"
FIRST_MESSAGE_POSTING = "posting"
FIRST_MESSAGE_POSTED = "posted"
FIRST_MESSAGE_TERMINAL = "terminal"
FIRST_MESSAGE_ITEM_FRONTIER_KEY = "first_message_pre_dispatch_item_ids"

# MM-1155 (source: MM-1140): durable bridge event journal carried on the
# canonical bridge session row metadata. ``session.created`` (OmnigentBridge.md
# §8.2 step 6, §10.3) is recorded here before the bridge attempts any
# first-message prepare/post.
BRIDGE_EVENT_JOURNAL_KEY = "bridge_event_journal"
# Completed live journal chunks, oldest first, as ``{"raw", "normalized"}`` ref
# pairs. Recovery reads these, the current pair, then the unsealed batches.
SEALED_JOURNAL_CHUNKS_KEY = "sealedJournalChunks"
# The run's chosen journal period in days; absent means the standard one.
JOURNAL_RETENTION_KEY = "journalRetentionDays"
JOURNAL_TAIL_KEY = "journalTailStart"
JOURNAL_DELIVERY_KEY = "journalDelivery"
SESSION_CREATED_EVENT_TYPE = "session.created"
CAPTURE_RECEIPT_KEY = "capture_receipt"
PROVIDER_SESSION_DELETED_KEY = "provider_session_deleted_at"
EMBEDDED_LAUNCH_KEY = "embedded_runner_launch"
EMBEDDED_LIFECYCLE_KEY = "embedded_runner_lifecycle"
EMBEDDED_LIFECYCLE_VERSION = 1
EMBEDDED_RUNNER_STATES = frozenset(
    {
        "launch_reserved",
        "launch_sent",
        "launch_acknowledged",
        "runner_identity_bound",
        "runner_tunnel_waiting",
        "runner_tunnel_ready",
        "first_message_prepared",
        "first_message_posting",
        "first_message_posted",
        "running",
        "draining",
        "stopped",
        "failed",
        "stale",
    }
)

# The lifecycle journal is authority, not an observational log.  Keep the
# transition relation explicit so retries may repeat the current state, while
# stale activities, cross-generation callbacks, and impossible state jumps
# fail before mutating durable evidence.
EMBEDDED_RUNNER_TRANSITIONS: dict[str | None, frozenset[str]] = {
    # ``runner_identity_bound`` is also a valid reconstruction entrypoint for
    # rows created from authenticated upstream evidence during recovery.
    None: frozenset({"launch_reserved", "runner_identity_bound", "failed"}),
    "launch_reserved": frozenset({"launch_sent", "failed", "stale"}),
    "launch_sent": frozenset({"launch_acknowledged", "failed", "stale"}),
    "launch_acknowledged": frozenset({"runner_identity_bound", "failed", "stale"}),
    "runner_identity_bound": frozenset(
        {"runner_tunnel_waiting", "runner_tunnel_ready", "failed", "stale"}
    ),
    "runner_tunnel_waiting": frozenset(
        {"runner_tunnel_ready", "first_message_prepared", "draining", "failed", "stale"}
    ),
    "runner_tunnel_ready": frozenset(
        {
            "runner_tunnel_waiting",
            "first_message_prepared",
            "draining",
            "failed",
            "stale",
        }
    ),
    "first_message_prepared": frozenset(
        {
            "first_message_posting",
            "runner_tunnel_waiting",
            "draining",
            "failed",
            "stale",
        }
    ),
    "first_message_posting": frozenset(
        {"first_message_posted", "runner_tunnel_waiting", "draining", "failed", "stale"}
    ),
    "first_message_posted": frozenset(
        {"running", "runner_tunnel_waiting", "draining", "stopped", "failed", "stale"}
    ),
    "running": frozenset(
        {
            "runner_tunnel_waiting",
            "runner_tunnel_ready",
            "draining",
            "stopped",
            "failed",
            "stale",
        }
    ),
    "draining": frozenset({"stopped", "failed", "stale"}),
    "stale": frozenset({"draining", "stopped", "failed", "launch_reserved"}),
    "failed": frozenset({"launch_reserved"}),
    "stopped": frozenset(),
}

BRIDGE_PROVIDER = "omnigent"
BRIDGE_COMPATIBILITY_PROFILE = "omnigent.server.v1"

# MoonLadderStudios/MoonMind#3633: opaque, unguessable browser-safe Workflow
# Chat binding handle (OmnigentBridge.md §7.1/§8.2 step 7). It is an
# authorization *lookup key*, never a bearer capability, and is kept distinct
# from the bridge session id, idempotency key, workflow/run/agent-run ids, and
# the provider session id.
CHAT_BINDING_ID_PREFIX = "chatb_"

# Providers whose bridge sessions can back a native Workflow Chat surface. A row
# bound to any other provider resolves to an explicit ``unsupported_runtime``
# unavailable reason rather than falling through to an arbitrary session.
SUPPORTED_CHAT_BINDING_PROVIDERS = frozenset({BRIDGE_PROVIDER})

# Compatibility profiles whose bridge sessions the Omnigent facade can actually
# serve. ``provider`` alone is insufficient: cross-runtime compatibility paths
# (for example the direct-Codex migration path) reuse the shared
# ``provider="omnigent"`` row yet carry a distinct compatibility profile the
# native chat surface cannot serve. Those rows resolve to ``unsupported_runtime``
# instead of advertising an Omnigent-native binding (MoonLadderStudios/MoonMind#3633).
SUPPORTED_CHAT_BINDING_PROFILES = frozenset({BRIDGE_COMPATIBILITY_PROFILE})

# Browser-safe Workflow Chat binding states (OmnigentBridge.md §15,
# docs/UI/WorkflowChatPanel.md §5).
CHAT_BINDING_STATE_STARTING = "starting"
CHAT_BINDING_STATE_AVAILABLE = "available"
CHAT_BINDING_STATE_ENDED = "ended"
CHAT_BINDING_STATE_UNAVAILABLE = "unavailable"


def _generate_chat_binding_id() -> str:
    """Return a fresh opaque, unguessable chat-binding id."""

    return f"{CHAT_BINDING_ID_PREFIX}{secrets.token_urlsafe(24)}"


def _is_terminal_bridge_status(status: str | None) -> bool:
    return str(status or "").strip().lower() in _TERMINAL_STATUSES


def _is_provider_bound(row: OmnigentBridgeSession) -> bool:
    return bool(str(getattr(row, "omnigent_session_id", None) or "").strip())


def _is_provider_session_deleted(row: OmnigentBridgeSession) -> bool:
    metadata = getattr(row, "metadata_", None)
    if not isinstance(metadata, dict):
        return False
    return bool(metadata.get(PROVIDER_SESSION_DELETED_KEY))


def _chat_binding_compatibility_profile(row: OmnigentBridgeSession) -> str:
    """Return the row's effective compatibility profile.

    The persisted ``compatibility_profile`` column is coalesced to the Omnigent
    server profile for every row, so a cross-runtime compatibility session
    records its real profile in metadata instead. Prefer that metadata value and
    fall back to the column so the discriminator reflects what the session can
    actually serve.
    """

    metadata = getattr(row, "metadata_", None)
    if isinstance(metadata, dict):
        profile = str(metadata.get("compatibilityProfile") or "").strip()
        if profile:
            return profile
    return str(getattr(row, "compatibility_profile", "") or "").strip()


def _serves_native_chat(row: OmnigentBridgeSession) -> bool:
    """Return whether the Omnigent chat facade can serve this bridge session.

    A native chat binding requires both a supported provider and a supported
    compatibility profile; a compatibility/migration session that reuses the
    Omnigent provider row is rejected so it resolves to ``unsupported_runtime``
    rather than advertising a binding the facade cannot serve
    (MoonLadderStudios/MoonMind#3633).
    """

    return (
        row.provider in SUPPORTED_CHAT_BINDING_PROVIDERS
        and _chat_binding_compatibility_profile(row) in SUPPORTED_CHAT_BINDING_PROFILES
    )


def _chat_binding_capabilities(row: OmnigentBridgeSession) -> dict[str, bool]:
    """Project the stored effective capabilities as a browser-safe bool map."""

    metadata = getattr(row, "metadata_", None)
    if not isinstance(metadata, dict):
        return {}
    raw = metadata.get("interventionCapabilities")
    if not isinstance(raw, dict):
        raw = metadata.get("capabilities")
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): value
        for key, value in raw.items()
        if isinstance(key, str) and isinstance(value, bool)
    }


def _provider_leases_digest(leases: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(leases, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _chat_binding_logical_step_id(row: OmnigentBridgeSession) -> str | None:
    metadata = getattr(row, "metadata_", None)
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("logicalStepId")
    text = str(value or "").strip()
    return text or None


# Bridge lifecycle states owned by the bridge before the provider reports a
# normalized status (§7.1). ``active`` is the coalesced non-terminal value.
STATUS_DECLARED = "declared"
STATUS_CREATING = "creating"
STATUS_ACTIVE = "active"

_LIFECYCLE_STATUSES = frozenset({STATUS_DECLARED, STATUS_CREATING, STATUS_ACTIVE})

# Terminal normalized statuses pass straight through to the session status.
_TERMINAL_STATUSES = frozenset({"completed", "failed", "canceled", "timed_out"})

# Non-terminal normalized statuses produced by execute.py; all coalesce to
# ``active`` (§7.1).
_NON_TERMINAL_NORMALIZED_STATUSES = frozenset(
    {
        "created",
        "launching",
        "provisioning",
        "running",
        "waiting",
        "idle",
        "awaiting_approval",
        "intervention_requested",
    }
)

# Provider-native aliases normalized before coalescence, matching execute.py.
_STATUS_ALIASES = {"cancelled": "canceled", "timeout": "timed_out"}


class OmnigentIdempotencyError(RuntimeError):
    """Base error for invalid durable retry state."""


class OmnigentDigestMismatchError(OmnigentIdempotencyError):
    """Raised when an idempotency key is reused for different first-message text."""


def _advance_embedded_lifecycle(
    row: OmnigentBridgeSession,
    state: str,
    *,
    code: str,
    runner_id: str | None = None,
) -> None:
    """Append secret-free, versioned evidence for one runner transition."""

    if state not in EMBEDDED_RUNNER_STATES:
        raise ValueError(f"unknown embedded runner lifecycle state: {state}")
    now = datetime.now(tz=UTC).isoformat()
    metadata = dict(row.metadata_ or {})
    lifecycle = dict(metadata.get(EMBEDDED_LIFECYCLE_KEY) or {})
    previous_state = lifecycle.get("state")
    if previous_state != state and state not in EMBEDDED_RUNNER_TRANSITIONS.get(
        previous_state, frozenset()
    ):
        raise OmnigentIdempotencyError(
            f"invalid embedded runner lifecycle transition: {previous_state or 'none'} -> {state}"
        )
    attempt = int(lifecycle.get("attempt") or 0)
    if state == "launch_reserved" and lifecycle.get("state") != "launch_reserved":
        attempt += 1
    identity = {
        "hostId": row.omnigent_host_id,
        "runnerId": runner_id or row.omnigent_runner_id,
        "sessionId": row.omnigent_session_id,
        "providerProfileId": row.provider_profile_id,
        "providerLeaseId": row.provider_lease_id,
        "hostBindingRef": row.host_binding_ref,
        "hostLeaseRef": row.host_lease_ref,
        "credentialGeneration": row.credential_generation,
    }
    transition = {
        "state": state,
        "at": now,
        "attempt": attempt,
        "code": code,
        **identity,
    }
    timeline = list(lifecycle.get("timeline") or [])
    if not timeline or any(
        timeline[-1].get(k) != transition.get(k) for k in ("state", "code")
    ):
        timeline.append(transition)
    lifecycle.update(
        {
            "version": EMBEDDED_LIFECYCLE_VERSION,
            "state": state,
            "updatedAt": now,
            "attempt": attempt,
            "reconciliationCode": code,
            "timeline": timeline[-64:],
            **identity,
        }
    )
    metadata[EMBEDDED_LIFECYCLE_KEY] = lifecycle
    row.metadata_ = metadata


class BridgeProjectionAmbiguousError(RuntimeError):
    """Raised when an explicitly scoped projection resolves to multiple sessions."""


class BridgeChatBindingAmbiguousError(RuntimeError):
    """Raised when a Workflow has multiple active chat-capable sessions.

    MoonLadderStudios/MoonMind#3633: an active Workflow must resolve the *exact*
    active chat-capable session. Two or more concurrent active bindings are
    rejected rather than silently selecting the newest arbitrary provider
    session (OmnigentBridge.md §15/§17).
    """


class ChatBindingResolution(NamedTuple):
    """Trusted, browser-safe resolution of one Workflow Chat binding.

    MoonLadderStudios/MoonMind#3633. Carries only server-owned, browser-safe
    values; the provider session id, bridge session id, endpoint, host, runner,
    credential, profile, policy, and workspace identities stay server-side.
    """

    state: str
    read_only: bool
    chat_binding_id: str | None
    workflow_id: str
    run_id: str | None
    step_execution_id: str | None
    logical_step_id: str | None
    capabilities: dict[str, bool]
    unavailable_reason: str | None


_JOURNAL_WINDOW_MAX_CHARS = 4 * 1024 * 1024


class JournalBatch(NamedTuple):
    start: int
    raw: str
    normalized: str

    @property
    def count(self) -> int:
        return self.normalized.count("\n")


def _assert_journal_delivery(row: OmnigentBridgeSession) -> None:
    owner = activity_ownership.journal_delivery_identity()
    if owner is not None:
        recorded = (row.metadata_ or {}).get(JOURNAL_DELIVERY_KEY)
        if recorded is not None and recorded != owner:
            activity_ownership.revoke_journal_delivery()


async def _journal_batches(
    session: AsyncSession, session_id: str, *, start: int = 0, end: int | None = None
) -> list[JournalBatch]:
    table = OmnigentJournalBatch
    query = (
        select(table.start_offset, table.raw_jsonl, table.normalized_jsonl)
        .where(table.bridge_session_id == session_id, table.start_offset >= start)
        .order_by(table.start_offset)
    )
    if end is not None:
        query = query.where(table.start_offset < end)
    return [JournalBatch(*values) for values in await session.execute(query)]


async def _journal_windows(
    session: AsyncSession, session_id: str
) -> list[tuple[int, int | None]]:
    """Split the unsealed tail into reads that a worker can hold.

    A storage outage leaves every event received during it in the tail.
    """
    table = OmnigentJournalBatch
    starts: list[int] = []
    size = 0
    for start, length in await session.execute(
        select(
            table.start_offset,
            func.length(table.raw_jsonl) + func.length(table.normalized_jsonl),
        )
        .where(table.bridge_session_id == session_id)
        .order_by(table.start_offset)
    ):
        if not starts or size + length > _JOURNAL_WINDOW_MAX_CHARS:
            starts.append(start)
            size = 0
        size += length
    return list(zip(starts, [*starts[1:], None], strict=True))


async def _seal_batches(
    session: AsyncSession,
    row: OmnigentBridgeSession,
    batches: Sequence[JournalBatch],
    normalized_ref: str,
) -> None:
    """Switch only covered locators and retire their staging bytes atomically."""
    if not batches:
        raise OmnigentIdempotencyError("Missing Omnigent journal tail")
    end = batches[0].start
    for batch in batches:
        if batch.start != end or not batch.count:
            raise OmnigentIdempotencyError("Discontinuous Omnigent journal tail")
        end += batch.count
    session_id = row.bridge_session_id
    tail_start = (row.metadata_ or {}).get(JOURNAL_TAIL_KEY)
    staged = await _journal_batches(session, session_id, end=end)
    if tail_start != batches[0].start or staged != list(batches):
        raise OmnigentIdempotencyError("Journal changed during chunk publication")
    # Stream cursors can differ from index sequences due to lifecycle events.
    # Deduplication keys identify exactly the provider rows in this chunk.
    event = OmnigentBridgeSessionEvent
    keys = [
        _event_deduplication_key(json.loads(line))
        for batch in batches
        for line in batch.normalized.splitlines()
    ]
    for offset in range(0, len(keys), 512):
        await session.execute(
            update(event)
            .where(
                event.bridge_session_id == session_id,
                event.artifact_ref.is_(None),
                event.direction != "moonmind_system",
                event.deduplication_key.in_(keys[offset : offset + 512]),
            )
            .values(artifact_ref=normalized_ref)
        )
    table = OmnigentJournalBatch
    await session.execute(
        delete(table).where(
            table.bridge_session_id == session_id, table.start_offset < end
        )
    )
    metadata = dict(row.metadata_)
    metadata.pop(JOURNAL_TAIL_KEY)
    next_start = await session.scalar(
        select(func.min(table.start_offset)).where(
            table.bridge_session_id == session_id
        )
    )
    if next_start is not None:
        if next_start != end:
            raise OmnigentIdempotencyError("Discontinuous Omnigent journal tail")
        metadata[JOURNAL_TAIL_KEY] = next_start
    row.metadata_ = metadata


class BridgeEventPage(NamedTuple):
    """One bounded read of the durable event journal."""

    rows: list[OmnigentBridgeSessionEvent]
    has_more: bool
    latest_sequence: int
    earliest_sequence: int | None
    # The session's status, read with the bounds; None for an unknown session.
    # A stream polls this instead of loading the whole session row.
    session_status: str | None


async def _journal_position(
    session: AsyncSession, bridge_session_id: str
) -> tuple[int | None, int, str | None]:
    """Return the earliest and latest event sequences and the session status.

    One statement, so the status and the bounds describe the same moment.
    """

    event = OmnigentBridgeSessionEvent
    status = (
        select(OmnigentBridgeSession.status)
        .where(OmnigentBridgeSession.bridge_session_id == bridge_session_id)
        .scalar_subquery()
    )
    position = await session.execute(
        select(func.min(event.sequence), func.max(event.sequence), status).where(
            event.bridge_session_id == bridge_session_id
        )
    )
    earliest, latest, session_status = position.one()
    return (
        (int(earliest) if earliest is not None else None),
        int(latest or 0),
        session_status,
    )


class BridgeEventKind(NamedTuple):
    """An indexed event's position, type, status and chat routing."""

    sequence: int
    event_type: str
    normalized_status: str | None
    # The recorded native frame's conversation; another one is a sub-agent's.
    conversation_id: str | None
    # False only for rows the projection hides from the chat transcript.
    chat_visible: bool


def coalesce_bridge_status(value: str) -> str:
    """Coalesce a normalized/lifecycle status into a bridge session status.

    Non-terminal normalized statuses collapse to ``active``; terminal statuses
    pass through unchanged; bridge lifecycle states pass through. ``timed_out``
    is kept distinct from ``failed`` (§7.1/§17). Unknown values fail fast rather
    than silently degrading (repository Compatibility Policy).
    """

    raw = str(value).strip().lower()
    raw = _STATUS_ALIASES.get(raw, raw)
    if raw in _TERMINAL_STATUSES:
        return raw
    if raw in _LIFECYCLE_STATUSES:
        return raw
    if raw in _NON_TERMINAL_NORMALIZED_STATUSES:
        return STATUS_ACTIVE
    raise ValueError(f"Unsupported normalized status for bridge coalescence: {value!r}")


def bridge_failure_class(status: str) -> str | None:
    """Map a terminal bridge status to a MoonMind failure class (§17).

    Mirrors ``moonmind.omnigent.execute._failure_class_for`` so ``timed_out`` and
    ``canceled`` remain ``system_error`` and are never collapsed into ``failed``.
    """

    raw = _STATUS_ALIASES.get(str(status).strip().lower(), str(status).strip().lower())
    if raw == "completed":
        return None
    if raw == "failed":
        return "execution_error"
    if raw in {"canceled", "timed_out"}:
        return "system_error"
    return "integration_error"


class OmnigentBridgeSessionStore:
    """Persistence boundary for canonical Omnigent bridge session rows."""

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory
        self._control_plane_store = OmnigentControlPlaneStore(session_factory)

    async def claim_canonical_turn_command(
        self,
        *,
        row: Any,
        command_type: str,
        turn_source: Any,
        idempotency_key: str,
        payload_digest: str,
        actor_principal: str | None = None,
    ) -> Any:
        """Claim the shared #3701 session/turn/command authority.

        The bridge store supplies only persistence composition.  Turn semantics
        remain in the transport-neutral control-plane application service.
        ``turn_source`` names the closed #3707 vocabulary entry the caller is
        submitting under; it changes authorization and evidence, never the
        command, idempotency, fencing, or terminality model.
        """

        from moonmind.omnigent.control_plane.turn_commands import (
            CanonicalSessionBootstrap,
            CanonicalTurnCommandService,
        )

        launch = dict(row.effective_launch_snapshot_json or {})

        return await CanonicalTurnCommandService(self._control_plane_store).claim(
            workflow_id=str(row.moonmind_workflow_id),
            provider_session_ref=str(row.omnigent_session_id or ""),
            chat_binding_id=str(row.chat_binding_id or "") or None,
            command_type=command_type,
            turn_source=turn_source,
            idempotency_key=idempotency_key,
            payload_digest=payload_digest,
            step_execution_id=str(row.step_execution_id or "") or None,
            actor_principal=actor_principal,
            bootstrap=CanonicalSessionBootstrap(
                provider=str(row.provider),
                step_execution_id=str(row.step_execution_id or row.bridge_session_id),
                agent_run_id=str(row.moonmind_agent_run_id),
                source_idempotency_key=str(row.idempotency_key),
                execution_plan_ref=str(
                    (row.metadata_ or {}).get("executionPlanRef")
                    or launch.get("executionPlanRef")
                    or ""
                )
                or None,
                owner_principal=actor_principal,
            ),
        )

    async def settle_canonical_turn_command(
        self,
        *,
        workflow_id: str,
        idempotency_key: str,
        outcome: Any,
        provider_receipt_id: str | None = None,
        result_ref: str | None = None,
    ) -> Any:
        from moonmind.omnigent.control_plane.turn_commands import (
            CanonicalTurnCommandService,
        )

        return await CanonicalTurnCommandService(self._control_plane_store).settle(
            workflow_id=workflow_id,
            idempotency_key=idempotency_key,
            outcome=outcome,
            provider_receipt_id=provider_receipt_id,
            result_ref=result_ref,
        )

    async def list_embedded_host_readiness(self) -> list[dict[str, Any]]:
        """Return bounded, non-secret readiness for active embedded host leases.

        The list is payload-capped at 250 rows: drain reporting must use
        :meth:`count_active_embedded_host_leases` for the uncapped total,
        never ``len()`` of this list.
        """
        from api_service.db.models import OmnigentOAuthHostLeaseRecord

        now = datetime.now(tz=UTC)
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentOAuthHostLeaseRecord)
                .where(
                    OmnigentOAuthHostLeaseRecord.status.in_(
                        {"starting", "ready", "assigned", "draining"}
                    ),
                    OmnigentOAuthHostLeaseRecord.expires_at > now,
                    OmnigentOAuthHostLeaseRecord.omnigent_host_id.is_not(None),
                )
                .order_by(OmnigentOAuthHostLeaseRecord.acquired_at)
                .limit(250)
            )
            return [
                {
                    "id": row.omnigent_host_id,
                    "status": row.host_readiness or row.status,
                    "ready": (
                        row.disconnected_at is None
                        and (row.host_readiness or row.status) in {"ready", "assigned"}
                    ),
                    "capabilities": dict(row.host_capabilities_json or {}),
                    "disconnected": row.disconnected_at is not None,
                }
                for row in result.scalars().all()
            ]

    async def count_active_embedded_host_leases(self) -> int:
        """Return the uncapped total of active embedded host leases.

        MoonLadderStudios/MoonMind#3955: the bounded readiness list above is
        capped for payload safety, so drain reporting derives its blocker
        count from this aggregate instead of ``len(leases)``.
        """
        from api_service.db.models import OmnigentOAuthHostLeaseRecord

        now = datetime.now(tz=UTC)
        async with self._session_factory() as session:
            result = await session.execute(
                select(func.count())
                .select_from(OmnigentOAuthHostLeaseRecord)
                .where(
                    OmnigentOAuthHostLeaseRecord.status.in_(
                        {"starting", "ready", "assigned", "draining"}
                    ),
                    OmnigentOAuthHostLeaseRecord.expires_at > now,
                    OmnigentOAuthHostLeaseRecord.omnigent_host_id.is_not(None),
                )
            )
            return int(result.scalar_one())

    async def record_embedded_host_lifecycle(
        self,
        *,
        host_id: str,
        credential_generation: int,
        credential_profile_id: str = "bootstrap-local",
        capabilities: dict[str, Any] | None = None,
        readiness: str | None = None,
        disconnected: bool = False,
    ) -> None:
        """Persist embedded connection state on its exact profile host lease.

        A host must already have been selected by the profile/lease coordinator;
        the embedded protocol is not allowed to create or claim a lease.
        """
        from api_service.db.models import (
            ManagedAgentProviderProfile,
            OmnigentOAuthHostBindingRecord,
            OmnigentOAuthHostLeaseRecord,
        )

        now = datetime.now(tz=UTC)
        async with self._session_factory() as session:
            matched = (
                await session.execute(
                    select(
                        OmnigentOAuthHostLeaseRecord,
                        OmnigentOAuthHostBindingRecord,
                        ManagedAgentProviderProfile,
                    )
                    .join(
                        OmnigentOAuthHostBindingRecord,
                        OmnigentOAuthHostBindingRecord.binding_ref
                        == OmnigentOAuthHostLeaseRecord.binding_ref,
                    )
                    .join(
                        ManagedAgentProviderProfile,
                        ManagedAgentProviderProfile.profile_id
                        == OmnigentOAuthHostLeaseRecord.provider_profile_id,
                    )
                    .where(
                        OmnigentOAuthHostLeaseRecord.omnigent_host_id == host_id,
                        OmnigentOAuthHostLeaseRecord.status.in_(
                            {"starting", "ready", "assigned", "draining"}
                        ),
                        OmnigentOAuthHostLeaseRecord.expires_at > now,
                    )
                )
            ).one_or_none()
            if matched is None:
                raise OmnigentIdempotencyError(
                    "embedded host is not bound to an active profile lease"
                )
            lease, binding, profile = matched
            try:
                lease.validate_binding_generation(binding=binding, profile=profile)
            except ValueError as exc:
                raise OmnigentIdempotencyError(
                    "embedded host credential generation is stale for its profile binding"
                ) from exc
            if lease.host_auth_profile_id not in (None, credential_profile_id):
                raise OmnigentIdempotencyError(
                    "embedded host authentication profile does not match its lease"
                )
            if lease.host_auth_generation not in (None, credential_generation):
                raise OmnigentIdempotencyError(
                    "embedded host authentication generation does not match its lease"
                )
            # The upstream-verified host credential is a separate authority from
            # the Provider Profile OAuth generation above. Bind it only after the
            # preassigned host identity and OAuth lease have both matched.
            lease.host_auth_profile_id = credential_profile_id
            lease.host_auth_generation = credential_generation
            lease.last_heartbeat_at = now
            lease.disconnected_at = now if disconnected else None
            if capabilities is not None:
                safe_capabilities = redact_sensitive_payload(dict(capabilities))
                if not isinstance(safe_capabilities, dict):
                    raise OmnigentIdempotencyError(
                        "invalid embedded host capabilities payload"
                    )
                lease.host_capabilities_json = safe_capabilities
            if readiness is not None:
                lease.host_readiness = readiness[:32]
            await session.commit()

    async def active_host_protocol_modes(
        self, *, exclude_idempotency_key: str | None = None
    ) -> dict[str, int]:
        """Return durable protocol-mode ownership for non-terminal sessions.

        A missing mode is deliberately reported as ``unknown``.  Deployments
        must not switch the host protocol while a legacy/ambiguous active row
        exists because doing so could route its controls to the wrong owner.
        """

        async with self._session_factory() as session:
            query = select(OmnigentBridgeSession.metadata_).where(
                OmnigentBridgeSession.status.not_in(_TERMINAL_STATUSES)
            )
            if exclude_idempotency_key:
                query = query.where(
                    OmnigentBridgeSession.idempotency_key != exclude_idempotency_key
                )
            result = await session.execute(query)
            modes: dict[str, int] = {}
            for metadata in result.scalars().all():
                mode = str((metadata or {}).get("hostProtocolMode") or "").strip()
                key = mode or "unknown"
                modes[key] = modes.get(key, 0) + 1
            return modes

    async def cleanup_required_host_lease_refs(self) -> set[str]:
        """Return active durable host leases whose terminal evidence needs cleanup.

        This is intentionally derived from the canonical bridge rows on every
        janitor pass, so an API restart cannot lose the handoff recorded by an
        authoritative runner-exit frame.
        """

        async with self._session_factory() as session:
            result = await session.execute(
                select(
                    OmnigentBridgeSession.host_lease_ref,
                    OmnigentBridgeSession.terminal_refs,
                ).where(
                    OmnigentBridgeSession.host_lease_ref.is_not(None),
                )
            )
            refs: set[str] = set()
            for host_lease_ref, terminal_refs in result.all():
                if host_lease_ref and (terminal_refs or {}).get("cleanupState") in {
                    "runner_exited",
                    "failed",
                }:
                    refs.add(str(host_lease_ref))
            return refs

    async def record_terminal_cleanup(
        self,
        *,
        host_lease_ref: str,
        completed: bool,
        code: str | None = None,
        summary: str | None = None,
        egress_evidence_ref: str | None = None,
        launch_evidence_ref: str | None = None,
        lease_released: bool | None = None,
    ) -> OmnigentBridgeSession | None:
        """Persist the authoritative host/Profile lease cleanup outcome.

        The janitor owns the cleanup side effect.  This method projects its
        result back onto the durable bridge contract without making the host
        lease or container name an access authority.
        """

        from moonmind.utils.logging import redact_sensitive_text

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.host_lease_ref == host_lease_ref)
                .order_by(OmnigentBridgeSession.updated_at.desc())
            )
            rows = list(result.scalars().all())
            if not rows:
                return None
            safe_summary = redact_sensitive_text(str(summary or ""))[:512]
            safe_code = str(code or "")[:96] or None
            for row in rows:
                refs = dict(row.terminal_refs or {})
                refs.update(
                    {
                        "cleanupState": "completed" if completed else "failed",
                        "leaseReleaseState": (
                            "released"
                            if lease_released is True
                            else "held" if lease_released is False else "unknown"
                        ),
                    }
                )
                if safe_code:
                    refs["cleanupFailureCode"] = safe_code
                else:
                    refs.pop("cleanupFailureCode", None)
                if egress_evidence_ref:
                    refs["egressEvidenceRef"] = str(egress_evidence_ref)
                if launch_evidence_ref:
                    refs["egressLaunchEvidenceRef"] = str(launch_evidence_ref)
                row.terminal_refs = refs
            # Cleanup is host-lease scoped, so every continuation row must
            # resolve the same terminal refs. Emit the lifecycle projection on
            # the newest bridge identity while persisting the refs on all rows.
            row = rows[0]
            idempotency_key = row.idempotency_key
            await session.commit()
            await session.refresh(row)
            detached = _detached(session, row)

        control_key = f"terminal-cleanup:{host_lease_ref}"
        common_metadata = {
            "actor": "moonmind_janitor",
            "controlType": "terminal_cleanup",
            "controlIdempotencyKey": control_key,
            "sourceMode": "embedded",
        }
        await self.record_lifecycle_event(
            idempotency_key,
            event_type="control",
            event_identity=f"embedded-control:{control_key}:requested",
            summary="Embedded terminal cleanup requested",
            metadata={**common_metadata, "controlOutcome": "requested"},
        )
        await self.record_lifecycle_event(
            idempotency_key,
            event_type="control",
            status="completed" if completed else "failed",
            event_identity=(
                f"embedded-control:{control_key}:"
                f"{'completed' if completed else 'failed'}"
            ),
            code=safe_code,
            summary=safe_summary
            or (
                "Embedded terminal cleanup completed"
                if completed
                else "Embedded terminal cleanup failed"
            ),
            failure_class=None if completed else "integration_error",
            metadata={
                **common_metadata,
                "controlOutcome": "completed" if completed else "failed",
                "cleanupCompleted": completed,
                "leaseReleased": lease_released,
                "egressEvidenceRef": egress_evidence_ref,
                "egressLaunchEvidenceRef": launch_evidence_ref,
            },
        )
        return detached

    async def list_stale_open_generic_sessions(
        self, *, updated_before: datetime, after: str = "", limit: int = 100
    ) -> list[OmnigentBridgeSession]:
        """Return non-terminal generic-host rows with an exact owner run.

        Rows without the owner workflow and run cannot prove closure, so they
        are never candidates for owner-closure reconciliation. Rows come in ID
        order from just past ``after`` and wrap to the front, so a caller that
        resumes from its last row reaches every row.
        """

        async with self._session_factory() as session:
            rows = list(
                await session.scalars(
                    select(OmnigentBridgeSession)
                    .where(
                        OmnigentBridgeSession.status.not_in(_TERMINAL_STATUSES),
                        OmnigentBridgeSession.host_lease_ref.like(
                            "omnigent-host-lease:sha256:%"
                        ),
                        OmnigentBridgeSession.moonmind_run_id.is_not(None),
                        OmnigentBridgeSession.updated_at < updated_before,
                    )
                    .order_by(
                        OmnigentBridgeSession.bridge_session_id <= after,
                        OmnigentBridgeSession.bridge_session_id,
                    )
                    .limit(limit)
                )
            )
            return [_detached(session, row) for row in rows]

    async def reconcile_closed_owner(
        self,
        bridge_session_id: str,
        *,
        status: str,
        owner_closure: dict[str, Any],
    ) -> bool:
        """End a still-open row whose owner run is verified closed.

        Only the status changes, with ``ownerClosure`` added to the terminal
        refs. Journal refs, uncommitted chunk pairs and other terminal evidence
        are left for their existing owners, so artifact expiry follows the
        ordinary lifecycle. Returns ``False`` when the row is already terminal.
        """

        async with self._session_factory() as session:
            row = (
                await session.scalars(
                    select(OmnigentBridgeSession)
                    .where(OmnigentBridgeSession.bridge_session_id == bridge_session_id)
                    .with_for_update()
                    .limit(1)
                )
            ).first()
            if row is None or row.status in _TERMINAL_STATUSES:
                return False
            row.status = coalesce_bridge_status(status)
            row.terminal_refs = {
                **(row.terminal_refs or {}),
                "ownerClosure": dict(owner_closure),
            }
            await session.commit()
            return True

    async def embedded_reconciliation_host_lease_refs(
        self, *, abandoned_before: datetime
    ) -> dict[str, str]:
        """Return durable embedded generations that require ordered host cleanup.

        The janitor deliberately consumes bridge authority instead of socket
        registries: process-local channels disappear on restart.  Stopping the
        credential-consuming host before releasing its lease is the safe common
        repair for every generation that can no longer be proven recoverable.
        """
        from api_service.db.models import ManagedAgentProviderProfile

        async with self._session_factory() as session:
            result = await session.execute(
                select(
                    OmnigentBridgeSession.host_lease_ref,
                    OmnigentBridgeSession.metadata_,
                    OmnigentBridgeSession.credential_generation,
                    ManagedAgentProviderProfile.credential_generation,
                )
                .outerjoin(
                    ManagedAgentProviderProfile,
                    ManagedAgentProviderProfile.profile_id
                    == OmnigentBridgeSession.provider_profile_id,
                )
                .where(
                    OmnigentBridgeSession.omnigent_endpoint_ref == "embedded",
                    OmnigentBridgeSession.host_lease_ref.is_not(None),
                    OmnigentBridgeSession.status.not_in(_TERMINAL_STATUSES),
                )
            )
            required: dict[str, str] = {}
            for (
                lease_ref,
                metadata,
                bound_generation,
                current_generation,
            ) in result.all():
                lifecycle = dict((metadata or {}).get(EMBEDDED_LIFECYCLE_KEY) or {})
                state = str(lifecycle.get("state") or "")
                updated_raw = lifecycle.get("updatedAt")
                try:
                    updated_at = datetime.fromisoformat(str(updated_raw))
                except (TypeError, ValueError):
                    updated_at = None
                if (
                    current_generation is not None
                    and bound_generation != current_generation
                ):
                    required[str(lease_ref)] = "credential_generation_cleanup"
                elif (
                    state == "launch_acknowledged"
                    and updated_at
                    and updated_at <= abandoned_before
                ):
                    required[str(lease_ref)] = "acknowledgement_without_binding_cleanup"
                elif (
                    state in {"runner_identity_bound", "runner_tunnel_waiting"}
                    and updated_at
                    and updated_at <= abandoned_before
                ):
                    required[str(lease_ref)] = "binding_without_tunnel_cleanup"
                elif (
                    state == "launch_reserved"
                    and updated_at
                    and updated_at <= abandoned_before
                ):
                    required[str(lease_ref)] = "abandoned_launch_cleanup"
                elif state in {"stopped", "failed", "stale"}:
                    required[str(lease_ref)] = "stale_binding_cleanup"
            return required

    async def get_or_create(
        self,
        *,
        request: AgentExecutionRequest,
        endpoint_ref: str,
        agent_id: str | None,
        agent_name: str | None,
        target_metadata: dict[str, Any],
        workflow_id: str | None = None,
        agent_run_id: str | None = None,
    ) -> OmnigentBridgeSession:
        """Create or reuse a durable bridge row keyed by idempotency key.

        ``workflow_id`` / ``agent_run_id`` override the request-derived MoonMind
        identity when the caller already holds a verified binding (the Session
        API Facade validates ownership out-of-band and synthesizes an
        ``AgentExecutionRequest`` with no ``step_execution``). Without them the
        identity is derived from the request, preserving the managed-execution
        path behavior.
        """

        metadata = dict(target_metadata or {})
        metadata.pop(WORKFLOW_LAUNCH_DEFAULTS_KEY, None)
        metadata.pop(JOURNAL_DELIVERY_KEY, None)
        # Persist the request's logical step so the chat-binding projection can
        # label and validate the Chat context. The row only carries the physical
        # ``step_execution_id`` column; the logical id lives in metadata
        # (MoonLadderStudios/MoonMind#3633).
        logical_step_id = _logical_step_id(request)
        if logical_step_id and "logicalStepId" not in metadata:
            metadata["logicalStepId"] = logical_step_id
        resolved_workflow_id = (workflow_id or "").strip() or _workflow_id(request)
        resolved_agent_run_id = (agent_run_id or "").strip() or _agent_run_id(request)
        async with self._session_factory() as session:
            row = await self._get(session, request.idempotency_key)
            if row is None:
                row = OmnigentBridgeSession(
                    bridge_session_id=f"brs_{uuid4().hex}",
                    provider=BRIDGE_PROVIDER,
                    compatibility_profile=BRIDGE_COMPATIBILITY_PROFILE,
                    moonmind_workflow_id=resolved_workflow_id,
                    moonmind_run_id=_run_id(request),
                    moonmind_agent_run_id=resolved_agent_run_id,
                    step_execution_id=_step_execution_id(request),
                    idempotency_key=request.idempotency_key,
                    omnigent_endpoint_ref=endpoint_ref,
                    omnigent_agent_id=agent_id,
                    omnigent_agent_name=agent_name,
                    host_type=str(metadata.get("hostType") or "managed"),
                    workspace=_string_or_none(metadata.get("workspace")),
                    status=STATUS_DECLARED,
                    first_message_state=FIRST_MESSAGE_NOT_PREPARED,
                    terminal_refs={},
                    metadata_={
                        **metadata,
                        WORKFLOW_LAUNCH_DEFAULTS_KEY: copy.deepcopy(
                            WORKFLOW_LAUNCH_DEFAULTS
                        ),
                    },
                )
                session.add(row)
                await session.commit()
            else:
                changed = False
                if (
                    row.status in _TERMINAL_STATUSES
                    and row.first_message_posted_at is None
                ):
                    # A profile-bound Activity can fail during host preflight,
                    # before Omnigent receives the first message, and then be
                    # retried by Temporal with the same idempotency key.  The
                    # failed coordinator attempt still terminalizes its bridge
                    # row.  Treating that terminal marker as proof that the
                    # prompt was posted makes the retry create a fresh session
                    # and then skip its only message forever.
                    #
                    # No provider-side message exists in this state, so it is
                    # safe to reopen the same idempotent journal.  Preserve the
                    # failed generation's compact refs in metadata, then clear
                    # only generation-scoped routing/capture fields.  Existing
                    # lifecycle events remain immutable evidence and the next
                    # attempt appends its own attempt-qualified transitions.
                    reset_metadata = dict(row.metadata_ or {})
                    journal = list(reset_metadata.get(BRIDGE_EVENT_JOURNAL_KEY) or [])
                    terminal_event = next(
                        (
                            entry
                            for entry in reversed(journal)
                            if isinstance(entry, dict)
                            and entry.get("type") == "terminal"
                        ),
                        {},
                    )
                    terminal_metadata = (
                        terminal_event.get("metadata")
                        if isinstance(terminal_event, dict)
                        else None
                    )
                    terminal_refs = dict(row.terminal_refs or {})
                    cleanup_complete = bool(
                        (
                            isinstance(terminal_metadata, dict)
                            and terminal_metadata.get("cleanupCompleted") is True
                        )
                        or terminal_refs.get("cleanupState") == "completed"
                    )
                    cleanup_authority = reset_metadata.get(EGRESS_CLEANUP_AUTHORITY_KEY)
                    prior_attempts = list(
                        reset_metadata.get("unpostedAttemptHistory") or []
                    )
                    prior_attempt = {
                        "status": row.status,
                        "terminalRefs": dict(row.terminal_refs or {}),
                        "rawEventsRef": row.raw_events_ref,
                        "normalizedEventsRef": row.normalized_events_ref,
                        "initialSnapshotRef": row.initial_snapshot_ref,
                        "finalSnapshotRef": row.final_snapshot_ref,
                        "captureManifestRef": row.capture_manifest_ref,
                        "diagnosticsRef": row.diagnostics_ref,
                        "externalStateRef": row.external_state_ref,
                        "recordedAt": datetime.now(tz=UTC).isoformat(),
                    }
                    if cleanup_complete and isinstance(cleanup_authority, dict):
                        # The terminal lifecycle event or host-scoped janitor
                        # result is the objective handoff proving that the old
                        # endpoint no longer exists. Provider capacity can stay
                        # with the workflow across Activity retries; its release
                        # is independent of retiring a cleaned host identity.
                        # Preserve compact artifact/identity refs for history,
                        # then require fresh live authority.
                        prior_attempt["egressCleanupAuthority"] = {
                            key: cleanup_authority.get(key)
                            for key in (
                                "hostLeaseRef",
                                "effectiveLaunchRef",
                                "launchEvidenceRef",
                                "phase",
                            )
                        }
                        reset_metadata.pop(EGRESS_CLEANUP_AUTHORITY_KEY, None)
                    if cleanup_complete and "runtimeAuthority" in reset_metadata:
                        prior_attempt["runtimeAuthority"] = reset_metadata.pop("runtimeAuthority")
                        reset_metadata.pop("capabilityAuthority", None)
                        reset_metadata.pop("interventionCapabilities", None)
                    prior_attempts.append(prior_attempt)
                    reset_metadata["unpostedAttemptHistory"] = prior_attempts[-10:]
                    reset_metadata.pop("initialRetrieval", None)
                    reset_metadata.pop(SEALED_JOURNAL_CHUNKS_KEY, None)
                    row.metadata_ = reset_metadata
                    row.status = STATUS_DECLARED
                    row.first_message_state = FIRST_MESSAGE_NOT_PREPARED
                    row.first_message_digest = None
                    row.first_message_marker = None
                    row.first_message_post_attempted_at = None
                    row.first_message_pending_id = None
                    row.first_message_item_id = None
                    row.omnigent_session_id = None
                    row.omnigent_host_id = None
                    row.omnigent_runner_id = None
                    row.provider_profile_id = None
                    row.provider_lease_id = None
                    row.credential_generation = None
                    row.host_binding_ref = None
                    row.host_lease_ref = None
                    row.effective_launch_snapshot_json = None
                    row.raw_events_ref = None
                    row.normalized_events_ref = None
                    row.initial_snapshot_ref = None
                    row.final_snapshot_ref = None
                    row.capture_manifest_ref = None
                    row.diagnostics_ref = None
                    row.external_state_ref = None
                    row.terminal_refs = {}
                    changed = True
                if row.omnigent_agent_id is None and agent_id is not None:
                    row.omnigent_agent_id = agent_id
                    changed = True
                if row.omnigent_agent_name is None and agent_name is not None:
                    row.omnigent_agent_name = agent_name
                    changed = True
                merged_metadata = dict(row.metadata_ or {})
                missing_metadata = {
                    key: value
                    for key, value in metadata.items()
                    if key not in merged_metadata
                }
                if missing_metadata:
                    merged_metadata.update(missing_metadata)
                    row.metadata_ = merged_metadata
                    changed = True
                workspace = _string_or_none(metadata.get("workspace"))
                if row.workspace is None and workspace is not None:
                    row.workspace = workspace
                    changed = True
                if changed:
                    await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def freeze_workflow_launch_defaults(
        self, idempotency_key: str
    ) -> OmnigentBridgeSession:
        """Freeze defaults only after legacy provider reconciliation found no effect."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.idempotency_key == idempotency_key)
                .with_for_update()
            )
            row = result.scalar_one()
            metadata = dict(row.metadata_ or {})
            if (
                WORKFLOW_LAUNCH_DEFAULTS_KEY not in metadata
                and not row.omnigent_session_id
            ):
                metadata[WORKFLOW_LAUNCH_DEFAULTS_KEY] = copy.deepcopy(
                    WORKFLOW_LAUNCH_DEFAULTS
                )
                row.metadata_ = metadata
                await session.commit()
                await session.refresh(row)
            return _detached(session, row)

    async def bind_profile_authorization(
        self,
        *,
        request: AgentExecutionRequest,
        endpoint_ref: str,
        provider_profile_id: str,
        provider_lease_id: str,
        credential_generation: int,
        host_binding_ref: str,
        host_lease_ref: str,
        omnigent_host_id: str | None,
        effective_launch_snapshot: dict[str, Any] | None = None,
        workspace: str | None = None,
    ) -> OmnigentBridgeSession:
        """Persist lease-authorized routing before provider session creation."""

        if effective_launch_snapshot is not None:
            execution_plan_ref = str(
                effective_launch_snapshot.get("executionPlanRef") or ""
            ).strip()
            if execution_plan_ref:
                runtime_binding_ref = str(
                    effective_launch_snapshot.get("runtimeBindingRef") or ""
                ).strip()
                if not execution_plan_ref.startswith(
                    "omnigent-execution-plan:sha256:"
                ) or not runtime_binding_ref.startswith("omnigent-runtime-binding:sha256:"):
                    raise OmnigentIdempotencyError(
                        "bridge generic execution authority is incomplete"
                    )
            else:
                authority = effective_launch_snapshot.get("policyAuthority")
                if not isinstance(authority, dict):
                    raise OmnigentIdempotencyError(
                        "bridge authorization requires policy authority evidence"
                    )
                required_authority = {
                    "policyId",
                    "policyVersion",
                    "policyRef",
                    "policyDigest",
                    "snapshotRef",
                    "validation",
                }
                missing_authority = sorted(
                    key for key in required_authority if not authority.get(key)
                )
                if missing_authority:
                    raise OmnigentIdempotencyError(
                        "bridge authorization policy authority is incomplete: "
                        + ", ".join(missing_authority)
                    )
                if effective_launch_snapshot.get("launchPolicyRef") != authority.get(
                    "policyRef"
                ):
                    raise OmnigentIdempotencyError(
                        "bridge launch policy does not match persisted policy authority"
                    )

        routing_snapshot = effective_launch_snapshot
        runtime_authority = None
        plan_authority = (
            {
                "executionPlanRef": request.omnigent_execution_plan.plan_ref,
                "executionPlanDigest": request.omnigent_execution_plan.plan_digest,
            }
            if request.omnigent_execution_plan is not None
            else {}
        )
        if (
            effective_launch_snapshot
            and effective_launch_snapshot.get("executionRealizerRef")
            == "generic-omnigent-host@1"
        ):
            from moonmind.omnigent.bridge_artifacts import (
                TemporalOmnigentArtifactGateway,
            )
            from moonmind.omnigent.execution_profiles import (
                validate_planned_effective_launch,
            )
            from moonmind.omnigent.harness_platform.stores import DbExecutionPlanStore
            from moonmind.omnigent.realizers.turn_delivery import admission_epoch
            from moonmind.omnigent.runtime_bindings import (
                DbRuntimeBindingStore,
                stable_binding_id,
            )

            plan_ref = str(effective_launch_snapshot["executionPlanRef"])
            plan = await DbExecutionPlanStore(self._session_factory).load(plan_ref)
            admitted = request.omnigent_execution_plan
            requested_ref = str(
                (request.parameters or {}).get("executionPlanRef") or ""
            ).strip()
            plan_digest = "sha256:" + plan_ref.rsplit(":", 1)[-1]
            if (
                plan is None
                or (requested_ref and requested_ref != plan_ref)
                or (
                    admitted is not None
                    and (
                        admitted.plan_ref != plan_ref
                        or admitted.plan_digest != plan_digest
                    )
                )
                or (admitted is None and requested_ref != plan_ref)
            ):
                raise OmnigentIdempotencyError(
                    "bridge execution plan authority conflicts"
                )
            # Retained dispatch carries only executionPlanRef. Its persisted
            # plan and request-scoped runtime supply routing authority, without
            # inventing the artifact identities required by a typed binding.
            if admitted is None or plan.payload.effectiveLaunchSnapshotRef:
                binding_id = stable_binding_id(
                    execution_plan_ref=plan_ref,
                    idempotency_key=request.idempotency_key,
                    admission_epoch=admission_epoch(request),
                )
                binding = await DbRuntimeBindingStore(self._session_factory).get(
                    binding_id
                )
                if (
                    binding is None
                    or binding_id != effective_launch_snapshot.get("runtimeBindingRef")
                    or binding.executionPlanRef != plan_ref
                    or binding.hostBindingRef != host_binding_ref
                    or binding.hostLeaseRef != host_lease_ref
                    or binding.omnigentHostId != omnigent_host_id
                ):
                    raise OmnigentIdempotencyError("bridge runtime authority conflicts")
            plan_authority = {
                "executionPlanRef": plan_ref,
                "executionPlanDigest": plan_digest,
            }
            if plan.payload.effectiveLaunchSnapshotRef:
                raw = await TemporalOmnigentArtifactGateway(
                    self._session_factory
                ).read_admitted_input(
                    plan.payload.effectiveLaunchSnapshotRef, request=request
                )
                # Preserve the immutable launch intact, including its grants and
                # content digest. Runtime routing/fences are a separate projection.
                effective_launch_snapshot = validate_planned_effective_launch(plan, raw)
                runtime_authority = {
                    "bindingId": binding_id,
                    "admissionEpoch": admission_epoch(request),
                    "fencingGeneration": binding.fencingGeneration,
                    "hostLeaseGeneration": binding.hostLeaseGeneration,
                    "providerLeasesDigest": _provider_leases_digest(
                        binding.providerLeases
                    ),
                }
                from moonmind.omnigent.control_plane.turn_commands import (
                    CanonicalTurnCommandService,
                )
                from moonmind.omnigent.realizers.turn_delivery import (
                    resolve_admission_session_id,
                )

                commands = CanonicalTurnCommandService(self._control_plane_store)
                canonical_id = await resolve_admission_session_id(commands, request)
                async with self._control_plane_store.transaction() as repos:
                    canonical = await repos.sessions.get(canonical_id)
                    if canonical is None or canonical.execution_plan_ref != plan_ref:
                        raise OmnigentIdempotencyError(
                            "bridge canonical session authority is missing"
                        )
                    runtime_authority["canonicalSessionId"] = canonical_id
                    runtime_authority["canonicalFencingGeneration"] = (
                        canonical.fencing_generation
                    )
                await commands.bind_runtime_authority(
                    session_id=canonical_id,
                    execution_plan_ref=plan_ref,
                    runtime_binding_ref=binding_id,
                )

        await self.get_or_create(
            request=request,
            endpoint_ref=endpoint_ref,
            agent_id=None,
            agent_name=None,
            target_metadata={
                "providerProfileId": provider_profile_id,
                "providerLeaseId": provider_lease_id,
                "credentialGeneration": credential_generation,
                "hostBindingRef": host_binding_ref,
                "hostLeaseRef": host_lease_ref,
                "omnigentHostId": omnigent_host_id,
                "workspace": workspace,
                "effectiveLaunchRef": (
                    effective_launch_snapshot.get("snapshotRef")
                    if effective_launch_snapshot
                    else None
                ),
                **plan_authority,
            },
        )
        async with self._session_factory() as session:
            stored = await self._require(session, request.idempotency_key)
            expected = {
                "provider_profile_id": provider_profile_id,
                "provider_lease_id": provider_lease_id,
                "credential_generation": credential_generation,
                "host_binding_ref": host_binding_ref,
                "host_lease_ref": host_lease_ref,
            }
            if effective_launch_snapshot and (
                stored.effective_launch_snapshot_json is not None
                and stored.effective_launch_snapshot_json != effective_launch_snapshot
                and not (
                    runtime_authority is not None
                    and stored.effective_launch_snapshot_json == routing_snapshot
                )
            ):
                raise OmnigentIdempotencyError(
                    "bridge authorization is already bound to another launch snapshot"
                )
            if runtime_authority is not None:
                metadata = dict(stored.metadata_ or {})
                if metadata.get("runtimeAuthority") not in (None, runtime_authority):
                    await self._check_interrupted_admission(
                        request=request,
                        stored=stored,
                        plan_ref=plan_ref,
                        runtime_authority=runtime_authority,
                    )
                    raise OmnigentIdempotencyError(
                        "bridge runtime authority is already bound"
                    )
                metadata["runtimeAuthority"] = runtime_authority
                stored.metadata_ = metadata
            if effective_launch_snapshot:
                stored.effective_launch_snapshot_json = effective_launch_snapshot
            if stored.omnigent_endpoint_ref == "pending":
                stored.omnigent_endpoint_ref = endpoint_ref
            elif stored.omnigent_endpoint_ref != endpoint_ref:
                raise OmnigentIdempotencyError(
                    "bridge authorization is already bound to another endpoint"
                )
            for field, value in expected.items():
                current = getattr(stored, field)
                if current is not None and current != value:
                    raise OmnigentIdempotencyError(
                        f"bridge authorization field {field} is already bound"
                    )
                setattr(stored, field, value)
            if stored.omnigent_host_id and omnigent_host_id:
                if stored.omnigent_host_id != omnigent_host_id:
                    raise OmnigentIdempotencyError(
                        "bridge authorization is already bound to another host"
                    )
            elif omnigent_host_id:
                stored.omnigent_host_id = omnigent_host_id
            await session.commit()
            await session.refresh(stored)
            return _detached(session, stored)

    async def _check_interrupted_admission(
        self,
        *,
        request: AgentExecutionRequest,
        stored: OmnigentBridgeSession,
        plan_ref: str,
        runtime_authority: dict[str, Any],
    ) -> None:
        """Leave a delivered journal intact and let its step own a successor."""

        previous = (stored.metadata_ or {}).get("runtimeAuthority")
        if (
            not isinstance(previous, dict)
            or stored.first_message_posted_at is None
            or stored.status in {"completed", "canceled"}
            or not isinstance(previous.get("admissionEpoch"), int)
            or isinstance(previous.get("admissionEpoch"), bool)
            or runtime_authority["admissionEpoch"] <= previous["admissionEpoch"]
            or (stored.metadata_ or {}).get("executionPlanRef") != plan_ref
        ):
            return
        from moonmind.omnigent.runtime_bindings import (
            DbRuntimeBindingStore,
            RuntimeBindingState,
            stable_binding_id,
        )

        previous_id = stable_binding_id(
            execution_plan_ref=plan_ref,
            idempotency_key=request.idempotency_key,
            admission_epoch=previous["admissionEpoch"],
        )
        if previous.get("bindingId") != previous_id:
            return
        binding = await DbRuntimeBindingStore(self._session_factory).get(previous_id)
        if (
            binding is None
            or binding.state is not RuntimeBindingState.cleaned
            or binding.terminalResult is not None
            or binding.executionPlanRef != plan_ref
            or not binding.hostBindingRef
            or not binding.hostLeaseRef
            or not binding.omnigentHostId
            or binding.hostBindingRef != stored.host_binding_ref
            or binding.hostLeaseRef != stored.host_lease_ref
            or binding.omnigentHostId != stored.omnigent_host_id
        ):
            return
        from moonmind.omnigent.harness_platform.failures import (
            HarnessPlatformError,
            HarnessPlatformFailure,
        )

        # A new admission cannot reuse the posted message or its provider
        # identity. The existing interrupted-step owner preserves the save,
        # budget and completed steps while admitting a fresh execution.
        raise HarnessPlatformError(
            "The prior delivered Omnigent turn's runtime was cleaned; "
            "resume through interrupted-step recovery instead of rebinding its journal",
            code=HarnessPlatformFailure.OMNIGENT_SESSION_HOST_LOST,
        )

    async def _locked_github_projection_owner(
        self,
        session: AsyncSession,
        *,
        request: AgentExecutionRequest,
        host_lease_ref: str,
    ) -> tuple[Any, OmnigentBridgeSession]:
        from api_service.db.models import OmnigentOAuthHostLeaseRecord
        from moonmind.omnigent.oauth_hosts import HEARTBEAT_HOST_STATES

        lease = (
            await session.execute(
                select(OmnigentOAuthHostLeaseRecord)
                .where(OmnigentOAuthHostLeaseRecord.lease_id == host_lease_ref)
                .with_for_update()
            )
        ).scalar_one_or_none()
        row = (
            await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.idempotency_key == request.idempotency_key)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if (
            row is None
            or lease is None
            or lease.status not in HEARTBEAT_HOST_STATES
            or lease.idempotency_key != request.idempotency_key
            or row.host_lease_ref != host_lease_ref
            or row.provider_profile_id != lease.provider_profile_id
            or row.host_binding_ref != lease.binding_ref
            or row.provider_lease_id != lease.provider_lease_id
            or row.credential_generation != lease.credential_generation
        ):
            raise OmnigentIdempotencyError("GitHub projection lease authority changed")
        return lease, row

    async def validate_github_projection(
        self,
        *,
        request: AgentExecutionRequest,
        host_lease_ref: str,
        reservation: Mapping[str, Any],
    ) -> None:
        """Reject a resumed worker after its durable owner or reservation changed."""
        async with self._session_factory() as session:
            _lease, row = await self._locked_github_projection_owner(
                session,
                request=request,
                host_lease_ref=host_lease_ref,
            )
            if (row.metadata_ or {}).get("githubProjectionReservation") != dict(
                reservation
            ):
                raise OmnigentIdempotencyError(
                    "GitHub projection reservation authority changed"
                )

    async def get_github_projection_cleanup_authority(
        self,
        *,
        host_lease_ref: str,
        expected_last_heartbeat_at: datetime,
        expected_provider_lease_id: str,
        expected_credential_generation: int,
    ) -> dict[str, Any] | None:
        """Return the latest stamp only to the lease's durable cleanup owner."""
        from api_service.db.models import OmnigentOAuthHostLeaseRecord

        async with self._session_factory() as session:
            lease = (
                await session.execute(
                    select(OmnigentOAuthHostLeaseRecord)
                    .where(
                        OmnigentOAuthHostLeaseRecord.lease_id == host_lease_ref,
                        OmnigentOAuthHostLeaseRecord.last_heartbeat_at
                        == expected_last_heartbeat_at,
                        OmnigentOAuthHostLeaseRecord.provider_lease_id
                        == expected_provider_lease_id,
                        OmnigentOAuthHostLeaseRecord.credential_generation
                        == expected_credential_generation,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if lease is None or lease.status not in {"draining", "stopped", "failed"}:
                raise OmnigentIdempotencyError(
                    "GitHub projection cleanup authority changed"
                )
            row = (
                await session.execute(
                    select(OmnigentBridgeSession)
                    .where(
                        OmnigentBridgeSession.idempotency_key == lease.idempotency_key
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                row is None
                or (row.metadata_ or {}).get("githubProjectionReservation") is None
            ):
                return None
            if (
                row.host_lease_ref != host_lease_ref
                or row.provider_lease_id != lease.provider_lease_id
                or row.provider_profile_id != lease.provider_profile_id
                or row.credential_generation != lease.credential_generation
            ):
                raise OmnigentIdempotencyError(
                    "GitHub projection cleanup authority changed"
                )
            reservation = (row.metadata_ or {}).get("githubProjectionReservation")
            if reservation is not None and (
                not isinstance(reservation, dict)
                or reservation.get("ownerRef") != f"host-lease:{host_lease_ref}"
            ):
                raise OmnigentIdempotencyError(
                    "GitHub projection cleanup authority changed"
                )
            return dict(reservation) if reservation is not None else None

    async def reserve_github_projection(
        self,
        *,
        request: AgentExecutionRequest,
        host_lease_ref: str,
    ) -> dict[str, Any]:
        """Allocate publication order under the durable host/bridge owner fence.

        A new reservation precedes credential acquisition. Retries of a value
        carry the reservation they already received instead of calling here.
        """
        async with self._session_factory() as session:
            lease, row = await self._locked_github_projection_owner(
                session,
                request=request,
                host_lease_ref=host_lease_ref,
            )
            metadata = dict(row.metadata_ or {})
            previous = metadata.get("githubProjectionReservation")
            owner = f"host-lease:{host_lease_ref}"
            if previous is not None and (
                not isinstance(previous, dict)
                or previous.get("ownerRef") != owner
                or type(previous.get("revision")) is not int
                or previous["revision"] < 1
            ):
                raise OmnigentIdempotencyError(
                    "GitHub projection reservation authority changed"
                )
            reservation = {
                "ownerRef": owner,
                "revision": previous["revision"] + 1 if previous else 1,
                "reservationId": str(uuid4()),
            }
            metadata["githubProjectionReservation"] = reservation
            row.metadata_ = metadata
            lease.last_heartbeat_at = datetime.now(UTC)
            await session.commit()
            return reservation

    @staticmethod
    def _verify_recovery_projection_owner(
        metadata: Mapping[str, Any], expected: Mapping[str, Any] | None
    ) -> None:
        """Fence recovery writes by the already-reserved credential delivery."""
        current = metadata.get("githubProjectionReservation")
        if (current is not None or expected is not None) and (
            not isinstance(expected, Mapping) or dict(expected) != current
        ):
            raise OmnigentIdempotencyError(
                "credential recovery reservation owner changed"
            )

    async def record_host_credential_recovery(
        self,
        *,
        request: AgentExecutionRequest,
        host_lease_ref: str,
        phase: str,
        checkpoint: Mapping[str, Any] | None = None,
        terminal_ref: str | None = None,
        retained_cpu_limit: Mapping[str, Any] | None = None,
        source_container_id: str | None = None,
        expected_projection_reservation: Mapping[str, Any] | None = None,
        replacement_egress_pending: bool = False,
    ) -> dict[str, Any]:
        """Keep credential replacement under the existing bridge and lease fence.

        The host row lock serializes preservation with the cleanup CAS. A save
        is an immutable receipt, never permission to restore over current work.
        """
        from moonmind.omnigent.host_failures import HOST_CREDENTIAL_RECOVERY_KEY

        if phase not in {"waiting", "saved", "recreated", "completed"}:
            raise ValueError("unsupported host credential recovery phase")
        async with self._session_factory() as session:
            lease, row = await self._locked_github_projection_owner(
                session,
                request=request,
                host_lease_ref=host_lease_ref,
            )
            metadata = dict(row.metadata_ or {})
            self._verify_recovery_projection_owner(
                metadata, expected_projection_reservation
            )
            previous = metadata.get(HOST_CREDENTIAL_RECOVERY_KEY) or {}
            phases = {"waiting": 0, "saved": 1, "recreated": 2, "completed": 3}
            if previous and (
                previous.get("phase") not in phases
                or phases[phase] < phases[previous["phase"]]
            ):
                raise OmnigentIdempotencyError(
                    "credential recovery progress cannot move backward"
                )
            if previous and (
                previous.get("hostLeaseRef") != host_lease_ref
                or previous.get("credentialGeneration") != lease.credential_generation
                or previous.get("ownerIdempotencyKey") != request.idempotency_key
                or previous.get("bridgeSessionId") != row.bridge_session_id
                or previous.get("omnigentSessionId") not in {None, row.omnigent_session_id}
                or previous.get("omnigentHostId") not in {None, row.omnigent_host_id}
            ):
                raise OmnigentIdempotencyError("preserved host authority changed")
            checkpoint_fields = {
                "kind", "baseCommit", "headCommit", "archiveRef", "archiveDigest",
                "manifestRef", "manifestDigest", "workspaceDigest",
                "workspaceIdentityDigest", "createdAt", "checkpointRef",
            }
            if previous and previous.get("phase") == "completed":
                if (
                    phase == "completed"
                    and checkpoint is not None
                    and {
                        key: checkpoint[key]
                        for key in checkpoint_fields
                        if key in checkpoint
                    }
                    == previous.get("checkpoint")
                    and terminal_ref == previous.get("terminalRef")
                ):
                    return dict(previous)
                raise OmnigentIdempotencyError("credential recovery already settled")
            receipt = {
                "schemaVersion": 1, "hostLeaseRef": host_lease_ref,
                "credentialGeneration": lease.credential_generation,
                "bridgeSessionId": row.bridge_session_id,
                "omnigentSessionId": row.omnigent_session_id,
                "omnigentHostId": row.omnigent_host_id,
                "ownerIdempotencyKey": request.idempotency_key,
                "phase": phase,
                "recoveryOwner": "integration.omnigent.execute",
                "recoveryAction": "save_and_resume_same_host",
            }
            if "replacementEgressPending" in previous:
                if type(previous["replacementEgressPending"]) is not bool:
                    raise OmnigentIdempotencyError("credential recovery egress receipt is invalid")
                receipt["replacementEgressPending"] = previous["replacementEgressPending"]
            source_id = source_container_id or previous.get("sourceContainerId")
            if source_id is not None:
                if (not re.fullmatch(r"[0-9a-f]{64}", str(source_id))
                        or previous.get("sourceContainerId") not in (None, source_id)):
                    raise OmnigentIdempotencyError("preserved container identity changed")
                receipt["sourceContainerId"] = source_id
            cpu_limit = retained_cpu_limit if retained_cpu_limit is not None else previous.get("retainedCpuLimit")
            if cpu_limit is not None:
                cpu_fields = {"sourceContainerId", "nanoCpus", "cpuQuota", "cpuPeriod", "cpusetCpus"}
                if not isinstance(cpu_limit, Mapping) or set(cpu_limit) - cpu_fields:
                    raise OmnigentIdempotencyError("credential recovery CPU receipt contains unsupported fields")
                if (not re.fullmatch(r"[0-9a-f]{64}", str(cpu_limit.get("sourceContainerId", "")))
                        or any(type(cpu_limit[key]) is not int or not 0 < cpu_limit[key] <= 2**63 - 1
                               for key in ("nanoCpus", "cpuQuota", "cpuPeriod") if key in cpu_limit)
                        or not re.fullmatch(r"(?:[0-9]+(?:-[0-9]+)?(?:,[0-9]+(?:-[0-9]+)?)*)?", str(cpu_limit.get("cpusetCpus", "")))
                        or not ("nanoCpus" in cpu_limit or {"cpuQuota", "cpuPeriod"} <= set(cpu_limit))):
                    raise OmnigentIdempotencyError("credential recovery CPU receipt is invalid")
                if "nanoCpus" in cpu_limit and ({"cpuQuota", "cpuPeriod"} & set(cpu_limit)):
                    raise OmnigentIdempotencyError("CPU receipt contains conflicting quota authorities")
                if source_id is None or cpu_limit["sourceContainerId"] != source_id:
                    raise OmnigentIdempotencyError("CPU receipt does not match the preserved container")
                if previous.get("retainedCpuLimit") not in (None, dict(cpu_limit)):
                    raise OmnigentIdempotencyError("retained CPU authority changed")
                receipt["retainedCpuLimit"] = {key: cpu_limit[key] for key in cpu_fields if key in cpu_limit}
            saved_checkpoint = checkpoint if checkpoint is not None else previous.get("checkpoint")
            if saved_checkpoint is not None:
                if not isinstance(saved_checkpoint, Mapping) or not all(saved_checkpoint.get(key) for key in (
                    "archiveRef", "archiveDigest", "manifestRef", "manifestDigest",
                    "workspaceDigest", "workspaceIdentityDigest",
                )):
                    raise OmnigentIdempotencyError("credential recovery checkpoint is incomplete")
                receipt["checkpoint"] = {key: saved_checkpoint[key] for key in checkpoint_fields if key in saved_checkpoint}
            if phase in {"saved", "recreated", "completed"} and not receipt.get("checkpoint"):
                raise OmnigentIdempotencyError("credential recovery requires saved current work")
            if type(replacement_egress_pending) is not bool or (
                replacement_egress_pending
                and (phase not in {"saved", "recreated"} or checkpoint is None)
            ):
                raise OmnigentIdempotencyError(
                    "replacement requires a current stopped-host save"
                )
            if phase == "saved" or replacement_egress_pending:
                receipt["replacementEgressPending"] = True
            if phase == "completed":
                if checkpoint is None or not terminal_ref:
                    raise OmnigentIdempotencyError("credential recovery requires current terminal capture")
                receipt["terminalRef"] = terminal_ref
            metadata[HOST_CREDENTIAL_RECOVERY_KEY] = receipt
            row.metadata_ = metadata
            # Invalidate a janitor observation taken before this preservation
            # transaction even if it has already read the bridge metadata.
            lease.last_heartbeat_at = datetime.now(UTC)
            await session.commit()
            return receipt

    async def bind_egress_cleanup_authority(
        self,
        *,
        request: AgentExecutionRequest,
        host_lease_ref: str,
        egress_evidence: Mapping[str, Any],
        launch_evidence_ref: str,
        phase: str = "attested",
        replaces_launch_evidence_ref: str | None = None,
        expected_projection_reservation: Mapping[str, Any] | None = None,
    ) -> OmnigentBridgeSession:
        """Persist or monotonically attest authority required by a later janitor."""
        from moonmind.omnigent.host_failures import HOST_CREDENTIAL_RECOVERY_KEY

        safe_evidence = redact_sensitive_payload(dict(egress_evidence))
        if not isinstance(safe_evidence, dict):
            raise OmnigentIdempotencyError(
                "egress cleanup authority evidence is invalid"
            )
        safe_launch_ref = str(launch_evidence_ref or "").strip()
        if not safe_launch_ref:
            raise OmnigentIdempotencyError(
                "egress cleanup authority requires protected launch evidence"
            )
        if phase not in {"launched", "attested"}:
            raise OmnigentIdempotencyError("egress cleanup authority phase is invalid")
        async with self._session_factory() as session:
            row = (await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.idempotency_key == request.idempotency_key)
                .with_for_update()
            )).scalar_one_or_none()
            if row is None:
                raise OmnigentIdempotencyError("credential recovery bridge is unavailable")
            if row.host_lease_ref != host_lease_ref:
                raise OmnigentIdempotencyError(
                    "egress cleanup authority does not match the bridge host lease"
                )
            effective_launch = row.effective_launch_snapshot_json
            effective_launch_ref = str(
                (effective_launch or {}).get("snapshotRef") or ""
            ).strip()
            if not effective_launch_ref:
                raise OmnigentIdempotencyError(
                    "egress cleanup authority requires the bound launch snapshot"
                )
            authority = {
                "schemaVersion": EGRESS_CLEANUP_AUTHORITY_VERSION,
                "hostLeaseRef": host_lease_ref,
                "effectiveLaunchRef": effective_launch_ref,
                "egressEvidence": safe_evidence,
                "launchEvidenceRef": safe_launch_ref,
                "phase": phase,
                "evidenceRequest": {
                    "correlationId": request.correlation_id,
                    "idempotencyKey": request.idempotency_key,
                    "remediation": request.remediation_workspace is not None,
                },
            }
            metadata = dict(row.metadata_ or {})

            if metadata.get(HOST_CREDENTIAL_RECOVERY_KEY):
                self._verify_recovery_projection_owner(
                    metadata, expected_projection_reservation
                )
            existing = metadata.get(EGRESS_CLEANUP_AUTHORITY_KEY)
            if replaces_launch_evidence_ref is not None:
                recovery = metadata.get(HOST_CREDENTIAL_RECOVERY_KEY) or {}
                if not (
                    isinstance(existing, dict)
                    and existing.get("launchEvidenceRef")
                    == replaces_launch_evidence_ref
                    and existing.get("hostLeaseRef") == host_lease_ref
                    and existing.get("effectiveLaunchRef") == effective_launch_ref
                    and recovery.get("ownerIdempotencyKey") == request.idempotency_key
                    and recovery.get("hostLeaseRef") == host_lease_ref
                    and recovery.get("phase") in {"saved", "recreated"}
                    and recovery.get("replacementEgressPending") is True
                    and recovery.get("checkpoint")
                    and phase == "launched"
                ):
                    raise OmnigentIdempotencyError("replacement cleanup authority lacks current preservation evidence")
                prior = list(metadata.get("priorEgressCleanupAuthorities") or [])
                metadata["priorEgressCleanupAuthorities"] = [*prior, existing][-10:]
                metadata[HOST_CREDENTIAL_RECOVERY_KEY] = {
                    **recovery, "replacementEgressPending": False, "phase": "recreated",
                }
                existing = None
            if isinstance(existing, dict) and existing != authority:
                normalized_existing = {
                    **existing,
                    "phase": existing.get("phase", "attested"),
                }
                if normalized_existing != authority:
                    old_evidence = normalized_existing.get("egressEvidence")
                    same_identity = all(
                        normalized_existing.get(field) == authority.get(field)
                        for field in (
                            "schemaVersion",
                            "hostLeaseRef",
                            "effectiveLaunchRef",
                            "evidenceRequest",
                        )
                    )
                    evidence_upgrade = bool(
                        isinstance(old_evidence, dict)
                        and all(
                            safe_evidence.get(key) == value
                            for key, value in old_evidence.items()
                            if key
                            not in {
                                "deniedConnectionCount",
                                "denialDiagnostics",
                                "diagnostics",
                            }
                        )
                    )
                    if not (
                        normalized_existing.get("phase") == "launched"
                        and phase == "attested"
                        and same_identity
                        and evidence_upgrade
                    ):
                        raise OmnigentIdempotencyError(
                            "bridge session is already bound to different egress cleanup authority"
                        )
            elif existing is not None and existing != authority:
                raise OmnigentIdempotencyError(
                    "bridge session has malformed egress cleanup authority"
                )
            recovery = metadata.get(HOST_CREDENTIAL_RECOVERY_KEY) or {}
            if (
                phase == "launched"
                and recovery.get("phase") in {"saved", "recreated"}
                and recovery.get("replacementEgressPending") is True
            ):
                metadata[HOST_CREDENTIAL_RECOVERY_KEY] = {
                    **recovery, "replacementEgressPending": False, "phase": "recreated",
                }
            metadata[EGRESS_CLEANUP_AUTHORITY_KEY] = authority
            row.metadata_ = metadata
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def get_egress_cleanup_authority(
        self, *, host_lease_ref: str
    ) -> dict[str, Any] | None:
        """Resolve the exact durable authority required by ``stop_host``."""

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.host_lease_ref == host_lease_ref)
                .order_by(OmnigentBridgeSession.updated_at.desc())
            )
            selected: dict[str, Any] | None = None
            selected_effective_launch: dict[str, Any] | None = None
            for row in result.scalars().all():
                authority = (row.metadata_ or {}).get(EGRESS_CLEANUP_AUTHORITY_KEY)
                # Repository continuations intentionally create a newer bridge
                # row under the same host lease. Rows without post-launch
                # authority are not evidence that the original authority ceased
                # to exist and therefore cannot mask it from the janitor.
                if authority is None:
                    continue
                if not isinstance(authority, dict) or (
                    authority.get("schemaVersion") != EGRESS_CLEANUP_AUTHORITY_VERSION
                    or authority.get("hostLeaseRef") != host_lease_ref
                ):
                    raise OmnigentIdempotencyError(
                        "durable egress cleanup authority identity is invalid"
                    )
                effective_launch = dict(row.effective_launch_snapshot_json or {})
                if authority.get("effectiveLaunchRef") != effective_launch.get(
                    "snapshotRef"
                ):
                    raise OmnigentIdempotencyError(
                        "durable egress cleanup authority launch snapshot is stale"
                    )
                candidate = dict(authority)
                if selected is None:
                    selected = candidate
                    selected_effective_launch = effective_launch
                    continue
                if (
                    candidate != selected
                    or effective_launch != selected_effective_launch
                ):
                    raise OmnigentIdempotencyError(
                        "host lease has conflicting egress cleanup authority"
                    )
            if selected is None or selected_effective_launch is None:
                return None
            return {
                **selected,
                "effectiveLaunch": selected_effective_launch,
            }

    async def bind_embedded_runner(
        self, idempotency_key: str, *, host_id: str, runner_id: str
    ) -> OmnigentBridgeSession:
        """Persist the exact launched runner without permitting rebinding.

        This write is the durable handoff between the process-local host tunnel
        and first-message delivery. Retried launch responses may repeat the same
        identity, but can never redirect an existing session.
        """

        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            if row.omnigent_host_id != host_id:
                raise OmnigentIdempotencyError(
                    "embedded runner host does not match durable host assignment"
                )
            if row.omnigent_runner_id and row.omnigent_runner_id != runner_id:
                raise OmnigentIdempotencyError(
                    "embedded session is already bound to another runner"
                )
            lifecycle_state = (
                (row.metadata_ or {}).get(EMBEDDED_LIFECYCLE_KEY) or {}
            ).get("state")
            if row.omnigent_runner_id == runner_id and lifecycle_state in {
                "runner_identity_bound",
                "runner_tunnel_waiting",
                "runner_tunnel_ready",
                "first_message_prepared",
                "first_message_posting",
                "first_message_posted",
                "running",
                "draining",
                "stopped",
                "failed",
                "stale",
            }:
                return _detached(session, row)
            launch = dict((row.metadata_ or {}).get(EMBEDDED_LAUNCH_KEY) or {})
            if launch.get("runnerId") not in {None, runner_id}:
                raise OmnigentIdempotencyError(
                    "embedded runner does not match the reserved launch generation"
                )
            if launch.get("credentialGeneration") not in {
                None,
                row.credential_generation,
            }:
                raise OmnigentIdempotencyError(
                    "embedded runner callback uses a stale credential generation"
                )
            row.omnigent_runner_id = runner_id
            metadata = dict(row.metadata_ or {})
            launch = dict(metadata.get(EMBEDDED_LAUNCH_KEY) or {})
            launch.update(
                {
                    "state": "launched",
                    "hostId": host_id,
                    "runnerId": runner_id,
                    "completedAt": datetime.now(tz=UTC).isoformat(),
                }
            )
            metadata[EMBEDDED_LAUNCH_KEY] = launch
            row.metadata_ = metadata
            _advance_embedded_lifecycle(
                row,
                "runner_identity_bound",
                code="runner_identity_bound",
                runner_id=runner_id,
            )
            _advance_embedded_lifecycle(
                row,
                "runner_tunnel_waiting",
                code="runner_tunnel_pending",
                runner_id=runner_id,
            )
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def begin_embedded_runner_launch(
        self,
        idempotency_key: str,
        *,
        host_id: str,
        runner_id: str | None = None,
        generation: int | None = None,
        credential_generation: int | None = None,
        launch_generation: int | None = None,
    ) -> OmnigentBridgeSession:
        """Reserve the one permitted launch before crossing the socket boundary."""

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.idempotency_key == idempotency_key)
                .with_for_update()
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                raise OmnigentIdempotencyError("missing Omnigent bridge session row")
            if row.omnigent_host_id != host_id:
                raise OmnigentIdempotencyError(
                    "embedded launch host does not match durable host assignment"
                )
            launch = dict((row.metadata_ or {}).get(EMBEDDED_LAUNCH_KEY) or {})
            if row.omnigent_runner_id:
                return _detached(session, row)
            if launch.get("state") in {"pending", "launched"}:
                if (
                    launch.get("hostId") == host_id
                    and launch.get("runnerId") == runner_id
                    and launch.get("generation") == generation
                    and launch.get("credentialGeneration") == credential_generation
                    and launch.get("launchGeneration") == launch_generation
                ):
                    return _detached(session, row)
                raise OmnigentIdempotencyError(
                    "embedded runner launch generation requires durable reconciliation"
                )
            metadata = dict(row.metadata_ or {})
            metadata[EMBEDDED_LAUNCH_KEY] = {
                "state": "pending",
                "hostId": host_id,
                "runnerId": runner_id,
                "generation": generation,
                "credentialGeneration": credential_generation,
                "launchGeneration": launch_generation,
                "reservedAt": datetime.now(tz=UTC).isoformat(),
            }
            row.metadata_ = metadata
            _advance_embedded_lifecycle(row, "launch_reserved", code="launch_reserved")
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def fail_embedded_runner_launch(
        self, idempotency_key: str, *, host_id: str
    ) -> OmnigentBridgeSession:
        """Release a launch reservation after the host rejects the side effect."""

        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            if row.omnigent_host_id != host_id:
                raise OmnigentIdempotencyError(
                    "embedded launch host does not match durable host assignment"
                )
            metadata = dict(row.metadata_ or {})
            launch = dict(metadata.get(EMBEDDED_LAUNCH_KEY) or {})
            if launch.get("state") != "pending" or row.omnigent_runner_id:
                raise OmnigentIdempotencyError(
                    "embedded runner launch failure requires durable reconciliation"
                )
            launch.update(
                {
                    "state": "failed",
                    "failedAt": datetime.now(tz=UTC).isoformat(),
                }
            )
            metadata[EMBEDDED_LAUNCH_KEY] = launch
            row.metadata_ = metadata
            _advance_embedded_lifecycle(row, "failed", code="host_launch_rejected")
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def record_embedded_runner_exit(
        self, *, runner_id: str, error: str
    ) -> OmnigentBridgeSession | None:
        """Terminalize a session from the host's authoritative runner exit.

        Runner exit is durable terminal evidence even when the runner never
        managed to emit a terminal session event.  The stable lifecycle event
        makes retries/replayed exit frames idempotent.
        """

        from moonmind.utils.logging import redact_sensitive_text

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.omnigent_runner_id == runner_id)
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                return None
            recorded_at = datetime.now(tz=UTC)
            safe_error = redact_sensitive_text(str(error))[:512]
            row.status = "failed"
            row.first_message_state = FIRST_MESSAGE_TERMINAL
            metadata = dict(row.metadata_ or {})
            metadata["embedded_runner_exit"] = {
                "runnerId": runner_id,
                "error": safe_error,
                "recordedAt": recorded_at.isoformat(),
            }
            row.metadata_ = metadata
            _advance_embedded_lifecycle(
                row, "failed", code="embedded_runner_exited", runner_id=runner_id
            )
            terminal_refs = dict(row.terminal_refs or {})
            terminal_refs.update(
                {
                    "cleanupState": "runner_exited",
                    "failureClass": "execution_error",
                    "runnerId": runner_id,
                    "runnerExitSummary": safe_error,
                }
            )
            row.terminal_refs = terminal_refs
            idempotency_key = row.idempotency_key
            await session.commit()
            await session.refresh(row)
            detached = _detached(session, row)
        await self.record_lifecycle_event(
            idempotency_key,
            event_type="terminal",
            status="failed",
            event_identity=f"embedded-runner-exit:{runner_id}",
            code="embedded_runner_exited",
            summary=safe_error or "embedded runner exited without a terminal event",
            failure_class="execution_error",
            metadata={"cleanupCompleted": False, "janitorRequired": True},
        )
        return detached

    async def mark_embedded_runner_state(
        self, idempotency_key: str, *, state: str, code: str
    ) -> OmnigentBridgeSession:
        """Persist an authenticated tunnel/reconciliation transition."""

        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            _advance_embedded_lifecycle(row, state, code=code)
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def prepare_embedded_runner_replacement(
        self, idempotency_key: str, *, runner_id: str
    ) -> OmnigentBridgeSession:
        """Clear a stale assignment only after the host confirmed it stopped.

        Provider and host lease fields intentionally remain untouched; callers
        may launch the replacement before credential capacity is released.
        """

        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            if row.omnigent_runner_id != runner_id:
                raise OmnigentIdempotencyError(
                    "embedded replacement does not match durable runner assignment"
                )
            _advance_embedded_lifecycle(
                row, "draining", code="stale_runner_stop_confirmed", runner_id=runner_id
            )
            _advance_embedded_lifecycle(
                row, "stopped", code="stale_runner_stopped", runner_id=runner_id
            )
            row.omnigent_runner_id = None
            metadata = dict(row.metadata_ or {})
            prior_launch = dict(metadata.get(EMBEDDED_LAUNCH_KEY) or {})
            metadata[EMBEDDED_LAUNCH_KEY] = {
                "state": "failed",
                "hostId": row.omnigent_host_id,
                "credentialGeneration": row.credential_generation,
                "launchGeneration": int(prior_launch.get("launchGeneration") or 1),
                "reconciliationCode": "safe_replacement_required",
                "reconciledAt": datetime.now(tz=UTC).isoformat(),
            }
            # A stopped generation is terminal. Start a fresh lifecycle journal
            # for the replacement while retaining the prior timeline as evidence.
            previous = dict(metadata.get(EMBEDDED_LIFECYCLE_KEY) or {})
            metadata["embedded_runner_lifecycle_previous"] = previous
            metadata.pop(EMBEDDED_LIFECYCLE_KEY, None)
            row.metadata_ = metadata
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def get_session_by_runner_id(
        self, runner_id: str
    ) -> OmnigentBridgeSession | None:
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.omnigent_runner_id == runner_id)
                .limit(1)
            )
            row = result.scalars().first()
            return _detached(session, row) if row is not None else None

    async def get_active_session_by_runner_identity(
        self, runner_id: str
    ) -> OmnigentBridgeSession | None:
        """Resolve a bound or launch-reserved runner, excluding terminal rows."""

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession).where(
                    OmnigentBridgeSession.omnigent_endpoint_ref == "embedded",
                    OmnigentBridgeSession.status.not_in(_TERMINAL_STATUSES),
                )
            )
            for row in result.scalars():
                launch = dict((row.metadata_ or {}).get(EMBEDDED_LAUNCH_KEY) or {})
                if row.omnigent_runner_id == runner_id or (
                    launch.get("state") in {"pending", "launched"}
                    and launch.get("runnerId") == runner_id
                ):
                    return _detached(session, row)
            return None

    async def record_lifecycle_event(
        self,
        idempotency_key: str,
        *,
        event_type: str,
        status: str = "running",
        event_identity: str | None = None,
        code: str | None = None,
        summary: str | None = None,
        failure_class: str | None = None,
        diagnostics_ref: str | None = None,
        remediation_action: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> OmnigentBridgeSession:
        """Append a bounded, secret-safe pre-stream lifecycle event."""

        row, _created = await self._record_lifecycle_event(
            idempotency_key,
            event_type=event_type,
            status=status,
            event_identity=event_identity,
            code=code,
            summary=summary,
            failure_class=failure_class,
            diagnostics_ref=diagnostics_ref,
            remediation_action=remediation_action,
            metadata=metadata,
        )
        return row

    async def claim_lifecycle_event(
        self,
        idempotency_key: str,
        *,
        event_type: str,
        event_identity: str,
        summary: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically claim a logical side effect with a durable event.

        The bridge-session row lock serializes competing claimants.  Exactly one
        caller creates the stable event identity and may perform the live side
        effect; later callers must reconcile the already durable control state.
        """

        _row, created = await self._record_lifecycle_event(
            idempotency_key,
            event_type=event_type,
            status="running",
            event_identity=event_identity,
            summary=summary,
            metadata=metadata,
        )
        return created

    async def get_lifecycle_event_metadata(
        self,
        idempotency_key: str,
        *,
        event_identity: str,
    ) -> dict[str, Any] | None:
        """Return the persisted metadata for a claimed lifecycle event, if any.

        Reads the immutable durable event created by
        :meth:`claim_lifecycle_event` so a later claimant can reconcile against
        the exact payload the first claimant bound — for example comparing a
        scanned payload digest before treating a repeated idempotency key as a
        benign replay. Returns ``None`` when no row or no such event exists.
        """

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession.bridge_session_id)
                .where(OmnigentBridgeSession.idempotency_key == idempotency_key)
                .limit(1)
            )
            bridge_session_id = result.scalars().first()
            if bridge_session_id is None:
                return None
            stable_event_id = (
                "bse_"
                + uuid5(NAMESPACE_URL, f"{bridge_session_id}:{event_identity}").hex
            )
            existing = await session.get(OmnigentBridgeSessionEvent, stable_event_id)
            if existing is None:
                return None
            stored = existing.metadata_ or {}
            inner = stored.get("metadata")
            return dict(inner) if isinstance(inner, dict) else {}

    async def _record_lifecycle_event(
        self,
        idempotency_key: str,
        *,
        event_type: str,
        status: str = "running",
        event_identity: str | None = None,
        code: str | None = None,
        summary: str | None = None,
        failure_class: str | None = None,
        diagnostics_ref: str | None = None,
        remediation_action: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[OmnigentBridgeSession, bool]:
        """Record one stable lifecycle identity and report whether it was new."""

        from moonmind.utils.logging import redact_sensitive_text

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.idempotency_key == idempotency_key)
                .with_for_update()
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                raise OmnigentIdempotencyError("missing Omnigent bridge session row")
            has_explicit_identity = event_identity is not None
            event_identity = event_identity or (
                f"{event_type}:{code or ''}:{summary or ''}"
            )
            stable_event_id = (
                "bse_"
                + uuid5(NAMESPACE_URL, f"{row.bridge_session_id}:{event_identity}").hex
            )
            existing = await session.get(OmnigentBridgeSessionEvent, stable_event_id)
            if existing is not None:
                return _detached(session, row), False
            max_sequence_result = await session.execute(
                select(func.max(OmnigentBridgeSessionEvent.sequence)).where(
                    OmnigentBridgeSessionEvent.bridge_session_id
                    == row.bridge_session_id
                )
            )
            sequence = int(max_sequence_result.scalar() or 0) + 1
            row_metadata = dict(row.metadata_ or {})
            journal = list(row_metadata.get(BRIDGE_EVENT_JOURNAL_KEY) or [])
            entry = {
                "type": str(event_type)[:96],
                "status": str(status)[:32],
                "sequence": sequence,
                "timestamp": datetime.now(tz=UTC).isoformat(),
            }
            if code:
                entry["code"] = str(code)[:96]
            if summary:
                entry["summary"] = redact_sensitive_text(summary)[:512]
            if failure_class:
                entry["failureClass"] = str(failure_class)[:64]
            if diagnostics_ref:
                entry["diagnosticsRef"] = str(diagnostics_ref)[:1024]
            if remediation_action:
                entry["remediationAction"] = str(remediation_action)[:96]
            if metadata:
                entry["metadata"] = {
                    str(key)[:64]: value
                    for key, value in metadata.items()
                    if key
                    in {
                        "providerProfileId",
                        "providerLeaseId",
                        "credentialGeneration",
                        "hostBindingRef",
                        "hostLeaseRef",
                        "omnigentHostId",
                        "expectedEventClasses",
                        "actualEventClasses",
                        "missingEventClasses",
                        "unexpectedEventClasses",
                        "droppedEventCount",
                        "duplicateEventCount",
                        "reordered",
                        "semanticMismatchCount",
                        "comparisonAvailable",
                        "workflowId",
                        "stepExecutionId",
                        "cleanupCompleted",
                        "leaseReleased",
                        "janitorRequired",
                        "retryAttempts",
                        "credentialMountPath",
                        "githubCredentialExposure",
                        "sessionInterrupted",
                        "hostCleanupMode",
                        "stateResourcesCleaned",
                        "hostLeaseReleased",
                        "actor",
                        "controlType",
                        "controlOutcome",
                        "controlId",
                        "controlIdempotencyKey",
                        "receiptSchemaVersion",
                        "reasonCode",
                        "moonmindRequestId",
                        "runId",
                        "agentRunId",
                        "bridgeSessionId",
                        "providerSessionId",
                        "providerProfileGeneration",
                        "agentProfileRef",
                        "agentProfileDigest",
                        "launchPolicyRef",
                        "effectiveLaunchSnapshotRef",
                        "policySnapshotRef",
                        "policyDigest",
                        "expectedSessionEpoch",
                        "expectedActiveTurn",
                        "expectedElicitation",
                        "expectedTerminalState",
                        "requestTime",
                        "dispatchTime",
                        "completionTime",
                        "upstreamCorrelation",
                        "normalizedResult",
                        "durableAuditRef",
                        # Bounded, non-disclosing native outbound-scan evidence
                        # (MoonLadderStudios/MoonMind#3637). Persisted so a
                        # posted mutation durably proves the exact payload was
                        # scanned and a reused idempotency key can be reconciled
                        # against the digest it was first bound to. None of these
                        # carry a detected value or message body.
                        "scannedPayloadDigest",
                        "scanContractVersion",
                        "scanSurface",
                        "highSecurityMode",
                        "scannerPolicyRef",
                        "payloadDigest",
                        "scanOutcome",
                        "scanUnavailableReason",
                        "findingCategories",
                        "findingLocations",
                        "idempotencyKey",
                        "expectedSessionId",
                        "expectedHostId",
                        "expectedRunnerId",
                        "expectedTurnState",
                        "sourceMode",
                        "controlKey",
                        "captureManifestRef",
                        "resourceProjectionRef",
                        "evidenceCompleteness",
                        "retrievalState",
                        "retrievalMode",
                        "retrievalReason",
                        "locatorKind",
                        "workspaceId",
                        "relativePath",
                        "identityVerified",
                        "materialization",
                        # Durable workspace-intent compilation evidence. Bounded,
                        # credential-free, and path-safe by construction
                        # (``WorkspaceIntentRecord.evidence``); persisted so
                        # Workflow Detail and recovery receive the advertised
                        # compilation record instead of only the locator kind.
                        "schemaVersion",
                        "producerVersion",
                        "intentDigest",
                        "repository",
                        "repositoryKind",
                        "sourceCommit",
                        "startingBranch",
                        "targetBranch",
                        "publishMode",
                        "savedWorkPolicy",
                        "publicationDestination",
                        "repositoryMutation",
                        "requiredCapabilities",
                        "credentialInjectionPolicy",
                        "resolvedSkillsetRef",
                        "attachmentRefCount",
                        "inputRefCount",
                        "skillProjectionCount",
                        "toolProjectionCount",
                        "restoreInputRefCount",
                        "externalStateRefCount",
                        "skillProjectionDigests",
                        "toolProjectionDigests",
                    }
                }
            journal.append(entry)
            row_metadata[BRIDGE_EVENT_JOURNAL_KEY] = journal[-100:]
            row.metadata_ = row_metadata
            safe_summary = redact_sensitive_text(summary or "")[:512] or None
            event_metadata = dict(entry)
            event_metadata["eventIdentity"] = str(event_identity)[:255]
            event_metadata["moonmind"] = {
                "workflowChatVisible": False,
                "source": "bridge_lifecycle",
            }
            session.add(
                OmnigentBridgeSessionEvent(
                    event_id=stable_event_id,
                    bridge_session_id=row.bridge_session_id,
                    sequence=sequence,
                    deduplication_key=bounded_deduplication_key(
                        f"lifecycle:{event_identity}"
                    ),
                    timestamp=datetime.now(tz=UTC),
                    direction="moonmind_system",
                    event_type=(
                        f"lifecycle.{str(event_type)[:86]}"
                        if has_explicit_identity
                        else str(event_type)[:96]
                    ),
                    normalized_status=("waiting" if status == "waiting" else None),
                    text_preview=safe_summary,
                    artifact_ref=(
                        str(diagnostics_ref)[:1024] if diagnostics_ref else None
                    ),
                    metadata_=event_metadata,
                )
            )
            if event_type == "terminal" and status in _TERMINAL_STATUSES:
                row.status = coalesce_bridge_status(status)
                row.first_message_state = FIRST_MESSAGE_TERMINAL
            await session.commit()
            await session.refresh(row)
            return _detached(session, row), True

    async def get_binding(self, idempotency_key: str) -> BridgeSessionBinding | None:
        """Return the MoonMind identity already bound to a bridge session.

        Read-only lookup used to authorize the bridge session before any
        provider call (OmnigentBridge.md §16 rule 1); returns ``None`` when no
        durable row exists yet for the idempotency key.
        """

        async with self._session_factory() as session:
            row = await self._get(session, idempotency_key)
            if row is None:
                return None
            return BridgeSessionBinding(
                workflow_id=row.moonmind_workflow_id,
                agent_run_id=row.moonmind_agent_run_id,
            )

    async def get_existing(self, idempotency_key: str) -> OmnigentBridgeSession | None:
        """Return the durable bridge row for an idempotency key, if any.

        Read-only lookup so the Session API Facade can inspect an already
        attached ``omnigent_session_id`` (and its persisted MoonMind owner)
        before resolving the current target or forwarding a provider create.
        Returns ``None`` when no row exists yet for the key.
        """

        key = (idempotency_key or "").strip()
        if not key:
            return None
        async with self._session_factory() as session:
            row = await self._get(session, key)
            if row is None:
                return None
            return _detached(session, row)

    async def get_session_owner(self, session_id: str) -> BridgeSessionBinding | None:
        """Return the MoonMind identity bound to a provider ``session_id``.

        Read-only lookup used to authorize direct session reads at the facade
        boundary (OmnigentBridge.md §16 rule 1) so a caller may only read a
        bridge session owned by a workflow they control. Returns ``None`` when
        no bridge row is bound to the provider session id.
        """

        key = (session_id or "").strip()
        if not key:
            return None
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.omnigent_session_id == key)
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                return None
            return BridgeSessionBinding(
                workflow_id=row.moonmind_workflow_id,
                agent_run_id=row.moonmind_agent_run_id,
            )

    async def get_session_by_provider_session_id(
        self, session_id: str
    ) -> OmnigentBridgeSession | None:
        """Return the bridge row bound to one provider/host session id."""

        key = (session_id or "").strip()
        if not key:
            return None
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.omnigent_session_id == key)
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                return None
            row = _detached(session, row)
        await self.refresh_chat_runtime_authority(row)
        return row

    async def get_bridge_session_owner(
        self, bridge_session_id: str
    ) -> BridgeSessionBinding | None:
        """Return the MoonMind owner for a canonical bridge session id."""

        row = await self.get_bridge_session(bridge_session_id)
        if row is None:
            return None
        return BridgeSessionBinding(
            workflow_id=row.moonmind_workflow_id,
            agent_run_id=row.moonmind_agent_run_id,
        )

    async def get_bridge_session(
        self, bridge_session_id: str
    ) -> OmnigentBridgeSession | None:
        """Return one bridge session by canonical ``bridge_session_id``."""

        key = (bridge_session_id or "").strip()
        if not key:
            return None
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.bridge_session_id == key)
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                return None
            return _detached(session, row)

    async def get_session_by_chat_binding_id(
        self, chat_binding_id: str
    ) -> OmnigentBridgeSession | None:
        """Return one bridge session by its opaque, browser-facing ``chat_binding_id``.

        MoonLadderStudios/MoonMind#3633: the dedicated ``chat_binding_id`` column
        is the only identity the browser names on the binding-scoped facade. It is
        distinct from the server-owned ``bridge_session_id`` (used for journal and
        terminal lookups), so the facade resolves the durable row by this column.
        """

        key = (chat_binding_id or "").strip()
        if not key:
            return None
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.chat_binding_id == key)
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                return None
            row = _detached(session, row)
        await self.refresh_chat_runtime_authority(row)
        return row

    async def resolve_projection_session(
        self,
        *,
        workflow_id: str | None = None,
        run_id: str | None = None,
        step_execution_id: str | None = None,
        agent_run_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> OmnigentBridgeSession | None:
        """Resolve the Workflow Chat bridge projection target (§15).

        Explicit AgentRun/step identity has precedence over workflow run/step
        scope, which has precedence over an explicit idempotency key. Only an
        unscoped workflow lookup selects the latest eligible session.
        """
        workflow = (workflow_id or "").strip()
        run = (run_id or "").strip()
        step = (step_execution_id or "").strip()
        agent_run = (agent_run_id or "").strip()
        key = (idempotency_key or "").strip()
        scoped_filters: list[Any] = []
        if agent_run or step:
            if agent_run:
                scoped_filters.append(
                    OmnigentBridgeSession.moonmind_agent_run_id == agent_run
                )
            if step:
                scoped_filters.append(OmnigentBridgeSession.step_execution_id == step)
            if workflow:
                scoped_filters.append(
                    OmnigentBridgeSession.moonmind_workflow_id == workflow
                )
            if run:
                scoped_filters.append(OmnigentBridgeSession.moonmind_run_id == run)
        elif workflow and run:
            scoped_filters.extend(
                (
                    OmnigentBridgeSession.moonmind_workflow_id == workflow,
                    OmnigentBridgeSession.moonmind_run_id == run,
                )
            )
        if scoped_filters:
            async with self._session_factory() as session:
                result = await session.execute(
                    select(OmnigentBridgeSession).where(*scoped_filters).limit(2)
                )
                rows = list(result.scalars().all())
                if len(rows) > 1:
                    raise BridgeProjectionAmbiguousError(
                        "Multiple bridge sessions match the explicit projection scope"
                    )
                return _detached(session, rows[0]) if rows else None

        if key:
            keyed = await self.get_existing(key)
            if keyed is not None:
                return keyed
        if not workflow:
            return None
        async with self._session_factory() as session:
            statement = select(OmnigentBridgeSession).where(
                OmnigentBridgeSession.moonmind_workflow_id == workflow
            )
            if agent_run:
                statement = statement.where(
                    OmnigentBridgeSession.moonmind_agent_run_id == agent_run
                )
            statement = statement.order_by(
                OmnigentBridgeSession.updated_at.desc(),
                OmnigentBridgeSession.first_message_post_attempted_at.desc().nulls_last(),
                OmnigentBridgeSession.created_at.desc(),
                OmnigentBridgeSession.bridge_session_id.desc(),
            ).limit(1)
            result = await session.execute(statement)
            row = result.scalars().first()
            if row is None:
                return None
            return _detached(session, row)

    async def ensure_chat_binding_id(self, bridge_session_id: str) -> str | None:
        """Return the opaque chat-binding id for a row, allocating it if missing.

        MoonLadderStudios/MoonMind#3633. Idempotent and retry-safe: allocation
        only happens once the durable Workflow-to-provider session binding
        exists (an ``omnigent_session_id`` is attached), and a guarded
        ``UPDATE ... WHERE chat_binding_id IS NULL`` makes concurrent callers
        converge on the single winning id. Historical rows created before this
        column are backfilled deterministically on their first resolution.
        """

        key = (bridge_session_id or "").strip()
        if not key:
            return None
        async with self._session_factory() as session:
            row = await session.get(OmnigentBridgeSession, key)
            if row is None:
                return None
            if row.chat_binding_id:
                return row.chat_binding_id
            if not str(row.omnigent_session_id or "").strip():
                return None
            candidate = _generate_chat_binding_id()
            await session.execute(
                update(OmnigentBridgeSession)
                .where(
                    OmnigentBridgeSession.bridge_session_id == key,
                    OmnigentBridgeSession.chat_binding_id.is_(None),
                )
                .values(chat_binding_id=candidate)
            )
            await session.commit()
            # ``async_session_maker`` uses ``expire_on_commit=False`` and the
            # guarded UPDATE ran through Core, so the identity-mapped ``row`` (and
            # a plain ``session.get``) still carries the pre-update ``None``.
            # Force a reload so the losing side of a concurrent first-time
            # allocation returns the *persisted* winning id instead of its own
            # unpersisted candidate, which would generate URLs that never resolve.
            await session.refresh(row)
            return row.chat_binding_id

    async def resolve_chat_binding(
        self,
        *,
        workflow_id: str,
        run_id: str | None = None,
        preferred_run_id: str | None = None,
    ) -> ChatBindingResolution:
        """Resolve the authoritative browser-safe Workflow Chat binding (§15).

        MoonLadderStudios/MoonMind#3633. Resolution order:

        1. the exact active chat-capable session for the Workflow/run;
        2. an active session still starting (no durable binding yet);
        3. the last authoritative chat-capable session for a terminal Workflow,
           returned read-only;
        4. an explicit unavailable state with a stable reason.

        Ambiguous active candidates are rejected rather than selecting the
        newest arbitrary provider session; unsupported runtimes and cleaned-up
        sessions return stable unavailable reasons instead of falling through.
        An authorized current run takes precedence when it has recorded rows.
        Without those rows, preserve historical and legacy resolution; an
        explicit ``run_id`` remains a strict filter.
        """

        workflow = (workflow_id or "").strip()
        if not workflow:
            return self._unavailable_binding(workflow, None, "no_session")
        run = (run_id or "").strip() or None
        preferred_run = (preferred_run_id or "").strip() or None
        async with self._session_factory() as session:
            statement = select(OmnigentBridgeSession).where(
                OmnigentBridgeSession.moonmind_workflow_id == workflow
            )
            if run:
                statement = statement.where(
                    OmnigentBridgeSession.moonmind_run_id == run
                )
            statement = statement.order_by(
                OmnigentBridgeSession.updated_at.desc(),
                OmnigentBridgeSession.created_at.desc(),
                OmnigentBridgeSession.bridge_session_id.desc(),
            )
            result = await session.execute(statement)
            rows = [_detached(session, row) for row in result.scalars().all()]

        if not rows:
            return self._unavailable_binding(workflow, run, "no_session")
        if preferred_run and not run:
            current_rows = [row for row in rows if row.moonmind_run_id == preferred_run]
            if current_rows:
                # A failed predecessor may still have an active bridge row.
                # It cannot make the current run's own chat ambiguous.
                rows = current_rows
        supported = [row for row in rows if _serves_native_chat(row)]
        if not supported:
            return self._unavailable_binding(workflow, run, "unsupported_runtime")

        active = [
            row for row in supported if not _is_terminal_bridge_status(row.status)
        ]
        active_capable = [row for row in active if _is_provider_bound(row)]
        if len(active_capable) > 1:
            raise BridgeChatBindingAmbiguousError(
                "Workflow has multiple active chat-capable Omnigent sessions"
            )
        if active_capable:
            return await self._live_binding(
                active_capable[0], workflow, run, terminal=False
            )
        if active:
            # A launch that has not yet attached a provider session is still
            # starting; there is no durable binding to allocate yet.
            return self._starting_binding(active[0], workflow, run)

        # Select the authoritative newest terminal session, retaining captured
        # history after provider cleanup. If it has no recoverable transcript,
        # fail closed rather than replaying an older run or step.
        latest_terminal = next(
            (
                row
                for row in supported
                if _is_terminal_bridge_status(row.status)
                and (
                    _is_provider_bound(row)
                    or _is_provider_session_deleted(row)
                    or row.final_snapshot_ref
                )
            ),
            None,
        )
        if latest_terminal is None:
            # No terminal session ever bound a provider session, so there is no
            # native transcript to replay.
            return self._unavailable_binding(workflow, run, "session_cleaned_up")
        if not latest_terminal.final_snapshot_ref and (
            _is_provider_session_deleted(latest_terminal)
            or not _is_provider_bound(latest_terminal)
        ):
            return self._unavailable_binding(workflow, run, "session_cleaned_up")
        return await self._live_binding(latest_terminal, workflow, run, terminal=True)

    async def _live_binding(
        self,
        row: OmnigentBridgeSession,
        workflow: str,
        run: str | None,
        *,
        terminal: bool,
    ) -> ChatBindingResolution:
        chat_binding_id = await self.ensure_chat_binding_id(row.bridge_session_id)
        capabilities = await self._authority_bound_chat_capabilities(row)
        # Read-only posture is driven by the bound session and its effective
        # capabilities, never by Workflow terminality alone: a terminal session
        # is always read-only, and a live session is writable only when its
        # capability projection affirmatively grants ``sendMessage``. Fail closed
        # when the capability is missing (historical rows and compatibility paths
        # persist no snapshot) so the browser is never told sending is allowed
        # without affirmative evidence (MoonLadderStudios/MoonMind#3633).
        read_only = terminal or capabilities.get("sendMessage") is not True
        return ChatBindingResolution(
            state=(
                CHAT_BINDING_STATE_ENDED if terminal else CHAT_BINDING_STATE_AVAILABLE
            ),
            read_only=read_only,
            chat_binding_id=chat_binding_id,
            workflow_id=workflow,
            run_id=(row.moonmind_run_id or run),
            step_execution_id=row.step_execution_id,
            logical_step_id=_chat_binding_logical_step_id(row),
            capabilities=capabilities,
            unavailable_reason=None,
        )

    async def _authority_bound_chat_capabilities(
        self,
        row: OmnigentBridgeSession,
    ) -> dict[str, bool]:
        """Fail closed unless plan and current binding attest this chat row."""

        metadata = dict(getattr(row, "metadata_", None) or {})
        plan_ref = str(metadata.get("executionPlanRef") or "").strip()
        if metadata.get("runtimeAuthority") is not None:
            from moonmind.omnigent.effective_capabilities import (
                CAPABILITY_NAMES,
                resolve_bridge_row_capabilities,
            )

            await self.refresh_chat_runtime_authority(row)
            decision = resolve_bridge_row_capabilities(
                row, caller_capabilities=dict.fromkeys(CAPABILITY_NAMES, True)
            )
            return {key: value for key, value in decision.capabilities.items() if value}
        if not plan_ref:
            # Historical sessions retain their recorded compatibility behavior.
            return _chat_binding_capabilities(row)
        from moonmind.omnigent.harness_platform.stores import (
            DbExecutionPlanStore,
            DbRuntimeBindingStore,
        )

        plan = await DbExecutionPlanStore(self._session_factory).load(plan_ref)
        # The recorded host lease identifies this execution's current binding,
        # including active legacy bindings whose scope is still the parent.
        state = await DbRuntimeBindingStore(self._session_factory).get_state_for_host_lease(
            str(row.host_lease_ref or "")
        )
        if plan is None or state is None or state.binding.executionPlanRef != plan_ref:
            return {}
        expected_digest = "sha256:" + plan.planRef.rsplit(":", 1)[-1]
        if str(metadata.get("executionPlanDigest") or "") != expected_digest:
            return {}
        binding = state.binding
        provider_authorities = list(binding.providerLeases.values())
        if not any(
            authority.providerProfileRef == row.provider_profile_id
            and authority.providerLeaseRef == row.provider_lease_id
            and authority.credentialGeneration == row.credential_generation
            for authority in provider_authorities
        ):
            return {}
        if (
            binding.hostBindingRef != row.host_binding_ref
            or binding.hostLeaseRef != row.host_lease_ref
            or binding.omnigentHostId != row.omnigent_host_id
            or (
                row.omnigent_session_id is not None
                and binding.omnigentSessionId != row.omnigent_session_id
            )
            or binding.chatBindingRef != row.chat_binding_id
            or (
                row.omnigent_runner_id is not None
                and binding.omnigentRunnerRef != row.omnigent_runner_id
            )
        ):
            return {}
        launch = dict(row.effective_launch_snapshot_json or {})
        if (
            launch.get("launchPolicyRef") != plan.payload.launchPolicyRef
            or not binding.exactHostCapabilityDecisionRef
            or not binding.skillDeliveryAttestationRef
            or not binding.modelOptionAttestationRef
        ):
            return {}
        return _chat_binding_capabilities(row)

    async def refresh_chat_runtime_authority(self, row: OmnigentBridgeSession) -> None:
        """Recheck stable runtime ownership before native reads and handoffs.

        This transient evidence is deliberately not persisted as a fresh bit:
        cleanup, replacement and fencing must be observed on every lookup.
        """
        metadata = dict(row.metadata_ or {})
        row._chat_historical_authority_fresh = False
        authority = metadata.get("runtimeAuthority")
        if not isinstance(authority, dict):
            row._chat_runtime_authority_fresh = False
            if authority is None and metadata.get("executionPlanRef"):
                row._chat_runtime_authority_fresh = bool(
                    await self._authority_bound_chat_capabilities(row)
                )
            return
        row._chat_runtime_authority_fresh = False
        row._chat_native_protocol_attested = False
        from moonmind.omnigent.execution_profiles import (
            validate_planned_effective_launch,
        )
        from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
        from moonmind.omnigent.harness_platform.stores import DbExecutionPlanStore
        from moonmind.omnigent.host_leases import DbOmnigentHostLeaseRepository
        from moonmind.omnigent.runtime_bindings import (
            DbRuntimeBindingStore,
            RuntimeBindingState,
            stable_binding_id,
        )

        try:
            plan_ref = str(metadata.get("executionPlanRef") or "")
            plan = await DbExecutionPlanStore(self._session_factory).load(plan_ref)
            if plan is None or metadata.get("executionPlanDigest") != (
                "sha256:" + plan_ref.rsplit(":", 1)[-1]
            ):
                return
            launch = dict(row.effective_launch_snapshot_json or {})
            validate_planned_effective_launch(
                plan,
                json.dumps(
                    launch, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode(),
            )
            binding_id = stable_binding_id(
                execution_plan_ref=plan_ref,
                idempotency_key=row.idempotency_key,
                admission_epoch=authority.get("admissionEpoch"),
            )
            if binding_id != authority.get("bindingId"):
                return
            historical = bool(
                _is_terminal_bridge_status(row.status) and row.final_snapshot_ref
            )
            provider_session_id = row.omnigent_session_id or (
                (metadata.get("capabilityAuthority") or {}).get("providerSessionId")
                if historical
                else None
            )
            binding = await DbRuntimeBindingStore(self._session_factory).get(binding_id)
            if (
                binding is None
                or not _serves_native_chat(row)
                or row.omnigent_endpoint_ref != plan.payload.endpointRef
                or binding.executionPlanRef != plan_ref
                or (
                    not historical
                    and binding.state is not RuntimeBindingState.session_active
                )
                or binding.fencingGeneration != authority.get("fencingGeneration")
                or (
                    metadata.get("capabilityAuthority")
                    and (
                        metadata["capabilityAuthority"].get("providerSessionId")
                        != provider_session_id
                        or metadata["capabilityAuthority"]
                        .get("state", {})
                        .get("sessionEpoch")
                        != binding.fencingGeneration
                    )
                )
                or binding.hostLeaseGeneration != authority.get("hostLeaseGeneration")
                or binding.hostBindingRef != row.host_binding_ref
                or binding.hostLeaseRef != row.host_lease_ref
                or binding.omnigentHostId != row.omnigent_host_id
                or not provider_session_id
                or binding.omnigentSessionId != provider_session_id
                or _provider_leases_digest(binding.providerLeases)
                != authority.get("providerLeasesDigest")
                or launch.get("providerProfileId") != row.provider_profile_id
                or not any(
                    lease.get("providerProfileRef") == row.provider_profile_id
                    and lease.get("providerLeaseRef") == row.provider_lease_id
                    and lease.get("credentialGeneration") == row.credential_generation
                    for lease in binding.providerLeases.values()
                )
                or not all(
                    binding.attestationRefs.get(key)
                    for key in (
                        "hostHarnessAttestationRef",
                        "skillDeliveryAttestationRef",
                        "modelOptionAttestationRef",
                        "egressAttestationRef",
                    )
                )
            ):
                return
            from moonmind.omnigent.provider_leases import validate_bound_provider_leases

            if not historical and not await validate_bound_provider_leases(
                session_factory=self._session_factory,
                provider_leases=binding.providerLeases,
                execution_plan_ref=plan_ref,
                step_execution_id=row.step_execution_id,
                idempotency_key=row.idempotency_key,
            ):
                return
            async with self._control_plane_store.transaction() as repos:
                canonical = await repos.sessions.get(authority.get("canonicalSessionId"))
                cleanup = await repos.cleanup.get(authority.get("canonicalSessionId"))
            if (
                canonical is None
                or canonical.historical_read_state == "quarantined"
                or canonical.execution_plan_ref != plan_ref
                or canonical.runtime_binding_ref != binding_id
                or canonical.provider_session_ref != provider_session_id
                or canonical.moonmind_workflow_id != row.moonmind_workflow_id
                or (
                    canonical.moonmind_run_id is not None
                    and canonical.moonmind_run_id != row.moonmind_run_id
                )
                or canonical.step_execution_id != row.step_execution_id
                or canonical.fencing_generation
                != authority.get("canonicalFencingGeneration")
                or (
                    not historical
                    and (
                        (cleanup is not None and cleanup.state != "unclaimed")
                        or canonical.terminal_state is not None
                        or canonical.cleanup_state != "pending"
                        or canonical.historical_read_state != "live"
                    )
                )
            ):
                return
            if historical:
                # Recorded execution identity and immutable policy still match.
                # Reading its captured transcript needs neither a running host
                # nor an acquired provider lease. This flag grants no live
                # resources or mutations; the artifact reader checks ownership.
                row._chat_historical_authority_fresh = True
                return
            host = await DbOmnigentHostLeaseRepository(self._session_factory).get(
                str(row.host_lease_ref or "")
            )
            if (
                host is None
                or host.status != "ready"
                or host.runtimeBindingId != binding_id
                or host.bindingRef != row.host_binding_ref
                or host.hostClassRef != plan.payload.hostClassRef
                or host.generation != binding.hostLeaseGeneration
                or host.omnigentHostId != row.omnigent_host_id
                or host.expiresAt is None
                or host.expiresAt.replace(tzinfo=UTC) <= datetime.now(UTC)
            ):
                return
        except (HarnessPlatformError, TypeError, ValueError):
            # Corrupt/mismatched authority denies access; it never falls back to
            # provider bits or mutable profile defaults.
            return
        row._chat_runtime_authority_fresh = True
        from moonmind.omnigent.harness_platform.catalog_service import (
            DbHarnessCatalogRepository,
        )

        catalog = await DbHarnessCatalogRepository(self._session_factory).load(
            plan.payload.harnessCatalogRef
        )
        row._chat_native_protocol_attested = bool(
            _serves_native_chat(row)
            and catalog is not None
            and any(
                item.id == plan.payload.harnessId
                and item.implementation.implementation_ref()
                == plan.payload.harnessImplementationRef
                and item.capabilities.integrationMode in {"native-server", "native-tui"}
                for item in catalog.snapshot.harnesses
            )
        )

    def _starting_binding(
        self,
        row: OmnigentBridgeSession,
        workflow: str,
        run: str | None,
    ) -> ChatBindingResolution:
        return ChatBindingResolution(
            state=CHAT_BINDING_STATE_STARTING,
            read_only=True,
            chat_binding_id=None,
            workflow_id=workflow,
            run_id=(row.moonmind_run_id or run),
            step_execution_id=row.step_execution_id,
            logical_step_id=_chat_binding_logical_step_id(row),
            capabilities={},
            unavailable_reason=None,
        )

    def _unavailable_binding(
        self,
        workflow: str,
        run: str | None,
        reason: str,
    ) -> ChatBindingResolution:
        return ChatBindingResolution(
            state=CHAT_BINDING_STATE_UNAVAILABLE,
            read_only=True,
            chat_binding_id=None,
            workflow_id=workflow,
            run_id=run,
            step_execution_id=None,
            logical_step_id=None,
            capabilities={},
            unavailable_reason=reason,
        )

    async def attach_session(
        self, idempotency_key: str, session_id: str
    ) -> OmnigentBridgeSession:
        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            if row.omnigent_session_id and row.omnigent_session_id != session_id:
                raise OmnigentIdempotencyError(
                    "idempotency key already maps to a different Omnigent session"
                )
            row.omnigent_session_id = session_id
            if row.host_lease_ref:
                from api_service.db.models import OmnigentOAuthHostLeaseRecord

                host_lease = await session.get(
                    OmnigentOAuthHostLeaseRecord, row.host_lease_ref
                )
                if host_lease is not None:
                    host_lease.omnigent_session_id = session_id
                    host_lease.bridge_session_id = row.bridge_session_id
                    if row.omnigent_host_id:
                        host_lease.omnigent_host_id = row.omnigent_host_id
            if row.status == STATUS_DECLARED:
                row.status = STATUS_CREATING
            await session.commit()
            await session.refresh(row)
            row = _detached(session, row)
        runtime = (row.metadata_ or {}).get("runtimeAuthority")
        if runtime and runtime.get("canonicalSessionId"):
            from moonmind.omnigent.control_plane.turn_commands import (
                CanonicalTurnCommandService,
            )

            # The initial turn already owns this canonical session. Attach at
            # creation, before native messages can reach its shared command gate.
            await CanonicalTurnCommandService(
                self._control_plane_store
            ).attach_provider_session(
                session_id=runtime["canonicalSessionId"],
                provider_session_ref=session_id,
                fencing_generation=runtime["canonicalFencingGeneration"],
            )
        return row

    async def record_session_created(
        self,
        idempotency_key: str,
        *,
        session_id: str,
        agent_id: str | None = None,
        endpoint_ref: str | None = None,
        capabilities: dict[str, bool] | None = None,
        session_status: str | None = None,
        session_snapshot: Mapping[str, Any] | None = None,
    ) -> OmnigentBridgeSession:
        """Emit ``session.created`` into the durable bridge event journal.

        MM-1155 (source: MM-1140): proxy-mode Session API Facade persistence
        (OmnigentBridge.md §8.2 step 6). The append is idempotent so a
        create/attach retry under the same idempotency key does not duplicate
        the event; the journal is carried on the canonical bridge session row
        metadata.
        """

        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            metadata = dict(row.metadata_ or {})
            journal = [
                entry
                for entry in (metadata.get(BRIDGE_EVENT_JOURNAL_KEY) or [])
                if isinstance(entry, dict)
            ]
            prior_created_events = [
                entry
                for entry in journal
                if entry.get("type") == SESSION_CREATED_EVENT_TYPE
            ]
            already_recorded = any(
                str(entry.get("omnigentSessionId") or "") == session_id
                for entry in prior_created_events
            )
            changed = False
            if session_status:
                observed_status = coalesce_bridge_status(session_status)
                if row.status != observed_status:
                    # A retryable Activity timeout can terminalize the attempt
                    # while the provider session remains alive. The fresh
                    # provider snapshot is the authority for reactivating that
                    # same durable binding; a truly terminal snapshot remains
                    # terminal through normal coalescence.
                    row.status = observed_status
                    changed = True
            # MoonLadderStudios/MoonMind#3633: allocate the opaque chat-binding
            # id only after the durable Workflow-to-provider session binding
            # exists (§8.2 step 7). ``session.created`` runs on both the create
            # and reuse paths after the provider session id is attached, so this
            # is the retry-safe, idempotent allocation point: it fires once and a
            # replayed create/attach under the same key reuses the existing id.
            if session_id and not row.chat_binding_id:
                row.chat_binding_id = _generate_chat_binding_id()
                changed = True
            previous_authority = dict(metadata.get("capabilityAuthority") or {})
            native_protocol = False
            snapshot_authority_fresh = (
                not metadata.get("runtimeAuthority")
                or previous_authority.get("fresh") is True
            )
            if session_snapshot is not None and metadata.get("runtimeAuthority"):
                await self.refresh_chat_runtime_authority(row)
                launch = dict(row.effective_launch_snapshot_json or {})
                snapshot_authority_fresh = bool(
                    getattr(row, "_chat_runtime_authority_fresh", False)
                    and session_snapshot.get("id") == session_id
                    and session_snapshot.get("host_id") == row.omnigent_host_id
                    and session_snapshot.get("harness") == launch.get("harness")
                    and all(
                        isinstance(session_snapshot[key], dict)
                        for key in ("capabilities", "interventionCapabilities")
                        if key in session_snapshot
                    )
                )
                native_protocol = bool(
                    snapshot_authority_fresh
                    and getattr(row, "_chat_native_protocol_attested", False)
                    and "capabilities" not in session_snapshot
                    and "interventionCapabilities" not in session_snapshot
                )
            if capabilities is not None:
                metadata["interventionCapabilities"] = capabilities
            if capabilities is not None or previous_authority or native_protocol:
                from moonmind.omnigent.effective_capabilities import (
                    adapt_provider_capabilities,
                )

                canonical_upstream = (
                    adapt_provider_capabilities(capabilities)
                    if capabilities is not None
                    else dict(previous_authority.get("upstream") or {})
                    if previous_authority
                    else adapt_provider_capabilities(
                        None, native_session_protocol=native_protocol
                    )
                )
                launch = dict(row.effective_launch_snapshot_json or {})
                # Each intersection layer comes from its own immutable launch
                # evidence.  Never clone the provider-reported map into policy
                # or profile authority merely because the names overlap.
                profile_capabilities = dict(launch.get("agentProfileCapabilities") or {})
                launch_capabilities = dict(launch.get("capabilities") or {})
                previous_state = dict(previous_authority.get("state") or {})
                previous_session_id = str(
                    previous_authority.get("providerSessionId")
                    or (
                        prior_created_events[-1].get("omnigentSessionId")
                        if prior_created_events
                        else ""
                    )
                    or ""
                )
                try:
                    previous_epoch = max(int(previous_state.get("sessionEpoch") or 0), 0)
                except (TypeError, ValueError):
                    previous_epoch = 0
                replacing_session = bool(
                    previous_session_id and previous_session_id != session_id
                )
                if replacing_session:
                    state = {
                        "sessionEpoch": previous_epoch + 1,
                        "activeTurnId": None,
                        "elicitationId": None,
                        "capabilities": dict(launch.get("sessionStateCapabilities") or {}),
                    }
                elif previous_state:
                    # A retry/reuse of the same provider session must not erase
                    # active-turn or elicitation state already synchronized by
                    # append_events(). Refresh only the immutable state policy.
                    state = previous_state
                    state["capabilities"] = dict(
                        launch.get("sessionStateCapabilities")
                        or state.get("capabilities")
                        or {}
                    )
                    state["sessionEpoch"] = previous_epoch or 1
                else:
                    state = {
                        "sessionEpoch": 1,
                        "activeTurnId": None,
                        "elicitationId": None,
                        "capabilities": dict(launch.get("sessionStateCapabilities") or {}),
                    }
                if metadata.get("runtimeAuthority"):
                    # A stable binding cannot replace its provider session; its
                    # durable fence is this session's epoch, including retries.
                    state["sessionEpoch"] = metadata["runtimeAuthority"][
                        "fencingGeneration"
                    ]
                metadata["capabilityAuthority"] = {
                    "schemaVersion": "moonmind.omnigent.capability-authority.v1",
                    "fresh": snapshot_authority_fresh,
                    "providerProfileGeneration": row.credential_generation,
                    "providerSessionId": session_id,
                    "upstream": canonical_upstream,
                    "agentProfile": profile_capabilities,
                    "launchPolicy": launch_capabilities,
                    "state": state,
                }
                changed = True
            if not already_recorded:
                journal.append(
                    {
                        "type": SESSION_CREATED_EVENT_TYPE,
                        "sequence": len(journal) + 1,
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "omnigentSessionId": session_id,
                        "omnigentAgentId": agent_id,
                        "endpointRef": endpoint_ref,
                    }
                )
                metadata[BRIDGE_EVENT_JOURNAL_KEY] = journal
                changed = True
            if changed:
                row.metadata_ = metadata
                await session.commit()
                await session.refresh(row)
            return _detached(session, row)

    async def record_capture_receipt(
        self,
        bridge_session_id: str,
        receipt: CaptureReceipt,
        *,
        diagnostics_ref: str = "",
        resource_projection: Mapping[str, Any] | None = None,
    ) -> None:
        """Commit what a harvest saved, with its evidence refs when complete."""

        async with self._session_factory() as session:
            row = (
                await session.scalars(
                    select(OmnigentBridgeSession)
                    .where(OmnigentBridgeSession.bridge_session_id == bridge_session_id)
                    .with_for_update()
                )
            ).one()
            if row.omnigent_session_id != receipt.session_id:
                raise OmnigentIdempotencyError("provider session is not bridge-bound")
            _set_capture_receipt(row, receipt)
            if receipt.complete:
                row.capture_manifest_ref = receipt.capture_manifest_ref
                row.final_snapshot_ref = receipt.final_snapshot_ref
                row.diagnostics_ref = diagnostics_ref or row.diagnostics_ref
                row.terminal_refs = {
                    **(row.terminal_refs or {}),
                    "resourceProjection": dict(resource_projection or {}),
                }
            await session.commit()

    async def get_capture_receipt(
        self, session_id: str
    ) -> tuple[set[str], CaptureReceipt] | None:
        """Return a provider session's newest receipt and its owner workflows.

        Continuation turns share one provider session across several rows.
        """

        async with self._session_factory() as session:
            rows = await _provider_session_rows(session, session_id)
            newest = _newest_capture_receipt(rows, session_id)
            if newest is None:
                return None
            return {row.moonmind_workflow_id for row in rows}, newest[1]

    async def request_provider_session_deletion(self, receipt: CaptureReceipt) -> bool:
        """Record that a deletion is about to be sent, unless ``receipt`` is stale."""

        async with self._session_factory() as session:
            newest = _newest_capture_receipt(
                await _provider_session_rows(session, receipt.session_id, lock=True),
                receipt.session_id,
            )
            if newest is None or newest[1].captured_at != receipt.captured_at:
                return False
            row, current = newest
            if current.deletion_requested_at is None:
                _set_capture_receipt(
                    row,
                    current.model_copy(
                        update={"deletion_requested_at": datetime.now(tz=UTC)}
                    ),
                )
                await session.commit()
            return True

    async def list_unconfirmed_session_deletions(
        self, *, requested_after: datetime, limit: int = 100
    ) -> list[str]:
        """Return sessions whose requested deletion was never confirmed."""

        requested_at = OmnigentBridgeSession.metadata_[
            (CAPTURE_RECEIPT_KEY, "deletionRequestedAt")
        ].as_string()
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(OmnigentBridgeSession)
                .where(
                    OmnigentBridgeSession.omnigent_session_id.is_not(None),
                    OmnigentBridgeSession.updated_at >= requested_after,
                    requested_at.is_not(None),
                )
                .order_by(OmnigentBridgeSession.updated_at)
                .limit(limit)
            )
            session_ids: dict[str, None] = {}
            for row in rows:
                receipt = _capture_receipt(row)
                if (
                    receipt is not None
                    and receipt.session_id == row.omnigent_session_id
                    and receipt.deletion_requested_at is not None
                    and receipt.deletion_requested_at >= requested_after
                ):
                    session_ids[receipt.session_id] = None
            return list(session_ids)

    async def record_provider_session_deleted(
        self,
        session_id: str,
        *,
        final_snapshot_ref: str | None = None,
        capture_manifest_ref: str | None = None,
    ) -> None:
        """Clear a deleted provider binding so create retries cannot reuse it.

        Chat reads history from the newest row sharing the session, so every
        row gets the capture that replaced the provider's copy. A row that was
        still open can no longer receive its own ending, so it ends here and its
        saved history resolves as ended.
        """

        async with self._session_factory() as session:
            rows = await _provider_session_rows(session, session_id, lock=True)
            deleted_at = datetime.now(tz=UTC).isoformat()
            for row in rows:
                row.metadata_ = {
                    **(row.metadata_ or {}),
                    PROVIDER_SESSION_DELETED_KEY: deleted_at,
                }
                row.omnigent_session_id = None
                row.final_snapshot_ref = final_snapshot_ref or row.final_snapshot_ref
                row.capture_manifest_ref = (
                    capture_manifest_ref or row.capture_manifest_ref
                )
                if row.status not in _TERMINAL_STATUSES:
                    row.status = coalesce_bridge_status("canceled")
            await session.commit()

    async def mark_prepared(
        self, idempotency_key: str, *, digest: str, marker: str
    ) -> OmnigentBridgeSession:
        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            if row.first_message_digest and row.first_message_digest != digest:
                raise OmnigentDigestMismatchError(
                    "idempotencyKey reused with a different first-message digest"
                )
            if row.first_message_state == FIRST_MESSAGE_NOT_PREPARED:
                row.first_message_state = FIRST_MESSAGE_PREPARED
            row.first_message_digest = digest
            row.first_message_marker = marker
            lifecycle_state = (
                (row.metadata_ or {}).get(EMBEDDED_LIFECYCLE_KEY) or {}
            ).get("state")
            if row.omnigent_endpoint_ref == "embedded" and lifecycle_state in {
                "runner_tunnel_waiting",
                "runner_tunnel_ready",
                "first_message_prepared",
            }:
                _advance_embedded_lifecycle(
                    row, "first_message_prepared", code="first_message_digest_persisted"
                )
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def record_first_message_item_frontier(
        self,
        idempotency_key: str,
        *,
        item_ids: Sequence[str],
    ) -> OmnigentBridgeSession:
        """Persist the bounded pre-dispatch item frontier exactly once."""

        normalized = sorted(
            {str(item_id).strip() for item_id in item_ids if str(item_id).strip()}
        )
        if len(normalized) > 256:
            raise ValueError("pre-dispatch item frontier exceeds 256 items")
        if any(len(item_id) > 255 for item_id in normalized):
            raise ValueError("pre-dispatch item frontier contains an oversized item id")
        if len(json.dumps(normalized).encode("utf-8")) > 32_768:
            raise ValueError("pre-dispatch item frontier exceeds the 32 KiB limit")

        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            metadata = dict(row.metadata_ or {})
            existing = metadata.get(FIRST_MESSAGE_ITEM_FRONTIER_KEY)
            if existing is not None:
                if existing != normalized:
                    raise OmnigentIdempotencyError(
                        "pre-dispatch item frontier changed after persistence"
                    )
            else:
                if row.first_message_state not in {
                    FIRST_MESSAGE_NOT_PREPARED,
                    FIRST_MESSAGE_PREPARED,
                }:
                    raise OmnigentIdempotencyError(
                        "pre-dispatch item frontier cannot be recorded after posting"
                    )
                metadata[FIRST_MESSAGE_ITEM_FRONTIER_KEY] = normalized
                row.metadata_ = metadata
                await session.commit()
                await session.refresh(row)
            return _detached(session, row)

    async def record_initial_context(
        self,
        idempotency_key: str,
        *,
        evidence: dict[str, Any],
    ) -> OmnigentBridgeSession:
        """Persist bounded initial-retrieval evidence before message commitment."""

        allowed_keys = {
            "state",
            "contextPackRef",
            "contextPackDigest",
            "queryDigest",
            "queryPreview",
            "transport",
            "resultCount",
            "sources",
            "collections",
            "scope",
            "budgets",
            "usage",
            "overlay",
            "embeddingConfigRef",
            "durationMs",
            "failureClass",
            "truncated",
            "mode",
            "reason",
            "initiationMode",
            "durabilityAuthority",
            "required",
            "preparedMessageDigest",
            "preparedMessageRef",
            "firstMessageConsumedContextRef",
            "firstMessageDigest",
        }
        unknown = set(evidence) - allowed_keys
        if unknown:
            raise ValueError(
                "initial retrieval evidence contains unsupported fields: "
                f"{sorted(unknown)}"
            )
        if len(json.dumps(evidence, default=str).encode("utf-8")) > 16_384:
            raise ValueError(
                "initial retrieval evidence exceeds the 16 KiB durable limit"
            )

        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            if row.first_message_state != FIRST_MESSAGE_NOT_PREPARED:
                existing = dict((row.metadata_ or {}).get("initialRetrieval") or {})
                if existing != evidence:
                    raise OmnigentDigestMismatchError(
                        "initial retrieval changed after first-message preparation"
                    )
            else:
                metadata = dict(row.metadata_ or {})
                metadata["initialRetrieval"] = redact_sensitive_payload(evidence)
                row.metadata_ = metadata
                await session.commit()
                await session.refresh(row)
            detached = _detached(session, row)

        retrieval_state = str(evidence.get("state") or "unknown")[:32]
        retrieval_mode = str(evidence.get("mode") or "unknown")[:64]
        retrieval_reason = str(evidence.get("reason") or "")[:256]
        failure_class = str(evidence.get("failureClass") or "").strip() or None
        context_pack_ref = str(evidence.get("contextPackRef") or "").strip() or None
        await self.record_lifecycle_event(
            idempotency_key,
            event_type="initial_retrieval",
            event_identity="initial_retrieval",
            code=f"initial_retrieval_{retrieval_state}",
            summary=(
                f"Initial retrieval {retrieval_state}"
                + (f": {retrieval_reason}" if retrieval_reason else "")
            ),
            failure_class=failure_class,
            diagnostics_ref=context_pack_ref,
            metadata={
                "retrievalState": retrieval_state,
                "retrievalMode": retrieval_mode,
                "retrievalReason": retrieval_reason,
            },
        )
        return detached

    async def mark_posting(self, idempotency_key: str) -> OmnigentBridgeSession:
        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            row.first_message_state = FIRST_MESSAGE_POSTING
            row.first_message_post_attempted_at = datetime.now(tz=UTC)
            if row.status in _LIFECYCLE_STATUSES:
                row.status = STATUS_ACTIVE
            if row.omnigent_endpoint_ref == "embedded":
                _advance_embedded_lifecycle(
                    row,
                    "first_message_posting",
                    code="first_message_side_effect_started",
                )
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def mark_posted(
        self,
        idempotency_key: str,
        *,
        response: dict[str, Any] | None = None,
        item_id: str | None = None,
    ) -> OmnigentBridgeSession:
        async with self._session_factory() as session:
            row = await self._require(session, idempotency_key)
            row.first_message_state = FIRST_MESSAGE_POSTED
            row.first_message_posted_at = datetime.now(tz=UTC)
            response = response or {}
            row.first_message_pending_id = _string_or_none(response.get("pending_id"))
            row.first_message_item_id = item_id or _string_or_none(
                response.get("item_id")
            )
            if row.status in _LIFECYCLE_STATUSES:
                row.status = STATUS_ACTIVE
            if row.omnigent_endpoint_ref == "embedded":
                _advance_embedded_lifecycle(
                    row, "first_message_posted", code="first_message_response_persisted"
                )
                _advance_embedded_lifecycle(
                    row, "running", code="first_message_delivery_complete"
                )
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def mark_terminal(
        self,
        idempotency_key: str,
        *,
        status: str,
        terminal_refs: dict[str, Any] | None = None,
        capture_receipt: CaptureReceipt | None = None,
    ) -> OmnigentBridgeSession:
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.idempotency_key == idempotency_key)
                .with_for_update()
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                raise OmnigentIdempotencyError("missing Omnigent bridge session row")
            _assert_journal_delivery(row)
            terminal_normalized_ref = None
            replaced_normalized_refs: set[str] = set()
            row.status = coalesce_bridge_status(status)
            row.first_message_state = FIRST_MESSAGE_TERMINAL
            if row.omnigent_endpoint_ref == "embedded":
                lifecycle_state = (
                    "stopped" if row.status in {"completed", "canceled"} else "failed"
                )
                _advance_embedded_lifecycle(
                    row, lifecycle_state, code=f"terminal_{row.status}"
                )
            if terminal_refs:
                safe_terminal_refs = redact_sensitive_payload(terminal_refs)
                if not isinstance(safe_terminal_refs, dict):
                    raise OmnigentIdempotencyError("invalid terminal evidence payload")
                row.terminal_refs = safe_terminal_refs
                # Keep the first-class evidence ref columns in sync with the
                # capture bundle instead of leaving them NULL for post-migration
                # rows (§7.1); the JSON ``terminal_refs`` blob is preserved as-is.
                canonical_refs = _canonical_ref_columns(safe_terminal_refs)
                terminal_normalized_ref = canonical_refs.get("normalized_events_ref")
                if terminal_normalized_ref:
                    replaced_normalized_refs = {
                        ref
                        for ref in (
                            row.normalized_events_ref,
                            *(
                                chunk.get("normalized")
                                for chunk in (row.metadata_ or {}).get(
                                    SEALED_JOURNAL_CHUNKS_KEY, []
                                )
                            ),
                        )
                        if ref
                    }
                    for ref in tuple(replaced_normalized_refs):
                        if artifact_id := _journal_artifact_id(ref):
                            replaced_normalized_refs.update(
                                (artifact_id, f"artifact:{artifact_id}")
                            )
                for column, value in canonical_refs.items():
                    setattr(row, column, value)
                if {"raw_events_ref", "normalized_events_ref"} <= set(canonical_refs):
                    # The capture bundle's journals hold the complete history.
                    if JOURNAL_TAIL_KEY in (row.metadata_ or {}):
                        for start, end in await _journal_windows(
                            session, row.bridge_session_id
                        ) or [(0, None)]:
                            await _seal_batches(
                                session,
                                row,
                                await _journal_batches(
                                    session,
                                    row.bridge_session_id,
                                    start=start,
                                    end=end,
                                ),
                                terminal_normalized_ref,
                            )
                    row_metadata = dict(row.metadata_ or {})
                    if row_metadata.pop(SEALED_JOURNAL_CHUNKS_KEY, None) is not None:
                        row.metadata_ = row_metadata
            if terminal_normalized_ref:
                # Live ingestion already indexed this turn. Preserve event IDs,
                # order, lifecycle rows and prior-attempt evidence at capture.
                await session.execute(
                    update(OmnigentBridgeSessionEvent)
                    .where(
                        OmnigentBridgeSessionEvent.bridge_session_id
                        == row.bridge_session_id,
                        OmnigentBridgeSessionEvent.direction != "moonmind_system",
                        OmnigentBridgeSessionEvent.artifact_ref.in_(
                            replaced_normalized_refs
                        ),
                    )
                    .values(artifact_ref=terminal_normalized_ref)
                )
            if capture_receipt is not None:
                _set_capture_receipt(row, capture_receipt)
            await session.commit()
            await session.refresh(row)
            return _detached(session, row)

    async def list_events(
        self, bridge_session_id: str
    ) -> list[OmnigentBridgeSessionEvent]:
        """Return the ordered event index for one bridge session."""

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSessionEvent)
                .where(
                    OmnigentBridgeSessionEvent.bridge_session_id == bridge_session_id
                )
                .order_by(OmnigentBridgeSessionEvent.sequence)
            )
            rows = list(result.scalars().all())
            for row in rows:
                session.expunge(row)
            return rows

    async def list_recent_event_kinds(
        self, bridge_session_id: str, *, limit: int
    ) -> list[BridgeEventKind]:
        """Return the kinds of the newest ``limit`` events, oldest first.

        Only the frame's conversation and the visibility flag are read from
        each row's metadata, not the frame itself.
        """

        event = OmnigentBridgeSessionEvent
        conversation = event.metadata_["nativeFrame"]["conversation_id"].as_string()
        visible = event.metadata_["moonmind"]["workflowChatVisible"].as_boolean()
        async with self._session_factory() as session:
            result = await session.execute(
                select(
                    event.sequence,
                    event.event_type,
                    event.normalized_status,
                    conversation,
                    visible,
                )
                .where(event.bridge_session_id == bridge_session_id)
                .order_by(event.sequence.desc())
                .limit(limit)
            )
            return [
                BridgeEventKind(
                    int(sequence),
                    str(event_type or ""),
                    status,
                    conversation_id,
                    chat_visible is not False,
                )
                for (
                    sequence,
                    event_type,
                    status,
                    conversation_id,
                    chat_visible,
                ) in reversed(result.all())
            ]

    async def latest_stream_cursor(self, bridge_session_id: str) -> int:
        """Return the highest provider stream position in the event index."""

        event = OmnigentBridgeSessionEvent
        cursor = event.metadata_["reconciliation"]["streamCursor"].as_integer()
        async with self._session_factory() as session:
            return int(
                await session.scalar(
                    select(func.max(cursor)).where(
                        event.bridge_session_id == bridge_session_id
                    )
                )
                or 0
            )

    async def list_event_page(
        self, bridge_session_id: str, *, after: int = 0, limit: int = 100
    ) -> BridgeEventPage:
        """Read at most ``limit`` events after a durable sequence cursor.

        The extra row establishes ``has_more`` without loading the remaining
        history. Min/max are scalar index queries used for retention-gap and
        terminal-drain decisions; the session status comes with them, so a
        quiet poll is one statement and the page read runs only when the
        journal has moved past the cursor.
        """

        async with self._session_factory() as session:
            earliest, latest, session_status = await _journal_position(
                session, bridge_session_id
            )
            rows: list[OmnigentBridgeSessionEvent] = []
            if latest > after:
                result = await session.execute(
                    select(OmnigentBridgeSessionEvent)
                    .where(
                        OmnigentBridgeSessionEvent.bridge_session_id
                        == bridge_session_id,
                        OmnigentBridgeSessionEvent.sequence > after,
                    )
                    .order_by(OmnigentBridgeSessionEvent.sequence)
                    .limit(limit + 1)
                )
                rows = list(result.scalars().all())
            has_more = len(rows) > limit
            rows = rows[:limit]
            for row in rows:
                session.expunge(row)
            return BridgeEventPage(rows, has_more, latest, earliest, session_status)

    async def list_event_tail_page(
        self, bridge_session_id: str, *, before: int | None = None, limit: int = 100
    ) -> BridgeEventPage:
        """Read the newest ``limit`` events, oldest first, optionally below ``before``.

        A viewer shows recent history without reading the whole journal, then
        walks back one page at a time. ``has_more`` keeps its forward meaning:
        newer events than this page exist.
        """

        async with self._session_factory() as session:
            earliest, latest, session_status = await _journal_position(
                session, bridge_session_id
            )
            query = select(OmnigentBridgeSessionEvent).where(
                OmnigentBridgeSessionEvent.bridge_session_id == bridge_session_id
            )
            if before is not None:
                query = query.where(OmnigentBridgeSessionEvent.sequence < before)
            result = await session.execute(
                query.order_by(OmnigentBridgeSessionEvent.sequence.desc()).limit(limit)
            )
            rows = list(reversed(result.scalars().all()))
            for row in rows:
                session.expunge(row)
            if rows:
                delivered = rows[-1].sequence
            else:
                delivered = before - 1 if before is not None else latest
            return BridgeEventPage(
                rows, delivered < latest, latest, earliest, session_status
            )

    async def append_events(
        self,
        bridge_session_id: str,
        events: Sequence[dict[str, Any]],
    ) -> list[OmnigentBridgeSessionEvent]:
        """Append normalized events to one bridge session's event index.

        Used by the embedded host-facing protocol facade so proxy and embedded
        modes feed the same MoonMind-facing session/event projection (§19.10).
        """

        key = (bridge_session_id or "").strip()
        if not key:
            raise OmnigentIdempotencyError("missing Omnigent bridge session id")
        if not events:
            return []
        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.bridge_session_id == key)
                .with_for_update()
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                raise OmnigentIdempotencyError("missing Omnigent bridge session row")
            _assert_journal_delivery(row)
            dedup_keys = [_event_deduplication_key(event) for event in events]
            existing_result = await session.execute(
                select(OmnigentBridgeSessionEvent.deduplication_key).where(
                    OmnigentBridgeSessionEvent.bridge_session_id == key,
                    OmnigentBridgeSessionEvent.deduplication_key.in_(dedup_keys),
                )
            )
            existing = set(existing_result.scalars().all())
            # A reconnect can replay the same provider frame more than once in
            # a single received batch.  Deduplicate both against committed rows
            # and earlier entries in this batch before assigning sequences.
            seen = set(existing)
            pending: list[tuple[dict[str, Any], str]] = []
            for event, dedup_key in zip(events, dedup_keys, strict=True):
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                pending.append((event, dedup_key))
            if not pending:
                return []
            max_sequence_result = await session.execute(
                select(func.max(OmnigentBridgeSessionEvent.sequence)).where(
                    OmnigentBridgeSessionEvent.bridge_session_id == key
                )
            )
            next_sequence = int(max_sequence_result.scalar() or 0) + 1
            prepared_events: list[dict[str, Any]] = []
            for offset, (event, dedup_key) in enumerate(pending):
                prepared = redact_raw_events([dict(event)])[0]
                prepared["sequence"] = next_sequence + offset
                prepared["deduplicationKey"] = dedup_key
                prepared_events.append(prepared)
            # A journal can rotate between publication and this append. Bind
            # delayed index rows to the complete prefix that still contains
            # their evidence, under the same session lock used by reclamation.
            current_id = _journal_artifact_id(row.normalized_events_ref)
            if current_id is not None and any(
                event.get("artifactRef") for event in prepared_events
            ):
                from api_service.db.models import (
                    TemporalArtifact,
                    TemporalArtifactStatus,
                )

                artifact_ids = {current_id}
                artifact_ids.update(
                    artifact_id
                    for event in prepared_events
                    if (artifact_id := _journal_artifact_id(event.get("artifactRef")))
                )
                artifacts = {
                    artifact.artifact_id: artifact
                    for artifact in await session.scalars(
                        select(TemporalArtifact).where(
                            TemporalArtifact.artifact_id.in_(artifact_ids)
                        )
                    )
                }
                current = artifacts.get(current_id)
                current_prefix = _journal_prefix(current) if current else None
                if current_prefix and current.status is TemporalArtifactStatus.COMPLETE:
                    for event in prepared_events:
                        previous = artifacts.get(
                            _journal_artifact_id(event.get("artifactRef"))
                        )
                        prefix = _journal_prefix(previous) if previous else None
                        if (
                            prefix
                            and prefix[0] == current_prefix[0]
                            and prefix[1] < current_prefix[1]
                        ):
                            event["artifactRef"] = row.normalized_events_ref
            rows = _build_event_rows(key, prepared_events)
            for event_row in rows:
                session.add(event_row)
            next_status = None
            for event in prepared_events:
                normalized = _string_or_none(event.get("normalizedStatus"))
                if normalized is None:
                    continue
                coalesced = coalesce_bridge_status(normalized)
                if (
                    coalesced in _TERMINAL_STATUSES
                    and str(event.get("type") or event.get("eventType") or "")
                    in TURN_TERMINAL_EVENT_TYPES
                ):
                    # A turn's outcome does not end the session: the agent may
                    # run more turns, and treating the session as ended makes
                    # Workflow Chat read-only while it works. The session's
                    # owner records its terminal state through mark_terminal.
                    continue
                if (
                    next_status in _TERMINAL_STATUSES
                    and coalesced not in _TERMINAL_STATUSES
                ):
                    continue
                next_status = coalesced
            if next_status is not None and not (
                row.status in _TERMINAL_STATUSES
                and next_status not in _TERMINAL_STATUSES
            ):
                row.status = next_status
            # Keep compare-and-set authority synchronized with the normalized
            # provider event journal.  Requests can then bind to the exact live
            # turn/elicitation instead of comparing against creation-time nulls.
            row_metadata = dict(row.metadata_ or {})
            capability_authority = dict(row_metadata.get("capabilityAuthority") or {})
            authority_state = dict(capability_authority.get("state") or {})
            for event in prepared_events:
                event_type = str(event.get("type") or event.get("eventType") or "")
                turn_id = _string_or_none(
                    event.get("turnId") or event.get("responseId")
                )
                elicitation_id = _string_or_none(
                    event.get("elicitationId") or event.get("requestId")
                )
                if (
                    event_type
                    in {"response.created", "response.started", "turn.started"}
                    and turn_id
                ):
                    authority_state["activeTurnId"] = turn_id
                elif event_type in {
                    "response.completed",
                    "response.failed",
                    "turn.completed",
                }:
                    authority_state["activeTurnId"] = None
                if (
                    event_type
                    in {"response.elicitation_request", "elicitation_request"}
                    and elicitation_id
                ):
                    authority_state["elicitationId"] = elicitation_id
                elif event_type in {"elicitation.resolved", "elicitation.cancelled"}:
                    authority_state["elicitationId"] = None
            if capability_authority:
                capability_authority["state"] = authority_state
                row_metadata["capabilityAuthority"] = capability_authority
                row.metadata_ = row_metadata
            # Every index field is supplied by _build_event_rows. Detach the
            # flushed inserts before commit expires them, avoiding a read per row.
            await session.flush()
            for event_row in rows:
                session.expunge(event_row)
            await session.commit()
            return rows

    async def claim_journal_delivery(
        self, bridge_session_id: str
    ) -> OmnigentBridgeSession:
        """Fence a timed-out delivery before a successor restores the journal.

        Temporal can admit the next Activity before cancellation reaches its
        predecessor. The server-issued scheduling timestamp orders deliveries
        even when both Activity attempt numbers are one.
        """
        owner = activity_ownership.journal_delivery_identity()
        async with self._session_factory() as session:
            row = await session.get(
                OmnigentBridgeSession, bridge_session_id, with_for_update=True
            )
            if row is None:
                raise OmnigentIdempotencyError("Missing Omnigent bridge session")
            if owner is not None:
                metadata = dict(row.metadata_ or {})
                existing = metadata.get(JOURNAL_DELIVERY_KEY)
                if existing is not None and existing != owner:
                    if (owner["scheduledAt"], owner["attempt"]) <= (
                        existing["scheduledAt"], existing["attempt"]
                    ):
                        activity_ownership.revoke_journal_delivery()
                if existing != owner:
                    metadata[JOURNAL_DELIVERY_KEY] = owner
                    row.metadata_ = metadata
                    await session.commit()
                    await session.refresh(row)
            return _detached(session, row)

    async def assert_journal_delivery(self, bridge_session_id: str) -> None:
        if activity_ownership.journal_delivery_identity() is None:
            return
        async with self._session_factory() as session:
            row = await session.get(OmnigentBridgeSession, bridge_session_id)
            if row is None:
                raise OmnigentIdempotencyError("Missing Omnigent bridge session")
            _assert_journal_delivery(row)

    async def stage_journal_batch(
        self, bridge_session_id: str, batch: JournalBatch, *, previous_ref: str | None
    ) -> None:
        """Commit only the new redacted bytes, before indexing their events."""
        async with self._session_factory() as session:
            row = await session.get(
                OmnigentBridgeSession, bridge_session_id, with_for_update=True
            )
            if row is None:
                raise OmnigentIdempotencyError("Missing Omnigent bridge session")
            _assert_journal_delivery(row)
            if row.normalized_events_ref != previous_ref:
                raise OmnigentIdempotencyError("Journal advanced before batch commit")
            existing = await session.get(
                OmnigentJournalBatch, (bridge_session_id, batch.start)
            )
            if existing is not None:
                if (existing.raw_jsonl, existing.normalized_jsonl) != (
                    batch.raw,
                    batch.normalized,
                ):
                    raise OmnigentIdempotencyError(
                        "Journal batch conflicts with staged evidence"
                    )
                # The prior commit may have succeeded without its acknowledgement.
                return
            if JOURNAL_TAIL_KEY not in (row.metadata_ or {}):
                row.metadata_ = {**(row.metadata_ or {}), JOURNAL_TAIL_KEY: batch.start}
            session.add(
                OmnigentJournalBatch(
                    bridge_session_id=bridge_session_id,
                    start_offset=batch.start,
                    raw_jsonl=batch.raw,
                    normalized_jsonl=batch.normalized,
                )
            )
            await session.commit()

    async def journal_windows(
        self, bridge_session_id: str
    ) -> list[tuple[int, int | None]]:
        """Return the offset ranges in which to read the unsealed tail."""
        async with self._session_factory() as session:
            return await _journal_windows(session, bridge_session_id)

    async def read_journal_batches(
        self, bridge_session_id: str, *, start: int = 0, end: int | None = None
    ) -> list[JournalBatch]:
        """Read unsealed batches that begin in one offset range."""
        async with self._session_factory() as session:
            return await _journal_batches(
                session, bridge_session_id, start=start, end=end
            )

    async def compact_active_journals(self) -> dict[str, int]:
        """Publish legacy-readable prefixes while deployment consumers are stopped.

        The deployment owner fences producers and retention workers. This store
        remains the only journal owner: complete replacement bytes precede one
        compare-and-set transaction for refs and index locators. No lifecycle,
        dispatch identity, provider state, or saved progress is terminalized.
        """
        receipt = {"scanned": 0, "compacted": 0, "events": 0}
        async with self._session_factory() as session:
            connection = await session.connection()
            if not await connection.run_sync(
                lambda sync: inspect(sync).has_table("omnigent_bridge_sessions")
            ):
                # Preparation precedes init-db on a first installation. An
                # absent bridge schema cannot contain chunked bridge journals;
                # connection/inspection failures still propagate to the owner.
                return receipt
        bridge = OmnigentBridgeSession
        has_tail = bridge.metadata_[JOURNAL_TAIL_KEY].as_string().is_not(None)
        has_history = (
            bridge.metadata_[SEALED_JOURNAL_CHUNKS_KEY].as_string().is_not(None)
        )
        needs_compaction = or_(
            has_tail,
            and_(
                bridge.normalized_events_ref.is_not(None),
                or_(bridge.status.not_in(_TERMINAL_STATUSES), has_history),
            ),
        )
        cursor = ""
        while True:
            async with self._session_factory() as session:
                rows = list(
                    await session.scalars(
                        select(bridge.bridge_session_id)
                        .where(needs_compaction, bridge.bridge_session_id > cursor)
                        .order_by(bridge.bridge_session_id)
                        .limit(100)
                    )
                )
            if not rows:
                return receipt
            for bridge_session_id in rows:
                receipt["scanned"] += 1
                count = await self._compact_active_journal(bridge_session_id)
                if count is not None:
                    receipt["compacted"] += 1
                    receipt["events"] += count
            cursor = rows[-1]

    async def _compact_active_journal(self, bridge_session_id: str) -> int | None:
        from api_service.db.models import TemporalArtifact, TemporalArtifactStatus
        from moonmind.workflows.temporal.artifacts import ExecutionRef

        columns = load_only(
            OmnigentBridgeSession.bridge_session_id,
            OmnigentBridgeSession.status,
            OmnigentBridgeSession.moonmind_workflow_id,
            OmnigentBridgeSession.raw_events_ref,
            OmnigentBridgeSession.normalized_events_ref,
            OmnigentBridgeSession.metadata_,
        )
        async with self._session_factory() as session:
            row = await session.get(
                OmnigentBridgeSession, bridge_session_id, options=(columns,)
            )
            if row is None:
                return None
            source_status = row.status
            sealed = copy.deepcopy(
                (row.metadata_ or {}).get(SEALED_JOURNAL_CHUNKS_KEY) or []
            )
            tail_start = (row.metadata_ or {}).get(JOURNAL_TAIL_KEY)
            batches = []
            if tail_start is not None:
                batches = await _journal_batches(session, bridge_session_id)
                if not batches or batches[0].start != tail_start:
                    raise OmnigentIdempotencyError("Missing Omnigent journal tail")
            if not sealed and not batches:
                current_id = _journal_artifact_id(row.normalized_events_ref)
                if current_id is None:
                    return None
                # Only original artifact columns are needed before init-db.
                # First chunks also need their serialized locators repaired.
                metadata = await session.scalar(
                    select(TemporalArtifact.metadata_json).where(
                        TemporalArtifact.artifact_id == current_id
                    )
                )
                if not isinstance(metadata, dict):
                    raise OmnigentIdempotencyError(
                        "Current journal artifact is unavailable"
                    )
                name = _ACTIVE_JOURNAL_NAME.fullmatch(str(metadata.get("name", "")))
                if name is None or name[2] is None:
                    return None
            current = {
                "raw": row.raw_events_ref,
                "normalized": row.normalized_events_ref,
            }
            sources = [*sealed, current] if any(current.values()) or sealed else []
            artifacts = _journal_artifact_service(session)
            source_key = hashlib.sha256(
                json.dumps([bridge_session_id, sources], sort_keys=True).encode()
            ).hexdigest()
            payloads: dict[str, list[bytes]] = {"raw": [], "normalized": []}
            templates: dict[str, Any] = {}
            count = 0
            for source in sources:
                chunk_count = None
                for kind in ("raw", "normalized"):
                    artifact_id = _journal_artifact_id(source.get(kind))
                    if artifact_id is None:
                        raise OmnigentIdempotencyError(
                            "Journal compaction is missing a chunk pair"
                        )
                    artifact = await artifacts._repository.get_artifact(artifact_id)
                    prefix = _journal_prefix(artifact)
                    if (
                        prefix is None
                        or prefix[0][0] != kind
                        or (prefix[0][1] or 0) != count
                        or (chunk_count is not None and prefix[1] != chunk_count)
                    ):
                        raise OmnigentIdempotencyError(
                            "Journal compaction cannot prove contiguous history"
                        )
                    chunk_count = prefix[1]
                    links = await artifacts._repository.list_links(artifact_id)
                    authority = (
                        artifact.created_by_principal,
                        artifacts._owner_principal(artifact),
                        artifact.redaction_level,
                        artifact.encryption,
                        frozenset(
                            (
                                link.namespace,
                                link.workflow_id,
                                link.run_id,
                                link.link_type,
                            )
                            for link in links
                        ),
                        prefix[0][2],
                    )
                    if kind in templates and templates[kind]["authority"] != authority:
                        raise OmnigentIdempotencyError(
                            "Journal compaction cannot combine different evidence authorities"
                        )
                    templates[kind] = {
                        "authority": authority,
                        "principal": artifact.created_by_principal,
                        "retention_class": artifact.retention_class,
                        "redaction_level": artifact.redaction_level,
                        "encryption": artifact.encryption,
                        "metadata_json": dict(artifact.metadata_json or {}),
                        "links": [
                            ExecutionRef(
                                namespace=link.namespace,
                                workflow_id=link.workflow_id,
                                run_id=link.run_id,
                                link_type=link.link_type,
                                label=link.label,
                                created_by_activity_type=link.created_by_activity_type,
                                created_by_worker=link.created_by_worker,
                            )
                            for link in links
                        ],
                    }
                    _, payload = await artifacts.read(
                        artifact_id=artifact_id,
                        access=ArtifactAccessContext.for_execution(
                            row.moonmind_workflow_id
                        )._with_verified_inputs((artifact_id,)),
                    )
                    try:
                        entries = [
                            json.loads(line)
                            for line in payload.splitlines()
                            if line.strip()
                        ]
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise OmnigentIdempotencyError(
                            "Journal compaction found unreadable history"
                        ) from exc
                    if any(not isinstance(entry, dict) for entry in entries) or (
                        kind == "normalized" and len(entries) != chunk_count
                    ):
                        raise OmnigentIdempotencyError(
                            "Journal compaction would discard recorded events"
                        )
                    if kind == "normalized":
                        for entry in entries:
                            provider_refs = entry.get("artifactRefs")
                            if isinstance(provider_refs, dict):
                                # Old readers leave serialized artifactRef
                                # untouched. Restore its original provider
                                # projection instead of reviving transient
                                # locators from reclaimed chunk versions.
                                original = _first_artifact_ref(provider_refs)
                                if original:
                                    entry["artifactRef"] = original
                                else:
                                    entry.pop("artifactRef", None)
                        payload = "".join(
                            json.dumps(entry, sort_keys=True) + "\n"
                            for entry in entries
                        ).encode()
                    payloads[kind].append(
                        payload
                        + (b"\n" if payload and not payload.endswith(b"\n") else b"")
                    )
                count += chunk_count or 0

            if not sources:
                # A deployment can precede the very first upload. Use the
                # bridge owner, never provider payload fields, for its authority.
                from api_service.db.models import (
                    TemporalArtifactEncryption,
                    TemporalArtifactRedactionLevel,
                    TemporalArtifactRetentionClass,
                )
                from moonmind.omnigent.bridge_artifacts import (
                    _GATEWAY_PRINCIPAL,
                    TemporalOmnigentArtifactGateway,
                )

                await session.refresh(row, ["moonmind_run_id"])
                for kind in payloads:
                    link_type = f"runtime.omnigent.sse.{kind}"
                    templates[kind] = {
                        "principal": _GATEWAY_PRINCIPAL,
                        "retention_class": TemporalArtifactRetentionClass.EPHEMERAL,
                        "redaction_level": TemporalArtifactRedactionLevel.NONE,
                        "encryption": TemporalArtifactEncryption.NONE,
                        "metadata_json": {
                            "correlation_id": row.moonmind_workflow_id,
                            "link_type": link_type,
                            "artifact_type": "omnigent.generic_host_evidence",
                        },
                        "links": [
                            ExecutionRef(
                                namespace=TemporalOmnigentArtifactGateway._execution_namespace(),
                                workflow_id=row.moonmind_workflow_id,
                                run_id=row.moonmind_run_id,
                                link_type=link_type,
                            )
                        ]
                        if row.moonmind_run_id
                        else [],
                    }
            for batch in batches:
                if batch.start != count or not batch.count:
                    raise OmnigentIdempotencyError(
                        "Discontinuous Omnigent journal tail"
                    )
                payloads["raw"].append(batch.raw.encode())
                payloads["normalized"].append(batch.normalized.encode())
                count += batch.count

        replacements = {}
        for kind in ("raw", "normalized"):
            replacements[kind] = await self._publish_compacted_journal(
                template=templates[kind],
                access=ArtifactAccessContext.for_execution(row.moonmind_workflow_id),
                kind=kind,
                count=count,
                source_key=source_key,
                payload=b"".join(payloads[kind]),
                retention_days=(row.metadata_ or {}).get(JOURNAL_RETENTION_KEY),
            )
        async with self._session_factory() as session:
            row = await session.scalar(
                select(OmnigentBridgeSession)
                .options(columns)
                .where(OmnigentBridgeSession.bridge_session_id == bridge_session_id)
                .with_for_update()
            )
            if (
                row is None
                or row.status != source_status
                or (row.metadata_ or {}).get(JOURNAL_TAIL_KEY) != tail_start
                or (
                    batches
                    and await _journal_batches(session, bridge_session_id) != batches
                )
                or row.raw_events_ref != current["raw"]
                or row.normalized_events_ref != current["normalized"]
                or ((row.metadata_ or {}).get(SEALED_JOURNAL_CHUNKS_KEY) or [])
                != sealed
            ):
                raise OmnigentIdempotencyError(
                    "Journal changed during deployment compaction"
                )
            artifacts = _journal_artifact_service(session)
            for ref in replacements.values():
                artifact = await artifacts._repository.get_artifact_for_update(
                    _journal_artifact_id(ref)
                )
                if artifact.status is not TemporalArtifactStatus.COMPLETE:
                    raise OmnigentIdempotencyError(
                        "Compacted journal replacement must be complete"
                    )
            normalized_aliases = {
                alias
                for source in sources
                for alias in (
                    source["normalized"],
                    _journal_artifact_id(source["normalized"]),
                )
            }
            await session.execute(
                update(OmnigentBridgeSessionEvent)
                .where(
                    OmnigentBridgeSessionEvent.bridge_session_id == bridge_session_id,
                    OmnigentBridgeSessionEvent.direction != "moonmind_system",
                    OmnigentBridgeSessionEvent.artifact_ref.in_(normalized_aliases),
                )
                .values(artifact_ref=replacements["normalized"])
            )
            if batches:
                await _seal_batches(session, row, batches, replacements["normalized"])
            row.raw_events_ref = replacements["raw"]
            row.normalized_events_ref = replacements["normalized"]
            metadata = dict(row.metadata_ or {})
            metadata.pop(SEALED_JOURNAL_CHUNKS_KEY, None)
            row.metadata_ = metadata
            await session.commit()
        return count

    async def _publish_compacted_journal(
        self,
        *,
        template: dict[str, Any],
        access: ArtifactAccessContext,
        kind: str,
        count: int,
        source_key: str,
        payload: bytes,
        retention_days: int | None,
    ) -> str:
        from api_service.db.models import TemporalArtifact, TemporalArtifactStatus

        key = f"{source_key}:{kind}"
        # Only the store records a period, so a copy states its own.
        metadata = dict(template["metadata_json"])
        metadata.pop("retention_days", None)
        digest = hashlib.sha256(payload).hexdigest()
        async with self._session_factory() as session:
            artifacts = _journal_artifact_service(session)
            # Reconcile a complete/pending upload left by a lost command or
            # failed row commit before publishing another copy of the prefix.
            artifact = await session.scalar(
                select(TemporalArtifact)
                .where(
                    TemporalArtifact.metadata_json["journalCompactionKey"].as_string()
                    == key,
                    TemporalArtifact.sha256 == digest,
                    TemporalArtifact.created_by_principal == template["principal"],
                    TemporalArtifact.status.in_(
                        (
                            TemporalArtifactStatus.PENDING_UPLOAD,
                            TemporalArtifactStatus.COMPLETE,
                        )
                    ),
                )
                .order_by(TemporalArtifact.created_at.desc())
                .limit(1)
            )
            if artifact is None:
                artifact, _ = await artifacts.create(
                    principal=template["principal"],
                    content_type="application/x-ndjson",
                    size_bytes=len(payload),
                    sha256=digest,
                    retention_class=template["retention_class"],
                    redaction_level=template["redaction_level"],
                    encryption=template["encryption"],
                    retention_days=retention_days,
                    metadata_json={
                        **metadata,
                        "name": f"runtime.omnigent.sse.{kind}.{count:08d}.jsonl",
                        "journalCompactionKey": key,
                    },
                )
            present_links = {
                (link.namespace, link.workflow_id, link.run_id, link.link_type)
                for link in await artifacts._repository.list_links(artifact.artifact_id)
            }
            for link in template["links"]:
                if (
                    link.namespace,
                    link.workflow_id,
                    link.run_id,
                    link.link_type,
                ) not in present_links:
                    await artifacts._repository.add_link(
                        artifact_id=artifact.artifact_id, execution=link
                    )
            await artifacts._repository.commit()
            if artifact.status is TemporalArtifactStatus.COMPLETE:
                _, existing = await artifacts.read(
                    artifact_id=artifact.artifact_id,
                    access=access._with_verified_inputs((artifact.artifact_id,)),
                )
                if existing != payload:
                    raise OmnigentIdempotencyError(
                        "Compacted journal bytes differ from recorded history"
                    )
            else:
                await artifacts.write_payload_complete(
                    artifact_id=artifact.artifact_id,
                    principal=template["principal"],
                    payload=payload,
                    content_type="application/x-ndjson",
                )
            return f"artifact:{artifact.artifact_id}"

    async def attach_active_journal_refs(
        self,
        bridge_session_id: str,
        *,
        raw_ref: str,
        normalized_ref: str,
        new_chunk: bool = False,
        batches: Sequence[JournalBatch] = (),
    ) -> None:
        """Commit a complete journal pair before reclaiming superseded prefixes.

        By default the pair is a longer version of the current journal chunk and
        supersedes it. ``new_chunk`` starts the next chunk instead: the current
        pair is retained, unchanged, as the newest entry of the row's chunk
        history.
        """
        from api_service.db.models import TemporalArtifactStatus
        from moonmind.workflows.temporal.artifacts import TemporalArtifactRepository

        async with self._session_factory() as session:
            result = await session.execute(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.bridge_session_id == bridge_session_id)
                .with_for_update()
            )
            row = result.scalar_one()
            _assert_journal_delivery(row)
            previous = (row.raw_events_ref, row.normalized_events_ref)
            replacements = (raw_ref, normalized_ref)
            repository = TemporalArtifactRepository(session)
            journal_versions: list[
                tuple[str | None, str, Any | None, Any]
            ] = []
            for kind, old_ref, replacement_ref in zip(
                ("raw", "normalized"), previous, replacements, strict=True
            ):
                replacement_id = _journal_artifact_id(replacement_ref)
                if replacement_id is None:
                    journal_versions.append((old_ref, replacement_ref, None, None))
                    continue
                artifact = await repository.get_artifact_for_update(replacement_id)
                if artifact.status is not TemporalArtifactStatus.COMPLETE:
                    raise OmnigentIdempotencyError(
                        "Journal replacement must be complete"
                    )
                if batches:
                    digest = hashlib.sha256()
                    for batch in batches:
                        digest.update(
                            (batch.raw if kind == "raw" else batch.normalized).encode()
                        )
                    if artifact.sha256 != digest.hexdigest():
                        raise OmnigentIdempotencyError(
                            "Journal replacement differs from staged evidence"
                        )
                old_id = _journal_artifact_id(old_ref)
                old_artifact = (
                    await repository.get_artifact(old_id) if old_id is not None else None
                )
                journal_versions.append(
                    (old_ref, replacement_ref, old_artifact, artifact)
                )

            same_chunk_retry = new_chunk and len(journal_versions) == 2 and all(
                old_artifact is not None
                and replacement_artifact is not None
                and _journal_prefix(old_artifact)
                == _journal_prefix(replacement_artifact)
                for _, _, old_artifact, replacement_artifact in journal_versions
            )
            starts_new_chunk = new_chunk and not same_chunk_retry
            for old_ref, replacement_ref, old_artifact, artifact in journal_versions:
                old_id = _journal_artifact_id(old_ref)
                if (
                    starts_new_chunk
                    or old_id is None
                    or old_artifact is None
                    or artifact is None
                ):
                    continue
                old_prefix, new_prefix = _journal_prefix(old_artifact), _journal_prefix(
                    artifact
                )
                if not old_prefix or not new_prefix:
                    continue
                if old_prefix[0] != new_prefix[0]:
                    if old_prefix[0][1] is None and new_prefix[0][1] is None:
                        continue
                    # Replacing a different chunk would drop it from the journal.
                    raise OmnigentIdempotencyError(
                        "Journal replacement would discard verified progress"
                    )
                if new_prefix[1] < old_prefix[1]:
                    raise OmnigentIdempotencyError(
                        "Journal replacement would discard verified progress"
                    )
                if new_prefix[1] >= old_prefix[1] and old_ref != replacement_ref:
                    # Index rows locate event bodies within the chunk prefix.
                    # Advance them in the same commit as the pair, even if a
                    # pin/claim preserves the original snapshot.
                    await session.execute(
                        update(OmnigentBridgeSessionEvent)
                        .where(
                            OmnigentBridgeSessionEvent.bridge_session_id
                            == bridge_session_id,
                            OmnigentBridgeSessionEvent.artifact_ref.in_(
                                (old_ref, old_id, f"artifact:{old_id}")
                            ),
                        )
                        .values(artifact_ref=replacement_ref)
                    )
            if batches:
                await _seal_batches(session, row, batches, normalized_ref)
            if starts_new_chunk and any(previous) and previous != replacements:
                metadata = dict(row.metadata_ or {})
                metadata[SEALED_JOURNAL_CHUNKS_KEY] = [
                    *(metadata.get(SEALED_JOURNAL_CHUNKS_KEY) or []),
                    {"raw": previous[0], "normalized": previous[1]},
                ]
                row.metadata_ = metadata
            row.raw_events_ref = raw_ref
            row.normalized_events_ref = normalized_ref
            await session.commit()
        if starts_new_chunk:
            return
        for old_ref, replacement_ref in zip(previous, replacements):
            if old_ref and old_ref != replacement_ref:
                try:
                    await self._reclaim_superseded_journal(
                        bridge_session_id, old_ref, replacement_ref
                    )
                except Exception as exc:
                    # The replacement is already durable. Reporting/cleanup
                    # cannot erase it, and artifact deletion intents retain
                    # failed physical deletes for the existing sweeper.
                    logger.warning(
                        "Superseded Omnigent journal reclamation failed: artifact=%s error=%s",
                        old_ref,
                        type(exc).__name__,
                    )

    async def _reclaim_superseded_journal(
        self, bridge_session_id: str, old_ref: str, replacement_ref: str
    ) -> None:
        from api_service.db.models import (
            OmnigentObservation,
            TemporalArtifactRetentionClass,
            TemporalArtifactStatus,
        )

        old_id = _journal_artifact_id(old_ref)
        replacement_id = _journal_artifact_id(replacement_ref)
        if old_id is None or replacement_id is None:
            return
        async with self._session_factory() as session:
            await session.scalar(
                select(OmnigentBridgeSession)
                .where(OmnigentBridgeSession.bridge_session_id == bridge_session_id)
                .with_for_update()
            )
            service = _journal_artifact_service(session)
            repository = service._repository
            previous = await repository.get_artifact_for_update(old_id)
            replacement = await repository.get_artifact(replacement_id)
            old_prefix, new_prefix = _journal_prefix(previous), _journal_prefix(
                replacement
            )
            if (
                old_prefix is None
                or new_prefix is None
                or old_prefix[0] != new_prefix[0]
                or old_prefix[1] >= new_prefix[1]
                or replacement.status is not TemporalArtifactStatus.COMPLETE
                or previous.retention_class is TemporalArtifactRetentionClass.PINNED
                or await repository.get_pin(old_id) is not None
                or await repository.has_live_use_claim(old_id, now=datetime.now(UTC))
            ):
                return
            # Another canonical owner may still need this exact immutable ref.
            aliases = (old_ref, old_id, f"artifact:{old_id}")
            current_owner = await session.scalar(
                select(OmnigentBridgeSession.bridge_session_id)
                .where(
                    or_(
                        OmnigentBridgeSession.raw_events_ref.in_(aliases),
                        OmnigentBridgeSession.normalized_events_ref.in_(aliases),
                    )
                )
                .limit(1)
            )
            if current_owner is not None:
                return
            # Backfill observations are append-only evidence, rather than
            # mutable event-index locators. Preserve their exact payload refs.
            observation_owner = await session.scalar(
                select(OmnigentObservation.observation_id)
                .where(OmnigentObservation.payload_ref.in_(aliases))
                .limit(1)
            )
            if observation_owner is not None:
                return
            event_owner = await session.scalar(
                select(OmnigentBridgeSessionEvent.event_id)
                .where(OmnigentBridgeSessionEvent.artifact_ref.in_(aliases))
                .limit(1)
            )
            if event_owner is not None:
                return
            previous.metadata_json = {
                **(previous.metadata_json or {}),
                "supersededByArtifactRef": replacement_ref,
            }
            await service.soft_delete(
                artifact_id=old_id, principal="service:omnigent-journal-maintenance"
            )
            await service.hard_delete(
                artifact_id=old_id, principal="service:omnigent-journal-maintenance"
            )

    async def _get(
        self, session: AsyncSession, idempotency_key: str
    ) -> OmnigentBridgeSession | None:
        result = await session.execute(
            select(OmnigentBridgeSession).where(
                OmnigentBridgeSession.idempotency_key == idempotency_key
            )
        )
        return result.scalar_one_or_none()

    async def _require(
        self, session: AsyncSession, idempotency_key: str
    ) -> OmnigentBridgeSession:
        row = await self._get(session, idempotency_key)
        if row is None:
            raise OmnigentIdempotencyError("missing Omnigent bridge session row")
        return row


# Maps each first-class evidence ref column to the capture-bundle ref key that
# supplies it (see ``moonmind.omnigent.execute`` capture bundle metadata refs).
# ``diagnostics_ref`` is sourced from the top-level ``diagnosticsRef`` and is
# handled separately below.
_CANONICAL_REF_COLUMN_SOURCES = {
    "raw_events_ref": "rawSseStreamRef",
    "normalized_events_ref": "normalizedEventStreamRef",
    "initial_snapshot_ref": "initialSnapshotRef",
    "final_snapshot_ref": "finalSnapshotRef",
    "capture_manifest_ref": "captureManifestRef",
    "external_state_ref": "externalStateRef",
}


def _canonical_ref_columns(terminal_refs: dict[str, Any] | None) -> dict[str, str]:
    """Project capture-bundle refs onto the first-class evidence columns (§7.1).

    ``terminal_refs`` carries the capture bundle's ``metadataRefs`` map plus the
    top-level ``diagnosticsRef``. Only non-empty values are returned so a partial
    bundle never clobbers an already-populated column with ``None``.
    """

    if not terminal_refs:
        return {}
    metadata_refs = terminal_refs.get("metadataRefs") or {}
    columns: dict[str, str] = {}
    for column, source_key in _CANONICAL_REF_COLUMN_SOURCES.items():
        value = _string_or_none(metadata_refs.get(source_key))
        if value is not None:
            columns[column] = value
    diagnostics_ref = _string_or_none(terminal_refs.get("diagnosticsRef"))
    if diagnostics_ref is not None:
        columns["diagnostics_ref"] = diagnostics_ref
    return columns


async def _provider_session_rows(
    session: AsyncSession, session_id: str, *, lock: bool = False
) -> list[OmnigentBridgeSession]:
    """Return every row sharing one provider session, in a stable lock order."""

    statement = (
        select(OmnigentBridgeSession)
        .where(OmnigentBridgeSession.omnigent_session_id == session_id)
        .order_by(OmnigentBridgeSession.bridge_session_id)
    )
    return list(
        await session.scalars(statement.with_for_update() if lock else statement)
    )


def _capture_receipt(row: OmnigentBridgeSession) -> CaptureReceipt | None:
    raw = (row.metadata_ or {}).get(CAPTURE_RECEIPT_KEY)
    try:
        return CaptureReceipt.model_validate(raw) if raw else None
    except ValueError:
        logger.warning(
            "Bridge session %s has an unreadable capture receipt",
            row.bridge_session_id,
        )
        return None


def _set_capture_receipt(row: OmnigentBridgeSession, receipt: CaptureReceipt) -> None:
    """Store a receipt, keeping an earlier deletion request for its session."""

    previous = _capture_receipt(row)
    if (
        previous is not None
        and previous.session_id == receipt.session_id
        and receipt.deletion_requested_at is None
    ):
        receipt = receipt.model_copy(
            update={"deletion_requested_at": previous.deletion_requested_at}
        )
    row.metadata_ = {
        **(row.metadata_ or {}),
        CAPTURE_RECEIPT_KEY: receipt.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
    }


def _newest_capture_receipt(
    rows: Iterable[OmnigentBridgeSession], session_id: str
) -> tuple[OmnigentBridgeSession, CaptureReceipt] | None:
    """Pick the latest receipt, so an older complete one cannot hide a failure."""

    receipts = [
        (row, receipt)
        for row in rows
        if (receipt := _capture_receipt(row)) is not None
        and receipt.session_id == session_id
    ]
    return max(receipts, key=lambda item: item[1].captured_at, default=None)


def _build_event_rows(
    bridge_session_id: str, events: Iterable[dict[str, Any]]
) -> list[OmnigentBridgeSessionEvent]:
    now = datetime.now(tz=UTC)
    rows: list[OmnigentBridgeSessionEvent] = []
    for index, event in enumerate(events, start=1):
        sequence = event.get("sequence")
        rows.append(
            OmnigentBridgeSessionEvent(
                event_id=f"bse_{uuid4().hex}",
                bridge_session_id=bridge_session_id,
                sequence=int(sequence) if sequence is not None else index,
                deduplication_key=_event_deduplication_key(event),
                timestamp=now,
                direction=str(event.get("direction") or "host_to_moonmind"),
                event_type=_postgres_text(
                    str(event.get("eventType") or event.get("event_type") or "")
                ),
                # Preserve the full, non-lossy normalized status stream (§7.2):
                # do not coalesce here.
                normalized_status=_string_or_none(event.get("normalizedStatus")),
                text_preview=_postgres_text(_string_or_none(event.get("textPreview"))),
                artifact_ref=_string_or_none(event.get("artifactRef")),
                metadata_=_postgres_text(dict(event.get("metadata") or {})),
            )
        )
    return rows


def _postgres_text(value: Any) -> Any:
    """Replace NUL, which PostgreSQL text and JSONB values cannot store.

    Provider previews can carry binary tool output; the full bytes remain in
    the event journal artifact, so the index keeps a visibly lossy preview.
    """

    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, Mapping):
        return {
            _postgres_text(key): _postgres_text(item) for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_postgres_text(item) for item in value]
    return value


def _event_deduplication_key(event: dict[str, Any]) -> str:
    """Prefer explicit/provider identity, otherwise bind content to its cursor."""

    explicit = _string_or_none(event.get("deduplicationKey"))
    if explicit:
        return bounded_deduplication_key(explicit)
    metadata = event.get("metadata") or {}
    reconciliation = metadata.get("reconciliation") or {}
    provider_id = _string_or_none(reconciliation.get("providerEventId"))
    if provider_id:
        return bounded_deduplication_key(f"provider:{provider_id}")
    cursor = reconciliation.get("streamCursor") or event.get("sequence") or 0
    canonical = json.dumps(event, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return bounded_deduplication_key(f"cursor:{cursor}:{digest}")


def _workflow_id(request: AgentExecutionRequest) -> str:
    if request.step_execution is not None:
        return request.step_execution.workflow_id
    return request.correlation_id


def _run_id(request: AgentExecutionRequest) -> str | None:
    if request.step_execution is not None:
        return request.step_execution.run_id
    return None


def _agent_run_id(request: AgentExecutionRequest) -> str:
    if request.step_execution is not None:
        return request.step_execution.run_id
    return request.correlation_id


def _step_execution_id(request: AgentExecutionRequest) -> str | None:
    if request.step_execution is not None:
        return _string_or_none(request.step_execution.step_execution_id)
    return None


def _logical_step_id(request: AgentExecutionRequest) -> str | None:
    if request.step_execution is not None:
        return _string_or_none(request.step_execution.logical_step_id)
    return None


def _string_or_none(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _detached(
    session: AsyncSession, row: OmnigentBridgeSession
) -> OmnigentBridgeSession:
    session.expunge(row)
    return row


__all__ = [
    "BRIDGE_COMPATIBILITY_PROFILE",
    "BRIDGE_EVENT_JOURNAL_KEY",
    "BRIDGE_PROVIDER",
    "BRIDGE_STORE_TRACEABILITY_ISSUES",
    "SESSION_CREATED_EVENT_TYPE",
    "FIRST_MESSAGE_NOT_PREPARED",
    "FIRST_MESSAGE_POSTED",
    "FIRST_MESSAGE_POSTING",
    "FIRST_MESSAGE_PREPARED",
    "FIRST_MESSAGE_TERMINAL",
    "STATUS_ACTIVE",
    "STATUS_CREATING",
    "STATUS_DECLARED",
    "OmnigentBridgeSessionStore",
    "OmnigentDigestMismatchError",
    "OmnigentIdempotencyError",
    "JOURNAL_RETENTION_KEY",
    "SEALED_JOURNAL_CHUNKS_KEY",
    "bridge_failure_class",
    "coalesce_bridge_status",
]
