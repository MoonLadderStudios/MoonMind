from __future__ import annotations

import dis
from datetime import datetime, timezone
from typing import Any

import pytest

from moonmind.workflows.temporal.workflows import run as run_module
from moonmind.workflows.skills.approval_policy import StepGateResult
from moonmind.workflows.temporal.bounded_story_loop import (
    LoopAttempt, TypedGateResult,
    bounded_story_loop_resume_decision,
    bounded_story_loop_scope_guard,
    bounded_story_loop_step_effects,
)
from moonmind.workflows.temporal.publication_recovery import (
    prepare_publication_feasibility,
)
from moonmind.workflows.temporal.workflows.run import (
    RUN_BOUNDED_STORY_LOOP_FEEDBACK_PROGRESS_PATCH,
    RUN_BOUNDED_STORY_LOOP_PROGRESS_BUDGET_PATCH,
    RUN_BOUNDED_STORY_LOOP_REMEDIATION_BUDGET_PATCH,
    RUN_TERMINAL_GATE_PUBLISHED_HEAD_FEASIBILITY_PATCH,
    RUN_TERMINAL_GATE_PUBLISHED_WORKSPACE_HEAD_PATCH,
    MoonMindRunWorkflow,
)


def test_report_repair_falls_back_outside_workflow_but_propagates_patch_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = MoonMindRunWorkflow()
    assert parent._moonspec_contract_repair_max_attempts() == 2

    def failed_patch(marker: str) -> bool:
        raise RuntimeError(f"cannot read {marker}")

    monkeypatch.setattr(run_module.workflow, "patched", failed_patch)
    with pytest.raises(
        RuntimeError, match=run_module.RUN_MOONSPEC_GATE_CONTRACT_SINGLE_REPAIR_PATCH
    ):
        parent._moonspec_contract_repair_max_attempts()


@pytest.mark.asyncio
async def test_terminal_remaining_work_is_persisted_redacted_and_linked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    captured: dict[str, Any] = {}

    async def fake_write_json_artifact(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "art_remaining_work_final"

    monkeypatch.setattr(workflow, "_write_json_artifact", fake_write_json_artifact)
    monkeypatch.setattr(
        run_module.workflow,
        "now",
        lambda: datetime(2026, 7, 23, tzinfo=timezone.utc),
    )

    ref = await workflow._materialize_remaining_work_artifact(
        gate=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="high",
            blocking_evidence_refs=("artifact://verification/final",),
            issues=(
                {
                    "remainingWork": "token=super-secret",
                    "requiredCheck": "pytest tests/unit",
                    "suggestedFile": "moonmind/workflows/run.py",
                },
            ),
            remaining_work_ref="artifact://gate/final",
        ),
        gate_result_ref="artifact://gate/final",
        workspace_head_ref="artifact://workspace/final",
    )

    assert ref == "artifact://art_remaining_work_final"
    assert captured["payload"]["schemaVersion"] == "remaining-work/v1"
    assert captured["payload"]["gaps"] == ["token=[REDACTED]"]
    assert captured["payload"]["sourceGateResultRef"] == "artifact://gate/final"
    assert captured["payload"]["sourceVerificationRef"] == (
        "artifact://verification/final"
    )
    assert captured["payload"]["workspaceHeadRef"] == "artifact://workspace/final"


@pytest.mark.asyncio
async def test_terminal_remaining_work_persistence_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()

    async def fail_write(**_kwargs: Any) -> str:
        raise RuntimeError("artifact persistence unavailable")

    monkeypatch.setattr(workflow, "_write_json_artifact", fail_write)
    monkeypatch.setattr(
        run_module.workflow,
        "now",
        lambda: datetime(2026, 7, 23, tzinfo=timezone.utc),
    )

    with pytest.raises(RuntimeError, match="artifact persistence unavailable"):
        await workflow._materialize_remaining_work_artifact(
            gate=StepGateResult(
                verdict="ADDITIONAL_WORK_NEEDED",
                confidence="high",
                issues=({"remainingWork": "finish tests"},),
                remaining_work_ref="artifact://gate/final",
            ),
            gate_result_ref="artifact://gate/final",
            workspace_head_ref="artifact://workspace/final",
        )


@pytest.mark.asyncio
async def test_terminal_remaining_work_reuses_authoritative_verifier_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()

    async def unexpected_write(**_kwargs: Any) -> str:
        raise AssertionError("authoritative verifier evidence must be reused")

    monkeypatch.setattr(workflow, "_write_json_artifact", unexpected_write)
    monkeypatch.setattr(
        workflow,
        "_workflow_patch_enabled",
        lambda _patch_id: True,
    )

    ref = await workflow._materialize_remaining_work_artifact(
        gate=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="high",
            remaining_work_ref="artifact://verification/final",
        ),
        gate_result_ref="artifact://gate/final",
        workspace_head_ref="artifact://workspace/final",
    )

    assert ref == "artifact://verification/final"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "observation",
    [
        pytest.param(
            {
                "authoritative": True,
                "authorityAvailable": True,
                "remoteBranchExists": True,
                "remoteHeadSha": "def456",
                "conflictingEvidence": True,
            },
            id="branch-moved",
        ),
        pytest.param(
            {
                "authoritative": True,
                "authorityAvailable": True,
                "remoteBranchExists": False,
            },
            id="branch-deleted",
        ),
        pytest.param(
            {
                "authoritative": False,
                "authorityAvailable": True,
                "transientAbsenceOnly": True,
            },
            id="github-unavailable",
        ),
    ],
)
async def test_published_workspace_head_requires_unchanged_remote_tip(
    monkeypatch: pytest.MonkeyPatch,
    observation: dict[str, Any],
) -> None:
    """Accepted push evidence is historical; only the current tip is preserved."""

    workflow = MoonMindRunWorkflow()
    workflow._repo = "MoonLadderStudios/MoonMind"
    workflow._publish_context["acceptedPublishedHead"] = {
        "branch": "partial-work",
        "headSha": "abc123",
        "baseBranch": "main",
    }

    async def fake_execute_activity(activity_type: str, *_args: Any, **_kwargs: Any):
        assert activity_type == "publication_recovery.observe"
        return observation

    async def unexpected_write(**_kwargs: Any) -> str:
        raise AssertionError("an unverified head must not be recorded as preserved")

    monkeypatch.setattr(run_module.workflow, "execute_activity", fake_execute_activity)
    monkeypatch.setattr(
        run_module.workflow,
        "patched",
        lambda patch_id: patch_id == RUN_TERMINAL_GATE_PUBLISHED_WORKSPACE_HEAD_PATCH,
    )
    monkeypatch.setattr(workflow, "_write_json_artifact", unexpected_write)

    assert await workflow._persist_published_workspace_head() is None


def test_terminal_handoff_side_effects_have_replay_patch_boundary() -> None:
    instructions = tuple(dis.get_instructions(MoonMindRunWorkflow._run_execution_stage))

    patch_offset = next(
        instruction.offset
        for instruction in instructions
        if instruction.argval == "RUN_WORKFLOW_GATE_TERMINAL_HANDOFF_PATCH"
    )
    materialize_offset = next(
        instruction.offset
        for instruction in instructions
        if instruction.argval == "_materialize_remaining_work_artifact"
    )
    persist_offset = next(
        instruction.offset
        for instruction in instructions
        if instruction.argval == "_persist_terminal_gate_handoff"
    )
    assert patch_offset < materialize_offset
    assert patch_offset < persist_offset


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("publish_mode", "feasible", "reason"),
    [
        ("pr", False, "no_candidate_change"),
        ("none", True, "commits_ahead_of_base"),
        ("pr", False, "publication_unauthorized"),
        ("pr", False, "candidate_contaminated"),
        ("pr", False, "publication_state_ambiguous"),
    ],
)
async def test_artifact_backed_terminal_handoff_persists_all_fallback_cases(
    monkeypatch: pytest.MonkeyPatch,
    publish_mode: str,
    feasible: bool,
    reason: str,
) -> None:
    workflow = MoonMindRunWorkflow()
    captured: dict[str, Any] = {}

    async def fake_write_json_artifact(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "art_terminal_handoff_final"

    monkeypatch.setattr(workflow, "_write_json_artifact", fake_write_json_artifact)

    ref = await workflow._persist_terminal_gate_handoff(
        feasibility={"feasible": feasible, "reason": reason},
        publish_mode=publish_mode,
        remaining_work_ref="artifact://remaining/final",
        workspace_head_ref="artifact://workspace/final",
    )

    assert ref == "artifact://art_terminal_handoff_final"
    assert captured["name"] == "reports/terminal_gate_handoff.json"
    assert captured["payload"]["publicationFeasible"] is feasible
    assert captured["payload"]["publicationAttempted"] is False
    assert captured["payload"]["reason"] == reason
    assert captured["payload"]["remainingWorkRef"] == "artifact://remaining/final"
    assert captured["payload"]["workspaceHeadRef"] == "artifact://workspace/final"
    assert workflow._publish_context["terminalGateHandoff"]["artifactRef"] == ref
    assert ("noChangeHandoff" in workflow._publish_context) is (not feasible)


def _explicit_remediation_chain(max_attempts: int) -> list[dict[str, object]]:
    nodes: list[dict[str, object]] = [
        {
            "id": "verify-initial",
            "inputs": {"selectedSkill": "moonspec-verify"},
        }
    ]
    for attempt in range(1, max_attempts + 1):
        nodes.extend(
            [
                {
                    "id": f"remediate-{attempt}",
                    "inputs": {
                        "annotations": {
                            "issueImplementRole": "moonspec-remediation",
                            "moonSpecRemediationAttempt": attempt,
                            "moonSpecRemediationMaxAttempts": max_attempts,
                        }
                    },
                },
                {
                    "id": f"verify-{attempt}",
                    "inputs": {
                        "selectedSkill": "moonspec-verify",
                        "annotations": {
                            "issueImplementRole": "moonspec-verification-gate",
                            "moonSpecRemediationAttempt": attempt,
                            "moonSpecRemediationMaxAttempts": max_attempts,
                            "moonSpecFinalRemediationGate": (
                                attempt == max_attempts
                            ),
                        },
                    },
                },
            ]
        )
    return nodes


def test_workflow_boundary_records_failed_attempt_refs_without_publication() -> None:
    effects = bounded_story_loop_step_effects(
        LoopAttempt.model_validate(
            {
                "attemptOrdinal": 1,
                "kind": "implementation",
                "stepExecutionId": "workflow:run:implement-story:execution:1",
                "checkpointBeforeRef": "artifact://checkpoint/before",
                "checkpointAfterRef": "artifact://checkpoint/after",
                "candidateDiffRef": "artifact://diff/candidate",
                "gateResultRef": "artifact://gate/attempt-1",
                "terminalDisposition": "failed_with_remaining_work",
            }
        ),
        TypedGateResult.model_validate(
            {
                "verdict": "ADDITIONAL_WORK_NEEDED",
                "gateResultRef": "artifact://gate/attempt-1",
                "remainingWorkRef": "artifact://remaining-work",
            }
        ),
    )

    assert effects["commitAllowed"] is False
    assert effects["publicationAllowed"] is False
    assert effects["candidateDiffRef"] == "artifact://diff/candidate"
    assert effects["checkpointRefs"] == [
        "artifact://checkpoint/before",
        "artifact://checkpoint/after",
    ]


def test_workflow_boundary_allows_publication_for_accepted_latest_attempt() -> None:
    effects = bounded_story_loop_step_effects(
        LoopAttempt.model_validate(
            {
                "attemptOrdinal": 2,
                "kind": "remediation",
                "stepExecutionId": "workflow:run:remediate-story:execution:2",
                "checkpointBeforeRef": "artifact://checkpoint/before-2",
                "checkpointAfterRef": "artifact://checkpoint/after-2",
                "acceptedOutputRef": "artifact://accepted-output",
                "gateResultRef": "artifact://gate/attempt-2",
                "terminalDisposition": "accepted",
            }
        ),
        TypedGateResult.model_validate(
            {
                "verdict": "FULLY_IMPLEMENTED",
                "terminalDisposition": "accepted",
                "gateResultRef": "artifact://gate/attempt-2",
            }
        ),
    )

    assert effects["commitAllowed"] is True
    assert effects["publicationAllowed"] is True
    assert effects["acceptedOutputRef"] == "artifact://accepted-output"


def test_resume_decision_requires_checkpoint_and_digest_match() -> None:
    decision = bounded_story_loop_resume_decision(
        {
            "loopId": "loop-1",
            "recoveryCheckpointRef": "artifact://checkpoint/recovery",
            "selectedItemDigest": "sha256:item-1",
            "resumeFromAttemptOrdinal": 2,
        },
        current_selected_item_digest="sha256:item-1",
    )

    assert decision["allowed"] is True
    assert decision["mode"] == "checkpoint_backed_resume"

    denied = bounded_story_loop_resume_decision(
        {
            "loopId": "loop-1",
            "recoveryCheckpointRef": "artifact://checkpoint/recovery",
            "selectedItemDigest": "sha256:item-1",
            "resumeFromAttemptOrdinal": 2,
        },
        current_selected_item_digest="sha256:other",
    )
    assert denied["allowed"] is False
    assert denied["reason"] == "selected_item_digest_mismatch"
    assert denied["fallback"] != "full_rerun"


def test_scope_guard_keeps_full_autonomous_supervisor_gated() -> None:
    allowed = bounded_story_loop_scope_guard(
        selected_item_digest="sha256:item-1",
        candidate_item_digests=["sha256:item-1"],
        full_supervisor_enabled=False,
    )
    assert allowed["allowed"] is True

    denied = bounded_story_loop_scope_guard(
        selected_item_digest="sha256:item-1",
        candidate_item_digests=["sha256:item-1", "sha256:item-2"],
        full_supervisor_enabled=False,
    )
    assert denied["allowed"] is False
    assert denied["reason"] == "unrelated_work_selection_rejected"

    supervisor = bounded_story_loop_scope_guard(
        selected_item_digest="sha256:item-1",
        candidate_item_digests=["sha256:item-1"],
        full_supervisor_enabled=True,
    )
    assert supervisor["allowed"] is False
    assert supervisor["reason"] == "full_autonomous_supervisor_gated"


def test_workflow_payload_records_compiled_bounded_story_loop_context() -> None:
    workflow = MoonMindRunWorkflow()

    workflow._record_bounded_story_loop_context(
        {},
        {
            "boundedStoryLoop": {
                "selectedItemRef": "artifact://story/item-1",
                "selectedItemDigest": "sha256:item-1",
                "publishMode": "pr",
                "mergeAutomationEnabled": True,
                "budgets": {
                    "maxAttempts": 3,
                    "maxConsecutiveNoProgressAttempts": 2,
                    "maxRepeatedFailedCommands": 2,
                    "maxUnsafeOrPolicyDeniedAttempts": 0,
                },
            }
        },
    )

    context = workflow._publish_context["boundedStoryLoop"]
    assert context == {
        "selectedItemRef": "artifact://story/item-1",
        "selectedItemDigest": "sha256:item-1",
        "nodeKinds": [
            "implementation",
            "verification",
            "remediation",
            "post_remediation_verification",
            "publication_evaluation",
        ],
        "publishMode": "pr",
        "mergeAutomationEnabled": True,
        "budgets": {
            "maxAttempts": 3,
            "maxConsecutiveNoProgressAttempts": 2,
            "maxRepeatedFailedCommands": 2,
            "maxUnsafeOrPolicyDeniedAttempts": 0,
            "maxEvidenceRetries": 2,
            "maxInfrastructureRetries": 2,
            "maxContractRepairAttempts": 1,
            "providerBudget": None,
            "tokenBudget": None,
            "costBudget": None,
            "consumed": {},
        },
        "scopeGuard": {"allowed": True, "reason": "selected_item_only"},
    }


def test_workflow_payload_rejects_full_supervisor_for_bounded_story_loop() -> None:
    workflow = MoonMindRunWorkflow()

    with pytest.raises(ValueError, match="full_autonomous_supervisor_gated"):
        workflow._record_bounded_story_loop_context(
            {},
            {
                "boundedStoryLoop": {
                    "selectedItemRef": "artifact://story/item-1",
                    "selectedItemDigest": "sha256:item-1",
                    "fullSupervisorEnabled": True,
                    "budgets": {
                        "maxAttempts": 3,
                        "maxConsecutiveNoProgressAttempts": 2,
                        "maxRepeatedFailedCommands": 2,
                        "maxUnsafeOrPolicyDeniedAttempts": 0,
                    },
                }
            },
        )


def test_parent_loop_continues_from_structured_gate_when_remediation_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(workflow, "_workflow_patch_enabled", lambda _: True)
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-1", "attempt": 1, "artifacts": {}}
    ]
    workflow._step_terminal_dispositions["verify-1"] = "accepted"

    decision = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            validated_refs={"diffRef": "artifact://diff/attempt-1"},
            invalidated_refs=("artifact://superseded/output-1",),
            remaining_work_ref="artifact://remaining-work/attempt-1",
            recommended_next_action="reattempt_current_step",
            target_logical_step_id="remediate-1",
            workspace_policy_recommendation=(
                "apply_previous_execution_diff_to_clean_baseline"
            ),
        ),
        gate_result_ref="artifact://gate/attempt-1",
        ordered_nodes=[
            {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
            {
                "id": "remediate-1",
                "inputs": {
                    "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
                },
            },
            {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        ],
        current_index=0,
    )

    assert decision["continueLoop"] is True
    assert decision["nextAttemptKind"] == "remediation"
    assert decision["remainingWorkRef"] == "artifact://remaining-work/attempt-1"
    assert decision["hasRemainingRemediationStep"] is True
    assert (
        workflow._publish_context["boundedStoryLoop"]["continuationDecision"]
        == decision
    )
    assert decision["gate"]["progressSignature"]


@pytest.mark.parametrize("stop_patch_enabled", [False, True])
@pytest.mark.parametrize(
    "action", [None, "reattempt_current_step", "needs_human", "blocked"]
)
def test_parent_loop_honors_explicit_stop_with_legacy_replay_default(
    monkeypatch,
    stop_patch_enabled,
    action,
):
    parent = MoonMindRunWorkflow()
    monkeypatch.setattr(
        parent,
        "_workflow_patch_enabled",
        lambda patch: (
            stop_patch_enabled
            if patch == (run_module.RUN_VERIFIER_REMEDIATION_STOP_AUTHORITY_PATCH)
            else True
        ),
    )
    gate = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        remaining_work_ref="artifact://remaining/latest",
        recommended_next_action=action,
    )
    decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=gate,
        gate_result_ref="artifact://gate/latest",
        current_index=0,
        ordered_nodes=[
            {"id": "verify", "inputs": {"selectedSkill": "moonspec-verify"}},
            {
                "id": "repair",
                "inputs": {
                    "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
                },
            },
            {"id": "verify-next", "inputs": {"selectedSkill": "moonspec-verify"}},
        ],
    )
    should_stop = stop_patch_enabled and action in {"needs_human", "blocked"}
    assert decision["continueLoop"] is not should_stop
    assert decision["remainingWorkRef"] == gate.remaining_work_ref
    if should_stop:
        assert decision["state"] == action
        assert decision["reason"] == f"verification_requested_{action}"


def test_parent_loop_stops_when_verification_makes_no_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(workflow, "_workflow_patch_enabled", lambda _: True)
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-1", "attempt": 1, "artifacts": {}},
        {"logicalStepId": "verify-2", "attempt": 1, "artifacts": {}},
    ]
    workflow._step_terminal_dispositions.update(
        {"verify-1": "accepted", "verify-2": "accepted"}
    )
    gate_result = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        confidence="medium",
        issues=({"requirement": "still failing", "status": "unmet"},),
        remaining_work_ref="artifact://remaining-work/unchanged",
        recommended_next_action="reattempt_current_step",
        target_logical_step_id="remediate-2",
    )
    ordered_nodes = [
        {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-1",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-2",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
    ]

    first = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=gate_result,
        gate_result_ref="artifact://gate/attempt-1",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    second = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-2",
        gate_result=gate_result,
        gate_result_ref="artifact://gate/attempt-2",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )

    assert first["continueLoop"] is True
    assert second["continueLoop"] is True
    assert second["reason"] == "verification_requested_remediation"
    assert second["budget"]["consumed"]["consecutiveNoProgressAttempts"] == 1
    assert second["hasRemainingRemediationStep"] is True


def test_semantic_no_progress_budget_stops_before_hard_attempt_maximum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for mm:bd3dedc3-6cf3-4801-95b4-be177b70ef6b."""
    run = MoonMindRunWorkflow()
    monkeypatch.setattr(run, "_workflow_patch_enabled", lambda _: True)
    ordered_nodes = _explicit_remediation_chain(max_attempts=6)
    gate = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        feedback="The verifier emitted the same sparse remaining-work summary.",
        recommended_next_action="reattempt_current_step",
    )

    decisions = []
    for attempt in range(0, 7):
        logical_step_id = "verify-initial" if attempt == 0 else f"verify-{attempt}"
        run._step_terminal_dispositions[logical_step_id] = "accepted"
        decisions.append(
            run._bounded_story_loop_continuation_decision(
                logical_step_id=logical_step_id,
                gate_result=gate,
                gate_result_ref=f"artifact://gate/{attempt}",
                ordered_nodes=ordered_nodes,
                current_index=attempt * 2,
            )
        )

    first_post_remediation = decisions[1]
    assert first_post_remediation["continueLoop"] is True
    assert first_post_remediation["reason"] == "verification_requested_remediation"
    assert first_post_remediation["nextLogicalStepId"] == "remediate-2"
    assert first_post_remediation["budget"][
        "maxConsecutiveNoProgressAttempts"
    ] == 2
    assert first_post_remediation["budget"]["consumed"][
        "consecutiveNoProgressAttempts"
    ] == 1

    assert decisions[1]["continueLoop"] is True
    assert decisions[2]["continueLoop"] is False
    assert decisions[2]["reason"] == "semantic_no_progress_exhausted"
    assert decisions[2]["remediationBudget"]["maxAttempts"] == 6
    assert decisions[2]["remediationBudget"]["currentAttempt"] == 2


def test_explicit_no_progress_policy_overrides_remediation_attempt_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MoonMindRunWorkflow()
    monkeypatch.setattr(run, "_workflow_patch_enabled", lambda _: True)
    run._publish_context["boundedStoryLoop"] = {
        "budgets": {"maxConsecutiveNoProgressAttempts": 1}
    }
    ordered_nodes = _explicit_remediation_chain(max_attempts=6)
    gate = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        feedback="Unchanged remaining work.",
    )

    run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-initial",
        gate_result=gate,
        gate_result_ref="artifact://gate/initial",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    decision = run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=gate,
        gate_result_ref="artifact://gate/1",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )

    assert decision["continueLoop"] is False
    assert decision["reason"] == "semantic_no_progress_exhausted"
    assert decision["budget"]["maxConsecutiveNoProgressAttempts"] == 1
    assert decision["remediationBudget"]["remainingAttempts"] == 6


def test_continuation_decision_preserves_consumption_and_applies_explicit_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MoonMindRunWorkflow()
    monkeypatch.setattr(run, "_workflow_patch_enabled", lambda _: True)
    run._publish_context["boundedStoryLoop"] = {
        "budgets": {
            "maxAttempts": 6,
            "maxConsecutiveNoProgressAttempts": 2,
            "maxRepeatedFailedCommands": 2,
            "maxUnsafeOrPolicyDeniedAttempts": 0,
            "maxEvidenceRetries": 2,
        },
        "durableLoopState": {
            "schemaVersion": "remediation-loop-state/v1",
            "policy": {
                "maxAttempts": 6,
                "maxConsecutiveNoProgressAttempts": 2,
                "maxRepeatedFailedCommands": 2,
                "maxUnsafeOrPolicyDeniedAttempts": 0,
                "maxEvidenceRetries": 2,
                "consumed": {"attempts": 4, "evidenceRetries": 2},
            },
            "consumed": {"attempts": 4, "evidenceRetries": 2},
            "grants": {},
            "priorExhaustionReason": "evidence_retry_budget_exhausted",
        },
        "budgetGrant": {"evidenceRetries": 1},
        "retryAccounting": {"evidenceRetries": 2},
    }
    gate = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        feedback="A bounded gap remains.",
    )

    decision = run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=gate,
        gate_result_ref="artifact://gate/1",
        ordered_nodes=_explicit_remediation_chain(max_attempts=6),
        current_index=2,
    )

    state = decision["durableLoopState"]
    assert state["consumed"]["attempts"] == 4
    assert state["consumed"]["evidenceRetries"] == 2
    assert state["policy"]["maxEvidenceRetries"] == 3
    assert state["grants"] == {"evidenceRetries": 1}
    assert state["priorExhaustionReason"] == "evidence_retry_budget_exhausted"
    assert "budgetGrant" not in run._publish_context["boundedStoryLoop"]


def test_continuation_seeds_no_progress_count_from_durable_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MoonMindRunWorkflow()
    monkeypatch.setattr(run, "_workflow_patch_enabled", lambda _: True)
    ordered_nodes = _explicit_remediation_chain(max_attempts=6)
    gate = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        issues=({"requirement": "same gap", "status": "unmet"},),
    )
    first = run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=gate,
        gate_result_ref="artifact://gate/1",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )
    durable_state = first["durableLoopState"]
    durable_state["consumed"]["consecutiveNoProgressAttempts"] = 1
    durable_state["policy"]["consumed"]["consecutiveNoProgressAttempts"] = 1
    run._publish_context["boundedStoryLoop"] = {
        "budgets": {"maxConsecutiveNoProgressAttempts": 2},
        "durableLoopState": durable_state,
    }

    decision = run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-2",
        gate_result=gate,
        gate_result_ref="artifact://gate/2",
        ordered_nodes=ordered_nodes,
        current_index=4,
    )

    assert decision["continueLoop"] is False
    assert decision["reason"] == "semantic_no_progress_exhausted"
    assert decision["budget"]["consumed"]["consecutiveNoProgressAttempts"] == 2


def test_invalid_infrastructure_retry_telemetry_is_ignored() -> None:
    run = MoonMindRunWorkflow()
    decision = run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-initial",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            validated_refs={"infrastructureRetries": "unknown"},
        ),
        gate_result_ref="artifact://gate/1",
        ordered_nodes=_explicit_remediation_chain(max_attempts=2),
        current_index=0,
    )

    assert decision["budget"]["consumed"]["infrastructureRetries"] == 0


def test_default_no_progress_policy_is_independent_of_remediation_budget_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = MoonMindRunWorkflow()
    monkeypatch.setattr(
        run,
        "_workflow_patch_enabled",
        lambda patch_id: patch_id
        in {
            RUN_BOUNDED_STORY_LOOP_PROGRESS_BUDGET_PATCH,
            RUN_BOUNDED_STORY_LOOP_FEEDBACK_PROGRESS_PATCH,
        },
    )
    ordered_nodes = _explicit_remediation_chain(max_attempts=6)
    gate = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        feedback="Unchanged remaining work.",
    )

    run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-initial",
        gate_result=gate,
        gate_result_ref="artifact://gate/initial",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    decision = run._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=gate,
        gate_result_ref="artifact://gate/1",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )

    assert RUN_BOUNDED_STORY_LOOP_REMEDIATION_BUDGET_PATCH.endswith("-v1")
    assert decision["continueLoop"] is True
    assert decision["reason"] == "verification_requested_remediation"
    assert decision["budget"]["maxConsecutiveNoProgressAttempts"] == 2


def test_parent_loop_continues_when_verification_progress_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(workflow, "_workflow_patch_enabled", lambda _: True)
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-1", "attempt": 1, "artifacts": {}},
        {"logicalStepId": "verify-2", "attempt": 1, "artifacts": {}},
    ]
    workflow._step_terminal_dispositions.update(
        {"verify-1": "accepted", "verify-2": "accepted"}
    )
    ordered_nodes = [
        {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-1",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-2",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
    ]

    first = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            issues=({"requirement": "first gap", "status": "unmet"},),
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="artifact://gate/attempt-1",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    second = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-2",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            issues=({"requirement": "different gap", "status": "unmet"},),
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="artifact://gate/attempt-2",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )

    assert first["gate"]["progressSignature"] != second["gate"]["progressSignature"]
    assert second["continueLoop"] is True
    assert second["reason"] == "verification_requested_remediation"


def test_parent_loop_does_not_treat_changed_verifier_feedback_as_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sparse structured gates still carry progress in verifier feedback."""
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(workflow, "_workflow_patch_enabled", lambda _: True)
    workflow._step_terminal_dispositions.update(
        {"verify-1": "accepted", "verify-2": "accepted"}
    )
    ordered_nodes = [
        {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-1",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-2",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
    ]

    first = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            feedback="Proxy events are buffered until terminal capture.",
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="artifact://gate/initial",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    second = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-2",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            feedback="Active journals exist; retry-stable cursors remain.",
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="artifact://gate/remediation-1",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )

    assert first["gate"]["progressVector"]["unresolvedGapDigest"] == second["gate"]["progressVector"]["unresolvedGapDigest"]
    assert second["gate"]["progressVector"]["classification"] == "no_progress"
    assert second["continueLoop"] is True
    assert second["nextAttemptKind"] == "remediation"


def test_feedback_progress_patch_preserves_prior_history_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(
        workflow,
        "_workflow_patch_enabled",
        lambda patch_id: patch_id
        == RUN_BOUNDED_STORY_LOOP_PROGRESS_BUDGET_PATCH,
    )

    first = workflow._bounded_story_loop_gate_from_step_gate(
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            feedback="Initial remaining work.",
        ),
        gate_result_ref="artifact://gate/one",
        logical_step_id="verify-1",
        progress_budget_enabled=True,
    )
    second = workflow._bounded_story_loop_gate_from_step_gate(
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            feedback="Changed remaining work.",
        ),
        gate_result_ref="artifact://gate/two",
        logical_step_id="verify-2",
        progress_budget_enabled=True,
    )

    assert first.progress_signature == second.progress_signature


def test_parent_loop_does_not_treat_changed_remaining_work_refs_as_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(workflow, "_workflow_patch_enabled", lambda _: True)
    workflow._step_terminal_dispositions.update(
        {"verify-1": "accepted", "verify-2": "accepted"}
    )
    ordered_nodes = [
        {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-1",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-2",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
    ]
    first = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            remaining_work_ref="artifact://remaining/one",
        ),
        gate_result_ref="artifact://gate/one",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    second = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-2",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            remaining_work_ref="artifact://remaining/two",
        ),
        gate_result_ref="artifact://gate/two",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )

    assert first["gate"]["progressVector"]["unresolvedGapDigest"] == second["gate"]["progressVector"]["unresolvedGapDigest"]
    assert second["gate"]["progressVector"]["classification"] == "no_progress"
    assert second["continueLoop"] is True


def test_parent_loop_honors_configured_no_progress_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(workflow, "_workflow_patch_enabled", lambda _: True)
    workflow._publish_context["boundedStoryLoop"] = {
        "budgets": {"maxConsecutiveNoProgressAttempts": 2}
    }
    workflow._step_terminal_dispositions.update(
        {
            "verify-1": "accepted",
            "verify-2": "accepted",
            "verify-3": "accepted",
        }
    )
    ordered_nodes = [
        {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-1",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-2",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-3", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-3",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
    ]
    gate = StepGateResult(
        verdict="ADDITIONAL_WORK_NEEDED",
        remaining_work_ref="artifact://remaining/same",
    )
    workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=gate,
        gate_result_ref="artifact://gate/one",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    second = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-2",
        gate_result=gate,
        gate_result_ref="artifact://gate/two",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )
    third = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-3",
        gate_result=gate,
        gate_result_ref="artifact://gate/three",
        ordered_nodes=ordered_nodes,
        current_index=4,
    )

    assert second["continueLoop"] is True
    assert third["continueLoop"] is False
    assert third["reason"] == "semantic_no_progress_exhausted"


def test_parent_loop_replay_before_progress_patch_keeps_legacy_continuation() -> None:
    workflow = MoonMindRunWorkflow()
    workflow._step_terminal_dispositions.update(
        {"verify-1": "accepted", "verify-2": "accepted"}
    )
    ordered_nodes = [
        {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-1",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "remediate-2",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
    ]
    gate = StepGateResult(verdict="ADDITIONAL_WORK_NEEDED")
    workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=gate,
        gate_result_ref="artifact://gate/attempt-1",
        ordered_nodes=ordered_nodes,
        current_index=0,
    )
    second = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-2",
        gate_result=gate,
        gate_result_ref="artifact://gate/attempt-2",
        ordered_nodes=ordered_nodes,
        current_index=2,
    )

    assert second["continueLoop"] is True


def test_parent_loop_uses_gate_report_as_durable_remaining_work_evidence() -> None:
    workflow = MoonMindRunWorkflow()
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-1", "attempt": 1, "artifacts": {}}
    ]
    workflow._step_terminal_dispositions["verify-1"] = "accepted"

    decision = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            recommended_next_action="reattempt_current_step",
            target_logical_step_id="remediate-1",
        ),
        gate_result_ref="artifact://gate/attempt-1",
        ordered_nodes=[
            {"id": "verify-1", "inputs": {"selectedSkill": "moonspec-verify"}},
            {
                "id": "remediate-1",
                "inputs": {
                    "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
                },
            },
            {"id": "verify-2", "inputs": {"selectedSkill": "moonspec-verify"}},
        ],
        current_index=0,
    )

    assert decision["continueLoop"] is True
    assert decision["nextAttemptKind"] == "remediation"
    assert decision["remainingWorkRef"] == "artifact://gate/attempt-1"
    assert decision["hasRemainingRemediationStep"] is True
    assert decision["gate"]["remainingWorkRef"] == "artifact://gate/attempt-1"


def test_parent_loop_accepts_canonical_artifact_id_as_gate_evidence() -> None:
    workflow = MoonMindRunWorkflow()

    gate = workflow._bounded_story_loop_gate_from_step_gate(
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="art_gate_result",
        logical_step_id="verify-1",
        progress_budget_enabled=False,
    )

    assert gate.gate_result_ref == "artifact://art_gate_result"
    assert gate.remaining_work_ref == "artifact://art_gate_result"


def test_parent_loop_continues_to_unannotated_issue_implement_remediation_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(
        workflow,
        "_moonspec_title_remediation_detection_enabled",
        lambda: True,
    )
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-implementation", "attempt": 1, "artifacts": {}}
    ]
    workflow._step_terminal_dispositions["verify-implementation"] = "accepted"

    decision = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-implementation",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="high",
            recommended_next_action="reattempt_current_step",
            target_logical_step_id="remediate-1",
        ),
        gate_result_ref="artifact://gate/implementation",
        ordered_nodes=[
            {
                "id": "verify-implementation",
                "inputs": {"selectedSkill": "moonspec-verify"},
            },
            {
                "id": "remediate-1",
                "skill": {"id": "auto"},
                "inputs": {"title": "Remediate verification gaps — attempt 1 of 6"},
            },
            {
                "id": "verify-remediation-1",
                "skill": {"id": "moonspec-verify"},
                "inputs": {"title": "Verify remediation attempt 1 of 6"},
            },
        ],
        current_index=0,
    )

    assert decision["continueLoop"] is True
    assert decision["nextAttemptKind"] == "remediation"
    assert decision["hasRemainingRemediationStep"] is True


def test_parent_loop_stops_on_structured_gate_when_remediation_budget_exhausted() -> None:
    workflow = MoonMindRunWorkflow()
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-final", "attempt": 1, "artifacts": {}}
    ]
    workflow._step_terminal_dispositions["verify-final"] = "accepted"

    decision = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-final",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            remaining_work_ref="artifact://remaining-work/final",
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="artifact://gate/final",
        ordered_nodes=[
            {"id": "verify-final", "inputs": {"selectedSkill": "moonspec-verify"}},
            {
                "id": "code-review",
                "inputs": {
                    "annotations": {"jiraOrchestrateRole": "code-review-handoff"}
                },
            },
        ],
        current_index=0,
    )

    assert decision["continueLoop"] is False
    assert decision["state"] == "failed_with_remaining_work"
    assert decision["reason"] == "no_remediation_successor"
    assert decision["remainingWorkRef"] == "artifact://remaining-work/final"
    assert decision["hasRemainingRemediationStep"] is False


def test_publication_feasibility_requires_typed_accepted_evidence() -> None:
    workflow = MoonMindRunWorkflow()

    assert workflow._publication_feasibility(
        {"outputs": {"push_commit_count": 2}}
    )["reason"] == "publication_state_ambiguous"
    assert workflow._publication_feasibility(
        {
            "outputs": {
                "acceptedRepositoryEvidence": {
                    "candidateDiffRef": "diff --git a/file b/file",
                }
            }
        }
    )["reason"] == "publication_state_ambiguous"
    assert workflow._publication_feasibility(
        {
            "outputs": {
                "acceptedRepositoryEvidence": {
                    "commitsAheadOfBase": 2,
                    "evidenceRef": "artifact://repository/evidence",
                }
            }
        }
    ) == {
        "feasible": True,
        "reason": "commits_ahead_of_base",
        "attempted": False,
        "evidenceRefs": ("artifact://repository/evidence",),
    }


def test_publication_feasibility_distinguishes_no_change_and_unsafe() -> None:
    workflow = MoonMindRunWorkflow()

    no_change = workflow._publication_feasibility(
        {
            "outputs": {
                "acceptedRepositoryEvidence": {
                    "repositoryChanged": False,
                    "evidenceRef": "artifact://repository/no-change",
                }
            }
        }
    )
    contaminated = workflow._publication_feasibility(
        {
            "outputs": {
                "acceptedRepositoryEvidence": {
                    "candidateContaminated": True,
                    "evidenceRef": "artifact://repository/scan",
                }
            }
        }
    )

    assert (no_change["feasible"], no_change["reason"]) == (
        False,
        "no_candidate_change",
    )
    assert (contaminated["feasible"], contaminated["reason"]) == (
        False,
        "candidate_contaminated",
    )


def test_terminal_gate_handoff_routes_changed_and_no_change_candidates() -> None:
    policy = "draft_pr_on_additional_work_needed"

    assert MoonMindRunWorkflow._terminal_gate_handoff_kind(
        publish_mode="pr",
        draft_publication_policy=policy,
        publication_feasible=True,
    ) == "draft_publication"
    assert MoonMindRunWorkflow._terminal_gate_handoff_kind(
        publish_mode="pr",
        draft_publication_policy=policy,
        publication_feasible=False,
    ) == "artifact_backed"
    assert MoonMindRunWorkflow._terminal_gate_handoff_kind(
        publish_mode="none",
        draft_publication_policy=policy,
        publication_feasible=True,
    ) == "artifact_backed"


def test_parent_loop_preserves_legacy_remediation_scan_before_plan_routing_patch() -> None:
    workflow = MoonMindRunWorkflow()
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-1", "attempt": 1, "artifacts": {}}
    ]
    workflow._step_terminal_dispositions["verify-1"] = "accepted"
    ordered_nodes = [
        {
            "id": "verify-1",
            "inputs": {"selectedSkill": "moonspec-verify"},
            "annotations": {
                "issueImplementRole": "moonspec-verification-gate",
                "moonSpecRemediationAttempt": 1,
                "moonSpecRemediationMaxAttempts": 2,
            },
        },
        {
            "id": "remediate-2",
            "inputs": {"selectedSkill": "moonspec-implement"},
            "annotations": {
                "issueImplementRole": "moonspec-remediation",
                "moonSpecRemediationAttempt": 2,
                "moonSpecRemediationMaxAttempts": 2,
            },
        },
    ]

    decision = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-1",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="artifact://gate/legacy",
        ordered_nodes=ordered_nodes,
        current_index=0,
        plan_routed_moonspec_remediation_enabled=False,
    )

    assert decision["continueLoop"] is True
    assert decision["hasRemainingRemediationStep"] is True
    assert decision["remediationRoutingReason"] == (
        "legacy_remaining_remediation_scan"
    )


def test_parent_loop_guards_legacy_one_based_final_index() -> None:
    workflow = MoonMindRunWorkflow()
    workflow._step_ledger_rows = [
        {"logicalStepId": "verify-final", "attempt": 1, "artifacts": {}}
    ]
    workflow._step_terminal_dispositions["verify-final"] = "accepted"
    ordered_nodes = [
        {"id": "verify-final", "inputs": {"selectedSkill": "moonspec-verify"}}
    ]

    decision = workflow._bounded_story_loop_continuation_decision(
        logical_step_id="verify-final",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED",
            confidence="medium",
            recommended_next_action="reattempt_current_step",
        ),
        gate_result_ref="artifact://gate/legacy-final",
        ordered_nodes=ordered_nodes,
        current_index=len(ordered_nodes),
        plan_routed_moonspec_remediation_enabled=False,
    )

    assert decision["continueLoop"] is False
    assert decision["hasRemainingRemediationStep"] is False
    assert decision["remediationBudget"]["currentAttempt"] is None


def test_moonspec_gate_context_records_invalidated_refs_as_typed_data() -> None:
    workflow = MoonMindRunWorkflow()

    workflow._record_moonspec_verify_gate(
        node_id="verify-1",
        outputs={
            "moonSpecVerify": {
                "verdict": "ADDITIONAL_WORK_NEEDED",
                "confidence": "medium",
                "validatedRefs": {"testReportRef": "artifact://tests/report"},
                "invalidatedRefs": ["artifact://step/output-v1"],
                "remainingWorkRef": "artifact://remaining-work/attempt-1",
                "recommendedNextAction": "reattempt_current_step",
                "targetLogicalStepId": "remediate-1",
                "workspacePolicyRecommendation": (
                    "apply_previous_execution_diff_to_clean_baseline"
                ),
            }
        },
    )

    context = workflow._publish_context["moonSpecGate"]
    assert context["invalidatedRefs"] == ["artifact://step/output-v1"]
    assert context["remainingWorkRef"] == "artifact://remaining-work/attempt-1"
    assert context["recommendedNextAction"] == "reattempt_current_step"
    assert context["targetLogicalStepId"] == "remediate-1"


def test_moonspec_gate_context_uses_gate_artifact_for_legacy_remaining_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = MoonMindRunWorkflow()
    monkeypatch.setattr(
        workflow,
        "_workflow_patch_enabled",
        lambda _patch_id: True,
    )

    workflow._record_moonspec_verify_gate(
        node_id="verify-legacy",
        outputs={
            "moonSpecVerify": {
                "verdict": "ADDITIONAL_WORK_NEEDED",
                "confidence": "medium",
                "gateResultRef": "art_verify_legacy",
            }
        },
    )

    context = workflow._publish_context["moonSpecGate"]
    assert context["remainingWorkRef"] == "artifact://art_verify_legacy"


# The MoonSpec terminal gate only ever fires on a read-only verification step.
# Such a step reports a verdict and pushes nothing, so publication feasibility
# has to be resolved for the run rather than for that one step.
_VERIFICATION_STEP_RESULT = {
    "status": "COMPLETED",
    "outputs": {
        "summary": "MoonSpec verification report",
        "moonSpecVerify": {"schemaVersion": 1, "verdict": "ADDITIONAL_WORK_NEEDED"},
    },
}
# Only the managed git-push boundary emits accepted repository evidence, so it
# is the run's sole authority for "a verified remote head exists". The raw
# ``branch``/``headSha``/``pushStatus`` keys below survive on any step's
# metadata, including a read-only verifier's, and prove nothing on their own.
_ACCEPTED_PUSH_STEP_OUTPUTS = {
    "summary": "Applied MoonSpec remediation",
    "push_status": "pushed",
    "push_branch": "fetch-github-issue-moonladderstudios-tac-4f8e2aa7",
    "push_base_ref": "origin/main",
    "push_head_sha": "5c1837fa677aff381af09601f8d86055f0eccbcd",
    "push_commit_count": 2,
    "acceptedRepositoryEvidence": {
        "schemaVersion": "accepted-repository-evidence/v1",
        "pushStatus": "pushed",
        "branch": "fetch-github-issue-moonladderstudios-tac-4f8e2aa7",
        "baseBranch": "origin/main",
        "headSha": "5c1837fa677aff381af09601f8d86055f0eccbcd",
        "commitsAheadOfBase": 2,
        "repositoryChanged": True,
        "remoteVerified": True,
    },
}
_ACCEPTED_EVIDENCE = _ACCEPTED_PUSH_STEP_OUTPUTS["acceptedRepositoryEvidence"]
_UNVERIFIED_PUBLISH_CONTEXT = {
    "pushStatus": "pushed",
    "branch": "fetch-github-issue-moonladderstudios-tac-4f8e2aa7",
    "baseRef": "origin/main",
    "headSha": "5c1837fa677aff381af09601f8d86055f0eccbcd",
    "commitCount": 2,
}


def _gate_workflow(
    monkeypatch: pytest.MonkeyPatch,
    *,
    published_head_feasibility: bool,
    publish_context: dict[str, Any] | None = None,
    accepted_step_outputs: dict[str, Any] | None = _ACCEPTED_PUSH_STEP_OUTPUTS,
) -> MoonMindRunWorkflow:
    workflow = MoonMindRunWorkflow()
    enabled = (
        {RUN_TERMINAL_GATE_PUBLISHED_HEAD_FEASIBILITY_PATCH}
        if published_head_feasibility
        else set()
    )
    monkeypatch.setattr(
        run_module.workflow, "patched", lambda patch_id: patch_id in enabled
    )
    if accepted_step_outputs is not None:
        workflow._record_execution_context(
            node_id="issue-implementation-remediation:3",
            execution_result={"status": "COMPLETED", "outputs": accepted_step_outputs},
        )
    if publish_context is not None:
        workflow._publish_context.update(publish_context)
    return workflow


def test_terminal_gate_draft_publishes_run_owned_published_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _gate_workflow(monkeypatch, published_head_feasibility=True)

    # The step's own evidence is still correctly inconclusive.
    step_scoped = prepare_publication_feasibility(_VERIFICATION_STEP_RESULT["outputs"])
    assert step_scoped.feasible is False
    assert step_scoped.reason == "publication_state_ambiguous"

    feasibility = workflow._publication_feasibility(_VERIFICATION_STEP_RESULT)
    assert feasibility["feasible"] is True
    assert feasibility["reason"] == "verified_remote_head"

    workflow._moonspec_gate_verdict = "ADDITIONAL_WORK_NEEDED"
    policy = workflow._moonspec_draft_publication_policy(
        environment_blocked_enabled=False,
        additional_work_enabled=True,
    )
    assert policy == "draft_pr_on_additional_work_needed"
    assert (
        workflow._terminal_gate_handoff_kind(
            publish_mode="pr",
            draft_publication_policy=policy,
            publication_feasible=feasibility["feasible"],
        )
        == "draft_publication"
    )


def test_terminal_gate_keeps_artifact_handoff_for_unpatched_histories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = _gate_workflow(monkeypatch, published_head_feasibility=False)

    feasibility = workflow._publication_feasibility(_VERIFICATION_STEP_RESULT)
    assert feasibility["feasible"] is False
    assert feasibility["reason"] == "publication_state_ambiguous"
    assert (
        workflow._terminal_gate_handoff_kind(
            publish_mode="pr",
            draft_publication_policy="draft_pr_on_additional_work_needed",
            publication_feasible=feasibility["feasible"],
        )
        == "artifact_backed"
    )


@pytest.mark.parametrize(
    "accepted_evidence",
    [
        None,
        {**_ACCEPTED_EVIDENCE, "pushStatus": "failed"},
        {**_ACCEPTED_EVIDENCE, "headSha": ""},
        {**_ACCEPTED_EVIDENCE, "branch": ""},
    ],
    ids=["no-published-head", "push-failed", "missing-head-sha", "missing-branch"],
)
def test_terminal_gate_requires_a_verified_published_head(
    monkeypatch: pytest.MonkeyPatch,
    accepted_evidence: dict[str, Any] | None,
) -> None:
    outputs = None
    if accepted_evidence is not None:
        outputs = {
            **_ACCEPTED_PUSH_STEP_OUTPUTS,
            "acceptedRepositoryEvidence": accepted_evidence,
        }
    workflow = _gate_workflow(
        monkeypatch,
        published_head_feasibility=True,
        accepted_step_outputs=outputs,
    )

    feasibility = workflow._publication_feasibility(_VERIFICATION_STEP_RESULT)
    assert feasibility["feasible"] is False
    assert feasibility["reason"] == "publication_state_ambiguous"


def test_terminal_gate_ignores_unverified_publish_context_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Raw push metadata from a non-publishing step is not accepted evidence.

    ``fetch_result`` strips forged ``acceptedRepositoryEvidence`` objects but
    leaves raw ``push_status``/``branch``/``headSha`` keys intact, and
    ``_record_execution_context`` promotes those into ``_publish_context``.
    Upgrading the gate from them would attempt a draft PR for a head the
    managed push boundary never verified.
    """

    workflow = _gate_workflow(
        monkeypatch,
        published_head_feasibility=True,
        publish_context=_UNVERIFIED_PUBLISH_CONTEXT,
        accepted_step_outputs=None,
    )

    assert workflow._workflow_verified_published_head() is not None
    assert workflow._accepted_published_head() is None

    feasibility = workflow._publication_feasibility(_VERIFICATION_STEP_RESULT)
    assert feasibility["feasible"] is False
    assert feasibility["reason"] == "publication_state_ambiguous"


def test_accepted_published_head_is_recorded_as_one_tuple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later read-only step must not overwrite half of the verified head."""

    workflow = _gate_workflow(monkeypatch, published_head_feasibility=True)
    assert workflow._accepted_published_head() == (
        "fetch-github-issue-moonladderstudios-tac-4f8e2aa7",
        "5c1837fa677aff381af09601f8d86055f0eccbcd",
    )

    workflow._record_execution_context(
        node_id="issue-implementation-verification:3",
        execution_result={
            "status": "COMPLETED",
            "outputs": {"branch": "unverified/other", "head_sha": "0" * 40},
        },
    )

    assert workflow._accepted_published_head() == (
        "fetch-github-issue-moonladderstudios-tac-4f8e2aa7",
        "5c1837fa677aff381af09601f8d86055f0eccbcd",
    )


@pytest.mark.parametrize(
    ("evidence", "expected_reason"),
    [
        ({"pushStatus": "pushed", "publicationAuthorized": False}, "publication_unauthorized"),
        ({"pushStatus": "pushed", "candidateContaminated": True}, "candidate_contaminated"),
        ({"pushStatus": "local", "commitsAheadOfBase": 0}, "no_candidate_change"),
    ],
    ids=["unauthorized", "contaminated", "no-candidate-change"],
)
def test_terminal_gate_preserves_definitive_publication_refusals(
    monkeypatch: pytest.MonkeyPatch,
    evidence: dict[str, Any],
    expected_reason: str,
) -> None:
    """A run-owned head answers "unknown", never "refused"."""

    workflow = _gate_workflow(monkeypatch, published_head_feasibility=True)

    feasibility = workflow._publication_feasibility(
        {"outputs": {"acceptedRepositoryEvidence": evidence}}
    )
    assert feasibility["feasible"] is False
    assert feasibility["reason"] == expected_reason


def _native_verify_nodes() -> list[dict[str, Any]]:
    return [
        {"id": "verify", "inputs": {"selectedSkill": "moonspec-verify"}},
        {
            "id": "repair",
            "inputs": {
                "annotations": {"jiraOrchestrateRole": "moonspec-remediation"}
            },
        },
        {"id": "verify-next", "inputs": {"selectedSkill": "moonspec-verify"}},
    ]


def test_native_missing_action_stops_blocked_not_human(monkeypatch) -> None:
    """MoonLadderStudios/MoonMind#4472 R4: a native NO_DETERMINATION result
    without an explicit continuation and without current-runtime recovery
    stops ``blocked`` under the report-recovery behavior, never implying a
    human decision. Explicit human stops stay intact."""
    parent = MoonMindRunWorkflow()
    monkeypatch.setattr(
        parent,
        "_workflow_patch_enabled",
        lambda patch: True,
    )
    gate = StepGateResult(
        verdict="NO_DETERMINATION",
        recommended_next_action=None,
        recoverable_in_current_runtime=False,
    )
    decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=gate,
        gate_result_ref="artifact://gate/latest",
        current_index=0,
        ordered_nodes=_native_verify_nodes(),
    )
    assert decision["continueLoop"] is False
    assert decision["state"] == "blocked"
    assert decision["reason"] == "verification_requested_blocked"

    explicit = StepGateResult(
        verdict="NO_DETERMINATION",
        recommended_next_action="needs_human",
        recoverable_in_current_runtime=False,
    )
    explicit_decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=explicit,
        gate_result_ref="artifact://gate/latest",
        current_index=0,
        ordered_nodes=_native_verify_nodes(),
    )
    assert explicit_decision["continueLoop"] is False
    assert explicit_decision["state"] == "needs_human"
    assert explicit_decision["reason"] == "verification_requested_needs_human"


def test_native_missing_action_legacy_replay_stays_human(monkeypatch) -> None:
    """Retained histories without the report-recovery marker keep their
    recorded implicit routing instead of gaining new commands on replay."""
    parent = MoonMindRunWorkflow()
    monkeypatch.setattr(
        parent,
        "_workflow_patch_enabled",
        lambda patch: (
            False
            if patch
            in (
                run_module.RUN_MOONSPEC_VERIFY_REPORT_RECOVERY_PATCH,
                run_module.RUN_MOONSPEC_GATE_BLOCKED_CONTINUATION_PATCH,
            )
            else True
        ),
    )
    gate = StepGateResult(
        verdict="NO_DETERMINATION",
        recommended_next_action=None,
        recoverable_in_current_runtime=False,
    )
    decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=gate,
        gate_result_ref="artifact://gate/latest",
        current_index=0,
        ordered_nodes=_native_verify_nodes(),
    )
    assert decision["continueLoop"] is False
    assert decision["state"] == "needs_human"


def test_native_low_confidence_missing_action_stops_blocked_not_human(
    monkeypatch,
) -> None:
    """MoonLadderStudios/MoonMind#4472 R4: low confidence without an explicit
    continuation and without current-runtime recovery stops ``blocked``."""
    parent = MoonMindRunWorkflow()
    monkeypatch.setattr(
        parent,
        "_workflow_patch_enabled",
        lambda patch: True,
    )
    gate = StepGateResult(
        verdict="NO_DETERMINATION",
        confidence="low",
        recommended_next_action=None,
        recoverable_in_current_runtime=False,
    )
    decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=gate,
        gate_result_ref="artifact://gate/latest",
        current_index=0,
        ordered_nodes=_native_verify_nodes(),
    )
    assert decision["continueLoop"] is False
    assert decision["state"] == "blocked"
    assert decision["reason"] == "verification_requested_blocked"


def test_native_missing_tools_missing_action_stops_blocked_not_human(
    monkeypatch,
) -> None:
    """MoonLadderStudios/MoonMind#4472 R4: a report describing missing local
    tools without an explicit continuation and without current-runtime
    recovery stops ``blocked``, never implying a human decision."""
    parent = MoonMindRunWorkflow()
    monkeypatch.setattr(
        parent,
        "_workflow_patch_enabled",
        lambda patch: True,
    )
    gate = StepGateResult(
        verdict="NO_DETERMINATION",
        feedback="missing local tool: container python-tests unavailable",
        recommended_next_action=None,
        recoverable_in_current_runtime=False,
    )
    decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=gate,
        gate_result_ref="artifact://gate/latest",
        current_index=0,
        ordered_nodes=_native_verify_nodes(),
    )
    assert decision["continueLoop"] is False
    assert decision["state"] == "blocked"
    assert decision["reason"] == "verification_requested_blocked"

    explicit_blocked = StepGateResult(
        verdict="NO_DETERMINATION",
        recommended_next_action="blocked",
        recoverable_in_current_runtime=False,
    )
    explicit_decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=explicit_blocked,
        gate_result_ref="artifact://gate/latest",
        current_index=0,
        ordered_nodes=_native_verify_nodes(),
    )
    assert explicit_decision["continueLoop"] is False
    assert explicit_decision["state"] == "blocked"


@pytest.mark.parametrize(
    "selected_skill", ["external-publish", "auto", "moonspec-verify", ""]
)
def test_title_only_side_effect_step_cannot_keep_failed_verification_loop_open(
    monkeypatch, selected_skill
):
    parent = MoonMindRunWorkflow()
    monkeypatch.setattr(parent, "_workflow_patch_enabled", lambda _: True)
    node = {
        "id": "side-effect",
        "skill": {"id": selected_skill},
        "inputs": {
            "title": "Remediate verification gaps — attempt 1 of 6",
            "selectedSkill": selected_skill,
        },
    }
    decision = parent._bounded_story_loop_continuation_decision(
        logical_step_id="verify",
        gate_result=StepGateResult(
            verdict="ADDITIONAL_WORK_NEEDED", feedback="Required check failed."
        ),
        gate_result_ref="artifact://gate/current",
        ordered_nodes=[
            {"id": "verify", "inputs": {"selectedSkill": "moonspec-verify"}},
            node,
        ],
        current_index=0,
    )
    assert not parent._is_moonspec_remediation_step(node)
    assert decision["hasRemainingRemediationStep"] is False
    assert decision["continueLoop"] is False


@pytest.mark.parametrize("boundary_enabled", [False, True])
def test_title_fallback_preserves_actual_remediation_and_recorded_history(
    monkeypatch, boundary_enabled
):
    parent = MoonMindRunWorkflow()
    monkeypatch.setattr(
        parent, "_workflow_patch_enabled", lambda _: boundary_enabled
    )
    node = {
        "inputs": {
            "title": "Remediate verification gaps — attempt 1 of 6",
            "selectedSkill": "moonspec-implement",
        }
    }
    assert parent._is_moonspec_remediation_step(node)
    assert parent._moonspec_remediation_attempt_metadata(node) == (1, 6)
    node["inputs"]["selectedSkill"] = "external-publish"
    assert parent._is_moonspec_remediation_step(node) is (not boundary_enabled)
