"""Cancelling a run while a step is running finalizes it as canceled.

Temporal cancellation reaches the awaited AgentRun child as
``ChildWorkflowError`` with a ``CancelledError`` cause, not as a bare
``CancelledError``. The run must take one cancellation path whatever the
plan's failure mode: canceled finalization once, a canceled terminal record,
no failure diagnostic, and no later step (MoonLadderStudios/MoonMind#5484).
"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

import pytest
from temporalio import workflow
from temporalio.client import WorkflowExecutionStatus, WorkflowHandle
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from moonmind.schemas.agent_runtime_models import AgentExecutionRequest, AgentRunResult
from moonmind.workflows.temporal.activity_catalog import WORKFLOW_TASK_QUEUE
from moonmind.workflows.temporal.data_converter import MOONMIND_TEMPORAL_DATA_CONVERTER
from moonmind.workflows.temporal.workflows import run as run_module
from moonmind.workflows.temporal.workflows.run import (
    CLOSE_STATUS_CANCELED,
    RUN_CONDITIONAL_REGISTRY_READ_PATCH,
    RUN_PROPAGATE_AGENT_CHILD_CANCELLATION_PATCH,
    STATE_CANCELED,
    MoonMindUserWorkflow,
)

# Spelled out because recorded histories carry this id: renaming it breaks replay.
_CANCELLATION_PATCH = "run-cause-aware-cancellation-v1"
_PRE_PATCH = frozenset(
    {RUN_CONDITIONAL_REGISTRY_READ_PATCH, RUN_PROPAGATE_AGENT_CHILD_CANCELLATION_PATCH}
)
_CURRENT = _PRE_PATCH | {_CANCELLATION_PATCH}
_REAL_PATCHED = workflow.patched
_QUEUE = "run-step-cancellation"
_STEPS = ("implement", "verify")

_PLAN = {"failure_mode": "FAIL_FAST"}
_FINALIZATIONS: list[str] = []
_TERMINAL_RECORDS: list[tuple[str, str]] = []
_FAILURE_DIAGNOSTICS: list[str] = []


@workflow.defn(name="MoonMind.AgentRun")
class _RunningAgentRun:
    """Stays in flight until the parent's cancellation reaches it."""

    @workflow.run
    async def run(self, _request: AgentExecutionRequest) -> AgentRunResult:
        await workflow.wait_condition(lambda: False)
        raise AssertionError("the step never completes on its own")


def _plan_payload() -> bytes:
    return json.dumps(
        {
            "plan_version": "1.0",
            "metadata": {
                "title": "Cancel during a step",
                "created_at": "2026-12-08T00:00:00Z",
                "registry_snapshot": {
                    "digest": "reg:sha256:123",
                    "artifact_ref": "art:sha256:456",
                },
            },
            "policy": {"failure_mode": _PLAN["failure_mode"], "max_concurrency": 1},
            "nodes": [
                {
                    "id": step,
                    "tool": {"type": "agent_runtime", "name": "codex_cli"},
                    "inputs": {
                        "instructions": f"Run the {step} step.",
                        "runtime": {"mode": "codex_cli"},
                    },
                }
                for step in _STEPS
            ],
            # Independent steps: under CONTINUE a failed first step would not
            # stop the second, so only cancellation can.
            "edges": [],
        }
    ).encode("utf-8")


@pytest.fixture
def run_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real run and execution stage; only the stage edges are recorded fakes."""

    async def read_plan(activity_type: str, payload: Any, **_kwargs: Any) -> bytes:
        if activity_type != "artifact.read":
            raise ApplicationError(
                f"unexpected typed activity {activity_type}", non_retryable=True
            )
        return _plan_payload()

    async def unexpected_activity(activity_type: str, *_args: Any, **_kwargs: Any):
        raise ApplicationError(
            f"unexpected activity {activity_type}", non_retryable=True
        )

    async def planning_stage(self, **_kwargs: Any) -> str:
        return "art_plan"

    async def finalizing_stage(self, *, parameters, status, error=None) -> None:
        _FINALIZATIONS.append(status)

    async def record_terminal_state(self, *, state, close_status, **_kwargs) -> None:
        _TERMINAL_RECORDS.append((state, close_status))

    record_failure_diagnostic = MoonMindUserWorkflow._record_failure_diagnostic

    def failure_diagnostic(self, exc, **kwargs):
        _FAILURE_DIAGNOSTICS.append(type(exc).__name__)
        return record_failure_diagnostic(self, exc, **kwargs)

    async def bind_session(self, request, **_kwargs):
        return request

    async def no_record(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    for name, value in {
        "_trusted_owner_metadata": lambda self: ("user", "user-1"),
        "_run_planning_stage": planning_stage,
        "_run_finalizing_stage": finalizing_stage,
        "_record_terminal_state": record_terminal_state,
        "_record_failure_diagnostic": failure_diagnostic,
        "_maybe_bind_workflow_scoped_session": bind_session,
        "_record_step_execution_manifest": no_record,
        "_record_canonical_step_checkpoint": no_record,
    }.items():
        monkeypatch.setattr(MoonMindUserWorkflow, name, value)
    monkeypatch.setattr(run_module, "execute_typed_activity", read_plan)
    monkeypatch.setattr(run_module.workflow, "execute_activity", unexpected_activity)
    monkeypatch.setattr(
        run_module.workflow, "upsert_search_attributes", lambda _a: None
    )
    monkeypatch.setattr(run_module.workflow, "upsert_memo", lambda _m: None)


def _enable(monkeypatch: pytest.MonkeyPatch, patches: frozenset[str]) -> None:
    # Markers outside this journey stay off in every run and replay; the
    # cancellation markers keep real marker semantics.
    monkeypatch.setattr(
        run_module.workflow,
        "patched",
        lambda patch_id: patch_id in patches and _REAL_PATCHED(patch_id),
    )


def _events(history, field: str) -> list[Any]:
    return [getattr(e, field) for e in history.events if e.HasField(field)]


def _failures(history) -> list[str]:
    messages = []
    for field in (
        "workflow_task_failed_event_attributes",
        "workflow_execution_failed_event_attributes",
    ):
        messages += [event.failure.message for event in _events(history, field)]
    return messages


async def _wait_for(predicate, *, timeout: float) -> bool:
    try:
        async with asyncio.timeout(timeout):
            while not await predicate():
                await asyncio.sleep(0.05)
    except TimeoutError:
        return False
    return True


async def _cancel_during_first_step(
    env: WorkflowEnvironment, workflow_id: str
) -> tuple[WorkflowExecutionStatus, Any, list[str]]:
    _FINALIZATIONS.clear()
    _TERMINAL_RECORDS.clear()
    _FAILURE_DIAGNOSTICS.clear()
    handle: WorkflowHandle = await env.client.start_workflow(
        MoonMindUserWorkflow.run,
        {
            "workflow_type": "MoonMind.UserWorkflow",
            "initial_parameters": {
                "repository": "org/repo",
                "publishMode": "none",
                "resolvedSkillsetRef": "art_skills",
            },
        },
        id=workflow_id,
        task_queue=_QUEUE,
    )
    try:

        async def child_running() -> bool:
            history = await handle.fetch_history()
            return bool(
                _events(history, "child_workflow_execution_started_event_attributes")
            )

        if not await _wait_for(child_running, timeout=30):
            history = await handle.fetch_history()
            pytest.fail(
                "the first step's AgentRun child never started: "
                f"{(await handle.describe()).status!r} {_failures(history)}"
            )
        await handle.cancel()

        async def closed() -> bool:
            return (await handle.describe()).status != WorkflowExecutionStatus.RUNNING

        await _wait_for(closed, timeout=30)
        status = (await handle.describe()).status
        history = await handle.fetch_history()
    finally:
        with suppress(RPCError):
            await handle.terminate(reason="step cancellation test cleanup")
    children = [
        event.workflow_id
        for event in _events(
            history, "start_child_workflow_execution_initiated_event_attributes"
        )
    ]
    return status, history, children


def _worker(env: WorkflowEnvironment) -> Worker:
    return Worker(
        env.client,
        task_queue=_QUEUE,
        workflows=[MoonMindUserWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )


def _agent_worker(env: WorkflowEnvironment) -> Worker:
    return Worker(
        env.client,
        task_queue=WORKFLOW_TASK_QUEUE,
        workflows=[_RunningAgentRun],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )


def _replayer() -> Replayer:
    return Replayer(
        workflows=[MoonMindUserWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
        data_converter=MOONMIND_TEMPORAL_DATA_CONVERTER,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["FAIL_FAST", "CONTINUE"])
async def test_cancel_during_a_running_step_finalizes_the_run_as_canceled(
    run_environment: None,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    monkeypatch.setitem(_PLAN, "failure_mode", failure_mode)
    _enable(monkeypatch, _CURRENT)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=MOONMIND_TEMPORAL_DATA_CONVERTER
    ) as env:
        async with _worker(env), _agent_worker(env):
            status, history, children = await _cancel_during_first_step(
                env, f"step-cancellation-{failure_mode.lower()}"
            )

    # The cancellation stops the plan at the running step: no later step starts.
    assert len(children) == 1, children
    assert f":agent:{_STEPS[0]}" in children[0]
    # One cancellation path: canceled finalization once, a canceled terminal
    # record, no failure diagnostic, and Temporal closes the run Canceled.
    assert _FINALIZATIONS == ["canceled"]
    assert _TERMINAL_RECORDS == [(STATE_CANCELED, CLOSE_STATUS_CANCELED)]
    assert _FAILURE_DIAGNOSTICS == []
    assert status == WorkflowExecutionStatus.CANCELED

    await _replayer().replay_workflow(history)


@pytest.mark.asyncio
async def test_histories_recorded_before_cause_aware_cancellation_replay(
    run_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable(monkeypatch, _PRE_PATCH)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=MOONMIND_TEMPORAL_DATA_CONVERTER
    ) as env:
        async with _worker(env), _agent_worker(env):
            status, history, children = await _cancel_during_first_step(
                env, "step-cancellation-pre-patch"
            )

    # Before the marker the wrapped cancellation was a step failure, diagnosed
    # at the step boundary and again by the run's failure handler.
    assert len(children) == 1, children
    assert _FINALIZATIONS == ["failed"]
    assert _FAILURE_DIAGNOSTICS == ["ChildWorkflowError", "ChildWorkflowError"]
    assert status == WorkflowExecutionStatus.CANCELED

    _enable(monkeypatch, _CURRENT)
    await _replayer().replay_workflow(history)
