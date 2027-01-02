"""Service layer for recurring workflow definitions and Temporal-driven dispatch."""

from __future__ import annotations

import asyncio
import copy
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

from sqlalchemy import Row, Select, String, and_, case, cast, func, or_, select, union
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api_service.db.models import (
    ManagedAgentProviderProfile,
    OmnigentAgentProfile,
    OmnigentAgentProfileUsage,
    OmnigentAgentProfileVersion,
    OmnigentOAuthHostBindingRecord,
    OmnigentPolicyVersion,
    RecurringWorkflowDefinition,
    RecurringWorkflowRun,
    RecurringWorkflowRunOutcome,
    RecurringWorkflowRunTrigger,
    RecurringWorkflowScopeType,
    TemporalExecutionRecord,
    TemporalExecutionOwnerType,
    TemporalWorkflowType,
)
from api_service.services.assessment_projects import (
    apply_assessment_project_parameter_defaults,
    validate_assessment_project_input_artifact,
    validate_assessment_project_parameter,
)
from api_service.services.omnigent_agent_profile_selection import (
    authored_capture_settings,
    compile_agent_profile_snapshot_parameters,
    refresh_managed_bootstrap_snapshot,
    refresh_schedule_deployment_snapshot,
    resolve_agent_profile_snapshot,
    resolve_default_agent_profile_snapshot,
)
from api_service.services.omnigent_execution_plan_service import (
    PersistedOmnigentExecutionPlan,
    frozen_execution_artifact_access,
    scheduled_repository_plan_current,
)
from api_service.services.provider_profile_projection import (
    provider_profile_label_snapshot,
)
from api_service.services.provider_profile_runtime import (
    require_launch_target_provider_profile_runtime,
    resolve_launch_target_profile_selection,
)
from moonmind.config.settings import settings
from moonmind.omnigent.capture_settings import supported_capture_settings
from moonmind.provider_profiles.ownership import load_own_profile
from moonmind.runtime_intent import (
    RuntimeIntentValidationError,
    validate_model_selection_submission,
)
from moonmind.security.acting_owner import acting_owner, current_owner_id
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.statuses.workflow import TERMINAL_WORKFLOW_STATES, workflow_objective_outcome
from moonmind.workflows.executions.execution_contract import (
    WorkflowContractError,
    reject_retired_vector_fields,
    strip_absent_vector_fields,
    workflow_requires_agent,
)
from moonmind.workflows.executions.provider_profile_projection import (
    PROVIDER_PROFILE_MEMO_KEY,
    PROVIDER_PROFILE_SEARCH_ATTRIBUTE,
    build_provider_profile_projection,
)
from moonmind.workflows.executions.runtime_target_selection import (
    AuthoringSurface,
    resolve_runtime_target_selection,
)
from moonmind.workflows.recurring.cron import (
    compute_next_occurrence,
    parse_cron_expression,
    validate_timezone_name,
)
from moonmind.workflows.temporal.artifacts import ArtifactAccessContext
from moonmind.workflows.temporal.client import (
    ScheduleTriggerResult,
    TemporalClientAdapter,
    decode_schedule_action_value,
)
from moonmind.workflows.temporal.schedule_errors import (
    ScheduleAdapterError,
    ScheduleAlreadyExistsError,
    ScheduleNotFoundError,
    ScheduleOperationError,
)
from moonmind.workflows.temporal.schedule_mapping import (
    SCHEDULED_WORKFLOW_ID_PATTERN,
    make_schedule_id,
    make_scheduled_workflow_id_base,
)

logger = logging.getLogger(__name__)

_DEFAULT_SCHEDULER_MAX_BACKFILL = 3

# MoonLadderStudios/MoonMind#3833: fresh occurrences follow the installed
# backend's qualified runtime-provider target; a schedule has no target pin of
# its own. ``runtimeProviderTarget`` records the last resolution as provenance.
# Adopting a new target advances the schedule revision (``definition.version``)
# and keeps identity, cadence, paused state, Profile and intent, never
# recreating the schedule. A stored, retired ``runtimeProviderTargetUpdatePolicy``
# is ignored and dropped when the schedule's authority next advances.
_RETIRED_SCHEDULE_TARGET_POLICY_KEY = "runtimeProviderTargetUpdatePolicy"
# Repository plans carry their input comparison on the saved target. It never
# authorizes a launch or substitutes for checking current grants.
_REPOSITORY_PLAN_INPUTS = "omnigentRepositoryPlanInputs"
_CAPTURE_IS_ADMITTED = (
    "omnigent.capture is fixed by the schedule's admitted Agent Profile, so this "
    "change would have no effect. Create a schedule with the new capture settings."
)
# For other schedules: the reusable plan this process last compiled and the
# digest of the inputs it was compiled from. What a compile reads from the
# image or process environment (built-in Skills, rollout policy, evidence
# settings) is fixed for the process lifetime, so the plan stays current until
# one of the fingerprinted inputs moves. One entry per schedule.
_SCHEDULE_PLAN_INPUTS: dict[str, tuple[str, str]] = {}
# MoonLadderStudios/MoonMind#4192: the native ManifestIngest product is
# retired. MoonMind.ManifestIngest is intentionally absent from the live
# recurring catalog: new recurring targets carrying it are rejected
# actionably in _normalize_target below. Old-release definitions stay
# readable as replay/drain evidence; they are not schedulable for new work.
_SUPPORTED_RECURRING_WORKFLOW_TYPES = (
    "MoonMind.UserWorkflow",
)


def _schedule_run_owner(definition: RecurringWorkflowDefinition) -> UUID | str | None:
    """Owner stamped on each run, or None for the operator's ``system`` runs.

    A schedule an account-era person created keeps that person here, so its
    saved Temporal action still matches. Their credentials are the operator's.
    """

    if definition.owner_id != OPERATOR_OWNER_ID:
        return definition.owner_id
    return definition.owner_user_id


class RecurringWorkflowValidationError(ValueError):
    """Raised when recurring workflow inputs are invalid."""

    code = "invalid_recurring_workflow"


class _SchedulePlanRejected(RecurringWorkflowValidationError):
    """Plan compilation failed before the proposed definition was saved."""

    code = "schedule_plan_rejected"


class RecurringScheduleSyncPendingError(RecurringWorkflowValidationError):
    """The definition is saved, but its Temporal Schedule is unconfirmed."""

    code = "schedule_synchronization_pending"

    def __init__(
        self, definition_id: UUID, cause: BaseException, *, replayable: bool
    ) -> None:
        # Only a keyed Create can resume this definition by resubmitting.
        remedy = (
            "Submit the same request again to finish it."
            if replayable
            else "Refresh this definition rather than creating another."
        )
        super().__init__(
            f"Schedule {definition_id} was saved, but Temporal synchronization "
            f"is pending: {cause}. {remedy}"
        )
        self.definition_id = definition_id


class RecurringWorkflowCreateConflictError(RuntimeError):
    """A Create request key was reused for a different request."""

    code = "idempotency_key_conflict"


class RecurringWorkflowConflictError(RuntimeError):
    """Raised when a recurring definition changed before an authored update."""

class RecurringWorkflowNotFoundError(RuntimeError):
    """Raised when a recurring definition does not exist."""

class RecurringWorkflowAuthorizationError(RuntimeError):
    """Raised when a caller does not have access to a recurring definition."""

@dataclass(frozen=True, slots=True)
class RecurringPolicy:
    overlap_mode: str = "skip"
    max_concurrent_runs: int = 1
    catchup_mode: str = "last"
    max_backfill: int = 3
    misfire_grace_seconds: int = 900
    jitter_seconds: int = 0

@dataclass(frozen=True, slots=True)
class ScheduleRunExecution:
    """Recorded execution a schedule run dispatched (projection snapshot)."""

    started_at: datetime | None
    state: str
    objective_outcome: str | None = None
    completion_disposition: str | None = None

@dataclass(frozen=True, slots=True)
class ScheduleLastResult:
    """Newest finished execution and whether a later execution is in progress."""

    workflow_id: str | None = None
    ended_at: datetime | None = None
    state: str | None = None
    objective_outcome: str | None = None
    completion_disposition: str | None = None
    newer_run_going: bool = False


@dataclass(frozen=True, slots=True)
class RecurringScheduleRuntimeSummary:
    """Read-only Temporal projection for a recurring schedule definition."""

    next_run_at: datetime | None = None
    last_scheduled_for: datetime | None = None
    last_dispatch_status: str | None = None
    last_dispatch_error: str | None = None

# Schedules list sorts the database can order by itself; the others read the
# saved target or Temporal state.
DATABASE_LIST_SORTS = frozenset({"updatedAt", "name", "cron", "timezone"})

# Describes of schedules a listing lacks that one request runs at once.
_RUNTIME_SUMMARY_DESCRIBES = 8

@dataclass(frozen=True, slots=True)
class RecurringListQuery:
    """Schedules list filters the database applies, as case-insensitive substrings."""

    schedule: str = ""  # name, ID or description
    cadence: str = ""  # cron or timezone

@dataclass(frozen=True, slots=True)
class ManagedScheduleRefresh:
    """One managed-schedule refresh pass: how many moved, and why others did not."""

    refreshed: int = 0
    failures: tuple[str, ...] = ()

def _requested_capture(target: Mapping[str, Any] | None) -> Any:
    """Return the capture settings saved or authored in a schedule target."""
    parameters = (target or {}).get("initialParameters") or {}
    omnigent = parameters.get("omnigent")
    return omnigent.get("capture") if isinstance(omnigent, Mapping) else None


def _json_object(value: object, *, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    raise RecurringWorkflowValidationError(f"{field_name} must be a JSON object")

def _clean_text(
    value: object, *, field_name: str, required: bool = False
) -> str | None:
    text = str(value or "").strip()
    if not text:
        if required:
            raise RecurringWorkflowValidationError(f"{field_name} is required")
        return None
    return text

def _normalize_scope_type(value: object) -> RecurringWorkflowScopeType:
    raw = str(value or "").strip().lower() or RecurringWorkflowScopeType.PERSONAL.value
    try:
        return RecurringWorkflowScopeType(raw)
    except ValueError as exc:
        raise RecurringWorkflowValidationError(
            "scopeType must be one of: personal, global"
        ) from exc

def _normalize_schedule_type(value: object) -> str:
    raw = str(value or "").strip().lower() or "cron"
    if raw != "cron":
        raise RecurringWorkflowValidationError("scheduleType must be 'cron'")
    return raw

def _normalize_policy(
    policy_payload: Mapping[str, Any] | None,
    *,
    global_max_backfill: int,
) -> RecurringPolicy:
    payload = dict(policy_payload or {})

    overlap_payload = payload.get("overlap")
    overlap = dict(overlap_payload) if isinstance(overlap_payload, Mapping) else {}
    overlap_mode = str(overlap.get("mode") or "skip").strip().lower()
    if overlap_mode not in {"skip", "allow", "buffer_one", "cancel_previous"}:
        raise RecurringWorkflowValidationError("policy.overlap.mode must be skip, allow, buffer_one, or cancel_previous")

    max_concurrent_raw = overlap.get("maxConcurrentRuns")
    try:
        max_concurrent = (
            int(max_concurrent_raw) if max_concurrent_raw is not None else 1
        )
    except (TypeError, ValueError) as exc:
        raise RecurringWorkflowValidationError(
            "policy.overlap.maxConcurrentRuns must be an integer"
        ) from exc
    max_concurrent = max(1, max_concurrent)

    catchup_payload = payload.get("catchup")
    catchup = dict(catchup_payload) if isinstance(catchup_payload, Mapping) else {}
    catchup_mode = str(catchup.get("mode") or "last").strip().lower()
    if catchup_mode not in {"none", "last", "all"}:
        raise RecurringWorkflowValidationError(
            "policy.catchup.mode must be none, last, or all"
        )

    max_backfill_raw = catchup.get("maxBackfill")
    try:
        max_backfill = int(max_backfill_raw) if max_backfill_raw is not None else 3
    except (TypeError, ValueError) as exc:
        raise RecurringWorkflowValidationError(
            "policy.catchup.maxBackfill must be an integer"
        ) from exc
    max_backfill = max(1, max_backfill)
    max_backfill = min(max_backfill, max(1, int(global_max_backfill)))

    misfire_raw = payload.get("misfireGraceSeconds", 900)
    try:
        misfire_grace = int(misfire_raw)
    except (TypeError, ValueError) as exc:
        raise RecurringWorkflowValidationError(
            "policy.misfireGraceSeconds must be an integer"
        ) from exc
    misfire_grace = max(0, misfire_grace)

    jitter_raw = payload.get("jitterSeconds", 0)
    try:
        jitter_seconds = int(jitter_raw)
    except (TypeError, ValueError) as exc:
        raise RecurringWorkflowValidationError(
            "policy.jitterSeconds must be an integer"
        ) from exc
    jitter_seconds = max(0, jitter_seconds)

    return RecurringPolicy(
        overlap_mode=overlap_mode,
        max_concurrent_runs=max_concurrent,
        catchup_mode=catchup_mode,
        max_backfill=max_backfill,
        misfire_grace_seconds=misfire_grace,
        jitter_seconds=jitter_seconds,
    )

def _overlap_mode_from_temporal(overlap: object | None) -> str:
    if overlap is None:
        return "skip"
    raw = str(getattr(overlap, "name", overlap) or "").strip().upper()
    return {
        "SKIP": "skip",
        "ALLOW_ALL": "allow",
        "BUFFER_ONE": "buffer_one",
        "CANCEL_OTHER": "cancel_previous",
    }.get(raw, "skip")

def _catchup_mode_from_temporal_window(catchup_window: object | None) -> str:
    if catchup_window is None:
        return "last"
    total_seconds = getattr(catchup_window, "total_seconds", None)
    if total_seconds is None:
        return "last"
    secs = float(total_seconds())
    if secs == 0:
        return "none"
    if secs <= timedelta(minutes=15).total_seconds():
        return "last"
    return "all"

def _first_mapping_value(
    source: Mapping[str, Any],
    keys: tuple[str, ...],
) -> Any:
    for key in keys:
        if key in source:
            return source[key]
    return None

def _validate_native_dispatch_policy(target: Mapping[str, Any], policy: RecurringPolicy) -> None:
    from moonmind.workflows.skills.github_dispatch import scheduled_dispatch_input

    try:
        request = scheduled_dispatch_input(target.get("initialParameters") or {})
    except ValueError as exc:
        raise RecurringWorkflowValidationError(str(exc)) from exc
    if request is not None and not request.plan_only and (
        policy.overlap_mode != "skip" or policy.max_concurrent_runs != 1
        or policy.catchup_mode != "last" or policy.jitter_seconds != 0
    ):
        raise RecurringWorkflowValidationError(
            "Publishing dispatch requires overlap skip, one concurrent run, catchup last, and no jitter"
        )


def _normalize_target(target_payload: Mapping[str, Any]) -> dict[str, Any]:
    target = dict(target_payload)
    target.pop(_REPOSITORY_PLAN_INPUTS, None)
    if "scheduled_input_artifact_ref" in target or "scheduledInputArtifactRef" in target:
        raise RecurringWorkflowValidationError("schedule input authority is server-owned")
    workflow_type = str(
        target.get("workflowType") or target.get("workflow_type") or ""
    ).strip()
    # MoonLadderStudios/MoonMind#4192: the native ManifestIngest product is
    # retired. Reject actionably so old authoring surfaces the removal
    # instead of a generic unsupported-type message. Old-release definitions
    # stay readable as replay/drain evidence; they are not normalizable for
    # new schedules.
    if workflow_type == "MoonMind.ManifestIngest":
        raise RecurringWorkflowValidationError(
            "MoonMind.ManifestIngest was retired "
            "(MoonLadderStudios/MoonMind#4192): the new release does not "
            "register or launch manifest ingest workflows."
        )
    if workflow_type not in _SUPPORTED_RECURRING_WORKFLOW_TYPES:
        raise RecurringWorkflowValidationError(
            "target.workflowType must be one of: "
            + ", ".join(_SUPPORTED_RECURRING_WORKFLOW_TYPES)
        )

    initial_parameters = target.get("initialParameters")
    if initial_parameters is None:
        initial_parameters = target.get("initial_parameters")
    if initial_parameters is None:
        initial_parameters = {}
    if not isinstance(initial_parameters, Mapping):
        raise RecurringWorkflowValidationError(
            "target.initialParameters must be an object when provided"
        )

    initial_parameters = copy.deepcopy(dict(initial_parameters))
    initial_parameters.pop("_publicationGitIdentity", None)
    initial_parameters.pop("publicationGitIdentityAdmission", None)
    # Never trust an authored repository-tool admission. Native dispatch
    # selections are re-admitted by the schedule submission owner below.
    initial_parameters.pop("repositoryToolAdmissions", None)
    try:
        from moonmind.workflows.executions.execution_contract import (
            validate_workflow_runtime_targets,
        )

        validate_workflow_runtime_targets(initial_parameters)
        reject_retired_vector_fields(
            initial_parameters, field_path="target.initialParameters"
        )
        strip_absent_vector_fields(initial_parameters)
        for task_key in ("task", "workflow"):
            task = initial_parameters.get(task_key)
            if isinstance(task, Mapping):
                task = dict(task)
                reject_retired_vector_fields(
                    task, field_path=f"target.initialParameters.{task_key}"
                )
                initial_parameters[task_key] = strip_absent_vector_fields(task)
    except WorkflowContractError as exc:
        raise RecurringWorkflowValidationError(str(exc)) from exc

    target["workflowType"] = workflow_type
    target["initialParameters"] = initial_parameters
    target.pop("workflow_type", None)
    target.pop("initial_parameters", None)

    for camel_key, aliases in (
        ("inputArtifactRef", ("inputArtifactRef", "input_artifact_ref")),
        ("planArtifactRef", ("planArtifactRef", "plan_artifact_ref")),
        ("failurePolicy", ("failurePolicy", "failure_policy")),
    ):
        value = _first_mapping_value(target, aliases)
        if value is not None:
            target[camel_key] = value
        for alias in aliases:
            if alias != camel_key:
                target.pop(alias, None)

    return target

def _coerce_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)

def _object_value(source: object, *keys: str) -> Any:
    if source is None:
        return None
    if isinstance(source, Mapping):
        for key in keys:
            if key in source:
                return source[key]
        return None
    for key in keys:
        value = getattr(source, key, None)
        if value is not None:
            return value
    return None

def _coerce_optional_utc_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _coerce_utc(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return _coerce_utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None

def _first_temporal_datetime(source: object, *keys: str) -> datetime | None:
    values = _object_value(source, *keys)
    if not values:
        return None
    if isinstance(values, (datetime, str)):
        return _coerce_optional_utc_datetime(values)
    try:
        iterator = iter(values)
    except TypeError:
        return _coerce_optional_utc_datetime(values)
    for item in iterator:
        coerced = _coerce_optional_utc_datetime(item)
        if coerced is not None:
            return coerced
    return None

def _last_temporal_action(info: object) -> object | None:
    actions = _object_value(info, "recent_actions", "recentActions") or []
    try:
        action_list = list(actions)
    except TypeError:
        return None
    if not action_list:
        return None

    def _sort_key(action: object) -> datetime:
        return (
            _coerce_optional_utc_datetime(
                _object_value(action, "started_at", "startedAt")
            )
            or _coerce_optional_utc_datetime(
                _object_value(action, "actual_time", "actualTime")
            )
            or _coerce_optional_utc_datetime(
                _object_value(action, "scheduled_at", "scheduledAt")
            )
            or _coerce_optional_utc_datetime(
                _object_value(action, "schedule_time", "scheduleTime")
            )
            or datetime.min.replace(tzinfo=UTC)
        )

    return max(action_list, key=_sort_key)

def _dispatch_status_from_temporal_action(action: object | None) -> str | None:
    if action is None:
        return None
    if _object_value(action, "action") is not None:
        return RecurringWorkflowRunOutcome.ENQUEUED.value
    result = _object_value(action, "start_workflow_result", "startWorkflowResult")
    if result is not None:
        return RecurringWorkflowRunOutcome.ENQUEUED.value
    raw_status = _object_value(action, "start_workflow_status", "startWorkflowStatus")
    status_name = str(getattr(raw_status, "name", raw_status) or "").lower()
    if (
        "failed" in status_name
        or "terminated" in status_name
        or "canceled" in status_name
    ):
        return RecurringWorkflowRunOutcome.DISPATCH_ERROR.value
    if status_name:
        return RecurringWorkflowRunOutcome.ENQUEUED.value
    return None

def _dispatch_error_from_temporal_action(action: object | None) -> str | None:
    if action is None:
        return None
    for key in ("failure", "error", "message"):
        value = _object_value(action, key)
        if value:
            return str(value)
    return None

def _selected_schedule_provider_profile(values: Mapping[str, Any]) -> str | None:
    snapshot = values.get("agentProfileSnapshot") or {}
    if isinstance(snapshot, Mapping) and snapshot.get("providerProfileRef"):
        return str(snapshot["providerProfileRef"])
    return resolve_launch_target_profile_selection(values).profile_id


def _schedule_provider_wait(definition: object) -> Mapping[str, Any]:
    return getattr(definition, "provider_readiness_wait", None) or {}


def _stored_runtime_summary(
    definition: RecurringWorkflowDefinition,
) -> RecurringScheduleRuntimeSummary:
    """What the list shows for a schedule whose Temporal state is unreadable."""

    waiting = _schedule_provider_wait(definition)
    return RecurringScheduleRuntimeSummary(
        next_run_at=definition.next_run_at,
        last_scheduled_for=definition.last_scheduled_for,
        last_dispatch_status=("deferred" if waiting.get("waiting") else definition.last_dispatch_status),
        last_dispatch_error=(waiting.get("reason") if waiting.get("waiting") else definition.last_dispatch_error),
    )

def _unscheduled_runtime_summary(
    definition: RecurringWorkflowDefinition,
) -> RecurringScheduleRuntimeSummary:
    """What the list shows for a definition without a Temporal schedule."""

    if not definition.enabled:
        return _stored_runtime_summary(definition)
    # Saved before Temporal schedules existed; nothing will run it until
    # reconciliation creates its schedule.
    return RecurringScheduleRuntimeSummary(
        next_run_at=None,
        last_scheduled_for=definition.last_scheduled_for,
        last_dispatch_status=definition.last_dispatch_status,
        last_dispatch_error=(
            "This definition has no Temporal schedule yet; schedule "
            "reconciliation at API startup creates it."
        ),
    )

def _contains_text(expression: Any, needle: str) -> Any:
    """Match a case-insensitive substring, as the list's Python filters do."""

    escaped = needle.replace("/", "//").replace("%", "/%").replace("_", "/_")
    return func.lower(expression).like(func.lower(f"%{escaped}%"), escape="/")

def _uuid_text(column: Any, dialect: str) -> Any:
    """A definition ID as the list shows it: hyphenated lowercase hex."""

    if dialect != "sqlite":
        return cast(column, String)
    # SQLite keeps a UUID as its 32 hex digits.
    parts = [
        func.substr(column, start, length, type_=String)
        for start, length in ((1, 8), (9, 4), (13, 4), (17, 4), (21, 12))
    ]
    text = parts[0]
    for part in parts[1:]:
        text = text + "-" + part
    return text

def _runtime_summary_from_schedule(
    definition: RecurringWorkflowDefinition,
    schedule_view: object,
) -> RecurringScheduleRuntimeSummary:
    """Project a described or listed Temporal schedule onto its definition.

    Both carry the paused state, next action times and recent actions this
    reads; a listing only holds fewer of each.
    """

    schedule = _object_value(schedule_view, "schedule")
    state = _object_value(schedule, "state")
    paused = bool(_object_value(state, "paused")) if state is not None else False
    info = _object_value(schedule_view, "info")
    next_run_at = (
        None
        if paused
        else _first_temporal_datetime(
            info,
            "next_action_times",
            "nextActionTimes",
            "future_action_times",
            "futureActionTimes",
        )
    )
    last_action = _last_temporal_action(info)
    last_scheduled_for = _coerce_optional_utc_datetime(
        _object_value(
            last_action,
            "scheduled_at",
            "scheduledAt",
            "schedule_time",
            "scheduleTime",
        )
    )
    dispatch_status = _dispatch_status_from_temporal_action(last_action)
    dispatch_error = _dispatch_error_from_temporal_action(last_action)
    waiting = _schedule_provider_wait(definition)
    if waiting.get("waiting"):
        dispatch_status = "deferred"
        dispatch_error = waiting.get("reason")

    return RecurringScheduleRuntimeSummary(
        next_run_at=next_run_at,
        last_scheduled_for=(
            last_scheduled_for
            if last_scheduled_for is not None
            else definition.last_scheduled_for
        ),
        last_dispatch_status=dispatch_status or definition.last_dispatch_status,
        last_dispatch_error=dispatch_error or definition.last_dispatch_error,
    )

class RecurringWorkflowsService:
    """CRUD and dispatch helpers for recurring definitions."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        temporal_client_adapter: TemporalClientAdapter | None = None,
        artifact_service: Any | None = None,
        owner_id: str | None = None,
    ) -> None:
        """Reach one owner's schedules, or every one for deployment upkeep."""

        self._session = session
        self._owner_id = owner_id
        self._adapter = temporal_client_adapter or TemporalClientAdapter()
        self._artifact_service = artifact_service
        self._default_artifacts: Any | None = None

    async def _retain_target_artifacts(
        self,
        target: Mapping[str, Any],
        *,
        definition_id: UUID | None = None,
        access: ArtifactAccessContext | None = None,
    ) -> str | None:
        """Publish one verified root with the caller-owned schedule revision."""
        from api_service.services.omnigent_execution_plan_service import (
            persist_json_artifact,
        )
        from moonmind.omnigent.bridge_artifacts import (
            ensure_verified_execution_plan_dependencies,
        )
        from moonmind.omnigent.harness_platform.stores import SessionExecutionPlanStore
        from moonmind.schemas.agent_runtime_models import OmnigentExecutionPlanBinding
        from moonmind.workflows.temporal.artifacts import (
            ArtifactDependency,
            TemporalArtifactError,
            TemporalArtifactRepository,
            schedule_input_artifact_ids,
        )

        binding_payload = (target.get("initialParameters") or {}).get(
            "omnigentExecutionPlan"
        )
        ids = schedule_input_artifact_ids(target)
        if not isinstance(binding_payload, Mapping) and not ids:
            return None
        repository = TemporalArtifactRepository(self._session)
        artifacts = self._caller_owned_artifacts()
        try:
            if isinstance(binding_payload, Mapping):
                binding = OmnigentExecutionPlanBinding.model_validate(binding_payload)
                plan = await SessionExecutionPlanStore(self._session).load(
                    binding.plan_ref
                )
                if plan is None:
                    raise RecurringWorkflowValidationError(
                        "saved schedule execution plan is unavailable"
                    )
                from moonmind.workflows.temporal.schedule_mapping import (
                    scheduled_input_scope,
                )

                root_id = binding.plan_artifact_ref.removeprefix("artifact://").removeprefix("artifact:")
                if access is None:
                    if definition_id is None:
                        raise RecurringWorkflowValidationError(
                            "saved schedule dependency verification requires its identity"
                        )
                    await self._scheduled_task_provenance(binding)
                    access = await frozen_execution_artifact_access(
                        self._session,
                        binding,
                        workflow_id=scheduled_input_scope(definition_id, root_id),
                    )
                await ensure_verified_execution_plan_dependencies(
                    artifacts=artifacts,
                    repository=repository,
                    plan=plan,
                    binding=binding,
                    access=access,
                    admitted_step_plans=(target.get("initialParameters") or {}).get(
                        "omnigentStepExecutionPlans"
                    ),
                    planning_parameters=(
                        {
                            "system": {
                                "recurrence": {"definitionId": str(definition_id)}
                            },
                            **{
                                key: target[key]
                                for key in ("inputArtifactRef", "planArtifactRef")
                                if key in target
                            },
                        }
                        if definition_id is not None
                        else None
                    ),
                )
                if definition_id is not None:
                    # Only declared inputs, never the transitive retention
                    # closure, receive the saved revision's raw-read grant.
                    direct_ids = schedule_input_artifact_ids({
                        key: value for key, value in target.items()
                        if key != "omnigentAuthorityArtifactRefs"
                    })
                    await artifacts.delegate_read_access(
                        artifact_ids=direct_ids | {root_id},
                        workflow_id=scheduled_input_scope(definition_id, root_id),
                        access=access._with_verified_inputs(direct_ids | {root_id}),
                    )
                return root_id

            if access is None:
                if definition_id is None:
                    raise RecurringWorkflowValidationError(
                        "saved schedule dependency verification requires its identity"
                    )
                saved = await self._session.get(
                    RecurringWorkflowDefinition, definition_id
                )
                if (
                    saved is None
                    or not isinstance(saved.target, Mapping)
                    or dict(saved.target) != dict(target)
                ):
                    raise RecurringWorkflowValidationError(
                        "saved definition cannot read artifact outside its admitted target"
                    )
                # A persisted legacy selection admits metadata for exactly its
                # ordinary inputs. It cannot reconstruct restricted raw rights.
                access = ArtifactAccessContext.for_execution(
                    f"mm-schedule:{definition_id}",
                    principal="service:recurring-workflows",
                )._with_verified_inputs(ids)
            dependencies = []
            for artifact_id in sorted(ids):
                artifact, _body = await artifacts.read(
                    artifact_id=artifact_id, access=access
                )
                dependencies.append(
                    ArtifactDependency(
                        artifact_id, artifact.sha256, True, "input.schedule"
                    )
                )
            # Non-plan targets have one producer-owned manifest, not a second
            # list independently interpreted by admission and garbage collection.
            root_id, _digest = await persist_json_artifact(
                artifact_service=artifacts,
                principal=access.principal,
                artifact_class="schedule.input_manifest",
                payload={
                    "schemaVersion": "v1",
                    "inputs": [
                        {"artifactId": entry.artifact_id, "sha256": entry.sha256}
                        for entry in dependencies
                    ],
                },
            )
            await artifacts.record_verified_dependencies(
                root_artifact_id=root_id,
                dependencies=dependencies,
                # This fresh root was created by this producer in the same
                # transaction. Children retain the original caller scope.
                access=access._with_verified_inputs({root_id}),
            )
            if definition_id is not None:
                from moonmind.workflows.temporal.schedule_mapping import (
                    scheduled_input_scope,
                )

                await artifacts.delegate_read_access(
                    artifact_ids=ids | {root_id},
                    workflow_id=scheduled_input_scope(definition_id, root_id),
                    access=access._with_verified_inputs({root_id}),
                )
            return root_id
        except TemporalArtifactError as exc:
            raise RecurringWorkflowValidationError(
                f"Cannot retain schedule input: {exc}"
            ) from exc

    def _caller_owned_artifacts(self) -> Any:
        """The artifact service, staging its rows in the definition's transaction."""
        from moonmind.workflows.temporal.artifacts import (
            ArtifactTransactionOwnership,
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        artifacts = self._artifact_service or self._default_artifacts
        if artifacts is None:
            # Built once: each one opens a storage client, and a refresh pass
            # asks for it for every schedule.
            artifacts = self._default_artifacts = TemporalArtifactService(
                TemporalArtifactRepository(self._session),
                transaction_ownership=ArtifactTransactionOwnership.CALLER,
            )
        if isinstance(artifacts, TemporalArtifactService):
            if artifacts._repository._session is not self._session:
                raise RecurringWorkflowValidationError(
                    "schedule artifacts must share the definition transaction"
                )
            # Preserve the injected storage/configuration without allowing its
            # standalone convenience methods to commit the schedule owner.
            artifacts = copy.copy(artifacts)
            artifacts._transaction_ownership = ArtifactTransactionOwnership.CALLER
        return artifacts

    async def _keep_saved_inputs(self, definition: RecurringWorkflowDefinition) -> bool:
        """Copy the saved revision's inputs beside the definition.

        Artifact storage can be emptied while the database is kept. The copy
        commits with the revision it belongs to, and a lost input is put back
        from it before the schedule next reads its inputs. A schedule that
        saved no inputs has nothing to keep. Returns whether copies changed.
        """
        if definition.input_artifact_root_id is None:
            return False
        return await self._caller_owned_artifacts().keep_schedule_input_copies(
            definition_id=definition.id,
            root_artifact_id=definition.input_artifact_root_id,
        )

    async def _lock_definition_for_update(
        self,
        definition_id: UUID,
    ) -> RecurringWorkflowDefinition:
        definition = await self._session.scalar(
            select(RecurringWorkflowDefinition)
            .where(RecurringWorkflowDefinition.id == definition_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if definition is None:
            raise RecurringWorkflowNotFoundError(
                f"Recurring workflow {definition_id} not found"
            )
        return definition

    @asynccontextmanager
    async def _dispatch_committed_definition(
        self, definition_id: UUID, expected_version: int | None = None,
    ):
        """Fence external projection of already committed desired state.

        This separate transaction owns only the existing definition row lock,
        never admission artifacts. An older dispatcher cannot overwrite a newer
        saved edit. Ambiguous external effects still use schedule reconciliation.
        """
        failure: BaseException | None = None
        try:
            try:
                definition = await self._lock_definition_for_update(definition_id)
            except RecurringWorkflowNotFoundError:
                definition = None
            yield (
                definition if definition is not None and (
                    expected_version is None or definition.version == expected_version
                ) else None
            )
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                await self._session.commit()
            except BaseException as cleanup_error:
                if failure is None:
                    raise
                failure.add_note(
                    f"Schedule dispatch transaction cleanup failed: {type(cleanup_error).__name__}"
                )

    async def _retain_frozen_schedule_skill_inputs(
        self, definition: RecurringWorkflowDefinition
    ) -> bool:
        """Backfill a retained definition from its original verified inputs."""
        if definition.input_artifact_root_id is not None:
            return False
        root_id = await self._retain_target_artifacts(
            definition.target or {},
            definition_id=definition.id,
        )
        if root_id is None:
            return False
        # Migration enriches retained authority without changing the authored
        # target or its optimistic-concurrency revision.
        definition.input_artifact_root_id = root_id
        await self._session.flush()
        return True

    async def list_definitions(
        self,
        *,
        include_disabled: bool = True,
        limit: int = 200,
        offset: int = 0,
    ) -> list[RecurringWorkflowDefinition]:
        # ``owner_user_id`` and scope are account-era provenance.
        stmt: Select[tuple[RecurringWorkflowDefinition]] = select(RecurringWorkflowDefinition)
        if self._owner_id is not None:
            stmt = stmt.where(RecurringWorkflowDefinition.owner_id == self._owner_id)
        if not include_disabled:
            stmt = stmt.where(RecurringWorkflowDefinition.enabled.is_(True))
        stmt = stmt.order_by(
            RecurringWorkflowDefinition.updated_at.desc(),
            RecurringWorkflowDefinition.id.desc(),
        ).offset(max(0, int(offset))).limit(max(1, min(int(limit), 500)))
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    def _list_conditions(self, query: RecurringListQuery) -> list[Any]:
        model = RecurringWorkflowDefinition
        conditions: list[Any] = []
        if self._owner_id is not None:
            conditions.append(model.owner_id == self._owner_id)
        if query.schedule:
            dialect = self._session.get_bind().dialect.name
            listed_text = (
                model.name
                + " "
                + _uuid_text(model.id, dialect)
                + " "
                + func.coalesce(model.description, "")
            )
            conditions.append(_contains_text(listed_text, query.schedule))
        if query.cadence:
            conditions.append(
                _contains_text(model.cron + " " + model.timezone, query.cadence)
            )
        return conditions

    async def count_matching_definitions(
        self, query: RecurringListQuery
    ) -> tuple[int, int]:
        """Count the definitions a list query matches, and the enabled ones."""

        model = RecurringWorkflowDefinition
        stmt = (
            select(func.count(), func.count(case((model.enabled.is_(True), 1))))
            .select_from(model)
            .where(*self._list_conditions(query))
        )
        total, enabled = (await self._session.execute(stmt)).one()
        return int(total), int(enabled)

    async def list_definition_page(
        self,
        query: RecurringListQuery,
        *,
        sort: str,
        descending: bool,
        offset: int,
        limit: int,
    ) -> list[RecurringWorkflowDefinition]:
        """Load one page of matching definitions in a ``DATABASE_LIST_SORTS`` order.

        The ID breaks ties in the same direction. Text sorts compare code
        points, as the list's own sorts do, whatever PostgreSQL's locale.
        """

        model = RecurringWorkflowDefinition
        key: Any = model.updated_at
        if sort == "name":
            key = func.lower(model.name)
        elif sort in ("cron", "timezone"):
            key = getattr(model, sort)
        if sort != "updatedAt" and self._session.get_bind().dialect.name == "postgresql":
            key = key.collate("C")
        order = (key.desc(), model.id.desc()) if descending else (key, model.id)
        stmt = (
            select(model)
            .where(*self._list_conditions(query))
            .order_by(*order)
            .offset(max(0, int(offset)))
            .limit(max(1, int(limit)))
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_definition_outlines(
        self,
        query: RecurringListQuery,
        *,
        enabled_only: bool = False,
        with_target: bool = False,
    ) -> list[Row[Any]]:
        """Read matching definitions without their target, policy or description.

        An outline carries what a schedule's state, its column sort keys and
        the Updated filter read. Add the target for filters and sorts derived
        from it.
        """

        model = RecurringWorkflowDefinition
        columns: list[Any] = [
            model.id,
            model.enabled,
            model.name,
            model.cron,
            model.timezone,
            model.updated_at,
            model.temporal_schedule_id,
            model.next_run_at,
            model.last_scheduled_for,
            model.last_dispatch_status,
            model.last_dispatch_error,
            model.provider_readiness_wait,
        ]
        if with_target:
            columns.append(model.target)
        stmt = select(*columns).where(*self._list_conditions(query))
        if enabled_only:
            stmt = stmt.where(model.enabled.is_(True))
        return list((await self._session.execute(stmt)).all())

    async def definitions_by_id(
        self, definition_ids: Sequence[UUID]
    ) -> list[RecurringWorkflowDefinition]:
        """Load whole definitions in the given order, skipping another owner's."""

        if not definition_ids:
            return []
        model = RecurringWorkflowDefinition
        stmt = select(model).where(model.id.in_(list(definition_ids)))
        if self._owner_id is not None:
            stmt = stmt.where(model.owner_id == self._owner_id)
        found = {item.id: item for item in (await self._session.execute(stmt)).scalars()}
        return [found[item] for item in definition_ids if item in found]

    async def get_definition(self, definition_id: UUID) -> RecurringWorkflowDefinition:
        """Load a schedule; another owner's is not found, like a missing one."""

        stmt: Select[tuple[RecurringWorkflowDefinition]] = (
            select(RecurringWorkflowDefinition)
            .where(RecurringWorkflowDefinition.id == definition_id)
            .options(selectinload(RecurringWorkflowDefinition.runs))
        )
        result = await self._session.execute(stmt)
        definition = result.scalars().first()
        if definition is None or self._owner_id not in (None, definition.owner_id):
            raise RecurringWorkflowNotFoundError(
                f"Recurring workflow definition '{definition_id}' was not found"
            )
        return definition

    def _workflow_bundle_for_target(
        self,
        *,
        definition_id: UUID,
        name: str,
        owner_user_id: UUID | str | None,
        target_payload: Mapping[str, Any],
        input_artifact_root_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        workflow_type = str(target_payload["workflowType"])
        # MoonLadderStudios/MoonMind#4192: retired product. Targets are
        # rejected in _normalize_target before dispatch; this guard keeps
        # direct callers from scheduling ManifestIngest work.
        if workflow_type == "MoonMind.ManifestIngest":
            raise RecurringWorkflowValidationError(
                "MoonMind.ManifestIngest was retired "
                "(MoonLadderStudios/MoonMind#4192): the new release does not "
                "register or launch manifest ingest workflows."
            )

        from moonmind.workflows.executions.execution_contract import (
            validate_workflow_runtime_targets,
        )

        initial_parameters = dict(target_payload.get("initialParameters") or {})
        try:
            validate_workflow_runtime_targets(initial_parameters)
        except WorkflowContractError as exc:
            raise RecurringWorkflowValidationError(str(exc)) from exc
        system_payload = initial_parameters.get("system")
        system = dict(system_payload) if isinstance(system_payload, Mapping) else {}
        recurrence = dict(system.get("recurrence") or {})
        recurrence["definitionId"] = str(definition_id)
        system["recurrence"] = recurrence
        initial_parameters["system"] = system
        from moonmind.omnigent.git_identity import admit_publication_git_identity

        admit_publication_git_identity(initial_parameters)
        return workflow_type, {
            "workflow_type": workflow_type,
            "title": str(target_payload.get("title") or name),
            # See ``_schedule_run_owner`` and, for replay compatibility,
            # ``decode_recurring_workflow_input``.
            "owner_user_id": str(owner_user_id) if owner_user_id else None,
            "initial_parameters": initial_parameters,
            "input_artifact_ref": target_payload.get("inputArtifactRef"),
            "plan_artifact_ref": target_payload.get("planArtifactRef"),
            "failure_policy": target_payload.get("failurePolicy"),
            **({"scheduled_input_artifact_ref": input_artifact_root_id}
               if input_artifact_root_id else {}),
        }

    def decode_recurring_workflow_input(
        self, workflow_input: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        """Decode a retained schedule action payload without a user table.

        Single-user (#4351): already-admitted Temporal schedule payloads may
        carry a legacy ``owner_user_id`` human-owner string. The decoder
        preserves that string as non-authoritative provenance, keeps schedule
        IDs/cadence/frozen inputs untouched, and never consults a present-day
        user table nor maps every actor to a synthetic constant. ``None``
        (new instance schedules) stays ``None``.
        """
        payload = dict(workflow_input or {})
        owner = payload.get("owner_user_id")
        if owner is None:
            payload["owner_user_id"] = None
        else:
            text = str(owner).strip()
            payload["owner_user_id"] = text or None
        return payload

    def _owner_search_attributes(
        self, owner_user_id: UUID | str | None
    ) -> dict[str, str]:
        # Temporal starts occurrences without an API record, so these are the
        # only record of whose credentials the run may use
        # (``workflow_owner_id``).
        if owner_user_id is None:
            return {
                "mm_owner_type": "system",
                "mm_owner_id": "system",
            }
        return {
            "mm_owner_type": "user",
            "mm_owner_id": str(owner_user_id),
        }

    async def _provider_profile_projection(
        self, parameters: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str]:
        return build_provider_profile_projection(
            parameters,
            labels=await provider_profile_label_snapshot(self._session, parameters),
        )

    async def _workflow_start_metadata(
        self,
        *,
        definition_id: UUID,
        owner_user_id: UUID | str | None,
        workflow_input: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Project the admitted schedule input through the normal list owner.

        Temporal starts occurrences directly from this action, bypassing
        create_execution. Keep memo and membership together on every action
        writer so launch-resolved selections can extend the same projection.
        """

        parameters = workflow_input.get("initial_parameters") or {}
        from moonmind.omnigent.git_identity import (
            PUBLICATION_GIT_IDENTITY_MEMO_KEY,
            publication_git_identity_admission,
        )

        summary, search_value = await self._provider_profile_projection(parameters)
        return {
            "memo": {
                "definitionId": str(definition_id),
                PUBLICATION_GIT_IDENTITY_MEMO_KEY: publication_git_identity_admission(
                    parameters.get("_publicationGitIdentity")
                ),
                PROVIDER_PROFILE_MEMO_KEY: summary,
            },
            "search_attributes": {
                **self._owner_search_attributes(owner_user_id),
                PROVIDER_PROFILE_SEARCH_ATTRIBUTE: search_value,
            },
        }

    def _expected_task_queue(self, workflow_type: str) -> str | None:
        resolver = getattr(self._adapter, "resolve_workflow_task_queue", None)
        if not callable(resolver):
            return None
        try:
            resolved = resolver(workflow_type)
        except Exception:
            logger.warning(
                "Could not resolve expected task queue for recurring workflow %s",
                workflow_type,
                exc_info=True,
            )
            return None
        task_queue = str(resolved or "").strip()
        return task_queue or None

    def _schedule_action_mismatch(
        self,
        *,
        action: object | None,
        definition_id: UUID,
        workflow_type: str,
        workflow_input: Mapping[str, Any],
    ) -> bool:
        temporal_workflow_type = _object_value(action, "workflow")
        temporal_workflow_id_base = _object_value(action, "id")
        temporal_args = _object_value(action, "args") or []
        try:
            temporal_args_list = list(temporal_args)
        except TypeError:
            temporal_args_list = []
        temporal_input = decode_schedule_action_value(
            temporal_args_list[0] if temporal_args_list else None
        )
        # Admission belongs to the durable action, not this rebuilt desired
        # payload. Both current stamped and retained unversioned actions match;
        # all operator input fields still participate in drift detection.
        if isinstance(temporal_input, Mapping):
            temporal_input = dict(temporal_input)
            temporal_input.pop("linked_recovery_retired", None)
        expected_input = dict(workflow_input)
        expected_input.pop("linked_recovery_retired", None)
        temporal_task_queue = _object_value(action, "task_queue", "taskQueue")
        expected_task_queue = self._expected_task_queue(workflow_type)
        expected_workflow_id_base = make_scheduled_workflow_id_base(definition_id)
        memo = _object_value(action, "memo") or {}
        if isinstance(memo, Mapping):
            memo = {key: decode_schedule_action_value(value) for key, value in memo.items()}
        typed_attributes = _object_value(action, "typed_search_attributes") or []
        has_profile_projection = (
            isinstance(memo, Mapping)
            and PROVIDER_PROFILE_MEMO_KEY in memo
            and any(
                getattr(getattr(pair, "key", None), "name", None)
                == PROVIDER_PROFILE_SEARCH_ATTRIBUTE
                for pair in typed_attributes
            )
        )
        from moonmind.omnigent.git_identity import admitted_publication_git_identity

        try:
            admitted_identity = (
                admitted_publication_git_identity(memo)
                if isinstance(memo, Mapping)
                else None
            )
        except ValueError:
            admitted_identity = None
        expected_identity = (workflow_input.get("initial_parameters") or {}).get(
            "_publicationGitIdentity"
        )
        has_identity_admission = (
            admitted_identity is not None
            and isinstance(expected_identity, Mapping)
            and admitted_identity
            == (expected_identity.get("name"), expected_identity.get("email"))
        )
        if has_identity_admission and expected_task_queue is not None:
            from moonmind.workflows.temporal.activity_catalog import (
                publication_task_queue,
            )

            expected_task_queue = publication_task_queue(expected_task_queue)
        return (
            not has_profile_projection
            or not has_identity_admission
            or temporal_workflow_type != workflow_type
            or temporal_workflow_id_base != expected_workflow_id_base
            or temporal_input != expected_input
            or (
                expected_task_queue is not None
                and temporal_task_queue != expected_task_queue
            )
        )

    async def _ensure_schedule_action_current(
        self,
        definition: RecurringWorkflowDefinition,
    ) -> None:
        policy_src = (
            definition.policy if isinstance(definition.policy, Mapping) else None
        )
        policy_obj = _normalize_policy(
            policy_src,
            global_max_backfill=_DEFAULT_SCHEDULER_MAX_BACKFILL,
        )
        workflow_type, workflow_input = self._workflow_bundle_for_definition(
            definition
        )
        try:
            description = await self._adapter.describe_schedule(
                definition_id=definition.id
            )
        except ScheduleNotFoundError:
            await self._recreate_temporal_schedule(definition, policy_obj)
            return

        schedule = _object_value(description, "schedule")
        action = _object_value(schedule, "action")
        if not self._schedule_action_mismatch(
            action=action,
            definition_id=definition.id,
            workflow_type=workflow_type,
            workflow_input=workflow_input,
        ):
            return

        await self._adapter.update_schedule(
            definition_id=definition.id,
            preserve_existing_admission=True,
            workflow_type=workflow_type,
            workflow_input=workflow_input,
            **await self._workflow_start_metadata(
                definition_id=definition.id,
                owner_user_id=_schedule_run_owner(definition),
                workflow_input=workflow_input,
            ),
        )

    async def _refresh_managed_bootstrap_target(
        self,
        definition: RecurringWorkflowDefinition,
    ) -> bool:
        """Advance one schedule when deployment-managed launch authority moves."""

        from api_service.services.omnigent_agent_bootstrap_service import (
            BOOTSTRAP_PROFILE_ID,
        )

        target = dict(definition.target or {})
        initial_parameters = dict(target.get("initialParameters") or {})
        has_plan = isinstance(
            initial_parameters.get("omnigentExecutionPlan"), Mapping
        )
        previous = initial_parameters.get("agentProfileSnapshot")
        if (
            not isinstance(previous, Mapping)
            or previous.get("profileId") != BOOTSTRAP_PROFILE_ID
        ):
            if has_plan:
                return await self._refresh_omnigent_execution_plan_target(
                    definition,
                    target=target,
                    initial_parameters=initial_parameters,
                )
            return await self._admit_plan_less_omnigent_target(
                definition, target=target
            )
        if not has_plan and target.get("agentProfileSnapshot") != previous:
            raise RecurringWorkflowValidationError(
                "managed schedule Agent Profile snapshot identities conflict"
            )

        profile = await self._session.get(
            OmnigentAgentProfile,
            BOOTSTRAP_PROFILE_ID,
        )
        if profile is None or profile.active_version is None:
            raise RecurringWorkflowValidationError(
                "managed bootstrap Agent Profile is unavailable"
            )
        active = await self._session.scalar(
            select(OmnigentAgentProfileVersion).where(
                OmnigentAgentProfileVersion.profile_id == BOOTSTRAP_PROFILE_ID,
                OmnigentAgentProfileVersion.version == profile.active_version,
            )
        )
        if active is None:
            raise RecurringWorkflowValidationError(
                "managed bootstrap Agent Profile active version is unavailable"
            )
        execution = (
            active.document.get("execution")
            if isinstance(active.document, Mapping)
            else None
        )
        allowed_policy_refs = (
            execution.get("allowedLaunchPolicyRefs")
            if isinstance(execution, Mapping)
            else None
        )
        selected_policy_ref = (
            str(allowed_policy_refs[0]).strip()
            if isinstance(allowed_policy_refs, list) and allowed_policy_refs
            else ""
        )
        current = (
            previous.get("version") == active.version
            and previous.get("digest") == active.digest
        )
        provider_profile_ref = str(previous.get("providerProfileRef") or "").strip()
        if not current and selected_policy_ref and provider_profile_ref:
            host_binding = await self._session.scalar(
                select(OmnigentOAuthHostBindingRecord).where(
                    OmnigentOAuthHostBindingRecord.provider_profile_id
                    == provider_profile_ref
                )
            )
            # The schedule follows its provider's host binding onto the new
            # policy; a cutover defers the binding while its host still serves.
            if (
                host_binding is not None
                and host_binding.launch_policy_ref != selected_policy_ref
            ):
                return False
        if has_plan:
            # Recompiling advances the managed snapshot with the plan.
            return await self._refresh_omnigent_execution_plan_target(
                definition,
                target=target,
                initial_parameters=initial_parameters,
            )
        advanced_from = None
        if not current:
            # Single-user (#4351): schedule refresh uses the definition's real
            # frozen inputs, not a present-day user row. Legacy owner is
            # provenance only.
            actor = None
            # The existing usage is verified here but published only with the
            # schedule revision: compilation commits artifacts, and a failure
            # after that must leave usage on the definition's snapshot.
            refreshed = await refresh_managed_bootstrap_snapshot(
                self._session,
                parameters=initial_parameters,
                consumer_type="schedule",
                consumer_id=str(definition.id),
                user=actor,
                replace_existing_usage=True,
                persist_usage=False,
            )
            target["initialParameters"] = refreshed
            target["agentProfile"] = dict(refreshed["agentProfile"])
            target["agentProfileSnapshot"] = dict(refreshed["agentProfileSnapshot"])
            advanced_from = previous
        # The advanced snapshot is compiled onto the plan owner in the same
        # revision (MoonLadderStudios/MoonMind#3935).
        if await self._admit_plan_less_omnigent_target(
            definition, target=target, advanced_from=advanced_from
        ):
            return True
        if current:
            return False
        # A target that does not select Omnigent still follows the cutover.
        await self._advance_schedule_usage(
            definition,
            previous=previous,
            snapshot=target["agentProfileSnapshot"],
        )
        definition.input_artifact_root_id = await self._retain_target_artifacts(
            target,
            definition_id=definition.id,
        )
        definition.target = target
        definition.updated_at = datetime.now(UTC)
        definition.version = int(definition.version or 0) + 1
        await self._session.flush()
        return True

    async def _admit_plan_less_omnigent_target(
        self,
        definition: RecurringWorkflowDefinition,
        *,
        target: dict[str, Any],
        advanced_from: Mapping[str, Any] | None = None,
    ) -> bool:
        """Admit a stored plan-less Omnigent schedule through the plan owner.

        Definitions saved before creation and edits compiled a plan
        (MoonLadderStudios/MoonMind#3935) would otherwise start new plan-less
        work in the retained session supervisor on every occurrence. A stored
        Agent Profile snapshot is compiled from its verified durable usage,
        exactly as a target edit is; an unverified one is rejected.
        ``advanced_from`` names the stored snapshot a server-refreshed target
        snapshot replaces; its usage advances only with the admitted revision.
        """

        if target.get("workflowType") not in _SUPPORTED_RECURRING_WORKFLOW_TYPES:
            return False
        # Single-user (#4351): the deployment refresh admits with the
        # instance's system principal, as for the other refresh paths.
        admitted = await self._admit_omnigent_schedule_target(
            definition_id=definition.id,
            target=target,
            agent_profile_selection=None,
            actor=None,
            require_actor=False,
            capture_recorded=True,
            advanced_from=advanced_from,
        )
        if admitted is None:
            return False
        if advanced_from is not None:
            await self._advance_schedule_usage(
                definition,
                previous=advanced_from,
                snapshot=admitted["agentProfileSnapshot"],
            )
        definition.input_artifact_root_id = await self._retain_target_artifacts(
            admitted,
            definition_id=definition.id,
        )
        definition.target = admitted
        definition.updated_at = datetime.now(UTC)
        definition.version = int(definition.version or 0) + 1
        await self._session.flush()
        return True

    async def _schedule_plan_inputs_digest(
        self,
        *,
        target: Mapping[str, Any],
        initial_parameters: Mapping[str, Any],
        provider_profile: Any,
        binding: Any,
        admitted_policy_digest: str | None = None,
    ) -> str | None:
        """Digest what a schedule's plan is compiled from, or None if unknown.

        Compilation writes new artifacts, so a recompiled binding never equals
        the stored one; this digest decides currency instead. It covers the
        authored target (task, model, Skills, refreshed Agent Profile
        snapshot), the original task input, the Provider Profile identity that
        selects the credential materializer, and the selected launch policy's
        runtime snapshot. Installed images are not an input: each occurrence
        binds them at its own admission (``admit_occurrence_execution_plan``).
        """

        from fastapi import HTTPException

        from api_service.services.omnigent_execution_plan_service import (
            _workflow_payload,
            json_artifact_digest,
        )
        from api_service.services.omnigent_policies import (
            OmnigentPolicyService,
            PolicyConflict,
            PolicyNotFound,
        )
        from api_service.services.profile_execution_selection import (
            profile_execution_selection,
        )

        policy_service = OmnigentPolicyService(self._session)
        policy_digest = admitted_policy_digest
        if policy_digest is None:
            snapshot = initial_parameters.get("agentProfileSnapshot") or {}
            try:
                policy_snapshot = await policy_service.resolve_runtime_snapshot(
                    str(snapshot.get("launchPolicyRef") or "")
                )
            except (PolicyConflict, PolicyNotFound):
                # Compilation reports why this authority is not ready.
                return None
            policy_digest = json_artifact_digest(policy_snapshot)
        from moonmind.runtime_intent import provider_profile_ref_from_mapping

        def profile_inputs(profile):
            return {name: getattr(profile, name, None) for name in (
                "profile_id", "runtime_id", "provider_id", "default_model",
                "default_effort", "default_model_tier", "model_tiers", "execution_configuration",
            )}

        profiles = {provider_profile.profile_id: profile_inputs(provider_profile)}
        for step in _workflow_payload(initial_parameters).get("steps") or []:
            if not isinstance(step, Mapping):
                continue
            profile_ref = provider_profile_ref_from_mapping(step.get("runtime") or {}) or provider_profile_ref_from_mapping(step)
            if profile_ref and profile_ref not in profiles:
                selected = await load_own_profile(self._session, profile_ref)
                if selected is None:
                    return None
                try:
                    selection = await profile_execution_selection(self._session, selected, None)
                    step_policy = await policy_service.resolve_runtime_snapshot(
                        str(selection.get("launchPolicyRef") or "")
                    )
                except (HTTPException, PolicyConflict, PolicyNotFound):
                    # The compiler reports unavailable step authority; never
                    # reuse a cached plan whose current selection is unknown.
                    return None
                profiles[profile_ref] = {
                    **profile_inputs(selected),
                    "resolvedExecutionConfiguration": {
                        key: selection[key] for key in ("profileId", "version", "digest", "launchPolicyRef")
                    },
                    "policySnapshotDigest": json_artifact_digest(step_policy),
                }
        return json_artifact_digest(
            {
                "initialParameters": {
                    key: value
                    for key, value in initial_parameters.items()
                    if key not in {"omnigentExecutionPlan", "resolvedSkillsetRef", "omnigentStepExecutionPlans"}
                },
                "runtimeProviderTarget": target.get("runtimeProviderTarget"),
                "taskInputSnapshotDigest": binding.task_input_snapshot_digest,
                "providerProfiles": profiles,
                "policySnapshotDigest": policy_digest,
            }
        )

    async def _record_repository_plan_inputs(
        self,
        target: dict[str, Any],
        plan: PersistedOmnigentExecutionPlan,
        provider_profile: ManagedAgentProviderProfile,
    ) -> None:
        """Bind the comparison to the exact published plan, including on creation."""
        target.pop(_REPOSITORY_PLAN_INPUTS, None)
        payload = plan.envelope.payload
        if not (getattr(payload, "resolvedTools", None) or {}).get("repositoryAccess"):
            return
        if (
            payload.admissionAuthority is None
            or payload.admissionAuthority.admissionMode != "ordinary"
            or not payload.policySnapshotDigest
        ):
            return
        digest = await self._schedule_plan_inputs_digest(
            target=target,
            initial_parameters=target["initialParameters"],
            provider_profile=provider_profile,
            binding=plan.binding,
            admitted_policy_digest=payload.policySnapshotDigest,
        )
        if digest is not None:
            target[_REPOSITORY_PLAN_INPUTS] = {
                "planRef": plan.binding.plan_ref,
                "inputsDigest": digest,
            }

    async def _scheduled_task_provenance(self, binding: Any) -> str:
        """Return the saved creator for accounting, without granting read access."""

        from api_service.services.omnigent_execution_plan_service import (
            frozen_task_input_provenance,
        )

        try:
            return await frozen_task_input_provenance(self._session, binding)
        except ValueError as exc:
            raise RecurringWorkflowValidationError(f"scheduled {exc}") from exc

    async def _compile_scheduled_plan(
        self,
        *,
        workflow_id: str,
        principal: str,
        snapshot: Mapping[str, Any],
        provider_profile: Any,
        initial_parameters: Mapping[str, Any],
        binding: Any,
    ) -> Any:
        """Compile a schedule's frozen inputs through the plan owner."""

        from api_service.services.omnigent_execution_plan_service import (
            compile_frozen_execution_plan,
        )

        return await compile_frozen_execution_plan(
            db_session=self._session,
            artifact_service=self._artifact_service,
            workflow_id=workflow_id,
            principal=principal,
            snapshot=snapshot,
            provider_profile=provider_profile,
            initial_parameters=initial_parameters,
            binding=binding,
            access=await frozen_execution_artifact_access(
                self._session, binding, workflow_id=workflow_id
            ),
            refresh_step_selections=True,
        )

    async def _provider_wait_reason(self, profile_ref: str | None, owner: str) -> str | None:
        from api_service.services.provider_profile_readiness import (
            provider_profile_launch_ready,
            provider_profile_readiness_reason,
        )
        from api_service.services.provider_profile_service import managed_secret_statuses_by_owner

        profile = await load_own_profile(self._session, profile_ref) if profile_ref else None
        if profile is None:
            return "observation_unavailable"
        statuses = await managed_secret_statuses_by_owner(session=self._session, rows=[profile])
        ready = provider_profile_launch_ready(profile, managed_secret_statuses=statuses.get(owner, {}))
        # The readiness reason describes the latest observation, not launch
        # authority. A stale unavailable/quota/capacity probe may remain on
        # an API-key profile indefinitely; the provider manager still owns
        # transient cooldown and capacity admission after this check.
        if ready:
            return None
        return provider_profile_readiness_reason(profile, launch_ready=False)

    async def _scheduled_provider_readiness(
        self, *, definition_id: UUID, scheduled_for: datetime,
        parameters: Mapping[str, Any],
    ) -> str | None:
        """Check the admitted profile before the occurrence plans or claims work.

        Native Temporal schedules retain their cadence and overlap policy; each
        deferred tick closes before an agent or issue claim starts. Only one
        history row per waiting episode is maintained under the schedule lock.
        """
        definition = await self._lock_definition_for_update(definition_id)
        owner = await current_owner_id()
        if definition.owner_id != owner:
            raise RecurringWorkflowAuthorizationError("Scheduled occurrence owner unavailable")
        scheduled_for = _coerce_utc(scheduled_for)
        # Run Now records its exact timestamp before the Temporal trigger RPC.
        # Preserve explicit manual launch semantics even if the schedule is paused.
        manual = await self._session.scalar(select(RecurringWorkflowRun.id).where(
            RecurringWorkflowRun.definition_id == definition_id,
            RecurringWorkflowRun.scheduled_for == scheduled_for,
            RecurringWorkflowRun.trigger == RecurringWorkflowRunTrigger.MANUAL,
        ))
        if manual is not None:
            return None
        if not definition.enabled:
            return "schedule_paused"

        profile_ref = _selected_schedule_provider_profile(parameters)
        if not profile_ref and not parameters.get("omnigentExecutionPlan"):
            return None  # native tools have no provider dependency
        current_parameters = (definition.target or {}).get("initialParameters") or {}
        if _selected_schedule_provider_profile(current_parameters) != profile_ref:
            return "schedule_profile_changed"

        previous = dict(definition.provider_readiness_wait or {})
        same_profile = previous.get("profileId") == profile_ref
        if same_profile and previous.get("lastOccurrence"):
            if datetime.fromisoformat(previous["lastOccurrence"]) >= scheduled_for:
                # A response-loss retry of a deferred occurrence cannot use a
                # newly reconnected profile to launch stale implementation work.
                return str(previous["reason"])

        reason = await self._provider_wait_reason(profile_ref, owner)
        if reason is None:
            if previous.get("waiting"):
                definition.provider_readiness_wait = {
                    **previous, "waiting": False, "recoveredAt": scheduled_for.isoformat(),
                }
                definition.last_dispatch_status = RecurringWorkflowRunOutcome.ENQUEUED.value
                definition.last_dispatch_error = None
                logger.info("Schedule %s recovered provider readiness", definition.id)
            return None

        waiting = same_profile and previous.get("waiting")
        now = datetime.now(UTC)
        if waiting:
            count = int(previous["count"]) + 1
            row = await self._session.get(RecurringWorkflowRun, UUID(previous["historyId"]))
            since = previous["since"]
        else:
            count = 1
            since = scheduled_for.isoformat()
            row = RecurringWorkflowRun(id=uuid4(), definition_id=definition_id,
                scheduled_for=scheduled_for, trigger=RecurringWorkflowRunTrigger.SCHEDULE,
                outcome=RecurringWorkflowRunOutcome.SKIPPED, dispatch_attempts=0,
                created_at=now, terminal_observed_at=now)
            self._session.add(row)
            logger.info("Schedule %s waiting on provider readiness: %s", definition.id, reason)
        if row is None:
            raise RecurringWorkflowValidationError("Schedule readiness history is missing")
        row.message = f"Provider readiness deferred {count} occurrence(s): {reason}."
        row.updated_at = now
        definition.provider_readiness_wait = {
            "profileId": profile_ref, "waiting": True, "since": since,
            "lastOccurrence": scheduled_for.isoformat(), "count": count,
            "reason": reason, "historyId": str(row.id),
        }
        definition.last_scheduled_for = scheduled_for
        definition.last_dispatch_status = "deferred"
        definition.last_dispatch_error = reason
        return reason

    async def admit_occurrence_execution_plan(
        self,
        *,
        workflow_id: str,
        initial_parameters: Mapping[str, Any],
        scheduled_for: datetime | None = None,
    ) -> dict[str, Any]:
        """Admit one scheduled occurrence against the installed runtime.

        Temporal starts occurrences directly from the schedule action, whose
        stored plan records the images installed when the schedule was last
        planned. A fresh occurrence compiles the same frozen inputs through the
        plan owner. The schedule definition and its action are not rewritten,
        and attempts that already started keep the plan they recorded.
        """

        from temporalio import activity

        from api_service.services.omnigent_execution_plan_service import (
            readmit_frozen_execution_plan,
        )
        from moonmind.omnigent.harness_platform.materializers import (
            ProviderConfigurationHandoffUnavailable,
        )
        from moonmind.workflows.temporal.artifacts import (
            ExecutionRef,
            TemporalArtifactAuthorizationError,
            TemporalArtifactBytesMissingError,
            TemporalArtifactNotFoundError,
            TemporalArtifactRepository,
            TemporalArtifactService,
        )
        from moonmind.workflows.temporal.schedule_mapping import scheduled_definition_id

        try:
            scheduled_parameters = None
            if activity.in_activity() and scheduled_definition_id(workflow_id):
                info = activity.info()
                artifacts = self._artifact_service or TemporalArtifactService(TemporalArtifactRepository(self._session))
                original = await artifacts.readmit_scheduled_inputs(
                    artifact_ids=None,
                    execution=ExecutionRef(namespace=info.namespace, workflow_id=workflow_id,
                                           run_id=info.workflow_run_id, link_type="input.execution_plan"),
                )
                if isinstance(original, Mapping):
                    scheduled_parameters = original.get("initial_parameters")
            if scheduled_for is not None and scheduled_definition_id(workflow_id):
                if not isinstance(scheduled_parameters, Mapping):
                    raise RecurringWorkflowValidationError("Scheduled readiness input authority is unavailable")
                reason = await self._scheduled_provider_readiness(
                    definition_id=scheduled_definition_id(workflow_id), scheduled_for=scheduled_for,
                    parameters=scheduled_parameters,
                )
                if reason is not None:
                    return {"disposition": "deferred", "reason": reason}
                # The lock serializes the occurrence decision, not plan compilation.
                await self._session.commit()
            if initial_parameters.get("assessmentScope") is not None:
                from api_service.services.assessment_authorizations import admit_assessment_occurrence, canonical_assessment_scope
                from moonmind.security.workload_profiles import AdmittedAssessmentScope

                scope = (AdmittedAssessmentScope.model_validate(scheduled_parameters.get("assessmentScope"))
                         if scheduled_parameters is not None else
                         await canonical_assessment_scope(self._session, workflow_id))
                if scope != AdmittedAssessmentScope.model_validate(initial_parameters["assessmentScope"]):
                    raise RecurringWorkflowValidationError("scheduled assessment differs from its original authority")
                await admit_assessment_occurrence(self._session, workflow_id=workflow_id, scheduled_parameters=scheduled_parameters)
            elif scheduled_parameters is not None and scheduled_parameters.get("assessmentScope") is not None:
                raise RecurringWorkflowValidationError("scheduled assessment cannot discard its original authority")
            from api_service.services.assessment_model_delivery import (
                require_execution_model_delivery,
            )
            from moonmind.workflows.executions.execution_contract import (
                workflow_payload_from_parameters,
                workflow_requires_agent,
            )

            # A continuation cannot discard the original schedule's processing
            # constraints. Check before recorded-plan fallback, which otherwise
            # defers compilation failures to launch-time admission.
            processing_parameters = dict(initial_parameters)
            if scheduled_parameters is not None:
                processing_parameters["assessmentProject"] = scheduled_parameters.get(
                    "assessmentProject"
                )
            snapshot = initial_parameters.get("agentProfileSnapshot") or {}
            require_execution_model_delivery(
                processing_parameters, profile_ref=snapshot.get("providerProfileRef")
            )
            if not initial_parameters.get(
                "omnigentExecutionPlan"
            ) and (scheduled_for is not None or not workflow_requires_agent(
                workflow_payload_from_parameters(initial_parameters), initial_parameters
            )):
                return {
                    "disposition": "recorded",
                    "reason": "Occurrence retains its existing startup authority.",
                }
            return await readmit_frozen_execution_plan(
                db_session=self._session,
                artifact_service=self._artifact_service,
                workflow_id=workflow_id,
                initial_parameters=initial_parameters,
                subject="Scheduled occurrence",
            )
        except TemporalArtifactNotFoundError:
            raise RecurringWorkflowValidationError(
                "scheduled input authority is unavailable"
            ) from None
        except TemporalArtifactBytesMissingError as exc:
            # Storage confirmed the object is gone and the schedule's database
            # copy could not put it back, so no retry and no recorded plan can
            # start this occurrence. The failure names the input and the way out.
            raise TemporalArtifactBytesMissingError(
                exc.artifact_id,
                operation=exc.operation,
                message=(
                    f"scheduled input {exc.artifact_id} is missing from artifact "
                    "storage and the schedule holds no copy of it, so this "
                    "schedule cannot start runs; recreate the schedule to save "
                    "new inputs"
                ),
            ) from exc.__cause__
        except TemporalArtifactAuthorizationError as exc:
            # The shared model admission owner supplies a bounded policy reason.
            raise RecurringWorkflowValidationError(str(exc)) from None
        except (
            RecurringWorkflowValidationError,
            ProviderConfigurationHandoffUnavailable,
        ):
            # A process HOME refusal keeps its own cause and guidance.
            raise
        except ValueError as exc:
            raise RecurringWorkflowValidationError(
                "scheduled Omnigent execution-plan authority is invalid"
            ) from exc

    async def _refresh_omnigent_execution_plan_target(
        self,
        definition: RecurringWorkflowDefinition,
        *,
        target: dict[str, Any],
        initial_parameters: dict[str, Any],
    ) -> bool:
        """Check current authority before publishing a replacement schedule plan."""

        previous_target = definition.target

        from moonmind.omnigent.settings import omnigent_requires_certification
        from moonmind.schemas.agent_runtime_models import OmnigentExecutionPlanBinding

        try:
            current_binding = OmnigentExecutionPlanBinding.model_validate(
                initial_parameters["omnigentExecutionPlan"]
            )
        except Exception as exc:
            raise RecurringWorkflowValidationError(
                "scheduled Omnigent execution-plan authority is invalid"
            ) from exc
        snapshot = target.get("agentProfileSnapshot")
        if not isinstance(snapshot, Mapping):
            raise RecurringWorkflowValidationError(
                "scheduled Omnigent Agent Profile snapshot is unavailable"
            )
        provider_profile_ref = str(snapshot.get("providerProfileRef") or "").strip()
        provider_profile = await load_own_profile(self._session, provider_profile_ref)
        if provider_profile is None:
            raise RecurringWorkflowValidationError(
                "scheduled Omnigent Provider Profile is unavailable"
            )
        # Single-user (#4351): execution-plan refresh is bound to the
        # schedule's frozen snapshot, not a present-day user row.
        actor = None
        if initial_parameters.get("agentProfileSnapshot") != snapshot:
            raise RecurringWorkflowValidationError(
                "scheduled Agent Profile snapshot identities conflict"
            )
        principal = await self._scheduled_task_provenance(current_binding)
        initial_parameters = await refresh_schedule_deployment_snapshot(
            self._session,
            parameters=initial_parameters,
            consumer_id=str(definition.id),
            user=actor,
        )
        snapshot = initial_parameters["agentProfileSnapshot"]
        inputs_digest = await self._schedule_plan_inputs_digest(
            target=target,
            initial_parameters=initial_parameters,
            provider_profile=provider_profile,
            binding=current_binding,
        )
        workflow_id = f"mm-schedule:{definition.id}"
        try:
            if inputs_digest is not None and not omnigent_requires_certification():
                if target.get(_REPOSITORY_PLAN_INPUTS) == {
                    "planRef": current_binding.plan_ref,
                    "inputsDigest": inputs_digest,
                }:
                    if await scheduled_repository_plan_current(
                        db_session=self._session,
                        artifact_service=self._artifact_service,
                        workflow_id=workflow_id,
                        principal=principal,
                        initial_parameters=initial_parameters,
                        binding=current_binding,
                    ):
                        return False
                elif _SCHEDULE_PLAN_INPUTS.get(str(definition.id)) == (
                    current_binding.plan_ref,
                    inputs_digest,
                ):
                    return False
            persisted_plan = await self._compile_scheduled_plan(
                workflow_id=workflow_id,
                principal=principal,
                snapshot=snapshot,
                provider_profile=provider_profile,
                initial_parameters=initial_parameters,
                binding=current_binding,
            )
        except Exception as exc:
            raise RecurringWorkflowValidationError(
                f"could not refresh scheduled Omnigent authority: {exc}"
            ) from exc
        # Strict evidence can expire. Repository grants must be checked even
        # when the process and all authored inputs are unchanged.
        compiled_payload = persisted_plan.envelope.payload
        admission = getattr(compiled_payload, "admissionAuthority", None)
        if (
            inputs_digest is None
            or getattr(admission, "admissionMode", None) == "strict"
            or (getattr(compiled_payload, "resolvedTools", None) or {}).get(
                "repositoryAccess"
            )
        ):
            _SCHEDULE_PLAN_INPUTS.pop(str(definition.id), None)
        else:
            _SCHEDULE_PLAN_INPUTS[str(definition.id)] = (
                persisted_plan.binding.plan_ref,
                inputs_digest,
            )
        # MoonLadderStudios/MoonMind#3833: a changed installed target is
        # adopted as a schedule revision below, never refused or recreated.
        recorded_target = target.get("runtimeProviderTarget")
        current_target_payload = getattr(
            persisted_plan, "runtime_provider_rollout", None
        )
        current_target_payload = (
            dict(current_target_payload) if current_target_payload else None
        )

        if (
            persisted_plan.binding == current_binding
            and recorded_target == current_target_payload
        ):
            return False

        # Fence mutable profile/policy authority through publication of the
        # desired database revision; artifact compilation shares this transaction.
        if snapshot.get("document", {}).get("schemaVersion") == "moonmind.omnigent-agent-profile.v2":
            from api_service.services.omnigent_policies import OmnigentPolicyService

            profile = await self._session.scalar(
                select(OmnigentAgentProfile)
                .where(OmnigentAgentProfile.profile_id == snapshot["profileId"])
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            if (
                profile is None
                or profile.state != "active"
                or profile.active_version != snapshot["version"]
            ):
                raise RecurringWorkflowConflictError(
                    "Agent Profile changed during deployment refresh; retry from current authority"
                )
            policy_id, policy_version = snapshot["launchPolicyRef"].rsplit("@", 1)
            policy = await self._session.scalar(
                select(OmnigentPolicyVersion)
                .where(
                    OmnigentPolicyVersion.policy_id == policy_id,
                    OmnigentPolicyVersion.version == int(policy_version),
                )
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            if policy is None:
                raise RecurringWorkflowConflictError(
                    "launch policy disappeared during deployment refresh"
                )
            await OmnigentPolicyService(self._session).resolve_runtime_snapshot(
                snapshot["launchPolicyRef"]
            )

        from moonmind.omnigent.deployment_identity import (
            assert_plan_matches_deployed_runtime,
        )

        await assert_plan_matches_deployed_runtime(persisted_plan.envelope.payload)
        if snapshot != previous_target.get("agentProfileSnapshot"):
            await self._advance_schedule_usage(
                definition,
                previous=previous_target.get("agentProfileSnapshot"),
                snapshot=snapshot,
            )

        if current_target_payload is not None:
            target["runtimeProviderTarget"] = current_target_payload
        target.pop(_RETIRED_SCHEDULE_TARGET_POLICY_KEY, None)
        initial_parameters.update(persisted_plan.execution_parameters)
        target["initialParameters"] = initial_parameters
        target["agentProfileSnapshot"] = dict(snapshot)
        if "agentProfile" in initial_parameters:
            target["agentProfile"] = dict(initial_parameters["agentProfile"])
        target["omnigentAuthorityArtifactRefs"] = [
            current_binding.task_input_snapshot_ref,
            *persisted_plan.artifact_refs,
        ]
        await self._record_repository_plan_inputs(
            target, persisted_plan, provider_profile
        )
        definition.input_artifact_root_id = await self._retain_target_artifacts(
            target,
            definition_id=definition.id,
        )
        definition.target = target
        definition.updated_at = datetime.now(UTC)
        definition.version = int(definition.version or 0) + 1
        await self._session.flush()
        return True

    async def _advance_schedule_usage(
        self,
        definition: RecurringWorkflowDefinition,
        *,
        previous: Any,
        snapshot: Mapping[str, Any],
    ) -> None:
        """Move a schedule's durable usage with its admitted revision."""

        usage = await self._session.scalar(
            select(OmnigentAgentProfileUsage).where(
                OmnigentAgentProfileUsage.consumer_type == "schedule",
                OmnigentAgentProfileUsage.consumer_id == str(definition.id),
            )
        )
        if usage is None or usage.effective_snapshot != previous:
            raise RecurringWorkflowValidationError(
                "scheduled Agent Profile usage changed during deployment refresh"
            )
        usage.version = snapshot["version"]
        usage.digest = snapshot["digest"]
        usage.effective_snapshot = dict(snapshot)

    async def refresh_managed_bootstrap_schedules(
        self, limit: int = 500
    ) -> ManagedScheduleRefresh:
        """Refresh scheduled actions after a managed bootstrap policy cutover.

        Individual schedule failures are contained so one broken definition
        cannot block the others, startup reconciliation, or a deployment
        update. Each failure is returned with its reason; the API's bootstrap
        reconciliation retries it on its next pass.
        """

        batch_size = max(1, int(limit))
        async def definition_ids():
            last_definition_id: UUID | None = None
            while True:
                statement = select(RecurringWorkflowDefinition.id).where(
                    RecurringWorkflowDefinition.temporal_schedule_id.is_not(None),
                )
                if last_definition_id is not None:
                    statement = statement.where(
                        RecurringWorkflowDefinition.id > last_definition_id
                    )
                batch = list(
                    (
                        await self._session.execute(
                            statement.order_by(RecurringWorkflowDefinition.id).limit(
                                batch_size
                            )
                        )
                    ).scalars()
                )
                if not batch:
                    break
                for definition_id in batch:
                    yield definition_id
                last_definition_id = batch[-1]
                if len(batch) < batch_size:
                    break

        refreshed = 0
        failed: list[str] = []
        async for definition_id in definition_ids():
            try:
                definition = await self._lock_definition_for_update(definition_id)
                if await self._retain_frozen_schedule_skill_inputs(definition):
                    # Retaining admitted bytes must survive a deferred refresh
                    # of present-day launch authority, including disabled work.
                    await self._session.commit()
                    definition = await self._lock_definition_for_update(definition_id)
                # Before the refresh reads them: put back inputs storage lost.
                if await self._keep_saved_inputs(definition):
                    # Copies of the revision already saved must survive a
                    # refresh that cannot re-plan the schedule today.
                    await self._session.commit()
                    definition = await self._lock_definition_for_update(definition_id)
                # The refresh re-admits the schedule's own provider profile.
                with acting_owner(definition.owner_id):
                    changed = await self._refresh_managed_bootstrap_target(definition)
                if changed:
                    await self._keep_saved_inputs(definition)
                # Release the definition and verified artifact locks before the
                # next schedule, even when there is no new revision to dispatch.
                await self._session.commit()
                if not changed:
                    continue
                # Existing reconciliation repairs uncertain post-commit dispatch.
                async with self._dispatch_committed_definition(
                    definition.id, definition.version
                ) as current:
                    if current is not None:
                        await self._ensure_schedule_action_current(current)
                refreshed += 1
            except Exception as exc:
                await self._session.rollback()
                # The caller may be a release updater whose container is gone
                # by the time an operator looks, so carry the reason with the
                # identifier instead of leaving it only in this log line.
                from moonmind.utils.logging import redact_sensitive_text

                failed.append(
                    f"{definition_id}: {redact_sensitive_text(str(exc))[:500]}"
                )
                logger.warning(
                    "Failed to refresh managed bootstrap schedule %s: %s",
                    definition_id,
                    exc,
                )
        return ManagedScheduleRefresh(refreshed=refreshed, failures=tuple(failed))

    async def _validate_model_selection_submission(
        self,
        target: Mapping[str, Any],
        *,
        access: ArtifactAccessContext,
        saved_target: Mapping[str, Any] | None = None,
        assessment_project: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        input_artifacts: dict[str, Any] = {}

        async def read_input_artifact(ref: str) -> Any:
            from moonmind.workflows.temporal.artifacts import (
                ArtifactTransactionOwnership,
                TemporalArtifactRepository,
                TemporalArtifactService,
            )

            service = self._artifact_service or TemporalArtifactService(
                TemporalArtifactRepository(self._session),
                transaction_ownership=ArtifactTransactionOwnership.CALLER,
            )
            try:
                _artifact, body = await service.read(
                    artifact_id=ref.removeprefix("artifact://").removeprefix("input/"),
                    access=access,
                )
                import json

                decoded = json.loads(body.decode("utf-8"))
                input_artifacts[ref] = decoded
                return decoded
            except Exception as exc:
                raise RecurringWorkflowValidationError(
                    f"Cannot validate model selection in input artifact {ref}: {exc}"
                ) from exc

        try:
            await validate_model_selection_submission(
                target,
                saved_payload=saved_target,
                read_input_artifact=read_input_artifact,
                field_name="target",
                validate_input_artifact=lambda artifact: (
                    validate_assessment_project_input_artifact(artifact, assessment_project)
                ),
            )
        except RuntimeIntentValidationError as exc:
            raise RecurringWorkflowValidationError(str(exc)) from exc
        return input_artifacts

    async def _admit_target_inputs(
        self,
        target: Mapping[str, Any],
        *,
        actor: OperatorAdmission | None,
        saved_target: Mapping[str, Any] | None = None,
        assessment_already_admitted: bool = False,
    ) -> dict[str, Any]:
        """Freeze authored assessment defaults before storage or compilation.

        Target replacement is admission; schedule-only edits and dispatch use
        the already frozen target and never resolve current Settings defaults.
        """
        from fastapi import HTTPException

        from moonmind.workflows.executions.execution_contract import (
            merge_workflow_input,
            snapshot_workflow_from_artifact_payload,
            workflow_payload_from_parameters,
        )

        normalized = _normalize_target(_json_object(target, field_name="target"))
        parameters = normalized["initialParameters"]
        from moonmind.workflows.skills.github_dispatch import admit_schedule_dispatch

        try:
            await admit_schedule_dispatch(self._session, actor=actor, parameters=parameters)
        except ValueError as exc:
            raise RecurringWorkflowValidationError(str(exc)) from exc
        from api_service.services.assessment_engagements import (
            AUTHORITY_KEYS,
            admit_assessment_parameters,
            validate_retained_assessment,
        )

        has_assessment = any(
            parameters.get(key) is not None for key in AUTHORITY_KEYS
        )
        saved_parameters = (
            saved_target.get("initialParameters", saved_target.get("initial_parameters"))
            if isinstance(saved_target, Mapping)
            else None
        )
        if not has_assessment and isinstance(saved_parameters, Mapping) and any(
            saved_parameters.get(key) is not None for key in AUTHORITY_KEYS
        ):
            raise RecurringWorkflowValidationError(
                "Review the changed assessment with a saved authorization; "
                "retained assessment authority cannot be removed."
            )
        if has_assessment:
            retained = bool(
                saved_target is not None
                and normalized == _normalize_target(dict(saved_target))
            )
            try:
                if assessment_already_admitted or retained:
                    await validate_retained_assessment(
                        parameters, session=self._session
                    )
                else:
                    await admit_assessment_parameters(
                        parameters,
                        session=self._session,
                        user=actor,
                        access=(
                            ArtifactAccessContext.for_operator(actor)
                            if actor is not None
                            else ArtifactAccessContext.for_service("system")
                        ),
                        # Use the same complete direct-request parser as
                        # preview. Title, failure policy and retained inputs
                        # must not disappear at the schedule boundary.
                        plan_overrides=normalized,
                    )
            except HTTPException as exc:
                message = (
                    exc.detail.get("message", "Assessment admission denied")
                    if isinstance(exc.detail, dict)
                    else str(exc.detail)
                )
                raise RecurringWorkflowValidationError(message) from exc
        access = (
            ArtifactAccessContext.for_operator(actor)
            if actor is not None
            else ArtifactAccessContext.for_service("system")
        )
        snapshot = await validate_assessment_project_parameter(
            parameters,
            session=self._session,
            access=access,
            principal=actor.owner_id if actor is not None else "system",
        )
        input_artifacts = await self._validate_model_selection_submission(
            target,
            access=access,
            saved_target=saved_target,
            assessment_project=snapshot,
        )
        if "assessmentProject" in parameters:
            parameters["assessmentProject"] = snapshot
            artifact = input_artifacts.get(normalized.get("inputArtifactRef"))
            if isinstance(artifact, Mapping):
                _source, artifact_workflow = snapshot_workflow_from_artifact_payload(
                    artifact
                )
                if artifact_workflow:
                    key = (
                        "workflow"
                        if "workflow" in parameters or "task" not in parameters
                        else "task"
                    )
                    # Freeze effective inputs without changing the retained source.
                    parameters[key] = merge_workflow_input(
                        artifact_workflow, workflow_payload_from_parameters(parameters)
                    )
            apply_assessment_project_parameter_defaults(parameters, snapshot)
        return normalized

    async def review_assessment_target(
        self,
        target: Mapping[str, Any],
        *,
        authorization_ref: str,
        actor: OperatorAdmission | None,
    ) -> dict[str, Any]:
        """Return the proposal a replacement ``target`` has to be reviewed with.

        It is compiled from the same normalized target as
        ``_admit_target_inputs``, so a review of this proposal admits that
        target and no other.
        """
        from api_service.services.assessment_engagements import (
            compile_admission_proposal,
        )

        normalized = _normalize_target(_json_object(target, field_name="target"))
        return await compile_admission_proposal(
            normalized["initialParameters"],
            authorization_ref,
            session=self._session,
            user=actor,
            access=(
                ArtifactAccessContext.for_operator(actor)
                if actor is not None
                else ArtifactAccessContext.for_service("system")
            ),
            plan_overrides=normalized,
        )

    async def _admit_omnigent_schedule_target(
        self,
        *,
        definition_id: UUID,
        target: Mapping[str, Any],
        agent_profile_selection: Mapping[str, Any] | None,
        actor: OperatorAdmission | None,
        require_actor: bool = True,
        advanced_from: Mapping[str, Any] | None = None,
        replace_agent_selection: bool = False,
        capture_recorded: bool = False,
    ) -> dict[str, Any] | None:
        """Compile the execution plan an Omnigent schedule target launches with.

        Creation, target edits and the deployment refresh of stored plan-less
        definitions share this one admission owner
        (MoonLadderStudios/MoonMind#3935). Returns the admitted target, or
        None when the target selects another runtime or already carries
        launch authority. A supplied snapshot must match durable usage, or,
        when the deployment refresh advanced it, ``advanced_from`` must.
        ``replace_agent_selection`` marks an edit that reselected the agent: a
        changed Provider Profile moves the definition's existing usage to its
        newly selected snapshot, and a kept snapshot's own model does not
        outrank the model the edit resolved. ``capture_recorded`` marks capture
        settings the saved definition already held: those without an effect are
        dropped from the plan instead of blocking it.
        """

        initial_parameters = dict(target.get("initialParameters") or {})
        authored_profile = resolve_launch_target_profile_selection(target)
        task = initial_parameters.get("workflow") or initial_parameters.get("task")
        if (
            isinstance(task, Mapping)
            and not workflow_requires_agent(task, initial_parameters)
            and agent_profile_selection is None
            and initial_parameters.get("agentProfile") is None
            and initial_parameters.get("agentProfileSnapshot") is None
            and initial_parameters.get("omnigentExecutionPlan") is None
        ):
            from api_service.services.omnigent_execution_plan_service import (
                _enabled_merge_automation,
            )

            # Native tools use the installed worker without an agent plan.
            # Finishing still needs admitted authority, even for review_only.
            if not _enabled_merge_automation(initial_parameters):
                return None
        # An omitted runtime that defaults to Omnigent is admitted like an
        # explicit one. Otherwise the schedule would launch plan-less work
        # into the retained session supervisor.
        defaults_to_omnigent = (
            not authored_profile.runtime_ids
            and resolve_runtime_target_selection(
                surface=AuthoringSurface.schedule,
                workflow_settings=settings.workflow,
                record_metrics=False,
            ).runtime_id
            == "omnigent"
        )
        selects_omnigent = (
            "omnigent" in authored_profile.runtime_ids or defaults_to_omnigent
        )
        retained_snapshot = None
        # A present but empty snapshot is invalid authority, not an absent one.
        has_snapshot = initial_parameters.get("agentProfileSnapshot") is not None
        if (
            selects_omnigent
            and agent_profile_selection is None
            and has_snapshot
            and not initial_parameters.get("omnigentExecutionPlan")
        ):
            supplied_snapshot = initial_parameters["agentProfileSnapshot"]
            verified = supplied_snapshot if advanced_from is None else advanced_from
            usage = await self._session.scalar(
                select(OmnigentAgentProfileUsage).where(
                    OmnigentAgentProfileUsage.consumer_type == "schedule",
                    OmnigentAgentProfileUsage.consumer_id == str(definition_id),
                )
            )
            if (
                not isinstance(supplied_snapshot, Mapping)
                or usage is None
                or usage.profile_id != verified.get("profileId")
                or usage.version != verified.get("version")
                or usage.digest != verified.get("digest")
                or usage.effective_snapshot != verified
            ):
                raise RecurringWorkflowValidationError(
                    "an unverified Agent Profile snapshot without an execution "
                    "plan cannot authorize a schedule; submit an agentProfile "
                    "selection for new launch authority"
                )
            # A retained definition already owns this exact frozen authority.
            # Derive its missing plan without reselecting present-day defaults
            # or accepting authored changes to the server-owned snapshot.
            retained_snapshot = copy.deepcopy(dict(supplied_snapshot))
        needs_profile_snapshot = (
            selects_omnigent
            and not has_snapshot
            and not initial_parameters.get("omnigentExecutionPlan")
        )
        if (
            agent_profile_selection is None
            and not needs_profile_snapshot
            and retained_snapshot is None
        ):
            return None
        if require_actor and actor is None:
            raise RecurringWorkflowValidationError(
                "an authenticated actor is required for agent profile selection"
            )
        if capture_recorded:
            capture = {
                "authored_capture": supported_capture_settings(
                    _requested_capture(target)
                ),
                "recorded_overrides": True,
            }
        else:
            capture = {
                "authored_capture": authored_capture_settings(initial_parameters)
            }
            if retained_snapshot is not None:
                raise RecurringWorkflowValidationError(_CAPTURE_IS_ADMITTED)
        if agent_profile_selection is not None:
            snapshot = await resolve_agent_profile_snapshot(
                self._session, selection=agent_profile_selection,
                consumer_type="schedule", consumer_id=str(definition_id), user=actor,
                **capture,
            )
        elif retained_snapshot is not None:
            snapshot = retained_snapshot
        else:
            # Replacement needs a usage row to move; a definition that never
            # held one (a direct schedule moving to Omnigent) records its first.
            replaces_usage = (
                replace_agent_selection
                and await self._session.scalar(
                    select(OmnigentAgentProfileUsage.id).where(
                        OmnigentAgentProfileUsage.consumer_type == "schedule",
                        OmnigentAgentProfileUsage.consumer_id == str(definition_id),
                    )
                )
                is not None
            )
            snapshot = await resolve_default_agent_profile_snapshot(
                self._session,
                provider_profile_ref=authored_profile.profile_id,
                launch_policy_ref=(initial_parameters.get("omnigent") or {}).get("launchPolicyRef"),
                consumer_type="schedule", consumer_id=str(definition_id), user=actor,
                **capture,
                **({"replace_existing_usage": True} if replaces_usage else {}),
            )
        initial_parameters = dict(target.get("initialParameters") or {})
        if defaults_to_omnigent:
            initial_parameters["targetRuntime"] = "omnigent"
        selected = {
            field: initial_parameters[field]
            for field in ("model", "effort")
            if field in initial_parameters
        }
        initial_parameters = compile_agent_profile_snapshot_parameters(
            initial_parameters,
            snapshot=snapshot,
        )
        if replace_agent_selection and retained_snapshot is not None:
            # Compilation copies the snapshot's own model over the pair the
            # edit just resolved, and the plan launches whichever is recorded.
            initial_parameters.update(selected)
        target_runtime = str(
            initial_parameters.get("targetRuntime") or ""
        ).strip().lower()
        if target_runtime != "omnigent":
            raise RecurringWorkflowValidationError(
                "agent profile schedules require targetRuntime='omnigent'"
            )
        from api_service.services.omnigent_execution_plan_service import (
            compile_and_persist_execution_plan,
            persist_json_artifact,
        )
        from moonmind.omnigent.harness_platform.stores import SessionExecutionPlanStore
        from moonmind.workflows.temporal.artifacts import (
            ArtifactTransactionOwnership,
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        provider_profile = await load_own_profile(
            self._session, str(snapshot["providerProfileRef"])
        )
        if provider_profile is None:
            raise RecurringWorkflowValidationError(
                "selected Provider Profile disappeared before plan compilation"
            )
        if needs_profile_snapshot and agent_profile_selection is None:
            from api_service.services.provider_account_usage_collection import (
                refresh_schedule_model_catalog,
            )
            from moonmind.workflows.executions.model_resolver import (
                resolve_recorded_selection,
            )

            authored_parameters = target.get("initialParameters") or {}
            if "modelTierResolution" not in authored_parameters:
                # The direct schedule API defers model resolution to admission.
                await refresh_schedule_model_catalog(
                    self._session, provider_profile, authored_parameters
                )
            resolved = resolve_recorded_selection(
                authored_parameters,
                profile=provider_profile,
                workflow_settings=settings.workflow,
            )
            initial_parameters.update(
                model=resolved.model,
                effort=resolved.effort,
                modelSource=resolved.model_source,
            )
            if (
                resolved.model_mode == "automatic"
                and "modelTierResolution" not in initial_parameters
            ):
                initial_parameters["modelTierResolution"] = {
                    **resolved.as_metadata(),
                    "providerProfileId": provider_profile.profile_id,
                }
        access = (
            ArtifactAccessContext.for_operator(actor)
            if actor is not None
            else ArtifactAccessContext.for_service("system")
        )
        artifact_service = self._artifact_service or TemporalArtifactService(
            TemporalArtifactRepository(self._session),
            transaction_ownership=ArtifactTransactionOwnership.CALLER,
        )
        task_snapshot = {
            "snapshotVersion": "original-task-input/v1",
            "source": {
                "kind": "schedule",
                "definitionId": str(definition_id),
            },
            "target": {
                **target,
                "initialParameters": initial_parameters,
            },
        }
        task_input_snapshot_ref, task_input_snapshot_digest = (
            await persist_json_artifact(
                artifact_service=artifact_service,
                principal=access.principal,
                artifact_class="original_task_input_snapshot",
                payload=task_snapshot,
            )
        )
        try:
            persisted_plan = await compile_and_persist_execution_plan(
                session_factory=None,
                execution_plan_store=SessionExecutionPlanStore(self._session),
                artifact_service=artifact_service,
                principal=access.principal,
                workflow_id=f"mm-schedule:{definition_id}",
                agent_profile_snapshot=snapshot,
                provider_profile=provider_profile,
                initial_parameters=initial_parameters,
                authored_request_ref=task_input_snapshot_ref,
                authored_request_digest=task_input_snapshot_digest,
                task_input_snapshot_ref=task_input_snapshot_ref,
                task_input_snapshot_digest=task_input_snapshot_digest,
                db_session=self._session,
                access=access,
            )
        except Exception as exc:
            raise _SchedulePlanRejected(
                f"invalid Omnigent schedule authority: {exc}"
            ) from exc
        initial_parameters.update(persisted_plan.execution_parameters)
        # Record the creation result so the first refresh compares against
        # the initially compiled target instead of None
        # (MoonLadderStudios/MoonMind#3988).
        created_rollout = getattr(
            persisted_plan, "runtime_provider_rollout", None
        )
        created_target = (
            dict(created_rollout) if created_rollout is not None else None
        )
        admitted = {
            **target,
            "agentProfile": {
                "profileId": snapshot["profileId"],
                "version": snapshot["version"],
                "digest": snapshot["digest"],
            },
            "agentProfileSnapshot": snapshot,
            "initialParameters": initial_parameters,
            "omnigentAuthorityArtifactRefs": [
                task_input_snapshot_ref,
                *persisted_plan.artifact_refs,
            ],
        }
        admitted.pop(_RETIRED_SCHEDULE_TARGET_POLICY_KEY, None)
        if created_target is not None:
            admitted["runtimeProviderTarget"] = created_target
        await self._record_repository_plan_inputs(admitted, persisted_plan, provider_profile)
        return admitted

    async def create_definition(
        self,
        *,
        name: str,
        description: str | None,
        enabled: bool,
        schedule_type: str,
        cron: str,
        timezone: str,
        scope_type: str,
        scope_ref: str | None,
        owner_user_id: UUID | None,
        target: Mapping[str, Any],
        policy: Mapping[str, Any] | None,
        agent_profile_selection: Mapping[str, Any] | None = None,
        actor: OperatorAdmission | None = None,
        assessment_already_admitted: bool = False,
        create_idempotency_key: str | None = None,
        create_request_digest: str | None = None,
    ) -> RecurringWorkflowDefinition:
        schedule_kind = _normalize_schedule_type(schedule_type)
        cron_normalized = str(cron or "").strip()
        parse_cron_expression(cron_normalized)
        timezone_name = validate_timezone_name(timezone)
        name_text = _clean_text(name, field_name="name", required=True) or ""
        target_payload = await self._admit_target_inputs(
            target, actor=actor, assessment_already_admitted=assessment_already_admitted
        )
        # The stored target's initialParameters are what a later schedule action
        # launches, so the runtime/Provider Profile pair is validated here,
        # before anything is persisted.
        await require_launch_target_provider_profile_runtime(
            session=self._session,
            target=target_payload,
        )
        policy_payload = _json_object(policy, field_name="policy")
        policy_obj = _normalize_policy(
            policy_payload,
            global_max_backfill=_DEFAULT_SCHEDULER_MAX_BACKFILL,
        )
        _validate_native_dispatch_policy(target_payload, policy_obj)
        scope = _normalize_scope_type(scope_type)

        owner_id = await current_owner_id()
        now = datetime.now(UTC)
        next_run_at = compute_next_occurrence(
            cron=cron_normalized,
            timezone_name=timezone_name,
            after=now,
        )

        definition_id = uuid4()
        # Admission artifacts, retained inputs and the desired definition share
        # this operation's transaction. Temporal sees them only after commit.
        admitted_target = await self._admit_omnigent_schedule_target(
            definition_id=definition_id,
            target=target_payload,
            agent_profile_selection=agent_profile_selection,
            actor=actor,
        )
        if admitted_target is not None:
            target_payload = admitted_target
        input_root_id = await self._retain_target_artifacts(
            target_payload,
            definition_id=definition_id,
            access=(
                ArtifactAccessContext.for_operator(actor) if actor is not None else None
            ),
        )
        definition = RecurringWorkflowDefinition(
            id=definition_id,
            name=name_text,
            description=_clean_text(description, field_name="description"),
            enabled=bool(enabled),
            schedule_type=schedule_kind,
            cron=cron_normalized,
            timezone=timezone_name,
            next_run_at=next_run_at,
            owner_id=owner_id,
            owner_user_id=owner_user_id,
            scope_type=scope,
            scope_ref=_clean_text(scope_ref, field_name="scopeRef"),
            target=target_payload,
            input_artifact_root_id=input_root_id,
            policy=policy_payload,
            temporal_schedule_id=f"mm-schedule:{definition_id}",
            create_idempotency_key=create_idempotency_key,
            create_request_digest=create_request_digest,
            created_at=now,
            updated_at=now,
            version=1,
        )
        self._session.add(definition)
        try:
            await self._session.flush()
        except IntegrityError:
            if not create_idempotency_key:
                raise
            # A concurrent retry with this key saved first. Discard this
            # attempt's admission and resume that definition instead.
            await self._session.rollback()
            saved = await self.resume_created_definition(
                idempotency_key=create_idempotency_key,
                request_digest=create_request_digest,
            )
            if saved is None:
                raise
            return saved
        await self._keep_saved_inputs(definition)

        workflow_type, workflow_input = self._workflow_bundle_for_target(
            definition_id=definition_id,
            name=name_text,
            owner_user_id=_schedule_run_owner(definition),
            # Profile resolution above replaces the authored selection with the
            # immutable launch snapshot. Build the durable schedule input from
            # that authoritative target, not the pre-resolution request copy.
            target_payload=definition.target,
            input_artifact_root_id=definition.input_artifact_root_id,
        )

        start_metadata = await self._workflow_start_metadata(
            definition_id=definition_id,
            owner_user_id=_schedule_run_owner(definition),
            workflow_input=workflow_input,
        )
        await self._session.refresh(definition)
        await self._session.commit()
        async with self._dispatch_committed_definition(definition_id, 1) as current:
            if current is None:
                return definition
            try:
                await self._adapter.create_schedule(
                    definition_id=definition_id,
                    cron_expression=cron_normalized,
                    timezone=timezone_name,
                    overlap_mode=policy_obj.overlap_mode,
                    catchup_mode=policy_obj.catchup_mode,
                    jitter_seconds=policy_obj.jitter_seconds,
                    enabled=bool(enabled),
                    note=name_text,
                    workflow_type=workflow_type,
                    workflow_input=workflow_input,
                    **start_metadata,
                )
            except ScheduleAlreadyExistsError:
                # A same-key retry projected this new definition's saved
                # target first; its schedule ID is unique to the definition.
                pass
            except Exception as exc:
                logger.error(f"Failed to create temporal schedule for {definition_id}: {exc}")
                raise RecurringScheduleSyncPendingError(
                    definition_id, exc, replayable=bool(create_idempotency_key)
                ) from exc
        return definition

    async def resume_created_definition(
        self,
        *,
        idempotency_key: str,
        request_digest: str | None,
    ) -> RecurringWorkflowDefinition | None:
        """Return the definition a Create with this key saved, synchronized.

        The managed schedule is projected from the saved target, so a retry
        never re-resolves the submission against changed defaults. Temporal may
        already hold it (lost acknowledgment) or not (failed call).
        """
        definition_id = await self._session.scalar(
            select(RecurringWorkflowDefinition.id).where(
                RecurringWorkflowDefinition.owner_id == await current_owner_id(),
                RecurringWorkflowDefinition.create_idempotency_key == idempotency_key,
            )
        )
        if definition_id is None:
            return None
        async with self._dispatch_committed_definition(definition_id) as definition:
            if definition is None:
                return None
            if definition.create_request_digest != request_digest:
                raise RecurringWorkflowCreateConflictError(
                    f"Request key {idempotency_key!r} already created schedule "
                    f"{definition_id} from a different request. Submit a changed "
                    "schedule as a new request."
                )
            try:
                await self._recreate_temporal_schedule(
                    definition,
                    _normalize_policy(
                        (
                            definition.policy
                            if isinstance(definition.policy, Mapping)
                            else None
                        ),
                        global_max_backfill=_DEFAULT_SCHEDULER_MAX_BACKFILL,
                    ),
                )
            except Exception as exc:
                logger.error(
                    "Failed to synchronize temporal schedule for %s: %s",
                    definition_id,
                    exc,
                )
                raise RecurringScheduleSyncPendingError(
                    definition_id, exc, replayable=True
                ) from exc
        return definition

    async def update_definition(
        self,
        definition: RecurringWorkflowDefinition,
        *,
        name: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
        cron: str | None = None,
        timezone: str | None = None,
        target: Mapping[str, Any] | None = None,
        policy: Mapping[str, Any] | None = None,
        scope_ref: str | None = None,
        expected_version: int | None = None,
        actor: OperatorAdmission | None = None,
        replace_agent_selection: bool = False,
    ) -> RecurringWorkflowDefinition:
        """Update a definition; a replacement ``target`` is admitted first.

        ``replace_agent_selection`` marks ``target`` as authored with a new
        Provider Profile or model selection and without the previous
        admission's results. It is admitted like a new schedule, replacing a
        recorded Omnigent plan instead of requiring it unchanged.
        """
        definition = await self._lock_definition_for_update(definition.id)
        if expected_version is not None and int(definition.version or 0) != int(
            expected_version
        ):
            raise RecurringWorkflowConflictError(
                "recurring workflow changed since it was loaded; refresh and retry"
            )

        # Normalize and validate the replacement target before any field of the
        # locked definition is mutated, so a rejected edit leaves the stored
        # target untouched.
        normalized_target: dict[str, Any] | None = None
        if target is not None:
            normalized_target = await self._admit_target_inputs(
                target, actor=actor, saved_target=definition.target
            )
            await require_launch_target_provider_profile_runtime(
                session=self._session,
                target=normalized_target,
            )

        # MoonLadderStudios/MoonMind#4188: a stored retired ManifestIngest
        # target must never be re-enabled or re-dispatched through an
        # update. Reject before any field mutation or adapter side effect
        # so a paused definition cannot restart retired work via
        # unpause/resume or schedule edits. An explicit disable
        # (enabled=False) still proceeds so operators can pause retired
        # definitions, matching the reconcile cutover.
        if enabled is not False:
            effective_target = (
                normalized_target
                if normalized_target is not None
                else definition.target
            )
            if isinstance(effective_target, Mapping):
                effective_workflow_type = str(
                    effective_target.get("workflowType")
                    or effective_target.get("workflow_type")
                    or ""
                ).strip()
                if effective_workflow_type == "MoonMind.ManifestIngest":
                    raise RecurringWorkflowValidationError(
                        "MoonMind.ManifestIngest was retired "
                        "(MoonLadderStudios/MoonMind#4192): the new release does not "
                        "register or launch manifest ingest workflows."
                    )

        effective_dispatch_target = normalized_target if normalized_target is not None else definition.target
        from moonmind.workflows.skills.github_dispatch import scheduled_dispatch_input

        if not (enabled is False and target is None and policy is None) and scheduled_dispatch_input((effective_dispatch_target or {}).get("initialParameters") or {}) is not None:
            _validate_native_dispatch_policy(effective_dispatch_target, _normalize_policy(
                policy if policy is not None else definition.policy,
                global_max_backfill=_DEFAULT_SCHEDULER_MAX_BACKFILL))
        if normalized_target is not None:
            current_plan = (
                (definition.target or {}).get("initialParameters") or {}
            ).get("omnigentExecutionPlan")
            next_parameters = normalized_target.get("initialParameters") or {}
            if replace_agent_selection and next_parameters.get("omnigentExecutionPlan"):
                raise RecurringWorkflowValidationError(
                    "a replaced agent selection cannot carry an execution plan"
                )
            capture_recorded = _requested_capture(
                normalized_target
            ) == _requested_capture(definition.target)
            if isinstance(current_plan, Mapping) and not replace_agent_selection:
                if next_parameters.get("omnigentExecutionPlan") != current_plan:
                    raise RecurringWorkflowValidationError(
                        "editing an admitted Omnigent schedule requires an "
                        "explicit replacement plan"
                    )
                if not capture_recorded:
                    raise RecurringWorkflowValidationError(_CAPTURE_IS_ADMITTED)
                if _REPOSITORY_PLAN_INPUTS in definition.target:
                    normalized_target[_REPOSITORY_PLAN_INPUTS] = definition.target[
                        _REPOSITORY_PLAN_INPUTS
                    ]
            else:
                # MoonLadderStudios/MoonMind#3935: an edit that names Omnigent,
                # or omits the runtime under an Omnigent default, is admitted
                # by the same plan owner as creation instead of storing a
                # plan-less target for the retained session supervisor.
                admitted_target = await self._admit_omnigent_schedule_target(
                    definition_id=definition.id,
                    target=normalized_target,
                    agent_profile_selection=None,
                    actor=actor,
                    replace_agent_selection=replace_agent_selection,
                    capture_recorded=capture_recorded,
                )
                if admitted_target is not None:
                    normalized_target = admitted_target
                elif replace_agent_selection:
                    await self._release_schedule_agent_profile(
                        definition, normalized_target
                    )

        changed_schedule = False
        now = datetime.now(UTC)

        cron_normalized = cron
        if cron is not None:
            cron_normalized = str(cron or "").strip()
            parse_cron_expression(cron_normalized)

        if name is not None:
            definition.name = _clean_text(name, field_name="name", required=True) or ""
        if description is not None:
            definition.description = _clean_text(
                description,
                field_name="description",
            )
        if enabled is not None:
            definition.enabled = bool(enabled)
        if cron_normalized is not None:
            definition.cron = cron_normalized
            changed_schedule = True
        if timezone is not None:
            definition.timezone = validate_timezone_name(timezone)
            changed_schedule = True
        replace_action = (
            normalized_target is not None and normalized_target != definition.target
        )
        if normalized_target is not None:
            definition.input_artifact_root_id = await self._retain_target_artifacts(
                normalized_target,
                definition_id=definition.id,
                access=(
                    ArtifactAccessContext.for_operator(actor)
                    if actor is not None
                    else None
                ),
            )
            waiting = _schedule_provider_wait(definition)
            new_profile = _selected_schedule_provider_profile(
                normalized_target.get("initialParameters") or {}
            )
            if waiting.get("waiting") and waiting.get("profileId") != new_profile:
                definition.provider_readiness_wait = {**waiting, "waiting": False}
                if definition.last_dispatch_status == "deferred":
                    definition.last_dispatch_status = None
                    definition.last_dispatch_error = None
            definition.target = normalized_target
            await self._keep_saved_inputs(definition)

        policy_obj = None
        if policy is not None:
            normalized_policy_payload = _json_object(policy, field_name="policy")
            policy_obj = _normalize_policy(
                normalized_policy_payload,
                global_max_backfill=_DEFAULT_SCHEDULER_MAX_BACKFILL,
            )
            definition.policy = normalized_policy_payload

        if scope_ref is not None:
            definition.scope_ref = _clean_text(scope_ref, field_name="scopeRef")

        if changed_schedule or enabled is not None:
            basis = now
            if definition.last_scheduled_for is not None:
                basis = max(basis, _coerce_utc(definition.last_scheduled_for))
            definition.next_run_at = compute_next_occurrence(
                cron=definition.cron,
                timezone_name=definition.timezone,
                after=basis,
            )

        retired_disable = enabled is False and str(
            (definition.target or {}).get("workflowType")
            or (definition.target or {}).get("workflow_type") or ""
        ).strip() == "MoonMind.ManifestIngest"
        if not retired_disable:
            action_update: dict[str, Any] = {}
            if replace_action:
                workflow_type, workflow_input = self._workflow_bundle_for_definition(
                    definition
                )
                action_update = {
                    "workflow_type": workflow_type,
                    "workflow_input": workflow_input,
                    **await self._workflow_start_metadata(
                        definition_id=definition.id,
                        owner_user_id=_schedule_run_owner(definition),
                        workflow_input=workflow_input,
                    ),
                }
            else:
                # Refresh only the provider projection for future occurrences.
                # Do not rebuild execution input or re-admit retained actions.
                parameters = dict(definition.target.get("initialParameters") or {})
                summary, search_value = await self._provider_profile_projection(parameters)
                action_update = {
                    "memo": {PROVIDER_PROFILE_MEMO_KEY: summary},
                    "search_attributes": {PROVIDER_PROFILE_SEARCH_ATTRIBUTE: search_value},
                }
        definition.updated_at = now
        definition.version = int(definition.version or 0) + 1
        await self._session.flush()
        await self._session.refresh(definition)
        await self._session.commit()

        async with self._dispatch_committed_definition(
            definition.id, definition.version
        ) as current:
            if current is None:
                return definition
            try:
                if enabled is False:
                    try:
                        await self._adapter.pause_schedule(definition_id=definition.id)
                    except ScheduleNotFoundError:
                        logger.info(
                            "Retired schedule already absent for %s; continuing disable",
                            definition.id,
                        )
                    if retired_disable:
                        return definition
                elif enabled is True:
                    await self._adapter.unpause_schedule(definition_id=definition.id)

                await self._adapter.update_schedule(
                    definition_id=definition.id,
                    cron_expression=cron_normalized,
                    timezone=timezone,
                    overlap_mode=policy_obj.overlap_mode if policy_obj else None,
                    catchup_mode=policy_obj.catchup_mode if policy_obj else None,
                    jitter_seconds=policy_obj.jitter_seconds if policy_obj else None,
                    enabled=enabled,
                    note=name if name is not None else None,
                    **action_update,
                )
            except Exception as exc:
                logger.error(f"Failed to update temporal schedule for {definition.id}: {exc}")
                raise RecurringWorkflowValidationError(
                    f"Schedule {definition.id} was saved, but Temporal synchronization "
                    f"is pending: {exc}. Refresh this definition before retrying."
                ) from exc
        return definition

    async def _release_schedule_agent_profile(
        self, definition: RecurringWorkflowDefinition, target: dict[str, Any]
    ) -> None:
        """Drop Agent Profile authority a re-selected target no longer uses.

        A schedule moved off Omnigent launches without a plan, so a retained
        snapshot, its projected settings or its usage row would claim an Agent
        Profile nothing reads.
        """

        parameters = target.get("initialParameters")
        for holder in (target, parameters):
            if isinstance(holder, dict):
                holder.pop("agentProfile", None)
                holder.pop("agentProfileSnapshot", None)
        released = ((definition.target or {}).get("initialParameters") or {}).get(
            "agentProfileSnapshot"
        )
        document = released.get("document") if isinstance(released, Mapping) else None
        if isinstance(document, Mapping) and isinstance(parameters, dict):
            # Admission copied these from the released profile's document.
            for key in ("capture", "workspace"):
                if key in parameters and parameters[key] == (document.get(key) or {}):
                    parameters.pop(key)
        usage = await self._session.scalar(
            select(OmnigentAgentProfileUsage).where(
                OmnigentAgentProfileUsage.consumer_type == "schedule",
                OmnigentAgentProfileUsage.consumer_id == str(definition.id),
            )
        )
        if usage is not None:
            await self._session.delete(usage)

    @staticmethod
    def _record_trigger_observation(run, observation):
        if not isinstance(observation, ScheduleTriggerResult):
            return
        if observation.disposition == "skipped":
            run.outcome = RecurringWorkflowRunOutcome.SKIPPED
            run.message = (
                observation.message or "Already running; no new execution started."
            )
        elif (
            observation.disposition == "started"
            and observation.workflow_id
            and observation.run_id
        ):
            run.outcome = RecurringWorkflowRunOutcome.ENQUEUED
            run.message = "Execution started."
        else:
            return
        run.temporal_workflow_id = observation.workflow_id
        run.temporal_run_id = observation.run_id
        run.updated_at = datetime.now(UTC)
        run.dispatch_after = None

    async def create_manual_run(
        self,
        definition: RecurringWorkflowDefinition,
        *,
        request_id: UUID | None = None,
        review_ready_owner: tuple[str, str] | None = None,
    ) -> RecurringWorkflowRun:
        request_id = request_id or uuid4()
        # Serialize product requests on the existing definition, including
        # response-loss retries with the same request ID.
        await self._session.execute(
            select(RecurringWorkflowDefinition)
            .where(RecurringWorkflowDefinition.id == definition.id)
            .with_for_update()
        )
        existing = await self._session.get(RecurringWorkflowRun, request_id)
        if existing is not None:
            if existing.definition_id != definition.id:
                raise RecurringWorkflowValidationError(
                    "Run request belongs to another definition"
                )
            return existing
        await self._ensure_schedule_action_current(definition)
        now = datetime.now(UTC)
        # The row owns observation before any external effect, including an
        # uncertain RPC response. Never automatically resubmit a pending row.
        run = RecurringWorkflowRun(
            id=request_id,
            definition_id=definition.id,
            scheduled_for=now,
            trigger=RecurringWorkflowRunTrigger.MANUAL,
            outcome=RecurringWorkflowRunOutcome.PENDING_DISPATCH,
            dispatch_attempts=1,
            dispatch_after=now,
            created_at=now,
            updated_at=now,
            message="Request recorded; waiting for Temporal execution evidence.",
        )
        self._session.add(run)
        await self._session.commit()
        try:
            observation = await self._adapter.trigger_schedule(
                definition_id=definition.id,
                request_id=str(run.id),
                scheduled_at=run.scheduled_for,
                **(
                    {"review_ready_owner": review_ready_owner}
                    if review_ready_owner is not None
                    else {}
                ),
            )
            self._record_trigger_observation(run, observation)
        except Exception:
            # The service may have accepted a request whose acknowledgement was
            # lost. Take one immediate read-only observation for this exact
            # identity before leaving the row pending: if Temporal accepted
            # the trigger, adopt its evidence now instead of waiting for the
            # background sweep. Never resubmit the trigger here.
            logger.warning(
                "Manual trigger observation pending for %s", run.id, exc_info=True
            )
            try:
                observation = await self._adapter.observe_schedule_trigger(
                    definition_id=definition.id,
                    scheduled_at=run.scheduled_for,
                )
                self._record_trigger_observation(run, observation)
            except Exception:
                logger.warning(
                    "Manual trigger evidence unavailable for %s",
                    run.id,
                    exc_info=True,
                )
        definition.last_scheduled_for = run.scheduled_for
        definition.last_dispatch_status = run.outcome.value
        definition.last_dispatch_error = None
        definition.updated_at = datetime.now(UTC)
        await self._session.commit()
        return run

    @staticmethod
    def _uses_bounded_issue_implementation(definition) -> bool:
        from moonmind.workflows.temporal.recurring_implementation import (
            is_automatic_issue_search,
        )

        parameters = (definition.target or {}).get("initialParameters") or {}
        raw_policy = getattr(definition, "policy", None)
        policy = raw_policy if isinstance(raw_policy, Mapping) else {}
        if (policy.get("overlap") or {}).get("mode", "skip") != "skip":
            return False
        return is_automatic_issue_search(parameters)

    async def _lock_issue_definition(self, definition) -> None:
        await self._session.execute(
            select(RecurringWorkflowDefinition)
            .where(RecurringWorkflowDefinition.id == definition.id)
            .with_for_update()
        )

    async def _recurring_issue_owners(self, definition):
        """Reconcile native owners and journaled starts under the definition lock.

        Temporal deliberately omits ALLOW_ALL starts from running_actions. The
        dispatch journal retains their identities until a direct terminal
        observation. An unknown dispatch occupies a slot; timeout is not proof
        that no workflow started. Dispatch outcomes retain their original fact.
        """
        rows = (
            (
                await self._session.execute(
                    select(RecurringWorkflowRun)
                    .where(
                        RecurringWorkflowRun.definition_id == definition.id,
                        RecurringWorkflowRun.terminal_observed_at.is_(None),
                        RecurringWorkflowRun.outcome.in_(
                            [
                                RecurringWorkflowRunOutcome.PENDING_DISPATCH,
                                RecurringWorkflowRunOutcome.ENQUEUED,
                                RecurringWorkflowRunOutcome.DISPATCH_ERROR,
                            ]
                        ),
                    )
                    .order_by(RecurringWorkflowRun.created_at)
                    .limit(101)
                )
            )
            .scalars()
            .all()
        )
        owners = {}
        # Migration leaves historical rows unobserved. Retire them in bounded
        # committed batches instead of permanently rejecting busy schedules.
        # An uninspected tail still reserves capacity until the next pass.
        unknown = [str(rows[-1].id)] if len(rows) > 100 else []
        rows = rows[:100]
        now = datetime.now(UTC)
        for row in rows:
            if not row.temporal_workflow_id:
                observation = await self._adapter.observe_schedule_trigger(
                    definition_id=definition.id,
                    scheduled_at=row.scheduled_for,
                )
                self._record_trigger_observation(row, observation)
                if row.outcome == RecurringWorkflowRunOutcome.SKIPPED:
                    row.terminal_observed_at = now
                    continue
                if not row.temporal_workflow_id:
                    unknown.append(str(row.id))
                    continue
            identity = row.temporal_workflow_id
            if identity not in owners:
                owners[identity] = await self._adapter.recurring_issue_owner(identity)
            if owners[identity]["state"] == "terminal":
                row.terminal_observed_at = now
        # Native cron/ordinary triggers are not journaled before their first
        # Activity. Include them conservatively while startup registers them.
        for identity in await self._adapter.recurring_native_owner_ids(definition.id):
            if identity not in owners:
                owners[identity] = await self._adapter.recurring_issue_owner(identity)
        return {
            identity: observed
            for identity, observed in owners.items()
            if observed["state"] != "terminal"
        }, unknown

    async def _register_recurring_issue_owner(
        self, definition, observed, *, admitted=False
    ):
        from uuid import NAMESPACE_URL, uuid5

        workflow_id = observed["workflowId"]
        existing = (
            (
                await self._session.execute(
                    select(RecurringWorkflowRun)
                    .where(
                        RecurringWorkflowRun.definition_id == definition.id,
                        RecurringWorkflowRun.temporal_workflow_id == workflow_id,
                        RecurringWorkflowRun.terminal_observed_at.is_(None),
                    )
                    .order_by(RecurringWorkflowRun.scheduled_for, RecurringWorkflowRun.id)
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            if admitted and existing.implementation_admitted_at is None:
                existing.implementation_admitted_at = datetime.now(UTC)
            return existing
        record = RecurringWorkflowRun(
            id=uuid5(
                NAMESPACE_URL,
                "moonmind:occurrence-owner:" + workflow_id + ":" + observed["runId"],
            ),
            definition_id=definition.id,
            scheduled_for=observed["startedAt"],
            trigger=RecurringWorkflowRunTrigger.SCHEDULE,
            outcome=RecurringWorkflowRunOutcome.ENQUEUED,
            temporal_workflow_id=workflow_id,
            temporal_run_id=observed["runId"],
            dispatch_attempts=1,
            dispatch_after=None,
            message="Execution registered for bounded issue admission.",
            implementation_admitted_at=datetime.now(UTC) if admitted else None,
        )
        self._session.add(record)
        return record

    async def admit_issue_implementation(
        self, *, definition_id: UUID, workflow_id: str, run_id: str
    ) -> dict[str, Any]:
        """Gate fresh occurrences before planning or issue claims, including cron."""
        definition = await self.get_definition(definition_id)
        if not self._uses_bounded_issue_implementation(definition):
            return {"status": "not_applicable"}
        observed = await self._adapter.recurring_issue_owner(workflow_id)
        if not observed.get("root") or not workflow_id.startswith(f"mm:{definition_id}-"):
            return {"status": "not_applicable"}
        if observed.get("runId") != run_id:
            raise RecurringWorkflowValidationError(
                "implementation admission belongs to a superseded workflow run"
            )
        await self._lock_issue_definition(definition)
        owners, unknown = await self._recurring_issue_owners(definition)
        owners[workflow_id] = observed
        current = await self._register_recurring_issue_owner(definition, observed)
        # A verified live merge child proves this owner already implemented.
        # Its original admission may predate the new fresh-occurrence gate.
        for identity, state in owners.items():
            if state.get("reviewReady") and state.get("root"):
                await self._register_recurring_issue_owner(definition, state, admitted=True)
        rows = (
            (
                await self._session.execute(
                    select(RecurringWorkflowRun).where(
                        RecurringWorkflowRun.definition_id == definition_id,
                        RecurringWorkflowRun.terminal_observed_at.is_(None),
                        RecurringWorkflowRun.temporal_workflow_id.in_(list(owners)),
                    )
                )
            )
            .scalars()
            .all()
        )
        admitted_owners = {
            row.temporal_workflow_id
            for row in rows
            if row.implementation_admitted_at is not None
        }

        def order(value, identity):
            moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
            return moment.astimezone(UTC), str(identity)

        priorities = {}
        for row in rows:
            identity = row.temporal_workflow_id
            priority = order(row.scheduled_for, identity)
            priorities[identity] = min(priority, priorities.get(identity, priority))
        for identity, state in owners.items():
            # Native starts can be visible before their first Activity. Their
            # observed start precedes a later registration, never its waiter.
            priorities.setdefault(identity, order(state["startedAt"], identity))
        waiters = set(owners) - admitted_owners
        first_waiter = min(waiters, key=priorities.__getitem__) if waiters else None
        others = {
            identity: state for identity, state in owners.items() if identity != workflow_id
        }
        # Admission is a durable fact for this unique workflow occurrence,
        # including Continue-As-New. Waiters never revoke an incumbent's slot.
        admitted = workflow_id in admitted_owners
        if not admitted and (
            not unknown
            and len(admitted_owners) < 2
            and all(owners[identity].get("reviewReady") for identity in admitted_owners)
            and all(state.get("root") for state in owners.values())
            and first_waiter == workflow_id
        ):
            current.implementation_admitted_at = datetime.now(UTC)
            admitted = True
        await self._session.commit()
        return {
            "status": "admitted" if admitted else "waiting",
            "blockingWorkflowIds": list(others),
            "unconfirmedRequestIds": unknown,
        }

    async def start_review_ready_successor(
        self, *, definition_id: UUID, workflow_id: str, run_id: str, ordinal: int
    ) -> dict[str, Any]:
        """Reserve one journaled successor, retaining every unresolved owner."""
        from uuid import NAMESPACE_URL, uuid5

        definition = await self.get_definition(definition_id)
        if not definition.enabled or not self._uses_bounded_issue_implementation(
            definition
        ):
            return {"status": "not_applicable"}
        if not workflow_id.startswith(f"mm:{definition_id}-") or not run_id or ordinal < 0:
            raise RecurringWorkflowValidationError("invalid review-ready occurrence")
        await self._lock_issue_definition(definition)
        owners, unknown = await self._recurring_issue_owners(definition)
        request_id = uuid5(NAMESPACE_URL, f"moonmind:review-ready:{workflow_id}:{ordinal}")
        existing = await self._session.get(RecurringWorkflowRun, request_id)
        if existing is not None:
            # Observe a prior effect, including an accepted-but-unacknowledged
            # trigger. Never submit it again after failure or process restart.
            await self._session.commit()
            return {
                "status": existing.outcome.value,
                "requestId": str(existing.id),
                "workflowId": existing.temporal_workflow_id,
                "runId": existing.temporal_run_id,
            }
        observed = owners.get(workflow_id) or await self._adapter.recurring_issue_owner(
            workflow_id
        )
        if (
            unknown
            or observed.get("state") != "running"
            or not observed.get("root")
            or observed.get("runId") != run_id
            or not observed.get("reviewReady")
            or set(owners) - {workflow_id}
        ):
            await self._session.commit()
            return {
                "status": "skipped",
                "reason": "No independent implementation slot is available.",
            }
        # This is an automatic successor, not an explicit Run Now request.
        # Leave future eligibility to native cadence if its provider cannot start.
        parameters = (definition.target or {}).get("initialParameters") or {}
        profile_ref = _selected_schedule_provider_profile(parameters)
        if profile_ref or parameters.get("omnigentExecutionPlan"):
            owner = await current_owner_id()
            if definition.owner_id != owner:
                raise RecurringWorkflowAuthorizationError("Scheduled occurrence owner unavailable")
            reason = await self._provider_wait_reason(profile_ref, owner)
            if reason is not None:
                await self._session.commit()
                return {"status": "skipped", "reason": reason}
        await self._register_recurring_issue_owner(definition, observed, admitted=True)
        run = await self.create_manual_run(
            definition, request_id=request_id, review_ready_owner=(workflow_id, run_id)
        )
        return {
            "status": run.outcome.value,
            "requestId": str(run.id),
            "workflowId": run.temporal_workflow_id,
            "runId": run.temporal_run_id,
        }

    async def reconcile_manual_runs(self, *, limit: int = 100) -> int:
        """Observe requests within a bounded budget, without uncertain resubmission."""
        now = datetime.now(UTC)
        runs = (
            (
                await self._session.execute(
                    select(RecurringWorkflowRun)
                    .where(
                        RecurringWorkflowRun.trigger
                        == RecurringWorkflowRunTrigger.MANUAL,
                        or_(
                            RecurringWorkflowRun.outcome
                            == RecurringWorkflowRunOutcome.PENDING_DISPATCH,
                            and_(
                                RecurringWorkflowRun.outcome
                                == RecurringWorkflowRunOutcome.ENQUEUED,
                                or_(
                                    RecurringWorkflowRun.temporal_workflow_id.is_(None),
                                    RecurringWorkflowRun.temporal_run_id.is_(None),
                                ),
                            ),
                        ),
                        or_(
                            RecurringWorkflowRun.dispatch_after.is_(None),
                            RecurringWorkflowRun.dispatch_after <= now,
                        ),
                    )
                    .order_by(RecurringWorkflowRun.dispatch_after)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        for run in runs:
            if run.outcome == RecurringWorkflowRunOutcome.ENQUEUED:
                run.outcome = RecurringWorkflowRunOutcome.PENDING_DISPATCH
                run.message = (
                    "Historical request has no exact Temporal execution evidence."
                )
            run.dispatch_after = now + timedelta(seconds=30)
            try:
                async with asyncio.timeout(5):
                    observation = await self._adapter.observe_schedule_trigger(
                        definition_id=run.definition_id, scheduled_at=run.scheduled_for
                    )
                self._record_trigger_observation(run, observation)
            except Exception:
                logger.warning(
                    "Manual trigger evidence unavailable for %s",
                    run.id,
                    exc_info=True,
                )
            if (
                run.outcome == RecurringWorkflowRunOutcome.PENDING_DISPATCH
                and now >= _coerce_utc(run.created_at) + timedelta(minutes=5)
            ):
                # This is an unconfirmed request, not proof of workflow failure
                # or permission to repeat a possibly accepted external effect.
                run.outcome = RecurringWorkflowRunOutcome.DISPATCH_ERROR
                run.message = (
                    "Request acceptance could not be confirmed within five minutes. "
                    "Check schedule history before retrying Run now."
                )
                run.dispatch_after = None
                run.updated_at = now
            # Preserve each observation if the outer sweep budget expires.
            await self._session.commit()
        return len(runs)

    async def delete_definition(
        self,
        definition: RecurringWorkflowDefinition,
    ) -> None:
        try:
            await self._adapter.delete_schedule(definition_id=definition.id)
        except ScheduleNotFoundError:
            logger.info(
                "Temporal schedule already absent while deleting recurring definition %s",
                definition.id,
            )
        except ScheduleAdapterError as exc:
            logger.error(
                "Failed to delete temporal schedule for %s: %s",
                definition.id,
                exc,
            )
            raise RecurringWorkflowValidationError(
                f"Failed to delete schedule: {exc}"
            ) from exc

        await self._session.delete(definition)
        await self._session.commit()

    def _workflow_bundle_for_definition(
        self, dfn: RecurringWorkflowDefinition
    ) -> tuple[str, dict[str, Any]]:
        target_payload = (
            dict(dfn.target) if isinstance(dfn.target, Mapping) else {}
        )
        normalized = _normalize_target(target_payload)
        # Restore only the server-written dispatch admission from the saved DB
        # target, not from a caller-authored normalization request. The Tool
        # independently compares it with the original start and rechecks the
        # live connection before obtaining any credential.
        from moonmind.workflows.skills.github_dispatch import (
            ADMISSIONS_PARAMETER, TOOL_NAME, scheduled_dispatch_input,
        )
        parameters = normalized["initialParameters"]
        request = scheduled_dispatch_input(parameters)
        if request is not None:
            _validate_native_dispatch_policy(normalized, _normalize_policy(
                dfn.policy, global_max_backfill=_DEFAULT_SCHEDULER_MAX_BACKFILL))
            retained = (target_payload.get("initialParameters") or {}).get(ADMISSIONS_PARAMETER) or []
            matches = [entry for entry in retained if isinstance(entry, Mapping)
                       and entry.get("tool") == TOOL_NAME and entry.get("dispatch") == request.admitted_value()]
            if len(matches) != 1:
                raise RecurringWorkflowValidationError("Saved dispatch schedule has no matching operator admission")
            parameters[ADMISSIONS_PARAMETER] = matches
        return self._workflow_bundle_for_target(
            definition_id=dfn.id,
            name=dfn.name or "",
            owner_user_id=_schedule_run_owner(dfn),
            target_payload=normalized,
            input_artifact_root_id=dfn.input_artifact_root_id,
        )

    async def _recreate_temporal_schedule(
        self, dfn: RecurringWorkflowDefinition, policy_obj: RecurringPolicy
    ) -> None:
        workflow_type, workflow_input = self._workflow_bundle_for_definition(dfn)
        try:
            await self._adapter.create_schedule(
                definition_id=dfn.id,
                cron_expression=dfn.cron,
                timezone=dfn.timezone,
                overlap_mode=policy_obj.overlap_mode,
                catchup_mode=policy_obj.catchup_mode,
                jitter_seconds=policy_obj.jitter_seconds,
                enabled=bool(dfn.enabled),
                note=dfn.name or "",
                workflow_type=workflow_type,
                workflow_input=workflow_input,
                **await self._workflow_start_metadata(
                    definition_id=dfn.id,
                    owner_user_id=_schedule_run_owner(dfn),
                    workflow_input=workflow_input,
                ),
            )
        except ScheduleAlreadyExistsError:
            await self._adapter.update_schedule(
                definition_id=dfn.id,
                preserve_existing_admission=True,
                cron_expression=dfn.cron,
                timezone=dfn.timezone,
                overlap_mode=policy_obj.overlap_mode,
                catchup_mode=policy_obj.catchup_mode,
                jitter_seconds=policy_obj.jitter_seconds,
                enabled=bool(dfn.enabled),
                note=dfn.name or "",
                workflow_type=workflow_type,
                workflow_input=workflow_input,
                **await self._workflow_start_metadata(
                    definition_id=dfn.id,
                    owner_user_id=_schedule_run_owner(dfn),
                    workflow_input=workflow_input,
                ),
            )

    @staticmethod
    def _adopt_schedule_id(dfn: RecurringWorkflowDefinition) -> None:
        if not dfn.temporal_schedule_id:
            dfn.temporal_schedule_id = f"mm-schedule:{dfn.id}"
            logger.warning(
                "Adopted recurring definition %s saved without a Temporal schedule",
                dfn.id,
            )

    async def reconcile_schedules(self, limit: int = 100) -> int:
        """Sweep db and reconcile each definition's Temporal schedule.

        An enabled definition saved before Temporal schedules existed has no
        ``temporal_schedule_id``; the sweep gives it its deterministic schedule
        instead of leaving it to silently never run.
        """
        # Page the existing reconciliation sweep so disabled definitions cannot
        # starve later records. A disabled saved definition is still durable
        # desired state when its pause acknowledgement was lost.
        batch_size = max(1, int(limit))
        definition_ids: list[UUID] = []
        cursor: UUID | None = None
        while True:
            statement = select(RecurringWorkflowDefinition.id).where(
                or_(
                    RecurringWorkflowDefinition.temporal_schedule_id.is_not(None),
                    RecurringWorkflowDefinition.enabled.is_(True),
                )
            )
            if cursor is not None:
                statement = statement.where(RecurringWorkflowDefinition.id > cursor)
            batch = list((await self._session.execute(
                statement.order_by(RecurringWorkflowDefinition.id).limit(batch_size)
            )).scalars())
            definition_ids.extend(batch)
            if len(batch) < batch_size:
                break
            cursor = batch[-1]

        reconciled = 0
        for definition_id in definition_ids:
            async with self._dispatch_committed_definition(definition_id) as dfn:
                if dfn is None:
                    continue
                try:
                    if not dfn.enabled:
                        try:
                            description = await self._adapter.describe_schedule(definition_id=dfn.id)
                            state = _object_value(_object_value(description, "schedule"), "state")
                            if _object_value(state, "paused") is not True:
                                await self._adapter.pause_schedule(definition_id=dfn.id)
                                reconciled += 1
                        except ScheduleNotFoundError:
                            # Already absent is correct for a disabled schedule;
                            # reconciliation must not recreate it.
                            pass
                        continue
                    # #4644: the existing reconciler closes unsupported producers
                    # without deleting their saved targets or recreating schedules.
                    try:
                        _normalize_target(
                            dfn.target if isinstance(dfn.target, Mapping) else {}
                        )
                    except RecurringWorkflowValidationError as exc:
                        # Keep the deterministic identity so the disabled sweep
                        # retries the pause if it fails or never runs.
                        self._adopt_schedule_id(dfn)
                        dfn.enabled = False
                        await self._session.commit()
                        dfn = await self._lock_definition_for_update(definition_id)
                        if dfn.enabled:
                            continue
                        try:
                            await self._adapter.pause_schedule(definition_id=dfn.id)
                        except ScheduleNotFoundError:
                            logger.info(
                                "Unsupported schedule already absent for %s", dfn.id
                            )
                        except ScheduleAdapterError as pause_error:
                            logger.warning(
                                "Failed to pause unsupported schedule for %s: %s",
                                dfn.id,
                                pause_error,
                            )
                            continue
                        logger.warning("Paused unsupported schedule %s: %s", dfn.id, exc)
                        reconciled += 1
                        continue

                    policy_src = dfn.policy if isinstance(dfn.policy, Mapping) else None
                    try:
                        policy_obj = _normalize_policy(
                            policy_src,
                            global_max_backfill=_DEFAULT_SCHEDULER_MAX_BACKFILL,
                        )
                    except RecurringWorkflowValidationError as exc:
                        logger.warning(
                            "Skipping reconcile for %s: invalid policy: %s", dfn.id, exc
                        )
                        continue

                    try:
                        desc = await self._adapter.describe_schedule(definition_id=dfn.id)
                    except ScheduleNotFoundError:
                        await self._recreate_temporal_schedule(dfn, policy_obj)
                        self._adopt_schedule_id(dfn)
                        reconciled += 1
                        continue
                    except ScheduleOperationError as exc:
                        logger.warning("describe_schedule failed for %s: %s", dfn.id, exc)
                        continue
                    self._adopt_schedule_id(dfn)

                    sched = getattr(desc, "schedule", None)
                    if sched is None:
                        logger.warning(
                            "Reconcile: missing schedule on description for %s", dfn.id
                        )
                        continue

                    spec = sched.spec
                    pol = sched.policy
                    st = sched.state

                    temporal_cron = (
                        str(spec.cron_expressions[0]).strip()
                        if spec and spec.cron_expressions
                        else ""
                    )
                    temporal_tz = (spec.time_zone_name or "UTC") if spec else "UTC"
                    temporal_jitter = (
                        int(spec.jitter.total_seconds())
                        if spec and getattr(spec, "jitter", None)
                        else 0
                    )

                    overlap_src = pol.overlap if pol else None
                    temporal_overlap = _overlap_mode_from_temporal(overlap_src)

                    catchup_td = pol.catchup_window if pol else None
                    temporal_catchup = _catchup_mode_from_temporal_window(catchup_td)

                    temporal_enabled = not (st.paused if st else False)
                    temporal_note = (st.note or "") if st else ""

                    db_cron = str(dfn.cron or "").strip()
                    db_tz = str(dfn.timezone or "UTC")

                    mismatch = (
                        temporal_cron != db_cron
                        or temporal_tz != db_tz
                        or temporal_overlap != policy_obj.overlap_mode
                        or temporal_catchup != policy_obj.catchup_mode
                        or temporal_jitter != policy_obj.jitter_seconds
                        or temporal_enabled != bool(dfn.enabled)
                        or temporal_note.strip() != (dfn.name or "").strip()
                    )

                    if mismatch:
                        logger.info("Reconcile updating schedule metadata for %s", dfn.id)
                    workflow_type, workflow_input = self._workflow_bundle_for_definition(
                        dfn
                    )
                    action = getattr(sched, "action", None)
                    action_mismatch = self._schedule_action_mismatch(
                        action=action,
                        definition_id=dfn.id,
                        workflow_type=workflow_type,
                        workflow_input=workflow_input,
                    )

                    if mismatch or action_mismatch:
                        logger.info("Reconcile updating schedule for %s", dfn.id)
                        note = (dfn.name or "") if mismatch else None
                        await self._adapter.update_schedule(
                            definition_id=dfn.id,
                            preserve_existing_admission=True,
                            cron_expression=dfn.cron if mismatch else None,
                            timezone=dfn.timezone if mismatch else None,
                            overlap_mode=policy_obj.overlap_mode if mismatch else None,
                            catchup_mode=policy_obj.catchup_mode if mismatch else None,
                            jitter_seconds=policy_obj.jitter_seconds if mismatch else None,
                            enabled=bool(dfn.enabled) if mismatch else None,
                            note=note,
                            workflow_type=workflow_type if action_mismatch else None,
                            workflow_input=workflow_input if action_mismatch else None,
                            **(
                                await self._workflow_start_metadata(
                                    definition_id=dfn.id,
                                    owner_user_id=_schedule_run_owner(dfn),
                                    workflow_input=workflow_input,
                                )
                                if action_mismatch
                                else {}
                            ),
                        )
                        reconciled += 1

                except ScheduleAdapterError as exc:
                    logger.warning("Reconciliation adapter error for %s: %s", dfn.id, exc)
                except Exception as exc:
                    logger.exception(
                        "Unexpected reconciliation error for %s: %s", dfn.id, exc
                    )

        return reconciled

    async def list_runs(
        self,
        *,
        definition_id: UUID,
        limit: int = 200,
    ) -> list[RecurringWorkflowRun]:
        stmt: Select[tuple[RecurringWorkflowRun]] = (
            select(RecurringWorkflowRun)
            .where(RecurringWorkflowRun.definition_id == definition_id)
            .order_by(
                RecurringWorkflowRun.created_at.desc(),
                RecurringWorkflowRun.id.desc(),
            )
            .limit(max(1, min(int(limit), 500)))
        )
        result = await self._session.execute(stmt)
        runs = list(result.scalars().all())

        # Temporal reconciliation could be added here in the future using adapter.describe_schedule
        return runs

    async def last_results_for_definitions(
        self, definitions: Iterable[RecurringWorkflowDefinition]
    ) -> dict[UUID, ScheduleLastResult]:
        """Read at most two execution rows per schedule in one bounded lookup.

        Manual dispatch receipts and the scheduler's native Temporal occurrence
        IDs both establish membership. Rank known finished and in-progress
        executions separately; a dispatch decision is not an execution result.
        """
        authorized = {
            item.id: item for item in definitions
            if self._owner_id is None or item.owner_id == self._owner_id
        }
        ids = list(authorized)
        if not ids:
            return {}
        run = RecurringWorkflowRun
        execution = TemporalExecutionRecord
        definition = RecurringWorkflowDefinition
        scope = [definition.id.in_(ids)]
        if self._owner_id is not None:
            scope.append(definition.owner_id == self._owner_id)

        receipts = (
            select(
                run.definition_id,
                run.temporal_workflow_id.label("workflow_id"),
            )
            .select_from(run)
            .join(definition, run.definition_id == definition.id)
            .where(
                *scope,
                run.outcome == RecurringWorkflowRunOutcome.ENQUEUED,
                run.temporal_workflow_id.is_not(None),
            )
        )

        # Native cron starts bypass the API dispatch receipt. The schedule
        # action stamps both its reserved ID base and definitionId memo, with
        # the actual launch owner (system or retained legacy user when needed).
        # Require all three, rather than trusting arbitrary recurrence metadata.
        native_membership = []
        for item in authorized.values():
            owner = _schedule_run_owner(item)
            native_membership.append(and_(
                definition.id == item.id,
                execution.workflow_id.like(
                    f"{make_scheduled_workflow_id_base(item.id)}-%"
                ),
                execution.memo["definitionId"].as_string() == str(item.id),
                execution.owner_id == (str(owner) if owner is not None else "system"),
                execution.owner_type == (
                    TemporalExecutionOwnerType.USER if owner is not None
                    else TemporalExecutionOwnerType.SYSTEM
                ),
            ))
        non_enqueued_receipt = (
            select(run.id)
            .where(
                run.definition_id == definition.id,
                run.temporal_workflow_id == execution.workflow_id,
                run.outcome != RecurringWorkflowRunOutcome.ENQUEUED,
            )
            .correlate(definition, execution)
            .exists()
        )
        native = (
            select(
                definition.id.label("definition_id"),
                execution.workflow_id,
            )
            .select_from(definition)
            .join(execution, or_(*native_membership))
            .where(
                *scope,
                execution.workflow_type == TemporalWorkflowType.USER_WORKFLOW,
                execution.workflow_id.regexp_match(SCHEDULED_WORKFLOW_ID_PATTERN),
                ~non_enqueued_receipt,
            )
        )
        # The same occurrence may acquire a receipt later. Dedupe its identity
        # before ranking, without comparing potentially large execution JSON.
        members = union(receipts, native).subquery()
        terminal = execution.state.in_(TERMINAL_WORKFLOW_STATES)
        started = func.coalesce(execution.started_at, execution.created_at)
        rank_at = case((terminal, execution.closed_at), else_=started)
        ranked = (
            select(
                members.c.definition_id,
                execution.workflow_id,
                execution.state,
                execution.closed_at,
                started.label("started"),
                execution.memo,
                execution.finish_summary_json,
                terminal.label("terminal"),
                func.row_number().over(
                    partition_by=(members.c.definition_id, terminal),
                    order_by=(rank_at.desc(), started.desc(), execution.workflow_id.desc()),
                ).label("result_rank"),
            )
            .select_from(members)
            .join(execution, members.c.workflow_id == execution.workflow_id)
            .where(
                or_(~terminal, execution.closed_at.is_not(None)),
                # Deferred native provider readiness completes its control
                # workflow without starting work. It is a dispatch outcome,
                # not the most recent completed run.
                execution.finish_summary_json["scheduleDisposition"].as_string().is_(None),
            )
            .subquery()
        )
        # A savepoint contains a lookup failure to this optional projection;
        # the already-read schedule list remains usable.
        async with self._session.begin_nested():
            rows = (await self._session.execute(
                select(ranked).where(ranked.c.result_rank == 1)
            )).all()
        finished = {row.definition_id: row for row in rows if row.terminal}
        running = {row.definition_id: row for row in rows if not row.terminal}
        results: dict[UUID, ScheduleLastResult] = {}
        for definition_id in ids:
            last = finished.get(definition_id)
            active = running.get(definition_id)
            newer_run_going = active is not None and (
                last is None or active.started > last.started
            )
            if last is None:
                results[definition_id] = ScheduleLastResult(newer_run_going=newer_run_going)
                continue
            state = getattr(last.state, "value", last.state)
            memo = last.memo if isinstance(last.memo, Mapping) else {}
            results[definition_id] = ScheduleLastResult(
                workflow_id=last.workflow_id,
                ended_at=last.closed_at,
                state=str(state),
                objective_outcome=workflow_objective_outcome(
                    state=str(state), memo=memo, finish_summary=last.finish_summary_json,
                ),
                completion_disposition=(
                    "gated_continuation"
                    if state == "completed" and memo.get("completionDisposition") == "gated_continuation"
                    else None
                ),
                newer_run_going=newer_run_going,
            )
        return results

    async def run_executions_by_workflow_id(
        self,
        workflow_ids: Iterable[str],
    ) -> dict[str, ScheduleRunExecution]:
        """Return the recorded execution each dispatched run started.

        A run's own outcome only says whether dispatch succeeded; the
        execution projection carries the lifecycle state and the resolved
        outcome the Workflows list shows for the same execution.
        """

        normalized_ids = sorted(
            {str(item).strip() for item in workflow_ids if str(item).strip()}
        )
        if not normalized_ids:
            return {}
        stmt = select(
            TemporalExecutionRecord.workflow_id,
            TemporalExecutionRecord.started_at,
            TemporalExecutionRecord.state,
            TemporalExecutionRecord.memo,
            TemporalExecutionRecord.finish_summary_json,
        ).where(TemporalExecutionRecord.workflow_id.in_(normalized_ids))
        rows = (await self._session.execute(stmt)).all()
        executions: dict[str, ScheduleRunExecution] = {}
        for workflow_id, started_at, state, memo, finish_summary in rows:
            state_value = getattr(state, "value", state)
            memo_values = memo if isinstance(memo, Mapping) else {}
            executions[str(workflow_id)] = ScheduleRunExecution(
                started_at=started_at,
                state=str(state_value),
                objective_outcome=workflow_objective_outcome(
                    state=str(state_value),
                    memo=memo_values,
                    finish_summary=finish_summary,
                ),
                completion_disposition=(
                    "gated_continuation"
                    if state_value == "completed"
                    and memo_values.get("completionDisposition")
                    == "gated_continuation"
                    else None
                ),
            )
        return executions

    async def runtime_summary_for_definition(
        self,
        definition: RecurringWorkflowDefinition,
    ) -> RecurringScheduleRuntimeSummary:
        """Return the current Temporal schedule timing/status projection."""

        if not definition.temporal_schedule_id:
            return _unscheduled_runtime_summary(definition)

        try:
            description = await self._adapter.describe_schedule(
                definition_id=definition.id
            )
        except ScheduleNotFoundError as exc:
            return RecurringScheduleRuntimeSummary(
                next_run_at=None,
                last_scheduled_for=definition.last_scheduled_for,
                last_dispatch_status=(
                    definition.last_dispatch_status
                    or RecurringWorkflowRunOutcome.DISPATCH_ERROR.value
                ),
                last_dispatch_error=str(exc),
            )
        except ScheduleAdapterError as exc:
            logger.warning(
                "Failed to describe recurring schedule %s for runtime summary: %s",
                definition.id,
                exc,
            )
            return _stored_runtime_summary(definition)

        return _runtime_summary_from_schedule(definition, description)

    async def runtime_summaries_for_definitions(
        self,
        definitions: Iterable[RecurringWorkflowDefinition],
    ) -> dict[UUID, RecurringScheduleRuntimeSummary]:
        """Return each definition's schedule state from one Temporal listing.

        One listing replaces a describe per schedule, so the list reads the
        same Temporal state for every page, sort and filter without one call
        per schedule. The listing is eventually consistent: a schedule it
        lacks (just created, or gone) is described on its own, which keeps
        the not-found result; at most ``_RUNTIME_SUMMARY_DESCRIBES`` describes
        are outstanding, and cancelling the call cancels them. When Temporal
        cannot list, every schedule shows its stored fields, as one that
        cannot be described does.
        """

        definition_list = list(definitions)
        listing: Mapping[str, object] | None = {}
        if any(definition.temporal_schedule_id for definition in definition_list):
            try:
                listing = await self._adapter.list_schedules_by_id()
            except ScheduleAdapterError as exc:
                logger.warning(
                    "Failed to list recurring schedules for runtime summaries: %s",
                    exc,
                )
                listing = None

        summaries: dict[UUID, RecurringScheduleRuntimeSummary] = {}
        unlisted: list[RecurringWorkflowDefinition] = []
        for definition in definition_list:
            if not definition.temporal_schedule_id:
                summaries[definition.id] = _unscheduled_runtime_summary(definition)
                continue
            if listing is None:
                summaries[definition.id] = _stored_runtime_summary(definition)
                continue
            listed = listing.get(make_schedule_id(definition.id))
            # Servers without advanced visibility list schedules bare.
            if (
                _object_value(listed, "schedule") is not None
                and _object_value(listed, "info") is not None
            ):
                summaries[definition.id] = _runtime_summary_from_schedule(
                    definition, listed
                )
            else:
                unlisted.append(definition)

        pending = iter(unlisted)

        async def describe_pending() -> None:
            for definition in pending:
                summaries[definition.id] = await self.runtime_summary_for_definition(
                    definition
                )

        async with asyncio.TaskGroup() as group:
            for _ in range(min(_RUNTIME_SUMMARY_DESCRIBES, len(unlisted))):
                group.create_task(describe_pending())
        return {definition.id: summaries[definition.id] for definition in definition_list}

__all__ = [
    "DATABASE_LIST_SORTS",
    "RecurringListQuery",
    "RecurringScheduleRuntimeSummary",
    "RecurringWorkflowAuthorizationError",
    "RecurringWorkflowConflictError",
    "RecurringWorkflowNotFoundError",
    "RecurringWorkflowValidationError",
    "RecurringWorkflowsService",
    "ScheduleRunExecution",
]
