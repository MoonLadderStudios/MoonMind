from __future__ import annotations

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import (
    Base,
    TemporalExecutionCanonicalRecord,
    TemporalWorkflowType,
    WorkflowCheckpointBranch,
    WorkflowCheckpointBranchArtifact,
    WorkflowCheckpointBranchGitBinding,
    WorkflowCheckpointBranchTurn,
)
from api_service.services.checkpoint_branch_service import (
    CheckpointBranchService,
    CHECKPOINT_BRANCH_GRAPH_TRACEABILITY_ISSUES,
    SOURCE_TRACEABILITY_ISSUES,
    build_branch_turn_launch_idempotency_key,
)
from moonmind.schemas.checkpoint_branch_models import (
    CheckpointBranchContinueRequest,
    CheckpointBranchCreateModel,
    CheckpointBranchCreateRequest,
    CheckpointBranchTurnCreateModel,
    StepExecutionBranchMetadataModel,
)
from moonmind.schemas.temporal_models import StepExecutionManifestModel
from moonmind.workflows.temporal.remediation_workspace_head import (
    REMEDIATION_HEAD_MISMATCH,
    REMEDIATION_HEAD_STALE_VERSION,
    REMEDIATION_VERIFIER_CONTAMINATION,
    RemediationAttemptInput,
    RemediationAttemptOutput,
    RemediationHeadError,
    VerificationEvidence,
    WorkspaceMaterializationEvidence,
)


@pytest_asyncio.fixture()
async def checkpoint_branch_session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/branches.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        session.add(
            TemporalExecutionCanonicalRecord(
                workflow_id="wf-1",
                run_id="run-1",
                workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                entry="api",
            )
        )
        await session.commit()
        yield session

    await engine.dispose()


def _branch_payload(**overrides):
    payload = {
        "branchId": "cbr-1",
        "source": {
            "workflowId": "wf-1",
            "runId": "run-1",
            "logicalStepId": "implement",
            "sourceExecutionOrdinal": 2,
            "checkpointBoundary": "after_execution",
            "checkpointRef": "artifact://checkpoint/after",
            "checkpointDigest": "sha256:checkpoint",
        },
        "label": "Try focused fix",
        "workspacePolicy": "apply_previous_execution_diff_to_clean_baseline",
        "runtimeContextPolicy": "fresh_agent_run",
        "gitRepository": "repo://moonmind",
        "gitBaseBranch": "main",
        "gitBaseCommit": "abc123",
        "gitWorkBranch": "mm/wf-1/implement/cbr-1-focused-fix",
        "createdBy": "MM-1088",
    }
    payload.update(overrides)
    return payload


def _captured_output(*, attempt: int, parent: str, parent_digest: str):
    return RemediationAttemptOutput(
        attemptEvidenceRef=f"artifact://remediation/attempt-{attempt}",
        parentCheckpointRef=parent,
        parentWorkspaceDigest=parent_digest,
        outputCheckpointRef=f"artifact://checkpoint/c{attempt}",
        outputWorkspaceDigest=f"sha256:c{attempt}",
        checkpointManifestRef=f"artifact://manifest/c{attempt}",
        candidateDiffRef=f"artifact://diff/r{attempt}",
        changedFilesRef=f"artifact://changed/r{attempt}",
        targetedChecksRef=f"artifact://checks/r{attempt}",
        outcome="candidate_captured",
    )


@pytest.mark.asyncio
async def test_remediation_head_initialization_and_atomic_cumulative_advancement(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    await service.create_branch(_branch_payload())
    root = await service.initialize_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", loop_id="loop-1"
    )
    attempt_1 = RemediationAttemptInput(
        loopId="loop-1", attemptOrdinal=1,
        baseCheckpointRef=root.head_checkpoint_ref,
        expectedBaseDigest=root.head_workspace_digest,
        expectedHeadVersion=root.head_version,
    )
    head_1 = await service.advance_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", attempt=attempt_1,
        output=_captured_output(
            attempt=1, parent=root.head_checkpoint_ref,
            parent_digest=root.head_workspace_digest,
        ),
        step_execution_id="wf-1:run-1:remediate:execution:1",
        transition_id="attempt-1",
    )
    attempt_2 = RemediationAttemptInput(
        loopId="loop-1", attemptOrdinal=2,
        baseCheckpointRef=head_1.head_checkpoint_ref,
        expectedBaseDigest=head_1.head_workspace_digest,
        expectedHeadVersion=head_1.head_version,
    )
    head_2 = await service.advance_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", attempt=attempt_2,
        output=_captured_output(
            attempt=2, parent=head_1.head_checkpoint_ref,
            parent_digest=head_1.head_workspace_digest,
        ),
        step_execution_id="wf-1:run-1:remediate:execution:2",
        transition_id="attempt-2",
    )

    assert head_2.head_checkpoint_ref == "artifact://checkpoint/c2"
    assert head_2.head_workspace_digest == "sha256:c2"
    assert head_2.head_version == 3
    assert head_2.head_attempt_ordinal == 2


@pytest.mark.asyncio
async def test_remediation_head_reconciles_duplicate_and_rejects_stale_writer(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    await service.create_branch(_branch_payload())
    root = await service.initialize_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", loop_id="loop-1"
    )
    attempt = RemediationAttemptInput(
        loopId="loop-1", attemptOrdinal=1,
        baseCheckpointRef=root.head_checkpoint_ref,
        expectedBaseDigest=root.head_workspace_digest,
        expectedHeadVersion=1,
    )
    output = _captured_output(
        attempt=1, parent=root.head_checkpoint_ref,
        parent_digest=root.head_workspace_digest,
    )
    advanced = await service.advance_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", attempt=attempt, output=output,
        step_execution_id="wf-1:run-1:remediate:execution:1",
        transition_id="stable-attempt-1",
    )
    replayed = await service.advance_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", attempt=attempt, output=output,
        step_execution_id="wf-1:run-1:remediate:execution:1",
        transition_id="stable-attempt-1",
    )
    assert replayed == advanced

    with pytest.raises(RemediationHeadError) as exc_info:
        await service.advance_remediation_head(
            workflow_id="wf-1", branch_id="cbr-1", attempt=attempt,
            output=_captured_output(
                attempt=1, parent=root.head_checkpoint_ref,
                parent_digest=root.head_workspace_digest,
            ),
            step_execution_id="wf-1:run-1:remediate:execution:stale",
            transition_id="stale-attempt",
        )
    assert exc_info.value.code == REMEDIATION_HEAD_STALE_VERSION


@pytest.mark.asyncio
async def test_no_change_attempt_advances_persisted_ordinal(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    await service.create_branch(_branch_payload())
    root = await service.initialize_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", loop_id="loop-1"
    )
    attempt = RemediationAttemptInput(
        loopId="loop-1",
        attemptOrdinal=1,
        baseCheckpointRef=root.head_checkpoint_ref,
        expectedBaseDigest=root.head_workspace_digest,
        expectedHeadVersion=root.head_version,
    )
    output = RemediationAttemptOutput(
        attemptEvidenceRef="artifact://remediation/no-change-1",
        parentCheckpointRef=root.head_checkpoint_ref,
        parentWorkspaceDigest=root.head_workspace_digest,
        outcome="no_candidate_change",
    )
    updated = await service.advance_remediation_head(
        workflow_id="wf-1",
        branch_id="cbr-1",
        attempt=attempt,
        output=output,
        step_execution_id="wf-1:run-1:remediate:execution:1",
        transition_id="no-change-1",
    )

    assert updated.head_version == root.head_version
    assert updated.head_checkpoint_ref == root.head_checkpoint_ref
    assert updated.head_attempt_ordinal == 1


@pytest.mark.asyncio
async def test_remediation_head_initialization_fails_without_root_digest(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    payload = _branch_payload()
    payload["source"].pop("checkpointDigest")
    await service.create_branch(payload)

    with pytest.raises(RemediationHeadError) as exc_info:
        await service.initialize_remediation_head(
            workflow_id="wf-1", branch_id="cbr-1", loop_id="loop-1"
        )
    assert exc_info.value.code == REMEDIATION_HEAD_MISMATCH


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["live", "restored"])
async def test_persisted_head_authorizes_only_exact_materialization(
    checkpoint_branch_session: AsyncSession,
    mode: str,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    await service.create_branch(_branch_payload())
    head = await service.initialize_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", loop_id="loop-1"
    )
    attempt = RemediationAttemptInput(
        loopId=head.loop_id,
        attemptOrdinal=1,
        baseCheckpointRef=head.head_checkpoint_ref,
        expectedBaseDigest=head.head_workspace_digest,
        expectedHeadVersion=head.head_version,
    )
    evidence = WorkspaceMaterializationEvidence(
        loopId=head.loop_id,
        checkpointRef=head.head_checkpoint_ref,
        workspaceDigest=head.head_workspace_digest,
        headVersion=head.head_version,
        ownerStepExecutionId="wf-1:run-1:remediate:execution:1",
        mode=mode,
    )

    authorized = await service.authorize_remediation_materialization(
        workflow_id="wf-1",
        branch_id="cbr-1",
        attempt=attempt,
        evidence=evidence,
        expected_owner_step_execution_id=evidence.owner_step_execution_id,
    )
    assert authorized == head

    with pytest.raises(RemediationHeadError) as exc_info:
        await service.authorize_remediation_materialization(
            workflow_id="wf-1",
            branch_id="cbr-1",
            attempt=attempt,
            evidence=evidence.model_copy(update={"workspace_digest": "sha256:wrong"}),
            expected_owner_step_execution_id=evidence.owner_step_execution_id,
        )
    assert exc_info.value.code in {
        REMEDIATION_HEAD_MISMATCH,
        "REMEDIATION_HEAD_RESTORE_INVALID",
    }


@pytest.mark.asyncio
async def test_remediation_verification_contamination_and_terminal_state_are_durable(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    await service.create_branch(_branch_payload())
    head = await service.initialize_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", loop_id="loop-1"
    )
    contaminated = await service.record_remediation_verification(
        workflow_id="wf-1",
        branch_id="cbr-1",
        evidence=VerificationEvidence(
            inputHeadRef=head.head_checkpoint_ref,
            inputHeadDigest=head.head_workspace_digest,
            inputHeadVersion=head.head_version,
            preVerificationWorkspaceDigest=head.head_workspace_digest,
            postVerificationWorkspaceDigest="sha256:mutated",
            verifierArtifactRef="artifact://verification/v1",
            verdict="FULLY_IMPLEMENTED",
        ),
    )
    assert contaminated.status.value == "contaminated"
    assert contaminated.latest_verification_verdict == REMEDIATION_VERIFIER_CONTAMINATION
    replayed = await service.record_remediation_verification(
        workflow_id="wf-1",
        branch_id="cbr-1",
        evidence=VerificationEvidence(
            inputHeadRef=head.head_checkpoint_ref,
            inputHeadDigest=head.head_workspace_digest,
            inputHeadVersion=head.head_version,
            preVerificationWorkspaceDigest=head.head_workspace_digest,
            postVerificationWorkspaceDigest="sha256:mutated",
            verifierArtifactRef="artifact://verification/v1",
            verdict="FULLY_IMPLEMENTED",
        ),
    )
    assert replayed == contaminated

    terminal = await service.mark_remediation_terminal(
        workflow_id="wf-1",
        branch_id="cbr-1",
        remaining_work_ref="artifact://remaining/work-1",
        expected_head_ref=contaminated.head_checkpoint_ref,
        expected_head_digest=contaminated.head_workspace_digest,
        expected_head_version=contaminated.head_version,
    )
    assert terminal.status.value == "terminal_remaining_work"
    assert terminal.head_checkpoint_ref == head.head_checkpoint_ref

    await checkpoint_branch_session.refresh(
        await checkpoint_branch_session.get(WorkflowCheckpointBranch, "cbr-1")
    )
    artifacts = (
        await checkpoint_branch_session.execute(
            select(WorkflowCheckpointBranchArtifact).where(
                WorkflowCheckpointBranchArtifact.branch_id == "cbr-1"
            )
        )
    ).scalars().all()
    assert {artifact.artifact_ref for artifact in artifacts} == {
        "artifact://verification/v1",
        "artifact://remaining/work-1",
    }


@pytest.mark.asyncio
async def test_remediation_rollback_is_atomic_and_rejects_stale_version(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    await service.create_branch(_branch_payload())
    head = await service.initialize_remediation_head(
        workflow_id="wf-1", branch_id="cbr-1", loop_id="loop-1"
    )
    rolled_back = await service.rollback_remediation_head(
        workflow_id="wf-1",
        branch_id="cbr-1",
        expected_head_version=head.head_version,
        checkpoint_ref="artifact://checkpoint/rollback",
        workspace_digest="sha256:rollback",
        evidence_ref="artifact://rollback/evidence-1",
        transition_id="rollback-1",
    )
    assert rolled_back.head_checkpoint_ref == "artifact://checkpoint/rollback"
    assert rolled_back.head_version == head.head_version + 1
    replayed = await service.rollback_remediation_head(
        workflow_id="wf-1",
        branch_id="cbr-1",
        expected_head_version=head.head_version,
        checkpoint_ref="artifact://checkpoint/rollback",
        workspace_digest="sha256:rollback",
        evidence_ref="artifact://rollback/evidence-1",
        transition_id="rollback-1",
    )
    assert replayed == rolled_back

    with pytest.raises(RemediationHeadError) as exc_info:
        await service.rollback_remediation_head(
            workflow_id="wf-1",
            branch_id="cbr-1",
            expected_head_version=head.head_version,
            checkpoint_ref="artifact://checkpoint/stale",
            workspace_digest="sha256:stale",
            evidence_ref="artifact://rollback/stale",
            transition_id="rollback-stale",
        )
    assert exc_info.value.code == REMEDIATION_HEAD_STALE_VERSION


def test_checkpoint_branch_requires_checkpoint_or_typed_source_state() -> None:
    payload = _branch_payload()
    payload["source"].pop("checkpointRef")

    with pytest.raises(ValidationError, match="checkpointRef or typed sourceStateRef"):
        CheckpointBranchCreateModel.model_validate(payload)

    payload["source"]["sourceStateKind"] = "provider_session"
    payload["source"]["sourceStateRef"] = "provider://session/1"

    model = CheckpointBranchCreateModel.model_validate(payload)

    assert model.source.source_state_kind == "provider_session"


def test_checkpoint_branch_requests_reject_retired_vector_retrieval() -> None:
    create = {
        "source": {
            "runId": "run-1",
            "checkpointBoundary": "before_execution",
            "checkpointRef": "artifact://checkpoints/branch.json",
        },
        "label": "branch",
        "instructions": {"text": "do work"},
        "workspacePolicy": "continue_from_previous_execution",
        "idempotencyKey": "idem-branch-1",
    }
    with pytest.raises(ValidationError, match="4105"):
        CheckpointBranchCreateRequest.model_validate(
            {**create, "followUpRetrieval": {"enabled": True, "collections": ["repo"]}}
        )
    # The disabled form still parses so stored payloads keep loading.
    disabled = CheckpointBranchCreateRequest.model_validate(
        {**create, "followUpRetrieval": {"enabled": False}}
    )
    assert disabled.follow_up_retrieval == {"enabled": False}

    with pytest.raises(ValidationError, match="4105"):
        CheckpointBranchContinueRequest.model_validate(
            {
                "label": "continue",
                "instructions": {"text": "continue work"},
                "idempotencyKey": "idem-continue-1",
                "followUpRetrieval": {"enabled": True},
            }
        )


def test_checkpoint_branch_child_fork_requires_parent_branch_and_turn() -> None:
    with pytest.raises(ValidationError, match="parent branch and turn"):
        CheckpointBranchCreateModel.model_validate(
            _branch_payload(branchKind="child_fork", parentBranchId="cbr-parent")
        )


def test_branch_manifest_metadata_is_optional_step_execution_lineage() -> None:
    manifest = StepExecutionManifestModel.model_validate(
        {
            "workflowId": "wf-1",
            "runId": "run-branch",
            "logicalStepId": "implement",
            "executionOrdinal": 3,
            "stepExecutionId": "wf-1:run-branch:implement:execution:3",
            "reason": "checkpoint_branch",
            "status": "running",
            "branch": {
                "branchId": "cbr-1",
                "branchTurnId": "cbt-1",
                "rootCheckpointRef": "artifact://checkpoint/after",
                "parentBranchId": "cbr-parent",
                "parentTurnId": "cbt-parent",
                "gitWorkBranch": "mm/wf-1/implement/cbr-1-focused-fix",
            },
        }
    )

    assert manifest.branch is not None
    expected_branch = StepExecutionBranchMetadataModel(
        branchId="cbr-1",
        branchTurnId="cbt-1",
        rootCheckpointRef="artifact://checkpoint/after",
        parentBranchId="cbr-parent",
        parentTurnId="cbt-parent",
        gitWorkBranch="mm/wf-1/implement/cbr-1-focused-fix",
    )
    assert manifest.branch.model_dump(by_alias=True) == expected_branch.model_dump(
        by_alias=True
    )
    assert manifest.model_dump(by_alias=True)["branch"]["branchId"] == "cbr-1"


@pytest.mark.asyncio
async def test_checkpoint_branch_service_persists_branch_turn_artifact_and_git_binding(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)

    branch = await service.create_branch(_branch_payload())
    turn = await service.create_turn(
        {
            "branchTurnId": "cbt-1",
            "branchId": branch.branch_id,
            "sourceCheckpointRef": branch.source_checkpoint_ref,
            "sourceCheckpointDigest": branch.source_checkpoint_digest,
            "workspacePolicy": "apply_previous_execution_diff_to_clean_baseline",
            "runtimeContextPolicy": "fresh_agent_run",
            "instructionRef": "artifact://instructions/1",
            "instructionDigest": "sha256:instructions",
            "idempotencyKey": "MM-1088:cbr-1:turn-1",
            "status": "created",
        }
    )
    await service.record_git_binding(
        {
            "branch_id": branch.branch_id,
            "repository": "repo://moonmind",
            "base_branch": "main",
            "base_commit": "abc123",
            "work_branch": "mm/wf-1/implement/cbr-1-focused-fix",
            "head_commit": "def456",
            "publish_status": "unpublished",
        }
    )
    await service.record_artifact(
        branch_id=branch.branch_id,
        branch_turn_id=turn.branch_turn_id,
        artifact_ref="artifact://turn/manifest",
        artifact_kind="step_execution_manifest",
    )
    await checkpoint_branch_session.commit()

    assert SOURCE_TRACEABILITY_ISSUES == ("MM-1087", "MM-1088")
    assert turn.created_step_execution_id is None
    assert turn.context_bundle_ref is None
    assert branch.workflow_id == "wf-1"
    assert branch.source_run_id == "run-1"
    assert branch.logical_step_id == "implement"
    assert branch.source_execution_ordinal == 2
    assert branch.source_checkpoint_boundary == "after_execution"
    assert branch.source_checkpoint_ref == "artifact://checkpoint/after"
    assert branch.source_checkpoint_digest == "sha256:checkpoint"
    assert branch.state == "created"
    assert turn.status == "created"
    assert turn.workspace_policy == "apply_previous_execution_diff_to_clean_baseline"
    assert turn.runtime_context_policy == "fresh_agent_run"

    git_binding = (
        await checkpoint_branch_session.execute(
            select(WorkflowCheckpointBranchGitBinding).where(
                WorkflowCheckpointBranchGitBinding.branch_id == branch.branch_id
            )
        )
    ).scalar_one()
    artifact = (
        await checkpoint_branch_session.execute(
            select(WorkflowCheckpointBranchArtifact).where(
                WorkflowCheckpointBranchArtifact.branch_id == branch.branch_id
            )
        )
    ).scalar_one()

    assert git_binding.work_branch == "mm/wf-1/implement/cbr-1-focused-fix"
    assert artifact.branch_turn_id == "cbt-1"
    assert artifact.artifact_ref == "artifact://turn/manifest"


@pytest.mark.asyncio
async def test_checkpoint_branch_service_preserves_child_lineage(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)

    parent = await service.create_branch(_branch_payload(branchId="cbr-parent"))
    parent_turn = await service.create_turn(
        {
            "branchTurnId": "cbt-parent",
            "branchId": parent.branch_id,
            "sourceCheckpointRef": parent.source_checkpoint_ref,
            "workspacePolicy": "continue_from_previous_execution",
            "runtimeContextPolicy": "fresh_agent_run",
            "instructionRef": "artifact://instructions/parent",
            "instructionDigest": "sha256:parent",
            "idempotencyKey": "MM-1088:cbr-parent:turn-1",
        }
    )
    child = await service.create_branch(
        _branch_payload(
            branchId="cbr-child",
            branchKind="child_fork",
            parentBranchId=parent.branch_id,
            parentTurnId=parent_turn.branch_turn_id,
        )
    )
    await checkpoint_branch_session.commit()

    assert child.parent_branch_id == "cbr-parent"
    assert child.parent_turn_id == "cbt-parent"


def test_checkpoint_branch_turn_rejects_caller_owned_runtime_identity() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CheckpointBranchTurnCreateModel.model_validate(
            {
                "branchTurnId": "cbt-1",
                "branchId": "cbr-1",
                "sourceCheckpointRef": "artifact://checkpoint/after",
                "workspacePolicy": "continue_from_previous_execution",
                "runtimeContextPolicy": "fresh_agent_run",
                "instructionRef": "artifact://instructions/1",
                "instructionDigest": "sha256:instructions",
                "createdStepExecutionId": "cbt-1",
                "idempotencyKey": "MM-1088:cbr-1:turn-1",
            }
        )


@pytest.mark.asyncio
async def test_checkpoint_branch_service_rejects_cross_branch_parent_turn_and_artifact(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)

    branch_a = await service.create_branch(_branch_payload(branchId="cbr-a"))
    branch_b = await service.create_branch(
        _branch_payload(
            branchId="cbr-b",
            gitWorkBranch="mm/wf-1/implement/cbr-b-focused-fix",
        )
    )
    turn_a = await service.create_turn(
        {
            "branchTurnId": "cbt-a",
            "branchId": branch_a.branch_id,
            "sourceCheckpointRef": branch_a.source_checkpoint_ref,
            "workspacePolicy": "continue_from_previous_execution",
            "runtimeContextPolicy": "fresh_agent_run",
            "instructionRef": "artifact://instructions/a",
            "instructionDigest": "sha256:a",
            "idempotencyKey": "MM-1088:cbr-a:turn-1",
        }
    )

    with pytest.raises(ValueError, match="parentTurnId must belong to branch"):
        await service.create_turn(
            {
                "branchTurnId": "cbt-b",
                "branchId": branch_b.branch_id,
                "parentTurnId": turn_a.branch_turn_id,
                "sourceCheckpointRef": branch_b.source_checkpoint_ref,
                "workspacePolicy": "continue_from_previous_execution",
                "runtimeContextPolicy": "fresh_agent_run",
                "instructionRef": "artifact://instructions/b",
                "instructionDigest": "sha256:b",
                "idempotencyKey": "MM-1088:cbr-b:turn-1",
            }
        )

    with pytest.raises(ValueError, match="branchTurnId must belong to branch"):
        await service.record_artifact(
            branch_id=branch_b.branch_id,
            branch_turn_id=turn_a.branch_turn_id,
            artifact_ref="artifact://turn/a",
            artifact_kind="step_execution_manifest",
        )


@pytest.mark.asyncio
async def test_checkpoint_branch_service_validates_child_parent_turn_lineage(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)

    parent = await service.create_branch(_branch_payload(branchId="cbr-parent"))
    other = await service.create_branch(
        _branch_payload(
            branchId="cbr-other",
            gitWorkBranch="mm/wf-1/implement/cbr-other-focused-fix",
        )
    )
    other_turn = await service.create_turn(
        {
            "branchTurnId": "cbt-other",
            "branchId": other.branch_id,
            "sourceCheckpointRef": other.source_checkpoint_ref,
            "workspacePolicy": "continue_from_previous_execution",
            "runtimeContextPolicy": "fresh_agent_run",
            "instructionRef": "artifact://instructions/other",
            "instructionDigest": "sha256:other",
            "idempotencyKey": "MM-1088:cbr-other:turn-1",
        }
    )

    with pytest.raises(ValueError, match="parentTurnId must belong to branch"):
        await service.create_branch(
            _branch_payload(
                branchId="cbr-child",
                branchKind="child_fork",
                parentBranchId=parent.branch_id,
                parentTurnId=other_turn.branch_turn_id,
                gitWorkBranch="mm/wf-1/implement/cbr-child-focused-fix",
            )
        )


@pytest.mark.asyncio
async def test_checkpoint_branch_service_rejects_duplicate_git_work_branch(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)

    first = await service.create_branch(_branch_payload(branchId="cbr-first"))
    second = await service.create_branch(
        _branch_payload(
            branchId="cbr-second",
            gitWorkBranch="mm/wf-1/implement/cbr-second-focused-fix",
        )
    )
    await service.record_git_binding(
        {
            "branch_id": first.branch_id,
            "repository": "repo://moonmind",
            "base_branch": "main",
            "base_commit": "abc123",
            "work_branch": "mm/wf-1/implement/collision",
        }
    )

    with pytest.raises(ValueError, match="already bound"):
        await service.record_git_binding(
            {
                "branch_id": second.branch_id,
                "repository": "repo://moonmind",
                "base_branch": "main",
                "base_commit": "abc123",
                "work_branch": "mm/wf-1/implement/collision",
            }
        )


@pytest.mark.asyncio
async def test_checkpoint_branch_graph_operations_and_queries(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)

    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-graph", createdBy="MM-1099"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1099:cbr-graph:create",
        }
    )
    continued = await service.continue_branch(
        workflow_id="wf-1",
        branch_id="cbr-graph",
        payload={
            "instructionRef": "artifact://instructions/continue",
            "instructionDigest": "sha256:continue",
            "idempotencyKey": "MM-1099:cbr-graph:continue",
            "workspacePolicy": "restore_pre_execution",
        },
    )
    child = await service.fork_branch(
        workflow_id="wf-1",
        branch_id="cbr-graph",
        payload={
            "branchId": "cbr-child",
            "label": "Try child path",
            "parentTurnId": continued.branch_turn_id,
            "instructionRef": "artifact://instructions/child",
            "instructionDigest": "sha256:child",
            "idempotencyKey": "MM-1099:cbr-child:create",
            "workspacePolicy": "continue_from_previous_execution",
            "runtimeContextPolicy": "fresh_agent_run",
        },
    )
    await service.archive_branch(workflow_id="wf-1", branch_id=child.branch.branch_id)
    await service.mark_promotable(
        workflow_id="wf-1",
        branch_id="cbr-graph",
        idempotency_key="MM-1099:cbr-graph:promotable",
        candidate_artifact_ref="artifact://publish/candidate",
    )
    await checkpoint_branch_session.commit()

    assert graph.branch.branch_id == "cbr-graph"
    assert graph.branch.source_checkpoint_ref == "artifact://checkpoint/after"
    assert graph.turns[0].instruction_ref == "artifact://instructions/root"
    assert continued.branch_id == "cbr-graph"

    branches = await service.list_branch_graphs(workflow_id="wf-1")
    branch_by_id = {item.branch.branch_id: item for item in branches}

    assert branch_by_id["cbr-graph"].branch.state == "promotable"
    assert branch_by_id["cbr-child"].branch.state == "archived"
    assert branch_by_id["cbr-child"].branch.parent_branch_id == "cbr-graph"
    assert branch_by_id["cbr-child"].branch.parent_turn_id == continued.branch_turn_id
    assert any(
        artifact.artifact_kind == "candidate_result"
        for artifact in branch_by_id["cbr-graph"].artifacts
    )
    assert all(
        turn.created_step_execution_id is None
        for item in branches
        for turn in item.turns
    )

    # Continue records the per-turn policy on the turn and branch metadata.
    assert continued.workspace_policy == "restore_pre_execution"
    assert branch_by_id["cbr-graph"].branch.workspace_policy == "restore_pre_execution"

    # Persistence does not author runtime authority before the execution owner.
    child_turn = branch_by_id["cbr-child"].turns[0]
    assert branch_by_id["cbr-child"].branch.current_head_step_execution_id is None
    assert child_turn.runtime_agent_run_id is None
    assert child_turn.provider_session_id is None


@pytest.mark.asyncio
async def test_checkpoint_branch_graph_operations_are_idempotent_by_operation_identity(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    create_payload = {
        **_branch_payload(branchId="cbr-idempotent", createdBy="MM-1099"),
        "instructionRef": "artifact://instructions/root",
        "instructionDigest": "sha256:root",
        "idempotencyKey": "MM-1099:cbr-idempotent:create",
    }

    first_graph = await service.create_branch_graph(create_payload)
    duplicate_graph = await service.create_branch_graph(create_payload)
    first_continue = await service.continue_branch(
        workflow_id="wf-1",
        branch_id="cbr-idempotent",
        payload={
            "instructionRef": "artifact://instructions/continue",
            "instructionDigest": "sha256:continue",
            "idempotencyKey": "MM-1099:cbr-idempotent:continue",
        },
    )
    duplicate_continue = await service.continue_branch(
        workflow_id="wf-1",
        branch_id="cbr-idempotent",
        payload={
            "instructionRef": "artifact://instructions/continue",
            "instructionDigest": "sha256:continue",
            "idempotencyKey": "MM-1099:cbr-idempotent:continue",
        },
    )
    fork_payload = {
        "branchId": "cbr-idempotent-child",
        "label": "Try child path",
        "parentTurnId": first_continue.branch_turn_id,
        "instructionRef": "artifact://instructions/child",
        "instructionDigest": "sha256:child",
        "idempotencyKey": "MM-1099:cbr-idempotent-child:create",
        "workspacePolicy": "continue_from_previous_execution",
        "runtimeContextPolicy": "fresh_agent_run",
    }
    first_child = await service.fork_branch(
        workflow_id="wf-1",
        branch_id="cbr-idempotent",
        payload=fork_payload,
    )
    duplicate_child = await service.fork_branch(
        workflow_id="wf-1",
        branch_id="cbr-idempotent",
        payload=fork_payload,
    )
    first_archive = await service.archive_branch(
        workflow_id="wf-1",
        branch_id="cbr-idempotent-child",
        idempotency_key="MM-1099:cbr-idempotent-child:archive",
    )
    duplicate_archive = await service.archive_branch(
        workflow_id="wf-1",
        branch_id="cbr-idempotent-child",
        idempotency_key="MM-1099:cbr-idempotent-child:archive",
    )
    first_promotable = await service.mark_promotable(
        workflow_id="wf-1",
        branch_id="cbr-idempotent",
        idempotency_key="MM-1099:cbr-idempotent:promotable",
        candidate_artifact_ref="artifact://publish/candidate",
    )
    duplicate_promotable = await service.mark_promotable(
        workflow_id="wf-1",
        branch_id="cbr-idempotent",
        idempotency_key="MM-1099:cbr-idempotent:promotable",
        candidate_artifact_ref="artifact://publish/candidate",
    )
    await checkpoint_branch_session.commit()

    assert duplicate_graph.branch.branch_id == first_graph.branch.branch_id
    assert (
        duplicate_graph.turns[0].branch_turn_id
        == first_graph.turns[0].branch_turn_id
    )
    assert duplicate_continue.branch_turn_id == first_continue.branch_turn_id
    assert duplicate_child.branch.branch_id == first_child.branch.branch_id
    assert (
        duplicate_child.turns[0].branch_turn_id
        == first_child.turns[0].branch_turn_id
    )
    assert duplicate_archive.archived_at == first_archive.archived_at
    assert duplicate_promotable.state == first_promotable.state == "promotable"

    branches = (
        await checkpoint_branch_session.execute(select(WorkflowCheckpointBranch))
    ).scalars().all()
    turns = (
        await checkpoint_branch_session.execute(select(WorkflowCheckpointBranchTurn))
    ).scalars().all()
    artifacts = (
        await checkpoint_branch_session.execute(
            select(WorkflowCheckpointBranchArtifact)
        )
    ).scalars().all()

    assert [branch.branch_id for branch in branches] == [
        "cbr-idempotent",
        "cbr-idempotent-child",
    ]
    assert sorted(turn.idempotency_key for turn in turns) == sorted(
        [
            "MM-1099:cbr-idempotent-child:create",
            "MM-1099:cbr-idempotent:create",
            "MM-1099:cbr-idempotent:continue",
        ]
    )
    assert sorted(
        (artifact.artifact_kind, artifact.artifact_ref) for artifact in artifacts
    ) == [
        ("candidate_result", "artifact://publish/candidate"),
        ("operation_archive", "idempotency://MM-1099:cbr-idempotent-child:archive"),
        (
            "operation_promotable",
            "idempotency://MM-1099:cbr-idempotent:promotable",
        ),
    ]


@pytest.mark.asyncio
async def test_checkpoint_branch_graph_inactive_evidence_remains_queryable(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    for branch_id in ("cbr-failed", "cbr-archived", "cbr-superseded", "cbr-unpromoted"):
        await service.create_branch_graph(
            {
                **_branch_payload(
                    branchId=branch_id,
                    gitWorkBranch=f"mm/wf-1/implement/{branch_id}",
                    createdBy="MM-1099",
                ),
                "instructionRef": f"artifact://instructions/{branch_id}",
                "instructionDigest": f"sha256:{branch_id}",
                "idempotencyKey": f"MM-1099:{branch_id}:create",
            }
        )
        await service.record_artifact(
            branch_id=branch_id,
            artifact_ref=f"artifact://evidence/{branch_id}",
            artifact_kind="step_execution_manifest",
        )
    await service.mark_failed(
        workflow_id="wf-1",
        branch_id="cbr-failed",
        idempotency_key="MM-1099:cbr-failed:failed",
    )
    await service.archive_branch(
        workflow_id="wf-1",
        branch_id="cbr-archived",
        idempotency_key="MM-1099:cbr-archived:archive",
    )
    await service.mark_superseded(
        workflow_id="wf-1",
        branch_id="cbr-superseded",
        idempotency_key="MM-1099:cbr-superseded:superseded",
    )
    await checkpoint_branch_session.commit()

    all_branches = await service.list_branch_graphs(workflow_id="wf-1")
    by_id = {item.branch.branch_id: item for item in all_branches}

    assert by_id["cbr-failed"].branch.state == "failed"
    assert by_id["cbr-archived"].branch.state == "archived"
    assert by_id["cbr-superseded"].branch.state == "superseded"
    assert by_id["cbr-unpromoted"].branch.state == "created"
    assert all(item.turns and item.artifacts for item in by_id.values())
    assert (
        await service.read_branch_graph(workflow_id="wf-1", branch_id="cbr-failed")
    ).branch.state == "failed"

    # Failed branches remain active work: they allow follow-up turns. Only
    # archive and supersession hide a branch from active listings.
    active_branches = await service.list_branch_graphs(
        workflow_id="wf-1",
        active_only=True,
    )
    assert {item.branch.branch_id for item in active_branches} == {
        "cbr-unpromoted",
        "cbr-failed",
    }


@pytest.mark.asyncio
async def test_checkpoint_branch_graph_rejects_invalid_product_operations(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    branch = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-invalid"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1099:cbr-invalid:create",
        }
    )

    with pytest.raises(ValueError, match="not found"):
        await service.continue_branch(
            workflow_id="wf-other",
            branch_id=branch.branch.branch_id,
            payload={
                "instructionRef": "artifact://instructions/continue",
                "instructionDigest": "sha256:continue",
                "idempotencyKey": "MM-1099:cbr-invalid:continue",
            },
        )

    with pytest.raises(ValueError, match="parentTurnId must reference"):
        await service.fork_branch(
            workflow_id="wf-1",
            branch_id=branch.branch.branch_id,
            payload={
                "branchId": "cbr-invalid-child",
                "label": "Invalid child",
                "parentTurnId": "cbt-missing",
                "instructionRef": "artifact://instructions/child",
                "instructionDigest": "sha256:child",
                "idempotencyKey": "MM-1099:cbr-invalid-child:create",
                "workspacePolicy": "continue_from_previous_execution",
                "runtimeContextPolicy": "fresh_agent_run",
            },
        )

    with pytest.raises(ValueError, match="different instructions"):
        await service.continue_branch(
            workflow_id="wf-1",
            branch_id=branch.branch.branch_id,
            payload={
                "instructionRef": "artifact://instructions/other",
                "instructionDigest": "sha256:other",
                "idempotencyKey": "MM-1099:cbr-invalid:create",
            },
        )


@pytest.mark.asyncio
async def test_checkpoint_branch_fork_sources_from_parent_turn_checkpoint(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-fork-lineage"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1099:cbr-fork-lineage:create",
        }
    )
    root_turn = graph.turns[0]

    branch = (
        await checkpoint_branch_session.execute(
            select(WorkflowCheckpointBranch).where(
                WorkflowCheckpointBranch.branch_id == "cbr-fork-lineage"
            )
        )
    ).scalar_one()
    branch.current_head_checkpoint_ref = "artifact://checkpoint/advanced-head"
    await checkpoint_branch_session.flush()

    child = await service.fork_branch(
        workflow_id="wf-1",
        branch_id="cbr-fork-lineage",
        payload={
            "branchId": "cbr-fork-lineage-child",
            "label": "Fork from before the bad turn",
            "parentTurnId": root_turn.branch_turn_id,
            "instructionRef": "artifact://instructions/child",
            "instructionDigest": "sha256:child",
            "idempotencyKey": "MM-1099:cbr-fork-lineage-child:create",
            "workspacePolicy": "apply_previous_execution_diff_to_clean_baseline",
            "runtimeContextPolicy": "fresh_agent_run",
        },
    )
    await checkpoint_branch_session.commit()

    assert child.branch.source_checkpoint_ref == root_turn.source_checkpoint_ref
    assert child.branch.source_checkpoint_digest == root_turn.source_checkpoint_digest
    assert child.branch.source_checkpoint_ref != "artifact://checkpoint/advanced-head"
    assert child.turns[0].source_checkpoint_ref == root_turn.source_checkpoint_ref


@pytest.mark.asyncio
async def test_checkpoint_branch_lifecycle_guards_and_operation_key_reuse(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-terminal"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1099:cbr-terminal:create",
        }
    )
    await service.archive_branch(
        workflow_id="wf-1",
        branch_id="cbr-terminal",
        idempotency_key="MM-1099:cbr-terminal:op",
    )

    with pytest.raises(ValueError, match="cannot continue checkpoint branch"):
        await service.continue_branch(
            workflow_id="wf-1",
            branch_id="cbr-terminal",
            payload={
                "instructionRef": "artifact://instructions/continue",
                "instructionDigest": "sha256:continue",
                "idempotencyKey": "MM-1099:cbr-terminal:continue",
            },
        )

    with pytest.raises(ValueError, match="cannot fork checkpoint branch"):
        await service.fork_branch(
            workflow_id="wf-1",
            branch_id="cbr-terminal",
            payload={
                "branchId": "cbr-terminal-child",
                "label": "Fork of archived parent",
                "parentTurnId": graph.turns[0].branch_turn_id,
                "instructionRef": "artifact://instructions/child",
                "instructionDigest": "sha256:child",
                "idempotencyKey": "MM-1099:cbr-terminal-child:create",
                "workspacePolicy": "continue_from_previous_execution",
                "runtimeContextPolicy": "fresh_agent_run",
            },
        )

    with pytest.raises(ValueError, match="different branch operation"):
        await service.mark_promotable(
            workflow_id="wf-1",
            branch_id="cbr-terminal",
            idempotency_key="MM-1099:cbr-terminal:op",
        )

    archived_state = (
        await service.read_branch_graph(workflow_id="wf-1", branch_id="cbr-terminal")
    ).branch.state
    assert archived_state == "archived"


@pytest.mark.asyncio
async def test_checkpoint_branch_graph_create_replays_with_padded_idempotency_key(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    payload = {
        **_branch_payload(branchId="cbr-padded"),
        "instructionRef": "artifact://instructions/root",
        "instructionDigest": "sha256:root",
        "idempotencyKey": "  MM-1099:cbr-padded:create  ",
    }

    first = await service.create_branch_graph(payload)
    replayed = await service.create_branch_graph(
        {**payload, "idempotencyKey": "MM-1099:cbr-padded:create"}
    )

    assert replayed.branch.branch_id == first.branch.branch_id
    assert replayed.turns[0].branch_turn_id == first.turns[0].branch_turn_id
    assert len(replayed.turns) == 1


@pytest.mark.asyncio
async def test_checkpoint_branch_service_launches_turn_with_context_manifest_and_artifacts(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-launch"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1100:cbr-launch:create",
        }
    )
    turn_id = graph.turns[0].branch_turn_id
    launch_key = build_branch_turn_launch_idempotency_key(
        workflow_id="wf-1",
        branch_id="cbr-launch",
        branch_turn_id=turn_id,
    )

    launched = await service.claim_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-launch",
        branch_turn_id=turn_id,
        context_bundle_ref="artifact://context/cbr-launch-turn-1",
        step_execution_manifest_ref="artifact://manifest/cbr-launch-turn-1",
        diagnostics_ref="artifact://diagnostics/cbr-launch-turn-1",
        agent_request_ref="artifact://agent-request/cbr-launch-turn-1",
        created_step_execution_id="wf-1:run-branch:implement:execution:4",
        runtime_agent_run_id="checkpoint-branch-agent:cbr-launch:turn-1",
        launch_idempotency_key=launch_key,
        execution_workflow_id=f"checkpoint-branch-turn:{turn_id}",
    )
    replayed = await service.claim_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-launch",
        branch_turn_id=turn_id,
        context_bundle_ref="artifact://context/cbr-launch-turn-1",
        step_execution_manifest_ref="artifact://manifest/cbr-launch-turn-1",
        diagnostics_ref="artifact://diagnostics/cbr-launch-turn-1",
        agent_request_ref="artifact://agent-request/cbr-launch-turn-1",
        created_step_execution_id="wf-1:run-branch:implement:execution:4",
        runtime_agent_run_id="checkpoint-branch-agent:cbr-launch:turn-1",
        launch_idempotency_key=launch_key,
        execution_workflow_id=f"checkpoint-branch-turn:{turn_id}",
    )
    assert launched.status == "preparing"
    finalized = await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-launch",
        branch_turn_id=turn_id,
        outcome="succeeded",
        agent_result_ref="artifact://agent-result/cbr-launch-turn-1",
        diagnostics_ref="artifact://terminal-diagnostics/cbr-launch-turn-1",
        checkpoint_ref="artifact://checkpoint/cbr-launch-turn-1",
        checkpoint_digest="sha256:checkpoint-turn-1",
        provider_session_id="omnigent-session-turn-1",
    )
    await checkpoint_branch_session.commit()

    assert launched.branch_turn_id == turn_id
    assert replayed.branch_turn_id == turn_id
    assert replayed.context_bundle_ref == "artifact://context/cbr-launch-turn-1"
    assert replayed.step_execution_manifest_ref == (
        "artifact://manifest/cbr-launch-turn-1"
    )
    assert replayed.diagnostics["stepExecutionManifestBranch"]["branchId"] == (
        "cbr-launch"
    )
    assert replayed.diagnostics["stepExecutionManifestBranch"]["branchTurnId"] == (
        turn_id
    )
    assert replayed.diagnostics["stepExecutionManifestBranch"]["rootCheckpointRef"] == (
        "artifact://checkpoint/after"
    )
    assert replayed.created_step_execution_id == (
        "wf-1:run-branch:implement:execution:4"
    )
    assert finalized.status == "checking"
    assert finalized.diagnostics["verificationPending"] is True

    stored_graph = await service.read_branch_graph(
        workflow_id="wf-1", branch_id="cbr-launch"
    )
    artifact_kinds = {artifact.artifact_kind for artifact in stored_graph.artifacts}
    assert {
        "input.branch_turn.instructions.md",
        "runtime.branch_turn.context_bundle.json",
        "runtime.branch_turn.agent_request.json",
        "runtime.branch_turn.agent_result.json",
        "output.branch_turn.step_execution_manifest.json",
        "output.branch_turn.launch_diagnostics.json",
        "output.branch_turn.checkpoint.json",
        "output.branch_turn.diagnostics.json",
    }.issubset(artifact_kinds)
    assert len(stored_graph.artifacts) == 8
    assert stored_graph.branch.current_head_step_execution_id == (
        "wf-1:run-branch:implement:execution:4"
    )


@pytest.mark.asyncio
async def test_checkpoint_branch_finalize_persists_save_and_verification_handoff(
    checkpoint_branch_session: AsyncSession,
) -> None:
    """Finalization records the shared save result and the #3622 handoff."""

    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-handoff"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1100:cbr-handoff:create",
        }
    )
    turn_id = graph.turns[0].branch_turn_id
    save_commit = {"status": "committed", "manifestDigest": "sha256:handoff"}
    verification_handoff = {
        "schemaVersion": "checkpoint-branch-verification-handoff/v1",
        "verificationPending": True,
    }
    finalized = await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-handoff",
        branch_turn_id=turn_id,
        outcome="succeeded",
        agent_result_ref="artifact://agent-result/cbr-handoff-turn-1",
        diagnostics_ref="artifact://terminal-diagnostics/cbr-handoff-turn-1",
        checkpoint_ref="artifact://checkpoint/cbr-handoff-turn-1",
        checkpoint_digest="sha256:checkpoint-turn-1",
        save_commit=save_commit,
        verification_handoff=verification_handoff,
    )
    await checkpoint_branch_session.commit()

    assert finalized.diagnostics["verificationPending"] is True
    assert finalized.diagnostics["saveCommit"] == save_commit
    assert finalized.diagnostics["verificationHandoff"] == verification_handoff

    replayed = await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-handoff",
        branch_turn_id=turn_id,
        outcome="succeeded",
        agent_result_ref="artifact://agent-result/cbr-handoff-turn-1",
        diagnostics_ref="artifact://terminal-diagnostics/cbr-handoff-turn-1",
        checkpoint_ref="artifact://checkpoint/cbr-handoff-turn-1",
        checkpoint_digest="sha256:checkpoint-turn-1",
        save_commit=save_commit,
        verification_handoff=verification_handoff,
    )
    assert replayed.diagnostics["saveCommit"] == save_commit

    with pytest.raises(ValueError, match="immutable terminal field saveCommit"):
        await service.finalize_turn_execution(
            workflow_id="wf-1",
            branch_id="cbr-handoff",
            branch_turn_id=turn_id,
            outcome="succeeded",
            agent_result_ref="artifact://agent-result/cbr-handoff-turn-1",
            diagnostics_ref="artifact://terminal-diagnostics/cbr-handoff-turn-1",
            save_commit={"status": "incomplete"},
            verification_handoff=verification_handoff,
        )


@pytest.mark.asyncio
async def test_late_older_turn_cannot_replace_newer_branch_head(
    checkpoint_branch_session: AsyncSession,
) -> None:
    """A turn finishing after the head moved keeps its work without winning.

    Two turns start from the same head. The first terminal candidate
    advances it; the late one is retained as its own turn evidence, but it
    must not replace the newer head, its latest-result index, or the branch
    state. Its replay stays idempotent.
    """

    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-race"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-4016:cbr-race:create",
        }
    )
    older_id = graph.turns[0].branch_turn_id
    newer = await service.continue_branch(
        workflow_id="wf-1",
        branch_id="cbr-race",
        payload={
            "instructionRef": "artifact://instructions/newer",
            "instructionDigest": "sha256:newer",
            "idempotencyKey": "MM-4016:cbr-race:continue",
        },
    )
    await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-race",
        branch_turn_id=newer.branch_turn_id,
        outcome="succeeded",
        agent_result_ref="artifact://agent-result/newer",
        diagnostics_ref="artifact://terminal-diagnostics/newer",
        checkpoint_ref="artifact://checkpoint/newer",
        checkpoint_digest="sha256:newer",
    )
    late_kwargs = dict(
        workflow_id="wf-1",
        branch_id="cbr-race",
        branch_turn_id=older_id,
        outcome="failed",
        agent_result_ref="artifact://agent-result/older",
        diagnostics_ref="artifact://terminal-diagnostics/older",
        checkpoint_ref="artifact://checkpoint/older",
        checkpoint_digest="sha256:older",
    )
    late = await service.finalize_turn_execution(**late_kwargs)
    await checkpoint_branch_session.commit()

    branch = await checkpoint_branch_session.get(WorkflowCheckpointBranch, "cbr-race")
    assert branch is not None
    assert branch.current_head_checkpoint_ref == "artifact://checkpoint/newer"
    assert branch.current_head_checkpoint_digest == "sha256:newer"
    assert branch.state == "active"
    assert branch.artifact_refs["latestBranchTurnResult"] == (
        "artifact://agent-result/newer"
    )
    # The late turn's own outcome and saved candidate remain durable.
    assert late.status == "failed"
    assert late.diagnostics["headAdvanced"] is False
    assert late.diagnostics["checkpointRef"] == "artifact://checkpoint/older"
    assert late.diagnostics["checkpointDigest"] == "sha256:older"
    stored = await service.read_branch_graph(workflow_id="wf-1", branch_id="cbr-race")
    assert {
        (artifact.branch_turn_id, artifact.artifact_ref)
        for artifact in stored.artifacts
        if artifact.artifact_kind == "output.branch_turn.checkpoint.json"
    } == {
        (older_id, "artifact://checkpoint/older"),
        (newer.branch_turn_id, "artifact://checkpoint/newer"),
    }

    replayed = await service.finalize_turn_execution(**late_kwargs)
    assert replayed.diagnostics["checkpointRef"] == "artifact://checkpoint/older"
    with pytest.raises(ValueError, match="immutable terminal field checkpoint_ref"):
        await service.finalize_turn_execution(
            **{**late_kwargs, "checkpoint_ref": "artifact://checkpoint/other"}
        )


@pytest.mark.asyncio
async def test_late_turn_cannot_reclaim_head_rolled_back_to_its_source(
    checkpoint_branch_session: AsyncSession,
) -> None:
    """A rolled-back head that matches a late turn's source is still newer.

    Another owner advances the head and then rolls it back to the late
    turn's source checkpoint with a new head version. The ref alone matches
    again, but the late turn started from an older head version, so it must
    not overwrite that newer rollback decision.
    """

    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-aba"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-4016:cbr-aba:create",
        }
    )
    late_turn = graph.turns[0]
    newer = await service.continue_branch(
        workflow_id="wf-1",
        branch_id="cbr-aba",
        payload={
            "instructionRef": "artifact://instructions/newer",
            "instructionDigest": "sha256:newer",
            "idempotencyKey": "MM-4016:cbr-aba:continue",
        },
    )
    await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-aba",
        branch_turn_id=newer.branch_turn_id,
        outcome="succeeded",
        agent_result_ref="artifact://agent-result/newer",
        diagnostics_ref="artifact://terminal-diagnostics/newer",
        checkpoint_ref="artifact://checkpoint/newer",
        checkpoint_digest="sha256:newer",
    )
    branch = await checkpoint_branch_session.get(WorkflowCheckpointBranch, "cbr-aba")
    assert branch is not None
    # Another owner rolls the head back to the late turn's source.
    branch.current_head_checkpoint_ref = late_turn.source_checkpoint_ref
    branch.current_head_checkpoint_digest = late_turn.source_checkpoint_digest
    branch.current_head_version = (branch.current_head_version or 0) + 1
    rolled_back_version = branch.current_head_version
    await checkpoint_branch_session.flush()

    late = await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-aba",
        branch_turn_id=late_turn.branch_turn_id,
        outcome="succeeded",
        agent_result_ref="artifact://agent-result/late",
        diagnostics_ref="artifact://terminal-diagnostics/late",
        checkpoint_ref="artifact://checkpoint/late",
        checkpoint_digest="sha256:late",
    )
    await checkpoint_branch_session.commit()

    branch = await checkpoint_branch_session.get(WorkflowCheckpointBranch, "cbr-aba")
    assert branch is not None
    assert branch.current_head_checkpoint_ref == late_turn.source_checkpoint_ref
    assert branch.current_head_version == rolled_back_version
    assert branch.artifact_refs["latestBranchTurnResult"] == (
        "artifact://agent-result/newer"
    )
    assert late.diagnostics["headAdvanced"] is False
    assert late.diagnostics["checkpointRef"] == "artifact://checkpoint/late"


@pytest.mark.asyncio
async def test_checkpoint_branch_handoff_is_indexed_and_readable(
    checkpoint_branch_session: AsyncSession,
) -> None:
    """The #3622 owner must discover terminal handoffs without the workflow.

    Finalization indexes the latest handoff on the branch and exposes a
    production reader, so completed branches can be checked by the
    result-verification owner after terminal persistence.
    """

    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-handoff-read"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1100:cbr-handoff-read:create",
        }
    )
    turn_id = graph.turns[0].branch_turn_id
    verification_handoff = {
        "schemaVersion": "checkpoint-branch-verification-handoff/v1",
        "verificationPending": True,
    }
    await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-handoff-read",
        branch_turn_id=turn_id,
        outcome="succeeded",
        agent_result_ref="artifact://agent-result/read-turn-1",
        diagnostics_ref="artifact://terminal-diagnostics/read-turn-1",
        checkpoint_ref="artifact://checkpoint/read-turn-1",
        checkpoint_digest="sha256:checkpoint-turn-1",
        verification_handoff=verification_handoff,
    )
    await checkpoint_branch_session.commit()

    stored = await checkpoint_branch_session.get(
        WorkflowCheckpointBranch, "cbr-handoff-read"
    )
    assert stored is not None
    assert stored.artifact_refs["latestBranchTurnVerificationHandoff"] == turn_id

    loaded = await service.read_branch_turn_verification_handoff(
        workflow_id="wf-1",
        branch_id="cbr-handoff-read",
        branch_turn_id=turn_id,
    )
    assert loaded == verification_handoff


@pytest.mark.asyncio
async def test_checkpoint_branch_handoff_reader_handles_missing_handoff(
    checkpoint_branch_session: AsyncSession,
) -> None:
    """Turns finalized without a handoff read back as None, not an error."""

    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-handoff-missing"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1100:cbr-handoff-missing:create",
        }
    )
    turn_id = graph.turns[0].branch_turn_id
    await service.finalize_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-handoff-missing",
        branch_turn_id=turn_id,
        outcome="failed",
        agent_result_ref="artifact://agent-result/missing-turn-1",
        diagnostics_ref="artifact://terminal-diagnostics/missing-turn-1",
    )
    await checkpoint_branch_session.commit()

    loaded = await service.read_branch_turn_verification_handoff(
        workflow_id="wf-1",
        branch_id="cbr-handoff-missing",
        branch_turn_id=turn_id,
    )
    assert loaded is None


@pytest.mark.asyncio
async def test_checkpoint_branch_service_rejects_launch_mutation_and_bad_key(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-immutable"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1100:cbr-immutable:create",
        }
    )
    turn_id = graph.turns[0].branch_turn_id

    with pytest.raises(ValueError, match="branch turn launch idempotency key"):
        await service.claim_turn_execution(
            workflow_id="wf-1",
            branch_id="cbr-immutable",
            branch_turn_id=turn_id,
            context_bundle_ref="artifact://context/1",
            step_execution_manifest_ref="artifact://manifest/1",
            diagnostics_ref="artifact://diagnostics/1",
            agent_request_ref="artifact://request/1",
            created_step_execution_id="wf-1:run-branch:implement:execution:5",
            runtime_agent_run_id="agent-run-1",
            launch_idempotency_key="MM-1100:cbr-immutable:wrong",
            execution_workflow_id=f"checkpoint-branch-turn:{turn_id}",
        )

    launch_key = build_branch_turn_launch_idempotency_key(
        workflow_id="wf-1",
        branch_id="cbr-immutable",
        branch_turn_id=turn_id,
    )
    await service.claim_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-immutable",
        branch_turn_id=turn_id,
        context_bundle_ref="artifact://context/1",
        step_execution_manifest_ref="artifact://manifest/1",
        diagnostics_ref="artifact://diagnostics/1",
        agent_request_ref="artifact://request/1",
        created_step_execution_id="wf-1:run-branch:implement:execution:5",
        runtime_agent_run_id="agent-run-1",
        launch_idempotency_key=launch_key,
        execution_workflow_id=f"checkpoint-branch-turn:{turn_id}",
    )

    with pytest.raises(ValueError, match="immutable launch field context_bundle_ref"):
        await service.claim_turn_execution(
            workflow_id="wf-1",
            branch_id="cbr-immutable",
            branch_turn_id=turn_id,
            context_bundle_ref="artifact://context/changed",
            step_execution_manifest_ref="artifact://manifest/1",
            diagnostics_ref="artifact://diagnostics/1",
            agent_request_ref="artifact://request/1",
            created_step_execution_id="wf-1:run-branch:implement:execution:5",
            runtime_agent_run_id="agent-run-1",
            launch_idempotency_key=launch_key,
            execution_workflow_id=f"checkpoint-branch-turn:{turn_id}",
        )


@pytest.mark.asyncio
async def test_checkpoint_branch_service_launch_rejects_terminal_branch(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-launch-archived"),
            "instructionRef": "artifact://instructions/root",
            "instructionDigest": "sha256:root",
            "idempotencyKey": "MM-1100:cbr-launch-archived:create",
        }
    )
    turn_id = graph.turns[0].branch_turn_id
    await service.archive_branch(
        workflow_id="wf-1",
        branch_id="cbr-launch-archived",
        idempotency_key="MM-1100:cbr-launch-archived:archive",
    )
    launch_key = build_branch_turn_launch_idempotency_key(
        workflow_id="wf-1",
        branch_id="cbr-launch-archived",
        branch_turn_id=turn_id,
    )

    with pytest.raises(
        ValueError, match="cannot launch checkpoint branch turn in state 'archived'"
    ):
        await service.claim_turn_execution(
            workflow_id="wf-1",
            branch_id="cbr-launch-archived",
            branch_turn_id=turn_id,
            context_bundle_ref="artifact://context/1",
            step_execution_manifest_ref="artifact://manifest/1",
            diagnostics_ref="artifact://diagnostics/1",
            agent_request_ref="artifact://request/1",
            created_step_execution_id="wf-1:run-branch:implement:execution:6",
            runtime_agent_run_id="agent-run-1",
            launch_idempotency_key=launch_key,
            execution_workflow_id=f"checkpoint-branch-turn:{turn_id}",
        )


@pytest.mark.asyncio
async def test_checkpoint_branch_service_launch_records_only_real_optional_artifacts(
    checkpoint_branch_session: AsyncSession,
) -> None:
    service = CheckpointBranchService(checkpoint_branch_session)
    graph = await service.create_branch_graph(
        {
            **_branch_payload(branchId="cbr-launch-optional"),
            "instructionRef": "inline://checkpoint-branch-instruction/abc",
            "instructionDigest": "sha256:abc",
            "idempotencyKey": "MM-1100:cbr-launch-optional:create",
        }
    )
    turn_id = graph.turns[0].branch_turn_id
    launch_key = build_branch_turn_launch_idempotency_key(
        workflow_id="wf-1",
        branch_id="cbr-launch-optional",
        branch_turn_id=turn_id,
    )

    await service.claim_turn_execution(
        workflow_id="wf-1",
        branch_id="cbr-launch-optional",
        branch_turn_id=turn_id,
        context_bundle_ref="artifact://context/1",
        step_execution_manifest_ref="artifact://manifest/1",
        diagnostics_ref="artifact://diagnostics/1",
        agent_request_ref="artifact://request/1",
        created_step_execution_id="wf-1:run-branch:implement:execution:7",
        runtime_agent_run_id="agent-run-1",
        launch_idempotency_key=launch_key,
        execution_workflow_id=f"checkpoint-branch-turn:{turn_id}",
    )

    stored_graph = await service.read_branch_graph(
        workflow_id="wf-1", branch_id="cbr-launch-optional"
    )
    artifact_kinds = {artifact.artifact_kind for artifact in stored_graph.artifacts}

    assert artifact_kinds == {
        "runtime.branch_turn.context_bundle.json",
        "runtime.branch_turn.agent_request.json",
        "output.branch_turn.step_execution_manifest.json",
        "output.branch_turn.launch_diagnostics.json",
    }


def test_checkpoint_branch_graph_traceability_preserves_source_issue() -> None:
    assert SOURCE_TRACEABILITY_ISSUES == ("MM-1087", "MM-1088")
    assert CHECKPOINT_BRANCH_GRAPH_TRACEABILITY_ISSUES == ("MM-1087", "MM-1099")
