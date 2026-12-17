"""A scheduled janitor pass resumes where the last completed one stopped.

MoonLadderStudios/MoonMind#5732: each scheduled run is a new workflow, and any
worker may take it, so the position has to come from Temporal. Only the server
decides what a schedule hands its next run, so this uses a real one.
"""

from __future__ import annotations

import asyncio

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from moonmind.workflows.temporal.activity_catalog import build_default_activity_catalog
from moonmind.workflows.temporal.client import (
    OMNIGENT_OAUTH_HOST_JANITOR_SCHEDULE_ID,
    TemporalClientAdapter,
)
from moonmind.workflows.temporal.data_converter import MOONMIND_TEMPORAL_DATA_CONVERTER
from moonmind.workflows.temporal.workflows.omnigent_oauth_host_janitor import (
    MoonMindOmnigentOAuthHostJanitorWorkflow,
)
from tests.helpers.temporal_visibility import register_deployment_search_attributes

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.integration_ci,
    pytest.mark.temporal_boundary,
]


async def test_schedule_carries_the_position_past_failed_runs_and_worker_restarts():
    received: list[dict] = []

    @activity.defn(name="integration.omnigent.oauth_host_janitor")
    async def janitor_pass(payload: dict) -> dict:
        received.append(payload)
        if len(received) == 2:
            raise ApplicationError("worker lost", non_retryable=True)
        return {
            "status": "completed",
            "genericHost": {
                "resume": {
                    "lead": "hostLeases",
                    "runtimeBindings": f"binding-{len(received)}",
                }
            },
        }

    async with await WorkflowEnvironment.start_local(
        data_converter=MOONMIND_TEMPORAL_DATA_CONVERTER
    ) as env:
        await register_deployment_search_attributes(env)
        adapter = TemporalClientAdapter(client=env.client)
        # A yearly schedule: every run below is triggered by the test.
        cron = "0 0 1 1 *"

        async def register():
            # The API registers the schedule again at every startup.
            await adapter.ensure_omnigent_oauth_host_janitor_schedule(
                cron_expression=cron
            )

        await register()
        schedule = env.client.get_schedule_handle(
            OMNIGENT_OAUTH_HOST_JANITOR_SCHEDULE_ID
        )
        workflow_queue = (await schedule.describe()).schedule.action.task_queue
        activity_queue = (
            build_default_activity_catalog()
            .resolve_activity("integration.omnigent.oauth_host_janitor")
            .task_queue
        )

        async def run_pass():
            """Trigger one run, with workers of its own, and let it close."""

            started = (await schedule.describe()).info.num_actions
            async with (
                Worker(
                    env.client,
                    task_queue=workflow_queue,
                    workflows=[MoonMindOmnigentOAuthHostJanitorWorkflow],
                ),
                Worker(
                    env.client, task_queue=activity_queue, activities=[janitor_pass]
                ),
            ):
                await schedule.trigger()
                async with asyncio.timeout(30):
                    while True:
                        info = (await schedule.describe()).info
                        if info.num_actions > started and not info.running_actions:
                            return
                        await asyncio.sleep(0.1)

        await run_pass()
        await run_pass()  # This run fails.
        await register()
        await run_pass()
        await run_pass()

    saved = {"lead": "hostLeases", "runtimeBindings": "binding-1"}
    assert received == [
        {},
        {"genericHostResume": saved},
        {"genericHostResume": saved},
        {"genericHostResume": {**saved, "runtimeBindings": "binding-3"}},
    ]
