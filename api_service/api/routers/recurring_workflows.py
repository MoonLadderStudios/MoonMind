"""REST router for recurring workflow schedules."""

from __future__ import annotations

import base64
import binascii
import copy
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.auth_providers import get_instance_access
from api_service.db.base import get_async_session
from api_service.db.models import RecurringWorkflowDefinition, RecurringWorkflowRun
from api_service.services.provider_profile_runtime import (
    ProviderProfileRuntimeMismatchError,
)
from api_service.services.recurring_workflows_service import (
    DATABASE_LIST_SORTS,
    RecurringListQuery,
    RecurringScheduleRuntimeSummary,
    RecurringWorkflowAuthorizationError,
    RecurringWorkflowConflictError,
    RecurringWorkflowNotFoundError,
    RecurringWorkflowsService,
    RecurringWorkflowValidationError,
    ScheduleRunExecution,
    _normalize_target,
)
from api_service.temporal_client import get_temporal_client_adapter
from moonmind.schemas.temporal_models import ObjectiveOutcomeValue
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.resource_owner import admitted_owner_id
from moonmind.workflows.recurring.agent_selection import saved_provider_profile_ref
from moonmind.workflows.temporal.client import TemporalClientAdapter

router = APIRouter(prefix="/api/recurring-workflows", tags=["recurring-workflows"])
logger = logging.getLogger(__name__)
_MIN_AWARE_DATETIME = datetime.min.replace(tzinfo=UTC)
# List sorts that read the saved target, and ones that read schedule state.
_TARGET_SORTS = frozenset({"providerProfile", "target", "repository"})
_RUNTIME_SORTS = frozenset({"state", "nextRunAt", "lastScheduledFor", "dispatch"})

class RecurringWorkflowActionPermissionsModel(BaseModel):
    """Action availability for a recurring schedule visible to the caller."""

    model_config = ConfigDict(populate_by_name=True)

    can_edit: bool = Field(..., alias="canEdit")
    can_run_now: bool = Field(..., alias="canRunNow")
    can_delete: bool = Field(False, alias="canDelete")
    disabled_reasons: dict[str, str] = Field(
        default_factory=dict, alias="disabledReasons"
    )

class RecurringWorkflowLastResultModel(BaseModel):
    """Optional execution projection for one schedule list row."""

    model_config = ConfigDict(populate_by_name=True)

    available: bool = True
    workflow_id: str | None = Field(None, alias="workflowId")
    ended_at: datetime | None = Field(None, alias="endedAt")
    state: str | None = None
    objective_outcome: ObjectiveOutcomeValue | None = Field(None, alias="objectiveOutcome")
    completion_disposition: Literal["gated_continuation"] | None = Field(
        None, alias="completionDisposition"
    )
    newer_run_going: bool = Field(False, alias="newerRunGoing")


class RecurringWorkflowDefinitionModel(BaseModel):
    """Serialized recurring schedule definition."""

    model_config = ConfigDict(populate_by_name=True)

    id: UUID = Field(..., alias="id")
    name: str = Field(..., alias="name")
    description: Optional[str] = Field(None, alias="description")
    enabled: bool = Field(..., alias="enabled")
    schedule_type: str = Field(..., alias="scheduleType")
    cron: str = Field(..., alias="cron")
    timezone: str = Field(..., alias="timezone")
    next_run_at: Optional[datetime] = Field(None, alias="nextRunAt")
    last_scheduled_for: Optional[datetime] = Field(None, alias="lastScheduledFor")
    last_result: RecurringWorkflowLastResultModel | None = Field(None, alias="lastResult")
    last_dispatch_status: Optional[str] = Field(None, alias="lastDispatchStatus")
    last_dispatch_error: Optional[str] = Field(None, alias="lastDispatchError")
    provider_readiness_wait: Optional[dict[str, Any]] = Field(None, alias="providerReadinessWait")
    temporal_schedule_id: Optional[str] = Field(None, alias="temporalScheduleId")
    owner_user_id: Optional[UUID] = Field(None, alias="ownerUserId")
    scope_type: str = Field(..., alias="scopeType")
    scope_ref: Optional[str] = Field(None, alias="scopeRef")
    provider_profile: Optional[str] = Field(None, alias="providerProfile")
    target: dict[str, Any] = Field(default_factory=dict, alias="target")
    policy: dict[str, Any] = Field(default_factory=dict, alias="policy")
    permissions: RecurringWorkflowActionPermissionsModel = Field(
        ..., alias="permissions"
    )
    actions: RecurringWorkflowActionPermissionsModel = Field(..., alias="actions")
    version: int = Field(..., alias="version")
    created_at: datetime = Field(..., alias="createdAt")
    updated_at: datetime = Field(..., alias="updatedAt")

class RecurringWorkflowDefinitionListResponse(BaseModel):
    """List response for recurring definitions."""

    model_config = ConfigDict(populate_by_name=True)

    items: list[RecurringWorkflowDefinitionModel] = Field(
        default_factory=list, alias="items"
    )
    count: int = Field(0, alias="count")
    next_page_token: Optional[str] = Field(None, alias="nextPageToken")
    active_count: Optional[int] = Field(None, alias="activeCount")
    next_24h_count: Optional[int] = Field(None, alias="next24hCount")
    attention_count: Optional[int] = Field(None, alias="attentionCount")

class RecurringWorkflowRunExecutionModel(BaseModel):
    """Recorded lifecycle of the execution a run dispatched."""

    model_config = ConfigDict(populate_by_name=True)

    state: str = Field(..., alias="state")
    objective_outcome: ObjectiveOutcomeValue | None = Field(
        None, alias="objectiveOutcome"
    )
    completion_disposition: Literal["gated_continuation"] | None = Field(
        None, alias="completionDisposition"
    )

class RecurringWorkflowRunModel(BaseModel):
    """Serialized recurring run history record."""

    model_config = ConfigDict(populate_by_name=True)

    id: UUID = Field(..., alias="id")
    definition_id: UUID = Field(..., alias="definitionId")
    scheduled_for: datetime = Field(..., alias="scheduledFor")
    trigger: str = Field(..., alias="trigger")
    # Dispatch result (pending_dispatch, enqueued, skipped, dispatch_error),
    # not the execution outcome; see ``execution``.
    outcome: str = Field(..., alias="outcome")
    dispatch_attempts: int = Field(..., alias="dispatchAttempts")
    dispatch_after: Optional[datetime] = Field(None, alias="dispatchAfter")
    started_at: Optional[datetime] = Field(None, alias="startedAt")
    temporal_workflow_id: Optional[str] = Field(None, alias="temporalWorkflowId")
    temporal_run_id: Optional[str] = Field(None, alias="temporalRunId")
    message: Optional[str] = Field(None, alias="message")
    created_at: datetime = Field(..., alias="createdAt")
    updated_at: datetime = Field(..., alias="updatedAt")
    execution: Optional[RecurringWorkflowRunExecutionModel] = Field(
        None, alias="execution"
    )

class RecurringWorkflowRunListResponse(BaseModel):
    """List response for recurring run history."""

    model_config = ConfigDict(populate_by_name=True)

    items: list[RecurringWorkflowRunModel] = Field(default_factory=list, alias="items")

class CreateRecurringWorkflowRequest(BaseModel):
    """Request payload for creating recurring schedules."""

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., alias="name")
    description: Optional[str] = Field(None, alias="description")
    enabled: bool = Field(True, alias="enabled")
    schedule_type: Literal["cron"] = Field("cron", alias="scheduleType")
    cron: str = Field(..., alias="cron")
    timezone: str = Field("UTC", alias="timezone")
    scope_type: Literal["personal", "global"] = Field("personal", alias="scopeType")
    scope_ref: Optional[str] = Field(None, alias="scopeRef")
    target: dict[str, Any] = Field(default_factory=dict, alias="target")
    policy: dict[str, Any] = Field(default_factory=dict, alias="policy")


class RecurringAgentSelectionModel(BaseModel):
    """Agent selection that replaces the one a schedule was authored with.

    Field presence is the intent: ``modelTier`` follows a profile tier, a
    ``model``/``effort`` pair is Custom (null means Runtime default), and an
    omitted part keeps what the schedule saved.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    profile_id: Optional[str] = Field(None, alias="profileId", min_length=1)
    model_tier: Optional[int] = Field(None, alias="modelTier", ge=1)
    model: Optional[str] = Field(None, alias="model")
    effort: Optional[str] = Field(None, alias="effort")


class RecurringAssessmentProposalRequest(BaseModel):
    """A schedule edit to review before it replaces assessment authority."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    authorization_ref: str = Field(..., alias="authorizationRef", min_length=1)
    target: Optional[dict[str, Any]] = Field(None, alias="target")
    runtime: Optional[RecurringAgentSelectionModel] = Field(None, alias="runtime")


class UpdateRecurringWorkflowRequest(BaseModel):
    """Request payload for updating recurring schedules."""

    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = Field(None, alias="name")
    description: Optional[str] = Field(None, alias="description")
    enabled: Optional[bool] = Field(None, alias="enabled")
    cron: Optional[str] = Field(None, alias="cron")
    timezone: Optional[str] = Field(None, alias="timezone")
    scope_ref: Optional[str] = Field(None, alias="scopeRef")
    target: Optional[dict[str, Any]] = Field(None, alias="target")
    runtime: Optional[RecurringAgentSelectionModel] = Field(None, alias="runtime")
    policy: Optional[dict[str, Any]] = Field(None, alias="policy")
    version: int = Field(..., ge=1, alias="version")


async def _get_service(
    session: AsyncSession = Depends(get_async_session),
    temporal_client_adapter: TemporalClientAdapter = Depends(get_temporal_client_adapter),
    user: OperatorAdmission = Depends(get_instance_access),
) -> RecurringWorkflowsService:
    return RecurringWorkflowsService(
        session,
        temporal_client_adapter=temporal_client_adapter,
        owner_id=admitted_owner_id(user),
    )

def _serialize_definition(
    definition: RecurringWorkflowDefinition,
    runtime_summary: RecurringScheduleRuntimeSummary | None = None,
    action_permissions: RecurringWorkflowActionPermissionsModel | None = None,
    last_result: RecurringWorkflowLastResultModel | None = None,
) -> RecurringWorkflowDefinitionModel:
    permissions = action_permissions or RecurringWorkflowActionPermissionsModel(
        can_edit=True,
        can_run_now=True,
        can_delete=True,
    )
    return RecurringWorkflowDefinitionModel(
        id=definition.id,
        name=definition.name,
        description=definition.description,
        enabled=definition.enabled,
        schedule_type=definition.schedule_type.value,
        cron=definition.cron,
        timezone=definition.timezone,
        next_run_at=_effective_value(definition, runtime_summary, "next_run_at"),
        last_result=last_result,
        last_scheduled_for=_effective_value(
            definition, runtime_summary, "last_scheduled_for"
        ),
        last_dispatch_status=_effective_value(
            definition, runtime_summary, "last_dispatch_status"
        ),
        last_dispatch_error=_effective_value(
            definition, runtime_summary, "last_dispatch_error"
        ),
        provider_readiness_wait=getattr(definition, "provider_readiness_wait", None),
        temporal_schedule_id=definition.temporal_schedule_id,
        owner_user_id=definition.owner_user_id,
        scope_type=definition.scope_type.value,
        scope_ref=definition.scope_ref,
        provider_profile=_definition_provider_profile(definition) or None,
        target=dict(definition.target or {}),
        policy=dict(definition.policy or {}),
        permissions=permissions,
        actions=permissions,
        version=int(definition.version or 1),
        created_at=definition.created_at,
        updated_at=definition.updated_at,
    )

def _action_permissions_for_definition(
    definition: RecurringWorkflowDefinition,
) -> RecurringWorkflowActionPermissionsModel:
    # A definition reaches here only for its owner, who may do everything with
    # it. Execution-state and approval validation stay at their boundaries.
    return RecurringWorkflowActionPermissionsModel(
        can_edit=True,
        can_run_now=True,
        can_delete=True,
        disabled_reasons={},
    )

def _serialize_run(
    run: RecurringWorkflowRun,
    *,
    execution: ScheduleRunExecution | None = None,
) -> RecurringWorkflowRunModel:
    return RecurringWorkflowRunModel(
        id=run.id,
        definition_id=run.definition_id,
        scheduled_for=run.scheduled_for,
        trigger=run.trigger.value,
        outcome=run.outcome.value,
        dispatch_attempts=run.dispatch_attempts,
        dispatch_after=run.dispatch_after,
        started_at=execution.started_at if execution else None,
        temporal_workflow_id=run.temporal_workflow_id,
        temporal_run_id=run.temporal_run_id,
        message=run.message,
        created_at=run.created_at,
        updated_at=run.updated_at,
        execution=(
            RecurringWorkflowRunExecutionModel(
                state=execution.state,
                objective_outcome=execution.objective_outcome,
                completion_disposition=execution.completion_disposition,
            )
            if execution
            else None
        ),
    )

def _log_route_exception(
    *, action: str, definition_id: UUID | None, user_id: UUID | None, exc: Exception
) -> None:
    logger.exception(
        "Recurring workflow endpoint failed",
        extra={
            "action": action,
            "definition_id": str(definition_id) if definition_id else None,
            "user_id": str(user_id) if user_id else None,
            "error_type": type(exc).__name__,
        },
    )

def _audit_schedule_action(
    *,
    action: str,
    outcome: str,
    user_id: UUID | None,
    definition_id: UUID | None = None,
    scope: str | None = None,
) -> None:
    logger.info(
        "Recurring schedule audit",
        extra={
            "action": action,
            "outcome": outcome,
            "user_id": str(user_id) if user_id else None,
            "definition_id": str(definition_id) if definition_id else None,
            "scope": scope,
        },
    )

def _cursor_from_offset(offset: int) -> str:
    raw = f"offset:{max(0, offset)}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

def _offset_from_cursor(cursor: str | None) -> int:
    raw = str(cursor or "").strip()
    if not raw:
        return 0
    try:
        padded = raw + ("=" * (-len(raw) % 4))
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_recurring_cursor",
                "message": "Recurring schedule cursor is invalid.",
            },
        )
    prefix = "offset:"
    if not decoded.startswith(prefix):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_recurring_cursor",
                "message": "Recurring schedule cursor is invalid.",
            },
        )
    try:
        return max(0, int(decoded[len(prefix) :]))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_recurring_cursor",
                "message": "Recurring schedule cursor is invalid.",
            },
        )

def _definition_repository(definition: RecurringWorkflowDefinition) -> str:
    target = dict(definition.target or {})
    job = target.get("job")
    if isinstance(job, dict):
        payload = job.get("payload")
        if isinstance(payload, dict):
            repository = payload.get("repository")
            if isinstance(repository, str):
                return repository
    initial_parameters = target.get("initialParameters")
    if isinstance(initial_parameters, dict):
        repository = initial_parameters.get("repository")
        if isinstance(repository, str):
            return repository
    repository = target.get("repository")
    return repository if isinstance(repository, str) else ""

def _definition_provider_profile(definition: RecurringWorkflowDefinition) -> str:
    """Return the Provider Profile the list shows, filters, and sorts by.

    What admission resolved outranks the selection it came from. An Agent
    Profile's own ``profileId`` is never a Provider Profile.
    """

    def mapping(value: object) -> Mapping[str, Any]:
        return value if isinstance(value, Mapping) else {}

    target = dict(definition.target or {})
    parameters = mapping(
        target.get("initialParameters")
        or target.get("initial_parameters")
        or mapping(target.get("job")).get("payload")
    )
    workflow = mapping(parameters.get("workflow") or parameters.get("task"))
    runtime = mapping(workflow.get("runtime"))
    candidates = (
        mapping(parameters.get("agentProfileSnapshot")).get("providerProfileRef"),
        parameters.get("profileId"),
        saved_provider_profile_ref({**target, "initialParameters": parameters}),
        mapping(runtime.get("agentProfile")).get("providerProfileRef"),
        mapping(parameters.get("agentProfile")).get("providerProfileRef"),
    )
    return next((ref for value in candidates if (ref := str(value or "").strip())), "")

def _definition_target_kind(definition: RecurringWorkflowDefinition) -> str:
    target = dict(definition.target or {})
    raw = target.get("kind") or target.get("workflowType") or target.get("workflow_type")
    return str(raw or "")

def _definition_target_label(definition: RecurringWorkflowDefinition) -> str:
    target = dict(definition.target or {})
    if not str(target.get("kind") or "").strip():
        return "Queue task"
    raw = _definition_target_kind(definition)
    if not raw:
        return "Queue task"
    short = raw.rsplit(".", maxsplit=1)[-1]
    return " ".join(part for part in short.replace("_", " ").split() if part).title()

def _effective_value(
    definition: RecurringWorkflowDefinition,
    runtime_summary: RecurringScheduleRuntimeSummary | None,
    field_name: str,
) -> Any:
    """Read a schedule field the way its row shows it.

    A Temporal summary, when there is one, is the schedule's state, including
    an explicitly absent time: a paused or missing schedule has no next run,
    whatever was stored. Only a schedule without a summary shows its stored
    fields. Rows, filters, sort keys and metrics all read through here.
    """

    source = runtime_summary if runtime_summary is not None else definition
    return getattr(source, field_name)

def _utc(value: datetime | None) -> datetime | None:
    # SQLite returns stored times without their zone; they were saved as UTC.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value

def _definition_state(
    definition: RecurringWorkflowDefinition,
    runtime_summary: RecurringScheduleRuntimeSummary | None,
) -> str:
    if not definition.enabled:
        return "paused"
    status_value = _effective_value(definition, runtime_summary, "last_dispatch_status")
    raw = str(status_value or "").lower()
    return "attention" if raw == "deferred" or "error" in raw or "failed" in raw else "active"

def _definition_state_label(
    definition: RecurringWorkflowDefinition,
    runtime_summary: RecurringScheduleRuntimeSummary | None,
) -> str:
    state = _definition_state(definition, runtime_summary)
    if state == "attention":
        if _effective_value(definition, runtime_summary, "last_dispatch_status") == "deferred":
            return "Waiting for provider"
        return "Needs attention"
    return "Active" if state == "active" else "Paused"

def _contains(value: object, needle: str) -> bool:
    if not needle:
        return True
    return needle.lower() in str(value or "").lower()

def _matches_saved_filters(
    definition: RecurringWorkflowDefinition,
    *,
    provider_profile: str,
    target: str,
    repository: str,
    updated: str,
) -> bool:
    """Filters on saved fields the database does not evaluate.

    A filter left empty reads nothing, so a narrow row without its target
    passes the ones that need it.
    """

    checks = (
        (provider_profile, lambda: _definition_provider_profile(definition)),
        (
            target,
            lambda: f"{_definition_target_kind(definition)} "
            f"{_definition_target_label(definition)}",
        ),
        (repository, lambda: _definition_repository(definition)),
        (updated, lambda: definition.updated_at),
    )
    return all(_contains(value(), needle) for needle, value in checks if needle)

def _matches_runtime_filters(
    definition: RecurringWorkflowDefinition,
    runtime_summary: RecurringScheduleRuntimeSummary | None,
    *,
    state: str,
    next_run: str,
    last_scheduled: str,
    dispatch: str,
) -> bool:
    return (
        _contains(
            f"{_definition_state(definition, runtime_summary)} "
            f"{_definition_state_label(definition, runtime_summary)}",
            state,
        )
        and _contains(
            _effective_value(definition, runtime_summary, "next_run_at"), next_run
        )
        and _contains(
            _effective_value(definition, runtime_summary, "last_scheduled_for"),
            last_scheduled,
        )
        and _contains(
            f"{_effective_value(definition, runtime_summary, 'last_dispatch_status') or ''} "
            f"{_effective_value(definition, runtime_summary, 'last_dispatch_error') or ''}",
            dispatch,
        )
    )

def _recurring_metrics(
    definitions: list[RecurringWorkflowDefinition],
    runtime_summaries: dict[UUID, RecurringScheduleRuntimeSummary],
) -> tuple[int, int, int]:
    now = datetime.now(UTC)
    next_24h_end = now + timedelta(hours=24)
    active = 0
    next_24h = 0
    attention = 0
    for definition in definitions:
        runtime_summary = runtime_summaries.get(definition.id)
        if definition.enabled:
            active += 1
        if _definition_state(definition, runtime_summary) == "attention":
            attention += 1
        next_run = _utc(_effective_value(definition, runtime_summary, "next_run_at"))
        if (
            definition.enabled
            and next_run is not None
            and now <= next_run <= next_24h_end
        ):
            next_24h += 1
    return active, next_24h, attention

def _recurring_sort_value(
    definition: RecurringWorkflowDefinition,
    runtime_summary: RecurringScheduleRuntimeSummary | None,
    sort: str,
) -> Any:
    if sort == "name":
        return definition.name.lower()
    if sort == "state":
        return _definition_state(definition, runtime_summary)
    if sort == "providerProfile":
        return _definition_provider_profile(definition).lower()
    if sort == "target":
        return _definition_target_kind(definition).lower()
    if sort == "repository":
        return _definition_repository(definition).lower()
    if sort == "cron":
        return definition.cron
    if sort == "timezone":
        return definition.timezone
    if sort == "nextRunAt":
        return (
            _utc(_effective_value(definition, runtime_summary, "next_run_at"))
            or _MIN_AWARE_DATETIME
        )
    if sort == "lastScheduledFor":
        return (
            _utc(_effective_value(definition, runtime_summary, "last_scheduled_for"))
            or _MIN_AWARE_DATETIME
        )
    if sort == "dispatch":
        return str(
            _effective_value(definition, runtime_summary, "last_dispatch_status") or ""
        ).lower()
    return _utc(definition.updated_at) or _MIN_AWARE_DATETIME

def _map_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, ProviderProfileRuntimeMismatchError):
        # Provider Profiles are runtime-owned launch contracts; the shared
        # invariant raises one error contract for every authoring boundary.
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.detail,
        )
    if isinstance(exc, RecurringWorkflowNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "recurring_workflow_not_found",
                "message": str(exc),
            },
        )
    if isinstance(exc, RecurringWorkflowAuthorizationError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "recurring_workflow_forbidden",
                "message": str(exc),
            },
        )
    if isinstance(exc, RecurringWorkflowConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "recurring_workflow_version_conflict",
                "message": str(exc),
            },
        )
    if isinstance(exc, RecurringWorkflowValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={
            "code": "recurring_workflow_internal_error",
            "message": "Unexpected recurring workflow error.",
        },
    )


@router.get("", response_model=RecurringWorkflowDefinitionListResponse)
async def list_recurring_workflows(
    *,
    scope: Literal["personal", "global"] = Query("personal"),
    limit: int = Query(200, ge=1, le=500),
    cursor: Optional[str] = Query(None),
    sort: Literal[
        "updatedAt",
        "name",
        "state",
        "providerProfile",
        "target",
        "repository",
        "cron",
        "timezone",
        "nextRunAt",
        "lastScheduledFor",
        "dispatch",
    ] = Query("updatedAt"),
    sort_dir: Literal["asc", "desc"] = Query("desc", alias="sortDir"),
    schedule: str = Query("", max_length=160),
    state: str = Query("", max_length=160),
    provider_profile: str = Query("", max_length=160, alias="providerProfile"),
    target: str = Query("", max_length=160),
    repository: str = Query("", max_length=160),
    cadence: str = Query("", max_length=160),
    next_run: str = Query("", max_length=160, alias="nextRun"),
    last_scheduled: str = Query("", max_length=160, alias="lastScheduled"),
    dispatch: str = Query("", max_length=160),
    updated: str = Query("", max_length=160),
    service: RecurringWorkflowsService = Depends(_get_service),
    user: OperatorAdmission = Depends(get_instance_access),
) -> RecurringWorkflowDefinitionListResponse:
    # The service holds only the admitted owner's schedules. The deprecated
    # ``scope`` value is accepted for frontend compat (?scope=personal) and
    # ignored.
    _ = (scope, user)

    offset = _offset_from_cursor(cursor)
    page_size = max(1, min(int(limit), 500))
    descending = sort_dir == "desc"
    # Every sort and filter orders, pages and counts the same matching rows,
    # from one read of their Temporal state, so changing only the sort or
    # adding a filter that matches every row changes neither order nor metrics.
    # The database applies the Schedule and Cadence filters; only the page
    # loads whole definitions.
    query = RecurringListQuery(schedule=schedule, cadence=cadence)
    saved_filters = {
        "provider_profile": provider_profile,
        "target": target,
        "repository": repository,
        "updated": updated,
    }
    runtime_filters = {
        "state": state,
        "next_run": next_run,
        "last_scheduled": last_scheduled,
        "dispatch": dispatch,
    }
    by_runtime = sort in _RUNTIME_SORTS or any(runtime_filters.values())
    if sort in DATABASE_LIST_SORTS and not by_runtime and not any(saved_filters.values()):
        count, active_count = await service.count_matching_definitions(query)
        page_items = await service.list_definition_page(
            query, sort=sort, descending=descending, offset=offset, limit=page_size
        )
        # Only enabled schedules can be due or need attention, so the other
        # rows need their schedule state only on the page.
        outlines = await service.list_definition_outlines(query, enabled_only=True)
        outlined = {item.id for item in outlines}
        runtime_summaries = await service.runtime_summaries_for_definitions(
            [*outlines, *(item for item in page_items if item.id not in outlined)]
        )
        _, next_24h_count, attention_count = _recurring_metrics(
            outlines, runtime_summaries
        )
    else:
        outlines = [
            item
            for item in await service.list_definition_outlines(
                query,
                with_target=sort in _TARGET_SORTS
                or any((provider_profile, target, repository)),
            )
            if _matches_saved_filters(item, **saved_filters)
        ]
        runtime_summaries = {}
        if by_runtime:
            runtime_summaries = await service.runtime_summaries_for_definitions(
                outlines
            )
            outlines = [
                item
                for item in outlines
                if _matches_runtime_filters(
                    item, runtime_summaries.get(item.id), **runtime_filters
                )
            ]
        outlines.sort(
            key=lambda item: (
                _recurring_sort_value(item, runtime_summaries.get(item.id), sort),
                str(item.id),
            ),
            reverse=descending,
        )
        page_ids = [item.id for item in outlines[offset : offset + page_size]]
        if not by_runtime:
            shown = set(page_ids)
            runtime_summaries = await service.runtime_summaries_for_definitions(
                [item for item in outlines if item.enabled or item.id in shown]
            )
        count = len(outlines)
        active_count, next_24h_count, attention_count = _recurring_metrics(
            outlines, runtime_summaries
        )
        page_items = await service.definitions_by_id(page_ids)

    try:
        read_results = await service.last_results_for_definitions(item.id for item in page_items)
        last_results = {
            definition_id: RecurringWorkflowLastResultModel(
                workflow_id=result.workflow_id,
                ended_at=_utc(result.ended_at),
                state=result.state,
                objective_outcome=result.objective_outcome,
                completion_disposition=result.completion_disposition,
                newer_run_going=result.newer_run_going,
            )
            for definition_id, result in read_results.items()
        }
    except Exception:
        logger.warning("Recurring last result projection unavailable", exc_info=True)
        last_results = {}

    next_offset = offset + page_size
    next_page_token = _cursor_from_offset(next_offset) if next_offset < count else None
    return RecurringWorkflowDefinitionListResponse(
        items=[
            _serialize_definition(
                item,
                runtime_summary=runtime_summaries.get(item.id),
                action_permissions=_action_permissions_for_definition(item),
                last_result=last_results.get(
                    item.id, RecurringWorkflowLastResultModel(available=False)
                ),
            )
            for item in page_items
        ],
        count=count,
        next_page_token=next_page_token,
        active_count=active_count,
        next_24h_count=next_24h_count,
        attention_count=attention_count,
    )


@router.post(
    "",
    response_model=RecurringWorkflowDefinitionModel,
    status_code=status.HTTP_201_CREATED,
)
async def create_recurring_workflow(
    payload: CreateRecurringWorkflowRequest,
    service: RecurringWorkflowsService = Depends(_get_service),
    session: AsyncSession = Depends(get_async_session),
    user: OperatorAdmission = Depends(get_instance_access),
) -> RecurringWorkflowDefinitionModel:
    # The service records the admitted owner. Stored scope_type and
    # ``owner_user_id`` are account-era provenance.
    owner_user_id = None

    try:
        # Only new authoring reads today's defaults. Updates, deployment
        # refresh and occurrences keep their recorded service-owned targets.
        from api_service.api.routers.executions import (
            _recurring_workflow_payload,
            _resolve_recurring_runtime_selection,
        )
        from api_service.services.assessment_engagements import AUTHORITY_KEYS

        target = copy.deepcopy(payload.target)
        parameters = target.get("initialParameters", target.get("initial_parameters"))
        assessment_already_admitted = False
        if isinstance(parameters, dict) and any(
            parameters.get(key) is not None for key in AUTHORITY_KEYS
        ):
            # Review the authored request before runtime/default resolution
            # adds server-owned fields. Only this successful admission permits
            # create_definition to retain the stamped scope afterward.
            target = await service._admit_target_inputs(target, actor=user)
            assessment_already_admitted = True
        selection = await _resolve_recurring_runtime_selection(
            target, session=session, user=user
        )
        if selection is not None:
            metadata, runtime_intent, _, _, _ = selection
            parameters = target.get("initialParameters")
            if parameters is None:
                parameters = target.get("initial_parameters")
            if parameters is None:
                parameters = target["initialParameters"] = {}
            if isinstance(parameters, dict):
                runtime_was_authored = (
                    metadata["runtimeCutover"]["selectionSource"] == "authored"
                )
                # Fill canonical defaults without erasing any authored runtime
                # evidence. The service owns final admission and model intent.
                current_runtime = parameters.get("targetRuntime")
                if not runtime_was_authored or not (
                    isinstance(current_runtime, str) and current_runtime.strip()
                ):
                    parameters["targetRuntime"] = metadata["targetRuntime"]
                if not runtime_was_authored:
                    parameters["runtimeCutover"] = metadata["runtimeCutover"]
                if metadata.get("profileId") and not parameters.get("profileId"):
                    parameters["profileId"] = metadata["profileId"]
                task_key, task = _recurring_workflow_payload(parameters)
                if task_key is not None:
                    runtime = dict(runtime_intent)
                    mode = runtime.get("mode")
                    if not runtime_was_authored or not (
                        isinstance(mode, str) and mode.strip()
                    ):
                        runtime["mode"] = metadata["targetRuntime"]
                    task["runtime"] = runtime
                    parameters[task_key] = task
        definition = await service.create_definition(
            name=payload.name,
            description=payload.description,
            enabled=payload.enabled,
            schedule_type=payload.schedule_type,
            cron=payload.cron,
            timezone=payload.timezone,
            scope_type=payload.scope_type,
            scope_ref=payload.scope_ref,
            owner_user_id=owner_user_id,
            target=target,
            policy=payload.policy,
            agent_profile_selection=(
                payload.target.get("agentProfile")
                if isinstance(payload.target.get("agentProfile"), dict)
                else None
            ),
            actor=user,
            assessment_already_admitted=assessment_already_admitted,
        )
    except Exception as exc:  # pragma: no cover - thin mapping layer
        _log_route_exception(
            action="create_recurring_workflow",
            definition_id=None,
            user_id=owner_user_id if isinstance(owner_user_id, UUID) else None,
            exc=exc,
        )
        _audit_schedule_action(
            action="recurring_schedule.create",
            outcome="failure",
            user_id=owner_user_id if isinstance(owner_user_id, UUID) else None,
            scope=payload.scope_type,
        )
        raise _map_error(exc) from exc

    _audit_schedule_action(
        action="recurring_schedule.create",
        outcome="success",
        user_id=owner_user_id if isinstance(owner_user_id, UUID) else None,
        definition_id=definition.id,
        scope=definition.scope_type.value,
    )
    return _serialize_definition(
        definition,
        action_permissions=_action_permissions_for_definition(definition),
    )


@router.get("/{definition_id}", response_model=RecurringWorkflowDefinitionModel)
async def get_recurring_workflow(
    definition_id: UUID,
    service: RecurringWorkflowsService = Depends(_get_service),
    user: OperatorAdmission = Depends(get_instance_access),
) -> RecurringWorkflowDefinitionModel:
    try:
        definition = await service.get_definition(definition_id)
        runtime_summary = await service.runtime_summary_for_definition(definition)
    except Exception as exc:  # pragma: no cover - thin mapping layer
        _log_route_exception(
            action="get_recurring_workflow",
            definition_id=definition_id,
            user_id=None,
            exc=exc,
        )
        raise _map_error(exc) from exc
    return _serialize_definition(
        definition,
        runtime_summary=runtime_summary,
        action_permissions=_action_permissions_for_definition(definition),
    )


async def _target_with_agent_selection(
    saved_target: dict[str, Any],
    selection: RecurringAgentSelectionModel,
    *,
    session: AsyncSession,
    user: OperatorAdmission,
) -> dict[str, Any]:
    """Author ``saved_target`` with ``selection`` and resolve it like creation.

    The operator chose a Provider Profile or model for future runs, so the
    target goes back through the selection owner new schedules use: it picks
    the Backend that profile runs on and resolves the model against the
    profile's current tiers. The service then compiles the launch plan.
    """
    from api_service.api.routers.executions import (
        _resolve_recurring_runtime_metadata,
        _stamp_recurring_runtime_metadata,
    )
    from moonmind.workflows.recurring.agent_selection import (
        ScheduleAgentSelectionError,
        replace_schedule_agent_selection,
    )

    try:
        target = replace_schedule_agent_selection(
            saved_target, selection.model_dump(by_alias=True, exclude_unset=True)
        )
    except ScheduleAgentSelectionError as exc:
        raise RecurringWorkflowValidationError(str(exc)) from exc
    metadata = await _resolve_recurring_runtime_metadata(
        target, session=session, user=user
    )
    if not metadata:
        raise RecurringWorkflowValidationError(
            "an agent selection applies only to MoonMind.UserWorkflow schedules"
        )
    _stamp_recurring_runtime_metadata(target["initialParameters"], metadata)
    return target


async def _edited_target(
    definition: Any,
    target: dict[str, Any] | None,
    selection: RecurringAgentSelectionModel | None,
    *,
    session: AsyncSession,
    user: OperatorAdmission,
) -> dict[str, Any] | None:
    """The replacement target an edit submits, or None when it keeps the saved one."""

    if selection is None:
        return target
    return await _target_with_agent_selection(
        _normalize_target(definition.target if target is None else target),
        selection,
        session=session,
        user=user,
    )


@router.post("/{definition_id}/assessment-proposal")
async def review_recurring_assessment_proposal(
    definition_id: UUID,
    payload: RecurringAssessmentProposalRequest,
    service: RecurringWorkflowsService = Depends(_get_service),
    session: AsyncSession = Depends(get_async_session),
    user: OperatorAdmission = Depends(get_instance_access),
) -> dict[str, Any]:
    """Compile the rules of engagement for a schedule edit as saving admits it.

    Runtime choices are part of the reviewed plan, and an agent selection
    changes the target here rather than in the form, so only this boundary
    can show the operator the proposal that edit will be held to.
    """
    try:
        definition = await service.get_definition(definition_id)
        target = await _edited_target(
            definition, payload.target, payload.runtime, session=session, user=user
        )
        return await service.review_assessment_target(
            definition.target if target is None else target,
            authorization_ref=payload.authorization_ref,
            actor=user,
        )
    except Exception as exc:  # pragma: no cover - thin mapping layer
        _log_route_exception(
            action="review_recurring_assessment_proposal",
            definition_id=definition_id,
            user_id=None,
            exc=exc,
        )
        raise _map_error(exc) from exc


@router.patch("/{definition_id}", response_model=RecurringWorkflowDefinitionModel)
async def update_recurring_workflow(
    definition_id: UUID,
    payload: UpdateRecurringWorkflowRequest,
    service: RecurringWorkflowsService = Depends(_get_service),
    session: AsyncSession = Depends(get_async_session),
    user: OperatorAdmission = Depends(get_instance_access),
) -> RecurringWorkflowDefinitionModel:
    user_id = getattr(user, "id", None)
    user_uuid = user_id if isinstance(user_id, UUID) else None
    try:
        definition = await service.get_definition(definition_id)
        target = await _edited_target(
            definition, payload.target, payload.runtime, session=session, user=user
        )
        updated = await service.update_definition(
            definition,
            name=payload.name,
            description=payload.description,
            enabled=payload.enabled,
            cron=payload.cron,
            timezone=payload.timezone,
            scope_ref=payload.scope_ref,
            target=target,
            policy=payload.policy,
            expected_version=payload.version,
            actor=user,
            replace_agent_selection=payload.runtime is not None,
        )
    except Exception as exc:  # pragma: no cover - thin mapping layer
        _log_route_exception(
            action="update_recurring_workflow",
            definition_id=definition_id,
            user_id=user_id if isinstance(user_id, UUID) else None,
            exc=exc,
        )
        _audit_schedule_action(
            action="recurring_schedule.update",
            outcome="failure",
            user_id=user_id if isinstance(user_id, UUID) else None,
            definition_id=definition_id,
        )
        raise _map_error(exc) from exc
    _audit_schedule_action(
        action="recurring_schedule.update",
        outcome="success",
        user_id=user_uuid,
        definition_id=updated.id,
        scope=updated.scope_type.value,
    )
    return _serialize_definition(
        updated,
        action_permissions=_action_permissions_for_definition(updated),
    )


@router.post(
    "/{definition_id}/run",
    response_model=RecurringWorkflowRunModel,
    status_code=status.HTTP_201_CREATED,
)
async def run_recurring_workflow_now(
    definition_id: UUID,
    idempotency_key: Annotated[UUID | None, Header()] = None,
    service: RecurringWorkflowsService = Depends(_get_service),
    user: OperatorAdmission = Depends(get_instance_access),
) -> RecurringWorkflowRunModel:
    user_id = getattr(user, "id", None)
    try:
        definition = await service.get_definition(definition_id)
        run = await service.create_manual_run(definition, request_id=idempotency_key)
    except Exception as exc:  # pragma: no cover - thin mapping layer
        _log_route_exception(
            action="run_recurring_workflow_now",
            definition_id=definition_id,
            user_id=user_id if isinstance(user_id, UUID) else None,
            exc=exc,
        )
        _audit_schedule_action(
            action="recurring_schedule.run_now",
            outcome="failure",
            user_id=user_id if isinstance(user_id, UUID) else None,
            definition_id=definition_id,
        )
        raise _map_error(exc) from exc
    _audit_schedule_action(
        action="recurring_schedule.run_now",
        outcome="success",
        user_id=user_id if isinstance(user_id, UUID) else None,
        definition_id=definition.id,
        scope=definition.scope_type.value,
    )
    return _serialize_run(run)


@router.delete("/{definition_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_recurring_workflow(
    definition_id: UUID,
    service: RecurringWorkflowsService = Depends(_get_service),
    user: OperatorAdmission = Depends(get_instance_access),
) -> Response:
    user_id = getattr(user, "id", None)
    try:
        definition = await service.get_definition(definition_id)
        await service.delete_definition(definition)
    except Exception as exc:  # pragma: no cover - thin mapping layer
        _log_route_exception(
            action="delete_recurring_workflow",
            definition_id=definition_id,
            user_id=user_id if isinstance(user_id, UUID) else None,
            exc=exc,
        )
        _audit_schedule_action(
            action="recurring_schedule.delete",
            outcome="failure",
            user_id=user_id if isinstance(user_id, UUID) else None,
            definition_id=definition_id,
        )
        raise _map_error(exc) from exc
    _audit_schedule_action(
        action="recurring_schedule.delete",
        outcome="success",
        user_id=user_id if isinstance(user_id, UUID) else None,
        definition_id=definition.id,
        scope=definition.scope_type.value,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{definition_id}/runs", response_model=RecurringWorkflowRunListResponse)
async def list_recurring_workflow_runs(
    definition_id: UUID,
    *,
    limit: int = Query(200, ge=1, le=500),
    service: RecurringWorkflowsService = Depends(_get_service),
    user: OperatorAdmission = Depends(get_instance_access),
) -> RecurringWorkflowRunListResponse:
    user_id = getattr(user, "id", None)
    try:
        definition = await service.get_definition(definition_id)
        runs = await service.list_runs(definition_id=definition.id, limit=limit)
        executions = await service.run_executions_by_workflow_id(
            item.temporal_workflow_id for item in runs if item.temporal_workflow_id
        )
    except Exception as exc:  # pragma: no cover - thin mapping layer
        _log_route_exception(
            action="list_recurring_workflow_runs",
            definition_id=definition_id,
            user_id=user_id if isinstance(user_id, UUID) else None,
            exc=exc,
        )
        raise _map_error(exc) from exc

    return RecurringWorkflowRunListResponse(
        items=[
            _serialize_run(
                item,
                execution=executions.get(str(item.temporal_workflow_id or "")),
            )
            for item in runs
        ]
    )
