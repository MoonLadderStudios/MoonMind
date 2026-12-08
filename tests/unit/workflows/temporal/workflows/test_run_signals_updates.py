import asyncio
from unittest.mock import AsyncMock, call
from datetime import datetime, timedelta, timezone

import pytest

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker, UnsandboxedWorkflowRunner

from temporalio import workflow
from temporalio.client import (
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowUpdateFailedError,
)
from temporalio.exceptions import ActivityError, CancelledError
from temporalio.workflow import ActivityCancellationType
from moonmind.workflows.temporal.activity_catalog import ARTIFACTS_TASK_QUEUE
from moonmind.workflows.temporal.workflows import run as run_workflow_module
from moonmind.workflows.temporal.workflows.run import (
    DEPENDENCY_RECONCILE_INTERVAL,
    DEPENDENCY_RESOLUTION_MANUAL_OVERRIDE,
    STATE_AWAITING_SLOT,
    STATE_WAITING_ON_DEPENDENCIES,
    USER_WORKFLOW_NAME,
    MoonMindUserWorkflow,
    RunWorkflowInput,
)

class _NestedFailure(Exception):
    def __init__(self, message: str, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.cause = cause


async def _cancel_and_assert_canceled(env, handle) -> None:
    """Cancel the way operators do: Temporal cancellation, not a workflow Update."""

    # Cancellation needs no timers; keep the time-skipping server from
    # jumping to the run timeout before the cancel is delivered.
    with env.auto_time_skipping_disabled():
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as failure:
            await handle.result()
    assert isinstance(failure.value.cause, CancelledError)
    assert (await handle.describe()).status is WorkflowExecutionStatus.CANCELED


@workflow.defn(name="CancellationBoundaryChild")
class _CancellationBoundaryChild:
    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)


async def fake_execute_activity(activity_name, *args, **kwargs):
    if activity_name == "artifact.read":
        import json

        return json.dumps(
            {
                "plan_version": "1.0",
                "metadata": {
                    "title": "Test",
                    "created_at": "2024-01-01T00:00:00Z",
                    "registry_snapshot": {
                        "digest": "reg:sha256:123",
                        "artifact_ref": "art:sha256:456",
                    },
                },
                "policy": {"failure_mode": "FAIL_FAST", "max_concurrency": 1},
                "tools": [
                    {
                        "name": "dummy_tool",
                        "version": "1.0.0",
                        "spec_ref": "art:sha256:789",
                        "inputs": {"schema": {"type": "object", "properties": {}}},
                        "outputs": {"schema": {"type": "object", "properties": {}}},
                        "executor": {"name": "dummy"},
                    }
                ],
                "nodes": [
                    {
                        "id": "node-1",
                        "type": "generic",
                        "title": "dummy",
                        "tool": {"name": "dummy_tool"},
                        "input": {},
                        "dependencies": [],
                    }
                ],
                "edges": [],
            }
        ).encode("utf-8")
    elif activity_name == "plan.summarize":
        return {"summary": "Done"}
    elif activity_name == "artifact.write_stream":
        return {"artifact_id": "art-123"}
    elif activity_name == "artifact.create":
        return {"artifact_id": "art-123"}, {"url": "test"}
    return {}


def test_operator_failure_summary_uses_deep_actionable_cause() -> None:
    failure = _NestedFailure(
        "Child Workflow execution failed",
        _NestedFailure(
            "Activity task failed",
            RuntimeError("sessionEpoch does not match the active managed session"),
        ),
    )

    assert (
        MoonMindUserWorkflow._operator_failure_summary(failure)
        == "sessionEpoch does not match the active managed session"
    )


def test_operator_failure_summary_skips_temporal_activity_wrapper() -> None:
    cause = RuntimeError("sessionEpoch does not match the active managed session")
    try:
        raise cause
    except RuntimeError as exc:
        failure = ActivityError(
            "Activity error",
            scheduled_event_id=1,
            started_event_id=2,
            identity="test-worker",
            activity_type="agent_runtime.session_status",
            activity_id="activity-1",
            retry_state=None,
        )
        failure.__cause__ = exc

    assert (
        MoonMindUserWorkflow._operator_failure_summary(failure)
        == "sessionEpoch does not match the active managed session"
    )


def _make_workflow_for_diagnostic() -> MoonMindUserWorkflow:
    wf = MoonMindUserWorkflow()
    wf._state = "executing"
    return wf


def test_failure_diagnostic_from_exception_captures_deep_root_cause() -> None:
    wf = _make_workflow_for_diagnostic()
    failure = _NestedFailure(
        "Child Workflow execution failed",
        _NestedFailure(
            "Activity task failed",
            RuntimeError(
                "Provider authentication failed with HTTP 401 for profile codex-prod."
            ),
        ),
    )

    diag = wf._failure_diagnostic_from_exception(
        failure,
        stage="executing",
        step_id="apply-patch",
        step_title="Apply patch",
        source="child_workflow",
        child_workflow_id="task-123:agent:apply-patch",
    )

    assert diag["stage"] == "executing"
    assert diag["stepId"] == "apply-patch"
    assert diag["stepTitle"] == "Apply patch"
    assert diag["source"] == "child_workflow"
    assert diag["childWorkflowId"] == "task-123:agent:apply-patch"
    assert (
        diag["message"]
        == "Provider authentication failed with HTTP 401 for profile codex-prod."
    )
    assert diag["rootCauseType"] == "RuntimeError"
    assert diag["category"] == "execution_error"


def test_failure_diagnostic_redacts_github_tokens() -> None:
    wf = _make_workflow_for_diagnostic()
    secret = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    failure = RuntimeError(
        f"Push failed because token {secret} was rejected by the server"
    )

    diag = wf._failure_diagnostic_from_exception(failure, stage="executing")

    assert secret not in diag["message"]
    # Sanity check: redacted message still mentions the failure context.
    assert "Push failed" in diag["message"]


def test_failure_diagnostic_classifies_invalid_input_as_user_error() -> None:
    from temporalio.exceptions import ApplicationError

    wf = _make_workflow_for_diagnostic()
    failure = ApplicationError(
        "Plan tool 'apply-patch' was not found in registry snapshot",
        type="INVALID_INPUT",
        non_retryable=True,
    )

    diag = wf._failure_diagnostic_from_exception(failure, stage="planning")

    assert diag["category"] == "user_error"
    assert "Plan tool" in diag["message"]


def test_failure_diagnostic_classifies_profile_resolution_as_integration() -> None:
    from temporalio.exceptions import ApplicationError

    wf = _make_workflow_for_diagnostic()
    failure = ApplicationError(
        "No enabled provider profiles for runtime codex_cli",
        type="ProfileResolutionError",
        non_retryable=True,
    )

    diag = wf._failure_diagnostic_from_exception(failure, stage="executing")

    assert diag["category"] == "integration_error"


def test_record_failure_diagnostic_keeps_first_root_cause() -> None:
    wf = _make_workflow_for_diagnostic()
    first = RuntimeError(
        "Provider authentication failed with HTTP 401 for profile codex-prod."
    )
    wf._record_failure_diagnostic(
        first,
        stage="executing",
        step_id="apply-patch",
        step_title="Apply patch",
        source="child_workflow",
        child_workflow_id="wf:1",
    )

    second = RuntimeError("generic wrapper from higher-level handler")
    wf._record_failure_diagnostic(second, stage="finalizing", source="workflow")

    assert wf._failure_diagnostic is not None
    assert wf._failure_diagnostic["stepId"] == "apply-patch"
    assert (
        wf._failure_diagnostic["message"]
        == "Provider authentication failed with HTTP 401 for profile codex-prod."
    )


@pytest.fixture
def mock_run_environment(monkeypatch):
    monkeypatch.setattr(
        MoonMindUserWorkflow, "_trusted_owner_metadata", lambda self: ("user", "user-1")
    )
    monkeypatch.setattr(workflow, "execute_activity", fake_execute_activity)

    # Mock upsert_search_attributes since test env rejects unknown ones
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: None)

    # Mock complex stages to avoid payload validation errors during signal testing
    async def fake_planning_stage(*args, **kwargs):
        return "ref-123"

    async def fake_execution_stage(self, *args, **kwargs):
        try:
            await workflow.wait_condition(
                lambda: self._paused or self._cancel_requested,
                timeout=timedelta(seconds=1),
            )
        except asyncio.TimeoutError:
            return
        while self._paused and not self._cancel_requested:
            await workflow.wait_condition(
                lambda: not self._paused or self._cancel_requested
            )

    monkeypatch.setattr(MoonMindUserWorkflow, "_run_planning_stage", fake_planning_stage)
    monkeypatch.setattr(
        MoonMindUserWorkflow, "_run_execution_stage", fake_execution_stage
    )

@pytest.mark.asyncio
async def test_run_workflow_pause_resume(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-signals",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-pause",
                task_queue="test-task-queue-signals",
            )
            await handle.execute_update("Pause")

            # Workflow should be paused and waiting.
            await asyncio.sleep(0.1)
            status = await handle.query("get_status")
            assert status.get("paused") is True

            await handle.execute_update("Resume")
            result = await handle.result()
            assert result["status"] == "success"

_REFUSED_CONTROLS = (
    ("Approve", {}, "Approve is not supported"),
    (
        "SendMessage",
        {"message": "Please use Provider Profiles."},
        "SendMessage is not supported",
    ),
    (
        "UpdateInputs",
        {"parametersPatch": {"workflow": {"instructions": "Edited"}}},
        "UpdateInputs is not supported",
    ),
    (
        "Resume",
        {"message": "Please use Provider Profiles."},
        "does not deliver a message",
    ),
)


def _start_paused_input() -> dict:
    return {
        "workflow_type": "MoonMind.UserWorkflow",
        "initial_parameters": {},
        "plan_artifact_ref": "ref-123",
    }


def _accepted_update_names(history) -> list[str]:
    return [
        event.workflow_execution_update_accepted_event_attributes.accepted_request.input.name
        for event in history.events
        if event.HasField("workflow_execution_update_accepted_event_attributes")
    ]


def _signal_names(history) -> list[str]:
    return [
        event.workflow_execution_signaled_event_attributes.signal_name
        for event in history.events
        if event.HasField("workflow_execution_signaled_event_attributes")
    ]


@pytest.mark.asyncio
async def test_run_workflow_refuses_controls_without_effect(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-refused-controls",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                _start_paused_input(),
                id="test-wf-refused-controls",
                task_queue="test-task-queue-refused-controls",
            )
            await handle.execute_update("Pause")

            for name, payload, reason in _REFUSED_CONTROLS:
                with pytest.raises(WorkflowUpdateFailedError) as refused:
                    await handle.execute_update(name, payload)
                assert reason in str(refused.value.cause), name

            status = await handle.query("get_status")
            assert status.get("paused") is True

            # The controls the workflow does honor still work.
            await handle.execute_update("Resume")
            result = await handle.result()
            assert result["status"] == "success"
            history = await handle.fetch_history()

    # A refused control leaves no accepted update in the workflow's history.
    assert _accepted_update_names(history) == ["Pause", "Resume"]


@workflow.defn(name=USER_WORKFLOW_NAME)
class _AcceptingControlsUserWorkflow(MoonMindUserWorkflow):
    """The user workflow as earlier releases ran it: these controls were accepted."""

    @workflow.run
    async def run(self, input_payload: RunWorkflowInput):
        return await super().run(input_payload)

    @workflow.update(name="Approve")
    async def approve(self, payload=None) -> None:
        return None

    @workflow.update(name="SendMessage")
    async def send_message(self, payload=None) -> None:
        self._update_search_attributes()

    @workflow.update(name="UpdateInputs")
    async def update_inputs(self, payload=None):
        return await MoonMindUserWorkflow.update_inputs(self, payload)

    @workflow.update(name="Resume")
    async def resume(self, payload=None) -> None:
        await MoonMindUserWorkflow.resume(self, payload)

    @workflow.signal(name="ExternalEvent")
    def external_event(self, payload) -> None:
        # Earlier releases only logged here: the correlation id it compared
        # against was never set.
        return None


@pytest.mark.asyncio
async def test_histories_that_accepted_refused_controls_still_replay(
    mock_run_environment,
):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-retained-controls",
            workflows=[_AcceptingControlsUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                USER_WORKFLOW_NAME,
                _start_paused_input(),
                id="test-wf-retained-controls",
                task_queue="test-task-queue-retained-controls",
            )
            await handle.execute_update("Pause")
            for name, payload, _reason in _REFUSED_CONTROLS[:-1]:
                await handle.execute_update(name, payload)
            await handle.signal(
                "ExternalEvent",
                {"correlation_id": "ext-1", "event_type": "completed"},
            )
            await handle.execute_update("Resume", {"message": "Carry on."})
            result = await handle.result()
            assert result["status"] == "success"
            history = await handle.fetch_history()

    assert _accepted_update_names(history) == [
        "Pause",
        "Approve",
        "SendMessage",
        "UpdateInputs",
        "Resume",
    ]
    assert _signal_names(history) == ["ExternalEvent"]
    await Replayer(
        workflows=[MoonMindUserWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


@pytest.mark.asyncio
async def test_run_workflow_temporal_cancel_while_paused(mock_run_environment):
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="test-task-queue-signals",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-cancel",
                task_queue="test-task-queue-signals",
            )
            await handle.execute_update("Pause")

            await _cancel_and_assert_canceled(env, handle)


@pytest.mark.asyncio
async def test_temporal_cancel_propagates_to_active_agent_child(
    mock_run_environment,
    monkeypatch,
):
    task_queue = "test-task-queue-authoritative-cancel"
    child_workflow_id = "test-wf-authoritative-cancel:agent:active-step"

    async def execute_blocking_child(self, *args, **kwargs):
        del args, kwargs
        self._active_agent_child_workflow_id = child_workflow_id
        try:
            await workflow.execute_child_workflow(
                _CancellationBoundaryChild.run,
                id=child_workflow_id,
                task_queue=task_queue,
            )
        finally:
            self._active_agent_child_workflow_id = None

    monkeypatch.setattr(
        MoonMindUserWorkflow,
        "_run_execution_stage",
        execute_blocking_child,
    )

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[MoonMindUserWorkflow, _CancellationBoundaryChild],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            parent_handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                },
                id="test-wf-authoritative-cancel",
                task_queue=task_queue,
            )
            child_handle = env.client.get_workflow_handle(child_workflow_id)

            for _ in range(50):
                try:
                    child_description = await child_handle.describe()
                except Exception:
                    await asyncio.sleep(0.02)
                    continue
                if child_description.status is WorkflowExecutionStatus.RUNNING:
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("active AgentRun child did not start")

            # Cancellation needs no timers. Without this, the time-skipping
            # server can jump to the run timeout before the cancel is
            # delivered under CI load and close the workflow TIMED_OUT.
            with env.auto_time_skipping_disabled():
                await parent_handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await parent_handle.result()

            parent_description = await parent_handle.describe()
            child_description = await child_handle.describe()
            assert parent_description.status is WorkflowExecutionStatus.CANCELED
            assert child_description.status is WorkflowExecutionStatus.CANCELED


@pytest.mark.asyncio
async def test_pause_resume_forwards_lifecycle_updates_to_active_child(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._active_agent_child_workflow_id = "wf:agent:implement"
    workflow_instance._active_agent_id = "codex"

    mock_handle = type("MockHandle", (), {"execute_update": AsyncMock()})()
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda workflow_id: mock_handle,
    )
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)

    await workflow_instance.pause()
    await workflow_instance.resume()

    assert workflow_instance._paused is False
    assert mock_handle.execute_update.await_args_list == [
        call("Pause"),
        call("Resume"),
    ]


@pytest.mark.asyncio
async def test_pause_reverts_and_fails_when_active_child_update_fails(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._active_agent_child_workflow_id = "wf:agent:implement"
    workflow_instance._active_agent_id = "codex"

    mock_handle = type(
        "MockHandle",
        (),
        {"execute_update": AsyncMock(side_effect=RuntimeError("child gone"))},
    )()
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda workflow_id: mock_handle,
    )
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)

    with pytest.raises(RuntimeError, match="Failed to forward Pause"):
        await workflow_instance.pause()

    assert workflow_instance._paused is False
    assert workflow_instance._waiting_reason is None
    assert workflow_instance._pause_resume_transition_in_progress is False


def test_pause_resume_validators_block_concurrent_transition() -> None:
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._pause_resume_transition_in_progress = True

    with pytest.raises(ValueError, match="transition already in progress"):
        workflow_instance.validate_pause()
    with pytest.raises(ValueError, match="transition already in progress"):
        workflow_instance.validate_resume()


@pytest.mark.parametrize(
    ("validator", "payload"),
    [
        ("validate_approve", None),
        ("validate_send_message", {"message": "Please use Provider Profiles."}),
        (
            "validate_update_inputs",
            {"parametersPatch": {"workflow": {"instructions": "Edited"}}},
        ),
        (
            "validate_update_inputs",
            {"parametersPatch": {"request_continue_as_new": True}},
        ),
    ],
    ids=["approve", "send-message", "update-inputs", "replace-plan"],
)
def test_controls_without_workflow_effect_are_refused(validator, payload) -> None:
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._paused = True

    with pytest.raises(ValueError, match="is not supported"):
        getattr(workflow_instance, validator)(payload)


def test_resume_refuses_a_message_and_an_unpaused_workflow() -> None:
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._paused = True
    with pytest.raises(ValueError, match="does not deliver a message"):
        workflow_instance.validate_resume({"message": "Use Provider Profiles."})
    workflow_instance.validate_resume()

    # Awaiting an external result is not a pause; Resume has nothing to undo.
    workflow_instance._paused = False
    workflow_instance._awaiting_external = True
    with pytest.raises(ValueError, match="not paused"):
        workflow_instance.validate_resume()
    workflow_instance.validate_resume({"controlGeneration": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [False, True], ids=["unpaused", "paused"])
async def test_dependency_failure_ends_wait_unless_operator_paused(monkeypatch, paused):
    """An unpaused failure fails fast even while another prerequisite is
    unresolved; a paused run holds the failure until resume."""
    from moonmind.workflows.temporal.workflows.run import DEPENDENCY_GATE_PATCH

    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._owner_id = "owner-1"
    workflow_instance._owner_type = "user"
    workflow_instance._paused = paused
    paused_waits: list[bool] = []

    async def fake_reconcile(dependency_ids):
        workflow_instance._record_dependency_outcome(
            prerequisite_workflow_id=dependency_ids[0],
            terminal_state="failed",
            close_status="failed",
            resolved_at="2026-04-05T00:00:00Z",
            failure_category="dependency_failed",
            message="prerequisite failed",
        )

    async def fake_wait_condition(predicate, timeout=None):
        assert not paused_waits, "dependency wait did not end after resume"
        paused_waits.append(workflow_instance._paused)
        assert predicate() is False
        workflow_instance._paused = False

    monkeypatch.setattr(workflow_instance, "_reconcile_dependencies", fake_reconcile)
    monkeypatch.setattr(workflow, "wait_condition", fake_wait_condition)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: None)
    monkeypatch.setattr(
        workflow, "patched", lambda patch_id: patch_id == DEPENDENCY_GATE_PATCH
    )
    monkeypatch.setattr(workflow, "now", lambda: datetime.now(timezone.utc))
    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-1",
            "run_id": "run-1",
            "search_attributes": {},
        },
    )
    monkeypatch.setattr(workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(
        workflow,
        "logger",
        type(
            "Logger",
            (),
            {"warning": lambda *a, **k: None, "info": lambda *a, **k: None},
        )(),
    )

    with pytest.raises(ValueError, match="prerequisite failed"):
        await workflow_instance._wait_for_dependencies(["dep-1", "dep-2"])

    assert paused_waits == ([True] if paused else [])


def _assert_runtime_signal_consumed_by_child(signal, *, preserve_presence):
    from copy import deepcopy

    from moonmind.runtime_intent import model_selection_fields
    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
    from moonmind.workflows.temporal.workflows.agent_run import MoonMindAgentRun

    attempts = [{"model": "previous-attempt", "effort": "low"}]
    request = AgentExecutionRequest(
        agent_kind="managed",
        agent_id="codex_cli",
        correlation_id="forwarding",
        idempotency_key="forwarding",
        parameters={
            "model": "previous-model",
            "effort": "low",
            "runtime": {"model": "previous-model", "effort": "low"},
            "workflow": {
                "runtime": {
                    "mode": "codex_cli",
                    "model": "previous-model",
                    "effort": "low",
                }
            },
            "attempts": deepcopy(attempts),
        },
    )
    child = MoonMindAgentRun()
    child._workflow_patch_enabled = lambda name: (
        preserve_presence
        if name == "agent-run-model-selection-presence-4636-v1"
        else True
    )
    child.update_runtime_selection(signal)
    assert child.runtime_selection_updated_event.is_set()
    child._apply_runtime_selection_update(
        request, child._pending_runtime_selection_update, refresh_derived_selection=True
    )
    child._synchronize_runtime_selection_authority(request)
    assert request.agent_id == signal["targetRuntime"]
    assert request.execution_profile_ref == (signal["executionProfileRef"] or None)
    assert request.parameters.get("model") == signal.get("model")
    assert request.parameters.get("effort") == signal.get("effort")
    if preserve_presence:
        assert model_selection_fields(
            request.parameters["runtime"]
        ) == model_selection_fields(signal["runtime"])
    assert request.parameters["attempts"] == attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_presence", [True, False], ids=["current", "legacy"])
async def test_update_inputs_forwards_runtime_selection_to_active_managed_child(
    monkeypatch, preserve_presence
):
    expected_runtime = {
        "mode": "claude_code",
        "model": "claude-opus-4-7",
        "profileId": "claude_anthropic",
    }
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._active_agent_child_workflow_id = "wf:child"
    workflow_instance._active_agent_id = "claude_code"

    mock_handle = type("MockHandle", (), {"signal": AsyncMock()})()
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda workflow_id: mock_handle,
    )
    monkeypatch.setattr(
        workflow,
        "patched",
        lambda name: (
            preserve_presence
            if name == "run-model-selection-presence-4636-v1"
            else True
        ),
    )
    monkeypatch.setattr(workflow_instance, "_update_memo", lambda: None)
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)

    result = await workflow_instance.update_inputs(
        {
            "parametersPatch": {
                "model": "claude-opus-4-7",
                "profileId": "claude_anthropic",
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                        "model": "claude-opus-4-7",
                        "profileId": "claude_anthropic",
                    }
                },
            }
        }
    )

    mock_handle.signal.assert_awaited_once_with(
        "update_runtime_selection",
        {
            **({"runtime": expected_runtime} if preserve_presence else {}),
            "model": "claude-opus-4-7",
            "executionProfileRef": "claude_anthropic",
            "targetRuntime": "claude_code",
            "parametersPatch": {
                "model": "claude-opus-4-7",
                "profileId": "claude_anthropic",
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                        "model": "claude-opus-4-7",
                        "profileId": "claude_anthropic",
                    }
                },
            },
        },
    )
    assert result["forwardedRuntimeSelectionUpdate"] is True
    _assert_runtime_signal_consumed_by_child(
        mock_handle.signal.await_args.args[1], preserve_presence=preserve_presence
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_presence", [True, False], ids=["current", "legacy"])
async def test_update_inputs_forwards_runtime_selection_from_canonical_workflow_patch(
    monkeypatch,
    preserve_presence,
):
    expected_runtime = {
        "mode": "claude_code",
        "model": "claude-opus-4-7",
        "profileId": "claude_anthropic",
        "effort": "high",
    }
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._active_agent_child_workflow_id = "wf:child"
    workflow_instance._active_agent_id = "claude_code"

    mock_handle = type("MockHandle", (), {"signal": AsyncMock()})()
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda workflow_id: mock_handle,
    )
    monkeypatch.setattr(
        workflow,
        "patched",
        lambda name: (
            preserve_presence
            if name == "run-model-selection-presence-4636-v1"
            else True
        ),
    )
    monkeypatch.setattr(workflow_instance, "_update_memo", lambda: None)
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)

    result = await workflow_instance.update_inputs(
        {
            "parametersPatch": {
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                        "model": "claude-opus-4-7",
                        "profileId": "claude_anthropic",
                        "effort": "high",
                    }
                }
            }
        }
    )

    mock_handle.signal.assert_awaited_once_with(
        "update_runtime_selection",
        {
            **({"runtime": expected_runtime} if preserve_presence else {}),
            "model": "claude-opus-4-7",
            "executionProfileRef": "claude_anthropic",
            "effort": "high",
            "targetRuntime": "claude_code",
            "parametersPatch": {
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                        "model": "claude-opus-4-7",
                        "profileId": "claude_anthropic",
                        "effort": "high",
                    }
                }
            },
        },
    )
    assert result["forwardedRuntimeSelectionUpdate"] is True
    _assert_runtime_signal_consumed_by_child(
        mock_handle.signal.await_args.args[1], preserve_presence=preserve_presence
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve_presence", [True, False], ids=["current", "legacy"])
async def test_update_inputs_forwards_runtime_profile_clear_to_active_managed_child(
    monkeypatch,
    preserve_presence,
):
    expected_runtime = {"mode": "claude_code", "profileId": ""}
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._active_agent_child_workflow_id = "wf:child"
    workflow_instance._active_agent_id = "claude_code"

    mock_handle = type("MockHandle", (), {"signal": AsyncMock()})()
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda workflow_id: mock_handle,
    )
    monkeypatch.setattr(
        workflow,
        "patched",
        lambda name: (
            preserve_presence
            if name == "run-model-selection-presence-4636-v1"
            else True
        ),
    )
    monkeypatch.setattr(workflow_instance, "_update_memo", lambda: None)
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)

    result = await workflow_instance.update_inputs(
        {
            "parametersPatch": {
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                        "profileId": "",
                    }
                }
            }
        }
    )

    mock_handle.signal.assert_awaited_once_with(
        "update_runtime_selection",
        {
            **({"runtime": expected_runtime} if preserve_presence else {}),
            "targetRuntime": "claude_code",
            "executionProfileRef": "",
            "parametersPatch": {
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                        "profileId": "",
                    }
                }
            },
        },
    )
    assert result["forwardedRuntimeSelectionUpdate"] is True
    _assert_runtime_signal_consumed_by_child(
        mock_handle.signal.await_args.args[1], preserve_presence=preserve_presence
    )


@pytest.mark.asyncio
async def test_update_inputs_refreshes_parent_runtime_visibility(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._active_agent_child_workflow_id = "wf:child"
    workflow_instance._active_agent_id = "claude_code"
    workflow_instance._target_runtime = "claude_code"
    workflow_instance._target_skill = "jira-implement"

    mock_handle = type("MockHandle", (), {"signal": AsyncMock()})()
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda workflow_id: mock_handle,
    )
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)

    search_updates: list[tuple[str | None, str | None]] = []
    memo_updates: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(
        workflow_instance,
        "_update_search_attributes",
        lambda: search_updates.append(
            (workflow_instance._target_runtime, workflow_instance._target_skill)
        ),
    )
    monkeypatch.setattr(
        workflow_instance,
        "_update_memo",
        lambda: memo_updates.append(
            (workflow_instance._target_runtime, workflow_instance._target_skill)
        ),
    )

    result = await workflow_instance.update_inputs(
        {
            "parametersPatch": {
                "workflow": {
                    "runtime": {
                        "mode": "codex_cli",
                    },
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                    },
                }
            }
        }
    )

    assert workflow_instance._target_runtime == "codex_cli"
    assert workflow_instance._target_skill == "pr-resolver"
    assert ("codex_cli", "pr-resolver") in search_updates
    assert ("codex_cli", "pr-resolver") in memo_updates
    mock_handle.signal.assert_awaited_once_with(
        "update_runtime_selection",
        {
            "targetRuntime": "codex_cli",
            "runtime": {"mode": "codex_cli"},
            "parametersPatch": {
                "workflow": {
                    "runtime": {
                        "mode": "codex_cli",
                    },
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                    },
                }
            },
        },
    )
    assert result["forwardedRuntimeSelectionUpdate"] is True


@pytest.mark.asyncio
async def test_update_inputs_skips_parent_visibility_refresh_when_unpatched(
    monkeypatch,
):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._active_agent_child_workflow_id = "wf:child"
    workflow_instance._active_agent_id = "claude_code"
    workflow_instance._target_runtime = "claude_code"
    workflow_instance._target_skill = "jira-implement"

    mock_handle = type("MockHandle", (), {"signal": AsyncMock()})()
    monkeypatch.setattr(
        workflow,
        "get_external_workflow_handle",
        lambda workflow_id: mock_handle,
    )
    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: patch_id
        == run_workflow_module.RUN_RUNTIME_PROFILE_CLEAR_FORWARDING_PATCH,
    )

    search_updates: list[tuple[str | None, str | None]] = []
    monkeypatch.setattr(
        workflow_instance,
        "_update_search_attributes",
        lambda: search_updates.append(
            (workflow_instance._target_runtime, workflow_instance._target_skill)
        ),
    )

    result = await workflow_instance.update_inputs(
        {
            "parametersPatch": {
                "mode": "codex_cli",
                "authoredTaskInput": {
                    "runtime": {
                        "mode": "codex_cli",
                    },
                },
            }
        }
    )

    assert workflow_instance._target_runtime == "claude_code"
    assert workflow_instance._target_skill == "jira-implement"
    assert search_updates == []
    mock_handle.signal.assert_awaited_once_with(
        "update_runtime_selection",
        {
            "targetRuntime": "codex_cli",
            "parametersPatch": {
                "mode": "codex_cli",
                "authoredTaskInput": {
                    "runtime": {
                        "mode": "codex_cli",
                    },
                },
            },
        },
    )
    assert result["forwardedRuntimeSelectionUpdate"] is True


@pytest.mark.asyncio
async def test_record_terminal_state_uses_canonical_activity_boundary(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._finish_summary = {"finishOutcome": {"code": "SUCCESS"}}
    captured = {}

    async def fake_execute_typed_activity(activity_type, payload, **kwargs):
        captured["activity_type"] = activity_type
        captured["payload"] = payload.model_dump(by_alias=True)
        captured["kwargs"] = kwargs
        return {
            "workflowId": "wf-terminal",
            "state": "completed",
            "closeStatus": "completed",
        }

    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-terminal",
            "run_id": "run-terminal",
            "search_attributes": {},
        },
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_execute_typed_activity,
    )
    workflow_instance._finish_summary = {
        "schemaVersion": "v1",
        "finishOutcome": {
            "code": "PUBLISH_DISABLED",
            "stage": "publish",
            "reason": "publishing disabled",
        },
    }

    await workflow_instance._record_terminal_state(
        state="completed",
        close_status="completed",
        summary="Workflow completed successfully",
    )

    assert captured["activity_type"] == "execution.record_terminal_state"
    assert captured["payload"] == {
        "workflowId": "wf-terminal",
        "state": "completed",
        "closeStatus": "completed",
        "summary": "Workflow completed successfully",
        "attentionRequired": False,
        "finishOutcomeCode": "PUBLISH_DISABLED",
        "finishOutcomeStage": "publish",
        "finishOutcomeReason": "publishing disabled",
        "finishSummary": {
            "schemaVersion": "v1",
            "finishOutcome": {
                "code": "PUBLISH_DISABLED",
                "stage": "publish",
                "reason": "publishing disabled",
            },
        },
        "errorCategory": None,
    }
    assert captured["kwargs"]["task_queue"] == ARTIFACTS_TASK_QUEUE
    assert captured["kwargs"]["cancellation_type"] == ActivityCancellationType.ABANDON


@pytest.mark.asyncio
async def test_record_terminal_state_supports_snake_case_finish_outcome(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    captured = {}

    async def fake_execute_typed_activity(activity_type, payload, **kwargs):
        captured["activity_type"] = activity_type
        captured["payload"] = payload.model_dump(by_alias=True)
        captured["kwargs"] = kwargs
        return {
            "workflowId": "wf-terminal-snake",
            "state": "completed",
            "closeStatus": "completed",
        }

    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-terminal-snake",
            "run_id": "run-terminal-snake",
            "search_attributes": {},
        },
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_execute_typed_activity,
    )
    workflow_instance._finish_summary = {
        "schema_version": "v1",
        "finish_outcome": {
            "code": "PUBLISH_DISABLED",
            "stage": "publish",
            "reason": "publishing disabled",
        },
    }

    await workflow_instance._record_terminal_state(
        state="completed",
        close_status="completed",
        summary="Workflow completed successfully",
    )

    assert captured["activity_type"] == "execution.record_terminal_state"
    assert captured["payload"]["finishOutcomeCode"] == "PUBLISH_DISABLED"
    assert captured["payload"]["finishOutcomeStage"] == "publish"
    assert captured["payload"]["finishOutcomeReason"] == "publishing disabled"
    assert captured["payload"]["finishSummary"] == workflow_instance._finish_summary
    assert captured["kwargs"]["task_queue"] == ARTIFACTS_TASK_QUEUE
    assert captured["kwargs"]["cancellation_type"] == ActivityCancellationType.ABANDON


@pytest.mark.asyncio
async def test_record_terminal_state_skips_activity_without_patch(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()

    async def fake_execute_typed_activity(activity_type, payload, **kwargs):
        raise AssertionError("terminal state activity should be patch-gated")

    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_execute_typed_activity,
    )

    await workflow_instance._record_terminal_state(
        state="completed",
        close_status="completed",
        summary="Workflow completed successfully",
    )


@pytest.mark.asyncio
async def test_wait_for_dependencies_records_dependency_metadata(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._owner_id = "owner-1"
    workflow_instance._owner_type = "user"
    memo_updates: list[dict[str, object]] = []

    async def fake_wait_condition(predicate, timeout=None):
        while not predicate():
            await asyncio.sleep(0)

    async def fake_reconcile(dependency_ids):
        for workflow_id in dependency_ids:
            workflow_instance._record_dependency_outcome(
                prerequisite_workflow_id=workflow_id,
                terminal_state="completed",
                close_status="completed",
                resolved_at="2026-04-05T00:00:00Z",
                failure_category=None,
                message=None,
            )

    monkeypatch.setattr(workflow_instance, "_reconcile_dependencies", fake_reconcile)
    monkeypatch.setattr(workflow, "wait_condition", fake_wait_condition)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: memo_updates.append(memo))
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(workflow, "now", lambda: datetime.now(timezone.utc))
    workflow_info = type(
        "WorkflowInfo",
        (),
        {"task_queue": "mm.workflow.user.v2", "namespace": "default", "workflow_id": "wf-1", "run_id": "run-1", "search_attributes": {}},
    )
    monkeypatch.setattr(workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(
        workflow,
        "logger",
        type("Logger", (), {"warning": lambda *a, **k: None, "info": lambda *a, **k: None})(),
    )

    await workflow_instance._wait_for_dependencies(["dep-1", "dep-2"])

    assert workflow_instance._state == STATE_WAITING_ON_DEPENDENCIES
    assert workflow_instance._waiting_reason is None
    assert any(
        memo.get("waiting_reason") == "dependency_wait" for memo in memo_updates
    )
    assert any(
        (memo.get("dependencies") or {}).get("declaredIds") == ["dep-1", "dep-2"]
        for memo in memo_updates
    )

def test_child_state_changed_sets_provider_profile_waiting_reason(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)
    monkeypatch.setattr(workflow_instance, "_update_memo", lambda: None)
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: False)

    workflow_instance.child_state_changed(
        "awaiting_slot",
        "Managed provider capacity exhausted.",
    )

    assert workflow_instance._state == STATE_AWAITING_SLOT
    assert workflow_instance._summary == "Managed provider capacity exhausted."
    assert workflow_instance._waiting_reason == "provider_profile_slot"
    assert workflow_instance._attention_required is False

    workflow_instance._attention_required = True
    workflow_instance.child_state_changed("launching", "Slot acquired.")

    assert workflow_instance._waiting_reason is None
    assert workflow_instance._attention_required is False

    workflow_instance._attention_required = True
    workflow_instance.child_state_changed("running", "Agent started.")

    assert workflow_instance._waiting_reason is None
    assert workflow_instance._attention_required is False


@pytest.mark.asyncio
async def test_generic_omnigent_production_projection_crosses_temporal_boundary(
    mock_run_environment,
    monkeypatch,
):
    from moonmind.omnigent import production as omnigent_production
    from moonmind.workflows.temporal.client import TemporalClientAdapter

    monkeypatch.setattr(omnigent_production, "generic_host_enabled", lambda: True)
    monkeypatch.setattr(omnigent_production, "opencode_support_enabled", lambda: True)
    monkeypatch.setattr(
        omnigent_production,
        "resolved_server_url",
        lambda: "http://omnigent.test",
    )
    monkeypatch.setattr(
        omnigent_production,
        "resolve_deployed_server_build_digest",
        lambda: "sha256:" + "a" * 64,
    )
    monkeypatch.setenv(
        "MOONMIND_OMNIGENT_HOST_SERVER_URL",
        "http://omnigent-host.test",
    )
    monkeypatch.setenv("MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER", "moonmind-test")

    async def hold_execution_for_projection(self, **_kwargs):
        # A real execution emits lifecycle signals only after Run has entered
        # its execution stage. Keep this stub alive until both projections are
        # observed; a one-second timer races assertions on loaded CI workers.
        self._set_state("executing", summary="Fixture execution is active.")
        await workflow.sleep(timedelta(minutes=5))

    monkeypatch.setattr(
        MoonMindUserWorkflow, "_run_execution_stage", hold_execution_for_projection
    )

    async with await WorkflowEnvironment.start_time_skipping() as env:
        injected_adapter = TemporalClientAdapter(env.client)
        monkeypatch.setattr(
            omnigent_production,
            "TemporalClientAdapter",
            lambda: injected_adapter,
        )
        async with Worker(
            env.client,
            task_queue="test-omnigent-state-projection",
            workflows=[MoonMindUserWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            workflow_id = "test-generic-omnigent-state-projection"
            handle = await env.client.start_workflow(
                MoonMindUserWorkflow.run,
                {
                    "workflow_type": "MoonMind.UserWorkflow",
                    "initial_parameters": {},
                    "plan_artifact_ref": "ref-123",
                },
                id=workflow_id,
                task_queue="test-omnigent-state-projection",
            )
            services = omnigent_production.build_generic_omnigent_execution_services(
                session_factory=object(),
                artifact_gateway=object(),
                run_store=object(),
            )

            with env.auto_time_skipping_disabled():
                async with asyncio.timeout(30):
                    while (await handle.query("get_status"))[
                        "summary"
                    ] != "Fixture execution is active.":
                        await asyncio.sleep(0.02)

                await services.generic_realizer._notify_execution_state(
                    workflow_id,
                    "awaiting_slot",
                    "Waiting for Provider Profile capacity.",
                )
                status = await handle.query("get_status")
                assert status["state"] == STATE_AWAITING_SLOT
                assert status["waiting_reason"] == "provider_profile_slot"
                assert status["summary"] == "Waiting for Provider Profile capacity."

                await services.generic_realizer._notify_execution_state(
                    workflow_id,
                    "running",
                    "Agent is running.",
                )
                status = await handle.query("get_status")
                assert status["state"] == "executing"
                assert status["waiting_reason"] is None
                assert status["summary"] == "Agent is running."

            result = await handle.result()
            assert result["status"] == "success"


def test_mm_started_at_stamped_on_launch_and_immutable_across_requeue(monkeypatch):
    """``mm_started_at`` is set exactly once when the child reports it has
    crossed from awaiting_slot into launching/running. A subsequent return to
    ``awaiting_slot`` (cooldown/requeue) and re-launch must not overwrite it.
    """
    workflow_instance = MoonMindUserWorkflow()
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)
    monkeypatch.setattr(workflow_instance, "_update_memo", lambda: None)
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    upserts: list = []
    monkeypatch.setattr(
        workflow,
        "upsert_search_attributes",
        lambda pairs: upserts.append(pairs),
    )

    launch_now = datetime(2026, 5, 1, 12, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(workflow, "now", lambda: launch_now)

    workflow_instance.child_state_changed(
        "awaiting_slot", "Managed provider capacity exhausted."
    )
    assert workflow_instance._started_at is None

    workflow_instance.child_state_changed("launching", "Slot acquired.")
    first_started = workflow_instance._started_at
    assert first_started == launch_now
    assert len(upserts) == 1

    # Cooldown returns the run to awaiting_slot, then it relaunches. The
    # semantic started_at must persist.
    workflow_instance.child_state_changed("awaiting_slot", "Cooldown.")
    workflow_instance.child_state_changed("running", "Agent restarted.")
    assert workflow_instance._started_at == first_started
    assert len(upserts) == 1


def test_mm_started_at_not_stamped_for_awaiting_slot(monkeypatch):
    """Awaiting a provider slot must not stamp mm_started_at — that is
    exactly the case the legacy behavior got wrong."""
    workflow_instance = MoonMindUserWorkflow()
    monkeypatch.setattr(workflow_instance, "_update_search_attributes", lambda: None)
    monkeypatch.setattr(workflow_instance, "_update_memo", lambda: None)
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    upserts: list = []
    monkeypatch.setattr(
        workflow,
        "upsert_search_attributes",
        lambda pairs: upserts.append(pairs),
    )
    monkeypatch.setattr(
        workflow, "now", lambda: datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    )

    workflow_instance.child_state_changed("awaiting_slot", "No slot.")

    assert workflow_instance._started_at is None
    assert upserts == []

@pytest.mark.asyncio
async def test_legacy_wait_for_dependencies_raises_dependency_specific_failure(monkeypatch):
    """Legacy fail-fast path: in-flight workflows whose history predates the
    wait-through-rerun patch must continue raising on a failed prerequisite."""
    from moonmind.workflows.temporal.workflows.run import (
        DEPENDENCY_GATE_PATCH,
        DEPENDENCY_WAIT_THROUGH_RERUN_PATCH,
    )

    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._owner_id = "owner-1"
    workflow_instance._owner_type = "user"

    async def fake_wait_condition(predicate, timeout=None):
        while not predicate():
            await asyncio.sleep(0)

    async def fake_reconcile(dependency_ids):
        workflow_id = dependency_ids[0]
        workflow_instance._record_dependency_outcome(
            prerequisite_workflow_id=workflow_id,
            terminal_state="failed",
            close_status="failed",
            resolved_at="2026-04-05T00:00:00Z",
            failure_category="dependency_failed",
            message="prerequisite failed",
        )

    monkeypatch.setattr(workflow_instance, "_reconcile_dependencies", fake_reconcile)
    monkeypatch.setattr(workflow, "wait_condition", fake_wait_condition)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: None)
    # Enable only the gate patch, not the wait-through-rerun patch, so we
    # exercise the legacy fail-fast code path.
    monkeypatch.setattr(
        workflow,
        "patched",
        lambda patch_id: patch_id == DEPENDENCY_GATE_PATCH,
    )
    monkeypatch.setattr(workflow, "now", lambda: datetime.now(timezone.utc))
    workflow_info = type(
        "WorkflowInfo",
        (),
        {"task_queue": "mm.workflow.user.v2", "namespace": "default", "workflow_id": "wf-1", "run_id": "run-1", "search_attributes": {}},
    )
    monkeypatch.setattr(workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(
        workflow,
        "logger",
        type("Logger", (), {"warning": lambda *a, **k: None, "info": lambda *a, **k: None})(),
    )

    with pytest.raises(ValueError, match="prerequisite failed"):
        await workflow_instance._wait_for_dependencies(["dep-1"])

@pytest.mark.asyncio
async def test_wait_for_dependencies_can_be_bypassed_by_operator_signal(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._owner_id = "owner-1"
    workflow_instance._owner_type = "user"
    memo_updates: list[dict[str, object]] = []

    async def fake_reconcile(dependency_ids):
        return None

    async def fake_wait_condition(predicate, timeout=None):
        workflow_instance._bypass_dependencies(
            {"payload": {"reason": "No longer needed."}}
        )
        assert predicate()

    monkeypatch.setattr(workflow_instance, "_reconcile_dependencies", fake_reconcile)
    monkeypatch.setattr(workflow, "wait_condition", fake_wait_condition)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: memo_updates.append(memo))
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(workflow, "now", lambda: datetime.now(timezone.utc))
    workflow_info = type(
        "WorkflowInfo",
        (),
        {"task_queue": "mm.workflow.user.v2", "namespace": "default", "workflow_id": "wf-1", "run_id": "run-1", "search_attributes": {}},
    )
    monkeypatch.setattr(workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(
        workflow,
        "logger",
        type("Logger", (), {"warning": lambda *a, **k: None, "info": lambda *a, **k: None})(),
    )

    await workflow_instance._wait_for_dependencies(["dep-1", "dep-2"])

    assert workflow_instance._dependency_resolution == "bypassed"
    assert workflow_instance._unresolved_dependency_ids == set()
    assert workflow_instance._failed_dependency_id is None
    assert workflow_instance._dependency_outcomes() == [
        {
            "workflowId": "dep-1",
            "terminalState": "bypassed",
            "closeStatus": None,
            "resolvedAt": workflow_instance._dependency_outcomes_by_id["dep-1"]["resolvedAt"],
            "failureCategory": None,
            "message": "No longer needed.",
            "resolution": "bypassed",
            "failureCount": 0,
            "lastFailedAt": None,
        },
        {
            "workflowId": "dep-2",
            "terminalState": "bypassed",
            "closeStatus": None,
            "resolvedAt": workflow_instance._dependency_outcomes_by_id["dep-2"]["resolvedAt"],
            "failureCategory": None,
            "message": "No longer needed.",
            "resolution": "bypassed",
            "failureCount": 0,
            "lastFailedAt": None,
        },
    ]
    assert all(
        workflow_instance._dependency_outcomes_by_id[dependency_id]["resolvedAt"].endswith("Z")
        for dependency_id in ("dep-1", "dep-2")
    )
    assert any(
        (memo.get("dependencies") or {}).get("resolution") == "bypassed"
        for memo in memo_updates
    )

@pytest.mark.asyncio
async def test_wait_for_dependencies_reconciles_again_after_timeout(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._owner_id = "owner-1"
    workflow_instance._owner_type = "user"
    reconcile_calls: list[list[str]] = []
    wait_timeouts: list[object] = []

    async def fake_reconcile(dependency_ids):
        reconcile_calls.append(list(dependency_ids))
        if len(reconcile_calls) == 2:
            workflow_instance._record_dependency_outcome(
                prerequisite_workflow_id=dependency_ids[0],
                terminal_state="completed",
                close_status="completed",
                resolved_at="2026-04-05T00:00:00Z",
                failure_category=None,
                message=None,
            )

    async def fake_wait_condition(predicate, timeout=None):
        wait_timeouts.append(timeout)
        if len(wait_timeouts) == 1:
            raise asyncio.TimeoutError()
        while not predicate():
            await asyncio.sleep(0)

    monkeypatch.setattr(workflow_instance, "_reconcile_dependencies", fake_reconcile)
    monkeypatch.setattr(workflow, "wait_condition", fake_wait_condition)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: None)
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(workflow, "now", lambda: datetime.now(timezone.utc))
    workflow_info = type(
        "WorkflowInfo",
        (),
        {"task_queue": "mm.workflow.user.v2", "namespace": "default", "workflow_id": "wf-1", "run_id": "run-1", "search_attributes": {}},
    )
    monkeypatch.setattr(workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(
        workflow,
        "logger",
        type("Logger", (), {"warning": lambda *a, **k: None, "info": lambda *a, **k: None})(),
    )

    await workflow_instance._wait_for_dependencies(["dep-1"])

    assert reconcile_calls == [["dep-1"], ["dep-1"]]
    assert wait_timeouts == [DEPENDENCY_RECONCILE_INTERVAL]

@pytest.mark.asyncio
async def test_skip_dependency_wait_unblocks_dependency_gate(monkeypatch):
    workflow_instance = MoonMindUserWorkflow()
    workflow_instance._owner_id = "owner-1"
    workflow_instance._owner_type = "user"
    memo_updates: list[dict[str, object]] = []

    async def fake_reconcile(dependency_ids):
        return None

    async def fake_wait_condition(predicate, timeout=None):
        workflow_instance.skip_dependency_wait()
        assert predicate()

    monkeypatch.setattr(workflow_instance, "_reconcile_dependencies", fake_reconcile)
    monkeypatch.setattr(workflow, "wait_condition", fake_wait_condition)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda attr: None)
    monkeypatch.setattr(workflow, "upsert_memo", lambda memo: memo_updates.append(memo))
    monkeypatch.setattr(workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(workflow, "now", lambda: datetime.now(timezone.utc))
    workflow_info = type(
        "WorkflowInfo",
        (),
        {"task_queue": "mm.workflow.user.v2", "namespace": "default", "workflow_id": "wf-1", "run_id": "run-1", "search_attributes": {}},
    )
    monkeypatch.setattr(workflow, "info", lambda: workflow_info())
    monkeypatch.setattr(
        workflow,
        "logger",
        type("Logger", (), {"warning": lambda *a, **k: None, "info": lambda *a, **k: None})(),
    )

    await workflow_instance._wait_for_dependencies(["dep-1", "dep-2"])

    assert workflow_instance._dependency_resolution == DEPENDENCY_RESOLUTION_MANUAL_OVERRIDE
    assert workflow_instance._dependency_manual_override_unresolved_count == 2
    assert workflow_instance._unresolved_dependency_ids == set()
    assert workflow_instance._failed_dependency_id is None
    assert workflow_instance._waiting_reason is None
    assert any(
        (memo.get("dependencies") or {}).get("resolution")
        == DEPENDENCY_RESOLUTION_MANUAL_OVERRIDE
        for memo in memo_updates
    )
