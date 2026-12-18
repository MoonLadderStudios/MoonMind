"""The Schedules list reads one Temporal listing instead of a describe per
schedule (MoonLadderStudios/MoonMind#5745). On a real server, a listed
schedule must read as the same schedule described: paused state, next run
and the latest action.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from temporalio.client import (
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleSpec,
    ScheduleState,
)
from temporalio.testing import WorkflowEnvironment

from api_service.services.recurring_workflows_service import RecurringWorkflowsService
from moonmind.workflows.temporal.client import TemporalClientAdapter
from moonmind.workflows.temporal.schedule_mapping import make_schedule_id

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


async def _create(client, *, paused: bool) -> SimpleNamespace:
    definition_id = uuid.uuid4()
    schedule_id = make_schedule_id(definition_id)
    await client.create_schedule(
        schedule_id,
        Schedule(
            action=ScheduleActionStartWorkflow(
                "MoonMind.UserWorkflow",
                args=[{"run_input": "listing"}],
                id=f"mm:{definition_id}",
                task_queue="schedule-listing-test",
            ),
            spec=ScheduleSpec(cron_expressions=["0 9 * * *"]),
            state=ScheduleState(paused=paused),
        ),
    )
    return SimpleNamespace(
        id=definition_id,
        enabled=True,
        temporal_schedule_id=schedule_id,
        next_run_at=None,
        last_scheduled_for=None,
        last_dispatch_status=None,
        last_dispatch_error=None,
    )


async def test_listed_schedules_read_as_described() -> None:
    async with await WorkflowEnvironment.start_local() as env:
        adapter = TemporalClientAdapter(client=env.client)
        running = await _create(env.client, paused=False)
        paused = await _create(env.client, paused=True)
        triggered = await _create(env.client, paused=False)
        await env.client.get_schedule_handle(triggered.temporal_schedule_id).trigger()
        definitions = [running, paused, triggered]

        # The listing comes from visibility, which trails the schedules.
        for _ in range(100):
            listing = await adapter.list_schedules_by_id()
            entries = [listing.get(item.temporal_schedule_id) for item in definitions]
            listed_all = all(entry is not None and entry.info for entry in entries)
            if listed_all and entries[2].info.recent_actions:
                break
            await asyncio.sleep(0.2)
        else:
            pytest.fail("Temporal never listed the created schedules")

        service = RecurringWorkflowsService(None, temporal_client_adapter=adapter)
        listed = await service.runtime_summaries_for_definitions(definitions)
        described = {
            item.id: await service.runtime_summary_for_definition(item)
            for item in definitions
        }

    assert listed == described
    assert listed[running.id].next_run_at is not None
    assert listed[paused.id].next_run_at is None
    assert listed[triggered.id].last_dispatch_status == "enqueued"
    assert listed[triggered.id].last_scheduled_for is not None
