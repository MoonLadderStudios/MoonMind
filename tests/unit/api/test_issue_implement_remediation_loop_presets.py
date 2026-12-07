"""GitHub and Jira implement presets reach the one workflow-owned remediation loop.

With verification requested, the seeded issue implement presets expand through
the real catalog, and the resulting loop declaration drives the production
``MoonMindRunWorkflow`` loop controller. Runs started from the retired
orchestrate presets carry ``jiraOrchestrateRole`` handoff annotations instead of
``issueImplementRole``; the publication tests replay that shape until no running
or retained history carries it.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from api_service.services.presets.catalog import PresetCatalogService
from moonmind.workflows.temporal.remediation_loop import (
    RemediationLoopSpec,
    validate_remediation_loop_agent_instructions,
)
from moonmind.workflows.temporal.remediation_workspace_head import (
    RemediationWorkspaceHead,
)
from moonmind.workflows.temporal.worker_runtime import _build_runtime_planner
from moonmind.workflows.temporal.workflows import run as run_module
from tests.unit.api.test_presets_service import template_db

pytestmark = [pytest.mark.asyncio]

_SEED_DIR = Path(__file__).resolve().parents[3] / "api_service" / "data" / "presets"

_IMPLEMENT_INPUTS: dict[str, dict[str, Any]] = {
    "github-issue-implement": {
        "github_issue": {
            "repository": "MoonLadderStudios/MoonMind",
            "number": 4268,
            "url": "https://github.com/MoonLadderStudios/MoonMind/issues/4268",
        },
        "constraints": "Keep scope bounded.",
    },
    "jira-implement": {
        "jira_issue_key": "MM-4268",
        "constraints": "Keep scope bounded.",
    },
}

_LOOP_RUNTIME = {
    "mode": "codex_cli",
    "model": "gpt-5.6-sol",
    "effort": "high",
    "executionProfileRef": "codex_openai_oauth",
}


async def _expand(tmp_path, slug: str) -> list[dict[str, Any]]:
    inputs = {**_IMPLEMENT_INPUTS[slug], "run_verify": True}
    async with template_db(tmp_path) as session_maker, session_maker() as session:
        service = PresetCatalogService(session)
        await service.sync_seed_templates(seed_dir=_SEED_DIR)
        expanded = await service.expand_template(
            slug=slug,
            inputs=inputs,
            context={},
        )
    return expanded["steps"]


def _loop_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        step
        for step in steps
        if isinstance((step.get("annotations") or {}).get("remediationLoop"), dict)
    ]


@pytest.mark.parametrize("slug", sorted(_IMPLEMENT_INPUTS))
async def test_implement_presets_declare_one_loop_instead_of_copied_pairs(
    tmp_path, slug: str
) -> None:
    steps = await _expand(tmp_path, slug)

    assert not any(
        (step.get("annotations") or {}).get("moonSpecRemediationAttempt") is not None
        for step in steps
    )
    assert not any("/clear" in str(step.get("instructions") or "") for step in steps)
    loop_steps = _loop_steps(steps)
    assert len(loop_steps) == 1
    loop_step = loop_steps[0]
    assert loop_step["annotations"]["issueImplementRole"] == (
        "moonspec-remediation-loop"
    )
    loop_index = steps.index(loop_step)
    verifier = steps[loop_index - 1]
    assert verifier["skill"]["id"] == "moonspec-verify"
    assert verifier["repositoryOperation"] == "read"

    spec = RemediationLoopSpec.model_validate(
        loop_step["annotations"]["remediationLoop"]
    )
    validate_remediation_loop_agent_instructions(spec)
    assert spec.workspace_policy == "continue_from_loop_head"
    assert spec.budgets.hard_max_attempts == 6
    assert spec.remediation_tool.inputs["selectedSkill"] == "remediate-issue"
    assert spec.remediation_tool.inputs["repositoryOperation"] == "write"
    assert spec.verification_tool.inputs["selectedSkill"] == "moonspec-verify"
    assert spec.verification_tool.inputs["repositoryOperation"] == "read"
    assert spec.verification_tool.inputs["constraints"] == "Keep scope bounded."


class _Logger:
    def info(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    warning = info


@pytest.fixture
def run_workflow(monkeypatch: pytest.MonkeyPatch) -> run_module.MoonMindRunWorkflow:
    workflow = run_module.MoonMindRunWorkflow()
    workflow._owner_id = "owner-1"
    workflow._repo = "MoonLadderStudios/MoonMind"
    monkeypatch.setattr(run_module.workflow, "upsert_memo", lambda _memo: None)
    monkeypatch.setattr(run_module.workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(
        run_module.workflow, "now", lambda: datetime.now(timezone.utc)
    )
    monkeypatch.setattr(
        run_module.workflow,
        "info",
        type(
            "WorkflowInfo",
            (),
            {
                "task_queue": "mm.workflow.user.v2",
                "namespace": "default",
                "workflow_id": "wf-4268",
                "run_id": "run-1",
                "search_attributes": {},
                "parent": None,
            },
        ),
    )
    monkeypatch.setattr(run_module.workflow, "logger", _Logger())
    return workflow


def _controller_node(loop_step: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "controller",
        "tool": {"type": "agent_runtime", "name": "codex_cli"},
        "inputs": {"runtime": dict(_LOOP_RUNTIME)},
        "annotations": dict(loop_step["annotations"]),
    }


def _head(checkpoint: str, version: int) -> dict[str, object]:
    return {
        "loopId": "issue-implementation-remediation",
        "branchRef": "checkpoint-branch:issue-implementation-remediation",
        "rootCheckpointRef": "artifact://workspace/C0",
        "rootWorkspaceDigest": "sha256:c0",
        "rootWorkspaceIdentityDigest": "sha256:" + ("c" * 64),
        "headCheckpointRef": f"artifact://workspace/{checkpoint}",
        "headWorkspaceDigest": f"sha256:{checkpoint.lower()}",
        "headWorkspaceIdentityDigest": "sha256:" + ("c" * 64),
        "headAttemptOrdinal": version - 1,
        "headVersion": version,
    }


@pytest.mark.parametrize("slug", sorted(_IMPLEMENT_INPUTS))
async def test_expanded_implement_loop_skips_repairs_after_initial_pass(
    tmp_path, slug: str, run_workflow: run_module.MoonMindRunWorkflow
) -> None:
    loop_step = _loop_steps(await _expand(tmp_path, slug))[0]
    run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_controller_node(loop_step)]
    )
    run_workflow._step_ledger_rows = []
    run_workflow._write_json_artifact = AsyncMock(
        return_value="artifact://decision/pass"
    )
    ordered_nodes: list[dict[str, Any]] = []

    admitted = await run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="FULLY_IMPLEMENTED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref=None,
    )

    assert admitted is False
    assert ordered_nodes == []
    projection = run_workflow._publish_context["remediationLoop"]
    assert projection["status"] == "accepted"
    assert projection["attemptOrdinal"] == 0
    assert projection["materializedAttempts"] == []


@pytest.mark.parametrize("slug", sorted(_IMPLEMENT_INPUTS))
async def test_expanded_implement_loop_preserves_c0_c1_c2_and_verifies_c2(
    tmp_path, slug: str, run_workflow: run_module.MoonMindRunWorkflow
) -> None:
    loop_step = _loop_steps(await _expand(tmp_path, slug))[0]
    run_workflow._initialize_remediation_loop_controller(
        ordered_nodes=[_controller_node(loop_step)]
    )
    run_workflow._step_ledger_rows = []
    run_workflow._write_json_artifact = AsyncMock(
        side_effect=[
            "artifact://decision/D0",
            "artifact://decision/D1",
            "artifact://decision/D2",
        ]
    )
    ordered_nodes: list[dict[str, Any]] = []
    await run_workflow._evaluate_dynamic_remediation_verification(
        ordered_nodes=ordered_nodes,
        verdict="ADDITIONAL_WORK_NEEDED",
        gate_result_ref="artifact://verification/V0",
        remaining_work_ref="artifact://remaining/R0",
    )
    run_workflow._remediation_workspace_head = RemediationWorkspaceHead.model_validate(
        _head("C0", 1)
    )

    for ordinal, parent, child in ((1, "C0", "C1"), (2, "C1", "C2")):
        remediation, verification = ordered_nodes[-2:]
        assert remediation["annotations"]["moonSpecRemediationAttempt"] == ordinal
        assert remediation["inputs"]["selectedSkill"] == "remediate-issue"
        assert remediation["inputs"]["repositoryOperation"] == "write"
        assert verification["inputs"]["selectedSkill"] == "moonspec-verify"
        assert verification["inputs"]["repositoryOperation"] == "read"
        assert verification["inputs"]["readOnlyWorkspaceHead"] is True
        remediation_inputs = dict(remediation["inputs"])
        run_workflow._inject_remediation_workspace_baseline(
            node=remediation,
            node_inputs=remediation_inputs,
        )
        assert remediation_inputs["remediationAttemptInput"]["baseCheckpointRef"] == (
            f"artifact://workspace/{parent}"
        )
        run_workflow._advance_remediation_workspace_head(
            node=remediation,
            node_inputs=remediation_inputs,
            execution_result={
                "outputs": {
                    "remediationAttemptOutput": {
                        "attemptEvidenceRef": f"artifact://attempt/{ordinal}",
                        "parentCheckpointRef": f"artifact://workspace/{parent}",
                        "parentWorkspaceDigest": f"sha256:{parent.lower()}",
                        "outputCheckpointRef": f"artifact://workspace/{child}",
                        "outputWorkspaceDigest": f"sha256:{child.lower()}",
                        "checkpointManifestRef": f"artifact://manifest/{child}",
                        "outcome": "candidate_captured",
                    }
                }
            },
            step_execution_id=f"wf-4268:run-1:loop:remediation:{ordinal}",
        )
        verification_inputs = dict(verification["inputs"])
        run_workflow._inject_remediation_verification_baseline(
            node=verification,
            node_inputs=verification_inputs,
        )
        assert verification_inputs["remediationWorkspaceHeadRef"] == (
            f"artifact://workspace/{child}"
        )
        admitted = await run_workflow._evaluate_dynamic_remediation_verification(
            ordered_nodes=ordered_nodes,
            verdict="ADDITIONAL_WORK_NEEDED" if ordinal == 1 else "FULLY_IMPLEMENTED",
            gate_result_ref=f"artifact://verification/V{ordinal}",
            remaining_work_ref=(
                f"artifact://remaining/R{ordinal}" if ordinal == 1 else None
            ),
        )
        assert admitted is (ordinal == 1)

    assert len(ordered_nodes) == 4
    projection = run_workflow._publish_context["remediationLoop"]
    assert projection["status"] == "accepted"
    assert projection["attemptOrdinal"] == 2
    assert projection["workspaceHeadRef"] == "artifact://workspace/C2"
    assert projection["latestVerificationRef"] == "artifact://verification/V2"
    assert projection["consumedBudgets"]["attempts"] == 2


_PUBLICATION_PRESETS = sorted(_IMPLEMENT_INPUTS)


async def _omnigent_plan_nodes(tmp_path, slug: str) -> list[dict[str, Any]]:
    """Plan the preset the way an orchestrate-era run carried it.

    The retired orchestrate presets marked their PR handoff with
    ``jiraOrchestrateRole``; in-flight runs still replay that annotation.
    """

    steps = await _expand(tmp_path, slug)
    plan = _build_runtime_planner()(
        inputs={"workflow": {"title": slug, "instructions": slug, "steps": steps}},
        parameters={"targetRuntime": "omnigent"},
        snapshot=SimpleNamespace(
            digest="reg:sha256:test", artifact_ref="art_registry_123"
        ),
    )
    nodes = plan["nodes"]
    publish = _node_with_title(nodes, "Create pull request")
    for holder in (publish, publish["inputs"]):
        if isinstance(holder.get("annotations"), dict):
            holder["annotations"] = {"jiraOrchestrateRole": "pull-request-handoff"}
    return nodes


def _node_with_title(nodes: list[dict[str, Any]], title: str) -> dict[str, Any]:
    return next(node for node in nodes if node["inputs"].get("title") == title)


def _archive_evidence(archive: str) -> dict[str, dict[str, str]]:
    return {
        "after_execution": {
            "checkpointRef": f"art_{archive}_checkpoint",
            "workspaceArchiveRef": f"art_{archive}_archive",
            "workspaceKind": "worktree_archive",
            "workspaceDigest": f"sha256:{archive}",
            "workspaceIdentityDigest": "sha256:" + ("b" * 64),
            "checkpointManifestRef": f"art_{archive}_manifest",
        }
    }


def _ledger(
    nodes: list[dict[str, Any]], *, completed_through: str, current: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    status = "completed"
    for node in nodes:
        if node["id"] == current:
            status = "executing"
        rows.append({"logicalStepId": node["id"], "status": status})
        if node["id"] == completed_through:
            status = "pending"
    return rows


def _restore_ref(
    workflow: run_module.MoonMindRunWorkflow, node: dict[str, Any]
) -> str | None:
    restore_ref = workflow._omnigent_publication_checkpoint_restore_ref(
        node=node,
        node_inputs=workflow._node_inputs_mapping(node),
    )
    if restore_ref is not None:
        request = workflow._build_agent_execution_request(
            node_inputs=dict(node["inputs"]),
            node_id=node["id"],
            tool_name="omnigent",
            workflow_parameters={},
            trusted_remediation_checkpoint_restore_ref=restore_ref,
        )
        assert request.workspace_spec["workspaceCheckpointRestoreRef"] == restore_ref
    return restore_ref


def _enable_publication_restore(
    monkeypatch: pytest.MonkeyPatch, *, orchestrate: bool = True
) -> None:
    patches = {
        run_module.RUN_OMNIGENT_REMEDIATION_CHECKPOINT_RESTORE_PATCH,
        run_module.RUN_OMNIGENT_PUBLICATION_CHECKPOINT_RESTORE_PATCH,
    }
    if orchestrate:
        patches.add("run-omnigent-orchestrate-publication-checkpoint-restore-v1")
    monkeypatch.setattr(
        run_module.workflow, "patched", lambda patch_id: patch_id in patches
    )


def _with_legacy_doc_reconciliation(
    nodes: list[dict[str, Any]], publish: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Insert the doc-reconciliation Step a pre-#4808 plan carried before PR."""

    docs = copy.deepcopy(publish)
    docs["id"] = f"{publish['id']}-legacy-doc-reconciliation"
    docs["inputs"]["title"] = "Reconcile declarative docs"
    for holder in (docs, docs["inputs"]):
        if isinstance(holder.get("annotations"), dict):
            holder["annotations"] = {"jiraOrchestrateRole": "doc-reconciliation"}
    index = nodes.index(publish)
    return [*nodes[:index], docs, *nodes[index:]], docs


@pytest.mark.parametrize("slug", _PUBLICATION_PRESETS)
async def test_orchestrate_era_pr_publishes_verified_head(
    tmp_path,
    slug: str,
    run_workflow: run_module.MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = await _omnigent_plan_nodes(tmp_path, slug)
    run_workflow._initialize_remediation_loop_controller(ordered_nodes=nodes)
    run_workflow._remediation_workspace_head = RemediationWorkspaceHead.model_validate(
        _head("C2", 3)
    )
    _enable_publication_restore(monkeypatch)
    publish = _node_with_title(nodes, "Create pull request")
    run_workflow._step_ledger_rows = _ledger(
        nodes, completed_through=publish["id"], current=publish["id"]
    )

    assert _restore_ref(run_workflow, publish) == "artifact://workspace/C2"


@pytest.mark.parametrize("slug", _PUBLICATION_PRESETS)
async def test_legacy_doc_reconciliation_archive_replaces_verified_head(
    tmp_path,
    slug: str,
    run_workflow: run_module.MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = await _omnigent_plan_nodes(tmp_path, slug)
    nodes, docs = _with_legacy_doc_reconciliation(
        nodes, _node_with_title(nodes, "Create pull request")
    )
    run_workflow._initialize_remediation_loop_controller(ordered_nodes=nodes)
    run_workflow._remediation_workspace_head = RemediationWorkspaceHead.model_validate(
        _head("C2", 3)
    )
    _enable_publication_restore(monkeypatch)
    publish = _node_with_title(nodes, "Create pull request")

    run_workflow._step_ledger_rows = _ledger(
        nodes, completed_through=docs["id"], current=docs["id"]
    )
    assert _restore_ref(run_workflow, docs) == "artifact://workspace/C2"

    run_workflow._step_ledger_rows = _ledger(
        nodes, completed_through=docs["id"], current=publish["id"]
    )
    # Reconciliation left no archive: publish the verified head, never a clean
    # checkout.
    assert _restore_ref(run_workflow, publish) == "artifact://workspace/C2"

    run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        docs["id"]: _archive_evidence("reconciled")
    }
    assert _restore_ref(run_workflow, publish) == "artifact://art_reconciled_archive"

    # An incomplete reconciliation cannot replace the verified candidate.
    rows = _ledger(nodes, completed_through=docs["id"], current=publish["id"])
    next(row for row in rows if row["logicalStepId"] == docs["id"])["status"] = "failed"
    run_workflow._step_ledger_rows = rows
    assert _restore_ref(run_workflow, publish) == "artifact://workspace/C2"


@pytest.mark.parametrize("slug", _PUBLICATION_PRESETS)
async def test_orchestrate_era_pr_publishes_implementation_without_remediation(
    tmp_path,
    slug: str,
    run_workflow: run_module.MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = await _omnigent_plan_nodes(tmp_path, slug)
    run_workflow._initialize_remediation_loop_controller(ordered_nodes=nodes)
    _enable_publication_restore(monkeypatch)
    implement = _node_with_title(nodes, "Implement the issue")
    publish = _node_with_title(nodes, "Create pull request")
    run_workflow._step_checkpoint_workspace_evidence_by_boundary = {
        implement["id"]: _archive_evidence("implementation")
    }
    run_workflow._step_ledger_rows = _ledger(
        nodes, completed_through=publish["id"], current=publish["id"]
    )

    assert _restore_ref(run_workflow, publish) == (
        "artifact://art_implementation_archive"
    )


@pytest.mark.parametrize("slug", _PUBLICATION_PRESETS)
async def test_orchestrate_publication_restore_retains_unpatched_history(
    tmp_path,
    slug: str,
    run_workflow: run_module.MoonMindRunWorkflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = await _omnigent_plan_nodes(tmp_path, slug)
    nodes, docs = _with_legacy_doc_reconciliation(
        nodes, _node_with_title(nodes, "Create pull request")
    )
    run_workflow._initialize_remediation_loop_controller(ordered_nodes=nodes)
    run_workflow._remediation_workspace_head = RemediationWorkspaceHead.model_validate(
        _head("C2", 3)
    )
    _enable_publication_restore(monkeypatch, orchestrate=False)
    publish = _node_with_title(nodes, "Create pull request")
    run_workflow._step_ledger_rows = _ledger(
        nodes, completed_through=docs["id"], current=publish["id"]
    )

    assert _restore_ref(run_workflow, docs) is None
    assert _restore_ref(run_workflow, publish) is None
