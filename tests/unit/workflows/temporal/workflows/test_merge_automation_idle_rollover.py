"""A waiting merge gate bounds its history and snapshots only changes (MoonLadderStudios/MoonMind#5486).

Nothing wakes a gate waiting on an open PR except its poll, and its expiry
defaults to none. After an idle poll the gate continues as new with its
compact wait state before Temporal's history limit can end the run, and a
poll that changes nothing writes no gate snapshot.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.api.history.v1 import History
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
)
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from temporalio.workflow import ChildWorkflowCancellationType

from moonmind.schemas.temporal_models import (
    MergeAutomationStartInput,
    ReadinessBlockerModel,
)
from moonmind.workflows.temporal.activity_catalog import (
    ARTIFACTS_TASK_QUEUE,
    INTEGRATIONS_TASK_QUEUE,
)
from moonmind.workflows.temporal.workflows import merge_automation as module
from moonmind.workflows.temporal.workflows.merge_automation import (
    MoonMindMergeAutomationWorkflow,
)
from moonmind.workflows.temporal.workflows.merge_gate import _effective_expire_at
from tests.helpers.temporal_visibility import register_deployment_search_attributes
from tests.unit.workflows.temporal.workflows.test_merge_automation_review_loop import (
    HEAD_1,
    HEAD_2,
    MERGE_AUTOMATION_WORKFLOW_ID,
    OWNER_RUN_ID,
    _awaiting_review,
    _Harness,
)
from tests.unit.workflows.temporal.workflows.test_merge_automation_review_loop import (
    _payload as _review_loop_payload,
)
from tests.unit.workflows.temporal.workflows.test_merge_automation_review_loop import (
    _posted,
    _ready,
    _request_review_result,
    _review_only_payload,
)

START = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
HEAD = "a" * 40
REPO = "MoonLadderStudios/MoonMind"
PR = 5486
SNAPSHOT = "artifacts/merge_automation/gate_snapshots/0.json"
RUNNING = {
    "kind": "checks_running",
    "summary": "Required checks are still running.",
    "retryable": True,
    "source": "github",
}
NOT_REPORTED = {**RUNNING, "summary": "No checks have reported for this head yet."}
CLOSED = {
    "headSha": HEAD,
    "ready": False,
    "pullRequestOpen": False,
    "pullRequestMerged": False,
    "policyAllowed": True,
    "blockers": [
        {
            "kind": "pull_request_closed",
            "summary": "Pull request is closed.",
            "retryable": False,
            "source": "github",
        }
    ],
}
# A run rolls over after the first idle poll that finds its history at the
# threshold, so it can exceed the threshold by at most one poll's events
# (about 13 without a snapshot) plus the rollover's own marker.
HISTORY_BUDGET = module.MERGE_AUTOMATION_IDLE_ROLLOVER_HISTORY_LENGTH + 50


def _payload(*, fallback: int = 120) -> dict[str, Any]:
    return {
        "workflowType": "MoonMind.MergeAutomation",
        "parentWorkflowId": "wf-parent",
        "parentRunId": "run-parent",
        "publishContextRef": "artifact://publish-context",
        "pullRequest": {
            "repo": REPO,
            "number": PR,
            "url": f"https://github.com/{REPO}/pull/{PR}",
            "headSha": HEAD,
            "headBranch": "feature",
            "baseBranch": "main",
        },
        "mergeAutomationConfig": {
            "gate": {
                "github": {"checks": "required", "automatedReview": "disabled"},
                "jira": {"status": "optional"},
            },
            "resolver": {"mergeMethod": "squash"},
            "timeouts": {"fallbackPollSeconds": fallback},
        },
        "idempotencyKey": f"merge-automation:wf-parent:{REPO}:{PR}:{HEAD}",
    }


def _waiting(blocker: dict[str, Any] = RUNNING, *, head: str = HEAD) -> dict[str, Any]:
    return {
        "headSha": head,
        "ready": False,
        "pullRequestOpen": True,
        "policyAllowed": True,
        "checksReported": True,
        "checksComplete": False,
        "checksPassing": False,
        "automatedReviewComplete": True,
        "jiraStatusAllowed": True,
        "blockers": [blocker],
    }


class _DirectGate:
    """Run the gate without Temporal, counting artifact creates per poll."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = START
        self.readiness: list[dict[str, Any]] = []
        self.created: list[str] = []
        self.creates_per_poll: list[int] = []
        self.failing_creates = 0
        self.changed_snapshots = True

        def patched(patch_id: str) -> bool:
            if patch_id == module.MERGE_AUTOMATION_CHANGED_GATE_SNAPSHOT_PATCH:
                return self.changed_snapshots
            return patch_id != module.MERGE_AUTOMATION_RESOLVER_MERGE_CONFIRMATION_PATCH

        async def execute_activity(activity_type: str, payload: Any, **_kwargs: Any):
            if activity_type == "merge_automation.evaluate_readiness":
                self.creates_per_poll.append(0)
                return self.readiness.pop(0)
            if activity_type == "artifact.create":
                if self.failing_creates:
                    self.failing_creates -= 1
                    raise RuntimeError("artifact store unavailable")
                self.created.append(payload["name"])
                if self.creates_per_poll and payload["name"].startswith(
                    "artifacts/merge_automation/gate_snapshots/"
                ):
                    self.creates_per_poll[-1] += 1
                return ({"artifact_id": f"art-{len(self.created)}"}, {})
            if activity_type == "artifact.write_complete":
                return None
            raise AssertionError(f"{activity_type} is not part of this journey")

        async def wait_condition(condition, *, timeout):
            assert condition() is False
            self.now += timeout
            raise TimeoutError

        monkeypatch.setattr(module.workflow, "patched", patched)
        monkeypatch.setattr(
            module.workflow,
            "info",
            lambda: SimpleNamespace(
                workflow_id="merge-automation:wf-parent",
                task_queue="mm.workflow.user.v2",
            ),
        )
        monkeypatch.setattr(module.workflow, "now", lambda: self.now)
        monkeypatch.setattr(module.workflow, "wait_condition", wait_condition)
        monkeypatch.setattr(module.workflow, "execute_activity", execute_activity)
        monkeypatch.setattr(module, "execute_typed_activity", execute_activity)
        monkeypatch.setattr(module.workflow, "upsert_memo", lambda _memo: None)
        monkeypatch.setattr(
            module.workflow, "upsert_search_attributes", lambda _attrs: None
        )


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> _DirectGate:
    return _DirectGate(monkeypatch)


@pytest.mark.asyncio
async def test_an_unchanged_poll_writes_no_gate_snapshot(gate: _DirectGate) -> None:
    gate.readiness = [
        _waiting(),
        _waiting(),
        _waiting(),
        _waiting(NOT_REPORTED),
        _waiting(NOT_REPORTED),
        CLOSED,
    ]

    result = await MoonMindMergeAutomationWorkflow().run(_payload())

    assert result["status"] == "blocked"
    # The first poll, the changed blocker and the closed PR each write one.
    assert gate.creates_per_poll == [1, 0, 0, 1, 0, 1]
    assert result["artifactRefs"]["gateSnapshots"] == ["art-1", "art-2", "art-3"]


@pytest.mark.asyncio
async def test_a_changed_status_readiness_head_or_attempt_writes_a_snapshot(
    gate: _DirectGate,
) -> None:
    gate_workflow = MoonMindMergeAutomationWorkflow()
    gate_workflow._input = MergeAutomationStartInput.model_validate(_payload())
    gate_workflow._changed_gate_snapshots_enabled = True
    gate_workflow._blockers = [ReadinessBlockerModel.model_validate(RUNNING)]
    gate_workflow._status = module.STATE_WAITING

    async def creates_after(change) -> int:
        before = len(gate.created)
        change()
        await gate_workflow._write_gate_snapshot(evidence_ready=False)
        return len(gate.created) - before

    def set_status() -> None:
        gate_workflow._status = module.STATE_EXECUTING

    def set_head() -> None:
        gate_workflow._input.pull_request.head_sha = "b" * 40

    def launch_resolver() -> None:
        gate_workflow._resolver_child_workflow_ids.append("resolver:1")

    assert await creates_after(lambda: None) == 1
    assert await creates_after(lambda: None) == 0
    assert await creates_after(set_status) == 1
    assert await creates_after(set_head) == 1
    assert await creates_after(launch_resolver) == 1
    await gate_workflow._write_gate_snapshot(evidence_ready=True)
    assert gate.created[-1] == "artifacts/merge_automation/gate_snapshots/1.json"
    assert len(gate.created) == 5


@pytest.mark.asyncio
async def test_a_failed_snapshot_write_is_retried_on_the_next_poll(
    gate: _DirectGate,
) -> None:
    gate.failing_creates = 1
    gate.readiness = [_waiting(), _waiting(), _waiting(), CLOSED]

    result = await MoonMindMergeAutomationWorkflow().run(_payload())

    assert gate.creates_per_poll == [0, 1, 0, 1]
    assert result["artifactRefs"]["gateSnapshots"] == ["art-1", "art-2"]


@pytest.mark.asyncio
async def test_a_history_recorded_before_the_change_writes_every_poll(
    gate: _DirectGate,
) -> None:
    gate.changed_snapshots = False
    gate.readiness = [_waiting(), _waiting(), _waiting(), CLOSED]

    await MoonMindMergeAutomationWorkflow().run(_payload())

    assert gate.creates_per_poll == [1, 1, 1, 1]


class _RolledOver(Exception):
    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__("continued as new")
        self.payload = payload


def _info(history_length: int) -> SimpleNamespace:
    return SimpleNamespace(
        task_queue="mm.workflow.user.v2",
        workflow_id=MERGE_AUTOMATION_WORKFLOW_ID,
        run_id=OWNER_RUN_ID,
        parent=SimpleNamespace(workflow_id="wf-parent", run_id="run-parent"),
        get_current_history_length=lambda: history_length,
        is_continue_as_new_suggested=lambda: False,
    )


@pytest.mark.asyncio
async def test_a_rolled_over_gate_resumes_its_attempts_budgets_and_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _review_loop_payload()
    payload["mergeAutomationConfig"]["timeouts"]["expireAfterSeconds"] = 86400

    def first_children(child_workflow_id: str, attempt: int) -> dict[str, Any]:
        assert attempt == 1
        return _request_review_result(
            child_workflow_id=child_workflow_id, head_sha=HEAD_2
        )

    first = _Harness(
        monkeypatch,
        readiness=[
            _ready(HEAD_1, requiredCheckPolicy={"headSha": HEAD_1, "contexts": []}),
            _awaiting_review(HEAD_2),
        ],
        child_results=first_children,
        request_results=[_posted(HEAD_2)],
    )
    started_at = first._now

    def continue_as_new(arg: dict[str, Any]) -> None:
        raise _RolledOver(arg)

    monkeypatch.setattr(module.workflow, "continue_as_new", continue_as_new)
    monkeypatch.setattr(
        module.workflow,
        "info",
        lambda: _info(module.MERGE_AUTOMATION_IDLE_ROLLOVER_HISTORY_LENGTH),
    )

    rolled_gate = MoonMindMergeAutomationWorkflow()
    with pytest.raises(_RolledOver) as rolled:
        await rolled_gate.run(payload)

    carried = rolled.value.payload
    admitted = MergeAutomationStartInput.model_validate(payload).model_dump(
        by_alias=True, mode="json"
    )
    # Identity, scope and admitted policy carry unchanged; only the head moved.
    for key in (
        "workflowType",
        "parentWorkflowId",
        "parentRunId",
        "publishContextRef",
        "mergeAutomationConfig",
        "resolverTemplate",
        "idempotencyKey",
    ):
        assert carried[key] == admitted[key]
    assert carried["pullRequest"] == {**admitted["pullRequest"], "headSha": HEAD_2}
    assert carried["blockers"] == rolled_gate.summary()["blockers"]
    assert {blocker["kind"] for blocker in carried["blockers"]} == {
        "automated_review_pending"
    }
    assert carried["resolverHistory"] == [
        {"workflowId": first.child_workflow_ids[0], "runId": None, "created": True}
    ]
    assert carried["cycleCount"] == 1
    assert carried["activeReviewRequest"]["requestCommentId"] == 98765
    assert [cycle["requestCommentId"] for cycle in carried["reviewCycles"]] == [98765]
    # The absolute deadline is carried, never recomputed from expireAfterSeconds.
    assert carried["expireAt"] == (started_at + timedelta(days=1)).isoformat()
    restored_input = MergeAutomationStartInput.model_validate(carried)
    assert _effective_expire_at(
        restored_input, started_at=started_at + timedelta(hours=20)
    ) == started_at + timedelta(days=1)
    state = carried["gateState"]
    assert state["idlePollSeconds"] == 60
    assert state["requiredCheckPolicy"] == {"headSha": HEAD_1, "contexts": []}
    assert state["lastProgressSignature"] == "sig-1"
    assert state["lastGateSnapshotSignature"]
    assert state["gateSnapshotRefs"]
    assert state["continuationCounters"]["continuation_requested"] == 1
    assert state["continuationCounters"]["continuation_accepted"] == 1

    second = _Harness(
        monkeypatch,
        readiness=[
            _ready(
                HEAD_2,
                automatedReviewComplete=True,
                automatedReviewCompletionKind="review",
                automatedReviewCompletionId=45678,
                automatedReviewCompletedAt="2026-08-24T22:19:00Z",
            )
        ],
        child_results=[{"status": "success", "mergeAutomationDisposition": "merged"}],
        now=started_at + timedelta(hours=20),
    )
    monkeypatch.setattr(module.workflow, "info", lambda: _info(10))

    result = await MoonMindMergeAutomationWorkflow().run(carried)

    assert result["status"] == "merged"
    # The resolver attempt ordinal, and so the child ID, continues.
    assert first.child_workflow_ids[0].endswith(":1")
    assert len(second.child_workflow_ids) == 1
    assert second.child_workflow_ids[0].endswith(":2")
    assert result["resolverChildWorkflowIds"] == [
        *first.child_workflow_ids,
        *second.child_workflow_ids,
    ]
    assert result["reviewLoop"]["cycles"] == 1
    assert result["reviewLoop"]["cycleRecords"][0]["status"] == "completed"
    assert second.request_payloads == []
    assert result["continuationCounters"]["continuation_requested"] == 1
    assert second.readiness_payloads[0]["requiredCheckPolicy"] == {
        "headSha": HEAD_1,
        "contexts": [],
    }
    assert "gateState" not in second.readiness_payloads[0]
    assert result["artifactRefs"]["gateSnapshots"][
        : len(state["gateSnapshotRefs"])
    ] == (state["gateSnapshotRefs"])


@workflow.defn(name="MergeGateParentFixture")
class _ParentFixture:
    """Own the gate as a child, the way MoonMind.UserWorkflow does."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        info = workflow.info()
        return await workflow.execute_child_workflow(
            "MoonMind.MergeAutomation",
            {
                **payload,
                "parentWorkflowId": info.workflow_id,
                "parentRunId": info.run_id,
            },
            id=f"{info.workflow_id}:merge-automation",
            task_queue=info.task_queue,
        )


@workflow.defn(name="MergeGateCancellingParentFixture")
class _CancellingParentFixture:
    """Own the gate as UserWorkflow does: cancellation waits for the child."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        info = workflow.info()
        return await workflow.execute_child_workflow(
            "MoonMind.MergeAutomation",
            {
                **payload,
                "parentWorkflowId": info.workflow_id,
                "parentRunId": info.run_id,
            },
            id=f"{info.workflow_id}:merge-automation",
            task_queue=info.task_queue,
            cancellation_type=ChildWorkflowCancellationType.WAIT_CANCELLATION_COMPLETED,
        )


@workflow.defn(name="MoonMind.MergeAutomation")
class _PreRolloverGate(MoonMindMergeAutomationWorkflow):
    """The worker before the change: a snapshot every poll and no rollover."""

    @staticmethod
    def _idle_rollover_patched(history_length: int) -> bool:
        return False

    @staticmethod
    def _changed_gate_snapshots_patched() -> bool:
        return False

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await super().run(payload)


class _Activities:
    def __init__(self, readiness: dict[str, Any]) -> None:
        self.readiness = readiness
        self.readiness_calls = 0
        self.created: list[str] = []
        self.review_requests: list[dict[str, Any]] = []

    def integrations(self) -> list[Any]:
        @activity.defn(name="merge_automation.evaluate_readiness")
        async def evaluate_readiness(_payload: dict[str, Any]) -> dict[str, Any]:
            self.readiness_calls += 1
            return self.readiness

        @activity.defn(name="merge_automation.request_automated_review")
        async def request_automated_review(payload: dict[str, Any]) -> dict[str, Any]:
            self.review_requests.append(payload)
            return _posted(payload["expectedHeadSha"])

        return [evaluate_readiness, request_automated_review]

    def artifacts(self) -> list[Any]:
        @activity.defn(name="artifact.create")
        async def artifact_create(payload: dict[str, Any]) -> list[Any]:
            self.created.append(payload["name"])
            return [{"artifact_id": f"art-{len(self.created)}"}, {}]

        @activity.defn(name="artifact.write_complete")
        async def artifact_write_complete(_payload: dict[str, Any]) -> None:
            return None

        return [artifact_create, artifact_write_complete]


async def _run_histories(client: Client, workflow_id: str) -> list[History]:
    """Every run of one workflow ID, oldest first."""

    histories = []
    run_id = None
    while True:
        history = await client.get_workflow_handle(
            workflow_id, run_id=run_id
        ).fetch_history()
        histories.append(history)
        run_id = history.events[
            0
        ].workflow_execution_started_event_attributes.continued_execution_run_id
        if not run_id:
            return list(reversed(histories))


async def _start_input(client: Client, history: History) -> dict[str, Any]:
    started = history.events[0].workflow_execution_started_event_attributes
    return (await client.data_converter.decode(started.input.payloads))[0]


async def _replay(histories: list[History]) -> None:
    replayer = Replayer(
        workflows=[MoonMindMergeAutomationWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
        data_converter=pydantic_data_converter,
    )
    for history in histories:
        await replayer.replay_workflow(history)


async def _until_waiting(handle: WorkflowHandle) -> History:
    """Return the history once the gate has started its next poll timer."""

    async with asyncio.timeout(20):
        while True:
            history = await handle.fetch_history()
            if history.events[-1].HasField("timer_started_event_attributes"):
                return history
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_a_checks_running_gate_waits_a_simulated_week_within_its_history_budget() -> (
    None
):
    fakes = _Activities(_waiting())
    queue = "mm5486-idle-week"
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as env:
        await register_deployment_search_attributes(env)
        async with (
            Worker(
                env.client,
                task_queue=INTEGRATIONS_TASK_QUEUE,
                activities=fakes.integrations(),
            ),
            Worker(
                env.client,
                task_queue=ARTIFACTS_TASK_QUEUE,
                activities=fakes.artifacts(),
            ),
            Worker(
                env.client,
                task_queue=queue,
                workflows=[_ParentFixture, MoonMindMergeAutomationWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
        ):
            parent = await env.client.start_workflow(
                _ParentFixture.run,
                _payload(),
                id="mm5486-parent",
                task_queue=queue,
            )
            await env.sleep(timedelta(days=7))
            gate = env.client.get_workflow_handle("mm5486-parent:merge-automation")
            await _until_waiting(gate)
            description = await gate.describe()
            parent_description = await parent.describe()
            summary = await gate.query(MoonMindMergeAutomationWorkflow.summary)
            histories = await _run_histories(env.client, gate.id)
            latest_input = await _start_input(env.client, histories[-1])
            await parent.terminate("journey complete")

    assert description.status == WorkflowExecutionStatus.RUNNING
    assert parent_description.status == WorkflowExecutionStatus.RUNNING
    # Seven days of polls at the 960 s backoff cap, across several runs.
    assert fakes.readiness_calls >= 600
    assert len(histories) >= 2
    assert all(len(history.events) <= HISTORY_BUDGET for history in histories)
    assert all(
        history.events[-1].HasField(
            "workflow_execution_continued_as_new_event_attributes"
        )
        for history in histories[:-1]
    )
    # Parent lineage survives every rollover, in Temporal and in the input.
    lineage = description.raw_description.workflow_execution_info.parent_execution
    assert (lineage.workflow_id, lineage.run_id) == (parent.id, parent.result_run_id)
    assert latest_input["parentWorkflowId"] == parent.id
    assert latest_input["parentRunId"] == parent.result_run_id
    # PR identity, head and blockers are intact.
    assert latest_input["pullRequest"] == _payload()["pullRequest"]
    assert latest_input["blockers"] == [RUNNING]
    assert latest_input["expireAt"] is None
    assert latest_input["gateState"]["idlePollSeconds"] == 960
    assert summary["status"] == "waiting"
    assert summary["latestHeadSha"] == HEAD
    assert summary["blockers"] == [RUNNING]
    # The unchanged gate wrote one snapshot all week, across every rollover.
    assert fakes.created == [SNAPSHOT]
    assert summary["artifactRefs"]["gateSnapshots"] == ["art-1"]
    await _replay(histories)


@pytest.mark.asyncio
async def test_a_pre_change_history_replays_and_rolls_over_after_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A small threshold lets the recorded history pass it in a few polls.
    monkeypatch.setattr(module, "MERGE_AUTOMATION_IDLE_ROLLOVER_HISTORY_LENGTH", 100)
    fakes = _Activities(_waiting())
    queue = "mm5486-upgrade"
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as env:
        await register_deployment_search_attributes(env)
        async with (
            Worker(
                env.client,
                task_queue=INTEGRATIONS_TASK_QUEUE,
                activities=fakes.integrations(),
            ),
            Worker(
                env.client,
                task_queue=ARTIFACTS_TASK_QUEUE,
                activities=fakes.artifacts(),
            ),
        ):
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[_PreRolloverGate],
                workflow_runner=UnsandboxedWorkflowRunner(),
                max_cached_workflows=0,
            ):
                handle = await env.client.start_workflow(
                    _PreRolloverGate.run,
                    _payload(fallback=60),
                    id="mm5486-upgrade",
                    task_queue=queue,
                )
                await env.sleep(timedelta(minutes=30))
                old_history = await _until_waiting(handle)
            recorded_creates = list(fakes.created)

            # The new worker replays the old polls, including those past the
            # threshold, without adding a rollover or skipping a snapshot.
            await _replay([old_history])

            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[MoonMindMergeAutomationWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
                max_cached_workflows=0,
            ):
                await env.sleep(timedelta(minutes=20))
                async with asyncio.timeout(20):
                    while (
                        len(histories := await _run_histories(env.client, handle.id))
                        < 2
                    ):
                        await asyncio.sleep(0.05)
                await _until_waiting(env.client.get_workflow_handle(handle.id))
                histories = await _run_histories(env.client, handle.id)
                description = await handle.describe()
                carried = await _start_input(env.client, histories[1])
                await handle.terminate("journey complete")

    assert len(old_history.events) > 100
    assert recorded_creates == [SNAPSHOT] * 6
    assert description.status == WorkflowExecutionStatus.RUNNING
    assert len(histories) == 2
    assert (
        histories[0]
        .events[-1]
        .HasField("workflow_execution_continued_as_new_event_attributes")
    )
    # The upgraded run kept its backoff and last snapshot, so the unchanged
    # gate wrote nothing after the rollover.
    assert fakes.created == recorded_creates
    assert carried["gateState"]["idlePollSeconds"] == 480
    assert carried["gateState"]["gateSnapshotRefs"] == [
        f"art-{index}" for index in range(1, 7)
    ]
    assert carried["blockers"] == [RUNNING]
    await _replay(histories)


@pytest.mark.asyncio
async def test_a_review_only_gate_keeps_its_parent_authority_and_request_across_rollover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "MERGE_AUTOMATION_IDLE_ROLLOVER_HISTORY_LENGTH", 100)
    fakes = _Activities(_awaiting_review(HEAD_1))
    payload = _review_only_payload()
    queue = "mm5486-review-only"
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as env:
        await register_deployment_search_attributes(env)
        async with (
            Worker(
                env.client,
                task_queue=INTEGRATIONS_TASK_QUEUE,
                activities=fakes.integrations(),
            ),
            Worker(
                env.client,
                task_queue=ARTIFACTS_TASK_QUEUE,
                activities=fakes.artifacts(),
            ),
            Worker(
                env.client,
                task_queue=queue,
                workflows=[_ParentFixture, MoonMindMergeAutomationWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
        ):
            parent = await env.client.start_workflow(
                _ParentFixture.run,
                payload,
                id="mm5486-review-parent",
                task_queue=queue,
            )
            await env.sleep(timedelta(hours=3))
            gate = env.client.get_workflow_handle(
                "mm5486-review-parent:merge-automation"
            )
            await _until_waiting(gate)
            description = await gate.describe()
            summary = await gate.query(MoonMindMergeAutomationWorkflow.summary)
            histories = await _run_histories(env.client, gate.id)
            latest_input = await _start_input(env.client, histories[-1])
            await parent.terminate("journey complete")

    # Each continued run passed the owning-parent check and kept waiting.
    assert description.status == WorkflowExecutionStatus.RUNNING
    assert len(histories) >= 2
    assert latest_input["parentRunId"] == parent.result_run_id
    # The request was posted once; the restored ledger never reposts it.
    assert len(fakes.review_requests) == 1
    request_key = fakes.review_requests[0]["requestKey"]
    assert latest_input["activeReviewRequest"]["requestKey"] == request_key
    assert [cycle["requestKey"] for cycle in latest_input["reviewCycles"]] == [
        request_key
    ]
    assert summary["reviewLoop"]["activeRequest"]["requestKey"] == request_key
    assert summary["status"] == "waiting"
    await _replay(histories)


@pytest.mark.asyncio
async def test_parent_cancellation_reaches_a_rolled_over_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "MERGE_AUTOMATION_IDLE_ROLLOVER_HISTORY_LENGTH", 100)
    fakes = _Activities(_waiting())
    queue = "mm5486-cancel"
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as env:
        await register_deployment_search_attributes(env)
        async with (
            Worker(
                env.client,
                task_queue=INTEGRATIONS_TASK_QUEUE,
                activities=fakes.integrations(),
            ),
            Worker(
                env.client,
                task_queue=ARTIFACTS_TASK_QUEUE,
                activities=fakes.artifacts(),
            ),
            Worker(
                env.client,
                task_queue=queue,
                workflows=[_CancellingParentFixture, MoonMindMergeAutomationWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
        ):
            parent = await env.client.start_workflow(
                _CancellingParentFixture.run,
                _payload(fallback=60),
                id="mm5486-cancel-parent",
                task_queue=queue,
            )
            await env.sleep(timedelta(hours=3))
            gate = env.client.get_workflow_handle(
                "mm5486-cancel-parent:merge-automation"
            )
            await _until_waiting(gate)
            runs_before_cancel = len(await _run_histories(env.client, gate.id))
            await parent.cancel()
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(parent.result(), timeout=30)
            gate_description = await gate.describe()

    assert runs_before_cancel >= 2
    assert gate_description.status == WorkflowExecutionStatus.CANCELED
