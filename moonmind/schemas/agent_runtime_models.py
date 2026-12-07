"""Canonical contracts for managed and external agent runtime execution."""

from __future__ import annotations

import posixpath
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Mapping, NoReturn, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from moonmind.schemas._validation import require_non_blank
from moonmind.schemas.managed_session_models import (
    CodexManagedSessionBinding,
    canonical_managed_session_runtime_id,
)
from moonmind.provider_profiles.model_tiers import ModelEffortTierPolicy
from moonmind.schemas.temporal_payload_policy import validate_compact_temporal_mapping
from moonmind.schemas.workload_models import parse_cpu_units, parse_size_bytes

AgentKind = Literal["external", "managed"]
ExternalExecutionStyle = Literal["polling", "streaming_gateway"]
# ``auto`` selects the run's runtime (and skill) at planning time. It is never a
# runtime identity: an execution request must always name the resolved runtime.
AUTO_RUNTIME_SENTINEL = "auto"
MANAGED_PROCESS_LOST_DURING_RECONCILIATION = (
    "MANAGED_PROCESS_LOST_DURING_RECONCILIATION"
)

# --- Execution budget authority ----------------------------------------------
# One shared timeout authority for an agent run (MoonLadderStudios/MoonMind#3685
# review): the AgentRun workflow's execution budget and the managed process
# supervisor's kill deadline are the same boundary and must derive from the same
# value. Previously the workflow defaulted managed runs one way while
# ``agent_runtime.launch`` independently defaulted the supervisor to 3600s, so an
# explicitly requested larger budget could not take effect — the process was
# still killed at one hour.
#
# The budget is progress-aware. ``timeout_seconds`` is the *base* budget: the
# point at which a run that cannot demonstrate progress is terminated. A run that
# is still making observable progress when the base budget expires keeps running
# until either progress goes stale for ``progress_stall_seconds`` or the hard
# ceiling ``max_timeout_seconds`` is reached. Wall-clock alone is not evidence of
# a stuck run: a one-shot runtime such as ``claude -p`` emits nothing until it
# finishes, so terminating on elapsed time alone destroys healthy long runs
# (MoonLadderStudios/MoonMind#3771 — an hour of uncommitted work discarded from a
# run that was writing files three seconds before the kill).
DEFAULT_MANAGED_TIMEOUT_SECONDS = 3600  # 1 hour
DEFAULT_EXTERNAL_TIMEOUT_SECONDS = 21600  # 6 hours
# How far progress may carry a run past its base budget, as a multiple of that
# budget. Deriving the ceiling from the base rather than fixing it absolutely
# keeps an explicit budget meaningful: asking for a tight 60s budget yields a
# tight ceiling, not a six-hour one. An operator who wants a specific ceiling
# sets ``max_timeout_seconds`` directly.
DEFAULT_PROGRESS_EXTENSION_FACTOR = 6
# Absolute safety cap. No budget, however configured, lets one agent run hold a
# provider slot longer than this.
MAX_EXECUTION_BUDGET_SECONDS = 86400  # 24 hours
# How long observable progress may go stale before an over-base run is treated as
# stuck. Wide enough to cover a long provider call or a quiet compile/test
# stretch, short enough that a genuinely wedged process is not carried to the
# ceiling. Never longer than the base budget itself — a run is not given more
# time to prove it is alive than it was originally given to finish.
DEFAULT_PROGRESS_STALL_SECONDS = 900  # 15 minutes

# Outcome of one execution-budget evaluation.
#   ``continue``            -- the run may keep executing
#   ``expired_no_progress`` -- base budget elapsed and progress is stale/absent
#   ``expired_max_budget``  -- the hard ceiling was reached
ExecutionBudgetVerdict = Literal[
    "continue",
    "expired_no_progress",
    "expired_max_budget",
]

# Which budget decision a run is executing under. This travels in the launch
# request's timeout policy so the supervisor enforces the *same* decision the
# workflow enforces, rather than independently re-deriving a progress-aware
# ceiling. An AgentRun history that predates the progress-aware patch keeps its
# flat deadline; without this the workflow would time out at the base window and
# release the provider slot while the supervisor kept the process alive to a
# derived ceiling it was never granted.
#   ``progress_aware`` -- observed progress extends the run past the base window
#   ``flat``           -- the base window is the only deadline
ExecutionBudgetMode = Literal["progress_aware", "flat"]
# Timeout-policy key carrying :data:`ExecutionBudgetMode` across the boundary.
EXECUTION_BUDGET_MODE_KEY = "execution_budget_mode"
EXECUTION_FINISHING_ALLOWANCE_SECONDS = 60


class ExecutionBudget(BaseModel):
    """The resolved, progress-aware execution budget for one agent run.

    Every boundary that can end a run for exceeding its time — the AgentRun
    workflow loop and the managed process supervisor — resolves this from the
    same ``timeout_policy`` and applies :func:`evaluate_execution_budget` to the
    same progress evidence, so the two deadlines cannot diverge.
    """

    model_config = ConfigDict(populate_by_name=True, frozen=True)

    base_seconds: int = Field(alias="baseSeconds")
    max_seconds: int = Field(alias="maxSeconds")
    progress_stall_seconds: int = Field(alias="progressStallSeconds")
    mode: ExecutionBudgetMode = Field(default="progress_aware", alias="mode")

    def as_timeout_policy(self) -> dict[str, Any]:
        """Return the policy mapping that republishes this budget to callees.

        The workflow publishes this into the launch request so the supervisor
        enforces the identical budget. Keys match the snake_case names read by
        :func:`resolve_execution_budget`. The mode travels with the numbers: a
        callee that re-resolves the budget must reach the same decision, not a
        progress-aware one derived from a flat run's base window.
        """

        return {
            "timeout_seconds": self.base_seconds,
            "max_timeout_seconds": self.max_seconds,
            "progress_stall_seconds": self.progress_stall_seconds,
            EXECUTION_BUDGET_MODE_KEY: self.mode,
        }

    def as_flat(self) -> "ExecutionBudget":
        """This budget with the base window as its only deadline.

        Used to publish the deadline a pre-progress-aware AgentRun history is
        actually enforcing, so the supervisor cannot outlive the workflow that
        owns the run's provider slot.
        """

        return ExecutionBudget(
            base_seconds=self.base_seconds,
            max_seconds=self.base_seconds,
            progress_stall_seconds=self.base_seconds,
            mode="flat",
        )

    def deadline_seconds(self, last_progress_seconds: float | None = None) -> float:
        """Effective deadline on the logical step's productive-time clock."""

        if self.mode == "flat" or last_progress_seconds is None:
            return float(self.base_seconds)
        return float(
            min(
                self.max_seconds,
                max(
                    self.base_seconds,
                    last_progress_seconds + self.progress_stall_seconds,
                ),
            )
        )


class ExecutionBudgetExhausted(TimeoutError):
    """The admitted execution or finishing allowance cannot start an operation."""


class ExecutionBudgetContext(BaseModel):
    """Durable accounting for the existing budget, owned by the workflow.

    Capacity waiting and explicit pauses suspend this clock. Cooldown, transport
    retries and automatic successors consume it. A finishing deadline permits
    observation, saving and cleanup only; it never authorizes another turn.
    """

    model_config = ConfigDict(populate_by_name=True, frozen=True, extra="forbid")

    budget: ExecutionBudget
    logical_step_id: str = Field(alias="logicalStepId", min_length=1, max_length=255)
    attempt_id: str = Field(alias="attemptId", min_length=1, max_length=255)
    admitted_at: datetime = Field(alias="admittedAt")
    consumed_seconds: float = Field(
        0, alias="consumedSeconds", ge=0, allow_inf_nan=False
    )
    excluded_seconds: float = Field(
        0, alias="excludedSeconds", ge=0, allow_inf_nan=False
    )
    suspended_at: datetime | None = Field(None, alias="suspendedAt")
    last_progress_seconds: float | None = Field(None, alias="lastProgressSeconds", ge=0)
    recovery_count: int = Field(0, alias="recoveryCount", ge=0)
    # Aggregate wall-clock authority is independent of productive-time pauses.
    # Omit absent deadlines to preserve serialized commands in retained histories.
    execution_deadline: datetime | None = Field(
        None, alias="executionDeadline", exclude_if=lambda value: value is None
    )
    finishing_started_at: datetime | None = Field(None, alias="finishingStartedAt")
    finishing_deadline: datetime | None = Field(None, alias="finishingDeadline")

    @field_validator(
        "admitted_at",
        "suspended_at",
        "finishing_started_at",
        "finishing_deadline",
        "execution_deadline",
    )
    @classmethod
    def _utc_clock(cls, value: datetime | None) -> datetime | None:
        return (
            value.replace(tzinfo=UTC)
            if value is not None and value.tzinfo is None
            else value
        )

    def elapsed_seconds(self, now: datetime) -> float:
        at = min(now, self.finishing_started_at or now, self.suspended_at or now)
        return self.consumed_seconds + max(
            0.0, (at - self.admitted_at).total_seconds() - self.excluded_seconds
        )

    def remaining_seconds(self, now: datetime, *, finishing: bool = False) -> float:
        if finishing:
            if self.finishing_deadline is None:
                raise ValueError("finishing allowance has not been admitted")
            return max(0.0, (self.finishing_deadline - now).total_seconds())
        if self.finishing_deadline is not None:
            return 0.0
        remaining = self.budget.deadline_seconds(
            self.last_progress_seconds
        ) - self.elapsed_seconds(now)
        if self.execution_deadline is not None:
            remaining = min(remaining, (self.execution_deadline - now).total_seconds())
        return max(0.0, remaining)

    def effective_deadline(self, now: datetime) -> datetime:
        return now + timedelta(seconds=self.remaining_seconds(now))

    def activity_timeouts(
        self,
        *,
        now: datetime,
        start_to_close_seconds: float,
        schedule_to_close_seconds: float,
        finishing: bool = False,
        operation_deadline: datetime | None = None,
    ) -> dict[str, timedelta]:
        remaining = self.remaining_seconds(now, finishing=finishing)
        if operation_deadline is not None:
            remaining = min(remaining, (operation_deadline - now).total_seconds())
        if remaining <= 0:
            raise ExecutionBudgetExhausted("logical step allowance exhausted")
        return {
            "start_to_close_timeout": timedelta(
                seconds=min(start_to_close_seconds, remaining)
            ),
            "schedule_to_close_timeout": timedelta(
                seconds=min(schedule_to_close_seconds, remaining)
            ),
        }

    def observe_progress(self, now: datetime) -> "ExecutionBudgetContext":
        if self.finishing_deadline is not None:
            return self
        return self.model_copy(
            update={
                "last_progress_seconds": max(
                    self.last_progress_seconds or 0, self.elapsed_seconds(now)
                )
            }
        )

    def suspend(self, now: datetime) -> "ExecutionBudgetContext":
        if self.suspended_at is not None or self.finishing_deadline is not None:
            return self
        return self.model_copy(update={"suspended_at": now})

    def resume(self, now: datetime) -> "ExecutionBudgetContext":
        if self.suspended_at is None:
            return self
        return self.model_copy(
            update={
                "excluded_seconds": self.excluded_seconds
                + max(0.0, (now - self.suspended_at).total_seconds()),
                "suspended_at": None,
            }
        )

    def successor(self, *, now: datetime, attempt_id: str) -> "ExecutionBudgetContext":
        if self.remaining_seconds(now) <= 0:
            raise ExecutionBudgetExhausted("no allowance for an automatic successor")
        return self.model_copy(
            update={
                "admitted_at": now,
                "consumed_seconds": self.elapsed_seconds(now),
                "excluded_seconds": 0,
                "suspended_at": None,
                "attempt_id": attempt_id,
                "recovery_count": self.recovery_count + 1,
            }
        )

    def begin_finishing(
        self, now: datetime, *, deadline: datetime | None = None
    ) -> "ExecutionBudgetContext":
        """Commit finishing once, retaining any earlier observation deadline."""
        if self.finishing_deadline is not None:
            return self
        finishing_deadline = now + timedelta(
            seconds=EXECUTION_FINISHING_ALLOWANCE_SECONDS
        )
        return self.model_copy(
            update={
                "finishing_started_at": now,
                "finishing_deadline": (
                    min(finishing_deadline, deadline)
                    if deadline is not None
                    else finishing_deadline
                ),
            }
        )


def _read_timeout_policy_value(
    timeout_policy: Mapping[str, Any] | Any | None,
    key: str,
) -> int | None:
    """Read one positive integer from a mapping-or-object timeout policy."""

    if timeout_policy is None:
        return None
    if isinstance(timeout_policy, Mapping):
        requested = timeout_policy.get(key)
    else:
        requested = getattr(timeout_policy, key, None)
    if requested is None:
        return None
    try:
        seconds = int(requested)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _read_execution_budget_mode(
    timeout_policy: Mapping[str, Any] | Any | None,
) -> ExecutionBudgetMode:
    """Read the published budget mode, defaulting to progress-aware.

    A policy with no mode is either a direct launch or a caller that predates the
    key; both get the current decision, which is what they would have resolved
    before the key existed.
    """

    if timeout_policy is None:
        return "progress_aware"
    if isinstance(timeout_policy, Mapping):
        requested = timeout_policy.get(EXECUTION_BUDGET_MODE_KEY)
    else:
        requested = getattr(timeout_policy, EXECUTION_BUDGET_MODE_KEY, None)
    return "flat" if str(requested or "").strip() == "flat" else "progress_aware"


def resolve_execution_budget(
    *,
    agent_kind: str = "managed",
    timeout_policy: Mapping[str, Any] | Any | None = None,
) -> ExecutionBudget:
    """Return the effective progress-aware execution budget for one agent run.

    Explicit ``timeout_seconds`` / ``max_timeout_seconds`` /
    ``progress_stall_seconds`` values in the request's timeout policy win;
    otherwise the kind-specific defaults apply. A degraded or partially populated
    policy falls back per-field rather than failing, so an in-flight run whose
    payload predates the progress-aware fields still resolves a valid budget.

    The ceiling is never below the base budget: an explicit ``timeout_seconds``
    larger than the default ceiling raises the ceiling with it, so asking for a
    bigger budget never silently shortens the run.

    ``execution_budget_mode`` selects the decision this budget encodes. A policy
    published by an AgentRun history that predates progress-awareness carries
    ``flat``, and the resolved budget then has the base window as its only
    deadline, so the supervisor cannot outlive the workflow enforcing it.
    """

    is_external = agent_kind == "external"
    base_seconds = _read_timeout_policy_value(timeout_policy, "timeout_seconds") or (
        DEFAULT_EXTERNAL_TIMEOUT_SECONDS
        if is_external
        else DEFAULT_MANAGED_TIMEOUT_SECONDS
    )
    # The absolute cap binds the base window too. Accepting a larger base while
    # capping the ceiling below it produces a self-contradictory budget that
    # terminates at the cap for "reaching the maximum" before the base window it
    # claims to honor has even elapsed.
    base_seconds = min(base_seconds, MAX_EXECUTION_BUDGET_SECONDS)
    if _read_execution_budget_mode(timeout_policy) == "flat":
        return ExecutionBudget(
            base_seconds=base_seconds,
            max_seconds=base_seconds,
            progress_stall_seconds=base_seconds,
            mode="flat",
        )
    max_seconds = _read_timeout_policy_value(
        timeout_policy, "max_timeout_seconds"
    ) or (base_seconds * DEFAULT_PROGRESS_EXTENSION_FACTOR)
    progress_stall_seconds = _read_timeout_policy_value(
        timeout_policy, "progress_stall_seconds"
    ) or DEFAULT_PROGRESS_STALL_SECONDS
    return ExecutionBudget(
        base_seconds=base_seconds,
        # The ceiling is never below the base (asking for a bigger budget must
        # not shorten the run) and never above the absolute cap.
        max_seconds=min(
            MAX_EXECUTION_BUDGET_SECONDS,
            max(max_seconds, base_seconds),
        ),
        # The stall window is never longer than the base budget, explicit or
        # defaulted: a run is not given more time to prove it is alive than it
        # was originally given to finish. Without this clamp an explicit stall
        # window larger than the base silently extends every quiet run past the
        # base deadline it asked for, because the run's own start counts as an
        # observation and idle progress is therefore never ``None``.
        progress_stall_seconds=min(progress_stall_seconds, base_seconds),
    )


def evaluate_execution_budget(
    *,
    budget: ExecutionBudget,
    elapsed_seconds: float,
    idle_progress_seconds: float | None,
) -> ExecutionBudgetVerdict:
    """Decide whether a run may continue under its progress-aware budget.

    ``idle_progress_seconds`` is how long ago the last *observable progress* was
    seen — file mutation in the workspace, runtime output, or process-tree CPU
    activity. ``None`` means no progress has ever been observed for this run, which
    is not evidence of health: such a run is terminated at the base budget exactly
    as before.

    The hard ceiling is checked first so a runtime that livelocks while still
    emitting progress signals cannot extend itself indefinitely.
    """

    if elapsed_seconds >= budget.max_seconds:
        return "expired_max_budget"
    if elapsed_seconds < budget.base_seconds:
        return "continue"
    if idle_progress_seconds is None:
        return "expired_no_progress"
    if idle_progress_seconds < budget.progress_stall_seconds:
        return "continue"
    return "expired_no_progress"

AgentRunState = Literal[
    "queued",
    "awaiting_slot",
    "launching",
    "running",
    "awaiting_callback",
    "awaiting_feedback",
    "awaiting_approval",
    "intervention_requested",
    "collecting_results",
    "completed",
    "failed",
    "canceled",
    "timed_out",
]
FailureClass = Literal[
    "configuration_error",
    "user_error",
    "integration_error",
    "execution_error",
    "system_error",
    "timed_out",
    "canceled",
]
RuntimeCommandRenderStatus = Literal["ok", "unsupported", "failed", "fallback"]
RuntimeCommandRenderMode = Literal[
    "plain_prompt",
    "prompt_prefix",
    "native_command",
    "materialized_command",
    "unsupported",
]
RuntimeContextPolicy = Literal[
    "fresh_agent_run",
    "reuse_session_new_epoch",
    "reuse_session_same_epoch",
    "external_provider_continuation",
]
ProviderProfileAuthState = Literal[
    "not_configured",
    "oauth_pending",
    "api_key_pending",
    "connected",
    "validation_failed",
    "disconnected",
]
ProviderProfileDisabledReason = Literal[
    "missing_credentials",
    "auth_invalid",
    "user_disabled",
    "policy_disabled",
    "disconnected",
]
ProviderProfileAuthMethod = Literal["oauth_volume", "secret_ref", "manual"]


class OmnigentExecutionPlanBinding(BaseModel):
    """Compact immutable identity for a persisted Omnigent execution plan."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    plan_ref: str = Field(alias="planRef")
    plan_digest: str = Field(alias="planDigest")
    plan_artifact_ref: str = Field(alias="planArtifactRef")
    task_input_snapshot_ref: str = Field(alias="taskInputSnapshotRef")
    task_input_snapshot_digest: str = Field(alias="taskInputSnapshotDigest")

    @model_validator(mode="after")
    def _validate_plan_identity(self) -> "OmnigentExecutionPlanBinding":
        prefix = "omnigent-execution-plan:sha256:"
        if not self.plan_ref.startswith(prefix):
            raise ValueError("planRef must be an Omnigent execution-plan ref")
        suffix = self.plan_ref.removeprefix(prefix)
        if not re.fullmatch(r"[0-9a-f]{64}", suffix):
            raise ValueError("planRef must contain a sha256 digest")
        expected = f"sha256:{suffix}"
        if self.plan_digest != expected:
            raise ValueError("planDigest must match planRef")
        for name, value in (
            ("planArtifactRef", self.plan_artifact_ref),
            ("taskInputSnapshotRef", self.task_input_snapshot_ref),
        ):
            normalized = require_non_blank(value, field_name=name)
            if normalized.startswith(("/", "./", "../", "~")):
                raise ValueError(f"{name} must be an opaque artifact reference")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.task_input_snapshot_digest):
            raise ValueError("taskInputSnapshotDigest must be a sha256 digest")
        return self


class CanonicalTurnLineage(BaseModel):
    """Controller-attested canonical turn lineage for one Step Execution.

    Source: MoonLadderStudios/MoonMind#3707 ([Omnigent control plane 7/11]).

    The launching controller is the only authority that can say which closed
    turn source an execution carries and which prior Step Execution it repairs.
    Realizers never name their own source, and ``workflows/run.py`` refuses any
    plan- or browser-authored value for this block, so its presence *is* the
    capability rather than a hint.

    ``baseStepExecutionId`` names the Step Execution whose durable authority
    bounds this turn. The turn boundary *loads* that authority from the base
    Step Execution's canonical session; the instruction may name the base but
    can never attest its authority.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    schema_version: Literal["canonical-turn-lineage/v1"] = Field(
        "canonical-turn-lineage/v1", alias="schemaVersion"
    )
    source: str = Field(..., min_length=1)
    base_step_execution_id: str | None = Field(None, alias="baseStepExecutionId")

    @field_validator("source", mode="after")
    @classmethod
    def _closed_vocabulary_only(cls, value: str) -> str:
        from moonmind.omnigent.control_plane.turn_sources import coerce_turn_source

        # Fails closed on any value outside the closed, versioned vocabulary.
        return coerce_turn_source(value).value

    @field_validator("base_step_execution_id", mode="after")
    @classmethod
    def _base_step_execution_id_is_concrete(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_non_blank(
            value, field_name="canonicalTurnLineage.baseStepExecutionId"
        )


class DispatchPoolContextReceipt(BaseModel):
    """Selected account and verified save returned by a shared pool attempt."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    execution_profile_ref: str = Field(
        alias="executionProfileRef", min_length=1, max_length=255
    )
    workspace_checkpoint_restore_ref: str | None = Field(
        None,
        alias="workspaceCheckpointRestoreRef",
        pattern=r"^artifact:(?://)?\S+$",
        max_length=1024,
    )


class RuntimeSessionContextReference(BaseModel):
    """Controller-carried reference to one completed shared native context."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    workflow_id: str = Field(alias="workflowId", min_length=1)
    run_id: str = Field(alias="runId", min_length=1)
    step_execution_id: str = Field(alias="stepExecutionId", min_length=1)
    runtime_binding_ref: str = Field(
        alias="runtimeBindingRef",
        pattern=r"^omnigent-runtime-binding:sha256:[0-9a-f]{64}$",
    )
    epoch: str = Field(min_length=1, max_length=512)


class AgentRuntimeStepExecutionLaunch(BaseModel):
    """Compact adapter-visible launch envelope for one Step Execution."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["v1"] = Field("v1", alias="schemaVersion")
    workflow_id: str = Field(..., alias="workflowId", min_length=1)
    run_id: str = Field(..., alias="runId", min_length=1)
    logical_step_id: str = Field(..., alias="logicalStepId", min_length=1)
    execution_ordinal: int = Field(..., alias="executionOrdinal", ge=1)
    step_execution_id: str = Field(..., alias="stepExecutionId", min_length=1)
    reason: str = Field("initial_execution", min_length=1)
    runtime_context_policy: RuntimeContextPolicy = Field(
        ..., alias="runtimeContextPolicy"
    )
    runtime_session_context: RuntimeSessionContextReference | None = Field(
        None, alias="runtimeSessionContext", exclude_if=lambda value: value is None
    )
    context_bundle_ref: str | None = Field(None, alias="contextBundleRef")
    context_bundle_digest: str | None = Field(None, alias="contextBundleDigest")
    retrieval_manifest_ref: str | None = Field(None, alias="retrievalManifestRef")
    memory_manifest_ref: str | None = Field(None, alias="memoryManifestRef")
    memory_context_ref: str | None = Field(None, alias="memoryContextRef")
    prepared_input_refs: list[str] = Field(
        default_factory=list, alias="preparedInputRefs"
    )
    resolved_skillset_ref: str | None = Field(None, alias="resolvedSkillsetRef")
    omnigent_execution_plan: OmnigentExecutionPlanBinding | None = Field(
        None, alias="omnigentExecutionPlan"
    )
    canonical_turn_lineage: CanonicalTurnLineage | None = Field(
        None, alias="canonicalTurnLineage"
    )
    runtime_selection: dict[str, Any] = Field(
        default_factory=dict, alias="runtimeSelection"
    )
    runtime_session_reset: dict[str, Any] | None = Field(
        None, alias="runtimeSessionReset"
    )
    external_provider_continuation: dict[str, Any] | None = Field(
        None, alias="externalProviderContinuation"
    )
    branch: dict[str, Any] | None = None
    branch_artifact_manifest: dict[str, Any] | None = Field(
        None, alias="branchArtifactManifest"
    )
    skill_source_policy: dict[str, Any] = Field(
        default_factory=dict, alias="skillSourcePolicy"
    )

    @field_validator(
        "workflow_id",
        "run_id",
        "logical_step_id",
        "step_execution_id",
        "reason",
        mode="after",
    )
    @classmethod
    def _normalize_required_text(cls, value: str) -> str:
        return require_non_blank(value, field_name="stepExecution")

    @field_validator("prepared_input_refs", mode="after")
    @classmethod
    def _validate_prepared_refs(cls, value: list[str]) -> list[str]:
        return [
            require_non_blank(item, field_name="stepExecution.preparedInputRefs[]")
            for item in value
        ]

    @field_validator(
        "runtime_selection",
        "runtime_session_reset",
        "external_provider_continuation",
        "branch",
        "branch_artifact_manifest",
        "skill_source_policy",
        mode="after",
    )
    @classmethod
    def _validate_compact_mappings(
        cls, value: dict[str, Any] | None, info: ValidationInfo
    ) -> dict[str, Any] | None:
        if value is None:
            return None
        field = cls.model_fields[info.field_name]
        field_name = f"stepExecution.{field.alias or info.field_name}"
        compact = validate_compact_temporal_mapping(value, field_name=field_name)
        if _contains_sensitive_key(compact):
            raise ValueError(f"{field_name} must not contain raw credential keys")
        return compact

    @model_validator(mode="after")
    def _validate_identity_and_refs(self) -> "AgentRuntimeStepExecutionLaunch":
        expected = (
            f"{self.workflow_id}:{self.run_id}:{self.logical_step_id}:"
            f"execution:{self.execution_ordinal}"
        )
        if self.step_execution_id != expected:
            raise ValueError("stepExecutionId must match Step Execution identity")
        if self.context_bundle_ref is not None:
            self.context_bundle_ref = require_non_blank(
                self.context_bundle_ref,
                field_name="stepExecution.contextBundleRef",
            )
        if self.context_bundle_digest is not None:
            self.context_bundle_digest = require_non_blank(
                self.context_bundle_digest,
                field_name="stepExecution.contextBundleDigest",
            )
        if self.resolved_skillset_ref is not None:
            self.resolved_skillset_ref = require_non_blank(
                self.resolved_skillset_ref,
                field_name="stepExecution.resolvedSkillsetRef",
            )
        return self


class RuntimeCommandInvocation(BaseModel):
    """Compact backend-normalized runtime command metadata for launch rendering."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    kind: str = Field(..., min_length=1)
    source: str = Field(..., min_length=1)
    source_path: str = Field(..., alias="sourcePath", min_length=1)
    command: str = ""
    raw_command: str = Field("", alias="rawCommand")
    args: str = ""
    instruction_body: str = Field("", alias="instructionBody")
    target_runtime: str | None = Field(None, alias="targetRuntime")
    target_step_id: str | None = Field(None, alias="targetStepId")
    detection_status: str = Field(..., alias="detectionStatus", min_length=1)
    hint_status: str = Field(..., alias="hintStatus", min_length=1)
    recognition_mode: str = Field(..., alias="recognitionMode", min_length=1)
    render_mode: RuntimeCommandRenderMode | None = Field(None, alias="renderMode")
    materialized_command: dict[str, Any] | None = Field(
        None, alias="materializedCommand"
    )
    requires_runtime_recognition: bool = Field(
        False, alias="requiresRuntimeRecognition"
    )
    hint_catalog_version: str | None = Field(None, alias="hintCatalogVersion")
    detection_phase: str | None = Field(None, alias="detectionPhase")

    @model_validator(mode="before")
    @classmethod
    def _strip_legacy_runtime_marker(cls, value: Any) -> Any:
        marker_terms = ("runtime", "capability", "version")
        removed_marker = (
            marker_terms[0]
            + marker_terms[1][:1].upper()
            + marker_terms[1][1:]
            + marker_terms[2][:1].upper()
            + marker_terms[2][1:]
        )
        if isinstance(value, dict) and removed_marker in value:
            value = dict(value)
            value.pop(removed_marker, None)
        return value

    @model_validator(mode="after")
    def _recognized_runtime_command_has_text(self) -> "RuntimeCommandInvocation":
        if (
            self.requires_runtime_recognition
            and not self.raw_command.strip()
            and not self.command.strip()
        ):
            raise ValueError(
                "runtime command recognition requires non-empty rawCommand or command"
            )
        return self


class RuntimeCommandRenderResult(BaseModel):
    """Result of adapter-owned runtime command rendering before launch."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    status: RuntimeCommandRenderStatus
    render_mode: RuntimeCommandRenderMode | None = Field(None, alias="renderMode")
    rendered_instruction: str | None = Field(None, alias="renderedInstruction")
    native_command_payload: dict[str, Any] | None = Field(
        None, alias="nativeCommandPayload"
    )
    materialized_targets: list[dict[str, Any]] = Field(
        default_factory=list, alias="materializedTargets"
    )
    failure_reason: str | None = Field(None, alias="failureReason")
    fallback_event: dict[str, Any] | None = Field(None, alias="fallbackEvent")
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    invocation: RuntimeCommandInvocation | None = None
class UnsupportedStatusError(ValueError):
    """Raised when an unknown or unsupported provider status is encountered."""
    pass


def raise_unsupported_status(raw_status: str, context: str = "") -> NoReturn:
    """Consistently format and raise an UnsupportedStatusError."""
    msg = f"Unsupported status: {raw_status!r}"
    if context:
        msg += f" (context: {context})"
    raise UnsupportedStatusError(msg)

TERMINAL_AGENT_RUN_STATES: frozenset[AgentRunState] = frozenset(
    {"completed", "failed", "canceled", "timed_out"}
)
_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "password",
    "token",
    "secret",
    "credential",
    "api_key",
    "apikey",
    "private_key",
)
_ALLOWED_SECRET_PASSTHROUGH_ENV_KEYS: frozenset[str] = frozenset(
    {"GITHUB_TOKEN"}
)
# Non-secret metadata keys allowed in envOverrides (values are refs / env names, not raw secrets).
_ALLOWED_MANAGED_LAUNCH_METADATA_KEYS: frozenset[str] = frozenset(
    {"MANAGED_API_KEY_REF", "MANAGED_API_KEY_TARGET_ENV", "MOONMIND_PROXY_TOKEN"}
)
_LEGACY_METADATA_MAP: tuple[tuple[str, str], ...] = (
    ("tracking_ref", "trackingRef"),
    ("trackingRef", "trackingRef"),
    ("provider_status", "providerStatus"),
    ("providerStatus", "providerStatus"),
    ("normalized_status", "normalizedStatus"),
    ("normalizedStatus", "normalizedStatus"),
    ("external_url", "externalUrl"),
    ("externalUrl", "externalUrl"),
    ("url", "externalUrl"),
)
_MAX_SUMMARY_CHARS = 4096
_DURABLE_RETRIEVAL_METADATA_KEYS: tuple[str, ...] = (
    "retrievedContextArtifactPath",
    "latestContextPackRef",
    "retrievedContextTransport",
    "retrievedContextItemCount",
    "retrievalDurabilityAuthority",
    "retrievalMode",
    "retrievalDegradedReason",
    "retrievalDisabledReason",
    "retrievalInitiationMode",
    "retrievalContextTruncated",
    "retrievedContextDigest",
    "retrievalQueryDigest",
    "retrievalQueryPreview",
    "retrievedContextSources",
    "retrievalCollections",
    "retrievalScope",
    "retrievalBudgets",
    "retrievalUsage",
    "retrievalOverlay",
    "retrievalEmbeddingConfigRef",
    "retrievalDurationMs",
    "retrievalFailureClass",
    "sessionContinuityCacheStatus",
)
_BOOLEAN_DURABLE_RETRIEVAL_METADATA_KEYS: frozenset[str] = frozenset({
    "retrievalContextTruncated",
})
_OBSERVABILITY_PROVIDER_NATIVE_KEYS: frozenset[str] = frozenset(
    {
        "body",
        "messages",
        "provider_body",
        "providerBody",
        "provider_payload",
        "providerPayload",
        "raw_body",
        "rawBody",
        "raw_env",
        "rawEnv",
        "raw_log",
        "rawLog",
        "request",
        "response",
        "terminal_scrollback",
        "terminalScrollback",
        "thread_db",
        "threadDb",
        "thread_database",
        "threadDatabase",
        "transcript",
    }
)
_OBSERVABILITY_REDACTED_SENTINELS: frozenset[str] = frozenset(
    {
        "[REDACTED]",
        "[REDACTED_AUTHORIZATION]",
        "[REDACTED_AUTH_PATH]",
        "[REDACTED_PRIVATE_KEY]",
        "[REDACTED_PATH]",
        "[REDACTED_URL]",
    }
)


def extract_durable_retrieval_metadata(
    parameters: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(parameters, Mapping):
        return {}
    metadata = parameters.get("metadata")
    if not isinstance(metadata, Mapping):
        return {}
    moonmind = metadata.get("moonmind")
    if not isinstance(moonmind, Mapping):
        return {}

    compact: dict[str, Any] = {}
    for key in _DURABLE_RETRIEVAL_METADATA_KEYS:
        value = moonmind.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            normalized = value.strip()
            if normalized:
                compact[key] = normalized
            continue
        if isinstance(value, bool):
            if key in _BOOLEAN_DURABLE_RETRIEVAL_METADATA_KEYS:
                compact[key] = value
            continue
        if isinstance(value, int):
            compact[key] = value
            continue
        if isinstance(value, float) and key == "retrievalDurationMs":
            compact[key] = max(0.0, value)
            continue
        if isinstance(value, list) and key in {"retrievedContextSources", "retrievalCollections"}:
            compact[key] = [str(item)[:256] for item in value[:20]]
            continue
        if isinstance(value, Mapping) and key in {
            "retrievalScope",
            "retrievalBudgets",
            "retrievalUsage",
            "retrievalOverlay",
        }:
            compact[key] = {
                str(nested_key)[:40]: nested_value
                for nested_key, nested_value in list(value.items())[:12]
                if isinstance(nested_value, (str, int, float, bool)) or nested_value is None
            }
    return compact

def validate_codex_oauth_profile_refs(
    *,
    runtime_id: str | None,
    credential_source: str | None,
    runtime_materialization_mode: str | None,
    volume_ref: str | None,
    volume_mount_path: str | None,
    max_parallel_runs: int | None = None,
    volume_ref_field_name: str = "volumeRef",
    volume_mount_path_field_name: str = "volumeMountPath",
) -> None:
    from moonmind.provider_profiles.oauth_policy import (
        is_claude_oauth_profile,
        is_codex_oauth_profile,
        validate_claude_oauth_capacity,
        validate_codex_oauth_capacity,
    )

    identity = dict(
        runtime_id=runtime_id,
        credential_source=credential_source,
        materialization_mode=runtime_materialization_mode,
    )
    is_codex = is_codex_oauth_profile(**identity)
    is_claude = is_claude_oauth_profile(**identity)
    if not (is_codex or is_claude):
        return

    missing: list[str] = []
    if not str(volume_ref or "").strip():
        missing.append(f"{volume_ref_field_name} is required")
    if not str(volume_mount_path or "").strip():
        missing.append(f"{volume_mount_path_field_name} is required")
    if missing:
        raise ValueError("; ".join(missing))
    expected_mount_path = "/home/app/.codex" if is_codex else "/home/app/.claude"
    if str(volume_mount_path or "").strip() != expected_mount_path:
        raise ValueError(
            f"{volume_mount_path_field_name} must be {expected_mount_path}"
        )
    if max_parallel_runs is not None:
        validator = (
            validate_codex_oauth_capacity
            if is_codex
            else validate_claude_oauth_capacity
        )
        validator(**identity, max_parallel_runs=max_parallel_runs)

def is_terminal_agent_run_state(status: AgentRunState) -> bool:
    """Return whether one canonical run status is terminal."""

    return status in TERMINAL_AGENT_RUN_STATES

def _contains_sensitive_key(
    value: Any,
    *,
    allowed_sensitive_keys: frozenset[str] | None = None,
) -> bool:
    normalized_allowlist = (
        frozenset(item.upper() for item in allowed_sensitive_keys)
        if allowed_sensitive_keys
        else frozenset()
    )
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = str(key).strip().lower()
            if any(fragment in normalized for fragment in _SENSITIVE_KEY_FRAGMENTS):
                if (
                    not normalized.endswith("_ref")
                    and str(key).strip().upper() not in normalized_allowlist
                ):
                    # Allow synthetic proxy tokens to inhabit sensitive keys for provider routing
                    if isinstance(nested, str) and nested.startswith("mm-proxy-token:"):
                        continue
                    return True
            if _contains_sensitive_key(
                nested,
                allowed_sensitive_keys=allowed_sensitive_keys,
            ):
                return True
        return False
    if isinstance(value, list):
        return any(
            _contains_sensitive_key(
                item, allowed_sensitive_keys=allowed_sensitive_keys
            )
            for item in value
        )
    return False


def _contains_unredacted_observability_credential_metadata(value: Any) -> bool:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = str(key).strip().lower()
            if any(fragment in normalized for fragment in _SENSITIVE_KEY_FRAGMENTS):
                if normalized.endswith("_ref") or normalized.endswith("ref"):
                    continue
                if isinstance(nested, str) and (
                    nested in _OBSERVABILITY_REDACTED_SENTINELS
                    or nested.startswith("artifact://")
                    or nested.startswith("art:")
                    or nested.startswith("ref:")
                ):
                    continue
                return True
            if _contains_unredacted_observability_credential_metadata(nested):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(
            _contains_unredacted_observability_credential_metadata(item)
            for item in value
        )
    return False

def _contains_provider_native_observability_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key).strip() in _OBSERVABILITY_PROVIDER_NATIVE_KEYS:
                return True
            if _contains_provider_native_observability_key(nested):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_provider_native_observability_key(item) for item in value)
    return False


ADMITTED_PROVIDER_CAPACITY_SCHEMA_V1 = "admitted-provider-capacity/v1"
ADMITTED_PROVIDER_CAPACITY_SCHEMA_V2 = "admitted-provider-capacity/v2"


class AdmittedProviderProfileCapacity(BaseModel):
    """One Provider Profile slot the launching workflow already holds.

    MoonLadderStudios/MoonMind#3880: the execution Activity must be able to
    *inspect* this exact grant rather than acquire one. That requires the
    profile, its capacity ledger (runtime family and scope) and the credential
    generation the workflow admitted against, so a rotation that happened while
    the run queued is detected before any secret is resolved.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    provider_profile_ref: str = Field(
        ..., alias="providerProfileRef", min_length=1, max_length=128
    )
    provider_runtime_id: str = Field(
        ..., alias="providerRuntimeId", min_length=1, max_length=64
    )
    capacity_scope_ref: str | None = Field(
        None, alias="capacityScopeRef", max_length=255
    )
    #: The Provider Profile credential generation observed at admission.
    #: ``None`` only for retained ``v1`` histories, which never recorded it.
    credential_generation: int | None = Field(
        None, alias="credentialGeneration", ge=0
    )


class AdmittedProviderCapacity(BaseModel):
    """Provider Profile capacity the launching workflow already admitted.

    MoonLadderStudios/MoonMind#3878 invariant 6: the AgentRun workflow queues
    for provider capacity as durable workflow state and becomes the lease
    owner. MoonLadderStudios/MoonMind#3880 completes that handoff: the ticket
    binds the exact committed plan, the child run, step and request identity,
    and every selected profile with its scope and credential generation, so the
    Activity can positively establish the admitted identity by inspection
    alone. It can therefore never grant new capacity, never wait for a
    replacement, and never release a lease it does not own (invariant 10).

    Every bound identity is one the ProviderProfileManager persists on the
    durable lease row, so the fence survives a manager restart rather than
    turning a live, correctly admitted run into an unusable ticket.

    Omitting the field is the pre-#3878 shape: the Activity acquires and
    releases its own Activity-owned lease exactly as before.

    ``v1`` payloads are activity inputs already recorded in workflow history by
    the #3878 shape. Temporal redelivers the original input on retry, so they
    are normalized here into the one canonical structure instead of being
    rejected. They carry no plan, fence, or generation authority, so the
    consuming coordinator can only check the identities they actually recorded.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    schema_version: Literal[
        ADMITTED_PROVIDER_CAPACITY_SCHEMA_V1,
        ADMITTED_PROVIDER_CAPACITY_SCHEMA_V2,
    ] = Field(ADMITTED_PROVIDER_CAPACITY_SCHEMA_V2, alias="schemaVersion")
    #: The manager-visible owner of every lease below. One owner across grant,
    #: scheduling, consumption and cleanup (#3880 remaining implementation 3).
    lease_owner_id: str = Field(
        ..., alias="leaseOwnerId", min_length=1, max_length=255
    )
    profiles: tuple[AdmittedProviderProfileCapacity, ...] = Field(
        ..., alias="profiles", min_length=1, max_length=16
    )
    #: The exact committed execution plan this capacity was admitted for.
    execution_plan_ref: str | None = Field(
        None, alias="executionPlanRef", max_length=255
    )
    agent_run_workflow_id: str | None = Field(
        None, alias="agentRunWorkflowId", max_length=255
    )
    agent_run_run_id: str | None = Field(
        None, alias="agentRunRunId", max_length=255
    )
    step_execution_id: str | None = Field(
        None, alias="stepExecutionId", max_length=255
    )
    #: Immutable request identity the manager recorded with the grant. Together
    #: with the owner and plan refs this is the durable lease fence: it survives
    #: a manager restart because it is persisted on the lease row.
    #: Preserve composed request keys; the workflow bounds the complete
    #: serialized handoff before taking capacity, rather than truncating keys.
    idempotency_key: str | None = Field(
        None, alias="idempotencyKey"
    )
    #: Monotonic per-run admission counter. A deliberate re-admission bumps it,
    #: so operators and diagnostics can order attempts at one authority.
    admission_epoch: int = Field(0, alias="admissionEpoch", ge=0)

    @model_validator(mode="before")
    @classmethod
    def _normalize_recorded_shapes(cls, value: Any) -> Any:
        """Lift a retained ``v1`` flat ticket into the canonical structure."""

        if not isinstance(value, Mapping):
            return value
        if "profiles" in value or "profile_list" in value:
            return value
        profile_ref = value.get("providerProfileRef", value.get(
            "provider_profile_ref"
        ))
        runtime_id = value.get("providerRuntimeId", value.get(
            "provider_runtime_id"
        ))
        if profile_ref is None and runtime_id is None:
            return value
        normalized = {
            key: item
            for key, item in value.items()
            if key
            not in {
                "providerProfileRef",
                "provider_profile_ref",
                "providerRuntimeId",
                "provider_runtime_id",
                "capacityScopeRef",
                "capacity_scope_ref",
            }
        }
        normalized["schemaVersion"] = ADMITTED_PROVIDER_CAPACITY_SCHEMA_V1
        normalized["profiles"] = [
            {
                "providerProfileRef": profile_ref,
                "providerRuntimeId": runtime_id,
                "capacityScopeRef": value.get(
                    "capacityScopeRef", value.get("capacity_scope_ref")
                ),
            }
        ]
        return normalized

    @model_validator(mode="after")
    def _validate_capacity_authority(self) -> "AdmittedProviderCapacity":
        refs = [item.provider_profile_ref for item in self.profiles]
        if len(set(refs)) != len(refs):
            raise ValueError(
                "admitted provider capacity lists a Provider Profile twice"
            )
        if refs != sorted(refs):
            raise ValueError(
                "admitted provider capacity must be in deterministic "
                "Provider Profile order"
            )
        if self.schema_version == ADMITTED_PROVIDER_CAPACITY_SCHEMA_V2:
            if not str(self.execution_plan_ref or "").strip():
                raise ValueError(
                    "admitted provider capacity must bind its execution plan"
                )
            if not str(self.step_execution_id or "").strip():
                raise ValueError(
                    "admitted provider capacity must bind its step execution"
                )
            if not str(self.idempotency_key or "").strip():
                raise ValueError(
                    "admitted provider capacity must bind its request identity"
                )
        return self

    @property
    def profile_refs(self) -> tuple[str, ...]:
        return tuple(item.provider_profile_ref for item in self.profiles)

    def profile(self, provider_profile_ref: str) -> (
        AdmittedProviderProfileCapacity | None
    ):
        for item in self.profiles:
            if item.provider_profile_ref == provider_profile_ref:
                return item
        return None

class ProfileSelector(BaseModel):
    """Dynamic routing criteria for ProviderProfileManager."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    provider_id: str | None = Field(None, alias="providerId")
    tags_any: list[str] = Field(default_factory=list, alias="tagsAny")
    tags_all: list[str] = Field(default_factory=list, alias="tagsAll")
    runtime_materialization_mode: str | None = Field(
        None, alias="runtimeMaterializationMode"
    )

class AgentTerminalContract(BaseModel):
    """Compiled, execution-bound terminal evidence handed to a runtime."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    contract_id: str = Field(..., alias="contractId", min_length=1)
    owner: Literal["agent"] = "agent"
    evidence_kind: Literal["workspace_json"] = Field(
        "workspace_json", alias="evidenceKind"
    )
    relative_path: str = Field(..., alias="relativePath", min_length=1)
    expected_schema_version: str = Field(
        ..., alias="expectedSchemaVersion", min_length=1
    )
    execution_ref: str = Field(..., alias="executionRef", min_length=1)

    @field_validator("relative_path")
    @classmethod
    def _confine_workspace_path(cls, value: str) -> str:
        normalized = value.strip().replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/"):
            raise ValueError("terminal evidence path must be relative and traversal-free")
        return normalized

class AgentTerminalContinuationAuthority(BaseModel):
    """Internal proof that a durable Temporal parent owns continuation."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: Literal["terminal-continuation-authority/v1"] = Field(
        "terminal-continuation-authority/v1", alias="schemaVersion"
    )
    gate_type: Literal["merge_automation"] = Field(alias="gateType")
    owner_workflow_id: str = Field(alias="ownerWorkflowId", min_length=1)
    owner_run_id: str = Field(alias="ownerRunId", min_length=1)
    owner_workflow_type: Literal["MoonMind.MergeAutomation"] = Field(
        "MoonMind.MergeAutomation", alias="ownerWorkflowType"
    )
    allowed_actions: list[Literal["reenter_gate", "request_review"]] = Field(
        alias="allowedActions"
    )
    source: Literal["validated_temporal_parent"]

    def allows(
        self,
        *,
        gate_type: str,
        action: str,
        owner_workflow_id: str | None = None,
        owner_run_id: str | None = None,
        owner_workflow_type: str = "MoonMind.MergeAutomation",
    ) -> bool:
        return (
            self.gate_type == gate_type
            and action in self.allowed_actions
            and self.owner_workflow_type == owner_workflow_type
            and (owner_workflow_id is None or self.owner_workflow_id == owner_workflow_id)
            and (owner_run_id is None or self.owner_run_id == owner_run_id)
        )


class AgentExecutionRequest(BaseModel):
    """Canonical request payload for true agent runtime execution."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    agent_kind: AgentKind = Field(..., alias="agentKind")
    agent_id: str = Field(..., alias="agentId", min_length=1)
    execution_profile_ref: str | None = Field(None, alias="executionProfileRef", min_length=1)
    omnigent_execution_plan: OmnigentExecutionPlanBinding | None = Field(
        None, alias="omnigentExecutionPlan"
    )
    # Only Run's patched controller handoff sets this envelope capability.
    # Omit the default to preserve serialized requests from retained histories.
    canonical_repository_workspace_handoff: bool = Field(
        False,
        alias="canonicalRepositoryWorkspaceHandoff",
        exclude_if=lambda value: not value,
    )
    # Separate from the branch-only handoff so retained native pin histories
    # keep their recorded owner until the Run controller records this patch.
    pinned_repository_workspace_handoff: bool = Field(
        False,
        alias="pinnedRepositoryWorkspaceHandoff",
        exclude_if=lambda value: not value,
    )
    correlation_id: str = Field(..., alias="correlationId", min_length=1)
    idempotency_key: str = Field(..., alias="idempotencyKey", min_length=1)
    instruction_ref: str | None = Field(None, alias="instructionRef")
    runtime_command: RuntimeCommandInvocation | None = Field(
        None, alias="runtimeCommand"
    )
    step_execution: AgentRuntimeStepExecutionLaunch | None = Field(
        None, alias="stepExecution"
    )
    resolved_skillset_ref: str | None = Field(None, alias="resolvedSkillsetRef")
    remediation_workspace: dict[str, Any] | None = Field(
        None, alias="remediationWorkspace"
    )
    checkpoint_recovery: dict[str, Any] | None = Field(
        None, alias="checkpointRecovery"
    )
    terminal_contract: AgentTerminalContract | None = Field(
        None, alias="terminalContract"
    )
    terminal_continuation_authority: AgentTerminalContinuationAuthority | None = Field(
        None, alias="terminalContinuationAuthority"
    )
    managed_session: CodexManagedSessionBinding | None = Field(
        None, alias="managedSession"
    )
    input_refs: list[str] = Field(default_factory=list, alias="inputRefs")
    expected_output_schema: dict[str, Any] = Field(
        default_factory=dict, alias="expectedOutputSchema"
    )
    workspace_spec: dict[str, Any] = Field(default_factory=dict, alias="workspaceSpec")
    skill: dict[str, Any] = Field(default_factory=dict, alias="skill")
    parameters: dict[str, Any] = Field(default_factory=dict, alias="parameters")
    timeout_policy: dict[str, Any] = Field(default_factory=dict, alias="timeoutPolicy")
    execution_budget: ExecutionBudgetContext | None = Field(
        None,
        alias="executionBudget",
        exclude_if=lambda value: value is None,
    )
    retry_policy: dict[str, Any] = Field(default_factory=dict, alias="retryPolicy")
    approval_policy: dict[str, Any] = Field(
        default_factory=dict, alias="approvalPolicy"
    )
    callback_policy: dict[str, Any] = Field(
        default_factory=dict, alias="callbackPolicy"
    )
    callback_url: str | None = Field(None, alias="callbackUrl")
    callback_correlation_key: str | None = Field(
        None, alias="callbackCorrelationKey"
    )
    profile_selector: ProfileSelector = Field(
        default_factory=ProfileSelector, alias="profileSelector"
    )
    admitted_provider_capacity: AdmittedProviderCapacity | None = Field(
        None, alias="admittedProviderCapacity"
    )

    @model_validator(mode="after")
    def _validate_contract(self) -> "AgentExecutionRequest":
        self.agent_id = require_non_blank(self.agent_id, field_name="agentId")
        if self.execution_profile_ref is not None:
            if self.execution_profile_ref.strip().lower() == AUTO_RUNTIME_SENTINEL:
                self.execution_profile_ref = None
            else:
                self.execution_profile_ref = require_non_blank(
                    self.execution_profile_ref, field_name="executionProfileRef"
                )
        if self.omnigent_execution_plan is not None and not (
            self.agent_kind == "external" and self.agent_id.strip().lower() == "omnigent"
        ):
            raise ValueError(
                "omnigentExecutionPlan is supported only for external/omnigent requests"
            )
        if (
            self.step_execution is not None
            and self.step_execution.omnigent_execution_plan is not None
            and self.step_execution.omnigent_execution_plan
            != self.omnigent_execution_plan
        ):
            raise ValueError(
                "stepExecution.omnigentExecutionPlan must match request authority"
            )
        self.correlation_id = require_non_blank(
            self.correlation_id, field_name="correlationId"
        )
        self.idempotency_key = require_non_blank(
            self.idempotency_key, field_name="idempotencyKey"
        )
        instruction_ref = self.instruction_ref
        if instruction_ref is not None:
            self.instruction_ref = require_non_blank(
                instruction_ref, field_name="instructionRef"
            )
        resolved_skillset_ref = self.resolved_skillset_ref
        if resolved_skillset_ref is not None:
            self.resolved_skillset_ref = require_non_blank(
                resolved_skillset_ref, field_name="resolvedSkillsetRef"
            )
        if self.callback_url is not None:
            self.callback_url = require_non_blank(
                self.callback_url, field_name="callbackUrl"
            )
        if self.callback_correlation_key is not None:
            self.callback_correlation_key = require_non_blank(
                self.callback_correlation_key, field_name="callbackCorrelationKey"
            )
        if self.managed_session is not None:
            canonical_runtime_id = canonical_managed_session_runtime_id(self.agent_id)
            if self.agent_kind != "managed" or canonical_runtime_id is None:
                raise ValueError(
                    "managedSession is only supported for managed-session runtimes"
                )
            if self.managed_session.runtime_id != canonical_runtime_id:
                raise ValueError(
                    "managedSession.runtimeId must match the managed-session runtime"
                )
        if self.remediation_workspace is not None:
            from moonmind.omnigent.remediation_workspace import (
                RemediationWorkspaceBinding,
            )

            binding = RemediationWorkspaceBinding.model_validate(
                self.remediation_workspace
            )
            self.remediation_workspace = binding.model_dump(
                by_alias=True, mode="json", exclude_none=True
            )
        if self.checkpoint_recovery is not None:
            self.checkpoint_recovery = validate_compact_temporal_mapping(
                self.checkpoint_recovery,
                field_name="checkpointRecovery",
            )
        self.input_refs = [
            require_non_blank(item, field_name="inputRefs[]")
            for item in self.input_refs
        ]

        parameters_for_secret_scan = dict(self.parameters)
        from moonmind.workflows.executions.execution_contract import (
            WorkflowContractError,
            reject_retired_vector_fields,
        )

        try:
            reject_retired_vector_fields(
                parameters_for_secret_scan, field_path="parameters"
            )
        except WorkflowContractError as exc:
            raise ValueError(str(exc)) from exc
        follow_up_retrieval = parameters_for_secret_scan.get("followUpRetrieval")
        if isinstance(follow_up_retrieval, dict):
            follow_up_for_secret_scan = dict(follow_up_retrieval)
            max_context_tokens = follow_up_for_secret_scan.pop(
                "maxContextTokens", None
            )
            if max_context_tokens is not None and (
                not isinstance(max_context_tokens, int)
                or isinstance(max_context_tokens, bool)
                or max_context_tokens <= 0
            ):
                raise ValueError(
                    "parameters.followUpRetrieval.maxContextTokens must be a positive integer"
                )
            parameters_for_secret_scan["followUpRetrieval"] = (
                follow_up_for_secret_scan
            )
        if _contains_sensitive_key(parameters_for_secret_scan):
            raise ValueError("parameters must not contain raw credential keys")
        if _contains_sensitive_key(self.workspace_spec):
            raise ValueError("workspaceSpec must not contain raw credential keys")
        return self

class AgentRunHandle(BaseModel):
    """Run-handle payload returned by adapter start operations."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(..., alias="runId", min_length=1)
    agent_kind: AgentKind = Field(..., alias="agentKind")
    agent_id: str = Field(..., alias="agentId", min_length=1)
    status: AgentRunState = Field(..., alias="status")
    started_at: datetime = Field(..., alias="startedAt")
    poll_hint_seconds: int | None = Field(None, alias="pollHintSeconds", ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")
    # Code revision of the worker process that started the run
    # (MoonLadderStudios/MoonMind#4224): post-incident analysis can tell which
    # revision executed a step. Optional so retained histories still validate.
    worker_code_revision: str | None = Field(
        None, alias="workerCodeRevision", max_length=128
    )

    @field_validator("metadata", mode="after")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_compact_temporal_mapping(value, field_name="metadata")

    @model_validator(mode="after")
    def _normalize(self) -> "AgentRunHandle":
        self.run_id = require_non_blank(self.run_id, field_name="runId")
        self.agent_id = require_non_blank(self.agent_id, field_name="agentId")
        if self.started_at.tzinfo is None:
            self.started_at = self.started_at.replace(tzinfo=UTC)
        return self

class AgentRunStatus(BaseModel):
    """Current lifecycle status for one active or completed run."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(..., alias="runId", min_length=1)
    agent_kind: AgentKind = Field(..., alias="agentKind")
    agent_id: str = Field(..., alias="agentId", min_length=1)
    status: AgentRunState = Field(..., alias="status")
    observed_at: datetime = Field(
        default_factory=lambda: datetime.now(tz=UTC), alias="observedAt"
    )
    poll_hint_seconds: int | None = Field(None, alias="pollHintSeconds", ge=1)
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")
    # Code revision of the worker process that reported the status
    # (MoonLadderStudios/MoonMind#4224). Optional for retained histories.
    worker_code_revision: str | None = Field(
        None, alias="workerCodeRevision", max_length=128
    )

    @field_validator("metadata", mode="after")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_compact_temporal_mapping(value, field_name="metadata")

    @property
    def terminal(self) -> bool:
        return is_terminal_agent_run_state(self.status)

    @model_validator(mode="after")
    def _normalize(self) -> "AgentRunStatus":
        self.run_id = require_non_blank(self.run_id, field_name="runId")
        self.agent_id = require_non_blank(self.agent_id, field_name="agentId")
        if self.observed_at.tzinfo is None:
            self.observed_at = self.observed_at.replace(tzinfo=UTC)
        return self


class AgentAdmissionRecovery(BaseModel):
    """Cleanup-owner evidence allowing the same execution to be re-admitted.

    Carried in result metadata so retained result decoders remain compatible.
    This authorizes another admission, never objective task completion.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    schema_version: Literal["agent-admission-recovery/v1"] = Field(
        "agent-admission-recovery/v1", alias="schemaVersion"
    )
    execution_plan_ref: str = Field(
        alias="executionPlanRef", min_length=1, max_length=255
    )
    admission_epoch: int = Field(alias="admissionEpoch", ge=1, strict=True)
    runtime_binding_ref: str = Field(
        alias="runtimeBindingRef", min_length=1, max_length=255
    )
    cleanup_attestation_ref: str = Field(
        alias="cleanupAttestationRef", min_length=1, max_length=1024
    )

    @field_validator(
        "execution_plan_ref", "runtime_binding_ref", "cleanup_attestation_ref"
    )
    @classmethod
    def _non_blank_reference(cls, value: str) -> str:
        return require_non_blank(value, field_name="admissionRecovery reference")


class AgentResultError(BaseModel):
    """A secondary observation/reporting error; never replaces the primary cause."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    code: str = Field(min_length=1, max_length=128)
    diagnostics_ref: str | None = Field(None, alias="diagnosticsRef")


class AgentRunResult(BaseModel):
    """Canonical result envelope for completed agent execution."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    output_refs: list[str] = Field(default_factory=list, alias="outputRefs")
    summary: str | None = Field(None, alias="summary")
    metrics: dict[str, Any] = Field(default_factory=dict, alias="metrics")
    diagnostics_ref: str | None = Field(None, alias="diagnosticsRef")
    failure_class: FailureClass | None = Field(None, alias="failureClass")
    provider_error_code: str | None = Field(None, alias="providerErrorCode")
    retry_recommendation: str | None = Field(None, alias="retryRecommendation")
    metadata: dict[str, Any] = Field(default_factory=dict, alias="metadata")
    execution_state: Literal[
        "completed", "failed", "canceled", "timed_out", "delivery_unknown", "unknown"
    ] = Field("unknown", alias="executionState")
    objective_outcome: Literal[
        "succeeded", "failed", "cancelled", "idle", "verification_blocked", "unknown"
    ] = Field("unknown", alias="objectiveOutcome")
    publication_state: Literal["published", "not_published", "unknown"] = Field(
        "unknown", alias="publicationState"
    )
    output_availability: Literal["available", "unavailable", "unknown"] = Field(
        "unknown", alias="outputAvailability"
    )
    observation: Literal["confirmed", "unavailable", "unknown"] = "unknown"
    failure_id: str | None = Field(None, alias="failureId", max_length=255)
    failure_cause: str | None = Field(None, alias="failureCause", max_length=128)
    retry_action: str | None = Field(None, alias="retryAction", max_length=128)
    retry_disposition: Literal["retry", "no_retry", "wait", "unknown"] = Field(
        "unknown", alias="retryDisposition"
    )
    provider_failure: dict[str, Any] | None = Field(None, alias="providerFailure")
    secondary_errors: list[AgentResultError] = Field(
        default_factory=list, alias="secondaryErrors", max_length=16
    )
    diagnostic_refs: list[str] = Field(
        default_factory=list, alias="diagnosticRefs", max_length=32
    )

    @model_validator(mode="before")
    @classmethod
    def _decode_legacy_result(cls, value: Any) -> Any:
        """Decode retained snake/camel and metadata contracts at one boundary.

        No display text participates. An old successful *execution* alone says
        nothing about objective completion, publication, or missing outputs.
        """
        if not isinstance(value, Mapping):
            return value
        from moonmind.workflows.provider_failures import (
            build_provider_failure_event,
            provider_failure_event_from_metadata,
            provider_failure_event_requires_cooldown,
        )

        data = dict(value)
        metadata = data.get("metadata") or {}
        if not isinstance(metadata, Mapping):
            return value  # Let normal validation reject the malformed payload.
        for name, field in cls.model_fields.items():
            alias = field.alias or name
            if name in data and alias not in data:
                data[alias] = data.pop(name)
        for name, alias in (
            ("failure_class", "failureClass"),
            ("provider_error_code", "providerErrorCode"),
            ("retry_recommendation", "retryRecommendation"),
        ):
            if data.get(alias) is None:
                data[alias] = metadata.get(alias, metadata.get(name))
        failure = data.get("failureClass")
        raw_event = data.get("providerFailure") or metadata.get(
            "providerFailure", metadata.get("provider_failure")
        )
        event = provider_failure_event_from_metadata(raw_event) or (
            build_provider_failure_event(
                provider_error_code=data.get("providerErrorCode"),
                retry_recommendation=data.get("retryRecommendation"),
            )
        )
        if event is not None and event.observation != "confirmed":
            data.setdefault("observation", event.observation)
        terminal = metadata.get("terminalState", metadata.get("normalizedStatus"))
        if "executionState" not in data:
            data["executionState"] = (
                terminal
                if terminal
                in {"completed", "failed", "canceled", "timed_out", "delivery_unknown"}
                else (
                    "unknown"
                    if data.get("observation") in {"unavailable", "unknown"}
                    else "failed" if failure else "completed"
                )
            )
        if "observation" not in data:
            data["observation"] = (
                "unavailable"
                if data["executionState"] in {"unknown", "delivery_unknown"}
                else "confirmed"
            )
        if data.get("outputRefs") and "outputAvailability" not in data:
            data["outputAvailability"] = "available"
        if event:
            data["providerFailure"] = event.to_metadata()
            if data.get("providerErrorCode") is None:
                data["providerErrorCode"] = event.provider_error_code
            if data.get("retryRecommendation") is None:
                data["retryRecommendation"] = event.retry_recommendation
        data["diagnosticRefs"] = list(
            dict.fromkeys(
                [
                    *(data.get("diagnosticRefs") or []),
                    *([data["diagnosticsRef"]] if data.get("diagnosticsRef") else []),
                    *([event.raw_error_ref] if event and event.raw_error_ref else []),
                ]
            )
        )
        data.setdefault(
            "failureId",
            (event.failure_id if event else None)
            or data.get("providerErrorCode")
            or failure,
        )
        turn = metadata.get("turnMetadata") or {}
        if isinstance(turn, Mapping):
            data.setdefault(
                "failureCause", turn.get("failureCause", turn.get("failure_cause"))
            )
            data.setdefault(
                "retryAction",
                turn.get(
                    "retryRecommendedAction", turn.get("retry_recommended_action")
                ),
            )
        if "retryDisposition" not in data:
            recommendation = data.get("retryRecommendation")
            explicit_event_disposition = isinstance(raw_event, Mapping) and (
                "retryDisposition" in raw_event or "retry_disposition" in raw_event
            )
            if event is not None and event.observation != "confirmed":
                disposition = "unknown"
            elif event is not None and explicit_event_disposition:
                disposition = event.retry_disposition
            elif (
                failure in {"user_error", "permanent", "canceled"}
                or isinstance(turn, Mapping)
                and turn.get("failureClass", turn.get("failure_class")) == "permanent"
                or data.get("providerErrorCode") in {"401", "403"}
                or recommendation
                in {"do_not_retry", "reauthenticate", "expand_credential_scope"}
            ):
                disposition = "no_retry"
            elif provider_failure_event_requires_cooldown(event):
                disposition = "wait"
            elif failure in {"system_error", "execution_error"} or recommendation in {
                "retry_step_execution",
                "retry_transient_upstream",
                # Host credential/image materialization failed before the
                # agent session ran; a bounded re-dispatch resumes the pull.
                "retry_materialization",
            }:
                disposition = "retry"
            else:
                disposition = "unknown"
            data["retryDisposition"] = disposition
        return data

    def outcome_projection(self) -> dict[str, Any]:
        """Compact control facts; runtime/Skill metadata stays at its own boundary."""
        return self.model_dump(
            by_alias=True,
            mode="json",
            exclude={"metadata", "metrics", "summary", "worker_code_revision"},
        )

    # Code revision of the worker process that produced the result
    # (MoonLadderStudios/MoonMind#4224). Optional for retained histories.
    worker_code_revision: str | None = Field(
        None, alias="workerCodeRevision", max_length=128
    )

    @field_validator("metadata", mode="after")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_compact_temporal_mapping(value, field_name="metadata")

    @model_validator(mode="after")
    def _validate_payload(self) -> "AgentRunResult":
        self.output_refs = [
            require_non_blank(item, field_name="outputRefs[]")
            for item in self.output_refs
        ]
        diagnostics_ref = self.diagnostics_ref
        if diagnostics_ref is not None:
            self.diagnostics_ref = require_non_blank(
                diagnostics_ref, field_name="diagnosticsRef"
            )
        summary = self.summary
        if summary is not None and len(summary) > _MAX_SUMMARY_CHARS:
            raise ValueError(
                f"summary must be <= {_MAX_SUMMARY_CHARS} characters to keep payloads compact"
            )
        return self

class ProviderModelEffortTier(ModelEffortTierPolicy):
    """Profile-local model/effort tier policy entry on runtime payloads.

    Unlike the write contract, persisted tier metadata is re-screened for
    credentials at launch so the error names the profile.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class ManagedAgentProviderProfile(BaseModel):
    """Named managed-runtime provider profile contract.

    Aligned with the DB model and provider-profile contract.  Uses
    ``credential_source`` and ``runtime_materialization_mode`` instead of the
    legacy ``auth_mode`` field (which is rejected by ``extra="forbid"``).
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    # -- Core identity --
    profile_id: str = Field(..., alias="profileId", min_length=1)
    runtime_id: str = Field(..., alias="runtimeId", min_length=1)
    provider_id: str | None = Field(None, alias="providerId")
    provider_label: str | None = Field(None, alias="providerLabel")
    default_model: str | None = Field(None, alias="defaultModel")
    default_effort: str | None = Field(None, alias="defaultEffort")
    model_tiers: list[ProviderModelEffortTier] = Field(
        default_factory=list, alias="modelTiers"
    )
    default_model_tier: int = Field(1, alias="defaultModelTier", ge=1)
    model_overrides: dict[str, str] = Field(default_factory=dict, alias="modelOverrides")

    # -- Credential & materialization strategy (required) --
    credential_source: str = Field(..., alias="credentialSource", min_length=1)
    runtime_materialization_mode: str = Field(
        ..., alias="runtimeMaterializationMode", min_length=1
    )

    # -- Policy & routing --
    tags: list[str] = Field(default_factory=list, alias="tags")
    priority: int = Field(default=100, alias="priority", ge=0)
    max_parallel_runs: int = Field(default=1, alias="maxParallelRuns", ge=1)
    cooldown_after_429_seconds: int = Field(
        default=900, alias="cooldownAfter429Seconds", ge=0
    )
    rate_limit_policy: dict[str, Any] = Field(
        default_factory=dict, alias="rateLimitPolicy"
    )
    enabled: bool = Field(False, alias="enabled")
    auth_state: ProviderProfileAuthState = Field(
        "not_configured", alias="authState"
    )
    disabled_reason: ProviderProfileDisabledReason | None = Field(
        "missing_credentials", alias="disabledReason"
    )
    first_authenticated_at: datetime | None = Field(
        None, alias="firstAuthenticatedAt"
    )
    last_validated_at: datetime | None = Field(None, alias="lastValidatedAt")
    last_auth_method: ProviderProfileAuthMethod | None = Field(
        None, alias="lastAuthMethod"
    )

    # -- Volume & account binding (optional) --
    volume_ref: str | None = Field(None, alias="volumeRef")
    account_label: str | None = Field(None, alias="accountLabel")
    volume_mount_path: str | None = Field(None, alias="volumeMountPath")
    owner_user_id: str | None = Field(None, alias="ownerUserId")

    # -- Environment & config materialization --
    clear_env_keys: list[str] = Field(default_factory=list, alias="clearEnvKeys")
    env_template: dict[str, Any] = Field(default_factory=dict, alias="envTemplate")
    file_templates: list[RuntimeFileTemplate] = Field(
        default_factory=list, alias="fileTemplates"
    )
    home_path_overrides: dict[str, str] = Field(
        default_factory=dict, alias="homePathOverrides"
    )
    command_behavior: dict[str, Any] = Field(
        default_factory=dict, alias="commandBehavior"
    )
    secret_refs: dict[str, str] = Field(default_factory=dict, alias="secretRefs")

    # -- Lifecycle limits --
    max_lease_duration_seconds: int = Field(
        default=7200, alias="maxLeaseDurationSeconds", ge=60
    )

    _ALLOWED_CREDENTIAL_SOURCES: frozenset[str] = frozenset(
        {"oauth_volume", "secret_ref", "none"}
    )
    _ALLOWED_MATERIALIZATION_MODES: frozenset[str] = frozenset(
        {"oauth_home", "api_key_env", "env_bundle", "config_bundle", "composite"}
    )

    @model_validator(mode="after")
    def _validate_policy(self) -> "ManagedAgentProviderProfile":
        self.profile_id = require_non_blank(self.profile_id, field_name="profileId")
        self.runtime_id = require_non_blank(self.runtime_id, field_name="runtimeId")
        self.credential_source = require_non_blank(
            self.credential_source, field_name="credentialSource"
        )
        self.runtime_materialization_mode = require_non_blank(
            self.runtime_materialization_mode, field_name="runtimeMaterializationMode"
        )
        volume_ref = self.volume_ref
        if volume_ref is not None:
            self.volume_ref = require_non_blank(volume_ref, field_name="volumeRef")
        volume_mount_path = self.volume_mount_path
        if volume_mount_path is not None:
            self.volume_mount_path = require_non_blank(
                volume_mount_path, field_name="volumeMountPath"
            )
        account_label = self.account_label
        if account_label is not None:
            self.account_label = require_non_blank(
                account_label, field_name="accountLabel"
            )
        if _contains_sensitive_key(self.rate_limit_policy):
            raise ValueError("rateLimitPolicy must not contain raw credential keys")
        if not self.model_tiers:
            self.model_tiers = [
                ProviderModelEffortTier(
                    label="Runtime default",
                    model=None,
                    effort=None,
                    parameters={},
                    annotations={},
                )
            ]
        if self.default_model_tier > len(self.model_tiers):
            raise ValueError("defaultModelTier must be within configured modelTiers")

        if self.credential_source not in self._ALLOWED_CREDENTIAL_SOURCES:
            allowed = ", ".join(sorted(self._ALLOWED_CREDENTIAL_SOURCES))
            raise ValueError(
                f"credentialSource must be one of: {allowed}; "
                f"got {self.credential_source!r}"
            )

        if self.runtime_materialization_mode not in self._ALLOWED_MATERIALIZATION_MODES:
            allowed = ", ".join(sorted(self._ALLOWED_MATERIALIZATION_MODES))
            raise ValueError(
                f"runtimeMaterializationMode must be one of: {allowed}; "
                f"got {self.runtime_materialization_mode!r}"
            )

        if self.enabled and self.auth_state != "connected":
            raise ValueError(
                "enabled provider profiles must have authState='connected'"
            )
        if self.enabled:
            self.disabled_reason = None

        if not self.model_tiers:
            self.model_tiers = [
                ProviderModelEffortTier(
                    label="Default",
                    model=self.default_model,
                    effort=self.default_effort,
                )
            ]
        if self.default_model_tier > len(self.model_tiers):
            raise ValueError("defaultModelTier must reference a configured model tier")

        validate_codex_oauth_profile_refs(
            runtime_id=self.runtime_id,
            credential_source=self.credential_source,
            runtime_materialization_mode=self.runtime_materialization_mode,
            volume_ref=self.volume_ref,
            volume_mount_path=self.volume_mount_path,
            max_parallel_runs=self.max_parallel_runs,
        )

        return self


class AuthVolumeRef(BaseModel):
    """Secret-free durable identity for a profile-owned OAuth home volume.

    ``ownerUserId`` is credential/runtime provenance (``profile:<id>`` for
    rows written after #4349; legacy application-user values remain
    readable through the host-binding transition check), never a MoonMind
    login. It carries no secret material.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    provider_profile_id: str = Field(..., alias="providerProfileId", min_length=1)
    runtime_id: str = Field(..., alias="runtimeId", min_length=1)
    provider_id: str = Field(..., alias="providerId", min_length=1)
    volume_ref: str = Field(..., alias="volumeRef", min_length=1)
    credential_generation: int = Field(..., alias="credentialGeneration", ge=1)
    owner_user_id: str = Field(..., alias="ownerUserId", min_length=1)


class CredentialMountRef(BaseModel):
    """Secret-free instructions for mounting one OAuth home into a leased host."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    auth_volume_ref: AuthVolumeRef = Field(..., alias="authVolumeRef")
    target_path: str = Field(..., alias="targetPath", min_length=1)
    access_mode: Literal["read_write"] = Field("read_write", alias="accessMode")
    runtime_uid: int = Field(1000, alias="runtimeUid", ge=1)
    runtime_gid: int = Field(1000, alias="runtimeGid", ge=1)

    @field_validator("target_path")
    @classmethod
    def _require_absolute_target_path(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith("/"):
            raise ValueError("targetPath must be absolute")
        return normalized

    @model_validator(mode="after")
    def _require_first_party_codex_topology(self) -> "CredentialMountRef":
        if self.auth_volume_ref.runtime_id == "codex_cli":
            if self.target_path != "/home/app/.codex":
                raise ValueError("Codex OAuth homes must mount at /home/app/.codex")
            if self.runtime_uid != 1000 or self.runtime_gid != 1000:
                raise ValueError("Codex OAuth hosts must run with UID/GID 1000")
        elif self.auth_volume_ref.runtime_id == "claude_code":
            if self.target_path != "/home/app/.claude":
                raise ValueError("Claude OAuth homes must mount at /home/app/.claude")
            if self.runtime_uid != 1000 or self.runtime_gid != 1000:
                raise ValueError("Claude OAuth hosts must run with UID/GID 1000")
        return self


class OmnigentOAuthHostBinding(BaseModel):
    """Profile-owned authorization binding for a compatible Omnigent host."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    binding_ref: str = Field(..., alias="bindingRef", min_length=1)
    provider_profile_id: str = Field(..., alias="providerProfileId", min_length=1)
    endpoint_ref: str = Field(..., alias="endpointRef", min_length=1)
    # MoonLadderStudios/MoonMind#3933: OAuth host bindings are an intentional
    # registry-derived subset (authModel == "oauth_volume"). Approved
    # opencode/pi registrations stay discoverable without becoming
    # OAuth-bindable; unknown ids are rejected before effects.
    harness: str
    credential_mount_ref: CredentialMountRef = Field(..., alias="credentialMountRef")
    max_hosts: Literal[1] = Field(1, alias="maxHosts")
    max_sessions_per_host: Literal[1] = Field(1, alias="maxSessionsPerHost")
    static_host_id: str | None = Field(None, alias="staticHostId")
    host_launch_profile_ref: str | None = Field(None, alias="hostLaunchProfileRef")
    execution_profile_ref: str | None = Field(None, alias="executionProfileRef")
    launch_policy_ref: str | None = Field(None, alias="launchPolicyRef")
    effective_launch_snapshot: dict[str, Any] | None = Field(
        None, alias="effectiveLaunchSnapshot"
    )

    @model_validator(mode="after")
    def _validate_profile_ownership(self) -> "OmnigentOAuthHostBinding":
        mounted_profile_id = (
            self.credential_mount_ref.auth_volume_ref.provider_profile_id
        )
        if mounted_profile_id != self.provider_profile_id:
            raise ValueError(
                "credentialMountRef must belong to providerProfileId"
            )
        from moonmind.omnigent.harness_platform.harness_registry import (
            harness_registration,
        )

        try:
            registration = harness_registration(self.harness)
        except Exception as exc:
            raise ValueError(
                f"harness {self.harness} has no approved product registration"
            ) from exc
        if registration.authModel != "oauth_volume":
            raise ValueError(
                f"harness {self.harness} is not an OAuth host harness"
            )
        # Normalize aliases to the canonical harness id.
        object.__setattr__(self, "harness", registration.harnessId)
        return self


class OmnigentHostLease(BaseModel):
    """Durable, secret-free lifecycle state for one profile-bound host."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    lease_id: str = Field(..., alias="leaseId", min_length=1)
    provider_profile_id: str = Field(..., alias="providerProfileId", min_length=1)
    provider_lease_id: str = Field(..., alias="providerLeaseId", min_length=1)
    binding_ref: str = Field(..., alias="bindingRef", min_length=1)
    credential_generation: int = Field(..., alias="credentialGeneration", ge=1)
    holder_workflow_id: str | None = Field(None, alias="holderWorkflowId")
    lease_purpose: str | None = Field("execution_omnigent", alias="leasePurpose")
    runtime_binding_id: str | None = Field(
        None,
        alias="runtimeBindingId",
        exclude_if=lambda value: value is None,
    )
    container_id: str | None = Field(None, alias="containerId")
    container_name: str | None = Field(None, alias="containerName")
    omnigent_host_id: str | None = Field(None, alias="omnigentHostId")
    omnigent_session_id: str | None = Field(None, alias="omnigentSessionId")
    bridge_session_id: str | None = Field(None, alias="bridgeSessionId")
    effective_launch_snapshot: dict[str, Any] | None = Field(
        None, alias="effectiveLaunchSnapshot"
    )
    status: Literal[
        "allocating", "starting", "ready", "assigned", "draining", "stopped", "failed"
    ]
    acquired_at: datetime = Field(..., alias="acquiredAt")
    last_heartbeat_at: datetime = Field(..., alias="lastHeartbeatAt")
    expires_at: datetime = Field(..., alias="expiresAt")

    @model_validator(mode="after")
    def _validate_lifecycle_times(self) -> "OmnigentHostLease":
        if self.last_heartbeat_at < self.acquired_at:
            raise ValueError("lastHeartbeatAt must not precede acquiredAt")
        if self.expires_at <= self.acquired_at:
            raise ValueError("expiresAt must be after acquiredAt")
        return self

WorkspaceMode = Literal["tempdir", "shared", "none"]
ManagedRuntimeWorkloadMode = Literal[
    "container-jobs",
    "no-docker",
    "kubernetes-job",
]
MoonMindOpsRuntimeOperation = Literal[
    "status",
    "deploy",
    "restart",
    "rollback",
    "imageRefresh",
    "logs",
]


class RuntimeProfileMount(BaseModel):
    """Declarative mount entry for managed agent runtime profiles."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    name: str | None = None
    mount_path: str = Field(..., alias="mountPath", min_length=1)
    source: str | None = None
    host_path: str | None = Field(None, alias="hostPath")


class RuntimeProfileWorkspace(BaseModel):
    """Workspace declaration for a managed agent runtime."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    volume: str | None = None
    mount_path: str = Field(..., alias="mountPath", min_length=1)
    repo_env: str | None = Field(None, alias="repoEnv")
    lifecycle: Literal["session"] = "session"


class RuntimeProfileAgentDockerClient(BaseModel):
    """Agent-side Docker CLI settings."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    enabled: bool = False
    compose_plugin: bool = Field(False, alias="composePlugin")
    daemon_in_agent: bool = Field(False, alias="daemonInAgent")


class RuntimeProfileAgent(BaseModel):
    """Agent container portion of a managed runtime profile."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    image: str | None = None
    workspace: RuntimeProfileWorkspace
    docker_client: RuntimeProfileAgentDockerClient = Field(
        default_factory=RuntimeProfileAgentDockerClient,
        alias="dockerClient",
    )
    env: dict[str, str] = Field(default_factory=dict)
    mounts: list[RuntimeProfileMount] = Field(default_factory=list)


class RuntimeProfileSessionResources(BaseModel):
    """Session-wide limits applied by the outer runtime supervisor."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    max_runtime_seconds: int = Field(..., alias="maxRuntimeSeconds", ge=1)


class RuntimeProfileContainerResources(BaseModel):
    """CPU and memory limits for one managed runtime container."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    cpu: str = Field(..., min_length=1)
    memory: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def _validate_container_resources(self) -> "RuntimeProfileContainerResources":
        self.cpu = require_non_blank(self.cpu, field_name="resources.cpu")
        parse_cpu_units(self.cpu)
        self.memory = require_non_blank(self.memory, field_name="resources.memory")
        parse_size_bytes(self.memory)
        return self


class RuntimeProfileResources(BaseModel):
    """Resource envelope applied to the managed agent container."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    session: RuntimeProfileSessionResources | None = None
    agent: RuntimeProfileContainerResources | None = None


class RuntimeProfilePolicy(BaseModel):
    """Policy declaration for managed agent runtime profile validation."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    host_docker_socket: Literal["forbidden"] = Field(
        "forbidden", alias="hostDockerSocket"
    )
    shared_daemon_across_users: Literal["forbidden"] = Field(
        "forbidden", alias="sharedDaemonAcrossUsers"
    )
    moonmind_deployment_secrets_in_session: Literal["forbidden"] = Field(
        "forbidden", alias="moonmindDeploymentSecretsInSession"
    )
    app_container_control_from_session: Literal["forbidden"] = Field(
        "forbidden", alias="appContainerControlFromSession"
    )
    api_container_workload_docker_socket_access: bool = Field(
        False, alias="apiContainerWorkloadDockerSocketAccess"
    )
    kubernetes_job_runtime_supported: bool = Field(
        False, alias="kubernetesJobRuntimeSupported"
    )


class MoonMindOpsDockerBackend(BaseModel):
    """Docker backend declaration for MoonMind control-plane operations."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    host_docker_access: Literal[True] = Field(True, alias="hostDockerAccess")
    component: Literal["moonmind-ops-runner"] = "moonmind-ops-runner"


class MoonMindOpsRuntime(BaseModel):
    """Dedicated control-plane Docker runtime hidden from managed sessions."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    kind: Literal["MoonMindOpsRuntime"] = "MoonMindOpsRuntime"
    name: str = Field("docker-admin-runtime", min_length=1)
    purpose: Literal["moonmind-application-operations"] = (
        "moonmind-application-operations"
    )
    backend: Literal["docker"] = "docker"
    exposed_to_managed_agents: Literal[False] = Field(
        False, alias="exposedToManagedAgents"
    )
    allowed_operations: tuple[MoonMindOpsRuntimeOperation, ...] = Field(
        ("status", "deploy", "restart", "rollback", "imageRefresh", "logs"),
        alias="allowedOperations",
    )
    docker_backend: MoonMindOpsDockerBackend = Field(
        default_factory=MoonMindOpsDockerBackend,
        alias="dockerBackend",
    )

    @model_validator(mode="after")
    def _validate_ops_runtime(self) -> "MoonMindOpsRuntime":
        if not self.allowed_operations:
            raise ValueError("allowedOperations must include at least one operation")
        if len(self.allowed_operations) != len(set(self.allowed_operations)):
            raise ValueError("allowedOperations must not contain duplicate operations")
        return self


def moonmind_ops_runtime_contract() -> MoonMindOpsRuntime:
    """Return the closed MM-694 ops runtime contract for Docker admin access."""

    return MoonMindOpsRuntime()


def _normalize_posix_path(value: str) -> str:
    collapsed = re.sub(r"/+", "/", value)
    return posixpath.normpath(collapsed)


def _mounts_host_docker_socket(mounts: list[RuntimeProfileMount]) -> bool:
    target = "/var/run/docker.sock"
    for mount in mounts:
        for candidate in (mount.mount_path, mount.source, mount.host_path):
            text = str(candidate or "").strip()
            if not text:
                continue
            try:
                if _normalize_posix_path(text) == target:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _mounts_arbitrary_host_path(mounts: list[RuntimeProfileMount]) -> bool:
    for mount in mounts:
        if str(mount.host_path or "").strip():
            return True
        source = str(mount.source or "").strip()
        if not source:
            continue
        if source in {".", ".."} or source.startswith(("./", "../")):
            return True
        try:
            normalized = _normalize_posix_path(source)
            if normalized.startswith("/") or normalized in {".", ".."}:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _normalize_profile_labels(labels: Mapping[str, str]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_key, raw_value in labels.items():
        key = require_non_blank(str(raw_key), field_name="labels key")
        value = require_non_blank(str(raw_value), field_name=f"labels[{key}]")
        normalized[key] = value
    return normalized


class ManagedAgentRuntimeProfile(BaseModel):
    """Validated managed-session runtime profile."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workload_mode: ManagedRuntimeWorkloadMode = Field(..., alias="workloadMode")
    workspace: RuntimeProfileWorkspace
    agent: RuntimeProfileAgent
    resources: RuntimeProfileResources = Field(
        default_factory=RuntimeProfileResources
    )
    readiness: dict[str, Any] = Field(default_factory=dict)
    labels: dict[str, str] = Field(default_factory=dict)
    policy: RuntimeProfilePolicy = Field(default_factory=RuntimeProfilePolicy)

    @model_validator(mode="after")
    def _validate_runtime_profile(self) -> "ManagedAgentRuntimeProfile":
        self.labels = _normalize_profile_labels(self.labels)
        if _contains_sensitive_key(self.labels):
            raise ValueError(
                "labels must not receive deployment credentials or unrelated "
                "session tokens; credential exposure would leak MoonMind or "
                "cross-session authority into the workload"
            )
        if _contains_sensitive_key(self.agent.env):
            raise ValueError(
                "agent.env must not receive deployment credentials or unrelated "
                "session tokens; credential exposure would leak MoonMind or "
                "cross-session authority into the workload"
            )
        if _mounts_host_docker_socket(self.agent.mounts):
            raise ValueError(
                "host Docker socket must not be mounted; exposing "
                "/var/run/docker.sock would grant host-level Docker control"
            )
        if _mounts_arbitrary_host_path(self.agent.mounts):
            raise ValueError(
                "runtime profile mounts must use declared session volumes or "
                "deployment-approved workspace mounts; arbitrary host path mounts "
                "are not allowed"
            )
        if self.policy.api_container_workload_docker_socket_access:
            raise ValueError(
                "API container must not have normal workload Docker socket access; "
                "workload Docker control belongs to the trusted worker backend"
            )
        if self.agent.docker_client.enabled:
            raise ValueError(
                "agent.dockerClient.enabled must be false; managed sessions submit "
                "typed container jobs instead of receiving a Docker endpoint"
            )
        if self.agent.docker_client.daemon_in_agent:
            raise ValueError(
                "agent.dockerClient.daemonInAgent must be false; managed sessions "
                "must not run a Docker daemon"
            )
        if "DOCKER_HOST" in self.agent.env:
            raise ValueError(
                "agent.env.DOCKER_HOST must not be set; managed sessions submit "
                "typed container jobs instead of receiving a Docker endpoint"
            )
        if self.workload_mode == "kubernetes-job":
            self._validate_kubernetes_job_profile()
        return self

    def _validate_kubernetes_job_profile(self) -> None:
        if not self.policy.kubernetes_job_runtime_supported:
            raise ValueError(
                "workloadMode kubernetes-job requires explicit deployment support "
                "via policy.kubernetesJobRuntimeSupported"
            )


def resolve_managed_runtime_workload_mode(
    profile: ManagedAgentRuntimeProfile,
    *,
    workflow_requested_workload_mode: str | None = None,
) -> ManagedRuntimeWorkloadMode:
    """Return profile workload mode and reject workflow-level capability elevation."""

    requested = str(workflow_requested_workload_mode or "").strip()
    if requested and requested != profile.workload_mode:
        raise ValueError(
            "workflow instructions cannot change workload capability; workloadMode is "
            "read from deployment/profile configuration"
        )
    return profile.workload_mode

class RuntimeFileTemplate(BaseModel):
    """Path-aware file materialization contract for managed runtime launch."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    path: str = Field(..., alias="path", min_length=1)
    format: str = Field("text", alias="format")
    merge_strategy: str = Field("replace", alias="mergeStrategy")
    content_template: Any = Field(default="", alias="contentTemplate")
    permissions: str | int | None = Field(None, alias="permissions")

    @model_validator(mode="after")
    def _validate_template(self) -> "RuntimeFileTemplate":
        self.path = require_non_blank(self.path, field_name="path")
        normalized_format = str(self.format or "text").strip().lower()
        if normalized_format not in {"text", "toml", "json"}:
            raise ValueError(
                "fileTemplates[].format must be one of: text, toml, json"
            )
        self.format = normalized_format

        normalized_merge = str(self.merge_strategy or "replace").strip().lower()
        if normalized_merge not in {"replace", "deep_merge", "append"}:
            raise ValueError(
                "fileTemplates[].mergeStrategy must be one of: replace, deep_merge, append"
            )
        self.merge_strategy = normalized_merge
        return self

MANAGED_RUNTIME_PROFILE_TIER_POLICY_VERSION = 1


class ManagedRuntimeProfile(BaseModel):
    """Runtime-specific execution parameters for managed agent launches."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    runtime_id: str = Field(..., alias="runtimeId", min_length=1)
    profile_id: str | None = Field(None, alias="profileId")
    profile_version: int | str | None = Field(None, alias="profileVersion")
    provider_id: str | None = Field(None, alias="providerId")
    provider_label: str | None = Field(None, alias="providerLabel")
    auth_mode: str | None = Field(None, alias="authMode")
    credential_source: str | None = Field(None, alias="credentialSource")
    runtime_materialization_mode: str | None = Field(None, alias="runtimeMaterializationMode")
    enabled: bool | None = Field(None, alias="enabled")
    auth_state: ProviderProfileAuthState | None = Field(None, alias="authState")
    disabled_reason: ProviderProfileDisabledReason | None = Field(
        None, alias="disabledReason"
    )
    launch_ready: bool | None = Field(None, alias="launchReady")
    command_behavior: dict[str, Any] = Field(default_factory=dict, alias="commandBehavior")
    command_template: list[str] = Field(default_factory=list, alias="commandTemplate")
    default_model: str | None = Field(None, alias="defaultModel")
    model_overrides: dict[str, str] = Field(default_factory=dict, alias="modelOverrides")
    default_effort: str | None = Field(None, alias="defaultEffort")
    model_tiers: list[ProviderModelEffortTier] = Field(
        default_factory=list,
        alias="modelTiers",
    )
    default_model_tier: int = Field(1, alias="defaultModelTier", ge=1)
    default_timeout_seconds: int = Field(3600, alias="defaultTimeoutSeconds", ge=1)
    workspace_mode: WorkspaceMode = Field("tempdir", alias="workspaceMode")
    env_overrides: dict[str, str] = Field(default_factory=dict, alias="envOverrides")
    env_template: dict[str, Any] = Field(default_factory=dict, alias="envTemplate")
    file_templates: list[RuntimeFileTemplate] = Field(
        default_factory=list, alias="fileTemplates"
    )
    home_path_overrides: dict[str, str] = Field(default_factory=dict, alias="homePathOverrides")
    passthrough_env_keys: list[str] = Field(default_factory=list, alias="passthroughEnvKeys")
    clear_env_keys: list[str] = Field(default_factory=list, alias="clearEnvKeys")
    secret_refs: dict[str, str | dict[str, str]] = Field(default_factory=dict, alias="secretRefs")
    volume_ref: str | None = Field(None, alias="volumeRef")
    volume_mount_path: str | None = Field(None, alias="volumeMountPath")

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_file_templates_payload(
        cls,
        data: Any,
    ) -> Any:
        if not isinstance(data, dict):
            return data

        for field_name in ("fileTemplates", "file_templates"):
            raw_file_templates = data.get(field_name)
            if not isinstance(raw_file_templates, dict):
                continue

            coerced_templates = [
                {
                    "path": str(path),
                    "format": "text",
                    "mergeStrategy": "replace",
                    "contentTemplate": content,
                }
                for path, content in raw_file_templates.items()
            ]
            return {
                **data,
                field_name: coerced_templates,
            }

        return data

    @model_validator(mode="after")
    def _validate_profile(self) -> "ManagedRuntimeProfile":
        self.runtime_id = require_non_blank(
            self.runtime_id, field_name="runtimeId"
        )
        if _contains_sensitive_key(
            self.env_overrides,
            allowed_sensitive_keys=_ALLOWED_MANAGED_LAUNCH_METADATA_KEYS,
        ):
            raise ValueError("envOverrides must not contain raw credential keys")
        if self.volume_ref is not None:
            self.volume_ref = require_non_blank(
                self.volume_ref,
                field_name="volumeRef",
            )
        if self.volume_mount_path is not None:
            self.volume_mount_path = require_non_blank(
                self.volume_mount_path,
                field_name="volumeMountPath",
            )

        normalized_passthrough: list[str] = []
        seen: set[str] = set()
        for key in self.passthrough_env_keys:
            normalized_key = require_non_blank(
                str(key), field_name="passthroughEnvKeys[]"
            ).upper()
            if normalized_key not in _ALLOWED_SECRET_PASSTHROUGH_ENV_KEYS:
                supported = ", ".join(sorted(_ALLOWED_SECRET_PASSTHROUGH_ENV_KEYS))
                raise ValueError(
                    "passthroughEnvKeys contains unsupported key "
                    f"'{normalized_key}'. Supported keys: {supported}"
                )
            if normalized_key in seen:
                continue
            seen.add(normalized_key)
            normalized_passthrough.append(normalized_key)
        self.passthrough_env_keys = normalized_passthrough
        return self

class ManagedRunRecord(BaseModel):
    """Durable run tracking record for managed agent executions."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(..., alias="runId", min_length=1)
    workflow_id: str | None = Field(None, alias="workflowId")
    owner_run_id: str | None = Field(None, alias="ownerRunId")
    logical_step_id: str | None = Field(None, alias="logicalStepId")
    execution_ordinal: int | None = Field(None, alias="executionOrdinal", ge=1)
    agent_id: str = Field(..., alias="agentId", min_length=1)
    runtime_id: str = Field(..., alias="runtimeId", min_length=1)
    status: AgentRunState = Field(..., alias="status")
    pid: int | None = Field(None, alias="pid")
    exit_code: int | None = Field(None, alias="exitCode")
    started_at: datetime = Field(..., alias="startedAt")
    finished_at: datetime | None = Field(None, alias="finishedAt")
    last_heartbeat_at: datetime | None = Field(None, alias="lastHeartbeatAt")
    workspace_path: str | None = Field(None, alias="workspacePath")
    resolved_repository_target: dict[str, Any] | None = Field(
        None, alias="resolvedRepositoryTarget"
    )
    # deprecated: use stdout_artifact_ref and stderr_artifact_ref instead
    log_artifact_ref: str | None = Field(None, alias="logArtifactRef")
    stdout_artifact_ref: str | None = Field(None, alias="stdoutArtifactRef")
    stderr_artifact_ref: str | None = Field(None, alias="stderrArtifactRef")
    merged_log_artifact_ref: str | None = Field(None, alias="mergedLogArtifactRef")
    diagnostics_ref: str | None = Field(None, alias="diagnosticsRef")
    observability_events_ref: str | None = Field(None, alias="observabilityEventsRef")
    last_log_offset: int | None = Field(None, alias="lastLogOffset")
    last_log_at: datetime | None = Field(None, alias="lastLogAt")
    error_message: str | None = Field(None, alias="errorMessage")
    failure_class: FailureClass | None = Field(None, alias="failureClass")
    provider_error_code: str | None = Field(None, alias="providerErrorCode")
    # Capability metadata indicating if live streaming is supported for this run
    live_stream_capable: bool | None = Field(None, alias="liveStreamCapable")
    session_id: str | None = Field(None, alias="sessionId")
    session_epoch: int | None = Field(None, alias="sessionEpoch", ge=1)
    container_id: str | None = Field(None, alias="containerId")
    thread_id: str | None = Field(None, alias="threadId")
    active_turn_id: str | None = Field(None, alias="activeTurnId")

    @model_validator(mode="after")
    def _normalize(self) -> "ManagedRunRecord":
        self.run_id = require_non_blank(self.run_id, field_name="runId")
        if self.workflow_id is not None:
            self.workflow_id = require_non_blank(
                self.workflow_id, field_name="workflowId"
            )
        for field_name in ("owner_run_id", "logical_step_id"):
            value = getattr(self, field_name)
            if value is not None:
                setattr(
                    self,
                    field_name,
                    require_non_blank(value, field_name=field_name),
                )
        if self.observability_events_ref is not None:
            self.observability_events_ref = require_non_blank(
                self.observability_events_ref,
                field_name="observabilityEventsRef",
            )
        self.agent_id = require_non_blank(self.agent_id, field_name="agentId")
        self.runtime_id = require_non_blank(
            self.runtime_id, field_name="runtimeId"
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
        if self.started_at.tzinfo is None:
            self.started_at = self.started_at.replace(tzinfo=UTC)
        
        finished_at = self.finished_at
        if finished_at is not None:
            if finished_at.tzinfo is None:
                self.finished_at = finished_at.replace(tzinfo=UTC)
                
        last_heartbeat_at = self.last_heartbeat_at
        if last_heartbeat_at is not None:
            if last_heartbeat_at.tzinfo is None:
                self.last_heartbeat_at = last_heartbeat_at.replace(tzinfo=UTC)
                
        last_log_at = self.last_log_at
        if last_log_at is not None:
            if last_log_at.tzinfo is None:
                self.last_log_at = last_log_at.replace(tzinfo=UTC)

        return self


# Fields a managed-session run-record update leaves at their stored value when
# it carries None.
_SESSION_RUN_RECORD_INHERITED_FIELDS = (
    "owner_run_id",
    "logical_step_id",
    "execution_ordinal",
    "workspace_path",
    "stdout_artifact_ref",
    "stderr_artifact_ref",
    "diagnostics_ref",
    "observability_events_ref",
    "session_id",
    "session_epoch",
    "container_id",
    "thread_id",
)


class ManagedSessionRunRecordUpdate(BaseModel):
    """Run-record state a managed-session AgentRun observed for one run.

    Workflow code builds this without touching the run store; the
    ``agent_runtime.save_session_run_record`` Activity merges it into the
    stored record with :meth:`apply_to`.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    run_id: str = Field(..., alias="runId", min_length=1)
    workflow_id: str = Field(..., alias="workflowId", min_length=1)
    owner_run_id: str | None = Field(None, alias="ownerRunId")
    logical_step_id: str | None = Field(None, alias="logicalStepId")
    execution_ordinal: int | None = Field(None, alias="executionOrdinal")
    agent_id: str = Field(..., alias="agentId", min_length=1)
    runtime_id: str = Field(..., alias="runtimeId", min_length=1)
    status: AgentRunState = Field(..., alias="status")
    started_at: datetime = Field(..., alias="startedAt")
    finished_at: datetime | None = Field(None, alias="finishedAt")
    workspace_path: str | None = Field(None, alias="workspacePath")
    stdout_artifact_ref: str | None = Field(None, alias="stdoutArtifactRef")
    stderr_artifact_ref: str | None = Field(None, alias="stderrArtifactRef")
    diagnostics_ref: str | None = Field(None, alias="diagnosticsRef")
    observability_events_ref: str | None = Field(None, alias="observabilityEventsRef")
    error_message: str | None = Field(None, alias="errorMessage")
    failure_class: FailureClass | None = Field(None, alias="failureClass")
    provider_error_code: str | None = Field(None, alias="providerErrorCode")
    session_id: str | None = Field(None, alias="sessionId")
    session_epoch: int | None = Field(None, alias="sessionEpoch")
    container_id: str | None = Field(None, alias="containerId")
    thread_id: str | None = Field(None, alias="threadId")
    active_turn_id: str | None = Field(None, alias="activeTurnId")

    def apply_to(self, existing: ManagedRunRecord | None) -> ManagedRunRecord:
        """Return the record to store, keeping stored values this update lacks."""

        fields = self.model_dump()
        if existing is not None:
            for name in _SESSION_RUN_RECORD_INHERITED_FIELDS:
                if fields[name] is None:
                    fields[name] = getattr(existing, name)
        workspace_path = fields["workspace_path"]
        fields["live_stream_capable"] = (
            bool(workspace_path)
            if workspace_path is not None
            else (existing.live_stream_capable if existing is not None else None)
        )
        return ManagedRunRecord(**fields)

ObservabilityEventKind = Literal[
    "stdout_chunk",
    "stderr_chunk",
    "system_annotation",
    "session_started",
    "session_resumed",
    "session_cleared",
    "session_terminated",
    "session_reset_boundary",
    "turn_started",
    "turn_completed",
    "turn_failed",
    "turn_interrupted",
    "empty_assistant_turn_detected",
    "user_message_submitted",
    "assistant_message_delta",
    "assistant_message_completed",
    "assistant_message",
    "tool_call_started",
    "tool_call_output",
    "tool_call_completed",
    "tool_call_failed",
    "runtime_status",
    "model_status",
    "intervention_requested",
    "approval_requested",
    "approval_resolved",
    "summary_published",
    "checkpoint_published",
    "reset_boundary_published",
]

class RunObservabilityEvent(BaseModel):
    """Canonical MoonMind-owned observability event for live and historical logs."""

    model_config = ConfigDict(populate_by_name=True, frozen=True, extra="forbid")

    run_id: str | None = Field(
        None,
        alias="runId",
        description="Agent-run identifier for filtering shared observability history",
    )
    sequence: int = Field(..., description="Monotonically increasing sequence number")
    stream: Literal["stdout", "stderr", "system", "session"] = Field(
        ..., description="Standard output, standard error, system, or session event log"
    )
    timestamp: str = Field(..., description="ISO-8601 formatted timestamp")
    text: str = Field(..., description="Decoded output text buffer content")
    offset: int | None = Field(None, description="Global byte offset of this chunk")
    kind: ObservabilityEventKind | None = Field(
        None,
        description="Optional structured observability event kind",
    )
    session_id: str | None = Field(
        None,
        alias="sessionId",
        description="Managed-session id when the event is session-scoped",
    )
    session_epoch: int | None = Field(
        None,
        alias="sessionEpoch",
        ge=1,
        description="Managed-session epoch when the event is session-scoped",
    )
    container_id: str | None = Field(
        None,
        alias="containerId",
        description="Managed-session container id when available",
    )
    thread_id: str | None = Field(
        None,
        alias="threadId",
        description="Managed-session logical thread id when available",
    )
    turn_id: str | None = Field(
        None,
        alias="turnId",
        description="Managed-session turn id when available",
    )
    active_turn_id: str | None = Field(
        None,
        alias="activeTurnId",
        description="Currently active managed-session turn id when available",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional structured metadata for the event row",
    )

    @field_validator("metadata", mode="after")
    @classmethod
    def _validate_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        compact = validate_compact_temporal_mapping(value, field_name="metadata")
        if _contains_unredacted_observability_credential_metadata(compact):
            raise ValueError("metadata must not contain raw credential keys")
        if _contains_provider_native_observability_key(compact):
            raise ValueError(
                "metadata must use MoonMind-normalized artifact refs, not provider-native payloads"
            )
        return compact

LiveLogChunk = RunObservabilityEvent

class ProviderCapabilityDescriptor(BaseModel):
    """Declares what an external agent provider supports at runtime."""

    model_config = ConfigDict(populate_by_name=True, frozen=True)

    provider_name: str = Field(
        ...,
        alias="providerName",
        description="Canonical provider identifier (e.g. 'omnigent', 'openclaw').",
    )
    supports_callbacks: bool = Field(
        False,
        alias="supportsCallbacks",
        description="Whether the provider reliably delivers completion callbacks.",
    )
    supports_cancel: bool = Field(
        True,
        alias="supportsCancel",
        description="Whether the provider accepts best-effort cancel requests.",
    )
    supports_result_fetch: bool = Field(
        True,
        alias="supportsResultFetch",
        description="Whether terminal results can be fetched after completion.",
    )
    supports_skills_on_demand_activation: bool = Field(
        False,
        alias="supportsSkillsOnDemandActivation",
        description=(
            "Whether the provider can receive live Skills On Demand activation "
            "refreshes during a run."
        ),
    )
    default_poll_hint_seconds: int = Field(
        15,
        alias="defaultPollHintSeconds",
        ge=1,
        description="Recommended initial polling interval in seconds.",
    )
    execution_style: ExternalExecutionStyle = Field(
        "polling",
        alias="executionStyle",
        description="polling: start/status/fetch loop; streaming_gateway: single execute activity.",
    )

def _apply_canonical_metadata(payload: dict[str, Any], metadata: dict[str, Any]) -> None:
    """Internal helper to map legacy provider fields into metadata."""
    for legacy_key, meta_key in _LEGACY_METADATA_MAP:
        # Only set metadata if the canonical key is not already present.
        # This ensures canonical fields (e.g., externalUrl) are not overwritten
        # by less-canonical fallbacks like "url".
        if legacy_key in payload and meta_key not in metadata:
            metadata[meta_key] = payload[legacy_key]

def build_canonical_start_handle(payload: dict[str, Any]) -> AgentRunHandle:
    """Build a canonical AgentRunHandle, safely mapping provider-specific top-level fields."""
    run_id = payload.get("run_id") or payload.get("runId") or payload.get("external_id")
    if not run_id:
        raise ValueError("External start handle payload is missing one of runId/run_id/external_id")

    raw_status = payload.get("status")
    kind = payload.get("agentKind") or payload.get("agent_kind")
    agent_id = payload.get("agentId") or payload.get("agent_id")
    started_at = payload.get("startedAt") or payload.get("started_at")
    
    if raw_status not in get_args(AgentRunState):
        raise_unsupported_status(str(raw_status), context=str(agent_id))
    
    metadata = dict(payload.get("metadata") or {})
    _apply_canonical_metadata(payload, metadata)

    return AgentRunHandle(
        runId=run_id,
        agentKind=kind,
        agentId=agent_id,
        status=raw_status,
        startedAt=started_at,
        metadata=metadata,
    )

def build_canonical_status(payload: dict[str, Any]) -> AgentRunStatus:
    """Build a canonical AgentRunStatus, safely mapping provider-specific top-level fields."""
    run_id = payload.get("run_id") or payload.get("runId") or payload.get("external_id")
    if not run_id:
        raise ValueError("External status payload is missing one of runId/run_id/external_id")
        
    kind = payload.get("agentKind") or payload.get("agent_kind")
    agent_id = payload.get("agentId") or payload.get("agent_id")
    raw_status = payload.get("status")
    
    if raw_status not in get_args(AgentRunState):
        raise_unsupported_status(str(raw_status), context=str(agent_id))

    metadata = dict(payload.get("metadata") or {})
    _apply_canonical_metadata(payload, metadata)

    return AgentRunStatus(
        runId=run_id,
        agentKind=kind,
        agentId=agent_id,
        status=raw_status,
        metadata=metadata,
    )

def build_canonical_result(payload: dict[str, Any]) -> AgentRunResult:
    """Build a canonical AgentRunResult payload, safely filtering top-level fields."""
    metadata = dict(payload.get("metadata") or {})
    _apply_canonical_metadata(payload, metadata)

    # Extract only known fields to avoid ValidationError from extra provider data
    known_keys = AgentRunResult.model_fields.keys() | {f.alias for f in AgentRunResult.model_fields.values() if f.alias}
    data = {k: v for k, v in payload.items() if k in known_keys}
    data["metadata"] = metadata
    return AgentRunResult(**data)

__all__ = [
    "DEFAULT_EXTERNAL_TIMEOUT_SECONDS",
    "DEFAULT_MANAGED_TIMEOUT_SECONDS",
    "DEFAULT_PROGRESS_EXTENSION_FACTOR",
    "DEFAULT_PROGRESS_STALL_SECONDS",
    "MAX_EXECUTION_BUDGET_SECONDS",
    "ExecutionBudget",
    "ExecutionBudgetVerdict",
    "evaluate_execution_budget",
    "resolve_execution_budget",
    "AgentExecutionRequest",
    "CanonicalTurnLineage",
    "OmnigentExecutionPlanBinding",
    "AgentKind",
    "ExternalExecutionStyle",
    "AgentRunHandle",
    "AgentRunResult",
    "RunObservabilityEvent",
    "LiveLogChunk",
    "AgentRunState",
    "AgentRunStatus",
    "FailureClass",
    "RuntimeCommandInvocation",
    "RuntimeCommandRenderMode",
    "RuntimeCommandRenderResult",
    "RuntimeCommandRenderStatus",
    "AuthVolumeRef",
    "CredentialMountRef",
    "ManagedAgentProviderProfile",
    "ManagedAgentRuntimeProfile",
    "ManagedRunRecord",
    "ManagedRuntimeProfile",
    "ManagedRuntimeWorkloadMode",
    "MANAGED_PROCESS_LOST_DURING_RECONCILIATION",
    "MoonMindOpsRuntime",
    "MoonMindOpsRuntimeOperation",
    "OmnigentHostLease",
    "OmnigentOAuthHostBinding",
    "ADMITTED_PROVIDER_CAPACITY_SCHEMA_V1",
    "ADMITTED_PROVIDER_CAPACITY_SCHEMA_V2",
    "AdmittedProviderCapacity",
    "AdmittedProviderProfileCapacity",
    "ProfileSelector",
    "ProviderModelEffortTier",
    "ProviderCapabilityDescriptor",
    "TERMINAL_AGENT_RUN_STATES",
    "WorkspaceMode",
    "is_terminal_agent_run_state",
    "validate_codex_oauth_profile_refs",
    "UnsupportedStatusError",
    "raise_unsupported_status",
    "build_canonical_start_handle",
    "build_canonical_status",
    "build_canonical_result",
    "moonmind_ops_runtime_contract",
    "resolve_managed_runtime_workload_mode",
]
