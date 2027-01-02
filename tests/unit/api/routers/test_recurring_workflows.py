"""Router-level unit tests for recurring workflow endpoints."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.api.routers import recurring_workflows as recurring_router
from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    RecurringWorkflowDefinition,
    RecurringWorkflowRunOutcome,
    RecurringWorkflowRunTrigger,
    RecurringWorkflowScheduleType,
    RecurringWorkflowScopeType,
)
from api_service.services.recurring_workflows_service import (
    RecurringWorkflowConflictError,
    RecurringWorkflowsService,
    RecurringWorkflowValidationError,
    ScheduleRunExecution,
)

from moonmind.security.operator_admission import OperatorAdmission

LIST_DEFAULTS = {
    "cursor": None,
    "sort": "updatedAt",
    "sort_dir": "desc",
    "schedule": "",
    "state": "",
    "provider_profile": "",
    "target": "",
    "repository": "",
    "cadence": "",
    "next_run": "",
    "last_scheduled": "",
    "dispatch": "",
    "updated": "",
}

def _definition(**overrides):
    now = datetime.now(UTC)
    base = {
        "id": uuid4(),
        "name": "Daily Demo",
        "description": "description",
        "enabled": True,
        "schedule_type": RecurringWorkflowScheduleType.CRON,
        "cron": "0 9 * * *",
        "timezone": "UTC",
        "next_run_at": now,
        "last_scheduled_for": None,
        "last_dispatch_status": None,
        "last_dispatch_error": None,
        "owner_user_id": uuid4(),
        "scope_type": RecurringWorkflowScopeType.PERSONAL,
        "scope_ref": None,
        "target": {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {
                "workflow": {"instructions": "Test recurring workflow fixture."}
            },
        },
        "policy": {},
        "temporal_schedule_id": None,
        "version": 1,
        "created_at": now,
        "updated_at": now,
    }
    base.update(overrides)
    return SimpleNamespace(**base)

def _run(**overrides):
    now = datetime.now(UTC)
    base = {
        "id": uuid4(),
        "definition_id": uuid4(),
        "scheduled_for": now,
        "trigger": RecurringWorkflowRunTrigger.SCHEDULE,
        "outcome": RecurringWorkflowRunOutcome.PENDING_DISPATCH,
        "dispatch_attempts": 0,
        "dispatch_after": now,
        "queue_job_id": None,
        "queue_job_type": None,
        "temporal_workflow_id": None,
        "temporal_run_id": None,
        "message": None,
        "created_at": now,
        "updated_at": now,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_recurring_workflow_validation_error_maps_to_422() -> None:
    exc = recurring_router._map_error(
        RecurringWorkflowValidationError("target.workflowType is required")
    )

    assert exc.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert exc.detail == {
        "code": "invalid_recurring_workflow",
        "message": "target.workflowType is required",
    }


def test_recurring_workflow_version_conflict_maps_to_409() -> None:
    exc = recurring_router._map_error(
        RecurringWorkflowConflictError("refresh and retry")
    )

    assert exc.status_code == status.HTTP_409_CONFLICT
    assert exc.detail == {
        "code": "recurring_workflow_version_conflict",
        "message": "refresh and retry",
    }


@pytest.mark.asyncio
async def test_list_recurring_workflows_global_requires_operator(
    tmp_path: Path,
) -> None:
    # Single-user (#4351): global scope is instance-visible; no human-owner
    # gate. The shared admission boundary owns access. The deprecated scope
    # value is accepted but never partitions.
    mine = _stored_definition(name="Mine", schedule=False)
    theirs = _stored_definition(owner_id="someone-else", schedule=False)

    async with _listing_api(tmp_path, [mine, theirs], _CountingTemporal()) as get:
        response = await get(scope="global", limit=50)

    assert [row["id"] for row in response["items"]] == [str(mine.id)]
    assert response["count"] == 1

@pytest.mark.asyncio
async def test_list_recurring_workflows_uses_runtime_schedule_summary(
    tmp_path: Path,
) -> None:
    stale_next_run = datetime(2026, 6, 23, 13, tzinfo=UTC)
    live_next_run = datetime(2026, 6, 24, 13, tzinfo=UTC)
    last_scheduled_for = datetime(2026, 6, 23, 13, tzinfo=UTC)
    definition = _stored_definition(next_run_at=stale_next_run)
    temporal = _CountingTemporal(
        listed={
            definition.temporal_schedule_id: _listed_schedule(
                next_run=live_next_run,
                actions=[_started_action(last_scheduled_for)],
            )
        }
    )

    async with _listing_api(tmp_path, [definition], temporal) as get:
        response = await get(limit=50)

    [row] = response["items"]
    assert _aware(row["nextRunAt"]) == live_next_run
    assert _aware(row["lastScheduledFor"]) == last_scheduled_for
    assert row["lastDispatchStatus"] == "enqueued"
    assert row["permissions"] == {
        "canEdit": True,
        "canRunNow": True,
        "canDelete": True,
        "disabledReasons": {},
    }
    assert row["actions"] == row["permissions"]
    assert response["count"] == 1
    assert response["nextPageToken"] is None
    assert response["activeCount"] == 1
    assert temporal.list_calls == 1

@pytest.mark.asyncio
async def test_list_recurring_workflows_filters_sorts_and_returns_opaque_cursor(
    tmp_path: Path,
) -> None:
    def saved(name: str, repository: str, **fields):
        return _stored_definition(
            name=name,
            schedule=False,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {"repository": repository},
            },
            **fields,
        )

    definitions = [
        saved("Other schedule", "example/other"),
        saved(
            "Nightly Repo A",
            "MoonLadderStudios/MoonMind",
            updated_at=datetime(2026, 6, 20, 10, tzinfo=UTC),
        ),
        saved(
            "Nightly Repo B",
            "MoonLadderStudios/MoonMind",
            updated_at=datetime(2026, 6, 21, 10, tzinfo=UTC),
        ),
    ]
    query = {
        "limit": 1,
        "sort": "updatedAt",
        "sortDir": "asc",
        "schedule": "nightly",
        "state": "active",
        "target": "UserWorkflow",
        "repository": "MoonMind",
    }

    async with _listing_api(tmp_path, definitions, _CountingTemporal()) as get:
        first_page = await get(**query)
        second_page = await get(**query, cursor=first_page["nextPageToken"])

    assert first_page["count"] == 2
    assert [item["name"] for item in first_page["items"]] == ["Nightly Repo A"]
    assert first_page["nextPageToken"]
    assert second_page["count"] == 2
    assert [item["name"] for item in second_page["items"]] == ["Nightly Repo B"]
    assert second_page["nextPageToken"] is None


def _profile_schedule(name: str, profile_id: str | None):
    runtime = {"profileId": profile_id} if profile_id else {}
    return _stored_definition(
        name=name,
        schedule=False,
        target={
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {"workflow": {"runtime": runtime}},
        },
    )


@pytest.mark.asyncio
async def test_list_recurring_workflows_filters_by_provider_profile(
    tmp_path: Path,
) -> None:
    definitions = [
        _profile_schedule("Codex", "codex-primary"),
        _profile_schedule("Claude", "claude-primary"),
        _profile_schedule("Claude review", "Claude-Review"),
        _profile_schedule("Tool only", None),
    ]

    async with _listing_api(tmp_path, definitions, _CountingTemporal()) as get:
        response = await get(providerProfile="claude", sort="name", sortDir="asc")

    assert [item["name"] for item in response["items"]] == ["Claude", "Claude review"]
    assert response["count"] == 2


@pytest.mark.asyncio
async def test_list_recurring_workflows_sorts_by_provider_profile_across_pages(
    tmp_path: Path,
) -> None:
    definitions = [
        _profile_schedule("Codex", "codex-primary"),
        _profile_schedule("Tool only", None),
        _profile_schedule("Claude", "Claude-Primary"),
    ]

    async with _listing_api(tmp_path, definitions, _CountingTemporal()) as get:
        rows, pages = await _walk(
            get, sort="providerProfile", sortDir="desc", limit=1
        )

    assert [item["name"] for item in rows] == ["Codex", "Claude", "Tool only"]
    assert len(pages) == 3


@pytest.mark.parametrize(
    "target",
    [
        {"initialParameters": {"profileId": "account"}},
        {"initialParameters": {"workflow": {"runtime": {"profileId": "account"}}}},
        {"initial_parameters": {"task": {"runtime": {"profile_id": "account"}}}},
        {"job": {"payload": {"task": {"runtime": {"profileId": "account"}}}}},
        # Admission results outrank the selection they were resolved from.
        {
            "initialParameters": {
                "profileId": "account",
                "workflow": {"runtime": {"profileId": "replaced"}},
            }
        },
        # An Agent Profile's own identity is not its Provider Profile.
        {
            "initialParameters": {
                "agentProfileSnapshot": {
                    "profileId": "agent",
                    "providerProfileRef": "account",
                },
                "agentProfile": {"profileId": "agent"},
            }
        },
        {
            "initialParameters": {
                "agentProfile": {"profileId": "agent", "providerProfileRef": "account"},
                "workflow": {"runtime": {"modelTier": 3}},
            }
        },
        {
            "initialParameters": {
                "workflow": {
                    "runtime": {
                        "agentProfile": {
                            "profileId": "agent",
                            "providerProfileRef": "account",
                        }
                    }
                }
            }
        },
    ],
)
@pytest.mark.asyncio
async def test_listed_provider_profile_is_the_one_the_filter_matches(
    tmp_path: Path, target
) -> None:
    definitions = [
        _stored_definition(target=target, schedule=False),
        _profile_schedule("Other", "other"),
    ]

    async with _listing_api(tmp_path, definitions, _CountingTemporal()) as get:
        matched = await get(providerProfile="account")
        assert [item["providerProfile"] for item in matched["items"]] == ["account"]

        for hidden in ("replaced", "agent"):
            unmatched = await get(providerProfile=hidden)
            assert unmatched["items"] == []


@pytest.mark.parametrize(
    "target",
    [
        {},
        {"initialParameters": None},
        {"initialParameters": {"workflow": {"instructions": "No profile named."}}},
        {"initialParameters": {"agentProfile": {"profileId": "agent"}}},
    ],
)
@pytest.mark.asyncio
async def test_schedule_without_a_provider_profile_lists_none(
    tmp_path: Path, target
) -> None:
    definitions = [_stored_definition(target=target, schedule=False)]

    async with _listing_api(tmp_path, definitions, _CountingTemporal()) as get:
        response = await get(sort="providerProfile")

    assert [item["providerProfile"] for item in response["items"]] == [None]


@pytest.mark.asyncio
async def test_create_recurring_workflow_returns_serialized_definition() -> None:
    service = AsyncMock()
    user = SimpleNamespace(id=uuid4(), is_superuser=False)
    definition = _definition(
        owner_user_id=user.id,
        temporal_schedule_id="mm-schedule:test-definition",
    )
    service.create_definition.return_value = definition

    response = await recurring_router.create_recurring_workflow(
        payload=recurring_router.CreateRecurringWorkflowRequest(
            name="Daily Demo",
            cron="0 9 * * *",
            timezone="UTC",
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "task": {
                        "instructions": "Queue job",
                        "publish": {"mode": "none"},
                        "skill": {"id": "auto", "args": {}},
                    },
                },
            },
        ),
        service=service,
        session=None,
        user=user,
    )

    assert response.id == definition.id
    assert response.schedule_type == "cron"
    assert response.scope_type == "personal"
    assert response.temporal_schedule_id == "mm-schedule:test-definition"
    assert response.permissions.can_edit is True
    assert response.permissions.can_run_now is True
    assert response.permissions.can_delete is True
    assert response.permissions.disabled_reasons == {}
    service.create_definition.assert_awaited_once()

@pytest.mark.asyncio
async def test_get_recurring_workflow_serializes_action_permissions() -> None:
    service = AsyncMock()
    user = SimpleNamespace(id=uuid4(), is_superuser=False)
    definition = _definition(owner_user_id=user.id)
    service.get_definition.return_value = definition
    service.runtime_summary_for_definition.return_value = None

    response = await recurring_router.get_recurring_workflow(
        definition_id=definition.id,
        service=service,
        user=user,
    )

    assert response.permissions.can_edit is True
    assert response.permissions.can_run_now is True
    assert response.permissions.can_delete is True
    assert response.actions == response.permissions

@pytest.mark.asyncio
async def test_global_recurring_workflow_action_permissions_require_operator() -> None:
    # Single-user (#4351): the admitted operator manages every instance
    # schedule; legacy scope/owner values are provenance.
    definition = _definition(
        scope_type=RecurringWorkflowScopeType.GLOBAL,
        owner_user_id=None,
    )

    operator_permissions = recurring_router._action_permissions_for_definition(
        definition,
    )
    viewer_permissions = recurring_router._action_permissions_for_definition(
        definition,
    )

    assert operator_permissions.can_edit is True
    assert operator_permissions.can_run_now is True
    assert viewer_permissions.can_edit is True
    assert viewer_permissions.can_run_now is True
    assert viewer_permissions.can_delete is True
    assert viewer_permissions.disabled_reasons == {}

@pytest.mark.asyncio
async def test_run_recurring_workflow_now_returns_run_row() -> None:
    service = AsyncMock()
    definition = _definition()
    run_row = _run(
        definition_id=definition.id,
        temporal_workflow_id="workflow-from-schedule",
    )
    service.get_definition.return_value = definition
    service.create_manual_run.return_value = run_row
    user = SimpleNamespace(id=uuid4(), is_superuser=False)

    response = await recurring_router.run_recurring_workflow_now(
        definition_id=definition.id,
        service=service,
        user=user,
    )

    assert response.definition_id == definition.id
    assert response.outcome == "pending_dispatch"
    assert response.started_at is None
    service.create_manual_run.assert_awaited_once_with(definition, request_id=None)

@pytest.mark.asyncio
async def test_delete_recurring_workflow_deletes_authorized_definition() -> None:
    service = AsyncMock()
    definition = _definition()
    service.get_definition.return_value = definition
    user = SimpleNamespace(id=definition.owner_user_id, is_superuser=False)

    response = await recurring_router.delete_recurring_workflow(
        definition_id=definition.id,
        service=service,
        user=user,
    )

    assert response.status_code == 204
    service.get_definition.assert_awaited_once_with(definition.id)
    service.delete_definition.assert_awaited_once_with(definition)

@pytest.mark.asyncio
async def test_list_recurring_workflow_runs_reports_execution_separately_from_dispatch() -> None:
    """A run's ``outcome`` is the dispatch result ("enqueued"); the execution
    it started reports its own lifecycle state and derived outcome."""

    service = AsyncMock()
    definition = _definition()
    started_at = datetime(2026, 6, 24, 2, 0, 2, tzinfo=UTC)
    dispatched = _run(
        definition_id=definition.id,
        outcome=RecurringWorkflowRunOutcome.ENQUEUED,
        temporal_workflow_id="workflow-from-schedule",
    )
    unobserved = _run(
        definition_id=definition.id,
        outcome=RecurringWorkflowRunOutcome.ENQUEUED,
        temporal_workflow_id="workflow-not-projected",
    )
    service.get_definition.return_value = definition
    service.list_runs.return_value = [dispatched, unobserved]
    service.run_executions_by_workflow_id.return_value = {
        "workflow-from-schedule": ScheduleRunExecution(
            started_at=started_at,
            state="completed",
            objective_outcome="succeeded",
            completion_disposition="gated_continuation",
        )
    }
    user = SimpleNamespace(id=uuid4(), is_superuser=False)

    response = await recurring_router.list_recurring_workflow_runs(
        definition_id=definition.id,
        limit=200,
        service=service,
        user=user,
    )

    first, second = response.items
    assert first.outcome == "enqueued"
    assert first.started_at == started_at
    assert first.execution is not None
    assert first.execution.state == "completed"
    assert first.execution.objective_outcome == "succeeded"
    assert first.execution.completion_disposition == "gated_continuation"
    assert second.outcome == "enqueued"
    assert second.started_at is None
    assert second.execution is None
    service.run_executions_by_workflow_id.assert_awaited_once()


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3788 — the recurring-workflows routes are a launch
# authoring boundary: the target they persist is what a later schedule action
# launches, so a mismatched runtime/Provider Profile pair must be rejected here
# with the same 409 contract the execution-submission path raises.
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _mm3788_session(tmp_path: Path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'recurring_routes.db'}", future=True
    )
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with session_maker() as session:
            session.add_all(
                [
                    ManagedAgentProviderProfile(
                        profile_id="codex_minimax_team",
                        runtime_id="codex_cli",
                        provider_id="minimax",
                        enabled=True,
                        auth_state="connected",
                        credential_source="secret_ref",
                        secret_refs={"provider_api_key": "env://MINIMAX_API_KEY"},
                        default_model="test-model",
                    ),
                    ManagedAgentProviderProfile(
                        profile_id="claude_minimax_team",
                        runtime_id="claude_code",
                        provider_id="minimax",
                        enabled=True,
                        auth_state="connected",
                        credential_source="secret_ref",
                        secret_refs={"provider_api_key": "env://MINIMAX_API_KEY"},
                        default_model="test-model",
                    ),
                ]
            )
            await session.flush()
            yield session
    finally:
        await engine.dispose()


def _mm3788_service(session) -> RecurringWorkflowsService:
    adapter = MagicMock()
    adapter.create_schedule = AsyncMock(return_value="mm-schedule:id")
    adapter.update_schedule = AsyncMock()
    adapter.pause_schedule = AsyncMock()
    adapter.unpause_schedule = AsyncMock()
    adapter.delete_schedule = AsyncMock()
    adapter.resolve_workflow_task_queue = MagicMock(return_value="mm.workflow.user.v2")
    return RecurringWorkflowsService(session, temporal_client_adapter=adapter)


def _mm3788_route_target(*, target_runtime: str, profile_id: str) -> dict:
    return {
        "workflowType": "MoonMind.UserWorkflow",
        "initialParameters": {
            "targetRuntime": target_runtime,
            "workflow": {
                "instructions": "Run the nightly resolver.",
                "runtime": {"mode": target_runtime, "providerProfileRef": profile_id},
            },
        },
    }


def _mm3788_create_payload(target: dict) -> recurring_router.CreateRecurringWorkflowRequest:
    return recurring_router.CreateRecurringWorkflowRequest(
        name="MM-3788 schedule",
        cron="0 6 * * *",
        timezone="UTC",
        scopeType="personal",
        target=target,
        policy={},
    )


async def _mm3788_create_owned(service, user):
    return await recurring_router.create_recurring_workflow(
        payload=_mm3788_create_payload(
            _mm3788_route_target(
                target_runtime="claude_code", profile_id="claude_minimax_team"
            )
        ),
        service=service,
        session=service._session,
        user=user,
    )


@pytest.mark.asyncio
async def test_mm3788_create_route_rejects_a_cross_runtime_provider_profile(
    tmp_path: Path,
) -> None:
    user = SimpleNamespace(id=uuid4(), is_superuser=False)

    async with _mm3788_session(tmp_path) as session:
        service = _mm3788_service(session)

        with pytest.raises(HTTPException) as excinfo:
            await recurring_router.create_recurring_workflow(
                payload=_mm3788_create_payload(
                    _mm3788_route_target(
                        target_runtime="claude_code",
                        profile_id="codex_minimax_team",
                    )
                ),
                service=service,
                session=service._session,
                user=user,
            )

        assert excinfo.value.status_code == status.HTTP_409_CONFLICT
        detail = excinfo.value.detail
        assert detail["code"] == "provider_profile_runtime_mismatch"
        assert detail["profileId"] == "codex_minimax_team"
        assert detail["profileRuntime"] == "codex_cli"
        assert detail["selectedRuntime"] == "claude_code"
        assert "codex_minimax_team" in detail["message"]
        assert "claude_code" in detail["message"]
        # Nothing was persisted by the rejected request.
        await session.rollback()
        stored = (
            await session.execute(select(RecurringWorkflowDefinition))
        ).scalars().all()
        assert stored == []


@pytest.mark.asyncio
async def test_mm3788_create_route_accepts_a_profile_owned_by_the_target_runtime(
    tmp_path: Path,
) -> None:
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        created = await _mm3788_create_owned(_mm3788_service(session), user)

        assert created.target["initialParameters"]["workflow"]["runtime"][
            "providerProfileRef"
        ] == "claude_minimax_team"
        stored = (
            await session.execute(select(RecurringWorkflowDefinition))
        ).scalars().all()
        assert [item.id for item in stored] == [created.id]


@pytest.mark.asyncio
async def test_create_route_preserves_missing_execution_configuration_error(
    tmp_path: Path,
) -> None:
    """Omnigent selection rejects missing authority before schedule persistence."""

    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        service = _mm3788_service(session)
        with pytest.raises(HTTPException) as excinfo:
            await recurring_router.create_recurring_workflow(
                payload=_mm3788_create_payload(
                    _mm3788_route_target(
                        target_runtime="omnigent", profile_id="codex_minimax_team"
                    )
                ),
                service=service,
                session=service._session,
                user=user,
            )

        assert excinfo.value.status_code == status.HTTP_409_CONFLICT
        assert excinfo.value.detail["code"] == "profile_execution_configuration_required"
        assert excinfo.value.detail["profileId"] == "codex_minimax_team"
        service._adapter.create_schedule.assert_not_awaited()
        # Match the failed request's session cleanup before reading durable state.
        await session.rollback()
        stored = (
            await session.execute(select(RecurringWorkflowDefinition))
        ).scalars().all()
        assert stored == []


@pytest.mark.asyncio
async def test_mm3788_update_route_rejects_a_cross_runtime_provider_profile(
    tmp_path: Path,
) -> None:
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        created = await _mm3788_create_owned(_mm3788_service(session), user)
        definition_id = created.id
        stored_target = dict(created.target)

        with pytest.raises(HTTPException) as excinfo:
            await recurring_router.update_recurring_workflow(
                definition_id=definition_id,
                payload=recurring_router.UpdateRecurringWorkflowRequest(
                    name="Renamed by a rejected edit",
                    target=_mm3788_route_target(
                        target_runtime="claude_code",
                        profile_id="codex_minimax_team",
                    ),
                    version=created.version,
                ),
                service=_mm3788_service(session),
                user=user,
            )

        assert excinfo.value.status_code == status.HTTP_409_CONFLICT
        assert excinfo.value.detail == {
            "code": "provider_profile_runtime_mismatch",
            "message": (
                "Provider Profile 'codex_minimax_team' belongs to runtime "
                "'codex_cli' and cannot be used with runtime 'claude_code'."
            ),
            "profileId": "codex_minimax_team",
            "profileRuntime": "codex_cli",
            "selectedRuntime": "claude_code",
        }
        # The stored target survived the rejected edit unchanged.
        await session.rollback()
        reloaded = await session.get(
            RecurringWorkflowDefinition, definition_id, populate_existing=True
        )
        assert reloaded.target == stored_target
        assert reloaded.name == "MM-3788 schedule"


@pytest.mark.asyncio
async def test_mm3788_update_route_accepts_a_profile_owned_by_the_target_runtime(
    tmp_path: Path,
) -> None:
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        created = await _mm3788_create_owned(_mm3788_service(session), user)

        updated = await recurring_router.update_recurring_workflow(
            definition_id=created.id,
            payload=recurring_router.UpdateRecurringWorkflowRequest(
                name="Renamed by an accepted edit",
                target=_mm3788_route_target(
                    target_runtime="claude_code",
                    profile_id="claude_minimax_team",
                ),
                version=created.version,
            ),
            service=_mm3788_service(session),
            user=user,
        )

        assert updated.name == "Renamed by an accepted edit"
        assert updated.target["initialParameters"]["workflow"]["runtime"][
            "providerProfileRef"
        ] == "claude_minimax_team"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize(
    "retrieval",
    [{"rag": {"collections": ["docs"]}}, {"followUpRetrieval": {"enabled": True}}],
)
async def test_recurring_http_api_rejects_retired_retrieval_without_persisting(
    tmp_path: Path, operation, retrieval
):
    from copy import deepcopy
    from uuid import UUID

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    app = FastAPI()
    app.include_router(recurring_router.router)
    user = OperatorAdmission(via="loopback")
    for route in recurring_router.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.call.__name__ in {
                "_strict_current_user",
                "_optional_current_user",
                "get_instance_access",
                "get_instance_access_optional",
            }:
                app.dependency_overrides[dependency.call] = lambda: user

    async with _mm3788_session(tmp_path) as session:
        service = _mm3788_service(session)
        app.dependency_overrides[recurring_router._get_service] = lambda: service
        app.dependency_overrides[recurring_router.get_async_session] = lambda: session
        clean_target = _mm3788_route_target(
            target_runtime="claude_code", profile_id="claude_minimax_team"
        )
        bad_target = deepcopy(clean_target)
        bad_target["initialParameters"]["workflow"].update(retrieval)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            if operation == "update":
                created = await client.post(
                    "/api/recurring-workflows",
                    json=_mm3788_create_payload(clean_target).model_dump(
                        mode="json", by_alias=True
                    ),
                )
                assert created.status_code == 201, created.text
                before = created.json()
                service._adapter.reset_mock()
                response = await client.patch(
                    f"/api/recurring-workflows/{before['id']}",
                    json={
                        "version": before["version"],
                        "target": bad_target,
                        "name": "Rejected edit",
                    },
                )
            else:
                response = await client.post(
                    "/api/recurring-workflows",
                    json=_mm3788_create_payload(bad_target).model_dump(
                        mode="json", by_alias=True
                    ),
                )

        assert response.status_code == 422, response.text
        assert "retired" in response.text
        service._adapter.create_schedule.assert_not_called()
        service._adapter.update_schedule.assert_not_called()
        if operation == "update":
            stored = await session.get(RecurringWorkflowDefinition, UUID(before["id"]))
            await session.refresh(stored)
            assert stored.target == before["target"]
            assert stored.name == before["name"]
            assert stored.version == before["version"]
        else:
            assert (
                await session.execute(select(RecurringWorkflowDefinition))
            ).scalars().all() == []


@pytest.mark.asyncio
async def test_mm3935_schedule_edit_route_admits_a_default_omnigent_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MoonLadderStudios/MoonMind#3935: the Schedules page target-JSON edit
    (PATCH) reaches the same plan owner as creation under an Omnigent default,
    so the stored schedule never launches plan-less supervisor work."""

    from uuid import UUID

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from moonmind.config.settings import settings
    from tests.unit.services.test_recurring_workflows_service import (
        _mm3935_plan_admission,
    )

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    admission = _mm3935_plan_admission(monkeypatch)
    app = FastAPI()
    app.include_router(recurring_router.router)
    user = OperatorAdmission(via="loopback")
    for route in recurring_router.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.call.__name__ in {
                "_strict_current_user",
                "_optional_current_user",
                "get_instance_access",
                "get_instance_access_optional",
            }:
                app.dependency_overrides[dependency.call] = lambda: user

    async with _mm3788_session(tmp_path) as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex-openai-oauth",
                runtime_id="codex_cli",
                provider_id="openai",
            )
        )
        await session.flush()
        service = _mm3788_service(session)
        service._artifact_service = SimpleNamespace()
        app.dependency_overrides[recurring_router._get_service] = lambda: service
        app.dependency_overrides[recurring_router.get_async_session] = lambda: session
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/recurring-workflows",
                json=_mm3788_create_payload(
                    _mm3788_route_target(
                        target_runtime="claude_code",
                        profile_id="claude_minimax_team",
                    )
                ).model_dump(mode="json", by_alias=True),
            )
            assert created.status_code == 201, created.text
            before = created.json()
            admission.compile_plan.assert_not_awaited()
            service._adapter.reset_mock()
            response = await client.patch(
                f"/api/recurring-workflows/{before['id']}",
                json={
                    "version": before["version"],
                    "target": {
                        "workflowType": "MoonMind.UserWorkflow",
                        "initialParameters": {
                            "workflow": {"instructions": "Run the edited resolver."}
                        },
                    },
                },
            )

        assert response.status_code == 200, response.text
        admission.compile_plan.assert_awaited_once()
        service._adapter.update_schedule.assert_awaited_once()
        scheduled = service._adapter.update_schedule.await_args.kwargs[
            "workflow_input"
        ]["initial_parameters"]
        assert scheduled["targetRuntime"] == "omnigent"
        assert scheduled["omnigentExecutionPlan"] == admission.plan_binding
        stored = await session.get(RecurringWorkflowDefinition, UUID(before["id"]))
        await session.refresh(stored)
        assert stored.target["initialParameters"]["omnigentExecutionPlan"] == (
            admission.plan_binding
        )
        assert stored.version == before["version"] + 1


# ---------------------------------------------------------------------------
# Schedule edit: the operator changes Provider Profile, model or effort for
# future runs through PATCH ``runtime`` instead of editing the saved target.
# ---------------------------------------------------------------------------


async def _patch_agent_selection(session, definition, runtime: dict, **fields):
    service = _mm3788_service(session)
    service._artifact_service = SimpleNamespace()
    updated = await recurring_router.update_recurring_workflow(
        definition_id=definition.id,
        payload=recurring_router.UpdateRecurringWorkflowRequest(
            runtime=runtime, version=definition.version, **fields
        ),
        service=service,
        session=session,
        user=OperatorAdmission(via="loopback"),
    )
    return updated, service._adapter


@pytest.mark.asyncio
async def test_schedule_edit_replaces_model_and_effort_for_future_runs(
    tmp_path: Path,
) -> None:
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        created = await _mm3788_create_owned(_mm3788_service(session), user)

        updated, adapter = await _patch_agent_selection(
            session, created, {"model": "edited-model", "effort": "high"}
        )

        parameters = updated.target["initialParameters"]
        runtime = parameters["workflow"]["runtime"]
        assert (runtime["model"], runtime["effort"]) == ("edited-model", "high")
        assert runtime["providerProfileRef"] == "claude_minimax_team"
        # Launch reads the resolved pair, so it must follow the edit.
        assert parameters["model"] == "edited-model"
        assert parameters["effort"] == "high"
        assert parameters["modelSource"] == "task_override"
        assert parameters["targetRuntime"] == "claude_code"
        assert parameters["workflow"]["instructions"] == "Run the nightly resolver."
        scheduled = adapter.update_schedule.await_args.kwargs["workflow_input"][
            "initial_parameters"
        ]
        assert scheduled["model"] == "edited-model"
        assert updated.version == created.version + 1


@pytest.mark.asyncio
async def test_schedule_edit_moves_to_another_harness_and_provider_profile(
    tmp_path: Path,
) -> None:
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        created = await _mm3788_create_owned(_mm3788_service(session), user)
        custom, _ = await _patch_agent_selection(
            session, created, {"model": "kept-model", "effort": None}
        )

        updated, adapter = await _patch_agent_selection(
            session, custom, {"profileId": "codex_minimax_team"}
        )

        parameters = updated.target["initialParameters"]
        runtime = parameters["workflow"]["runtime"]
        # The Backend follows the new profile's Harness.
        assert parameters["targetRuntime"] == "codex_cli"
        assert runtime["mode"] == "codex_cli"
        assert parameters["profileId"] == "codex_minimax_team"
        assert runtime["providerProfileRef"] == "codex_minimax_team"
        # Custom values are the operator's and survive the account change.
        assert (runtime["model"], runtime["effort"]) == ("kept-model", None)
        assert parameters["model"] == "kept-model"
        scheduled = adapter.update_schedule.await_args.kwargs["workflow_input"][
            "initial_parameters"
        ]
        assert scheduled["targetRuntime"] == "codex_cli"
        assert scheduled["profileId"] == "codex_minimax_team"


@pytest.mark.asyncio
async def test_schedule_edit_keeps_a_flat_authored_model_for_another_profile(
    tmp_path: Path,
) -> None:
    """A target saved before selections nested under the workflow authors a
    flat pair; choosing another account must not replace it with defaults."""
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        target = _mm3788_route_target(
            target_runtime="claude_code", profile_id="claude_minimax_team"
        )
        target["initialParameters"].update(model="pinned-model", effort="low")
        created = await _mm3788_service(session).create_definition(
            name="Flat selection",
            description=None,
            enabled=True,
            schedule_type="cron",
            cron="0 6 * * *",
            timezone="UTC",
            scope_type="personal",
            scope_ref=None,
            owner_user_id=None,
            target=target,
            policy=None,
            actor=user,
        )

        updated, _ = await _patch_agent_selection(
            session, created, {"profileId": "codex_minimax_team"}
        )

        parameters = updated.target["initialParameters"]
        assert parameters["profileId"] == "codex_minimax_team"
        assert (parameters["model"], parameters["effort"]) == ("pinned-model", "low")
        assert parameters["modelSource"] == "task_override"
        runtime = parameters["workflow"]["runtime"]
        assert (runtime["model"], runtime["effort"]) == ("pinned-model", "low")


@pytest.mark.asyncio
async def test_schedule_edit_replaces_a_backend_named_on_the_target_envelope(
    tmp_path: Path,
) -> None:
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        target = _mm3788_route_target(
            target_runtime="claude_code", profile_id="claude_minimax_team"
        )
        target["targetRuntime"] = "claude_code"
        created = await recurring_router.create_recurring_workflow(
            payload=_mm3788_create_payload(target),
            service=_mm3788_service(session),
            session=session,
            user=user,
        )
        assert created.target["targetRuntime"] == "claude_code"

        updated, _ = await _patch_agent_selection(
            session, created, {"profileId": "codex_minimax_team"}
        )

        assert "targetRuntime" not in updated.target
        assert updated.target["initialParameters"]["targetRuntime"] == "codex_cli"


@pytest.mark.asyncio
async def test_schedule_edit_rejects_an_unknown_provider_profile_unchanged(
    tmp_path: Path,
) -> None:
    user = OperatorAdmission(via="loopback")

    async with _mm3788_session(tmp_path) as session:
        created = await _mm3788_create_owned(_mm3788_service(session), user)
        stored_target = dict(created.target)

        with pytest.raises(HTTPException) as excinfo:
            await _patch_agent_selection(
                session, created, {"profileId": "missing_profile"}, name="Renamed"
            )

        assert excinfo.value.status_code in {
            status.HTTP_404_NOT_FOUND,
            status.HTTP_422_UNPROCESSABLE_ENTITY,
        }
        assert "missing_profile" in str(excinfo.value.detail)
        await session.rollback()
        reloaded = await session.get(
            RecurringWorkflowDefinition, created.id, populate_existing=True
        )
        assert reloaded.target == stored_target
        assert reloaded.name == "MM-3788 schedule"


@pytest.mark.asyncio
async def test_schedule_edit_rejects_an_ambiguous_selection() -> None:
    with pytest.raises(ValueError):
        recurring_router.RecurringAgentSelectionModel(modelTier=0)
    service = AsyncMock()
    service.get_definition.return_value = _definition()

    with pytest.raises(HTTPException) as excinfo:
        await recurring_router.update_recurring_workflow(
            definition_id=uuid4(),
            payload=recurring_router.UpdateRecurringWorkflowRequest(
                runtime={"modelTier": 2, "model": "x", "effort": None}, version=1
            ),
            service=service,
            session=AsyncMock(),
            user=OperatorAdmission(via="loopback"),
        )

    assert excinfo.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "cannot be combined" in excinfo.value.detail["message"]
    service.update_definition.assert_not_awaited()


_OMNIGENT_READY_PROFILE = {
    "profile_id": "codex-openai-oauth",
    "runtime_id": "codex_cli",
    "provider_id": "openai",
    "enabled": True,
    "auth_state": "connected",
    "credential_source": "secret_ref",
    "secret_refs": {"provider_api_key": "env://OPENAI_API_KEY"},
    "default_model": "test-model",
}


async def _admitted_omnigent_schedule(session, admission):
    """A default-runtime schedule compiled onto an Omnigent plan, with its usage."""
    from api_service.db.models import OmnigentAgentProfileUsage

    session.add(ManagedAgentProviderProfile(**_OMNIGENT_READY_PROFILE))
    await session.flush()
    service = _mm3788_service(session)
    service._artifact_service = SimpleNamespace()
    created = await recurring_router.create_recurring_workflow(
        payload=_mm3788_create_payload(
            {
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {"workflow": {"instructions": "Nightly."}},
            }
        ),
        service=service,
        session=session,
        user=OperatorAdmission(via="loopback"),
    )
    assert created.target["initialParameters"]["omnigentExecutionPlan"] == (
        admission.plan_binding
    )
    # The resolver double returns the snapshot without recording its usage.
    session.add(
        OmnigentAgentProfileUsage(
            consumer_type="schedule",
            consumer_id=str(created.id),
            profile_id=admission.snapshot["profileId"],
            version=admission.snapshot["version"],
            digest=admission.snapshot["digest"],
            effective_snapshot=admission.snapshot,
        )
    )
    await session.flush()
    return created


@pytest.mark.asyncio
async def test_schedule_edit_recompiles_an_admitted_omnigent_plan_for_a_new_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admitted schedule launches from its compiled plan, so a model edit
    has to compile a new one; the unchanged account keeps its configuration."""
    from moonmind.config.settings import settings
    from tests.unit.services.test_recurring_workflows_service import (
        _mm3935_plan_admission,
    )

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    admission = _mm3935_plan_admission(monkeypatch)

    async with _mm3788_session(tmp_path) as session:
        created = await _admitted_omnigent_schedule(session, admission)
        admission.compile_plan.reset_mock()
        admission.default_resolver.reset_mock()

        updated, adapter = await _patch_agent_selection(
            session, created, {"model": "edited-model", "effort": "high"}
        )

        admission.default_resolver.assert_not_awaited()
        admission.compile_plan.assert_awaited_once()
        compiled = admission.compile_plan.await_args.kwargs
        assert compiled["agent_profile_snapshot"] == admission.snapshot
        assert compiled["initial_parameters"]["model"] == "edited-model"
        assert compiled["initial_parameters"]["effort"] == "high"
        parameters = updated.target["initialParameters"]
        assert parameters["targetRuntime"] == "omnigent"
        assert parameters["workflow"]["runtime"]["model"] == "edited-model"
        assert parameters["agentProfileSnapshot"] == admission.snapshot
        scheduled = adapter.update_schedule.await_args.kwargs["workflow_input"][
            "initial_parameters"
        ]
        assert scheduled["model"] == "edited-model"
        assert scheduled["omnigentExecutionPlan"] == admission.plan_binding


@pytest.mark.asyncio
async def test_schedule_edit_model_outranks_a_retained_agent_profile_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept Agent Profile snapshot may carry its own model; the plan still
    launches the model the operator just selected."""
    from moonmind.config.settings import settings
    from tests.unit.services.test_recurring_workflows_service import (
        _mm3935_plan_admission,
    )

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    admission = _mm3935_plan_admission(monkeypatch)
    admission.snapshot["document"]["model"] = {
        "model": "profile-model",
        "effort": "low",
        "settings": {},
    }

    async with _mm3788_session(tmp_path) as session:
        created = await _admitted_omnigent_schedule(session, admission)
        admission.compile_plan.reset_mock()

        updated, adapter = await _patch_agent_selection(
            session, created, {"model": "edited-model", "effort": "high"}
        )

        compiled = admission.compile_plan.await_args.kwargs
        assert compiled["agent_profile_snapshot"] == admission.snapshot
        assert compiled["initial_parameters"]["model"] == "edited-model"
        assert compiled["initial_parameters"]["effort"] == "high"
        parameters = updated.target["initialParameters"]
        assert (parameters["model"], parameters["effort"]) == ("edited-model", "high")
        scheduled = adapter.update_schedule.await_args.kwargs["workflow_input"][
            "initial_parameters"
        ]
        assert (scheduled["model"], scheduled["effort"]) == ("edited-model", "high")


@pytest.mark.asyncio
async def test_schedule_edit_leaving_omnigent_releases_its_agent_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile without a shared configuration runs Direct, without a plan."""
    from api_service.db.models import OmnigentAgentProfileUsage
    from moonmind.config.settings import settings
    from tests.unit.services.test_recurring_workflows_service import (
        _mm3935_plan_admission,
    )

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    admission = _mm3935_plan_admission(monkeypatch)

    async with _mm3788_session(tmp_path) as session:
        created = await _admitted_omnigent_schedule(session, admission)
        admission.compile_plan.reset_mock()

        updated, adapter = await _patch_agent_selection(
            session, created, {"profileId": "codex_minimax_team"}
        )

        admission.compile_plan.assert_not_awaited()
        parameters = updated.target["initialParameters"]
        assert parameters["targetRuntime"] == "codex_cli"
        assert parameters["profileId"] == "codex_minimax_team"
        for released in (
            "agentProfile",
            "agentProfileSnapshot",
            "omnigentExecutionPlan",
            "omnigent",
            "capture",
            "workspace",
        ):
            assert released not in parameters
        assert "agentProfileSnapshot" not in updated.target
        assert (await session.scalars(select(OmnigentAgentProfileUsage))).all() == []
        scheduled = adapter.update_schedule.await_args.kwargs["workflow_input"][
            "initial_parameters"
        ]
        assert "omnigentExecutionPlan" not in scheduled
        assert scheduled["profileId"] == "codex_minimax_team"


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#5745: the list applies the requested order with
# an ID tie-breaker before paging, and its rows, filters, sort keys and
# metrics read one effective schedule state, whatever the sort or filter.
# These run over HTTP against a real owner-scoped service and SQLite rows;
# only Temporal is a fake, which counts its reads.
# ---------------------------------------------------------------------------

_LIST_OWNER = "owner-5745"
_LIST_SORTS = (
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
)


def _listed_schedule(*, next_run=None, paused=False, actions=()):
    """A schedule as the Temporal listing reports it."""

    return SimpleNamespace(
        schedule=SimpleNamespace(state=SimpleNamespace(paused=paused)),
        info=SimpleNamespace(
            next_action_times=[next_run] if next_run else [],
            recent_actions=list(actions),
        ),
    )


def _started_action(at: datetime):
    return SimpleNamespace(
        scheduled_at=at,
        started_at=at,
        action=SimpleNamespace(workflow_id=f"mm:{uuid4()}"),
    )


class _CountingTemporal:
    """Temporal schedules for the list route; describes are counted per id.

    ``bare`` lists every schedule without details, as a server without
    advanced visibility does, so each one needs a describe. A describe waits
    ``delay`` seconds, or until ``release`` is set.
    """

    def __init__(
        self,
        listed=None,
        described=None,
        listing_error=None,
        *,
        bare=False,
        delay=0.0,
        release=None,
    ):
        self.listed = dict(listed or {})
        self.described = dict(described or {})
        self.listing_error = listing_error
        self.bare = bare
        self.delay = delay
        self.release = release
        self.list_calls = 0
        self.describe_calls: list = []
        self.outstanding = 0
        self.peak = 0
        self.cancelled = 0

    async def list_schedules_by_id(self):
        self.list_calls += 1
        if self.listing_error is not None:
            raise self.listing_error
        if self.bare:
            return {key: SimpleNamespace(schedule=None, info=None) for key in self.listed}
        return dict(self.listed)

    async def describe_schedule(self, *, definition_id):
        import asyncio

        from moonmind.workflows.temporal.schedule_errors import ScheduleNotFoundError

        self.describe_calls.append(definition_id)
        self.outstanding += 1
        self.peak = max(self.peak, self.outstanding)
        try:
            await asyncio.sleep(self.delay)
            if self.release is not None:
                await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.outstanding -= 1
        # A described schedule carries what its listing entry does.
        result = self.described.get(definition_id) or self.listed.get(
            f"mm-schedule:{definition_id}"
        )
        if result is None:
            raise ScheduleNotFoundError(
                f"Schedule mm-schedule:{definition_id} not found"
            )
        if isinstance(result, Exception):
            raise result
        return result


def _stored_definition(*, owner_id=_LIST_OWNER, schedule=True, **fields):
    definition_id = fields.pop("id", None) or uuid4()
    values = {
        "id": definition_id,
        "owner_id": owner_id,
        "name": "Listed schedule",
        "enabled": True,
        "cron": "0 9 * * *",
        "timezone": "UTC",
        "target": {"workflowType": "MoonMind.UserWorkflow", "initialParameters": {}},
        "policy": {},
        "temporal_schedule_id": f"mm-schedule:{definition_id}" if schedule else None,
    }
    values.update(fields)
    return RecurringWorkflowDefinition(**values)


@asynccontextmanager
async def _stored_schedules(tmp_path: Path, definitions):
    """A SQLite database holding ``definitions``; yields its session maker."""

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'recurring_list.db'}", future=True
    )
    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with session_maker() as session:
            session.add_all(definitions)
            await session.commit()
        yield session_maker
    finally:
        await engine.dispose()


def _record_reads(session, reads: list) -> None:
    """Append each statement's selected columns and returned row count."""

    execute = session.execute

    async def recorded(statement, *args, **kwargs):
        result = (await execute(statement, *args, **kwargs)).freeze()
        columns = frozenset(column.name for column in statement.selected_columns)
        reads.append((columns, len(result.data)))
        return result()

    session.execute = recorded


@asynccontextmanager
async def _list_api(session_maker, temporal, *, owner_id=_LIST_OWNER, reads=None):
    """Serve the router over HTTP for one owner's stored schedules."""

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    async def service():
        async with session_maker() as session:
            if reads is not None:
                _record_reads(session, reads)
            yield RecurringWorkflowsService(
                session, temporal_client_adapter=temporal, owner_id=owner_id
            )

    app = FastAPI()
    app.include_router(recurring_router.router)
    app.dependency_overrides[recurring_router._get_service] = service
    app.dependency_overrides[recurring_router.get_instance_access] = (
        lambda: OperatorAdmission(via="loopback")
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def get(**query) -> dict:
            response = await client.get("/api/recurring-workflows", params=query)
            assert response.status_code == 200, response.text
            return response.json()

        yield get


@asynccontextmanager
async def _listing_api(
    tmp_path: Path, definitions, temporal, *, owner_id=_LIST_OWNER, reads=None
):
    """Serve the router over HTTP with real stored schedules for one owner."""

    async with _stored_schedules(tmp_path, definitions) as session_maker:
        async with _list_api(
            session_maker, temporal, owner_id=owner_id, reads=reads
        ) as get:
            yield get


async def _walk(get, **query) -> tuple[list[dict], list[dict]]:
    """Follow every cursor; return all rows and each page's response."""

    rows: list[dict] = []
    pages: list[dict] = []
    cursor = None
    while True:
        page = await get(**query, **({"cursor": cursor} if cursor else {}))
        pages.append(page)
        rows += page["items"]
        cursor = page["nextPageToken"]
        if cursor is None:
            return rows, pages


def _aware(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _metrics_from_rows(rows: list[dict], now: datetime) -> dict[str, int]:
    """Count the metrics from what the rows themselves show."""

    from datetime import timedelta

    def status_of(row: dict) -> str:
        return str(row["lastDispatchStatus"] or "").lower()

    enabled = [row for row in rows if row["enabled"]]
    return {
        "activeCount": len(enabled),
        "next24hCount": sum(
            1
            for row in enabled
            if row["nextRunAt"] is not None
            and now <= _aware(row["nextRunAt"]) <= now + timedelta(hours=24)
        ),
        "attentionCount": sum(
            1
            for row in enabled
            if "error" in status_of(row) or "failed" in status_of(row)
        ),
    }


def _metrics(page: dict) -> dict[str, int]:
    return {key: page[key] for key in ("activeCount", "next24hCount", "attentionCount")}


@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
@pytest.mark.asyncio
async def test_list_applies_update_order_and_id_tie_breaker_before_paging(
    tmp_path: Path, sort_dir: str
) -> None:
    from datetime import timedelta

    base = datetime(2026, 6, 20, 9, tzinfo=UTC)
    # Three rows share one timestamp and two share another, so the ID decides.
    offsets = [0, 1, 1, 1, 2, 3, 3]
    definitions = [
        _stored_definition(
            name=f"Ordered {index}", updated_at=base + timedelta(hours=offset)
        )
        for index, offset in enumerate(offsets)
    ]
    temporal = _CountingTemporal(
        listed={
            definition.temporal_schedule_id: _listed_schedule(
                next_run=datetime.now(UTC) + timedelta(hours=1)
            )
            for definition in definitions
        }
    )
    expected = [
        str(definition.id)
        for definition in sorted(
            definitions,
            key=lambda item: (item.updated_at, str(item.id)),
            reverse=sort_dir == "desc",
        )
    ]

    async with _listing_api(tmp_path, definitions, temporal) as get:
        unfiltered, unfiltered_pages = await _walk(
            get, sort="updatedAt", sortDir=sort_dir, limit=3
        )
        filtered, filtered_pages = await _walk(
            get, sort="updatedAt", sortDir=sort_dir, limit=3, schedule="Ordered"
        )

    # Three pages, so two cursors are followed on each path.
    assert [len(page["items"]) for page in unfiltered_pages] == [3, 3, 1]
    assert [len(page["items"]) for page in filtered_pages] == [3, 3, 1]
    assert [row["id"] for row in unfiltered] == expected
    assert [row["id"] for row in filtered] == expected
    assert {page["count"] for page in unfiltered_pages + filtered_pages} == {7}


def _attention_population(now: datetime) -> tuple[list, _CountingTemporal, dict]:
    """Schedules in every state the list shows, with stored times gone stale."""

    from datetime import timedelta

    from moonmind.workflows.temporal.schedule_errors import ScheduleOperationError

    stale_next_run = now + timedelta(hours=2)
    listed: dict = {}
    described: dict = {}
    definitions = []

    def add(label: str, *, listing=None, describe=None, **fields):
        definition = _stored_definition(
            name=f"Probe {label} {len(definitions)}",
            next_run_at=stale_next_run,
            updated_at=now - timedelta(minutes=len(definitions)),
            **fields,
        )
        definitions.append(definition)
        if listing is not None:
            listed[definition.temporal_schedule_id] = listing
        if describe is not None:
            described[definition.id] = describe

    for _ in range(3):
        add(
            "healthy",
            listing=_listed_schedule(
                next_run=now + timedelta(hours=1),
                actions=[_started_action(now - timedelta(hours=23))],
            ),
        )
    for _ in range(2):
        add("later", listing=_listed_schedule(next_run=now + timedelta(days=3)))
    for _ in range(2):
        add("paused", enabled=False, listing=_listed_schedule(paused=True))
    # Paused in Temporal while still enabled here: no next run, not stale.
    add("held", listing=_listed_schedule(paused=True))
    # Missing from Temporal: the listing lacks it and describe says so.
    for _ in range(2):
        add("missing")
    add(
        "failed",
        last_dispatch_status="dispatch_error",
        last_dispatch_error="Start workflow failed",
        listing=_listed_schedule(next_run=now + timedelta(hours=1)),
    )
    # Temporarily unavailable: shows its stored fields.
    add("unavailable", describe=ScheduleOperationError("Temporal unavailable"))
    expected = {"activeCount": 10, "next24hCount": 5, "attentionCount": 3}
    return definitions, _CountingTemporal(listed=listed, described=described), expected


@pytest.mark.asyncio
async def test_list_metrics_cover_all_matching_rows_whatever_the_sort(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)
    definitions, temporal, expected = _attention_population(now)
    unlisted = 3  # two missing and one unavailable schedule

    async with _listing_api(tmp_path, definitions, temporal) as get:
        rows, pages = await _walk(get, sort="updatedAt", sortDir="asc", limit=5)
        assert len(rows) == len(definitions) == 12
        assert len(pages) == 3
        assert _metrics_from_rows(rows, now) == expected
        for page in pages:
            assert _metrics(page) == expected

        requests = len(pages)
        for sort in _LIST_SORTS:
            for sort_dir in ("asc", "desc"):
                for filters in ({}, {"schedule": "Probe"}):
                    page = await get(sort=sort, sortDir=sort_dir, limit=5, **filters)
                    requests += 1
                    assert page["count"] == 12, (sort, sort_dir, filters)
                    assert _metrics(page) == expected, (sort, sort_dir, filters)

    by_name = {row["name"].rsplit(" ", 1)[0]: row for row in rows}
    assert by_name["Probe held"]["nextRunAt"] is None
    assert by_name["Probe paused"]["nextRunAt"] is None
    assert by_name["Probe missing"]["nextRunAt"] is None
    assert by_name["Probe missing"]["lastDispatchStatus"] == "dispatch_error"
    assert by_name["Probe failed"]["lastDispatchStatus"] == "dispatch_error"
    assert _aware(by_name["Probe unavailable"]["nextRunAt"]) == (
        definitions[-1].next_run_at
    )
    # One listing per request; describes only for schedules it lacks.
    assert temporal.list_calls == requests
    assert len(temporal.describe_calls) == requests * unlisted


@pytest.mark.parametrize("sort", ["updatedAt", "name"])
@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
@pytest.mark.asyncio
async def test_explicitly_absent_next_run_is_not_replaced_by_the_stored_one(
    tmp_path: Path, sort: str, sort_dir: str
) -> None:
    from datetime import timedelta

    now = datetime.now(UTC)
    definitions = [
        _stored_definition(
            name=f"Stale {index}",
            next_run_at=now + timedelta(hours=2),
            last_dispatch_status="dispatch_error",
            updated_at=now - timedelta(minutes=index),
        )
        for index in range(60)
    ]
    temporal = _CountingTemporal(
        listed={item.temporal_schedule_id: _listed_schedule() for item in definitions}
    )

    async with _listing_api(tmp_path, definitions, temporal) as get:
        page = await get(sort=sort, sortDir=sort_dir, limit=50)
        filtered = await get(sort=sort, sortDir=sort_dir, limit=50, nextRun=":")

    assert [row["nextRunAt"] for row in page["items"]] == [None] * 50
    assert _metrics(page) == {
        "activeCount": 60,
        "next24hCount": 0,
        "attentionCount": 60,
    }
    # The filter sees the shown next run, not the stored one.
    assert filtered["count"] == 0
    assert temporal.describe_calls == []


@pytest.mark.parametrize(
    ("sort", "sort_dir"), [("nextRunAt", "asc"), ("name", "desc"), ("cron", "asc")]
)
@pytest.mark.asyncio
async def test_list_keeps_stored_fields_when_temporal_cannot_list(
    tmp_path: Path, sort: str, sort_dir: str
) -> None:
    from datetime import timedelta

    from moonmind.workflows.temporal.schedule_errors import ScheduleOperationError

    now = datetime.now(UTC)
    definitions = [
        _stored_definition(
            name="Stored healthy",
            cron="0 8 * * *",
            next_run_at=now + timedelta(hours=3),
            last_dispatch_status="enqueued",
        ),
        _stored_definition(
            name="Stored failed",
            cron="0 9 * * *",
            next_run_at=now + timedelta(days=2),
            last_dispatch_status="dispatch_error",
        ),
    ]
    temporal = _CountingTemporal(
        listing_error=ScheduleOperationError("Temporal unavailable")
    )

    async with _listing_api(tmp_path, definitions, temporal) as get:
        page = await get(sort=sort, sortDir=sort_dir)

    assert [row["name"] for row in page["items"]] == ["Stored healthy", "Stored failed"]
    assert [_aware(row["nextRunAt"]) for row in page["items"]] == [
        item.next_run_at for item in definitions
    ]
    assert (
        _metrics(page)
        == _metrics_from_rows(page["items"], now)
        == {
            "activeCount": 2,
            "next24hCount": 1,
            "attentionCount": 1,
        }
    )
    assert temporal.describe_calls == []


@pytest.mark.asyncio
async def test_list_rows_count_and_metrics_cover_only_the_owner(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    now = datetime.now(UTC)
    mine = [
        _stored_definition(name=f"Mine {index}", last_dispatch_status="dispatch_error")
        for index in range(2)
    ]
    theirs = [
        _stored_definition(owner_id="someone-else", name=f"Theirs {index}")
        for index in range(3)
    ]
    # Only the owner's schedules are listed: a describe of theirs would show.
    temporal = _CountingTemporal(
        listed={
            item.temporal_schedule_id: _listed_schedule(
                next_run=now + timedelta(hours=1)
            )
            for item in mine
        }
    )
    queries = [
        {"sort": "updatedAt"},
        {"sort": "name"},
        {"sort": "providerProfile"},
        {"sort": "nextRunAt"},
        {"sort": "state", "schedule": "i"},
        {"dispatch": "error"},
        {"repository": "", "cadence": "utc"},
    ]

    async with _listing_api(tmp_path, mine + theirs, temporal) as get:
        for query in queries:
            page = await get(**query)
            assert sorted(row["name"] for row in page["items"]) == [
                "Mine 0",
                "Mine 1",
            ], query
            assert page["count"] == 2, query
            assert _metrics(page) == {
                "activeCount": 2,
                "next24hCount": 2,
                "attentionCount": 2,
            }, query
    assert temporal.describe_calls == []


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#5746: a column sort with only Schedule and
# Cadence filters orders, pages and counts in the database, and only the
# page loads whole definitions. The totals read narrow rows of enabled
# matching schedules. Describes of schedules the listing lacks stay bounded
# and skip definitions that cannot change the page or the totals.
# ---------------------------------------------------------------------------

_STATIC_CASES = {
    "default": {},
    "name": {"sort": "name", "sortDir": "asc"},
    "cron": {"sort": "cron", "sortDir": "desc"},
    "timezone": {"sort": "timezone", "sortDir": "asc"},
    "schedule filter": {"schedule": "EVEN"},
    "cadence filter": {"cadence": "europe/"},
}
_STATIC_KEYS = {
    "updatedAt": lambda item: item.updated_at,
    "name": lambda item: item.name.lower(),
    "cron": lambda item: item.cron,
    "timezone": lambda item: item.timezone,
}


def _whole_rows(reads) -> int:
    # Only a whole definition row carries its policy.
    return sum(rows for columns, rows in reads if "policy" in columns)


@pytest.mark.parametrize("case", list(_STATIC_CASES))
@pytest.mark.asyncio
async def test_static_pages_read_only_their_own_definitions(
    tmp_path: Path, case: str
) -> None:
    from datetime import timedelta

    now = datetime.now(UTC)
    definitions = [
        _stored_definition(
            name=f"{'Even' if index % 2 == 0 else 'odd'} schedule {index}",
            cron=f"{index % 7} {index % 24} * * *",
            timezone="Europe/Paris" if index % 3 == 0 else "UTC",
            enabled=index % 5 != 0,
            updated_at=now - timedelta(minutes=index % 40),
        )
        for index in range(120)
    ]
    theirs = [
        _stored_definition(owner_id="someone-else", name=f"Even theirs {index}")
        for index in range(10)
    ]
    temporal = _CountingTemporal(
        listed={
            item.temporal_schedule_id: _listed_schedule(
                next_run=now + timedelta(hours=1)
            )
            for item in definitions + theirs
        }
    )
    query = {"limit": 25, **_STATIC_CASES[case]}
    sort = query.get("sort", "updatedAt")
    matching = [
        item
        for item in definitions
        if query.get("schedule", "").lower() in item.name.lower()
        and query.get("cadence", "").lower() in f"{item.cron} {item.timezone}".lower()
    ]
    expected = sorted(
        matching,
        key=lambda item: (_STATIC_KEYS[sort](item), str(item.id)),
        reverse=query.get("sortDir", "desc") == "desc",
    )
    enabled = sum(1 for item in matching if item.enabled)
    reads: list = []

    async with _listing_api(tmp_path, definitions + theirs, temporal, reads=reads) as get:
        rows: list[dict] = []
        cursor = None
        while True:
            before = len(reads)
            page = await get(**query, **({"cursor": cursor} if cursor else {}))
            request_reads = reads[before:]
            # A count, the page, the narrow rows the totals need, and one
            # last-result projection for the entire page (zero run rows here).
            assert len(request_reads) == (4 if page["items"] else 3)
            result_reads = [(columns, n) for columns, n in request_reads if "result_rank" in columns]
            assert len(result_reads) == int(bool(page["items"]))
            assert all(n == 0 for _, n in result_reads)
            assert _whole_rows(request_reads) == len(page["items"])
            narrow = [(columns, n) for columns, n in request_reads if "policy" not in columns and "result_rank" not in columns]
            assert sorted(n for _, n in narrow) == sorted([1, enabled])
            assert all("target" not in columns for columns, _ in narrow)
            assert page["count"] == len(matching)
            assert _metrics(page) == {
                "activeCount": enabled,
                "next24hCount": enabled,
                "attentionCount": 0,
            }
            rows += page["items"]
            cursor = page["nextPageToken"]
            if cursor is None:
                break

    assert [row["id"] for row in rows] == [str(item.id) for item in expected]
    assert _metrics_from_rows(rows, now)["activeCount"] == enabled
    assert temporal.list_calls == -(-len(matching) // 25)
    assert temporal.describe_calls == []


def _shown_next_run(definition, temporal: _CountingTemporal) -> datetime | None:
    """The next run a row shows, from the fake Temporal's own records."""

    listed = temporal.listed.get(definition.temporal_schedule_id)
    if listed is not None:
        if listed.schedule.state.paused:
            return None
        return next(iter(listed.info.next_action_times), None)
    if isinstance(temporal.described.get(definition.id), Exception):
        return definition.next_run_at  # unavailable: the stored time
    return None  # missing from Temporal


_INDEPENDENT_CASES = {
    "default": (
        {},
        lambda item, temporal: item.updated_at,
        {"activeCount": 10, "next24hCount": 5, "attentionCount": 3},
    ),
    "name": (
        {"sort": "name", "sortDir": "asc"},
        lambda item, temporal: item.name.lower(),
        {"activeCount": 10, "next24hCount": 5, "attentionCount": 3},
    ),
    "selective filter": (
        {"schedule": "later"},
        lambda item, temporal: item.updated_at,
        {"activeCount": 2, "next24hCount": 0, "attentionCount": 0},
    ),
    "runtime order": (
        {"sort": "nextRunAt", "sortDir": "asc"},
        lambda item, temporal: _shown_next_run(item, temporal) or datetime.min.replace(
            tzinfo=UTC
        ),
        {"activeCount": 10, "next24hCount": 5, "attentionCount": 3},
    ),
}


@pytest.mark.parametrize("case", list(_INDEPENDENT_CASES))
@pytest.mark.asyncio
async def test_cursor_walk_matches_an_independent_calculation(
    tmp_path: Path, case: str
) -> None:
    now = datetime.now(UTC)
    definitions, temporal, _ = _attention_population(now)
    theirs = [_stored_definition(owner_id="someone-else", name="Probe later x")]
    query, key, expected_metrics = _INDEPENDENT_CASES[case]
    matching = [
        item
        for item in definitions
        if query.get("schedule", "").lower() in item.name.lower()
    ]
    expected = sorted(
        matching,
        key=lambda item: (key(item, temporal), str(item.id)),
        reverse=query.get("sortDir", "desc") == "desc",
    )

    async with _listing_api(tmp_path, definitions + theirs, temporal) as get:
        rows, pages = await _walk(get, **query, limit=4)

    assert [row["id"] for row in rows] == [str(item.id) for item in expected]
    assert {page["count"] for page in pages} == {len(expected)}
    assert _metrics_from_rows(rows, now) == expected_metrics
    for page in pages:
        assert _metrics(page) == expected_metrics


_DESCRIBE_CASES = {
    # A column sort describes enabled matches, which the totals need, and
    # the page's disabled rows; never another schedule.
    "column sort": ({"limit": 10}, False, 36),
    "disabled rows on the page": ({"limit": 3, "sortDir": "asc"}, False, 36),
    # Runtime orders and filters need every matching schedule's state.
    "runtime order": ({"limit": 10, "sort": "nextRunAt"}, True, 36),
    "runtime filter": ({"limit": 10, "state": "active"}, True, 30),
}


@pytest.mark.parametrize("case", list(_DESCRIBE_CASES))
@pytest.mark.asyncio
async def test_describes_stay_bounded_and_skip_irrelevant_definitions(
    tmp_path: Path, case: str
) -> None:
    from datetime import timedelta

    now = datetime.now(UTC)
    enabled = [
        _stored_definition(name=f"Match {index}", updated_at=now - timedelta(hours=1))
        for index in range(30)
    ]
    disabled = [
        _stored_definition(
            name=f"Match paused {index}",
            enabled=False,
            updated_at=now - timedelta(days=1, minutes=index),
        )
        for index in range(6)
    ]
    others = [_stored_definition(name=f"Other {index}") for index in range(20)]
    theirs = [
        _stored_definition(owner_id="someone-else", name=f"Match theirs {index}")
        for index in range(5)
    ]
    everything = enabled + disabled + others + theirs
    temporal = _CountingTemporal(
        listed={
            item.temporal_schedule_id: _listed_schedule(
                next_run=now + timedelta(hours=1)
            )
            for item in everything
        },
        bare=True,
        delay=0.005,
    )
    query, by_runtime, count = _DESCRIBE_CASES[case]

    async with _listing_api(tmp_path, everything, temporal) as get:
        page = await get(schedule="match", **query)

    assert page["count"] == count
    assert _metrics(page)["next24hCount"] == 30
    described = set(temporal.describe_calls)
    assert len(described) == len(temporal.describe_calls)
    shown_disabled = {UUID(row["id"]) for row in page["items"] if not row["enabled"]}
    expected = {item.id for item in enabled} | (
        {item.id for item in disabled} if by_runtime else shown_disabled
    )
    assert described == expected
    assert temporal.peak == 8


@pytest.mark.asyncio
async def test_schedule_filter_matches_the_text_the_row_shows(tmp_path: Path) -> None:
    definitions = [
        _stored_definition(name="50% off", schedule=False),
        _stored_definition(name="under_score", schedule=False),
        _stored_definition(name="Plain", description="Nightly CLEANUP", schedule=False),
        _stored_definition(name="Other", schedule=False),
    ]
    by_name = {item.name: str(item.id) for item in definitions}
    plain_id = by_name["Plain"]

    async with _listing_api(tmp_path, definitions, _CountingTemporal()) as get:

        async def names(needle: str) -> list[str]:
            page = await get(schedule=needle, sort="name", sortDir="asc")
            assert page["count"] == len(page["items"])
            return [row["name"] for row in page["items"]]

        assert await names("0%") == ["50% off"]
        assert await names("R_S") == ["under_score"]
        assert await names("%") == ["50% off"]
        assert await names("_") == ["under_score"]
        assert await names("cleanup") == ["Plain"]
        # The ID matches as shown, hyphens included, after the name.
        assert await names(plain_id[6:12].upper()) == ["Plain"]
        assert await names(f"plain {plain_id[:4]}") == ["Plain"]
        assert await names(f"{plain_id[-4:]} nightly") == ["Plain"]
        assert await names("off under") == []


@pytest.mark.asyncio
async def test_cancelled_list_request_leaves_no_describe_outstanding(
    tmp_path: Path,
) -> None:
    import asyncio

    definitions = [_stored_definition(name=f"Slow {index}") for index in range(20)]
    release = asyncio.Event()
    temporal = _CountingTemporal(
        listed={
            item.temporal_schedule_id: _listed_schedule() for item in definitions
        },
        bare=True,
        release=release,
    )

    async with _stored_schedules(tmp_path, definitions) as session_maker:
        async with session_maker() as session:
            request = asyncio.create_task(
                recurring_router.list_recurring_workflows(
                    scope="personal",
                    limit=50,
                    **LIST_DEFAULTS,
                    service=RecurringWorkflowsService(
                        session, temporal_client_adapter=temporal, owner_id=_LIST_OWNER
                    ),
                    user=OperatorAdmission(via="loopback"),
                )
            )
            async with asyncio.timeout(5):
                while temporal.outstanding < 8:
                    await asyncio.sleep(0.01)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request

    assert temporal.outstanding == 0
    assert temporal.cancelled == 8
    assert len(temporal.describe_calls) == 8


@pytest.mark.asyncio
async def test_list_reports_latest_finished_execution_and_newer_running_without_per_row_reads(tmp_path):
    from datetime import timedelta
    from api_service.db.models import RecurringWorkflowRun, TemporalExecutionRecord
    from moonmind.statuses.workflow import MoonMindWorkflowState
    from api_service.db.models import TemporalWorkflowType

    first = _stored_definition(name="First", schedule=False)
    second = _stored_definition(name="Second", schedule=False)
    now = datetime(2026, 12, 28, 9, tzinfo=UTC)
    reads = []
    async with _stored_schedules(tmp_path, [first, second]) as sessions:
        async with sessions() as session:
            for name, delta, state, close, outcome in [
                ("old", -5, MoonMindWorkflowState.COMPLETED, -4, RecurringWorkflowRunOutcome.ENQUEUED),
                ("failed", -3, MoonMindWorkflowState.FAILED, -2, RecurringWorkflowRunOutcome.ENQUEUED),
                ("running", -1, MoonMindWorkflowState.EXECUTING, None, RecurringWorkflowRunOutcome.ENQUEUED),
                ("skipped", 0, MoonMindWorkflowState.COMPLETED, 0, RecurringWorkflowRunOutcome.SKIPPED),
            ]:
                workflow_id = f"mm:{name}"
                started = now + timedelta(hours=delta)
                session.add(TemporalExecutionRecord(
                    workflow_id=workflow_id, run_id=name, namespace="default",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    state=state, entry="user_workflow", owner_id=_LIST_OWNER,
                    started_at=started, created_at=started,
                    closed_at=None if close is None else now + timedelta(hours=close),
                ))
                session.add(RecurringWorkflowRun(
                    definition_id=first.id, scheduled_for=started,
                    outcome=outcome, temporal_workflow_id=workflow_id,
                    created_at=started,
                ))
            await session.commit()
        async with _list_api(sessions, _CountingTemporal(), reads=reads) as get:
            page = await get(limit=50)
    rows = {row["name"]: row for row in page["items"]}
    result = rows["First"]["lastResult"]
    assert result["available"] is True
    assert result["workflowId"] == "mm:failed"
    assert result["state"] == "failed"
    assert _aware(result["endedAt"]) == now - timedelta(hours=2)
    assert result["newerRunGoing"] is True
    assert rows["Second"]["lastResult"]["available"] is True
    assert rows["Second"]["lastResult"]["workflowId"] is None
    assert sum("result_rank" in columns for columns, _ in reads) == 1


@pytest.mark.asyncio
async def test_last_result_lookup_failure_does_not_hide_schedules(tmp_path, monkeypatch):
    monkeypatch.setattr(
        RecurringWorkflowsService, "last_results_for_definitions",
        AsyncMock(side_effect=RuntimeError("lookup unavailable")),
    )
    definitions = [_stored_definition(name=f"Schedule {index}", schedule=False) for index in range(3)]
    async with _listing_api(tmp_path, definitions, _CountingTemporal()) as get:
        response = await get(limit=50)
    assert response["count"] == 3
    assert len(response["items"]) == 3
    assert all(row["lastResult"]["available"] is False for row in response["items"])


@pytest.mark.asyncio
async def test_list_includes_native_schedule_occurrences_without_dispatch_receipts(tmp_path):
    from datetime import timedelta
    from api_service.db.models import (
        RecurringWorkflowRun, TemporalExecutionRecord, TemporalExecutionOwnerType,
        TemporalWorkflowType,
    )
    from moonmind.statuses.workflow import MoonMindWorkflowState
    from moonmind.workflows.temporal.schedule_mapping import make_scheduled_workflow_id_base
    from moonmind.security.resource_owner import OPERATOR_OWNER_ID

    personal = _stored_definition(name="Personal native")
    theirs = _stored_definition(name="Foreign native", owner_id="someone-else")
    system = _stored_definition(name="System native", owner_id=OPERATOR_OWNER_ID)
    retained = _stored_definition(name="Retained native", owner_id=OPERATOR_OWNER_ID,
                                  owner_user_id=uuid4())
    now = datetime(2026, 12, 28, 9, tzinfo=UTC)
    reads = []
    async with _stored_schedules(tmp_path, [personal, theirs, system, retained]) as sessions:
        async with sessions() as session:
            def occurrence(definition, hour, *, owner=None, owner_type=TemporalExecutionOwnerType.USER,
                           state=MoonMindWorkflowState.COMPLETED, deferred=False,
                           memo_definition=None, malformed=False, receipt=None):
                started = now + timedelta(hours=hour)
                workflow_id = (
                    make_scheduled_workflow_id_base(definition.id) + "-" +
                    (started.isoformat().replace("+00:00", "Z") if not malformed else "not-an-occurrence")
                )
                session.add(TemporalExecutionRecord(
                    workflow_id=workflow_id, run_id=str(uuid4()), namespace="default",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    state=state, entry="user_workflow", owner_id=owner or definition.owner_id,
                    owner_type=owner_type, started_at=started, created_at=started,
                    closed_at=None if state == MoonMindWorkflowState.EXECUTING else started + timedelta(minutes=1),
                    memo={"definitionId": str(memo_definition or definition.id)},
                    parameters={"system": {"recurrence": {"definitionId": str(definition.id)}}},
                    finish_summary_json={"scheduleDisposition": "provider_unavailable"} if deferred else None,
                ))
                if receipt is not None:
                    session.add(RecurringWorkflowRun(
                        definition_id=definition.id, scheduled_for=started, outcome=receipt,
                        temporal_workflow_id=workflow_id, created_at=started,
                    ))
                return workflow_id

            occurrence(personal, -8, receipt=RecurringWorkflowRunOutcome.ENQUEUED)
            latest = occurrence(personal, -7, state=MoonMindWorkflowState.FAILED)
            occurrence(personal, -6, state=MoonMindWorkflowState.EXECUTING)
            occurrence(personal, -5, deferred=True)
            occurrence(personal, -4, owner="someone-else")
            occurrence(personal, -3, memo_definition=theirs.id)
            occurrence(personal, -2, malformed=True)
            occurrence(personal, -1, receipt=RecurringWorkflowRunOutcome.DISPATCH_ERROR)
            occurrence(theirs, 0, memo_definition=personal.id, owner=_LIST_OWNER)
            system_run = occurrence(system, -1, owner="system", owner_type=TemporalExecutionOwnerType.SYSTEM)
            retained_run = occurrence(retained, -1, owner=str(retained.owner_user_id))
            await session.commit()

        async with _list_api(sessions, _CountingTemporal(), reads=reads) as get:
            rows = {row["name"]: row for row in (await get(limit=50))["items"]}
        assert set(rows) == {"Personal native"}
        result = rows["Personal native"]["lastResult"]
        assert result["workflowId"] == latest
        assert result["state"] == "failed"
        assert result["newerRunGoing"] is True
        assert sum("result_rank" in columns for columns, _ in reads) == 1

        async with _list_api(sessions, _CountingTemporal(), owner_id=OPERATOR_OWNER_ID) as get:
            operator_rows = {row["name"]: row for row in (await get(limit=50))["items"]}
        assert set(operator_rows) == {"System native", "Retained native"}
        assert operator_rows["System native"]["lastResult"]["workflowId"] == system_run
        assert operator_rows["Retained native"]["lastResult"]["workflowId"] == retained_run
