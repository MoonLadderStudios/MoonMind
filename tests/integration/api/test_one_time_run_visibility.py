"""Temporal-backed origin filtering for one-time runs (including Run now)."""

import asyncio
import shutil

import pytest
from starlette.requests import Request
from temporalio.client import Schedule, ScheduleActionStartWorkflow, ScheduleSpec, ScheduleState
from temporalio.common import SearchAttributeKey, SearchAttributePair, TypedSearchAttributes
from temporalio.testing import WorkflowEnvironment

from api_service.api.routers.executions import _build_temporal_execution_query

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


async def test_visibility_excludes_triggered_recurring_schedule_before_pagination():
    key = SearchAttributeKey.for_keyword("mm_state")
    entry = SearchAttributeKey.for_keyword("mm_entry")
    attrs = TypedSearchAttributes([SearchAttributePair(key, "scheduled"), SearchAttributePair(entry, "user_workflow")])
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=shutil.which("temporal"), search_attributes=[key, entry]
    ) as env:
        client = env.client
        # No workflow worker is required: these synthetic starts have real
        # visibility attributes and cannot perform any actual work.
        await client.start_workflow(
            "MoonMind.UserWorkflow", id="mm:one-time", task_queue="unused",
            search_attributes=attrs,
        )
        recurring = await client.create_schedule(
            "test-recurring",
            Schedule(
                action=ScheduleActionStartWorkflow(
                    "MoonMind.UserWorkflow", id="mm:recurring", task_queue="unused",
                    typed_search_attributes=attrs,
                ),
                spec=ScheduleSpec(),
                state=ScheduleState(paused=True),
            ),
        )
        await recurring.trigger()
        base = 'ExecutionStatus="Running" AND mm_state="scheduled"'
        for _ in range(100):
            rows = [row async for row in client.list_workflows(base)]
            if len(rows) == 2:
                break
            await asyncio.sleep(0.2)
        assert len(rows) == 2, "Both synthetic starts must be visible first"
        assert any(row.search_attributes.get("TemporalScheduledById") for row in rows)
        _, query = _build_temporal_execution_query(
            request=Request({"type": "http", "query_string": b"stateIn=scheduled"}),
            workflow_type=None, state=None, state_in="scheduled", state_not_in=None,
            entry=None, repo=None, repo_exact=None, repo_in=None, repo_not_in=None,
            integration=None, target_runtime=None, target_runtime_in=None,
            target_runtime_not_in=None, target_skill_in=None, target_skill_not_in=None,
            scheduled_from=None, scheduled_to=None, scheduled_blank=None,
            updated_from=None, updated_to=None, created_from=None, created_to=None,
            finished_from=None, finished_to=None, finished_blank=None,
            scope=None, owner_type=None, owner_id=None, exclude_schedule_runs=True,
        )
        # Use the production query builder against real server-side visibility.
        rows = [row async for row in client.list_workflows(query, page_size=1)]
        assert [row.id for row in rows] == ["mm:one-time"]
