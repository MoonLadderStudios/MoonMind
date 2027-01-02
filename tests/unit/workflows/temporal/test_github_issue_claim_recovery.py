"""Failed recurring selection -> automatic owner -> confirmed release -> selection."""

# ruff: noqa: F811 -- imported pytest fixture

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from temporalio.client import WorkflowExecutionStatus
from temporalio.testing import ActivityEnvironment

from moonmind.workflows.temporal import github_issue_claim_recovery as recovery
from moonmind.workflows.temporal import story_output_tools as tools
from moonmind.workflows.temporal.activities import (
    github_issue_finalization_activities as finalization,
)
from moonmind.workflows.temporal.activities import (
    github_issue_reconciliation_activities as reconciliation,
)
from moonmind.workflows.temporal.activity_runtime import TemporalIntegrationActivities
from moonmind.workflows.temporal.github_issue_attempts import (
    compute_effective_retry,
    parse_attempt_comment,
    render_attempt_comment,
)
from moonmind.workflows.temporal.issue_claim_store import IssueClaimStore
from tests.unit.workflows.temporal.test_issue_claim_journey import journey  # noqa: F401

# GitHub operations without an explicit token use the default connection.
pytestmark = pytest.mark.usefixtures("deployment_without_recorded_connections")

# The import registers the shared fixture; the alias keeps import linters that
# do not model pytest fixture injection from flagging the registration.
_JOURNEY_FIXTURE = journey  # noqa: F841 -- referenced below to keep fixture registration explicit
assert _JOURNEY_FIXTURE is journey


async def history_events(events):
    for event in events:
        yield event


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_unavailable", [False, True])
@pytest.mark.parametrize(
    "blocker", [None, "operator_hold", "live_successor", "unreadable_pr"]
)
async def test_portable_reconciler_finishes_interrupted_no_work_release(
    journey, monkeypatch, tmp_path, runtime_unavailable, blocker
):
    """The local producer and independent GitHub consumer agree on no work.

    A successful comment write followed by an unapplied label removal must
    converge without turning a deployment launch failure into an operator hold.
    """
    state, service, sessions = journey
    owner = "default/interrupted-no-work-release"
    brief = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    assert brief.status == "COMPLETED"
    store = IssueClaimStore(sessions)
    kwargs = dict(
        repository="example/repo",
        issue_number=3970,
        execution_event="failed",
        writer_evidence={
            "writersStopped": True,
            "stopMethod": "runtime_quiescence",
            "stopEvidence": "Closed Temporal owner; no agent runtime started",
        },
        mutation_evidence={
            "pushOutcome": "verified_absent",
            "prOutcome": "verified_absent",
            "mergeOutcome": "verified_absent",
        },
        preservation_evidence={
            "saveMethod": "explicit_no_work",
            "trustworthyNoWork": True,
        },
        disposition_evidence={
            "trustworthyNoWork": True,
            "freshRetryAllowed": True,
            "runtimeUnavailable": runtime_unavailable,
        },
        service=service,
        claim_store=store,
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            service, "remove_issue_label", AsyncMock(return_value={"ok": True})
        )
        first = await finalization.finalize_failed_attempt(
            **kwargs, claim_receipt=await store.get(owner)
        )
    assert first["reasonCode"] == "mutation_incomplete"
    assert first["ownershipEnded"] and not first["released"]
    proposed = parse_attempt_comment(state["comments"][0]["body"]).handoff
    assert proposed.outcome == (
        "runtime_unavailable" if runtime_unavailable else "no_work"
    )

    if blocker == "operator_hold":
        state["comments"][0]["body"] = render_attempt_comment(
            replace(
                proposed,
                operator_hold=True,
                operator_hold_reason="Operator paused recovery",
            )
        )
    elif blocker == "live_successor":
        state["comments"].append(
            {
                **state["comments"][0],
                "id": 2,
                "body": render_attempt_comment(
                    replace(
                        proposed,
                        attempt_id="att-live-successor",
                        workflow_id="default/successor",
                        activity="active",
                        writers_stopped=False,
                        outcome="in_progress",
                        pending_disposition="",
                        predecessor_attempt_id=proposed.attempt_id,
                        predecessor_comment_id=str(state["comments"][0]["id"]),
                    )
                ),
            }
        )
    elif blocker == "unreadable_pr":
        state["comments"][0]["body"] = render_attempt_comment(
            replace(
                proposed,
                pr_url="https://github.com/example/repo/pull/99",
                pr_head="a" * 40,
            )
        )
    attempt_body = state["comments"][0]["body"]

    repaired = await reconciliation.reconcile_github_issue_handoffs(
        repository="example/repo",
        issue_numbers=[3970],
        state_dir=str(tmp_path / "portable"),
        service=service,
    )
    assert state["comments"][0]["body"] == attempt_body
    if blocker:
        assert (
            repaired["results"][0]["action"] != "complete_interrupted_transition"
        ), repaired
        assert "status: in-progress" in state["labels"]
        assert not (await store.get(owner)).released
        return
    assert (
        repaired["results"][0]["action"] == "complete_interrupted_transition"
    ), repaired
    assert state["labels"] == []
    assert len(state["comments"]) == 1
    # The portable consumer only repairs labels; the controlling owner still
    # confirms and publishes its own terminal comment from the immutable plan.
    assert not (await store.get(owner)).released
    finished = await finalization.finalize_failed_attempt(
        **kwargs, claim_receipt=await store.get(owner)
    )
    assert finished["released"] and (await store.get(owner)).released
    released = parse_attempt_comment(state["comments"][0]["body"]).handoff
    assert released.activity == "released"
    assert released.cooldown_until == proposed.cooldown_until
    assert released.retry_remaining == proposed.retry_remaining


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["none", "missing_label", "reject_release", "lose_release_ack"]
)
async def test_scheduled_recovery_releases_failed_claim_and_next_search_selects_it(
    journey, monkeypatch, tmp_path, fault
):
    state, service, sessions = journey
    owner = "default/failed-recurring-run"
    brief = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    assert brief.status == "COMPLETED"
    store = IssueClaimStore(sessions)
    if fault == "missing_label":
        state["labels"] = []
    elif fault != "none":
        state[fault] = True
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.FAILED,
                close_time=datetime.now(UTC) - timedelta(minutes=6),
                workflow_type="MoonMind.UserWorkflow",
                run_id="failed-run-id",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    monkeypatch.setattr(recovery, "IssueClaimStore", lambda: store)
    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.get_temporal_client",
        AsyncMock(return_value=client),
    )
    recovery_owners = []

    def github_service(*, claim_owner=None):
        if claim_owner is not None:
            recovery_owners.append(claim_owner)
        return service

    monkeypatch.setattr(
        "moonmind.workflows.adapters.github_service.GitHubService", github_service
    )
    boundary = TemporalIntegrationActivities().github_issue_reconcile_handoffs
    first = await ActivityEnvironment().run(boundary, {"stateDir": str(tmp_path)})
    if fault == "reject_release":
        assert not (await store.get(owner)).released
        state[fault] = False
    await ActivityEnvironment().run(boundary, {"stateDir": str(tmp_path)})
    receipt = await store.get(owner)
    assert receipt.released, first
    assert set(recovery_owners) == {owner}
    handoff = parse_attempt_comment(state["comments"][0]["body"]).handoff
    assert handoff.activity == "released" and handoff.writers_stopped
    assert handoff.next_action == "fresh_retry" and handoff.outcome == "no_work"
    assert state["labels"] == [] and state["posts"] == 1
    next_run = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": "default/next-recurring-run"},
        github_service_factory=lambda: service,
    )
    assert next_run.status == "COMPLETED", next_run.outputs
    assert next_run.completion_disposition != "idle", next_run.outputs
    assert (await store.get("default/next-recurring-run")).issue_number == 3970


@pytest.mark.asyncio
async def test_reconciler_carries_blocked_assessment_intent_after_safe_cleanup(
    journey, monkeypatch
):
    state, service, sessions = journey
    owner = "default/blocked-assessment-run"
    brief = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    assert brief.status == "COMPLETED"
    intent = await tools.finalize_github_issue_failed_attempt(
        {
            "repository": "example/repo",
            "issueNumber": 3970,
            "attemptId": brief.outputs["attemptId"],
            "executionEvent": "blocked",
            "terminalIntent": True,
            "assessmentArtifactRef": "art_assessment_3970",
            "remainingRequirements": ["Run packaged GPU proof"],
            "reason": "Managed render image pull denied before proof ran.",
        },
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    assert intent.outputs["released"] is False
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.FAILED,
                close_time=datetime.now(UTC) - timedelta(minutes=6),
                workflow_type="MoonMind.UserWorkflow",
                run_id="blocked-run-id",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    store = IssueClaimStore(sessions)
    result = await recovery.reconcile_local_claims(
        state={},
        store=store,
        service=service,
        client_factory=AsyncMock(return_value=client),
    )
    assert result["released"] == 1, result
    receipt = await store.get(owner)
    handoff = parse_attempt_comment(receipt.comment_body).handoff
    assert handoff.remaining_requirements == ("Run packaged GPU proof",)
    assert handoff.retry_remaining > 0
    assert handoff.next_action == "obtain_attention"
    assert "status: needs-attention" in state["labels"]
    assert "Managed render image pull denied before proof ran." in receipt.comment_body
    assert "art_assessment_3970" in receipt.comment_body
    next_run = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": "default/blocked-next"},
        github_service_factory=lambda: service,
    )
    assert next_run.completion_disposition == "idle"
    assert await store.get("default/blocked-next") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,minutes,reason",
    [
        (WorkflowExecutionStatus.RUNNING, 10000, "owner_or_child_running"),
        (WorkflowExecutionStatus.CONTINUED_AS_NEW, 10000, "owner_or_child_running"),
        (WorkflowExecutionStatus.FAILED, 4, "cleanup_grace"),
        (WorkflowExecutionStatus.CANCELED, 10000, "cancellation_hold"),
        (WorkflowExecutionStatus.COMPLETED, 4, "cleanup_grace"),
    ],
)
async def test_age_never_substitutes_for_terminal_authority(status, minutes, reason):
    now = datetime.now(UTC)
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=status,
                close_time=now - timedelta(minutes=minutes),
            )
        )
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    with pytest.raises(ValueError, match=reason):
        await recovery._closed_execution_tree(
            client, SimpleNamespace(owner="default/old-run"), now
        )


@pytest.mark.asyncio
async def test_a_completed_owner_with_a_recorded_outcome_is_skipped_before_history():
    now = datetime.now(UTC)
    # No fetch_history_events: reading history here would fail the test.
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.COMPLETED,
                close_time=now - timedelta(minutes=10000),
            )
        )
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    with pytest.raises(ValueError, match="successful_owner_recorded_outcome"):
        await recovery._closed_execution_tree(
            client, SimpleNamespace(owner="default/done"), now, outcome_recorded=True
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["unacknowledged_child", "unsettled_mutation", "history_limit"]
)
async def test_incomplete_controlling_history_cannot_authorize_release(
    fault, monkeypatch
):
    from temporalio.api.common.v1 import ActivityType
    from temporalio.api.history.v1 import (
        ActivityTaskScheduledEventAttributes,
        HistoryEvent,
        StartChildWorkflowExecutionInitiatedEventAttributes,
    )

    events = [HistoryEvent(event_id=1)]
    if fault == "unacknowledged_child":
        events[0].start_child_workflow_execution_initiated_event_attributes.CopyFrom(
            StartChildWorkflowExecutionInitiatedEventAttributes(
                namespace="default", workflow_id="child"
            )
        )
        reason = "child_start_unsettled"
    elif fault == "unsettled_mutation":
        events[0].activity_task_scheduled_event_attributes.CopyFrom(
            ActivityTaskScheduledEventAttributes(
                activity_type=ActivityType(name="mm.tool.execute")
            )
        )
        reason = "shared_mutation_outcome_unknown"
    else:
        monkeypatch.setattr(recovery, "MAX_HISTORY_EVENTS", 0)
        reason = "history_scan_incomplete"
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.FAILED,
                close_time=datetime.now(UTC) - timedelta(minutes=6),
                workflow_type="MoonMind.UserWorkflow",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events(events),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    with pytest.raises(ValueError, match=reason):
        await recovery._closed_execution_tree(
            client, SimpleNamespace(owner="default/failed"), datetime.now(UTC)
        )


@pytest.mark.asyncio
async def test_slow_owner_cannot_starve_rotation_and_next_sweep(journey, monkeypatch):
    _, service, sessions = journey
    store = IssueClaimStore(sessions)
    for number, name in enumerate(("a", "b", "c"), 1):
        await store.prepare(
            owner="default/" + name,
            repository="example/repo",
            issue_number=number,
            attempt_id=name,
            actor_id="123",
            comment_body="",
        )

    async def describe(name):
        if name == "a":
            await asyncio.sleep(1)
        return SimpleNamespace(
            status=WorkflowExecutionStatus.FAILED,
            close_time=datetime.now(UTC) - timedelta(minutes=6),
            workflow_type="MoonMind.UserWorkflow",
        )

    client = SimpleNamespace(
        get_workflow_handle=lambda name, **kwargs: SimpleNamespace(
            describe=lambda: describe(name),
            fetch_history_events=lambda **kwargs: history_events([]),
        )
    )
    monkeypatch.setattr(recovery, "MAX_CLAIM_SECONDS", 0.05)
    monkeypatch.setattr(recovery, "MAX_SWEEP_SECONDS", 0.01)
    state = {}
    args = {
        "state": state,
        "store": store,
        "service": service,
        "client_factory": AsyncMock(return_value=client),
    }
    first = await recovery.reconcile_local_claims(**args)
    assert (
        first["examined"] == 1 and first["results"][0]["reasonCode"] == "TimeoutError"
    )
    assert state["localClaimCursor"]["*"] == "default/a"
    monkeypatch.setattr(recovery, "MAX_SWEEP_SECONDS", 60)
    monkeypatch.setattr(recovery, "MAX_CLAIM_SECONDS", 5)
    second = await recovery.reconcile_local_claims(**args)
    assert second["released"] == 2
    assert not (await store.get("default/a")).released
    assert state["localClaimCursor"]["*"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("after_expiry", [False, True])
async def test_fresh_workflow_ids_cannot_reset_the_portable_retry_allowance(journey, after_expiry):
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.FAILED,
                close_time=datetime.now(UTC) - timedelta(minutes=6),
                workflow_type="MoonMind.UserWorkflow",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    for index in range(3):
        owner = f"default/retry-{index}"
        result = await tools.load_github_issue_preset_brief(
            {"repository": "example/repo", "issueSearch": ""},
            {"execution_owner": owner},
            github_service_factory=lambda: service,
        )
        assert result.status == "COMPLETED" and result.completion_disposition != "idle"
        recovered = await recovery.reconcile_local_claims(
            now=datetime.now(UTC) + timedelta(hours=1) if after_expiry else None,
            state={},
            store=store,
            service=service,
            client_factory=AsyncMock(return_value=client),
        )
        assert recovered["released"] == 1, recovered
        handoff = parse_attempt_comment((await store.get(owner)).comment_body).handoff
        assert handoff.retry_remaining == 2 - index
    assert handoff.next_action == "obtain_attention"
    assert "moonmind:in-progress" not in state["labels"]
    next_run = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": "default/must-not-reset"},
        github_service_factory=lambda: service,
    )
    assert next_run.completion_disposition == "idle"
    assert await store.get("default/must-not-reset") is None


@pytest.mark.asyncio
async def test_a_launcher_outage_does_not_burn_the_issue_allowance(journey):
    """The 2026-09-15..17 outage shape: the run dies before a runtime exists.

    Every attempt died at ``OMNIGENT_HOST_LAUNCH_FAILED`` before an agent
    started. Charging those to the issue exhausted its allowance and escalated
    it to needs-attention for a deployment fault, which locked the whole
    backlog. The allowance must survive, and the candidate must back off
    instead of being re-announced on every scheduled tick.
    """
    state, service, sessions = journey
    store = IssueClaimStore(sessions)

    class _HostLaunchFailed(Exception):
        pass

    async def _result():
        raise _HostLaunchFailed(
            "Provider request failed with provider error "
            "OMNIGENT_HOST_LAUNCH_FAILED: Admitted Omnigent execution-plan "
            "dispatch failed: restricted-egress backend attestation failed"
        )

    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.FAILED,
                close_time=datetime.now(UTC) - timedelta(minutes=6),
                workflow_type="MoonMind.UserWorkflow",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
        result=_result,
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)

    owner = "default/launch-fail-0"
    first = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    assert first.status == "COMPLETED" and first.completion_disposition != "idle"
    recovered = await recovery.reconcile_local_claims(
        state={},
        store=store,
        service=service,
        client_factory=AsyncMock(return_value=client),
    )
    assert recovered["released"] == 1, recovered

    handoff = parse_attempt_comment((await store.get(owner)).comment_body).handoff
    # A deployment fault is recorded as one, never as a work outcome, and it
    # carries the back-off that bounds the retry.
    assert handoff.outcome == "runtime_unavailable"
    assert handoff.next_action == "fresh_retry"
    assert handoff.cooldown_until

    # The issue is released, not escalated: no attention label was applied.
    assert "moonmind:needs-attention" not in state["labels"]
    assert "status: needs-attention" not in state["labels"]

    # The authoritative recomputation is what admission reads: the launcher
    # failure left the allowance whole rather than spending an attempt.
    budget = compute_effective_retry([handoff], max_attempts=3)
    assert budget.remaining == 3

    # The very next tick backs off this candidate instead of re-announcing on
    # it, and says so as a deferral rather than an exhausted budget.
    second = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": "default/launch-fail-1"},
        github_service_factory=lambda: service,
    )
    assert second.completion_disposition == "idle"
    rejections = second.outputs["searchEvidence"]["rejectionCounts"]
    assert rejections.get("cooling_down") == 1
    assert "budget_exhausted" not in rejections
    assert await store.get("default/launch-fail-1") is None


async def persist_saved_binding(
    sessions, *, agent_id, run_id, saved, state="cleaned", workspace=True
):
    from api_service.db.models import (
        OmnigentExecutionPlanRecord,
        OmnigentRuntimeBindingRecord,
    )
    from moonmind.omnigent.harness_platform.stores import DbExecutionPlanStore
    from moonmind.omnigent.runtime_bindings import (
        DbRuntimeBindingStore,
        RuntimeBindingState,
    )
    from tests.unit.omnigent.test_generic_platform_production_services import (
        _exact_plan,
    )

    async with sessions.kw["bind"].begin() as connection:
        for table in (
            OmnigentExecutionPlanRecord.__table__,
            OmnigentRuntimeBindingRecord.__table__,
        ):
            await connection.run_sync(
                lambda conn, table=table: table.create(conn, checkfirst=True)
            )
    plan = _exact_plan("opencode-go/model")
    await DbExecutionPlanStore(sessions).persist(plan)
    store = DbRuntimeBindingStore(sessions)
    binding = await store.create_initial(
        execution_plan_ref=plan.planRef,
        idempotency_key=agent_id,
        provider_leases={},
        initial_phase_results={
            "owner": {"namespace": "default", "workflowId": agent_id, "runId": run_id},
            **({"workspace": {"workspaceSpec": {}}, "saved": saved} if workspace else {}),
        },
    )
    binding = await store.update(
        binding.bindingId,
        expected_revision=binding.revision,
        expected_fencing_generation=binding.fencingGeneration,
        state=RuntimeBindingState.cleanup_pending,
        increment_fence=True,
    )
    if state == "cleanup_pending":
        return binding
    return await store.update(
        binding.bindingId,
        expected_revision=binding.revision,
        expected_fencing_generation=binding.fencingGeneration,
        state=RuntimeBindingState(state),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "active_host",
        "changed_digest",
        "foreign_repository",
        "contradictory_repository",
        "missing_proof",
        "commit",
        "remote_deleted",
        "advanced_base",
        "untracked",
    ],
)
async def test_serialized_native_checkpoint_and_cleanup_control_release(
    journey, monkeypatch, tmp_path, fault
):
    import json

    from tests.unit.omnigent.test_claim_recovery_workspace import (
        capture_saved_workspace,
        comparison_from_git,
    )

    state, service, sessions = journey
    change = (
        fault
        if fault in {"commit", "remote_deleted", "advanced_base", "untracked"}
        else "none"
    )
    saved, _, workspace, objects = await capture_saved_workspace(
        tmp_path,
        monkeypatch,
        change,
        parameters_repository=(
            "other/repo" if fault == "contradictory_repository" else "example/repo"
        ),
    )
    state["comparison_provider"] = comparison_from_git(workspace)
    saved = json.loads(json.dumps(saved))
    if fault == "contradictory_repository":
        import hashlib
        import io
        import tarfile

        # The actual saver retains recoverable bytes even when the authored
        # repository projections cannot prove that this claim has no work.
        checkpoint = json.loads(
            objects[saved["checkpointRef"].replace("artifact://", "artifact:", 1)]
        )
        archive = objects[saved["archiveRef"].replace("artifact://", "artifact:", 1)]
        assert checkpoint["workspace"]["archiveRef"] == saved["archiveRef"]
        assert "sha256:" + hashlib.sha256(archive).hexdigest() == saved["archiveDigest"]
        with tarfile.open(fileobj=io.BytesIO(archive)) as captured:
            assert captured.extractfile("work.txt").read() == b"original\n"
        assert saved["recoveryEvidence"]["reasonCode"] == "no_work_unverified"
        token = AsyncMock(side_effect=AssertionError("Unverified work cannot release"))
        monkeypatch.setattr(service, "resolve_github_token", token)
    if fault == "changed_digest":
        saved["archiveDigest"] = "sha256:" + "b" * 64
    elif fault == "foreign_repository":
        saved["recoveryEvidence"]["repository"] = "other/repo"
    elif fault == "missing_proof":
        saved.pop("recoveryEvidence")
    await persist_saved_binding(
        sessions,
        agent_id="agent",
        run_id="run",
        saved=saved,
        state="cleanup_pending" if fault == "active_host" else "cleaned",
    )
    call = recovery._runtime_no_work(
        IssueClaimStore(sessions),
        {("agent", "run")},
        SimpleNamespace(owner="default/parent", repository="example/repo"),
        service,
    )
    if fault in {"none", "advanced_base"}:
        assert await call == [saved["checkpointRef"]]
    elif fault == "remote_deleted":
        import httpx

        with pytest.raises(httpx.HTTPStatusError):
            await asyncio.wait_for(call, timeout=120)
    else:
        with pytest.raises(
            ValueError, match="runtime_cleanup_pending|saved_work_requires_recovery"
        ):
            await asyncio.wait_for(call, timeout=120)
    if fault == "contradictory_repository":
        token.assert_not_awaited()
        assert not any("/compare/" in path for path in state.get("reads", []))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["none", "commit"])
async def test_repeat_sweeps_reuse_the_saved_work_comparison(
    journey, monkeypatch, tmp_path, fault
):
    """A stuck claim must not spend a counted GitHub read on every sweep.

    2026-10-01: 22 claims stuck on ``saved_work_requires_recovery`` re-read
    the same comparison every five minutes. Every re-check is a conditional
    request, which GitHub answers with an uncounted 304 until the comparison
    changes, and the stored verdict is reused.
    """
    import json

    from tests.unit.omnigent.test_claim_recovery_workspace import (
        capture_saved_workspace,
        comparison_from_git,
    )

    state, service, sessions = journey
    saved, _, workspace, _ = await capture_saved_workspace(
        tmp_path, monkeypatch, fault
    )
    state["comparison_provider"] = comparison_from_git(workspace)
    saved = json.loads(json.dumps(saved))
    await persist_saved_binding(
        sessions, agent_id="agent", run_id="run", saved=saved, state="cleaned"
    )
    verdicts: dict = {}

    def sweep():
        return recovery._runtime_no_work(
            IssueClaimStore(sessions),
            {("agent", "run")},
            SimpleNamespace(owner="default/parent", repository="example/repo"),
            service,
            compare_verdicts=verdicts,
        )

    for _ in range(3):
        if fault == "none":
            assert await sweep() == [saved["checkpointRef"]]
        else:
            with pytest.raises(ValueError, match="saved_work_requires_recovery"):
                await sweep()

    compares = [path for path in state["reads"] if "/compare/" in path]
    assert len(compares) == 3
    # Only the first read is counted; the repeats are 304s.
    assert state.get("compare_not_modified") == 2


@pytest.mark.asyncio
async def test_continue_as_new_chain_visits_prior_run_children():
    from temporalio.api.common.v1 import WorkflowExecution
    from temporalio.api.history.v1 import (
        ChildWorkflowExecutionStartedEventAttributes,
        HistoryEvent,
        StartChildWorkflowExecutionInitiatedEventAttributes,
        WorkflowExecutionStartedEventAttributes,
    )

    now = datetime.now(UTC)
    terminal_started = HistoryEvent(event_id=1)
    terminal_started.workflow_execution_started_event_attributes.CopyFrom(
        WorkflowExecutionStartedEventAttributes(continued_execution_run_id="prev-run")
    )
    prior_started = HistoryEvent(event_id=1)
    prior_started.workflow_execution_started_event_attributes.CopyFrom(
        WorkflowExecutionStartedEventAttributes()
    )
    initiated = HistoryEvent(event_id=2)
    initiated.start_child_workflow_execution_initiated_event_attributes.CopyFrom(
        StartChildWorkflowExecutionInitiatedEventAttributes(
            namespace="default", workflow_id="child-agent"
        )
    )
    child_started = HistoryEvent(event_id=3)
    child_started.child_workflow_execution_started_event_attributes.CopyFrom(
        ChildWorkflowExecutionStartedEventAttributes(
            workflow_execution=WorkflowExecution(
                workflow_id="child-agent", run_id="child-run"
            ),
            initiated_event_id=2,
        )
    )

    def closed(workflow_type, run_id):
        return SimpleNamespace(
            status=WorkflowExecutionStatus.FAILED,
            close_time=now - timedelta(minutes=6),
            workflow_type=workflow_type,
            run_id=run_id,
        )

    terminal = SimpleNamespace(
        describe=AsyncMock(return_value=closed("MoonMind.UserWorkflow", "terminal-run")),
        fetch_history_events=lambda **kwargs: history_events([terminal_started]),
    )
    prior = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.CONTINUED_AS_NEW,
                close_time=now - timedelta(minutes=30),
                workflow_type="MoonMind.UserWorkflow",
                run_id="prev-run",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events(
            [prior_started, initiated, child_started]
        ),
    )
    child = SimpleNamespace(
        describe=AsyncMock(return_value=closed("MoonMind.AgentRun", "child-run")),
        fetch_history_events=lambda **kwargs: history_events([]),
    )
    handles = {None: terminal, "terminal-run": terminal, "prev-run": prior}
    client = SimpleNamespace(
        get_workflow_handle=lambda workflow_id, run_id=None: handles.get(
            run_id, child
        )
    )
    assert await recovery._continue_as_new_chain(client, "parent") == [
        ("parent", "terminal-run"),
        ("parent", "prev-run"),
    ]
    (
        agents,
        completed,
        undispatched_agents,
        runtimeless_agents,
    ) = await recovery._closed_execution_tree(
        client, SimpleNamespace(owner="default/parent"), now
    )
    assert agents == {("child-agent", "child-run")}
    assert completed is False
    assert undispatched_agents == set()
    assert runtimeless_agents == set()


@pytest.mark.asyncio
async def test_unannounced_tool_failure_still_releases_reservation(
    journey, monkeypatch
):
    from temporalio.api.common.v1 import ActivityType
    from temporalio.api.history.v1 import (
        ActivityTaskScheduledEventAttributes,
        HistoryEvent,
    )

    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    await store.prepare(
        owner="default/tool-fail",
        repository="example/repo",
        issue_number=1,
        attempt_id="tool-fail",
        actor_id="123",
        comment_body="",
    )
    scheduled = HistoryEvent(event_id=5)
    scheduled.activity_task_scheduled_event_attributes.CopyFrom(
        ActivityTaskScheduledEventAttributes(
            activity_type=ActivityType(name="mm.tool.execute")
        )
    )
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowExecutionStatus.FAILED,
                close_time=datetime.now(UTC) - timedelta(minutes=6),
                workflow_type="MoonMind.UserWorkflow",
                run_id="tool-run",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([scheduled]),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    result = await recovery.reconcile_local_claims(
        state={},
        store=store,
        service=service,
        client_factory=AsyncMock(return_value=client),
    )
    assert result["released"] == 1, result
    assert result["results"][0]["reasonCode"] == "unannounced_reservation_released"
    # abandon_unannounced deletes the released reservation row.
    assert await store.get("default/tool-fail") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["held", "cleanup_requested", "unknown_state", "released", "absent"]
)
async def test_missing_binding_falls_back_to_slot_lease_ledger(
    journey, fault
):
    from api_service.db.models import (
        OmnigentRuntimeBindingRecord,
        ProviderProfileSlotLease,
    )

    state, service, sessions = journey
    async with sessions.kw["bind"].begin() as connection:
        for table in (
            OmnigentRuntimeBindingRecord.__table__,
            ProviderProfileSlotLease.__table__,
        ):
            await connection.run_sync(
                lambda conn, table=table: table.create(conn, checkfirst=True)
            )
    if fault != "absent":
        async with sessions() as session:
            async with session.begin():
                session.add(
                    ProviderProfileSlotLease(
                        runtime_id="managed",
                        workflow_id="agent",
                        profile_id="profile",
                        lease_state=(
                            "bogus"
                            if fault == "unknown_state"
                            else fault
                        ),
                    )
                )
    call = recovery._runtime_no_work(
        IssueClaimStore(sessions),
        {("agent", "run")},
        SimpleNamespace(owner="default/parent", repository="example/repo"),
        service,
    )
    if fault in {"released", "absent"}:
        with pytest.raises(ValueError, match="saved_work_requires_recovery"):
            _ = await call
    else:
        with pytest.raises(ValueError, match="runtime_cleanup_pending"):
            _ = await call


def _closed(status, workflow_type, run_id):
    return SimpleNamespace(
        status=status,
        close_time=datetime.now(UTC) - timedelta(minutes=6),
        workflow_type=workflow_type,
        run_id=run_id,
    )


async def _announce(service, owner):
    brief = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": owner},
        github_service_factory=lambda: service,
    )
    assert brief.status == "COMPLETED" and brief.completion_disposition != "idle"


@pytest.mark.asyncio
async def test_a_launch_failure_after_the_claim_became_active_keeps_the_allowance(journey):
    """The claim is promoted to ``active``, then the runtime never starts.

    AgentRun renews the claim (promoting it to active) before it launches a
    host. A typed launch failure then leaves a cleaned runtime binding with no
    provider session and no workspace: no agent could have worked on the
    issue. That is a deployment fault, recorded as ``runtime_unavailable``,
    not a ``no_work`` outcome that spends the issue's allowance.
    """
    from temporalio.api.common.v1 import WorkflowExecution
    from temporalio.api.history.v1 import (
        ChildWorkflowExecutionStartedEventAttributes,
        HistoryEvent,
        StartChildWorkflowExecutionInitiatedEventAttributes,
    )

    from moonmind.workflows.temporal.github_issue_claim_lease import renew_owned_claim

    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/launch-after-active"
    await _announce(service, owner)
    await renew_owned_claim(store=store, service=service, owner=owner)
    assert parse_attempt_comment(state["comments"][0]["body"]).handoff.activity == "active"
    await persist_saved_binding(
        sessions, agent_id="agent-launch", run_id="agent-run", saved={}, workspace=False
    )

    initiated = HistoryEvent(event_id=2)
    initiated.start_child_workflow_execution_initiated_event_attributes.CopyFrom(
        StartChildWorkflowExecutionInitiatedEventAttributes(
            namespace="default", workflow_id="agent-launch"
        )
    )
    started = HistoryEvent(event_id=3)
    started.child_workflow_execution_started_event_attributes.CopyFrom(
        ChildWorkflowExecutionStartedEventAttributes(
            workflow_execution=WorkflowExecution(
                workflow_id="agent-launch", run_id="agent-run"
            ),
            initiated_event_id=2,
        )
    )

    async def _launch_failed():
        raise RuntimeError(
            "Child workflow failed: Provider request failed with provider error "
            "OMNIGENT_HOST_LAUNCH_FAILED: host container failed to start"
        )

    parent = SimpleNamespace(
        describe=AsyncMock(
            return_value=_closed(
                WorkflowExecutionStatus.FAILED, "MoonMind.UserWorkflow", "parent-run"
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([initiated, started]),
        result=_launch_failed,
    )
    child = SimpleNamespace(
        describe=AsyncMock(
            return_value=_closed(
                WorkflowExecutionStatus.FAILED, "MoonMind.AgentRun", "agent-run"
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
        result=_launch_failed,
    )
    client = SimpleNamespace(
        get_workflow_handle=lambda workflow_id, **kwargs: (
            child if workflow_id == "agent-launch" else parent
        )
    )

    recovered = await recovery.reconcile_local_claims(
        state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
    )

    assert recovered["released"] == 1, recovered
    handoff = parse_attempt_comment((await store.get(owner)).comment_body).handoff
    assert handoff.outcome == "runtime_unavailable"
    assert handoff.cooldown_until
    assert compute_effective_retry([handoff], max_attempts=3).remaining == 3


@pytest.mark.asyncio
async def test_a_completed_owner_that_never_recorded_its_outcome_is_reconciled(journey):
    """A closed successful owner has no finalizer left; the sweep records it.

    Before, the sweep skipped every completed owner, so a run that finished
    without its success-path status update left an ``active`` comment that no
    one would ever finalize -- and that selection charged forever.
    """
    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/completed-without-outcome"
    await _announce(service, owner)
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=_closed(
                WorkflowExecutionStatus.COMPLETED, "MoonMind.UserWorkflow", "done-run"
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
        result=AsyncMock(return_value={"status": "completed"}),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)

    recovered = await recovery.reconcile_local_claims(
        state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
    )

    assert recovered["released"] == 1, recovered
    body = state["comments"][0]["body"]
    handoff = parse_attempt_comment(body).handoff
    assert handoff.activity == "released"
    assert handoff.outcome == "no_work"
    assert "completed" in body
    assert "status: in-progress" not in state["labels"]


@pytest.mark.asyncio
async def test_a_completed_owner_with_a_recorded_handoff_keeps_its_journey(journey):
    from dataclasses import replace

    from moonmind.workflows.temporal.github_issue_attempts import render_attempt_comment
    from moonmind.workflows.temporal.issue_claim_store import publish_claim_comment

    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/completed-with-pr"
    await _announce(service, owner)
    receipt = await store.get(owner)
    review = replace(
        parse_attempt_comment(receipt.comment_body).handoff,
        activity="awaiting-review",
        outcome="implemented",
        next_action="continue_review",
        pr_url="https://github.com/example/repo/pull/7",
    )
    await publish_claim_comment(store, receipt, service, render_attempt_comment(review))
    before = state["comments"][0]["body"]
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=_closed(
                WorkflowExecutionStatus.COMPLETED, "MoonMind.UserWorkflow", "done-run"
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
        result=AsyncMock(return_value={"status": "completed"}),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)

    recovered = await recovery.reconcile_local_claims(
        state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
    )

    assert recovered["released"] == 0
    assert recovered["results"][0]["reasonCode"] == "successful_owner_recorded_outcome"
    assert state["comments"][0]["body"] == before


@pytest.mark.asyncio
async def test_missing_temporal_history_is_reported_as_unrecoverable_evidence(journey):
    """Retention or a reset Temporal store is named, not an opaque RPC error."""
    from temporalio.service import RPCError, RPCStatusCode

    _state, service, sessions = journey
    store = IssueClaimStore(sessions)
    await _announce(service, "default/history-gone")

    async def _gone():
        raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

    handle = SimpleNamespace(describe=_gone)
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)

    recovered = await recovery.reconcile_local_claims(
        state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
    )

    assert recovered["released"] == 0
    assert recovered["results"][0]["reasonCode"] == "execution_history_unavailable"


async def _dispatch_result(**fields):
    from temporalio.api.common.v1 import Payloads

    from moonmind.schemas.agent_runtime_models import AgentRunResult
    from moonmind.workflows.temporal.data_converter import (
        MOONMIND_TEMPORAL_DATA_CONVERTER,
    )

    encoded = await MOONMIND_TEMPORAL_DATA_CONVERTER.encode([AgentRunResult(**fields)])
    return Payloads(payloads=encoded)


def _agent_activity_events(activities):
    """``(name, result payloads or None)`` pairs as an AgentRun records them."""
    from temporalio.api.history.v1 import HistoryEvent

    events = []
    next_id = 5
    for name, result in activities:
        scheduled = HistoryEvent(event_id=next_id)
        scheduled.activity_task_scheduled_event_attributes.activity_type.name = name
        started = HistoryEvent(event_id=next_id + 1)
        started.activity_task_started_event_attributes.scheduled_event_id = next_id
        events += [scheduled, started]
        if result is not None:
            completed = HistoryEvent(event_id=next_id + 2)
            attributes = completed.activity_task_completed_event_attributes
            attributes.scheduled_event_id = next_id
            attributes.result.CopyFrom(result)
            events.append(completed)
        next_id += 3
    return events


def _seed_audited_retry_reset(state):
    """An exhausted attempt and the operator's audited reset that cleared it."""
    from moonmind.workflows.temporal.github_issue_attempts import (
        build_attempt_handoff,
        build_retry_reset_handoff,
    )

    exhausted = build_attempt_handoff(
        attempt_id="att-exhausted-before-reset",
        deployment_id="inst-test-claims",
        repository="example/repo",
        issue_number=3970,
        activity="released",
        writers_stopped=True,
        outcome="failed",
        next_action="obtain_attention",
        retry_allowance=3,
        retry_remaining=0,
    )
    reset = build_retry_reset_handoff(
        attempt_id="att-operator-retry-reset",
        deployment_id="operator-retry-reset",
        repository="example/repo",
        issue_number=3970,
        authorized_by="fixture-owner",
        authorized_at="2026-09-01T00:00:00+00:00",
        reason="Operator approved retrying issues blocked by exhausted attempts.",
        predecessor_attempt_id=exhausted.attempt_id,
        predecessor_comment_id="1",
        superseded_attempt_ids=[exhausted.attempt_id],
    )
    state["comments"] = [
        {
            "id": index,
            "body": render_attempt_comment(handoff),
            "user": {"id": 123, "login": "fixture-owner"},
            "author_association": "COLLABORATOR",
            "created_at": "2026-09-01T00:00:00Z",
        }
        for index, handoff in enumerate((exhausted, reset), start=1)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runtime",
    [
        "dispatch_failed_before_binding",
        "dispatch_failed_after_cleaned_binding",
        "cleanup_pending",
        "capacity_held",
        "other_dispatch_result",
        "unfinished_dispatch",
        "other_runtime_lane",
    ],
)
async def test_a_generic_dispatch_failure_before_any_runtime_is_released_for_retry(
    journey, runtime
):
    """A FIFO claim whose implementation dispatch failed is released, not stranded.

    Both FIFO schedules claimed one issue after an audited retry reset and
    failed with ``OMNIGENT_GENERIC_DISPATCH_FAILED`` before any agent ran.
    No terminal release was recorded, so every lapsed attempt cooled the
    issue down instead of returning it. The generic realizer records its
    runtime binding before any host, credential or workspace exists, so a
    dispatch that failed without one did no work. Live capacity, an
    uncleaned runtime and unproven dispatch outcomes still hold the claim.
    """
    from temporalio.api.common.v1 import WorkflowExecution
    from temporalio.api.history.v1 import (
        ChildWorkflowExecutionStartedEventAttributes,
        HistoryEvent,
        StartChildWorkflowExecutionInitiatedEventAttributes,
    )

    from api_service.db.models import (
        OmnigentExecutionPlanRecord,
        OmnigentRuntimeBindingRecord,
        ProviderProfileSlotLease,
    )
    from moonmind.workflows.temporal.github_issue_claim_lease import renew_owned_claim

    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    _seed_audited_retry_reset(state)
    owner = "default/fifo-dispatch-failed"
    await _announce(service, owner)
    await renew_owned_claim(store=store, service=service, owner=owner)
    own_index = len(state["comments"]) - 1
    claimed = parse_attempt_comment(state["comments"][own_index]["body"]).handoff
    assert claimed.activity == "active"
    assert claimed.predecessor_attempt_id == "att-operator-retry-reset"

    async with sessions.kw["bind"].begin() as connection:
        for table in (
            OmnigentExecutionPlanRecord.__table__,
            OmnigentRuntimeBindingRecord.__table__,
            ProviderProfileSlotLease.__table__,
        ):
            await connection.run_sync(
                lambda conn, table=table: table.create(conn, checkfirst=True)
            )
    async with sessions() as session:
        async with session.begin():
            session.add(
                ProviderProfileSlotLease(
                    runtime_id="omnigent",
                    workflow_id="agent-implement",
                    profile_id="profile",
                    lease_state="held" if runtime == "capacity_held" else "released",
                )
            )
    if runtime in {"dispatch_failed_after_cleaned_binding", "cleanup_pending"}:
        await persist_saved_binding(
            sessions,
            agent_id="agent-implement",
            run_id="agent-run",
            saved={},
            workspace=False,
            state="cleanup_pending" if runtime == "cleanup_pending" else "cleaned",
        )

    dispatch_failed = await _dispatch_result(
        summary=(
            "Admitted Omnigent execution-plan dispatch failed: "
            "too many values to unpack (expected 5, got 9)"
        ),
        failureClass="integration_error",
        providerErrorCode="OMNIGENT_GENERIC_DISPATCH_FAILED",
        retryRecommendation="contact_administrator",
    )
    activities = [
        ("omnigent.evaluate_session_admission", await _dispatch_result()),
        (
            "integration.omnigent.execute",
            {
                "other_dispatch_result": await _dispatch_result(summary="done"),
                "unfinished_dispatch": None,
            }.get(runtime, dispatch_failed),
        ),
    ]
    if runtime == "other_runtime_lane":
        activities.append(("agent_runtime.launch", await _dispatch_result()))

    initiated = HistoryEvent(event_id=2)
    initiated.start_child_workflow_execution_initiated_event_attributes.CopyFrom(
        StartChildWorkflowExecutionInitiatedEventAttributes(
            namespace="default", workflow_id="agent-implement"
        )
    )
    started = HistoryEvent(event_id=3)
    started.child_workflow_execution_started_event_attributes.CopyFrom(
        ChildWorkflowExecutionStartedEventAttributes(
            workflow_execution=WorkflowExecution(
                workflow_id="agent-implement", run_id="agent-run"
            ),
            initiated_event_id=2,
        )
    )

    async def _dispatch_failed():
        raise RuntimeError(
            "Step implement failed: OMNIGENT_GENERIC_DISPATCH_FAILED: Admitted "
            "Omnigent execution-plan dispatch failed: too many values to unpack "
            "(expected 5, got 9)"
        )

    parent = SimpleNamespace(
        describe=AsyncMock(
            return_value=_closed(
                WorkflowExecutionStatus.FAILED, "MoonMind.UserWorkflow", "parent-run"
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([initiated, started]),
        result=_dispatch_failed,
    )
    child = SimpleNamespace(
        describe=AsyncMock(
            return_value=_closed(
                WorkflowExecutionStatus.COMPLETED, "MoonMind.AgentRun", "agent-run"
            )
        ),
        fetch_history_events=lambda **kwargs: history_events(
            _agent_activity_events(activities)
        ),
        result=AsyncMock(return_value={}),
    )
    client = SimpleNamespace(
        get_workflow_handle=lambda workflow_id, **kwargs: (
            child if workflow_id == "agent-implement" else parent
        )
    )

    recovered = await recovery.reconcile_local_claims(
        state={},
        store=store,
        service=service,
        client_factory=AsyncMock(return_value=client),
    )

    if runtime not in {
        "dispatch_failed_before_binding",
        "dispatch_failed_after_cleaned_binding",
    }:
        assert recovered["released"] == 0, recovered
        assert recovered["results"][0]["reasonCode"] == (
            "runtime_cleanup_pending"
            if runtime in {"cleanup_pending", "capacity_held"}
            else "saved_work_requires_recovery"
        )
        assert not (await store.get(owner)).released
        assert "status: in-progress" in state["labels"]
        return

    assert recovered["released"] == 1, recovered
    handoff = parse_attempt_comment((await store.get(owner)).comment_body).handoff
    assert handoff.activity == "released" and handoff.writers_stopped
    assert handoff.outcome == "no_work" and handoff.next_action == "fresh_retry"
    assert "status: in-progress" not in state["labels"]
    assert not {"moonmind:needs-attention", "status: needs-attention"} & set(
        state["labels"]
    )

    # No label edit or reset: the next scheduled search claims the issue again.
    await _announce(service, "default/next-fifo-run")
    successor = await store.get("default/next-fifo-run")
    assert successor.issue_number == 3970
    continued = parse_attempt_comment(state["comments"][-1]["body"]).handoff
    assert continued.predecessor_attempt_id == handoff.attempt_id
    assert continued.retry_remaining == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    None, "interrupted", "running", "unknown_runtime", "wrong_target", "not_merged",
    "not_contained", "hold", "live_successor", "ended_successor", "prior_head_mismatch",
])
async def test_merged_partial_handoff_releases_to_normal_search_without_reset(
    journey, monkeypatch, fault
):
    from moonmind.workflows.temporal.issue_claim_store import publish_claim_comment

    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/merged-partial-owner"
    await _announce(service, owner)
    prior = await store.get(owner)
    review = replace(
        parse_attempt_comment(prior.comment_body).handoff,
        activity="awaiting-review",
        outcome="implemented",
        next_action="continue_review",
        pr_url="https://github.com/example/repo/pull/7",
        pr_head="d" * 40 if fault == "prior_head_mismatch" else "",
    )
    await publish_claim_comment(store, prior, service, render_attempt_comment(review))
    state["labels"] = ["status: recovery-needed", "enhancement"]
    if fault == "hold":
        state["labels"].append("status: needs-attention")
    if fault in {"live_successor", "ended_successor"}:
        state["comments"].append({
            "id": 999, "user": {"id": 123, "login": "fixture-owner"},
            "body": render_attempt_comment(replace(
                review, attempt_id="att-other-deployment-01",
                activity="active" if fault == "live_successor" else "released",
                writers_stopped=fault == "ended_successor",
                lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                lease_renewed_at=datetime.now(UTC).isoformat(),
            )),
        })
    original = state["comments"][0]["body"]
    head, merge, current = ("a" * 40, "b" * 40, "c" * 40)
    pr = {
        "number": 7, "state": "closed", "merged": fault != "not_merged",
        "merge_commit_sha": merge, "head": {"sha": head},
        "base": {"ref": "main", "repo": {"full_name": "example/repo"}},
    }
    monkeypatch.setattr(service, "read_pull_request", AsyncMock(return_value=pr))
    monkeypatch.setattr(service, "read_repository_target", AsyncMock(return_value={
        "ref": "refs/heads/other" if fault == "wrong_target" else "refs/heads/main",
        "revision": current,
    }))
    monkeypatch.setattr(service, "commit_is_ancestor", AsyncMock(return_value=fault != "not_contained"))
    if fault == "unknown_runtime":
        monkeypatch.setattr(recovery, "_runtime_no_work", AsyncMock(side_effect=ValueError("runtime_cleanup_pending")))
    handle = SimpleNamespace(
        describe=AsyncMock(
            return_value=_closed(
                WorkflowExecutionStatus.RUNNING if fault == "running" else WorkflowExecutionStatus.FAILED,
                "MoonMind.UserWorkflow", "partial-run",
            )
        ),
        fetch_history_events=lambda **kwargs: history_events([]),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)

    async def sweep():
        return await recovery.reconcile_local_claims(
            state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
        )

    if fault == "interrupted":
        # Lost/denied release after label removal must resume the original
        # plan instead of treating the newly Available issue as a successor.
        state["reject_release"] = True
        first = await sweep()
        assert first["released"] == 0
        assert state["labels"] == ["enhancement"]
        state["reject_release"] = False

    result = await sweep()
    if fault not in {None, "interrupted"}:
        assert result["released"] == 0, result
        assert "status: recovery-needed" in state["labels"]
        assert state["comments"][0]["body"] == original
        if fault in {"running", "unknown_runtime"}:
            service.read_pull_request.assert_not_awaited()
        return

    assert result["released"] == 1, result
    assert state["labels"] == ["enhancement"]
    assert state["posts"] == 1
    handoff = parse_attempt_comment(state["comments"][0]["body"]).handoff
    assert handoff.activity == "released" and handoff.writers_stopped
    assert handoff.next_action == "fresh_retry" and handoff.outcome == "implemented"
    assert handoff.pr_url == review.pr_url
    assert compute_effective_retry([handoff], max_attempts=3).remaining == 2
    brief = await tools.load_github_issue_preset_brief(
        {"repository": "example/repo", "issueSearch": ""},
        {"execution_owner": "default/next-recurring-partial-run"},
        github_service_factory=lambda: service,
    )
    assert brief.status == "COMPLETED" and brief.completion_disposition != "idle", brief.outputs
    assert (await store.get("default/next-recurring-partial-run")).issue_number == 3970


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["accepted_commit", "other_commit", "active_host"])
async def test_accepted_review_candidate_preserves_only_exact_clean_saved_head(journey, monkeypatch, tmp_path, fault):
    """An open, verified PR can preserve a unique clean commit without a merge."""
    import json
    from tests.unit.omnigent.test_claim_recovery_workspace import (
        capture_saved_workspace, comparison_from_git,
    )

    state, service, sessions = journey
    saved, _, workspace, _ = await capture_saved_workspace(tmp_path, monkeypatch, "commit")
    saved = json.loads(json.dumps(saved))
    state["comparison_provider"] = comparison_from_git(workspace)
    await persist_saved_binding(
        sessions, agent_id="agent", run_id="run", saved=saved,
        state="cleanup_pending" if fault == "active_host" else "cleaned",
    )
    call = recovery._runtime_no_work(
        IssueClaimStore(sessions), {("agent", "run")},
        SimpleNamespace(owner="default/parent", repository="example/repo"), service,
        accepted_head="b" * 40 if fault == "other_commit" else saved["headCommit"],
    )
    if fault == "accepted_commit":
        assert await call == [saved["checkpointRef"]]
        assert not any("/compare/" in path for path in state.get("reads", []))
    else:
        with pytest.raises(ValueError, match="runtime_cleanup_pending|saved_work_requires_recovery"):
            await call

@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "not_merged", "open_review", "no_gap", "wrong_target", "successor", "running_child", "missing_history", "retry_again", "retry_changed", "retry_live", "retry_budget"])
async def test_completed_verification_blocked_owner_records_exact_pending_candidate(
    journey, monkeypatch, fault
):
    """A merged verification gap isn't a live PR review or a fresh retry."""
    from moonmind.workflows.temporal.issue_claim_store import publish_claim_comment

    state, service, sessions = journey
    store = IssueClaimStore(sessions)
    owner = "default/merged-verification-owner"
    await _announce(service, owner)
    prior = await store.get(owner)
    head, merge, target = ("a" * 40, "b" * 40, "c" * 40)
    review = replace(
        parse_attempt_comment(prior.comment_body).handoff,
        activity="awaiting-review",
        outcome="implemented",
        next_action="continue_review",
        pr_url="https://github.com/example/repo/pull/7",
        pr_head=head,
        pr_base="main",
    )
    await publish_claim_comment(store, prior, service, render_attempt_comment(review))
    state["labels"] = ["status: code-review", "enhancement"]
    original = state["comments"][0]["body"]
    if fault == "successor":
        state["comments"].append({
            "id": 999, "user": {"id": 123, "login": "fixture-owner"},
            "body": render_attempt_comment(replace(review, attempt_id="another-attempt",
                activity="released", writers_stopped=True)),
        })
    pr = {
        "number": 7, "state": "open" if fault == "open_review" else "closed",
        "merged": fault != "not_merged" and fault != "open_review",
        "merge_commit_sha": merge, "head": {"sha": head},
        "base": {"ref": "main", "repo": {"full_name": "example/repo"}},
    }
    monkeypatch.setattr(service, "read_pull_request", AsyncMock(return_value=pr))
    monkeypatch.setattr(service, "read_repository_target", AsyncMock(return_value={
        "ref": "refs/heads/other" if fault == "wrong_target" else "refs/heads/main",
        "revision": target,
    }))
    monkeypatch.setattr(service, "commit_is_ancestor", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "read_pull_request_verification_disclosure",
        AsyncMock(return_value=None if fault == "no_gap" else "- AC-2: Verify target rendering Verifiable by: GPU CI"))
    described = _closed(WorkflowExecutionStatus.COMPLETED, "MoonMind.UserWorkflow", "done-run")
    described.memo = AsyncMock(return_value={"objectiveOutcome": "verification_blocked"})
    handle = SimpleNamespace(
        describe=AsyncMock(return_value=described),
        fetch_history_events=lambda **kwargs: history_events([]),
    )
    client = SimpleNamespace(get_workflow_handle=lambda *args, **kwargs: handle)
    if fault in {"running_child", "missing_history"}:
        monkeypatch.setattr(recovery, "_closed_execution_tree", AsyncMock(
            side_effect=ValueError("owner_or_child_running" if fault == "running_child" else "history_scan_incomplete")))

    result = await recovery.reconcile_local_claims(
        state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
    )
    if fault is None or fault.startswith("retry_"):
        assert result["released"] == 1, result
        assert set(state["labels"]) == {"status: recovery-needed", "enhancement"}
        released = parse_attempt_comment(state["comments"][0]["body"]).handoff
        assert released.activity == "released" and released.next_action == "verify"
        assert released.outcome == "implemented"
        assert released.retry_remaining == review.retry_remaining
        candidate = (await store.get(owner)).finalization_json["merged_verification_subject"]
        assert candidate["attemptId"] == review.attempt_id
        assert candidate["mergeSha"] == merge
        assert candidate["headSha"] == head
        assert candidate["remainingRequirements"] == ["AC-2: Verify target rendering Verifiable by: GPU CI"]
        assert candidate["retainedObligations"] == [{"requirementId": "AC-2"}]
        assert candidate["unboundRequirements"] == []
        # The normal automatic search consumes the locally proven released
        # continuation, without relying on authored flags or another scheduler.
        brief = await tools.load_github_issue_preset_brief(
            {"repository": "example/repo", "issueSearch": ""},
            {"execution_owner": "default/verification-successor"},
            github_service_factory=lambda: service,
        )
        assert brief.status == "COMPLETED" and brief.completion_disposition != "idle", brief.outputs
        assert brief.outputs["mergedVerificationSubject"] == candidate
        successor = await store.get("default/verification-successor")
        assert successor.finalization_json["verification_input"] == candidate
        assert parse_attempt_comment(successor.comment_body).handoff.next_action == "verify"
        assert parse_attempt_comment(successor.comment_body).handoff.predecessor_attempt_id == review.attempt_id
        assert "status: in-progress" in state["labels"]
        assert "status: recovery-needed" not in state["labels"]
        if fault and fault.startswith("retry_"):
            described.status = WorkflowExecutionStatus.FAILED
            if fault == "retry_changed":
                pr["merge_commit_sha"] = "d" * 40
            if fault == "retry_live":
                described.status = WorkflowExecutionStatus.RUNNING
            retry = await recovery.reconcile_local_claims(
                state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
            )
            if fault in {"retry_changed", "retry_live"}:
                assert retry["released"] == 0
                assert "status: in-progress" in state["labels"]
                return
            assert retry["released"] == 1, retry
            continued = (await store.get(successor.owner)).finalization_json["merged_verification_subject"]
            assert continued["sourceAttemptId"] == candidate["attemptId"]
            assert continued["attemptId"] == successor.attempt_id
            assert continued["mergeSha"] == candidate["mergeSha"]
            assert continued["remainingRequirements"] == candidate["remainingRequirements"]
            assert continued["retainedObligations"] == candidate["retainedObligations"]
            third = await tools.load_github_issue_preset_brief(
                {"repository": "example/repo", "issueSearch": ""},
                {"execution_owner": "default/verification-third"},
                github_service_factory=lambda: service,
            )
            assert third.outputs["mergedVerificationSubject"] == continued, third.outputs
            if fault == "retry_budget":
                retry = await recovery.reconcile_local_claims(
                    state={}, store=store, service=service, client_factory=AsyncMock(return_value=client)
                )
                assert retry["released"] == 1, retry
                fourth = await tools.load_github_issue_preset_brief(
                    {"repository": "example/repo", "issueSearch": ""},
                    {"execution_owner": "default/verification-fourth"},
                    github_service_factory=lambda: service,
                )
                assert fourth.completion_disposition == "idle", fourth.outputs
                assert not await store.get("default/verification-fourth")
    else:
        assert state["labels"] == ["status: code-review", "enhancement"]
        assert state["comments"][0]["body"] == original
        assert result["released"] == 0
        assert "merged_verification_subject" not in ((await store.get(owner)).finalization_json or {})
