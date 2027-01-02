import asyncio
import json
from datetime import datetime, timezone, timedelta
from typing import Any, Callable
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

pytest.importorskip("temporalio")

from moonmind.workflows.temporal.workflows import run as run_workflow_module
from moonmind.workflows.temporal.workflows.run import (
    NATIVE_PR_BRANCH_DEFAULTS_PATCH,
    NATIVE_PR_LEASE_CONFLICT_GATE_PATCH,
    NATIVE_PR_PUSH_STATUS_GATE_PATCH,
    RUN_CONDITIONAL_REGISTRY_READ_PATCH,
    RUN_DURABLE_PUBLISH_CONTEXT_MERGE_HANDOFF_PATCH,
    RUN_EMPTY_AGENT_SKILLSET_SNAPSHOT_PATCH,
    RUN_EXPLICIT_STEP_RETRY_RECOMMENDATION_PATCH,
    RUN_EXTERNAL_PUBLISHED_BRANCH_REMEDIATION_PATCH,
    RUN_FAILED_RUN_RECOVERY_MANIFEST_PATCH,
    RUN_HANDOFF_ACCEPTED_DISPOSITION_GATE_PATCH,
    RUN_HEADLESS_REMEDIATION_VERIFIED_WORKSPACE_PATCH,
    RUN_HEADLESS_REMEDIATION_EXECUTION_PATCH,
    RUN_ISSUE_IMPLEMENT_PR_HANDOFF_AUTHORITY_PATCH,
    RUN_TRUSTED_GITHUB_ISSUE_IDENTITY_PATCH,
    RUN_LATE_REMEDIATION_HEAD_ATTEMPT_ORDINAL_PATCH,
    RUN_MANAGED_SESSION_CHECKPOINT_LOCATOR_PATCH,
    RUN_MOONSPEC_GATE_PREVIOUS_OUTPUTS_HANDOFF_PATCH,
    RUN_MOONSPEC_VERIFY_REMAINING_WORK_EVIDENCE_PATCH,
    RUN_OMNIGENT_INITIAL_VERIFICATION_CHECKPOINT_RESTORE_PATCH,
    RUN_OMNIGENT_INTERRUPTED_STEP_WORKSPACE_PATCH,
    RUN_OMNIGENT_PUBLICATION_CHECKPOINT_RESTORE_PATCH,
    RUN_INTERRUPTED_STEP_DEADLINE_PATCH,
    RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH,
    RUN_PAUSE_SAFE_BOUNDARIES_PATCH,
    RUN_PLAN_ROUTED_MOONSPEC_REMEDIATION_PATCH,
    RUN_PUBLISH_REPAIR_FEEDBACK_PATCH,
    RUN_PR_RESOLVER_PUBLISH_EVIDENCE_REF_PATCH,
    RUN_REMEDIATION_LOOP_ARTIFACT_REF_NORMALIZATION_PATCH,
    RUN_REMEDIATION_LOOP_CONTINUE_AS_NEW_PATCH,
    RUN_REMEDIATION_EXPLICIT_EVIDENCE_INPUTS_PATCH,
    RUN_REMEDIATION_ATTEMPT_CONTEXT_INPUTS_PATCH,
    RUN_REMEDIATION_MANAGED_SESSION_SOURCE_IDENTITY_PATCH,
    RUN_REMEDIATION_CONTINUE_MANAGED_SESSION_PATCH,
    RUN_REMEDIATION_STABLE_PROGRESS_IDENTITY_PATCH,
    RUN_REMEDIATION_ISSUE_AUTHORITY_CONTINUATION_PATCH,
    RUN_RETIRED_DOC_RECONCILIATION_SKIP_PATCH,
    RUN_ASSESSMENT_GATED_STEP_SKIP_PATCH,
    RUN_VERIFIED_ISSUE_NO_COMMIT_PATCH,
    RUN_RUNTIME_EXECUTION_CAPABILITIES_PATCH,
    RUN_AGENT_RUNTIME_RETRY_CLASSIFICATION_PATCH,
    RUN_SLOT_CONTINUITY_PATCH,
    RUN_STEP_EXECUTION_MANIFEST_PATCH,
    RUN_STEP_EXECUTION_NAMING_PATCH,
    RUN_STEP_RETRY_OVERRIDES_PATCH,
    RUN_ALREADY_IMPLEMENTED_JIRA_COMPLETION_PATCH,
    RUN_AUTO_PUBLISH_METADATA_EVIDENCE_PATCH,
    RUN_WORKFLOW_CHILD_TASK_QUEUE_V2_PATCH,
    RUN_WORKFLOW_HEADLESS_REMEDIATION_PATCH,
    RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
    RUN_MOONSPEC_ENVIRONMENT_ALWAYS_DRAFT_PUBLISH_PATCH,
    RUN_MOONSPEC_DRAFT_COMPLETION_OUTCOME_PATCH,
    MoonMindRunWorkflow,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest, AgentRunResult
from moonmind.schemas.managed_session_models import CodexManagedSessionBinding
from moonmind.workflows.temporal.activity_catalog import (
    TemporalActivityRetries,
    TemporalActivityRoute,
    TemporalActivityTimeouts,
)
from moonmind.workloads.tool_bridge import build_container_job_tool_definition_payload
from moonmind.workflows.executions.runtime_capabilities import (
    resolve_runtime_execution_capabilities,
)
from moonmind.workflows.temporal.recovery_manifest import (
    resolve_resume_checkpoint_step_id,
)
from moonmind.workflows.temporal.remediation_workspace_head import (
    REMEDIATION_HEAD_MISMATCH,
    REMEDIATION_HEAD_RESTORE_INVALID,
    RemediationHeadError,
    RemediationWorkspaceHead,
)

# The expanded loop controller plan node always carries the run's resolved
# runtime; materialized attempts inherit it instead of the ``auto`` sentinel.
_LOOP_RUNTIME = {
    "mode": "codex_cli",
    "model": "gpt-5.6-sol",
    "effort": "high",
    "executionProfileRef": "codex_openai_oauth",
}


def _all_patches_except_empty_skillset(patch_id: str) -> bool:
    """Keep generic execution fixtures focused on their asserted boundary."""

    return patch_id != RUN_EMPTY_AGENT_SKILLSET_SNAPSHOT_PATCH


def _loop_controller_node(loop: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "controller",
        "tool": {"type": "agent_runtime", "name": "codex_cli"},
        "inputs": {"runtime": dict(_LOOP_RUNTIME)},
        "annotations": {"remediationLoop": loop},
    }


def _remediation_tool(tool_type: str = "skill") -> dict[str, Any]:
    return {
        "type": tool_type,
        "name": "auto",
        "inputs": {"instructions": "Fix the remaining verified gaps."},
    }


def _verification_tool(
    tool_type: str = "skill",
    *,
    name: str = "moonspec-verify",
) -> dict[str, Any]:
    inputs: dict[str, Any] = {
        "instructions": "Verify the remediated candidate.",
    }
    if name == "auto":
        inputs["selectedSkill"] = "moonspec-verify"
    return {"type": tool_type, "name": name, "inputs": inputs}

def _mock_plan_payload(nodes: list[dict[str, Any]], edges: list[dict[str, Any]] | None = None) -> bytes:
    return json.dumps({
        "plan_version": "1.0",
        "metadata": {
            "title": "Test", 
            "created_at": "2024-01-01T00:00:00Z", 
            "registry_snapshot": {"digest": "reg:sha256:123", "artifact_ref": "art:sha256:456"}
        },
        "policy": {"failure_mode": "FAIL_FAST", "max_concurrency": 1},
        "nodes": nodes,
        "edges": edges or []
    }).encode("utf-8")

def _mock_resilience_policy_envelope(payload: Any) -> dict[str, Any]:
    """Return a valid compiled ResiliencePolicy envelope for the MM-880 activity."""
    from moonmind.schemas.resilience_policy_models import compile_resilience_policy

    data = payload if isinstance(payload, dict) else {}
    compiled_at = data.get("compiledAt") or "2026-04-07T12:00:00+00:00"
    return compile_resilience_policy(
        compiled_at=datetime.fromisoformat(compiled_at),
        workflow_id=data.get("workflowId"),
        run_id=data.get("runId"),
        policy_version=data.get("policyVersion", 1),
        attempts={
            "stepMaxAttempts": 3,
            "stepNoProgressLimit": 2,
            "jobSelfHealMaxResets": 1,
        },
        timeouts={"stepTimeoutSeconds": 900, "stepIdleTimeoutSeconds": 300},
        provider_cooldown={
            "cooldownAfter429Seconds": data.get("cooldownAfter429Seconds", 900),
            "providerProfileId": data.get("providerProfileId"),
            "rateLimitPolicy": data.get("rateLimitPolicy", {}),
        },
        checkpoints={
            "checkpointRequired": True,
            "requiredBoundaries": [
                "after_prepare",
                "before_execution",
                "after_execution",
            ],
        },
        idempotency={
            "sideEffectIdempotencyRequired": True,
            "keyStrategy": "step_execution_operation",
        },
        outbound_scanning={"highSecurityMode": False, "blockOnFinding": False},
        observability={
            "liveLogsTimelineEnabled": False,
            "structuredHistoryEnabled": True,
        },
        cost_attribution={
            "runtimeId": data.get("runtimeId"),
            "model": data.get("model"),
            "effort": data.get("effort"),
        },
    ).model_dump(by_alias=True, mode="json")


def _normalize_payload(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    dump_method = getattr(payload, 'model_dump', getattr(payload, 'dict', None))
    return dump_method() if dump_method else payload


def _auto_publish_evidence(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schemaVersion": "moonmind.publish.auto.v1",
        "mode": "auto",
        "owner": "agent",
        "skillId": "fix-ci",
        "executionRef": "workflow:run:fix-ci:execution:1",
        "status": "verified",
        "action": "push",
        "repository": "MoonLadderStudios/MoonMind",
        "branch": "feature/example",
        "localHead": "abc123",
        "remoteBranchHead": "abc123",
        "remoteVerified": True,
        "pushed": True,
        "merged": False,
        "prUrl": None,
        "blockedReason": None,
        "verificationCommands": [
            "git rev-parse HEAD",
            "git ls-remote origin refs/heads/feature/example",
        ],
    }
    payload.update(overrides)
    return payload


async def _finalize_and_capture_summary(
    monkeypatch: pytest.MonkeyPatch,
    workflow: MoonMindRunWorkflow,
    *,
    parameters: dict[str, Any],
    status: str = "success",
    error: str | None = None,
    captured_activities: list[tuple[str, Any]] | None = None,
) -> dict[str, Any]:
    async def noop_terminate_sessions(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_execute_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        if activity_type == "github_issue.finalize_failed_attempt":
            if captured_activities is not None:
                captured_activities.append((activity_type, payload))
            return {
                "status": "failed",
                "released": False,
                "ownershipEnded": False,
                "reasonCode": "writers_running",
            }
        if activity_type == "artifact.create":
            return ({"artifact_id": "artifact://summary"}, {"upload_url": "unused"})
        raise AssertionError(f"unexpected activity: {activity_type}")

    async def fake_execute_typed_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.write_complete"
        return {"ok": True}

    workflow._state = "publish"
    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-auto-publish",
            "run_id": "run-auto-publish",
            "search_attributes": {},
            "start_time": datetime(2026, 7, 3, tzinfo=timezone.utc),
        },
    )
    monkeypatch.setattr(
        workflow,
        "_terminate_workflow_scoped_sessions",
        noop_terminate_sessions,
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", workflow_info)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "now",
        lambda: datetime(2026, 10, 14, 1, 20, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(run_workflow_module.workflow, "patched", _all_patches_except_empty_skillset)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_execute_typed_activity,
    )

    await workflow._run_finalizing_stage(
        parameters=parameters,
        status=status,
        error=error,
    )

    return workflow._finish_summary


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["BLOCKED", "PARTIALLY_IMPLEMENTED"])
async def test_blocked_assessment_terminal_routes_claim_to_durable_finalizer(
    monkeypatch: pytest.MonkeyPatch, verdict: str,
) -> None:
    """The #2741 blocker boundary must not leave an unrecorded active claim."""
    subject = MoonMindRunWorkflow()
    subject._trusted_issue_context = subject._trusted_previous_outputs_context(
        {
            "trustedSource": "moonmind.github.get_issue",
            "issueRef": "MoonLadderStudios/Tactics#2741",
            "issue": {"repository": "MoonLadderStudios/Tactics", "number": 2741},
            "issueClaimLease": {
                "owner": "default/wf-auto-publish",
                "attemptId": "att-a5dff863c1b5-9dd5",
                "repository": "moonladderstudios/tactics",
                "issueNumber": 2741,
            },
        }
    )
    subject._assessment_context = {
        "assessmentVerdict": "NOT_IMPLEMENTED",
        "assessmentArtifactRef": "art_stale",
    }
    subject._failure_diagnostic = {
        "stepTitle": "github.check_issue_blockers",
        "message": "Required packaged GPU proof is unavailable: image_pull_auth_failed.",
    }
    subject._record_issue_blocker_result(
        {
            "assessmentVerdict": verdict,
            "blockedPrerequisite": verdict == "PARTIALLY_IMPLEMENTED",
            "decision": "blocked",
            "assessmentArtifactRef": "art_01M4VZXGFPWHV6Y8QZP0T72CFE",
            "remainingRequirements": [
                "R-2: Run packaged GPU proof.",
                "R-3: Publish nine worlds.",
            ],
        }
    )
    calls: list[tuple[str, Any]] = []
    summary = await _finalize_and_capture_summary(
        monkeypatch,
        subject,
        parameters={"publishMode": "none", "runtime": {"mode": "auto"}},
        status="failed",
        error="Assessment blocked before implementation.",
        captured_activities=calls,
    )

    finalizers = [payload for activity, payload in calls if activity == "github_issue.finalize_failed_attempt"]
    assert len(finalizers) == 1
    assert finalizers[0]["repository"] == "MoonLadderStudios/Tactics"
    assert finalizers[0]["issueNumber"] == 2741
    assert finalizers[0]["attemptId"] == "att-a5dff863c1b5-9dd5"
    assert finalizers[0]["assessmentArtifactRef"] == "art_01M4VZXGFPWHV6Y8QZP0T72CFE"
    assert finalizers[0]["remainingRequirements"] == [
        "R-2: Run packaged GPU proof.",
        "R-3: Publish nine worlds.",
    ]
    assert finalizers[0].get("writerEvidence", {}).get("writersStopped") is not True
    assert summary["publishContext"]["objectiveOutcome"] == "verification_blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "confirmed, issue_ref, patched, expect_hold",
    [
        (True, "org/repo#42", True, True),
        (False, "org/repo#42", True, False),
        (None, "org/repo#42", True, False),
        (True, "org/repo#24", True, False),
        (True, "org/repo#42", False, False),
    ],
    ids=["open", "unreadable", "legacy-result", "other-issue", "legacy-workflow"],
)
async def test_no_change_completion_blocker_survives_fail_fast(
    mock_run_workflow: MoonMindRunWorkflow, monkeypatch: pytest.MonkeyPatch,
    confirmed: bool | None, issue_ref: str, patched: bool, expect_hold: bool,
) -> None:
    from tests.unit.workflows.temporal.workflows.test_run_deterministic_tool_refs_973 import (
        _tool_definition_payload,
    )

    subject = mock_run_workflow
    subject._trusted_issue_context = {
        "trustedSource": "moonmind.github.get_issue",
        "issue": {"repository": "org/repo", "number": 42},
        "issueClaimLease": {
            "owner": "default/wf-auto-publish", "attemptId": "att-a5dff863c1b5-9dd5",
            "repository": "org/repo", "issueNumber": 42,
        },
    }
    name = "github.update_issue_status"
    requirement = "Prerequisite org/repo#7 must be satisfied before completion."
    monkeypatch.setattr(subject, "_record_step_execution_manifest", AsyncMock())

    async def execute(activity_type, payload, **kwargs):
        if activity_type == "artifact.read":
            if _normalize_payload(payload)["artifact_ref"] == "art:sha256:456":
                return json.dumps({"skills": [_tool_definition_payload(name)]}).encode()
            return _mock_plan_payload([{
                "id": "finish", "tool": {"type": "skill", "name": name},
                "inputs": {"repository": "org/repo", "issueNumber": 42, "mode": "finalize_after_pr_or_done"},
            }])
        assert activity_type == "mm.tool.execute"
        return {"status": "FAILED", "outputs": {
            "decision": "blocked", "reasonCode": "completion_prerequisite_pending",
            "issueRef": issue_ref, "summary": "Declared prerequisites prevent issue completion.",
            "remainingRequirements": [requirement] if confirmed else ["Prerequisite evidence unavailable."],
            **({"blockedPrerequisite": confirmed} if confirmed is not None else {}),
        }}

    monkeypatch.setattr(run_workflow_module.workflow, "execute_activity", execute)
    enabled = {
        run_workflow_module.RUN_FAILED_RESULT_BLOCKER_PATCH,
        run_workflow_module.RUN_FAIL_FAST_STEP_FAILURE_SUMMARY_PATCH,
    }
    if patched:
        enabled.add("run-completion-prerequisite-hold-v1")
    monkeypatch.setattr(run_workflow_module.workflow, "patched", enabled.__contains__)
    with pytest.raises(ValueError, match="Declared prerequisites"):
        await subject._run_execution_stage(parameters={}, plan_ref="plan")
    calls = []
    summary = await _finalize_and_capture_summary(
        monkeypatch, subject, parameters={"publishMode": "none"}, status="failed",
        error="Declared prerequisites prevent issue completion.", captured_activities=calls,
    )
    if not expect_hold:
        assert not calls
        return
    assert len(calls) == 1
    activity, intent = calls[0]
    assert activity == "github_issue.finalize_failed_attempt"
    assert intent["terminalIntent"] is True and intent["executionEvent"] == "blocked"
    assert intent["remainingRequirements"] == [requirement]
    assert intent["attemptId"] == "att-a5dff863c1b5-9dd5"
    assert summary["publishContext"]["objectiveOutcome"] == "verification_blocked"


@pytest.mark.asyncio
async def test_unavailable_assessment_records_original_blocker_before_fail_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject = MoonMindRunWorkflow()
    subject._trusted_issue_context = subject._trusted_previous_outputs_context(
        {
            "trustedSource": "moonmind.github.get_issue",
            "issue": {"repository": "MoonLadderStudios/Tactics", "number": 2741},
            "issueClaimLease": {
                "owner": "default/wf-auto-publish",
                "attemptId": "att-a5dff863c1b5-9dd5",
                "repository": "moonladderstudios/tactics",
                "issueNumber": 2741,
            },
        }
    )
    subject._failure_diagnostic = {
        "stepTitle": "github.check_issue_blockers",
        "message": "The assessment could not be read.",
    }
    subject._record_issue_blocker_result(
        {
            "decision": "blocked",
            "assessmentArtifactRef": "art_unavailable",
            "summary": "Required assessment art_unavailable was unavailable; rerun assessment.",
        }
    )
    calls: list[tuple[str, Any]] = []
    summary = await _finalize_and_capture_summary(
        monkeypatch,
        subject,
        parameters={"publishMode": "none", "runtime": {"mode": "auto"}},
        status="failed",
        error="Assessment unavailable before implementation.",
        captured_activities=calls,
    )

    finalizers = [payload for activity, payload in calls if activity == "github_issue.finalize_failed_attempt"]
    assert len(finalizers) == 1
    assert finalizers[0]["executionEvent"] == "blocked"
    assert finalizers[0]["assessmentArtifactRef"] == "art_unavailable"
    assert "rerun assessment" in finalizers[0]["reason"]
    assert summary["publishContext"]["objectiveOutcome"] == "failed"

async def _immediate_wait_condition(
    predicate: Callable[[], bool],
    **_kwargs: Any,
) -> None:
    assert predicate() is True


_REGISTRY_SNAPSHOT_REF = "art:sha256:456"
_STAGE_ORDER_PATCHES = frozenset(
    {
        RUN_CONDITIONAL_REGISTRY_READ_PATCH,
        RUN_PLAN_ROUTED_MOONSPEC_REMEDIATION_PATCH,
        RUN_STEP_EXECUTION_NAMING_PATCH,
        RUN_STEP_EXECUTION_MANIFEST_PATCH,
        RUN_SLOT_CONTINUITY_PATCH,
    }
)


def _container_tool_node(node_id: str) -> dict[str, Any]:
    return {
        "id": node_id,
        "tool": {"type": "skill", "name": "container.run_job"},
        "inputs": {
            "idempotencyKey": f"wf-1:{node_id}:1",
            "spec": {
                "image": "python:3.12",
                "command": ["python", "-V"],
                "resources": {"cpuMillis": 100, "memoryMiB": 64},
            },
        },
    }


def _openclaw_node(node_id: str, **annotations: Any) -> dict[str, Any]:
    inputs: dict[str, Any] = {"instructions": f"Run {node_id}."}
    if annotations:
        inputs["annotations"] = dict(annotations)
    return {
        "id": node_id,
        "tool": {"type": "agent_runtime", "name": "openclaw"},
        "inputs": inputs,
    }


async def _run_stage_recording_commands(
    workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    nodes: list[dict[str, Any]],
    commands: list[tuple[str, str]],
    *,
    enabled_patches: frozenset[str] = _STAGE_ORDER_PATCHES,
) -> None:
    """Run the real execution stage, appending the commands it would record.

    Replay matches recorded commands in order. The SDK records a patch marker
    only on the first ``patched`` call for an id, so only first calls are kept.
    """

    def recording_patched(patch_id: str) -> bool:
        if ("marker", patch_id) not in commands:
            commands.append(("marker", patch_id))
        return patch_id in enabled_patches

    async def recording_execute_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        if activity_type == "artifact.read":
            artifact_ref = (
                payload.get("artifact_ref")
                if isinstance(payload, dict)
                else getattr(payload, "artifact_ref", None)
            )
            commands.append(("activity", f"artifact.read:{artifact_ref}"))
            if artifact_ref == _REGISTRY_SNAPSHOT_REF:
                return json.dumps(
                    {
                        "skills": [
                            build_container_job_tool_definition_payload(
                                name="container.run_job",
                            )
                        ]
                    }
                ).encode("utf-8")
            return _mock_plan_payload(nodes)
        commands.append(("activity", activity_type))
        if activity_type == "container_job.submit":
            return {"jobId": "container-job:" + "1" * 32, "state": "queued"}
        if activity_type == "container_job.status":
            return {
                "jobId": "container-job:" + "1" * 32,
                "state": "succeeded",
                "terminal": {"exitCode": 0},
            }
        return {"status": "COMPLETED", "outputs": {}}

    async def recording_execute_child_workflow(
        _workflow_type: str,
        _request: Any,
        **kwargs: Any,
    ) -> Any:
        commands.append(("child", str(kwargs.get("id") or "")))
        return {
            "summary": "Step completed.",
            "metadata": {"push_status": "not_requested"},
            "output_refs": [],
        }

    async def recording_step_manifest(logical_step_id: str, **kwargs: Any) -> None:
        commands.append(
            ("activity", f"step-manifest:{kwargs['phase']}:{logical_step_id}")
        )

    async def unbound_session(request: Any) -> Any:
        return request

    monkeypatch.setattr(run_workflow_module.workflow, "patched", recording_patched)
    monkeypatch.setattr(
        run_workflow_module.workflow, "execute_activity", recording_execute_activity
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        recording_execute_child_workflow,
    )
    monkeypatch.setattr(
        workflow, "_record_step_execution_manifest", recording_step_manifest
    )
    monkeypatch.setattr(
        workflow, "_maybe_bind_workflow_scoped_session", unbound_session
    )

    await workflow._run_execution_stage(
        parameters={"publishMode": "none"},
        plan_ref="plan-1",
    )


@pytest.mark.asyncio
async def test_run_execution_stage_records_patch_markers_before_the_commands_they_gate(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retained histories replay only if each marker keeps its command position."""

    mock_run_workflow._target_runtime = "codex"
    commands: list[tuple[str, str]] = []
    await _run_stage_recording_commands(
        mock_run_workflow,
        monkeypatch,
        [_container_tool_node("run-job"), _openclaw_node("implement")],
        commands,
    )

    def position(kind: str, name: str) -> int:
        return commands.index((kind, name))

    first_node_command = min(
        index
        for index, (kind, name) in enumerate(commands)
        if kind == "child"
        or name.startswith(("container_job.", "step-manifest:"))
        or name == f"artifact.read:{_REGISTRY_SNAPSHOT_REF}"
    )
    # Every run records the conditional-registry marker after the retired
    # Jules marker and before the lazy registry read a skill step triggers.
    assert (
        position("marker", "jules-bundling-v1")
        < position("marker", RUN_CONDITIONAL_REGISTRY_READ_PATCH)
        < position("activity", f"artifact.read:{_REGISTRY_SNAPSHOT_REF}")
    )
    # Plan-routed remediation is decided once for the stage, before any step.
    assert position("marker", RUN_PLAN_ROUTED_MOONSPEC_REMEDIATION_PATCH) < (
        first_node_command
    )
    assert (
        position("marker", RUN_STEP_EXECUTION_NAMING_PATCH)
        < position("marker", RUN_STEP_EXECUTION_MANIFEST_PATCH)
        < position("activity", "step-manifest:start:run-job")
    )
    assert position("marker", RUN_SLOT_CONTINUITY_PATCH) < position(
        "child", "wf-1:agent:implement"
    )
    assert mock_run_workflow._step_ledger_row_for("implement")["status"] == (
        "completed"
    )


@pytest.mark.asyncio
async def test_launch_blocked_step_still_records_slot_continuity_marker(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The marker precedes the launch-block short circuit in every history."""

    monkeypatch.setattr(
        mock_run_workflow,
        "_is_step_execution_launch_blocked",
        lambda _node_id, *, attempt: True,
    )
    commands: list[tuple[str, str]] = []

    with pytest.raises(ValueError, match="Workspace policy rejected before launch"):
        await _run_stage_recording_commands(
            mock_run_workflow,
            monkeypatch,
            [_openclaw_node("implement")],
            commands,
            enabled_patches=_STAGE_ORDER_PATCHES
            | {run_workflow_module.RUN_WORKSPACE_BLOCK_FAILURE_POLICY_PATCH},
        )

    assert ("marker", RUN_SLOT_CONTINUITY_PATCH) in commands
    assert commands.index(("marker", RUN_SLOT_CONTINUITY_PATCH)) > commands.index(
        ("activity", "step-manifest:start:implement")
    )
    assert not [name for kind, name in commands if kind == "child"]


@pytest.mark.asyncio
async def test_blocked_external_handoff_skips_the_handoff_and_later_steps(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handoff without an accepted gate is skipped, never launched or left pending."""

    commands: list[tuple[str, str]] = []
    await _run_stage_recording_commands(
        mock_run_workflow,
        monkeypatch,
        [
            _openclaw_node("implement"),
            _openclaw_node("pr-handoff", jiraOrchestrateRole="pull-request-handoff"),
            _openclaw_node("after-handoff"),
        ],
        commands,
        enabled_patches=frozenset(),
    )

    assert [name for kind, name in commands if kind == "child"] == [
        "wf-1:agent:implement"
    ]
    statuses = {
        step_id: mock_run_workflow._step_ledger_row_for(step_id)["status"]
        for step_id in ("implement", "pr-handoff", "after-handoff")
    }
    assert statuses == {
        "implement": "completed",
        "pr-handoff": "skipped",
        "after-handoff": "skipped",
    }
    assert "external handoff requires" in mock_run_workflow._plan_blocked_message


def test_run_workflow_child_task_queue_is_replay_patched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temporal_settings = run_workflow_module.settings.temporal.model_copy(
        update={"user_workflow_v2_task_queue": "mm.workflow.custom.v2"}
    )
    monkeypatch.setattr(run_workflow_module.settings, "temporal", temporal_settings)
    workflow = MoonMindRunWorkflow()

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_WORKFLOW_CHILD_TASK_QUEUE_V2_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "info",
        lambda: SimpleNamespace(task_queue="mm.workflow.user.v2"),
    )
    assert workflow._workflow_child_task_queue() == "mm.workflow.custom.v2"
    # MoonMind#3937: merge-lane descendants stay on the merge lane now that
    # the lane shares the workflow process instead of overriding settings.
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "info",
        lambda: SimpleNamespace(task_queue="mm.workflow.merge_automation"),
    )
    assert workflow._workflow_child_task_queue() == "mm.workflow.merge_automation"

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda _patch_id: False,
    )
    assert workflow._workflow_child_task_queue() == "mm.workflow"


def test_run_workflow_skill_context_includes_remediation_policy() -> None:
    workflow = MoonMindRunWorkflow()

    workflow._record_remediation_context(
        {},
        {
            "remediation": {"target": {"workflowId": "mm:target"}},
            "remediationPolicy": {"allowOpsDiagnostics": True},
        },
    )

    assert workflow._skill_remediation_context() == {
        "is_remediation_workflow": True,
        "remediation": {"target": {"workflowId": "mm:target"}},
        "remediation_policy": {"allowOpsDiagnostics": True},
    }


def test_jira_integration_parameter_is_visibility_only() -> None:
    workflow = MoonMindRunWorkflow()

    workflow._record_integration_from_parameters({"integration": "jira"})

    assert workflow._integration_label == "jira"


@pytest.fixture
def mock_run_workflow(monkeypatch: pytest.MonkeyPatch) -> MoonMindRunWorkflow:
    workflow = MoonMindRunWorkflow()
    workflow._owner_id = "owner-1"
    workflow._repo = "org/repo"
    
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "wait_condition",
        _immediate_wait_condition,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "all_handlers_finished",
        lambda: True,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "upsert_search_attributes",
        lambda _attributes: None,
    )
    monkeypatch.setattr(run_workflow_module.workflow, "now", lambda: datetime.now(timezone.utc))
    workflow_info = type(
        "WorkflowInfo",
        (),
        {"task_queue": "mm.workflow.user.v2", "namespace": "default", "workflow_id": "wf-1", "run_id": "run-1", "search_attributes": {}, "parent": None},
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", workflow_info)
    
    # Mock logger
    logger = type("Logger", (), {"info": lambda *a, **k: None, "warning": lambda *a, **k: None})
    monkeypatch.setattr(run_workflow_module.workflow, "logger", logger)

    return workflow

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retirement_patch_enabled",
    [True, False],
    ids=["new-history", "legacy-replay"],
)
async def test_run_execution_stage_skips_retired_doc_reconciliation_step(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    retirement_patch_enabled: bool,
) -> None:
    """MoonMind#4808: plans compiled before the pass was removed still drain."""

    launched: list[str] = []

    async def fake_execute_activity(
        activity_type: str,
        _payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.read"
        return _mock_plan_payload(
            [
                {
                    "id": "reconcile-docs",
                    "tool": {"type": "agent_runtime", "name": "openclaw"},
                    "inputs": {
                        "title": "Reconcile declarative docs",
                        "instructions": "Run moonspec-doc-reconcile.",
                        "annotations": {"jiraOrchestrateRole": "doc-reconciliation"},
                    },
                },
                {
                    "id": "final-status",
                    "tool": {"type": "agent_runtime", "name": "openclaw"},
                    "inputs": {"instructions": "Finalize status."},
                },
            ]
        )

    async def fake_execute_child_workflow(
        _workflow_type: str,
        _request: Any,
        **kwargs: Any,
    ) -> Any:
        launched.append(str(kwargs.get("id") or ""))
        return {
            "summary": "Step completed.",
            "metadata": {"push_status": "not_requested"},
            "output_refs": [],
        }

    async def noop_step_manifest(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            retirement_patch_enabled
            and patch_id == RUN_RETIRED_DOC_RECONCILIATION_SKIP_PATCH
        ),
    )
    monkeypatch.setattr(
        mock_run_workflow,
        "_record_step_execution_manifest",
        noop_step_manifest,
    )

    await mock_run_workflow._run_execution_stage(
        parameters={"publishMode": "none"},
        plan_ref="plan-1",
    )

    reconcile_row = mock_run_workflow._step_ledger_row_for("reconcile-docs")
    final_row = mock_run_workflow._step_ledger_row_for("final-status")
    assert final_row["status"] == "completed"
    if retirement_patch_enabled:
        assert len(launched) == 1
        assert reconcile_row["status"] == "skipped"
    else:
        assert len(launched) == 2
        assert reconcile_row["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("assessment_verdict", "gate_patch_enabled", "verify_runs"),
    [
        ("FULLY_IMPLEMENTED", True, True),
        ("PARTIALLY_IMPLEMENTED", True, False),
        ("NOT_IMPLEMENTED", True, False),
        (None, True, False),
        ("PARTIALLY_IMPLEMENTED", False, True),
        ("FULLY_IMPLEMENTED", False, True),
    ],
    ids=[
        "assessed-complete",
        "partial",
        "not-implemented",
        "no-verdict",
        "legacy-replay",
        "legacy-assessed-complete",
    ],
)
async def test_run_execution_stage_gates_verify_step_on_initial_assessment(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    assessment_verdict: str | None,
    gate_patch_enabled: bool,
    verify_runs: bool,
) -> None:
    """With optional verification off, only an issue assessed as already
    implemented gets its one verification pass: the assessment alone is not
    acceptance evidence, and nothing else can close that issue."""

    launched: list[str] = []
    if assessment_verdict is not None:
        mock_run_workflow._assessment_context = {
            "assessmentVerdict": assessment_verdict,
            "assessmentArtifactRef": "art_assessment",
        }
    monkeypatch.setattr(
        mock_run_workflow, "_resolve_agent_node_skillset_ref", AsyncMock(return_value=None)
    )

    async def fake_execute_activity(
        activity_type: str,
        _payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.read"
        return _mock_plan_payload(
            [
                {
                    "id": "implement",
                    "tool": {"type": "agent_runtime", "name": "openclaw"},
                    "inputs": {
                        "instructions": "Implement the issue.",
                        "source": {"kind": "preset-derived", "presetSlug": "issue-implement-work-pr"},
                        "repositoryOperation": "write",
                        "skill": {"id": "auto"},
                    },
                },
                {
                    "id": "verify",
                    "tool": {"type": "agent_runtime", "name": "openclaw"},
                    "inputs": {
                        "title": "Verify implementation",
                        "instructions": "Verify the candidate.",
                        "selectedSkill": "moonspec-verify",
                        "annotations": {
                            "requiresAssessmentVerdict": "FULLY_IMPLEMENTED"
                        },
                    },
                },
                {
                    "id": "final-status",
                    "tool": {"type": "agent_runtime", "name": "openclaw"},
                    "inputs": {"instructions": "Finalize status."},
                },
            ]
        )

    async def fake_execute_child_workflow(
        _workflow_type: str,
        _request: Any,
        **kwargs: Any,
    ) -> Any:
        launched.append(str(kwargs.get("id") or ""))
        return {
            "summary": "Step completed.",
            "metadata": {"push_status": "not_requested"},
            "output_refs": [],
        }

    async def noop_step_manifest(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        run_workflow_module.workflow, "execute_activity", fake_execute_activity
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            gate_patch_enabled and patch_id in {
                RUN_ASSESSMENT_GATED_STEP_SKIP_PATCH,
                RUN_VERIFIED_ISSUE_NO_COMMIT_PATCH,
            }
        ),
    )
    monkeypatch.setattr(
        mock_run_workflow, "_record_step_execution_manifest", noop_step_manifest
    )

    await mock_run_workflow._run_execution_stage(
        parameters={"publishMode": "none"},
        plan_ref="plan-1",
    )

    verify_row = mock_run_workflow._step_ledger_row_for("verify")
    assert mock_run_workflow._step_ledger_row_for("final-status")["status"] == (
        "completed"
    )
    skip_implementation = gate_patch_enabled and assessment_verdict == "FULLY_IMPLEMENTED"
    assert mock_run_workflow._step_ledger_row_for("implement")["status"] == (
        "skipped" if skip_implementation else "completed"
    )
    assert len(launched) == 2 + int(verify_runs) - int(skip_implementation)
    if verify_runs:
        assert verify_row["status"] == "completed"
    else:
        assert verify_row["status"] == "skipped"
        assert "FULLY_IMPLEMENTED" in verify_row["summary"]
        assert (assessment_verdict or "no verdict") in verify_row["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,current,confirmed,verification_only",
    [
        ("github", True, True, False),
        ("github", True, True, True),
        ("github", True, True, "without-assessment-ref"),
        ("jira", True, True, False),
        ("jira", True, False, False),
        ("github", False, True, False),
        ("jira", False, True, False),
    ],
    ids=["github", "merged-verification-only", "merged-verification-without-assessment-ref", "jira", "unconfirmed-jira", "retained-github", "retained-jira"],
)
async def test_verified_issue_on_target_finishes_without_a_pr(
    mock_run_workflow, monkeypatch, unverified_publication_gate, provider, current, confirmed, verification_only,
):
    """The trusted status tool confirms landing even without a publisher step."""
    from moonmind.workflows.skills.tool_definitions import default_registry_tool_payload

    owner = mock_run_workflow
    owner._canonical_no_commit_outcome_enabled = True
    owner._assessment_context = {
        "assessmentVerdict": "FULLY_IMPLEMENTED",
        "assessmentArtifactRef": "art_assessment",
    }
    if verification_only:
        owner._assessment_context["assessmentVerdict"] = "PARTIALLY_IMPLEMENTED"
        if verification_only == "without-assessment-ref":
            owner._assessment_context.pop("assessmentArtifactRef")
            owner._publish_context["pullRequestUrl"] = "https://github.com/org/repo/pull/123"
        owner._record_trusted_issue_context({
            "trustedSource": "moonmind.github.get_issue",
            "issueRef": "org/repo#7",
            "mergedVerificationSubject": {
                "prUrl": "https://github.com/org/repo/pull/7",
                "mergeSha": "b" * 40,
                "remainingRequirements": ["Verify AC-2"],
            },
        })
    gate = unverified_publication_gate
    binding = gate["validatedRefs"]["acceptance"]
    binding["completionTarget"].update(revision="abc", contentDigest="git-tree:abc")
    binding["evidence"][1] = {"requirementId": "AC-2", "evidenceRefs": ["test:ac-2"]}
    if current and provider == "github":
        expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
        binding["freshness"]["validUntil"] = expiry.isoformat()
    if provider == "jira":
        binding["scope"]["sourceRef"] = "EX-7"
    status_tool = f"{provider}.update_issue_status"
    registry = {"tools": [default_registry_tool_payload(name=status_tool)]}
    parameters = {"publishMode": "pr", "mergeAutomation": {"enabled": True}}
    if provider == "jira":
        parameters["workflow"] = {"appliedStepTemplates": [{
            "slug": "jira-implement",
            "composition": {"includes": [
                {"slug": "issue-implement-assessment"}, {"slug": "issue-implement-work-pr"},
            ]},
        }]}
    nodes = [
        _openclaw_node("implement", issueImplementRole="issue-implementation"),
        {
            "id": "verify",
            "tool": {"type": "agent_runtime", "name": "openclaw"},
            "inputs": {
                "instructions": "Verify the issue.",
                "repositoryOperation": "read",
                "selectedSkill": "moonspec-verify",
                **({"annotations": {"requiresAssessmentVerdict": "FULLY_IMPLEMENTED"}} if verification_only else {}),
            },
        },
        _openclaw_node("publish", issueImplementRole="pull-request-handoff"),
        {
            "id": "finalize",
            "tool": {"type": "skill", "name": status_tool},
            "inputs": {
                "mode": "finalize_after_pr_or_done",
                "annotations": (
                    {"issueImplementRole": "code-review-handoff"} if provider == "github"
                    else {"jiraImplementRole": "final-transition"}
                ),
            },
        },
    ]
    calls = []

    async def activity(name, payload, **kwargs):
        if name == "github_issue.renew_claim" and verification_only:
            return {"status": "unclaimed"}
        if name == "artifact.read":
            if _normalize_payload(payload)["artifact_ref"] == _REGISTRY_SNAPSHOT_REF:
                return json.dumps(registry).encode()
            plan = json.loads(_mock_plan_payload(nodes, edges=[
                {"from": "implement", "to": "verify"},
                {"from": "verify", "to": "publish"},
                {"from": "publish", "to": "finalize"},
            ]))
            plan["metadata"]["registry_snapshot"]["digest"] = run_workflow_module.compute_registry_digest(
                skills=run_workflow_module.parse_tool_registry(registry),
            )
            return json.dumps(plan).encode()
        assert name == "mm.tool.execute"
        calls.append(name)
        previous = payload["invocation_payload"]["inputs"]["previousOutputs"]
        assert previous["moonSpecVerify"]["verdict"] == "FULLY_IMPLEMENTED"
        assert not previous.get("pullRequestUrl")
        if verification_only:
            assert previous["mergedVerificationSubject"]["mergeSha"] == "b" * 40
        if provider == "github":
            if current:
                # The live check passed before the close. The receipt can
                # arrive after that evidence's freshness window has ended.
                assert run_workflow_module.workflow.now() < expiry
                monkeypatch.setattr(run_workflow_module.workflow, "now", lambda: expiry)
            outputs = {
                "confirmedState": "closed",
                "mutationOutcome": "applied",
                "sideEffect": {
                    "operation": "github.issue.close",
                    "kind": "github",
                    "effectClass": "external_non_idempotent",
                },
            }
        else:
            outputs = {"issueKey": "EX-7", "targetStatus": "Done"}
            if confirmed:
                outputs.update(confirmedStatus={"name": "DONE ✅"}, decision="already_satisfied")
            else:
                outputs.update(decision="transitioned_unverified", summary="Readback unavailable")
        return {"status": "COMPLETED", "outputs": outputs}

    async def agent(*args, **kwargs):
        if not current and not calls:
            calls.append("implement")
            return {"summary": "No implementation needed."}
        if "verify" not in calls:
            calls.append("verify")
            summary = "Verified."
            if current and provider == "github":
                summary = "Implemented in https://github.com/org/repo/pull/123 last year."
            return {"summary": summary, "metadata": {"moonSpecVerify": gate}}
        calls.append("publish")
        return {"summary": "No new work.", "metadata": {"push_status": "no_commits"}}

    def patched(key):
        if key == RUN_VERIFIED_ISSUE_NO_COMMIT_PATCH:
            return current
        return _all_patches_except_empty_skillset(key) and key not in {
            run_workflow_module.RUN_FETCH_PROFILE_SNAPSHOTS_PATCH,
            run_workflow_module.RUN_RESILIENCE_POLICY_PATCH,
        }

    monkeypatch.setattr(run_workflow_module.workflow, "patched", patched)
    monkeypatch.setattr(run_workflow_module.workflow, "execute_activity", activity)
    monkeypatch.setattr(run_workflow_module.workflow, "execute_child_workflow", agent)
    monkeypatch.setattr(owner, "_resolve_agent_node_skillset_ref", AsyncMock(return_value=None))
    monkeypatch.setattr(owner, "_record_step_execution_manifest", AsyncMock())
    await owner._run_execution_stage(parameters=parameters, plan_ref="plan")
    status, message, failed = owner._determine_publish_completion(parameters=parameters)
    if not current:
        assert calls == ["implement", "verify", "publish", "mm.tool.execute"]
        assert failed and status == "failed"
        return
    if not confirmed:
        assert calls == ["verify", "mm.tool.execute"]
        assert failed and status == "failed"
        assert "Readback unavailable" in message
        assert owner._step_ledger_row_for("finalize")["status"] == "failed"
        assert not owner._has_no_commit_publish_evidence()
        return
    assert (status, failed) == ("no_commit", False), message
    assert calls == ["verify", "mm.tool.execute"]
    assert owner._step_ledger_row_for("implement")["status"] == "skipped"
    assert owner._step_ledger_row_for("publish")["status"] == "skipped"
    assert owner._step_ledger_row_for("finalize")["status"] == "completed"
    summary = await _finalize_and_capture_summary(monkeypatch, owner, parameters=parameters)
    assert summary["finishOutcome"]["code"] == "NO_COMMIT"
    assert summary["publish"]["status"] == "skipped"
    assert summary["publish"]["reasonCode"] == "no_commit"
    assert summary["publish"]["commitCreated"] is False
    assert summary["publish"]["prUrl"] is None
    assert summary["publish"]["branchPushed"] is False
    if provider == "github":
        assert summary["sideEffects"][0]["kind"] == "github"


@pytest.mark.parametrize(
    "case", ["candidate-only", "pushed", "existing-pr", "degraded", "missing-verification"]
)
def test_issue_pr_handoff_requires_verified_target_without_pending_publication(
    mock_run_workflow, monkeypatch, unverified_publication_gate, case,
):
    owner = mock_run_workflow
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _: True)
    owner._assessment_context = {
        "assessmentVerdict": "FULLY_IMPLEMENTED",
        "assessmentArtifactRef": "art_assessment",
    }
    gate = unverified_publication_gate
    if case != "candidate-only":
        binding = gate["validatedRefs"]["acceptance"]
        binding["completionTarget"].update(revision="abc", contentDigest="git-tree:abc")
    if case != "missing-verification":
        owner._publish_context["moonSpecGate"] = gate
    if case == "degraded":
        gate["degraded"] = True
    elif case == "pushed":
        owner._publish_context["acceptedPublishedHead"] = {"branch": "work", "headSha": "abc"}
    elif case == "existing-pr":
        owner._publish_context["pullRequestUrl"] = "https://github.com/org/repo/pull/7"
    assert owner._issue_no_commit_skip_reason(
        _openclaw_node("publish", issueImplementRole="pull-request-handoff"),
        {
            "tool": {"type": "skill", "name": "github.update_issue_status"},
            "inputs": {"mode": "finalize_after_pr_or_done"},
        },
        publish_mode="pr",
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "durable_handoff_patch_enabled",
    [True, False],
    ids=["new-history", "legacy-replay"],
)
@pytest.mark.parametrize(
    "publication_blocked",
    [False, True],
    ids=["publication-allowed", "publication-blocked"],
)
@pytest.mark.parametrize("verification_mode", ["ordinary", "repair-admitted", "legacy-fence", "verification-only"])
async def test_run_execution_stage_recovers_merge_handoff_from_publish_context(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    durable_handoff_patch_enabled: bool,
    publication_blocked: bool,
    verification_mode: str,
) -> None:
    pull_request_url = "https://github.com/org/repo/pull/3343"
    merge_gate_urls: list[str | None] = []
    mock_run_workflow._publish_status = "not_required"
    mock_run_workflow._publish_reason = "Earlier assessment produced no commits."
    mock_run_workflow._publish_context.update(
        {
            "pullRequestUrl": pull_request_url,
            "headSha": "0fa9c6613",
            "noCommitPublish": {"status": "no_commits"},
        }
    )
    if verification_mode != "ordinary":
        mock_run_workflow._trusted_issue_context = {
            "mergedVerificationSubject": {"prUrl": "https://github.com/org/repo/pull/7"},
        }
        if verification_mode == "repair-admitted":
            mock_run_workflow._publish_context["mergedVerificationRepairAdmitted"] = True
    if publication_blocked:
        mock_run_workflow._publish_context["publicationBlockedBy"] = (
            "moonspec_verify"
        )

    async def fake_execute_activity(
        activity_type: str,
        _payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.read"
        return _mock_plan_payload(
            [
                {
                    "id": "final-status",
                    "tool": {"type": "agent_runtime", "name": "openclaw"},
                    "inputs": {"instructions": "Finalize status."},
                }
            ]
        )

    async def fake_execute_child_workflow(
        _workflow_type: str,
        _request: Any,
        **_kwargs: Any,
    ) -> Any:
        return {
            "summary": "Status finalized.",
            "metadata": {"push_status": "not_requested"},
            "output_refs": [],
        }

    async def fake_merge_gate(
        *,
        parameters: dict[str, Any],
        pull_request_url: str | None,
    ) -> None:
        assert parameters["mergeAutomation"]["enabled"] is True
        merge_gate_urls.append(pull_request_url)

    async def noop_step_manifest(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            (durable_handoff_patch_enabled
             and patch_id == RUN_DURABLE_PUBLISH_CONTEXT_MERGE_HANDOFF_PATCH)
            or (verification_mode != "ordinary" and patch_id == "run-merged-verification-only-v1")
            or (verification_mode in {"repair-admitted", "verification-only"}
                and patch_id == "run-merged-verification-publication-fence-v2")
        ),
    )
    monkeypatch.setattr(
        mock_run_workflow,
        "_pr_publish_optional_for_task",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        mock_run_workflow,
        "_record_step_execution_manifest",
        noop_step_manifest,
    )
    monkeypatch.setattr(mock_run_workflow, "_maybe_start_merge_gate", fake_merge_gate)

    await mock_run_workflow._run_execution_stage(
        parameters={
            "publishMode": "pr",
            "mergeAutomation": {"enabled": True},
        },
        plan_ref="plan-1",
    )

    expected_url = (
        pull_request_url
        if durable_handoff_patch_enabled and not publication_blocked and verification_mode != "verification-only"
        else None
    )
    expected_status = "published" if expected_url else "not_required"
    assert merge_gate_urls == [expected_url]
    assert mock_run_workflow._pull_request_url == expected_url
    assert mock_run_workflow._publish_status == expected_status

@pytest.mark.asyncio
async def test_run_execution_stage_uses_user_max_attempts_for_skill_retry_policy(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, Any, dict[str, Any]]] = []

    async def fake_execute_activity(
        activity_type: str,
        payload: Any,
        **kwargs: Any,
    ) -> Any:
        captured.append((activity_type, _normalize_payload(payload), kwargs))
        if activity_type == "artifact.read":
            artifact_ref = (
                payload.get("artifact_ref")
                if isinstance(payload, dict)
                else getattr(payload, "artifact_ref", None)
            )
            if artifact_ref == "art:sha256:456":
                return json.dumps(
                    {
                        "skills": [
                            {
                                "name": "jira.check_blockers",
                                "description": "Check Jira blockers",
                                "inputs": {"schema": {"type": "object"}},
                                "outputs": {"schema": {"type": "object"}},
                                "executor": {
                                    "activity_type": "mm.tool.execute",
                                    "selector": {"mode": "by_capability"},
                                },
                                "requirements": {
                                    "capabilities": ["integration:jira"]
                                },
                                "policies": {
                                    "timeouts": {
                                        "start_to_close_seconds": 60,
                                        "schedule_to_close_seconds": 120,
                                    },
                                    "retries": {"max_attempts": 1},
                                },
                            }
                        ]
                    }
                ).encode("utf-8")
            return _mock_plan_payload(
                [
                    {
                        "id": "check-blockers",
                        "tool": {
                            "type": "skill",
                            "name": "jira.check_blockers",
                        },
                        "inputs": {
                            "targetIssueKey": "MM-866",
                            "maxAttempts": 3,
                        },
                    }
                ]
            )
        return {"status": "COMPLETED", "outputs": {}}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_STEP_RETRY_OVERRIDES_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )

    await mock_run_workflow._run_execution_stage(
        parameters={},
        plan_ref="art:sha256:plan",
    )

    tool_calls = [call for call in captured if call[0] == "mm.tool.execute"]
    assert len(tool_calls) == 1
    retry_policy = tool_calls[0][2]["retry_policy"]
    assert retry_policy.maximum_attempts == 3
    assert tool_calls[0][1]["invocation_payload"]["inputs"]["maxAttempts"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handoff_enabled", "expects_verification"),
    [(True, True), (False, False)],
)
async def test_run_execution_stage_hands_controlling_verification_to_finalizer(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    handoff_enabled: bool,
    expects_verification: bool,
) -> None:
    """Regression for workflow mm:341551dd-06d0-4c80-9563-77b12b144499."""

    mock_run_workflow._publish_context["moonSpecGate"] = {
        "logicalStepId": "verify",
        "verdict": "FULLY_IMPLEMENTED",
        "gateResultRef": "art_verify_gate",
    }
    captured: list[tuple[str, Any]] = []

    async def fake_execute_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        captured.append((activity_type, _normalize_payload(payload)))
        if activity_type == "artifact.read":
            artifact_ref = (
                payload.get("artifact_ref")
                if isinstance(payload, dict)
                else getattr(payload, "artifact_ref", None)
            )
            if artifact_ref == "art:sha256:456":
                return json.dumps(
                    {
                        "skills": [
                            {
                                "name": "github.update_issue_status",
                                "description": "Finalize a GitHub issue",
                                "inputs": {"schema": {"type": "object"}},
                                "outputs": {"schema": {"type": "object"}},
                                "executor": {
                                    "activity_type": "mm.tool.execute",
                                    "selector": {"mode": "by_capability"},
                                },
                                "requirements": {
                                    "capabilities": ["integration:github"]
                                },
                                "policies": {
                                    "timeouts": {
                                        "start_to_close_seconds": 60,
                                        "schedule_to_close_seconds": 120,
                                    },
                                    "retries": {"max_attempts": 1},
                                },
                            }
                        ]
                    }
                ).encode("utf-8")
            return _mock_plan_payload(
                [
                    {
                        "id": "finalize-issue",
                        "tool": {
                            "type": "skill",
                            "name": "github.update_issue_status",
                        },
                        "inputs": {
                            "repository": "MoonLadderStudios/MoonMind",
                            "issueNumber": 3258,
                            "mode": "finalize_after_pr_or_done",
                            "pullRequestArtifactPath": "artifacts/pr.json",
                            "verificationArtifactPath": "artifacts/verify.json",
                            "requireVerification": True,
                        },
                    }
                ]
            )
        return {"status": "COMPLETED", "outputs": {}}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            handoff_enabled
            and patch_id == RUN_MOONSPEC_GATE_PREVIOUS_OUTPUTS_HANDOFF_PATCH
        ),
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )

    await mock_run_workflow._run_execution_stage(
        parameters={},
        plan_ref="art:sha256:plan",
    )

    tool_call = next(call for call in captured if call[0] == "mm.tool.execute")
    inputs = tool_call[1]["invocation_payload"]["inputs"]
    if expects_verification:
        assert inputs["previousOutputs"]["moonSpecVerify"] == {
            "logicalStepId": "verify",
            "verdict": "FULLY_IMPLEMENTED",
            "gateResultRef": "art_verify_gate",
        }
        assert (
            inputs["previousOutputs"]["moonSpecVerifyArtifactRef"]
            == "art_verify_gate"
        )
    else:
        assert "previousOutputs" not in inputs


def test_execute_kwargs_retry_override_preserves_route_retry_policy() -> None:
    workflow = MoonMindRunWorkflow()
    route = TemporalActivityRoute(
        activity_type="mm.tool.execute",
        task_queue="mm.activity.integrations",
        fleet="integrations",
        capability_class="tools",
        timeouts=TemporalActivityTimeouts(
            start_to_close_seconds=30,
            schedule_to_close_seconds=90,
            heartbeat_timeout_seconds=10,
        ),
        retries=TemporalActivityRetries(
            max_attempts=2,
            max_interval_seconds=45,
            non_retryable_error_codes=("invalid_input",),
        ),
    )

    kwargs = workflow._execute_kwargs_for_route(route, max_attempts_override=4)

    retry_policy = kwargs["retry_policy"]
    assert retry_policy.maximum_attempts == 4
    assert retry_policy.initial_interval == timedelta(seconds=5)
    assert retry_policy.backoff_coefficient == 2.0
    assert retry_policy.maximum_interval == timedelta(seconds=45)
    assert retry_policy.non_retryable_error_types == ["invalid_input"]
    assert kwargs["heartbeat_timeout"] == timedelta(seconds=10)


@pytest.mark.asyncio
async def test_run_execution_stage_routes_generic_container_tool_to_durable_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    workflow._owner_id = "owner-1"
    workflow._repo = "org/repo"
    workflow._title = "DooD workload"
    workflow._target_runtime = "codex"
    captured: list[tuple[str, Any, dict[str, Any]]] = []

    async def fake_execute_activity(
        activity_type: str,
        payload: Any,
        **kwargs: Any,
    ) -> Any:
        captured.append((activity_type, _normalize_payload(payload), kwargs))
        if activity_type == "artifact.read":
            artifact_ref = (
                payload.get("artifact_ref")
                if isinstance(payload, dict)
                else getattr(payload, "artifact_ref", None)
            )
            if artifact_ref == "art:sha256:456":
                return json.dumps(
                    {
                        "skills": [
                            build_container_job_tool_definition_payload(
                                name="container.run_job",
                            )
                        ]
                    }
                ).encode("utf-8")
            return _mock_plan_payload(
                [
                    {
                        "id": "workload-step",
                        "tool": {
                            "type": "skill",
                            "name": "container.run_job",
                        },
                        "inputs": {
                            "idempotencyKey": "wf-1:workload-step:1",
                            "spec": {
                                "image": "python:3.12",
                                "command": ["python", "-V"],
                                "resources": {"cpuMillis": 100, "memoryMiB": 64},
                            },
                        },
                    }
                ]
            )
        if activity_type == "container_job.submit":
            return {"jobId": "container-job:" + "1" * 32, "state": "queued"}
        if activity_type == "container_job.status":
            return {
                "jobId": "container-job:" + "1" * 32,
                "state": "succeeded",
                "terminal": {"exitCode": 0},
            }
        return {"status": "COMPLETED", "outputs": {}}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )

    async def fail_if_child_workflow_starts(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("DooD skill tools must not start MoonMind.AgentRun")

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fail_if_child_workflow_starts,
    )
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "upsert_search_attributes",
        lambda _attributes: None,
    )
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "wait_condition",
        _immediate_wait_condition,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "now",
        lambda: datetime.now(timezone.utc),
    )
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
    monkeypatch.setattr(run_workflow_module.workflow, "info", workflow_info)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "logger",
        type(
            "Logger",
            (),
            {"info": lambda *a, **k: None, "warning": lambda *a, **k: None},
        ),
    )

    await workflow._run_execution_stage(parameters={}, plan_ref="art:sha256:plan")

    submit_calls = [call for call in captured if call[0] == "container_job.submit"]
    assert len(submit_calls) == 1
    request = submit_calls[0][1]["request"]
    assert request["source"] == {
        "source": "workflow",
        "workflowId": "wf-1",
        "runId": "run-1",
        "stepId": "workload-step",
    }
    assert request["spec"]["workspaceRef"] == {
        "kind": "managed_runtime",
        "runtimeId": "codex_cli",
        "agentRunId": "wf-1",
        "relativePath": "repo",
    }
    assert [call[0] for call in captured].count("container_job.status") == 1

@pytest.mark.asyncio
async def test_wait_if_paused_uses_legacy_gate_when_patch_marker_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    workflow._paused = True
    wait_calls = 0

    async def fake_wait_condition(
        predicate: Callable[[], bool],
        **_kwargs: Any,
    ) -> None:
        nonlocal wait_calls
        assert predicate() is False
        wait_calls += 1
        workflow._paused = False
        assert predicate() is True

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda _patch_id: False,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "wait_condition",
        fake_wait_condition,
    )

    await workflow._wait_if_paused_at_safe_boundary()

    assert wait_calls == 1
    assert workflow._paused is False


@pytest.mark.asyncio
async def test_run_execution_stage_honors_pause_between_managed_session_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    workflow._owner_id = "owner-1"
    child_workflow_ids: list[str] = []
    pause_wait_count = 0

    async def fake_execute_typed_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.read"
        assert getattr(payload, "artifact_ref", None) == "plan-ref"
        return _mock_plan_payload(
            [
                {
                    "id": "first",
                    "tool": {"type": "agent_runtime", "name": "codex_cli"},
                    "inputs": {"instructions": "Run the first managed step."},
                },
                {
                    "id": "second",
                    "tool": {"type": "agent_runtime", "name": "codex_cli"},
                    "inputs": {"instructions": "Run the second managed step."},
                },
            ],
            edges=[{"from": "first", "to": "second"}],
        )

    async def fake_execute_child_workflow(
        workflow_name: str,
        request: Any,
        **kwargs: Any,
    ) -> Any:
        assert workflow_name == "MoonMind.AgentRun"
        child_workflow_ids.append(str(kwargs["id"]))
        if len(child_workflow_ids) == 1:
            workflow._paused = True
        else:
            assert pause_wait_count == 1
        return {
            "summary": "Completed with status completed",
            "output_refs": [],
            "failure_class": None,
            "metadata": {"agentId": getattr(request, "agent_id", None)},
        }

    async def fake_wait_condition(
        predicate: Callable[[], bool],
        **_kwargs: Any,
    ) -> None:
        nonlocal pause_wait_count
        assert workflow._paused is True
        assert predicate() is False
        pause_wait_count += 1
        workflow._paused = False
        assert predicate() is True

    async def fake_bind_workflow_scoped_session(request: Any) -> Any:
        return request

    async def fake_execute_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if activity_type == "artifact.create":
            return ({"artifact_id": "artifact://manifest"}, {"upload_url": "unused"})
        if activity_type == "step_checkpoint.create":
            normalized = _normalize_payload(payload)
            boundary = str(normalized.get("boundary") or "unknown")
            checkpoint_id = str(
                normalized.get("idempotencyKey") or f"checkpoint:{boundary}"
            )
            workspace = normalized.get("workspace")
            workspace_kind = (
                workspace.get("kind")
                if isinstance(workspace, dict)
                else "ephemeral_workspace_ref"
            )
            return {
                "checkpointRef": f"artifact://checkpoint/{boundary}",
                "checkpointId": checkpoint_id,
                "contentType": "application/vnd.moonmind.step-execution-checkpoint+json;version=1",
                "workspaceKind": workspace_kind,
                "diagnosticRefs": [],
                "idempotencyKey": checkpoint_id,
            }
        raise AssertionError(f"unexpected activity: {activity_type}")

    async def fake_write_manifest_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if activity_type == "artifact.write_complete":
            return {"ok": True}
        return await fake_execute_typed_activity(activity_type, payload, **_kwargs)

    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-pause-boundary",
            "run_id": "run-pause-boundary",
            "search_attributes": {
                "mm_owner_type": ["user"],
                "mm_owner_id": ["owner-1"],
            },
        },
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", workflow_info)
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "upsert_search_attributes",
        lambda _attributes: None,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "now",
        lambda: datetime.now(timezone.utc),
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "logger",
        type(
            "Logger",
            (),
            {"info": lambda *a, **k: None, "warning": lambda *a, **k: None},
        ),
    )
    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_write_manifest_activity,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "wait_condition",
        fake_wait_condition,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {RUN_PAUSE_SAFE_BOUNDARIES_PATCH, "run-conditional-registry-read-v1"},
    )
    monkeypatch.setattr(
        workflow,
        "_maybe_bind_workflow_scoped_session",
        fake_bind_workflow_scoped_session,
    )

    await workflow._run_execution_stage(
        parameters={"publishMode": "none"},
        plan_ref="plan-ref",
    )

    assert child_workflow_ids == [
        "wf-pause-boundary:agent:first",
        "wf-pause-boundary:agent:second",
    ]
    assert pause_wait_count == 1
    assert workflow._paused is False
    assert workflow._waiting_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("explicit_retry_patch_enabled", "expected_child_count"),
    [(True, 2), (False, 1)],
    ids=["new-history", "previous-history"],
)
@pytest.mark.parametrize("advisory", [False, True])
@pytest.mark.parametrize("single_attempt", [False, True])
async def test_run_execution_stage_retries_typed_omnigent_turn_failure_at_child_boundary(
    monkeypatch: pytest.MonkeyPatch,
    explicit_retry_patch_enabled: bool,
    expected_child_count: int,
    advisory: bool,
    single_attempt: bool,
) -> None:
    """Exercise child mapping, retry admission, and fresh Step Execution launch.

    A Step annotated ``singleAgentAttempt`` keeps its one attempt: the same
    retryable failure ends the Step instead of launching a successor.
    """
    if single_attempt:
        expected_child_count = 1

    workflow = MoonMindRunWorkflow()
    workflow._owner_id = "owner-1"
    workflow._repo = "org/repo"
    child_requests: list[AgentExecutionRequest] = []
    child_workflow_ids: list[str] = []
    manifests: list[tuple[str, int, str | None]] = []

    async def fake_execute_typed_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.read"
        assert getattr(payload, "artifact_ref", None) == "plan-ref"
        return _mock_plan_payload(
            [
                {
                    "id": "omnigent-turn",
                    "tool": {"type": "agent_runtime", "name": "omnigent"},
                    "inputs": {
                        "instructions": "Continue the marked Omnigent turn.",
                        "runtime": {"mode": "omnigent"},
                        "annotations": {
                            "optionalReview": advisory,
                            **({"singleAgentAttempt": True} if single_attempt else {}),
                        },
                    },
                }
            ]
        )

    async def fake_execute_child_workflow(
        workflow_name: str,
        request: AgentExecutionRequest,
        **kwargs: Any,
    ) -> AgentRunResult:
        assert workflow_name == "MoonMind.AgentRun"
        child_requests.append(request)
        child_workflow_ids.append(str(kwargs["id"]))
        if len(child_requests) == 1:
            return AgentRunResult(
                summary="Marked turn never started.",
                failureClass="integration_error",
                providerErrorCode="OMNIGENT_CURRENT_TURN_NOT_STARTED",
                retryRecommendation="retry_step_execution",
            )
        return AgentRunResult(summary="Recovered on a fresh Step Execution.")

    async def fake_bind_workflow_scoped_session(
        request: AgentExecutionRequest,
    ) -> AgentExecutionRequest:
        return request

    async def fake_record_step_execution_manifest(
        logical_step_id: str,
        **kwargs: Any,
    ) -> None:
        assert logical_step_id == "omnigent-turn"
        manifests.append(
            (
                str(kwargs["phase"]),
                workflow._step_execution_for(logical_step_id) or 0,
                kwargs.get("terminal_disposition"),
            )
        )

    enabled_patches = {
        RUN_CONDITIONAL_REGISTRY_READ_PATCH,
        RUN_AGENT_RUNTIME_RETRY_CLASSIFICATION_PATCH,
        run_workflow_module.RUN_ADVISORY_ARTIFACT_REVIEW_PATCH,
        run_workflow_module.RUN_SINGLE_AGENT_ATTEMPT_PATCH,
    }
    if explicit_retry_patch_enabled:
        enabled_patches.add(RUN_EXPLICIT_STEP_RETRY_RECOMMENDATION_PATCH)

    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-omnigent-retry-boundary",
            "run_id": "run-omnigent-retry-boundary",
            "search_attributes": {},
        },
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", workflow_info)
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "upsert_search_attributes",
        lambda _attributes: None,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "now",
        lambda: datetime.now(timezone.utc),
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "logger",
        type(
            "Logger",
            (),
            {"info": lambda *a, **k: None, "warning": lambda *a, **k: None},
        ),
    )
    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_execute_typed_activity,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id in enabled_patches,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "wait_condition",
        _immediate_wait_condition,
    )
    monkeypatch.setattr(
        workflow,
        "_maybe_bind_workflow_scoped_session",
        fake_bind_workflow_scoped_session,
    )
    monkeypatch.setattr(
        workflow,
        "_record_step_execution_manifest",
        fake_record_step_execution_manifest,
    )

    if explicit_retry_patch_enabled and not single_attempt:
        await workflow._run_execution_stage(
            parameters={"publishMode": "none"},
            plan_ref="plan-ref",
        )
    else:
        with pytest.raises(
            ValueError,
            match="OMNIGENT_CURRENT_TURN_NOT_STARTED",
        ) as failed:
            await workflow._run_execution_stage(
                parameters={"publishMode": "none"},
                plan_ref="plan-ref",
            )
        retry_was_admitted = explicit_retry_patch_enabled
        assert ("allows one agent attempt" in str(failed.value)) is (
            single_attempt and retry_was_admitted
        )

    assert len(child_requests) == expected_child_count
    assert [
        request.step_execution.execution_ordinal
        for request in child_requests
        if request.step_execution is not None
    ] == list(range(1, expected_child_count + 1))
    assert child_workflow_ids[0] == (
        "wf-omnigent-retry-boundary:agent:omnigent-turn"
    )
    if explicit_retry_patch_enabled and not single_attempt:
        assert child_workflow_ids[1].endswith(":attempt2:retry1")
        assert child_requests[0].idempotency_key != child_requests[1].idempotency_key
        assert child_requests[1].step_execution is not None
        assert child_requests[1].step_execution.reason == "runtime_recovered"
        assert ("terminal", 1, "retryable") in manifests
    else:
        assert all(disposition != "retryable" for _, _, disposition in manifests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved_archive", "interruptions", "prior_restore"),
    [
        (True, 1, False),
        (False, 1, False),
        (True, 1, True),
        (True, 2, False),
    ],
    ids=[
        "restores-saved-archive",
        "restarts-from-admitted-inputs",
        "prefers-interrupted-save-over-prior-restore",
        "keeps-inherited-save-across-second-interruption",
    ],
)
async def test_run_execution_stage_carries_interrupted_omnigent_workspace_to_successor(
    monkeypatch: pytest.MonkeyPatch,
    saved_archive: bool,
    interruptions: int,
    prior_restore: bool,
) -> None:
    """A host-loss successor resumes the verified save or restarts honestly."""

    workflow = MoonMindRunWorkflow()
    workflow._owner_id = "owner-1"
    workflow._repo = "org/repo"
    child_requests: list[AgentExecutionRequest] = []
    start_workspaces: dict[int, dict[str, Any]] = {}
    # ``workspace.capture_checkpoint`` records compact artifact ids, exactly as
    # the after-execution evidence stores them; the successor needs a ref.
    archive_id = "art_01INTERRUPTEDSTEPARCHIVE00"
    archive_ref = "artifact://" + archive_id
    prior_restore_ref = "artifact://checkpoints/prior-verified-head"

    async def fake_execute_typed_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.read"
        return _mock_plan_payload(
            [
                {
                    "id": "omnigent-turn",
                    "tool": {"type": "agent_runtime", "name": "omnigent"},
                    "inputs": {
                        "instructions": "Implement the change.",
                        "runtime": {"mode": "omnigent"},
                    },
                }
            ]
        )

    async def fake_execute_child_workflow(
        workflow_name: str,
        request: AgentExecutionRequest,
        **_kwargs: Any,
    ) -> AgentRunResult:
        child_requests.append(request)
        attempt = workflow._step_execution_for("omnigent-turn") or 0
        start_workspaces[attempt] = workflow._step_execution_workspace(
            "omnigent-turn",
            attempt=attempt,
            source_execution_ordinal=None,
        )
        if len(child_requests) <= interruptions:
            return AgentRunResult(
                summary="Omnigent session host was replaced.",
                failureClass="integration_error",
                providerErrorCode="OMNIGENT_SESSION_HOST_LOST",
                retryRecommendation="retry_step_execution",
            )
        return AgentRunResult(summary="Completed on the successor attempt.")

    async def fake_bind_workflow_scoped_session(
        request: AgentExecutionRequest,
    ) -> AgentExecutionRequest:
        return request

    def fake_publication_checkpoint_restore_ref(**_kwargs: Any) -> str | None:
        # An earlier trusted restore (for example a remediation or publication
        # head) that predates the interrupted attempt's own verified save.
        return prior_restore_ref if prior_restore else None

    async def fake_record_canonical_step_checkpoint(
        logical_step_id: str,
        *,
        boundary: str,
        **_kwargs: Any,
    ) -> str | None:
        # The predecessor's after-execution capture archives its real
        # workspace bytes; a dead host yields no capture at all.
        if boundary != "after_execution" or not saved_archive:
            return None
        if (workflow._step_execution_for(logical_step_id) or 0) != 1:
            return None
        checkpoint_ref = "artifact://checkpoints/interrupted-step-manifest"
        workflow._step_checkpoint_refs[logical_step_id] = checkpoint_ref
        workflow._step_checkpoint_workspace_evidence_by_boundary.setdefault(
            logical_step_id, {}
        )["after_execution"] = {
            "checkpointRef": checkpoint_ref,
            "workspaceKind": "worktree_archive",
            "workspaceDigest": "sha256:" + "a" * 64,
            "workspaceIdentityDigest": "sha256:" + "b" * 64,
            "checkpointManifestRef": "art_01INTERRUPTEDSTEPMANIFEST0",
            "workspaceArchiveRef": archive_id,
        }
        return checkpoint_ref

    async def fake_record_step_execution_manifest(
        _logical_step_id: str,
        **_kwargs: Any,
    ) -> None:
        return None

    enabled_patches = {
        RUN_CONDITIONAL_REGISTRY_READ_PATCH,
        RUN_AGENT_RUNTIME_RETRY_CLASSIFICATION_PATCH,
        RUN_EXPLICIT_STEP_RETRY_RECOMMENDATION_PATCH,
        RUN_OMNIGENT_INTERRUPTED_STEP_WORKSPACE_PATCH,
        RUN_OMNIGENT_PUBLICATION_CHECKPOINT_RESTORE_PATCH,
    }
    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-omnigent-host-replaced",
            "run_id": "run-omnigent-host-replaced",
            "search_attributes": {},
        },
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", workflow_info)
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "upsert_search_attributes",
        lambda _attributes: None,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "now",
        lambda: datetime.now(timezone.utc),
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "logger",
        type(
            "Logger",
            (),
            {"info": lambda *a, **k: None, "warning": lambda *a, **k: None},
        ),
    )
    monkeypatch.setattr(
        run_workflow_module, "execute_typed_activity", fake_execute_typed_activity
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id in enabled_patches,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow, "wait_condition", _immediate_wait_condition
    )
    monkeypatch.setattr(
        workflow,
        "_maybe_bind_workflow_scoped_session",
        fake_bind_workflow_scoped_session,
    )
    monkeypatch.setattr(
        workflow,
        "_record_canonical_step_checkpoint",
        fake_record_canonical_step_checkpoint,
    )
    monkeypatch.setattr(
        workflow,
        "_record_step_execution_manifest",
        fake_record_step_execution_manifest,
    )
    monkeypatch.setattr(
        workflow,
        "_omnigent_publication_checkpoint_restore_ref",
        fake_publication_checkpoint_restore_ref,
    )

    await workflow._run_execution_stage(
        parameters={"publishMode": "none"},
        plan_ref="plan-ref",
    )

    assert len(child_requests) == interruptions + 1
    predecessor, successor = child_requests[0], child_requests[-1]
    assert successor.step_execution is not None
    assert successor.step_execution.execution_ordinal == interruptions + 1
    assert successor.step_execution.reason == "runtime_recovered"
    expected_predecessor_ref = prior_restore_ref if prior_restore else None
    assert (predecessor.workspace_spec or {}).get(
        "workspaceCheckpointRestoreRef"
    ) == expected_predecessor_ref
    successor_workspace = start_workspaces[interruptions + 1]
    assert successor_workspace["evidenceAccepted"] is True
    if saved_archive:
        assert (successor.workspace_spec or {}).get(
            "workspaceCheckpointRestoreRef"
        ) == archive_ref
        assert successor_workspace["policy"] == "continue_from_previous_execution"
        assert "restartLimitation" not in successor_workspace
    else:
        assert "workspaceCheckpointRestoreRef" not in (successor.workspace_spec or {})
        assert successor_workspace["policy"] == "fresh_branch_from_source"
        assert successor_workspace["restartLimitation"] == (
            "no_verified_workspace_checkpoint"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interrupted_seconds", "expected_child_count"),
    [(1800, 2), (7200, 1)],
    ids=["successor-gets-remaining-budget", "exhausted-budget-starts-no-successor"],
)
async def test_run_execution_stage_preserves_step_deadline_across_interruptions(
    monkeypatch: pytest.MonkeyPatch,
    interrupted_seconds: int,
    expected_child_count: int,
) -> None:
    """Repeated host replacement cannot reset the Step's hard ceiling."""

    workflow = MoonMindRunWorkflow()
    workflow._owner_id = "owner-1"
    workflow._repo = "org/repo"
    child_requests: list[AgentExecutionRequest] = []
    clock = {"now": datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)}

    async def fake_execute_typed_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> Any:
        assert activity_type == "artifact.read"
        return _mock_plan_payload(
            [
                {
                    "id": "omnigent-turn",
                    "tool": {"type": "agent_runtime", "name": "omnigent"},
                    "inputs": {
                        "instructions": "Implement the change.",
                        "runtime": {"mode": "omnigent"},
                        "timeoutPolicy": {
                            "timeout_seconds": 3600,
                            "max_timeout_seconds": 7200,
                        },
                    },
                }
            ]
        )

    async def fake_execute_child_workflow(
        workflow_name: str,
        request: AgentExecutionRequest,
        **_kwargs: Any,
    ) -> AgentRunResult:
        child_requests.append(request)
        if len(child_requests) == 1:
            clock["now"] += timedelta(seconds=interrupted_seconds)
            return AgentRunResult(
                summary="Omnigent session host was replaced.",
                failureClass="integration_error",
                providerErrorCode="OMNIGENT_SESSION_HOST_LOST",
                retryRecommendation="retry_step_execution",
            )
        return AgentRunResult(summary="Completed on the successor attempt.")

    async def fake_bind_workflow_scoped_session(
        request: AgentExecutionRequest,
    ) -> AgentExecutionRequest:
        return request

    async def fake_record_step_execution_manifest(
        _logical_step_id: str,
        **_kwargs: Any,
    ) -> None:
        return None

    enabled_patches = {
        RUN_CONDITIONAL_REGISTRY_READ_PATCH,
        RUN_AGENT_RUNTIME_RETRY_CLASSIFICATION_PATCH,
        RUN_EXPLICIT_STEP_RETRY_RECOMMENDATION_PATCH,
        RUN_INTERRUPTED_STEP_DEADLINE_PATCH,
    }
    workflow_info = type(
        "WorkflowInfo",
        (),
        {
            "task_queue": "mm.workflow.user.v2",
            "namespace": "default",
            "workflow_id": "wf-omnigent-deadline",
            "run_id": "run-omnigent-deadline",
            "search_attributes": {},
        },
    )
    monkeypatch.setattr(run_workflow_module.workflow, "info", workflow_info)
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "upsert_search_attributes",
        lambda _attributes: None,
    )

    def advancing_now() -> datetime:
        clock["now"] += timedelta(microseconds=1)
        return clock["now"]

    monkeypatch.setattr(run_workflow_module.workflow, "now", advancing_now)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "logger",
        type(
            "Logger",
            (),
            {"info": lambda *a, **k: None, "warning": lambda *a, **k: None},
        ),
    )
    monkeypatch.setattr(
        run_workflow_module, "execute_typed_activity", fake_execute_typed_activity
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id in enabled_patches,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow, "wait_condition", _immediate_wait_condition
    )
    monkeypatch.setattr(
        workflow,
        "_maybe_bind_workflow_scoped_session",
        fake_bind_workflow_scoped_session,
    )
    monkeypatch.setattr(
        workflow,
        "_record_step_execution_manifest",
        fake_record_step_execution_manifest,
    )

    if expected_child_count == 2:
        await workflow._run_execution_stage(
            parameters={"publishMode": "none"},
            plan_ref="plan-ref",
        )
    else:
        with pytest.raises(ValueError, match="execution budget"):
            await workflow._run_execution_stage(
                parameters={"publishMode": "none"},
                plan_ref="plan-ref",
            )

    assert len(child_requests) == expected_child_count
    assert child_requests[0].timeout_policy == {
        "timeout_seconds": 3600,
        "max_timeout_seconds": 7200,
    }
    if expected_child_count == 2:
        successor_policy = child_requests[1].timeout_policy
        # Interrupted wall-clock time is consumed, never refunded.
        assert (
            7200 - interrupted_seconds - 1
            <= successor_policy["max_timeout_seconds"]
            <= 7200 - interrupted_seconds
        )
        assert successor_policy["timeout_seconds"] == 3600
        assert successor_policy["progress_stall_seconds"] <= 3600


def test_determine_publish_completion_fails_for_no_commit_pr_publish(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    execution_result = {
        "outputs": {
            "push_status": "no_commits",
            "push_branch": "feature/no-op",
            "push_base_ref": "origin/main",
            "push_commit_count": 0,
            "operator_summary": "Files edited in this run: none.",
        }
    }
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result=execution_result,
    )
    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result=execution_result,
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "pr"}
    )

    assert status == "failed"
    assert "no publishable diff was produced" in message
    assert "feature/no-op" in message
    assert "origin/main" in message
    assert "has no commits ahead of origin/main" in message
    assert "0 commits ahead" not in message
    assert "Files edited in this run: none." in message
    assert publish_failure is True

def test_jira_implement_no_commit_pr_handoff_is_not_required(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    execution_result = {
        "outputs": {
            "push_status": "no_commits",
            "push_branch": "feature/no-op",
            "push_base_ref": "origin/main",
            "push_commit_count": 0,
            "operator_summary": "MM-675 was already implemented.",
        }
    }
    parameters = {
        "publishMode": "pr",
        "task": {
            "appliedStepTemplates": [
                {"slug": "jira-implement", "version": "1.0.0"},
            ],
        },
    }

    mock_run_workflow._record_execution_context(
        node_id="step-7",
        execution_result=execution_result,
    )
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result=execution_result,
    )
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters=parameters
    )

    assert mock_run_workflow._publish_status == "not_required"
    assert status == "no_commit"
    assert "No pull request was required" in message
    assert (
        "issue implementation workflow completed without repository changes" in message
    )
    assert "MM-675 was already implemented" in message
    assert "no publishable diff was produced" not in message
    assert publish_failure is False


def test_jira_implement_no_commit_pr_handoff_without_agent_report_is_explicit(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    execution_result = {
        "outputs": {
            "push_status": "no_commits",
            "push_branch": "feature/no-op",
            "push_base_ref": "origin/main",
            "push_commit_count": 0,
        }
    }
    parameters = {
        "publishMode": "pr",
        "task": {
            "appliedStepTemplates": [
                {"slug": "jira-implement", "version": "1.0.0"},
            ],
        },
    }

    mock_run_workflow._record_execution_context(
        node_id="step-7",
        execution_result=execution_result,
    )
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result=execution_result,
    )
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters=parameters
    )

    assert mock_run_workflow._publish_status == "not_required"
    assert status == "no_commit"
    assert "No pull request was required" in message
    assert (
        "issue implementation workflow completed without repository changes" in message
    )
    assert (
        "no structured agent report confirmed whether the issue was "
        "already implemented"
    ) in message
    assert publish_failure is False


@pytest.mark.asyncio
async def test_github_issue_implement_no_commit_closure_finalizes_as_no_commit(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    parameters = {
        "publishMode": "pr",
        "workflow": {
            "tool": {"type": "skill", "name": "auto"},
            "skill": {"name": "auto"},
            "appliedStepTemplates": [
                {"slug": "github-issue-implement", "version": "1.0.0"},
            ],
        },
    }
    no_commit_result = {
        "outputs": {
            "push_status": "no_commits",
            "push_branch": "feature/no-op",
            "push_base_ref": "origin/main",
            "push_commit_count": 0,
            "operator_summary": "GitHub issue #3144 was already implemented.",
        }
    }
    mock_run_workflow._record_execution_context(
        node_id="create-pull-request",
        execution_result=no_commit_result,
    )
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result=no_commit_result,
    )
    mock_run_workflow._record_execution_context(
        node_id="finalize-github-issue",
        execution_result={
            "outputs": {
                "summary": (
                    "Updated GitHub issue MoonLadderStudios/MoonMind#3144 "
                    "with mode done."
                ),
                "sideEffect": {
                    "effectClass": "external_non_idempotent",
                    "kind": "github",
                    "operation": "github.issue.close",
                    "target": (
                        "https://github.com/MoonLadderStudios/MoonMind/issues/3144"
                    ),
                    "summary": "Closed GitHub issue MoonLadderStudios/MoonMind#3144.",
                },
            }
        },
    )
    mock_run_workflow._record_declared_side_effect(
        logical_step_id="finalize-github-issue",
        outputs={
            "sideEffect": {
                "effectClass": "external_non_idempotent",
                "kind": "github",
                "operation": "github.issue.close",
                "target": "https://github.com/MoonLadderStudios/MoonMind/issues/3144",
                "summary": "Closed GitHub issue MoonLadderStudios/MoonMind#3144.",
            }
        },
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters=parameters
    )
    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters=parameters,
    )

    assert mock_run_workflow._publish_status == "not_required"
    assert status == "no_commit"
    assert "No pull request was required" in message
    assert "Jira" not in message
    assert publish_failure is False
    assert summary["finishOutcome"]["code"] == "NO_COMMIT"
    assert summary["publish"]["status"] == "skipped"
    assert summary["publish"]["reasonCode"] == "no_commit"
    assert summary["publish"]["commitCreated"] is False
    assert summary["publish"]["branchPushed"] is False
    assert summary["publish"]["prUrl"] is None
    assert summary["sideEffects"] == [
        {
            "kind": "github",
            "status": "completed",
            "summary": "Closed GitHub issue MoonLadderStudios/MoonMind#3144.",
        }
    ]


def test_github_issue_search_and_implement_no_commit_finalizes_as_no_commit(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """Search-and-implement shares the implement no-commit outcome.

    Regression for mm:2898e272-c0ac-4eba-b546-056e3f4a4986-2026-09-11T16:25:00Z:
    a FULLY_IMPLEMENTED assessment with no repository changes correctly
    produces ``push_status=no_commits`` on branch ``main``. The run must
    finalize as ``no_commit`` (issue already implemented, Done side effect
    preserved), not fail with "no publishable diff was produced".
    """

    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    mock_run_workflow._canonical_no_commit_search_preset_enabled = True
    parameters = {
        "publishMode": "pr",
        "workflow": {
            "tool": {"type": "skill", "name": "auto"},
            "skill": {"name": "auto"},
            "appliedStepTemplates": [
                {"slug": "github-issue-search-and-implement", "version": "1.0.0"},
            ],
        },
    }
    no_commit_result = {
        "outputs": {
            "push_status": "no_commits",
            "push_branch": "main",
            "push_base_ref": "main",
            "push_commit_count": 0,
            "operator_summary": "GitHub issue #4175 was already implemented.",
        }
    }
    mock_run_workflow._record_execution_context(
        node_id="create-pull-request",
        execution_result=no_commit_result,
    )
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result=no_commit_result,
    )

    assert mock_run_workflow._publish_status == "not_required"
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters=parameters
    )

    assert status == "no_commit"
    assert "No pull request was required" in message
    assert "no publishable diff was produced" not in message
    assert publish_failure is False


def test_github_issue_search_and_implement_no_commit_keeps_legacy_failed_path(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """Pre-patch search histories replay to their recorded failure.

    Old `github-issue-search-and-implement` runs without
    `run-canonical-no-commit-search-preset-v1` keep `skipped`/failed for
    `push_status=no_commits` so replay stays deterministic.
    """

    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    mock_run_workflow._canonical_no_commit_search_preset_enabled = False
    parameters = {
        "publishMode": "pr",
        "workflow": {
            "appliedStepTemplates": [
                {"slug": "github-issue-search-and-implement", "version": "1.0.0"},
            ],
        },
    }

    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result={"outputs": {"push_status": "no_commits"}},
    )

    assert mock_run_workflow._publish_status == "skipped"
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters=parameters
    )
    assert status == "failed"
    assert "no publishable diff was produced" in message
    assert publish_failure is True


@pytest.mark.asyncio
async def test_already_implemented_no_commit_pr_handoff_completes_jira_done(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activity_calls: list[dict[str, Any]] = []

    async def fake_execute_activity(
        activity_type: str,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        activity_calls.append({"activityType": activity_type, "payload": payload})
        return {
            "status": "succeeded",
            "required": True,
            "issueKey": "MM-675",
            "issueKeySource": "explicit_post_merge",
            "alreadyDone": False,
            "transitioned": True,
            "transitionId": "41",
            "transitionName": "Done",
            "toStatusName": "Done",
            "toStatusCategory": "done",
        }

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_ALREADY_IMPLEMENTED_JIRA_COMPLETION_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    mock_run_workflow._publish_status = "not_required"
    mock_run_workflow._publish_reason = (
        "No pull request was required because this Jira-oriented workflow completed "
        "without repository changes. final agent report: MM-675 was already implemented."
    )
    mock_run_workflow._publish_context["noCommitPublish"] = {"status": "no_commits"}
    expected_evidence = mock_run_workflow._publish_reason[:700]

    await mock_run_workflow._complete_already_implemented_jira_if_needed(
        parameters={
            "publishMode": "pr",
            "task": {
                "instructions": "Complete Jira issue MM-675.",
                "appliedStepTemplates": [
                    {"slug": "jira-implement", "version": "1.0.0"},
                ],
            },
        }
    )

    assert activity_calls == [
        {
            "activityType": "merge_automation.complete_post_merge_jira",
            "payload": {
                "parentWorkflowId": "wf-1",
                "parentRunId": "run-1",
                "resolverDisposition": "already_implemented_no_commit",
                "jiraIssueKey": "MM-675",
                "postMergeJira": {
                    "enabled": True,
                    "required": True,
                    "issueKey": "MM-675",
                    "strategy": "done_category",
                },
                "candidateContext": {
                    "taskOriginIssueKey": "MM-675",
                    "taskMetadataIssueKey": "MM-675",
                    "publishContextIssueKey": "MM-675",
                    "alreadyImplementedEvidence": expected_evidence,
                },
            },
        }
    ]
    assert mock_run_workflow._publish_context[
        "alreadyImplementedJiraCompletion"
    ] == {
        "status": "succeeded",
        "required": True,
        "issueKey": "MM-675",
        "issueKeySource": "explicit_post_merge",
        "alreadyDone": False,
        "transitioned": True,
        "transitionId": "41",
        "transitionName": "Done",
        "toStatusName": "Done",
        "toStatusCategory": "done",
    }
    assert "Jira issue MM-675 was moved to Done." in str(
        mock_run_workflow._publish_reason
    )


def test_no_commit_publish_evidence_accepts_legacy_context_key(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._publish_context["noChangePublish"] = {"status": "no_commits"}

    assert mock_run_workflow._has_no_commit_publish_evidence() is True


@pytest.mark.asyncio
async def test_already_implemented_jira_completion_requires_no_change_signal(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activity_calls: list[dict[str, Any]] = []

    async def fake_execute_activity(
        activity_type: str,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        activity_calls.append({"activityType": activity_type, "payload": payload})
        return {"status": "succeeded"}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_ALREADY_IMPLEMENTED_JIRA_COMPLETION_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    mock_run_workflow._publish_status = "not_required"
    mock_run_workflow._publish_reason = "MM-675 was already implemented."

    await mock_run_workflow._complete_already_implemented_jira_if_needed(
        parameters={
            "publishMode": "pr",
            "task": {
                "instructions": "Complete Jira issue MM-675.",
                "appliedStepTemplates": [
                    {"slug": "jira-implement", "version": "1.0.0"},
                ],
            },
        }
    )

    assert activity_calls == []


@pytest.mark.asyncio
async def test_ambiguous_no_commit_pr_handoff_does_not_complete_jira_done(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activity_calls: list[dict[str, Any]] = []

    async def fake_execute_activity(
        activity_type: str,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        activity_calls.append({"activityType": activity_type, "payload": payload})
        return {"status": "succeeded"}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_ALREADY_IMPLEMENTED_JIRA_COMPLETION_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    mock_run_workflow._publish_status = "not_required"
    mock_run_workflow._publish_reason = (
        "No pull request was required because this Jira-oriented workflow completed "
        "without repository changes. no structured agent report confirmed whether "
        "the Jira issue was already implemented."
    )
    mock_run_workflow._publish_context["noCommitPublish"] = {"status": "no_commits"}

    await mock_run_workflow._complete_already_implemented_jira_if_needed(
        parameters={
            "publishMode": "pr",
            "task": {
                "instructions": "Complete Jira issue MM-675.",
                "appliedStepTemplates": [
                    {"slug": "jira-implement", "version": "1.0.0"},
                ],
            },
        }
    )

    assert activity_calls == []
    assert "alreadyImplementedJiraCompletion" not in mock_run_workflow._publish_context


@pytest.mark.asyncio
async def test_uncertain_already_implemented_wording_does_not_complete_jira_done(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    activity_calls: list[dict[str, Any]] = []

    async def fake_execute_activity(
        activity_type: str,
        payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        activity_calls.append({"activityType": activity_type, "payload": payload})
        return {"status": "succeeded"}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_ALREADY_IMPLEMENTED_JIRA_COMPLETION_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    mock_run_workflow._publish_status = "not_required"
    mock_run_workflow._publish_reason = (
        "No pull request was required because this Jira-oriented workflow completed "
        "without repository changes. The agent could not confirm if MM-675 was "
        "already implemented."
    )
    mock_run_workflow._publish_context["noCommitPublish"] = {"status": "no_commits"}

    await mock_run_workflow._complete_already_implemented_jira_if_needed(
        parameters={
            "publishMode": "pr",
            "task": {
                "instructions": "Complete Jira issue MM-675.",
                "appliedStepTemplates": [
                    {"slug": "jira-implement", "version": "1.0.0"},
                ],
            },
        }
    )

    assert activity_calls == []
    assert "alreadyImplementedJiraCompletion" not in mock_run_workflow._publish_context


@pytest.mark.asyncio
async def test_already_implemented_jira_completion_failure_blocks_success(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute_activity(
        _activity_type: str,
        _payload: dict[str, Any],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "blocked",
            "required": True,
            "issueKey": "MM-675",
            "reason": "Expected exactly one done-category Jira transition.",
        }

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_ALREADY_IMPLEMENTED_JIRA_COMPLETION_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )
    mock_run_workflow._publish_status = "not_required"
    mock_run_workflow._publish_reason = "MM-675 was already implemented."
    mock_run_workflow._publish_context["noCommitPublish"] = {"status": "no_commits"}

    with pytest.raises(ValueError, match="Expected exactly one done-category"):
        await mock_run_workflow._complete_already_implemented_jira_if_needed(
            parameters={
                "publishMode": "pr",
                "task": {
                    "instructions": "Complete Jira issue MM-675.",
                    "appliedStepTemplates": [
                        {"slug": "jira-implement", "version": "1.0.0"},
                    ],
                },
            }
        )

def test_structured_publish_not_required_satisfies_pr_publish_mode(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    execution_result = {
        "outputs": {
            "publishOutcome": {
                "status": "not_required",
                "reason": "Jira issue already implemented; no pull request required.",
                "prRequired": False,
            },
            "operator_summary": "MM-697 was transitioned to Done.",
        }
    }

    mock_run_workflow._record_execution_context(
        node_id="step-8",
        execution_result=execution_result,
    )
    mock_run_workflow._record_publish_result(
        parameters={
            "publishMode": "pr",
            "mergeAutomation": {"enabled": True, "jiraIssueKey": "MM-697"},
        },
        execution_result=execution_result,
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={
            "publishMode": "pr",
            "mergeAutomation": {"enabled": True, "jiraIssueKey": "MM-697"},
        }
    )

    assert mock_run_workflow._publish_status == "not_required"
    assert mock_run_workflow._publish_context["mergeAutomationStatus"] == "not_applicable"
    assert status == "success"
    assert "Jira issue already implemented" in message
    assert publish_failure is False

def test_record_publish_result_preserves_validated_pr_metadata_for_downstream(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    execution_result = {
        "outputs": {
            "push_status": "pushed",
            "pullRequestUrl": "https://github.com/org/repo/pull/674",
            "prMetadata": {
                "title": "MM-674 Source PR metadata from agent semantics",
                "body": "Jira: MM-674\nSummary: Implemented.",
                "jiraIssueKey": "MM-674",
                "moonSpecPath": "specs/674-pr-metadata",
                "source": "pr_metadata.json",
            },
        }
    }

    mock_run_workflow._record_execution_context(
        node_id="step-2",
        execution_result=execution_result,
    )
    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result=execution_result,
    )

    assert mock_run_workflow._publish_context["pullRequestUrl"] == (
        "https://github.com/org/repo/pull/674"
    )
    assert mock_run_workflow._publish_context["prMetadata"] == {
        "title": "MM-674 Source PR metadata from agent semantics",
        "body": "Jira: MM-674\nSummary: Implemented.",
        "jiraIssueKey": "MM-674",
        "moonSpecPath": "specs/674-pr-metadata",
        "source": "pr_metadata.json",
    }


@pytest.mark.asyncio
async def test_auto_publish_verified_push_maps_to_published_branch_finish_outcome(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto publish finish mapping source: docs/Workflows/WorkflowPublishing.md."""

    parameters = {"publishMode": "auto"}
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result={"outputs": {"publishResult": _auto_publish_evidence()}},
    )

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters=parameters,
    )

    assert summary["finishOutcome"]["code"] == "PUBLISHED_BRANCH"
    assert summary["publish"] == {
        "mode": "auto",
        "status": "published",
        "reason": "auto publish verified push",
        "owner": "agent",
        "evidenceRequired": True,
    }
    assert summary["publishContext"]["pushed"] is True
    assert summary["publishContext"]["merged"] is False


@pytest.mark.asyncio
async def test_auto_publish_verified_merge_maps_to_published_pr_finish_outcome(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parameters = {"publishMode": "auto"}
    evidence = _auto_publish_evidence(
        action="merge",
        pushed=False,
        merged=True,
        remoteVerified=False,
        remoteBranchHead=None,
        prUrl="https://github.com/MoonLadderStudios/MoonMind/pull/1086",
    )
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result={"outputs": {"publishResult": evidence}},
    )

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters=parameters,
    )

    assert summary["finishOutcome"]["code"] == "PUBLISHED_PR"
    assert summary["publish"]["mode"] == "auto"
    assert summary["publish"]["status"] == "published"
    assert summary["publish"]["reason"] == "auto publish verified merge"
    assert summary["publish"]["owner"] == "agent"
    assert summary["publishContext"]["merged"] is True
    assert summary["publishContext"]["prUrl"] == (
        "https://github.com/MoonLadderStudios/MoonMind/pull/1086"
    )


@pytest.mark.asyncio
async def test_auto_publish_verified_merge_accepts_agent_result_metadata(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_AUTO_PUBLISH_METADATA_EVIDENCE_PATCH,
    )
    parameters = {"publishMode": "auto"}
    evidence = _auto_publish_evidence(
        skillId="pr-resolver",
        action="merge",
        pushed=False,
        merged=True,
        remoteVerified=False,
        remoteBranchHead=None,
        prUrl="https://github.com/MoonLadderStudios/MoonMind/pull/2970",
    )

    await mock_run_workflow._record_publish_result_from_execution(
        parameters=parameters,
        execution_result=AgentRunResult(metadata={"publishResult": evidence}),
    )

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters=parameters,
    )

    assert summary["finishOutcome"]["code"] == "PUBLISHED_PR"
    assert summary["publish"]["status"] == "published"
    assert summary["publish"]["reason"] == "auto publish verified merge"
    assert summary["publishContext"]["skillId"] == "pr-resolver"
    assert summary["publishContext"]["prUrl"] == (
        "https://github.com/MoonLadderStudios/MoonMind/pull/2970"
    )


@pytest.mark.asyncio
async def test_auto_publish_metadata_evidence_preserves_unpatched_replay(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parameters = {"publishMode": "auto"}
    evidence = _auto_publish_evidence(
        skillId="pr-resolver",
        action="merge",
        pushed=False,
        merged=True,
        remoteVerified=False,
        remoteBranchHead=None,
        prUrl="https://github.com/MoonLadderStudios/MoonMind/pull/2970",
    )

    await mock_run_workflow._record_publish_result_from_execution(
        parameters=parameters,
        execution_result=AgentRunResult(metadata={"publishResult": evidence}),
    )

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters=parameters,
        status="failed",
        error=mock_run_workflow._publish_reason,
    )

    assert summary["finishOutcome"] == {
        "code": "FAILED",
        "stage": "publish",
        "reason": "auto_publish_evidence_missing",
    }
    assert summary["publish"]["status"] == "failed"
    assert summary["publish"]["reason"] == "auto_publish_evidence_missing"


@pytest.mark.asyncio
async def test_auto_publish_no_op_maps_to_no_commit_not_publish_disabled(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parameters = {"publishMode": "auto"}
    evidence = _auto_publish_evidence(
        status="no_op_verified",
        action="none",
        pushed=False,
    )
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result={"outputs": {"publishResult": evidence}},
    )

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters=parameters,
    )

    assert summary["finishOutcome"]["code"] == "NO_COMMIT"
    assert summary["publish"]["mode"] == "auto"
    assert summary["publish"]["status"] == "skipped"
    assert summary["publish"]["reason"] == "auto publish no-op verified"
    assert summary["publish"]["reasonCode"] == "no_commit"
    assert summary["publish"]["owner"] == "agent"


@pytest.mark.asyncio
async def test_auto_publish_missing_evidence_maps_to_publish_stage_failure(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parameters = {"publishMode": "auto"}
    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result={"outputs": {}},
    )

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters=parameters,
        status="failed",
        error=mock_run_workflow._publish_reason,
    )

    assert summary["finishOutcome"] == {
        "code": "FAILED",
        "stage": "publish",
        "reason": "auto_publish_evidence_missing",
    }
    assert summary["publish"]["mode"] == "auto"
    assert summary["publish"]["status"] == "failed"
    assert summary["publish"]["reason"] == "auto_publish_evidence_missing"
    assert summary["publish"]["owner"] == "agent"


@pytest.mark.asyncio
async def test_auto_publish_evidence_ref_is_loaded_before_recording(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, Any]] = []

    async def fake_execute_typed_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> bytes:
        captured.append((activity_type, payload))
        assert activity_type == "artifact.read"
        assert getattr(payload, "artifact_ref", None) == "artifact://publish-result"
        return json.dumps(_auto_publish_evidence()).encode()

    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_execute_typed_activity,
    )

    await mock_run_workflow._record_publish_result_from_execution(
        parameters={"publishMode": "auto"},
        execution_result={
            "outputs": {
                "outputRefs": {"publish_result.json": "artifact://publish-result"}
            }
        },
    )

    assert captured
    assert mock_run_workflow._publish_status == "published"
    assert mock_run_workflow._publish_reason == "auto publish verified push"
    assert mock_run_workflow._publish_context["evidenceRef"] == (
        "artifact://publish-result"
    )


@pytest.mark.asyncio
async def test_pr_resolver_top_level_publish_evidence_ref_prevents_false_failure(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for merged resolver runs summarized as Finalizing execution."""

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_PR_RESOLVER_PUBLISH_EVIDENCE_REF_PATCH,
    )

    evidence = _auto_publish_evidence(
        skillId="pr-resolver",
        action="merge",
        pushed=False,
        merged=True,
        remoteVerified=False,
        remoteBranchHead=None,
        prUrl="https://github.com/MoonLadderStudios/MoonMind/pull/3199",
    )

    async def fake_execute_typed_activity(
        activity_type: str,
        payload: Any,
        **_kwargs: Any,
    ) -> bytes:
        assert activity_type == "artifact.read"
        assert getattr(payload, "artifact_ref", None) == "artifact://resolver-publish"

        return json.dumps(evidence).encode()

    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        fake_execute_typed_activity,
    )

    await mock_run_workflow._record_publish_result_from_execution(
        parameters={"publishMode": "auto"},
        execution_result={
            "publishEvidence": "artifact://resolver-publish",
            "outputRefs": {
                "prResolverResult": "artifact://resolver-result",
                "publishEvidence": "artifact://resolver-publish",
            },
            "metadata": {"mergeAutomationDisposition": "merged"},
        },
    )

    assert mock_run_workflow._publish_status == "published"
    assert mock_run_workflow._publish_reason == "auto publish verified merge"
    assert mock_run_workflow._publish_context["evidenceRef"] == (
        "artifact://resolver-publish"
    )
    assert mock_run_workflow._publish_context["merged"] is True


@pytest.mark.asyncio
async def test_pr_resolver_publish_ref_preserves_unpatched_replay(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute_activity = AsyncMock()
    monkeypatch.setattr(
        run_workflow_module,
        "execute_typed_activity",
        execute_activity,
    )

    await mock_run_workflow._record_publish_result_from_execution(
        parameters={"publishMode": "auto"},
        execution_result={"publishEvidence": "artifact://resolver-publish"},
    )

    execute_activity.assert_not_awaited()
    assert mock_run_workflow._publish_status == "failed"
    assert mock_run_workflow._publish_reason == "auto_publish_evidence_missing"


def test_auto_publish_record_keeps_loaded_evidence_ref_when_later_metadata_ref_exists(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_AUTO_PUBLISH_METADATA_EVIDENCE_PATCH,
    )
    mock_run_workflow._publish_context["autoPublishEvidence"] = (
        _auto_publish_evidence()
    )

    mock_run_workflow._record_auto_publish_result(
        {
            "outputs": {
                "outputRefs": {
                    "publish_result.json": "artifact://publish-result-first"
                }
            },
            "metadata": {
                "outputRefs": {
                    "publish_result.json": "artifact://publish-result-second"
                }
            },
        }
    )

    assert mock_run_workflow._publish_status == "published"
    assert mock_run_workflow._publish_context["evidenceRef"] == (
        "artifact://publish-result-first"
    )


def test_record_execution_context_preserves_provider_native_pr_record(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    execution_result = mock_run_workflow._map_agent_run_result(
        AgentRunResult(
            summary="Provider created PR.",
            metadata={
                "prMetadata": {
                    "title": "Generic title should not win",
                    "body": "Generic body should not win.",
                },
                "providerNativePullRequest": {
                    "url": "https://github.com/org/repo/pull/676",
                    "readinessState": "pending",
                    "headBranch": "feature/provider-native",
                    "baseBranch": "main",
                    "source": "openclaw",
                    "metadata": {
                        "title": "MM-676 Capture provider-native PR metadata",
                        "body": "Jira: MM-676\nSummary: Captured provider metadata.",
                        "provider": "openclaw",
                    },
                },
            },
        )
    )

    mock_run_workflow._record_execution_context(
        node_id="step-provider-native",
        execution_result=execution_result,
    )

    assert mock_run_workflow._publish_context["pullRequestUrl"] == (
        "https://github.com/org/repo/pull/676"
    )
    assert mock_run_workflow._publish_context["readinessState"] == "pending"
    assert mock_run_workflow._publish_context["branch"] == "feature/provider-native"
    assert mock_run_workflow._publish_context["baseRef"] == "main"
    assert mock_run_workflow._publish_context["providerNativePullRequest"] == {
        "url": "https://github.com/org/repo/pull/676",
        "readinessState": "pending",
        "headBranch": "feature/provider-native",
        "baseBranch": "main",
        "source": "openclaw",
    }
    assert mock_run_workflow._publish_context["providerNativePrMetadata"] == {
        "title": "MM-676 Capture provider-native PR metadata",
        "body": "Jira: MM-676\nSummary: Captured provider metadata.",
        "provider": "openclaw",
    }
    assert mock_run_workflow._publish_context["prMetadata"] == {
        "title": "MM-676 Capture provider-native PR metadata",
        "body": "Jira: MM-676\nSummary: Captured provider metadata.",
    }


def test_jira_implement_task_makes_pr_publish_optional(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    assert mock_run_workflow._pr_publish_optional_for_task(
        {
            "publishMode": "pr",
            "task": {
                "skills": {
                    "include": [
                        {"name": "jira-implement"},
                    ]
                }
            },
        }
    )
    # appliedStepTemplates alone must not relax PR creation for the whole run.
    assert not mock_run_workflow._pr_publish_optional_for_task(
        {
            "publishMode": "pr",
            "task": {
                "appliedStepTemplates": [
                    {"slug": "jira-implement", "version": "1.0.0"},
                ],
            },
        }
    )
    # It only relaxes the no-commit publish fallback when opted in explicitly.
    assert mock_run_workflow._pr_publish_optional_for_task(
        {
            "publishMode": "pr",
            "task": {
                "appliedStepTemplates": [
                    {"slug": "jira-implement", "version": "1.0.0"},
                ],
            },
        },
        include_applied_templates=True,
    )
    assert mock_run_workflow._pr_publish_optional_for_task(
        {
            "publishMode": "pr",
            "task": {
                "tool": {"type": "skill", "name": "auto"},
                "skill": {"name": "auto"},
                "appliedStepTemplates": [
                    {"slug": "jira-implement", "version": "1.0.0"},
                ],
            },
        },
        include_applied_templates=True,
    )
    # Templates carrying only presetSlug must also relax the no-commit fallback.
    assert mock_run_workflow._pr_publish_optional_for_task(
        {
            "publishMode": "pr",
            "task": {
                "tool": {"type": "skill", "name": "auto"},
                "skill": {"name": "auto"},
                "appliedStepTemplates": [
                    {"presetSlug": "jira-implement", "version": "1.0.0"},
                ],
            },
        },
        include_applied_templates=True,
    )
    assert mock_run_workflow._pr_publish_optional_for_task(
        {
            "publishMode": "pr",
            "task": {
                "appliedStepTemplates": [
                    {
                        "slug": "leaf",
                        "version": "1.0.0",
                        "skill": {"name": "jira-implement"},
                    },
                ],
            },
        }
    )


def test_github_issue_template_only_relaxes_pr_after_no_commit_evidence(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    parameters = {
        "publishMode": "pr",
        "workflow": {
            "tool": {"type": "skill", "name": "auto"},
            "skill": {"name": "auto"},
            "appliedStepTemplates": [
                {"slug": "github-issue-implement", "version": "1.0.0"},
            ],
        },
    }

    assert not mock_run_workflow._pr_publish_optional_for_task(
        parameters,
        include_applied_templates=True,
    )
    assert mock_run_workflow._is_canonical_no_commit_task(parameters)


def test_record_declared_side_effect_tolerates_missing_record(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    monkeypatch.setattr(
        mock_run_workflow,
        "_record_step_side_effect",
        lambda *_args, **_kwargs: None,
    )

    mock_run_workflow._record_declared_side_effect(
        logical_step_id="finalize-github-issue",
        outputs={
            "sideEffect": {
                "effectClass": "external_non_idempotent",
                "kind": "github",
                "operation": "github.issue.close",
            }
        },
    )


def test_jira_applied_template_without_composition_marks_task_jira_backed(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    assert (
        mock_run_workflow._canonical_jira_issue_key_from_parameters(
            {
                "task": {
                    "instructions": "Run Jira Implement for MM-719.",
                    "appliedStepTemplates": [
                        {"slug": "jira-implement", "version": "1.0.0"},
                    ],
                },
            }
        )
        == "MM-719"
    )


def test_plain_text_blocked_result_short_circuits_publish(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    message = mock_run_workflow._blocked_outcome_message(
        {
            "outputs": {
                "operator_summary": (
                    "## Result: BLOCKED - cannot transition Jira issue MM-675\n\n"
                    "The assessment verdict artifact is unavailable."
                )
            }
        }
    )

    assert message is not None
    assert message.startswith("Workflow blocked by plan step:")
    assert "cannot transition Jira issue MM-675" in message


def test_jira_implement_applied_template_makes_no_commit_publish_optional(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    assert mock_run_workflow._pr_publish_optional_for_task(
        {
            "publishMode": "pr",
            "task": {
                "appliedStepTemplates": [
                    {
                        "slug": "jira-implement",
                        "version": "1.0.0",
                        "composition": {"includes": []},
                    }
                ],
            },
        },
        include_applied_templates=True,
    )


def test_jira_implement_applied_template_legacy_shapes_make_pr_publish_optional(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    parameters = {
        "publishMode": "pr",
        "task": {
            "appliedStepTemplates": [
                {"presetSlug": "jira-implement", "version": "1.0.0"},
            ],
        },
    }

    assert mock_run_workflow._task_applied_template_slugs(
        parameters,
        parameters["task"],
    ) == {"jira-implement"}
    assert mock_run_workflow._pr_publish_optional_for_task(
        parameters,
        include_applied_templates=True,
    )


def test_jira_implement_applied_template_composition_includes_make_pr_publish_optional(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    parameters = {
        "publishMode": "pr",
        "task": {
            "appliedStepTemplates": [
                {
                    "slug": "parent-flow",
                    "composition": {
                        "includes": [
                            {"presetSlug": "jira-implement"},
                        ],
                    },
                }
            ],
        },
    }

    assert mock_run_workflow._task_applied_template_slugs(
        parameters,
        parameters["task"],
    ) == {"parent-flow", "jira-implement"}
    assert not mock_run_workflow._pr_publish_optional_for_task(
        parameters,
        include_applied_templates=True,
    )

    parameters["task"]["appliedStepTemplates"][0].pop("slug")
    assert mock_run_workflow._pr_publish_optional_for_task(
        parameters,
        include_applied_templates=True,
    )


def test_native_pr_branch_resolution_keeps_legacy_branch_only_replay_shape(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: False)

    head_branch, base_branch = mock_run_workflow._resolve_native_pr_branches(
        parameters={},
        agent_outputs={"push_base_branch": "trunk"},
        workspace_spec={"branch": "feature/existing"},
        last_node_inputs={},
        publish_payload={"prBaseBranch": "release"},
    )

    assert head_branch == "feature/existing"
    assert base_branch == "feature/existing"

def test_native_pr_branch_resolution_uses_patched_publish_defaults(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_patched(patch_id: str) -> bool:
        return patch_id == NATIVE_PR_BRANCH_DEFAULTS_PATCH

    monkeypatch.setattr(run_workflow_module.workflow, "patched", fake_patched)

    head_branch, base_branch = mock_run_workflow._resolve_native_pr_branches(
        parameters={},
        agent_outputs={"push_base_branch": "trunk"},
        workspace_spec={"branch": "feature/existing"},
        last_node_inputs={},
        publish_payload={"prBaseBranch": "release"},
    )

    assert head_branch == ""
    assert base_branch == "release"

def test_native_pr_branch_resolution_mm669_uses_runtime_owned_head_sources(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_patched(patch_id: str) -> bool:
        return patch_id == NATIVE_PR_BRANCH_DEFAULTS_PATCH

    monkeypatch.setattr(run_workflow_module.workflow, "patched", fake_patched)

    head_branch, base_branch = mock_run_workflow._resolve_native_pr_branches(
        parameters={"targetBranch": "legacy-top-level-head"},
        agent_outputs={},
        workspace_spec={},
        last_node_inputs={"targetBranch": "planner-generated-head"},
        publish_payload={"prBaseBranch": "main"},
    )

    assert head_branch == "planner-generated-head"
    assert base_branch == "main"

    head_branch, _ = mock_run_workflow._resolve_native_pr_branches(
        parameters={"targetBranch": "legacy-top-level-head"},
        agent_outputs={},
        workspace_spec={"targetBranch": "workspace-head"},
        last_node_inputs={"targetBranch": "planner-generated-head"},
        publish_payload={"prBaseBranch": "main"},
    )

    assert head_branch == "workspace-head"

    head_branch, _ = mock_run_workflow._resolve_native_pr_branches(
        parameters={"targetBranch": "legacy-top-level-head"},
        agent_outputs={"branch": "provider-head"},
        workspace_spec={"targetBranch": "workspace-head"},
        last_node_inputs={"targetBranch": "planner-generated-head"},
        publish_payload={"prBaseBranch": "main"},
    )

    assert head_branch == "provider-head"

def test_native_pr_push_status_gate_preserves_legacy_protected_branch_fallback(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: False)

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={
            "outputs": {
                "push_status": "protected_branch",
                "push_branch": "feature/existing",
            }
        },
    )

    assert mock_run_workflow._native_pr_push_status_blocks_creation(
        "protected_branch"
    ) is False
    assert mock_run_workflow._publish_status is None

def test_native_pr_push_status_gate_blocks_protected_branch_when_patched(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_patched(patch_id: str) -> bool:
        return patch_id == NATIVE_PR_PUSH_STATUS_GATE_PATCH

    monkeypatch.setattr(run_workflow_module.workflow, "patched", fake_patched)

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={
            "outputs": {
                "push_status": "protected_branch",
                "push_branch": "feature/existing",
            }
        },
    )

    assert mock_run_workflow._native_pr_push_status_blocks_creation(
        "protected_branch"
    ) is True
    assert mock_run_workflow._publish_status == "failed"
    assert "feature/existing" in (mock_run_workflow._publish_reason or "")

def test_native_pr_push_status_gate_blocks_unrecovered_lease_conflict(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_patched(patch_id: str) -> bool:
        return patch_id == NATIVE_PR_LEASE_CONFLICT_GATE_PATCH

    monkeypatch.setattr(run_workflow_module.workflow, "patched", fake_patched)

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={
            "outputs": {
                "push_status": "lease_conflict",
                "push_branch": "feature/existing",
                "push_error": "! [rejected] feature/existing (stale info)",
            }
        },
    )

    assert mock_run_workflow._native_pr_push_status_blocks_creation(
        "lease_conflict"
    ) is True
    assert mock_run_workflow._publish_status == "failed"
    assert "remote branch 'feature/existing' changed" in (
        mock_run_workflow._publish_reason or ""
    )

def test_native_pr_push_status_gate_blocks_scan_blocked_as_terminal(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonMind#809: a high-security scan block is terminal, not a stale-branch PR."""
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: False)

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={
            "outputs": {
                "push_status": "blocked",
                "push_branch": "feature/existing",
                "push_error": "outbound git push blocked: high security scan coverage incomplete",
            }
        },
    )

    assert mock_run_workflow._native_pr_push_status_blocks_creation("blocked") is True
    assert mock_run_workflow._publish_status == "failed"
    assert "coverage incomplete" in (mock_run_workflow._publish_reason or "")

def test_publish_failure_preservation_is_patch_gated(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._publish_status = "failed"
    mock_run_workflow._publish_reason = "first publish failure"

    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda _patch_id: False)

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={"outputs": {"push_status": "no_commits"}},
    )

    assert mock_run_workflow._publish_status == "skipped"

    mock_run_workflow._publish_status = "failed"
    mock_run_workflow._publish_reason = "first publish failure"

    def fake_patched(patch_id: str) -> bool:
        return patch_id == run_workflow_module.RUN_STOP_ON_PUBLISH_HANDOFF_FAILURE_PATCH

    monkeypatch.setattr(run_workflow_module.workflow, "patched", fake_patched)

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={"outputs": {"push_status": "no_commits"}},
    )

    assert mock_run_workflow._publish_status == "failed"
    assert mock_run_workflow._publish_reason == "first publish failure"

def test_record_execution_context_resets_last_step_fields_when_current_node_has_no_summary(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result={
            "outputs": {
                "summary": "Completed the substantive step.",
                "diagnostics_ref": "diag-1",
            }
        },
    )

    mock_run_workflow._record_execution_context(
        node_id="step-2",
        execution_result={"outputs": {}},
    )

    assert mock_run_workflow._last_step_id == "step-2"
    assert mock_run_workflow._last_step_summary is None
    assert mock_run_workflow._last_diagnostics_ref is None

def test_record_execution_context_summarizes_trusted_jira_downstream_outputs(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_execution_context(
        node_id="create-implement-tasks",
        execution_result={
            "outputs": {
                "jiraOrchestration": {
                    "status": "no_downstream_tasks",
                    "workflowStatus": "no_downstream_workflows",
                    "storyCount": 7,
                    "createdTaskCount": 0,
                    "createdWorkflowCount": 0,
                    "dependencyCount": 0,
                    "failures": [
                        {
                            "errorCode": "task_creation_failed",
                            "message": "Missing required template input 'jira_issue_key'.",
                        }
                    ],
                }
            }
        },
    )

    assert mock_run_workflow._last_step_id == "create-implement-tasks"
    assert mock_run_workflow._last_step_summary == (
        "Jira downstream workflow creation no_downstream_workflows "
        "(createdWorkflows=0; stories=7; dependencies=0; "
        "firstFailure=task_creation_failed: Missing required template input "
        "'jira_issue_key')."
    )
    assert mock_run_workflow._operator_summary == mock_run_workflow._last_step_summary


def test_trusted_jira_output_summary_omits_empty_reason_suffix() -> None:
    summary = MoonMindRunWorkflow._trusted_jira_output_summary(
        {"storyOutput": {"status": "jira_blocked", "reason": ""}}
    )

    assert summary == "Jira story output finished with status jira_blocked."


def test_trusted_output_summary_uses_github_workflow_terminology() -> None:
    issue_summary = MoonMindRunWorkflow._trusted_jira_output_summary(
        {
            "storyOutput": {
                "status": "github_created",
                "createdCount": 2,
                "eligibleStoryCount": 2,
                "storyCount": 3,
                "dependencyMode": "none",
                "dependencyCount": 0,
            }
        }
    )
    workflow_summary = MoonMindRunWorkflow._trusted_jira_output_summary(
        {
            "githubWorkflowOrchestration": {
                "status": "completed",
                "createdWorkflowCount": 2,
                "storyCount": 2,
                "dependencyCount": 1,
            }
        }
    )

    assert issue_summary == (
        "Created GitHub issues; created=2; eligible=2; stories=3; "
        "dependencyMode=none; dependencyCount=0."
    )
    assert workflow_summary == (
        "GitHub downstream workflow creation completed "
        "(createdWorkflows=2; stories=2; workflowDependencies=1)."
    )


def test_record_execution_context_scrubs_operator_summary_and_ignores_negative_commit_count(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result={
            "outputs": {
                "operator_summary": "Final report token ghp_abcdefghijklmnopqrstuvwxyz123456",
                "push_branch": "feature/no-op",
                "push_base_ref": "origin/main",
                "push_commit_count": -1,
            }
        },
    )

    assert mock_run_workflow._operator_summary is not None
    assert "[REDACTED]" in mock_run_workflow._operator_summary
    assert "ghp_" not in mock_run_workflow._operator_summary
    assert "commitCount" not in mock_run_workflow._publish_context


def test_determine_publish_completion_fails_when_pr_publish_creates_no_pr(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "pr"}
    )

    assert status == "failed"
    assert message == "publishMode 'pr' requested but no PR was created"
    assert publish_failure is True


def test_moonspec_verify_gate_blocks_pr_publish_completion(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="tpl:jira-orchestrate:1.0.0:13:verify",
        outputs={
            "verdict": "ADDITIONAL_WORK_NEEDED",
            "operator_summary": "Overview route still renders full detail sections.",
            "diagnostics_ref": "art_verify_report",
        },
    )

    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "pr"}
    )

    assert status == "failed"
    assert publish_failure is True
    assert "MoonSpec verification did not approve publication" in message
    assert "ADDITIONAL_WORK_NEEDED" in message
    assert "art_verify_report" in message
    assert mock_run_workflow._publish_status == "not_required"
    assert mock_run_workflow._publish_context["publicationBlockedBy"] == (
        "moonspec_verify"
    )


@pytest.mark.parametrize(
    "verdict",
    [
        "ADDITIONAL_WORK_NEEDED",
        "BLOCKED",
        "FAILED_UNRECOVERABLE",
        "NO_DETERMINATION",
        "ENVIRONMENT_CONTAMINATED_BY_SKILL_PROJECTION",
    ],
)
def test_accepted_verifier_control_evidence_preserves_semantic_verdict(
    mock_run_workflow: MoonMindRunWorkflow,
    verdict: str,
) -> None:
    assert mock_run_workflow._accepted_verifier_semantic_verdict(verdict) == verdict


def test_moonspec_verify_gate_detects_remaining_remediation_budget(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    ordered_nodes = [
        {
            "id": "verify-1",
            "inputs": {
                "title": "Verify remediation attempt 1 of 6",
                "selectedSkill": "moonspec-verify",
            },
        },
        {
            "id": "remediate-2",
            "annotations": {"jiraOrchestrateRole": "moonspec-remediation"},
            "skill": {"id": "moonspec-implement"},
            "inputs": {
                "title": "Remediate remaining gaps — attempt 2 of 6",
            },
        },
        {
            "id": "create-pr",
            "inputs": {
                "title": "Create pull request",
                "annotations": {"jiraOrchestrateRole": "pull-request-handoff"},
            },
        },
    ]

    assert mock_run_workflow._has_remaining_moonspec_remediation_step(
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    assert not mock_run_workflow._has_remaining_moonspec_remediation_step(
        ordered_nodes=ordered_nodes,
        current_index=1,
    )


def test_moonspec_verify_gate_ignores_remediation_steps_over_budget(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    ordered_nodes = [
        {
            "id": "verify-1",
            "inputs": {
                "title": "Verify remediation attempt 1 of 1",
                "selectedSkill": "moonspec-verify",
            },
        },
        {
            "id": "remediate-2",
            "annotations": {
                "jiraOrchestrateRole": "moonspec-remediation",
                "moonSpecRemediationAttempt": 2,
                "moonSpecRemediationMaxAttempts": 1,
            },
            "skill": {"id": "moonspec-implement"},
            "inputs": {"title": "Remediate remaining gaps — attempt 2 of 1"},
        },
    ]

    assert not mock_run_workflow._has_remaining_moonspec_remediation_step(
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    reason = mock_run_workflow._moonspec_remediation_loop_skip_reason(
        ordered_nodes[1],
        tool_name="auto",
        node_inputs=ordered_nodes[1]["inputs"],
    )
    assert reason == (
        "Skipped MoonSpec remediation loop step 2; configured maximum is 1."
    )


def test_moonspec_verify_gate_skips_loop_steps_after_passing_verdict(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    verify_node = {
        "id": "verify-remediation-2",
        "annotations": {
            "issueImplementRole": "moonspec-verification-gate",
            "moonSpecRemediationAttempt": 2,
            "moonSpecRemediationMaxAttempts": 6,
        },
        "inputs": {
            "title": "Verify remediation attempt 2 of 6",
            "selectedSkill": "moonspec-verify",
        },
    }
    mock_run_workflow._moonspec_gate_verdict = "FULLY_IMPLEMENTED"

    reason = mock_run_workflow._moonspec_remediation_loop_skip_reason(
        verify_node,
        tool_name="auto",
        node_inputs=verify_node["inputs"],
    )

    assert reason == (
        "Skipped MoonSpec remediation loop step because verification already "
        "passed with verdict FULLY_IMPLEMENTED."
    )


def test_user_workflow_initializes_one_dynamic_loop_and_materializes_one_pair(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool(),
        "verificationTool": _verification_tool(),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {
            "hardMaxAttempts": 6,
            "maxConsecutiveSemanticNoProgress": 2,
            "maxRepeatedFailureSignature": 2,
        },
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
        "continueAsNewAttemptThreshold": 3,
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )

    projection = mock_run_workflow._publish_context["remediationLoop"]
    assert projection["status"] == "initial_verification_pending"
    assert projection["attemptOrdinal"] == 0
    remediation, verification = (
        mock_run_workflow._materialize_remediation_attempt(ordinal=1)
    )
    assert remediation["annotations"]["moonSpecRemediationAttempt"] == 1
    assert verification["dependsOn"] == [remediation["id"]]


def test_materialized_loop_attempts_dispatch_on_the_selected_managed_runtime(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """A codex_cli run must not route its remediation loop to an external adapter."""

    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool("agent_runtime"),
        "verificationTool": {
            "type": "agent_runtime",
            "name": "auto",
            "inputs": {
                "selectedSkill": "moonspec-verify",
                "instructions": "Verify the remediated candidate.",
            },
        },
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )

    pair = mock_run_workflow._materialize_remediation_attempt(ordinal=1)

    for node in pair:
        assert node["tool"] == {"type": "agent_runtime", "name": "codex_cli"}
        request = mock_run_workflow._build_agent_execution_request(
            node_inputs=dict(node["inputs"]),
            node_id=str(node["id"]),
            tool_name=str(node["tool"]["name"]),
            workflow_parameters={
                "targetRuntime": "codex_cli",
                "profileId": "codex_openai_oauth",
            },
        )
        assert request.agent_id == "codex_cli"
        assert request.agent_kind == "managed"
        assert request.execution_profile_ref == "codex_openai_oauth"
        assert request.instruction_ref == node["inputs"]["instructions"]


@pytest.mark.parametrize("context_patch_enabled", [False, True])
def test_remediation_request_preserves_admitted_target_for_input_delivery(
    mock_run_workflow: MoonMindRunWorkflow, monkeypatch, context_patch_enabled
) -> None:
    remediation = {"target": {"workflowId": "mm:failed", "runId": "failed-run"}}
    mock_run_workflow._record_remediation_context({}, {"remediation": remediation})
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: context_patch_enabled
        and patch_id == "run-remediation-input-delivery-v1",
    )
    request = mock_run_workflow._build_agent_execution_request(
        node_inputs={"instructions": "Diagnose the failed run."},
        node_id="node-1",
        tool_name="omnigent",
        workflow_parameters={"targetRuntime": "omnigent"},
    )
    if context_patch_enabled:
        assert request.parameters["workflow"]["remediation"] == remediation
    else:
        assert "remediation" not in request.parameters.get("workflow", {})


@pytest.mark.parametrize("context_patch_enabled", [False, True])
def test_materialized_loop_attempts_preserve_candidate_context_in_runtime_request(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    context_patch_enabled: bool,
) -> None:
    """Exercise the controller's real nodes rather than injecting request fields."""

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    candidate = "artifact://workspace/retained-candidate"
    mock_run_workflow._remediation_loop_state = (
        mock_run_workflow._remediation_loop_state.model_copy(
            update={"workspace_head_ref": candidate}
        )
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_REMEDIATION_EXPLICIT_EVIDENCE_INPUTS_PATCH
        or (
            context_patch_enabled
            and patch_id == RUN_REMEDIATION_ATTEMPT_CONTEXT_INPUTS_PATCH
        ),
    )

    from moonmind.workflows.skills.run_projection import (
        append_remediation_attempt_context,
    )

    for node in mock_run_workflow._materialize_remediation_attempt(ordinal=1):
        request = mock_run_workflow._build_agent_execution_request(
            node_inputs=dict(node["inputs"]),
            node_annotations=node["annotations"],
            node_id=node["id"],
            tool_name=node["tool"]["name"],
            workflow_parameters={"targetRuntime": "codex_cli"},
        )
        if context_patch_enabled:
            assert request.parameters["remediationLoopId"] == (
                "issue-implementation-remediation"
            )
            assert request.parameters["remediationWorkspaceHeadRef"] == candidate
            prompt = append_remediation_attempt_context(
                request.instruction_ref, parameters=request.parameters
            )
            context = json.loads(
                prompt.split("MoonMind remediation attempt context (JSON):\n", 1)[1]
            )
            assert context == {
                "role": node["annotations"]["issueImplementRole"],
                "attempt": 1,
                "maxAttempts": 6,
                "remediationLoopId": "issue-implementation-remediation",
                "remediationWorkspaceHeadRef": candidate,
            }
        else:
            assert "remediationLoopId" not in request.parameters
            assert "remediationWorkspaceHeadRef" not in request.parameters
            assert "remediationCadence" not in (
                request.parameters.get("metadata", {}).get("moonmind", {})
            )


def test_loop_attempt_materialization_requires_a_resolved_controller_runtime(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool("agent_runtime"),
        "verificationTool": _verification_tool("agent_runtime", name="auto"),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    controller = {
        "id": "controller",
        "tool": {"type": "agent_runtime", "name": "auto"},
        "annotations": {"remediationLoop": loop},
    }

    # Initialization stays non-blocking so a loop that never remediates still
    # makes progress; the unresolved runtime is reported when a pair is admitted.
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[controller]
    )

    assert mock_run_workflow._remediation_loop_spec is not None
    with pytest.raises(ValueError, match="resolved agent runtime"):
        mock_run_workflow._materialize_remediation_attempt(ordinal=1)


@pytest.mark.asyncio
async def test_dynamic_verifier_persists_decision_and_appends_only_admitted_pair(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool(),
        "verificationTool": _verification_tool(),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_REMEDIATION_EXPLICIT_EVIDENCE_INPUTS_PATCH,
            RUN_REMEDIATION_STABLE_PROGRESS_IDENTITY_PATCH,
        },
    )
    ordered_nodes: list[dict[str, Any]] = []
    progress_signature = "sha256:" + ("a" * 64)

    admitted = await (
        mock_run_workflow._evaluate_dynamic_remediation_verification(
            ordered_nodes=ordered_nodes,
            verdict="ADDITIONAL_WORK_NEEDED",
            gate_result_ref="artifact://verification/V0",
            remaining_work_ref="artifact://remaining/R0",
            progress_signature=progress_signature,
        )
    )

    assert admitted is True
    assert len(ordered_nodes) == 2
    remediation, verification = ordered_nodes
    assert remediation["id"].endswith(":remediation:1")
    assert remediation["inputs"]["gateResultRef"] == (
        "artifact://verification/V0"
    )
    assert remediation["inputs"]["remainingWorkRef"] == (
        "artifact://remaining/R0"
    )
    assert "- gateResultRef: artifact://verification/V0" in (
        remediation["inputs"]["instructions"]
    )
    assert "- remainingWorkRef: artifact://remaining/R0" in (
        remediation["inputs"]["instructions"]
    )
    assert verification["dependsOn"] == [remediation["id"]]
    assert [row["status"] for row in mock_run_workflow._step_ledger_rows] == [
        "ready",
        "pending",
    ]
    projection = mock_run_workflow._publish_context["remediationLoop"]
    assert projection["attemptOrdinal"] == 1
    assert projection["status"] == "remediation_running"
    assert projection["latestVerdict"] == "ADDITIONAL_WORK_NEEDED"
    assert projection["continuationDecisionRef"] == "artifact://decision/D0"
    assert mock_run_workflow._remediation_loop_state.latest_progress_signature == (
        progress_signature
    )
    mock_run_workflow._write_json_artifact.assert_awaited_once()


@pytest.mark.asyncio
async def test_dynamic_verifier_preserves_legacy_attempt_payload_before_evidence_patch(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/legacy"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda _patch_id: False,
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/legacy",
        remaining_work_ref="artifact://remaining/legacy",
    )

    assert admitted is True
    remediation_inputs = ordered_nodes[0]["inputs"]
    assert "gateResultRef" not in remediation_inputs
    assert "remainingWorkRef" not in remediation_inputs
    assert "MoonMind authoritative verifier evidence:" not in (
        remediation_inputs["instructions"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_dynamic_evidence_retry_materializes_only_verifier_for_exact_candidate(
    mock_run_workflow, monkeypatch, enabled,
):
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._remediation_loop_state = mock_run_workflow._remediation_loop_state.model_copy(
        update={"workspace_head_ref": "artifact://candidate/exact"}
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(return_value="artifact://decision/evidence")
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda patch: enabled and patch == "run-materialize-evidence-retry-v1")
    source = {
        "id": "verify-original", "tool": {"type": "agent_runtime", "name": "omnigent"},
        "inputs": {"selectedSkill": "moonspec-verify", "instructions": "Verify this issue.",
                   "runtime": {"mode": "omnigent", "executionProfileRef": "selected-profile"}},
    }
    nodes = [source]
    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=nodes, verdict="NO_DETERMINATION", gate_result_ref="artifact://gate/missing",
        remaining_work_ref=None, logical_step_id=source["id"], current_index=1,
        recoverable_evidence=True,
    )
    assert admitted is enabled
    state = mock_run_workflow._remediation_loop_state
    assert state.consumed_budgets.attempts == 0
    assert state.consumed_budgets.evidence_retries == 1
    assert state.workspace_head_ref == "artifact://candidate/exact"
    if not enabled:
        assert len(nodes) == 1  # Retained history has no newly scheduled command.
        return
    assert len(nodes) == 2
    retry = nodes[1]
    assert retry["tool"] == source["tool"]
    assert retry["inputs"]["runtime"] == source["inputs"]["runtime"]
    assert retry["inputs"]["remediationWorkspaceHeadRef"] == "artifact://candidate/exact"
    assert retry["inputs"]["readOnlyWorkspaceHead"] is True
    assert retry["inputs"]["repositoryOperation"] == "read"
    assert retry["annotations"]["verificationEvidenceRetry"] == 1
    assert mock_run_workflow._moonspec_remediation_attempt_metadata(retry)[0] == 0
    verification_inputs = dict(retry["inputs"])
    mock_run_workflow._inject_remediation_verification_baseline(node=retry, node_inputs=verification_inputs)
    assert verification_inputs["remediationWorkspaceHeadRef"] == "artifact://candidate/exact"
    assert mock_run_workflow._step_ledger_rows[0]["status"] == "ready"
    # Exhaustion preserves the candidate and doesn't invent human authority.
    assert not await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=nodes, verdict="NO_DETERMINATION", gate_result_ref="artifact://gate/still-missing",
        remaining_work_ref=None, logical_step_id=retry["id"], current_index=2,
        recoverable_evidence=True,
    )
    assert len(nodes) == 2
    state = mock_run_workflow._remediation_loop_state
    assert state.phase.value == "blocked"
    assert state.consumed_budgets.attempts == 0
    assert state.workspace_head_ref == "artifact://candidate/exact"
    assert mock_run_workflow._publish_context["objectiveOutcome"] == "verification_blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_patch_enabled", [False, True])
async def test_dynamic_verifier_stop_has_replay_safe_routing(
    mock_run_workflow,
    monkeypatch,
    stop_patch_enabled,
):
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/stop"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch: stop_patch_enabled
        and patch
        == (run_workflow_module.RUN_VERIFIER_REMEDIATION_STOP_AUTHORITY_PATCH),
    )
    nodes = []
    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://gate/latest",
        remaining_work_ref="artifact://remaining/latest",
        recommended_next_action="needs_human",
    )
    assert admitted is not stop_patch_enabled
    assert len(nodes) == (0 if stop_patch_enabled else 2)
    state = mock_run_workflow._remediation_loop_state
    assert state.consumed_budgets.attempts == (0 if stop_patch_enabled else 1)
    assert state.phase == (
        "needs_human" if stop_patch_enabled else "remediation_running"
    )


@pytest.mark.asyncio
async def test_dynamic_verifier_promotes_canonical_checkpoint_to_remediation_head(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool(),
        "verificationTool": _verification_tool(),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    controller = _loop_controller_node(loop)
    controller["tool"] = {"type": "agent_runtime", "name": "omnigent"}
    controller["inputs"]["runtime"] = {
        "mode": "omnigent",
        "executionProfileRef": "opencode-zen-free",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[controller]
    )
    mock_run_workflow._step_ledger_rows = [
        {
            "logicalStepId": "implementation",
            "status": "completed",
            "attempt": 1,
        },
        {
            "logicalStepId": "initial-verification",
            "status": "completed",
            "attempt": 1,
        }
    ]
    mock_run_workflow._rebuild_step_ledger_index()
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "implementation": {
            "before_publication": {
                "checkpointRef": "art_implementation_checkpoint",
                "workspaceArchiveRef": "art_implementation_archive",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:implementation-candidate",
                "workspaceIdentityDigest": "sha256:" + ("b" * 64),
                "checkpointManifestRef": "art_implementation_manifest",
            }
        },
        "initial-verification": {
            "before_publication": {
                "checkpointRef": "art_initial_checkpoint",
                "workspaceArchiveRef": "art_initial_archive",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:initial-candidate",
                "workspaceIdentityDigest": "sha256:" + ("c" * 64),
                "checkpointManifestRef": "art_initial_manifest",
            }
        }
    }
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_REMEDIATION_MANAGED_SESSION_SOURCE_IDENTITY_PATCH,
            RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH,
            RUN_OMNIGENT_INITIAL_VERIFICATION_CHECKPOINT_RESTORE_PATCH,
            RUN_LATE_REMEDIATION_HEAD_ATTEMPT_ORDINAL_PATCH,
        },
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
        logical_step_id="initial-verification",
    )

    assert admitted is True
    head = mock_run_workflow._remediation_workspace_head
    state = mock_run_workflow._remediation_loop_state
    assert head is not None
    assert state is not None
    assert head.root_checkpoint_ref == "artifact://art_implementation_archive"
    assert head.head_checkpoint_ref == "artifact://art_implementation_archive"
    assert head.head_workspace_digest == "sha256:implementation-candidate"
    assert head.head_workspace_identity_digest == "sha256:" + ("b" * 64)
    assert head.head_attempt_ordinal == 0
    assert head.latest_verification_ref == "artifact://verification/V0"
    assert head.latest_verification_verdict == "ADDITIONAL_WORK_NEEDED"
    assert state.workspace_head_ref == "artifact://art_implementation_archive"
    assert ordered_nodes[0]["inputs"]["remediationWorkspaceHeadRef"] == (
        "artifact://art_implementation_archive"
    )
    assert ordered_nodes[0]["annotations"]["workspaceCaptureSourceIdentity"] == {
        "workflowId": "wf-1",
        "runId": "run-1",
        "logicalStepId": "initial-verification",
        "executionOrdinal": 1,
    }


@pytest.mark.asyncio
async def test_dynamic_verifier_normalizes_runtime_artifact_ids(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool(),
        "verificationTool": _verification_tool(),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="art_decision_D0"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == RUN_REMEDIATION_LOOP_ARTIFACT_REF_NORMALIZATION_PATCH
        ),
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="art_verification_V0",
        remaining_work_ref="art_remaining_R0",
    )

    assert admitted is True
    state = mock_run_workflow._remediation_loop_state
    assert state is not None
    assert state.latest_verification_ref == "artifact://art_verification_V0"
    assert state.latest_progress_ref == "artifact://art_remaining_R0"
    assert state.continuation_decision_ref == "artifact://art_decision_D0"


@pytest.mark.asyncio
async def test_dynamic_verifier_uses_gate_artifact_for_legacy_remaining_work(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="art_decision_legacy"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == RUN_MOONSPEC_VERIFY_REMAINING_WORK_EVIDENCE_PATCH
        ),
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="art_verification_legacy",
        remaining_work_ref=None,
    )

    assert admitted is True
    state = mock_run_workflow._remediation_loop_state
    assert state is not None
    assert state.latest_progress_ref == "artifact://art_verification_legacy"
    decision_payload = mock_run_workflow._write_json_artifact.await_args.kwargs[
        "payload"
    ]
    assert decision_payload["remainingWorkRef"] == (
        "artifact://art_verification_legacy"
    )


@pytest.mark.asyncio
async def test_dynamic_verifier_inserts_attempt_before_handoff_nodes(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool("agent_runtime"),
        "verificationTool": _verification_tool("agent_runtime"),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 2},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    ordered_nodes = [
        {"id": "initial-verifier"},
        {"id": "controller"},
        {"id": "create-pr"},
    ]

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
        current_index=1,
    )

    assert admitted is True
    assert ordered_nodes[1]["id"].endswith(":remediation:1")
    assert ordered_nodes[2]["id"].endswith(":verification:1")
    assert [node["id"] for node in ordered_nodes[3:]] == [
        "controller",
        "create-pr",
    ]


@pytest.mark.asyncio
async def test_dynamic_verifier_terminal_decision_does_not_append_attempt(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool(),
        "verificationTool": _verification_tool(),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 1},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/pass"
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await (
        mock_run_workflow._evaluate_dynamic_remediation_verification(
            ordered_nodes=ordered_nodes,
            verdict="FULLY_IMPLEMENTED",
            gate_result_ref="artifact://verification/pass",
            remaining_work_ref=None,
        )
    )

    assert admitted is False
    assert ordered_nodes == []
    assert (
        mock_run_workflow._publish_context["remediationLoop"]["status"]
        == "accepted"
    )


@pytest.mark.asyncio
async def test_dynamic_attempt_captures_head_verifies_and_admits_next_pair(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool(),
        "verificationTool": _verification_tool(),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        side_effect=["artifact://decision/D0", "artifact://decision/D1"]
    )
    ordered_nodes: list[dict[str, Any]] = []
    await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
    )
    remediation, verification = ordered_nodes
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(_remediation_head_payload())
    )
    remediation_inputs = dict(remediation["inputs"])
    remediation_inputs["remediationWorkspaceHead"] = _remediation_head_payload()
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=remediation,
        node_inputs=remediation_inputs,
    )
    mock_run_workflow._advance_remediation_workspace_head(
        node=remediation,
        node_inputs=remediation_inputs,
        execution_result={
            "outputs": {
                "remediationAttemptOutput": {
                    "attemptEvidenceRef": "artifact://attempt/1",
                    "parentCheckpointRef": "artifact://workspace/C0",
                    "parentWorkspaceDigest": "sha256:c0",
                    "outputCheckpointRef": "artifact://workspace/C1",
                    "outputWorkspaceDigest": "sha256:c1",
                    "checkpointManifestRef": "artifact://manifest/C1",
                    "outcome": "candidate_captured",
                }
            }
        },
        step_execution_id="wf:run:loop:remediation:1",
    )
    assert mock_run_workflow._publish_context["remediationLoop"]["status"] == (
        "verification_pending"
    )
    verification_inputs = dict(verification["inputs"])
    mock_run_workflow._inject_remediation_verification_baseline(
        node=verification,
        node_inputs=verification_inputs,
    )
    assert verification_inputs["remediationWorkspaceHeadRef"] == (
        "artifact://workspace/C1"
    )

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V1",
        remaining_work_ref="artifact://remaining/R1",
    )

    assert admitted is True
    assert len(ordered_nodes) == 4
    assert ordered_nodes[2]["id"].endswith(":remediation:2")
    projection = mock_run_workflow._publish_context["remediationLoop"]
    assert projection["attemptOrdinal"] == 2
    assert projection["workspaceHeadRef"] == "artifact://workspace/C1"
    assert len(projection["materializedAttempts"]) == 2


@pytest.mark.asyncio
async def test_late_checkpoint_head_adoption_preserves_completed_attempt_ordinal(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for workflow mm:ea55d1c9-b296-4db0-8e1a-50f428dd2db2."""

    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopPhase,
        RemediationLoopState,
    )

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._remediation_loop_runtime = {
        **_LOOP_RUNTIME,
        "mode": "omnigent",
    }
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="issue-implementation-remediation",
        attemptOrdinal=1,
        phase=RemediationLoopPhase.VERIFICATION_PENDING,
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
    )
    mock_run_workflow._step_ledger_rows = [
        {
            "logicalStepId": "remediation-1",
            "status": "completed",
            "annotations": {"issueImplementRole": "moonspec-remediation"},
        },
        {
            "logicalStepId": "verification-1",
            "status": "completed",
            "annotations": {"issueImplementRole": "moonspec-verification-gate"},
        },
    ]
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "remediation-1": {
            "before_publication": {
                "checkpointRef": "artifact://workspace/C1",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:c1",
                "workspaceIdentityDigest": "sha256:" + ("c" * 64),
                "checkpointManifestRef": "artifact://manifest/C1",
            }
        }
    }
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D1"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_OMNIGENT_INITIAL_VERIFICATION_CHECKPOINT_RESTORE_PATCH,
            RUN_LATE_REMEDIATION_HEAD_ATTEMPT_ORDINAL_PATCH,
        },
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V1",
        remaining_work_ref="artifact://remaining/R1",
        logical_step_id="verification-1",
    )

    assert admitted is True
    head = mock_run_workflow._remediation_workspace_head
    assert head is not None
    assert head.head_checkpoint_ref == "artifact://workspace/C1"
    assert head.head_attempt_ordinal == 1
    remediation_inputs = dict(ordered_nodes[0]["inputs"])
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=ordered_nodes[0],
        node_inputs=remediation_inputs,
    )
    assert remediation_inputs["remediationAttemptInput"]["attemptOrdinal"] == 2


def _dynamic_loop_spec_payload() -> dict[str, Any]:
    return {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": {
            "type": "agent_runtime",
            "name": "auto",
            "inputs": {"instructions": "Fix the remaining verified gaps."},
        },
        "verificationTool": {
            "type": "agent_runtime",
            "name": "auto",
            "inputs": {
                "selectedSkill": "moonspec-verify",
                "instructions": "Verify the remediated candidate.",
            },
        },
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
    }


@pytest.mark.asyncio
async def test_dynamic_verifier_runs_when_no_checkpoint_head_was_captured(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """Regression for workflow mm:f19f83a9-e828-4ea1-8c6b-4ac06726321c.

    Cumulative checkpoint tracking is opt-in and the run path supplies no
    ``remediationWorkspaceHead`` verifier output, so the admitted attempt's
    verification gate must still execute instead of failing the whole run with
    ``dynamic remediation verification has no captured workspace head``.
    """

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
    )

    assert admitted is True
    assert mock_run_workflow._remediation_workspace_head is None
    remediation, verification = ordered_nodes

    remediation_inputs = dict(remediation["inputs"])
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=remediation,
        node_inputs=remediation_inputs,
    )
    assert "remediationAttemptInput" not in remediation_inputs

    verification_inputs = dict(verification["inputs"])
    mock_run_workflow._inject_remediation_verification_baseline(
        node=verification,
        node_inputs=verification_inputs,
    )

    assert verification_inputs["remediationWorkspaceHeadRef"] is None
    assert verification_inputs["readOnlyWorkspaceHead"] is True
    assert "remediationWorkspaceHead" not in verification_inputs


@pytest.mark.asyncio
async def test_dynamic_verifier_admits_headless_attempt_without_checkpoint(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for the 2026-07-29 Claude remediation failures."""

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = [
        {
            "logicalStepId": "initial-verification",
            "status": "completed",
            "attempt": 1,
        }
    ]
    mock_run_workflow._rebuild_step_ledger_index()
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_WORKFLOW_HEADLESS_REMEDIATION_PATCH,
        },
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
        logical_step_id="initial-verification",
    )

    assert admitted is True
    assert mock_run_workflow._remediation_workspace_head is None
    state = mock_run_workflow._remediation_loop_state
    assert state is not None
    assert state.phase.value == "remediation_running"
    assert state.continuation_reason == "verification_requested_remediation"
    remediation, verification = ordered_nodes
    assert remediation["inputs"]["remediationWorkspaceHeadRef"] is None
    assert verification["inputs"]["remediationWorkspaceHeadRef"] is None
    decision_payload = mock_run_workflow._write_json_artifact.await_args.kwargs[
        "payload"
    ]
    assert decision_payload["continueLoop"] is True
    assert decision_payload["reason"] == "verification_requested_remediation"
    assert decision_payload["nextAttempt"] == 1
    assert decision_payload["nextPhase"] == "remediation_pending"


@pytest.mark.asyncio
async def test_headless_remediation_inherits_remote_verified_workspace(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for workflow mm:6ca2d8a6-4804-4434-8c15-6896ec673ac5."""

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_WORKFLOW_HEADLESS_REMEDIATION_PATCH,
            RUN_HEADLESS_REMEDIATION_VERIFIED_WORKSPACE_PATCH,
        },
    )
    source_inputs = {
        "repository": "MoonLadderStudios/Tactics",
        "targetBranch": "github-issue-implement-moonladderstudios-85030dac",
    }
    outputs = {
        "acceptedRepositoryEvidence": {
            "publicationAuthorized": True,
            "candidateContaminated": False,
            "pushStatus": "pushed",
            "remoteVerified": True,
            "branch": "github-issue-implement-moonladderstudios-85030dac",
            "baseBranch": "main",
            "headSha": "1da4e5fed31bb7821999af47c6f04c2865a8c2e5",
        }
    }
    workspace_spec = (
        mock_run_workflow._verified_headless_remediation_workspace_spec(
            node_inputs=source_inputs,
            outputs=outputs,
        )
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
        headless_workspace_spec=workspace_spec,
    )

    assert admitted is True
    expected_remediation_workspace = {
        "repository": "MoonLadderStudios/Tactics",
        "repositoryTarget": {
            "provider": "git",
            "repository": {"name": "MoonLadderStudios/Tactics"},
            "branch": {
                "name": "github-issue-implement-moonladderstudios-85030dac"
            },
            "revision": {
                "kind": "git_commit",
                "commitSha": "1da4e5fed31bb7821999af47c6f04c2865a8c2e5",
            },
        },
        "startingBranch": "main",
        "targetBranch": "github-issue-implement-moonladderstudios-85030dac",
    }
    expected_verification_workspace = {
        **expected_remediation_workspace,
        "repositoryTarget": {
            key: value
            for key, value in expected_remediation_workspace[
                "repositoryTarget"
            ].items()
            if key != "revision"
        },
    }
    for node, expected_workspace in zip(
        ordered_nodes,
        (expected_remediation_workspace, expected_verification_workspace),
        strict=True,
    ):
        assert node["inputs"]["workspaceSpec"] == expected_workspace
        request = mock_run_workflow._build_agent_execution_request(
            node_inputs=dict(node["inputs"]),
            node_id=str(node["id"]),
            tool_name=str(node["tool"]["name"]),
            workflow_parameters={"publishMode": "pr"},
        )
        assert request.workspace_spec == expected_workspace


@pytest.mark.asyncio
async def test_external_remediation_uses_workflow_published_branch_without_checkpoint(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for workflow mm:88f2f7c8-6a24-54c2-8165-59b54099318a."""

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    mock_run_workflow._publish_context.update(
        {
            "pushStatus": "pushed",
            "branch": "moonmind-job-9babb57e",
            "headSha": "e50804e0641b002669d120774394b6f1ace2a248",
        }
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_WORKFLOW_HEADLESS_REMEDIATION_PATCH,
            RUN_HEADLESS_REMEDIATION_VERIFIED_WORKSPACE_PATCH,
            RUN_HEADLESS_REMEDIATION_EXECUTION_PATCH,
            RUN_EXTERNAL_PUBLISHED_BRANCH_REMEDIATION_PATCH,
        },
    )
    monkeypatch.setattr(
        mock_run_workflow,
        "_initialize_remediation_head_from_canonical_checkpoint",
        lambda **_: pytest.fail("external remediation must not require a checkpoint"),
    )
    workspace_spec = (
        mock_run_workflow._published_branch_remediation_workspace_spec(
            node_inputs={
                "repository": "MoonLadderStudios/MoonMind",
                "startingBranch": "main",
                "repositoryTarget": {
                    "connectionRef": "repository-connection:git-default"
                },
            }
        )
    )

    ordered_nodes: list[dict[str, Any]] = []
    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
        logical_step_id="initial-verification",
        headless_workspace_spec=workspace_spec,
    )

    assert admitted is True
    assert mock_run_workflow._remediation_workspace_head is None
    remediation, verification = ordered_nodes
    assert remediation["inputs"]["repositoryOperation"] == "write"
    assert verification["inputs"]["repositoryOperation"] == "read"
    assert remediation["inputs"]["workspaceSpec"] == {
        "repository": "MoonLadderStudios/MoonMind",
        "repositoryTarget": {
            "provider": "git",
            "repository": {"name": "MoonLadderStudios/MoonMind"},
            "branch": {"name": "moonmind-job-9babb57e"},
            "revision": {
                "kind": "git_commit",
                "commitSha": "e50804e0641b002669d120774394b6f1ace2a248",
            },
            "connectionRef": "repository-connection:git-default",
        },
        "startingBranch": "main",
        "targetBranch": "moonmind-job-9babb57e",
    }


def test_headless_remediation_accepts_normalized_no_commit_baseline() -> None:
    workspace_spec = MoonMindRunWorkflow._verified_headless_remediation_workspace_spec(
        node_inputs={
            "repository": "MoonLadderStudios/Tactics",
            "startingBranch": "origin/main",
            "targetBranch": "refs/heads/feature/remediation",
        },
        outputs={
            "acceptedRepositoryEvidence": {
                "publicationAuthorized": True,
                "candidateContaminated": False,
                "pushStatus": "no_commits",
                "remoteVerified": True,
                "branch": "feature/remediation",
                "baseBranch": "refs/remotes/origin/main",
                "headSha": "1da4e5fed31bb7821999af47c6f04c2865a8c2e5",
            }
        },
    )

    assert workspace_spec == {
        "repository": "MoonLadderStudios/Tactics",
        "repositoryTarget": {
            "provider": "git",
            "repository": {"name": "MoonLadderStudios/Tactics"},
            "branch": {"name": "feature/remediation"},
            "revision": {
                "kind": "git_commit",
                "commitSha": "1da4e5fed31bb7821999af47c6f04c2865a8c2e5",
            },
        },
        "startingBranch": "main",
        "targetBranch": "feature/remediation",
    }


@pytest.mark.asyncio
async def test_headless_remediation_rejects_unverified_workspace_source(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_WORKFLOW_HEADLESS_REMEDIATION_PATCH,
            RUN_HEADLESS_REMEDIATION_VERIFIED_WORKSPACE_PATCH,
        },
    )

    with pytest.raises(
        RemediationHeadError,
        match="no remote-verified workspace source",
    ):
        await mock_run_workflow._evaluate_dynamic_remediation_verification(
            ordered_nodes=[],
            verdict="ADDITIONAL_WORK_NEEDED",
            gate_result_ref="artifact://verification/V0",
            remaining_work_ref="artifact://remaining/R0",
        )


def test_headless_remediation_execution_skips_checkpoint_materialization_guard(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for the five headless remediation failures on 2026-07-30."""

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_WORKFLOW_HEADLESS_REMEDIATION_PATCH,
            RUN_HEADLESS_REMEDIATION_EXECUTION_PATCH,
        },
    )
    mock_run_workflow._remediation_workspace_head = None
    node = {
        "id": "remediation-1",
        "annotations": {"issueImplementRole": "moonspec-remediation"},
    }

    assert not mock_run_workflow._remediation_workspace_materialization_required(
        node
    )


def test_remote_published_remediation_skips_checkpoint_even_with_stale_head(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_EXTERNAL_PUBLISHED_BRANCH_REMEDIATION_PATCH,
        },
    )
    mock_run_workflow._remediation_workspace_head = object()  # type: ignore[assignment]
    node = {
        "id": "remediation-1",
        "annotations": {"issueImplementRole": "moonspec-remediation"},
        "inputs": {
            "remediationWorkspaceMode": "remote_published_branch",
        },
    }

    assert not mock_run_workflow._remediation_workspace_materialization_required(
        node
    )


def test_headless_remediation_execution_replays_prior_guard_failure(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_WORKFLOW_HEADLESS_REMEDIATION_PATCH,
        },
    )
    mock_run_workflow._remediation_workspace_head = None
    node = {
        "id": "remediation-1",
        "annotations": {"issueImplementRole": "moonspec-remediation"},
    }

    assert mock_run_workflow._remediation_workspace_materialization_required(node)
    with pytest.raises(
        RemediationHeadError,
        match="remediation workspace was not checkpointed before execution",
    ):
        mock_run_workflow._validate_remediation_workspace_materialization(
            "remediation-1"
        )


@pytest.mark.asyncio
async def test_dynamic_verifier_replays_prior_missing_checkpoint_failure(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
    )

    with pytest.raises(
        RemediationHeadError,
        match="dynamic remediation admission has no canonical workspace checkpoint",
    ):
        await mock_run_workflow._evaluate_dynamic_remediation_verification(
            ordered_nodes=[],
            verdict="ADDITIONAL_WORK_NEEDED",
            gate_result_ref="artifact://verification/V0",
            remaining_work_ref="artifact://remaining/R0",
        )


@pytest.mark.asyncio
async def test_dynamic_verifier_rejects_attempt_outside_the_admitted_loop_attempt(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """Attempt identity remains an authority check even without a head."""

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/D0"
    )
    ordered_nodes: list[dict[str, Any]] = []
    await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
    )
    _, verification = ordered_nodes
    verification["annotations"] = {
        **verification["annotations"],
        "moonSpecRemediationAttempt": 2,
    }

    with pytest.raises(RemediationHeadError) as exc:
        mock_run_workflow._inject_remediation_verification_baseline(
            node=verification,
            node_inputs=dict(verification["inputs"]),
        )

    assert exc.value.code == REMEDIATION_HEAD_MISMATCH
    assert "admitted loop attempt" in str(exc.value)


def test_dynamic_verifier_rejects_a_gate_without_admitted_loop_state(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._remediation_loop_state = None
    node = {
        "id": "wf:run:loop:verification:1",
        "annotations": {
            "issueImplementRole": "moonspec-verification-gate",
            "remediationLoopId": "loop",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {},
    }

    with pytest.raises(RemediationHeadError) as exc:
        mock_run_workflow._inject_remediation_verification_baseline(
            node=node,
            node_inputs={},
        )

    assert exc.value.code == REMEDIATION_HEAD_MISMATCH
    assert "admitted loop state" in str(exc.value)


@pytest.mark.asyncio
async def test_remediation_baseline_failure_records_a_failed_step_execution(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for workflow mm:f19f83a9-e828-4ea1-8c6b-4ac06726321c.

    The baseline authority check runs before the Step Execution launches, so the
    workflow must still attribute the failure to that step. Otherwise the failed
    run reports ``no_failed_step_execution_to_resume`` and loses checkpoint-based
    recovery.
    """

    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopPhase,
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    mock_run_workflow._remediation_loop_spec = spec
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId=spec.loop_id,
        phase=RemediationLoopPhase.VERIFICATION_PENDING,
        consumedBudgets=ConsumedRemediationBudgets(),
    )
    gate_node_id = "wf:run:issue-implementation-remediation:verification:1"

    async def fake_execute_activity(
        activity_type: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if activity_type == "artifact.read":
            return _mock_plan_payload(
                [
                    {
                        "id": gate_node_id,
                        "tool": {"type": "agent_runtime", "name": "codex_cli"},
                        "inputs": {
                            "selectedSkill": "moonspec-verify",
                            # Compiled plan nodes carry annotations inside their
                            # inputs, exactly as the failed run's plan did.
                            "annotations": {
                                "issueImplementRole": "moonspec-verification-gate",
                                "remediationLoopId": spec.loop_id,
                                "moonSpecRemediationAttempt": 1,
                            },
                        },
                    }
                ]
            )
        return {"status": "COMPLETED", "outputs": {}}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: False,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )

    with pytest.raises(RemediationHeadError):
        await mock_run_workflow._run_execution_stage(
            parameters={},
            plan_ref="art:sha256:plan",
        )

    row = mock_run_workflow._step_ledger_row_for(gate_node_id)
    assert row is not None
    assert row["status"] == "failed"
    # A rejection before launch is still a Step Execution; a failed row left at
    # ordinal 0 projects as a failed step with zero executions.
    assert row["executionOrdinal"] == 1
    assert mock_run_workflow._failure_diagnostic is not None
    assert mock_run_workflow._failure_diagnostic["stepId"] == gate_node_id

    # The rejected step captured no workspace of its own. The accepted step that
    # did owns the checkpoint and the capability snapshot, and resume must use
    # both -- asserting only that the blocked reason changed would still let
    # decide_checkpoint_recovery reject with CHECKPOINT_CAPABILITY_SNAPSHOT_MISSING.
    accepted_step_id = "wf:run:issue-implementation-remediation:remediation:1"
    mock_run_workflow._step_ledger_rows.insert(
        0,
        {
            "logicalStepId": accepted_step_id,
            "status": "completed",
            "attempt": 1,
            "executionOrdinal": 1,
            "terminalDisposition": "accepted",
            "title": "Remediate verification gaps (attempt 1)",
        },
    )
    mock_run_workflow._rebuild_step_ledger_index()
    mock_run_workflow._step_checkpoint_refs_by_boundary[accepted_step_id] = {
        "after_execution": "art_checkpoint_after_execution",
    }
    mock_run_workflow._step_workspace_capture_inputs[accepted_step_id] = {
        "kind": "worktree_archive",
        "runtimeCapabilities": resolve_runtime_execution_capabilities(
            "codex_cli"
        ).model_dump(by_alias=True, mode="json"),
    }
    mock_run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://reports/recovery_manifest.json"
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_FAILED_RUN_RECOVERY_MANIFEST_PATCH,
    )

    await mock_run_workflow._emit_failed_run_recovery_manifest()

    manifest = mock_run_workflow._recovery_manifest_model
    assert manifest is not None
    assert manifest.failed_logical_step_id == gate_node_id
    assert manifest.failed_execution_ordinal == 1
    assert manifest.blocked_reason is None
    assert manifest.resume_allowed is True
    assert manifest.recovery_eligibility.eligible is True
    assert manifest.recovery_eligibility.disabled_reason_code is None


@pytest.mark.asyncio
async def test_headless_attempt_completes_the_full_remediate_verify_evaluate_cycle(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """A headless attempt must reach the next continuation decision.

    Without the phase transition the loop stays in ``remediation_running``, the
    verifier still runs, and ``record_verification_evidence`` then rejects the
    evidence it just paid for -- so the run fails anyway, only later.
    """

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(_dynamic_loop_spec_payload())]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        side_effect=[
            "artifact://decision/D0",
            "artifact://decision/D1",
        ]
    )
    ordered_nodes: list[dict[str, Any]] = []
    await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
    )
    remediation, verification = ordered_nodes
    assert mock_run_workflow._remediation_loop_state.phase.value == (
        "remediation_running"
    )

    # The remediation half completes with no captured attempt output, which is
    # what the runtime actually produces today.
    mock_run_workflow._advance_remediation_workspace_head(
        node=remediation,
        node_inputs=dict(remediation["inputs"]),
        execution_result={"status": "COMPLETED", "outputs": {}},
        step_execution_id="wf:run:loop:remediation:1",
    )
    assert mock_run_workflow._remediation_loop_state.phase.value == (
        "verification_pending"
    )

    verification_inputs = dict(verification["inputs"])
    mock_run_workflow._inject_remediation_verification_baseline(
        node=verification,
        node_inputs=verification_inputs,
    )

    # The verifier's evidence is now accepted and produces the next decision.
    admitted = await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="FULLY_IMPLEMENTED",
        gate_result_ref="artifact://verification/V1",
        remaining_work_ref=None,
    )

    assert admitted is False
    projection = mock_run_workflow._publish_context["remediationLoop"]
    assert projection["status"] == "accepted"
    assert projection["latestVerdict"] == "FULLY_IMPLEMENTED"


def test_authored_remediation_step_does_not_advance_another_loop_attempt(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """Only the loop's own admitted attempt may advance its phase."""

    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopPhase,
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    mock_run_workflow._remediation_loop_spec = spec
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId=spec.loop_id,
        attemptOrdinal=2,
        phase=RemediationLoopPhase.REMEDIATION_RUNNING,
        consumedBudgets=ConsumedRemediationBudgets(attempts=2),
    )
    other_node = {
        "id": "tpl:github-issue-implement:07:abc",
        "annotations": {
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {},
    }

    mock_run_workflow._advance_remediation_workspace_head(
        node=other_node,
        node_inputs={},
        execution_result={"status": "COMPLETED", "outputs": {}},
        step_execution_id="wf:run:other:execution:1",
    )

    assert mock_run_workflow._remediation_loop_state.phase == (
        RemediationLoopPhase.REMEDIATION_RUNNING
    )
    assert mock_run_workflow._remediation_loop_state.attempt_ordinal == 2


def test_continue_as_new_preserves_the_tracked_workspace_head_authority(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """A tracked head must survive Continue-As-New.

    Otherwise the next run reads the lost in-memory authority as an intentional
    opt-out and skips the head attempt/version checks even though
    ``state.workspaceHeadRef`` proves tracking was active.
    """

    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopPhase,
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    mock_run_workflow._remediation_loop_spec = spec
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId=spec.loop_id,
        attemptOrdinal=1,
        phase=RemediationLoopPhase.VERIFICATION_PENDING,
        workspaceHeadRef="artifact://workspace/C1",
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
    )
    head_payload = _remediation_head_payload(checkpoint="C1", version=2)
    head_payload["loopId"] = spec.loop_id
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(head_payload)
    )
    mock_run_workflow._original_input_payload = {}

    carried = mock_run_workflow._build_remediation_loop_continue_as_new_input(
        ordered_nodes=[],
    )["remediation_loop_continuation"]

    assert carried["workspaceHead"]["headCheckpointRef"] == (
        "artifact://workspace/C1"
    )

    # Restore into a fresh run and prove the head authority is back in force.
    restored = mock_run_workflow
    restored._remediation_workspace_head = None
    restored._remediation_loop_continuation = carried
    restored._restore_remediation_loop_continuation(ordered_nodes=[])

    assert restored._remediation_workspace_head is not None
    assert restored._remediation_workspace_head.head_checkpoint_ref == (
        "artifact://workspace/C1"
    )
    gate_node = {
        "id": "wf:run:loop:verification:9",
        "annotations": {
            "issueImplementRole": "moonspec-verification-gate",
            "remediationLoopId": spec.loop_id,
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {},
    }
    inputs: dict[str, object] = {}
    restored._inject_remediation_verification_baseline(
        node=gate_node, node_inputs=inputs
    )
    assert inputs["remediationWorkspaceHeadRef"] == "artifact://workspace/C1"
    assert "remediationWorkspaceHead" in inputs


def test_continue_as_new_preserves_the_workflow_scoped_managed_session(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopPhase,
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    mock_run_workflow._remediation_loop_spec = spec
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId=spec.loop_id,
        attemptOrdinal=3,
        phase=RemediationLoopPhase.REMEDIATION_PENDING,
        consumedBudgets=ConsumedRemediationBudgets(attempts=3),
    )
    mock_run_workflow._original_input_payload = {}
    binding = CodexManagedSessionBinding(
        workflowId="wf-1:session:codex_cli",
        agentRunId="wf-1",
        sessionId="sess:wf-1:codex_cli",
        sessionEpoch=4,
        runtimeId="codex_cli",
        executionProfileRef="codex_openai_oauth",
    )
    mock_run_workflow._codex_session_binding = binding
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == RUN_REMEDIATION_CONTINUE_MANAGED_SESSION_PATCH
        ),
    )

    carried = mock_run_workflow._build_remediation_loop_continue_as_new_input(
        ordered_nodes=[]
    )["remediation_loop_continuation"]

    assert carried["managedSessionBinding"] == binding.model_dump(
        by_alias=True,
        mode="json",
        exclude_none=True,
    )

    mock_run_workflow._codex_session_binding = None
    mock_run_workflow._remediation_loop_continuation = carried
    mock_run_workflow._restore_remediation_loop_continuation(ordered_nodes=[])

    assert mock_run_workflow._codex_session_binding == binding


def test_continue_as_new_preserves_stable_progress_identity_only_after_patch(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopPhase,
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    signature = "sha256:" + ("b" * 64)
    mock_run_workflow._remediation_loop_spec = spec
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId=spec.loop_id,
        attemptOrdinal=1,
        phase=RemediationLoopPhase.VERIFICATION_PENDING,
        latestProgressRef="artifact://remaining/R1",
        latestProgressSignature=signature,
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
    )
    mock_run_workflow._original_input_payload = {}
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == RUN_REMEDIATION_STABLE_PROGRESS_IDENTITY_PATCH
        ),
    )

    carried = mock_run_workflow._build_remediation_loop_continue_as_new_input(
        ordered_nodes=[]
    )["remediation_loop_continuation"]

    assert carried["state"]["latestProgressSignature"] == signature

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda _patch_id: False,
    )
    legacy = mock_run_workflow._build_remediation_loop_continue_as_new_input(
        ordered_nodes=[]
    )["remediation_loop_continuation"]

    assert "latestProgressSignature" not in legacy["state"]


@pytest.mark.parametrize("patch_enabled", [False, True])
@pytest.mark.parametrize("provider", ["github", "jira"])
def test_continue_as_new_carries_only_compact_issue_authority(
    mock_run_workflow, monkeypatch, patch_enabled, provider
):
    from moonmind.workflows.temporal.remediation_loop import (
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    mock_run_workflow._remediation_loop_spec = spec
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId=spec.loop_id, phase="verification_pending", consumedBudgets={}
    )
    context = {
        "trustedSource": f"moonmind.{provider}.get_issue",
        "presetBrief": "Large issue content belongs in artifacts.",
    }
    if provider == "github":
        context["issueClaimLease"] = {
            "owner": "default/issue-workflow",
            "attemptId": "attempt-1",
            "repository": "org/repo",
            "issueNumber": 3963,
            "commentId": "123",
        }
        context["issue"] = {
            "repository": "org/repo",
            "number": 3963,
            "body": "Large issue body",
        }
    else:
        context["jiraIssueKey"] = "MM-123"
    mock_run_workflow._record_trusted_issue_context(context)
    assessment = {
        "assessmentVerdict": "NOT_IMPLEMENTED",
        "assessmentArtifactRef": "art_assessment",
        "briefArtifactRef": "art_brief",
    }
    mock_run_workflow._assessment_context = {
        **assessment,
        "requirements": "Large requirements",
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_enabled
        and patch_id
        in {
            RUN_REMEDIATION_ISSUE_AUTHORITY_CONTINUATION_PATCH,
            "run-remediation-issue-lease-continuation-v1",
        },
    )
    carried = mock_run_workflow._build_remediation_loop_continue_as_new_input(
        ordered_nodes=[]
    )["remediation_loop_continuation"]
    if patch_enabled:
        assert carried["assessmentContext"] == assessment
        assert "Large" not in str(carried["trustedIssueContext"])
    else:
        assert "assessmentContext" not in carried
        assert "trustedIssueContext" not in carried
    restored = MoonMindRunWorkflow()
    restored._remediation_loop_spec = spec
    restored._remediation_loop_continuation = carried
    restored._restore_remediation_loop_continuation(ordered_nodes=[])
    assert restored._assessment_context == (assessment if patch_enabled else {})
    if patch_enabled:
        assert restored._trusted_issue_context == carried["trustedIssueContext"]
        if provider == "github":
            assert (
                restored._trusted_issue_context["issueClaimLease"]
                == context["issueClaimLease"]
            )
    else:
        assert restored._trusted_issue_context is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,writer_patched,reader_patched,reference",
    [
        ("Completion depends on #10.", True, True, "Refs"),
        ("Related work #10.", True, True, "Closes"),
        ("Completion depends on #10.", False, True, "Refs"),
        ("Completion depends on #10.", False, False, "Closes"),
    ],
)
async def test_continue_as_new_preserves_issue_pr_closure_policy(
    mock_run_workflow, monkeypatch, body, writer_patched, reader_patched, reference
):
    from moonmind.workflows.temporal.remediation_loop import (
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    run = mock_run_workflow
    run._remediation_loop_spec = spec
    run._remediation_loop_state = RemediationLoopState(
        loopId=spec.loop_id, phase="verification_pending", consumedBudgets={}
    )
    run._record_trusted_issue_context({
        "trustedSource": "moonmind.github.get_issue",
        "issue": {"repository": "org/repo", "number": 11, "body": body},
    })
    run._assessment_context = {"assessmentVerdict": "PARTIALLY_IMPLEMENTED"}
    run._record_accepted_published_head({
        "acceptedRepositoryEvidence": {
            "pushStatus": "pushed", "branch": "work", "headSha": "a" * 40,
        }
    })
    patched = writer_patched
    monkeypatch.setattr(
        run_workflow_module.workflow, "patched",
        lambda key: patched or key != "run-completion-prerequisite-continuation-v1",
    )
    # A second continuation has only the first one's compact issue authority.
    for _ in range(2):
        carried = run._build_remediation_loop_continue_as_new_input(
            ordered_nodes=[]
        )["remediation_loop_continuation"]
        assert body not in str(carried["trustedIssueContext"])
        patched = reader_patched
        run = MoonMindRunWorkflow()
        run._repo = "org/repo"
        run._remediation_loop_spec = spec
        run._remediation_loop_continuation = carried
        run._restore_remediation_loop_continuation(ordered_nodes=[])

    create = AsyncMock(return_value={"url": "https://github.com/org/repo/pull/12"})
    monkeypatch.setattr(run_workflow_module.workflow, "execute_activity", create)
    await run._ensure_issue_implement_pr_before_status(
        node={"annotations": {"issueImplementRole": "code-review-handoff"}},
        parameters={"publishMode": "pr", "workflow": {"publish": {"prBody": "Fixes #11"}}},
    )
    payload = create.await_args.args[1]
    assert payload["body"].splitlines()[-1] == f"{reference} org/repo#11"
    if reference == "Refs":
        assert "Fixes #11" not in payload["body"]


def test_continuation_written_without_a_head_still_restores(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """In-flight continuations predate the additive workspaceHead key."""

    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopPhase,
        RemediationLoopSpec,
        RemediationLoopState,
    )

    spec = RemediationLoopSpec.model_validate(_dynamic_loop_spec_payload())
    mock_run_workflow._remediation_loop_spec = spec
    state = RemediationLoopState(
        loopId=spec.loop_id,
        attemptOrdinal=1,
        phase=RemediationLoopPhase.VERIFICATION_PENDING,
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
    )
    mock_run_workflow._remediation_loop_continuation = {
        "schemaVersion": 1,
        "state": state.model_dump(by_alias=True, mode="json"),
        "orderedNodes": [],
        "stepLedgerRows": [],
    }

    mock_run_workflow._restore_remediation_loop_continuation(ordered_nodes=[])

    assert mock_run_workflow._remediation_workspace_head is None
    assert mock_run_workflow._remediation_loop_state.attempt_ordinal == 1


@pytest.mark.asyncio
async def test_malformed_plan_head_is_recorded_as_a_failed_step_execution(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed head raises ValidationError, not RemediationHeadError.

    It must still be attributed to its step, or it reproduces the same missing
    attribution symptom this change fixes.
    """

    from pydantic import ValidationError

    remediation_node_id = "tpl:github-issue-implement:07:abc"

    async def fake_execute_activity(
        activity_type: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if activity_type == "artifact.read":
            return _mock_plan_payload(
                [
                    {
                        "id": remediation_node_id,
                        "tool": {"type": "agent_runtime", "name": "codex_cli"},
                        "inputs": {
                            "title": "Remediate verification gaps (attempt 1)",
                            "selectedSkill": "moonspec-implement",
                            "remediationWorkspaceHead": {"loopId": "loop"},
                            "annotations": {
                                "issueImplementRole": "moonspec-remediation",
                                "moonSpecRemediationAttempt": 1,
                            },
                        },
                    }
                ]
            )
        return {"status": "COMPLETED", "outputs": {}}

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: False,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        fake_execute_activity,
    )

    with pytest.raises(ValidationError):
        await mock_run_workflow._run_execution_stage(
            parameters={},
            plan_ref="art:sha256:plan",
        )

    row = mock_run_workflow._step_ledger_row_for(remediation_node_id)
    assert row is not None
    assert row["status"] == "failed"
    assert row["executionOrdinal"] == 1
    assert mock_run_workflow._failure_diagnostic["stepId"] == remediation_node_id


def test_resume_checkpoint_step_falls_back_to_the_accepted_checkpoint_owner() -> None:
    """The capability snapshot must follow the checkpoint the manifest resumes."""

    rows = [
        {
            "logicalStepId": "accepted-step",
            "status": "completed",
            "terminalDisposition": "accepted",
        },
        {"logicalStepId": "rejected-step", "status": "failed"},
    ]

    resolved = resolve_resume_checkpoint_step_id(
        step_ledger_rows=rows,
        checkpoint_refs_by_boundary={
            "accepted-step": {"after_execution": "art_checkpoint"},
        },
        failure_diagnostic={"stepId": "rejected-step"},
    )

    assert resolved == "accepted-step"


def test_resume_checkpoint_step_prefers_the_failed_step_when_it_has_evidence() -> None:
    rows = [
        {
            "logicalStepId": "accepted-step",
            "status": "completed",
            "terminalDisposition": "accepted",
        },
        {"logicalStepId": "failed-step", "status": "failed"},
    ]

    resolved = resolve_resume_checkpoint_step_id(
        step_ledger_rows=rows,
        checkpoint_refs_by_boundary={
            "accepted-step": {"after_execution": "art_accepted"},
            "failed-step": {"before_execution": "art_failed"},
        },
        failure_diagnostic={"stepId": "failed-step"},
    )

    assert resolved == "failed-step"


@pytest.mark.parametrize(
    "phase",
    [
        "initial_verification_pending",
        "initial_verification_running",
        "initial_verification_evaluating",
        "remediation_pending",
        "remediation_running",
        "candidate_capturing",
        "verification_pending",
        "verification_running",
        "verification_evaluating",
        "continuation_deciding",
    ],
)
def test_dynamic_loop_restart_at_each_nonterminal_phase_preserves_identity_and_evidence(
    mock_run_workflow: MoonMindRunWorkflow,
    phase: str,
) -> None:
    """A worker restart restores state; it never admits or duplicates a pair."""
    from moonmind.workflows.temporal.remediation_loop import RemediationLoopSpec

    mock_run_workflow._remediation_loop_spec = RemediationLoopSpec.model_validate(
        {
            "loopId": "loop",
            "remediationTool": _remediation_tool(),
            "verificationTool": _verification_tool(),
            "workspacePolicy": "continue_from_loop_head",
            "budgets": {"hardMaxAttempts": 6},
            "terminalPolicy": {
                "fullyImplemented": "advance",
                "additionalWorkNeeded": "continue_when_allowed",
                "blocked": "stop",
                "noDetermination": "retry_evidence_or_stop",
                "failedUnrecoverable": "stop",
            },
            "sideEffectPolicy": "workflow_owned",
            "publicationPolicy": "evaluate_after_terminal",
        }
    )
    mock_run_workflow._remediation_loop_runtime = dict(_LOOP_RUNTIME)
    carried_nodes = [
        {"id": "wf:old-run:loop:remediation:1"},
        {
            "id": "wf:old-run:loop:verification:1",
            "dependsOn": ["wf:old-run:loop:remediation:1"],
        },
    ]
    carried_rows = [
        {
            "logicalStepId": node["id"],
            "status": "executing" if index == 0 else "pending",
            "annotations": {
                "remediationLoopId": "loop",
                "moonSpecRemediationAttempt": 1,
                "issueImplementRole": (
                    "moonspec-remediation"
                    if index == 0
                    else "moonspec-verification-gate"
                ),
            },
        }
        for index, node in enumerate(carried_nodes)
    ]
    mock_run_workflow._remediation_loop_continuation = {
        "schemaVersion": 1,
        "state": {
            "loopId": "loop",
            "attemptOrdinal": 1,
            "phase": phase,
            "workspaceHeadRef": "artifact://workspace/C1",
            "latestVerificationRef": "artifact://verification/V0",
            "continuationDecisionRef": "artifact://decision/D0",
            "consumedBudgets": {"attempts": 1},
            "sourceRunId": "old-run",
        },
        "orderedNodes": carried_nodes,
        "stepLedgerRows": carried_rows,
        "workspaceHead": {
            "loopId": "loop",
            "branchRef": "checkpoint-branch:loop",
            "rootCheckpointRef": "artifact://workspace/C0",
            "rootWorkspaceDigest": "sha256:c0",
            "headCheckpointRef": "artifact://workspace/C1",
            "headWorkspaceDigest": "sha256:c1",
            "headAttemptOrdinal": 1,
            "headVersion": 2,
        },
    }
    restored_nodes: list[dict[str, Any]] = []

    mock_run_workflow._restore_remediation_loop_continuation(
        ordered_nodes=restored_nodes
    )

    state = mock_run_workflow._remediation_loop_state
    assert state is not None
    assert state.phase.value == phase
    assert state.attempt_ordinal == 1
    assert state.consumed_budgets.attempts == 1
    assert state.workspace_head_ref == "artifact://workspace/C1"
    assert state.latest_verification_ref == "artifact://verification/V0"
    assert state.continuation_decision_ref == "artifact://decision/D0"
    assert mock_run_workflow._remediation_workspace_head is not None
    assert mock_run_workflow._remediation_workspace_head.head_checkpoint_ref == (
        "artifact://workspace/C1"
    )
    assert restored_nodes == carried_nodes
    assert [row["logicalStepId"] for row in mock_run_workflow._step_ledger_rows] == [
        node["id"] for node in carried_nodes
    ]
    assert len(
        mock_run_workflow._publish_context["remediationLoop"][
            "materializedAttempts"
        ]
    ) == 1


@pytest.mark.asyncio
async def test_dynamic_loop_pause_before_next_attempt_preserves_loop_head(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopState,
    )

    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="loop",
        phase="remediation_pending",
        attemptOrdinal=1,
        workspaceHeadRef="artifact://workspace/C1",
        latestVerificationRef="artifact://verification/V1",
        continuationDecisionRef="artifact://decision/D1",
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
    )
    mock_run_workflow._paused = True
    waits = 0

    async def resume_at_boundary(predicate: Callable[[], bool]) -> None:
        nonlocal waits
        waits += 1
        assert predicate() is False
        mock_run_workflow._paused = False
        assert predicate() is True

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_PAUSE_SAFE_BOUNDARIES_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow, "wait_condition", resume_at_boundary
    )

    await mock_run_workflow._wait_if_paused_at_safe_boundary()

    state = mock_run_workflow._remediation_loop_state
    assert waits == 1
    assert state is not None
    assert state.phase.value == "remediation_pending"
    assert state.attempt_ordinal == 1
    assert state.workspace_head_ref == "artifact://workspace/C1"
    assert state.continuation_decision_ref == "artifact://decision/D1"


@pytest.mark.asyncio
async def test_dynamic_loop_active_cancellation_keeps_terminal_evidence_and_pair(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopState,
    )

    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="loop",
        phase="verification_running",
        attemptOrdinal=1,
        workspaceHeadRef="artifact://workspace/C1",
        latestVerificationRef="artifact://verification/V0",
        continuationDecisionRef="artifact://decision/D0",
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
    )
    mock_run_workflow._step_ledger_rows = [
        {"logicalStepId": "wf:run:loop:remediation:1", "status": "completed"},
        {"logicalStepId": "wf:run:loop:verification:1", "status": "executing"},
    ]
    mock_run_workflow._paused = True

    async def cancel_at_boundary(predicate: Callable[[], bool]) -> None:
        assert predicate() is False
        # Temporal cancellation of the run interrupts the paused wait.
        raise asyncio.CancelledError

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_PAUSE_SAFE_BOUNDARIES_PATCH,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow, "wait_condition", cancel_at_boundary
    )

    with pytest.raises(asyncio.CancelledError):
        await mock_run_workflow._wait_if_paused_at_safe_boundary()

    state = mock_run_workflow._remediation_loop_state
    assert state is not None
    assert state.phase.value == "verification_running"
    assert state.attempt_ordinal == 1
    assert state.workspace_head_ref == "artifact://workspace/C1"
    assert state.latest_verification_ref == "artifact://verification/V0"
    assert state.continuation_decision_ref == "artifact://decision/D0"
    assert [row["logicalStepId"] for row in mock_run_workflow._step_ledger_rows] == [
        "wf:run:loop:remediation:1",
        "wf:run:loop:verification:1",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_memo_enabled", [False, True])
async def test_dynamic_loop_continue_as_new_carries_compact_state_without_reset(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    publication_memo_enabled: bool,
) -> None:
    loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": _remediation_tool(),
        "verificationTool": _verification_tool(),
        "workspacePolicy": "continue_from_loop_head",
        "budgets": {"hardMaxAttempts": 6},
        "terminalPolicy": {
            "fullyImplemented": "advance",
            "additionalWorkNeeded": "continue_when_allowed",
            "blocked": "stop",
            "noDetermination": "retry_evidence_or_stop",
            "failedUnrecoverable": "stop",
        },
        "sideEffectPolicy": "workflow_owned",
        "publicationPolicy": "evaluate_after_terminal",
        "continueAsNewAttemptThreshold": 1,
    }
    mock_run_workflow._original_input_payload = {
        "workflow_type": "MoonMind.UserWorkflow",
        "initial_parameters": {"repo": "org/repo"},
        "plan_artifact_ref": "artifact://plan/1",
    }
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_loop_controller_node(loop)]
    )
    mock_run_workflow._step_ledger_rows = []
    mock_run_workflow._write_json_artifact = AsyncMock(
        side_effect=["artifact://decision/D0", "artifact://decision/D1"]
    )
    ordered_nodes: list[dict[str, Any]] = []
    await mock_run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
    )
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(
            {
                "loopId": "issue-implementation-remediation",
                "branchRef": (
                    "checkpoint-branch:issue-implementation-remediation"
                ),
                "rootCheckpointRef": "artifact://workspace/C0",
                "rootWorkspaceDigest": "sha256:c0",
                "headCheckpointRef": "artifact://workspace/C1",
                "headWorkspaceDigest": "sha256:c1",
                "headAttemptOrdinal": 1,
                "headVersion": 2,
            }
        )
    )
    mock_run_workflow._remediation_loop_state = (
        mock_run_workflow._remediation_loop_state.model_copy(
            update={
                "phase": "verification_pending",
                "workspace_head_ref": "artifact://workspace/C1",
            }
        )
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_REMEDIATION_LOOP_CONTINUE_AS_NEW_PATCH,
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
        },
    )
    memo = {
        "publicationGitIdentityAdmission": {
            "schemaVersion": "v1",
            "identity": {"name": "Admitted", "email": "admitted@example.invalid"},
        }
    }
    monkeypatch.setattr(run_workflow_module.workflow, "memo", lambda: memo)
    old_patch = run_workflow_module.workflow.patched
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch: (
            publication_memo_enabled
            if patch == "run-publication-git-identity-continuation-v1"
            else old_patch(patch)
        ),
    )
    carried: list[dict[str, Any]] = []
    carried_options = []

    def capture_continue(payload: dict[str, Any], **kwargs) -> None:
        carried.append(payload)
        carried_options.append(kwargs)
        raise RuntimeError("continued")

    monkeypatch.setattr(
        run_workflow_module.workflow, "continue_as_new", capture_continue
    )

    with pytest.raises(RuntimeError, match="continued"):
        await mock_run_workflow._evaluate_dynamic_remediation_verification(
            ordered_nodes=ordered_nodes,
            verdict="ADDITIONAL_WORK_NEEDED",
            gate_result_ref="artifact://verification/V1",
            remaining_work_ref="artifact://remaining/R1",
        )

    assert carried_options == [{"memo": memo} if publication_memo_enabled else {}]
    continuation = carried[0]["remediation_loop_continuation"]
    assert continuation["schemaVersion"] == 1
    assert continuation["state"]["attemptOrdinal"] == 2
    assert continuation["state"]["consumedBudgets"]["attempts"] == 2
    assert continuation["state"]["continuationDecisionRef"] == (
        "artifact://decision/D1"
    )
    assert continuation["workspaceHead"]["headCheckpointRef"] == (
        "artifact://workspace/C1"
    )
    assert continuation["workspaceHead"]["headVersion"] == 2
    assert len(continuation["orderedNodes"]) == 4


def test_persisted_loop_decision_is_authority_for_publication_projection(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopState,
    )

    mock_run_workflow._moonspec_gate_verdict = "FULLY_IMPLEMENTED"
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="loop",
        phase="stopped_remaining_work",
        consumedBudgets=ConsumedRemediationBudgets(),
        latestVerdict="ADDITIONAL_WORK_NEEDED",
        continuationDecisionRef="artifact://decision/terminal",
    )

    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    assert "ADDITIONAL_WORK_NEEDED" in mock_run_workflow._publish_reason


@pytest.mark.asyncio
async def test_duplicate_verifier_delivery_cannot_admit_an_attempt_twice(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopSpec,
        RemediationLoopState,
    )

    mock_run_workflow._remediation_loop_spec = RemediationLoopSpec.model_validate(
        {
            "loopId": "loop",
            "remediationTool": _remediation_tool(),
            "verificationTool": _verification_tool(),
            "workspacePolicy": "continue_from_loop_head",
            "budgets": {"hardMaxAttempts": 6},
            "terminalPolicy": {
                "fullyImplemented": "advance",
                "additionalWorkNeeded": "continue_when_allowed",
                "blocked": "stop",
                "noDetermination": "retry_evidence_or_stop",
                "failedUnrecoverable": "stop",
            },
            "sideEffectPolicy": "workflow_owned",
            "publicationPolicy": "evaluate_after_terminal",
        }
    )
    mock_run_workflow._remediation_loop_runtime = dict(_LOOP_RUNTIME)
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="loop",
        phase="remediation_running",
        attemptOrdinal=1,
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
        latestVerdict="ADDITIONAL_WORK_NEEDED",
        latestVerificationRef="artifact://verification/V0",
        continuationDecisionRef="artifact://decision/D0",
    )
    mock_run_workflow._step_ledger_rows = [
        {
            "logicalStepId": "wf:run:loop:remediation:1",
            "status": "ready",
            "annotations": {
                "remediationLoopId": "loop",
                "moonSpecRemediationAttempt": 1,
                "issueImplementRole": "moonspec-remediation",
            },
        },
        {
            "logicalStepId": "wf:run:loop:verification:1",
            "status": "pending",
            "annotations": {
                "remediationLoopId": "loop",
                "moonSpecRemediationAttempt": 1,
                "issueImplementRole": "moonspec-verification-gate",
            },
        },
    ]
    ordered_nodes = [{"id": "remediation:1"}, {"id": "verification:1"}]

    with pytest.raises(ValueError):
        await mock_run_workflow._evaluate_dynamic_remediation_verification(
            ordered_nodes=ordered_nodes,
            verdict="ADDITIONAL_WORK_NEEDED",
            gate_result_ref="artifact://verification/V0",
            remaining_work_ref="artifact://remaining/R0",
        )

    assert len(ordered_nodes) == 2
    assert mock_run_workflow._remediation_loop_state.consumed_budgets.attempts == 1


def test_contract_repair_and_evidence_retry_do_not_consume_semantic_attempt_budget(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopState,
    )

    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="loop",
        phase="verification_running",
        attemptOrdinal=2,
        consumedBudgets=ConsumedRemediationBudgets(
            attempts=2,
            evidenceRetries=1,
            contractRepairs=1,
        ),
    )
    before = mock_run_workflow._remediation_loop_state.consumed_budgets.attempts
    mock_run_workflow._prepare_moonspec_contract_repair_attempt("verify-2")

    assert mock_run_workflow._step_execution_uses_fresh_source(
        "verify-2", attempt=1
    )
    assert mock_run_workflow._remediation_loop_state.consumed_budgets.attempts == before


@pytest.mark.asyncio
async def test_finish_summary_reuses_persisted_loop_decision_projection(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopState,
    )

    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="loop",
        phase="stopped_remaining_work",
        attemptOrdinal=2,
        consumedBudgets=ConsumedRemediationBudgets(attempts=2),
        latestVerdict="ADDITIONAL_WORK_NEEDED",
        continuationDecisionRef="artifact://decision/terminal",
    )
    mock_run_workflow._sync_remediation_loop_projection = (
        MoonMindRunWorkflow._sync_remediation_loop_projection.__get__(
            mock_run_workflow
        )
    )
    # The persisted projection is the durable input consumed by finish detail.
    mock_run_workflow._publish_context["remediationLoop"] = {
        "latestVerdict": "ADDITIONAL_WORK_NEEDED",
        "continuationDecisionRef": "artifact://decision/terminal",
        "continuationReason": "hard_attempt_limit_reached",
    }

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters={"runtime": {"mode": "managed"}},
        status="failed",
        error="remaining work",
    )

    assert summary["publishContext"]["remediationLoop"] == {
        "latestVerdict": "ADDITIONAL_WORK_NEEDED",
        "continuationDecisionRef": "artifact://decision/terminal",
        "continuationReason": "hard_attempt_limit_reached",
    }


def test_incident_control_stop_reuses_persisted_loop_decision_ref(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._workflow_control_stop = {
        "kind": "workflow_gate",
        "reasonCode": "hard_attempt_limit_reached",
        "logicalStepId": "verify-2",
        "verdict": "ADDITIONAL_WORK_NEEDED",
        "continuationDecisionRef": "artifact://decision/terminal",
    }

    assert mock_run_workflow._workflow_control_stop["continuationDecisionRef"] == (
        "artifact://decision/terminal"
    )


def _remediation_head_payload(
    *, checkpoint: str = "C0", version: int = 1
) -> dict[str, object]:
    return {
        "loopId": "loop-3473",
        "branchRef": "checkpoint-branch:loop-3473",
        "rootCheckpointRef": "artifact://workspace/C0",
        "rootWorkspaceDigest": "sha256:c0",
        "rootWorkspaceIdentityDigest": "sha256:" + ("c" * 64),
        "headCheckpointRef": f"artifact://workspace/{checkpoint}",
        "headWorkspaceDigest": f"sha256:{checkpoint.lower()}",
        "headWorkspaceIdentityDigest": "sha256:" + ("c" * 64),
        "headAttemptOrdinal": version - 1,
        "headVersion": version,
    }


def test_remediation_step_receives_frozen_workflow_owned_candidate_baseline(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    node = {
        "id": "remediation-2",
        "annotations": {
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 2,
            "moonSpecRemediationMaxAttempts": 6,
        },
        "inputs": {},
    }
    inputs = {
        "remediationWorkspaceHead": _remediation_head_payload(
            checkpoint="C1", version=2
        )
    }

    mock_run_workflow._inject_remediation_workspace_baseline(
        node=node, node_inputs=inputs
    )

    assert inputs["remediationAttemptInput"] == {
        "loopId": "loop-3473",
        "attemptOrdinal": 2,
        "baseCheckpointRef": "artifact://workspace/C1",
        "expectedBaseDigest": "sha256:c1",
        "expectedHeadVersion": 2,
        "latestVerificationRef": None,
        "workspacePolicy": "continue_from_loop_head",
    }
    assert inputs["remediationWorkspaceHead"]["nextActionBaseline"][
        "checkpointRef"
    ] == "artifact://workspace/C1"


def test_completed_remediation_advances_baseline_before_next_attempt(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    node = {
        "id": "remediation-1",
        "annotations": {
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {},
    }
    inputs = {"remediationWorkspaceHead": _remediation_head_payload()}
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=node, node_inputs=inputs
    )

    mock_run_workflow._advance_remediation_workspace_head(
        node=node,
        node_inputs=inputs,
        execution_result={
            "outputs": {
                "remediationAttemptOutput": {
                    "attemptEvidenceRef": "artifact://attempt/1",
                    "parentCheckpointRef": "artifact://workspace/C0",
                    "parentWorkspaceDigest": "sha256:c0",
                    "outputCheckpointRef": "artifact://workspace/C1",
                    "outputWorkspaceDigest": "sha256:c1",
                    "checkpointManifestRef": "artifact://manifest/C1",
                    "candidateDiffRef": "artifact://diff/C1",
                    "changedFilesRef": "artifact://changed/C1",
                    "targetedChecksRef": "artifact://checks/C1",
                    "outcome": "candidate_captured",
                }
            }
        },
        step_execution_id="wf:run:remediation-1:execution:1",
    )

    next_node = {
        "id": "remediation-2",
        "annotations": {
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 2,
        },
        "inputs": {},
    }
    next_inputs: dict[str, object] = {}
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=next_node, node_inputs=next_inputs
    )
    assert next_inputs["remediationAttemptInput"]["baseCheckpointRef"] == (
        "artifact://workspace/C1"
    )
    assert next_inputs["remediationAttemptInput"]["expectedHeadVersion"] == 2


def test_completed_remediation_advances_from_workflow_checkpoint_without_agent_output(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.workflows.temporal.remediation_loop import (
        ConsumedRemediationBudgets,
        RemediationLoopState,
    )

    node = {
        "id": "remediation-1",
        "annotations": {
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {},
    }
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(_remediation_head_payload())
    )
    mock_run_workflow._remediation_loop_state = RemediationLoopState(
        loopId="loop-3473",
        phase="remediation_running",
        attemptOrdinal=1,
        workspaceHeadRef="artifact://workspace/C0",
        consumedBudgets=ConsumedRemediationBudgets(attempts=1),
    )
    inputs: dict[str, object] = {}
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=node,
        node_inputs=inputs,
    )
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "remediation-1": {
            "before_execution": {
                "checkpointRef": "art_materialized_checkpoint",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:c0",
                "workspaceIdentityDigest": "sha256:" + ("c" * 64),
                "checkpointManifestRef": "art_materialized_manifest",
            },
            "before_publication": {
                "checkpointRef": "art_remediation_checkpoint",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:remediated-candidate",
                "workspaceIdentityDigest": "sha256:" + ("c" * 64),
                "checkpointManifestRef": "art_remediation_manifest",
            }
        }
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
    )

    mock_run_workflow._advance_remediation_workspace_head(
        node=node,
        node_inputs=inputs,
        execution_result={"outputs": {}},
        step_execution_id="wf:run:remediation-1:execution:1",
    )

    head = mock_run_workflow._remediation_workspace_head
    state = mock_run_workflow._remediation_loop_state
    assert head is not None
    assert state is not None
    assert head.head_checkpoint_ref == "artifact://art_remediation_checkpoint"
    assert head.head_workspace_digest == "sha256:remediated-candidate"
    assert head.head_workspace_identity_digest == "sha256:" + ("c" * 64)
    assert head.head_attempt_ordinal == 1
    assert head.head_version == 2
    assert state.phase.value == "verification_pending"
    assert state.workspace_head_ref == "artifact://art_remediation_checkpoint"


def test_workflow_owned_remediation_rejects_different_captured_workspace(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = {
        "id": "remediation-1",
        "annotations": {
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {},
    }
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(_remediation_head_payload())
    )
    inputs: dict[str, object] = {}
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=node,
        node_inputs=inputs,
    )
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "remediation-1": {
            "before_execution": {
                "checkpointRef": "art_materialized_checkpoint",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:c0",
                "workspaceIdentityDigest": "sha256:" + ("c" * 64),
                "checkpointManifestRef": "art_materialized_manifest",
            },
            "before_publication": {
                "checkpointRef": "art_other_checkpoint",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:other-candidate",
                "workspaceIdentityDigest": "sha256:" + ("d" * 64),
                "checkpointManifestRef": "art_other_manifest",
            }
        }
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
    )

    with pytest.raises(RemediationHeadError) as exc:
        mock_run_workflow._advance_remediation_workspace_head(
            node=node,
            node_inputs=inputs,
            execution_result={"outputs": {}},
            step_execution_id="wf:run:remediation-1:execution:1",
        )

    assert exc.value.code == REMEDIATION_HEAD_MISMATCH
    assert "workspace identity" in str(exc.value)


def test_workflow_owned_remediation_rejects_missing_materialization_evidence(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """Regression for workflow mm:e231ca44-2322-40a0-9142-13420f2591ee."""

    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(_remediation_head_payload())
    )

    with pytest.raises(RemediationHeadError) as exc:
        mock_run_workflow._validate_remediation_workspace_materialization(
            "remediation-1"
        )

    assert exc.value.code == REMEDIATION_HEAD_RESTORE_INVALID
    assert "not checkpointed before execution" in str(exc.value)


def test_existing_managed_session_supplies_remediation_checkpoint_locator(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later managed step can checkpoint the workflow-scoped workspace."""

    mock_run_workflow._codex_session_binding = CodexManagedSessionBinding(
        workflowId="session-workflow",
        agentRunId="wf-1",
        sessionId="sess:wf-1:codex_cli",
        sessionEpoch=2,
        runtimeId="codex_cli",
        executionProfileRef="codex_openai_oauth",
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_RUNTIME_EXECUTION_CAPABILITIES_PATCH,
            RUN_MANAGED_SESSION_CHECKPOINT_LOCATOR_PATCH,
        },
    )

    mock_run_workflow._record_step_workspace_capture_input(
        "remediation-1",
        {"runtime": {"mode": "codex_cli"}},
    )

    capture_input = mock_run_workflow._step_workspace_capture_inputs[
        "remediation-1"
    ]
    assert capture_input["workspaceLocator"] == {
        "kind": "managed_runtime",
        "runtimeId": "codex_cli",
        "agentRunId": "wf-1",
        "relativePath": ".",
    }
    assert capture_input["captureAuthority"] == "managed_runtime"


def test_existing_managed_session_keeps_prior_checkpoint_shape_during_replay(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Histories without the locator patch retain their recorded commands."""

    mock_run_workflow._codex_session_binding = CodexManagedSessionBinding(
        workflowId="session-workflow",
        agentRunId="wf-1",
        sessionId="sess:wf-1:codex_cli",
        runtimeId="codex_cli",
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_RUNTIME_EXECUTION_CAPABILITIES_PATCH,
    )

    mock_run_workflow._record_step_workspace_capture_input(
        "remediation-1",
        {"runtime": {"mode": "codex_cli"}},
    )

    capture_input = mock_run_workflow._step_workspace_capture_inputs[
        "remediation-1"
    ]
    assert "workspaceLocator" not in capture_input


def test_remediation_head_uses_archive_not_git_patch_checkpoint(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._remediation_loop_runtime = {"mode": "omnigent"}
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "initial-verification": {
            "after_execution": {
                "checkpointRef": "art_patch_checkpoint",
                "workspaceKind": "git_patch",
                "workspaceDigest": "",
                "workspaceIdentityDigest": "sha256:" + ("c" * 64),
                "checkpointManifestRef": "art_patch_manifest",
            },
            "before_publication": {
                "checkpointRef": "art_archive_checkpoint",
                "workspaceArchiveRef": "art_workspace_archive",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:archive-candidate",
                "workspaceIdentityDigest": "sha256:" + ("c" * 64),
                "checkpointManifestRef": "art_archive_manifest",
            },
        }
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH
        ),
    )

    evidence = mock_run_workflow._canonical_remediation_checkpoint_evidence(
        "initial-verification"
    )

    assert evidence == {
        "checkpointRef": "artifact://art_workspace_archive",
        "workspaceDigest": "sha256:archive-candidate",
        "workspaceIdentityDigest": "sha256:" + ("c" * 64),
        "checkpointManifestRef": "artifact://art_archive_manifest",
    }


def test_omnigent_remediation_restores_head_before_agent_launch(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = {
        "id": "remediation-1",
        "tool": {"type": "agent_runtime", "name": "omnigent"},
        "annotations": {
            "remediationLoopId": "issue-implementation-remediation",
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {
            "runtime": {
                "mode": "omnigent",
                "executionProfileRef": "opencode-zen-free",
            },
        },
    }
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(_remediation_head_payload())
    )
    mock_run_workflow._remediation_loop_runtime = {"mode": "omnigent"}
    node_inputs = dict(node["inputs"])
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=node,
        node_inputs=node_inputs,
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH,
        },
    )

    restore_ref = (
        mock_run_workflow._trusted_omnigent_remediation_checkpoint_restore_ref(
            node=node,
            node_inputs=node_inputs,
        )
    )
    request = mock_run_workflow._build_agent_execution_request(
        node_inputs=node_inputs,
        node_id="remediation-1",
        tool_name="omnigent",
        workflow_parameters={},
        trusted_remediation_checkpoint_restore_ref=restore_ref,
    )

    assert restore_ref == "artifact://workspace/C0"
    assert request.workspace_spec["workspaceCheckpointRestoreRef"] == restore_ref
    assert not mock_run_workflow._remediation_workspace_materialization_required(
        node
    )


@pytest.mark.parametrize("runtime", ["codex_cli", "claude_code"])
@pytest.mark.parametrize("shared_recovery", [False, True])
@pytest.mark.parametrize("explicit_scratch", [False, True])
@pytest.mark.parametrize("checkpoint_source_patch", [False, True])
def test_shared_pool_successor_keeps_its_trusted_checkpoint(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    shared_recovery: bool,
    explicit_scratch: bool,
    checkpoint_source_patch: bool,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda marker: {
            "run-shared-step-recovery-v1": shared_recovery,
            "run-shared-step-checkpoint-source-v1": checkpoint_source_patch,
        }.get(marker, True),
    )
    inputs = {
        "runtime": {"mode": runtime, "profileSelector": {"tagsAll": ["accepted"]}},
        "instructions": "Preserve the saved edits.",
    }
    if explicit_scratch:
        inputs["workspaceSpec"] = {"workspaceSource": {"kind": "scratch"}}
    args = dict(
        node_inputs=inputs,
        node_id="work",
        tool_name=runtime,
        workflow_parameters={},
        step_execution=2,
        trusted_remediation_checkpoint_restore_ref="artifact://art_verified_child_save",
    )
    if not shared_recovery:
        with pytest.raises(ValueError, match="requires external/omnigent"):
            mock_run_workflow._build_agent_execution_request(**args)
        return
    request = mock_run_workflow._build_agent_execution_request(**args)
    assert request.agent_kind == "managed"
    assert request.agent_id == runtime
    assert request.workspace_spec["workspaceCheckpointRestoreRef"] == "artifact://art_verified_child_save"
    assert request.parameters["metadata"]["moonmind"]["sharedCheckpointRequired"] is True
    assert request.profile_selector.tags_all == ["accepted"]
    assert "metadata" not in inputs
    if explicit_scratch:
        assert inputs["workspaceSpec"]["workspaceSource"] == {"kind": "scratch"}
    if explicit_scratch and not checkpoint_source_patch:
        assert request.workspace_spec["workspaceSource"] == {"kind": "scratch"}
    else:
        from moonmind.omnigent.workspace_sources import compile_workspace_source

        assert "workspaceSource" not in request.workspace_spec
        source = compile_workspace_source(request.workspace_spec)
        assert source.checkpoint_ref == "artifact://art_verified_child_save"


def test_authored_native_checkpoint_does_not_claim_shared_recovery(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda marker: True)
    request = mock_run_workflow._build_agent_execution_request(
        node_inputs={
            "runtime": {"mode": "codex_cli"},
            "workspaceSpec": {"workspaceCheckpointRestoreRef": "artifact://authored/save"},
        },
        node_id="work", tool_name="codex_cli", workflow_parameters={}, step_execution=1,
    )
    assert request.workspace_spec["workspaceCheckpointRestoreRef"] == "artifact://authored/save"
    assert not request.parameters.get("metadata", {}).get("moonmind", {}).get("sharedCheckpointRequired")


def test_initial_omnigent_verifier_restores_latest_candidate_before_launch(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = _loop_controller_node(_dynamic_loop_spec_payload())
    controller["tool"] = {"type": "agent_runtime", "name": "omnigent"}
    controller["inputs"]["runtime"] = {"mode": "omnigent"}
    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[controller]
    )
    mock_run_workflow._step_ledger_rows = [
        {
            "logicalStepId": "implementation",
            "status": "completed",
            "annotations": {"issueImplementRole": "issue-implementation"},
        },
        {
            "logicalStepId": "initial-verification",
            "status": "executing",
            "annotations": {},
        },
    ]
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "implementation": {
            "before_publication": {
                "checkpointRef": "art_implementation_checkpoint",
                "workspaceArchiveRef": "art_implementation_archive",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:implementation-candidate",
                "workspaceIdentityDigest": "sha256:" + ("b" * 64),
                "checkpointManifestRef": "art_implementation_manifest",
            }
        }
    }
    node = {
        "id": "initial-verification",
        "tool": {"type": "agent_runtime", "name": "omnigent"},
        "inputs": {
            "runtime": {"mode": "omnigent"},
            "selectedSkill": "moonspec-verify",
        },
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH,
            RUN_OMNIGENT_INITIAL_VERIFICATION_CHECKPOINT_RESTORE_PATCH,
        },
    )

    restore_ref = (
        mock_run_workflow._initial_omnigent_verification_checkpoint_restore_ref(
            node=node
        )
    )
    request = mock_run_workflow._build_agent_execution_request(
        node_inputs=dict(node["inputs"]),
        node_id=node["id"],
        tool_name="omnigent",
        workflow_parameters={},
        trusted_remediation_checkpoint_restore_ref=restore_ref,
    )

    assert restore_ref == "artifact://art_implementation_archive"
    assert request.workspace_spec["workspaceCheckpointRestoreRef"] == restore_ref


def test_omnigent_publication_handoff_restores_verified_remediation_head(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = {
        "id": "publish-pr",
        "tool": {"type": "agent_runtime", "name": "omnigent"},
        "annotations": {"issueImplementRole": "pull-request-handoff"},
        "inputs": {"runtime": {"mode": "omnigent"}},
    }
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(
            _remediation_head_payload(checkpoint="C1", version=2)
        )
    )
    mock_run_workflow._remediation_loop_runtime = {"mode": "omnigent"}
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == "run-omnigent-publication-checkpoint-restore-v1"
        ),
    )

    restore_ref = (
        mock_run_workflow._omnigent_publication_checkpoint_restore_ref(
            node=node,
            node_inputs=node["inputs"],
        )
    )
    request = mock_run_workflow._build_agent_execution_request(
        node_inputs=dict(node["inputs"]),
        node_id=node["id"],
        tool_name="omnigent",
        workflow_parameters={},
        trusted_remediation_checkpoint_restore_ref=restore_ref,
    )

    assert restore_ref == "artifact://workspace/C1"
    assert request.workspace_spec["workspaceCheckpointRestoreRef"] == restore_ref


def test_omnigent_publication_handoff_restores_implementation_without_remediation(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = {
        "id": "publish-pr",
        "tool": {"type": "agent_runtime", "name": "omnigent"},
        "annotations": {"issueImplementRole": "pull-request-handoff"},
        "inputs": {"runtime": {"mode": "omnigent"}},
    }
    mock_run_workflow._remediation_loop_runtime = {"mode": "omnigent"}
    mock_run_workflow._step_ledger_rows = [
        {
            "logicalStepId": "implementation",
            "status": "completed",
            "annotations": {"issueImplementRole": "issue-implementation"},
        },
        {
            "logicalStepId": "initial-verification",
            "status": "completed",
            "annotations": {"issueImplementRole": "moonspec-verification-gate"},
        },
        {
            "logicalStepId": "publish-pr",
            "status": "executing",
            "annotations": {"issueImplementRole": "pull-request-handoff"},
        },
    ]
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "implementation": {
            "before_publication": {
                "checkpointRef": "art_implementation_checkpoint",
                "workspaceArchiveRef": "art_implementation_archive",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:implementation-candidate",
                "workspaceIdentityDigest": "sha256:" + ("b" * 64),
                "checkpointManifestRef": "art_implementation_manifest",
            }
        }
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            "run-omnigent-publication-checkpoint-restore-v1",
            RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH,
        },
    )

    restore_ref = (
        mock_run_workflow._omnigent_publication_checkpoint_restore_ref(
            node=node,
            node_inputs=node["inputs"],
        )
    )

    assert restore_ref == "artifact://art_implementation_archive"


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_declared", [False, True])
@pytest.mark.parametrize("repair_admitted", [False, True])
@pytest.mark.parametrize("unverified, current", [(False, True), (True, True), (True, False)])
async def test_issue_implement_status_handoff_creates_pr_from_accepted_remote_head(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    unverified_publication_gate,
    unverified: bool,
    current: bool,
    completion_declared: bool,
    repair_admitted: bool,
) -> None:
    if completion_declared:
        mock_run_workflow._trusted_issue_context = {
            "trustedSource": "moonmind.github.get_issue",
            "issue": {"repository": "MoonLadderStudios/MoonMind", "number": 3815,
                      "body": "Completion depends on #3814."},
        }
    if repair_admitted:
        mock_run_workflow._trusted_issue_context = {
            **(mock_run_workflow._trusted_issue_context or {}),
            "mergedVerificationSubject": {"prUrl": "https://github.com/MoonLadderStudios/MoonMind/pull/7"},
        }
        mock_run_workflow._publish_context["mergedVerificationRepairAdmitted"] = True
    if unverified:
        mock_run_workflow._publish_context["moonSpecGate"] = unverified_publication_gate
    monkeypatch.setattr(
        run_workflow_module.workflow, "patched",
        lambda key: (
            current if key == "run-unverified-issue-reference-v1"
            else _all_patches_except_empty_skillset(key)
        ),
    )
    mock_run_workflow._repo = "MoonLadderStudios/MoonMind"
    mock_run_workflow._assessment_context = {
        "assessmentVerdict": "PARTIALLY_IMPLEMENTED",
        "assessmentArtifactRef": "art_assessment",
    }
    mock_run_workflow._record_accepted_published_head(
        {
            "acceptedRepositoryEvidence": {
                "publicationAuthorized": True,
                "candidateContaminated": False,
                "pushStatus": "pushed",
                "branch": "moonmind-job-50a4d228",
                "headSha": "4e11c2fed" + ("0" * 30),
                "baseBranch": "main",
            }
        }
    )
    execute_activity = AsyncMock(
        return_value={
            "url": "https://github.com/MoonLadderStudios/MoonMind/pull/3912",
            "summary": "Created pull request.",
        }
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        execute_activity,
    )
    parameters = {
        "publishMode": "pr",
        "workflow": {
            "title": "Implement GitHub issue 3815",
            "publish": {
                "prBaseBranch": "main",
                "prBody": "Does not fix #17. Closes MoonLadderStudios/MoonMind#3815",
            },
            "inputs": {
                "github_issue": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "number": 3815,
                }
            },
        },
    }

    url = await mock_run_workflow._ensure_issue_implement_pr_before_status(
        node={
            "id": "finalize-status",
            "annotations": {"issueImplementRole": "code-review-handoff"},
        },
        parameters=parameters,
    )

    assert url == "https://github.com/MoonLadderStudios/MoonMind/pull/3912"
    if unverified:
        assert execute_activity.await_count == 2
        assert execute_activity.await_args_list[1].args[0] == "repo.sync_pr_unverified_criteria"
    else:
        execute_activity.assert_awaited_once()
    activity_type, payload = execute_activity.await_args_list[0].args
    assert activity_type == "repo.create_pr"
    assert payload["repo"] == "MoonLadderStudios/MoonMind"
    assert payload["head"] == "moonmind-job-50a4d228"
    assert payload["base"] == "main"
    assert "MoonLadderStudios/MoonMind#3815" in payload["title"]
    if unverified and current:
        assert "Needs a GPU render host" in payload["body"]
    if (unverified and current) or completion_declared:
        assert "Closes MoonLadderStudios/MoonMind#3815" not in payload["body"]
        assert "fix #17" not in payload["body"]
        assert payload["body"].splitlines()[-1] == "Refs MoonLadderStudios/MoonMind#3815"
    else:
        assert payload["body"].splitlines()[-1] == "Closes MoonLadderStudios/MoonMind#3815"
    assert mock_run_workflow._publish_status == "published"
    assert mock_run_workflow._publish_context["pullRequestUrl"] == url
    assert mock_run_workflow._accepted_published_base_branch() == "main"


@pytest.mark.asyncio
@pytest.mark.parametrize("patch_enabled", [False, True])
async def test_issue_search_pr_is_titled_from_trusted_source_issue(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    patch_enabled: bool,
) -> None:
    search_text = "Resolve one eligible open issue created by the GitHub account"
    monkeypatch.setattr(
        run_workflow_module.workflow, "patched", lambda _patch_id: patch_enabled
    )
    mock_run_workflow._repo = "MoonLadderStudios/MoonMind"
    # Native publication runs while the live summary is still transient; the
    # completed step's result is the recorded operator summary.
    mock_run_workflow._summary = "Executing plan step 4/6"
    mock_run_workflow._operator_summary = "Reconciled retargeted PR bases."
    mock_run_workflow._assessment_context = {
        "assessmentVerdict": "PARTIALLY_IMPLEMENTED",
        "assessmentArtifactRef": "art_assessment",
    }
    mock_run_workflow._trusted_issue_context = {
        "trustedSource": "moonmind.github.get_issue",
        "issue": {
            "repository": "MoonLadderStudios/MoonMind",
            "number": 4443,
            "title": "Resume the same candidate PR; fixes #12, Closes: o/r#3",
            "url": "https://github.com/MoonLadderStudios/MoonMind/issues/4443",
        },
    }
    mock_run_workflow._record_accepted_published_head(
        {
            "acceptedRepositoryEvidence": {
                "publicationAuthorized": True,
                "candidateContaminated": False,
                "pushStatus": "pushed",
                "branch": "moonmind-job-4443",
                "headSha": "4e11c2fed" + ("0" * 30),
                "baseBranch": "main",
            }
        }
    )
    execute_activity = AsyncMock(
        return_value={"url": "https://github.com/MoonLadderStudios/MoonMind/pull/9"}
    )
    monkeypatch.setattr(
        run_workflow_module.workflow, "execute_activity", execute_activity
    )

    await mock_run_workflow._ensure_issue_implement_pr_before_status(
        node={"annotations": {"issueImplementRole": "code-review-handoff"}},
        parameters={
            "publishMode": "pr",
            "workflow": {
                "instructions": search_text,
                "publish": {"prBaseBranch": "main"},
            },
        },
    )

    payload = execute_activity.await_args.args[1]
    if not patch_enabled:
        # Retained histories keep the title they recorded.
        assert payload["title"].startswith(search_text)
        return
    # A squash merge reuses the title, so neither text may close other issues.
    neutral = "Resume the same candidate PR; fixes issue #12, Closes: issue o/r#3"
    assert payload["title"] == f"MoonLadderStudios/MoonMind#4443: {neutral}"
    assert search_text not in payload["body"]
    assert payload["body"].startswith(
        f"Source issue: MoonLadderStudios/MoonMind#4443 {neutral}"
    )
    assert "Reconciled retargeted PR bases." in payload["body"]
    assert "Executing plan step" not in payload["body"]
    assert payload["body"].splitlines()[-1] == (
        "Closes MoonLadderStudios/MoonMind#4443"
    )


@pytest.mark.asyncio
async def test_issue_implement_status_handoff_does_not_create_pr_for_fully_implemented_issue(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._assessment_context = {
        "assessmentVerdict": "FULLY_IMPLEMENTED",
        "assessmentArtifactRef": "art_assessment",
    }
    execute_activity = AsyncMock()
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_activity",
        execute_activity,
    )

    url = await mock_run_workflow._ensure_issue_implement_pr_before_status(
        node={
            "annotations": {"issueImplementRole": "code-review-handoff"},
        },
        parameters={"publishMode": "pr"},
    )

    assert url is None
    execute_activity.assert_not_awaited()


@pytest.mark.parametrize("patch_enabled", [False, True])
def test_search_issue_identity_preserves_historical_publication_payloads(
    mock_run_workflow, monkeypatch, patch_enabled
):
    mock_run_workflow._record_trusted_issue_context(
        {
            "trustedSource": "moonmind.github.get_issue",
            "issue": {"repository": "org/repo", "number": 3963},
        }
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_enabled
        and patch_id == RUN_TRUSTED_GITHUB_ISSUE_IDENTITY_PATCH,
    )
    assert mock_run_workflow._github_issue_ref_from_parameters({}) == (
        "org/repo#3963" if patch_enabled else None
    )
    assert mock_run_workflow._canonical_github_issue_from_parameters({}) == (
        {"repository": "org/repo", "issueNumber": 3963} if patch_enabled else None
    )
    # Explicit issue input retains the same identity on both history paths.
    explicit = {
        "workflow": {
            "inputs": {
                "github_issue": {"repository": "org/repo", "number": 123},
            }
        }
    }
    assert (
        mock_run_workflow._github_issue_ref_from_parameters(explicit) == "org/repo#123"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["", "UNKNOWN", "BLOCKED", "NEW_PROVIDER_STATUS"])
async def test_issue_handoff_does_not_infer_publication_from_unknown_assessment(
    mock_run_workflow, monkeypatch, verdict
):
    mock_run_workflow._assessment_context = {"assessmentVerdict": verdict}
    create_pr = AsyncMock()
    monkeypatch.setattr(run_workflow_module.workflow, "execute_activity", create_pr)
    assert (
        await mock_run_workflow._ensure_issue_implement_pr_before_status(
            node={"annotations": {"issueImplementRole": "code-review-handoff"}},
            parameters={"publishMode": "pr"},
        )
        is None
    )
    create_pr.assert_not_awaited()


def test_partial_issue_implementation_no_commits_cannot_satisfy_pr_handoff(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._canonical_no_commit_outcome_enabled = True
    mock_run_workflow._assessment_context = {
        "assessmentVerdict": "PARTIALLY_IMPLEMENTED",
        "assessmentArtifactRef": "art_assessment",
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_ISSUE_IMPLEMENT_PR_HANDOFF_AUTHORITY_PATCH,
    )
    parameters = {
        "publishMode": "pr",
        "workflow": {
            "appliedStepTemplates": [
                {"slug": "github-issue-implement", "version": "1.0.0"},
            ],
        },
    }

    mock_run_workflow._record_publish_result(
        parameters=parameters,
        execution_result={"outputs": {"push_status": "no_commits"}},
    )

    assert mock_run_workflow._publish_status == "skipped"
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters=parameters
    )
    assert status == "failed"
    assert "no publishable diff was produced" in message
    assert publish_failure is True


def test_omnigent_remediation_attempt_inherits_controller_workspace_source(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = _loop_controller_node(_dynamic_loop_spec_payload())
    controller["tool"] = {"type": "agent_runtime", "name": "omnigent"}
    controller["inputs"] = {
        "runtime": {
            "mode": "omnigent",
            "executionProfileRef": "opencode-zen-free",
        },
        "repository": "MoonLadderStudios/MoonMind",
        "repositoryTarget": {
            "provider": "git",
            "connectionRef": "repository-connection:git-exact",
            "repository": {"name": "MoonLadderStudios/MoonMind"},
            "branch": {"name": "main"},
        },
        "startingBranch": "main",
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH
        ),
    )

    mock_run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[controller]
    )
    remediation, verification = mock_run_workflow._materialize_remediation_attempt(
        ordinal=1
    )

    for attempt_node in (remediation, verification):
        assert attempt_node["inputs"]["runtime"]["workspaceSpec"] == {
            "repository": "MoonLadderStudios/MoonMind",
            "repositoryTarget": {
                "provider": "git",
                "connectionRef": "repository-connection:git-exact",
                "repository": {"name": "MoonLadderStudios/MoonMind"},
                "branch": {"name": "main"},
            },
            "startingBranch": "main",
        }


def test_omnigent_dynamic_verifier_restores_advanced_workspace_head(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = {
        "id": "verification-1",
        "tool": {"type": "agent_runtime", "name": "omnigent"},
        "annotations": {
            "remediationLoopId": "loop-3473",
            "issueImplementRole": "moonspec-verification-gate",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {
            "runtime": {"mode": "omnigent"},
            "remediationWorkspaceHeadRef": "artifact://workspace/C1",
        },
    }
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(
            _remediation_head_payload(checkpoint="C1", version=2)
        )
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: (
            patch_id == RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH
        ),
    )

    restore_ref = (
        mock_run_workflow._trusted_omnigent_remediation_checkpoint_restore_ref(
            node=node,
            node_inputs=node["inputs"],
        )
    )
    request = mock_run_workflow._build_agent_execution_request(
        node_inputs=dict(node["inputs"]),
        node_id=node["id"],
        tool_name="omnigent",
        workflow_parameters={},
        trusted_remediation_checkpoint_restore_ref=restore_ref,
    )

    assert restore_ref == "artifact://workspace/C1"
    assert request.workspace_spec["workspaceCheckpointRestoreRef"] == restore_ref


def test_omnigent_remediation_accepts_capture_from_restored_sandbox(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node = {
        "id": "remediation-1",
        "tool": {"type": "agent_runtime", "name": "omnigent"},
        "annotations": {
            "remediationLoopId": "loop-3473",
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 1,
        },
        "inputs": {"runtime": {"mode": "omnigent"}},
    }
    mock_run_workflow._remediation_workspace_head = (
        RemediationWorkspaceHead.model_validate(_remediation_head_payload())
    )
    mock_run_workflow._remediation_loop_runtime = {"mode": "omnigent"}
    node_inputs = dict(node["inputs"])
    mock_run_workflow._inject_remediation_workspace_baseline(
        node=node,
        node_inputs=node_inputs,
    )
    mock_run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        "remediation-1": {
            "before_publication": {
                "checkpointRef": "art_checkpoint_envelope",
                "workspaceArchiveRef": "art_restored_sandbox_archive",
                "workspaceKind": "worktree_archive",
                "workspaceDigest": "sha256:remediated-candidate",
                "workspaceIdentityDigest": "sha256:" + ("d" * 64),
                "checkpointManifestRef": "art_restored_sandbox_manifest",
            }
        }
    }
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_WORKFLOW_OWNED_REMEDIATION_HEAD_PATCH,
            RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH,
        },
    )

    mock_run_workflow._advance_remediation_workspace_head(
        node=node,
        node_inputs=node_inputs,
        execution_result={"outputs": {}},
        step_execution_id="wf:run:remediation-1:execution:1",
    )

    head = mock_run_workflow._remediation_workspace_head
    assert head is not None
    assert head.head_checkpoint_ref == "artifact://art_restored_sandbox_archive"
    assert head.head_workspace_digest == "sha256:remediated-candidate"
    assert head.head_attempt_ordinal == 1


def test_remediation_step_rejects_root_fallback_after_workflow_head_is_owned(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    node = {
        "id": "remediation-2",
        "annotations": {
            "issueImplementRole": "moonspec-remediation",
            "moonSpecRemediationAttempt": 2,
        },
        "inputs": {},
    }
    mock_run_workflow._remediation_workspace_head = RemediationWorkspaceHead.model_validate(
        _remediation_head_payload(checkpoint="C1", version=2)
    )
    inputs = {"remediationWorkspaceHead": _remediation_head_payload()}

    with pytest.raises(RemediationHeadError) as exc:
        mock_run_workflow._inject_remediation_workspace_baseline(
            node=node, node_inputs=inputs
        )

    assert exc.value.code == REMEDIATION_HEAD_MISMATCH


def test_moonspec_verify_gate_detects_issue_implement_remediation_role(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    ordered_nodes = [
        {
            "id": "verify-1",
            "inputs": {
                "title": "Verify implementation",
                "selectedSkill": "moonspec-verify",
            },
        },
        {
            "id": "remediate-1",
            "annotations": {"issueImplementRole": "moonspec-remediation"},
            "skill": {"id": "auto"},
            "inputs": {"title": "Remediate verification gaps"},
        },
    ]

    assert mock_run_workflow._has_remaining_moonspec_remediation_step(
        ordered_nodes=ordered_nodes,
        current_index=0,
    )


def test_moonspec_verify_gate_detects_unannotated_issue_implement_remediation_title(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mock_run_workflow,
        "_moonspec_title_remediation_detection_enabled",
        lambda: True,
    )
    ordered_nodes = [
        {
            "id": "verify-implementation",
            "inputs": {
                "title": "Verify implementation",
                "selectedSkill": "moonspec-verify",
            },
        },
        {
            "id": "remediate-1",
            "skill": {"id": "auto"},
            "inputs": {"title": "Remediate verification gaps — attempt 1 of 6"},
        },
    ]

    assert mock_run_workflow._has_remaining_moonspec_remediation_step(
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    assert mock_run_workflow._moonspec_remediation_attempt_metadata(
        ordered_nodes[1]
    ) == (1, 6)


def test_moonspec_verify_gate_skips_unannotated_remediation_gate_after_pass(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mock_run_workflow,
        "_moonspec_title_remediation_detection_enabled",
        lambda: True,
    )
    verify_node = {
        "id": "verify-remediation-1",
        "skill": {"id": "moonspec-verify"},
        "inputs": {"title": "Verify remediation attempt 1 of 6"},
    }
    mock_run_workflow._moonspec_gate_verdict = "FULLY_IMPLEMENTED"

    reason = mock_run_workflow._moonspec_remediation_loop_skip_reason(
        verify_node,
        tool_name="moonspec-verify",
        node_inputs=verify_node["inputs"],
    )

    assert reason == (
        "Skipped MoonSpec remediation loop step because verification already "
        "passed with verdict FULLY_IMPLEMENTED."
    )


def test_moonspec_verify_gate_degrades_report_only_markdown(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "lastAssistantText": (
                "# MoonSpec Verification Report\n\n"
                "**Feature**: MM-1099\n"
                "**Verdict**: `FULLY_IMPLEMENTED`\n"
                "**Confidence**: HIGH\n"
            ),
            "operator_summary": "stale session text from an earlier step",
            "diagnosticsRef": "art_verify_report",
        },
    )

    gate_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert gate_context["verdict"] == "NO_DETERMINATION"
    assert gate_context["summary"] == (
        "MoonSpec verification report was present but structured gate output "
        "was missing."
    )
    assert gate_context["diagnosticsRef"] == "art_verify_report"
    assert gate_context["invalid"] is True
    assert gate_context["degraded"] is True
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True


def test_moonspec_verify_gate_report_only_markdown_ignores_stale_operator_summary(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "lastAssistantText": (
                "# MoonSpec Verification Report\n\n"
                "**Feature**: MM-1099\n"
                "**Verdict**: ADDITIONAL_WORK_NEEDED\n"
                "**Confidence**: MEDIUM\n"
            ),
            "operator_summary": "stale Jira updater transcript",
            "diagnosticsRef": "art_verify_report",
        },
    )

    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    blocked_message = mock_run_workflow._plan_blocked_message or ""
    assert "NO_DETERMINATION" in blocked_message
    assert "structured gate output was missing" in blocked_message
    assert "stale Jira updater transcript" not in blocked_message
    assert "art_verify_report" in blocked_message


def test_moonspec_verify_gate_records_nested_summary_and_report(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="tpl:jira-orchestrate:1.0.0:13:verify",
        outputs={
            "verification": {
                "verdict": "ADDITIONAL_WORK_NEEDED",
                "operator_summary": "Nested verifier summary.",
                "diagnostics_ref": "art_nested_verify_report",
                "gateResultRef": "art_nested_gate_result",
            }
        },
    )

    gate_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert gate_context["summary"] == "Nested verifier summary."
    assert gate_context["diagnosticsRef"] == "art_nested_verify_report"
    assert gate_context["gateResultRef"] == "art_nested_gate_result"
    assert gate_context["recommendedNextAction"] == "reattempt_current_step"
    assert gate_context["invalid"] is False
    assert gate_context["degraded"] is False


def test_moonspec_verify_gate_fails_closed_for_verdict_looking_prose_output(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "operator_summary": (
                "Verdict: ADDITIONAL_WORK_NEEDED. The implementation still has "
                "unchecked gaps."
            ),
            "diagnostics_ref": "art_verify_prose_only",
        },
    )

    gate_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert gate_context["verdict"] == "NO_DETERMINATION"
    assert gate_context["recommendedNextAction"] == "blocked"
    assert gate_context["invalid"] is True
    assert gate_context["degraded"] is True
    assert gate_context["diagnosticsRef"] == "art_verify_prose_only"
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    assert "NO_DETERMINATION" in (mock_run_workflow._plan_blocked_message or "")


def test_moonspec_verify_default_artifact_path_is_added_to_parameters(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    parameters: dict[str, Any] = {"verify_artifact_path": ""}

    mock_run_workflow._ensure_moonspec_verify_parameters(
        parameters=parameters,
        node_inputs={"inputs": {}},
        node_id="tpl:jira-orchestrate:11:e7cc7ca9",
    )

    assert parameters["verify_artifact_path"] == (
        "var/artifacts/moonspec-verify/"
        "tpl-jira-orchestrate-11-e7cc7ca9.json"
    )


def test_moonspec_verify_artifact_path_uses_nested_skill_args(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    parameters: dict[str, Any] = {}

    mock_run_workflow._ensure_moonspec_verify_parameters(
        parameters=parameters,
        node_inputs={"inputs": {"verifyArtifactPath": "var/artifacts/custom.json"}},
        node_id="verify-final",
    )

    assert parameters["verify_artifact_path"] == "var/artifacts/custom.json"


def test_moonspec_verify_blocked_attempt_one_stops_with_remaining_budget(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    ordered_nodes = [
        {
            "id": "verify-1",
            "inputs": {
                "title": "Verify remediation attempt 1 of 6",
                "selectedSkill": "moonspec-verify",
            },
        },
        {
            "id": "remediate-2",
            "annotations": {"jiraOrchestrateRole": "moonspec-remediation"},
            "skill": {"id": "moonspec-implement"},
            "inputs": {"title": "Remediate remaining gaps — attempt 2 of 6"},
        },
    ]

    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-1",
        outputs={
            "verdict": "BLOCKED",
            "operator_summary": "UE Docker sidecar is not reachable.",
            "diagnostics_ref": "art_verify_blocked",
        },
    )

    assert mock_run_workflow._has_remaining_moonspec_remediation_step(
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    assert mock_run_workflow._normalize_moonspec_verify_verdict(
        mock_run_workflow._moonspec_gate_verdict
    ) == "BLOCKED"
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    assert mock_run_workflow._publish_status == "not_required"
    assert mock_run_workflow._publish_context["publicationBlockedBy"] == (
        "moonspec_verify"
    )
    assert "UE Docker sidecar is not reachable" in (
        mock_run_workflow._plan_blocked_message or ""
    )


def test_moonspec_verify_gate_degrades_unknown_verdict_to_no_determination(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-1",
        outputs={
            "verdict": "UNREAL_VALIDATION_ENVIRONMENT_MISSING",
            "operator_summary": "Verifier returned an unsupported environment verdict.",
            "diagnostics_ref": "art_unknown_verdict",
        },
    )

    gate_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert gate_context["verdict"] == "NO_DETERMINATION"
    assert gate_context["recommendedNextAction"] == "blocked"
    assert gate_context["invalid"] is True
    assert gate_context["degraded"] is True
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    assert "NO_DETERMINATION" in (mock_run_workflow._plan_blocked_message or "")
    assert "art_unknown_verdict" in (mock_run_workflow._plan_blocked_message or "")


def test_moonspec_verify_gate_accepts_fully_implemented_publish(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="tpl:jira-orchestrate:1.0.0:13:verify",
        outputs={"verdict": "FULLY_IMPLEMENTED"},
    )

    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is False
    assert mock_run_workflow._publish_context["moonSpecGate"]["verdict"] == (
        "FULLY_IMPLEMENTED"
    )


def test_moonspec_gate_downgrade_reason_surfaces_in_blocking_message(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    # Regression: an approving verifier report with a non-canonical
    # recommendedNextAction must explain the downgrade instead of surfacing
    # an unexplained NO_DETERMINATION.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "moonSpecVerify": {
                "verdict": "FULLY_IMPLEMENTED",
                "recommendedNextAction": "create_pull_request",
                "summary": "Issue fully implemented after remediation.",
            },
            "diagnostics_ref": "art_verify_report",
        },
    )

    gate_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert gate_context["verdict"] == "NO_DETERMINATION"
    assert "create_pull_request" in gate_context["downgradeReason"]
    assert "FULLY_IMPLEMENTED" in gate_context["downgradeReason"]

    reason = mock_run_workflow._blocking_moonspec_gate_reason()
    assert reason is not None
    assert "FULLY_IMPLEMENTED" in reason
    assert "create_pull_request" in reason
    assert "art_verify_report" in reason


def test_moonspec_contract_repair_feedback_for_degraded_verify_output(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    execution_result = {
        "outputs": {
            "moonSpecVerify": {
                "verdict": "FULLY_IMPLEMENTED",
                "recommendedNextAction": "create_pull_request",
            }
        }
    }

    feedback = mock_run_workflow._moonspec_verify_contract_repair_feedback(
        execution_result=execution_result,
        tool_name="auto",
        node_inputs={"selectedSkill": "moonspec-verify"},
    )
    assert feedback is not None
    assert "create_pull_request" in feedback
    assert "reattempt_current_step" in feedback
    assert "FULLY_IMPLEMENTED" in feedback

    # Contract-clean verify output requires no repair.
    assert (
        mock_run_workflow._moonspec_verify_contract_repair_feedback(
            execution_result={
                "outputs": {
                    "moonSpecVerify": {
                        "verdict": "FULLY_IMPLEMENTED",
                        "recommendedNextAction": "advance",
                    }
                }
            },
            tool_name="auto",
            node_inputs={"selectedSkill": "moonspec-verify"},
        )
        is None
    )

    # Non-verify steps never trigger contract repair, even with odd outputs.
    assert (
        mock_run_workflow._moonspec_verify_contract_repair_feedback(
            execution_result=execution_result,
            tool_name="auto",
            node_inputs={"selectedSkill": "jira-issue-updater"},
        )
        is None
    )


def test_moonspec_report_recovery_repairs_at_most_once(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4472 R2: a malformed final report gets at
    most one report-only correction. Retained histories keep the legacy
    budget instead of gaining new scheduling on replay."""
    from moonmind.workflows.temporal.workflows.run import (
        _MOONSPEC_GATE_CONTRACT_REPAIR_MAX_ATTEMPTS,
    )

    assert _MOONSPEC_GATE_CONTRACT_REPAIR_MAX_ATTEMPTS == 2
    assert mock_run_workflow._moonspec_contract_repair_max_attempts() == 2

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        == run_workflow_module.RUN_MOONSPEC_VERIFY_REPORT_RECOVERY_PATCH,
    )
    assert mock_run_workflow._moonspec_contract_repair_max_attempts() == 1


def test_moonspec_contract_repair_preserves_original_findings(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    """MoonLadderStudios/MoonMind#4472 R1/R2: the bounded repair carries the
    original bounded findings as untrusted data instead of dropping them."""
    execution_result = {
        "outputs": {
            "moonSpecVerify": {
                "verdict": "FULLY_IMPLEMENTED",
                "recommendedNextAction": "create_pull_request",
                "feedback": "original verifier note",
                "issues": [
                    {
                        "severity": "error",
                        "description": "original gap",
                        "evidence": "gap evidence",
                    }
                ],
            }
        }
    }
    node_inputs = {"selectedSkill": "moonspec-verify"}
    assert (
        mock_run_workflow._moonspec_verify_contract_repair_feedback(
            execution_result=execution_result,
            tool_name="auto",
            node_inputs=node_inputs,
        )
        is not None
    )
    preserved = mock_run_workflow._moonspec_contract_repair_issues(
        execution_result=execution_result,
        tool_name="auto",
        node_inputs=node_inputs,
    )
    assert len(preserved) == 1
    assert preserved[0]["description"] == "original gap"

    assert (
        mock_run_workflow._moonspec_contract_repair_issues(
            execution_result={
                "outputs": {
                    "moonSpecVerify": {
                        "verdict": "FULLY_IMPLEMENTED",
                        "recommendedNextAction": "advance",
                    }
                }
            },
            tool_name="auto",
            node_inputs=node_inputs,
        )
        == ()
    )
    assert (
        mock_run_workflow._moonspec_contract_repair_issues(
            execution_result=execution_result,
            tool_name="auto",
            node_inputs={"selectedSkill": "jira-issue-updater"},
        )
        == ()
    )


def test_moonspec_missing_verdict_repair_end_to_end_report_only(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4472 R1/R2: a missing-verdict final report is
    repaired once through the real parser boundary without rerunning a
    business step or switching runtime/provider authority."""
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        == run_workflow_module.RUN_MOONSPEC_VERIFY_REPORT_RECOVERY_PATCH,
    )
    node_inputs = {"selectedSkill": "moonspec-verify"}
    malformed_result = {
        "outputs": {
            "moonSpecVerify": {
                "feedback": "verifier note without a verdict envelope",
                "issues": [
                    {
                        "severity": "error",
                        "description": "original gap",
                        "evidence": "gap evidence",
                    }
                ],
            }
        }
    }

    gate = mock_run_workflow._moonspec_verify_gate_result(
        malformed_result["outputs"]
    )
    assert gate.verdict == "NO_DETERMINATION"
    assert gate.invalid and gate.degraded
    assert "verdict is missing" in (gate.downgrade_reason or "")
    assert gate.recommended_next_action == "blocked"

    feedback = mock_run_workflow._moonspec_verify_contract_repair_feedback(
        execution_result=malformed_result,
        tool_name="auto",
        node_inputs=node_inputs,
    )
    assert feedback is not None
    assert "verdict is missing" in feedback
    assert "Do not modify implementation source" in feedback
    lowered = feedback.lower()
    assert "switch account" not in lowered
    assert "switch model" not in lowered
    assert "invent" not in lowered

    carried = mock_run_workflow._moonspec_contract_repair_issues(
        execution_result=malformed_result,
        tool_name="auto",
        node_inputs=node_inputs,
    )
    assert len(carried) == 1
    assert carried[0]["description"] == "original gap"

    assert mock_run_workflow._moonspec_contract_repair_max_attempts() == 1

    corrected_result = {
        "outputs": {
            "moonSpecVerify": {
                "verdict": "ADDITIONAL_WORK_NEEDED",
                "recommendedNextAction": "reattempt_current_step",
                "confidence": "medium",
                "feedback": "verifier note without a verdict envelope",
                "issues": [
                    {
                        "severity": "error",
                        "description": "original gap",
                        "evidence": "gap evidence",
                    }
                ],
            }
        }
    }
    regate = mock_run_workflow._moonspec_verify_gate_result(
        corrected_result["outputs"]
    )
    assert regate.verdict == "ADDITIONAL_WORK_NEEDED"
    assert not regate.invalid and not regate.degraded
    assert regate.recommended_next_action == "reattempt_current_step"
    assert (
        mock_run_workflow._moonspec_verify_contract_repair_feedback(
            execution_result=corrected_result,
            tool_name="auto",
            node_inputs=node_inputs,
        )
        is None
    )
    assert (
        mock_run_workflow._moonspec_contract_repair_issues(
            execution_result=corrected_result,
            tool_name="auto",
            node_inputs=node_inputs,
        )
        == ()
    )


def test_moonspec_malformed_matrix_stays_non_passing_with_diagnostics(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4472 R3: persistent malformed envelopes stay
    non-passing with actionable diagnostics; valid non-passing findings are
    preserved without repair."""
    from moonmind.workflows.skills.approval_policy import (
        step_gate_contract_violations,
    )

    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            run_workflow_module.RUN_MOONSPEC_VERIFY_REPORT_RECOVERY_PATCH,
            run_workflow_module.RUN_VERIFIER_REMEDIATION_STOP_AUTHORITY_PATCH,
        },
    )

    malformed_cases = [
        {"outputs": {}},
        {
            "outputs": {
                "moonSpecVerify": {
                    "verdict": "FULLY_IMPLEMENTED",
                    "recommendedNextAction": "blocked",
                }
            }
        },
        {
            "outputs": {
                "moonSpecVerify": {
                    "verdict": "FULLY_IMPLEMENTED",
                    "recommendedNextAction": "advance",
                    "degraded": True,
                }
            }
        },
    ]
    for case in malformed_cases:
        gate = mock_run_workflow._moonspec_verify_gate_result(case["outputs"])
        assert gate.verdict == "NO_DETERMINATION"
        assert gate.invalid or gate.degraded
        assert gate.recommended_next_action == "blocked"
        assert gate.downgrade_reason

    reasons = {
        mock_run_workflow._moonspec_verify_gate_result(
            case["outputs"]
        ).downgrade_reason
        for case in malformed_cases
    }
    assert len(reasons) == len(malformed_cases)

    assert step_gate_contract_violations(
        {
            "verdict": "FULLY_IMPLEMENTED",
            "recommendedNextAction": "advance",
        },
        require_acceptance=True,
    ) != []

    preserved = mock_run_workflow._moonspec_verify_gate_result(
        {
            "moonSpecVerify": {
                "verdict": "ADDITIONAL_WORK_NEEDED",
                "recommendedNextAction": "reattempt_current_step",
                "confidence": "medium",
            }
        }
    )
    assert preserved.verdict == "ADDITIONAL_WORK_NEEDED"
    assert not preserved.invalid and not preserved.degraded
    assert (
        mock_run_workflow._moonspec_verify_contract_repair_feedback(
            execution_result={
                "outputs": {
                    "moonSpecVerify": {
                        "verdict": "ADDITIONAL_WORK_NEEDED",
                        "recommendedNextAction": "reattempt_current_step",
                        "confidence": "medium",
                    }
                }
            },
            tool_name="auto",
            node_inputs={"selectedSkill": "moonspec-verify"},
        )
        is None
    )


def test_moonspec_native_fault_identities_preserved(
    mock_run_workflow: MoonMindRunWorkflow,  # noqa: ARG001
) -> None:
    """MoonLadderStudios/MoonMind#4472 R4: duplicate delivery reuses only the
    same committed attempt identity; changed evidence follows the normal path
    instead of inheriting another attempt's decision."""
    from moonmind.workflows.skills.approval_policy import parse_step_gate_result
    from moonmind.workflows.temporal.workflows.run import (
        resolve_committed_gate_reuse,
    )

    committed_gate = parse_step_gate_result(
        {
            "verdict": "ADDITIONAL_WORK_NEEDED",
            "recommendedNextAction": "reattempt_current_step",
            "confidence": "medium",
            "reviewProvenance": {"reviewAttemptIdentity": "attempt-1"},
        }
    )
    committed = {
        "attempt-1": {
            "payload": committed_gate.to_payload(),
            "artifactRef": "artifact://gate/attempt-1",
        }
    }
    redelivery = parse_step_gate_result(
        {
            "verdict": "FULLY_IMPLEMENTED",
            "recommendedNextAction": "advance",
            "confidence": "high",
            "reviewProvenance": {"reviewAttemptIdentity": "attempt-1"},
        }
    )
    reused = resolve_committed_gate_reuse(committed, redelivery)
    assert reused is not None
    assert reused[0].verdict == "ADDITIONAL_WORK_NEEDED"
    assert reused[1] == "artifact://gate/attempt-1"

    changed = parse_step_gate_result(
        {
            "verdict": "ADDITIONAL_WORK_NEEDED",
            "recommendedNextAction": "reattempt_current_step",
            "confidence": "medium",
            "reviewProvenance": {"reviewAttemptIdentity": "attempt-2"},
        }
    )
    assert resolve_committed_gate_reuse(committed, changed) is None


def test_moonspec_native_fault_timeout_cancel_lost_result_preserve_identities(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4472 R4/A4: timeout, cancellation, and
    lost-result deliveries preserve attempt identities, recovery-budget
    limits, accepted evidence, and publication permissions."""
    from moonmind.workflows.skills.approval_policy import parse_step_gate_result
    from moonmind.workflows.temporal.workflows.run import (
        resolve_committed_gate_reuse,
    )

    committed_gate = parse_step_gate_result(
        {
            "verdict": "ADDITIONAL_WORK_NEEDED",
            "recommendedNextAction": "reattempt_current_step",
            "confidence": "medium",
            "reviewProvenance": {"reviewAttemptIdentity": "attempt-1"},
        }
    )
    committed = {
        "attempt-1": {
            "payload": committed_gate.to_payload(),
            "artifactRef": "artifact://gate/attempt-1",
        }
    }
    mock_run_workflow._committed_review_gates = dict(committed)
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "verdict": "ADDITIONAL_WORK_NEEDED",
            "diagnostics_ref": "artifact://gate/attempt-1",
        },
    )
    assert mock_run_workflow._blocking_moonspec_gate_reason() is not None
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    assert (
        mock_run_workflow._publish_context["publicationBlockedBy"]
        == "moonspec_verify"
    )

    # Timeout: empty outputs stay non-passing with actionable diagnostics,
    # never authorize publication as verified work, and never inherit
    # another attempt's committed decision.
    timed_out = mock_run_workflow._moonspec_verify_gate_result({})
    assert timed_out.verdict == "NO_DETERMINATION"
    assert timed_out.invalid and timed_out.degraded
    assert timed_out.verdict != "FULLY_IMPLEMENTED"
    assert resolve_committed_gate_reuse(committed, timed_out) is None
    assert (
        mock_run_workflow._committed_review_gates["attempt-1"]["artifactRef"]
        == "artifact://gate/attempt-1"
    )
    assert (
        mock_run_workflow._publish_context["publicationBlockedBy"]
        == "moonspec_verify"
    )
    # The timeout consumes no report-recovery budget: new histories still
    # allow at most one report-only correction.
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        == run_workflow_module.RUN_MOONSPEC_VERIFY_REPORT_RECOVERY_PATCH,
    )
    assert mock_run_workflow._moonspec_contract_repair_max_attempts() == 1

    # Cancellation: a cancel request preserves the committed identities,
    # accepted evidence, and publication block instead of clearing them,
    # and a cancel-time duplicate still cannot upgrade the decision.
    mock_run_workflow._cancel_requested = True
    try:
        assert (
            mock_run_workflow._committed_review_gates["attempt-1"][
                "artifactRef"
            ]
            == "artifact://gate/attempt-1"
        )
        assert (
            mock_run_workflow._publish_context["publicationBlockedBy"]
            == "moonspec_verify"
        )
        cancel_time_redelivery = parse_step_gate_result(
            {
                "verdict": "FULLY_IMPLEMENTED",
                "recommendedNextAction": "advance",
                "confidence": "high",
                "reviewProvenance": {"reviewAttemptIdentity": "attempt-1"},
            }
        )
        reused = resolve_committed_gate_reuse(
            mock_run_workflow._committed_review_gates, cancel_time_redelivery
        )
        assert reused is not None
        assert reused[0].verdict == "ADDITIONAL_WORK_NEEDED"
        assert reused[1] == "artifact://gate/attempt-1"
    finally:
        mock_run_workflow._cancel_requested = False

    # Lost-result: a redelivery without attempt provenance follows the
    # normal path instead of inheriting a decision, while the stored
    # committed decision and artifact ref remain intact for replay.
    lost = parse_step_gate_result(
        {
            "verdict": "ADDITIONAL_WORK_NEEDED",
            "recommendedNextAction": "reattempt_current_step",
            "confidence": "medium",
        }
    )
    assert resolve_committed_gate_reuse(committed, lost) is None
    assert (
        mock_run_workflow._committed_review_gates["attempt-1"]["artifactRef"]
        == "artifact://gate/attempt-1"
    )
    assert (
        mock_run_workflow._publish_context["publicationBlockedBy"]
        == "moonspec_verify"
    )


def test_moonspec_contract_repair_bound_is_single_report_only_correction(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonMind#4472: a malformed final verify report receives at most one
    report-only correction. Retained histories without the single-repair
    marker keep the legacy bound so replay preserves their command sequence."""
    # Retained history: legacy bound preserved for replay safety.
    assert mock_run_workflow._moonspec_contract_repair_max_attempts() == 2

    # New history: exactly one report-only correction.
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        == run_workflow_module.RUN_MOONSPEC_GATE_CONTRACT_SINGLE_REPAIR_PATCH,
    )
    assert mock_run_workflow._moonspec_contract_repair_max_attempts() == 1


def test_moonspec_gate_blocked_continuation_preserves_legacy_for_replay(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retained histories without the blocked-continuation marker keep the
    legacy needs_human continuation and terminal disposition so replay
    preserves recorded state."""
    # Retained history: legacy interpretation preserved.
    assert mock_run_workflow._moonspec_gate_blocked_continuation_enabled() is False

    node_id = "verify-final"
    node_inputs = {"selectedSkill": "moonspec-verify"}
    ordered_nodes = [
        {"id": node_id, "inputs": dict(node_inputs)},
        {"id": "create-pr", "inputs": {"title": "Create pull request"}},
    ]
    gate = mock_run_workflow._moonspec_verify_gate_result(
        {"moonSpecVerify": {"confidence": "high", "summary": "omitted verdict"}}
    )
    assert gate.verdict == "NO_DETERMINATION"
    decision = mock_run_workflow._bounded_story_loop_continuation_decision(
        logical_step_id=node_id,
        gate_result=gate,
        gate_result_ref="artifact://art_verify_final",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    # Without the marker the fallthrough keeps needs_human semantics; the
    # exact serialized state must not silently become blocked on replay.
    assert decision["gate"]["verdict"] == "NO_DETERMINATION"

    # New history: automation-owned blocked continuation.
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        == run_workflow_module.RUN_MOONSPEC_GATE_BLOCKED_CONTINUATION_PATCH,
    )
    assert mock_run_workflow._moonspec_gate_blocked_continuation_enabled() is True


def test_moonspec_contract_repair_reexecutes_from_fresh_source_without_checkpoint(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    now = datetime.now(timezone.utc)
    node_id = "verify-final"
    mock_run_workflow._initialize_step_ledger(
        ordered_nodes=[{"id": node_id, "title": "Verify completion"}],
        dependency_map={node_id: []},
        updated_at=now,
    )
    mock_run_workflow._mark_step_running(node_id, updated_at=now)

    mock_run_workflow._prepare_moonspec_contract_repair_attempt(node_id)
    mock_run_workflow._mark_step_running(node_id, updated_at=now)

    source_execution = mock_run_workflow._step_execution_source_identity(
        node_id,
        attempt=2,
    )
    workspace = mock_run_workflow._step_execution_workspace(
        node_id,
        attempt=2,
        source_execution_ordinal=source_execution,
    )

    assert workspace["policy"] == "fresh_branch_from_source"
    assert workspace["evidenceRequired"] is False
    assert workspace["evidenceAccepted"] is True
    assert workspace["sourceExecutionOrdinal"] == source_execution
    assert not mock_run_workflow._workspace_policy_launch_blocked(workspace)


def test_moonspec_final_boundary_preserves_identities_budgets_and_publication_permissions(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonMind#4472 REQ-4: timeout/cancel/duplicate/changed-candidate/lost-result
    cases through the real final verify -> artifact -> gate -> publication path
    preserve attempt/artifact identities, repair/review budgets, diagnostics,
    evidence refs, and publication permissions."""
    # New history: action-less NO_DETERMINATION carries automation-owned
    # blocked continuation. Retained histories without the marker keep the
    # legacy needs_human interpretation (covered below).
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            run_workflow_module.RUN_MOONSPEC_GATE_BLOCKED_CONTINUATION_PATCH,
            run_workflow_module.RUN_VERIFIER_REMEDIATION_STOP_AUTHORITY_PATCH,
            run_workflow_module.RUN_BOUNDED_STORY_LOOP_PROGRESS_BUDGET_PATCH,
        },
    )

    node_id = "verify-final"
    node_inputs = {"selectedSkill": "moonspec-verify"}
    tool_name = "auto"
    ordered_nodes = [
        {"id": node_id, "inputs": dict(node_inputs)},
        {"id": "create-pr", "inputs": {"title": "Create pull request"}},
    ]

    def malformed_outputs(
        diagnostics_ref: str | None = "art_verify_final",
        gate_ref: str | None = "artifact://art_verify_final",
    ) -> dict[str, Any]:
        nested: dict[str, Any] = {
            "confidence": "high",
            "summary": "verifier omitted verdict",
        }
        if diagnostics_ref is not None:
            nested["diagnosticsRef"] = diagnostics_ref
        if gate_ref is not None:
            nested["gateResultRef"] = gate_ref
        return {"moonSpecVerify": nested}

    def continuation_for(
        gate_result: Any, gate_ref: str | None
    ) -> dict[str, Any]:
        return mock_run_workflow._bounded_story_loop_continuation_decision(
            logical_step_id=node_id,
            gate_result=gate_result,
            gate_result_ref=gate_ref,
            ordered_nodes=ordered_nodes,
            current_index=0,
        )

    # Base malformed report: missing verdict must stay fail-closed without
    # inventing a human-review requirement.
    base_outputs = malformed_outputs()
    base_gate = mock_run_workflow._moonspec_verify_gate_result(base_outputs)
    assert base_gate.verdict == "NO_DETERMINATION"
    assert base_gate.recommended_next_action == "blocked"
    assert base_gate.recommended_next_action != "needs_human"
    assert base_gate.invalid or base_gate.degraded
    assert base_gate.downgrade_reason

    feedback = mock_run_workflow._moonspec_verify_contract_repair_feedback(
        execution_result={"outputs": base_outputs},
        tool_name=tool_name,
        node_inputs=node_inputs,
    )
    assert feedback is not None
    assert "Do not modify implementation" in feedback

    mock_run_workflow._record_moonspec_verify_gate(
        node_id=node_id, outputs=base_outputs
    )
    gate_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert gate_context["verdict"] == "NO_DETERMINATION"
    assert gate_context["diagnosticsRef"] == "art_verify_final"
    assert gate_context["gateResultRef"] == "artifact://art_verify_final"
    assert gate_context["recommendedNextAction"] == "blocked"

    blocking_reason = mock_run_workflow._blocking_moonspec_gate_reason()
    assert blocking_reason is not None
    assert "NO_DETERMINATION" in blocking_reason
    assert "art_verify_final" in blocking_reason

    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    assert (
        mock_run_workflow._publish_context["publicationBlockedBy"]
        == "moonspec_verify"
    )
    status, message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )
    assert status == "failed"
    assert publish_failure is True
    assert "MoonSpec verification did not approve publication" in message
    assert "art_verify_final" in message

    base_decision = continuation_for(base_gate, "artifact://art_verify_final")
    assert base_decision["gate"]["verdict"] == "NO_DETERMINATION"
    assert (
        base_decision["gate"]["gateResultRef"] == "artifact://art_verify_final"
    )
    # The continuation gate carries artifact refs for evidence; the human-readable
    # verifier diagnostics stay in the moonSpecGate publish context above.
    assert base_decision["currentLogicalStepId"] == node_id
    assert base_decision["nonSemanticRetryBudgets"]["consumesSemanticAttempt"] is False
    base_attempt_id = base_decision["attempt"]["stepExecutionId"]

    # Duplicate delivery: identical report reuses identities and stays blocked.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id=node_id, outputs=malformed_outputs()
    )
    dup_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert dup_context["verdict"] == gate_context["verdict"]
    assert dup_context["diagnosticsRef"] == gate_context["diagnosticsRef"]
    assert dup_context["gateResultRef"] == gate_context["gateResultRef"]
    assert dup_context["recommendedNextAction"] == "blocked"
    dup_gate = mock_run_workflow._moonspec_verify_gate_result(
        malformed_outputs()
    )
    dup_decision = continuation_for(dup_gate, "artifact://art_verify_final")
    assert dup_decision["attempt"]["stepExecutionId"] == base_attempt_id
    assert dup_decision["gate"]["gateResultRef"] == (
        base_decision["gate"]["gateResultRef"]
    )
    assert dup_decision["gate"]["diagnosticsRef"] == (
        base_decision["gate"]["diagnosticsRef"]
    )
    assert dup_decision["gate"]["verdict"] == "NO_DETERMINATION"
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True

    # Changed candidate evidence: new refs are recorded without changing the
    # attempt identity, and publication stays blocked (never verified).
    changed_outputs = malformed_outputs(
        diagnostics_ref="art_verify_final_v2",
        gate_ref="artifact://art_verify_final_v2",
    )
    mock_run_workflow._record_moonspec_verify_gate(
        node_id=node_id, outputs=changed_outputs
    )
    changed_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert changed_context["diagnosticsRef"] == "art_verify_final_v2"
    assert changed_context["gateResultRef"] == "artifact://art_verify_final_v2"
    assert changed_context["recommendedNextAction"] == "blocked"
    changed_gate = mock_run_workflow._moonspec_verify_gate_result(changed_outputs)
    changed_decision = continuation_for(
        changed_gate, "artifact://art_verify_final_v2"
    )
    assert changed_decision["attempt"]["stepExecutionId"] == base_attempt_id
    assert changed_decision["gate"]["verdict"] == "NO_DETERMINATION"
    assert (
        changed_decision["gate"]["gateResultRef"]
        == "artifact://art_verify_final_v2"
    )
    assert mock_run_workflow._blocking_moonspec_gate_reason() is not None
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    status, message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )
    assert status == "failed" and publish_failure is True

    # Lost result: refs absent but the malformed report still fails closed with
    # diagnostics and blocked publication.
    lost_outputs = malformed_outputs(diagnostics_ref=None, gate_ref=None)
    lost_gate = mock_run_workflow._moonspec_verify_gate_result(lost_outputs)
    assert lost_gate.verdict == "NO_DETERMINATION"
    assert lost_gate.recommended_next_action == "blocked"
    mock_run_workflow._record_moonspec_verify_gate(
        node_id=node_id, outputs=lost_outputs
    )
    lost_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert lost_context["verdict"] == "NO_DETERMINATION"
    assert lost_context["recommendedNextAction"] == "blocked"
    assert "gateResultRef" not in lost_context
    lost_decision = continuation_for(lost_gate, None)
    assert lost_decision["gate"]["verdict"] == "NO_DETERMINATION"
    assert lost_decision["gate"]["gateResultRef"] is None
    assert lost_decision["attempt"]["stepExecutionId"] == base_attempt_id
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True

    # Timeout analogue: an empty verify envelope fails closed, requests a
    # report-only correction, and never becomes needs_human.
    timeout_gate = mock_run_workflow._moonspec_verify_gate_result({})
    assert timeout_gate.verdict == "NO_DETERMINATION"
    assert timeout_gate.recommended_next_action == "blocked"
    timeout_feedback = mock_run_workflow._moonspec_verify_contract_repair_feedback(
        execution_result={"outputs": {}},
        tool_name=tool_name,
        node_inputs=node_inputs,
    )
    assert timeout_feedback is not None

    # Cancellation preserves the recorded gate and blocked publication without
    # inventing human review or verified work.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id=node_id, outputs=base_outputs
    )
    mock_run_workflow._cancel_requested = True
    cancelled_context = mock_run_workflow._publish_context["moonSpecGate"]
    assert cancelled_context["verdict"] == "NO_DETERMINATION"
    assert cancelled_context["diagnosticsRef"] == "art_verify_final"
    assert cancelled_context["recommendedNextAction"] == "blocked"
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    status, message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )
    assert status == "failed" and publish_failure is True
    assert "MoonSpec verification did not approve publication" in message


def test_moonspec_gate_draft_publish_qualification(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    # Verifier-declared environment failure qualifies.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "BLOCKED"},
    )
    assert mock_run_workflow._moonspec_gate_qualifies_for_draft_publish() is True

    # Degraded downgrade to NO_DETERMINATION qualifies.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "moonSpecVerify": {
                "verdict": "FULLY_IMPLEMENTED",
                "recommendedNextAction": "create_pull_request",
            }
        },
    )
    assert mock_run_workflow._moonspec_gate_qualifies_for_draft_publish() is True

    # A degraded implementation-gap verdict is still an implementation gap,
    # not an environment-class failure eligible for draft publication.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "moonSpecVerify": {
                "verdict": "ADDITIONAL_WORK_NEEDED",
                "recommendedNextAction": "create_pull_request",
            }
        },
    )
    assert mock_run_workflow._publish_context["moonSpecGate"][
        "declaredVerdict"
    ] == "ADDITIONAL_WORK_NEEDED"
    assert mock_run_workflow._moonspec_gate_qualifies_for_draft_publish() is False

    # Genuine implementation gaps never qualify.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "ADDITIONAL_WORK_NEEDED"},
    )
    assert mock_run_workflow._moonspec_gate_qualifies_for_draft_publish() is False

    # A verifier-declared NO_DETERMINATION (clean payload) stays fail-closed.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "moonSpecVerify": {
                "verdict": "NO_DETERMINATION",
                "recommendedNextAction": "blocked",
            }
        },
    )
    assert mock_run_workflow._moonspec_gate_qualifies_for_draft_publish() is False

    mock_run_workflow._moonspec_gate_verdict = None
    assert mock_run_workflow._moonspec_gate_qualifies_for_draft_publish() is False


def test_environment_blocked_draft_policy_applies_without_operator_setting(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # MoonLadderStudios/MoonMind#4442: an environment-class BLOCKED gate
    # drafts by default. No operator setting gates the completing outcome.
    # MoonLadderStudios/MoonMind#4446: the always-draft semantic is versioned;
    # new histories record the new marker.
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        == RUN_MOONSPEC_ENVIRONMENT_ALWAYS_DRAFT_PUBLISH_PATCH,
    )
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "BLOCKED"},
    )
    assert (
        mock_run_workflow._moonspec_draft_publication_policy(
            environment_blocked_enabled=True,
            additional_work_enabled=False,
        )
        == "draft_pr_on_environment_blocked"
    )


def test_environment_blocked_draft_policy_preserves_fail_snapshot_on_replay(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    # MoonLadderStudios/MoonMind#4446: retained histories without the new
    # always-draft marker keep their snapshotted "fail" policy and stay
    # fail-closed instead of gaining draft-publication commands on replay.
    # mock_run_workflow fixture patches workflow.patched to False for all ids.
    mock_run_workflow._moonspec_environment_blocked_publish_action_snapshot = "fail"
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "BLOCKED"},
    )
    assert (
        mock_run_workflow._moonspec_draft_publication_policy(
            environment_blocked_enabled=True,
            additional_work_enabled=False,
        )
        is None
    )
    mock_run_workflow._moonspec_environment_blocked_publish_action_snapshot = (
        "draft_pr"
    )
    assert (
        mock_run_workflow._moonspec_draft_publication_policy(
            environment_blocked_enabled=True,
            additional_work_enabled=False,
        )
        == "draft_pr_on_environment_blocked"
    )


def test_additional_work_needed_publishes_draft_after_remediation_exhaustion(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "verdict": "ADDITIONAL_WORK_NEEDED",
            "diagnostics_ref": "art_verify_remaining_work",
        },
    )
    blocking_reason = mock_run_workflow._blocking_moonspec_gate_reason()
    assert blocking_reason is not None

    policy = mock_run_workflow._moonspec_draft_publication_policy(
        environment_blocked_enabled=False,
        additional_work_enabled=True,
    )

    assert policy == "draft_pr_on_additional_work_needed"
    summary = mock_run_workflow._activate_moonspec_draft_publication(
        blocking_reason,
        policy=policy,
    )
    assert "draft pull request" in summary
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is False
    assert mock_run_workflow._publish_context["moonSpecGate"][
        "publicationPolicy"
    ] == "draft_pr_on_additional_work_needed"
    mock_run_workflow._publish_context["moonSpecGate"].update(
        {
            "gateResultRef": "artifact://gate/result",
            "remainingWorkRef": "artifact://remaining/work",
        }
    )
    body = mock_run_workflow._moonspec_draft_publication_body_section()
    assert "bounded remediation budget was exhausted" in body
    assert "Remaining work: artifact://remaining/work" in body
    assert "Verification gate result: artifact://gate/result" in body


@pytest.mark.asyncio
async def test_moonspec_draft_publication_disables_merge_automation(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._moonspec_draft_publication_reason = (
        "Additional implementation work remains."
    )

    await mock_run_workflow._maybe_start_merge_gate(
        parameters={"mergeAutomation": {"enabled": True}},
        pull_request_url="https://github.com/org/repo/pull/123",
    )

    assert (
        mock_run_workflow._publish_context["mergeAutomationStatus"]
        == "not_applicable"
    )
    assert "disabled" in mock_run_workflow._publish_context[
        "mergeAutomationSummary"
    ]


def test_additional_work_draft_publish_patch_preserves_old_history_behavior(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "ADDITIONAL_WORK_NEEDED"},
    )

    assert (
        mock_run_workflow._moonspec_draft_publication_policy(
            environment_blocked_enabled=True,
            additional_work_enabled=False,
        )
        is None
    )


@pytest.mark.parametrize("merge_enabled", [False, True])
def test_moonspec_draft_publication_supersedes_blocking_gate(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    merge_enabled: bool,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            RUN_MOONSPEC_ENVIRONMENT_ALWAYS_DRAFT_PUBLISH_PATCH,
            RUN_MOONSPEC_DRAFT_COMPLETION_OUTCOME_PATCH,
            "run-preserved-draft-defers-merge-v1",
        },
    )
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={
            "verdict": "BLOCKED",
            "operator_summary": "Docker validation wrapper cannot mount repo.",
            "diagnostics_ref": "art_verify_blocked",
        },
    )
    blocking_reason = mock_run_workflow._blocking_moonspec_gate_reason()
    assert blocking_reason is not None

    summary = mock_run_workflow._activate_moonspec_draft_publication(
        blocking_reason
    )
    assert "draft pull request" in summary

    # The fail-closed block is superseded: publication proceeds.
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is False
    assert mock_run_workflow._plan_blocked_message is None

    # Simulate the state the run loop records after native draft-PR creation.
    # MoonLadderStudios/MoonMind#4442: a preserved draft completes the run
    # with attention_required instead of failing it.
    mock_run_workflow._pull_request_url = "https://github.com/org/repo/pull/7"
    mock_run_workflow._publish_context["pullRequestUrl"] = (
        "https://github.com/org/repo/pull/7"
    )
    mock_run_workflow._publish_status = "published"
    mock_run_workflow._authoritative_publish_outcome_enabled = True
    status, _message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "pr", "mergeAutomation": {"enabled": merge_enabled}}
    )
    assert publish_failure is False
    assert status == "success"
    assert "https://github.com/org/repo/pull/7" in _message

    assert mock_run_workflow._attention_required is True
    draft_context = mock_run_workflow._publish_context["moonSpecDraftPublication"]
    assert draft_context["policy"] == "draft_pr_on_environment_blocked"
    assert mock_run_workflow._publish_context["moonSpecGate"][
        "publicationPolicy"
    ] == "draft_pr_on_environment_blocked"

    body_section = mock_run_workflow._moonspec_draft_publication_body_section()
    assert "MoonSpec verification incomplete" in body_section
    assert "BLOCKED" in body_section
    assert "art_verify_blocked" in body_section


def test_pushed_commits_supersede_stale_no_commit_before_draft_completion(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_MOONSPEC_DRAFT_COMPLETION_OUTCOME_PATCH,
    )
    mock_run_workflow._authoritative_publish_outcome_enabled = True

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={"outputs": {"push_status": "no_commits"}},
    )
    assert mock_run_workflow._publish_status == "skipped"
    assert mock_run_workflow._publish_context["noCommitPublish"] == {
        "status": "no_commits"
    }

    mock_run_workflow._record_publish_result(
        parameters={"publishMode": "pr"},
        execution_result={
            "outputs": {
                "push_status": "pushed",
                "push_branch": "workflow-branch",
                "push_commit_count": 2,
                "push_head_sha": "abc123",
            }
        },
    )

    assert mock_run_workflow._publish_status is None
    assert mock_run_workflow._publish_reason is None
    assert "noCommitPublish" not in mock_run_workflow._publish_context

    mock_run_workflow._moonspec_draft_publication_reason = (
        "MoonSpec verdict ADDITIONAL_WORK_NEEDED."
    )
    mock_run_workflow._pull_request_url = "https://github.com/org/repo/pull/8"
    mock_run_workflow._publish_context["pullRequestUrl"] = (
        "https://github.com/org/repo/pull/8"
    )
    mock_run_workflow._publish_status = "published"

    status, message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )

    # MoonLadderStudios/MoonMind#4442: preserved work completes, it does not
    # fail. Finalization adds attention_required and the verification reason.
    assert status == "success"
    assert publish_failure is False
    assert "https://github.com/org/repo/pull/8" in message


def test_moonspec_draft_publication_without_pr_still_fails(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # MoonLadderStudios/MoonMind#4442: draft publication that preserved
    # nothing is still a failure with the preservation failure as the reason.
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_MOONSPEC_DRAFT_COMPLETION_OUTCOME_PATCH,
    )
    mock_run_workflow._moonspec_draft_publication_reason = (
        "MoonSpec verdict ADDITIONAL_WORK_NEEDED."
    )
    mock_run_workflow._pull_request_url = None
    mock_run_workflow._publish_context.pop("pullRequestUrl", None)
    mock_run_workflow._publish_status = "published"
    mock_run_workflow._authoritative_publish_outcome_enabled = True

    status, message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )

    assert status == "failed"
    assert publish_failure is True
    assert "did not complete" in message


def test_moonspec_draft_completion_patch_preserves_failed_outcome_on_replay(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    # MoonLadderStudios/MoonMind#4446: retained histories without the new
    # completion marker keep the recorded failed outcome so replay cannot flip
    # FailWorkflow to CompleteWorkflow.
    # mock_run_workflow fixture patches workflow.patched to False for all ids.
    mock_run_workflow._moonspec_draft_publication_reason = (
        "MoonSpec verdict ADDITIONAL_WORK_NEEDED."
    )
    mock_run_workflow._pull_request_url = "https://github.com/org/repo/pull/10"
    mock_run_workflow._publish_context["pullRequestUrl"] = (
        "https://github.com/org/repo/pull/10"
    )
    mock_run_workflow._publish_status = "published"
    mock_run_workflow._authoritative_publish_outcome_enabled = True

    status, message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )

    assert status == "failed"
    assert publish_failure is True
    assert "preserved in draft pull request" in message


def test_dependency_signal_blocks_completed_with_attention(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    # MoonLadderStudios/MoonMind#4446: a completed prerequisite that still
    # requires operator review must not satisfy the dependency gate.
    from datetime import datetime, timezone

    mock_run_workflow._declared_dependencies = ["prereq-1"]
    mock_run_workflow._unresolved_dependency_ids = {"prereq-1"}
    mock_run_workflow._dependency_outcomes_by_id = {}
    mock_run_workflow._dependency_failure_counts = {}
    mock_run_workflow._dependency_last_failed_at = {}
    mock_run_workflow._dependency_resolution = None
    mock_run_workflow._dependency_failure = None
    payload = {
        "prerequisiteWorkflowId": "prereq-1",
        "terminalState": "completed",
        "closeStatus": "completed",
        "resolvedAt": datetime.now(timezone.utc).isoformat(),
        "failureCategory": "dependency_attention_required",
        "message": "Workflow completed with a draft pull request.",
    }
    mock_run_workflow._record_dependency_signal(payload)
    assert "prereq-1" in mock_run_workflow._unresolved_dependency_ids or (
        mock_run_workflow._dependency_failure is not None
    )
    assert mock_run_workflow._dependency_resolution != "satisfied"


def test_pushed_commits_supersede_empty_stale_no_change_evidence(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._authoritative_publish_outcome_enabled = True
    mock_run_workflow._publish_context["noChangePublish"] = {}
    mock_run_workflow._publish_status = "skipped"
    mock_run_workflow._publish_reason = "No repository changes were detected."

    mock_run_workflow._record_no_commit_publish_evidence(
        {"push_status": "pushed"}
    )

    assert "noChangePublish" not in mock_run_workflow._publish_context
    assert mock_run_workflow._publish_status is None
    assert mock_run_workflow._publish_reason is None


def test_authoritative_publish_outcome_patch_preserves_legacy_draft_completion(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._moonspec_draft_publication_reason = (
        "MoonSpec verdict ADDITIONAL_WORK_NEEDED."
    )
    mock_run_workflow._pull_request_url = "https://github.com/org/repo/pull/9"
    mock_run_workflow._publish_status = "published"

    status, _message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )

    assert mock_run_workflow._authoritative_publish_outcome_enabled is False
    assert status == "success"
    assert publish_failure is False


def test_moonspec_blocking_gate_unchanged_without_draft_activation(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    # In-flight compatibility: when the draft-publish path never activates
    # (patch off or no draft policy), the gate blocks exactly as before.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "BLOCKED", "diagnostics_ref": "art_verify_blocked"},
    )
    assert mock_run_workflow._moonspec_draft_publication_reason is None
    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is True
    assert mock_run_workflow._publish_status == "not_required"
    status, message, publish_failure = (
        mock_run_workflow._determine_publish_completion(
            parameters={"publishMode": "pr"}
        )
    )
    assert publish_failure is True
    assert "BLOCKED" in message


def test_jira_orchestrate_external_handoff_requires_passing_moonspec_gate(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    handoff_node = {
        "id": "code-review",
        "inputs": {
            "annotations": {"jiraOrchestrateRole": "code-review-handoff"},
        },
    }

    assert (
        mock_run_workflow._jira_orchestrate_external_handoff_block_reason(
            handoff_node
        )
        == (
            "Jira Orchestrate external handoff requires an accepted MoonSpec "
            "verification terminal disposition; no controlling verification gate "
            "has approved advancement."
        )
    )

    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "ADDITIONAL_WORK_NEEDED"},
    )

    blocked_reason = (
        mock_run_workflow._jira_orchestrate_external_handoff_block_reason(
            handoff_node
        )
    )
    assert blocked_reason is not None
    assert "latest verdict was ADDITIONAL_WORK_NEEDED" in blocked_reason

    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "FULLY_IMPLEMENTED"},
    )

    assert (
        mock_run_workflow._jira_orchestrate_external_handoff_block_reason(
            handoff_node
        )
        is None
    )


def _handoff_node(role: str = "pull-request-handoff", node_id: str = "pr-handoff") -> dict[str, Any]:
    return {
        "id": node_id,
        "inputs": {"annotations": {"jiraOrchestrateRole": role}},
    }


def test_handoff_blocked_when_producing_step_not_accepted_despite_passing_verdict(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Strengthened gate: a passing verdict alone is not enough — the producing
    # MoonSpec verify Step Execution must also be at the accepted terminal
    # disposition.
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_HANDOFF_ACCEPTED_DISPOSITION_GATE_PATCH,
    )
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "FULLY_IMPLEMENTED"},
    )
    # Producing step did not reach accepted (e.g. failed/partial attempt).
    mock_run_workflow._step_terminal_dispositions["verify-final"] = "candidate"

    node = _handoff_node()
    reason = mock_run_workflow._jira_orchestrate_external_handoff_block_reason(node)

    assert reason is not None
    assert "accepted terminal disposition" in reason
    assert "candidate" in reason

    # The denied non-idempotent external action is recorded as a blocked side
    # effect at the boundary.
    records = mock_run_workflow._step_side_effect_records.get("pr-handoff", [])
    assert records, "expected a blocked side-effect record at the handoff boundary"
    blocked = records[-1]
    assert blocked["disposition"] == "blocked"
    assert blocked["class"] == "external_non_idempotent"
    assert blocked["operation"] == "repo.publish"


def test_handoff_blocked_side_effect_recording_is_idempotent(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_HANDOFF_ACCEPTED_DISPOSITION_GATE_PATCH,
    )
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "FULLY_IMPLEMENTED"},
    )
    mock_run_workflow._step_terminal_dispositions["verify-final"] = "candidate"

    node = _handoff_node()
    first_reason = mock_run_workflow._jira_orchestrate_external_handoff_block_reason(
        node
    )
    second_reason = mock_run_workflow._jira_orchestrate_external_handoff_block_reason(
        node
    )

    assert first_reason == second_reason
    records = mock_run_workflow._step_side_effect_records.get("pr-handoff", [])
    assert len(records) == 1
    assert records[0]["class"] == "external_non_idempotent"
    assert records[0]["operation"] == "repo.publish"
    assert records[0]["disposition"] == "blocked"


@pytest.mark.parametrize(
    "disposition",
    ["candidate", "discarded", "superseded", "blocked", "failed_with_remaining_work"],
)
def test_handoff_blocked_for_each_non_accepted_disposition(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
    disposition: str,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_HANDOFF_ACCEPTED_DISPOSITION_GATE_PATCH,
    )
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "FULLY_IMPLEMENTED"},
    )
    mock_run_workflow._step_terminal_dispositions["verify-final"] = disposition

    reason = mock_run_workflow._jira_orchestrate_external_handoff_block_reason(
        _handoff_node(node_id=f"handoff-{disposition}")
    )
    assert reason is not None


def test_handoff_allowed_when_producing_step_accepted_and_gate_approved(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_HANDOFF_ACCEPTED_DISPOSITION_GATE_PATCH,
    )
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "FULLY_IMPLEMENTED"},
    )
    mock_run_workflow._step_terminal_dispositions["verify-final"] = "accepted"

    node = _handoff_node()
    assert (
        mock_run_workflow._jira_orchestrate_external_handoff_block_reason(node) is None
    )
    # No blocked record is created for an allowed handoff.
    assert not mock_run_workflow._step_side_effect_records.get("pr-handoff")


def test_handoff_accepted_disposition_gate_is_replay_guarded(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    # Default fixture leaves workflow.patched -> False, so in-flight runs keep
    # the legacy verdict-only decision even when the producing step is not yet
    # recorded as accepted.
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"verdict": "FULLY_IMPLEMENTED"},
    )
    assert (
        mock_run_workflow._jira_orchestrate_external_handoff_block_reason(
            _handoff_node()
        )
        is None
    )


def test_step_side_effect_defaults_to_terminal_disposition_gate(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._step_terminal_dispositions["code-review"] = (
        "failed_with_remaining_work"
    )

    blocked = mock_run_workflow._record_step_side_effect(
        "code-review",
        effect_class="external_idempotent",
        operation="jira.transition_issue",
        target="MM-826",
        idempotency_key="wf:run:code-review:execution:1:jira-transition:Code Review",
    )

    assert blocked["workflowStateAccepted"] is False
    assert blocked["disposition"] == "blocked"

    mock_run_workflow._step_terminal_dispositions["code-review"] = "accepted"
    accepted = mock_run_workflow._record_step_side_effect(
        "code-review",
        effect_class="external_idempotent",
        operation="jira.transition_issue",
        target="MM-826",
        idempotency_key="wf:run:code-review:execution:2:jira-transition:Code Review",
    )

    assert accepted["workflowStateAccepted"] is True
    assert accepted["disposition"] == "accepted"


def test_native_pr_branch_resolution_prefers_publish_context_branch(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_workflow_module.workflow, "patched", _all_patches_except_empty_skillset)
    mock_run_workflow._publish_context["branch"] = "804-workflow-detail-tabs"
    mock_run_workflow._publish_context["baseRef"] = "origin/main"

    head_branch, base_branch = mock_run_workflow._resolve_native_pr_branches(
        parameters={"targetBranch": "generated-target"},
        agent_outputs={"targetBranch": "generated-target"},
        workspace_spec={
            "targetBranch": "change-jira-issue-mm-804-to-status-in-pr-c31f93a5",
            "startingBranch": "main",
        },
        last_node_inputs={
            "targetBranch": "change-jira-issue-mm-804-to-status-in-pr-c31f93a5"
        },
        publish_payload={},
    )

    assert head_branch == "804-workflow-detail-tabs"
    assert base_branch == "main"


def test_native_pr_branch_resolution_normalizes_base_ref_candidates(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_workflow_module.workflow, "patched", _all_patches_except_empty_skillset)

    _, base_branch = mock_run_workflow._resolve_native_pr_branches(
        parameters={},
        agent_outputs={},
        workspace_spec={"targetBranch": "feature/expected"},
        last_node_inputs={},
        publish_payload={"prBaseBranch": "refs/remotes/origin/release/1.2"},
    )

    assert base_branch == "release/1.2"

    _, base_branch = mock_run_workflow._resolve_native_pr_branches(
        parameters={},
        agent_outputs={},
        workspace_spec={"targetBranch": "feature/expected"},
        last_node_inputs={},
        publish_payload={"prBaseBranch": "refs/heads/main"},
    )

    assert base_branch == "main"

    _, base_branch = mock_run_workflow._resolve_native_pr_branches(
        parameters={},
        agent_outputs={},
        workspace_spec={"targetBranch": "feature/expected"},
        last_node_inputs={},
        publish_payload={"prBaseBranch": "refs/heads/origin/main"},
    )

    assert base_branch == "main"


def test_publish_repair_feedback_names_branch_and_managed_publish_contract(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._publish_context["branch"] = "feature/expected"
    mock_run_workflow._publish_context["baseRef"] = "origin/main"

    feedback = mock_run_workflow._publish_repair_feedback_instruction(
        failure_message=(
            "publishMode 'pr' requested, but no publishable diff was produced."
        )
    )

    assert "Publish postcondition repair required" in feedback
    assert "feature/expected" in feedback
    assert "origin/main" in feedback
    assert "cherry-pick" in feedback
    assert "managed publishing will push and create the PR" in feedback
    assert "Do not transition Jira" in feedback


def test_publish_repair_identifies_jira_agent_skill_names(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    assert mock_run_workflow._is_jira_agent_skill_name("jira-issue-updater") is True
    assert mock_run_workflow._is_jira_agent_skill_name("moonspec-implement") is False


@pytest.mark.asyncio
async def test_publish_repair_runs_one_managed_child_and_returns_result(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding = CodexManagedSessionBinding(
        workflowId="wf-1:session:codex_cli",
        agentRunId="wf-1",
        sessionId="sess:wf-1:codex_cli",
        runtimeId="codex_cli",
    )
    mock_run_workflow._codex_session_binding = binding
    mock_run_workflow._last_publish_repair_node_id = "step-2"
    mock_run_workflow._last_publish_repair_request = AgentExecutionRequest(
        agentKind="managed",
        agentId="codex_cli",
        correlationId="wf-1",
        idempotencyKey="wf-1:step-2:run-1",
        instructionRef="original instructions",
        managedSession=binding,
        parameters={"publishMode": "pr"},
    )
    mock_run_workflow._publish_context["branch"] = "feature/expected"

    child_requests: list[AgentExecutionRequest] = []

    async def fake_execute_child_workflow(
        _workflow_type: str,
        request: AgentExecutionRequest,
        **_kwargs: Any,
    ) -> AgentRunResult:
        child_requests.append(request)
        return AgentRunResult(
            summary="repair complete",
            metadata={"push_status": "pushed", "push_branch": "feature/expected"},
        )

    def fake_patched(patch_id: str) -> bool:
        return patch_id == RUN_PUBLISH_REPAIR_FEEDBACK_PATCH

    monkeypatch.setattr(run_workflow_module.workflow, "patched", fake_patched)
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "execute_child_workflow",
        fake_execute_child_workflow,
    )

    result = await mock_run_workflow._execution_publish_repair(
        parameters={"publishMode": "pr"},
        failure_message="branch has no commits ahead of origin/main",
    )

    assert result is not None
    assert result["status"] == "COMPLETED"
    assert result["outputs"]["push_status"] == "pushed"
    assert len(child_requests) == 1
    assert "branch has no commits" in (child_requests[0].instruction_ref or "")
    assert (
        child_requests[0].parameters["metadata"]["moonmind"]["publishRepair"][
            "sourceNodeId"
        ]
        == "step-2"
    )


def test_determine_publish_completion_requires_pr_url(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "pr"}
    )

    assert status == "failed"
    assert message == "publishMode 'pr' requested but no PR was created"
    assert publish_failure is True

def test_determine_publish_completion_succeeds_when_pr_was_created_after_skips(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._publish_status = "published"
    mock_run_workflow._pull_request_url = "https://github.com/org/repo/pull/123"
    mock_run_workflow._publish_context["pullRequestUrl"] = (
        "https://github.com/org/repo/pull/123"
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "pr"}
    )

    assert status == "success"
    assert "Pull request: https://github.com/org/repo/pull/123" in message
    assert publish_failure is False

def test_determine_publish_completion_requires_merge_when_requested(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._pull_request_url = "https://github.com/org/repo/pull/123"
    mock_run_workflow._publish_status = "published"

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={
            "publishMode": "pr",
            "mergeAutomation": {"enabled": True, "jiraIssueKey": "MM-1"},
        }
    )

    assert status == "failed"
    assert message == "merge automation requested but PR was not merged"
    assert publish_failure is True

def test_determine_publish_completion_accepts_completed_merge_outcome(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._pull_request_url = "https://github.com/org/repo/pull/123"
    mock_run_workflow._publish_status = "published"
    mock_run_workflow._publish_context["mergeAutomationStatus"] = "merged"

    status, _message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={
            "publishMode": "pr",
            "mergeAutomation": {"enabled": True, "jiraIssueKey": "MM-1"},
        }
    )

    assert status == "success"
    assert publish_failure is False

def test_determine_publish_completion_requires_requested_report(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={
            "publishMode": "none",
            "reportOutput": {"enabled": True, "required": True},
        }
    )

    assert status == "failed"
    assert message == "reportOutput requested but no final report was created"
    assert publish_failure is True

def test_record_execution_context_tracks_created_report(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result={
            "outputs": {"summary": "Report published."},
            "metadata": {"primaryReportRef": "art_report_1"},
        },
    )

    status, _message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={
            "publishMode": "none",
            "reportOutput": {"enabled": True, "required": True},
        }
    )

    assert mock_run_workflow._report_created is True
    assert mock_run_workflow._report_ref == "art_report_1"
    assert status == "success"
    assert publish_failure is False


def test_record_execution_context_tracks_mapped_agent_run_report(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    execution_result = mock_run_workflow._map_agent_run_result(
        {
            "summary": "Report published.",
            "metadata": {"primaryReportRef": "art_report_2"},
        }
    )

    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result=execution_result,
    )

    status, _message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={
            "publishMode": "none",
            "reportOutput": {"enabled": True, "required": True},
        }
    )

    assert mock_run_workflow._report_created is True
    assert mock_run_workflow._report_ref == "art_report_2"
    assert status == "success"
    assert publish_failure is False


def test_determine_publish_completion_includes_operator_summary_for_report_runs(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result={
            "outputs": {
                "summary": "Completed with status completed",
                "operator_summary": (
                    "The report explains that lunar regolith can shield habitats "
                    "from radiation and micrometeorites."
                ),
            }
        },
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "none"}
    )

    assert status == "success"
    assert (
        "Final result: The report explains that lunar regolith can shield habitats"
        in message
    )
    assert "Completed with status completed" not in message
    assert publish_failure is False

def test_determine_publish_completion_prefers_latest_step_summary_over_stale_operator_summary(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result={
            "outputs": {
                "operator_summary": "Prepared the initial deployment notes.",
            }
        },
    )
    mock_run_workflow._record_execution_context(
        node_id="step-2",
        execution_result={
            "outputs": {
                "summary": "Published the final report bundle.",
            }
        },
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "none"}
    )

    assert status == "success"
    assert "Final result: Published the final report bundle" in message
    assert "Prepared the initial deployment notes" not in message
    assert publish_failure is False

def test_determine_publish_completion_uses_meaningful_summary_after_generic_operator_summary(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result={
            "outputs": {
                "operator_summary": "Completed.",
                "summary": "Wrote the operator-facing completion report.",
            }
        },
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "none"}
    )

    assert status == "success"
    assert "Final result: Wrote the operator-facing completion report" in message
    assert "Final result: Completed" not in message
    assert publish_failure is False

def test_determine_publish_completion_omits_pull_request_url_when_publish_mode_none(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    mock_run_workflow._publish_context["pullRequestUrl"] = (
        "https://github.com/org/repo/pull/123"
    )
    mock_run_workflow._record_execution_context(
        node_id="step-1",
        execution_result={
            "outputs": {
                "summary": "Referenced an existing pull request.",
            }
        },
    )

    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "none"}
    )

    assert status == "success"
    assert "Referenced an existing pull request" in message
    assert "Pull request:" not in message
    assert publish_failure is False

def test_determine_publish_completion_fails_for_unknown_branch_publish_outcome(
    mock_run_workflow: MoonMindRunWorkflow,
) -> None:
    status, message, publish_failure = mock_run_workflow._determine_publish_completion(
        parameters={"publishMode": "branch"}
    )

    assert status == "failed"
    assert message == "branch publish outcome unknown"
    assert publish_failure is True


# ---------------------------------------------------------------------------
# Regression: a failed step result that carries only a bare error-category
# token (e.g. a managed runtime that timed out and emitted "execution_error"
# with no provider detail) must never surface that token as the operator
# summary. Otherwise the terminal summary, finish-outcome reason, and the
# workflow's ApplicationError message all collapse to "execution_error" — with
# nothing actionable for an operator. See mm:4b897068 troubleshooting.
# ---------------------------------------------------------------------------

def test_humanize_step_failure_summary_replaces_bare_category_token() -> None:
    summary = MoonMindRunWorkflow._humanize_step_failure_summary(
        summary="execution_error",
        tool_name="jira-orchestrate",
        failure_message="execution_error",
    )
    assert summary not in MoonMindRunWorkflow._ERROR_CATEGORY_TOKENS
    assert "jira-orchestrate failed" in summary
    assert "(execution_error)" in summary
    assert "diagnostic" in summary.lower()


def test_humanize_step_failure_summary_preserves_real_provider_summary() -> None:
    provider_summary = (
        "pr-resolver reported status 'blocked'; ci_running; "
        "next_step=retry_finalize_after_backoff"
    )
    summary = MoonMindRunWorkflow._humanize_step_failure_summary(
        summary=provider_summary,
        tool_name="pr-resolver",
        failure_message="user_error",
    )
    assert summary == provider_summary


def test_step_failure_summary_preserves_timed_out_child_output_summary() -> None:
    workflow = MoonMindRunWorkflow()
    timeout_summary = (
        "Managed session turn exceeded execution budget 3600s after 9932s; "
        "request intervention or rerun with a larger budget."
    )
    execution_result = {
        "status": "FAILED",
        "outputs": {
            "error": "execution_error",
            "summary": timeout_summary,
        },
    }

    failure_message = workflow._activity_result_failure_message(execution_result)
    provider_failure_summary = workflow._activity_result_provider_failure_summary(
        execution_result
    )
    operator_failure_summary = (
        provider_failure_summary
        or workflow._activity_result_operator_summary(execution_result)
        or failure_message
    )
    summary = MoonMindRunWorkflow._humanize_step_failure_summary(
        summary=operator_failure_summary,
        tool_name="codex_cli",
        failure_message=failure_message,
    )

    assert failure_message == "execution_error"
    assert provider_failure_summary is None
    assert summary == timeout_summary


def test_humanize_step_failure_summary_blank_inputs_fall_back_to_tool_failed() -> None:
    summary = MoonMindRunWorkflow._humanize_step_failure_summary(
        summary=None,
        tool_name="codex-runtime",
        failure_message=None,
    )
    assert summary == "codex-runtime failed"


def test_humanize_step_failure_summary_handles_all_category_tokens() -> None:
    for token in ("user_error", "integration_error", "execution_error", "system_error"):
        summary = MoonMindRunWorkflow._humanize_step_failure_summary(
            summary=token,
            tool_name="agent_runtime",
            failure_message=token,
        )
        assert summary not in MoonMindRunWorkflow._ERROR_CATEGORY_TOKENS
        assert f"({token})" in summary


@pytest.mark.asyncio
async def test_terminal_evidence_failure_projects_partial_fanout_consistently(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued = [
        {"ref": "THOR-705", "workflowId": "child-1"},
        {"ref": "THOR-706", "workflowId": "child-2"},
    ]
    diagnostic = mock_run_workflow._record_result_failure_diagnostic(
        stage="execute",
        category="execution_error",
        source="child_workflow",
        step_id="batch-workflows",
        step_title="batch-workflows",
        message="Agent completed without required terminal evidence",
        child_workflow_id="agent-run-mm-1201",
        diagnostics_ref="artifact://mm-1201-diagnostics",
        terminal_evidence={
            "failureCode": "BATCH_FANOUT_PARTIAL_FAILURE",
            "terminalContractId": "batch_workflows_fanout.v1",
            "terminalContractMissingEvidence": [],
            "queuedChildCount": 2,
            "queuedChildren": queued,
        },
    )

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters={"publishMode": "none"},
        status="failed",
        error=diagnostic["message"],
    )

    assert summary["finishOutcome"]["code"] == "FAILED"
    assert summary["failure"]["failureCode"] == "BATCH_FANOUT_PARTIAL_FAILURE"
    assert summary["failure"]["queuedChildCount"] == len(queued)
    assert summary["failure"]["queuedChildren"] == queued
    assert summary["lastStep"]["diagnosticsRef"] == "artifact://mm-1201-diagnostics"


@pytest.mark.asyncio
async def test_failed_finish_summary_keeps_terminal_publication_evidence(
    mock_run_workflow: MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_run_workflow._publish_context["terminalPublication"] = {
        "intent": "terminal_checkpoint",
        "status": "pushed",
        "reasonCode": "graceful_failure_checkpoint_pushed",
        "source": "live_workspace",
        "attempted": True,
        "branchPushed": True,
        "branchName": "mm/workflow/recovered-work",
        "headSha": "abc123",
        "baseBranch": "main",
        "remoteVerified": True,
        "evidenceRef": "artifact://terminal-publication",
        "idempotencyKey": "terminal-checkpoint-v1:run-1",
    }

    summary = await _finalize_and_capture_summary(
        monkeypatch,
        mock_run_workflow,
        parameters={"publishMode": "branch"},
        status="failed",
        error="validation failed",
    )

    assert summary["finishOutcome"]["code"] == "FAILED"
    assert summary["finishOutcome"]["reason"] == "validation failed"
    assert summary["publish"]["intent"] == "terminal_checkpoint"
    assert summary["publish"]["status"] == "pushed"
    assert summary["publish"]["branchName"] == "mm/workflow/recovered-work"
    assert summary["publish"]["remoteVerified"] is True
    assert summary["publish"]["evidenceRef"] == "artifact://terminal-publication"


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("verdict,expected", [
    ("BLOCKED", "verification_blocked"),
    ("NO_DETERMINATION", "verification_blocked"),
    (None, "verification_blocked"),
    ("INVALID", "verification_blocked"),
    ("ADDITIONAL_WORK_NEEDED", "failed"),
])
def test_preserved_draft_projects_unmet_objective_without_changing_lifecycle(
    mock_run_workflow, monkeypatch, enabled, verdict, expected
):
    workflow = mock_run_workflow
    patches = {
        RUN_MOONSPEC_DRAFT_COMPLETION_OUTCOME_PATCH,
        "run-objective-outcome-projection-v1",
    }
    if enabled:
        patches.add("run-incomplete-draft-objective-outcome-v1")
    monkeypatch.setattr(run_workflow_module.workflow, "patched", patches.__contains__)
    memos = []
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", memos.append)
    workflow._record_moonspec_verify_gate(
        node_id="verify-final", outputs={"verdict": verdict, "diagnostics_ref": "art_verify"}
    )
    workflow._activate_moonspec_draft_publication("Required verification is incomplete.")
    workflow._pull_request_url = "https://github.com/org/repo/pull/7"
    workflow._publish_context["pullRequestUrl"] = workflow._pull_request_url
    workflow._publish_status = "published"
    workflow._authoritative_publish_outcome_enabled = True
    status, message, failed = workflow._determine_publish_completion(parameters={"publishMode": "pr"})
    assert (status, failed) == ("success", False)
    workflow._state = "completed"
    workflow._update_memo()
    assert memos[-1]["objectiveOutcome"] == (expected if enabled else "succeeded")
    assert ("Workflow completed successfully" in message) is not enabled
    assert workflow._pull_request_url in message
    assert workflow._attention_required is True


@pytest.mark.parametrize("state,expected", [("failed", "failed"), ("canceled", "cancelled")])
def test_incomplete_draft_keeps_failed_or_canceled_terminal_objective(
    mock_run_workflow, monkeypatch, state, expected
):
    workflow = mock_run_workflow
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda key: key in {
        "run-objective-outcome-projection-v1", "run-incomplete-draft-objective-outcome-v1"
    })
    memos = []
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", memos.append)
    workflow._moonspec_gate_verdict = "BLOCKED"
    workflow._activate_moonspec_draft_publication("Required verification is incomplete.")
    workflow._state = state
    workflow._update_memo()
    assert memos[-1]["objectiveOutcome"] == expected


@pytest.mark.parametrize("draft,verdict", [(False, "BLOCKED"), (True, "FULLY_IMPLEMENTED")])
def test_draft_objective_projection_does_not_reclassify_accepted_or_unrelated_work(
    mock_run_workflow, monkeypatch, draft, verdict
):
    workflow = mock_run_workflow
    monkeypatch.setattr(run_workflow_module.workflow, "patched", lambda key: key in {
        "run-objective-outcome-projection-v1", "run-incomplete-draft-objective-outcome-v1"
    })
    memos = []
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", memos.append)
    workflow._moonspec_gate_verdict = verdict
    if draft:
        workflow._activate_moonspec_draft_publication("Earlier gate was incomplete.")
    workflow._state = "completed"
    workflow._update_memo()
    assert memos[-1]["objectiveOutcome"] == "succeeded"
    assert "Workflow completed successfully" in workflow._compose_success_completion_message()


@pytest.mark.asyncio
async def test_preserved_draft_finalization_keeps_publication_and_blocked_objective(
    mock_run_workflow, monkeypatch
):
    workflow = mock_run_workflow
    monkeypatch.setattr(run_workflow_module.workflow, "patched", _all_patches_except_empty_skillset)
    memos = []
    monkeypatch.setattr(run_workflow_module.workflow, "upsert_memo", memos.append)
    workflow._record_moonspec_verify_gate(
        node_id="verify-final", outputs={"verdict": "BLOCKED", "diagnostics_ref": "art_verify"}
    )
    workflow._activate_moonspec_draft_publication("Required GPU evidence is unavailable.")
    workflow._pull_request_url = "https://github.com/org/repo/pull/7"
    workflow._publish_context["pullRequestUrl"] = workflow._pull_request_url
    workflow._publish_context["objectiveOutcome"] = "succeeded"
    workflow._publish_status = "published"
    workflow._authoritative_publish_outcome_enabled = True
    status, message, failed = workflow._determine_publish_completion(parameters={"publishMode": "pr"})
    assert (status, failed) == ("success", False)
    summary = await _finalize_and_capture_summary(
        monkeypatch, workflow, parameters={"publishMode": "pr"}, status=status
    )
    assert summary["finishOutcome"]["code"] == "PUBLISHED_PR"
    assert summary["publish"]["status"] == "published"
    assert summary["publishContext"]["objectiveOutcome"] == "verification_blocked"
    assert workflow._summary_ref == "artifact://summary"
    workflow._set_state("completed", message)
    assert workflow._state == "completed"
    assert memos[-1]["objectiveOutcome"] == "verification_blocked"
    assert "completed successfully" not in memos[-1]["summary"]
    assert workflow._pull_request_url in memos[-1]["summary"]
    assert workflow._attention_required is True


@pytest.fixture
def unverified_publication_gate():
    return {
        "verdict": "FULLY_IMPLEMENTED",
        "recommendedNextAction": "advance",
        "recoverableInCurrentRuntime": False,
        "validatedRefs": {
            "acceptance": {
                "schemaVersion": "acceptance/v1",
                "subject": {
                    "repository": "org/repo",
                    "revision": "abc",
                    "contentDigest": "git-tree:abc",
                },
                "scope": {
                    "sourceRef": "org/repo#7",
                    "sourceDigest": "sha256:source",
                    "complete": True,
                    "requirementIds": ["AC-1", "AC-2"],
                },
                "completionTarget": {
                    "ref": "refs/heads/main",
                    "revision": "def",
                    "contentDigest": "git-tree:def",
                },
                "evidence": [
                    {"requirementId": "AC-1", "evidenceRefs": ["test:ac-1"]},
                    {
                        "requirementId": "AC-2",
                        "unverified": {
                            "reason": "Needs a GPU render host.",
                            "verifiableBy": "the repository's GPU CI lane",
                        },
                    },
                ],
                "freshness": {"policy": "content"},
            }
        },
    }


def test_passing_gate_lists_unverified_criteria_in_native_pr_body(
    mock_run_workflow: MoonMindRunWorkflow,
    unverified_publication_gate,
) -> None:
    mock_run_workflow._record_moonspec_verify_gate(
        node_id="verify-final",
        outputs={"moonSpecVerify": unverified_publication_gate},
    )

    assert mock_run_workflow._apply_blocking_moonspec_gate_to_publish() is False
    body = mock_run_workflow._resolve_native_pr_body(
        publish_payload={"prBody": "Implements the change."},
        task_payload={},
    )
    assert body.startswith("Implements the change.")
    assert "## Unverified criteria" in body
    assert (
        "- AC-2: Needs a GPU render host. Verifiable by: the repository's GPU CI lane"
        in body
    )
    assert "AC-1" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False], ids=["current", "retained-history"])
@pytest.mark.parametrize("unverified", [True, False], ids=["disclose", "clear-stale"])
async def test_reused_issue_pr_synchronizes_current_unverified_criteria(
    mock_run_workflow,
    monkeypatch,
    unverified_publication_gate,
    enabled,
    unverified,
):
    workflow = mock_run_workflow
    workflow._repo = "org/repo"
    workflow._assessment_context = {"assessmentVerdict": "PARTIALLY_IMPLEMENTED"}
    workflow._pull_request_url = "https://github.com/org/repo/pull/7"
    if not unverified:
        row = unverified_publication_gate["validatedRefs"]["acceptance"]["evidence"][1]
        row.pop("unverified")
        row["evidenceRefs"] = ["test:ac-2"]
    workflow._publish_context["moonSpecGate"] = unverified_publication_gate
    execute_activity = AsyncMock(return_value={"updated": True})
    monkeypatch.setattr(
        run_workflow_module.workflow, "execute_activity", execute_activity
    )
    monkeypatch.setattr(
        run_workflow_module.workflow,
        "patched",
        lambda key: (
            enabled
            if key == "run-unverified-pr-disclosure-v1"
            else _all_patches_except_empty_skillset(key)
        ),
    )
    url = await workflow._ensure_issue_implement_pr_before_status(
        node={"annotations": {"issueImplementRole": "code-review-handoff"}},
        parameters={
            "publishMode": "pr",
            "workflow": {
                "inputs": {"github_issue": {"repository": "org/repo", "number": 1}}
            },
        },
    )
    assert url == "https://github.com/org/repo/pull/7"
    if not enabled:
        execute_activity.assert_not_awaited()
        return
    execute_activity.assert_awaited_once()
    activity, payload = execute_activity.await_args.args
    assert activity == "repo.sync_pr_unverified_criteria"
    assert payload["repo"] == "org/repo"
    assert payload["prUrl"] == url
    assert ("AC-2" in payload["section"]) is unverified
    assert "AC-1" not in payload["section"]


@pytest.mark.parametrize("unverified", [True, False])
def test_issue_publication_handoff_preserves_unverified_requirement(
    mock_run_workflow, monkeypatch, unverified_publication_gate, unverified,
):
    workflow = mock_run_workflow
    monkeypatch.setattr(
        run_workflow_module.workflow, "patched", _all_patches_except_empty_skillset
    )
    if not unverified:
        row = unverified_publication_gate["validatedRefs"]["acceptance"]["evidence"][1]
        row.pop("unverified")
        row["evidenceRefs"] = ["test:ac-2"]
    unverified_publication_gate["validatedRefs"]["acceptance"]["subject"]["revision"] = "a" * 40
    workflow._publish_context["moonSpecGate"] = unverified_publication_gate
    link = "https://github.com/org/repo/pull/7"
    result = workflow._issue_pr_remaining_requirements(link)
    if unverified:
        assert result["prUrl"] == link
        assert result["remainingRequirements"] == [
            "AC-2: Needs a GPU render host. Verifiable by: the repository's GPU CI lane"
        ]
        assert result["prHead"] == unverified_publication_gate["validatedRefs"]["acceptance"]["subject"]["revision"]
        assert result["retainedObligations"] == [{"requirementId": "AC-2"}]
    else:
        assert result == {}


@pytest.mark.asyncio
async def test_pr_disclosure_failure_preserves_confirmed_creation(
    mock_run_workflow,
    monkeypatch,
    unverified_publication_gate,
):
    workflow = mock_run_workflow
    workflow._assessment_context = {"assessmentVerdict": "PARTIALLY_IMPLEMENTED"}
    workflow._record_accepted_published_head(
        {
            "acceptedRepositoryEvidence": {
                "publicationAuthorized": True,
                "candidateContaminated": False,
                "pushStatus": "pushed",
                "branch": "candidate",
                "headSha": "a" * 40,
                "baseBranch": "main",
            }
        }
    )
    workflow._publish_context["moonSpecGate"] = unverified_publication_gate
    url = "https://github.com/org/repo/pull/7"
    execute_activity = AsyncMock(
        side_effect=[{"url": url}, RuntimeError("disclosure unavailable")]
    )
    monkeypatch.setattr(
        run_workflow_module.workflow, "execute_activity", execute_activity
    )
    monkeypatch.setattr(
        run_workflow_module.workflow, "patched", _all_patches_except_empty_skillset
    )
    with pytest.raises(RuntimeError, match="disclosure unavailable"):
        await workflow._ensure_issue_implement_pr_before_status(
            node={"annotations": {"issueImplementRole": "code-review-handoff"}},
            parameters={"publishMode": "pr"},
        )
    assert workflow._pull_request_url == url
    assert workflow._publish_context["pullRequestUrl"] == url
    assert workflow._publish_status == "published"


@pytest.mark.parametrize("text", ["Environment detail " * 20000, "😀" * 20000], ids=["ascii", "unicode"])
def test_long_unverified_disclosure_preserves_rows_with_report_backed_previews(
    mock_run_workflow, unverified_publication_gate, text
):
    gate = unverified_publication_gate
    gate["gateResultRef"] = "art_complete_report"
    binding = gate["validatedRefs"]["acceptance"]
    binding["evidence"] = [
        {"requirementId": f"AC-{i}", "unverified": {"reason": text, "verifiableBy": text}}
        for i in range(20)
    ]
    binding["scope"]["requirementIds"] = [row["requirementId"] for row in binding["evidence"]]
    mock_run_workflow._publish_context["moonSpecGate"] = gate
    section = mock_run_workflow._moonspec_unverified_body_section()
    assert len(section.encode("utf-8")) <= 32000
    assert "are previews" in section
    assert "art_complete_report" in section
    for row in binding["evidence"]:
        assert row["requirementId"] in section
        assert row["unverified"]["reason"] == text


@pytest.mark.asyncio
@pytest.mark.parametrize('current', [True, False], ids=['current', 'retained-history'])
async def test_disclosure_sync_binds_verified_candidate_head(
    mock_run_workflow, monkeypatch, unverified_publication_gate, current
):
    owner = mock_run_workflow
    owner._publish_context['moonSpecGate'] = unverified_publication_gate
    owner._publish_context['acceptedPublishedHead'] = {'branch': 'work', 'headSha': 'newer-head'}
    execute = AsyncMock()
    monkeypatch.setattr(run_workflow_module.workflow, 'execute_activity', execute)
    monkeypatch.setattr(run_workflow_module.workflow, 'patched', lambda key: current if key == 'run-unverified-pr-head-binding-v1' else True)
    await owner._sync_pr_unverified_criteria('https://github.com/org/repo/pull/7')
    payload = execute.await_args.args[1]
    if current:
        assert payload['expectedHeadSha'] == 'abc'
    else:
        assert 'expectedHeadSha' not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', [False, True])
@pytest.mark.parametrize('current', [True, False], ids=['current', 'retained-history'])
async def test_nonpassing_draft_discloses_unverified_without_accepting_success(
    mock_run_workflow, monkeypatch, unverified_publication_gate, invalid, current
):
    from moonmind.workflows.skills.acceptance_contract import acceptance_evidence
    gate = unverified_publication_gate
    gate['verdict'] = 'ADDITIONAL_WORK_NEEDED'
    gate['recommendedNextAction'] = 'remediate'
    gate['remainingWork'] = [{'requirement': 'AC-1', 'gapType': 'implementation'}]
    binding = gate['validatedRefs']['acceptance']
    binding['verificationMap'] = [{'id': 'AC-1'}, {'id': 'AC-2'}]
    binding['evidence'][0]['status'] = 'PARTIAL'
    binding['evidence'][1]['status'] = 'UNVERIFIED'
    gate['invalid'] = invalid
    owner = mock_run_workflow
    owner._publish_context['moonSpecGate'] = gate
    assert acceptance_evidence(gate) is None
    execute = AsyncMock()
    monkeypatch.setattr(run_workflow_module.workflow, 'execute_activity', execute)
    monkeypatch.setattr(run_workflow_module.workflow, 'patched', lambda key: current if key == 'run-unverified-pr-head-binding-v1' else True)
    body = owner._resolve_native_pr_body(publish_payload={'prBody': 'Incomplete implementation'}, task_payload={})
    await owner._sync_pr_unverified_criteria('https://github.com/org/repo/pull/7')
    if invalid or not current:
        assert 'AC-2' not in body
        execute.assert_not_awaited()
    else:
        assert 'AC-2' in body and 'Needs a GPU render host.' in body
        assert 'AC-1' not in body
        assert execute.await_args.args[1]['expectedHeadSha'] == 'abc'
        assert 'AC-2' in execute.await_args.args[1]['section']
        assert acceptance_evidence(gate) is None


@pytest.mark.parametrize('current', [True, False], ids=['current', 'retained-history'])
def test_native_disclosure_labels_initial_snapshot_and_current_comment(
    mock_run_workflow, monkeypatch, unverified_publication_gate, current
):
    owner = mock_run_workflow
    owner._publish_context['moonSpecGate'] = unverified_publication_gate
    monkeypatch.setattr(run_workflow_module.workflow, 'patched', lambda key: current if key == 'run-unverified-pr-comment-disclosure-v1' else True)
    body = owner._resolve_native_pr_body(publish_payload={'prBody': 'Implementation'}, task_payload={})
    assert 'AC-2' in body
    assert ('Initial verification snapshot for revision abc.' in body) is current
    assert ('latest MoonMind verification-disclosure comment' in body) is current


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [True, False], ids=["current", "retained-history"])
async def test_issue_handoff_accepts_same_repository_alias_on_landed_target(
    mock_run_workflow, monkeypatch, unverified_publication_gate, current,
):
    owner = mock_run_workflow
    owner._repo = "org/repo"
    owner._canonical_no_commit_outcome_enabled = True
    owner._assessment_context = {"assessmentVerdict": "PARTIALLY_IMPLEMENTED"}
    gate = unverified_publication_gate
    binding = gate["validatedRefs"]["acceptance"]
    binding["subject"]["repository"] = "https://github.com/org/repo.git"
    binding["completionTarget"] = {
        "ref": "refs/heads/main", "revision": "abc", "contentDigest": "git-tree:abc",
    }
    original_gate = json.loads(json.dumps(gate))
    owner._publish_context["moonSpecGate"] = gate
    monkeypatch.setattr(
        run_workflow_module.workflow, "patched",
        lambda key: current if key == "run-acceptance-repository-identity-v1"
        else _all_patches_except_empty_skillset(key),
    )
    execute = AsyncMock()
    monkeypatch.setattr(run_workflow_module.workflow, "execute_activity", execute)
    parameters = {
        "publishMode": "pr", "workflow": {"appliedStepTemplates": [
            {"slug": "github-issue-implement", "version": "1.0.0"},
        ]},
    }
    owner._record_publish_result(
        parameters=parameters, execution_result={"outputs": {"push_status": "no_commits"}},
    )
    node = {"annotations": {"issueImplementRole": "code-review-handoff"}}
    if current:
        assert await owner._ensure_issue_implement_pr_before_status(
            node=node, parameters=parameters,
        ) is None
        assert owner._publish_status == "not_required"
        assert owner._target_acceptance_evidence() is gate
    else:
        with pytest.raises(ValueError, match="remotely verified branch"):
            await owner._ensure_issue_implement_pr_before_status(node=node, parameters=parameters)
    execute.assert_not_awaited()
    assert gate == original_gate
    assert owner._assessment_context["assessmentVerdict"] == "PARTIALLY_IMPLEMENTED"
