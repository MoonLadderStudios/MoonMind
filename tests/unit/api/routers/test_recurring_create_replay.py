"""Recurring Create replay at the real API, service and database boundary.

MoonLadderStudios/MoonMind#5664: a retried recurring Create finds or finishes
the schedule its first attempt saved, through a controlled Temporal adapter.
"""

from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.api.routers.executions import _get_service, router
from api_service.db.base import get_async_session
from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    RecurringWorkflowDefinition,
)
from api_service.services.settings_catalog import SettingsCatalogService
from moonmind.config.settings import settings
from moonmind.security.operator_admission import OperatorAdmission
from tests.helpers.execution_api import _override_user_dependencies
from tests.unit.api.routers.test_executions import _override_temporal_client
from tests.unit.services.test_recurring_workflows_service import (
    _ControlledScheduleAdapter,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def recurring_api(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    monkeypatch.setattr(settings.workflow, "github_repository", "")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/replay.db")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as session:
        for runtime in ("codex_cli", "claude_code"):
            session.add(
                ManagedAgentProviderProfile(
                    profile_id=f"pool-{runtime}",
                    runtime_id=runtime,
                    provider_id="minimax",
                    enabled=True,
                    auth_state="connected",
                    is_default=True,
                    default_model=f"{runtime}-model",
                    default_model_tier=1,
                    model_tiers=[],
                    credential_source="secret_ref",
                    secret_refs={"provider_api_key": "env://MINIMAX_API_KEY"},
                    max_parallel_runs=1,
                    cooldown_after_429_seconds=0,
                )
            )
        await session.commit()

    app = FastAPI()
    app.include_router(router)
    executions = AsyncMock()
    # No one-off execution exists for these keys.
    executions.find_create_execution.return_value = None
    app.dependency_overrides[_get_service] = lambda: executions
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    # The service admits a saved target only for a verified operator.
    operator = OperatorAdmission(via="loopback")
    for dependency, override in list(app.dependency_overrides.items()):
        if getattr(override, "__name__", "") == "_current_user":
            app.dependency_overrides[dependency] = lambda: operator

    async def session_dependency():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_async_session] = session_dependency
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, executions, sessions
    finally:
        await engine.dispose()


def _create_form_request(instructions: str = "Summarize open issues daily."):
    return {
        "type": "task",
        "payload": {
            "task": {"instructions": instructions, "idempotencyKey": "create:e2e"},
            "schedule": {
                "mode": "recurring",
                "cron": "0 8 * * *",
                "timezone": "UTC",
                "name": "Daily summary",
            },
        },
    }


async def _definitions(sessions):
    async with sessions() as session:
        return list(
            (await session.execute(select(RecurringWorkflowDefinition))).scalars()
        )


@pytest.mark.parametrize("failure", [None, "before_accept", "after_accept"])
async def test_retry_resolves_one_schedule_after_an_uncertain_first_result(
    recurring_api, failure
):
    client, executions, sessions = recurring_api
    adapter = _ControlledScheduleAdapter(*([failure] if failure else []))
    executions.client_adapter = adapter

    first = await client.post("/api/executions", json=_create_form_request())
    if failure is None:
        # Saved and dispatched; the caller lost this acknowledgment.
        assert first.status_code == 201, first.text
        definition_id = first.json()["definitionId"]
    else:
        assert first.status_code == 422, first.text
        detail = first.json()["detail"]
        assert detail["code"] == "schedule_synchronization_pending"
        definition_id = detail["definitionId"]
        assert detail["redirectPath"] == f"/schedules/{definition_id}"
    accepted_input = adapter.create_schedule.await_args.kwargs["workflow_input"]

    # The saved default changes and the profile the first attempt resolved
    # is disabled; neither can block recovery or change the saved schedule.
    async with sessions() as session:
        await SettingsCatalogService(session=session).apply_overrides(
            changes={"workflow.default_runtime": "claude_code"},
        )
        await session.execute(
            update(ManagedAgentProviderProfile)
            .where(ManagedAgentProviderProfile.profile_id == "pool-codex_cli")
            .values(enabled=False)
        )
        await session.commit()

    retry = await client.post("/api/executions", json=_create_form_request())

    assert retry.status_code == 201, retry.text
    assert retry.json()["definitionId"] == definition_id
    assert retry.json()["redirectPath"] == f"/schedules/{definition_id}"
    stored = await _definitions(sessions)
    assert [str(row.id) for row in stored] == [definition_id]
    parameters = stored[0].target["initialParameters"]
    assert parameters["targetRuntime"] == "codex_cli"
    assert parameters["profileId"] == "pool-codex_cli"
    assert list(adapter.schedules) == [f"mm-schedule:{definition_id}"]
    schedule_input = adapter.schedules[f"mm-schedule:{definition_id}"]["workflow_input"]
    assert schedule_input == accepted_input
    assert schedule_input["initial_parameters"]["targetRuntime"] == "codex_cli"
    executions.create_execution.assert_not_awaited()


async def test_changed_request_with_a_used_key_is_rejected(recurring_api):
    client, executions, sessions = recurring_api
    executions.client_adapter = _ControlledScheduleAdapter()

    first = await client.post("/api/executions", json=_create_form_request())
    changed = await client.post(
        "/api/executions",
        json=_create_form_request("Summarize open pull requests hourly."),
    )

    assert first.status_code == 201, first.text
    assert changed.status_code == 409, changed.text
    assert changed.json()["detail"]["code"] == "idempotency_key_conflict"
    stored = await _definitions(sessions)
    assert [str(row.id) for row in stored] == [first.json()["definitionId"]]
    assert stored[0].target["initialParameters"]["task"]["instructions"] == (
        "Summarize open issues daily."
    )
