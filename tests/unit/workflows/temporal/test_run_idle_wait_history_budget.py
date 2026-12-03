"""Idle waits hold for a simulated week within a stated history budget (#5516).

A fixed 30 s recheck costs about a dozen history events per tick: roughly
240,000 events for a week, so Temporal's default 51,200-event limit terminated
such a run after 30-40 hours without finalization. These tests hold each wait
(dependency gate, Jira blocker wait, recurring implementation admission) for a
simulated week on the time-skipping server and require the whole history to
stay under WEEK_HISTORY_BUDGET, a tenth of that default limit.
"""

from __future__ import annotations

import asyncio
import gc
import json
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError
from temporalio.common import (
    SearchAttributeKey,
    SearchAttributePair,
    TypedSearchAttributes,
)
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from moonmind.schemas.temporal_activity_models import DependencyStatusSnapshotInput
from moonmind.workflows.skills.tool_definitions import (
    JIRA_CHECK_BLOCKERS_TOOL_NAME,
    default_registry_tool_payload,
)
from moonmind.workflows.skills.tool_registry import (
    ToolRegistrySnapshot,
    parse_tool_definition,
)
from moonmind.workflows.temporal.workflows import run as run_module
from moonmind.workflows.temporal.workflows.run import (
    DEFAULT_ACTIVITY_CATALOG,
    DEPENDENCY_RESOLUTION_FAILED,
    IDLE_WAIT_DEADLINE,
    RUN_BOUNDED_IDLE_WAITS_PATCH,
    RUN_SKIP_UNCHANGED_VISIBILITY_UPSERTS_PATCH,
    MoonMindRunWorkflow,
    MoonMindUserWorkflow,
)
from tests.helpers.temporal_visibility import register_deployment_search_attributes

WEEK = timedelta(days=7)
WEEK_HISTORY_BUDGET = 5_000
# After the 30 s..16 min ramp a wait rechecks every 30 minutes: 48 per day.
WEEK_RECHECK_CEILING = 7 * 48 + 8
NEW_IDLE_WAIT_PATCHES = {
    RUN_BOUNDED_IDLE_WAITS_PATCH,
    RUN_SKIP_UNCHANGED_VISIBILITY_UPSERTS_PATCH,
}


@pytest.fixture(autouse=True)
def _collect_closed_workflows():
    """Keep abandoned unsandboxed coroutines from leaking into later histories."""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        gc.collect()
        yield
    finally:
        try:
            gc.collect()
        finally:
            if was_enabled:
                gc.enable()


def _upsert_events(history) -> int:
    return sum(
        1
        for event in history.events
        if event.HasField("upsert_workflow_search_attributes_event_attributes")
        or event.HasField("workflow_properties_modified_event_attributes")
    )


def _child_starts(history) -> int:
    return sum(
        1
        for event in history.events
        if event.HasField("start_child_workflow_execution_initiated_event_attributes")
    )


def _last_memo_value(history, key: str):
    value = None
    for event in history.events:
        if event.HasField("workflow_properties_modified_event_attributes"):
            fields = (
                event.workflow_properties_modified_event_attributes.upserted_memo.fields
            )
            if key in fields:
                value = json.loads(fields[key].data)
    return value


async def _replay(history, *workflows) -> None:
    await Replayer(
        workflows=list(workflows), workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history)


def _legacy_patches(monkeypatch):
    """Record histories as the release before the idle-wait patches did."""
    patched = workflow.patched
    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: (
            False if patch_id in NEW_IDLE_WAIT_PATCHES else patched(patch_id)
        ),
    )


async def _hold_for_a_week(env, handle):
    """Return the history after one simulated day and after a simulated week."""
    await env.sleep(timedelta(days=1))
    day_one = await handle.fetch_history()
    await env.sleep(WEEK - timedelta(days=1))
    week = await handle.fetch_history()
    return day_one, week


# --- Dependency gate: the production UserWorkflow ---------------------------


class _ExecutingPrerequisite:
    def __init__(self) -> None:
        self.calls = 0

    @activity.defn(name="execution.dependency_status_snapshot")
    async def snapshot(self, payload: dict) -> dict:
        self.calls += 1
        request = DependencyStatusSnapshotInput.model_validate(payload)
        return {
            workflow_id: {"state": "executing", "workflowType": "MoonMind.UserWorkflow"}
            for workflow_id in request.workflow_ids
        }


@asynccontextmanager
async def _dependency_gate():
    queue = f"idle-dependency-{uuid4()}"
    prerequisite = _ExecutingPrerequisite()
    route = DEFAULT_ACTIVITY_CATALOG.resolve_activity(
        "execution.dependency_status_snapshot"
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        await register_deployment_search_attributes(env)
        with env.auto_time_skipping_disabled():
            async with (
                Worker(
                    env.client,
                    task_queue=queue,
                    workflows=[MoonMindUserWorkflow],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue=route.task_queue,
                    activities=[prerequisite.snapshot],
                ),
            ):
                handle = await env.client.start_workflow(
                    MoonMindUserWorkflow.run,
                    {
                        "workflow_type": "MoonMind.UserWorkflow",
                        "initial_parameters": {"task": {"dependsOn": ["prerequisite"]}},
                    },
                    id=f"idle-dependency-{uuid4()}",
                    task_queue=queue,
                    search_attributes=TypedSearchAttributes(
                        [
                            SearchAttributePair(
                                SearchAttributeKey.for_keyword("mm_owner_type"), "user"
                            ),
                            SearchAttributePair(
                                SearchAttributeKey.for_keyword("mm_owner_id"),
                                str(uuid4()),
                            ),
                        ]
                    ),
                )
                try:
                    async with asyncio.timeout(10):
                        while prerequisite.calls == 0:
                            await asyncio.sleep(0.01)
                    yield env, handle, prerequisite
                finally:
                    with suppress(RPCError):  # The run may already have closed.
                        await handle.terminate(reason="Idle wait history test complete")


@pytest.mark.asyncio
async def test_dependency_gate_holds_a_week_within_budget_then_expires():
    async with _dependency_gate() as (env, handle, prerequisite):
        day_one, week = await _hold_for_a_week(env, handle)

        assert (await handle.query("get_status"))["state"] == "waiting_on_dependencies"
        assert len(week.events) < WEEK_HISTORY_BUDGET
        # The backstop reconcile keeps running, but unchanged ticks publish
        # nothing: no upsert after the first simulated day.
        assert 48 * 5 < prerequisite.calls <= WEEK_RECHECK_CEILING
        assert _upsert_events(week) == _upsert_events(day_one)
        assert _last_memo_value(week, "dependencies")["waitStartedAt"]
        await _replay(week, MoonMindUserWorkflow)

        # The DependencyResolved signal still releases the gate immediately.
        await handle.signal(
            "DependencyResolved",
            {
                "prerequisiteWorkflowId": "prerequisite",
                "terminalState": "completed",
                "closeStatus": "completed",
                "resolvedAt": "2026-12-10T00:00:00Z",
            },
        )
        async with asyncio.timeout(10):
            while (await handle.query("get_status"))[
                "state"
            ] == "waiting_on_dependencies":
                await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_dependency_gate_wait_ends_at_deadline_with_recorded_reason():
    async with _dependency_gate() as (env, handle, prerequisite):
        await env.sleep(IDLE_WAIT_DEADLINE + timedelta(minutes=1))
        history = await handle.fetch_history()
        reconciles = prerequisite.calls

        # The gate failed with a recorded reason and handed the run to its
        # normal failure finalization.
        failure = _last_memo_value(history, "dependency_failure")
        assert failure["failureCategory"] == "dependency_wait_deadline_exceeded"
        assert failure["failedDependencyId"] == "prerequisite"
        assert "30-day dependency wait limit" in failure["message"]
        assert _last_memo_value(history, "dependencies")["resolution"] == (
            DEPENDENCY_RESOLUTION_FAILED
        )
        assert "artifact.create" in {
            event.activity_task_scheduled_event_attributes.activity_type.name
            for event in history.events
            if event.HasField("activity_task_scheduled_event_attributes")
        }
        assert len(history.events) < 4 * WEEK_HISTORY_BUDGET

        await env.sleep(timedelta(days=1))
        assert prerequisite.calls == reconciles
        with pytest.raises(WorkflowFailureError) as closed:
            await handle.result()
        assert "30-day dependency wait limit" in str(closed.value.cause)


@pytest.mark.asyncio
async def test_dependency_gate_history_before_bounded_waits_replays(monkeypatch):
    with monkeypatch.context() as legacy:
        _legacy_patches(legacy)
        async with _dependency_gate() as (env, handle, prerequisite):
            await env.sleep(timedelta(minutes=3))
            history = await handle.fetch_history()
    # Old histories keep their 30 s reconcile and per-tick upserts.
    assert prerequisite.calls >= 6
    assert _upsert_events(history) >= 2 * (prerequisite.calls - 1)
    await _replay(history, MoonMindUserWorkflow)


# --- Jira blocker wait and recurring admission: production methods ----------


class _Owner(MoonMindRunWorkflow):
    """Production wait code with every activity routed to the test queue."""

    def _execute_kwargs_for_route(self, route, **_kwargs):
        return {
            "task_queue": workflow.info().task_queue,
            "start_to_close_timeout": timedelta(seconds=30),
        }


_CHECK_BLOCKERS = parse_tool_definition(
    default_registry_tool_payload(name=JIRA_CHECK_BLOCKERS_TOOL_NAME)
)
_BLOCKED = {
    "status": "COMPLETED",
    "outputs": {
        "targetIssueKey": "MM-686",
        "decision": "blocked",
        "blockingIssues": [
            {
                "issueKey": "MM-685",
                "status": "In Progress",
                "statusKnown": True,
                "done": False,
            }
        ],
        "summary": "MM-686 is blocked by unresolved Jira issue(s): MM-685 (In Progress).",
    },
}


@workflow.defn(name="IdleWaitJiraFixture")
class _JiraFixture:
    def __init__(self) -> None:
        self.owner = _Owner()

    @workflow.run
    async def run(self, tool_type: str) -> dict:
        snapshot = ToolRegistrySnapshot(
            digest="reg:sha256:" + "a" * 64,
            artifact_ref="art_registry",
            skills=(_CHECK_BLOCKERS,),
        )

        async def load_registry_snapshot() -> ToolRegistrySnapshot:
            return snapshot

        result, skipped = await self.owner._wait_for_jira_blocker_resolution(
            execution_result=_BLOCKED,
            node_id="check-blockers",
            tool_name=JIRA_CHECK_BLOCKERS_TOOL_NAME,
            tool_type=tool_type,
            failure_mode="FAIL_FAST",
            route=DEFAULT_ACTIVITY_CATALOG.resolve_skill(_CHECK_BLOCKERS),
            execute_payload={
                "registry_snapshot_ref": "art_registry",
                "principal": "owner-1",
                "invocation_payload": {
                    "id": "check-blockers",
                    "tool": {"type": "skill", "name": JIRA_CHECK_BLOCKERS_TOOL_NAME},
                    "inputs": {"targetIssueKey": "MM-686"},
                },
                "idempotency_key": "check-blockers:execute",
            },
            selected_skill=JIRA_CHECK_BLOCKERS_TOOL_NAME,
            node={"id": "check-blockers"},
            node_inputs={"targetIssueKey": "MM-686"},
            workflow_parameters={},
            registry_snapshot_loader=load_registry_snapshot,
        )
        return {"result": result, "skipped": skipped}

    @workflow.query
    def status(self) -> dict:
        return {
            "state": self.owner._state,
            "waiting_reason": self.owner._waiting_reason,
            "active": self.owner._jira_blocker_wait_active,
        }


class _StillBlocked:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    @activity.defn(name="mm.tool.execute")
    async def check_blockers(self, payload: dict) -> dict:
        self.payloads.append(payload)
        return _BLOCKED


_ADMISSION_PARAMETERS = {
    "system": {"recurrence": {"definitionId": "definition"}},
    "task": {
        "steps": [
            {
                "tool": {
                    "id": "github.load_issue_preset_brief",
                    "inputs": {"issueSearch": "repo:org/repo"},
                }
            }
        ]
    },
}


@workflow.defn(name="IdleWaitAdmissionFixture")
class _AdmissionFixture:
    def __init__(self) -> None:
        self.owner = _Owner()

    @workflow.run
    async def run(self) -> dict:
        try:
            await self.owner._await_recurring_implementation_admission(
                _ADMISSION_PARAMETERS
            )
        except ValueError as exc:
            return {"error": str(exc), "state": self.owner._state}
        return {"error": None, "state": self.owner._state}

    @workflow.query
    def status(self) -> dict:
        return {
            "state": self.owner._state,
            "waiting_reason": self.owner._waiting_reason,
        }


class _NoSlot:
    def __init__(self) -> None:
        self.calls = 0

    @activity.defn(name="recurring.admit_implementation")
    async def admit(self, _payload: dict) -> dict:
        self.calls += 1
        return {"status": "waiting"}


@asynccontextmanager
async def _fixture_workflow(fixture, activities, *args):
    queue = f"idle-wait-{uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping() as env:
        await register_deployment_search_attributes(env)
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[fixture],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with env.auto_time_skipping_disabled():
                handle = await env.client.start_workflow(
                    fixture.run, *args, id=queue, task_queue=queue
                )
                async with asyncio.timeout(10):
                    while not (await handle.query("status"))["waiting_reason"]:
                        await asyncio.sleep(0.01)
                yield env, handle


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_type", ["skill", "agent_runtime"])
async def test_jira_blocker_wait_holds_a_week_without_agent_children(tool_type):
    jira = _StillBlocked()
    async with _fixture_workflow(_JiraFixture, [jira.check_blockers], tool_type) as (
        env,
        handle,
    ):
        day_one, week = await _hold_for_a_week(env, handle)

        assert (await handle.query("status"))["active"] is True
        assert len(week.events) < WEEK_HISTORY_BUDGET
        assert 48 * 5 < len(jira.payloads) <= WEEK_RECHECK_CEILING
        assert _upsert_events(week) == _upsert_events(day_one)
        # Every recheck is the deterministic tool; no AgentRun is launched
        # while the blocker is unchanged.
        assert _child_starts(week) == 0
        assert {
            payload["invocation_payload"]["tool"]["name"] for payload in jira.payloads
        } == {JIRA_CHECK_BLOCKERS_TOOL_NAME}
        assert jira.payloads[0]["invocation_payload"]["inputs"]["targetIssueKey"] == (
            "MM-686"
        )
        await _replay(week, _JiraFixture)

        # The bound: the wait ends at its deadline with a clear reason.
        await env.sleep(IDLE_WAIT_DEADLINE - WEEK + timedelta(minutes=1))
        result = await handle.result()
    assert result["skipped"] is False
    assert result["result"]["status"] == "FAILED"
    assert result["result"]["outputs"]["error"] == "jira_blocker_wait_deadline_exceeded"
    assert "MM-685" in result["result"]["outputs"]["summary"]


@pytest.mark.asyncio
async def test_recurring_admission_wait_holds_a_week_then_expires():
    admission = _NoSlot()
    async with _fixture_workflow(_AdmissionFixture, [admission.admit]) as (env, handle):
        day_one, week = await _hold_for_a_week(env, handle)

        assert (await handle.query("status"))["state"] == "awaiting_external"
        assert len(week.events) < WEEK_HISTORY_BUDGET
        assert 48 * 5 < admission.calls <= WEEK_RECHECK_CEILING
        assert _upsert_events(week) == _upsert_events(day_one)
        await _replay(week, _AdmissionFixture)

        await env.sleep(IDLE_WAIT_DEADLINE - WEEK + timedelta(minutes=1))
        result = await handle.result()
    assert "30-day admission wait limit" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fixture,activity_owner,args",
    [
        (_JiraFixture, _StillBlocked, ("skill",)),
        (_AdmissionFixture, _NoSlot, ()),
    ],
)
async def test_idle_wait_history_before_bounded_waits_replays(
    monkeypatch, fixture, activity_owner, args
):
    owner = activity_owner()
    activities = [
        owner.check_blockers if isinstance(owner, _StillBlocked) else owner.admit
    ]
    with monkeypatch.context() as legacy:
        _legacy_patches(legacy)
        async with _fixture_workflow(fixture, activities, *args) as (env, handle):
            await env.sleep(timedelta(minutes=3))
            history = await handle.fetch_history()
            await handle.terminate(reason="legacy history recorded")
    calls = len(owner.payloads) if isinstance(owner, _StillBlocked) else owner.calls
    # The legacy cadence is a fixed 30 s.
    assert calls >= 5
    await _replay(history, fixture)


def test_idle_wait_recheck_interval_doubles_to_cap_and_stops_at_deadline(monkeypatch):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    monkeypatch.setattr(run_module.workflow, "now", lambda: now)
    deadline = now + IDLE_WAIT_DEADLINE
    intervals = [
        run_module.idle_wait_recheck_interval(rechecks, deadline)
        for rechecks in range(8)
    ]
    assert intervals == [
        timedelta(seconds=30),
        timedelta(minutes=1),
        timedelta(minutes=2),
        timedelta(minutes=4),
        timedelta(minutes=8),
        timedelta(minutes=16),
        timedelta(minutes=30),
        timedelta(minutes=30),
    ]
    assert run_module.idle_wait_recheck_interval(100, now + timedelta(minutes=5)) == (
        timedelta(minutes=5)
    )
    assert run_module.idle_wait_recheck_interval(3, now) == timedelta(seconds=1)
