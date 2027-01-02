from datetime import datetime, timedelta, timezone
from copy import deepcopy
import asyncio
from types import SimpleNamespace

import pytest

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker, UnsandboxedWorkflowRunner

from temporalio import workflow
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
from temporalio.common import (
    SearchAttributeKey,
    SearchAttributePair,
    TypedSearchAttributes,
)
from temporalio.exceptions import CancelledError
from moonmind.workflows.temporal.workflows.run import (
    DEPENDENCY_GATE_PATCH,
    RUN_MEMO_RUNTIME_INHERITANCE_PATCH,
    MoonMindUserWorkflow,
)

async def _cancel_and_assert_canceled(env, handle) -> None:
    """Cancel the way operators do: Temporal cancellation, not a workflow Update."""

    # Cancellation needs no timers; keep the time-skipping server from
    # jumping to the scheduled time before the cancel is delivered.
    with env.auto_time_skipping_disabled():
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as failure:
            await handle.result()
    assert isinstance(failure.value.cause, CancelledError)
    assert (await handle.describe()).status is WorkflowExecutionStatus.CANCELED


async def fake_execute_activity(activity_name, *args, **kwargs):
    if activity_name == "artifact.read":
        import json
        return json.dumps({
            "plan_version": "1.0",
            "metadata": {"title": "Test"},
            "policy": {"failure_mode": "FAIL_FAST", "max_concurrency": 1},
            "tools": [],
            "nodes": [],
            "edges": []
        }).encode("utf-8")
    return {}

@pytest.fixture
def mock_run_environment(monkeypatch):
    monkeypatch.setattr(MoonMindUserWorkflow, "_trusted_owner_metadata", lambda self: ("user", "user-1"))
    monkeypatch.setattr(workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: None)
    
    async def fake_planning_stage(*args, **kwargs): return "ref-123"
    async def fake_execution_stage(*args, **kwargs): pass
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_planning_stage", fake_planning_stage)
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_execution_stage", fake_execution_stage)

def test_initializes_recurring_run_from_temporal_scheduled_start_time(monkeypatch):
    scheduled_start = datetime(2026, 6, 22, 9, 30, tzinfo=timezone.utc)
    workflow_instance = MoonMindUserWorkflow()

    monkeypatch.setattr(
        MoonMindUserWorkflow,
        "_trusted_owner_metadata",
        lambda self: ("user", "user-1"),
    )
    monkeypatch.setattr(workflow, "memo", lambda: {})
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(
        workflow,
        "info",
        lambda: SimpleNamespace(
            typed_search_attributes=TypedSearchAttributes(
                [
                    SearchAttributePair(
                        SearchAttributeKey.for_datetime(
                            "TemporalScheduledStartTime"
                        ),
                        scheduled_start,
                    )
                ]
            ),
            search_attributes={},
        ),
    )

    result = workflow_instance._initialize_from_payload(
        {
            "workflow_type": "MoonMind.UserWorkflow",
            "initial_parameters": {
                "system": {
                    "recurrence": {
                        "definitionId": "364cc408-29c9-4745-beae-bad55aacd9b5"
                    }
                }
            },
        }
    )

    assert result[-1] == scheduled_start.isoformat()
    assert workflow_instance._scheduled_for == scheduled_start.isoformat()

def test_initializes_recurring_run_from_string_temporal_scheduled_start_time(
    monkeypatch,
):
    scheduled_start = "2026-06-22T09:30:00+00:00"
    workflow_instance = MoonMindUserWorkflow()

    monkeypatch.setattr(
        MoonMindUserWorkflow,
        "_trusted_owner_metadata",
        lambda self: ("user", "user-1"),
    )
    monkeypatch.setattr(workflow, "memo", lambda: {})
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(
        workflow,
        "info",
        lambda: SimpleNamespace(
            typed_search_attributes=None,
            search_attributes={"TemporalScheduledStartTime": scheduled_start},
        ),
    )

    result = workflow_instance._initialize_from_payload(
        {
            "workflow_type": "MoonMind.UserWorkflow",
            "initial_parameters": {
                "system": {
                    "recurrence": {
                        "definitionId": "364cc408-29c9-4745-beae-bad55aacd9b5"
                    }
                }
            },
        }
    )

    assert result[-1] == scheduled_start
    assert workflow_instance._scheduled_for == scheduled_start


def test_scheduled_run_memo_preserves_compact_runtime_inheritance(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    captured_memos: list[dict[str, object]] = []

    monkeypatch.setattr(
        MoonMindUserWorkflow,
        "_trusted_owner_metadata",
        lambda self: ("user", "user-1"),
    )
    monkeypatch.setattr(workflow, "memo", lambda: {})
    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: patch_id == RUN_MEMO_RUNTIME_INHERITANCE_PATCH,
    )
    monkeypatch.setattr(workflow, "upsert_memo", captured_memos.append)

    workflow_instance._initialize_from_payload(
        {
            "workflow_type": "MoonMind.UserWorkflow",
            "initial_parameters": {
                "targetRuntime": "codex_cli",
                "model": "gpt-5.3-codex-spark",
                "effort": "xhigh",
                "profileId": "codex_openai_oauth",
                "task": {
                    "runtime": {
                        "mode": "codex_cli",
                        "model": "gpt-5.3-codex-spark",
                        "effort": "xhigh",
                        "profileId": "codex_openai_oauth",
                    }
                },
            },
        }
    )
    workflow_instance._update_memo()

    assert captured_memos[-1]["parameters"] == {
        "targetRuntime": "codex_cli",
        "model": "gpt-5.3-codex-spark",
        "effort": "xhigh",
        "profileId": "codex_openai_oauth",
        "workflow": {
            "runtime": {
                "mode": "codex_cli",
                "model": "gpt-5.3-codex-spark",
                "effort": "xhigh",
                "executionProfileRef": "codex_openai_oauth",
            }
        },
    }


def test_runtime_inheritance_memo_patch_preserves_previous_history_shape(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._runtime_inheritance_parameters = {
        "targetRuntime": "codex_cli"
    }
    captured_memos: list[dict[str, object]] = []

    monkeypatch.setattr(workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(workflow, "upsert_memo", captured_memos.append)

    workflow_instance._update_memo()

    assert "parameters" not in captured_memos[-1]


@pytest.mark.asyncio
async def test_run_workflow_scheduled(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-sched",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            future_time = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                    "scheduled_for": future_time
                },
                id="test-wf-sched",
                task_queue="test-task-queue-sched",
            )
            
            # Since we are in time-skipping mode, the wait will finish.
            result = await handle.result()
            assert result["status"] == "success"

@pytest.mark.asyncio
async def test_run_workflow_scheduled_pause_blocks_due_dispatch(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-sched-pause",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            future_time = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                    "scheduled_for": future_time,
                },
                id="test-wf-sched-pause",
                task_queue="test-task-queue-sched-pause",
            )

            for _ in range(20):
                status = await handle.query("get_status")
                if status.get("state") == "scheduled":
                    break
                await env.sleep(1)
            assert status.get("state") == "scheduled"

            await handle.execute_update("Pause")
            await env.sleep(timedelta(hours=2))

            status = await handle.query("get_status")
            assert status.get("state") == "scheduled"
            assert status.get("paused") is True

            await handle.execute_update("Resume")
            result = await handle.result()
            assert result["status"] == "success"

@pytest.mark.asyncio
async def test_run_workflow_rescheduled(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-sched",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            future_time = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                    "scheduled_for": future_time
                },
                id="test-wf-resched",
                task_queue="test-task-queue-sched",
            )
            
            # Reschedule to a closer time to trigger a wake-up
            new_time = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
            await handle.signal("reschedule", new_time)
            
            result = await handle.result()
            assert result["status"] == "success"

@pytest.mark.asyncio
async def test_run_workflow_rescheduled_past(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-sched",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            future_time = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                    "scheduled_for": future_time
                },
                id="test-wf-resched-past",
                task_queue="test-task-queue-sched",
            )
            
            # Reschedule to the past to trigger immediate execution
            # Wait a tiny bit of virtual time so the workflow can enter the wait_condition
            await env.sleep(1)
            past_time = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
            await handle.signal("reschedule", past_time)
            
            result = await handle.result()
            assert result["status"] == "success"

            # Verify that rescheduling to the past caused near-immediate execution
            description = await handle.describe()
            execution_duration = description.close_time - description.start_time
            assert execution_duration < timedelta(minutes=1)

@pytest.mark.asyncio
async def test_run_workflow_scheduled_cancel(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-sched",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            future_time = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                    "scheduled_for": future_time
                },
                id="test-wf-sched-cancel",
                task_queue="test-task-queue-sched",
            )

            await _cancel_and_assert_canceled(env, handle)

@pytest.mark.asyncio
async def test_run_workflow_invalid_scheduled_for(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-sched",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with pytest.raises(Exception) as excinfo:
                handle = await env.client.start_workflow(
                    MoonMindUserWorkflow.run,
                    {
                        "workflow_type": "MoonMind.UserWorkflow",
                        "initial_parameters": {},
                        "plan_artifact_ref": "ref-123",
                        "scheduled_for": "not-a-valid-date"
                    },
                    id="test-wf-invalid-sched",
                    task_queue="test-task-queue-sched",
                )
                await handle.result()
            
            assert "Invalid scheduled_for format" in str(excinfo.value.cause)

@pytest.mark.asyncio
async def test_run_workflow_waits_on_dependencies_before_planning(
    mock_run_environment,
    monkeypatch,
):
    call_order: list[tuple[str, str | tuple[str, ...]]] = []

    async def fake_planning_stage(*args, **kwargs):
        call_order.append(("planning", "started"))
        return "ref-123"

    async def fake_execution_stage(*args, **kwargs):
        call_order.append(("execution", "started"))

    async def fake_reconcile(self, dependency_ids):
        for workflow_id in dependency_ids:
            call_order.append(("dependency", workflow_id))
            self._record_dependency_outcome(
                prerequisite_workflow_id=workflow_id,
                terminal_state="completed",
                close_status="completed",
                resolved_at="2026-04-05T00:00:00Z",
                failure_category=None,
                message=None,
            )

    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: patch_id == DEPENDENCY_GATE_PATCH,
    )
    monkeypatch.setattr(
        MoonMindUserWorkflow, "_reconcile_dependencies", fake_reconcile
    )
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_planning_stage", fake_planning_stage)
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_execution_stage", fake_execution_stage)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-dep-order",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {"task": {"dependsOn": ["dep-1", "dep-2"]}},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-dep-order",
                task_queue="test-task-queue-dep-order",
            )

            result = await handle.result()

    assert result["status"] == "success"
    dependency_indexes = [
        idx for idx, call in enumerate(call_order) if call[0] == "dependency"
    ]
    planning_index = next(
        idx for idx, call in enumerate(call_order) if call[0] == "planning"
    )
    assert dependency_indexes
    assert max(dependency_indexes) < planning_index

@pytest.mark.asyncio
async def test_run_workflow_dependency_pause_gate_blocks_planning_until_resume(
    mock_run_environment,
    monkeypatch,
):
    """Verify that Pause/Resume work while the workflow is waiting on dependencies.

    The fake reconcile leaves dependencies unresolved on the first call so the
    workflow enters the dependency-wait loop.  On the second call (triggered
    after Resume by the reconciliation timeout) the dependencies are resolved.
    We use env.sleep() to advance virtual time past DEPENDENCY_RECONCILE_INTERVAL
    and drive the workflow forward — no cross-event-loop asyncio.Event is used.
    """
    reconcile_call_count = 0

    async def fake_planning_stage(*args, **kwargs):
        return "ref-123"

    async def fake_reconcile(self, dependency_ids):
        nonlocal reconcile_call_count
        reconcile_call_count += 1
        if reconcile_call_count >= 2:
            for workflow_id in dependency_ids:
                self._record_dependency_outcome(
                    prerequisite_workflow_id=workflow_id,
                    terminal_state="completed",
                    close_status="completed",
                    resolved_at="2026-04-05T00:00:00Z",
                    failure_category=None,
                    message=None,
                )

    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: patch_id == DEPENDENCY_GATE_PATCH,
    )
    monkeypatch.setattr(
        MoonMindUserWorkflow, "_reconcile_dependencies", fake_reconcile
    )
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_planning_stage", fake_planning_stage)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-dep-pause",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {"task": {"dependsOn": ["dep-1"]}},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-dep-pause",
                task_queue="test-task-queue-dep-pause",
            )

            # Wait until the workflow enters the dependency-wait state.
            for _ in range(50):
                status = await handle.query("get_status")
                if status.get("state") == "waiting_on_dependencies":
                    break
                await asyncio.sleep(0.01)

            status = await handle.query("get_status")
            assert status.get("state") == "waiting_on_dependencies"

            # Pause while still waiting on dependencies.
            await handle.execute_update("Pause")

            status = await handle.query("get_status")
            assert status.get("paused") is True

            # Resume — the workflow will exit the wait loop on the next
            # reconciliation timeout when fake_reconcile resolves the deps.
            await handle.execute_update("Resume")

            # Advance virtual time past the reconciliation interval so the
            # wait_condition timeout fires and fake_reconcile is called again.
            await env.sleep(35)

            result = await handle.result()

    assert result["status"] == "success"
    assert reconcile_call_count >= 2

@pytest.mark.asyncio
async def test_run_workflow_dependency_cancel_interrupts_wait(
    mock_run_environment,
    monkeypatch,
):
    """Verify that cancellation works while the workflow waits on dependencies.

    fake_reconcile leaves dependencies unresolved so the workflow enters the
    wait loop.  A short env.sleep() advances virtual time just enough for the
    workflow to reach wait_condition, then we cancel it.
    """

    async def fake_reconcile(self, dependency_ids):
        # Leave dependencies unresolved — the workflow enters the wait loop.
        pass

    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: patch_id == DEPENDENCY_GATE_PATCH,
    )
    monkeypatch.setattr(
        MoonMindUserWorkflow, "_reconcile_dependencies", fake_reconcile
    )

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-dep-cancel",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {"task": {"dependsOn": ["dep-1"]}},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-dep-cancel",
                task_queue="test-task-queue-dep-cancel",
            )

            # Advance virtual time just enough for the workflow to reach the
            # wait_condition inside _wait_for_dependencies.
            await env.sleep(1)

            # Cancellation should interrupt the dependency wait immediately.
            await _cancel_and_assert_canceled(env, handle)

@pytest.mark.asyncio
async def test_run_workflow_dependency_gate_unpatched_skips_wait(
    mock_run_environment,
    monkeypatch,
):
    """When the dependency gate patch is not applied, the workflow should
    complete successfully even with declared dependencies — proving the
    dependency-wait step was skipped entirely."""

    monkeypatch.setattr(workflow, "patched", lambda _patch_id: False)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-dep-unpatched",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {"task": {"dependsOn": ["dep-1"]}},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-dep-unpatched",
                task_queue="test-task-queue-dep-unpatched",
            )

            result = await handle.result()

    # Workflow completed without waiting on dependencies, proving the
    # dependency gate was correctly skipped when the patch was absent.
    assert result["status"] == "success"

@pytest.mark.asyncio
async def test_run_workflow_handles_failed_dependency_with_degraded_outcome(
    mock_run_environment,
    monkeypatch,
):
    call_order: list[tuple[str, str | tuple[str, ...]]] = []

    async def fake_planning_stage(*args, **kwargs):
        call_order.append(("planning", "started"))
        return "ref-should-not-be-used"

    async def fake_execution_stage(*args, **kwargs):
        call_order.append(("execution", "started"))

    async def fake_reconcile(self, dependency_ids):
        workflow_id = dependency_ids[0]
        call_order.append(("dependency", workflow_id))
        self._record_dependency_outcome(
            prerequisite_workflow_id=workflow_id,
            terminal_state="failed",
            close_status="failed",
            resolved_at="2026-04-05T00:00:00Z",
            failure_category="dependency_failed",
            message="dependency failed",
        )

    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: patch_id == DEPENDENCY_GATE_PATCH,
    )
    monkeypatch.setattr(
        MoonMindUserWorkflow, "_reconcile_dependencies", fake_reconcile
    )
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_planning_stage", fake_planning_stage)
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_execution_stage", fake_execution_stage)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-dep-failure",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {"task": {"dependsOn": ["dep-1"]}},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-dep-failure",
                task_queue="test-task-queue-dep-failure",
            )

            from temporalio.client import WorkflowFailureError
            try:
                await handle.result()
                assert False, "Workflow should have failed"
            except WorkflowFailureError as exc:
                assert "dependency failed" in str(exc.cause)

    dependency_calls = [c for c in call_order if c[0] == "dependency"]
    planning_calls = [c for c in call_order if c[0] == "planning"]
    assert dependency_calls
    assert not planning_calls


_STORED_PLAN = {
    "planRef": "omnigent-execution-plan:sha256:" + "1" * 64,
    "planDigest": "sha256:" + "1" * 64,
    "planArtifactRef": "art_schedule_plan",
    "taskInputSnapshotRef": "art_original_task",
    "taskInputSnapshotDigest": "sha256:" + "a" * 64,
}
_OCCURRENCE_PLAN = {
    **_STORED_PLAN,
    "planRef": "omnigent-execution-plan:sha256:" + "2" * 64,
    "planDigest": "sha256:" + "2" * 64,
    "planArtifactRef": "art_occurrence_plan",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["scheduled", "recorded", "manual", "deferred"])
async def test_scheduled_occurrence_binds_its_admitted_plan_before_planning(
    mock_run_environment, monkeypatch, start
):
    """A schedule occurrence carries its own admitted plan to every consumer.

    ``recorded`` keeps the schedule's plan when admission cannot compile it;
    ``manual`` (a non-schedule start of the same inputs, such as a rerun)
    never re-admits.
    """

    from moonmind.workflows.temporal.workflows import run as run_module

    admissions = []
    stages = []

    async def execute_activity(activity_name, *args, **kwargs):
        if activity_name == "omnigent.admit_scheduled_occurrence_plan":
            # Temporal serializes the Activity input when it is scheduled.
            admissions.append(deepcopy(args[0]))
            if start == "recorded":
                return {"disposition": "recorded", "reason": "policy inactive"}
            if start == "deferred":
                return {"disposition": "deferred", "reason": "auth_expired"}
            return {
                "disposition": "admitted",
                "omnigentExecutionPlan": _OCCURRENCE_PLAN,
                "resolvedSkillsetRef": "art_occurrence_skills",
            }
        return await fake_execute_activity(activity_name, *args, **kwargs)

    async def planning_stage(self, *, parameters, input_ref, plan_ref):
        stages.append(("planning", deepcopy(parameters)))
        return "ref-123"

    async def execution_stage(self, *, parameters, plan_ref):
        stages.append(("execution", deepcopy(parameters)))
        stages.append(
            ("carried", deepcopy(self._original_input_payload["initial_parameters"]))
        )

    monkeypatch.setattr(workflow, "execute_activity", execute_activity)
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_planning_stage", planning_stage)
    monkeypatch.setattr(MoonMindUserWorkflow, "_run_execution_stage", execution_stage)
    monkeypatch.setattr(
        run_module,
        "temporal_scheduled_start_time",
        lambda _info: (
            None if start == "manual" else datetime(2026, 1, 1, tzinfo=timezone.utc)
        ),
    )
    initial_parameters = {
        "targetRuntime": "omnigent",
        "omnigentExecutionPlan": _STORED_PLAN,
        "resolvedSkillsetRef": "art_schedule_skills",
        "system": {"recurrence": {"definitionId": "schedule-1"}},
    }

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-occurrence",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await env.client.execute_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": initial_parameters,
                    "plan_artifact_ref": "ref-123",
                },
                id=f"test-wf-occurrence-{start}",
                task_queue="test-task-queue-occurrence",
            )

    if start == "deferred":
        assert result["status"] == "deferred"
        assert stages == []
        assert len(admissions) == 1
        return
    assert result["status"] == "success"
    expected_plan, expected_skills = (
        (_OCCURRENCE_PLAN, "art_occurrence_skills")
        if start == "scheduled"
        else (_STORED_PLAN, "art_schedule_skills")
    )
    assert [name for name, _ in stages] == ["planning", "execution", "carried"]
    for _name, parameters in stages:
        assert parameters["omnigentExecutionPlan"] == expected_plan
        assert parameters["resolvedSkillsetRef"] == expected_skills
        assert parameters["system"] == initial_parameters["system"]
    if start == "manual":
        assert admissions == []
    else:
        assert len(admissions) == 1
        assert admissions[0]["workflowId"] == f"test-wf-occurrence-{start}"
        assert admissions[0]["initialParameters"]["omnigentExecutionPlan"] == (
            _STORED_PLAN
        )
