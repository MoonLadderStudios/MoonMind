"""Recurring schedules that target retired ``MoonMind.ManifestIngest``.

A retired target never reaches Temporal through any schedule path: creating,
triggering, updating, or unpausing one is rejected before persistence or an
adapter call, and reconciliation pauses an old schedule instead of recreating
it, even when its catch-up policy would normally backfill. An ordinary
schedule with the same policy still runs.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import RecurringWorkflowDefinition
from api_service.services.recurring_workflows_service import (
    RecurringWorkflowsService,
    RecurringWorkflowValidationError,
)
from moonmind.workflows.temporal.schedule_errors import ScheduleNotFoundError

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def _recurring_db(tmp_path: Path):
    from api_service.db.models import Base

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/retired_manifest_schedules.db", future=True
    )
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with maker() as session:
            yield session
    finally:
        await engine.dispose()


def _adapter() -> MagicMock:
    adapter = MagicMock()
    adapter.create_schedule = AsyncMock(return_value="mm-schedule:id")
    adapter.update_schedule = AsyncMock()
    adapter.pause_schedule = AsyncMock()
    adapter.unpause_schedule = AsyncMock()
    adapter.trigger_schedule = AsyncMock(
        return_value=SimpleNamespace(workflow_id=None, run_id=None, scheduled_at=None)
    )
    adapter.delete_schedule = AsyncMock()
    adapter.describe_schedule = AsyncMock()
    adapter.resolve_workflow_task_queue = MagicMock(return_value="mm.workflow.user.v2")
    return adapter


_RETIRED_TARGET = {
    "workflowType": "MoonMind.ManifestIngest",
    "initialParameters": {"task": {"instructions": "retired work"}},
}

_CATCHUP_ALL = {
    "overlap": {"mode": "skip"},
    "catchup": {"mode": "all", "maxBackfill": 3},
    "jitterSeconds": 0,
}


async def _saved_definition(
    session, *, target: dict, enabled: bool = True, schedule_id: str
) -> RecurringWorkflowDefinition:
    definition = RecurringWorkflowDefinition(
        name="Saved schedule",
        enabled=enabled,
        schedule_type="cron",
        cron="0 6 * * *",
        timezone="UTC",
        scope_type="personal",
        owner_user_id=uuid4(),
        target=dict(target),
        policy=dict(_CATCHUP_ALL),
        temporal_schedule_id=schedule_id,
    )
    session.add(definition)
    await session.commit()
    return definition


async def test_create_rejects_retired_target_before_persistence(tmp_path: Path) -> None:
    async with _recurring_db(tmp_path) as session:
        adapter = _adapter()
        service = RecurringWorkflowsService(session, temporal_client_adapter=adapter)
        with pytest.raises(RecurringWorkflowValidationError, match="was retired"):
            await service.create_definition(
                name="Retired Manifest",
                description=None,
                enabled=True,
                schedule_type="cron",
                cron="0 6 * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=uuid4(),
                target=dict(_RETIRED_TARGET),
                policy=dict(_CATCHUP_ALL),
                agent_profile_selection=None,
                actor=None,
            )
        adapter.create_schedule.assert_not_awaited()
        rows = (
            (await session.execute(select(RecurringWorkflowDefinition))).scalars().all()
        )
        assert rows == []


async def test_reconcile_pauses_retired_schedule_without_recreating_it(
    tmp_path: Path,
) -> None:
    """Even a missing Temporal Schedule with catchup=all is paused, not recreated."""
    async with _recurring_db(tmp_path) as session:
        adapter = _adapter()
        adapter.describe_schedule = AsyncMock(side_effect=ScheduleNotFoundError("gone"))
        service = RecurringWorkflowsService(session, temporal_client_adapter=adapter)
        await _saved_definition(
            session, target=_RETIRED_TARGET, schedule_id="mm-schedule:old-manifest"
        )

        await service.reconcile_schedules(limit=10)

        adapter.pause_schedule.assert_awaited_once()
        adapter.create_schedule.assert_not_awaited()
        adapter.update_schedule.assert_not_awaited()


async def test_ensure_action_current_rejects_retired_target_before_describe(
    tmp_path: Path,
) -> None:
    async with _recurring_db(tmp_path) as session:
        adapter = _adapter()
        service = RecurringWorkflowsService(session, temporal_client_adapter=adapter)
        retired = await _saved_definition(
            session, target=_RETIRED_TARGET, schedule_id="mm-schedule:old-manifest"
        )

        with pytest.raises(RecurringWorkflowValidationError, match="was retired"):
            await service._ensure_schedule_action_current(retired)

        adapter.describe_schedule.assert_not_awaited()
        adapter.update_schedule.assert_not_awaited()
        adapter.create_schedule.assert_not_awaited()


async def test_manual_trigger_rejects_retired_target_before_temporal(
    tmp_path: Path,
) -> None:
    async with _recurring_db(tmp_path) as session:
        adapter = _adapter()
        service = RecurringWorkflowsService(session, temporal_client_adapter=adapter)
        retired = await _saved_definition(
            session, target=_RETIRED_TARGET, schedule_id="mm-schedule:old-manifest"
        )

        with pytest.raises(RecurringWorkflowValidationError, match="was retired"):
            await service.create_manual_run(retired)

        adapter.trigger_schedule.assert_not_awaited()
        adapter.create_schedule.assert_not_awaited()


async def test_update_and_unpause_reject_retired_target(tmp_path: Path) -> None:
    async with _recurring_db(tmp_path) as session:
        adapter = _adapter()
        service = RecurringWorkflowsService(session, temporal_client_adapter=adapter)
        retired = await _saved_definition(
            session,
            target=_RETIRED_TARGET,
            enabled=False,
            schedule_id="mm-schedule:old-manifest",
        )

        with pytest.raises(RecurringWorkflowValidationError, match="was retired"):
            await service.update_definition(retired, target=dict(_RETIRED_TARGET))
        with pytest.raises(RecurringWorkflowValidationError, match="was retired"):
            await service.update_definition(retired, enabled=True)

        adapter.unpause_schedule.assert_not_awaited()
        adapter.update_schedule.assert_not_awaited()


async def test_ordinary_schedule_with_the_same_policy_still_runs(
    tmp_path: Path,
) -> None:
    """An ordinary target still triggers and is recreated with its catch-up policy."""
    from moonmind.workflows.temporal.client import ScheduleTriggerResult

    async with _recurring_db(tmp_path) as session:
        adapter = _adapter()
        adapter.trigger_schedule.return_value = ScheduleTriggerResult(
            workflow_id="ordinary-workflow",
            run_id="ordinary-run",
            disposition="started",
        )
        service = RecurringWorkflowsService(session, temporal_client_adapter=adapter)
        definition = await _saved_definition(
            session,
            target={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {"workflow": {"instructions": "ordinary work"}},
            },
            schedule_id="mm-schedule:ordinary",
        )

        run = await service.create_manual_run(definition)
        adapter.trigger_schedule.assert_awaited_once()
        assert run.outcome.value == "enqueued"
        assert run.temporal_workflow_id == "ordinary-workflow"
        assert run.temporal_run_id == "ordinary-run"

        missing = _adapter()
        missing.describe_schedule = AsyncMock(side_effect=ScheduleNotFoundError("gone"))
        await RecurringWorkflowsService(
            session, temporal_client_adapter=missing
        ).reconcile_schedules(limit=10)
        missing.create_schedule.assert_awaited_once()
