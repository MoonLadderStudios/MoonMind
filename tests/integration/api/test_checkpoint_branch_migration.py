"""Integration coverage for the consolidated checkpoint branch graph migration."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import (
    Base,
    TemporalExecutionCanonicalRecord,
    TemporalWorkflowType,
    WorkflowCheckpointBranch,
    WorkflowCheckpointBranchArtifact,
    WorkflowCheckpointBranchOperation,
)
from api_service.services.checkpoint_branch_service import (
    CheckpointBranchService,
    build_branch_turn_launch_idempotency_key,
)


pytestmark = [pytest.mark.integration, pytest.mark.integration_ci]


def _load_migration_module():
    migration_path = (
        Path(__file__).resolve().parents[3]
        / "api_service"
        / "migrations"
        / "versions"
        / "333_checkpoint_branch_graph.py"
    )
    spec = importlib.util.spec_from_file_location(
        "mm_checkpoint_branch_graph",
        migration_path,
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_checkpoint_branch_migration_creates_graph_and_idempotency_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = _load_migration_module()
    engine = sa.create_engine("sqlite:///:memory:")
    metadata = sa.MetaData()
    sa.Table(
        "temporal_execution_sources",
        metadata,
        sa.Column("workflow_id", sa.String(255), primary_key=True),
    )
    metadata.create_all(engine)

    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO temporal_execution_sources (workflow_id) "
                "VALUES ('mm:wf-branch')"
            )
        )
        context = MigrationContext.configure(conn)
        monkeypatch.setattr(migration, "op", Operations(context))

        migration.upgrade()

        inspector = sa.inspect(conn)
        assert {
            "workflow_checkpoint_branches",
            "workflow_checkpoint_branch_turns",
            "workflow_checkpoint_branch_git_bindings",
            "workflow_checkpoint_branch_artifacts",
            "workflow_checkpoint_branch_operations",
        }.issubset(set(inspector.get_table_names()))

        conn.execute(
            sa.text(
                "INSERT INTO workflow_checkpoint_branches "
                "(branch_id, workflow_id, root_workflow_id, source_run_id, "
                "source_checkpoint_boundary, source_checkpoint_ref, label, "
                "workspace_policy, runtime_context_policy, idempotency_key) "
                "VALUES ('cbr_test', 'mm:wf-branch', 'mm:wf-branch', "
                "'run-branch', 'after_execution', "
                "'artifact://checkpoints/after-implement', 'Branch', "
                "'apply_previous_execution_diff_to_clean_baseline', "
                "'fresh_agent_run', 'mm-1091:create')"
            )
        )
        row = conn.execute(
            sa.text(
                "SELECT state, branch_kind FROM workflow_checkpoint_branches "
                "WHERE branch_id = 'cbr_test'"
            )
        ).one()
        assert row.state == "created"
        assert row.branch_kind == "root"

        conn.execute(
            sa.text(
                "INSERT INTO workflow_checkpoint_branch_operations "
                "(operation_id, workflow_id, branch_id, operation, "
                "idempotency_key, request_digest, response_payload) "
                "VALUES (:operation_id, 'mm:wf-branch', 'cbr_test', "
                "'checkpoint_branch.create', 'mm-1091:create', "
                "'sha256:request', '{}')"
            ),
            {"operation_id": uuid4().hex},
        )

        with pytest.raises(IntegrityError):
            conn.execute(
                sa.text(
                    "INSERT INTO workflow_checkpoint_branch_operations "
                    "(operation_id, workflow_id, branch_id, operation, "
                    "idempotency_key, request_digest, response_payload) "
                    "VALUES (:operation_id, 'mm:wf-branch', 'cbr_test', "
                    "'checkpoint_branch.create', 'mm-1091:create', "
                    "'sha256:request', '{}')"
                ),
                {"operation_id": uuid4().hex},
            )


@pytest.mark.asyncio
async def test_checkpoint_branch_launch_persists_minimum_artifact_refs_without_duplicates(
    tmp_path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/launch.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        session.add(
            TemporalExecutionCanonicalRecord(
                workflow_id="mm:wf-branch",
                run_id="run-branch",
                workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                entry="api",
            )
        )
        await session.commit()
        service = CheckpointBranchService(session)
        graph = await service.create_branch_graph(
            {
                "branchId": "cbr-integration",
                "source": {
                    "workflowId": "mm:wf-branch",
                    "runId": "run-branch",
                    "logicalStepId": "implement",
                    "sourceExecutionOrdinal": 2,
                    "checkpointBoundary": "after_execution",
                    "checkpointRef": "artifact://checkpoints/after-implement",
                    "checkpointDigest": "sha256:checkpoint",
                },
                "label": "Integration branch",
                "workspacePolicy": "apply_previous_execution_diff_to_clean_baseline",
                "runtimeContextPolicy": "fresh_agent_run",
                "instructionRef": "artifact://instructions/integration",
                "instructionDigest": "sha256:instructions",
                "idempotencyKey": "mm-1100:cbr-integration:create",
            }
        )
        turn_id = graph.turns[0].branch_turn_id
        launch_key = build_branch_turn_launch_idempotency_key(
            workflow_id="mm:wf-branch",
            branch_id="cbr-integration",
            branch_turn_id=turn_id,
        )
        claim_args = {
            "workflow_id": "mm:wf-branch",
            "branch_id": "cbr-integration",
            "branch_turn_id": turn_id,
            "context_bundle_ref": "artifact://context/integration",
            "step_execution_manifest_ref": "artifact://manifest/integration",
            "diagnostics_ref": "artifact://diagnostics/integration",
            "agent_request_ref": "artifact://agent-request/integration",
            "created_step_execution_id": (
                "mm:wf-branch:run-branch:implement:execution:3"
            ),
            "runtime_agent_run_id": "mm:wf-branch:agent:branch-turn",
            "execution_workflow_id": "checkpoint-branch-turn:integration",
            "launch_idempotency_key": launch_key,
        }

        await service.claim_turn_execution(**claim_args)
        await service.claim_turn_execution(**claim_args)
        finalize_args = {
            "workflow_id": "mm:wf-branch",
            "branch_id": "cbr-integration",
            "branch_turn_id": turn_id,
            "outcome": "succeeded",
            "agent_result_ref": "artifact://agent-result/integration",
            "diagnostics_ref": "artifact://terminal-diagnostics/integration",
            "checkpoint_ref": "artifact://checkpoint/integration",
            "checkpoint_digest": "sha256:terminal-checkpoint",
            "provider_session_id": "omnigent-session-integration",
            "output_refs": ["artifact://output/integration"],
            "terminal_disposition": "verification_pending",
        }
        await service.finalize_turn_execution(**finalize_args)
        await service.finalize_turn_execution(**finalize_args)
        await session.commit()

        artifacts = (
            await session.execute(
                select(WorkflowCheckpointBranchArtifact).where(
                    WorkflowCheckpointBranchArtifact.branch_turn_id == turn_id
                )
            )
        ).scalars().all()

    await engine.dispose()

    assert sorted(artifact.artifact_kind for artifact in artifacts) == [
        "input.branch_turn.instructions.md",
        "output.branch_turn.checkpoint.json",
        "output.branch_turn.diagnostics.json",
        "output.branch_turn.launch_diagnostics.json",
        "output.branch_turn.step_execution_manifest.json",
        "runtime.branch_turn.agent_request.json",
        "runtime.branch_turn.agent_result.json",
        "runtime.branch_turn.context_bundle.json",
    ]


@pytest.mark.asyncio
async def test_checkpoint_branch_compare_and_promotion_audit_evidence_persists(
    tmp_path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/promotion.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        session.add(
            TemporalExecutionCanonicalRecord(
                workflow_id="mm:wf-branch",
                run_id="run-branch",
                workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                entry="api",
            )
        )
        for branch_id in ("cbr-left", "cbr-right"):
            session.add(
                WorkflowCheckpointBranch(
                    branch_id=branch_id,
                    workflow_id="mm:wf-branch",
                    root_workflow_id="mm:wf-branch",
                    source_run_id="run-branch",
                    source_checkpoint_boundary="after_execution",
                    source_checkpoint_ref="artifact://checkpoints/base",
                    label=branch_id,
                    workspace_policy="apply_previous_execution_diff_to_clean_baseline",
                    runtime_context_policy="fresh_agent_run",
                    state="succeeded",
                    branch_kind="root",
                    current_head_step_execution_id=f"{branch_id}:execution:1",
                    current_head_checkpoint_ref=f"artifact://checkpoints/{branch_id}",
                    current_head_commit=f"{branch_id}-head",
                )
            )
        comparison_refs = {
            "output.branch_comparison.summary.json": (
                "artifact://checkpoint-branch-comparisons/mm:wf-branch/cbr-left/"
                "digest/output.branch_comparison.summary.json"
            ),
            "output.branch_comparison.left_diff.patch": (
                "artifact://checkpoint-branch-comparisons/mm:wf-branch/cbr-left/"
                "digest/output.branch_comparison.left_diff.patch"
            ),
            "output.branch_comparison.right_diff.patch": (
                "artifact://checkpoint-branch-comparisons/mm:wf-branch/cbr-left/"
                "digest/output.branch_comparison.right_diff.patch"
            ),
            "output.branch_comparison.range_diff.patch": (
                "artifact://checkpoint-branch-comparisons/mm:wf-branch/cbr-left/"
                "digest/output.branch_comparison.range_diff.patch"
            ),
            "output.branch_comparison.diagnostics.json": (
                "artifact://checkpoint-branch-comparisons/mm:wf-branch/cbr-left/"
                "digest/output.branch_comparison.diagnostics.json"
            ),
        }
        session.add(
            WorkflowCheckpointBranchOperation(
                workflow_id="mm:wf-branch",
                branch_id="cbr-left",
                operation="checkpoint_branch.compare",
                idempotency_key="mm-1103:compare",
                request_digest="sha256:compare-request",
                response_payload={
                    "recordType": "checkpoint_branch_comparison",
                    "branchId": "cbr-left",
                    "againstBranchId": "cbr-right",
                    "artifactRefs": comparison_refs,
                    "diagnosticsRefs": [
                        comparison_refs[
                            "output.branch_comparison.diagnostics.json"
                        ]
                    ],
                },
            )
        )
        for artifact_kind, artifact_ref in comparison_refs.items():
            session.add(
                WorkflowCheckpointBranchArtifact(
                    branch_id="cbr-left",
                    artifact_kind=artifact_kind,
                    artifact_ref=artifact_ref,
                    digest="sha256:compare",
                )
            )
        session.add(
            WorkflowCheckpointBranchOperation(
                workflow_id="mm:wf-branch",
                branch_id="cbr-left",
                operation="checkpoint_branch.promote",
                idempotency_key="mm-1103:promote-rejected",
                request_digest="sha256:promote-rejected",
                response_payload={
                    "outcome": "rejected",
                    "code": "side_effect_policy_blocked",
                    "reason": "gate_evidence_not_passing",
                    "branchId": "cbr-left",
                },
            )
        )
        session.add(
            WorkflowCheckpointBranchArtifact(
                branch_id="cbr-left",
                artifact_kind="output.branch_promotion.record.json",
                artifact_ref="artifact://checkpoint-branch-promotions/record",
                digest="sha256:promotion",
            )
        )
        session.add(
            WorkflowCheckpointBranchArtifact(
                branch_id="cbr-left",
                artifact_kind="output.branch_promotion.downstream_invalidation.json",
                artifact_ref="artifact://checkpoint-branch-promotions/invalidation",
                digest="sha256:promotion",
            )
        )
        await session.commit()

        operations = (
            await session.execute(
                select(WorkflowCheckpointBranchOperation).order_by(
                    WorkflowCheckpointBranchOperation.idempotency_key
                )
            )
        ).scalars().all()
        artifacts = (
            await session.execute(
                select(WorkflowCheckpointBranchArtifact).where(
                    WorkflowCheckpointBranchArtifact.branch_id == "cbr-left"
                )
            )
        ).scalars().all()

    await engine.dispose()

    assert [operation.operation for operation in operations] == [
        "checkpoint_branch.compare",
        "checkpoint_branch.promote",
    ]
    assert operations[0].response_payload["artifactRefs"] == comparison_refs
    assert operations[1].response_payload["outcome"] == "rejected"
    assert sorted(artifact.artifact_kind for artifact in artifacts) == [
        "output.branch_comparison.diagnostics.json",
        "output.branch_comparison.left_diff.patch",
        "output.branch_comparison.range_diff.patch",
        "output.branch_comparison.right_diff.patch",
        "output.branch_comparison.summary.json",
        "output.branch_promotion.downstream_invalidation.json",
        "output.branch_promotion.record.json",
    ]
