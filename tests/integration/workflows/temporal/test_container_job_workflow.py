"""Temporal test-server and replay evidence for MoonLadderStudios/MoonMind#3277."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from moonmind.config.settings import settings
from moonmind.workflows.temporal.client import TemporalClientAdapter
from moonmind.workflows.temporal.workflows.container_job import (
    MoonMindContainerJobWorkflow,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.integration_ci]

JOB_ID = "container-job:fedcba9876543210fedcba9876543210"

# MoonLadderStudios/MoonMind#5490: a job held for its maximum 24-hour timeout
# stays below Temporal's 10,240-event history warning, a fifth of the
# 51,200-event limit that would terminate it before stop, evidence, removal
# and cleanup.
LONG_JOB_HISTORY_EVENT_BUDGET = 10_000

Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def _input(*, timeout: int = 60, observe_interval: int = 1) -> dict[str, Any]:
    return {
        "jobId": JOB_ID,
        "observeIntervalSeconds": observe_interval,
        "request": {
            "idempotencyKey": "issue-3277-integration",
            "source": {"source": "workflow", "workflowId": "mm:3277"},
            "spec": {
                "image": "python:3.13",
                "workspaceRef": {
                    "kind": "external_state",
                    "artifactRef": "art_workspace",
                },
                "resources": {"cpuMillis": 1000, "memoryMiB": 512},
                "timeoutSeconds": timeout,
            },
        },
    }


def _observe_running_then_succeed(polls: int) -> Handler:
    observed = 0

    async def observe(payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        nonlocal observed
        observed += 1
        if observed <= polls:
            return {"contractVersion": "v1", "running": True}
        return {"contractVersion": "v1", "terminalState": "succeeded", "exitCode": 0}

    return observe


def _activities(overrides: dict[str, Handler] | None = None) -> list[Any]:
    overrides = overrides or {}
    names = (
        "resolve_workspace",
        "acquire_image",
        "create_container",
        "start_container",
        "observe_container",
        "reconcile_container",
        "stop_container",
        "remove_container",
        "publish_evidence",
        "project_status",
        "repair_projection",
        "cleanup",
    )
    handlers = []
    for operation in names:
        def make_handler(op: str):
            async def handler(payload: dict[str, Any]) -> dict[str, Any]:
                if op in overrides:
                    return await overrides[op](payload)
                if op == "resolve_workspace":
                    return {
                        "contractVersion": "v1",
                        "resolvedWorkspaceRef": "ws:resolved",
                    }
                if op == "acquire_image":
                    return {
                        "contractVersion": "v1",
                        "resolvedImageRef": "sha256:image",
                    }
                if op == "create_container":
                    return {"contractVersion": "v1", "containerRef": "owned:3277"}
                if op == "observe_container":
                    return {
                        "contractVersion": "v1",
                        "terminalState": "succeeded",
                        "exitCode": 0,
                    }
                if op == "publish_evidence":
                    return {
                        "contractVersion": "v1",
                        "logsRef": "art:logs",
                        "artifactsRef": "art:outputs",
                    }
                return {"contractVersion": "v1"}

            return handler

        handler = make_handler(operation)
        handler.__name__ = f"container_job_{operation}"
        handlers.append(activity.defn(name=f"container_job.{operation}")(handler))
    return handlers


async def _run_job(
    payload: dict[str, Any], overrides: dict[str, Handler] | None = None
) -> tuple[dict[str, Any], WorkflowHistory]:
    workflow_queue = f"container-job-workflow-{uuid4()}"
    activity_queue = settings.temporal.activity_agent_runtime_task_queue
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(
                Worker(
                    env.client,
                    task_queue=workflow_queue,
                    workflows=[MoonMindContainerJobWorkflow],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                )
            )
            await stack.enter_async_context(
                Worker(
                    env.client,
                    task_queue=activity_queue,
                    activities=_activities(overrides),
                )
            )
            handle = await env.client.start_workflow(
                MoonMindContainerJobWorkflow.run,
                payload,
                id=f"container-job-boundary-{uuid4()}",
                task_queue=workflow_queue,
            )
            result = await handle.result()
            history = await handle.fetch_history()
    return result, history


def _scheduled(history: WorkflowHistory, activity_type: str) -> list[Any]:
    return [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == activity_type
    ]


def _projected_states(history: WorkflowHistory) -> list[str]:
    return [
        json.loads(attributes.input.payloads[0].data)["state"]
        for attributes in _scheduled(history, "container_job.project_status")
    ]


_PULL_BUDGET = "container-job-image-pull-budget-v1"
_LAUNCH_HEARTBEAT = "container-job-launch-heartbeat-v1"
_BOUNDED_OBSERVE = "container-job-bounded-observe-history-v1"


@pytest.mark.parametrize(
    ("recorded_before", "disabled_patches"),
    [
        ("current", frozenset()),
        ("bounded_history", frozenset({_LAUNCH_HEARTBEAT, _BOUNDED_OBSERVE})),
        (
            "pull_budget",
            frozenset({_PULL_BUDGET, _LAUNCH_HEARTBEAT, _BOUNDED_OBSERVE}),
        ),
    ],
)
async def test_container_job_executes_on_test_server_and_replays(
    monkeypatch, recorded_before, disabled_patches
) -> None:
    from moonmind.workflows.temporal.workflows import container_job

    original_patch = container_job._workflow_patch_enabled
    monkeypatch.setattr(
        container_job,
        "_workflow_patch_enabled",
        lambda patch: False if patch in disabled_patches else original_patch(patch),
    )
    polls = 3
    result, history = await _run_job(
        _input(),
        {"observe_container": _observe_running_then_succeed(polls)},
    )

    assert result["state"] == "succeeded"
    assert result["logsRef"] == "art:logs"
    assert result["projectionSequence"] > 0
    (acquisition,) = _scheduled(history, "container_job.acquire_image")
    (creation,) = _scheduled(history, "container_job.create_container")
    running_projections = _projected_states(history).count("running")
    if recorded_before == "current":
        assert acquisition.start_to_close_timeout.seconds == 1800
        assert acquisition.schedule_to_close_timeout.seconds == 3660
        for launch in (acquisition, creation):
            assert launch.heartbeat_timeout.seconds == 60
            assert launch.retry_policy.maximum_attempts == 3
        assert running_projections == 1
    else:
        # In-flight jobs keep their recorded command shape.
        assert acquisition.start_to_close_timeout.seconds == (
            300 if recorded_before == "pull_budget" else 1800
        )
        for launch in (acquisition, creation):
            assert launch.heartbeat_timeout.ToTimedelta() == timedelta(0)
        assert creation.retry_policy.maximum_attempts == 1
        assert running_projections == polls + 1
    # Replay the retained command shape with the current implementation.
    monkeypatch.setattr(container_job, "_workflow_patch_enabled", original_patch)
    await Replayer(
        workflows=[MoonMindContainerJobWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


async def test_job_held_for_24_hours_keeps_bounded_history_and_cleans_up() -> None:
    async def observe_running(payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        return {"contractVersion": "v1", "running": True, "logCursor": "cursor"}

    # The production observation interval and the contract's longest timeout.
    result, history = await _run_job(
        _input(timeout=86_400, observe_interval=10),
        {"observe_container": observe_running},
    )

    events = list(history.events)
    elapsed = events[-1].event_time.ToDatetime() - events[0].event_time.ToDatetime()
    assert elapsed >= timedelta(hours=24)
    assert result["state"] == "timed_out"
    assert len(events) < LONG_JOB_HISTORY_EVENT_BUDGET, len(events)
    assert _projected_states(history).count("running") == 1
    # Termination never pre-empts the owned workload's shutdown and cleanup.
    for cleanup in (
        "container_job.stop_container",
        "container_job.publish_evidence",
        "container_job.remove_container",
        "container_job.cleanup",
    ):
        assert len(_scheduled(history, cleanup)) == 1, cleanup
    assert result["cleanup"]["state"] == "succeeded"
    await Replayer(
        workflows=[MoonMindContainerJobWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


async def test_abandoned_image_acquisition_retries_within_heartbeat_window() -> None:
    attempts: list[activity.Info] = []

    async def acquire_image(payload: dict[str, Any]) -> dict[str, Any]:
        del payload
        info = activity.info()
        attempts.append(info)
        if info.attempt == 1:
            # A hard-killed worker: the attempt neither heartbeats nor
            # completes, so only its heartbeat timeout can release it.
            activity.raise_complete_async()
        return {"contractVersion": "v1", "resolvedImageRef": "sha256:image"}

    result, history = await _run_job(
        _input(timeout=7200), {"acquire_image": acquire_image}
    )

    assert result["state"] == "succeeded"
    assert [info.attempt for info in attempts] == [1, 2]
    heartbeat_timeout = attempts[0].heartbeat_timeout
    assert heartbeat_timeout == timedelta(seconds=60)
    retry_delay = (
        attempts[1].current_attempt_scheduled_time
        - attempts[0].current_attempt_scheduled_time
    )
    # The retry starts after the heartbeat timeout plus a short retry backoff,
    # not after the 1800 s start-to-close window.
    assert heartbeat_timeout <= retry_delay <= heartbeat_timeout + timedelta(seconds=10)
    (acquisition,) = _scheduled(history, "container_job.acquire_image")
    # One full attempt's window is still available to the retry.
    assert (
        acquisition.schedule_to_close_timeout.seconds - retry_delay.total_seconds()
        >= acquisition.start_to_close_timeout.seconds
    )


async def test_closed_container_job_replay_attaches_without_new_execution() -> None:
    adapter_job_id = "container-job:" + uuid4().hex
    payload = _input()
    payload["jobId"] = adapter_job_id
    payload["request"]["idempotencyKey"] = f"closed-replay:{adapter_job_id}"

    async with await WorkflowEnvironment.start_time_skipping() as env:
        adapter = TemporalClientAdapter(client=env.client)
        workflow_queue = adapter.resolve_workflow_task_queue("MoonMind.ContainerJob")
        activity_queue = settings.temporal.activity_agent_runtime_task_queue
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(
                Worker(
                    env.client,
                    task_queue=workflow_queue,
                    workflows=[MoonMindContainerJobWorkflow],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                )
            )
            await stack.enter_async_context(
                Worker(
                    env.client,
                    task_queue=activity_queue,
                    activities=_activities(),
                )
            )
            first = await adapter.start_container_job(payload)
            first_handle = env.client.get_workflow_handle(
                first.workflow_id,
                run_id=first.run_id,
            )
            assert (await first_handle.result())["state"] == "succeeded"

            replay = await adapter.start_container_job(payload)

    assert replay.workflow_id == first.workflow_id
    assert replay.run_id == first.run_id
