import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from temporalio import workflow, activity
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    TimeoutType,
    is_cancelled_exception,
)
from temporalio.exceptions import TimeoutError as TemporalTimeoutError
from temporalio.workflow import (
    ActivityCancellationType,
    ChildWorkflowCancellationType,
)
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from moonmind.utils.logging import redact_sensitive_text
    from moonmind.workflows.report_output import build_agent_report_bundle
    from moonmind.runtime_intent import (
        MODEL_SELECTION_KEYS,
        SELECTION_DERIVED_KEYS,
        merge_runtime_selection,
        model_selection_fields,
    )
    from pydantic import ValidationError
    from moonmind.omnigent.runtime_bindings import stable_binding_id
    from moonmind.omnigent.workspace_sources import replace_repository_workspace_source
    from moonmind.provider_profiles.ownership import (
        owned_profiles,
        owner_selector,
        requester_owner_id,
    )
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID

    from moonmind.schemas.agent_runtime_models import (
        AUTO_RUNTIME_SENTINEL,
        MANAGED_PROCESS_LOST_DURING_RECONCILIATION,
        AdmittedProviderCapacity,
        AdmittedProviderProfileCapacity,
        AgentAdmissionRecovery,
        AgentExecutionRequest,
        AgentRunHandle,
        AgentRunResult,
        DispatchPoolContextReceipt,
        AgentRunStatus as AgentRunStatusModel,
        ExecutionBudget,
        ExecutionBudgetContext,
        ExecutionBudgetExhausted,
        ExecutionBudgetVerdict,
        MANAGED_RUNTIME_PROFILE_TIER_POLICY_VERSION,
        ManagedSessionRunRecordUpdate,
        ProfileSelector,
        TERMINAL_AGENT_RUN_STATES,
        evaluate_execution_budget,
        resolve_execution_budget,
        _MAX_SUMMARY_CHARS,
    )
    from moonmind.schemas.managed_session_models import (
        CodexManagedSessionBinding,
        CodexManagedSessionSnapshot,
        CodexManagedSessionWorkflowInput,
        SendCodexManagedSessionTurnRequest,
        build_codex_managed_session_turn_environment,
        canonical_managed_session_runtime_id,
    )
    from moonmind.schemas.omnigent_session_models import (
        OMNIGENT_SESSION_FEATURE_GENERATION,
        OmnigentSessionAdmissionDecision,
        OmnigentSessionAdmissionRequest,
        OmnigentSessionSignal,
        OmnigentSessionWorkflowInput,
    )
    from moonmind.schemas.temporal_activity_models import (
        AgentRuntimeCancelInput,
        AgentRuntimeFetchResultInput,
        AgentRuntimeStatusInput,
        AgentRuntimeTerminalCheckpointInput,
        ExternalAgentRunInput,
    )
    from moonmind.schemas.temporal_payload_policy import compact_temporal_ref_metadata
    from moonmind.workflows.temporal.agent_result_payloads import (
        compact_agent_run_result_payload_for_workflow_history,
    )
    from moonmind.workflows.adapters.agent_adapter import AgentAdapter
    from moonmind.workflows.adapters.managed_agent_adapter import (
        ManagedAgentAdapter,
        ProfileResolutionError,
    )
    from moonmind.workflows.adapters.codex_session_adapter import (
        CodexSessionRunFailedError,
        CodexSessionAdapter,
    )
    from moonmind.workflows.adapters.external_adapter_registry import (
        build_default_registry,
    )
    from moonmind.workflows.adapters.base_external_agent_adapter import (
        BaseExternalAgentAdapter,
    )
    from moonmind.workflows.temporal.activity_catalog import (
        TemporalActivityRoute,
        WORKFLOW_FLEET,
        WORKFLOW_TASK_QUEUE,
        build_default_activity_catalog,
        get_workflow_child_task_queue,
        get_activity_task_queue,
        PUBLICATION_GIT_IDENTITY_FLEETS,
    )
    from moonmind.config.settings import settings
    from moonmind.schemas.agent_run_progress import (
        AGENT_RUN_PROGRESS_PATCH_ID,
        AGENT_RUN_PROGRESS_SIGNAL_NAME,
        build_progress_projection,
        child_source_generation,
        coerce_legacy_progress_triple,
    )
    from moonmind.workflows.temporal.workflows.provider_profile_manager import (
        workflow_id_for_runtime,
    )
    from moonmind.workflows.temporal.workflows.omnigent_session import (
        omnigent_session_workflow_id,
    )
    from moonmind.workflows.temporal.typed_execution import execute_typed_activity
    from moonmind.workflows.provider_failures import (
        build_provider_failure_event,
        classify_provider_failure,
        provider_error_requires_cooldown,
        provider_failure_event_from_metadata,
        provider_failure_event_requires_cooldown,
        resolve_provider_cooldown_seconds,
    )
    from moonmind.workflows.executions.runtime_capabilities import (
        resolve_runtime_execution_capabilities,
    )

TERMINAL_CONTRACT_CONTINUATION_PATCH_ID = "agent-run-terminal-contract-continuation-v1"
TERMINAL_CONTRACT_FRESH_PROCESS_CONTINUATION_PATCH_ID = (
    "agent-run-terminal-contract-fresh-process-continuation-v1"
)
TERMINAL_CONTRACT_CHECKPOINT_ON_FAILURE_PATCH_ID = (
    "agent-run-terminal-contract-checkpoint-on-failure-v1"
)
TERMINAL_CONTRACT_RUNTIME_FAILURE_AUTHORITY_PATCH_ID = (
    "agent-run-terminal-contract-runtime-failure-authority-v1"
)
MANAGED_PROCESS_LOSS_RECOVERY_PATCH_ID = (
    "agent-run-managed-process-loss-recovery-v1"
)
MANAGED_RUNTIME_PROFILE_TIER_POLICY_PATCH_ID = (
    "agent-run-managed-runtime-profile-tier-policy-v1"
)
CODEX_TURN_RUNTIME_SELECTION_PATCH_ID = (
    "agent-run-codex-turn-runtime-selection-v1"
)
PR_RESOLVER_OWNED_CONTINUATION_PATCH_ID = "agent-run-pr-resolver-owned-continuation-v1"
PR_RESOLVER_CONTINUATION_OBSERVABILITY_PATCH_ID = (
    "agent-run-pr-resolver-continuation-observability-v1"
)
RESOLVED_RUNTIME_DISPATCH_PATCH_ID = "agent-run-resolved-runtime-dispatch-v1"
PARENT_EXECUTION_ARTIFACT_HANDOFF_PATCH_ID = (
    "agent-run-parent-execution-artifact-handoff-v1"
)
TRUSTED_EXECUTION_ARTIFACT_HANDOFF_PATCH_ID = (
    "agent-run-trusted-execution-artifact-handoff-v1"
)
TEMPORAL_PARENT_ARTIFACT_HANDOFF_PATCH_ID = (
    "agent-run-temporal-parent-artifact-handoff-v1"
)
TERMINAL_EVIDENCE_CONTROL_QUEUE_PATCH_ID = (
    "agent-run-terminal-evidence-control-queue-v1"
)
OMNIGENT_ADMISSION_CONTROL_QUEUE_PATCH_ID = (
    "agent-run-omnigent-admission-control-queue-v1"
)
_MAX_TERMINAL_CONTRACT_CONTINUATIONS = 2
_MAX_MANAGED_PROCESS_LOSS_RECOVERIES = 1
_RETRYABLE_TERMINAL_CONTRACT_FAILURE_CODES = frozenset(
    {
        "INCOMPLETE_TERMINAL_CONTRACT",
        "INVALID_TERMINAL_EVIDENCE",
        "MALFORMED_TERMINAL_EVIDENCE",
        "STALE_TERMINAL_EVIDENCE",
        "missing_terminal_evidence",
        "SKILL_CONTINUATION_REQUIRED",
    }
)


def _terminal_contract_continuation_instruction(missing: list[str]) -> str:
    evidence = ", ".join(f"`{path}`" for path in missing)
    return (
        "The selected skill has not satisfied its terminal contract. "
        f"Missing required evidence: {evidence or 'valid terminal evidence'}. "
        "Resume the still-running work from durable state and do not declare "
        "completion until the terminal result contract is satisfied."
    )


def _terminal_contract_fresh_process_instruction(missing: list[str]) -> str:
    return (
        _terminal_contract_continuation_instruction(missing)
        + " The prior one-shot process exited, so continue in this replacement "
        "process using the existing authoritative workspace. Finish all work in "
        "this process; do not schedule a wake-up or other deferred callback."
    )


def _managed_process_loss_recovery_instruction() -> str:
    return (
        "The prior managed process was lost when its worker restarted before "
        "MoonMind received authoritative terminal evidence. Continue in this "
        "replacement process using the existing authoritative workspace. "
        "Inspect the workspace and remotely visible side effects first, and "
        "reuse completed work instead of duplicating it. Finish all remaining "
        "work in this process; do not schedule a wake-up or deferred callback."
    )

# Map canonical AgentRunState literals to workflow-usable status constants.
# Named RunStatus (not AgentRunStatus) to avoid shadowing the Pydantic model
# imported in activity code.
class RunStatus:
    queued = "queued"
    awaiting_slot = "awaiting_slot"
    launching = "launching"
    running = "running"
    awaiting_callback = "awaiting_callback"
    awaiting_feedback = "awaiting_feedback"
    completed = "completed"
    failed = "failed"
    cancelled = "canceled"
    timed_out = "timed_out"

_TERMINAL_RUN_STATUSES = frozenset(
    {RunStatus.completed, RunStatus.failed, RunStatus.cancelled, RunStatus.timed_out, "intervention_requested"}
)

_EXTERNAL_STATUS_TO_RUN_STATUS: dict[str, str] = {
    "queued": RunStatus.queued,
    "launching": RunStatus.launching,
    "running": RunStatus.running,
    "in_progress": RunStatus.running,
    "in-progress": RunStatus.running,
    "processing": RunStatus.running,
    "awaiting_callback": RunStatus.awaiting_callback,
    "awaiting_feedback": RunStatus.awaiting_feedback,
    "awaiting_approval": "awaiting_approval",
    "intervention_requested": "intervention_requested",
    "collecting_results": "collecting_results",
    "completed": RunStatus.completed,
    "success": RunStatus.completed,
    "done": RunStatus.completed,
    "resolved": RunStatus.completed,
    "finished": RunStatus.completed,
    "failed": RunStatus.failed,
    "error": RunStatus.failed,
    "errored": RunStatus.failed,
    "cancelled": RunStatus.cancelled,
    "canceled": RunStatus.cancelled,
    "timed_out": RunStatus.timed_out,
    "timeout": RunStatus.timed_out,
    "timed-out": RunStatus.timed_out,
    "unknown": RunStatus.awaiting_callback,
}

def _setdefault_compact_ref_metadata(
    metadata: dict[str, Any],
    field_name: str,
    value: Any,
) -> None:
    for key, compact_value in compact_temporal_ref_metadata(field_name, value).items():
        metadata.setdefault(key, compact_value)


_CALLBACK_KEY_SAFE_PATTERN = re.compile(r"[^A-Za-z0-9_.-]+")

STREAMING_EXTERNAL_HEARTBEAT_TIMEOUT = timedelta(seconds=120)
OMNIGENT_PROFILE_BOUND_EXECUTION_PATCH_ID = (
    "agent-run-omnigent-profile-bound-execution-v1"
)
# MoonLadderStudios/MoonMind#4226: Temporal activity retries each receive a
# fresh StartToClose, so a second attempt on the same session must not get a
# fresh 6h budget. The workflow owns the retry with the remaining
# ScheduleToClose budget instead of relying on server-side retries.
OMNIGENT_PROFILE_BOUND_REMAINING_BUDGET_PATCH_ID = (
    "agent-run-omnigent-profile-bound-remaining-budget-v1"
)
OMNIGENT_PROFILE_BOUND_RECONCILIATION_PATCH_ID = (
    "agent-run-omnigent-profile-bound-reconciliation-v1"
)
OMNIGENT_PROFILE_BOUND_CANCEL_NO_RETRY_PATCH_ID = (
    "agent-run-omnigent-profile-bound-cancel-no-retry-v1"
)
LOGICAL_STEP_EXECUTION_BUDGET_PATCH_ID = "agent-run-logical-step-budget-v1"
FINAL_PROGRESS_RECONCILIATION_PATCH_ID = "agent-run-final-progress-reconciliation-v1"
# The canonical delivery boundary parks these provider observations as
# delivery_unknown. Remaining time cannot authorize another delivery of that
# command; preserve the original failure for its reconciliation owner. These
# are the exception types retained by Temporal's failure converter.
_OMNIGENT_RECONCILIATION_REQUIRED_ERROR_TYPES = frozenset(
    {
        "OmnigentSessionStillRunningError",
        "_MarkedTurnStalledError",
        "OmnigentSameSessionContinuationRequired",
    }
)
#: Minimum per-attempt execution budget for a profile-bound retry (seconds).
PROFILE_BOUND_RETRY_MINIMUM_SECONDS = 60


def profile_bound_retry_start_to_close_seconds(
    *,
    first_stc_seconds: int,
    elapsed_seconds: float,
    minimum_seconds: int = PROFILE_BOUND_RETRY_MINIMUM_SECONDS,
) -> int | None:
    """Return the StartToClose budget for the second profile-bound attempt.

    MoonLadderStudios/MoonMind#4226: the retry inherits the parent's
    remaining ScheduleToClose budget instead of a fresh full window, so a
    dead first attempt cannot cost another full 6h. The result is clamped
    to at least ``minimum_seconds`` while budget remains. When the first
    attempt already consumed the whole budget (``remaining <= 0``), this
    returns ``None`` so the caller propagates the original failure instead
    of launching a probe after the lane's execution authority expired.
    """

    try:
        first = int(first_stc_seconds)
    except (TypeError, ValueError):
        first = int(minimum_seconds)
    try:
        elapsed = float(elapsed_seconds)
    except (TypeError, ValueError):
        elapsed = 0.0
    if elapsed < 0:
        elapsed = 0.0
    remaining = first - int(elapsed)
    if remaining <= 0:
        return None
    return max(int(minimum_seconds), remaining)
OMNIGENT_SESSION_SUPERVISOR_PATCH_ID = (
    "agent-run-omnigent-session-supervisor-v1"
)
OMNIGENT_SESSION_ADMISSION_PATCH_ID = (
    "agent-run-omnigent-session-admission-v1"
)
OMNIGENT_COMPACT_RESOLVE_INTENT_PATCH_ID = (
    "agent-run-omnigent-compact-resolve-intent-v1"
)
OMNIGENT_COMPACT_WORKSPACE_CHECKPOINT_PATCH_ID = (
    "agent-run-omnigent-compact-workspace-checkpoint-v1"
)
OMNIGENT_EXECUTION_PLAN_ADMISSION_PATCH_ID = (
    "agent-run-omnigent-execution-plan-admission-v1"
)
# MoonLadderStudios/MoonMind#3878 invariant 6: Provider Profile and generic-host
# capacity are admitted as durable workflow state before the long Omnigent
# execution Activity starts, so queued work occupies no execution slot.
OMNIGENT_PRE_ACTIVITY_CAPACITY_ADMISSION_PATCH_ID = (
    "agent-run-omnigent-pre-activity-capacity-admission-v1"
)
AGENT_RUN_ISSUE_CLAIM_DURABLE_CAPACITY_WAIT_PATCH_ID = (
    "agent-run-issue-claim-durable-capacity-wait-v1"
)
OMNIGENT_DURABLE_CAPACITY_OBSERVATION_PATCH_ID = (
    "agent-run-omnigent-durable-capacity-observation-v1"
)
CODEX_PRE_ACTIVITY_CAPACITY_ADMISSION_PATCH_ID = (
    "agent-run-codex-pre-activity-capacity-admission-v1"
)
CODEX_EXECUTION_HANDOFF_RECOVERY_PATCH_ID = (
    "agent-run-codex-execution-handoff-recovery-v1"
)
OMNIGENT_CAPACITY_PAYLOAD_PREFLIGHT_PATCH_ID = (
    "agent-run-omnigent-capacity-payload-preflight-v1"
)
# Keep the complete request, including duplicated admission identities, well
# below Temporal's transport ceiling. Large context belongs in artifact refs.
OMNIGENT_EXECUTION_HANDOFF_MAX_BYTES = 64 * 1024
# MoonLadderStudios/MoonMind#3880 requirement 4: an advertised pre-Activity
# admission path must not silently restore Activity-side queueing, so a plan
# that names the Activity as its capacity owner is rejected before execution.
# Histories recorded under #3878 already scheduled their Activity-owned
# execution under the marker above, and the issue keeps that classified
# compatibility acquisition, so the rejection needs its own marker.
OMNIGENT_MULTI_PROFILE_ADMISSION_REJECTION_PATCH_ID = (
    "agent-run-omnigent-multi-profile-admission-rejection-v1"
)
# MoonLadderStudios/MoonMind#3878: a plan-bound generic Omnigent run holds
# workflow-owned provider capacity, so its structured 429 must reach the same
# ProviderProfileManager ledger the managed path reports to. Without this the
# lease is released and the profile stays at full effective capacity.
OMNIGENT_PROVIDER_COOLDOWN_REPORT_PATCH_ID = (
    "agent-run-omnigent-provider-cooldown-report-v1"
)
OMNIGENT_COOLDOWN_BEFORE_RELEASE_PATCH_ID = "omnigent-cooldown-before-release-v1"
MANAGED_STATUS_ACTIVITY_PATCH_ID = "agent-run-managed-status-activity-v1"
MANAGED_STATUS_ROLLOUT_TOLERANCE_PATCH_ID = (
    "agent-run-managed-status-rollout-tolerance-v1"
)
PROVIDER_PROFILE_MANAGER_ID_PATCH = "provider-profile-manager-id-v1"
# New progress payload and grant-time command ordering must not alter retained histories.
AGENT_RUN_GRANTED_PROFILE_PROGRESS_PATCH_ID = "agent-run-granted-profile-progress-v1"
AGENT_RUN_PROFILE_GRANT_HOST_WAIT_PATCH_ID = "agent-run-profile-grant-host-wait-v1"
MANAGED_TASK_WORKFLOW_BINDING_PATCH_ID = "agent-run-managed-task-workflow-binding-v1"
MANAGED_SESSION_FETCH_RESULT_ACTIVITY_PATCH_ID = (
    "agent-run-managed-session-fetch-result-activity-v1"
)
TERMINAL_CHECKPOINT_PUBLICATION_PATCH_ID = (
    "agent-run-terminal-checkpoint-publication-v1"
)
OPTIONAL_REPORT_RECOVERY_PATCH_ID = "agent-run-optional-report-recovery-v1"
STORY_BREAKDOWN_ARTIFACT_HANDOFF_PATCH_ID = (
    "agent-run-story-breakdown-artifact-handoff-v1"
)
MANAGED_SESSION_PREPARE_TURN_INSTRUCTIONS_ACTIVITY_PATCH_ID = (
    "agent-run-managed-session-prepare-turn-instructions-activity-v1"
)
MANAGED_SESSION_DEFER_TURN_INSTRUCTIONS_UNTIL_LAUNCH_PATCH_ID = (
    "agent-run-managed-session-defer-turn-instructions-until-launch-v1"
)
PR_RESOLVER_PAYLOAD_SKILL_DETECTION_PATCH_ID = (
    "agent-run-pr-resolver-payload-skill-detection-v1"
)
PR_RESOLVER_MERGE_GATE_OWNERSHIP_PATCH_ID = (
    "agent-run-pr-resolver-merge-gate-ownership-v1"
)
MANAGER_SLOT_WAIT_INSPECTION_PATCH_ID = "agent-run-slot-wait-manager-inspection-v1"
PRESERVE_DURABLE_SLOT_REQUEST_ON_AMBIGUOUS_INSPECTION_PATCH_ID = (
    "agent-run-preserve-slot-request-on-ambiguous-inspection-v1"
)
NON_DESTRUCTIVE_SLOT_WAIT_RECOVERY_PATCH_ID = (
    "agent-run-non-destructive-slot-wait-recovery-v1"
)
ACCURATE_SLOT_WAIT_REASON_PATCH_ID = "agent-run-accurate-slot-wait-reason-v1"
SLOT_WAIT_INSPECTION_CANCELLATION_PATCH_ID = "agent-run-slot-wait-inspection-cancellation-v1"
SLOT_HANDOFF_PATCH_ID = "agent-run-slot-handoff-v1"
SYNC_PROFILES_BEFORE_SLOT_REQUEST_PATCH_ID = (
    "agent-run-sync-profiles-before-slot-request-v1"
)
PIN_PROVIDER_PROFILE_BEFORE_SLOT_REQUEST_PATCH_ID = (
    "agent-run-pin-provider-profile-before-slot-request-v1"
)
STICKY_PINNED_PROFILE_COOLDOWN_RETRY_PATCH_ID = (
    "agent-run-sticky-pinned-profile-cooldown-retry-v1"
)
RUNTIME_SELECTION_PROFILE_CLEAR_PATCH_ID = (
    "agent-run-runtime-selection-profile-clear-v1"
)
RUNTIME_SELECTION_SESSION_REBIND_PATCH_ID = (
    "agent-run-runtime-selection-session-rebind-v1"
)
AWAITING_SLOT_RUNTIME_PROFILE_EDIT_PATCH_ID = (
    "agent-run-awaiting-slot-runtime-profile-edit-v1"
)
CANONICAL_WAITING_STATE_PATCH_ID = "agent-run-canonical-waiting-state-v1"
# Versions the slot-acquired parent-signal routing. In-flight histories that
# recorded ``AGENT_RUN_PROGRESS_PATCH_ID`` during the preceding
# ``awaiting_slot`` emission recorded a direct legacy ``child_state_changed``
# signal at slot acquisition (the routed helper came later). Replaying such
# a history through the routed helper would emit ``agent_run_progress``
# instead and Temporal would reject the workflow task as nondeterministic,
# so only histories carrying this fresh marker take the routed path.
AGENT_RUN_SLOT_ACQUIRED_PROGRESS_PATCH_ID = (
    "agent-run-slot-acquired-progress-v1"
)
AGENT_RUN_RESILIENCY_POLICY_PATCH_ID = "agent-run-resiliency-policy-v1"
AGENT_RUN_CLAUDE_NO_PROGRESS_POLICY_PATCH_ID = (
    "agent-run-claude-code-no-progress-policy-v2"
)
# Prefer the canonical structured provider failure event (retry_after_seconds /
# reset_at / quota_scope / provider_error_class) when deciding profile cooldowns,
# falling back to text-marker classification only when the structured fields are
# absent. Gated so in-flight runs keep their recorded marker-based decision.
AGENT_RUN_STRUCTURED_PROVIDER_FAILURE_PATCH_ID = (
    "agent-run-structured-provider-failure-cooldown-v1"
)
AGENT_RUN_PROVIDER_COOLDOWN_EXPONENTIAL_BACKOFF_PATCH_ID = (
    "agent-run-provider-cooldown-exponential-backoff-v1"
)
AGENT_RUN_PROVIDER_COOLDOWN_RETRY_BUDGET_PATCH_ID = (
    "agent-run-provider-cooldown-retry-budget-v1"
)
AGENT_RUN_SELECTED_MODEL_CAPACITY_RETRY_PATCH_ID = (
    "agent-run-selected-model-capacity-retry-v1"
)
AGENT_RUN_SELECTED_POOL_SHARED_PLAN_PATCH_ID = "agent-run-selected-pool-shared-plan-v1"
AGENT_RUN_SELECTED_FIXED_SHARED_PLAN_PATCH_ID = "agent-run-selected-fixed-shared-plan-v1"
AGENT_RUN_UNTRANSLATED_SHARED_CONTEXT_PATCH_ID = "agent-run-untranslated-shared-context-v1"
AGENT_RUN_POOL_PARENT_HANDOFF_PATCH_ID = "agent-run-pool-parent-handoff-v1"
AGENT_RUN_POOL_CONTEXT_RECEIPT_PATCH_ID = "agent-run-pool-context-receipt-v1"
AGENT_RUN_POOL_CANONICAL_WORKSPACE_HANDOFF_PATCH_ID = "agent-run-pool-canonical-workspace-handoff-v1"
AGENT_RUN_SHARED_POOL_STEP_RETRY_PATCH_ID = "agent-run-shared-pool-step-retry-v1"
AGENT_RUN_POOL_CHECKPOINT_SOURCE_PATCH_ID = "agent-run-pool-checkpoint-source-v1"
AGENT_RUN_CANONICAL_REPOSITORY_WORKSPACE_PATCH_ID = (
    "agent-run-canonical-repository-workspace-handoff-v1"
)
AGENT_RUN_PINNED_REPOSITORY_WORKSPACE_PATCH_ID = (
    "agent-run-pinned-repository-workspace-handoff-v1"
)
AGENT_RUN_MANAGED_NO_PROGRESS_RECONCILIATION_PATCH_ID = (
    "agent-run-managed-no-progress-reconciliation-v1"
)
AGENT_RUN_MANAGED_NO_PROGRESS_CANCEL_FETCH_PATCH_ID = (
    "agent-run-managed-no-progress-cancel-fetch-v1"
)
# Cancellation that lands mid-Activity arrives as ActivityError with a
# CancelledError cause. Histories recorded before this marker sent it to the
# generic failure handler, which released capacity but never stopped the
# launched runtime.
AGENT_RUN_WRAPPED_CANCELLATION_CLEANUP_PATCH_ID = (
    "agent-run-wrapped-cancellation-cleanup-v1"
)
AGENT_RUN_MANAGED_NO_PROGRESS_EXPIRY_RECOVERY_PATCH_ID = (
    "agent-run-managed-no-progress-expiry-recovery-v1"
)
AGENT_RUN_MANAGED_RESULT_FETCH_BUDGET_PATCH_ID = (
    "agent-run-managed-result-fetch-budget-v1"
)
# Publishes the workflow's effective execution budget into the launch request's
# ``timeoutPolicy`` so the managed process supervisor enforces the same deadline
# (MoonLadderStudios/MoonMind#3685 review). In-flight runs started before this
# patch keep the launch payload they already dispatched.
AGENT_RUN_SHARED_EXECUTION_BUDGET_PATCH_ID = (
    "agent-run-shared-execution-budget-v1"
)
# Makes the execution budget progress-aware. Elapsed wall-clock alone is not
# evidence that a run is stuck: a one-shot runtime such as ``claude -p`` emits
# nothing until its turn completes, so the flat budget terminated runs that were
# actively working — MoonLadderStudios/MoonMind#3771 discarded an hour of
# uncommitted work from a run that wrote files three seconds before the kill, and
# reported it as "no observable progress". With this patch the base budget only
# ends a run whose observed progress has gone stale; a progressing run continues
# to the budget's hard ceiling. In-flight runs keep the flat deadline they were
# started with so their recorded decisions replay unchanged.
AGENT_RUN_PROGRESS_AWARE_EXECUTION_BUDGET_PATCH_ID = (
    "agent-run-progress-aware-execution-budget-v1"
)
MANAGED_SESSION_START_AFTER_SLOT_PATCH_ID = (
    "agent-run-managed-session-start-after-slot-v1"
)
AGENT_RUN_WORKFLOW_CHILD_TASK_QUEUE_V2_PATCH = (
    "agent-run-workflow-child-task-queue-v2"
)
# Enforce the agent-run execution budget at the workflow boundary for the
# managed-session (codex) turn. The codex turn runs as a single long-blocking
# ``agent_runtime.send_turn`` activity, so while the workflow is parked on that
# await it cannot run its own elapsed/no-progress checks; it relies solely on
# the activity's server-side ScheduleToClose timeout. When that timer is not
# enforced promptly a stuck turn can run far past its budget before failing.
# This patch races the turn against a deterministic workflow timer so a stuck
# or parked turn is aborted at its budget and reported with a real summary.
MANAGED_SESSION_TURN_DEADLINE_PATCH_ID = (
    "agent-run-managed-session-turn-deadline-v1"
)
MANAGED_SESSION_PR_PUBLISH_BASE_BRANCH_PATCH_ID = (
    "agent-run-managed-session-pr-publish-base-branch-v1"
)
MANAGED_SESSION_BRIDGE_EVENTS_ACTIVITY_PATCH_ID = (
    "agent-run-managed-session-bridge-events-activity-v1"
)
MANAGED_SESSION_REPLACE_ON_LOCATOR_MISMATCH_PATCH_ID = (
    "agent-run-managed-session-replace-on-locator-mismatch-v1"
)
# Managed-session run records are saved by an Activity rather than written from
# workflow code. Histories recorded before then carry no save Activity, so
# replay skips it. Terminal saves have their own marker so a run already in
# flight across the cutover still records its outcome.
MANAGED_SESSION_RUN_RECORD_ACTIVITY_PATCH_ID = (
    "agent-run-managed-session-run-record-activity-v1"
)
MANAGED_SESSION_TERMINAL_RUN_RECORD_ACTIVITY_PATCH_ID = (
    "agent-run-managed-session-terminal-run-record-activity-v1"
)

# Module-level activity catalog — deterministic, safe for Temporal replay.
# Mirrors the pattern used by MoonMind.UserWorkflow (run.py:50).
DEFAULT_ACTIVITY_CATALOG = build_default_activity_catalog()

# How long to wait for a slot_assigned signal before inspecting manager health
# and performing bounded, non-destructive recovery.
_SLOT_WAIT_TIMEOUT_SECONDS = 120
_SLOT_WAIT_MAX_RECOVERY_ATTEMPTS = 3
# Bound on how long the Omnigent plane waits for Provider Profile capacity as
# durable workflow state before it reports an actionable readiness failure.
# The wait itself costs no Activity slot, so this ceiling exists to keep a
# permanently misconfigured deployment from queueing forever, not to bound a
# healthy queue.
_OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS = 86400
# How long the workflow sleeps between generic-host capacity re-checks when the
# activity does not supply its own window.
_OMNIGENT_HOST_CAPACITY_RETRY_SECONDS = 30
# MoonLadderStudios/MoonMind#3880: typed platform codes that mean "the capacity
# this run was admitted for is no longer usable", not "this work failed". Each
# one is recoverable by returning to durable waiting under the same workflow
# owner: the ticket is re-admitted, no provider capacity is leaked, and the
# idempotent host lease means no duplicate host is created.
_OMNIGENT_CAPACITY_REQUEUE_CODES = {
    # The host slot observed at pre-admission was taken before allocation.
    "OMNIGENT_HOST_CAPACITY_UNAVAILABLE": "generic host capacity",
    # The admitted provider lease no longer inspects as live and matching.
    "OMNIGENT_PROVIDER_LEASE_UNAVAILABLE": "Provider Profile capacity",
    # Provider credentials rotated while this run queued.
    "OMNIGENT_CREDENTIAL_GENERATION_FENCED": "rotated Provider Profile credentials",
}
# Requeueing is a bounded steer, not an unbounded retry loop: capacity that is
# still unusable after this many deliberate re-admissions is reported.
_MAX_OMNIGENT_CAPACITY_REQUEUE_ATTEMPTS = 3
# MoonLadderStudios/MoonMind#3880 requirement 7: the hand-off from "capacity
# admitted" to "an execution worker picked this up" is queue time, not
# execution time. Temporal's StartToClose already excludes it, but
# ScheduleToClose does not — so a ScheduleToClose equal to the execution budget
# silently charges worker-queue wait to the run's own execution window, and a
# busy fleet turns into spurious timeouts. This allowance bounds the hand-off
# separately instead.
_OMNIGENT_EXECUTION_HANDOFF_SECONDS = 900
_DEFAULT_NO_PROGRESS_TIMEOUT_SECONDS = 1800
_CLAUDE_CODE_NO_PROGRESS_TIMEOUT_SECONDS = 2400
_CLAUDE_CODE_NO_PROGRESS_GRACE_SECONDS = 900
_DEFAULT_MANAGED_429_RETRY_DELAY_SECONDS = 900
_MAX_PROVIDER_COOLDOWN_BACKOFF_SECONDS = 3600
_MAX_PROVIDER_COOLDOWN_RETRY_ATTEMPTS = 3
_MANAGED_RUNTIME_STORE_ROOT = os.environ.get(
    "MOONMIND_AGENT_RUNTIME_STORE", "/work/agent_jobs"
)
_DEFAULT_SESSION_IMAGE_REF = os.environ.get(
    "WORKFLOW_JOB_IMAGE",
    "ghcr.io/moonladderstudios/moonmind:latest",
)
_SLOT_HANDOFF_TTL_SECONDS = 10
# Floor for the workflow-side managed-session turn deadline so a nearly-exhausted
# budget still gives the turn a usable, non-zero window before being aborted.
_MIN_MANAGED_TURN_DEADLINE_SECONDS = 60

def _request_selected_skill(
    request: AgentExecutionRequest,
    *,
    include_payload_contract: bool = True,
) -> str | None:
    """Return the selected agent skill recorded in request metadata, if present."""

    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    metadata = parameters.get("metadata")
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    moonmind = metadata_map.get("moonmind")
    moonmind_map = moonmind if isinstance(moonmind, Mapping) else {}
    selected_skill = str(
        moonmind_map.get("selectedSkill")
        or metadata_map.get("selectedSkill")
        or ""
    ).strip()
    if selected_skill:
        return selected_skill
    if not include_payload_contract:
        return None

    direct_skill = str(
        parameters.get("targetSkill")
        or parameters.get("target_skill")
        or parameters.get("skillId")
        or parameters.get("skill")
        or ""
    ).strip()
    if direct_skill:
        return direct_skill

    task_payload = parameters.get("task")
    task = task_payload if isinstance(task_payload, Mapping) else {}
    skill_payload = task.get("skill")
    skill = skill_payload if isinstance(skill_payload, Mapping) else {}
    skill_id = str(skill.get("id") or skill.get("name") or "").strip()
    if skill_id:
        return skill_id

    tool_payload = task.get("tool")
    tool = tool_payload if isinstance(tool_payload, Mapping) else {}
    tool_type = str(tool.get("type") or tool.get("kind") or "").strip()
    if tool_type and tool_type != "skill":
        return None
    tool_name = str(tool.get("name") or tool.get("id") or "").strip()
    return tool_name or None

def _request_pr_resolver_merge_gate_owned(
    request: AgentExecutionRequest,
) -> bool:
    """Return whether a pr-resolver request carries a merge-automation gate owner."""

    parameters = request.parameters if isinstance(request.parameters, Mapping) else {}
    merge_gate = parameters.get("mergeGate")
    if not isinstance(merge_gate, Mapping):
        merge_gate = parameters.get("merge_gate")
    if not isinstance(merge_gate, Mapping):
        return False
    parent_workflow_id = str(
        merge_gate.get("parentWorkflowId")
        or merge_gate.get("parent_workflow_id")
        or ""
    ).strip()
    return bool(parent_workflow_id)

def _request_step_ledger_context(
    request: AgentExecutionRequest,
) -> dict[str, Any] | None:
    """Return compact step-ledger context carried from the parent workflow."""

    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    metadata = parameters.get("metadata")
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    moonmind = metadata_map.get("moonmind")
    moonmind_map = moonmind if isinstance(moonmind, Mapping) else {}
    raw_context = moonmind_map.get("stepLedger")
    if not isinstance(raw_context, Mapping):
        return None

    logical_step_id = str(raw_context.get("logicalStepId") or "").strip()
    if not logical_step_id:
        return None

    context: dict[str, Any] = {"logicalStepId": logical_step_id}
    attempt = raw_context.get("attempt")
    if isinstance(attempt, (int, float)) and not isinstance(attempt, bool):
        context["attempt"] = int(attempt)
    scope = str(raw_context.get("scope") or "").strip()
    if scope:
        context["scope"] = scope
    return context

def _request_reserves_slot_for_immediate_followup(
    request: AgentExecutionRequest,
) -> bool:
    """Return whether a successful run should reserve its slot for next step."""

    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    metadata = parameters.get("metadata")
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    moonmind = metadata_map.get("moonmind")
    moonmind_map = moonmind if isinstance(moonmind, Mapping) else {}
    continuity = moonmind_map.get("slotContinuity")
    continuity_map = continuity if isinstance(continuity, Mapping) else {}
    return bool(continuity_map.get("reserveForImmediateFollowup"))

def _normalize_agent_runtime_id(agent_id: str) -> str:
    """Normalize runtime identifiers for managed runtime routing."""

    return str(agent_id).strip().lower().replace("-", "_")


def _coerce_fencing_generation(value: object) -> int | None:
    """Coerce a slot-assignment fencing generation, or ``None`` when absent.

    A missing generation means the grant predates fenced assignments and the
    release stays legacy unfenced. A present but malformed generation is also
    ``None`` here: quoting an invalid value back would be refused as stale,
    which would leak the slot, while omitting it preserves the exact legacy
    release the manager honours.
    """

    if value is None:
        return None
    try:
        generation = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return generation if generation > 0 else None

def _legacy_manager_workflow_id(runtime_id: str) -> str:
    # Preserve legacy workflow IDs for in-flight histories. New executions use
    # provider-profile-manager IDs once the replay patch is active.
    return f"auth-profile-manager:{runtime_id}"

@activity.defn(name="integration.resolve_adapter_metadata")
async def resolve_adapter_metadata(agent_id: str) -> dict:
    """Validate adapter and return execution metadata in one hop.

    All non-deterministic work (reading env vars, dynamic imports) runs
    here rather than in the workflow so that replays remain deterministic.

    Returns ``{"agent_id": ..., "execution_style": ...}`` on success;
    raises if no adapter is registered for *agent_id*.
    """
    resolved_agent_id = str(agent_id).strip().lower()
    try:
        resolve_runtime_execution_capabilities(resolved_agent_id)
    except ValueError as exc:
        raise ApplicationError(str(exc), non_retryable=True) from exc
    registry = build_default_registry()
    adapter = registry.create(resolved_agent_id)
    execution_style = "polling"
    supports_callbacks = False
    if isinstance(adapter, BaseExternalAgentAdapter):
        capability = adapter.provider_capability
        execution_style = capability.execution_style
        supports_callbacks = capability.supports_callbacks

    from moonmind.config.settings import settings

    return {
        "agent_id": resolved_agent_id,
        "execution_style": execution_style,
        "supports_callbacks": supports_callbacks,
        "callback_base_url": settings.integration_callbacks.base_url,
    }

# --- In-flight compatibility shims (spec #285) ---
# These activities were superseded by resolve_adapter_metadata but must remain
# registered so that in-flight workflow histories do not fail with NotFoundError.

@activity.defn(name="integration.get_activity_route")
async def get_activity_route(activity_name: str) -> dict:
    import dataclasses
    from moonmind.workflows.temporal.activity_catalog import build_default_activity_catalog
    catalog = build_default_activity_catalog()
    route = catalog.resolve_activity(activity_name)
    return dataclasses.asdict(route)

@activity.defn(name="integration.resolve_external_adapter")
async def resolve_external_adapter(agent_id: str) -> str:
    registry = build_default_registry()
    registry.create(agent_id)
    return agent_id

@activity.defn(name="integration.external_adapter_execution_style")
async def external_adapter_execution_style(agent_id: str) -> str:
    registry = build_default_registry()
    adapter = registry.create(agent_id)
    if isinstance(adapter, BaseExternalAgentAdapter):
        return adapter.provider_capability.execution_style
    return "polling"

CANONICAL_WAITING_REASONS = (
    "awaiting_provider_capacity",
    "awaiting_provider_validation",
    "awaiting_profile_maintenance",
    "provider_cooldown",
    "awaiting_host_capacity",
    "awaiting_host_launch_permit",
    "awaiting_execution_worker",
    "cleanup_pending",
)


def canonical_waiting_reason(
    reason: str,
    *,
    queue_position: int | None = None,
    cooldown_until: str | None = None,
) -> str:
    """Map internal wait state to one bounded product reason.

    Emits only the canonical reason plus optional safe observation fragments
    (numeric queue position from an ordered snapshot, authoritative cooldown
    deadline). No lease, host, session, credential, repository, or Docker
    identity ever enters the parent progress payload; terminal outcome
    remains owned by child completion and AgentRunResult.
    """
    normalized = str(reason or "").strip()
    if normalized not in CANONICAL_WAITING_REASONS:
        normalized = "awaiting_provider_capacity"
    fragments = ""
    if isinstance(queue_position, int) and queue_position > 0:
        fragments += f"; queue_position={queue_position}"
    deadline = str(cooldown_until or "").strip()
    if deadline and len(deadline) <= 64 and not any(
        ch.isspace() or ch in ";," for ch in deadline
    ):
        fragments += f"; cooldown_until={deadline}"
    return f"{normalized}{fragments}"


def build_provider_wait_identity(
    *,
    runtime_id: str,
    requester_workflow_id: str,
    profile_ref: str,
) -> str:
    """Return a stable, secret-free wait identity for one waiter.

    MoonLadderStudios/MoonMind#1130: repeated identical observations must not
    append timeline events. The identity binds the requesting workflow to its
    selected profile/scope so cross-attempt or late observations cannot
    retarget the displayed profile. Only safe routing ids enter the identity.
    """

    runtime = str(runtime_id or "").strip()
    requester = str(requester_workflow_id or "").strip()
    profile = str(profile_ref or "").strip()
    return f"provider-wait:{runtime}:{requester}:{profile}"


def next_provider_wait_transition(
    *,
    previous: Mapping[str, Any] | None,
    wait_id: str,
    revision: int | None,
    reason: str,
    cooldown_until: str | None = None,
    queue_position: int | None = None,
    queue_ordered: bool | None = None,
    queue_fresh: bool | None = None,
    next_check: str | None = None,
    terminal: bool = False,
    canceled: bool = False,
    granted: bool = False,
) -> dict[str, Any] | None:
    """Decide whether one wait observation appends a timeline transition.

    MoonLadderStudios/MoonMind#1130: emit changes, not polling noise. Returns
    None when nothing should be appended. A new current snapshot never
    reopens completed work, retargets another wait identity, or reorders on
    a stale revision. Callers own persistence through the existing
    timeline/progress pipeline; this helper creates no store. The
    authoritative ``queue_ordered``/``queue_fresh`` flags travel with the
    transition so the detail layer never has to infer them from fragment
    presence; ``next_check`` travels only when an authoritative deadline is
    observed (never invented here). Missing flags from histories recorded
    before they existed stay None (unknown), never fabricated.
    """

    wait_id = str(wait_id or "").strip()
    if not wait_id:
        return None
    normalized_reason = str(reason or "").strip() or "awaiting_provider_capacity"
    normalized_cooldown = str(cooldown_until or "").strip() or None
    normalized_queue = queue_position if isinstance(queue_position, int) and queue_position > 0 else None
    normalized_ordered = (
        bool(queue_ordered) if queue_ordered is not None else None
    )
    normalized_fresh = bool(queue_fresh) if queue_fresh is not None else None
    normalized_next_check = str(next_check or "").strip() or None
    normalized_revision = revision if isinstance(revision, int) and revision >= 0 else None
    if previous is not None and not isinstance(previous, Mapping):
        previous = None
    if previous is not None and previous.get("completed") is True:
        # Completed work stays completed; late observations are auxiliary.
        return None
    if previous is not None:
        previous_id = str(previous.get("wait_id") or "").strip()
        if previous_id and previous_id != wait_id:
            return None
        previous_revision = previous.get("revision")
        if (
            isinstance(previous_revision, int)
            and normalized_revision is not None
            and normalized_revision < previous_revision
        ):
            return None
        if (
            previous.get("reason") == normalized_reason
            and (previous.get("cooldown_until") or None) == normalized_cooldown
            and (previous.get("queue_position") or None) == normalized_queue
            and (previous.get("queue_ordered")
                 if isinstance(previous.get("queue_ordered"), bool)
                 else None) == normalized_ordered
            and (previous.get("queue_fresh")
                 if isinstance(previous.get("queue_fresh"), bool)
                 else None) == normalized_fresh
            and (previous.get("next_check") or None) == normalized_next_check
            and previous.get("canceled", False) is False
            and not granted
            and not canceled
            and not terminal
        ):
            return None
    if canceled:
        transition: str = "cancellation"
    elif granted or terminal:
        transition = "grant_resume"
    elif previous is None:
        transition = "wait_entered"
    elif (previous.get("reason") if previous else None) != normalized_reason:
        transition = "reason_changed"
    elif (previous.get("cooldown_until") if previous else None) != normalized_cooldown:
        transition = "deadline_extended"
    elif (previous.get("queue_position") if previous else None) != normalized_queue:
        transition = "reason_changed"
    elif (previous.get("queue_ordered") if previous else None) != normalized_ordered or (
        previous.get("queue_fresh") if previous else None
    ) != normalized_fresh:
        transition = "reason_changed"
    elif (previous.get("next_check") if previous else None) != normalized_next_check:
        transition = "deadline_extended"
    else:
        transition = "wait_entered"
    return {
        "wait_id": wait_id,
        "revision": normalized_revision,
        "reason": normalized_reason,
        "cooldown_until": normalized_cooldown,
        "queue_position": normalized_queue,
        "queue_ordered": normalized_ordered,
        "queue_fresh": normalized_fresh,
        "next_check": normalized_next_check,
        "transition": transition,
    }


def format_provider_wait_timing(
    *,
    queue_position: int | None = None,
    queue_ordered: bool = False,
    queue_fresh: bool = False,
    cooldown_until: str | None = None,
    next_check: str | None = None,
) -> dict[str, str | None]:
    """Render honest wait timing labels without implying an ETA.

    MoonLadderStudios/MoonMind#1130: queue position appears only from a
    meaningful ordered scoped snapshot; cooldown renders only an
    authoritative deadline when present; next-check timing is labeled as
    such, never promised start time. Zero/missing deadlines never mean
    immediate admission.
    """

    queue_label: str | None = None
    if (
        queue_ordered
        and queue_fresh
        and isinstance(queue_position, int)
        and queue_position > 0
    ):
        queue_label = f"Queue position {queue_position} (ordered snapshot)"
    cooldown_label: str | None = None
    deadline = str(cooldown_until or "").strip()
    if deadline:
        cooldown_label = f"Cooldown until {deadline}"
    next_check_label: str | None = None
    check = str(next_check or "").strip()
    if check:
        next_check_label = f"Next check {check} (not a promised start time)"
    return {
        "queue_label": queue_label,
        "cooldown_label": cooldown_label,
        "next_check_label": next_check_label,
    }


def structured_manager_slot_wait(manager_state: Mapping[str, Any]) -> dict[str, Any]:
    """Extract honest wait-observation fields from a compact manager snapshot.

    MoonLadderStudios/MoonMind#1130: the timeline pipeline needs the
    authoritative cooldown deadline, the ordered queue position, and the
    monotonic manager revision alongside the mapped reason. This extractor
    reads only the compact inspection contract (never the manager's full
    lease state) and keeps technical lease/fence/credential/host handles
    internal. Returns ``cooldown_until`` (profile cooldown first, else the
    scope cooldown when ``scope_known``), ``queue_position`` (only when the
    manager says its pending queue is ordered), ``queue_ordered`` (whether
    the manager attests its pending queue is ordered), ``queue_fresh``
    (ordered snapshot with a monotonic revision), ``next_check`` (always
    None: the manager exposes no authoritative next-poll deadline, and this
    pipeline never invents one), and ``revision``
    (``event_count`` when it is an int, else None).
    """

    if not isinstance(manager_state, Mapping):
        return {
            "cooldown_until": None,
            "queue_position": None,
            "queue_ordered": False,
            "queue_fresh": False,
            "next_check": None,
            "revision": None,
        }
    queue_ordered = manager_state.get("pending_requests_ordered") is True
    queue_position: int | None = None
    if queue_ordered:
        raw_position = manager_state.get("requester_queue_position")
        if isinstance(raw_position, int) and raw_position > 0:
            queue_position = raw_position
    cooldown_until: str | None = None
    profile = manager_state.get("requested_profile")
    if isinstance(profile, Mapping):
        candidate = str(profile.get("cooldown_until") or "").strip()
        if candidate:
            cooldown_until = candidate
        elif profile.get("scope_known") is True:
            scope = profile.get("capacity_scope")
            if isinstance(scope, Mapping):
                scope_deadline = str(scope.get("cooldown_until") or "").strip()
                if scope_deadline:
                    cooldown_until = scope_deadline
    revision = manager_state.get("event_count")
    normalized_revision = (
        revision if isinstance(revision, int) and revision >= 0 else None
    )
    return {
        "cooldown_until": cooldown_until,
        "queue_position": queue_position,
        "queue_ordered": queue_ordered,
        "queue_fresh": bool(queue_ordered and normalized_revision is not None),
        "next_check": None,
        "revision": normalized_revision,
    }


_MANAGER_HEALTH_ERROR_BOUND = 300


def manager_slot_wait_health(manager_state: Mapping[str, Any]) -> dict[str, Any] | None:
    """Bounded health evidence for a running-but-unqueryable manager.

    MoonLadderStudios/MoonMind#4363: when the singleton keeps running while
    its ``get_state`` query fails, waiters must see the manager's identity
    and inspection failure instead of only the generic
    ``awaiting_provider_capacity`` reason. Returns None unless the snapshot
    shows the wedge signature (running with a failed inspection), so
    healthy and absent managers never gain a health attachment. Only the
    workflow id, the inspection status, and a bounded error excerpt travel —
    never lease identities or credential material.
    """

    if not isinstance(manager_state, Mapping):
        return None
    if manager_state.get("running") is not True:
        return None
    if manager_state.get("inspection_succeeded") is not False:
        return None
    workflow_id = str(manager_state.get("workflow_id") or "").strip()
    status = str(
        manager_state.get("inspection_status") or manager_state.get("status") or ""
    ).strip()
    error = str(manager_state.get("error") or "")
    if len(error) > _MANAGER_HEALTH_ERROR_BOUND:
        error = error[:_MANAGER_HEALTH_ERROR_BOUND] + "...[truncated]"
    return {
        "workflow_id": workflow_id,
        "inspection_status": status,
        "error": error,
    }


def manager_slot_wait_health_suffix(manager_state: Mapping[str, Any]) -> str:
    """Display suffix naming an unqueryable manager, or empty when healthy."""

    health = manager_slot_wait_health(manager_state)
    if health is None:
        return ""
    parts = ["manager_unqueryable"]
    if health["workflow_id"]:
        parts.append(f"workflow_id={health['workflow_id']}")
    if health["inspection_status"]:
        parts.append(f"inspection={health['inspection_status']}")
    return " ".join(parts)


@workflow.defn(name="MoonMind.AgentRun")
class MoonMindAgentRun:
    @staticmethod
    def _workflow_patch_enabled(patch_id: str) -> bool:
        try:
            return bool(workflow.patched(patch_id))
        except Exception as exc:
            if exc.__class__.__name__ == "_NotInWorkflowEventLoopError":
                return False
            raise

    @staticmethod
    def _workflow_child_task_queue() -> str:
        if workflow.patched(AGENT_RUN_WORKFLOW_CHILD_TASK_QUEUE_V2_PATCH):
            return get_workflow_child_task_queue(
                workflow.info().task_queue, settings.temporal
            )
        return WORKFLOW_TASK_QUEUE

    @staticmethod
    def _omnigent_owner_identities(
        request: AgentExecutionRequest,
    ) -> tuple[str, str]:
        """Resolve the immutable owning Workflow and Step Execution identities."""

        if request.step_execution is not None:
            return (
                request.step_execution.workflow_id,
                request.step_execution.step_execution_id,
            )
        parent = workflow.info().parent
        owner_workflow_id = (
            str(parent.workflow_id or "").strip()
            if parent is not None
            else ""
        )
        if not owner_workflow_id:
            owner_workflow_id = request.correlation_id
        # Older direct AgentRun callers do not have a Step Execution envelope.
        # Their immutable request idempotency key is the canonical fallback.
        return owner_workflow_id, request.idempotency_key

    @staticmethod
    def _omnigent_resolve_intent_payload(
        request: AgentExecutionRequest,
        *,
        workflow_id: str,
        step_execution_id: str,
        agent_run_id: str,
        admitted_feature_generation: str,
        compact_plan_authority: bool,
        compact_workspace_checkpoint_authority: bool,
    ) -> dict[str, Any]:
        """Build the replay-versioned AgentRun-to-Activity handoff.

        Histories created before the compact contract must continue to emit the
        request body recorded in their Activity command. New plan-bound runs
        carry only immutable plan/task refs and digests; the Activity reloads
        authored input from the artifact system.
        """

        payload: dict[str, Any] = {
            "workflowId": workflow_id,
            "stepExecutionId": step_execution_id,
            "agentRunId": agent_run_id,
            "admittedFeatureGeneration": admitted_feature_generation,
        }
        if request.execution_budget is not None:
            payload["executionBudget"] = request.execution_budget.model_dump(
                mode="json", by_alias=True
            )
        if compact_plan_authority:
            binding = request.omnigent_execution_plan
            if binding is None:
                raise ValueError(
                    "compact Omnigent intent handoff requires persisted plan authority"
                )
            payload["omnigentExecutionPlan"] = binding.model_dump(
                mode="json", by_alias=True
            )
            if request.step_execution is not None:
                payload["logicalStepId"] = request.step_execution.logical_step_id
            execution_instruction = str(request.instruction_ref or "").strip()
            if execution_instruction:
                payload["executionInstructionRef"] = execution_instruction
                payload["executionInstructionDigest"] = (
                    "sha256:"
                    + hashlib.sha256(execution_instruction.encode("utf-8")).hexdigest()
                )
            execution_input_refs = [
                str(item).strip()
                for item in request.input_refs
                if str(item).strip()
            ]
            if execution_input_refs:
                payload["executionInputRefs"] = execution_input_refs
                encoded_refs = json.dumps(
                    execution_input_refs,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                payload["executionInputRefsDigest"] = (
                    "sha256:" + hashlib.sha256(encoded_refs).hexdigest()
                )
            checkpoint_restore_ref = str(
                (request.workspace_spec or {}).get(
                    "workspaceCheckpointRestoreRef"
                )
                or ""
            ).strip()
            if (
                compact_workspace_checkpoint_authority
                and checkpoint_restore_ref
            ):
                payload["workspaceCheckpointRestoreRef"] = (
                    checkpoint_restore_ref
                )
        else:
            payload["request"] = request.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        return payload

    def _get_logger(self) -> logging.LoggerAdapter | logging.Logger:
        try:
            info = workflow.info()
        except Exception:
            logging.getLogger(__name__).exception("Error getting workflow info in _get_logger")
            return logging.getLogger(__name__)

        extra = {
            "workflow_id": getattr(info, "workflow_id", "unknown"),
            "run_id": getattr(info, "run_id", "unknown"),
            "task_queue": getattr(info, "task_queue", "unknown"),
        }
        owner_id = getattr(self, "_owner_id", None)
        if owner_id:
            extra["owner_id"] = owner_id

        logger_to_use = workflow.logger
        if not hasattr(logger_to_use, "isEnabledFor"):
            logger_to_use = logging.getLogger(__name__)

        try:
            logger_to_use.isEnabledFor(logging.INFO)
            return logging.LoggerAdapter(logger_to_use, extra=extra)
        except Exception:
            logging.getLogger(__name__).exception("Error checking logger capabilities in _get_logger")
            return logging.LoggerAdapter(logging.getLogger(__name__), extra=extra)

    def __init__(self):
        self.completion_event = asyncio.Event()
        self.slot_assigned_event = asyncio.Event()
        # Retained histories use these fields to replay the former issue-claim
        # capacity backoff. New runs renew their claim throughout durable waits.
        self._capacity_requested = False
        # True once any provider/host slot has been granted, to this run or
        # to an earlier AgentRun under the same issue claim (the parent marks
        # the lease ``workStarted``). Managed runs can release their slot and
        # re-queue for a cooldown or fresh-process retry, and step retries
        # re-queue in a new AgentRun, after agent work already began; that
        # later wait must not use the no-work backoff. Plain workflow state
        # for deterministic replay.
        self._capacity_ever_granted = False
        self.run_status = RunStatus.queued
        self.final_result: AgentRunResult | None = None
        # MoonLadderStudios/MoonMind#1088: deterministic emitter state for
        # the typed ``agent_run_progress`` projection. Plain workflow state
        # so replay re-derives identical routing decisions.
        self._progress_step_execution_id: str | None = None
        self._progress_attempt_index: int = 0
        self._progress_generation: str | None = None
        self._progress_next_revision: int = 1
        self._progress_last_signature: tuple | None = None
        self._progress_provider_profile_id: str | None = None
        self._progress_provider_profile_label: str | None = None
        self.run_id: str | None = None
        self.agent_kind: str | None = None
        self._assigned_profile_id: str | None = None
        # Monotonic grant generation the manager assigned with the slot. It is
        # quoted back on release so a delayed duplicate release cannot free a
        # replacement grant that reused this workflow's owner ID. ``None``
        # while the grant predates fenced assignments; the release is then
        # honoured as legacy unfenced.
        self._assigned_slot_fencing_generation: int | None = None
        self._pool_plan_response: dict[str, Any] | None = None
        self._pool_plan_request_id: str | None = None
        self._pool_plan_fence: int | None = None
        self._pool_native_request: AgentExecutionRequest | None = None
        self._external_agent_id: str | None = None
        self._omnigent_session_workflow_id: str | None = None
        self._profile_snapshots: dict[str, dict[str, Any]] = {}
        self._profile_owner_id: str = OPERATOR_OWNER_ID
        self._awaiting_slot_reason_override: str | None = None
        self._slot_wait_timeout_override_seconds: int | None = None
        # MoonLadderStudios/MoonMind#1130: durable provider-wait observation.
        # Temporal replays workflow instance state, so these fields survive
        # worker restart/reconnect/refresh without a second store. The last
        # emitted transition owns dedup/ordering; current-wait entry time is
        # kept separate from cumulative wait across requeues/grants.
        self._provider_wait_state: dict[str, Any] | None = None
        self._provider_wait_entered_at: str | None = None
        self._provider_wait_cumulative_seconds: float = 0.0
        self._skip_default_profile_pin_once: bool = False
        self._omnigent_cooldown_reported = False
        self._provider_cooldown_retry_counts: dict[str, int] = {}
        self._provider_cooldown_retry_attempts: int = 0
        self._terminal_result_payload_compacted_for_history: bool = False
        self._terminal_contract_fresh_process_history: list[dict[str, Any]] = []
        self._managed_process_loss_recovery_history: list[dict[str, Any]] = []
        self.runtime_selection_updated_event = asyncio.Event()
        self._pending_runtime_selection_update: dict[str, Any] | None = None
        self._managed_session_detached_for_runtime_selection: bool = False
        self._paused: bool = False
        # MoonLadderStudios/MoonMind#3878: Provider Profile capacity admitted by
        # this workflow before the Omnigent execution Activity starts. The
        # workflow is the lease owner, so it is also the last releaser.
        self._omnigent_capacity_runtime_id: str | None = None
        self._omnigent_capacity_profile_id: str | None = None
        # MoonLadderStudios/MoonMind#3880: one owner across grant, scheduling,
        # consumption and cleanup. ``queued`` and ``granted`` are releasable by
        # this workflow; ``consumed`` means an execution Activity attempt may
        # still control a live host, so releasing would hand that host to the
        # next run. Cleanup then stays with the Activity and, if this workflow
        # is gone, with the manager's terminal-owner verification.
        self._omnigent_capacity_state: str = "none"
        self._omnigent_admission_epoch: int = 0
        self._omnigent_pending_request: AgentExecutionRequest | None = None
        self._omnigent_pending_admitted_at: Any = None

    @staticmethod
    def _safe_callback_key(*parts: str) -> str:
        raw = "-".join(
            str(part or "").strip() for part in parts if str(part or "").strip()
        )
        safe = _CALLBACK_KEY_SAFE_PATTERN.sub("-", raw).strip("-")
        return safe or "callback"

    @staticmethod
    def _external_callback_url(
        *,
        base_url: str,
        integration_name: str,
        callback_correlation_key: str,
    ) -> str:
        base = str(base_url or "").strip().rstrip("/")
        integration = str(integration_name or "").strip().lower()
        key = str(callback_correlation_key or "").strip()
        return f"{base}/api/integrations/{integration}/callbacks/{key}"

    def _with_external_callback_ingress(
        self,
        request: AgentExecutionRequest,
        *,
        integration_name: str,
        supports_callbacks: bool,
        callback_base_url: str | None,
    ) -> AgentExecutionRequest:
        if not supports_callbacks:
            return request

        policy = (
            request.callback_policy if isinstance(request.callback_policy, dict) else {}
        )
        if policy.get("enabled") is False:
            return request

        explicit_url = (
            str(policy.get("callbackUrl") or "").strip()
            or str(policy.get("url") or "").strip()
            or str(request.callback_url or "").strip()
        )
        explicit_key = (
            str(policy.get("callbackCorrelationKey") or "").strip()
            or str(request.callback_correlation_key or "").strip()
        )
        key = explicit_key or self._safe_callback_key(
            workflow.info().workflow_id,
            integration_name,
            request.correlation_id,
            request.idempotency_key,
        )

        if explicit_url:
            callback_url = explicit_url
        else:
            base_url = str(
                policy.get("callbackBaseUrl")
                or policy.get("baseUrl")
                or callback_base_url
                or ""
            ).strip()
            if not base_url:
                return request
            callback_url = self._external_callback_url(
                base_url=base_url,
                integration_name=integration_name,
                callback_correlation_key=key,
            )

        next_policy = dict(policy)
        next_policy.setdefault("enabled", True)
        next_policy["callbackUrl"] = callback_url
        next_policy["callbackCorrelationKey"] = key
        return request.model_copy(
            update={
                "callback_policy": next_policy,
                "callback_url": callback_url,
                "callback_correlation_key": key,
            }
        )

    # --- Deterministic catalog-based routing (new path) ---

    @staticmethod
    def _retry_policy_for_route(route: TemporalActivityRoute) -> RetryPolicy:
        return RetryPolicy(
            initial_interval=timedelta(seconds=5),
            backoff_coefficient=2.0,
            maximum_interval=timedelta(seconds=route.retries.max_interval_seconds),
            maximum_attempts=route.retries.max_attempts,
            non_retryable_error_types=list(route.retries.non_retryable_error_codes),
        )

    @staticmethod
    def _execute_kwargs_for_route(route: TemporalActivityRoute) -> dict[str, Any]:
        task_queue = route.task_queue
        if route.fleet == WORKFLOW_FLEET:
            # Workflow-fleet Activities run on this workflow's own lane. The
            # former per-lane processes each built the catalog from their own
            # start queue, so merge-lane histories recorded the merge queue;
            # deriving it from the running queue keeps that exact command.
            task_queue = get_workflow_child_task_queue(
                workflow.info().task_queue, settings.temporal
            )
        current_queue = ""
        if route.fleet in PUBLICATION_GIT_IDENTITY_FLEETS:
            try:
                current_queue = workflow.info().task_queue
            except Exception as exc:
                if exc.__class__.__name__ != "_NotInWorkflowEventLoopError":
                    raise
        task_queue = get_activity_task_queue(
            replace(route, task_queue=task_queue), current_queue,
        )
        kwargs: dict[str, Any] = {
            "task_queue": task_queue,
            "start_to_close_timeout": timedelta(
                seconds=route.timeouts.start_to_close_seconds
            ),
            "schedule_to_close_timeout": timedelta(
                seconds=route.timeouts.schedule_to_close_seconds
            ),
            "retry_policy": MoonMindAgentRun._retry_policy_for_route(route),
        }
        if route.timeouts.heartbeat_timeout_seconds is not None:
            kwargs["heartbeat_timeout"] = timedelta(
                seconds=route.timeouts.heartbeat_timeout_seconds
            )
        return kwargs

    async def _execute_routed_activity(
        self,
        activity_name: str,
        args: object,
        *,
        operation_deadline: datetime | None = None,
        reconcile_progress: bool = False,
        **overrides: Any,
    ) -> object:
        """Execute an activity using the module-level catalog for routing."""
        if reconcile_progress and activity_name != "agent_runtime.status":
            raise ValueError("Only managed status can reconcile execution progress")
        route = DEFAULT_ACTIVITY_CATALOG.resolve_activity(activity_name)
        if (
            activity_name == "omnigent.evaluate_session_admission"
            and not self._workflow_patch_enabled(
                OMNIGENT_ADMISSION_CONTROL_QUEUE_PATCH_ID
            )
        ):
            # Replays keep the old execution lane, including its publication
            # suffix. The same worker fleet still polls both lanes.
            route = replace(
                route, task_queue=settings.temporal.activity_agent_runtime_task_queue
            )
        kwargs = self._execute_kwargs_for_route(route)
        if (
            activity_name == "agent_runtime.evaluate_terminal_evidence"
            and not self._workflow_patch_enabled(
                TERMINAL_EVIDENCE_CONTROL_QUEUE_PATCH_ID
            )
        ):
            # Preserve the exact command emitted by histories created before
            # terminal evaluation moved to its starvation-resistant control
            # lane. New histories record the patch marker and use the catalog's
            # isolated queue; old histories replay against the former queue.
            kwargs["task_queue"] = settings.temporal.activity_agent_runtime_task_queue
        kwargs.update(overrides)
        context = getattr(self, "_execution_budget", None)
        deferred_finishing = False
        if context is not None and (
            activity_name.startswith(("agent_runtime.", "integration.", "omnigent."))
            or activity_name == "artifact.publish_report_bundle"
        ):
            # Capacity admission has its own bounded queue contract. It cannot
            # authorize execution or refresh this context.
            capacity_operation = activity_name in {
                "omnigent.evaluate_session_admission",
                "integration.resolve_adapter_metadata",
            }
            if capacity_operation and context.execution_deadline is not None:
                remaining = (
                    context.execution_deadline - workflow.now()
                ).total_seconds()
                if remaining <= 0:
                    raise ExecutionBudgetExhausted(
                        "Remediation wall-clock deadline expired during capacity admission"
                    )
                for key in (
                    "start_to_close_timeout",
                    "schedule_to_close_timeout",
                    "heartbeat_timeout",
                ):
                    if key in kwargs:
                        kwargs[key] = min(kwargs[key], timedelta(seconds=remaining))
            if not capacity_operation:
                now = workflow.now()
                finishing = activity_name in {
                    "agent_runtime.fetch_result",
                    "agent_runtime.status",
                    "agent_runtime.session_status",
                    "agent_runtime.cancel",
                    "agent_runtime.evaluate_terminal_evidence",
                    "agent_runtime.publish_artifacts",
                    "artifact.publish_report_bundle",
                    "agent_runtime.publish_terminal_checkpoint",
                    "agent_runtime.load_session_snapshot",
                    "agent_runtime.fetch_session_summary",
                    "agent_runtime.interrupt_turn",
                    "agent_runtime.terminate_session",
                    "agent_runtime.publish_session_artifacts",
                    "agent_runtime.publish_bridge_events",
                    "agent_runtime.save_session_run_record",
                } or activity_name.endswith((".cancel", ".fetch_result", ".status"))
                if finishing and context.remaining_seconds(now) <= 0:
                    # The last status observation can reveal progress hidden by
                    # the preceding wait. Bound that read with the finishing
                    # allowance, but let the workflow judge its evidence before
                    # making finishing irreversible. The original hard ceiling
                    # and an already committed finishing state still bind.
                    deferred_finishing = (
                        reconcile_progress
                        and context.finishing_deadline is None
                        and context.elapsed_seconds(now) < context.budget.max_seconds
                    )
                    context = context.begin_finishing(now)
                    if not deferred_finishing:
                        self._execution_budget = context
                kwargs.update(
                    context.activity_timeouts(
                        now=now,
                        start_to_close_seconds=kwargs[
                            "start_to_close_timeout"
                        ].total_seconds(),
                        schedule_to_close_seconds=kwargs[
                            "schedule_to_close_timeout"
                        ].total_seconds(),
                        finishing=finishing and context.finishing_deadline is not None,
                        operation_deadline=operation_deadline,
                    )
                )
                if "heartbeat_timeout" in kwargs:
                    kwargs["heartbeat_timeout"] = min(
                        kwargs["heartbeat_timeout"], kwargs["start_to_close_timeout"]
                    )
                if isinstance(args, AgentExecutionRequest):
                    args = args.model_copy(update={"execution_budget": context})
                elif isinstance(args, AgentRunResult):
                    args = args.model_copy(
                        update={
                            "metadata": {
                                **args.metadata,
                                "executionBudget": context.model_dump(
                                    mode="json", by_alias=True
                                ),
                            }
                        }
                    )
        kwargs.setdefault(
            "summary",
            {
                "agent_runtime.launch_session": "Launch managed runtime session",
                "agent_runtime.session_status": "Fetch managed runtime session status",
            }.get(activity_name, activity_name),
        )
        try:
            return await execute_typed_activity(activity_name, args, **kwargs)
        except BaseException as exc:
            if deferred_finishing:
                # A failed or canceled observation cannot earn progress or
                # refresh the allowance used by cancellation and terminal saving.
                self._execution_budget = context
                if is_cancelled_exception(exc):
                    # Temporal can wrap cancellation in ActivityError. Keep it
                    # on the existing cancellation path, which owns runtime
                    # cleanup, rather than the generic slot-release path.
                    raise CancelledError("Final progress observation canceled") from exc
            if (
                context is not None
                and isinstance(exc, ActivityError)
                and isinstance(exc.cause, TemporalTimeoutError)
            ):
                finishing = context.finishing_deadline is not None
                if context.remaining_seconds(workflow.now(), finishing=finishing) <= 0:
                    raise ExecutionBudgetExhausted(
                        f"{activity_name} exhausted the admitted allowance"
                    ) from exc
            raise

    async def _signal_parent_legacy_child_state_changed(
        self,
        parent_info: Any,
        new_state: str,
        reason: str,
    ) -> None:
        # Direct legacy ``child_state_changed`` signal: the recorded command
        # for old histories. The single literal lives here; both the
        # cutover gate's old-history branch and versioned pre-cutover call
        # sites delegate to it so replay keeps the recorded command.
        if not parent_info:
            return
        parent_handle = workflow.get_external_workflow_handle(
            parent_info.workflow_id,
            run_id=parent_info.run_id,
        )
        try:
            await parent_handle.signal(
                "child_state_changed",
                args=[new_state, reason],
            )
        except Exception as exc:
            self._get_logger().warning(
                "Failed to signal parent workflow %s: %s",
                parent_info.workflow_id,
                exc,
            )

    async def _signal_parent_child_state_changed(
        self,
        parent_info: Any,
        new_state: str,
        reason: str,
    ) -> None:
        # MoonLadderStudios/MoonMind#1088: new histories apply only the
        # typed ``agent_run_progress`` projection; old histories retain the
        # legacy ``child_state_changed`` signal. Compatibility, control, and
        # replay messages are unaffected.
        if self._workflow_patch_enabled(AGENT_RUN_PROGRESS_PATCH_ID):
            await self._signal_parent_progress_projection(
                parent_info, new_state, reason
            )
            return
        await self._signal_parent_legacy_child_state_changed(
            parent_info, new_state, reason
        )

    async def _signal_parent_granted_profile(
        self, parent_info: Any, runtime_id: str, *, awaiting_host_capacity: bool = False
    ) -> None:
        """Freeze the granted identity before pause, launch, or cancellation.

        Called only behind the grant-progress replay patch. Carry the snapshot
        on later progress too, so a transient signal failure can recover through
        the existing progress handoff without another lifecycle signal.
        """

        profile_id = str(self._assigned_profile_id or "").strip() or None
        if profile_id != self._progress_provider_profile_id:
            snapshot = self._profile_snapshots.get(profile_id) or {}
            self._progress_provider_profile_id = profile_id
            self._progress_provider_profile_label = str(
                snapshot.get("account_label") or snapshot.get("provider_label") or ""
            ).strip()[:120] or None
        await self._signal_parent_child_state_changed(
            parent_info,
            "awaiting_slot" if awaiting_host_capacity else "launching",
            (
                f"Provider Profile slot acquired for {runtime_id}; waiting for generic host capacity."
                if awaiting_host_capacity
                else f"Slot acquired for {runtime_id}"
            ),
        )

    def _init_progress_identity(self, request: AgentExecutionRequest) -> None:
        """Record the Step Execution/attempt identity for progress emission.

        MoonLadderStudios/MoonMind#1088: the relevant identity is
        established before any progress is accepted. The Step Execution
        identity comes from the request envelope with the immutable
        request idempotency key as the fallback for older direct callers;
        the source generation is the workflow-owned AgentRun identity.
        """

        _, step_execution_id = self._omnigent_owner_identities(request)
        self._progress_step_execution_id = (
            str(step_execution_id or "").strip()
            or str(request.idempotency_key or "").strip()
        )
        attempt_index = 0
        if request.step_execution is not None:
            try:
                attempt_index = max(
                    0, int(request.step_execution.execution_ordinal) - 1
                )
            except (TypeError, ValueError):
                attempt_index = 0
        self._progress_attempt_index = attempt_index
        try:
            child_workflow_id = str(workflow.info().workflow_id or "").strip()
        except Exception:
            child_workflow_id = ""
        self._progress_generation = child_source_generation(
            child_workflow_id or str(request.idempotency_key or "").strip()
        )

    async def _signal_parent_progress_projection(
        self,
        parent_info: Any,
        new_state: str,
        reason: str,
    ) -> None:
        """Emit one deterministic ``agent_run_progress`` projection.

        MoonLadderStudios/MoonMind#1088: the sole normal product-progress
        projection for new histories. Only meaningful state/reason changes
        are emitted (repeated observations are coalesced so heartbeats and
        provider events never grow parent history). Invalid input yields
        bounded safe diagnostics; parent closure or temporary delivery
        failure keeps the same pending revision for a bounded retry and
        never cancels agent work or erases terminal evidence.
        """

        if not parent_info:
            return
        try:
            state, reason_code, wait_code = coerce_legacy_progress_triple(
                new_state
            )
        except ValueError as exc:
            self._get_logger().warning(
                "Dropping unmapped progress state: %s", exc
            )
            return
        try:
            info = workflow.info()
            child_workflow_id = str(info.workflow_id or "").strip()
            child_run_id = str(info.run_id or "").strip() or None
            parent_workflow_id = str(parent_info.workflow_id or "").strip()
            parent_run_id = str(parent_info.run_id or "").strip()
            step_execution_id = str(
                self._progress_step_execution_id or ""
            ).strip()
            generation = str(self._progress_generation or "").strip() or (
                child_source_generation(child_workflow_id)
            )
            projection = build_progress_projection(
                agent_run_workflow_id=child_workflow_id,
                agent_run_run_id=child_run_id,
                source_workflow_id=parent_workflow_id,
                source_run_id=parent_run_id,
                step_execution_id=step_execution_id,
                attempt_index=self._progress_attempt_index,
                source_generation=generation,
                projection_revision=self._progress_next_revision,
                state=state,
                reason_code=reason_code,
                wait_code=wait_code,
                # Free-form reason text is display summary only (redacted
                # and bounded by the schema); authority comes from the
                # canonical triple above, never by parsing this string.
                summary=reason,
                provider_profile_id=self._progress_provider_profile_id,
                provider_profile_label=self._progress_provider_profile_label,
            )
        except Exception as exc:
            self._get_logger().warning(
                "Dropping invalid progress projection: %s", exc
            )
            return
        payload = projection.canonical_dict()
        signature = (
            payload.get("state"),
            payload.get("reasonCode"),
            payload.get("waitCode"),
            payload.get("attentionRequired"),
            payload.get("summary"),
            payload.get("diagnosticArtifactRef"),
            payload.get("providerProfileId"),
            payload.get("providerProfileLabel"),
        )
        if signature == self._progress_last_signature:
            return
        parent_handle = workflow.get_external_workflow_handle(
            parent_info.workflow_id,
            run_id=parent_info.run_id,
        )
        try:
            await parent_handle.signal(
                AGENT_RUN_PROGRESS_SIGNAL_NAME,
                args=[payload],
            )
        except Exception as exc:
            self._get_logger().warning(
                "Failed to signal parent progress %s: %s",
                parent_info.workflow_id,
                exc,
            )
            return
        self._progress_last_signature = signature
        self._progress_next_revision = (
            int(payload.get("projectionRevision", 0)) + 1
        )
        return

    def _record_provider_wait_observation(
        self,
        *,
        runtime_id: str,
        requester_workflow_id: str,
        profile_ref: str,
        reason: str,
        cooldown_until: str | None = None,
        queue_position: int | None = None,
        queue_ordered: bool | None = None,
        queue_fresh: bool | None = None,
        next_check: str | None = None,
        revision: int | None = None,
        terminal: bool = False,
        canceled: bool = False,
        granted: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist one wait observation through the existing pipeline state.

        MoonLadderStudios/MoonMind#1130: emit changes, not polling noise.
        Binds the observation to the requesting workflow/run/profile via
        :func:`build_provider_wait_identity`, decides via
        :func:`next_provider_wait_transition`, and persists the emitted
        transition as ``self._provider_wait_state``. Repeated identical
        observations, stale revisions, retargeted identities, and late
        observations against completed work return None and persist nothing.
        The authoritative ``queue_ordered``/``queue_fresh`` flags and the
        observed ``next_check`` deadline (None when the manager exposes no
        authoritative deadline — never invented here) travel with the
        transition so the detail layer never infers them. Current-wait
        entry time (``_provider_wait_entered_at``) stays separate from
        ``_provider_wait_cumulative_seconds`` across grants/requeues; this
        helper creates no store beyond the durable workflow instance
        fields. ``now_iso`` is an explicit timestamp for tests; when
        omitted the transition is stamped with ``workflow.now()``.
        """

        wait_id = build_provider_wait_identity(
            runtime_id=runtime_id,
            requester_workflow_id=requester_workflow_id,
            profile_ref=profile_ref,
        )
        transition = next_provider_wait_transition(
            previous=self._provider_wait_state,
            wait_id=wait_id,
            revision=revision,
            reason=reason,
            cooldown_until=cooldown_until,
            queue_position=queue_position,
            queue_ordered=queue_ordered,
            queue_fresh=queue_fresh,
            next_check=next_check,
            terminal=terminal,
            canceled=canceled,
            granted=granted,
        )
        if transition is None:
            return None
        previous = self._provider_wait_state
        if now_iso is not None:
            now_label = str(now_iso).strip() or None
        elif workflow.in_workflow():
            # Workflow time comes from history, so a replay after a worker
            # restart reproduces the recorded wait entry instead of re-stamping
            # it with the restart time.
            now_label = workflow.now().isoformat()
        else:
            # Direct helper calls outside a workflow have no workflow clock.
            now_label = datetime.now(timezone.utc).isoformat()
        kind = str(transition.get("transition") or "")
        if kind == "wait_entered" and previous is None:
            self._provider_wait_entered_at = now_label
        elif kind in ("grant_resume", "cancellation"):
            try:
                elapsed = 0.0
                if self._provider_wait_entered_at and now_label:
                    start = datetime.fromisoformat(
                        self._provider_wait_entered_at.replace("Z", "+00:00")
                    )
                    end = datetime.fromisoformat(now_label.replace("Z", "+00:00"))
                    elapsed = max(0.0, (end - start).total_seconds())
            except Exception:
                elapsed = 0.0
            try:
                self._provider_wait_cumulative_seconds = float(
                    self._provider_wait_cumulative_seconds
                ) + float(elapsed)
            except Exception:
                # Cumulative wait time is best-effort telemetry; preserve the
                # prior total when the stored value or elapsed time is invalid.
                pass
            self._provider_wait_entered_at = None
        self._provider_wait_state = dict(transition)
        if terminal or canceled or granted:
            self._provider_wait_state["completed"] = True
        return dict(self._provider_wait_state)

    def _reuse_recorded_provider_wait(self) -> dict[str, Any] | None:
        """Return the recorded wait observation without inventing history.

        MoonLadderStudios/MoonMind#1130: reconnect, refresh, worker restart
        and retained-history reads reuse recorded observations through the
        existing workflow instance owner. A new current snapshot never
        reconstructs unobserved past transitions here; callers receive a copy
        of the last emitted transition (or None when nothing was observed).
        """

        if self._provider_wait_state is None:
            return None
        return dict(self._provider_wait_state)

    def _close_provider_wait_on_grant(
        self,
        *,
        runtime_id: str,
        request: AgentExecutionRequest,
    ) -> None:
        """Close the current wait best-effort after a slot grant.

        MoonLadderStudios/MoonMind#1130: the slot grant ends the current
        wait. Record grant/resume so the timeline closes without inventing
        transitions when nothing was observed; failures here must not fail
        admission that already succeeded.
        """
        try:
            if self._provider_wait_state is not None:
                stored_flags = self._provider_wait_state or {}
                self._record_provider_wait_observation(
                    runtime_id=runtime_id,
                    requester_workflow_id=workflow.info().workflow_id,
                    profile_ref=str(request.execution_profile_ref or ""),
                    reason=str(
                        (self._provider_wait_state or {}).get(
                            "reason", "awaiting_provider_capacity"
                        )
                    ),
                    cooldown_until=(self._provider_wait_state or {}).get(
                        "cooldown_until"
                    ),
                    queue_position=(self._provider_wait_state or {}).get(
                        "queue_position"
                    ),
                    queue_ordered=stored_flags.get("queue_ordered")
                    if isinstance(stored_flags.get("queue_ordered"), bool)
                    else None,
                    queue_fresh=stored_flags.get("queue_fresh")
                    if isinstance(stored_flags.get("queue_fresh"), bool)
                    else None,
                    next_check=(self._provider_wait_state or {}).get("next_check"),
                    revision=(self._provider_wait_state or {}).get("revision"),
                    granted=True,
                )
        except Exception:
            # Grant observation is best-effort timeline telemetry;
            # admission already succeeded so failures must not fail it.
            pass

    async def _signal_provider_slot_wait(
        self,
        parent_info: Any,
        *,
        runtime_id: str,
        requester_workflow_id: str,
        profile_ref: str,
        reason: str,
        cooldown_until: str | None = None,
        queue_position: int | None = None,
        queue_ordered: bool | None = None,
        queue_fresh: bool | None = None,
        next_check: str | None = None,
        revision: int | None = None,
    ) -> dict[str, Any] | None:
        """Signal awaiting_slot only when the observation is a new transition.

        MoonLadderStudios/MoonMind#1130: repeated identical polls must not
        append timeline events. When the canonical waiting-state patch is not
        enabled this keeps the legacy always-signal behavior for replay
        compatibility; otherwise the parent signal fires only when
        :meth:`_record_provider_wait_observation` returns a transition.
        """

        try:
            use_canonical = self._workflow_patch_enabled(CANONICAL_WAITING_STATE_PATCH_ID)
        except Exception:
            use_canonical = False
        if not use_canonical:
            self.run_status = RunStatus.awaiting_slot
            await self._signal_parent_child_state_changed(
                parent_info,
                "awaiting_slot",
                reason,
            )
            return None
        transition = self._record_provider_wait_observation(
            runtime_id=runtime_id,
            requester_workflow_id=requester_workflow_id,
            profile_ref=profile_ref,
            reason=reason,
            cooldown_until=cooldown_until,
            queue_position=queue_position,
            queue_ordered=queue_ordered,
            queue_fresh=queue_fresh,
            next_check=next_check,
            revision=revision,
        )
        if transition is None:
            return None
        self.run_status = RunStatus.awaiting_slot
        # MoonLadderStudios/MoonMind#1130 R5: the parent signal carries only
        # the reason string (two-arg signal preserved for replay), so the
        # authoritative structured fields travel as safe fragments the
        # Workflow Detail parsers already understand. Never invent a
        # deadline/position/flag here: append only observed values missing
        # from the reason, sanitized exactly like canonical_waiting_reason.
        # queue_ordered/queue_fresh travel as explicit flags so the detail
        # layer never infers them from fragment presence; wait_entered_at
        # lets the detail layer render honest elapsed wait; next_check
        # travels only when the manager observes an authoritative deadline.
        parent_reason = str(reason or "")
        observed_queue = transition.get("queue_position")
        if (
            isinstance(observed_queue, int)
            and observed_queue > 0
            and "queue_position=" not in parent_reason
        ):
            parent_reason = f"{parent_reason}; queue_position={observed_queue}"
        observed_deadline = str(transition.get("cooldown_until") or "").strip()
        if (
            observed_deadline
            and len(observed_deadline) <= 64
            and not any(
                ch.isspace() or ch in ";," for ch in observed_deadline
            )
            and "cooldown_until=" not in parent_reason
        ):
            parent_reason = f"{parent_reason}; cooldown_until={observed_deadline}"
        if (
            transition.get("queue_ordered") is True
            and "queue_ordered=" not in parent_reason
        ):
            parent_reason = f"{parent_reason}; queue_ordered=1"
        if (
            transition.get("queue_fresh") is True
            and "queue_fresh=" not in parent_reason
        ):
            parent_reason = f"{parent_reason}; queue_fresh=1"
        observed_next_check = str(transition.get("next_check") or "").strip()
        if (
            observed_next_check
            and len(observed_next_check) <= 64
            and not any(
                ch.isspace() or ch in ";," for ch in observed_next_check
            )
            and "next_check=" not in parent_reason
        ):
            parent_reason = f"{parent_reason}; next_check={observed_next_check}"
        entered_at = str(self._provider_wait_entered_at or "").strip()
        if (
            entered_at
            and len(entered_at) <= 64
            and not any(ch.isspace() or ch in ";," for ch in entered_at)
            and "wait_entered_at=" not in parent_reason
        ):
            parent_reason = f"{parent_reason}; wait_entered_at={entered_at}"
        await self._signal_parent_child_state_changed(
            parent_info,
            "awaiting_slot",
            parent_reason,
        )
        return transition

    @staticmethod
    def _managed_runtime_id(agent_id: str) -> str:
        runtime_mapping = {
            "claude": "claude_code",
            "claude_code": "claude_code",
            "codex": "codex_cli",
            "codex_cli": "codex_cli",
        }
        normalized_agent_id = _normalize_agent_runtime_id(agent_id)
        return runtime_mapping.get(normalized_agent_id, normalized_agent_id)

    def _cooldown_seconds_for_profile(self, profile_id: str | None) -> int:
        normalized_profile_id = str(profile_id or "").strip()
        if normalized_profile_id:
            profile = self._profile_snapshots.get(normalized_profile_id) or {}
            raw_seconds = profile.get("cooldown_after_429_seconds")
            try:
                seconds = int(raw_seconds)
            except (TypeError, ValueError):
                seconds = 0
            if seconds >= 0:
                return seconds
        return _DEFAULT_MANAGED_429_RETRY_DELAY_SECONDS

    @staticmethod
    def _provider_failure_supplies_retry_timing(provider_failure_event: Any) -> bool:
        if provider_failure_event is None:
            return False
        retry_after_seconds = getattr(
            provider_failure_event, "retry_after_seconds", None
        )
        if retry_after_seconds is not None and retry_after_seconds > 0:
            return True
        reset_at = getattr(provider_failure_event, "reset_at", None)
        if reset_at is None:
            return False
        reset_raw = str(reset_at).strip()
        if not reset_raw:
            return False
        candidate = reset_raw[:-1] + "+00:00" if reset_raw.endswith("Z") else reset_raw
        try:
            reset_dt = datetime.fromisoformat(candidate)
        except ValueError:
            return False
        if reset_dt.tzinfo is None:
            reset_dt = reset_dt.replace(tzinfo=timezone.utc)
        try:
            now = workflow.now()
        except Exception:
            now = datetime.now(timezone.utc)
        now_aware = (
            now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        )
        return (reset_dt - now_aware).total_seconds() > 0

    def _next_provider_cooldown_seconds(
        self,
        *,
        runtime_id: str,
        profile_id: str | None,
        base_seconds: int,
    ) -> int:
        seconds = max(0, int(base_seconds))
        if seconds <= 0:
            return seconds
        key = str(profile_id or runtime_id or "managed").strip() or "managed"
        prior_failures = self._provider_cooldown_retry_counts.get(key, 0)
        self._provider_cooldown_retry_counts[key] = prior_failures + 1
        multiplier = 2 ** min(prior_failures, 10)
        cap = max(seconds, _MAX_PROVIDER_COOLDOWN_BACKOFF_SECONDS)
        return min(seconds * multiplier, cap)

    def _provider_cooldown_retry_exhausted_result(
        self,
        result: AgentRunResult,
    ) -> AgentRunResult:
        retry_attempts = self._provider_cooldown_retry_attempts
        summary = (
            "Provider cooldown retry budget exhausted after "
            f"{retry_attempts} retries."
        )
        previous_summary = str(result.summary or "").strip()
        if previous_summary:
            summary = f"{summary} Last provider result: {previous_summary}"
        if len(summary) > _MAX_SUMMARY_CHARS:
            summary = summary[: _MAX_SUMMARY_CHARS - 3] + "..."
        metadata = dict(result.metadata or {})
        metadata["providerCooldownRetry"] = {
            "attempts": retry_attempts,
            "maxAttempts": _MAX_PROVIDER_COOLDOWN_RETRY_ATTEMPTS,
            "exhausted": True,
        }
        return result.model_copy(
            update={
                "summary": summary,
                "metadata": metadata,
            }
        )

    @staticmethod
    def _profile_selector_has_constraints(selector: Any) -> bool:
        if selector is None:
            return False
        selector_payload = (
            selector.model_dump(by_alias=True, exclude_none=True)
            if hasattr(selector, "model_dump")
            else selector
        )
        if not isinstance(selector_payload, Mapping):
            return False
        for value in selector_payload.values():
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            if isinstance(value, list) and not value:
                continue
            return True
        return False

    def _default_execution_profile_ref(self, request: AgentExecutionRequest) -> str | None:
        if request.execution_profile_ref:
            return str(request.execution_profile_ref).strip() or None
        if self._profile_selector_has_constraints(request.profile_selector):
            return None

        default_profile_ids: list[str] = []
        enabled_profile_ids: list[str] = []
        for profile_id, profile in self._profile_snapshots.items():
            normalized_profile_id = str(profile_id or "").strip()
            if not normalized_profile_id:
                continue
            if profile.get("enabled") is False:
                continue
            enabled_profile_ids.append(normalized_profile_id)
            if profile.get("is_default") is True:
                default_profile_ids.append(normalized_profile_id)

        if len(default_profile_ids) == 1:
            return default_profile_ids[0]
        if not default_profile_ids and len(enabled_profile_ids) == 1:
            return enabled_profile_ids[0]
        return None

    @staticmethod
    def _format_retry_timestamp(value: datetime) -> str:
        rendered = value.isoformat()
        if rendered.endswith("+00:00"):
            return rendered[:-6] + "Z"
        return rendered

    def _build_managed_rate_limit_waiting_reason(
        self,
        *,
        runtime_id: str,
        profile_id: str | None,
        cooldown_seconds: int,
    ) -> str:
        retry_at = workflow.now() + timedelta(seconds=max(cooldown_seconds, 0))
        profile_fragment = f" on profile {profile_id}" if profile_id else ""
        return (
            "Managed provider capacity exhausted for "
            f"{runtime_id}{profile_fragment}; retry scheduled for "
            f"{self._format_retry_timestamp(retry_at)} after {cooldown_seconds}s cooldown."
        )

    @staticmethod
    def _provider_slot_intent_summary(
        request: AgentExecutionRequest,
    ) -> str:
        parts: list[str] = []
        exact_profile = str(request.execution_profile_ref or "").strip()
        if exact_profile:
            parts.append(f"exact_profile={exact_profile}")
        selector_source = request.profile_selector
        selector = (
            selector_source.model_dump(by_alias=True, exclude_none=True)
            if hasattr(selector_source, "model_dump")
            else selector_source
        )
        if not isinstance(selector, Mapping):
            selector = {}
        provider_id = str(selector.get("providerId") or "").strip()
        if provider_id:
            parts.append(f"provider={provider_id}")
        materialization = str(
            selector.get("runtimeMaterializationMode") or ""
        ).strip()
        if materialization:
            parts.append(f"materialization={materialization}")
        tags_any = selector.get("tagsAny") or []
        tags_all = selector.get("tagsAll") or []
        if tags_any:
            parts.append(f"tags_any={','.join(str(tag) for tag in tags_any)}")
        if tags_all:
            parts.append(f"tags_all={','.join(str(tag) for tag in tags_all)}")
        return ", ".join(parts) if parts else "selector=auto"

    def _build_provider_slot_waiting_reason(
        self,
        *,
        runtime_id: str,
        request: AgentExecutionRequest,
    ) -> str:
        try:
            use_canonical = workflow.patched(CANONICAL_WAITING_STATE_PATCH_ID)
        except Exception:
            use_canonical = False
        if use_canonical:
            return canonical_waiting_reason("awaiting_provider_capacity")
        intent = self._provider_slot_intent_summary(request)
        return (
            "Waiting for provider profile slot; "
            f"runtime={runtime_id}; {intent}; missing_condition=capacity_or_cooldown."
        )

    def _build_manager_slot_waiting_reason(
        self,
        *,
        runtime_id: str,
        request: AgentExecutionRequest,
        manager_state: Mapping[str, Any],
    ) -> str:
        """Describe the manager-owned condition that is blocking slot assignment."""

        # MoonLadderStudios/MoonMind#1130 R5: queue position requires
        # ordered current evidence. An unordered pending queue never lends
        # its index as a display position.
        queue_number: int | None = None
        if manager_state.get("pending_requests_ordered") is True:
            queue_position = manager_state.get("requester_queue_position")
            if isinstance(queue_position, int) and queue_position > 0:
                queue_number = queue_position
        try:
            use_canonical = workflow.patched(CANONICAL_WAITING_STATE_PATCH_ID)
        except Exception:
            use_canonical = False
        if use_canonical:
            # MoonLadderStudios/MoonMind#1130: map only evidence-backed
            # conditions to the canonical wait vocabulary. An explicit
            # missing profile is a validation/setup condition, never another
            # account's capacity. Maintenance, cleanup-pending and cooldown
            # each require their owning observation; unknown remains without
            # a fabricated capacity claim at the detail layer below.
            if manager_state.get("requested_profile_missing") is True:
                return canonical_waiting_reason(
                    "awaiting_provider_validation", queue_position=queue_number
                )
            profile = manager_state.get("requested_profile")
            if isinstance(profile, Mapping):
                if profile.get("enabled") is False or profile.get("launch_ready") is False:
                    return canonical_waiting_reason(
                        "awaiting_provider_validation", queue_position=queue_number
                    )
                maintenance_waiters = profile.get("maintenance_waiters")
                if profile.get("maintenance_waiter_position") is not None or (
                    isinstance(maintenance_waiters, int) and maintenance_waiters > 0
                ):
                    return canonical_waiting_reason(
                        "awaiting_profile_maintenance", queue_position=queue_number
                    )
                if (
                    profile.get("requester_cleanup_requested") is True
                    or profile.get("requester_unresolved_release") is True
                    or manager_state.get("requester_cleanup_requested") is True
                    or manager_state.get("requester_unresolved_release") is True
                    or (
                        isinstance(profile.get("profile_cleanup_pending_count"), int)
                        and profile.get("profile_cleanup_pending_count") > 0
                    )
                    or (
                        isinstance(profile.get("profile_unresolved_release_count"), int)
                        and profile.get("profile_unresolved_release_count") > 0
                    )
                ):
                    return canonical_waiting_reason(
                        "cleanup_pending", queue_position=queue_number
                    )
                profile_deadline = str(profile.get("cooldown_until") or "").strip()
                if profile_deadline:
                    return canonical_waiting_reason(
                        "provider_cooldown",
                        queue_position=queue_number,
                        cooldown_until=profile_deadline,
                    )
                scope = profile.get("capacity_scope")
                if isinstance(scope, Mapping) and profile.get("scope_known") is True:
                    scope_deadline = str(scope.get("cooldown_until") or "").strip()
                    if scope_deadline:
                        return canonical_waiting_reason(
                            "provider_cooldown",
                            queue_position=queue_number,
                            cooldown_until=scope_deadline,
                        )
            return canonical_waiting_reason(
                "awaiting_provider_capacity", queue_position=queue_number
            )
        intent = self._provider_slot_intent_summary(request)
        queue_position = manager_state.get("requester_queue_position")
        queue_suffix = (
            f"; queue_position={queue_position}"
            if isinstance(queue_position, int) and queue_position > 0
            else ""
        )
        profile = manager_state.get("requested_profile")
        if not isinstance(profile, Mapping):
            return (
                "Waiting in MoonMind provider profile queue; "
                f"runtime={runtime_id}; {intent}; missing_condition=manager_queue"
                f"{queue_suffix}."
            )

        profile_id = str(profile.get("profile_id") or "").strip()
        profile_suffix = f"; profile={profile_id}" if profile_id else ""
        slots_in_use = profile.get("current_leases_count")
        max_parallel_runs = profile.get("max_parallel_runs")
        if profile.get("enabled") is False or profile.get("launch_ready") is False:
            return (
                "Waiting for provider profile readiness; "
                f"runtime={runtime_id}; {intent}{profile_suffix}; "
                f"missing_condition=profile_not_launch_ready{queue_suffix}."
            )

        cooldown_until = str(profile.get("cooldown_until") or "").strip()
        if cooldown_until:
            return (
                "Waiting for provider cooldown to expire; "
                f"runtime={runtime_id}; {intent}{profile_suffix}; "
                f"missing_condition=provider_cooldown; cooldown_until={cooldown_until}"
                f"{queue_suffix}."
            )

        if (
            isinstance(slots_in_use, int)
            and isinstance(max_parallel_runs, int)
            and slots_in_use >= max_parallel_runs
        ):
            return (
                "Waiting for MoonMind provider profile slot; "
                f"runtime={runtime_id}; {intent}{profile_suffix}; "
                "missing_condition=moonmind_slot_capacity; "
                f"slots_in_use={slots_in_use}; max_parallel_runs={max_parallel_runs}"
                f"{self._effective_capacity_suffix(profile)}{queue_suffix}."
            )

        return (
            "Waiting in MoonMind provider profile queue; "
            f"runtime={runtime_id}; {intent}{profile_suffix}; "
            f"missing_condition=manager_queue{queue_suffix}."
        )

    @staticmethod
    def _effective_capacity_suffix(profile: Mapping[str, Any]) -> str:
        """Name the effective provider limit when it is below the ceiling.

        MoonLadderStudios/MoonMind#3878 AC11: the reason must distinguish the
        operator's configured ceiling from a lower effective limit applied
        after rate limiting, without leaking provider or credential identity.
        """

        effective = profile.get("effective_capacity")
        configured = profile.get("configured_capacity", profile.get("max_parallel_runs"))
        if (
            not isinstance(effective, int)
            or not isinstance(configured, int)
            or effective >= configured
        ):
            return ""
        return (
            f"; effective_capacity={effective}"
            "; limiting_layer=provider_adaptive_backpressure"
        )

    @staticmethod
    def _resiliency_policy_for_request(
        request: AgentExecutionRequest,
        *,
        use_extended_claude_no_progress_window: bool = True,
    ) -> dict[str, Any]:
        """Return runtime-specific retry and stuck-detection policy metadata."""

        agent_id = _normalize_agent_runtime_id(request.agent_id)
        if request.agent_kind == "external":
            return {
                "runtime": agent_id or request.agent_id,
                "noProgressTimeoutSeconds": _DEFAULT_NO_PROGRESS_TIMEOUT_SECONDS,
                "stuckAction": "request_intervention",
                "retryPolicy": "generic_external_polling",
            }

        runtime_id = MoonMindAgentRun._managed_runtime_id(request.agent_id)
        if runtime_id == "codex_cli":
            return {
                "runtime": runtime_id,
                "noProgressTimeoutSeconds": 1800,
                "stuckAction": "request_intervention",
                "retryPolicy": "session_turn_self_heal_then_cooldown_retry",
            }
        if runtime_id == "claude_code":
            no_progress_timeout_seconds = 1500
            no_progress_grace_seconds = 600
            if use_extended_claude_no_progress_window:
                no_progress_timeout_seconds = _CLAUDE_CODE_NO_PROGRESS_TIMEOUT_SECONDS
                no_progress_grace_seconds = _CLAUDE_CODE_NO_PROGRESS_GRACE_SECONDS
            return {
                "runtime": runtime_id,
                "noProgressTimeoutSeconds": no_progress_timeout_seconds,
                "noProgressGraceSeconds": no_progress_grace_seconds,
                "stuckAction": "request_intervention",
                "retryPolicy": "managed_runtime_polling_with_profile_cooldown",
            }
        return {
            "runtime": runtime_id,
            "noProgressTimeoutSeconds": _DEFAULT_NO_PROGRESS_TIMEOUT_SECONDS,
            "noProgressGraceSeconds": 300,
            "stuckAction": "request_intervention",
            "retryPolicy": "managed_runtime_polling_with_profile_cooldown",
        }

    def _refresh_selection_after_slot_assignment(
        self,
        request: AgentExecutionRequest,
        *,
        use_extended_claude_no_progress_window: bool,
    ) -> dict[str, Any]:
        """Refresh launch metadata and policy from the assigned selection."""

        if request.step_execution is not None:
            runtime_selection = dict(request.step_execution.runtime_selection or {})
            runtime_selection["runtimeId"] = request.agent_id
            if request.execution_profile_ref:
                runtime_selection["executionProfileRef"] = (
                    request.execution_profile_ref
                )
            else:
                runtime_selection.pop("executionProfileRef", None)
            request.step_execution.runtime_selection = runtime_selection
        return self._resiliency_policy_for_request(
            request,
            use_extended_claude_no_progress_window=(
                use_extended_claude_no_progress_window
            ),
        )

    @staticmethod
    def _status_progress_signature(status_obj: AgentRunStatusModel) -> tuple[Any, ...]:
        metadata = status_obj.metadata if isinstance(status_obj.metadata, Mapping) else {}
        progress_keys = (
            "providerStatus",
            "normalizedStatus",
            "progress",
            "progressPercent",
            "lastEventId",
            "latestActivityId",
            "latestAgentQuestion",
            "trackingRef",
            "externalUrl",
            "updatedAt",
            "lastUpdatedAt",
            "lastOutputAt",
            "lastLogAt",
            "lastLogOffset",
            "finishedAt",
            "exitCode",
            "stdoutArtifactRef",
            "stderrArtifactRef",
            "diagnosticsRef",
            "observabilityEventsRef",
            "activeTurnId",
        )
        return (
            status_obj.status,
            tuple((key, str(metadata.get(key))) for key in progress_keys if key in metadata),
        )

    @staticmethod
    def _max_no_progress_polls(
        *,
        policy: Mapping[str, Any],
        poll_interval: int,
    ) -> int:
        timeout_seconds = int(
            policy.get("noProgressTimeoutSeconds")
            or _DEFAULT_NO_PROGRESS_TIMEOUT_SECONDS
        )
        return max(1, timeout_seconds // max(1, poll_interval))

    @staticmethod
    def _no_progress_grace_seconds(policy: Mapping[str, Any]) -> int:
        return max(0, int(policy.get("noProgressGraceSeconds") or 0))

    @staticmethod
    def _effective_deadline_seconds(
        *,
        budget: ExecutionBudget,
        elapsed_seconds: float,
        idle_progress_seconds: float | None,
    ) -> float:
        """Seconds-from-start at which the run must stop, given current progress.

        Below the base window this is the base window. Once the base window has
        elapsed while progress is still fresh, the deadline rolls forward to the
        moment progress *would* go stale, capped at the hard ceiling.

        Every remaining-time computation in the poll loop derives from this, so a
        run that has earned an extension is not cut short by a poll wait or a
        status-activity budget that still believes the base window is the end.
        It agrees with :func:`evaluate_execution_budget` by construction: that
        function returns a non-``continue`` verdict exactly when ``elapsed_seconds``
        has reached the deadline this returns.
        """

        return budget.deadline_seconds(
            None
            if idle_progress_seconds is None
            else elapsed_seconds - idle_progress_seconds
        )

    @staticmethod
    def _publish_execution_budget(
        *,
        request: AgentExecutionRequest,
        budget: ExecutionBudget,
        progress_aware: bool,
    ) -> None:
        """Republish the resolved budget into the request the launcher receives.

        The supervisor must extend and terminate on the same numbers the workflow
        enforces, so the whole budget travels — not just the base window.
        Publishing only the base window would let the process be killed at the
        base budget even though the workflow had granted an extension.

        The *mode* travels too. A history that predates the progress-aware patch
        keeps its flat deadline, and the launch activity re-resolves the budget
        from this policy on every launch and retry — including retries that run
        after the progress-aware deployment. Publishing only the base window
        there would let the activity derive a progress-aware ceiling the workflow
        never granted: the workflow would time out at the base window and release
        the provider slot while the supervisor carried the process on to that
        derived ceiling, leaving untracked work running against a profile already
        handed to another run. Publishing the flat budget explicitly keeps the
        two deadlines the same boundary.

        Adding keys keeps the launch payload backward-compatible: a worker that
        does not read them resolves the same defaults from the base window.
        """

        published: dict[str, Any] = {
            **(request.timeout_policy or {}),
            "timeout_seconds": budget.base_seconds,
        }
        published.update(
            (budget if progress_aware else budget.as_flat()).as_timeout_policy()
        )
        request.timeout_policy = published

    @staticmethod
    def _budget_idle_progress_seconds(
        *,
        progress_aware: bool,
        last_progress_at: datetime | None,
        now: datetime,
    ) -> float | None:
        """How long ago progress was last observed, or ``None`` if never.

        ``None`` is not evidence of health — it makes the budget behave exactly
        as the old flat deadline did. Only positively observed progress buys an
        extension, and a run replaying from before the progress-aware patch never
        observes any.
        """

        if not progress_aware or last_progress_at is None:
            return None
        return max(0.0, (now - last_progress_at).total_seconds())

    @classmethod
    def _budget_deadline_for(
        cls,
        *,
        budget: ExecutionBudget,
        progress_aware: bool,
        elapsed_seconds: float,
        idle_progress_seconds: float | None,
    ) -> float:
        """Seconds-from-start the run may currently reach.

        Every remaining-time computation in the poll loop derives from this, so a
        run that earned an extension is not cut short by a poll wait or a status
        budget that still believes the base window is the end.
        """

        if not progress_aware:
            return float(budget.base_seconds)
        return cls._effective_deadline_seconds(
            budget=budget,
            elapsed_seconds=elapsed_seconds,
            idle_progress_seconds=idle_progress_seconds,
        )

    @staticmethod
    def _budget_verdict_for(
        *,
        budget: ExecutionBudget,
        progress_aware: bool,
        elapsed_seconds: float,
        idle_progress_seconds: float | None,
    ) -> ExecutionBudgetVerdict:
        """Whether the execution budget still permits the run to continue."""

        if not progress_aware:
            return (
                "continue"
                if elapsed_seconds < budget.base_seconds
                else "expired_no_progress"
            )
        return evaluate_execution_budget(
            budget=budget,
            elapsed_seconds=elapsed_seconds,
            idle_progress_seconds=idle_progress_seconds,
        )

    @staticmethod
    def _budget_expiry_detail_for(
        *,
        budget: ExecutionBudget,
        progress_aware: bool,
        verdict: ExecutionBudgetVerdict,
    ) -> str:
        """Operator-facing reason the budget ended the run.

        A run that was extended for observed progress and then hit the ceiling is
        never described as having made no progress: the two outcomes call for
        different operator responses (raise the ceiling versus investigate a
        wedged runtime).
        """

        if verdict == "expired_max_budget":
            return (
                "was still making progress but reached its maximum execution "
                f"budget of {budget.max_seconds}s"
            )
        if progress_aware:
            return (
                "made no observable progress for "
                f"{budget.progress_stall_seconds}s and exceeded its "
                "execution budget"
            )
        return "made no observable progress and exceeded its execution budget"

    @staticmethod
    def _result_requires_provider_cooldown(result: AgentRunResult | None) -> bool:
        if (
            result is None
            or result.retry_disposition != "wait"
            or result.execution_state == "delivery_unknown"
        ):
            return False
        metadata = result.metadata if isinstance(result.metadata, Mapping) else {}
        provider_failure_event = provider_failure_event_from_metadata(
            result.provider_failure or metadata.get("providerFailure")
        )
        if provider_failure_event is not None:
            return provider_failure_event_requires_cooldown(provider_failure_event)
        return provider_error_requires_cooldown(
            provider_error_code=result.provider_error_code,
            retry_recommendation=result.retry_recommendation,
        )

    def _intervention_result(
        self,
        *,
        summary: str,
        request: AgentExecutionRequest,
        metadata: Mapping[str, Any] | None = None,
    ) -> AgentRunResult:
        result_metadata = {
            "status": "intervention_requested",
            "agentId": request.agent_id,
            "agentKind": request.agent_kind,
        }
        if self.run_id:
            result_metadata["runId"] = self.run_id
        if metadata:
            result_metadata.update(dict(metadata))
        return AgentRunResult(
            summary=summary,
            failureClass="user_error",
            providerErrorCode="intervention_requested",
            metadata=result_metadata,
        )

    def _timed_out_result(
        self,
        *,
        request: AgentExecutionRequest,
        timeout_seconds: float,
        detail: str,
        elapsed_seconds: float | None = None,
        budget: ExecutionBudget | None = None,
        verdict: ExecutionBudgetVerdict | None = None,
    ) -> AgentRunResult:
        """Build a failed result for an agent-run timeout with an actionable summary.

        ``failure_class`` stays ``execution_error`` so retry/category/billing
        semantics are unchanged; this only guarantees a non-empty, descriptive
        ``summary`` so downstream operator surfaces never collapse to the bare
        ``execution_error`` token (the runtime emits no summary of its own when
        the turn is aborted by a timeout).
        """
        elapsed_text = (
            f" after {int(elapsed_seconds)}s"
            if elapsed_seconds is not None
            else ""
        )
        summary = (
            f"Managed agent run {detail}{elapsed_text} "
            f"(execution budget {int(timeout_seconds)}s). No completed turn or "
            "result was produced; retry or human intervention is required."
        )
        metadata: dict[str, Any] = {
            "reason": "timed_out",
            "timeoutSeconds": int(timeout_seconds),
            "agentId": request.agent_id,
            "agentKind": request.agent_kind,
        }
        if elapsed_seconds is not None:
            metadata["elapsedSeconds"] = int(elapsed_seconds)
        if budget is not None:
            # Record the budget the decision was made against so an operator can
            # tell "raise the ceiling" from "the runtime went quiet" without
            # reconstructing it from logs.
            metadata["executionBudget"] = {
                "baseSeconds": budget.base_seconds,
                "maxSeconds": budget.max_seconds,
                "progressStallSeconds": budget.progress_stall_seconds,
            }
            metadata["budgetExtendedForProgress"] = (
                elapsed_seconds is not None
                and elapsed_seconds >= budget.base_seconds
                and verdict == "expired_max_budget"
            )
        if verdict is not None:
            metadata["budgetVerdict"] = verdict
        return AgentRunResult(
            summary=summary,
            failure_class="execution_error",
            metadata=metadata,
        )

    async def _send_turn_within_budget(
        self,
        request_payload: Any,
        *,
        timeout_seconds: float,
        overall_start: datetime,
    ) -> Any:
        """Dispatch the managed-session turn activity under a workflow-side budget.

        The codex turn runs as a single long-blocking ``agent_runtime.send_turn``
        activity, so while the workflow is parked on that await it cannot run its
        own elapsed/no-progress checks; it relies solely on the activity's
        server-side timeout. When that timer is not enforced promptly a stuck or
        parked turn can run far past its budget before failing. Race the turn
        against a deterministic workflow timer so it is aborted at its budget.

        On deadline a typed ``ApplicationError`` is raised; it flows through the
        adapter's failure path so the operator gets a real summary rather than a
        bare ``execution_error``. Real activity errors/completions are returned or
        re-raised unchanged so existing retry/empty-turn handling is preserved.
        """
        turn_coro = self._execute_routed_activity(
            "agent_runtime.send_turn",
            request_payload,
            cancellation_type=ActivityCancellationType.TRY_CANCEL,
        )
        if not workflow.patched(MANAGED_SESSION_TURN_DEADLINE_PATCH_ID):
            return await turn_coro
        remaining = timeout_seconds - (workflow.now() - overall_start).total_seconds()
        deadline = max(remaining, _MIN_MANAGED_TURN_DEADLINE_SECONDS)
        turn_task = asyncio.create_task(turn_coro)
        try:
            await workflow.wait_condition(
                lambda: turn_task.done(),
                timeout=timedelta(seconds=deadline),
            )
        except asyncio.TimeoutError:
            turn_task.cancel()
            raise ApplicationError(
                f"Managed-session turn exceeded its {int(deadline)}s budget "
                "without completing; the turn was aborted and requires retry or "
                "human intervention.",
                type="ManagedSessionTurnDeadlineExceeded",
                non_retryable=True,
            )
        return turn_task.result()

    def _enrich_result_metadata(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult | None,
        include_parent_execution: bool = False,
    ) -> AgentRunResult | None:
        if result is None:
            return result

        metadata = dict(result.metadata or {})
        if workflow.patched(TRUSTED_EXECUTION_ARTIFACT_HANDOFF_PATCH_ID):
            # Execution links grant artifact access. Provider result metadata
            # cannot nominate another workflow as the owning parent or child.
            metadata["childWorkflowId"] = workflow.info().workflow_id
            metadata["childRunId"] = workflow.info().run_id
            metadata.pop("parentWorkflowId", None)
            metadata.pop("parentRunId", None)
            if include_parent_execution and request.step_execution is not None:
                metadata["parentWorkflowId"] = request.step_execution.workflow_id
                metadata["parentRunId"] = request.step_execution.run_id
            if workflow.patched(TEMPORAL_PARENT_ARTIFACT_HANDOFF_PATCH_ID):
                metadata.pop("parentTemporalRunId", None)
                info = workflow.info()
                parent = getattr(info, "parent", None)
                if (
                    include_parent_execution
                    and request.step_execution is not None
                    and parent is not None
                    and parent.workflow_id == request.step_execution.workflow_id
                    and parent.namespace == info.namespace
                ):
                    # Checkpoint Branch turns retain a semantic Step Execution
                    # run ID. Server ancestry uses the parent's Temporal UUID;
                    # keep both rather than rewriting durable execution links.
                    metadata["parentTemporalRunId"] = parent.run_id
        else:
            # Preserve the recorded activity payload of retained histories.
            metadata.setdefault("childWorkflowId", workflow.info().workflow_id)
            metadata.setdefault("childRunId", workflow.info().run_id)
            if include_parent_execution and request.step_execution is not None:
                metadata.setdefault(
                    "parentWorkflowId",
                    request.step_execution.workflow_id,
                )
                metadata.setdefault(
                    "parentRunId",
                    request.step_execution.run_id,
                )
        self._record_provider_native_pr_metadata(
            request=request,
            metadata=metadata,
        )
        if request.workspace_spec:
            workspace_spec = dict(request.workspace_spec)
            metadata.setdefault("workspaceSpec", workspace_spec)
            for key in (
                "workspaceLocator",
                "workspacePath",
                "workspaceRootRef",
                "workspaceRoot",
                "baseCommit",
                "workspaceCheckpointKind",
                "checkpointKind",
            ):
                value = workspace_spec.get(key)
                if value is not None:
                    metadata.setdefault(key, value)

        agent_run_id = ""
        if request.managed_session is not None:
            agent_run_id = str(request.managed_session.agent_run_id or "").strip()
            metadata["managedSession"] = request.managed_session.model_dump(
                mode="json",
                by_alias=True,
            )
            if request.instruction_ref:
                _setdefault_compact_ref_metadata(
                    metadata,
                    "instructionRef",
                    request.instruction_ref,
                )
            if request.resolved_skillset_ref:
                _setdefault_compact_ref_metadata(
                    metadata,
                    "resolvedSkillsetRef",
                    request.resolved_skillset_ref,
                )
        elif request.agent_kind == "managed":
            agent_run_id = str(self.run_id or "").strip()

        if agent_run_id:
            metadata.setdefault("agentRunId", agent_run_id)

        # MoonLadderStudios/MoonMind#4640: a managed launch's
        # execution_profile_ref is the Provider Profile the manager granted, so
        # the parent can record a selection that was still pending at admission.
        provider_profile_id = str(request.execution_profile_ref or "").strip()
        if request.agent_kind == "managed" and provider_profile_id:
            metadata.setdefault("providerProfileId", provider_profile_id)
            snapshot = self._profile_snapshots.get(provider_profile_id) or {}
            provider_profile_label = str(
                snapshot.get("account_label") or snapshot.get("provider_label") or ""
            ).strip()
            if provider_profile_label:
                metadata.setdefault("providerProfileLabel", provider_profile_label)

        if request.agent_kind == "managed":
            runtime_id = (
                request.managed_session.runtime_id
                if request.managed_session is not None
                else request.agent_id
            )
            capabilities = resolve_runtime_execution_capabilities(runtime_id)
            metadata["agentKind"] = request.agent_kind
            metadata["agentId"] = capabilities.runtime_id
            metadata["runtimeCapabilities"] = capabilities.model_dump(
                by_alias=True,
                mode="json",
            )
            if (
                capabilities.workspace_authority == "managed_runtime"
                and agent_run_id
            ):
                metadata["workspaceLocator"] = {
                    "kind": "managed_runtime",
                    "runtimeId": capabilities.runtime_id,
                    "agentRunId": agent_run_id,
                    "relativePath": "repo",
                }
                for legacy_path_key in (
                    "workspacePath",
                    "workspace_path",
                    "workspaceRoot",
                    "workspace_root",
                ):
                    metadata.pop(legacy_path_key, None)
                nested_workspace_spec = metadata.get("workspaceSpec")
                if isinstance(nested_workspace_spec, Mapping):
                    sanitized_workspace_spec = dict(nested_workspace_spec)
                    for legacy_path_key in (
                        "workspacePath",
                        "workspace_path",
                        "workspaceRoot",
                        "workspace_root",
                    ):
                        sanitized_workspace_spec.pop(legacy_path_key, None)
                    metadata["workspaceSpec"] = sanitized_workspace_spec

        request_params = (
            request.parameters if isinstance(request.parameters, Mapping) else {}
        )
        selected_skill = _request_selected_skill(request)
        if selected_skill:
            moonmind_payload = (
                metadata.get("moonmind")
                if isinstance(metadata.get("moonmind"), dict)
                else {}
            )
            moonmind_payload.setdefault("selectedSkill", selected_skill)
            metadata["moonmind"] = moonmind_payload
        if str(selected_skill or "").strip().lower() == "moonspec-verify":
            if request_params.get("acceptanceContract") == "acceptance/v1":
                metadata["acceptanceContract"] = "acceptance/v1"
            if request_params.get("acceptanceScopeContract") == "source-bound/v1":
                # Only the parent workflow's admitted source refs may control
                # publication. Runtime output is evidence, not source authority.
                # The request marker is versioned by the parent so retained
                # histories keep their recorded Activity arguments.
                metadata["acceptanceScopeContract"] = "source-bound/v1"
                for key in (
                    "assessmentArtifactRef", "briefArtifactRef",
                    "evidenceSetDigest", "evidenceManifestRef",
                ):
                    value = request_params.get(key)
                    if isinstance(value, str) and value.strip():
                        metadata[key] = value.strip()
                    else:
                        metadata.pop(key, None)
                for key in ("evidenceSet", "acceptanceSubject"):
                    value = request_params.get(key)
                    if isinstance(value, Mapping):
                        metadata[key] = dict(value)
                    else:
                        metadata.pop(key, None)
            for key in (
                "verify_artifact_path",
                "verifyArtifactPath",
                "verification_artifact_path",
                "verificationArtifactPath",
            ):
                value = request_params.get(key)
                if isinstance(value, str) and value.strip():
                    metadata["verify_artifact_path"] = value.strip()
                    break
        # Surface the assessment handoff path so publish_artifacts can publish the
        # verdict JSON as a durable artifact ref. Only the initial-assessment step
        # propagates this parameter (see _ensure_assessment_parameters), so no
        # skill gate is needed here.
        for key in ("assessment_artifact_path", "assessmentArtifactPath"):
            value = request_params.get(key)
            if isinstance(value, str) and value.strip():
                metadata["assessment_artifact_path"] = value.strip()
                break
        # A security planning step's draft, published for security.plan, and
        # a plan run job's outcome record, published for security.assess.
        for key in ("securityPlanDraftPath", "securityPlanJobPath"):
            value = request_params.get(key)
            if isinstance(value, str) and value.strip():
                metadata[key] = value.strip()
        for key in ("brief_artifact_path", "briefArtifactPath"):
            value = request_params.get(key)
            if isinstance(value, str) and value.strip():
                metadata["brief_artifact_path"] = value.strip()
                break
        request_metadata = request_params.get("metadata")
        request_moonmind = (
            request_metadata.get("moonmind")
            if isinstance(request_metadata, Mapping)
            else None
        )
        parent_prepared_context = (
            request_moonmind.get("preparedContext")
            if isinstance(request_moonmind, Mapping)
            and isinstance(request_moonmind.get("preparedContext"), Mapping)
            else None
        )
        if parent_prepared_context is not None:
            moonmind_payload = (
                metadata.get("moonmind")
                if isinstance(metadata.get("moonmind"), dict)
                else {}
            )
            moonmind_payload["preparedContext"] = dict(parent_prepared_context)
            metadata["moonmind"] = moonmind_payload

        step_ledger_context = _request_step_ledger_context(request)
        report_output_context = (
            request.parameters.get("reportOutput")
            if isinstance(request.parameters, Mapping)
            else None
        )
        if step_ledger_context is not None:
            moonmind_payload = (
                metadata.get("moonmind")
                if isinstance(metadata.get("moonmind"), dict)
                else {}
            )
            moonmind_payload["stepLedger"] = step_ledger_context
            metadata["moonmind"] = moonmind_payload
        if isinstance(report_output_context, Mapping):
            moonmind_payload = (
                metadata.get("moonmind")
                if isinstance(metadata.get("moonmind"), dict)
                else {}
            )
            moonmind_payload["reportOutput"] = dict(report_output_context)
            metadata["moonmind"] = moonmind_payload

        if workflow.patched(STORY_BREAKDOWN_ARTIFACT_HANDOFF_PATCH_ID):
            params = (
                request.parameters if isinstance(request.parameters, Mapping) else {}
            )
            story_output_context = (
                params.get("storyOutput")
                if isinstance(params.get("storyOutput"), Mapping)
                else params.get("story_output")
                if isinstance(params.get("story_output"), Mapping)
                else None
            )

            def _story_path_param(camel_key: str, snake_key: str) -> str:
                return str(
                    params.get(camel_key)
                    or params.get(snake_key)
                    or (
                        story_output_context.get(camel_key)
                        if isinstance(story_output_context, Mapping)
                        else ""
                    )
                    or (
                        story_output_context.get(snake_key)
                        if isinstance(story_output_context, Mapping)
                        else ""
                    )
                    or ""
                ).strip()

            story_breakdown_path = _story_path_param(
                "storyBreakdownPath",
                "story_breakdown_path",
            )
            story_breakdown_markdown_path = _story_path_param(
                "storyBreakdownMarkdownPath",
                "story_breakdown_markdown_path",
            )
            if story_breakdown_path:
                metadata.setdefault("storyBreakdownPath", story_breakdown_path)
            if story_breakdown_markdown_path:
                metadata.setdefault(
                    "storyBreakdownMarkdownPath",
                    story_breakdown_markdown_path,
                )
            if story_output_context is not None and (
                story_breakdown_path or story_breakdown_markdown_path
            ):
                story_output_metadata = (
                    dict(metadata.get("storyOutput"))
                    if isinstance(metadata.get("storyOutput"), Mapping)
                    else dict(story_output_context)
                )
                if story_breakdown_path:
                    story_output_metadata.setdefault(
                        "storyBreakdownPath",
                        story_breakdown_path,
                    )
                if story_breakdown_markdown_path:
                    story_output_metadata.setdefault(
                        "storyBreakdownMarkdownPath",
                        story_breakdown_markdown_path,
                    )
                metadata["storyOutput"] = story_output_metadata

        return result.model_copy(update={"metadata": metadata})

    async def _publish_terminal_result_with_compacted_replay_cleanup(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult,
        manager_handle: Any | None = None,
    ) -> AgentRunResult:
        terminal_result = await self._publish_terminal_result(
            request=request,
            result=result,
        )
        if (
            self._terminal_result_payload_compacted_for_history
            and request.agent_kind == "managed"
            and request.execution_profile_ref
        ):
            handle = manager_handle
            if handle is None:
                runtime_id = self._managed_runtime_id(request.agent_id)
                manager_id = self._manager_workflow_id(runtime_id)
                handle = workflow.get_external_workflow_handle(manager_id)
            # Preserve replay for histories where oversized terminal metadata
            # raised after artifact publication and the old exception cleanup
            # emitted this idempotent slot release before failing the task.
            await handle.signal(
                "release_slot",
                self._release_slot_payload(
                    profile_id=request.execution_profile_ref,
                    request=request,
                ),
            )
            self._terminal_result_payload_compacted_for_history = False
        return terminal_result

    async def _recover_optional_report(
        self, *, request: AgentExecutionRequest, result: AgentRunResult
    ) -> AgentRunResult:
        report = request.parameters.get("reportOutput")
        if (
            not isinstance(report, Mapping)
            or report.get("enabled") is not True
            or report.get("required") is not False
            or report.get("reportType") != "optional_quality_review"
            or result.metadata.get("primaryReportRef")
            or not workflow.patched(OPTIONAL_REPORT_RECOVERY_PATCH_ID)
        ):
            return result
        try:
            info = workflow.info()
            bundle = await self._execute_routed_activity(
                "artifact.publish_report_bundle",
                build_agent_report_bundle(
                    result.model_dump(mode="json", by_alias=True),
                    fallback_execution={
                        "namespace": info.namespace,
                        "workflow_id": info.workflow_id,
                        "run_id": info.run_id,
                    },
                ),
                retry_policy=RetryPolicy(maximum_attempts=2),
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
            )
            primary = (
                bundle.get("primary_report_ref")
                if isinstance(bundle, Mapping)
                else None
            )
            if not isinstance(primary, Mapping) or not primary.get("artifact_id"):
                raise ValueError("report recovery returned no primary report reference")
        except (ExecutionBudgetExhausted, ActivityError, ValueError) as exc:
            if is_cancelled_exception(exc):
                raise
            self._get_logger().warning(
                "Optional report recovery was not confirmed; retaining the original result.",
                exc_info=True,
            )
            return result.model_copy(
                update={
                    "metadata": {
                        **result.metadata,
                        "terminalSaveIncomplete": True,
                        "reportRecoveryError": redact_sensitive_text(
                            str(getattr(exc, "cause", None) or exc)
                        )[:1000]
                        or type(exc).__name__,
                    }
                }
            )
        return result.model_copy(
            update={
                "metadata": {
                    **result.metadata,
                    "reportBundle": bundle,
                    "primaryReportRef": primary["artifact_id"],
                }
            }
        )

    async def _publish_terminal_result(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult,
    ) -> AgentRunResult:
        result = self._with_dispatch_pool_context(result)
        context = getattr(self, "_execution_budget", None)
        if context is not None:
            result = result.model_copy(
                update={
                    "metadata": {
                        **result.metadata,
                        "executionBudget": context.model_dump(
                            mode="json", by_alias=True
                        ),
                    }
                }
            )
            if (
                context.finishing_deadline is not None
                and context.remaining_seconds(workflow.now(), finishing=True) <= 0
            ):
                self.final_result = result.model_copy(
                    update={
                        "metadata": {**result.metadata, "terminalSaveIncomplete": True}
                    }
                )
                return self.final_result
        self._terminal_result_payload_compacted_for_history = False
        self.final_result = self._enrich_result_metadata(
            request=request,
            result=result,
            include_parent_execution=workflow.patched(
                PARENT_EXECUTION_ARTIFACT_HANDOFF_PATCH_ID
            ),
        )
        publish_payload = self.final_result.model_dump(mode="json", by_alias=True)
        try:
            self.final_result = AgentRunResult(**publish_payload)
        except ValueError:
            compacted_payload = (
                compact_agent_run_result_payload_for_workflow_history(
                    publish_payload
                )
            )
            if compacted_payload == publish_payload:
                raise
            # Validate before scheduling the typed activity. Pydantic model_copy
            # intentionally skips validation, so metadata accumulated across
            # fetch-result, terminal-evidence, and workflow enrichment can exceed
            # the AgentRunResult boundary even though every individual producer
            # returned a valid result.
            self.final_result = AgentRunResult(**compacted_payload)
        try:
            enriched_result = await self._execute_routed_activity(
                "agent_runtime.publish_artifacts",
                self.final_result,
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                **(
                    # This Activity can commit several durable artifacts before
                    # losing its reply. Its writes do not have an idempotent
                    # replay contract, so an uncertain save must remain visible
                    # rather than repeating those effects in a transport retry.
                    {"retry_policy": RetryPolicy(maximum_attempts=1)}
                    if context is not None
                    else {}
                ),
            )
        except (ExecutionBudgetExhausted, ActivityError) as exc:
            context = getattr(self, "_execution_budget", None)
            if context is None:
                raise
            self._get_logger().warning(
                "Terminal artifact saving was not confirmed; preserving the terminal result.",
                exc_info=True,
            )
            self.final_result = self.final_result.model_copy(
                update={
                    "metadata": {
                        **self.final_result.metadata,
                        "terminalSaveIncomplete": True,
                        "executionBudget": context.model_dump(
                            mode="json", by_alias=True
                        ),
                    }
                }
            )
            if not is_cancelled_exception(exc):
                self.final_result = await self._recover_optional_report(
                    request=request, result=self.final_result
                )
            return self.final_result
        if isinstance(enriched_result, AgentRunResult):
            self.final_result = enriched_result
        elif isinstance(enriched_result, dict):
            if (
                "diagnosticsRef" in enriched_result
                and "diagnostics_ref" in enriched_result
            ):
                del enriched_result["diagnostics_ref"]
            try:
                self.final_result = AgentRunResult(**enriched_result)
            except ValueError:
                compacted_result = (
                    compact_agent_run_result_payload_for_workflow_history(
                        enriched_result
                    )
                )
                if compacted_result == enriched_result:
                    raise
                self._terminal_result_payload_compacted_for_history = True
                self.final_result = AgentRunResult(**compacted_result)
        self.final_result = await self._recover_optional_report(
            request=request, result=self.final_result
        )
        return self.final_result

    def _record_provider_native_pr_metadata(
        self,
        *,
        request: AgentExecutionRequest,
        metadata: dict[str, Any],
    ) -> None:
        if request.agent_kind != "external":
            return

        existing = metadata.get("providerNativePullRequest")
        existing_map = existing if isinstance(existing, Mapping) else {}
        raw_url = (
            existing_map.get("url")
            or existing_map.get("pullRequestUrl")
            or metadata.get("pullRequestUrl")
            or metadata.get("prUrl")
        )
        pull_request_url = str(raw_url or "").strip()
        if not pull_request_url:
            return

        workspace_spec = request.workspace_spec or {}
        parameters = (
            request.parameters if isinstance(request.parameters, Mapping) else {}
        )

        def _text(*values: Any) -> str | None:
            for value in values:
                candidate = str(value or "").strip()
                if candidate:
                    return candidate
            return None

        head_branch = _text(
            existing_map.get("headBranch"),
            existing_map.get("branch"),
            metadata.get("headBranch"),
            metadata.get("branch"),
            workspace_spec.get("headBranch"),
            workspace_spec.get("branch"),
            workspace_spec.get("startingBranch"),
        )
        base_branch = _text(
            existing_map.get("baseBranch"),
            existing_map.get("baseRef"),
            metadata.get("baseBranch"),
            metadata.get("baseRef"),
            parameters.get("targetBranch"),
            parameters.get("publishBaseBranch"),
            workspace_spec.get("targetBranch"),
            workspace_spec.get("publishBaseBranch"),
        )
        readiness_state = _text(
            existing_map.get("readinessState"),
            metadata.get("readinessState"),
        )
        if readiness_state is None:
            readiness_state = (
                "merged"
                if str(metadata.get("publishOutcome") or "").strip() == "branch_merged"
                else "pending"
            )

        provider_metadata = existing_map.get("metadata")
        if not isinstance(provider_metadata, Mapping):
            provider_metadata = metadata.get("prMetadata")
        if not isinstance(provider_metadata, Mapping):
            provider_metadata = {}

        envelope: dict[str, Any] = {
            "url": pull_request_url,
            "readinessState": readiness_state,
            "source": _text(existing_map.get("source"), request.agent_id) or "external",
        }
        if head_branch:
            envelope["headBranch"] = head_branch
        if base_branch:
            envelope["baseBranch"] = base_branch
        if provider_metadata:
            envelope["metadata"] = dict(provider_metadata)

        metadata["providerNativePullRequest"] = envelope
        metadata.setdefault("pullRequestUrl", pull_request_url)
        metadata.setdefault("readinessState", readiness_state)
        if head_branch:
            metadata.setdefault("headBranch", head_branch)
        if base_branch:
            metadata.setdefault("baseBranch", base_branch)

    def _managed_start_failure_result(
        self,
        *,
        request: AgentExecutionRequest,
        error: Exception,
    ) -> AgentRunResult:
        summary = str(error).strip()
        if len(summary) > _MAX_SUMMARY_CHARS:
            summary = summary[: _MAX_SUMMARY_CHARS - 3] + "..."
        if not summary:
            summary = "Managed agent failed before execution started."
        metadata: dict[str, Any] = {"phase": "start"}
        if request.managed_session is not None:
            metadata["managedSession"] = request.managed_session.model_dump(
                mode="json",
                by_alias=True,
            )
        classification = classify_provider_failure(
            summary,
            include_selected_model_capacity=workflow.patched(
                AGENT_RUN_SELECTED_MODEL_CAPACITY_RETRY_PATCH_ID
            ),
        )
        provider_failure_event = build_provider_failure_event(
            classification=classification,
        )
        if provider_failure_event is not None:
            metadata["providerFailure"] = provider_failure_event.to_metadata()
        return AgentRunResult(
            summary=summary,
            failureClass=(
                classification.failure_class
                if classification is not None
                else "execution_error"
            ),
            providerErrorCode=(
                classification.provider_error_code
                if classification is not None
                else None
            ),
            retryRecommendation=(
                classification.retry_recommendation
                if classification is not None
                else None
            ),
            metadata=metadata,
        )

    @staticmethod
    def _uses_codex_session_adapter(request: AgentExecutionRequest) -> bool:
        return request.agent_kind == "managed" and request.managed_session is not None

    @staticmethod
    def _deferred_managed_session_intent(
        request: AgentExecutionRequest,
    ) -> dict[str, Any] | None:
        parameters = (
            request.parameters if isinstance(request.parameters, Mapping) else {}
        )
        metadata = parameters.get("metadata")
        metadata_map = metadata if isinstance(metadata, Mapping) else {}
        moonmind = metadata_map.get("moonmind")
        moonmind_map = moonmind if isinstance(moonmind, Mapping) else {}
        raw_intent = moonmind_map.get("deferManagedSessionUntilSlot")
        if raw_intent is True:
            return {}
        if isinstance(raw_intent, Mapping):
            return dict(raw_intent)
        return None

    @staticmethod
    def _managed_session_runtime_id(
        request: AgentExecutionRequest,
    ) -> str | None:
        if request.agent_kind != "managed":
            return None
        return canonical_managed_session_runtime_id(request.agent_id)

    @staticmethod
    def _workflow_scoped_session_workflow_id(
        *,
        task_workflow_id: str,
        runtime_id: str,
    ) -> str:
        return f"{task_workflow_id}:session:{runtime_id}"

    @staticmethod
    def _workflow_scoped_session_visibility(
        *,
        binding: CodexManagedSessionBinding,
    ) -> dict[str, Any]:
        return {
            "AgentRunId": [binding.agent_run_id],
            "RuntimeId": [binding.runtime_id],
            "SessionId": [binding.session_id],
            "SessionEpoch": [binding.session_epoch],
            "SessionStatus": ["active"],
            "IsDegraded": [False],
        }

    @staticmethod
    def _workflow_scoped_session_static_details(
        *,
        binding: CodexManagedSessionBinding,
    ) -> str:
        return (
            "Workflow-scoped managed runtime session | "
            f"agentRunId={binding.agent_run_id} | "
            f"runtime={binding.runtime_id} | "
            f"session={binding.session_id} | "
            f"epoch={binding.session_epoch}"
        )

    async def _bind_deferred_workflow_scoped_session_after_slot(
        self,
        *,
        request: AgentExecutionRequest,
        runtime_id: str,
        parent_info: Any,
    ) -> AgentExecutionRequest:
        if request.managed_session is not None:
            return request
        if self._managed_session_detached_for_runtime_selection:
            return request
        if not workflow.patched(MANAGED_SESSION_START_AFTER_SLOT_PATCH_ID):
            return request
        intent = self._deferred_managed_session_intent(request)
        if intent is None:
            return request
        session_runtime_id = self._managed_session_runtime_id(request)
        if session_runtime_id is None:
            return request
        if session_runtime_id != runtime_id:
            raise ApplicationError(
                "Deferred managed session runtime does not match assigned runtime",
                type="ManagedSessionRuntimeMismatch",
                non_retryable=True,
            )

        task_workflow_id = str(intent.get("agentRunId") or "").strip()
        if not task_workflow_id and parent_info is not None:
            task_workflow_id = str(parent_info.workflow_id or "").strip()
        if not task_workflow_id:
            task_workflow_id = workflow.info().workflow_id

        session_input = CodexManagedSessionWorkflowInput(
            agentRunId=task_workflow_id,
            runtimeId=session_runtime_id,
            executionProfileRef=request.execution_profile_ref,
        )
        session_workflow_id = self._workflow_scoped_session_workflow_id(
            task_workflow_id=task_workflow_id,
            runtime_id=session_runtime_id,
        )
        binding = CodexManagedSessionBinding.from_input(
            workflow_id=session_workflow_id,
            session_input=session_input,
        )
        await workflow.start_child_workflow(
            "MoonMind.AgentSession",
            session_input,
            id=session_workflow_id,
            task_queue=self._workflow_child_task_queue(),
            parent_close_policy=workflow.ParentClosePolicy.ABANDON,
            search_attributes=self._workflow_scoped_session_visibility(binding=binding),
            static_summary="Workflow-scoped managed runtime session",
            static_details=self._workflow_scoped_session_static_details(binding=binding),
        )

        if parent_info is not None:
            parent_handle = workflow.get_external_workflow_handle(
                parent_info.workflow_id,
                run_id=parent_info.run_id,
            )
            await parent_handle.signal(
                "managed_session_bound",
                {
                    "binding": binding.model_dump(mode="json", by_alias=True),
                    "child_workflow_id": workflow.info().workflow_id,
                    "runtime_id": runtime_id,
                },
            )
        return request.model_copy(update={"managed_session": binding})

    @staticmethod
    def _request_workspace_starting_branch(
        request: AgentExecutionRequest,
    ) -> str | None:
        workspace_spec = (
            request.workspace_spec
            if isinstance(request.workspace_spec, Mapping)
            else {}
        )
        branch = str(
            workspace_spec.get("startingBranch")
            or workspace_spec.get("branch")
            or ""
        ).strip()
        return branch or None

    @staticmethod
    def _request_workspace_target_branch(
        request: AgentExecutionRequest,
    ) -> str | None:
        workspace_spec = (
            request.workspace_spec
            if isinstance(request.workspace_spec, Mapping)
            else {}
        )
        branch = str(
            workspace_spec.get("targetBranch")
            or ""
        ).strip()
        return branch or None

    def _build_managed_fetch_result_activity_input(
        self,
        request: AgentExecutionRequest,
    ) -> AgentRuntimeFetchResultInput:
        params = request.parameters if isinstance(request.parameters, Mapping) else {}
        raw_publish_mode = params.get("publishMode")
        publish_mode = (
            str(raw_publish_mode).strip().lower()
            if isinstance(raw_publish_mode, str) and raw_publish_mode.strip()
            else "none"
        )

        run_id = str(self.run_id or "").strip()
        if request.managed_session is not None:
            run_id = str(request.managed_session.agent_run_id).strip()

        activity_input: dict[str, Any] = {
            "runId": run_id,
            "agentId": request.agent_id,
        }
        if publish_mode != "none":
            activity_input["publishMode"] = publish_mode

        raw_commit_message = params.get("commitMessage")
        if isinstance(raw_commit_message, str) and raw_commit_message.strip():
            activity_input["commitMessage"] = raw_commit_message.strip()

        if workflow.patched(MANAGED_SESSION_PR_PUBLISH_BASE_BRANCH_PATCH_ID):
            publish_payload = (
                params.get("publish")
                if isinstance(params.get("publish"), Mapping)
                else {}
            )
            publish_base_branch = str(
                params.get("publishBaseBranch")
                or params.get("prBaseBranch")
                or params.get("baseBranch")
                or publish_payload.get("prBaseBranch")
                or publish_payload.get("baseBranch")
                or ""
            ).strip()
            target_branch = str(
                publish_base_branch
                or self._request_workspace_starting_branch(request)
                or ""
            ).strip()
        else:
            target_branch = str(
                params.get("publishBaseBranch")
                or self._request_workspace_starting_branch(request)
                or ""
            ).strip()
        if target_branch:
            activity_input["targetBranch"] = target_branch

        head_branch = str(
            params.get("targetBranch")
            or self._request_workspace_target_branch(request)
            or ""
        ).strip()
        if head_branch:
            activity_input["headBranch"] = head_branch

        selected_skill = _request_selected_skill(
            request,
            include_payload_contract=workflow.patched(
                PR_RESOLVER_PAYLOAD_SKILL_DETECTION_PATCH_ID
            ),
        )
        if selected_skill == "pr-resolver":
            activity_input["prResolverExpected"] = True
            if workflow.patched(PR_RESOLVER_MERGE_GATE_OWNERSHIP_PATCH_ID):
                activity_input["prResolverMergeGateOwned"] = (
                    _request_pr_resolver_merge_gate_owned(request)
                )
        terminal_checkpoint_patch_active = workflow.patched(
            TERMINAL_CHECKPOINT_PUBLICATION_PATCH_ID
        )
        workspace_spec = (
            request.workspace_spec if isinstance(request.workspace_spec, Mapping) else {}
        )
        checkpoint_policy = (
            params.get("checkpointPolicy")
            if isinstance(params.get("checkpointPolicy"), Mapping)
            else {}
        )
        if terminal_checkpoint_patch_active:
            activity_input["terminalCheckpointPublicationEnabled"] = bool(
                checkpoint_policy.get("publishOnGracefulFailure", True)
            )
            activity_input["noRemoteWrites"] = bool(
                params.get("noRemoteWrites") or workspace_spec.get("noRemoteWrites")
            )
            activity_input["readOnly"] = bool(
                params.get("readOnly") or workspace_spec.get("readOnly")
            )
            activity_input["dryRun"] = bool(params.get("dryRun"))
            activity_input["workspaceAuthoritative"] = not bool(
                workspace_spec.get("authorityLost")
            )
            activity_input["terminalCheckpointCapabilitySupported"] = not bool(
                workspace_spec.get("terminalCheckpointPublicationUnsupported")
            )
        return AgentRuntimeFetchResultInput.model_validate(activity_input)

    async def _fetch_managed_result(
        self,
        *,
        request: AgentExecutionRequest,
        adapter: AgentAdapter,
        uses_codex_session_adapter: bool,
        use_managed_status_activity: bool,
        remaining_budget_seconds: float | None = None,
    ) -> AgentRunResult:
        def _pr_resolver_fetch_flags() -> tuple[bool, bool]:
            expected = (
                _request_selected_skill(
                    request,
                    include_payload_contract=workflow.patched(
                        PR_RESOLVER_PAYLOAD_SKILL_DETECTION_PATCH_ID
                    ),
                )
                == "pr-resolver"
            )
            if not expected:
                return False, False
            gate_owned = (
                _request_pr_resolver_merge_gate_owned(request)
                if workflow.patched(PR_RESOLVER_MERGE_GATE_OWNERSHIP_PATCH_ID)
                else False
            )
            return True, gate_owned

        if uses_codex_session_adapter:
            if workflow.patched(MANAGED_SESSION_FETCH_RESULT_ACTIVITY_PATCH_ID):
                result_payload = await self._execute_routed_activity(
                    "agent_runtime.fetch_result",
                    self._build_managed_fetch_result_activity_input(request),
                    cancellation_type=ActivityCancellationType.TRY_CANCEL,
                )
                return (
                    AgentRunResult(**result_payload)
                    if isinstance(result_payload, dict)
                    else result_payload
                )

            pr_resolver_expected, pr_resolver_merge_gate_owned = (
                _pr_resolver_fetch_flags()
            )
            return await adapter.fetch_result(
                self.run_id,
                pr_resolver_expected=pr_resolver_expected,
                pr_resolver_merge_gate_owned=pr_resolver_merge_gate_owned,
            )

        if use_managed_status_activity:
            fetch_budget = {}
            fetch_deadline = None
            context = getattr(self, "_execution_budget", None)
            if context is not None:
                now = workflow.now()
                fetch_deadline = (
                    now + timedelta(seconds=remaining_budget_seconds)
                    if remaining_budget_seconds is not None
                    else None
                )
                # The dispatcher admits finishing when necessary and derives
                # both Activity timeouts from the current durable context.
                fetch_budget["operation_deadline"] = fetch_deadline
            elif remaining_budget_seconds is not None:
                # Recorded histories before logical-step budget admission.
                fetch_deadline = workflow.now() + timedelta(
                    seconds=remaining_budget_seconds
                )
                route = DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.fetch_result"
                )
                fetch_budget = {
                    "start_to_close_timeout": timedelta(
                        seconds=min(
                            route.timeouts.start_to_close_seconds,
                            remaining_budget_seconds,
                        )
                    ),
                    "schedule_to_close_timeout": timedelta(
                        seconds=min(
                            route.timeouts.schedule_to_close_seconds,
                            remaining_budget_seconds,
                        )
                    ),
                }
            try:
                result_payload = await self._execute_routed_activity(
                    "agent_runtime.fetch_result",
                    self._build_managed_fetch_result_activity_input(request),
                    cancellation_type=ActivityCancellationType.TRY_CANCEL,
                    **fetch_budget,
                )
            except ActivityError as exc:
                if (
                    fetch_deadline is not None
                    and isinstance(exc.cause, TemporalTimeoutError)
                    and workflow.now() >= fetch_deadline
                ):
                    self._get_logger().warning(
                        "Result fetching exhausted the remaining execution budget: %s",
                        exc,
                        exc_info=True,
                    )
                    raise asyncio.TimeoutError(
                        "Result fetching exhausted the remaining execution budget"
                    ) from exc
                raise
            return (
                AgentRunResult(**result_payload)
                if isinstance(result_payload, dict)
                else result_payload
            )

        pr_resolver_expected, pr_resolver_merge_gate_owned = _pr_resolver_fetch_flags()
        return await adapter.fetch_result(
            self.run_id,
            pr_resolver_expected=pr_resolver_expected,
            pr_resolver_merge_gate_owned=pr_resolver_merge_gate_owned,
        )

    async def _evaluate_terminal_contract(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult,
    ) -> AgentRunResult:
        """Enforce terminal evidence at the runtime-neutral AgentRun boundary."""
        if request.terminal_contract is None:
            return result
        try:
            runtime_failure_authority_enabled = workflow.patched(
                TERMINAL_CONTRACT_RUNTIME_FAILURE_AUTHORITY_PATCH_ID
            )
        except Exception as exc:
            if type(exc).__name__ != "_NotInWorkflowEventLoopError":
                raise
            runtime_failure_authority_enabled = True
        if runtime_failure_authority_enabled and result.failure_class is not None:
            return result
        workspace_path = str(
            (result.metadata or {}).get("workspacePath")
            or (request.workspace_spec or {}).get("workspacePath")
            or ""
        ).strip()
        workspace_locator = (request.workspace_spec or {}).get("workspaceLocator")
        workspace_owner_workflow_id = (
            request.step_execution.workflow_id
            if request.step_execution is not None
            else request.correlation_id
        )
        workspace_owner_step_execution_id = (
            request.step_execution.step_execution_id
            if request.step_execution is not None
            else request.idempotency_key
        )

        async def _evaluate(candidate: AgentRunResult) -> AgentRunResult:
            evaluation_input = {
                "runId": (
                    request.managed_session.agent_run_id
                    if request.managed_session is not None
                    else str(self.run_id or "")
                ),
                "workspacePath": workspace_path,
                "workspaceLocator": (
                    dict(workspace_locator)
                    if isinstance(workspace_locator, Mapping)
                    else None
                ),
                "workspaceOwnerWorkflowId": workspace_owner_workflow_id,
                "workspaceOwnerStepExecutionId": workspace_owner_step_execution_id,
                "artifactSpoolPath": (
                    os.path.join(
                        _MANAGED_RUNTIME_STORE_ROOT,
                        request.managed_session.agent_run_id,
                        "artifacts",
                    )
                    if request.managed_session is not None
                    else ""
                ),
                "terminalContract": request.terminal_contract.model_dump(
                    mode="json", by_alias=True
                ),
                "result": candidate.model_dump(mode="json", by_alias=True),
            }
            if request.terminal_contract.contract_id == "auto_publish_terminal.v1":
                selected_skill = _request_selected_skill(request)
                if selected_skill:
                    evaluation_input["selectedSkill"] = selected_skill
            payload = await self._execute_routed_activity(
                "agent_runtime.evaluate_terminal_evidence",
                evaluation_input,
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
            )
            return (
                AgentRunResult.model_validate(payload)
                if isinstance(payload, Mapping)
                else payload
            )

        evaluated = await _evaluate(result)
        try:
            continuation_enabled = workflow.patched(
                TERMINAL_CONTRACT_CONTINUATION_PATCH_ID
            )
        except Exception as exc:
            # Direct activity-boundary tests execute this helper outside a
            # Temporal workflow event loop.
            if type(exc).__name__ != "_NotInWorkflowEventLoopError":
                raise
            continuation_enabled = True
        if not continuation_enabled:
            return evaluated
        try:
            owned_continuation_enabled = workflow.patched(
                PR_RESOLVER_OWNED_CONTINUATION_PATCH_ID
            )
        except Exception as exc:
            if type(exc).__name__ != "_NotInWorkflowEventLoopError":
                raise
            owned_continuation_enabled = True
        continuation_authority = request.terminal_continuation_authority
        metadata = dict(evaluated.metadata or {})
        continuation = metadata.get("gatedContinuation")
        continuation = continuation if isinstance(continuation, Mapping) else {}
        continuation_gate_type = str(continuation.get("gateType") or "").strip()
        continuation_action = str(continuation.get("action") or "").strip()
        synthetic_continuation_failure = (
            evaluated.failure_class == "execution_error"
            and evaluated.provider_error_code == "PR_RESOLVER_REENTER_GATE"
        )
        if (
            owned_continuation_enabled
            and (evaluated.metadata or {}).get("terminalContractOutcome")
            == "continuation_requested"
            and continuation_authority is not None
            and continuation_authority.allows(
                gate_type=continuation_gate_type,
                action=continuation_action,
            )
            and synthetic_continuation_failure
        ):
            metrics = dict(evaluated.metrics or {})
            observability_enabled = workflow.patched(
                PR_RESOLVER_CONTINUATION_OBSERVABILITY_PATCH_ID
            )
            if observability_enabled:
                metrics.update(
                    {
                        "continuation_requested": 1,
                        "continuation_accepted": 1,
                    }
                )
            metadata.update(
                {
                    "terminalContractRecoveryOutcome": "durable_parent_handoff",
                    "terminalContractContinuationCount": 0,
                    "gateType": continuation_authority.gate_type,
                    "gateAction": continuation_action,
                    "gateOwnerWorkflowId": continuation_authority.owner_workflow_id,
                    "gateOwnerRunId": continuation_authority.owner_run_id,
                    "gateOwnerWorkflowType": continuation_authority.owner_workflow_type,
                }
            )
            if observability_enabled:
                metadata.update(
                    {
                        "continuationReason": continuation.get("reason"),
                        "continuationNotBefore": continuation.get("notBefore"),
                        "continuationRetryAfterSeconds": continuation.get(
                            "retryAfterSeconds"
                        ),
                        "continuationTimingSource": (
                            "skill_not_before"
                            if continuation.get("notBefore")
                            else (
                                "skill_retry_after"
                                if continuation.get("retryAfterSeconds") is not None
                                else "legacy_fallback"
                            )
                        ),
                    }
                )
            return evaluated.model_copy(
                update={
                    "failure_class": None,
                    "provider_error_code": None,
                    "retry_recommendation": None,
                    "failure_id": None,
                    "provider_failure": None,
                    "execution_state": result.execution_state,
                    "objective_outcome": "unknown",
                    "retry_disposition": "wait",
                    "metadata": metadata,
                    "metrics": metrics,
                }
            )
        if (
            (evaluated.metadata or {}).get("terminalContractOutcome")
            == "continuation_requested"
        ):
            metadata = dict(evaluated.metadata or {})
            metrics = dict(evaluated.metrics or {})
            rejection = (
                "continuation_rejected_failure_provenance"
                if continuation_authority is not None
                else "continuation_rejected_unowned"
            )
            if workflow.patched(PR_RESOLVER_CONTINUATION_OBSERVABILITY_PATCH_ID):
                metrics["continuation_requested"] = 1
                metrics[
                    "continuation_rejected_schema"
                    if continuation_authority is not None
                    else "continuation_rejected_ownership"
                ] = 1
            metadata.update(
                {
                    "terminalContractRecoveryOutcome": rejection,
                    "terminalContractContinuationCount": 0,
                }
            )
            return evaluated.model_copy(
                update={"metadata": metadata, "metrics": metrics}
            )
        if evaluated.failure_class is None:
            return evaluated
        if (evaluated.metadata or {}).get("terminalContractRecoveryOwner") == "runtime_binding":
            # The host already spent the persisted continuation budget. A
            # parent retry may reconcile receipts, but must not reset it.
            return evaluated
        if (
            (evaluated.metadata or {}).get("terminalContractRecoveryOutcome")
            == "skill_terminal_verdict"
        ):
            # A validated manual-review/failed verdict is the Skill's terminal
            # answer. There is nothing to continue or repair, so keep the
            # verdict instead of relabeling it as an exhausted continuation.
            # Pre-existing histories never carry this value, so replay of older
            # runs still takes the continuation path below.
            return evaluated

        runtime_id = (
            request.managed_session.runtime_id
            if request.managed_session is not None
            else self._managed_runtime_id(request.agent_id)
        )
        capabilities = resolve_runtime_execution_capabilities(runtime_id)
        history: list[dict[str, Any]] = []
        if not capabilities.supports_same_session_continuation:
            metadata = dict(evaluated.metadata or {})
            try:
                fresh_process_enabled = workflow.patched(
                    TERMINAL_CONTRACT_FRESH_PROCESS_CONTINUATION_PATCH_ID
                )
            except Exception as exc:
                if type(exc).__name__ != "_NotInWorkflowEventLoopError":
                    raise
                fresh_process_enabled = True
            failure_code = str(
                metadata.get("failureCode")
                or evaluated.provider_error_code
                or ""
            ).strip()
            retryable = bool(metadata.get("terminalContractRetryable")) or (
                failure_code in _RETRYABLE_TERMINAL_CONTRACT_FAILURE_CODES
            )
            metadata.update(
                {
                    "terminalContractRecoveryOutcome": (
                        "fresh_process_available"
                        if fresh_process_enabled
                        and request.agent_kind == "managed"
                        and self.run_id
                        and retryable
                        else "continuation_unsupported"
                    ),
                    "terminalContractContinuationCount": 0,
                    "runtimeCapabilityDigest": capabilities.capability_digest,
                }
            )
            return evaluated.model_copy(update={"metadata": metadata})

        # Same-session continuation is currently exposed by the managed-session
        # activity boundary. Capability policy and retry ownership remain here in
        # AgentRun; adapters only translate an individual runtime turn.
        if request.managed_session is None:
            metadata = dict(evaluated.metadata or {})
            metadata.update(
                {
                    "terminalContractRecoveryOutcome": "continuation_boundary_unavailable",
                    "terminalContractContinuationCount": 0,
                    "runtimeCapabilityDigest": capabilities.capability_digest,
                }
            )
            return evaluated.model_copy(update={"metadata": metadata})

        for continuation in range(1, _MAX_TERMINAL_CONTRACT_CONTINUATIONS + 1):
            missing = [
                str(item)
                for item in (evaluated.metadata or {}).get(
                    "terminalContractMissingEvidence", []
                )
            ]
            snapshot_request = request.managed_session.model_dump(
                mode="json", by_alias=True
            )
            snapshot = await self._execute_routed_activity(
                "agent_runtime.load_session_snapshot",
                snapshot_request,
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
            )
            if runtime_failure_authority_enabled:
                authoritative_snapshot = CodexManagedSessionSnapshot.model_validate(
                    snapshot
                )
                session_id = authoritative_snapshot.binding.session_id
                session_epoch = authoritative_snapshot.binding.session_epoch
                container_id = authoritative_snapshot.container_id
                thread_id = authoritative_snapshot.thread_id
            else:
                epoch_value = snapshot.get("sessionEpoch")
                session_id = request.managed_session.session_id
                session_epoch = int(
                    epoch_value
                    if epoch_value is not None
                    else request.managed_session.session_epoch
                )
                container_id = snapshot.get("containerId")
                thread_id = snapshot.get("threadId")
            runtime_selection_patch_enabled = workflow.patched(
                CODEX_TURN_RUNTIME_SELECTION_PATCH_ID
            )
            runtime_selection: dict[str, Any] = {}
            if runtime_selection_patch_enabled:
                runtime_selection = {
                    "model": request.parameters.get("model"),
                    "effort": request.parameters.get("effort"),
                }
            turn_request = SendCodexManagedSessionTurnRequest(
                sessionId=session_id,
                sessionEpoch=session_epoch,
                containerId=container_id,
                threadId=thread_id,
                instructions=_terminal_contract_continuation_instruction(missing),
                reason="incomplete_terminal_contract",
                requestId=(
                    f"{request.idempotency_key}:terminal-contract:{continuation}"
                ),
                environment=build_codex_managed_session_turn_environment(
                    active_skills_dir=str(
                        request.parameters.get("_moonmindActiveSkillsDir") or ""
                    ),
                    step_execution_id=(
                        request.step_execution.step_execution_id
                        if request.step_execution is not None
                        else None
                    ),
                ),
                **runtime_selection,
            )
            turn_activity_payload: object = turn_request
            if not runtime_selection_patch_enabled:
                # Preserve the byte-level payload shape already recorded by
                # pre-selection histories. The Pydantic converter includes
                # optional defaults unless they are explicitly excluded.
                turn_activity_payload = turn_request.model_dump(
                    mode="json",
                    by_alias=True,
                    exclude={"model", "effort"},
                )
            history.append(
                {"continuation": continuation, "reason": "missing_terminal_evidence", "outcome": "requested"}
            )
            try:
                await self._execute_routed_activity(
                    "agent_runtime.send_turn",
                    turn_activity_payload,
                    cancellation_type=ActivityCancellationType.TRY_CANCEL,
                )
            except Exception:
                history[-1]["outcome"] = "provider_failure"
                break
            refreshed = await self._fetch_managed_result(
                request=request,
                adapter=None,  # activity-backed managed-session fetch ignores the adapter
                uses_codex_session_adapter=True,
                use_managed_status_activity=True,
            )
            evaluated = await _evaluate(refreshed)
            history[-1]["outcome"] = (
                "recovered" if evaluated.failure_class is None else "incomplete"
            )
            if evaluated.failure_class is None:
                break

        metadata = dict(evaluated.metadata or {})
        metadata.update(
            {
                "terminalContractContinuationCount": len(history),
                "terminalContractContinuationHistory": history,
                "terminalContractRecoveryOutcome": (
                    "recovered"
                    if evaluated.failure_class is None
                    else history[-1]["outcome"] if history else "exhausted"
                ),
                "runtimeCapabilityDigest": capabilities.capability_digest,
            }
        )
        return evaluated.model_copy(update={"metadata": metadata})

    def _managed_process_loss_recovery_request(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult,
    ) -> AgentExecutionRequest | None:
        """Build one bounded replacement after startup reconciliation loses a PID."""

        if (
            request.agent_kind != "managed"
            or request.managed_session is not None
            or not self.run_id
            or result.failure_class != "system_error"
            or result.provider_error_code
            != MANAGED_PROCESS_LOST_DURING_RECONCILIATION
            or len(self._managed_process_loss_recovery_history)
            >= _MAX_MANAGED_PROCESS_LOSS_RECOVERIES
        ):
            return None

        runtime_id = self._managed_runtime_id(request.agent_id)
        capabilities = resolve_runtime_execution_capabilities(runtime_id)
        if capabilities.workspace_authority != "managed_runtime":
            return None

        attempt = len(self._managed_process_loss_recovery_history) + 1
        self._managed_process_loss_recovery_history.append(
            {
                "attempt": attempt,
                "mode": "fresh_process",
                "reason": "process_lost_during_reconciliation",
                "outcome": "requested",
            }
        )
        workspace_spec = dict(request.workspace_spec or {})
        workspace_spec["workspaceLocator"] = {
            "kind": "managed_runtime",
            "runtimeId": capabilities.runtime_id,
            "agentRunId": self.run_id,
            "relativePath": "repo",
        }
        instruction = str(request.instruction_ref or "").rstrip()
        recovery_instruction = _managed_process_loss_recovery_instruction()
        if instruction:
            instruction = f"{instruction}\n\n{recovery_instruction}"
        else:
            instruction = recovery_instruction
        return request.model_copy(
            update={
                "instruction_ref": instruction,
                "workspace_spec": workspace_spec,
            }
        )

    def _with_managed_process_loss_recovery_history(
        self,
        result: AgentRunResult,
    ) -> AgentRunResult:
        if not self._managed_process_loss_recovery_history:
            return result

        history = [
            dict(item) for item in self._managed_process_loss_recovery_history
        ]
        if history[-1]["outcome"] == "requested":
            if result.failure_class is None:
                history[-1]["outcome"] = "recovered"
                self._managed_process_loss_recovery_history[-1]["outcome"] = (
                    "recovered"
                )
            elif (
                result.provider_error_code
                == MANAGED_PROCESS_LOST_DURING_RECONCILIATION
            ):
                history[-1]["outcome"] = "process_lost_again"
            else:
                history[-1]["outcome"] = "replacement_failed"

        recovery_outcome = history[-1]["outcome"]
        if (
            recovery_outcome == "process_lost_again"
            and len(history) >= _MAX_MANAGED_PROCESS_LOSS_RECOVERIES
        ):
            recovery_outcome = "exhausted"

        metadata = dict(result.metadata or {})
        metadata.update(
            {
                "managedProcessLossRecoveryCount": len(history),
                "managedProcessLossRecoveryHistory": history,
                "managedProcessLossRecoveryOutcome": recovery_outcome,
            }
        )
        return result.model_copy(update={"metadata": metadata})

    def _fresh_process_terminal_contract_request(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult,
    ) -> AgentExecutionRequest | None:
        """Build one bounded replacement process over the same workspace."""

        metadata = result.metadata if isinstance(result.metadata, Mapping) else {}
        if (
            request.agent_kind != "managed"
            or request.managed_session is not None
            or not self.run_id
            or metadata.get("terminalContractRecoveryOutcome")
            != "fresh_process_available"
            or len(self._terminal_contract_fresh_process_history)
            >= _MAX_TERMINAL_CONTRACT_CONTINUATIONS
        ):
            return None

        runtime_id = self._managed_runtime_id(request.agent_id)
        capabilities = resolve_runtime_execution_capabilities(runtime_id)
        if capabilities.workspace_authority != "managed_runtime":
            return None

        missing = [
            str(item)
            for item in metadata.get("terminalContractMissingEvidence", [])
        ]
        attempt = len(self._terminal_contract_fresh_process_history) + 1
        self._terminal_contract_fresh_process_history.append(
            {
                "continuation": attempt,
                "mode": "fresh_process",
                "reason": "missing_terminal_evidence",
                "outcome": "requested",
            }
        )
        workspace_spec = dict(request.workspace_spec or {})
        workspace_spec["workspaceLocator"] = {
            "kind": "managed_runtime",
            "runtimeId": capabilities.runtime_id,
            "agentRunId": self.run_id,
            "relativePath": "repo",
        }
        instruction = str(request.instruction_ref or "").rstrip()
        continuation_instruction = _terminal_contract_fresh_process_instruction(
            missing
        )
        if instruction:
            instruction = f"{instruction}\n\n{continuation_instruction}"
        else:
            instruction = continuation_instruction
        return request.model_copy(
            update={
                "instruction_ref": instruction,
                "workspace_spec": workspace_spec,
            }
        )

    def _with_fresh_process_terminal_contract_history(
        self,
        result: AgentRunResult,
    ) -> AgentRunResult:
        if not self._terminal_contract_fresh_process_history:
            return result
        history = [dict(item) for item in self._terminal_contract_fresh_process_history]
        if history[-1]["outcome"] == "requested":
            history[-1]["outcome"] = (
                "recovered" if result.failure_class is None else "incomplete"
            )
            self._terminal_contract_fresh_process_history[-1]["outcome"] = history[-1][
                "outcome"
            ]
        metadata = dict(result.metadata or {})
        metadata.update(
            {
                "terminalContractContinuationCount": len(history),
                "terminalContractContinuationHistory": history,
                "terminalContractRecoveryOutcome": (
                    "recovered"
                    if result.failure_class is None
                    else (
                        "exhausted"
                        if len(history) >= _MAX_TERMINAL_CONTRACT_CONTINUATIONS
                        else metadata.get("terminalContractRecoveryOutcome")
                    )
                ),
            }
        )
        return result.model_copy(update={"metadata": metadata})

    async def _publish_terminal_contract_failure_checkpoint(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult,
    ) -> AgentRunResult:
        """Preserve authoritative work after terminal-evidence retries exhaust."""

        if (
            request.agent_kind != "managed"
            or not self.run_id
            or (result.metadata or {}).get("terminalContractSatisfied") is not False
            or result.failure_class
            not in {"user_error", "execution_error", "integration_error", "timed_out"}
        ):
            return result
        fetch_input = self._build_managed_fetch_result_activity_input(request)
        if (
            fetch_input.publish_mode == "none"
            or not fetch_input.terminal_checkpoint_publication_enabled
        ):
            return result
        metadata = dict(result.metadata or {})
        existing = metadata.get("terminalPublication")
        existing = existing if isinstance(existing, Mapping) else {}
        try:
            publication = await self._execute_routed_activity(
                "agent_runtime.publish_terminal_checkpoint",
                AgentRuntimeTerminalCheckpointInput(
                    runId=self.run_id,
                    agentId=request.agent_id,
                    failureClass=result.failure_class,
                    targetBranch=fetch_input.target_branch,
                    existingBranch=existing.get("branchName"),
                    existingHeadSha=existing.get("headSha"),
                    existingPrUrl=existing.get("prUrl"),
                    publicationEnabled=(
                        fetch_input.terminal_checkpoint_publication_enabled
                    ),
                    noRemoteWrites=fetch_input.no_remote_writes,
                    readOnly=fetch_input.read_only,
                    dryRun=fetch_input.dry_run,
                    workspaceAuthoritative=fetch_input.workspace_authoritative,
                    runtimeCapabilitySupported=(
                        fetch_input.terminal_checkpoint_capability_supported
                    ),
                    idempotencyKey=(
                        f"terminal-contract-checkpoint-v1:{self.run_id}"
                    ),
                ),
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
            )
        except Exception as exc:
            metadata["terminalPublication"] = {
                "intent": "terminal_checkpoint",
                "status": "failed",
                "reasonCode": "terminal_checkpoint_activity_failed",
                "attempted": True,
                "errorType": type(exc).__name__,
            }
            return result.model_copy(update={"metadata": metadata})
        publication_payload = (
            publication.model_dump(mode="json", by_alias=True, exclude_none=True)
            if hasattr(publication, "model_dump")
            else dict(publication)
        )
        metadata["terminalPublication"] = publication_payload
        return result.model_copy(update={"metadata": metadata})

    async def _poll_managed_status(
        self,
        *,
        request: AgentExecutionRequest,
        adapter: AgentAdapter,
        uses_codex_session_adapter: bool,
        use_managed_status_activity: bool,
        remaining_budget_seconds: float | None = None,
        reconcile_progress: bool = False,
    ) -> AgentRunStatusModel:
        if uses_codex_session_adapter:
            return await adapter.status(self.run_id)
        if use_managed_status_activity:
            if getattr(self, "_execution_budget", None) is not None:
                status_budget = {
                    "operation_deadline": (
                        workflow.now() + timedelta(seconds=remaining_budget_seconds)
                        if remaining_budget_seconds is not None
                        else None
                    )
                }
                if reconcile_progress:
                    status_budget["reconcile_progress"] = True
            else:
                # Named pre-admission history compatibility; live timeout
                # arithmetic belongs to ExecutionBudgetContext at dispatch.
                schedule_to_close_override = (
                    self._managed_status_schedule_to_close_override(
                        remaining_budget_seconds=remaining_budget_seconds,
                    )
                )
                status_budget = (
                    {"schedule_to_close_timeout": schedule_to_close_override}
                    if schedule_to_close_override is not None
                    else {}
                )
            status_payload = await self._execute_routed_activity(
                "agent_runtime.status",
                AgentRuntimeStatusInput(
                    runId=str(self.run_id or ""),
                    agentId=request.agent_id,
                ),
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                **status_budget,
            )
            return self._coerce_managed_status_payload(
                status_payload=status_payload,
                run_id=str(self.run_id or ""),
                fallback_agent_id=request.agent_id,
            )

        # Legacy replay-compatibility path: older histories recorded timer-only
        # polling for managed runs. Avoid mutable run-store reads here.
        return AgentRunStatusModel(
            runId=str(self.run_id or ""),
            agentKind="managed",
            agentId=request.agent_id,
            status=RunStatus.running,
        )

    @staticmethod
    def _managed_status_schedule_to_close_override(
        *,
        remaining_budget_seconds: float | None = None,
    ) -> timedelta | None:
        """Preserve status commands recorded before logical-step admission."""

        if not workflow.patched(MANAGED_STATUS_ROLLOUT_TOLERANCE_PATCH_ID):
            return timedelta(seconds=180)
        if remaining_budget_seconds is None:
            return None
        configured_seconds = DEFAULT_ACTIVITY_CATALOG.resolve_activity(
            "agent_runtime.status"
        ).timeouts.schedule_to_close_seconds
        return timedelta(
            seconds=min(
                float(configured_seconds),
                max(0.001, float(remaining_budget_seconds)),
            )
        )

    def _managed_reconciliation_remaining_seconds(
        self, *, legacy_deadline: datetime
    ) -> float:
        context = getattr(self, "_execution_budget", None)
        if context is not None:
            return context.remaining_seconds(
                workflow.now(), finishing=context.finishing_deadline is not None
            )
        # Compatibility for histories without LOGICAL_STEP_EXECUTION_BUDGET_PATCH_ID.
        return (legacy_deadline - workflow.now()).total_seconds()

    async def _reconcile_managed_no_progress(
        self,
        *,
        request: AgentExecutionRequest,
        adapter: AgentAdapter,
        uses_codex_session_adapter: bool,
        use_managed_status_activity: bool,
        resiliency_policy: Mapping[str, Any],
        poll_interval: int,
        initial_status: AgentRunStatusModel,
        overall_start: datetime,
        timeout_seconds: int,
    ) -> AgentRunResult | None:
        grace_seconds = self._no_progress_grace_seconds(resiliency_policy)
        if grace_seconds <= 0:
            return None

        deadline = workflow.now() + timedelta(seconds=grace_seconds)
        legacy_deadline = overall_start + timedelta(seconds=timeout_seconds)
        status_obj = initial_status
        while True:
            self.run_status = status_obj.status
            if status_obj.status in _TERMINAL_RUN_STATUSES:
                fetch_budget = {}
                if (
                    use_managed_status_activity
                    and not uses_codex_session_adapter
                    and workflow.patched(
                        AGENT_RUN_MANAGED_RESULT_FETCH_BUDGET_PATCH_ID
                    )
                ):
                    remaining_fetch_budget = (
                        self._managed_reconciliation_remaining_seconds(
                            legacy_deadline=legacy_deadline
                        )
                    )
                    if remaining_fetch_budget <= 0:
                        return None
                    fetch_budget["remaining_budget_seconds"] = remaining_fetch_budget
                return await self._fetch_managed_result(
                    request=request,
                    adapter=adapter,
                    uses_codex_session_adapter=uses_codex_session_adapter,
                    use_managed_status_activity=use_managed_status_activity,
                    **fetch_budget,
                )

            remaining_grace = (deadline - workflow.now()).total_seconds()
            remaining_overall = self._managed_reconciliation_remaining_seconds(
                legacy_deadline=legacy_deadline
            )
            remaining = min(remaining_grace, remaining_overall)
            if remaining <= 0:
                if (
                    use_managed_status_activity
                    and not uses_codex_session_adapter
                    and workflow.patched(
                        AGENT_RUN_MANAGED_NO_PROGRESS_EXPIRY_RECOVERY_PATCH_ID
                    )
                ):
                    if remaining_overall <= 0:
                        return None
                    # A terminal provider effect may have arrived during the last
                    # wait. Reconcile it before requesting cancellation.
                    status_obj = await self._poll_managed_status(
                        request=request,
                        adapter=adapter,
                        uses_codex_session_adapter=uses_codex_session_adapter,
                        use_managed_status_activity=use_managed_status_activity,
                        remaining_budget_seconds=remaining_overall,
                    )
                    if status_obj.status in _TERMINAL_RUN_STATUSES:
                        fetch_budget = {}
                        if workflow.patched(
                            AGENT_RUN_MANAGED_RESULT_FETCH_BUDGET_PATCH_ID
                        ):
                            remaining_fetch_budget = (
                                self._managed_reconciliation_remaining_seconds(
                                    legacy_deadline=legacy_deadline
                                )
                            )
                            if remaining_fetch_budget <= 0:
                                return None
                            fetch_budget["remaining_budget_seconds"] = (
                                remaining_fetch_budget
                            )
                        return await self._fetch_managed_result(
                            request=request,
                            adapter=adapter,
                            uses_codex_session_adapter=uses_codex_session_adapter,
                            use_managed_status_activity=use_managed_status_activity,
                            **fetch_budget,
                        )
                    remaining_overall = self._managed_reconciliation_remaining_seconds(
                        legacy_deadline=legacy_deadline
                    )
                if workflow.patched(
                    AGENT_RUN_MANAGED_NO_PROGRESS_CANCEL_FETCH_PATCH_ID
                ):
                    return await self._cancel_managed_no_progress_and_fetch_cooldown_result(
                        request=request,
                        adapter=adapter,
                        uses_codex_session_adapter=uses_codex_session_adapter,
                        use_managed_status_activity=use_managed_status_activity,
                        poll_interval=poll_interval,
                        remaining_overall=remaining_overall,
                    )
                return None

            try:
                completed = await workflow.wait_condition(
                    lambda: self.completion_event.is_set(),
                    timeout=timedelta(seconds=min(poll_interval, remaining)),
                )
            except (asyncio.TimeoutError, TimeoutError):
                completed = False

            if completed or self.completion_event.is_set():
                return self.final_result

            remaining_status_budget = min(
                (deadline - workflow.now()).total_seconds(),
                self._managed_reconciliation_remaining_seconds(
                    legacy_deadline=legacy_deadline
                ),
            )
            if (
                use_managed_status_activity
                and not uses_codex_session_adapter
                and workflow.patched(MANAGED_STATUS_ROLLOUT_TOLERANCE_PATCH_ID)
                and remaining_status_budget <= 0
            ):
                if workflow.patched(
                    AGENT_RUN_MANAGED_NO_PROGRESS_EXPIRY_RECOVERY_PATCH_ID
                ):
                    continue
                return None
            status_obj = await self._poll_managed_status(
                request=request,
                adapter=adapter,
                uses_codex_session_adapter=uses_codex_session_adapter,
                use_managed_status_activity=use_managed_status_activity,
                remaining_budget_seconds=remaining_status_budget,
            )

    async def _cancel_managed_no_progress_and_fetch_cooldown_result(
        self,
        *,
        request: AgentExecutionRequest,
        adapter: AgentAdapter,
        uses_codex_session_adapter: bool,
        use_managed_status_activity: bool,
        poll_interval: int,
        remaining_overall: float,
    ) -> AgentRunResult | None:
        """Force silent managed runtimes to surface quota/capacity failures.

        Claude Code can remain silent while blocked on provider/session quota and
        emit the 429/session-limit line only after the process is interrupted.
        Before converting no-progress into human intervention, cancel the owned
        process and briefly reconcile the canonical runtime result so provider
        cooldown handling can take over when the supervisor classifies a 429.
        """

        context = getattr(self, "_execution_budget", None)
        recovery_deadline = workflow.now() + timedelta(seconds=remaining_overall)
        if context is not None:
            recovery_deadline = (
                context.finishing_deadline or context.effective_deadline(workflow.now())
            )
            remaining_overall = self._managed_reconciliation_remaining_seconds(
                legacy_deadline=recovery_deadline
            )
        if not self.run_id or remaining_overall <= 0:
            return None

        bounded_expiry_recovery = (
            use_managed_status_activity
            and not uses_codex_session_adapter
            and workflow.patched(AGENT_RUN_MANAGED_NO_PROGRESS_EXPIRY_RECOVERY_PATCH_ID)
        )
        cancel_budget = {}
        if context is not None:
            cancel_budget["operation_deadline"] = recovery_deadline
        elif bounded_expiry_recovery:
            # Exact timeout commands for pre-admission recorded histories.
            route = DEFAULT_ACTIVITY_CATALOG.resolve_activity("agent_runtime.cancel")
            cancel_budget = {
                "start_to_close_timeout": timedelta(
                    seconds=min(
                        route.timeouts.start_to_close_seconds,
                        remaining_overall,
                    )
                ),
                "schedule_to_close_timeout": timedelta(
                    seconds=min(
                        route.timeouts.schedule_to_close_seconds,
                        remaining_overall,
                    )
                ),
            }

        try:
            await self._execute_routed_activity(
                "agent_runtime.cancel",
                AgentRuntimeCancelInput(
                    agentKind=request.agent_kind,
                    runId=str(self.run_id or ""),
                ),
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                **cancel_budget,
            )
        except Exception:
            self._get_logger().warning(
                "Failed to cancel managed runtime during no-progress reconciliation.",
                exc_info=True,
            )
            return None

        if bounded_expiry_recovery:
            remaining_overall = self._managed_reconciliation_remaining_seconds(
                legacy_deadline=recovery_deadline
            )
            if remaining_overall <= 0:
                return None
        reconcile_seconds = min(
            max(float(poll_interval) * 2.0, 10.0),
            (
                remaining_overall
                if context is not None
                else max(1.0, float(remaining_overall))
            ),
        )
        deadline = workflow.now() + timedelta(seconds=reconcile_seconds)

        while True:
            if self._result_requires_provider_cooldown(self.final_result):
                return self.final_result

            remaining = (deadline - workflow.now()).total_seconds()
            if remaining <= 0:
                return None

            try:
                completed = await workflow.wait_condition(
                    lambda: self.completion_event.is_set(),
                    timeout=timedelta(seconds=min(float(poll_interval), remaining)),
                )
            except (asyncio.TimeoutError, TimeoutError):
                completed = False

            if completed or self.completion_event.is_set():
                if self._result_requires_provider_cooldown(self.final_result):
                    return self.final_result
                if bounded_expiry_recovery:
                    return self.final_result
                return None

            remaining_status_budget = (deadline - workflow.now()).total_seconds()
            if (
                use_managed_status_activity
                and not uses_codex_session_adapter
                and workflow.patched(MANAGED_STATUS_ROLLOUT_TOLERANCE_PATCH_ID)
                and remaining_status_budget <= 0
            ):
                if not bounded_expiry_recovery:
                    return None
                remaining_status_budget = (
                    self._managed_reconciliation_remaining_seconds(
                        legacy_deadline=recovery_deadline
                    )
                )
                if remaining_status_budget <= 0:
                    return None
            status_obj = await self._poll_managed_status(
                request=request,
                adapter=adapter,
                uses_codex_session_adapter=uses_codex_session_adapter,
                use_managed_status_activity=use_managed_status_activity,
                remaining_budget_seconds=remaining_status_budget,
            )
            self.run_status = status_obj.status
            if status_obj.status in _TERMINAL_RUN_STATUSES:
                fetch_budget = {}
                if bounded_expiry_recovery and workflow.patched(
                    AGENT_RUN_MANAGED_RESULT_FETCH_BUDGET_PATCH_ID
                ):
                    remaining_fetch_budget = (
                        self._managed_reconciliation_remaining_seconds(
                            legacy_deadline=recovery_deadline
                        )
                    )
                    if remaining_fetch_budget <= 0:
                        return None
                    fetch_budget["remaining_budget_seconds"] = remaining_fetch_budget
                result = await self._fetch_managed_result(
                    request=request,
                    adapter=adapter,
                    uses_codex_session_adapter=uses_codex_session_adapter,
                    use_managed_status_activity=use_managed_status_activity,
                    **fetch_budget,
                )
                if self._result_requires_provider_cooldown(result):
                    return result
                if bounded_expiry_recovery and status_obj.status == RunStatus.completed:
                    return result
                if status_obj.status != RunStatus.cancelled:
                    return None

    async def _ensure_manager_and_signal(
        self,
        manager_id: str,
        runtime_id: str,
        *,
        request_slot: bool = True,
        execution_profile_ref: str | None = None,
        profile_selector: dict | None = None,
        request_priority: int | None = None,
        request_queue_metadata: dict[str, Any] | None = None,
        lease_metadata: dict[str, Any] | None = None,
        lease_purpose: str = "execution_direct",
    ) -> workflow.ExternalWorkflowHandle:
        """Signal the ProviderProfileManager for slot requests; auto-start it on first failure.

        Tries the signal. If the manager workflow doesn't exist, starts it
        via the ``provider_profile.ensure_manager`` activity and retries once.
        When ``request_slot`` is false this only returns the external handle;
        pre-slot profile sync owns its own signal-with-start retry so an
        already-running singleton does not pay an unconditional activity hop.

        Note: The Temporal Python SDK does not provide a `signal_with_start`
        method on `workflow.ExternalWorkflowHandle` objects for use inside a
        workflow. Therefore, we use this try/catch/activity/retry pattern to
        emulate the behavior.
        """
        manager_handle = workflow.get_external_workflow_handle(manager_id)
        signal_payload = {
            "requester_workflow_id": workflow.info().workflow_id,
            "runtime_id": runtime_id,
            "purpose": lease_purpose,
            "metadata": {
                "workflowId": workflow.info().workflow_id,
                # MoonLadderStudios/MoonMind#1089: bind liveness to the exact
                # admitted run; the logical workflow ID alone is insufficient
                # across replacement runs, reset, or Continue-As-New.
                "runId": workflow.info().run_id,
                "ownerIsWorkflow": True,
                # MoonLadderStudios/MoonMind#3880: compact, non-secret fence
                # identity the manager persists with the grant so the execution
                # Activity can inspect rather than acquire.
                **dict(lease_metadata or {}),
            },
        }
        if request_priority is not None:
            signal_payload["priority"] = request_priority
        if request_queue_metadata:
            signal_payload.update(request_queue_metadata)
        if workflow.patched(SLOT_HANDOFF_PATCH_ID):
            lease_group_id = self._lease_group_id()
            if lease_group_id:
                signal_payload["lease_group_id"] = lease_group_id
        if execution_profile_ref:
            signal_payload["execution_profile_ref"] = execution_profile_ref
        profile_selector = owner_selector(profile_selector, self._profile_owner_id)
        if profile_selector:
            signal_payload["profile_selector"] = profile_selector
        if not request_slot:
            return manager_handle

        for attempt in range(2):
            try:
                await manager_handle.signal("request_slot", signal_payload)
                self._capacity_requested = True
                return manager_handle
            except ApplicationError as exc:
                if "ExternalWorkflowExecutionNotFound" not in (
                    getattr(exc, "type", None) or str(exc)
                ):
                    raise
                if attempt > 0:
                    raise
            self._get_logger().warning(
                "ProviderProfileManager %s not found, auto-starting via activity",
                manager_id,
            )
            await self._execute_routed_activity(
                "provider_profile.ensure_manager",
                {"runtime_id": runtime_id},
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
            )
            # Re-acquire handle and retry the signal.
            manager_handle = workflow.get_external_workflow_handle(manager_id)
        return manager_handle

    @staticmethod
    def _request_priority(request: AgentExecutionRequest) -> int:
        parameters = request.parameters
        if not isinstance(parameters, Mapping):
            return 0
        try:
            return int(parameters.get("priority", 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _request_queue_metadata(request: AgentExecutionRequest) -> dict[str, Any]:
        parameters = request.parameters
        if not isinstance(parameters, Mapping):
            return {}
        metadata = parameters.get("metadata")
        metadata_map = metadata if isinstance(metadata, Mapping) else {}
        moonmind = metadata_map.get("moonmind")
        moonmind_map = moonmind if isinstance(moonmind, Mapping) else {}
        payload: dict[str, Any] = {}
        raw_queue_order = moonmind_map.get(
            "queueOrder",
            moonmind_map.get("queue_order"),
        )
        if raw_queue_order is not None and not isinstance(raw_queue_order, bool):
            try:
                payload["queue_order"] = int(raw_queue_order)
            except (TypeError, ValueError):
                # Queue metadata is best-effort; invalid values should not block
                # otherwise valid slot requests.
                pass
        raw_queued_at = moonmind_map.get("queuedAt", moonmind_map.get("queued_at"))
        queued_at = str(raw_queued_at or "").strip()
        if queued_at:
            payload["queued_at"] = queued_at
        return payload

    async def _manager_state_for_slot_wait(
        self,
        *,
        runtime_id: str,
        requester_workflow_id: str,
        execution_profile_ref: str | None = None,
    ) -> dict[str, Any]:
        """Fetch a compact manager-health snapshot before resetting it."""

        payload = {
            "runtime_id": runtime_id,
            "requester_workflow_id": requester_workflow_id,
        }
        if execution_profile_ref is not None:
            payload["execution_profile_ref"] = execution_profile_ref
        result = await self._execute_routed_activity(
            "provider_profile.manager_state",
            payload,
            cancellation_type=ActivityCancellationType.TRY_CANCEL,
        )
        if isinstance(result, dict):
            return result
        return {"running": False, "error": "invalid_manager_state_payload"}

    async def _inspected_provider_slot_waiting_reason(
        self,
        *,
        manager_id: str,
        runtime_id: str,
        request: AgentExecutionRequest,
    ) -> str:
        waiting_reason = self._build_provider_slot_waiting_reason(
            runtime_id=runtime_id,
            request=request,
        )
        try:
            manager_state = await self._manager_state_for_slot_wait(
                runtime_id=runtime_id,
                requester_workflow_id=workflow.info().workflow_id,
                execution_profile_ref=request.execution_profile_ref,
            )
            if manager_state.get("running") is True:
                health_suffix = manager_slot_wait_health_suffix(manager_state)
                if health_suffix:
                    # The singleton is running but its state cannot be read
                    # (MoonLadderStudios/MoonMind#4363 wedge signature): name
                    # it on the display summary instead of reporting only the
                    # generic capacity reason.
                    waiting_reason = f"{waiting_reason} {health_suffix}"
                else:
                    waiting_reason = self._build_manager_slot_waiting_reason(
                        runtime_id=runtime_id,
                        request=request,
                        manager_state=manager_state,
                    )
        except CancelledError:
            raise
        except Exception as exc:
            if is_cancelled_exception(exc) and self._workflow_patch_enabled(
                SLOT_WAIT_INSPECTION_CANCELLATION_PATCH_ID
            ):
                # Temporal wraps canceled activities in ActivityError. An
                # inspection fallback must not turn cancellation back into a
                # capacity wait; normalize it for the owning cleanup handler.
                raise CancelledError("Provider slot inspection canceled") from exc
            self._get_logger().warning(
                "Auth profile manager %s state inspection failed while building the slot wait reason; using generic reason: %s",
                manager_id,
                exc,
            )
        return waiting_reason

    async def _inspected_provider_slot_wait(
        self,
        *,
        manager_id: str,
        runtime_id: str,
        request: AgentExecutionRequest,
    ) -> dict[str, Any]:
        """Inspect the manager and return the wait observation with structure.

        MoonLadderStudios/MoonMind#1130: the timeline pipeline needs the
        mapped reason plus the authoritative cooldown deadline, the ordered
        queue position with its ordered/fresh attestation, the observed
        next-check deadline (None: the manager exposes none and this
        pipeline never invents one), and the monotonic manager revision.
        Falls back to the generic provider reason with unknown structure
        when inspection fails; unknown stays unknown, never fabricated
        capacity.
        """

        waiting_reason = self._build_provider_slot_waiting_reason(
            runtime_id=runtime_id,
            request=request,
        )
        structured: dict[str, Any] = {
            "cooldown_until": None,
            "queue_position": None,
            "queue_ordered": None,
            "queue_fresh": None,
            "next_check": None,
            "revision": None,
        }
        manager_health: dict[str, Any] | None = None
        try:
            manager_state = await self._manager_state_for_slot_wait(
                runtime_id=runtime_id,
                requester_workflow_id=workflow.info().workflow_id,
                execution_profile_ref=request.execution_profile_ref,
            )
            if manager_state.get("running") is True:
                # MoonLadderStudios/MoonMind#4363: name a running-but-
                # unqueryable singleton on the observation instead of leaving
                # only the generic capacity reason.
                manager_health = manager_slot_wait_health(manager_state)
                waiting_reason = self._build_manager_slot_waiting_reason(
                    runtime_id=runtime_id,
                    request=request,
                    manager_state=manager_state,
                )
                structured = structured_manager_slot_wait(manager_state)
        except CancelledError:
            raise
        except Exception as exc:
            if is_cancelled_exception(exc) and self._workflow_patch_enabled(
                SLOT_WAIT_INSPECTION_CANCELLATION_PATCH_ID
            ):
                # Temporal wraps canceled activities in ActivityError. An
                # inspection fallback must not turn cancellation back into a
                # capacity wait; normalize it for the owning cleanup handler.
                raise CancelledError("Provider slot inspection canceled") from exc
            self._get_logger().warning(
                "Auth profile manager %s state inspection failed while building the slot wait observation; using generic reason: %s",
                manager_id,
                exc,
            )
        profile_ref = str(request.execution_profile_ref or "").strip()
        return {
            "reason": waiting_reason,
            "cooldown_until": structured.get("cooldown_until"),
            "queue_position": structured.get("queue_position"),
            "queue_ordered": structured.get("queue_ordered"),
            "queue_fresh": structured.get("queue_fresh"),
            "next_check": structured.get("next_check"),
            "revision": structured.get("revision"),
            "profile_ref": profile_ref,
            "manager_health": manager_health,
        }

    async def _evaluate_omnigent_session_admission(
        self,
        request: AgentExecutionRequest,
        *,
        include_execution_plan_ref: bool,
    ) -> Any:
        """Read the current Omnigent admission authority for this request.

        The activity is a bounded read of the committed plan and the Provider
        Profile row it selected; it grants nothing. Both the first admission
        and a deliberate re-admission resolve their authority here so neither
        can fence a lease against identities the other never observed.
        """

        owner_workflow_id, step_execution_id = self._omnigent_owner_identities(
            request
        )
        admission_payload = await self._execute_routed_activity(
            "omnigent.evaluate_session_admission",
            OmnigentSessionAdmissionRequest(
                workflowId=owner_workflow_id,
                stepExecutionId=step_execution_id,
                agentRunId=workflow.info().workflow_id,
                executionProfileRef=request.execution_profile_ref,
                omnigentExecutionPlan=request.omnigent_execution_plan,
                executionPlanRef=(
                    str(
                        (request.parameters or {}).get("executionPlanRef") or ""
                    ).strip()
                    or None
                    if include_execution_plan_ref
                    else None
                ),
            ).model_dump(mode="json", by_alias=True),
            cancellation_type=ActivityCancellationType.TRY_CANCEL,
        )
        return (
            admission_payload
            if isinstance(admission_payload, OmnigentSessionAdmissionDecision)
            else OmnigentSessionAdmissionDecision.model_validate(
                admission_payload
            )
        )

    async def _refreshed_omnigent_capacity_authority(
        self,
        *,
        request: AgentExecutionRequest,
        admission: Any,
        include_execution_plan_ref: bool,
    ) -> Any:
        """Return the authority the next admission must fence against.

        MoonLadderStudios/MoonMind#3880 AC5. A requeue happens precisely
        because the admitted capacity is no longer usable, and a credential
        rotation is one of the typed reasons. The frozen decision still names
        the pre-rotation generation, so re-admitting against it would fence
        every replacement lease to a generation the profile no longer has and
        spend the whole requeue budget re-observing the same fence. Reading the
        current authority once per re-admission is what makes the advertised
        recovery able to succeed.

        The read never widens authority: a plan whose realizer or capacity
        owner changed under a live run is a substitution, not a recovery, and
        fails closed instead of silently executing somewhere else.
        """

        refreshed = await self._evaluate_omnigent_session_admission(
            request, include_execution_plan_ref=include_execution_plan_ref
        )
        if refreshed.execution_realizer_ref != getattr(
            admission, "execution_realizer_ref", None
        ):
            raise ApplicationError(
                "Omnigent execution realizer authority changed while the run "
                "waited to be re-admitted",
                type="OmnigentExecutionRealizerAuthorityConflict",
                non_retryable=True,
            )
        if str(
            getattr(refreshed, "capacity_acquisition_owner", "workflow")
        ) != str(getattr(admission, "capacity_acquisition_owner", "workflow")):
            raise ApplicationError(
                "Omnigent capacity acquisition authority changed while the run "
                "waited to be re-admitted",
                type="CapacityAdmissionOwnerUnsupported",
                non_retryable=True,
            )
        return refreshed

    async def _admit_omnigent_capacity_before_execution(
        self,
        *,
        request: AgentExecutionRequest,
        admission: Any,
        parent_info: Any,
    ) -> AgentExecutionRequest:
        """Admit Provider Profile capacity before Omnigent execution.

        MoonLadderStudios/MoonMind#3878 target flow: request Provider Profile
        capacity, wait durably when unavailable, then reserve provisional
        generic-host capacity — all before ``integration.omnigent.execute``
        starts. Effective concurrency is therefore the minimum of the provider
        ceiling, its effective limit, and available host capacity.
        Codex keeps host allocation in its existing coordinator after the
        workflow admits Provider Profile capacity.

        MoonLadderStudios/MoonMind#3880 completes the handoff: the returned
        request carries a ticket that binds the committed plan, this run's step
        and request identity, and the credential generation admitted against,
        so the Activity establishes that exact identity by inspection instead
        of acquiring anything.
        """

        profiles = self._omnigent_capacity_profiles(admission, request=request)
        plan_ref = self._omnigent_execution_plan_ref(request)
        if not plan_ref:
            raise ApplicationError(
                "Omnigent execution plan admission omitted its committed plan "
                "reference",
                type="ProviderProfileCapacityAuthorityMissing",
                non_retryable=True,
            )
        _, step_execution_id = self._omnigent_owner_identities(request)
        self._omnigent_admission_epoch += 1
        admitted_request = request.model_copy(
            update={
                "admitted_provider_capacity": AdmittedProviderCapacity(
                    leaseOwnerId=workflow.info().workflow_id,
                    profiles=tuple(
                        AdmittedProviderProfileCapacity.model_validate(item)
                        for item in profiles
                    ),
                    executionPlanRef=plan_ref,
                    agentRunWorkflowId=workflow.info().workflow_id,
                    agentRunRunId=workflow.info().run_id,
                    stepExecutionId=step_execution_id,
                    idempotencyKey=request.idempotency_key,
                    admissionEpoch=self._omnigent_admission_epoch,
                )
            }
        )
        # Validate the actual Activity handoff before either capacity owner is
        # contacted. Checking the original request alone misses the extra key
        # copy in its ticket. Retained histories preserve their recorded grant
        # and Activity ordering rather than failing a newly introduced budget.
        if workflow.patched(OMNIGENT_CAPACITY_PAYLOAD_PREFLIGHT_PATCH_ID):
            payload_bytes = len(
                admitted_request.model_dump_json(by_alias=True).encode("utf-8")
            )
            if payload_bytes > OMNIGENT_EXECUTION_HANDOFF_MAX_BYTES:
                raise ApplicationError(
                    "Agent execution request including admitted capacity must "
                    f"serialize to <= {OMNIGENT_EXECUTION_HANDOFF_MAX_BYTES} bytes; "
                    "use compact request identities and artifact refs for context",
                    type="AgentExecutionPayloadTooLarge",
                    non_retryable=True,
                )
        await self._admit_omnigent_provider_capacity(
            request=request,
            runtime_id=profiles[0]["providerRuntimeId"],
            profile_id=profiles[0]["providerProfileRef"],
            parent_info=parent_info,
            lease_purpose=(
                "execution_omnigent"
                if getattr(admission, "execution_realizer_ref", None)
                == "codex-profile-bound@1"
                else "execution_direct"
            ),
            lease_metadata={
                "stepExecutionId": step_execution_id,
                "idempotencyKey": request.idempotency_key,
                "executionPlanRef": plan_ref,
                "credentialGeneration": profiles[0].get("credentialGeneration"),
            },
            awaiting_host_capacity=(
                getattr(admission, "execution_realizer_ref", None)
                != "codex-profile-bound@1"
            ),
        )
        if (
            getattr(admission, "execution_realizer_ref", None)
            == "codex-profile-bound@1"
        ):
            # Codex's existing coordinator owns its OAuth host lifecycle. Only
            # Provider Profile admission moves out of the execution Activity.
            return admitted_request
        try:
            await self._await_omnigent_host_capacity(
                parent_info=parent_info,
                host_binding=self._omnigent_host_binding_identity(
                    request,
                    plan_ref=plan_ref,
                    host_class_ref=getattr(admission, "host_class_ref", None),
                    admission_epoch=self._omnigent_admission_epoch,
                ),
            )
        except BaseException:
            # Provider capacity acquired for an execution that never starts must
            # go back to the queue immediately.
            await self._release_omnigent_provider_capacity(request=request)
            raise
        return admitted_request

    def _omnigent_admits_capacity_before_activity(
        self,
        *,
        recorded_plan_realizer: str | None,
        admission: Any,
    ) -> bool:
        """Decide whether this run admits capacity before the execution Activity.

        MoonLadderStudios/MoonMind#3878 invariants 6 and 7: provider and
        generic-host capacity become durable workflow state before the long
        execution Activity, so work above the effective limit waits with an
        explicit reason and holds no execution slot.

        MoonLadderStudios/MoonMind#3880 requirement 4: a plan whose admission
        names the Activity as the capacity owner (today, a multi-profile plan —
        see ``_plan_capacity_authority``) cannot be admitted by the workflow,
        and an advertised pre-Activity path must not silently restore
        Activity-side queueing for it. New runs are therefore rejected before
        any execution slot or host is committed.

        Retained #3878-era histories recorded that same owner *and* the
        ``ActivityTaskScheduled`` event of their classified Activity-owned
        acquisition, because the owner used to be one term of the boolean this
        method replaces. The issue keeps that compatibility acquisition, so the
        rejection is gated behind its own patch marker: an old history replays
        onto the Activity-owned lane it already contains, a new run is rejected.
        """

        if recorded_plan_realizer == "codex-profile-bound@1":
            # Retained histories already scheduled Activity-owned acquisition.
            # A fresh marker preserves those commands through worker upgrades.
            return workflow.patched(CODEX_PRE_ACTIVITY_CAPACITY_ADMISSION_PATCH_ID)
        if recorded_plan_realizer != "generic-omnigent-host@1":
            return False
        if not workflow.patched(
            OMNIGENT_PRE_ACTIVITY_CAPACITY_ADMISSION_PATCH_ID
        ):
            return False
        capacity_owner = str(
            getattr(admission, "capacity_acquisition_owner", "workflow")
        )
        if capacity_owner == "workflow":
            return True
        if not workflow.patched(
            OMNIGENT_MULTI_PROFILE_ADMISSION_REJECTION_PATCH_ID
        ):
            # Replay of a history recorded before the rejection existed. It
            # already scheduled the Activity-owned execution; raising here
            # would be non-deterministic against its own recorded events.
            return False
        raise ApplicationError(
            "Omnigent execution plan requires Activity-owned capacity "
            "acquisition, which the pre-Activity admission path does not "
            "support",
            type="CapacityAdmissionOwnerUnsupported",
            non_retryable=True,
        )

    def _omnigent_uses_remaining_budget_retry(
        self,
        *,
        act_name: str,
        admission: Any,
        admit_capacity_before_activity: bool,
    ) -> bool:
        if act_name == "integration.omnigent.profile_bound_execute":
            return workflow.patched(OMNIGENT_PROFILE_BOUND_REMAINING_BUDGET_PATCH_ID)
        # A ScheduleToStart timeout on a server-side retry does not prove
        # the first delivery never owned a host. Reuse the profile-bound
        # single-shot owner so new Codex admissions can distinguish them.
        return (
            act_name == "integration.omnigent.execute"
            and admit_capacity_before_activity
            and getattr(admission, "execution_realizer_ref", None)
            == "codex-profile-bound@1"
            and workflow.patched(CODEX_EXECUTION_HANDOFF_RECOVERY_PATCH_ID)
        )

    @staticmethod
    def _omnigent_host_binding_identity(
        request: AgentExecutionRequest,
        *,
        plan_ref: str,
        host_class_ref: str | None,
        admission_epoch: int = 0,
    ) -> dict[str, Any]:
        """Name this run's stable generic-host reservation.

        MoonLadderStudios/MoonMind#3880 requirement 5: pre-admission and
        allocation must resolve the same host lease identity, so the workflow
        hands the activity the plan, request and host class the allocation will
        use rather than a bare precheck flag. The admission epoch travels with
        them because a re-admission is a new attempt whose predecessor's host
        lease was already released.
        """

        normalized_host_class = str(host_class_ref or "").strip()
        if not normalized_host_class:
            return {}
        return {
            "executionPlanRef": plan_ref,
            "idempotencyKey": request.idempotency_key,
            "hostClassRef": normalized_host_class,
            "admissionEpoch": int(admission_epoch),
        }

    @staticmethod
    def _omnigent_execution_plan_ref(request: AgentExecutionRequest) -> str:
        """Return the committed execution plan this capacity is admitted for.

        The plan-bound generic-host lane is *selected* by
        ``request.omnigent_execution_plan``, and the execution Activity loads
        that binding's persisted plan and derives its stable runtime binding
        from the loaded ``plan.planRef``
        (``moonmind/omnigent/realizers/generic_host.py``). The committed plan
        reference must therefore be read from the same authority the lane is
        defined by. ``parameters['executionPlanRef']`` is an optional
        workflow-authored surface that ``MoonMindRunWorkflow`` writes only when
        the caller supplied a workflow-level ``executionPlanRef``; the API and
        scheduler start paths author only ``omnigentExecutionPlan``, so reading
        the parameter alone leaves the default production run with no plan
        authority at all.
        """

        binding_ref = str(
            getattr(request.omnigent_execution_plan, "plan_ref", "") or ""
        ).strip()
        parameters = request.parameters
        parameter_ref = ""
        if isinstance(parameters, Mapping):
            parameter_ref = str(parameters.get("executionPlanRef") or "").strip()
        if binding_ref and parameter_ref and binding_ref != parameter_ref:
            # Two different committed plans cannot both be the one this
            # capacity is admitted for. Preferring either would fence the
            # Activity against a plan the workflow never admitted, so this is
            # a plan-substitution conflict and fails closed.
            raise ApplicationError(
                "Omnigent execution plan authority conflicts with the admitted "
                "executionPlanRef parameter",
                type="OmnigentExecutionPlanAuthorityConflict",
                non_retryable=True,
            )
        return binding_ref or parameter_ref

    @staticmethod
    def _omnigent_capacity_profiles(
        admission: Any,
        *,
        request: AgentExecutionRequest,
    ) -> list[dict[str, Any]]:
        """Return the exact Provider Profiles to admit, in deterministic order.

        MoonLadderStudios/MoonMind#3880 requirement 4: multi-profile support is
        explicit. The ProviderProfileManager ledger holds at most one lease per
        requester workflow, so an all-required workflow-owned admission across
        several profiles is not expressible without a second capacity ledger —
        which this program forbids. Such a plan is therefore rejected before
        execution rather than routed back to Activity-side queueing.
        """

        recorded = getattr(admission, "capacity_profiles", None) or ()
        profiles: list[dict[str, Any]] = [
            {
                "providerProfileRef": str(
                    getattr(item, "provider_profile_ref", "")
                ).strip(),
                "providerRuntimeId": str(
                    getattr(item, "provider_runtime_id", "")
                ).strip(),
                "capacityScopeRef": getattr(item, "capacity_scope_ref", None)
                or None,
                "credentialGeneration": getattr(
                    item, "credential_generation", None
                ),
            }
            for item in recorded
        ]
        if not profiles:
            profiles = [
                {
                    "providerProfileRef": str(
                        getattr(admission, "provider_profile_ref", None)
                        or request.execution_profile_ref
                        or ""
                    ).strip(),
                    "providerRuntimeId": str(
                        getattr(admission, "provider_runtime_id", None) or ""
                    ).strip(),
                    "capacityScopeRef": (
                        getattr(admission, "capacity_scope_ref", None) or None
                    ),
                    "credentialGeneration": None,
                }
            ]
        if any(
            not item["providerProfileRef"] or not item["providerRuntimeId"]
            for item in profiles
        ):
            # An explicit plan must never execute without its named capacity
            # authority; guessing a runtime family could route the request to
            # the wrong capacity ledger.
            raise ApplicationError(
                "Omnigent execution plan admission omitted Provider Profile "
                "capacity authority",
                type="ProviderProfileCapacityAuthorityMissing",
                non_retryable=True,
            )
        profiles.sort(key=lambda item: item["providerProfileRef"])
        if len({item["providerProfileRef"] for item in profiles}) > 1:
            raise ApplicationError(
                "Omnigent execution plans that select more than one Provider "
                "Profile are not supported by pre-Activity capacity admission",
                type="MultiProfileCapacityAdmissionUnsupported",
                non_retryable=True,
            )
        return profiles

    async def _admit_omnigent_provider_capacity(
        self,
        *,
        request: AgentExecutionRequest,
        runtime_id: str,
        profile_id: str,
        parent_info: Any,
        lease_metadata: dict[str, Any] | None = None,
        lease_purpose: str = "execution_direct",
        awaiting_host_capacity: bool = False,
    ) -> None:
        """Admit Provider Profile capacity before the long execution Activity.

        MoonLadderStudios/MoonMind#3878 invariants 1 and 6. The manager is the
        single capacity ledger, so this reuses its durable queue protocol
        (``request_slot`` / ``slot_assigned``) rather than adding a second one.
        Two properties follow:

        * the wait is durable workflow state and occupies no execution
          Activity slot or execution timeout; and
        * this workflow is the lease owner, so ``integration.omnigent.execute``
          observes ``already_held`` and never queues inside the Activity.

        Capacity unavailability never reroutes an explicit plan: this waits for
        the exact selected profile and nothing else (invariant 12).

        ``lease_metadata`` records the durable fence identity — plan, step,
        request and credential generation — on the manager's lease row, so the
        execution Activity can positively establish the admitted identity by
        inspection (MoonLadderStudios/MoonMind#3880).
        """

        manager_id = self._manager_workflow_id(runtime_id)
        fence_metadata = {
            key: value
            for key, value in (lease_metadata or {}).items()
            if value is not None and str(value).strip() != ""
        }
        self.slot_assigned_event.clear()
        self._omnigent_capacity_state = "queued"
        manager_handle = await self._ensure_manager_and_signal(
            manager_id,
            runtime_id,
            request_slot=False,
        )
        await self._sync_manager_profiles(
            manager_id=manager_id,
            manager_handle=manager_handle,
            runtime_id=runtime_id,
        )
        await self._ensure_manager_and_signal(
            manager_id,
            runtime_id,
            request_slot=True,
            execution_profile_ref=profile_id,
            request_priority=self._request_priority(request),
            request_queue_metadata=self._request_queue_metadata(request),
            lease_metadata=fence_metadata,
            lease_purpose=lease_purpose,
            **({"profile_selector": request.profile_selector.model_dump(by_alias=True, exclude_none=True)}
               if self._profile_selector_has_constraints(request.profile_selector)
               and self._workflow_patch_enabled(AGENT_RUN_SELECTED_POOL_SHARED_PLAN_PATCH_ID) else {}),
        )
        self._omnigent_capacity_runtime_id = runtime_id
        waited_seconds = 0
        preserve_request = workflow.patched(
            OMNIGENT_DURABLE_CAPACITY_OBSERVATION_PATCH_ID
        )
        wait_deadline = (
            workflow.now() + timedelta(seconds=_OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS)
            if preserve_request
            else None
        )

        context = getattr(self, "_execution_budget", None)
        execution_deadline = context.execution_deadline if context is not None else None
        if execution_deadline is not None:
            wait_deadline = (
                min(wait_deadline, execution_deadline)
                if wait_deadline
                else execution_deadline
            )

        def remaining_wait():
            if wait_deadline is None:
                return _OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS - waited_seconds
            return (wait_deadline - workflow.now()).total_seconds()

        def capacity_timeout():
            if execution_deadline is not None and workflow.now() >= execution_deadline:
                return asyncio.TimeoutError(
                    "Remediation wall-clock deadline expired during provider capacity wait"
                )
            elapsed = (
                _OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS
                if preserve_request
                else waited_seconds
            )
            return ApplicationError(
                "Omnigent Provider Profile capacity was not admitted for "
                f"profile={profile_id} runtime={runtime_id} after "
                f"{elapsed}s of durable queueing",
                type="SlotAcquisitionTimeout",
                non_retryable=True,
            )

        while not self.slot_assigned_event.is_set():
            if (
                preserve_request or execution_deadline is not None
            ) and remaining_wait() <= 0:
                raise capacity_timeout()
            self.run_status = RunStatus.awaiting_slot
            await self._signal_parent_child_state_changed(
                parent_info,
                "awaiting_slot",
                await self._inspected_provider_slot_waiting_reason(
                    manager_id=manager_id,
                    runtime_id=runtime_id,
                    request=request,
                ),
            )
            if self.slot_assigned_event.is_set():
                break
            if (
                preserve_request or execution_deadline is not None
            ) and remaining_wait() <= 0:
                raise capacity_timeout()
            try:
                await workflow.wait_condition(
                    lambda: self.slot_assigned_event.is_set(),
                    timeout=timedelta(
                        seconds=(
                            min(_SLOT_WAIT_TIMEOUT_SECONDS, remaining_wait())
                            if preserve_request or execution_deadline is not None
                            else _SLOT_WAIT_TIMEOUT_SECONDS
                        )
                    ),
                )
            except TimeoutError:
                waited_seconds += _SLOT_WAIT_TIMEOUT_SECONDS
                if remaining_wait() <= 0:
                    raise capacity_timeout()
                # The durable request stays queued in the manager; re-assert it
                # only after confirming the manager is not holding it already.
                try:
                    manager_state = await self._manager_state_for_slot_wait(
                        runtime_id=runtime_id,
                        requester_workflow_id=workflow.info().workflow_id,
                        execution_profile_ref=profile_id,
                    )
                except CancelledError:
                    raise
                except Exception as exc:
                    if not preserve_request or is_cancelled_exception(exc):
                        raise
                    self._get_logger().warning(
                        "Provider manager %s observation failed; preserving the "
                        "durable capacity request: %s",
                        manager_id,
                        exc,
                    )
                    continue
                if preserve_request:
                    if remaining_wait() <= 0:
                        raise capacity_timeout()
                    if (
                        manager_state.get("inspection_succeeded") is False
                        or manager_state.get("error") == "invalid_manager_state_payload"
                    ):
                        continue
                if manager_state.get("requester_pending") is True:
                    continue
                if self._profile_id_from_manager_lease(manager_state) == profile_id:
                    # The grant landed while the signal was in flight.
                    self._assigned_profile_id = profile_id
                    self._assigned_slot_fencing_generation = (
                        _coerce_fencing_generation(
                            manager_state.get("requester_fencing_generation")
                        )
                    )
                    self._capacity_ever_granted = True
                    self.slot_assigned_event.set()
                    break
                await self._ensure_manager_and_signal(
                    manager_id,
                    runtime_id,
                    request_slot=True,
                    execution_profile_ref=profile_id,
                    request_priority=self._request_priority(request),
                    request_queue_metadata=self._request_queue_metadata(request),
                    lease_metadata=fence_metadata,
                    lease_purpose=lease_purpose,
                )
        if preserve_request and remaining_wait() <= 0:
            raise capacity_timeout()
        admitted_profile_id = str(self._assigned_profile_id or "").strip()
        if admitted_profile_id and admitted_profile_id != profile_id:
            # An explicit Omnigent plan must never execute against a profile the
            # plan did not select. Release the wrong grant and fail closed.
            await self._release_omnigent_provider_capacity(
                profile_id=admitted_profile_id, request=request
            )
            raise ApplicationError(
                "ProviderProfileManager admitted a profile the Omnigent "
                "execution plan did not select",
                type="ProviderProfileSelectionConflict",
                non_retryable=True,
            )
        self._omnigent_capacity_profile_id = profile_id
        self._omnigent_capacity_state = "granted"
        if self._workflow_patch_enabled(AGENT_RUN_GRANTED_PROFILE_PROGRESS_PATCH_ID):
            await self._signal_parent_granted_profile(
                parent_info,
                runtime_id,
                # Preserve the launch observation already recorded by older
                # generic admissions. New grants do not start product work
                # until the required host capacity is also admitted.
                awaiting_host_capacity=(
                    awaiting_host_capacity
                    and self._workflow_patch_enabled(
                        AGENT_RUN_PROFILE_GRANT_HOST_WAIT_PATCH_ID
                    )
                ),
            )

    async def _execute_omnigent_with_admitted_capacity(
        self,
        *,
        act_name: str,
        request: AgentExecutionRequest,
        admission: Any,
        parent_info: Any,
        stc_seconds: int,
        admit_capacity_before_activity: bool,
        execution_plan_admission: bool = False,
        retry_policy: RetryPolicy | None = None,
    ) -> tuple[Any, Any]:
        """Run the generic Omnigent execution under one capacity authority.

        MoonLadderStudios/MoonMind#3878 invariants 6, 7 and 10 own the ordering:
        admit provider then host capacity as durable workflow state, run the
        long Activity, and release capacity last, by its owner.

        MoonLadderStudios/MoonMind#3880 AC5 owns the recovery: capacity that
        the ledger took back between admission and allocation is not a failed
        task. The provider lease is already released by the time it is observed,
        so nothing leaks; the host lease is keyed by this run's stable runtime
        binding, so a retry reuses the reservation instead of creating a second
        host. The run therefore returns to durable waiting under the same owner,
        bounded, instead of failing work that is still valid.

        Returns the Activity's result and the time capacity was admitted for the
        attempt that produced it (``None`` when this run admits no capacity).
        """

        admitted_at: Any = None
        capacity_requeue_attempts = 0
        readiness_wait_started = None
        recovering_interrupted_admission = False
        reconcile_admission = self._workflow_patch_enabled("omnigent-resume-owned-admission-v1")
        codex_capacity = (
            admit_capacity_before_activity
            and getattr(admission, "execution_realizer_ref", None)
            == "codex-profile-bound@1"
        )
        codex_handoff_recovery = codex_capacity and self._workflow_patch_enabled(
            CODEX_EXECUTION_HANDOFF_RECOVERY_PATCH_ID
        )
        while True:
            resuming = (
                reconcile_admission
                and admit_capacity_before_activity
                and self._omnigent_pending_request is not None
            )
            if resuming:
                pending = self._omnigent_pending_request
                if pending.idempotency_key != request.idempotency_key:
                    raise ApplicationError("A live admission belongs to another operation", non_retryable=True)
                request = pending
                admitted_at = self._omnigent_pending_admitted_at
            elif admit_capacity_before_activity:
                if getattr(self, "_execution_budget", None) is not None:
                    self._execution_budget = self._execution_budget.suspend(
                        workflow.now()
                    )
                request = await self._admit_omnigent_capacity_before_execution(
                    request=request,
                    admission=admission,
                    parent_info=parent_info,
                )
                admitted_at = workflow.now()
                if getattr(self, "_execution_budget", None) is not None:
                    self._execution_budget = self._execution_budget.resume(admitted_at)
                    request = request.model_copy(
                        update={"execution_budget": self._execution_budget}
                    )
                self.run_status = RunStatus.launching
                await self._signal_parent_child_state_changed(
                    parent_info,
                    "launching",
                    (
                        "Provider Profile capacity admitted; "
                        if codex_capacity
                        else "Provider Profile and generic host capacity admitted; "
                    )
                    + "waiting for an execution worker "
                    f"(bounded to {_OMNIGENT_EXECUTION_HANDOFF_SECONDS}s "
                    "independently of the execution budget). The Activity "
                    "reports launching again once it actually starts.",
                )
                # One owner across grant, scheduling and consumption: while the
                # Activity may control a live host, this workflow must not
                # release the capacity that host runs on.
                self._omnigent_capacity_state = "consumed"
                if reconcile_admission:
                    self._omnigent_pending_request = request
                    self._omnigent_pending_admitted_at = admitted_at
            handoff_bound: dict[str, Any] = {}
            if admit_capacity_before_activity:
                # The hand-off allowance is a queue bound, not extra execution
                # budget. ScheduleToClose alone cannot enforce it: an execution
                # queue with no free worker never starts StartToClose, so the
                # Activity would sit queued for the whole execution budget plus
                # the allowance while this workflow keeps holding the provider
                # lease it was admitted for. ScheduleToStart bounds exactly the
                # queue wait, so a starved fleet surfaces as a hand-off timeout
                # instead of a lease held for hours behind a worker that never
                # arrived.
                handoff_bound["schedule_to_start_timeout"] = timedelta(
                    seconds=_OMNIGENT_EXECUTION_HANDOFF_SECONDS
                )
            routed_overrides: dict[str, Any] = {}
            if retry_policy is not None:
                # MoonLadderStudios/MoonMind#4226: the profile-bound lane
                # owns its retry with the remaining budget, so each attempt
                # runs single-shot here instead of receiving a fresh
                # StartToClose from a server-side retry.
                routed_overrides["retry_policy"] = retry_policy
            activity_returned = False
            activity_never_started = False
            activity_started_at = workflow.now()
            try:
                result_payload = await self._execute_routed_activity(
                    act_name,
                    request,
                    start_to_close_timeout=timedelta(seconds=stc_seconds),
                    schedule_to_close_timeout=timedelta(
                        seconds=(
                            stc_seconds + _OMNIGENT_EXECUTION_HANDOFF_SECONDS
                            if admit_capacity_before_activity
                            else stc_seconds
                        )
                    ),
                    **handoff_bound,
                    **routed_overrides,
                    heartbeat_timeout=STREAMING_EXTERNAL_HEARTBEAT_TIMEOUT,
                    cancellation_type=(
                        # The workflow owns the provider lease but the Activity
                        # owns host, session, and credential cleanup. Waiting
                        # for cancellation to complete keeps those two facts
                        # consistent: with TRY_CANCEL the workflow goes terminal
                        # while the Activity still runs, the manager's
                        # terminal-owner verifier reclaims the lease, and the
                        # next run gets a slot whose host is still in use. The
                        # wait is bounded by the Activity's start-to-close and
                        # heartbeat timeouts.
                        ActivityCancellationType.WAIT_CANCELLATION_COMPLETED
                        if admit_capacity_before_activity
                        else ActivityCancellationType.TRY_CANCEL
                    ),
                )
                activity_returned = True
                if (
                    admit_capacity_before_activity
                    and self._workflow_patch_enabled(
                        OMNIGENT_COOLDOWN_BEFORE_RELEASE_PATCH_ID
                    )
                    # Retained pool parents retry inside this child. Their
                    # managed retry loop owns the per-attempt backoff.
                    and (
                        self._pool_native_request is None
                        or self._parent_owns_pool_step_retry(request)
                    )
                ):
                    result = AgentRunResult.model_validate(result_payload)
                    if self._result_requires_provider_cooldown(result):
                        # Once release_slot lands, the manager can immediately
                        # assign this account to another waiting Step.
                        self._omnigent_cooldown_reported = (
                            await self._report_omnigent_provider_cooldown(result=result)
                        )
            except Exception as exc:
                if codex_handoff_recovery and admitted_at is not None:
                    # The retry owner must not charge durable profile queueing
                    # against this execution. Preserve the clock even when
                    # known-unused capacity is released in finally below.
                    setattr(exc, "_omnigent_capacity_admitted_at", admitted_at)
                activity_never_started = (
                    codex_handoff_recovery
                    and reconcile_admission
                    and not resuming
                    and retry_policy is not None
                    and retry_policy.maximum_attempts == 1
                    and isinstance(exc, ActivityError)
                    and isinstance(exc.cause, TemporalTimeoutError)
                    and exc.cause.type == TimeoutType.SCHEDULE_TO_START
                )
                cause = exc
                while getattr(cause, "cause", None) is not None:
                    cause = cause.cause
                if (
                    getattr(cause, "type", type(cause).__name__)
                    != "OmnigentDeploymentNotReady"
                    or not self._workflow_patch_enabled(
                        "omnigent-deployment-readiness-wait-v1"
                    )
                    or not reconcile_admission
                ):
                    raise
                # Discovery failed before this delivery acquired host/session authority.
                # Retain any earlier admission for fenced reattachment. The API's
                # bootstrap reconciler repairs discovery independently of this queue.
                now = workflow.now()
                if readiness_wait_started is None:
                    readiness_wait_started = activity_started_at
                stc_seconds -= (now - activity_started_at).total_seconds()
                remaining = min(
                    stc_seconds,
                    _OMNIGENT_EXECUTION_HANDOFF_SECONDS
                    - (now - readiness_wait_started).total_seconds(),
                )
                if remaining <= 0:
                    raise ApplicationError(
                        "Omnigent deployment readiness wait exhausted; bootstrap "
                        "reconciliation did not restore server identity within the "
                        "remaining execution budget. Preserved admission requires "
                        "reconciliation.",
                        type="OmnigentDeploymentReadinessTimeout",
                        non_retryable=True,
                    ) from exc
                self.run_status = RunStatus.awaiting_callback
                await self._signal_parent_child_state_changed(
                    parent_info,
                    "awaiting_callback",
                    "Waiting for Omnigent deployment readiness; bootstrap "
                    "reconciliation owns recovery. Preserving the admitted execution.",
                )
                delay = min(30.0, remaining)
                await workflow.sleep(timedelta(seconds=delay))
                stc_seconds -= delay
                if stc_seconds <= 0 or delay >= remaining:
                    raise ApplicationError(
                        "Omnigent deployment readiness wait exhausted",
                        type="OmnigentDeploymentReadinessTimeout",
                        non_retryable=True,
                    ) from exc
                self.run_status = RunStatus.launching
                continue
            finally:
                # A heartbeat timeout or worker loss is not a cleanup receipt.
                # Keep the admitted request and lease while reconciliation may
                # find a live session; the runtime's existing binding/turn fence
                # owns reattachment. A single-shot ScheduleToStart timeout
                # on a fresh admission proves no host ever consumed it. A
                # resumed admission can still belong to an earlier live
                # delivery even when this delivery never started.
                cleanup_confirmed = activity_returned or activity_never_started
                if codex_capacity and activity_returned:
                    metadata = (
                        result_payload.get("metadata", {})
                        if isinstance(result_payload, Mapping)
                        else getattr(result_payload, "metadata", {})
                    )
                    cleanup_confirmed = (
                        isinstance(metadata, Mapping)
                        and metadata.get("admittedProviderCapacityCleanupCompleted")
                        is True
                    )
                if admit_capacity_before_activity and (
                    cleanup_confirmed
                    or (not codex_capacity and not reconcile_admission)
                ):
                    self._omnigent_capacity_state = "granted"
                    await self._release_omnigent_provider_capacity(
                        request=request
                    )
                    self._omnigent_pending_request = None
                    self._omnigent_pending_admitted_at = None
            requeue_reason = (
                self._omnigent_capacity_requeue_reason(result_payload, request=request)
                if admit_capacity_before_activity
                and (not codex_capacity or cleanup_confirmed)
                else None
            )
            if requeue_reason is None:
                return result_payload, admitted_at
            metadata = (
                result_payload.get("metadata", {})
                if isinstance(result_payload, Mapping)
                else getattr(result_payload, "metadata", {})
            )
            recovering_interrupted_admission = recovering_interrupted_admission or bool(
                metadata.get("admissionRecovery")
            )
            if recovering_interrupted_admission:
                # Only the new, validated cleanup receipt enters this branch;
                # historical code-only capacity refusals keep their commands.
                # Cleanup and Activity handoff consume the remaining execution
                # allowance. Durable capacity queueing remains outside it.
                stc_seconds -= (workflow.now() - activity_started_at).total_seconds()
                if stc_seconds <= 0:
                    return result_payload, admitted_at
            if (
                capacity_requeue_attempts
                >= _MAX_OMNIGENT_CAPACITY_REQUEUE_ATTEMPTS
            ):
                return result_payload, admitted_at
            capacity_requeue_attempts += 1
            parameters = dict(request.parameters)
            capacity = request.admitted_provider_capacity
            if (capacity is not None and capacity.execution_plan_ref
                    and self._workflow_patch_enabled("omnigent-codex-seed-lineage-v1")):
                lineage = list(parameters.get("_codexSeedAdmissionLineage") or [])
                lineage.append({
                    "executionPlanRef": capacity.execution_plan_ref,
                    "idempotencyKey": request.idempotency_key,
                    "admissionEpoch": capacity.admission_epoch,
                    "runtimeBindingRef": stable_binding_id(
                        execution_plan_ref=capacity.execution_plan_ref,
                        idempotency_key=request.idempotency_key,
                        admission_epoch=capacity.admission_epoch,
                    ),
                })
                parameters["_codexSeedAdmissionLineage"] = lineage
            request = request.model_copy(
                update={"admitted_provider_capacity": None, "parameters": parameters}
            )
            # The next ticket must fence against the authority that exists now,
            # not the one this attempt was already refused for.
            admission = await self._refreshed_omnigent_capacity_authority(
                request=request,
                admission=admission,
                include_execution_plan_ref=execution_plan_admission,
            )
            self.run_status = RunStatus.awaiting_slot
            await self._signal_parent_child_state_changed(
                parent_info,
                "awaiting_slot",
                "Re-admitting Omnigent capacity: "
                f"{requeue_reason} was lost after admission "
                f"(attempt {capacity_requeue_attempts} of "
                f"{_MAX_OMNIGENT_CAPACITY_REQUEUE_ATTEMPTS}).",
            )

    async def _execute_profile_bound_with_remaining_budget(
        self,
        *,
        act_name: str,
        request: Any,
        admission: Any,
        parent_info: Any,
        stc_seconds: int,
        admit_capacity_before_activity: bool,
        execution_plan_admission: bool,
    ) -> tuple[Any, Any]:
        """Run the profile-bound lane with single-shot attempts.

        MoonLadderStudios/MoonMind#4226: Temporal activity retries each
        receive a fresh StartToClose, so a second attempt on the same
        session must not get a fresh 6h budget. Each attempt runs with
        ``maximum_attempts=1`` and attempt 2 inherits the parent's
        remaining ScheduleToClose budget via
        :func:`profile_bound_retry_start_to_close_seconds` instead of a
        fresh full window.
        """

        single_attempt = RetryPolicy(
            initial_interval=timedelta(seconds=5),
            backoff_coefficient=2.0,
            maximum_interval=timedelta(seconds=300),
            maximum_attempts=1,
        )
        lane_start = workflow.now()
        try:
            return await self._execute_omnigent_with_admitted_capacity(
                act_name=act_name,
                request=request,
                admission=admission,
                parent_info=parent_info,
                stc_seconds=stc_seconds,
                admit_capacity_before_activity=admit_capacity_before_activity,
                execution_plan_admission=execution_plan_admission,
                retry_policy=single_attempt,
            )
        except CancelledError:
            raise
        except Exception as exc:
            if is_cancelled_exception(exc) and self._workflow_patch_enabled(
                OMNIGENT_PROFILE_BOUND_CANCEL_NO_RETRY_PATCH_ID
            ):
                # A cancelled Activity arrives as ActivityError, not
                # CancelledError. Its WAIT_CANCELLATION_COMPLETED cleanup
                # already settled the runtime binding, so a retry would only
                # reconcile a cleaned binding and report a binding conflict in
                # place of the cancellation. Old histories keep their retry.
                raise
            cause = exc
            while cause is not None:
                if getattr(cause, "non_retryable", False):
                    raise
                if (
                    getattr(cause, "type", type(cause).__name__)
                    in _OMNIGENT_RECONCILIATION_REQUIRED_ERROR_TYPES
                    and self._workflow_patch_enabled(
                        OMNIGENT_PROFILE_BOUND_RECONCILIATION_PATCH_ID
                    )
                ):
                    # The runtime already tried its bounded same-session
                    # recovery and left uncertain work behind a parked command.
                    # A same-key retry would only hit that fence and obscure
                    # this cause. Old histories retain their recorded retry.
                    raise
                cause = getattr(cause, "cause", None)
            budget_start = getattr(exc, "_omnigent_capacity_admitted_at", lane_start)
            elapsed = (workflow.now() - budget_start).total_seconds()
            context = getattr(self, "_execution_budget", None)
            if context is not None:
                remaining = context.remaining_seconds(workflow.now())
                retry_stc = remaining if remaining > 0 else None
            else:
                # Replay adapter for commands recorded with the minimum retry
                # window. Current attempts use the admitted context directly.
                retry_stc = profile_bound_retry_start_to_close_seconds(
                    first_stc_seconds=stc_seconds,
                    elapsed_seconds=elapsed,
                )
            if retry_stc is None:
                # The first attempt consumed the whole budget: propagate the
                # original failure so the run records a timeout instead of
                # mutating the provider or repository after the lane's
                # execution authority expired.
                raise
            # One bounded continuation: attempt 2 inherits the remaining
            # budget computed above (equal to the full window when the
            # first attempt failed before the clock advanced).
            return await self._execute_omnigent_with_admitted_capacity(
                act_name=act_name,
                request=request,
                admission=admission,
                parent_info=parent_info,
                stc_seconds=retry_stc,
                admit_capacity_before_activity=admit_capacity_before_activity,
                execution_plan_admission=execution_plan_admission,
                retry_policy=single_attempt,
            )

    @staticmethod
    def _omnigent_capacity_requeue_reason(
        result_payload: Any,
        *,
        request: AgentExecutionRequest | None = None,
    ) -> str | None:
        """Name the capacity this run lost after admission, if any.

        MoonLadderStudios/MoonMind#3880 AC5. The execution Activity projects a
        typed platform code rather than raising, so a host slot taken between
        pre-admission and allocation arrives here as a terminal-looking result.
        It is not terminal: the work is still valid and nothing was consumed,
        so it returns to durable waiting instead of failing the task.
        """

        metadata = (
            result_payload.get("metadata")
            if isinstance(result_payload, Mapping)
            else getattr(result_payload, "metadata", None)
        )
        if isinstance(metadata, Mapping) and "admissionRecovery" in metadata:
            # A hint/error code cannot authorize another host. The lifecycle
            # owner must prove pre-session cleanup for this exact admission.
            # Old recorded results have no receipt and keep their old path.
            failure_class = (
                result_payload.get("failureClass")
                if isinstance(result_payload, Mapping)
                else getattr(result_payload, "failure_class", None)
            )
            if not failure_class:
                return None
            try:
                recovery = AgentAdmissionRecovery.model_validate(
                    metadata["admissionRecovery"]
                )
            except ValidationError:
                return None
            capacity = (
                request.admitted_provider_capacity if request is not None else None
            )
            if capacity is None or request is None:
                return None
            if (
                recovery.execution_plan_ref != capacity.execution_plan_ref
                or recovery.admission_epoch != capacity.admission_epoch
                or recovery.runtime_binding_ref
                != stable_binding_id(
                    execution_plan_ref=capacity.execution_plan_ref,
                    idempotency_key=request.idempotency_key,
                    admission_epoch=capacity.admission_epoch,
                )
            ):
                return None
            return "generic host admission (pre-session cleanup verified)"
        if isinstance(result_payload, Mapping):
            code = result_payload.get("providerErrorCode")
        else:
            code = getattr(result_payload, "provider_error_code", None)
        return _OMNIGENT_CAPACITY_REQUEUE_CODES.get(str(code or "").strip())

    @staticmethod
    def _profile_id_from_manager_lease(
        manager_state: Mapping[str, Any],
    ) -> str | None:
        """Return the profile this requester already holds, per the manager."""

        held = manager_state.get("requester_profile_id")
        normalized = str(held or "").strip()
        return normalized or None

    async def _release_omnigent_provider_capacity(
        self,
        *,
        profile_id: str | None = None,
        request: AgentExecutionRequest,
    ) -> None:
        """Release workflow-owned Omnigent provider capacity, last and once.

        MoonLadderStudios/MoonMind#3878 invariant 10: the Activity has already
        drained the provider session, host, and credential state by the time
        this runs. Releasing twice is harmless — the manager's release is keyed
        by requester ID — but this clears the local ownership marker so a retry
        loop cannot release a lease it no longer owns.

        MoonLadderStudios/MoonMind#3880 requirement 3: while the capacity is
        ``consumed`` an execution Activity attempt may still control a live
        host. Releasing then would hand that host to the next run, so this
        refuses and leaves reclamation to the Activity's own cleanup and, if
        this workflow is gone, to the manager's terminal-owner verification.
        """

        if profile_id is None and self._omnigent_capacity_state == "consumed":
            self._get_logger().warning(
                "Refusing to release Omnigent provider capacity while an "
                "execution Activity attempt may still control its host"
            )
            return
        released_profile_id = profile_id or self._omnigent_capacity_profile_id
        runtime_id = self._omnigent_capacity_runtime_id
        if not released_profile_id or not runtime_id:
            return
        if profile_id is None:
            self._omnigent_capacity_profile_id = None
            self._omnigent_capacity_state = "released"
        try:
            manager_handle = workflow.get_external_workflow_handle(
                self._manager_workflow_id(runtime_id)
            )
            await manager_handle.signal(
                "release_slot",
                self._release_slot_payload(
                    profile_id=released_profile_id,
                    request=request,
                ),
            )
        except Exception:
            # The manager evicts an expired lease as its own safety net, so a
            # failed release delays capacity rather than losing it.
            self._get_logger().warning(
                "Failed to release Omnigent provider capacity for profile %s",
                released_profile_id,
                exc_info=True,
            )

    async def _report_omnigent_provider_cooldown(
        self,
        *,
        cooldown_seconds: int | None = None,
        profile_id: str | None = None,
        result: AgentRunResult | None = None,
    ) -> bool:
        """Report a provider rate limit against workflow-owned Omnigent capacity.

        MoonLadderStudios/MoonMind#3878: the generic realizer has no independent
        ``record_cooldown`` call, and the managed cooldown branch is gated on a
        manager handle this path never holds. Without this report the lease is
        released and the profile stays at its configured ceiling, so repeated
        runs keep hitting the provider instead of lowering effective admission.
        """

        reported_profile_id = (
            str(profile_id or self._omnigent_capacity_profile_id or "").strip()
        )
        runtime_id = self._omnigent_capacity_runtime_id
        if not reported_profile_id or not runtime_id:
            return False
        payload: dict[str, Any] = {"profile_id": reported_profile_id}
        if cooldown_seconds is not None:
            payload["cooldown_seconds"] = max(1, int(cooldown_seconds))
        if result is not None:
            payload["requester_workflow_id"] = workflow.info().workflow_id
        observed = result or self.final_result
        if (
            observed is not None
            and workflow.patched("agent-run-provider-disposition-precedence-v1")
        ):
            failure = observed.provider_failure
            if result is not None:
                failure = failure or result.metadata.get("providerFailure")
            event = provider_failure_event_from_metadata(failure)
            if result is not None and event is not None:
                # With no provider deadline, the manager applies its profile
                # policy. An absolute reset stays absolute across delivery.
                if event.retry_after_seconds is not None:
                    payload["retry_after_seconds"] = event.retry_after_seconds
                if event.reset_at:
                    payload["reset_at"] = event.reset_at
            if event is not None and event.provider_error_class:
                payload["failure_class"] = event.provider_error_class
        try:
            manager_handle = workflow.get_external_workflow_handle(
                self._manager_workflow_id(runtime_id)
            )
            await manager_handle.signal(
                "report_cooldown",
                payload,
            )
            return True
        except Exception:
            # Backpressure is an optimisation over the manager's own eviction
            # and cooldown safety nets, so a failed report must not fail the run.
            self._get_logger().warning(
                "Failed to report Omnigent provider cooldown for profile %s",
                reported_profile_id,
                exc_info=True,
            )
            return False

    async def _wait_for_budgeted_resume(self) -> None:
        """Pause productive time, but never extend an admitted wall-clock limit."""
        context = getattr(self, "_execution_budget", None)
        deadline = context.execution_deadline if context is not None else None
        if deadline is None:
            await workflow.wait_condition(lambda: not self._paused)
            return
        remaining = (deadline - workflow.now()).total_seconds()
        if remaining <= 0:
            raise asyncio.TimeoutError(
                "Remediation wall-clock deadline expired while paused"
            )
        await workflow.wait_condition(
            lambda: not self._paused, timeout=timedelta(seconds=remaining)
        )
        if workflow.now() >= deadline:
            raise asyncio.TimeoutError(
                "Remediation wall-clock deadline expired while paused"
            )

    async def _await_omnigent_host_capacity(
        self,
        *,
        parent_info: Any,
        host_binding: Mapping[str, Any] | None = None,
    ) -> None:
        """Wait durably for aggregate generic-host and cold-launch capacity.

        MoonLadderStudios/MoonMind#3878 invariant 7. The admission read is a
        short control activity; the wait is a workflow timer, so an oversubscribed
        machine never parks a long-running execution Activity.

        MoonLadderStudios/MoonMind#3880 requirement 5: ``host_binding`` names
        this run's stable host-lease identity so the activity reads whether the
        reservation already exists from the authoritative ledger. A requeue
        after a lost slot therefore reuses that reservation instead of racing
        for a second host.

        MoonLadderStudios/MoonMind#3881: the binding is the *only* thing that
        establishes an existing reservation. The superseded caller-asserted
        ``alreadyAllocated`` input is gone rather than deprecated: an ignored
        input that looks authoritative is worse than no input at all.
        """

        cumulative = workflow.patched("omnigent-cumulative-host-capacity-wait-v1")
        waited_seconds = (
            getattr(self, "_host_capacity_wait_seconds", 0) if cumulative else 0
        )
        context = getattr(self, "_execution_budget", None)
        execution_deadline = context.execution_deadline if context is not None else None
        while True:
            if execution_deadline is not None and workflow.now() >= execution_deadline:
                raise asyncio.TimeoutError(
                    "Remediation wall-clock deadline expired during host capacity wait"
                )
            decision = await self._execute_routed_activity(
                "omnigent.admit_generic_host_capacity",
                dict(host_binding or {}),
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
            )
            if not isinstance(decision, Mapping):
                # An unreadable admission payload must not silently widen
                # admission; treat it as a blocked check and retry bounded.
                decision = {
                    "admitted": False,
                    "retryAfterSeconds": _OMNIGENT_HOST_CAPACITY_RETRY_SECONDS,
                    "waitingReason": (
                        "Waiting for generic host capacity; "
                        "missing_condition=host_capacity_unreadable."
                    ),
                }
            if decision.get("admitted") is True:
                return
            if decision.get("unsatisfiable") is True:
                raise ApplicationError(
                    str(
                        decision.get("waitingReason")
                        or "Host demand exceeds machine limits"
                    ),
                    type="HostCapacityUnsatisfiable",
                    non_retryable=True,
                )
            retry_after = decision.get("retryAfterSeconds")
            if not isinstance(retry_after, int) or retry_after < 1:
                retry_after = _OMNIGENT_HOST_CAPACITY_RETRY_SECONDS
            if waited_seconds >= _OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS:
                raise ApplicationError(
                    "Generic Omnigent host capacity was not admitted after "
                    f"{waited_seconds}s: {decision.get('waitingReason')}",
                    type="HostCapacityAcquisitionTimeout",
                    non_retryable=True,
                )
            if cumulative:
                retry_after = min(
                    retry_after,
                    _OMNIGENT_CAPACITY_WAIT_CEILING_SECONDS - waited_seconds,
                )
            self.run_status = RunStatus.awaiting_slot
            await self._signal_parent_child_state_changed(
                parent_info,
                "awaiting_slot",
                str(
                    decision.get("waitingReason")
                    or "Waiting for generic host capacity."
                ),
            )
            if execution_deadline is not None:
                retry_after = min(
                    retry_after,
                    max(0, (execution_deadline - workflow.now()).total_seconds()),
                )
            await workflow.sleep(timedelta(seconds=retry_after))
            waited_seconds += retry_after
            if cumulative:
                self._host_capacity_wait_seconds = waited_seconds

    async def _reset_and_request_slot(
        self,
        manager_id: str,
        runtime_id: str,
        *,
        execution_profile_ref: str | None = None,
        profile_selector: dict | None = None,
        request_priority: int | None = None,
        request_queue_metadata: dict[str, Any] | None = None,
    ) -> workflow.ExternalWorkflowHandle:
        """Run the replay-only legacy recovery command and re-request a slot.

        The activity type is retained for histories that already scheduled it,
        but its implementation is non-destructive.
        """
        self._get_logger().warning(
            "Slot wait timed out — invoking legacy non-destructive ProviderProfileManager recovery for %s",
            manager_id,
        )
        await self._execute_routed_activity(
            "provider_profile.reset_manager",
            {"runtime_id": runtime_id},
            cancellation_type=ActivityCancellationType.TRY_CANCEL,
        )
        return await self._ensure_manager_and_signal(
            manager_id,
            runtime_id,
            request_slot=True,
            execution_profile_ref=execution_profile_ref,
            profile_selector=profile_selector,
            request_priority=request_priority,
            request_queue_metadata=request_queue_metadata,
        )

    async def _recover_and_request_slot(
        self,
        manager_id: str,
        runtime_id: str,
        *,
        execution_profile_ref: str | None = None,
        profile_selector: dict | None = None,
        request_priority: int | None = None,
        request_queue_metadata: dict[str, Any] | None = None,
    ) -> workflow.ExternalWorkflowHandle:
        """Ensure the singleton exists and re-request without revoking leases."""
        self._get_logger().warning(
            "Slot wait timed out — ensuring ProviderProfileManager %s without resetting lease authority",
            manager_id,
        )
        await self._execute_routed_activity(
            "provider_profile.ensure_manager",
            {"runtime_id": runtime_id},
            cancellation_type=ActivityCancellationType.TRY_CANCEL,
        )
        return await self._ensure_manager_and_signal(
            manager_id,
            runtime_id,
            request_slot=True,
            execution_profile_ref=execution_profile_ref,
            profile_selector=profile_selector,
            request_priority=request_priority,
            request_queue_metadata=request_queue_metadata,
        )

    async def _ensure_manager_started(
        self,
        manager_id: str,
        runtime_id: str,
    ) -> workflow.ExternalWorkflowHandle:
        """Return a provider-profile manager handle without requesting a slot."""
        return await self._ensure_manager_and_signal(
            manager_id,
            runtime_id,
            request_slot=False,
            execution_profile_ref=None,
            profile_selector=None,
            request_priority=None,
            request_queue_metadata=None,
        )

    async def _sync_manager_profiles(
        self,
        *,
        manager_id: str,
        manager_handle: workflow.ExternalWorkflowHandle,
        runtime_id: str,
    ) -> int:
        """Best-effort manager refresh from DB-backed provider_profile.list snapshot."""
        try:
            profile_snapshot = await self._execute_routed_activity(
                "provider_profile.list",
                {"runtime_id": runtime_id},
                cancellation_type=ActivityCancellationType.TRY_CANCEL,
            )
            profiles = []
            if isinstance(profile_snapshot, dict):
                raw_profiles = profile_snapshot.get("profiles", [])
                if isinstance(raw_profiles, list):
                    profiles = raw_profiles
            self._profile_owner_id = requester_owner_id(profile_snapshot)
            own_profiles = owned_profiles(profiles, self._profile_owner_id)
            self._profile_snapshots = {
                str(profile.get("profile_id")).strip(): profile
                for profile in own_profiles
                if str(profile.get("profile_id", "")).strip()
            }
            signal_payload = {"profiles": profiles}
            for attempt in range(2):
                try:
                    await manager_handle.signal("sync_profiles", signal_payload)
                    break
                except ApplicationError as exc:
                    if "ExternalWorkflowExecutionNotFound" not in (
                        getattr(exc, "type", None) or str(exc)
                    ):
                        raise
                    if attempt > 0:
                        raise
                self._get_logger().warning(
                    "ProviderProfileManager %s not found, auto-starting before profile sync",
                    manager_id,
                )
                await self._execute_routed_activity(
                    "provider_profile.ensure_manager",
                    {"runtime_id": runtime_id},
                    cancellation_type=ActivityCancellationType.TRY_CANCEL,
                )
                manager_handle = workflow.get_external_workflow_handle(manager_id)
            return len(own_profiles)
        except Exception as exc:
            if getattr(
                self, "_execution_budget", None
            ) is not None and is_cancelled_exception(exc):
                # The workflow owner handles cancellation; it cannot become
                # another admission attempt. Old histories retain their commands.
                raise
            self._get_logger().warning(
                "Failed to sync provider profiles for runtime_id=%s; continuing with manager state",
                runtime_id,
                exc_info=True,
            )
            return -1

    def _manager_workflow_id(self, runtime_id: str) -> str:
        """Return the manager workflow ID for this execution's compatibility line."""

        if workflow.patched(PROVIDER_PROFILE_MANAGER_ID_PATCH):
            return workflow_id_for_runtime(runtime_id)
        return _legacy_manager_workflow_id(runtime_id)

    def _lease_group_id(self) -> str | None:
        parent_info = workflow.info().parent
        if parent_info is None:
            return None
        return str(parent_info.workflow_id or "").strip() or None

    def _release_slot_payload(
        self,
        *,
        profile_id: str | None,
        request: AgentExecutionRequest,
        reserve_for_followup: bool = False,
    ) -> dict[str, Any]:
        payload = {
            "requester_workflow_id": workflow.info().workflow_id,
            "profile_id": profile_id,
        }
        if (
            self._assigned_slot_fencing_generation is not None
            and profile_id is not None
            and profile_id == self._assigned_profile_id
        ):
            # Fence the release to the exact grant this run holds. A retry
            # that re-sends this signal after the owner ID was granted again
            # must not release the replacement holder. A generation is quoted
            # only for the profile it was assigned with; anything else stays
            # legacy unfenced so an unrelated release cannot be refused as
            # stale.
            payload["fencing_generation"] = self._assigned_slot_fencing_generation
        if workflow.patched(SLOT_HANDOFF_PATCH_ID):
            lease_group_id = self._lease_group_id()
            if lease_group_id:
                payload["lease_group_id"] = lease_group_id
            if reserve_for_followup and _request_reserves_slot_for_immediate_followup(
                request
            ):
                payload["handoff_ttl_seconds"] = _SLOT_HANDOFF_TTL_SECONDS
        return payload

    @workflow.signal
    def completion_signal(self, result_dict: dict) -> None:
        self.final_result = AgentRunResult(**result_dict)
        self.run_status = RunStatus.completed
        self.completion_event.set()

    @workflow.signal
    def slot_assigned(self, payload: dict) -> None:
        self._assigned_profile_id = payload.get("profile_id")
        self._assigned_slot_fencing_generation = _coerce_fencing_generation(
            payload.get("fencing_generation")
        )
        self._capacity_ever_granted = True
        self.slot_assigned_event.set()

    @workflow.signal
    def pool_plan_prepared(self, payload: dict) -> None:
        """Accept only the response for this selected, still-fenced grant."""
        if (
            self._pool_plan_request_id is not None
            and payload.get("requestId") == self._pool_plan_request_id
            and payload.get("fencingGeneration") == self._pool_plan_fence
            and self._assigned_slot_fencing_generation == self._pool_plan_fence
        ):
            self._pool_plan_response = payload

    async def _prepare_selected_pool_shared_request(
        self, *, request: AgentExecutionRequest, runtime_id: str,
        manager_handle: Any, original_profile_ref: str | None,
    ) -> AgentExecutionRequest:
        self._pool_plan_response = None
        self._pool_plan_request_id = request.idempotency_key
        self._pool_plan_fence = self._assigned_slot_fencing_generation
        local_source_handoff = self._workflow_patch_enabled(
            "agent-run-local-source-grant-v1"
        )
        try:
            exported = False
            while True:
                self._pool_plan_response = None
                await manager_handle.signal(
                    "prepare_shared_execution_plan",
                    {
                        "owner_id": workflow.info().workflow_id,
                        "runId": workflow.info().run_id,
                        "profile_id": request.execution_profile_ref,
                        "fencing_generation": self._pool_plan_fence,
                        "originalProfileRef": original_profile_ref,
                        "request": request.model_dump(mode="json", by_alias=True),
                        **(
                            {"localSourceHandoff": True} if local_source_handoff else {}
                        ),
                    },
                )
                context = getattr(self, "_execution_budget", None)
                plan_wait_seconds = 240
                if context is not None and context.execution_deadline is not None:
                    plan_wait_seconds = min(
                        plan_wait_seconds, context.remaining_seconds(workflow.now())
                    )
                    if plan_wait_seconds <= 0:
                        raise asyncio.TimeoutError(
                            "Remediation wall-clock deadline expired awaiting pool plan"
                        )
                await workflow.wait_condition(
                    lambda: self._pool_plan_response is not None,
                    timeout=timedelta(seconds=plan_wait_seconds),
                )
                result = self._pool_plan_response
                if result.get("disposition") != "source_export_required":
                    break
                if not local_source_handoff:
                    raise ApplicationError(
                        "Retained workflow cannot export an initial source",
                        type="InitialSourceHandoffUnavailable",
                        non_retryable=True,
                    )
                if exported:
                    raise ApplicationError(
                        "Initial source export did not finalize its durable receipt",
                        type="InitialSourceHandoffIncomplete",
                        non_retryable=True,
                    )
                exported = True
                await self._execute_routed_activity(
                    "agent_runtime.export_initial_source",
                    {
                        "runtime_id": runtime_id,
                        "owner_id": workflow.info().workflow_id,
                        "runId": workflow.info().run_id,
                        "profile_id": request.execution_profile_ref,
                        "fencing_generation": self._pool_plan_fence,
                        "originalProfileRef": original_profile_ref,
                        "request": request.model_dump(mode="json", by_alias=True),
                    },
                    cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                )
            if result.get("disposition") == "native":
                metadata = request.parameters.get("metadata")
                hints = metadata.get("moonmind") if isinstance(metadata, Mapping) else None
                if (
                    isinstance(hints, Mapping)
                    and hints.get("sharedCheckpointRequired") is True
                    and self._workflow_patch_enabled(AGENT_RUN_SHARED_POOL_STEP_RETRY_PATCH_ID)
                ):
                    raise ApplicationError(
                        "Selected Profile settings cannot restore the admitted shared checkpoint",
                        type="SelectedProfileSharedCheckpointUnavailable", non_retryable=True,
                    )
                if (
                    request.step_execution is not None
                    and request.step_execution.runtime_session_context is not None
                    and self._workflow_patch_enabled(AGENT_RUN_UNTRANSLATED_SHARED_CONTEXT_PATCH_ID)
                ):
                    raise ApplicationError(
                        "Selected Profile settings cannot carry the admitted shared context",
                        type="SelectedProfileSharedContextUnavailable", non_retryable=True,
                    )
                return request
            if result.get("disposition") != "shared":
                raise ApplicationError(
                    "Selected pool plan preparation is unconfirmed: " + str(result.get("reason")),
                    type="SelectedPoolPlanPreparationFailed", non_retryable=True,
                )
            selected = AgentExecutionRequest.model_validate(result["request"])
            unchanged = ("execution_profile_ref", "correlation_id", "idempotency_key", "instruction_ref",
                         "runtime_command", "input_refs", "timeout_policy", "execution_budget", "terminal_contract")
            if (
                selected.agent_kind != "external" or selected.agent_id != "omnigent"
                or selected.omnigent_execution_plan is None
                or any(getattr(selected, key) != getattr(request, key) for key in unchanged)
                or selected.step_execution is None
                or selected.step_execution.step_execution_id != request.step_execution.step_execution_id
            ):
                raise ApplicationError("Selected pool plan changed its admitted request",
                                       type="SelectedPoolPlanIdentityConflict", non_retryable=True)
            return selected
        finally:
            self._pool_plan_request_id = None
            self._pool_plan_fence = None

    @staticmethod
    def _saved_pool_workspace_ref(result: AgentRunResult | None, *, canonical: bool = False) -> str | None:
        saved = (
            result.metadata.get("savedWorkspaceCheckpoint")
            if result is not None
            else None
        )
        reference = saved.get("archiveRef") if isinstance(saved, Mapping) else None
        if canonical and isinstance(saved, Mapping) and saved.get("baseCommit") and saved.get("checkpointRef"):
            reference = saved["checkpointRef"]
        if (
            isinstance(reference, str)
            and reference.startswith("artifact:")
            and not any(character.isspace() for character in reference)
            and len(reference) <= 1024
        ):
            return reference
        return None

    def _pool_cooldown_retry_request(
        self, native_request: AgentExecutionRequest
    ) -> AgentExecutionRequest:
        request = native_request.model_copy(deep=True)
        request.execution_budget = self._execution_budget
        if self._workflow_patch_enabled(AGENT_RUN_POOL_CONTEXT_RECEIPT_PATCH_ID):
            saved_workspace = self._saved_pool_workspace_ref(self.final_result)
            if saved_workspace is not None:
                if (
                    (request.workspace_spec.get("workspaceSource") or {}).get("kind") == "repository"
                    and request.canonical_repository_workspace_handoff
                    and self._workflow_patch_enabled(
                        AGENT_RUN_CANONICAL_REPOSITORY_WORKSPACE_PATCH_ID
                    )
                ):
                    request.workspace_spec = replace_repository_workspace_source(
                        request.workspace_spec, saved_workspace,
                        allow_pinned=(request.pinned_repository_workspace_handoff
                            and self._workflow_patch_enabled(
                                AGENT_RUN_PINNED_REPOSITORY_WORKSPACE_PATCH_ID
                            )),
                    )
                else:
                    request.workspace_spec["workspaceCheckpointRestoreRef"] = saved_workspace
                if (
                    (request.workspace_spec.get("workspaceSource") or {}).get("kind")
                    == "scratch"
                    and self._workflow_patch_enabled(
                        AGENT_RUN_POOL_CHECKPOINT_SOURCE_PATCH_ID
                    )
                ):
                    # Saved work replaces the original scratch workspace. Keep
                    # pre-patch retry requests unchanged during history replay.
                    request.workspace_spec.pop("workspaceSource")
        return request

    def _with_dispatch_pool_context(self, result: AgentRunResult) -> AgentRunResult:
        original = self._pool_native_request
        if (
            original is None
            or self._managed_runtime_id(original.agent_id) != "codex_cli"
            or not isinstance(result.metadata.get("runtimeSessionContext"), Mapping)
            or not self._workflow_patch_enabled(AGENT_RUN_POOL_CONTEXT_RECEIPT_PATCH_ID)
        ):
            return result
        receipt = DispatchPoolContextReceipt(
            executionProfileRef=original.execution_profile_ref,
            workspaceCheckpointRestoreRef=self._saved_pool_workspace_ref(
                result, canonical=self._workflow_patch_enabled(AGENT_RUN_POOL_CANONICAL_WORKSPACE_HANDOFF_PATCH_ID),
            ),
        )
        return result.model_copy(
            update={
                "metadata": {
                    **result.metadata,
                    "dispatchPoolContext": receipt.model_dump(
                        by_alias=True, mode="json", exclude_none=True
                    ),
                }
            }
        )

    def _parent_owns_pool_step_retry(self, request: AgentExecutionRequest) -> bool:
        metadata = request.parameters.get("metadata")
        hints = metadata.get("moonmind") if isinstance(metadata, Mapping) else None
        return (
            self._workflow_patch_enabled(AGENT_RUN_SHARED_POOL_STEP_RETRY_PATCH_ID)
            and isinstance(hints, Mapping)
            and hints.get("sharedStepRecovery") is True
        )

    def _shared_pool_step_retry_result(
        self, request: AgentExecutionRequest, result: AgentRunResult
    ) -> AgentRunResult | None:
        if (
            not self._parent_owns_pool_step_retry(request)
            or self._pool_native_request is None
            or self._omnigent_capacity_state != "released"
        ):
            return None
        # The delivered journal remains immutable. The parent owns the fresh
        # Step Execution, its remaining budget and the remotely saved inputs.
        return result.model_copy(update={"retry_recommendation": "retry_step_execution"})

    def _uses_selected_pool_shared_admission(self, request: AgentExecutionRequest, runtime_id: str) -> bool:
        metadata = request.parameters.get("metadata")
        hints = metadata.get("moonmind") if isinstance(metadata, Mapping) else None
        # Old parents cannot carry the converted child's account/context receipt.
        # This capability hint selects the transition, never launch authority.
        return (
            runtime_id in {"codex_cli", "claude_code"}
            and (
                self._profile_selector_has_constraints(request.profile_selector)
                or bool(request.execution_profile_ref)
                and self._workflow_patch_enabled(AGENT_RUN_SELECTED_FIXED_SHARED_PLAN_PATCH_ID)
            )
            and self._assigned_slot_fencing_generation is not None
            and self._workflow_patch_enabled(AGENT_RUN_SELECTED_POOL_SHARED_PLAN_PATCH_ID)
            and (
                not self._workflow_patch_enabled(AGENT_RUN_POOL_PARENT_HANDOFF_PATCH_ID)
                or isinstance(hints, Mapping) and hints.get("poolContextHandoff") is True
            )
        )

    @workflow.update(name="Pause")
    def pause(self) -> None:
        self._paused = True

    @workflow.signal(name="Pause")
    def pause_from_parent(self) -> None:
        self.pause()

    @pause.validator
    def validate_pause(self) -> None:
        if self._paused:
            raise ValueError("Agent run is already paused.")
        if self.run_status in _TERMINAL_RUN_STATUSES:
            raise ValueError("Cannot pause a terminal agent run.")

    @workflow.update(name="Resume")
    def resume(self) -> None:
        self._paused = False

    @workflow.signal(name="Resume")
    def resume_from_parent(self) -> None:
        self.resume()

    @resume.validator
    def validate_resume(self) -> None:
        if not self._paused:
            raise ValueError("Agent run is not paused.")
        if self.run_status in _TERMINAL_RUN_STATUSES:
            raise ValueError("Cannot resume a terminal agent run.")

    @workflow.signal
    def update_runtime_selection(self, payload: dict[str, Any] | None = None) -> None:
        payload = payload or {}
        update_payload: dict[str, Any] = {}
        profile_ref_source_keys = {
            "executionProfileRef",
            "execution_profile_ref",
            "profileId",
            "profile_id",
            "providerProfile",
        }
        for source_key, target_key in (
            ("executionProfileRef", "executionProfileRef"),
            ("execution_profile_ref", "executionProfileRef"),
            ("profileId", "executionProfileRef"),
            ("profile_id", "executionProfileRef"),
            ("providerProfile", "executionProfileRef"),
            ("model", "model"),
            ("requestedModel", "model"),
            ("requested_model", "model"),
            ("effort", "effort"),
            ("targetRuntime", "targetRuntime"),
            ("target_runtime", "targetRuntime"),
        ):
            value = payload.get(source_key)
            if value is None:
                continue
            if isinstance(value, str):
                value = value.strip()
                if not value:
                    if (
                        target_key == "executionProfileRef"
                        and source_key in profile_ref_source_keys
                        and workflow.patched(RUNTIME_SELECTION_PROFILE_CLEAR_PATCH_ID)
                    ):
                        update_payload[target_key] = ""
                    continue
            update_payload[target_key] = value
        parameters_patch = payload.get("parametersPatch") or payload.get(
            "parameters_patch"
        )
        if isinstance(parameters_patch, Mapping):
            update_payload["parametersPatch"] = dict(parameters_patch)
        profile_selector = payload.get("profileSelector") or payload.get(
            "profile_selector"
        )
        if isinstance(profile_selector, Mapping):
            update_payload["profileSelector"] = dict(profile_selector)
        if update_payload:
            self._pending_runtime_selection_update = update_payload
            self.runtime_selection_updated_event.set()

    @staticmethod
    def _mapping_copy(value: Any) -> dict[str, Any]:
        return dict(value) if isinstance(value, Mapping) else {}

    @staticmethod
    def _drop_runtime_profile_fields(runtime_payload: dict[str, Any]) -> None:
        for key in (
            "executionProfileRef",
            "execution_profile_ref",
            "profileId",
            "profile_id",
            "providerProfile",
            "provider_profile",
        ):
            runtime_payload.pop(key, None)

    @staticmethod
    def _drop_runtime_profile_selector_fields(runtime_payload: dict[str, Any]) -> None:
        for key in ("profileSelector", "profile_selector"):
            runtime_payload.pop(key, None)

    @staticmethod
    def _drop_runtime_model_fields(runtime_payload: dict[str, Any]) -> None:
        for key in (
            "model",
            "requestedModel",
            "requested_model",
            "resolvedModel",
            "resolved_model",
            "modelTier",
            "model_tier",
            "tierFallback",
            "tier_fallback",
            "tierPreview",
            "modelTierResolution",
            "modelSource",
        ):
            runtime_payload.pop(key, None)

    @staticmethod
    def _drop_runtime_effort_fields(runtime_payload: dict[str, Any]) -> None:
        for key in ("effort", "requestedEffort", "requested_effort"):
            runtime_payload.pop(key, None)

    @staticmethod
    def _has_runtime_profile_field(runtime_payload: Mapping[str, Any]) -> bool:
        return any(
            key in runtime_payload
            for key in (
                "executionProfileRef",
                "execution_profile_ref",
                "profileId",
                "profile_id",
                "providerProfile",
                "provider_profile",
            )
        )

    def _has_profile_selection_update(
        self,
        *,
        payload: Mapping[str, Any],
        parameters_patch: Any,
    ) -> bool:
        if self._has_runtime_profile_field(payload):
            return True
        if not isinstance(parameters_patch, Mapping):
            return False
        if self._has_runtime_profile_field(parameters_patch):
            return True
        for key in ("task", "authoredTaskInput", "workflow"):
            nested_payload = parameters_patch.get(key)
            if not isinstance(nested_payload, Mapping):
                continue
            runtime_payload = nested_payload.get("runtime")
            if isinstance(runtime_payload, Mapping) and self._has_runtime_profile_field(
                runtime_payload
            ):
                return True
        return False

    def _profile_ref_targets_different_runtime(
        self,
        *,
        profile_id: str,
        runtime_id: str,
    ) -> bool:
        snapshots = self._profile_snapshots
        if not isinstance(snapshots, Mapping):
            return False
        snapshot = snapshots.get(profile_id)
        if not isinstance(snapshot, Mapping):
            return False
        snapshot_runtime_id = str(snapshot.get("runtime_id") or "").strip()
        if not snapshot_runtime_id:
            return False
        return self._managed_runtime_id(snapshot_runtime_id) != self._managed_runtime_id(
            runtime_id
        )

    def _clear_runtime_profile_selection(
        self,
        request: AgentExecutionRequest,
    ) -> None:
        request.execution_profile_ref = None
        params = dict(request.parameters or {})
        self._drop_runtime_profile_fields(params)
        for key in ("task", "authoredTaskInput", "workflow"):
            payload = self._mapping_copy(params.get(key))
            runtime_payload = self._mapping_copy(payload.get("runtime"))
            if runtime_payload:
                self._drop_runtime_profile_fields(runtime_payload)
                payload["runtime"] = runtime_payload
                params[key] = payload
        request.parameters = params

    def _apply_runtime_selection_update(
        self,
        request: AgentExecutionRequest,
        payload: Mapping[str, Any],
        *,
        refresh_derived_selection: bool = False,
    ) -> None:
        if self._workflow_patch_enabled("agent-run-supported-runtime-admission-v1"):
            target_runtime = str(payload.get("targetRuntime") or "").strip()
            if target_runtime:
                try:
                    resolve_runtime_execution_capabilities(target_runtime)
                except ValueError as exc:
                    raise ApplicationError(str(exc), non_retryable=True) from exc
        previous_runtime_id = self._managed_runtime_id(request.agent_id)
        params = dict(request.parameters or {})
        preserve_model_selection = self._workflow_patch_enabled(
            "agent-run-model-selection-presence-4636-v1"
        )
        parameters_patch = payload.get("parametersPatch")
        editable_runtime_payload_keys = {"task", "authoredTaskInput"}
        if refresh_derived_selection:
            editable_runtime_payload_keys.add("authoredWorkflowInput")
            if preserve_model_selection:
                editable_runtime_payload_keys.add("workflow")
        if isinstance(parameters_patch, Mapping):
            for key, value in parameters_patch.items():
                if key in editable_runtime_payload_keys and isinstance(value, Mapping):
                    existing_payload = self._mapping_copy(params.get(key))
                    runtime_patch = value.get("runtime")
                    if isinstance(runtime_patch, Mapping):
                        existing_runtime = self._mapping_copy(
                            existing_payload.get("runtime")
                        )
                        existing_runtime.update(dict(runtime_patch))
                        existing_payload.update(dict(value))
                        existing_payload["runtime"] = existing_runtime
                    else:
                        existing_payload.update(dict(value))
                    params[key] = existing_payload
                else:
                    params[key] = value

        authored_selection = (
            payload.get("runtime") if preserve_model_selection else None
        )
        if (
            preserve_model_selection
            and not isinstance(authored_selection, Mapping)
            and isinstance(parameters_patch, Mapping)
        ):
            for key in (
                "task",
                "workflow",
                "authoredTaskInput",
                "authoredWorkflowInput",
            ):
                block = parameters_patch.get(key)
                if isinstance(block, Mapping) and isinstance(
                    block.get("runtime"), Mapping
                ):
                    authored_selection = block["runtime"]
        if preserve_model_selection and not isinstance(authored_selection, Mapping):
            # Saved selection supplies untouched fields, not an explicit edit.
            candidates = [params.get("runtime")]
            candidates.extend(
                block.get("runtime")
                for key in ("task", "workflow", "authoredTaskInput")
                if isinstance(block := params.get(key), Mapping)
            )
            authored_selection = next(
                (
                    source
                    for source in candidates
                    if isinstance(source, Mapping) and model_selection_fields(source)
                ),
                None,
            )
            if self._workflow_patch_enabled(
                "agent-run-model-selection-flat-edit-4636-v1"
            ):
                # The signal normalizes supported aliases, while parametersPatch
                # retains explicit nulls. Nested selection/reset above remains
                # authoritative; only flat edits need the saved companion.
                flat_selection = model_selection_fields(payload)
                if isinstance(parameters_patch, Mapping):
                    flat_selection.update(model_selection_fields(parameters_patch))
                if flat_selection:
                    authored_selection = merge_runtime_selection(
                        authored_selection or {}, flat_selection
                    )

        task_payload = self._mapping_copy(params.get("task"))
        task_runtime = self._mapping_copy(task_payload.get("runtime"))
        authored_payload = self._mapping_copy(params.get("authoredTaskInput"))
        authored_runtime = self._mapping_copy(authored_payload.get("runtime"))
        authored_workflow_payload = (
            self._mapping_copy(params.get("authoredWorkflowInput"))
            if refresh_derived_selection
            else {}
        )
        authored_workflow_runtime = self._mapping_copy(
            authored_workflow_payload.get("runtime")
        )
        workflow_payload = self._mapping_copy(params.get("workflow"))
        workflow_runtime = self._mapping_copy(workflow_payload.get("runtime"))

        previous_profile_ref = request.execution_profile_ref
        previous_selector_payload = request.profile_selector.model_dump(
            by_alias=True,
            exclude_none=True,
        )

        profile_id = str(payload.get("executionProfileRef") or "").strip()
        explicit_profile_selection_update = self._has_profile_selection_update(
            payload=payload,
            parameters_patch=parameters_patch,
        )
        if profile_id.lower() == "auto":
            profile_id = ""

        model = str(payload.get("model") or "").strip()
        if model:
            params["model"] = model
            params["requestedModel"] = model
            task_runtime["model"] = model
            authored_runtime["model"] = model
            authored_workflow_runtime["model"] = model
            workflow_runtime["model"] = model

        effort = str(payload.get("effort") or "").strip()
        if effort:
            params["effort"] = effort
            task_runtime["effort"] = effort
            authored_runtime["effort"] = effort
            authored_workflow_runtime["effort"] = effort
            workflow_runtime["effort"] = effort

        target_runtime = str(payload.get("targetRuntime") or "").strip()
        if target_runtime:
            request.agent_id = target_runtime
            params["targetRuntime"] = target_runtime
            task_runtime["mode"] = target_runtime
            authored_runtime["mode"] = target_runtime
            authored_workflow_runtime["mode"] = target_runtime
            workflow_runtime["mode"] = target_runtime
        current_runtime_id = self._managed_runtime_id(request.agent_id)
        runtime_changed = current_runtime_id != previous_runtime_id

        if (
            profile_id
            and runtime_changed
            and self._profile_ref_targets_different_runtime(
                profile_id=profile_id,
                runtime_id=current_runtime_id,
            )
        ):
            profile_id = ""

        if profile_id:
            request.execution_profile_ref = profile_id
            params["profileId"] = profile_id
            task_runtime["profileId"] = profile_id
            authored_runtime["profileId"] = profile_id
            authored_workflow_runtime["profileId"] = profile_id
            workflow_runtime["profileId"] = profile_id
        elif runtime_changed:
            request.execution_profile_ref = None
            self._drop_runtime_profile_fields(params)
            self._drop_runtime_profile_fields(task_runtime)
            self._drop_runtime_profile_fields(authored_runtime)
            self._drop_runtime_profile_fields(authored_workflow_runtime)
            self._drop_runtime_profile_fields(workflow_runtime)
        elif explicit_profile_selection_update:
            request.execution_profile_ref = None
            self._drop_runtime_profile_fields(params)
            self._drop_runtime_profile_fields(task_runtime)
            self._drop_runtime_profile_fields(authored_runtime)
            self._drop_runtime_profile_fields(authored_workflow_runtime)
            self._drop_runtime_profile_fields(workflow_runtime)

        profile_selector_payload = payload.get("profileSelector")
        if not isinstance(profile_selector_payload, Mapping) and not runtime_changed:
            if isinstance(parameters_patch, Mapping):
                candidate_selector = parameters_patch.get("profileSelector")
                if not isinstance(candidate_selector, Mapping):
                    candidate_selector = parameters_patch.get("profile_selector")
                if isinstance(candidate_selector, Mapping):
                    profile_selector_payload = candidate_selector
        if not isinstance(profile_selector_payload, Mapping) and not runtime_changed:
            task_patch = (
                parameters_patch.get("task")
                if isinstance(parameters_patch, Mapping)
                else None
            )
            task_runtime_patch = (
                task_patch.get("runtime") if isinstance(task_patch, Mapping) else None
            )
            if isinstance(task_runtime_patch, Mapping):
                task_selector = task_runtime_patch.get("profileSelector")
                if not isinstance(task_selector, Mapping):
                    task_selector = task_runtime_patch.get("profile_selector")
                if isinstance(task_selector, Mapping):
                    profile_selector_payload = task_selector
        if not isinstance(profile_selector_payload, Mapping) and not runtime_changed:
            authored_patch = (
                parameters_patch.get("authoredTaskInput")
                if isinstance(parameters_patch, Mapping)
                else None
            )
            authored_runtime_patch = (
                authored_patch.get("runtime")
                if isinstance(authored_patch, Mapping)
                else None
            )
            if isinstance(authored_runtime_patch, Mapping):
                authored_selector = authored_runtime_patch.get("profileSelector")
                if not isinstance(authored_selector, Mapping):
                    authored_selector = authored_runtime_patch.get("profile_selector")
                if isinstance(authored_selector, Mapping):
                    profile_selector_payload = authored_selector

        if isinstance(profile_selector_payload, Mapping):
            request.profile_selector = ProfileSelector.model_validate(
                dict(profile_selector_payload)
            )
            selector_params = request.profile_selector.model_dump(
                by_alias=True,
                exclude_none=True,
            )
            params["profileSelector"] = selector_params
            task_runtime["profileSelector"] = selector_params
            authored_runtime["profileSelector"] = selector_params
            authored_workflow_runtime["profileSelector"] = selector_params
            workflow_runtime["profileSelector"] = selector_params
        elif profile_id:
            request.profile_selector = ProfileSelector()
            params.pop("profileSelector", None)
            params.pop("profile_selector", None)
            task_runtime.pop("profileSelector", None)
            task_runtime.pop("profile_selector", None)
            authored_runtime.pop("profileSelector", None)
            authored_runtime.pop("profile_selector", None)
            authored_workflow_runtime.pop("profileSelector", None)
            authored_workflow_runtime.pop("profile_selector", None)
            workflow_runtime.pop("profileSelector", None)
            workflow_runtime.pop("profile_selector", None)
        elif runtime_changed or explicit_profile_selection_update:
            request.profile_selector = ProfileSelector()
            self._drop_runtime_profile_selector_fields(params)
            self._drop_runtime_profile_selector_fields(task_runtime)
            self._drop_runtime_profile_selector_fields(authored_runtime)
            self._drop_runtime_profile_selector_fields(authored_workflow_runtime)
            self._drop_runtime_profile_selector_fields(workflow_runtime)

        runtime_or_profile_changed = False
        if refresh_derived_selection:
            current_selector_payload = request.profile_selector.model_dump(
                by_alias=True,
                exclude_none=True,
            )
            profile_selection_changed = (
                request.execution_profile_ref != previous_profile_ref
                or current_selector_payload != previous_selector_payload
            )
            runtime_or_profile_changed = runtime_changed or profile_selection_changed
            requested_model_tier = None
            if isinstance(parameters_patch, Mapping):
                tier_sources: list[Mapping[str, Any]] = [parameters_patch]
                runtime_patch = parameters_patch.get("runtime")
                if isinstance(runtime_patch, Mapping):
                    tier_sources.append(runtime_patch)
                for container_key in (
                    "task",
                    "authoredTaskInput",
                    "authoredWorkflowInput",
                    "workflow",
                ):
                    container_patch = parameters_patch.get(container_key)
                    nested_runtime_patch = (
                        container_patch.get("runtime")
                        if isinstance(container_patch, Mapping)
                        else None
                    )
                    if isinstance(nested_runtime_patch, Mapping):
                        tier_sources.append(nested_runtime_patch)
                for tier_source in tier_sources:
                    for tier_key in ("modelTier", "model_tier"):
                        tier_value = tier_source.get(tier_key)
                        if tier_value not in (None, ""):
                            requested_model_tier = tier_value
            if (
                runtime_or_profile_changed
                and not model
                and requested_model_tier is None
            ):
                for runtime_payload in (
                    params,
                    task_runtime,
                    authored_runtime,
                    authored_workflow_runtime,
                    workflow_runtime,
                ):
                    self._drop_runtime_model_fields(runtime_payload)
            if runtime_or_profile_changed and not effort:
                for runtime_payload in (
                    params,
                    task_runtime,
                    authored_runtime,
                    authored_workflow_runtime,
                    workflow_runtime,
                ):
                    self._drop_runtime_effort_fields(runtime_payload)

        if isinstance(authored_selection, Mapping):
            selection = model_selection_fields(authored_selection)
            for runtime_payload in (
                params,
                task_runtime,
                authored_runtime,
                authored_workflow_runtime,
                workflow_runtime,
            ):
                for key in (
                    *MODEL_SELECTION_KEYS,
                    *SELECTION_DERIVED_KEYS,
                    "requestedModel",
                    "resolvedModel",
                    "resolvedEffort",
                ):
                    runtime_payload.pop(key, None)
                runtime_payload.update(selection)
            raw_runtime = self._mapping_copy(params.get("runtime"))
            for key in (*MODEL_SELECTION_KEYS, *SELECTION_DERIVED_KEYS):
                raw_runtime.pop(key, None)
            raw_runtime.update(selection)
            params["runtime"] = raw_runtime
            if request.step_execution is not None:
                previous = dict(request.step_execution.runtime_selection or {})
                for key in MODEL_SELECTION_KEYS:
                    previous.pop(key, None)
                previous.update(selection)
                request.step_execution.runtime_selection = previous

        if task_runtime or "runtime" in task_payload:
            task_payload["runtime"] = task_runtime
            params["task"] = task_payload
        if authored_runtime or "runtime" in authored_payload:
            authored_payload["runtime"] = authored_runtime
            params["authoredTaskInput"] = authored_payload
        if refresh_derived_selection and (
            authored_workflow_runtime or "runtime" in authored_workflow_payload
        ):
            authored_workflow_payload["runtime"] = authored_workflow_runtime
            params["authoredWorkflowInput"] = authored_workflow_payload
        if workflow_runtime or "runtime" in workflow_payload:
            workflow_payload["runtime"] = workflow_runtime
            params["workflow"] = workflow_payload
        request.parameters = params

        if refresh_derived_selection and request.step_execution is not None:
            runtime_selection = dict(request.step_execution.runtime_selection or {})
            runtime_selection["runtimeId"] = request.agent_id
            if request.execution_profile_ref:
                runtime_selection["executionProfileRef"] = (
                    request.execution_profile_ref
                )
            else:
                runtime_selection.pop("executionProfileRef", None)
            if model:
                runtime_selection["model"] = model
            elif runtime_or_profile_changed and not isinstance(
                authored_selection, Mapping
            ):
                runtime_selection.pop("model", None)
            if effort:
                runtime_selection["effort"] = effort
            elif runtime_or_profile_changed and not isinstance(
                authored_selection, Mapping
            ):
                runtime_selection.pop("effort", None)
            request.step_execution.runtime_selection = runtime_selection

    def _synchronize_runtime_selection_authority(
        self,
        request: AgentExecutionRequest,
    ) -> None:
        """Keep session and step runtime evidence aligned with the launch request.

        Runtime-selection edits are accepted while an AgentRun waits for a
        provider slot. A retried step can already carry the workflow-scoped
        managed-session binding from its previous execution, so changing the
        runtime or credential profile must detach an incompatible binding before
        any activity re-validates the request. The adapter-visible Step Execution
        projection is updated at the same boundary so it never claims the old
        runtime, profile, model, or effort after the executable request has
        changed.
        """

        runtime_id = self._managed_runtime_id(request.agent_id)
        managed_session_runtime_id = canonical_managed_session_runtime_id(
            request.agent_id
        )
        selected_profile_id = str(request.execution_profile_ref or "").strip()
        bound_profile_id = str(
            (
                request.managed_session.execution_profile_ref
                if request.managed_session is not None
                else ""
            )
            or ""
        ).strip()
        detached_managed_session = False
        if (
            request.managed_session is not None
            and (
                request.managed_session.runtime_id != managed_session_runtime_id
                or (
                    selected_profile_id
                    and bound_profile_id
                    and bound_profile_id != selected_profile_id
                )
            )
        ):
            request.managed_session = None
            detached_managed_session = True
            self._managed_session_detached_for_runtime_selection = True

        step_execution = request.step_execution
        if step_execution is not None:
            runtime_selection = dict(step_execution.runtime_selection or {})
            runtime_selection["runtimeId"] = runtime_id
            runtime_selection["agentKind"] = request.agent_kind

            parameters = (
                request.parameters
                if isinstance(request.parameters, Mapping)
                else {}
            )
            for key, parameter_keys in (
                ("model", ("model", "requestedModel")),
                ("effort", ("effort",)),
            ):
                value = next(
                    (
                        parameters.get(parameter_key)
                        for parameter_key in parameter_keys
                        if parameters.get(parameter_key) is not None
                    ),
                    None,
                )
                if value is None and any(
                    parameter_key in parameters
                    for parameter_key in parameter_keys
                ):
                    runtime_selection.pop(key, None)
                elif value is not None:
                    runtime_selection[key] = value
            if request.execution_profile_ref:
                runtime_selection["executionProfileRef"] = (
                    request.execution_profile_ref
                )
            else:
                runtime_selection.pop("executionProfileRef", None)

            step_update: dict[str, Any] = {
                "runtime_selection": runtime_selection,
            }
            if detached_managed_session:
                step_update["runtime_session_reset"] = None
            request.step_execution = step_execution.model_copy(update=step_update)

        # Assignment validation is intentionally not enabled on the canonical
        # Pydantic model. Re-validate the complete payload here, immediately
        # before it can cross an Activity boundary, to catch any future partial
        # runtime-selection mutation at its orchestration source.
        try:
            AgentExecutionRequest.model_validate(
                request.model_dump(mode="json", by_alias=True)
            )
        except ValidationError as exc:
            issue_summary = ", ".join(
                f"{'.'.join(str(part) for part in issue['loc'])}:{issue['type']}"
                for issue in exc.errors(include_input=False)
            )
            raise ApplicationError(
                "Runtime selection produced an invalid AgentExecutionRequest "
                f"({exc.error_count()} validation error(s): {issue_summary}).",
                type="InvalidRuntimeSelection",
                non_retryable=True,
            ) from exc

    def _validate_synced_profile_selection(
        self,
        *,
        profile_count: int,
        runtime_id: str,
        request: AgentExecutionRequest,
        clear_invalid_profile_for_runtime_change: bool = False,
    ) -> None:
        if profile_count == 0:
            intent = self._provider_slot_intent_summary(request)
            raise ApplicationError(
                "No launch-ready provider profiles found; "
                f"runtime={runtime_id}; {intent}; "
                "missing_condition=setup_required_or_policy.",
                type="ProfileResolutionError",
                non_retryable=True,
            )
        if request.execution_profile_ref:
            requested_profile_id = str(request.execution_profile_ref).strip()
            if (
                requested_profile_id
                and self._profile_snapshots
                and requested_profile_id not in self._profile_snapshots
            ):
                if clear_invalid_profile_for_runtime_change:
                    self._clear_runtime_profile_selection(request)
                    return
                intent = self._provider_slot_intent_summary(request)
                raise ApplicationError(
                    "Requested provider profile is not launch-ready; "
                    f"runtime={runtime_id}; {intent}; "
                    "missing_condition=setup_required_or_policy.",
                    type="ProfileResolutionError",
                    non_retryable=True,
                )

    async def _consume_runtime_selection_update_for_slot_wait(
        self,
        *,
        request: AgentExecutionRequest,
        manager_id: str,
        runtime_id: str,
    ) -> tuple[workflow.ExternalWorkflowHandle, str, str]:
        payload = self._pending_runtime_selection_update
        self._pending_runtime_selection_update = None
        self.runtime_selection_updated_event.clear()
        previous_manager_id = manager_id
        previous_profile_ref = request.execution_profile_ref
        previous_selector_payload = request.profile_selector.model_dump(
            by_alias=True,
            exclude_none=True,
        )
        assigned_profile_id = self._assigned_profile_id
        if payload:
            self._apply_runtime_selection_update(
                request,
                payload,
                refresh_derived_selection=workflow.patched(
                    AWAITING_SLOT_RUNTIME_PROFILE_EDIT_PATCH_ID
                ),
            )
            if workflow.patched(RUNTIME_SELECTION_SESSION_REBIND_PATCH_ID):
                self._synchronize_runtime_selection_authority(request)
        runtime_id = self._managed_runtime_id(request.agent_id)
        manager_id = self._manager_workflow_id(runtime_id)
        selector_payload = request.profile_selector.model_dump(
            by_alias=True,
            exclude_none=True,
        )
        slot_selection_changed = (
            request.execution_profile_ref != previous_profile_ref
            or selector_payload != previous_selector_payload
        )
        if manager_id != previous_manager_id or slot_selection_changed:
            previous_manager_handle = workflow.get_external_workflow_handle(
                previous_manager_id
            )
            try:
                await previous_manager_handle.signal(
                    "release_slot",
                    self._release_slot_payload(
                        profile_id=assigned_profile_id,
                        request=request,
                    ),
                )
            except ApplicationError as exc:
                if "ExternalWorkflowExecutionNotFound" not in (
                    getattr(exc, "type", None) or str(exc)
                ):
                    raise
            self.slot_assigned_event.clear()
            self._assigned_profile_id = None
            self._assigned_slot_fencing_generation = None
        else:
            manager_handle = workflow.get_external_workflow_handle(manager_id)
            profile_count = await self._sync_manager_profiles(
                manager_id=manager_id,
                manager_handle=manager_handle,
                runtime_id=runtime_id,
            )
            self._validate_synced_profile_selection(
                profile_count=profile_count,
                runtime_id=runtime_id,
                request=request,
            )
            return manager_handle, manager_id, runtime_id
        manager_handle = await self._ensure_manager_started(manager_id, runtime_id)
        profile_count = await self._sync_manager_profiles(
            manager_id=manager_id,
            manager_handle=manager_handle,
            runtime_id=runtime_id,
        )
        self._validate_synced_profile_selection(
            profile_count=profile_count,
            runtime_id=runtime_id,
            request=request,
            clear_invalid_profile_for_runtime_change=(
                manager_id != previous_manager_id
            ),
        )
        manager_handle = await self._ensure_manager_and_signal(
            manager_id,
            runtime_id,
            request_slot=True,
            execution_profile_ref=request.execution_profile_ref,
            profile_selector=selector_payload,
            request_priority=self._request_priority(request),
            request_queue_metadata=self._request_queue_metadata(request),
        )
        self._awaiting_slot_reason_override = None
        self._slot_wait_timeout_override_seconds = None
        return manager_handle, manager_id, runtime_id

    @staticmethod
    def _normalize_external_status(
        *,
        normalized_status: str | None,
        raw_status: object,
        provider_status: str | None,
    ) -> str:
        for candidate in (normalized_status, raw_status, provider_status):
            token = str(candidate or "").strip().lower()
            if not token:
                continue
            mapped = _EXTERNAL_STATUS_TO_RUN_STATUS.get(token)
            if mapped is not None:
                return mapped
        return RunStatus.awaiting_callback

    def _coerce_external_status_payload(
        self,
        *,
        status_payload: object,
        fallback_agent_id: str,
    ) -> AgentRunStatusModel:
        if isinstance(status_payload, AgentRunStatusModel):
            return status_payload

        payload: dict
        if isinstance(status_payload, dict):
            payload = status_payload
        else:
            payload = {
                "external_id": getattr(status_payload, "external_id", None),
                "externalId": getattr(status_payload, "externalId", None),
                "run_id": getattr(status_payload, "run_id", None),
                "runId": getattr(status_payload, "runId", None),
                "status": getattr(status_payload, "status", None),
                "normalized_status": getattr(status_payload, "normalized_status", None),
                "normalizedStatus": getattr(status_payload, "normalizedStatus", None),
                "provider_status": getattr(status_payload, "provider_status", None),
                "providerStatus": getattr(status_payload, "providerStatus", None),
                "url": getattr(status_payload, "url", None),
                "external_url": getattr(status_payload, "external_url", None),
                "externalUrl": getattr(status_payload, "externalUrl", None),
                "tracking_ref": getattr(status_payload, "tracking_ref", None),
                "trackingRef": getattr(status_payload, "trackingRef", None),
                "terminal": getattr(status_payload, "terminal", None),
                "agent_id": getattr(status_payload, "agent_id", None),
                "agentId": getattr(status_payload, "agentId", None),
                "metadata": getattr(status_payload, "metadata", None),
            }

        # Preferred path: canonical AgentRunStatus contract.
        try:
            return AgentRunStatusModel(**payload)
        except Exception:
            pass

        metadata = payload.get("metadata")
        metadata_dict = metadata if isinstance(metadata, dict) else {}

        external_id = str(
            payload.get("external_id")
            or payload.get("externalId")
            or payload.get("run_id")
            or payload.get("runId")
            or self.run_id
            or ""
        ).strip()
        if not external_id:
            raise ValueError("External status payload is missing external_id/run_id")

        normalized_status = str(
            payload.get("normalized_status")
            or payload.get("normalizedStatus")
            or metadata_dict.get("normalizedStatus")
            or metadata_dict.get("normalized_status")
            or ""
        ).strip().lower() or None
        provider_status = str(
            payload.get("provider_status")
            or payload.get("providerStatus")
            or metadata_dict.get("providerStatus")
            or metadata_dict.get("provider_status")
            or payload.get("status")
            or "unknown"
        ).strip()

        run_status = self._normalize_external_status(
            normalized_status=normalized_status,
            raw_status=payload.get("status"),
            provider_status=provider_status,
        )

        external_url = (
            payload.get("url")
            or payload.get("external_url")
            or payload.get("externalUrl")
            or metadata_dict.get("externalUrl")
            or metadata_dict.get("external_url")
        )
        tracking_ref = (
            payload.get("tracking_ref")
            or payload.get("trackingRef")
            or metadata_dict.get("trackingRef")
            or metadata_dict.get("tracking_ref")
        )
        terminal = bool(payload.get("terminal", run_status in _TERMINAL_RUN_STATUSES))

        agent_id = str(
            payload.get("agent_id")
            or payload.get("agentId")
            or self._external_agent_id
            or fallback_agent_id
        ).strip() or fallback_agent_id

        normalized_for_metadata = normalized_status or "unknown"
        result_metadata = {
            "providerStatus": provider_status,
            "normalizedStatus": normalized_for_metadata,
            "terminal": terminal,
        }
        if external_url is not None:
            result_metadata["externalUrl"] = external_url
        if tracking_ref is not None:
            result_metadata["trackingRef"] = tracking_ref

        return AgentRunStatusModel(
            runId=external_id,
            agentKind="external",
            agentId=agent_id,
            status=run_status,
            metadata=result_metadata,
        )

    @staticmethod
    def _coerce_external_start_status(
        handle_payload: dict[str, object],
    ) -> tuple[str, str]:
        """Map integration-start payload status fields into canonical run states."""
        normalized_token = str(
            handle_payload.get("normalized_status")
            or handle_payload.get("normalizedStatus")
            or ""
        ).strip().lower() or None
        run_status = MoonMindAgentRun._normalize_external_status(
            normalized_status=normalized_token,
            raw_status=handle_payload.get("status"),
            provider_status=str(
                handle_payload.get("provider_status")
                or handle_payload.get("providerStatus")
                or ""
            ).strip() or None,
        )
        valid_statuses = {
            "queued",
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
        }
        if run_status not in valid_statuses:
            raise ValueError(f"Unsupported run status from integration start: {run_status!r}")
        return run_status, (normalized_token or run_status)

    @staticmethod
    def _coerce_managed_status_payload(
        *,
        status_payload: object,
        run_id: str,
        fallback_agent_id: str,
    ) -> AgentRunStatusModel:
        if isinstance(status_payload, AgentRunStatusModel):
            return status_payload
        if isinstance(status_payload, dict):
            return AgentRunStatusModel(**status_payload)

        payload = {
            "runId": getattr(status_payload, "run_id", None)
            or getattr(status_payload, "runId", None)
            or run_id,
            "agentKind": "managed",
            "agentId": getattr(status_payload, "agent_id", None)
            or getattr(status_payload, "agentId", None)
            or fallback_agent_id,
            "status": getattr(status_payload, "status", None) or "running",
            "metadata": getattr(status_payload, "metadata", None) or {},
        }
        return AgentRunStatusModel(**payload)

    def _capacity_blocked(self) -> bool:
        """Queued for capacity this run asked for and has never been granted."""
        return (
            self._capacity_requested
            and not self.slot_assigned_event.is_set()
            and not self._capacity_ever_granted
        )

    @workflow.run
    async def run(self, request: AgentExecutionRequest) -> AgentRunResult:
        # #4644: reject queued/indirect unsupported work before capacity or launch.
        # Recorded histories retain their command sequence; release drainage is
        # owned by the existing update procedure.
        if workflow.patched("agent-run-supported-runtime-admission-v1"):
            try:
                resolve_runtime_execution_capabilities(request.agent_id)
            except ValueError as exc:
                raise ApplicationError(str(exc), non_retryable=True) from exc
        lease = request.parameters.get("issueClaimLease")
        if lease:
            from moonmind.workflows.temporal.github_issue_lease_workflow import execute_with_issue_lease

            if lease.get("workStarted") is True:
                self._capacity_ever_granted = True

            async def renew(payload):
                return await self._execute_routed_activity(
                    "github_issue.renew_claim", payload,
                    start_to_close_timeout=timedelta(seconds=25),
                    schedule_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )

            durable_capacity_wait = workflow.patched(
                AGENT_RUN_ISSUE_CLAIM_DURABLE_CAPACITY_WAIT_PATCH_ID
            )
            return await execute_with_issue_lease(
                lease=lease,
                execute=lambda: self._run_under_claim(request),
                renew=renew,
                # Capacity is owned by its durable queue. The claim owner
                # keeps identity/deadline checks without treating a busy slot
                # as loss of authority. Retain old decisions for replay.
                should_renew=(
                    None
                    if durable_capacity_wait
                    else lambda: not self._capacity_blocked()
                ),
            )
        return await self._run_under_claim(request)

    async def _run_under_claim(self, request: AgentExecutionRequest) -> AgentRunResult:
        self.agent_kind = request.agent_kind
        # MoonLadderStudios/MoonMind#1088: establish the progress identity
        # before any progress can be emitted or accepted.
        self._init_progress_identity(request)
        # Keep historical ``agentId: auto`` payloads decodable so existing
        # AgentRun histories can replay. Reject the planning sentinel only at
        # the versioned live-dispatch boundary for newly started workflows.
        if (
            workflow.patched(RESOLVED_RUNTIME_DISPATCH_PATCH_ID)
            and request.agent_id.strip().lower() == AUTO_RUNTIME_SENTINEL
        ):
            raise ApplicationError(
                "agentId must name the resolved agent runtime; "
                f"{AUTO_RUNTIME_SENTINEL!r} is a planning-time selection sentinel",
                non_retryable=True,
            )

        # One shared timeout authority for the run: the workflow execution budget
        # and the managed process supervisor's kill deadline resolve from the
        # same value, so an explicitly requested larger budget is honored at both
        # boundaries instead of the process being killed at the launch default.
        execution_budget = resolve_execution_budget(
            agent_kind=request.agent_kind,
            timeout_policy=request.timeout_policy,
        )
        if workflow.patched(LOGICAL_STEP_EXECUTION_BUDGET_PATCH_ID):
            self._execution_budget = request.execution_budget or ExecutionBudgetContext(
                budget=execution_budget,
                logicalStepId=(
                    request.step_execution.logical_step_id
                    if request.step_execution
                    else request.idempotency_key
                ),
                attemptId=workflow.info().workflow_id,
                admittedAt=workflow.now(),
            )
            execution_budget = self._execution_budget.budget
            request.execution_budget = self._execution_budget
        timeout_seconds = execution_budget.base_seconds
        # Progress-awareness is a decision change, so it is versioned. Runs
        # started before this patch keep the flat deadline they recorded.
        progress_aware_budget = workflow.patched(
            AGENT_RUN_PROGRESS_AWARE_EXECUTION_BUDGET_PATCH_ID
        )
        if workflow.patched(AGENT_RUN_SHARED_EXECUTION_BUDGET_PATCH_ID):
            self._publish_execution_budget(
                request=request,
                budget=execution_budget,
                progress_aware=progress_aware_budget,
            )

        # Loop for handling 429 cooldown & profile swaps safely within the timeout boundary
        overall_start = workflow.now()
        # Progress evidence for the progress-aware execution budget. ``None``
        # means no progress has been observed for this run yet, which the budget
        # treats exactly as the old flat deadline: only positively observed
        # progress buys an extension. Progress is defined by the same status
        # signature the no-progress watchdog uses, so there is one notion of
        # progress in the workflow rather than two that can disagree.
        last_progress_at: datetime | None = None
        last_context_progress_at: datetime | None = None

        def _budget_state() -> tuple[float, ExecutionBudgetVerdict, float]:
            """Read the clock once and derive ``(elapsed, verdict, deadline)``.

            One read per evaluation keeps elapsed and idle-progress measured from
            the same instant — deriving them from two separate ``workflow.now()``
            calls would let the verdict and the deadline disagree about where the
            run currently is. It also keeps the loop's clock-read count where it
            was before the budget became progress-aware.
            """

            nonlocal last_context_progress_at
            now = workflow.now()
            context = getattr(self, "_execution_budget", None)
            if context is not None:
                if (
                    last_progress_at is not None
                    and last_progress_at != last_context_progress_at
                ):
                    context = context.observe_progress(last_progress_at)
                    self._execution_budget = context
                    last_context_progress_at = last_progress_at
                elapsed_now = context.elapsed_seconds(now)
                deadline = context.budget.deadline_seconds(
                    context.last_progress_seconds
                )
                if context.execution_deadline is not None:
                    deadline = min(
                        deadline, elapsed_now + context.remaining_seconds(now)
                    )
                verdict = (
                    "continue"
                    if context.remaining_seconds(now) > 0
                    else (
                        "expired_max_budget"
                        if elapsed_now >= context.budget.max_seconds
                        or (
                            context.execution_deadline is not None
                            and now >= context.execution_deadline
                        )
                        else "expired_no_progress"
                    )
                )
                return elapsed_now, verdict, deadline
            elapsed_now = (now - overall_start).total_seconds()
            idle_now = self._budget_idle_progress_seconds(
                progress_aware=progress_aware_budget,
                last_progress_at=last_progress_at,
                now=now,
            )
            return (
                elapsed_now,
                self._budget_verdict_for(
                    budget=execution_budget,
                    progress_aware=progress_aware_budget,
                    elapsed_seconds=elapsed_now,
                    idle_progress_seconds=idle_now,
                ),
                self._budget_deadline_for(
                    budget=execution_budget,
                    progress_aware=progress_aware_budget,
                    elapsed_seconds=elapsed_now,
                    idle_progress_seconds=idle_now,
                ),
            )

        def _budget_remaining_seconds() -> float:
            """Seconds the run may still execute under its current budget."""

            elapsed_now, _, deadline_now = _budget_state()
            return deadline_now - elapsed_now

        def _budget_expiry_detail(verdict: ExecutionBudgetVerdict) -> str:
            return self._budget_expiry_detail_for(
                budget=execution_budget,
                progress_aware=progress_aware_budget,
                verdict=verdict,
            )

        use_managed_status_activity = workflow.patched(
            MANAGED_STATUS_ACTIVITY_PATCH_ID
        )
        use_omnigent_session_supervisor = workflow.patched(
            OMNIGENT_SESSION_SUPERVISOR_PATCH_ID
        )
        use_omnigent_session_admission = workflow.patched(
            OMNIGENT_SESSION_ADMISSION_PATCH_ID
        )
        use_compact_omnigent_resolve_intent = workflow.patched(
            OMNIGENT_COMPACT_RESOLVE_INTENT_PATCH_ID
        )
        use_compact_omnigent_workspace_checkpoint = workflow.patched(
            OMNIGENT_COMPACT_WORKSPACE_CHECKPOINT_PATCH_ID
        )
        use_omnigent_execution_plan_admission = workflow.patched(
            OMNIGENT_EXECUTION_PLAN_ADMISSION_PATCH_ID
        )
        requested_execution_profile_ref = request.execution_profile_ref
        resiliency_policy: Mapping[str, Any] = {}
        if workflow.patched(AGENT_RUN_RESILIENCY_POLICY_PATCH_ID):
            use_extended_claude_no_progress_window = True
            if (
                request.agent_kind == "managed"
                and self._managed_runtime_id(request.agent_id) == "claude_code"
            ):
                use_extended_claude_no_progress_window = workflow.patched(
                    AGENT_RUN_CLAUDE_NO_PROGRESS_POLICY_PATCH_ID
                )
            resiliency_policy = self._resiliency_policy_for_request(
                request,
                use_extended_claude_no_progress_window=(
                    use_extended_claude_no_progress_window
                ),
            )

        try:
            while True:
                self._omnigent_cooldown_reported = False
                skip_poll_and_fetch = False
                sticky_pinned_profile_on_cooldown_retry = workflow.patched(
                    STICKY_PINNED_PROFILE_COOLDOWN_RETRY_PATCH_ID
                )
                uses_codex_session_adapter = self._uses_codex_session_adapter(request)
                parent_info = workflow.info().parent
                (
                    elapsed,
                    pre_dispatch_verdict,
                    pre_dispatch_deadline,
                ) = _budget_state()
                if pre_dispatch_verdict != "continue":
                    self.run_status = RunStatus.timed_out
                    return await self._publish_terminal_result_with_compacted_replay_cleanup(
                        request=request,
                        result=self._timed_out_result(
                            request=request,
                            timeout_seconds=pre_dispatch_deadline,
                            elapsed_seconds=elapsed,
                            detail=(
                                "exceeded its execution budget before dispatching "
                                "a turn"
                            ),
                            budget=(
                                execution_budget if progress_aware_budget else None
                            ),
                            verdict=pre_dispatch_verdict,
                        ),
                    )

                manager_handle = None
                if self._paused:
                    if getattr(self, "_execution_budget", None) is not None:
                        self._execution_budget = self._execution_budget.suspend(
                            workflow.now()
                        )
                    await self._wait_for_budgeted_resume()
                    if getattr(self, "_execution_budget", None) is not None:
                        self._execution_budget = self._execution_budget.resume(
                            workflow.now()
                        )
                    else:
                        overall_start = workflow.now()

                # Acquire provider-profile slot if managed
                if request.agent_kind == "managed":
                    if (
                        getattr(self, "_execution_budget", None) is not None
                        and not self._provider_cooldown_retry_attempts
                    ):
                        self._execution_budget = self._execution_budget.suspend(
                            workflow.now()
                        )
                    elif getattr(self, "_execution_budget", None) is not None:
                        self._slot_wait_timeout_override_seconds = min(
                            self._slot_wait_timeout_override_seconds
                            or _SLOT_WAIT_TIMEOUT_SECONDS,
                            self._execution_budget.remaining_seconds(workflow.now()),
                        )
                    runtime_id = self._managed_runtime_id(request.agent_id)
                    manager_id = self._manager_workflow_id(runtime_id)

                    self.slot_assigned_event.clear()
                    selector_payload = request.profile_selector.model_dump(
                        by_alias=True,
                        exclude_none=True,
                    )
                    if (
                        not sticky_pinned_profile_on_cooldown_retry
                        and self._skip_default_profile_pin_once
                        and not request.execution_profile_ref
                        and not self._profile_selector_has_constraints(
                            request.profile_selector
                        )
                    ):
                        selector_payload["allowDefaultFallback"] = True
                    if workflow.patched(SYNC_PROFILES_BEFORE_SLOT_REQUEST_PATCH_ID):
                        manager_handle = await self._ensure_manager_started(
                            manager_id,
                            runtime_id,
                        )
                        profile_count = await self._sync_manager_profiles(
                            manager_id=manager_id,
                            manager_handle=manager_handle,
                            runtime_id=runtime_id,
                        )
                        if workflow.patched(
                            PIN_PROVIDER_PROFILE_BEFORE_SLOT_REQUEST_PATCH_ID
                        ) and (
                            sticky_pinned_profile_on_cooldown_retry
                            or not self._skip_default_profile_pin_once
                        ):
                            pinned_profile_id = self._default_execution_profile_ref(
                                request
                            )
                            if pinned_profile_id:
                                request.execution_profile_ref = pinned_profile_id
                                if (
                                    sticky_pinned_profile_on_cooldown_retry
                                    and requested_execution_profile_ref is None
                                ):
                                    requested_execution_profile_ref = pinned_profile_id
                        self._skip_default_profile_pin_once = False
                        manager_handle = await self._ensure_manager_and_signal(
                            manager_id,
                            runtime_id,
                            request_slot=True,
                            execution_profile_ref=request.execution_profile_ref,
                            profile_selector=selector_payload,
                            request_priority=self._request_priority(request),
                            request_queue_metadata=self._request_queue_metadata(request),
                        )
                    else:
                        manager_handle = await self._ensure_manager_and_signal(
                            manager_id,
                            runtime_id,
                            request_slot=True,
                            execution_profile_ref=request.execution_profile_ref,
                            profile_selector=selector_payload,
                            request_priority=self._request_priority(request),
                            request_queue_metadata=self._request_queue_metadata(request),
                        )
                        profile_count = await self._sync_manager_profiles(
                            manager_id=manager_id,
                            manager_handle=manager_handle,
                            runtime_id=runtime_id,
                        )
                    self._validate_synced_profile_selection(
                        profile_count=profile_count,
                        runtime_id=runtime_id,
                        request=request,
                    )

                    # Wait for a provider-profile slot.
                    # Initial capacity waiting is excluded; a cooldown after
                    # execution starts consumes the shared allowance.
                    # If the manager appears unavailable, bounded recovery
                    # ensures/re-requests it without terminating lease authority.
                    #
                    # NOTE: The slot_assigned signal may have arrived during
                    # _sync_manager_profiles (the activity gives the manager
                    # time to process request_slot).  Only notify the parent
                    # of awaiting_slot when we actually need to wait — otherwise
                    # the parent sees awaiting_slot→launching in the same
                    # workflow task and the "queued" state is never visible.
                    if not self.slot_assigned_event.is_set():
                        waiting_reason = (
                            self._awaiting_slot_reason_override
                            or self._build_provider_slot_waiting_reason(
                                runtime_id=runtime_id,
                                request=request,
                            )
                        )
                        wait_observation: dict[str, Any] | None = None
                        if (
                            self._awaiting_slot_reason_override is None
                            and workflow.patched(ACCURATE_SLOT_WAIT_REASON_PATCH_ID)
                        ):
                            wait_observation = (
                                await self._inspected_provider_slot_wait(
                                    manager_id=manager_id,
                                    runtime_id=runtime_id,
                                    request=request,
                                )
                            )
                            waiting_reason = str(wait_observation.get("reason") or waiting_reason)
                        self._awaiting_slot_reason_override = None
                        # The inspection activity creates a workflow-task boundary;
                        # the manager can assign the slot while it runs.
                        if (
                            not self.slot_assigned_event.is_set()
                            and not self.runtime_selection_updated_event.is_set()
                        ):
                            if wait_observation is not None:
                                await self._signal_provider_slot_wait(
                                    parent_info,
                                    runtime_id=runtime_id,
                                    requester_workflow_id=workflow.info().workflow_id,
                                    profile_ref=str(wait_observation.get("profile_ref") or ""),
                                    reason=waiting_reason,
                                    cooldown_until=wait_observation.get("cooldown_until"),
                                    queue_position=wait_observation.get("queue_position"),
                                    queue_ordered=wait_observation.get("queue_ordered")
                                    if isinstance(wait_observation.get("queue_ordered"), bool)
                                    else None,
                                    queue_fresh=wait_observation.get("queue_fresh")
                                    if isinstance(wait_observation.get("queue_fresh"), bool)
                                    else None,
                                    next_check=wait_observation.get("next_check"),
                                    revision=wait_observation.get("revision"),
                                )
                            else:
                                self.run_status = RunStatus.awaiting_slot
                                await self._signal_parent_child_state_changed(
                                    parent_info,
                                    "awaiting_slot",
                                    waiting_reason,
                                )

                    if workflow.patched("agent_run_slot_wait_retry_v1"):
                        slot_recovery_attempts = 0
                        refresh_waiting_reason = False
                        while (
                            not self.slot_assigned_event.is_set()
                            or self.runtime_selection_updated_event.is_set()
                        ):
                            context = getattr(self, "_execution_budget", None)
                            if (
                                context is not None
                                and context.remaining_seconds(workflow.now()) <= 0
                            ):
                                raise ExecutionBudgetExhausted(
                                    "execution allowance exhausted during provider cooldown"
                                )
                            try:
                                if (
                                    not self.slot_assigned_event.is_set()
                                    and refresh_waiting_reason
                                    and not self.runtime_selection_updated_event.is_set()
                                    and workflow.patched(
                                        ACCURATE_SLOT_WAIT_REASON_PATCH_ID
                                    )
                                ):
                                    wait_observation = await self._inspected_provider_slot_wait(
                                        manager_id=manager_id,
                                        runtime_id=runtime_id,
                                        request=request,
                                    )
                                    waiting_reason = str(
                                        wait_observation.get("reason") or waiting_reason
                                    )
                                    if (
                                        not self.slot_assigned_event.is_set()
                                        and not self.runtime_selection_updated_event.is_set()
                                    ):
                                        await self._signal_provider_slot_wait(
                                            parent_info,
                                            runtime_id=runtime_id,
                                            requester_workflow_id=workflow.info().workflow_id,
                                            profile_ref=str(wait_observation.get("profile_ref") or ""),
                                            reason=waiting_reason,
                                            cooldown_until=wait_observation.get("cooldown_until"),
                                            queue_position=wait_observation.get("queue_position"),
                                            queue_ordered=wait_observation.get("queue_ordered")
                                            if isinstance(wait_observation.get("queue_ordered"), bool)
                                            else None,
                                            queue_fresh=wait_observation.get("queue_fresh")
                                            if isinstance(wait_observation.get("queue_fresh"), bool)
                                            else None,
                                            next_check=wait_observation.get("next_check"),
                                            revision=wait_observation.get("revision"),
                                        )
                                        refresh_waiting_reason = False
                                if self.runtime_selection_updated_event.is_set():
                                    (
                                        manager_handle,
                                        manager_id,
                                        runtime_id,
                                    ) = await self._consume_runtime_selection_update_for_slot_wait(
                                        request=request,
                                        manager_id=manager_id,
                                        runtime_id=runtime_id,
                                    )
                                    requested_execution_profile_ref = (
                                        request.execution_profile_ref
                                    )
                                    refresh_waiting_reason = True
                                    continue
                                slot_wait_timeout_seconds = (
                                    self._slot_wait_timeout_override_seconds
                                    or _SLOT_WAIT_TIMEOUT_SECONDS
                                )
                                context = getattr(self, "_execution_budget", None)
                                if context is not None:
                                    slot_wait_timeout_seconds = min(
                                        slot_wait_timeout_seconds,
                                        context.remaining_seconds(workflow.now()),
                                    )
                                await workflow.wait_condition(
                                    lambda: self.slot_assigned_event.is_set()
                                    or self.runtime_selection_updated_event.is_set(),
                                    timeout=timedelta(
                                        seconds=slot_wait_timeout_seconds
                                    ),
                                )
                                if self.runtime_selection_updated_event.is_set():
                                    (
                                        manager_handle,
                                        manager_id,
                                        runtime_id,
                                    ) = await self._consume_runtime_selection_update_for_slot_wait(
                                        request=request,
                                        manager_id=manager_id,
                                        runtime_id=runtime_id,
                                    )
                                    requested_execution_profile_ref = (
                                        request.execution_profile_ref
                                    )
                                    refresh_waiting_reason = True
                                    continue
                            except TimeoutError:
                                context = getattr(self, "_execution_budget", None)
                                if (
                                    context is not None
                                    and context.remaining_seconds(workflow.now()) <= 0
                                ):
                                    raise
                                if (
                                    slot_recovery_attempts
                                    >= _SLOT_WAIT_MAX_RECOVERY_ATTEMPTS
                                ):
                                    raise ApplicationError(
                                        f"Auth profile slot not assigned after {_SLOT_WAIT_MAX_RECOVERY_ATTEMPTS} manager recovery attempts for runtime_id='{runtime_id}'",
                                        type="SlotAcquisitionTimeout",
                                        non_retryable=True,
                                    )
                                selector_payload = request.profile_selector.model_dump(
                                    by_alias=True,
                                    exclude_none=True,
                                )
                                preserve_durable_slot_request = workflow.patched(
                                    PRESERVE_DURABLE_SLOT_REQUEST_ON_AMBIGUOUS_INSPECTION_PATCH_ID
                                )
                                if workflow.patched(MANAGER_SLOT_WAIT_INSPECTION_PATCH_ID):
                                    try:
                                        manager_state = await self._manager_state_for_slot_wait(
                                            runtime_id=runtime_id,
                                            requester_workflow_id=workflow.info().workflow_id,
                                        )
                                    except CancelledError:
                                        raise
                                    except Exception as exc:
                                        self._get_logger().warning(
                                            "Auth profile manager %s state inspection failed while %s waits for a slot; preserving the durable slot request: %s",
                                            manager_id,
                                            workflow.info().workflow_id,
                                            exc,
                                        )
                                        if preserve_durable_slot_request:
                                            continue
                                        manager_state = {"running": False}
                                    if (
                                        preserve_durable_slot_request
                                        and manager_state.get("inspection_succeeded")
                                        is False
                                    ):
                                        self._get_logger().warning(
                                            "Auth profile manager %s inspection was inconclusive while %s waits for a slot; preserving the durable slot request without ensure or duplicate signal",
                                            manager_id,
                                            workflow.info().workflow_id,
                                        )
                                        continue
                                    if manager_state.get("running") is True:
                                        if manager_state.get("requester_pending") is True:
                                            self._get_logger().warning(
                                                "Auth profile manager %s is responsive while %s already waits in the pending queue; continuing without reset or duplicate request",
                                                manager_id,
                                                workflow.info().workflow_id,
                                            )
                                            manager_handle = workflow.get_external_workflow_handle(
                                                manager_id
                                            )
                                            await self._sync_manager_profiles(
                                                manager_id=manager_id,
                                                manager_handle=manager_handle,
                                                runtime_id=runtime_id,
                                            )
                                            continue
                                        self._get_logger().warning(
                                            "Auth profile manager %s is responsive while %s waits for a slot; re-requesting without reset",
                                            manager_id,
                                            workflow.info().workflow_id,
                                        )
                                        manager_handle = await self._ensure_manager_and_signal(
                                            manager_id,
                                            runtime_id,
                                            request_slot=True,
                                            execution_profile_ref=request.execution_profile_ref,
                                            profile_selector=selector_payload,
                                            request_priority=self._request_priority(request),
                                            request_queue_metadata=self._request_queue_metadata(request),
                                        )
                                        await self._sync_manager_profiles(
                                            manager_id=manager_id,
                                            manager_handle=manager_handle,
                                            runtime_id=runtime_id,
                                        )
                                        continue
                                self.slot_assigned_event.clear()
                                if workflow.patched(
                                    NON_DESTRUCTIVE_SLOT_WAIT_RECOVERY_PATCH_ID
                                ):
                                    manager_handle = (
                                        await self._recover_and_request_slot(
                                            manager_id,
                                            runtime_id,
                                            execution_profile_ref=request.execution_profile_ref,
                                            profile_selector=selector_payload,
                                            request_priority=self._request_priority(request),
                                            request_queue_metadata=self._request_queue_metadata(request),
                                        )
                                    )
                                else:
                                    # Replay compatibility for histories that
                                    # already scheduled the legacy activity.
                                    manager_handle = await self._reset_and_request_slot(
                                        manager_id,
                                        runtime_id,
                                        execution_profile_ref=request.execution_profile_ref,
                                        profile_selector=selector_payload,
                                        request_priority=self._request_priority(request),
                                        request_queue_metadata=self._request_queue_metadata(request),
                                    )
                                await self._sync_manager_profiles(
                                    manager_id=manager_id,
                                    manager_handle=manager_handle,
                                    runtime_id=runtime_id,
                                )
                                slot_recovery_attempts += 1
                    else:
                        while not self.slot_assigned_event.is_set():
                            await workflow.wait_condition(
                                lambda: self.slot_assigned_event.is_set(),
                            )

                    self._awaiting_slot_reason_override = None
                    self._slot_wait_timeout_override_seconds = None
                    self._close_provider_wait_on_grant(
                        runtime_id=runtime_id,
                        request=request,
                    )
                    grant_progress_enabled = self._workflow_patch_enabled(
                        AGENT_RUN_GRANTED_PROFILE_PROGRESS_PATCH_ID
                    )
                    if grant_progress_enabled:
                        await self._signal_parent_granted_profile(parent_info, runtime_id)
                    if self._paused:
                        await self._wait_for_budgeted_resume()

                    # Reset the execution clock so the timeout budget starts
                    # from launch readiness, excluding slot and pause waits.
                    if getattr(self, "_execution_budget", None) is not None:
                        self._execution_budget = self._execution_budget.resume(
                            workflow.now()
                        )
                        request.execution_budget = self._execution_budget
                    else:
                        overall_start = workflow.now()

                    self.run_status = RunStatus.launching
                    # MoonLadderStudios/MoonMind#1088: route through the
                    # single cutover gate so new histories emit the typed
                    # projection and old histories retain the legacy
                    # signal; a direct legacy signal here would bypass the
                    # single new-write path. Versioned by
                    # AGENT_RUN_SLOT_ACQUIRED_PROGRESS_PATCH_ID so
                    # in-flight histories that recorded the legacy command
                    # keep replaying it.
                    if not grant_progress_enabled:
                        if self._workflow_patch_enabled(
                            AGENT_RUN_SLOT_ACQUIRED_PROGRESS_PATCH_ID
                        ):
                            await self._signal_parent_child_state_changed(
                                parent_info,
                                "launching",
                                f"Slot acquired for {runtime_id}",
                            )
                        else:
                            # Replay compatibility for histories that already
                            # recorded the legacy signal at slot acquisition.
                            await self._signal_parent_legacy_child_state_changed(
                                parent_info,
                                "launching",
                                f"Slot acquired for {runtime_id}",
                            )
                    request.execution_profile_ref = self._assigned_profile_id
                    if workflow.patched(
                        AWAITING_SLOT_RUNTIME_PROFILE_EDIT_PATCH_ID
                    ):
                        if workflow.patched(AGENT_RUN_RESILIENCY_POLICY_PATCH_ID):
                            use_extended_claude_no_progress_window = True
                            if (
                                self._managed_runtime_id(request.agent_id)
                                == "claude_code"
                            ):
                                use_extended_claude_no_progress_window = (
                                    workflow.patched(
                                        AGENT_RUN_CLAUDE_NO_PROGRESS_POLICY_PATCH_ID
                                    )
                                )
                            resiliency_policy = (
                                self._refresh_selection_after_slot_assignment(
                                    request,
                                    use_extended_claude_no_progress_window=(
                                        use_extended_claude_no_progress_window
                                    ),
                                )
                            )
                    if workflow.patched(
                        RUNTIME_SELECTION_SESSION_REBIND_PATCH_ID
                    ):
                        self._synchronize_runtime_selection_authority(request)

                    if self._uses_selected_pool_shared_admission(request, runtime_id):
                        selected = await self._prepare_selected_pool_shared_request(
                            request=request, runtime_id=runtime_id, manager_handle=manager_handle,
                            original_profile_ref=requested_execution_profile_ref,
                        )
                        if selected.agent_kind == "external":
                            self._pool_native_request = request.model_copy(deep=True)
                            request = selected
                            self.agent_kind = "external"
                            self._external_agent_id = "omnigent"
                            self._omnigent_capacity_runtime_id = runtime_id
                            self._omnigent_capacity_profile_id = request.execution_profile_ref
                            self._omnigent_capacity_state = "granted"
                            # Reuse the existing shared capacity/host owner on
                            # the next loop, retaining this committed unit.
                            continue

                    # Slot release is owned by the ProviderProfileManager through
                    # verified consumer teardown (MoonLadderStudios/MoonMind#1089):
                    # the child no longer notifies the parent of its assignment.
                    request = await self._bind_deferred_workflow_scoped_session_after_slot(
                        request=request,
                        runtime_id=runtime_id,
                        parent_info=parent_info,
                    )
                    uses_codex_session_adapter = self._uses_codex_session_adapter(
                        request
                    )

                    # Wire ManagedAgentAdapter with real DI callables.
                    # The slot_requester / slot_releaser / cooldown_reporter
                    # are thin wrappers around ProviderProfileManager signals.
                    # The profile_fetcher dispatches to the provider_profile.list
                    # activity on the artifacts fleet.
                    wf_id = workflow.info().workflow_id
                    if parent_info and workflow.patched(MANAGED_TASK_WORKFLOW_BINDING_PATCH_ID):
                        task_workflow_id = parent_info.workflow_id
                    else:
                        task_workflow_id = wf_id

                    async def _profile_fetcher(**kw):
                        listing = await self._execute_routed_activity(
                            "provider_profile.list",
                            {"runtime_id": kw.get("runtime_id", runtime_id)},
                            cancellation_type=ActivityCancellationType.TRY_CANCEL,
                        )
                        if not isinstance(listing, dict):
                            return listing
                        return {
                            **listing,
                            "profiles": owned_profiles(
                                listing.get("profiles"), requester_owner_id(listing)
                            ),
                        }

                    async def _slot_requester(**kw):
                        payload = {
                            "requester_workflow_id": wf_id,
                            "runtime_id": kw.get("runtime_id", runtime_id),
                            "priority": self._request_priority(request),
                            "purpose": "execution_direct",
                            "metadata": {
                                "workflowId": wf_id,
                                "runId": workflow.info().run_id,
                                "ownerIsWorkflow": True,
                            },
                        }
                        payload.update(self._request_queue_metadata(request))
                        if workflow.patched(SLOT_HANDOFF_PATCH_ID):
                            lease_group_id = self._lease_group_id()
                            if lease_group_id:
                                payload["lease_group_id"] = lease_group_id
                        exact_profile_id = kw.get(
                            "execution_profile_ref", request.execution_profile_ref
                        )
                        if exact_profile_id:
                            payload["execution_profile_ref"] = exact_profile_id
                        if request.profile_selector:
                            payload["profile_selector"] = owner_selector(
                                request.profile_selector.model_dump(
                                    by_alias=True,
                                    exclude_none=True,
                                ),
                                self._profile_owner_id,
                            )
                        await manager_handle.signal("request_slot", payload)

                    async def _slot_releaser(**kw):
                        await manager_handle.signal(
                            "release_slot",
                            self._release_slot_payload(
                                profile_id=kw.get(
                                    "profile_id",
                                    request.execution_profile_ref,
                                ),
                                request=request,
                            ),
                        )

                    async def _cooldown_reporter(**kw):
                        await manager_handle.signal("report_cooldown", {
                            "profile_id": kw.get("profile_id", request.execution_profile_ref),
                            "cooldown_seconds": kw.get("cooldown_seconds", 300),
                        })

                    async def _run_launcher(**kw):
                        launch_payload = {
                            **kw.get("payload", {}),
                            "workflow_id": task_workflow_id,
                        }
                        if workflow.patched(
                            MANAGED_RUNTIME_PROFILE_TIER_POLICY_PATCH_ID
                        ):
                            launch_payload["profile_tier_policy_version"] = (
                                MANAGED_RUNTIME_PROFILE_TIER_POLICY_VERSION
                            )
                        return await self._execute_routed_activity(
                            "agent_runtime.launch",
                            launch_payload,
                            cancellation_type=ActivityCancellationType.TRY_CANCEL,
                        )

                    async def _launch_context_builder(**kw):
                        return await self._execute_routed_activity(
                            "agent_runtime.build_launch_context",
                            kw,
                            cancellation_type=ActivityCancellationType.TRY_CANCEL,
                        )

                    if uses_codex_session_adapter:
                        use_prepare_turn_instructions_activity = workflow.patched(
                            MANAGED_SESSION_PREPARE_TURN_INSTRUCTIONS_ACTIVITY_PATCH_ID
                        )
                        defer_turn_instructions_until_session_launch = workflow.patched(
                            MANAGED_SESSION_DEFER_TURN_INSTRUCTIONS_UNTIL_LAUNCH_PATCH_ID
                        )
                        use_publish_bridge_events_activity = workflow.patched(
                            MANAGED_SESSION_BRIDGE_EVENTS_ACTIVITY_PATCH_ID
                        )
                        replace_existing_on_resume_mismatch = workflow.patched(
                            MANAGED_SESSION_REPLACE_ON_LOCATOR_MISMATCH_PATCH_ID
                        )
                        if request.managed_session is None:
                            raise ApplicationError(
                                "managedSession is required for Codex session-backed runs",
                                type="MissingManagedSession",
                                non_retryable=True,
                            )
                        session_workflow_id = request.managed_session.workflow_id
                        session_handle = workflow.get_external_workflow_handle(
                            session_workflow_id
                        )

                        async def _load_session_snapshot(workflow_id: str) -> dict[str, Any]:
                            session_snapshot_request = request.managed_session.model_dump(
                                mode="json",
                                by_alias=True,
                            )
                            session_snapshot_request["workflowId"] = workflow_id
                            return await self._execute_routed_activity(
                                "agent_runtime.load_session_snapshot",
                                session_snapshot_request,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _attach_runtime_handles(payload: dict[str, Any]) -> None:
                            await session_handle.signal("attach_runtime_handles", payload)

                        async def _apply_session_control_action(payload: dict[str, Any]) -> None:
                            signal_payload = {
                                key: value
                                for key, value in payload.items()
                                if key in {"containerId", "threadId", "activeTurnId", "sessionEpoch"}
                            }
                            action = payload.get("action")
                            if action is not None:
                                signal_payload["lastControlAction"] = action
                            reason = payload.get("reason")
                            if reason is not None:
                                signal_payload["lastControlReason"] = reason
                            await session_handle.signal(
                                "attach_runtime_handles",
                                signal_payload,
                            )

                        async def _launch_session(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.launch_session",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _session_status(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.session_status",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _prepare_turn_instructions(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.prepare_turn_instructions",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _send_turn(request_payload: Any) -> Any:
                            # Evaluated at dispatch time so a turn that starts
                            # after the base window — because the run earned an
                            # extension for observed progress — gets the extended
                            # deadline rather than a negative budget.
                            _, _, turn_deadline = _budget_state()
                            return await self._send_turn_within_budget(
                                request_payload,
                                timeout_seconds=turn_deadline,
                                overall_start=overall_start,
                            )

                        async def _interrupt_turn(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.interrupt_turn",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _clear_session(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.clear_session",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _terminate_session(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.terminate_session",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _fetch_session_summary(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.fetch_session_summary",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _publish_session_artifacts(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.publish_session_artifacts",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _publish_bridge_events(request_payload: Any) -> Any:
                            return await self._execute_routed_activity(
                                "agent_runtime.publish_bridge_events",
                                request_payload,
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        async def _save_session_run_record(
                            update: ManagedSessionRunRecordUpdate,
                        ) -> None:
                            if not workflow.patched(
                                MANAGED_SESSION_TERMINAL_RUN_RECORD_ACTIVITY_PATCH_ID
                                if update.status in TERMINAL_AGENT_RUN_STATES
                                else MANAGED_SESSION_RUN_RECORD_ACTIVITY_PATCH_ID
                            ):
                                return
                            await self._execute_routed_activity(
                                "agent_runtime.save_session_run_record",
                                update.model_dump(mode="json", by_alias=True),
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,
                            )

                        adapter = CodexSessionAdapter(
                            profile_fetcher=_profile_fetcher,
                            slot_requester=_slot_requester,
                            slot_releaser=_slot_releaser,
                            cooldown_reporter=_cooldown_reporter,
                            workflow_id=wf_id,
                            runtime_id=runtime_id,
                            load_session_snapshot=_load_session_snapshot,
                            launch_session=_launch_session,
                            session_status=_session_status,
                            prepare_turn_instructions=(
                                _prepare_turn_instructions
                                if use_prepare_turn_instructions_activity
                                else None
                            ),
                            send_turn=_send_turn,
                            interrupt_turn=_interrupt_turn,
                            clear_remote_session=_clear_session,
                            terminate_remote_session=_terminate_session,
                            fetch_remote_summary=_fetch_session_summary,
                            publish_remote_artifacts=_publish_session_artifacts,
                            publish_bridge_events=(
                                _publish_bridge_events
                                if use_publish_bridge_events_activity
                                else None
                            ),
                            save_run_record=_save_session_run_record,
                            attach_runtime_handles=_attach_runtime_handles,
                            apply_session_control_action=_apply_session_control_action,
                            workspace_root=_MANAGED_RUNTIME_STORE_ROOT,
                            session_image_ref=_DEFAULT_SESSION_IMAGE_REF,
                            task_workflow_id=task_workflow_id,
                            launch_context_builder=_launch_context_builder,
                            defer_turn_instructions_until_session_launch=(
                                defer_turn_instructions_until_session_launch
                            ),
                            replace_existing_on_resume_mismatch=(
                                replace_existing_on_resume_mismatch
                            ),
                            selected_model_capacity_retry_enabled=workflow.patched(
                                AGENT_RUN_SELECTED_MODEL_CAPACITY_RETRY_PATCH_ID
                            ),
                        )
                    else:
                        adapter = ManagedAgentAdapter(
                            profile_fetcher=_profile_fetcher,
                            slot_requester=_slot_requester,
                            slot_releaser=_slot_releaser,
                            cooldown_reporter=_cooldown_reporter,
                            workflow_id=wf_id,
                            runtime_id=runtime_id,
                            run_launcher=_run_launcher,
                            launch_context_builder=_launch_context_builder,
                        )

                    # --- Managed agent: launch via adapter ---
                    try:
                        handle = await adapter.start(request)
                    except ProfileResolutionError as exc:
                        raise ApplicationError(
                            str(exc),
                            type="ProfileResolutionError",
                            non_retryable=True,
                        ) from exc
                    except RuntimeError as exc:
                        self._get_logger().warning(
                            "Managed agent start failed",
                            extra={
                                "agent_id": request.agent_id,
                                "workflow_id": workflow.info().workflow_id,
                                "error": str(exc),
                            },
                        )
                        self.run_status = RunStatus.failed
                        if (
                            isinstance(exc, CodexSessionRunFailedError)
                            and isinstance(exc.agent_run_result, AgentRunResult)
                        ):
                            self.final_result = exc.agent_run_result
                        else:
                            self.final_result = self._managed_start_failure_result(
                                request=request,
                                error=exc,
                            )
                        skip_poll_and_fetch = True
                        handle = None
                    if handle is not None:
                        self.run_id = handle.run_id
                        self.run_status = handle.status
                        poll_interval = handle.poll_hint_seconds or 10
                        if (
                            uses_codex_session_adapter
                            and handle.status in _TERMINAL_RUN_STATUSES
                        ):
                            self.final_result = await self._fetch_managed_result(
                                request=request,
                                adapter=adapter,
                                uses_codex_session_adapter=uses_codex_session_adapter,
                                use_managed_status_activity=use_managed_status_activity,
                            )
                            skip_poll_and_fetch = True

                elif request.agent_kind == "external":
                    # Validate adapter availability and resolve execution style.
                    adapter_meta = await self._execute_routed_activity(
                        "integration.resolve_adapter_metadata",
                        request.agent_id,
                        cancellation_type=ActivityCancellationType.TRY_CANCEL,
                    )
                    validated_id = adapter_meta["agent_id"]
                    execution_style = adapter_meta["execution_style"]
                    request = self._with_external_callback_ingress(
                        request,
                        integration_name=validated_id,
                        supports_callbacks=bool(
                            adapter_meta.get("supports_callbacks", False)
                        ),
                        callback_base_url=adapter_meta.get("callback_base_url"),
                    )
                    # Store the validated agent_id for activity routing.
                    self._external_agent_id = validated_id

                    if execution_style == "streaming_gateway":
                        plan_bound_session = (
                            validated_id == "omnigent"
                            and request.omnigent_execution_plan is not None
                        )
                        session_admitted = (
                            use_omnigent_session_supervisor or plan_bound_session
                        )
                        recorded_plan_realizer: str | None = None
                        # Only the plan-bound Omnigent lane resolves a frozen
                        # admission decision. Every other lane reaches the
                        # execution call below with no decision at all, so this
                        # must be bound before it is passed there.
                        admission: Any = None
                        admitted_feature_generation = (
                            OMNIGENT_SESSION_FEATURE_GENERATION
                        )
                        if (
                            validated_id == "omnigent"
                            and request.execution_profile_ref
                            and session_admitted
                            and (
                                use_omnigent_session_admission
                                or plan_bound_session
                            )
                        ):
                            admission = (
                                await self._evaluate_omnigent_session_admission(
                                    request,
                                    include_execution_plan_ref=(
                                        use_omnigent_execution_plan_admission
                                    ),
                                )
                            )
                            session_admitted = admission.admitted
                            admitted_feature_generation = (
                                admission.admitted_feature_generation
                            )
                            recorded_plan_realizer = (
                                admission.execution_realizer_ref
                            )
                            if (
                                plan_bound_session
                                and not recorded_plan_realizer
                            ):
                                raise ValueError(
                                    "plan-bound admission omitted execution realizer authority"
                                )
                            if recorded_plan_realizer == "codex-profile-bound@1":
                                # Codex remains on its recorded coordinator;
                                # the generic session supervisor must never
                                # become an implicit replacement realizer.
                                session_admitted = False
                            elif (
                                plan_bound_session
                                and recorded_plan_realizer
                                != "generic-omnigent-host@1"
                            ):
                                raise ValueError(
                                    "plan realizer does not own the Omnigent "
                                    "session-supervisor path"
                                )
                        if (
                            validated_id == "omnigent"
                            and request.execution_profile_ref
                            and session_admitted
                        ):
                            owner_workflow_id, step_execution_id = (
                                self._omnigent_owner_identities(request)
                            )
                            resolved_input = await self._execute_routed_activity(
                                "omnigent.resolve_intent",
                                self._omnigent_resolve_intent_payload(
                                    request,
                                    workflow_id=owner_workflow_id,
                                    step_execution_id=step_execution_id,
                                    agent_run_id=workflow.info().workflow_id,
                                    admitted_feature_generation=(
                                        admitted_feature_generation
                                    ),
                                    compact_plan_authority=(
                                        use_compact_omnigent_resolve_intent
                                        and plan_bound_session
                                    ),
                                    compact_workspace_checkpoint_authority=(
                                        use_compact_omnigent_workspace_checkpoint
                                    ),
                                ),
                                cancellation_type=(
                                    ActivityCancellationType.TRY_CANCEL
                                ),
                            )
                            session_input = (
                                resolved_input
                                if isinstance(
                                    resolved_input,
                                    OmnigentSessionWorkflowInput,
                                )
                                else OmnigentSessionWorkflowInput.model_validate(
                                    resolved_input
                                )
                            )
                            self._omnigent_session_workflow_id = (
                                omnigent_session_workflow_id(
                                    session_input.session_id
                                )
                            )
                            session_handle = await workflow.start_child_workflow(
                                "MoonMind.OmnigentSession",
                                session_input,
                                id=self._omnigent_session_workflow_id,
                                task_queue=self._workflow_child_task_queue(),
                                parent_close_policy=(
                                    workflow.ParentClosePolicy.ABANDON
                                ),
                                cancellation_type=(
                                    ChildWorkflowCancellationType.ABANDON
                                ),
                                static_summary=(
                                    "Durable Omnigent session supervisor"
                                ),
                            )
                            try:
                                session_result = await asyncio.shield(
                                    session_handle
                                )
                            except (CancelledError, asyncio.CancelledError):
                                # Cancellation is durable session intent, not
                                # authority to tear down the child. Keep the
                                # same session workflow alive, signal its typed
                                # cancellation contract, and wait for its
                                # ordered harvest/cleanup/release result.
                                async def _cancel_and_wait_for_session() -> Any:
                                    await session_handle.signal(
                                        "cancel_or_interrupt_requested",
                                        OmnigentSessionSignal(
                                            requestId=(
                                                f"{session_input.session_id}:"
                                                "agent-run-cancel"
                                            ),
                                            reasonCode="agent_run_cancelled",
                                        ),
                                    )
                                    return await session_handle

                                cancellation_task = asyncio.create_task(
                                    _cancel_and_wait_for_session()
                                )
                                try:
                                    session_result = await asyncio.shield(
                                        cancellation_task
                                    )
                                except (CancelledError, asyncio.CancelledError):
                                    session_result = await cancellation_task
                            self.final_result = (
                                session_result
                                if isinstance(session_result, AgentRunResult)
                                else AgentRunResult.model_validate(session_result)
                            )
                            if getattr(self, "_execution_budget", None) is not None:
                                carried_budget = self.final_result.metadata.get(
                                    "executionBudget"
                                )
                                if isinstance(carried_budget, Mapping):
                                    self._execution_budget = (
                                        ExecutionBudgetContext.model_validate(
                                            carried_budget
                                        )
                                    )
                            self.run_status = (
                                RunStatus.completed
                                if self.final_result.failure_class is None
                                else RunStatus.failed
                            )
                        else:
                            # Historical sessions retain their recorded lane.
                            # New plan-bound Codex work also uses the one-
                            # activity dispatcher because that boundary invokes
                            # the exact recorded realizer from the persisted
                            # plan instead of the generic supervisor.
                            # ScheduleToClose is the only deadline this lane
                            # has. The workflow is blocked awaiting the activity
                            # for its whole duration, so it cannot observe
                            # provider progress or re-evaluate the budget, and
                            # the activity's heartbeat is emitted independently
                            # of semantic progress. Sizing this to the
                            # progress-aware ceiling would therefore let a run
                            # that never makes progress hold its provider slot
                            # for the full ceiling with no boundary able to stop
                            # it — four times its base window for the managed
                            # default. Only a lane that can actually observe
                            # progress may spend the extension, so this one stops
                            # at the base window the workflow enforces.
                            stc_seconds = min(
                                max(int(timeout_seconds), 60),
                                86400,
                            )
                            act_name = f"integration.{validated_id}.execute"
                            if (
                                recorded_plan_realizer
                                != "codex-profile-bound@1"
                                and validated_id == "omnigent"
                                and request.execution_profile_ref
                                and workflow.patched(
                                    OMNIGENT_PROFILE_BOUND_EXECUTION_PATCH_ID
                                )
                            ):
                                act_name = (
                                    "integration.omnigent.profile_bound_execute"
                                )
                            admit_capacity_before_activity = (
                                self._omnigent_admits_capacity_before_activity(
                                    recorded_plan_realizer=recorded_plan_realizer,
                                    admission=admission,
                                )
                            )
                            use_remaining_budget_retry = (
                                self._omnigent_uses_remaining_budget_retry(
                                    act_name=act_name,
                                    admission=admission,
                                    admit_capacity_before_activity=(
                                        admit_capacity_before_activity
                                    ),
                                )
                            )
                            if use_remaining_budget_retry:
                                # MoonLadderStudios/MoonMind#4226: Temporal
                                # retries each receive a fresh StartToClose,
                                # so the lane runs single-shot attempts and
                                # sizes attempt 2 from the parent's remaining
                                # ScheduleToClose budget instead of a fresh
                                # full window.
                                (
                                    result_payload,
                                    admitted_at,
                                ) = await self._execute_profile_bound_with_remaining_budget(
                                    act_name=act_name,
                                    request=request,
                                    admission=admission,
                                    parent_info=parent_info,
                                    stc_seconds=stc_seconds,
                                    admit_capacity_before_activity=(
                                        admit_capacity_before_activity
                                    ),
                                    execution_plan_admission=(
                                        use_omnigent_execution_plan_admission
                                    ),
                                )
                            else:
                                (
                                    result_payload,
                                    admitted_at,
                                ) = await self._execute_omnigent_with_admitted_capacity(
                                    act_name=act_name,
                                    request=request,
                                    admission=admission,
                                    parent_info=parent_info,
                                    stc_seconds=stc_seconds,
                                    admit_capacity_before_activity=(
                                        admit_capacity_before_activity
                                    ),
                                    execution_plan_admission=(
                                        use_omnigent_execution_plan_admission
                                    ),
                                )
                            if admitted_at is not None:
                                # The capacity wait is durable queueing, not
                                # execution. Reset the clock at the admission the
                                # Activity actually ran under, the way the managed
                                # slot path does, or a run that queued for hours
                                # starts with a budget already spent and a
                                # successful result is later overwritten with a
                                # timeout.
                                overall_start = admitted_at
                            self.final_result = (
                                AgentRunResult(**result_payload)
                                if isinstance(result_payload, dict)
                                else result_payload
                            )
                            self.run_status = RunStatus.completed
                        adapter = None
                        skip_poll_and_fetch = True
                    else:
                        # Start via Temporal activity on the integrations fleet
                        # (determinism-safe: no adapter construction in-workflow).
                        act_name = f"integration.{validated_id}.start"
                        handle_dict = await self._execute_routed_activity(
                            act_name,
                            request,
                            cancellation_type=ActivityCancellationType.TRY_CANCEL,
                        )

                        if isinstance(handle_dict, dict) and "external_id" in handle_dict:
                            try:
                                status, normalized_for_metadata = self._coerce_external_start_status(
                                    handle_dict
                                )
                            except ValueError as exc:
                                self._get_logger().warning(str(exc))
                                raise ApplicationError(
                                    str(exc),
                                    type="UnsupportedStatus",
                                    non_retryable=True,
                                ) from exc
                            # Executing-worker code revision rides the activity
                            # result (determinism-safe: pure data flow from the
                            # activity payload, MoonLadderStudios/MoonMind#4224).
                            worker_code_revision = handle_dict.get(
                                "workerCodeRevision",
                                handle_dict.get("worker_code_revision", "unknown"),
                            )
                            handle = AgentRunHandle(
                                runId=handle_dict["external_id"],
                                agentKind="external",
                                agentId=validated_id,
                                status=status,
                                startedAt=workflow.now(),
                                metadata={
                                    "providerStatus": handle_dict.get("provider_status", handle_dict.get("status", "unknown")),
                                    "normalizedStatus": normalized_for_metadata,
                                    "externalUrl": handle_dict.get("url"),
                                    "callbackSupported": handle_dict.get("callback_supported", False),
                                    "workerCodeRevision": worker_code_revision,
                                },
                                workerCodeRevision=worker_code_revision,
                            )
                        else:
                            handle = AgentRunHandle(**handle_dict) if isinstance(handle_dict, dict) else handle_dict

                        self.run_id = handle.run_id
                        self.run_status = handle.status
                        poll_interval = handle.poll_hint_seconds or 10
                        adapter = None  # External ops route through activities, not adapter
                else:
                    raise ValueError(f"Unknown agent kind: {request.agent_kind}")

                # Wait for completion checking periodically
                if not skip_poll_and_fetch:
                    last_progress_signature: tuple[Any, ...] | None = None
                    stagnant_poll_count = 0
                    # A budget verdict reached without polling status once more
                    # is a verdict about stale evidence. The bounded wait below
                    # can consume the entire known remaining budget, and the
                    # supervisor progress that landed during that wait would then
                    # never be read. Reconcile once against fresh status before
                    # the verdict is accepted; a reconciliation that observes
                    # progress rearms for the next boundary.
                    budget_reconciled = False
                    while True:
                        remaining_timeout = _budget_remaining_seconds()
                        if remaining_timeout <= 0:
                            break
                        progress_reconciliation = None

                        try:
                            # Add bounded wait
                            completed = await workflow.wait_condition(
                                lambda: self.completion_event.is_set(),
                                timeout=timedelta(seconds=min(poll_interval, remaining_timeout))
                            )
                        except (asyncio.TimeoutError, TimeoutError):
                            completed = False

                        if completed or self.completion_event.is_set():
                            break  # Callback received

                        if request.agent_kind == "external":
                            # Poll via Temporal activity (determinism-safe).
                            act_name = f"integration.{self._external_agent_id}.status"
                            status_dict = await self._execute_routed_activity(
                                act_name,
                                ExternalAgentRunInput(runId=str(self.run_id or "")),
                                cancellation_type=ActivityCancellationType.TRY_CANCEL,

                            )
                            status_obj = self._coerce_external_status_payload(
                                status_payload=status_dict,
                                fallback_agent_id=request.agent_id,
                            )
                        else:
                            remaining_status_budget = _budget_remaining_seconds()
                            if (
                                use_managed_status_activity
                                and not uses_codex_session_adapter
                                and workflow.patched(
                                    MANAGED_STATUS_ROLLOUT_TOLERANCE_PATCH_ID
                                )
                                and remaining_status_budget <= 0
                            ):
                                if not progress_aware_budget or budget_reconciled:
                                    break
                                # Final bounded reconciliation: the budget looks
                                # spent, but the last wait may have hidden a
                                # supervisor progress advance that extends it.
                                budget_reconciled = True
                                remaining_status_budget = None
                                context = getattr(self, "_execution_budget", None)
                                if context is not None and workflow.patched(
                                    FINAL_PROGRESS_RECONCILIATION_PATCH_ID
                                ):
                                    # Keep the provisional read deadline so a
                                    # failed verdict shares it with saving. The
                                    # command and clock survive worker replay.
                                    progress_reconciliation = context.begin_finishing(
                                        workflow.now()
                                    )
                            status_obj = await self._poll_managed_status(
                                request=request,
                                adapter=adapter,
                                uses_codex_session_adapter=uses_codex_session_adapter,
                                use_managed_status_activity=use_managed_status_activity,
                                remaining_budget_seconds=remaining_status_budget,
                                **(
                                    {"reconcile_progress": True}
                                    if progress_reconciliation is not None
                                    else {}
                                ),
                            )

                        self.run_status = status_obj.status
                        # One progress observation feeds both the no-progress
                        # watchdog and the execution budget, so the two can never
                        # disagree about whether this run is making progress.
                        progress_signature = self._status_progress_signature(status_obj)
                        progress_observed = (
                            progress_signature != last_progress_signature
                        )
                        last_progress_signature = progress_signature
                        if progress_observed:
                            last_progress_at = workflow.now()
                            # Fresh progress rearms the final reconciliation for
                            # the next budget boundary this run reaches.
                            budget_reconciled = False
                        if (
                            progress_reconciliation is not None
                            and _budget_remaining_seconds() <= 0
                        ):
                            # Stale progress or the original ceiling ends task
                            # work. Never restart the observation/save allowance.
                            self._execution_budget = (
                                self._execution_budget.begin_finishing(
                                    workflow.now(),
                                    deadline=progress_reconciliation.finishing_deadline,
                                )
                            )
                        if workflow.patched(AGENT_RUN_RESILIENCY_POLICY_PATCH_ID):
                            if progress_observed:
                                stagnant_poll_count = 0
                            else:
                                stagnant_poll_count += 1
                            max_stagnant_polls = self._max_no_progress_polls(
                                policy=resiliency_policy,
                                poll_interval=poll_interval,
                            )
                            if stagnant_poll_count >= max_stagnant_polls:
                                if (
                                    request.agent_kind == "managed"
                                    and workflow.patched(
                                        AGENT_RUN_MANAGED_NO_PROGRESS_RECONCILIATION_PATCH_ID
                                    )
                                ):
                                    reconciled_result = (
                                        await self._reconcile_managed_no_progress(
                                            request=request,
                                            adapter=adapter,
                                            uses_codex_session_adapter=uses_codex_session_adapter,
                                            use_managed_status_activity=(
                                                use_managed_status_activity
                                            ),
                                            resiliency_policy=resiliency_policy,
                                            poll_interval=poll_interval,
                                            initial_status=status_obj,
                                            overall_start=overall_start,
                                            timeout_seconds=timeout_seconds,
                                        )
                                    )
                                    if reconciled_result is not None:
                                        self.final_result = reconciled_result
                                        break

                                self.run_status = "intervention_requested"
                                self.final_result = self._intervention_result(
                                    summary=(
                                        "Agent run made no observable progress "
                                        f"for {resiliency_policy.get('noProgressTimeoutSeconds', _DEFAULT_NO_PROGRESS_TIMEOUT_SECONDS)}s; "
                                        "human intervention is required before retrying."
                                    ),
                                    request=request,
                                    metadata={
                                        "reason": "stuck_no_progress",
                                        "resiliencyPolicy": dict(resiliency_policy),
                                        "lastStatus": status_obj.model_dump(
                                            mode="json",
                                            by_alias=True,
                                        ),
                                    },
                                )
                                await self._signal_parent_child_state_changed(
                                    parent_info,
                                    "intervention_requested",
                                    (
                                        "Agent run made no observable progress "
                                        "and needs human review."
                                    ),
                                )
                                break

                        if (
                            workflow.patched(AGENT_RUN_RESILIENCY_POLICY_PATCH_ID)
                            and status_obj.status == RunStatus.awaiting_feedback
                        ):
                            self.run_status = "intervention_requested"
                            self.final_result = self._intervention_result(
                                summary=(
                                    "Agent requested human feedback; "
                                    "operator intervention is required."
                                ),
                                request=request,
                                metadata={
                                    "reason": "agent_requested_feedback",
                                    "resiliencyPolicy": dict(resiliency_policy),
                                    "lastStatus": status_obj.model_dump(
                                        mode="json",
                                        by_alias=True,
                                    ),
                                },
                            )
                            await self._signal_parent_child_state_changed(
                                parent_info,
                                "intervention_requested",
                                "Agent requested human feedback.",
                            )
                            break

                        if status_obj.status in _TERMINAL_RUN_STATUSES:
                            break

                elapsed, terminal_verdict, terminal_deadline = _budget_state()
                if terminal_verdict != "continue" and not self.completion_event.is_set():
                    self.run_status = RunStatus.timed_out
                    if manager_handle and request.execution_profile_ref:
                        await manager_handle.signal(
                            "release_slot",
                            self._release_slot_payload(
                                profile_id=request.execution_profile_ref,
                                request=request,
                            ),
                        )
                    return await self._publish_terminal_result_with_compacted_replay_cleanup(
                        request=request,
                        result=self._timed_out_result(
                            request=request,
                            timeout_seconds=terminal_deadline,
                            elapsed_seconds=elapsed,
                            detail=_budget_expiry_detail(terminal_verdict),
                            budget=(
                                execution_budget if progress_aware_budget else None
                            ),
                            verdict=terminal_verdict,
                        ),
                    )

                if self.final_result is None:
                    if request.agent_kind == "external":
                        # Fetch result via Temporal activity.
                        act_name = f"integration.{self._external_agent_id}.fetch_result"
                        result_dict = await self._execute_routed_activity(
                            act_name,
                            ExternalAgentRunInput(runId=str(self.run_id or "")),
                            cancellation_type=ActivityCancellationType.TRY_CANCEL,

                        )
                        self.final_result = AgentRunResult(**result_dict) if isinstance(result_dict, dict) else result_dict
                    else:
                        self.final_result = await self._fetch_managed_result(
                            request=request,
                            adapter=adapter,
                            uses_codex_session_adapter=uses_codex_session_adapter,
                            use_managed_status_activity=use_managed_status_activity,
                        )

                if self.final_result is not None:
                    if workflow.patched(
                        MANAGED_PROCESS_LOSS_RECOVERY_PATCH_ID
                    ):
                        self.final_result = (
                            self._with_managed_process_loss_recovery_history(
                                self.final_result
                            )
                        )
                        recovery_request = (
                            self._managed_process_loss_recovery_request(
                                request=request,
                                result=self.final_result,
                            )
                        )
                        if recovery_request is not None:
                            active_profile_id = str(
                                request.execution_profile_ref
                                or self._assigned_profile_id
                                or ""
                            ).strip()
                            if manager_handle and active_profile_id:
                                await manager_handle.signal(
                                    "release_slot",
                                    self._release_slot_payload(
                                        profile_id=active_profile_id,
                                        request=request,
                                    ),
                                )
                            request = recovery_request
                            self.completion_event.clear()
                            self.final_result = None
                            self._assigned_profile_id = None
                            self._assigned_slot_fencing_generation = None
                            self.run_status = RunStatus.launching
                            continue
                    self.final_result = await self._evaluate_terminal_contract(
                        request=request,
                        result=self.final_result,
                    )
                    if workflow.patched(
                        TERMINAL_CONTRACT_FRESH_PROCESS_CONTINUATION_PATCH_ID
                    ):
                        self.final_result = (
                            self._with_fresh_process_terminal_contract_history(
                                self.final_result
                            )
                        )
                        continuation_request = (
                            self._fresh_process_terminal_contract_request(
                                request=request,
                                result=self.final_result,
                            )
                        )
                        if continuation_request is not None:
                            active_profile_id = str(
                                request.execution_profile_ref
                                or self._assigned_profile_id
                                or ""
                            ).strip()
                            if manager_handle and active_profile_id:
                                await manager_handle.signal(
                                    "release_slot",
                                    self._release_slot_payload(
                                        profile_id=active_profile_id,
                                        request=request,
                                    ),
                                )
                            request = continuation_request
                            self.completion_event.clear()
                            self.final_result = None
                            self._assigned_profile_id = None
                            self._assigned_slot_fencing_generation = None
                            self.run_status = RunStatus.launching
                            continue
                    if workflow.patched(
                        TERMINAL_CONTRACT_CHECKPOINT_ON_FAILURE_PATCH_ID
                    ):
                        self.final_result = (
                            await self._publish_terminal_contract_failure_checkpoint(
                                request=request,
                                result=self.final_result,
                            )
                        )

                # Prefer the canonical structured provider failure event for the
                # cooldown decision when present; fall back to text-marker codes.
                prefer_structured_failure = workflow.patched(
                    AGENT_RUN_STRUCTURED_PROVIDER_FAILURE_PATCH_ID
                )
                provider_failure_event = (
                    provider_failure_event_from_metadata(
                        self.final_result.provider_failure
                        or self.final_result.metadata.get("providerFailure")
                    )
                    if self.final_result is not None
                    else None
                )
                if workflow.patched("agent-run-provider-disposition-precedence-v1"):
                    requires_provider_cooldown = (
                        self._result_requires_provider_cooldown(self.final_result)
                    )
                elif prefer_structured_failure and provider_failure_event is not None:
                    requires_provider_cooldown = (
                        provider_failure_event_requires_cooldown(
                            # Retained histories predate disposition authority.
                            replace(provider_failure_event, retry_disposition=None)
                        )
                    )
                elif self.final_result is not None:
                    requires_provider_cooldown = provider_error_requires_cooldown(
                        provider_error_code=self.final_result.provider_error_code,
                        retry_recommendation=self.final_result.retry_recommendation,
                    )
                else:
                    requires_provider_cooldown = False

                cooldown_profile_id = self._omnigent_capacity_profile_id
                if (
                    requires_provider_cooldown
                    and self._pool_native_request is not None
                    and self._omnigent_capacity_state == "released"
                ):
                    step_retry = self._shared_pool_step_retry_result(
                        request, self.final_result
                    )
                    if step_retry is not None:
                        self.final_result = step_retry
                        # Release clears the lease ownership marker. The
                        # admitted request still identifies the failed account.
                        cooldown_profile_id = request.execution_profile_ref
                    else:
                        # Retained parents keep their recorded provider retry
                        # decision and original selector/account/budget.
                        request = self._pool_cooldown_retry_request(
                            self._pool_native_request
                        )
                        self._pool_native_request = None
                        self.agent_kind = "managed"
                        self.run_id = None
                        self._external_agent_id = None
                        manager_handle = workflow.get_external_workflow_handle(
                            self._manager_workflow_id(self._managed_runtime_id(request.agent_id))
                        )

                provider_retry_budget_enabled = workflow.patched(
                    AGENT_RUN_PROVIDER_COOLDOWN_RETRY_BUDGET_PATCH_ID
                )
                if (
                    provider_retry_budget_enabled
                    and request.agent_kind == "managed"
                    and manager_handle
                    and requires_provider_cooldown
                    and self.final_result is not None
                    and self._provider_cooldown_retry_attempts
                    >= _MAX_PROVIDER_COOLDOWN_RETRY_ATTEMPTS
                ):
                    self.final_result = (
                        self._provider_cooldown_retry_exhausted_result(
                            self.final_result
                        )
                    )
                    requires_provider_cooldown = False

                if (
                    requires_provider_cooldown
                    and request.agent_kind != "managed"
                    and not self._omnigent_cooldown_reported
                    and cooldown_profile_id
                    and workflow.patched(
                        OMNIGENT_PROVIDER_COOLDOWN_REPORT_PATCH_ID
                    )
                ):
                    # Plan-bound generic Omnigent capacity is workflow-owned, so
                    # this workflow is the only reporter the manager will hear.
                    omnigent_cooldown_seconds = self._cooldown_seconds_for_profile(
                        cooldown_profile_id
                    )
                    if (
                        prefer_structured_failure
                        and provider_failure_event is not None
                    ):
                        omnigent_cooldown_seconds = resolve_provider_cooldown_seconds(
                            provider_failure_event,
                            now=workflow.now(),
                            default_seconds=omnigent_cooldown_seconds,
                        )
                    await self._report_omnigent_provider_cooldown(
                        cooldown_seconds=omnigent_cooldown_seconds,
                        profile_id=cooldown_profile_id,
                    )

                if (
                    request.agent_kind == "managed"
                    and manager_handle
                    and requires_provider_cooldown
                ):
                    if provider_retry_budget_enabled:
                        self._provider_cooldown_retry_attempts += 1
                    if workflow.patched("gemini-429-cooldown-retry-signal"):
                        runtime_id = self._managed_runtime_id(request.agent_id)
                        profile_id = str(request.execution_profile_ref or self._assigned_profile_id or "").strip() or None
                        cooldown_seconds = self._cooldown_seconds_for_profile(profile_id)
                        if (
                            prefer_structured_failure
                            and provider_failure_event is not None
                        ):
                            # Prefer retry_after_seconds / reset_at from the
                            # structured event over the profile default.
                            cooldown_seconds = resolve_provider_cooldown_seconds(
                                provider_failure_event,
                                now=workflow.now(),
                                default_seconds=cooldown_seconds,
                            )
                        if (
                            workflow.patched(
                                AGENT_RUN_PROVIDER_COOLDOWN_EXPONENTIAL_BACKOFF_PATCH_ID
                            )
                            and not self._provider_failure_supplies_retry_timing(
                                provider_failure_event
                            )
                        ):
                            cooldown_seconds = self._next_provider_cooldown_seconds(
                                runtime_id=runtime_id,
                                profile_id=profile_id,
                                base_seconds=cooldown_seconds,
                            )
                        waiting_reason = self._build_managed_rate_limit_waiting_reason(
                            runtime_id=runtime_id,
                            profile_id=profile_id,
                            cooldown_seconds=cooldown_seconds,
                        )
                        parent_info = workflow.info().parent
                        await self._signal_parent_child_state_changed(
                            parent_info,
                            "awaiting_slot",
                            waiting_reason,
                        )
                        await manager_handle.signal(
                            "report_cooldown",
                            {
                                "profile_id": profile_id or request.execution_profile_ref,
                                "cooldown_seconds": cooldown_seconds,
                                **(
                                    {
                                        "failure_class": provider_failure_event.provider_error_class
                                    }
                                    if provider_failure_event is not None
                                    and workflow.patched(
                                        "agent-run-provider-disposition-precedence-v1"
                                    )
                                    else {}
                                ),
                            },
                        )
                        await manager_handle.signal(
                            "release_slot",
                            self._release_slot_payload(
                                profile_id=profile_id or request.execution_profile_ref,
                                request=request,
                            ),
                        )
                        self._awaiting_slot_reason_override = waiting_reason
                        self._slot_wait_timeout_override_seconds = max(
                            cooldown_seconds + 60,
                            _SLOT_WAIT_TIMEOUT_SECONDS,
                        )
                        self.completion_event.clear()
                        self.final_result = None
                        self._assigned_profile_id = None
                        self._assigned_slot_fencing_generation = None
                        retry_execution_profile_ref = requested_execution_profile_ref
                        if (
                            sticky_pinned_profile_on_cooldown_retry
                            and retry_execution_profile_ref is None
                        ):
                            retry_execution_profile_ref = profile_id
                        if (
                            sticky_pinned_profile_on_cooldown_retry
                            and retry_execution_profile_ref is not None
                        ):
                            requested_execution_profile_ref = retry_execution_profile_ref
                        request.execution_profile_ref = retry_execution_profile_ref
                        self._skip_default_profile_pin_once = (
                            not sticky_pinned_profile_on_cooldown_retry
                            and requested_execution_profile_ref is None
                        )
                        self.run_status = RunStatus.awaiting_slot
                        continue  # Retries loop
                    else:
                        await manager_handle.signal(
                            "report_cooldown",
                            {
                                "profile_id": request.execution_profile_ref,
                                "cooldown_seconds": 300,
                            },
                        )
                        await manager_handle.signal(
                            "release_slot",
                            self._release_slot_payload(
                                profile_id=request.execution_profile_ref,
                                request=request,
                            ),
                        )
                        active_profile_id = (
                            str(
                                request.execution_profile_ref
                                or self._assigned_profile_id
                                or ""
                            ).strip()
                            or None
                        )
                        self.completion_event.clear()
                        self.final_result = None
                        self._assigned_profile_id = None
                        self._assigned_slot_fencing_generation = None
                        retry_execution_profile_ref = requested_execution_profile_ref
                        if (
                            sticky_pinned_profile_on_cooldown_retry
                            and retry_execution_profile_ref is None
                        ):
                            retry_execution_profile_ref = active_profile_id
                        if (
                            sticky_pinned_profile_on_cooldown_retry
                            and retry_execution_profile_ref is not None
                        ):
                            requested_execution_profile_ref = retry_execution_profile_ref
                        request.execution_profile_ref = retry_execution_profile_ref
                        self._skip_default_profile_pin_once = (
                            not sticky_pinned_profile_on_cooldown_retry
                            and requested_execution_profile_ref is None
                        )
                        continue  # Retries loop

                # No provider cooldown retry remains, or this is an external agent.
                if manager_handle and request.execution_profile_ref:
                    await manager_handle.signal(
                        "release_slot",
                        self._release_slot_payload(
                            profile_id=request.execution_profile_ref,
                            request=request,
                            reserve_for_followup=True,
                        ),
                    )

                self.final_result = self._enrich_result_metadata(
                    request=request,
                    result=self.final_result,
                    include_parent_execution=workflow.patched(
                        PARENT_EXECUTION_ARTIFACT_HANDOFF_PATCH_ID
                    ),
                )
                if (
                    workflow.patched(AGENT_RUN_RESILIENCY_POLICY_PATCH_ID)
                    and self.final_result is not None
                ):
                    result_metadata = dict(self.final_result.metadata or {})
                    result_metadata.setdefault(
                        "resiliencyPolicy",
                        dict(resiliency_policy),
                    )
                    self.final_result = self.final_result.model_copy(
                        update={"metadata": result_metadata}
                    )

                return await self._publish_terminal_result_with_compacted_replay_cleanup(
                    request=request,
                    result=self.final_result,
                    manager_handle=manager_handle,
                )

        except asyncio.TimeoutError:
            self.run_status = RunStatus.timed_out
            if self._pool_native_request is not None:
                await self._release_omnigent_provider_capacity(request=request)
            if request.agent_kind == "managed" and hasattr(request, "execution_profile_ref") and request.execution_profile_ref:
                try:
                    runtime_mapping = {"claude": "claude_code", "codex": "codex_cli"}
                    runtime_id = runtime_mapping.get(request.agent_id, request.agent_id)
                    manager_id = self._manager_workflow_id(runtime_id)
                    manager_handle = workflow.get_external_workflow_handle(manager_id)
                    await manager_handle.signal(
                        "release_slot",
                        self._release_slot_payload(
                            profile_id=request.execution_profile_ref,
                            request=request,
                        ),
                    )
                except Exception:
                    self._get_logger().warning("Failed to release slot on timeout, which may lead to a leak.", exc_info=True)
            return await self._publish_terminal_result(
                request=request,
                result=self._timed_out_result(
                    request=request,
                    timeout_seconds=timeout_seconds,
                    elapsed_seconds=(
                        workflow.now() - overall_start
                    ).total_seconds(),
                    detail="timed out without completing the turn",
                ),
            )

        except (CancelledError, asyncio.CancelledError):
            await self._clean_up_after_cancellation(request)
            raise

        except Exception as exc:
            if is_cancelled_exception(exc) and workflow.patched(
                AGENT_RUN_WRAPPED_CANCELLATION_CLEANUP_PATCH_ID
            ):
                await self._clean_up_after_cancellation(request)
                raise
            if self._pool_native_request is not None:
                await self._release_omnigent_provider_capacity(request=request)
            if request.agent_kind == "managed" and getattr(request, "execution_profile_ref", None):
                runtime_mapping = {"claude": "claude_code", "codex": "codex_cli"}
                runtime_id = runtime_mapping.get(request.agent_id, request.agent_id)
                manager_id = self._manager_workflow_id(runtime_id)
                try:
                    manager_handle = workflow.get_external_workflow_handle(manager_id)
                    await manager_handle.signal(
                        "release_slot",
                        self._release_slot_payload(
                            profile_id=request.execution_profile_ref,
                            request=request,
                        ),
                    )
                except Exception:
                    self._get_logger().warning("Failed to release slot on unexpected exception, which may lead to a leak.", exc_info=True)
            raise

    async def _clean_up_after_cancellation(
        self, request: AgentExecutionRequest
    ) -> None:
        """Release capacity and stop the launched runtime of a canceled run."""
        tasks = []
        if self._pool_native_request is not None:
            tasks.append(
                asyncio.shield(
                    self._release_omnigent_provider_capacity(request=request)
                )
            )

        if request.agent_kind == "managed" and getattr(
            request, "execution_profile_ref", None
        ):
            runtime_mapping = {"claude": "claude_code", "codex": "codex_cli"}
            runtime_id = runtime_mapping.get(request.agent_id, request.agent_id)
            manager_id = self._manager_workflow_id(runtime_id)

            async def _release_slot():
                try:
                    manager_handle = workflow.get_external_workflow_handle(manager_id)
                    await manager_handle.signal(
                        "release_slot",
                        self._release_slot_payload(
                            profile_id=request.execution_profile_ref,
                            request=request,
                        ),
                    )
                except Exception:
                    # Errors are intentionally ignored to avoid masking the original cancellation
                    self._get_logger().warning(
                        "Failed to release slot on cancellation, which may lead to a leak.",
                        exc_info=True,
                    )

            tasks.append(asyncio.shield(_release_slot()))

        if self.run_id is not None and self.agent_kind is not None:

            async def _cancel_agent():
                try:
                    if (
                        self.agent_kind == "external"
                        and self._external_agent_id is not None
                        and self._omnigent_session_workflow_id is None
                    ):
                        # Route external cancel through integration activity.
                        act_name = f"integration.{self._external_agent_id}.cancel"
                        await self._execute_routed_activity(
                            act_name,
                            ExternalAgentRunInput(runId=str(self.run_id or "")),
                            cancellation_type=ActivityCancellationType.TRY_CANCEL,
                        )
                    elif self._omnigent_session_workflow_id is None:
                        await self._execute_routed_activity(
                            "agent_runtime.cancel",
                            AgentRuntimeCancelInput(
                                agentKind=self.agent_kind,
                                runId=str(self.run_id or ""),
                            ),
                            cancellation_type=ActivityCancellationType.TRY_CANCEL,
                        )
                except Exception:
                    self._get_logger().warning(
                        "Failed to cancel agent runtime on cancellation.", exc_info=True
                    )

            tasks.append(asyncio.shield(_cancel_agent()))

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
