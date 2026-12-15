"""Singleton per-runtime-family provider profile manager workflow.

Each managed agent runtime family (claude_code, codex_cli) gets its
own long-lived ProviderProfileManager workflow instance. The manager owns the truth
about slot leases — which profiles have available capacity and which are in
cooldown — and assigns slots to AgentRun workflows via Temporal Signals.

Workflow ID convention: ``provider-profile-manager:<runtime_id>``
  e.g. ``provider-profile-manager:codex_cli``

Design references:
  - docs/Security/ProviderProfiles.md
  - docs/Temporal/ManagedAndExternalAgentExecutionModel.md (Section 7)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, TypedDict

from temporalio import exceptions, workflow

with workflow.unsafe.imports_passed_through():
    from temporalio.common import RetryPolicy
    from moonmind.billing.costs import pricing_from_profile_metadata
    from moonmind.provider_profiles.oauth_policy import (
        CODEX_OAUTH_EXCLUSIVE_CAPACITY_ERROR,
        CLAUDE_OAUTH_EXCLUSIVE_CAPACITY_ERROR,
        is_claude_oauth_profile,
        is_codex_oauth_profile,
        validate_claude_oauth_capacity,
        validate_codex_oauth_capacity,
    )
    from moonmind.provider_profiles.lease_client import (
        LEASE_TRANSITION_PENDING_ERROR_TYPE,
        MANAGER_ROLLOVER_ERROR_TYPE,
        RELEASING_LEASE_OUTCOMES,
        CredentialLeaseMode,
        CredentialLeasePurpose,
        DurableLeaseState,
        LeaseTransitionOutcome,
        credential_lease_mode,
        credential_source_is_credentialless,
    )
    from moonmind.provider_profiles.ownership import SELECTOR_OWNER_KEY
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID, recorded_owner_id

WORKFLOW_NAME = "MoonMind.ProviderProfileManager"
ACTIVITY_TASK_QUEUE = "mm.activity.artifacts"
WORKFLOW_ID_PREFIX = "provider-profile-manager"

# Replay patch IDs are durable Temporal history markers. Preserve legacy
# "auth-profile" spellings in identifiers until a deliberate workflow migration.
VERIFY_LEASE_HOLDERS_PATCH = "auth-profile-manager-verify-leases-v1"
DB_LEASE_PERSISTENCE_PATCH = "provider-profile-manager-db-lease-persistence-v1"
LEASE_TOMBSTONE_PURGE_PATCH = "provider-profile-manager-lease-tombstone-purge-v1"
SLOT_HANDOFF_RESERVATION_PATCH = "provider-profile-manager-slot-handoff-v1"
REFRESH_RESTORED_PROFILES_PATCH = (
    "provider-profile-manager-refresh-restored-profiles-v1"
)
DB_AUTHORITATIVE_PROFILE_SYNC_PATCH = (
    "provider-profile-manager-db-authoritative-profile-sync-v1"
)
VERIFY_PENDING_REQUESTS_PATCH = "provider-profile-manager-verify-pending-requests-v1"
DEFAULT_PROFILE_EXCLUSIVE_SELECTION_PATCH = (
    "provider-profile-manager-default-profile-exclusive-selection-v1"
)
BILLING_AWARE_PROFILE_SELECTION_PATCH = (
    "provider-profile-manager-billing-aware-selection-v1"
)
PRIORITY_PENDING_REQUESTS_PATCH = (
    "provider-profile-manager-priority-pending-requests-v1"
)
QUEUE_ORDER_PENDING_REQUESTS_PATCH = (
    "provider-profile-manager-queue-order-pending-requests-v1"
)
SCHEDULED_PENDING_REQUESTS_PATCH = (
    "provider-profile-manager-scheduled-pending-requests-v1"
)
CODEX_OAUTH_LEGACY_RESTORE_PATCH = (
    "provider-profile-manager-codex-oauth-legacy-restore-v1"
)
CLAUDE_OAUTH_EXCLUSIVE_CAPACITY_PATCH = (
    "provider-profile-manager-claude-oauth-exclusive-capacity-v1"
)
PURPOSE_AWARE_CREDENTIAL_LEASE_PATCH = (
    "provider-profile-manager-purpose-aware-credential-lease-v1"
)
FRESH_START_DB_LEASE_RESTORE_PATCH = (
    "provider-profile-manager-fresh-start-db-lease-restore-v1"
)
DURABLE_LEASE_GRANT_PATCH = "provider-profile-manager-durable-lease-grant-v1"
OWNER_RELEASE_ORDERING_PATCH = "provider-profile-manager-owner-release-ordering-v1"
ACTIVITY_OWNED_LEASE_VERIFICATION_PATCH = (
    "provider-profile-manager-activity-owned-lease-verification-v1"
)
# MoonLadderStudios/MoonMind#3878: configured capacity is a shared execution
# ceiling. Validation and maintenance leases stop consuming execution slots,
# credentialless validation becomes single-flight instead of exclusive, and
# rate limiting lowers effective admission instead of withdrawing the profile.
PURPOSE_AWARE_CAPACITY_LEDGER_PATCH = (
    "provider-profile-manager-purpose-aware-capacity-ledger-v1"
)
PROVIDER_CAPACITY_SCOPE_PATCH = "provider-profile-manager-capacity-scope-v1"
# MoonLadderStudios/MoonMind#3879: pending exclusive maintenance becomes a
# durable ordered queue that survives Continue-As-New with owner and order
# intact, its wait predicate matches the real grant conditions, and every grant
# carries a monotonic fencing generation so a stale release cannot free the
# replacement holder.
MAINTENANCE_QUEUE_DURABILITY_PATCH = (
    "provider-profile-manager-maintenance-queue-durability-v1"
)
# Incremental durable lease operations replace the runtime-wide snapshot
# rewrite that every grant previously performed.
PROVIDER_INCREMENTAL_LEASE_PATCH = "provider-profile-manager-incremental-lease-v1"

# MoonLadderStudios/MoonMind#3882: one shared throttle owner. The capacity
# scope carries the whole rate-limit episode (halving plus cooldown
# deadline); per-profile halving is retired, duplicate or conflicting
# reports in one episode cannot halve again, Profile edits cannot move
# running units into another budget, stale scope refreshes cannot roll back
# limits or clear a disabled scope, and cooldown expiry re-opens a bounded
# attempt without declaring provider health.
SHARED_THROTTLE_OWNERSHIP_PATCH = (
    "provider-profile-manager-shared-throttle-ownership-v1"
)

PROVIDER_RESET_DEADLINE_PATCH = "provider-profile-manager-provider-reset-deadline-v1"

# MoonLadderStudios/MoonMind#3883: the incremental row write becomes the whole
# durable ordering contract. A grant is not usable authority until its row
# commits, an ambiguous write outcome is reconciled against the ledger instead
# of guessed at, a release keeps capacity unavailable until it resolves,
# expiry and terminal ownership request resource cleanup instead of freeing a
# credential consumer that may still be running, and expiry/reclamation stop
# rewriting the runtime-wide snapshot.
LEASE_TRANSITION_CONTRACT_PATCH = (
    "provider-profile-manager-lease-transition-contract-v1"
)
# A release's initial signal can be consumed while its durable write is still
# pending. New managers wake again after committed release and consume events
# before awaited loop work, so signals received during that work survive.
DURABLE_RELEASE_WAKEUP_PATCH = "provider-profile-manager-durable-release-wakeup-v1"

# MoonLadderStudios/MoonMind#1089 (#4330): the redrive of outstanding cleanup
# obligations and the automatic completion of direct cleanup obligations are
# versioned independently of the transition contract. Pre-#4330 histories
# recorded only request-cleanup + retry-unresolved per loop; post-#4330
# histories add deliver-cleanup + complete-direct per loop. Without an
# independent marker the two generations are indistinguishable and replay
# wedges with Activity-vs-Timer nondeterminism, blocking the
# credential-maintenance lease and thus deployment requalification
# (no admissible execution evidence for opencode-go-default).
LEASE_CLEANUP_REDRIVE_PATCH = "provider-profile-manager-lease-cleanup-redrive-v1"
ORPHANED_VALIDATION_CLEANUP_PATCH = (
    "provider-profile-manager-orphaned-validation-cleanup-v1"
)
VALIDATION_LEASE_EXPIRY_PATCH = "provider-profile-manager-validation-lease-expiry-v1"
# Signals and Updates delivered with a run's first workflow task execute before
# ``run()`` restores the ledger. Without this marker an inspection reported a
# live lease as gone, a release deleted a durable row that the restore then put
# back in memory, and a slot request was overwritten by the restored queue.
HANDLERS_AWAIT_RESTORE_PATCH = "provider-profile-manager-handlers-await-restore-v1"
# Interactive OAuth login stops spending provider capacity: a scope cooldown no
# longer holds the login terminal back, and a held login lease no longer fills
# the scope. Runs started before the marker keep gating login on the scope.
OAUTH_LOGIN_SCOPE_EXEMPT_PATCH = "provider-profile-manager-oauth-login-scope-exempt-v1"
_OAUTH_LOGIN_PURPOSES = frozenset(
    {
        CredentialLeasePurpose.OAUTH_CONNECT,
        CredentialLeasePurpose.OAUTH_RECONNECT,
    }
)
_USAGE_OBSERVATION = CredentialLeasePurpose.USAGE_OBSERVATION.value
#: Sent to a usage-observation owner when execution or maintenance needs its
#: credential home. The owner stops its probe, proves cleanup, then releases.
USAGE_OBSERVATION_PREEMPT_SIGNAL = "preempt_usage_observation"


def _purpose_spends_scope(purpose: str, *, oauth_login_exempt: bool) -> bool:
    """Whether a lease purpose spends the shared upstream provider scope.

    An unrecognized purpose fails closed and spends the scope.
    """

    try:
        resolved = CredentialLeasePurpose(purpose)
    except ValueError:
        return True
    if resolved in _OAUTH_LOGIN_PURPOSES and not oauth_login_exempt:
        return True
    return resolved.consumes_provider_capacity

# Deterministic sort sentinel for pending requests whose scheduled queue order
# cannot be resolved (missing scheduled_for / created_at). ISO-8601 strings sort
# lexically, so this value sorts after any real UTC timestamp.
_FAR_FUTURE_ORDER_VALUE = "9999-12-31T23:59:59.999999+00:00"

# Continue-as-new threshold to bound history growth.
_MAX_EVENTS_BEFORE_CONTINUE_AS_NEW = 2000
_VERIFY_WORKFLOW_STATUS_BATCH_SIZE = 100

logger = logging.getLogger(__name__)


def _profile_is_codex_oauth(
    profile: dict[str, Any],
    *,
    runtime_id: str | None = None,
    infer_legacy_source: bool = False,
) -> bool:
    resolved_runtime_id = profile.get("runtime_id", runtime_id)
    credential_source = profile.get("credential_source")
    materialization_mode = profile.get("runtime_materialization_mode")
    if (
        infer_legacy_source
        and credential_source is None
        and str(resolved_runtime_id or "").strip() == "codex_cli"
        and str(materialization_mode or "").strip() == "oauth_home"
    ):
        credential_source = "oauth_volume"
    return is_codex_oauth_profile(
        runtime_id=resolved_runtime_id,
        credential_source=credential_source,
        materialization_mode=materialization_mode,
    )


def _validated_profile_capacity(
    profile: dict[str, Any],
    *,
    runtime_id: str | None = None,
    existing_capacity: int | None = None,
    repair_legacy: bool = False,
    apply_claude_exclusive_capacity: bool = True,
) -> int:
    if "max_parallel_runs" not in profile and existing_capacity is not None:
        capacity = existing_capacity
    else:
        capacity = profile.get("max_parallel_runs", 1)
    if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
        raise exceptions.ApplicationError(
            "Provider Profile max_parallel_runs must be a positive integer",
            non_retryable=True,
        )
    is_codex_oauth = _profile_is_codex_oauth(
        profile,
        runtime_id=runtime_id,
        infer_legacy_source=repair_legacy,
    )
    identity = {
        "runtime_id": profile.get("runtime_id", runtime_id),
        "credential_source": profile.get("credential_source"),
        "materialization_mode": profile.get("runtime_materialization_mode"),
    }
    is_claude_oauth = is_claude_oauth_profile(**identity)
    if is_claude_oauth and not apply_claude_exclusive_capacity:
        return capacity
    if (is_codex_oauth or is_claude_oauth) and capacity != 1:
        if repair_legacy:
            return 1
        try:
            validator = (
                validate_codex_oauth_capacity
                if is_codex_oauth
                else validate_claude_oauth_capacity
            )
            validator(**identity, max_parallel_runs=capacity)
        except ValueError as exc:
            raise exceptions.ApplicationError(
                (
                    CODEX_OAUTH_EXCLUSIVE_CAPACITY_ERROR
                    if is_codex_oauth
                    else CLAUDE_OAUTH_EXCLUSIVE_CAPACITY_ERROR
                ),
                non_retryable=True,
            ) from exc
    return capacity


def workflow_id_for_runtime(runtime_id: str) -> str:
    """Return the canonical ProviderProfileManager workflow ID for a runtime."""

    normalized = str(runtime_id or "").strip()
    if not normalized:
        raise ValueError("runtime_id is required")
    return f"{WORKFLOW_ID_PREFIX}:{normalized}"


def _snapshot_time(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def snapshot_admits_new_execution(
    state: Any, *, execution_profile_ref: str = "", now: datetime
) -> Optional[bool]:
    """Whether a ``get_state`` snapshot would admit one new execution request.

    A read-only observation for callers deciding whether to start work that
    will need a slot, mirroring ``_find_available_profile`` without a
    selector and ``_profile_admitted_by_capacity``: an explicit profile, or
    else the configured default (exclusive while one exists), must be
    enabled, launch-ready, out of cooldown and maintenance, under its
    effective limits, and in an available capacity scope. Returns ``None``
    when the snapshot cannot tell. It is not admission authority: the
    manager still decides when the request arrives.
    """

    profiles = state.get("profiles") if isinstance(state, dict) else None
    if not isinstance(profiles, dict) or not profiles:
        return None
    scopes = {
        str(scope.get("scope_ref") or ""): scope
        for scope in state.get("scopes") or []
        if isinstance(scope, dict)
    }

    def scope_ref(profile: dict[str, Any]) -> str:
        return str(profile.get("capacity_scope_ref") or "") or (
            f"provider-profile:{profile.get('profile_id')}"
        )

    def admits(profile: Any) -> Optional[bool]:
        if not isinstance(profile, dict):
            return None
        leases = profile.get("current_leases")
        capacity = profile.get("effective_capacity")
        executing = profile.get("execution_lease_count")
        if not isinstance(leases, list) or not all(
            type(value) is int for value in (capacity, executing)
        ):
            return None
        if not profile.get("enabled") or profile.get("launch_ready") is False:
            return False
        if capacity - executing <= 0 or profile.get("exclusive_maintenance_waiters"):
            return False
        cooldown = _snapshot_time(profile.get("cooldown_until"))
        if cooldown is not None and cooldown > now:
            return False
        pending_scope = str(profile.get("pending_capacity_scope_ref") or "")
        if pending_scope and pending_scope != scope_ref(profile):
            return False
        limit = profile.get("effective_limit") or profile.get("max_parallel_runs")
        if len(leases) >= max(1, limit if type(limit) is int else 1):
            return False
        scope = scopes.get(scope_ref(profile))
        if scope is None:
            return True
        if scope.get("backpressure_state") == "disabled":
            return False
        scope_cooldown = _snapshot_time(scope.get("cooldown_until"))
        if scope_cooldown is not None and scope_cooldown > now:
            return False
        units = sum(
            len(other.get("current_leases") or [])
            for other in profiles.values()
            if isinstance(other, dict) and scope_ref(other) == scope_ref(profile)
        )
        scope_limit = scope.get("effective_limit")
        return units < max(1, scope_limit if type(scope_limit) is int else 1)

    ref = str(execution_profile_ref or "").strip()
    if ref:
        return admits(profiles.get(ref))
    candidates = [
        profile
        for profile in profiles.values()
        if isinstance(profile, dict)
        and profile.get("is_default")
        and profile.get("enabled")
        and profile.get("launch_ready") is not False
    ] or list(profiles.values())
    verdicts = [admits(profile) for profile in candidates]
    if any(verdict is True for verdict in verdicts):
        return True
    return False if verdicts and all(verdict is False for verdict in verdicts) else None


# ---------------------------------------------------------------------------
# Input / Output types
# ---------------------------------------------------------------------------


class ProviderProfileManagerInput(TypedDict, total=False):
    """Input payload for starting or continuing the manager."""

    runtime_id: str
    profiles: list[dict[str, Any]]
    leases: dict[str, list[str]]
    cooldowns: dict[str, str]
    lease_granted_at: dict[str, dict[str, str]]
    pending_requests: list[dict[str, Any]]
    handoff_reservations: dict[str, dict[str, str]]
    lease_metadata: dict[str, dict[str, dict[str, Any]]]


class ProviderProfileManagerOutput(TypedDict):
    status: str
    runtime_id: Optional[str]


# ---------------------------------------------------------------------------
# Signal payloads (documented as TypedDicts for clarity; actual transport is dict)
# ---------------------------------------------------------------------------


class SlotRequestPayload(TypedDict):
    """Signal payload: an AgentRun requests a profile slot."""

    requester_workflow_id: str
    runtime_id: str
    priority: int
    queue_order: int | None
    queued_at: str | None
    execution_profile_ref: str | None
    lease_group_id: str | None


class SlotAcquirePayload(TypedDict, total=False):
    """Update payload: synchronously reserve a provider slot for an activity caller."""

    requester_workflow_id: str
    runtime_id: str
    execution_profile_ref: str | None
    profile_selector: dict[str, Any] | None
    lease_group_id: str | None
    metadata: dict[str, Any]
    owner_id: str
    purpose: str


class SlotReleasePayload(TypedDict):
    """Signal payload: an AgentRun releases its profile slot."""

    requester_workflow_id: str
    profile_id: str
    lease_group_id: str | None
    handoff_ttl_seconds: int | None


class CooldownReportPayload(TypedDict):
    """Signal payload: report a 429 cooldown on a profile."""

    profile_id: str
    cooldown_seconds: int


class ProfileSyncPayload(TypedDict):
    """Signal payload: updated profile list from DB."""

    profiles: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# Internal state helpers
# ---------------------------------------------------------------------------

_MAX_LEASE_DURATION_SECONDS = 5400  # 1.5 hours — safety net for leaked slots
_MAX_HANDOFF_RESERVATION_SECONDS = 30
# A single-flight validation lease is held by a bounded provider probe, not by
# a durable workflow. Its safety-net eviction must be short enough that a lost
# maintainer process cannot stall refresh for an execution-length window.
_MAX_VALIDATION_LEASE_DURATION_SECONDS = 900
# An idle usage observation is one bounded probe; its grant lives no longer.
_MAX_USAGE_OBSERVATION_LEASE_DURATION_SECONDS = 300
# Adaptive backpressure never edits the operator's configured ceiling. It
# lowers the effective admission limit, halving on each rate-limit report and
# restoring one slot per recovery interval until the ceiling is reached again.
_ADAPTIVE_CAPACITY_RECOVERY_SECONDS = 60
_MIN_ADAPTIVE_CAPACITY = 1

_EXECUTION_PURPOSE_VALUES = frozenset(
    {
        CredentialLeasePurpose.EXECUTION_DIRECT.value,
        CredentialLeasePurpose.EXECUTION_OMNIGENT.value,
    }
)

# Released lease rows are tombstoned rather than deleted so the fencing
# high-water mark survives them. Reaping them after this horizon keeps the
# table bounded: every release path funnels through activities with bounded
# retries, so no duplicate of a completed release can still be redelivered
# after this long, and reissuing a number below a reaped tombstone cannot
# match a release that is still in flight.
_LEASE_TOMBSTONE_RETENTION_SECONDS = 30 * 24 * 3600
# Purge tombstones at most this often, keyed off the monotonically increasing
# event count so the cadence is deterministic on replay.
_LEASE_TOMBSTONE_PURGE_EVENT_INTERVAL = 60
# MoonLadderStudios/MoonMind#1089: a requested cleanup keeps spending its slot
# until positive teardown evidence arrives through report_cleanup_verified.
# Terminal or NOT_FOUND ownership only justifies the cleanup request — it
# never proves the credential consumer stopped. That wait is deliberately
# unbounded for safety, so it needs a bounded *escalation*: once a cleanup
# request has gone this long past the lease's own expiry with the holder
# still reported live, the stuck slot is published as actionable
# reconciliation evidence instead of quietly consuming capacity nobody is
# watching.
_LEASE_CLEANUP_ESCALATION_SECONDS = 3600
# MoonLadderStudios/MoonMind#1089: an outstanding cleanup obligation is
# re-driven to the durable ledger with its stable claim (lease ID + acquired
# fence + admitted consumer identity) so a lost request ack is recovered and
# the existing owner polling manager_state/DB keeps seeing the same claim.
# Per-pass work is bounded; the obligation itself is never dropped here — the
# slot stays spent until report_cleanup_verified or a reconciling tombstone.
_CLEANUP_DELIVERY_PER_PASS = 10


@dataclass
class ProfileSlotState:
    """In-workflow tracking of one provider profile's slot availability."""

    profile_id: str
    max_parallel_runs: int
    cooldown_after_429_seconds: int
    rate_limit_policy: str
    enabled: bool
    owner_id: str = OPERATOR_OWNER_ID
    launch_ready: bool = True
    readiness_reason: str | None = None
    is_default: bool = False
    max_lease_duration_seconds: int = _MAX_LEASE_DURATION_SECONDS
    current_leases: list[str] = field(default_factory=list)
    lease_granted_at: dict[str, str] = field(default_factory=dict)  # wf_id -> ISO ts
    lease_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    cooldown_until: Optional[str] = None  # ISO timestamp string or None
    cooldown_reason: str | None = None
    provider_id: Optional[str] = None
    credential_source: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    priority: int = 100
    runtime_materialization_mode: Optional[str] = None
    input_per_million_usd: Optional[float] = None
    output_per_million_usd: Optional[float] = None
    pricing_source: Optional[str] = None
    model_tiers: list[dict[str, Any]] = field(default_factory=list)
    default_model_tier: int = 1
    over_capacity_legacy_snapshot: bool = False
    authoritative_policy_confirmed: bool = False
    capacity_scope_ref: str = ""
    effective_limit: int = 0
    # MoonLadderStudios/MoonMind#3882: a scope reassignment requested while
    # leases are active is persisted here instead of discarded. New admissions
    # against the old scope stay blocked until the affected use drains, at
    # which point the pending scope applies (via the next profile sync or the
    # release that drains the profile).
    pending_capacity_scope_ref: str = ""
    # MoonLadderStudios/MoonMind#3878 ledger fields. ``purpose_aware_capacity``
    # keeps histories recorded before the patch on their original accounting.
    purpose_aware_capacity: bool = False
    adaptive_capacity_limit: Optional[int] = None
    adaptive_capacity_updated_at: Optional[str] = None
    # MoonLadderStudios/MoonMind#3879: pending exclusive maintenance is a
    # durable ordered queue of waiter records, not a bare count. Serializing a
    # count without its owners loses exactly the thing the queue exists to
    # protect — which request is next, and whose it is.
    exclusive_maintenance_queue: list[dict[str, Any]] = field(default_factory=list)

    @property
    def configured_capacity(self) -> int:
        """The operator-owned ceiling. Never lowered by runtime backpressure."""

        return self.max_parallel_runs

    @property
    def effective_capacity(self) -> int:
        """The current admission limit: the ceiling, or a lower adaptive limit."""

        if not self.purpose_aware_capacity or self.adaptive_capacity_limit is None:
            return self.max_parallel_runs
        return max(
            _MIN_ADAPTIVE_CAPACITY,
            min(self.max_parallel_runs, self.adaptive_capacity_limit),
        )

    def lease_purpose(self, lease_id: str) -> str:
        """Return the recorded purpose of one lease, defaulting to direct execution."""

        metadata = self.lease_metadata.get(lease_id) or {}
        return str(
            metadata.get("purpose") or CredentialLeasePurpose.EXECUTION_DIRECT.value
        )

    def consumes_execution_capacity(self, lease_id: str) -> bool:
        if not self.purpose_aware_capacity:
            return True
        return self.lease_purpose(lease_id) in _EXECUTION_PURPOSE_VALUES

    @property
    def credentialless(self) -> bool:
        return credential_source_is_credentialless(self.credential_source)

    def lease_mode(self, lease_id: str) -> "CredentialLeaseMode":
        """Return the ledger mode a held lease was granted under."""

        try:
            return credential_lease_mode(
                purpose=self.lease_purpose(lease_id),
                credentialless=self.credentialless,
            )
        except ValueError:
            # An unrecognized persisted purpose is treated as the most
            # restrictive mode so it can never silently widen admission.
            return CredentialLeaseMode.EXCLUSIVE_MAINTENANCE

    @property
    def exclusive_maintenance_lease_count(self) -> int:
        if not self.purpose_aware_capacity:
            return 0
        return sum(
            1
            for lease_id in self.current_leases
            if self.lease_mode(lease_id)
            is CredentialLeaseMode.EXCLUSIVE_MAINTENANCE
        )

    @property
    def exclusive_maintenance_waiters(self) -> int:
        """How many exclusive maintenance requests are queued and waiting."""

        return len(self.exclusive_maintenance_queue)

    @property
    def maintenance_queue_head(self) -> Optional[dict[str, Any]]:
        """The waiter whose turn it is, or ``None`` when nothing is queued."""

        if not self.exclusive_maintenance_queue:
            return None
        return self.exclusive_maintenance_queue[0]

    def maintenance_queue_position(self, owner_id: str) -> int:
        """Return the waiter's 0-based position, or ``-1`` when not queued."""

        for index, entry in enumerate(self.exclusive_maintenance_queue):
            if entry.get("ownerId") == owner_id:
                return index
        return -1

    def enqueue_maintenance_waiter(
        self,
        owner_id: str,
        *,
        purpose: str,
        queue_order: int,
        queued_at: str,
        metadata: dict[str, Any] | None = None,
        evidence_identity: str | None = None,
    ) -> int:
        """Record one pending exclusive maintenance request, preserving order.

        Re-enqueueing an owner that is already waiting is the caller-retry and
        rollover-reattachment path: it keeps the original position rather than
        sending a request that has already waited to the back of the queue.
        """

        existing = self.maintenance_queue_position(owner_id)
        if existing >= 0:
            return existing
        self.exclusive_maintenance_queue.append(
            {
                "ownerId": owner_id,
                "purpose": purpose,
                "queueOrder": queue_order,
                "queuedAt": queued_at,
                "metadata": dict(metadata or {}),
                **(
                    {"evidenceIdentity": evidence_identity}
                    if evidence_identity
                    else {}
                ),
            }
        )
        self.exclusive_maintenance_queue.sort(
            key=lambda entry: (
                int(entry.get("queueOrder") or 0),
                str(entry.get("ownerId") or ""),
            )
        )
        return self.maintenance_queue_position(owner_id)

    def dequeue_maintenance_waiter(self, owner_id: str) -> bool:
        """Remove one pending request; returns whether it was queued."""

        position = self.maintenance_queue_position(owner_id)
        if position < 0:
            return False
        del self.exclusive_maintenance_queue[position]
        return True

    @property
    def exclusive_maintenance_active(self) -> bool:
        """Whether exclusive credential maintenance is waiting or holding.

        Exclusive maintenance blocks every new credential consumer, including
        single-flight validation, for as long as it waits to drain and for as
        long as it holds the credential state.
        """

        if not self.purpose_aware_capacity:
            return False
        return (
            self.exclusive_maintenance_waiters > 0
            or self.exclusive_maintenance_lease_count > 0
        )

    @property
    def execution_lease_count(self) -> int:
        return sum(
            1
            for lease_id in self.current_leases
            if self.consumes_execution_capacity(lease_id)
        )

    def scope_consuming_lease_count(self, *, oauth_login_exempt: bool) -> int:
        """Leases that spend the shared upstream provider resource.

        The scope ledger describes provider fullness and cooldown, so only
        purposes that actually spend provider capacity may fill it.
        Credential repair, revocation, and interactive login are credential
        work: once granted they must not occupy the shared scope and block
        execution on sibling profiles. A lease with an unrecognized purpose
        fails closed and counts against the scope.
        """

        return sum(
            1
            for lease_id in self.current_leases
            if _purpose_spends_scope(
                self.lease_purpose(lease_id),
                oauth_login_exempt=oauth_login_exempt,
            )
        )

    def purpose_max_duration_seconds(self, purpose: str) -> int:
        """The longest one acquisition for this purpose may hold or wait."""

        base = self.max_lease_duration_seconds or _MAX_LEASE_DURATION_SECONDS
        if not self.purpose_aware_capacity:
            return base
        if purpose == CredentialLeasePurpose.CREDENTIAL_VALIDATION.value:
            return min(base, _MAX_VALIDATION_LEASE_DURATION_SECONDS)
        if purpose == _USAGE_OBSERVATION:
            return min(base, _MAX_USAGE_OBSERVATION_LEASE_DURATION_SECONDS)
        return base

    def lease_max_duration_seconds(self, lease_id: str) -> int:
        return self.purpose_max_duration_seconds(self.lease_purpose(lease_id))

    @property
    def available_slots(self) -> int:
        if not self.enabled or not self.launch_ready:
            return 0
        return max(0, self.effective_capacity - self.execution_lease_count)

    def is_available(self) -> bool:
        if not self.enabled or not self.launch_ready or self.available_slots <= 0:
            return False
        if self.cooldown_until is not None:
            return False
        if self.exclusive_maintenance_active:
            # Exclusive credential maintenance must block new consumers while
            # it waits for existing ones to drain, and for as long as it holds
            # the credential state.
            return False
        return True

    @property
    def credential_consumer_leases(self) -> list[str]:
        """Leases holding the credential resource maintenance is about to take.

        MoonLadderStudios/MoonMind#3879: the drain set is the leases that hold
        the *resource* exclusive maintenance needs, not every lease that
        happens to exist. A profile whose credential source is ``none``
        materializes no shared credential state, so its executions hold only
        the upstream provider route; there is nothing for credential work to
        corrupt and nothing it has to wait for. Whether that upstream route is
        available is a separate question, asked per purpose by
        ``_maintenance_consumes_scope``.
        """

        if not self.purpose_aware_capacity:
            return list(self.current_leases)
        if self.credentialless:
            return []
        return list(self.current_leases)

    def lease_fencing_generation(self, lease_id: str) -> int:
        """Return the monotonic grant generation recorded for one lease."""

        metadata = self.lease_metadata.get(lease_id) or {}
        try:
            return int(metadata.get("fencingGeneration") or 0)
        except (TypeError, ValueError):
            return 0

    def lease_evidence_identity(self, lease_id: str) -> str | None:
        """Return the compact evidence identity one lease was granted against."""

        metadata = self.lease_metadata.get(lease_id) or {}
        identity = metadata.get("evidenceIdentity")
        return str(identity) if identity else None

    def reserve(
        self,
        requester_workflow_id: str,
        now: datetime,
        *,
        purpose: str = "execution_direct",
        metadata: dict[str, Any] | None = None,
        allow_unready: bool = False,
        purpose_bounded_expiry: bool = True,
    ) -> bool:
        if allow_unready:
            if self.execution_lease_count >= self.max_parallel_runs:
                return False
        elif not self.is_available():
            return False
        self.current_leases.append(requester_workflow_id)
        self.lease_granted_at[requester_workflow_id] = now.isoformat()
        self.lease_metadata[requester_workflow_id] = {
            "leaseId": requester_workflow_id,
            "ownerId": requester_workflow_id,
            "purpose": purpose,
            "acquiredAt": now.isoformat(),
            "expiresAt": (
                now
                + timedelta(
                    seconds=(
                        self.purpose_max_duration_seconds(purpose)
                        if purpose_bounded_expiry
                        else self.max_lease_duration_seconds
                    )
                )
            ).isoformat(),
            **dict(metadata or {}),
        }
        return True

    def reserve_unmetered(
        self,
        requester_workflow_id: str,
        now: datetime,
        *,
        purpose: str,
        metadata: dict[str, Any] | None = None,
        purpose_bounded_expiry: bool = True,
    ) -> bool:
        """Record a lease that consumes no execution slot (single-flight validation).

        The caller has already proven the identity is not held, so this only
        refuses when the profile is missing its purpose-aware ledger.
        """

        if not self.purpose_aware_capacity:
            return False
        if self.exclusive_maintenance_active:
            return False
        if requester_workflow_id in self.current_leases:
            return False
        self.current_leases.append(requester_workflow_id)
        self.lease_granted_at[requester_workflow_id] = now.isoformat()
        self.lease_metadata[requester_workflow_id] = {
            "leaseId": requester_workflow_id,
            "ownerId": requester_workflow_id,
            "purpose": purpose,
            "acquiredAt": now.isoformat(),
            "expiresAt": (
                now
                + timedelta(
                    seconds=(
                        self.purpose_max_duration_seconds(purpose)
                        if purpose_bounded_expiry
                        else self.max_lease_duration_seconds
                    )
                )
            ).isoformat(),
            **dict(metadata or {}),
        }
        return True

    def release(self, requester_workflow_id: str) -> bool:
        if requester_workflow_id in self.current_leases:
            self.current_leases.remove(requester_workflow_id)
            self.lease_granted_at.pop(requester_workflow_id, None)
            self.lease_metadata.pop(requester_workflow_id, None)
            if (
                self.authoritative_policy_confirmed
                and self.execution_lease_count <= self.max_parallel_runs
            ):
                self.over_capacity_legacy_snapshot = False
            return True
        return False

    def apply_rate_limit_backpressure(self, now: datetime) -> int:
        """Halve the effective admission limit without editing the ceiling.

        Returns the new effective limit. Queued work is untouched: it simply
        waits for one of the remaining admitted slots. The caller withdraws the
        profile entirely only when the limit is already at the floor, because
        at that point there is no concurrency left to trade away.
        """

        current = self.effective_capacity
        lowered = max(_MIN_ADAPTIVE_CAPACITY, current // 2)
        self.adaptive_capacity_limit = lowered
        self.adaptive_capacity_updated_at = now.isoformat()
        return lowered

    def rate_limit_requires_withdrawal(self) -> bool:
        """Whether a rate-limit report must withdraw the profile entirely."""

        if not self.purpose_aware_capacity:
            return True
        return self.effective_capacity <= _MIN_ADAPTIVE_CAPACITY

    def recover_adaptive_capacity(self, now: datetime) -> bool:
        """Restore one slot per recovery interval until the ceiling is reached."""

        if self.adaptive_capacity_limit is None:
            return False
        updated_at = self.adaptive_capacity_updated_at
        if updated_at is not None:
            try:
                updated_dt = datetime.fromisoformat(updated_at)
                if updated_dt.tzinfo is None:
                    updated_dt = updated_dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                updated_dt = None
            if (
                updated_dt is not None
                and (now - updated_dt).total_seconds()
                < _ADAPTIVE_CAPACITY_RECOVERY_SECONDS
            ):
                return False
        restored = self.adaptive_capacity_limit + 1
        if restored >= self.max_parallel_runs:
            self.adaptive_capacity_limit = None
            self.adaptive_capacity_updated_at = None
            return True
        self.adaptive_capacity_limit = restored
        self.adaptive_capacity_updated_at = now.isoformat()
        return True

    def evict_expired_leases(
        self, now: datetime, max_duration_seconds: int
    ) -> list[str]:
        """Remove leases that have exceeded the maximum duration. Returns evicted IDs."""
        evicted: list[str] = []
        for wf_id in list(self.current_leases):
            granted_str = self.lease_granted_at.get(wf_id)
            limit = (
                min(max_duration_seconds, self.lease_max_duration_seconds(wf_id))
                if self.purpose_aware_capacity
                else max_duration_seconds
            )
            if granted_str is None:
                # Legacy lease without timestamp — evict it as we can't verify age.
                self.current_leases.remove(wf_id)
                self.lease_metadata.pop(wf_id, None)
                evicted.append(wf_id)
                continue
            try:
                granted_dt = datetime.fromisoformat(granted_str)
                if granted_dt.tzinfo is None:
                    granted_dt = granted_dt.replace(tzinfo=timezone.utc)
                if (now - granted_dt).total_seconds() > limit:
                    self.current_leases.remove(wf_id)
                    self.lease_granted_at.pop(wf_id, None)
                    self.lease_metadata.pop(wf_id, None)
                    evicted.append(wf_id)
            except (ValueError, TypeError):
                self.current_leases.remove(wf_id)
                self.lease_granted_at.pop(wf_id, None)
                self.lease_metadata.pop(wf_id, None)
                evicted.append(wf_id)
        return evicted

    def evict_expired_maintenance_waiters(
        self, now: datetime, max_duration_seconds: int
    ) -> list[str]:
        """Drop pending requests whose caller never came back.

        A queue head blocks admission for everyone behind it, so a request
        detached by a rollover whose client never reattaches would wedge the
        profile permanently. Bounding the wait by the same duration the lease
        itself would have had keeps the durable queue from becoming a durable
        outage. Returns the evicted owner IDs.
        """

        if not self.purpose_aware_capacity:
            return []
        abandoned: list[str] = []
        for entry in list(self.exclusive_maintenance_queue):
            owner_id = str(entry.get("ownerId") or "")
            limit = min(
                max_duration_seconds,
                self.purpose_max_duration_seconds(str(entry.get("purpose") or "")),
            )
            queued_at = entry.get("queuedAt")
            try:
                queued_dt = datetime.fromisoformat(str(queued_at))
            except (TypeError, ValueError):
                # A request that cannot state when it was queued cannot be
                # shown to be waiting rather than abandoned.
                self.exclusive_maintenance_queue.remove(entry)
                abandoned.append(owner_id)
                continue
            if queued_dt.tzinfo is None:
                queued_dt = queued_dt.replace(tzinfo=timezone.utc)
            if (now - queued_dt).total_seconds() > limit:
                self.exclusive_maintenance_queue.remove(entry)
                abandoned.append(owner_id)
        return abandoned

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "max_parallel_runs": self.max_parallel_runs,
            "cooldown_after_429_seconds": self.cooldown_after_429_seconds,
            "rate_limit_policy": self.rate_limit_policy,
            "owner_id": self.owner_id,
            "enabled": self.enabled,
            "launch_ready": self.launch_ready,
            "readiness_reason": self.readiness_reason,
            "is_default": self.is_default,
            "max_lease_duration_seconds": self.max_lease_duration_seconds,
            "current_leases": list(self.current_leases),
            "lease_granted_at": dict(self.lease_granted_at),
            "lease_metadata": dict(self.lease_metadata),
            "cooldown_until": self.cooldown_until,
            "provider_id": self.provider_id,
            "credential_source": self.credential_source,
            "tags": list(self.tags),
            "priority": self.priority,
            "runtime_materialization_mode": self.runtime_materialization_mode,
            "input_per_million_usd": self.input_per_million_usd,
            "output_per_million_usd": self.output_per_million_usd,
            "pricing_source": self.pricing_source,
            "model_tiers": list(self.model_tiers),
            "default_model_tier": self.default_model_tier,
            "overCapacityLegacySnapshot": self.over_capacity_legacy_snapshot,
            "capacity_scope_ref": self.capacity_scope_ref,
            "pending_capacity_scope_ref": self.pending_capacity_scope_ref,
            "configured_capacity": self.configured_capacity,
            "effective_capacity": self.effective_capacity,
            "execution_lease_count": self.execution_lease_count,
            "adaptive_capacity_limit": self.adaptive_capacity_limit,
            "exclusive_maintenance_waiters": self.exclusive_maintenance_waiters,
            "exclusive_maintenance_queue": [
                {
                    "ownerId": entry.get("ownerId"),
                    "purpose": entry.get("purpose"),
                    "queueOrder": entry.get("queueOrder"),
                    "queuedAt": entry.get("queuedAt"),
                }
                for entry in self.exclusive_maintenance_queue
            ],
            "effective_limit": self.effective_limit,
        }

    @property
    def blended_per_million_usd(self) -> Optional[float]:
        if self.input_per_million_usd is None or self.output_per_million_usd is None:
            return None
        return self.input_per_million_usd + self.output_per_million_usd


@dataclass
class CapacityScopeState:
    """In-workflow tracking of one shared provider-capacity aggregate."""

    scope_ref: str
    runtime_id: str = ""
    provider_class: str = "unknown"
    generation: int = 1
    configured_limit: int = 1
    effective_limit: int = 1
    cooldown_until: Optional[str] = None
    backpressure_state: str = "healthy"
    recovery_policy_ref: str = "additive-increase-multiplicative-decrease@1"
    healthy_since: Optional[str] = None
    last_decrease_at: Optional[str] = None
    last_increase_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_ref": self.scope_ref,
            "runtime_id": self.runtime_id,
            "provider_class": self.provider_class,
            "generation": self.generation,
            "configured_limit": self.configured_limit,
            "effective_limit": self.effective_limit,
            "cooldown_until": self.cooldown_until,
            "backpressure_state": self.backpressure_state,
            "recovery_policy_ref": self.recovery_policy_ref,
            "healthy_since": self.healthy_since,
            "last_decrease_at": self.last_decrease_at,
            "last_increase_at": self.last_increase_at,
        }


@dataclass
class PendingRequest:
    """A queued slot request waiting for assignment."""

    requester_workflow_id: str
    runtime_id: str
    priority: int = 0
    queue_order: int | None = None
    queued_at: str | None = None
    execution_profile_ref: str | None = None
    profile_selector: Optional[dict[str, Any]] = None
    lease_group_id: str | None = None
    purpose: str = "execution_direct"
    lease_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class HandoffReservation:
    """Short-lived profile reservation for the next step in the same run."""

    profile_id: str
    expires_at: str


# ---------------------------------------------------------------------------
# Workflow definition
# ---------------------------------------------------------------------------


@workflow.defn(name=WORKFLOW_NAME)
class MoonMindProviderProfileManagerWorkflow:
    """Per-runtime-family singleton that manages provider profile slot leases.

    The manager:
      1. Maintains in-memory slot state for all profiles of its runtime family.
      2. Receives slot requests via signal, assigns immediately if possible,
         or queues the request.
      3. On slot release, drains the queue by assigning freed slots.
      4. Handles cooldown reports (429s) by marking profiles temporarily
         unavailable.
      5. Periodically clears expired cooldowns.
      6. Uses continue-as-new to bound workflow history.
    """

    def _get_logger(self) -> logging.LoggerAdapter | logging.Logger:
        try:
            info = workflow.info()
        except Exception:
            logging.getLogger(__name__).exception(
                "Error getting workflow info in _get_logger"
            )
            return logging.getLogger(__name__)

        extra = {
            "workflow_id": getattr(info, "workflow_id", "unknown"),
            "run_id": getattr(info, "run_id", "unknown"),
            "task_queue": getattr(info, "task_queue", "unknown"),
        }

        logger_to_use = workflow.logger
        if not hasattr(logger_to_use, "isEnabledFor"):
            logger_to_use = logging.getLogger(__name__)

        try:
            logger_to_use.isEnabledFor(logging.INFO)
            return logging.LoggerAdapter(logger_to_use, extra=extra)
        except Exception:
            logging.getLogger(__name__).exception(
                "Error checking logger capabilities in _get_logger"
            )
            return logging.LoggerAdapter(logging.getLogger(__name__), extra=extra)

    def __init__(self) -> None:
        self._runtime_id: Optional[str] = None
        self._profiles: dict[str, ProfileSlotState] = {}
        self._scopes: dict[str, CapacityScopeState] = {}
        self._seen_rate_limit_reports: list[str] = []
        self._lease_profile_index: dict[str, str] = {}
        self._owner_lease_index: dict[str, str] = {}
        # MoonLadderStudios/MoonMind#3883: the reverse direction of
        # ``_owner_lease_index``. Removing a lease used to scan every owner
        # entry, so an ordinary release cost O(active leases); the direct
        # reverse index keeps each ordinary mutation bounded.
        self._lease_owner_index: dict[str, str] = {}
        # Duplicate or contradictory lease identities found while indexing.
        # Index disagreement is actionable reconciliation evidence, not
        # something to silently skip: two entries for one identity mean two
        # authorities for one slot.
        self._lease_index_conflicts: list[dict[str, Any]] = []
        self._pending_requests: list[PendingRequest] = []
        self._pending_requests_ordered: bool = False
        self._handoff_reservations: dict[str, HandoffReservation] = {}
        self._event_count: int = 0
        self._shutdown_requested: bool = False
        self._has_new_events: bool = False
        self._durable_release_wakeup: bool = False
        self._owner_release_ordering: bool = False
        # The durable obligation lives in _unresolved_releases. This transient
        # set only prevents concurrent deliveries from issuing the same write.
        self._owner_releases_in_flight: set[str] = set()
        self._profile_refresh_requested: bool = False
        self._has_db_profile_snapshot: bool = False
        # True once startup finished restoring profiles and durable leases from
        # the authoritative ledger. Read through get_state so a caller that
        # replaced a wedged run can wait for the successor to own real state
        # before admitting against it. This is query-only: it records no
        # command and cannot affect replay.
        self._startup_restored: bool = False
        self._purpose_aware_leases: bool = False
        self._purpose_aware_capacity_ledger: bool = False
        # MoonLadderStudios/MoonMind#3879 durability state.
        self._durable_maintenance_queue: bool = False
        self._oauth_login_scope_exempt: bool = False
        self._rollover_requested: bool = False
        self._maintenance_queue_sequence: int = 0
        self._lease_grant_sequence: int = 0
        # Owners with an in-memory reservation whose durable persistence has
        # not reached a committed or rolled-back outcome yet. A Continue-As-New
        # snapshot taken while this is non-empty would publish authority the
        # persistence activity may never commit, so the rollover detach waits
        # for it to drain first. Transient only: never serialized, never
        # restored, and only ever tested for emptiness so set order cannot
        # affect replay.
        self._pending_grant_handoffs: set[str] = set()
        # MoonLadderStudios/MoonMind#3883 durable transition contract state.
        self._lease_transition_contract: bool = False
        # MoonLadderStudios/MoonMind#1089 redrive state (#4330). False replays
        # pre-#4330 histories with only request-cleanup + retry-unresolved.
        self._lease_cleanup_redrive: bool = False
        # Releases whose durable outcome is still unresolved, keyed by lease
        # ID. Their capacity stays unavailable until the ledger answers, so a
        # logged warning can never announce reuse.
        self._unresolved_releases: dict[str, dict[str, Any]] = {}
        # Leases whose resources have been asked to clean up. The slot stays
        # spent until positive teardown evidence arrives through
        # report_cleanup_verified (MoonLadderStudios/MoonMind#1089), so expiry
        # never frees a credential consumer that may still be running.
        self._cleanup_requested_leases: set[str] = set()
        # MoonLadderStudios/MoonMind#1089: per-obligation delivery state for
        # the redrive above. The reason preserves the original request
        # (lease_expired vs owner_terminal) so a redrive re-issues the same
        # stable claim instead of rewriting ledger metadata; the attempt
        # count is observability for the existing owner polling
        # manager_state/get_state, never a reason to drop the obligation.
        self._cleanup_request_reasons: dict[str, str] = {}
        self._cleanup_delivery_attempts: dict[str, int] = {}
        # Reservations the signal drain holds in memory whose durable grant
        # never committed, keyed by lease ID. The drain deliberately keeps the
        # reservation so persistence can be retried; without this record the
        # next pass would see a held lease, skip persistence and signal a
        # consumer a slot the ledger never granted
        # (MoonLadderStudios/MoonMind#3883).
        self._uncommitted_lease_grants: dict[str, dict[str, Any]] = {}
        # Cache of resolved scheduled/created ordering keyed by queue-order
        # workflow id. Workflow creation/scheduled times are immutable, so a
        # resolved entry never has to be re-queried; this keeps the
        # ``provider_profile.pending_request_order`` activity from re-hitting the
        # database for the same ids on every drain cycle.
        self._resolved_orders: dict[str, dict[str, Any]] = {}
        # Activity-owned execution acquisitions waiting inside AcquireSlotV2,
        # keyed by requester. A usage observation yields to them as it does to
        # queued signal requests. Transient: a rollover detaches the waiters.
        self._execution_waiters: dict[
            str, tuple[str | None, Optional[dict[str, Any]]]
        ] = {}

    @staticmethod
    def _lease_purpose(payload: dict[str, Any], *, maintenance: bool = False) -> str:
        default = (
            CredentialLeasePurpose.CREDENTIAL_VALIDATION.value
            if maintenance
            else CredentialLeasePurpose.EXECUTION_DIRECT.value
        )
        try:
            purpose = CredentialLeasePurpose(payload.get("purpose", default))
        except ValueError as exc:
            raise exceptions.ApplicationError(
                "Unsupported credential lease purpose", non_retryable=True
            ) from exc
        if purpose.is_maintenance != maintenance:
            raise exceptions.ApplicationError(
                "Credential lease purpose does not match acquisition mode",
                non_retryable=True,
            )
        return purpose.value

    @staticmethod
    def _safe_lease_metadata(payload: dict[str, Any]) -> dict[str, Any]:
        source = payload.get("metadata")
        if not isinstance(source, dict):
            source = {}
        allowed = {
            "workflowId",
            # MoonLadderStudios/MoonMind#1089: the admitted run ID binds a
            # liveness observation to the exact run this lease authorized.
            # The logical workflow ID alone is insufficient across
            # replacement runs, reset, or Continue-As-New.
            "runId",
            "stepExecutionId",
            "oauthSessionId",
            "idempotencyKey",
            "ownerIsWorkflow",
            # MoonLadderStudios/MoonMind#3880: the plan and credential
            # generation a workflow admitted against are the durable fence the
            # execution Activity inspects instead of acquiring. Both are
            # compact, non-secret identities with their own persisted columns.
            "executionPlanRef",
            "credentialGeneration",
            # Compact versioned identity of the work this lease authorizes.
            # Non-secret by contract: it is a digest, never raw credential or
            # provider material.
            "evidenceIdentity",
            # A usage observation's credential home: a digest of the enrolled
            # volume and every Provider Profile bound to it, resolved from
            # trusted state, so aliases cannot admit a second writer.
            "credentialResourceKey",
            "credentialAliasProfileIds",
        }
        return {key: source[key] for key in allowed if source.get(key) is not None}

    def _next_fencing_generation(self) -> int:
        """Return the next monotonic grant generation for this manager."""

        self._lease_grant_sequence += 1
        return self._lease_grant_sequence

    def _scope_generation_for(self, profile: "ProfileSlotState | None") -> int:
        """The capacity-scope generation a grant is admitted against.

        MoonLadderStudios/MoonMind#3883: hard-coding this to 1 recorded a
        scope authority the grant never acquired, so a scope reassignment or a
        limit change was indistinguishable from the generation the lease was
        actually admitted under.
        """

        if profile is None:
            return 1
        scope_ref = self._capacity_scope_ref(profile)
        scope = self._scopes.get(scope_ref)
        try:
            return max(1, int(getattr(scope, "generation", 1) or 1))
        except (TypeError, ValueError):
            return 1

    @staticmethod
    def _capacity_scope_ref(profile: "ProfileSlotState") -> str:
        return profile.capacity_scope_ref or f"provider-profile:{profile.profile_id}"

    def _grant_metadata(
        self,
        lease_metadata: dict[str, Any],
        *,
        fencing_generation: int,
        profile: "ProfileSlotState | None" = None,
        lease_mode: "CredentialLeaseMode | None" = None,
    ) -> dict[str, Any]:
        """Stamp caller metadata with the manager-owned grant identity.

        The caller owns the compact evidence identity, the plan ref and the
        credential generation it admitted against. The manager owns the grant
        generation, the compatibility class (the ledger mode this lease
        coexists under) and the capacity-scope generation it was admitted
        against. Both halves are one durable identity.
        """

        if not self._durable_maintenance_queue:
            return dict(lease_metadata)
        stamped = {**lease_metadata, "fencingGeneration": fencing_generation}
        if not self._lease_transition_contract:
            return stamped
        if lease_mode is not None:
            stamped["compatibilityClass"] = CredentialLeaseMode(lease_mode).value
        if profile is not None:
            stamped["capacityScopeRef"] = self._capacity_scope_ref(profile)
            stamped["scopeGeneration"] = self._scope_generation_for(profile)
        return stamped

    def _fence_result(self, fencing_generation: int | None) -> dict[str, Any]:
        """Report the grant generation only when this manager actually fences.

        A history recorded before fenced grants keeps its exact grant payload,
        so no client is handed a generation the ledger never stored — quoting
        one back would be refused as stale.
        """

        if not self._durable_maintenance_queue or not fencing_generation:
            return {}
        return {"lease_fencing_generation": int(fencing_generation)}

    async def _await_restored_ledger(self) -> None:
        """Hold a handler until ``run()`` has restored the ledger.

        Signals and Updates delivered with a run's first workflow task execute
        before ``run()``, against empty in-memory state. Deciding there loses
        authority the ledger still records (see HANDLERS_AWAIT_RESTORE_PATCH).
        Once restored this returns without yielding, so ordinary deliveries
        keep their recorded command order.
        """

        if self._startup_restored:
            return
        if not self._workflow_patch_enabled(HANDLERS_AWAIT_RESTORE_PATCH):
            return
        await workflow.wait_condition(lambda: self._startup_restored)

    # -- Signals ---------------------------------------------------------------

    @workflow.signal
    async def prepare_shared_execution_plan(self, payload: dict[str, Any]) -> None:
        """Compile a dispatch-selected account while retaining its one grant.

        Only the existing durable lease owner can enrich an unused native
        grant. The persistence activity commits the plan, artifact authority
        and binding together; an uncertain result never authorizes native
        execution alongside a possibly committed shared plan.
        """
        await self._await_restored_ledger()
        owner = str(payload.get("owner_id") or "")
        run_id = str(payload.get("runId") or "")
        profile_id = str(payload.get("profile_id") or "")
        request_id = str((payload.get("request") or {}).get("idempotencyKey") or "")
        fence = payload.get("fencing_generation")
        if not owner or not run_id or not request_id:
            return

        def current_grant():
            profile = self._profiles.get(profile_id)
            metadata = (profile.lease_metadata.get(owner) or {}) if profile else {}
            if (
                profile is None or owner not in profile.current_leases
                or type(fence) is not int or fence < 1
                or profile.lease_fencing_generation(owner) != fence
                or metadata.get("runId") != run_id
            ):
                return None
            return profile

        result = {"disposition": "failed", "reason": "pool_grant_identity_conflict"}
        if not self._lease_transition_contract:
            result = {"disposition": "native", "reason": "retained_manager_has_no_fenced_plan_handoff"}
        elif current_grant() is not None:
            if self._lease_grant_is_pending(owner):
                await self._await_pending_grant_handoff(owner)
            if current_grant() is not None:
                self._begin_grant_handoff(owner)
                try:
                    result = await workflow.execute_activity(
                        "provider_profile.sync_slot_leases",
                        {"runtime_id": self._runtime_id, "action": "prepare_pool_plan", "leases": [payload]},
                        task_queue=ACTIVITY_TASK_QUEUE,
                        start_to_close_timeout=timedelta(seconds=60),
                        schedule_to_close_timeout=timedelta(seconds=180),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                    profile = current_grant()
                    if profile is None:
                        result = {"disposition": "failed", "reason": "pool_grant_released_during_preparation"}
                    elif result.get("disposition") == "shared":
                        profile.lease_metadata[owner] = {
                            **profile.lease_metadata[owner], **result["leaseMetadata"],
                        }
                        self._event_count += 1
                        self._has_new_events = True
                except Exception:
                    self._get_logger().exception("Selected pool plan preparation failed for %s", owner)
                    result = {"disposition": "failed", "reason": "pool_plan_preparation_unconfirmed"}
                finally:
                    self._end_grant_handoff(owner)
        await workflow.get_external_workflow_handle(owner, run_id=run_id).signal(
            "pool_plan_prepared", {**result, "requestId": request_id, "fencingGeneration": fence},
        )

    @workflow.signal
    async def request_slot(self, payload: dict[str, Any]) -> None:
        """An AgentRun requests a profile slot for this runtime family."""
        await self._await_restored_ledger()
        self._event_count += 1
        self._has_new_events = True
        priority = self._normalize_request_priority(payload.get("priority"))
        queue_order = self._normalize_queue_order(payload.get("queue_order"))
        queued_at = self._normalize_optional_string(payload.get("queued_at"))
        self._pending_requests_ordered = False
        if not workflow.patched(SLOT_HANDOFF_RESERVATION_PATCH):
            self._pending_requests.append(
                PendingRequest(
                    requester_workflow_id=payload["requester_workflow_id"],
                    runtime_id=payload.get("runtime_id", self._runtime_id or ""),
                    priority=priority,
                    queue_order=queue_order,
                    queued_at=queued_at,
                    execution_profile_ref=payload.get("execution_profile_ref"),
                    profile_selector=payload.get("profile_selector"),
                    purpose=self._lease_purpose(payload),
                    lease_metadata=self._safe_lease_metadata(payload),
                )
            )
            return
        request = PendingRequest(
            requester_workflow_id=payload["requester_workflow_id"],
            runtime_id=payload.get("runtime_id", self._runtime_id or ""),
            priority=priority,
            queue_order=queue_order,
            queued_at=queued_at,
            execution_profile_ref=payload.get("execution_profile_ref"),
            profile_selector=payload.get("profile_selector"),
            lease_group_id=self._normalize_optional_string(
                payload.get("lease_group_id")
            ),
            purpose=self._lease_purpose(payload),
            lease_metadata=self._safe_lease_metadata(payload),
        )
        for index, existing in enumerate(self._pending_requests):
            if existing.requester_workflow_id == request.requester_workflow_id:
                self._pending_requests[index] = request
                if workflow.patched(DB_AUTHORITATIVE_PROFILE_SYNC_PATCH):
                    self._profile_refresh_requested = True
                return
        self._pending_requests.append(request)
        if workflow.patched(DB_AUTHORITATIVE_PROFILE_SYNC_PATCH):
            self._profile_refresh_requested = True

    @workflow.signal
    async def release_slot(self, payload: dict[str, Any]) -> None:
        """An AgentRun releases its profile slot."""
        await self._await_restored_ledger()
        self._event_count += 1
        self._has_new_events = True
        profile_id = payload["profile_id"]
        requester_id = payload["requester_workflow_id"]
        profile = self._profiles.get(profile_id)
        released = False
        if (
            self._owner_release_ordering
            and payload.get("fencing_generation") is not None
        ):
            current_profile_id = self._profile_id_for_lease(requester_id)
            if current_profile_id is not None and current_profile_id != profile_id:
                # The same owner was re-admitted on another profile. A late
                # release for the earlier profile cannot revoke that authority
                # or create an obligation that blocks its current generation.
                return
        if profile and self._release_is_fenced_out(profile, requester_id, payload):
            # A duplicate or delayed release that quotes an older grant
            # generation must not free the lease the same deterministic owner
            # ID holds now. Dropping it here is the whole point of the fence:
            # the current holder keeps its authority and its own release still
            # works, because it quotes the current generation.
            self._get_logger().warning(
                "Ignoring a stale provider profile lease release for owner %s on "
                "profile %s; it names an earlier grant generation",
                requester_id,
                profile_id,
            )
            return
        released_generation = 0
        if self._lease_transition_contract:
            # MoonLadderStudios/MoonMind#3883: the durable ledger decides
            # whether this slot is reusable, so it is asked first. Freeing the
            # in-memory accounting before the write meant a failed release
            # published capacity the database still records as held.
            await self._release_slot_durably(
                profile_id=profile_id, requester_id=requester_id, payload=payload
            )
            return
        if profile:
            released_generation = profile.lease_fencing_generation(requester_id)
            released = profile.release(requester_id)
            if released:
                self._unindex_lease(requester_id)
                if self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH):
                    # The drain that a deferred scope move was waiting for:
                    # apply the persisted move without needing another sync.
                    self._apply_pending_scope_move(profile)
            # A release also withdraws any pending maintenance request from the
            # same owner, so a caller that gave up cannot hold the queue head.
            # Pre-marker histories never withdrew a waiter here, and doing so
            # would reopen admission — and schedule grants — at a history
            # position that recorded none.
            if self._durable_maintenance_queue:
                profile.dequeue_maintenance_waiter(requester_id)
        if workflow.patched(SLOT_HANDOFF_RESERVATION_PATCH):
            self._pending_requests = [
                req
                for req in self._pending_requests
                if req.requester_workflow_id != requester_id
            ]
            lease_group_id = self._normalize_optional_string(
                payload.get("lease_group_id")
            )
            handoff_ttl_seconds = self._coerce_handoff_ttl_seconds(
                payload.get("handoff_ttl_seconds")
            )
            if released and lease_group_id and handoff_ttl_seconds > 0:
                self._handoff_reservations[lease_group_id] = HandoffReservation(
                    profile_id=profile_id,
                    expires_at=(
                        workflow.now() + timedelta(seconds=handoff_ttl_seconds)
                    ).isoformat(),
                )
        # Always remove from DB regardless of whether profile exists in memory,
        # so stale rows don't survive profile removals or disablement.
        if workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
            await self._remove_lease_from_db(
                requester_id, fencing_generation=released_generation
            )

    async def _release_slot_durably(
        self,
        *,
        profile_id: str,
        requester_id: str,
        payload: dict[str, Any],
    ) -> str:
        """Release one slot, ledger first, and free capacity only if it says so.

        MoonLadderStudios/MoonMind#3883 acceptance 4: a release failure or a
        structured database error must not make capacity reusable. The typed
        outcome — not a log line — decides whether the in-memory accounting is
        allowed to follow.
        """

        profile = self._profiles.get(profile_id)
        fencing_generation = (
            profile.lease_fencing_generation(requester_id) if profile else 0
        )
        if self._owner_release_ordering:
            if requester_id in self._owner_releases_in_flight:
                return LeaseTransitionOutcome.RETRYABLE.value
            claimed_fence = payload.get("fencing_generation")
            if not fencing_generation and claimed_fence is not None:
                # The in-memory holder may already be gone. Preserve a delayed
                # release's fence instead of sending an unfenced wildcard to
                # the ledger, including after a rollover.
                try:
                    fencing_generation = int(claimed_fence)
                except (TypeError, ValueError):
                    return LeaseTransitionOutcome.STALE.value
                if fencing_generation <= 0:
                    return LeaseTransitionOutcome.STALE.value
            withdraw_pending = claimed_fence is None or (
                profile is not None and requester_id in profile.current_leases
            )
            pending_release = self._unresolved_releases.get(requester_id)
            same_release = (
                pending_release is not None
                and pending_release.get("kind", "owner_release") == "owner_release"
                and pending_release.get("profile_id") == profile_id
                and pending_release.get("fencing_generation") == fencing_generation
            )
            # Record before yielding: re-admission must not inherit the lease
            # being released, and a rollover must retain an unresolved write.
            self._unresolved_releases[requester_id] = {
                "profile_id": profile_id,
                "fencing_generation": fencing_generation,
                "outcome": LeaseTransitionOutcome.RETRYABLE.value,
                "retryable": True,
                "kind": "owner_release",
            }
            # Withdraw only requests that preceded this release. A retry can
            # enqueue the same owner while persistence is in flight; it must
            # survive and receive a fresh fenced grant after the release.
            if not same_release and withdraw_pending:
                self._pending_requests = [
                    req
                    for req in self._pending_requests
                    if req.requester_workflow_id != requester_id
                ]
                if profile:
                    profile.dequeue_maintenance_waiter(requester_id)
            self._owner_releases_in_flight.add(requester_id)
        try:
            outcome = await self._remove_lease_from_db(
                requester_id,
                fencing_generation=fencing_generation,
                profile_id=profile_id,
                reason="owner_release",
            )
        finally:
            self._owner_releases_in_flight.discard(requester_id)
        if outcome not in RELEASING_LEASE_OUTCOMES:
            self._record_unresolved_release(
                requester_id,
                profile_id=profile_id,
                fencing_generation=fencing_generation,
                outcome=outcome,
            )
            return outcome

        self._unresolved_releases.pop(requester_id, None)
        self._forget_cleanup_obligation(requester_id)
        released = False
        # Re-resolve: an awaited activity can be interleaved with a profile
        # refresh that replaced the object this handler started with.
        profile = self._profiles.get(profile_id)
        if profile:
            released = profile.release(requester_id)
            if released:
                self._unindex_lease(requester_id)
                if self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH):
                    # The drain that a deferred scope move was waiting for:
                    # apply the persisted move without needing another sync.
                    self._apply_pending_scope_move(profile)
            if not self._owner_release_ordering:
                # Retained histories withdrew requests after persistence.
                profile.dequeue_maintenance_waiter(requester_id)
        if not self._owner_release_ordering:
            self._pending_requests = [
                req
                for req in self._pending_requests
                if req.requester_workflow_id != requester_id
            ]
        lease_group_id = self._normalize_optional_string(
            payload.get("lease_group_id")
        )
        handoff_ttl_seconds = self._coerce_handoff_ttl_seconds(
            payload.get("handoff_ttl_seconds")
        )
        if released and lease_group_id and handoff_ttl_seconds > 0:
            self._handoff_reservations[lease_group_id] = HandoffReservation(
                profile_id=profile_id,
                expires_at=(
                    workflow.now() + timedelta(seconds=handoff_ttl_seconds)
                ).isoformat(),
            )
        if (released or self._owner_release_ordering) and self._durable_release_wakeup:
            # A concurrent confirmed cleanup may have removed the old lease;
            # finishing this handler still opens its readmission gate.
            # The loop may have consumed the release signal while awaiting
            # this write. Capacity became reusable only now; offer it without
            # waiting for the periodic timer. Unresolved outcomes never wake
            # the queue as though the lease were free.
            self._has_new_events = True
        return outcome

    @workflow.signal
    async def report_cleanup_verified(self, payload: dict[str, Any]) -> None:
        """Release a cleanup-requested slot after verified consumer teardown.

        MoonLadderStudios/MoonMind#1089: the designated cleanup owner — the
        existing AgentRun, runtime realizer, or janitor that performed the
        teardown, never a new cleanup engine — confirms the exact admitted
        consumer stopped. Only this signal (besides the owner's own
        ``release_slot``) may free a slot whose cleanup was requested. A
        terminal workflow, a NOT_FOUND lookup, a database tombstone, an
        accepted cancellation, or a lease timeout is not teardown evidence
        and never reaches the ledger through this path.
        """

        await self._await_restored_ledger()
        self._event_count += 1
        self._has_new_events = True
        lease_id = self._normalize_optional_string(
            payload.get("lease_id") or payload.get("requester_workflow_id")
        )
        profile_id = self._normalize_optional_string(payload.get("profile_id"))
        if not lease_id or not profile_id:
            self._get_logger().warning(
                "Ignoring a cleanup-verified report without lease and profile identity"
            )
            return
        profile = self._profiles.get(profile_id)
        if profile is None or lease_id not in profile.current_leases:
            # Idempotent redelivery for a slot that already came back, or a
            # report for unknown authority. Either way there is nothing to
            # free here; a late report must never touch a replacement holder.
            self._get_logger().warning(
                "Ignoring a cleanup-verified report for unknown or already "
                "released lease %s on profile %s",
                lease_id,
                profile_id,
            )
            return
        raw_fence = payload.get("fencing_generation")
        try:
            claimed_fence = int(raw_fence) if raw_fence is not None else 0
        except (TypeError, ValueError):
            self._get_logger().warning(
                "Ignoring a cleanup-verified report for lease %s on profile "
                "%s; it carries a malformed grant generation",
                lease_id,
                profile_id,
            )
            return
        held_fence = profile.lease_fencing_generation(lease_id)
        if held_fence and claimed_fence != held_fence:
            # A delayed report for a superseded generation must not free the
            # replacement holder's authority.
            self._get_logger().warning(
                "Ignoring a stale cleanup-verified report for lease %s on "
                "profile %s; it names generation %s but %s is held",
                lease_id,
                profile_id,
                claimed_fence,
                held_fence,
            )
            return
        evidence = payload.get("teardown_evidence")
        evidence = dict(evidence) if isinstance(evidence, dict) else {}
        if evidence.get("consumer_stopped") is not True:
            self._get_logger().warning(
                "Ignoring a cleanup-verified report for lease %s on profile "
                "%s without positive teardown evidence",
                lease_id,
                profile_id,
            )
            return
        admitted = profile.lease_metadata.get(lease_id) or {}
        for admitted_key, evidence_key in (
            ("evidenceIdentity", "evidence_identity"),
            ("runId", "run_id"),
        ):
            admitted_value = admitted.get(admitted_key)
            if admitted_value is None or admitted_value == "":
                continue
            if str(evidence.get(evidence_key) or "") != str(admitted_value):
                self._get_logger().warning(
                    "Ignoring a cleanup-verified report for lease %s on "
                    "profile %s; its %s does not match the admitted consumer",
                    lease_id,
                    profile_id,
                    evidence_key,
                )
                return
        await self._release_verified_cleanup(
            lease_id,
            profile_id=profile_id,
            fencing_generation=held_fence or claimed_fence,
            teardown_evidence=evidence,
        )

    async def _release_verified_cleanup(
        self,
        lease_id: str,
        *,
        profile_id: str,
        fencing_generation: int,
        teardown_evidence: dict[str, Any],
        _reason: str = "cleanup_verified",
    ) -> str:
        """Free a cleanup-requested slot from positive teardown evidence.

        The ledger only releases rows already in the capacity-consuming
        ``cleanup_requested`` state, quoting the acquired fence. A stale or
        failed release keeps the slot spent and becomes a retryable
        obligation or reconciliation evidence — it never frees replacement
        authority.
        """

        try:
            result = await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {
                    "runtime_id": self._runtime_id,
                    "leases": [
                        {
                            "lease_id": lease_id,
                            "profile_id": profile_id,
                            "fencing_generation": int(fencing_generation or 0),
                            "reason": _reason,
                            "teardown_evidence": dict(teardown_evidence),
                        }
                    ],
                    "action": "release_verified",
                },
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                ),
            )
        except Exception:
            self._get_logger().warning(
                "Failed to release verified lease %s from DB", lease_id
            )
            outcome = LeaseTransitionOutcome.RETRYABLE.value
            self._record_unresolved_release(
                lease_id,
                profile_id=profile_id,
                fencing_generation=int(fencing_generation or 0),
                outcome=outcome,
                kind="verified_cleanup",
                teardown_evidence=dict(teardown_evidence),
            )
            return outcome
        outcome = self._release_outcome(result, lease_id)
        if outcome not in RELEASING_LEASE_OUTCOMES:
            self._record_unresolved_release(
                lease_id,
                profile_id=profile_id,
                fencing_generation=int(fencing_generation or 0),
                outcome=outcome,
                kind="verified_cleanup",
                teardown_evidence=dict(teardown_evidence),
            )
            return outcome
        self._unresolved_releases.pop(lease_id, None)
        self._forget_cleanup_obligation(lease_id)
        # Re-resolve: an awaited activity can be interleaved with a profile
        # refresh that replaced the object this handler started with.
        profile = self._profiles.get(profile_id)
        if profile is not None and profile.release(lease_id):
            self._unindex_lease(lease_id)
            self._has_new_events = True
            self._get_logger().warning(
                "Released slot for profile %s after verified teardown of %s",
                profile_id,
                lease_id,
            )
        return outcome

    def _record_unresolved_release(
        self,
        lease_id: str,
        *,
        profile_id: str,
        fencing_generation: int,
        outcome: str,
        kind: str = "owner_release",
        teardown_evidence: dict[str, Any] | None = None,
        reason: str | None = None,
    ) -> None:
        """Keep the slot spent and classify why the release did not resolve.

        ``retryable`` is transient: the same stable lease identity is re-driven
        on the next loop. ``stale`` and ``conflict`` mean the ledger describes a
        different authority than this manager believes it holds; retrying that
        forever cannot converge, so it becomes actionable reconciliation
        evidence instead. Either way the slot stays unavailable.
        """

        existing = self._unresolved_releases.get(lease_id, {})
        if (
            self._owner_release_ordering
            and kind != "owner_release"
            and existing.get("kind") == "owner_release"
            and int(existing.get("fencing_generation") or 0) >= fencing_generation
        ):
            # A same-generation or older cleanup completion cannot replace
            # the owner's stronger release obligation. A newer cleanup may
            # replace diagnostic evidence from an obsolete owner generation.
            return
        retryable = outcome == LeaseTransitionOutcome.RETRYABLE.value
        entry: dict[str, Any] = {
            "profile_id": profile_id,
            "fencing_generation": fencing_generation,
            "outcome": outcome,
            "retryable": retryable,
            "kind": kind,
        }
        if teardown_evidence is not None:
            entry["teardown_evidence"] = dict(teardown_evidence)
        if reason is not None:
            # MoonLadderStudios/MoonMind#1089: a cleanup request that never
            # resolved retries as the same fenced request_cleanup — never as
            # a capacity-freeing owner release — so its original reason rolls
            # over with it.
            entry["reason"] = str(reason)
        self._unresolved_releases[lease_id] = entry
        if not retryable:
            self._record_lease_index_conflict(
                "unresolved_release",
                lease_id=lease_id,
                profile_id=profile_id,
                existing=outcome,
            )
        self._get_logger().warning(
            "Provider profile lease release for owner %s on profile %s is "
            "unresolved (%s); capacity stays unavailable",
            lease_id,
            profile_id,
            outcome,
        )

    async def _retry_unresolved_releases(self) -> None:
        """Re-drive releases whose durable outcome never resolved."""

        if not self._unresolved_releases:
            return
        for requester_id in sorted(self._unresolved_releases):
            pending = self._unresolved_releases.get(requester_id)
            if (
                pending is None
                or not pending.get("retryable", True)
                or requester_id in self._owner_releases_in_flight
            ):
                continue
            if pending.get("kind") == "verified_cleanup":
                # A verified-teardown release retries through the same
                # cleanup-gated ledger transition with its original evidence:
                # re-driving it as an owner release would bypass the
                # cleanup-requested precondition.
                outcome = await self._release_verified_cleanup(
                    requester_id,
                    profile_id=str(pending.get("profile_id") or ""),
                    fencing_generation=int(pending.get("fencing_generation") or 0),
                    teardown_evidence=dict(pending.get("teardown_evidence") or {}),
                    _reason="cleanup_verified_retry",
                )
                if outcome not in RELEASING_LEASE_OUTCOMES:
                    self._record_unresolved_release(
                        requester_id,
                        profile_id=str(pending.get("profile_id") or ""),
                        fencing_generation=int(
                            pending.get("fencing_generation") or 0
                        ),
                        outcome=outcome,
                        kind="verified_cleanup",
                        teardown_evidence=dict(
                            pending.get("teardown_evidence") or {}
                        ),
                    )
                    continue
                self._unresolved_releases.pop(requester_id, None)
                self._forget_cleanup_obligation(requester_id)
                profile = self._profiles.get(str(pending.get("profile_id") or ""))
                if profile and profile.release(requester_id):
                    self._unindex_lease(requester_id)
                    self._has_new_events = True
                continue
            if pending.get("kind") == "cleanup_request":
                # MoonLadderStudios/MoonMind#1089: a cleanup request whose
                # durable outcome never resolved retries as the same fenced
                # request_cleanup with its original reason. Re-driving it as
                # an owner release would free a consumer that may still be
                # running, bypassing the verified-teardown ordering.
                reason = str(pending.get("reason") or "cleanup_requested")
                profile = self._profiles.get(str(pending.get("profile_id") or ""))
                if profile is None or requester_id not in profile.current_leases:
                    continue
                outcome = await self._request_lease_cleanup(
                    requester_id,
                    profile_id=str(pending.get("profile_id") or ""),
                    fencing_generation=int(pending.get("fencing_generation") or 0),
                    reason=reason,
                )
                if outcome == LeaseTransitionOutcome.CLEANUP_REQUESTED.value:
                    self._unresolved_releases.pop(requester_id, None)
                    self._cleanup_requested_leases.add(requester_id)
                    self._cleanup_request_reasons[requester_id] = reason
                    self._cleanup_delivery_attempts.setdefault(requester_id, 0)
                    self._has_new_events = True
                    continue
                if outcome == LeaseTransitionOutcome.ALREADY_RELEASED.value:
                    self._unresolved_releases.pop(requester_id, None)
                    self._forget_cleanup_obligation(requester_id)
                    profile = self._profiles.get(str(pending.get("profile_id") or ""))
                    if profile is not None and profile.release(requester_id):
                        self._unindex_lease(requester_id)
                        self._has_new_events = True
                    continue
                self._record_unresolved_release(
                    requester_id,
                    profile_id=str(pending.get("profile_id") or ""),
                    fencing_generation=int(pending.get("fencing_generation") or 0),
                    outcome=outcome,
                    kind="cleanup_request",
                    reason=reason,
                )
                continue
            if self._owner_release_ordering:
                self._owner_releases_in_flight.add(requester_id)
            try:
                outcome = await self._remove_lease_from_db(
                    requester_id,
                    fencing_generation=int(pending.get("fencing_generation") or 0),
                    profile_id=str(pending.get("profile_id") or ""),
                    reason="owner_release_retry",
                )
            finally:
                self._owner_releases_in_flight.discard(requester_id)
            if outcome not in RELEASING_LEASE_OUTCOMES:
                self._record_unresolved_release(
                    requester_id,
                    profile_id=str(pending.get("profile_id") or ""),
                    fencing_generation=int(pending.get("fencing_generation") or 0),
                    outcome=outcome,
                )
                continue
            self._unresolved_releases.pop(requester_id, None)
            self._forget_cleanup_obligation(requester_id)
            profile = self._profiles.get(str(pending.get("profile_id") or ""))
            if profile and profile.release(requester_id):
                self._unindex_lease(requester_id)
                self._has_new_events = True

    def _release_is_fenced_out(
        self,
        profile: ProfileSlotState,
        requester_id: str,
        payload: dict[str, Any],
    ) -> bool:
        """Whether this release names a grant generation that is already gone.

        A release that carries no generation is honoured as-is. Releases sent
        by callers whose handle predates fenced grants must keep working, or a
        rollout would leak capacity for every lease already in flight. A
        release that carries a malformed generation is ignored instead: only
        an absent field receives legacy behavior, while a present invalid
        value fails closed so it cannot bypass the fence.
        """

        if not self._durable_maintenance_queue:
            return False
        raw = payload.get("fencing_generation")
        if raw is None:
            return False
        try:
            claimed = int(raw)
        except (TypeError, ValueError):
            # A present but malformed generation fails closed. Only an absent
            # field receives legacy unfenced behavior; a corrupted or
            # untrusted payload must not bypass the stale-release fence by
            # supplying an invalid value. Ignoring the release keeps the
            # current holder's authority intact.
            self._get_logger().warning(
                "Ignoring a provider profile lease release for owner %s on "
                "profile %s; it carries a malformed grant generation",
                requester_id,
                profile.profile_id,
            )
            return True
        held = profile.lease_fencing_generation(requester_id)
        if held == 0:
            # Nothing fenced is held under this owner: either it was already
            # released, or it predates fenced grants. Fall through so the
            # normal (idempotent) release path runs.
            return False
        return claimed != held

    @workflow.signal
    async def withdraw_maintenance_waiter(self, payload: dict[str, Any]) -> None:
        """Withdraw one caller's pending exclusive-maintenance request.

        The client sends this when its bounded rollover-reattach budget is
        exhausted. Every rollover deliberately preserves the request's queue
        entry, and after the client gives up no handler remains to reattach
        it \u2014 without an explicit withdrawal the entry would hold the queue
        head and block every consumer behind it until the abandonment timeout.
        Withdrawing touches only the waiter record: a held lease is never
        released here, so a grant that won the race against the give-up keeps
        its authority.
        """
        await self._await_restored_ledger()
        self._event_count += 1
        self._has_new_events = True
        owner_id = self._normalize_optional_string(
            payload.get("requester_workflow_id") or payload.get("owner_id")
        )
        if not owner_id:
            return
        profile_id = self._normalize_optional_string(payload.get("profile_id"))
        if profile_id is not None and profile_id in self._profiles:
            self._profiles[profile_id].dequeue_maintenance_waiter(owner_id)
            return
        for profile in self._profiles.values():
            if profile.dequeue_maintenance_waiter(owner_id):
                return

    @workflow.signal
    async def report_cooldown(self, payload: dict[str, Any]) -> None:
        """Report a 429-triggered cooldown on a profile."""
        await self._await_restored_ledger()
        self._event_count += 1
        self._has_new_events = True
        profile_id = payload["profile_id"]
        profile = self._profiles.get(profile_id)
        if not profile:
            return
        if not workflow.patched(PROVIDER_CAPACITY_SCOPE_PATCH):
            cooldown_seconds = payload.get(
                "cooldown_seconds",
                profile.cooldown_after_429_seconds,
            )
            now = workflow.now()
            if profile.purpose_aware_capacity:
                # Adaptive backpressure: trade concurrency before availability.
                # The configured ceiling and the pending queue are untouched.
                withdraw = profile.rate_limit_requires_withdrawal()
                lowered = profile.apply_rate_limit_backpressure(now)
                self._get_logger().warning(
                    "Provider profile %s lowered effective admission to %d of %d "
                    "after a rate-limit report",
                    profile_id,
                    lowered,
                    profile.configured_capacity,
                )
                if not withdraw:
                    return
            cooldown_until = now + timedelta(seconds=cooldown_seconds)
            profile.cooldown_until = cooldown_until.isoformat()
            return
        now = workflow.now()
        failure_class = str(payload.get("failure_class") or "rate_limit").strip()
        if failure_class not in {"rate_limit", "429", "provider_rate_limit"}:
            # Profile-specific credential errors must not reduce a shared scope.
            cooldown_seconds = payload.get(
                "cooldown_seconds", profile.cooldown_after_429_seconds
            )
            capacity_failure = failure_class in {"capacity", "provider_capacity"}
            deadline = (
                self._reported_provider_deadline(payload, now) if capacity_failure else None
            )
            if deadline is None:
                deadline = now + timedelta(seconds=cooldown_seconds)
            profile.cooldown_until = deadline.isoformat()
            profile.cooldown_reason = (
                "capacity_wait" if capacity_failure else "observation_unavailable"
            )
            return
        if self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH):
            self._report_scope_throttle(profile_id, profile, payload, now)
            return
        retry_after = payload.get("retry_after_seconds")
        try:
            retry_after_seconds = int(retry_after) if retry_after is not None else None
        except (TypeError, ValueError):
            retry_after_seconds = None
        if retry_after_seconds is None:
            retry_after_seconds = int(
                payload.get("cooldown_seconds", profile.cooldown_after_429_seconds)
            )
        scope_ref = (
            str(payload.get("capacity_scope_ref") or "").strip()
            or profile.capacity_scope_ref
            or f"provider-profile:{profile_id}"
        )
        report_id = payload.get("report_id") or payload.get("idempotency_key")
        self._apply_scope_rate_limit(
            scope_ref=scope_ref,
            retry_after_seconds=retry_after_seconds,
            report_id=str(report_id) if report_id else None,
            now=now,
        )
        profile.effective_limit = max(1, profile.effective_limit // 2) if profile.effective_limit else max(1, profile.max_parallel_runs // 2)
        profile.cooldown_until = (now + timedelta(seconds=max(1, min(3600, int(retry_after_seconds))))).isoformat()

    def _reported_provider_deadline(
        self, payload: dict[str, Any], now: datetime
    ) -> datetime | None:
        """Prefer the provider's retry interval or absolute reset over inferred backoff."""
        retry_after = payload.get("retry_after_seconds")
        reset_at = payload.get("reset_at")
        if retry_after is None and not reset_at:
            return None
        if not self._workflow_patch_enabled(PROVIDER_RESET_DEADLINE_PATCH):
            return None
        reset_deadline = _snapshot_time(reset_at)
        try:
            seconds = int(retry_after)
            return now + timedelta(seconds=seconds) if seconds > 0 else reset_deadline
        except (TypeError, ValueError, OverflowError):
            return reset_deadline

    def _report_scope_throttle(
        self,
        profile_id: str,
        profile: ProfileSlotState,
        payload: dict[str, Any],
        now: datetime,
    ) -> None:
        """Apply one validated throttle report to the shared scope only.

        MoonLadderStudios/MoonMind#3882: the capacity scope is the single
        throttle owner. There is no duplicate per-profile halving because
        profile admission already gates on scope availability
        (:meth:`_profile_admitted_by_capacity`), so a scope episode is the
        whole transition. Reports are validated against the actual attempt,
        Profile, acquired scope, and generation: contradictory enriched
        fields fail closed while minimal legacy payloads (profile plus
        cooldown) keep working. Deduplication covers the whole transition
        through the report identity, and halving is edge-triggered per
        cooldown episode so delayed or conflicting redelivery cannot
        repeatedly halve allowance — while a valid later provider deadline
        is still honored.
        """

        report_id = payload.get("report_id") or payload.get("idempotency_key")
        report_key = str(report_id).strip() if report_id else ""
        if report_key and report_key in self._seen_rate_limit_reports:
            # Duplicate delivery of an already-applied report: no re-halving
            # and no deadline extension.
            return
        retry_after = payload.get("retry_after_seconds")
        try:
            retry_after_seconds = int(retry_after) if retry_after is not None else None
        except (TypeError, ValueError):
            retry_after_seconds = None
        if retry_after_seconds is None:
            try:
                retry_after_seconds = int(
                    payload.get("cooldown_seconds", profile.cooldown_after_429_seconds)
                )
            except (TypeError, ValueError):
                retry_after_seconds = int(profile.cooldown_after_429_seconds)
        current_scope_ref = (
            profile.capacity_scope_ref or f"provider-profile:{profile_id}"
        )
        requested_scope_ref = str(payload.get("capacity_scope_ref") or "").strip()
        if requested_scope_ref and requested_scope_ref != current_scope_ref:
            # A report naming a budget this profile is not admitted against
            # must not spend another scope's allowance.
            self._get_logger().warning(
                "Ignoring throttle report for profile %s naming scope %s "
                "while admitted against scope %s",
                profile_id,
                requested_scope_ref,
                current_scope_ref,
            )
            return
        owner_id: str | None = None
        for key in (
            "requester_workflow_id",
            "requesterWorkflowId",
            "owner_id",
            "ownerId",
            "lease_id",
            "leaseId",
        ):
            candidate = payload.get(key)
            if candidate:
                owner_id = str(candidate).strip() or None
                if owner_id:
                    break
        if owner_id:
            if (
                owner_id not in profile.current_leases
                and owner_id not in self._uncommitted_lease_grants
            ):
                # Delayed or misdirected report for an attempt this profile
                # does not hold: it cannot halve allowance or extend cooldown.
                self._get_logger().warning(
                    "Ignoring throttle report for profile %s from attempt %s "
                    "with no held lease",
                    profile_id,
                    owner_id,
                )
                return
        if self._shared_scope_record_missing(current_scope_ref):
            # No configured record for this shared scope: fail closed
            # instead of materializing derived capacity to throttle.
            self._get_logger().warning(
                "Ignoring throttle report for profile %s: scope %s has no "
                "configured record",
                profile_id,
                current_scope_ref,
            )
            return
        scope = self._ensure_scope(current_scope_ref)
        reported_generation = payload.get(
            "scope_generation", payload.get("scopeGeneration")
        )
        try:
            reported_generation = (
                int(reported_generation)
                if reported_generation is not None
                else None
            )
        except (TypeError, ValueError):
            reported_generation = None
        if (
            reported_generation is not None
            and reported_generation < scope.generation
        ):
            # Superseded report from before the current scope policy.
            self._get_logger().warning(
                "Ignoring superseded throttle report for scope %s "
                "(report generation %d < %d)",
                current_scope_ref,
                reported_generation,
                scope.generation,
            )
            return
        if report_key:
            self._seen_rate_limit_reports.append(report_key)
            del self._seen_rate_limit_reports[:-500]
        if scope.backpressure_state == "disabled":
            # Disabled allowance stays disabled: a throttle report cannot
            # halve it further or arm a cooldown whose later expiry could be
            # misread as recovery. The report identity is recorded above so
            # redelivery stays idempotent.
            self._get_logger().warning(
                "Ignoring throttle report for disabled scope %s",
                current_scope_ref,
            )
            return
        self._apply_scope_rate_limit(
            scope_ref=current_scope_ref,
            retry_after_seconds=retry_after_seconds,
            provider_deadline=self._reported_provider_deadline(payload, now),
            report_id=None,
            now=now,
        )

    @workflow.signal
    def sync_profiles(self, payload: dict[str, Any]) -> None:
        """Request a provider-profile refresh from the authoritative DB snapshot.

        The signal payload shape is preserved for in-flight workflow
        compatibility, but new executions intentionally ignore embedded profile
        rows. Profile existence and enabled/default state must come from the
        provider_profile.list activity so stray or stale signal payloads cannot
        poison slot assignment.
        """
        self._event_count += 1
        self._has_new_events = True
        if workflow.patched(DB_AUTHORITATIVE_PROFILE_SYNC_PATCH):
            self._profile_refresh_requested = True
            return
        profiles_data = payload.get("profiles", [])
        self._apply_profile_sync(profiles_data)

    # No production code sends ``shutdown``; tests use it to stop the manager.
    # It stays registered because the retained history
    # provider_profile_manager_maintenance_before_purge.json records it, and a
    # manager history that recorded it cannot replay without the handler.
    @workflow.signal
    def shutdown(self) -> None:
        """Gracefully shut down the manager."""
        self._shutdown_requested = True
        self._has_new_events = True

    @workflow.update(name="AcquireSlotV2")
    async def acquire_slot_v2(self, payload: SlotAcquirePayload) -> dict[str, Any]:
        """Reserve capacity only while the Activity's parent workflow is live."""

        return await self._acquire_slot(payload)

    async def _acquire_slot(self, payload: SlotAcquirePayload) -> dict[str, Any]:
        """Reserve and return a slot without requiring a callback signal.

        Activity-owned workloads cannot receive ``slot_assigned``. This update
        keeps those callers on the same manager-owned capacity ledger while
        preserving the existing signal protocol for AgentRun workflows.
        """

        await self._await_restored_ledger()
        requester_id = self._normalize_optional_string(
            payload.get("requester_workflow_id")
        )
        if requester_id is None:
            raise exceptions.ApplicationError(
                "requester_workflow_id is required", non_retryable=True
            )
        runtime_id = self._normalize_optional_string(payload.get("runtime_id"))
        if runtime_id is None:
            raise exceptions.ApplicationError(
                "runtime_id is required", non_retryable=True
            )

        selector = self._normalize_selector(payload.get("profile_selector"))
        execution_profile_ref = self._normalize_optional_string(
            payload.get("execution_profile_ref")
        )
        lease_group_id = self._normalize_optional_string(payload.get("lease_group_id"))
        purpose = self._lease_purpose(payload)
        lease_metadata = self._safe_lease_metadata(payload)

        while not self._shutdown_requested and not self._rollover_requested:
            await self._assert_activity_lease_owner_running(lease_metadata)
            if self._owner_release_ordering and self._lease_grant_is_pending(
                requester_id
            ):
                # A concurrent confirmed cleanup may already have removed the
                # old lease. Its owner-release handler still must finish before
                # this deterministic owner can acquire replacement authority.
                await self._await_pending_grant_handoff(requester_id)
                continue
            existing_profile_id = self._profile_id_for_lease(requester_id)
            if existing_profile_id is not None:
                if self._lease_grant_is_pending(requester_id):
                    # Another handler reserved this identity but its grant has
                    # not committed. Reporting ``already_held`` here would
                    # publish authority the ledger may never hold.
                    await self._await_pending_grant_handoff(requester_id)
                    continue
                return {
                    "profile_id": existing_profile_id,
                    "lease_id": requester_id,
                    "already_held": True,
                    "lease_mode": CredentialLeaseMode.SHARED_EXECUTION.value,
                    **self._fence_result(
                        self._profiles[existing_profile_id].lease_fencing_generation(
                            requester_id
                        )
                    ),
                }

            now = workflow.now()
            self._clear_expired_handoff_reservations(now)
            self._clear_expired_cooldowns()
            profile = self._find_available_profile(
                selector=selector,
                execution_profile_ref=execution_profile_ref,
                lease_group_id=lease_group_id,
            )
            fencing_generation = (
                self._next_fencing_generation() if profile is not None else 0
            )
            grant_metadata = self._grant_metadata(
                lease_metadata,
                fencing_generation=fencing_generation,
                profile=profile,
                lease_mode=CredentialLeaseMode.SHARED_EXECUTION,
            )
            if profile and profile.reserve(
                requester_id,
                now,
                purpose=purpose,
                metadata=grant_metadata,
            ):
                # The in-memory reservation is tentative until the grant
                # activity commits it. Marking the handoff keeps a concurrent
                # identical caller — and a Continue-As-New snapshot — from
                # treating it as usable authority
                # (MoonLadderStudios/MoonMind#3883).
                self._begin_grant_handoff(requester_id)
                try:
                    self._index_lease(profile.profile_id, requester_id, requester_id)
                    if workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
                        persisted = await self._persist_lease_grant(
                            profile,
                            requester_id,
                            purpose=purpose,
                            metadata=grant_metadata,
                        )
                        if (
                            workflow.patched(DURABLE_LEASE_GRANT_PATCH)
                            and not persisted
                        ):
                            profile.release(requester_id)
                            self._unindex_lease(requester_id)
                            raise exceptions.ApplicationError(
                                "Provider profile lease persistence failed before direct grant",
                                type="ProviderProfileLeasePersistenceFailed",
                            )
                    self._has_new_events = True
                    return {
                        "profile_id": profile.profile_id,
                        "lease_id": requester_id,
                        "already_held": False,
                        "lease_mode": CredentialLeaseMode.SHARED_EXECUTION.value,
                        **self._fence_result(fencing_generation),
                    }
                finally:
                    self._end_grant_handoff(requester_id)

            self._execution_waiters[requester_id] = (execution_profile_ref, selector)
            if self._usage_observation_holds():
                # Wake the loop so a probe on this credential home yields now.
                self._has_new_events = True
            try:
                await workflow.wait_condition(
                    lambda: (
                        self._shutdown_requested
                        or self._rollover_requested
                        or self._profile_id_for_lease(requester_id) is not None
                        or self._has_available_profile(
                            selector=selector,
                            execution_profile_ref=execution_profile_ref,
                            lease_group_id=lease_group_id,
                        )
                    ),
                    timeout=timedelta(seconds=60),
                )
            except TimeoutError:
                # Periodic wake-up: re-check capacity, cooldowns, and shutdown.
                continue
            finally:
                self._execution_waiters.pop(requester_id, None)

        if self._rollover_requested:
            # An acquisition still waiting for capacity would otherwise hold the
            # manager's rollover open and then be dropped anyway. Detaching it
            # is safe because the request is idempotent on its owner ID: the
            # resubmission either observes the lease it was already granted or
            # takes its place in the same queue.
            raise exceptions.ApplicationError(
                "provider profile manager is rolling over; resubmit the same "
                "owner request against the successor run",
                type=MANAGER_ROLLOVER_ERROR_TYPE,
            )
        raise exceptions.ApplicationError(
            "provider profile manager is shutting down", non_retryable=True
        )

    async def _assert_activity_lease_owner_running(
        self, lease_metadata: dict[str, Any]
    ) -> None:
        """Reject a late Activity-owned grant once its parent is terminal."""

        if lease_metadata.get("ownerIsWorkflow") is not False:
            return
        owner_workflow_id = self._normalize_optional_string(
            lease_metadata.get("workflowId")
        )
        if owner_workflow_id is None:
            raise exceptions.ApplicationError(
                "Activity-owned provider lease requires workflowId authority",
                type="ProviderProfileLeaseOwnerMissing",
                non_retryable=True,
            )
        statuses = await self._verify_workflow_statuses([owner_workflow_id])
        if statuses is None:
            raise exceptions.ApplicationError(
                "Unable to verify provider lease owner workflow",
                type="ProviderProfileLeaseOwnerVerificationFailed",
            )
        status = statuses.get(owner_workflow_id)
        if status is not None and not status.get("running", True):
            raise exceptions.ApplicationError(
                "Provider lease owner workflow is terminal",
                type="ProviderProfileLeaseOwnerTerminal",
                non_retryable=True,
            )

    @workflow.update(name="AcquireCredentialMaintenanceLease")
    async def acquire_credential_maintenance_lease(
        self, payload: SlotAcquirePayload
    ) -> dict[str, Any]:
        """Acquire exact-profile credential authority for validation or maintenance.

        The ledger mode is derived from the declared purpose and the profile's
        durable credential contract, never from caller-supplied policy:

        * ``single_flight_validation`` — a credentialless profile has no shared
          mutable authentication state, so one holder per exact evidence
          identity is sufficient. It consumes no execution slot and imposes no
          capacity-one requirement (MoonLadderStudios/MoonMind#3878 invariant 3).
        * ``exclusive_maintenance`` — blocks new consumers and waits for every
          existing credential consumer to drain (invariant 4).
        """

        # Before restore the ledger has no consumers, so an exclusive grant
        # here could sit beside a live lease the snapshot still records.
        await self._await_restored_ledger()
        requester_id = self._normalize_optional_string(
            payload.get("requester_workflow_id") or payload.get("owner_id")
        )
        runtime_id = self._normalize_optional_string(payload.get("runtime_id"))
        profile_id = self._normalize_optional_string(
            payload.get("execution_profile_ref")
        )
        if not requester_id or not runtime_id or not profile_id:
            raise exceptions.ApplicationError(
                "maintenance lease requires requester_workflow_id, runtime_id, and exact profile",
                non_retryable=True,
            )
        if payload.get("profile_selector"):
            raise exceptions.ApplicationError(
                "maintenance lease does not allow profile selectors",
                non_retryable=True,
            )
        purpose = self._lease_purpose(payload, maintenance=True)
        if purpose == _USAGE_OBSERVATION:
            # Observation must never queue behind or ahead of real work.
            raise exceptions.ApplicationError(
                "usage observation is granted only by "
                "TryAcquireUsageObservationLease",
                non_retryable=True,
            )
        requested_identity = self._normalize_optional_string(
            self._safe_lease_metadata(payload).get("evidenceIdentity")
        )
        if self._lease_grant_is_pending(requester_id):
            # A concurrent identical caller reserved this identity but its
            # grant is not committed. Join the committed result instead of
            # inheriting a pending reservation.
            await self._await_pending_grant_handoff(requester_id)
        existing_profile_id = self._profile_id_for_lease(requester_id)
        if existing_profile_id is not None:
            if existing_profile_id != profile_id:
                raise exceptions.ApplicationError(
                    "lease owner already holds a different profile",
                    non_retryable=True,
                )
            held = self._profiles[profile_id]
            # MoonLadderStudios/MoonMind#3879: an owner ID is authority for the
            # exact request it was granted for. A second request that reuses it
            # for a different purpose or a different evidence identity is not
            # the same work, so it fails closed instead of inheriting authority
            # the manager never granted.
            if self._durable_maintenance_queue:
                held_purpose = held.lease_purpose(requester_id)
                if held_purpose != purpose:
                    raise exceptions.ApplicationError(
                        "lease owner already holds this profile for a different purpose",
                        type="ProviderProfileLeaseIdentityConflict",
                        non_retryable=True,
                    )
                held_identity = held.lease_evidence_identity(requester_id)
                if (
                    requested_identity is not None
                    and held_identity is not None
                    and requested_identity != held_identity
                ):
                    raise exceptions.ApplicationError(
                        "lease owner already holds this profile for a "
                        "different evidence identity",
                        type="ProviderProfileLeaseIdentityConflict",
                        non_retryable=True,
                    )
            return {
                "profile_id": profile_id,
                "lease_id": requester_id,
                "already_held": True,
                "lease_mode": self._credential_lease_mode(held, purpose).value,
                **self._fence_result(held.lease_fencing_generation(requester_id)),
            }
        profile = self._profiles.get(profile_id)
        if profile is None:
            profile = ProfileSlotState(
                profile_id=profile_id,
                max_parallel_runs=1,
                cooldown_after_429_seconds=900,
                rate_limit_policy="backoff",
                enabled=False,
                launch_ready=False,
                purpose_aware_capacity=self._purpose_aware_capacity_ledger,
                capacity_scope_ref=f"provider-profile:{profile_id}",
                effective_limit=1,
            )
            self._profiles[profile_id] = profile
        mode = self._credential_lease_mode(profile, purpose)
        if mode is CredentialLeaseMode.SINGLE_FLIGHT_VALIDATION:
            return await self._acquire_single_flight_validation_lease(
                profile=profile,
                requester_id=requester_id,
                purpose=purpose,
                payload=payload,
            )
        if profile.max_parallel_runs != 1 and not profile.purpose_aware_capacity:
            raise exceptions.ApplicationError(
                "credential maintenance requires exclusive profile capacity",
                non_retryable=True,
            )
        return await self._acquire_exclusive_maintenance_lease(
            profile=profile,
            requester_id=requester_id,
            purpose=purpose,
            payload=payload,
        )

    def _credential_lease_mode(
        self, profile: ProfileSlotState, purpose: str
    ) -> "CredentialLeaseMode":
        """Return the ledger mode for one acquisition against this profile."""

        if not self._purpose_aware_capacity_ledger:
            return (
                CredentialLeaseMode.EXCLUSIVE_MAINTENANCE
                if CredentialLeasePurpose(purpose).is_maintenance
                else CredentialLeaseMode.SHARED_EXECUTION
            )
        return credential_lease_mode(
            purpose=purpose,
            credentialless=credential_source_is_credentialless(
                profile.credential_source
            ),
        )

    async def _acquire_single_flight_validation_lease(
        self,
        *,
        profile: ProfileSlotState,
        requester_id: str,
        purpose: str,
        payload: SlotAcquirePayload,
    ) -> dict[str, Any]:
        """Grant one credentialless validation lease per exact evidence identity.

        The owner ID is derived from the evidence identity by the caller, so a
        second concurrent maintainer computing the same identity observes
        ``already_held`` and stands down instead of re-probing the provider.

        A validation lease is still a credential consumer, so it queues behind
        exclusive credential maintenance rather than running concurrently with
        credential mutation and publishing evidence for stale state.

        Validation consumes provider capacity, so the single-flight path waits
        on the same shared-scope condition as the exclusive path: granting a
        catalog probe while the shared scope is saturated or cooling down
        would exceed the configured provider ceiling and add traffic during
        rate-limit recovery.
        """

        profile_id = profile.profile_id
        lease_metadata = self._safe_lease_metadata(payload)
        scope_gated = self._maintenance_consumes_scope(purpose)

        def _blocked() -> bool:
            current = self._profiles.get(profile_id)
            if current is None:
                return False
            if current.exclusive_maintenance_active:
                return True
            return scope_gated and not self._profile_scope_available(current)

        while (
            not self._shutdown_requested
            and not self._rollover_requested
            and _blocked()
        ):
            try:
                await workflow.wait_condition(
                    lambda: (
                        self._shutdown_requested
                        or self._rollover_requested
                        or not _blocked()
                    ),
                    timeout=timedelta(seconds=60),
                )
            except TimeoutError:
                continue
        if self._shutdown_requested:
            raise exceptions.ApplicationError(
                "provider profile manager is shutting down", non_retryable=True
            )
        if self._rollover_requested:
            raise exceptions.ApplicationError(
                "provider profile manager is rolling over; resubmit the same "
                "owner request to reattach to this validation identity",
                type=MANAGER_ROLLOVER_ERROR_TYPE,
            )

        # A profile refresh may have replaced the object this handler was
        # started with, so re-resolve it rather than reserving against a
        # detached copy the manager no longer publishes.
        profile = self._profiles.get(profile_id) or profile
        fencing_generation = self._next_fencing_generation()
        grant_metadata = self._grant_metadata(
            lease_metadata,
            fencing_generation=fencing_generation,
            profile=profile,
            lease_mode=CredentialLeaseMode.SINGLE_FLIGHT_VALIDATION,
        )
        if not profile.reserve_unmetered(
            requester_id,
            workflow.now(),
            purpose=purpose,
            metadata=grant_metadata,
            purpose_bounded_expiry=workflow.patched(VALIDATION_LEASE_EXPIRY_PATCH),
        ):
            # The identity is already held by an in-flight validator.
            return {
                "profile_id": profile_id,
                "lease_id": requester_id,
                "already_held": True,
                "lease_mode": CredentialLeaseMode.SINGLE_FLIGHT_VALIDATION.value,
                **self._fence_result(
                    profile.lease_fencing_generation(requester_id)
                ),
            }
        self._index_lease(profile_id, requester_id, requester_id)
        # The reservation is tentative until the grant activity commits it;
        # see _acquire_exclusive_maintenance_lease for why rollover waits.
        self._begin_grant_handoff(requester_id)
        try:
            if workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
                persisted = await self._persist_lease_grant(
                    profile,
                    requester_id,
                    purpose=purpose,
                    metadata=grant_metadata,
                )
                if workflow.patched(DURABLE_LEASE_GRANT_PATCH) and not persisted:
                    profile.release(requester_id)
                    self._unindex_lease(requester_id)
                    raise exceptions.ApplicationError(
                        "Provider profile lease persistence failed "
                        "before validation grant",
                        type="ProviderProfileLeasePersistenceFailed",
                    )
            self._has_new_events = True
            return {
                "profile_id": profile_id,
                "lease_id": requester_id,
                "already_held": False,
                "lease_mode": CredentialLeaseMode.SINGLE_FLIGHT_VALIDATION.value,
                **self._fence_result(fencing_generation),
            }
        finally:
            self._end_grant_handoff(requester_id)

    def _maintenance_grant_blocker(
        self,
        *,
        profile_id: str,
        requester_id: str,
        scope_gated: bool,
    ) -> str | None:
        """Return why exclusive maintenance cannot be granted now, or ``None``.

        MoonLadderStudios/MoonMind#3879: this is both the grant condition and
        the wait predicate. Expressing them once is what keeps the waiter from
        spinning — a wake-up can only happen when a grant attempt will actually
        be made. It resolves the profile by ID on every evaluation, so a
        profile refresh during the wait cannot leave the waiter reasoning about
        a replaced object.

        ``scope_gated`` is resolved once per request by
        ``_maintenance_consumes_scope`` rather than here, so this stays a pure
        predicate that a wait condition can evaluate as often as it likes.
        """

        profile = self._profiles.get(profile_id)
        if profile is None:
            return "profile_missing"
        if requester_id in profile.current_leases:
            return None
        if self._usage_observation_guards(profile_id):
            return "draining_credential_consumers"
        if not profile.purpose_aware_capacity:
            # Pre-ledger histories keep their original "drain everything" rule.
            return (
                "draining_credential_consumers"
                if profile.current_leases
                else None
            )
        if self._durable_maintenance_queue:
            head = profile.maintenance_queue_head
            if head is not None and head.get("ownerId") != requester_id:
                return "queued_behind_earlier_maintenance"
            draining = profile.credential_consumer_leases
        else:
            # A history recorded before the durable queue admitted every
            # grantable waiter at once and drained every lease, credentialless
            # or not. Serializing on the queue head or exempting a
            # credentialless profile from the drain would make the same
            # history position emit a grant where it recorded a timer, so
            # pre-marker runs keep the admission rule they were started under.
            draining = list(profile.current_leases)
        if draining:
            return "draining_credential_consumers"
        if scope_gated and not self._profile_scope_available(profile):
            return "scope_unavailable"
        if profile.execution_lease_count >= profile.max_parallel_runs:
            # Mirrors ``reserve(allow_unready=True)``: waking here would be a
            # wake-up that cannot become a grant.
            return "profile_capacity_full"
        return None

    def _maintenance_consumes_scope(self, purpose: str) -> bool:
        """Whether shared-scope availability may gate this maintenance work.

        Scope fullness and cooldown describe the upstream provider resource.
        Credential repair, revocation, and interactive OAuth login do not spend
        it, so a saturated or cooling-down scope must never be what stops a
        broken credential from being fixed or revoked, or the operator from
        signing in.

        That exemption is an admission-semantics change, so it is gated on the
        same marker as the durable queue: a history recorded before it gated
        every maintenance purpose on scope, and must keep doing so on replay.
        The OAuth login exemption came later and is gated separately by
        ``OAUTH_LOGIN_SCOPE_EXEMPT_PATCH``.
        """

        try:
            scoped = workflow.patched(PROVIDER_CAPACITY_SCOPE_PATCH)
        except Exception:
            return False
        if not scoped:
            return False
        if not self._durable_maintenance_queue:
            return True
        return _purpose_spends_scope(
            purpose, oauth_login_exempt=self._oauth_login_scope_exempt
        )

    async def _acquire_exclusive_maintenance_lease(
        self,
        *,
        profile: ProfileSlotState,
        requester_id: str,
        purpose: str,
        payload: SlotAcquirePayload,
    ) -> dict[str, Any]:
        profile_id = profile.profile_id
        lease_metadata = self._safe_lease_metadata(payload)
        scope_gated = self._maintenance_consumes_scope(purpose)
        blocks_new_consumers = profile.purpose_aware_capacity
        queued = False
        if blocks_new_consumers:
            # Admission stops before the drain wait, so a busy profile cannot
            # starve maintenance by continuously replacing its consumers. The
            # queue entry is durable and ordered: a caller retry, a manager
            # restart, or a Continue-As-New rollover reattaches to the same
            # request in the same position instead of losing its turn.
            self._maintenance_queue_sequence += 1
            profile.enqueue_maintenance_waiter(
                requester_id,
                purpose=purpose,
                queue_order=self._maintenance_queue_sequence,
                queued_at=workflow.now().isoformat(),
                metadata=lease_metadata,
                evidence_identity=lease_metadata.get("evidenceIdentity"),
            )
            queued = True
            self._has_new_events = True
        granted = False
        try:
            while not self._shutdown_requested and not self._rollover_requested:
                blocker = self._maintenance_grant_blocker(
                    profile_id=profile_id,
                    requester_id=requester_id,
                    scope_gated=scope_gated,
                )
                current = self._profiles.get(profile_id)
                if self._lease_grant_is_pending(requester_id):
                    await self._await_pending_grant_handoff(requester_id)
                    continue
                if current is not None and requester_id in current.current_leases:
                    # A caller retry can leave two handlers waiting for one
                    # deterministic owner. Whichever is granted, the other must
                    # report the existing lease rather than reserving the same
                    # owner twice and leaving two releasers for one authority.
                    granted = True
                    return {
                        "profile_id": profile_id,
                        "lease_id": requester_id,
                        "already_held": True,
                        "lease_mode": (
                            CredentialLeaseMode.EXCLUSIVE_MAINTENANCE.value
                        ),
                        **self._fence_result(
                            current.lease_fencing_generation(requester_id)
                        ),
                    }
                if blocker is None and current is not None:
                    fencing_generation = self._next_fencing_generation()
                    grant_metadata = self._grant_metadata(
                        lease_metadata,
                        fencing_generation=fencing_generation,
                        profile=current,
                        lease_mode=CredentialLeaseMode.EXCLUSIVE_MAINTENANCE,
                    )
                    if current.reserve(
                        requester_id,
                        workflow.now(),
                        purpose=purpose,
                        metadata=grant_metadata,
                        allow_unready=True,
                        purpose_bounded_expiry=(
                            purpose
                            != CredentialLeasePurpose.CREDENTIAL_VALIDATION.value
                            or workflow.patched(VALIDATION_LEASE_EXPIRY_PATCH)
                        ),
                    ):
                        # The in-memory reservation is tentative until the
                        # grant activity commits it. Rollover must not
                        # snapshot this lease \u2014 or detach this handler \u2014
                        # while the handoff is unresolved.
                        self._begin_grant_handoff(requester_id)
                        try:
                            self._index_lease(
                                profile_id, requester_id, requester_id
                            )
                            if workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
                                persisted = await self._persist_lease_grant(
                                    current,
                                    requester_id,
                                    purpose=purpose,
                                    metadata=grant_metadata,
                                )
                                if (
                                    workflow.patched(DURABLE_LEASE_GRANT_PATCH)
                                    and not persisted
                                ):
                                    current.release(requester_id)
                                    self._unindex_lease(requester_id)
                                    raise exceptions.ApplicationError(
                                        "Provider profile lease persistence "
                                        "failed before maintenance grant",
                                        type="ProviderProfileLeasePersistenceFailed",
                                    )
                            granted = True
                            return {
                                "profile_id": profile_id,
                                "lease_id": requester_id,
                                "already_held": False,
                                "lease_mode": (
                                    CredentialLeaseMode.EXCLUSIVE_MAINTENANCE.value
                                ),
                                **self._fence_result(fencing_generation),
                            }
                        finally:
                            self._end_grant_handoff(requester_id)
                try:
                    await workflow.wait_condition(
                        lambda: (
                            self._shutdown_requested
                            or self._rollover_requested
                            or self._maintenance_grant_blocker(
                                profile_id=profile_id,
                                requester_id=requester_id,
                                scope_gated=scope_gated,
                            )
                            is None
                        ),
                        timeout=timedelta(seconds=60),
                    )
                except TimeoutError:
                    continue
        finally:
            # A rollover detach is the one exit that keeps the pending request:
            # its owner and position must survive so the reattaching caller
            # resumes its turn. Every other exit — grant, shutdown, persistence
            # failure, caller cancellation — must not leave a queue head that
            # nobody owns, because the head blocks new consumers.
            if queued and (granted or not self._rollover_requested):
                current = self._profiles.get(profile_id)
                if current is not None:
                    current.dequeue_maintenance_waiter(requester_id)
                self._has_new_events = True
        if self._rollover_requested:
            raise exceptions.ApplicationError(
                "provider profile manager is rolling over; resubmit the same "
                "owner request to reattach to the queued maintenance request",
                type=MANAGER_ROLLOVER_ERROR_TYPE,
            )
        raise exceptions.ApplicationError(
            "provider profile manager is shutting down", non_retryable=True
        )

    @workflow.update(name="TryAcquireUsageObservationLease")
    async def try_acquire_usage_observation_lease(
        self, payload: SlotAcquirePayload
    ) -> dict[str, Any]:
        """Grant exclusive idle usage-observation authority, or refuse at once.

        A usage observation reads provider account metadata while nothing
        else uses the credential home. It never joins the maintenance queue
        and never leaves a waiter: a busy home answers ``granted: false`` with
        the reason, so a Settings refresh cannot delay task admission. The
        grant guards every Provider Profile bound to the same enrolled home
        (``credentialAliasProfileIds``), and execution or maintenance that
        later needs that home preempts it through
        :meth:`_preempt_usage_observations`.
        """

        await self._await_restored_ledger()
        requester_id = self._normalize_optional_string(
            payload.get("requester_workflow_id") or payload.get("owner_id")
        )
        runtime_id = self._normalize_optional_string(payload.get("runtime_id"))
        profile_id = self._normalize_optional_string(
            payload.get("execution_profile_ref")
        )
        if not requester_id or not runtime_id or not profile_id:
            raise exceptions.ApplicationError(
                "usage observation requires requester_workflow_id, runtime_id, "
                "and exact profile",
                non_retryable=True,
            )
        if payload.get("profile_selector") or (
            self._lease_purpose(payload, maintenance=True) != _USAGE_OBSERVATION
        ):
            raise exceptions.ApplicationError(
                "usage observation requires its exact profile and purpose",
                non_retryable=True,
            )
        lease_metadata = self._safe_lease_metadata(payload)
        aliases = sorted(
            {
                str(alias).strip()
                for alias in lease_metadata.get("credentialAliasProfileIds") or ()
                if str(alias).strip()
            }
            | {profile_id}
        )
        lease_metadata["credentialAliasProfileIds"] = aliases

        def refused(reason: str) -> dict[str, Any]:
            return {"granted": False, "profile_id": profile_id, "reason": reason}

        if self._lease_grant_is_pending(requester_id):
            return refused("grant_pending")
        existing_profile_id = self._profile_id_for_lease(requester_id)
        if existing_profile_id is not None:
            held = self._profiles[existing_profile_id]
            if (
                existing_profile_id != profile_id
                or held.lease_purpose(requester_id) != _USAGE_OBSERVATION
            ):
                raise exceptions.ApplicationError(
                    "lease owner already holds different credential authority",
                    type="ProviderProfileLeaseIdentityConflict",
                    non_retryable=True,
                )
            # A retried request after a lost acknowledgment rejoins its grant.
            return {
                "granted": True,
                "profile_id": profile_id,
                "lease_id": requester_id,
                "already_held": True,
                "lease_mode": CredentialLeaseMode.EXCLUSIVE_MAINTENANCE.value,
                **self._fence_result(held.lease_fencing_generation(requester_id)),
            }
        reason = self._usage_observation_busy_reason(aliases)
        if reason is not None:
            return refused(reason)
        profile = self._profiles.get(profile_id)
        if profile is None:
            # Disabled profiles are pruned from the ledger, yet a manual
            # refresh may still observe them. Nothing else holds them.
            profile = ProfileSlotState(
                profile_id=profile_id,
                max_parallel_runs=1,
                cooldown_after_429_seconds=900,
                rate_limit_policy="backoff",
                enabled=False,
                launch_ready=False,
                purpose_aware_capacity=self._purpose_aware_capacity_ledger,
                capacity_scope_ref=f"provider-profile:{profile_id}",
                effective_limit=1,
            )
            self._profiles[profile_id] = profile
        if not profile.purpose_aware_capacity:
            # The legacy ledger cannot express an exclusive non-execution hold.
            return refused("ledger_not_purpose_aware")
        fencing_generation = self._next_fencing_generation()
        grant_metadata = self._grant_metadata(
            lease_metadata,
            fencing_generation=fencing_generation,
            profile=profile,
            lease_mode=CredentialLeaseMode.EXCLUSIVE_MAINTENANCE,
        )
        if not profile.reserve(
            requester_id,
            workflow.now(),
            purpose=_USAGE_OBSERVATION,
            metadata=grant_metadata,
            allow_unready=True,
        ):
            return refused("profile_capacity_full")
        self._index_lease(profile_id, requester_id, requester_id)
        self._begin_grant_handoff(requester_id)
        try:
            persisted = await self._persist_lease_grant(
                profile,
                requester_id,
                purpose=_USAGE_OBSERVATION,
                metadata=grant_metadata,
            )
            if not persisted:
                profile.release(requester_id)
                self._unindex_lease(requester_id)
                return refused("ledger_unavailable")
            self._has_new_events = True
            return {
                "granted": True,
                "profile_id": profile_id,
                "lease_id": requester_id,
                "already_held": False,
                "lease_mode": CredentialLeaseMode.EXCLUSIVE_MAINTENANCE.value,
                **self._fence_result(fencing_generation),
            }
        finally:
            self._end_grant_handoff(requester_id)

    def _usage_observation_holds(self) -> list[tuple[str, str, frozenset[str]]]:
        """``(profile_id, lease_id, guarded profile IDs)`` per held observation."""

        holds = []
        for profile_id, profile in self._profiles.items():
            for lease_id in profile.current_leases:
                if profile.lease_purpose(lease_id) != _USAGE_OBSERVATION:
                    continue
                aliases = (profile.lease_metadata.get(lease_id) or {}).get(
                    "credentialAliasProfileIds"
                ) or ()
                guarded = frozenset(
                    {profile_id, *(str(alias) for alias in aliases if alias)}
                )
                holds.append((profile_id, lease_id, guarded))
        return holds

    def _usage_observation_guards(self, profile_id: str) -> bool:
        """Whether an observation through an alias holds this profile's home.

        The profile's own observation lease already blocks it as exclusive
        maintenance; this covers other profiles bound to the same home.
        """

        return any(
            owner != profile_id and profile_id in guarded
            for owner, _lease, guarded in self._usage_observation_holds()
        )

    def _request_targets(
        self,
        profile_ids: frozenset[str] | set[str],
        *,
        execution_profile_ref: str | None,
        selector: Optional[dict[str, Any]],
    ) -> bool:
        """Whether a waiting request could be served by one of these profiles.

        Availability is ignored on purpose: a request that is waiting may be
        waiting precisely for one of them.
        """

        exact = str(execution_profile_ref or "").strip()
        if exact:
            return exact in profile_ids
        normalized = self._normalize_selector(selector) or {}
        owner_id = recorded_owner_id(normalized.get(SELECTOR_OWNER_KEY))
        for profile_id in profile_ids:
            profile = self._profiles.get(profile_id)
            if profile is None or profile.owner_id != owner_id:
                continue
            if normalized.get("providerId") and (
                profile.provider_id != normalized["providerId"]
            ):
                continue
            if normalized.get("runtimeMaterializationMode") and (
                profile.runtime_materialization_mode
                != normalized["runtimeMaterializationMode"]
            ):
                continue
            tags_any = normalized.get("tagsAny") or []
            if tags_any and not set(tags_any) & set(profile.tags):
                continue
            tags_all = normalized.get("tagsAll") or []
            if tags_all and not set(tags_all) <= set(profile.tags):
                continue
            return True
        return False

    def _usage_observation_contention(
        self, guarded: frozenset[str] | set[str]
    ) -> str | None:
        """Why execution or maintenance is waiting for these profiles, if it is."""

        for profile_id in sorted(guarded):
            profile = self._profiles.get(profile_id)
            if profile is not None and profile.exclusive_maintenance_queue:
                return "maintenance_pending"
        if any(
            self._request_targets(
                guarded,
                execution_profile_ref=request.execution_profile_ref,
                selector=request.profile_selector,
            )
            for request in self._pending_requests
        ) or any(
            self._request_targets(guarded, execution_profile_ref=ref, selector=selector)
            for ref, selector in self._execution_waiters.values()
        ):
            return "execution_pending"
        return None

    def _usage_observation_busy_reason(self, aliases: list[str]) -> str | None:
        """Why the credential home bound to ``aliases`` is not idle, or ``None``."""

        guarded = frozenset(aliases)
        for profile_id in aliases:
            profile = self._profiles.get(profile_id)
            if profile is None:
                continue
            # Held and cleanup-requested leases both stay in current_leases.
            if profile.current_leases:
                return "credential_consumer_active"
        if any(
            guarded & held for _owner, _lease, held in self._usage_observation_holds()
        ):
            return "credential_consumer_active"
        if any(
            str(release.get("profile_id") or "") in guarded
            for release in self._unresolved_releases.values()
        ):
            return "cleanup_unresolved"
        return self._usage_observation_contention(guarded)

    async def _preempt_usage_observations(self) -> None:
        """Ask each observation blocking waiting work to stop and clean up.

        The observation keeps its exclusive lease until its owner has proven
        the probe stopped and released it, so the waiting execution is
        admitted only after safe cleanup. Each lease is asked once per run.
        """

        for profile_id, lease_id, guarded in self._usage_observation_holds():
            profile = self._profiles[profile_id]
            metadata = profile.lease_metadata.get(lease_id) or {}
            if metadata.get("preemptionRequestedAt"):
                continue
            reason = self._usage_observation_contention(guarded)
            if reason is None:
                continue
            metadata["preemptionRequestedAt"] = workflow.now().isoformat()
            owner_workflow_id = str(metadata.get("workflowId") or "").strip()
            if not owner_workflow_id:
                continue
            try:
                await workflow.get_external_workflow_handle(owner_workflow_id).signal(
                    USAGE_OBSERVATION_PREEMPT_SIGNAL,
                    {
                        "lease_id": lease_id,
                        "profile_id": profile_id,
                        "fencing_generation": profile.lease_fencing_generation(
                            lease_id
                        ),
                        "reason": reason,
                    },
                )
            except Exception as exc:
                # A closed owner is reclaimed through cleanup verification.
                self._get_logger().warning(
                    "Failed to preempt usage observation %s on profile %s: %s",
                    lease_id,
                    profile_id,
                    type(exc).__name__,
                )

    async def _complete_orphaned_usage_observation_cleanup(self) -> None:
        """Reclaim usage observations whose exact owner run has closed.

        The probe container kills itself before the observation lease's
        lifetime ends, so once that lifetime has passed and the exact owning
        run is terminal, nothing can still read or rotate the credential
        home. Live owners keep their lease until they prove cleanup.
        """

        claims = [
            claim
            for claim in self._pending_cleanup_claims()
            if str(claim.get("purpose") or "") == _USAGE_OBSERVATION
            and str(claim.get("workflowId") or "").strip()
            and str(claim.get("runId") or "").strip()
            and int(claim.get("fencing_generation") or 0) > 0
        ]
        if not claims:
            return
        statuses = await self._verify_workflow_statuses(
            list(dict.fromkeys(str(claim["workflowId"]) for claim in claims)),
            run_hints={
                str(claim["workflowId"]): str(claim["runId"]) for claim in claims
            },
        )
        now = workflow.now()
        for claim in claims:
            lease_id = str(claim["lease_id"])
            status_info = (statuses or {}).get(str(claim["workflowId"]), {})
            if status_info.get("running", True):
                continue
            profile_id = str(claim.get("profile_id") or "")
            profile = self._profiles.get(profile_id)
            if profile is None or lease_id not in profile.current_leases:
                continue
            metadata = profile.lease_metadata.get(lease_id) or {}
            if str(metadata.get("runId") or "").strip() != str(claim["runId"]).strip():
                continue
            age = self._lease_age_seconds(profile, lease_id, now)
            if age is None or age <= profile.lease_max_duration_seconds(lease_id):
                continue
            evidence = {
                "consumer_stopped": True,
                "verified_by": "provider-profile-manager-usage-observation-reclamation",
                "run_id": str(claim["runId"]),
                "owner_status": str(status_info.get("status") or "NOT_FOUND"),
            }
            fence = int(claim.get("fencing_generation") or 0)
            outcome = await self._release_verified_cleanup(
                lease_id,
                profile_id=profile_id,
                fencing_generation=fence,
                teardown_evidence=evidence,
                _reason="cleanup_verified_usage_observation_owner_terminal",
            )
            if outcome not in RELEASING_LEASE_OUTCOMES:
                self._record_unresolved_release(
                    lease_id,
                    profile_id=profile_id,
                    fencing_generation=fence,
                    outcome=outcome,
                    kind="verified_cleanup",
                    teardown_evidence=evidence,
                )
                continue
            self._unresolved_releases.pop(lease_id, None)
            self._forget_cleanup_obligation(lease_id)
            current = self._profiles.get(profile_id)
            if current is not None and current.release(lease_id):
                self._unindex_lease(lease_id)
                self._has_new_events = True

    @workflow.update(name="InspectCredentialLease")
    async def inspect_credential_lease(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        # An execution Activity retried across a manager rollover inspects its
        # admitted lease here; a pre-restore "inactive" answer made the run
        # give up a slot it still held.
        await self._await_restored_ledger()
        lease_id = self._normalize_optional_string(
            payload.get("lease_id") or payload.get("owner_id")
        )
        if not lease_id:
            raise exceptions.ApplicationError(
                "lease_id is required", non_retryable=True
            )
        profile_id = self._profile_id_for_lease(lease_id)
        if profile_id is None:
            return {"active": False, "lease_id": lease_id}
        profile = self._profiles[profile_id]
        return {
            "active": True,
            "lease_id": lease_id,
            "profile_id": profile_id,
            **dict(profile.lease_metadata.get(lease_id) or {}),
            "acquiredAt": profile.lease_granted_at.get(lease_id),
        }

    # -- Queries ---------------------------------------------------------------

    def _profile_readiness_snapshot(self, profile: ProfileSlotState) -> dict[str, Any]:
        snapshot = profile.to_dict()
        if (
            profile.enabled
            and profile.launch_ready
            and profile.readiness_reason in {None, "ready"}
        ):
            scope = self._scopes.get(
                profile.capacity_scope_ref or f"provider-profile:{profile.profile_id}"
            )
            if profile.cooldown_until:
                snapshot["readiness_reason"] = profile.cooldown_reason or "quota_wait"
            elif scope is not None and scope.cooldown_until:
                snapshot["readiness_reason"] = "quota_wait"
        return snapshot

    @workflow.query
    def get_state(self) -> dict[str, Any]:
        """Return current manager state for observability."""
        return {
            "runtime_id": self._runtime_id,
            # Whether startup finished restoring the authoritative ledger. A
            # caller that replaced a wedged run waits for this before
            # resubmitting, so no admission is decided against empty state.
            "startup_restored": self._startup_restored,
            "profiles": {
                pid: self._profile_readiness_snapshot(p)
                for pid, p in self._profiles.items()
            },
            "pending_requests": [
                {
                    "requester_workflow_id": r.requester_workflow_id,
                    "runtime_id": r.runtime_id,
                    "priority": r.priority,
                    "queue_order": r.queue_order,
                    "queued_at": r.queued_at,
                    "execution_profile_ref": r.execution_profile_ref,
                    "profile_selector": r.profile_selector,
                    "lease_group_id": r.lease_group_id,
                    "purpose": r.purpose,
                    "lease_metadata": dict(r.lease_metadata),
                }
                for r in self._pending_requests
            ],
            "pending_requests_ordered": self._pending_requests_ordered,
            # MoonLadderStudios/MoonMind#1130: project the shared-scope
            # aggregates through the compact read path so wait reporting can
            # explain shared throttling without serializing lease authority.
            # CapacityScopeState.to_dict carries only safe aggregate fields
            # (no user identities or queue entries).
            "scopes": [s.to_dict() for s in self._scopes.values()],
            # MoonLadderStudios/MoonMind#3883: index and durable-state
            # disagreements are surfaced, not silently skipped, so an operator
            # can act on them. Both lists are compact and non-secret.
            "lease_index_conflicts": [
                dict(entry) for entry in self._lease_index_conflicts
            ],
            "unresolved_releases": {
                lease_id: dict(details)
                for lease_id, details in self._unresolved_releases.items()
            },
            "cleanup_requested_leases": sorted(self._cleanup_requested_leases),
            # MoonLadderStudios/MoonMind#1089: one stable, non-secret claim
            # per owed slot for the existing AgentRun, runtime realizer,
            # janitor, or operator polling get_state/manager_state. The
            # claim ID (lease ID + acquired fence) is stable across
            # redeliveries; only `attempt` advances. Consumed through
            # report_cleanup_verified, never as teardown proof itself.
            "cleanup_obligations": self._pending_cleanup_claims(),
            "handoff_reservations": {
                group_id: {
                    "profile_id": reservation.profile_id,
                    "expires_at": reservation.expires_at,
                }
                for group_id, reservation in self._handoff_reservations.items()
            },
            "event_count": self._event_count,
        }

    # -- Main loop -------------------------------------------------------------

    @workflow.run
    async def run(self, input_payload: dict[str, Any]) -> ProviderProfileManagerOutput:
        self._runtime_id = input_payload.get("runtime_id")
        if not self._runtime_id:
            raise exceptions.ApplicationError(
                "runtime_id is required", non_retryable=True
            )

        # Restore state from continue-as-new or initial profile load.
        repair_legacy_codex_oauth = workflow.patched(CODEX_OAUTH_LEGACY_RESTORE_PATCH)
        apply_claude_exclusive_capacity = workflow.patched(
            CLAUDE_OAUTH_EXCLUSIVE_CAPACITY_PATCH
        )
        self._purpose_aware_leases = workflow.patched(
            PURPOSE_AWARE_CREDENTIAL_LEASE_PATCH
        )
        self._purpose_aware_capacity_ledger = workflow.patched(
            PURPOSE_AWARE_CAPACITY_LEDGER_PATCH
        )
        self._durable_maintenance_queue = workflow.patched(
            MAINTENANCE_QUEUE_DURABILITY_PATCH
        )
        self._oauth_login_scope_exempt = workflow.patched(
            OAUTH_LOGIN_SCOPE_EXEMPT_PATCH
        )
        self._lease_transition_contract = workflow.patched(
            LEASE_TRANSITION_CONTRACT_PATCH
        )
        self._lease_cleanup_redrive = workflow.patched(
            LEASE_CLEANUP_REDRIVE_PATCH
        )
        self._durable_release_wakeup = workflow.patched(DURABLE_RELEASE_WAKEUP_PATCH)
        self._owner_release_ordering = workflow.patched(OWNER_RELEASE_ORDERING_PATCH)
        self._restore_state(
            input_payload,
            repair_legacy_codex_oauth=repair_legacy_codex_oauth,
            apply_claude_exclusive_capacity=apply_claude_exclusive_capacity,
        )

        # If no profiles were provided, load them via activity.
        if not self._profiles:
            await self._load_profiles_from_db()

        # A fresh singleton execution must restore the durable lease ledger
        # before it drains requests. Signal handlers can populate the pending
        # queue while the profile-list activity is in flight, so pending state
        # is not evidence that startup lease recovery already happened.
        if workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
            if workflow.patched(FRESH_START_DB_LEASE_RESTORE_PATCH):
                if workflow.info().continued_run_id is None:
                    leases_restored = await self._load_leases_from_db()
                    if not leases_restored:
                        raise exceptions.ApplicationError(
                            "Provider profile lease recovery failed; refusing to grant capacity without the authoritative lease ledger",
                            type="ProviderProfileLeaseRecoveryFailed",
                            non_retryable=True,
                        )
            else:
                has_leases = any(p.current_leases for p in self._profiles.values())
                has_pending = bool(self._pending_requests)
                if not has_leases and not has_pending:
                    await self._load_leases_from_db()

        # Refresh restored state from the authoritative DB snapshot. This keeps
        # continued-as-new managers from routing to profiles deleted or changed
        # since the prior history payload was created. This patch is evaluated
        # after older startup patch markers to preserve replay order.
        if self._profiles and workflow.patched(REFRESH_RESTORED_PROFILES_PATCH):
            await self._load_profiles_from_db()

        # Startup restoration is complete: profiles and durable leases now
        # reflect the authoritative ledger rather than empty in-memory state.
        self._startup_restored = True

        # Main event loop: process signals, drain queue, clear cooldowns.
        while not self._shutdown_requested:
            if self._durable_release_wakeup:
                # Consume the wakeup this pass owns before any awaited work.
                # A signal or completed release during that work requests the
                # next pass instead of being erased at the end of this one.
                self._has_new_events = False
            if workflow.patched(DB_AUTHORITATIVE_PROFILE_SYNC_PATCH):
                if self._profile_refresh_requested:
                    refresh_succeeded = await self._load_profiles_from_db(
                        prune_removed_profiles=True
                    )
                    if not refresh_succeeded and not self._has_db_profile_snapshot:
                        if not self._durable_release_wakeup:
                            self._has_new_events = False
                        try:
                            await workflow.wait_condition(
                                lambda: (
                                    self._has_new_events or self._shutdown_requested
                                ),
                                timeout=timedelta(seconds=60),
                            )
                        except TimeoutError:
                            # Expected: retry the authoritative profile refresh on the next loop.
                            pass
                        continue

            # Drain pending requests against available profiles before any
            # best-effort terminal-workflow verification activity.
            await self._drain_queue()
            # Work waiting on a credential home under idle usage observation
            # asks that probe to stop. A no-op unless such a lease is held.
            await self._preempt_usage_observations()

            # Clear expired cooldowns.
            self._clear_expired_cooldowns()

            # Step any adaptive backpressure back toward the configured
            # ceiling, then offer the restored slots to waiting requests.
            if self._recover_adaptive_capacity() > 0:
                await self._drain_queue()

            if self._lease_transition_contract:
                # MoonLadderStudios/MoonMind#1089: an expired lease is not
                # evidence that its holder stopped. Cleanup is requested on
                # the same durable row and the slot stays spent until positive
                # teardown evidence arrives, so expiry can never free a
                # credential consumer that may still be running.
                await self._request_cleanup_for_expired_leases()
                # Releases whose durable outcome never resolved keep their
                # capacity unavailable; retry them with the same stable lease
                # identity rather than assuming either side won.
                await self._retry_unresolved_releases()
                # Outstanding cleanup obligations are re-driven with their
                # stable claim so a lost request ack is recovered and the
                # existing owner polling manager_state/DB keeps seeing one
                # claim per owed slot. Escalation below remains the overdue
                # path, not the only path. Versioned independently (#4330):
                # pre-redrive histories stop here to preserve their recorded
                # Activity-vs-Timer order.
                if self._lease_cleanup_redrive:
                    await self._deliver_cleanup_requests()
                    # Direct in-workflow leases whose exact admitted run is
                    # terminal have a durable automatic owner: the manager
                    # itself completes them with exact-run teardown evidence.
                    # Host-attached and run-unknown obligations stay spent for
                    # their janitor, realizer, or operator.
                    await self._complete_direct_cleanup_obligations()
                    # Bounded validation probes whose owner process is gone
                    # cannot still hold their ephemeral docker probe: reclaim
                    # them so a wedged revalidation cannot block enrollment
                    # behind an exclusive maintenance lease forever.
                    # This verification/release sequence was added after the
                    # redrive marker. Reusing that marker changes commands in
                    # retained histories that already have validation claims.
                    if workflow.patched(ORPHANED_VALIDATION_CLEANUP_PATCH):
                        await self._complete_orphaned_validation_cleanup_obligations()
                    # Emits commands only for usage-observation claims, which
                    # no history recorded before this purpose can contain.
                    await self._complete_orphaned_usage_observation_cleanup()
            else:
                # Evict leases that exceed the max duration (safety net for
                # cancelled/terminated workflows that failed to release).
                evicted_count = self._evict_expired_leases()
                if evicted_count > 0 and workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
                    await self._sync_leases_to_db()

            # Reap release tombstones on a deterministic cadence so the lease
            # table stays bounded while the high-water mark outlives them.
            # Maintenance durability predates cleanup, so neither its marker
            # nor DB persistence identifies a history that scheduled a purge.
            # Preserve older histories' direct transition to lease verification.
            if (
                workflow.patched(LEASE_TOMBSTONE_PURGE_PATCH)
                and workflow.patched(DB_LEASE_PERSISTENCE_PATCH)
                and self._event_count % _LEASE_TOMBSTONE_PURGE_EVENT_INTERVAL == 0
            ):
                await self._purge_released_lease_rows()

            verify_lease_holders = workflow.patched(VERIFY_LEASE_HOLDERS_PATCH)
            verify_activity_owned_leases = workflow.patched(
                ACTIVITY_OWNED_LEASE_VERIFICATION_PATCH
            )
            verify_pending_requesters = workflow.patched(VERIFY_PENDING_REQUESTS_PATCH)
            if verify_lease_holders or verify_pending_requesters:
                await self._verify_active_workflows(
                    verify_lease_holders=verify_lease_holders,
                    verify_activity_owned_leases=verify_activity_owned_leases,
                    verify_pending_requesters=verify_pending_requesters,
                )

            if verify_lease_holders:
                # Immediately offer any reclaimed slots to waiting requests.
                await self._drain_queue()

            # Check continue-as-new threshold.
            # We use get_current_history_length() to account for timer loops
            # that don't increment self._event_count, or server suggestions.
            if (
                workflow.info().get_current_history_length()
                >= _MAX_EVENTS_BEFORE_CONTINUE_AS_NEW
                or workflow.info().is_continue_as_new_suggested()
            ):
                if self._durable_maintenance_queue:
                    await self._detach_handlers_for_rollover()
                workflow.continue_as_new(self._build_continue_as_new_input())

            # Retained histories keep their recorded end-of-loop reset and
            # timer order. New histories retain events received during work.
            if not self._durable_release_wakeup:
                self._has_new_events = False
            try:
                await workflow.wait_condition(
                    lambda: self._has_new_events or self._shutdown_requested,
                    timeout=timedelta(seconds=60),
                )
            except TimeoutError:
                # Expected: Periodic wake-up to clear expired cooldowns.
                pass

        return ProviderProfileManagerOutput(
            status="shutdown",
            runtime_id=self._runtime_id,
        )

    # -- Internal helpers ------------------------------------------------------

    async def _detach_handlers_for_rollover(self) -> None:
        """Release accepted Updates before Continue-As-New, keeping their requests.

        MoonLadderStudios/MoonMind#3879: rolling over with Update handlers still
        waiting drops those requests, and Temporal warns about exactly that.
        Waiting for them unconditionally is not an option either, because a
        maintenance waiter can legitimately wait for a long drain.

        The manager therefore does both halves of an explicit protocol: the
        pending maintenance request stays in the durable queue with its owner
        and position, and each waiting handler fails with
        ``ProviderProfileManagerRollover`` so its client reattaches by
        resubmitting the identical owner request against the new run.

        A handler inside the persistence handoff \u2014 in-memory lease reserved
        but the grant activity unresolved \u2014 is not merely waiting: its
        outcome decides whether the snapshotted lease is real authority or a
        phantom. The detach therefore waits for in-progress handoffs to reach
        a definitive committed or rolled-back state before snapshotting, and
        only then waits for the remaining handlers to finish.
        """

        self._rollover_requested = True
        if self._pending_grant_handoffs:
            try:
                await workflow.wait_condition(
                    lambda: not self._pending_grant_handoffs,
                    timeout=timedelta(seconds=30),
                )
            except TimeoutError:
                # Bounded: an unresponsive persistence activity must not hold
                # the manager's history open forever. The uncommitted owners
                # are logged so the snapshot can be audited.
                self._get_logger().warning(
                    "Provider profile manager rolled over with %d uncommitted "
                    "lease grants",
                    len(self._pending_grant_handoffs),
                )
        try:
            await workflow.wait_condition(
                workflow.all_handlers_finished,
                timeout=timedelta(seconds=30),
            )
        except TimeoutError:
            # A handler that will not yield must not hold the manager's history
            # open forever. The queued requests are durable either way.
            self._get_logger().warning(
                "Provider profile manager rolled over with unfinished handlers"
            )

    def _begin_grant_handoff(self, owner_id: str) -> None:
        """Mark one in-memory grant as awaiting durable persistence."""

        self._pending_grant_handoffs.add(owner_id)

    def _end_grant_handoff(self, owner_id: str) -> None:
        """Clear one grant handoff once it committed or rolled back."""

        self._pending_grant_handoffs.discard(owner_id)

    def _lease_grant_is_pending(self, owner_id: str) -> bool:
        """Whether one in-memory reservation has no durable outcome yet.

        MoonLadderStudios/MoonMind#3883: a pending reservation is not a usable
        grant. Returning ``already_held`` for one would hand a concurrent
        caller authority that the ledger may never commit, so concurrent
        identical callers wait and then join the committed result — or observe
        the rolled-back state — instead. New histories also withhold an owner
        whose release is unresolved: that generation is being revoked, and a
        fresh grant must wait for the durable release to finish.
        """

        if not self._lease_transition_contract:
            return False
        if owner_id in self._pending_grant_handoffs:
            return True
        if not self._owner_release_ordering:
            return False
        if owner_id in self._owner_releases_in_flight:
            return True
        pending = self._unresolved_releases.get(owner_id)
        if not pending or pending.get("kind", "owner_release") != "owner_release":
            return False
        if pending.get("retryable", True):
            return True
        # A stale late release can refer to an older durable tombstone. Keep
        # its diagnostic evidence, but do not let it block an unrelated future
        # generation. Conflicts still block the exact live authority involved.
        profile = self._profiles.get(self._profile_id_for_lease(owner_id) or "")
        return bool(
            profile is not None
            and profile.profile_id == pending.get("profile_id")
            and profile.lease_fencing_generation(owner_id)
            == pending.get("fencing_generation")
        )

    async def _await_pending_grant_handoff(self, owner_id: str) -> None:
        """Wait, bounded, for one grant handoff to reach a durable outcome."""

        try:
            await workflow.wait_condition(
                lambda: not self._lease_grant_is_pending(owner_id),
                timeout=timedelta(seconds=60),
            )
        except TimeoutError:
            # A maintenance acquisition does not loop around this wait. Never
            # let its timeout turn an unresolved transition into authority.
            if self._owner_release_ordering:
                raise exceptions.ApplicationError(
                    "Provider profile lease transition is still unresolved",
                    type=LEASE_TRANSITION_PENDING_ERROR_TYPE,
                ) from None
            # Retained histories re-evaluate after their recorded timer.

    def _restore_state(
        self,
        input_payload: dict[str, Any],
        *,
        repair_legacy_codex_oauth: bool = True,
        apply_claude_exclusive_capacity: bool = True,
    ) -> None:
        """Restore profile and lease state from input (e.g. after continue-as-new)."""
        profiles_data = input_payload.get("profiles", [])
        leases_data = input_payload.get("leases", {})
        cooldowns_data = input_payload.get("cooldowns", {})
        lease_times_data = input_payload.get("lease_granted_at", {})
        lease_metadata_data = input_payload.get("lease_metadata", {})
        pending_data = input_payload.get("pending_requests", [])
        reservations_data = input_payload.get("handoff_reservations", {})

        self._pending_requests = [
            PendingRequest(
                requester_workflow_id=req.get("requester_workflow_id", ""),
                runtime_id=req.get("runtime_id", ""),
                priority=self._normalize_request_priority(req.get("priority")),
                queue_order=self._normalize_queue_order(req.get("queue_order")),
                queued_at=self._normalize_optional_string(req.get("queued_at")),
                execution_profile_ref=req.get("execution_profile_ref"),
                profile_selector=req.get("profile_selector"),
                lease_group_id=self._normalize_optional_string(
                    req.get("lease_group_id")
                ),
                purpose=str(req.get("purpose") or "execution_direct"),
                lease_metadata=(
                    dict(req.get("lease_metadata") or {})
                    if isinstance(req.get("lease_metadata"), dict)
                    else {}
                ),
            )
            for req in pending_data
            if req.get("requester_workflow_id")
        ]
        self._pending_requests_ordered = False
        self._maintenance_queue_sequence = self._normalize_sequence(
            input_payload.get("maintenance_queue_sequence")
        )
        self._lease_grant_sequence = self._normalize_sequence(
            input_payload.get("lease_grant_sequence")
        )
        self._handoff_reservations = {}
        if isinstance(reservations_data, dict):
            for group_id, reservation in reservations_data.items():
                normalized_group_id = self._normalize_optional_string(group_id)
                if not normalized_group_id or not isinstance(reservation, dict):
                    continue
                profile_id = self._normalize_optional_string(
                    reservation.get("profile_id")
                )
                expires_at = self._normalize_optional_string(
                    reservation.get("expires_at")
                )
                if profile_id and expires_at:
                    self._handoff_reservations[normalized_group_id] = (
                        HandoffReservation(
                            profile_id=profile_id,
                            expires_at=expires_at,
                        )
                    )

        for p in profiles_data:
            pid = p["profile_id"]
            original_capacity = p.get("max_parallel_runs", 1)
            restored_credential_source = p.get("credential_source")
            if (
                repair_legacy_codex_oauth
                and restored_credential_source is None
                and self._runtime_id == "codex_cli"
                and p.get("runtime_materialization_mode") == "oauth_home"
            ):
                restored_credential_source = "oauth_volume"
            is_legacy_codex_oauth = _profile_is_codex_oauth(
                {
                    **p,
                    "credential_source": restored_credential_source,
                },
                runtime_id=self._runtime_id,
                infer_legacy_source=repair_legacy_codex_oauth,
            )
            restored_max = _validated_profile_capacity(
                p,
                runtime_id=self._runtime_id,
                repair_legacy=repair_legacy_codex_oauth,
                apply_claude_exclusive_capacity=apply_claude_exclusive_capacity,
            )
            restored_effective = p.get("effective_limit")
            try:
                restored_effective = int(restored_effective)
            except (TypeError, ValueError):
                restored_effective = 0
            if restored_effective <= 0:
                restored_effective = restored_max
            state = ProfileSlotState(
                profile_id=pid,
                max_parallel_runs=restored_max,
                cooldown_after_429_seconds=p.get("cooldown_after_429_seconds", 900),
                rate_limit_policy=p.get("rate_limit_policy", "backoff"),
                enabled=p.get("enabled", True),
                owner_id=recorded_owner_id(p.get("owner_id")),
                launch_ready=p.get("launch_ready", p.get("launchReady", True)),
                readiness_reason=p.get("readiness_reason"),
                is_default=p.get("is_default", False),
                max_lease_duration_seconds=p.get(
                    "max_lease_duration_seconds", _MAX_LEASE_DURATION_SECONDS
                ),
                current_leases=list(leases_data.get(pid, [])),
                lease_granted_at=dict(lease_times_data.get(pid, {})),
                lease_metadata=dict(lease_metadata_data.get(pid, {})),
                cooldown_until=cooldowns_data.get(pid),
                cooldown_reason=p.get("cooldown_reason"),
                provider_id=p.get("provider_id"),
                credential_source=restored_credential_source,
                tags=p.get("tags") or [],
                priority=p.get("priority", 100),
                runtime_materialization_mode=p.get("runtime_materialization_mode"),
                input_per_million_usd=p.get("input_per_million_usd"),
                output_per_million_usd=p.get("output_per_million_usd"),
                pricing_source=p.get("pricing_source"),
                model_tiers=p.get("model_tiers") or [],
                default_model_tier=p.get("default_model_tier", 1),
                over_capacity_legacy_snapshot=(
                    is_legacy_codex_oauth and original_capacity != 1
                )
                or bool(p.get("over_capacity_legacy_snapshot", False)),
                capacity_scope_ref=(
                    str(p.get("capacity_scope_ref") or "").strip()
                    or f"provider-profile:{pid}"
                ),
                pending_capacity_scope_ref=str(
                    p.get("pending_capacity_scope_ref") or ""
                ).strip(),
                effective_limit=restored_effective,
                purpose_aware_capacity=self._purpose_aware_capacity_ledger,
                adaptive_capacity_limit=self._normalize_capacity_limit(
                    p.get("adaptive_capacity_limit")
                ),
                adaptive_capacity_updated_at=self._normalize_optional_string(
                    p.get("adaptive_capacity_updated_at")
                ),
                exclusive_maintenance_queue=self._restore_maintenance_queue(
                    p.get("exclusive_maintenance_queue")
                ),
            )
            self._profiles[pid] = state

        seen = input_payload.get("seen_rate_limit_reports", [])
        self._seen_rate_limit_reports = (
            [str(value) for value in seen[-500:] if str(value)]
            if isinstance(seen, list)
            else []
        )
        scopes_data = input_payload.get("scopes", [])
        if isinstance(scopes_data, list) and scopes_data:
            for entry in scopes_data:
                if not isinstance(entry, dict):
                    continue
                scope_ref = str(entry.get("scope_ref") or "").strip()
                if not scope_ref:
                    continue
                try:
                    configured = int(entry.get("configured_limit") or 0)
                    effective = int(entry.get("effective_limit") or 0)
                except (TypeError, ValueError):
                    continue
                if configured <= 0:
                    continue
                self._scopes[scope_ref] = CapacityScopeState(
                    scope_ref=scope_ref,
                    runtime_id=str(entry.get("runtime_id") or ""),
                    provider_class=str(entry.get("provider_class") or "unknown"),
                    generation=int(entry.get("generation") or 1),
                    configured_limit=configured,
                    effective_limit=effective if effective > 0 else configured,
                    cooldown_until=entry.get("cooldown_until"),
                    backpressure_state=str(entry.get("backpressure_state") or "healthy"),
                    recovery_policy_ref=str(
                        entry.get("recovery_policy_ref")
                        or "additive-increase-multiplicative-decrease@1"
                    ),
                    healthy_since=entry.get("healthy_since"),
                    last_decrease_at=entry.get("last_decrease_at"),
                    last_increase_at=entry.get("last_increase_at"),
                )
        else:
            for profile in self._profiles.values():
                scope_ref = profile.capacity_scope_ref or f"provider-profile:{profile.profile_id}"
                scope = self._scopes.get(scope_ref)
                if scope is None:
                    self._scopes[scope_ref] = CapacityScopeState(
                        scope_ref=scope_ref,
                        configured_limit=profile.max_parallel_runs,
                        effective_limit=profile.effective_limit or profile.max_parallel_runs,
                    )
        self._restore_lease_obligations(input_payload)
        self._absorb_fencing_generations()
        self._rebuild_lease_indexes()

    def _restore_lease_obligations(self, input_payload: dict[str, Any]) -> None:
        """Restore the obligations attached to the restored lease snapshot.

        MoonLadderStudios/MoonMind#3883: a continued run deliberately does not
        reload the durable ledger, so an obligation left only in memory would
        be dropped at the history rollover. The successor keeps owing every
        unresolved release, every requested cleanup and every reservation whose
        grant never committed.
        """

        self._unresolved_releases = {}
        releases = input_payload.get("unresolved_releases")
        if isinstance(releases, dict):
            for lease_id, details in releases.items():
                normalized = self._normalize_optional_string(lease_id)
                if not normalized or not isinstance(details, dict):
                    continue
                self._unresolved_releases[normalized] = {
                    "profile_id": str(details.get("profile_id") or ""),
                    "fencing_generation": self._normalize_sequence(
                        details.get("fencing_generation")
                    ),
                    "outcome": str(
                        details.get("outcome")
                        or LeaseTransitionOutcome.RETRYABLE.value
                    ),
                    "retryable": details.get("retryable", True) is not False,
                    # MoonLadderStudios/MoonMind#1089: a verified-teardown
                    # release retries through the cleanup-gated transition
                    # with its original evidence, so the successor inherits
                    # both the kind and the evidence it was admitted with.
                    "kind": str(details.get("kind") or "owner_release"),
                    **(
                        {"teardown_evidence": dict(details["teardown_evidence"])}
                        if isinstance(details.get("teardown_evidence"), dict)
                        else {}
                    ),
                    # A cleanup request that never resolved retries as the
                    # same fenced request_cleanup with its original reason,
                    # so the successor inherits the reason it was admitted
                    # with (MoonLadderStudios/MoonMind#1089).
                    **(
                        {"reason": str(details.get("reason"))}
                        if isinstance(details.get("reason"), str)
                        and details.get("reason")
                        else {}
                    ),
                }

        cleanup = input_payload.get("cleanup_requested_leases")
        self._cleanup_requested_leases = {
            normalized
            for normalized in (
                self._normalize_optional_string(entry)
                for entry in (cleanup if isinstance(cleanup, list) else [])
            )
            if normalized
        }
        # MoonLadderStudios/MoonMind#1089: the successor re-issues the same
        # stable claim, so it inherits each obligation's original reason and
        # attempt count. Unknown entries default rather than drop the
        # obligation: a missing reason is never proof of no consumer.
        self._cleanup_request_reasons = {}
        reasons = input_payload.get("cleanup_request_reasons")
        if isinstance(reasons, dict):
            for lease_id, reason in reasons.items():
                normalized = self._normalize_optional_string(lease_id)
                if not normalized or normalized not in self._cleanup_requested_leases:
                    continue
                self._cleanup_request_reasons[normalized] = str(
                    reason or "cleanup_requested"
                )
        for lease_id in self._cleanup_requested_leases:
            self._cleanup_request_reasons.setdefault(lease_id, "cleanup_requested")
        self._cleanup_delivery_attempts = {}
        attempts = input_payload.get("cleanup_delivery_attempts")
        if isinstance(attempts, dict):
            for lease_id, count in attempts.items():
                normalized = self._normalize_optional_string(lease_id)
                if not normalized or normalized not in self._cleanup_requested_leases:
                    continue
                self._cleanup_delivery_attempts[normalized] = (
                    self._normalize_sequence(count)
                )

        self._uncommitted_lease_grants = {}
        uncommitted = input_payload.get("uncommitted_lease_grants")
        if isinstance(uncommitted, dict):
            for lease_id, details in uncommitted.items():
                normalized = self._normalize_optional_string(lease_id)
                if not normalized or not isinstance(details, dict):
                    continue
                metadata = details.get("metadata")
                self._uncommitted_lease_grants[normalized] = {
                    "profile_id": str(details.get("profile_id") or ""),
                    "purpose": str(
                        details.get("purpose")
                        or CredentialLeasePurpose.EXECUTION_DIRECT.value
                    ),
                    "metadata": dict(metadata) if isinstance(metadata, dict) else {},
                }

    def _apply_pending_scope_move(self, profile: ProfileSlotState) -> bool:
        """Apply a persisted deferred scope move once the profile drains.

        Returns True when a pending scope was applied. Running units stay
        attributed to the scope admitted with their lease; the move applies
        only with no active leases, so no consumption is ever moved into
        another budget mid-flight.
        """

        pending = (profile.pending_capacity_scope_ref or "").strip()
        if not pending or profile.current_leases:
            return False
        if pending != profile.capacity_scope_ref:
            profile.capacity_scope_ref = pending
            if not self._shared_scope_record_missing(pending):
                self._ensure_scope(
                    pending,
                    runtime_id=self._runtime_id or "",
                )
        profile.pending_capacity_scope_ref = ""
        return True

    def _apply_profile_sync(
        self,
        profiles_data: list[dict[str, Any]],
        *,
        authoritative: bool = False,
    ) -> None:
        """Merge a fresh profile list from the DB into in-memory state."""
        seen: set[str] = set()
        for p in profiles_data:
            pid = p["profile_id"]
            seen.add(pid)
            existing = self._profiles.get(pid)
            if existing:
                existing.max_parallel_runs = _validated_profile_capacity(
                    p,
                    runtime_id=self._runtime_id,
                    existing_capacity=existing.max_parallel_runs,
                )
                existing.cooldown_after_429_seconds = p.get(
                    "cooldown_after_429_seconds",
                    existing.cooldown_after_429_seconds,
                )
                existing.rate_limit_policy = p.get(
                    "rate_limit_policy", existing.rate_limit_policy
                )
                existing.enabled = p.get("enabled", existing.enabled)
                existing.owner_id = recorded_owner_id(
                    p.get("owner_id", existing.owner_id)
                )
                existing.launch_ready = p.get(
                    "launch_ready",
                    p.get("launchReady", existing.launch_ready),
                )
                existing.readiness_reason = p.get(
                    "readiness_reason", existing.readiness_reason
                )
                existing.is_default = p.get("is_default", existing.is_default)
                existing.max_lease_duration_seconds = p.get(
                    "max_lease_duration_seconds", existing.max_lease_duration_seconds
                )
                existing.provider_id = p.get("provider_id", existing.provider_id)
                existing.credential_source = p.get(
                    "credential_source", existing.credential_source
                )
                existing.tags = p.get("tags") or existing.tags
                existing.priority = p.get("priority", existing.priority)
                existing.runtime_materialization_mode = p.get(
                    "runtime_materialization_mode",
                    existing.runtime_materialization_mode,
                )
                existing.model_tiers = p.get("model_tiers") or existing.model_tiers
                existing.default_model_tier = p.get(
                    "default_model_tier", existing.default_model_tier
                )
                new_scope = str(p.get("capacity_scope_ref") or "").strip()
                if new_scope:
                    if (
                        self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH)
                        and new_scope != existing.capacity_scope_ref
                        and existing.current_leases
                    ):
                        # MoonLadderStudios/MoonMind#3882: active consumption
                        # stays attributed to the scope admitted with its
                        # lease. A Profile edit cannot move already-running
                        # units into another budget; the requested scope is
                        # persisted and applies once the affected use drains.
                        # New admissions against the old scope stay blocked
                        # until then (see _profile_admitted_by_capacity), so
                        # fresh leases cannot keep the profile nonempty
                        # against the old budget indefinitely.
                        self._get_logger().warning(
                            "Deferring capacity scope reassignment for profile "
                            "%s from %s to %s while %d lease(s) remain active",
                            pid,
                            existing.capacity_scope_ref,
                            new_scope,
                            len(existing.current_leases),
                        )
                        existing.pending_capacity_scope_ref = new_scope
                    else:
                        existing.capacity_scope_ref = new_scope
                        existing.pending_capacity_scope_ref = ""
                elif not existing.capacity_scope_ref:
                    existing.capacity_scope_ref = f"provider-profile:{pid}"
                if self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH):
                    self._apply_pending_scope_move(existing)
                existing.purpose_aware_capacity = (
                    self._purpose_aware_capacity_ledger
                )
                if not existing.effective_limit:
                    existing.effective_limit = existing.max_parallel_runs
                existing.effective_limit = min(
                    existing.effective_limit, existing.max_parallel_runs
                )
                try:
                    scoped_sync = workflow.patched(PROVIDER_CAPACITY_SCOPE_PATCH)
                except Exception:
                    scoped_sync = False
                if scoped_sync:
                    scope_ref = (
                        existing.capacity_scope_ref or f"provider-profile:{pid}"
                    )
                    if not self._shared_scope_record_missing(scope_ref):
                        self._ensure_scope(
                            scope_ref,
                            runtime_id=self._runtime_id or "",
                        )
                self._apply_profile_pricing(existing, p)
                if authoritative:
                    existing.authoritative_policy_confirmed = True
                    existing.over_capacity_legacy_snapshot = (
                        existing.execution_lease_count > existing.max_parallel_runs
                    )
            else:
                pricing = pricing_from_profile_metadata(p)
                synced_max = _validated_profile_capacity(
                    p,
                    runtime_id=self._runtime_id,
                )
                self._profiles[pid] = ProfileSlotState(
                    profile_id=pid,
                    max_parallel_runs=synced_max,
                    cooldown_after_429_seconds=p.get("cooldown_after_429_seconds", 900),
                    rate_limit_policy=p.get("rate_limit_policy", "backoff"),
                    enabled=p.get("enabled", True),
                    owner_id=recorded_owner_id(p.get("owner_id")),
                    launch_ready=p.get("launch_ready", p.get("launchReady", True)),
                    readiness_reason=p.get("readiness_reason"),
                    is_default=p.get("is_default", False),
                    max_lease_duration_seconds=p.get(
                        "max_lease_duration_seconds", _MAX_LEASE_DURATION_SECONDS
                    ),
                    provider_id=p.get("provider_id"),
                    credential_source=p.get("credential_source"),
                    tags=p.get("tags") or [],
                    priority=p.get("priority", 100),
                    runtime_materialization_mode=p.get("runtime_materialization_mode"),
                    input_per_million_usd=(
                        pricing.input_per_million_usd if pricing else None
                    ),
                    output_per_million_usd=(
                        pricing.output_per_million_usd if pricing else None
                    ),
                    pricing_source=pricing.source if pricing else None,
                    model_tiers=p.get("model_tiers") or [],
                    default_model_tier=p.get("default_model_tier", 1),
                    authoritative_policy_confirmed=authoritative,
                    capacity_scope_ref=(
                        str(p.get("capacity_scope_ref") or "").strip()
                        or f"provider-profile:{pid}"
                    ),
                    effective_limit=synced_max,
                    purpose_aware_capacity=self._purpose_aware_capacity_ledger,
                )

        # Disable profiles that were removed from DB (but don't drop leases).
        for pid in list(self._profiles.keys()):
            if pid not in seen:
                self._profiles[pid].enabled = False
                self._profiles[pid].is_default = False

    def _apply_scope_sync(self, scopes_data: list[dict[str, Any]]) -> None:
        """Merge authoritative scope configured limits without wiping adaptation.

        Effective limits adapt in-workflow via AIMD; a DB reload updates the
        configured ceiling and clamps effective down when the operator reduces
        below current effective, but never auto-raises effective (gradual
        recovery owns increases). Reducing below active usage blocks new
        grants without terminating work, since admission compares usage to
        the clamped effective.
        """
        shared_ownership = self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH)
        for entry in scopes_data:
            if not isinstance(entry, dict):
                continue
            scope_ref = str(entry.get("scope_ref") or "").strip()
            if not scope_ref:
                continue
            try:
                configured = int(entry.get("configured_limit") or 0)
            except (TypeError, ValueError):
                continue
            if configured <= 0:
                continue
            scope = self._ensure_scope(
                scope_ref,
                runtime_id=str(entry.get("runtime_id") or self._runtime_id or ""),
                provider_class=str(entry.get("provider_class") or "unknown"),
            )
            try:
                generation = int(entry.get("generation") or scope.generation)
            except (TypeError, ValueError):
                generation = scope.generation
            if shared_ownership and generation < scope.generation:
                # MoonLadderStudios/MoonMind#3882: a stale policy refresh
                # cannot roll back a newer limit or re-enable a disabled
                # scope. Only the newer authority wins.
                continue
            previous_generation = scope.generation
            if generation > scope.generation:
                scope.generation = generation
            scope.runtime_id = str(entry.get("runtime_id") or scope.runtime_id)
            scope.provider_class = str(entry.get("provider_class") or scope.provider_class)
            scope.configured_limit = configured
            scope.effective_limit = min(scope.effective_limit or configured, configured)
            if not shared_ownership:
                if scope.effective_limit >= scope.configured_limit:
                    scope.backpressure_state = "healthy"
                continue
            entry_state = str(entry.get("backpressure_state") or "").strip()
            if entry_state == "disabled":
                # An authorized disable wins immediately and fail-closed.
                scope.backpressure_state = "disabled"
            elif scope.backpressure_state == "disabled":
                # Only a newer generation carrying an explicit healthy state
                # re-enables; an equal or stale refresh never does.
                if (
                    generation > previous_generation
                    and entry_state == "healthy"
                ):
                    scope.backpressure_state = "healthy"
            elif (
                scope.backpressure_state == "probing"
                and scope.cooldown_until is None
                and scope.effective_limit >= scope.configured_limit
            ):
                # Fully recovered through the paced recovery routine: safe to
                # mark healthy again. Live "reduced"/"cooldown" episodes are
                # owned by the recovery routine, never by a reload.
                scope.backpressure_state = "healthy"

    def _prune_disabled_profiles_without_leases(self) -> None:
        """Drop stale profile metadata that cannot still own runtime leases."""
        for pid, profile in list(self._profiles.items()):
            if not profile.enabled and not profile.current_leases:
                self._profiles.pop(pid, None)

    @staticmethod
    def _apply_profile_pricing(
        profile: ProfileSlotState,
        payload: dict[str, Any],
    ) -> None:
        pricing = pricing_from_profile_metadata(payload)
        if pricing is None:
            profile.input_per_million_usd = None
            profile.output_per_million_usd = None
            profile.pricing_source = None
            return
        profile.input_per_million_usd = pricing.input_per_million_usd
        profile.output_per_million_usd = pricing.output_per_million_usd
        profile.pricing_source = pricing.source

    def _absorb_fencing_generations(self) -> None:
        """Keep the grant sequence ahead of every generation already recorded.

        Restored leases carry the generation they were granted under. Reissuing
        one of those numbers would let a stale release match a newer grant, so
        the sequence resumes above the highest generation in the ledger.
        """

        highest = self._lease_grant_sequence
        for profile in self._profiles.values():
            for lease_id in profile.current_leases:
                highest = max(highest, profile.lease_fencing_generation(lease_id))
        self._lease_grant_sequence = highest

    @staticmethod
    def _normalize_sequence(value: object) -> int:
        """Coerce a rolled-over monotonic counter, never going backwards."""

        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    def _restore_maintenance_queue(
        self, value: object
    ) -> list[dict[str, Any]]:
        """Rebuild the pending exclusive-maintenance queue with order intact."""

        if not isinstance(value, list):
            return []
        restored: list[dict[str, Any]] = []
        for entry in value:
            if not isinstance(entry, dict):
                continue
            owner_id = self._normalize_optional_string(entry.get("ownerId"))
            purpose = self._normalize_optional_string(entry.get("purpose"))
            if not owner_id or not purpose:
                # A waiter without an owner or a purpose is exactly the
                # serialized-count failure this queue exists to prevent; it
                # cannot be resumed, so it must not block admission either.
                continue
            queue_order = self._normalize_sequence(entry.get("queueOrder"))
            restored.append(
                {
                    "ownerId": owner_id,
                    "purpose": purpose,
                    "queueOrder": queue_order,
                    "queuedAt": self._normalize_optional_string(
                        entry.get("queuedAt")
                    ),
                    "metadata": (
                        dict(entry.get("metadata") or {})
                        if isinstance(entry.get("metadata"), dict)
                        else {}
                    ),
                    **(
                        {"evidenceIdentity": entry["evidenceIdentity"]}
                        if entry.get("evidenceIdentity")
                        else {}
                    ),
                }
            )
            self._maintenance_queue_sequence = max(
                self._maintenance_queue_sequence, queue_order
            )
        restored.sort(
            key=lambda item: (int(item["queueOrder"]), str(item["ownerId"]))
        )
        return restored

    @staticmethod
    def _normalize_optional_string(value: object) -> str | None:
        normalized = str(value or "").strip()
        return normalized or None

    @staticmethod
    def _normalize_capacity_limit(value: object) -> int | None:
        """Coerce a persisted adaptive limit, dropping anything unusable."""

        if value is None or isinstance(value, bool):
            return None
        try:
            limit = int(value)
        except (TypeError, ValueError):
            return None
        return limit if limit >= _MIN_ADAPTIVE_CAPACITY else None

    @staticmethod
    def _normalize_request_priority(value: object) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _normalize_queue_order(value: object) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _coerce_handoff_ttl_seconds(value: object) -> int:
        try:
            seconds = int(value or 0)
        except (TypeError, ValueError):
            return 0
        return max(0, min(seconds, _MAX_HANDOFF_RESERVATION_SECONDS))

    def _clear_expired_handoff_reservations(self, now: datetime) -> None:
        for group_id, reservation in list(self._handoff_reservations.items()):
            try:
                expires_at = datetime.fromisoformat(reservation.expires_at)
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                self._handoff_reservations.pop(group_id, None)
                continue
            if now >= expires_at:
                self._handoff_reservations.pop(group_id, None)

    def _reserved_slot_count_for_other_groups(
        self,
        profile_id: str,
        lease_group_id: str | None,
    ) -> int:
        reserved_slots = 0
        for reserved_group_id, reservation in self._handoff_reservations.items():
            if reservation.profile_id != profile_id:
                continue
            if reserved_group_id != lease_group_id:
                reserved_slots += 1
        return reserved_slots

    def _record_lease_index_conflict(
        self,
        kind: str,
        *,
        lease_id: str,
        owner_id: str | None = None,
        profile_id: str | None = None,
        existing: str | None = None,
    ) -> None:
        """Record one contradictory index entry as actionable evidence.

        MoonLadderStudios/MoonMind#3883: skipping a duplicate identity silently
        is how two authorities for one slot survive. The disagreement is kept
        (bounded, non-secret) so the manager state query can surface it and the
        conflicting entry is never merged into the winning one.
        """

        conflict = {
            "kind": kind,
            "leaseId": lease_id,
            **({"ownerId": owner_id} if owner_id else {}),
            **({"profileId": profile_id} if profile_id else {}),
            **({"existing": existing} if existing else {}),
        }
        if conflict in self._lease_index_conflicts:
            return
        self._lease_index_conflicts.append(conflict)
        self._get_logger().warning(
            "Provider profile lease index disagreement (%s) for lease %s: %s",
            kind,
            lease_id,
            conflict,
        )

    def _rebuild_lease_indexes(self) -> None:
        self._lease_profile_index = {}
        self._owner_lease_index = {}
        self._lease_owner_index = {}
        self._lease_index_conflicts = []
        for profile in self._profiles.values():
            for lease_id in profile.current_leases:
                metadata = profile.lease_metadata.get(lease_id) or {}
                owner = str(metadata.get("ownerId") or lease_id)
                self._index_lease(profile.profile_id, lease_id, owner)

    def _index_lease(self, profile_id: str, lease_id: str, owner_id: str | None = None) -> None:
        if not lease_id:
            return
        existing_profile = self._lease_profile_index.get(lease_id)
        if existing_profile is None:
            self._lease_profile_index[lease_id] = profile_id
        elif existing_profile != profile_id:
            # One lease identity cannot be held on two profiles. Keep the
            # first mapping and surface the disagreement rather than letting
            # the second profile silently inherit the lease.
            self._record_lease_index_conflict(
                "lease_profile",
                lease_id=lease_id,
                profile_id=profile_id,
                existing=existing_profile,
            )
        owner = str(owner_id or lease_id)
        if not owner:
            return
        existing_lease = self._owner_lease_index.get(owner)
        if existing_lease is None:
            self._owner_lease_index[owner] = lease_id
            self._lease_owner_index[lease_id] = owner
        elif existing_lease != lease_id:
            self._record_lease_index_conflict(
                "owner_lease",
                lease_id=lease_id,
                owner_id=owner,
                existing=existing_lease,
            )
        else:
            self._lease_owner_index[lease_id] = owner

    def _unindex_lease(self, lease_id: str) -> None:
        # A lease that leaves the in-memory ledger takes its uncommitted grant
        # record with it: there is no reservation left to make durable.
        self._uncommitted_lease_grants.pop(lease_id, None)
        self._lease_profile_index.pop(lease_id, None)
        owner = self._lease_owner_index.pop(lease_id, None)
        if owner is not None:
            if self._owner_lease_index.get(owner) == lease_id:
                del self._owner_lease_index[owner]
            return
        # Pre-contract state carries no reverse entry; fall back to the scan
        # once so a lease indexed before the reverse index existed still
        # unindexes completely.
        for mapped_owner, mapped_lease in list(self._owner_lease_index.items()):
            if mapped_lease == lease_id:
                del self._owner_lease_index[mapped_owner]

    def _profile_id_for_lease(self, requester_workflow_id: str) -> str | None:
        try:
            use_index = workflow.patched(PROVIDER_INCREMENTAL_LEASE_PATCH)
        except Exception:
            use_index = False
        if use_index:
            return self._lease_profile_index.get(requester_workflow_id)
        for profile in self._profiles.values():
            if requester_workflow_id in profile.current_leases:
                return profile.profile_id
        return None

    def _has_available_profile(
        self,
        *,
        selector: Optional[dict[str, Any]],
        execution_profile_ref: str | None,
        lease_group_id: str | None,
    ) -> bool:
        return (
            self._find_available_profile(
                selector=selector,
                execution_profile_ref=execution_profile_ref,
                lease_group_id=lease_group_id,
            )
            is not None
        )

    @staticmethod
    def _profile_matches_request(
        profile: ProfileSlotState,
        *,
        selector: Optional[dict[str, Any]],
        exact_profile_id: str | None,
    ) -> bool:
        if not profile.is_available():
            return False
        if exact_profile_id and profile.profile_id != exact_profile_id:
            return False
        if not selector:
            return True
        if selector.get("providerId") and profile.provider_id != selector.get(
            "providerId"
        ):
            return False
        if selector.get(
            "runtimeMaterializationMode"
        ) and profile.runtime_materialization_mode != selector.get(
            "runtimeMaterializationMode"
        ):
            return False

        tags_any = selector.get("tagsAny", [])
        if tags_any and not set(tags_any).intersection(set(profile.tags)):
            return False

        tags_all = selector.get("tagsAll", [])
        if tags_all and not set(tags_all).issubset(set(profile.tags)):
            return False

        return True

    async def _drain_queue(self) -> None:
        """Try to assign slots to pending requests in priority order."""
        now = workflow.now()
        durable_grants = workflow.patched(DURABLE_LEASE_GRANT_PATCH)
        self._clear_expired_handoff_reservations(now)
        remaining: list[PendingRequest] = []
        leases_changed = False
        pending_requests = self._pending_requests
        if workflow.patched(PRIORITY_PENDING_REQUESTS_PATCH):
            pending_requests = sorted(
                self._pending_requests,
                key=lambda request: -request.priority,
            )
        if workflow.patched(QUEUE_ORDER_PENDING_REQUESTS_PATCH):
            pending_requests = sorted(
                self._pending_requests,
                key=self._pending_request_sort_key,
            )
        if workflow.patched(SCHEDULED_PENDING_REQUESTS_PATCH):
            pending_requests = await self._order_pending_requests_by_schedule()
        for req in pending_requests:
            # Check if this requester already has a lease (e.g. from a retried workflow task)
            existing_profile_id = None
            for p in self._profiles.values():
                if req.requester_workflow_id in p.current_leases:
                    existing_profile_id = p.profile_id
                    break

            if self._lease_grant_is_pending(req.requester_workflow_id):
                # An Update handler holds an uncommitted reservation for this
                # requester. Signalling a slot for it now would announce
                # authority the ledger may never hold.
                remaining.append(req)
                continue

            if existing_profile_id:
                # MoonLadderStudios/MoonMind#3883: re-signalling a lease this
                # manager already holds is not a lease change, so it must not
                # cost a runtime-wide `action=save`. Under the transition
                # contract the grant was committed before the lease became
                # visible here, so the durable row is already authoritative;
                # rewriting the snapshot would replace unrelated rows with
                # model defaults and drop their compatibility class, scope
                # generation, capacity scope and cleanup-requested state.
                # Histories recorded before the contract keep the exact
                # recorded command.
                if (
                    durable_grants
                    and not self._lease_transition_contract
                    and not await self._sync_leases_to_db()
                ):
                    remaining.append(req)
                    continue
                if (
                    durable_grants
                    and self._lease_transition_contract
                    and not await self._commit_retained_lease_grant(
                        existing_profile_id, req.requester_workflow_id
                    )
                ):
                    # This reservation is held in memory precisely because its
                    # grant never committed. Signalling it now would announce a
                    # slot the ledger does not hold, and a manager restart
                    # could then grant the same capacity a second time.
                    remaining.append(req)
                    continue
                try:
                    existing_generation: int | None = None
                    if self._durable_maintenance_queue:
                        held_generation = self._profiles[
                            existing_profile_id
                        ].lease_fencing_generation(req.requester_workflow_id)
                        existing_generation = held_generation or None
                    # The generation travels only on fenced assignments, so
                    # the legacy call shape \u2014 and every recorded command
                    # it produces \u2014 is unchanged for pre-fencing histories.
                    if existing_generation is not None:
                        await self._signal_slot_assigned(
                            req.requester_workflow_id,
                            existing_profile_id,
                            fencing_generation=existing_generation,
                        )
                    else:
                        await self._signal_slot_assigned(
                            req.requester_workflow_id, existing_profile_id
                        )
                except Exception as e:
                    self._get_logger().warning(
                        "Failed to signal existing slot to %s: %s",
                        req.requester_workflow_id,
                        e,
                    )
                    if durable_grants:
                        # Signal failure is ambiguous. Keep the durable lease
                        # until workflow-status verification proves the owner
                        # terminal; releasing here could authorize a second
                        # credential consumer while the first is still alive.
                        remaining.append(req)
                    else:
                        self._profiles[existing_profile_id].release(
                            req.requester_workflow_id
                        )
                        self._unindex_lease(req.requester_workflow_id)
                        leases_changed = True
                continue

            profile = self._find_available_profile(
                selector=req.profile_selector,
                execution_profile_ref=req.execution_profile_ref,
                lease_group_id=req.lease_group_id,
            )
            grant_generation: int | None = None
            grant_metadata = req.lease_metadata
            if profile is not None and self._durable_maintenance_queue:
                # The signal grant path fences like the Update grant paths:
                # the reservation, the persisted row, and the assignment all
                # carry the same manager-owned generation, so a delayed
                # duplicate release cannot free a replacement grant that
                # reused this deterministic owner ID. Histories that predate
                # fenced grants keep the exact legacy reservation and signal.
                grant_generation = self._next_fencing_generation()
                grant_metadata = self._grant_metadata(
                    req.lease_metadata,
                    fencing_generation=grant_generation,
                    profile=profile,
                    lease_mode=CredentialLeaseMode.SHARED_EXECUTION,
                )
            if profile is not None and profile.reserve(
                req.requester_workflow_id,
                now,
                purpose=req.purpose,
                metadata=grant_metadata,
            ):
                leases_changed = True
                self._index_lease(
                    profile.profile_id,
                    req.requester_workflow_id,
                    req.requester_workflow_id,
                )
                if durable_grants:
                    self._begin_grant_handoff(req.requester_workflow_id)
                    try:
                        persisted = await self._persist_lease_grant(
                            profile,
                            req.requester_workflow_id,
                            purpose=req.purpose,
                            metadata=grant_metadata,
                        )
                    finally:
                        self._end_grant_handoff(req.requester_workflow_id)
                    if not persisted:
                        # Hold the in-memory reservation and retry persistence on
                        # the next loop. Never signal a consumer before its lease
                        # is durable.
                        self._record_uncommitted_lease_grant(
                            req.requester_workflow_id,
                            profile_id=profile.profile_id,
                            purpose=req.purpose,
                            metadata=grant_metadata,
                        )
                        remaining.append(req)
                        continue
                    self._uncommitted_lease_grants.pop(
                        req.requester_workflow_id, None
                    )
                try:
                    if grant_generation is not None:
                        await self._signal_slot_assigned(
                            req.requester_workflow_id,
                            profile.profile_id,
                            fencing_generation=grant_generation,
                        )
                    else:
                        await self._signal_slot_assigned(
                            req.requester_workflow_id, profile.profile_id
                        )
                except Exception as e:
                    self._get_logger().warning(
                        "Failed to signal slot_assigned to %s (likely completed or dead): %s",
                        req.requester_workflow_id,
                        e,
                    )
                    if durable_grants:
                        remaining.append(req)
                    else:
                        profile.release(req.requester_workflow_id)
                        self._unindex_lease(req.requester_workflow_id)
                        leases_changed = True
            else:
                remaining.append(req)
        self._pending_requests = remaining
        self._pending_requests_ordered = True

        # Persist lease changes to DB for crash recovery
        if (
            leases_changed
            and not durable_grants
            and workflow.patched(DB_LEASE_PERSISTENCE_PATCH)
        ):
            await self._sync_leases_to_db()

    @staticmethod
    def _pending_request_sort_key(
        request: PendingRequest,
    ) -> tuple[int, int, int, str]:
        queued_at = request.queued_at or ""
        if request.queue_order is None:
            return (
                -request.priority,
                0,
                0,
                queued_at,
            )
        return (
            -request.priority,
            1,
            request.queue_order,
            queued_at,
        )

    def _pending_request_order_lookup_ids(self) -> list[str]:
        """Collect the parent/root queue-order keys for pending slot requests.

        Slot requests originate from ``MoonMind.AgentRun`` child workflows, but
        the visible queue order belongs to the parent/root workflow. ``lease_group_id``
        is derived from the parent workflow id when present, so it is the primary
        lookup key; the requester workflow id is used only as a fallback.
        """
        lookup_ids: list[str] = []
        for request in self._pending_requests:
            workflow_id = self._normalize_optional_string(
                request.lease_group_id or request.requester_workflow_id
            )
            if workflow_id:
                lookup_ids.append(workflow_id)
        return list(dict.fromkeys(lookup_ids))

    async def _order_pending_requests_by_schedule(self) -> list[PendingRequest]:
        """Order pending requests by existing scheduled queue order (MM-869).

        Resolves ``scheduled_for`` / ``created_at`` for each pending request's
        parent queue-order key via the ``provider_profile.pending_request_order``
        activity, then sorts by priority DESC, scheduled_for ASC, created_at ASC,
        queue-order key ASC, requester_workflow_id ASC.

        If the ordering lookup activity fails, this logs enough context to
        diagnose the failure and falls back to the deterministic queue-order /
        priority sort so slot assignment is never blocked for that drain cycle.

        Resolved orders are cached per queue-order workflow id (their scheduled
        and created timestamps are immutable), so each id is only looked up
        once; subsequent drain cycles reuse the cache instead of re-querying the
        database. The lookup is also bounded with a ``schedule_to_start_timeout``
        so that a starved activity task queue cannot leave available
        provider-profile slots idle indefinitely waiting on this best-effort,
        non-critical ordering call -- it times out and falls back to the
        deterministic queue-order drain instead.
        """
        lookup_ids = self._pending_request_order_lookup_ids()
        # Drop cached entries for ids that are no longer pending so the cache
        # stays bounded over the lifetime of this long-lived workflow.
        if self._resolved_orders:
            lookup_set = set(lookup_ids)
            self._resolved_orders = {
                workflow_id: order
                for workflow_id, order in self._resolved_orders.items()
                if workflow_id in lookup_set
            }
        uncached_ids = [
            workflow_id
            for workflow_id in lookup_ids
            if workflow_id not in self._resolved_orders
        ]
        if uncached_ids:
            try:
                result = await workflow.execute_activity(
                    "provider_profile.pending_request_order",
                    {"workflow_ids": uncached_ids},
                    task_queue=ACTIVITY_TASK_QUEUE,
                    schedule_to_start_timeout=timedelta(seconds=30),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=2),
                        backoff_coefficient=2.0,
                        maximum_interval=timedelta(seconds=30),
                        maximum_attempts=3,
                    ),
                )
                orders = (result or {}).get("orders")
                if isinstance(orders, dict):
                    for workflow_id in uncached_ids:
                        resolved = orders.get(workflow_id)
                        self._resolved_orders[workflow_id] = (
                            resolved if isinstance(resolved, dict) else {}
                        )
            except Exception:
                self._get_logger().warning(
                    "pending_request_order activity failed; falling back to "
                    "queue-order drain for %d pending request(s) on runtime %s",
                    len(self._pending_requests),
                    self._runtime_id,
                )
                return sorted(
                    self._pending_requests,
                    key=self._pending_request_sort_key,
                )
        return sorted(
            self._pending_requests,
            key=lambda request: self._scheduled_pending_request_sort_key(
                request, self._resolved_orders
            ),
        )

    @classmethod
    def _scheduled_pending_request_sort_key(
        cls,
        request: PendingRequest,
        order_by_workflow_id: dict[str, dict[str, Any]],
    ) -> tuple[int, str, str, str, str]:
        workflow_id = (
            cls._normalize_optional_string(
                request.lease_group_id or request.requester_workflow_id
            )
            or ""
        )
        ordering = order_by_workflow_id.get(workflow_id) or {}
        scheduled_for = (
            cls._normalize_optional_string(ordering.get("scheduled_for"))
            or _FAR_FUTURE_ORDER_VALUE
        )
        created_at = (
            cls._normalize_optional_string(ordering.get("created_at"))
            or _FAR_FUTURE_ORDER_VALUE
        )
        return (
            -request.priority,
            scheduled_for,
            created_at,
            workflow_id,
            request.requester_workflow_id or "",
        )

    @staticmethod
    def _normalize_selector(
        selector: Optional[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        if not selector:
            return None
        normalized: dict[str, Any] = {}
        for key, value in selector.items():
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            if isinstance(value, list) and not value:
                continue
            normalized[key] = value
        return normalized or None

    def _find_available_profile(
        self,
        selector: Optional[dict[str, Any]] = None,
        execution_profile_ref: str | None = None,
        lease_group_id: str | None = None,
    ) -> Optional[ProfileSlotState]:
        """Find the best available profile matching the selector."""
        selector = self._normalize_selector(selector)
        allow_default_fallback = False
        owner_id = OPERATOR_OWNER_ID
        if selector:
            allow_default_fallback = bool(selector.pop("allowDefaultFallback", False))
            owner_id = recorded_owner_id(selector.pop(SELECTOR_OWNER_KEY, None))
            selector = selector or None
        exact_profile_id = str(execution_profile_ref or "").strip()
        normalized_group_id = self._normalize_optional_string(lease_group_id)
        if normalized_group_id:
            reservation = self._handoff_reservations.get(normalized_group_id)
            if reservation:
                reserved_profile = self._profiles.get(reservation.profile_id)
                if reserved_profile and self._profile_matches_request(
                    reserved_profile,
                    selector=selector,
                    exact_profile_id=exact_profile_id,
                ):
                    if not self._profile_admitted_by_capacity(reserved_profile):
                        return None
                    self._handoff_reservations.pop(normalized_group_id, None)
                    return reserved_profile
                self._handoff_reservations.pop(normalized_group_id, None)

        if exact_profile_id:
            exact_profile = self._profiles.get(exact_profile_id)
            if (
                exact_profile is None
                or not exact_profile.is_available()
                or self._usage_observation_guards(exact_profile_id)
            ):
                return None
            reserved_slots = self._reserved_slot_count_for_other_groups(
                exact_profile.profile_id, normalized_group_id
            )
            if exact_profile.available_slots <= reserved_slots:
                return None
            if not self._profile_admitted_by_capacity(
                exact_profile, reserved_slots=reserved_slots
            ):
                return None
            return (
                exact_profile
                if self._profile_matches_request(
                    exact_profile,
                    selector=selector,
                    exact_profile_id=exact_profile_id,
                )
                else None
            )

        # Routing chooses only among the requester's own profiles. An exact
        # reference was already checked against them before it was requested.
        owned_profiles = [
            profile
            for profile in self._profiles.values()
            if profile.owner_id == owner_id
        ]
        eligible_profiles: list[ProfileSlotState] = []
        for profile in owned_profiles:
            if not profile.is_available():
                continue
            if self._usage_observation_guards(profile.profile_id):
                continue
            reserved_slots = self._reserved_slot_count_for_other_groups(
                profile.profile_id, normalized_group_id
            )
            if profile.available_slots <= reserved_slots:
                continue
            if not self._profile_admitted_by_capacity(
                profile, reserved_slots=reserved_slots
            ):
                continue
            if not self._profile_matches_request(
                profile,
                selector=selector,
                exact_profile_id=None,
            ):
                continue

            eligible_profiles.append(profile)

        if not eligible_profiles:
            return None

        if not selector:
            configured_default_profiles = [
                profile
                for profile in owned_profiles
                if profile.is_default and profile.enabled and profile.launch_ready
            ]
            default_profiles = [
                profile for profile in eligible_profiles if profile.is_default
            ]
            if workflow.patched(DEFAULT_PROFILE_EXCLUSIVE_SELECTION_PATCH):
                if allow_default_fallback:
                    self._sort_profiles_for_selection(eligible_profiles)
                    return eligible_profiles[0]
                if default_profiles:
                    eligible_profiles = default_profiles
                elif configured_default_profiles:
                    return None
                elif len(eligible_profiles) == 1:
                    return eligible_profiles[0]
                self._sort_profiles_for_selection(eligible_profiles)
                return eligible_profiles[0]
            if len(default_profiles) == 1:
                return default_profiles[0]
            if len(eligible_profiles) == 1:
                return eligible_profiles[0]
            if not default_profiles:
                # Preserve lease assignment for in-flight manager state restored
                # from payloads created before is_default existed.
                eligible_profiles.sort(
                    key=lambda p: (p.priority, p.available_slots),
                    reverse=True,
                )
                return eligible_profiles[0]
            return None

        self._sort_profiles_for_selection(eligible_profiles)
        return eligible_profiles[0]

    @staticmethod
    def _billing_sort_key(profile: ProfileSlotState) -> tuple[int, float, int, int]:
        blended_price = profile.blended_per_million_usd
        has_price = 0 if blended_price is not None else 1
        price = blended_price if blended_price is not None else float("inf")
        return (has_price, price, -profile.priority, -profile.available_slots)

    @staticmethod
    def _workflow_patch_enabled(patch_id: str) -> bool:
        try:
            return workflow.patched(patch_id)
        except Exception:
            return False

    def _sort_profiles_for_selection(self, profiles: list[ProfileSlotState]) -> None:
        profiles.sort(key=lambda p: (p.priority, p.available_slots), reverse=True)

    async def _signal_slot_assigned(
        self,
        requester_workflow_id: str,
        profile_id: str,
        *,
        fencing_generation: int | None = None,
    ) -> None:
        """Send a slot_assigned signal to the requesting AgentRun workflow.

        The grant generation travels with the assignment so the holder quotes
        it back on release. A delayed duplicate release can then no longer
        free a replacement grant that reused the same deterministic owner ID.
        The generation is omitted for histories that predate fenced grants;
        the release path honours a generation-less release as legacy.
        """
        payload: dict[str, Any] = {"profile_id": profile_id}
        if fencing_generation is not None:
            payload["fencing_generation"] = int(fencing_generation)
        handle = workflow.get_external_workflow_handle(requester_workflow_id)
        await handle.signal("slot_assigned", payload)

    def _expired_lease_candidates(self) -> list[tuple[str, str]]:
        """Return ``(profile_id, lease_id)`` for every lease past its duration.

        Unlike :meth:`_evict_expired_leases` this reports without mutating: an
        expired lease keeps spending its slot until its resources are cleaned
        up and its owner is proven terminal.
        """

        now = workflow.now()
        expired: list[tuple[str, str]] = []
        for profile in self._profiles.values():
            max_duration = (
                getattr(profile, "max_lease_duration_seconds", None)
                or _MAX_LEASE_DURATION_SECONDS
            )
            if self._durable_maintenance_queue:
                for owner_id in profile.evict_expired_maintenance_waiters(
                    now, max_duration
                ):
                    self._has_new_events = True
                    self._get_logger().warning(
                        "Dropped an abandoned credential maintenance request for "
                        "profile %s queued by %s",
                        profile.profile_id,
                        owner_id,
                    )
            for lease_id in list(profile.current_leases):
                if self._lease_is_expired(profile, lease_id, now, max_duration):
                    expired.append((profile.profile_id, lease_id))
        return expired

    @staticmethod
    def _lease_duration_limit(
        profile: ProfileSlotState, lease_id: str, max_duration_seconds: int
    ) -> int:
        return (
            min(max_duration_seconds, profile.lease_max_duration_seconds(lease_id))
            if profile.purpose_aware_capacity
            else max_duration_seconds
        )

    @staticmethod
    def _lease_age_seconds(
        profile: ProfileSlotState, lease_id: str, now: datetime
    ) -> float | None:
        """Seconds since this lease was granted, or ``None`` if unknowable."""

        granted_str = profile.lease_granted_at.get(lease_id)
        if granted_str is None:
            return None
        try:
            granted_dt = datetime.fromisoformat(granted_str)
        except (ValueError, TypeError):
            return None
        if granted_dt.tzinfo is None:
            granted_dt = granted_dt.replace(tzinfo=timezone.utc)
        return (now - granted_dt).total_seconds()

    def _lease_is_expired(
        self,
        profile: ProfileSlotState,
        lease_id: str,
        now: datetime,
        max_duration_seconds: int,
    ) -> bool:
        age = self._lease_age_seconds(profile, lease_id, now)
        if age is None:
            return True
        return age > self._lease_duration_limit(
            profile, lease_id, max_duration_seconds
        )

    def _escalate_unowned_cleanup(
        self, profile: ProfileSlotState, lease_id: str
    ) -> None:
        """Publish a cleanup request that no owner has resolved in time.

        The slot stays spent — freeing it would authorize a second credential
        consumer while the first may still be running — but the manager stops
        treating the request as handled. Recording it as reconciliation
        evidence gives the stuck slot a named owner: the same operator
        reconciliation path that already consumes ``lease_index_conflicts``.
        """

        age = self._lease_age_seconds(profile, lease_id, workflow.now())
        if age is not None:
            deadline = (
                self._lease_duration_limit(
                    profile,
                    lease_id,
                    getattr(profile, "max_lease_duration_seconds", None)
                    or _MAX_LEASE_DURATION_SECONDS,
                )
                + _LEASE_CLEANUP_ESCALATION_SECONDS
            )
            if age <= deadline:
                return
        if not self._verifiable_lease_owner(profile, lease_id):
            # Nothing can ever prove this holder terminal, so the durable
            # release owner will never fire for it. That is the strongest form
            # of the same stuck slot.
            self._record_lease_index_conflict(
                "cleanup_owner_unverifiable",
                lease_id=lease_id,
                profile_id=profile.profile_id,
                existing="cleanup_requested",
            )
            return
        self._record_lease_index_conflict(
            "cleanup_unresolved",
            lease_id=lease_id,
            profile_id=profile.profile_id,
            existing="cleanup_requested",
        )

    @staticmethod
    def _verifiable_lease_owner(profile: ProfileSlotState, lease_id: str) -> bool:
        """Whether terminal evidence can ever be collected for this holder."""

        metadata = profile.lease_metadata.get(lease_id) or {}
        if metadata.get("ownerIsWorkflow") is not False:
            return True
        return bool(str(metadata.get("workflowId") or "").strip())

    def _forget_cleanup_obligation(self, lease_id: str) -> None:
        """Drop every redrive record for a lease whose obligation resolved.

        MoonLadderStudios/MoonMind#1089: the slot is freed only through the
        verified-teardown handoff or a reconciling tombstone; once either
        resolves, the stable claim, its reason, and its attempt count must
        not linger to confuse a replacement holder.
        """

        self._cleanup_requested_leases.discard(lease_id)
        self._cleanup_request_reasons.pop(lease_id, None)
        self._cleanup_delivery_attempts.pop(lease_id, None)

    def _pending_cleanup_claims(self) -> list[dict[str, Any]]:
        """Return one stable claim per outstanding cleanup obligation.

        MoonLadderStudios/MoonMind#1089: the existing AgentRun, runtime
        realizer, janitor, or operator polling ``get_state``/``manager_state``
        consumes exactly this surface and completes it through
        :meth:`report_cleanup_verified`. The claim ID (lease ID + acquired
        fence) is stable across redeliveries; only ``attempt`` advances. A
        missing profile or identity is surfaced, never treated as proof that
        no consumer exists.
        """

        claims: list[dict[str, Any]] = []
        for lease_id in sorted(self._cleanup_requested_leases):
            profile_id = ""
            fence = 0
            metadata: dict[str, Any] = {}
            consumer = "unknown"
            purpose = CredentialLeasePurpose.EXECUTION_DIRECT.value
            for pid, profile in self._profiles.items():
                if lease_id in profile.current_leases:
                    profile_id = pid
                    fence = profile.lease_fencing_generation(lease_id)
                    metadata = profile.lease_metadata.get(lease_id) or {}
                    consumer = self._lease_consumer_class(profile, lease_id)
                    try:
                        purpose = profile.lease_purpose(lease_id)
                    except Exception:
                        purpose = (
                            CredentialLeasePurpose.EXECUTION_DIRECT.value
                        )
                    break
            if not profile_id:
                profile_id = self._lease_profile_index.get(lease_id, "")
            workflow_id = str(metadata.get("workflowId") or "").strip()
            run_id = str(metadata.get("runId") or "").strip()
            evidence_identity = str(metadata.get("evidenceIdentity") or "").strip()
            claims.append(
                {
                    "lease_id": lease_id,
                    "profile_id": profile_id,
                    "fencing_generation": fence,
                    "claim_id": f"{lease_id}:{fence}",
                    "reason": self._cleanup_request_reasons.get(
                        lease_id, "cleanup_requested"
                    ),
                    "consumer": consumer,
                    "purpose": purpose,
                    "workflowId": workflow_id,
                    "runId": run_id,
                    "evidenceIdentity": evidence_identity,
                    "attempt": int(
                        self._cleanup_delivery_attempts.get(lease_id, 0)
                    ),
                }
            )
        return claims

    async def _deliver_cleanup_requests(self) -> None:
        """Re-drive outstanding cleanup obligations with their stable claim.

        MoonLadderStudios/MoonMind#1089: the first ``request_cleanup``
        transition can commit durably while its ack is lost, and a
        terminal-owner obligation created late in one pass must still reach
        the durable ledger before the next restart or Continue-As-New. Each
        pass re-issues the same fenced ``request_cleanup`` (same lease ID,
        fence, and original reason) for a bounded number of owed leases, so
        the existing owner polling the ledger or ``manager_state`` keeps
        seeing one stable claim. The slot stays spent on every outcome except
        a reconciling tombstone; escalation remains the overdue path, not the
        only path. Never frees capacity and never invents a new cleanup
        engine.
        """

        if not self._lease_transition_contract:
            return
        if not self._cleanup_requested_leases:
            return
        for claim in self._pending_cleanup_claims()[:_CLEANUP_DELIVERY_PER_PASS]:
            lease_id = str(claim["lease_id"])
            profile_id = str(claim["profile_id"])
            if not profile_id:
                continue
            profile = self._profiles.get(profile_id)
            if profile is None or lease_id not in profile.current_leases:
                continue
            outcome = await self._request_lease_cleanup(
                lease_id,
                profile_id=profile_id,
                fencing_generation=profile.lease_fencing_generation(lease_id),
                reason=str(claim["reason"] or "cleanup_requested"),
            )
            if outcome == LeaseTransitionOutcome.CLEANUP_REQUESTED.value:
                self._cleanup_requested_leases.add(lease_id)
                self._cleanup_delivery_attempts[lease_id] = int(
                    self._cleanup_delivery_attempts.get(lease_id, 0)
                ) + 1
                # This acknowledges the same outstanding claim without
                # returning capacity. Waking another pass would redeliver it
                # continuously instead of waiting for the periodic retry.
                if not self._durable_release_wakeup:
                    self._has_new_events = True
                continue
            if outcome == LeaseTransitionOutcome.ALREADY_RELEASED.value:
                # A verified release tombstoned the row while this pass was
                # owed: reconcile the in-memory ledger, never a live consumer.
                self._forget_cleanup_obligation(lease_id)
                self._unresolved_releases.pop(lease_id, None)
                profile = self._profiles.get(profile_id)
                if profile is not None and profile.release(lease_id):
                    self._unindex_lease(lease_id)
                    self._has_new_events = True
                continue
            if outcome in (
                LeaseTransitionOutcome.STALE.value,
                LeaseTransitionOutcome.CONFLICT.value,
            ):
                # The ledger describes a different authority than this
                # manager holds. Retrying forever cannot converge, so this
                # becomes actionable reconciliation evidence — while the slot
                # stays spent.
                self._cleanup_delivery_attempts[lease_id] = int(
                    self._cleanup_delivery_attempts.get(lease_id, 0)
                ) + 1
                self._record_lease_index_conflict(
                    "cleanup_delivery_unresolved",
                    lease_id=lease_id,
                    profile_id=profile_id,
                    existing=outcome,
                )
                continue
            # RETRYABLE or unknown: a lost ack or transient failure. The
            # obligation stays owed with its stable claim and is re-driven
            # on the next pass.
            self._cleanup_delivery_attempts[lease_id] = int(
                self._cleanup_delivery_attempts.get(lease_id, 0)
            ) + 1

    async def _complete_direct_cleanup_obligations(self) -> None:
        """Complete owed direct leases whose exact admitted run terminated.

        MoonLadderStudios/MoonMind#1089: an ``execution_direct`` AgentRun that
        terminates without sending its own ``release_slot`` leaves a cleanup
        obligation no host-attached janitor can own (there is no OAuth host
        lease to stop) and the dead workflow cannot poll its own claim. The
        manager is the durable automatic owner for this narrow class: a
        ``workflow_owned`` direct lease authorizes in-workflow credential use
        only, so Temporal cancellation cleans up its activities with workflow
        closure. An exact-run terminal observation (logical workflow ID bound
        to the admitted ``runId``) is therefore positive teardown evidence
        for this class \u2014 unlike host-attached consumers whose external
        containers survive workflow closure. Leases without an admitted run
        ID, with another purpose or consumer class, or with a live owner stay
        spent for their existing owner, realizer, janitor, or operator.
        """

        if not self._lease_transition_contract:
            return
        if not self._cleanup_requested_leases:
            return
        claims = [
            claim
            for claim in self._pending_cleanup_claims()
            if str(claim.get("purpose") or "")
            == CredentialLeasePurpose.EXECUTION_DIRECT.value
            and str(claim.get("consumer") or "") == "workflow_owned"
            and str(claim.get("workflowId") or "").strip()
            and str(claim.get("runId") or "").strip()
            and int(claim.get("fencing_generation") or 0) > 0
        ]
        if not claims:
            return
        workflow_ids = list(
            dict.fromkeys(str(claim["workflowId"]) for claim in claims)
        )
        run_hints = {
            str(claim["workflowId"]): str(claim["runId"]) for claim in claims
        }
        statuses = await self._verify_workflow_statuses(
            workflow_ids, run_hints=run_hints
        )
        if not statuses:
            return
        for claim in claims:
            lease_id = str(claim["lease_id"])
            workflow_id = str(claim["workflowId"])
            status_info = statuses.get(workflow_id, {})
            if status_info.get("running", True):
                continue
            profile_id = str(claim.get("profile_id") or "")
            profile = self._profiles.get(profile_id)
            if profile is None or lease_id not in profile.current_leases:
                continue
            # Re-check the admitted identity before completing: a replacement
            # holder under the same logical workflow ID must never be freed
            # from a stale claim.
            metadata = profile.lease_metadata.get(lease_id) or {}
            if str(metadata.get("runId") or "").strip() != str(
                claim.get("runId") or ""
            ).strip():
                continue
            evidence = {
                "consumer_stopped": True,
                "verified_by": "provider-profile-manager-direct-reclamation",
                "run_id": str(claim.get("runId") or ""),
                "evidence_identity": str(claim.get("evidenceIdentity") or ""),
                "owner_status": str(status_info.get("status") or "TERMINATED"),
            }
            outcome = await self._release_verified_cleanup(
                lease_id,
                profile_id=profile_id,
                fencing_generation=int(claim.get("fencing_generation") or 0),
                teardown_evidence=evidence,
                _reason="cleanup_verified_direct_owner_terminal",
            )
            if outcome in RELEASING_LEASE_OUTCOMES:
                self._unresolved_releases.pop(lease_id, None)
                self._forget_cleanup_obligation(lease_id)
                current = self._profiles.get(profile_id)
                if current is not None and current.release(lease_id):
                    self._unindex_lease(lease_id)
                    self._has_new_events = True
                    self._get_logger().warning(
                        "Reclaimed direct lease %s on profile %s after "
                        "exact-run termination of %s",
                        lease_id,
                        profile_id,
                        workflow_id,
                    )
            else:
                self._record_unresolved_release(
                    lease_id,
                    profile_id=profile_id,
                    fencing_generation=int(claim.get("fencing_generation") or 0),
                    outcome=outcome,
                    kind="verified_cleanup",
                    teardown_evidence=evidence,
                )

    async def _complete_orphaned_validation_cleanup_obligations(self) -> None:
        """Reclaim expired validation probes whose owner process is gone.

        A ``credential_validation`` lease is a bounded ephemeral probe
        (``docker run --rm ...`` isolated OpenCode v2 catalog probe with a 120s
        backend timeout and a 900s purpose lease cap), not a persistent
        host/container. When such an ``activity_owned`` obligation is
        expired past its escalation horizon and its recorded owner
        workflow is terminal or missing, the probe cannot still be
        running: the activity process that spawned the ``docker run``
        is gone with its owner. The manager is then the durable
        automatic owner, mirroring
        :meth:`_complete_direct_cleanup_obligations` for the direct
        class. Execution and host-attached purposes, live owners,
        fresh leases, and run-bound claims stay spent for their
        janitor, realizer, or operator.
        """

        if not self._lease_transition_contract:
            return
        if not self._cleanup_requested_leases:
            return
        claims = [
            claim
            for claim in self._pending_cleanup_claims()
            if str(claim.get("purpose") or "")
            == CredentialLeasePurpose.CREDENTIAL_VALIDATION.value
            and str(claim.get("consumer") or "") == "activity_owned"
            and str(claim.get("workflowId") or "").strip()
            and not str(claim.get("runId") or "").strip()
            and int(claim.get("fencing_generation") or 0) > 0
        ]
        if not claims:
            return
        workflow_ids = list(
            dict.fromkeys(str(claim["workflowId"]) for claim in claims)
        )
        statuses = await self._verify_workflow_statuses(workflow_ids)
        if not statuses:
            return
        now = workflow.now()
        for claim in claims:
            lease_id = str(claim["lease_id"])
            workflow_id = str(claim["workflowId"])
            status_info = statuses.get(workflow_id, {})
            if status_info.get("running", True):
                continue
            profile_id = str(claim.get("profile_id") or "")
            profile = self._profiles.get(profile_id)
            if profile is None or lease_id not in profile.current_leases:
                continue
            # Re-check the admitted evidence identity before completing:
            # a replacement holder under the same owner ID must never be
            # freed from a stale claim.
            metadata = profile.lease_metadata.get(lease_id) or {}
            if str(metadata.get("evidenceIdentity") or "") != str(
                claim.get("evidenceIdentity") or ""
            ):
                continue
            max_duration = (
                getattr(profile, "max_lease_duration_seconds", None)
                or _MAX_LEASE_DURATION_SECONDS
            )
            deadline = self._lease_duration_limit(
                profile, lease_id, max_duration
            ) + _LEASE_CLEANUP_ESCALATION_SECONDS
            age = self._lease_age_seconds(profile, lease_id, now)
            if age is None or age <= deadline:
                continue
            evidence = {
                "consumer_stopped": True,
                "verified_by": "provider-profile-manager-validation-reclamation",
                "evidence_identity": str(claim.get("evidenceIdentity") or ""),
                "owner_status": str(status_info.get("status") or "NOT_FOUND"),
            }
            outcome = await self._release_verified_cleanup(
                lease_id,
                profile_id=profile_id,
                fencing_generation=int(claim.get("fencing_generation") or 0),
                teardown_evidence=evidence,
                _reason="cleanup_verified_validation_owner_terminal",
            )
            if outcome in RELEASING_LEASE_OUTCOMES:
                self._unresolved_releases.pop(lease_id, None)
                self._forget_cleanup_obligation(lease_id)
                current = self._profiles.get(profile_id)
                if current is not None and current.release(lease_id):
                    self._unindex_lease(lease_id)
                    self._has_new_events = True
                    self._get_logger().warning(
                        "Reclaimed orphaned validation lease %s on profile %s "
                        "after owner terminal %s",
                        lease_id,
                        profile_id,
                        workflow_id,
                    )
            else:
                self._record_unresolved_release(
                    lease_id,
                    profile_id=profile_id,
                    fencing_generation=int(claim.get("fencing_generation") or 0),
                    outcome=outcome,
                    kind="verified_cleanup",
                    teardown_evidence=evidence,
                )

    def _record_uncommitted_lease_grant(
        self,
        lease_id: str,
        *,
        profile_id: str,
        purpose: str,
        metadata: dict[str, Any] | None,
    ) -> None:
        """Remember that one retained reservation has no durable row yet."""

        self._uncommitted_lease_grants[lease_id] = {
            "profile_id": profile_id,
            "purpose": purpose,
            "metadata": dict(metadata or {}),
        }
        self._get_logger().warning(
            "Provider profile lease grant for %s on profile %s is not durable "
            "yet; the reservation is retained for another persistence attempt",
            lease_id,
            profile_id,
        )

    async def _commit_retained_lease_grant(
        self, profile_id: str, lease_id: str
    ) -> bool:
        """Persist a retained reservation before its slot is announced.

        MoonLadderStudios/MoonMind#3883: the drain keeps an in-memory
        reservation whose grant failed so persistence can be retried. The next
        pass sees a held lease, so without this retry it would take the
        re-signal branch — which deliberately writes nothing — and hand a
        signal-based consumer a slot with no durable lease row. Returns whether
        the ledger now holds this grant.
        """

        pending = self._uncommitted_lease_grants.get(lease_id)
        if pending is None:
            return True
        profile = self._profiles.get(profile_id)
        if profile is None:
            # The profile disappeared under the reservation. The lease is not
            # durable and cannot be made durable, so it is not announced.
            return False
        persisted = await self._persist_lease_grant(
            profile,
            lease_id,
            purpose=str(pending.get("purpose") or "execution_direct"),
            metadata=dict(pending.get("metadata") or {}),
        )
        if not persisted:
            return False
        self._uncommitted_lease_grants.pop(lease_id, None)
        return True

    async def _request_cleanup_for_expired_leases(self) -> None:
        """Ask for resource cleanup on every expired lease, bounded per lease.

        Each expired lease costs one row transition. The slot is not freed
        here: terminal or NOT_FOUND ownership only ever justifies a
        capacity-consuming cleanup request while the slot stays spent. Only
        positive teardown evidence delivered through
        :meth:`report_cleanup_verified` releases the slot; neither a closed
        workflow nor a missing Temporal record proves that an external
        container, session, or copied credential stopped.

        That release is the durable owner of the request, and it can only fire
        while the holder is being verified. A cleanup request that outlives its
        escalation deadline is therefore published as actionable reconciliation
        evidence rather than left as an inert row flag on a slot that never
        comes back (MoonLadderStudios/MoonMind#1089).
        """

        for profile_id, lease_id in self._expired_lease_candidates():
            profile = self._profiles.get(profile_id)
            if profile is None:
                continue
            if lease_id in self._cleanup_requested_leases:
                self._escalate_unowned_cleanup(profile, lease_id)
                continue
            outcome = await self._request_lease_cleanup(
                lease_id,
                profile_id=profile_id,
                fencing_generation=profile.lease_fencing_generation(lease_id),
                reason="lease_expired",
            )
            if outcome == LeaseTransitionOutcome.CLEANUP_REQUESTED.value:
                self._cleanup_requested_leases.add(lease_id)
                self._cleanup_request_reasons[lease_id] = "lease_expired"
                self._cleanup_delivery_attempts.setdefault(lease_id, 0)
                self._has_new_events = True
                self._get_logger().warning(
                    "Requested resource cleanup for the expired lease %s on "
                    "profile %s; its slot stays reserved until verified "
                    "teardown",
                    lease_id,
                    profile_id,
                )
            elif outcome == LeaseTransitionOutcome.ALREADY_RELEASED.value:
                # The durable row is already a tombstone, so nothing is
                # running against it. Reconcile the in-memory ledger.
                if profile.release(lease_id):
                    self._unindex_lease(lease_id)
                    self._has_new_events = True
            else:
                self._get_logger().warning(
                    "Cleanup request for the expired lease %s on profile %s "
                    "did not resolve (%s)",
                    lease_id,
                    profile_id,
                    outcome,
                )
                # A lost ack or transient failure must not drop the owed
                # cleanup: it retries as the same fenced request_cleanup,
                # never as a capacity-freeing release.
                self._record_unresolved_release(
                    lease_id,
                    profile_id=profile_id,
                    fencing_generation=profile.lease_fencing_generation(lease_id),
                    outcome=outcome,
                    kind="cleanup_request",
                    reason="lease_expired",
                )

    def _evict_expired_leases(self) -> int:
        """Remove leases held longer than the max duration. Returns total eviction count."""
        now = workflow.now()
        total_evicted = 0
        for profile in self._profiles.values():
            max_duration = (
                getattr(profile, "max_lease_duration_seconds", None)
                or _MAX_LEASE_DURATION_SECONDS
            )
            if self._durable_maintenance_queue:
                # Pending requests are bounded too: a queue head nobody comes
                # back for blocks every consumer behind it.
                for owner_id in profile.evict_expired_maintenance_waiters(
                    now, max_duration
                ):
                    self._has_new_events = True
                    self._get_logger().warning(
                        "Dropped an abandoned credential maintenance request for "
                        "profile %s queued by %s",
                        profile.profile_id,
                        owner_id,
                    )
            evicted = profile.evict_expired_leases(now, max_duration)
            total_evicted += len(evicted)
            for wf_id in evicted:
                self._unindex_lease(wf_id)
                self._get_logger().warning(
                    "Evicted stale lease for profile %s held by %s",
                    profile.profile_id,
                    wf_id,
                )
        return total_evicted

    def _lease_holder_workflow_ids(
        self, *, include_activity_owned: bool = False
    ) -> list[str]:
        """Return unique workflow IDs that currently hold profile leases."""
        all_wf_ids: list[str] = []
        for profile in self._profiles.values():
            for lease_id in profile.current_leases:
                metadata = profile.lease_metadata.get(lease_id) or {}
                owner_is_workflow = metadata.get("ownerIsWorkflow") is not False
                owner_workflow_id = str(metadata.get("workflowId") or "").strip()
                if not owner_is_workflow and not include_activity_owned:
                    continue
                if not owner_is_workflow and not owner_workflow_id:
                    continue
                all_wf_ids.append(owner_workflow_id or lease_id)
        return list(dict.fromkeys(all_wf_ids))

    def _pending_requester_workflow_ids(self) -> list[str]:
        """Return unique workflow IDs with pending slot requests."""
        return list(
            dict.fromkeys(req.requester_workflow_id for req in self._pending_requests)
        )

    def _lease_holder_run_hints(self) -> dict[str, str]:
        """Return admitted run IDs keyed by observed workflow ID, where known.

        MoonLadderStudios/MoonMind#1089: a liveness observation must bind to
        the exact run the lease authorized. Leases admitted before the run ID
        was recorded carry no hint; a missing hint is reconciliation-needed,
        never proof of no process.
        """

        hints: dict[str, str] = {}
        for profile in self._profiles.values():
            for lease_id in profile.current_leases:
                metadata = profile.lease_metadata.get(lease_id) or {}
                run_id = str(metadata.get("runId") or "").strip()
                if not run_id:
                    continue
                owner_workflow_id = (
                    str(metadata.get("workflowId") or "").strip() or lease_id
                )
                hints.setdefault(owner_workflow_id, run_id)
        return hints

    async def _verify_workflow_statuses(
        self,
        workflow_ids: list[str],
        run_hints: dict[str, str] | None = None,
    ) -> dict[str, dict[str, Any]] | None:
        """Fetch workflow running status in bounded batches.

        MoonLadderStudios/MoonMind#1089: where the admitted lease recorded its
        run ID, the observation is bound to that exact run. A terminal
        workflow, a NOT_FOUND lookup, or an unknown consumer state only ever
        justifies a cleanup request while the slot stays spent; none of them
        proves the external consumer stopped.
        """
        unique_workflow_ids = list(dict.fromkeys(workflow_ids))
        if not unique_workflow_ids:
            return {}

        statuses: dict[str, dict[str, Any]] = {}
        for start in range(
            0,
            len(unique_workflow_ids),
            _VERIFY_WORKFLOW_STATUS_BATCH_SIZE,
        ):
            batch = unique_workflow_ids[
                start : start + _VERIFY_WORKFLOW_STATUS_BATCH_SIZE
            ]
            batch_hints = {
                wf_id: (run_hints or {}).get(wf_id)
                for wf_id in batch
                if (run_hints or {}).get(wf_id)
            }
            try:
                payload: dict[str, Any] = {"workflow_ids": batch}
                if batch_hints:
                    payload["run_ids"] = batch_hints
                result = await workflow.execute_activity(
                    "provider_profile.verify_lease_holders",
                    payload,
                    task_queue=ACTIVITY_TASK_QUEUE,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=2),
                        backoff_coefficient=2.0,
                        maximum_interval=timedelta(seconds=30),
                        maximum_attempts=3,
                    ),
                )
            except Exception:
                self._get_logger().warning(
                    "verify_lease_holders activity failed, skipping verification cycle"
                )
                return None
            statuses.update(result or {})
        return statuses

    def _terminal_lease_candidates(
        self,
        workflow_statuses: dict[str, dict[str, Any]],
        *,
        include_activity_owned: bool = False,
    ) -> list[tuple[str, str, str]]:
        """Return ``(profile_id, lease_id, status)`` for cleanup-request leases.

        MoonLadderStudios/MoonMind#1089: a terminal owner workflow, a NOT_FOUND
        lookup, or an unknown consumer state is a reason to *request* resource
        cleanup while the slot stays spent — never evidence that the
        credential consumer stopped. Neither a closed workflow nor a missing
        Temporal record retracts a token from a still-running process.
        """

        candidates: list[tuple[str, str, str]] = []
        for profile in list(self._profiles.values()):
            for wf_id in list(profile.current_leases):
                metadata = profile.lease_metadata.get(wf_id) or {}
                owner_is_workflow = metadata.get("ownerIsWorkflow") is not False
                owner_workflow_id = str(metadata.get("workflowId") or "").strip()
                if not owner_is_workflow and not include_activity_owned:
                    continue
                if not owner_is_workflow and not owner_workflow_id:
                    continue
                owner_workflow_id = owner_workflow_id or wf_id
                status_info = workflow_statuses.get(owner_workflow_id, {})
                if not status_info.get("running", True):
                    candidates.append(
                        (
                            profile.profile_id,
                            wf_id,
                            str(status_info.get("status", "UNKNOWN")),
                        )
                    )
        return candidates

    @staticmethod
    def _lease_consumer_class(profile: ProfileSlotState, lease_id: str) -> str:
        """Classify what kind of consumer one lease authorizes.

        MoonLadderStudios/MoonMind#1089: the logical workflow ID alone is
        insufficient across replacement runs, reset, or Continue-As-New. An
        unconsumed reservation (no external consumer was ever created) is
        distinct from a host-attached consumer, and a lease with no
        verifiable owner is reconciliation-needed — never proof of no
        process.
        """

        metadata = profile.lease_metadata.get(lease_id) or {}
        owner_is_workflow = metadata.get("ownerIsWorkflow")
        workflow_id = str(metadata.get("workflowId") or "").strip()
        if owner_is_workflow is False and not workflow_id:
            return "unverifiable"
        if owner_is_workflow is False:
            return "activity_owned"
        if not workflow_id:
            return "reservation"
        return "workflow_owned"

    async def _reclaim_terminal_leases_durably(
        self,
        workflow_statuses: dict[str, dict[str, Any]],
        *,
        include_activity_owned: bool = False,
    ) -> None:
        """Request cleanup for each terminal-owner lease; never release it.

        MoonLadderStudios/MoonMind#3883: reclamation used to rewrite the whole
        runtime snapshot, which let a retained writer replace unrelated rows.
        MoonLadderStudios/MoonMind#1089: terminal workflow state — including
        NOT_FOUND — is not proof that the exact runtime consumer stopped, so
        this path costs one fenced ``request_cleanup`` transition per lease
        and keeps the slot spent. Only positive teardown evidence delivered
        through :meth:`report_cleanup_verified` may release it.
        """

        for profile_id, lease_id, status in self._terminal_lease_candidates(
            workflow_statuses, include_activity_owned=include_activity_owned
        ):
            profile = self._profiles.get(profile_id)
            if profile is None:
                continue
            consumer_class = self._lease_consumer_class(profile, lease_id)
            # Note: an "unverifiable" lease (non-workflow owner with no
            # owning workflow) never appears here: with no workflow to
            # observe there is no liveness to classify, so
            # ``_terminal_lease_candidates`` skips it and the expiry path
            # names it ``cleanup_owner_unverifiable`` instead.
            outcome = await self._request_lease_cleanup(
                lease_id,
                profile_id=profile_id,
                fencing_generation=profile.lease_fencing_generation(lease_id),
                reason="owner_terminal",
            )
            if outcome == LeaseTransitionOutcome.CLEANUP_REQUESTED.value:
                newly_requested = lease_id not in self._cleanup_requested_leases
                self._cleanup_requested_leases.add(lease_id)
                self._cleanup_request_reasons[lease_id] = "owner_terminal"
                self._cleanup_delivery_attempts.setdefault(lease_id, 0)
                if newly_requested or not self._durable_release_wakeup:
                    self._has_new_events = True
                self._get_logger().warning(
                    "Requested resource cleanup for the terminal-owner lease "
                    "%s on profile %s (status=%s, consumer=%s); its slot "
                    "stays reserved until verified teardown",
                    lease_id,
                    profile_id,
                    status,
                    consumer_class,
                )
                continue
            if outcome == LeaseTransitionOutcome.ALREADY_RELEASED.value:
                # The durable row is already a tombstone written by a prior
                # verified release, so nothing is running against it.
                # Reconcile the in-memory ledger.
                self._forget_cleanup_obligation(lease_id)
                self._unresolved_releases.pop(lease_id, None)
                profile = self._profiles.get(profile_id)
                if profile is not None and profile.release(lease_id):
                    self._unindex_lease(lease_id)
                    self._has_new_events = True
                continue
            self._record_unresolved_release(
                lease_id,
                profile_id=profile_id,
                fencing_generation=profile.lease_fencing_generation(lease_id),
                outcome=outcome,
                # A failed terminal cleanup request retries as the same
                # fenced request_cleanup — never as a capacity-freeing owner
                # release — so the verified-teardown ordering survives a lost
                # ack (MoonLadderStudios/MoonMind#1089).
                kind="cleanup_request",
                reason="owner_terminal",
            )

    def _reclaim_terminal_leases(
        self,
        workflow_statuses: dict[str, dict[str, Any]],
        *,
        include_activity_owned: bool = False,
    ) -> bool:
        """Remove leases held by workflows that are in a terminal state."""
        reclaimed = False

        for profile_id, wf_id, status in self._terminal_lease_candidates(
            workflow_statuses, include_activity_owned=include_activity_owned
        ):
            profile = self._profiles.get(profile_id)
            if profile is None:
                continue
            profile.release(wf_id)
            self._unindex_lease(wf_id)
            reclaimed = True
            self._get_logger().warning(
                "Reclaimed slot for profile %s from terminated workflow %s (status=%s)",
                profile_id,
                wf_id,
                status,
            )

        return reclaimed

    def _prune_terminal_pending_requesters(
        self, workflow_statuses: dict[str, dict[str, Any]]
    ) -> int:
        """Remove pending slot requests whose requester workflows are terminal."""
        remaining: list[PendingRequest] = []
        removed_count = 0
        for request in self._pending_requests:
            status_info = workflow_statuses.get(request.requester_workflow_id, {})
            if status_info.get("running", True):
                remaining.append(request)
                continue
            removed_count += 1
            self._get_logger().warning(
                "Pruned pending slot request for terminal workflow %s (status=%s)",
                request.requester_workflow_id,
                status_info.get("status", "UNKNOWN"),
            )

        if removed_count:
            self._pending_requests = remaining
        return removed_count

    async def _verify_active_workflows(
        self,
        *,
        verify_lease_holders: bool,
        verify_activity_owned_leases: bool = False,
        verify_pending_requesters: bool,
    ) -> None:
        """Verify lease holders and pending requesters with one status pass."""
        workflow_ids: list[str] = []
        if verify_lease_holders:
            workflow_ids.extend(
                self._lease_holder_workflow_ids(
                    include_activity_owned=verify_activity_owned_leases
                )
            )
        if verify_pending_requesters:
            workflow_ids.extend(self._pending_requester_workflow_ids())

        workflow_statuses = await self._verify_workflow_statuses(
            workflow_ids, run_hints=self._lease_holder_run_hints()
        )
        if workflow_statuses is None:
            return

        reclaimed = False
        if verify_lease_holders and self._lease_transition_contract:
            await self._reclaim_terminal_leases_durably(
                workflow_statuses,
                include_activity_owned=verify_activity_owned_leases,
            )
        elif verify_lease_holders:
            reclaimed = self._reclaim_terminal_leases(
                workflow_statuses,
                include_activity_owned=verify_activity_owned_leases,
            )
        if verify_pending_requesters:
            self._prune_terminal_pending_requesters(workflow_statuses)

        if reclaimed and workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
            await self._sync_leases_to_db()

    async def _verify_lease_holders(self) -> None:
        """Request cleanup for leases whose owners look terminal.

        MoonLadderStudios/MoonMind#1089: uses the verify_lease_holders
        activity to check whether each lease-holding workflow is still
        running. A terminal or missing owner only justifies a
        capacity-consuming cleanup request — the slot stays spent until the
        designated cleanup owner confirms verified teardown.
        """
        workflow_statuses = await self._verify_workflow_statuses(
            self._lease_holder_workflow_ids(),
            run_hints=self._lease_holder_run_hints(),
        )
        if workflow_statuses is None:
            return

        if self._lease_transition_contract:
            await self._reclaim_terminal_leases_durably(workflow_statuses)
            return

        reclaimed = self._reclaim_terminal_leases(workflow_statuses)
        if reclaimed and workflow.patched(DB_LEASE_PERSISTENCE_PATCH):
            await self._sync_leases_to_db()

    async def _verify_pending_requesters(self) -> int:
        """Remove pending slot requests whose requester workflows are terminal."""
        workflow_statuses = await self._verify_workflow_statuses(
            self._pending_requester_workflow_ids()
        )
        if workflow_statuses is None:
            return 0

        return self._prune_terminal_pending_requesters(workflow_statuses)

    def _clear_expired_cooldowns(self) -> None:
        """Remove cooldown markers that have expired."""
        now = workflow.now()
        for profile in self._profiles.values():
            if profile.cooldown_until is not None:
                try:
                    cooldown_dt = datetime.fromisoformat(profile.cooldown_until)
                    if cooldown_dt.tzinfo is None:
                        cooldown_dt = cooldown_dt.replace(tzinfo=timezone.utc)
                    if now >= cooldown_dt:
                        profile.cooldown_until = None
                        profile.cooldown_reason = None
                except (ValueError, TypeError):
                    profile.cooldown_until = None
                    profile.cooldown_reason = None
        if workflow.patched(PROVIDER_CAPACITY_SCOPE_PATCH):
            self._clear_expired_scope_cooldowns(now)
            self._recover_scope_capacity(now)

    def _ensure_scope(
        self, scope_ref: str, *, runtime_id: str = "", provider_class: str = "unknown"
    ) -> CapacityScopeState:
        scope = self._scopes.get(scope_ref)
        if scope is None:
            derived_max = 0
            for profile in self._profiles.values():
                if (profile.capacity_scope_ref or f"provider-profile:{profile.profile_id}") == scope_ref:
                    derived_max = max(derived_max, profile.max_parallel_runs)
            configured = derived_max if derived_max > 0 else 1
            scope = CapacityScopeState(
                scope_ref=scope_ref,
                runtime_id=runtime_id,
                provider_class=provider_class,
                configured_limit=configured,
                effective_limit=configured,
            )
            self._scopes[scope_ref] = scope
        return scope

    def _shared_scope_record_missing(self, scope_ref: str) -> bool:
        """Whether a shared scope is referenced but has no configured record.

        MoonLadderStudios/MoonMind#3882: `provider_profile.list` can return
        profiles with an empty scope list when the scope query fails (or when
        the migration/row is missing). Such a scope must fail closed at
        admission instead of deriving positive capacity from profile maxima.
        Per-profile fallback refs ("provider-profile:<id>") keep the derived
        behavior; only an explicitly referenced shared scope with no record
        is missing.
        """

        if not scope_ref or scope_ref.startswith("provider-profile:"):
            return False
        if scope_ref in self._scopes:
            return False
        if not self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH):
            return False
        return any(
            (profile.capacity_scope_ref or "").strip() == scope_ref
            for profile in self._profiles.values()
        )

    def _scope_active_units(self, scope_ref: str) -> int:
        return sum(
            p.scope_consuming_lease_count(
                oauth_login_exempt=self._oauth_login_scope_exempt
            )
            for p in self._profiles.values()
            if (p.capacity_scope_ref or f"provider-profile:{p.profile_id}") == scope_ref
        )

    def _scope_is_available(self, scope: CapacityScopeState) -> bool:
        if scope.backpressure_state == "disabled":
            return False
        if scope.cooldown_until is not None:
            try:
                cooldown_dt = datetime.fromisoformat(scope.cooldown_until)
                if cooldown_dt.tzinfo is None:
                    cooldown_dt = cooldown_dt.replace(tzinfo=timezone.utc)
                if workflow.now() < cooldown_dt:
                    return False
            except (ValueError, TypeError):
                # Expected: malformed cooldown never blocks admission.
                pass
        return self._scope_active_units(scope.scope_ref) < max(1, scope.effective_limit)

    def _clear_expired_scope_cooldowns(self, now: datetime) -> None:
        for scope in self._scopes.values():
            if scope.cooldown_until is not None:
                try:
                    cooldown_dt = datetime.fromisoformat(scope.cooldown_until)
                    if cooldown_dt.tzinfo is None:
                        cooldown_dt = cooldown_dt.replace(tzinfo=timezone.utc)
                    if now >= cooldown_dt:
                        scope.cooldown_until = None
                        if scope.backpressure_state == "cooldown":
                            scope.backpressure_state = "probing"
                            scope.healthy_since = now.isoformat()
                except (ValueError, TypeError):
                    scope.cooldown_until = None

    def _recover_scope_capacity(self, now: datetime) -> None:
        healthy_interval = timedelta(seconds=300)
        for scope in self._scopes.values():
            if scope.backpressure_state == "disabled":
                # MoonLadderStudios/MoonMind#3882: disabled allowance never
                # self-restores on timer, poll, or restart. Only an
                # authorized re-enablement (a newer scope generation) revives
                # it through _apply_scope_sync.
                continue
            if scope.cooldown_until is not None:
                continue
            if scope.effective_limit >= scope.configured_limit:
                continue
            since_raw = scope.healthy_since or scope.last_decrease_at
            if since_raw is None:
                scope.healthy_since = now.isoformat()
                continue
            try:
                since = datetime.fromisoformat(since_raw)
                if since.tzinfo is None:
                    since = since.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                scope.healthy_since = now.isoformat()
                continue
            if now - since >= healthy_interval:
                scope.effective_limit = min(
                    scope.configured_limit, scope.effective_limit + 1
                )
                scope.last_increase_at = now.isoformat()
                scope.healthy_since = now.isoformat()
                if scope.effective_limit >= scope.configured_limit:
                    scope.backpressure_state = "healthy"
        for profile in self._profiles.values():
            # MoonLadderStudios/MoonMind#3882: this leg only converges a
            # profile effective limit left behind by a pre-#3882 throttle
            # toward its configured ceiling. It makes no throttle decisions:
            # the scope above is the single owner of halving, cooldown, and
            # paced recovery, and scope admission still gates every grant.
            effective = profile.effective_limit or profile.max_parallel_runs
            if effective >= profile.max_parallel_runs:
                continue
            if profile.cooldown_until is not None:
                continue
            profile.effective_limit = min(profile.max_parallel_runs, effective + 1)

    def _apply_scope_rate_limit(
        self,
        *,
        scope_ref: str,
        retry_after_seconds: int | None,
        report_id: str | None,
        now: datetime,
        provider_deadline: datetime | None = None,
    ) -> None:
        if report_id:
            if report_id in self._seen_rate_limit_reports:
                return
            self._seen_rate_limit_reports.append(report_id)
            del self._seen_rate_limit_reports[:-500]
        scope = self._ensure_scope(scope_ref)
        shared_throttle = self._workflow_patch_enabled(SHARED_THROTTLE_OWNERSHIP_PATCH)
        deadline = provider_deadline
        if deadline is None and retry_after_seconds is not None and retry_after_seconds > 0:
            deadline = now + timedelta(seconds=min(3600, retry_after_seconds))
        existing_until = _snapshot_time(scope.cooldown_until)
        if deadline is not None and existing_until is not None:
            deadline = max(deadline, existing_until)
            if (
                existing_until > now
                and scope.backpressure_state != "disabled"
                and shared_throttle
            ):
                # Extend the current episode without reducing capacity again.
                if deadline > existing_until:
                    scope.cooldown_until = deadline.isoformat()
                return
        scope.effective_limit = max(1, scope.effective_limit // 2)
        scope.last_decrease_at = now.isoformat()
        scope.healthy_since = None
        scope.backpressure_state = (
            "reduced" if scope.cooldown_until is None else scope.backpressure_state
        )
        if deadline is not None:
            scope.cooldown_until = deadline.isoformat()
            scope.backpressure_state = "cooldown"

    def _profile_scope_ref(self, profile: ProfileSlotState) -> str:
        return (
            profile.capacity_scope_ref or f"provider-profile:{profile.profile_id}"
        )

    def _profile_effective_available(self, profile: ProfileSlotState) -> bool:
        effective = profile.effective_limit or profile.max_parallel_runs
        return len(profile.current_leases) < max(1, effective)

    def _profile_scope_available(self, profile: ProfileSlotState) -> bool:
        scope_ref = self._profile_scope_ref(profile)
        if self._shared_scope_record_missing(scope_ref):
            # No configured record for an explicitly referenced shared
            # scope: fail closed instead of deriving positive capacity.
            self._get_logger().warning(
                "Blocking admission for profile %s: scope %s has no "
                "configured record",
                profile.profile_id,
                scope_ref,
            )
            return False
        scope = self._ensure_scope(scope_ref)
        return self._scope_is_available(scope)

    def _profile_admitted_by_capacity(
        self, profile: ProfileSlotState, *, reserved_slots: int = 0
    ) -> bool:
        try:
            scoped = workflow.patched(PROVIDER_CAPACITY_SCOPE_PATCH)
        except Exception:
            return True
        if not scoped:
            return True
        try:
            shared_ownership = self._workflow_patch_enabled(
                SHARED_THROTTLE_OWNERSHIP_PATCH
            )
        except Exception:
            shared_ownership = False
        if shared_ownership and (profile.pending_capacity_scope_ref or "").strip():
            if profile.pending_capacity_scope_ref != (
                profile.capacity_scope_ref or f"provider-profile:{profile.profile_id}"
            ):
                # A deferred scope move awaits drain: no new admissions
                # against the old budget until the affected use drains and
                # the pending scope applies.
                return False
        if not self._profile_effective_available(profile):
            return False
        if len(profile.current_leases) + reserved_slots >= max(
            1, profile.effective_limit or profile.max_parallel_runs
        ):
            return False
        return self._profile_scope_available(profile)

    def _recover_adaptive_capacity(self) -> int:
        """Step lowered effective limits back toward the configured ceiling."""

        now = workflow.now()
        recovered = 0
        for profile in self._profiles.values():
            if not profile.purpose_aware_capacity:
                continue
            if profile.recover_adaptive_capacity(now):
                recovered += 1
        return recovered

    def _build_continue_as_new_input(self) -> dict[str, Any]:
        """Serialize current state for continue-as-new."""
        profiles_list = []
        leases: dict[str, list[str]] = {}
        cooldowns: dict[str, str] = {}
        lease_times: dict[str, dict[str, str]] = {}
        lease_metadata: dict[str, dict[str, dict[str, Any]]] = {}

        for pid, state in self._profiles.items():
            profiles_list.append(
                {
                    "profile_id": pid,
                    "max_parallel_runs": state.max_parallel_runs,
                    "cooldown_after_429_seconds": state.cooldown_after_429_seconds,
                    "rate_limit_policy": state.rate_limit_policy,
                    "enabled": state.enabled,
                    **(
                        {
                            "launch_ready": state.launch_ready,
                            "readiness_reason": state.readiness_reason,
                            "cooldown_reason": state.cooldown_reason,
                        }
                        if self._workflow_patch_enabled(
                            "provider-profile-readiness-observations-v1"
                        )
                        else {}
                    ),
                    "owner_id": state.owner_id,
                    "is_default": state.is_default,
                    "max_lease_duration_seconds": state.max_lease_duration_seconds,
                    "provider_id": state.provider_id,
                    "credential_source": state.credential_source,
                    "tags": list(state.tags),
                    "priority": state.priority,
                    "runtime_materialization_mode": state.runtime_materialization_mode,
                    "input_per_million_usd": state.input_per_million_usd,
                    "output_per_million_usd": state.output_per_million_usd,
                    "pricing_source": state.pricing_source,
                    "over_capacity_legacy_snapshot": (
                        state.over_capacity_legacy_snapshot
                    ),
                    "capacity_scope_ref": state.capacity_scope_ref,
                    "pending_capacity_scope_ref": state.pending_capacity_scope_ref,
                    "adaptive_capacity_limit": state.adaptive_capacity_limit,
                    "adaptive_capacity_updated_at": (
                        state.adaptive_capacity_updated_at
                    ),
                    "effective_limit": state.effective_limit,
                    **(
                        {
                            "exclusive_maintenance_queue": [
                                dict(entry)
                                for entry in state.exclusive_maintenance_queue
                            ]
                        }
                        if self._durable_maintenance_queue
                        else {}
                    ),
                }
            )
            if state.current_leases:
                leases[pid] = list(state.current_leases)
            if state.lease_granted_at:
                lease_times[pid] = dict(state.lease_granted_at)
            if state.lease_metadata:
                lease_metadata[pid] = dict(state.lease_metadata)
            if state.cooldown_until:
                cooldowns[pid] = state.cooldown_until

        return {
            "runtime_id": self._runtime_id,
            "profiles": profiles_list,
            "leases": leases,
            "lease_granted_at": lease_times,
            "lease_metadata": lease_metadata,
            "cooldowns": cooldowns,
            "pending_requests": [
                {
                    "requester_workflow_id": r.requester_workflow_id,
                    "runtime_id": r.runtime_id,
                    "priority": r.priority,
                    "queue_order": r.queue_order,
                    "queued_at": r.queued_at,
                    "execution_profile_ref": r.execution_profile_ref,
                    "profile_selector": r.profile_selector,
                    "lease_group_id": r.lease_group_id,
                    **(
                        {
                            "purpose": r.purpose,
                            "lease_metadata": dict(r.lease_metadata),
                        }
                        if self._purpose_aware_leases
                        else {}
                    ),
                }
                for r in self._pending_requests
            ],
            "handoff_reservations": {
                group_id: {
                    "profile_id": reservation.profile_id,
                    "expires_at": reservation.expires_at,
                }
                for group_id, reservation in self._handoff_reservations.items()
            },
            "scopes": [s.to_dict() for s in self._scopes.values()],
            "seen_rate_limit_reports": list(self._seen_rate_limit_reports[-500:]),
            **(
                {
                    # Fairness and fencing are both order-sensitive, so the
                    # sequences that produce them must roll over with the state
                    # they order.
                    "maintenance_queue_sequence": self._maintenance_queue_sequence,
                    "lease_grant_sequence": self._lease_grant_sequence,
                }
                if self._durable_maintenance_queue
                else {}
            ),
            **(
                {
                    # MoonLadderStudios/MoonMind#3883: the successor inherits
                    # the in-memory lease snapshot, so it must inherit every
                    # obligation attached to it. A release that never resolved,
                    # a slot whose cleanup was requested and a reservation whose
                    # grant never committed are all authority the successor
                    # would otherwise advertise without owing anything for it.
                    "unresolved_releases": {
                        lease_id: dict(details)
                        for lease_id, details in self._unresolved_releases.items()
                    },
                    "cleanup_requested_leases": sorted(
                        self._cleanup_requested_leases
                    ),
                    # MoonLadderStudios/MoonMind#1089: the successor
                    # re-issues the same stable claim, so each obligation's
                    # original reason and attempt count roll over with it.
                    "cleanup_request_reasons": dict(
                        self._cleanup_request_reasons
                    ),
                    "cleanup_delivery_attempts": dict(
                        self._cleanup_delivery_attempts
                    ),
                    "uncommitted_lease_grants": {
                        lease_id: dict(details)
                        for lease_id, details in (
                            self._uncommitted_lease_grants.items()
                        )
                    },
                }
                if self._lease_transition_contract
                else {}
            ),
        }

    async def _load_profiles_from_db(
        self, *, prune_removed_profiles: bool = False
    ) -> bool:
        """Load provider profiles for this runtime from the database via activity."""
        self._profile_refresh_requested = False
        try:
            result = await workflow.execute_activity(
                "provider_profile.list",
                {"runtime_id": self._runtime_id},
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=2),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=30),
                    maximum_attempts=5,
                ),
            )
            profiles_data = result.get("profiles", []) if result else []
            self._apply_profile_sync(profiles_data, authoritative=True)
            if workflow.patched(PROVIDER_CAPACITY_SCOPE_PATCH):
                self._apply_scope_sync(result.get("scopes", []) if result else [])
            if prune_removed_profiles:
                self._prune_disabled_profiles_without_leases()
            self._has_db_profile_snapshot = True
            return True
        except Exception:
            self._profile_refresh_requested = True
            self._get_logger().warning(
                "Failed to refresh provider profiles from DB for runtime %s",
                self._runtime_id,
            )
            return False

    def _lease_row(self, profile: ProfileSlotState, lease_id: str) -> dict[str, Any]:
        return {
            "workflow_id": lease_id,
            "profile_id": profile.profile_id,
            "granted_at": profile.lease_granted_at.get(lease_id),
            "profileId": profile.profile_id,
            "runtimeId": self._runtime_id,
            "capacity_scope_ref": (
                profile.capacity_scope_ref
                or f"provider-profile:{profile.profile_id}"
            ),
            **dict(profile.lease_metadata.get(lease_id) or {}),
        }

    async def _persist_lease_grant(
        self,
        profile: ProfileSlotState,
        lease_id: str,
        *,
        purpose: str = "execution_direct",
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Durably record one lease grant.

        MoonLadderStudios/MoonMind#3878: at capacity ``N`` the runtime-wide
        snapshot rewrite made every grant cost O(active leases) of durable work
        and serialized unrelated profiles behind one another. Writing the single
        granted row carries the same recovery guarantee, so the incremental
        operation is the canonical path and the snapshot rewrite remains only
        for histories recorded before the incremental patch.

        Every grant funnels through here so there is exactly one place that
        decides between the incremental row write and the snapshot rewrite.
        """

        if workflow.patched(PROVIDER_INCREMENTAL_LEASE_PATCH):
            return await self._grant_lease_to_db(
                profile=profile,
                lease_id=lease_id,
                purpose=purpose,
                metadata=metadata,
            )
        return await self._sync_leases_to_db()

    async def _sync_leases_to_db(self) -> bool:
        """Persist current lease state to the database for crash recovery.

        The runtime-wide snapshot rewrite is retained only for histories
        recorded before the incremental contract. It carries this writer's own
        fencing high-water mark so the persistence owner preserves any row a
        newer writer granted: a patch marker in one workflow history cannot
        fence a stale database writer, but a durable generation comparison can
        (MoonLadderStudios/MoonMind#3883).
        """
        try:
            leases = []
            for profile in self._profiles.values():
                for wf_id in profile.current_leases:
                    leases.append(self._lease_row(profile, wf_id))
            await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {
                    "runtime_id": self._runtime_id,
                    "leases": leases,
                    "action": "save",
                    "writer_generation": int(self._lease_grant_sequence or 0),
                },
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                ),
            )
            return True
        except Exception:
            self._get_logger().warning(
                "Failed to persist leases to DB; provider capacity remains blocked"
            )
            return False

    async def _remove_lease_from_db(
        self,
        workflow_id: str,
        *,
        fencing_generation: int = 0,
        profile_id: str | None = None,
        reason: str | None = None,
    ) -> str:
        """Release one lease durably and report exactly what the ledger did.

        MoonLadderStudios/MoonMind#3883: the return value is a
        :class:`~moonmind.provider_profiles.lease_client.LeaseTransitionOutcome`
        value. Only ``released`` and ``already_released`` make the slot
        reusable; every other outcome keeps capacity unavailable. A swallowed
        exception used to look exactly like success.

        MoonLadderStudios/MoonMind#1089: this is the owner's own release.
        Terminal-owner reclamation requests cleanup instead and only
        completes through the verified-teardown release, so no caller may
        attach a cleanup flag to a capacity-freeing release here.
        """
        try:
            use_incremental = False
            try:
                use_incremental = workflow.patched(PROVIDER_INCREMENTAL_LEASE_PATCH)
            except Exception:
                use_incremental = False
            if use_incremental:
                payload: dict[str, Any] = {
                    "lease_id": workflow_id,
                    "fencing_generation": fencing_generation or 1,
                }
                if self._lease_transition_contract:
                    # Quote the generation this manager actually acquired. A
                    # hard-coded 1 asserted authority it never held, so a
                    # release either matched an unrelated row or read as stale.
                    payload["fencing_generation"] = int(fencing_generation or 0)
                    if profile_id:
                        payload["profile_id"] = profile_id
                    if reason:
                        payload["reason"] = reason
                result = await workflow.execute_activity(
                    "provider_profile.sync_slot_leases",
                    {
                        "runtime_id": self._runtime_id,
                        "leases": [payload],
                        "action": "release_one",
                    },
                    task_queue=ACTIVITY_TASK_QUEUE,
                    start_to_close_timeout=timedelta(seconds=10),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=1),
                        backoff_coefficient=2.0,
                        maximum_interval=timedelta(seconds=10),
                        maximum_attempts=3,
                    ),
                )
                return self._release_outcome(result, workflow_id)
            await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {
                    "runtime_id": self._runtime_id,
                    "leases": [{"workflow_id": workflow_id}],
                    "action": "remove",
                },
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                ),
            )
            return LeaseTransitionOutcome.RELEASED.value
        except Exception:
            self._get_logger().warning(
                "Failed to remove lease for %s from DB", workflow_id
            )
            return LeaseTransitionOutcome.RETRYABLE.value

    def _release_outcome(self, result: Any, lease_id: str) -> str:
        """Normalize one ``release_one`` result into a typed outcome."""

        if not isinstance(result, dict):
            return LeaseTransitionOutcome.RETRYABLE.value
        outcome = str(result.get("outcome") or "").strip()
        if outcome:
            try:
                return LeaseTransitionOutcome(outcome).value
            except ValueError:
                self._get_logger().warning(
                    "Unknown lease release outcome %r for %s", outcome, lease_id
                )
                return LeaseTransitionOutcome.RETRYABLE.value
        # A pre-contract Activity build answers without an outcome. Its shape
        # is unambiguous, so it maps onto the same contract.
        if result.get("error"):
            return LeaseTransitionOutcome.CONFLICT.value
        if result.get("stale"):
            return LeaseTransitionOutcome.STALE.value
        if result.get("released"):
            return (
                LeaseTransitionOutcome.ALREADY_RELEASED.value
                if result.get("duplicate")
                else LeaseTransitionOutcome.RELEASED.value
            )
        return LeaseTransitionOutcome.RETRYABLE.value

    async def _request_lease_cleanup(
        self,
        lease_id: str,
        *,
        profile_id: str,
        fencing_generation: int,
        reason: str,
    ) -> str:
        """Ask the resource owner to clean up while the slot stays spent.

        MoonLadderStudios/MoonMind#1089: an expired lease is not evidence that
        its holder stopped running. Requesting cleanup records durable,
        actionable state on the same row instead of freeing a credential
        consumer that may still be executing.
        """

        try:
            result = await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {
                    "runtime_id": self._runtime_id,
                    "leases": [
                        {
                            "lease_id": lease_id,
                            "profile_id": profile_id,
                            "fencing_generation": int(fencing_generation or 0),
                            "reason": reason,
                        }
                    ],
                    "action": "request_cleanup",
                },
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                ),
            )
        except Exception:
            self._get_logger().warning(
                "Failed to request resource cleanup for lease %s", lease_id
            )
            return LeaseTransitionOutcome.RETRYABLE.value
        if not isinstance(result, dict):
            return LeaseTransitionOutcome.RETRYABLE.value
        outcome = str(result.get("outcome") or "").strip()
        try:
            return LeaseTransitionOutcome(outcome).value
        except ValueError:
            return LeaseTransitionOutcome.RETRYABLE.value

    async def _grant_lease_to_db(
        self,
        *,
        profile: ProfileSlotState,
        lease_id: str,
        purpose: str = "execution_direct",
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Persist one lease grant; idempotent retry returns existing lease."""
        # The reserved lease already carries its expiry and fence identity;
        # merging it here is what makes the durable row replay-complete
        # (MoonLadderStudios/MoonMind#3880).
        safe = {
            **(profile.lease_metadata.get(lease_id) or {}),
            **(metadata or {}),
        }
        owner_id = str(safe.get("ownerId") or safe.get("workflowId") or lease_id)
        owner_is_workflow = safe.get("ownerIsWorkflow", True) is not False
        try:
            fencing_generation = int(safe.get("fencingGeneration") or 0)
        except (TypeError, ValueError):
            fencing_generation = 0
        evidence_identity = safe.get("evidenceIdentity")
        admitted_run_id = str(safe.get("runId") or "").strip() or None
        capacity_scope_ref = str(
            safe.get("capacityScopeRef") or self._capacity_scope_ref(profile)
        )
        # The compatibility class is the ledger mode this lease coexists
        # under. Recovery reconstructs the same mode from it instead of
        # re-deriving a narrower legacy-shaped view from the purpose alone.
        compatibility_class = str(
            safe.get("compatibilityClass") or profile.lease_mode(lease_id).value
        )
        try:
            scope_generation = int(
                safe.get("scopeGeneration") or self._scope_generation_for(profile)
            )
        except (TypeError, ValueError):
            scope_generation = self._scope_generation_for(profile)
        try:
            result = await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {
                    "runtime_id": self._runtime_id,
                    "leases": [
                        {
                            "lease_id": lease_id,
                            "workflow_id": str(safe.get("workflowId") or lease_id),
                            "profile_id": profile.profile_id,
                            "owner_id": owner_id,
                            "owner_kind": "workflow" if owner_is_workflow else "activity",
                            "purpose": purpose,
                            "compatibility_class": compatibility_class,
                            "fencing_generation": fencing_generation or 1,
                            # The scope generation the grant was actually
                            # admitted against, not a placeholder
                            # (MoonLadderStudios/MoonMind#3883).
                            "scope_generation": scope_generation,
                            "capacity_scope_ref": capacity_scope_ref,
                            "lease_state": DurableLeaseState.HELD.value,
                            "stepExecutionId": safe.get("stepExecutionId"),
                            "oauthSessionId": safe.get("oauthSessionId"),
                            "idempotencyKey": safe.get("idempotencyKey"),
                            "executionPlanRef": safe.get("executionPlanRef"),
                            "credential_generation": safe.get(
                                "credentialGeneration"
                            ),
                            "expiresAt": safe.get("expiresAt"),
                            "ownerIsWorkflow": owner_is_workflow,
                            # MoonLadderStudios/MoonMind#1089: the admitted run
                            # binds liveness to the exact run; persist it with
                            # the grant so restore and cleanup claims keep it.
                            "runId": admitted_run_id,
                            # The compact versioned identity this lease
                            # authorizes, so a manager restart restores the
                            # evidence contract with the lease rather than
                            # inferring it from the owner ID alone.
                            "safe_metadata": (
                                {
                                    **(
                                        {"evidenceIdentity": str(evidence_identity)}
                                        if evidence_identity
                                        else {}
                                    ),
                                    # A restarted manager keeps guarding every
                                    # alias of an observed credential home.
                                    **{
                                        key: safe[key]
                                        for key in (
                                            "credentialResourceKey",
                                            "credentialAliasProfileIds",
                                        )
                                        if safe.get(key)
                                    },
                                    **(
                                        {"runId": str(admitted_run_id)}
                                        if admitted_run_id
                                        else {}
                                    ),
                                }
                                or None
                            ),
                        }
                    ],
                    "action": "grant",
                },
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                ),
            )
            if isinstance(result, dict) and result.get("error"):
                return False
            return True
        except Exception:
            self._get_logger().warning(
                "Failed to persist lease grant for %s", lease_id
            )
            if not self._lease_transition_contract:
                return False
            # MoonLadderStudios/MoonMind#3883: a database write can time out
            # *after* it commits. Rolling the reservation back on that evidence
            # alone would abandon a live grant, and granting again would create
            # a second authority. The stable lease identity is reused to ask
            # the ledger what it actually holds.
            return await self._grant_committed_after_ambiguous_write(
                lease_id=lease_id,
                attempted={
                    "profile_id": profile.profile_id,
                    "owner_id": owner_id,
                    "owner_kind": "workflow" if owner_is_workflow else "activity",
                    "purpose": purpose,
                    "compatibility_class": compatibility_class,
                    "capacity_scope_ref": capacity_scope_ref,
                    "scope_generation": scope_generation,
                    "credential_generation": safe.get("credentialGeneration"),
                    "execution_plan_ref": safe.get("executionPlanRef"),
                    "evidence_identity": (
                        str(evidence_identity) if evidence_identity else ""
                    ),
                    "fencing_generation": fencing_generation or 1,
                },
            )

    #: Every immutable field of one grant identity, paired with how the two
    #: sides are compared. A row that matches on lease ID, profile, state and
    #: fence can still describe a different owner, purpose, compatibility
    #: class, capacity scope, credential generation, execution plan or
    #: evidence identity — especially a migrated generation-1 row — so an
    #: ambiguous write is only treated as committed when every one of them
    #: agrees (MoonLadderStudios/MoonMind#3883).
    _GRANT_IDENTITY_FIELDS: tuple[tuple[str, str], ...] = (
        ("profile_id", "text"),
        ("owner_id", "text"),
        ("owner_kind", "text"),
        ("purpose", "text"),
        ("compatibility_class", "text"),
        ("capacity_scope_ref", "text"),
        ("execution_plan_ref", "text"),
        ("evidence_identity", "text"),
        ("scope_generation", "number"),
        ("credential_generation", "number"),
        ("fencing_generation", "number"),
    )

    @staticmethod
    def _grant_identity_matches(row: dict[str, Any], attempted: dict[str, Any]) -> bool:
        """Whether a described row is the exact grant this manager attempted."""

        for field, kind in (
            MoonMindProviderProfileManagerWorkflow._GRANT_IDENTITY_FIELDS
        ):
            expected = attempted.get(field)
            if kind == "number":
                actual = row.get(field)
                if expected is None or actual is None:
                    # A grant that named no generation would have written none.
                    # A row that carries one is a different unit of authority.
                    if expected is not None or actual is not None:
                        return False
                    continue
                try:
                    if int(actual) != int(expected):
                        return False
                except (TypeError, ValueError):
                    return False
                continue
            if str(row.get(field) or "") != str(expected or ""):
                return False
        return True

    async def _grant_committed_after_ambiguous_write(
        self,
        *,
        lease_id: str,
        attempted: dict[str, Any],
    ) -> bool:
        """Whether the ledger already holds the grant this write may have made."""

        try:
            result = await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {
                    "runtime_id": self._runtime_id,
                    "leases": [{"lease_id": lease_id}],
                    "action": "describe",
                },
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=1),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=10),
                    maximum_attempts=3,
                ),
            )
        except Exception:
            # Still ambiguous. Report failure so the caller keeps capacity
            # blocked rather than announcing authority nobody has confirmed.
            self._get_logger().warning(
                "Could not reconcile the durable state of lease %s", lease_id
            )
            return False
        if not isinstance(result, dict) or not result.get("found"):
            return False
        row = result.get("lease") or {}
        if str(row.get("lease_state") or "") != DurableLeaseState.HELD.value:
            return False
        if not self._grant_identity_matches(row, attempted):
            # The ledger holds a different unit of authority under this lease
            # ID. Inheriting it would hand the caller a grant the ledger never
            # made, so the write stays unresolved and capacity stays blocked.
            self._get_logger().warning(
                "An ambiguous lease write for %s names a different durable "
                "identity than the attempted grant; capacity stays blocked",
                lease_id,
            )
            return False
        self._get_logger().info(
            "Reconciled an ambiguous lease grant for %s: the ledger already "
            "holds generation %s",
            lease_id,
            row.get("fencing_generation"),
        )
        return True

    async def _purge_released_lease_rows(self) -> None:
        """Delete release tombstones older than the redelivery horizon."""

        try:
            await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {
                    "runtime_id": self._runtime_id,
                    "action": "purge_released",
                    "leases": [
                        {"older_than_seconds": _LEASE_TOMBSTONE_RETENTION_SECONDS}
                    ],
                },
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=2),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=30),
                    maximum_attempts=3,
                ),
            )
        except Exception:
            self._get_logger().warning(
                "Failed to purge released provider profile lease rows"
            )

    async def _load_leases_from_db(self) -> bool:
        """Load persisted leases from DB and reconnect to running workflows.

        On manager startup (after a crash), we load leases from the DB and
        send slot_assigned to any workflows that had active leases. This
        prevents workflows from being orphaned when the manager restarts.

        This method is called after profiles are loaded on startup.
        """
        try:
            result = await workflow.execute_activity(
                "provider_profile.sync_slot_leases",
                {"runtime_id": self._runtime_id, "action": "load"},
                task_queue=ACTIVITY_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=2),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=30),
                    maximum_attempts=3,
                ),
            )
            leases = result.get("leases", []) if result else []

            if self._lease_transition_contract:
                # MoonLadderStudios/MoonMind#3883: a state the contract does
                # not know is not free capacity and not a row to drop. It
                # blocks new admission and becomes actionable reconciliation
                # evidence, as does an index disagreement between live rows.
                unreconciled = (result or {}).get("unreconciled") or []
                conflicts = (result or {}).get("conflicts") or []
                if unreconciled or conflicts:
                    self._lease_index_conflicts.extend(
                        [
                            {"kind": "unreconciled_state", **dict(entry)}
                            for entry in unreconciled
                            if isinstance(entry, dict)
                        ]
                        + [
                            {"kind": "durable_identity", **dict(entry)}
                            for entry in conflicts
                            if isinstance(entry, dict)
                        ]
                    )
                    self._get_logger().error(
                        "Provider profile lease recovery found %d unreconciled "
                        "lease states and %d durable identity conflicts for "
                        "runtime %s; refusing to admit new capacity",
                        len(unreconciled),
                        len(conflicts),
                        self._runtime_id,
                    )
                    return False

            # The high-water mark is stored independently of the live rows:
            # release tombstones keep their generation, so a fresh manager
            # that finds no live rows still resumes above every number it
            # ever issued instead of reissuing generation 1, where a delayed
            # retry of an earlier release could free the replacement holder.
            try:
                persisted_high_water = int(
                    (result or {}).get("max_fencing_generation") or 0
                )
            except (TypeError, ValueError):
                persisted_high_water = 0
            if persisted_high_water > self._lease_grant_sequence:
                self._lease_grant_sequence = persisted_high_water

            if not leases:
                self._get_logger().info(
                    "No persisted leases found in DB for runtime %s", self._runtime_id
                )
                return True

            self._get_logger().info(
                "Restoring %d persisted leases from DB for runtime %s",
                len(leases),
                self._runtime_id,
            )

            # Reconnect to each workflow that had a lease.
            # We send slot_assigned with the persisted profile_id.
            # The workflow will either:
            # - Already have a slot and ignore the duplicate signal
            # - Be waiting and receive the slot assignment
            # - Have a mismatch and re-request if needed
            for lease in leases:
                wf_id = lease.get("workflow_id")
                profile_id = lease.get("profile_id")
                if not wf_id or not profile_id:
                    continue

                # Check if this profile still exists. A disabled profile must
                # still retain an existing lease; disabled only prevents new
                # grants. If the profile is missing entirely, the manager
                # cannot safely establish the credential authority boundary.
                profile = self._profiles.get(profile_id)
                purpose = str(lease.get("purpose") or "execution_direct")
                is_maintenance = purpose not in {
                    CredentialLeasePurpose.EXECUTION_DIRECT.value,
                    CredentialLeasePurpose.EXECUTION_OMNIGENT.value,
                }
                durable_grants = workflow.patched(DURABLE_LEASE_GRANT_PATCH)
                if not profile:
                    self._get_logger().warning(
                        "Persisted lease for %s references unknown profile %s",
                        wf_id,
                        profile_id,
                    )
                    if durable_grants:
                        return False
                    continue
                if not durable_grants and not profile.enabled and not is_maintenance:
                    self._get_logger().warning(
                        "Persisted lease for %s references disabled profile %s, skipping",
                        wf_id,
                        profile_id,
                    )
                    continue

                # Restore the lease to the profile's current_leases
                if wf_id not in profile.current_leases:
                    profile.current_leases.append(wf_id)
                    granted_at = lease.get("granted_at")
                    if granted_at:
                        profile.lease_granted_at[wf_id] = granted_at
                    safe_metadata = lease.get("safeMetadata")
                    restored_identity = (
                        safe_metadata.get("evidenceIdentity")
                        if isinstance(safe_metadata, dict)
                        else None
                    )
                    restored_run_id = (
                        lease.get("runId")
                        or (
                            safe_metadata.get("runId")
                            if isinstance(safe_metadata, dict)
                            else None
                        )
                    )
                    profile.lease_metadata[wf_id] = {
                        "leaseId": lease.get("leaseId") or wf_id,
                        "ownerId": lease.get("ownerId") or wf_id,
                        "purpose": purpose,
                        **{
                            key: lease[key]
                            for key in (
                                "workflowId",
                                "stepExecutionId",
                                "oauthSessionId",
                                "idempotencyKey",
                                "ownerIsWorkflow",
                                # Restoring the fence is what lets a run that
                                # survived a manager restart consume its
                                # admitted capacity by inspection alone
                                # (MoonLadderStudios/MoonMind#3880).
                                "executionPlanRef",
                                "credentialGeneration",
                                "expiresAt",
                            )
                            if lease.get(key) is not None
                        },
                        # MoonLadderStudios/MoonMind#3883: restore the mode and
                        # the admission generations the lease was granted
                        # under, not a narrower legacy-shaped view of them.
                        **(
                            {
                                key: lease[key]
                                for key in (
                                    "compatibilityClass",
                                    "capacityScopeRef",
                                    "scopeGeneration",
                                    "ownerKind",
                                )
                                if lease.get(key) is not None
                            }
                            if self._lease_transition_contract
                            else {}
                        ),
                        **(
                            {
                                "fencingGeneration": self._normalize_sequence(
                                    lease.get("fencingGeneration")
                                )
                            }
                            if lease.get("fencingGeneration") is not None
                            else {}
                        ),
                        **(
                            {"evidenceIdentity": str(restored_identity)}
                            if restored_identity
                            else {}
                        ),
                        **(
                            {"runId": str(restored_run_id).strip()}
                            if restored_run_id
                            and str(restored_run_id).strip()
                            else {}
                        ),
                        **(
                            {
                                key: safe_metadata[key]
                                for key in (
                                    "credentialResourceKey",
                                    "credentialAliasProfileIds",
                                )
                                if safe_metadata.get(key)
                            }
                            if isinstance(safe_metadata, dict)
                            else {}
                        ),
                    }
                    self._index_lease(
                        profile_id,
                        wf_id,
                        str(lease.get("ownerId") or wf_id),
                    )
                    if (
                        self._lease_transition_contract
                        and str(lease.get("leaseState") or "")
                        == DurableLeaseState.CLEANUP_REQUESTED.value
                    ):
                        # The slot is still spent and its cleanup request is
                        # already durable; do not re-request it on restore.
                        # The redrive re-issues the same stable claim, so the
                        # restored obligation keeps the row's recorded reason
                        # (falling back to a default only when the row names
                        # none) and a zeroed attempt count rather than no
                        # claim at all. Re-issuing a different reason would
                        # rewrite the ledger's cleanupReason metadata.
                        self._cleanup_requested_leases.add(wf_id)
                        restored_reason = ""
                        safe_metadata = lease.get("safeMetadata")
                        if isinstance(safe_metadata, dict):
                            restored_reason = str(
                                safe_metadata.get("cleanupReason") or ""
                            ).strip()
                        self._cleanup_request_reasons.setdefault(
                            wf_id, restored_reason or "cleanup_requested"
                        )
                        self._cleanup_delivery_attempts.setdefault(wf_id, 0)
                    self._lease_grant_sequence = max(
                        self._lease_grant_sequence,
                        profile.lease_fencing_generation(wf_id),
                    )

                # Send slot_assigned to the workflow to reconnect
                if is_maintenance:
                    continue
                try:
                    reconnect_generation: int | None = None
                    if self._durable_maintenance_queue:
                        restored_generation = profile.lease_fencing_generation(
                            wf_id
                        )
                        reconnect_generation = restored_generation or None
                    if reconnect_generation is not None:
                        await self._signal_slot_assigned(
                            wf_id,
                            profile_id,
                            fencing_generation=reconnect_generation,
                        )
                    else:
                        await self._signal_slot_assigned(wf_id, profile_id)
                    self._get_logger().info(
                        "Restored lease: %s -> profile %s", wf_id, profile_id
                    )
                except Exception as e:
                    self._get_logger().warning(
                        "Failed to reconnect to workflow %s: %s", wf_id, e
                    )
                    if not durable_grants:
                        # Preserve the old behavior for replaying histories
                        # recorded before ambiguous reconnect failures became
                        # fail-closed.
                        restored_generation = profile.lease_fencing_generation(wf_id)
                        profile.release(wf_id)
                        self._unindex_lease(wf_id)
                        await self._remove_lease_from_db(
                            wf_id, fencing_generation=restored_generation
                        )

            if self._lease_transition_contract and self._lease_index_conflicts:
                self._get_logger().error(
                    "Provider profile lease recovery rebuilt contradictory "
                    "lease indexes for runtime %s: %s",
                    self._runtime_id,
                    self._lease_index_conflicts,
                )
                return False

            return True

        except Exception:
            self._get_logger().warning(
                "Failed to load leases from DB; refusing unverified capacity"
            )
            return False
